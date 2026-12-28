"""Export Markdown documents with embedded responsive images and tables to .docx."""

from __future__ import annotations

import io
import re
from pathlib import Path
from urllib.parse import unquote

from docx import Document
from docx.shared import Inches
from PIL import Image

from corpus_factory.security import resolve_safe_subpath

_IMG_RE = re.compile(r"!\[(?P<alt>[^\]\n]*(?:\[[^\]\n]*\][^\]\n]*)*)\]\((?P<src>[^)]+)\)")
_HEADING_RE = re.compile(r"^(#{1,4})\s+(.*)$")


def _compute_fit_width_inches(img_path: Path, max_width_in: float = 5.6) -> float:
    try:
        with Image.open(img_path) as im:
            w, h = im.size
            if w <= 0 or h <= 0:
                return max_width_in
            if h > w * 1.4:
                return min(max_width_in, 3.6)
            return max_width_in
    except OSError:
        return max_width_in


def _try_resolve_local_image(src: str, *, md_dir: Path, corpus_library_dir: Path) -> Path | None:
    cleaned = unquote((src or "").strip()).split("?", 1)[0].strip()
    if not cleaned or cleaned.lower().startswith(("http://", "https://", "data:")):
        return None
    if cleaned.startswith("/api/library/asset"):
        return None
    cand = (md_dir / cleaned).resolve()
    try:
        cand.relative_to(corpus_library_dir.resolve())
    except ValueError:
        return None
    return cand if cand.is_file() else None


def _flush_table(doc: Document, table_lines: list[str]) -> None:
    rows: list[list[str]] = []
    for line in table_lines:
        stripped = line.strip().strip("|")
        cells = [c.strip() for c in stripped.split("|")]
        if all(re.match(r"^:?-{2,}:?$", c) for c in cells if c):
            continue
        rows.append(cells)
    if not rows:
        return
    cols = max(len(r) for r in rows)
    table = doc.add_table(rows=len(rows), cols=cols)
    table.style = "Table Grid"
    for r_idx, r in enumerate(rows):
        for c_idx in range(cols):
            table.cell(r_idx, c_idx).text = r[c_idx] if c_idx < len(r) else ""


def export_markdown_to_docx_bytes(
    *,
    corpus_library_dir: Path,
    rel_md_path: str,
    max_image_width_in: float = 5.6,
) -> tuple[bytes, str]:
    """Convert a library Markdown file (including relative keyframe/carousel images & tables) into .docx bytes."""
    md_path = resolve_safe_subpath(corpus_library_dir, rel_md_path)
    if not md_path.is_file():
        raise FileNotFoundError(f"待导出的 Markdown 文档不存在：{rel_md_path}")

    raw_text = md_path.read_text(encoding="utf-8", errors="replace")
    # Strip YAML frontmatter for cleaner export
    body = raw_text
    if body.startswith("---"):
        parts = body.split("---", 2)
        if len(parts) >= 3:
            body = parts[2].lstrip("\r\n")

    doc = Document()
    doc.core_properties.title = md_path.stem
    md_dir = md_path.parent

    lines = body.replace("\r\n", "\n").split("\n")
    table_buf: list[str] = []

    def flush_tbl() -> None:
        nonlocal table_buf
        if table_buf:
            _flush_table(doc, table_buf)
            table_buf = []

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("|") and stripped.endswith("|") and "|" in stripped[1:-1]:
            table_buf.append(stripped)
            continue
        flush_tbl()

        if not stripped:
            continue

        hm = _HEADING_RE.match(stripped)
        if hm:
            level = min(4, len(hm.group(1)))
            doc.add_heading(hm.group(2).strip(), level=level)
            continue

        # Check standalone or inline image references
        img_matches = list(_IMG_RE.finditer(stripped))
        if img_matches:
            residual = _IMG_RE.sub("", stripped).strip()
            if residual:
                doc.add_paragraph(residual)
            for match in img_matches:
                alt = match.group("alt").strip()
                src = match.group("src").strip()
                img_file = _try_resolve_local_image(src, md_dir=md_dir, corpus_library_dir=corpus_library_dir)
                if img_file is not None:
                    width_in = _compute_fit_width_inches(img_file, max_width_in=max_image_width_in)
                    doc.add_picture(str(img_file), width=Inches(width_in))
                    if alt:
                        cap = doc.add_paragraph(alt)
                        cap.italic = True
                else:
                    doc.add_paragraph(f"[图片: {alt or src}]")
            continue

        if stripped.startswith(">"):
            p = doc.add_paragraph(stripped.lstrip("> ").strip())
            p.paragraph_format.left_indent = Inches(0.25)
            continue

        if stripped.startswith(("- ", "* ")):
            doc.add_paragraph(stripped[2:].strip(), style="List Bullet")
            continue

        doc.add_paragraph(stripped)

    flush_tbl()
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue(), f"{md_path.stem}.docx"
