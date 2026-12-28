"""Deterministic regression tests for YB-Distill v1.0.0 double-blind P0 & consensus closures."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from corpus_factory.adapters.base import IncrementalStopTracker
from corpus_factory.adapters.youtube import YouTubeAdapter
from corpus_factory.distill import (
    BUILTIN_LENSES,
    OutputTruncatedError,
    generate_mode_b_prompt,
    plan_creator_batches,
    render_custom_topic_skeleton,
    scan_domain_sync_status,
)
from corpus_factory.distill.core_sop import (
    compute_fusion_delta,
    extract_incremental_blocks_after,
    load_stale_state,
    parse_card_frontmatter,
    render_creator_card_markdown,
    save_fusion_state,
)
from corpus_factory.distill.llm_provider import LLMResponse, OpenAICompatibleProvider
from corpus_factory.distill.mode_a import distill_creator_batched_mode_a, run_incremental_fusion_mode_a
from corpus_factory.library import compute_agent_pack_stats, export_agent_knowledge_pack, write_raw_markdown_and_index
from corpus_factory.models import SubtitleSegment, WorkMetadata
from corpus_factory.paths import build_runtime_paths
from corpus_factory.web import create_app

HDR = {"Host": "127.0.0.1:18765"}


def test_p0_1_all_11_topics_full_rule_injection_anti_hallucination_and_temporal(tmp_path: Path) -> None:
    assert len(BUILTIN_LENSES) == 11
    for lid, lens in BUILTIN_LENSES.items():
        zh_rule = lens.render_rule_markdown("zh-CN")
        en_rule = lens.render_rule_markdown("en")
        assert "原片未提供" in zh_rule, lid
        assert "[2025-11]" in zh_rule, lid
        assert "Not provided in source" in en_rule, lid
        assert "[2025-11]" in en_rule, lid

        # Mode B injects FULL rule body (not just section titles!) across all 4 actions
        for action in ("distill_incremental", "fuse_incremental", "fuse_full", "single_breakdown"):
            p_zh = generate_mode_b_prompt(
                domain_dir=tmp_path / lid,
                media_archive_dir=tmp_path / "media",
                lens=lens,
                action=action,
                output_language="zh-CN",
            )
            assert "原片未提供" in p_zh, (lid, action)
            assert "踩坑与边界红线" in p_zh, (lid, action)
            p_en = generate_mode_b_prompt(
                domain_dir=tmp_path / lid,
                media_archive_dir=tmp_path / "media",
                lens=lens,
                action=action,
                output_language="en",
            )
            assert "Not provided in source" in p_en, (lid, action)
            assert "Pitfalls & Boundary Redlines" in p_en, (lid, action)

        # Mode A fusion prompt injects FULL rule text too
        fp_zh = lens.build_fusion_prompt("delta", output_language="zh-CN")
        fp_en = lens.build_fusion_prompt("delta", output_language="en")
        assert "原片未提供" in fp_zh and "踩坑与边界红线" in fp_zh
        assert "Not provided in source" in fp_en and "Pitfalls & Boundary Redlines" in fp_en


def test_p0_2_mode_b_single_binding_and_singles_sync_status(tmp_path: Path) -> None:
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"))
    lib_dir = app.state.config_store.get_corpus_library_dir()
    c = TestClient(app)

    work = WorkMetadata(
        platform="douyin",
        item_id="5120001",
        domain="coding_ai",
        creator_slug="_singles",
        work_type="video",
        canonical_url="https://www.douyin.com/video/5120001",
        harvest_scope="single",
        publish_date="20261228",
        title="单条绑定测试视频",
        user_note="重点核对命令参数",
        single_perspective="step_by_step_handout",
    )
    md_p = write_raw_markdown_and_index(
        corpus_library_dir=lib_dir,
        work=work,
        content_type="visual_demo",
        markdown_body="正文示例",
        keyframe_count=2,
    )
    kf_dir = lib_dir / "coding_ai" / "_singles" / "keyframes" / "5120001"
    kf_dir.mkdir(parents=True, exist_ok=True)
    (kf_dir / "kf_001_0ms.jpg").write_bytes(b"\xff\xd8\xff\xd9")
    uid = app.state.db.upsert_work(
        work,
        status="completed",
        content_type="visual_demo",
        keyframe_count=1,
        output_md_path=md_p.relative_to(lib_dir).as_posix(),
    )

    r_p = c.post(
        "/api/mode_b/prompt",
        headers=HDR,
        json={"domain": "coding_ai", "action": "single_breakdown", "work_uid": uid},
    )
    assert r_p.status_code == 200
    txt = r_p.json()["prompt"]
    assert uid in txt
    assert "5120001_精拆笔记.md" in txt
    assert "keyframes" in txt
    assert "visual_demo" in txt
    assert "重点核对命令参数" in txt
    assert "distilled_at: YYYY-MM-DD" in txt

    # Sync status scans _singles/ before and after distilled output lands
    st_before = scan_domain_sync_status(lib_dir / "coding_ai")
    assert st_before["counts"]["singles_total"] == 1
    assert st_before["counts"]["singles_distilled"] == 0
    assert st_before["counts"]["singles_pending"] == 1

    dist_dir = lib_dir / "coding_ai" / "_singles" / "distilled"
    dist_dir.mkdir(parents=True, exist_ok=True)
    (dist_dir / "20261228_5120001_精拆笔记.md").write_text(
        f"---\nwork_uid: {uid}\nitem_id: '5120001'\n---\n# ok\n",
        encoding="utf-8",
    )
    st_after = scan_domain_sync_status(lib_dir / "coding_ai")
    assert st_after["counts"]["singles_distilled"] == 1
    assert st_after["counts"]["singles_pending"] == 0


def test_p0_3_output_truncation_hard_intercept_keeps_cost_blocks_watermark(tmp_path: Path, monkeypatch) -> None:
    resp_mode = {"reason": "length", "content": "## 输出一半被截断"}

    class _TruncClient:
        def __init__(self, **_kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def post(self, _url, headers=None, json=None):
            assert json["max_tokens"] >= 4096
            return httpx.Response(
                200,
                json={
                    "choices": [{"finish_reason": resp_mode["reason"], "message": {"content": resp_mode["content"]}}],
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 4096},
                },
            )

    monkeypatch.setattr("corpus_factory.distill.llm_provider.httpx.Client", _TruncClient)
    prov = OpenAICompatibleProvider(
        {
            "llm": {
                "base_url": "https://api.example.com/v1",
                "model": "demo",
                "max_cost_per_run_usd": 5.0,
                "input_price_per_1m": 1.0,
                "output_price_per_1m": 2.0,
            }
        }
    )

    ck_dir = tmp_path / "ck"
    dom_dir = tmp_path / "dom"
    items = [{"item_id": "1", "publish_date": "20261220", "text": "hello world", "total_chars": 11}]

    for reason, content in (
        ("length", "## 截断内容"),
        ("content_filter", "## 被过滤内容"),
        ("stop", "## 示例\n```python\nprint(1)\n"),
    ):
        resp_mode["reason"] = reason
        resp_mode["content"] = content
        with pytest.raises(OutputTruncatedError):
            distill_creator_batched_mode_a(
                job_id=f"j_{reason}",
                creator_slug="c1",
                domain_dir=dom_dir,
                lens=BUILTIN_LENSES["coding_ai"],
                provider=prov,
                items=items,
                checkpoints_dir=ck_dir,
            )
        ck = json.loads((ck_dir / f"j_{reason}.json").read_text(encoding="utf-8"))
        assert ck["completed_batches"] == {}
        assert ck["total_cost_usd"] > 0
        assert not (dom_dir / "c1" / "distilled" / "c1_方法论与信号卡片.md").exists()

    # Fusion also aborts without writing _fusion_state.yaml
    card_dir = dom_dir / "c1" / "distilled"
    card_dir.mkdir(parents=True, exist_ok=True)
    (card_dir / "c1_方法论与信号卡片.md").write_text(
        render_creator_card_markdown(
            creator="c1", domain="dom", archetype="A", source_total_ready=1, deep_read_count=1,
            latest_publish_date="20261220", methodology_body="核心内容",
        ),
        encoding="utf-8",
    )
    resp_mode["reason"] = "length"
    resp_mode["content"] = "截断汇总"
    with pytest.raises(OutputTruncatedError):
        run_incremental_fusion_mode_a(domain_dir=dom_dir, lens=BUILTIN_LENSES["coding_ai"], provider=prov, fusion_mode="full")
    assert not (dom_dir / "_summary" / "_fusion_state.yaml").exists()


def test_p0_4_over_35_items_obey_user_batch_size_and_char_budget(tmp_path: Path) -> None:
    items_42 = [
        {
            "item_id": f"w{i:02d}",
            "publish_date": f"202612{max(1, 28 - i // 2):02d}",
            "title": f"课程 {i}",
            "total_chars": 9000,
            "text": "字" * 9000,
        }
        for i in range(42)
    ]
    plan = plan_creator_batches("big_creator", items_42, batch_size=5, max_chars_per_batch=24000)
    assert all(len(b) <= 5 for b in plan.batches)
    assert all(sum(it["total_chars"] for it in b) <= 24000 for b in plan.batches)
    assert len(plan.batches) >= 15


def test_p0_5_youtube_batch_subtitle_fast_path_and_backfill_quota(tmp_path: Path, monkeypatch) -> None:
    yt = YouTubeAdapter()
    monkeypatch.setattr(
        yt,
        "_run_ytdlp_json",
        lambda *_a, **_kw: {
            "entries": [
                {"id": "ytVid000001", "title": "old1", "upload_date": "20261201"},
                {"id": "ytVid000002", "title": "old2", "upload_date": "20261202"},
                {"id": "ytVid000003", "title": "new3", "upload_date": "20261203"},
                {"id": "ytVid000004", "title": "new4", "upload_date": "20261204"},
            ]
        },
    )
    tracker = IncrementalStopTracker(threshold=1, force_full_rescan=True, max_items=2)
    disc = yt.discover_works(
        "https://www.youtube.com/@demo",
        domain="coding_ai",
        creator_slug="yt_c",
        tracker=tracker,
        is_completed_fn=lambda iid: iid in {"ytVid000001", "ytVid000002"},
    )
    assert [w.item_id for w in disc.works] == ["ytVid000003", "ytVid000004"]

    # Fast-path skips download_media when subtitles exist during batch creator harvest
    dl_calls = {"n": 0}

    class _FakeYT(YouTubeAdapter):
        def discover_works(self, *_a, **_kw):
            from corpus_factory.adapters.base import DiscoveryResult

            return DiscoveryResult(
                works=[
                    WorkMetadata(
                        platform="youtube",
                        item_id="ytFast00001",
                        domain="coding_ai",
                        creator_slug="yt_fast",
                        work_type="video",
                        canonical_url="https://www.youtube.com/watch?v=ytFast00001",
                        title="有字幕视频",
                    )
                ],
                stop_reason="completed",
            )

        def fetch_subtitles_via_ytdlp(self, *_a, **_kw):
            return [SubtitleSegment(0.0, 2.0, "直接拉取字幕成功，无需下载视频或跑 Whisper。")]

        def download_media(self, *_a, **_kw):
            dl_calls["n"] += 1
            raise AssertionError("Should not download video when subtitle fast-path succeeds!")

    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud_yt"))
    fake_yt = _FakeYT()
    monkeypatch.setattr(
        "corpus_factory.web.app.build_adapter_registry",
        lambda **_kw: {"youtube": fake_yt},
    )
    c = TestClient(app)
    r_hv = c.post(
        "/api/creators/harvest",
        headers=HDR,
        json={"url": "https://www.youtube.com/@yt_fast", "domain": "coding_ai", "creator_name": "yt_fast"},
    )
    assert r_hv.status_code == 200
    assert dl_calls["n"] == 0
    rec = app.state.db.get_by_item_id("ytFast00001", domain="coding_ai")
    assert rec is not None and rec["subtitle_source"] == "subtitle_direct"


def test_p0_6_stop_event_reset_and_bat_safe_restart(tmp_path: Path) -> None:
    class _OkLLM(OpenAICompatibleProvider):
        def chat_text(self, *_a, **_kw) -> LLMResponse:
            return LLMResponse("## 要点\n- 正常完成。", 10, 10, 0.0001, "ok", False)

    app = create_app(
        runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud_stop"),
        llm_provider_factory=lambda _c: _OkLLM({"llm": {"base_url": "https://api.example.com/v1", "model": "ok"}}),
    )
    c = TestClient(app)
    # Trigger stop_event, then run single distill -> must reset stop_event and succeed
    app.state.proc_manager.stop_event.set()
    r = c.post(
        "/api/distill/run_single",
        headers=HDR,
        json={"domain": "coding_ai", "source_markdown": "测试底稿正文", "content_type": "speech_standard"},
    )
    assert r.status_code == 200
    assert not app.state.proc_manager.stop_event.is_set()

    # Verify both dev scripts NEVER kill generic python processes
    repo_root = Path(__file__).resolve().parents[1]
    for script_name in ("本地热测启动.bat", "run_dev.bat"):
        sp = repo_root / script_name
        assert sp.is_file(), script_name
        txt = sp.read_text(encoding="utf-8")
        assert "pythonw?" not in txt, f"{script_name} must not kill arbitrary python processes"
        assert "yb-distill" in txt
        assert "18766" in txt


def test_b1_b2_b3_b4_agent_pack_stale_tracking_skeleton_and_bilingual_logs(tmp_path: Path) -> None:
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud_b"))
    lib_dir = app.state.config_store.get_corpus_library_dir()
    c = TestClient(app)

    dom_dir = lib_dir / "coding_ai"
    sum_dir = dom_dir / "_summary"
    sum_dir.mkdir(parents=True, exist_ok=True)
    # Old incremental BEFORE full baseline (must be excluded), full baseline, AND newer incremental (MUST be included!)
    (sum_dir / "coding_ai_增量融合_20261210_000001.md").write_text("---\nfusion_mode: incremental\n---\n# 旧增量\nOLD_INC", encoding="utf-8")
    (sum_dir / "coding_ai_全量总库_20261215_000002.md").write_text("---\nfusion_mode: full\n---\n# 全量基线\nFULL_BASE", encoding="utf-8")
    (sum_dir / "coding_ai_增量融合_20261220_000003.md").write_text("---\nfusion_mode: incremental\n---\n# 新增量\nNEW_INC_KEPT", encoding="utf-8")

    # Seed raw + creator card with EN headings
    work = WorkMetadata(
        platform="youtube",
        item_id="src001",
        domain="coding_ai",
        creator_slug="alice",
        work_type="video",
        canonical_url="https://www.youtube.com/watch?v=src001",
        harvest_scope="creator",
        publish_date="20261220",
        title="Source Video One",
    )
    md_p = write_raw_markdown_and_index(corpus_library_dir=lib_dir, work=work, content_type="speech_standard", markdown_body="body")
    uid = app.state.db.upsert_work(work, status="completed", content_type="speech_standard", output_md_path=md_p.relative_to(lib_dir).as_posix())

    card_dir = dom_dir / "alice" / "distilled"
    card_dir.mkdir(parents=True, exist_ok=True)
    (card_dir / "alice_方法论与信号卡片.md").write_text(
        "---\ncreator: alice\ndomain: coding_ai\nlatest_publish_date: '20261220'\ncovered_item_ids:\n- src001\n---\n\n"
        "# alice Card\n\n## Core\n- Rule A\n\n## Recent Window Snapshot\n- Temp note\n\n"
        "## Incremental Update Log\n### [20261220 Incremental | publish_date: 20261201->20261220]\nNew delta point\n- Source Work IDs: src001\n",
        encoding="utf-8",
    )
    save_fusion_state(sum_dir, {"last_updated": "2026-12-20", "creators": {"alice": {"fused_latest_publish_date": "20261201", "fused_log_block_count": 0, "fused_covered_item_ids": []}}})

    # B4: EN Incremental Update Log & Source Work IDs parsed cleanly!
    blocks = extract_incremental_blocks_after((card_dir / "alice_方法论与信号卡片.md").read_text(encoding="utf-8"), "20261201")
    assert len(blocks) == 1 and "New delta point" in blocks[0]["body"]
    delta, _ = compute_fusion_delta(dom_dir)
    assert len(delta.updated_creators) == 1

    # B1: Dual-tier Agent pack keeps FULL_BASE + NEW_INC_KEPT, drops OLD_INC, strips EN incremental log, includes Source Index
    compact_bytes, compact_name = export_agent_knowledge_pack(corpus_library_dir=lib_dir, domain="coding_ai", tier="compact")
    compact_txt = compact_bytes.decode("utf-8")
    assert "Agent_Rules_Compact.md" in compact_name
    assert "FULL_BASE" in compact_txt and "NEW_INC_KEPT" in compact_txt
    assert "OLD_INC" not in compact_txt
    assert "alice Card" not in compact_txt
    assert "来源作品索引" in compact_txt and "src001" in compact_txt

    full_stats = compute_agent_pack_stats(corpus_library_dir=lib_dir, domain="coding_ai", tier="full")
    compact_stats = compute_agent_pack_stats(corpus_library_dir=lib_dir, domain="coding_ai", tier="compact")
    assert full_stats["doc_count"] > compact_stats["doc_count"]
    assert full_stats["estimated_tokens"] > compact_stats["estimated_tokens"]
    assert "New delta point" not in export_agent_knowledge_pack(corpus_library_dir=lib_dir, domain="coding_ai", tier="full")[0].decode("utf-8")

    # B2: Deleting source work marks creator card & summary stale
    r_del = c.post("/api/items/delete", headers=HDR, json={"work_uid": uid})
    assert r_del.status_code == 200
    stale = load_stale_state(sum_dir)
    assert stale["summary_stale"] is True
    assert "alice" in stale["stale_creators"]
    tree = c.get("/api/library/tree").json()["tree"]
    dom_node = next(t for t in tree if t["domain"] == "coding_ai")
    assert dom_node["stale_summary"] is True
    assert "alice" in dom_node["stale_creators"]

    # B3: New custom topic initializes rule skeleton automatically
    sk = render_custom_topic_skeleton("咖啡烘焙", ui_lang="zh-CN")
    r_nd = c.post("/api/domains", headers=HDR, json={"slug": "coffee_roast", "label": "咖啡烘焙", "lens_id": "general_inbox", "rule_markdown": sk})
    assert r_nd.status_code == 200
    assert (lib_dir / "coffee_roast" / "_domain_lens.md").is_file()
    assert "原片未提供" in (lib_dir / "coffee_roast" / "_domain_lens.md").read_text(encoding="utf-8")

    # C: All 4 README screenshots exist and have 4 distinct SHA-256 hashes
    assets_dir = Path(__file__).resolve().parents[1] / "docs" / "assets"
    shas = {
        hashlib.sha256((assets_dir / fn).read_bytes()).hexdigest()
        for fn in ("ui_overview.png", "ui_visual_demo.png", "ui_dual_mode_distill.png", "ui_library_reader.png")
    }
    assert len(shas) == 4


def test_codex_signoff_h01_strict_uid_binding_and_required_work_uid(tmp_path: Path) -> None:
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud_h01"))
    lib_dir = app.state.config_store.get_corpus_library_dir()
    c = TestClient(app)

    # Empty work_uid on single_breakdown MUST return HTTP 400 (no silent fallback)
    r_miss = c.post("/api/mode_b/prompt", headers=HDR, json={"domain": "coding_ai", "action": "single_breakdown"})
    assert r_miss.status_code == 400
    assert r_miss.json()["code"] == "WORK_UID_REQUIRED"

    # Two distinct UIDs sharing the same item_id MUST NOT cross-match as distilled
    raw_dir = lib_dir / "coding_ai" / "_singles" / "raw"
    dist_dir = lib_dir / "coding_ai" / "_singles" / "distilled"
    raw_dir.mkdir(parents=True, exist_ok=True)
    dist_dir.mkdir(parents=True, exist_ok=True)
    (raw_dir / "20261228_42.md").write_text(
        "---\nwork_uid: UID_A\nitem_id: '42'\ntitle: Item A\n---\n# Item A\n",
        encoding="utf-8",
    )
    (dist_dir / "20261228_42_精拆笔记.md").write_text(
        "---\nwork_uid: UID_B\nitem_id: '42'\ntitle: Item B\n---\n# Item B\n",
        encoding="utf-8",
    )
    st = scan_domain_sync_status(lib_dir / "coding_ai")
    raw_row = next(it for it in st["singles"]["items"] if it["work_uid"] == "UID_A")
    assert raw_row["status"] == "pending"
    assert st["counts"]["singles_pending"] == 1


def test_codex_signoff_h02_single_item_over_budget_enforced(tmp_path: Path) -> None:
    items_big = [
        {"item_id": f"big{i:02d}", "publish_date": "20261228", "title": f"Big {i}", "total_chars": 24001, "text": "A" * 24001}
        for i in range(42)
    ]
    plan = plan_creator_batches("c_big", items_big, batch_size=5, max_chars_per_batch=24000)
    assert all(sum(it["total_chars"] for it in b) <= 24000 for b in plan.batches)
    assert len(plan.batches) >= 42

    items_sheets = [
        {"item_id": "s9", "publish_date": "20261228", "title": "9 sheets", "total_chars": 500, "text": "x" * 500, "contact_sheet_count": 9}
    ]
    with pytest.raises(ValueError, match="视觉拼图数"):
        plan_creator_batches("c_sheets", items_sheets, batch_size=5, max_sheets_per_batch=8)


def test_codex_signoff_h03_content_filter_empty_and_endpoint_cost_ledger(tmp_path: Path, monkeypatch) -> None:
    class _CFClient:
        def __init__(self, **_kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def post(self, _url, headers=None, json=None):
            return httpx.Response(
                200,
                json={
                    "choices": [{"finish_reason": "content_filter", "message": {"content": ""}}],
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 1000},
                },
            )

    monkeypatch.setattr("corpus_factory.distill.llm_provider.httpx.Client", _CFClient)
    prov = OpenAICompatibleProvider(
        {"llm": {"base_url": "https://api.example.com/v1", "model": "demo", "input_price_per_1m": 1.0, "output_price_per_1m": 2.0}}
    )
    with pytest.raises(OutputTruncatedError) as exc_info:
        prov.chat_text("hello")
    assert exc_info.value.finish_reason == "content_filter"
    assert exc_info.value.incurred is True
    assert exc_info.value.actual_cost_usd > 0

    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud_h03"), llm_provider_factory=lambda _c: prov)
    c = TestClient(app)
    r_single = c.post(
        "/api/distill/run_single",
        headers=HDR,
        json={"domain": "coding_ai", "content_type": "speech_standard", "source_markdown": "示例正文"},
    )
    assert r_single.status_code == 422
    assert r_single.json()["code"] == "OUTPUT_TRUNCATED"
    assert r_single.json()["actual_cost_usd"] > 0

    lib_dir = app.state.config_store.get_corpus_library_dir()
    card_dir = lib_dir / "coding_ai" / "alice" / "distilled"
    card_dir.mkdir(parents=True, exist_ok=True)
    (card_dir / "alice_方法论与信号卡片.md").write_text(
        render_creator_card_markdown(
            creator="alice", domain="coding_ai", archetype="A", source_total_ready=1,
            deep_read_count=1, latest_publish_date="20261220", methodology_body="Core",
        ),
        encoding="utf-8",
    )
    r_fuse = c.post("/api/distill/fuse", headers=HDR, json={"domain": "coding_ai", "fusion_mode": "full"})
    assert r_fuse.status_code == 422
    assert r_fuse.json()["code"] == "OUTPUT_TRUNCATED"
    assert r_fuse.json()["actual_cost_usd"] > 0

    ledger = app.state.paths.checkpoints_dir / "truncation_cost_ledger.jsonl"
    assert ledger.is_file()
    lines = [json.loads(ln) for ln in ledger.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert {ln["kind"] for ln in lines} >= {"single_distill", "fusion"}


def test_codex_signoff_h04_stale_state_corruption_and_safe_clear(tmp_path: Path) -> None:
    from corpus_factory.distill.core_sop import clear_stale_for_creator, clear_stale_summary, load_stale_state, mark_derived_stale_for_item, save_fusion_state

    dom_dir = tmp_path / "coding_ai"
    sum_dir = dom_dir / "_summary"
    sum_dir.mkdir(parents=True, exist_ok=True)
    (sum_dir / "_stale_state.yaml").write_text("[invalid yaml", encoding="utf-8")
    corrupt = load_stale_state(sum_dir)
    assert corrupt["summary_stale"] is True and corrupt.get("corrupt") is True

    # Reset valid state and test deletion -> incremental append MUST NOT clear stale
    (sum_dir / "_stale_state.yaml").unlink()
    card_dir = dom_dir / "alice" / "distilled"
    card_dir.mkdir(parents=True, exist_ok=True)
    (card_dir / "alice_方法论与信号卡片.md").write_text(
        render_creator_card_markdown(
            creator="alice", domain="coding_ai", archetype="A", source_total_ready=1,
            deep_read_count=1, latest_publish_date="20261220", methodology_body="Old gone rule",
            covered_item_ids=["gone"],
        ),
        encoding="utf-8",
    )
    save_fusion_state(sum_dir, {"last_updated": "2026-12-20", "creators": {"alice": {"fused_latest_publish_date": "20261220", "fused_log_block_count": 0, "fused_covered_item_ids": ["gone"]}}})
    mark_derived_stale_for_item(dom_dir, creator_slug="alice", item_id="gone", action="deleted")
    assert clear_stale_for_creator(dom_dir, "alice", full_rebuild=False, remaining_covered_ids={"gone", "new"}) is False
    assert "alice" in load_stale_state(sum_dir)["stale_creators"]
    assert clear_stale_summary(dom_dir, fusion_mode="incremental") is False
    assert clear_stale_summary(dom_dir, fusion_mode="full") is False  # creator still stale!
    assert clear_stale_for_creator(dom_dir, "alice", full_rebuild=True, remaining_covered_ids={"new"}) is True
    assert clear_stale_summary(dom_dir, fusion_mode="full") is True
    assert load_stale_state(sum_dir)["summary_stale"] is False


def test_codex_signoff_h05_m01_m02_m03_m04_m05_m06(tmp_path: Path, monkeypatch) -> None:
    from corpus_factory.distill.core_sop import count_incremental_blocks, save_fusion_state
    from corpus_factory.library.agent_pack_exporter import select_latest_summary_chain
    from corpus_factory.security import PathTraversalError

    # H05: Both launch scripts strictly check app_id + instance_id + listening PID (no $isYb -or $ownMatch)
    root = Path(__file__).resolve().parents[1]
    for script_name in ("本地热测启动.bat", "run_dev.bat"):
        txt = (root / script_name).read_text(encoding="utf-8")
        assert "$isYb -or $ownMatch" not in txt
        assert "$healthInstId -eq $instId" in txt
        assert "$pids -contains $instPid" in txt

    # M01: English card updated incrementally twice MUST NOT duplicate old log blocks
    class _OkLLM(OpenAICompatibleProvider):
        def chat_text(self, *_a, **_kw) -> LLMResponse:
            return LLMResponse("## Core\n- Point.\n\n## Recent Window Snapshot\n- Latest snap", 10, 10, 0.0001, "ok", False)

    dom_en = tmp_path / "en_dom"
    card_en_dir = dom_en / "bob" / "distilled"
    card_en_dir.mkdir(parents=True, exist_ok=True)
    card_en = card_en_dir / "bob_方法论与信号卡片.md"
    card_en.write_text(
        "---\ncreator: bob\ndomain: en_dom\ncreator_archetype: A\nsource_total_ready: 1\ndeep_read_count: 1\n"
        "latest_publish_date: '20261201'\ncovered_item_ids:\n- b1\n---\n\n# bob\n\n## Core\n- Base\n\n"
        "## Recent Window Snapshot\n- Old snap\n\n## Incremental Update Log\n\n"
        "### [20261201 Incremental | publish_date: 20261101->20261201]\n- Old delta\n- Source Work IDs: b1\n",
        encoding="utf-8",
    )
    res_en = distill_creator_batched_mode_a(
        job_id="j_en_inc_1", creator_slug="bob", domain_dir=dom_en, lens=BUILTIN_LENSES["coding_ai"],
        provider=_OkLLM({"llm": {"base_url": "https://api.example.com/v1", "model": "ok"}}),
        items=[{"item_id": "b2", "publish_date": "20261210", "title": "New", "text": "hello", "total_chars": 5}],
        checkpoints_dir=tmp_path / "ck_en", output_language="en", incremental_from_date="20261201",
    )
    updated_txt = Path(res_en["card_path"]).read_text(encoding="utf-8")
    assert updated_txt.count("Old delta") == 1
    assert "Old snap" not in updated_txt
    assert count_incremental_blocks(updated_txt) == 2

    # M02: Same-second summaries ordered by created_at / mtime_ns, NOT random UUID hex
    sum_m02 = tmp_path / "m02" / "_summary"
    sum_m02.mkdir(parents=True, exist_ok=True)
    f_full = sum_m02 / "coding_ai_全量总库_20261228_120000_ffff1111.md"
    f_inc = sum_m02 / "coding_ai_增量融合_20261228_120000_00002222.md"
    f_full.write_text("---\nfusion_mode: full\ncreated_at: '2026-12-28T12:00:00.100000+00:00'\n---\n# FULL\nBase\n", encoding="utf-8")
    f_inc.write_text("---\nfusion_mode: incremental\ncreated_at: '2026-12-28T12:00:00.900000+00:00'\n---\n# INC\nDelta\n", encoding="utf-8")
    chain = select_latest_summary_chain(sum_m02)
    assert [p.name for p in chain] == [f_full.name, f_inc.name]

    # M03: YouTube completed seed works do NOT consume max_items quota
    yt = YouTubeAdapter()
    monkeypatch.setattr(
        yt,
        "_run_ytdlp_json",
        lambda *_a, **_kw: {
            "entries": [
                {"id": "ytNew000003", "title": "n3", "upload_date": "20261203"},
                {"id": "ytNew000004", "title": "n4", "upload_date": "20261204"},
            ]
        },
    )
    seed_old = [
        WorkMetadata(platform="youtube", item_id="ytOld000001", domain="coding_ai", creator_slug="c", work_type="video", canonical_url="https://www.youtube.com/watch?v=ytOld000001"),
        WorkMetadata(platform="youtube", item_id="ytOld000002", domain="coding_ai", creator_slug="c", work_type="video", canonical_url="https://www.youtube.com/watch?v=ytOld000002"),
    ]
    tracker = IncrementalStopTracker(threshold=1, force_full_rescan=True, max_items=2)
    disc = yt.discover_works(
        "https://www.youtube.com/@demo", domain="coding_ai", creator_slug="c", tracker=tracker,
        is_completed_fn=lambda iid: iid in {"ytOld000001", "ytOld000002"}, seed_works=seed_old,
    )
    assert [w.item_id for w in disc.works] == ["ytNew000003", "ytNew000004"]

    # M04: Direct redownload resets stop_event
    from fixtures_media import make_synthetic_silent_multistate_video

    mp4 = make_synthetic_silent_multistate_video(tmp_path / "dl.mp4", duration_sec=2)
    app = create_app(
        runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud_m04"),
        redownload_resolver=lambda u: WorkMetadata(
            platform="douyin", item_id="90001", domain="coding_ai", creator_slug="_singles",
            work_type="video", canonical_url="https://www.douyin.com/video/90001", video_url=str(mp4),
        ),
    )
    w_m04 = WorkMetadata(platform="douyin", item_id="90001", domain="coding_ai", creator_slug="_singles", work_type="video", canonical_url="https://www.douyin.com/video/90001", harvest_scope="single")
    uid_m04 = app.state.db.upsert_work(w_m04, status="completed")
    app.state.proc_manager.stop_all()
    assert app.state.proc_manager.stop_event.is_set()
    c = TestClient(app)
    r_dl = c.post("/api/items/90001/redownload_media", headers=HDR, json={"work_uid": uid_m04})
    assert r_dl.status_code == 200, r_dl.text
    assert not app.state.proc_manager.stop_event.is_set()

    # M05: Boundary validation helper blocks paths outside base dir
    from corpus_factory.library.agent_pack_exporter import _safe_read_text

    outside = tmp_path / "secret.md"
    outside.write_text("SECRET", encoding="utf-8")
    with pytest.raises(PathTraversalError):
        _safe_read_text(outside, (tmp_path / "safe_dom").resolve(), "secret.md")

    # M06: plan_batched exposes max_output_tokens_per_batch == 4096 and upper-bound cost >= typical
    lib_m06 = app.state.config_store.get_corpus_library_dir()
    r_dir = lib_m06 / "coding_ai" / "evan" / "raw"
    r_dir.mkdir(parents=True, exist_ok=True)
    (r_dir / "20261220_e1.md").write_text("---\nitem_id: e1\npublish_date: '20261220'\ntitle: E1\ncontent_status: ready\n---\n\nText body\n", encoding="utf-8")
    rp = c.post("/api/distill/plan_batched", headers=HDR, json={"domain": "coding_ai", "mode": "new_creators", "batch_size": 2})
    assert rp.status_code == 200
    pj = rp.json()
    assert pj["max_output_tokens_per_batch"] == 4096
    assert pj["remaining_estimated_cost_usd"] >= pj["typical_estimated_cost_usd"]
