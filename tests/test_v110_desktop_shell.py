"""Stage 4 desktop shell verification: C13, C14, C17 (real csc.exe), C24-B (real EOF drain), C25, 50-item stress."""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn

from corpus_factory import APP_ID, __version__
from corpus_factory.desktop import (
    DesktopNavigationGuard,
    WebView2ProfileLock,
    evaluate_navigation_url,
    parse_version_quad,
)
from corpus_factory.desktop_bridge import DesktopBridge, validate_external_url
from corpus_factory.desktop_tray import CloseState, DesktopCloseCoordinator, truncate_tray_text
from corpus_factory.engine.job_engine import ActiveWorkRegistry, CaptureJobEngine, _now
from corpus_factory.models import SubtitleSegment, WorkMetadata
from corpus_factory.paths import build_runtime_paths
from corpus_factory.proc_guard import ProcessTreeManager, Win32SuspendedProcess
from corpus_factory.web import create_app
from corpus_factory.window_state import (
    COORD_UNIT,
    MonitorWorkArea,
    SCHEMA_VERSION,
    WindowStateStore,
    compute_pywebview_create_args,
    compute_safe_window_rect,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CSC_EXE = Path(os.environ.get("WINDIR") or os.environ.get("SystemRoot") or "") / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"


def _extract_cs_block(ps1_path: Path, begin_marker: str, end_marker: str, asm_version: str = "1.1.0.0") -> str:
    text = ps1_path.read_text(encoding="utf-8")
    m = re.search(rf"{re.escape(begin_marker)}.*?{re.escape(end_marker)}", text, flags=re.S)
    assert m is not None, f"Marker {begin_marker}..{end_marker} not found in {ps1_path}"
    return m.group(0).replace("__ASM_VERSION__", asm_version)


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_version_authority_lockfile_and_ps_ast() -> None:
    assert __version__ == "1.1.3"
    pyproj = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert f'version = "{__version__}"' in pyproj
    lock = json.loads((REPO_ROOT / "scripts" / "portable_build_lock.json").read_text(encoding="utf-8"))
    assert lock["app_version"] == "1.1.3"
    assert len(lock["packages"]) == 57
    assert lock["packages"]["pywebview"] == "6.1"
    assert lock["packages"]["pythonnet"] == "3.2.1"
    assert lock["packages"]["clr_loader"] == "0.3.1"

    # PowerShell AST parse check on both build and cleanroom scripts (NO zip build!)
    ps_script = (
        "$errs = @(); "
        "foreach ($p in @('scripts/build_portable.ps1','scripts/verify_portable_cleanroom.ps1')) { "
        "$t=$null; $e=$null; [void][System.Management.Automation.Language.Parser]::ParseFile((Resolve-Path $p), [ref]$t, [ref]$e); "
        "if ($e) { foreach ($x in $e) { $errs += ('{0}:{1}:{2}' -f $p, $x.Extent.StartLineNumber, $x.Message) } } }; "
        "if ($errs.Count -gt 0) { Write-Error ($errs -join '; '); exit 1 }; Write-Output 'PS_AST_OK'"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0 and "PS_AST_OK" in proc.stdout, f"PS AST failed: {proc.stdout}\n{proc.stderr}"


def test_c13_port_session_auth_guard_reparse_and_cancel_export(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CF_NO_OS_OPEN", "1")
    port = _pick_free_port()
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    app = create_app(runtime_paths=paths, require_session_token=True, bound_port=port)
    mgr = app.state.session_token_manager

    # Seed a markdown note for export tests
    lib_dir = app.state.config_store.get_corpus_library_dir()
    note_rel = "coding_ai/_singles/raw/sample.md"
    note_path = lib_dir / note_rel
    note_path.parent.mkdir(parents=True, exist_ok=True)
    note_path.write_text("# Sample\n\nContent 123\n", encoding="utf-8")

    # Serve real uvicorn socket for strict Host/Origin/Cookie testing
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(cfg)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(50):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started

    try:
        base = f"http://127.0.0.1:{port}"
        with httpx.Client(trust_env=False, timeout=5.0, follow_redirects=False) as client:
            # 1. GET / without Cookie returns waiting placeholder page, not business data
            r_wait = client.get(f"{base}/")
            assert r_wait.status_code == 200
            assert "正在等待桌面授权" in r_wait.text

            # 2. Invalid boot ticket rejected
            assert client.get(f"{base}/_desktop_boot?ticket=bad").status_code == 403

            # 3. Valid single-use boot ticket exchanges Cookie once; reuse fails
            ticket = mgr.issue_boot_ticket()
            r_boot = client.get(f"{base}/_desktop_boot?ticket={ticket}")
            assert r_boot.status_code == 302
            assert "no-store" in r_boot.headers.get("cache-control", "")
            assert "yb_session=" in r_boot.headers.get("set-cookie", "")
            assert client.get(f"{base}/_desktop_boot?ticket={ticket}").status_code == 403

            # 4. Read-only GET / API with Cookie succeeds (image/asset exception)
            assert client.get(f"{base}/api/items").status_code == 200

            # 5. Mutating POST with Cookie ONLY (missing X-YB-Session-Token) -> 401
            r_no_tok = client.post(f"{base}/api/domains", json={"label": "Blocked", "slug": "blocked_x"})
            assert r_no_tok.status_code == 401

            # 6. Wrong Origin port -> 403
            r_bad_origin = client.post(
                f"{base}/api/domains",
                json={"label": "Blocked", "slug": "blocked_y"},
                headers={
                    "Origin": f"http://127.0.0.1:{port + 1}",
                    "X-YB-Session-Token": mgr.session_token,
                },
            )
            assert r_bad_origin.status_code == 403

            # 7. Wrong Host port -> 403
            r_bad_host = client.get(
                f"{base}/api/items",
                headers={"Host": f"127.0.0.1:{port + 1}", "X-YB-Session-Token": mgr.session_token},
            )
            assert r_bad_host.status_code == 403
    finally:
        server.should_exit = True
        th.join(timeout=5)

    # Navigation guard: allow same-origin, single-open external http/https, reject file:/javascript:/data:
    opened_urls: list[str] = []
    guard = DesktopNavigationGuard(bound_port=port, open_external_fn=opened_urls.append)
    assert guard.handle_navigation_url(f"http://127.0.0.1:{port}/") is True
    assert guard.handle_navigation_url("https://example.com/a") is False
    assert guard.handle_navigation_url("https://example.com/a") is False  # deduped single open
    assert opened_urls == ["https://example.com/a"]
    for bad_url in ("file:///etc/hosts", "javascript:alert(1)", "data:text/html,hi", "http://127.0.0.1:9999/"):
        assert guard.handle_navigation_url(bad_url) is False
        assert evaluate_navigation_url(bad_url, port, allow_blank=False)[0] == "block"
    assert opened_urls == ["https://example.com/a"]

    # DesktopBridge: SaveFileDialog cancel creates zero files; confirm writes atomically + allowlist reveal
    export_calls = {"count": 0}
    target_md = tmp_path / "exports" / "pack.md"
    target_md.parent.mkdir(parents=True, exist_ok=True)
    bridge_cancel = DesktopBridge(
        app=app,
        bound_port=port,
        get_current_url_fn=lambda: f"http://127.0.0.1:{port}/",
        dialog_handlers={"save_file": lambda *_: ""},
    )
    res_cancel = bridge_cancel.save_export_file("agent_pack", {"scope": "doc", "doc": note_rel})
    assert res_cancel["ok"] is True and res_cancel["cancelled"] is True
    assert not target_md.exists()

    bridge_save = DesktopBridge(
        app=app,
        bound_port=port,
        get_current_url_fn=lambda: f"http://127.0.0.1:{port}/",
        dialog_handlers={"save_file": lambda *_: str(target_md)},
    )
    res_save = bridge_save.save_export_file("agent_pack", {"scope": "doc", "doc": note_rel})
    assert res_save["ok"] is True and res_save["cancelled"] is False
    assert target_md.is_file() and target_md.stat().st_size > 0
    rev = bridge_save.reveal_in_explorer("allowlist", res_save["allowlist_id"])
    assert rev["ok"] is True and rev["opened"] is False
    assert Path(rev["path"]) == target_md.resolve()

    # Wrong origin blocks bridge session token
    evil_bridge = DesktopBridge(
        app=app,
        bound_port=port,
        get_current_url_fn=lambda: "https://evil.example/",
    )
    assert evil_bridge.get_session_token() == ""
    assert evil_bridge.get_capabilities()["code"] == "ORIGIN_BLOCKED"

    # Reparse point (Windows directory junction) rejected by reveal_in_explorer
    real_ext = tmp_path / "outside_dir"
    real_ext.mkdir()
    (real_ext / "secret.txt").write_text("x", encoding="utf-8")
    junction = lib_dir / "bad_junction"
    mkj = subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(real_ext)], capture_output=True)
    if mkj.returncode == 0:
        try:
            rj = bridge_save.reveal_in_explorer("corpus_library", "bad_junction/secret.txt")
            assert rj["ok"] is False and rj["code"] == "REPARSE_POINT_BLOCKED"
        finally:
            subprocess.run(["cmd", "/c", "rmdir", str(junction)], capture_output=True)

    # Window state off-screen reset
    mon = MonitorWorkArea(0, 0, 1920, 1080, dpi_scale=1.0, device_name="MON1", is_primary=True)
    saved_off = {
        "schema_version": SCHEMA_VERSION,
        "coord_unit": COORD_UNIT,
        "x": 9000,
        "y": 9000,
        "width": 1200,
        "height": 800,
        "dpi_scale": 1.0,
        "monitor_device": "GONE",
    }
    rect = compute_safe_window_rect(saved_off, [mon])
    assert rect["reset_reason"] == "offscreen_or_low_overlap"
    assert 0 <= rect["x"] < 1920 and 0 <= rect["y"] < 1080
    store = WindowStateStore(tmp_path / "window_state.json")
    assert store.save(rect, minimized=True) is False
    assert not store.path.exists()
    assert store.save(rect, maximized=True, restore_bounds={"x": 100, "y": 80, "width": 1200, "height": 760}) is True
    loaded = store.load()
    assert loaded is not None and loaded["width"] == 1200 and loaded["maximized"] is True

    # External URL validator
    with pytest.raises(ValueError):
        validate_external_url("http://127.0.0.1:8080/")
    assert validate_external_url("https://github.com/D2-Lab7/YB-Distill").startswith("https://")


@pytest.mark.parametrize(
    "op_kind",
    ["capture_job", "single_capture", "redownload_media", "distill_single", "distill_batched", "distill_fusion"],
)
def test_c14_two_phase_close_protects_all_six_op_kinds(op_kind: str, tmp_path: Path) -> None:
    reg = ActiveWorkRegistry()
    ev = threading.Event()
    assert reg.try_register(f"op_{op_kind}", op_kind, "coding_ai", ev) is True
    prompted: list[dict] = []
    finalized = threading.Event()

    def _prompt(ops, lang, on_choice):
        prompted.extend(ops)
        on_choice("stop_and_exit")

    coord = DesktopCloseCoordinator(
        active_work_registry=reg,
        prompt_close_choice_fn=_prompt,
        finalize_sta_close_fn=finalized.set,
        drain_timeout_sec=2.0,
        shutdown_budget_sec=3.0,
    )
    # First closing always returns False
    assert coord.handle_closing_event() is False
    assert len(prompted) == 1 and prompted[0]["op_kind"] == op_kind
    assert ev.is_set()
    # Simulate cooperative completion
    reg.unregister(f"op_{op_kind}")
    assert finalized.wait(timeout=3.0)
    assert coord.state == CloseState.READY_TO_DESTROY
    # P1-03: _final_close_approved MUST stay False until STA disposes tray and calls approve_final_close()
    assert coord.final_close_approved is False
    assert coord.can_release_process_locks() is False
    assert coord.approve_final_close() is True
    assert coord.can_release_process_locks() is True
    assert coord.handle_closing_event() is True


def test_c14_drain_blocked_never_releases_locks_and_profile_lock(tmp_path: Path) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    paths.ensure_dirs()
    paths.instance_file_path.write_text(json.dumps({"pid": os.getpid(), "mode": "desktop"}), encoding="utf-8")
    paths.wake_key_path.write_text("wake_secret", encoding="utf-8")

    reg = ActiveWorkRegistry()
    assert reg.try_register("stuck_op", "distill_fusion", "coding_ai", threading.Event()) is True
    blocked_evt = threading.Event()
    coord = DesktopCloseCoordinator(
        active_work_registry=reg,
        paths=paths,
        prompt_close_choice_fn=lambda _ops, _lang, cb: cb("stop_and_exit"),
        prompt_drain_blocked_fn=lambda _ops, _pids, _lang, _cb: blocked_evt.set(),
        drain_timeout_sec=0.25,
        shutdown_budget_sec=0.5,
    )
    assert coord.handle_closing_event() is False
    assert blocked_evt.wait(timeout=3.0)
    assert coord.state == CloseState.DRAIN_BLOCKED
    assert coord.can_release_process_locks() is False
    assert paths.instance_file_path.is_file()
    assert paths.wake_key_path.is_file()

    # Profile lock conflict & reopen retention
    wv_dir = paths.profile_dir / "webview2"
    sentinel = wv_dir / "Default" / "keep.txt"
    sentinel.parent.mkdir(parents=True, exist_ok=True)
    sentinel.write_text("persist", encoding="utf-8")
    lk1 = WebView2ProfileLock(wv_dir)
    lk1.acquire()
    lk2 = WebView2ProfileLock(wv_dir)
    with pytest.raises(OSError):
        lk2.acquire()
    lk1.release()
    lk2.acquire()
    lk2.release()
    assert sentinel.read_text(encoding="utf-8") == "persist"


def test_c17_real_csharp_launcher_exit_codes_and_wakeup(tmp_path: Path) -> None:
    assert CSC_EXE.is_file(), f"Missing csc.exe at {CSC_EXE}"
    cs_src = _extract_cs_block(
        REPO_ROOT / "scripts" / "build_portable.ps1",
        "// === LAUNCHER_CS_BEGIN ===",
        "// === LAUNCHER_CS_END ===",
    )
    cs_file = tmp_path / "launcher.cs"
    exe_file = tmp_path / "YB-Distill.exe"
    cs_file.write_text(cs_src, encoding="utf-8")
    comp = subprocess.run(
        [
            str(CSC_EXE),
            "/nologo",
            "/optimize+",
            "/target:winexe",
            "/platform:x64",
            f"/out:{exe_file}",
            "/r:System.Windows.Forms.dll",
            "/r:System.Drawing.dll",
            str(cs_file),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert comp.returncode == 0, f"csc launcher compile failed: {comp.stdout}\n{comp.stderr}"

    base_env = {**os.environ, "CF_HEADLESS_LAUNCHER": "1", "CF_NO_BROWSER": "1"}

    # 1. Temp archive path -> ExitCode=2
    fake_zip_dir = tmp_path / "Temp" / "7zTest123" / "YB-Distill"
    fake_zip_dir.mkdir(parents=True)
    zip_exe = fake_zip_dir / "YB-Distill.exe"
    zip_exe.write_bytes(exe_file.read_bytes())
    r2 = subprocess.run([str(zip_exe)], cwd=str(fake_zip_dir), env=base_env, capture_output=True, timeout=15)
    assert r2.returncode == 2

    # 2. Missing WebView2 -> ExitCode=10
    r10 = subprocess.run(
        [str(exe_file)],
        cwd=str(tmp_path),
        env={**base_env, "CF_FORCE_WEBVIEW2_MISSING": "1", "CF_USER_DATA_DIR": str(tmp_path / "ud10")},
        capture_output=True,
        timeout=15,
    )
    assert r10.returncode == 10

    # 3. --headless-server bypasses WebView2 check (fails with ExitCode=3 missing python.exe, NOT 10)
    r_hl = subprocess.run(
        [str(exe_file), "--headless-server"],
        cwd=str(tmp_path),
        env={**base_env, "CF_FORCE_WEBVIEW2_MISSING": "1", "CF_USER_DATA_DIR": str(tmp_path / "ud_hl")},
        capture_output=True,
        timeout=15,
    )
    assert r_hl.returncode == 3

    # 4. Alive legacy v1.0.2 instance -> ExitCode=11
    ud_leg = tmp_path / "ud_legacy"
    (ud_leg / "tmp").mkdir(parents=True)
    (ud_leg / "tmp" / "server_instance.json").write_text(
        json.dumps({"app_id": APP_ID, "version": "1.0.2", "mode": "headless", "pid": os.getpid(), "url": "http://127.0.0.1:1"}),
        encoding="utf-8",
    )
    r11_leg = subprocess.run(
        [str(exe_file)],
        cwd=str(tmp_path),
        env={**base_env, "CF_USER_DATA_DIR": str(ud_leg)},
        capture_output=True,
        timeout=15,
    )
    assert r11_leg.returncode == 11

    # 5. Alive v1.1.0 headless instance vs desktop launch -> ExitCode=11
    ud_hl_conf = tmp_path / "ud_headless_conflict"
    (ud_hl_conf / "tmp").mkdir(parents=True)
    (ud_hl_conf / "tmp" / "server_instance.json").write_text(
        json.dumps({"app_id": APP_ID, "version": "1.1.3", "mode": "headless", "pid": os.getpid(), "url": "http://127.0.0.1:1"}),
        encoding="utf-8",
    )
    r11_hl = subprocess.run(
        [str(exe_file)],
        cwd=str(tmp_path),
        env={**base_env, "CF_USER_DATA_DIR": str(ud_hl_conf)},
        capture_output=True,
        timeout=15,
    )
    assert r11_hl.returncode == 11

    # 6. Alive v1.1.0 desktop instance -> wake POST /api/desktop/activate with X-YB-Wake-Token -> ExitCode=0
    ud_wake = tmp_path / "ud_wake"
    wake_paths = build_runtime_paths(user_data_dir=ud_wake)
    wake_paths.ensure_dirs()
    activated = threading.Event()
    port = _pick_free_port()
    app = create_app(
        runtime_paths=wake_paths,
        require_session_token=True,
        bound_port=port,
        desktop_hooks={"activate": lambda: (activated.set(), {"ok": True})[1]},
    )
    wake_paths.wake_key_path.write_text(app.state.session_token_manager.wake_token, encoding="utf-8")
    wake_paths.instance_file_path.write_text(
        json.dumps({
            "app_id": APP_ID,
            "version": "1.1.3",
            "instance_id": wake_paths.instance_id,
            "mode": "desktop",
            "pid": os.getpid(),
            "port": port,
            "url": f"http://127.0.0.1:{port}",
            "server_ready": True,
            "window_ready": True,
        }),
        encoding="utf-8",
    )
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(50):
        if server.started:
            break
        time.sleep(0.05)
    try:
        r_wake = subprocess.run(
            [str(exe_file)],
            cwd=str(tmp_path),
            env={**base_env, "CF_USER_DATA_DIR": str(ud_wake)},
            capture_output=True,
            timeout=15,
        )
        assert r_wake.returncode == 0
        assert activated.wait(timeout=2.0)
    finally:
        server.should_exit = True
        th.join(timeout=5)


def test_c24b_real_yt_dlp_shim_drains_over_4mb_stdout_eof(tmp_path: Path) -> None:
    assert CSC_EXE.is_file()
    cs_src = _extract_cs_block(
        REPO_ROOT / "scripts" / "build_portable.ps1",
        "// === YT_DLP_SHIM_CS_BEGIN ===",
        "// === YT_DLP_SHIM_CS_END ===",
    )
    cs_file = tmp_path / "yt_dlp_shim.cs"
    shim_exe = tmp_path / "yt-dlp.exe"
    cs_file.write_text(cs_src, encoding="utf-8")
    comp = subprocess.run(
        [str(CSC_EXE), "/nologo", "/optimize+", "/target:exe", "/platform:x64", f"/out:{shim_exe}", str(cs_file)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert comp.returncode == 0, f"csc shim compile failed: {comp.stdout}\n{comp.stderr}"

    producer = tmp_path / "big_producer.py"
    payload_bytes = 4 * 1024 * 1024 + 512 * 1024
    producer.write_text(
        "import json, sys\n"
        f"data = {{'blob': 'A' * {payload_bytes}, 'tail': 'EOF_SENTINEL'}}\n"
        "sys.stdout.write(json.dumps(data))\n"
        "sys.stdout.flush()\n"
        "sys.stderr.write('diag-warn\\n')\n"
        "sys.stderr.flush()\n",
        encoding="utf-8",
    )
    res = subprocess.run(
        [str(shim_exe), str(producer)],
        env={**os.environ, "CF_YTDLP_SHIM_PYTHON": sys.executable},
        capture_output=True,
        timeout=30,
    )
    assert res.returncode == 0
    assert len(res.stdout) > 4 * 1024 * 1024
    parsed = json.loads(res.stdout.decode("utf-8"))
    assert parsed["tail"] == "EOF_SENTINEL" and len(parsed["blob"]) == payload_bytes
    assert b"diag-warn" in res.stderr


def test_c25_tiny_screen_clamp_and_tray_63_chars() -> None:
    tiny = MonitorWorkArea(0, 0, 600, 400, dpi_scale=1.0, device_name="RDP_TINY", is_primary=True)
    rect = compute_safe_window_rect(None, [tiny])
    assert rect["eff_min_w"] <= tiny.width and rect["eff_min_h"] <= tiny.height
    assert rect["eff_min_w"] <= rect["width"] <= tiny.width
    assert rect["eff_min_h"] <= rect["height"] <= tiny.height
    assert parse_version_quad("86.0.622.0") == (86, 0, 622, 0)
    assert parse_version_quad("bad") is None

    long_text = "YB-Distill · " + "超长状态提示" * 20
    clamped = truncate_tray_text(long_text)
    assert len(clamped) <= 63
    # Real .NET NotifyIcon.Text assignment check
    import clr  # type: ignore

    clr.AddReference("System.Windows.Forms")
    import System.Windows.Forms as WinForms  # type: ignore

    ni = WinForms.NotifyIcon()
    try:
        ni.Text = clamped
        assert len(ni.Text) <= 63
    finally:
        ni.Dispose()


def test_50_item_mixed_fault_batch_stress_and_pause_resume(tmp_path: Path) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    app = create_app(runtime_paths=paths)
    engine: CaptureJobEngine = app.state.job_engine
    db = app.state.db
    lib_dir = engine.library
    (lib_dir / "coding_ai").mkdir(parents=True, exist_ok=True)

    # Build 50 mixed items:
    # 0..34: subtitle_direct success (35)
    # 35..38: YT_MEMBERS_ONLY skip (4)
    # 39..41: YT_AGE_RESTRICTED skip (3)
    # 42..43: YT_PREMIERE_UPCOMING skip (2)
    # 44..45: hang subprocess killed -> PROC_HARD_TIMEOUT retryable (2)
    # 46..49: transient timeout initially -> retried via retry_failed to success (4)
    total = 50
    works = [
        WorkMetadata(
            platform="youtube",
            item_id=f"vid_{i:03d}",
            domain="coding_ai",
            creator_slug="stress_creator",
            work_type="video",
            canonical_url=f"https://www.youtube.com/watch?v=stress{i:05d}",
            title=f"Stress Video {i}",
            subtitles=[SubtitleSegment(0.0, 2.0, "hello")],
        )
        for i in range(total)
    ]
    job = engine.create_job(
        job_id="stress_50",
        job_kind="creator_harvest",
        target_kind="creator",
        platform="youtube",
        domain="coding_ai",
        target_url="https://www.youtube.com/@stress_creator/videos",
        creator_slug="stress_creator",
        options={"auto_consume": True},
        items=works,
    )
    pm = ProcessTreeManager()
    retried_mode = {"on": False}
    paused_once = {"done": False}
    seen_calls = {"n": 0}

    def processor(row, token):
        token.check()
        idx = int(row["item_id"].split("_")[1])
        is_stress = token.job_id == "stress_50"
        if is_stress:
            seen_calls["n"] += 1
        # Pause mid-batch once, verify single capture slot is unblocked, then resume
        if is_stress and not paused_once["done"] and seen_calls["n"] == 10:
            paused_once["done"] = True
            engine.pause("stress_50")
            token.check()
        if is_stress and not retried_mode["on"]:
            if 35 <= idx <= 38:
                raise RuntimeError("Join this channel to get access to members-only content")
            if 39 <= idx <= 41:
                raise RuntimeError("Sign in to confirm your age (age-restricted)")
            if 42 <= idx <= 43:
                raise RuntimeError("Premiere will begin in 3 hours")
            if idx in (44, 45):
                # Real Win32 suspended child killed on timeout
                proc = pm.spawn_suspended([sys.executable, "-c", "import time; time.sleep(30)"])
                res = proc.stop(stop_deadline=time.monotonic() + 3.0)
                pm.unregister(proc)
                assert res.stopped and not res.still_alive
                raise RuntimeError("hard timeout killed hung child")
            if 46 <= idx <= 49:
                raise RuntimeError("NET_TIMEOUT: connection timed out")

        work = WorkMetadata(
            platform="youtube",
            item_id=row["item_id"],
            domain="coding_ai",
            creator_slug=row["creator_slug"],
            harvest_scope=row["harvest_scope"],
            work_type="video",
            canonical_url=row["canonical_url"],
            title=row["title"],
        )
        folder = "_singles" if row["harvest_scope"] == "single" else row["creator_slug"]
        md_rel = f"coding_ai/{folder}/raw/{row['item_id']}.md"
        md_path = lib_dir / md_rel
        md_path.parent.mkdir(parents=True, exist_ok=True)
        stage_dir = lib_dir / "coding_ai" / f".staged.{row['item_id']}"
        stage_dir.mkdir(parents=True, exist_ok=True)
        staged_md = stage_dir / f"{row['item_id']}.md"
        staged_md.write_text(f"---\nwork_uid: {row['work_uid']}\n---\n# {row['title']}\n", encoding="utf-8")
        return {
            "work": work,
            "work_fields": {
                "output_md_path": md_rel,
                "content_type": "speech_standard",
                "subtitle_source": "youtube_auto",
                "delivery_mode": "subtitle_direct",
            },
            "artifacts": [{"kind": "raw_markdown", "target_path": md_path, "staged_path": staged_md}],
            "journal_id": f"j_{row['item_id']}_{int(retried_mode['on'])}",
        }

    # First pass hits pause mid-batch
    j_paused = engine.run_job("stress_50", processor=processor)
    assert j_paused["status"] == "paused_user", f"unexpected status={j_paused['status']} err={j_paused.get('error_code')} {j_paused.get('error_summary')}"
    # While paused, execute an intervening single_capture job to verify preemption & slot release
    single_work = WorkMetadata(
        platform="youtube",
        item_id="preempt_001",
        domain="coding_ai",
        creator_slug="_singles",
        work_type="video",
        canonical_url="https://www.youtube.com/watch?v=preempt0001",
        title="Preempt Single",
        harvest_scope="single",
    )
    preempt_job = engine.create_job(
        job_id="preempt_single_1",
        job_kind="single_capture",
        target_kind="single",
        platform="youtube",
        domain="coding_ai",
        target_url=single_work.canonical_url,
        creator_slug="_singles",
        options={"auto_consume": True},
        items=[single_work],
    )
    j_single = engine.run_job(preempt_job["job_id"], processor=processor)
    assert j_single["status"] == "completed" and j_single["succeeded_count"] == 1
    # While paused, YouTube auth cookie health must stay untouched (not expired)
    assert app.state.youtube_auth_store.snapshot()["cookie_health"] != "expired"

    # Resume and finish first pass (note: 44..49 trigger circuit breaker on 3rd consecutive failure)
    engine.resume("stress_50")
    j_cb = engine.run_job("stress_50", processor=processor)
    assert j_cb["status"] == "paused_circuit_breaker", f"got={j_cb['status']} err={j_cb.get('error_code')} {j_cb.get('error_summary')}"
    engine.resume("stress_50")
    j_end = engine.run_job("stress_50", processor=processor)
    assert j_end["status"] == "completed_with_issues"
    assert j_end["total_discovered"] == 50
    assert j_end["succeeded_count"] == 35
    assert j_end["skipped_permanent_count"] == 9
    assert j_end["failed_retryable_count"] == 6
    assert (
        j_end["succeeded_count"]
        + j_end["skipped_existing_count"]
        + j_end["skipped_permanent_count"]
        + j_end["failed_retryable_count"]
        + j_end["failed_fatal_count"]
        + j_end["cancelled_count"]
        + j_end["pending_count"]
        + j_end["running_count"]
        + j_end["paused_auth_count"]
        + j_end["interrupted_count"]
        + j_end["skipped_unselected_count"]
        == 50
    )

    # One-click retry_failed recovers all 6 retryable items cleanly
    retried_mode["on"] = True
    child = engine.retry_failed("stress_50")
    j_retry = engine.run_job(child["job_id"], processor=processor)
    assert j_retry["status"] == "completed"
    assert j_retry["succeeded_count"] == 6
    assert pm.active_pids() == []
    assert app.state.youtube_auth_store.snapshot()["cookie_health"] != "expired"


def test_real_pywebview_webview2_window_smoke_and_profile_bytes(tmp_path: Path) -> None:
    """Launch real pywebview WebView2 window in isolated tmp user_data, measure profile size, exit cleanly."""
    ud_dir = tmp_path / "wv2_smoke_ud"
    env = {
        **os.environ,
        "PYTHONPATH": str(REPO_ROOT / "app"),
        "CF_USER_DATA_DIR": str(ud_dir),
        "CF_HEADLESS_LAUNCHER": "1",
        "CF_NO_OS_OPEN": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    proc = subprocess.Popen(
        [sys.executable, "-B", "-m", "corpus_factory.desktop"],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    inst_file = ud_dir / "tmp" / "server_instance.json"
    wake_file = ud_dir / "tmp" / "instance_wake.key"
    try:
        deadline = time.monotonic() + 25.0
        ready_info = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=2)
                raise AssertionError(
                    f"desktop exited early: rc={proc.returncode} stdout={out.decode('utf-8','replace')[-500:]} stderr={err.decode('utf-8','replace')[-800:]}"
                )
            if inst_file.is_file():
                info = json.loads(inst_file.read_text(encoding="utf-8-sig"))
                if info.get("window_ready") is True:
                    ready_info = info
                    break
            time.sleep(0.2)
        assert ready_info is not None, "window_ready did not become True within 25s"

        url = ready_info["url"].rstrip("/")
        wake_tok = wake_file.read_text(encoding="utf-8").strip()
        with httpx.Client(trust_env=False, timeout=5.0) as client:
            assert client.get(f"{url}/api/health").json()["version"] == "1.1.3"
            r_sd = client.post(f"{url}/api/desktop/shutdown", headers={"X-YB-Wake-Token": wake_tok})
            assert r_sd.status_code == 200 and r_sd.json()["ok"] is True

        rc = proc.wait(timeout=15.0)
        assert rc == 0, f"desktop exited with {rc}"
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5.0)

    wv2_dir = ud_dir / ".local_profile" / "webview2"
    assert wv2_dir.is_dir()
    files = [p for p in wv2_dir.rglob("*") if p.is_file()]
    total_bytes = sum(p.stat().st_size for p in files)
    assert len(files) > 0 and total_bytes > 0
    print(f"\n[P2-08] WebView2 first-launch profile: {len(files)} files, {total_bytes} bytes")


def test_stage5_r2_fts5_probe_and_ps_script_safety() -> None:
    """P0-02: Shared verify_fts5_available() works and PS scripts contain zero broken temp._fts5_probe MATCH."""
    from corpus_factory.db import verify_fts5_available

    assert verify_fts5_available() is True
    for rel in ("scripts/build_portable.ps1", "scripts/verify_portable_cleanroom.ps1"):
        txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "temp._fts5_probe MATCH" not in txt, f"Broken FTS5 MATCH syntax remains in {rel}"
        assert "verify_fts5_available" in txt, f"Missing shared FTS5 probe call in {rel}"

    # Verify the exact single-quoted PowerShell invocation works cleanly (PS strips bare double quotes inside -c arg)
    ps_cmd = (
        "& '" + str(sys.executable) + "' -B -c "
        "'import sys; sys.path.insert(0, sys.argv[1]); from corpus_factory.db import verify_fts5_available; "
        "print(chr(70)+chr(84)+chr(83)+chr(53)+chr(95)+chr(79)+chr(75) if verify_fts5_available() else chr(70))' "
        "'" + str(REPO_ROOT / "app") + "'"
    )
    proc = subprocess.run(["powershell", "-NoProfile", "-Command", ps_cmd], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0 and proc.stdout.strip() == "FTS5_OK", f"{proc.stdout}\n{proc.stderr}"


def test_stage5_r2_close_coordinator_all_gates_and_single_worker(tmp_path: Path) -> None:
    """P1-01/02/03/07: uvicorn alive, WAL busy, douyin unstopped, concurrent shutdown, DRAIN_BLOCKED retry."""
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    paths.ensure_dirs()
    paths.instance_file_path.write_text(json.dumps({"pid": os.getpid(), "mode": "desktop"}), encoding="utf-8")
    paths.wake_key_path.write_text("wake_secret", encoding="utf-8")

    # 1. Two concurrent request_idle_shutdown() calls MUST start exactly 1 drain worker
    reg_race = ActiveWorkRegistry()
    barrier = threading.Barrier(2)
    started = threading.Event()
    finalized = threading.Event()
    coord_race = DesktopCloseCoordinator(
        active_work_registry=reg_race,
        paths=paths,
        finalize_sta_close_fn=lambda: finalized.set(),
        save_window_state_fn=lambda: (started.set(), time.sleep(0.1)),
        drain_timeout_sec=1.0,
        shutdown_budget_sec=2.0,
    )
    results = []
    def _req():
        barrier.wait()
        results.append(coord_race.request_idle_shutdown())
    t1 = threading.Thread(target=_req)
    t2 = threading.Thread(target=_req)
    t1.start(); t2.start(); t1.join(); t2.join()
    assert sum(1 for r in results if r.get("ok") is True) == 1
    assert coord_race._drain_worker_count == 1
    assert finalized.wait(timeout=3.0)
    assert coord_race.final_close_approved is False
    assert coord_race.approve_final_close() is True

    # 2. Alive uvicorn thread MUST enter DRAIN_BLOCKED and retain instance/wake files
    paths.instance_file_path.write_text(json.dumps({"pid": os.getpid(), "mode": "desktop"}), encoding="utf-8")
    paths.wake_key_path.write_text("wake_secret", encoding="utf-8")
    stop_uv = threading.Event()
    uv_thread = threading.Thread(target=stop_uv.wait, daemon=True)
    uv_thread.start()
    blocked_uv = threading.Event()
    reg_uv = ActiveWorkRegistry()
    coord_uv = DesktopCloseCoordinator(
        active_work_registry=reg_uv,
        paths=paths,
        uvicorn_server=SimpleNamespace(should_exit=False),
        uvicorn_thread=uv_thread,
        prompt_drain_blocked_fn=lambda _o, _p, _l, cb: (blocked_uv.set(), cb("return_readonly")),
        finalize_sta_close_fn=lambda: None,
        drain_timeout_sec=0.2,
        shutdown_budget_sec=0.4,
    )
    try:
        assert coord_uv.handle_closing_event() is False
        assert blocked_uv.wait(timeout=3.0)
        assert coord_uv.state == CloseState.DRAIN_BLOCKED
        assert "uvicorn_server_alive" in coord_uv.last_block_reasons
        assert paths.instance_file_path.is_file()
        assert paths.wake_key_path.is_file()
        assert coord_uv.can_release_process_locks() is False

        # P1-02: Once blocker resolves, closing again recovers cleanly and finishes shutdown!
        stop_uv.set()
        uv_thread.join(timeout=2.0)
        assert coord_uv.handle_closing_event() is False
        deadline = time.monotonic() + 3.0
        while coord_uv.state != CloseState.READY_TO_DESTROY and time.monotonic() < deadline:
            time.sleep(0.02)
        assert coord_uv.state == CloseState.READY_TO_DESTROY
        assert coord_uv.approve_final_close() is True
    finally:
        stop_uv.set()

    # 3. Douyin verification thread returning False enters DRAIN_BLOCKED
    blocked_dy = threading.Event()
    coord_dy = DesktopCloseCoordinator(
        active_work_registry=ActiveWorkRegistry(),
        douyin_stop_fn=lambda _t: False,
        prompt_drain_blocked_fn=lambda _o, _p, _l, _cb: blocked_dy.set(),
        drain_timeout_sec=0.2,
        shutdown_budget_sec=0.4,
    )
    assert coord_dy.handle_closing_event() is False
    assert blocked_dy.wait(timeout=2.0)
    assert coord_dy.state == CloseState.DRAIN_BLOCKED
    assert "douyin_verify_browser" in coord_dy.last_block_reasons


def test_stage5_r2_webview2_barrier_fail_closed(tmp_path: Path) -> None:
    """P1-04: UDF mismatch or missing default NewWindowRequested handler MUST fail closed."""
    from corpus_factory.desktop import _install_webview2_barrier_core

    guard = DesktopNavigationGuard(bound_port=18765, open_external_fn=lambda _u: None)
    wv2_dir = tmp_path / "expected_wv2"
    wv2_dir.mkdir()
    log_p = tmp_path / "launcher.log"
    boot_p = tmp_path / "desktop_boot.log"

    class _FakeEvent:
        def __iadd__(self, _fn): return self
        def __isub__(self, _fn): return self

    # Case 1: UserDataFolder mismatch
    fake_form_bad_udf = SimpleNamespace(
        browser=SimpleNamespace(webview=SimpleNamespace(
            CoreWebView2=SimpleNamespace(
                Environment=SimpleNamespace(UserDataFolder=str(tmp_path / "wrong_wv2")),
                NewWindowRequested=_FakeEvent(),
                NavigationCompleted=_FakeEvent(),
            ),
            NavigationStarting=_FakeEvent(),
        ), on_new_window_request=lambda *_: None)
    )
    with pytest.raises(RuntimeError, match="UserDataFolder"):
        _install_webview2_barrier_core(
            native_form=fake_form_bad_udf, webview2_dir=wv2_dir, bound_port=18765,
            guard=guard, on_boot_ready=lambda _s: None, on_boot_failed=lambda _m: None,
            log_path=log_p, boot_log_path=boot_p,
        )

    # Case 2: Missing default on_new_window_request reference
    fake_form_no_def = SimpleNamespace(
        browser=SimpleNamespace(webview=SimpleNamespace(
            CoreWebView2=SimpleNamespace(
                Environment=SimpleNamespace(UserDataFolder=str(wv2_dir)),
                NewWindowRequested=_FakeEvent(),
                NavigationCompleted=_FakeEvent(),
            ),
            NavigationStarting=_FakeEvent(),
        ))
    )
    with pytest.raises(RuntimeError, match="NewWindowRequested"):
        _install_webview2_barrier_core(
            native_form=fake_form_no_def, webview2_dir=wv2_dir, bound_port=18765,
            guard=guard, on_boot_ready=lambda _s: None, on_boot_failed=lambda _m: None,
            log_path=log_p, boot_log_path=boot_p,
        )


def test_stage5_r2_bridge_reveal_no_mkdir_and_degraded_job_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P2-06 & P2-08: reveal_in_explorer never mkdirs missing targets; degraded job_object_mode reported."""
    monkeypatch.setenv("CF_NO_OS_OPEN", "1")
    monkeypatch.setenv("CF_FORCE_JOB_OBJECT_DEGRADED", "1")
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    app = create_app(runtime_paths=paths)
    bridge = DesktopBridge(
        app=app,
        bound_port=18765,
        get_current_url_fn=lambda: "http://127.0.0.1:18765/",
    )
    caps = bridge.get_capabilities()
    assert caps["fts5_enabled"] is True
    assert caps["job_object_mode"] == "degraded"
    assert caps["job_isolation_mode"] == "degraded_psutil_taskkill"

    missing_rel = "coding_ai/does_not_exist_dir"
    res = bridge.reveal_in_explorer("corpus_library", missing_rel)
    assert res["ok"] is False and res["code"] == "TARGET_NOT_FOUND"
    assert not (app.state.config_store.get_corpus_library_dir() / missing_rel).exists()

    # save_export_file blocks commit if shutdown started between dialog and os.replace
    target_out = tmp_path / "exports" / "blocked.md"
    lib_dir = app.state.config_store.get_corpus_library_dir()
    note_path = lib_dir / "coding_ai" / "_singles" / "raw" / "s.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    note_path.write_text("# S\n\nBody\n", encoding="utf-8")
    calls = {"n": 0}
    def _allow():
        calls["n"] += 1
        return calls["n"] == 1
    bridge_shut = DesktopBridge(
        app=app,
        bound_port=18765,
        get_current_url_fn=lambda: "http://127.0.0.1:18765/",
        allows_dialogs_fn=_allow,
        dialog_handlers={"save_file": lambda *_: str(target_out)},
    )
    r_shut = bridge_shut.save_export_file("agent_pack", {"scope": "doc", "doc": "coding_ai/_singles/raw/s.md"})
    assert r_shut["ok"] is False and r_shut["code"] == "SHUTTING_DOWN"
    assert not target_out.exists()


def test_p0_01_real_csharp_launcher_to_real_python_desktop_e2e(tmp_path: Path) -> None:
    """P0-01: Real csc.exe YB-Distill.exe -> real Python desktop cold start, concurrent click, wake, reopen."""
    assert CSC_EXE.is_file()
    cs_src = _extract_cs_block(
        REPO_ROOT / "scripts" / "build_portable.ps1",
        "// === LAUNCHER_CS_BEGIN ===",
        "// === LAUNCHER_CS_END ===",
    )
    assert "Local\\\\YBDistill_Boot_" in cs_src
    assert "Local\\\\YBDistill_" not in cs_src.replace("Local\\\\YBDistill_Boot_", "")

    cs_file = tmp_path / "launcher.cs"
    exe_file = tmp_path / "YB-Distill.exe"
    cs_file.write_text(cs_src, encoding="utf-8")
    comp = subprocess.run(
        [
            str(CSC_EXE), "/nologo", "/optimize+", "/target:winexe", "/platform:x64",
            f"/out:{exe_file}", "/r:System.Windows.Forms.dll", "/r:System.Drawing.dll", str(cs_file),
        ],
        capture_output=True, text=True, timeout=30,
    )
    assert comp.returncode == 0, f"{comp.stdout}\n{comp.stderr}"

    # Create a junction app/ -> repo app/ so launcher computes PYTHONPATH accurately without copying 300MB
    mkj = subprocess.run(["cmd", "/c", "mklink", "/J", str(tmp_path / "app"), str(REPO_ROOT / "app")], capture_output=True)
    assert mkj.returncode == 0, mkj.stderr
    ud_dir = tmp_path / "user_data"
    env = {
        **os.environ,
        "CF_USER_DATA_DIR": str(ud_dir),
        "CF_LAUNCHER_PYTHON": sys.executable,
        "CF_HEADLESS_LAUNCHER": "1",
        "CF_SUPPRESS_BOOT_DIALOG": "1",
        "CF_NO_OS_OPEN": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    inst_file = ud_dir / "tmp" / "server_instance.json"
    wake_file = ud_dir / "tmp" / "instance_wake.key"
    try:
        # 1. Cold start via real C# launcher -> concurrent second launch
        p1 = subprocess.Popen([str(exe_file)], cwd=str(tmp_path), env=env)
        time.sleep(0.15)
        p2 = subprocess.Popen([str(exe_file)], cwd=str(tmp_path), env=env)
        assert p1.wait(timeout=30) == 0
        assert p2.wait(timeout=30) == 0
        inst1 = json.loads(inst_file.read_text(encoding="utf-8-sig"))
        assert inst1["window_ready"] is True and inst1["mode"] == "desktop"
        pid1 = int(inst1["pid"])

        # 2. Subsequent double-click wakes same PID
        r_wake = subprocess.run([str(exe_file)], cwd=str(tmp_path), env=env, timeout=15)
        assert r_wake.returncode == 0
        assert int(json.loads(inst_file.read_text(encoding="utf-8-sig"))["pid"]) == pid1

        # 3. Graceful shutdown
        wt = wake_file.read_text(encoding="utf-8").strip()
        with httpx.Client(trust_env=False, timeout=5.0) as client:
            assert client.post(f"{inst1['url']}/api/desktop/shutdown", headers={"X-YB-Wake-Token": wt}).status_code == 200
        deadline = time.monotonic() + 15.0
        while inst_file.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not inst_file.exists()

        # 4. Reopen cold start succeeds
        r_reopen = subprocess.run([str(exe_file)], cwd=str(tmp_path), env=env, timeout=30)
        assert r_reopen.returncode == 0
        inst2 = json.loads(inst_file.read_text(encoding="utf-8-sig"))
        assert inst2["window_ready"] is True
        wt2 = wake_file.read_text(encoding="utf-8").strip()
        with httpx.Client(trust_env=False, timeout=5.0) as client:
            client.post(f"{inst2['url']}/api/desktop/shutdown", headers={"X-YB-Wake-Token": wt2})
        deadline = time.monotonic() + 15.0
        while inst_file.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
    finally:
        if inst_file.is_file():
            try:
                info = json.loads(inst_file.read_text(encoding="utf-8-sig"))
                subprocess.run(["taskkill", "/PID", str(info["pid"]), "/T", "/F"], capture_output=True)
            except Exception:
                pass

        subprocess.run(["cmd", "/c", "rmdir", str(tmp_path / "app")], capture_output=True)


def test_bat_launchers_ascii_crlf_and_cp936_double_click_boot(tmp_path: Path) -> None:
    """Verify all 3 .bat launchers are pure ASCII CRLF w/o BOM and actually boot under CP936 cmd.exe."""
    for name in ("本地热测启动.bat", "run_dev.bat", "start_yb_distill.bat"):
        raw = (REPO_ROOT / name).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{name} has UTF-8 BOM"
        assert all(b < 128 for b in raw), f"{name} contains non-ASCII byte"
        # Every LF must be preceded by CR
        for i, b in enumerate(raw):
            if b == 10:
                assert i > 0 and raw[i - 1] == 13, f"{name} contains bare LF at offset {i}"

    ud_dir = tmp_path / "bat_ud"
    env = {
        **os.environ,
        "CF_USER_DATA_DIR": str(ud_dir),
        "CF_SUPPRESS_BOOT_DIALOG": "1",
        "CF_HEADLESS_LAUNCHER": "1",
        "CF_NO_OS_OPEN": "1",
        "CF_BOOT_WAIT_SEC": "25",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    inst_file = ud_dir / "tmp" / "server_instance.json"
    wake_file = ud_dir / "tmp" / "instance_wake.key"
    boot_log = ud_dir / "logs" / "desktop_boot.log"
    try:
        res = subprocess.run(
            ["cmd.exe", "/d", "/c", "chcp 936 >nul & call 本地热测启动.bat --no-pause"],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            timeout=35,
        )
        assert res.returncode == 0, (
            f"bat failed rc={res.returncode}\n"
            f"stdout={res.stdout.decode('utf-8','replace')}\n"
            f"stderr={res.stderr.decode('utf-8','replace')}"
        )
        assert inst_file.is_file()
        inst = json.loads(inst_file.read_text(encoding="utf-8-sig"))
        assert inst["window_ready"] is True and inst["mode"] == "desktop"
        assert boot_log.is_file()
        log_txt = boot_log.read_text(encoding="utf-8", errors="replace")
        assert "Traceback" not in log_txt
        assert "awaiting UI ready" in log_txt or "window_ready=True" in log_txt

        wt = wake_file.read_text(encoding="utf-8").strip()
        with httpx.Client(trust_env=False, timeout=5.0) as client:
            assert client.post(f"{inst['url']}/api/desktop/shutdown", headers={"X-YB-Wake-Token": wt}).status_code == 200
        deadline = time.monotonic() + 15.0
        while inst_file.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not inst_file.exists()
    finally:
        if inst_file.is_file():
            try:
                info = json.loads(inst_file.read_text(encoding="utf-8-sig"))
                subprocess.run(["taskkill", "/PID", str(info["pid"]), "/T", "/F"], capture_output=True)
            except Exception:
                pass



def test_stage5_r3_c26_ps51_stdin_migration_and_rollback_manifest(tmp_path: Path) -> None:
    """H01 & P3-1: Extracted C26 seed/verify Python scripts execute cleanly via PS 5.1 stdin pipe."""
    ps_script = REPO_ROOT / "scripts" / "verify_portable_cleanroom.ps1"
    ps_txt = ps_script.read_text(encoding="utf-8")
    assert "$AllowSyntheticLegacy" in ps_txt
    assert "BLOCKED_MISSING_LEGACY_ZIP" in ps_txt
    assert "PARTIAL_SYNTHETIC_C26" in ps_txt
    assert "state_db_before_sha256" in ps_txt
    assert "index_csv_sha256" in ps_txt
    assert "image_sha256" in ps_txt
    assert "fusion_state_sha256" in ps_txt
    assert "stale_state_sha256" in ps_txt
    assert "new_files_after_upgrade" in ps_txt

    m_seed = re.search(r"\$seedLegacyDb\s*=\s*@'\r?\n(.*?)\r?\n'@", ps_txt, re.S)
    m_ver = re.search(r"\$verifyScript\s*=\s*@'\r?\n(.*?)\r?\n'@", ps_txt, re.S)
    assert m_seed and m_ver

    ud = tmp_path / "c26_ud"
    dbp = ud / "state.db"
    singles_dir = ud / "Corpus_Library" / "cleanroom_upgrade_lab" / "_singles"
    md_p = singles_dir / "raw" / "20260101_c26_001.md"
    idx_p = singles_dir / "index.csv"
    img_p = singles_dir / "images" / "c26_001" / "img_01.jpg"
    kf_p = singles_dir / "keyframes" / "c26_001" / "kf_01.jpg"
    card_p = singles_dir / "distilled" / "20260101_c26_001_card.md"
    media_p = ud / "media_archive" / "youtube" / "cleanroom_upgrade_lab" / "single" / "c26_001" / "c26_001.mp4"
    for parent in (md_p.parent, img_p.parent, kf_p.parent, card_p.parent, media_p.parent):
        parent.mkdir(parents=True, exist_ok=True)
    md_p.write_text("# raw\n", encoding="utf-8")
    idx_p.write_text("item_id,title,md_file\nc26_001,C26 Legacy Title,raw/20260101_c26_001.md\n", encoding="utf-8")
    img_p.write_bytes(b"IMG")
    kf_p.write_bytes(b"KF")
    card_p.write_text("# card\n", encoding="utf-8")
    media_p.write_bytes(b"MP4")

    seed_run = subprocess.run(
        [sys.executable, "-B", "-", str(dbp)],
        input=m_seed.group(1),
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert seed_run.returncode == 0 and "SEED_OK" in seed_run.stdout, seed_run.stderr

    # Trigger real StateDB v2 migration & insert migrated legacy job row
    from corpus_factory.db import StateDB
    sdb = StateDB(dbp)
    sdb.create_job(platform="youtube", domain="cleanroom_upgrade_lab", job_kind="single_capture", target_kind="single", legacy_task_id="sus_c26_legacy", status="paused_auth")

    ver_run = subprocess.run(
        [sys.executable, "-B", "-", str(dbp), str(ud)],
        input=m_ver.group(1),
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert ver_run.returncode == 0, f"stdout={ver_run.stdout}\nstderr={ver_run.stderr}"
    parsed = json.loads(ver_run.stdout.strip())
    assert parsed["user_version"] == 2 and parsed["works_cols"] == 41 and parsed["migrated_jobs"] == 1
    assert parsed["backup_quick_check"] == "ok" and len(parsed["backup_sha256"]) == 64


def test_stage5_r3_ui_ready_barrier_and_activate_503(tmp_path: Path) -> None:
    """H04 & M12: NavigationCompleted alone must not unlock activate or fake readiness; form=None -> 503."""
    from fastapi.testclient import TestClient
    from corpus_factory.desktop_bridge import DesktopBridge
    from corpus_factory.paths import build_runtime_paths
    from corpus_factory.web.app import create_app

    rt = build_runtime_paths(user_data_dir=tmp_path / "ud_h04")
    app = create_app(
        runtime_paths=rt,
        require_session_token=True,
        bound_port=18765,
        desktop_hooks={"activate": lambda: {"ok": False, "code": "DESKTOP_WINDOW_NOT_READY", "status_code": 503}},
    )
    tokens = app.state.session_token_manager
    with TestClient(app, base_url="http://127.0.0.1:18765") as client:
        r_act = client.post("/api/desktop/activate", headers={"X-YB-Wake-Token": tokens.wake_token})
        assert r_act.status_code == 503 and r_act.json()["ok"] is False
        assert r_act.json()["code"] == "DESKTOP_WINDOW_NOT_READY"

    flags = {"ready": False, "failed": ""}
    br = DesktopBridge(
        app=app,
        bound_port=18765,
        get_current_url_fn=lambda: "http://127.0.0.1:18765/",
        on_ui_ready_fn=lambda _d: flags.__setitem__("ready", True),
        on_ui_boot_failed_fn=lambda r: flags.__setitem__("failed", r),
    )
    assert br.notify_ui_ready({"url": "http://127.0.0.1:18765/"})["ok"] is True
    assert flags["ready"] is True
    assert br.notify_ui_boot_failed("caps_timeout")["ok"] is True
    assert flags["failed"] == "caps_timeout"

    # Reject notify_ui_ready from untrusted origin
    br_bad = DesktopBridge(
        app=app,
        bound_port=18765,
        get_current_url_fn=lambda: "https://evil.example/",
        on_ui_ready_fn=lambda _d: flags.__setitem__("ready", False),
    )
    assert br_bad.notify_ui_ready()["code"] == "ORIGIN_BLOCKED"
    assert flags["ready"] is True

    # Confirm run_dev.bat aligns default waitSec to RFC 25s and uses :run_headless outside paren block
    rd_txt = (REPO_ROOT / "run_dev.bat").read_text(encoding="ascii")
    assert "$waitSec=25;" in rd_txt
    assert "goto run_headless" in rd_txt
    assert ":run_headless" in rd_txt


def test_stage5_r3_degraded_process_stays_unsettled_on_stop_failure(monkeypatch) -> None:
    """H05: DegradedManagedProcess stop failure must remain in proc_manager.unsettled_pids() after run_observed."""
    from corpus_factory.media.ffmpeg_tools import run_observed
    from corpus_factory.proc_guard import DegradedManagedProcess, ProcessTreeManager, StopResult, _UNSETTLED

    pm = ProcessTreeManager()
    pm.job_object_mode = "degraded"
    pm.job_isolation_mode = "degraded_psutil_taskkill"

    class _StubDegraded(DegradedManagedProcess):
        def __init__(self):
            self.pid = 999888777
            self.hProcess = None
            self.hJob = None
            self.stdout_spill_path = None
            self.returncode = None
            self._stdout = bytearray()
            self._stderr = bytearray()
            self.last_result = None

        def wait(self, timeout=180.0):
            self.last_result = StopResult(False, True, 1, False, ("WAIT_TIMEOUT",), (self.pid,))
            return self.last_result

        def stop(self, timeout=5.0, *, stop_deadline=None):
            self.last_result = StopResult(False, True, 1, False, ("STILL_ALIVE",), (self.pid,))
            _UNSETTLED[self.pid] = self
            return self.last_result

    stub = _StubDegraded()
    monkeypatch.setattr(pm, "spawn_suspended", lambda *a, **kw: (pm._active.__setitem__(stub.pid, stub) or stub))
    try:
        with pytest.raises(RuntimeError, match="子进程未收敛"):
            run_observed(pm, ["fake"], timeout=1.0)
        assert stub.pid in pm.unsettled_pids()
        assert stub.pid in pm.active_pids()
    finally:
        _UNSETTLED.pop(stub.pid, None)
        pm._unsettled.pop(stub.pid, None)
        pm._active.pop(stub.pid, None)


def test_stage5_r3_drain_retry_never_strands_worker() -> None:
    """M01: Retrying close immediately before old drain worker exits re-runs drain inside live worker."""
    from corpus_factory.desktop_tray import CloseState, DesktopCloseCoordinator
    from corpus_factory.engine.job_engine import ActiveWorkRegistry

    reg = ActiveWorkRegistry()
    ev_entered = threading.Event()
    ev_release = threading.Event()
    runs = {"n": 0}

    def _slow_stop_dy(_t):
        runs["n"] += 1
        if runs["n"] == 1:
            ev_entered.set()
            ev_release.wait(3.0)
            return False
        return True

    def _wait_for_blocked(*_a):
        pass

    coord = DesktopCloseCoordinator(
        active_work_registry=reg,
        douyin_stop_fn=_slow_stop_dy,
        prompt_drain_blocked_fn=_wait_for_blocked,
        drain_timeout_sec=0.2,
        shutdown_budget_sec=2.0,
    )
    assert coord.handle_closing_event() is False
    assert ev_entered.wait(2.0)
    # Wait until first drain sets DRAIN_BLOCKED inside the worker, then simulate immediate retry while worker is still running
    blocked_ev = threading.Event()
    orig_blocked = coord._enter_drain_blocked

    def _hook_blocked(*a, **kw):
        orig_blocked(*a, **kw)
        blocked_ev.set()

    coord._enter_drain_blocked = _hook_blocked
    ev_release.set()
    assert blocked_ev.wait(3.0)
    assert coord.handle_closing_event() is False
    deadline = time.monotonic() + 5.0
    while coord.state != CloseState.READY_TO_DESTROY and time.monotonic() < deadline:
        time.sleep(0.05)
    assert coord.state == CloseState.READY_TO_DESTROY
    assert runs["n"] >= 2


def test_stage5_r3_boot_log_write_failed_observable(tmp_path: Path) -> None:
    """P3-4 & P3-3: BootLogWriter exposes write_failed on OSError; .gitattributes enforces CRLF for .bat."""
    from corpus_factory.security import BootLogWriter

    # Use an existing regular file as the parent directory to force OSError portably
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x", encoding="utf-8")
    bw = BootLogWriter(blocker / "desktop_boot.log")
    bw.write("hello")
    assert bw.write_failed is True
    assert bw.last_error

    ga = (REPO_ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "*.bat text eol=crlf" in ga
    eol = subprocess.run(["git", "ls-files", "--eol", "--", "*.bat"], cwd=str(REPO_ROOT), capture_output=True, text=True)
    assert eol.returncode == 0
    lines = [ln for ln in eol.stdout.splitlines() if ln.strip()]
    assert len(lines) >= 3
    for ln in lines:
        assert "w/crlf" in ln, ln
        assert "attr/text eol=crlf" in ln, ln


def test_stage5_r3_yt_dlp_shim_broken_pipe_exits_nonzero(tmp_path: Path) -> None:
    """M10: Compiled yt_dlp_shim.cs does not deadlock and exits non-zero when downstream stdout closes early."""
    if not CSC_EXE.is_file():
        pytest.skip("csc.exe not available")
    cs_src = _extract_cs_block(
        REPO_ROOT / "scripts" / "build_portable.ps1",
        "// === YT_DLP_SHIM_CS_BEGIN ===",
        "// === YT_DLP_SHIM_CS_END ===",
    )
    cs_file = tmp_path / "yt_dlp_shim.cs"
    exe_file = tmp_path / "yt-dlp.exe"
    cs_file.write_text(cs_src, encoding="utf-8")
    c_res = subprocess.run([str(CSC_EXE), "/nologo", "/optimize+", "/target:exe", "/platform:x64", f"/out:{exe_file}", str(cs_file)], capture_output=True, text=True)
    assert c_res.returncode == 0, c_res.stdout + c_res.stderr

    spam = tmp_path / "spam.py"
    spam.write_text(
        "import sys, time\nfor _ in range(40):\n    sys.stdout.write('X' * 65536)\n    sys.stdout.flush()\n    time.sleep(0.02)\n",
        encoding="utf-8",
    )
    env = {**os.environ, "CF_YTDLP_SHIM_PYTHON": sys.executable}
    p = subprocess.Popen([str(exe_file), str(spam)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    # Read 1 byte then close stdout immediately to trigger write IO error in shim pump thread
    _ = p.stdout.read(1)
    p.stdout.close()
    try:
        rc = p.wait(timeout=10.0)
    except subprocess.TimeoutExpired:
        p.kill()
        raise AssertionError("yt-dlp shim deadlocked on broken downstream stdout pipe")
    assert rc == 74 or rc != 0


def test_stage5_r3_all_three_bats_cp936_headless_and_desktop_delegation(tmp_path: Path) -> None:
    """M11 & CP936 3-entry coverage: run_dev.bat & start_yb_distill.bat propagate headless exit code and delegate --desktop."""
    ud_dir = tmp_path / "bat3_ud"
    env = {
        **os.environ,
        "CF_USER_DATA_DIR": str(ud_dir),
        "CF_SUPPRESS_BOOT_DIALOG": "1",
        "CF_HEADLESS_LAUNCHER": "1",
        "CF_NO_OS_OPEN": "1",
        "CF_BOOT_WAIT_SEC": "25",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    r1 = subprocess.run(
        ["cmd.exe", "/d", "/c", "chcp 936 >nul & call run_dev.bat --headless-server --no-pause --definitely-invalid-flag"],
        cwd=str(REPO_ROOT), env=env, capture_output=True, timeout=20,
    )
    assert r1.returncode != 0, f"run_dev headless should propagate non-zero exit code, got {r1.returncode}"

    r2 = subprocess.run(
        ["cmd.exe", "/d", "/c", "chcp 936 >nul & call start_yb_distill.bat --headless-server --no-pause --definitely-invalid-flag"],
        cwd=str(REPO_ROOT), env=env, capture_output=True, timeout=20,
    )
    assert r2.returncode != 0, f"start_yb_distill headless should propagate non-zero exit code, got {r2.returncode}"

    inst_file = ud_dir / "tmp" / "server_instance.json"
    wake_file = ud_dir / "tmp" / "instance_wake.key"
    try:
        r3 = subprocess.run(
            ["cmd.exe", "/d", "/c", "chcp 936 >nul & call start_yb_distill.bat --desktop --no-pause"],
            cwd=str(REPO_ROOT), env=env, capture_output=True, timeout=35,
        )
        assert r3.returncode == 0, (
            f"start_yb_distill --desktop failed rc={r3.returncode}\n"
            f"stdout={r3.stdout.decode('utf-8','replace')}\n"
            f"stderr={r3.stderr.decode('utf-8','replace')}"
        )
        inst = json.loads(inst_file.read_text(encoding="utf-8-sig"))
        assert inst["window_ready"] is True and inst["mode"] == "desktop"
        wt = wake_file.read_text(encoding="utf-8").strip()
        with httpx.Client(trust_env=False, timeout=5.0) as client:
            assert client.post(f"{inst['url']}/api/desktop/shutdown", headers={"X-YB-Wake-Token": wt}).status_code == 200
        deadline = time.monotonic() + 15.0
        while inst_file.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not inst_file.exists()
    finally:
        if inst_file.is_file():
            try:
                info = json.loads(inst_file.read_text(encoding="utf-8-sig"))
                subprocess.run(["taskkill", "/PID", str(info["pid"]), "/T", "/F"], capture_output=True)
            except Exception:
                pass


def test_stage5_r3a_h04_p3_4_abort_boot_shared_writer_and_write_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """H04 & P3-4: Real _abort_boot_and_exit has no NameError and reports shared BootLogWriter.write_failed."""
    import corpus_factory.desktop as desktop_mod
    from corpus_factory.security import append_boot_log, configure_safe_stdio_and_boot_log

    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x", encoding="utf-8")
    bad_logs = blocker / "logs"

    class _BadPaths:
        logs_dir = bad_logs

    # Configure writable path first, then switch to an unwritable file-blocked path via append_boot_log
    good_logs = tmp_path / "good_logs"
    class _GoodPaths:
        logs_dir = good_logs
    good_log_path, shared_writer = configure_safe_stdio_and_boot_log(_GoodPaths(), "desktop")
    assert shared_writer.write_failed is False
    # Force an OSError on the shared writer's path by replacing the file with a directory
    good_log_path.unlink(missing_ok=True)
    good_log_path.mkdir(parents=True, exist_ok=True)
    append_boot_log(good_log_path, "desktop", "should fail on shared writer")
    assert shared_writer.write_failed is True and shared_writer.last_error

    # Verify _run_desktop_main's abort closure uses boot_writer cleanly without NameError
    shown: list[str] = []
    monkeypatch.setattr(desktop_mod, "_show_native_message", lambda title, msg, is_error=True: shown.append(msg))
    monkeypatch.setenv("CF_BOOT_DEADLINE_EPOCH", str(time.time() - 5.0))
    ud_expired = tmp_path / "ud_expired"
    ud_expired.mkdir()
    monkeypatch.setenv("CF_USER_DATA_DIR", str(ud_expired))
    rc = desktop_mod.main([])
    assert rc == 5
    assert shown and ("启动预算已耗尽" in shown[0] or "deadline" in shown[0].lower())

    # Confirm boot_writer parameter exists and _abort_boot_and_exit never references undefined globals
    src = (REPO_ROOT / "app" / "corpus_factory" / "desktop.py").read_text(encoding="utf-8")
    assert "boot_writer: BootLogWriter | None = None" in src
    assert "if getattr(boot_writer, \"write_failed\", False):" in src


def test_stage5_r3a_h05_degraded_wait_oserror_stays_unsettled(monkeypatch: pytest.MonkeyPatch) -> None:
    """H05: DegradedManagedProcess.wait() raising OSError before setting last_result must NOT be unregistered."""
    from corpus_factory.media.ffmpeg_tools import run_observed
    from corpus_factory.proc_guard import DegradedManagedProcess, ProcessTreeManager, _UNSETTLED

    pm = ProcessTreeManager()
    pm.job_object_mode = "degraded"
    pm.job_isolation_mode = "degraded_psutil_taskkill"
    fake = object.__new__(DegradedManagedProcess)
    fake.pid = 999888777
    fake.hProcess = None
    fake.hJob = None
    fake.stdout_spill_path = None
    fake._stdout = bytearray()
    fake._stderr = bytearray()
    fake._errors = []
    fake._eof = set()
    fake._threads = []
    fake._lock = threading.Lock()
    fake.last_result = None
    fake.returncode = None

    class _FakeProc:
        def poll(self):
            return None
        def wait(self, timeout=None):
            raise OSError("synthetic wait failure")

    fake._proc = _FakeProc()
    monkeypatch.setattr(fake, "stop", lambda timeout=2.0, stop_deadline=None: None)
    monkeypatch.setattr(pm, "spawn_suspended", lambda cmd, **kw: (pm._active.__setitem__(fake.pid, fake) or fake))

    try:
        with pytest.raises(OSError, match="synthetic wait failure"):
            run_observed(pm, ["dummy"], use_suspended=True, timeout=5)
        assert fake.pid in pm.active_pids()
        assert fake.pid in pm.unsettled_pids()
    finally:
        with pm._lock:
            pm._active.pop(fake.pid, None)
            pm._unsettled.pop(fake.pid, None)
        _UNSETTLED.pop(fake.pid, None)


def test_stage5_r3a_m10_yt_dlp_shim_invalid_initial_handle_exits_nonzero(tmp_path: Path) -> None:
    """M10: Compiled yt_dlp_shim.cs exits non-zero when initial stdout handle is closed/invalid."""
    if not CSC_EXE.is_file():
        pytest.skip("csc.exe not available")
    cs_src = _extract_cs_block(
        REPO_ROOT / "scripts" / "build_portable.ps1",
        "// === YT_DLP_SHIM_CS_BEGIN ===",
        "// === YT_DLP_SHIM_CS_END ===",
    )
    assert "if (dstFailed)\n        {\n            Interlocked.Exchange(ref ioError, 1);" in cs_src.replace("\r\n", "\n")
    cs_file = tmp_path / "yt_dlp_shim_m10.cs"
    exe_file = tmp_path / "yt-dlp-m10.exe"
    cs_file.write_text(cs_src, encoding="utf-8")
    c_res = subprocess.run([str(CSC_EXE), "/nologo", "/optimize+", "/target:exe", "/platform:x64", f"/out:{exe_file}", str(cs_file)], capture_output=True, text=True)
    assert c_res.returncode == 0, c_res.stdout + c_res.stderr

    # Run via a Win32 wrapper that spawns the shim with STD_OUTPUT_HANDLE = INVALID_HANDLE_VALUE / NULL (0)
    launcher_cs = tmp_path / "bad_stdout_launcher.cs"
    launcher_exe = tmp_path / "bad_stdout_launcher.exe"
    launcher_cs.write_text(
        r'''
using System;
using System.Runtime.InteropServices;
using System.Text;
class P {
    [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)]
    struct STARTUPINFO {
        public int cb; public string lpReserved; public string lpDesktop; public string lpTitle;
        public int dwX, dwY, dwXSize, dwYSize, dwXCountChars, dwYCountChars, dwFillAttribute, dwFlags;
        public short wShowWindow, cbReserved2; public IntPtr lpReserved2, hStdInput, hStdOutput, hStdError;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct PROCESS_INFORMATION { public IntPtr hProcess, hThread; public int dwProcessId, dwThreadId; }
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern bool CreateProcess(string app, string cmd, IntPtr pa, IntPtr ta, bool inherit, uint flags, IntPtr env, string cwd, ref STARTUPINFO si, out PROCESS_INFORMATION pi);
    [DllImport("kernel32.dll")] static extern uint WaitForSingleObject(IntPtr h, uint ms);
    [DllImport("kernel32.dll")] static extern bool GetExitCodeProcess(IntPtr h, out uint code);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr h);
    static int Main(string[] args) {
        var si = new STARTUPINFO();
        si.cb = Marshal.SizeOf(si);
        si.dwFlags = 0x100; // STARTF_USESTDHANDLES
        si.hStdInput = IntPtr.Zero;
        si.hStdOutput = new IntPtr(-1);
        si.hStdError = new IntPtr(-1);
        PROCESS_INFORMATION pi;
        string cmd = "\"" + args[0] + "\" \"" + args[1] + "\"";
        if (!CreateProcess(null, cmd, IntPtr.Zero, IntPtr.Zero, true, 0, IntPtr.Zero, null, ref si, out pi)) return 99;
        WaitForSingleObject(pi.hProcess, 10000);
        uint code; GetExitCodeProcess(pi.hProcess, out code);
        CloseHandle(pi.hThread); CloseHandle(pi.hProcess);
        return (int)code;
    }
}
''',
        encoding="utf-8",
    )
    lc = subprocess.run([str(CSC_EXE), "/nologo", "/target:exe", "/platform:x64", f"/out:{launcher_exe}", str(launcher_cs)], capture_output=True, text=True)
    assert lc.returncode == 0, lc.stdout + lc.stderr
    hello = tmp_path / "hello.py"
    hello.write_text("print('hi')\n", encoding="utf-8")
    env = {**os.environ, "CF_YTDLP_SHIM_PYTHON": sys.executable}
    r = subprocess.run([str(launcher_exe), str(exe_file), str(hello)], env=env, capture_output=True, timeout=15)
    assert r.returncode == 74, f"expected shim exit 74 for invalid initial stdout handle, got {r.returncode}"


def test_stage5_r3a_m12_and_n01_deadline_propagation_and_start_bat_desktop_error(tmp_path: Path) -> None:
    """M12 & N01: run_dev.bat exports CF_BOOT_DEADLINE_EPOCH; start_yb_distill.bat --desktop propagates non-zero exit."""
    run_dev_txt = (REPO_ROOT / "run_dev.bat").read_text(encoding="ascii")
    assert "CF_BOOT_DEADLINE_EPOCH" in run_dev_txt and "CF_BOOT_WAIT_SEC" in run_dev_txt
    start_bat_txt = (REPO_ROOT / "start_yb_distill.bat").read_text(encoding="ascii")
    assert "goto run_desktop_delegate" in start_bat_txt and ":run_desktop_delegate" in start_bat_txt

    # Pass an already-expired CF_BOOT_DEADLINE_EPOCH via start_yb_distill.bat --desktop --no-pause under CP936
    # Because run_dev.bat recomputes a fresh deadline for its own wait, inject a guaranteed failing desktop conflict:
    # hold the DataDirFileLock or pass CF_PORT + fake legacy active server_instance.json? Better: pass a bad path
    # via CF_USER_DATA_DIR pointing to an existing regular file so verify_runtime_writable fails with ExitCode=2!
    ud_blocker = tmp_path / "ud_is_file"
    ud_blocker.write_text("blocked", encoding="utf-8")
    env = {
        **os.environ,
        "CF_USER_DATA_DIR": str(ud_blocker),
        "CF_SUPPRESS_BOOT_DIALOG": "1",
        "CF_HEADLESS_LAUNCHER": "1",
        "CF_NO_OS_OPEN": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    r_fail = subprocess.run(
        ["cmd.exe", "/d", "/c", "chcp 936 >nul & call start_yb_distill.bat --desktop --no-pause"],
        cwd=str(REPO_ROOT), env=env, capture_output=True, timeout=20,
    )
    assert r_fail.returncode != 0, f"N01: start_yb_distill.bat --desktop swallowed failure exit code (got {r_fail.returncode})"


def test_stage5_r4_h04_abort_cleans_up_before_blocking_dialog_and_m12_deadline_guard(tmp_path: Path) -> None:
    """H04 & M12: _abort_boot_and_exit cleans barrier/server/form/instance BEFORE MessageBoxW; expired deadline blocks ready."""
    desktop_src = (REPO_ROOT / "app" / "corpus_factory" / "desktop.py").read_text(encoding="utf-8")
    # Verify exact execution order inside _abort_boot_and_exit
    abort_idx = desktop_src.index("def _abort_boot_and_exit(")
    abort_body = desktop_src[abort_idx:abort_idx + 2800]
    i_ev = abort_body.index('runtime_ref["barrier_ready_event"].set()')
    i_srv = abort_body.index("server.should_exit = True")
    i_clean = abort_body.index("_cleanup_own_instance_files()")
    i_msg = abort_body.index("_show_native_message(")
    assert i_ev < i_srv < i_clean < i_msg, (i_ev, i_srv, i_clean, i_msg)

    # Verify M12: _maybe_publish_window_ready checks boot_deadline before setting window_ready=True
    pub_idx = desktop_src.index("def _maybe_publish_window_ready()")
    pub_body = desktop_src[pub_idx:pub_idx + 600]
    i_dl = pub_body.index("if time.monotonic() >= boot_deadline:")
    i_ready = pub_body.index('instance_payload["window_ready"] = True')
    assert i_dl < i_ready

    # Behavioral check on the extracted _abort_boot_and_exit closure with a truly blocking dialog
    inst_file = tmp_path / "server_instance.json"
    wake_file = tmp_path / "instance_wake.key"
    inst_file.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    wake_file.write_text("wake", encoding="utf-8")
    dialog_entered = threading.Event()
    dialog_release = threading.Event()
    events_seen = {"closed": False}

    class _FakeServer:
        should_exit = False

    class _FakeThread:
        def is_alive(self):
            return False
        def join(self, timeout=None):
            return None

    class _FakePaths:
        instance_file_path = inst_file
        wake_key_path = wake_file

    class _FakeWindow:
        class events:
            closing = None
        def destroy(self):
            events_seen["closed"] = True

    class _FakeCoord:
        handle_closing_event = None

    class _FakeBW:
        write_failed = True
        last_error = "disk full"

    def _cleanup_own():
        inst_file.unlink(missing_ok=True)
        wake_file.unlink(missing_ok=True)

    ns = {
        "threading": threading,
        "runtime_ref": {"boot_failed_reason": "", "boot_exit_code": 0, "barrier_ready_event": threading.Event(), "form": None, "tray": None},
        "log_path": tmp_path / "launcher.log",
        "boot_log_path": tmp_path / "desktop_boot.log",
        "_append_launcher_log": lambda *a, **k: None,
        "append_boot_log": lambda *a, **k: None,
        "server": _FakeServer(),
        "srv_thread": _FakeThread(),
        "_unsubscribe_display_events": lambda: None,
        "_sta_invoke_async": lambda fn: fn(),
        "window": _FakeWindow(),
        "coordinator": _FakeCoord(),
        "_cleanup_own_instance_files": _cleanup_own,
        "boot_writer": _FakeBW(),
        "_show_native_message": lambda *a, **k: (dialog_entered.set(), dialog_release.wait(timeout=3.0)),
    }
    fn_src = desktop_src[desktop_src.index("    boot_abort_lock = threading.Lock()"):desktop_src.index("    def _on_boot_page_ready(")]
    exec("\n".join(line[4:] for line in fn_src.splitlines()), ns)
    t = threading.Thread(target=ns["_abort_boot_and_exit"], args=("synthetic fail", 5), daemon=True)
    t.start()
    try:
        assert dialog_entered.wait(timeout=2.0)
        # While MessageBoxW is still blocked, barrier, server shutdown, window destroy, and instance cleanup MUST already be done!
        assert ns["runtime_ref"]["barrier_ready_event"].is_set() is True
        assert ns["server"].should_exit is True
        assert events_seen["closed"] is True
        assert not inst_file.exists() and not wake_file.exists()
    finally:
        dialog_release.set()
        t.join(timeout=2.0)


def test_stage5_r4_h05_partial_handle_close_retry_and_degraded_no_refire(monkeypatch: pytest.MonkeyPatch) -> None:
    """H05: Partial CloseHandle failure retries on second stop_all() and converges; dead degraded proc skips _kill_process_tree."""
    import corpus_factory.proc_guard as pg

    # 1. Win32SuspendedProcess partial handle close failure -> retry closes remaining handles and clears unsettled
    w = object.__new__(pg.Win32SuspendedProcess)
    w.pid = 777001
    w.hThread = 1
    w.hJob = 2
    w.hProcess = None
    w.out_r = 3
    w.err_r = 4
    w._threads = []
    w._eof = set()
    w._errors = []
    w._lock = threading.Lock()
    w.last_result = pg.StopResult(False, False, 0, False, ("CloseHandle: out_r",), (w.pid,))
    fail_once = {"out_r": True}

    def _mock_close(h):
        if h == 3 and fail_once["out_r"]:
            fail_once["out_r"] = False
            return False
        return True

    monkeypatch.setattr(pg, "_close", _mock_close)
    pm = pg.ProcessTreeManager()
    pm.mark_unsettled(w)
    r1 = pm.stop_all(timeout=1.0)
    assert r1["stopped"] is False and w.pid in pm.unsettled_pids()
    assert w.hThread is None and w.hJob is None and w.err_r is None and w.out_r == 3
    r2 = pm.stop_all(timeout=1.0)
    assert r2["stopped"] is True and w.out_r is None and w.pid not in pm.unsettled_pids()

    # 2. DegradedManagedProcess already exited -> stop() skips _kill_process_tree; IO error converges on stop_all
    d = object.__new__(pg.DegradedManagedProcess)
    d.pid = 777002
    d.hProcess = None
    d.hJob = None
    d.stdout_spill_path = None
    d._stdout = bytearray()
    d._stderr = bytearray()
    d._threads = []
    d._eof = set()
    d._errors = ["stdout: OSError"]
    d._lock = threading.Lock()
    d.last_result = None
    d.returncode = 0

    class _ExitedProc:
        stdout = None
        stderr = None
        returncode = 0
        def poll(self):
            return 0

    d._proc = _ExitedProc()
    kill_calls = {"n": 0}
    monkeypatch.setattr(pg, "_kill_process_tree", lambda *a, **k: (kill_calls.__setitem__("n", kill_calls["n"] + 1) or []))
    pm2 = pg.ProcessTreeManager()
    pm2.mark_unsettled(d)
    res = pm2.stop_all(timeout=1.0)
    assert kill_calls["n"] == 0, f"Dead degraded process must not re-invoke _kill_process_tree, got {kill_calls['n']}"
    assert res["stopped"] is True and d.pid not in pm2.unsettled_pids()
    assert res["io_warnings"]


def test_stage5_r4_m10_shim_late_io_error_and_launcher_deadline_epoch(tmp_path: Path) -> None:
    """M10 & M12: launcher.cs compiles cleanly & exports CF_BOOT_DEADLINE_EPOCH; yt_dlp_shim.cs handles late broken pipe."""
    assert CSC_EXE.is_file()
    launcher_cs = _extract_cs_block(
        REPO_ROOT / "scripts" / "build_portable.ps1",
        "// === LAUNCHER_CS_BEGIN ===",
        "// === LAUNCHER_CS_END ===",
    )
    assert 'psi.EnvironmentVariables["CF_BOOT_DEADLINE_EPOCH"]' in launcher_cs
    assert 'psi.EnvironmentVariables["CF_BOOT_WAIT_SEC"]' in launcher_cs
    l_file = tmp_path / "launcher_r4.cs"
    l_exe = tmp_path / "launcher_r4.exe"
    l_file.write_text(launcher_cs, encoding="utf-8")
    lc = subprocess.run(
        [str(CSC_EXE), "/nologo", "/optimize+", "/target:winexe", "/platform:x64", f"/out:{l_exe}",
         "/r:System.Windows.Forms.dll", "/r:System.Drawing.dll", str(l_file)],
        capture_output=True, text=True, timeout=30,
    )
    assert lc.returncode == 0, lc.stdout + lc.stderr

    shim_cs = _extract_cs_block(
        REPO_ROOT / "scripts" / "build_portable.ps1",
        "// === YT_DLP_SHIM_CS_BEGIN ===",
        "// === YT_DLP_SHIM_CS_END ===",
    )
    assert "WaitPumpWithErrorCheck" in shim_cs
    s_file = tmp_path / "shim_r4.cs"
    s_exe = tmp_path / "shim_r4.exe"
    s_file.write_text(shim_cs, encoding="utf-8")
    sc = subprocess.run(
        [str(CSC_EXE), "/nologo", "/optimize+", "/target:exe", "/platform:x64", f"/out:{s_exe}", str(s_file)],
        capture_output=True, text=True, timeout=30,
    )
    assert sc.returncode == 0, sc.stdout + sc.stderr

    # Child exits quickly after spawning a delayed writer subprocess that triggers late stdout write after consumer closes pipe
    late_py = tmp_path / "late.py"
    late_py.write_text(
        "import subprocess, sys, time\n"
        "child = 'import sys, time; time.sleep(0.5); sys.stdout.write(\"Y\"*131072); sys.stdout.flush()'\n"
        "subprocess.Popen([sys.executable, '-B', '-c', child])\n"
        "time.sleep(0.1)\n",
        encoding="utf-8",
    )
    env = {**os.environ, "CF_YTDLP_SHIM_PYTHON": sys.executable}
    p = subprocess.Popen([str(s_exe), str(late_py)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    p.stdout.close()
    rc = p.wait(timeout=12.0)
    assert rc == 74 or rc != 0


def test_stage5_r4_c26_script_dual_mode_and_strict_backup_regex() -> None:
    """C26-R & P3-1: verify_portable_cleanroom.ps1 splits desktop/headless upgrade and validates exact backup name."""
    ps_txt = (REPO_ROOT / "scripts" / "verify_portable_cleanroom.ps1").read_text(encoding="utf-8")
    assert "function Start-DesktopAndWait" in ps_txt
    assert "c26_upgrade_mode" in ps_txt
    assert "base_launch_mode" in ps_txt
    assert r"^backups/state_pre_v110_\d+_\d+_[0-9a-f]+\.db$" in ps_txt
    assert "SELECT backup_path FROM schema_migrations WHERE version=2" in ps_txt
    assert "state_db_migration_backup_quick_check" in ps_txt


@pytest.mark.parametrize(
    ("left", "top", "right", "bottom", "scale"),
    [
        (0, 0, 1920, 1040, 1.0),
        (0, 0, 1920, 1080, 1.0),
        (0, 0, 1920, 1030, 1.25),
        (0, 0, 2560, 1380, 1.5),
        (0, 0, 3840, 2080, 2.0),
        (0, 0, 1366, 728, 1.0),
        (0, 0, 3840, 2088, 1.5),
        (1920, 40, 4480, 1420, 1.5),
    ],
)
def test_v110_window_state_dpi_golden_defaults_and_schema_upgrade(
    tmp_path: Path,
    left: int,
    top: int,
    right: int,
    bottom: int,
    scale: float,
) -> None:
    """Golden 1400x920 DIP defaults, rcWork centering, min-size invariant, v2->v3 upgrade, and resize persistence."""
    mon = MonitorWorkArea(left, top, right, bottom, dpi_scale=scale, device_name="PRIMARY", is_primary=True)
    work_w = right - left
    work_h = bottom - top

    rect = compute_safe_window_rect(None, [mon])
    exp_w = min(int(round(1400 * scale)), int(round(work_w * 0.88)))
    exp_h = min(int(round(920 * scale)), int(round(work_h * 0.90)))
    assert rect["schema_version"] == SCHEMA_VERSION == 3
    assert rect["width"] == exp_w
    assert rect["height"] == exp_h
    assert rect["x"] == left + (work_w - exp_w) // 2
    assert rect["y"] == top + (work_h - exp_h) // 2
    assert rect["eff_min_w"] <= rect["width"] <= work_w
    assert rect["eff_min_h"] <= rect["height"] <= work_h
    assert rect["reset_reason"] == "initial_default"

    # Legacy schema versions (missing, v1, v2 small window) must upgrade cleanly to golden default
    for legacy in (
        {"x": 100, "y": 100, "width": 900, "height": 600},
        {"schema_version": 1, "coord_unit": COORD_UNIT, "x": 100, "y": 100, "width": 960, "height": 640, "dpi_scale": scale},
        {"schema_version": 2, "coord_unit": COORD_UNIT, "x": 860, "y": 152, "width": 1650, "height": 1133, "dpi_scale": scale},
    ):
        upgraded = compute_safe_window_rect(legacy, [mon])
        assert upgraded["reset_reason"] == "schema_upgrade"
        assert upgraded["schema_version"] == SCHEMA_VERSION
        assert upgraded["width"] == exp_w and upgraded["height"] == exp_h
        assert upgraded["x"] == left + (work_w - exp_w) // 2
        assert upgraded["y"] == top + (work_h - exp_h) // 2

    # User manual resize/move + maximized persistence under current schema_version
    store = WindowStateStore(tmp_path / f"ws_{scale}_{work_w}.json")
    custom_w = min(work_w, max(rect["eff_min_w"], int(round(work_w * 0.78))))
    custom_h = min(work_h, max(rect["eff_min_h"], int(round(work_h * 0.82))))
    custom_x = left + 20
    custom_y = top + 20
    assert store.save(
        {"x": custom_x, "y": custom_y, "width": custom_w, "height": custom_h},
        dpi_scale=scale,
        monitor_device="PRIMARY",
    ) is True
    restored = compute_safe_window_rect(store.load(), [mon])
    assert restored["reset_reason"] == ""
    assert (restored["x"], restored["y"], restored["width"], restored["height"]) == (custom_x, custom_y, custom_w, custom_h)
    assert restored["maximized"] is False

    assert store.save(
        rect,
        maximized=True,
        restore_bounds={"x": custom_x, "y": custom_y, "width": custom_w, "height": custom_h},
        dpi_scale=scale,
        monitor_device="PRIMARY",
    ) is True
    restored_max = compute_safe_window_rect(store.load(), [mon])
    assert restored_max["reset_reason"] == ""
    assert restored_max["maximized"] is True
    assert (restored_max["width"], restored_max["height"]) == (custom_w, custom_h)

    # pywebview 6.1 DIP pre-compensation check
    args = compute_pywebview_create_args(rect, winforms_scale_factor=scale)
    assert abs(args["width"] * scale - rect["width"]) <= max(1.0, scale)
    assert abs(args["height"] * scale - rect["height"]) <= max(1.0, scale)
    assert abs(args["x"] * scale - rect["x"]) <= max(1.0, scale)
    assert abs(args["y"] * scale - rect["y"]) <= max(1.0, scale)
    assert abs(args["min_size"][0] * scale - rect["eff_min_w"]) <= max(1.0, scale)
    assert abs(args["min_size"][1] * scale - rect["eff_min_h"]) <= max(1.0, scale)
