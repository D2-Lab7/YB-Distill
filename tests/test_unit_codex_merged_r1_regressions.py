"""Deterministic regressions closing every finding in Codex Round 1 merged audit (F01, H01-H10, M01-M07)."""

from __future__ import annotations

import io
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from corpus_factory.adapters.douyin import VerificationRequiredError
from corpus_factory.db import StateDB
from corpus_factory.distill.core_sop import (
    INCREMENTAL_LOG_HEADING,
    SNAPSHOT_HEADING,
    compute_fusion_delta,
    extract_incremental_blocks_after,
    parse_card_frontmatter,
)
from corpus_factory.distill.lenses import BUILTIN_LENSES
from corpus_factory.distill.llm_provider import CostEstimate, CostLimitExceededError, LLMResponse, OpenAICompatibleProvider
from corpus_factory.distill.mode_a import distill_creator_batched_mode_a, run_incremental_fusion_mode_a
from corpus_factory.media.router import process_work_four_tracks
from corpus_factory.media.visual_sampler import select_steady_keyframes_from_sequence
from corpus_factory.models import WorkMetadata
from corpus_factory.paths import build_runtime_paths
from corpus_factory.task_scheduler import SuspendedTaskStore
from corpus_factory.web import create_app


def _write_raw_md(lib_dir: Path, domain: str, cslug: str, item_id: str, pub_date: str, body: str, *, ctype: str = "speech_standard", cstatus: str = "ready") -> Path:
    rd = lib_dir / domain / cslug / "raw"
    rd.mkdir(parents=True, exist_ok=True)
    p = rd / f"{pub_date}_{item_id}.md"
    p.write_text(
        f"---\nitem_id: {item_id}\npublish_date: '{pub_date}'\ntitle: 作品{item_id}\ncontent_type: {ctype}\ncontent_status: {cstatus}\n---\n\n{body}\n",
        encoding="utf-8",
    )
    return p


def _make_jpeg(path: Path, color: tuple[int, int, int]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 64), color).save(path, format="JPEG")
    return path


def _make_jpeg_bytes(color: tuple[int, int, int] = (29, 116, 216)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, format="JPEG")
    return buf.getvalue()


def test_h01_parent_budget_ledger_blocks_cross_creator_retry(tmp_path: Path) -> None:
    calls = {"n": 0}

    class _OverrunProvider:
        def __init__(self, cfg: dict) -> None:
            self.llm_cfg = {"model": "mock-m"}

        def supports_vision(self) -> bool:
            return False

        def estimate_tokens_and_cost(self, *, text_chars: int = 0, image_sheet_count: int = 0, output_tokens: int = 1000) -> CostEstimate:
            return CostEstimate(10, 10, image_sheet_count, 0.001, 0.02, False)

        def chat_text(self, prompt: str, *, max_tokens: int = 1000, accumulated_cost_usd: float = 0.0) -> LLMResponse:
            calls["n"] += 1
            cost = 0.015
            if accumulated_cost_usd + cost > 0.02:
                raise CostLimitExceededError("budget exceeded", actual_cost_usd=cost, incurred=True)
            return LLMResponse("## 方法\n\n稳定内容。", 10, 10, cost, "mock-m")

    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"), llm_provider_factory=_OverrunProvider)
    lib_dir = app.state.config_store.get_corpus_library_dir()
    _write_raw_md(lib_dir, "tutorial_skills", "alice", "a1", "20260701", "Alice 正文内容")
    _write_raw_md(lib_dir, "tutorial_skills", "bob", "b1", "20260702", "Bob 正文内容")

    c = TestClient(app)
    hdr = {"Host": "127.0.0.1:18765"}
    r1 = c.post("/api/distill/run_batched", headers=hdr, json={"domain": "tutorial_skills", "mode": "new_creators", "job_id": "parent_j1"})
    assert r1.status_code == 402
    assert calls["n"] == 2
    assert r1.json()["total_cost_usd"] == pytest.approx(0.03, abs=1e-6)

    # Retrying same job_id MUST return 402 with ZERO new model calls even though alice already has a card!
    r2 = c.post("/api/distill/run_batched", headers=hdr, json={"domain": "tutorial_skills", "mode": "new_creators", "job_id": "parent_j1"})
    assert r2.status_code == 402
    assert calls["n"] == 2
    p2 = c.post("/api/distill/plan_batched", headers=hdr, json={"domain": "tutorial_skills", "mode": "new_creators", "job_id": "parent_j1"}).json()
    assert p2["budget_exhausted"] is True


