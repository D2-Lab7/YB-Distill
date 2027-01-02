"""Multi-language Whisper engine with zh anti-hallucination locks and VAD speech-ratio guard."""

from __future__ import annotations

import os
import time
import ctypes
import logging
from concurrent.futures import ThreadPoolExecutor, wait
import re
import threading
import wave
from pathlib import Path
from typing import Any, Callable

import numpy as np

from corpus_factory.engine.error_classifier import is_cuda_runtime_dll_error as _is_cuda_runtime_dll_error
from corpus_factory.hardware import (
    ensure_cuda_runtime_loaded,
    invalidate_hardware_cache,
    probe_compute_environment,
    record_cuda_runtime_fallback,
)
from corpus_factory.media.base import TranscriptionResult
from corpus_factory.models import SubtitleSegment

LOW_VAD_SPEECH_RATIO_THRESHOLD = 0.08
LOW_TEXT_CHAR_THRESHOLD = 15

_WHISPER_EXPECTED_MODEL_BYTES: dict[str, int] = {
    "tiny": 78 * 1024 * 1024,
    "tiny.en": 78 * 1024 * 1024,
    "base": 148 * 1024 * 1024,
    "base.en": 148 * 1024 * 1024,
    "small": 488 * 1024 * 1024,
    "small.en": 488 * 1024 * 1024,
    "medium": 1530 * 1024 * 1024,
    "medium.en": 1530 * 1024 * 1024,
    "large-v1": 3090 * 1024 * 1024,
    "large-v2": 3090 * 1024 * 1024,
    "large-v3": 3090 * 1024 * 1024,
    "large-v3-turbo": 1620 * 1024 * 1024,
}


def _fmt_size_human(num_bytes: int) -> str:
    mb = max(0.0, float(num_bytes)) / (1024.0 * 1024.0)
    if mb >= 1024.0:
        return f"{mb / 1024.0:.2f} GB"
    if mb >= 1.0:
        return f"{mb:.0f} MB"
    return f"{max(0, int(round(num_bytes / 1024.0)))} KB"


def _fmt_mmss(sec: float) -> str:
    s = max(0, int(round(sec)))
    h, rem = divmod(s, 3600)
    m, ss = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{ss:02d}" if h > 0 else f"{m:02d}:{ss:02d}"

ZH_ANTI_HALLUCINATION_PARAMS: dict[str, Any] = {
    "language": "zh",
    "condition_on_previous_text": False,
    "repetition_penalty": 1.1,
    "no_speech_threshold": 0.6,
    "beam_size": 5,
    "initial_prompt": "以下是一段简体中文视频的清晰口播内容，请保留标点与专业术语。",
}

MIRROR_ENDPOINTS: dict[str, str] = {
    "hf-mirror": "https://hf-mirror.com",
    "modelscope": "https://www.modelscope.cn",
    "official": "https://huggingface.co",
}

_WHISPER_REPOS: dict[str, str] = {
    "tiny": "Systran/faster-whisper-tiny",
    "tiny.en": "Systran/faster-whisper-tiny.en",
    "base": "Systran/faster-whisper-base",
    "base.en": "Systran/faster-whisper-base.en",
    "small": "Systran/faster-whisper-small",
    "small.en": "Systran/faster-whisper-small.en",
    "medium": "Systran/faster-whisper-medium",
    "medium.en": "Systran/faster-whisper-medium.en",
    "large-v1": "Systran/faster-whisper-large-v1",
    "large-v2": "Systran/faster-whisper-large-v2",
    "large-v3": "Systran/faster-whisper-large-v3",
    "large-v3-turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
}

_HF_ENDPOINT_LOCK = threading.Lock()


