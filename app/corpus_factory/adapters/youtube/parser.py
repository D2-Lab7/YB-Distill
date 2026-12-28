"""YouTube parser: URL parsing, subtitle overlap cleaner, and >30m chapter/window anchoring."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qs, urlparse

from corpus_factory.adapters.base import ParsedTarget
from corpus_factory.models import ChapterMarker, SubtitleSegment, format_hms

_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_VTT_TIME_RE = re.compile(
    r"(\d{1,2}:)?(\d{2}):(\d{2})\.(\d{3})\s*-->\s*(\d{1,2}:)?(\d{2}):(\d{2})\.(\d{3})"
)
_TAG_RE = re.compile(r"<[^>]+>")


def _to_seconds(hrs: str | None, mins: str, secs: str, ms: str) -> float:
    h = int((hrs or "0:").rstrip(":")) if hrs else 0
    return h * 3600 + int(mins) * 60 + int(secs) + int(ms) / 1000.0


def extract_youtube_video_id(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    if not raw.lower().startswith(("http://", "https://")):
        raw = "https://" + raw
    parsed = urlparse(raw)
    host = parsed.netloc.lower()
    if host.endswith("youtu.be"):
        cand = parsed.path.strip("/").split("/", 1)[0]
        return cand if _YT_ID_RE.match(cand) else ""
    if "youtube.com" not in host:
        return ""
    qs = parse_qs(parsed.query)
    if "v" in qs and qs["v"]:
        cand = qs["v"][0].strip()
        if _YT_ID_RE.match(cand):
            return cand
    for prefix in ("/shorts/", "/embed/", "/live/"):
        if prefix in parsed.path:
            cand = parsed.path.split(prefix, 1)[1].split("/", 1)[0].strip()
            if _YT_ID_RE.match(cand):
                return cand
    return ""


def parse_youtube_target(raw_input: str) -> ParsedTarget:
    raw = (raw_input or "").strip()
    if not raw:
        raise ValueError("请输入有效的 YouTube 视频、播放列表或频道链接。")
    url = raw if raw.lower().startswith(("http://", "https://")) else f"https://{raw}"
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if "youtube.com" not in host and "youtu.be" not in host:
        raise ValueError(f"不是有效的 YouTube 链接：{raw_input}")

    vid = extract_youtube_video_id(url)
    if vid:
        is_shorts = "/shorts/" in parsed.path.lower()
        canonical = (
            f"https://www.youtube.com/shorts/{vid}"
            if is_shorts
            else f"https://www.youtube.com/watch?v={vid}"
        )
        return ParsedTarget(
            platform="youtube",
            target_kind="single",
            item_id=vid,
            canonical_url=canonical,
            raw_url=url,
            work_type_hint="video",
        )

    qs = parse_qs(parsed.query)
    if "/playlist" in parsed.path.lower() and qs.get("list"):
        list_id = qs["list"][0].strip()
        return ParsedTarget(
            platform="youtube",
            target_kind="playlist",
            item_id=list_id,
            canonical_url=f"https://www.youtube.com/playlist?list={list_id}",
            raw_url=url,
        )

    if parsed.path.startswith("/@"):
        handle = parsed.path.split("/", 2)[1]
        return ParsedTarget(
            platform="youtube",
            target_kind="creator",
            item_id=handle,
            canonical_url=f"https://www.youtube.com/{handle}/videos",
            raw_url=url,
        )

    if parsed.path.startswith("/channel/"):
        cid = parsed.path.split("/channel/", 1)[1].split("/", 1)[0]
        return ParsedTarget(
            platform="youtube",
            target_kind="creator",
            item_id=cid,
            canonical_url=f"https://www.youtube.com/channel/{cid}/videos",
            raw_url=url,
        )

    raise ValueError(f"未能识别的 YouTube URL 格式：{raw_input}")


def clean_overlapping_subtitles(raw_vtt: str) -> list[SubtitleSegment]:
    """Clean WebVTT/SRT rolling duplicate lines and inline timestamp tags into ordered segments."""
    if not (raw_vtt or "").strip():
        return []

    raw_cues: list[SubtitleSegment] = []
    lines = raw_vtt.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    idx = 0
    while idx < len(lines):
        line = lines[idx].strip()
        m = _VTT_TIME_RE.search(line)
        if not m:
            idx += 1
            continue
        start_sec = _to_seconds(m.group(1), m.group(2), m.group(3), m.group(4))
        end_sec = _to_seconds(m.group(5), m.group(6), m.group(7), m.group(8))
        idx += 1
        cue_lines: list[str] = []
        while idx < len(lines) and lines[idx].strip():
            cleaned = _TAG_RE.sub("", lines[idx]).replace("&nbsp;", " ").strip()
            if cleaned and not cleaned.isdigit():
                cue_lines.append(cleaned)
            idx += 1
        if not cue_lines:
            continue
        joined = " ".join(cue_lines).strip()
        joined = re.sub(r"\s+", " ", joined)
        if joined:
            raw_cues.append(SubtitleSegment(start_sec=start_sec, end_sec=end_sec, text=joined))

    # Deduplicate rolling overlap suffixes/prefixes typical of YouTube auto-captions
    deduped: list[SubtitleSegment] = []
    for cue in raw_cues:
        if not deduped:
            deduped.append(cue)
            continue
        prev = deduped[-1]
        if cue.text == prev.text:
            deduped[-1] = SubtitleSegment(prev.start_sec, max(prev.end_sec, cue.end_sec), prev.text)
            continue
        if cue.text.startswith(prev.text):
            # Rolling caption expanded previous line -> replace with expanded line keeping start
            deduped[-1] = SubtitleSegment(prev.start_sec, max(prev.end_sec, cue.end_sec), cue.text)
            continue
        # Remove overlapping suffix of prev that equals prefix of cue
        overlap = _find_overlap_len(prev.text, cue.text)
        if overlap >= 4:
            remainder = cue.text[overlap:].strip()
            if not remainder:
                deduped[-1] = SubtitleSegment(prev.start_sec, max(prev.end_sec, cue.end_sec), prev.text)
                continue
            deduped.append(SubtitleSegment(cue.start_sec, cue.end_sec, remainder))
            continue
        deduped.append(cue)
    return deduped


def _find_overlap_len(prev_text: str, next_text: str) -> int:
    max_len = min(len(prev_text), len(next_text), 120)
    for size in range(max_len, 3, -1):
        if prev_text.endswith(next_text[:size]):
            return size
    return 0


def build_long_video_anchors(
    duration_sec: float,
    chapters: list[ChapterMarker] | None = None,
    *,
    long_threshold_sec: float = 1800.0,
    window_sec: float = 300.0,
) -> list[ChapterMarker]:
    """For videos > 30 min, use native chapters or fall back to fixed 5-min [HH:MM:SS] anchors."""
    if duration_sec <= long_threshold_sec and not chapters:
        return []
    if chapters:
        ordered = sorted(chapters, key=lambda c: c.start_sec)
        return [
            ChapterMarker(start_sec=max(0.0, c.start_sec), title=(c.title or "章节").strip())
            for c in ordered
        ]
    anchors: list[ChapterMarker] = []
    t = 0.0
    step = max(300.0, min(600.0, float(window_sec)))
    idx = 1
    while t < duration_sec:
        anchors.append(ChapterMarker(start_sec=t, title=f"分段 {idx:02d}"))
        t += step
        idx += 1
    return anchors


def render_anchored_transcript(
    segments: list[SubtitleSegment],
    *,
    duration_sec: float,
    chapters: list[ChapterMarker] | None = None,
    subtitle_source: str = "",
) -> str:
    """Format subtitle/transcript segments with [HH:MM:SS] anchors for >30m videos."""
    if not segments:
        return ""
    anchors = build_long_video_anchors(duration_sec, chapters)
    if not anchors:
        return "\n".join(f"[{format_hms(s.start_sec)}] {s.text}" for s in segments)

    out_lines: list[str] = []
    anchor_idx = 0
    for seg in segments:
        while anchor_idx < len(anchors) and seg.start_sec >= anchors[anchor_idx].start_sec:
            a = anchors[anchor_idx]
            out_lines.append(f"\n### [{format_hms(a.start_sec)}] {a.title}\n")
            anchor_idx += 1
        out_lines.append(f"- [{format_hms(seg.start_sec)}] {seg.text}")

    header = ""
    if subtitle_source == "subtitle_direct":
        header = "> 采集方式：字幕直通（已跳过 Whisper 转写）\n\n"
    return (header + "\n".join(out_lines).strip()).strip()
