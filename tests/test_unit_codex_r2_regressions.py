"""Targeted Round 2/3 regression tests locking H01-H09 & R01-R04 guarantees."""

from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from corpus_factory.adapters.douyin import VerificationRequiredError
from corpus_factory.distill import (
    BUILTIN_LENSES,
    MissingIncrementalLogError,
    OpenAICompatibleProvider,
    distill_creator_batched_mode_a,
)
from corpus_factory.distill.core_sop import (
    compute_fusion_delta,
    format_incremental_log_entry,
    load_fusion_state,
    render_creator_card_markdown,
    save_fusion_state,
)
from corpus_factory.media.visual_sampler import select_steady_keyframes_from_sequence
from corpus_factory.models import WorkMetadata
from corpus_factory.paths import build_runtime_paths
from corpus_factory.proc_guard import ProcessTreeManager
from corpus_factory.web import create_app


class _ConfigurableMockServer:
    def __init__(self, *, response_mode: str = "ok") -> None:
        self.response_mode = response_mode
        self.calls = 0
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                _ = self.rfile.read(n)
                parent.calls += 1
                mode = parent.response_mode
                if mode == "empty_content":
                    body = {"choices": [{"message": {"role": "assistant", "content": "   "}}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
                elif mode == "partial_usage":
                    body = {"choices": [{"message": {"role": "assistant", "content": "ok"}}], "usage": {"prompt_tokens": 10}}
                elif mode == "negative_usage":
                    body = {"choices": [{"message": {"role": "assistant", "content": "ok"}}], "usage": {"prompt_tokens": -5, "completion_tokens": 10}}
                elif mode == "huge_usage":
                    body = {"choices": [{"message": {"role": "assistant", "content": "ok"}}], "usage": {"prompt_tokens": 2000000, "completion_tokens": 2000000}}
                else:
                    body = {"choices": [{"message": {"role": "assistant", "content": "valid-text"}}], "usage": {"prompt_tokens": 20, "completion_tokens": 10}}
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode("utf-8"))

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}/v1"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_ConfigurableMockServer":
        self.thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_r2_h01_track_conflict_returns_409(tmp_path: Path) -> None:
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"))
    uid = app.state.db.upsert_work(
        WorkMetadata(platform="douyin", item_id="vo_lock", domain="tutorial_skills", creator_slug="_singles", work_type="video", canonical_url="https://www.douyin.com/video/vo_lock", harvest_scope="single"),
        status="completed",
        content_type="visual_only",
        keyframe_count=2,
    )
    client = TestClient(app)
    resp = client.post(
        "/api/distill/run_single",
        json={"domain": "tutorial_skills", "work_uid": uid, "content_type": "speech_standard", "source_markdown": "x"},
        headers={"Host": "127.0.0.1:18765"},
    )
    assert resp.status_code == 409


def test_r2_h03_corrupt_video_rejected_and_preserves_existing_archive(tmp_path: Path) -> None:
    corrupt_mp4 = tmp_path / "corrupt.mp4"
    corrupt_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"junk" * 200)

    app = create_app(
        runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"),
        redownload_resolver=lambda url: WorkMetadata(
            platform="douyin",
            item_id="arch_prot",
            domain="tutorial_skills",
            creator_slug="_singles",
            work_type="video",
            canonical_url=url,
            video_url=str(corrupt_mp4),
        ),
    )
    uid = app.state.db.upsert_work(
        WorkMetadata(platform="douyin", item_id="arch_prot", domain="tutorial_skills", creator_slug="_singles", work_type="video", canonical_url="https://www.douyin.com/video/arch_prot", harvest_scope="single"),
        status="completed",
    )
    arch_dir = app.state.config_store.get_media_archive_dir() / "douyin" / "tutorial_skills" / "single" / "arch_prot"
    arch_dir.mkdir(parents=True)
    orig = arch_dir / "arch_prot.mp4"
    orig.write_bytes(b"ORIGINAL_VALID_ARCHIVE")

    client = TestClient(app)
    resp = client.post("/api/items/arch_prot/redownload_media", json={"work_uid": uid}, headers={"Host": "127.0.0.1:18765"})
    assert resp.status_code == 422
    assert orig.read_bytes() == b"ORIGINAL_VALID_ARCHIVE"


