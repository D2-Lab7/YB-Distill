"""YouTube adapter powered by yt-dlp with independent proxy, cookies, and subtitle fast-path."""

from __future__ import annotations

import json
import inspect
from pathlib import Path
from typing import Any, Callable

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


def _extract_error_excerpt(stdout: str | bytes | None, stderr: str | bytes | None, *, max_len: int = 400) -> str:
    err_text = _decode_ytdlp_stream(stderr).strip()
    out_text = _decode_ytdlp_stream(stdout).strip()
    combined = "\n".join(p for p in (err_text, out_text) if p).strip()
    if not combined:
        return ""
    lines = [ln.strip() for ln in combined.splitlines() if ln.strip()]
    priority = [ln for ln in lines if ln.upper().startswith(("ERROR:", "WARNING:")) or "error" in ln.lower()]
    summary = " | ".join(priority if priority else lines)
    return scrub_sensitive_text(summary)[:max_len]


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
        if not text:
            return True
        if text.lower() in ("null", "{}", "[]", "none"):
            return True
        return False

    parts: list[str] = []
    if err_text:
        parts.append(err_text)
    if out_text and not _is_trivial_stdout(out_text):
        # Avoid dumping huge JSON payloads when stderr already contains the real diagnostic
        if not (err_text and out_text.startswith("{") and len(out_text) > 300):
            parts.append(out_text)

    combined = "\n".join(parts).strip()
    lines = [ln.strip() for ln in combined.splitlines() if ln.strip()]
    priority = [ln for ln in lines if ln.upper().startswith(("ERROR:", "WARNING:")) or "error" in ln.lower()]
    summary = " | ".join(priority if priority else lines)
    if len(summary) > 450:
        summary = summary[:447] + "..."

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

    def can_handle(self, raw_input: str) -> bool:
        low = (raw_input or "").lower()
        return "youtube.com" in low or "youtu.be" in low

    def parse_target(self, raw_input: str) -> ParsedTarget:
        return parse_youtube_target(raw_input)

    def build_ytdlp_base_args(self) -> list[str]:
        # Always disable implicit host runtimes (e.g. system deno) before explicitly registering bundled runtime.
        args: list[str] = ["--no-color", "--no-js-runtimes"]
        js_rt = resolve_js_runtime(app_dir=self.app_dir)
        if js_rt is not None:
            rt_name, rt_path = js_rt
            args.extend(["--js-runtimes", f"{rt_name}:{rt_path}"])
        if self.proxy_url:
            args.extend(["--proxy", self.proxy_url])
        if self.cookies_path and self.cookies_path.is_file():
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

    def _execute(self, cmd, timeout, cancel_event, stall=None, output=None):
        from corpus_factory.media.ffmpeg_tools import run_observed

        snapshot = self.auth_store.snapshot() if self.auth_store else None
        sub_env = build_subprocess_env_with_bin(app_dir=self.app_dir)
        proc = run_observed(self.proc_manager, cmd, timeout=timeout, stall_timeout=stall,
                            output_path=output, cancel_event=cancel_event, use_suspended=self.use_suspended,
                            env=sub_env)
        if proc.returncode:
            merged = "\n".join(p for p in (_decode_ytdlp_stream(proc.stderr), _decode_ytdlp_stream(proc.stdout)) if p).strip()
            error = classify_error(merged, "youtube")
            if snapshot and error.error_code == "YT_COOKIES_EXPIRED":
                self.auth_store.mark_expired(snapshot)
            elif snapshot and error.error_code == "YT_BOT_OR_LOGIN":
                self.auth_store.mark_bot_verification(snapshot)
        return proc

    def _run_ytdlp_json(self, args: list[str], *, cancel_event=None) -> dict[str, Any]:
        ytdlp_bin = resolve_binary("yt-dlp", app_dir=self.app_dir)
        cmd = [str(ytdlp_bin), *self.build_ytdlp_base_args(), *args]
        paged = "--dump-json" in args
        proc = self._execute(cmd, 90 if paged else 60, cancel_event, 45 if paged else None)
        if proc.returncode != 0:
            merged = "\n".join(p for p in (_decode_ytdlp_stream(proc.stderr), _decode_ytdlp_stream(proc.stdout)) if p).strip()
            cls_err = classify_error(merged, "youtube")
            excerpt = _extract_error_excerpt(proc.stdout, proc.stderr, max_len=400)
            msg = format_ytdlp_error(proc.returncode, proc.stdout, proc.stderr, action="获取视频信息失败")
            if cls_err.error_class == ErrorClass.AUTH_OR_VERIFICATION_REQUIRED:
                raise VerificationRequiredError(msg)
            raise StructuredPlatformError(
                msg,
                error_code=cls_err.error_code,
                error_class=cls_err.error_class.value,
                raw_excerpt=excerpt,
            )
        if not paged:
            return json.loads(proc.stdout or "{}")
        data = _decode_ytdlp_stream(proc.stdout)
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

    def fetch_subtitles_via_ytdlp(self, canonical_url: str, tmp_dir: Path, *, cancel_event=None) -> SubtitleFetchResult:
        """Download manual or auto VTT subtitles via yt-dlp and clean overlapping cues (M05)."""
        tmp_dir.mkdir(parents=True, exist_ok=True)
        for old in tmp_dir.glob("sub_*.vtt"):
            old.unlink()
        ytdlp_bin = resolve_binary("yt-dlp", app_dir=self.app_dir)
        out_tmpl = str(tmp_dir / "sub_%(id)s.%(ext)s")
        cmd = [
            str(ytdlp_bin),
            *self.build_ytdlp_base_args(),
            "--ignore-no-formats-error",
            "--skip-download",
            "--write-subs",
            "--write-auto-subs",
            "--sub-langs",
            "zh.*,en.*,ja.*",
            "--sub-format",
            "vtt",
            "-o",
            out_tmpl,
            canonical_url,
        ]
        try:
            proc = self._execute(cmd, 60, cancel_event, 30, tmp_dir)
        except TimeoutError as exc:
            err_info = classify_error(exc, "youtube")
            return SubtitleFetchResult("network_failed", error_code=err_info.error_code, raw_excerpt=scrub_sensitive_text(str(exc))[:400])
        if proc.returncode != 0:
            merged = "\n".join(p for p in (_decode_ytdlp_stream(proc.stderr), _decode_ytdlp_stream(proc.stdout)) if p).strip()
            error = classify_error(merged, "youtube")
            status = {ErrorClass.AUTH_OR_VERIFICATION_REQUIRED: "auth_required",
                      ErrorClass.PERMANENT_UNAVAILABLE: "permanent_unavailable"}.get(error.error_class, "network_failed")
            excerpt = _extract_error_excerpt(proc.stdout, proc.stderr, max_len=400)
            return SubtitleFetchResult(status, [], error.error_code, excerpt)
        vtt_files = sorted(tmp_dir.glob("sub_*.vtt"))
        if not vtt_files:
            return SubtitleFetchResult("no_tracks")
        raw_vtt = vtt_files[0].read_text(encoding="utf-8", errors="replace")
        for f in vtt_files:
            f.unlink()
        segments = clean_overlapping_subtitles(raw_vtt)
        return (SubtitleFetchResult("ok", segments) if segments else
                SubtitleFetchResult("parse_failed", error_code="MEDIA_CORRUPT_FINAL"))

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
        info = _call_compatible(self._run_ytdlp_json, ["-J", "--skip-download", target.canonical_url], **options)
        work = self._info_to_work(info, domain=domain, creator_slug=creator_slug)
        if not work.subtitles:
            import tempfile

            with tempfile.TemporaryDirectory(prefix="cf_yt_sub_") as td:
                result = _normalize_subtitle_fetch_result(
                    _call_compatible(self.fetch_subtitles_via_ytdlp, target.canonical_url, Path(td), **options))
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

    def download_media(self, canonical_url: str, dest_dir: Path, *, item_id: str, cancel_event=None) -> Path:
        """Download video into dest_dir using yt-dlp under ProcessTreeManager."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        ytdlp_bin = resolve_binary("yt-dlp", app_dir=self.app_dir)
        out_tmpl = str(dest_dir / f"{item_id}.%(ext)s")
        cmd = [
            str(ytdlp_bin),
            *self.build_ytdlp_base_args(),
            "-f",
            "mp4/bestvideo[ext=mp4]+bestaudio[ext=m4a]/best",
            "-o",
            out_tmpl,
            canonical_url,
        ]
        proc = self._execute(cmd, 420, cancel_event, 45, dest_dir)
        if proc.returncode != 0:
            merged = "\n".join(p for p in (_decode_ytdlp_stream(proc.stderr), _decode_ytdlp_stream(proc.stdout)) if p).strip()
            cls_err = classify_error(merged, "youtube")
            excerpt = _extract_error_excerpt(proc.stdout, proc.stderr, max_len=400)
            msg = format_ytdlp_error(proc.returncode, proc.stdout, proc.stderr, action="下载视频失败")
            if cls_err.error_class == ErrorClass.AUTH_OR_VERIFICATION_REQUIRED:
                raise VerificationRequiredError(msg, cursor={"canonical_url": canonical_url})
            raise StructuredPlatformError(
                msg,
                error_code=cls_err.error_code,
                error_class=cls_err.error_class.value,
                raw_excerpt=excerpt,
            )
        matches = sorted(dest_dir.glob(f"{item_id}.*"))
        media_files = [m for m in matches if m.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov")]
        if not media_files:
            raise FileNotFoundError(f"yt-dlp 执行完成但未在 {dest_dir} 找到媒体文件。")
        return media_files[0]

    def parse_subtitle_text(self, raw_vtt: str) -> list[SubtitleSegment]:
        return clean_overlapping_subtitles(raw_vtt)
