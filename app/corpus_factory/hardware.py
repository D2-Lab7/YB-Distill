"""NVIDIA GPU / CUDA detection with 30s TTL cache and graceful CPU fallback messaging."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from typing import Any

_CACHE_TTL_SEC = 30.0
_cache_lock = threading.Lock()
_probe_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def invalidate_hardware_cache() -> None:
    """Clear cached hardware probe results (called when compute settings change)."""
    with _cache_lock:
        _probe_cache.clear()


def _probe_nvidia_smi() -> dict[str, Any]:
    smi = shutil.which("nvidia-smi")
    if not smi:
        return {"present": False, "name": "", "total_mb": 0, "free_mb": 0}
    try:
        proc = subprocess.run(
            [smi, "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return {"present": False, "name": "", "total_mb": 0, "free_mb": 0}
        first_line = proc.stdout.strip().splitlines()[0]
        parts = [p.strip() for p in first_line.split(",")]
        name = parts[0] if parts else ""
        total_mb = int(float(parts[1])) if len(parts) > 1 and parts[1].replace(".", "").isdigit() else 0
        free_mb = int(float(parts[2])) if len(parts) > 2 and parts[2].replace(".", "").isdigit() else 0
        return {"present": True, "name": name, "total_mb": total_mb, "free_mb": free_mb}
    except Exception:
        return {"present": False, "name": "", "total_mb": 0, "free_mb": 0}


def _probe_ctranslate2_cuda() -> tuple[bool, str]:
    vis = os.environ.get("CUDA_VISIBLE_DEVICES", "").strip().lower()
    if vis in ("-1", "none"):
        return False, "环境变量 CUDA_VISIBLE_DEVICES 已显式禁用 CUDA"
    try:
        import ctranslate2  # type: ignore

        count = int(ctranslate2.get_cuda_device_count())
        if count <= 0:
            return False, "未检测到 ctranslate2 可用 CUDA 设备"
        types = set(ctranslate2.get_supported_compute_types("cuda"))
        if "float16" not in types and "int8_float16" not in types and "float32" not in types:
            return False, "CUDA 设备缺少可用推理精度"
        return True, "ctranslate2 CUDA 就绪"
    except ImportError:
        return False, "未安装 ctranslate2（Whisper 可运行于 CPU 或补装依赖）"
    except Exception as exc:
        return False, f"CUDA 库探测异常：{exc}"


def probe_compute_environment(device_mode: str = "auto", *, use_cache: bool = True) -> dict[str, Any]:
    """Probe GPU/VRAM (cached 30s by default) and return effective inference device."""
    mode = (device_mode or "auto").strip().lower()
    if mode not in ("auto", "cuda", "cpu"):
        mode = "auto"

    now = time.monotonic()
    if use_cache:
        with _cache_lock:
            hit = _probe_cache.get(mode)
            if hit is not None and (now - hit[0]) < _CACHE_TTL_SEC:
                return dict(hit[1])

    gpu = _probe_nvidia_smi()
    ct2_cuda, ct2_msg = _probe_ctranslate2_cuda() if gpu["present"] else (False, "未检测到 NVIDIA 显卡")
    cuda_ready = bool(gpu["present"] and ct2_cuda)

    warning = ""
    if mode == "cpu":
        effective = "cpu"
    elif mode == "cuda":
        if cuda_ready:
            effective = "cuda"
        else:
            effective = "cpu"
            warning = f"已选择 CUDA 模式，但当前环境不可用（{ct2_msg}）。请安装 CUDA 运行库或切换为 CPU/auto。"
    else:
        effective = "cuda" if cuda_ready else "cpu"
        if gpu["present"] and not ct2_cuda:
            warning = f"检测到 {gpu['name']}，但 CUDA 推理库未就绪（{ct2_msg}），auto 模式已回退 CPU。"

    result = {
        "requested_mode": mode,
        "effective_device": effective,
        "gpu_present": gpu["present"],
        "gpu_name": gpu["name"],
        "vram_total_mb": gpu["total_mb"],
        "vram_free_mb": gpu["free_mb"],
        "cuda_ready": cuda_ready,
        "cuda_detail": ct2_msg,
        "warning": warning,
    }
    if use_cache:
        with _cache_lock:
            _probe_cache[mode] = (now, dict(result))
    return result
