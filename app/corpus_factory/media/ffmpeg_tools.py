"""FFmpeg / FFprobe wrapper managed by ProcessTreeManager with -vn pre-input corruption isolation."""

from __future__ import annotations

import json
from pathlib import Path

from corpus_factory.media.base import MediaProbeInfo
from corpus_factory.paths import resolve_binary
from corpus_factory.proc_guard import ProcessTreeManager


class MediaDecodeError(RuntimeError):
    """Fail-Loud error raised when media container or bitstream cannot be decoded."""


class NoAudioTrackError(Exception):
    """Raised when a valid video file contains zero audio streams."""


def probe_media_info(
    media_path: Path,
    *,
    app_dir: Path | None = None,
    proc_manager: ProcessTreeManager | None = None,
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
    proc = pm.run_managed(cmd, timeout=60.0)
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
) -> Path:
    """Extract 16kHz mono PCM16 WAV placing -vn BEFORE -i to isolate corrupted video frames."""
    pm = proc_manager or ProcessTreeManager()
    info = probe_media_info(video_path, app_dir=app_dir, proc_manager=pm)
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
    proc = pm.run_managed(cmd, timeout=180.0)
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
    proc = pm.run_managed(cmd, timeout=300.0)
    if proc.returncode != 0:
        raise MediaDecodeError(f"FFmpeg 抽帧失败（{video_path.name}）：{(proc.stderr or proc.stdout).strip()[:300]}")

    files = sorted(out_dir.glob("sample_*.jpg"))
    return [(idx / float(eff_fps), p) for idx, p in enumerate(files)]
