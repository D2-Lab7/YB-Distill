"""Deterministic regressions closing every High & Medium finding in Codex Round 2 audit (H-R2-01..10, M-R2-01..07)."""

from __future__ import annotations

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

from corpus_factory.adapters.douyin import DouyinAdapter, VerificationRequiredError
from corpus_factory.adapters.youtube import YouTubeAdapter
from corpus_factory.db import StateDB
from corpus_factory.distill.core_sop import (
    INCREMENTAL_LOG_HEADING,
    compute_fusion_delta,
    extract_incremental_blocks_after,
    format_incremental_log_entry,
    parse_card_frontmatter,
    plan_creator_batches,
    render_creator_card_markdown,
)
from corpus_factory.distill.lenses import BUILTIN_LENSES
from corpus_factory.distill.llm_provider import CostLimitExceededError, LLMResponse, OpenAICompatibleProvider
from corpus_factory.distill.mode_a import distill_creator_batched_mode_a
from corpus_factory.media.base import KeyframeRecord
from corpus_factory.media.router import process_work_four_tracks
from corpus_factory.media.visual_sampler import select_steady_keyframes_from_sequence
from corpus_factory.adapters.base import IncrementalStopTracker
from corpus_factory.models import WorkMetadata
from corpus_factory.paths import build_runtime_paths
from corpus_factory.web import create_app


HDR = {"Host": "127.0.0.1:18765"}


def _write_raw_md(
    lib_dir: Path,
    domain: str,
    cslug: str,
    item_id: str,
    pub_date: str,
    body: str,
    *,
    title: str = "",
    ctype: str = "speech_standard",
    cstatus: str = "ready",
) -> Path:
    rd = lib_dir / domain / cslug / "raw"
    rd.mkdir(parents=True, exist_ok=True)
    p = rd / f"{pub_date}_{item_id}.md"
    p.write_text(
        f"---\nitem_id: {item_id}\npublish_date: '{pub_date}'\ntitle: {title or f'作品{item_id}'}\n"
        f"content_type: {ctype}\ncontent_status: {cstatus}\n---\n\n{body}\n",
        encoding="utf-8",
    )
    return p


def _make_jpeg(path: Path, color: tuple[int, int, int] = (29, 116, 216)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 64), color).save(path, format="JPEG")
    return path


class _CountingProvider:
    def __init__(self, *, vlm: bool = False, vlm_model: str = "gpt-v", delay: float = 0.0, cost: float = 0.001, max_cost: float = 5.0):
        self.llm_cfg = {"model": "mock-llm"}
        self.vlm_cfg = {"enabled": vlm, "model": vlm_model if vlm else ""}
        self._vlm = vlm
        self.delay = delay
        self.cost = cost
        self.max_cost_usd = max_cost
        self.text_calls = 0
        self.vision_calls = 0
        self.prompts: list[str] = []
        self._lock = threading.Lock()

    def supports_vision(self) -> bool:
        return self._vlm

    def estimate_tokens_and_cost(self, *, text_chars: int, image_sheet_count: int = 0, output_tokens: int = 1000):
        from corpus_factory.distill.llm_provider import CostEstimate

        est_in = text_chars // 2 + image_sheet_count * 765
        c = round((est_in / 1_000_000.0) * 1.0 + (output_tokens / 1_000_000.0) * 2.0, 6)
        return CostEstimate(est_in, output_tokens, image_sheet_count, c, self.max_cost_usd, c > self.max_cost_usd)

    def chat_text(self, prompt: str, *, max_tokens: int = 1000, accumulated_cost_usd: float = 0.0) -> LLMResponse:
        if self.delay:
            time.sleep(self.delay)
        with self._lock:
            self.text_calls += 1
            self.prompts.append(prompt)
            n = self.text_calls
        return LLMResponse(f"提纯内容_{n}", 10, 10, self.cost, "mock-llm", False)

    def chat_vision(self, prompt: str, image_paths: list[Path], *, max_tokens: int = 1200, accumulated_cost_usd: float = 0.0) -> LLMResponse:
        assert image_paths and all(p.is_file() for p in image_paths)
        with self._lock:
            self.vision_calls += 1
            self.prompts.append(prompt)
            n = self.vision_calls
        return LLMResponse(f"视觉提纯_{n}", 20, 20, self.cost, self.vlm_cfg["model"], True)


