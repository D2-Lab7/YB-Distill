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
from corpus_factory.security import bind_available_socket
from corpus_factory.web import create_app
from corpus_factory.window_state import (
    APP_USER_MODEL_ID,
    WindowStateStore,
    bind_window_taskbar_identity,
    compute_safe_window_rect,
    enable_per_monitor_dpi_awareness,
    enumerate_monitor_work_areas,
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
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            expected_hashes = manifest.get("desktop_bridge_sha256") or {}
            mapping = {
                "Python.Runtime.dll": pn_dll,
                "ClrLoader.dll": clr_dll,
                "WebView2Loader.dll": loader_dll,
            }
            for key, fp in mapping.items():
                exp = str(expected_hashes.get(key) or "").strip().lower()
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
                        return 0
            except Exception:
                pass
        time.sleep(0.2)
    return 11


def _show_native_message(title: str, message: str, *, is_error: bool = True) -> None:
    if os.environ.get("CF_HEADLESS_LAUNCHER") == "1" or sys.platform != "win32":
        sys.stderr.write(f"[{title}] {message}\n")
        return
    try:
        ctypes.windll.user32.MessageBoxW(None, message, title, 0x30 if is_error else 0x40)
    except Exception:
        sys.stderr.write(f"[{title}] {message}\n")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="YB-Distill Desktop Shell")
    parser.add_argument("--headless-server", action="store_true", help="Run headless HTTP server only")
    parser.add_argument("--port", type=int, default=0, help="Preferred localhost port")
    parser.add_argument("--no-browser", action="store_true", help="Unused in desktop mode")
    return parser.parse_args(argv)


