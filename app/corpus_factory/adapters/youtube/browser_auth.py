"""Zero-dependency native isolated browser login manager for YouTube (stdlib CDP over loopback)."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.cookiejar import MozillaCookieJar
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse
from urllib.request import ProxyHandler, build_opener
from uuid import uuid4

from corpus_factory.engine.error_classifier import YouTubeAuthStateStore
from corpus_factory.proc_guard import _kill_process_tree
from corpus_factory.security import assert_no_reparse_point

_WS_MAGIC_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_WS_FRAME_BYTES = 16 * 1024 * 1024
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")

YOUTUBE_COOKIE_DOMAINS: tuple[str, ...] = (
    "youtube.com",
    "google.com",
    "googlevideo.com",
    "ytimg.com",
)
YOUTUBE_LOGIN_COOKIE_DOMAINS: tuple[str, ...] = ("youtube.com", "google.com")
YOUTUBE_LOGIN_COOKIE_NAMES: frozenset[str] = frozenset(
    {
        "SAPISID",
        "__Secure-3PAPISID",
        "__Secure-1PAPISID",
        "SID",
        "__Secure-1PSID",
        "__Secure-3PSID",
        "LOGIN_INFO",
    }
)
YOUTUBE_REQUIRED_COOKIE_DOMAINS: tuple[str, ...] = ("youtube.com",)
_MAX_IMPORT_COOKIES_BYTES = 2 * 1024 * 1024


class CookiesImportValidationError(ValueError):
    """Structured Fail-Loud validation error for manual cookies.txt imports."""

    def __init__(self, error_code: str, message_zh: str, message_en: str) -> None:
        super().__init__(message_zh)
        self.error_code = str(error_code)
        self.message_zh = str(message_zh)
        self.message_en = str(message_en)

    @property
    def code(self) -> str:
        return self.error_code

    def to_payload(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error_code": self.error_code,
            "code": self.error_code,
            "error": self.message_zh,
            "error_en": self.message_en,
        }


def validate_youtube_cookies_bytes(
    raw_bytes: bytes,
    *,
    require_youtube_domain: bool = True,
    require_login_session: bool = True,
    now_ts: float | None = None,
) -> tuple[str, int]:
    """Validate Netscape cookies.txt bytes with staged diagnostics and zero secret leakage."""
    if not raw_bytes:
        raise CookiesImportValidationError(
            "COOKIES_EMPTY_FILE",
            "导入的 cookies.txt 文件为空，请重新从日常浏览器导出后再试。",
            "The selected cookies.txt file is empty. Please export it again from your browser.",
        )
    if len(raw_bytes) > _MAX_IMPORT_COOKIES_BYTES:
        raise CookiesImportValidationError(
            "COOKIES_TOO_LARGE",
            "cookies.txt 文件过大（上限 2MB）。",
            "cookies.txt exceeds the 2 MB size limit.",
        )
    if b"\x00" in raw_bytes:
        raise CookiesImportValidationError(
            "COOKIES_INVALID_NETSCAPE",
            "不是有效的 Netscape cookies.txt 文件（检测到二进制内容），请直接通过浏览器插件导出，切勿手工新建文本或复制粘贴内容。",
            "Not a valid Netscape cookies.txt file (binary data detected). Please export directly using the browser extension.",
        )
    try:
        text = raw_bytes.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError:
        raise CookiesImportValidationError(
            "COOKIES_INVALID_NETSCAPE",
            "不是有效的 Netscape cookies.txt 文件（编码须为 UTF-8 / ASCII 纯文本），请直接通过浏览器插件导出。",
            "Not a valid Netscape cookies.txt file (UTF-8 / ASCII plain text required). Please export directly using the browser extension.",
        ) from None

    if not text.strip():
        raise CookiesImportValidationError(
            "COOKIES_EMPTY_FILE",
            "导入的 cookies.txt 文件为空，请重新从日常浏览器导出后再试。",
            "The selected cookies.txt file is empty. Please export it again from your browser.",
        )

    for line in text.splitlines():
        st = line.strip()
        if not st:
            continue
        if st[0] in "{[":
            raise CookiesImportValidationError(
                "COOKIES_JSON_FORMAT",
                "检测到 JSON 格式文件（在插件中误选了 JSON 导出）。请在 Get cookies.txt LOCALLY 导出菜单中保持默认的 Netscape 格式，点击 Export 重新导出后再导入。",
                "JSON format detected. In 'Get cookies.txt LOCALLY', keep the default Netscape format and click Export before importing again.",
            )
        break

    valid_lines = 0
    kept_lines: list[str] = ["# Netscape HTTP Cookie File"]
    for idx, line in enumerate(text.splitlines(), start=1):
        if line.startswith("#HttpOnly_"):
            check = line[len("#HttpOnly_"):]
        elif line.startswith("#") or not line.strip():
            continue
        else:
            check = line
        parts = check.split("\t")
        if len(parts) != 7:
            raise CookiesImportValidationError(
                "COOKIES_INVALID_NETSCAPE",
                f"不是有效的 Netscape cookies.txt 文件（第 {idx} 行不是标准的 7 列制表符格式），请直接通过浏览器插件导出，切勿手工新建文本或复制粘贴内容。",
                f"Not a valid Netscape cookies.txt file (line {idx} is not 7 tab-separated columns). Export directly using the browser extension instead of pasting manually.",
            )
        dom, inc_sub, path_val, secure_val, expires_at, name_val, _val = parts
        if not dom.strip() or not name_val.strip():
            raise CookiesImportValidationError(
                "COOKIES_INVALID_NETSCAPE",
                f"不是有效的 Netscape cookies.txt 文件（第 {idx} 行缺少域名或 Cookie 名称），请重新通过插件导出。",
                f"Not a valid Netscape cookies.txt file (line {idx} is missing domain or cookie name). Export again using the browser extension.",
            )
        if name_val != name_val.strip() or dom != dom.strip():
            raise CookiesImportValidationError(
                "COOKIES_INVALID_NETSCAPE",
                f"不是有效的 Netscape cookies.txt 文件（第 {idx} 行域名或 Cookie 名称含非法首尾空白），请重新通过插件导出。",
                f"Not a valid Netscape cookies.txt file (line {idx} contains leading/trailing whitespace in domain or name). Export again using the browser extension.",
            )
        if inc_sub.strip().upper() not in ("TRUE", "FALSE") or secure_val.strip().upper() not in ("TRUE", "FALSE"):
            raise CookiesImportValidationError(
                "COOKIES_INVALID_NETSCAPE",
                f"不是有效的 Netscape cookies.txt 文件（第 {idx} 行布尔标记异常），请重新通过插件导出。",
                f"Not a valid Netscape cookies.txt file (invalid TRUE/FALSE flag on line {idx}). Export again using the browser extension.",
            )
        if not path_val.strip().startswith("/"):
            raise CookiesImportValidationError(
                "COOKIES_INVALID_NETSCAPE",
                f"不是有效的 Netscape cookies.txt 文件（第 {idx} 行路径字段异常），请重新通过插件导出。",
                f"Not a valid Netscape cookies.txt file (invalid path field on line {idx}). Export again using the browser extension.",
            )
        if expires_at != expires_at.strip() or (expires_at and not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", expires_at)):
            raise CookiesImportValidationError(
                "COOKIES_INVALID_NETSCAPE",
                f"不是有效的 Netscape cookies.txt 文件（第 {idx} 行过期时间戳异常），请重新通过插件导出。",
                f"Not a valid Netscape cookies.txt file (invalid expiry timestamp on line {idx}). Export again using the browser extension.",
            )
        valid_lines += 1
        if _domain_matches(dom, YOUTUBE_COOKIE_DOMAINS):
            kept_lines.append(line)

    if valid_lines <= 0:
        raise CookiesImportValidationError(
            "COOKIES_INVALID_NETSCAPE",
            "不是有效的 Netscape cookies.txt 文件，请直接通过浏览器插件导出，切勿手工新建文本或复制粘贴内容。",
            "Not a valid Netscape cookies.txt file. Please export directly using the browser extension instead of creating or pasting text manually.",
        )

    parsed_cookies: list[Any] = []
    try:
        mj = MozillaCookieJar()
        mj._really_load(io.StringIO(text), "cookies.txt", ignore_discard=True, ignore_expires=True)
        parsed_cookies = list(mj)
    except Exception:
        raise CookiesImportValidationError(
            "COOKIES_INVALID_NETSCAPE",
            "不是有效的 Netscape cookies.txt 文件，请直接通过浏览器插件导出，切勿手工新建文本或复制粘贴内容。",
            "Not a valid Netscape cookies.txt file. Please export directly using the browser extension instead of creating or pasting text manually.",
        ) from None

    if len(parsed_cookies) <= 0:
        raise CookiesImportValidationError(
            "COOKIES_INVALID_NETSCAPE",
            "不是有效的 Netscape cookies.txt 文件，请直接通过浏览器插件导出，切勿手工新建文本或复制粘贴内容。",
            "Not a valid Netscape cookies.txt file. Please export directly using the browser extension instead of creating or pasting text manually.",
        )

    try:
        from yt_dlp.cookies import YoutubeDLCookieJar  # type: ignore

        yj = YoutubeDLCookieJar("cookies.txt")
        yj.open = lambda _fn, *_a, **_kw: io.StringIO(text)  # type: ignore[method-assign]
        yj.load(ignore_discard=True, ignore_expires=True)
        if len(yj) <= 0:
            raise CookiesImportValidationError(
                "COOKIES_INVALID_NETSCAPE",
                "不是有效的 Netscape cookies.txt 文件，请直接通过浏览器插件导出，切勿手工新建文本或复制粘贴内容。",
                "Not a valid Netscape cookies.txt file. Please export directly using the browser extension instead of creating or pasting text manually.",
            )
    except ImportError:
        pass
    except CookiesImportValidationError:
        raise
    except Exception:
        raise CookiesImportValidationError(
            "COOKIES_INVALID_NETSCAPE",
            "不是有效的 Netscape cookies.txt 文件，请直接通过浏览器插件导出，切勿手工新建文本或复制粘贴内容。",
            "Not a valid Netscape cookies.txt file. Please export directly using the browser extension instead of creating or pasting text manually.",
        ) from None

    if require_youtube_domain:
        has_yt_domain = any(
            _domain_matches(str(getattr(c, "domain", "") or ""), YOUTUBE_REQUIRED_COOKIE_DOMAINS)
            for c in parsed_cookies
        )
        if not has_yt_domain:
            raise CookiesImportValidationError(
                "COOKIES_NO_YOUTUBE_DOMAIN",
                "文件格式正确，但未包含任何 youtube.com 登录记录（常见于在扩展商店页面直接点了导出）。请先切换到已打开 https://www.youtube.com 的标签页，再点击插件图标导出。",
                "Valid cookie file, but it contains no youtube.com records (common if exported while still on the extension store tab). Switch to an open https://www.youtube.com tab first, then click the extension icon to export.",
            )

    if require_login_session:
        now = float(time.time() if now_ts is None else now_ts)
        has_login = False
        for c in parsed_cookies:
            c_name = str(getattr(c, "name", "") or "")
            c_val = str(getattr(c, "value", "") or "").strip()
            c_dom = str(getattr(c, "domain", "") or "")
            if c_name not in YOUTUBE_LOGIN_COOKIE_NAMES or not c_val:
                continue
            if not _domain_matches(c_dom, YOUTUBE_REQUIRED_COOKIE_DOMAINS):
                continue
            exp_val = getattr(c, "expires", None)
            if exp_val is None or exp_val == 0:
                has_login = True
                break
            try:
                if float(exp_val) > now:
                    has_login = True
                    break
            except (TypeError, ValueError):
                continue
        if not has_login:
            raise CookiesImportValidationError(
                "COOKIES_MISSING_LOGIN_SESSION",
                "导入的文件未包含已登录账号（仅包含未登录游客状态，无法解除 YouTube 人机验证）。请确认日常浏览器右上角已显示 YouTube 账号头像后，再重新导出导入。",
                "The imported file has no signed-in YouTube account session (guest cookies cannot bypass bot verification). Confirm your YouTube avatar is shown at top-right in your daily browser, then export again.",
            )

    if len(kept_lines) > 1:
        minimized_text = "\n".join(kept_lines) + "\n"
        minimized_count = len(kept_lines) - 1
        return minimized_text, minimized_count
    return text, len(parsed_cookies)


def import_verified_youtube_cookies_bytes(
    raw_bytes: bytes,
    *,
    auth_store: YouTubeAuthStateStore,
    now_ts: float | None = None,
) -> tuple[dict[str, Any], int]:
    """Validate manual cookies.txt bytes first, then atomically persist and refresh auth state."""
    normalized_text, parsed_count = validate_youtube_cookies_bytes(
        raw_bytes,
        require_youtube_domain=True,
        require_login_session=True,
        now_ts=now_ts,
    )
    state = auth_store.save_verified_cookies(normalized_text)
    logging.info("YouTube cookies.txt 手动导入成功（count=%d）", parsed_count)
    return state, parsed_count


def _clean_cookie_field(value: Any) -> str:
    return str(value if value is not None else "").replace("\r", "").replace("\n", "").replace("\t", "").replace("\x00", "")


def _domain_matches(domain: str, allowed_roots: tuple[str, ...]) -> bool:
    host = (domain or "").strip().lower().lstrip(".")
    if not host:
        return False
    for root in allowed_roots:
        if host == root or host.endswith("." + root):
            return True
    return False


def _query_windows_app_path(exe_name: str) -> Path | None:
    if sys.platform != "win32":
        return None
    import winreg

    subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(hive, subkey, 0, winreg.KEY_READ) as key:
                val, _ = winreg.QueryValueEx(key, None)
                cand = Path(str(val or "").strip().strip('"'))
                if cand.is_file():
                    return cand
        except OSError:
            continue
    return None


def find_native_browser_executable() -> tuple[Path, str]:
    """Locate native Edge (preferred) or Chrome executable on the host."""
    search_plan: list[tuple[str, list[Path]]] = [
        (
            "msedge",
            [
                Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                Path(os.environ.get("ProgramFiles", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                Path(os.environ.get("LocalAppData", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            ],
        ),
        (
            "chrome",
            [
                Path(os.environ.get("ProgramFiles", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
                Path(os.environ.get("ProgramFiles(x86)", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
                Path(os.environ.get("LocalAppData", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
            ],
        ),
    ]
    for label, paths in search_plan:
        for cand in paths:
            if str(cand) and str(cand) != "." and cand.is_file():
                return cand.resolve(), label
        reg_hit = _query_windows_app_path(f"{label}.exe")
        if reg_hit is not None:
            return reg_hit.resolve(), label
        which_hit = shutil.which(label) or shutil.which(f"{label}.exe")
        if which_hit and Path(which_hit).is_file():
            return Path(which_hit).resolve(), label
    raise FileNotFoundError("未找到本机 Microsoft Edge 或 Google Chrome 浏览器，请先安装后再使用弹窗登录。")


def is_safe_youtube_open_url(url: str) -> str:
    """Validate optional target YouTube https URL; fall back to https://www.youtube.com."""
    raw = str(url or "").strip()
    if not raw or _CTRL_RE.search(raw):
        return "https://www.youtube.com"
    parsed = urlparse(raw)
    if parsed.scheme.lower() != "https":
        return "https://www.youtube.com"
    host = (parsed.hostname or "").lower()
    if host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com"):
        return raw
    return "https://www.youtube.com"