def test_h_r2_01_build_script_uses_guid_staging_and_never_deletes_dist_corpusfactory() -> None:
    text = Path("scripts/build_portable.ps1").read_text(encoding="utf-8")
    assert ".cf_build_$BuildGuid" in text
    assert ".cf_build_owner" in text
    assert "if (Test-Path -LiteralPath $StageRoot)" not in text
    assert "Move-Item -LiteralPath $TempZipPath -Destination $ZipPath -Force" in text


def test_h_r2_02_legacy_exhausted_checkpoint_blocks_retry_with_zero_llm_calls(tmp_path: Path) -> None:
    prov = _CountingProvider()
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"), llm_provider_factory=lambda _c: prov)
    lib_dir = app.state.config_store.get_corpus_library_dir()
    _write_raw_md(lib_dir, "tutorial_skills", "alice", "a1", "20260701", "正文A1")
    ck_dir = app.state.paths.checkpoints_dir
    ck_dir.mkdir(parents=True, exist_ok=True)
    # Pre-upgrade legacy flat exhausted checkpoint
    (ck_dir / "oldjob.json").write_text(
        json.dumps({"completed_batches": {"batch_001": "old"}, "total_cost_usd": 2.0, "budget_exhausted": True, "fingerprint": "legacy_fp"}),
        encoding="utf-8",
    )
    c = TestClient(app)
    rp = c.post("/api/distill/plan_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "alice", "job_id": "oldjob"})
    assert rp.status_code == 200
    assert rp.json()["budget_exhausted"] is True
    assert rp.json()["spent_cost_usd"] == pytest.approx(2.0)
    rr = c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "alice", "job_id": "oldjob"})
    assert rr.status_code == 402
    assert prov.text_calls == 0


def test_h_r2_03_parent_vs_explicit_race_and_creator_named_parent(tmp_path: Path) -> None:
    prov = _CountingProvider(delay=0.25)
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"), llm_provider_factory=lambda _c: prov)
    lib_dir = app.state.config_store.get_corpus_library_dir()
    _write_raw_md(lib_dir, "tutorial_skills", "alice", "a1", "20260701", "同一篇作品")
    _write_raw_md(lib_dir, "tutorial_skills", "parent", "p1", "20260701", "合法创作者 parent")
    c = TestClient(app)

    def run_parent():
        return c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "alice", "job_id": "racejob"})

    def run_explicit():
        return c.post(
            "/api/distill/run_batched",
            headers=HDR,
            json={
                "domain": "tutorial_skills",
                "creator_slug": "alice",
                "job_id": "racejob__alice",
                "items": [{"item_id": "a1", "publish_date": "20260701", "title": "作品a1", "text": "同一篇作品"}],
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(run_parent)
        f2 = pool.submit(run_explicit)
        r1, r2 = f1.result(), f2.result()
    codes = sorted([r1.status_code, r2.status_code])
    assert codes == [200, 409], f"expected [200, 409], got {codes}"
    assert prov.text_calls == 1

    # Creator literally named 'parent' must NOT collide with parent ledger!
    rp = c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "parent", "job_id": "pjob"})
    assert rp.status_code == 200


