"""v1.1.2 unit & integration tests: YouTube dual-auth cookies validation, non-destructive import, and version lock."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from corpus_factory import __version__
from corpus_factory.adapters.youtube import (
    YOUTUBE_LOGIN_COOKIE_NAMES,
    CookiesImportValidationError,
    import_verified_youtube_cookies_bytes,
    validate_youtube_cookies_bytes,
)
from corpus_factory.desktop_bridge import DesktopBridge, validate_external_url
from corpus_factory.paths import build_runtime_paths
from corpus_factory.web import create_app

_HDR = {"Host": "127.0.0.1:18765", "Origin": "http://127.0.0.1:18765"}
_EXT_STORE_URL = "https://chromewebstore.google.com/detail/get-cookiestxt-locally/cclelndahbckbenkjhflpdbgdldlbecc"
_VALID_SEED_COOKIES = (
    "# Netscape HTTP Cookie File\n"
    ".youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tEXISTING_VALID_SID_SECRET_999\n"
    "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t0\tLOGIN_INFO\tEXISTING_LOGIN_INFO_SECRET_888\n"
)


def test_v112_version_authority_and_lockfile_unchanged() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    assert __version__ == "1.1.2"
    pyproj = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "1.1.2"' in pyproj
    index_html = (repo_root / "app" / "static" / "index.html").read_text(encoding="utf-8")
    assert index_html.count("?v=1.1.2") == 4
    assert "?v=1.1.1" not in index_html
    lock = json.loads((repo_root / "scripts" / "portable_build_lock.json").read_text(encoding="utf-8"))
    assert lock["app_version"] == "1.1.2"
    assert len(lock["packages"]) == 56


@pytest.mark.parametrize(
    ("case_name", "payload", "expected_code"),
    [
        ("empty_bytes", b"", "COOKIES_EMPTY_FILE"),
        ("whitespace_only", b"   \r\n\t  \n", "COOKIES_EMPTY_FILE"),
        ("json_array", b'[{"domain": ".youtube.com", "name": "SID", "value": "BAD_JSON_SECRET"}]', "COOKIES_JSON_FORMAT"),
        ("json_object", b'{"cookies": [{"name": "SID", "value": "BAD_JSON_OBJ_SECRET"}]}', "COOKIES_JSON_FORMAT"),
        ("plain_garbage", b"just pasted random text without tabs", "COOKIES_INVALID_NETSCAPE"),
        ("missing_header", b".youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tNO_HDR_SECRET\n", "COOKIES_INVALID_NETSCAPE"),
        ("bad_column_count", b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\n", "COOKIES_INVALID_NETSCAPE"),
        ("binary_nul", b"\x00\x01\x02binary", "COOKIES_INVALID_NETSCAPE"),
        ("non_utf8", b"\xff\xfe\x80\x81", "COOKIES_INVALID_NETSCAPE"),
        (
            "wrong_domain_store",
            b"# Netscape HTTP Cookie File\n.chromewebstore.google.com\tTRUE\t/\tTRUE\t2147483647\tNID\tSTORE_VAL_777\n",
            "COOKIES_NO_YOUTUBE_DOMAIN",
        ),
        (
            "guest_youtube_only",
            b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tPREF\tGUEST_PREF_555\n.youtube.com\tTRUE\t/\tTRUE\t0\tVISITOR_INFO1_LIVE\tVISITOR_444\n",
            "COOKIES_MISSING_LOGIN_SESSION",
        ),
        (
            "expired_login_session",
            b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t1000\tSID\tEXPIRED_SID_333\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tPREF\tPREF_222\n",
            "COOKIES_MISSING_LOGIN_SESSION",
        ),
    ],
)
def test_v112_cookies_staged_validation_http_preserves_existing(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    case_name: str,
    payload: bytes,
    expected_code: str,
) -> None:
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / f"ud_{case_name}"))
    c = TestClient(app)
    auth = app.state.youtube_auth_store

    # Seed an existing valid cookies file and verify bad imports never overwrite or mutate generation.
    seed_state = auth.save_verified_cookies(_VALID_SEED_COOKIES)
    seed_bytes = app.state.paths.youtube_cookies_path.read_bytes()
    seed_gen = seed_state["cookies_generation"]

    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        resp = c.post(
            "/api/auth/youtube/cookies",
            headers=_HDR,
            files={"file": ("cookies.txt", payload, "text/plain")},
        )
    assert resp.status_code == 400, f"[{case_name}] expected 400, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert body["ok"] is False
    assert body["error_code"] == expected_code
    assert body["code"] == expected_code
    assert str(body.get("error") or "").strip()
    assert str(body.get("error_en") or "").strip()

    # Zero cookie plaintext leak in response body or logs
    raw_blob = json.dumps(body, ensure_ascii=False) + "\n" + caplog.text
    for secret in ("BAD_JSON_SECRET", "BAD_JSON_OBJ_SECRET", "NO_HDR_SECRET", "STORE_VAL_777", "GUEST_PREF_555", "EXPIRED_SID_333", "EXISTING_VALID_SID_SECRET_999"):
        assert secret not in raw_blob

    # Existing valid file & auth generation untouched
    assert app.state.paths.youtube_cookies_path.read_bytes() == seed_bytes
    after = auth.snapshot()
    assert after["cookies_generation"] == seed_gen
    assert after["cookie_health"] == "valid"
    assert after["platform_verification_state"] == "clear"


def test_v112_cookies_json_body_and_desktop_bridge_diagnostics_and_valid_import(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"))
    c = TestClient(app)
    auth = app.state.youtube_auth_store

    # Seed valid file and mark bot verification required to verify valid re-import clears it.
    seed_state = auth.save_verified_cookies(_VALID_SEED_COOKIES)
    auth.mark_bot_verification(seed_state["cookies_sha256"], seed_state["cookies_generation"])
    assert c.get("/api/auth/youtube/status").json()["verification_required"] is True

    # JSON endpoint catches empty & JSON format without touching disk
    r_empty = c.post("/api/auth/youtube/cookies", headers=_HDR, json={"content": ""})
    assert r_empty.status_code == 400 and r_empty.json()["error_code"] == "COOKIES_EMPTY_FILE"
    r_json = c.post("/api/auth/youtube/cookies", headers=_HDR, json={"content": '[{"name":"SID","value":"X"}]'})
    assert r_json.status_code == 400 and r_json.json()["error_code"] == "COOKIES_JSON_FORMAT"

    # Desktop bridge shares identical staged diagnostics & preserves existing valid file
    bad_file = tmp_path / "bad_guest.txt"
    bad_file.write_text("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tPREF\tONLY_GUEST_123\n", encoding="utf-8")
    good_file = tmp_path / "good_export.txt"
    # Typical Get cookies.txt LOCALLY format: expires=0 for session cookie + #HttpOnly_ prefix
    good_file.write_text(
        "# Netscape HTTP Cookie File\n"
        "# http://curl.haxx.se/rfc/cookie_spec.html\n"
        ".youtube.com\tTRUE\t/\tTRUE\t0\tSAPISID\tFRESH_SAPISID_SECRET_ABC\n"
        "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t2147483647\t__Secure-3PSID\tFRESH_3PSID_SECRET_DEF\n",
        encoding="utf-8",
    )
    selected = {"path": str(bad_file)}
    bridge = DesktopBridge(
        app=app,
        bound_port=18765,
        dialog_handlers={"pick_file": lambda _kind: selected["path"]},
    )
    orig_bytes = app.state.paths.youtube_cookies_path.read_bytes()
    res_bad = bridge.pick_youtube_cookies_file()
    assert res_bad["ok"] is False
    assert res_bad["cancelled"] is False
    assert res_bad["error_code"] == "COOKIES_MISSING_LOGIN_SESSION"
    assert res_bad["code"] == "COOKIES_MISSING_LOGIN_SESSION"
    assert res_bad["error"] and res_bad["error_en"]
    assert "ONLY_GUEST_123" not in json.dumps(res_bad, ensure_ascii=False)
    assert app.state.paths.youtube_cookies_path.read_bytes() == orig_bytes

    # Valid import succeeds and resets cookie_health="valid", verification_required=False
    selected["path"] = str(good_file)
    caplog.clear()
    with caplog.at_level(logging.INFO):
        res_ok = bridge.pick_youtube_cookies_file()
    assert res_ok["ok"] is True
    assert res_ok["has_cookies"] is True
    assert res_ok["cookies_count"] == 2
    assert res_ok["cookie_health"] == "valid"
    assert res_ok["platform_verification_state"] == "clear"
    assert res_ok["verification_required"] is False
    assert "FRESH_SAPISID_SECRET_ABC" not in json.dumps(res_ok) + caplog.text
    assert "FRESH_3PSID_SECRET_DEF" not in json.dumps(res_ok) + caplog.text

    stat = c.get("/api/auth/youtube/status").json()
    assert stat["has_cookies"] is True
    assert stat["cookie_health"] == "valid"
    assert stat["verification_required"] is False


@pytest.mark.parametrize("cookie_name", sorted(YOUTUBE_LOGIN_COOKIE_NAMES))
def test_v112_all_shared_login_cookie_names_accepted(tmp_path: Path, cookie_name: str) -> None:
    sample = f"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\t{cookie_name}\tVAL_TOKEN\n".encode("utf-8")
    norm, count = validate_youtube_cookies_bytes(sample)
    assert count == 1 and cookie_name in norm


def test_v112_extension_store_url_passes_bridge_validator_and_blocks_loopback() -> None:
    assert validate_external_url(_EXT_STORE_URL) == _EXT_STORE_URL
    for bad in ("http://127.0.0.1:18765/", "javascript:alert(1)", "file:///etc/passwd"):
        with pytest.raises(ValueError):
            validate_external_url(bad)


def test_v112_import_helper_rejects_before_calling_auth_store(tmp_path: Path) -> None:
    class _SpyStore:
        def __init__(self) -> None:
            self.called = False

        def save_verified_cookies(self, _data: Any) -> dict[str, Any]:
            self.called = True
            return {"cookie_health": "valid", "platform_verification_state": "clear"}

    spy = _SpyStore()
    with pytest.raises(CookiesImportValidationError) as exc_info:
        import_verified_youtube_cookies_bytes(b'{"a":1}', auth_store=spy)  # type: ignore[arg-type]
    assert exc_info.value.error_code == "COOKIES_JSON_FORMAT"
    assert spy.called is False


def test_v112_codex_p2_02_boundary_and_minimized_storage(tmp_path: Path) -> None:
    now = 1800000000.0
    # 1. Mixed YouTube guest + Google login MUST be rejected
    mixed_guest = (
        "# Netscape HTTP Cookie File\n"
        ".youtube.com\tTRUE\t/\tTRUE\t2147483647\tPREF\tGUEST_ONLY\n"
        ".google.com\tTRUE\t/\tTRUE\t2147483647\tSID\tGOOGLE_ONLY_SID\n"
    ).encode("utf-8")
    with pytest.raises(CookiesImportValidationError) as e1:
        validate_youtube_cookies_bytes(mixed_guest, now_ts=now)
    assert e1.value.error_code == "COOKIES_MISSING_LOGIN_SESSION"

    # 2. Exact expiry == now MUST be treated as expired (matches MozillaCookieJar)
    eq_exp = f"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t{int(now)}\tSID\tEQ_EXP_SID\n".encode("utf-8")
    with pytest.raises(CookiesImportValidationError) as e2:
        validate_youtube_cookies_bytes(eq_exp, now_ts=now)
    assert e2.value.error_code == "COOKIES_MISSING_LOGIN_SESSION"

    # 3. Trailing whitespace in cookie name MUST be rejected
    ws_name = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID \tWS_NAME_VAL\n"
    with pytest.raises(CookiesImportValidationError) as e3:
        validate_youtube_cookies_bytes(ws_name, now_ts=now)
    assert e3.value.error_code == "COOKIES_INVALID_NETSCAPE"

    # 4. Unrelated third-party domain records MUST be stripped from persisted cookies.txt
    with_extra = (
        "# Netscape HTTP Cookie File\n"
        ".example.org\tTRUE\t/\tTRUE\t2147483647\tOTHER\tTHIRD_PARTY_SECRET\n"
        ".youtube.com\tTRUE\t/\tTRUE\t2147483647\tSAPISID\tYT_VALID_TOKEN\n"
    ).encode("utf-8")
    norm, cnt = validate_youtube_cookies_bytes(with_extra, now_ts=now)
    assert cnt == 1
    assert "example.org" not in norm
    assert "THIRD_PARTY_SECRET" not in norm
    assert "SAPISID" in norm


def test_v112_codex_p2_03_no_chained_cookie_leak_and_scrubber() -> None:
    from corpus_factory.security import scrub_sensitive_text

    # Parse failure with synthetic token must NOT attach raw exception chain
    bad_raw = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\t\xff\xfeCHAIN_SECRET_777\n"
    with pytest.raises(CookiesImportValidationError) as exc_info:
        validate_youtube_cookies_bytes(bad_raw)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None or exc_info.value.__suppress_context__ is True
    assert "CHAIN_SECRET_777" not in str(exc_info.value)

    # Scrubber masks standalone SID and full 7-column Netscape cookie lines
    netscape_line = ".youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tSTANDALONE_SID_SECRET_999"
    scrubbed = scrub_sensitive_text(netscape_line)
    assert "STANDALONE_SID_SECRET_999" not in scrubbed
    kv_sid = "SID=KV_SID_SECRET_888; other=1"
    assert "KV_SID_SECRET_888" not in scrub_sensitive_text(kv_sid)


def test_v112_codex_p2_04_http_oserror_returns_structured_500(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"))
    c = TestClient(app)

    def _boom(_raw_bytes: bytes, **_kw: Any) -> tuple[dict[str, Any], int]:
        raise OSError("disk full raw secret detail")

    monkeypatch.setattr("corpus_factory.web.app.import_verified_youtube_cookies_bytes", _boom)
    resp = c.post(
        "/api/auth/youtube/cookies",
        headers=_HDR,
        files={"file": ("cookies.txt", _VALID_SEED_COOKIES.encode("utf-8"), "text/plain")},
    )
    assert resp.status_code == 500
    body = resp.json()
    assert body["error_code"] == "COOKIES_IMPORT_FAILED"
    assert body["code"] == "COOKIES_IMPORT_FAILED"
    assert "disk full raw secret detail" not in json.dumps(body, ensure_ascii=False)


def test_v112_codex_p1_02_status_exposes_paused_execution_gen(tmp_path: Path) -> None:
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"))
    with app.state.db.transaction() as con:
        job = app.state.db.create_job_in_tx(
            con,
            job_id="yt_paused_gen_job",
            platform="youtube",
            domain="coding_ai",
            job_kind="creator_harvest",
            target_kind="creator",
            target_url="https://www.youtube.com/@demo_gen",
            creator_slug="demo_gen",
            status="paused_auth",
        )
    c = TestClient(app)
    stat = c.get("/api/auth/youtube/status").json()
    assert stat["paused_youtube_job_id"] == "yt_paused_gen_job"
    assert stat["paused_youtube_execution_gen"] == job["execution_gen"]


def test_v112_codex_p3_01_open_external_url_false_and_suppressed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"))
    bridge = DesktopBridge(app=app, bound_port=18765)

    monkeypatch.setenv("CF_NO_OS_OPEN", "1")
    r_sup = bridge.open_external_url(_EXT_STORE_URL)
    assert r_sup["ok"] is True and r_sup["opened"] is False and r_sup["suppressed_by_env"] is True

    monkeypatch.delenv("CF_NO_OS_OPEN", raising=False)
    monkeypatch.setattr("corpus_factory.desktop_bridge.webbrowser.open", lambda _u: False)
    r_fail = bridge.open_external_url(_EXT_STORE_URL)
    assert r_fail["ok"] is False and r_fail["opened"] is False and r_fail["error_code"] == "OPEN_FAILED"

