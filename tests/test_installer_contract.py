"""Contract tests for Inno Setup 6 standard installer scripts and packaging hygiene."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0000FE0F]")
_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]")
_UTF8_BOM = b"\xef\xbb\xbf"


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _read_utf8_bom_text(path: Path) -> str:
    raw = path.read_bytes()
    assert raw.startswith(_UTF8_BOM), f"Expected UTF-8 with BOM: {path.name}"
    return raw.decode("utf-8-sig")


def test_installer_iss_and_isl_encoding_privacy_and_zero_emoji() -> None:
    repo = _repo_root()
    uname = (os.environ.get("USERNAME") or os.environ.get("USER") or "").strip()
    user_path_re = re.compile(rf"Users[\\/]+{re.escape(uname)}(?![A-Za-z0-9])", re.IGNORECASE) if uname else None

    for rel in ("scripts/installer.iss", "scripts/installer_zh_CN.isl"):
        fp = repo / rel
        assert fp.is_file(), f"Missing {rel}"
        text = _read_utf8_bom_text(fp)
        assert not _EMOJI_RE.search(text), f"Unicode emoji found in {rel}"
        drive_hit = _DRIVE_PATH_RE.search(text)
        assert drive_hit is None, f"Hardcoded drive path in {rel}: {drive_hit.group(0)}"
        if user_path_re:
            assert not user_path_re.search(text), f"OS username path leaked in {rel}"


def test_installer_iss_required_directives_and_safety_hooks() -> None:
    repo = _repo_root()
    iss = _read_utf8_bom_text(repo / "scripts" / "installer.iss")

    required_tokens = (
        "AppId={{8D27B110-D207-4B7A-9E11-D2LAB7YBDIST}",
        "PrivilegesRequired=lowest",
        r"DefaultDirName={autopf}\YB-Distill",
        "DisableDirPage=no",
        "DisableProgramGroupPage=yes",
        "Compression=lzma2/fast",
        "SolidCompression=no",
        "LZMAUseSeparateProcess=yes",
        "DiskSpanning=no",
        "ArchitecturesAllowed=x64compatible",
        "ArchitecturesInstallIn64BitMode=x64compatible",
        "CloseApplications=yes",
        "RestartApplications=no",
        "[InstallDelete]",
        r'Name: "{app}\app"',
        "NextButtonClick",
        "PrepareToInstall",
        "InitializeUninstall",
        "CurUninstallStepChanged",
        "FILE_ATTRIBUTE_REPARSE_POINT",
        "KEEPUSERDATA",
        "WIPEUSERDATA",
        "MB_DEFBUTTON1",
        ".data_dir.lock",
        ".webview2_profile.lock",
        "youtube_browser",
        "WAIT_HANDLE_MAX_MS = 5000",
        "WAIT_HANDLE_STEP_MS = 250",
        "ShouldCreateStartMenuIcons",
        "/NOICONS",
    )
    for token in required_tokens:
        assert token in iss, f"Missing required installer directive/hook: {token}"

    # Verify [InstallDelete] never deletes user_data.
    install_delete_block = iss.split("[InstallDelete]", 1)[1].split("[", 1)[0]
    assert "user_data" not in install_delete_block.lower(), "[InstallDelete] must never touch user_data"

    # Verify [Files] never bundles user_data.
    files_block = iss.split("[Files]", 1)[1].split("[", 1)[0]
    assert "user_data" not in files_block.lower(), "[Files] must never bundle user_data"


def test_installer_ps1_scripts_ast_privacy_emoji_and_version_source() -> None:
    repo = _repo_root()
    scripts = ("scripts/build_installer.ps1", "scripts/verify_installer_cleanroom.ps1")
    for rel in scripts:
        fp = repo / rel
        assert fp.is_file(), f"Missing {rel}"
        text = fp.read_text(encoding="utf-8-sig")
        assert not _EMOJI_RE.search(text), f"Unicode emoji found in {rel}"
        drive_hit = _DRIVE_PATH_RE.search(text)
        assert drive_hit is None, f"Hardcoded drive path in {rel}: {drive_hit.group(0)}"
        assert "__version__" in text, f"{rel} must read version from app/corpus_factory/__init__.py"

        # Parse via PowerShell AST without executing side effects.
        ps_check = (
            "$err = $null; $tok = $null; "
            "[void][System.Management.Automation.Language.Parser]::ParseFile($env:YB_AST_TARGET, [ref]$tok, [ref]$err); "
            "if ($err -and $err.Count -gt 0) { $err | ForEach-Object { Write-Error $_.Message }; exit 1 }"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_check],
            capture_output=True,
            text=True,
            env={**os.environ, "YB_AST_TARGET": str(fp)},
        )
        assert proc.returncode == 0, f"PowerShell AST parse failed for {rel}: {proc.stderr or proc.stdout}"


def test_gitignore_ignores_local_tools_and_dist() -> None:
    repo = _repo_root()
    lines = [line.strip() for line in (repo / ".gitignore").read_text(encoding="utf-8").splitlines()]
    assert ".tools/" in lines
    assert "dist/" in lines
