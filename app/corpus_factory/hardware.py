"""NVIDIA GPU / CUDA detection with 30s TTL cache and graceful CPU fallback messaging."""

from __future__ import annotations

import ctypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

_CACHE_TTL_SEC = 30.0
_FALLBACK_TTL_SEC = 300.0
_cache_lock = threading.Lock()
_probe_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_runtime_fallback_state: tuple[float, str] | None = None
_dll_dir_handles: list[Any] = []
_added_dll_dirs: set[str] = set()
_configured_cuda_bin_dir: Path | None = None
_REQUIRED_CUDA_DLLS = ("cublas64_12.dll", "cublasLt64_12.dll", "cudnn_ops64_9.dll")


def _prepend_process_path(dir_path: Path) -> None:
    """Prepend directory to os.environ['PATH'] deduplicated (case-insensitive on Windows)."""
    target = str(dir_path.resolve())
    norm_target = target.lower() if sys.platform == "win32" else target
    existing_parts = [p.strip() for p in os.environ.get("PATH", "").split(os.pathsep) if p.strip()]
    filtered = [
        p for p in existing_parts
        if (p.lower() if sys.platform == "win32" else p) != norm_target
    ]
    os.environ["PATH"] = os.pathsep.join([target, *filtered])
    if sys.platform == "win32" and hasattr(os, "add_dll_directory"):
        if norm_target not in _added_dll_dirs:
            handle = os.add_dll_directory(target)
            _dll_dir_handles.append(handle)
            _added_dll_dirs.add(norm_target)


def _validate_cuda_bin_dir_files(resolved: Path, *, require_manifest: bool = False) -> None:
    """Validate required CUDA 12 DLLs are regular non-reparse files (and optional manifest.json)."""
    from corpus_factory.security import assert_no_reparse_point

    for dll_name in _REQUIRED_CUDA_DLLS:
        dll_p = resolved / dll_name
        if not dll_p.is_file():
            raise FileNotFoundError(f"CUDA 12 运行库目录缺少必要文件：{dll_name}")
        assert_no_reparse_point(dll_p, resolved)
    if require_manifest:
        man_p = resolved.parent / "manifest.json"
        if not man_p.is_file():
            raise FileNotFoundError("CUDA 12 运行库目录缺少 manifest.json 安装清单")
        assert_no_reparse_point(man_p, resolved.parent)


def activate_cuda_runtime_path(
    bin_dir: Path | None,
    *,
    base_dir: Path | None = None,
    force_invalidate: bool = False,
    require_manifest: bool = False,
) -> bool:
    """Validate and prepend persistent user_data/cache/cuda12_runtime/bin to PATH for CTranslate2 LoadLibrary."""
    global _configured_cuda_bin_dir
    if bin_dir is None:
        return False
    raw_dir = Path(bin_dir)
    if base_dir is not None:
        from corpus_factory.security import assert_no_reparse_point

        assert_no_reparse_point(raw_dir, base_dir)
    else:
        from corpus_factory.security import assert_no_reparse_point

        if raw_dir.exists():
            assert_no_reparse_point(raw_dir)
    resolved = raw_dir.resolve()
    with _cache_lock:
        dir_changed = (_configured_cuda_bin_dir != resolved)
        _configured_cuda_bin_dir = resolved
    if not resolved.is_dir():
        return False
    _validate_cuda_bin_dir_files(resolved, require_manifest=require_manifest)
    norm_resolved = str(resolved).lower() if sys.platform == "win32" else str(resolved)
    cur_first = (os.environ.get("PATH", "").split(os.pathsep)[0] or "").strip()
    norm_first = cur_first.lower() if sys.platform == "win32" else cur_first
    already_first = (norm_first == norm_resolved) and (
        sys.platform != "win32" or norm_resolved in _added_dll_dirs
    )
    if not already_first:
        _prepend_process_path(resolved)
    if force_invalidate or dir_changed or not already_first:
        invalidate_hardware_cache()
    return True


def ensure_cuda_runtime_loaded(model_cache_dir: Path | None = None) -> bool:
    """Ensure the explicitly configured & verified CUDA 12 runtime dir is prepended before importing ctranslate2."""
    del model_cache_dir  # Never auto-discover DLLs from arbitrary model_cache_dir parents (security boundary).
    with _cache_lock:
        cfg_dir = _configured_cuda_bin_dir
    if cfg_dir is None or not cfg_dir.is_dir():
        return False
    return activate_cuda_runtime_path(cfg_dir, force_invalidate=False, require_manifest=True)


