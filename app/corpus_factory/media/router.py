"""Four-track adaptive media translation router (image_carousel / speech_standard / visual_demo / visual_only)."""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from corpus_factory.adapters.youtube.parser import render_anchored_transcript
from corpus_factory.media.base import KeyframeRecord, OcrPageResult, TrackProcessingResult
from corpus_factory.media.ffmpeg_tools import NoAudioTrackError, extract_wav_16k_mono, probe_media_info
from corpus_factory.media.ocr_engine import run_ocr_on_images
from corpus_factory.media.visual_sampler import sample_video_steady_keyframes
from corpus_factory.media.whisper_engine import transcribe_wav_with_vad
from corpus_factory.models import SubtitleSegment, WorkMetadata, format_hms, format_timestamp
from corpus_factory.proc_guard import ProcessTreeManager, check_all_target_volumes


def _rel_md_path(asset_path: Path, md_dir: Path) -> str:
    try:
        return asset_path.resolve().relative_to(md_dir.resolve()).as_posix()
    except ValueError:
        import os

        return os.path.relpath(asset_path.resolve(), md_dir.resolve()).replace("\\", "/")


def format_image_carousel_markdown(pages: list[OcrPageResult], *, md_dir: Path) -> str:
    blocks: list[str] = ["## 多图图文逐页转译\n"]
    for page in pages:
        rel = _rel_md_path(page.image_path, md_dir)
        blocks.append(f"### 图 {page.index:02d}\n")
        blocks.append(f"![图 {page.index:02d}]({rel})\n")
        body = page.text.strip() if page.text.strip() else "（本页未识别到文字）"
        blocks.append(f"{body}\n")
    return "\n".join(blocks).strip() + "\n"


def format_visual_demo_markdown(
    keyframes: list[KeyframeRecord],
    segments: list[SubtitleSegment],
    *,
    md_dir: Path,
    subtitle_source: str = "",
) -> str:
    """Interleave steady-state keyframes with aligned speech/subtitle segments."""
    header = ["## 声画时间轴对齐稿（画面演示模式）\n"]
    if subtitle_source == "subtitle_direct":
        header.append("> 字幕来源：字幕直通（已跳过 Whisper 转写）\n")
    if not keyframes:
        body = "\n".join(f"- [{format_hms(s.start_sec)}] {s.text}" for s in segments)
        return "\n".join(header) + "\n" + body + "\n"

    lines = list(header)
    seg_idx = 0
    n_seg = len(segments)
    for k_idx, kf in enumerate(keyframes):
        next_ts = keyframes[k_idx + 1].timestamp_sec if k_idx + 1 < len(keyframes) else float("inf")
        rel = _rel_md_path(kf.path, md_dir)
        ts_label = format_timestamp(kf.timestamp_sec)
        lines.append(f"### 画面 [{ts_label}]\n")
        lines.append(f"![画面 {ts_label}]({rel})\n")
        matched: list[str] = []
        while seg_idx < n_seg and segments[seg_idx].start_sec < next_ts:
            seg = segments[seg_idx]
            matched.append(f"- [{format_timestamp(seg.start_sec)}] {seg.text}")
            seg_idx += 1
        if matched:
            lines.append("**同期口播/字幕：**\n" + "\n".join(matched) + "\n")
        else:
            lines.append("_（本时段无新增口播）_\n")
    return "\n".join(lines).strip() + "\n"


def format_visual_only_markdown(keyframes: list[KeyframeRecord], *, md_dir: Path) -> str:
    """Render silent/BGM screen recording storyboard: 状态 01 [MM:SS] -> 状态 N [MM:SS]."""
    lines = [
        "## 界面状态演进分镜稿（无口播纯画面）\n",
        "> 轨道标记：`content_type: visual_only`（低人声静默录屏，已丢弃 BGM 幻觉且 exempt 低字数过滤）\n",
    ]
    if not keyframes:
        lines.append("（未捕获到有效状态变化帧）\n")
        return "\n".join(lines)
    arrow_chain = " → ".join(f"状态 {kf.index:02d} [{format_timestamp(kf.timestamp_sec)}]" for kf in keyframes)
    lines.append(f"**演进链路：** {arrow_chain}\n")
    for kf in keyframes:
        rel = _rel_md_path(kf.path, md_dir)
        ts_label = format_timestamp(kf.timestamp_sec)
        lines.append(f"### 状态 {kf.index:02d} [{ts_label}]\n")
        lines.append(f"![状态 {kf.index:02d} {ts_label}]({rel})\n")
        if kf.ocr_text.strip():
            lines.append(f"识别文本：{kf.ocr_text.strip()}\n")
    return "\n".join(lines).strip() + "\n"