def test_h_r2_04_douyin_single_and_resume_refresh_reject_id_mismatch_409(tmp_path: Path) -> None:
    wrong_meta = WorkMetadata(
        platform="douyin",
        item_id="22222222",
        domain="tutorial_skills",
        creator_slug="dy_c",
        work_type="image",
        canonical_url="https://www.douyin.com/note/22222222",
        image_urls=["https://example.com/wrong.jpg"],
    )
    app = create_app(
        runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"),
        redownload_resolver=lambda _u: wrong_meta,
    )
    c = TestClient(app)
    r_single = c.post("/api/singles/capture", headers=HDR, json={"url": "https://www.douyin.com/note/11111111", "domain": "tutorial_skills"})
    assert r_single.status_code == 409

    # Harvest resume refresh with mismatched fresh.item_id MUST return 409 without overwriting
    orig = WorkMetadata(
        platform="douyin",
        item_id="11111111",
        domain="tutorial_skills",
        creator_slug="dy_c",
        work_type="image",
        canonical_url="https://www.douyin.com/note/11111111",
        image_urls=["https://example.com/orig.jpg"],
    )
    app.state.suspended_store.save(
        task_kind="creator_harvest",
        platform="douyin",
        payload={"url": "https://www.douyin.com/user/MS4wLjAB_test", "domain": "tutorial_skills", "creator_slug": "dy_c"},
        suspend_reason="待刷新直链",
        cursor={
            "discovered_works": [{"platform": orig.platform, "item_id": orig.item_id, "domain": orig.domain, "creator_slug": orig.creator_slug, "work_type": orig.work_type, "canonical_url": orig.canonical_url, "image_urls": orig.image_urls}],
            "completed_item_ids": [],
            "needs_refresh_ids": ["11111111"],
            "discovery_complete": True,
        },
        task_id="sus_refresh_mismatch",
    )
    r_res = c.post("/api/tasks/resume", headers=HDR, json={"task_id": "sus_refresh_mismatch"})
    assert r_res.status_code == 409
    assert app.state.db.get_by_item_id("11111111") is None


def test_h_r2_05_transport_stop_event_has_more_and_seed_merge(tmp_path: Path) -> None:
    seed = [
        WorkMetadata(platform="douyin", item_id="11111111", domain="d", creator_slug="c", work_type="video", canonical_url="https://www.douyin.com/video/11111111", publish_date="20260702", publish_ts=1751414400)
    ]

    class _PagedTransport:
        def fetch_creator_pages(self, *_a, **_kw):
            return [
                {"status_code": 0, "has_more": True, "aweme_list": [{"aweme_id": "22222222", "desc": "w2", "create_time": 1751328000, "video": {"play_addr": {"url_list": ["https://example.com/2.mp4"]}}}]}
            ]

    ad = DouyinAdapter(profile_dir=tmp_path / "prof", transport=_PagedTransport())
    # Case A: loop ends with has_more=True -> MUST report discovery_complete=False
    res = ad.discover_works("https://www.douyin.com/user/MS4wLjAB_abc", domain="d", creator_slug="c", tracker=IncrementalStopTracker(), is_completed_fn=lambda _i: False, seed_works=seed)
    assert res.stop_reason == "incomplete_has_more"
    assert res.extra["discovery_complete"] is False
    assert {w.item_id for w in res.works} == {"11111111", "22222222"}

    # Case B: stop_event set -> InterruptedError carries partial_works & cursor
    ev = threading.Event()
    ev.set()
    with pytest.raises(InterruptedError) as ei:
        ad.discover_works("https://www.douyin.com/user/MS4wLjAB_abc", domain="d", creator_slug="c", tracker=IncrementalStopTracker(), is_completed_fn=lambda _i: False, stop_event=ev, seed_works=seed)
    assert {w.item_id for w in getattr(ei.value, "partial_works")} == {"11111111"}
    assert getattr(ei.value, "cursor")["discovery_complete"] is False

    # Case C: Web layer merges empty partial_works without wiping prior seed_works
    class _EmptyFailTransport:
        def fetch_creator_pages(self, *_a, **_kw):
            raise VerificationRequiredError("登录失效", partial_works=[], cursor={"discovery_complete": False})

    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud2"), douyin_transport=_EmptyFailTransport())
    app.state.suspended_store.save(
        task_kind="creator_harvest",
        platform="douyin",
        payload={"url": "https://www.douyin.com/user/MS4wLjAB_abc", "domain": "tutorial_skills", "creator_slug": "dy_c"},
        suspend_reason="旧断点",
        cursor={
            "discovered_works": [{"platform": "douyin", "item_id": "11111111", "domain": "tutorial_skills", "creator_slug": "dy_c", "work_type": "video", "canonical_url": "https://www.douyin.com/video/11111111"}],
            "completed_item_ids": [],
            "needs_refresh_ids": [],
            "discovery_complete": False,
        },
        task_id="sus_seed_keep",
    )
    c = TestClient(app)
    r202 = c.post("/api/tasks/resume", headers=HDR, json={"task_id": "sus_seed_keep"})
    assert r202.status_code == 202
    saved = app.state.suspended_store.load("sus_seed_keep")
    assert saved is not None
    assert [x["item_id"] for x in saved["cursor"]["discovered_works"]] == ["11111111"]


