"""Mode B zero-API companion: self-contained SOP prompt generator and disk status light scanner."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from corpus_factory.distill.core_sop import (
    count_incremental_blocks,
    load_fusion_state,
    parse_card_frontmatter,
)
from corpus_factory.distill.lenses import OUTPUT_LANGUAGE_INSTRUCTIONS, SINGLE_PERSPECTIVES, DistillLens


def _build_single_binding_block(
    *,
    domain_dir: Path,
    single_target: dict[str, Any],
    persp: dict[str, str],
    user_note: str,
    use_en: bool,
) -> str:
    work_uid = str(single_target.get("work_uid") or "").strip()
    item_id = str(single_target.get("item_id") or "").strip()
    title = str(single_target.get("title") or item_id).strip()
    pdate = str(single_target.get("publish_date") or "00000000").strip()
    canon_url = str(single_target.get("canonical_url") or "").strip()
    ctype = str(single_target.get("content_type") or "speech_standard").strip()
    raw_md_path = str(single_target.get("raw_md_path") or "").strip()
    kf_dir = str(single_target.get("keyframes_dir") or "").strip()
    img_dir = str(single_target.get("images_dir") or "").strip()
    media_arch = str(single_target.get("media_archive_path") or "").strip()
    out_file = domain_dir / "_singles" / "distilled" / f"{pdate}_{item_id}_精拆笔记.md"
    persp_label = persp.get("label_en", persp["label"]) if use_en else persp["label"]
    persp_inst = persp.get("instruction_en", persp["instruction"]) if use_en else persp["instruction"]
    persp_id = str(persp.get("id") or "domain_lens")

    yaml_tpl = (
        "---\n"
        f"work_uid: {work_uid}\n"
        f"item_id: '{item_id}'\n"
        f"domain: {domain_dir.name}\n"
        f"publish_date: '{pdate}'\n"
        f"canonical_url: {canon_url}\n"
        f"content_type: {ctype}\n"
        f"perspective: {persp_id}\n"
        "distilled_at: YYYY-MM-DD\n"
        "---"
    )
    if use_en:
        lines = [
            "[Bound Single Work Target]",
            f"- work_uid: `{work_uid}`",
            f"- item_id: `{item_id}` | publish_date: `{pdate}` | content_type: `{ctype}`",
            f"- Title: {title}",
            f"- Source URL: {canon_url}",
            f"- Raw draft file: `{raw_md_path}`",
        ]
        if kf_dir:
            lines.append(f"- Keyframes directory: `{kf_dir}`")
        if img_dir:
            lines.append(f"- Image slides directory: `{img_dir}`")
        if media_arch:
            lines.append(f"- Local original video: `{media_arch}`")
        lines.append(f"- Breakdown focus: {persp_label}")
        lines.append(f"- Focus requirement: {persp_inst}")
        if user_note.strip():
            lines.append(f"- User note: {user_note.strip()}")
        lines.extend([
            f"- Exact output file path: `{out_file}`",
            "- Required YAML frontmatter header (copy verbatim and fill `distilled_at`):",
            "```yaml",
            yaml_tpl,
            "```",
        ])
        return "\n".join(lines)

    lines = [
        "【已精确绑定的单条作品】",
        f"- work_uid：`{work_uid}`",
        f"- item_id：`{item_id}`｜发布日期：`{pdate}`｜实际模态：`{ctype}`",
        f"- 作品标题：{title}",
        f"- 原始链接：{canon_url}",
        f"- 初稿文件路径：`{raw_md_path}`",
    ]
    if kf_dir:
        lines.append(f"- 关键帧目录：`{kf_dir}`")
    if img_dir:
        lines.append(f"- 图文阅读图目录：`{img_dir}`")
    if media_arch:
        lines.append(f"- 本地原视频路径：`{media_arch}`")
    lines.append(f"- 拆解重点：{persp_label}")
    lines.append(f"- 拆解要求：{persp_inst}")
    if user_note.strip():
        lines.append(f"- 补充备注：{user_note.strip()}")
    lines.extend([
        f"- 目标输出文件路径：`{out_file}`",
        "- 必填 YAML 头模板（写入文件顶部并填入当天 `distilled_at`）：",
        "```yaml",
        yaml_tpl,
        "```",
    ])
    return "\n".join(lines)


def generate_mode_b_prompt(
    *,
    domain_dir: Path,
    media_archive_dir: Path,
    lens: DistillLens,
    action: str = "distill_incremental",
    output_language: str = "zh-CN",
    perspective_id: str = "domain_lens",
    content_type: str = "speech_standard",
    single_target: dict[str, Any] | None = None,
    user_note: str = "",
) -> str:
    """Generate a self-contained prompt referencing local paths, exact single target, and FULL topic rules."""
    use_en = output_language == "en"
    lang_inst = OUTPUT_LANGUAGE_INSTRUCTIONS.get(output_language, OUTPUT_LANGUAGE_INSTRUCTIONS["zh-CN"])
    persp = SINGLE_PERSPECTIVES.get(perspective_id, SINGLE_PERSPECTIVES["domain_lens"])
    eff_ctype = str((single_target or {}).get("content_type") or content_type or "speech_standard")
    eff_note = (user_note or str((single_target or {}).get("user_note") or "")).strip()
    rule_body = lens.render_rule_markdown("en" if use_en else "zh-CN")

    action_map = {
        "distill_incremental": "提炼新采集的博主作品（仅处理新博主或晚于卡片 latest_publish_date 的新作品，老卡追更须追加 `## 增量更新日志`）",
        "fuse_incremental": "把多位博主新观点汇总进专题总库（对照 `_summary/_fusion_state.yaml`，老卡仅读取新增增量日志块，缺失增量块请先提示补齐）",
        "fuse_full": "全量重编专题总库（通读本专题全部博主方法论卡片，重新整理共识规则、观点分歧、关键参数与避坑红线，写入 `_summary/` 并更新 `_fusion_state.yaml`）",
        "single_breakdown": f"深度拆解刚抓的单条作品（拆解重点：{persp['label']}｜素材类型：{eff_ctype}，结果保存到 `_singles/distilled/`）",
        "custom_lens": "生成并写入 `_domain_lens.md` 自定义专题提炼规则",
    }
    action_map_en = {
        "distill_incremental": "Distill newly captured creator works (process only new creators or items newer than card latest_publish_date; append `## Incremental Update Log` on updates)",
        "fuse_incremental": "Run incremental cross-creator synthesis into the topic summary (read `_summary/_fusion_state.yaml` and consume only new incremental log blocks)",
        "fuse_full": "Rebuild the full topic summary (read all creator cards, synthesize consensus, disagreements, thresholds, and redlines, write to `_summary/` and update `_fusion_state.yaml`)",
        "single_breakdown": f"Deep-break down a single captured item (focus: {persp.get('label_en', persp['label'])} | type: {eff_ctype}; write output to `_singles/distilled/`)",
        "custom_lens": "Draft and save `_domain_lens.md` custom topic distillation rules",
    }
    task_desc = (action_map_en if use_en else action_map).get(action, (action_map_en if use_en else action_map)["distill_incremental"])

    binding_section = ""
    if action == "single_breakdown" and single_target:
        binding_section = "\n\n" + _build_single_binding_block(
            domain_dir=domain_dir,
            single_target=single_target,
            persp=persp,
            user_note=eff_note,
            use_en=use_en,
        )
    elif action == "single_breakdown" and eff_note:
        binding_section = f"\n\n[User Note] {eff_note}" if use_en else f"\n\n【补充备注】{eff_note}"

    if use_en:
        return (
            f"Follow the YB-Distill standard distillation SOP (SOP v3): {task_desc}\n\n"
            f"[Local Directories]\n"
            f"- Active topic library: {domain_dir}\n"
            f"- Topic synthesis ledger: {domain_dir / '_summary' / '_fusion_state.yaml'}\n"
            f"- Custom topic rules: {domain_dir / '_domain_lens.md'}\n"
            f"- Local original media archive: {media_archive_dir}"
            f"{binding_section}\n\n"
            f"[Active Topic Rules (Full Text): {lens.name_en or lens.name}]\n"
            f"{rule_body}\n\n"
            f"[Global Requirements]\n"
            f"- Strip filler words; optimize for both 3-minute human reading and direct AI Agent ingestion\n"
            f"- Preserve `item_id` or `[MM:SS]` anchors, preconditions, and failure boundaries for key claims\n"
            f"- Anti-Hallucination: write \"Not provided in source\" verbatim for any unstated number, parameter, version, ratio, or threshold\n"
            f"- Temporal Anchoring: tag time-sensitive claims (platform rules, software versions, market/financial metrics) with source year-month (e.g. `[2025-11]`)\n"
            f"- Separate evergreen methodology from `## Recent Window Snapshot` at the bottom\n"
            f"- For silent screen recordings (`visual_only`), inspect the actual `.mp4` inside the local media archive\n"
            f"{lang_inst}\n"
        )

    return (
        f"请按照 YB-Distill 通用提炼规范（SOP v3）执行任务：{task_desc}\n\n"
        f"【本地目录】\n"
        f"- 当前专题知识库：{domain_dir}\n"
        f"- 专题汇总账本：{domain_dir / '_summary' / '_fusion_state.yaml'}\n"
        f"- 专题自定义规则：{domain_dir / '_domain_lens.md'}\n"
        f"- 本地原视频文件夹：{media_archive_dir}"
        f"{binding_section}\n\n"
        f"【当前专题提炼规则全文：{lens.name}】\n"
        f"{rule_body}\n\n"
        f"【全局要求】\n"
        f"- 去掉口水词和废话，兼顾个人快速阅读与喂给 AI Agent 直接使用\n"
        f"- 重要结论保留原作品 item_id 或时间点溯源，注明适用前提与失效边界\n"
        f"- 防迎合式编造：原视频未明确提及的数字、参数、版本号、配比或阈值，必须如实标注「原片未提供」，严禁自行脑补填充\n"
        f"- 时效年份锚定：涉及平台规则、软件版本、市场或财报数据等强时效结论时，须在条目旁标注原片发布年月（如 `[2025-11]`）\n"
        f"- 长期方法论正文与文末「近期窗口快照（时效参考）」分开写\n"
        f"- 如果遇到无口播纯画面录屏，请直接打开本地原视频文件夹里的 .mp4 查看真实画面\n"
        f"{lang_inst}\n"
    )


def evaluate_creator_sync_state(
    card_path: Path,
    *,
    creator_slug: str,
    ledger: dict[str, Any],
) -> dict[str, Any]:
    """Unified sync status logic shared with incremental fusion (handles same-day blocks & covered_item_ids)."""
    if not card_path.is_file():
        return {
            "creator": creator_slug,
            "slug": creator_slug,
            "status": "pending",
            "label": "待提炼",
            "latest_date": "",
            "fused_date": "",
        }
    raw_text = card_path.read_text(encoding="utf-8", errors="replace")
    meta, _body = parse_card_frontmatter(raw_text)
    creator_name = str(meta.get("creator") or creator_slug).strip()
    latest_date = str(meta.get("latest_publish_date") or "").strip()
    ledger_entry = ledger.get(creator_name) or ledger.get(creator_slug) or {}
    if not isinstance(ledger_entry, dict):
        ledger_entry = {}
    fused_date = str(ledger_entry.get("fused_latest_publish_date") or "").strip()

    has_block_key = "fused_log_block_count" in ledger_entry
    prev_blocks = int(ledger_entry.get("fused_log_block_count") or 0) if has_block_key else 0
    cur_blocks = count_incremental_blocks(raw_text)

    has_ids_key = "fused_covered_item_ids" in ledger_entry and isinstance(ledger_entry.get("fused_covered_item_ids"), list)
    prev_ids = {str(x).strip() for x in (ledger_entry.get("fused_covered_item_ids") or []) if str(x).strip()}
    raw_cov = meta.get("covered_item_ids")
    cur_ids = [str(x).strip() for x in (raw_cov or []) if str(x).strip()] if isinstance(raw_cov, list) else []
    unfused_ids = [x for x in cur_ids if has_ids_key and x not in prev_ids]

    has_same_day_new = bool((fused_date and latest_date == fused_date and cur_blocks > prev_blocks) or unfused_ids)
    if not fused_date or (latest_date and latest_date > fused_date) or has_same_day_new:
        status = "updated"
        label = "待汇总"
    else:
        status = "fused"
        label = "已汇总"
    return {
        "creator": creator_name,
        "slug": creator_slug,
        "status": status,
        "label": label,
        "latest_date": latest_date,
        "fused_date": fused_date,
    }


def _scan_singles_sync_status(domain_dir: Path) -> dict[str, Any]:
    singles_dir = domain_dir / "_singles"
    raw_dir = singles_dir / "raw"
    dist_dir = singles_dir / "distilled"

    dist_docs: list[tuple[Path, dict[str, Any]]] = []
    if dist_dir.is_dir():
        for dp in sorted(dist_dir.glob("*.md")):
            if not dp.is_file():
                continue
            raw_txt = dp.read_text(encoding="utf-8", errors="replace")
            meta, _ = parse_card_frontmatter(raw_txt)
            dist_docs.append((dp, meta))

    items: list[dict[str, Any]] = []
    matched_dist_paths: set[Path] = set()
    if raw_dir.is_dir():
        for rp in sorted(raw_dir.glob("*.md")):
            if not rp.is_file():
                continue
            raw_txt = rp.read_text(encoding="utf-8", errors="replace")
            meta, _ = parse_card_frontmatter(raw_txt)
            iid = str(meta.get("item_id") or "").strip()
            wuid = str(meta.get("work_uid") or "").strip()
            if not iid and "_" in rp.stem:
                iid = rp.stem.split("_", 1)[1]
            dist_match: Path | None = None
            for dp, dmeta in dist_docs:
                d_uid = str(dmeta.get("work_uid") or "").strip()
                d_iid = str(dmeta.get("item_id") or "").strip()
                if wuid and d_uid:
                    if d_uid == wuid:
                        dist_match = dp
                        break
                    continue
                if iid and d_iid and d_iid == iid:
                    dist_match = dp
                    break
                if iid and (f"_{iid}_" in dp.name or dp.stem == iid or dp.stem.endswith(f"_{iid}")):
                    dist_match = dp
                    break
            if dist_match is not None:
                matched_dist_paths.add(dist_match)
            items.append(
                {
                    "item_id": iid or rp.stem,
                    "work_uid": wuid,
                    "title": str(meta.get("title") or rp.stem),
                    "status": "distilled" if dist_match is not None else "pending",
                    "raw_file": rp.name,
                    "distilled_file": dist_match.name if dist_match is not None else "",
                }
            )

    # Also count standalone distilled notes lacking a corresponding raw file
    extra_dist = [dp for dp, _ in dist_docs if dp not in matched_dist_paths]
    for dp in extra_dist:
        items.append(
            {
                "item_id": dp.stem,
                "work_uid": "",
                "title": dp.stem,
                "status": "distilled",
                "raw_file": "",
                "distilled_file": dp.name,
            }
        )

    distilled_count = sum(1 for it in items if it["status"] == "distilled")
    pending_count = sum(1 for it in items if it["status"] == "pending")
    return {
        "total_raw": len(items) - len(extra_dist),
        "distilled_count": distilled_count,
        "pending_count": pending_count,
        "items": items,
    }


def scan_domain_sync_status(domain_dir: Path) -> dict[str, Any]:
    """Scan creator cards, _fusion_state.yaml, AND _singles/ to report sync statuses."""
    summary_dir = domain_dir / "_summary"
    state = load_fusion_state(summary_dir)
    ledger: dict[str, Any] = state.get("creators") or {}

    if not domain_dir.is_dir():
        return {
            "domain": domain_dir.name,
            "creators": [],
            "singles": {"total_raw": 0, "distilled_count": 0, "pending_count": 0, "items": []},
            "counts": {
                "pending": 0,
                "updated": 0,
                "fused": 0,
                "singles_total": 0,
                "singles_distilled": 0,
                "singles_pending": 0,
            },
        }

    creators_status: list[dict[str, Any]] = []
    for child in sorted(domain_dir.iterdir()):
        if not child.is_dir() or child.name.startswith("_"):
            continue
        slug = child.name
        card_path = child / "distilled" / f"{slug}_方法论与信号卡片.md"
        if not card_path.is_file():
            candidates = sorted((child / "distilled").glob("*_方法论与信号卡片.md"))
            card_path = candidates[0] if candidates else card_path
        creators_status.append(evaluate_creator_sync_state(card_path, creator_slug=slug, ledger=ledger))

    singles = _scan_singles_sync_status(domain_dir)
    counts = {
        "pending": sum(1 for c in creators_status if c["status"] == "pending"),
        "updated": sum(1 for c in creators_status if c["status"] == "updated"),
        "fused": sum(1 for c in creators_status if c["status"] == "fused"),
        "singles_total": len(singles["items"]),
        "singles_distilled": singles["distilled_count"],
        "singles_pending": singles["pending_count"],
    }
    return {"domain": domain_dir.name, "creators": creators_status, "singles": singles, "counts": counts}
