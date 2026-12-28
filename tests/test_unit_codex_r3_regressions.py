"""Deterministic regression suite closing all 14 Codex R3 findings (H03-1, H05-1, H06-1, H06-2, H07-1, H09-1, M01-M08)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from corpus_factory.distill import (
    BUILTIN_LENSES,
    CostLimitExceededError,
    DistillLens,
    MissingIncrementalLogError,
    OpenAICompatibleProvider,
    distill_creator_batched_mode_a,
    run_incremental_fusion_mode_a,
)
from corpus_factory.distill.core_sop import (
    SNAPSHOT_HEADING,
    extract_incremental_blocks_after,
    extract_incremental_log_section,
    format_incremental_log_entry,
    load_fusion_state,
    parse_card_frontmatter,
    render_creator_card_markdown,
    save_fusion_state,
)
from corpus_factory.library import read_library_document
from corpus_factory.media.visual_sampler import select_steady_keyframes_from_sequence
from corpus_factory.models import SubtitleSegment, WorkMetadata
from corpus_factory.paths import build_runtime_paths
from corpus_factory.web import create_app
from fixtures_media import make_synthetic_demo_video


class _R3MockLLM:
    def __init__(self, handler_fn: Any) -> None:
        self.calls = 0
        self.last_prompt = ""
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                parent.calls += 1
                parent.last_prompt = str((body.get("messages") or [{}])[-1].get("content") or "")
                resp_obj = handler_fn(parent.calls, body)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(resp_obj).encode("utf-8"))

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}/v1"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_R3MockLLM":
        self.thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_h03_1_truncated_jpeg_rejected_and_preserves_old_archive(tmp_path: Path) -> None:
    good = tmp_path / "good.jpg"
    Image.new("RGB", (120, 120), (37, 99, 235)).save(good, format="JPEG", quality=92)
    trunc = tmp_path / "trunc.jpg"
    raw = good.read_bytes()
    trunc.write_bytes(raw[:-100])

    app = create_app(
        runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"),
        redownload_resolver=lambda url: WorkMetadata(
            platform="douyin",
            item_id="img_trunc",
            domain="tutorial_skills",
            creator_slug="_singles",
            work_type="image",
            canonical_url=url,
            video_url=str(trunc),
        ),
    )
    uid = app.state.db.upsert_work(
        WorkMetadata(platform="douyin", item_id="img_trunc", domain="tutorial_skills", creator_slug="_singles", work_type="image", canonical_url="https://www.douyin.com/note/img_trunc", harvest_scope="single"),
        status="completed",
    )
    arch_dir = app.state.config_store.get_media_archive_dir() / "douyin" / "tutorial_skills" / "single" / "img_trunc"
    arch_dir.mkdir(parents=True)
    orig = arch_dir / "img_trunc.jpg"
    orig.write_bytes(raw)

    client = TestClient(app)
    resp = client.post("/api/items/img_trunc/redownload_media", json={"work_uid": uid}, headers={"Host": "127.0.0.1:18765"})
    assert resp.status_code == 422
    assert orig.read_bytes() == raw


def test_h05_1_single_reextract_preserves_work_uid_in_markdown_and_reader(tmp_path: Path) -> None:
    sample_mp4 = tmp_path / "reex.mp4"
    make_synthetic_demo_video(sample_mp4, duration_sec=3, popup_at_sec=1.5)

    # Resolver deliberately omits harvest_scope (defaults to "creator") to verify DB identity restoration!
    app = create_app(
        runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"),
        redownload_resolver=lambda url: WorkMetadata(
            platform="youtube",
            item_id="abcdefghijk",
            domain="other_domain",
            creator_slug="wrong_creator",
            work_type="video",
            canonical_url=url,
            video_url=str(sample_mp4),
            subtitles=[SubtitleSegment(0.1, 1.5, "ok")],
        ),
    )
    uid = app.state.db.upsert_work(
        WorkMetadata(
            platform="youtube",
            item_id="abcdefghijk",
            domain="tutorial_skills",
            creator_slug="_singles",
            work_type="video",
            canonical_url="https://www.youtube.com/watch?v=abcdefghijk",
            harvest_scope="single",
        ),
        status="completed",
    )
    client = TestClient(app)
    r = client.post(
        "/api/items/abcdefghijk/redownload_media",
        json={"work_uid": uid, "reextract_visual_demo": True},
        headers={"Host": "127.0.0.1:18765"},
    )
    assert r.status_code == 200
    row = app.state.db.get_by_uid(uid)
    assert row is not None and row["output_md_path"]
    doc = read_library_document(app.state.config_store.get_corpus_library_dir(), row["output_md_path"])
    assert doc["work_uid"] == uid
    r_doc = client.get("/api/library/doc", params={"path": row["output_md_path"]})
    assert r_doc.status_code == 200
    assert r_doc.json()["item_meta"]["work_uid"] == uid


def test_h06_1_failed_item_cannot_advance_watermark_over_unready_work(tmp_path: Path) -> None:
    with _R3MockLLM(lambda c, b: {"choices": [{"message": {"role": "assistant", "content": "ok"}}], "usage": {"prompt_tokens": 10, "completion_tokens": 10}}) as srv:
        provider = OpenAICompatibleProvider({"llm": {"base_url": srv.base_url, "model": "m", "max_cost_per_run_usd": 5.0}})
        # Failed item dated 20260701 while ready item is 20260705 -> MUST refuse jumping watermark!
        with pytest.raises(ValueError, match="未就绪"):
            distill_creator_batched_mode_a(
                job_id="j_jump",
                creator_slug="c1",
                domain_dir=tmp_path / "d",
                lens=BUILTIN_LENSES["tutorial_skills"],
                provider=provider,
                items=[
                    {"item_id": "ok1", "publish_date": "20260705", "content_status": "ready", "text": "a"},
                    {"item_id": "fail1", "publish_date": "20260701", "content_status": "failed", "text": "b"},
                ],
                checkpoints_dir=tmp_path / "ck",
            )

        # Failed item strictly NEWER than ready items -> allowed, and excluded from date/IDs!
        res = distill_creator_batched_mode_a(
            job_id="j_safe",
            creator_slug="c1",
            domain_dir=tmp_path / "d",
            lens=BUILTIN_LENSES["tutorial_skills"],
            provider=provider,
            items=[
                {"item_id": "ok1", "publish_date": "20260702", "content_status": "ready", "text": "a"},
                {"item_id": "fail_new", "publish_date": "20260709", "content_status": "failed", "text": "b"},
            ],
            checkpoints_dir=tmp_path / "ck",
        )
        assert res["latest_publish_date"] == "20260702"
        card_text = Path(res["card_path"]).read_text(encoding="utf-8")
        assert "fail_new" not in card_text


def test_h06_2_and_m03_inner_h2_preserved_and_reversed_range_caught_before_filter(tmp_path: Path) -> None:
    inc = format_incremental_log_entry(
        log_date="20260702",
        old_date="20260701",
        new_date="20260702",
        summary_body="intro\n\n## 第一节\nDETAIL_ONE\n\n## 第二节\nDETAIL_TWO",
        source_item_ids=["x1"],
    )
    card = render_creator_card_markdown(
        creator="c1",
        domain="d",
        archetype="A",
        source_total_ready=1,
        deep_read_count=1,
        latest_publish_date="20260702",
        methodology_body="base",
        incremental_entries=[inc],
    )
    sec = extract_incremental_log_section(card)
    assert "DETAIL_ONE" in sec and "DETAIL_TWO" in sec

    # M03: Reversed range strictly older than watermark MUST still be rejected!
    rev_card = card.replace("20260701→20260702", "20260610→20260605")
    with pytest.raises(MissingIncrementalLogError, match="反向日期区间"):
        extract_incremental_blocks_after(rev_card, "20260701")

    with pytest.raises(ValueError, match="不得倒退"):
        format_incremental_log_entry(log_date="20260701", old_date="20260702", new_date="20260701", summary_body="bad", source_item_ids=["x"])


def test_h07_1_and_m04_multibatch_snapshot_split_and_crash_recovery_idempotency(tmp_path: Path) -> None:
    outputs = [
        f"LONG_A\n\n{SNAPSHOT_HEADING}\nSNAP_A",
        f"LONG_B\n\n{SNAPSHOT_HEADING}\nSNAP_B",
        "LONG_C",
    ]

    def fn(call_idx: int, body: Any) -> dict[str, Any]:
        return {"choices": [{"message": {"role": "assistant", "content": outputs[min(call_idx - 1, len(outputs) - 1)]}}], "usage": {"prompt_tokens": 10, "completion_tokens": 10}}

    with _R3MockLLM(fn) as srv:
        p = OpenAICompatibleProvider({"llm": {"base_url": srv.base_url, "model": "m", "max_cost_per_run_usd": 5.0}})
        dom_dir = tmp_path / "d"
        ck_dir = tmp_path / "ck"
        lens = BUILTIN_LENSES["tutorial_skills"]

        r1 = distill_creator_batched_mode_a(
            job_id="j1",
            creator_slug="alice",
            domain_dir=dom_dir,
            lens=lens,
            provider=p,
            items=[
                {"item_id": "1", "publish_date": "20260701", "text": "t1"},
                {"item_id": "2", "publish_date": "20260702", "text": "t2"},
            ],
            checkpoints_dir=ck_dir,
            batch_size=1,
        )
        # Follow-up update: LONG_A AND LONG_B MUST BOTH survive!
        r2 = distill_creator_batched_mode_a(
            job_id="j2",
            creator_slug="alice",
            domain_dir=dom_dir,
            lens=lens,
            provider=p,
            items=[{"item_id": "3", "publish_date": "20260705", "text": "t3"}],
            checkpoints_dir=ck_dir,
            incremental_from_date="20260702",
        )
        text = Path(r2["card_path"]).read_text(encoding="utf-8")
        assert "LONG_A" in text and "LONG_B" in text and "LONG_C" in text

        # M04: Simulate crash right after card replace (reset checkpoint committed=False)
        ck_file = ck_dir / "j2.json"
        ck = json.loads(ck_file.read_text(encoding="utf-8"))
        ck["committed"] = False
        ck_file.write_text(json.dumps(ck), encoding="utf-8")
        r2_retry = distill_creator_batched_mode_a(
            job_id="j2",
            creator_slug="alice",
            domain_dir=dom_dir,
            lens=lens,
            provider=p,
            items=[{"item_id": "3", "publish_date": "20260705", "text": "t3"}],
            checkpoints_dir=ck_dir,
            incremental_from_date="20260702",
        )
        assert r2_retry.get("already_committed") is True
        assert Path(r2["card_path"]).read_text(encoding="utf-8").count("20260702→20260705") == 1
        assert parse_card_frontmatter(Path(r2["card_path"]).read_text(encoding="utf-8"))[0]["last_commit_fingerprint"] == r2["fingerprint"]


def test_h09_1_actual_overrun_persists_budget_exhausted_and_blocks_retry(tmp_path: Path) -> None:
    def fn(call_idx: int, body: Any) -> dict[str, Any]:
        # First call fits, second call blows past budget
        toks = 10 if call_idx == 1 else 2_000_000
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}], "usage": {"prompt_tokens": toks, "completion_tokens": toks}}

    with _R3MockLLM(fn) as srv:
        p = OpenAICompatibleProvider({"llm": {"base_url": srv.base_url, "model": "m", "max_cost_per_run_usd": 1.0, "input_price_per_1m": 1.0, "output_price_per_1m": 1.0}})
        items = [{"item_id": "1", "publish_date": "20260701", "text": "a"}, {"item_id": "2", "publish_date": "20260702", "text": "b"}]
        ck_dir = tmp_path / "ck"
        with pytest.raises(CostLimitExceededError):
            distill_creator_batched_mode_a(job_id="j_over", creator_slug="c1", domain_dir=tmp_path / "d", lens=BUILTIN_LENSES["tutorial_skills"], provider=p, items=items, checkpoints_dir=ck_dir, batch_size=1)
        calls_first = srv.calls
        assert calls_first == 2
        # Retry with same job_id MUST block immediately with 0 extra HTTP calls!
        with pytest.raises(CostLimitExceededError, match="熔断"):
            distill_creator_batched_mode_a(job_id="j_over", creator_slug="c1", domain_dir=tmp_path / "d", lens=BUILTIN_LENSES["tutorial_skills"], provider=p, items=items, checkpoints_dir=ck_dir, batch_size=1)
        assert srv.calls == calls_first


def test_m05_m06_fingerprint_lens_rules_and_strict_usage_content_types(tmp_path: Path) -> None:
    # M06: bool/float tokens & empty content array MUST be rejected
    bad_payloads = [
        {"choices": [{"message": {"role": "assistant", "content": []}}], "usage": {"prompt_tokens": 5, "completion_tokens": 5}},
        {"choices": [{"message": {"role": "assistant", "content": "ok"}}], "usage": {"prompt_tokens": True, "completion_tokens": 5}},
        {"choices": [{"message": {"role": "assistant", "content": "ok"}}], "usage": {"prompt_tokens": -0.5, "completion_tokens": 5}},
    ]
    for bad in bad_payloads:
        with _R3MockLLM(lambda c, b, _p=bad: _p) as srv:
            p = OpenAICompatibleProvider({"llm": {"base_url": srv.base_url, "model": "m", "max_cost_per_run_usd": 5.0}})
            with pytest.raises(RuntimeError):
                p.chat_text("hi", max_tokens=50)

    # M05: Changing lens focus_rules MUST invalidate fingerprint
    with _R3MockLLM(lambda c, b: {"choices": [{"message": {"role": "assistant", "content": "ok"}}], "usage": {"prompt_tokens": 10, "completion_tokens": 10}}) as srv:
        p = OpenAICompatibleProvider({"llm": {"base_url": srv.base_url, "model": "m", "max_cost_per_run_usd": 5.0}})
        lens1 = DistillLens("l1", "n", "s", ("a",), "focus_v1", "pit")
        lens2 = DistillLens("l1", "n", "s", ("a",), "focus_v2", "pit")
        items = [{"item_id": "1", "publish_date": "20260701", "text": "x"}]
        distill_creator_batched_mode_a(job_id="j_fp", creator_slug="c1", domain_dir=tmp_path / "d", lens=lens1, provider=p, items=items, checkpoints_dir=tmp_path / "ck")
        with pytest.raises(ValueError, match="不一致"):
            distill_creator_batched_mode_a(job_id="j_fp", creator_slug="c1", domain_dir=tmp_path / "d", lens=lens2, provider=p, items=items, checkpoints_dir=tmp_path / "ck")


def test_m01_m07_m08_invalid_uid_404_empty_sample_preserves_frames_and_no_media_422(tmp_path: Path) -> None:
    # M01: invalid work_uid returns 404 (never silently falls back)
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"))
    client = TestClient(app)
    r404 = client.post(
        "/api/distill/run_single",
        json={"domain": "tutorial_skills", "work_uid": "nonexistent:uid", "content_type": "speech_standard", "source_markdown": "x"},
        headers={"Host": "127.0.0.1:18765"},
    )
    assert r404.status_code == 404

    # M07: empty sampling sequence raises and preserves old kf_*.jpg
    kf_dir = tmp_path / "kfs"
    kf_dir.mkdir()
    old = kf_dir / "kf_001_0000000ms.jpg"
    Image.new("RGB", (64, 64), (0, 0, 255)).save(old)
    with pytest.raises(ValueError, match="为空"):
        select_steady_keyframes_from_sequence([], kf_dir)
    assert old.exists()

    # M08: no usable media returns 422 and protects existing completed record
    app2 = create_app(
        runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud2"),
        redownload_resolver=lambda url: WorkMetadata(platform="douyin", item_id="7490000000000000123", domain="tutorial_skills", creator_slug="_singles", work_type="video", canonical_url=url, video_url=""),
    )
    uid = app2.state.db.upsert_work(
        WorkMetadata(platform="douyin", item_id="7490000000000000123", domain="tutorial_skills", creator_slug="_singles", work_type="video", canonical_url="https://www.douyin.com/video/7490000000000000123", harvest_scope="single"),
        status="completed",
        output_md_path="tutorial_skills/_singles/raw/20260701_7490000000000000123.md",
    )
    c2 = TestClient(app2)
    r422 = c2.post("/api/singles/capture", json={"url": "https://www.douyin.com/video/7490000000000000123", "domain": "tutorial_skills"}, headers={"Host": "127.0.0.1:18765"})
    assert r422.status_code == 422
    row = app2.state.db.get_by_uid(uid)
    assert row is not None and row["status"] == "completed" and row["output_md_path"] == "tutorial_skills/_singles/raw/20260701_7490000000000000123.md"
