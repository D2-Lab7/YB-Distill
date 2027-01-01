"""Abstract PlatformAdapter contract and unified IncrementalStopTracker."""

from __future__ import annotations

import socket
import threading
import time
from contextlib import contextmanager
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from corpus_factory.models import SubtitleSegment, WorkMetadata


def normalize_since_date(since_date: str | None) -> tuple[str, str]:
    """Validate optional YYYY-MM-DD date string -> (iso_yyyy_mm_dd, compact_yyyymmdd)."""
    raw = (since_date or "").strip()
    if not raw:
        return "", ""
    try:
        dt = datetime.strptime(raw, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"最早发布日期格式非法（须为 YYYY-MM-DD）：{raw}") from exc
    return dt.strftime("%Y-%m-%d"), dt.strftime("%Y%m%d")


@dataclass(frozen=True)
class ParsedTarget:
    platform: str
    target_kind: str  # "single" | "creator" | "playlist"
    item_id: str
    canonical_url: str
    raw_url: str
    work_type_hint: str = "video"


@dataclass
class AuthCheckResult:
    status: str  # "logged_in" | "not_logged_in" | "expired" | "unsupported" | "error"
    account_label: str = ""
    message: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "status": self.status,
            "account_label": self.account_label,
            "message": self.message,
        }