def get_configured_cuda_bin_dir() -> Path | None:
    with _cache_lock:
        return _configured_cuda_bin_dir


def invalidate_hardware_cache() -> None:
    """Clear cached hardware probe results (called when compute settings change)."""
    global _runtime_fallback_state
    with _cache_lock:
        _probe_cache.clear()
        _runtime_fallback_state = None


def record_cuda_runtime_fallback(reason: str) -> None:
    """Remember a confirmed runtime CUDA DLL fallback so status chip reflects CPU truthfully."""
    global _runtime_fallback_state
    with _cache_lock:
        _probe_cache.clear()
        _runtime_fallback_state = (time.monotonic(), str(reason or "CUDA 12 runtime missing"))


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


def format_gpu_short_name(gpu_name: str, max_len: int = 18) -> str:
    """Strip verbose vendor prefixes and bound width for single-row topbar pill display."""
    raw = re.sub(r"\s+", " ", str(gpu_name or "").strip())
    if not raw:
        return "CUDA GPU"
    short = re.sub(
        r"^(?:NVIDIA\s+Corporation\s+|NVIDIA\s+GeForce\s+|NVIDIA\s+|GeForce\s+)",
        "",
        raw,
        flags=re.IGNORECASE,
    ).strip()
    if not short:
        short = raw
    if max_len > 3 and len(short) > max_len:
        return short[: max_len - 1].rstrip() + "…"
    return short


def _probe_cuda_runtime_dlls() -> tuple[bool, str]:
    """Verify CUDA 12 core runtime libraries (cublas64_12, cublasLt64_12, cudnn_ops64_9) are loadable."""
    if sys.platform != "win32":
        return True, "非 Windows 平台跳过 DLL 预检"
    candidates: list[str] = []
    with _cache_lock:
        cfg_bin = _configured_cuda_bin_dir
    if cfg_bin is not None and cfg_bin.is_dir():
        candidates.append(str(cfg_bin))
    for k, v in os.environ.items():
        if k.upper() == "CUDA_PATH" or k.upper().startswith("CUDA_PATH_V12"):
            bin_p = os.path.join(v, "bin")
            if os.path.isdir(bin_p):
                candidates.append(bin_p)
    for part in os.environ.get("PATH", "").split(os.pathsep):
        p = part.strip()
        if p and os.path.isfile(os.path.join(p, "cublas64_12.dll")):
            candidates.append(p)
    seen_dirs: set[str] = set()
    for bdir in candidates:
        norm = bdir.lower()
        if norm in seen_dirs:
            continue
        seen_dirs.add(norm)
        if not os.path.isfile(os.path.join(bdir, "cublas64_12.dll")):
            continue
        if not all(os.path.isfile(os.path.join(bdir, d)) for d in _REQUIRED_CUDA_DLLS):
            continue
        try:
            old_path = os.environ.get("PATH", "")
            _prepend_process_path(Path(bdir))
            missing: list[str] = []
            for dll_name in _REQUIRED_CUDA_DLLS:
                full = os.path.join(bdir, dll_name)
                try:
                    ctypes.WinDLL(full)
                except OSError:
                    missing.append(dll_name)
            if not missing:
                return True, "CUDA 12 运行库就绪"
            os.environ["PATH"] = old_path
        except OSError:
            os.environ["PATH"] = old_path
            continue
    missing_sys: list[str] = []
    for dll_name in _REQUIRED_CUDA_DLLS:
        try:
            ctypes.WinDLL(dll_name)
        except OSError:
            missing_sys.append(dll_name)
    if not missing_sys:
        return True, "CUDA 12 运行库就绪"
    return False, f"未检出完整 CUDA 12 运行库（缺少 {', '.join(missing_sys)}）"


def _pick_cuda_compute_type(types: set[str]) -> str:
    for preferred in ("float16", "int8_float16", "float32"):
        if preferred in types:
            return preferred
    return ""


