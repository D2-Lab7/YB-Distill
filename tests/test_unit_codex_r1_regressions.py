"""Targeted deterministic regression tests closing Codex R1 findings (H01-H09, M01-M12)."""

from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from corpus_factory.adapters.douyin import VerificationRequiredError
from corpus_factory.distill import (
    BUILTIN_LENSES,
    MissingIncrementalLogError,
    OpenAICompatibleProvider,
    distill_creator_batched_mode_a,
    run_incremental_fusion_mode_a,
)
from corpus_factory.distill.core_sop import (
    compute_fusion_delta,
    format_incremental_log_entry,
    load_fusion_state,
    render_creator_card_markdown,
    save_fusion_state,
)
from corpus_factory.library import write_raw_markdown_and_index
from corpus_factory.media import process_work_four_tracks, resolve_frame_budget, should_route_visual_only
from corpus_factory.media.ocr_engine import OcrUnavailableError, run_ocr_on_images
from corpus_factory.media.whisper_engine import estimate_energy_vad_ratio
from corpus_factory.models import SubtitleSegment, WorkMetadata
from corpus_factory.paths import build_runtime_paths
from corpus_factory.proc_guard import ProcessTreeManager, check_all_target_volumes
from corpus_factory.web import create_app
from fixtures_media import make_synthetic_demo_video


class _MiniMockVLM:
    def __init__(self, *, omit_usage: bool = False) -> None:
        self.received_image_counts: list[int] = []
        self.omit_usage = omit_usage
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                img_count = 0
                for msg in body.get("messages") or []:
                    if isinstance(msg.get("content"), list):
                        img_count += sum(1 for p in msg["content"] if p.get("type") == "image_url")
                parent.received_image_counts.append(img_count)
                payload: dict[str, Any] = {
                    "choices": [{"message": {"role": "assistant", "content": "ok-response"}}],
                }
                if not parent.omit_usage:
                    payload["usage"] = {"prompt_tokens": 50, "completion_tokens": 25}
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode("utf-8"))

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}/v1"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_MiniMockVLM":
        self.thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_h01_web_run_single_loads_real_keyframes_for_vlm_and_rejects_missing_frames(tmp_path: Path) -> None:
    with _MiniMockVLM() as srv:
        paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
        app = create_app(runtime_paths=paths)
        app.state.config_store.update(
            {
                "llm": {"base_url": srv.base_url, "model": "t", "max_cost_per_run_usd": 5.0},
                "vlm": {"enabled": True, "base_url": srv.base_url, "model": "v"},
            }
        )
        lib_dir = app.state.config_store.get_corpus_library_dir()
        w = WorkMetadata(
            platform="douyin",
            item_id="vo_web_1",
            domain="tutorial_skills",
            creator_slug="_singles",
            work_type="video",
            canonical_url="https://www.douyin.com/video/vo_web_1",
            harvest_scope="single",
        )
        uid = app.state.db.upsert_work(w, status="completed", content_type="visual_only", keyframe_count=2)
        client = TestClient(app)

        # Missing keyframes on disk -> MUST return HTTP 422 even when VLM enabled!
        bad_resp = client.post(
            "/api/distill/run_single",
            json={"domain": "tutorial_skills", "work_uid": uid, "content_type": "visual_only", "source_markdown": "x"},
            headers={"Host": "127.0.0.1:18765"},
        )
        assert bad_resp.status_code == 422

        # Seed real keyframes on disk -> Mock VLM MUST actually receive image_url contact sheet!
        kf_dir = lib_dir / "tutorial_skills" / "_singles" / "keyframes" / "vo_web_1"
        kf_dir.mkdir(parents=True)
        Image.new("RGB", (320, 180), (30, 64, 175)).save(kf_dir / "kf_001_0000000ms.jpg")
        Image.new("RGB", (320, 180), (16, 185, 129)).save(kf_dir / "kf_002_0003250ms.jpg")
        ok_resp = client.post(
            "/api/distill/run_single",
            json={"domain": "tutorial_skills", "work_uid": uid, "content_type": "visual_only", "source_markdown": "x"},
            headers={"Host": "127.0.0.1:18765"},
        )
        assert ok_resp.status_code == 200
        data = ok_resp.json()
        assert data["used_vision"] is True
        assert srv.received_image_counts[-1] == 1


