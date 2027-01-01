"""Whitelisted pywebview js_api bridge with origin guard, STA dialogs, and reparse-point checks."""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import subprocess
import sys
import threading
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse
from uuid import uuid4

from corpus_factory.adapters.youtube.browser_auth import (
    CookiesImportValidationError,
    import_verified_youtube_cookies_bytes,
    validate_youtube_cookies_bytes,
)
from corpus_factory.library import export_agent_knowledge_pack, export_markdown_to_docx_bytes
from corpus_factory.security import PathTraversalError, assert_no_reparse_point, scrub_sensitive_text

ALLOWED_DIR_PURPOSES = frozenset({"corpus_library", "media_archive", "model_cache"})
ALLOWED_REVEAL_KINDS = frozenset({"allowlist", "corpus_library", "media_archive"})
ALLOWED_LOCAL_MEDIA_EXTS = frozenset({
    ".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v",
    ".mp3", ".wav", ".m4a", ".flac", ".aac", ".ogg",
    ".md", ".txt", ".pdf",
})
_CTRL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def _is_loopback_host(hostname: str) -> bool:
    h = (hostname or "").strip().lower().strip("[]")
    if not h or h in ("localhost", "localhost.localdomain"):
        return True
    try:
        ip = ipaddress.ip_address(h)
        return ip.is_loopback or ip.is_unspecified
    except ValueError:
        return False


def validate_external_url(url: str) -> str:
    """Only allow non-loopback http/https URLs without control characters."""
    raw = str(url or "").strip()
    if not raw:
        raise ValueError("外部链接不能为空。")
    if _CTRL_CHAR_RE.search(raw):
        raise ValueError("外部链接包含非法控制字符。")
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"已拦截不安全的链接协议：{parsed.scheme or 'unknown'}")
    if not parsed.hostname or _is_loopback_host(parsed.hostname):
        raise ValueError("拒绝通过外部浏览器打开本机回环地址。")
    return raw


def _validate_netscape_cookies_text(raw_bytes: bytes) -> tuple[str, int]:
    """Validate Netscape cookies.txt via shared YouTube staged validator."""
    return validate_youtube_cookies_bytes(
        raw_bytes,
        require_youtube_domain=True,
        require_login_session=True,
    )


def _atomic_write_bytes(target: Path, data: bytes, *, pre_commit_check: Callable[[], None] | None = None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if pre_commit_check is not None:
            pre_commit_check()
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _sanitize_filename(name: str, default_name: str) -> str:
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(name or "").strip()).strip(". ")
    return clean or default_name


def _probe_fts5_enabled() -> bool:
    from corpus_factory.db import verify_fts5_available

    return verify_fts5_available()


