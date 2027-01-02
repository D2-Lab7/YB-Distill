"""v1.1.4 regression tests: two-pass YouTube subtitles, cookie fallback, media selectors, priority error summary, and Whisper stage reporting."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from corpus_factory import __version__
from corpus_factory.adapters.base import StructuredPlatformError, SubtitleFetchResult, VerificationRequiredError
from corpus_factory.adapters.youtube.adapter import (
    _NO_COOKIE_FALLBACK_CLIENTS,
    YouTubeAdapter,
    _build_priority_error_summary,
    _extract_error_excerpt,
    _pick_best_vtt_file,
    _select_single_auto_sub_lang,
    format_ytdlp_error,
)
from corpus_factory.db import StateDB
from corpus_factory.engine.error_classifier import ErrorClass, YouTubeAuthStateStore, classify_error
from corpus_factory.engine.job_engine import ActiveWorkRegistry, CaptureJobEngine
from corpus_factory.media import router as media_router
from corpus_factory.media import whisper_engine
from corpus_factory.media.base import MediaProbeInfo
from corpus_factory.models import WorkMetadata
from corpus_factory.paths import build_runtime_paths
from corpus_factory.security import scrub_sensitive_text
from corpus_factory.web import create_app


_SAMPLE_VTT = """WEBVTT

00:00:00.000 --> 00:00:02.000
Hello world welcome to the test.