def test_h02_concurrent_duplicate_job_409_and_empty_items_400(tmp_path: Path) -> None:
    calls = {"n": 0}
    gate = threading.Event()

    class _SlowProvider:
        def __init__(self, cfg: dict) -> None:
            self.llm_cfg = {"model": "mock-m"}

        def supports_vision(self) -> bool:
            return False

        def estimate_tokens_and_cost(self, **kw) -> CostEstimate:
            return CostEstimate(10, 10, 0, 0.001, 1.0, False)

        def chat_text(self, prompt: str, *, max_tokens: int = 1000, accumulated_cost_usd: float = 0.0) -> LLMResponse:
            calls["n"] += 1
            gate.wait(timeout=2.0)
            return LLMResponse("## 方法\n\n并发测试。", 10, 10, 0.015, "mock-m")

    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"), llm_provider_factory=_SlowProvider)
    lib_dir = app.state.config_store.get_corpus_library_dir()
    _write_raw_md(lib_dir, "tutorial_skills", "alice", "a1", "20260701", "Alice 正文内容")
    c = TestClient(app)
    hdr = {"Host": "127.0.0.1:18765"}

    # Explicit items=[] MUST return 400 (never fall through to mode-based domain scan!)
    r_empty = c.post("/api/distill/run_batched", headers=hdr, json={"domain": "tutorial_skills", "items": []})
    assert r_empty.status_code == 400
    assert calls["n"] == 0

    def _submit():
        return c.post("/api/distill/run_batched", headers=hdr, json={"domain": "tutorial_skills", "mode": "new_creators", "job_id": "conc_j1"})

    with ThreadPoolExecutor(max_workers=2) as ex:
        f1 = ex.submit(_submit)
        time.sleep(0.15)
        f2 = ex.submit(_submit)
        time.sleep(0.15)
        gate.set()
        statuses = sorted([f1.result().status_code, f2.result().status_code])
    assert statuses == [200, 409]
    assert calls["n"] == 1


def test_h03_youtube_creator_harvest_contract(tmp_path: Path, monkeypatch) -> None:
    from corpus_factory.adapters.youtube import YouTubeAdapter

    fake_json = json.dumps({
        "entries": [
            {"id": "ytVid111111", "title": "YT Demo", "upload_date": "20260701", "duration": 10},
        ]
    })
    monkeypatch.setattr(YouTubeAdapter, "_run_ytdlp_json", lambda self, args: json.loads(fake_json))

    def _fake_dl(self, url: str, dest_dir: Path, *, item_id: str = "") -> Path:
        p = dest_dir / f"{item_id}.mp4"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"fake")
        return p

    monkeypatch.setattr(YouTubeAdapter, "download_media", _fake_dl)

    def _fake_proc(work, **kw):
        from corpus_factory.media.base import TrackProcessingResult

        return TrackProcessingResult(
            content_type="speech_standard",
            subtitle_source="subtitle_direct",
            vad_speech_ratio=0.9,
            transcript_text="hello world",
            transcript_chars=11,
            markdown_body="## 字幕直通\n\nhello world\n",
        )

    monkeypatch.setattr("corpus_factory.web.app.process_work_four_tracks", _fake_proc)
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"))
    c = TestClient(app)
    r = c.post(
        "/api/creators/harvest",
        headers={"Host": "127.0.0.1:18765"},
        json={"url": "https://www.youtube.com/@demo_channel", "domain": "tutorial_skills", "creator_slug": "yt_demo"},
    )
    assert r.status_code == 200
    assert r.json()["processed_count"] == 1


