"""Standalone Windows desktop shell (pywebview 6.1 + WebView2 + tray + blank-page init barrier)."""

from __future__ import annotations

import sys

# Pre-desktop headless routing (MUST happen before importing pywebview / pythonnet / clr_loader).
if __name__ == "__main__" and ("--headless-server" in sys.argv or __import__("os").environ.get("CF_HEADLESS_SERVER") == "1"):
    from corpus_factory.server import main as _headless_main

    _headless_main()
    raise SystemExit(0)

import argparse
import ctypes
import hashlib
import json
import logging
import os
import re
import threading
import time
import traceback
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import uvicorn

from corpus_factory import APP_ID, __version__
from corpus_factory.config import ConfigStore
from corpus_factory.desktop_bridge import DesktopBridge, validate_external_url
from corpus_factory.desktop_tray import (
    CloseState,
    DesktopCloseCoordinator,
    DesktopTrayController,
    format_drain_blocked_summary,
    truncate_tray_text,
)
from corpus_factory.paths import (
    DataDirFileLock,
    LegacyInstanceActiveError,
    RuntimePaths,
    apply_cache_env,
    build_runtime_paths,
    probe_legacy_active_instance,
    verify_runtime_writable,
)
from corpus_factory.security import (
    BootLogWriter,
    append_boot_log,
    bind_available_socket,
    build_safe_uvicorn_log_config,
    configure_safe_stdio_and_boot_log,
    get_shared_boot_log_writer,
)
from corpus_factory.web import create_app
from corpus_factory.window_state import (
    APP_USER_MODEL_ID,
    COORD_UNIT,
    SCHEMA_VERSION,
    WindowStateStore,
    bind_window_taskbar_identity,
    compute_pywebview_create_args,
    compute_safe_window_rect,
    enable_per_monitor_dpi_awareness,
    enumerate_monitor_work_areas,
    get_monitor_info_for_hwnd,
    get_winforms_scale_factor,
    set_app_user_model_id,
)

WEBVIEW2_MIN_VERSION = (86, 0, 622, 0)
_WEBVIEW2_CLIENT_GUID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
_WAKE_BUDGET_SEC = 10.0
_COLD_START_BUDGET_SEC = 25.0
_ERROR_ALREADY_EXISTS = 183
_WAIT_OBJECT_0 = 0
_FLASHW_TRAY = 0x00000002
_FLASHW_TIMERNOFG = 0x0000000C
_NAV_DEDUP_SEC = 0.5
_BLANK_PLACEHOLDER_HTML = "<!doctype html><html><head><meta charset=\"utf-8\"></head><body></body></html>"


def _append_launcher_log(log_path: Path, message: str) -> None:
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] [desktop] {message}\n")
    except OSError:
        pass


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    raw = text.encode("utf-8")
    try:
        with tmp.open("wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))


def parse_version_quad(raw: str) -> tuple[int, int, int, int] | None:
    """Parse strict 4-segment version string (project-hardened check >= 86.0.622.0)."""
    text = str(raw or "").strip()
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)\.(\d+)", text)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)))


def check_webview2_registry() -> str:
    """Inspect Windows EdgeUpdate registry keys for WebView2 Runtime >= 86.0.622.0."""
    if os.environ.get("CF_FORCE_WEBVIEW2_MISSING") == "1":
        raise RuntimeError("WEBVIEW2_MISSING: 已通过环境变量模拟缺失 WebView2 Runtime。")
    if sys.platform != "win32":
        raise RuntimeError("WEBVIEW2_MISSING: 独立桌面壳仅支持 Windows WebView2。")
    import winreg

    keys = (
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{_WEBVIEW2_CLIENT_GUID}"),
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{_WEBVIEW2_CLIENT_GUID}"),
        (winreg.HKEY_CURRENT_USER, rf"Software\Microsoft\EdgeUpdate\Clients\{_WEBVIEW2_CLIENT_GUID}"),
    )
    best_ver: tuple[int, int, int, int] | None = None
    best_raw = ""
    for hive, subkey in keys:
        try:
            with winreg.OpenKey(hive, subkey) as k:
                pv, _ = winreg.QueryValueEx(k, "pv")
                parsed = parse_version_quad(str(pv))
                if parsed is not None and (best_ver is None or parsed > best_ver):
                    best_ver = parsed
                    best_raw = str(pv).strip()
        except OSError:
            continue
    if best_ver is None or best_ver < WEBVIEW2_MIN_VERSION:
        raise RuntimeError(
            f"WEBVIEW2_MISSING: 未检测到可用的 WebView2 Runtime（需要 >= 86.0.622.0，当前={best_raw or '缺失'}）。"
        )
    return best_raw


def run_webview2_preflight(paths: RuntimePaths) -> tuple[str, int]:
    """Steps 1-3 of WebView2 4-step preflight. Returns (version_str, exit_code_on_error=0)."""
    # Step 1: Registry 4-segment version check (ExitCode=10)
    try:
        wv2_ver = check_webview2_registry()
    except RuntimeError:
        return "", 10

    # Step 2: Native DLL presence and optional BUILD_MANIFEST SHA-256 verification (ExitCode=3)
    try:
        import clr_loader  # noqa: F401
        import pythonnet  # noqa: F401
        import webview  # noqa: F401

        wv_dir = Path(webview.__file__).resolve().parent / "lib"
        pn_dll = Path(pythonnet.__file__).resolve().parent / "runtime" / "Python.Runtime.dll"
        clr_dll = Path(clr_loader.__file__).resolve().parent / "ffi" / "dlls" / "amd64" / "ClrLoader.dll"
        loader_dll = wv_dir / "runtimes" / "win-x64" / "native" / "WebView2Loader.dll"
        for req_dll in (pn_dll, clr_dll, loader_dll):
            if not req_dll.is_file():
                raise FileNotFoundError(f"缺少桌面桥接组件：{req_dll}")

        manifest_path = paths.app_dir / "BUILD_MANIFEST.json"
        is_portable_bundle = (paths.app_dir / "python" / "python.exe").is_file()
        mapping = {
            "Python.Runtime.dll": pn_dll,
            "ClrLoader.dll": clr_dll,
            "WebView2Loader.dll": loader_dll,
        }
        if is_portable_bundle and not manifest_path.is_file():
            raise RuntimeError("便携包缺少 BUILD_MANIFEST.json，拒绝跳过桌面桥接组件哈希校验。")
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            expected_hashes = manifest.get("desktop_bridge_sha256") or {}
            for key, fp in mapping.items():
                exp = str(expected_hashes.get(key) or "").strip().lower()
                if is_portable_bundle and not exp:
                    raise RuntimeError(f"BUILD_MANIFEST.json 缺少桥接组件哈希：{key}")
                if exp:
                    act = hashlib.sha256(fp.read_bytes()).hexdigest().lower()
                    if act != exp:
                        raise RuntimeError(f"组件哈希不匹配：{key}")
    except Exception as exc:
        logging.error("WebView2 Step 2 组件校验失败：%s", exc)
        return "", 3

    # Step 3: .NET Framework CLR + WinForms probe (ExitCode=3)
    try:
        import clr_loader

        clr_loader.get_netfx()
        import clr  # type: ignore

        clr.AddReference("System.Windows.Forms")
        clr.AddReference("System.Drawing")
    except Exception as exc:
        logging.error("WebView2 Step 3 CLR 加载失败：%s", exc)
        return "", 3

    return wv2_ver, 0


