"""Security helpers: localhost same-origin guard, path traversal checks, and redacted diagnostics export."""

from __future__ import annotations

import getpass
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import secrets
import socket
import stat
import threading
import time
import sys
import zipfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

ALLOWED_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost"})
WRITE_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

_INVALID_SLUG_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"""(?i)((?:boot_ticket|ticket|yb_session|X-YB-(?:Session|Wake)-Token|instance_wake\.key|session_token|wake_token)["']?\s*[:=]\s*["']?)[^"'\s,;&}]+"""), r"\1****"),
    (re.compile(r"sk-[A-Za-z0-9._-]{8,}"), "sk-****"),
    (re.compile(r"AIza[0-9A-Za-z_-]{16,}"), "AIza****"),
    (re.compile(r"ghp_[A-Za-z0-9]{16,}"), "ghp_****"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE), r"\1****"),
    (re.compile(r"((?:https?|socks4a?|socks5h?)://[^:\s/@]+:)[^@\s/]+(@)", re.IGNORECASE), r"\1****\2"),
    (re.compile(r"ws://(?:127\.0\.0\.1|localhost):\d+/devtools/[^\s'\"<>]+", re.IGNORECASE), "ws://127.0.0.1:<PORT>/devtools/****"),
    (re.compile(r"http://(?:127\.0\.0\.1|localhost):\d+/json(?:/(?:version|list|protocol|new))?[^\s'\"<>]*", re.IGNORECASE), "http://127.0.0.1:<PORT>/json/****"),
    (re.compile(r"""(?i)(webSocketDebuggerUrl["']?\s*[:=]\s*["']?)[^"'\s,}]+"""), r"\1****"),
    (re.compile(r"(?i)(--remote-debugging-port=)\d+"), r"\1****"),
    (re.compile(r"(?i)\b((?:set-)?cookie\s*:\s*)([^\r\n]+)"), r"\1****"),
    (re.compile(r"""(?i)("cookies"\s*:\s*)(\[[^\]]*\]|\{[^}]*\}|"[^"]*")"""), r"\1****"),
    (re.compile(r"""(?i)([?&](?:pot|sig|lsig|signature|auth|token|api[_-]?key|access_token)=)[^&\s"'<>]+"""), r"\1****"),
    (
        re.compile(
            r"""((?:SAPISID|__Secure-[13]PAPISID|__Secure-[13]PSID(?:TS|CC)?|LOGIN_INFO|HSID|SSID|APISID|(?<![A-Za-z0-9_])SID)["']?\s*[:=\t]\s*["']?)([^"'\s,;}\r\n]+)""",
            re.IGNORECASE,
        ),
        r"\1****",
    ),
    (
        re.compile(
            r"(?m)^((?:#HttpOnly_)?[^\t\r\n]+\t(?:TRUE|FALSE)\t/[^\t\r\n]*\t(?:TRUE|FALSE)\t[0-9.]*\t[^\t\r\n]+\t)([^\r\n]+)$",
            re.IGNORECASE,
        ),
        r"\1****",
    ),
    (
        re.compile(
            r"""((?:api[_-]?key|secret|token|password|passwd|sessionid(?:_ss)?|sid_tt|uid_tt)["']?\s*[:=]\s*["'])([^"'\r\n]+)(["'])""",
            re.IGNORECASE,
        ),
        r"\1****\3",
    ),
    (
        re.compile(
            r"""((?:api[_-]?key|secret|token|password|passwd|sessionid(?:_ss)?|sid_tt|uid_tt)\s*[:=]\s*)(?!(?:true|false|null|none)\b)([^\s,;}"'\r\n]+)""",
            re.IGNORECASE,
        ),
        r"\1****",
    ),
)


class PathTraversalError(ValueError):
    """Fail-Loud error raised when a path or slug attempts directory traversal or invalid naming."""


class OriginBlockedError(PermissionError):
    """Fail-Loud error raised when a non-local origin attempts a mutating request."""


