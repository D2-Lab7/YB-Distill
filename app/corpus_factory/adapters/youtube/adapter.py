"""YouTube adapter powered by yt-dlp with independent proxy, cookies, and subtitle fast-path."""

from __future__ import annotations

import json
import inspect
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from corpus_factory.adapters.base import (
    SubtitleFetchResult, _normalize_subtitle_fetch_result,
    AuthCheckResult,
    DiscoveryResult,
    IncrementalStopTracker,
    ParsedTarget,
    PlatformAdapter,
    StructuredPlatformError,
    VerificationRequiredError,
)
from corpus_factory.adapters.youtube.parser import (
    clean_overlapping_subtitles,
    normalize_youtube_channel_feed_url,
    parse_youtube_target,
)
from corpus_factory.engine.error_classifier import ErrorClass, classify_error, YouTubeAuthStateStore
from corpus_factory.security import scrub_sensitive_text
from corpus_factory.models import ChapterMarker, SubtitleSegment, WorkMetadata
from corpus_factory.paths import build_subprocess_env_with_bin, resolve_binary, resolve_js_runtime
from corpus_factory.proc_guard import ProcessTreeManager


def _call_compatible(fn, *args, cancel_event=None, **kwargs):
    if cancel_event and cancel_event.is_set():
        raise InterruptedError("YouTube 任务已取消")
    params = inspect.signature(fn).parameters
    accepts_cancel = "cancel_event" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    if cancel_event and accepts_cancel:
        return fn(*args, cancel_event=cancel_event, **kwargs)
    return fn(*args, **kwargs)


def _decode_ytdlp_stream(val: str | bytes | None) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        for enc in ("utf-8", "gb18030"):
            try:
                return val.decode(enc)
            except UnicodeDecodeError:
                continue
        return val.decode("utf-8", errors="replace")
    return val


_NO_COOKIE_FALLBACK_CLIENTS = "web_embedded,android_vr,ios,mweb,tv"
_FAST_NO_COOKIE_CLIENT = "web_embedded"

_MANUAL_SUB_LANG_QUERY = "zh-Hans,zh-Hant,zh-CN,zh-TW,zh,zh-HK,en,en-US,en-GB,ja"
_MANUAL_SUB_PRIORITY = (
    "zh-hans",
    "zh-cn",
    "zh",
    "zh-hant",
    "zh-tw",
    "zh-hk",
    "zh-sg",
    "en-orig",
    "en",
    "en-us",
    "en-gb",
    "ja-orig",
    "ja",
)
_ALLOWED_AUTO_REGIONAL = frozenset({
    "zh",
    "zh-hans",
    "zh-hant",
    "zh-cn",
    "zh-tw",
    "zh-hk",
    "zh-sg",
    "zh-mo",
    "zh-hans-cn",
    "zh-hant-tw",
    "zh-hant-hk",
    "en",
    "en-us",
    "en-gb",
    "en-au",
    "en-ca",
    "en-in",
    "en-ie",
    "en-nz",
    "ja",
    "ja-jp",
    "ko",
    "ko-kr",
    "pt-br",
    "pt-pt",
    "es-419",
    "es-es",
    "es-mx",
    "fr-fr",
    "fr-ca",
    "de-de",
    "de-at",
    "de-ch",
})
_SINGLE_LANG_RE = re.compile(r"^[a-z]{2,3}$")
_LANG_SCRIPT_OR_UN_RE = re.compile(r"^[a-z]{2,3}-(?:\d{3}|[a-z]{4})$")
_VALID_CAPTION_EXTS = frozenset({"vtt", "srv3", "ttml", "json3"})
_FALLBACK_CLIENT_TTL_SEC = 180.0
_YTDLP_PROGRESS_RE = re.compile(
    r"\[download\]\s+(?P<pct>\d+(?:\.\d+)?)%\s+of\s+~?\s*(?P<total>[0-9.]+\s*[KMGT]?i?B)"
    r"(?:\s+at\s+(?P<speed>[0-9.]+\s*[KMGT]?i?B/s))?",
    re.IGNORECASE,
)


def parse_ytdlp_progress_line(line: str, *, audio_only: bool = True) -> dict[str, Any] | None:
    """Parse yt-dlp --newline download progress line into structured percent & Chinese detail."""
    if not line or "[download]" not in line:
        return None
    m = _YTDLP_PROGRESS_RE.search(line)
    if not m:
        return None
    try:
        pct_f = max(0.0, min(100.0, float(m.group("pct"))))
    except ValueError:
        return None
    pct = int(round(pct_f))
    total_str = re.sub(r"\s+", " ", m.group("total").strip())
    speed_raw = (m.group("speed") or "").strip()
    speed_str = re.sub(r"\s+", " ", speed_raw) if speed_raw else ""

    def _to_bytes(label: str) -> float | None:
        mm = re.match(r"^([0-9.]+)\s*([KMGT]?)(i?)B$", label, re.IGNORECASE)
        if not mm:
            return None
        val = float(mm.group(1))
        unit = mm.group(2).upper()
        base = 1024.0 if mm.group(3).lower() == "i" else 1000.0
        exp = {"": 0, "K": 1, "M": 2, "G": 3, "T": 4}.get(unit, 0)
        return val * (base ** exp)

    def _fmt_mb(n_bytes: float) -> str:
        mb = n_bytes / (1024.0 * 1024.0)
        if mb >= 1024.0:
            return f"{mb / 1024.0:.2f} GB"
        if mb >= 1.0:
            return f"{mb:.1f} MB"
        return f"{max(1, int(round(n_bytes / 1024.0)))} KB"

    tot_b = _to_bytes(total_str)
    # Ignore tiny playlist/manifest downloads (e.g. 1 KB m3u8) so they never prematurely pin progress at 100%.
    if tot_b is not None and tot_b < 256 * 1024:
        return None
    if tot_b is not None and tot_b > 0:
        cur_b = tot_b * (pct_f / 100.0)
        size_part = f"{_fmt_mb(cur_b)} / {_fmt_mb(tot_b)}"
    else:
        size_part = total_str
    kind_label = "正在下载音频流" if audio_only else "正在下载视频流"
    meta_parts = [size_part]
    if speed_str:
        meta_parts.append(speed_str.replace("iB/s", "B/s"))
    detail = f"{kind_label} {pct}% ({' · '.join(meta_parts)})"
    return {"progress_pct": pct, "detail": detail, "speed": speed_str, "total": total_str}


_BCP47_ORIG_RE = re.compile(r"^[a-z]{2,3}(?:-[a-z]{4})?(?:-(?:[a-z]{2}|\d{3}))?$")


def _is_allowed_native_auto_key(low_k: str) -> bool:
    """Allow single language codes, strict BCP-47 lang[-script][-region] tags, and *-orig; reject composite keys."""
    if not low_k or low_k == "live_chat":
        return False
    is_orig = low_k.endswith("-orig")
    base = low_k[:-5] if is_orig else low_k
    if not base or base.endswith("-orig"):
        return False
    if is_orig:
        return bool(base in _ALLOWED_AUTO_REGIONAL or _BCP47_ORIG_RE.match(base))
    if base in _ALLOWED_AUTO_REGIONAL:
        return True
    if _SINGLE_LANG_RE.match(base) or _LANG_SCRIPT_OR_UN_RE.match(base):
        return True
    return False