def apply_hf_mirror_endpoint(model_mirror: str) -> str:
    """Apply HF mirror endpoint cleanly before/after huggingface_hub initialization."""
    endpoint = MIRROR_ENDPOINTS.get((model_mirror or "").strip(), MIRROR_ENDPOINTS["hf-mirror"])
    with _HF_ENDPOINT_LOCK:
        os.environ["HF_ENDPOINT"] = endpoint
        try:
            import huggingface_hub.constants as hf_const  # type: ignore

            hf_const.ENDPOINT = endpoint
            if hasattr(hf_const, "HUGGINGFACE_CO_URL_TEMPLATE"):
                hf_const.HUGGINGFACE_CO_URL_TEMPLATE = f"{endpoint}/{{repo_id}}/resolve/{{revision}}/{{filename}}"
        except Exception:
            pass
    return endpoint


def build_whisper_transcribe_kwargs(asr_language: str = "auto") -> dict[str, Any]:
    """Build Whisper kwargs; auto-enable anti-hallucination locks when language == 'zh'."""
    lang = (asr_language or "auto").strip().lower()
    kwargs: dict[str, Any] = {
        "vad_filter": True,
        "vad_parameters": {
            "min_silence_duration_ms": 500,
            "min_speech_duration_ms": 250,
            "threshold": 0.4,
        },
        "beam_size": 5,
        "condition_on_previous_text": False,
    }
    if lang == "zh":
        kwargs.update(ZH_ANTI_HALLUCINATION_PARAMS)
    elif lang in ("en", "ja"):
        kwargs["language"] = lang
    return kwargs