def _validate_proxy_arg(proxy_url: str) -> str:
    raw = str(proxy_url or "").strip()
    if not raw:
        return ""
    if _CTRL_RE.search(raw):
        raise ValueError("代理地址包含非法控制字符。")
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https", "socks5", "socks5h", "socks4") or not parsed.hostname:
        raise ValueError("代理地址格式无效，请检查网络代理设置。")
    return raw


def _pick_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def fetch_debugger_ws_url(port: int, *, timeout: float = 5.0) -> str:
    """Fetch browser-level webSocketDebuggerUrl bypassing system/env proxies strictly on loopback."""
    opener = build_opener(ProxyHandler({}))
    deadline = time.monotonic() + max(0.5, float(timeout))
    last_err: Exception | None = None
    url = f"http://127.0.0.1:{int(port)}/json/version"
    while time.monotonic() < deadline:
        try:
            with opener.open(url, timeout=1.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                ws_url = str(data.get("webSocketDebuggerUrl") or "").strip()
                if not ws_url:
                    raise ValueError("missing webSocketDebuggerUrl")
                parsed = urlparse(ws_url)
                if (
                    parsed.scheme.lower() != "ws"
                    or (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost")
                    or parsed.port != int(port)
                ):
                    raise ValueError("debugger websocket URL is not bound to the expected loopback port")
                return ws_url
        except Exception as exc:
            last_err = exc
            time.sleep(0.15)
    raise ConnectionError("无法连接隔离登录浏览器的本地回环端口") from last_err


class _LoopbackCdpClient:
    """Minimal RFC 6455 loopback-only WebSocket client (supports 126/127 lengths & fragmentation)."""

    def __init__(self, ws_url: str, *, expected_port: int, timeout: float = 5.0) -> None:
        parsed = urlparse(ws_url)
        if (
            parsed.scheme.lower() != "ws"
            or (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost")
            or parsed.port != int(expected_port)
        ):
            raise ValueError("拒绝连接非本机回环或跨端口的调试地址。")
        self._port = int(expected_port)
        self._path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        self._sock = socket.create_connection(("127.0.0.1", self._port), timeout=float(timeout))
        self._sock.settimeout(float(timeout))
        self._buf = bytearray()
        self._handshake()

    def _handshake(self) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1((key + _WS_MAGIC_GUID).encode("ascii")).digest()
        ).decode("ascii")
        req = (
            f"GET {self._path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self._port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))
        while b"\r\n\r\n" not in self._buf:
            if len(self._buf) > 65536:
                raise ConnectionError("WebSocket 握手响应头过大。")
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket 握手连接意外关闭。")
            self._buf.extend(chunk)
        sep = self._buf.index(b"\r\n\r\n") + 4
        hdr_blob = bytes(self._buf[:sep]).decode("latin-1")
        # Preserve any trailing frame bytes that arrived in the same TCP packet as the headers.
        del self._buf[:sep]
        lines = hdr_blob.split("\r\n")
        if not lines or " 101 " not in lines[0]:
            raise ConnectionError("WebSocket 握手未返回 101 状态。")
        accept_hdr = ""
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                if k.strip().lower() == "sec-websocket-accept":
                    accept_hdr = v.strip()
                    break
        if accept_hdr != expected_accept:
            raise ConnectionError("WebSocket Sec-WebSocket-Accept 校验失败。")

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise ConnectionError("WebSocket 连接意外断开。")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, payload: bytes, opcode: int = 0x1) -> None:
        mask = os.urandom(4)
        length = len(payload)
        hdr = bytearray([0x80 | opcode])
        if length < 126:
            hdr.append(0x80 | length)
        elif length < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack("!H", length))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack("!Q", length))
        hdr.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(bytes(hdr) + masked)

    def send_command(self, req_id: int, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send a single CDP JSON-RPC command and wait for its matching response."""
        body: dict[str, Any] = {"id": int(req_id), "method": str(method)}
        if params is not None:
            body["params"] = params
        self._send_frame(json.dumps(body, ensure_ascii=False).encode("utf-8"), opcode=0x1)

        fragments = bytearray()
        assembling = False
        while True:
            b0, b1 = self._recv_exact(2)
            fin = (b0 & 0x80) != 0
            opcode = b0 & 0x0F
            masked = (b1 & 0x80) != 0
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            if length > _MAX_WS_FRAME_BYTES:
                raise ValueError("WebSocket 响应帧超出安全大小上限。")
            mask_key = self._recv_exact(4) if masked else b""
            data = self._recv_exact(length)
            if masked:
                data = bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))

            if opcode == 0x9:  # Ping -> Pong
                self._send_frame(data, opcode=0xA)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode == 0x8:  # Close
                raise ConnectionError("WebSocket 调试通道已关闭。")
            if opcode == 0x1:
                fragments = bytearray(data)
                assembling = not fin
            elif opcode == 0x0:
                if not assembling:
                    continue
                fragments.extend(data)
                if len(fragments) > _MAX_WS_FRAME_BYTES:
                    raise ValueError("WebSocket 分片消息超出安全大小上限。")
                if fin:
                    assembling = False
            else:
                continue

            if fin and not assembling:
                msg = json.loads(fragments.decode("utf-8"))
                fragments.clear()
                if isinstance(msg, dict) and msg.get("id") == int(req_id):
                    if msg.get("error"):
                        raise RuntimeError("隔离浏览器返回调试指令错误。")
                    return msg

    def close(self) -> None:
        try:
            self._send_frame(b"", opcode=0x8)
        except Exception:
            pass
        try:
            self._sock.close()
        except Exception:
            pass


def _is_cookie_expired(cookie: dict[str, Any], now_ts: float) -> tuple[bool, bool]:
    """Return (is_session, is_expired) for a CDP cookie dict."""
    exp_raw = cookie.get("expires")
    is_session = bool(cookie.get("session"))
    if is_session or exp_raw is None:
        return True, False
    try:
        exp_val = float(exp_raw)
    except (TypeError, ValueError):
        return True, False
    if exp_val <= 0:
        return True, False
    return False, exp_val < now_ts


def filter_youtube_cookies(
    cookies: list[dict[str, Any]],
    *,
    now_ts: float | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Filter valid YouTube/Google cookies and report whether an authenticated session exists."""
    now = float(time.time() if now_ts is None else now_ts)
    kept: list[dict[str, Any]] = []
    has_login = False
    for raw in cookies or []:
        if not isinstance(raw, dict):
            continue
        domain = _clean_cookie_field(raw.get("domain")).strip()
        name = _clean_cookie_field(raw.get("name")).strip()
        value = _clean_cookie_field(raw.get("value"))
        if not domain or not name or not _domain_matches(domain, YOUTUBE_COOKIE_DOMAINS):
            continue
        is_sess, is_exp = _is_cookie_expired(raw, now)
        if is_exp:
            continue
        kept.append(
            {
                **raw,
                "domain": domain,
                "name": name,
                "value": value,
                "session": is_sess,
            }
        )
        if name in YOUTUBE_LOGIN_COOKIE_NAMES and value.strip() and _domain_matches(domain, YOUTUBE_LOGIN_COOKIE_DOMAINS):
            has_login = True
    return kept, has_login


def cdp_cookies_to_netscape(
    cookies: list[dict[str, Any]],
    *,
    now_ts: float | None = None,
) -> tuple[str, int]:
    """Serialize CDP cookie dicts into strict Netscape 7-column cookies.txt format."""
    now = float(time.time() if now_ts is None else now_ts)
    lines = [
        "# Netscape HTTP Cookie File",
        "# Generated by YB-Distill",
    ]
    count = 0
    for raw in cookies or []:
        if not isinstance(raw, dict):
            continue
        domain = _clean_cookie_field(raw.get("domain")).strip()
        name = _clean_cookie_field(raw.get("name")).strip()
        if not domain or not name:
            continue
        is_sess, is_exp = _is_cookie_expired(raw, now)
        if is_exp:
            continue
        value = _clean_cookie_field(raw.get("value"))
        path = _clean_cookie_field(raw.get("path")).strip() or "/"
        if not path.startswith("/"):
            path = "/" + path
        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        domain_col = f"#HttpOnly_{domain}" if raw.get("httpOnly") else domain
        secure_col = "TRUE" if raw.get("secure") else "FALSE"
        # Empty string (not "0") marks session cookies so both MozillaCookieJar and yt-dlp keep them when ignore_expires=False.
        expires_col = "" if is_sess else str(int(float(raw["expires"])))
        lines.append(f"{domain_col}\t{include_sub}\t{path}\t{secure_col}\t{expires_col}\t{name}\t{value}")
        count += 1
    return "\n".join(lines) + "\n", count


def verify_netscape_cookies_file(text: str, tmp_dir: Path) -> int:
    """Validate Netscape cookies.txt via MozillaCookieJar and yt-dlp's YoutubeDLCookieJar."""
    tmp_dir.mkdir(parents=True, exist_ok=True)
    probe_file = tmp_dir / f".yt_cookie_verify_{uuid4().hex}.txt"
    try:
        probe_file.write_text(text, encoding="utf-8")
        mj = MozillaCookieJar(str(probe_file))
        mj.load(ignore_discard=True, ignore_expires=False)
        if len(mj) <= 0:
            raise ValueError("Netscape Cookie 校验未读取到任何有效记录。")
        try:
            from yt_dlp.cookies import YoutubeDLCookieJar  # type: ignore

            yj = YoutubeDLCookieJar(str(probe_file))
            yj.load()
            if len(yj) <= 0:
                raise ValueError("yt-dlp Cookie 加载器未读取到任何有效记录。")
            return len(yj)
        except ImportError:
            return len(mj)
    finally:
        try:
            probe_file.unlink(missing_ok=True)
        except OSError as exc:
            logging.warning("清理临时 Cookie 校验文件失败：%s", type(exc).__name__)


class YouTubeBrowserAuthManager:
    """Manages an isolated native Edge/Chrome login window for YouTube without Playwright."""

    def __init__(
        self,
        *,
        profile_dir: Path,
        user_data_dir: Path,
        auth_store: YouTubeAuthStateStore,
        proxy_getter: Callable[[], str],
        tmp_dir: Path | None = None,
        browser_finder: Callable[[], tuple[Path, str]] | None = None,
        popen_factory: Callable[..., Any] | None = None,
        cdp_client_factory: Callable[[int], Any] | None = None,
    ) -> None:
        self.profile_dir = Path(profile_dir)
        self.user_data_dir = Path(user_data_dir)
        self.auth_store = auth_store
        self.proxy_getter = proxy_getter
        self.tmp_dir = Path(tmp_dir) if tmp_dir is not None else (self.user_data_dir / "tmp")
        self._browser_finder = browser_finder or find_native_browser_executable
        self._popen_factory = popen_factory or subprocess.Popen
        self._cdp_client_factory = cdp_client_factory

        self._lock = threading.RLock()
        self._op_lock = threading.RLock()
        self._session_gen: int = 0
        self._proc: Any = None
        self._port: int = 0
        self._browser_name: str = ""
        self._opened_at: str = ""
        self._proxy_applied: bool = False

    def _is_proc_alive_locked(self) -> bool:
        if self._proc is None:
            return False
        if self._proc.poll() is not None:
            self._clear_state_locked()
            return False
        return True

    def _clear_state_locked(self) -> None:
        self._proc = None
        self._port = 0
        self._browser_name = ""
        self._opened_at = ""
        self._proxy_applied = False

    def _connect_cdp(self, port: int, *, timeout: float = 5.0) -> Any:
        if self._cdp_client_factory is not None:
            return self._cdp_client_factory(port)
        ws_url = fetch_debugger_ws_url(port, timeout=timeout)
        return _LoopbackCdpClient(ws_url, expected_port=port, timeout=timeout)

    def _wait_ready_http_only(self, port: int, proc: Any, *, timeout: float = 4.0) -> None:
        """Poll loopback /json/version briefly without opening any WebSocket connection."""
        opener = build_opener(ProxyHandler({}))
        deadline = time.monotonic() + max(0.5, float(timeout))
        url = f"http://127.0.0.1:{int(port)}/json/version"
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError("隔离登录浏览器启动后立即退出，请重试或检查浏览器是否被安全软件拦截。")
            try:
                with opener.open(url, timeout=0.6) as resp:
                    if getattr(resp, "status", 200) == 200:
                        return
            except Exception:
                time.sleep(0.15)
        logging.warning("YouTube 隔离登录浏览器已启动，但本地回环就绪探针超时（暂不中断）。")

    def has_profile_dir(self) -> bool:
        return self.profile_dir.exists()

    def status(self) -> dict[str, Any]:
        with self._lock:
            alive = self._is_proc_alive_locked()
            return {
                "browser_open": alive,
                "has_profile": self.has_profile_dir(),
                "browser_name": self._browser_name if alive else "",
                "opened_at": self._opened_at if alive else "",
                "proxy_applied": bool(self._proxy_applied) if alive else False,
            }

    def open(self, *, target_url: str = "") -> dict[str, Any]:
        with self._op_lock, self._lock:
            if self._is_proc_alive_locked():
                return {
                    "ok": True,
                    "already_open": True,
                    "browser_open": True,
                    "browser_name": self._browser_name,
                    "opened_at": self._opened_at,
                    "proxy_applied": self._proxy_applied,
                    "message": "隔离登录窗口已处于打开状态，请在弹出的浏览器中完成登录后回软件点击「已完成登录，同步状态」。",
                }

            assert_no_reparse_point(self.profile_dir, base_dir=self.user_data_dir)
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            assert_no_reparse_point(self.profile_dir, base_dir=self.user_data_dir)
            self.tmp_dir.mkdir(parents=True, exist_ok=True)

            exe_path, browser_name = self._browser_finder()
            port = _pick_free_loopback_port()
            proxy_raw = _validate_proxy_arg(self.proxy_getter() or "")
            open_url = is_safe_youtube_open_url(target_url)

            args = [
                str(exe_path),
                f"--user-data-dir={self.profile_dir}",
                "--remote-debugging-address=127.0.0.1",
                f"--remote-debugging-port={port}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-mode",
                "--disable-extensions",
            ]
            if proxy_raw:
                args.append(f"--proxy-server={proxy_raw}")
                args.append("--proxy-bypass-list=<-loopback>")
            args.extend(["--new-window", open_url])

            env = os.environ.copy()
            env["TEMP"] = str(self.tmp_dir)
            env["TMP"] = str(self.tmp_dir)

            proc = self._popen_factory(
                args,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._proc = proc
            self._port = port
            self._session_gen += 1
            self._browser_name = browser_name
            self._opened_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
            self._proxy_applied = bool(proxy_raw)

        # Wait outside lock only when using the real default browser launcher/CDP stack.
        if self._cdp_client_factory is None:
            try:
                self._wait_ready_http_only(port, proc, timeout=4.0)
            except RuntimeError:
                with self._lock:
                    if self._proc is proc:
                        self._clear_state_locked()
                raise

        logging.info("YouTube 隔离登录窗口已打开（browser=%s proxy_applied=%s）", browser_name, bool(proxy_raw))
        return {
            "ok": True,
            "already_open": False,
            "browser_open": True,
            "browser_name": browser_name,
            "opened_at": self._opened_at,
            "proxy_applied": bool(proxy_raw),
            "message": "已弹出独立 YouTube 登录窗口。看到右上角头像后无需手动关浏览器，直接回软件点击「已完成登录，同步状态」。",
        }

    def _close_managed_proc(self, proc: Any, port: int, *, wait_timeout: float = 3.0) -> bool:
        """Send Browser.close via short loopback CDP session and ensure process tree exits."""
        if proc is None:
            return True
        if proc.poll() is not None:
            return True
        client = None
        try:
            client = self._connect_cdp(port, timeout=1.0)
            try:
                client.send_command(2, "Browser.close")
            except Exception:
                pass
        except Exception:
            pass
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
        try:
            proc.wait(timeout=max(0.2, float(wait_timeout)))
            return True
        except Exception:
            pass
        pid = getattr(proc, "pid", None)
        if pid:
            try:
                rem = _kill_process_tree(int(pid), deadline=time.monotonic() + 3.0)
                return len(rem) == 0
            except Exception:
                pass
        try:
            proc.kill()
            proc.wait(timeout=1.5)
            return True
        except Exception:
            return proc.poll() is not None

    def sync(self, *, allow_guest_pass: bool = False) -> dict[str, Any]:
        with self._lock:
            if not self._is_proc_alive_locked():
                return {
                    "ok": False,
                    "status_code": 409,
                    "code": "BROWSER_CLOSED_BEFORE_SYNC",
                    "browser_open": False,
                    "error": (
                        "隔离登录窗口已提前关闭。请重新点击「打开浏览器登录 YouTube」，"
                        "看到右上角头像后先别手动关浏览器，直接回软件点击「已完成登录，同步状态」即可。"
                    ),
                }
            proc = self._proc
            port = self._port
            sync_gen = self._session_gen

        client = None
        try:
            client = self._connect_cdp(port, timeout=5.0)
            resp = client.send_command(1, "Storage.getCookies")
            raw_cookies = (resp.get("result") or {}).get("cookies") if isinstance(resp, dict) else None
            if not isinstance(raw_cookies, list):
                raise RuntimeError("未能从隔离浏览器读取 Cookie 列表。")
        except Exception as exc:
            logging.warning("同步 YouTube 隔离登录会话失败：%s", type(exc).__name__)
            with self._lock:
                alive = self._is_proc_alive_locked()
            if not alive:
                return {
                    "ok": False,
                    "status_code": 409,
                    "code": "BROWSER_CLOSED_BEFORE_SYNC",
                    "browser_open": False,
                    "error": (
                        "隔离登录窗口在同步期间已关闭。请重新点击「打开浏览器登录 YouTube」，"
                        "看到右上角头像后先别手动关浏览器，直接回软件点击「已完成登录，同步状态」即可。"
                    ),
                }
            return {
                "ok": False,
                "status_code": 502,
                "code": "CDP_SYNC_FAILED",
                "browser_open": True,
                "error": "暂时无法读取隔离浏览器登录态，请稍候 1 秒重试同步。",
            }
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass

        filtered, has_login = filter_youtube_cookies(raw_cookies)
        if not has_login and not allow_guest_pass:
            return {
                "ok": False,
                "status_code": 400,
                "code": "NOT_LOGGED_IN",
                "browser_open": True,
                "error": "尚未在弹出窗口检测到 YouTube 登录账号，请先在弹出的浏览器右上角点击「登录」，完成后再点同步。",
            }
        if allow_guest_pass and not filtered:
            return {
                "ok": False,
                "status_code": 400,
                "code": "NO_YOUTUBE_COOKIES",
                "browser_open": True,
                "error": "尚未在弹出窗口读取到有效 YouTube 会话，请先在页面加载完成或通过人机校验后再点同步。",
            }

        netscape_text, count = cdp_cookies_to_netscape(filtered)
        if count <= 0:
            return {
                "ok": False,
                "status_code": 400,
                "code": "NO_YOUTUBE_COOKIES",
                "browser_open": True,
                "error": "未读取到有效的未过期 YouTube 登录记录，请重新登录后再点同步。",
            }

        verified_count = verify_netscape_cookies_file(netscape_text, self.tmp_dir)
        with self._op_lock:
            with self._lock:
                if self._session_gen != sync_gen or self._proc is not proc:
                    return {
                        "ok": False,
                        "status_code": 409,
                        "code": "SESSION_INVALIDATED",
                        "browser_open": self._is_proc_alive_locked(),
                        "error": "登录会话已在同步期间被关闭或清除，请重新打开登录窗口后再同步。",
                    }
            self.auth_store.save_verified_cookies(netscape_text)
            closed_clean = self._close_managed_proc(proc, port, wait_timeout=3.0)
            with self._lock:
                if closed_clean and self._proc is proc:
                    self._session_gen += 1
                    self._clear_state_locked()

        logging.info(
            "YouTube 登录态已同步（count=%d logged_in=%s closed=%s）",
            verified_count,
            has_login,
            closed_clean,
        )
        if not closed_clean:
            return {
                "ok": True,
                "synced": True,
                "closed": False,
                "browser_open": True,
                "code": "SYNCED_CLOSE_TIMEOUT",
                "cookies_count": verified_count,
                "logged_in": has_login,
                "guest_pass": bool(allow_guest_pass and not has_login),
                "message": "登录状态已保存，但隔离窗口未能自动退出，请手动关闭或再点「关闭登录窗」。",
            }
        return {
            "ok": True,
            "synced": True,
            "closed": True,
            "browser_open": False,
            "cookies_count": verified_count,
            "logged_in": has_login,
            "guest_pass": bool(allow_guest_pass and not has_login),
            "message": "登录状态已同步并自动收起隔离窗口。",
        }

    def _wipe_profile_dir(self) -> tuple[bool, str]:
        if not self.profile_dir.exists():
            return True, ""
        assert_no_reparse_point(self.profile_dir, base_dir=self.user_data_dir)
        last_err = ""
        for _ in range(15):
            try:
                shutil.rmtree(self.profile_dir)
                return True, ""
            except FileNotFoundError:
                if not self.profile_dir.exists():
                    return True, ""
                last_err = "FileNotFoundError"
                time.sleep(0.2)
            except OSError as exc:
                last_err = type(exc).__name__
                time.sleep(0.2)
        if not self.profile_dir.exists():
            return True, ""
        logging.warning("清理 YouTube 隔离浏览器目录失败：%s", last_err or "OSError")
        return False, last_err or "OSError"

    def close(self, *, wait_timeout: float = 3.0, wipe_profile: bool = False) -> dict[str, Any]:
        with self._op_lock:
            with self._lock:
                self._session_gen += 1
                proc = self._proc
                port = self._port

            stopped = self._close_managed_proc(proc, port, wait_timeout=wait_timeout)
            if not stopped:
                return {
                    "ok": False,
                    "stopped": False,
                    "browser_open": True,
                    "profile_wiped": False,
                    "code": "BROWSER_CLOSE_FAILED",
                    "error": "隔离登录浏览器未能及时退出，请关闭弹出窗口后重试。",
                }

            with self._lock:
                if self._proc is proc:
                    self._clear_state_locked()

            wiped = False
            if wipe_profile:
                wiped, _err_name = self._wipe_profile_dir()
                if not wiped:
                    return {
                        "ok": False,
                        "stopped": True,
                        "browser_open": False,
                        "profile_wiped": False,
                        "code": "PROFILE_WIPE_FAILED",
                        "error": "隔离浏览器缓存目录仍被占用或非空，未能彻底清除，请稍后重试。",
                    }
            return {
                "ok": True,
                "stopped": True,
                "browser_open": False,
                "profile_wiped": wiped,
            }

    def clear_auth(self, *, wait_timeout: float = 3.0, wipe_profile: bool = False) -> dict[str, Any]:
        """Atomically invalidate pending syncs, stop isolated browser, delete cookies, and optionally wipe profile."""
        with self._op_lock:
            with self._lock:
                self._session_gen += 1
                proc = self._proc
                port = self._port

            stopped = self._close_managed_proc(proc, port, wait_timeout=wait_timeout)
            if not stopped:
                return {
                    "ok": False,
                    "stopped": False,
                    "browser_stopped": False,
                    "cookies_deleted": False,
                    "browser_open": True,
                    "profile_wiped": False,
                    "code": "BROWSER_CLOSE_FAILED",
                    "error": "隔离登录浏览器未能及时退出，请关闭弹出窗口后重试。",
                }

            with self._lock:
                if self._proc is proc:
                    self._clear_state_locked()

            self.auth_store.delete()
            wiped = False
            if wipe_profile:
                wiped, _err_name = self._wipe_profile_dir()
                if not wiped:
                    return {
                        "ok": False,
                        "stopped": True,
                        "browser_stopped": True,
                        "cookies_deleted": True,
                        "browser_open": False,
                        "profile_wiped": False,
                        "code": "PROFILE_WIPE_FAILED",
                        "error": "隔离浏览器缓存目录仍被占用或非空，未能彻底清除，请稍后重试。",
                    }
            return {
                "ok": True,
                "stopped": True,
                "browser_stopped": True,
                "cookies_deleted": True,
                "browser_open": False,
                "profile_wiped": wiped,
            }