def evaluate_navigation_url(url: str, bound_port: int, *, allow_blank: bool = True) -> tuple[str, str]:
    """Classify WebView2 navigation target: 'allow' | 'external' | 'block'."""
    raw = str(url or "").strip()
    if not raw:
        return "block", "empty_url"
    if raw.lower() == "about:blank":
        return ("allow", "blank_init") if allow_blank else ("block", "blank_disallowed")
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme in ("javascript", "data", "file", "vbscript", "blob", "ms-settings", "ms-appx"):
        return "block", f"scheme_{scheme}"
    if scheme not in ("http", "https"):
        return "block", f"scheme_{scheme or 'unknown'}"
    expected_origin = f"http://127.0.0.1:{int(bound_port)}"
    actual_origin = f"{scheme}://{parsed.netloc.lower()}"
    if actual_origin == expected_origin:
        return "allow", "same_origin"
    try:
        validate_external_url(raw)
        return "external", "external_http"
    except ValueError as exc:
        return "block", str(exc)


class DesktopNavigationGuard:
    """Single authoritative guard for WebView2 NavigationStarting & NewWindowRequested (RFC P2-06)."""

    def __init__(
        self,
        *,
        bound_port: int,
        open_external_fn: Any,
        dedup_window_sec: float = _NAV_DEDUP_SEC,
        clock: Any = time.monotonic,
    ) -> None:
        self.bound_port = int(bound_port)
        self.open_external_fn = open_external_fn
        self.dedup_window_sec = float(dedup_window_sec)
        self._clock = clock
        self._lock = threading.Lock()
        self._last_opened: dict[str, float] = {}
        self.blocked_log: list[tuple[str, str]] = []
        self.allow_blank = True

    def _open_once(self, url: str) -> None:
        now = self._clock()
        with self._lock:
            prev = self._last_opened.get(url)
            if prev is not None and (now - prev) < self.dedup_window_sec:
                return
            self._last_opened[url] = now
            # Bound dictionary size
            if len(self._last_opened) > 64:
                cutoff = now - self.dedup_window_sec * 4
                self._last_opened = {k: v for k, v in self._last_opened.items() if v >= cutoff}
        try:
            self.open_external_fn(url)
        except Exception as exc:
            logging.warning("外部浏览器打开失败：%s", exc)

    def handle_navigation_url(self, url: str) -> bool:
        """Return True to allow in-place navigation, False to cancel."""
        decision, reason = evaluate_navigation_url(url, self.bound_port, allow_blank=self.allow_blank)
        if decision == "allow":
            return True
        if decision == "external":
            self._open_once(url)
            return False
        with self._lock:
            self.blocked_log.append((str(url)[:240], reason))
        logging.warning("DesktopNavigationGuard 已拦截导航：%s (%s)", url[:200], reason)
        return False

    def on_navigation_starting(self, _sender: Any, args: Any) -> None:
        try:
            uri = str(args.Uri)
        except Exception:
            uri = ""
        if not self.handle_navigation_url(uri):
            args.Cancel = True

    def on_new_window_requested(self, _sender: Any, args: Any) -> None:
        try:
            args.Handled = True
        except Exception:
            try:
                args.set_Handled(True)
            except Exception:
                pass
        try:
            uri = str(args.Uri)
        except Exception:
            try:
                uri = str(args.get_Uri())
            except Exception:
                uri = ""
        decision, reason = evaluate_navigation_url(uri, self.bound_port, allow_blank=False)
        if decision == "external":
            self._open_once(uri)
        elif decision == "allow":
            # Same-origin popup is not spawned into an unmanaged window
            logging.info("已抑制同源新窗口请求：%s", uri)
        else:
            with self._lock:
                self.blocked_log.append((str(uri)[:240], reason))
            logging.warning("DesktopNavigationGuard 已拦截新窗口：%s (%s)", uri[:200], reason)


class NamedMutexGuard:
    """OS Named Mutex Local\\YBDistill_<instance_id> held by the Python main thread."""

    def __init__(self, instance_id: str) -> None:
        self.name = f"Local\\YBDistill_{instance_id}"
        self._handle: int | None = None
        self.created_new = False

    def acquire(self) -> bool:
        if sys.platform != "win32":
            self.created_new = True
            return True
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.SetLastError(0)
        handle = kernel32.CreateMutexW(None, True, self.name)
        err = kernel32.GetLastError()
        if not handle:
            return False
        self._handle = int(handle)
        self.created_new = err != _ERROR_ALREADY_EXISTS
        return self.created_new

    def release(self) -> None:
        if sys.platform != "win32" or not self._handle:
            return
        kernel32 = ctypes.windll.kernel32
        try:
            if self.created_new:
                kernel32.ReleaseMutex(wintypes.HANDLE(self._handle))
        except Exception:
            pass
        try:
            kernel32.CloseHandle(wintypes.HANDLE(self._handle))
        except Exception:
            pass
        self._handle = None


class WebView2ProfileLock:
    """Exclusive lock file guarding user_data/.local_profile/webview2 against concurrent use."""

    def __init__(self, profile_dir: Path) -> None:
        self.profile_dir = Path(profile_dir)
        self.lock_path = self.profile_dir / ".webview2_profile.lock"
        self._fh = None

    def acquire(self) -> None:
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        fh = self.lock_path.open("a+b")
        try:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fh.seek(0)
            fh.truncate()
            fh.write(f"{os.getpid()}".encode("ascii"))
            fh.flush()
        except BaseException:
            fh.close()
            raise
        self._fh = fh

    def release(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            finally:
                self._fh = None


def _allow_set_foreground_window(pid: int) -> bool:
    if sys.platform != "win32" or pid <= 0:
        return False
    try:
        return bool(ctypes.windll.user32.AllowSetForegroundWindow(int(pid)))
    except Exception:
        return False


def _flash_window_taskbar(hwnd: int) -> bool:
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        class _FLASHWINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.UINT),
                ("hwnd", wintypes.HWND),
                ("dwFlags", wintypes.DWORD),
                ("uCount", wintypes.UINT),
                ("dwTimeout", wintypes.DWORD),
            ]

        info = _FLASHWINFO(ctypes.sizeof(_FLASHWINFO), wintypes.HWND(hwnd), _FLASHW_TRAY | _FLASHW_TIMERNOFG, 3, 0)
        return bool(ctypes.windll.user32.FlashWindowEx(ctypes.byref(info)))
    except Exception:
        return False


def _try_wake_existing_desktop(paths: RuntimePaths, budget_sec: float = _WAKE_BUDGET_SEC) -> int:
    """Wake an already-running v1.1.0 desktop instance sharing the same user_data_dir.

    Returns 0 on wake success, 11 if conflicting (legacy/headless) or cannot wake.
    """
    deadline = time.monotonic() + budget_sec
    while time.monotonic() < deadline:
        if paths.instance_file_path.is_file():
            try:
                info = json.loads(paths.instance_file_path.read_text(encoding="utf-8-sig"))
                mode = str(info.get("mode") or "headless")
                url = str(info.get("url") or "").rstrip("/")
                pid = int(info.get("pid") or 0)
                inst_id = str(info.get("instance_id") or "")
                if mode != "desktop":
                    return 11
                if inst_id == paths.instance_id and url and paths.wake_key_path.is_file():
                    wake_token = paths.wake_key_path.read_text(encoding="utf-8").strip()
                    if pid > 0:
                        _allow_set_foreground_window(pid)
                    with httpx.Client(trust_env=False, timeout=2.0) as client:
                        resp = client.post(
                            f"{url}/api/desktop/activate",
                            headers={"X-YB-Wake-Token": wake_token},
                        )
                    if resp.status_code == 200:
                        try:
                            if bool(resp.json().get("ok")):
                                return 0
                        except Exception:
                            pass
            except Exception:
                pass
        time.sleep(0.2)
    return 11


