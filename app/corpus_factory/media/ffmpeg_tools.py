"""FFmpeg / FFprobe wrapper managed by ProcessTreeManager with -vn pre-input corruption isolation."""

from __future__ import annotations

import inspect
import json
import os
import time
import subprocess
from threading import Event, Thread
from pathlib import Path

from corpus_factory.media.base import MediaProbeInfo
from corpus_factory.paths import resolve_binary
from corpus_factory.proc_guard import ProcessTreeManager


def run_observed(pm, cmd, *, timeout, cancel_event=None, stall_timeout=None,
                 output_path=None, use_suspended=None, env: dict[str, str] | None = None,
                 on_output_line=None):
    """结构化 stdout 或产物增长计作进展，stderr 警告不续期。"""
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("任务已取消")
    native = os.name == "nt" and hasattr(pm, "spawn_suspended") and use_suspended is not False
    if not native and (not hasattr(pm, "spawn") or cancel_event is None and not stall_timeout):
        rm_kwargs: dict = {"timeout": timeout}
        if env is not None:
            try:
                sig = inspect.signature(pm.run_managed).parameters
                if "env" in sig or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.values()):
                    rm_kwargs["env"] = env
            except (TypeError, ValueError):
                rm_kwargs["env"] = env
        result = pm.run_managed(cmd, **rm_kwargs)
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("任务已取消")
        return result
    start = last = time.monotonic()
    done = Event()
    errors = []
    line_bufs = {"stdout": bytearray(), "stderr": bytearray()}
    line_lock = __import__("threading").Lock()

    def progress(channel, size):
        nonlocal last
        if channel == "stdout" and size:
            last = time.monotonic()

    def _on_chunk(channel, chunk):
        if on_output_line is None or not chunk:
            return
        lines_to_emit = []
        with line_lock:
            buf = line_bufs.get(channel)
            if buf is None:
                return
            buf.extend(chunk)
            # Split on both \r and \n to capture carriage-return progress updates reliably
            while True:
                idx_n = buf.find(b"\n")
                idx_r = buf.find(b"\r")
                if idx_n < 0 and idx_r < 0:
                    if len(buf) > 16384:
                        del buf[:-4096]
                    break
                idx = min(idx_n, idx_r) if (idx_n >= 0 and idx_r >= 0) else (idx_n if idx_n >= 0 else idx_r)
                raw_line = bytes(buf[:idx])
                del buf[: idx + 1]
                text = raw_line.decode("utf-8", errors="replace").strip()
                if text:
                    lines_to_emit.append(text)
            for text in lines_to_emit:
                try:
                    on_output_line(channel, text)
                except Exception as cb_exc:
                    import logging

                    logging.getLogger(__name__).warning("子进程输出回调异常（%s）：%s", channel, cb_exc)

    spawn_kwargs: dict = {"progress_callback": progress, "env": env}
    if on_output_line is not None:
        spawn_kwargs["chunk_callback"] = _on_chunk

    proc = (pm.spawn_suspended(cmd, **spawn_kwargs) if native else
            pm.spawn(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env))

    def watch():
        nonlocal last
        prev = 0
        try:
            while not done.wait(0.05):
                if (cancel_event and cancel_event.is_set()) or pm.stop_event.is_set():
                    raise InterruptedError("任务已取消")
                now = time.monotonic()
                if now - start >= timeout:
                    raise TimeoutError("PROC_HARD_TIMEOUT")
                if output_path:
                    try:
                        size = (sum(p.stat().st_size for p in output_path.iterdir() if p.is_file())
                                if output_path.is_dir() else output_path.stat().st_size)
                    except FileNotFoundError:
                        size = 0
                    if size > prev:
                        last = now
                    prev = size
                if stall_timeout and now - last >= stall_timeout:
                    raise TimeoutError("PROC_STALL_TIMEOUT")
        except Exception as exc:
            errors.append(exc)
            if native:
                proc.stop(timeout=3)
            else:
                from corpus_factory.proc_guard import _kill_process_tree
                _kill_process_tree(proc.pid)

    watcher = Thread(target=watch)
    watcher.start()
    try:
        if native:
            result = proc.wait(timeout=timeout + 4)
            if result.still_alive:
                result = proc.stop(timeout=3)
            if not result.stopped:
                raise RuntimeError(f"子进程未收敛 {result}")
            out, err = proc.stdout, proc.stderr
            if proc.stdout_spill_path:
                proc.stdout_spill_path.unlink(missing_ok=True)
        else:
            out, err = proc.communicate()
    finally:
        done.set()
        watcher.join()
        if not native:
            pm.unregister(proc)
        else:
            lr = getattr(proc, "last_result", None)
            if lr is None or not lr.stopped or lr.still_alive or getattr(proc, "hProcess", None):
                pm.mark_unsettled(proc)
            else:
                pm.unregister(proc)
    if errors:
        raise errors[0]
    if cancel_event and cancel_event.is_set():
        raise InterruptedError("任务已取消")
    return subprocess.CompletedProcess(cmd, proc.returncode, out.decode("utf8", "replace"), err.decode("utf8", "replace"))


class MediaDecodeError(RuntimeError):
    """Fail-Loud error raised when media container or bitstream cannot be decoded."""


class NoAudioTrackError(Exception):
    """Raised when a valid video file contains zero audio streams."""


