"""Gate 1 unit tests: SOP v3 kernel, 5 preset lenses, custom lens, 6 perspectives, fusion watermark Fail-Loud."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from corpus_factory.distill import (
    BUILTIN_LENSES,
    NO_VLM_YELLOW_BANNER,
    SINGLE_PERSPECTIVES,
    UI_UX_REQUIRED_SECTIONS,
    MissingIncrementalLogError,
    OpenAICompatibleProvider,
    VisualModelRequiredError,
    advance_fusion_watermark,
    build_custom_lens_markdown,
    compose_2x2_contact_sheets,
    compute_fusion_delta,
    detect_creator_archetype,
    distill_single_work_mode_a,
    generate_mode_b_prompt,
    get_lens_for_domain,
    plan_creator_batches,
    scan_domain_sync_status,
)
from corpus_factory.distill.core_sop import (
    format_incremental_log_entry,
    render_creator_card_markdown,
    save_fusion_state,
)
from corpus_factory.media.base import KeyframeRecord


def test_eleven_builtin_lenses_and_default_domains_exist() -> None:
    assert len(BUILTIN_LENSES) == 11
    names = {l.name for l in BUILTIN_LENSES.values()}
    expected = {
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
    }
    assert expected == names
    for lens in BUILTIN_LENSES.values():
        assert lens.name_en
        assert "强制保留量化与具体锚点" in lens.default_markdown_zh
        assert "客观事实与主观观点硬分离" in lens.default_markdown_zh
        assert "场景 -> 动作 -> 踩坑红线" in lens.default_markdown_zh
        assert "Preserve Quantitative & Concrete Anchors" in lens.default_markdown_en
        assert "Fact vs. Opinion Separation" in lens.default_markdown_en
        assert "Scenario -> Action -> Pitfall Redline" in lens.default_markdown_en


def test_six_single_perspectives_include_ui_ux_4_sections() -> None:
    assert len(SINGLE_PERSPECTIVES) == 6
    lens = BUILTIN_LENSES["tutorial_skills"]
    prompt = lens.build_single_prompt("ui_ux_structure", user_note="关注导航")
    for sec in UI_UX_REQUIRED_SECTIONS:
        assert sec in prompt
    assert "关注导航" in prompt


def test_output_language_instructions_zh_en_source() -> None:
    lens = BUILTIN_LENSES["research_business"]
    p_zh = lens.build_creator_prompt({"creator": "c1"}, output_language="zh-CN")
    p_en = lens.build_creator_prompt({"creator": "c1"}, output_language="en")
    p_src = lens.build_creator_prompt({"creator": "c1"}, output_language="source")
    assert "括号保留英文原词" in p_zh
    assert "neutral English" in p_en
    assert "dominant language" in p_src


def test_custom_domain_lens_overrides_builtin(tmp_path: Path) -> None:
    md = build_custom_lens_markdown("提取工业传感器的标定流程与误差阈值", domain_label="传感器")
    dom_dir = tmp_path / "sensors"
    dom_dir.mkdir()
    (dom_dir / "_domain_lens.md").write_text(md, encoding="utf-8")
    lens = get_lens_for_domain(dom_dir, "tutorial_skills")
    assert lens.lens_id == "custom:sensors"
    assert "标定流程" in lens.custom_markdown


def test_empty_custom_lens_intent_raises() -> None:
    with pytest.raises(ValueError):
        build_custom_lens_markdown("   ", domain_label="x")


def test_creator_archetype_detection_and_batching() -> None:
    items_b = [{"item_id": str(i), "total_chars": 200, "publish_date": "20260101", "title": f"t{i}"} for i in range(120)]
    arch_b, _ = detect_creator_archetype(items_b)
    assert arch_b == "B"
    plan_b = plan_creator_batches("frag_author", items_b, b_batch_size=45)
    assert len(plan_b.batches) == 3

    items_c = [{"item_id": str(i), "total_chars": 500, "publish_date": "20260101", "title": f"1月{i%28+1}日 日评"} for i in range(30)]
    arch_c, _ = detect_creator_archetype(items_c)
    assert arch_c == "C"


def test_fusion_delta_fail_loud_when_missing_incremental_log(tmp_path: Path) -> None:
    dom_dir = tmp_path / "research"
    card_dir = dom_dir / "alice" / "distilled"
    card_dir.mkdir(parents=True)
    save_fusion_state(
        dom_dir / "_summary",
        {"last_updated": "2026-06-01", "creators": {"alice": {"fused_latest_publish_date": "20260601"}}},
    )
    # Date advanced 20260601 -> 20260715 WITHOUT incremental update log!
    bad_card = render_creator_card_markdown(
        creator="alice",
        domain="research",
        archetype="A",
        source_total_ready=5,
        deep_read_count=5,
        latest_publish_date="20260715",
        methodology_body="新规则正文",
        incremental_entries=None,
    )
    (card_dir / "alice_方法论与信号卡片.md").write_text(bad_card, encoding="utf-8")

    with pytest.raises(MissingIncrementalLogError, match="增量更新日志"):
        compute_fusion_delta(dom_dir, fusion_mode="incremental")


def test_fusion_delta_succeeds_with_incremental_log_and_advances_watermark(tmp_path: Path) -> None:
    dom_dir = tmp_path / "research"
    card_dir = dom_dir / "bob" / "distilled"
    card_dir.mkdir(parents=True)
    save_fusion_state(
        dom_dir / "_summary",
        {"last_updated": "2026-06-01", "creators": {"bob": {"fused_latest_publish_date": "20260601"}}},
    )
    inc = format_incremental_log_entry(
        log_date="20260720",
        old_date="20260601",
        new_date="20260720",
        summary_body="新增指标校验逻辑",
        source_item_ids=["item_99"],
    )
    good_card = render_creator_card_markdown(
        creator="bob",
        domain="research",
        archetype="A",
        source_total_ready=6,
        deep_read_count=6,
        latest_publish_date="20260720",
        methodology_body="基础规则",
        incremental_entries=[inc],
    )
    (card_dir / "bob_方法论与信号卡片.md").write_text(good_card, encoding="utf-8")

    delta, state = compute_fusion_delta(dom_dir, fusion_mode="incremental")
    assert len(delta.updated_creators) == 1
    assert delta.updated_creators[0]["creator"] == "bob"
    advance_fusion_watermark(dom_dir / "_summary", state, delta=delta, source_file="inc_20260720.md")
    delta2, _ = compute_fusion_delta(dom_dir, fusion_mode="incremental")
    assert not delta2.new_creators and not delta2.updated_creators
    assert "bob" in delta2.unchanged_creators


def test_contact_sheet_2x2_packing_and_count(tmp_path: Path) -> None:
    kfs: list[KeyframeRecord] = []
    for i in range(1, 6):
        p = tmp_path / f"k_{i}.jpg"
        Image.new("RGB", (320, 180), (i * 40, 80, 140)).save(p)
        kfs.append(KeyframeRecord(index=i, timestamp_sec=i * 3.0, path=p, change_score=0.5, dhash_int=i))

    sheets = compose_2x2_contact_sheets(kfs, tmp_path / "sheets")
    assert len(sheets) == 2
    assert all(s.is_file() for s in sheets)


def test_visual_only_without_vlm_raises_fail_loud() -> None:
    provider = OpenAICompatibleProvider({"llm": {"base_url": "http://127.0.0.1:9999/v1", "model": "m"}, "vlm": {"enabled": False}})
    with pytest.raises(VisualModelRequiredError):
        distill_single_work_mode_a(
            provider=provider,
            lens=BUILTIN_LENSES["tutorial_skills"],
            content_type="visual_only",
            perspective_id="ui_ux_structure",
            source_markdown="states",
        )


def test_visual_demo_without_vlm_inserts_yellow_banner(monkeypatch: pytest.MonkeyPatch) -> None:
    from corpus_factory.distill.llm_provider import LLMResponse

    provider = OpenAICompatibleProvider({"llm": {"base_url": "http://127.0.0.1:9999/v1", "model": "m"}, "vlm": {"enabled": False}})
    monkeypatch.setattr(
        provider,
        "chat_text",
        lambda *a, **k: LLMResponse("纯文本拆解结果", 10, 10, 0.0001, "m", False),
    )
    res = distill_single_work_mode_a(
        provider=provider,
        lens=BUILTIN_LENSES["tutorial_skills"],
        content_type="visual_demo",
        perspective_id="domain_lens",
        source_markdown="口播文本",
    )
    assert res["yellow_warning"] is True
    assert NO_VLM_YELLOW_BANNER in res["markdown"]
    assert "未配置视觉模型，未读取画面" in res["markdown"]


def test_cost_estimate_and_mode_b_sync_status(tmp_path: Path) -> None:
    provider = OpenAICompatibleProvider({"llm": {"max_cost_per_run_usd": 0.0001, "input_price_per_1m": 100.0}})
    est = provider.estimate_tokens_and_cost(text_chars=20000, image_sheet_count=2)
    assert est.exceeds_limit is True

    dom_dir = tmp_path / "demo"
    (dom_dir / "pending_author" / "raw").mkdir(parents=True)
    prompt = generate_mode_b_prompt(
        domain_dir=dom_dir,
        media_archive_dir=tmp_path / "arch",
        lens=BUILTIN_LENSES["content_marketing"],
    )
    assert "SOP v3" in prompt
    status = scan_domain_sync_status(dom_dir)
    assert status["counts"]["pending"] == 1
