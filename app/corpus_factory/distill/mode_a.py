"""Mode A distillation engine: strict VLM gating, 2x2 contact sheets, fingerprint checkpoints, and safe incremental fusion."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from corpus_factory.distill.contact_sheet import compose_2x2_contact_sheets
from corpus_factory.distill.core_sop import (
    DEFAULT_MAX_BATCH_CHARS,
    DEFAULT_MAX_BATCH_SHEETS,
    INCREMENTAL_LOG_HEADING,
    INCREMENTAL_LOG_HEADINGS,
    SNAPSHOT_HEADING,
    SNAPSHOT_HEADINGS,
    advance_fusion_watermark,
    compute_fusion_delta,
    extract_incremental_log_section,
    format_incremental_log_entry,
    is_item_ready,
    parse_card_frontmatter,
    plan_creator_batches,
    render_creator_card_markdown,
)
from corpus_factory.distill.lenses import DistillLens
from corpus_factory.distill.llm_provider import (
    CostLimitExceededError,
    OpenAICompatibleProvider,
    VisualModelRequiredError,
)
from corpus_factory.media.base import KeyframeRecord

NO_VLM_YELLOW_BANNER = (
    "> [!WARNING] 未配置视觉模型，未读取画面。以下拆解仅基于语音/字幕文本生成，可能丢失界面位置与视觉状态细节。"
)


def _norm_status(it: dict[str, Any]) -> str:
    if "content_status" not in it:
        return "ready"
    return str(it.get("content_status") or "").strip()


def _split_long_and_snapshot(text: str) -> tuple[str, str]:
    """Split a single batch output into (methodology_long_body, snapshot_section) supporting ZH & EN headings."""
    raw = (text or "").strip()
    for heading in SNAPSHOT_HEADINGS:
        if heading in raw:
            head, tail = raw.split(heading, 1)
            return head.strip(), tail.strip()
    return raw, ""


def _split_before_any_heading(text: str, headings: tuple[str, ...]) -> str:
    """Split text before the earliest line matching any of the given ZH/EN heading prefixes."""
    if not text:
        return ""
    pattern = r"(?m)^(?:" + "|".join(re.escape(h) for h in headings) + r").*$"
    m = re.search(pattern, text)
    return text[: m.start()] if m else text


def _count_snapshot_headings(text: str) -> int:
    """Count distinct ZH/EN snapshot heading lines without double-counting shared prefixes."""
    return len(re.findall(r"(?m)^##\s+(?:近期窗口快照|Recent Window Snapshot)\b", text or ""))


def _card_sha256(card_path: Path) -> str:
    if not card_path.is_file():
        return "__NONE__"
    return hashlib.sha256(card_path.read_bytes()).hexdigest()


def _hash_item_visual_assets(it: dict[str, Any]) -> str:
    h = hashlib.sha256()
    found = False
    for kf in list(it.get("keyframes") or []):
        kp = Path(kf.path) if hasattr(kf, "path") else Path(str(kf))
        if kp.is_file():
            h.update(f"kf:{kp.name}:".encode("utf-8"))
            h.update(hashlib.sha256(kp.read_bytes()).digest())
            found = True
    for img in list(it.get("image_paths") or []):
        ip = Path(str(img))
        if ip.is_file():
            h.update(f"img:{ip.name}:".encode("utf-8"))
            h.update(hashlib.sha256(ip.read_bytes()).digest())
            found = True
    return h.hexdigest()[:16] if found else ""


def _compute_run_fingerprint(
    *,
    domain_name: str,
    creator_slug: str,
    lens: DistillLens,
    model_name: str,
    output_language: str,
    batch_size: int,
    incremental_from_date: str,
    items: list[dict[str, Any]],
    has_vlm: bool = False,
    vlm_model: str = "",
) -> str:
    lens_blob = json.dumps(
        {
            "lens_id": lens.lens_id,
            "name": lens.name,
            "summary": lens.summary,
            "sections": list(lens.sections),
            "focus_rules": lens.focus_rules,
            "pitfall_rules": lens.pitfall_rules,
            "custom_markdown": lens.custom_markdown,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    payload = {
        "schema_v": 4,
        "domain": domain_name,
        "creator_slug": creator_slug,
        "lens_sha": hashlib.sha256(lens_blob.encode("utf-8")).hexdigest()[:24],
        "model": model_name,
        "has_vlm": bool(has_vlm),
        "vlm_model": str(vlm_model or "") if has_vlm else "",
        "output_language": output_language,
        "batch_size": batch_size,
        "incremental_from_date": incremental_from_date,
        "items": [
            {
                "item_id": str(it.get("item_id") or ""),
                "publish_date": str(it.get("publish_date") or ""),
                "title": str(it.get("title") or ""),
                "content_type": str(it.get("content_type") or "speech_standard"),
                "content_status": _norm_status(it),
                "total_chars": int(it.get("total_chars") or 0),
                "text_sha": hashlib.sha256(str(it.get("text") or "").encode("utf-8")).hexdigest()[:16],
                "visual_sha": _hash_item_visual_assets(it),
            }
            for it in items
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _cancel_options(event):
    if event is not None and event.is_set():
        raise InterruptedError("蒸馏已取消")
    return {"cancel_event": event} if event is not None else {}


def distill_single_work_mode_a(
    *,
    provider: OpenAICompatibleProvider,
    cancel_event: Any = None,
    lens: DistillLens,
    content_type: str,
    perspective_id: str,
    source_markdown: str,
    keyframes: list[KeyframeRecord] | None = None,
    image_paths: list[Path] | None = None,
    contact_sheet_dir: Path | None = None,
    user_note: str = "",
    output_language: str = "zh-CN",
) -> dict[str, Any]:
    """Run single-item Mode A distillation obeying strict multimodal VLM Fail-Loud gates (H01)."""
    has_vlm = provider.supports_vision()

    # Hard Gate: visual_only WITHOUT VLM MUST Fail-Loud (HTTP 422)!
    if content_type == "visual_only" and not has_vlm:
        raise VisualModelRequiredError(
            "Fail-Loud 拦截：当前作品为无口播纯画面（visual_only），但未配置视觉模型（VLM）。"
            "已拒绝纯文本模型瞎编，请在「系统设置」配置 VLM 或点击「打开原片目录」查看本地 .mp4。"
        )

    # Hard Gate (H02): Reject empty source text on text-based tracks before touching LLM
    if content_type in ("speech_standard", "visual_demo", "image_carousel") and not (source_markdown or "").strip():
        if not (has_vlm and content_type == "image_carousel" and image_paths):
            raise ValueError("当前作品缺少可用文字底稿，已停止提炼，未调用模型。")

    prompt = (
        lens.build_single_prompt(
            perspective_id,
            user_note=user_note,
            content_type=content_type,
            output_language=output_language,
        )
        + "\n\n【原始素材】\n"
        + (source_markdown or "")
    )

    sheet_paths: list[Path] = []
    if has_vlm and content_type in ("visual_demo", "visual_only", "image_carousel"):
        kf_list = list(keyframes or [])
        if not kf_list and image_paths:
            kf_list = [
                KeyframeRecord(index=i, timestamp_sec=0.0, path=p, change_score=1.0, dhash_int=0)
                for i, p in enumerate(image_paths, start=1)
                if p.is_file()
            ]
        if kf_list and contact_sheet_dir is not None:
            sheet_paths = compose_2x2_contact_sheets(kf_list, contact_sheet_dir)

    # Hard Gate (H01): Even when VLM IS configured, visual_only & visual_demo with VLM MUST attach contact sheets!
    if content_type == "visual_only" and not sheet_paths:
        raise VisualModelRequiredError(
            "Fail-Loud 拦截：已启用 VLM，但当前 visual_only 作品缺少有效关键帧/拼图，拒绝退回纯文本瞎编。"
        )
    if content_type == "visual_demo" and has_vlm and not sheet_paths:
        raise VisualModelRequiredError(
            "Fail-Loud 拦截：已启用 VLM，但当前 visual_demo 作品缺少有效关键帧/拼图，拒绝静默退回纯文本。"
        )

    use_vision = bool(has_vlm and sheet_paths)
    planned_max_tokens = 4096
    est = provider.estimate_tokens_and_cost(
        text_chars=len(prompt),
        image_sheet_count=len(sheet_paths) if use_vision else 0,
        output_tokens=planned_max_tokens,
    )
    if est.exceeds_limit:
        raise CostLimitExceededError(
            f"预估费用 ${est.estimated_cost_usd:.4f} 超出单次硬上限 ${est.max_cost_usd:.4f}，已熔断。"
        )

    yellow_warning = False
    if use_vision:
        resp = provider.chat_vision(prompt, sheet_paths, **_cancel_options(cancel_event), max_tokens=planned_max_tokens)
        body = resp.content
    else:
        resp = provider.chat_text(prompt, **_cancel_options(cancel_event), max_tokens=planned_max_tokens)
        body = resp.content
        if content_type == "visual_demo" and not has_vlm:
            yellow_warning = True
            body = f"{NO_VLM_YELLOW_BANNER}\n\n{body}"

    return {
        "markdown": body.strip() + "\n",
        "used_vision": resp.used_vision,
        "yellow_warning": yellow_warning,
        "contact_sheets": [str(p) for p in sheet_paths],
        "prompt_tokens": resp.prompt_tokens,
        "completion_tokens": resp.completion_tokens,
        "cost_usd": resp.cost_usd,
        "model": resp.model,
    }


def _load_checkpoint(ckpt_path: Path) -> dict[str, Any]:
    if not ckpt_path.is_file():
        return {"completed_batches": {}, "total_cost_usd": 0.0, "fingerprint": ""}
    data = json.loads(ckpt_path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {"completed_batches": {}, "total_cost_usd": 0.0, "fingerprint": ""}


def _save_checkpoint(ckpt_path: Path, data: dict[str, Any]) -> None:
    ckpt_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = ckpt_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(ckpt_path)


def distill_creator_batched_mode_a(
    *,
    job_id: str,
    creator_slug: str,
    domain_dir: Path,
    lens: DistillLens,
    provider: OpenAICompatibleProvider,
    cancel_event: Any = None,
    items: list[dict[str, Any]],
    checkpoints_dir: Path,
    output_language: str = "zh-CN",
    batch_size: int = 2,
    incremental_from_date: str = "",
    stop_event: Any = None,
    initial_cost_usd: float = 0.0,
    preserve_fusion_watermark: str = "",
    preserve_fused_item_ids: list[str] | None = None,
    preserve_fused_block_count: int = 0,
    allow_compensation: bool = False,
    expected_base_card_sha256: str = "",
    require_base_card_sha256: bool = False,
    progress_cb: Any = None,
) -> dict[str, Any]:
    """Run batched Mode A distillation with strict fingerprints, VLM gates, stop_event checks, and idempotent commits."""
    stop_event = cancel_event or stop_event
    if not items:
        raise ValueError("Fail-Loud：批量提纯输入为空，拒绝覆盖已有创作者卡片。")
    ready_items = [it for it in items if it.get("status") != "skipped_permanent" and is_item_ready(it)]
    not_ready_items = [it for it in items if not is_item_ready(it)]
    if not ready_items:
        raise ValueError("Fail-Loud：没有 content_status=ready 的有效语料可提纯。")

    # H07: Every ready item must carry substantive text (reject missing/empty Markdown bodies)
    for it in ready_items:
        if it.get("missing_body") is True or not str(it.get("text") or "").strip():
            raise ValueError(
                f"Fail-Loud：就绪作品 {it.get('item_id')} 正文缺失或为空，拒绝提交模型并推进水位线。"
            )

    # H09: Enforce four-track VLM gate in batched mode identically to single mode
    has_vlm = provider.supports_vision()
    vlm_model_name = str((getattr(provider, "vlm_cfg", None) or {}).get("model") or "") if has_vlm else ""
    visual_types = {"visual_only", "visual_demo", "image_carousel"}
    if not has_vlm and any(str(it.get("content_type") or "") == "visual_only" for it in ready_items):
        raise VisualModelRequiredError(
            "Fail-Loud：批量提纯包含 visual_only（无口播纯画面）作品，但当前未启用 VLM，拒绝纯文本瞎编。"
        )

    card_dir = domain_dir / creator_slug / "distilled"
    card_path = card_dir / f"{creator_slug}_方法论与信号卡片.md"

    # H06-1: Never allow latest_publish_date watermark to jump over failed/pending items!
    max_ready_date = max((str(it.get("publish_date") or "00000000") for it in ready_items), default="00000000")
    unready_dates = [
        str(it.get("publish_date") or "")
        for it in not_ready_items
        if it.get("status") != "skipped_permanent"
        if str(it.get("publish_date") or "").strip() and str(it.get("publish_date")) != "00000000"
    ]
    if unready_dates and max_ready_date >= min(unready_dates):
        raise ValueError(
            f"Fail-Loud：存在未就绪作品（最早日期 {min(unready_dates)}），"
            f"拒绝将水位线推进至 {max_ready_date} 造成永久漏融。"
        )
    if incremental_from_date and not allow_compensation and max_ready_date < incremental_from_date:
        raise ValueError(f"Fail-Loud：追更日期不得倒退（{incremental_from_date}→{max_ready_date}）。")

    plan_info = plan_creator_batches(creator_slug, ready_items, batch_size=batch_size)
    batches = plan_info.batches

    # H07: Strictly derive watermark/deep_read_count/source IDs from items ACTUALLY submitted to LLM!
    deep_read_items = [it for b in batches for it in b]
    if not deep_read_items:
        raise ValueError("Fail-Loud：实际待精读批次为空，拒绝推进卡片水位线。")
    deep_read_max_date = max((str(it.get("publish_date") or "00000000") for it in deep_read_items), default="00000000")
    if incremental_from_date and not allow_compensation and deep_read_max_date < incremental_from_date:
        raise ValueError(
            f"Fail-Loud：实际精读日期不得倒退（{incremental_from_date}→{deep_read_max_date}）。"
        )

    fingerprint = _compute_run_fingerprint(
        domain_name=domain_dir.name,
        creator_slug=creator_slug,
        lens=lens,
        model_name=str(provider.llm_cfg.get("model") or ""),
        output_language=output_language,
        batch_size=batch_size,
        incremental_from_date=incremental_from_date,
        items=items,
        has_vlm=has_vlm,
        vlm_model=vlm_model_name,
    )

    ckpt_path = checkpoints_dir / f"{job_id}.json"
    ckpt = _load_checkpoint(ckpt_path)
    total_cost = float(ckpt.get("total_cost_usd") or 0.0)
    # H-R2-02 / H09-1: Refuse to retry ANY job that already breached actual budget limit BEFORE fingerprint check!
    if ckpt.get("budget_exhausted") is True:
        raise CostLimitExceededError(
            f"Fail-Loud：任务 {job_id} 上轮已触发实际预算熔断（已记费用 ${total_cost:.6f}），禁止自动重发请求。",
            actual_cost_usd=0.0,
            incurred=False,
        )
    completed: dict[str, str] = dict(ckpt.get("completed_batches") or {})
    existing_fp = str(ckpt.get("fingerprint") or "")
    # H08/M05: Reject ANY existing checkpoint file missing a valid fingerprint
    if ckpt_path.is_file() and not existing_fp:
        raise ValueError(
            f"Fail-Loud：checkpoint ({job_id}) 缺失版本化输入指纹（旧版格式），拒绝自动复用。"
        )
    if existing_fp and existing_fp != fingerprint:
        raise ValueError(
            f"Fail-Loud：checkpoint ({job_id}) 的输入清单/模型/透镜与当前任务不一致，"
            "拒绝复用旧批次结果。请更换新的 job_id 或清理旧 checkpoint。"
        )
    if ckpt_path.is_file():
        base_card_sha256 = str(ckpt.get("base_card_sha256") or "")
    elif expected_base_card_sha256:
        base_card_sha256 = expected_base_card_sha256
    elif require_base_card_sha256:
        base_card_sha256 = ""
    else:
        base_card_sha256 = _card_sha256(card_path)

    # H08/M04/H3-05: Check applied_commit_fingerprints history & block stale replay date regressions!
    prior_applied_fps: list[str] = []
    if card_path.is_file():
        old_raw_check = card_path.read_text(encoding="utf-8")
        disk_meta, disk_body = parse_card_frontmatter(old_raw_check)
        raw_fps = disk_meta.get("applied_commit_fingerprints")
        if isinstance(raw_fps, list):
            prior_applied_fps = [str(x) for x in raw_fps if str(x).strip()]
        last_fp = str(disk_meta.get("last_commit_fingerprint") or "").strip()
        if last_fp and last_fp not in prior_applied_fps:
            prior_applied_fps.append(last_fp)

        # H3-05: Only short-circuit as already_committed when disk card ACTUALLY covers all deep_read_items!
        disk_cov_check = {str(x).strip() for x in (disk_meta.get("covered_item_ids") or []) if str(x).strip()}
        disk_latest_check = str(disk_meta.get("latest_publish_date") or "").strip()
        all_items_covered = all(str(it.get("item_id") or "") in disk_cov_check for it in deep_read_items if it.get("item_id"))
        if fingerprint in prior_applied_fps and all_items_covered and (not disk_latest_check or disk_latest_check >= deep_read_max_date):
            if ckpt.get("committed") is not True:
                _save_checkpoint(
                    ckpt_path,
                    {
                        "job_id": job_id,
                        "creator_slug": creator_slug,
                        "fingerprint": fingerprint,
                        "base_card_sha256": base_card_sha256 or _card_sha256(card_path),
                        "completed_batches": completed,
                        "total_cost_usd": round(total_cost, 6),
                        "committed": True,
                        "budget_exhausted": False,
                    },
                )
            return {
                "card_path": str(card_path),
                "latest_publish_date": disk_latest_check or deep_read_max_date,
                "resumed_batches": len(batches),
                "executed_batches": 0,
                "total_batches": len(batches),
                "total_cost_usd": round(total_cost, 6),
                "checkpoint_path": str(ckpt_path),
                "fingerprint": fingerprint,
                "already_committed": True,
            }

        # H-R2-07 / H3-05: Block stale replay / legacy task missing baseline from adopting a newer disk card!
        if ckpt_path.is_file() or expected_base_card_sha256 or require_base_card_sha256:
            disk_sha_now = _card_sha256(card_path)
            if base_card_sha256 and disk_sha_now != base_card_sha256:
                raise ValueError(
                    "Fail-Loud：目标创作者知识卡片在任务启动或中断期间已被其他任务更新，拒绝使用旧任务覆盖较新卡片。"
                )
            if not base_card_sha256 and disk_sha_now != "__NONE__":
                raise ValueError(
                    "Fail-Loud：历史/既有任务缺失 base_card_sha256 基线版本指纹且目标卡片已存在，拒绝自动恢复覆盖。"
                )

        if incremental_from_date:
            disk_latest = str(disk_meta.get("latest_publish_date") or "").strip()
            if disk_latest and not allow_compensation and deep_read_max_date < disk_latest:
                raise ValueError(
                    f"Fail-Loud：拒绝旧任务重放导致卡片日期倒退（磁盘当前 {disk_latest} > 任务日期 {deep_read_max_date}）。"
                )
            if disk_latest and disk_latest != incremental_from_date:
                raise ValueError(
                    f"Fail-Loud：卡片当前水位线 ({disk_latest}) 与任务预期前置水位线 ({incremental_from_date}) 不一致，拒绝乱序/重放覆盖。"
                )
            if allow_compensation:
                disk_cov = {str(x).strip() for x in (disk_meta.get("covered_item_ids") or []) if str(x).strip()}
                if disk_cov and all(str(it.get("item_id") or "") in disk_cov for it in deep_read_items):
                    raise ValueError("Fail-Loud：补偿任务中的所有作品已处于卡片精读集合中，无需重复补偿。")
            # H08/M01: Refuse silent truncation of legacy multi-batch cards containing >1 ZH/EN snapshot heading
            body_before_log = _split_before_any_heading(disk_body, INCREMENTAL_LOG_HEADINGS)
            if _count_snapshot_headings(body_before_log) > 1:
                raise ValueError(
                    "Fail-Loud：检测到旧版多快照卡片格式（包含多个快照标题），自动追更可能导致历史长期正文丢失。"
                    "请先人工合并快照章节或归档旧卡后再重提。"
                )
    elif ckpt_path.is_file() and base_card_sha256 and base_card_sha256 != "__NONE__":
        raise ValueError(
            "Fail-Loud：目标创作者知识卡片在任务中断期间被删除或变更，拒绝继续写入。"
        )
    elif allow_compensation and incremental_from_date:
        raise ValueError("Fail-Loud：补偿模式要求目标创作者知识卡片已存在。")

    resumed_count = 0
    executed_count = 0

    # H3-05: Persist initial checkpoint carrying base_card_sha256 BEFORE first LLM call so even a
    # batch-1 HTTP 429 leaves the baseline locked on disk!
    if not ckpt_path.is_file():
        _save_checkpoint(
            ckpt_path,
            {
                "job_id": job_id,
                "creator_slug": creator_slug,
                "fingerprint": fingerprint,
                "base_card_sha256": base_card_sha256,
                "completed_batches": {},
                "total_cost_usd": 0.0,
                "committed": False,
                "budget_exhausted": False,
            },
        )

    for b_idx, batch in enumerate(batches, start=1):
        if stop_event is not None and stop_event.is_set():
            _save_checkpoint(
                ckpt_path,
                {
                    "job_id": job_id,
                    "creator_slug": creator_slug,
                    "fingerprint": fingerprint,
                    "base_card_sha256": base_card_sha256,
                    "completed_batches": completed,
                    "total_cost_usd": round(total_cost, 6),
                    "committed": False,
                    "budget_exhausted": False,
                },
            )
            raise InterruptedError(f"任务已急停，已完成 {len(completed)}/{len(batches)} 批并保存断点。")

        b_key = f"batch_{b_idx:03d}"
        if b_key in completed:
            resumed_count += 1
            if progress_cb is not None:
                try:
                    progress_cb(len(completed), len(batches), round(total_cost, 6), b_idx)
                except Exception:
                    pass
            continue

        if progress_cb is not None:
            try:
                progress_cb(len(completed), len(batches), round(total_cost, 6), b_idx)
            except Exception:
                pass

        joined = "\n\n".join(
            f"[作品ID:{it.get('item_id')}|日期:{it.get('publish_date')}|标题:{it.get('title')}]\n{it.get('text', '')}"
            for it in batch
        )
        prompt = (
            lens.build_creator_prompt(
                {"creator": creator_slug, "creator_archetype": plan_info.archetype},
                output_language=output_language,
            )
            + f"\n\n【第 {b_idx}/{len(batches)} 批语料】\n{joined}"
        )
        # H09: Route visual batches through VLM contact sheets when enabled; fail-loud if visual assets missing
        batch_has_visual = any(str(it.get("content_type") or "") in visual_types for it in batch)
        batch_sheet_paths: list[Path] = []
        sheet_stage: Path | None = None
        if has_vlm and batch_has_visual:
            import shutil as _shutil
            import uuid as _uuid

            batch_kfs: list[KeyframeRecord] = []
            batch_imgs: list[Path] = []
            for it in batch:
                ct = str(it.get("content_type") or "")
                if ct in visual_types:
                    kfs = list(it.get("keyframes") or [])
                    imgs = [Path(p) for p in (it.get("image_paths") or []) if Path(p).is_file()]
                    if ct in ("visual_only", "visual_demo") and not kfs:
                        raise VisualModelRequiredError(
                            f"Fail-Loud：已启用 VLM，但作品 {it.get('item_id')} ({ct}) 缺少关键帧，拒绝退回纯文本。"
                        )
                    if ct == "image_carousel" and not imgs and not kfs:
                        raise VisualModelRequiredError(
                            f"Fail-Loud：已启用 VLM，但图文作品 {it.get('item_id')} 缺少图片，拒绝退回纯文本。"
                        )
                    batch_kfs.extend(kfs)
                    batch_imgs.extend(imgs)
            sheet_stage = checkpoints_dir / f".cs_{job_id}_{b_idx}_{_uuid.uuid4().hex[:6]}"
            img_kfs = [
                KeyframeRecord(
                    index=len(batch_kfs) + idx,
                    timestamp_sec=0.0,
                    path=p,
                    change_score=1.0,
                    dhash_int=0,
                )
                for idx, p in enumerate(batch_imgs, start=1)
            ]
            combined_kfs = [*batch_kfs, *img_kfs]
            batch_sheet_paths = compose_2x2_contact_sheets(combined_kfs, sheet_stage)
            if not batch_sheet_paths:
                raise VisualModelRequiredError("Fail-Loud：视觉批次未能生成有效 2×2 Contact Sheet 拼图。")

        batch_chars = sum(len(str(it.get("text") or "")) for it in batch)
        if batch_chars > DEFAULT_MAX_BATCH_CHARS:
            raise ValueError(
                f"Fail-Loud：第 {b_idx} 批文本字符数 ({batch_chars}) 超出单批上限 ({DEFAULT_MAX_BATCH_CHARS})，已拦截模型调用。"
            )
        if len(batch_sheet_paths) > DEFAULT_MAX_BATCH_SHEETS:
            raise ValueError(
                f"Fail-Loud：第 {b_idx} 批视觉拼图数 ({len(batch_sheet_paths)}) 超出单批上限 ({DEFAULT_MAX_BATCH_SHEETS})，已拦截模型调用。"
            )

        try:
            if has_vlm and batch_sheet_paths:
                resp = provider.chat_vision(
                    prompt,
                    batch_sheet_paths,
                    **_cancel_options(cancel_event),
                    max_tokens=4096,
                    accumulated_cost_usd=initial_cost_usd + total_cost,
                )
            else:
                resp = provider.chat_text(prompt, **_cancel_options(cancel_event), max_tokens=4096, accumulated_cost_usd=initial_cost_usd + total_cost)
        except CostLimitExceededError as exc:
            if exc.incurred:
                total_cost += exc.actual_cost_usd
                _save_checkpoint(
                    ckpt_path,
                    {
                        "job_id": job_id,
                        "creator_slug": creator_slug,
                        "fingerprint": fingerprint,
                        "base_card_sha256": base_card_sha256,
                        "completed_batches": completed,
                        "total_cost_usd": round(total_cost, 6),
                        "committed": False,
                        "budget_exhausted": True,
                    },
                )
            raise
        except Exception as exc:
            # M07: Persist billed cost even when model returned empty/invalid content!
            if getattr(exc, "incurred", False):
                total_cost += float(getattr(exc, "actual_cost_usd", 0.0) or 0.0)
                _save_checkpoint(
                    ckpt_path,
                    {
                        "job_id": job_id,
                        "creator_slug": creator_slug,
                        "fingerprint": fingerprint,
                        "base_card_sha256": base_card_sha256,
                        "completed_batches": completed,
                        "total_cost_usd": round(total_cost, 6),
                        "committed": False,
                        "budget_exhausted": False,
                    },
                )
            raise
        finally:
            if sheet_stage is not None and sheet_stage.exists():
                import shutil as _shutil

                _shutil.rmtree(sheet_stage, ignore_errors=True)
        completed[b_key] = resp.content
        total_cost += resp.cost_usd
        executed_count += 1
        _save_checkpoint(
            ckpt_path,
            {
                "job_id": job_id,
                "creator_slug": creator_slug,
                "fingerprint": fingerprint,
                "base_card_sha256": base_card_sha256,
                "completed_batches": completed,
                "total_cost_usd": round(total_cost, 6),
                "committed": False,
                "budget_exhausted": False,
            },
        )
        if progress_cb is not None:
            try:
                progress_cb(len(completed), len(batches), round(total_cost, 6), b_idx)
            except Exception:
                pass

    # H07 / M-R2-02: Never regress card date during compensation of older un-deep-read items
    latest_date = max(incremental_from_date, deep_read_max_date) if (incremental_from_date and allow_compensation) else deep_read_max_date
    item_ids = [str(it.get("item_id") or "") for it in deep_read_items if it.get("item_id")]

    # H07-1: Split snapshot section out of EACH batch BEFORE merging so no long-term body is ever lost!
    long_parts: list[str] = []
    snap_parts: list[str] = []
    for k in sorted(completed.keys()):
        b_long, b_snap = _split_long_and_snapshot(completed[k])
        if b_long:
            long_parts.append(b_long)
        if b_snap:
            snap_parts.append(b_snap)
    merged_body = "\n\n".join(long_parts).strip()
    if not merged_body:
        raise ValueError("Fail-Loud：合并提纯结果为空，拒绝覆盖创作者卡片。")

    card_dir.mkdir(parents=True, exist_ok=True)

    # H09: Mark visual_demo yellow warning if VLM is disabled
    yellow_warning = (not has_vlm) and any(str(it.get("content_type") or "") == "visual_demo" for it in deep_read_items)
    if yellow_warning and NO_VLM_YELLOW_BANNER not in merged_body:
        merged_body = f"{NO_VLM_YELLOW_BANNER}\n\n{merged_body}".strip()

    # H-R2-07: Re-verify base card SHA-256 right before final write for BOTH full and incremental jobs!
    if _card_sha256(card_path) != base_card_sha256:
        raise ValueError(
            "Fail-Loud：提交前检测到目标创作者知识卡片版本已变化（可能被并发或更新任务修改），拒绝覆盖。"
        )

    # Preserve ONLY existing long-term body & historical incremental logs on update (H07-1/H10/M-R2-02)
    inc_entries: list[str] = []
    final_body = merged_body
    prior_covered_ids: list[str] = []
    prior_snapshot_ids: list[str] = []
    prior_excluded_ids: list[str] = []
    prior_deep_read_count = 0
    prior_source_total_ready = 0
    prior_archetype = plan_info.archetype
    if card_path.is_file():
        old_raw = card_path.read_text(encoding="utf-8")
        old_meta_cur, old_body = parse_card_frontmatter(old_raw)
        if isinstance(old_meta_cur.get("covered_item_ids"), list):
            prior_covered_ids = [str(x) for x in old_meta_cur["covered_item_ids"] if str(x).strip()]
        if isinstance(old_meta_cur.get("snapshot_item_ids"), list):
            prior_snapshot_ids = [str(x) for x in old_meta_cur["snapshot_item_ids"] if str(x).strip()]
        if isinstance(old_meta_cur.get("excluded_item_ids"), list):
            prior_excluded_ids = [str(x) for x in old_meta_cur["excluded_item_ids"] if str(x).strip()]
        prior_deep_read_count = int(old_meta_cur.get("deep_read_count") or len(prior_covered_ids))
        prior_source_total_ready = int(old_meta_cur.get("source_total_ready") or 0)
        if old_meta_cur.get("creator_archetype") and allow_compensation:
            prior_archetype = str(old_meta_cur["creator_archetype"])
        old_log_sec = extract_incremental_log_section(old_raw)
        if incremental_from_date:
            # H08: Re-verify disk watermark right before final write
            disk_latest_now = str(old_meta_cur.get("latest_publish_date") or "").strip()
            if disk_latest_now and disk_latest_now != incremental_from_date:
                raise ValueError(
                    f"Fail-Loud：提交前检测到卡片水位线并发变动（当前 {disk_latest_now} != 预期 {incremental_from_date}）。"
                )
            clean_old = _split_before_any_heading(old_body, INCREMENTAL_LOG_HEADINGS)
            clean_old = _split_before_any_heading(clean_old, SNAPSHOT_HEADINGS).strip()
            old_lines = [
                ln for ln in clean_old.splitlines()
                if not ln.startswith("# ") and not ln.startswith("> 约束：")
            ]
            old_core_body = "\n".join(old_lines).strip()
            if old_core_body:
                final_body = f"{old_core_body}\n\n---\n\n{merged_body}".strip()
        if old_log_sec:
            inc_entries.append(old_log_sec)

    if incremental_from_date:
        inc_entries.append(
            format_incremental_log_entry(
                log_date=latest_date,
                old_date=incremental_from_date,
                new_date=latest_date,
                summary_body=merged_body,
                source_item_ids=item_ids,
            )
        )
    elif preserve_fusion_watermark:
        # H-R2-06 / H3-04: Track exact source item IDs across BOTH same-day AND cross-day unfused blocks!
        from corpus_factory.distill.core_sop import (
            extract_incremental_blocks_after,
            extract_source_ids_from_block_body,
        )

        fused_id_set = {str(x).strip() for x in (preserve_fused_item_ids or []) if str(x).strip()}
        # H3-04: When an exact fused ID ledger exists, diff ALL deep_read_items (including backfilled older dates)!
        unseen_ids = [
            str(it.get("item_id") or "")
            for it in deep_read_items
            if it.get("item_id")
            and (
                (preserve_fused_item_ids is not None and str(it.get("item_id") or "") not in fused_id_set)
                or (
                    preserve_fused_item_ids is None
                    and str(it.get("publish_date") or "") > preserve_fusion_watermark
                )
            )
        ]
        need_check = (latest_date > preserve_fusion_watermark) or (len(unseen_ids) > 0)
        if need_check:
            existing_joined = "\n".join(inc_entries)
            blocks_after = (
                extract_incremental_blocks_after(
                    f"{INCREMENTAL_LOG_HEADING}\n{existing_joined}",
                    preserve_fusion_watermark,
                    skip_count=preserve_fused_block_count,
                )
                if existing_joined
                else []
            )
            cursor_d = preserve_fusion_watermark
            logged_unfused_ids: set[str] = set()
            for b in sorted(blocks_after, key=lambda x: (x["old_date"], x["new_date"])):
                if b["old_date"] <= cursor_d and b["new_date"] > cursor_d:
                    cursor_d = b["new_date"]
                logged_unfused_ids.update(extract_source_ids_from_block_body(b.get("body") or ""))
            missing_from_logs = [uid for uid in unseen_ids if uid not in logged_unfused_ids]
            if cursor_d < latest_date or missing_from_logs:
                block_old = min(max(preserve_fusion_watermark, cursor_d), latest_date)
                inc_entries.append(
                    format_incremental_log_entry(
                        log_date=latest_date,
                        old_date=block_old,
                        new_date=latest_date,
                        summary_body=merged_body,
                        source_item_ids=missing_from_logs or unseen_ids or item_ids,
                    )
                )

    if plan_info.recent_snapshot_items:
        snap_parts.append(
            "\n".join(
                f"- [{s.get('publish_date')}] {s.get('title')} ({s.get('item_id')})"
                for s in plan_info.recent_snapshot_items
            )
        )
    snapshot_body = "\n\n".join(s for s in snap_parts if s.strip()).strip()
    all_covered_ids = list(dict.fromkeys([*(prior_covered_ids if incremental_from_date else []), *item_ids]))
    cov_set_final = set(all_covered_ids)
    cur_snap_ids = [str(s.get("item_id") or "") for s in plan_info.recent_snapshot_items if s.get("item_id")]
    cur_excl_ids = [str(e.get("item_id") or "") for e in plan_info.excluded_items if e.get("item_id")]
    all_snapshot_ids = list(
        dict.fromkeys(x for x in ([*(prior_snapshot_ids if incremental_from_date else []), *cur_snap_ids]) if x and x not in cov_set_final)
    )
    all_excluded_ids = list(
        dict.fromkeys(x for x in ([*(prior_excluded_ids if incremental_from_date else []), *cur_excl_ids]) if x and x not in cov_set_final)
    )
    total_ready_final = (
        max(prior_source_total_ready, len(all_covered_ids) + len(all_snapshot_ids) + len(all_excluded_ids))
        if incremental_from_date
        else len(ready_items)
    )
    deep_read_final = len(all_covered_ids)

    card_md = render_creator_card_markdown(
        creator=creator_slug,
        domain=domain_dir.name,
        archetype=prior_archetype if incremental_from_date and allow_compensation else plan_info.archetype,
        source_total_ready=total_ready_final,
        deep_read_count=max(deep_read_final, prior_deep_read_count if incremental_from_date else 0),
        latest_publish_date=latest_date,
        methodology_body=final_body,
        snapshot_body=snapshot_body,
        incremental_entries=inc_entries,
        last_commit_fingerprint=fingerprint,
        applied_commit_fingerprints=[*prior_applied_fps, fingerprint],
        covered_item_ids=all_covered_ids,
        snapshot_item_ids=all_snapshot_ids,
        excluded_item_ids=all_excluded_ids,
    )
    tmp_card = card_path.with_suffix(".md.tmp")
    tmp_card.write_text(card_md, encoding="utf-8")
    _cancel_options(cancel_event)
    tmp_card.replace(card_path)
    from corpus_factory.distill.core_sop import clear_stale_for_creator

    clear_stale_for_creator(
        domain_dir,
        creator_slug,
        full_rebuild=not bool(incremental_from_date),
        remaining_covered_ids=set(all_covered_ids),
    )

    _save_checkpoint(
        ckpt_path,
        {
            "job_id": job_id,
            "creator_slug": creator_slug,
            "fingerprint": fingerprint,
            "base_card_sha256": base_card_sha256,
            "completed_batches": completed,
            "total_cost_usd": round(total_cost, 6),
            "committed": True,
            "budget_exhausted": False,
        },
    )

    return {
        "card_path": str(card_path),
        "latest_publish_date": latest_date,
        "resumed_batches": resumed_count,
        "executed_batches": executed_count,
        "total_batches": len(batches),
        "total_cost_usd": round(total_cost, 6),
        "checkpoint_path": str(ckpt_path),
        "fingerprint": fingerprint,
    }


def run_incremental_fusion_mode_a(
    *,
    domain_dir: Path,
    lens: DistillLens,
    provider: OpenAICompatibleProvider,
    cancel_event: Any = None,
    output_language: str = "zh-CN",
    fusion_mode: str = "incremental",
) -> dict[str, Any]:
    """Execute SOP v3 incremental or full fusion with unique run filename and atomic write before watermark advance (H07)."""
    import uuid

    eff_mode = (fusion_mode or "incremental").strip().lower()
    if eff_mode not in ("incremental", "full"):
        raise ValueError(f"不支持的汇总模式：{fusion_mode!r}")

    if eff_mode == "full":
        from corpus_factory.distill.core_sop import count_incremental_blocks, load_fusion_state, parse_card_frontmatter, save_fusion_state

        cards = sorted(domain_dir.glob("*/distilled/*_方法论与信号卡片.md"))
        if not cards:
            return {"fused": False, "message": "当前专题还没有可汇总的博主方法论卡片。", "fusion_path": ""}
        full_sections: list[str] = []
        full_creators: list[dict[str, Any]] = []
        for cp in cards:
            raw_txt = cp.read_text(encoding="utf-8", errors="replace")
            meta, body = parse_card_frontmatter(raw_txt)
            creator = str(meta.get("creator") or cp.parent.parent.name).strip()
            latest_date = str(meta.get("latest_publish_date") or "00000000").strip()
            cov_raw = meta.get("covered_item_ids")
            cov_ids = list(dict.fromkeys(str(x).strip() for x in (cov_raw or []) if str(x).strip())) if isinstance(cov_raw, list) else []
            full_sections.append(f"### 博主：{creator}（最新日期 {latest_date}）\n{body.strip()}")
            full_creators.append(
                {
                    "creator": creator,
                    "latest_publish_date": latest_date,
                    "log_block_count": count_incremental_blocks(raw_txt),
                    "covered_item_ids": cov_ids,
                }
            )
        prompt = lens.build_fusion_prompt("\n\n".join(full_sections), output_language=output_language)
        resp = provider.chat_text(prompt, **_cancel_options(cancel_event), max_tokens=6144)

        now = datetime.now(timezone.utc).astimezone()
        stamp = now.strftime("%Y%m%d")
        created_iso = now.isoformat(timespec="microseconds")
        run_id = f"{now.strftime('%H%M%S_%f')}_{uuid.uuid4().hex[:6]}"
        summary_dir = domain_dir / "_summary"
        summary_dir.mkdir(parents=True, exist_ok=True)
        fusion_file = f"{domain_dir.name}_全量总库_{stamp}_{run_id}.md"
        fusion_path = summary_dir / fusion_file
        fm = yaml.safe_dump(
            {
                "fusion_mode": "full",
                "updated_at": stamp,
                "created_at": created_iso,
                "run_id": run_id,
                "creators": [x["creator"] for x in full_creators],
            },
            allow_unicode=True,
            sort_keys=False,
        ).strip()
        tmp_path = summary_dir / f".{fusion_file}.{uuid.uuid4().hex[:6]}.tmp"
        tmp_path.write_text(
            f"---\n{fm}\n---\n\n# {domain_dir.name} 专题全量汇总总库\n\n{resp.content}\n",
            encoding="utf-8",
        )
        _cancel_options(cancel_event)
        tmp_path.replace(fusion_path)

        state = load_fusion_state(summary_dir)
        ledger = state.setdefault("creators", {})
        for entry in full_creators:
            ledger[entry["creator"]] = {
                "fused_latest_publish_date": entry["latest_publish_date"],
                "fused_log_block_count": entry["log_block_count"],
                "fused_covered_item_ids": entry["covered_item_ids"],
                "last_fusion_file": fusion_file,
            }
        state["last_updated"] = stamp
        save_fusion_state(summary_dir, state)
        from corpus_factory.distill.core_sop import clear_stale_summary

        clear_stale_summary(domain_dir, fusion_mode="full")
        return {
            "fused": True,
            "fusion_path": str(fusion_path),
            "new_count": len(full_creators),
            "updated_count": 0,
            "cost_usd": resp.cost_usd,
            "fusion_mode": "full",
        }

    delta, state = compute_fusion_delta(domain_dir, fusion_mode="incremental")
    if not delta.new_creators and not delta.updated_creators:
        return {"fused": False, "message": "当前专题没有新观点需要汇总", "fusion_path": ""}

    sections: list[str] = []
    for nc in delta.new_creators:
        sections.append(f"### 新创作者：{nc['creator']}（最新日期 {nc['latest_publish_date']}）\n{nc['content']}")
    for uc in delta.updated_creators:
        joined_blocks = "\n".join(b["body"] for b in uc["incremental_blocks"])
        sections.append(
            f"### 追更创作者：{uc['creator']}（{uc['previous_date']} → {uc['latest_publish_date']}，仅读增量日志）\n{joined_blocks}"
        )

    prompt = lens.build_fusion_prompt("\n\n".join(sections), output_language=output_language)
    resp = provider.chat_text(prompt, **_cancel_options(cancel_event), max_tokens=4096)

    now = datetime.now(timezone.utc).astimezone()
    stamp = now.strftime("%Y%m%d")
    created_iso = now.isoformat(timespec="microseconds")
    run_id = f"{now.strftime('%H%M%S_%f')}_{uuid.uuid4().hex[:6]}"
    summary_dir = domain_dir / "_summary"
    summary_dir.mkdir(parents=True, exist_ok=True)
    fusion_file = f"{domain_dir.name}_增量融合_{stamp}_{run_id}.md"
    fusion_path = summary_dir / fusion_file

    fm = yaml.safe_dump(
        {
            "fusion_mode": "incremental",
            "updated_at": stamp,
            "created_at": created_iso,
            "run_id": run_id,
            "creators": [x["creator"] for x in (*delta.new_creators, *delta.updated_creators)],
            "new_creators": [x["creator"] for x in delta.new_creators],
            "updated_creators": [x["creator"] for x in delta.updated_creators],
        },
        allow_unicode=True,
        sort_keys=False,
    ).strip()
    tmp_path = summary_dir / f".{fusion_file}.{uuid.uuid4().hex[:6]}.tmp"
    tmp_path.write_text(
        f"---\n{fm}\n---\n\n# {domain_dir.name} 增量融合报告\n\n{resp.content}\n",
        encoding="utf-8",
    )
    _cancel_options(cancel_event)
    tmp_path.replace(fusion_path)
    advance_fusion_watermark(summary_dir, state, delta=delta, source_file=fusion_file)
    from corpus_factory.distill.core_sop import clear_stale_summary

    clear_stale_summary(
        domain_dir,
        fusion_mode="incremental",
        cleared_creators=[x["creator"] for x in (*delta.new_creators, *delta.updated_creators)],
    )

    return {
        "fused": True,
        "fusion_path": str(fusion_path),
        "new_creators": [x["creator"] for x in delta.new_creators],
        "updated_creators": [x["creator"] for x in delta.updated_creators],
        "cost_usd": resp.cost_usd,
    }