class VisualOnlyNeedsVideoError(RuntimeError):
    """Raised when an audio-only download routes to visual_only and video frames are required."""


@dataclass
class DeliveryResult(TrackProcessingResult):
    delivery_mode: str = ""
    artifacts: list[dict] = field(default_factory=list)


def process_work_four_tracks(
    work: WorkMetadata,
    *,
    raw_dir: Path,
    keyframes_dir: Path,
    images_dir: Path,
    media_archive_dir: Path,
    tmp_dir: Path,
    visual_demo: bool = False,
    retain_raw_media: bool = False,
    min_free_disk_gb: float = 2.0,
    video_path: Path | None = None,
    image_paths: list[Path] | None = None,
    asr_language: str = "auto",
    whisper_model: str = "large-v3-turbo",
    device_mode: str = "auto",
    model_cache_dir: Path | None = None,
    model_mirror: str = "hf-mirror",
    app_dir: Path | None = None,
    proc_manager: ProcessTreeManager | None = None,
    whisper_runner: Any = None,
    ocr_fn: Callable[[Path], str] | None = None,
    max_keyframes: int | None = None,
    sample_fps: float = 4.0,
    progress_cb: Callable[[str, dict[str, Any]], None] | None = None,
    cancel_event=None,
    staged_dir: Path | None = None,
    media_staged_dir: Path | None = None,
    require_video_on_visual_only: bool = False,
) -> DeliveryResult:
    """Execute the four-track adaptive translation pipeline with disk guard & WinError-safe cleanup."""
    def check():
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("媒体处理已取消")

    check()
    targets = {"images_dir": images_dir, "keyframes_dir": keyframes_dir, "media_archive": media_archive_dir}
    media_stage_root = media_archive_dir
    if staged_dir is not None:
        staged_dir = Path(staged_dir)
        images_dir = staged_dir / "images"
        keyframes_dir = staged_dir / "keyframes"
        media_stage_root = Path(media_staged_dir) if media_staged_dir is not None else (staged_dir / "media")
        media_archive_dir = media_stage_root
    elif media_staged_dir is not None:
        media_stage_root = Path(media_staged_dir)
        media_archive_dir = media_stage_root
    else:
        raw_dir.mkdir(parents=True, exist_ok=True)

    def deliver(**kwargs):
        check()
        result = DeliveryResult(**kwargs)
        if result.media_archived_path:
            result.delivery_mode = "media_retained"
        elif result.image_pages:
            result.delivery_mode = "image_carousel_only"
        elif result.keyframes:
            result.delivery_mode = "visual_frames_only"
        elif result.subtitle_source == "subtitle_direct":
            result.delivery_mode = "subtitle_direct"
        else:
            result.delivery_mode = "whisper_text_only"
        if staged_dir is not None:
            for kind, source, records in (("images_dir", images_dir, result.image_pages),
                                          ("keyframes_dir", keyframes_dir, result.keyframes)):
                if not records:
                    continue
                target = targets[kind]
                result.artifacts.append(dict(kind=kind, staged_path=source, target_path=target))
                for record in records:
                    asset = record.image_path if kind == "images_dir" else record.path
                    result.markdown_body = result.markdown_body.replace(
                        "](" + _rel_md_path(asset, raw_dir) + ")",
                        "](" + _rel_md_path(target / asset.name, raw_dir) + ")")
        if (staged_dir is not None or media_staged_dir is not None) and result.media_archived_path:
            source = result.media_archived_path
            target = targets["media_archive"] / source.relative_to(media_stage_root)
            result.artifacts.append(dict(kind="media_archive", staged_path=source, target_path=target))
        return result
    tmp_dir.mkdir(parents=True, exist_ok=True)

    # Check disk free space across all actual target write volumes (M01)
    vol_checks = [staged_dir or raw_dir, tmp_dir, targets["media_archive"]]
    if media_staged_dir is not None:
        vol_checks.append(Path(media_staged_dir))
    check_all_target_volumes(*vol_checks, min_free_gb=min_free_disk_gb)

    # Track 1: image_carousel -> strictly skip ALL audio/video/ffmpeg/whisper pipelines
    if work.work_type == "image" or image_paths:
        import uuid

        src_imgs = sorted(p for p in (image_paths or []) if p.is_file())
        if not src_imgs:
            raise ValueError(f"Fail-Loud：图文作品 {work.item_id} 不包含任何有效图片文件，禁止产出空图文。")
        images_dir.mkdir(parents=True, exist_ok=True)
        saved_imgs: list[Path] = []
        # M03: Transactional directory swap with backup rollback so old/new image sets never mix!
        img_stage = images_dir / f".stage_{uuid.uuid4().hex[:8]}"
        img_backup = images_dir / f".backup_{uuid.uuid4().hex[:8]}"
        img_stage.mkdir(parents=True, exist_ok=True)
        staged_names: list[str] = []
        try:
            for idx, img in enumerate(src_imgs, start=1):
                check()
                fname = f"img_{idx:02d}{img.suffix.lower() or '.jpg'}"
                shutil.copy2(img, img_stage / fname)
                staged_names.append(fname)
            backed_up: list[tuple[Path, Path]] = []
            moved_in: list[Path] = []
            img_backup.mkdir(parents=True, exist_ok=True)
            img_cleanup_ok = False
            try:
                for old in list(images_dir.glob("img_*")):
                    if old.is_file():
                        bak = img_backup / old.name
                        old.replace(bak)
                        backed_up.append((bak, old))
                for fname in staged_names:
                    dst = images_dir / fname
                    (img_stage / fname).replace(dst)
                    moved_in.append(dst)
                    saved_imgs.append(dst)
                img_cleanup_ok = True
            except Exception as exc:
                rb_errors: list[str] = []
                for p in moved_in:
                    if p.exists():
                        try:
                            p.unlink()
                        except OSError as rm_exc:
                            rb_errors.append(f"删除新图 {p.name} 失败: {rm_exc}")
                for bak, orig in backed_up:
                    if bak.exists():
                        try:
                            bak.replace(orig)
                        except OSError as rb_exc:
                            rb_errors.append(f"恢复原图 {orig.name} 失败: {rb_exc}")
                if rb_errors:
                    raise OSError(f"图文替换失败且回滚未完全成功，备份已保留在 {img_backup}：{'; '.join(rb_errors)}") from exc
                img_cleanup_ok = True
                raise
            finally:
                if img_cleanup_ok and img_backup.exists():
                    shutil.rmtree(img_backup, ignore_errors=True)
        finally:
            if img_stage.exists():
                shutil.rmtree(img_stage, ignore_errors=True)

        if progress_cb is not None:
            progress_cb("visual_extract", {"message": "正在识别图文内容..."})
        ocr_pages = run_ocr_on_images(saved_imgs, ocr_fn=ocr_fn, cancel_event=cancel_event, progress_cb=progress_cb)
        total_ocr_chars = sum(p.char_count for p in ocr_pages)
        md_body = format_image_carousel_markdown(ocr_pages, md_dir=raw_dir)
        archived_path: Path | None = None
        if retain_raw_media and saved_imgs:
            arch_dir = media_archive_dir / work.platform / work.domain / work.harvest_scope / work.item_id
            arch_dir.mkdir(parents=True, exist_ok=True)
            a_stage = arch_dir / f".stage_{uuid.uuid4().hex[:8]}"
            a_backup = arch_dir / f".backup_{uuid.uuid4().hex[:8]}"
            a_stage.mkdir(parents=True, exist_ok=True)
            try:
                for p in saved_imgs:
                    shutil.copy2(p, a_stage / p.name)
                a_backed: list[tuple[Path, Path]] = []
                a_moved: list[Path] = []
                a_cleanup_ok = False
                a_backup.mkdir(parents=True, exist_ok=True)
                try:
                    for old in list(arch_dir.glob("img_*")):
                        if old.is_file():
                            bak = a_backup / old.name
                            old.replace(bak)
                            a_backed.append((bak, old))
                    for p in saved_imgs:
                        dst = arch_dir / p.name
                        (a_stage / p.name).replace(dst)
                        a_moved.append(dst)
                    a_cleanup_ok = True
                except Exception as exc:
                    rb_errors: list[str] = []
                    for mp in a_moved:
                        if mp.exists():
                            try:
                                mp.unlink()
                            except OSError as rm_exc:
                                rb_errors.append(f"删除归档新图 {mp.name} 失败: {rm_exc}")
                    for bak, orig in a_backed:
                        if bak.exists():
                            try:
                                bak.replace(orig)
                            except OSError as rb_exc:
                                rb_errors.append(f"恢复归档原图 {orig.name} 失败: {rb_exc}")
                    if rb_errors:
                        raise OSError(f"归档图文替换失败且回滚未完全成功，备份已保留在 {a_backup}：{'; '.join(rb_errors)}") from exc
                    a_cleanup_ok = True
                    raise
                finally:
                    if a_cleanup_ok and a_backup.exists():
                        shutil.rmtree(a_backup, ignore_errors=True)
            finally:
                if a_stage.exists():
                    shutil.rmtree(a_stage, ignore_errors=True)
            archived_path = arch_dir
        return deliver(
            content_type="image_carousel",
            subtitle_source="skipped",
            vad_speech_ratio=0.0,
            transcript_text="",
            transcript_chars=0,
            image_pages=ocr_pages,
            ocr_status="done" if total_ocr_chars > 0 else "no_text",
            ocr_chars=total_ocr_chars,
            media_archived_path=archived_path,
            markdown_body=md_body,
            skipped_audio_video=True,
            low_word_filter_exempt=True,
        )

    direct_segments = [s for s in work.subtitles if (s.text or "").strip()]
    if direct_segments and not visual_demo and not retain_raw_media and (video_path is None or not video_path.is_file()):
        transcript_text = "\n".join(s.text.strip() for s in direct_segments).strip()
        duration_sec = float(work.duration_sec or (direct_segments[-1].end_sec if direct_segments else 0.0))
        anchored = render_anchored_transcript(
            direct_segments,
            duration_sec=duration_sec,
            chapters=work.chapters,
            subtitle_source="subtitle_direct",
        )
        md_body = f"## 语音/字幕转写稿\n\n{anchored or transcript_text}\n"
        return deliver(
            content_type="speech_standard",
            subtitle_source="subtitle_direct",
            vad_speech_ratio=1.0,
            transcript_text=transcript_text,
            transcript_chars=len(transcript_text),
            segments=direct_segments,
            keyframes=[],
            ocr_status="skipped",
            ocr_chars=0,
            media_archived_path=None,
            markdown_body=md_body,
        )

    if video_path is None or not video_path.is_file():
        raise FileNotFoundError(f"视频文件不存在，无法执行媒体转译：{video_path}")

    pm = proc_manager or ProcessTreeManager()
    info = probe_media_info(video_path, app_dir=app_dir, proc_manager=pm, cancel_event=cancel_event)
    duration_sec = work.duration_sec or info.duration_sec
    has_audio = "audio" in info.streams

    # Subtitle fast-path (e.g., YouTube): skip Whisper completely when subtitles exist
    segments: list[SubtitleSegment] = list(work.subtitles)
    transcript_text = ""
    subtitle_source = ""
    vad_ratio = 0.0
    is_visual_only = False

    if segments:
        subtitle_source = "subtitle_direct"
        transcript_text = "\n".join(s.text for s in segments if s.text.strip()).strip()
        vad_ratio = 1.0
    elif has_audio:
        wav_path = tmp_dir / f"{work.item_id}.wav"
        if progress_cb is not None:
            progress_cb("asr_transcribe", {"message": "正在提取音频与语音转写..."})
        try:
            extract_wav_16k_mono(video_path, wav_path, app_dir=app_dir, proc_manager=pm, cancel_event=cancel_event)
            asr = transcribe_wav_with_vad(
                wav_path,
                asr_language=asr_language,
                model_id=whisper_model,
                device_mode=device_mode,
                model_cache_dir=model_cache_dir,
                model_mirror=model_mirror,
                whisper_runner=whisper_runner,
                progress_cb=progress_cb, cancel_event=cancel_event,
            )
            vad_ratio = asr.vad_speech_ratio
            if asr.is_visual_only:
                is_visual_only = True
                subtitle_source = "discarded_low_vad"
                segments = []
                transcript_text = ""
            else:
                subtitle_source = "whisper"
                segments = asr.segments
                transcript_text = asr.text
        except NoAudioTrackError:
            is_visual_only = True
            subtitle_source = "skipped"
        finally:
            if wav_path.exists():
                wav_path.unlink()
    else:
        is_visual_only = True
        subtitle_source = "skipped"

    # Track 4: visual_only (auto-archive raw .mp4 on single capture when video stream exists!)
    if is_visual_only:
        has_video = "video" in info.streams
        if not has_video and require_video_on_visual_only:
            raise VisualOnlyNeedsVideoError(
                f"作品 {work.item_id} 未检出有效人声，当前仅为纯音轨，需补下视频流提取关键画面帧。"
            )
        if has_video:
            if progress_cb is not None:
                try:
                    progress_cb("keyframes", {"message": "正在提取关键画面帧..."})
                except Exception:
                    pass
            keyframes = sample_video_steady_keyframes(
                video_path,
                keyframes_dir,
                duration_sec=duration_sec,
                max_frames=max_keyframes,
                fps=sample_fps,
                app_dir=app_dir,
                proc_manager=pm, cancel_event=cancel_event,
                tmp_dir=tmp_dir / f"kf_{work.item_id}",
            )
        else:
            keyframes = []
        archived_path = None
        if (work.harvest_scope == "single" and has_video) or retain_raw_media:
            arch_dir = media_archive_dir / work.platform / work.domain / work.harvest_scope / work.item_id
            arch_dir.mkdir(parents=True, exist_ok=True)
            arch_file = arch_dir / f"{work.item_id}{video_path.suffix.lower() or '.mp4'}"
            if video_path.resolve() != arch_file.resolve():
                shutil.copy2(video_path, arch_file)
            archived_path = arch_file
        md_body = format_visual_only_markdown(keyframes, md_dir=raw_dir)
        return deliver(
            content_type="visual_only",
            subtitle_source=subtitle_source,
            vad_speech_ratio=vad_ratio,
            transcript_text="",
            transcript_chars=0,
            keyframes=keyframes,
            ocr_status="skipped",
            ocr_chars=0,
            media_archived_path=archived_path,
            markdown_body=md_body,
            low_word_filter_exempt=True,
        )

    # Archive raw .mp4 when requested by user
    archived_path = None
    if retain_raw_media:
        arch_dir = media_archive_dir / work.platform / work.domain / work.harvest_scope / work.item_id
        arch_dir.mkdir(parents=True, exist_ok=True)
        arch_file = arch_dir / f"{work.item_id}{video_path.suffix.lower() or '.mp4'}"
        if video_path.resolve() != arch_file.resolve():
            shutil.copy2(video_path, arch_file)
        archived_path = arch_file

    # Track 3: visual_demo (steady 3x3 keyframes + audio-visual timeline alignment)
    if visual_demo:
        if progress_cb is not None:
            try:
                progress_cb("keyframes", {"message": "正在提取关键画面帧..."})
            except Exception:
                pass
        keyframes = sample_video_steady_keyframes(
            video_path,
            keyframes_dir,
            duration_sec=duration_sec,
            max_frames=max_keyframes,
            fps=sample_fps,
            app_dir=app_dir,
            proc_manager=pm, cancel_event=cancel_event,
            tmp_dir=tmp_dir / f"kf_{work.item_id}",
        )
        md_body = format_visual_demo_markdown(
            keyframes,
            segments,
            md_dir=raw_dir,
            subtitle_source=subtitle_source,
        )
        return deliver(
            content_type="visual_demo",
            subtitle_source=subtitle_source,
            vad_speech_ratio=vad_ratio,
            transcript_text=transcript_text,
            transcript_chars=len(transcript_text),
            segments=segments,
            keyframes=keyframes,
            ocr_status="skipped",
            ocr_chars=0,
            media_archived_path=archived_path,
            markdown_body=md_body,
        )

    # Track 2: speech_standard (default video track; >30m gets [HH:MM:SS] chapter/window anchors)
    anchored = render_anchored_transcript(
        segments,
        duration_sec=duration_sec,
        chapters=work.chapters,
        subtitle_source=subtitle_source,
    )
    md_body = f"## 语音/字幕转写稿\n\n{anchored or transcript_text}\n"
    return deliver(
        content_type="speech_standard",
        subtitle_source=subtitle_source,
        vad_speech_ratio=vad_ratio,
        transcript_text=transcript_text,
        transcript_chars=len(transcript_text),
        segments=segments,
        ocr_status="skipped",
        ocr_chars=0,
        media_archived_path=archived_path,
        markdown_body=md_body,
    )
