"""Automated guard enforcing YB-Distill UI design tokens, plain-language copy, and clean assets."""

from __future__ import annotations

import json
import re
import struct
import subprocess
from pathlib import Path

_HEX_COLOR_RE = re.compile(r"(?<![A-Za-z0-9_-])#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})(?![A-Za-z0-9_-])")
_FUNC_COLOR_RE = re.compile(r"\b(?:rgba?|hsla?)\s*\(", re.IGNORECASE)
_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0000FE0F]")
_SCANNED_SUFFIXES = frozenset({".css", ".html", ".htm", ".js", ".mjs", ".svg", ".jinja", ".jinja2", ".j2"})
_EMOJI_SCANNED_SUFFIXES = _SCANNED_SUFFIXES | frozenset({".py", ".md", ".yml", ".yaml", ".iss", ".isl", ".ps1", ".txt", ".bat"})

_FORBIDDEN_COMMON_TERMS = (
    "预留小红书",
    "四轨路由",
    "赛道",
    "模具",
    "CorpusFactory",
)

_FORBIDDEN_HTML_TERMS = (
    "行业透镜",
    "透镜",
    "_domain_lens.md",
    "canonical_url",
    "speech_standard",
    "visual_only",
    "2×2 Contact Sheet",
    "checkpoint",
    "水位线",
    "模式 A",
    "模式 B",
    "TikTok 槽",
)


def find_raw_color_violations(files: list[Path], *, allow_file: Path) -> list[str]:
    allow_resolved = allow_file.resolve()
    violations: list[str] = []
    for fp in files:
        if not fp.is_file() or fp.resolve() == allow_resolved:
            continue
        if fp.suffix.lower() not in _SCANNED_SUFFIXES:
            continue
        text = fp.read_text(encoding="utf-8", errors="replace")
        for line_no, line in enumerate(text.splitlines(), start=1):
            for match in _HEX_COLOR_RE.finditer(line):
                violations.append(f"{fp.name}:{line_no}: hex color {match.group(0)!r}")
            for match in _FUNC_COLOR_RE.finditer(line):
                violations.append(f"{fp.name}:{line_no}: functional color {match.group(0)!r}")
    return violations


def test_ui_design_tokens_no_hardcoded_colors() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    tokens_file = repo_root / "app" / "static" / "tokens.css"
    assert tokens_file.is_file(), "Missing single-source design token file app/static/tokens.css"

    scan_roots = [
        repo_root / "app" / "static",
        repo_root / "app" / "corpus_factory" / "web",
    ]
    targets: list[Path] = []
    for root in scan_roots:
        if root.is_dir():
            targets.extend(sorted(p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts))

    violations = find_raw_color_violations(targets, allow_file=tokens_file)
    assert not violations, f"Raw hardcoded colors detected outside tokens.css: {violations}"

    tokens_text = tokens_file.read_text(encoding="utf-8")
    for required in (
        "--cf-bg-canvas",
        "--cf-text-primary",
        "--cf-accent-primary",
        "--cf-status-ok",
        "--cf-status-warn",
        "--cf-status-danger",
        "--cf-radius-sm",
        "--cf-radius-lg",
        "--cf-space-1",
        "--cf-space-6",
        "--cf-shell-max",
        "--cf-control-height",
    ):
        assert required in tokens_text, f"Missing required token {required} in tokens.css"

    index_html = (repo_root / "app" / "static" / "index.html").read_text(encoding="utf-8")
    assert "mascot.png" in index_html
    assert "yb_hero.jpg" in index_html
    assert "tokens.css" in index_html
    assert "favicon.ico" in index_html

    radius_defs = re.findall(r"(--cf-radius-[a-z0-9-]+)\s*:", tokens_text)
    assert radius_defs == ["--cf-radius-sm", "--cf-radius-lg"], f"Expected strict 2 radius tiers, got {radius_defs}"

    styles_css = (repo_root / "app" / "static" / "styles.css").read_text(encoding="utf-8")
    for ln_no, ln in enumerate(styles_css.splitlines(), start=1):
        m_br = re.search(r"border-radius\s*:\s*([^;]+);", ln)
        if m_br:
            val = m_br.group(1).strip()
            assert val.startswith("var(--cf-radius-"), f"styles.css:{ln_no}: hardcoded border-radius {val!r}"