def _parse_host_only(host_header: str) -> str:
    raw = (host_header or "").strip().lower()
    if not raw:
        return ""
    if raw.startswith("["):
        end = raw.find("]")
        return raw[1:end] if end > 0 else raw
    return raw.split(":", 1)[0].strip()


def validate_same_origin(
    *,
    method: str,
    host_header: str,
    origin_header: str = "",
    referer_header: str = "",
    bound_port: int | None = None,
) -> None:
    """Block cross-origin mutating requests targeting localhost API."""
    if bound_port is not None:
        allowed = {f"{host}:{bound_port}" for host in ALLOWED_LOCAL_HOSTS}
        if not 1 <= bound_port <= 65535 or host_header.lower() not in allowed:
            raise OriginBlockedError("Host 与绑定端口不符")
        for field, value in (("Origin", origin_header), ("Referer", referer_header)):
            if not value:
                continue
            try:
                url = urlparse(value)
                if (url.scheme not in ("http", "https") or url.netloc.lower() not in allowed
                        or any(ch.isspace() for ch in value)
                        or (field == "Origin" and (url.path not in ("", "/") or url.query or url.fragment))):
                    raise ValueError(field)
            except ValueError as exc:
                raise OriginBlockedError(f"{field} 与本地绑定地址不符") from exc
        return
    if (method or "").upper() not in WRITE_HTTP_METHODS:
        return

    host = _parse_host_only(host_header)
    if host not in ALLOWED_LOCAL_HOSTS:
        raise OriginBlockedError(
            f"拒绝非本机 Host 写请求（Host={host_header!r}），仅允许 127.0.0.1 或 localhost。"
        )

    origin = (origin_header or "").strip()
    if origin:
        if origin.lower() == "null":
            raise OriginBlockedError("拒绝 Origin: null 的跨站写请求。")
        parsed = urlparse(origin)
        o_host = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or o_host not in ALLOWED_LOCAL_HOSTS:
            raise OriginBlockedError(f"拒绝跨站 Origin 写请求（Origin={origin!r}）。")

    referer = (referer_header or "").strip()
    if referer and not origin:
        parsed_ref = urlparse(referer)
        r_host = (parsed_ref.hostname or "").lower()
        if parsed_ref.scheme not in ("http", "https") or r_host not in ALLOWED_LOCAL_HOSTS:
            raise OriginBlockedError(f"拒绝跨站 Referer 写请求（Referer={referer!r}）。")


def validate_safe_slug(name: str, *, field_name: str = "名称") -> str:
    """Validate domain/creator/file slug allowing CJK and ASCII while rejecting traversal and Windows reserved names."""
    cleaned = (name or "").strip()
    if not cleaned:
        raise PathTraversalError(f"{field_name}不能为空。")
    if cleaned in (".", "..") or ".." in cleaned:
        raise PathTraversalError(f"{field_name}包含非法路径跳转片段：{cleaned!r}")
    if _INVALID_SLUG_CHARS_RE.search(cleaned):
        raise PathTraversalError(f"{field_name}包含系统非法字符：{cleaned!r}")
    if cleaned.endswith((".", " ")):
        raise PathTraversalError(f"{field_name}不能以句点或空格结尾：{cleaned!r}")
    if cleaned.upper().split(".", 1)[0] in _WINDOWS_RESERVED_NAMES:
        raise PathTraversalError(f"{field_name}不能使用系统保留名称：{cleaned!r}")
    if len(cleaned) > 64:
        raise PathTraversalError(f"{field_name}长度不能超过 64 个字符。")
    return cleaned


