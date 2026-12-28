"""Unit and API tests for Round 2 real-machine bug fixes and beginner UX endpoints."""

from __future__ import annotations

import sqlite3
import subprocess
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from corpus_factory.adapters.douyin.adapter import DouyinAdapter
from corpus_factory.adapters.youtube.adapter import YouTubeAdapter, format_ytdlp_error
from corpus_factory.distill.lenses import PRIMARY_SINGLE_PERSPECTIVE_IDS, list_single_perspectives
from corpus_factory.media.whisper_engine import (
    estimate_energy_vad_ratio,
    should_route_visual_only,
    transcribe_wav_with_vad,
)
from corpus_factory.models import SubtitleSegment
from corpus_factory.network_proxy import detect_windows_system_proxy, parse_windows_proxy_server
from corpus_factory.paths import build_runtime_paths
from corpus_factory.proc_guard import _decode_process_bytes
from corpus_factory.web import create_app


def _write_pcm16_wav(path: Path, samples: np.ndarray, sr: int = 16000) -> None:
    pcm = np.clip(samples * 32767.0, -32768, 32767).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


def test_voiced_video_with_bgm_and_pauses_not_visual_only(tmp_path: Path) -> None:
    # Simulate pause-heavy narrated demo with steady soft BGM floor
    sr = 16000
    t = np.linspace(0, 10.0, sr * 10, endpoint=False, dtype=np.float32)
    audio = 0.03 * np.sin(2 * np.pi * 220 * t)
    # Add two short spoken bursts
    audio[sr * 1 : sr * 2] += 0.20 * np.sin(2 * np.pi * 360 * t[:sr])
    audio[sr * 6 : sr * 7] += 0.18 * np.sin(2 * np.pi * 410 * t[:sr])
    wav = tmp_path / "bgm_demo.wav"
    _write_pcm16_wav(wav, audio, sr=sr)

    def runner(_audio, _kwargs):
        return (
            [
                SubtitleSegment(1.0, 2.0, "大家好，今天演示怎么一键导出知识包。"),
                SubtitleSegment(6.0, 7.0, "注意这里要先选好当前专题。"),
            ],
            "zh",
        )

    res = transcribe_wav_with_vad(wav, asr_language="zh", whisper_runner=runner)
    assert res.is_visual_only is False
    assert "一键导出知识包" in res.text
    assert res.device_used == "custom_runner"


def test_should_route_visual_only_protects_real_speech_even_low_vad() -> None:
    assert (
        should_route_visual_only(
            has_direct_subtitles=False,
            has_audio_track=True,
            vad_speech_ratio=0.02,
            transcript_text="今天我们来看一下如何把长视频整理成结构化的学习笔记。",
        )
        is False
    )
    # Pure hallucination with tiny VAD still discarded
    assert (
        should_route_visual_only(
            has_direct_subtitles=False,
            has_audio_track=True,
            vad_speech_ratio=0.02,
            transcript_text="谢谢观看，感谢订阅！",
        )
        is True
    )
    # Dynamic BGM / noise floor with zero recognized speech routes to visual_only
    assert (
        should_route_visual_only(
            has_direct_subtitles=False,
            has_audio_track=True,
            vad_speech_ratio=0.65,
            transcript_text="",
        )
        is True
    )


def test_energy_vad_still_suppresses_pure_sine_drone() -> None:
    sr = 16000
    t = np.linspace(0, 4.0, sr * 4, endpoint=False, dtype=np.float32)
    drone = 0.08 * np.sin(2 * np.pi * 440 * t)
    assert estimate_energy_vad_ratio(drone, sr) < 0.08


def test_whisper_errors_fail_loud_instead_of_visual_only(tmp_path: Path) -> None:
    sr = 16000
    t = np.linspace(0, 2.0, sr * 2, endpoint=False, dtype=np.float32)
    wav = tmp_path / "voiced.wav"
    _write_pcm16_wav(wav, 0.25 * np.sin(2 * np.pi * 300 * t), sr=sr)

    def broken_runner(_audio, _kwargs):
        raise OSError("model weights corrupted")

    with pytest.raises(RuntimeError, match="语音转写执行失败"):
        transcribe_wav_with_vad(wav, whisper_runner=broken_runner)


def test_decode_process_bytes_utf8_and_gb18030() -> None:
    msg = "ERROR: 代理连接被积极拒绝 [WinError 10061]"
    assert _decode_process_bytes(msg.encode("utf-8")) == msg
    assert _decode_process_bytes(msg.encode("gb18030")) == msg
    assert _decode_process_bytes(b"") == ""


