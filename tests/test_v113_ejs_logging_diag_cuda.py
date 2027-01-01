"""v1.1.3 unit & integration tests: EJS runtime, scrubbed logging, diagnostics save dialog, CUDA fallback, and Codex audit regressions."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import uvicorn
import yaml
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from corpus_factory import __version__
from corpus_factory.adapters.base import SubtitleFetchResult
from corpus_factory.adapters.youtube import YouTubeAdapter
from corpus_factory.adapters.youtube.adapter import format_ytdlp_error
from corpus_factory.db import StateDB
from corpus_factory.desktop_bridge import DesktopBridge
from corpus_factory.engine.error_classifier import ErrorClass, classify_error
from corpus_factory.engine.job_engine import CaptureJobEngine
from corpus_factory.engine.recovery import run_startup_recovery
from corpus_factory.hardware import (
    format_gpu_short_name,
    invalidate_hardware_cache,
    probe_compute_environment,
)
from corpus_factory.media import whisper_engine
from corpus_factory.models import WorkMetadata
from corpus_factory.paths import build_runtime_paths, build_subprocess_env_with_bin, resolve_js_runtime
from corpus_factory.security import (
    ScrubbingFormatter,
    close_runtime_file_logging,
    configure_runtime_file_logging,
    export_diagnostics_zip_bytes,
    scrub_sensitive_text,
)
from corpus_factory.web import create_app


def test_v113_version_lockfile_and_ejs_module() -> None:
    import yt_dlp_ejs

    repo_root = Path(__file__).resolve().parents[1]
    assert __version__ == "1.1.3"
    assert getattr(yt_dlp_ejs, "version", "") == "0.9.0"
    pyproj = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "1.1.3"' in pyproj
    assert "yt-dlp-ejs==0.9.0" in pyproj
    index_html = (repo_root / "app" / "static" / "index.html").read_text(encoding="utf-8")
    assert index_html.count("?v=1.1.3") == 4
    assert "?v=1.1.2" not in index_html

    lock = json.loads((repo_root / "scripts" / "portable_build_lock.json").read_text(encoding="utf-8"))
    assert lock["app_version"] == "1.1.3"
    assert len(lock["packages"]) == 57
    assert lock["packages"]["yt-dlp-ejs"] == "0.9.0"
    assert lock["js_runtime_name"] in ("deno", "quickjs")
    assert lock["js_runtime_binary"] in ("deno.exe", "qjs.exe")
    assert len(lock["js_runtime_sha256"]) == 64
    assert len(lock["js_runtime_license_sha256"]) == 64


def test_v113_js_runtime_resolution_base_args_and_sub_ignore_no_formats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_app = tmp_path / "便携 空间" / "app"
    fake_bin = fake_app / "bin"
    fake_bin.mkdir(parents=True)
    exe_name = "deno.exe" if sys.platform == "win32" else "deno"
    js_bin = fake_bin / exe_name
    js_bin.write_bytes(b"stub")
    ytdlp_bin = fake_bin / ("yt-dlp.exe" if sys.platform == "win32" else "yt-dlp")
    ytdlp_bin.write_bytes(b"stub")

    rt = resolve_js_runtime(app_dir=fake_app)
    assert rt is not None
    assert rt[0] == "deno"
    assert rt[1] == js_bin.resolve()

    # Single canonical PATH key with bundled bin prepended (mixed case input)
    env = build_subprocess_env_with_bin(
        app_dir=fake_app,
        base_env={"Path": "/existing/1", "PATH": "/existing/2", "FOO": "bar"},
    )
    path_keys = [k for k in env if k.lower() == "path"]
    assert path_keys == ["PATH"]
    assert env["PATH"].startswith(str(fake_bin.resolve()))
    assert env["FOO"] == "bar"

    adapter = YouTubeAdapter(app_dir=fake_app, proxy_url="http://127.0.0.1:7897")
    base_args = adapter.build_ytdlp_base_args()
    assert "--no-js-runtimes" in base_args
    assert "--js-runtimes" in base_args
    rt_arg = base_args[base_args.index("--js-runtimes") + 1]
    assert rt_arg == f"deno:{js_bin.resolve()}"

    # P2-08: When bundled JS runtime is missing, --no-js-runtimes MUST STILL be emitted!
    monkeypatch.setattr("corpus_factory.adapters.youtube.adapter.resolve_js_runtime", lambda app_dir=None: None)
    args_no_rt = adapter.build_ytdlp_base_args()
    assert "--no-js-runtimes" in args_no_rt
    assert "--js-runtimes" not in args_no_rt
    monkeypatch.undo()

    captured: dict[str, Any] = {}

    def _fake_run_observed(pm, cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(
            cmd,
            1,
            "",
            "INFO: line\nWARNING: Only images are available for download\nERROR: Requested format is not available\n",
        )

    monkeypatch.setattr("corpus_factory.media.ffmpeg_tools.run_observed", _fake_run_observed)
    res = adapter.fetch_subtitles_via_ytdlp("https://www.youtube.com/watch?v=G0KyXGaFbXY", tmp_path / "sub_tmp")
    assert "--ignore-no-formats-error" in captured["cmd"]
    assert "--js-runtimes" in captured["cmd"]
    assert captured["env"] is not None
    assert str(fake_bin.resolve()) in captured["env"]["PATH"]
    assert res.status == "network_failed"
    assert res.error_code == "YT_FORMAT_UNAVAILABLE"
    assert "Requested format is not available" in res.raw_excerpt
    assert "Only images are available" in res.raw_excerpt

    assert "JS 挑战" in format_ytdlp_error(1, "", "n challenge solving failed")
    assert "不会中断同批次后续任务" in format_ytdlp_error(1, "", "Requested format is not available")


def test_v113_codex_scrubbing_and_formatter_safety(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # P1-01: JSON keys, multi-cookie header, __Secure-1PSIDTS, socks4, HTTP CDP, username with spaces
    monkeypatch.setenv("USERNAME", "Jane Doe")
    raw = (
        '{"api_key": "MYJSONKEY999", "SID": "JSONSID888", "has_api_key": false}\n'
        "Cookie: a=1; b=2; SAPISID=MULTICOOKIE777; extra=SECONDFIELD666\n"
        "__Secure-1PSIDTS=PSIDTS555\n"
        "proxy=socks4://alice:SOCKSPW444@127.0.0.1:1080\n"
        "cdp=http://127.0.0.1:9222/json/version\n"
        "path=/Users/Jane Doe/work/file.txt\n"
    )
    cleaned = scrub_sensitive_text(raw)
    for leaked in ("MYJSONKEY999", "JSONSID888", "SECONDFIELD666", "PSIDTS555", "SOCKSPW444", "9222", "Jane Doe"):
        assert leaked not in cleaned, f"Leaked {leaked!r} in {cleaned!r}"
    assert '"has_api_key": false' in cleaned

    # P2-01: export_diagnostics_zip_bytes preserves bool/JSON/YAML validity
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    long_log = ("SECRET_LINE_HEAD_12345\n" + ("x" * 200) + "\n") * 20
    (logs_dir / "app_runtime.log").write_text(long_log, encoding="utf-8")
    data = export_diagnostics_zip_bytes(
        redacted_config={"llm": {"has_api_key": False, "api_key": "sk-abcd****1234"}},
        env_summary={"ok": True},
        db_summary={"total_works": 0},
        logs_dir=logs_dir,
        failed_summary={"failed_items": [{"error_message": 'quote "test" and api_key=RAW_KEY_VAL'}]},
        max_log_bytes=512,
    )
    import io
    with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
        cfg_parsed = yaml.safe_load(zf.read("config_redacted.yaml").decode("utf-8"))
        assert cfg_parsed["llm"]["has_api_key"] is False
        fail_parsed = json.loads(zf.read("recent_failures.json").decode("utf-8"))
        assert "RAW_KEY_VAL" not in fail_parsed["failed_items"][0]["error_message"]
        rt_log = zf.read("app_runtime.log").decode("utf-8")
        # Truncation drops first partial line cleanly
        assert not rt_log.startswith("ECRET")

    # P2-02: Logging api_key=%s must NEVER raise TypeError or mutate LogRecord
    fmt = ScrubbingFormatter()
    rec = logging.LogRecord(
        name="t",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="api_key=%s token=%s",
        args=("PLAINSECRET111", "PLAINTOK222"),
        exc_info=None,
    )
    out_line = fmt.format(rec)
    assert "PLAINSECRET111" not in out_line
    assert "PLAINTOK222" not in out_line
    assert rec.msg == "api_key=%s token=%s"


def test_v113_error_classifier_and_batch_resilience(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # P1-03: Systemic missing runtime -> SYSTEM_FATAL; single video n-challenge warning -> ITEM_RETRYABLE
    e_sys = classify_error("JS Challenge Providers: bun (unavailable), deno (unavailable), node (unavailable)", "youtube")
    assert e_sys.error_class == ErrorClass.SYSTEM_FATAL
    assert e_sys.error_code == "YT_JS_CHALLENGE_FAILED"

    e_single_jsc = classify_error("WARNING: [youtube] x: n challenge solving failed\nERROR: Requested format is not available", "youtube")
    assert e_single_jsc.error_class == ErrorClass.ITEM_RETRYABLE

    e_fmt = classify_error("WARNING: Only images are available for download\nERROR: Requested format is not available", "youtube")
    assert e_fmt.error_class == ErrorClass.ITEM_RETRYABLE
    assert e_fmt.error_code == "YT_FORMAT_UNAVAILABLE"

    e_bot = classify_error(
        "ERROR: Sign in to confirm you're not a bot\nERROR: Requested format is not available",
        "youtube",
    )
    assert e_bot.error_class == ErrorClass.AUTH_OR_VERIFICATION_REQUIRED
    assert e_bot.error_code == "YT_BOT_OR_LOGIN"

    e_mix_deno = classify_error(
        "[debug] JS Challenge Providers: bun (unavailable), deno, node (unavailable)\nERROR: Sign in to confirm you're not a bot",
        "youtube",
    )
    assert e_mix_deno.error_class == ErrorClass.AUTH_OR_VERIFICATION_REQUIRED
    assert e_mix_deno.error_code == "YT_BOT_OR_LOGIN"

    e_cuda = classify_error("RuntimeError: Library cublas64_12.dll is not found or cannot be loaded", "youtube")
    assert e_cuda.error_class == ErrorClass.SYSTEM_FATAL
    assert e_cuda.error_code == "CUDA_RUNTIME_MISSING"

    # P1-02: Real YouTubeAdapter.download_media preserves ITEM_RETRYABLE even with cookies warning & >450-char prefix
    fake_pm = SimpleNamespace(
        run_managed=lambda cmd, timeout=180.0, **kw: subprocess.CompletedProcess(
            cmd,
            1,
            "",
            ("WARNING: " + "verbose preamble " * 35 + "\nWARNING: cookies warning note\nERROR: Requested format is not available\n"),
        )
    )
    monkeypatch.setattr("corpus_factory.adapters.youtube.adapter.resolve_binary", lambda *_a, **_kw: tmp_path / "yt-dlp.exe")
    real_yt = YouTubeAdapter(proc_manager=fake_pm)
    with pytest.raises(RuntimeError) as exc_info:
        real_yt.download_media("https://www.youtube.com/watch?v=abcdefghijk", tmp_path / "dl", item_id="abcdefghijk")
    re_cls = classify_error(exc_info.value, "youtube")
    assert re_cls.error_class == ErrorClass.ITEM_RETRYABLE
    assert re_cls.error_code == "YT_FORMAT_UNAVAILABLE"

    # Batch queue with real max_consecutive_failures=1 (P3-01) & P2-05 streak reset check
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud_batch")
    paths.ensure_dirs()
    (paths.default_corpus_library_dir / "general").mkdir(parents=True, exist_ok=True)
    log_path = configure_runtime_file_logging(paths, extra_secrets_provider=lambda: ["SUPER_SECRET_KEY_XYZ"])
    try:
        db = StateDB(paths.state_db_path)

        class _StubAdapter:
            platform_name = "youtube"
            implemented = True

            def parse_target(self, url):
                from corpus_factory.adapters.youtube.parser import parse_youtube_target
                return parse_youtube_target(url)

            def fetch_subtitles_via_ytdlp(self, canonical_url, tmp_dir, *, cancel_event=None):
                if "bad_" in canonical_url:
                    return SubtitleFetchResult(
                        "network_failed",
                        [],
                        "YT_FORMAT_UNAVAILABLE",
                        "ERROR: Requested format is not available cookie=SAPISID=LEAK_SID_12345 api_key=SUPER_SECRET_KEY_XYZ",
                    )
                if "net_" in canonical_url:
                    return SubtitleFetchResult("network_failed", [], "NET_TIMEOUT", "ERROR: connection timed out")
                return SubtitleFetchResult("no_tracks")

            def download_media(self, canonical_url, dest_dir, *, item_id, cancel_event=None):
                p = dest_dir / f"{item_id}.mp4"
                p.write_bytes(b"fake_video")
                return p

        def _fake_media(work, **kwargs):
            cb = kwargs.get("progress_cb")
            if callable(cb):
                cb("asr_transcribe", {"message": "asr"})
            return SimpleNamespace(
                content_type="speech_standard",
                subtitle_source="whisper",
                vad_speech_ratio=0.9,
                transcript_chars=10,
                ocr_chars=0,
                keyframes=[],
                media_archived_path=None,
                markdown_body="## Transcript\n\nhello\n",
                delivery_mode="whisper_text_only",
                ocr_status="not_needed",
                artifacts=[],
            )

        engine = CaptureJobEngine(
            db,
            paths,
            adapters={"youtube": _StubAdapter()},
            media_processor=_fake_media,
            backoff=(0.0, 0.0, 0.0),
        )
        # P2-05: NET_TIMEOUT -> YT_FORMAT_UNAVAILABLE -> NET_TIMEOUT with max_consecutive_failures=2 must NOT trip breaker!
        items = [
            WorkMetadata(
                platform="youtube",
                item_id=iid,
                domain="general",
                creator_slug="demo_ch",
                work_type="video",
                canonical_url=f"https://www.youtube.com/watch?v={iid}",
                title=f"Title {iid}",
                publish_date="20270101",
            )
            for iid in ("net_0000001", "bad_0000002", "net_0000003", "ok_00000004")
        ]
        job = engine.create_job(
            platform="youtube",
            domain="general",
            target_kind="creator",
            target_url="https://www.youtube.com/@demo_ch",
            creator_slug="demo_ch",
            max_consecutive_failures=2,
            items=items,
            discovery_complete=True,
        )
        final = engine.run_job(job["job_id"])
        assert final["status"] == "completed_with_issues"
        assert final["failed_retryable_count"] == 3
        assert final["succeeded_count"] == 1
        assert final["pending_count"] == 0
        assert final["failed_fatal_count"] == 0

        item_rows = {r["item_id"]: r for r in db.list_items(job["job_id"])}
        assert item_rows["bad_0000002"]["last_stage"] == "subtitle_fetch"
        assert item_rows["bad_0000002"]["error_code"] == "YT_FORMAT_UNAVAILABLE"
        assert "Requested format is not available" in item_rows["bad_0000002"]["error_message"]
        assert "LEAK_SID_12345" not in item_rows["bad_0000002"]["error_message"]
        assert "SUPER_SECRET_KEY_XYZ" not in item_rows["bad_0000002"]["error_message"]
        assert item_rows["ok_00000004"]["last_stage"] == "asr_transcribe"

        # P2-06: Single-video discovery ITEM_RETRYABLE produces completed_with_issues + failed_retryable item
        class _DiscFailAdapter(_StubAdapter):
            def resolve_single(self, canonical_url, *, domain="", creator_slug="_singles", cancel_event=None):
                from corpus_factory.adapters.base import StructuredPlatformError
                raise StructuredPlatformError(
                    "format unavailable",
                    error_code="YT_FORMAT_UNAVAILABLE",
                    error_class="ITEM_RETRYABLE",
                )

        eng_single = CaptureJobEngine(db, paths, adapters={"youtube": _DiscFailAdapter()}, backoff=(0.0, 0.0, 0.0))
        s_job = eng_single.create_job(
            job_kind="single_capture",
            platform="youtube",
            domain="general",
            target_kind="single",
            target_url="https://www.youtube.com/watch?v=G0KyXGaFbXY",
            discovery_complete=False,
        )
        s_final = eng_single.run_job(s_job["job_id"])
        assert s_final["status"] == "completed_with_issues"
        assert s_final["error_class"] == "ITEM_RETRYABLE"
        s_items = db.list_items(s_job["job_id"])
        assert len(s_items) == 1 and s_items[0]["status"] == "failed_retryable"

        for h in logging.getLogger().handlers:
            h.flush()
        log_text = log_path.read_text(encoding="utf-8")
        assert "YT_FORMAT_UNAVAILABLE" in log_text
        assert "stage=subtitle_fetch" in log_text
        assert "LEAK_SID_12345" not in log_text
        assert "SUPER_SECRET_KEY_XYZ" not in log_text
    finally:
        close_runtime_file_logging()


def test_v113_diagnostics_desktop_save_cancel_cleanup_and_contents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud_diag")
    paths.ensure_dirs()
    try:
        app = create_app(runtime_paths=paths)
        stale_zip = paths.tmp_dir / "diagnostics_redacted_20260101_000000_deadbeef.zip"
        stale_zip.write_bytes(b"stale")
        run_startup_recovery(app.state.db, paths, corpus_library_dir=app.state.config_store.get_corpus_library_dir())
        assert not stale_zip.exists()

        db = app.state.db
        fake_diag_tok = "sk-" + "DIAGSECRET" + "TOKEN123456"
        job = db.create_job(
            job_kind="single_capture",
            platform="youtube",
            domain="general",
            target_kind="single",
            target_url="https://www.youtube.com/watch?v=G0KyXGaFbXY",
            status="failed_fatal",
            error_class="SYSTEM_FATAL",
            error_code="YT_JS_CHALLENGE_FAILED",
            error_summary=f"challenge failed Bearer {fake_diag_tok}",
        )
        with db.transaction() as con:
            db.create_item_in_tx(
                con,
                job["job_id"],
                job["execution_gen"],
                seq_index=1,
                work_uid="youtube:general:single:_singles:G0KyXGaFbXY",
                platform="youtube",
                domain="general",
                creator_slug="_singles",
                harvest_scope="single",
                item_id="G0KyXGaFbXY",
                canonical_url="https://www.youtube.com/watch?v=G0KyXGaFbXY",
                title="Probe Video",
                status="failed_fatal",
                last_stage="subtitle_fetch",
                error_class="SYSTEM_FATAL",
                error_code="YT_JS_CHALLENGE_FAILED",
                error_message="n challenge solving failed SAPISID=COOKIEVAL99999",
            )

        logging.getLogger("corpus_factory.test").warning("runtime probe %s", fake_diag_tok)
        for h in logging.getLogger().handlers:
            h.flush()

        # P2-04: Desktop diagnostics save dialog works even when corpus library directory is unavailable!
        def _boom_lib_dir():
            raise OSError("corpus drive offline")

        monkeypatch.setattr(app.state.config_store, "get_corpus_library_dir", _boom_lib_dir)

        bridge_cancel = DesktopBridge(
            app=app,
            bound_port=18765,
            dialog_handlers={"save_file": lambda kind, dname, flt: ""},
        )
        res_cancel = bridge_cancel.save_export_file("diagnostics", {})
        assert res_cancel["ok"] is True and res_cancel["saved"] is False and res_cancel["cancelled"] is True

        out_zip = tmp_path / "exported_diag.zip"
        captured_meta: dict[str, str] = {}

        def _pick_save(kind: str, dname: str, flt: str) -> str:
            captured_meta["kind"] = kind
            captured_meta["dname"] = dname
            captured_meta["flt"] = flt
            return str(out_zip)

        bridge_ok = DesktopBridge(app=app, bound_port=18765, dialog_handlers={"save_file": _pick_save})
        res_ok = bridge_ok.save_export_file("diagnostics", {})
        assert captured_meta["kind"] == "diagnostics"
        assert captured_meta["dname"].startswith("yb_distill_diagnostics_") and captured_meta["dname"].endswith(".zip")
        assert "ZIP" in captured_meta["flt"]
        assert res_ok["ok"] is True and res_ok["saved"] is True and res_ok["cancelled"] is False
        assert res_ok["allowlist_id"]
        assert out_zip.is_file()

        with zipfile.ZipFile(out_zip, "r") as zf:
            names = set(zf.namelist())
            assert "app_runtime.log" in names
            assert "recent_failures.json" in names
            yaml.safe_load(zf.read("config_redacted.yaml").decode("utf-8"))
            failures = json.loads(zf.read("recent_failures.json").decode("utf-8"))
            assert failures["failed_items"][0]["last_stage"] == "subtitle_fetch"
            assert failures["failed_items"][0]["error_code"] == "YT_JS_CHALLENGE_FAILED"
            combined = "\n".join(zf.read(n).decode("utf-8", errors="replace") for n in names)
            assert "DIAGSECRET" + "TOKEN123456" not in combined
            assert "COOKIEVAL99999" not in combined

        # P2-03: Headless /api/diagnostics/export returns ZIP from memory (zero tmp files) even under DB recovery mode
        paths.recovery_pending_path.write_text("{}", encoding="utf-8")
        client = TestClient(app)
        resp = client.post("/api/diagnostics/export", headers={"Host": "127.0.0.1:18765"})
        assert resp.status_code == 200
        assert "attachment;" in (resp.headers.get("content-disposition") or "")
        assert list(paths.tmp_dir.glob("diagnostics_redacted_*.zip")) == []
        paths.recovery_pending_path.unlink(missing_ok=True)
    finally:
        close_runtime_file_logging()


@pytest.mark.parametrize(
    "dll_err",
    [
        "Library cublas64_12.dll is not found or cannot be loaded",
        "Could not load cudnn_ops64_9.dll",
        "Could not load cudnn_graph64_9.dll",
        "Could not load cudnn_adv64_9.dll",
    ],
)
def test_v113_gpu_short_name_and_cuda_dll_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dll_err: str
) -> None:
    assert format_gpu_short_name("NVIDIA GeForce RTX 4060 Ti") == "RTX 4060 Ti"
    assert format_gpu_short_name("NVIDIA Corporation A100-SXM4-80GB") == "A100-SXM4-80GB"
    assert len(format_gpu_short_name("NVIDIA GeForce RTX 5090 Laptop Super Ultra Edition")) <= 18

    invalidate_hardware_cache()
    fake_ct2 = SimpleNamespace(
        get_cuda_device_count=lambda: 1,
        get_supported_compute_types=lambda dev: {"float16", "int8_float16", "float32"},
    )
    monkeypatch.setitem(sys.modules, "ctranslate2", fake_ct2)
    monkeypatch.setattr(
        "corpus_factory.hardware._probe_nvidia_smi",
        lambda: {"present": True, "name": "NVIDIA GeForce RTX 4060 Ti", "total_mb": 16380, "free_mb": 15000},
    )
    monkeypatch.setattr(
        "corpus_factory.hardware._probe_cuda_runtime_dlls",
        lambda: (False, "未检出系统 CUDA 12 运行库（缺少 cublas64_12.dll）"),
    )
    hw_auto = probe_compute_environment("auto", use_cache=False)
    assert hw_auto["gpu_present"] is True
    assert hw_auto["gpu_short_name"] == "RTX 4060 Ti"
    assert hw_auto["cuda_ready"] is False
    assert hw_auto["cuda_runtime_missing"] is True
    assert hw_auto["effective_device"] == "cpu"

    hw_cuda = probe_compute_environment("cuda", use_cache=False)
    assert hw_cuda["cuda_ready"] is False
    assert "CUDA_RUNTIME_MISSING" in hw_cuda["warning"]

    # P1-04: Verify all cuBLAS/cuDNN split-DLL errors trigger auto fallback during iteration
    import wave

    import numpy as np

    wav = tmp_path / "speech.wav"
    samples = (np.sin(np.linspace(0, 200, 16000)) * 0.4 * 32767).astype(np.int16)
    with wave.open(str(wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(samples.tobytes())

    calls: list[tuple[str, str]] = []

    class _FakeSeg:
        start = 0.0
        end = 1.0
        text = "这是一段用于测试自动回退的清晰口播内容。"

    class _FakeModel:
        def __init__(self, model_id, device, compute_type, download_root=None):
            calls.append((device, compute_type))
            self._device = device

        def transcribe(self, audio, **params):
            def _gen():
                if self._device == "cuda":
                    raise RuntimeError(dll_err)
                yield _FakeSeg()

            return _gen(), SimpleNamespace(language="zh")

    fake_fw = SimpleNamespace(WhisperModel=_FakeModel)
    monkeypatch.setitem(sys.modules, "faster_whisper", fake_fw)
    monkeypatch.setattr(
        whisper_engine,
        "probe_compute_environment",
        lambda mode, **kw: {
            "effective_device": "cuda",
            "cuda_ready": True,
            "cuda_runtime_missing": False,
            "cuda_compute_type": "float16",
            "warning": "",
        },
    )
    res = whisper_engine.transcribe_wav_with_vad(wav, device_mode="auto", model_id="tiny", model_cache_dir=tmp_path)
    assert calls == [("cuda", "float16"), ("cpu", "int8")]
    assert res.device_used == "cpu"
    assert "自动回退" in res.text

    with pytest.raises(RuntimeError, match="CUDA_RUNTIME_MISSING"):
        whisper_engine.transcribe_wav_with_vad(wav, device_mode="cuda", model_id="tiny", model_cache_dir=tmp_path)


def test_v113_playwright_desktop_diag_bridge_cancel_and_confirm(tmp_path: Path) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud_pw_diag")
    paths.ensure_dirs()
    try:
        app = create_app(runtime_paths=paths)
        cfg = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
        server = uvicorn.Server(cfg)
        t = threading.Thread(target=server.run, daemon=True)
        t.start()
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        port = server.servers[0].sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"
        page_errors: list[str] = []
        console_errors: list[str] = []

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True, chromium_sandbox=True)
            ctx = browser.new_context(viewport={"width": 1400, "height": 880}, locale="zh-CN")
            page = ctx.new_page()
            page.on("pageerror", lambda e: page_errors.append(str(e)))
            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)

            page.add_init_script(
                """
                window.__diagCalls = [];
                window.__diagMode = 'cancel';
                window.pywebview = {
                    api: {
                        get_capabilities: async () => ({ ok: true, desktop: true, tray: true, native_dialogs: true, fts5_enabled: true }),
                        get_session_token: async () => 'mock_session_tok_v113',
                        notify_ui_ready: async () => ({ ok: true }),
                        reveal_in_explorer: async () => ({ ok: true }),
                        save_export_file: async (kind, params) => {
                            window.__diagCalls.push({ kind, params });
                            if (window.__diagMode === 'cancel') {
                                return { ok: true, saved: false, cancelled: true, path: '' };
                            }
                            return {
                                ok: true,
                                saved: true,
                                cancelled: false,
                                filename: 'yb_distill_diagnostics_20270101_000000.zip',
                                allowlist_id: 'tok_diag_1',
                                bytes: 2048,
                            };
                        },
                    },
                };
                """
            )
            page.goto(base_url, wait_until="networkidle")
            if page.locator("#btnOnboardSkip").is_visible():
                page.click("#btnOnboardSkip")
                page.wait_for_selector("#onboardingModal", state="hidden")
            page.click("#btnOpenSettings")
            page.wait_for_selector("#btnExportDiag")

            page.evaluate("() => { window.__diagMode = 'cancel'; document.getElementById('toast').classList.add('hidden'); }")
            page.click("#btnExportDiag")
            page.wait_for_timeout(200)
            calls = page.evaluate("() => window.__diagCalls")
            assert len(calls) == 1 and calls[0]["kind"] == "diagnostics"
            assert page.locator("#toast").evaluate("el => el.classList.contains('hidden')") is True

            page.evaluate("() => { window.__diagMode = 'confirm'; }")
            page.click("#btnExportDiag")
            page.wait_for_timeout(200)
            toast_txt = page.locator("#toast").inner_text()
            assert "yb_distill_diagnostics_20270101_000000.zip" in toast_txt
            assert page.locator("#toast .toast-action-btn").is_visible()
            browser.close()
        server.should_exit = True
        t.join(timeout=5)
        assert page_errors == [] and console_errors == []
    finally:
        close_runtime_file_logging()
