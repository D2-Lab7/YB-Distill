"""Douyin parser: URL/share-text extraction, layered multi-CDN failover, and work normalization."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

from corpus_factory.adapters.base import ParsedTarget
from corpus_factory.models import WorkMetadata

_DOUYIN_URL_RE = re.compile(
    r"(?:https?://)?(?:(?:v|www|m|live)\.)?(?:douyin|iesdouyin)\.com/[^\s\u4e00-\u9fff，。！？、；：（）【】《》\"'<>]+",
    re.IGNORECASE,
)
_ITEM_ID_RE = re.compile(r"/(?:video|note|slides|share/video|share/note)/(\d{8,24})", re.IGNORECASE)


def _encode_url_path_segment(decoded_seg: str) -> str:
    out: list[str] = []
    for ch in decoded_seg:
        if ord(ch) > 127:
            out.append(ch)
        elif ch.isascii() and (ch.isalnum() or ch in "@._~-"):
            out.append(ch)
        else:
            out.append(quote(ch, safe=""))
    return "".join(out)


def extract_douyin_item_id(url: str) -> str:
    if not url:
        return ""
    parsed = urlparse(url)
    try:
        safe_path = _safe_unquote_path(parsed.path)
    except ValueError:
        return ""
    m = _ITEM_ID_RE.search(safe_path)
    if m:
        return m.group(1)
    qs = parse_qs(parsed.query)
    for key in ("modal_id", "aweme_id", "item_ids"):
        vals = qs.get(key)
        if vals and str(vals[0]).strip().isdigit() and len(str(vals[0]).strip()) >= 8:
            return str(vals[0]).strip()
    return ""


def _safe_unquote_path(path: str) -> str:
    raw_path = path or ""
    if not raw_path:
        return ""
    segments: list[str] = []
    for seg in raw_path.split("/"):
        decoded = unquote(seg)
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in decoded):
            raise ValueError("链接包含非法控制字符。")
        if "/" in decoded or "\\" in decoded or decoded in (".", "..") or ".." in decoded:
            raise ValueError("链接包含非法路径编码。")
        segments.append(decoded)
    return "/".join(segments)


def parse_douyin_targets(raw_text: str) -> list[ParsedTarget]:
    """Extract deduplicated Douyin targets from share text, short links, /video/, /note/, or /user/."""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("请输入有效的抖音链接或分享口令。")

    targets: list[ParsedTarget] = []
    seen: set[str] = set()
    for match in _DOUYIN_URL_RE.finditer(text):
        url = match.group(0).strip().rstrip(".,;!?)]}”’")
        if not url.lower().startswith(("http://", "https://")):
            url = "https://" + url
        parsed = urlparse(url)
        safe_path = _safe_unquote_path(parsed.path)
        if parsed.netloc.lower() == "v.douyin.com" and not safe_path.endswith("/"):
            url = url + "/"

        item_id = extract_douyin_item_id(url)
        if item_id:
            is_note = "/note/" in url.lower() or "/share/note/" in url.lower() or "/slides/" in url.lower()
            canonical = f"https://www.douyin.com/{'note' if is_note else 'video'}/{item_id}"
            kind = "single"
            w_hint = "image" if is_note else "video"
            dedup = f"id:{item_id}"
        elif "/user/" in safe_path:
            sec_uid = safe_path.split("/user/", 1)[1].split("/", 1)[0].strip()
            encoded_sec = _encode_url_path_segment(sec_uid)
            canonical = f"https://www.douyin.com/user/{encoded_sec}" if sec_uid else url
            kind = "creator"
            w_hint = "video"
            dedup = f"user:{sec_uid or url.lower()}"
        else:
            canonical = url
            kind = "single"
            w_hint = "video"
            dedup = f"url:{url.rstrip('/').lower()}"

        if dedup in seen:
            continue
        seen.add(dedup)
        targets.append(
            ParsedTarget(
                platform="douyin",
                target_kind=kind,
                item_id=item_id,
                canonical_url=canonical,
                raw_url=url,
                work_type_hint=w_hint,
            )
        )

    if not targets:
        raise ValueError("未识别到有效的抖音链接（支持分享口令、v.douyin.com、/video/、/note/、modal_id= 或 /user/）。")
    return targets


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _collect_http_urls(url_list: Any) -> list[str]:
    if not isinstance(url_list, list):
        return []
    https_u, http_u, seen = [], [], set()
    for item in url_list:
        if not isinstance(item, str):
            continue
        u = item.strip()
        if not u or u in seen:
            continue
        if u.startswith("https://"):
            seen.add(u)
            https_u.append(u)
        elif u.startswith("http://"):
            seen.add(u)
            http_u.append(u)
    return https_u + http_u


def _dedup_urls(urls: list[str]) -> list[str]:
    out, seen = [], set()
    for u in urls:
        s = (u or "").strip()
        if s.startswith(("http://", "https://")) and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def extract_layered_video_urls(video_obj: Any) -> dict[str, list[str]]:
    """Extract Douyin CDN direct URLs layered into low_br, clear_720p, and all."""
    if not isinstance(video_obj, dict):
        return {"low_br": [], "clear_720p": [], "all": []}

    entries: list[dict[str, Any]] = []
    bit_rates = video_obj.get("bit_rate")
    if isinstance(bit_rates, list):
        for entry in bit_rates:
            if not isinstance(entry, dict):
                continue
            play_addr = entry.get("play_addr")
            if not isinstance(play_addr, dict):
                continue
            urls = _collect_http_urls(play_addr.get("url_list"))
            if not urls:
                continue
            w = _safe_int(play_addr.get("width"), 0)
            h = _safe_int(play_addr.get("height"), 0)
            short_px = min(w, h) if w > 0 and h > 0 else 0
            entries.append(
                {
                    "br": _safe_int(entry.get("bit_rate"), 0) or 10**18,
                    "size": _safe_int(play_addr.get("data_size"), 0) or 10**18,
                    "short_px": short_px,
                    "urls": urls,
                }
            )

    fallback: list[str] = []
    for key in ("play_addr_lowbr", "play_addr_h264", "play_addr", "play_addr_265", "download_addr"):
        addr = video_obj.get(key)
        if isinstance(addr, dict):
            fallback.extend(_collect_http_urls(addr.get("url_list")))

    low_urls: list[str] = []
    for e in sorted(entries, key=lambda x: (x["br"], x["size"])):
        low_urls.extend(e["urls"])
    low_br = _dedup_urls(low_urls + fallback)

    def _clear_key(e: dict[str, Any]) -> tuple[int, int, int]:
        px = e["short_px"]
        if 640 <= px <= 840:
            return (0, abs(px - 720), e["br"])
        if px > 840:
            return (1, px - 720, e["br"])
        if px > 0:
            return (2, -px, -e["br"] if e["br"] < 10**18 else 0)
        return (3, abs(e["br"] - 1_200_000), -e["br"])

    clear_urls: list[str] = []
    for e in sorted(entries, key=_clear_key):
        clear_urls.extend(e["urls"])
    clear_720p = _dedup_urls(clear_urls + fallback)
    return {"low_br": low_br, "clear_720p": clear_720p, "all": _dedup_urls(low_br + clear_720p + fallback)}


def build_fallback_stream_groups(
    work: WorkMetadata, *, prefer_clear_720p: bool = False, max_switches: int = 2
) -> list[list[str]]:
    """Build distinct bitstream/CDN groups for decode-error failover (up to 1 + max_switches)."""
    layered = work.video_urls if isinstance(work.video_urls, dict) else {}
    low_br = _dedup_urls([str(u) for u in (layered.get("low_br") or []) if u])
    clear_720p = _dedup_urls([str(u) for u in (layered.get("clear_720p") or []) if u])
    all_urls = _dedup_urls(
        [str(u) for u in (layered.get("all") or []) if u] + low_br + clear_720p + ([work.video_url] if work.video_url else [])
    )
    if not all_urls:
        return []
    primary = clear_720p if prefer_clear_720p else low_br
    alt = low_br if prefer_clear_720p else clear_720p
    groups: list[list[str]] = []
    used: set[str] = set()
    g0 = primary or all_urls
    groups.append(g0)
    used.add(g0[0])
    alt_cand = [u for u in alt if u not in used]
    if alt_cand and len(groups) < 1 + max_switches:
        groups.append(alt_cand)
        used.add(alt_cand[0])
    for u in all_urls:
        if len(groups) >= 1 + max_switches:
            break
        if u not in used:
            groups.append([u])
            used.add(u)
    return groups


def parse_aweme_item(aweme: Any, *, creator_slug: str, domain: str) -> WorkMetadata | None:
    if not isinstance(aweme, dict):
        return None
    item_id = str(aweme.get("aweme_id") or "").strip()
    if not item_id:
        return None

    create_ts = _safe_int(aweme.get("create_time"), 0)
    publish_date = (
        datetime.fromtimestamp(create_ts, tz=timezone.utc).astimezone().strftime("%Y%m%d")
        if create_ts > 0
        else "00000000"
    )
    is_top = bool(aweme.get("is_top")) or bool(aweme.get("top_flag"))
    title = str(aweme.get("desc") or aweme.get("item_title") or "").strip()
    stats = aweme.get("statistics") if isinstance(aweme.get("statistics"), dict) else {}
    author = aweme.get("author") if isinstance(aweme.get("author"), dict) else {}
    video_obj = aweme.get("video") if isinstance(aweme.get("video"), dict) else {}
    duration_ms = _safe_int(video_obj.get("duration"), 0)
    duration_sec = round(duration_ms / 1000.0, 2) if duration_ms > 0 else 0.0

    image_urls: list[str] = []
    if isinstance(aweme.get("images"), list):
        for img in aweme["images"]:
            if isinstance(img, dict):
                urls = _collect_http_urls(img.get("url_list") or img.get("download_url_list"))
                if urls:
                    image_urls.append(urls[0])

    video_urls = extract_layered_video_urls(video_obj)
    video_url = video_urls["low_br"][0] if video_urls["low_br"] else ""
    aweme_type = _safe_int(aweme.get("aweme_type"), 0)
    is_image = aweme_type == 68 or (bool(image_urls) and not video_url)
    canonical = f"https://www.douyin.com/{'note' if is_image else 'video'}/{item_id}"

    return WorkMetadata(
        platform="douyin",
        item_id=item_id,
        domain=domain,
        creator_slug=creator_slug,
        work_type="image" if is_image else "video",
        canonical_url=canonical,
        title=title,
        is_top=is_top,
        publish_ts=create_ts,
        publish_date=publish_date,
        duration_sec=duration_sec,
        digg_count=_safe_int(stats.get("digg_count"), 0),
        collect_count=_safe_int(stats.get("collect_count"), 0),
        comment_count=_safe_int(stats.get("comment_count"), 0),
        share_count=_safe_int(stats.get("share_count"), 0),
        video_url=video_url,
        video_urls=video_urls,
        image_urls=image_urls,
        source_creator=str(author.get("nickname") or "").strip(),
    )


def extract_sec_uid_from_url(url: str) -> str:
    """Extract Douyin creator sec_uid from a /user/<sec_uid> URL if present."""
    if not url:
        return ""
    parsed = urlparse(url)
    if "/user/" not in parsed.path:
        return ""
    return parsed.path.split("/user/", 1)[1].split("/", 1)[0].strip()


def parse_post_response(
    payload: Any,
    *,
    creator_slug: str,
    domain: str,
) -> tuple[list[WorkMetadata], bool, int]:
    """Parse /aweme/v1/web/aweme/post/ JSON payload -> (works, has_more, status_code)."""
    if not isinstance(payload, dict):
        return [], False, -1
    status_code = _safe_int(payload.get("status_code"), 0)
    has_more = bool(payload.get("has_more"))
    aweme_list = payload.get("aweme_list") or []
    works: list[WorkMetadata] = []
    if isinstance(aweme_list, list):
        for item in aweme_list:
            parsed = parse_aweme_item(item, creator_slug=creator_slug, domain=domain)
            if parsed is not None:
                works.append(parsed)
    return works, has_more, status_code