def _probe_ctranslate2_cuda() -> tuple[bool, str, str]:
    vis = os.environ.get("CUDA_VISIBLE_DEVICES", "").strip().lower()
    if vis in ("-1", "none"):
        return False, "环境变量 CUDA_VISIBLE_DEVICES 已显式禁用 CUDA", ""
    try:
        with _cache_lock:
            cfg_bin = _configured_cuda_bin_dir
        if cfg_bin is not None and cfg_bin.is_dir():
            _prepend_process_path(cfg_bin)
        import ctranslate2  # type: ignore

        count = int(ctranslate2.get_cuda_device_count())
        if count <= 0:
            return False, "未检测到 ctranslate2 可用 CUDA 设备", ""
        types = set(ctranslate2.get_supported_compute_types("cuda"))
        ctype = _pick_cuda_compute_type(types)
        if not ctype:
            return False, "CUDA 设备缺少可用推理精度", ""
        dll_ok, dll_msg = _probe_cuda_runtime_dlls()
        if not dll_ok:
            return False, dll_msg, ""
        return True, "ctranslate2 CUDA 就绪", ctype
    except ImportError:
        return False, "未安装 ctranslate2（Whisper 可运行于 CPU 或补装依赖）", ""
    except Exception as exc:
        return False, f"CUDA 库探测异常：{exc}", ""


def probe_compute_environment(device_mode: str = "auto", *, use_cache: bool = True) -> dict[str, Any]:
    """Probe GPU/VRAM (cached 30s by default) and return effective inference device."""
    mode = (device_mode or "auto").strip().lower()
    if mode not in ("auto", "cuda", "cpu"):
        mode = "auto"

    now = time.monotonic()
    with _cache_lock:
        if use_cache:
            hit = _probe_cache.get(mode)
            if hit is not None and (now - hit[0]) < _CACHE_TTL_SEC:
                return dict(hit[1])
        fb_state = _runtime_fallback_state
        if fb_state is not None and (now - fb_state[0]) >= _FALLBACK_TTL_SEC:
            fb_state = None

    gpu = _probe_nvidia_smi()
    if gpu["present"]:
        ct2_res = _probe_ctranslate2_cuda()
        if len(ct2_res) == 3:
            ct2_cuda, ct2_msg, cuda_ctype = ct2_res
        else:
            ct2_cuda, ct2_msg = ct2_res  # type: ignore[misc]
            cuda_ctype = "float16" if ct2_cuda else ""
    else:
        ct2_cuda, ct2_msg, cuda_ctype = False, "未检测到 NVIDIA 显卡", ""

    cuda_runtime_missing = bool(
        gpu["present"] and ((not ct2_cuda and ("cublas64_12" in ct2_msg or "CUDA 12" in ct2_msg)) or fb_state is not None)
    )
    if fb_state is not None and mode == "auto":
        ct2_cuda = False
        ct2_msg = f"运行时检测到 CUDA 12 动态库缺失（{fb_state[1]}）"
    cuda_ready = bool(gpu["present"] and ct2_cuda)
    short_name = format_gpu_short_name(gpu["name"]) if gpu["present"] else ""

    warning = ""
    if mode == "cpu":
        effective = "cpu"
    elif mode == "cuda":
        if cuda_ready:
            effective = "cuda"
        else:
            effective = "cpu"
            warning = (
                f"CUDA_RUNTIME_MISSING: 已检测到 {gpu['name'] or 'NVIDIA GPU'}，但当前环境无法使用 CUDA（{ct2_msg}）。"
                "请将设置中的运行设备改回 auto / cpu，或安装 CUDA 12 运行库。"
            )
    else:
        effective = "cuda" if cuda_ready else "cpu"
        if gpu["present"] and not ct2_cuda:
            warning = f"已检测到 {gpu['name']}，因系统未检出 CUDA 12 运行库或推理库未就绪（{ct2_msg}），auto 模式已自动切换为 CPU 模式。"

    with _cache_lock:
        cfg_bin = _configured_cuda_bin_dir
    cuda_installed = bool(
        cfg_bin is not None
        and all((cfg_bin / d).is_file() for d in _REQUIRED_CUDA_DLLS)
    )
    result = {
        "requested_mode": mode,
        "effective_device": effective,
        "gpu_present": gpu["present"],
        "gpu_name": gpu["name"],
        "gpu_short_name": short_name,
        "vram_total_mb": gpu["total_mb"],
        "vram_free_mb": gpu["free_mb"],
        "cuda_ready": cuda_ready,
        "cuda_runtime_missing": cuda_runtime_missing,
        "cuda_runtime_installed": cuda_installed,
        "cuda_compute_type": cuda_ctype,
        "cuda_detail": ct2_msg,
        "warning": warning,
    }
    if use_cache:
        with _cache_lock:
            _probe_cache[mode] = (now, dict(result))
    return result
