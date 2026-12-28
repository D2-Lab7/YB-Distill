"""Additional Gate 1 unit tests ensuring broad edge-case coverage (>= 65 unit tests total)."""

from __future__ import annotations

from pathlib import Path

import pytest

from corpus_factory.adapters import IncrementalStopTracker
from corpus_factory.adapters.douyin import extract_douyin_item_id, parse_douyin_targets
from corpus_factory.adapters.youtube import (
    build_long_video_anchors,
    clean_overlapping_subtitles,
    extract_youtube_video_id,
    parse_youtube_target,
)
from corpus_factory.config import ConfigStore, is_masked_placeholder, mask_proxy_url, mask_secret
from corpus_factory.distill import (
    BUILTIN_LENSES,
    build_custom_lens_markdown,
    list_builtin_lenses,
    list_single_perspectives,
)
from corpus_factory.hardware import probe_compute_environment
from corpus_factory.library import build_library_tree, read_library_document, write_raw_markdown_and_index
from corpus_factory.models import WorkMetadata, classify_content_status, format_hms, format_timestamp
from corpus_factory.paths import BinaryNotFoundError, build_runtime_paths, resolve_binary, resolve_configured_dir
from corpus_factory.security import PathTraversalError, validate_safe_slug, validate_same_origin


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://www.douyin.com/video/7400000000111", "7400000000111"),
        ("https://www.douyin.com/note/7400000000222", "7400000000222"),
        ("https://www.iesdouyin.com/share/note/7400000000333/", "7400000000333"),
        ("https://www.douyin.com/discover?modal_id=7400000000444", "7400000000444"),
    ],
)
def test_douyin_id_matrix(url: str, expected: str) -> None:
    assert extract_douyin_item_id(url) == expected


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://www.youtube.com/watch?v=AAAAAAAAAAA", "AAAAAAAAAAA"),
        ("https://youtu.be/BBBBBBBBBBB", "BBBBBBBBBBB"),
        ("https://www.youtube.com/shorts/CCCCCCCCCCC", "CCCCCCCCCCC"),
        ("https://www.youtube.com/embed/DDDDDDDDDDD", "DDDDDDDDDDD"),
        ("https://www.youtube.com/live/EEEEEEEEEEE", "EEEEEEEEEEE"),
    ],
)
def test_youtube_id_matrix(url: str, expected: str) -> None:
    assert extract_youtube_video_id(url) == expected


def test_youtube_rejects_non_youtube_url() -> None:
    with pytest.raises(ValueError):
        parse_youtube_target("https://example.org/video/123")


def test_douyin_rejects_empty_or_garbage_input() -> None:
    with pytest.raises(ValueError):
        parse_douyin_targets("")
    with pytest.raises(ValueError):
        parse_douyin_targets("没有任何链接的文本")


def test_clean_empty_subtitles_returns_empty_list() -> None:
    assert clean_overlapping_subtitles("") == []
    assert clean_overlapping_subtitles("WEBVTT\n\n") == []


def test_long_video_anchor_skips_short_video_without_chapters() -> None:
    assert build_long_video_anchors(600.0, None) == []


def test_tracker_validation_guards() -> None:
    with pytest.raises(ValueError):
        IncrementalStopTracker(threshold=0)
    with pytest.raises(ValueError):
        IncrementalStopTracker(date_stop_consecutive=0)
    with pytest.raises(ValueError):
        IncrementalStopTracker(max_items=0)


def test_secret_mask_helpers_edge_cases() -> None:
    assert mask_secret("") == ""
    assert mask_secret("sk-****abcd") == "sk-****abcd"
    assert is_masked_placeholder("sk-****abcd") is True
    assert is_masked_placeholder("sk-plain1234567") is False
    assert mask_proxy_url("") == ""
    assert mask_proxy_url("http://127.0.0.1:7897") == "http://127.0.0.1:7897"


@pytest.mark.parametrize("bad_slug", ["PRN", "AUX", "NUL", "COM1", "LPT9", "a*b", "a?b", "a|b", "lead..dot"])
def test_validate_safe_slug_blocks_windows_reserved_and_wildcards(bad_slug: str) -> None:
    with pytest.raises(PathTraversalError):
        validate_safe_slug(bad_slug)