class DesktopBridge:
    """Exposed as window.pywebview.api inside the trusted desktop WebView2 frame."""

    def __init__(
        self,
        *,
        app: Any,
        bound_port: int,
        webview2_version: str = "",
        job_isolation_mode: str = "job_object",
        get_current_url_fn: Callable[[], str] | None = None,
        allows_dialogs_fn: Callable[[], bool] | None = None,
        sta_call_fn: Callable[[Callable[[], Any]], Any] | None = None,
        dialog_handlers: dict[str, Callable[..., Any]] | None = None,
        on_ui_ready_fn: Callable[[dict[str, Any]], Any] | None = None,
        on_ui_boot_failed_fn: Callable[[str], Any] | None = None,
    ) -> None:
        self._app = app
        self._bound_port = int(bound_port)
        self._trusted_origin = f"http://127.0.0.1:{self._bound_port}"
        self._webview2_version = str(webview2_version or "")
        self._job_isolation_mode = str(job_isolation_mode or "job_object")
        self._get_current_url_fn = get_current_url_fn
        self._allows_dialogs_fn = allows_dialogs_fn or (lambda: True)
        self._sta_call_fn = sta_call_fn
        self._dialog_handlers = dict(dialog_handlers or {})
        self._on_ui_ready_fn = on_ui_ready_fn
        self._on_ui_boot_failed_fn = on_ui_boot_failed_fn
        self._allowlist_lock = threading.Lock()
        self._revealed_allowlist: dict[str, Path] = {}
        self._local_media_tokens: dict[str, Path] = {}
        self._fts5_enabled = _probe_fts5_enabled()

    def _origin_ok(self) -> bool:
        if self._get_current_url_fn is None:
            return True
        cur = str(self._get_current_url_fn() or "").strip()
        if not cur:
            return False
        parsed = urlparse(cur)
        origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
        return origin == self._trusted_origin

    def _assert_trusted(self, *, check_shutdown: bool = False) -> tuple[bool, str]:
        if not self._origin_ok():
            return False, "ORIGIN_BLOCKED"
        if check_shutdown and not self._allows_dialogs_fn():
            return False, "SHUTTING_DOWN"
        return True, ""

    def _run_on_sta(self, fn: Callable[[], Any]) -> Any:
        if self._sta_call_fn is not None:
            return self._sta_call_fn(fn)
        return fn()

    def get_capabilities(self) -> dict[str, Any]:
        ok, code = self._assert_trusted(check_shutdown=False)
        if not ok:
            return {"ok": False, "code": code}
        pm = getattr(self._app.state, "proc_manager", None)
        job_mode = str(getattr(pm, "job_object_mode", "") or ("degraded" if "degraded" in self._job_isolation_mode else "job_object"))
        iso_mode = str(getattr(pm, "job_isolation_mode", "") or self._job_isolation_mode)
        return {
            "ok": True,
            "desktop": True,
            "webview2_version": self._webview2_version,
            "tray": sys.platform == "win32",
            "native_dialogs": True,
            "platform": sys.platform,
            "job_object_mode": job_mode,
            "job_isolation_mode": iso_mode,
            "fts5_enabled": self._fts5_enabled,
        }

    def get_session_token(self) -> str:
        ok, _code = self._assert_trusted(check_shutdown=False)
        if not ok:
            return ""
        mgr = getattr(self._app.state, "session_token_manager", None)
        return str(mgr.session_token) if mgr is not None else ""

    def notify_ui_ready(self, detail: dict[str, Any] | None = None) -> dict[str, Any]:
        ok, code = self._assert_trusted(check_shutdown=False)
        if not ok:
            return {"ok": False, "code": code}
        if callable(self._on_ui_ready_fn):
            self._on_ui_ready_fn(dict(detail or {}))
        return {"ok": True}

    def notify_ui_boot_failed(self, reason: str = "") -> dict[str, Any]:
        ok, code = self._assert_trusted(check_shutdown=False)
        if not ok:
            return {"ok": False, "code": code}
        if callable(self._on_ui_boot_failed_fn):
            self._on_ui_boot_failed_fn(str(reason or "ui_boot_failed"))
        return {"ok": True}

    def pick_directory(self, purpose: str, initial_dir: str = "") -> dict[str, Any]:
        ok, code = self._assert_trusted(check_shutdown=True)
        if not ok:
            return {"ok": False, "code": code}
        clean_purpose = str(purpose or "").strip()
        if clean_purpose not in ALLOWED_DIR_PURPOSES:
            return {"ok": False, "code": "INVALID_PURPOSE", "error": "不支持的目录用途参数。"}

        custom = self._dialog_handlers.get("pick_directory")
        if callable(custom):
            selected = str(custom(clean_purpose, initial_dir) or "").strip()
        else:
            def _show() -> str:
                import System.Windows.Forms as WinForms  # type: ignore

                dlg = WinForms.FolderBrowserDialog()
                dlg.ShowNewFolderButton = True
                if initial_dir and Path(initial_dir).is_dir():
                    dlg.SelectedPath = str(Path(initial_dir).resolve())
                res = dlg.ShowDialog()
                return str(dlg.SelectedPath or "") if res == WinForms.DialogResult.OK else ""

            selected = str(self._run_on_sta(_show) or "").strip()

        if not selected:
            return {"ok": True, "cancelled": True, "path": ""}
        try:
            target = Path(selected)
            assert_no_reparse_point(target)
            return {"ok": True, "cancelled": False, "path": str(target.resolve())}
        except PathTraversalError as exc:
            return {"ok": False, "code": "REPARSE_POINT_BLOCKED", "error": str(exc)}

    def pick_youtube_cookies_file(self) -> dict[str, Any]:
        ok, code = self._assert_trusted(check_shutdown=True)
        if not ok:
            return {"ok": False, "code": code}

        custom = self._dialog_handlers.get("pick_file")
        if callable(custom):
            selected = str(custom("cookies") or "").strip()
        else:
            def _show() -> str:
                import System.Windows.Forms as WinForms  # type: ignore

                dlg = WinForms.OpenFileDialog()
                dlg.Filter = "Netscape cookies (*.txt)|*.txt|All files (*.*)|*.*"
                dlg.CheckFileExists = True
                dlg.Multiselect = False
                res = dlg.ShowDialog()
                return str(dlg.FileName or "") if res == WinForms.DialogResult.OK else ""

            selected = str(self._run_on_sta(_show) or "").strip()

        if not selected:
            return {"ok": True, "cancelled": True}

        try:
            cookie_path = Path(selected)
            assert_no_reparse_point(cookie_path)
            raw = cookie_path.read_bytes()
            auth = self._app.state.youtube_auth_store
            state, count = import_verified_youtube_cookies_bytes(raw, auth_store=auth)
            return {
                "ok": True,
                "cancelled": False,
                "has_cookies": True,
                "cookies_count": count,
                "cookie_health": state.get("cookie_health", "valid"),
                "platform_verification_state": state.get("platform_verification_state", "clear"),
                "verification_required": False,
            }
        except CookiesImportValidationError as exc:
            return {"cancelled": False, **exc.to_payload()}
        except PathTraversalError as exc:
            return {
                "ok": False,
                "cancelled": False,
                "error_code": "REPARSE_POINT_BLOCKED",
                "code": "REPARSE_POINT_BLOCKED",
                "error": scrub_sensitive_text(str(exc)),
                "error_en": "Blocked reparse point or symlink path.",
            }
        except (OSError, RuntimeError) as exc:
            return {
                "ok": False,
                "cancelled": False,
                "error_code": "COOKIES_IMPORT_FAILED",
                "code": "COOKIES_IMPORT_FAILED",
                "error": scrub_sensitive_text(str(exc)),
                "error_en": "Failed to read or save cookies.txt.",
            }

    def save_export_file(self, kind: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Prompt SaveFileDialog on STA BEFORE generating bytes (RFC G-2)."""
        ok, code = self._assert_trusted(check_shutdown=True)
        if not ok:
            return {"ok": False, "code": code}
        clean_kind = str(kind or "").strip()
        if clean_kind not in ("docx", "agent_pack", "diagnostics"):
            return {"ok": False, "code": "INVALID_EXPORT_KIND", "error": "不支持的导出类型。"}
        p = dict(params or {})
        cfg = self._app.state.config_store
        lib_dir = cfg.get_corpus_library_dir() if clean_kind in ("docx", "agent_pack") else None

        if clean_kind == "docx":
            rel_doc = str(p.get("doc") or "").strip()
            default_name = _sanitize_filename(
                f"{Path(rel_doc).stem}.docx" if rel_doc else "export.docx",
                "export.docx",
            )
            filter_str = "Word Document (*.docx)|*.docx"
        elif clean_kind == "diagnostics":
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            default_name = f"yb_distill_diagnostics_{stamp}.zip"
            filter_str = "ZIP (*.zip)|*.zip"
        else:
            domain = str(p.get("domain") or "").strip()
            scope = str(p.get("scope") or "topic").strip()
            tier = str(p.get("tier") or "full").strip()
            rel_doc = str(p.get("doc") or "").strip()
            base_label = Path(rel_doc).stem if (scope == "doc" and rel_doc) else (domain or "topic")
            default_name = _sanitize_filename(f"{base_label}_Agent_Knowledge_Pack_{tier}.md", "Agent_Knowledge_Pack.md")
            filter_str = "Markdown Knowledge Pack (*.md)|*.md"

        custom = self._dialog_handlers.get("save_file")
        if callable(custom):
            chosen = str(custom(clean_kind, default_name, filter_str) or "").strip()
        else:
            def _show() -> str:
                import System.Windows.Forms as WinForms  # type: ignore

                dlg = WinForms.SaveFileDialog()
                dlg.Filter = filter_str
                dlg.FileName = default_name
                dlg.OverwritePrompt = True
                dlg.AddExtension = True
                res = dlg.ShowDialog()
                return str(dlg.FileName or "") if res == WinForms.DialogResult.OK else ""

            chosen = str(self._run_on_sta(_show) or "").strip()

        if not chosen:
            return {"ok": True, "saved": False, "cancelled": True, "path": ""}

        try:
            target = Path(chosen)
            assert_no_reparse_point(target.parent)
            if target.exists():
                assert_no_reparse_point(target)

            if clean_kind == "docx":
                data, _fname = export_markdown_to_docx_bytes(
                    corpus_library_dir=lib_dir,
                    rel_md_path=str(p.get("doc") or "").strip(),
                )
            elif clean_kind == "diagnostics":
                builder = getattr(self._app.state, "build_diagnostics_zip_bytes", None)
                if not callable(builder):
                    raise RuntimeError("诊断包导出服务尚未就绪。")
                data = builder()
            else:
                domain = str(p.get("domain") or "").strip()
                dom_label = domain
                if domain:
                    dm = cfg.get_domain(domain)
                    if dm:
                        dom_label = str(dm.get("label") or domain)
                data, _fname = export_agent_knowledge_pack(
                    corpus_library_dir=lib_dir,
                    domain=domain,
                    domain_label=dom_label,
                    scope=str(p.get("scope") or "topic"),
                    tier=str(p.get("tier") or "full"),
                    rel_doc_path=str(p.get("doc") or "").strip(),
                )

            def _pre_commit_verify() -> None:
                if not self._allows_dialogs_fn():
                    raise RuntimeError("SHUTTING_DOWN")
                if not target.parent.is_dir():
                    raise FileNotFoundError(f"导出目标目录不存在或已失效：{target.parent}")
                assert_no_reparse_point(target.parent)
                if target.exists():
                    assert_no_reparse_point(target)

            _atomic_write_bytes(target, data, pre_commit_check=_pre_commit_verify)
            token = uuid4().hex
            with self._allowlist_lock:
                self._revealed_allowlist[token] = target.resolve()
            return {
                "ok": True,
                "saved": True,
                "cancelled": False,
                "path": str(target.resolve()),
                "filename": target.name,
                "allowlist_id": token,
                "bytes": len(data),
            }
        except RuntimeError as exc:
            if str(exc) == "SHUTTING_DOWN":
                return {"ok": False, "code": "SHUTTING_DOWN", "error": "应用正在退出，已取消导出写入。"}
            return {"ok": False, "code": "EXPORT_FAILED", "error": str(exc)}
        except (PathTraversalError, FileNotFoundError, ValueError, OSError) as exc:
            return {"ok": False, "code": "EXPORT_FAILED", "error": str(exc)}

    def reveal_in_explorer(self, target_kind: str, ref: str = "") -> dict[str, Any]:
        ok, code = self._assert_trusted(check_shutdown=False)
        if not ok:
            return {"ok": False, "code": code}
        kind = str(target_kind or "").strip()
        if kind not in ALLOWED_REVEAL_KINDS:
            return {"ok": False, "code": "INVALID_TARGET_KIND", "error": "不支持的目标类型。"}

        cfg = self._app.state.config_store
        try:
            if kind == "allowlist":
                with self._allowlist_lock:
                    target = self._revealed_allowlist.get(str(ref or "").strip())
                if target is None:
                    return {"ok": False, "code": "ALLOWLIST_NOT_FOUND", "error": "导出记录已失效。"}
                assert_no_reparse_point(target)
                base_dir = target.parent
            else:
                raw_base = cfg.get_corpus_library_dir_raw() if kind == "corpus_library" else cfg.get_media_archive_dir_raw()
                assert_no_reparse_point(raw_base)
                rel = str(ref or "").strip().replace("\\", "/")
                if rel:
                    segs = [seg for seg in rel.split("/") if seg]
                    if any(seg in (".", "..") for seg in segs):
                        return {"ok": False, "code": "PATH_OUT_OF_BOUNDS", "error": "路径越界被拒绝。"}
                    raw_target = raw_base / Path(*segs)
                    assert_no_reparse_point(raw_target, base_dir=raw_base)
                    target = raw_target
                else:
                    target = raw_base
                base_dir = raw_base

            resolved_base = Path(os.path.realpath(str(base_dir)))
            resolved_target = Path(os.path.realpath(str(target)))
            if not resolved_target.is_relative_to(resolved_base):
                return {"ok": False, "code": "PATH_OUT_OF_BOUNDS", "error": "路径越界被拒绝。"}
            if not resolved_target.exists():
                return {"ok": False, "code": "TARGET_NOT_FOUND", "error": f"目标路径不存在：{resolved_target}"}
        except PathTraversalError as exc:
            return {"ok": False, "code": "REPARSE_POINT_BLOCKED", "error": str(exc)}

        if os.environ.get("CF_NO_OS_OPEN") == "1" or os.environ.get("CF_NO_OS_OPEN_MEDIA") == "1":
            return {"ok": True, "opened": False, "path": str(resolved_target)}

        try:
            if sys.platform == "win32":
                if resolved_target.is_file():
                    subprocess.Popen(["explorer.exe", f"/select,{resolved_target}"])
                elif resolved_target.is_dir():
                    subprocess.Popen(["explorer.exe", str(resolved_target)])
                else:
                    return {"ok": False, "code": "TARGET_NOT_FOUND", "error": f"目标路径不存在：{resolved_target}"}
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-R" if resolved_target.is_file() else "", str(resolved_target)])
            else:
                subprocess.Popen(["xdg-open", str(resolved_target.parent if resolved_target.is_file() else resolved_target)])
            return {"ok": True, "opened": True, "path": str(resolved_target)}
        except OSError as exc:
            return {"ok": False, "code": "OPEN_FAILED", "error": str(exc)}

    def open_external_url(self, url: str) -> dict[str, Any]:
        ok, code = self._assert_trusted(check_shutdown=False)
        if not ok:
            return {"ok": False, "code": code}
        try:
            safe_url = validate_external_url(url)
        except ValueError as exc:
            logging.warning("拦截不安全外部链接：%s", exc)
            return {"ok": False, "code": "URL_BLOCKED", "error": str(exc)}
        if os.environ.get("CF_NO_OS_OPEN") == "1":
            return {"ok": True, "opened": False, "suppressed_by_env": True, "url": safe_url}
        try:
            opened = bool(webbrowser.open(safe_url))
            if not opened:
                return {
                    "ok": False,
                    "opened": False,
                    "url": safe_url,
                    "error_code": "OPEN_FAILED",
                    "code": "OPEN_FAILED",
                    "error": "无法打开默认浏览器，请点击「复制插件网址」手动打开。",
                    "error_en": "Could not open the default browser. Click 'Copy Extension URL' and open it manually.",
                }
            return {"ok": True, "opened": True, "url": safe_url}
        except Exception as exc:
            return {
                "ok": False,
                "opened": False,
                "error_code": "OPEN_FAILED",
                "code": "OPEN_FAILED",
                "error": scrub_sensitive_text(str(exc)),
                "error_en": "Could not open the default browser.",
            }

    def pick_local_media_files(self, options: dict[str, Any] | None = None) -> dict[str, Any]:
        """Extension slot 3 (RFC 3.7): multi-select local media files returning read-only session tokens."""
        ok, code = self._assert_trusted(check_shutdown=True)
        if not ok:
            return {"ok": False, "code": code}
        opts = dict(options or {})
        allowed_exts = {
            str(e).lower() if str(e).startswith(".") else f".{str(e).lower()}"
            for e in (opts.get("extensions") or ALLOWED_LOCAL_MEDIA_EXTS)
        } & ALLOWED_LOCAL_MEDIA_EXTS
        if not allowed_exts:
            allowed_exts = set(ALLOWED_LOCAL_MEDIA_EXTS)

        custom = self._dialog_handlers.get("pick_media_files")
        if callable(custom):
            selected_list = list(custom(sorted(allowed_exts)) or [])
        else:
            def _show() -> list[str]:
                import System.Windows.Forms as WinForms  # type: ignore

                dlg = WinForms.OpenFileDialog()
                patterns = ";".join(f"*{ext}" for ext in sorted(allowed_exts))
                dlg.Filter = f"Media & docs ({patterns})|{patterns}"
                dlg.Multiselect = True
                dlg.CheckFileExists = True
                res = dlg.ShowDialog()
                return [str(p) for p in dlg.FileNames] if res == WinForms.DialogResult.OK else []

            selected_list = list(self._run_on_sta(_show) or [])

        if not selected_list:
            return {"ok": True, "cancelled": True, "files": []}

        accepted: list[dict[str, Any]] = []
        rejected: list[dict[str, str]] = []
        for raw in selected_list:
            fp = Path(str(raw))
            try:
                if fp.suffix.lower() not in allowed_exts:
                    rejected.append({"name": fp.name, "reason": "EXTENSION_NOT_ALLOWED"})
                    continue
                assert_no_reparse_point(fp)
                if not fp.is_file():
                    rejected.append({"name": fp.name, "reason": "FILE_NOT_FOUND"})
                    continue
                tok = uuid4().hex
                resolved = fp.resolve()
                with self._allowlist_lock:
                    self._local_media_tokens[tok] = resolved
                accepted.append({"token": tok, "name": resolved.name, "size": resolved.stat().st_size})
            except (PathTraversalError, OSError) as exc:
                rejected.append({"name": fp.name, "reason": str(exc)})
        return {"ok": True, "cancelled": False, "files": accepted, "rejected": rejected}