def resolve_safe_subpath(base_dir: Path, relative_input: str) -> Path:
    """Resolve relative_input strictly inside base_dir; reject absolute paths and escapes."""
    raw = (relative_input or "").strip().replace("\\", "/")
    if not raw:
        raise PathTraversalError("相对路径不能为空。")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise PathTraversalError(f"拒绝绝对路径访问：{relative_input!r}")

    parts = [p for p in raw.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise PathTraversalError(f"检测到非法路径穿越片段：{relative_input!r}")
    for seg in parts:
        if _INVALID_SLUG_CHARS_RE.search(seg):
            raise PathTraversalError(f"路径片段包含非法字符：{seg!r}")

    base_resolved = base_dir.resolve()
    target = (base_resolved.joinpath(*parts)).resolve()
    try:
        target.relative_to(base_resolved)
    except ValueError as exc:
        raise PathTraversalError(f"路径越界被拦截：{relative_input!r}") from exc
    return target


def scrub_sensitive_text(text: str, extra_secrets: list[str] | None = None) -> str:
    """Redact API keys, proxy credentials, cookies, and OS username from diagnostic text."""
    out = text or ""

    # 1. Exact literal redaction for known configured secrets
    for secret in extra_secrets or []:
        s = (secret or "").strip()
        if len(s) >= 4:
            out = out.replace(s, "****")

    # 2. Generic regex redaction for keys, bearer tokens, proxy passwords, cookies
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)

    # 3. OS username redaction (paths and literal username)
    usernames: set[str] = set()
    for candidate in (os.environ.get("USERNAME", ""), os.environ.get("USER", "")):
        if candidate.strip():
            usernames.add(candidate.strip())
    try:
        gu = getpass.getuser()
        if gu and gu.strip():
            usernames.add(gu.strip())
    except OSError:
        pass

    # Scrub Users/<name> path segments first (including usernames with spaces)
    for uname in sorted(usernames, key=len, reverse=True):
        if len(uname) >= 3:
            out = re.sub(
                rf"(?i)(Users[\\/]+){re.escape(uname)}(?=[\\/\r\n'\":;]|$)",
                r"\1<USER>",
                out,
            )
    out = re.sub(r"(?i)(Users[\\/]+)([^\\/\r\n'\":;]+)", r"\1<USER>", out)
    for uname in sorted(usernames, key=len, reverse=True):
        if len(uname) >= 3:
            out = re.sub(
                rf"(?<![A-Za-z0-9]){re.escape(uname)}(?![A-Za-z0-9])",
                "<USER>",
                out,
            )
    return out


def _scrub_obj(val: Any, extra_secrets: list[str] | None = None) -> Any:
    """Recursively scrub string values inside Python structures while preserving bool/int/float/None types."""
    if isinstance(val, dict):
        out: dict[Any, Any] = {}
        for k, v in val.items():
            kl = str(k).lower()
            if isinstance(v, str) and any(tok in kl for tok in ("api_key", "apikey", "secret", "password", "passwd", "token", "cookie")):
                out[k] = "****" if v else ""
            else:
                out[k] = _scrub_obj(v, extra_secrets=extra_secrets)
        return out
    if isinstance(val, list):
        return [_scrub_obj(item, extra_secrets=extra_secrets) for item in val]
    if isinstance(val, tuple):
        return [_scrub_obj(item, extra_secrets=extra_secrets) for item in val]
    if isinstance(val, str):
        return scrub_sensitive_text(val, extra_secrets=extra_secrets)
    return val


def _collect_log_files_for_diagnostics(logs_dir: Path) -> list[Path]:
    if not logs_dir.is_dir():
        return []
    priority = ("app_runtime.log", "desktop_boot.log", "launcher.log")
    selected: list[Path] = []
    seen: set[Path] = set()
    for name in priority:
        p = logs_dir / name
        if p.is_file():
            selected.append(p)
            seen.add(p)
    for p in sorted(logs_dir.glob("*.log"), key=lambda f: f.stat().st_mtime, reverse=True):
        if len(selected) >= 5:
            break
        if p not in seen:
            selected.append(p)
            seen.add(p)
    return selected