def test_h_r2_06_same_day_after_initial_fusion_and_cross_day_catchup(tmp_path: Path) -> None:
    prov = _CountingProvider()
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"), llm_provider_factory=lambda _c: prov)
    lib_dir = app.state.config_store.get_corpus_library_dir()
    c = TestClient(app)

    _write_raw_md(lib_dir, "tutorial_skills", "c1", "item_A", "20260702", "首篇A")
    assert c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "c1"}).status_code == 200
    f1 = c.post("/api/distill/fuse", headers=HDR, json={"domain": "tutorial_skills"})
    assert f1.status_code == 200 and f1.json()["fused"] is True

    # Same-day arrival B via incremental distill -> MUST fuse!
    _write_raw_md(lib_dir, "tutorial_skills", "c1", "item_B", "20260702", "同日新增B")
    assert c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "incremental"}).status_code == 200
    f2 = c.post("/api/distill/fuse", headers=HDR, json={"domain": "tutorial_skills"})
    assert f2.status_code == 200 and f2.json()["fused"] is True

    # Same-day arrival B2 via specific_creator rebuild, NOT fused yet; then next-day C arrives -> fusion MUST carry BOTH B2 and C!
    _write_raw_md(lib_dir, "tutorial_skills", "c1", "item_B2", "20260702", "同日重提B2")
    assert c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "c1"}).status_code == 200
    _write_raw_md(lib_dir, "tutorial_skills", "c1", "item_C", "20260703", "次日新增C")
    assert c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "incremental"}).status_code == 200
    prov.prompts.clear()
    f3 = c.post("/api/distill/fuse", headers=HDR, json={"domain": "tutorial_skills"})
    assert f3.status_code == 200 and f3.json()["fused"] is True
    # Check that delta blocks in fusion prompt include both same-day B2 block and next-day C block!
    assert "提纯内容_" in prov.prompts[-1]
    dom_dir = lib_dir / "tutorial_skills"
    card_raw = (dom_dir / "c1" / "distilled" / "c1_方法论与信号卡片.md").read_text(encoding="utf-8")
    assert "item_B2" in card_raw and "item_C" in card_raw