def test_h02_capture_single_runs_resolver_or_suspends_for_verification(tmp_path: Path) -> None:
    sample_mp4 = tmp_path / "online.mp4"
    make_synthetic_demo_video(sample_mp4, duration_sec=4, popup_at_sec=2.0)

    def ok_resolver(url: str) -> WorkMetadata:
        return WorkMetadata(
            platform="douyin",
            item_id="7455555555555555555",
            domain="tutorial_skills",
            creator_slug="_singles",
            work_type="video",
            canonical_url=url,
            video_url=str(sample_mp4),
            subtitles=[SubtitleSegment(0.1, 1.5, "Online resolved subtitle")],
            title="在线解析测试",
        )

    app_ok = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud1"), redownload_resolver=ok_resolver)
    c1 = TestClient(app_ok)
    r1 = c1.post(
        "/api/singles/capture",
        json={"url": "https://www.douyin.com/video/7455555555555555555", "domain": "tutorial_skills", "visual_demo": True},
        headers={"Host": "127.0.0.1:18765"},
    )
    assert r1.status_code == 200
    assert r1.json()["status"] == "completed"
    assert r1.json()["output_md_path"].endswith(".md")

    def verify_resolver(url: str) -> WorkMetadata:
        raise VerificationRequiredError("需要人工滑块验证")

    app_v = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud2"), redownload_resolver=verify_resolver)
    c2 = TestClient(app_v)
    r2 = c2.post(
        "/api/singles/capture",
        json={"url": "https://www.douyin.com/video/7466666666666666666", "domain": "tutorial_skills"},
        headers={"Host": "127.0.0.1:18765"},
    )
    assert r2.status_code == 202
    assert r2.json()["status"] == "waiting_verification"


def test_h03_redownload_refuses_fake_archive_when_no_media_file(tmp_path: Path) -> None:
    def empty_resolver(url: str) -> WorkMetadata:
        return WorkMetadata(
            platform="douyin",
            item_id="7433333333333333333",
            domain="tutorial_skills",
            creator_slug="_singles",
            work_type="video",
            canonical_url=url,
            video_url="",
        )

    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"), redownload_resolver=empty_resolver)
    uid = app.state.db.upsert_work(
        WorkMetadata(
            platform="douyin",
            item_id="7433333333333333333",
            domain="tutorial_skills",
            creator_slug="_singles",
            work_type="video",
            canonical_url="https://www.douyin.com/video/7433333333333333333",
            harvest_scope="single",
        ),
        status="completed",
    )
    client = TestClient(app)
    resp = client.post(
        "/api/items/7433333333333333333/redownload_media",
        json={"work_uid": uid},
        headers={"Host": "127.0.0.1:18765"},
    )
    assert resp.status_code == 422
    assert resp.json()["media_retained"] is False
    row = app.state.db.get_by_uid(uid)
    assert row is not None and row["media_retained"] == 0


def test_h04_windows_multilevel_process_tree_kill_and_watermark(tmp_path: Path) -> None:
    locked_file = tmp_path / "grandchild.lock"
    pm = ProcessTreeManager()
    wm_flag = {"saved": False}
    pm.register_watermark_callback(lambda: wm_flag.__setitem__("saved", True))

    grandchild_code = (
        f"import time; f=open(r'{locked_file}', 'w'); f.write('lock'); f.flush(); time.sleep(30)"
    )
    parent_code = (
        f"import subprocess, sys, time; "
        f"p=subprocess.Popen([sys.executable, '-c', {grandchild_code!r}]); "
        f"time.sleep(30)"
    )
    proc = pm.spawn([sys.executable, "-c", parent_code])
    for _ in range(40):
        if locked_file.exists():
            break
        time.sleep(0.05)
    assert locked_file.exists()
    res = pm.stop_all()
    assert res["stopped"] is True
    assert res["lingering_pids"] == []
    assert res["watermark_saved"] is True
    assert wm_flag["saved"] is True
    assert proc.pid in res["killed_pids"]
    # Grandchild file handle MUST be released immediately (zero WinError 32!)
    locked_file.unlink()
    assert not locked_file.exists()


