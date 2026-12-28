"""Gate 1 unit tests: four-track media routing, subtitle mask, frame budgets, VAD guard, and long anchors."""

from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from corpus_factory.media import (
    build_spatial_weight_mask,
    build_whisper_transcribe_kwargs,
    compute_grid_delta_metrics,
    compute_masked_dhash,
    process_work_four_tracks,
    resolve_frame_budget,
    select_steady_keyframes_from_sequence,
    should_route_visual_only,
)
from corpus_factory.media.whisper_engine import estimate_energy_vad_ratio
from corpus_factory.models import SubtitleSegment, WorkMetadata, classify_content_status
from fixtures_media import make_synthetic_carousel_images, make_synthetic_silent_multistate_video


def _save_frame(path: Path, *, main_color: tuple[int, int, int], sub_color: tuple[int, int, int], corner_color: tuple[int, int, int] = (255, 255, 255), accent_box: bool = False) -> Path:
    im = Image.new("RGB", (320, 240), main_color)
    draw = ImageDraw.Draw(im)
    # Corner watermark area
    draw.rectangle((0, 0, 40, 24), fill=corner_color)
    if accent_box:
        draw.rectangle((60, 48, 260, 160), fill=(250, 204, 21), outline=(15, 23, 42), width=3)
    # Bottom 18% subtitle area
    sub_y = int(240 * 0.83)
    draw.rectangle((0, sub_y, 320, 240), fill=sub_color)
    im.save(path)
    return path


def test_spatial_mask_zeros_bottom_18_percent_and_downweights_corners() -> None:
    mask = build_spatial_weight_mask(100, 100)
    assert np.all(mask[82:, :] == 0.0)
    assert abs(float(mask[0, 0]) - 0.15) < 1e-5
    assert abs(float(mask[0, 99]) - 0.15) < 1e-5
    assert float(mask[40, 50]) == 1.0


def test_masked_grid_ignores_bottom_subtitle_changes() -> None:
    arr1 = np.zeros((100, 100), dtype=np.float32)
    arr2 = arr1.copy()
    arr2[83:, :] = 1.0  # Extreme subtitle flicker in bottom 17%
    mask = build_spatial_weight_mask(100, 100)
    max_cell, global_mae = compute_grid_delta_metrics(arr1, arr2, mask)
    assert max_cell == 0.0
    assert global_mae == 0.0


def test_masked_dhash_identical_when_only_subtitle_changes() -> None:
    arr1 = np.zeros((100, 100), dtype=np.float32)
    arr1[20:60, 20:80] = 0.7
    arr2 = arr1.copy()
    arr2[85:, :] = 1.0
    assert compute_masked_dhash(arr1) == compute_masked_dhash(arr2)


def test_steady_sampler_ignores_subtitle_flicker_and_captures_ui_jump(tmp_path: Path) -> None:
    seq: list[tuple[float, Path]] = []
    sub_palette = [(0, 0, 0), (255, 0, 0), (0, 255, 0), (0, 0, 255)]
    for i in range(16):
        ts = i * 0.25
        main = (240, 240, 240) if ts < 2.0 else (30, 64, 175)
        p = _save_frame(
            tmp_path / f"f_{i:02d}.png",
            main_color=main,
            sub_color=sub_palette[i % 4],
            accent_box=(ts >= 2.0),
        )
        seq.append((ts, p))

    kfs = select_steady_keyframes_from_sequence(seq, tmp_path / "out", duration_sec=4.0)
    assert len(kfs) == 2
    assert kfs[0].timestamp_sec == 0.0
    assert kfs[1].timestamp_sec >= 2.25  # Settled capture after jump at 2.0s


def test_frame_budget_short_24_and_long_60() -> None:
    assert resolve_frame_budget(120.0) == 24
    assert resolve_frame_budget(1800.0) == 60
    assert resolve_frame_budget(120.0, explicit_budget=10) == 10


def test_steady_sampler_enforces_budget_cap_preserving_order(tmp_path: Path) -> None:
    seq: list[tuple[float, Path]] = []
    for i in range(30):
        # Every 0.5s radically change main screen
        c = ((i * 53) % 255, (i * 97) % 255, (i * 131) % 255)
        im = Image.new("RGB", (320, 240), c)
        draw = ImageDraw.Draw(im)
        draw.rectangle(((i * 17) % 200, 30, (i * 17) % 200 + 80, 150), fill=(255, 255, 255))
        p = tmp_path / f"b_{i:02d}.png"
        im.save(p)
        seq.append((i * 0.5, p))

    kfs = select_steady_keyframes_from_sequence(seq, tmp_path / "budget_out", duration_sec=60.0, max_frames=5)
    assert len(kfs) == 5
    timestamps = [k.timestamp_sec for k in kfs]
    assert timestamps == sorted(timestamps)
    assert timestamps[0] == 0.0


def test_whisper_zh_locks_anti_hallucination_params() -> None:
    kw_zh = build_whisper_transcribe_kwargs("zh")
    assert kw_zh["language"] == "zh"
    assert kw_zh["condition_on_previous_text"] is False
    assert kw_zh["repetition_penalty"] >= 1.1
    assert kw_zh["no_speech_threshold"] == 0.6

    kw_en = build_whisper_transcribe_kwargs("en")
    assert kw_en["language"] == "en"
    assert "initial_prompt" not in kw_en


