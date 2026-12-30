"""Unicode-safe RapidOCR wrapper with optional deterministic test fallback."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

import numpy as np
from PIL import Image

from corpus_factory.media.base import OcrPageResult


def load_rgb_resized(image_path: Path, max_edge: int = 960) -> np.ndarray:
    """Load image via PIL (Windows Unicode-path safe) and proportionally resize."""
    with Image.open(image_path) as im:
        rgb = im.convert("RGB")
        w, h = rgb.size
        longest = max(w, h)
        if max_edge > 0 and longest > max_edge:
            scale = float(max_edge) / float(longest)
            rgb = rgb.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
        return np.asarray(rgb)


class OcrUnavailableError(RuntimeError):
    """Fail-Loud error raised when RapidOCR engine cannot be initialized."""


def run_ocr_on_images(
    image_paths: list[Path],
    *,
    cancel_event=None,
    progress_cb=None,
    ocr_fn: Callable[[Path], str] | None = None,
) -> list[OcrPageResult]:
    """Run RapidOCR on each image path; raise OcrUnavailableError instead of silently returning empty."""
    start = last = time.monotonic()

    def check():
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("OCR 已取消")
        now = time.monotonic()
        if now - start > 120 or now - last > 30:
            raise TimeoutError("PROC_HARD_TIMEOUT" if now - start > 120 else "PROC_STALL_TIMEOUT")

    check()
    engine: Any = None
    if ocr_fn is None:
        try:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore

            engine = RapidOCR()
        except Exception as exc:
            raise OcrUnavailableError(f"OCR 引擎初始化失败：{exc}") from exc

    results: list[OcrPageResult] = []
    for idx, p in enumerate(image_paths, start=1):
        check()
        if ocr_fn is not None:
            text = (ocr_fn(p) or "").strip()
        else:
            arr = load_rgb_resized(p)
            res, _ = engine(arr)
            lines = [str(item[1]).strip() for item in (res or []) if len(item) >= 2 and str(item[1]).strip()]
            text = "\n".join(lines).strip()
        check()
        last = time.monotonic()
        if progress_cb:
            progress_cb("ocr", {"index": idx, "total": len(image_paths)})
            check()
        results.append(OcrPageResult(index=idx, image_path=p, text=text, char_count=len(text)))
    return results