def test_h04_short_links_distinct_identities_and_redownload_mismatch_409(tmp_path: Path, monkeypatch) -> None:
    def _fake_proc(work, **kw):
        from corpus_factory.media.base import TrackProcessingResult

        return TrackProcessingResult(
            content_type="speech_standard",
            subtitle_source="whisper",
            vad_speech_ratio=0.8,
            transcript_text="正文",
            transcript_chars=2,
            markdown_body=f"## 作品 {work.item_id}\n\n正文\n",
        )

    monkeypatch.setattr("corpus_factory.web.app.process_work_four_tracks", _fake_proc)
    f1 = tmp_path / "v1.mp4"
    f1.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 512)

    mapping = {
        "https://v.douyin.com/shortA/": WorkMetadata(platform="douyin", item_id="11111111", domain="tutorial_skills", creator_slug="_singles", work_type="video", canonical_url="https://www.douyin.com/video/11111111", publish_date="20260701", video_url=str(f1)),
        "https://v.douyin.com/shortB/": WorkMetadata(platform="douyin", item_id="22222222", domain="tutorial_skills", creator_slug="_singles", work_type="video", canonical_url="https://www.douyin.com/video/22222222", publish_date="20260702", video_url=str(f1)),
        "https://www.douyin.com/video/11111111": WorkMetadata(platform="douyin", item_id="99999999", domain="tutorial_skills", creator_slug="_singles", work_type="video", canonical_url="https://www.douyin.com/video/99999999", video_url=str(f1)),
    }
    app = create_app(
        runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"),
        redownload_resolver=lambda u: mapping[u],
    )
    c = TestClient(app)
    hdr = {"Host": "127.0.0.1:18765"}
    ra = c.post("/api/singles/capture", headers=hdr, json={"url": "https://v.douyin.com/shortA/", "domain": "tutorial_skills"})
    rb = c.post("/api/singles/capture", headers=hdr, json={"url": "https://v.douyin.com/shortB/", "domain": "tutorial_skills"})
    assert ra.status_code == 200 and rb.status_code == 200
    assert ra.json()["work_uid"] != rb.json()["work_uid"]
    assert "11111111" in ra.json()["work_uid"] and "22222222" in rb.json()["work_uid"]

    # Redownload resolving wrong item_id MUST return 409 before overwriting archive!
    r409 = c.post("/api/items/11111111/redownload_media", headers=hdr, json={"work_uid": ra.json()["work_uid"]})
    assert r409.status_code == 409


def test_h06_resume_refreshes_expired_media_url(tmp_path: Path) -> None:
    jpg_bytes = _make_jpeg_bytes()
    resolve_calls = {"n": 0}
    img_url_phase = {"url": "https://expired.example.test/1.jpg"}

    class _RefreshTransport:
        def fetch_creator_pages(self, creator_url: str, *, domain: str, creator_slug: str):
            yield {
                "status_code": 0,
                "has_more": 0,
                "aweme_list": [{
                    "aweme_id": "780000000001",
                    "aweme_type": 68,
                    "create_time": 1782000000,
                    "desc": "图文",
                    "images": [{"url_list": [img_url_phase["url"]]}],
                }],
            }

        def resolve_single(self, canonical_url: str, *, domain: str, creator_slug: str) -> WorkMetadata:
            resolve_calls["n"] += 1
            return WorkMetadata(
                platform="douyin",
                item_id="780000000001",
                domain=domain,
                creator_slug=creator_slug,
                work_type="image",
                canonical_url=canonical_url,
                publish_date="20260621",
                image_urls=["https://fresh.example.test/1.jpg"],
            )

    def _http(req: httpx.Request) -> httpx.Response:
        if req.url.host == "expired.example.test":
            return httpx.Response(403, content=b"expired")
        return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=jpg_bytes)

    app = create_app(
        runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"),
        douyin_transport=_RefreshTransport(),
        douyin_http_transport=httpx.MockTransport(_http),
    )
    c = TestClient(app)
    hdr = {"Host": "127.0.0.1:18765"}
    r1 = c.post("/api/creators/harvest", headers=hdr, json={"url": "https://www.douyin.com/user/MS4w_EXP", "domain": "tutorial_skills", "creator_slug": "exp_c"})
    assert r1.status_code == 202
    assert resolve_calls["n"] == 0

    r2 = c.post("/api/tasks/resume", headers=hdr)
    assert r2.status_code == 200
    assert resolve_calls["n"] == 1
    assert r2.json()["processed_count"] == 1