def test_h05_cross_domain_same_item_id_strict_work_uid_isolation(tmp_path: Path) -> None:
    sample_mp4 = tmp_path / "iso.mp4"
    make_synthetic_demo_video(sample_mp4, duration_sec=3, popup_at_sec=1.5)

    def resolver(url: str) -> WorkMetadata:
        return WorkMetadata(
            platform="douyin",
            item_id="shared_item_99",
            domain="d1",
            creator_slug="_singles",
            work_type="video",
            canonical_url=url,
            video_url=str(sample_mp4),
        )

    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"), redownload_resolver=resolver)
    uid1 = app.state.db.upsert_work(
        WorkMetadata(platform="douyin", item_id="shared_item_99", domain="d1", creator_slug="_singles", work_type="video", canonical_url="https://www.douyin.com/video/shared_item_99", harvest_scope="single"),
        status="completed",
    )
    uid2 = app.state.db.upsert_work(
        WorkMetadata(platform="douyin", item_id="shared_item_99", domain="d2", creator_slug="_singles", work_type="video", canonical_url="https://www.douyin.com/video/shared_item_99", harvest_scope="single"),
        status="completed",
    )
    client = TestClient(app)

    # Ambiguous bare item_id MUST return 409
    r_amb = client.post("/api/items/shared_item_99/redownload_media", headers={"Host": "127.0.0.1:18765"})
    assert r_amb.status_code == 409

    # Exact work_uid updates ONLY d1; d2 remains untouched
    r_ok = client.post("/api/items/shared_item_99/redownload_media", json={"work_uid": uid1}, headers={"Host": "127.0.0.1:18765"})
    assert r_ok.status_code == 200
    assert app.state.db.get_by_uid(uid1)["media_retained"] == 1
    assert app.state.db.get_by_uid(uid2)["media_retained"] == 0


def test_h06_incomplete_incremental_log_fails_loud_and_keeps_watermark(tmp_path: Path) -> None:
    dom_dir = tmp_path / "research"
    card_dir = dom_dir / "carol" / "distilled"
    card_dir.mkdir(parents=True)
    save_fusion_state(dom_dir / "_summary", {"last_updated": "2026-06-01", "creators": {"carol": {"fused_latest_publish_date": "20260601"}}})
    # Log only covers up to 20260615 while card latest_publish_date is 20260720!
    partial_inc = format_incremental_log_entry(
        log_date="20260615",
        old_date="20260601",
        new_date="20260615",
        summary_body="仅部分更新",
        source_item_ids=["x1"],
    )
    card_md = render_creator_card_markdown(
        creator="carol",
        domain="research",
        archetype="A",
        source_total_ready=4,
        deep_read_count=4,
        latest_publish_date="20260720",
        methodology_body="正文",
        incremental_entries=[partial_inc],
    )
    (card_dir / "carol_方法论与信号卡片.md").write_text(card_md, encoding="utf-8")
    with pytest.raises(MissingIncrementalLogError, match="覆盖不完整"):
        compute_fusion_delta(dom_dir, fusion_mode="incremental")
    assert load_fusion_state(dom_dir / "_summary")["creators"]["carol"]["fused_latest_publish_date"] == "20260601"


def test_h07_incremental_card_preserves_history_and_fusion_uses_unique_files(tmp_path: Path) -> None:
    with _MiniMockVLM() as srv:
        provider = OpenAICompatibleProvider({"llm": {"base_url": srv.base_url, "model": "m", "max_cost_per_run_usd": 5.0}})
        dom_dir = tmp_path / "dom"
        lens = BUILTIN_LENSES["tutorial_skills"]
        # First run
        distill_creator_batched_mode_a(
            job_id="j1",
            creator_slug="dave",
            domain_dir=dom_dir,
            lens=lens,
            provider=provider,
            items=[{"item_id": "1", "publish_date": "20260701", "title": "t1", "text": "v1"}],
            checkpoints_dir=tmp_path / "ckpt",
        )
        f1 = run_incremental_fusion_mode_a(domain_dir=dom_dir, lens=lens, provider=provider)
        # Incremental update preserving history
        distill_creator_batched_mode_a(
            job_id="j2",
            creator_slug="dave",
            domain_dir=dom_dir,
            lens=lens,
            provider=provider,
            items=[{"item_id": "2", "publish_date": "20260710", "title": "t2", "text": "v2"}],
            checkpoints_dir=tmp_path / "ckpt",
            incremental_from_date="20260701",
        )
        f2 = run_incremental_fusion_mode_a(domain_dir=dom_dir, lens=lens, provider=provider)
        assert f1["fusion_path"] != f2["fusion_path"]
        assert Path(f1["fusion_path"]).is_file() and Path(f2["fusion_path"]).is_file()
        card_text = (dom_dir / "dave" / "distilled" / "dave_方法论与信号卡片.md").read_text(encoding="utf-8")
        assert "覆盖 publish_date: 20260701→20260710" in card_text


