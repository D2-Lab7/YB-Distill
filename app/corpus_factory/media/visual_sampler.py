"""Subtitle-resistant 3x3 grid steady-state keyframe sampler with dHash dedup and frame budget."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Sequence

import numpy as np
from PIL import Image

from corpus_factory.media.base import KeyframeRecord
from corpus_factory.media.ffmpeg_tools import extract_video_frames_raw
from corpus_factory.proc_guard import ProcessTreeManager

DEFAULT_SHORT_VIDEO_BUDGET = 24
DEFAULT_LONG_VIDEO_BUDGET = 60
LONG_VIDEO_THRESHOLD_SEC = 900.0  # 15 min -> upgrade budget from 24 to 60


def build_spatial_weight_mask(
    height: int,
    width: int,
    *,
    bottom_subtitle_ratio: float = 0.18,
    watermark_corner_h_ratio: float = 0.12,
    watermark_corner_w_ratio: float = 0.16,
    watermark_weight: float = 0.15,
) -> np.ndarray:
    """Create weight mask: bottom 18% burned-in subtitle band = 0.0; four corners down-weighted to 0.15."""
    mask = np.ones((height, width), dtype=np.float32)

    # Corner watermark soft down-weighting (applied to top/bottom regions)
    ch = max(1, int(round(height * watermark_corner_h_ratio)))
    cw = max(1, int(round(width * watermark_corner_w_ratio)))
    mask[:ch, :cw] = watermark_weight
    mask[:ch, width - cw :] = watermark_weight

    # Effective height above bottom burned-in subtitle band
    eff_h = max(1, int(round(height * (1.0 - bottom_subtitle_ratio))))
    sub_top_ch = max(0, eff_h - ch)
    mask[sub_top_ch:eff_h, :cw] = watermark_weight
    mask[sub_top_ch:eff_h, width - cw :] = watermark_weight

    # Hard mask bottom 18% subtitle strip to ZERO
    mask[eff_h:, :] = 0.0
    return mask


def _load_gray_array(image_path: Path, target_size: tuple[int, int] = (270, 162)) -> np.ndarray:
    """Load frame via PIL (Unicode-path safe) into normalized grayscale [0, 1] array."""
    with Image.open(image_path) as im:
        gray = im.convert("L").resize(target_size, Image.Resampling.BILINEAR)
        return np.asarray(gray, dtype=np.float32) / 255.0


def compute_masked_dhash(
    gray_arr: np.ndarray,
    *,
    bottom_subtitle_ratio: float = 0.18,
) -> int:
    """Compute 64-bit dHash strictly on main visual area (0 <= y < (1 - 0.18) * H)."""
    h = gray_arr.shape[0]
    eff_h = max(8, int(round(h * (1.0 - bottom_subtitle_ratio))))
    cropped = (gray_arr[:eff_h, :] * 255.0).clip(0, 255).astype(np.uint8)
    small = np.asarray(
        Image.fromarray(cropped).resize((9, 8), Image.Resampling.BILINEAR),
        dtype=np.int16,
    )
    diff = small[:, 1:] > small[:, :-1]
    bits = 0
    for val in diff.flatten():
        bits = (bits << 1) | int(bool(val))
    return bits


def hamming_distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def compute_grid_delta_metrics(
    prev_arr: np.ndarray,
    curr_arr: np.ndarray,
    weight_mask: np.ndarray,
    *,
    bottom_subtitle_ratio: float = 0.18,
    grid_rows: int = 3,
    grid_cols: int = 3,
) -> tuple[float, float]:
    """Compute (max_3x3_cell_weighted_mae, global_weighted_mae) ignoring bottom 18% subtitles."""
    h, w = prev_arr.shape
    eff_h = max(grid_rows, int(round(h * (1.0 - bottom_subtitle_ratio))))
    abs_diff = np.abs(curr_arr[:eff_h, :] - prev_arr[:eff_h, :])
    w_eff = weight_mask[:eff_h, :]

    denom_global = float(np.sum(w_eff))
    global_mae = float(np.sum(abs_diff * w_eff) / denom_global) if denom_global > 0 else 0.0

    rh = max(1, eff_h // grid_rows)
    cw = max(1, w // grid_cols)
    max_cell = 0.0
    for r in range(grid_rows):
        y0 = r * rh
        y1 = eff_h if r == grid_rows - 1 else (r + 1) * rh
        for c in range(grid_cols):
            x0 = c * cw
            x1 = w if c == grid_cols - 1 else (c + 1) * cw
            cell_w = w_eff[y0:y1, x0:x1]
            cell_denom = float(np.sum(cell_w))
            if cell_denom <= 0:
                continue
            cell_mae = float(np.sum(abs_diff[y0:y1, x0:x1] * cell_w) / cell_denom)
            if cell_mae > max_cell:
                max_cell = cell_mae
    return max_cell, global_mae


def resolve_frame_budget(duration_sec: float, explicit_budget: int | None = None) -> int:
    default_cap = DEFAULT_LONG_VIDEO_BUDGET if duration_sec >= LONG_VIDEO_THRESHOLD_SEC else DEFAULT_SHORT_VIDEO_BUDGET
    if explicit_budget is not None and explicit_budget > 0:
        return min(default_cap, int(explicit_budget))
    return default_cap


def select_steady_keyframes_from_sequence(
    samples: Sequence[tuple[float, Path]],
    out_dir: Path,
    *,
    duration_sec: float = 0.0,
    max_frames: int | None = None,
    jump_threshold: float = 0.04,
    settle_threshold: float = 0.02,
    settle_delay_sec: float = 0.4,
    dhash_min_distance: int = 5,
    max_edge: int = 960,
    staged_dir: Path | None = None,
    cancel_event=None,
) -> list[KeyframeRecord]:
    """Select steady-state UI keyframes using streaming O(1) memory, staged swap, and hard budget (M02/M03/M07)."""
    if staged_dir is not None:
        out_dir = staged_dir
    if not samples:
        raise ValueError("Fail-Loud：采样序列为空，拒绝覆盖或清空已有关键帧。")
    out_dir.mkdir(parents=True, exist_ok=True)
    budget = resolve_frame_budget(duration_sec, max_frames)

    # Lazy streaming loader: keeps only last_kept_arr + small settle window in memory
    first_arr = _load_gray_array(samples[0][1])
    h, w = first_arr.shape
    mask = build_spatial_weight_mask(h, w)

    # Candidate tuple: (timestamp_sec, source_path, change_score, dhash)
    candidates: list[tuple[float, Path, float, int]] = []
    first_hash = compute_masked_dhash(first_arr)
    candidates.append((float(samples[0][0]), samples[0][1], 1.0, first_hash))
    last_kept_arr = first_arr
    last_kept_hash = first_hash

    i = 1
    n = len(samples)
    while i < n:
        if cancel_event and cancel_event.is_set():
            raise InterruptedError('抽帧已取消')
        ts_i = float(samples[i][0])
        curr_arr = _load_gray_array(samples[i][1])
        max_cell, _global_mae = compute_grid_delta_metrics(last_kept_arr, curr_arr, mask)
        if max_cell >= jump_threshold:
            # Wait 0.3~0.5s for transition/scroll blur to settle before capturing
            target_ts = ts_i + settle_delay_sec
            best_idx = i
            best_arr = curr_arr
            prev_win_arr = curr_arr
            j = i + 1
            while j < n and float(samples[j][0]) <= target_ts + 0.25:
                next_arr = _load_gray_array(samples[j][1])
                step_cell, _ = compute_grid_delta_metrics(prev_win_arr, next_arr, mask)
                best_idx = j
                best_arr = next_arr
                prev_win_arr = next_arr
                if float(samples[j][0]) >= target_ts and step_cell <= settle_threshold:
                    break
                j += 1

            # Re-check against last kept frame after settling to reject fleeting flickers
            s_max_cell, s_global = compute_grid_delta_metrics(last_kept_arr, best_arr, mask)
            s_hash = compute_masked_dhash(best_arr)
            if s_max_cell >= jump_threshold and hamming_distance(s_hash, last_kept_hash) >= dhash_min_distance:
                score = round(s_max_cell * 0.7 + s_global * 0.3, 5)
                candidates.append((float(samples[best_idx][0]), samples[best_idx][1], score, s_hash))
                last_kept_arr = best_arr
                last_kept_hash = s_hash
            i = best_idx + 1
            continue
        i += 1

    # Enforce frame budget: always keep first frame, pick highest change_score among the rest, then restore time order
    if len(candidates) > budget:
        head = candidates[0]
        rest = sorted(candidates[1:], key=lambda x: x[2], reverse=True)[: max(0, budget - 1)]
        chosen = sorted([head, *rest], key=lambda x: x[0])
    else:
        chosen = candidates

    import uuid

    stage_dir = out_dir / f".stage_{uuid.uuid4().hex[:8]}"
    stage_dir.mkdir(parents=True, exist_ok=True)
    results: list[KeyframeRecord] = []
    try:
        staged_files: list[tuple[Path, Path, int, float, float, int]] = []
        for idx, (ts_sec, src_path, score, dh) in enumerate(chosen, start=1):
            if cancel_event and cancel_event.is_set():
                raise InterruptedError('抽帧已取消')
            fname = f"kf_{idx:03d}_{int(round(ts_sec * 1000)):07d}ms.jpg"
            tmp_dest = stage_dir / fname
            final_dest = out_dir / fname
            with Image.open(src_path) as im:
                rgb = im.convert("RGB")
                iw, ih = rgb.size
                longest = max(iw, ih)
                if max_edge > 0 and longest > max_edge:
                    scale = float(max_edge) / float(longest)
                    rgb = rgb.resize((max(1, int(iw * scale)), max(1, int(ih * scale))), Image.Resampling.LANCZOS)
                rgb.save(tmp_dest, format="JPEG", quality=85)
            staged_files.append((tmp_dest, final_dest, idx, ts_sec, score, dh))

        # M03: Transactional swap with backup rollback so old kf_*.jpg are NEVER lost if replace() fails!
        backup_dir = out_dir / f".backup_{uuid.uuid4().hex[:8]}"
        backup_dir.mkdir(parents=True, exist_ok=True)
        backed_up: list[tuple[Path, Path]] = []
        moved_new: list[Path] = []
        rollback_failed = False
        cleanup_backup_ok = False
        try:
            for old_kf in list(out_dir.glob("kf_*.jpg")):
                bak = backup_dir / old_kf.name
                old_kf.replace(bak)
                backed_up.append((bak, old_kf))
            for tmp_dest, final_dest, idx, ts_sec, score, dh in staged_files:
                tmp_dest.replace(final_dest)
                moved_new.append(final_dest)
                results.append(
                    KeyframeRecord(
                        index=idx,
                        timestamp_sec=round(ts_sec, 3),
                        path=final_dest,
                        change_score=score,
                        dhash_int=dh,
                    )
                )
            cleanup_backup_ok = True
        except Exception as exc:
            rb_errors: list[str] = []
            for created in moved_new:
                if created.exists():
                    try:
                        created.unlink()
                    except OSError as rm_exc:
                        rb_errors.append(f"删除新文件 {created.name} 失败: {rm_exc}")
            for bak, orig in backed_up:
                if bak.exists():
                    try:
                        bak.replace(orig)
                    except OSError as rb_exc:
                        rb_errors.append(f"恢复原文件 {orig.name} 失败: {rb_exc}")
            if rb_errors:
                raise OSError(f"关键帧替换失败且回滚未完全成功，备份已保留在 {backup_dir}：{'; '.join(rb_errors)}") from exc
            cleanup_backup_ok = True
            raise
        finally:
            # M3-04: Default preserve backup; delete ONLY after confirmed full commit or full rollback!
            if cleanup_backup_ok and backup_dir.exists():
                shutil.rmtree(backup_dir, ignore_errors=True)
    finally:
        if stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)
    return results


def sample_video_steady_keyframes(
    video_path: Path,
    out_dir: Path,
    *,
    duration_sec: float = 0.0,
    max_frames: int | None = None,
    fps: float = 4.0,
    app_dir: Path | None = None,
    proc_manager: ProcessTreeManager | None = None,
    tmp_dir: Path | None = None,
    staged_dir: Path | None = None,
    cancel_event=None,
) -> list[KeyframeRecord]:
    """Full video -> sampled sequence -> 3x3 masked steady-state keyframes."""
    if staged_dir is not None:
        out_dir = staged_dir
    scratch = (tmp_dir or (out_dir.parent / "_sample_tmp")).resolve()
    scratch.mkdir(parents=True, exist_ok=True)
    try:
        seq = extract_video_frames_raw(
            video_path,
            scratch,
            fps=fps,
            duration_sec=duration_sec,
            app_dir=app_dir,
            proc_manager=proc_manager, cancel_event=cancel_event,
        )
        return select_steady_keyframes_from_sequence(
            seq,
            out_dir,
            duration_sec=duration_sec,
            max_frames=max_frames, cancel_event=cancel_event,
        )
    finally:
        if scratch.exists():
            shutil.rmtree(scratch, ignore_errors=True)