def _show_native_message(title: str, message: str, *, is_error: bool = True) -> None:
    if (
        os.environ.get("CF_SUPPRESS_BOOT_DIALOG") == "1"
        or os.environ.get("CF_HEADLESS_LAUNCHER") == "1"
        or sys.platform != "win32"
    ):
        sys.stderr.write(f"[{title}] {message}\n")
        return
    try:
        ctypes.windll.user32.MessageBoxW(None, message, title, 0x30 if is_error else 0x40)
    except Exception:
        sys.stderr.write(f"[{title}] {message}\n")


def _describe_instance_conflict(paths: RuntimePaths, fallback: str) -> str:
    pid = "unknown"
    port = "unknown"
    ver = "unknown"
    mode = "unknown"
    if paths.instance_file_path.is_file():
        try:
            info = json.loads(paths.instance_file_path.read_text(encoding="utf-8-sig"))
            pid = str(info.get("pid") or "unknown")
            port = str(info.get("port") or "unknown")
            ver = str(info.get("version") or "unknown")
            mode = str(info.get("mode") or "unknown")
        except Exception:
            pass
    return (
        f"检测到同目录已有实例正在运行（PID={pid}, 端口={port}, 版本={ver}, 模式={mode}）。\n"
        f"详情：{fallback}\n"
        "处理步骤：请先关闭已有 YB-Distill 窗口或控制台进程，或执行 run_dev.bat --restart 平滑接管。\n\n"
        f"Another instance is active (PID={pid}, port={port}, version={ver}, mode={mode}).\n"
        "Please close the existing window/server first, or run run_dev.bat --restart."
    )


def _install_webview2_barrier_core(
    *,
    native_form: Any,
    webview2_dir: Path,
    bound_port: int,
    guard: DesktopNavigationGuard,
    on_boot_ready: Any,
    on_boot_failed: Any,
    log_path: Path,
    boot_log_path: Path,
) -> tuple[Any, Any]:
    """Fail-closed WebView2 Step 4 barrier: verify UDF, remove default handler, wait NavigationCompleted."""
    if native_form is None:
        raise RuntimeError("WebView2 Step 4 失败：native_form 为空。")
    browser_obj = getattr(native_form, "browser", None)
    wv_ctrl = getattr(browser_obj, "webview", None) if browser_obj is not None else getattr(native_form, "webview", None)
    if wv_ctrl is None or getattr(wv_ctrl, "CoreWebView2", None) is None:
        raise RuntimeError("WebView2 Step 4 失败：CoreWebView2 未初始化。")
    core = wv_ctrl.CoreWebView2

    actual_udf = str(core.Environment.UserDataFolder or "").strip()
    if not actual_udf:
        raise RuntimeError("WebView2 Step 4 失败：UserDataFolder 为空。")
    exp_norm = os.path.normcase(os.path.realpath(str(webview2_dir)))
    act_norm = os.path.normcase(os.path.realpath(actual_udf))
    if act_norm != exp_norm:
        raise RuntimeError(
            f"WebView2 Step 4 失败：UserDataFolder 不符（expected={webview2_dir}, actual={actual_udf}）。"
        )

    if browser_obj is None or not hasattr(browser_obj, "on_new_window_request"):
        raise RuntimeError("WebView2 Step 4 失败：缺少默认 NewWindowRequested 处理器引用，拒绝不安全启动。")
    core.NewWindowRequested -= browser_obj.on_new_window_request

    wv_ctrl.NavigationStarting += guard.on_navigation_starting
    core.NewWindowRequested += guard.on_new_window_requested

    expected_prefix = f"http://127.0.0.1:{int(bound_port)}/"
    completed_state = {"done": False}

    def _on_nav_completed(_sender: Any, nav_args: Any) -> None:
        if completed_state["done"]:
            return
        try:
            src = str(core.Source or "").strip()
            if src.lower().startswith("about:blank"):
                return
            is_ok = bool(getattr(nav_args, "IsSuccess", False))
            if not is_ok:
                completed_state["done"] = True
                err_status = str(getattr(nav_args, "WebErrorStatus", "unknown"))
                on_boot_failed(f"受信任启动页导航失败：status={err_status}, source={src}")
                return
            if not src.lower().startswith(expected_prefix.lower()):
                completed_state["done"] = True
                on_boot_failed(f"受信任启动页来源校验失败：source={src}")
                return
            completed_state["done"] = True
            on_boot_ready(src)
        except Exception as exc:
            completed_state["done"] = True
            on_boot_failed(f"NavigationCompleted 校验异常：{exc}")

    core.NavigationCompleted += _on_nav_completed
    _append_launcher_log(log_path, "WebView2 Step 4 屏障校验与导航守卫挂载完成。")
    append_boot_log(boot_log_path, "desktop", "WebView2 Step 4 barrier installed (UDF verified, default handler removed)")
    return wv_ctrl, core


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="YB-Distill Desktop Shell")
    parser.add_argument("--headless-server", action="store_true", help="Run headless HTTP server only")
    parser.add_argument("--port", type=int, default=0, help="Preferred localhost port")
    parser.add_argument("--no-browser", action="store_true", help="Unused in desktop mode")
    return parser.parse_args(argv)


def _compute_webview2_dir(paths: RuntimePaths) -> Path:
    return (paths.profile_dir / "webview2").resolve()


def _compute_boot_deadline() -> float:
    """Compute a unified monotonic startup deadline from CF_BOOT_DEADLINE_EPOCH or wait budget (M12)."""
    raw_epoch = str(os.environ.get("CF_BOOT_DEADLINE_EPOCH") or "").strip()
    if raw_epoch:
        try:
            rem = float(raw_epoch) - time.time()
            return time.monotonic() + max(0.0, rem)
        except ValueError:
            pass
    raw_budget = str(
        os.environ.get("CF_BOOT_WAIT_SEC")
        or os.environ.get("CF_COLD_START_BUDGET_SEC")
        or _COLD_START_BUDGET_SEC
    ).strip()
    try:
        budget = float(raw_budget)
    except ValueError:
        budget = _COLD_START_BUDGET_SEC
    return time.monotonic() + max(1.0, budget)