def probe_media_info(
    media_path: Path,
    *,
    app_dir: Path | None = None,
    proc_manager: ProcessTreeManager | None = None,
    cancel_event=None,
    use_suspended=None,
) -> MediaProbeInfo:
    if not media_path.is_file() or media_path.stat().st_size == 0:
        raise MediaDecodeError(f"媒体文件不存在或为空：{media_path}")
    ffprobe_bin = resolve_binary("ffprobe", app_dir=app_dir)
    pm = proc_manager or ProcessTreeManager()
    cmd = [
        str(ffprobe_bin),
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type,width,height:format=duration",
        "-of",
        "json",
        str(media_path),
    ]
    proc = run_observed(pm, cmd, timeout=30, cancel_event=cancel_event, use_suspended=use_suspended)
    if proc.returncode != 0:
        raise MediaDecodeError(f"FFprobe 校验失败（{media_path.name}）：{(proc.stderr or proc.stdout).strip()[:300]}")
    data = json.loads(proc.stdout or "{}")
    streams_raw = data.get("streams") or []
    streams = {str(s.get("codec_type", "")).lower() for s in streams_raw if isinstance(s, dict)}
    width = 0
    height = 0
    for s in streams_raw:
        if isinstance(s, dict) and str(s.get("codec_type", "")).lower() == "video":
            width = int(s.get("width") or 0)
            height = int(s.get("height") or 0)
            break
    dur_raw = (data.get("format") or {}).get("duration")
    try:
        duration_sec = float(dur_raw) if dur_raw is not None else 0.0
    except (TypeError, ValueError):
        duration_sec = 0.0
    return MediaProbeInfo(streams=streams, duration_sec=max(0.0, duration_sec), width=width, height=height)


def extract_wav_16k_mono(
    video_path: Path,
    wav_path: Path,
    *,
    app_dir: Path | None = None,
    proc_manager: ProcessTreeManager | None = None,
    cancel_event=None,
    use_suspended=None,
    stall_timeout=60,
) -> Path:
    """Extract 16kHz mono PCM16 WAV placing -vn BEFORE -i to isolate corrupted video frames."""
    pm = proc_manager or ProcessTreeManager()
    info = probe_media_info(video_path, app_dir=app_dir, proc_manager=pm, cancel_event=cancel_event, use_suspended=use_suspended)
    if "audio" not in info.streams:
        raise NoAudioTrackError(f"视频不包含音轨：{video_path.name}")

    ffmpeg_bin = resolve_binary("ffmpeg", app_dir=app_dir)
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    if wav_path.exists():
        wav_path.unlink()

    cmd = [
        str(ffmpeg_bin),
        "-y",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-vn",
        "-i",
        str(video_path),
        "-map",
        "0:a:0",
        "-vn",
        "-acodec",
        "pcm_s16le",
        "-ar",
        "16000",
        "-ac",
        "1",
        str(wav_path),
    ]
    proc = run_observed(pm, cmd, timeout=180, cancel_event=cancel_event, use_suspended=use_suspended,
                        stall_timeout=stall_timeout, output_path=wav_path)
    if proc.returncode != 0:
        if wav_path.exists():
            wav_path.unlink()
        raise MediaDecodeError(f"FFmpeg 抽取音轨失败（{video_path.name}）：{(proc.stderr or proc.stdout).strip()[:300]}")
    if not wav_path.is_file() or wav_path.stat().st_size <= 44:
        if wav_path.exists():
            wav_path.unlink()
        raise MediaDecodeError(f"FFmpeg 抽取结果 WAV 为空：{wav_path.name}")
    return wav_path


def extract_video_frames_raw(
    video_path: Path,
    out_dir: Path,
    *,
    fps: float = 4.0,
    max_width: int = 640,
    max_raw_samples: int = 720,
    duration_sec: float = 0.0,
    app_dir: Path | None = None,
    proc_manager: ProcessTreeManager | None = None,
    cancel_event=None,
    use_suspended=None,
    stall_timeout=60,
) -> list[tuple[float, Path]]:
    """Sample frames via FFmpeg adapting fps for long videos so raw samples stay capped (M02)."""
    ffmpeg_bin = resolve_binary("ffmpeg", app_dir=app_dir)
    pm = proc_manager or ProcessTreeManager()
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("sample_*.jpg"):
        old.unlink()

    eff_fps = float(fps)
    if duration_sec > 0 and max_raw_samples > 0:
        max_fps_for_cap = float(max_raw_samples) / float(duration_sec)
        if max_fps_for_cap < eff_fps:
            eff_fps = max(0.05, round(max_fps_for_cap, 4))

    vf = f"fps={eff_fps},scale='min({int(max_width)},iw)':-2"
    cmd = [
        str(ffmpeg_bin),
        "-y",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(video_path),
        "-vf",
        vf,
        "-frames:v",
        str(int(max(1, max_raw_samples))),
        "-q:v",
        "3",
        str(out_dir / "sample_%05d.jpg"),
    ]
    proc = run_observed(pm, cmd, timeout=240, cancel_event=cancel_event, use_suspended=use_suspended,
                        stall_timeout=stall_timeout, output_path=out_dir)
    if proc.returncode != 0:
        raise MediaDecodeError(f"FFmpeg 抽帧失败（{video_path.name}）：{(proc.stderr or proc.stdout).strip()[:300]}")

    files = sorted(out_dir.glob("sample_*.jpg"))
    return [(idx / float(eff_fps), p) for idx, p in enumerate(files)]