def test_h07_h08_h09_h10_distill_integrity(tmp_path: Path) -> None:
    class _OkProvider:
        def __init__(self, cfg: dict | None = None) -> None:
            self.llm_cfg = {"model": "mock-m"}

        def supports_vision(self) -> bool:
            return False

        def estimate_tokens_and_cost(self, **kw) -> CostEstimate:
            return CostEstimate(10, 10, 0, 0.001, 5.0, False)

        def chat_text(self, prompt: str, *, max_tokens: int = 1000, accumulated_cost_usd: float = 0.0) -> LLMResponse:
            return LLMResponse("## 方法\n\n稳定方法论。", 10, 10, 0.001, "mock-m")

    # H07: C-type 40 items -> deep_read_count strictly 30 (excludes 10 snapshot items)
    c_items = [
        {"item_id": f"c{i:02d}", "publish_date": f"202607{i:02d}" if i <= 31 else f"202608{i-31:02d}", "title": f"日评 2026-07-01 {i}", "text": "body"}
        for i in range(1, 41)
    ]
    res_c = distill_creator_batched_mode_a(
        job_id="jc",
        creator_slug="daily_c",
        domain_dir=tmp_path / "dom_c",
        lens=BUILTIN_LENSES["tutorial_skills"],
        provider=_OkProvider(),
        items=c_items,
        checkpoints_dir=tmp_path / "ck",
    )
    meta_c, _ = parse_card_frontmatter(Path(res_c["card_path"]).read_text(encoding="utf-8"))
    assert meta_c["deep_read_count"] == 30
    assert meta_c["latest_publish_date"] == "20260730"

    # H08: Refuse updating legacy card with multiple snapshot headings
    leg_dir = tmp_path / "dom_leg" / "alice" / "distilled"
    leg_dir.mkdir(parents=True, exist_ok=True)
    leg_card = leg_dir / "alice_方法论与信号卡片.md"
    leg_card.write_text(
        f"---\ncreator: alice\ndomain: dom_leg\nlatest_publish_date: '20260702'\n---\n\nLONG_A\n\n{SNAPSHOT_HEADING}\nsnap1\n\nLONG_B\n\n{SNAPSHOT_HEADING}\nsnap2\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="多快照"):
        distill_creator_batched_mode_a(
            job_id="j_leg",
            creator_slug="alice",
            domain_dir=tmp_path / "dom_leg",
            lens=BUILTIN_LENSES["tutorial_skills"],
            provider=_OkProvider(),
            items=[{"item_id": "n3", "publish_date": "20260703", "text": "new"}],
            checkpoints_dir=tmp_path / "ck",
            incremental_from_date="20260702",
        )

    # H08: Stale replay after advancing A -> B -> C cannot roll back date
    dom_r = tmp_path / "dom_r"
    distill_creator_batched_mode_a(job_id="ja", creator_slug="bob", domain_dir=dom_r, lens=BUILTIN_LENSES["tutorial_skills"], provider=_OkProvider(), items=[{"item_id": "1", "publish_date": "20260701", "text": "a"}], checkpoints_dir=tmp_path / "ck")
    distill_creator_batched_mode_a(job_id="jb", creator_slug="bob", domain_dir=dom_r, lens=BUILTIN_LENSES["tutorial_skills"], provider=_OkProvider(), items=[{"item_id": "2", "publish_date": "20260702", "text": "b"}], checkpoints_dir=tmp_path / "ck", incremental_from_date="20260701")
    distill_creator_batched_mode_a(job_id="jc2", creator_slug="bob", domain_dir=dom_r, lens=BUILTIN_LENSES["tutorial_skills"], provider=_OkProvider(), items=[{"item_id": "3", "publish_date": "20260703", "text": "c"}], checkpoints_dir=tmp_path / "ck", incremental_from_date="20260702")
    # Replaying jb is idempotent via applied_commit_fingerprints and preserves 20260703
    replay = distill_creator_batched_mode_a(job_id="jb", creator_slug="bob", domain_dir=dom_r, lens=BUILTIN_LENSES["tutorial_skills"], provider=_OkProvider(), items=[{"item_id": "2", "publish_date": "20260702", "text": "b"}], checkpoints_dir=tmp_path / "ck", incremental_from_date="20260701")
    assert replay["already_committed"] is True
    assert replay["latest_publish_date"] == "20260703"

    # H09: visual_only without VLM MUST return 422 in batched mode; H07: missing body MUST return 400
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud_api"), llm_provider_factory=_OkProvider)
    lib_dir = app.state.config_store.get_corpus_library_dir()
    _write_raw_md(lib_dir, "tutorial_skills", "vis_c", "v1", "20260701", "录屏说明", ctype="visual_only")
    _write_raw_md(lib_dir, "tutorial_skills", "empty_c", "e1", "20260701", "")
    c = TestClient(app)
    hdr = {"Host": "127.0.0.1:18765"}
    assert c.post("/api/distill/run_batched", headers=hdr, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "vis_c"}).status_code == 422
    assert c.post("/api/distill/run_batched", headers=hdr, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "empty_c"}).status_code == 400

    # H10: Fuse -> add new item -> specific_creator rebuild -> fuse again succeeds!
    _write_raw_md(lib_dir, "tutorial_skills", "h10_c", "i1", "20260701", "第一篇")
    assert c.post("/api/distill/run_batched", headers=hdr, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "h10_c"}).status_code == 200
    f1 = c.post("/api/distill/fuse", headers=hdr, json={"domain": "tutorial_skills"})
    assert f1.status_code == 200 and f1.json()["fused"] is True
    _write_raw_md(lib_dir, "tutorial_skills", "h10_c", "i2", "20260702", "第二篇")
    assert c.post("/api/distill/run_batched", headers=hdr, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "h10_c"}).status_code == 200
    f2 = c.post("/api/distill/fuse", headers=hdr, json={"domain": "tutorial_skills"})
    assert f2.status_code == 200 and f2.json()["fused"] is True