_AUDIO_MEDIA_EXTS = (".m4a", ".opus", ".webm", ".mp3", ".aac", ".ogg", ".flac", ".wav", ".mp4", ".mkv", ".mov")
_VIDEO_MEDIA_EXTS = (".mp4", ".mkv", ".webm", ".mov")
_INTERMEDIATE_TRACK_RE = re.compile(r"\.f\d+(?:[-_][A-Za-z0-9]+)?$", re.IGNORECASE)
_AUTH_EXPIRED_SIGNAL_RE = re.compile(
    r"cookies?.{0,80}(?:expired|no longer valid|rotated(?: in the browser)?|已失效|过期)|invalid cookies",
    re.IGNORECASE,
)
_AUTH_BOT_SIGNAL_RE = re.compile(
    r"sign in|not a bot|login required|use --cookies|人机校验",
    re.IGNORECASE,
)
_KEY_WARNING_MARKERS = (
    "sign in",
    "not a bot",
    "cookies",
    "rotated",
    "no longer valid",
    "only images",
    "no video formats",
    "requested format",
    "challenge",
    "429",
    "too many requests",
    "unable to download",
    "private video",
    "video unavailable",
    "age-restrict",
    "confirm your age",
    "age verification",
    "members",
)
_NOISE_WARNING_MARKERS = (
    "no impersonate target is available",
    "no title found in player responses",
)


def _is_trivial_ytdlp_stdout(text: str) -> bool:
    if not text:
        return True
    return text.lower() in ("null", "{}", "[]", "none")


def _has_auth_signal(text: str) -> tuple[bool, str]:
    """Detect YouTube auth/cookie-expiry signals independently of SYSTEM_FATAL/PERMANENT classification order."""
    if not text:
        return False, ""
    if _AUTH_EXPIRED_SIGNAL_RE.search(text):
        return True, "YT_COOKIES_EXPIRED"
    if _AUTH_BOT_SIGNAL_RE.search(text):
        return True, "YT_BOT_OR_LOGIN"
    return False, ""


def _is_non_translated_caption_entry(entry_list: Any) -> bool:
    """Return True only when valid caption format URLs (vtt/srv3/ttml/json3 or ext-less test fixtures) carry no tlang= param."""
    if not isinstance(entry_list, list) or not entry_list:
        return False
    has_valid_url = False
    for fmt in entry_list:
        if not isinstance(fmt, dict):
            continue
        raw_ext = fmt.get("ext")
        if raw_ext is not None and str(raw_ext).strip().lower() not in _VALID_CAPTION_EXTS:
            continue
        raw_url = str(fmt.get("url") or "").strip()
        if not raw_url:
            continue
        has_valid_url = True
        qs = parse_qs(urlparse(raw_url).query, keep_blank_values=True)
        if "tlang" in qs:
            return False
    return has_valid_url


def _has_real_media_format(formats: Any) -> bool:
    """Return True if yt-dlp formats include at least one real audio/video stream (ignoring storyboard/images)."""
    if not isinstance(formats, list):
        return False
    for f in formats:
        if not isinstance(f, dict):
            continue
        ext = str(f.get("ext") or "").lower()
        vcodec = str(f.get("vcodec") or "").lower()
        acodec = str(f.get("acodec") or "").lower()
        if ext in ("mhtml", "jpg", "jpeg", "png", "webp"):
            continue
        if vcodec == "none" and acodec == "none":
            continue
        if vcodec not in ("", "none") or acodec not in ("", "none"):
            return True
    return False


def _find_downloaded_media(dest_dir: Path, item_id: str, *, audio_only: bool) -> Path | None:
    """Find final merged media file, rejecting yt-dlp intermediate split-track files like item_id.f137.mp4."""
    allowed_exts = _AUDIO_MEDIA_EXTS if audio_only else _VIDEO_MEDIA_EXTS
    candidates: list[Path] = []
    for m in sorted(dest_dir.glob(f"{item_id}.*")):
        if not m.is_file() or m.stat().st_size <= 0:
            continue
        if m.suffix.lower() not in allowed_exts:
            continue
        if _INTERMEDIATE_TRACK_RE.search(m.stem):
            continue
        candidates.append(m)
    if not candidates:
        return None
    exact = [m for m in candidates if m.stem == item_id]
    pool = exact if exact else candidates
    if not audio_only:
        video_pref = (".mp4", ".mkv", ".webm", ".mov")
        pool.sort(key=lambda m: (0 if m.suffix.lower() in video_pref else 1, m.name))
    return pool[0]


