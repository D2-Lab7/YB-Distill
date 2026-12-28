"""Gate 2 end-to-end closed-loop integration test with local Mock OpenAI/VLM server & synthetic media."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from docx import Document

from corpus_factory.config import ConfigStore
from corpus_factory.distill import (
    OpenAICompatibleProvider,
    VisualModelRequiredError,
    build_custom_lens_markdown,
    distill_creator_batched_mode_a,
    distill_single_work_mode_a,
    generate_mode_b_prompt,
    get_lens_for_domain,
    run_incremental_fusion_mode_a,
    scan_domain_sync_status,
)
from corpus_factory.library import export_markdown_to_docx_bytes, write_raw_markdown_and_index
from corpus_factory.media import process_work_four_tracks
from corpus_factory.models import ChapterMarker, SubtitleSegment, WorkMetadata
from corpus_factory.paths import build_runtime_paths
from fixtures_media import (
    make_synthetic_carousel_images,
    make_synthetic_demo_video,
    make_synthetic_long_video,
    make_synthetic_silent_multistate_video,
)


class _MockLLMServer:
    """Local OpenAI-compatible HTTP server recording payloads & injecting a single simulated HTTP 429."""

    def __init__(self, *, fail_once_on_call: int | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_once_on_call = fail_once_on_call
        self._failed_once = False
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                parent.calls.append(body)
                call_idx = len(parent.calls)

                if parent.fail_once_on_call and not parent._failed_once and call_idx == parent.fail_once_on_call:
                    parent._failed_once = True
                    self.send_response(429)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "rate_limited"}).encode("utf-8"))
                    return

                has_image = False
                for msg in body.get("messages") or []:
                    if isinstance(msg.get("content"), list):
                        has_image = any(p.get("type") == "image_url" for p in msg["content"])

                if has_image:
                    reply = (
                        "## 1. 布局与信息层级\n顶部导航清晰，弹窗置于主视觉中心。\n\n"
                        "## 2. 核心组件与状态语义\n蓝色主按钮与黄色警示条区分明确。\n\n"
                        "## 3. 操作路径与交互步数\n2 步完成触发与确认。\n\n"
                        "## 4. 可借鉴亮点与反人类槽点\n高亮角标直观，但小屏需注意留白。"
                    )
                else:
                    reply = "### 核心结论\n- 已按 SOP v3 完成结构化提纯（来源可溯源）。"

                resp = {
                    "choices": [{"message": {"role": "assistant", "content": reply}}],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 60},
                }
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(resp).encode("utf-8"))

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_MockLLMServer":
        self.thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_e2e_full_four_track_mode_a_b_and_docx_pipeline(tmp_path: Path) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    cfg_store = ConfigStore(paths)
    lib_dir = cfg_store.get_corpus_library_dir()
    arch_dir = cfg_store.get_media_archive_dir()

    # 1. Create domain + custom _domain_lens.md
    dom = cfg_store.add_domain(slug="ui_lab", label="交互实验室", lens_id="tutorial_skills")
    domain_dir = lib_dir / dom["slug"]
    lens_md = build_custom_lens_markdown("拆解界面弹窗、状态切换与信息层级", domain_label=dom["label"])
    (domain_dir / "_domain_lens.md").write_text(lens_md, encoding="utf-8")
    lens = get_lens_for_domain(domain_dir, dom["lens_id"])
    assert lens.lens_id == "custom:ui_lab"

    # 2. Synthesize 4 real media fixtures
    fixtures_dir = tmp_path / "fixtures"
    fixtures_dir.mkdir()
    demo_mp4 = make_synthetic_demo_video(fixtures_dir / "demo_sub.mp4", duration_sec=6, popup_at_sec=3.0)
    silent_mp4 = make_synthetic_silent_multistate_video(fixtures_dir / "silent.mp4", duration_sec=5)
    carousel_imgs = make_synthetic_carousel_images(fixtures_dir / "carousel", count=3)
    long_mp4 = make_synthetic_long_video(fixtures_dir / "long_31m.mp4", duration_sec=1860)

    # 3. Four-track ingestion assertions
    # 3a. visual_demo: subtitle flicker ignored, popup at 3.0s captured
    w_demo = WorkMetadata(
        platform="douyin",
        item_id="demo001",
        domain="ui_lab",
        creator_slug="_singles",
        work_type="video",
        canonical_url="https://www.douyin.com/video/demo001",
        harvest_scope="single",
        duration_sec=6.0,
        subtitles=[SubtitleSegment(0.2, 2.0, "初始页面"), SubtitleSegment(3.0, 5.0, "第3秒弹窗出现")],
    )
    tr_demo = process_work_four_tracks(
        w_demo,
        raw_dir=domain_dir / "_singles" / "raw",
        keyframes_dir=domain_dir / "_singles" / "keyframes" / "demo001",
        images_dir=domain_dir / "_singles" / "images" / "demo001",
        media_archive_dir=arch_dir,
        tmp_dir=paths.tmp_dir,
        visual_demo=True,
        video_path=demo_mp4,
    )
    assert tr_demo.content_type == "visual_demo"
    assert len(tr_demo.keyframes) == 2, f"Expected 2 keyframes (no subtitle spam), got {len(tr_demo.keyframes)}"
    assert tr_demo.keyframes[1].timestamp_sec >= 3.0
    md_demo_path = write_raw_markdown_and_index(
        corpus_library_dir=lib_dir,
        work=w_demo,
        content_type=tr_demo.content_type,
        markdown_body=tr_demo.markdown_body,
        subtitle_source=tr_demo.subtitle_source,
        transcript_chars=tr_demo.transcript_chars,
        keyframe_count=len(tr_demo.keyframes),
    )

    # 3b. visual_only: silent video auto-archived and storyboard generated
    w_vo = WorkMetadata(
        platform="douyin",
        item_id="vo001",
        domain="ui_lab",
        creator_slug="_singles",
        work_type="video",
        canonical_url="https://www.douyin.com/video/vo001",
        harvest_scope="single",
        duration_sec=5.0,
    )
    tr_vo = process_work_four_tracks(
        w_vo,
        raw_dir=domain_dir / "_singles" / "raw",
        keyframes_dir=domain_dir / "_singles" / "keyframes" / "vo001",
        images_dir=domain_dir / "_singles" / "images" / "vo001",
        media_archive_dir=arch_dir,
        tmp_dir=paths.tmp_dir,
        video_path=silent_mp4,
    )
    assert tr_vo.content_type == "visual_only"
    assert tr_vo.media_archived_path is not None and tr_vo.media_archived_path.is_file()
    assert len(tr_vo.keyframes) >= 2

    # 3c. image_carousel: skips audio/video
    w_img = WorkMetadata(
        platform="douyin",
        item_id="img001",
        domain="ui_lab",
        creator_slug="_singles",
        work_type="image",
        canonical_url="https://www.douyin.com/note/img001",
        harvest_scope="single",
    )
    tr_img = process_work_four_tracks(
        w_img,
        raw_dir=domain_dir / "_singles" / "raw",
        keyframes_dir=domain_dir / "_singles" / "keyframes" / "img001",
        images_dir=domain_dir / "_singles" / "images" / "img001",
        media_archive_dir=arch_dir,
        tmp_dir=paths.tmp_dir,
        image_paths=carousel_imgs,
        ocr_fn=lambda p: f"OCR-{p.stem}",
    )
    assert tr_img.content_type == "image_carousel"
    assert tr_img.skipped_audio_video is True

    # 3d. >30m YouTube video with subtitle direct & [HH:MM:SS] anchors
    w_long = WorkMetadata(
        platform="youtube",
        item_id="yt_long_31m",
        domain="ui_lab",
        creator_slug="creator_a",
        work_type="video",
        canonical_url="https://www.youtube.com/watch?v=yt_long_31m",
        duration_sec=1860.0,
        chapters=[ChapterMarker(0.0, "Overview"), ChapterMarker(900.0, "Architecture")],
        subtitles=[
            SubtitleSegment(5.0, 15.0, "Intro segment"),
            SubtitleSegment(910.0, 930.0, "Architecture segment"),
        ],
    )
    tr_long = process_work_four_tracks(
        w_long,
        raw_dir=domain_dir / "creator_a" / "raw",
        keyframes_dir=domain_dir / "creator_a" / "keyframes" / "yt_long_31m",
        images_dir=domain_dir / "creator_a" / "images" / "yt_long_31m",
        media_archive_dir=arch_dir,
        tmp_dir=paths.tmp_dir,
        video_path=long_mp4,
    )
    assert tr_long.subtitle_source == "subtitle_direct"
    assert "### [00:15:00] Architecture" in tr_long.markdown_body

    # 4. Mock LLM Server tests: Fail-Loud without VLM -> Yellow warning -> Contact sheet with VLM -> 429 checkpoint resume
    with _MockLLMServer(fail_once_on_call=3) as mock_srv:
        # 4a. No VLM: visual_only MUST Fail-Loud; visual_demo gets yellow warning
        no_vlm_provider = OpenAICompatibleProvider(
            {"llm": {"base_url": mock_srv.base_url, "model": "mock-text", "max_cost_per_run_usd": 5.0}, "vlm": {"enabled": False}}
        )
        with pytest.raises(VisualModelRequiredError):
            distill_single_work_mode_a(
                provider=no_vlm_provider,
                lens=lens,
                content_type="visual_only",
                perspective_id="ui_ux_structure",
                source_markdown=tr_vo.markdown_body,
            )
        demo_no_vlm = distill_single_work_mode_a(
            provider=no_vlm_provider,
            lens=lens,
            content_type="visual_demo",
            perspective_id="ui_ux_structure",
            source_markdown=tr_demo.markdown_body,
        )
        assert demo_no_vlm["yellow_warning"] is True
        assert "未配置视觉模型，未读取画面" in demo_no_vlm["markdown"]

        # 4b. With VLM: sends 2x2 contact sheet and outputs 4 UI/UX sections
        vlm_provider = OpenAICompatibleProvider(
            {
                "llm": {"base_url": mock_srv.base_url, "model": "mock-text", "max_cost_per_run_usd": 5.0},
                "vlm": {"enabled": True, "base_url": mock_srv.base_url, "model": "mock-vlm"},
            }
        )
        vo_vlm = distill_single_work_mode_a(
            provider=vlm_provider,
            lens=lens,
            content_type="visual_only",
            perspective_id="ui_ux_structure",
            source_markdown=tr_vo.markdown_body,
            keyframes=tr_vo.keyframes,
            contact_sheet_dir=paths.tmp_dir / "sheets_vo",
        )
        assert vo_vlm["used_vision"] is True
        assert len(vo_vlm["contact_sheets"]) == 1
        assert "## 1. 布局与信息层级" in vo_vlm["markdown"]

        # 4c. Batched Mode A with simulated HTTP 429 on call #3 -> checkpoint resume skips batch 1!
        batch_items = [
            {"item_id": "b1", "publish_date": "20260701", "title": "t1", "text": "one"},
            {"item_id": "b2", "publish_date": "20260702", "title": "t2", "text": "two"},
        ]
        # Next call (#3) hits 429 on first batch -> wait, set up fresh failure on batch 2 instead
        mock_srv.fail_once_on_call = len(mock_srv.calls) + 2
        mock_srv._failed_once = False
        with pytest.raises(RuntimeError, match="429"):
            distill_creator_batched_mode_a(
                job_id="job_ckpt_1",
                creator_slug="creator_a",
                domain_dir=domain_dir,
                lens=lens,
                provider=vlm_provider,
                items=batch_items,
                checkpoints_dir=paths.checkpoints_dir,
                batch_size=1,
            )
        calls_before_resume = len(mock_srv.calls)
        resumed = distill_creator_batched_mode_a(
            job_id="job_ckpt_1",
            creator_slug="creator_a",
            domain_dir=domain_dir,
            lens=lens,
            provider=vlm_provider,
            items=batch_items,
            checkpoints_dir=paths.checkpoints_dir,
            batch_size=1,
        )
        assert resumed["resumed_batches"] == 1
        assert resumed["executed_batches"] == 1
        assert len(mock_srv.calls) == calls_before_resume + 1

        # 4d. Incremental fusion advances _fusion_state.yaml
        fused = run_incremental_fusion_mode_a(domain_dir=domain_dir, lens=lens, provider=vlm_provider)
        assert fused["fused"] is True
        assert (domain_dir / "_summary" / "_fusion_state.yaml").is_file()

    # 5. Mode B prompt + sync light status
    b_prompt = generate_mode_b_prompt(domain_dir=domain_dir, media_archive_dir=arch_dir, lens=lens)
    assert str(domain_dir) in b_prompt
    sync = scan_domain_sync_status(domain_dir)
    assert sync["counts"]["fused"] == 1

    # 6. Export .docx with embedded responsive images & verify with python-docx
    rel_demo_md = md_demo_path.relative_to(lib_dir).as_posix()
    docx_bytes, filename = export_markdown_to_docx_bytes(corpus_library_dir=lib_dir, rel_md_path=rel_demo_md)
    assert filename.endswith(".docx")
    docx_path = tmp_path / filename
    docx_path.write_bytes(docx_bytes)
    doc = Document(str(docx_path))
    assert len(doc.paragraphs) > 0
    assert len(doc.inline_shapes) > 0