class VerificationRequiredError(RuntimeError):
    """Raised when a platform requires manual captcha, bot check, or login completion before continuing."""

    def __init__(
        self,
        message: str,
        *,
        partial_works: list[WorkMetadata] | None = None,
        cursor: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.partial_works: list[WorkMetadata] = list(partial_works or [])
        self.cursor: dict[str, Any] = dict(cursor or {})


class StructuredPlatformError(RuntimeError):
    """Platform error preserving original classifier output across user-facing formatting."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str,
        error_class: str,
        raw_excerpt: str = "",
    ) -> None:
        super().__init__(message)
        self.error_code = str(error_code or "")
        self.error_class = str(error_class or "")
        self.raw_excerpt = str(raw_excerpt or "")


@dataclass
class DiscoveryResult:
    works: list[WorkMetadata]
    stopped_early: bool = False
    stop_reason: str = ""
    stop_message: str = ""
    kept_top_count: int = 0
    skipped_completed: int = 0
    extra: dict[str, Any] = field(default_factory=dict)


    @property
    def discovery_complete(self):
        return self.extra.get("discovery_complete", not self.stop_reason.startswith("incomplete_"))


@dataclass(frozen=True)
class PlatformCapabilities:
    platform: str
    implemented: bool = True
    supports_subtitles: bool = False
    supports_images: bool = False
    supports_playlist: bool = False


@dataclass
class SubtitleFetchResult:
    status: str
    segments: list[SubtitleSegment] = field(default_factory=list)
    error_code: str = ""
    raw_excerpt: str = ""

    # 兼容尚未升级的同步路由。
    def __iter__(self):
        return iter(self.segments)

    def __len__(self):
        return len(self.segments)

    def __getitem__(self, index):
        return self.segments[index]


def _normalize_subtitle_fetch_result(res):
    if isinstance(res, SubtitleFetchResult):
        return res
    if isinstance(res, list) and all(isinstance(s, SubtitleSegment) for s in res):
        return SubtitleFetchResult("ok" if res else "no_tracks", res)
    raise TypeError("字幕返回值非法")


class IncrementalStopTracker:
    """Unified early-stop tracker: preserves is_top, 5-item non-top date cutoff, max_items, and incremental stop."""

    def __init__(
        self,
        *,
        threshold: int = 10,
        force_full_rescan: bool = False,
        since_date: str = "",
        date_stop_consecutive: int = 5,
        max_items: int | None = None,
    ) -> None:
        if threshold < 1:
            raise ValueError("early_stop threshold 必须 >= 1")
        if date_stop_consecutive < 1:
            raise ValueError("date_stop_consecutive 必须 >= 1")
        if max_items is not None and max_items < 1:
            raise ValueError("max_items 必须为正整数。")

        self.threshold = threshold
        self.force_full_rescan = force_full_rescan
        self.since_date_iso, self.since_date_yyyymmdd = normalize_since_date(since_date)
        self.date_stop_consecutive = date_stop_consecutive
        self.max_items = max_items

        self.consecutive_done = 0
        self.consecutive_too_old = 0
        self.skipped_completed = 0
        self.kept_top_count = 0
        self.eligible_count = 0
        self.eligible_ids: set[str] = set()
        self.new_eligible_count = 0
        self.new_eligible_ids: set[str] = set()
        self.seen_ids: set[str] = set()
        self.stopped_early = False
        self.stop_reason = ""
        self.stop_message = ""

    def to_state_dict(self):
        return {k: sorted(v) if isinstance(v, set) else v for k, v in vars(self).items()}

    @classmethod
    def from_state_dict(cls, state):
        obj = cls(threshold=state["threshold"], since_date=state["since_date_iso"],
                  max_items=state["max_items"], force_full_rescan=state["force_full_rescan"],
                  date_stop_consecutive=state["date_stop_consecutive"])
        for key, value in vars(obj).items():
            setattr(obj, key, set(state[key]) if isinstance(value, set) else state[key])
        if not (obj.new_eligible_ids <= obj.eligible_ids <= obj.seen_ids
                and len(obj.eligible_ids) == obj.eligible_count
                and len(obj.new_eligible_ids) == obj.new_eligible_count):
            raise ValueError("增量扫描断点集合不一致")
        return obj

    def is_eligible(self, work: WorkMetadata) -> bool:
        if work.is_top:
            return True
        if self.since_date_yyyymmdd and work.publish_date and work.publish_date != "00000000":
            return work.publish_date >= self.since_date_yyyymmdd
        return True

    def observe(self, work: WorkMetadata, *, already_completed: bool) -> bool:
        if work.item_id in self.seen_ids:
            return False
        self.seen_ids.add(work.item_id)

        if already_completed:
            self.skipped_completed += 1

        # Pinned works ALWAYS stay and NEVER increment date or completed stop streaks
        if work.is_top:
            self.kept_top_count += 1
            self.eligible_count += 1
            self.eligible_ids.add(work.item_id)
            if not already_completed:
                self.new_eligible_count += 1
                self.new_eligible_ids.add(work.item_id)
            if self.max_items is not None and self.new_eligible_count >= self.max_items:
                self.stopped_early = True
                self.stop_reason = "max_items"
                self.stop_message = (
                    f"触发条数上限早停：已收集 {self.new_eligible_count}/{self.max_items} 条新增作品（含保留置顶 {self.kept_top_count} 条，跳过已完成 {self.skipped_completed} 条）"
                )
                return True
            return False

        if self.since_date_yyyymmdd and work.publish_date and work.publish_date != "00000000":
            if work.publish_date < self.since_date_yyyymmdd:
                self.consecutive_too_old += 1
                if self.consecutive_too_old >= self.date_stop_consecutive:
                    self.stopped_early = True
                    self.stop_reason = "date_cutoff"
                    self.stop_message = (
                        f"触发日期早停：连续 {self.consecutive_too_old} 条非置顶早于 {self.since_date_iso}"
                        f"（已保留置顶 {self.kept_top_count} 条）"
                    )
                    return True
                return False
            self.consecutive_too_old = 0

        self.eligible_count += 1
        self.eligible_ids.add(work.item_id)
        if not already_completed:
            self.new_eligible_count += 1
            self.new_eligible_ids.add(work.item_id)

        if self.max_items is not None and self.new_eligible_count >= self.max_items:
            self.stopped_early = True
            self.stop_reason = "max_items"
            self.stop_message = (
                f"触发条数上限早停：已收集 {self.new_eligible_count}/{self.max_items} 条新增作品（含保留置顶 {self.kept_top_count} 条，跳过已完成 {self.skipped_completed} 条）"
            )
            return True

        if already_completed:
            self.consecutive_done += 1
        else:
            self.consecutive_done = 0

        if (not self.force_full_rescan) and (self.consecutive_done >= self.threshold):
            self.stopped_early = True
            self.stop_reason = "incremental_completed"
            self.stop_message = (
                f"触发增量早停：连续 {self.consecutive_done} 条非置顶已完成"
                f"（已保留置顶 {self.kept_top_count} 条）"
            )
            return True
        return False


def filter_works_by_range(
    works: list[WorkMetadata],
    *,
    since_date_yyyymmdd: str = "",
    max_items: int | None = None,
    skip_completed_ids: set[str] | None = None,
) -> list[WorkMetadata]:
    """Keep all is_top=True items, drop non-top older than since_date, skip completed IDs before max_items cap."""
    skip_set = skip_completed_ids or set()
    filtered: list[WorkMetadata] = []
    for w in works:
        if w.item_id in skip_set:
            continue
        if w.is_top:
            filtered.append(w)
            continue
        if since_date_yyyymmdd and w.publish_date and w.publish_date != "00000000":
            if w.publish_date < since_date_yyyymmdd:
                continue
        filtered.append(w)

    if max_items is not None and max_items > 0 and len(filtered) > max_items:
        pinned = [w for w in filtered if w.is_top]
        non_pinned = [w for w in filtered if not w.is_top]
        if len(pinned) >= max_items:
            return pinned[:max_items]
        return pinned + non_pinned[: max_items - len(pinned)]
    return filtered


class PlatformAdapter(ABC):
    """Unified interface for platform plugins (douyin, youtube, xiaohongshu, tiktok)."""

    platform_name: str = ""
    implemented: bool = False

    @abstractmethod
    def can_handle(self, raw_input: str) -> bool:
        """Return True if raw_input belongs to this platform."""

    @abstractmethod
    def parse_target(self, raw_input: str) -> ParsedTarget:
        """Parse share text or URL into a canonical target with permanent canonical_url."""

    @abstractmethod
    def check_auth(self) -> AuthCheckResult:
        """Inspect platform authentication status without exposing cookies."""

    @abstractmethod
    def start_manual_verification(self) -> dict[str, Any]:
        """Launch headed browser for manual captcha/login completion."""

    @abstractmethod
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
    ) -> DiscoveryResult:
        """Discover works from creator homepage/channel/playlist with early-stop rules."""

    @abstractmethod
    def resolve_single(
        self,
        canonical_url: str,
        *,
        domain: str = "",
        creator_slug: str = "_singles",
    ) -> WorkMetadata:
        """Resolve latest playable media/image/subtitle metadata from canonical_url."""

    def fetch_subtitles(self, work: WorkMetadata) -> list[SubtitleSegment]:
        """Optional subtitle fast-path (returns empty list if platform has no subtitles)."""
        return list(work.subtitles)



@contextmanager
def observe_http(client, cancel_event, *, deadline=None, stall_timeout=None):
    """每次请求独立拥有 Client。关闭前先唤醒正在阻塞的 socket.recv。"""
    if cancel_event is None and deadline is None and stall_timeout is None:
        yield lambda: None
        return
    done = threading.Event()
    last = time.monotonic()
    stream = None
    errors = []

    def beat():
        nonlocal last
        last = time.monotonic()

    def trace(name, info):
        nonlocal stream
        if name.endswith(("connect_tcp.complete", "start_tls.complete")):
            stream = info.get("return_value")

    def attach(request):
        request.extensions["trace"] = trace

    def watch():
        while not done.wait(0.05):
            now = time.monotonic()
            if cancel_event and cancel_event.is_set():
                errors.append(InterruptedError("HTTP 请求已取消"))
            elif deadline and now >= deadline:
                errors.append(TimeoutError("PROC_HARD_TIMEOUT"))
            elif stall_timeout and now - last >= stall_timeout:
                errors.append(TimeoutError("PROC_STALL_TIMEOUT"))
            else:
                continue
            try:
                sock = stream.get_extra_info("socket") if stream else None
                if sock:
                    sock.shutdown(socket.SHUT_RDWR)
            except OSError as exc:
                errors[0].add_note(str(exc))
            finally:
                client.close()
            return

    if cancel_event and cancel_event.is_set():
        raise InterruptedError("HTTP 请求已取消")
    if deadline and time.monotonic() >= deadline:
        raise TimeoutError("PROC_HARD_TIMEOUT")
    if hasattr(client, "event_hooks"):
        client.event_hooks["request"].append(attach)
    thread = threading.Thread(target=watch)
    thread.start()
    try:
        yield beat
    finally:
        done.set()
        thread.join()
        if errors:
            raise errors[0]
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("HTTP 请求已取消")
        if deadline and time.monotonic() >= deadline:
            raise TimeoutError("PROC_HARD_TIMEOUT")