def test_ui_plain_language_zero_forbidden_jargon() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    index_html = (repo_root / "app" / "static" / "index.html").read_text(encoding="utf-8")
    app_js = (repo_root / "app" / "static" / "app.js").read_text(encoding="utf-8")

    bad: list[str] = []
    for term in _FORBIDDEN_COMMON_TERMS:
        if term in index_html:
            bad.append(f"index.html:{term}")
        if term in app_js:
            bad.append(f"app.js:{term}")
    for term in _FORBIDDEN_HTML_TERMS:
        if term in index_html:
            bad.append(f"index.html:{term}")
    # L02: Also scan dynamic user-facing messages returned by backend API routes
    for rel_py in ("app/corpus_factory/distill/mode_a.py", "app/corpus_factory/web/app.py"):
        py_text = (repo_root / rel_py).read_text(encoding="utf-8")
        for bad_dyn in ("当前赛道无增量可融合", "水位线已保存", "当前无活动水位线需刷新", "水位线错误"):
            if bad_dyn in py_text:
                bad.append(f"{rel_py}:{bad_dyn}")
    assert not bad, f"Forbidden jargon or legacy brand text detected: {bad}"


def test_ui_design_tokens_guard_catches_rogue_colors(tmp_path: Path) -> None:
    tokens = tmp_path / "tokens.css"
    tokens.write_text(":root { --cf-accent-primary: #1d74d8; }\n", encoding="utf-8")
    bad_css = tmp_path / "bad.css"
    bad_css.write_text(".x { color: #ff00aa; background: rgba(0, 0, 0, 0.5); }\n", encoding="utf-8")
    bad_js = tmp_path / "bad.js"
    bad_js.write_text("el.innerHTML = '<span style=\"color:#dc2626\">err</span>';\n", encoding="utf-8")
    clean_css = tmp_path / "clean.css"
    clean_css.write_text(".x { color: var(--cf-accent-primary); }\n", encoding="utf-8")

    violations = find_raw_color_violations([tokens, bad_css, bad_js, clean_css], allow_file=tokens)
    assert len(violations) == 3
    assert any("bad.css" in v and "#ff00aa" in v for v in violations)
    assert any("bad.css" in v and "rgba(" in v for v in violations)
    assert any("bad.js" in v and "#dc2626" in v for v in violations)


def _assert_clean_png(path: Path) -> None:
    assert path.is_file(), f"Missing PNG asset: {path}"
    raw = path.read_bytes()
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    pos = 8
    chunks: list[str] = []
    while pos < len(raw):
        length = struct.unpack(">I", raw[pos : pos + 4])[0]
        chunks.append(raw[pos + 4 : pos + 8].decode("ascii"))
        pos += 12 + length
    assert set(chunks).issubset({"IHDR", "IDAT", "IEND"}), f"Unexpected PNG metadata chunks in {path}: {chunks}"


def _assert_clean_jpg(path: Path) -> None:
    assert path.is_file(), f"Missing JPEG asset: {path}"
    raw = path.read_bytes()
    assert raw[:3] == b"\xff\xd8\xff", f"Invalid JPEG header in {path}"
    for marker in (b"Exif", b"http://ns.adobe.com/xap", b"ICC_PROFILE"):
        assert marker not in raw, f"Unexpected JPEG metadata marker {marker!r} in {path}"


def test_mascot_hero_and_ico_assets_exist_and_are_clean() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    _assert_clean_png(repo_root / "app" / "static" / "assets" / "mascot.png")
    _assert_clean_png(repo_root / "docs" / "assets" / "social_preview.png")
    _assert_clean_jpg(repo_root / "app" / "static" / "assets" / "yb_hero.jpg")
    _assert_clean_jpg(repo_root / "docs" / "assets" / "yb_hero.jpg")

    for rel in ("app/static/assets/favicon.ico", "app/assets/yb_distill.ico"):
        ico = repo_root / rel
        assert ico.is_file(), f"Missing icon: {rel}"
        assert struct.unpack("<HHH", ico.read_bytes()[:6]) == (0, 1, 6)