def export_diagnostics_zip_bytes(
    *,
    redacted_config: dict[str, Any],
    env_summary: dict[str, Any],
    db_summary: dict[str, Any],
    logs_dir: Path,
    failed_summary: dict[str, Any] | None = None,
    extra_secrets: list[str] | None = None,
    max_log_bytes: int = 128 * 1024,
) -> bytes:
    """Build a scrubbed diagnostic .zip archive in memory with valid JSON/YAML members."""
    log_chunks: list[str] = []
    runtime_log_text = ""
    for log_file in _collect_log_files_for_diagnostics(logs_dir):
        try:
            raw_bytes = log_file.read_bytes()
            truncated = len(raw_bytes) > max_log_bytes
            if truncated:
                raw_bytes = raw_bytes[-max_log_bytes:]
            text = raw_bytes.decode("utf-8", errors="replace")
            if truncated:
                nl = text.find("\n")
                text = text[nl + 1 :] if nl >= 0 else ""
            log_chunks.append(f"=== {log_file.name} ===\n{text}")
            if log_file.name == "app_runtime.log":
                runtime_log_text = text
        except OSError as exc:
            log_chunks.append(f"=== {log_file.name} ===\n[read_error: {exc}]")

    env_obj = _scrub_obj(
        {
            **env_summary,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "python_version": sys.version,
            "platform": sys.platform,
            "hostname": "<HOST>",
            "local_ip_probe": "127.0.0.1",
        },
        extra_secrets=extra_secrets,
    )
    cfg_obj = _scrub_obj(redacted_config, extra_secrets=extra_secrets)
    db_obj = _scrub_obj(db_summary, extra_secrets=extra_secrets)
    failures_obj = _scrub_obj(
        failed_summary if failed_summary is not None else {"failed_jobs": [], "failed_items": []},
        extra_secrets=extra_secrets,
    )

    scrubbed_env = json.dumps(env_obj, ensure_ascii=False, indent=2)
    scrubbed_cfg = yaml.safe_dump(cfg_obj, allow_unicode=True, sort_keys=False)
    scrubbed_db = json.dumps(db_obj, ensure_ascii=False, indent=2)
    scrubbed_failures = json.dumps(failures_obj, ensure_ascii=False, indent=2)
    scrubbed_logs = scrub_sensitive_text(
        "\n\n".join(log_chunks) if log_chunks else "(no logs yet)",
        extra_secrets=extra_secrets,
    )

    # Self-verify structured members remain parseable JSON/YAML before sealing archive
    json.loads(scrubbed_env)
    yaml.safe_load(scrubbed_cfg)
    json.loads(scrubbed_db)
    json.loads(scrubbed_failures)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("env_summary.json", scrubbed_env.encode("utf-8"))
        zf.writestr("config_redacted.yaml", scrubbed_cfg.encode("utf-8"))
        zf.writestr("db_summary.json", scrubbed_db.encode("utf-8"))
        zf.writestr("recent_failures.json", scrubbed_failures.encode("utf-8"))
        zf.writestr("recent_logs.txt", scrubbed_logs.encode("utf-8"))
        if runtime_log_text:
            zf.writestr("app_runtime.log", scrub_sensitive_text(runtime_log_text, extra_secrets=extra_secrets).encode("utf-8"))
    return buf.getvalue()


def export_diagnostics_zip(
    *,
    output_zip_path: Path,
    redacted_config: dict[str, Any],
    env_summary: dict[str, Any],
    db_summary: dict[str, Any],
    logs_dir: Path,
    failed_summary: dict[str, Any] | None = None,
    extra_secrets: list[str] | None = None,
    max_log_bytes: int = 128 * 1024,
) -> Path:
    """Build a scrubbed diagnostic .zip archive with zero plaintext secrets or OS usernames."""
    output_zip_path.parent.mkdir(parents=True, exist_ok=True)
    data = export_diagnostics_zip_bytes(
        redacted_config=redacted_config,
        env_summary=env_summary,
        db_summary=db_summary,
        logs_dir=logs_dir,
        failed_summary=failed_summary,
        extra_secrets=extra_secrets,
        max_log_bytes=max_log_bytes,
    )
    output_zip_path.write_bytes(data)
    return output_zip_path