def main(argv: list[str] | None = None) -> int:
    boot_deadline = _compute_boot_deadline()
    args = _parse_args(argv)
    if args.headless_server or os.environ.get("CF_HEADLESS_SERVER") == "1":
        from corpus_factory.server import main as headless_main

        headless_main()
        return 0

    enable_per_monitor_dpi_awareness()
    set_app_user_model_id(APP_USER_MODEL_ID)

    paths = build_runtime_paths()
    log_path = paths.logs_dir / "launcher.log"
    boot_log_path, boot_writer = configure_safe_stdio_and_boot_log(paths, "desktop")
    try:
        if time.monotonic() >= boot_deadline:
            append_boot_log(boot_log_path, "desktop", "ExitCode=5 boot deadline expired before preflight.")
            _show_native_message(
                "YB-Distill 启动超时 / Launch Timeout",
                "启动预算已耗尽，请查看 user_data\\logs\\desktop_boot.log。\n\n"
                "Startup deadline expired. See user_data\\logs\\desktop_boot.log.",
                is_error=True,
            )
            return 5
        try:
            verify_runtime_writable(paths.user_data_dir)
            paths.ensure_dirs()
        except Exception as exc:
            msg = (
                f"运行目录不可写或处于压缩包临时目录：\n{exc}\n\n"
                f"Runtime directory is not writable:\n{exc}"
            )
            append_boot_log(boot_log_path, "desktop", f"ExitCode=2 {exc}")
            _show_native_message("YB-Distill 启动失败 / Launch Failed", msg, is_error=True)
            return 2

        return _run_desktop_main(
            args,
            paths,
            log_path,
            boot_log_path,
            boot_writer=boot_writer,
            boot_deadline=boot_deadline,
        )
    except (SystemExit, KeyboardInterrupt):
        raise
    except BaseException:
        tb = traceback.format_exc()
        append_boot_log(boot_log_path, "desktop", f"未捕获启动异常 ExitCode=5:\n{tb}")
        _append_launcher_log(log_path, f"未捕获启动异常 ExitCode=5:\n{tb}")
        _show_native_message(
            "YB-Distill 启动异常 / Startup Crash",
            "桌面程序启动时发生未捕获异常，详情已记录至 user_data\\logs\\desktop_boot.log。\n\n"
            "An unexpected error occurred during startup. See user_data\\logs\\desktop_boot.log.",
            is_error=True,
        )
        return 5


