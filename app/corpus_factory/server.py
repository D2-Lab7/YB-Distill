"""Headless server launcher with single-instance locking, legacy v1.0.x probe, and port fallback."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import sys
import traceback
import webbrowser
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path

import httpx
import uvicorn

from corpus_factory import APP_ID, __version__
from corpus_factory.config import ConfigStore
from corpus_factory.paths import (
    DataDirFileLock,
    LegacyInstanceActiveError,
    apply_cache_env,
    build_runtime_paths,
    probe_legacy_active_instance,
    verify_runtime_writable,
)
from corpus_factory.security import (
    append_boot_log,
    bind_available_socket,
    build_safe_uvicorn_log_config,
    configure_safe_stdio_and_boot_log,
)
from corpus_factory.web import create_app

_ERROR_ALREADY_EXISTS = 183


def _append_launcher_log(log_path: Path, message: str) -> None:
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] [server] {message}\n")
    except Exception:
        pass


def _probe_existing_instance(instance_file: Path, expected_id: str) -> tuple[str, str]:
    """Return (url, mode) if a live same-directory instance responds to /api/health."""
    if not instance_file.is_file():
        return "", ""
    try:
        info = json.loads(instance_file.read_text(encoding="utf-8-sig"))
        url = str(info.get("url") or "").rstrip("/")
        mode = str(info.get("mode") or "headless")
        if not url:
            return "", mode
        with httpx.Client(trust_env=False, timeout=1.0) as client:
            resp = client.get(f"{url}/api/health")
            if resp.status_code == 200:
                data = resp.json()
                if data.get("app_id") == APP_ID and data.get("instance_id") == expected_id:
                    return url, mode
    except Exception:
        return "", ""
    return "", ""


def _acquire_named_mutex(instance_id: str) -> tuple[int | None, bool]:
    if sys.platform != "win32":
        return None, True
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.SetLastError(0)
    handle = kernel32.CreateMutexW(None, True, f"Local\\YBDistill_{instance_id}")
    err = kernel32.GetLastError()
    if not handle:
        return None, False
    return int(handle), err != _ERROR_ALREADY_EXISTS


def _release_named_mutex(handle: int | None, created_new: bool) -> None:
    if sys.platform != "win32" or not handle:
        return
    kernel32 = ctypes.windll.kernel32
    try:
        if created_new:
            kernel32.ReleaseMutex(wintypes.HANDLE(handle))
    except Exception:
        pass
    try:
        kernel32.CloseHandle(wintypes.HANDLE(handle))
    except Exception:
        pass


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="YB-Distill Headless Server")
    parser.add_argument("--headless-server", action="store_true", help="Run in headless HTTP mode")
    parser.add_argument("--port", type=int, default=0, help="Preferred localhost port")
    parser.add_argument("--no-browser", action="store_true", help="Do not open system browser")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    paths = build_runtime_paths()
    verify_runtime_writable(paths.user_data_dir)
    paths.ensure_dirs()
    log_path = paths.logs_dir / "launcher.log"
    boot_log_path, _boot_writer = configure_safe_stdio_and_boot_log(paths, "server")

    existing_url, existing_mode = _probe_existing_instance(paths.instance_file_path, paths.instance_id)
    if existing_url:
        if existing_mode == "desktop":
            msg = f"检测到同目录桌面版实例正在运行，拒绝启动无头服务（ExitCode=11）：{existing_url}"
            _append_launcher_log(log_path, msg)
            append_boot_log(boot_log_path, "server", msg)
            print(f"[YB-Distill] {msg}", file=sys.stderr)
            raise SystemExit(11)
        if not args.no_browser and os.environ.get("CF_NO_BROWSER") != "1":
            webbrowser.open(existing_url)
        msg = f"检测到已有无头实例运行中，已唤醒控制台：{existing_url}"
        _append_launcher_log(log_path, msg)
        append_boot_log(boot_log_path, "server", msg)
        print(f"[YB-Distill] {msg}")
        return

    try:
        probe_legacy_active_instance(paths.instance_file_path, paths.instance_id)
    except LegacyInstanceActiveError as exc:
        _append_launcher_log(log_path, str(exc))
        append_boot_log(boot_log_path, "server", str(exc))
        print(f"[YB-Distill] {exc}", file=sys.stderr)
        raise SystemExit(11) from exc

    mutex_handle, created_new = _acquire_named_mutex(paths.instance_id)
    if not created_new:
        msg = "同目录已有 YB-Distill 实例持有互斥锁，请先关闭已有实例。"
        _append_launcher_log(log_path, msg)
        print(f"[YB-Distill] {msg}", file=sys.stderr)
        _release_named_mutex(mutex_handle, created_new)
        raise SystemExit(11)

    dir_lock = DataDirFileLock(paths.data_dir_lock_path)
    try:
        dir_lock.acquire()
    except (LegacyInstanceActiveError, OSError) as exc:
        _append_launcher_log(log_path, f"获取数据目录锁失败：{exc}")
        print(f"[YB-Distill] {exc}", file=sys.stderr)
        _release_named_mutex(mutex_handle, created_new)
        raise SystemExit(11) from exc

    cfg = ConfigStore(paths)
    apply_cache_env(paths, model_cache_dir=cfg.get_model_cache_dir())
    preferred_port = int(args.port or os.environ.get("CF_PORT") or (cfg.get_internal().get("server") or {}).get("port") or 18765)
    sock = bind_available_socket(preferred_port, host="127.0.0.1", max_tries=30)
    port = int(sock.getsockname()[1])
    url = f"http://127.0.0.1:{port}"

    paths.instance_file_path.write_text(
        json.dumps(
            {
                "app_id": APP_ID,
                "version": __version__,
                "instance_id": paths.instance_id,
                "mode": "headless",
                "pid": os.getpid(),
                "port": port,
                "url": url,
                "server_ready": True,
                "window_ready": False,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    _append_launcher_log(log_path, f"启动无头控制台 v{__version__} pid={os.getpid()} url={url}")
    app = create_app(runtime_paths=paths)
    if not args.no_browser and os.environ.get("CF_NO_BROWSER") != "1":
        webbrowser.open(url)
    print(f"[YB-Distill] 无头控制台启动：{url}")
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        use_colors=False,
        log_config=build_safe_uvicorn_log_config(),
    )
    server = uvicorn.Server(config)
    try:
        server.run(sockets=[sock])
    except Exception:
        tb = traceback.format_exc()
        _append_launcher_log(log_path, f"服务异常退出：\n{tb}")
        append_boot_log(boot_log_path, "server", f"服务异常退出：\n{tb}")
        raise
    finally:
        try:
            yt_mgr = getattr(app.state, "youtube_browser_auth", None)
            if yt_mgr is not None and hasattr(yt_mgr, "close"):
                yt_mgr.close(wait_timeout=3.0)
        except Exception:
            pass
        sock.close()
        _append_launcher_log(log_path, f"服务已停止 pid={os.getpid()}")
        if paths.instance_file_path.exists():
            try:
                cur = json.loads(paths.instance_file_path.read_text(encoding="utf-8-sig"))
                if int(cur.get("pid") or -1) == os.getpid():
                    paths.instance_file_path.unlink()
            except Exception:
                pass
        dir_lock.release()
        _release_named_mutex(mutex_handle, created_new)


if __name__ == "__main__":
    main()
