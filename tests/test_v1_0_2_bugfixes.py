"""Deterministic regression tests for YB-Distill v1.0.2 critical fixes."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from corpus_factory.adapters import VerificationRequiredError
from corpus_factory.adapters.douyin import DouyinAdapter, build_browser_launch_options
from corpus_factory.adapters.youtube import YouTubeAdapter
from corpus_factory.paths import build_runtime_paths
from corpus_factory.web import create_app

HDR = {"Host": "127.0.0.1:18765"}


def test_stop_clears_suspended_and_never_writes_on_stop_or_normal_error(tmp_path: Path) -> None:
    ud = tmp_path / "ud"
    paths = build_runtime_paths(user_data_dir=ud)

    class _MixedTransport:
        def __init__(self, mode: str) -> None:
            self.mode = mode

        def fetch_creator_pages(self, *_a: Any, **_kw: Any):
            yield {
                "status_code": 0,
                "has_more": True,
                "aweme_list": [
                    {
                        "aweme_id": "22222222",
                        "desc": "sample work",
                        "create_time": 1751328000,
                        "video": {"play_addr": {"url_list": ["https://example.com/1.mp4"]}},
                    }
                ],
            }
            if self.mode == "interrupt":
                raise InterruptedError("任务已被用户停止。")
            if self.mode == "runtime_error":
                raise RuntimeError("普通网络超时")
            if self.mode == "verify":
                raise VerificationRequiredError("触发滑块验证")

    # 1. Pre-seed suspended_task.json -> POST /api/tasks/stop MUST delete it completely
    app_stop = create_app(runtime_paths=paths)
    sus_file = paths.tmp_dir / "suspended_task.json"
    app_stop.state.suspended_store.save(
        task_kind="creator_harvest",
        platform="douyin",
        payload={"url": "https://www.douyin.com/user/MS4wLjAB_stop", "domain": "tutorial_skills"},
        suspend_reason="触发滑块验证",
        task_id="sus_pre_stop",
    )
    assert sus_file.is_file()
    c_stop = TestClient(app_stop)
    r_stop = c_stop.post("/api/tasks/stop", headers=HDR)
    assert r_stop.status_code == 200
    assert r_stop.json()["suspended_cleared"] is True
    assert r_stop.json()["suspended_task"] is None
    assert not sus_file.exists()
    r_get = c_stop.get("/api/tasks/suspended")
    assert r_get.status_code == 200
    assert r_get.json()["suspended_task"] is None
    assert r_get.json()["suspended_tasks"] == []

    # 2. InterruptedError (499) MUST NOT write suspended_task.json
    app_int = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud_int"), douyin_transport=_MixedTransport("interrupt"))
    c_int = TestClient(app_int)
    r_int = c_int.post(
        "/api/creators/harvest",
        headers=HDR,
        json={"url": "https://www.douyin.com/user/MS4wLjAB_int", "domain": "tutorial_skills", "creator_slug": "dy_int"},
    )
    assert r_int.status_code == 499
    assert not (app_int.state.paths.tmp_dir / "suspended_task.json").exists()
    assert c_int.get("/api/tasks/suspended").json()["suspended_task"] is None

    # 3. Normal RuntimeError (400) MUST NOT write suspended_task.json
    app_err = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud_err"), douyin_transport=_MixedTransport("runtime_error"))
    c_err = TestClient(app_err)
    r_err = c_err.post(
        "/api/creators/harvest",
        headers=HDR,
        json={"url": "https://www.douyin.com/user/MS4wLjAB_err", "domain": "tutorial_skills", "creator_slug": "dy_err"},
    )
    assert r_err.status_code == 400
    assert not (app_err.state.paths.tmp_dir / "suspended_task.json").exists()
    assert c_err.get("/api/tasks/suspended").json()["suspended_task"] is None

    # 4. Real VerificationRequiredError (202) MUST persist suspended_task.json
    app_ver = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud_ver"), douyin_transport=_MixedTransport("verify"))
    c_ver = TestClient(app_ver)
    r_ver = c_ver.post(
        "/api/creators/harvest",
        headers=HDR,
        json={"url": "https://www.douyin.com/user/MS4wLjAB_ver", "domain": "tutorial_skills", "creator_slug": "dy_ver"},
    )
    assert r_ver.status_code == 202
    assert (app_ver.state.paths.tmp_dir / "suspended_task.json").is_file()
    sus = c_ver.get("/api/tasks/suspended").json()["suspended_task"]
    assert sus is not None and sus["platform"] == "douyin"


def test_discard_suspended_endpoints_persist_across_restart(tmp_path: Path) -> None:
    ud = tmp_path / "ud"
    paths = build_runtime_paths(user_data_dir=ud)
    sus_file = paths.tmp_dir / "suspended_task.json"

    # Test DELETE /api/tasks/suspended
    app1 = create_app(runtime_paths=paths)
    app1.state.suspended_store.save(
        task_kind="single_capture",
        platform="douyin",
        payload={"url": "https://www.douyin.com/video/7400000000000000001", "domain": "coding_ai"},
        suspend_reason="需要滑块验证",
        task_id="sus_del_1",
    )
    app1.state.proc_manager.stop_event.set()
    app1.state.task_state.set("waiting_verification", "等待验证")
    c1 = TestClient(app1)
    r_del = c1.delete("/api/tasks/suspended", headers=HDR)
    assert r_del.status_code == 200
    assert r_del.json()["ok"] is True
    assert r_del.json()["cleared_count"] == 1
    assert r_del.json()["suspended_task"] is None
    assert not sus_file.exists()
    assert not app1.state.proc_manager.stop_event.is_set()
    assert app1.state.task_state.to_dict()["status"] == "idle"

    # Simulated restart sees empty state
    app1_restart = create_app(runtime_paths=build_runtime_paths(user_data_dir=ud))
    c1r = TestClient(app1_restart)
    assert c1r.get("/api/tasks/suspended").json()["suspended_task"] is None
    assert c1r.get("/api/system/status").json()["suspended_task"] is None

    # Test POST /api/tasks/suspended/clear
    app1_restart.state.suspended_store.save(
        task_kind="single_capture",
        platform="youtube",
        payload={"url": "https://www.youtube.com/watch?v=abcdefghijk", "domain": "coding_ai"},
        suspend_reason="Sign in to confirm you're not a bot",
        task_id="sus_clr_2",
    )
    app1_restart.state.proc_manager.stop_event.set()
    app1_restart.state.task_state.set("waiting_verification", "等待验证")
    r_clr = c1r.post("/api/tasks/suspended/clear", headers=HDR)
    assert r_clr.status_code == 200
    assert r_clr.json()["ok"] is True
    assert r_clr.json()["cleared_count"] == 1
    assert not sus_file.exists()
    assert not app1_restart.state.proc_manager.stop_event.is_set()
    assert app1_restart.state.task_state.to_dict()["status"] == "idle"


def test_resume_clears_residual_stop_event_and_heals_corrupt_context(tmp_path: Path) -> None:
    sample_jpg = tmp_path / "ok.jpg"
    from PIL import Image

    Image.new("RGB", (32, 32), color=(40, 120, 200)).save(sample_jpg, format="JPEG")
    jpg_bytes = sample_jpg.read_bytes()

    class _ResumeTransport:
        def resolve_single(self, canonical_url: str, *, domain: str, creator_slug: str):
            from corpus_factory.models import WorkMetadata

            return WorkMetadata(
                platform="douyin",
                item_id="7411111111111111111",
                domain=domain,
                creator_slug=creator_slug,
                work_type="image",
                canonical_url=canonical_url,
                publish_date="20260701",
                image_urls=["https://fresh.example.test/1.jpg"],
            )

    def _http(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=jpg_bytes)

    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    app = create_app(
        runtime_paths=paths,
        douyin_transport=_ResumeTransport(),
        douyin_http_transport=httpx.MockTransport(_http),
    )
    c = TestClient(app)
    sus_file = paths.tmp_dir / "suspended_task.json"

    # Case A: Valid suspended task + residual stop_event set -> resume clears stop_event and succeeds
    app.state.suspended_store.save(
        task_kind="single_capture",
        platform="douyin",
        payload={"url": "https://www.douyin.com/note/7411111111111111111", "domain": "tutorial_skills"},
        suspend_reason="需要滑块验证",
        cursor={"canonical_url": "https://www.douyin.com/note/7411111111111111111"},
        task_id="sus_resume_ok",
    )
    app.state.proc_manager.stop_event.set()
    r_ok = c.post("/api/tasks/resume", headers=HDR, json={"task_id": "sus_resume_ok"})
    assert r_ok.status_code == 200
    assert not app.state.proc_manager.stop_event.is_set()
    assert not sus_file.exists()
    assert r_ok.json()["suspended_task"] is None

    # Case B1: Corrupt JSON file
    sus_file.parent.mkdir(parents=True, exist_ok=True)
    sus_file.write_text("{corrupt json", encoding="utf-8")
    r_corrupt = c.post("/api/tasks/resume", headers=HDR)
    assert r_corrupt.status_code == 400
    assert r_corrupt.json()["code"] == "SUSPENDED_CONTEXT_INVALID"
    assert not sus_file.exists()
    assert app.state.task_state.to_dict()["status"] == "idle"

    # Case B2: Missing URL payload
    app.state.suspended_store.save(
        task_kind="single_capture",
        platform="douyin",
        payload={},
        suspend_reason="需要滑块验证",
        task_id="sus_missing_url",
    )
    r_missing = c.post("/api/tasks/resume", headers=HDR, json={"task_id": "sus_missing_url"})
    assert r_missing.status_code == 400
    assert r_missing.json()["code"] == "SUSPENDED_CONTEXT_INVALID"
    assert not sus_file.exists()

    # Case B3: Legacy fake suspended record from stopped task
    app.state.suspended_store.save(
        task_kind="creator_harvest",
        platform="douyin",
        payload={"url": "https://www.douyin.com/user/MS4wLjAB_old", "domain": "tutorial_skills"},
        suspend_reason="任务已被用户停止。",
        cursor={"stop_reason": "stopped"},
        task_id="sus_legacy_stop",
    )
    r_legacy = c.post("/api/tasks/resume", headers=HDR, json={"task_id": "sus_legacy_stop"})
    assert r_legacy.status_code == 400
    assert r_legacy.json()["code"] == "SUSPENDED_CONTEXT_INVALID"
    assert not sus_file.exists()
    assert app.state.task_state.to_dict()["status"] == "idle"


def test_platform_routed_verification_douyin_target_url_and_youtube_no_douyin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    app = create_app(runtime_paths=paths)
    c = TestClient(app)

    dy_calls: list[str] = []

    def _fake_dy_verify(self: DouyinAdapter, *, target_url: str = "https://www.douyin.com/"):
        dy_calls.append(target_url)
        return {
            "started": True,
            "platform": "douyin",
            "profile_isolated": True,
            "target_url": target_url,
            "message": "如页面出现滑块或登录弹窗，请完成操作后再点继续（或刷新登录状态）。",
        }

    monkeypatch.setattr(DouyinAdapter, "start_manual_verification", _fake_dy_verify)

    # 1. Douyin creator target URL
    creator_url = "https://www.douyin.com/user/MS4wLjAB_target_creator"
    app.state.suspended_store.save(
        task_kind="creator_harvest",
        platform="douyin",
        payload={"url": creator_url, "domain": "coding_ai"},
        suspend_reason="检测到滑块",
        cursor={"creator_url": creator_url, "canonical_url": creator_url},
        task_id="sus_dy_creator",
    )
    rv1 = c.post("/api/adapters/douyin/verify", headers=HDR, json={"task_id": "sus_dy_creator"})
    assert rv1.status_code == 200
    assert rv1.json()["target_url"] == creator_url
    assert dy_calls[-1] == creator_url
    assert "滑块" in rv1.json()["message"] and "继续" in rv1.json()["message"]

    # 2. Douyin single video target URL
    video_url = "https://www.douyin.com/video/7499999999999999999"
    app.state.suspended_store.save(
        task_kind="single_capture",
        platform="douyin",
        payload={"url": video_url, "domain": "coding_ai"},
        suspend_reason="检测到滑块",
        cursor={"canonical_url": video_url},
        task_id="sus_dy_video",
    )
    rv2 = c.post("/api/adapters/douyin/verify", headers=HDR, json={"task_id": "sus_dy_video"})
    assert rv2.status_code == 200
    assert rv2.json()["target_url"] == video_url
    assert dy_calls[-1] == video_url

    # 3. YouTube bot check raises VerificationRequiredError -> verify MUST NOT invoke Douyin
    fake_pm = SimpleNamespace(
        run_managed=lambda cmd, timeout=180.0: subprocess.CompletedProcess(
            cmd,
            1,
            stdout="",
            stderr="ERROR: [youtube] abcdefghijk: Sign in to confirm you're not a bot",
        )
    )
    monkeypatch.setattr(
        "corpus_factory.adapters.youtube.adapter.resolve_binary",
        lambda *_a, **_kw: tmp_path / "yt-dlp.exe",
    )
    yt = YouTubeAdapter(proc_manager=fake_pm)
    with pytest.raises(VerificationRequiredError):
        yt._run_ytdlp_json(["-J", "https://www.youtube.com/watch?v=abcdefghijk"])

    dy_calls.clear()
    yt_ver = c.post("/api/adapters/youtube/verify", headers=HDR, json={})
    assert yt_ver.status_code == 200
    assert yt_ver.json()["platform"] == "youtube"
    assert yt_ver.json()["action"] == "open_youtube_modal"
    assert yt_ver.json()["started"] is False
    assert dy_calls == []


def test_windows_browser_launch_options_exclude_no_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    win_opts = build_browser_launch_options(platform_name="win32")
    assert win_opts["chromium_sandbox"] is True
    assert "--no-sandbox" not in win_opts["args"]
    assert "--disable-setuid-sandbox" not in win_opts["args"]
    assert "--no-sandbox" in win_opts["ignore_default_args"]
    assert "--disable-setuid-sandbox" in win_opts["ignore_default_args"]

    # Non-Windows desktop (Linux non-root non-container / macOS) also keeps sandbox enabled
    linux_desk = build_browser_launch_options(platform_name="linux", is_root=False, in_container=False)
    assert linux_desk["chromium_sandbox"] is True
    assert "--no-sandbox" not in linux_desk["args"]

    mac_opts = build_browser_launch_options(platform_name="darwin", is_root=False, in_container=False)
    assert mac_opts["chromium_sandbox"] is True
    assert "--no-sandbox" not in mac_opts["args"]

    # Only Linux root / container attaches --no-sandbox
    linux_root = build_browser_launch_options(platform_name="linux", is_root=True, in_container=False)
    assert linux_root["chromium_sandbox"] is False
    assert "--no-sandbox" in linux_root["args"]
    assert "--disable-setuid-sandbox" in linux_root["args"]

    linux_ctr = build_browser_launch_options(platform_name="linux", is_root=False, in_container=True)
    assert linux_ctr["chromium_sandbox"] is False
    assert "--no-sandbox" in linux_ctr["args"]

    # Verify DouyinAdapter._launch_persistent_context forwards win32 options
    captured_kwargs: dict[str, Any] = {}

    class _FakeCtx:
        def add_init_script(self, _script: str) -> None:
            pass

    class _FakeChromium:
        def launch_persistent_context(self, **kwargs: Any) -> _FakeCtx:
            captured_kwargs.update(kwargs)
            return _FakeCtx()

    fake_pw = SimpleNamespace(chromium=_FakeChromium())
    monkeypatch.setattr("corpus_factory.adapters.douyin.adapter.sys.platform", "win32")
    ad = DouyinAdapter(profile_dir=tmp_path / "profile", channels=["msedge"])
    _ctx, ch = ad._launch_persistent_context(fake_pw)
    assert ch == "msedge"
    assert captured_kwargs["chromium_sandbox"] is True
    assert "--no-sandbox" not in captured_kwargs["args"]
    assert "--disable-setuid-sandbox" not in captured_kwargs["args"]
    assert "--no-sandbox" in captured_kwargs["ignore_default_args"]
    assert "--disable-setuid-sandbox" in captured_kwargs["ignore_default_args"]