def test_h_r2_07_interrupted_full_rebuild_cannot_overwrite_newer_card(tmp_path: Path) -> None:
    class _FailOnSecond(_CountingProvider):
        def __init__(self):
            super().__init__()
            self.fail_second = True

        def chat_text(self, prompt: str, *, max_tokens: int = 1000, accumulated_cost_usd: float = 0.0) -> LLMResponse:
            if self.fail_second and self.text_calls == 1:
                self.fail_second = False
                raise RuntimeError("HTTP 429 模拟中断")
            return super().chat_text(prompt, max_tokens=max_tokens, accumulated_cost_usd=accumulated_cost_usd)

    prov = _FailOnSecond()
    dom_dir = tmp_path / "dom"
    ck_dir = tmp_path / "ck"
    lens = BUILTIN_LENSES["tutorial_skills"]
    items_ab = [
        {"item_id": "A", "publish_date": "20260701", "text": "a"},
        {"item_id": "B", "publish_date": "20260702", "text": "b"},
    ]
    with pytest.raises(RuntimeError, match="429"):
        distill_creator_batched_mode_a(job_id="old_full", creator_slug="alice", domain_dir=dom_dir, lens=lens, provider=prov, items=items_ab, checkpoints_dir=ck_dir, batch_size=1)

    # Newer job completes card up to 20260703 with A, B, C
    items_abc = [*items_ab, {"item_id": "C", "publish_date": "20260703", "text": "c"}]
    r_new = distill_creator_batched_mode_a(job_id="new_full", creator_slug="alice", domain_dir=dom_dir, lens=lens, provider=prov, items=items_abc, checkpoints_dir=ck_dir, batch_size=3)
    assert r_new["latest_publish_date"] == "20260703"

    # Resuming old_full MUST FAIL-LOUD and NOT roll card back to 20260702!
    with pytest.raises(ValueError, match="已被其他任务更新"):
        distill_creator_batched_mode_a(job_id="old_full", creator_slug="alice", domain_dir=dom_dir, lens=lens, provider=prov, items=items_ab, checkpoints_dir=ck_dir, batch_size=1)
    card_meta, _ = parse_card_frontmatter(Path(r_new["card_path"]).read_text(encoding="utf-8"))
    assert card_meta["latest_publish_date"] == "20260703"
    assert set(card_meta["covered_item_ids"]) == {"A", "B", "C"}


def test_h_r2_08_batched_vlm_composes_2x2_contact_sheets_and_tracks_visual_fingerprint(tmp_path: Path) -> None:
    kf_path = _make_jpeg(tmp_path / "kf_1.jpg", (255, 0, 0))
    img_path = _make_jpeg(tmp_path / "img_1.jpg", (0, 255, 0))
    prov_vlm = _CountingProvider(vlm=True)
    dom_dir = tmp_path / "dom"
    ck_dir = tmp_path / "ck"
    lens = BUILTIN_LENSES["tutorial_skills"]

    items_vis = [
        {
            "item_id": "v1",
            "publish_date": "20260701",
            "content_type": "visual_only",
            "text": "无口播纯画面描述",
            "keyframes": [KeyframeRecord(index=1, timestamp_sec=1.0, path=kf_path, change_score=0.9, dhash_int=1)],
        },
        {
            "item_id": "i1",
            "publish_date": "20260702",
            "content_type": "image_carousel",
            "text": "图文OCR内容",
            "image_paths": [img_path],
        },
    ]
    res = distill_creator_batched_mode_a(job_id="j_vis", creator_slug="vc", domain_dir=dom_dir, lens=lens, provider=prov_vlm, items=items_vis, checkpoints_dir=ck_dir, batch_size=2)
    assert prov_vlm.vision_calls == 1
    assert "视觉提纯_1" in Path(res["card_path"]).read_text(encoding="utf-8")

    # Same text switched from speech_standard (no VLM) -> visual_only (VLM) MUST NOT return already_committed!
    dom_fp = tmp_path / "dom_fp"
    prov_txt = _CountingProvider(vlm=False)
    r1 = distill_creator_batched_mode_a(
        job_id="j_fp1",
        creator_slug="vc2",
        domain_dir=dom_fp,
        lens=lens,
        provider=prov_txt,
        items=[{"item_id": "x1", "publish_date": "20260701", "content_type": "speech_standard", "text": "相同正文"}],
        checkpoints_dir=ck_dir,
    )
    assert r1.get("already_committed") is not True
    r2 = distill_creator_batched_mode_a(
        job_id="j_fp2",
        creator_slug="vc2",
        domain_dir=dom_fp,
        lens=lens,
        provider=prov_vlm,
        items=[{"item_id": "x1", "publish_date": "20260701", "content_type": "visual_only", "text": "相同正文", "keyframes": [KeyframeRecord(index=1, timestamp_sec=1.0, path=kf_path, change_score=0.9, dhash_int=1)]}],
        checkpoints_dir=ck_dir,
    )
    assert r2.get("already_committed") is not True
    assert prov_vlm.vision_calls == 2