def find_emoji_violations(files: list[Path]) -> list[str]:
    violations: list[str] = []
    for fp in files:
        if not fp.is_file() or fp.suffix.lower() not in _EMOJI_SCANNED_SUFFIXES:
            continue
        text = fp.read_text(encoding="utf-8", errors="replace")
        for line_no, line in enumerate(text.splitlines(), start=1):
            for match in _EMOJI_RE.finditer(line):
                violations.append(f"{fp.name}:{line_no}: emoji {match.group(0)!r}")
    return violations


def test_ui_zero_unicode_emojis() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "--cached", "--others", "--exclude-standard"],
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        targets = [repo_root / rel.strip() for rel in proc.stdout.splitlines() if rel.strip()]
    else:
        targets = sorted(
            p
            for p in repo_root.rglob("*")
            if p.is_file() and not any(part in (".git", ".venv", "__pycache__", "dist", "user_data", ".tools") for part in p.parts)
        )
    violations = find_emoji_violations(targets)
    assert not violations, f"Unicode emoji characters detected in repository files: {violations}"


def test_emoji_guard_catches_sample_emojis(tmp_path: Path) -> None:
    bad_html = tmp_path / "bad.html"
    bad_html.write_text("<button>\U0001F4D6 Manual</button>\n", encoding="utf-8")
    bad_js = tmp_path / "bad.js"
    bad_js.write_text("const msg = '\u2705 ok';\n", encoding="utf-8")
    clean_js = tmp_path / "clean.js"
    clean_js.write_text("const msg = 'OK';\n", encoding="utf-8")
    hits = find_emoji_violations([bad_html, bad_js, clean_js])
    assert len(hits) == 2
    assert any("bad.html" in h for h in hits)
    assert any("bad.js" in h for h in hits)


def test_i18n_dictionary_parity_and_zero_missing_keys() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    i18n_js = repo_root / "app" / "static" / "i18n.js"
    assert i18n_js.is_file(), "Missing app/static/i18n.js"

    script = (
        "const fs = require('fs'); const vm = require('vm'); "
        "const ctx = { window: {} }; "
        f"vm.runInNewContext(fs.readFileSync({json.dumps(str(i18n_js))}, 'utf8'), ctx); "
        "console.log(JSON.stringify(ctx.window.YB_I18N));"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    data = json.loads(proc.stdout)
    assert set(data.keys()) == {"zh-CN", "en"}
    zh_keys = set(data["zh-CN"].keys())
    en_keys = set(data["en"].keys())
    assert zh_keys == en_keys, f"i18n key mismatch: only_zh={zh_keys - en_keys}, only_en={en_keys - zh_keys}"
    for lang in ("zh-CN", "en"):
        empty = [k for k, v in data[lang].items() if not str(v).strip()]
        assert not empty, f"Empty i18n values in {lang}: {empty}"

    index_html = (repo_root / "app" / "static" / "index.html").read_text(encoding="utf-8")
    html_keys = set(re.findall(r'data-i18n(?:-[a-z]+)?="([^"]+)"', index_html))
    missing_html = sorted(html_keys - zh_keys)
    assert not missing_html, f"Missing i18n keys referenced by index.html: {missing_html}"

    app_js = (repo_root / "app" / "static" / "app.js").read_text(encoding="utf-8")
    js_keys = set(re.findall(r'\bt\(\s*["\']([a-zA-Z0-9_.-]+)["\']', app_js))
    missing_js = sorted(js_keys - zh_keys)
    assert not missing_js, f"Missing i18n keys referenced by app.js: {missing_js}"

    # S03: Check dynamic enum key families used via template strings
    required_dynamic = {
        "platform.douyin",
        "platform.youtube",
        "ctype.speech_standard",
        "ctype.visual_demo",
        "ctype.visual_only",
        "ctype.image_carousel",
        "distill.sync_pending",
        "distill.sync_updated",
        "distill.sync_fused",
        "stage.resolving",
        "stage.transcribing",
        "stage.harvesting",
        "stage.whisper_downloading",
        "stage.distilling",
        "test.OK",
        "test.OK_VLM",
        "test.YT_OK",
        "test.AUTH_FAILED",
        "test.NOT_FOUND",
        "test.TIMEOUT",
        "test.CONNECT_ERROR",
        "test.INVALID_RESPONSE",
    }
    missing_dyn = sorted(required_dynamic - zh_keys)
    assert not missing_dyn, f"Missing dynamic i18n keys: {missing_dyn}"
