"""Export purified, dual-tier high-signal Markdown knowledge packs for AI Agents and LLMs."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from corpus_factory.distill.core_sop import load_stale_state, parse_card_frontmatter
from corpus_factory.security import PathTraversalError, resolve_safe_subpath, validate_safe_slug

_FRONTMATTER_RE = re.compile(r"\A\ufeff?---\r?\n.*?\r?\n---\r?\n*", re.DOTALL)
_MULTI_BLANK_RE = re.compile(r"\n{3,}")
_INVALID_FNAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_SUMMARY_DATE_RE = re.compile(r"_(\d{8})(?:_(\d{6})(?:_(\d{6}))?)?(?:_[0-9A-Za-z-]+)?\.md$")


def _safe_filename_stem(raw: str, fallback: str = "Topic") -> str:
    cleaned = _INVALID_FNAME_RE.sub("_", (raw or "").strip()).strip(" ._")
    cleaned = re.sub(r"_+", "_", cleaned)
    return (cleaned[:60].strip(" ._")) or fallback


def _assert_inside_base(target: Path, base_resolved: Path, raw_label: str) -> None:
    try:
        target.resolve().relative_to(base_resolved)
    except ValueError as exc:
        raise PathTraversalError(f"路径越界被拦截：{raw_label!r}") from exc


def _safe_read_text(target: Path, base_resolved: Path, raw_label: str, *, max_chars: int | None = None) -> str:
    _assert_inside_base(target, base_resolved, raw_label)
    if max_chars is None:
        return target.read_text(encoding="utf-8", errors="replace")
    with target.open("r", encoding="utf-8", errors="replace") as fh:
        return fh.read(max_chars)


def _purify_markdown_for_agent(raw_md: str) -> str:
    """Strip BOM/YAML frontmatter and verbose ZH/EN incremental update logs while respecting fenced code blocks."""
    text = (raw_md or "").lstrip("\ufeff").replace("\r\n", "\n")
    text = _FRONTMATTER_RE.sub("", text).strip()

    lines = text.splitlines()
    out: list[str] = []
    in_fence = False
    fence_marker = ""
    skip_inc_log = False

    for line in lines:
        fm = _FENCE_RE.match(line)
        if fm:
            marker = fm.group(1)
            if not in_fence:
                in_fence = True
                fence_marker = marker[0] * len(marker)
            elif line.lstrip().startswith(fence_marker):
                in_fence = False
                fence_marker = ""
            if not skip_inc_log:
                out.append(line)
            continue

        if not in_fence:
            if re.match(r"^##\s+(?:增量更新日志|Incremental Update Log)\b", line, flags=re.I):
                skip_inc_log = True
                continue
            if skip_inc_log and re.match(r"^##\s+(?!#)", line):
                if not re.match(r"^##\s+\d{4}[-/年]?\d{2}", line):
                    skip_inc_log = False
                else:
                    continue
            if skip_inc_log:
                continue

            if line.startswith("# "):
                out.append("#### " + line[2:].strip())
                continue
            if line.startswith("## "):
                out.append("##### " + line[3:].strip())
                continue
        if not skip_inc_log:
            out.append(line)

    cleaned = "\n".join(out)
    cleaned = _MULTI_BLANK_RE.sub("\n\n", cleaned).strip()
    return cleaned


def _display_doc_title(md_path: Path, raw_md: str) -> str:
    body = _FRONTMATTER_RE.sub("", (raw_md or "").lstrip("\ufeff").replace("\r\n", "\n")).strip()
    for line in body.splitlines():
        s = line.strip()
        if s.startswith("# "):
            return s[2:].strip()
    return md_path.stem


def _anchor_id(text: str, idx: int) -> str:
    slug = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff_-]+", "-", text).strip("-").lower()
    return f"sec-{idx}-{slug[:24]}" if slug else f"sec-{idx}"


def _read_summary_mode(md_path: Path, base_resolved: Path | None = None) -> str:
    if "全量总库" in md_path.name or "专题总库" in md_path.name:
        return "full"
    if "增量融合" in md_path.name:
        return "incremental"
    try:
        raw_head = (
            _safe_read_text(md_path, base_resolved, md_path.name, max_chars=1000)
            if base_resolved is not None
            else md_path.read_text(encoding="utf-8", errors="replace")[:1000]
        )
        meta, _ = parse_card_frontmatter(raw_head)
        fm_mode = str(meta.get("fusion_mode") or "").strip().lower()
        if fm_mode in ("full", "incremental"):
            return fm_mode
    except PathTraversalError:
        raise
    except Exception:
        pass
    return "other"


def _summary_sort_key(md_path: Path, base_resolved: Path | None = None) -> tuple[str, str, str, int, str]:
    """Chronological sort key using date, HHMMSS, optional microseconds/created_at, and mtime_ns (never random UUID hex)."""
    m = _SUMMARY_DATE_RE.search(md_path.name)
    date_tok = m.group(1) if m else "00000000"
    hms_tok = m.group(2) if m else "000000"
    usec_tok = (m.group(3) or "") if m else ""
    epoch_ns = 0
    try:
        raw_head = (
            _safe_read_text(md_path, base_resolved, md_path.name, max_chars=1000)
            if base_resolved is not None
            else md_path.read_text(encoding="utf-8", errors="replace")[:1000]
        )
        meta, _ = parse_card_frontmatter(raw_head)
        ca = str(meta.get("created_at") or "").strip()
        if ca:
            dt = datetime.fromisoformat(ca)
            epoch_ns = int(dt.timestamp() * 1_000_000_000)
    except PathTraversalError:
        raise
    except Exception:
        epoch_ns = 0
    if epoch_ns == 0:
        try:
            epoch_ns = int(md_path.stat().st_mtime_ns)
        except OSError:
            epoch_ns = 0
    return (date_tok, hms_tok, usec_tok, epoch_ns, md_path.name)


def select_latest_summary_chain(summary_dir: Path, *, base_resolved: Path | None = None) -> list[Path]:
    """Return latest full baseline PLUS all strictly newer incremental summaries in chronological order."""
    if not summary_dir.is_dir():
        return []
    guard_base = base_resolved or summary_dir.parent.resolve()
    all_sum: list[Path] = []
    for p in summary_dir.glob("*.md"):
        if p.is_file():
            _assert_inside_base(p, guard_base, p.name)
            all_sum.append(p)
    if not all_sum:
        return []
    ordered = sorted(all_sum, key=lambda p: _summary_sort_key(p, guard_base))
    full_sums = [p for p in ordered if _read_summary_mode(p, guard_base) == "full"]
    if not full_sums:
        return ordered
    latest_full = full_sums[-1]
    base_key = _summary_sort_key(latest_full, guard_base)
    newer_inc = [
        p
        for p in ordered
        if _read_summary_mode(p, guard_base) == "incremental" and _summary_sort_key(p, guard_base) > base_key
    ]
    return [latest_full, *newer_inc]


def _build_source_index_markdown(domain_dir: Path, *, max_rows: int = 200) -> tuple[str, int]:
    """Build a compact traceable Source Work Index table from raw/*.md frontmatter."""
    domain_resolved = domain_dir.resolve()
    seen: dict[str, dict[str, str]] = {}
    for md_file in sorted(domain_dir.rglob("raw/*.md")):
        if not md_file.is_file():
            continue
        _assert_inside_base(md_file, domain_resolved, md_file.name)
        try:
            raw_head = _safe_read_text(md_file, domain_resolved, md_file.name, max_chars=1800)
            meta, _ = parse_card_frontmatter(raw_head)
        except PathTraversalError:
            raise
        except Exception:
            continue
        iid = str(meta.get("item_id") or "").strip()
        if not iid or iid in seen:
            continue
        title = str(meta.get("title") or md_file.stem).replace("|", "\\|").strip()
        pdate = str(meta.get("publish_date") or "").strip()
        url = str(meta.get("canonical_url") or "").strip()
        seen[iid] = {
            "item_id": iid,
            "publish_date": pdate,
            "title": title[:80],
            "canonical_url": url,
        }
    if not seen:
        return "", 0
    rows = sorted(seen.values(), key=lambda r: (r["publish_date"], r["item_id"]), reverse=True)[:max_rows]
    lines = [
        "## 来源作品索引（Source Index）",
        "",
        "| 作品 ID | 发布日期 | 标题 | 原始链接 |",
        "| --- | --- | --- | --- |",
    ]
    for r in rows:
        link = f"[链接]({r['canonical_url']})" if r["canonical_url"].startswith(("http://", "https://")) else (r["canonical_url"] or "-")
        lines.append(f"| `{r['item_id']}` | {r['publish_date'] or '-'} | {r['title']} | {link} |")
    if len(seen) > max_rows:
        lines.append(f"\n> 仅展示最新 {max_rows} / {len(seen)} 条来源作品索引。")
    return "\n".join(lines), len(seen)


def _estimate_tokens_from_text(text: str) -> int:
    if not text:
        return 0
    cjk = len(re.findall(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]", text))
    other = max(0, len(text) - cjk)
    return max(1, int(round(cjk * 1.15 + other / 3.8)))


def _assemble_agent_pack(
    *,
    corpus_library_dir: Path,
    domain: str,
    domain_label: str = "",
    scope: str = "topic",
    tier: str = "full",
    rel_doc_path: str = "",
) -> tuple[str, str, dict[str, Any]]:
    eff_scope = (scope or "topic").strip().lower()
    if eff_scope not in ("topic", "doc"):
        raise ValueError(f"不支持的导出范围：{scope!r}（仅支持 topic 或 doc）")
    eff_tier = (tier or "full").strip().lower()
    if eff_tier not in ("full", "compact"):
        raise ValueError(f"不支持的导出档位：{tier!r}（仅支持 full 或 compact）")

    exported_at = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
    base_resolved = corpus_library_dir.resolve()

    if eff_scope == "doc":
        if not (rel_doc_path or "").strip():
            raise ValueError("导出单篇知识包时必须指定文档路径。")
        md_path = resolve_safe_subpath(corpus_library_dir, rel_doc_path)
        _assert_inside_base(md_path, base_resolved, rel_doc_path)
        if not md_path.is_file() or md_path.suffix.lower() != ".md":
            raise FileNotFoundError(f"文档不存在：{rel_doc_path}")
        raw_md = md_path.read_text(encoding="utf-8", errors="replace")
        title = _display_doc_title(md_path, raw_md)
        purified = _purify_markdown_for_agent(raw_md)
        parts = [
            f"# {title} · AI Agent 投喂知识包",
            "",
            f"> 导出时间：{exported_at}｜来源：单篇精纯文档｜已自动剔除前置元信息与冗长历史更新流水",
            "> 使用建议：可直接放入项目 Agent 知识库、System Prompt 上下文或 RAG 资料目录，优先遵循文中的适用前提、关键参数与避坑红线。",
            "",
            "---",
            "",
            purified or "（正文为空）",
            "",
        ]
        full_text = "\n".join(parts)
        fname = f"{_safe_filename_stem(md_path.stem, 'Note')}_Agent_Knowledge_Pack.md"
        meta = {
            "doc_count": 1,
            "summary_count": 0,
            "card_count": 0,
            "single_count": 1,
            "source_count": 0,
            "stale_warning": False,
            "stale_summary": False,
            "stale_creators": [],
            "tier": "doc",
        }
        return full_text, fname, meta

    safe_domain = validate_safe_slug(domain, field_name="专题")
    domain_dir = (base_resolved / safe_domain).resolve()
    _assert_inside_base(domain_dir, base_resolved, domain)

    if not domain_dir.is_dir():
        raise FileNotFoundError("当前专题暂无已提炼的精华笔记，请先在「知识蒸馏」中生成后再导出。")

    summary_dir = domain_dir / "_summary"
    stale_path = summary_dir / "_stale_state.yaml"
    if stale_path.exists():
        _assert_inside_base(stale_path, domain_dir, "_stale_state.yaml")
    summary_files = select_latest_summary_chain(summary_dir, base_resolved=domain_dir)
    stale = load_stale_state(summary_dir)
    stale_creators = sorted((stale.get("stale_creators") or {}).keys())
    stale_summary = bool(stale.get("summary_stale"))
    stale_warning = bool(stale_summary or stale_creators)

    card_files: list[Path] = []
    single_distilled_files: list[Path] = []
    if eff_tier == "full" or not summary_files:
        for child in sorted(domain_dir.iterdir()):
            if not child.is_dir() or child.name.startswith("_"):
                continue
            dist_dir = child / "distilled"
            if not dist_dir.is_dir():
                continue
            for cp in sorted(dist_dir.glob("*_方法论与信号卡片.md")):
                if cp.is_file():
                    _assert_inside_base(cp, domain_dir, str(cp.name))
                    card_files.append(cp)

        singles_dist_dir = domain_dir / "_singles" / "distilled"
        if singles_dist_dir.is_dir():
            for sp in sorted(singles_dist_dir.glob("*.md")):
                if sp.is_file():
                    _assert_inside_base(sp, domain_dir, str(sp.name))
                    single_distilled_files.append(sp)

    if not summary_files and not card_files and not single_distilled_files:
        raise FileNotFoundError("当前专题暂无已提炼的精华笔记，请先在「知识蒸馏」中生成后再导出。")

    label = (domain_label or safe_domain).strip()
    toc_lines: list[str] = []
    body_sections: list[str] = []
    sec_idx = 1

    if summary_files:
        body_sections.append("## 一、专题汇总总库（含全量基线与后续最新增量）")
        body_sections.append("")
        toc_lines.append("- **一、专题汇总总库**")
        for sf in summary_files:
            raw = _safe_read_text(sf, domain_dir, str(sf.name))
            title = _display_doc_title(sf, raw)
            anc = _anchor_id(title, sec_idx)
            toc_lines.append(f"  - [{title}](#{anc})")
            body_sections.append(f'<a id="{anc}"></a>')
            body_sections.append(f"### 1.{sec_idx} {title}")
            body_sections.append("")
            body_sections.append(_purify_markdown_for_agent(raw))
            body_sections.append("")
            body_sections.append("---")
            body_sections.append("")
            sec_idx += 1

    if card_files:
        body_sections.append("## 二、博主方法论精华卡")
        body_sections.append("")
        toc_lines.append("- **二、博主方法论精华卡**")
        card_num = 1
        for cf in card_files:
            raw = _safe_read_text(cf, domain_dir, str(cf.name))
            title = _display_doc_title(cf, raw)
            creator_name = cf.parent.parent.name
            anc = _anchor_id(creator_name, sec_idx)
            stale_mark = " *(来源有变更 · 建议重提)*" if creator_name in stale_creators else ""
            toc_lines.append(f"  - [{creator_name} · {title}](#{anc})")
            body_sections.append(f'<a id="{anc}"></a>')
            body_sections.append(f"### 2.{card_num} {creator_name} · {title}{stale_mark}")
            body_sections.append("")
            body_sections.append(_purify_markdown_for_agent(raw))
            body_sections.append("")
            body_sections.append("---")
            body_sections.append("")
            card_num += 1
            sec_idx += 1

    if single_distilled_files:
        body_sections.append("## 三、精选单条深度拆解")
        body_sections.append("")
        toc_lines.append("- **三、精选单条深度拆解**")
        s_num = 1
        for sf in single_distilled_files:
            raw = _safe_read_text(sf, domain_dir, str(sf.name))
            title = _display_doc_title(sf, raw)
            anc = _anchor_id(title, sec_idx)
            toc_lines.append(f"  - [{title}](#{anc})")
            body_sections.append(f'<a id="{anc}"></a>')
            body_sections.append(f"### 3.{s_num} {title}")
            body_sections.append("")
            body_sections.append(_purify_markdown_for_agent(raw))
            body_sections.append("")
            body_sections.append("---")
            body_sections.append("")
            s_num += 1
            sec_idx += 1

    source_md, source_count = _build_source_index_markdown(domain_dir)
    if source_md:
        toc_lines.append("- **来源作品索引（Source Index）**")
        body_sections.append(source_md)
        body_sections.append("")

    tier_label = "精简规则包（System Prompt 核心结论与红线）" if eff_tier == "compact" else "完整资料包（总库 + 博主方法论卡 + 单条精拆 + 来源索引）"
    stale_banner: list[str] = []
    if stale_warning:
        stale_parts = []
        if stale_summary:
            stale_parts.append("专题总库")
        if stale_creators:
            stale_parts.append(f"博主卡片（{', '.join(stale_creators)}）")
        stale_banner = [
            f"> **提示（来源有变更 · 建议重提）**：以下已提炼产物引用的源素材近期被移动或删除：{ ' / '.join(stale_parts) }。建议重提或重新汇总后再作决策依据。",
            "",
        ]

    header_lines = [
        f"# {label} · AI Agent 投喂知识包",
        "",
        f"> 导出档位：**{tier_label}**｜导出时间：{exported_at}｜专题标识：`{safe_domain}`",
        f"> 收录统计：汇总总库 **{len(summary_files)}** 份 · 博主精华卡 **{len(card_files)}** 份 · 单条精拆 **{len(single_distilled_files)}** 份 · 来源作品索引 **{source_count}** 条",
        "> 去噪说明：已自动剥离 YAML 元信息与冗长历史更新日志，保留最新全量基线及其后全部增量汇总、量化参数、适用前提、共识分歧与避坑红线。",
        "> 投喂指引：精简规则包适合放入 System Prompt；完整资料包适合挂载项目知识库或 RAG。遇到多博主观点分歧时请结合前提条件判断。",
        "",
        *stale_banner,
        "## 目录",
        "",
        *toc_lines,
        "",
        "---",
        "",
    ]
    full_text = "\n".join(header_lines + body_sections).rstrip() + "\n"
    suffix = "Agent_Rules_Compact.md" if eff_tier == "compact" else "Agent_Knowledge_Pack.md"
    fname = f"{_safe_filename_stem(label, safe_domain)}_{suffix}"
    meta = {
        "doc_count": len(summary_files) + len(card_files) + len(single_distilled_files),
        "summary_count": len(summary_files),
        "card_count": len(card_files),
        "single_count": len(single_distilled_files),
        "source_count": source_count,
        "stale_warning": stale_warning,
        "stale_summary": stale_summary,
        "stale_creators": stale_creators,
        "tier": eff_tier,
    }
    return full_text, fname, meta


def export_agent_knowledge_pack(
    *,
    corpus_library_dir: Path,
    domain: str,
    domain_label: str = "",
    scope: str = "topic",
    tier: str = "full",
    rel_doc_path: str = "",
) -> tuple[bytes, str]:
    """Merge high-signal topic summaries (+ post-full incrementals), cards, singles, and Source Index into one Markdown pack."""
    full_text, fname, _meta = _assemble_agent_pack(
        corpus_library_dir=corpus_library_dir,
        domain=domain,
        domain_label=domain_label,
        scope=scope,
        tier=tier,
        rel_doc_path=rel_doc_path,
    )
    return full_text.encode("utf-8"), fname


def compute_agent_pack_stats(
    *,
    corpus_library_dir: Path,
    domain: str,
    domain_label: str = "",
    scope: str = "topic",
    tier: str = "full",
    rel_doc_path: str = "",
) -> dict[str, Any]:
    """Return live doc count, char count, estimated tokens, and stale warnings without downloading."""
    try:
        full_text, fname, meta = _assemble_agent_pack(
            corpus_library_dir=corpus_library_dir,
            domain=domain,
            domain_label=domain_label,
            scope=scope,
            tier=tier,
            rel_doc_path=rel_doc_path,
        )
    except FileNotFoundError:
        return {
            "ok": True,
            "empty": True,
            "doc_count": 0,
            "char_count": 0,
            "estimated_tokens": 0,
            "stale_warning": False,
            "stale_summary": False,
            "stale_creators": [],
            "filename": "",
            "tier": tier,
        }
    return {
        "ok": True,
        "empty": False,
        "char_count": len(full_text),
        "estimated_tokens": _estimate_tokens_from_text(full_text),
        "filename": fname,
        **meta,
    }