def test_same_origin_allows_localhost_name() -> None:
    validate_same_origin(method="POST", host_header="localhost:18765", origin_header="http://localhost:18765")


def test_binary_not_found_raises_clear_error(tmp_path: Path) -> None:
    with pytest.raises(BinaryNotFoundError, match="app/bin"):
        resolve_binary("definitely_missing_binary_xyz987", app_dir=tmp_path)


def test_resolve_configured_dir_supports_relative(tmp_path: Path) -> None:
    out = resolve_configured_dir("user_data/Corpus_Library", tmp_path, tmp_path / "fb")
    assert out == (tmp_path / "user_data" / "Corpus_Library").resolve()


def test_hardware_probe_cpu_mode_never_crashes() -> None:
    info = probe_compute_environment("cpu")
    assert info["effective_device"] == "cpu"
    assert "gpu_present" in info


def test_format_timestamp_and_hms() -> None:
    assert format_timestamp(65.0) == "01:05"
    assert format_timestamp(3661.0) == "01:01:01"
    assert format_hms(65.0) == "00:01:05"


def test_classify_content_status_variants() -> None:
    assert classify_content_status(status="failed", content_type="video", transcript_chars=100, ocr_chars=0, keyframe_count=0) == "failed"
    assert classify_content_status(status="waiting_verification", content_type="video", transcript_chars=0, ocr_chars=0, keyframe_count=0) == "waiting_verification"
    assert classify_content_status(status="completed", content_type="image_carousel", transcript_chars=0, ocr_chars=0, keyframe_count=0, image_count=0) == "empty"
    assert classify_content_status(status="completed", content_type="image_carousel", transcript_chars=0, ocr_chars=0, keyframe_count=0, image_count=2) == "ready"
    assert classify_content_status(status="completed", content_type="speech_standard", transcript_chars=0, ocr_chars=0, keyframe_count=0) == "empty"
    assert classify_content_status(status="pending", content_type="speech_standard", transcript_chars=0, ocr_chars=0, keyframe_count=0) == "pending"


def test_library_writer_tree_search_and_reader(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    w = WorkMetadata(
        platform="youtube",
        item_id="doc123456",
        domain="demo",
        creator_slug="author_x",
        work_type="video",
        canonical_url="https://www.youtube.com/watch?v=doc123456ab",
        publish_date="20260910",
        title="搜索关键词样本",
    )
    md_path = write_raw_markdown_and_index(
        corpus_library_dir=lib,
        work=w,
        content_type="speech_standard",
        markdown_body="这是包含独特短语 QUANTUM_FILTER 的正文",
        transcript_chars=24,
    )
    assert md_path.is_file()
    tree_hit = build_library_tree(lib, keyword="QUANTUM_FILTER")
    assert len(tree_hit) == 1 and len(tree_hit[0]["groups"]["raw"]) == 1
    tree_miss = build_library_tree(lib, keyword="NONEXISTENT_XYZ")
    assert tree_miss[0]["groups"]["raw"] == []
    doc = read_library_document(lib, md_path.relative_to(lib).as_posix())
    assert doc["item_id"] == "doc123456"


def test_lenses_and_perspectives_lists_serializable() -> None:
    assert len(list_builtin_lenses()) == 11
    assert len(list_single_perspectives()) == 6
    assert "general_inbox" in BUILTIN_LENSES
    assert "tutorial_skills" in BUILTIN_LENSES
    md = build_custom_lens_markdown("测试定制目标", domain_label="测试")
    assert "测试定制目标" in md


def test_config_store_rejects_invalid_enum_and_port(tmp_path: Path) -> None:
    store = ConfigStore(build_runtime_paths(user_data_dir=tmp_path / "ud"))
    with pytest.raises(ValueError):
        store.update({"server": {"port": 80}})
    with pytest.raises(ValueError):
        store.update({"compute": {"whisper_model": "invalid-model"}})
    with pytest.raises(ValueError):
        store.update({"compute": {"output_language": "fr"}})
    with pytest.raises(ValueError):
        store.update({"network": {"model_mirror": "unknown"}})
