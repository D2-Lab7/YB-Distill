"""Shared domain models, track identifiers, and goal-oriented outcome classification."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

TrackType = Literal["image_carousel", "speech_standard", "visual_demo", "visual_only"]
HarvestScope = Literal["creator", "single"]
WorkType = Literal["video", "image", "audio", "document"]
WorkStatus = Literal["pending", "completed", "failed", "waiting_verification",
                     "failed_retryable", "failed_fatal", "skipped_permanent"]

VALID_TRACKS: tuple[str, ...] = (
    "image_carousel",
    "speech_standard",
    "visual_demo",
    "visual_only",
)


@dataclass(frozen=True)
class SubtitleSegment:
    start_sec: float
    end_sec: float
    text: str


@dataclass(frozen=True)
class ChapterMarker:
    start_sec: float
    title: str


@dataclass
class WorkMetadata:
    platform: str
    item_id: str
    domain: str
    creator_slug: str
    work_type: WorkType
    canonical_url: str
    title: str = ""
    harvest_scope: HarvestScope = "creator"
    is_top: bool = False
    publish_ts: int = 0
    publish_date: str = "00000000"
    duration_sec: float = 0.0
    digg_count: int = 0
    collect_count: int = 0
    comment_count: int = 0
    share_count: int = 0
    video_url: str = ""
    video_urls: dict[str, list[str]] = field(default_factory=dict)
    image_urls: list[str] = field(default_factory=list)
    source_creator: str = ""
    chapters: list[ChapterMarker] = field(default_factory=list)
    subtitles: list[SubtitleSegment] = field(default_factory=list)
    user_note: str = ""
    single_perspective: str = "domain_lens"
    content_type_hint: str = ""


def classify_content_status(
    *,
    status: str,
    content_type: str,
    transcript_chars: int,
    ocr_chars: int,
    keyframe_count: int,
    image_count: int = 0,
) -> str:
    """Goal-oriented readiness; visual_only items with keyframes are NEVER dropped as empty."""
    if status == "skipped_permanent":
        return status
    if status in ("failed", "failed_retryable", "failed_fatal"):
        return "failed"
    if status == "waiting_verification":
        return "waiting_verification"
    if content_type == "visual_only" and keyframe_count > 0:
        return "ready"
    if content_type == "image_carousel":
        if ocr_chars > 0 or image_count > 0:
            return "ready"
        return "empty" if status == "completed" else "pending"
    if transcript_chars > 0 or ocr_chars > 0:
        return "ready"
    if status == "completed":
        return "ready" if keyframe_count > 0 else "empty"
    return "pending"


def format_timestamp(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def format_hms(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    return f"{hrs:02d}:{mins:02d}:{secs:02d}"