def _run_desktop_main(
    args: argparse.Namespace,
    paths: RuntimePaths,
    log_path: Path,
    boot_log_path: Path,
    *,
    boot_writer: BootLogWriter | None = None,
    boot_deadline: float | None = None,
) -> int:
    if boot_writer is None:
        boot_writer = get_shared_boot_log_writer(boot_log_path)
    if boot_deadline is None:
        boot_deadline = _compute_boot_deadline()
    wv2_ver, preflight_err = run_webview2_preflight(paths)
    if preflight_err != 0:
        if preflight_err == 10:
            msg = (
                "未检测到可用的 Microsoft Edge WebView2 Runtime（需要版本 >= 86.0.622.0）。\n"
                "请安装 WebView2 Runtime 后重新启动 YB-Distill。\n\n"
                "Microsoft Edge WebView2 Runtime (>= 86.0.622.0) is required."
            )
        else:
            msg = (
                "桌面运行组件完整性校验失败，请重新解压完整便携包或检查杀毒软件隔离区。\n\n"
                "Desktop bridge integrity check failed. Please re-extract the package."
            )
        _append_launcher_log(log_path, f"预检失败 ExitCode={preflight_err}: {msg}")
        append_boot_log(boot_log_path, "desktop", f"预检失败 ExitCode={preflight_err}: {msg}")
        _show_native_message("YB-Distill 启动提示 / Launch Notice", msg, is_error=True)
        return preflight_err

    # Probe active legacy v1.0.x instances BEFORE taking locks
    try:
        probe_legacy_active_instance(paths.instance_file_path, paths.instance_id)
    except LegacyInstanceActiveError as exc:
        wake_rc = _try_wake_existing_desktop(paths, budget_sec=3.0)
        if wake_rc == 0:
            _append_launcher_log(log_path, "已唤醒运行中的同目录桌面实例。")
            append_boot_log(boot_log_path, "desktop", "Woke existing v1.1.0 desktop instance.")
            return 0
        detail_msg = _describe_instance_conflict(paths, str(exc))
        _append_launcher_log(log_path, f"检测到旧版或冲突实例在线：{exc}")
        append_boot_log(boot_log_path, "desktop", f"ExitCode=11 {exc}")
        _show_native_message("YB-Distill 实例冲突 / Instance Conflict", detail_msg, is_error=True)
        return 11

    mutex = NamedMutexGuard(paths.instance_id)
    if not mutex.acquire():
        wake_rc = _try_wake_existing_desktop(paths, budget_sec=_WAKE_BUDGET_SEC)
        if wake_rc == 0:
            _append_launcher_log(log_path, "已唤醒运行中的同目录桌面实例（Mutex）。")
            append_boot_log(boot_log_path, "desktop", "Woke existing desktop instance (Mutex).")
            mutex.release()
            return 0
        detail_msg = _describe_instance_conflict(paths, "同目录已有冲突实例持有运行互斥锁。")
        _append_launcher_log(log_path, "同目录已有冲突实例（headless 或旧版）在线。")
        append_boot_log(boot_log_path, "desktop", "ExitCode=11 mutex conflict")
        _show_native_message("YB-Distill 实例冲突 / Instance Conflict", detail_msg, is_error=True)
        mutex.release()
        return 11

    dir_lock = DataDirFileLock(paths.data_dir_lock_path)
    try:
        dir_lock.acquire()
    except LegacyInstanceActiveError as exc:
        detail_msg = _describe_instance_conflict(paths, str(exc))
        _append_launcher_log(log_path, f"LEGACY_INSTANCE_ACTIVE: {exc}")
        append_boot_log(boot_log_path, "desktop", f"ExitCode=11 {exc}")
        _show_native_message("YB-Distill 实例冲突 / Instance Conflict", detail_msg, is_error=True)
        mutex.release()
        return 11
    except OSError as exc:
        _append_launcher_log(log_path, f"目录锁被占用：{exc}")
        append_boot_log(boot_log_path, "desktop", f"ExitCode=11 dir lock busy: {exc}")
        _show_native_message(
            "YB-Distill 启动提示 / Launch Notice",
            "数据目录正被其他进程锁定，请关闭旧进程后重试。\n\nData directory is locked by another process.",
            is_error=True,
        )
        mutex.release()
        return 11

    webview2_dir = _compute_webview2_dir(paths)
    profile_lock = WebView2ProfileLock(webview2_dir)
    try:
        profile_lock.acquire()
    except OSError as exc:
        _append_launcher_log(log_path, f"WebView2 Profile 被占用：{exc}")
        append_boot_log(boot_log_path, "desktop", f"ExitCode=11 profile lock busy: {exc}")
        _show_native_message(
            "YB-Distill 启动提示 / Launch Notice",
            "桌面窗口配置目录正被占用，请关闭残留进程后重试。\n\nWebView2 profile directory is locked.",
            is_error=True,
        )
        dir_lock.release()
        mutex.release()
        return 11

    os.environ["WEBVIEW2_USER_DATA_FOLDER"] = str(webview2_dir)

    cfg = ConfigStore(paths)
    apply_cache_env(paths, model_cache_dir=cfg.get_model_cache_dir())
    preferred_port = int(args.port or os.environ.get("CF_PORT") or (cfg.get_internal().get("server") or {}).get("port") or 18765)
    sock = bind_available_socket(preferred_port, host="127.0.0.1", max_tries=30)
    bound_port = int(sock.getsockname()[1])
    url = f"http://127.0.0.1:{bound_port}"

    icon_path = paths.app_dir / "assets" / "yb_distill.ico"
    win_store = WindowStateStore(paths.user_data_dir / "window_state.json")
    monitors = enumerate_monitor_work_areas()
    init_rect = compute_safe_window_rect(win_store.load(), monitors)

    runtime_ref: dict[str, Any] = {
        "form": None,
        "webview_ctrl": None,
        "tray": None,
        "coordinator": None,
        "window": None,
        "server": None,
        "server_thread": None,
        "app": None,
        "guard": None,
        "navigated": False,
        "last_window_rect": dict(init_rect),
        "display_changed_handler": None,
        "boot_failed_reason": "",
        "boot_exit_code": 0,
        "nav_completed": False,
        "nav_source": "",
        "ui_ready": False,
        "window_ready": False,
        "barrier_ready_event": threading.Event(),
    }

    def _get_lang() -> str:
        try:
            ui_l = str((cfg.get_internal() or {}).get("ui_language") or "zh-CN")
            return "en" if ui_l == "en" else "zh-CN"
        except Exception:
            return "zh-CN"

    def _sta_invoke_async(fn: Any) -> None:
        form = runtime_ref.get("form")
        if form is None:
            return
        try:
            if form.IsDisposed or not form.IsHandleCreated:
                return
            import System  # type: ignore

            try:
                form.BeginInvoke(System.Action(fn))
            except TypeError:
                form.BeginInvoke(System.Func[System.Type](fn))
        except Exception as exc:
            _append_launcher_log(log_path, f"STA BeginInvoke 异常：{exc}")

    def _sta_invoke_sync(fn: Any) -> Any:
        form = runtime_ref.get("form")
        if form is None or form.IsDisposed or not form.IsHandleCreated:
            return fn()
        import System  # type: ignore

        holder: dict[str, Any] = {}

        def _wrap() -> None:
            try:
                holder["value"] = fn()
            except BaseException as exc:
                holder["error"] = exc

        if not form.InvokeRequired:
            return fn()
        try:
            form.Invoke(System.Action(_wrap))
        except TypeError:
            form.Invoke(System.Func[System.Type](_wrap))
        if "error" in holder:
            raise holder["error"]
        return holder.get("value")

    def _show_and_activate() -> dict[str, Any]:
        form = runtime_ref.get("form")
        if form is None or getattr(form, "IsDisposed", False) or not runtime_ref.get("window_ready"):
            return {
                "ok": False,
                "code": "DESKTOP_WINDOW_NOT_READY",
                "status_code": 503,
                "foreground_restricted": False,
            }
        restricted = False

        def _do() -> None:
            nonlocal restricted
            import System.Windows.Forms as WinForms  # type: ignore

            if form.IsDisposed:
                return
            if not form.Visible:
                form.Show()
            if form.WindowState == WinForms.FormWindowState.Minimized:
                form.WindowState = WinForms.FormWindowState.Normal
            form.BringToFront()
            form.Activate()
            try:
                hwnd = int(form.Handle.ToInt64())
                fg = ctypes.windll.user32.GetForegroundWindow()
                if int(fg or 0) != hwnd:
                    restricted = True
                    _flash_window_taskbar(hwnd)
            except Exception:
                pass

        _sta_invoke_async(_do)
        return {"ok": True, "foreground_restricted": restricted}

    def _hide_window() -> None:
        def _do() -> None:
            form = runtime_ref.get("form")
            if form is not None and not form.IsDisposed:
                form.Hide()

        _sta_invoke_async(_do)

    def _capture_window_state() -> None:
        form = runtime_ref.get("form")
        if form is None:
            return
        try:
            def _read_and_save() -> None:
                import System.Windows.Forms as WinForms  # type: ignore

                if form.IsDisposed:
                    return
                ws = form.WindowState
                if ws == WinForms.FormWindowState.Minimized:
                    return
                maximized = ws == WinForms.FormWindowState.Maximized
                bounds = form.RestoreBounds if maximized else form.Bounds
                rect = {
                    "x": int(bounds.X),
                    "y": int(bounds.Y),
                    "width": int(bounds.Width),
                    "height": int(bounds.Height),
                }
                live_mon = get_monitor_info_for_hwnd(int(form.Handle.ToInt64()))
                runtime_ref["last_window_rect"] = rect
                win_store.save(
                    rect,
                    minimized=False,
                    maximized=maximized,
                    restore_bounds=rect if maximized else None,
                    dpi_scale=float(live_mon.dpi_scale or 1.0),
                    monitor_device=str(live_mon.device_name or ""),
                )

            _sta_invoke_sync(_read_and_save)
        except Exception:
            pass

    def _hook_activate() -> dict[str, Any]:
        return _show_and_activate()

    def _hook_shutdown() -> dict[str, Any]:
        coord = runtime_ref.get("coordinator")
        if coord is None:
            return {"ok": False, "code": "NOT_READY"}
        return coord.request_idle_shutdown()

    app = create_app(
        runtime_paths=paths,
        require_session_token=True,
        bound_port=bound_port,
        desktop_hooks={"activate": _hook_activate, "shutdown": _hook_shutdown},
    )
    runtime_ref["app"] = app

    rec_report = getattr(app.state, "startup_recovery_report", {}) or {}
    if not rec_report.get("ok", True) and rec_report.get("code") == "DB_RECOVERY_REQUIRED":
        rec_err = str(rec_report.get("error") or "Database recovery required.")
        append_boot_log(boot_log_path, "desktop", f"DB_RECOVERY_REQUIRED: {rec_err}")
        _show_native_message(
            "YB-Distill 数据库恢复告警 / Database Recovery Required",
            f"检测到数据库处于待恢复保护态（DB_RECOVERY_REQUIRED），已禁用写入以防数据损坏。\n"
            f"详情：{rec_err}\n\n"
            "Database requires recovery; writes are locked until restored.",
            is_error=True,
        )

    def _cleanup_own_instance_files() -> None:
        if paths.instance_file_path.exists():
            try:
                cur = json.loads(paths.instance_file_path.read_text(encoding="utf-8-sig"))
                if int(cur.get("pid") or -1) == os.getpid():
                    paths.instance_file_path.unlink(missing_ok=True)
            except Exception:
                pass
        paths.wake_key_path.unlink(missing_ok=True)

    if time.monotonic() >= boot_deadline:
        _append_launcher_log(log_path, "启动预算已在数据库恢复/初始化阶段耗尽（未写实例文件）。")
        append_boot_log(boot_log_path, "desktop", "ExitCode=5 boot deadline expired before instance publish.")
        sock.close()
        profile_lock.release()
        dir_lock.release()
        mutex.release()
        _show_native_message(
            "YB-Distill 启动超时 / Launch Timeout",
            "内部服务启动前预算已耗尽，请查看 user_data\\logs\\desktop_boot.log。\n\n"
            "Startup deadline expired before backend start. See user_data\\logs\\desktop_boot.log.",
            is_error=True,
        )
        return 5

    # Persist wake key and initial instance descriptor
    _atomic_write_text(paths.wake_key_path, app.state.session_token_manager.wake_token)
    launch_nonce = str(os.environ.get("CF_LAUNCH_NONCE") or "").strip()
    instance_payload: dict[str, Any] = {
        "app_id": APP_ID,
        "version": __version__,
        "instance_id": paths.instance_id,
        "mode": "desktop",
        "pid": os.getpid(),
        "port": bound_port,
        "url": url,
        "server_ready": False,
        "window_ready": False,
        "launch_nonce": launch_nonce,
    }
    _atomic_write_json(paths.instance_file_path, instance_payload)

    uv_config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=bound_port,
        log_level="warning",
        use_colors=False,
        log_config=build_safe_uvicorn_log_config(),
    )
    server = uvicorn.Server(uv_config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    runtime_ref["server"] = server

    if time.monotonic() >= boot_deadline:
        _append_launcher_log(log_path, "启动预算已在 uvicorn 启动前耗尽。")
        append_boot_log(boot_log_path, "desktop", "ExitCode=5 boot deadline expired before uvicorn start.")
        _cleanup_own_instance_files()
        sock.close()
        profile_lock.release()
        dir_lock.release()
        mutex.release()
        _show_native_message(
            "YB-Distill 启动超时 / Launch Timeout",
            "内部服务启动前预算已耗尽，请查看 user_data\\logs\\desktop_boot.log。\n\n"
            "Startup deadline expired before backend start. See user_data\\logs\\desktop_boot.log.",
            is_error=True,
        )
        return 5

    srv_thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, name="yb-uvicorn", daemon=False)
    runtime_ref["server_thread"] = srv_thread
    srv_thread.start()

    start_deadline = boot_deadline
    while not server.started and time.monotonic() < start_deadline:
        if not srv_thread.is_alive():
            break
        time.sleep(0.05)

    if not server.started:
        _append_launcher_log(log_path, "内部 FastAPI 服务启动失败或超时。")
        append_boot_log(boot_log_path, "desktop", "ExitCode=5 internal FastAPI server failed to start.")
        try:
            server.should_exit = True
        except Exception:
            pass
        if srv_thread.is_alive():
            srv_thread.join(timeout=3.0)
        try:
            sock.close()
        except Exception:
            pass
        if not srv_thread.is_alive():
            _cleanup_own_instance_files()
            profile_lock.release()
            dir_lock.release()
            mutex.release()
        else:
            append_boot_log(boot_log_path, "desktop", "WARNING uvicorn thread still alive after timeout; locks retained")
        _show_native_message(
            "YB-Distill 启动失败 / Launch Failed",
            "内部本地服务启动失败或超时，请查看 user_data\\logs\\desktop_boot.log。\n\n"
            "Local backend failed to start. See user_data\\logs\\desktop_boot.log.",
            is_error=True,
        )
        return 5

    instance_payload["server_ready"] = True
    _atomic_write_json(paths.instance_file_path, instance_payload)
    _append_launcher_log(log_path, f"内部服务就绪 v{__version__} pid={os.getpid()} url={url} wv2={wv2_ver}")
    append_boot_log(boot_log_path, "desktop", f"server ready v{__version__} pid={os.getpid()} url={url} wv2={wv2_ver}")

    def _stop_douyin_verify(timeout: float) -> bool:
        try:
            engine = getattr(app.state, "job_engine", None)
            dy = (engine.adapters or {}).get("douyin") if engine is not None else None
            if dy is not None and hasattr(dy, "stop_manual_verification"):
                res = dy.stop_manual_verification(wait_timeout=timeout)
                return True if res is None else bool(res)
            return True
        except Exception as exc:
            append_boot_log(boot_log_path, "desktop", f"douyin stop error: {exc}")
            return False

    def _stop_youtube_browser(timeout: float) -> bool:
        try:
            mgr = getattr(app.state, "youtube_browser_auth", None)
            if mgr is not None and hasattr(mgr, "close"):
                res = mgr.close(wait_timeout=timeout)
                return True if not isinstance(res, dict) else bool(res.get("stopped", True))
            return True
        except Exception as exc:
            append_boot_log(boot_log_path, "desktop", f"youtube browser stop error: {exc}")
            return False

    def _prompt_close_choice(active_ops: list[dict[str, Any]], lang: str, on_choice: Any) -> None:
        def _show_dlg() -> None:
            import System.Windows.Forms as WinForms  # type: ignore

            title = "YB-Distill"
            if lang == "en":
                msg = (
                    f"{len(active_ops)} task(s) are currently running.\n\n"
                    "Yes: Minimize to system tray and keep running\n"
                    "No: Stop tasks and exit\n"
                    "Cancel: Return to window"
                )
            else:
                msg = (
                    f"当前仍有 {len(active_ops)} 项任务正在运行。\n\n"
                    "是(Y)：最小化到系统托盘继续后台运行\n"
                    "否(N)：停止当前任务并彻底退出\n"
                    "取消：返回主界面"
                )
            res = WinForms.MessageBox.Show(
                runtime_ref.get("form"),
                msg,
                title,
                WinForms.MessageBoxButtons.YesNoCancel,
                WinForms.MessageBoxIcon.Question,
            )
            if res == WinForms.DialogResult.Yes:
                on_choice("minimize")
            elif res == WinForms.DialogResult.No:
                on_choice("stop_and_exit")
            else:
                on_choice("cancel")

        _sta_invoke_async(_show_dlg)

    def _prompt_drain_blocked(still_ops: list[dict[str, Any]], lingering_pids: list[int], lang: str, on_decision: Any) -> None:
        def _show_dlg() -> None:
            import System.Windows.Forms as WinForms  # type: ignore

            title = "YB-Distill"
            coord_ref = runtime_ref.get("coordinator")
            reasons = list(getattr(coord_ref, "last_block_reasons", []) or [])
            elapsed = float(getattr(coord_ref, "drain_elapsed_sec", 0.0) or 0.0)
            msg = format_drain_blocked_summary(still_ops, lingering_pids, reasons, elapsed, lang)
            res = WinForms.MessageBox.Show(
                runtime_ref.get("form"),
                msg,
                title,
                WinForms.MessageBoxButtons.AbortRetryIgnore,
                WinForms.MessageBoxIcon.Warning,
            )
            if res == WinForms.DialogResult.Retry:
                on_decision("wait_more")
            elif res == WinForms.DialogResult.Abort:
                on_decision("force_exit")
            else:
                on_decision("return_readonly")

        _sta_invoke_async(_show_dlg)

    def _unsubscribe_display_events() -> None:
        handler = runtime_ref.get("display_changed_handler")
        if handler is None:
            return
        try:
            import Microsoft.Win32 as Win32  # type: ignore

            Win32.SystemEvents.DisplaySettingsChanged -= handler
        except Exception:
            pass
        runtime_ref["display_changed_handler"] = None

    def _finalize_sta_close() -> None:
        def _do() -> None:
            _unsubscribe_display_events()
            tray = runtime_ref.get("tray")
            if tray is not None:
                tray.dispose_on_sta()
            # Strictly approve final close ONLY after STA disposed NotifyIcon (P1-03)
            coordinator.approve_final_close()
            form = runtime_ref.get("form")
            if form is not None and not form.IsDisposed:
                form.Close()

        _sta_invoke_async(_do)

    coordinator = DesktopCloseCoordinator(
        active_work_registry=app.state.active_work_registry,
        proc_manager=app.state.proc_manager,
        uvicorn_server=server,
        uvicorn_thread=srv_thread,
        db=app.state.db,
        paths=paths,
        douyin_stop_fn=_stop_douyin_verify,
        youtube_browser_stop_fn=_stop_youtube_browser,
        save_window_state_fn=_capture_window_state,
        hide_window_fn=_hide_window,
        show_window_fn=_show_and_activate,
        update_tray_fn=lambda txt: runtime_ref["tray"].set_tooltip(txt) if runtime_ref.get("tray") else None,
        prompt_close_choice_fn=_prompt_close_choice,
        prompt_drain_blocked_fn=_prompt_drain_blocked,
        finalize_sta_close_fn=_finalize_sta_close,
        lang_getter=_get_lang,
    )
    runtime_ref["coordinator"] = coordinator

    def _maybe_publish_window_ready() -> None:
        if runtime_ref["boot_failed_reason"] or runtime_ref["window_ready"]:
            return
        if not (runtime_ref.get("nav_completed") and runtime_ref.get("ui_ready")):
            return
        if time.monotonic() >= boot_deadline:
            _abort_boot_and_exit("桌面窗口就绪超出启动预算截止时间。", 5)
            return
        if not bridge._origin_ok():
            _abort_boot_and_exit(f"桥接来源校验未通过：{runtime_ref.get('nav_source')}", 5)
            return
        runtime_ref["window_ready"] = True
        instance_payload["window_ready"] = True
        _atomic_write_json(paths.instance_file_path, instance_payload)
        _append_launcher_log(log_path, "桌面窗口屏障与前端业务初始化全部就绪 window_ready=True")
        append_boot_log(boot_log_path, "desktop", f"window_ready=True source={runtime_ref.get('nav_source')}")
        runtime_ref["barrier_ready_event"].set()

    def _on_ui_ready(_detail: dict[str, Any]) -> None:
        runtime_ref["ui_ready"] = True
        _maybe_publish_window_ready()

    def _on_ui_boot_failed(reason: str) -> None:
        if runtime_ref.get("ui_ready"):
            append_boot_log(boot_log_path, "desktop", f"ignored post-ready ui error: {reason}")
            return
        _abort_boot_and_exit(f"前端桥接初始化失败：{reason}", 5)

    bridge = DesktopBridge(
        app=app,
        bound_port=bound_port,
        webview2_version=wv2_ver,
        get_current_url_fn=lambda: str(window.get_current_url() or ""),
        allows_dialogs_fn=coordinator.allows_native_dialogs,
        sta_call_fn=_sta_invoke_sync,
        on_ui_ready_fn=_on_ui_ready,
        on_ui_boot_failed_fn=_on_ui_boot_failed,
    )
    guard = DesktopNavigationGuard(bound_port=bound_port, open_external_fn=bridge.open_external_url)
    runtime_ref["guard"] = guard

    import webview  # type: ignore

    # Blank placeholder HTML initialization barrier (RFC P2-06): never pass app URL here.
    # Pre-compensate physical_px bounds to DIPs so BrowserForm.__init__ opens at the right size/center in one step.
    create_args = compute_pywebview_create_args(
        init_rect,
        winforms_scale_factor=get_winforms_scale_factor(),
    )
    window = webview.create_window(
        title="YB-Distill",
        html=_BLANK_PLACEHOLDER_HTML,
        js_api=bridge,
        x=create_args["x"],
        y=create_args["y"],
        width=create_args["width"],
        height=create_args["height"],
        min_size=create_args["min_size"],
        maximized=create_args["maximized"],
        resizable=True,
    )
    runtime_ref["window"] = window
    window.events.closing += coordinator.handle_closing_event

    def _get_tray_status() -> str:
        ops = app.state.active_work_registry.snapshot()
        lang = _get_lang()
        if ops:
            return truncate_tray_text(
                f"Running {len(ops)} task(s)" if lang == "en" else f"正在运行 {len(ops)} 项任务"
            )
        return truncate_tray_text("Idle" if lang == "en" else "待命")

    def _reclamp_to_current_monitor() -> None:
        try:
            import System.Drawing as Drawing  # type: ignore
            import System.Windows.Forms as WinForms  # type: ignore

            native_form = runtime_ref.get("form")
            if native_form is None or native_form.IsDisposed:
                return
            if native_form.WindowState == WinForms.FormWindowState.Minimized:
                return
            monitors_now = enumerate_monitor_work_areas()
            hwnd = int(native_form.Handle.ToInt64())
            live_mon = get_monitor_info_for_hwnd(hwnd)
            maximized = native_form.WindowState == WinForms.FormWindowState.Maximized
            b = native_form.RestoreBounds if maximized else native_form.Bounds
            saved_snap = {
                "schema_version": SCHEMA_VERSION,
                "coord_unit": COORD_UNIT,
                "x": int(b.X),
                "y": int(b.Y),
                "width": int(b.Width),
                "height": int(b.Height),
                "maximized": maximized,
                "dpi_scale": float(live_mon.dpi_scale or 1.0),
                "monitor_device": str(live_mon.device_name or ""),
            }
            clamped = compute_safe_window_rect(saved_snap, monitors_now)
            native_form.MinimumSize = Drawing.Size(int(clamped["eff_min_w"]), int(clamped["eff_min_h"]))
            if not maximized and clamped.get("reset_reason"):
                native_form.Bounds = Drawing.Rectangle(
                    int(clamped["x"]),
                    int(clamped["y"]),
                    int(clamped["width"]),
                    int(clamped["height"]),
                )
            _capture_window_state()
        except Exception as exc:
            append_boot_log(boot_log_path, "desktop", f"dynamic monitor reclamp note: {exc}")

    boot_abort_lock = threading.Lock()

    def _abort_boot_and_exit(reason: str, exit_code: int = 5) -> None:
        with boot_abort_lock:
            if runtime_ref["boot_failed_reason"]:
                return
            runtime_ref["boot_failed_reason"] = reason
            runtime_ref["boot_exit_code"] = int(exit_code)
        # 1. Record diagnostics safely
        try:
            _append_launcher_log(log_path, f"桌面启动屏障失败 ExitCode={exit_code}: {reason}")
            append_boot_log(boot_log_path, "desktop", f"boot barrier failed ExitCode={exit_code}: {reason}")
        except Exception:
            pass
        # 2. ALWAYS release barrier, stop backend, close window/tray, and clean own instance files BEFORE any blocking dialog (H04)
        runtime_ref["barrier_ready_event"].set()
        try:
            server.should_exit = True
        except Exception:
            pass
        if srv_thread.is_alive():
            srv_thread.join(timeout=3.0)

        def _force_close_form() -> None:
            _unsubscribe_display_events()
            tray = runtime_ref.get("tray")
            if tray is not None:
                tray.dispose_on_sta()
            form = runtime_ref.get("form")
            if form is not None and not form.IsDisposed:
                try:
                    window.events.closing -= coordinator.handle_closing_event
                except Exception:
                    pass
                form.Close()

        if runtime_ref.get("form") is not None:
            _sta_invoke_async(_force_close_form)
        else:
            # Blank placeholder timeout fallback: destroy pywebview window & exit open WinForms loop
            try:
                window.events.closing -= coordinator.handle_closing_event
            except Exception:
                pass
            try:
                window.destroy()
            except Exception:
                pass
            try:
                import System.Windows.Forms as WinForms  # type: ignore

                for f in list(WinForms.Application.OpenForms):
                    try:
                        f.Close()
                    except Exception:
                        pass
                WinForms.Application.Exit()
            except Exception:
                pass
        if not srv_thread.is_alive():
            _cleanup_own_instance_files()
        # 3. Present synchronous user notice last so a hanging MessageBoxW never stalls shutdown/cleanup
        try:
            log_note_zh = "Logs: user_data\\logs\\desktop_boot.log"
            if getattr(boot_writer, "write_failed", False):
                log_note_zh = f"注意：启动日志未能写入（{boot_writer.last_error}）"
            _show_native_message(
                "YB-Distill 启动失败 / Launch Failed",
                f"独立桌面窗口初始化失败，已中止启动：\n{reason}\n\n"
                f"Desktop initialization failed:\n{reason}\n"
                f"{log_note_zh}",
                is_error=True,
            )
        except Exception:
            pass

    def _on_boot_page_ready(src_url: str) -> None:
        if runtime_ref["boot_failed_reason"]:
            return
        if not bridge._origin_ok():
            _abort_boot_and_exit(f"桥接来源校验未通过：{src_url}", 5)
            return
        runtime_ref["nav_completed"] = True
        runtime_ref["nav_source"] = src_url
        append_boot_log(boot_log_path, "desktop", f"navigation completed source={src_url}, awaiting UI ready")
        _maybe_publish_window_ready()

    def _install_barrier_and_navigate() -> None:
        if runtime_ref.get("navigated"):
            return
        import System.Drawing as Drawing  # type: ignore

        native_form = runtime_ref.get("form")
        # Step 4 fail-closed: UDF verification, remove default handler, attach NavigationCompleted barrier
        _wv_ctrl, core = _install_webview2_barrier_core(
            native_form=native_form,
            webview2_dir=webview2_dir,
            bound_port=bound_port,
            guard=guard,
            on_boot_ready=_on_boot_page_ready,
            on_boot_failed=lambda msg: _abort_boot_and_exit(msg, 5),
            log_path=log_path,
            boot_log_path=boot_log_path,
        )

        # Re-apply exact physical pixel MinimumSize & Bounds (avoid winforms.py scale_factor double-scaling)
        try:
            native_form.MinimumSize = Drawing.Size(int(init_rect["eff_min_w"]), int(init_rect["eff_min_h"]))
            if not init_rect.get("maximized", False):
                native_form.Bounds = Drawing.Rectangle(
                    int(init_rect["x"]),
                    int(init_rect["y"]),
                    int(init_rect["width"]),
                    int(init_rect["height"]),
                )
            if init_rect.get("reset_reason"):
                _capture_window_state()
        except Exception as exc:
            _append_launcher_log(log_path, f"校正物理像素窗口尺寸提示：{exc}")

        # Dynamic display / DPI listeners (P2-07)
        try:
            native_form.Shown += lambda _s, _e: _reclamp_to_current_monitor()
            native_form.ResizeEnd += lambda _s, _e: _capture_window_state()
            if hasattr(native_form, "DpiChanged"):
                native_form.DpiChanged += lambda _s, _e: _reclamp_to_current_monitor()
            import Microsoft.Win32 as Win32  # type: ignore

            def _on_display_changed(_s: Any, _e: Any) -> None:
                _sta_invoke_async(_reclamp_to_current_monitor)

            Win32.SystemEvents.DisplaySettingsChanged += _on_display_changed
            runtime_ref["display_changed_handler"] = _on_display_changed
        except Exception as exc:
            append_boot_log(boot_log_path, "desktop", f"display listener attach note: {exc}")

        # Taskbar icon & AppUserModelID
        try:
            if icon_path.is_file():
                native_form.Icon = Drawing.Icon(str(icon_path.resolve()))
            bind_window_taskbar_identity(int(native_form.Handle.ToInt64()), icon_path, APP_USER_MODEL_ID)
        except Exception:
            pass

        # Initialize STA system tray
        tray = DesktopTrayController(
            form=native_form,
            icon_path=icon_path,
            coordinator=coordinator,
            on_show=_show_and_activate,
            get_status_text=_get_tray_status,
            lang_getter=_get_lang,
        )
        tray.init_on_sta()
        runtime_ref["tray"] = tray

        # Issue single-use <boot_ticket> (TTL=30s) and navigate; window_ready is set ONLY in NavigationCompleted!
        ticket = app.state.session_token_manager.issue_boot_ticket()
        boot_url = f"http://127.0.0.1:{bound_port}/_desktop_boot?ticket={ticket}"
        runtime_ref["navigated"] = True
        core.Navigate(boot_url)

    # Never access WinForms/WebView2 COM properties from this background thread!
    def _startup_func() -> None:
        try:
            rem_loaded = boot_deadline - time.monotonic()
            if rem_loaded <= 0 or not window.events.loaded.wait(timeout=rem_loaded):
                _abort_boot_and_exit("等待空白占位页 loaded 事件超时。", 5)
                return
            native_form = getattr(window, "native", None)
            if native_form is None:
                _abort_boot_and_exit("空白页加载完成但 native_form 仍为空。", 5)
                return
            runtime_ref["form"] = native_form
            _sta_invoke_sync(_install_barrier_and_navigate)
            rem_ready = boot_deadline - time.monotonic()
            if rem_ready <= 0 or not runtime_ref["barrier_ready_event"].wait(timeout=rem_ready):
                _abort_boot_and_exit("等待受信任启动页与前端业务初始化就绪超时。", 5)
        except Exception as exc:
            _append_launcher_log(log_path, f"空白占位页屏障异常：\n{traceback.format_exc()}")
            append_boot_log(boot_log_path, "desktop", f"barrier exception:\n{traceback.format_exc()}")
            _abort_boot_and_exit(str(exc), 5)

    try:
        # Python main thread MUST call webview.start() (pywebview 6.1 requirement)
        webview.start(
            func=_startup_func,
            gui="edgechromium",
            private_mode=False,
            storage_path=str(webview2_dir),
            debug=False,
        )
    finally:
        _unsubscribe_display_events()
        try:
            yt_mgr = getattr(app.state, "youtube_browser_auth", None)
            if yt_mgr is not None and hasattr(yt_mgr, "close"):
                yt_mgr.close(wait_timeout=2.0)
        except Exception:
            pass
        if runtime_ref["boot_failed_reason"]:
            try:
                server.should_exit = True
            except Exception:
                pass
            if srv_thread.is_alive():
                srv_thread.join(timeout=3.0)
            if not srv_thread.is_alive():
                if paths.instance_file_path.exists():
                    try:
                        cur = json.loads(paths.instance_file_path.read_text(encoding="utf-8-sig"))
                        if int(cur.get("pid") or -1) == os.getpid():
                            paths.instance_file_path.unlink(missing_ok=True)
                    except Exception:
                        pass
                paths.wake_key_path.unlink(missing_ok=True)
                profile_lock.release()
                dir_lock.release()
                mutex.release()
            return int(runtime_ref["boot_exit_code"] or 5)
        if coordinator.can_release_process_locks():
            profile_lock.release()
            dir_lock.release()
            mutex.release()
            _append_launcher_log(log_path, f"桌面主进程已安全退出 pid={os.getpid()} state={coordinator.state.value}")
            append_boot_log(boot_log_path, "desktop", f"exited cleanly pid={os.getpid()} state={coordinator.state.value}")
        else:
            _append_launcher_log(
                log_path,
                f"警告：主循环返回时处于 {coordinator.state.value}，未提前释放锁。",
            )
            append_boot_log(boot_log_path, "desktop", f"WARNING returned in state={coordinator.state.value}, locks retained")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