_SENSITIVE_OPT_NORM_TOKENS = (
    "proxy",
    "apikey",
    "token",
    "secret",
    "password",
    "passwd",
    "pwd",
    "cookie",
    "sessionid",
    "sidtt",
    "uidtt",
    "authorization",
    "authheader",
    "credential",
    "cred",
    "privatekey",
    "accesskey",
    "bearer",
)
_PATH_OPTION_KEYS = frozenset({"media_archive_dir", "model_cache_dir", "local_media_path"})
_URL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")


def scrub_option_credentials_only(text: str) -> str:
    """Redact credentials/tokens/secrets in option strings WITHOUT OS-username substitution (H07)."""
    out = text or ""
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def _is_sensitive_option_key(key: Any) -> bool:
    norm_k = re.sub(r"[^a-z0-9]+", "", str(key).lower())
    return any(tok in norm_k for tok in _SENSITIVE_OPT_NORM_TOKENS)


def _is_safe_local_path_value(val: str) -> bool:
    stripped = val.strip()
    if not stripped or "\x00" in stripped:
        return False
    if _URL_SCHEME_RE.match(stripped):
        return False
    return True


def _sanitize_option_value(val: Any, key_lower: str = "") -> Any:
    if isinstance(val, dict):
        return sanitize_persisted_options(val)
    if isinstance(val, (list, tuple)):
        return [_sanitize_option_value(item) for item in val]
    if isinstance(val, str):
        if key_lower in _PATH_OPTION_KEYS and _is_safe_local_path_value(val):
            return val
        return scrub_option_credentials_only(val)
    return val