def _build_priority_error_summary(
    stdout: str | bytes | None,
    stderr: str | bytes | None,
    *,
    max_len: int = 400,
) -> str:
    """Deduplicate yt-dlp output lines and prioritize explicit ERROR lines ahead of WARNING noise."""
    err_text = _decode_ytdlp_stream(stderr).strip()
    out_text = _decode_ytdlp_stream(stdout).strip()
    parts: list[str] = []
    if err_text:
        parts.append(err_text)
    if out_text and not _is_trivial_ytdlp_stdout(out_text):
        if not out_text.lstrip().startswith("{"):
            parts.append(out_text)
    combined = "\n".join(parts).strip()
    if not combined:
        return ""

    deduped: list[str] = []
    seen: set[str] = set()
    for raw_ln in combined.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        key = ln.lower()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(ln)

    b_err: list[str] = []
    b_auth_warn: list[str] = []
    b_key_warn: list[str] = []
    b_warn: list[str] = []
    b_noise: list[str] = []
    b_other: list[str] = []
    for ln in deduped:
        up = ln.upper()
        low = ln.lower()
        if up.startswith("ERROR:") or "http error 429" in low or "http error 5" in low:
            b_err.append(ln)
        elif _has_auth_signal(ln)[0]:
            b_auth_warn.append(ln)
        elif up.startswith("WARNING:"):
            if any(m in low for m in _KEY_WARNING_MARKERS):
                b_key_warn.append(ln)
            elif any(m in low for m in _NOISE_WARNING_MARKERS):
                b_noise.append(ln)
            else:
                b_warn.append(ln)
        elif "error" in low:
            b_err.append(ln)
        else:
            b_other.append(ln)

    ordered = b_err + b_auth_warn + b_key_warn + b_warn + b_noise
    if not ordered:
        ordered = b_other
    # Cap individual lines when multiple priority entries exist so verbose warnings never crowd out real ERRORs.
    scrubbed_lines = [scrub_sensitive_text(ln) for ln in ordered]
    if len(scrubbed_lines) > 1:
        line_cap = max(120, max_len // 2)
        scrubbed_lines = [
            (ln[: line_cap - 3] + "...") if len(ln) > line_cap else ln
            for ln in scrubbed_lines
        ]
    summary = " | ".join(scrubbed_lines)
    if len(summary) <= max_len:
        return summary
    return summary[: max_len - 3] + "..."


def _extract_error_excerpt(stdout: str | bytes | None, stderr: str | bytes | None, *, max_len: int = 400) -> str:
    return _build_priority_error_summary(stdout, stderr, max_len=max_len)


def _vtt_lang_from_path(path: Path) -> str:
    stem = path.stem
    parts = stem.split(".")
    return parts[-1].strip().lower() if len(parts) >= 2 else ""


def _pick_best_vtt_file(vtt_files: list[Path], preferred_lang: str = "") -> Path:
    pref = (preferred_lang or "").strip().lower()

    def _score(p: Path) -> tuple[int, int, str]:
        lang = _vtt_lang_from_path(p)
        if pref and lang == pref:
            return (0, 0, p.name)
        if lang in _MANUAL_SUB_PRIORITY:
            return (1, _MANUAL_SUB_PRIORITY.index(lang), p.name)
        if lang.startswith("zh"):
            return (2, 0, p.name)
        if lang.startswith("en"):
            return (3, 0, p.name)
        if lang.startswith("ja"):
            return (4, 0, p.name)
        return (5, 0, p.name)

    return sorted(vtt_files, key=_score)[0]


def _select_single_auto_sub_lang(info: dict[str, Any]) -> tuple[str, bool]:
    """Select a single best subtitle track from yt-dlp info.json, avoiding cross-language auto-translations."""
    if not isinstance(info, dict):
        return "", False

    manual_raw = info.get("subtitles") or {}
    if isinstance(manual_raw, dict):
        manual_map = {
            str(k).strip().lower(): str(k).strip()
            for k, v in manual_raw.items()
            if str(k).strip() and str(k).strip().lower() != "live_chat" and v
        }
        for pref in ("zh-hans", "zh-cn", "zh", "zh-hant", "zh-tw", "zh-hk", "zh-sg", "en", "en-us", "en-gb", "ja", "ja-jp"):
            if pref in manual_map:
                return manual_map[pref], True
        for prefix in ("zh", "en", "ja"):
            for low_k, orig_k in sorted(manual_map.items()):
                if low_k.startswith(f"{prefix}-") and low_k not in (f"{prefix}-orig",):
                    return orig_k, True

    auto_raw = info.get("automatic_captions") or {}
    if not isinstance(auto_raw, dict) or not auto_raw:
        return "", False

    # Keep only verified non-translated native tracks (reject composite keys AND URLs containing tlang=).
    non_translated: dict[str, str] = {}
    for k, v in auto_raw.items():
        orig_k = str(k).strip()
        low_k = orig_k.lower()
        if not orig_k or not v or low_k == "live_chat":
            continue
        if not _is_allowed_native_auto_key(low_k):
            continue
        if not _is_non_translated_caption_entry(v):
            continue
        non_translated[low_k] = orig_k
    if not non_translated:
        return "", False

    video_lang = str(info.get("language") or "").strip().lower()
    base_lang = video_lang.split("-", 1)[0] if video_lang else ""
    # Strictly prefer native *-orig tracks ahead of plain language codes.
    if video_lang:
        for cand in (f"{video_lang}-orig", f"{base_lang}-orig"):
            if cand and cand in non_translated:
                return non_translated[cand], False

    for cand in ("zh-orig", "zh-hans-orig", "zh-hant-orig", "en-orig", "ja-orig"):
        if cand in non_translated:
            return non_translated[cand], False

    for low_k, orig_k in sorted(non_translated.items()):
        if low_k.endswith("-orig"):
            return orig_k, False

    if video_lang:
        for cand in (video_lang, base_lang):
            if cand and cand in non_translated:
                return non_translated[cand], False

    for cand in ("zh-hans", "zh-cn", "zh", "zh-hant", "zh-tw", "zh-hk", "zh-sg", "en", "en-us", "en-gb", "ja", "ja-jp"):
        if cand in non_translated:
            return non_translated[cand], False

    # If video language is missing and no *-orig exists, accept the sole non-translated native track.
    if not video_lang and len(non_translated) == 1:
        return next(iter(non_translated.values())), False
    return "", False


def _cleanup_sub_temp_files(tmp_dir: Path) -> None:
    for pattern in ("sub_*.vtt", "sub_*.info.json"):
        for f in tmp_dir.glob(pattern):
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass


def is_ytdlp_verification_error(
    stdout: str | bytes | None,
    stderr: str | bytes | None,
) -> bool:
    """Return True only when yt-dlp output indicates a bot check or login requirement."""
    merged = "\n".join(p for p in (_decode_ytdlp_stream(stderr), _decode_ytdlp_stream(stdout)) if p).strip()
    return classify_error(merged, "youtube").error_class == ErrorClass.AUTH_OR_VERIFICATION_REQUIRED


def format_ytdlp_error(
    returncode: int,
    stdout: str | bytes | None,
    stderr: str | bytes | None,
    *,
    action: str = "执行失败",
) -> str:
    """Merge stdout/stderr from yt-dlp and translate common failures into actionable Chinese advice."""
    err_text = _decode_ytdlp_stream(stderr).strip()
    out_text = _decode_ytdlp_stream(stdout).strip()

    def _is_trivial_stdout(text: str) -> bool:
        return _is_trivial_ytdlp_stdout(text)

    parts: list[str] = []
    if err_text:
        parts.append(err_text)
    if out_text and not _is_trivial_stdout(out_text):
        # Avoid dumping huge JSON payloads when stderr already contains the real diagnostic
        if not (err_text and out_text.startswith("{") and len(out_text) > 300):
            parts.append(out_text)

    combined = "\n".join(parts).strip()
    summary = _build_priority_error_summary(stdout, stderr, max_len=450)

    low = combined.lower()
    hint = ""
    if any(
        k in low
        for k in (
            "proxyerror",
            "unable to connect to proxy",
            "socks",
            "winerror 10061",
            "connection refused",
            "connection timed out",
            "timed out",
            "failed to resolve",
            "name or service not known",
            "network is unreachable",
            "sslerror",
            "tls",
            "transport error",
            "积极拒绝",
            "无法连接",
            "连接超时",
        )
    ):
        hint = "建议：YouTube 网络或代理连接失败。请打开右上角「设置 → 网络代理」，确认代理已启动并点击「一键读取本机代理」；若已开 TUN 全局模式或身处海外请留空代理端口。"
    elif any(
        k in low
        for k in (
            "n challenge solving failed",
            "js challenge providers",
            "challenge solver",
            "yt_dlp_ejs",
        )
    ):
        hint = "建议：YouTube JS 挑战求解组件未就绪。请确认随包内置的 JS 运行时与 yt-dlp-ejs 未被杀毒软件隔离，或重新解压/安装最新版后重试。"
    elif any(k in low for k in ("cookies are no longer valid", "rotated in the browser")):
        hint = "建议：本地 YouTube cookies 已被浏览器刷新轮换失效（系统已自动尝试免登回退）。请点击顶栏「YouTube」胶囊重新同步登录态后再试。"
    elif any(k in low for k in ("sign in to confirm", "not a bot", "confirm your age", "login required", "cookies")):
        hint = "建议：YouTube 触发了人机校验或登录验证。请点击顶栏「YouTube」胶囊打开隔离浏览器完成登录并同步（也可在高级选项手动导入 cookies.txt）后重试。"
    elif any(k in low for k in ("requested format is not available", "only images are available", "no video formats found")):
        hint = "建议：当前视频暂时无法解析出可用音视频流（仅影响本条视频，不会中断同批次后续任务）。可稍后重试或重新同步登录态后再试。"
    elif any(
        k in low
        for k in (
            "private video",
            "video unavailable",
            "has been removed",
            "not available in your country",
            "geo-restricted",
            "account associated with this video has been terminated",
            "members-only",
        )
    ):
        hint = "建议：该视频为私密、已删除、会员专享或受地区限制，当前账号/地区无法直接访问。"
    elif any(k in low for k in ("unsupported url", "is not a valid url", "incomplete youtube id")):
        hint = "建议：链接格式似乎不正确，请确认粘贴的是完整的 YouTube 视频或频道网址。"
    elif not summary:
        hint = "建议：未收到 yt-dlp 的详细错误输出。请先检查「设置 → 网络代理」能否正常访问 YouTube，或重启软件后重试。"

    raw_line = f"原始信息：{summary}" if summary else "原始信息：（子进程未返回可读错误内容）"
    base = f"yt-dlp {action}（exit={returncode}）"
    if hint:
        return f"{base}\n{hint}\n{raw_line}"
    return f"{base}：{summary}"


class YouTubeAdapter(PlatformAdapter):
    """YouTube adapter using yt-dlp (via ProcessTreeManager) + dedicated proxy + optional cookies."""

    platform_name = "youtube"
    implemented = True

    def __init__(
        self,
        *,
        app_dir: Path | None = None,
        cookies_path: Path | None = None,
        proxy_url: str = "",
        proc_manager: ProcessTreeManager | None = None,
        auth_store=None,
        use_suspended=None,
        resolver: Callable[[str], WorkMetadata] | None = None,
    ) -> None:
        self.app_dir = app_dir
        self.cookies_path = cookies_path or getattr(auth_store, 'cookies_path', None)
        self.proxy_url = (proxy_url or "").strip()
        self.proc_manager = proc_manager or ProcessTreeManager()
        self._resolver = resolver
        self.use_suspended = use_suspended
        self.auth_store = auth_store or (YouTubeAuthStateStore(cookies_path) if cookies_path else None)
        self._prefer_fallback_clients_until = 0.0
        self._fallback_cookies_gen = -1

    def can_handle(self, raw_input: str) -> bool:
        low = (raw_input or "").lower()
        return "youtube.com" in low or "youtu.be" in low

    def parse_target(self, raw_input: str) -> ParsedTarget:
        return parse_youtube_target(raw_input)

    def build_ytdlp_base_args(
        self,
        *,
        use_cookies: bool = True,
        player_client: str | None = None,
    ) -> list[str]:
        # Always disable implicit host runtimes (e.g. system deno) before explicitly registering bundled runtime.
        args: list[str] = ["--no-color", "--no-js-runtimes"]
        js_rt = resolve_js_runtime(app_dir=self.app_dir)
        if js_rt is not None:
            rt_name, rt_path = js_rt
            args.extend(["--js-runtimes", f"{rt_name}:{rt_path}"])
        if player_client:
            args.extend(["--extractor-args", f"youtube:player_client={player_client}"])
        if self.proxy_url:
            args.extend(["--proxy", self.proxy_url])
        if use_cookies and self.cookies_path and self.cookies_path.is_file():
            args.extend(["--cookies", str(self.cookies_path)])
        return args

    def check_auth(self) -> AuthCheckResult:
        if self.auth_store and self.auth_store.snapshot()["cookie_health"] == "expired":
            return AuthCheckResult("expired", message="YouTube cookies 已失效，请重新导入。")
        if self.cookies_path and self.cookies_path.is_file() and self.cookies_path.stat().st_size > 0:
            return AuthCheckResult(
                status="logged_in",
                account_label="youtube_cookies_file",
                message="已导入 YouTube cookies 文件（已脱敏保护，不回显内容）。",
            )
        return AuthCheckResult(
            status="not_logged_in",
            message="未导入 cookies 文件（公开视频可直接采集；如遇人机校验可在设置页导入）。",
        )

    def start_manual_verification(self) -> dict[str, Any]:
        return {
            "started": False,
            "platform": "youtube",
            "action": "open_youtube_modal",
            "message": "请打开「YouTube 连接与登录管理」弹窗，点击「打开浏览器登录 YouTube」完成登录并同步（也可展开高级选项导入 cookies.txt），完成后自动续跑或点击继续。",
        }

    def _execute_raw(self, cmd, timeout, cancel_event, stall=None, output=None, on_output_line=None):
        from corpus_factory.media.ffmpeg_tools import run_observed

        sub_env = build_subprocess_env_with_bin(app_dir=self.app_dir)
        ro_kwargs: dict[str, Any] = {
            "timeout": timeout,
            "stall_timeout": stall,
            "output_path": output,
            "cancel_event": cancel_event,
            "use_suspended": self.use_suspended,
            "env": sub_env,
        }
        if on_output_line is not None:
            try:
                sig_p = inspect.signature(run_observed).parameters
                if "on_output_line" in sig_p or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig_p.values()):
                    ro_kwargs["on_output_line"] = on_output_line
            except (TypeError, ValueError):
                pass
        return run_observed(self.proc_manager, cmd, **ro_kwargs)

    def _has_active_cookies(self) -> bool:
        if self.auth_store:
            try:
                if self.auth_store.snapshot().get("cookie_health") == "expired":
                    return False
            except OSError:
                return False
        try:
            return bool(self.cookies_path and self.cookies_path.is_file() and self.cookies_path.stat().st_size > 0)
        except OSError:
            return False

    def _execute(self, cmd, timeout, cancel_event, stall=None, output=None):
        snapshot = self.auth_store.snapshot() if self.auth_store else None
        proc = self._execute_raw(cmd, timeout, cancel_event, stall=stall, output=output)
        if proc.returncode:
            merged = "\n".join(p for p in (_decode_ytdlp_stream(proc.stderr), _decode_ytdlp_stream(proc.stdout)) if p).strip()
            error = classify_error(merged, "youtube")
            if snapshot and error.error_code == "YT_COOKIES_EXPIRED":
                self.auth_store.mark_expired(snapshot)
            elif snapshot and error.error_code == "YT_BOT_OR_LOGIN":
                self.auth_store.mark_bot_verification(snapshot)
        return proc

    def _run_with_cookie_snapshot(self, cmd: list[str], *, use_cookies: bool, timeout: float, cancel_event=None, stall=None, output=None, on_output_line=None):
        """Pass a disposable copy of cookies.txt to yt-dlp so Set-Cookie writeback never corrupts auth state hash."""
        import shutil
        import tempfile

        if not use_cookies or not self.cookies_path:
            return self._execute_raw(cmd, timeout, cancel_event, stall=stall, output=output, on_output_line=on_output_line)
        ck_str = str(self.cookies_path)
        if "--cookies" not in cmd:
            return self._execute_raw(cmd, timeout, cancel_event, stall=stall, output=output, on_output_line=on_output_line)
        with tempfile.TemporaryDirectory(prefix="cf_yt_ck_") as td:
            ck_copy = Path(td) / "yt_cookies.txt"
            try:
                shutil.copyfile(self.cookies_path, ck_copy)
            except OSError as exc:
                raise StructuredPlatformError(
                    f"YT_COOKIE_SNAPSHOT_FAILED: 无法创建 cookies 隔离副本，已拒绝直传原文件以防 SHA-256 污染：{type(exc).__name__}",
                    error_code="YT_COOKIE_SNAPSHOT_FAILED",
                    error_class=ErrorClass.SYSTEM_FATAL.value,
                ) from exc
            if ck_copy.resolve() == self.cookies_path.resolve():
                raise StructuredPlatformError(
                    "YT_COOKIE_SNAPSHOT_FAILED: cookies 临时副本路径与正式凭证重叠，已中止执行。",
                    error_code="YT_COOKIE_SNAPSHOT_FAILED",
                    error_class=ErrorClass.SYSTEM_FATAL.value,
                )
            patched_cmd = list(cmd)
            for idx in range(len(patched_cmd) - 1):
                if patched_cmd[idx] == "--cookies" and patched_cmd[idx + 1] == ck_str:
                    patched_cmd[idx + 1] = str(ck_copy)
            return self._execute_raw(patched_cmd, timeout, cancel_event, stall=stall, output=output, on_output_line=on_output_line)

    def _execute_with_cookie_fallback(
        self,
        build_cmd_fn: Callable[[bool, str | None], list[str]],
        *,
        timeout: float,
        cancel_event=None,
        stall: float | None = None,
        output: Path | None = None,
        has_output_fn: Callable[[Any], bool] | None = None,
        inspect_success_for_auth: bool = False,
        stderr_only_auth: bool = False,
        on_output_line=None,
    ):
        """Run yt-dlp with cookies (via disposable copy); on rotated/expired/bot errors retry once with no-cookie fallback clients."""
        import subprocess as _sp

        snapshot = self.auth_store.snapshot() if self.auth_store else None
        cur_ck_gen = int(snapshot.get("cookies_generation", -1)) if snapshot else -1
        if cur_ck_gen != self._fallback_cookies_gen:
            self._prefer_fallback_clients_until = 0.0
            self._fallback_cookies_gen = cur_ck_gen
        used_cookies = self._has_active_cookies()
        prefer_fb = (not used_cookies) and (time.monotonic() < self._prefer_fallback_clients_until)
        init_client = _FAST_NO_COOKIE_CLIENT if prefer_fb else None
        cmd1 = build_cmd_fn(used_cookies, init_client)
        proc1 = self._run_with_cookie_snapshot(
            cmd1, use_cookies=used_cookies, timeout=timeout, cancel_event=cancel_event, stall=stall, output=output, on_output_line=on_output_line
        )

        err_only1 = _decode_ytdlp_stream(proc1.stderr).strip()
        auth_hit1, auth_code1 = _has_auth_signal(
            err_only1 if (stderr_only_auth or (has_output_fn is not None and has_output_fn(proc1))) else "\n".join(p for p in (err_only1, _decode_ytdlp_stream(proc1.stdout).strip()) if p)
        )
        if used_cookies and auth_code1 == "YT_COOKIES_EXPIRED" and snapshot:
            self.auth_store.mark_expired(snapshot)

        if has_output_fn is not None and has_output_fn(proc1):
            if prefer_fb:
                self._prefer_fallback_clients_until = time.monotonic() + _FALLBACK_CLIENT_TTL_SEC
            return proc1

        merged1 = err_only1 if stderr_only_auth else "\n".join(
            p for p in (err_only1, _decode_ytdlp_stream(proc1.stdout)) if p
        ).strip()
        err1 = classify_error(merged1, "youtube")
        eff_code1 = auth_code1 if auth_hit1 else err1.error_code
        soft_auth_hit = (
            inspect_success_for_auth
            and proc1.returncode == 0
            and (auth_hit1 or err1.error_class == ErrorClass.AUTH_OR_VERIFICATION_REQUIRED)
        )

        should_fallback = (proc1.returncode != 0 or soft_auth_hit) and (
            (
                prefer_fb
                and init_client == _FAST_NO_COOKIE_CLIENT
                and eff_code1 not in ("NET_TIMEOUT", "PROC_HARD_TIMEOUT", "PROC_STALL_TIMEOUT", "YT_PREMIERE_UPCOMING", "YT_MEMBERS_ONLY")
            )
            or (
                (not prefer_fb)
                and (
                    (used_cookies and eff_code1 in ("YT_COOKIES_EXPIRED", "YT_BOT_OR_LOGIN", "YT_FORMAT_UNAVAILABLE"))
                    or (not used_cookies and eff_code1 == "YT_BOT_OR_LOGIN")
                )
            )
        )
        if not should_fallback:
            if prefer_fb and proc1.returncode == 0 and not soft_auth_hit:
                self._prefer_fallback_clients_until = time.monotonic() + _FALLBACK_CLIENT_TTL_SEC
            if (proc1.returncode != 0 or soft_auth_hit) and snapshot and eff_code1 == "YT_BOT_OR_LOGIN":
                self.auth_store.mark_bot_verification(snapshot)
            return proc1

        cmd2 = build_cmd_fn(False, _NO_COOKIE_FALLBACK_CLIENTS)
        proc2 = self._execute_raw(cmd2, timeout, cancel_event, stall=stall, output=output, on_output_line=on_output_line)
        if has_output_fn is not None and has_output_fn(proc2):
            if not used_cookies:
                self._prefer_fallback_clients_until = time.monotonic() + _FALLBACK_CLIENT_TTL_SEC
                self._fallback_cookies_gen = cur_ck_gen
            return proc2

        err_only2 = _decode_ytdlp_stream(proc2.stderr).strip()
        merged2 = err_only2 if stderr_only_auth else "\n".join(
            p for p in (err_only2, _decode_ytdlp_stream(proc2.stdout)) if p
        ).strip()
        auth_hit2, auth_code2 = _has_auth_signal(merged2)
        err2 = classify_error(merged2, "youtube")
        eff_code2 = auth_code2 if auth_hit2 else err2.error_code
        soft_auth_hit2 = (
            inspect_success_for_auth
            and proc2.returncode == 0
            and (auth_hit2 or err2.error_class == ErrorClass.AUTH_OR_VERIFICATION_REQUIRED)
        )
        if proc2.returncode == 0 and not soft_auth_hit2:
            if not used_cookies:
                self._prefer_fallback_clients_until = time.monotonic() + _FALLBACK_CLIENT_TTL_SEC
                self._fallback_cookies_gen = cur_ck_gen
            return proc2

        if snapshot:
            if eff_code2 == "YT_COOKIES_EXPIRED":
                self.auth_store.mark_expired(snapshot)
            elif eff_code2 == "YT_BOT_OR_LOGIN":
                self.auth_store.mark_bot_verification(snapshot)

        # Preserve rotated-cookie diagnostic context alongside anonymous fallback failure.
        if used_cookies and eff_code1 == "YT_COOKIES_EXPIRED":
            combined_err = "\n".join(
                p for p in (err_only1, err_only2) if p
            )
            return _sp.CompletedProcess(
                proc2.args,
                proc2.returncode if proc2.returncode != 0 else (proc1.returncode or 1),
                proc2.stdout,
                combined_err,
            )
        return proc2

    def _run_ytdlp_json(self, args: list[str], *, cancel_event=None) -> dict[str, Any]:
        ytdlp_bin = resolve_binary("yt-dlp", app_dir=self.app_dir)
        paged = "--dump-json" in args

        def _build_cmd(use_cookies: bool, player_client: str | None) -> list[str]:
            return [str(ytdlp_bin), *self.build_ytdlp_base_args(use_cookies=use_cookies, player_client=player_client), *args]

        def _has_usable_meta(proc) -> bool:
            if proc.returncode != 0:
                return False
            out_txt = _decode_ytdlp_stream(proc.stdout).strip()
            if not out_txt or _is_trivial_ytdlp_stdout(out_txt):
                return False
            if paged:
                return True
            try:
                parsed = json.loads(out_txt)
            except ValueError:
                return True
            if not isinstance(parsed, dict):
                return True
            return bool(
                _has_real_media_format(parsed.get("formats"))
                or parsed.get("subtitles")
                or parsed.get("automatic_captions")
            )

        proc = self._execute_with_cookie_fallback(
            _build_cmd,
            timeout=90 if paged else 60,
            cancel_event=cancel_event,
            stall=45 if paged else None,
            has_output_fn=_has_usable_meta,
            inspect_success_for_auth=True,
            stderr_only_auth=paged,
        )
        if proc.returncode != 0:
            merged = "\n".join(p for p in (_decode_ytdlp_stream(proc.stderr), _decode_ytdlp_stream(proc.stdout)) if p).strip()
            auth_hit, _ = _has_auth_signal(merged)
            cls_err = classify_error(merged, "youtube")
            excerpt = _extract_error_excerpt(proc.stdout, proc.stderr, max_len=400)
            msg = format_ytdlp_error(proc.returncode, proc.stdout, proc.stderr, action="获取视频信息失败")
            if auth_hit or cls_err.error_class == ErrorClass.AUTH_OR_VERIFICATION_REQUIRED:
                raise VerificationRequiredError(msg)
            raise StructuredPlatformError(
                msg,
                error_code=cls_err.error_code,
                error_class=cls_err.error_class.value,
                raw_excerpt=excerpt,
            )
        if not paged:
            info = json.loads(proc.stdout or "{}")
            if (
                isinstance(info, dict)
                and not _has_real_media_format(info.get("formats"))
                and not info.get("subtitles")
                and not info.get("automatic_captions")
            ):
                warn_txt = _decode_ytdlp_stream(proc.stderr).strip()
                if warn_txt:
                    auth_hit, _ = _has_auth_signal(warn_txt)
                    warn_cls = classify_error(warn_txt, "youtube")
                    if auth_hit or warn_cls.error_class == ErrorClass.AUTH_OR_VERIFICATION_REQUIRED:
                        raise VerificationRequiredError(
                            format_ytdlp_error(0, "", proc.stderr, action="获取视频信息失败")
                        )
                    if warn_cls.error_class == ErrorClass.PERMANENT_UNAVAILABLE:
                        raise StructuredPlatformError(
                            format_ytdlp_error(0, "", proc.stderr, action="获取视频信息失败"),
                            error_code=warn_cls.error_code,
                            error_class=warn_cls.error_class.value,
                            raw_excerpt=_extract_error_excerpt("", proc.stderr, max_len=400),
                        )
            return info
        data = _decode_ytdlp_stream(proc.stdout)
        if not data.strip():
            warn_txt = _decode_ytdlp_stream(proc.stderr).strip()
            if warn_txt:
                auth_hit, _ = _has_auth_signal(warn_txt)
                warn_cls = classify_error(warn_txt, "youtube")
                if auth_hit or warn_cls.error_class == ErrorClass.AUTH_OR_VERIFICATION_REQUIRED:
                    raise VerificationRequiredError(
                        format_ytdlp_error(0, "", proc.stderr, action="获取频道列表失败")
                    )
                if warn_cls.error_class in (ErrorClass.PERMANENT_UNAVAILABLE, ErrorClass.SYSTEM_FATAL):
                    raise StructuredPlatformError(
                        format_ytdlp_error(0, "", proc.stderr, action="获取频道列表失败"),
                        error_code=warn_cls.error_code,
                        error_class=warn_cls.error_class.value,
                        raw_excerpt=_extract_error_excerpt("", proc.stderr, max_len=400),
                    )
        entries = []
        for line in data.splitlines():
            try:
                entry = json.loads(line)
            except ValueError as exc:
                raise RuntimeError("MEDIA_CORRUPT_FINAL: NDJSON 损坏") from exc
            if not isinstance(entry, dict) or not entry.get("id") or "\ufffd" in line:
                raise RuntimeError("MEDIA_CORRUPT_FINAL: NDJSON 行无效")
            entries.append(entry)
        return dict(entries=entries, exit_code=proc.returncode,
                    truncated=bool(data and not data.endswith("\n")))

    def discover_page(self, creator_url, *, domain, creator_slug, page_index=0, page_size=50, cancel_event=None):
        if page_size <= 0 or page_index < 0:
            raise ValueError("分页参数非法")
        url = normalize_youtube_channel_feed_url(creator_url)
        start = page_index * page_size + 1
        args = ["--flat-playlist", "--dump-json", "--playlist-start", str(start),
                "--playlist-end", str(start + page_size - 1), url]
        payload = _call_compatible(self._run_ytdlp_json, args, cancel_event=cancel_event)
        entries = payload.get('entries')
        if (payload.get("exit_code", 0) or payload.get("truncated") or payload.get("bad_lines") or payload.get("malformed_lines")
                or not isinstance(entries, list) or any(not isinstance(e, dict) or not e.get("id") for e in entries)):
            raise RuntimeError("MEDIA_CORRUPT_FINAL: YouTube 发现页不完整")
        works = [self._info_to_work(e, domain=domain, creator_slug=creator_slug) for e in entries]
        return DiscoveryResult(works, extra={"discovery_complete": len(entries) < page_size,
                                             "next_page_index": page_index + 1})

    def _info_to_work(self, info: dict[str, Any], *, domain: str, creator_slug: str) -> WorkMetadata:
        vid = str(info.get("id") or "").strip()
        raw_url = str(info.get("webpage_url") or f"https://www.youtube.com/watch?v={vid}")
        parsed = parse_youtube_target(raw_url)
        upload_date = str(info.get("upload_date") or "00000000").strip()
        chapters: list[ChapterMarker] = []
        for ch in info.get("chapters") or []:
            if isinstance(ch, dict):
                chapters.append(
                    ChapterMarker(
                        start_sec=float(ch.get("start_time") or 0.0),
                        title=str(ch.get("title") or "").strip(),
                    )
                )
        return WorkMetadata(
            platform="youtube",
            item_id=vid or parsed.item_id,
            domain=domain,
            creator_slug=creator_slug,
            work_type="video",
            canonical_url=parsed.canonical_url,
            title=str(info.get("title") or "").strip(),
            publish_ts=int(info.get("timestamp") or 0),
            publish_date=upload_date if len(upload_date) == 8 else "00000000",
            duration_sec=float(info.get("duration") or 0.0),
            digg_count=int(info.get("like_count") or 0),
            comment_count=int(info.get("comment_count") or 0),
            source_creator=str(info.get("uploader") or info.get("channel") or "").strip(),
            chapters=chapters,
            video_url=str(info.get("url") or ""),
        )

    def discover_works(
        self,
        creator_url: str,
        *,
        domain: str,
        creator_slug: str,
        tracker: IncrementalStopTracker,
        is_completed_fn: Callable[[str], bool],
        stop_event: Any = None,
        start_page_index: int = 0,
        seed_works: list[WorkMetadata] | None = None,
        page_size: int = 50,
        cancel_event=None,
    ) -> DiscoveryResult:
        stop_event = cancel_event or stop_event
        target = self.parse_target(creator_url)
        if target.target_kind == "single":
            w = self.resolve_single(target.canonical_url, domain=domain, creator_slug=creator_slug, cancel_event=stop_event)
            return DiscoveryResult(works=[w], stop_reason="single", stop_message="单条 YouTube 视频已解析。")

        page_index, offset = divmod(start_page_index, page_size)
        complete = False
        kept: list[WorkMetadata] = []
        seen_ids: set[str] = set()
        # M03: Completed seed works must NOT consume new-item max_items quota!
        for sw in list(seed_works or []):
            if sw.item_id in seen_ids:
                continue
            seen_ids.add(sw.item_id)
            already = bool(is_completed_fn(sw.item_id))
            should_stop = tracker.observe(sw, already_completed=already)
            if sw.item_id in tracker.eligible_ids and not already:
                kept.append(sw)
            if should_stop:
                break
        while not tracker.stopped_early and not complete:
            if stop_event and stop_event.is_set():
                raise InterruptedError("YouTube 扫描已取消")
            page = self.discover_page(creator_url, domain=domain, creator_slug=creator_slug,
                                      page_index=page_index, page_size=page_size, cancel_event=stop_event)
            complete = page.discovery_complete
            page_index += 1
            batch, offset = page.works[offset:], 0
            for w in batch:
                if w.item_id in seen_ids:
                    continue
                seen_ids.add(w.item_id)
                already = bool(is_completed_fn(w.item_id))
                should_stop = tracker.observe(w, already_completed=already)
                if w.item_id in tracker.eligible_ids and not already:
                    kept.append(w)
                if should_stop:
                    break
        if tracker.max_items is not None and len(kept) > tracker.max_items:
            kept = kept[: tracker.max_items]
        return DiscoveryResult(
            works=kept,
            stopped_early=tracker.stopped_early,
            stop_reason=tracker.stop_reason,
            stop_message=tracker.stop_message,
            kept_top_count=tracker.kept_top_count,
            skipped_completed=tracker.skipped_completed,
            extra={"discovery_complete": complete, "next_page_index": page_index,
                   "tracker": tracker.to_state_dict()},
        )

    def _read_and_clean_vtt(self, tmp_dir: Path, preferred_lang: str = "") -> SubtitleFetchResult | None:
        vtt_files = [p for p in tmp_dir.glob("sub_*.vtt") if p.is_file() and p.stat().st_size > 0]
        if not vtt_files:
            return None
        ordered: list[Path] = []
        remaining = list(vtt_files)
        while remaining:
            best = _pick_best_vtt_file(remaining, preferred_lang=preferred_lang)
            ordered.append(best)
            remaining.remove(best)
        for chosen in ordered:
            raw_vtt = chosen.read_text(encoding="utf-8", errors="replace")
            segments = clean_overlapping_subtitles(raw_vtt)
            if segments:
                return SubtitleFetchResult("ok", segments)
        return SubtitleFetchResult("parse_failed", error_code="MEDIA_CORRUPT_FINAL")

    def _classify_subtitle_failure(self, proc) -> SubtitleFetchResult | None:
        merged = "\n".join(
            p for p in (_decode_ytdlp_stream(proc.stderr), _decode_ytdlp_stream(proc.stdout)) if p
        ).strip()
        if not merged and proc.returncode == 0:
            return None
        auth_hit, auth_code = _has_auth_signal(merged)
        error = classify_error(merged, "youtube")
        excerpt = _extract_error_excerpt(proc.stdout, proc.stderr, max_len=400)
        if auth_hit:
            return SubtitleFetchResult("auth_required", [], auth_code, excerpt)
        if proc.returncode != 0:
            status = {
                ErrorClass.AUTH_OR_VERIFICATION_REQUIRED: "auth_required",
                ErrorClass.PERMANENT_UNAVAILABLE: "permanent_unavailable",
            }.get(error.error_class, "network_failed")
            return SubtitleFetchResult(status, [], error.error_code, excerpt)
        # --ignore-no-formats-error can yield rc=0 even when YouTube served a bot check, fatal error, or video is unavailable.
        if error.error_class == ErrorClass.AUTH_OR_VERIFICATION_REQUIRED:
            return SubtitleFetchResult("auth_required", [], error.error_code, excerpt)
        if error.error_class == ErrorClass.PERMANENT_UNAVAILABLE:
            return SubtitleFetchResult("permanent_unavailable", [], error.error_code, excerpt)
        if error.error_class == ErrorClass.SYSTEM_FATAL and error.error_code != "UNCLASSIFIED_ERROR":
            return SubtitleFetchResult("network_failed", [], error.error_code, excerpt)
        return None

    def fetch_subtitles_via_ytdlp(
        self,
        canonical_url: str,
        tmp_dir: Path,
        *,
        cancel_event=None,
        sub_info: dict[str, Any] | None = None,
    ) -> SubtitleFetchResult:
        """Two-pass subtitle fetch: manual subs first, then single native auto-caption without mass translations."""
        tmp_dir.mkdir(parents=True, exist_ok=True)
        _cleanup_sub_temp_files(tmp_dir)
        ytdlp_bin = resolve_binary("yt-dlp", app_dir=self.app_dir)
        out_tmpl = str(tmp_dir / "sub_%(id)s.%(ext)s")

        def _has_vtt(_proc=None) -> bool:
            return any(p.is_file() and p.stat().st_size > 0 for p in tmp_dir.glob("sub_*.vtt"))

        try:
            # Fast single-request path when caller already fetched info.json / -J metadata.
            if sub_info is not None:
                lang_key, is_manual = _select_single_auto_sub_lang(sub_info)
                if not lang_key:
                    return SubtitleFetchResult("no_tracks")
                sub_flag = "--write-subs" if is_manual else "--write-auto-subs"

                def _build_direct(use_cookies: bool, player_client: str | None) -> list[str]:
                    return [
                        str(ytdlp_bin),
                        *self.build_ytdlp_base_args(use_cookies=use_cookies, player_client=player_client),
                        "--ignore-no-formats-error",
                        "--skip-download",
                        sub_flag,
                        "--sub-langs",
                        lang_key,
                        "--sub-format",
                        "vtt",
                        "-o",
                        out_tmpl,
                        canonical_url,
                    ]

                proc = self._execute_with_cookie_fallback(
                    _build_direct,
                    timeout=60,
                    cancel_event=cancel_event,
                    stall=30,
                    output=tmp_dir,
                    has_output_fn=_has_vtt,
                    inspect_success_for_auth=True,
                )
                vtt_res = self._read_and_clean_vtt(tmp_dir, preferred_lang=lang_key)
                if vtt_res is not None:
                    return vtt_res
                fail_res = self._classify_subtitle_failure(proc)
                return fail_res if fail_res is not None else SubtitleFetchResult("no_tracks")

            # Pass 1: Fetch manual subtitles only + write info.json (avoids auto-translation HTTP 429 storms).
            def _build_pass1(use_cookies: bool, player_client: str | None) -> list[str]:
                return [
                    str(ytdlp_bin),
                    *self.build_ytdlp_base_args(use_cookies=use_cookies, player_client=player_client),
                    "--ignore-no-formats-error",
                    "--skip-download",
                    "--write-subs",
                    "--sub-langs",
                    _MANUAL_SUB_LANG_QUERY,
                    "--sub-format",
                    "vtt",
                    "--write-info-json",
                    "-o",
                    out_tmpl,
                    canonical_url,
                ]

            proc1 = self._execute_with_cookie_fallback(
                _build_pass1,
                timeout=60,
                cancel_event=cancel_event,
                stall=30,
                output=tmp_dir,
                has_output_fn=_has_vtt,
                inspect_success_for_auth=True,
            )
            vtt_res1 = self._read_and_clean_vtt(tmp_dir)
            if vtt_res1 is not None:
                return vtt_res1

            fail_res1 = self._classify_subtitle_failure(proc1)
            if fail_res1 is not None:
                return fail_res1

            # Pass 2: Read info.json and fetch at most one native auto-caption track (never cross-lang translations).
            info_files = sorted(tmp_dir.glob("sub_*.info.json"))
            if not info_files:
                return SubtitleFetchResult("no_tracks")
            try:
                info_data = json.loads(info_files[0].read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError) as exc:
                return SubtitleFetchResult(
                    "parse_failed",
                    error_code="MEDIA_CORRUPT_FINAL",
                    raw_excerpt=scrub_sensitive_text(f"info.json 解析失败：{type(exc).__name__}: {exc}")[:400],
                )
            lang_key, is_manual = _select_single_auto_sub_lang(info_data)
            if not lang_key:
                return SubtitleFetchResult("no_tracks")
            sub_flag = "--write-subs" if is_manual else "--write-auto-subs"

            def _build_pass2(use_cookies: bool, player_client: str | None) -> list[str]:
                return [
                    str(ytdlp_bin),
                    *self.build_ytdlp_base_args(use_cookies=use_cookies, player_client=player_client),
                    "--ignore-no-formats-error",
                    "--skip-download",
                    sub_flag,
                    "--sub-langs",
                    lang_key,
                    "--sub-format",
                    "vtt",
                    "-o",
                    out_tmpl,
                    canonical_url,
                ]

            proc2 = self._execute_with_cookie_fallback(
                _build_pass2,
                timeout=60,
                cancel_event=cancel_event,
                stall=30,
                output=tmp_dir,
                has_output_fn=_has_vtt,
                inspect_success_for_auth=True,
            )
            vtt_res2 = self._read_and_clean_vtt(tmp_dir, preferred_lang=lang_key)
            if vtt_res2 is not None:
                return vtt_res2
            fail_res2 = self._classify_subtitle_failure(proc2)
            return fail_res2 if fail_res2 is not None else SubtitleFetchResult("no_tracks")
        except TimeoutError as exc:
            err_info = classify_error(exc, "youtube")
            return SubtitleFetchResult(
                "network_failed",
                error_code=err_info.error_code,
                raw_excerpt=scrub_sensitive_text(str(exc))[:400],
            )
        finally:
            _cleanup_sub_temp_files(tmp_dir)

    def resolve_single(
        self,
        canonical_url: str,
        *,
        domain: str = "",
        creator_slug: str = "_singles",
        cancel_event=None,
    ) -> WorkMetadata:
        target = self.parse_target(canonical_url)
        if self._resolver is not None:
            resolved = self._resolver(target.canonical_url)
            resolved.canonical_url = target.canonical_url
            if domain:
                resolved.domain = domain
            if creator_slug:
                resolved.creator_slug = creator_slug
            return resolved
        options = {"cancel_event": cancel_event} if cancel_event else {}
        info = _call_compatible(
            self._run_ytdlp_json,
            ["-J", "--ignore-no-formats-error", "--skip-download", target.canonical_url],
            **options,
        )
        work = self._info_to_work(info, domain=domain, creator_slug=creator_slug)
        if not work.subtitles:
            import tempfile

            with tempfile.TemporaryDirectory(prefix="cf_yt_sub_") as td:
                sub_opts = dict(options)
                sub_params = inspect.signature(self.fetch_subtitles_via_ytdlp).parameters
                if "sub_info" in sub_params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sub_params.values()):
                    sub_opts["sub_info"] = info
                result = _normalize_subtitle_fetch_result(
                    _call_compatible(self.fetch_subtitles_via_ytdlp, target.canonical_url, Path(td), **sub_opts))
                if result.status == "auth_required":
                    detail = f"{result.error_code}: {result.raw_excerpt}" if result.raw_excerpt else result.error_code
                    raise VerificationRequiredError(detail)
                if result.status not in ("ok", "no_tracks"):
                    detail = f"{result.error_code}: {result.raw_excerpt}" if result.raw_excerpt else result.error_code
                    cls_err = classify_error(result.raw_excerpt or result.error_code, "youtube", error_code=result.error_code)
                    raise StructuredPlatformError(
                        detail,
                        error_code=cls_err.error_code,
                        error_class=cls_err.error_class.value,
                        raw_excerpt=result.raw_excerpt,
                    )
                work.subtitles = result.segments
        return work

    def download_media(
        self,
        canonical_url: str,
        dest_dir: Path,
        *,
        item_id: str,
        audio_only: bool = False,
        cancel_event=None,
        progress_cb: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> Path:
        """Download audio-only or merged video into dest_dir using yt-dlp under ProcessTreeManager."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        ytdlp_bin = resolve_binary("yt-dlp", app_dir=self.app_dir)
        out_tmpl = str(dest_dir / f"{item_id}.%(ext)s")
        # Prefer direct audio-only streams; when SABR leaves only muxed streams, pick smallest stream with audio (w[acodec!=none]).
        fmt_args = (
            ["-f", "ba[ext=m4a]/ba[ext=webm]/ba/w[acodec!=none]/b"]
            if audio_only
            else ["-f", "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b", "--merge-output-format", "mp4"]
        )
        speed_args = [
            "--newline",
            "--concurrent-fragments", "8",
            "--socket-timeout", "15",
            "--retries", "3",
            "--fragment-retries", "3",
        ]

        prog_lock = threading.Lock()
        last_prog_ts = [0.0]
        last_prog_pct = [-1]

        def _on_line(channel: str, line: str) -> None:
            if progress_cb is None or channel != "stdout":
                return
            parsed = parse_ytdlp_progress_line(line, audio_only=audio_only)
            if not parsed:
                return
            with prog_lock:
                now = time.monotonic()
                pct = int(parsed["progress_pct"])
                if pct < last_prog_pct[0]:
                    return
                if pct == last_prog_pct[0] and (now - last_prog_ts[0]) < 0.25:
                    return
                if pct < 100 and (now - last_prog_ts[0]) < 0.25 and pct - last_prog_pct[0] < 1:
                    return
                last_prog_ts[0] = now
                last_prog_pct[0] = pct
            try:
                progress_cb("media_download", parsed)
            except Exception as exc:
                import logging

                logging.getLogger(__name__).warning("media_download 进度回调异常：%s", scrub_sensitive_text(str(exc))[:200])

        def _build_dl(use_cookies: bool, player_client: str | None) -> list[str]:
            return [
                str(ytdlp_bin),
                *self.build_ytdlp_base_args(use_cookies=use_cookies, player_client=player_client),
                *speed_args,
                *fmt_args,
                "-o",
                out_tmpl,
                canonical_url,
            ]

        proc = self._execute_with_cookie_fallback(
            _build_dl,
            timeout=420,
            cancel_event=cancel_event,
            stall=45,
            output=dest_dir,
            has_output_fn=lambda p: p.returncode == 0 and _find_downloaded_media(dest_dir, item_id, audio_only=audio_only) is not None,
            inspect_success_for_auth=True,
            on_output_line=_on_line if progress_cb is not None else None,
        )
        if proc.returncode != 0:
            merged = "\n".join(p for p in (_decode_ytdlp_stream(proc.stderr), _decode_ytdlp_stream(proc.stdout)) if p).strip()
            auth_hit, _ = _has_auth_signal(merged)
            cls_err = classify_error(merged, "youtube")
            excerpt = _extract_error_excerpt(proc.stdout, proc.stderr, max_len=400)
            msg = format_ytdlp_error(proc.returncode, proc.stdout, proc.stderr, action="下载视频失败")
            if auth_hit or cls_err.error_class == ErrorClass.AUTH_OR_VERIFICATION_REQUIRED:
                raise VerificationRequiredError(msg, cursor={"canonical_url": canonical_url})
            raise StructuredPlatformError(
                msg,
                error_code=cls_err.error_code,
                error_class=cls_err.error_class.value,
                raw_excerpt=excerpt,
            )
        found = _find_downloaded_media(dest_dir, item_id, audio_only=audio_only)
        if found is None:
            merged = "\n".join(p for p in (_decode_ytdlp_stream(proc.stderr), _decode_ytdlp_stream(proc.stdout)) if p).strip()
            if merged:
                auth_hit, _ = _has_auth_signal(merged)
                cls_err = classify_error(merged, "youtube")
                msg = format_ytdlp_error(0, proc.stdout, proc.stderr, action="下载视频失败")
                if auth_hit or cls_err.error_class == ErrorClass.AUTH_OR_VERIFICATION_REQUIRED:
                    raise VerificationRequiredError(msg, cursor={"canonical_url": canonical_url})
                if cls_err.error_class in (ErrorClass.PERMANENT_UNAVAILABLE, ErrorClass.ITEM_RETRYABLE, ErrorClass.SYSTEM_FATAL):
                    raise StructuredPlatformError(
                        msg,
                        error_code=cls_err.error_code,
                        error_class=cls_err.error_class.value,
                        raw_excerpt=_extract_error_excerpt(proc.stdout, proc.stderr, max_len=400),
                    )
            raise FileNotFoundError(f"yt-dlp 执行完成但未在 {dest_dir} 找到媒体文件。")
        return found

    def parse_subtitle_text(self, raw_vtt: str) -> list[SubtitleSegment]:
        return clean_overlapping_subtitles(raw_vtt)
