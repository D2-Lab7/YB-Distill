"""Unit & API tests for YB-Distill v1.0.0 upgrades: 10 topics, Agent pack export, onboarding, auto-slug, overview, and Codex audit closures."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from corpus_factory.config import ConfigStore, default_config_dict
from corpus_factory.distill.core_sop import format_incremental_log_entry, render_creator_card_markdown, save_fusion_state
from corpus_factory.distill.llm_provider import LLMResponse, OpenAICompatibleProvider
from corpus_factory.distill.mode_b import scan_domain_sync_status
from corpus_factory.library.agent_pack_exporter import export_agent_knowledge_pack
from corpus_factory.models import WorkMetadata
from corpus_factory.paths import build_runtime_paths
from corpus_factory.security import PathTraversalError
from corpus_factory.web import create_app

HDR = {"Host": "127.0.0.1:18765"}


def test_default_config_has_11_starter_topics(tmp_path: Path) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    cfg = default_config_dict(paths)
    domains = cfg["domains"]
    assert len(domains) == 11
    labels = [d["label"] for d in domains]
    assert labels == [
        "通用干货与随手收藏",
        "编程开发与 AI 工程",
        "金融投研与商业分析",
        "电商运营与营销增长",
        "软件产品与界面拆解",
        "数码硬件与选购避坑",
        "职场技能与效率工具",
        "备考考证与外语精学",
        "美食菜谱与料理复刻",
        "健身康复与健康管理",
        "人文社科与深度播客",
    ]
    assert cfg["onboarding_done"] is False
    assert cfg["preferred_distill_mode"] == "copy_prompt"
    assert cfg["ui_language"] == "zh-CN"


def test_onboarding_persistence_and_legacy_wizard_compat(tmp_path: Path) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    paths.config_path.parent.mkdir(parents=True, exist_ok=True)
    paths.config_path.write_text(yaml.safe_dump({"wizard_completed": True}), encoding="utf-8")

    store = ConfigStore(paths)
    pub = store.get_public()
    assert pub["onboarding_done"] is True
    assert pub["wizard_completed"] is True

    updated = store.update({"onboarding_done": False, "preferred_distill_mode": "api_auto"})
    assert updated["onboarding_done"] is False
    assert updated["wizard_completed"] is False
    assert updated["preferred_distill_mode"] == "api_auto"

    with pytest.raises(ValueError):
        store.update({"preferred_distill_mode": "invalid_mode"})


def test_agent_pack_export_merges_purifies_bom_fences_and_blocks_traversal(tmp_path: Path) -> None:
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"))
    lib_dir = app.state.config_store.get_corpus_library_dir()
    c = TestClient(app)

    r_empty = c.get("/api/library/export_agent_pack?scope=topic&domain=coding_ai")
    assert r_empty.status_code == 404

    sum_dir = lib_dir / "coding_ai" / "_summary"
    sum_dir.mkdir(parents=True, exist_ok=True)
    # BOM + YAML frontmatter + code fence containing '# comment' (must stay untouched!)
    (sum_dir / "coding_ai_全量总库_20261227_1.md").write_text(
        "\ufeff---\nfusion_mode: full\n---\n\n# 总库核心共识\n\n- 关键规则：先去噪再喂给 Agent。\n\n```python\n# not a heading\nprint(1)\n```\n",
        encoding="utf-8",
    )
    (sum_dir / "coding_ai_增量融合_20261220_old.md").write_text(
        "---\nfusion_mode: incremental\n---\n\n# 旧增量历史\n\n应被最新全量总库替代。\n",
        encoding="utf-8",
    )
    inc = format_incremental_log_entry(
        log_date="20261220",
        old_date="20261201",
        new_date="20261220",
        summary_body="这是冗长的历史过程流水，不应该出现在 Agent 投喂包中。",
        source_item_ids=["old_log_99"],
    )
    card_md = render_creator_card_markdown(
        creator="老林",
        domain="coding_ai",
        archetype="A",
        source_total_ready=5,
        deep_read_count=5,
        latest_publish_date="20261220",
        methodology_body="## 核心参数\n- 上下文控制 8k–25k tokens。\n",
        incremental_entries=[inc],
    )
    card_dir = lib_dir / "coding_ai" / "老林" / "distilled"
    card_dir.mkdir(parents=True, exist_ok=True)
    (card_dir / "老林_方法论与信号卡片.md").write_text(card_md, encoding="utf-8")

    # Include real single distilled note!
    s_dist = lib_dir / "coding_ai" / "_singles" / "distilled"
    s_dist.mkdir(parents=True, exist_ok=True)
    (s_dist / "20261224_yt1_精拆笔记.md").write_text(
        "---\nitem_id: yt1\n---\n\n# 单条精拆示例\n\n- 单条要点：先验证边界。\n",
        encoding="utf-8",
    )

    r_ok = c.get("/api/library/export_agent_pack?scope=topic&domain=coding_ai")
    assert r_ok.status_code == 200
    assert "text/markdown" in r_ok.headers["content-type"]
    assert "Agent_Knowledge_Pack.md" in r_ok.headers["content-disposition"]
    body = r_ok.content.decode("utf-8")
    assert "## 目录" in body
    assert "总库核心共识" in body
    assert "旧增量历史" not in body  # M04 dedup: only latest full summary
    assert "# not a heading" in body  # fenced code block heading preserved!
    assert "8k–25k tokens" in body
    assert "单条要点：先验证边界。" in body
    assert "## 增量更新日志" not in body
    assert "这是冗长的历史过程流水" not in body
    assert "fusion_mode: full" not in body

    r_doc = c.get("/api/library/export_agent_pack?scope=doc&doc=coding_ai/老林/distilled/老林_方法论与信号卡片.md")
    assert r_doc.status_code == 200
    doc_body = r_doc.content.decode("utf-8")
    assert "8k–25k tokens" in doc_body
    assert "这是冗长的历史过程流水" not in doc_body

    abs_win = chr(67) + ":\\Windows"
    abs_win_slash = chr(67) + ":/Windows/win.ini"
    for bad_dom in ("../etc", "..", "a/b", "CON", abs_win, "bad..slug"):
        r_bad = c.get("/api/library/export_agent_pack", params={"scope": "topic", "domain": bad_dom})
        assert r_bad.status_code in (400, 403)
    for bad_doc in ("../secret.md", abs_win_slash, "coding_ai/../../x.md"):
        r_bad = c.get("/api/library/export_agent_pack", params={"scope": "doc", "doc": bad_doc})
        assert r_bad.status_code in (400, 403)

    with pytest.raises(PathTraversalError):
        export_agent_knowledge_pack(corpus_library_dir=lib_dir, domain="../escape", scope="topic")


def test_creator_auto_slug_collision_guard_and_full_fusion_and_empty_guard(tmp_path: Path) -> None:
    calls = {"n": 0}

    class _FakeLLM(OpenAICompatibleProvider):
        def chat_text(self, *_a, **_kw) -> LLMResponse:
            calls["n"] += 1
            return LLMResponse("## 精拆结论\n\n- 关键步骤已提炼。\n", 10, 10, 0.0002, "fake", False)

    class _FakeDouyin:
        def fetch_creator_pages(self, *_a, **_kw):
            yield {"status_code": 0, "has_more": False, "aweme_list": []}

    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    app = create_app(
        runtime_paths=paths,
        douyin_transport=_FakeDouyin(),
        llm_provider_factory=lambda _c: _FakeLLM({"llm": {"base_url": "http://127.0.0.1:9999/v1", "model": "fake"}}),
    )
    lib_dir = app.state.config_store.get_corpus_library_dir()
    c = TestClient(app)

    # H03: Same display name for TWO distinct accounts MUST generate distinct slugs!
    r_h1 = c.post(
        "/api/creators/harvest",
        headers=HDR,
        json={"url": "https://www.douyin.com/user/MS4wLjABAAAA_TEST01", "domain": "coding_ai", "creator_name": "同名博主"},
    )
    r_h2 = c.post(
        "/api/creators/harvest",
        headers=HDR,
        json={"url": "https://www.douyin.com/user/MS4wLjABAAAA_TEST02", "domain": "coding_ai", "creator_name": "同名博主"},
    )
    assert r_h1.status_code == 200 and r_h2.status_code == 200
    assert r_h1.json()["creator_slug"] != r_h2.json()["creator_slug"]
    assert "同名博主" in r_h1.json()["creator_slug"]

    # H01: Full fusion returns 200 with real cost_usd (no AttributeError!)
    card_dir = lib_dir / "coding_ai" / "alice" / "distilled"
    card_dir.mkdir(parents=True, exist_ok=True)
    inc1 = format_incremental_log_entry(log_date="20261220", old_date="20261220", new_date="20261220", summary_body="同日新增块", source_item_ids=["a1", "a2"])
    (card_dir / "alice_方法论与信号卡片.md").write_text(
        render_creator_card_markdown(
            creator="alice",
            domain="coding_ai",
            archetype="A",
            source_total_ready=2,
            deep_read_count=2,
            latest_publish_date="20261220",
            methodology_body="## 方法\n- 要点。\n",
            covered_item_ids=["a1", "a2"],
            incremental_entries=[inc1],
        ),
        encoding="utf-8",
    )
    r_full = c.post("/api/distill/fuse", headers=HDR, json={"domain": "coding_ai", "fusion_mode": "full"})
    assert r_full.status_code == 200
    assert r_full.json()["fused"] is True
    assert r_full.json()["cost_usd"] == pytest.approx(0.0002)

    # M01: Same-day new covered item marks creator as "updated" (待汇总) in sync scan!
    save_fusion_state(
        lib_dir / "coding_ai" / "_summary",
        {"last_updated": "20261220", "creators": {"alice": {"fused_latest_publish_date": "20261220", "fused_log_block_count": 0, "fused_covered_item_ids": ["a1"]}}},
    )
    sync = scan_domain_sync_status(lib_dir / "coding_ai")
    alice_sync = next(x for x in sync["creators"] if x["creator"] == "alice")
    assert alice_sync["status"] == "updated"

    # H02: Empty speech text MUST fail loud with ZERO LLM calls!
    calls_before = calls["n"]
    w_empty = WorkMetadata(
        platform="youtube",
        item_id="ytEmpty001",
        domain="coding_ai",
        creator_slug="_singles",
        work_type="video",
        canonical_url="https://www.youtube.com/watch?v=ytEmpty001",
        publish_date="20261224",
        harvest_scope="single",
        title="空正文测试",
    )
    empty_md = lib_dir / "coding_ai" / "_singles" / "raw" / "20261224_ytEmpty001.md"
    empty_md.parent.mkdir(parents=True, exist_ok=True)
    empty_md.write_text("---\nitem_id: ytEmpty001\n---\n\n", encoding="utf-8")
    app.state.db.upsert_work(w_empty, status="completed", content_type="speech_standard", output_md_path=empty_md.relative_to(lib_dir).as_posix())
    uid_empty = app.state.db.get_by_item_id("ytEmpty001", domain="coding_ai")["work_uid"]
    r_emp_run = c.post("/api/distill/run_single", headers=HDR, json={"domain": "coding_ai", "work_uid": uid_empty})
    assert r_emp_run.status_code == 400
    assert calls["n"] == calls_before

    # Valid single note + overview reports corrupt checkpoint loudly (M02)
    w_ok = WorkMetadata(
        platform="youtube",
        item_id="ytAutoDist1",
        domain="coding_ai",
        creator_slug="_singles",
        work_type="video",
        canonical_url="https://www.youtube.com/watch?v=ytAutoDist1",
        publish_date="20261224",
        harvest_scope="single",
        title="单条自动读取原文测试",
    )
    raw_md = lib_dir / "coding_ai" / "_singles" / "raw" / "20261224_ytAutoDist1.md"
    raw_md.write_text("---\nitem_id: ytAutoDist1\n---\n\n这是需要被自动读取的视频底稿。\n", encoding="utf-8")
    app.state.db.upsert_work(w_ok, status="completed", content_type="speech_standard", output_md_path=raw_md.relative_to(lib_dir).as_posix())
    work_uid = app.state.db.get_by_item_id("ytAutoDist1", domain="coding_ai")["work_uid"]

    parents_dir = paths.checkpoints_dir / "parents"
    parents_dir.mkdir(parents=True, exist_ok=True)
    (parents_dir / "batch_incomplete_1.json").write_text(
        json.dumps({"job_id": "batch_incomplete_1", "domain": "coding_ai", "mode": "incremental", "committed": False, "budget_exhausted": False, "completed_batches": {"batch_001": "ok"}, "total_batches": 3, "batch_size": 2}),
        encoding="utf-8",
    )
    (parents_dir / "batch_corrupt.json").write_text("{broken json", encoding="utf-8")

    ov = c.get("/api/distill/overview?domain=coding_ai").json()
    assert len(ov["singles"]) == 1  # empty-text single excluded!
    assert len(ov["incomplete_jobs"]) == 1
    assert len(ov["corrupt_jobs"]) == 1

    # M06: Estimate uses full prompt + planned output tokens (1200 for text)
    est = c.post("/api/distill/estimate", headers=HDR, json={"work_uid": work_uid, "domain": "coding_ai", "perspective": "domain_lens"})
    assert est.status_code == 200
    assert est.json()["estimate"]["output_tokens"] == 1200

    run = c.post("/api/distill/run_single", headers=HDR, json={"domain": "coding_ai", "work_uid": work_uid, "perspective": "domain_lens"})
    assert run.status_code == 200
    assert (lib_dir / run.json()["saved_rel_path"]).is_file()
