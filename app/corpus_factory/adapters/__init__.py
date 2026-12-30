"""Platform adapter registry."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from corpus_factory.adapters.base import (
    PlatformCapabilities, SubtitleFetchResult, _normalize_subtitle_fetch_result,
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


class AdapterRegistry(Mapping[str, PlatformAdapter]):
    def __init__(self, adapters=None):
        self._adapters = {}
        self._caps = {}
        for name, adapter in (adapters or {}).items():
            self.register(name, adapter)

    def register(self, name, adapter=None, capabilities=None):
        if adapter is None:
            adapter, name = name, name.platform_name
        if not name or name in self:
            raise ValueError(f"重复或无效平台 {name}")
        self._caps[name] = capabilities or getattr(adapter, "capabilities", None) or PlatformCapabilities(
            name, adapter.implemented, hasattr(adapter, "fetch_subtitles_via_ytdlp"),
            hasattr(adapter, "download_images"), name == "youtube")
        self._adapters[name] = adapter

    def __getitem__(self, name):
        return self._adapters[name]

    def __iter__(self):
        return iter(self._adapters)

    def __len__(self):
        return len(self._adapters)

    def detect(self, raw_input):
        return detect_platform_adapter(raw_input, self)

    def list_capabilities(self):
        return list(self._caps.values())


__all__ = [
    "AdapterRegistry", "PlatformCapabilities", "SubtitleFetchResult", "_normalize_subtitle_fetch_result",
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
    youtube_auth_store=None,
    app_dir: Path | None = None,
    proc_manager: ProcessTreeManager | None = None,
) -> AdapterRegistry:
    return AdapterRegistry({
        "douyin": DouyinAdapter(douyin_profile_dir),
        "youtube": YouTubeAdapter(
            app_dir=app_dir,
            cookies_path=youtube_cookies_path,
            proxy_url=youtube_proxy,
            auth_store=youtube_auth_store,
            proc_manager=proc_manager,
        ),
        "xiaohongshu": XiaohongshuAdapter(),
        "tiktok": TikTokAdapter(),
    })


def detect_platform_adapter(raw_input: str, registry: Mapping[str, PlatformAdapter]) -> PlatformAdapter:
    for adapter in registry.values():
        if adapter.can_handle(raw_input):
            return adapter
    raise ValueError(f"未能识别链接所属平台：{raw_input}（当前支持：douyin / youtube；预留槽：xiaohongshu / tiktok）。")
