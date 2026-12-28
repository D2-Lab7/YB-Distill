"""Distillation subpackage."""

from corpus_factory.distill.contact_sheet import compose_2x2_contact_sheets
from corpus_factory.distill.core_sop import (
    MissingIncrementalLogError,
    advance_fusion_watermark,
    compute_fusion_delta,
    detect_creator_archetype,
    plan_creator_batches,
)
from corpus_factory.distill.lenses import (
    BUILTIN_LENSES,
    SINGLE_PERSPECTIVES,
    UI_UX_REQUIRED_SECTIONS,
    DistillLens,
    build_custom_lens_markdown,
    get_lens_for_domain,
    list_builtin_lenses,
    list_single_perspectives,
    render_custom_topic_skeleton,
)
from corpus_factory.distill.llm_provider import (
    CostLimitExceededError,
    OpenAICompatibleProvider,
    OutputTruncatedError,
    VisualModelRequiredError,
)
from corpus_factory.distill.mode_a import (
    NO_VLM_YELLOW_BANNER,
    distill_creator_batched_mode_a,
    distill_single_work_mode_a,
    run_incremental_fusion_mode_a,
)
from corpus_factory.distill.mode_b import generate_mode_b_prompt, scan_domain_sync_status

__all__ = [
    "BUILTIN_LENSES",
    "CostLimitExceededError",
    "DistillLens",
    "MissingIncrementalLogError",
    "NO_VLM_YELLOW_BANNER",
    "OpenAICompatibleProvider",
    "OutputTruncatedError",
    "SINGLE_PERSPECTIVES",
    "UI_UX_REQUIRED_SECTIONS",
    "VisualModelRequiredError",
    "advance_fusion_watermark",
    "build_custom_lens_markdown",
    "compose_2x2_contact_sheets",
    "compute_fusion_delta",
    "detect_creator_archetype",
    "distill_creator_batched_mode_a",
    "distill_single_work_mode_a",
    "generate_mode_b_prompt",
    "get_lens_for_domain",
    "list_builtin_lenses",
    "list_single_perspectives",
    "plan_creator_batches",
    "render_custom_topic_skeleton",
    "run_incremental_fusion_mode_a",
    "scan_domain_sync_status",
]
