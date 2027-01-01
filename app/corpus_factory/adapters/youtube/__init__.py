"""YouTube subpackage."""

from corpus_factory.adapters.youtube.adapter import YouTubeAdapter
from corpus_factory.adapters.youtube.browser_auth import (
    YOUTUBE_LOGIN_COOKIE_NAMES,
    CookiesImportValidationError,
    YouTubeBrowserAuthManager,
    cdp_cookies_to_netscape,
    filter_youtube_cookies,
    find_native_browser_executable,
    import_verified_youtube_cookies_bytes,
    is_safe_youtube_open_url,
    validate_youtube_cookies_bytes,
)
from corpus_factory.adapters.youtube.parser import (
    build_long_video_anchors,
    clean_overlapping_subtitles,
    extract_youtube_video_id,
    parse_youtube_target,
    render_anchored_transcript,
)

__all__ = [
    "CookiesImportValidationError",
    "YOUTUBE_LOGIN_COOKIE_NAMES",
    "YouTubeAdapter",
    "YouTubeBrowserAuthManager",
    "build_long_video_anchors",
    "cdp_cookies_to_netscape",
    "clean_overlapping_subtitles",
    "extract_youtube_video_id",
    "filter_youtube_cookies",
    "find_native_browser_executable",
    "import_verified_youtube_cookies_bytes",
    "is_safe_youtube_open_url",
    "parse_youtube_target",
    "render_anchored_transcript",
    "validate_youtube_cookies_bytes",
]