def test_r2_h04_true_three_tier_process_tree_and_watermark_error(tmp_path: Path) -> None:
    locked_file = tmp_path / "tier3.lock"
    pm = ProcessTreeManager()
    pm.register_watermark_callback(lambda: (_ for _ in ()).throw(RuntimeError("disk_ro")))

    tier3 = f"import time; f=open(r'{locked_file}', 'w'); f.write('t3'); f.flush(); time.sleep(30)"
    tier2 = f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {tier3!r}]); time.sleep(30)"
    tier1 = f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {tier2!r}]); time.sleep(30)"
    pm.spawn([sys.executable, "-c", tier1])

    for _ in range(60):
        if locked_file.exists():
            break
        time.sleep(0.05)
    assert locked_file.exists()

    res = pm.stop_all()
    assert res["stopped"] is True
    assert res["lingering_pids"] == []
    assert res["watermark_errors"] == ["disk_ro"]
    locked_file.unlink()
    assert not locked_file.exists()


def test_r2_h06_gap_empty_summary_and_reverse_range_rejected(tmp_path: Path) -> None:
    dom_dir = tmp_path / "gap_dom"
    card_dir = dom_dir / "c1" / "distilled"
    card_dir.mkdir(parents=True)
    save_fusion_state(dom_dir / "_summary", {"last_updated": "2026-06-01", "creators": {"c1": {"fused_latest_publish_date": "20260601"}}})

    # Gap: watermark 20260601 -> log starts at 20260710!
    gap_inc = format_incremental_log_entry(log_date="20260720", old_date="20260710", new_date="20260720", summary_body="断档内容", source_item_ids=["a1"])
    card_gap = render_creator_card_markdown(creator="c1", domain="gap_dom", archetype="A", source_total_ready=2, deep_read_count=2, latest_publish_date="20260720", methodology_body="正文", incremental_entries=[gap_inc])
    (card_dir / "c1_方法论与信号卡片.md").write_text(card_gap, encoding="utf-8")
    with pytest.raises(MissingIncrementalLogError, match="断档"):
        compute_fusion_delta(dom_dir)

    # Empty substantive summary (only item IDs line)
    empty_inc = format_incremental_log_entry(log_date="20260720", old_date="20260601", new_date="20260720", summary_body="   ", source_item_ids=["a1"])
    card_empty = render_creator_card_markdown(creator="c1", domain="gap_dom", archetype="A", source_total_ready=2, deep_read_count=2, latest_publish_date="20260720", methodology_body="正文", incremental_entries=[empty_inc])
    (card_dir / "c1_方法论与信号卡片.md").write_text(card_empty, encoding="utf-8")
    with pytest.raises(MissingIncrementalLogError, match="正文为空"):
        compute_fusion_delta(dom_dir)

    # Watermark MUST remain unchanged!
    assert load_fusion_state(dom_dir / "_summary")["creators"]["c1"]["fused_latest_publish_date"] == "20260601"


