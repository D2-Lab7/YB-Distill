"""v1.1.5 regression tests: native auto-captions, CJK spacing, yt-dlp progress, CUDA 12 slot/installer, and smooth UI progress."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from corpus_factory import __version__
from corpus_factory.adapters.youtube.adapter import (
    YouTubeAdapter,
    _select_single_auto_sub_lang,
    parse_ytdlp_progress_line,
)
from corpus_factory.adapters.youtube.parser import (
    clean_overlapping_subtitles,
    normalize_cjk_caption_spacing,
)
from corpus_factory.cuda_runtime import (
    CudaRuntimeInstaller,
    WheelMeta,
    _extract_dlls_and_licenses_from_wheel,
    _select_best_aliyun_html,
    _select_best_pypi_json,
    _select_best_simple_file,
    resolve_cuda_wheel_metadata,
)
from corpus_factory.db import StateDB
from corpus_factory.engine.job_engine import ActiveWorkRegistry, CaptureJobEngine
from corpus_factory.hardware import (
    activate_cuda_runtime_path,
    ensure_cuda_runtime_loaded,
    invalidate_hardware_cache,
)
from corpus_factory.media import whisper_engine
from corpus_factory.models import SubtitleSegment, WorkMetadata
from corpus_factory.paths import build_runtime_paths
from corpus_factory.security import PathTraversalError
from corpus_factory.web import create_app


def test_v115_version_sync_lockfile_and_tokens_intact() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    assert __version__ == "1.1.5"
    assert 'version = "1.1.5"' in (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    index_html = (repo_root / "app" / "static" / "index.html").read_text(encoding="utf-8")
    assert index_html.count("?v=1.1.5") == 4
    assert "?v=1.1.4" not in index_html
    lock = json.loads((repo_root / "scripts" / "portable_build_lock.json").read_text(encoding="utf-8"))
    assert lock["app_version"] == "1.1.5"
    assert len(lock["packages"]) == 57
    iss = (repo_root / "scripts" / "installer.iss").read_text(encoding="utf-8")
    assert '#define MyAppVersion "1.1.5"' in iss
    notices = (repo_root / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert 'app_version: "1.1.5"' in notices


def test_v115_auto_sub_lang_matrix_and_fr_anti_mistranslation() -> None:
    # 1. Missing language & no *-orig -> pick zh-Hans without tlang=
    info_no_lang = {
        "language": None,
        "subtitles": {},
        "automatic_captions": {
            "en": [{"ext": "vtt", "url": "https://www.youtube.com/api/timedtext?v=x&lang=zh-Hans&tlang=en"}],
            "zh-Hans": [{"ext": "vtt", "url": "https://www.youtube.com/api/timedtext?v=x&lang=zh-Hans"}],
            "zh-Hans-fr": [{"ext": "vtt", "url": "https://www.youtube.com/api/timedtext?v=x&lang=zh-Hans&tlang=fr"}],
        },
    }
    assert _select_single_auto_sub_lang(info_no_lang) == ("zh-Hans", False)

    # 2. Sole non-translated regional tag (e.g. pt-BR / es-419) with language=None
    for reg_key in ("pt-BR", "es-419", "zh-TW", "en-GB", "it-IT-orig", "en-ZA-orig"):
        info_sole = {
            "language": "",
            "subtitles": {},
            "automatic_captions": {
                reg_key: [{"ext": "json3", "url": f"https://www.youtube.com/api/timedtext?v=x&lang={reg_key}"}],
                "en-pt": [{"ext": "vtt", "url": "https://www.youtube.com/api/timedtext?v=x&lang=pt&tlang=en"}],
            },
        }
        assert _select_single_auto_sub_lang(info_sole) == (reg_key, False)

    # 3. Ignore non-caption ext rows when checking tlang= (only vtt/srv3/ttml/json3 count)
    info_ext_filter = {
        "language": "zh",
        "subtitles": {},
        "automatic_captions": {
            "zh-Hant": [
                {"ext": "vtt", "url": "https://www.youtube.com/api/timedtext?v=x&lang=zh-Hant"},
                {"ext": "m3u8", "url": "https://www.youtube.com/api/timedtext?v=x&lang=zh-Hant&tlang=fr"},
            ]
        },
    }
    assert _select_single_auto_sub_lang(info_ext_filter) == ("zh-Hant", False)

    # 4. French anti-mistranslation & strict BCP-47/tlang regressions (v1.1.4 P1-01 + v1.1.5 Codex P2-04)
    assert _select_single_auto_sub_lang({
        "language": None,
        "subtitles": {},
        "automatic_captions": {
            "en-fr-de-orig": [{"ext": "vtt", "url": "https://www.youtube.com/api/timedtext?v=x&lang=en"}],
            "en-orig-orig": [{"ext": "vtt", "url": "https://www.youtube.com/api/timedtext?v=x&lang=en"}],
        },
    }) == ("", False)
    assert _select_single_auto_sub_lang({
        "language": None,
        "subtitles": {},
        "automatic_captions": {
            "en": [{"ext": "vtt", "url": "https://www.youtube.com/api/timedtext?v=x&lang=fr&tlang="}],
            "fr": [{"ext": "vtt", "url": "https://www.youtube.com/api/timedtext?v=x&lang=fr&tlang=%20"}],
        },
    }) == ("", False)
    # Video language set to ja -> do NOT fall back to unrelated sole pt-BR track
    assert _select_single_auto_sub_lang({
        "language": "ja",
        "subtitles": {},
        "automatic_captions": {
            "pt-BR": [{"ext": "vtt", "url": "https://www.youtube.com/api/timedtext?v=x&lang=pt-BR"}],
        },
    }) == ("", False)
    assert _select_single_auto_sub_lang({
        "language": "fr",
        "subtitles": {},
        "automatic_captions": {
            "en": [{"url": "https://www.youtube.com/api/timedtext?v=x&lang=fr&tlang=en"}],
            "zh-Hans": [{"url": "https://www.youtube.com/api/timedtext?v=x&lang=fr&tlang=zh-Hans"}],
        },
    }) == ("", False)
    assert _select_single_auto_sub_lang({
        "language": "en",
        "subtitles": {},
        "automatic_captions": {
            "fr-orig": [{"url": "https://www.youtube.com/api/timedtext?v=x&lang=fr"}],
            "en": [{"url": "https://www.youtube.com/api/timedtext?v=x&lang=fr&tlang=en"}],
        },
    }) == ("fr-orig", False)
    assert _select_single_auto_sub_lang({
        "language": "fr",
        "subtitles": {},
        "automatic_captions": {
            "zh-Hans-fr": [{"url": "https://example.com/a"}],
            "en-fr": [{"url": "https://example.com/b"}],
        },
    }) == ("", False)


def test_v115_cjk_caption_spacing_cleaner() -> None:
    assert normalize_cjk_caption_spacing("這 張 圖 在 最 近 一 年") == "這張圖在最近一年"
    assert normalize_cjk_caption_spacing("這 張 圖 在 2027 年 講 AI Agent 很 重 要") == "這張圖在 2027 年講 AI Agent 很重要"
    assert normalize_cjk_caption_spacing("ＡＩ Ａｇｅｎｔ 第 ２ 章") == "ＡＩ Ａｇｅｎｔ 第 ２ 章"
    assert normalize_cjk_caption_spacing("Hello world from YouTube") == "Hello world from YouTube"
    vtt = """WEBVTT