def read_wav_pcm16_float32(wav_path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(wav_path), "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        frames = wf.getnframes()
        if ch != 1 or sw != 2:
            raise ValueError(f"WAV 需为单声道 PCM16（实际 ch={ch}, sw={sw}）")
        if frames <= 0:
            return np.zeros(0, dtype=np.float32), sr
        raw = wf.readframes(frames)
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0, sr


def estimate_energy_vad_ratio(
    audio_f32: np.ndarray,
    sample_rate: int,
    *,
    frame_ms: int = 30,
    rms_threshold: float = 0.015,
) -> float:
    """Lightweight deterministic energy-based VAD speech ratio (works even without Whisper weights)."""
    if audio_f32.size == 0 or sample_rate <= 0:
        return 0.0
    frame_len = max(1, int(sample_rate * frame_ms / 1000))
    usable = (audio_f32.size // frame_len) * frame_len
    if usable <= 0:
        return 0.0
    frames = audio_f32[:usable].reshape(-1, frame_len)
    rms = np.sqrt(np.mean(frames * frames, axis=1))
    # Require non-trivial energy AND slight amplitude variance (reject steady sine/BGM hum)
    active = rms >= rms_threshold
    if not np.any(active):
        return 0.0
    # Steady drone/pure-tone suppression: keep 440Hz drones low without crushing compressed/BGM narration
    flatness = float(np.std(rms[active]) / (np.mean(rms[active]) + 1e-6))
    if flatness < 0.06:
        return round(float(np.mean(active)) * 0.02, 4)
    return round(float(np.mean(active)), 4)


def compute_combined_vad_ratio(
    energy_ratio: float,
    segments: list[SubtitleSegment],
    duration_sec: float,
) -> float:
    if duration_sec <= 0:
        return round(max(0.0, min(1.0, energy_ratio)), 4)
    seg_dur = sum(max(0.0, s.end_sec - s.start_sec) for s in segments)
    seg_ratio = min(1.0, seg_dur / duration_sec)
    if segments:
        return round(max(energy_ratio * 0.4 + seg_ratio * 0.6, seg_ratio), 4)
    return round(energy_ratio, 4)


_HALLUCINATION_PHRASES = (
    "谢谢观看",
    "感谢观看",
    "感谢订阅",
    "字幕由",
    "amara.org",
    "thanks for watching",
    "please subscribe",
)


def _looks_like_hallucination(text: str) -> bool:
    low = (text or "").strip().lower()
    if not low:
        return True
    if any(p in low for p in _HALLUCINATION_PHRASES) and len(low) <= 40:
        return True
    # Detect high-repetition loop phrases like "啦啦啦啦" or repeated identical lines
    lines = [ln.strip() for ln in low.splitlines() if ln.strip()]
    if len(lines) >= 3 and len(set(lines)) == 1:
        return True
    return False


def _count_effective_speech_chars(text: str) -> int:
    """Count meaningful spoken characters excluding whitespace and punctuation."""
    return len(re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", text or ""))


def should_route_visual_only(
    *,
    has_direct_subtitles: bool,
    has_audio_track: bool,
    vad_speech_ratio: float,
    transcript_text: str,
) -> bool:
    """Detect silent/BGM-only screen recordings to discard ASR hallucinations and protect from filtering."""
    if has_direct_subtitles:
        return False
    if not has_audio_track:
        return True
    effective_chars = _count_effective_speech_chars(transcript_text)
    if effective_chars == 0:
        # Dynamic BGM or noise floor with zero recognized speech must still route to visual_only
        return True
    if effective_chars >= LOW_TEXT_CHAR_THRESHOLD and not _looks_like_hallucination(transcript_text):
        # Real narration (even with BGM or frequent demo pauses) must never be dropped as visual_only
        return False
    if vad_speech_ratio < LOW_VAD_SPEECH_RATIO_THRESHOLD and (
        effective_chars < LOW_TEXT_CHAR_THRESHOLD or _looks_like_hallucination(transcript_text)
    ):
        return True
    return False


def _resolve_whisper_repo_id(model_id: str) -> str:
    clean_id = (model_id or "").strip()
    if "/" in clean_id:
        return clean_id
    try:
        from faster_whisper.utils import _MODELS  # type: ignore

        mapped = _MODELS.get(clean_id)
        if mapped:
            return str(mapped)
    except Exception:
        pass
    return _WHISPER_REPOS.get(clean_id, "")


def _has_complete_model_dir(directory: Path) -> bool:
    return (
        (directory / "model.bin").is_file()
        and (directory / "config.json").is_file()
        and (directory / "tokenizer.json").is_file()
    )


def is_whisper_model_cached(model_id: str, model_cache_dir: Path | None = None) -> bool:
    """Check exact HuggingFace repo folder, valid refs/main revision, and model.bin/config.json/tokenizer.json."""
    clean_id = (model_id or "").strip()
    if not clean_id:
        return False
    direct = Path(clean_id)
    if direct.is_dir() and _has_complete_model_dir(direct):
        return True

    repo_id = _resolve_whisper_repo_id(clean_id)
    if not repo_id:
        return False
    exact_folder_name = f"models--{repo_id.replace('/', '--')}".lower()

    search_roots: list[Path] = []
    if model_cache_dir is not None:
        search_roots.append(Path(model_cache_dir))
    for env_key in ("HUGGINGFACE_HUB_CACHE", "HF_HOME"):
        val = (os.environ.get(env_key) or "").strip()
        if val:
            search_roots.append(Path(val))

    seen: set[Path] = set()
    for root in search_roots:
        if not root.is_dir():
            continue
        resolved = root.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        candidates = [resolved / exact_folder_name, resolved / "hub" / exact_folder_name]
        for cand in candidates:
            if not cand.is_dir() or cand.name.lower() != exact_folder_name:
                continue
            snaps_dir = cand / "snapshots"
            refs_main = cand / "refs" / "main"
            if not snaps_dir.is_dir() or not refs_main.is_file():
                continue
            try:
                rev = refs_main.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                continue
            if rev and re.fullmatch(r"[A-Za-z0-9._-]+", rev):
                ref_snap = snaps_dir / rev
                if ref_snap.is_dir() and _has_complete_model_dir(ref_snap):
                    return True
    return False


def _emit_progress(
    progress_cb: Callable[[str, dict[str, Any]], None] | None,
    stage: str,
    payload: dict[str, Any],
) -> None:
    if progress_cb is None:
        return
    try:
        progress_cb(stage, payload)
    except Exception:
        pass


def process_cpu_seconds():
    """Windows 内核态与用户态累计时间，覆盖所有原生工作线程。"""
    if os.name != "nt":
        return time.process_time()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    ticks = [ctypes.c_uint64() for _ in range(4)]
    if not kernel.GetProcessTimes(ctypes.c_void_p(kernel.GetCurrentProcess()),
                                  *(ctypes.byref(v) for v in ticks)):
        raise ctypes.WinError(ctypes.get_last_error())
    return (ticks[2].value + ticks[3].value) / 10_000_000


def _target_model_cache_dir(model_id: str, model_cache_dir: Path | None) -> Path | None:
    if model_cache_dir is None:
        return None
    repo_id = _resolve_whisper_repo_id(model_id)
    if not repo_id:
        return Path(model_cache_dir)
    folder_name = f"models--{repo_id.replace('/', '--')}"
    base = Path(model_cache_dir)
    for cand in (base / folder_name, base / "hub" / folder_name):
        if cand.exists():
            return cand
    return base / "hub" / folder_name


def _dir_size_bytes(path: Path | None) -> int:
    if path is None or not path.exists():
        return 0
    total = 0
    try:
        for p in path.rglob("*"):
            if p.is_file():
                try:
                    total += p.stat().st_size
                except OSError:
                    continue
    except OSError:
        pass
    return total


def transcribe_wav_with_vad(
    wav_path: Path,
    *,
    asr_language: str = "auto",
    model_id: str = "large-v3-turbo",
    device_mode: str = "auto",
    model_cache_dir: Path | None = None,
    model_mirror: str = "hf-mirror",
    whisper_runner: Any = None,
    progress_cb: Callable[[str, dict[str, Any]], None] | None = None,
    cancel_event=None,
    observation_deadline: float | None = None,
    stall_timeout: float = 120,
) -> TranscriptionResult:
    """Transcribe wav with VAD speech ratio guard; discards BGM hallucination on visual_only."""
    start = time.monotonic()
    if cancel_event and cancel_event.is_set():
        raise InterruptedError("转写已取消")
    with wave.open(str(wav_path), "rb") as wav:
        duration = wav.getnframes() / wav.getframerate()
    explicit_deadline = observation_deadline is not None
    if not explicit_deadline:
        model_cached = True if whisper_runner is not None else is_whisper_model_cached(model_id, model_cache_dir)
        eff_dev = "cpu"
        if whisper_runner is None and (device_mode or "auto").strip().lower() != "cpu":
            if probe_compute_environment((device_mode or "auto").strip().lower()).get("effective_device") == "cuda":
                eff_dev = "cuda"
        download_budget = 0.0 if model_cached else 600.0
        infer_budget = max(180.0, min(1800.0, 3.0 * duration)) if eff_dev == "cuda" else max(360.0, min(3600.0, 8.0 * duration))
        deadline = start + download_budget + infer_budget
    else:
        eff_dev = "cpu"
        deadline = observation_deadline
    aborted = threading.Event()
    cpu_fallback_event = threading.Event()
    cpu_budget_applied = (eff_dev == "cpu")
    last = start
    current_stage = [""]
    last_cache_check = start
    watch_cache_dir = _target_model_cache_dir(model_id, model_cache_dir) if not explicit_deadline else None
    last_cache_bytes = _dir_size_bytes(watch_cache_dir)

    def check():
        if aborted.is_set() or (cancel_event and cancel_event.is_set()):
            raise InterruptedError("转写已取消")
        if time.monotonic() >= deadline:
            raise TimeoutError("PROC_HARD_TIMEOUT")

    def heartbeat(stage, payload):
        nonlocal last, watch_cache_dir
        check()
        current_stage[0] = str(stage or "")
        if payload and payload.get("fallback_to_cpu"):
            cpu_fallback_event.set()
        if current_stage[0] == "whisper_downloading" and not explicit_deadline:
            watch_cache_dir = _target_model_cache_dir(model_id, model_cache_dir)
        last = time.monotonic()
        if progress_cb:
            progress_cb(stage, payload)

    check()
    cpu = process_cpu_seconds()
    # 上下文退出必 join。即使观察超时，原生推理退出前也不能释放模型、WAV 和槽位。
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="whisper") as pool:
        future = pool.submit(_transcribe, wav_path, asr_language, model_id, device_mode,
                             model_cache_dir, model_mirror, whisper_runner, heartbeat, check)
        try:
            while not wait([future], timeout=0.2).done:
                now = time.monotonic()
                if not explicit_deadline and not cpu_budget_applied and cpu_fallback_event.is_set():
                    cpu_budget_applied = True
                    cpu_infer_budget = max(360.0, min(3600.0, 8.0 * duration))
                    deadline = max(deadline, now + cpu_infer_budget)
                check()
                current = process_cpu_seconds()
                if current - cpu >= 0.02:
                    last = now
                    cpu = current
                if current_stage[0] == "whisper_downloading" and now - last_cache_check >= 1.0:
                    last_cache_check = now
                    cur_bytes = _dir_size_bytes(watch_cache_dir)
                    expected_bytes = _WHISPER_EXPECTED_MODEL_BYTES.get(str(model_id or "").strip(), 1550 * 1024 * 1024)
                    dl_pct = min(99, int(round((cur_bytes / max(expected_bytes, 1)) * 100))) if cur_bytes > 0 else 0
                    if cur_bytes > last_cache_bytes:
                        last_cache_bytes = cur_bytes
                        last = now
                    _emit_progress(
                        progress_cb,
                        "whisper_downloading",
                        {
                            "model_id": model_id,
                            "progress_pct": dl_pct,
                            "downloaded_bytes": cur_bytes,
                            "expected_bytes": expected_bytes,
                            "detail": (
                                f"首次下载语音模型 {model_id}：{dl_pct}% "
                                f"({_fmt_size_human(cur_bytes)} / {_fmt_size_human(expected_bytes)})"
                            ),
                        },
                    )
                if (duration > 600 or current_stage[0] == "whisper_downloading") and now - last > stall_timeout:
                    raise TimeoutError("PROC_STALL_TIMEOUT")
            check()
            return future.result()
        finally:
            aborted.set()


def _transcribe(wav_path, asr_language, model_id, device_mode, model_cache_dir,
                model_mirror, whisper_runner, progress_cb, check):
    audio_f32, sr = read_wav_pcm16_float32(wav_path)
    duration_sec = round(float(audio_f32.size) / float(sr), 3) if sr > 0 else 0.0
    energy_ratio = estimate_energy_vad_ratio(audio_f32, sr)
    raw_peak = float(np.max(np.abs(audio_f32))) if audio_f32.size else 0.0

    # Fast pre-check: near-digital silence skips model load completely
    if raw_peak < 0.005:
        return TranscriptionResult(
            text="",
            segments=[],
            language=asr_language,
            duration_sec=duration_sec,
            vad_speech_ratio=energy_ratio,
            is_visual_only=True,
            discarded_hallucination=False,
            model_id=model_id,
            device_used="vad_skip",
        )

    kwargs = build_whisper_transcribe_kwargs(asr_language)

    def windows(runner, *, device_used: str = "", device_label: str = ""):
        step = sr * 300 if duration_sec > 600 else len(audio_f32)
        segments = []
        language = None
        last_emit_ts = 0.0
        last_emit_pct = -1
        is_cpu_large = (
            device_used == "cpu"
            and str(model_id or "").strip().lower() in ("large-v3-turbo", "large-v3", "large-v2", "large-v1")
        )
        lbl = device_label or ("CPU" if device_used == "cpu" else device_used.upper())
        for offset in range(0, len(audio_f32), step):
            check()
            start = offset / sr
            it, lang = runner(audio_f32[offset:offset + step], kwargs)
            language = language or lang
            for segment in it:
                check()
                if isinstance(segment, SubtitleSegment):
                    a, b = segment.start_sec, segment.end_sec
                else:
                    a, b = segment.start, segment.end
                seg_end = min(duration_sec, start + b) if duration_sec > 0 else (start + b)
                if (segment.text or "").strip():
                    segments.append(SubtitleSegment(start + a, start + b, segment.text.strip()))
                seg_pct = min(99, max(1, int(round((seg_end / duration_sec) * 100)))) if duration_sec > 0 else 0
                now_t = time.monotonic()
                if seg_pct != last_emit_pct or (now_t - last_emit_ts) >= 0.25:
                    last_emit_pct = seg_pct
                    last_emit_ts = now_t
                    detail = (
                        f"正在语音转写（{lbl}）：{_fmt_mmss(seg_end)} / {_fmt_mmss(duration_sec)} ({seg_pct}%)"
                        if duration_sec > 0 and lbl
                        else f"正在语音转写（{model_id}）..."
                    )
                    if is_cpu_large:
                        detail += "（纯 CPU 较慢，可在设置改选 small）"
                    progress_cb(
                        "whisper_segment",
                        {
                            "model_id": model_id,
                            "device_used": device_used,
                            "device_label": lbl,
                            "end_sec": seg_end,
                            "duration_sec": duration_sec,
                            "progress_pct": seg_pct,
                            "detail": detail,
                        },
                    )
            win_end = min(duration_sec, start + step / sr) if duration_sec > 0 else (start + step / sr)
            win_pct = min(99, max(1, int(round((win_end / duration_sec) * 100)))) if duration_sec > 0 else 0
            progress_cb(
                "whisper_window",
                {
                    "model_id": model_id,
                    "device_used": device_used,
                    "device_label": lbl,
                    "end_sec": win_end,
                    "duration_sec": duration_sec,
                    "progress_pct": win_pct,
                },
            )
        return segments, language

    if whisper_runner is not None:
        try:
            segments, detected_lang = windows(whisper_runner)
        except (InterruptedError, TimeoutError):
            raise
        except Exception as exc:
            raise RuntimeError(f"语音转写执行失败（模型 {model_id}）：{exc}") from exc
        combined_vad = compute_combined_vad_ratio(energy_ratio, segments, duration_sec)
        raw_text = "\n".join(s.text for s in segments if s.text.strip()).strip()
        is_vo = should_route_visual_only(
            has_direct_subtitles=False,
            has_audio_track=True,
            vad_speech_ratio=combined_vad,
            transcript_text=raw_text,
        )
        return TranscriptionResult(
            text="" if is_vo else raw_text,
            segments=[] if is_vo else segments,
            language=detected_lang or asr_language,
            duration_sec=duration_sec,
            vad_speech_ratio=combined_vad,
            is_visual_only=is_vo,
            discarded_hallucination=bool(is_vo and raw_text),
            model_id=model_id,
            device_used="custom_runner",
        )

    # Real faster-whisper execution with explicit Fail-Loud diagnostics (never downgrade to visual_only)
    ensure_cuda_runtime_loaded(model_cache_dir)
    mode_norm = (device_mode or "auto").strip().lower()
    hw = probe_compute_environment(mode_norm)
    eff_device = hw["effective_device"]
    if mode_norm == "cuda" and not hw["cuda_ready"]:
        warn_msg = str(hw.get("warning") or "")
        if "CUDA_RUNTIME_MISSING" in warn_msg or hw.get("cuda_runtime_missing"):
            raise RuntimeError(
                warn_msg
                or "CUDA_RUNTIME_MISSING: 未检出系统 CUDA 12 运行库（cublas64_12.dll）。请将设置中的运行设备改回 auto / cpu，或安装 CUDA 12 运行库。"
            )
        raise RuntimeError(warn_msg or "CUDA_RUNTIME_MISSING: CUDA 不可用，请将设置中的运行设备改回 auto / cpu，或安装 CUDA 12 运行库。")

    compute_type = (str(hw.get("cuda_compute_type") or "") or "float16") if eff_device == "cuda" else "int8"
    dl_root = str(model_cache_dir) if model_cache_dir else None
    cur_hf_endpoint = (os.environ.get("HF_ENDPOINT") or "").strip()
    if not cur_hf_endpoint or cur_hf_endpoint in MIRROR_ENDPOINTS.values():
        apply_hf_mirror_endpoint(model_mirror)

    try:
        from faster_whisper import WhisperModel  # type: ignore
    except Exception as exc:
        raise RuntimeError(
            f"语音识别组件 faster-whisper 导入失败，无法转写音频（请确认运行环境依赖完整）：{exc}"
        ) from exc

    if not is_whisper_model_cached(model_id, model_cache_dir):
        _emit_progress(
            progress_cb,
            "whisper_downloading",
            {
                "model_id": model_id,
                "mirror": model_mirror,
                "message": f"首次使用正在下载语音识别模型（{model_id}，仅需一次，可在设置开启国内镜像加速）...",
            },
        )
    else:
        _emit_progress(
            progress_cb,
            "whisper_loading",
            {
                "model_id": model_id,
                "message": f"正在加载本地语音模型（{model_id}）...",
            },
        )

    gpu_short = str(hw.get("gpu_short_name") or "").strip()

    def _run_on_device(dev: str, ctype: str):
        dev_label = (f"CUDA · {gpu_short}" if gpu_short else "CUDA") if dev == "cuda" else "CPU"
        m = WhisperModel(model_id, device=dev, compute_type=ctype, download_root=dl_root)
        _emit_progress(
            progress_cb,
            "whisper_transcribing",
            {
                "model_id": model_id,
                "device_used": dev,
                "device_label": dev_label,
                "progress_pct": 0,
                "detail": f"正在语音转写（{dev_label}）：00:00 / {_fmt_mmss(duration_sec)} (0%)",
                "message": f"正在执行本地语音转写（{model_id} · {dev_label}）...",
            },
        )

        def _inner(audio, params):
            stream, info = m.transcribe(audio, **params)
            return stream, getattr(info, "language", None)

        return windows(_inner, device_used=dev, device_label=dev_label)

    used_device = eff_device
    try:
        segments, detected_lang = _run_on_device(eff_device, compute_type)
    except (InterruptedError, TimeoutError):
        raise
    except Exception as exc:
        if eff_device == "cuda" and _is_cuda_runtime_dll_error(exc):
            if mode_norm == "auto":
                used_device = "cpu"
                _emit_progress(
                    progress_cb,
                    "whisper_loading",
                    {
                        "model_id": model_id,
                        "fallback_to_cpu": True,
                        "message": f"CUDA 运行库缺失，已自动切换为 CPU 模式（{model_id}）...",
                    },
                )
                try:
                    segments, detected_lang = _run_on_device("cpu", "int8")
                except (InterruptedError, TimeoutError):
                    raise
                except Exception as cpu_exc:
                    raise RuntimeError(
                        f"语音转写自动回退 CPU 后仍失败（model={model_id}，device=cpu）：{cpu_exc}"
                    ) from cpu_exc
                record_cuda_runtime_fallback(str(exc))
                logging.warning(
                    "检测到 CUDA 12 运行库缺失（%s），auto 模式已自动降级为 CPU (int8) 完成转写。",
                    exc,
                )
            else:
                raise RuntimeError(
                    f"CUDA_RUNTIME_MISSING: 未检出系统 CUDA 12 运行库（{exc}）。请将设置中的运行设备改回 auto / cpu，或安装 CUDA 12 运行库。"
                ) from exc
        else:
            raise RuntimeError(
                f"语音转写执行失败（model={model_id}，device={eff_device}，mirror={model_mirror}）：{exc}"
            ) from exc
    combined_vad = compute_combined_vad_ratio(energy_ratio, segments, duration_sec)
    raw_text = "\n".join(s.text for s in segments).strip()
    is_vo = should_route_visual_only(
        has_direct_subtitles=False,
        has_audio_track=True,
        vad_speech_ratio=combined_vad,
        transcript_text=raw_text,
    )
    return TranscriptionResult(
        text="" if is_vo else raw_text,
        segments=[] if is_vo else segments,
        language=str(detected_lang or asr_language),
        duration_sec=duration_sec,
        vad_speech_ratio=combined_vad,
        is_visual_only=is_vo,
        discarded_hallucination=bool(is_vo and raw_text),
        model_id=model_id,
        device_used=used_device,
    )