def test_h08_web_batched_checkpoint_rejects_mismatched_inputs(tmp_path: Path) -> None:
    with _MiniMockVLM() as srv:
        app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"))
        app.state.config_store.update({"llm": {"base_url": srv.base_url, "model": "m", "max_cost_per_run_usd": 5.0}})
        client = TestClient(app)
        items_a = [{"item_id": "a1", "publish_date": "20260701", "title": "t1", "text": "alpha"}]
        items_b = [{"item_id": "b1", "publish_date": "20260701", "title": "t1", "text": "bravo-changed"}]
        r1 = client.post(
            "/api/distill/run_batched",
            json={"domain": "tutorial_skills", "creator_slug": "eve", "job_id": "same_job", "items": items_a},
            headers={"Host": "127.0.0.1:18765"},
        )
        assert r1.status_code == 200
        r2 = client.post(
            "/api/distill/run_batched",
            json={"domain": "tutorial_skills", "creator_slug": "eve", "job_id": "same_job", "items": items_b},
            headers={"Host": "127.0.0.1:18765"},
        )
        assert r2.status_code == 400
        assert "checkpoint" in r2.json()["error"].lower()


def test_h09_zero_budget_and_missing_usage_fail_loud() -> None:
    with _MiniMockVLM(omit_usage=True) as srv:
        p_zero = OpenAICompatibleProvider({"llm": {"base_url": srv.base_url, "model": "m", "max_cost_per_run_usd": 0.0}})
        assert p_zero.max_cost_usd == 0.0
        with pytest.raises(RuntimeError, match="熔断"):
            p_zero.chat_text("hello", max_tokens=200)

        p_no_usage = OpenAICompatibleProvider({"llm": {"base_url": srv.base_url, "model": "m", "max_cost_per_run_usd": 5.0}})
        with pytest.raises(RuntimeError, match="usage"):
            p_no_usage.chat_text("hello", max_tokens=200)


def test_medium_guards_m01_m03_m04_m07_m08_m11(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # M01: multi-volume disk check
    res_vol = check_all_target_volumes(tmp_path, tmp_path / "sub", min_free_gb=0.01)
    assert res_vol["free_gb"] > 0.01

    # M03: explicit budget cannot exceed hard cap
    assert resolve_frame_budget(120.0, explicit_budget=999) == 24
    assert resolve_frame_budget(1800.0, explicit_budget=999) == 60

    # M04: steady tone strictly below 0.08 visual_only threshold & hallucination phrase rejected
    sr = 16000
    t = np.arange(sr * 2, dtype=np.float32) / sr
    drone = np.sin(2 * np.pi * 440 * t) * 0.2
    ratio = estimate_energy_vad_ratio(drone, sr)
    assert ratio < 0.08
    assert should_route_visual_only(has_direct_subtitles=False, has_audio_track=True, vad_speech_ratio=0.05, transcript_text="谢谢观看订阅本频道欢迎点赞收藏") is True

    # M07: OCR init failure raises OcrUnavailableError
    import builtins

    real_import = builtins.__import__

    def bad_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "rapidocr_onnxruntime":
            raise ImportError("mock missing ocr")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", bad_import)
    with pytest.raises(OcrUnavailableError):
        run_ocr_on_images([tmp_path / "x.jpg"])
    monkeypatch.setattr(builtins, "__import__", real_import)

    # M08: empty image carousel rejected fail-loud
    with pytest.raises(ValueError, match="不包含任何有效图片"):
        process_work_four_tracks(
            WorkMetadata(platform="douyin", item_id="empty_img", domain="d", creator_slug="_singles", work_type="image", canonical_url="https://www.douyin.com/note/empty_img"),
            raw_dir=tmp_path / "raw",
            keyframes_dir=tmp_path / "kf",
            images_dir=tmp_path / "imgs",
            media_archive_dir=tmp_path / "arch",
            tmp_dir=tmp_path / "tmp",
            image_paths=[],
        )

    # M11: Chinese filename .docx export uses RFC 5987 UTF-8 Content-Disposition
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud_docx"))
    lib_dir = app.state.config_store.get_corpus_library_dir()
    cn_md = lib_dir / "tutorial_skills" / "中文卡片_测试.md"
    cn_md.parent.mkdir(parents=True, exist_ok=True)
    cn_md.write_text("# 中文标题\n\n正文内容\n", encoding="utf-8")
    client = TestClient(app)
    resp = client.get("/api/library/export_docx", params={"doc": "tutorial_skills/中文卡片_测试.md"})
    assert resp.status_code == 200
    assert "filename*=UTF-8''" in resp.headers.get("content-disposition", "")