00:00:00.000 --> 00:00:02.000
這 張 圖 在 最 近 一 年

00:00:02.000 --> 00:00:04.000
這 張 圖 在 最 近 一 年 講 AI Agent 很 重 要
"""
    segs = clean_overlapping_subtitles(vtt)
    assert len(segs) == 1
    assert segs[0].text == "這張圖在最近一年講 AI Agent 很重要"
    assert segs[0].start_sec == 0.0 and segs[0].end_sec == 4.0


def test_v115_ytdlp_speed_flags_and_progress_parser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed = parse_ytdlp_progress_line(
        "[download]  48.2% of ~  19.57MiB at    2.30MiB/s ETA 00:04 (frag 12/25)",
        audio_only=True,
    )
    assert parsed is not None
    assert parsed["progress_pct"] == 48
    assert "正在下载音频流 48%" in parsed["detail"]
    assert "2.30MB/s" in parsed["detail"]

    parsed_vid = parse_ytdlp_progress_line("[download] 75.0% of 40.00MiB at 5.00MiB/s ETA 00:02", audio_only=False)
    assert parsed_vid is not None and "正在下载视频流 75%" in parsed_vid["detail"]
    assert parse_ytdlp_progress_line("[download] 100.0% of 1.00KiB at 231.33B/s ETA 00:00") is None
    assert parse_ytdlp_progress_line("[youtube] Extracting URL: https://example.com") is None

    monkeypatch.setattr("corpus_factory.adapters.youtube.adapter.resolve_binary", lambda *_a, **_kw: tmp_path / "yt-dlp.exe")
    seen_cmd: list[str] = []
    progress_events: list[tuple[str, dict[str, Any]]] = []

    def _fake_run_observed(pm, cmd, **kwargs):
        seen_cmd[:] = list(cmd)
        cb = kwargs.get("on_output_line")
        assert cb is not None
        cb("stdout", "[download]  25.0% of ~  20.00MiB at 2.00MiB/s ETA 00:08")
        cb("stdout", "[download] 100.0% of ~  20.00MiB at 4.00MiB/s ETA 00:00")
        out_dir = kwargs["output_path"]
        (out_dir / "vid12345678.mp4").write_bytes(b"MUXED_SMALL")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("corpus_factory.media.ffmpeg_tools.run_observed", _fake_run_observed)
    yt = YouTubeAdapter(proc_manager=SimpleNamespace())
    out = yt.download_media(
        "https://www.youtube.com/watch?v=vid12345678",
        tmp_path / "dl",
        item_id="vid12345678",
        audio_only=True,
        progress_cb=lambda st, payload: progress_events.append((st, payload)),
    )
    assert out.name == "vid12345678.mp4"
    for flag in ("--newline", "--concurrent-fragments", "8", "--socket-timeout", "15", "--retries", "3", "--fragment-retries", "3"):
        assert flag in seen_cmd
    assert "ba[ext=m4a]/ba[ext=webm]/ba/w[acodec!=none]/b" in seen_cmd
    assert [e[1]["progress_pct"] for e in progress_events] == [25, 100]

    # When fallback client TTL is warm, prefer fast single web_embedded first, then fall back once to full list.
    fb_cmds: list[list[str]] = []

    def _fake_warm_fb(pm, cmd, **kwargs):
        fb_cmds.append(list(cmd))
        if len(fb_cmds) == 1:
            return subprocess.CompletedProcess(cmd, 1, "", "ERROR: [youtube] Requested format is not available")
        out_dir = kwargs["output_path"]
        (out_dir / "vid87654321.mp4").write_bytes(b"OK_FALLBACK")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("corpus_factory.media.ffmpeg_tools.run_observed", _fake_warm_fb)
    yt._prefer_fallback_clients_until = time.monotonic() + 120.0
    out2 = yt.download_media(
        "https://www.youtube.com/watch?v=vid87654321",
        tmp_path / "dl2",
        item_id="vid87654321",
        audio_only=True,
    )
    assert out2.name == "vid87654321.mp4"
    assert len(fb_cmds) == 2
    assert "youtube:player_client=web_embedded" in fb_cmds[0]
    assert "youtube:player_client=web_embedded,android_vr,ios,mweb,tv" in fb_cmds[1]


def test_v115_cuda_wheel_metadata_and_installer_security(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sha_ok = "a" * 64
    meta_s = _select_best_simple_file(
        "nvidia-cudnn-cu12",
        [
            {"filename": "nvidia_cudnn_cu12-9.3.0.75-py3-none-win_amd64.whl", "url": "https://m/old/nvidia_cudnn_cu12-9.3.0.75-py3-none-win_amd64.whl", "hashes": {"sha256": "b" * 64}, "size": 10},
            {"filename": "nvidia_cudnn_cu12-9.29.0.40-py3-none-win_amd64.whl", "url": "../../packages/nvidia_cudnn_cu12-9.29.0.40-py3-none-win_amd64.whl", "hashes": {"sha256": sha_ok}, "size": 20},
            {"filename": "nvidia_cudnn_cu12-9.30.0.1-py3-none-win_amd64.whl", "url": "https://m/nosha/nvidia_cudnn_cu12-9.30.0.1-py3-none-win_amd64.whl", "hashes": {}, "size": 30},
            {"filename": "nvidia_cudnn_cu12-9.31.0.1-py3-none-win_amd64.whl", "url": "https://m/yanked/nvidia_cudnn_cu12-9.31.0.1-py3-none-win_amd64.whl", "hashes": {"sha256": "c" * 64}, "yanked": True},
        ],
        base_url="https://pypi.tuna.tsinghua.edu.cn/simple/nvidia-cudnn-cu12/",
        min_version="9.10.0",
        source="tuna-simple",
    )
    assert meta_s is not None and meta_s.version == "9.29.0.40" and meta_s.url == "https://pypi.tuna.tsinghua.edu.cn/packages/nvidia_cudnn_cu12-9.29.0.40-py3-none-win_amd64.whl"

    html_meta = _select_best_aliyun_html(
        "nvidia-cublas-cu12",
        f'<a href="../../packages/nvidia_cublas_cu12-12.9.2.10-py3-none-win_amd64.whl#sha256={sha_ok}">ok</a>'
        f'<a data-yanked="broken" href="../../packages/nvidia_cublas_cu12-12.9.9.9-py3-none-win_amd64.whl#sha256={sha_ok}">yanked</a>',
        base_url="https://mirrors.aliyun.com/pypi/simple/nvidia-cublas-cu12/",
        min_version="12.0.0",
    )
    assert html_meta is not None and html_meta.version == "12.9.2.10"

    json_meta = _select_best_pypi_json(
        "nvidia-cublas-cu12",
        {
            "info": {"version": "12.9.3.13"},
            "urls": [],
            "releases": {
                "12.9.2.10": [
                    {
                        "packagetype": "bdist_wheel",
                        "filename": "nvidia_cublas_cu12-12.9.2.10-py3-none-win_amd64.whl",
                        "url": "https://files.pythonhosted.org/packages/x/y/nvidia_cublas_cu12-12.9.2.10-py3-none-win_amd64.whl",
                        "digests": {"sha256": sha_ok},
                        "size": 123,
                    }
                ]
            },
        },
        min_version="12.0.0",
        source="tuna-json",
        rewrite_mirror_prefix="https://pypi.tuna.tsinghua.edu.cn",
    )
    assert json_meta is not None and json_meta.url.startswith("https://pypi.tuna.tsinghua.edu.cn/packages/")

    # Build a synthetic valid wheel archive for extraction + ZipSlip rejection
    bad_whl = tmp_path / "bad.whl"
    with zipfile.ZipFile(bad_whl, "w") as zf:
        zf.writestr("../evil.dll", b"NO")
    with pytest.raises(RuntimeError, match="CUDA_WHEEL_UNSAFE_PATH"):
        _extract_dlls_and_licenses_from_wheel(bad_whl, tmp_path / "b1", tmp_path / "l1", "nvidia-cublas-cu12")

    def _make_fake_whl(path: Path, dlls: list[str], lic_text: bytes) -> str:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for d in dlls:
                zf.writestr(f"nvidia/cublas/bin/{d}", f"DLL:{d}".encode("utf-8"))
            zf.writestr("nvidia_pkg-1.0.dist-info/LICENSE.txt", lic_text)
        raw = buf.getvalue()
        path.write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()

    whl1 = tmp_path / "src_cublas.whl"
    whl2 = tmp_path / "src_cudnn.whl"
    sha1 = _make_fake_whl(whl1, ["cublas64_12.dll", "cublasLt64_12.dll"], b"NVIDIA EULA 1")
    sha2 = _make_fake_whl(whl2, ["cudnn_ops64_9.dll"], b"NVIDIA EULA 2")

    paths = build_runtime_paths(user_data_dir=tmp_path / "ud_cuda")
    paths.ensure_dirs()

    def _build_client(blobs: dict[str, bytes]):
        def _handler(req: httpx.Request) -> httpx.Response:
            body = blobs.get(str(req.url))
            if body is None:
                return httpx.Response(404)
            return httpx.Response(200, content=body, headers={"content-length": str(len(body))})

        transport = httpx.MockTransport(_handler)
        return lambda **_kw: httpx.Client(transport=transport)

    # Tampered SHA-256 MUST fail loud and leave bin/ empty
    # Bad installer also uses safe HTTPS URLs matching filename so SHA-256 mismatch is hit (not URL guard)
    url1_bad = "https://mock.local/packages/nvidia_cublas_cu12-12.9.2.10-py3-none-win_amd64.whl"
    url2_bad = "https://mock.local/packages/nvidia_cudnn_cu12-9.29.0.40-py3-none-win_amd64.whl"
    bad_installer = CudaRuntimeInstaller(
        paths=paths,
        client_factory=_build_client({url1_bad: whl1.read_bytes(), url2_bad: whl2.read_bytes()}),
        metadata_resolver=lambda pkg, **_kw: WheelMeta(
            package=pkg,
            version="12.9.2.10" if "cublas" in pkg else "9.29.0.40",
            filename="nvidia_cublas_cu12-12.9.2.10-py3-none-win_amd64.whl" if "cublas" in pkg else "nvidia_cudnn_cu12-9.29.0.40-py3-none-win_amd64.whl",
            url=url1_bad if "cublas" in pkg else url2_bad,
            sha256=("0" * 64) if "cublas" in pkg else sha2,
            size_bytes=100,
            source="mock",
        ),
    )
    st_bad = bad_installer.run_sync()
    assert st_bad["status"] == "error" and "CUDA_WHEEL_SHA256_MISMATCH" in st_bad["error"]
    assert not paths.cuda_runtime_bin_dir.exists()

    # Use valid HTTPS wheel URLs matching filename for real transactional install + rollback tests
    url1 = "https://mock.local/packages/nvidia_cublas_cu12-12.9.2.10-py3-none-win_amd64.whl"
    url2 = "https://mock.local/packages/nvidia_cudnn_cu12-9.29.0.40-py3-none-win_amd64.whl"
    fn1 = "nvidia_cublas_cu12-12.9.2.10-py3-none-win_amd64.whl"
    fn2 = "nvidia_cudnn_cu12-9.29.0.40-py3-none-win_amd64.whl"

    # Valid SHA-256 installs DLLs + licenses atomically and registers into ActiveWorkRegistry
    monkeypatch.setattr("corpus_factory.cuda_runtime.probe_compute_environment", lambda *_a, **_kw: {
        "effective_device": "cuda",
        "cuda_ready": True,
        "gpu_short_name": "RTX 4060 Ti",
        "cuda_detail": "ok",
    })
    monkeypatch.setitem(sys.modules, "ctranslate2", SimpleNamespace(get_cuda_device_count=lambda: 1))
    monkeypatch.setattr("corpus_factory.cuda_runtime.assert_no_reparse_point", lambda *_a, **_kw: None)
    monkeypatch.setattr("corpus_factory.cuda_runtime.activate_cuda_runtime_path", lambda *_a, **_kw: True)

    inst_reg = ActiveWorkRegistry()
    ok_installer = CudaRuntimeInstaller(
        paths=paths,
        registry=inst_reg,
        client_factory=_build_client({url1: whl1.read_bytes(), url2: whl2.read_bytes()}),
        metadata_resolver=lambda pkg, **_kw: WheelMeta(
            package=pkg,
            version="12.9.2.10" if "cublas" in pkg else "9.29.0.40",
            filename=fn1 if "cublas" in pkg else fn2,
            url=url1 if "cublas" in pkg else url2,
            sha256=sha1 if "cublas" in pkg else sha2,
            size_bytes=100,
            source="mock",
        ),
    )
    st_ok = ok_installer.run_sync()
    assert st_ok["status"] == "ready" and st_ok["progress_pct"] == 100
    assert not inst_reg.has_active_work()
    assert (paths.cuda_runtime_bin_dir / "cublas64_12.dll").is_file()
    assert (paths.cuda_runtime_bin_dir / "cublasLt64_12.dll").is_file()
    assert (paths.cuda_runtime_bin_dir / "cudnn_ops64_9.dll").is_file()
    assert (paths.cuda_runtime_dir / "licenses" / "nvidia-cublas-cu12_LICENSE.txt").is_file()
    assert (paths.cuda_runtime_dir / "manifest.json").is_file()
    old_manifest = (paths.cuda_runtime_dir / "manifest.json").read_text(encoding="utf-8")

    # P1-01: Upgrade self-check failure MUST roll back bin/, licenses/, and manifest.json cleanly
    (paths.cuda_runtime_bin_dir / "cublas64_12.dll").write_bytes(b"OLD_SENTINEL")
    monkeypatch.setattr("corpus_factory.cuda_runtime.probe_compute_environment", lambda *_a, **_kw: {
        "effective_device": "cpu",
        "cuda_ready": False,
        "cuda_detail": "mock self-check failure",
    })
    rb_installer = CudaRuntimeInstaller(
        paths=paths,
        registry=inst_reg,
        client_factory=_build_client({url1: whl1.read_bytes(), url2: whl2.read_bytes()}),
        metadata_resolver=lambda pkg, **_kw: WheelMeta(
            package=pkg,
            version="12.9.2.10" if "cublas" in pkg else "9.29.0.40",
            filename=fn1 if "cublas" in pkg else fn2,
            url=url1 if "cublas" in pkg else url2,
            sha256=sha1 if "cublas" in pkg else sha2,
            size_bytes=100,
            source="mock",
        ),
    )
    st_rb = rb_installer.run_sync()
    assert st_rb["status"] == "error"
    assert not inst_reg.has_active_work()
    assert (paths.cuda_runtime_bin_dir / "cublas64_12.dll").read_bytes() == b"OLD_SENTINEL"
    assert (paths.cuda_runtime_dir / "manifest.json").read_text(encoding="utf-8") == old_manifest

    # Path traversal rejected by activate_cuda_runtime_path
    with pytest.raises(PathTraversalError):
        activate_cuda_runtime_path(tmp_path / "outside", base_dir=paths.user_data_dir)


def test_v115_progress_monotonic_and_api_passthrough(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud_prog")
    paths.ensure_dirs()
    db = StateDB(paths.state_db_path)
    reg = ActiveWorkRegistry()
    eng = CaptureJobEngine(db, paths, registry=reg)
    job = eng.create_job(
        platform="youtube",
        domain="general_inbox",
        target_kind="creator",
        target_url="https://www.youtube.com/@demo",
        creator_slug="demo",
        items=[WorkMetadata(platform="youtube", item_id="prog0000001", domain="general_inbox", creator_slug="demo", work_type="video", canonical_url="https://www.youtube.com/watch?v=prog0000001", publish_date="20270101")],
        discovery_complete=True,
    )
    jid = job["job_id"]
    tok = SimpleNamespace(job_id=jid, execution_gen=job["execution_gen"])
    row = dict(db.list_items(jid)[0])
    assert reg.try_register(jid, "capture_job", "general_inbox", threading.Event())
    cb = eng._make_stage_progress_cb(tok, row)
    cb("media_download", {"progress_pct": 50, "detail": "正在下载音频流 50%"})
    snap1 = reg.snapshot()[0]
    assert snap1["progress_pct"] == 25 and "50%" in snap1["detail"]
    cb("whisper_segment", {"progress_pct": 60, "detail": "正在语音转写（CUDA · RTX 4060 Ti）：06:00 / 10:00 (60%)"})
    snap2 = reg.snapshot()[0]
    assert snap2["progress_pct"] == 75 and "RTX 4060 Ti" in snap2["detail"]
    # Lower/earlier stage events MUST never regress progress_pct, last_stage, OR detail (P2-03)
    cb("media_download", {"progress_pct": 10, "detail": "late"})
    snap3 = reg.snapshot()[0]
    assert snap3["progress_pct"] == 75
    assert snap3["last_stage"] == "asr_transcribe"
    assert "RTX 4060 Ti" in snap3["detail"]

    # Verify /api/jobs/{id} & /api/system/status expose active_item_progress_pct & active_item_detail
    app = create_app(runtime_paths=paths)
    app_reg = app.state.active_work_registry
    assert app_reg.try_register(jid, "capture_job", "general_inbox", threading.Event(), stage="asr_transcribe", progress_pct=68, detail="正在语音转写（CUDA · RTX 4060 Ti）：06:48 / 10:00 (68%)")
    cli = TestClient(app, base_url="http://127.0.0.1:18765")
    jd = cli.get(f"/api/jobs/{jid}").json()
    assert jd["job"]["active_item_progress_pct"] == 68
    assert "RTX 4060 Ti" in jd["job"]["active_item_detail"]
    sys_s = cli.get("/api/system/status").json()
    assert sys_s["task"]["active_item_progress_pct"] == 68
    assert "RTX 4060 Ti" in sys_s["task"]["active_item_detail"]

    # Pure CPU machine calling /api/system/cuda-runtime/install returns 400
    monkeypatch.setattr("corpus_factory.web.app.probe_compute_environment", lambda *_a, **_kw: {
        "gpu_present": False, "effective_device": "cpu", "cuda_ready": False, "cuda_runtime_missing": False, "gpu_name": "", "gpu_short_name": "", "cuda_detail": "CPU"
    })
    r_no_gpu = cli.post("/api/system/cuda-runtime/install", headers={"origin": "http://127.0.0.1:18765"})
    assert r_no_gpu.status_code == 400 and "NVIDIA" in r_no_gpu.json()["error"]


def test_v115_playwright_cuda_banner_smooth_progress_and_scan_clear(tmp_path: Path) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud_pw_v115")
    paths.ensure_dirs()
    app = create_app(runtime_paths=paths)
    cfg = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(cfg)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        port = server.servers[0].sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True, chromium_sandbox=True)
            page = browser.new_page(viewport={"width": 1400, "height": 880})
            page.route(
                "**/api/system/cuda-runtime/status",
                lambda rt: rt.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "ok": True,
                        "hardware": {
                            "gpu_present": True,
                            "effective_device": "cpu",
                            "gpu_name": "NVIDIA GeForce RTX 4060 Ti",
                            "gpu_short_name": "RTX 4060 Ti",
                            "vram_total_mb": 16380,
                            "vram_free_mb": 15200,
                            "cuda_ready": False,
                            "cuda_runtime_missing": True,
                            "cuda_detail": "missing cublas64_12.dll",
                        },
                        "state": {"status": "idle", "progress_pct": 0, "detail": ""},
                    }),
                ),
            )
            page.route(
                "**/api/system/status",
                lambda rt: rt.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "hardware": {
                            "gpu_present": True,
                            "effective_device": "cpu",
                            "gpu_name": "NVIDIA GeForce RTX 4060 Ti",
                            "gpu_short_name": "RTX 4060 Ti",
                            "vram_total_mb": 16380,
                            "vram_free_mb": 15200,
                            "cuda_ready": False,
                            "cuda_runtime_missing": True,
                            "cuda_detail": "missing cublas64_12.dll",
                        },
                        "disk": {"free_gb": 100.0, "total_gb": 500.0, "low": False},
                        "task": {"status": "idle", "message": "就绪"},
                        "active_pids": [],
                        "active_ops": [],
                        "db_summary": {},
                        "network_summary": {"douyin_direct_ipv4": True, "youtube_proxy_configured": False, "llm_proxy_configured": False, "model_mirror": "hf-mirror"},
                        "vlm_enabled": False,
                        "suspended_task": None,
                    }),
                ),
            )
            page.goto(base_url, wait_until="networkidle")
            if page.locator("#onboardingModal:not(.hidden)").count() > 0:
                page.click("#btnOnboardSkip")
            page.wait_for_function("() => document.getElementById('chipGpu').textContent.includes('可开启显卡加速')")
            assert "CPU 模式（可开启显卡加速）" in page.locator("#chipGpu").inner_text()
            # Click chip -> jump to Settings #settingsComputeCard
            page.click("#chipGpu")
            page.wait_for_selector("#tab-settings.active")
            page.wait_for_selector("#btnInstallCudaRuntime:not(.hidden)")

            # Simulate smooth install -> ready
            poll_seq = [0]

            def _install_route(rt):
                rt.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "ok": True,
                        "started": True,
                        "already_ready": False,
                        "state": {"status": "downloading", "progress_pct": 42, "detail": "正在下载 nvidia-cublas-cu12：42%"},
                    }),
                )

            def _status_route_seq(rt):
                poll_seq[0] += 1
                if poll_seq[0] == 1:
                    body = {
                        "ok": True,
                        "hardware": {"gpu_present": True, "effective_device": "cpu", "gpu_name": "NVIDIA GeForce RTX 4060 Ti", "gpu_short_name": "RTX 4060 Ti", "cuda_ready": False, "cuda_runtime_missing": True},
                        "state": {"status": "downloading", "progress_pct": 55, "detail": "正在下载 nvidia-cublas-cu12：55%"},
                    }
                else:
                    body = {
                        "ok": True,
                        "hardware": {"gpu_present": True, "effective_device": "cuda", "gpu_name": "NVIDIA GeForce RTX 4060 Ti", "gpu_short_name": "RTX 4060 Ti", "vram_total_mb": 16380, "vram_free_mb": 15200, "cuda_ready": True, "cuda_runtime_missing": False},
                        "state": {"status": "ready", "progress_pct": 100, "detail": "已就绪"},
                    }
                rt.fulfill(status=200, content_type="application/json", body=json.dumps(body))

            page.unroute("**/api/system/cuda-runtime/status")
            page.unroute("**/api/system/status")
            page.route(
                "**/api/system/status",
                lambda rt: rt.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "hardware": {"gpu_present": True, "effective_device": "cuda", "gpu_name": "NVIDIA GeForce RTX 4060 Ti", "gpu_short_name": "RTX 4060 Ti", "vram_total_mb": 16380, "vram_free_mb": 15200, "cuda_ready": True, "cuda_runtime_missing": False},
                        "disk": {"free_gb": 100.0, "total_gb": 500.0, "low": False},
                        "task": {"status": "idle", "message": "就绪"},
                        "active_pids": [], "active_ops": [], "db_summary": {},
                        "network_summary": {"douyin_direct_ipv4": True, "youtube_proxy_configured": False, "llm_proxy_configured": False, "model_mirror": "hf-mirror"},
                        "vlm_enabled": False, "suspended_task": None,
                    }),
                ),
            )
            page.route("**/api/system/cuda-runtime/install", _install_route)
            page.route("**/api/system/cuda-runtime/status", _status_route_seq)
            page.click("#btnInstallCudaRuntime")
            page.wait_for_function("() => document.getElementById('chipGpu').textContent.includes('CUDA · RTX 4060 Ti')")
            assert "CUDA · RTX 4060 Ti" in page.locator("#chipGpu").inner_text()

            # Verify pure-CPU large-v3-turbo gentle hint
            page.unroute("**/api/system/status")
            page.route(
                "**/api/system/status",
                lambda rt: rt.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "hardware": {"gpu_present": False, "effective_device": "cpu", "cuda_ready": False, "cuda_runtime_missing": False, "gpu_name": "", "gpu_short_name": "", "cuda_detail": "CPU"},
                        "disk": {"free_gb": 100.0, "total_gb": 500.0, "low": False},
                        "task": {"status": "idle", "message": "就绪"},
                        "active_pids": [], "active_ops": [], "db_summary": {},
                        "network_summary": {"douyin_direct_ipv4": True, "youtube_proxy_configured": False, "llm_proxy_configured": False, "model_mirror": "hf-mirror"},
                        "vlm_enabled": False, "suspended_task": None,
                    }),
                ),
            )
            page.unroute("**/api/system/cuda-runtime/status")
            page.route(
                "**/api/system/cuda-runtime/status",
                lambda rt: rt.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "ok": True,
                        "hardware": {"gpu_present": False, "effective_device": "cpu", "cuda_ready": False, "cuda_runtime_missing": False, "gpu_name": "", "gpu_short_name": "", "cuda_detail": "CPU"},
                        "state": {"status": "idle", "progress_pct": 0, "detail": ""},
                    }),
                ),
            )
            page.reload(wait_until="networkidle")
            if page.locator("#onboardingModal:not(.hidden)").count() > 0:
                page.click("#btnOnboardSkip")
            page.click("#btnOpenSettings")
            page.wait_for_selector("#tab-settings.active")
            page.select_option("#setWhisperModel", "large-v3-turbo")
            assert page.locator("#cpuLargeModelHint:not(.hidden)").count() == 1
            page.select_option("#setWhisperModel", "small")
            assert page.locator("#cpuLargeModelHint.hidden").count() == 1

            # Verify smooth batch progress & clearing residual scanning text via real UI click
            page.click('[data-tab="capture"]')
            page.click("#segCaptureCreator")
            page.route(
                "**/api/jobs/capture",
                lambda rt: rt.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "ok": True,
                        "job": {
                            "job_id": "job-v115-ui",
                            "status": "discovering",
                            "platform": "youtube",
                            "total_discovered": 0,
                            "succeeded_count": 0,
                        },
                    }),
                ),
            )
            page.route(
                "**/api/jobs/job-v115-ui*",
                lambda rt: rt.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "ok": True,
                        "job": {
                            "job_id": "job-v115-ui",
                            "status": "running",
                            "platform": "youtube",
                            "total_discovered": 3,
                            "succeeded_count": 0,
                            "skipped_existing_count": 0,
                            "skipped_permanent_count": 0,
                            "failed_retryable_count": 0,
                            "failed_fatal_count": 0,
                            "cancelled_count": 0,
                            "active_item_stage": "asr_transcribe",
                            "active_item_progress_pct": 60,
                            "active_item_detail": "正在语音转写（CUDA · RTX 4060 Ti）：06:00 / 10:00 (60%)",
                        },
                        "items": [],
                        "total": 3,
                        "filtered_total": 3,
                    }),
                ),
            )
            page.fill("#creatorUrlInput", "https://www.youtube.com/@Topbook")
            page.click("#btnHarvestCreator")
            page.wait_for_function("() => document.getElementById('creatorProgressStats').textContent.includes('20%')")
            status_txt = page.locator("#creatorHarvestStatus").inner_text()
            assert "正在扫描博主主页作品" not in status_txt
            assert "1 / 3" in status_txt
            assert page.evaluate("() => document.getElementById('creatorProgressFill').style.width") == "20%"
            assert "RTX 4060 Ti" in page.locator("#creatorProgressDetail").inner_text()

            # Verify i18n symmetry
            diff = page.evaluate(
                """() => {
                    const zh = Object.keys(window.YB_I18N['zh-CN'] || {}).sort();
                    const en = Object.keys(window.YB_I18N['en'] || {}).sort();
                    return { missEn: zh.filter(k => !en.includes(k)), missZh: en.filter(k => !zh.includes(k)) };
                }"""
            )
            assert diff == {"missEn": [], "missZh": []}
            browser.close()
    finally:
        server.should_exit = True
        t.join(timeout=5.0)
