"""Platform adapter registry."""

from __future__ import annotations

from pathlib import Path

from corpus_factory.adapters.base import (
    AuthCheckResult,
    DiscoveryResult,
    IncrementalStopTracker,
    ParsedTarget,
    PlatformAdapter,
    VerificationRequiredError,
    filter_works_by_range,
)
from corpus_factory.adapters.douyin import DouyinAdapter
from corpus_factory.adapters.tiktok import TikTokAdapter
from corpus_factory.adapters.xiaohongshu import XiaohongshuAdapter
from corpus_factory.adapters.youtube import YouTubeAdapter
from corpus_factory.proc_guard import ProcessTreeManager


__all__ = [
    "AuthCheckResult",
    "DiscoveryResult",
    "DouyinAdapter",
    "IncrementalStopTracker",
    "ParsedTarget",
    "PlatformAdapter",
    "TikTokAdapter",
    "VerificationRequiredError",
    "XiaohongshuAdapter",
    "YouTubeAdapter",
    "build_adapter_registry",
    "detect_platform_adapter",
    "filter_works_by_range",
]


def build_adapter_registry(
    *,
    douyin_profile_dir: Path,
    youtube_cookies_path: Path | None = None,
    youtube_proxy: str = "",
    app_dir: Path | None = None,
    proc_manager: ProcessTreeManager | None = None,
) -> dict[str, PlatformAdapter]:
    return {
        "douyin": DouyinAdapter(douyin_profile_dir),
        "youtube": YouTubeAdapter(
            app_dir=app_dir,
            cookies_path=youtube_cookies_path,
            proxy_url=youtube_proxy,
            proc_manager=proc_manager,
        ),
        "xiaohongshu": XiaohongshuAdapter(),
        "tiktok": TikTokAdapter(),
    }


def detect_platform_adapter(raw_input: str, registry: dict[str, PlatformAdapter]) -> PlatformAdapter:
    for adapter in registry.values():
        if adapter.can_handle(raw_input):
            return adapter
    raise ValueError(f"未能识别链接所属平台：{raw_input}（当前支持：douyin / youtube；预留槽：xiaohongshu / tiktok）。")
