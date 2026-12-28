"""Reserved extension slot for Xiaohongshu platform adapter."""

from __future__ import annotations

from typing import Any, Callable

from corpus_factory.adapters.base import (
    AuthCheckResult,
    DiscoveryResult,
    IncrementalStopTracker,
    ParsedTarget,
    PlatformAdapter,
)
from corpus_factory.models import WorkMetadata


class XiaohongshuAdapter(PlatformAdapter):
    """Standard extension slot reserved for Slice 2+ Xiaohongshu integration."""

    platform_name = "xiaohongshu"
    implemented = False

    def can_handle(self, raw_input: str) -> bool:
        low = (raw_input or "").lower()
        return "xiaohongshu.com" in low or "xhslink.com" in low

    def parse_target(self, raw_input: str) -> ParsedTarget:
        raise NotImplementedError("xiaohongshu 适配器扩展槽已预留，计划于 Slice 2 接入。")

    def check_auth(self) -> AuthCheckResult:
        return AuthCheckResult(status="unsupported", message="xiaohongshu 扩展槽已预留，尚未接入。")

    def start_manual_verification(self) -> dict[str, Any]:
        return {"started": False, "platform": "xiaohongshu", "message": "扩展槽已预留，尚未接入。"}

    def discover_works(
        self,
        creator_url: str,
        *,
        domain: str,
        creator_slug: str,
        tracker: IncrementalStopTracker,
        is_completed_fn: Callable[[str], bool],
    ) -> DiscoveryResult:
        raise NotImplementedError("xiaohongshu 适配器扩展槽已预留，计划于 Slice 2 接入。")

    def resolve_single(
        self, canonical_url: str, *, domain: str = "", creator_slug: str = "_singles"
    ) -> WorkMetadata:
        raise NotImplementedError("xiaohongshu 适配器扩展槽已预留，计划于 Slice 2 接入。")