def _compute_webview2_dir(paths: RuntimePaths) -> Path:
    return (paths.profile_dir / "webview2").resolve()


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.headless_server or os.environ.get("CF_HEADLESS_SERVER") == "1":
        from corpus_factory.server import main as headless_main

        headless_main()
        return 0

    enable_per_monitor_dpi_awareness()
    set_app_user_model_id(APP_USER_MODEL_ID)

    paths = build_runtime_paths()
    log_path = paths.logs_dir / "launcher.log"
    try:
        verify_runtime_writable(paths.user_data_dir)
        paths.ensure_dirs()
    except Exception as exc:
        _show_native_message("YB-Distill 启动提示", str(exc), is_error=True)
        return 2

    if os.environ.get("CF_REDIRECT_STDIO_TO_LOG") == "1" or sys.stdout is None or sys.stderr is None:
        log_fh = log_path.open("a", encoding="utf-8", buffering=1)
        sys.stdout = log_fh
        sys.stderr = log_fh

    wv2_ver, preflight_err = run_webview2_preflight(paths)
    if preflight_err != 0:
        if preflight_err == 10:
            msg = (
                "未检测到可用的 Microsoft Edge WebView2 Runtime（需要版本 >= 86.0.622.0）。\n"
                "请安装 WebView2 Runtime 后重新启动 YB-Distill。"
            )
        else:
            msg = "桌面运行组件完整性校验失败，请重新解压完整便携包或检查杀毒软件隔离区。"
        _append_launcher_log(log_path, f"预检失败 ExitCode={preflight_err}: {msg}")
        _show_native_message("YB-Distill 启动提示", msg, is_error=True)
        return preflight_err

    # Probe active legacy v1.0.x instances BEFORE taking locks
    try:
        probe_legacy_active_instance(paths.instance_file_path, paths.instance_id)
    except LegacyInstanceActiveError as exc:
        # Check if it's actually a v1.1.0 desktop instance we can wake up
        wake_rc = _try_wake_existing_desktop(paths, budget_sec=3.0)
        if wake_rc == 0:
            _append_launcher_log(log_path, "已唤醒运行中的同目录桌面实例。")
            return 0
        _append_launcher_log(log_path, f"检测到旧版或冲突实例在线：{exc}")
        _show_native_message("YB-Distill 启动提示", str(exc), is_error=True)
        return 11

    mutex = NamedMutexGuard(paths.instance_id)
    if not mutex.acquire():
        wake_rc = _try_wake_existing_desktop(paths, budget_sec=_WAKE_BUDGET_SEC)
        if wake_rc == 0:
            _append_launcher_log(log_path, "已唤醒运行中的同目录桌面实例（Mutex）。")
            mutex.release()
            return 0
        _append_launcher_log(log_path, "同目录已有冲突实例（headless 或旧版）在线。")
        _show_native_message("YB-Distill 启动提示", "数据目录正被其他 YB-Distill 实例占用，请先关闭已有实例。", is_error=True)
        mutex.release()
        return 11

    dir_lock = DataDirFileLock(paths.data_dir_lock_path)
    try:
        dir_lock.acquire()
    except LegacyInstanceActiveError as exc:
        _append_launcher_log(log_path, f"LEGACY_INSTANCE_ACTIVE: {exc}")
        _show_native_message("YB-Distill 启动提示", str(exc), is_error=True)
        mutex.release()
        return 11
    except OSError as exc:
        _append_launcher_log(log_path, f"目录锁被占用：{exc}")
        _show_native_message("YB-Distill 启动提示", "数据目录正被其他进程锁定，请稍后重试。", is_error=True)
        mutex.release()
        return 11

    webview2_dir = _compute_webview2_dir(paths)
    profile_lock = WebView2ProfileLock(webview2_dir)
    try:
        profile_lock.acquire()
    except OSError as exc:
        _append_launcher_log(log_path, f"WebView2 Profile 被占用：{exc}")
        _show_native_message("YB-Distill 启动提示", "桌面窗口配置目录正被占用，请关闭残留进程后重试。", is_error=True)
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
        if form is None:
            return {"ok": True, "foreground_restricted": False}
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
                runtime_ref["last_window_rect"] = rect
                win_store.save(
                    rect,
                    minimized=False,
                    maximized=maximized,
                    restore_bounds=rect if maximized else None,
                    dpi_scale=float(init_rect.get("dpi_scale") or 1.0),
                    monitor_device=str(init_rect.get("monitor_device") or ""),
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

    # Persist wake key and initial instance descriptor
    _atomic_write_text(paths.wake_key_path, app.state.session_token_manager.wake_token)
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
    }
    _atomic_write_json(paths.instance_file_path, instance_payload)

    uv_config = uvicorn.Config(app, host="127.0.0.1", port=bound_port, log_level="warning")
    server = uvicorn.Server(uv_config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    runtime_ref["server"] = server

    srv_thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, name="yb-uvicorn", daemon=False)
    runtime_ref["server_thread"] = srv_thread
    srv_thread.start()

    start_deadline = time.monotonic() + _COLD_START_BUDGET_SEC
    while not server.started and time.monotonic() < start_deadline:
        if not srv_thread.is_alive():
            break
        time.sleep(0.05)

    if not server.started:
        _append_launcher_log(log_path, "内部 FastAPI 服务启动失败或超时。")
        sock.close()
        profile_lock.release()
        dir_lock.release()
        mutex.release()
        return 5

    instance_payload["server_ready"] = True
    _atomic_write_json(paths.instance_file_path, instance_payload)
    _append_launcher_log(log_path, f"内部服务就绪 v{__version__} pid={os.getpid()} url={url} wv2={wv2_ver}")

    def _stop_douyin_verify(timeout: float) -> None:
        try:
            engine = getattr(app.state, "job_engine", None)
            dy = (engine.adapters or {}).get("douyin") if engine is not None else None
            if dy is not None and hasattr(dy, "stop_manual_verification"):
                dy.stop_manual_verification(wait_timeout=timeout)
        except Exception:
            pass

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
            if lang == "en":
                msg = (
                    f"Shutdown timed out while waiting for {len(still_ops)} task(s) / PIDs {lingering_pids}.\n\n"
                    "Retry: Wait another 15 seconds\n"
                    "Ignore: Return to window (locks remain held)\n"
                    "Abort: Force terminate child processes and exit"
                )
            else:
                msg = (
                    f"退出排空超时：仍有 {len(still_ops)} 项任务或进程 {lingering_pids} 未结束。\n"
                    "（为保护数据安全，锁文件未释放。）\n\n"
                    "重试：继续等待 15 秒排空\n"
                    "忽略：回到只读告警界面\n"
                    "中止：强杀受管子进程后立即退出"
                )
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

    def _finalize_sta_close() -> None:
        def _do() -> None:
            tray = runtime_ref.get("tray")
            if tray is not None:
                tray.dispose_on_sta()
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

    bridge = DesktopBridge(
        app=app,
        bound_port=bound_port,
        webview2_version=wv2_ver,
        get_current_url_fn=lambda: str(window.get_current_url() or ""),
        allows_dialogs_fn=coordinator.allows_native_dialogs,
        sta_call_fn=_sta_invoke_sync,
    )
    guard = DesktopNavigationGuard(bound_port=bound_port, open_external_fn=bridge.open_external_url)
    runtime_ref["guard"] = guard

    import webview  # type: ignore

    # Blank placeholder HTML initialization barrier (RFC P2-06): never pass app URL here.
    window = webview.create_window(
        title="YB-Distill",
        html=_BLANK_PLACEHOLDER_HTML,
        js_api=bridge,
        x=int(init_rect["x"]),
        y=int(init_rect["y"]),
        width=int(init_rect["width"]),
        height=int(init_rect["height"]),
        min_size=(int(init_rect["eff_min_w"]), int(init_rect["eff_min_h"])),
        maximized=bool(init_rect.get("maximized", False)),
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

    def _install_barrier_and_navigate() -> None:
        if runtime_ref.get("navigated"):
            return
        import System.Drawing as Drawing  # type: ignore

        native_form = runtime_ref.get("form")
        if native_form is None:
            _append_launcher_log(log_path, "WebView2 Step 4 失败：native_form 为空。")
            return
        browser_obj = getattr(native_form, "browser", None)
        wv_ctrl = getattr(browser_obj, "webview", None) if browser_obj is not None else getattr(native_form, "webview", None)

        # Step 4: Verify CoreWebView2 & isolated UserDataFolder (strictly on STA thread)
        if wv_ctrl is None or getattr(wv_ctrl, "CoreWebView2", None) is None:
            _append_launcher_log(log_path, "WebView2 Step 4 失败：CoreWebView2 未初始化。")
            return
        core = wv_ctrl.CoreWebView2
        actual_udf = str(core.Environment.UserDataFolder or "")
        if actual_udf and Path(actual_udf).resolve() != webview2_dir.resolve():
            _append_launcher_log(log_path, f"WebView2 UserDataFolder 不符：expected={webview2_dir} actual={actual_udf}")

        # Remove pywebview 6.1 default NewWindowRequested handler before mounting unique guard
        if browser_obj is not None and hasattr(browser_obj, "on_new_window_request"):
            try:
                core.NewWindowRequested -= browser_obj.on_new_window_request
            except Exception as exc:
                _append_launcher_log(log_path, f"解除默认 NewWindowRequested 提示：{exc}")
        wv_ctrl.NavigationStarting += guard.on_navigation_starting
        core.NewWindowRequested += guard.on_new_window_requested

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
        except Exception as exc:
            _append_launcher_log(log_path, f"校正物理像素窗口尺寸提示：{exc}")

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

        # Now issue single-use <boot_ticket> (TTL=30s) and navigate to /_desktop_boot
        ticket = app.state.session_token_manager.issue_boot_ticket()
        boot_url = f"http://127.0.0.1:{bound_port}/_desktop_boot?ticket={ticket}"
        runtime_ref["navigated"] = True
        core.Navigate(boot_url)

        # Mark window_ready after navigation kick-off
        instance_payload["window_ready"] = True
        _atomic_write_json(paths.instance_file_path, instance_payload)
        _append_launcher_log(log_path, "桌面窗口屏障就绪并完成授权导航 window_ready=True")

    # Never access WinForms/WebView2 COM properties from this background thread!
    def _startup_func() -> None:
        try:
            loaded_ok = window.events.loaded.wait(timeout=_COLD_START_BUDGET_SEC)
            if not loaded_ok:
                _append_launcher_log(log_path, "等待空白占位页 loaded 事件超时。")
                return
            native_form = getattr(window, "native", None)
            if native_form is None:
                _append_launcher_log(log_path, "空白页加载完成但 native_form 仍为空。")
                return
            runtime_ref["form"] = native_form
            _sta_invoke_sync(_install_barrier_and_navigate)
        except Exception:
            _append_launcher_log(log_path, f"空白占位页屏障异常：\n{traceback.format_exc()}")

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
        if coordinator.can_release_process_locks():
            profile_lock.release()
            dir_lock.release()
            mutex.release()
            _append_launcher_log(log_path, f"桌面主进程已安全退出 pid={os.getpid()} state={coordinator.state.value}")
        else:
            _append_launcher_log(
                log_path,
                f"警告：主循环返回时处于 {coordinator.state.value}，未提前释放锁。",
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