def test_h_r2_09_plan_locks_immutable_manifest_and_blocks_expansion_or_param_tamper(tmp_path: Path) -> None:
    prov = _CountingProvider()
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"), llm_provider_factory=lambda _c: prov)
    lib_dir = app.state.config_store.get_corpus_library_dir()
    _write_raw_md(lib_dir, "tutorial_skills", "c1", "i1", "20260701", "创作者1")
    c = TestClient(app)

    rp = c.post("/api/distill/plan_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "new_creators", "batch_size": 2})
    assert rp.status_code == 200
    job_id = rp.json()["job_id"]
    assert len(rp.json()["creators"]) == 1

    # Add a second creator AFTER cost confirmation -> run_batched MUST return 409!
    _write_raw_md(lib_dir, "tutorial_skills", "c2", "i2", "20260701", "新增创作者2")
    rr_exp = c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "new_creators", "batch_size": 2, "job_id": job_id})
    assert rr_exp.status_code == 409
    assert prov.text_calls == 0

    # Changing batch_size or creator_slug with reused job_id MUST return 409 in BOTH plan & run!
    assert c.post("/api/distill/plan_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "new_creators", "batch_size": 1, "job_id": job_id}).status_code == 409
    assert c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "new_creators", "batch_size": 1, "job_id": job_id}).status_code == 409


def test_h_r2_10_empty_choices_with_billed_usage_persists_cost_and_exhausts_budget(tmp_path: Path, monkeypatch) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={"choices": [], "usage": {"prompt_tokens": 10000, "completion_tokens": 10000}})

    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **kw: real_client(transport=httpx.MockTransport(handler)))

    provider = OpenAICompatibleProvider(
        {
            "llm": {
                "base_url": "http://127.0.0.1:9/v1",
                "model": "mock",
                "max_cost_per_run_usd": 0.02,
                "input_price_per_1m": 1.0,
                "output_price_per_1m": 2.0,
            }
        }
    )
    items = [{"item_id": "1", "publish_date": "20260701", "text": "hello"}]
    ck_dir = tmp_path / "ck"
    with pytest.raises(CostLimitExceededError):
        distill_creator_batched_mode_a(job_id="j_empty_billed", creator_slug="c1", domain_dir=tmp_path / "d", lens=BUILTIN_LENSES["tutorial_skills"], provider=provider, items=items, checkpoints_dir=ck_dir)
    assert calls["n"] == 1
    ck = json.loads((ck_dir / "j_empty_billed.json").read_text(encoding="utf-8"))
    assert ck["budget_exhausted"] is True
    assert ck["total_cost_usd"] == pytest.approx(0.03)

    # Retry MUST be blocked with 0 additional HTTP calls!
    with pytest.raises(CostLimitExceededError):
        distill_creator_batched_mode_a(job_id="j_empty_billed", creator_slug="c1", domain_dir=tmp_path / "d", lens=BUILTIN_LENSES["tutorial_skills"], provider=provider, items=items, checkpoints_dir=ck_dir)
    assert calls["n"] == 1