def test_ytdlp_error_formatter_merges_streams_and_translates() -> None:
    # Whitespace-only stderr must NOT mask stdout error
    out1 = format_ytdlp_error(1, "ERROR: Unsupported URL: https://bad.example/xyz", "   \n")
    assert "链接格式似乎不正确" in out1
    assert "Unsupported URL" in out1

    # Proxy refusal with bare "null" stdout
    out2 = format_ytdlp_error(1, "null\n", "ERROR: [youtube] abc: Unable to connect to proxy [WinError 10061]")
    assert "一键读取本机代理" in out2
    assert "null" not in out2.split("原始信息：", 1)[-1]

    # Bot check
    out3 = format_ytdlp_error(1, "", "ERROR: Sign in to confirm you're not a bot")
    assert "cookies.txt" in out3

    # Unavailable video
    out4 = format_ytdlp_error(1, "", "ERROR: Private video. Sign in if you've been granted access")
    assert "私密" in out4

    # Truly empty exit
    out5 = format_ytdlp_error(1, "", "")
    assert "未收到 yt-dlp 的详细错误输出" in out5


def test_youtube_adapter_propagates_merged_error(tmp_path: Path, monkeypatch) -> None:
    fake_pm = SimpleNamespace(
        run_managed=lambda cmd, timeout=180.0: subprocess.CompletedProcess(
            cmd,
            1,
            stdout="null\n",
            stderr="ERROR: [youtube] x: [WinError 10061] 由于目标计算机积极拒绝，无法连接。\n",
        )
    )
    monkeypatch.setattr("corpus_factory.adapters.youtube.adapter.resolve_binary", lambda *_a, **_kw: tmp_path / "yt-dlp.exe")
    yt = YouTubeAdapter(proc_manager=fake_pm)
    assert "--no-warnings" not in yt.build_ytdlp_base_args()
    with pytest.raises(RuntimeError, match="一键读取本机代理"):
        yt._run_ytdlp_json(["-J", "https://www.youtube.com/watch?v=abcdefghijk"])


def test_parse_windows_proxy_server_and_endpoint(tmp_path: Path) -> None:
    assert parse_windows_proxy_server("127.0.0.1:7897") == "http://127.0.0.1:7897"
    assert parse_windows_proxy_server("http=127.0.0.1:10809;https=127.0.0.1:10809") == "http://127.0.0.1:10809"
    assert parse_windows_proxy_server("socks=127.0.0.1:1080") == "socks5://127.0.0.1:1080"
    assert parse_windows_proxy_server("") == ""

    res = detect_windows_system_proxy()
    assert {"found", "enabled", "proxy_url", "message"}.issubset(res.keys())

    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    app = create_app(runtime_paths=paths)
    client = TestClient(app)
    r = client.get("/api/system/detect_proxy")
    assert r.status_code == 200
    assert "found" in r.json()
    assert "message" in r.json()


def _create_cookie_sqlite(path: Path, rows: list[tuple[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT)")
        conn.executemany("INSERT INTO cookies (host_key, name, value) VALUES (?, ?, ?)", [(h, n, "REDACTED") for h, n in rows])
        conn.commit()
    finally:
        conn.close()


def test_douyin_auth_status_checks_real_login_cookies(tmp_path: Path) -> None:
    # 1. Missing Cookies DB -> not logged in
    p1 = tmp_path / "prof_empty"
    dy1 = DouyinAdapter(profile_dir=p1)
    assert dy1.check_auth().status == "not_logged_in"

    # 2. Guest/anonymous cookies only -> MUST still be not logged in
    p2 = tmp_path / "prof_guest"
    _create_cookie_sqlite(p2 / "Default" / "Network" / "Cookies", [(".douyin.com", "ttwid"), (".douyin.com", "odin_tt")])
    dy2 = DouyinAdapter(profile_dir=p2)
    assert dy2.check_auth().status == "not_logged_in"

    # 3. Real login cookie name present -> logged in
    p3 = tmp_path / "prof_login"
    _create_cookie_sqlite(p3 / "Default" / "Network" / "Cookies", [(".douyin.com", "sessionid")])
    dy3 = DouyinAdapter(profile_dir=p3)
    assert dy3.check_auth().status == "logged_in"

    # 4. Web endpoint reflects real auth status
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud_api")
    app = create_app(runtime_paths=paths)
    client = TestClient(app)
    r = client.get("/api/auth/douyin/status")
    assert r.status_code == 200
    body = r.json()
    assert body["platform"] == "douyin"
    assert body["logged_in"] is False


def test_primary_single_perspectives_count_and_labels() -> None:
    all_persp = list_single_perspectives()
    assert len(all_persp) == 6
    primary = [p for p in all_persp if p.get("primary")]
    assert tuple(p["id"] for p in primary) == PRIMARY_SINGLE_PERSPECTIVE_IDS
    assert len(primary) == 4
