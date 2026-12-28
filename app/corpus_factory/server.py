"""Cold-start launcher: writability guard, single-instance wakeup, logging, and port fallback on 127.0.0.1."""

from __future__ import annotations

import json
import os
import sys
import traceback
import webbrowser
from datetime import datetime, timezone
from pathlib import Path

import httpx
import uvicorn

from corpus_factory import APP_ID, __version__
from corpus_factory.config import ConfigStore
from corpus_factory.paths import apply_cache_env, build_runtime_paths, verify_runtime_writable
from corpus_factory.security import find_available_port
from corpus_factory.web import create_app


def _append_launcher_log(log_path: Path, message: str) -> None:
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] [server] {message}\n")
    except Exception:
        pass


def _probe_existing_instance(instance_file: Path, expected_id: str) -> str:
    if not instance_file.is_file():
        return ""
    try:
        info = json.loads(instance_file.read_text(encoding="utf-8"))
        url = str(info.get("url") or "").rstrip("/")
        if not url:
            return ""
        with httpx.Client(trust_env=False, timeout=1.0) as client:
            resp = client.get(f"{url}/api/health")
            if resp.status_code == 200:
                data = resp.json()
                if data.get("app_id") == APP_ID and data.get("instance_id") == expected_id:
                    return url
    except Exception:
        return ""
    return ""


def main() -> None:
    paths = build_runtime_paths()
    verify_runtime_writable(paths.user_data_dir)
    paths.ensure_dirs()
    log_path = paths.logs_dir / "launcher.log"

    if os.environ.get("CF_REDIRECT_STDIO_TO_LOG") == "1" or sys.stdout is None or sys.stderr is None:
        log_fh = log_path.open("a", encoding="utf-8", buffering=1)
        sys.stdout = log_fh
        sys.stderr = log_fh

    existing_url = _probe_existing_instance(paths.instance_file_path, paths.instance_id)
    if existing_url:
        if os.environ.get("CF_NO_BROWSER") != "1":
            webbrowser.open(existing_url)
        msg = f"检测到已有实例运行中，已唤醒控制台：{existing_url}"
        _append_launcher_log(log_path, msg)
        print(f"[YB-Distill] {msg}")
        return

    cfg = ConfigStore(paths)
    apply_cache_env(paths, model_cache_dir=cfg.get_model_cache_dir())
    preferred_port = int(os.environ.get("CF_PORT") or (cfg.get_internal().get("server") or {}).get("port") or 18765)
    port = find_available_port(preferred_port, host="127.0.0.1")
    url = f"http://127.0.0.1:{port}"

    paths.instance_file_path.write_text(
        json.dumps(
            {
                "app_id": APP_ID,
                "version": __version__,
                "instance_id": paths.instance_id,
                "pid": os.getpid(),
                "port": port,
                "url": url,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    _append_launcher_log(log_path, f"启动控制台 v{__version__} pid={os.getpid()} url={url}")
    app = create_app(runtime_paths=paths)
    if os.environ.get("CF_NO_BROWSER") != "1":
        webbrowser.open(url)
    print(f"[YB-Distill] 控制台启动：{url}")
    try:
        uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
    except Exception:
        _append_launcher_log(log_path, f"服务异常退出：\n{traceback.format_exc()}")
        raise
    finally:
        _append_launcher_log(log_path, f"服务已停止 pid={os.getpid()}")
        if paths.instance_file_path.exists():
            try:
                cur = json.loads(paths.instance_file_path.read_text(encoding="utf-8"))
                if int(cur.get("pid") or -1) == os.getpid():
                    paths.instance_file_path.unlink()
            except Exception:
                pass


if __name__ == "__main__":
    main()