def test_m_r2_01_to_07_remaining_medium_regressions(tmp_path: Path, monkeypatch) -> None:
    # M-R2-01: YouTube seed_works + max_items=1 returns 1 item total
    yt = YouTubeAdapter()
    monkeypatch.setattr(yt, "_run_ytdlp_json", lambda *_a, **_kw: {"entries": [{"id": "yt2", "title": "v2", "upload_date": "20260702"}]})
    seed_yt = [WorkMetadata(platform="youtube", item_id="yt1", domain="d", creator_slug="c", work_type="video", canonical_url="https://www.youtube.com/watch?v=yt1", publish_date="20260703")]
    res_yt = yt.discover_works("https://www.youtube.com/@demo", domain="d", creator_slug="c", tracker=IncrementalStopTracker(max_items=1), is_completed_fn=lambda _i: False, seed_works=seed_yt)
    assert len(res_yt.works) == 1

    # M-R2-02: Archetype A 46 items -> 1 excluded item surfaced & compensatable next plan
    items_46 = [{"item_id": f"a{i:02d}", "publish_date": f"202606{min(30, 1 + i // 2):02d}", "title": f"第{i}课", "total_chars": 600, "text": f"t{i}"} for i in range(46)]
    plan_a = plan_creator_batches("alice_a", items_46)
    assert len(plan_a.excluded_items) == 1

    prov = _CountingProvider()
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud_m"), llm_provider_factory=lambda _c: prov)
    lib_dir = app.state.config_store.get_corpus_library_dir()
    for it in items_46:
        _write_raw_md(lib_dir, "tutorial_skills", "alice_a", it["item_id"], it["publish_date"], it["text"], title=it["title"])
    c = TestClient(app)
    r_a1 = c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "alice_a"})
    assert r_a1.status_code == 200
    r_plan2 = c.post("/api/distill/plan_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "incremental"})
    assert r_plan2.status_code == 200 and r_plan2.json()["total_batches"] == 1

    # M-R2-02 (C-type same-day 40 items): 10 snapshot items MUST stay distinct from 30 covered items & remain compensatable
    for i in range(40):
        _write_raw_md(lib_dir, "tutorial_skills", "daily_c", f"c{i:02d}", "20260705", f"日评正文{i}", title=f"7月{(i % 28) + 1}日 日评")
    r_c1 = c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "daily_c"})
    assert r_c1.status_code == 200
    c_card_meta, _ = parse_card_frontmatter((lib_dir / "tutorial_skills" / "daily_c" / "distilled" / "daily_c_方法论与信号卡片.md").read_text(encoding="utf-8"))
    assert len(c_card_meta["covered_item_ids"]) == 30
    assert len(c_card_meta["snapshot_item_ids"]) == 10
    assert not (set(c_card_meta["covered_item_ids"]) & set(c_card_meta["snapshot_item_ids"]))
    r_c_plan2 = c.post("/api/distill/plan_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "incremental"})
    assert r_c_plan2.status_code == 200 and r_c_plan2.json()["total_batches"] >= 1
    assert any(cr["creator_slug"] == "daily_c" for cr in r_c_plan2.json()["creators"])

    # M-R2-03: Incomplete incremental heading text must NOT truncate log block
    inc = format_incremental_log_entry(log_date="20260702", old_date="20260701", new_date="20260702", summary_body="前段\n### [20260702 增量分析]\n后段关键结论", source_item_ids=["x1"])
    card = render_creator_card_markdown(creator="c", domain="d", archetype="A", source_total_ready=1, deep_read_count=1, latest_publish_date="20260702", methodology_body="m", incremental_entries=[inc])
    blocks = extract_incremental_blocks_after(card, "20260701")
    assert len(blocks) == 1 and "后段关键结论" in blocks[0]["body"]

    # M-R2-04: Double failure (commit + rollback) MUST preserve .backup_* directory
    kf_dir = tmp_path / "kfs"
    kf_dir.mkdir()
    _make_jpeg(kf_dir / "kf_001_0000000ms.jpg", (10, 20, 30))
    orig_replace = Path.replace
    state = {"hit": 0}

    def flaky_replace(self: Path, target: Path):
        if "kf_001" in self.name and ".backup_" in str(target):
            return orig_replace(self, target)
        if ".stage_" in str(self) and "kf_001" in str(target):
            state["hit"] += 1
            raise OSError("模拟提交失败")
        if ".backup_" in str(self):
            raise OSError("模拟回滚再次失败")
        return orig_replace(self, target)

    monkeypatch.setattr(Path, "replace", flaky_replace)
    sample_jpg = _make_jpeg(tmp_path / "sample_0.jpg", (200, 0, 0))
    with pytest.raises(OSError, match="备份已保留"):
        select_steady_keyframes_from_sequence([(0.0, sample_jpg)], kf_dir)
    monkeypatch.setattr(Path, "replace", orig_replace)
    assert list(kf_dir.glob(".backup_*")), "backup directory MUST survive double failure!"

    # M-R2-05: Completed DB row must protect ALL columns from delayed failed upsert
    db = StateDB(tmp_path / "state_m5.db")
    w_ok = WorkMetadata(platform="douyin", item_id="m5", domain="d", creator_slug="c", work_type="video", canonical_url="https://www.douyin.com/video/m5", harvest_scope="single")
    db.upsert_work(w_ok, status="completed", output_md_path="d/_singles/raw/m5.md", media_archive_rel_path="douyin/d/single/m5/m5.mp4", media_retained=True, error_message="")
    w_bad = WorkMetadata(platform="douyin", item_id="m5", domain="d", creator_slug="c", work_type="video", canonical_url="https://evil.example/bad", harvest_scope="single")
    db.upsert_work(w_bad, status="failed", media_archive_rel_path="", media_retained=False, error_message="延迟失败")
    row = db.get_by_item_id("m5")
    assert row is not None
    assert row["status"] == "completed"
    assert row["canonical_url"] == "https://www.douyin.com/video/m5"
    assert row["media_archive_rel_path"] == "douyin/d/single/m5/m5.mp4"
    assert row["error_message"] == ""

    # M-R2-06: Malformed JSON -> 400; multiple suspended tasks without task_id -> 409
    app.state.suspended_store.save(task_kind="single_capture", platform="douyin", payload={"url": "https://www.douyin.com/video/11111111"}, suspend_reason="s1", task_id="t1")
    app.state.suspended_store.save(task_kind="single_capture", platform="douyin", payload={"url": "https://www.douyin.com/video/22222222"}, suspend_reason="s2", task_id="t2")
    assert c.post("/api/tasks/resume", headers={**HDR, "Content-Type": "application/json"}, content=b"{bad json").status_code == 400
    assert c.post("/api/tasks/resume", headers=HDR).status_code == 409

    # M-R2-07: items=[null] -> 400; corrupt parent ledger -> 400 (no UnboundLocalError)
    assert c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "items": [None]}).status_code == 400
    bad_parent = app.state.paths.checkpoints_dir / "parents" / "corrupt_job.json"
    bad_parent.parent.mkdir(parents=True, exist_ok=True)
    bad_parent.write_text("{corrupt", encoding="utf-8")
    rc = c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "new_creators", "job_id": "corrupt_job"})
    assert rc.status_code == 400

    # M-R2-07: Single-creator mid-run interrupt ($0.002 spent on batch 1) -> plan_batched MUST report spent_cost_usd=0.002
    class _FailSecondBatch(_CountingProvider):
        def __init__(self):
            super().__init__(cost=0.002)
            self.failed = False

        def chat_text(self, prompt: str, *, max_tokens: int = 1000, accumulated_cost_usd: float = 0.0) -> LLMResponse:
            if self.text_calls == 1 and not self.failed:
                self.failed = True
                raise RuntimeError("模拟第2批中断")
            return super().chat_text(prompt, max_tokens=max_tokens, accumulated_cost_usd=accumulated_cost_usd)

    prov_mid = _FailSecondBatch()
    app_mid = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud_mid"), llm_provider_factory=lambda _c: prov_mid)
    lib_mid = app_mid.state.config_store.get_corpus_library_dir()
    _write_raw_md(lib_mid, "tutorial_skills", "solo", "s1", "20260701", "第一批")
    _write_raw_md(lib_mid, "tutorial_skills", "solo", "s2", "20260702", "第二批")
    cm = TestClient(app_mid)
    r_mid1 = cm.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "solo", "batch_size": 1, "job_id": "solo_mid"})
    assert r_mid1.status_code == 400
    assert r_mid1.json()["total_cost_usd"] == pytest.approx(0.002)
    r_mid_plan = cm.post("/api/distill/plan_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "solo", "batch_size": 1, "job_id": "solo_mid"})
    assert r_mid_plan.status_code == 200
    assert r_mid_plan.json()["spent_cost_usd"] == pytest.approx(0.002)
    assert r_mid_plan.json()["resumed_batches"] == 1
