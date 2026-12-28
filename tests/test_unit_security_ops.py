"""Gate 1 unit tests: localhost security, masking, disk breaker, process-tree kill, privacy regex scan."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from corpus_factory.config import ConfigStore, mask_proxy_url, mask_secret
from corpus_factory.paths import (
    RuntimeDirectoryNotWritableError,
    build_runtime_paths,
    resolve_binary,
    verify_runtime_writable,
)
from corpus_factory.proc_guard import DiskSpaceLowError, ProcessTreeManager, check_disk_free_space
from corpus_factory.security import (
    OriginBlockedError,
    PathTraversalError,
    export_diagnostics_zip,
    find_available_port,
    resolve_safe_subpath,
    scrub_sensitive_text,
    validate_safe_slug,
    validate_same_origin,
)
from corpus_factory.web import create_app


def test_same_origin_allows_localhost_and_blocks_evil_origin() -> None:
    validate_same_origin(method="POST", host_header="127.0.0.1:18765", origin_header="http://127.0.0.1:18765")
    validate_same_origin(method="GET", host_header="evil.example", origin_header="https://evil.example")
    with pytest.raises(OriginBlockedError):
        validate_same_origin(method="POST", host_header="127.0.0.1:18765", origin_header="https://evil.example")
    with pytest.raises(OriginBlockedError):
        validate_same_origin(method="PUT", host_header="127.0.0.1:18765", origin_header="null")
    with pytest.raises(OriginBlockedError):
        validate_same_origin(method="DELETE", host_header="evil.example")
    with pytest.raises(OriginBlockedError):
        validate_same_origin(method="POST", host_header="127.0.0.1:18765", referer_header="https://evil.example/x")


def test_fastapi_middleware_blocks_cross_origin_post(tmp_path: Path) -> None:
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"))
    client = TestClient(app)
    resp = client.post(
        "/api/domains",
        json={"label": "合法赛道", "slug": "valid_d"},
        headers={"Host": "127.0.0.1:18765", "Origin": "https://attacker.example"},
    )
    assert resp.status_code == 403


def test_validate_safe_slug_and_path_traversal(tmp_path: Path) -> None:
    assert validate_safe_slug("中文赛道_01") == "中文赛道_01"
    for bad in ("", "..", "../etc", "a/b", "a\\b", "CON", "bad:name", "trail."):
        with pytest.raises(PathTraversalError):
            validate_safe_slug(bad)

    base = tmp_path / "lib"
    base.mkdir()
    assert resolve_safe_subpath(base, "domain/raw/a.md") == (base / "domain" / "raw" / "a.md").resolve()
    with pytest.raises(PathTraversalError):
        resolve_safe_subpath(base, "../secret.txt")
    with pytest.raises(PathTraversalError):
        resolve_safe_subpath(base, "/etc/passwd")


def test_api_key_and_proxy_masking_and_preserve_on_update(tmp_path: Path) -> None:
    assert mask_secret("sk-1234567890abcdef") == "sk-****cdef"
    assert mask_secret("tiny") == "****"
    assert mask_proxy_url("http://alice:superpass@127.0.0.1:7897") == "http://alice:****@127.0.0.1:7897"

    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    store = ConfigStore(paths)
    store.update(
        {
            "llm": {"api_key": "sk-REALKEYVALUE9999", "base_url": "http://127.0.0.1:1234/v1", "model": "m"},
            "network": {"youtube_proxy": "http://u:secretpw@127.0.0.1:7897"},
        }
    )
    pub = store.get_public()
    assert pub["llm"]["api_key"] == "sk-****9999"
    assert "REALKEYVALUE" not in pub["llm"]["api_key"]
    assert "secretpw" not in pub["network"]["youtube_proxy"]

    # Updating with masked placeholder MUST preserve real secret
    store.update({"llm": {"api_key": pub["llm"]["api_key"]}, "network": {"youtube_proxy": pub["network"]["youtube_proxy"]}})
    internal = store.get_internal()
    assert internal["llm"]["api_key"] == "sk-REALKEYVALUE9999"
    assert internal["network"]["youtube_proxy"] == "http://u:secretpw@127.0.0.1:7897"


def test_disk_space_breaker_raises_when_below_threshold(tmp_path: Path) -> None:
    ok_info = check_disk_free_space(tmp_path, min_free_gb=0.01)
    assert ok_info["free_gb"] > 0.01
    with pytest.raises(DiskSpaceLowError, match="剩余空间不足"):
        check_disk_free_space(tmp_path, min_free_gb=999999.0)


def test_process_tree_manager_kills_child_and_releases_lock(tmp_path: Path) -> None:
    locked_file = tmp_path / "locked.tmp"
    pm = ProcessTreeManager()
    script = (
        f"import time; f=open(r'{locked_file}', 'w'); f.write('busy'); f.flush(); "
        "time.sleep(30)"
    )
    proc = pm.spawn([sys.executable, "-c", script])
    # Give child brief moment to open the file handle
    import time

    for _ in range(20):
        if locked_file.exists():
            break
        time.sleep(0.05)
    assert proc.pid in pm.active_pids()
    res = pm.stop_all()
    assert res["killed_count"] == 1
    assert pm.active_pids() == []
    # File MUST be deletable with zero WinError 32 lock
    locked_file.unlink()
    assert not locked_file.exists()


def test_resolve_binary_prefers_app_bin(tmp_path: Path) -> None:
    fake_app = tmp_path / "app"
    fake_bin = fake_app / "bin"
    fake_bin.mkdir(parents=True)
    exe_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    target = fake_bin / exe_name
    target.write_bytes(b"bin")
    assert resolve_binary("ffmpeg", app_dir=fake_app) == target.resolve()


def test_verify_runtime_writable_blocks_archive_temp_path(tmp_path: Path) -> None:
    bad_dir = tmp_path / "Temp" / "Rar$EXa123"
    with pytest.raises(RuntimeDirectoryNotWritableError, match="压缩包临时目录"):
        verify_runtime_writable(bad_dir)
    verify_runtime_writable(tmp_path / "normal_dir")


def test_find_available_port_steps_past_busy_port() -> None:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        busy_port = s.getsockname()[1]
        picked = find_available_port(busy_port, max_tries=10)
        assert picked != busy_port


def test_diagnostics_zip_scrubs_keys_proxies_cookies_and_username(tmp_path: Path) -> None:
    uname = os.environ.get("USERNAME") or os.environ.get("USER") or "testuser"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    (logs_dir / "app.log").write_text(
        f"Authorization: Bearer sk-SUPERSECRETTOKEN1234\n"
        f"proxy=http://alice:mypw987@127.0.0.1:7897\n"
        f"sessionid=abc999xyz\n"
        f"home=/Users/{uname}/work\n",
        encoding="utf-8",
    )
    out_zip = tmp_path / "diag.zip"
    export_diagnostics_zip(
        output_zip_path=out_zip,
        redacted_config={"llm": {"api_key": "sk-****1234"}},
        env_summary={"user_hint": uname},
        db_summary={"total_works": 1},
        logs_dir=logs_dir,
        extra_secrets=["SUPERSECRETTOKEN1234", "mypw987"],
    )
    with zipfile.ZipFile(out_zip, "r") as zf:
        combined = "\n".join(zf.read(n).decode("utf-8") for n in zf.namelist())
    assert "SUPERSECRETTOKEN1234" not in combined
    assert "mypw987" not in combined
    assert "abc999xyz" not in combined
    if len(uname) >= 3:
        assert not re.search(rf"(?<![A-Za-z0-9]){re.escape(uname)}(?![A-Za-z0-9])", combined)


def test_scrub_sensitive_text_generic_patterns() -> None:
    raw = "key=sk-AbCdEfGhIjKlMnOpQrSt ghp_12345678901234567890 AIzaSyA12345678901234567890"
    cleaned = scrub_sensitive_text(raw)
    assert "AbCdEfGhIjKlMnOpQrSt" not in cleaned
    assert "12345678901234567890" not in cleaned
    assert "AIzaSyA12345678901234567890" not in cleaned


def test_repo_generic_privacy_and_drive_path_scan() -> None:
    """Generic regex privacy scan ONLY (never embed private brand/project terms in tests)."""
    repo_root = Path(__file__).resolve().parents[1]
    drive_path_re = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]")
    secret_re = re.compile(r"(?:sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,})")
    uname = (os.environ.get("USERNAME") or os.environ.get("USER") or "").strip()
    user_path_re = re.compile(rf"Users[\\/]+{re.escape(uname)}(?![A-Za-z0-9])", re.IGNORECASE) if uname else None

    proc = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "--cached", "--others", "--exclude-standard"],
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        rel_files = sorted({l.strip() for l in proc.stdout.splitlines() if l.strip()})
    else:
        rel_files = [
            p.relative_to(repo_root).as_posix()
            for p in repo_root.rglob("*")
            if p.is_file()
            and not any(part in ("user_data", ".venv", ".git", "__pycache__", ".pytest_cache") for part in p.parts)
        ]

    forbidden_tracked = ("user_data/", ".local_profile/", ".db", "cookies")
    violations: list[str] = []
    for rel in rel_files:
        fp = repo_root / rel
        if not fp.is_file():
            continue
        low = rel.lower()
        for bad in forbidden_tracked:
            if bad in low and not rel.startswith("tests/"):
                violations.append(f"forbidden tracked file: {rel}")
        if fp.suffix.lower() not in (".py", ".md", ".yaml", ".yml", ".toml", ".html", ".css", ".js", ".bat", ".txt", ".ps1", ".cs"):
            continue
        text = fp.read_text(encoding="utf-8", errors="replace")
        # Skip scanning regex literals inside this test file itself
        if fp.name == "test_unit_security_ops.py":
            continue
        for m in drive_path_re.finditer(text):
            violations.append(f"hardcoded drive path in {rel}: {m.group(0)}")
        for m in secret_re.finditer(text):
            violations.append(f"secret-like token in {rel}: {m.group(0)[:10]}...")
        if user_path_re and user_path_re.search(text):
            violations.append(f"OS user path leaked in {rel}")
    assert not violations, f"Privacy scan violations: {violations}"
