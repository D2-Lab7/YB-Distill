"""v1.1.1 unit & integration tests: native isolated YouTube browser auth, URL decoding, and mismatch routing."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import threading
import time
from http.cookiejar import MozillaCookieJar
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from yt_dlp.cookies import YoutubeDLCookieJar

from corpus_factory.adapters.douyin.parser import parse_douyin_targets
from corpus_factory.adapters.youtube.browser_auth import (
    YouTubeBrowserAuthManager,
    _LoopbackCdpClient,
    cdp_cookies_to_netscape,
    fetch_debugger_ws_url,
    filter_youtube_cookies,
    find_native_browser_executable,
    is_safe_youtube_open_url,
    verify_netscape_cookies_file,
)
from corpus_factory.adapters.youtube.parser import parse_youtube_target
from corpus_factory.engine.error_classifier import YouTubeAuthStateStore
from corpus_factory.paths import build_runtime_paths
from corpus_factory.security import scrub_sensitive_text
from corpus_factory.web import create_app

_WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_server_send(conn: socket.socket, text: str, *, fragment_size: int = 0) -> None:
    raw = text.encode("utf-8")
    if fragment_size and len(raw) > fragment_size:
        parts = [raw[i : i + fragment_size] for i in range(0, len(raw), fragment_size)]
    else:
        parts = [raw]
    for idx, part in enumerate(parts):
        fin = 0x80 if idx == len(parts) - 1 else 0x00
        opcode = 0x01 if idx == 0 else 0x00
        hdr = bytearray([fin | opcode])
        n = len(part)
        if n < 126:
            hdr.append(n)
        elif n < 65536:
            hdr.append(126)
            hdr.extend(struct.pack("!H", n))
        else:
            hdr.append(127)
            hdr.extend(struct.pack("!Q", n))
        conn.sendall(bytes(hdr) + part)


def _ws_server_recv_frame(conn: socket.socket, buf: bytearray) -> tuple[int, bytes] | None:
    def _exact(k: int) -> bytes:
        while len(buf) < k:
            chunk = conn.recv(65536)
            if not chunk:
                return b""
            buf.extend(chunk)
        out = bytes(buf[:k])
        del buf[:k]
        return out

    head = _exact(2)
    if len(head) < 2:
        return None
    op = head[0] & 0x0F
    masked = (head[1] & 0x80) != 0
    ln = head[1] & 0x7F
    if ln == 126:
        ln = struct.unpack("!H", _exact(2))[0]
    elif ln == 127:
        ln = struct.unpack("!Q", _exact(8))[0]
    mk = _exact(4) if masked else b""
    data = _exact(ln)
    if masked:
        data = bytes(b ^ mk[i % 4] for i, b in enumerate(data))
    return op, data


class _FakeCdpServer:
    """Loopback HTTP /json/version + RFC 6455 WebSocket mock server."""

    def __init__(
        self,
        cookies: list[dict[str, Any]],
        *,
        ws_url_override: str = "",
        fragment_size: int = 0,
        send_ping_first: bool = False,
        coalesce_first_frame: bool = False,
    ) -> None:
        self.cookies = cookies
        self.ws_url_override = ws_url_override
        self.fragment_size = fragment_size
        self.send_ping_first = send_ping_first
        self.coalesce_first_frame = coalesce_first_frame
        self.received_methods: list[str] = []
        self.browser_closed = False
        self._stop = threading.Event()

        self._http_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._http_sock.bind(("127.0.0.1", 0))
        self.port = int(self._http_sock.getsockname()[1])
        self._http_sock.listen(5)
        self._http_sock.settimeout(0.2)
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        try:
            self._http_sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._http_sock.accept()
            except OSError:
                continue
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        buf = bytearray()
        try:
            conn.settimeout(3.0)
            while b"\r\n\r\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buf.extend(chunk)
            sep = buf.index(b"\r\n\r\n") + 4
            hdr_blob = bytes(buf[:sep]).decode("latin-1")
            del buf[:sep]
            first_line = hdr_blob.splitlines()[0]
            if first_line.startswith("GET /json/version "):
                ws_url = self.ws_url_override or f"ws://127.0.0.1:{self.port}/devtools/browser/test-id"
                body = json.dumps({"webSocketDebuggerUrl": ws_url, "Browser": "MockEdge/1"}).encode("utf-8")
                resp = (
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
                ).encode("ascii") + body
                conn.sendall(resp)
                return

            if "upgrade: websocket" in hdr_blob.lower():
                key = ""
                for line in hdr_blob.splitlines()[1:]:
                    if line.lower().startswith("sec-websocket-key:"):
                        key = line.split(":", 1)[1].strip()
                        break
                accept = base64.b64encode(hashlib.sha1((key + _WS_MAGIC).encode("ascii")).digest()).decode("ascii")
                hs = (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii")
                if self.coalesce_first_frame:
                    # Send handshake + a harmless unsolicited event in the same TCP write.
                    evt = json.dumps({"method": "Target.targetCreated", "params": {}}).encode("utf-8")
                    hdr = bytearray([0x81, len(evt)])
                    conn.sendall(hs + bytes(hdr) + evt)
                else:
                    conn.sendall(hs)

                while not self._stop.is_set():
                    frame = _ws_server_recv_frame(conn, buf)
                    if frame is None:
                        break
                    op, data = frame
                    if op == 0x8:
                        break
                    if op == 0xA:
                        continue
                    if op != 0x1:
                        continue
                    msg = json.loads(data.decode("utf-8"))
                    method = str(msg.get("method") or "")
                    req_id = msg.get("id")
                    self.received_methods.append(method)
                    if method == "Storage.getCookies":
                        if self.send_ping_first:
                            conn.sendall(bytes([0x89, 2]) + b"hi")
                            # Read pong before answering
                            p_op, p_data = _ws_server_recv_frame(conn, buf) or (0, b"")
                            assert p_op == 0xA and p_data == b"hi"
                        payload = json.dumps({"id": req_id, "result": {"cookies": self.cookies}})
                        _ws_server_send(conn, payload, fragment_size=self.fragment_size)
                    elif method == "Browser.close":
                        self.browser_closed = True
                        payload = json.dumps({"id": req_id, "result": {}})
                        _ws_server_send(conn, payload)
                        break
                    else:
                        _ws_server_send(conn, json.dumps({"id": req_id, "result": {}}))
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


class _FakeProc:
    def __init__(self, pid: int = 999991) -> None:
        self.pid = pid
        self._exited = False
        self.killed = False

    def poll(self) -> int | None:
        return 0 if self._exited else None

    def wait(self, timeout: float = 3.0) -> int:
        if not self._exited:
            raise TimeoutError("still running")
        return 0

    def kill(self) -> None:
        self.killed = True
        self._exited = True

    def mark_exited(self) -> None:
        self._exited = True


def test_find_native_browser_prefers_edge_and_falls_back_to_chrome(tmp_path: Path) -> None:
    edge_exe = tmp_path / "Microsoft" / "Edge" / "Application" / "msedge.exe"
    chrome_exe = tmp_path / "Google" / "Chrome" / "Application" / "chrome.exe"
    chrome_exe.parent.mkdir(parents=True)
    chrome_exe.write_bytes(b"mz")

    with patch.dict(os.environ, {"ProgramFiles(x86)": str(tmp_path), "ProgramFiles": str(tmp_path), "LocalAppData": str(tmp_path)}, clear=False), \
         patch("corpus_factory.adapters.youtube.browser_auth._query_windows_app_path", return_value=None), \
         patch("corpus_factory.adapters.youtube.browser_auth.shutil.which", return_value=None):
        exe, name = find_native_browser_executable()
        assert name == "chrome" and exe == chrome_exe.resolve()

        edge_exe.parent.mkdir(parents=True)
        edge_exe.write_bytes(b"mz")
        exe2, name2 = find_native_browser_executable()
        assert name2 == "msedge" and exe2 == edge_exe.resolve()


def test_find_native_browser_missing_raises(tmp_path: Path) -> None:
    with patch.dict(os.environ, {"ProgramFiles(x86)": str(tmp_path), "ProgramFiles": str(tmp_path), "LocalAppData": str(tmp_path)}, clear=False), \
         patch("corpus_factory.adapters.youtube.browser_auth._query_windows_app_path", return_value=None), \
         patch("corpus_factory.adapters.youtube.browser_auth.shutil.which", return_value=None):
        with pytest.raises(FileNotFoundError):
            find_native_browser_executable()


def test_safe_youtube_open_url() -> None:
    assert is_safe_youtube_open_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert is_safe_youtube_open_url("https://youtu.be/dQw4w9WgXcQ") == "https://youtu.be/dQw4w9WgXcQ"
    assert is_safe_youtube_open_url("http://www.youtube.com/watch?v=dQw4w9WgXcQ") == "https://www.youtube.com"
    assert is_safe_youtube_open_url("https://evil.example/watch?v=1") == "https://www.youtube.com"
    assert is_safe_youtube_open_url("https://www.youtube.com/\r\nfoo") == "https://www.youtube.com"


def test_cdp_client_extended_frames_fragments_ping_and_proxy_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    # Poison proxy env vars to prove loopback bypass works unconditionally.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")

    # >65535 bytes payload triggers 127 (64-bit) frame length and multi-fragment reassembly.
    big_val = "A" * 70000
    cookies = [
        {"domain": ".youtube.com", "name": "SAPISID", "value": big_val, "path": "/", "secure": True, "httpOnly": True, "session": False, "expires": 2147483647},
        {"domain": ".google.com", "name": "SID", "value": "B" * 300, "path": "/", "secure": True, "httpOnly": False, "session": True, "expires": -1},
    ]
    srv = _FakeCdpServer(cookies, fragment_size=16384, send_ping_first=True, coalesce_first_frame=True)
    srv.start()
    try:
        ws_url = fetch_debugger_ws_url(srv.port, timeout=3.0)
        client = _LoopbackCdpClient(ws_url, expected_port=srv.port, timeout=3.0)
        try:
            resp = client.send_command(1, "Storage.getCookies")
            assert len(resp["result"]["cookies"][0]["value"]) == 70000
            client.send_command(2, "Browser.close")
        finally:
            client.close()
        assert srv.browser_closed is True
        assert "Runtime.enable" not in srv.received_methods
        assert "Page.enable" not in srv.received_methods
    finally:
        srv.stop()


def test_cdp_rejects_non_loopback_or_cross_port_ws_url() -> None:
    srv = _FakeCdpServer([], ws_url_override="ws://evil.example:9222/devtools/browser/1")
    srv.start()
    try:
        with pytest.raises(ConnectionError):
            fetch_debugger_ws_url(srv.port, timeout=0.8)
    finally:
        srv.stop()

    with pytest.raises(ValueError):
        _LoopbackCdpClient("ws://127.0.0.1:9999/devtools/browser/1", expected_port=9222)


def test_netscape_cookies_serialization_and_loaders(tmp_path: Path) -> None:
    raw = [
        # Valid persistent HttpOnly subdomain cookie
        {"domain": ".youtube.com", "name": "__Secure-3PSID", "value": "tok\r\n\t1", "path": "/", "secure": True, "httpOnly": True, "session": False, "expires": 2147483647},
        # Host-only session cookie -> FALSE include_subdomains & empty expires
        {"domain": "www.youtube.com", "name": "SAPISID", "value": "tok2", "path": "watch", "secure": False, "httpOnly": False, "session": True, "expires": -1},
        # Expired cookie -> dropped
        {"domain": ".youtube.com", "name": "OLD", "value": "expired", "path": "/", "secure": True, "httpOnly": False, "session": False, "expires": 1000},
        # Unrelated domain -> filtered out
        {"domain": ".example.com", "name": "OTHER", "value": "x", "path": "/", "secure": False, "httpOnly": False, "session": False, "expires": 2147483647},
    ]
    filtered, has_login = filter_youtube_cookies(raw, now_ts=1700000000)
    assert has_login is True
    assert len(filtered) == 2

    text, count = cdp_cookies_to_netscape(filtered, now_ts=1700000000)
    assert count == 2
    lines = [ln for ln in text.splitlines() if ln and not ln.startswith("# ") and ln != "# Netscape HTTP Cookie File"]
    assert lines[0].startswith("#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t2147483647\t__Secure-3PSID\ttok1")
    assert lines[1].startswith("www.youtube.com\tFALSE\t/watch\tFALSE\t\tSAPISID\ttok2")

    verified_n = verify_netscape_cookies_file(text, tmp_path)
    assert verified_n == 2

    ck = tmp_path / "verify.txt"
    ck.write_text(text, encoding="utf-8")
    mj = MozillaCookieJar(str(ck))
    mj.load(ignore_discard=True, ignore_expires=False)
    yj = YoutubeDLCookieJar(str(ck))
    yj.load()
    assert len(mj) == 2 and len(yj) == 2


def test_browser_auth_manager_lifecycle_and_error_guards(tmp_path: Path) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    paths.ensure_dirs()
    store = YouTubeAuthStateStore(paths)
    fake_exe = tmp_path / "msedge.exe"
    fake_exe.write_bytes(b"mz")

    # 1. Guest cookies (not logged in) -> NOT_LOGGED_IN and keeps browser OPEN
    guest_cookies = [
        {"domain": ".youtube.com", "name": "VISITOR_INFO1_LIVE", "value": "guest_only", "path": "/", "secure": True, "httpOnly": True, "session": False, "expires": 2147483647}
    ]
    srv = _FakeCdpServer(guest_cookies)
    srv.start()
    proc_holder: list[_FakeProc] = []
    launched_args: list[list[str]] = []

    def _fake_popen(args: list[str], **_kw: Any) -> _FakeProc:
        launched_args.append(args)
        p = _FakeProc()
        proc_holder.append(p)
        return p

    def _cdp_factory(_port: int) -> _LoopbackCdpClient:
        ws = fetch_debugger_ws_url(srv.port, timeout=2.0)
        return _LoopbackCdpClient(ws, expected_port=srv.port, timeout=2.0)

    try:
        mgr = YouTubeBrowserAuthManager(
            profile_dir=paths.youtube_browser_profile_dir,
            user_data_dir=paths.user_data_dir,
            auth_store=store,
            proxy_getter=lambda: "http://127.0.0.1:7897",
            tmp_dir=paths.tmp_dir,
            browser_finder=lambda: (fake_exe, "msedge"),
            popen_factory=_fake_popen,
            cdp_client_factory=_cdp_factory,
        )
        opened = mgr.open(target_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        assert opened["ok"] is True and opened["browser_open"] is True and opened["proxy_applied"] is True
        assert "port" not in opened and "webSocketDebuggerUrl" not in json.dumps(opened)
        # Verify proxy + bypass flags and zero automation flag
        cmd0 = launched_args[0]
        assert "--proxy-server=http://127.0.0.1:7897" in cmd0
        assert "--proxy-bypass-list=<-loopback>" in cmd0
        assert "--enable-automation" not in cmd0

        # Duplicate open reuses existing window
        opened2 = mgr.open()
        assert opened2["already_open"] is True and len(launched_args) == 1

        # Not logged in -> MUST NOT close browser
        sync_guest_blocked = mgr.sync(allow_guest_pass=False)
        assert sync_guest_blocked["ok"] is False and sync_guest_blocked["code"] == "NOT_LOGGED_IN"
        assert sync_guest_blocked["browser_open"] is True
        assert srv.browser_closed is False and proc_holder[0].poll() is None

        # Logged in sync -> atomic save, valid health, Browser.close
        srv.cookies.append(
            {"domain": ".youtube.com", "name": "SAPISID", "value": "auth_secret_123", "path": "/", "secure": True, "httpOnly": False, "session": False, "expires": 2147483647}
        )
        # Simulate browser exiting right after receiving Browser.close
        orig_send = _LoopbackCdpClient.send_command

        def _send_and_exit(self: _LoopbackCdpClient, req_id: int, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            r = orig_send(self, req_id, method, params)
            if method == "Browser.close":
                proc_holder[0].mark_exited()
            return r

        with patch.object(_LoopbackCdpClient, "send_command", _send_and_exit):
            synced = mgr.sync(allow_guest_pass=False)
        assert synced["ok"] is True and synced["browser_open"] is False and synced["logged_in"] is True
        assert srv.browser_closed is True
        assert "auth_secret_123" not in json.dumps(synced)
        snap = store.snapshot()
        assert snap["cookie_health"] == "valid" and snap["platform_verification_state"] == "clear"
        assert "Runtime.enable" not in srv.received_methods
        assert "Page.enable" not in srv.received_methods

        # Early manual close before sync -> BROWSER_CLOSED_BEFORE_SYNC
        p2 = mgr.open()
        assert p2["browser_open"] is True
        proc_holder[1].mark_exited()
        early = mgr.sync()
        assert early["ok"] is False and early["status_code"] == 409 and early["code"] == "BROWSER_CLOSED_BEFORE_SYNC"

        # close(wipe_profile=True) removes isolated browser profile cleanly
        mgr.open()
        assert paths.youtube_browser_profile_dir.is_dir()
        closed = mgr.close(wait_timeout=0.5, wipe_profile=True)
        assert closed["ok"] is True and closed["profile_wiped"] is True
        assert not paths.youtube_browser_profile_dir.exists()
    finally:
        srv.stop()


def test_browser_sync_allow_guest_pass_and_api_delete_integration(tmp_path: Path) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    app = create_app(runtime_paths=paths)
    srv = _FakeCdpServer(
        [{"domain": ".youtube.com", "name": "PREF", "value": "guest_pref_val", "path": "/", "secure": True, "httpOnly": False, "session": False, "expires": 2147483647}]
    )
    srv.start()
    fake_exe = tmp_path / "msedge.exe"
    fake_exe.write_bytes(b"mz")
    proc_holder: list[_FakeProc] = []

    def _fake_popen(_args: list[str], **_kw: Any) -> _FakeProc:
        p = _FakeProc()
        proc_holder.append(p)
        return p

    def _cdp_factory(_port: int) -> _LoopbackCdpClient:
        ws = fetch_debugger_ws_url(srv.port, timeout=2.0)
        return _LoopbackCdpClient(ws, expected_port=srv.port, timeout=2.0)

    app.state.youtube_browser_auth._browser_finder = lambda: (fake_exe, "msedge")
    app.state.youtube_browser_auth._popen_factory = _fake_popen
    app.state.youtube_browser_auth._cdp_client_factory = _cdp_factory

    try:
        client = TestClient(app, base_url="http://127.0.0.1:18765")
        hdr = {"Origin": "http://127.0.0.1:18765"}
        r_open = client.post("/api/youtube/browser/open", headers=hdr, json={})
        assert r_open.status_code == 200 and r_open.json()["browser_open"] is True
        assert "webSocketDebuggerUrl" not in r_open.text

        r_guest = client.post("/api/youtube/browser/sync", headers=hdr, json={"allow_guest_pass": True})
        assert r_guest.status_code == 200 and r_guest.json()["guest_pass"] is True
        assert r_guest.json()["cookie_health"] == "valid"

        # Re-open then delete cookies with wipe_profile=true -> closes browser & deletes file
        client.post("/api/youtube/browser/open", headers=hdr, json={})
        r_del = client.delete("/api/auth/youtube/cookies?wipe_profile=true", headers=hdr)
        assert r_del.status_code == 200 and r_del.json()["has_cookies"] is False
        assert r_del.json()["browser_open"] is False
        assert not paths.youtube_cookies_path.exists()
    finally:
        srv.stop()


def test_secret_scrubber_masks_cdp_urls_ports_and_youtube_cookies() -> None:
    sample = (
        'webSocketDebuggerUrl="ws://127.0.0.1:9222/devtools/browser/abc-123" '
        "msedge.exe --remote-debugging-port=9222 "
        "SAPISID=my_sapisid_secret __Secure-3PSID=my_3psid_secret LOGIN_INFO=my_login_info"
    )
    scrubbed = scrub_sensitive_text(sample)
    assert "9222" not in scrubbed
    assert "abc-123" not in scrubbed
    assert "my_sapisid_secret" not in scrubbed
    assert "my_3psid_secret" not in scrubbed
    assert "my_login_info" not in scrubbed


def test_url_decoding_and_target_kind_mismatch_contract(tmp_path: Path) -> None:
    encoded_channel = "https://www.youtube.com/@%E4%BA%9A%E9%87%8CYaRi"
    parsed_yt = parse_youtube_target(encoded_channel)
    assert parsed_yt.target_kind == "creator"
    assert parsed_yt.item_id == "@亚里YaRi"
    assert parsed_yt.canonical_url == "https://www.youtube.com/@亚里YaRi/videos"

    # Traversal attempt via percent-encoding must fail loudly
    with pytest.raises(ValueError):
        parse_youtube_target("https://www.youtube.com/@foo%2F..%2Fbar")

    # Douyin safe unquote
    dy_targets = parse_douyin_targets("https://www.douyin.com/user/MS4wLjABAAAA%E6%B5%8B%E8%AF%95")
    assert dy_targets[0].target_kind == "creator" and "测试" in dy_targets[0].canonical_url

    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    app = create_app(runtime_paths=paths)
    client = TestClient(app, base_url="http://127.0.0.1:18765")
    hdr = {"Origin": "http://127.0.0.1:18765"}

    # Single endpoint given creator URL -> TARGET_KIND_MISMATCH + zero running progress
    r1 = client.post("/api/singles/capture", headers=hdr, json={"url": encoded_channel, "domain": "tutorial_skills"})
    assert r1.status_code == 400
    j1 = r1.json()
    assert j1["code"] == "TARGET_KIND_MISMATCH"
    assert j1["detected_platform"] == "youtube"
    assert j1["detected_target_kind"] == "creator"
    assert j1["suggested_mode"] == "creator"
    assert j1["normalized_url"] == "https://www.youtube.com/@亚里YaRi/videos"
    assert app.state.task_state.to_dict()["status"] == "idle"

    # Creator batch endpoint (/api/jobs/capture) given single video -> TARGET_KIND_MISMATCH
    single_yt = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    r2 = client.post("/api/jobs/capture", headers=hdr, json={"job_kind": "creator_harvest", "target_url": single_yt, "domain": "tutorial_skills"})
    assert r2.status_code == 400
    j2 = r2.json()
    assert j2["code"] == "TARGET_KIND_MISMATCH"
    assert j2["detected_platform"] == "youtube"
    assert j2["detected_target_kind"] == "single"
    assert j2["suggested_mode"] == "single"

    # Creator harvest endpoint given single Douyin video -> TARGET_KIND_MISMATCH
    dy_single = "https://www.douyin.com/video/7488888888888888888"
    r3 = client.post("/api/creators/harvest", headers=hdr, json={"url": dy_single, "domain": "tutorial_skills"})
    assert r3.status_code == 400 and r3.json()["code"] == "TARGET_KIND_MISMATCH" and r3.json()["suggested_mode"] == "single"

    # Single endpoint given Douyin user URL -> TARGET_KIND_MISMATCH
    r4 = client.post("/api/singles/capture", headers=hdr, json={"url": "https://www.douyin.com/user/MS4wLjABAAAA123", "domain": "tutorial_skills"})
    assert r4.status_code == 400 and r4.json()["code"] == "TARGET_KIND_MISMATCH" and r4.json()["suggested_mode"] == "creator"

    # Submitting encoded Chinese channel to /api/jobs/capture creates readable CJK creator_slug (no %E4 garbage)
    with patch.object(app.state.job_engine, "submit_job", return_value=None):
        r5 = client.post(
            "/api/jobs/capture",
            headers=hdr,
            json={"job_kind": "creator_harvest", "target_url": encoded_channel, "domain": "tutorial_skills"},
        )
    assert r5.status_code == 202
    slug5 = r5.json()["job"]["creator_slug"]
    assert "亚里YaRi" in slug5 and "%E4" not in slug5.upper()


def test_r1_p1_01_close_failure_retains_proc_ref_until_success(tmp_path: Path) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    paths.ensure_dirs()
    store = YouTubeAuthStateStore(paths)
    fake_exe = tmp_path / "msedge.exe"
    fake_exe.write_bytes(b"mz")
    proc = _FakeProc(pid=888881)

    mgr = YouTubeBrowserAuthManager(
        profile_dir=paths.youtube_browser_profile_dir,
        user_data_dir=paths.user_data_dir,
        auth_store=store,
        proxy_getter=lambda: "",
        tmp_dir=paths.tmp_dir,
        browser_finder=lambda: (fake_exe, "msedge"),
        popen_factory=lambda *_a, **_kw: proc,
        cdp_client_factory=lambda _p: None,
    )
    mgr.open()

    attempts = {"n": 0}

    def _flaky_close(_proc: Any, _port: int, *, wait_timeout: float = 3.0) -> bool:
        attempts["n"] += 1
        if attempts["n"] < 3:
            return False
        proc.mark_exited()
        return True

    with patch.object(mgr, "_close_managed_proc", side_effect=_flaky_close):
        r1 = mgr.close(wait_timeout=0.2)
        assert r1["ok"] is False and r1["stopped"] is False and r1["browser_open"] is True
        assert mgr.status()["browser_open"] is True

        r2 = mgr.close(wait_timeout=0.2)
        assert r2["ok"] is False and r2["stopped"] is False and r2["browser_open"] is True
        assert mgr.status()["browser_open"] is True

        r3 = mgr.close(wait_timeout=0.2)
        assert r3["ok"] is True and r3["stopped"] is True and r3["browser_open"] is False
        assert mgr.status()["browser_open"] is False
    assert attempts["n"] == 3


def test_r1_p1_03_profile_wipe_failure_reports_409_and_un_synced_profile_clearable(tmp_path: Path) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    app = create_app(runtime_paths=paths)
    client = TestClient(app, base_url="http://127.0.0.1:18765")
    hdr = {"Origin": "http://127.0.0.1:18765"}

    prof = paths.youtube_browser_profile_dir
    prof.mkdir(parents=True, exist_ok=True)
    (prof / "Preferences").write_text("{}", encoding="utf-8")

    # Even without cookies.txt, existing browser profile MUST enable clearing.
    st = client.get("/api/auth/youtube/status").json()
    assert st["has_cookies"] is False
    assert st["has_browser_profile"] is True
    assert st["can_clear_auth"] is True

    # Simulate persistent PermissionError during rmtree -> HTTP 409 PROFILE_WIPE_FAILED (no fake ok=True).
    with patch("corpus_factory.adapters.youtube.browser_auth.shutil.rmtree", side_effect=PermissionError("locked")), \
         patch("corpus_factory.adapters.youtube.browser_auth.time.sleep", return_value=None):
        r_del = client.delete("/api/auth/youtube/cookies?wipe_profile=true", headers=hdr)
    assert r_del.status_code == 409
    j_del = r_del.json()
    assert j_del["ok"] is False and j_del["code"] == "PROFILE_WIPE_FAILED" and j_del["profile_wiped"] is False


def test_r1_p2_01_02_url_decoding_and_idempotent_canonical_encoding() -> None:
    # Encoded /shorts/ segment must parse as single video
    p_shorts = parse_youtube_target("https://www.youtube.com/%73horts/abcdefghijk")
    assert p_shorts.target_kind == "single" and p_shorts.item_id == "abcdefghijk"

    # Non-11-char v=1 must NOT be misclassified as single video
    p_chan = parse_youtube_target("https://www.youtube.com/@abc?v=1")
    assert p_chan.target_kind == "creator" and p_chan.item_id == "@abc"

    # Encoded # (%23) must stay encoded in canonical_url so it never becomes a URL fragment
    p_hash = parse_youtube_target("https://www.youtube.com/@abc%23news")
    assert p_hash.target_kind == "creator" and p_hash.item_id == "@abc#news"
    assert "%23" in p_hash.canonical_url and "#news" not in p_hash.canonical_url
    reparsed = parse_youtube_target(p_hash.canonical_url)
    assert reparsed.target_kind == p_hash.target_kind and reparsed.item_id == p_hash.item_id

    # Chinese handle keeps readable Unicode and round-trips cleanly
    p_cjk = parse_youtube_target("https://www.youtube.com/@%E4%BA%9A%E9%87%8CYaRi")
    assert p_cjk.item_id == "@亚里YaRi"
    assert parse_youtube_target(p_cjk.canonical_url).item_id == "@亚里YaRi"


def test_r1_p2_03_strict_enums_playlist_and_invalid_url_idle(tmp_path: Path) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    app = create_app(runtime_paths=paths)
    client = TestClient(app, base_url="http://127.0.0.1:18765")
    hdr = {"Origin": "http://127.0.0.1:18765"}

    # Unknown target_kind / job_kind must return 400 INVALID_CAPTURE
    r_bad_tk = client.post(
        "/api/jobs/capture",
        headers=hdr,
        json={"target_url": "https://www.youtube.com/@demo", "target_kind": "bogus_kind", "domain": "tutorial_skills"},
    )
    assert r_bad_tk.status_code == 400 and r_bad_tk.json()["code"] == "INVALID_CAPTURE"

    r_bad_jk = client.post(
        "/api/jobs/capture",
        headers=hdr,
        json={"target_url": "https://www.youtube.com/@demo", "job_kind": "bogus_job", "domain": "tutorial_skills"},
    )
    assert r_bad_jk.status_code == 400 and r_bad_jk.json()["code"] == "INVALID_CAPTURE"

    # Playlist mismatch preserves raw_target_kind='playlist'
    pl_url = "https://www.youtube.com/playlist?list=PL123456"
    r_pl = client.post("/api/singles/capture", headers=hdr, json={"url": pl_url, "domain": "tutorial_skills"})
    assert r_pl.status_code == 400
    assert r_pl.json()["code"] == "TARGET_KIND_MISMATCH"
    assert r_pl.json()["raw_target_kind"] == "playlist"

    # Exact target_kind mismatch inside creator mode (creator vs playlist) stays 400 INVALID_CAPTURE
    r_exact = client.post(
        "/api/jobs/capture",
        headers=hdr,
        json={"target_url": pl_url, "target_kind": "creator", "domain": "tutorial_skills"},
    )
    assert r_exact.status_code == 400 and r_exact.json()["code"] == "INVALID_CAPTURE"

    # Invalid URL on legacy sync routes must fail before begin_task() leaving status='idle'
    r_inv1 = client.post("/api/singles/capture", headers=hdr, json={"url": "https://invalid.example/x", "domain": "tutorial_skills"})
    assert r_inv1.status_code == 400 and app.state.task_state.to_dict()["status"] == "idle"
    r_inv2 = client.post("/api/creators/harvest", headers=hdr, json={"url": "https://invalid.example/x", "domain": "tutorial_skills"})
    assert r_inv2.status_code == 400 and app.state.task_state.to_dict()["status"] == "idle"


def test_r1_p2_05_readonly_connection_enforces_query_only(tmp_path: Path) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    app = create_app(runtime_paths=paths)
    with app.state.db.readonly_connection(timeout_sec=1.0) as con:
        assert con.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(Exception):
            con.execute("DELETE FROM capture_jobs")


def test_r1_p2_06_atomic_write_cleanup_and_cas_rollback(tmp_path: Path) -> None:
    from corpus_factory.engine.error_classifier import _atomic_write

    target = tmp_path / "cookies.txt"
    with patch("corpus_factory.engine.error_classifier.os.replace", side_effect=OSError("disk locked")):
        with pytest.raises(OSError):
            _atomic_write(target, b"hello")
    # Zero leftover .tmp files
    assert list(tmp_path.glob("*.tmp")) == []

    paths = build_runtime_paths(user_data_dir=tmp_path / "ud_cas")
    paths.ensure_dirs()
    store = YouTubeAuthStateStore(paths)
    # No previous cookies -> _cas returning False must remove newly written cookies_path and raise
    with patch.object(store, "_cas", return_value=False):
        with pytest.raises(RuntimeError):
            store.save_verified_cookies("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tV1\n")
    assert not paths.youtube_cookies_path.exists()

    # With previous cookies -> _cas raising OSError must restore original bytes
    orig = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tOLD\n"
    store.upload(orig)
    with patch.object(store, "_cas", side_effect=OSError("state write fail")):
        with pytest.raises(OSError):
            store.save_verified_cookies(b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tNEW\n")
    assert paths.youtube_cookies_path.read_bytes() == orig


def test_r2_p1_02_concurrent_sync_and_delete_never_rewrites(tmp_path: Path) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    app = create_app(runtime_paths=paths)
    srv = _FakeCdpServer(
        [{"domain": ".youtube.com", "name": "SAPISID", "value": "race_tok", "path": "/", "secure": True, "httpOnly": False, "session": False, "expires": 2147483647}]
    )
    srv.start()
    fake_exe = tmp_path / "msedge.exe"
    fake_exe.write_bytes(b"mz")
    proc_holder: list[_FakeProc] = []
    entered_cdp = threading.Event()
    release_cdp = threading.Event()

    def _fake_popen(_args: list[str], **_kw: Any) -> _FakeProc:
        p = _FakeProc()
        proc_holder.append(p)
        return p

    def _cdp_factory(_port: int) -> Any:
        ws = fetch_debugger_ws_url(srv.port, timeout=2.0)
        cli = _LoopbackCdpClient(ws, expected_port=srv.port, timeout=2.0)
        orig_send = cli.send_command

        def _delayed_send(req_id: int, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            if method == "Storage.getCookies":
                entered_cdp.set()
                release_cdp.wait(timeout=3.0)
            res = orig_send(req_id, method, params)
            if method == "Browser.close" and proc_holder:
                proc_holder[0].mark_exited()
            return res

        cli.send_command = _delayed_send  # type: ignore[method-assign]
        return cli

    app.state.youtube_browser_auth._browser_finder = lambda: (fake_exe, "msedge")
    app.state.youtube_browser_auth._popen_factory = _fake_popen
    app.state.youtube_browser_auth._cdp_client_factory = _cdp_factory
    client = TestClient(app, base_url="http://127.0.0.1:18765")
    hdr = {"Origin": "http://127.0.0.1:18765"}

    try:
        assert client.post("/api/youtube/browser/open", headers=hdr, json={}).status_code == 200
        sync_holder: list[dict[str, Any]] = []

        def _run_sync() -> None:
            sync_holder.append(app.state.youtube_browser_auth.sync(allow_guest_pass=False))

        th = threading.Thread(target=_run_sync)
        th.start()
        assert entered_cdp.wait(timeout=2.0)

        # Concurrently delete auth while sync is in flight
        r_del = client.delete("/api/auth/youtube/cookies?wipe_profile=true", headers=hdr)
        assert r_del.status_code == 200 and r_del.json()["cookies_deleted"] is True

        release_cdp.set()
        th.join(timeout=3.0)
        assert len(sync_holder) == 1
        assert sync_holder[0]["ok"] is False and sync_holder[0]["code"] == "SESSION_INVALIDATED"
        assert not paths.youtube_cookies_path.exists()
    finally:
        release_cdp.set()
        srv.stop()


def test_r2_p2_01_wipe_profile_handles_enotempty_oserror(tmp_path: Path) -> None:
    import errno as _errno

    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    app = create_app(runtime_paths=paths)
    client = TestClient(app, base_url="http://127.0.0.1:18765")
    hdr = {"Origin": "http://127.0.0.1:18765"}

    prof = paths.youtube_browser_profile_dir
    prof.mkdir(parents=True, exist_ok=True)
    (prof / "lockfile").write_text("x", encoding="utf-8")

    with patch("corpus_factory.adapters.youtube.browser_auth.shutil.rmtree", side_effect=OSError(_errno.ENOTEMPTY, "dir not empty")), \
         patch("corpus_factory.adapters.youtube.browser_auth.time.sleep", return_value=None):
        r_del = client.delete("/api/auth/youtube/cookies?wipe_profile=true", headers=hdr)
    assert r_del.status_code == 409
    assert r_del.json()["code"] == "PROFILE_WIPE_FAILED" and r_del.json()["profile_wiped"] is False


def test_r2_p2_02_save_verified_cookies_strict_backup_digest_and_rollback_errors(tmp_path: Path) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud_rb")
    paths.ensure_dirs()
    store = YouTubeAuthStateStore(paths)
    orig = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tOLD2\n"
    store.upload(orig)

    # 1. Backup read failure aborts BEFORE overwriting cookies_path
    with patch.object(Path, "read_bytes", side_effect=OSError("cannot read backup")):
        with pytest.raises(OSError):
            store.save_verified_cookies(b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tNEW2\n")
    assert paths.youtube_cookies_path.read_bytes() == orig

    # 2. _digest() failure after write rolls back to original bytes
    with patch.object(store, "_digest", side_effect=OSError("digest fail")):
        with pytest.raises(OSError):
            store.save_verified_cookies(b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tNEW3\n")
    assert paths.youtube_cookies_path.read_bytes() == orig

    # 3. Rollback failure itself raises RuntimeError (never swallowed)
    calls = {"w": 0}
    from corpus_factory.engine import error_classifier as _ec

    real_aw = _ec._atomic_write

    def _aw_fail_second(p: Path, d: bytes) -> None:
        calls["w"] += 1
        if calls["w"] == 2:
            raise OSError("rollback disk full")
        real_aw(p, d)

    with patch("corpus_factory.engine.error_classifier._atomic_write", side_effect=_aw_fail_second), \
         patch.object(store, "_cas", return_value=False):
        with pytest.raises(RuntimeError, match="回滚失败"):
            store.save_verified_cookies(b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tNEW4\n")


def test_r2_p2_03_resume_expected_status_guard(tmp_path: Path) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud_res")
    app = create_app(runtime_paths=paths)
    client = TestClient(app, base_url="http://127.0.0.1:18765")
    hdr = {"Origin": "http://127.0.0.1:18765"}

    eng = app.state.job_engine
    j = eng.create_job(
        job_id="job_r2_guard",
        job_kind="creator_harvest",
        target_kind="creator",
        platform="youtube",
        domain="coding_ai",
        target_url="https://www.youtube.com/@guard/videos",
        creator_slug="guard",
        items=[],
    )
    with app.state.db.transaction() as con:
        app.state.db.update_job_in_tx(con, j["job_id"], j["execution_gen"], status="paused_user")

    # Conditional auto-resume expecting paused_auth MUST fail with 409 JOB_STATE_CONFLICT
    r_conflict = client.post(
        f"/api/jobs/{j['job_id']}/resume",
        headers=hdr,
        json={"expected_status": "paused_auth", "expected_execution_gen": j["execution_gen"]},
    )
    assert r_conflict.status_code == 409 and r_conflict.json()["code"] == "JOB_STATE_CONFLICT"

    # Unconditional manual resume still succeeds
    with patch.object(eng, "submit_job", return_value=None):
        r_manual = client.post(f"/api/jobs/{j['job_id']}/resume", headers=hdr)
    assert r_manual.status_code == 202


def test_r2_p2_04_async_routes_reject_invalid_or_conflicting_job_kind(tmp_path: Path) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud_kind")
    app = create_app(runtime_paths=paths)
    client = TestClient(app, base_url="http://127.0.0.1:18765")
    hdr = {"Origin": "http://127.0.0.1:18765"}

    r1 = client.post(
        "/api/singles/capture?async_mode=true",
        headers=hdr,
        json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "domain": "tutorial_skills", "job_kind": "bogus_kind"},
    )
    assert r1.status_code == 400 and r1.json()["code"] == "INVALID_CAPTURE"

    r2 = client.post(
        "/api/singles/capture?async_mode=true",
        headers=hdr,
        json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "domain": "tutorial_skills", "job_kind": "creator_harvest"},
    )
    assert r2.status_code == 400 and r2.json()["code"] == "INVALID_CAPTURE"

    r3 = client.post(
        "/api/creators/harvest?async_mode=true",
        headers=hdr,
        json={"url": "https://www.youtube.com/@demo", "domain": "tutorial_skills", "job_kind": "single_capture"},
    )
    assert r3.status_code == 400 and r3.json()["code"] == "INVALID_CAPTURE"


def test_r2_p3_01_all_browser_auth_error_codes_translated_in_en() -> None:
    i18n_js = Path(__file__).resolve().parents[1] / "app" / "static" / "i18n.js"
    text = i18n_js.read_text(encoding="utf-8")
    for code in (
        "BROWSER_CLOSED_BEFORE_SYNC",
        "BROWSER_CLOSE_FAILED",
        "PROFILE_WIPE_FAILED",
        "NOT_LOGGED_IN",
        "NO_YOUTUBE_COOKIES",
        "CDP_SYNC_FAILED",
        "SESSION_INVALIDATED",
    ):
        assert f"{code}:" in text, f"Missing EN error translation for {code} in i18n.js"


def test_r3_p2_01_wipe_profile_fnf_child_keeps_retrying_and_returns_409(tmp_path: Path) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud_fnf")
    profile_dir = paths.youtube_browser_profile_dir
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "lock").write_text("x", encoding="utf-8")

    app = create_app(runtime_paths=paths)
    client = TestClient(app, base_url="http://127.0.0.1:18765")
    hdr = {"Origin": "http://127.0.0.1:18765"}

    calls = 0

    def fake_rmtree(path: Path | str) -> None:
        nonlocal calls
        calls += 1
        raise FileNotFoundError("child vanished")

    with (
        patch("corpus_factory.adapters.youtube.browser_auth.shutil.rmtree", side_effect=fake_rmtree),
        patch("corpus_factory.adapters.youtube.browser_auth.time.sleep", return_value=None),
    ):
        r = client.delete("/api/auth/youtube/cookies?wipe_profile=true", headers=hdr)

    assert r.status_code == 409
    body = r.json()
    assert body["code"] == "PROFILE_WIPE_FAILED"
    assert body["profile_wiped"] is False
    assert calls == 15
    assert profile_dir.exists()