00:00:02.000 --> 00:00:04.500
This subtitle should survive.
"""


def test_v114_version_and_lockfile_consistency() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    assert __version__ == "1.1.5"
    pyproj = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "1.1.5"' in pyproj
    index_html = (repo_root / "app" / "static" / "index.html").read_text(encoding="utf-8")
    assert index_html.count("?v=1.1.5") == 4
    assert "?v=1.1.4" not in index_html
    lock = json.loads((repo_root / "scripts" / "portable_build_lock.json").read_text(encoding="utf-8"))
    assert lock["app_version"] == "1.1.5"
    assert len(lock["packages"]) == 57


def test_v114_priority_error_summary_dedup_head_truncation_and_redaction() -> None:
    warn_noise = (
        "WARNING: The extractor specified to use impersonation for this download, "
        "but no impersonate target is available. If you encounter errors, then see "
        "https://github.com/yt-dlp/yt-dlp#impersonation for information on installing the required dependencies"
    )
    stderr = (
        f"{warn_noise}\n"
        f"{warn_noise}\n"
        "WARNING: [youtube] No title found in player responses; falling back to title from initial data.\n"
        "ERROR: Unable to download video subtitles for 'zh-Hans-zh': HTTP Error 429: Too Many Requests\n"
    )
    summary = _build_priority_error_summary("", stderr, max_len=400)
    assert summary.startswith("ERROR: Unable to download video subtitles for 'zh-Hans-zh': HTTP Error 429")
    assert summary.count("no impersonate target is available") <= 1

    # P2-04: Explicit ERROR always appears BEFORE a long cookies WARNING and survives truncation
    long_ck_warn = (
        "WARNING: [youtube] The provided YouTube account cookies are no longer valid. "
        "They have likely been rotated in the browser as a security measure. "
        + ("See https://example.com/wiki/help " * 15)
    )
    mixed = f"{long_ck_warn}\nERROR: HTTP Error 429: Too Many Requests\n"
    exc_mixed = _extract_error_excerpt("", mixed, max_len=240)
    assert exc_mixed.startswith("ERROR: HTTP Error 429: Too Many Requests")
    assert "cookies are no longer valid" in exc_mixed

    # Single long warning still preserves leading reason
    exc_single = _extract_error_excerpt("", long_ck_warn, max_len=200)
    assert exc_single.startswith("WARNING: [youtube] The provided YouTube account cookies are no longer valid")
    assert len(exc_single) == 200

    msg = format_ytdlp_error(1, "", long_ck_warn, action="获取视频信息失败")
    assert "刷新轮换失效" in msg
    assert "免登回退" in msg

    # P2-05: URL pot/sig params and plural JSON cookies field must be scrubbed
    raw_sec = 'https://example.com/video?pot=FAKE_POT_999&sig=FAKE_SIG_888 {"cookies": ["a=1", "b=2"]}'
    scrubbed = scrub_sensitive_text(raw_sec)
    assert "FAKE_POT_999" not in scrubbed
    assert "FAKE_SIG_888" not in scrubbed
    assert "a=1" not in scrubbed


def test_v114_rotated_cookies_classification() -> None:
    raw = "WARNING: [youtube] The provided YouTube account cookies are no longer valid. They have likely been rotated in the browser."
    cls = classify_error(raw, "youtube")
    assert cls.error_class == ErrorClass.AUTH_OR_VERIFICATION_REQUIRED
    assert cls.error_code == "YT_COOKIES_EXPIRED"


def test_v114_select_single_auto_sub_lang_and_pick_best_vtt(tmp_path: Path) -> None:
    info_manual = {
        "subtitles": {"live_chat": [{}], "en": [{}], "zh-Hans": [{}]},
        "automatic_captions": {"zh-Hans-zh": [{}], "en-orig": [{}]},
    }
    assert _select_single_auto_sub_lang(info_manual) == ("zh-Hans", True)

    info_auto_en = {
        "language": "en-US",
        "subtitles": {},
        "automatic_captions": {
            "zh-Hans-zh": [{"url": "https://www.youtube.com/api/timedtext?lang=zh-Hans&tlang=zh"}],
            "en-zh": [{"url": "https://www.youtube.com/api/timedtext?lang=en&tlang=zh"}],
            "ja-zh": [{"url": "https://www.youtube.com/api/timedtext?lang=ja&tlang=zh"}],
            "ar-orig": [{"url": "https://www.youtube.com/api/timedtext?lang=ar"}],
            "en-orig": [{"url": "https://www.youtube.com/api/timedtext?lang=en"}],
            "en": [{"url": "https://www.youtube.com/api/timedtext?lang=en"}],
            "zh-Hans": [{"url": "https://www.youtube.com/api/timedtext?lang=en&tlang=zh-Hans"}],
        },
    }
    assert _select_single_auto_sub_lang(info_auto_en) == ("en-orig", False)

    # P1-01: Plain language code with tlang= translation URL MUST be rejected!
    info_tlang_only = {
        "language": "fr",
        "subtitles": {},
        "automatic_captions": {
            "en": [{"url": "https://www.youtube.com/api/timedtext?v=x&lang=fr&tlang=en"}],
            "zh-Hans": [{"url": "https://www.youtube.com/api/timedtext?v=x&lang=fr&tlang=zh-Hans"}],
        },
    }
    assert _select_single_auto_sub_lang(info_tlang_only) == ("", False)

    # P1-01: Native fr-orig MUST beat translated plain en
    info_orig_beats_tlang = {
        "language": "en",
        "subtitles": {},
        "automatic_captions": {
            "fr-orig": [{"url": "https://www.youtube.com/api/timedtext?v=x&lang=fr"}],
            "en": [{"url": "https://www.youtube.com/api/timedtext?v=x&lang=fr&tlang=en"}],
        },
    }
    assert _select_single_auto_sub_lang(info_orig_beats_tlang) == ("fr-orig", False)

    # Cross-language composite keys only -> empty
    info_only_translated = {
        "language": "fr",
        "subtitles": {},
        "automatic_captions": {"zh-Hans-fr": [{"url": "https://example.com/a"}], "en-fr": [{"url": "https://example.com/b"}]},
    }
    assert _select_single_auto_sub_lang(info_only_translated) == ("", False)

    p_en = tmp_path / "sub_abc.en.vtt"
    p_zh = tmp_path / "sub_abc.zh-Hans.vtt"
    p_en.write_text(_SAMPLE_VTT, encoding="utf-8")
    p_zh.write_text(_SAMPLE_VTT, encoding="utf-8")
    assert _pick_best_vtt_file([p_en, p_zh]) == p_zh
    assert _pick_best_vtt_file([p_en, p_zh], preferred_lang="en") == p_en


def test_v114_two_pass_subtitles_and_corrupt_fallbacks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("corpus_factory.adapters.youtube.adapter.resolve_binary", lambda *_a, **_kw: tmp_path / "yt-dlp.exe")
    calls: list[list[str]] = []

    # Case 1: Pass 1 writes corrupt zh.vtt + valid en.vtt with rc=1 -> falls back to valid en.vtt (P2-03)!
    def _fake_pass1_partial(pm, cmd, **kwargs):
        calls.append(list(cmd))
        assert "--write-auto-subs" not in cmd
        assert "--write-subs" in cmd
        assert "--write-info-json" in cmd
        out_dir = kwargs["output_path"]
        (out_dir / "sub_G0KyXGaFbXY.zh.vtt").write_text("WEBVTT\n\nCORRUPT NO CUES\n", encoding="utf-8")
        (out_dir / "sub_G0KyXGaFbXY.en.vtt").write_text(_SAMPLE_VTT, encoding="utf-8")
        return subprocess.CompletedProcess(
            cmd,
            1,
            "",
            "ERROR: Unable to download video subtitles for 'ja': HTTP Error 429: Too Many Requests",
        )

    monkeypatch.setattr("corpus_factory.media.ffmpeg_tools.run_observed", _fake_pass1_partial)
    yt = YouTubeAdapter(proc_manager=SimpleNamespace())
    res = yt.fetch_subtitles_via_ytdlp("https://www.youtube.com/watch?v=G0KyXGaFbXY", tmp_path / "s1")
    assert res.status == "ok"
    assert len(res.segments) == 2
    assert len(calls) == 1
    assert list((tmp_path / "s1").glob("sub_*")) == []

    # Case 2: Pass 1 yields no VTT + info.json with 177 auto captions -> Pass 2 requests ONLY en-orig
    calls.clear()

    def _fake_two_pass(pm, cmd, **kwargs):
        calls.append(list(cmd))
        out_dir = kwargs["output_path"]
        if len(calls) == 1:
            assert "--write-subs" in cmd and "--write-auto-subs" not in cmd
            info = {
                "id": "0R96QvzoPfI",
                "language": "en-US",
                "subtitles": {},
                "automatic_captions": {
                    "zh-Hans-zh": [{"url": "https://www.youtube.com/api/timedtext?lang=en&tlang=zh-Hans"}],
                    "en-zh": [{"url": "https://www.youtube.com/api/timedtext?lang=en&tlang=zh"}],
                    "en-orig": [{"url": "https://www.youtube.com/api/timedtext?lang=en"}],
                },
            }
            (out_dir / "sub_0R96QvzoPfI.info.json").write_text(json.dumps(info), encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        assert "--write-auto-subs" in cmd
        assert cmd[cmd.index("--sub-langs") + 1] == "en-orig"
        (out_dir / "sub_0R96QvzoPfI.en-orig.vtt").write_text(_SAMPLE_VTT, encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("corpus_factory.media.ffmpeg_tools.run_observed", _fake_two_pass)
    res2 = yt.fetch_subtitles_via_ytdlp("https://www.youtube.com/watch?v=0R96QvzoPfI", tmp_path / "s2")
    assert res2.status == "ok"
    assert len(calls) == 2
    assert list((tmp_path / "s2").glob("sub_*")) == []

    # Case 3 (P2-03): Corrupt info.json returns parse_failed (never silent no_tracks)
    def _fake_corrupt_info(pm, cmd, **kwargs):
        out_dir = kwargs["output_path"]
        (out_dir / "sub_bad.info.json").write_text("{NOT_JSON", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("corpus_factory.media.ffmpeg_tools.run_observed", _fake_corrupt_info)
    res3 = yt.fetch_subtitles_via_ytdlp("https://www.youtube.com/watch?v=bad00000001", tmp_path / "s3")
    assert res3.status == "parse_failed"
    assert res3.error_code == "MEDIA_CORRUPT_FINAL"


def test_v114_rc0_auth_warning_including_mixed_js_warning_never_falls_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("corpus_factory.adapters.youtube.adapter.resolve_binary", lambda *_a, **_kw: tmp_path / "yt-dlp.exe")
    calls: list[list[str]] = []

    def _fake_mixed_bot_rc0(pm, cmd, **kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(
            cmd,
            0,
            "",
            "WARNING: No supported JavaScript runtime could be found.\n"
            "WARNING: [youtube] Sign in to confirm you're not a bot. Use --cookies for authentication.",
        )

    monkeypatch.setattr("corpus_factory.media.ffmpeg_tools.run_observed", _fake_mixed_bot_rc0)
    yt = YouTubeAdapter(proc_manager=SimpleNamespace())
    res = yt.fetch_subtitles_via_ytdlp("https://www.youtube.com/watch?v=abcdefghijk", tmp_path / "s3")
    assert res.status == "auth_required"
    assert res.error_code == "YT_BOT_OR_LOGIN"
    assert len(calls) == 2
    assert _NO_COOKIE_FALLBACK_CLIENTS in " ".join(calls[1])

    # P2-02: Paged discovery rc=0 empty stdout + bot warning raises VerificationRequiredError
    with pytest.raises(VerificationRequiredError):
        yt._run_ytdlp_json(["--flat-playlist", "--dump-json", "https://www.youtube.com/@demo/videos"])


def test_v114_rotated_cookies_snapshot_protection_and_copy_failure_fail_loud(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ck = tmp_path / ".local_profile" / "youtube_cookies.txt"
    ck.parent.mkdir(parents=True, exist_ok=True)
    orig_bytes = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tOLD_ROTATED\n"
    ck.write_bytes(orig_bytes)
    store = YouTubeAuthStateStore(ck, tmp_path / "tmp" / "youtube_auth_health.json")
    store.save_verified_cookies(orig_bytes)
    assert store.snapshot()["cookie_health"] == "valid"

    monkeypatch.setattr("corpus_factory.adapters.youtube.adapter.resolve_binary", lambda *_a, **_kw: tmp_path / "yt-dlp.exe")
    cmds_seen: list[list[str]] = []

    def _fake_rotated_then_ok(pm, cmd, **kwargs):
        cmds_seen.append(list(cmd))
        if "--cookies" in cmd:
            ck_arg = Path(cmd[cmd.index("--cookies") + 1])
            assert ck_arg.resolve() != ck.resolve()
            ck_arg.write_bytes(b"MUTATED_BY_YTDLP")
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({"id": "G0KyXGaFbXY", "title": "t", "formats": [{"format_id": "sb0", "ext": "mhtml", "vcodec": "none", "acodec": "none"}]}),
                "WARNING: [youtube] The provided YouTube account cookies are no longer valid. They have likely been rotated in the browser.",
            )
        return subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps({"id": "G0KyXGaFbXY", "title": "Recovered Title", "duration": 120, "formats": [{"format_id": "18", "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a"}], "subtitles": {"zh": [{}]}}),
            "",
        )

    monkeypatch.setattr("corpus_factory.media.ffmpeg_tools.run_observed", _fake_rotated_then_ok)
    yt = YouTubeAdapter(cookies_path=ck, auth_store=store, proc_manager=SimpleNamespace())
    info = yt._run_ytdlp_json(["-J", "--ignore-no-formats-error", "--skip-download", "https://www.youtube.com/watch?v=G0KyXGaFbXY"])
    assert info["title"] == "Recovered Title"
    assert len(cmds_seen) == 2
    assert "--cookies" not in cmds_seen[1]
    assert ck.read_bytes() == orig_bytes
    assert store.snapshot()["cookie_health"] == "expired"
    assert yt.check_auth().status == "expired"
    # P2-01: Expired cookies are no longer sent on subsequent calls!
    assert yt._has_active_cookies() is False

    # P2-01: Paged NDJSON title containing "Why cookies expired" must NOT mark valid cookies expired!
    store.save_verified_cookies(orig_bytes)
    assert store.snapshot()["cookie_health"] == "valid"

    def _fake_paged_title(pm, cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps({"id": "vid12345678", "title": "Why cookies expired in Chrome"}) + "\n",
            "",
        )

    monkeypatch.setattr("corpus_factory.media.ffmpeg_tools.run_observed", _fake_paged_title)
    page_res = yt._run_ytdlp_json(["--flat-playlist", "--dump-json", "https://www.youtube.com/@demo/videos"])
    assert len(page_res["entries"]) == 1
    assert store.snapshot()["cookie_health"] == "valid"

    # P1-03: shutil.copyfile failure MUST raise StructuredPlatformError and NEVER pass original cookies path
    monkeypatch.setattr("shutil.copyfile", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("copy denied")))
    with pytest.raises(StructuredPlatformError) as exc_info:
        yt._run_ytdlp_json(["-J", "--skip-download", "https://www.youtube.com/watch?v=G0KyXGaFbXY"])
    assert exc_info.value.error_code == "YT_COOKIE_SNAPSHOT_FAILED"


def test_v114_download_media_selectors_and_reject_intermediate_tracks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("corpus_factory.adapters.youtube.adapter.resolve_binary", lambda *_a, **_kw: tmp_path / "yt-dlp.exe")
    seen_cmds: list[list[str]] = []

    def _fake_dl(pm, cmd, **kwargs):
        seen_cmds.append(list(cmd))
        out_dir = kwargs["output_path"]
        if "ba[ext=m4a]/ba[ext=webm]/ba/w[acodec!=none]/b" in cmd:
            (out_dir / "abc12345678.m4a").write_bytes(b"FAKE_M4A")
        else:
            # P2-06: Intermediate split file must be ignored in favor of merged final mp4!
            (out_dir / "abc12345678.f137.mp4").write_bytes(b"FAKE_SPLIT")
            (out_dir / "abc12345678.mp4").write_bytes(b"FAKE_MP4")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("corpus_factory.media.ffmpeg_tools.run_observed", _fake_dl)
    yt = YouTubeAdapter(proc_manager=SimpleNamespace())

    a_out = yt.download_media("https://www.youtube.com/watch?v=abc12345678", tmp_path / "aud", item_id="abc12345678", audio_only=True)
    assert a_out.name == "abc12345678.m4a"
    assert "ba[ext=m4a]/ba[ext=webm]/ba/w[acodec!=none]/b" in seen_cmds[0]

    v_out = yt.download_media("https://www.youtube.com/watch?v=abc12345678", tmp_path / "vid", item_id="abc12345678", audio_only=False)
    assert v_out.name == "abc12345678.mp4"
    assert "--merge-output-format" in seen_cmds[1]

    # P2-02: download_media rc=0 with no file + bot warning raises VerificationRequiredError
    def _fake_dl_bot(pm, cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, "", "WARNING: [youtube] Sign in to confirm you're not a bot.")

    monkeypatch.setattr("corpus_factory.media.ffmpeg_tools.run_observed", _fake_dl_bot)
    with pytest.raises(VerificationRequiredError):
        yt.download_media("https://www.youtube.com/watch?v=xyz12345678", tmp_path / "vid_bot", item_id="xyz12345678", audio_only=False)


def test_v114_router_requests_video_upgrade_on_pure_audio_visual_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    audio_file = tmp_path / "only_audio.m4a"
    audio_file.write_bytes(b"FAKE_AUDIO_BYTES")
    monkeypatch.setattr(
        media_router,
        "probe_media_info",
        lambda *_a, **_kw: MediaProbeInfo(streams={"audio"}, duration_sec=10.0, width=0, height=0),
    )
    monkeypatch.setattr(media_router, "extract_wav_16k_mono", lambda _src, dst, **_kw: (dst.write_bytes(b"W" * 100), dst)[1])
    monkeypatch.setattr(
        media_router,
        "transcribe_wav_with_vad",
        lambda *_a, **_kw: SimpleNamespace(is_visual_only=True, vad_speech_ratio=0.01, segments=[], text=""),
    )
    monkeypatch.setattr(
        media_router,
        "sample_video_steady_keyframes",
        lambda *_a, **_kw: pytest.fail("Pure audio track must never call sample_video_steady_keyframes!"),
    )
    work = WorkMetadata(
        platform="youtube",
        item_id="audonly0001",
        domain="general_inbox",
        creator_slug="_singles",
        harvest_scope="single",
        work_type="video",
        canonical_url="https://www.youtube.com/watch?v=audonly0001",
    )
    with pytest.raises(media_router.VisualOnlyNeedsVideoError):
        media_router.process_work_four_tracks(
            work,
            raw_dir=tmp_path / "raw",
            keyframes_dir=tmp_path / "kf",
            images_dir=tmp_path / "img",
            media_archive_dir=tmp_path / "arch",
            tmp_dir=tmp_path / "tmp",
            video_path=audio_file,
            retain_raw_media=False,
            require_video_on_visual_only=True,
        )


def test_v114_stage_propagation_skips_dispatch_placeholder(tmp_path: Path) -> None:
    import threading

    paths = build_runtime_paths(user_data_dir=tmp_path / "ud_stage")
    paths.ensure_dirs()
    app = create_app(runtime_paths=paths)
    reg: ActiveWorkRegistry = app.state.active_work_registry
    # P2-07: dispatch: placeholder registered FIRST must NOT shadow real execution op!
    assert reg.try_register("dispatch:job_whisper_1", "single_capture", "general_inbox", threading.Event(), stage="queued")
    assert reg.try_register("job_whisper_1", "single_capture", "general_inbox", threading.Event())
    reg.update_stage("job_whisper_1", "whisper_downloading", model_id="base")
    try:
        client = TestClient(app)
        resp = client.get("/api/system/status", headers={"Host": "127.0.0.1:18765"})
        assert resp.status_code == 200
        task = resp.json()["task"]
        assert task["status"] == "running"
        assert task["stage"] == "whisper_downloading"
        assert task["whisper_downloading"] is True
        assert task["model_id"] == "base"
    finally:
        reg.unregister("job_whisper_1")
        reg.unregister("dispatch:job_whisper_1")


def test_v114_engine_audio_only_upgrade_and_blocks_media_download_on_auth(tmp_path: Path) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud_eng")
    paths.ensure_dirs()
    (paths.default_corpus_library_dir / "general_inbox").mkdir(parents=True, exist_ok=True)
    db = StateDB(paths.state_db_path)
    dl_calls: list[bool] = []

    class _AuthSubAdapter:
        platform_name = "youtube"
        implemented = True

        def fetch_subtitles_via_ytdlp(self, url, tmp_dir, *, cancel_event=None):
            return SubtitleFetchResult("auth_required", [], "YT_BOT_OR_LOGIN", "Sign in to confirm")

        def download_media(self, url, dest_dir, *, item_id, audio_only=False, cancel_event=None):
            dl_calls.append(audio_only)
            raise AssertionError("Must not call download_media after subtitle_fetch auth_required!")

    eng_auth = CaptureJobEngine(db, paths, adapters={"youtube": _AuthSubAdapter()}, backoff=(0.0, 0.0, 0.0))
    j_auth = eng_auth.create_job(
        platform="youtube",
        domain="general_inbox",
        target_kind="creator",
        target_url="https://www.youtube.com/@demo",
        creator_slug="demo",
        items=[WorkMetadata(platform="youtube", item_id="auth0000001", domain="general_inbox", creator_slug="demo", work_type="video", canonical_url="https://www.youtube.com/watch?v=auth0000001", publish_date="20270101")],
        discovery_complete=True,
    )
    out_auth = eng_auth.run_job(j_auth["job_id"])
    assert out_auth["status"] == "paused_auth"
    assert dl_calls == []

    # P1-04: First download audio_only=True -> VisualOnlyNeedsVideoError -> upgrades cleanly to audio_only=False!
    class _UpgradeAdapter:
        platform_name = "youtube"
        implemented = True

        def fetch_subtitles_via_ytdlp(self, url, tmp_dir, *, cancel_event=None):
            return SubtitleFetchResult("no_tracks")

        def download_media(self, url, dest_dir, *, item_id, audio_only=False, cancel_event=None):
            dl_calls.append(audio_only)
            ext = ".m4a" if audio_only else ".mp4"
            p = dest_dir / f"{item_id}{ext}"
            p.write_bytes(b"MEDIA")
            return p

    def _fake_upgrade_proc(work, **kwargs):
        if kwargs.get("video_path").suffix == ".m4a":
            assert kwargs.get("require_video_on_visual_only") is True
            raise media_router.VisualOnlyNeedsVideoError("need video")
        assert kwargs.get("video_path").suffix == ".mp4"
        return SimpleNamespace(
            content_type="visual_only",
            subtitle_source="discarded_low_vad",
            vad_speech_ratio=0.01,
            transcript_chars=0,
            ocr_chars=0,
            keyframes=[],
            media_archived_path=None,
            markdown_body="## Visual Storyboard\n\nFrame 1\n",
            delivery_mode="visual_frames_only",
            ocr_status="skipped",
            artifacts=[],
        )

    eng_aud = CaptureJobEngine(db, paths, adapters={"youtube": _UpgradeAdapter()}, media_processor=_fake_upgrade_proc, backoff=(0.0, 0.0, 0.0))
    j_aud = eng_aud.create_job(
        platform="youtube",
        domain="general_inbox",
        target_kind="creator",
        target_url="https://www.youtube.com/@demo",
        creator_slug="demo",
        items=[WorkMetadata(platform="youtube", item_id="aud00000002", domain="general_inbox", creator_slug="demo", work_type="video", canonical_url="https://www.youtube.com/watch?v=aud00000002", publish_date="20270101")],
        discovery_complete=True,
    )
    out_aud = eng_aud.run_job(j_aud["job_id"])
    assert out_aud["status"] == "completed"
    assert dl_calls == [True, False]