def sanitize_persisted_options(opts: dict[str, Any] | None) -> dict[str, Any]:
    """Strip sensitive/credential-bearing keys (normalized) and scrub credentials before persistence.

    Decoupled from diagnostic OS-username redaction so legitimate enum values like 'auto' are preserved (H07).
    """
    if not isinstance(opts, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in opts.items():
        if _is_sensitive_option_key(k):
            continue
        lk = str(k).lower()
        out[k] = _sanitize_option_value(v, lk)
    return out


def find_available_port(preferred_port: int, *, host: str = "127.0.0.1", max_tries: int = 30) -> int:
    """Return preferred_port if free, otherwise step upward until a free loopback port is found."""
    with bind_available_socket(preferred_port, host, max_tries) as sock:
        return sock.getsockname()[1]


def bind_available_socket(preferred_port, host="127.0.0.1", max_tries=30) -> socket.socket:
    base = int(preferred_port)
    last_error = None
    for port in range(base, min(base + max_tries, 65536)):
        if port < 0:
            continue
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
            sock.bind((host, port))
            return sock
        except OSError as exc:
            sock.close()
            last_error = exc
    raise RuntimeError(f"无法在 {host} 找到可用端口（起始 {base}）") from last_error


class SessionTokenManager:
    def __init__(self, clock=time.monotonic):
        self.session_token = secrets.token_urlsafe(32)
        self.wake_token = secrets.token_urlsafe(32)
        self._clock = clock
        self._lock = threading.Lock()
        self._ticket = None

    @staticmethod
    def _matches(value, expected):
        return isinstance(value, str) and value.isascii() and secrets.compare_digest(value, expected)

    def validate_session_token(self, value):
        return self._matches(value, self.session_token)

    def validate_wake_token(self, value):
        return self._matches(value, self.wake_token)

    def issue_boot_ticket(self) -> str:
        with self._lock:
            self._ticket = secrets.token_urlsafe(32)
            self._expires = self._clock() + 30
            return self._ticket

    def consume_boot_ticket(self, ticket) -> bool:
        with self._lock:
            if self._ticket is None or not self._matches(ticket, self._ticket):
                return False
            self._ticket = None
            return self._clock() < self._expires


def is_reparse_point(path: Path) -> bool:
    try:
        info = Path(path).lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def assert_no_reparse_point(path: Path, base_dir: Path | None = None) -> None:
    # resolve 会吞掉链接本身，须沿未经解析的路径逐层检查。
    target = Path(path).absolute()
    if ".." in target.parts or (base_dir is not None and not target.is_relative_to(Path(base_dir).absolute())):
        raise PathTraversalError("路径越界")
    for part in (*reversed(target.parents), target):
        if is_reparse_point(part):
            raise PathTraversalError(f"禁止重解析点或符号链接：{part}")


def _rotate_log_if_needed(log_path: Path, max_bytes: int = 2 * 1024 * 1024, backup_count: int = 3) -> None:
    try:
        if not log_path.is_file() or log_path.stat().st_size < max_bytes:
            return
        for idx in range(backup_count, 0, -1):
            src = log_path.with_name(f"{log_path.name}.{idx}" if idx > 1 else log_path.name)
            dst = log_path.with_name(f"{log_path.name}.{idx + 1}")
            if idx == backup_count:
                src.unlink(missing_ok=True)
            elif src.is_file():
                os.replace(src, dst)
        if log_path.is_file():
            os.replace(log_path, log_path.with_name(f"{log_path.name}.1"))
    except OSError:
        pass


class BootLogWriter:
    """Thread-safe, rotating, secret-scrubbing stream safe for pythonw.exe / no-console hosts."""

    def __init__(self, log_path: Path, *, max_bytes: int = 2 * 1024 * 1024, backup_count: int = 3) -> None:
        self.log_path = Path(log_path)
        self.max_bytes = int(max_bytes)
        self.backup_count = int(backup_count)
        self._lock = threading.Lock()
        self.encoding = "utf-8"
        self.write_failed: bool = False
        self.last_error: str = ""

    def isatty(self) -> bool:
        return False

    def writable(self) -> bool:
        return True

    def readable(self) -> bool:
        return False

    def write(self, data: str | bytes) -> int:
        if data is None:
            return 0
        text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else str(data)
        if not text:
            return 0
        clean = scrub_sensitive_text(text)
        with self._lock:
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                _rotate_log_if_needed(self.log_path, self.max_bytes, self.backup_count)
                with self.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(clean)
                self.write_failed = False
                self.last_error = ""
            except OSError as exc:
                self.write_failed = True
                self.last_error = str(exc)
        return len(text)

    def writelines(self, lines: Any) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        return None


_BOOT_WRITERS_LOCK = threading.Lock()
_SHARED_BOOT_WRITERS: dict[str, BootLogWriter] = {}


def get_shared_boot_log_writer(log_path: Path) -> BootLogWriter:
    """Return the process-shared BootLogWriter for a given log path (P3-4)."""
    p = Path(log_path)
    key = os.path.normcase(os.path.abspath(str(p)))
    with _BOOT_WRITERS_LOCK:
        writer = _SHARED_BOOT_WRITERS.get(key)
        if writer is None:
            writer = BootLogWriter(p)
            _SHARED_BOOT_WRITERS[key] = writer
        return writer


def append_boot_log(log_path: Path, component: str, message: str) -> None:
    """Append a timestamped, scrubbed diagnostic line to desktop_boot.log with rotation."""
    clean = scrub_sensitive_text(str(message or "")).rstrip("\r\n")
    stamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    writer = get_shared_boot_log_writer(log_path)
    writer.write(f"[{stamp}] [{component}] {clean}\n")


def configure_safe_stdio_and_boot_log(paths: Any, component: str) -> tuple[Path, BootLogWriter]:
    """Ensure desktop_boot.log is initialized and sys.stdout/sys.stderr are never None."""
    log_path = Path(paths.logs_dir) / "desktop_boot.log"
    writer = get_shared_boot_log_writer(log_path)
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        writer.write_failed = True
        writer.last_error = str(exc)
    redirect = os.environ.get("CF_REDIRECT_STDIO_TO_LOG") == "1"
    if redirect or sys.stdout is None:
        sys.stdout = writer  # type: ignore[assignment]
    if redirect or sys.stderr is None:
        sys.stderr = writer  # type: ignore[assignment]
    if not writer.write_failed:
        writer.write(
            f"[{datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')}] "
            f"[{component}] boot stdio ready pid={os.getpid()} redirect={redirect}\n"
        )
    return log_path, writer


def build_safe_uvicorn_log_config() -> dict[str, Any]:
    """Return a uvicorn logging dictConfig that never invokes sys.stderr.isatty()."""
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "default": {
                "format": "%(asctime)s %(levelname)s %(name)s: %(message)s",
            },
            "access": {
                "format": "%(asctime)s %(levelname)s access: %(message)s",
            },
        },
        "handlers": {
            "default": {
                "formatter": "default",
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stderr",
            },
            "access": {
                "formatter": "access",
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stdout",
            },
        },
        "loggers": {
            "uvicorn": {"handlers": ["default"], "level": "WARNING", "propagate": False},
            "uvicorn.error": {"level": "WARNING", "propagate": True},
            "uvicorn.access": {"handlers": ["access"], "level": "WARNING", "propagate": False},
        },
    }


