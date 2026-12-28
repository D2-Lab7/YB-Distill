"""Shared test helpers (no external network, no hardcoded local drive paths)."""

from __future__ import annotations

import shutil
import subprocess
import wave
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw


def find_ffmpeg_pair() -> tuple[str, str]:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise RuntimeError("测试环境缺少 ffmpeg/ffprobe。")
    return ffmpeg, ffprobe


def make_synthetic_demo_video(
    out_mp4: Path,
    *,
    width: int = 320,
    height: int = 240,
    fps: int = 4,
    duration_sec: int = 6,
    popup_at_sec: float = 3.0,
    with_speech_like_audio: bool = True,
) -> Path:
    """Create a synthetic video: bottom 18% subtitle changes EVERY second; main UI popup appears at popup_at_sec."""
    ffmpeg, _ = find_ffmpeg_pair()
    frames_dir = out_mp4.parent / f"_gen_{out_mp4.stem}"
    frames_dir.mkdir(parents=True, exist_ok=True)
    total_frames = fps * duration_sec
    sub_top = int(height * 0.84)

    for i in range(total_frames):
        t = i / float(fps)
        im = Image.new("RGB", (width, height), (240, 244, 250))
        draw = ImageDraw.Draw(im)
        # Main UI header
        draw.rectangle((0, 0, width, 28), fill=(30, 41, 59))
        # Static background card
        draw.rectangle((16, 42, width - 16, sub_top - 12), fill=(255, 255, 255), outline=(203, 213, 225), width=2)

        # ONLY trigger a real main-UI modal popup at t >= popup_at_sec
        if t >= popup_at_sec:
            draw.rectangle((60, 62, width - 60, sub_top - 26), fill=(37, 99, 235), outline=(15, 23, 42), width=3)
            draw.rectangle((80, 82, width - 80, 108), fill=(255, 255, 255))
            draw.rectangle((80, 120, width - 100, 146), fill=(250, 204, 21))

        # Bottom 18% subtitle bar CHANGES WILDLY every single second (must NOT trigger keyframes!)
        sub_colors = [(15, 23, 42), (220, 38, 38), (22, 163, 74), (234, 179, 8), (124, 58, 237), (8, 145, 178)]
        bar_color = sub_colors[int(t) % len(sub_colors)]
        draw.rectangle((0, sub_top, width, height), fill=bar_color)
        draw.text((20, sub_top + 10), f"SUBTITLE CHANGE #{i}", fill=(255, 255, 255))

        im.save(frames_dir / f"f_{i:04d}.png")

    wav_path = frames_dir / "audio.wav"
    sr = 16000
    n_samples = sr * duration_sec
    if with_speech_like_audio:
        ts = np.arange(n_samples, dtype=np.float32) / sr
        # Modulated bursts simulating speech energy envelope
        envelope = (np.sin(2 * np.pi * 2.5 * ts) > -0.1).astype(np.float32) * (0.5 + 0.5 * np.sin(2 * np.pi * 1.1 * ts))
        sig = np.sin(2 * np.pi * 320 * ts) * envelope * 0.25
    else:
        sig = np.zeros(n_samples, dtype=np.float32)
    pcm = (np.clip(sig, -1.0, 1.0) * 32767).astype(np.int16)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())

    cmd = [
        ffmpeg,
        "-y",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-framerate",
        str(fps),
        "-i",
        str(frames_dir / "f_%04d.png"),
        "-i",
        str(wav_path),
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-preset",
        "ultrafast",
        "-c:a",
        "aac",
        "-shortest",
        str(out_mp4),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"合成视频失败：{proc.stderr}")
    shutil.rmtree(frames_dir, ignore_errors=True)
    return out_mp4


def make_synthetic_silent_multistate_video(
    out_mp4: Path,
    *,
    width: int = 320,
    height: int = 240,
    fps: int = 4,
    duration_sec: int = 5,
) -> Path:
    """Create a completely silent multi-state screen recording video (visual_only)."""
    ffmpeg, _ = find_ffmpeg_pair()
    frames_dir = out_mp4.parent / f"_gen_{out_mp4.stem}"
    frames_dir.mkdir(parents=True, exist_ok=True)
    palette = [(30, 41, 59), (16, 185, 129), (239, 68, 68)]
    for i in range(fps * duration_sec):
        t = i / float(fps)
        state_idx = 0 if t < 1.5 else (1 if t < 3.2 else 2)
        im = Image.new("RGB", (width, height), (248, 250, 252))
        draw = ImageDraw.Draw(im)
        draw.rectangle((20, 20, width - 20, height - 60), fill=palette[state_idx], outline=(0, 0, 0), width=2)
        draw.rectangle((40 + state_idx * 40, 40, 140 + state_idx * 40, 120), fill=(255, 255, 255))
        im.save(frames_dir / f"s_{i:04d}.png")

    wav_path = frames_dir / "silent.wav"
    sr = 16000
    pcm = np.zeros(sr * duration_sec, dtype=np.int16)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())

    cmd = [
        ffmpeg,
        "-y",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-framerate",
        str(fps),
        "-i",
        str(frames_dir / "s_%04d.png"),
        "-i",
        str(wav_path),
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-preset",
        "ultrafast",
        "-c:a",
        "aac",
        "-shortest",
        str(out_mp4),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"合成静音视频失败：{proc.stderr}")
    shutil.rmtree(frames_dir, ignore_errors=True)
    return out_mp4


def make_synthetic_carousel_images(out_dir: Path, count: int = 3) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    colors = [(37, 99, 235), (5, 150, 105), (217, 119, 6)]
    for idx in range(1, count + 1):
        im = Image.new("RGB", (640, 400), (255, 255, 255))
        draw = ImageDraw.Draw(im)
        draw.rectangle((0, 0, 640, 72), fill=colors[(idx - 1) % len(colors)])
        draw.text((24, 24), f"SLIDE {idx:02d} SPEC SHEET", fill=(255, 255, 255))
        draw.rectangle((32, 104, 608, 350), outline=(100, 116, 139), width=3)
        draw.text((52, 140), f"Feature Metric #{idx}: Value = {idx * 42}%", fill=(15, 23, 42))
        p = out_dir / f"slide_{idx:02d}.jpg"
        im.save(p, format="JPEG", quality=90)
        paths.append(p)
    return paths


def make_synthetic_long_video(out_mp4: Path, duration_sec: int = 1860) -> Path:
    """Fast-encode a >30 minute (31m) 160x90 1fps MP4 in < 2 seconds."""
    ffmpeg, _ = find_ffmpeg_pair()
    cmd = [
        ffmpeg,
        "-y",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"color=c=#1e293b:s=160x90:r=1:d={duration_sec}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-g",
        "300",
        "-pix_fmt",
        "yuv420p",
        str(out_mp4),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"合成长视频失败：{proc.stderr}")
    return out_mp4
