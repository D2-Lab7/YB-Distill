"""Douyin adapter: direct IPv4 networking (trust_env=False), nested-scroll discovery, and real captcha resume."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import ssl
import sys
import threading
import time
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import httpx
from PIL import Image

from corpus_factory.adapters.base import (
    observe_http,
    AuthCheckResult,
    DiscoveryResult,
    IncrementalStopTracker,
    ParsedTarget,
    PlatformAdapter,
    VerificationRequiredError,
    filter_works_by_range,
)
from corpus_factory.adapters.douyin.parser import (
    build_fallback_stream_groups,
    extract_douyin_item_id,
    extract_sec_uid_from_url,
    parse_aweme_item,
    parse_douyin_targets,
    parse_post_response,
)
from corpus_factory.adapters.douyin.scroller import BrowserProfileLock, DouyinScrollEngine
from corpus_factory.models import WorkMetadata

DOUYIN_HOME_URL = "https://www.douyin.com/"
DOUYIN_REFERER = "https://www.douyin.com/"
_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
)
_LOGIN_COOKIES = frozenset({"sessionid", "sessionid_ss", "sid_tt", "uid_tt"})

_CAPTCHA_SELECTORS = (
    "#captcha_container",
    ".captcha_verify_container",
    ".secsdk-captcha-drag-wrapper",
    "iframe[src*='captcha']",
    "iframe[src*='verify']",
    "div[class*='captcha_verify']",
)
_CAPTCHA_TEXT_MARKERS = (
    "请完成安全验证",
    "向右滑动",
    "拖动下方滑块",
    "安全验证",
    "验证中心",
)


def build_browser_launch_options(
    *,
    platform_name: str | None = None,
    is_root: bool | None = None,
    in_container: bool | None = None,
) -> dict[str, Any]:
    """Build Chromium/Edge launch options; never disable sandbox on Windows desktops."""
    plat = (platform_name if platform_name is not None else sys.platform).lower()
    base_args = [
        "--disable-blink-features=AutomationControlled",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-infobars",
    ]
    if plat.startswith("win"):
        return {
            "chromium_sandbox": True,
            "args": list(base_args),
            "ignore_default_args": ["--enable-automation", "--no-sandbox", "--disable-setuid-sandbox"],
        }

    eff_root = (hasattr(os, "geteuid") and os.geteuid() == 0) if is_root is None else bool(is_root)
    eff_container = (
        (Path("/.dockerenv").exists() or bool(os.environ.get("CONTAINER")))
        if in_container is None
        else bool(in_container)
    )
    if plat.startswith("linux") and (eff_root or eff_container):
        return {
            "chromium_sandbox": False,
            "args": [*base_args, "--no-sandbox", "--disable-setuid-sandbox"],
            "ignore_default_args": ["--enable-automation"],
        }

    return {
        "chromium_sandbox": True,
        "args": list(base_args),
        "ignore_default_args": ["--enable-automation", "--no-sandbox", "--disable-setuid-sandbox"],
    }


@dataclass
class HttpSessionSnapshot:
    user_agent: str = _DEFAULT_UA
    referer: str = DOUYIN_REFERER
    cookies: list[dict[str, Any]] = field(default_factory=list)


class _ProfileSharedState:
    def __init__(self) -> None:
        self.profile_lock = BrowserProfileLock()
        self.state_lock = threading.Lock()
        self.verification_active = False
        self.verification_reason = ""
        self.verify_thread: threading.Thread | None = None
        self.verify_stop_event = threading.Event()
        self.http_session = HttpSessionSnapshot()


_PROFILE_STATES_GUARD = threading.Lock()
_PROFILE_STATES: dict[str, _ProfileSharedState] = {}


def _get_profile_state(profile_dir: Path) -> _ProfileSharedState:
    key = str(profile_dir.resolve()).lower()
    with _PROFILE_STATES_GUARD:
        st = _PROFILE_STATES.get(key)
        if st is None:
            st = _ProfileSharedState()
            _PROFILE_STATES[key] = st
        return st


def build_douyin_direct_client(
    *,
    cookies: dict[str, str] | list[dict[str, Any]] | None = None,
    user_agent: str = "",
    referer: str = DOUYIN_REFERER,
    transport: httpx.BaseTransport | None = None,
) -> httpx.Client:
    """Force direct IPv4 connections bypassing ALL system/env/YouTube/LLM proxies."""
    eff_transport = transport or httpx.HTTPTransport(local_address="0.0.0.0", retries=0)
    headers = {
        "Referer": referer or DOUYIN_REFERER,
        "User-Agent": user_agent or _DEFAULT_UA,
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    jar = httpx.Cookies()
    if isinstance(cookies, dict):
        for k, v in cookies.items():
            if k and v is not None:
                jar.set(str(k), str(v))
    elif isinstance(cookies, list):
        for c in cookies:
            if isinstance(c, dict) and c.get("name") and c.get("value") is not None:
                try:
                    jar.set(
                        str(c["name"]),
                        str(c["value"]),
                        domain=str(c.get("domain") or ""),
                        path=str(c.get("path") or "/"),
                    )
                except Exception:
                    continue
    return httpx.Client(
        headers=headers,
        cookies=jar,
        transport=eff_transport,
        trust_env=False,
        follow_redirects=True,
        timeout=httpx.Timeout(connect=10.0, read=10.0, write=20.0, pool=15.0),
    )


def _has_valid_video_container_header(head_bytes: bytes) -> bool:
    if len(head_bytes) < 12:
        return False
    if b"ftyp" in head_bytes[:32] or b"moov" in head_bytes[:32] or b"mdat" in head_bytes[:32]:
        return True
    if head_bytes[:4] == b"\x1a\x45\xdf\xa3":
        return True
    if head_bytes[:3] == b"FLV":
        return True
    if head_bytes[:4] == b"RIFF" and b"AVI" in head_bytes[:16]:
        return True
    if head_bytes[0] == 0x47 and (len(head_bytes) < 189 or head_bytes[188] == 0x47):
        return True
    return False


def _looks_like_html(content_type: str, head_bytes: bytes) -> bool:
    ct = (content_type or "").lower()
    if "text/html" in ct or "application/xhtml" in ct:
        return True
    sample = head_bytes[:512].lstrip().lower()
    return (
        sample.startswith(b"<!doctype html")
        or sample.startswith(b"<html")
        or sample.startswith(b"<head")
        or b"<title>" in sample
        or (b"captcha" in sample and b"<script" in sample)
    )


def _guess_image_ext(url: str, content_type: str) -> str:
    ct = (content_type or "").lower()
    if "png" in ct:
        return ".png"
    if "webp" in ct:
        return ".webp"
    if "jpeg" in ct or "jpg" in ct:
        return ".jpg"
    path = urlparse(url).path.lower()
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        if path.endswith(ext):
            return ".jpg" if ext == ".jpeg" else ext
    return ".jpg"


def _build_cdn_attempt_plan(candidate_urls: list[str], max_attempts: int = 3) -> list[str]:
    valid = [u.strip() for u in candidate_urls if u and u.strip().startswith(("http://", "https://"))]
    if not valid:
        return []
    if len(valid) == 1:
        return [valid[0]] * max(1, max_attempts)
    chosen: list[str] = []
    seen_hosts: set[str] = set()
    leftovers: list[str] = []
    for u in valid:
        host = urlparse(u).netloc.lower()
        if host not in seen_hosts:
            seen_hosts.add(host)
            chosen.append(u)
        else:
            leftovers.append(u)
    ordered = chosen + leftovers
    return [ordered[i % len(ordered)] for i in range(max(1, max_attempts))]


def _validate_image_file(path: Path) -> None:
    with Image.open(path) as im:
        im.verify()
    with Image.open(path) as im2:
        im2.load()
        if im2.size[0] <= 0 or im2.size[1] <= 0:
            raise ValueError("图片尺寸非法")


class RefreshIdentityError(ValueError):
    status_code = 409
    code = "DY_REFRESH_IDENTITY_MISMATCH"


class DouyinAdapter(PlatformAdapter):
    """Douyin platform adapter with isolated Edge profile, nested scroller, multi-CDN failover, and captcha resume."""

    platform_name = "douyin"
    implemented = True

    def __init__(
        self,
        profile_dir: Path,
        *,
        resolver: Callable[[str], WorkMetadata] | None = None,
        transport: Any = None,
        http_transport: httpx.BaseTransport | None = None,
        channels: list[str] | None = None,
    ) -> None:
        self.profile_dir = profile_dir
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._resolver = resolver
        self._transport = transport
        self._http_transport = http_transport
        self.channels = channels or ["msedge", "chrome"]
        self._shared = _get_profile_state(profile_dir)

    def can_handle(self, raw_input: str) -> bool:
        low = (raw_input or "").lower()
        return "douyin.com" in low or "iesdouyin.com" in low

    def parse_target(self, raw_input: str) -> ParsedTarget:
        return parse_douyin_targets(raw_input)[0]

    def parse_multiple_targets(self, raw_input: str) -> list[ParsedTarget]:
        return parse_douyin_targets(raw_input)

    def create_http_client(
        self,
        *,
        cookies: dict[str, str] | list[dict[str, Any]] | None = None,
    ) -> httpx.Client:
        with self._shared.state_lock:
            snap = self._shared.http_session
        eff_cookies = cookies if cookies is not None else snap.cookies
        return build_douyin_direct_client(
            cookies=eff_cookies,
            user_agent=snap.user_agent,
            referer=snap.referer,
            transport=self._http_transport,
        )

    def _launch_persistent_context(self, playwright: Any) -> tuple[Any, str]:
        launch_opts = build_browser_launch_options()
        errors = []
        for channel in self.channels:
            try:
                ctx = playwright.chromium.launch_persistent_context(
                    user_data_dir=str(self.profile_dir),
                    channel=channel,
                    headless=False,
                    chromium_sandbox=launch_opts["chromium_sandbox"],
                    args=launch_opts["args"],
                    ignore_default_args=launch_opts["ignore_default_args"],
                    viewport={"width": 1280, "height": 860},
                    locale="zh-CN",
                )
                ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', { get: () => undefined });")
                return ctx, channel
            except Exception as exc:
                last_err = exc
        raise RuntimeError(f"无法启动本机 Edge/Chrome 隔离浏览器（尝试 {self.channels}）：{last_err}")

    @staticmethod
    def _inspect_login_on_context(context: Any, page: Any) -> tuple[bool, str]:
        cookies = context.cookies([DOUYIN_HOME_URL])
        present = {c.get("name", "") for c in cookies if c.get("value")}
        has_auth = bool(present & _LOGIN_COOKIES)
        if not has_auth:
            return False, ""
        try:
            probe = page.evaluate(
                """async () => {
                    try {
                        const r = await fetch('/aweme/v1/web/user/profile/self/?device_platform=webapp&aid=6383', {credentials: 'include'});
                        if (!r.ok) return { ok: false, status: r.status };
                        const j = await r.json();
                        const user = j && j.user ? j.user : null;
                        return {
                            ok: Boolean(user && (user.uid || user.sec_uid || user.nickname)),
                            nickname: user && user.nickname ? String(user.nickname) : '',
                            status_code: j ? j.status_code : -1
                        };
                    } catch (_) {
                        return { ok: null };
                    }
                }"""
            )
            if isinstance(probe, dict):
                if probe.get("ok") is True:
                    return True, str(probe.get("nickname") or "")
                if probe.get("ok") is False and probe.get("status_code") not in (None, -1, 0):
                    return False, ""
        except Exception:
            pass
        return has_auth, ""

    @staticmethod
    def _detect_captcha_on_page(page: Any) -> str | None:
        try:
            url = (page.url or "").lower()
            if "verifycenter" in url or "captcha" in url or ("verify" in url and "douyin" in url):
                return "页面跳转至抖音安全验证中心，请在浏览器窗口中手动完成滑块/验证。"
            for selector in _CAPTCHA_SELECTORS:
                loc = page.locator(selector)
                if loc.count() > 0:
                    try:
                        if loc.first.is_visible():
                            return "检测到抖音滑块/人机验证码弹窗，请在浏览器窗口中手动完成验证。"
                    except Exception:
                        continue
            snippet = page.evaluate(
                "() => (document.body && document.body.innerText ? document.body.innerText.slice(0, 1200) : '')"
            )
            if isinstance(snippet, str):
                for marker in _CAPTCHA_TEXT_MARKERS:
                    if marker in snippet:
                        return f"页面触发风控验证（检测到「{marker}」），请在浏览器中手动完成验证。"
        except Exception:
            return None
        return None

    def _cookie_db_paths(self) -> list[Path]:
        return [
            self.profile_dir / "Default" / "Network" / "Cookies",
            self.profile_dir / "Cookies",
        ]

    @staticmethod
    def _has_login_cookie_in_sqlite(cookie_db: Path) -> bool:
        """Check only existence of Douyin auth cookie names in read-only mode (never reads values)."""
        if not cookie_db.is_file() or cookie_db.stat().st_size == 0:
            return False
        uri = f"{cookie_db.resolve().as_uri()}?mode=ro&immutable=1"
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=1.5)
            cur = conn.execute(
                "SELECT 1 FROM cookies "
                "WHERE host_key LIKE '%douyin.com%' "
                "AND name IN ('sessionid', 'sessionid_ss', 'sid_tt', 'uid_tt') "
                "LIMIT 1"
            )
            return cur.fetchone() is not None
        except (sqlite3.Error, OSError, ValueError):
            return False
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    def _has_in_memory_login_cookie(self) -> bool:
        with self._shared.state_lock:
            cookies = list(self._shared.http_session.cookies or [])
        for c in cookies:
            name = str(c.get("name") or "")
            domain = str(c.get("domain") or "").lower()
            if name in _LOGIN_COOKIES and ("douyin.com" in domain or not domain):
                return True
        return False

    def check_auth(self) -> AuthCheckResult:
        if self._has_in_memory_login_cookie():
            return AuthCheckResult(
                status="logged_in",
                account_label="douyin_local_profile",
                message="已检测到抖音登录会话（不读取 Cookie 明文）。",
            )
        cookie_dbs = [p for p in self._cookie_db_paths() if p.is_file()]
        if not cookie_dbs:
            return AuthCheckResult(
                status="not_logged_in",
                message="尚未登录抖音（单条视频可直接抓；批量抓主页建议点「扫码登录抖音」）。",
            )
        for db_path in cookie_dbs:
            if self._has_login_cookie_in_sqlite(db_path):
                return AuthCheckResult(
                    status="logged_in",
                    account_label="douyin_local_profile",
                    message="已检测到本地抖音登录态（仅校验关键凭证名存在，不读取明文）。",
                )
        return AuthCheckResult(
            status="not_logged_in",
            message="本地浏览器仅有访客状态，尚未扫码登录抖音（单条可直接抓；抓主页建议扫码）。",
        )

    def start_manual_verification(self, *, target_url: str = DOUYIN_HOME_URL) -> dict[str, Any]:
        """Launch headed Edge/Chrome against user_data/.local_profile/douyin for manual slider/QR completion."""
        self.stop_manual_verification(wait_timeout=4.0)
        try:
            self._shared.profile_lock.acquire("login")
        except RuntimeError as exc:
            return {
                "started": False,
                "platform": "douyin",
                "profile_isolated": True,
                "message": str(exc),
            }

        eff_url = (target_url or DOUYIN_HOME_URL).strip() or DOUYIN_HOME_URL
        self._shared.verify_stop_event.clear()
        reason = "如页面出现滑块或登录弹窗，请完成操作后再点继续（或刷新登录状态）。"
        with self._shared.state_lock:
            self._shared.verification_active = True
            self._shared.verification_reason = reason

        def _worker() -> None:
            try:
                from playwright.sync_api import sync_playwright

                with sync_playwright() as p:
                    ctx, _ch = self._launch_persistent_context(p)
                    try:
                        page = ctx.pages[0] if ctx.pages else ctx.new_page()
                        page.goto(eff_url, wait_until="domcontentloaded", timeout=35000)
                        deadline = time.monotonic() + 300.0
                        last_cookie_sync = 0.0
                        while time.monotonic() < deadline and not self._shared.verify_stop_event.is_set():
                            if page.is_closed():
                                break
                            now = time.monotonic()
                            if now - last_cookie_sync >= 2.0:
                                last_cookie_sync = now
                                try:
                                    snap_cookies = ctx.cookies([DOUYIN_HOME_URL])
                                    if snap_cookies:
                                        with self._shared.state_lock:
                                            self._shared.http_session.cookies = snap_cookies
                                except Exception:
                                    pass
                            self._shared.verify_stop_event.wait(1.0)
                        try:
                            final_cookies = ctx.cookies([DOUYIN_HOME_URL])
                            if final_cookies:
                                with self._shared.state_lock:
                                    self._shared.http_session.cookies = final_cookies
                        except Exception:
                            pass
                    finally:
                        ctx.close()
            except Exception as exc:
                with self._shared.state_lock:
                    self._shared.verification_reason = f"拉起人工验证浏览器失败：{exc}"
            finally:
                with self._shared.state_lock:
                    self._shared.verification_active = False
                self._shared.profile_lock.release("login")

        t = threading.Thread(target=_worker, name="douyin-manual-verify", daemon=True)
        with self._shared.state_lock:
            self._shared.verify_thread = t
        t.start()
        return {
            "started": True,
            "platform": "douyin",
            "profile_isolated": True,
            "target_url": eff_url,
            "message": reason,
        }

    def stop_manual_verification(self, *, wait_timeout: float = 8.0) -> bool:
        """Close active manual verification browser cleanly and return True iff thread exited."""
        self._shared.verify_stop_event.set()
        with self._shared.state_lock:
            t = self._shared.verify_thread
        if t is not None and t.is_alive():
            t.join(timeout=wait_timeout)
            if t.is_alive():
                return False
        with self._shared.state_lock:
            if self._shared.verify_thread is t:
                self._shared.verify_thread = None
        return True

    def _run_discover_with_transport(
        self,
        creator_url: str,
        *,
        domain: str,
        creator_slug: str,
        tracker: IncrementalStopTracker,
        is_completed_fn: Callable[[str], bool],
        stop_event: threading.Event | None = None,
        start_page_index: int = 0,
        seed_works: list[WorkMetadata] | None = None,
    ) -> DiscoveryResult:
        collected: list[WorkMetadata] = list(seed_works or [])
        seen_ids: set[str] = {w.item_id for w in collected}
        completed_seen_ids: set[str] = set()
        last_has_more = False
        next_page_idx = start_page_index

        def _attach_partial(exc: BaseException, page_idx: int) -> None:
            filtered_p = filter_works_by_range(
                collected,
                since_date_yyyymmdd=tracker.since_date_yyyymmdd,
                max_items=tracker.max_items,
                skip_completed_ids=completed_seen_ids,
            )
            existing_p = list(getattr(exc, "partial_works", None) or [])
            by_id: dict[str, WorkMetadata] = {w.item_id: w for w in filtered_p if w.item_id}
            order = [w.item_id for w in filtered_p if w.item_id]
            for ew in existing_p:
                if ew.item_id and ew.item_id not in by_id:
                    order.append(ew.item_id)
                if ew.item_id:
                    by_id[ew.item_id] = ew
            merged_p = [by_id[i] for i in order]
            cur = dict(getattr(exc, "cursor", None) or {})
            cur.setdefault("creator_url", creator_url)
            cur["resume_page_index"] = int(cur.get("resume_page_index") if cur.get("resume_page_index") is not None else page_idx)
            cur["discovery_complete"] = False
            exc.partial_works = merged_p  # type: ignore[attr-defined]
            exc.cursor = cur  # type: ignore[attr-defined]

        try:
            pages_iter = self._transport.fetch_creator_pages(creator_url, domain=domain, creator_slug=creator_slug)
            for page_idx, page_payload in enumerate(pages_iter):
                if page_idx < start_page_index:
                    continue
                next_page_idx = page_idx
                if stop_event is not None and stop_event.is_set():
                    raise InterruptedError("任务已被用户急停。")
                if isinstance(page_payload, dict) and page_payload.get("captcha"):
                    reason = str(page_payload.get("reason") or "检测到滑块验证，已保留扫描断点。")
                    raise VerificationRequiredError(reason)
                works, has_more, status_code = parse_post_response(
                    page_payload,
                    creator_slug=creator_slug,
                    domain=domain,
                )
                last_has_more = bool(has_more)
                if status_code != 0 and not works:
                    raise VerificationRequiredError(
                        f"抖音作品列表接口返回异常 status_code={status_code}，需人工完成验证后继续。"
                    )
                for w in works:
                    if stop_event is not None and stop_event.is_set():
                        raise InterruptedError("任务已被用户急停。")
                    if w.item_id in seen_ids:
                        continue
                    seen_ids.add(w.item_id)
                    collected.append(w)
                    done_flag = bool(is_completed_fn(w.item_id))
                    if done_flag:
                        completed_seen_ids.add(w.item_id)
                    if tracker.observe(w, already_completed=done_flag):
                        break
                # H3-03: Advance next_page_idx ONLY after the entire current page has been consumed!
                next_page_idx = page_idx + 1
                if tracker.stopped_early or not has_more:
                    break
        except Exception as exc:
            _attach_partial(exc, next_page_idx)
            raise

        filtered = filter_works_by_range(
            collected,
            since_date_yyyymmdd=tracker.since_date_yyyymmdd,
            max_items=tracker.max_items,
            skip_completed_ids=completed_seen_ids,
        )
        incomplete = bool(last_has_more and not tracker.stopped_early)
        return DiscoveryResult(
            works=filtered,
            stopped_early=tracker.stopped_early,
            stop_reason=("incomplete_has_more" if incomplete else (tracker.stop_reason or "completed")),
            stop_message=(
                f"扫描未完全到达底部（incomplete_has_more，仍有 has_more=true，已保留 {len(filtered)} 条断点）。"
                if incomplete
                else (tracker.stop_message or f"扫描完成，有效入窗 {len(filtered)} 条。")
            ),
            kept_top_count=tracker.kept_top_count,
            skipped_completed=tracker.skipped_completed,
            extra={
                "resolved_sec_uid": extract_sec_uid_from_url(creator_url),
                "discovery_complete": not incomplete,
                "resume_page_index": next_page_idx,
            },
        )

    def discover_works(
        self,
        creator_url: str,
        *,
        domain: str,
        creator_slug: str,
        tracker: IncrementalStopTracker,
        is_completed_fn: Callable[[str], bool],
        stop_event: threading.Event | None = None,
        start_page_index: int = 0,
        seed_works: list[WorkMetadata] | None = None,
    ) -> DiscoveryResult:
        target = self.parse_target(creator_url)
        if target.target_kind != "creator":
            single = self.resolve_single(target.canonical_url, domain=domain, creator_slug=creator_slug)
            return DiscoveryResult(works=[single], stop_reason="single", stop_message="单条作品已解析。")

        if self._transport is not None and hasattr(self._transport, "fetch_creator_pages"):
            return self._run_discover_with_transport(
                target.canonical_url,
                domain=domain,
                creator_slug=creator_slug,
                tracker=tracker,
                is_completed_fn=is_completed_fn,
                stop_event=stop_event,
                start_page_index=start_page_index,
                seed_works=seed_works,
            )

        from playwright.sync_api import sync_playwright

        eff_stop = stop_event or threading.Event()
        self._shared.profile_lock.acquire("harvest")
        try:
            # H05: Unify seed_works merge with transport branch so resumed browser scans keep prior works!
            collected: list[WorkMetadata] = list(seed_works or [])
            seen_ids: set[str] = {w.item_id for w in collected}
            completed_seen_ids: set[str] = set()
            state_box: dict[str, Any] = {
                "has_more": True,
                "post_responses": 0,
                "resolved_nickname": "",
                "captcha_from_api": "",
                "should_early_stop": False,
            }

            with sync_playwright() as pw:
                ctx, _channel = self._launch_persistent_context(pw)
                try:
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()

                    def _on_response(response: Any) -> None:
                        url = response.url or ""
                        if "/aweme/v1/web/user/profile/other/" in url:
                            try:
                                data = response.json()
                                user = data.get("user") if isinstance(data, dict) else None
                                if isinstance(user, dict) and user.get("nickname"):
                                    state_box["resolved_nickname"] = str(user["nickname"]).strip()
                            except Exception:
                                pass
                            return
                        if "/aweme/v1/web/aweme/post/" not in url:
                            return
                        try:
                            payload = json.loads(response.text())
                        except Exception:
                            return
                        works, has_more, status_code = parse_post_response(
                            payload,
                            creator_slug=creator_slug,
                            domain=domain,
                        )
                        state_box["post_responses"] += 1
                        state_box["has_more"] = has_more
                        if status_code != 0 and not works:
                            state_box["captcha_from_api"] = (
                                f"抖音作品列表接口返回异常 status_code={status_code}，可能触发风控验证。"
                            )
                            return
                        for w in works:
                            if w.item_id in seen_ids:
                                continue
                            seen_ids.add(w.item_id)
                            collected.append(w)
                            done_flag = bool(is_completed_fn(w.item_id))
                            if done_flag:
                                completed_seen_ids.add(w.item_id)
                            if tracker.observe(w, already_completed=done_flag):
                                state_box["should_early_stop"] = True
                                break

                    page.on("response", _on_response)
                    page.goto(target.canonical_url, wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(2500)

                    logged_in, _nick = self._inspect_login_on_context(ctx, page)
                    if eff_stop.is_set():
                        raise InterruptedError("任务已被用户停止。")
                    if not logged_in:
                        partial_login = filter_works_by_range(
                            collected,
                            since_date_yyyymmdd=tracker.since_date_yyyymmdd,
                            max_items=tracker.max_items,
                        )
                        raise VerificationRequiredError(
                            "抖音登录态无效或已过期，请点击「打开人工验证窗口」扫码登录后点击「继续任务」。",
                            partial_works=partial_login,
                            cursor={
                                "creator_url": target.canonical_url,
                                "scrolled_count": len(collected),
                                "discovery_complete": False,
                            },
                        )

                    scroller = DouyinScrollEngine()
                    scroller.wait_for_initial_feed_ready(page, state_box, eff_stop, max_wait_sec=5.0)
                    scroller.detect_container(page, force=True)

                    stagnant_rounds = 0
                    load_more_tried_h = -1.0
                    incomplete_reason = ""
                    max_scroll_rounds = 200
                    for step_idx in range(max_scroll_rounds):
                        if eff_stop.is_set():
                            err = InterruptedError("任务已被用户急停。")
                            err.partial_works = filter_works_by_range(  # type: ignore[attr-defined]
                                collected,
                                since_date_yyyymmdd=tracker.since_date_yyyymmdd,
                                max_items=tracker.max_items,
                            )
                            err.cursor = {  # type: ignore[attr-defined]
                                "creator_url": target.canonical_url,
                                "scrolled_count": len(collected),
                                "discovery_complete": False,
                            }
                            raise err
                        cap_reason = state_box["captcha_from_api"] or self._detect_captcha_on_page(page)
                        if cap_reason:
                            partial = filter_works_by_range(
                                collected,
                                since_date_yyyymmdd=tracker.since_date_yyyymmdd,
                                max_items=tracker.max_items,
                            )
                            raise VerificationRequiredError(
                                f"{cap_reason} 请完成验证后点击「继续任务」。",
                                partial_works=partial,
                                cursor={
                                    "creator_url": target.canonical_url,
                                    "scrolled_count": len(collected),
                                    "discovery_complete": False,
                                },
                            )
                        if state_box["should_early_stop"]:
                            break
                        if state_box["post_responses"] > 0 and not state_box["has_more"]:
                            break

                        prev_n = len(collected)
                        outcome = scroller.scroll_round(page, state_box, eff_stop)
                        if outcome.moved or len(collected) > prev_n:
                            stagnant_rounds = 0
                            continue
                        stagnant_rounds += 1
                        if stagnant_rounds >= 6:
                            if abs(outcome.scroll_height - load_more_tried_h) > 20.0:
                                clicked = scroller.try_click_load_more(page)
                                if clicked:
                                    load_more_tried_h = outcome.scroll_height
                                    page.wait_for_timeout(1800)
                                    if len(collected) > prev_n:
                                        stagnant_rounds = 0
                                        continue
                            if state_box["has_more"]:
                                incomplete_reason = "incomplete_stall"
                            break
                    else:
                        if state_box["has_more"] and not state_box["should_early_stop"]:
                            incomplete_reason = "incomplete_max_rounds"

                    if not collected:
                        raise RuntimeError(
                            f"未拦截到创作者主页 {target.canonical_url} 的作品列表数据，请确认主页链接有效且账号未被限流。"
                        )

                    ua = str(page.evaluate("() => navigator.userAgent") or _DEFAULT_UA)
                    cookies = ctx.cookies()
                    with self._shared.state_lock:
                        self._shared.http_session = HttpSessionSnapshot(user_agent=ua, referer=DOUYIN_REFERER, cookies=cookies)

                    filtered = filter_works_by_range(
                        collected,
                        since_date_yyyymmdd=tracker.since_date_yyyymmdd,
                        max_items=tracker.max_items,
                        skip_completed_ids=completed_seen_ids,
                    )
                    is_complete = not bool(incomplete_reason)
                    return DiscoveryResult(
                        works=filtered,
                        stopped_early=tracker.stopped_early,
                        stop_reason=incomplete_reason or tracker.stop_reason or "completed",
                        stop_message=(
                            f"扫描未完全到达底部（{incomplete_reason}，仍有 has_more=true，已保留 {len(filtered)} 条断点）。"
                            if not is_complete
                            else (tracker.stop_message or f"整号扫描完成，有效入窗 {len(filtered)} 条。")
                        ),
                        kept_top_count=tracker.kept_top_count,
                        skipped_completed=tracker.skipped_completed,
                        extra={
                            "resolved_sec_uid": extract_sec_uid_from_url(page.url or target.canonical_url),
                            "resolved_nickname": state_box["resolved_nickname"],
                            "discovery_complete": is_complete,
                        },
                    )
                finally:
                    ctx.close()
        finally:
            self._shared.profile_lock.release("harvest")

    def resolve_single(
        self,
        canonical_url: str,
        *,
        domain: str = "",
        creator_slug: str = "_singles",
        stop_event: threading.Event | None = None,
    ) -> WorkMetadata:
        target = self.parse_target(canonical_url)
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("任务已被用户停止。")

        def _assert_identity(res: WorkMetadata, expected_id: str) -> WorkMetadata:
            if res.platform != "douyin":
                raise RefreshIdentityError(
                    f"Fail-Loud：抖音解析返回平台不一致（expected=douyin, actual={res.platform}）。"
                )
            exp = str(expected_id or "").strip()
            act = str(res.item_id or "").strip()
            if exp and act != exp:
                raise RefreshIdentityError(
                    f"Fail-Loud：抖音详情响应作品 ID 与目标不一致（expected={exp}, actual={act}）。"
                )
            return res

        if self._resolver is not None:
            resolved = _assert_identity(self._resolver(target.canonical_url), target.item_id)
            if target.item_id or not resolved.canonical_url:
                resolved.canonical_url = target.canonical_url
            if domain:
                resolved.domain = domain
            if creator_slug:
                resolved.creator_slug = creator_slug
            return resolved

        if self._transport is not None and hasattr(self._transport, "resolve_single"):
            resolved = _assert_identity(
                self._transport.resolve_single(target.canonical_url, domain=domain, creator_slug=creator_slug),
                target.item_id,
            )
            if target.item_id or not resolved.canonical_url:
                resolved.canonical_url = target.canonical_url
            if domain:
                resolved.domain = domain
            if creator_slug:
                resolved.creator_slug = creator_slug
            return resolved

        from playwright.sync_api import sync_playwright

        self._shared.profile_lock.acquire("harvest")
        try:
            with sync_playwright() as pw:
                ctx, _ch = self._launch_persistent_context(pw)
                try:
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    box: dict[str, Any] = {"candidates": [], "target_id": target.item_id}

                    def _on_detail(response: Any) -> None:
                        url = response.url or ""
                        if "/aweme/v1/web/aweme/detail/" not in url and "/aweme/v1/web/aweme/post/" not in url:
                            return
                        try:
                            payload = json.loads(response.text())
                        except Exception:
                            return
                        if not isinstance(payload, dict):
                            return
                        if "/aweme/v1/web/aweme/detail/" in url and isinstance(payload.get("aweme_detail"), dict):
                            parsed = parse_aweme_item(payload["aweme_detail"], creator_slug=creator_slug, domain=domain)
                            if parsed is not None:
                                box["candidates"].append(parsed)
                        elif "/aweme/v1/web/aweme/post/" in url and box["target_id"]:
                            for item in payload.get("aweme_list") or []:
                                if isinstance(item, dict) and str(item.get("aweme_id") or "") == box["target_id"]:
                                    parsed = parse_aweme_item(item, creator_slug=creator_slug, domain=domain)
                                    if parsed is not None:
                                        box["candidates"].append(parsed)
                                        break

                    page.on("response", _on_detail)
                    nav_url = target.canonical_url if target.item_id else target.raw_url
                    page.goto(nav_url, wait_until="domcontentloaded", timeout=40000)
                    page.wait_for_timeout(1800)

                    cap = self._detect_captcha_on_page(page)
                    if stop_event is not None and stop_event.is_set():
                        raise InterruptedError("任务已被用户停止。")
                    if cap:
                        raise VerificationRequiredError(
                            f"{cap} 请完成验证后点击「继续任务」。",
                            cursor={"canonical_url": target.canonical_url if target.item_id else target.raw_url},
                        )

                    def _extract_verifiable_page_item_id() -> str:
                        uid_from_url = extract_douyin_item_id(page.url or "")
                        if uid_from_url:
                            return uid_from_url
                        try:
                            meta_url = page.evaluate(
                                """() => {
                                    const c = document.querySelector('link[rel="canonical"]');
                                    if (c && c.href) return String(c.href);
                                    const og = document.querySelector('meta[property="og:url"]');
                                    if (og && og.content) return String(og.content);
                                    return '';
                                }"""
                            )
                            return extract_douyin_item_id(str(meta_url or ""))
                        except Exception:
                            return ""

                    nav_id = _extract_verifiable_page_item_id()
                    if target.item_id and nav_id and nav_id != target.item_id:
                        raise ValueError(
                            f"Fail-Loud：抖音跳转后的作品 ID 与目标不一致（expected={target.item_id}, actual={nav_id}）。"
                        )
                    resolved_id = target.item_id or nav_id
                    if resolved_id:
                        box["target_id"] = resolved_id

                    # H3-02: NEVER pick cands[0] blindly when resolved_id is unknown!
                    def _pick_matching() -> WorkMetadata | None:
                        cands: list[WorkMetadata] = box["candidates"]
                        if not cands or not resolved_id:
                            return None
                        for c in cands:
                            if str(c.item_id).strip() == resolved_id:
                                return c
                        return None

                    captured = _pick_matching()
                    deadline = time.monotonic() + 6.0
                    while captured is None and time.monotonic() < deadline:
                        if stop_event is not None and stop_event.is_set():
                            raise InterruptedError("任务已被用户停止。")
                        if not resolved_id:
                            resolved_id = _extract_verifiable_page_item_id()
                            if resolved_id:
                                box["target_id"] = resolved_id
                        captured = _pick_matching()
                        if captured is not None:
                            break
                        page.wait_for_timeout(250)

                    if captured is None and resolved_id:
                        detail_json = page.evaluate(
                            """async (aid) => {
                                try {
                                    const r = await fetch(`/aweme/v1/web/aweme/detail/?aweme_id=${encodeURIComponent(aid)}&device_platform=webapp&aid=6383`, {credentials: 'include'});
                                    if (!r.ok) return null;
                                    return await r.json();
                                } catch (_) {
                                    return null;
                                }
                            }""",
                            resolved_id,
                        )
                        if isinstance(detail_json, dict) and isinstance(detail_json.get("aweme_detail"), dict):
                            cand = parse_aweme_item(
                                detail_json["aweme_detail"], creator_slug=creator_slug, domain=domain
                            )
                            if cand is not None:
                                box["candidates"].append(cand)
                                if str(cand.item_id).strip() == resolved_id:
                                    captured = cand

                    if captured is None:
                        ssr_items = page.evaluate(
                            """() => {
                                const out = [];
                                try {
                                    const el = document.getElementById('RENDER_DATA');
                                    if (!el) return out;
                                    const data = JSON.parse(decodeURIComponent(el.textContent || ''));
                                    const stack = [data];
                                    while (stack.length) {
                                        const cur = stack.pop();
                                        if (!cur || typeof cur !== 'object') continue;
                                        if (cur.aweme_detail && cur.aweme_detail.aweme_id) {
                                            out.push(cur.aweme_detail);
                                        } else if (cur.awemeId && cur.video) {
                                            out.push(cur);
                                        }
                                        for (const v of Object.values(cur)) {
                                            if (v && typeof v === 'object') stack.push(v);
                                        }
                                    }
                                } catch (_) {}
                                return out;
                            }"""
                        )
                        if isinstance(ssr_items, list):
                            for ssr_item in ssr_items:
                                if not isinstance(ssr_item, dict):
                                    continue
                                cand = parse_aweme_item(ssr_item, creator_slug=creator_slug, domain=domain)
                                if cand is not None:
                                    box["candidates"].append(cand)
                                    if resolved_id and str(cand.item_id).strip() == resolved_id and captured is None:
                                        captured = cand

                    if captured is None:
                        distinct_ids = sorted({str(c.item_id).strip() for c in box["candidates"] if str(c.item_id).strip()})
                        if not resolved_id and distinct_ids:
                            raise ValueError(
                                f"Fail-Loud：短链接未能获得可核验的唯一目标作品身份（candidates={distinct_ids}），已拒绝盲选。"
                            )
                        if resolved_id and distinct_ids:
                            raise ValueError(
                                f"Fail-Loud：抖音详情响应作品 ID 与目标不一致（expected={resolved_id}, actual={distinct_ids}）。"
                            )
                        if stop_event is not None and stop_event.is_set():
                            raise InterruptedError("任务已被用户停止。")
                        raise VerificationRequiredError(
                            f"抖音作品 {target.canonical_url} 需通过本机隔离浏览器会话完成登录或滑块验证后解析直链。"
                            "请点击「打开人工验证窗口」完成后点击「继续任务」。",
                            cursor={"canonical_url": target.canonical_url if target.item_id else target.raw_url},
                        )

                    _assert_identity(captured, resolved_id)
                    ua = str(page.evaluate("() => navigator.userAgent") or _DEFAULT_UA)
                    cookies = ctx.cookies()
                    with self._shared.state_lock:
                        self._shared.http_session = HttpSessionSnapshot(user_agent=ua, referer=DOUYIN_REFERER, cookies=cookies)
                    return captured
                finally:
                    ctx.close()
        finally:
            self._shared.profile_lock.release("harvest")

    def _refresh_links(self, work, event):
        if event and event.is_set():
            raise InterruptedError("刷链已取消")
        fresh = self.resolve_single(work.canonical_url, domain=work.domain,
                                    creator_slug=work.creator_slug, stop_event=event)
        if fresh.platform != work.platform or fresh.item_id != work.item_id:
            raise RefreshIdentityError("抖音刷链作品身份不一致")
        work.video_url, work.video_urls, work.image_urls = fresh.video_url, fresh.video_urls, fresh.image_urls
        work.urls_fetched_at = time.time()
        work.needs_url_refresh = False

    def _download(self, work, dest, method, event, fetched, refresh, *, legacy=False, **options):
        deadline = time.monotonic() + 420
        fetched = fetched if fetched is not None else getattr(work, "urls_fetched_at", None)
        if isinstance(fetched, str) and fetched:
            try:
                fetched = float(fetched)
            except ValueError:
                fetched = datetime.fromisoformat(fetched).timestamp()
        if refresh or getattr(work, "needs_url_refresh", False) or (
                fetched not in (None, "") and time.time() - fetched > 900):
            self._refresh_links(work, event)
            options.pop("candidate_urls", None)
        try:
            return method(work, dest, stop_event=event, deadline=deadline, **options)
        except VerificationRequiredError as exc:
            # 旧同步 web 入口拥有自己的挂起和恢复协议，避免重复刷链。
            if legacy:
                raise
            # 纯离线 HTTP 替身没有详情接口，禁止意外拉起真实浏览器。
            if self._http_transport is not None and not (self._resolver or self._transport) and (
                    getattr(self.resolve_single, "__func__", None) is _DEFAULT_RESOLVER):
                raise
            self._refresh_links(work, event)
            options.pop("candidate_urls", None)
            try:
                return method(work, dest, stop_event=event, deadline=deadline, **options)
            except VerificationRequiredError as retry:
                retry.code = "DY_LINK_EXPIRED_403"
                retry.candidate_errors = getattr(exc, "candidate_errors", []) + getattr(retry, "candidate_errors", [])
                raise

    def download_media(self, work: WorkMetadata, dest_dir: Path, *, candidate_urls=None,
                       prefer_clear_720p=False, stop_event=None, max_attempts=3, cancel_event=None,
                       urls_fetched_at=None, needs_url_refresh=False) -> Path:
        return self._download(work, dest_dir, self._video_once, cancel_event or stop_event,
                              urls_fetched_at, needs_url_refresh, candidate_urls=candidate_urls,
                              legacy=stop_event is not None and cancel_event is None and urls_fetched_at is None,
                              prefer_clear_720p=prefer_clear_720p, max_attempts=max_attempts)

    def download_images(self, work: WorkMetadata, dest_dir: Path, *, stop_event=None, cancel_event=None,
                        urls_fetched_at=None, needs_url_refresh=False) -> list[Path]:
        return self._download(work, dest_dir, self._images_once, cancel_event or stop_event,
                              urls_fetched_at, needs_url_refresh,
                              legacy=stop_event is not None and cancel_event is None and urls_fetched_at is None)

    def _video_once(
        self,
        work: WorkMetadata,
        dest_dir: Path,
        *,
        candidate_urls: list[str] | None = None,
        prefer_clear_720p: bool = False,
        stop_event: threading.Event | None = None,
        max_attempts: int = 3,
        deadline=None,
    ) -> Path:
        """Download Douyin video via forced direct IPv4 client (trust_env=False) with multi-CDN failover."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        eff_stop = stop_event or threading.Event()
        raw_primary = (work.video_url or "").strip()
        if not candidate_urls and raw_primary and Path(raw_primary).is_file():
            target = dest_dir / f"{work.item_id}{Path(raw_primary).suffix or '.mp4'}"
            if Path(raw_primary).resolve() != target.resolve():
                shutil.copy2(raw_primary, target)
            return target

        if candidate_urls:
            plan = _build_cdn_attempt_plan(candidate_urls, max_attempts=max_attempts)
        else:
            groups = build_fallback_stream_groups(work, prefer_clear_720p=prefer_clear_720p, max_switches=2)
            flat = [u for g in groups for u in g]
            plan = _build_cdn_attempt_plan(flat or ([raw_primary] if raw_primary else []), max_attempts=max_attempts)

        if not plan:
            raise ValueError(f"作品 {work.item_id} 缺少可下载直链。")

        target = dest_dir / f"{work.item_id}.mp4"
        part = dest_dir / f"{work.item_id}.mp4.part"
        errors = []
        expired_err: VerificationRequiredError | None = None

        with self.create_http_client() as client, observe_http(
                client, eff_stop, deadline=deadline, stall_timeout=45) as beat:
            for url in plan:
                if eff_stop.is_set():
                    raise InterruptedError("任务已被用户停止。")
                if part.exists():
                    part.unlink()
                try:
                    with client.stream("GET", url) as resp:
                        if resp.status_code in (401, 403, 410):
                            raise VerificationRequiredError(
                                f"抖音媒体直链已失效或需验证（HTTP {resp.status_code}）。"
                            )
                        resp.raise_for_status()
                        content_type = resp.headers.get("content-type", "")
                        expected_len = None
                        raw_cl = resp.headers.get("content-length", "").strip()
                        if raw_cl.isdigit() and int(raw_cl) > 0:
                            expected_len = int(raw_cl)
                        total = 0
                        head = bytearray()
                        checked = False
                        with part.open("wb") as fh:
                            for chunk in resp.iter_bytes(chunk_size=131072):
                                if eff_stop.is_set():
                                    raise InterruptedError("任务已被用户停止。")
                                beat()
                                if not chunk:
                                    continue
                                if len(head) < 512:
                                    head.extend(chunk[: 512 - len(head)])
                                if not checked:
                                    checked = True
                                    if _looks_like_html(content_type, chunk):
                                        raise VerificationRequiredError(
                                            f"作品 {work.item_id} 视频下载返回 HTML 验证页，请手动过验证后继续。"
                                        )
                                fh.write(chunk)
                                total += len(chunk)
                        if total < 256:
                            raise RuntimeError(f"下载体积过小（{total} bytes），尝试备用 CDN。")
                        if expected_len is not None and total != expected_len:
                            raise RuntimeError(f"下载不完整（expected={expected_len}, actual={total}），尝试备用 CDN。")
                        if not _has_valid_video_container_header(bytes(head)):
                            raise RuntimeError("响应缺少有效视频容器头，尝试备用 CDN。")
                        os.replace(part, target)
                        return target
                except VerificationRequiredError as exc:
                    part.unlink(missing_ok=True)
                    expired_err = exc
                    errors.append(exc)
                    continue
                except InterruptedError:
                    if part.exists():
                        part.unlink()
                    raise
                except (httpx.HTTPError, ssl.SSLError, TimeoutError, ConnectionError, RuntimeError) as exc:
                    if part.exists():
                        part.unlink()
                    errors.append(exc)
                    continue

        failure = expired_err or RuntimeError(f"MEDIA_CORRUPT_FINAL: 作品 {work.item_id} 多 CDN 换源下载失败：{errors[-1]}")
        failure.candidate_errors = errors
        raise failure

    def _images_once(
        self,
        work: WorkMetadata,
        dest_dir: Path,
        *,
        stop_event: threading.Event | None = None,
        deadline=None,
    ) -> list[Path]:
        """Download and strictly decode-verify Douyin image_carousel photos via direct IPv4 client."""
        urls = [u.strip() for u in (work.image_urls or []) if u and u.strip()]
        if not urls:
            raise ValueError(f"图文作品 {work.item_id} 未解析到任何有效图片地址。")
        dest_dir.mkdir(parents=True, exist_ok=True)
        eff_stop = stop_event or threading.Event()
        saved: list[Path] = []
        with self.create_http_client() as client, observe_http(
                client, eff_stop, deadline=deadline, stall_timeout=45) as beat:
            for idx, url in enumerate(urls, start=1):
                if eff_stop.is_set():
                    raise InterruptedError("任务已被用户停止。")
                if Path(url).is_file():
                    src = Path(url)
                    _validate_image_file(src)
                    dst = dest_dir / f"{idx:02d}{src.suffix.lower() or '.jpg'}"
                    if src.resolve() != dst.resolve():
                        shutil.copy2(src, dst)
                    saved.append(dst)
                    continue
                with client.stream("GET", url) as resp:
                    if resp.status_code in (401, 403, 410):
                        raise VerificationRequiredError(
                            f"图文作品 {work.item_id} 第 {idx} 张图返回 HTTP {resp.status_code}，需人工验证。"
                        )
                    resp.raise_for_status()
                    ct = resp.headers.get("content-type", "")
                    ext = _guess_image_ext(url, ct)
                    part = dest_dir / f"{idx:02d}{ext}.part"
                    dst = dest_dir / f"{idx:02d}{ext}"
                    head_checked = False
                    try:
                        with part.open("wb") as fh:
                            for chunk in resp.iter_bytes(chunk_size=65536):
                                if eff_stop.is_set():
                                    raise InterruptedError("任务已被用户停止。")
                                beat()
                                if not chunk:
                                    continue
                                if not head_checked:
                                    head_checked = True
                                    if _looks_like_html(ct, chunk):
                                        raise VerificationRequiredError(
                                            f"图文作品 {work.item_id} 第 {idx} 张图返回 HTML 验证页。"
                                        )
                                fh.write(chunk)
                        _validate_image_file(part)
                        os.replace(part, dst)
                        saved.append(dst)
                    except Exception:
                        if part.exists():
                            part.unlink()
                        raise
        return saved

    def check_captcha_state(self) -> dict[str, Any]:
        with self._shared.state_lock:
            return {
                "verification_active": self._shared.verification_active,
                "message": self._shared.verification_reason,
                "profile_lock": self._shared.profile_lock.status(),
            }


_DEFAULT_RESOLVER = DouyinAdapter.resolve_single