_RUNTIME_HANDLER_ATTR = "_yb_runtime_file_handler"
_RUNTIME_LOG_LOCK = threading.Lock()


class ScrubbingLogFilter(logging.Filter):
    """Kept for backward compatibility; scrubbing happens post-format in ScrubbingFormatter."""

    def __init__(self, extra_secrets_provider: Callable[[], list[str]] | None = None) -> None:
        super().__init__()
        self._extra_secrets_provider = extra_secrets_provider

    def filter(self, record: logging.LogRecord) -> bool:
        return True


class ScrubbingFormatter(logging.Formatter):
    """Formatter scrubbing the entire rendered line (including tracebacks) without mutating LogRecord."""

    def __init__(
        self,
        fmt: str = "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt: str | None = "%Y-%m-%d %H:%M:%S",
        extra_secrets_provider: Callable[[], list[str]] | None = None,
    ) -> None:
        super().__init__(fmt=fmt, datefmt=datefmt)
        self._extra_secrets_provider = extra_secrets_provider

    def _get_secrets(self) -> tuple[list[str], bool]:
        if self._extra_secrets_provider is None:
            return [], True
        try:
            vals = self._extra_secrets_provider()
            return [str(v) for v in (vals or []) if v], True
        except Exception:
            return [], False

    def format(self, record: logging.LogRecord) -> str:
        secrets_list, ok = self._get_secrets()
        rendered = super().format(record)
        scrubbed = scrub_sensitive_text(rendered, extra_secrets=secrets_list)
        if not ok:
            return f"{scrubbed} [extra_secrets_unavailable]"
        return scrubbed


def close_runtime_file_logging() -> None:
    """Detach and close any managed app_runtime.log RotatingFileHandler on the root logger."""
    root = logging.getLogger()
    with _RUNTIME_LOG_LOCK:
        for h in list(root.handlers):
            if getattr(h, _RUNTIME_HANDLER_ATTR, False):
                root.removeHandler(h)
                try:
                    h.close()
                except Exception:
                    pass


def configure_runtime_file_logging(
    paths: Any,
    *,
    extra_secrets_provider: Callable[[], list[str]] | None = None,
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 3,
) -> Path:
    """Attach a scrubbed UTF-8 RotatingFileHandler at user_data/logs/app_runtime.log."""
    log_path = Path(paths.logs_dir) / "app_runtime.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    with _RUNTIME_LOG_LOCK:
        for h in list(root.handlers):
            if getattr(h, _RUNTIME_HANDLER_ATTR, False):
                root.removeHandler(h)
                try:
                    h.close()
                except Exception:
                    pass
        handler = RotatingFileHandler(
            str(log_path),
            maxBytes=int(max_bytes),
            backupCount=int(backup_count),
            encoding="utf-8",
            delay=True,
        )
        handler.setLevel(logging.INFO)
        handler.addFilter(ScrubbingLogFilter(extra_secrets_provider=extra_secrets_provider))
        handler.setFormatter(ScrubbingFormatter(extra_secrets_provider=extra_secrets_provider))
        setattr(handler, _RUNTIME_HANDLER_ATTR, True)
        root.addHandler(handler)
        if root.level == logging.NOTSET or root.level > logging.INFO:
            root.setLevel(logging.INFO)
    return log_path
