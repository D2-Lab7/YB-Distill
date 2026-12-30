"""Library writer, tree browser, keyword filter, and UTF-8-SIG index.csv persistence."""

from __future__ import annotations

import csv
import os
from uuid import uuid4
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from corpus_factory.models import WorkMetadata
from corpus_factory.security import resolve_safe_subpath

INDEX_COLUMNS = (
    "item_id",
    "platform",
    "domain",
    "creator_slug",
    "content_type",
    "canonical_url",
    "publish_date",
    "title",
    "subtitle_source",
    "vad_speech_ratio",
    "transcript_chars",
    "ocr_chars",
    "keyframe_count",
    "md_file",
    "media_retained",
    "harvested_at",
)


def write_raw_markdown_and_index(
    *,
    corpus_library_dir: Path,
    work: WorkMetadata,
    content_type: str,
    markdown_body: str,
    subtitle_source: str = "",
    vad_speech_ratio: float = 0.0,
    transcript_chars: int = 0,
    ocr_chars: int = 0,
    keyframe_count: int = 0,
    media_retained: bool = False,
    staged_dir: Path | None = None,
    journal_id: str | None = None,
) -> Path | list[dict[str, Any]]:
    """Persist lightweight raw Markdown with YAML frontmatter and append/update UTF-8-SIG index.csv."""
    base_dir = (
        corpus_library_dir / work.domain / "_singles"
        if work.harvest_scope == "single"
        else corpus_library_dir / work.domain / work.creator_slug
    )
    raw_dir = base_dir / "raw"
    staging = staged_dir is not None or journal_id is not None
    if staging:
        from corpus_factory.engine.recovery import build_manifest_entry, _hash
        from corpus_factory.security import assert_no_reparse_point
        assert_no_reparse_point(raw_dir, corpus_library_dir)
        if not (corpus_library_dir / work.domain).is_dir():
            raise ValueError("DOMAIN_MISSING")
        staged_dir = Path(staged_dir or base_dir)
        journal_id = journal_id or uuid4().hex
        if not re.fullmatch(r"[\w-]+", journal_id):
            raise ValueError("非法发布编号")
        assert_no_reparse_point(staged_dir)
        staged_dir.mkdir(parents=True, exist_ok=True)
    else:
        raw_dir.mkdir(parents=True, exist_ok=True)

    pdate = work.publish_date or "00000000"
    md_name = f"{pdate}_{work.item_id}.md"
    md_path = raw_dir / md_name
    harvested_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

    meta = {
        "work_uid": f"{work.platform}:{work.domain}:{work.harvest_scope}:{work.creator_slug}:{work.item_id}",
        "item_id": work.item_id,
        "platform": work.platform,
        "domain": work.domain,
        "creator_slug": work.creator_slug,
        "harvest_scope": work.harvest_scope,
        "work_type": work.work_type,
        "content_type": content_type,
        "canonical_url": work.canonical_url,
        "publish_date": pdate,
        "duration_sec": round(float(work.duration_sec or 0.0), 2),
        "title": work.title,
        "subtitle_source": subtitle_source,
        "vad_speech_ratio": round(float(vad_speech_ratio or 0.0), 4),
        "keyframe_count": int(keyframe_count),
        "media_retained": bool(media_retained),
        "user_note": work.user_note,
        "harvested_at": harvested_at,
    }
    fm = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False).strip()
    note_banner = f"> 分析备注：{work.user_note}\n\n" if (work.user_note or "").strip() else ""
    full_md = f"---\n{fm}\n---\n\n# {work.title or work.item_id}\n\n{note_banner}{markdown_body.strip()}\n"
    if staging:
        if Path(md_name).name != md_name:
            raise ValueError("非法文稿名")
        validate_markdown_identity(md_path, meta["work_uid"])
        staged_md = staged_dir / f"{md_name}.staged.{journal_id}.tmp"
        staged_csv = staged_dir / f"index.csv.staged.{journal_id}.tmp"
        with staged_md.open("x", encoding="utf8") as f:
            f.write(full_md)
            f.flush()
            os.fsync(f.fileno())
    else:
        md_path.write_text(full_md, encoding="utf-8")

    # Update UTF-8-SIG index.csv without losing existing rows
    csv_path = base_dir / "index.csv"
    if staging:
        old_csv = _hash(csv_path) if csv_path.exists() else None
    rows: dict[str, dict[str, Any]] = {}
    if csv_path.is_file():
        with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                rid = str(row.get("item_id") or "")
                if rid:
                    rows[rid] = dict(row)
    rows[work.item_id] = {
        "item_id": work.item_id,
        "platform": work.platform,
        "domain": work.domain,
        "creator_slug": work.creator_slug,
        "content_type": content_type,
        "canonical_url": work.canonical_url,
        "publish_date": pdate,
        "title": work.title,
        "subtitle_source": subtitle_source,
        "vad_speech_ratio": f"{float(vad_speech_ratio or 0.0):.4f}",
        "transcript_chars": str(int(transcript_chars)),
        "ocr_chars": str(int(ocr_chars)),
        "keyframe_count": str(int(keyframe_count)),
        "md_file": f"raw/{md_name}",
        "media_retained": "1" if media_retained else "0",
        "harvested_at": harvested_at,
    }
    with (staged_csv if staging else csv_path).open("x" if staging else "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(INDEX_COLUMNS))
        writer.writeheader()
        for rid in sorted(rows.keys()):
            writer.writerow({col: rows[rid].get(col, "") for col in INDEX_COLUMNS})
    if staging:
        index = build_manifest_entry("index_csv", staged_csv, csv_path, journal_id)
        if index.get("old_sha256") != old_csv:
            raise RuntimeError("暂存期间索引已变化")
        return [build_manifest_entry("raw_markdown", staged_md, md_path, journal_id), index]
    return md_path


def validate_markdown_identity(md_path: Path, expected_work_uid: str) -> bool:
    """缺失或空稿可重抓。身份冲突必须显式停止。"""
    if not md_path.is_file():
        return False
    text = md_path.read_text("utf-8-sig")
    if not text.strip():
        return False
    if text.startswith("---\n"):
        match = re.search(r"^---[ \t]*$", text[4:], re.M)
        if not match:
            raise ValueError("frontmatter 未闭合")
        try:
            meta = yaml.safe_load(text[4:4 + match.start()])
        except yaml.YAMLError as exc:
            raise ValueError("frontmatter 解析失败") from exc
        if not isinstance(meta, dict) or meta.get("work_uid", expected_work_uid) != expected_work_uid:
            raise ValueError("WORK_UID_MISMATCH")
    return True


def _extract_item_id_from_doc(rel_path: str, content: str) -> str:
    m = re.search(r"item_id:\s*['\"]?([A-Za-z0-9_-]+)['\"]?", content)
    if m:
        return m.group(1)
    name = Path(rel_path).stem
    parts = name.split("_")
    if len(parts) >= 2 and re.match(r"^[A-Za-z0-9_-]{6,}$", parts[1]):
        return parts[1]
    return ""


def build_library_tree(
    corpus_library_dir: Path,
    *,
    keyword: str = "",
    domain_order: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Build categorized tree honoring configured domain_order: Domain -> Fusion / Cards / Singles / Raw."""
    kw = (keyword or "").strip().lower()
    if not corpus_library_dir.is_dir():
        return []

    dirs = [d for d in corpus_library_dir.iterdir() if d.is_dir() and not d.name.startswith(".")]
    order_rank = {slug: idx for idx, slug in enumerate(domain_order or [])}
    dirs.sort(key=lambda d: (0, order_rank[d.name], d.name) if d.name in order_rank else (1, 0, d.name))

    tree: list[dict[str, Any]] = []
    for domain_dir in dirs:
        from corpus_factory.distill.core_sop import load_stale_state

        stale = load_stale_state(domain_dir / "_summary")
        stale_summary = bool(stale.get("summary_stale"))
        stale_creators = set((stale.get("stale_creators") or {}).keys())

        groups: dict[str, list[dict[str, Any]]] = {
            "fusion": [],
            "cards": [],
            "singles": [],
            "raw": [],
        }
        for md_file in sorted(domain_dir.rglob("*.md")):
            rel = md_file.relative_to(corpus_library_dir).as_posix()
            text = md_file.read_text(encoding="utf-8", errors="replace")
            if kw and kw not in rel.lower() and kw not in text.lower():
                continue
            item_id = _extract_item_id_from_doc(rel, text[:800])
            entry: dict[str, Any] = {"name": md_file.name, "rel_path": rel, "item_id": item_id, "stale": False}
            if "/_summary/" in f"/{rel}":
                entry["stale"] = stale_summary
                groups["fusion"].append(entry)
            elif "/_singles/distilled/" in f"/{rel}":
                groups["singles"].append(entry)
            elif "/distilled/" in f"/{rel}":
                creator_dir_name = md_file.parent.parent.name
                entry["stale"] = creator_dir_name in stale_creators
                groups["cards"].append(entry)
            elif md_file.name == "_domain_lens.md":
                groups["fusion"].append(entry)
            else:
                groups["raw"].append(entry)

        tree.append({
            "domain": domain_dir.name,
            "groups": groups,
            "stale_summary": stale_summary,
            "stale_creators": sorted(stale_creators),
        })
    return tree


def remove_index_csv_row(base_dir: Path, item_id: str) -> dict[str, Any] | None:
    """Remove an item_id row from UTF-8-SIG index.csv and return the removed row if present."""
    csv_path = base_dir / "index.csv"
    if not csv_path.is_file():
        return None
    removed: dict[str, Any] | None = None
    rows: dict[str, dict[str, Any]] = {}
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            rid = str(row.get("item_id") or "")
            if not rid:
                continue
            if rid == item_id:
                removed = dict(row)
            else:
                rows[rid] = dict(row)
    if removed is None:
        return None
    tmp = csv_path.with_suffix(".csv.tmp")
    with tmp.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(INDEX_COLUMNS))
        writer.writeheader()
        for rid in sorted(rows.keys()):
            writer.writerow({col: rows[rid].get(col, "") for col in INDEX_COLUMNS})
    tmp.replace(csv_path)
    return removed


def upsert_index_csv_row(base_dir: Path, row: dict[str, Any]) -> None:
    """Insert or update a row inside UTF-8-SIG index.csv atomically."""
    base_dir.mkdir(parents=True, exist_ok=True)
    csv_path = base_dir / "index.csv"
    item_id = str(row.get("item_id") or "").strip()
    if not item_id:
        return
    rows: dict[str, dict[str, Any]] = {}
    if csv_path.is_file():
        with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            for existing in csv.DictReader(fh):
                rid = str(existing.get("item_id") or "")
                if rid:
                    rows[rid] = dict(existing)
    rows[item_id] = {col: row.get(col, "") for col in INDEX_COLUMNS}
    tmp = csv_path.with_suffix(".csv.tmp")
    with tmp.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(INDEX_COLUMNS))
        writer.writeheader()
        for rid in sorted(rows.keys()):
            writer.writerow({col: rows[rid].get(col, "") for col in INDEX_COLUMNS})
    tmp.replace(csv_path)


def validate_markdown_frontmatter(md_path: Path) -> None:
    """Validate YAML frontmatter syntax when a Markdown file starts with frontmatter fences."""
    if not md_path.is_file():
        return
    raw = md_path.read_text(encoding="utf-8", errors="replace")
    text = raw.lstrip("\ufeff")
    if not text.startswith("---\n") and not text.startswith("---\r\n"):
        return
    end_idx = text.find("\n---", 3)
    if end_idx < 0:
        raise ValueError(f"Markdown YAML frontmatter 缺少结束分隔符：{md_path.name}")
    fm_text = text[3:end_idx].strip()
    try:
        meta = yaml.safe_load(fm_text)
    except Exception as exc:
        raise ValueError(f"Markdown YAML frontmatter 解析失败（{md_path.name}）：{exc}") from exc
    if not isinstance(meta, dict):
        raise ValueError(f"Markdown YAML frontmatter 必须为字典对象：{md_path.name}")


def rewrite_markdown_frontmatter_domain(md_path: Path, *, new_domain: str, new_work_uid: str) -> None:
    """Update domain and work_uid fields in YAML frontmatter; raise Fail-Loud on malformed YAML."""
    if not md_path.is_file():
        return
    raw = md_path.read_text(encoding="utf-8", errors="replace")
    has_bom = raw.startswith("\ufeff")
    text = raw.lstrip("\ufeff")
    if not text.startswith("---\n") and not text.startswith("---\r\n"):
        return
    end_idx = text.find("\n---", 3)
    if end_idx < 0:
        raise ValueError(f"Markdown YAML frontmatter 缺少结束分隔符：{md_path.name}")
    fm_text = text[3:end_idx].strip()
    after_fm = text[end_idx + 4 :]
    try:
        meta = yaml.safe_load(fm_text)
    except Exception as exc:
        raise ValueError(f"Markdown YAML frontmatter 解析失败（{md_path.name}）：{exc}") from exc
    if not isinstance(meta, dict):
        raise ValueError(f"Markdown YAML frontmatter 必须为字典对象：{md_path.name}")
    meta["domain"] = new_domain
    if "work_uid" in meta or new_work_uid:
        meta["work_uid"] = new_work_uid
    new_fm = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False).strip()
    updated = ("\ufeff" if has_bom else "") + f"---\n{new_fm}\n---{after_fm}"
    tmp = md_path.with_suffix(".md.tmp")
    tmp.write_text(updated, encoding="utf-8")
    tmp.replace(md_path)


def _extract_work_uid_from_doc(content: str) -> str:
    m = re.search(r"work_uid:\s*['\"]?([^\r\n'\"]+)['\"]?", content)
    return m.group(1).strip() if m else ""


def read_library_document(corpus_library_dir: Path, rel_path: str) -> dict[str, Any]:
    target = resolve_safe_subpath(corpus_library_dir, rel_path)
    if not target.is_file() or target.suffix.lower() != ".md":
        raise FileNotFoundError(f"文档不存在：{rel_path}")
    text = target.read_text(encoding="utf-8", errors="replace")
    return {
        "rel_path": target.relative_to(corpus_library_dir.resolve()).as_posix(),
        "name": target.name,
        "content": text,
        "work_uid": _extract_work_uid_from_doc(text[:1200]),
        "item_id": _extract_item_id_from_doc(rel_path, text[:1200]),
    }