def test_energy_vad_detects_silence_and_steady_drone() -> None:
    sr = 16000
    silence = np.zeros(sr * 2, dtype=np.float32)
    assert estimate_energy_vad_ratio(silence, sr) == 0.0

    t = np.arange(sr * 2, dtype=np.float32) / sr
    drone = np.sin(2 * np.pi * 440 * t) * 0.2
    assert estimate_energy_vad_ratio(drone, sr) < 0.2


def test_visual_only_routing_and_not_filtered_as_empty() -> None:
    assert should_route_visual_only(
        has_direct_subtitles=False,
        has_audio_track=True,
        vad_speech_ratio=0.02,
        transcript_text="谢谢观看订阅",
    ) is True
    assert should_route_visual_only(
        has_direct_subtitles=True,
        has_audio_track=True,
        vad_speech_ratio=0.0,
        transcript_text="Subtitle exists",
    ) is False
    assert classify_content_status(
        status="completed",
        content_type="visual_only",
        transcript_chars=0,
        ocr_chars=0,
        keyframe_count=3,
    ) == "ready"


def test_track_1_image_carousel_skips_audio_video(tmp_path: Path) -> None:
    imgs = make_synthetic_carousel_images(tmp_path / "src_imgs", count=3)
    work = WorkMetadata(
        platform="douyin",
        item_id="img_001",
        domain="product_review",
        creator_slug="_singles",
        work_type="image",
        canonical_url="https://www.douyin.com/note/img_001",
        harvest_scope="single",
    )
    res = process_work_four_tracks(
        work,
        raw_dir=tmp_path / "raw",
        keyframes_dir=tmp_path / "kf",
        images_dir=tmp_path / "imgs",
        media_archive_dir=tmp_path / "arch",
        tmp_dir=tmp_path / "tmp",
        image_paths=imgs,
        ocr_fn=lambda p: f"识别内容-{p.stem}",
    )
    assert res.content_type == "image_carousel"
    assert res.skipped_audio_video is True
    assert res.subtitle_source == "skipped"
    assert "### 图 01" in res.markdown_body
    assert "### 图 03" in res.markdown_body
    assert "识别内容-img_01" in res.markdown_body


def test_track_4_visual_only_auto_archives_single_video(tmp_path: Path) -> None:
    silent_mp4 = make_synthetic_silent_multistate_video(tmp_path / "silent.mp4")
    work = WorkMetadata(
        platform="douyin",
        item_id="vo_001",
        domain="tutorial_skills",
        creator_slug="_singles",
        work_type="video",
        canonical_url="https://www.douyin.com/video/vo_001",
        harvest_scope="single",
    )
    res = process_work_four_tracks(
        work,
        raw_dir=tmp_path / "raw",
        keyframes_dir=tmp_path / "kf",
        images_dir=tmp_path / "imgs",
        media_archive_dir=tmp_path / "arch",
        tmp_dir=tmp_path / "tmp",
        video_path=silent_mp4,
    )
    assert res.content_type == "visual_only"
    assert res.low_word_filter_exempt is True
    assert res.media_archived_path is not None and res.media_archived_path.is_file()
    assert "状态 01" in res.markdown_body
    assert len(res.keyframes) >= 2


def test_track_2_subtitle_direct_skips_whisper(tmp_path: Path) -> None:
    silent_mp4 = make_synthetic_silent_multistate_video(tmp_path / "sub_vid.mp4")
    called_whisper = []
    work = WorkMetadata(
        platform="youtube",
        item_id="yt_sub_1",
        domain="research_business",
        creator_slug="chan",
        work_type="video",
        canonical_url="https://www.youtube.com/watch?v=yt_sub_1234",
        subtitles=[SubtitleSegment(0.0, 2.0, "Direct subtitle line one"), SubtitleSegment(2.0, 4.0, "Line two")],
    )
    res = process_work_four_tracks(
        work,
        raw_dir=tmp_path / "raw",
        keyframes_dir=tmp_path / "kf",
        images_dir=tmp_path / "imgs",
        media_archive_dir=tmp_path / "arch",
        tmp_dir=tmp_path / "tmp",
        video_path=silent_mp4,
        whisper_runner=lambda *a, **k: called_whisper.append(1),
    )
    assert res.content_type == "speech_standard"
    assert res.subtitle_source == "subtitle_direct"
    assert len(called_whisper) == 0


def test_track_3_visual_demo_aligns_keyframes_and_transcript(tmp_path: Path) -> None:
    silent_mp4 = make_synthetic_silent_multistate_video(tmp_path / "demo_vid.mp4")
    work = WorkMetadata(
        platform="youtube",
        item_id="yt_demo_1",
        domain="tutorial_skills",
        creator_slug="_singles",
        work_type="video",
        canonical_url="https://www.youtube.com/watch?v=yt_demo_123",
        harvest_scope="single",
        subtitles=[
            SubtitleSegment(0.2, 1.4, "首先打开主面板"),
            SubtitleSegment(2.0, 3.0, "点击切换绿色状态"),
        ],
    )
    res = process_work_four_tracks(
        work,
        raw_dir=tmp_path / "raw",
        keyframes_dir=tmp_path / "kf",
        images_dir=tmp_path / "imgs",
        media_archive_dir=tmp_path / "arch",
        tmp_dir=tmp_path / "tmp",
        visual_demo=True,
        video_path=silent_mp4,
    )
    assert res.content_type == "visual_demo"
    assert "声画时间轴对齐稿" in res.markdown_body
    assert "首先打开主面板" in res.markdown_body
    assert len(res.keyframes) >= 2
