"""Fixed distillation kernel (SOP v3): A/B/C archetype detection, frontmatter, and incremental fusion watermark."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

INCREMENTAL_LOG_HEADING = "## 增量更新日志"
INCREMENTAL_LOG_HEADINGS: tuple[str, ...] = (
    "## 增量更新日志",
    "## Incremental Update Log",
)
SNAPSHOT_HEADING = "## 近期窗口快照（时效参考）"
SNAPSHOT_HEADINGS: tuple[str, ...] = (
    "## 近期窗口快照（时效参考）",
    "## 近期窗口快照",
    "## Recent Window Snapshot",
)

DEFAULT_MAX_BATCH_CHARS = 24000
DEFAULT_MAX_BATCH_SHEETS = 8

_INC_BLOCK_RE = re.compile(
    r"(?m)^###\s*\[(?P<date>\d{8})\s*(?:增量|Incremental)[^\]]*(?:覆盖\s*)?publish_date:\s*(?P<old>\d{8})(?:→|->)(?P<new>\d{8})[^\]]*\][ \t]*\r?\n(?P<body>.*?)(?=^###\s*\[\d{8}\s*(?:增量|Incremental)[^\]]*(?:覆盖\s*)?publish_date:\s*\d{8}(?:→|->)\d{8}[^\]]*\][ \t]*(?:\r?\n|\Z)|\Z)",
    re.DOTALL,
)


def extract_source_ids_from_block_body(body: str) -> list[str]:
    """Parse all source work IDs declared in ZH/EN source ID lines inside an incremental block body."""
    out: list[str] = []
    for m_id in re.finditer(r"(?:关联原作品\s*ID|Source\s*Work\s*IDs?)[：:]\s*(.+)", body or "", flags=re.I):
        for part in m_id.group(1).split(","):
            tok = part.strip()
            if tok and tok.lower() not in ("无", "none", "n/a") and tok not in out:
                out.append(tok)
    return out


class MissingIncrementalLogError(ValueError):
    """Fail-Loud error raised when a returning creator card advances date without an incremental log block."""


@dataclass(frozen=True)
class CreatorBatchPlan:
    creator_slug: str
    archetype: str  # "A" | "B" | "C"
    reason: str
    batches: list[list[dict[str, Any]]]
    recent_snapshot_items: list[dict[str, Any]] = field(default_factory=list)
    excluded_items: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class FusionDeltaPlan:
    domain_slug: str
    new_creators: list[dict[str, Any]] = field(default_factory=list)
    updated_creators: list[dict[str, Any]] = field(default_factory=list)
    unchanged_creators: list[str] = field(default_factory=list)


def detect_creator_archetype(items: list[dict[str, Any]]) -> tuple[str, str]:
    """Classify creator into A (framework), B (fragmented notes), or C (daily commentary)."""
    count = len(items)
    if count == 0:
        return "A", "无样本，默认 A 类"
    avg_chars = sum(int(i.get("total_chars") or 0) for i in items) / float(count)
    date_title_hits = sum(
        1 for i in items if re.search(r"\d{1,2}月\d{1,2}日|日评|晨报|晚报|20\d{2}-\d{2}-\d{2}", str(i.get("title") or ""))
    )
    if count >= 20 and date_title_hits / float(count) >= 0.4:
        return "C", "高频日期化追踪/日评型"
    if count > 100 and avg_chars < 450:
        return "B", "大量短篇碎片随笔型（启用分批滚动精读）"
    return "A", "体系化方法论复读型"


def is_item_ready(item: dict[str, Any]) -> bool:
    """Uniform ready check: omitted key defaults to ready; explicit None/empty/non-ready is NOT ready (H06-1/M05)."""
    if "content_status" not in item:
        return True
    return str(item.get("content_status") or "").strip() == "ready"


def _item_char_count(it: dict[str, Any]) -> int:
    raw = it.get("total_chars")
    if raw is not None and raw != "":
        try:
            val = int(raw)
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    return len(str(it.get("text") or ""))


def _item_sheet_count(it: dict[str, Any]) -> int:
    raw = it.get("contact_sheet_count")
    if raw is not None and raw != "":
        try:
            val = int(raw)
            if val >= 0:
                return val
        except (TypeError, ValueError):
            pass
    n_assets = len(it.get("keyframes") or []) + len(it.get("image_paths") or [])
    return (n_assets + 3) // 4 if n_assets > 0 else 0


def split_items_by_budget(
    items: list[dict[str, Any]],
    *,
    max_items: int,
    max_chars: int = DEFAULT_MAX_BATCH_CHARS,
    max_sheets: int = DEFAULT_MAX_BATCH_SHEETS,
) -> list[list[dict[str, Any]]]:
    """Dynamically partition items respecting item-count AND single-item/batch char & visual-sheet budgets."""
    if not items:
        return []
    eff_max_items = max(1, int(max_items))
    eff_max_chars = max(1000, int(max_chars))
    eff_max_sheets = max(1, int(max_sheets))

    normalized: list[dict[str, Any]] = []
    for it in items:
        ic = _item_char_count(it)
        ish = _item_sheet_count(it)
        if ish > eff_max_sheets:
            raise ValueError(
                f"Fail-Loud：单条作品 {it.get('item_id')} 视觉拼图数 ({ish}) 超出单批上限 ({eff_max_sheets})，"
                "请精简关键帧或拆解单条后重试。"
            )
        if ic > eff_max_chars:
            raw_text = str(it.get("text") or "")
            if len(raw_text) <= eff_max_chars:
                raise ValueError(
                    f"Fail-Loud：单条作品 {it.get('item_id')} 字符数 ({ic}) 超出单批上限 ({eff_max_chars}) 且无法自动分段。"
                )
            chunks = [raw_text[i : i + eff_max_chars] for i in range(0, len(raw_text), eff_max_chars)]
            total_parts = len(chunks)
            base_title = str(it.get("title") or it.get("item_id") or "")
            for idx, chunk in enumerate(chunks, start=1):
                part = dict(it)
                part["text"] = chunk
                part["total_chars"] = len(chunk)
                part["title"] = f"{base_title} (分段 {idx}/{total_parts})"
                part["chunk_index"] = idx
                part["chunk_total"] = total_parts
                if idx > 1:
                    part["keyframes"] = []
                    part["image_paths"] = []
                    part["contact_sheet_count"] = 0
                normalized.append(part)
        else:
            normalized.append(it)

    batches: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cur_chars = 0
    cur_sheets = 0
    for it in normalized:
        ic = _item_char_count(it)
        ish = _item_sheet_count(it)
        would_exceed = bool(
            cur
            and (
                len(cur) >= eff_max_items
                or (cur_chars + ic > eff_max_chars)
                or (ish > 0 and cur_sheets + ish > eff_max_sheets)
            )
        )
        if would_exceed:
            batches.append(cur)
            cur = []
            cur_chars = 0
            cur_sheets = 0
        cur.append(it)
        cur_chars += ic
        cur_sheets += ish
    if cur:
        batches.append(cur)
    return batches


def plan_creator_batches(
    creator_slug: str,
    items: list[dict[str, Any]],
    *,
    b_batch_size: int = 45,
    batch_size: int | None = None,
    max_chars_per_batch: int = DEFAULT_MAX_BATCH_CHARS,
    max_sheets_per_batch: int = DEFAULT_MAX_BATCH_SHEETS,
) -> CreatorBatchPlan:
    """Split creator items into rolling read batches obeying BOTH count AND char/sheet budgets (>35 included)."""
    ready = [i for i in items if is_item_ready(i)]
    archetype, reason = detect_creator_archetype(ready)
    ordered = sorted(ready, key=lambda x: str(x.get("publish_date") or ""), reverse=True)

    snapshot: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    if len(ordered) <= 35:
        core = ordered
        default_limit = len(ordered) or 1
    elif archetype == "C":
        snapshot = ordered[:10]
        core = ordered[10:]
        default_limit = 30
    elif archetype == "B":
        core = ordered
        default_limit = max(40, min(50, int(b_batch_size)))
    else:
        core = ordered[:45]
        excluded = ordered[45:]
        default_limit = 20

    eff_limit = max(1, min(10, int(batch_size))) if batch_size is not None else default_limit
    batches = split_items_by_budget(
        core,
        max_items=eff_limit,
        max_chars=max_chars_per_batch,
        max_sheets=max_sheets_per_batch,
    )
    return CreatorBatchPlan(
        creator_slug=creator_slug,
        archetype=archetype,
        reason=reason,
        batches=batches,
        recent_snapshot_items=snapshot,
        excluded_items=excluded,
    )


def parse_card_frontmatter(md_text: str) -> tuple[dict[str, Any], str]:
    text = md_text or ""
    if not text.startswith("---"):
        return {}, text
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text
    meta = yaml.safe_load(parts[1]) or {}
    if not isinstance(meta, dict):
        return {}, parts[2].lstrip("\r\n")
    return meta, parts[2].lstrip("\r\n")


def extract_incremental_log_section(md_text: str) -> str:
    """Extract entire ZH/EN incremental log section to EOF so inner '##' headings never truncate it."""
    heading_alt = "|".join(re.escape(h) for h in INCREMENTAL_LOG_HEADINGS)
    m = re.search(
        rf"(?m)^(?:{heading_alt}).*?$\r?\n(.*)\Z",
        md_text or "",
        re.DOTALL,
    )
    return m.group(1).strip() if m else ""


def extract_incremental_blocks_after(
    md_text: str,
    watermark_date: str,
    *,
    skip_count: int = 0,
) -> list[dict[str, str]]:
    """Validate ALL incremental blocks (incl. reversed ranges) before filtering newer or same-day unseen blocks."""
    section = extract_incremental_log_section(md_text)
    if not section:
        return []
    blocks: list[dict[str, str]] = []
    wm = (watermark_date or "").strip()
    all_matches = list(_INC_BLOCK_RE.finditer(section))
    for idx, match in enumerate(all_matches):
        old_d = match.group("old").strip()
        new_d = match.group("new").strip()
        # M03: Reject reversed ranges BEFORE watermark filtering hides them
        if new_d < old_d:
            raise MissingIncrementalLogError(
                f"Fail-Loud：增量日志存在反向日期区间（{old_d}→{new_d}），拒绝继续融合。"
            )
        is_newer = (not wm) or (new_d > wm)
        is_same_day_new = bool(idx >= skip_count and new_d == wm)
        if is_newer or is_same_day_new:
            blocks.append(
                {
                    "log_date": match.group("date"),
                    "old_date": old_d,
                    "new_date": new_d,
                    "body": match.group("body").strip(),
                }
            )
    return blocks


def count_incremental_blocks(md_text: str) -> int:
    section = extract_incremental_log_section(md_text)
    if not section:
        return 0
    return len(list(_INC_BLOCK_RE.finditer(section)))


def format_incremental_log_entry(
    *,
    log_date: str,
    old_date: str,
    new_date: str,
    summary_body: str,
    source_item_ids: list[str],
) -> str:
    if str(new_date) < str(old_date):
        raise ValueError(f"Fail-Loud：增量日志日期不得倒退（{old_date}→{new_date}）。")
    # Demote embedded H1/H2/H3 headings inside body so block delimiters remain unambiguous (H06-2)
    safe_lines: list[str] = []
    for ln in (summary_body or "").strip().splitlines():
        if re.match(r"^#{1,3}\s+", ln):
            safe_lines.append("#### " + re.sub(r"^#{1,3}\s+", "", ln))
        else:
            safe_lines.append(ln)
    safe_body = "\n".join(safe_lines).strip()
    ids = ", ".join(source_item_ids) if source_item_ids else "无"
    return (
        f"### [{log_date} 增量｜覆盖 publish_date: {old_date}→{new_date}]\n"
        f"{safe_body}\n"
        f"- 关联原作品 ID：{ids}\n"
    )


def render_creator_card_markdown(
    *,
    creator: str,
    domain: str,
    archetype: str,
    source_total_ready: int,
    deep_read_count: int,
    latest_publish_date: str,
    methodology_body: str,
    snapshot_body: str = "",
    incremental_entries: list[str] | None = None,
    last_commit_fingerprint: str = "",
    applied_commit_fingerprints: list[str] | None = None,
    covered_item_ids: list[str] | None = None,
    snapshot_item_ids: list[str] | None = None,
    excluded_item_ids: list[str] | None = None,
) -> str:
    today = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d")
    meta: dict[str, Any] = {
        "creator": creator,
        "domain": domain,
        "creator_archetype": archetype,
        "distilled_at": today,
        "source_total_ready": int(source_total_ready),
        "deep_read_count": int(deep_read_count),
        "latest_publish_date": str(latest_publish_date),
    }
    if last_commit_fingerprint:
        meta["last_commit_fingerprint"] = last_commit_fingerprint
    if applied_commit_fingerprints:
        meta["applied_commit_fingerprints"] = list(dict.fromkeys(applied_commit_fingerprints))
    cov_list = list(dict.fromkeys(str(x) for x in (covered_item_ids or []) if str(x).strip()))
    cov_set = set(cov_list)
    if covered_item_ids is not None:
        meta["covered_item_ids"] = cov_list
    if snapshot_item_ids is not None:
        snap_clean = list(dict.fromkeys(str(x) for x in snapshot_item_ids if str(x).strip() and str(x).strip() not in cov_set))
        if snap_clean:
            meta["snapshot_item_ids"] = snap_clean
    if excluded_item_ids is not None:
        excl_clean = list(dict.fromkeys(str(x) for x in excluded_item_ids if str(x).strip() and str(x).strip() not in cov_set))
        if excl_clean:
            meta["excluded_item_ids"] = excl_clean
    fm = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False).strip()
    parts = [
        f"---\n{fm}\n---\n",
        f"# {creator} 方法论与信号卡片\n",
        "> 约束：客观中性归纳，严禁越权下执行裁决；每条规则须保留原作品 ID 溯源。\n",
        methodology_body.strip() + "\n",
        f"{SNAPSHOT_HEADING}\n",
        (snapshot_body.strip() if snapshot_body.strip() else "（本轮无强时效短期快照）") + "\n",
    ]
    if incremental_entries:
        parts.append(f"{INCREMENTAL_LOG_HEADING}\n")
        for entry in incremental_entries:
            parts.append(entry.strip() + "\n")
    return "\n".join(parts).strip() + "\n"


def load_fusion_state(summary_dir: Path) -> dict[str, Any]:
    state_path = summary_dir / "_fusion_state.yaml"
    if not state_path.is_file():
        return {"last_updated": "", "creators": {}}
    raw = yaml.safe_load(state_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"_fusion_state.yaml 格式损坏：{state_path}")
    raw.setdefault("last_updated", "")
    raw.setdefault("creators", {})
    return raw


def save_fusion_state(summary_dir: Path, state: dict[str, Any]) -> Path:
    summary_dir.mkdir(parents=True, exist_ok=True)
    state_path = summary_dir / "_fusion_state.yaml"
    tmp = state_path.with_suffix(".yaml.tmp")
    tmp.write_text(yaml.safe_dump(state, allow_unicode=True, sort_keys=False), encoding="utf-8")
    tmp.replace(state_path)
    return state_path


def compute_fusion_delta(
    domain_dir: Path,
    *,
    fusion_mode: str = "incremental",
) -> tuple[FusionDeltaPlan, dict[str, Any]]:
    """Compute creator delta against _fusion_state.yaml; FAIL-LOUD when old card misses incremental log."""
    summary_dir = domain_dir / "_summary"
    state = load_fusion_state(summary_dir)
    ledger: dict[str, Any] = state.get("creators") or {}

    plan = FusionDeltaPlan(domain_slug=domain_dir.name)
    cards = sorted(domain_dir.glob("*/distilled/*_方法论与信号卡片.md"))

    for card_path in cards:
        raw_text = card_path.read_text(encoding="utf-8")
        meta, body = parse_card_frontmatter(raw_text)
        creator = str(meta.get("creator") or card_path.parent.parent.name).strip()
        latest_date = str(meta.get("latest_publish_date") or "00000000").strip()

        if creator not in ledger:
            raw_cov = meta.get("covered_item_ids")
            cov_ids = [str(x).strip() for x in raw_cov if str(x).strip()] if isinstance(raw_cov, list) else []
            cov_uniq = list(dict.fromkeys(cov_ids))
            plan.new_creators.append(
                {
                    "creator": creator,
                    "latest_publish_date": latest_date,
                    "card_path": card_path,
                    "content": body.strip(),
                    "log_block_count": count_incremental_blocks(raw_text),
                    "covered_item_ids": cov_uniq,
                    "fused_item_ids_after": cov_uniq,
                }
            )
            continue

        prev_entry = ledger[creator] if isinstance(ledger[creator], dict) else {}
        fused_date = str(prev_entry.get("fused_latest_publish_date") or "00000000").strip()
        has_block_count_key = "fused_log_block_count" in prev_entry
        prev_block_count = int(prev_entry.get("fused_log_block_count") or 0) if has_block_count_key else 0
        has_fused_ids_key = "fused_covered_item_ids" in prev_entry and isinstance(prev_entry.get("fused_covered_item_ids"), list)
        prev_fused_ids = [str(x).strip() for x in (prev_entry.get("fused_covered_item_ids") or []) if str(x).strip()]
        prev_fused_set = set(prev_fused_ids)
        raw_cov_u = meta.get("covered_item_ids")
        cov_ids_u = list(dict.fromkeys(str(x).strip() for x in (raw_cov_u or []) if str(x).strip())) if isinstance(raw_cov_u, list) else []
        unfused_card_ids = [x for x in cov_ids_u if has_fused_ids_key and x not in prev_fused_set]

        cur_block_count = count_incremental_blocks(raw_text)
        # H-R2-06 / H3-04: Recognize same-day added blocks OR any unfused covered_item_ids!
        has_same_day_new = bool((latest_date == fused_date and cur_block_count > prev_block_count) or unfused_card_ids)
        if latest_date <= fused_date and not has_same_day_new:
            plan.unchanged_creators.append(creator)
            continue

        if fusion_mode == "new_creators_only":
            plan.unchanged_creators.append(creator)
            continue

        # FAIL-LOUD: Returning creator advanced latest_publish_date or added same-day/unfused items -> MUST have valid blocks!
        effective_skip = prev_block_count if has_block_count_key else 999999
        blocks = extract_incremental_blocks_after(raw_text, fused_date, skip_count=effective_skip)
        if not blocks:
            raise MissingIncrementalLogError(
                f"Fail-Loud：创作者「{creator}」卡片日期已推进（{fused_date} → {latest_date}）或存在未融合作品 {unfused_card_ids}，"
                f"但缺失 `{INCREMENTAL_LOG_HEADING}` 或无覆盖晚于 {fused_date} 的增量记录块。"
                f"请补齐增量日志后再执行增量融合（文件：{card_path.name}）。"
            )
        # Validate substantive summary body (exclude metadata lines like "- 关联原作品 ID：")
        block_source_ids: list[str] = []
        for b in blocks:
            if b["new_date"] < b["old_date"]:
                raise MissingIncrementalLogError(
                    f"Fail-Loud：创作者「{creator}」增量日志存在反向日期区间（{b['old_date']}→{b['new_date']}）。"
                )
            substantive_lines = [
                ln.strip()
                for ln in (b.get("body") or "").splitlines()
                if ln.strip() and not re.match(r"^-\s*(?:关联原作品\s*ID|Source\s*Work\s*IDs?)[：:]", ln.strip(), flags=re.I)
            ]
            if not substantive_lines:
                raise MissingIncrementalLogError(
                    f"Fail-Loud：创作者「{creator}」增量日志正文为空（仅含标题或关联 ID），拒绝推进水位线。"
                )
            for sid in extract_source_ids_from_block_body(b.get("body") or ""):
                if sid not in block_source_ids:
                    block_source_ids.append(sid)

        # H3-04: Verify EVERY unfused covered_item_id is actually present in the blocks sent to fusion!
        if unfused_card_ids:
            block_src_set = set(block_source_ids)
            missing_src = [x for x in unfused_card_ids if x not in block_src_set]
            if missing_src:
                raise MissingIncrementalLogError(
                    f"Fail-Loud：创作者「{creator}」存在未进入增量融合日志的作品 ID {missing_src}，"
                    f"拒绝静默推进融合水位线造成永久漏融（文件：{card_path.name}）。"
                )

        # Verify contiguous coverage from fused_date -> latest_date with zero gaps!
        ordered_blocks = sorted(blocks, key=lambda x: (x["old_date"], x["new_date"]))
        covered_cursor = fused_date
        for b in ordered_blocks:
            if b["old_date"] > covered_cursor:
                raise MissingIncrementalLogError(
                    f"Fail-Loud：创作者「{creator}」增量日志存在断档缺口（缺失 {covered_cursor} → {b['old_date']}），"
                    f"已中止融合且保持原 _fusion_state.yaml 不变（文件：{card_path.name}）。"
                )
            if b["new_date"] > covered_cursor:
                covered_cursor = b["new_date"]
        if covered_cursor < latest_date:
            raise MissingIncrementalLogError(
                f"Fail-Loud：创作者「{creator}」增量日志覆盖不完整（卡片最新={latest_date}，"
                f"连续覆盖截止={covered_cursor}）。"
                f"已中止融合且保持原 _fusion_state.yaml 不变（文件：{card_path.name}）。"
            )
        # Only mark IDs that ACTUALLY entered the fusion blocks (+ previously fused IDs)!
        fused_ids_after = list(dict.fromkeys([*prev_fused_ids, *block_source_ids]))
        plan.updated_creators.append(
            {
                "creator": creator,
                "previous_date": fused_date,
                "latest_publish_date": latest_date,
                "card_path": card_path,
                "incremental_blocks": blocks,
                "log_block_count": cur_block_count,
                "covered_item_ids": cov_ids_u,
                "fused_item_ids_after": fused_ids_after,
            }
        )

    return plan, state


def advance_fusion_watermark(
    summary_dir: Path,
    state: dict[str, Any],
    *,
    delta: FusionDeltaPlan,
    source_file: str,
) -> Path:
    """Advance _fusion_state.yaml strictly for creators and source IDs actually included in delta."""
    today = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d")
    creators = dict(state.get("creators") or {})
    for item in (*delta.new_creators, *delta.updated_creators):
        src_ids = item.get("fused_item_ids_after")
        if src_ids is None:
            src_ids = item.get("covered_item_ids") or []
        creators[item["creator"]] = {
            "fused_latest_publish_date": item["latest_publish_date"],
            "fused_at": today,
            "source_file": source_file,
            "fused_log_block_count": int(item.get("log_block_count") or 0),
            "fused_covered_item_ids": list(dict.fromkeys(str(x) for x in src_ids if str(x).strip())),
        }
    updated = {
        "last_updated": today,
        "creators": creators,
    }
    return save_fusion_state(summary_dir, updated)


def _stale_state_path(summary_dir: Path) -> Path:
    return summary_dir / "_stale_state.yaml"


def load_stale_state(summary_dir: Path) -> dict[str, Any]:
    path = _stale_state_path(summary_dir)
    if not path.is_file():
        return {"summary_stale": False, "stale_creators": {}}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {
            "summary_stale": True,
            "summary_reason": f"corrupt_stale_state:{exc}",
            "summary_updated_at": "",
            "stale_creators": {},
            "corrupt": True,
            "error": str(exc),
        }
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        return {
            "summary_stale": True,
            "summary_reason": f"corrupt_stale_state:expected_dict_got_{type(raw).__name__}",
            "summary_updated_at": "",
            "stale_creators": {},
            "corrupt": True,
            "error": f"expected dict, got {type(raw).__name__}",
        }
    stale_creators = raw.get("stale_creators")
    return {
        "summary_stale": bool(raw.get("summary_stale", False)),
        "summary_reason": str(raw.get("summary_reason") or ""),
        "summary_updated_at": str(raw.get("summary_updated_at") or ""),
        "stale_creators": dict(stale_creators) if isinstance(stale_creators, dict) else {},
    }


def save_stale_state(summary_dir: Path, state: dict[str, Any]) -> Path:
    summary_dir.mkdir(parents=True, exist_ok=True)
    path = _stale_state_path(summary_dir)
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text(yaml.safe_dump(state, allow_unicode=True, sort_keys=False), encoding="utf-8")
    tmp.replace(path)
    return path


def mark_derived_stale_for_item(
    domain_dir: Path,
    *,
    creator_slug: str,
    item_id: str,
    action: str = "deleted",
) -> dict[str, Any]:
    """Flag creator card & topic summary stale whenever a referenced source work is moved or deleted."""
    summary_dir = domain_dir / "_summary"
    now = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
    stale = load_stale_state(summary_dir)
    changed = False

    iid = str(item_id or "").strip()
    cslug = str(creator_slug or "").strip()

    # Check creator card reference
    card_affected = False
    if cslug and cslug != "_singles":
        card_path = domain_dir / cslug / "distilled" / f"{cslug}_方法论与信号卡片.md"
        if card_path.is_file():
            raw_card = card_path.read_text(encoding="utf-8", errors="replace")
            meta, _ = parse_card_frontmatter(raw_card)
            cov = {str(x).strip() for x in (meta.get("covered_item_ids") or []) if str(x).strip()}
            if (iid and (iid in cov or iid in raw_card)) or not iid:
                card_affected = True
                entry = dict(stale["stale_creators"].get(cslug) or {})
                ids = list(dict.fromkeys([*(entry.get("item_ids") or []), *([iid] if iid else [])]))
                stale["stale_creators"][cslug] = {
                    "action": action,
                    "updated_at": now,
                    "item_ids": ids,
                }
                changed = True

    # Check fusion state reference (including single summaries if any exist)
    fusion_state = load_fusion_state(summary_dir)
    ledger = fusion_state.get("creators") or {}
    ledger_hit = False
    if cslug and cslug != "_singles":
        entry = ledger.get(cslug)
        if not isinstance(entry, dict):
            # Also match by creator display name stored on card
            card_path = domain_dir / cslug / "distilled" / f"{cslug}_方法论与信号卡片.md"
            if card_path.is_file():
                meta, _ = parse_card_frontmatter(card_path.read_text(encoding="utf-8", errors="replace"))
                cname = str(meta.get("creator") or "").strip()
                if cname and isinstance(ledger.get(cname), dict):
                    entry = ledger.get(cname)
        if isinstance(entry, dict):
            fused_ids = {str(x).strip() for x in (entry.get("fused_covered_item_ids") or []) if str(x).strip()}
            if card_affected or (iid and iid in fused_ids) or not fused_ids:
                ledger_hit = True
    elif cslug == "_singles" and summary_dir.is_dir():
        for sp in summary_dir.glob("*.md"):
            if iid and iid in sp.read_text(encoding="utf-8", errors="replace"):
                ledger_hit = True
                break

    if ledger_hit:
        stale["summary_stale"] = True
        stale["summary_reason"] = f"{action}:{cslug}:{iid}"
        stale["summary_updated_at"] = now
        changed = True

    if changed:
        save_stale_state(summary_dir, stale)
    return stale


def clear_stale_for_creator(
    domain_dir: Path,
    creator_slug: str,
    *,
    full_rebuild: bool = True,
    remaining_covered_ids: set[str] | None = None,
) -> bool:
    """Clear a creator's stale flag ONLY after full rebuild with removed source IDs absent."""
    summary_dir = domain_dir / "_summary"
    if not _stale_state_path(summary_dir).is_file():
        return False
    stale = load_stale_state(summary_dir)
    if stale.get("corrupt"):
        return False
    entry = stale["stale_creators"].get(creator_slug)
    if not isinstance(entry, dict):
        if creator_slug in stale["stale_creators"]:
            entry = {}
        else:
            return False
    stale_ids = {str(x).strip() for x in (entry.get("item_ids") or []) if str(x).strip()}
    if not full_rebuild and stale_ids:
        return False
    if remaining_covered_ids is not None and (stale_ids & remaining_covered_ids):
        return False
    stale["stale_creators"].pop(creator_slug, None)
    save_stale_state(summary_dir, stale)
    return True


def clear_stale_summary(
    domain_dir: Path,
    *,
    fusion_mode: str = "full",
    cleared_creators: list[str] | None = None,
) -> bool:
    """Clear summary_stale ONLY after a full fusion once zero stale creator cards remain."""
    summary_dir = domain_dir / "_summary"
    if not _stale_state_path(summary_dir).is_file():
        return False
    stale = load_stale_state(summary_dir)
    if stale.get("corrupt"):
        return False
    if str(fusion_mode or "").strip().lower() != "full":
        return False
    if stale["stale_creators"]:
        return False
    stale["summary_stale"] = False
    stale["summary_reason"] = ""
    stale["summary_updated_at"] = ""
    save_stale_state(summary_dir, stale)
    return True