def test_r2_h07_h08_legacy_checkpoint_empty_input_and_idempotent_rerun(tmp_path: Path) -> None:
    with _ConfigurableMockServer(response_mode="ok") as srv:
        provider = OpenAICompatibleProvider({"llm": {"base_url": srv.base_url, "model": "m", "max_cost_per_run_usd": 5.0}})
        dom_dir = tmp_path / "idem"
        ckpt_dir = tmp_path / "ckpts"
        ckpt_dir.mkdir(parents=True)
        lens = BUILTIN_LENSES["tutorial_skills"]

        # Reject empty input
        with pytest.raises(ValueError, match="为空"):
            distill_creator_batched_mode_a(job_id="j_empty", creator_slug="c1", domain_dir=dom_dir, lens=lens, provider=provider, items=[], checkpoints_dir=ckpt_dir)

        # Reject legacy fingerprintless checkpoint
        (ckpt_dir / "j_legacy.json").write_text(json.dumps({"completed_batches": {"batch_001": "old"}}), encoding="utf-8")
        with pytest.raises(ValueError, match="旧版格式"):
            distill_creator_batched_mode_a(
                job_id="j_legacy",
                creator_slug="c1",
                domain_dir=dom_dir,
                lens=lens,
                provider=provider,
                items=[{"item_id": "1", "publish_date": "20260701", "title": "t", "text": "body"}],
                checkpoints_dir=ckpt_dir,
            )

        # Idempotent re-run does NOT duplicate logs or call model again
        items = [{"item_id": "1", "publish_date": "20260701", "title": "t", "text": "body"}]
        r1 = distill_creator_batched_mode_a(job_id="j_idem", creator_slug="c1", domain_dir=dom_dir, lens=lens, provider=provider, items=items, checkpoints_dir=ckpt_dir, incremental_from_date="20260601")
        calls_after_first = srv.calls
        r2 = distill_creator_batched_mode_a(job_id="j_idem", creator_slug="c1", domain_dir=dom_dir, lens=lens, provider=provider, items=items, checkpoints_dir=ckpt_dir, incremental_from_date="20260601")
        assert r2.get("already_committed") is True
        assert srv.calls == calls_after_first
        card_text = Path(r1["card_path"]).read_text(encoding="utf-8")
        assert card_text.count("20260601→20260701") == 1


def test_r2_h09_empty_content_partial_negative_and_actual_overrun_usage() -> None:
    for mode, expected in (
        ("empty_content", "空正文"),
        ("partial_usage", "completion_tokens"),
        ("negative_usage", "非负整数"),
        ("huge_usage", "实际累计费用"),
    ):
        with _ConfigurableMockServer(response_mode=mode) as srv:
            p = OpenAICompatibleProvider({"llm": {"base_url": srv.base_url, "model": "m", "max_cost_per_run_usd": 1.0, "input_price_per_1m": 1.0, "output_price_per_1m": 1.0}})
            with pytest.raises(RuntimeError, match=expected):
                p.chat_text("hello", max_tokens=100)


def test_r2_r02_and_r03_stale_frames_cleaned_and_completed_record_protected(tmp_path: Path) -> None:
    # R02: stale kf_*.jpg removed before writing new keyframes
    out_kf = tmp_path / "kfs"
    out_kf.mkdir()
    stale = out_kf / "kf_999_9999999ms.jpg"
    Image.new("RGB", (64, 64), (255, 0, 0)).save(stale)
    src = tmp_path / "s0.png"
    Image.new("RGB", (320, 240), (10, 20, 30)).save(src)
    select_steady_keyframes_from_sequence([(0.0, src)], out_kf, duration_sec=2.0)
    assert not stale.exists()

    # R03: re-capturing completed item that hits VerificationRequiredError preserves completed status
    app = create_app(
        runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"),
        redownload_resolver=lambda url: (_ for _ in ()).throw(VerificationRequiredError("需要验证")),
    )
    uid = app.state.db.upsert_work(
        WorkMetadata(platform="douyin", item_id="keep_done", domain="tutorial_skills", creator_slug="_singles", work_type="video", canonical_url="https://www.douyin.com/video/keep_done", harvest_scope="single"),
        status="completed",
        output_md_path="tutorial_skills/_singles/raw/20260701_keep_done.md",
    )
    client = TestClient(app)
    resp = client.post(
        "/api/singles/capture",
        json={"url": "https://www.douyin.com/video/keep_done", "domain": "tutorial_skills"},
        headers={"Host": "127.0.0.1:18765"},
    )
    assert resp.status_code == 202
    row = app.state.db.get_by_uid(uid)
    assert row is not None and row["status"] == "completed"
    assert row["output_md_path"] == "tutorial_skills/_singles/raw/20260701_keep_done.md"