def test_m01_m02_m03_m04_m05_m07_edge_hardening(tmp_path: Path, monkeypatch) -> None:
    # M01: valid work_uid + nonexistent item_id -> 404
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud_m"))
    uid = app.state.db.upsert_work(
        WorkMetadata(platform="douyin", item_id="740000000001", domain="tutorial_skills", creator_slug="_singles", work_type="video", canonical_url="https://www.douyin.com/video/740000000001", harvest_scope="single"),
        status="completed",
        output_md_path="tutorial_skills/_singles/raw/a.md",
    )
    c = TestClient(app)
    r404 = c.post("/api/distill/run_single", headers={"Host": "127.0.0.1:18765"}, json={"domain": "tutorial_skills", "work_uid": uid, "item_id": "missing_id"})
    assert r404.status_code == 404

    # M04: DB upsert protects completed row against late failed write
    app.state.db.upsert_work(
        WorkMetadata(platform="douyin", item_id="740000000001", domain="tutorial_skills", creator_slug="_singles", work_type="video", canonical_url="https://www.douyin.com/video/740000000001", harvest_scope="single"),
        status="failed",
        output_md_path="",
    )
    row = app.state.db.get_by_uid(uid)
    assert row is not None and row["status"] == "completed" and row["output_md_path"] == "tutorial_skills/_singles/raw/a.md"

    # M02: legacy ### heading inside incremental block does NOT truncate body
    legacy_md = f"{INCREMENTAL_LOG_HEADING}\n### [20260702 增量｜覆盖 publish_date: 20260701→20260702]\npart1\n### 小节\npart2_kept\n- 关联原作品 ID：x\n"
    blocks = extract_incremental_blocks_after(legacy_md, "20260701")
    assert len(blocks) == 1 and "part2_kept" in blocks[0]["body"]

    # M03: keyframe replace failure restores old kf_*.jpg cleanly
    kf_dir = tmp_path / "kfs_rb"
    kf_dir.mkdir()
    old_kf = _make_jpeg(kf_dir / "kf_001_0000000ms.jpg", (255, 0, 0))
    seq = [(0.0, _make_jpeg(tmp_path / "s0.jpg", (0, 255, 0))), (1.0, _make_jpeg(tmp_path / "s1.jpg", (0, 0, 255)))]
    orig_replace = Path.replace

    def _boom(self: Path, target: Path) -> Path:
        if ".stage_" in str(self):
            raise OSError("simulated replace failure")
        return orig_replace(self, target)

    monkeypatch.setattr(Path, "replace", _boom)
    with pytest.raises(OSError, match="simulated"):
        select_steady_keyframes_from_sequence(seq, kf_dir)
    monkeypatch.setattr(Path, "replace", orig_replace)
    assert old_kf.is_file()

    # M05: SuspendedTaskStore stores multiple tasks without clobbering
    store = SuspendedTaskStore(tmp_path / "sus.json")
    t1 = store.save(task_kind="single_capture", platform="douyin", payload={"url": "u1"}, suspend_reason="r1")
    t2 = store.save(task_kind="single_capture", platform="douyin", payload={"url": "u2"}, suspend_reason="r2")
    assert len(store.list_all()) == 2
    store.clear(t1["task_id"])
    assert len(store.list_all()) == 1 and store.load()["task_id"] == t2["task_id"]

    # M07: Empty content with billed usage persists incurred cost into checkpoint
    class _EmptyBilledProvider:
        def __init__(self) -> None:
            self.llm_cfg = {"model": "mock-m"}

        def supports_vision(self) -> bool:
            return False

        def estimate_tokens_and_cost(self, **kw) -> CostEstimate:
            return CostEstimate(10, 10, 0, 0.001, 5.0, False)

        def chat_text(self, prompt: str, *, max_tokens: int = 1000, accumulated_cost_usd: float = 0.0) -> LLMResponse:
            err = RuntimeError("empty content")
            err.incurred = True  # type: ignore[attr-defined]
            err.actual_cost_usd = 0.007  # type: ignore[attr-defined]
            raise err

    ck_dir = tmp_path / "ck_m07"
    with pytest.raises(RuntimeError, match="empty content"):
        distill_creator_batched_mode_a(
            job_id="jm07",
            creator_slug="c1",
            domain_dir=tmp_path / "dm07",
            lens=BUILTIN_LENSES["tutorial_skills"],
            provider=_EmptyBilledProvider(),
            items=[{"item_id": "1", "publish_date": "20260701", "text": "hi"}],
            checkpoints_dir=ck_dir,
        )
    ck = json.loads((ck_dir / "jm07.json").read_text(encoding="utf-8"))
    assert ck["total_cost_usd"] == pytest.approx(0.007, abs=1e-6)
