"""Gate 1 unit tests: Douyin/YouTube adapters, stop tracker, canonical_url, and redownload."""

from __future__ import annotations

from pathlib import Path

import pytest

from corpus_factory.adapters import (
    IncrementalStopTracker,
    TikTokAdapter,
    XiaohongshuAdapter,
    build_adapter_registry,
    detect_platform_adapter,
    filter_works_by_range,
)
from corpus_factory.adapters.douyin import (
    DouyinAdapter,
    build_douyin_direct_client,
    build_fallback_stream_groups,
    extract_douyin_item_id,
    extract_layered_video_urls,
    parse_aweme_item,
    parse_douyin_targets,
)
from corpus_factory.adapters.youtube import (
    YouTubeAdapter,
    build_long_video_anchors,
    clean_overlapping_subtitles,
    extract_youtube_video_id,
    parse_youtube_target,
    render_anchored_transcript,
)
from corpus_factory.db import StateDB
from corpus_factory.models import ChapterMarker, SubtitleSegment, WorkMetadata
from corpus_factory.paths import build_runtime_paths
from corpus_factory.web import create_app
from fastapi.testclient import TestClient


def _make_work(item_id: str, publish_date: str, *, is_top: bool = False) -> WorkMetadata:
    return WorkMetadata(
        platform="douyin",
        item_id=item_id,
        domain="demo",
        creator_slug="alice",
        work_type="video",
        canonical_url=f"https://www.douyin.com/video/{item_id}",
        publish_date=publish_date,
        is_top=is_top,
    )


def test_douyin_parse_video_and_note_share_text() -> None:
    text = "快看 https://www.douyin.com/video/7400000000000000001 和图文 https://www.douyin.com/note/7400000000000000002"
    targets = parse_douyin_targets(text)
    assert len(targets) == 2
    assert targets[0].canonical_url == "https://www.douyin.com/video/7400000000000000001"
    assert targets[1].work_type_hint == "image"
    assert targets[1].canonical_url == "https://www.douyin.com/note/7400000000000000002"


def test_douyin_parse_modal_id_dedup() -> None:
    raw = "https://www.douyin.com/user/abc?modal_id=7412345678901234567 https://www.douyin.com/video/7412345678901234567"
    targets = parse_douyin_targets(raw)
    assert len(targets) == 1
    assert targets[0].item_id == "7412345678901234567"


def test_douyin_parse_short_link_adds_trailing_slash() -> None:
    targets = parse_douyin_targets("复制此链接打开 https://v.douyin.com/iAbCdEf")
    assert targets[0].raw_url.endswith("/")
    assert targets[0].platform == "douyin"


def test_douyin_parse_user_profile_target() -> None:
    targets = parse_douyin_targets("https://www.douyin.com/user/MS4wLjABAAAAxyz123")
    assert targets[0].target_kind == "creator"
    assert "MS4wLjABAAAAxyz123" in targets[0].canonical_url


def test_douyin_extract_item_id_variants() -> None:
    assert extract_douyin_item_id("https://www.douyin.com/share/video/123456789012") == "123456789012"
    assert extract_douyin_item_id("https://www.douyin.com/note/987654321098") == "987654321098"
    assert extract_douyin_item_id("https://www.douyin.com/?item_ids=556677889900") == "556677889900"
    assert extract_douyin_item_id("https://example.com/no-id") == ""


def test_douyin_layered_urls_and_fallback_groups() -> None:
    video_obj = {
        "bit_rate": [
            {"bit_rate": 500_000, "play_addr": {"width": 540, "height": 960, "url_list": ["https://cdn1.example/low.mp4"]}},
            {"bit_rate": 1_200_000, "play_addr": {"width": 720, "height": 1280, "url_list": ["https://cdn2.example/hd.mp4"]}},
            {"bit_rate": 2_400_000, "play_addr": {"width": 1080, "height": 1920, "url_list": ["https://cdn3.example/fhd.mp4"]}},
        ]
    }
    layered = extract_layered_video_urls(video_obj)
    assert layered["low_br"][0] == "https://cdn1.example/low.mp4"
    assert layered["clear_720p"][0] == "https://cdn2.example/hd.mp4"
    w = _make_work("10000000001", "20260101")
    w.video_urls = layered
    w.video_url = layered["low_br"][0]
    groups = build_fallback_stream_groups(w, prefer_clear_720p=False, max_switches=2)
    assert len(groups) == 3
    assert groups[0][0] != groups[1][0]


def test_douyin_parse_aweme_item_image_post() -> None:
    item = {
        "aweme_id": "7499999999999999999",
        "aweme_type": 68,
        "create_time": 1700000000,
        "desc": "图文评测",
        "is_top": 1,
        "images": [{"url_list": ["https://img.example/1.jpg"]}],
        "statistics": {"digg_count": 10, "collect_count": 5},
    }
    w = parse_aweme_item(item, creator_slug="c1", domain="product_review")
    assert w is not None
    assert w.work_type == "image"
    assert w.is_top is True
    assert w.canonical_url == "https://www.douyin.com/note/7499999999999999999"


def test_douyin_direct_client_disables_trust_env() -> None:
    client = build_douyin_direct_client()
    try:
        assert client._trust_env is False
    finally:
        client.close()


def test_tracker_preserves_pinned_and_stops_after_5_old_non_top() -> None:
    tracker = IncrementalStopTracker(since_date="2026-06-01", date_stop_consecutive=5)
    assert tracker.observe(_make_work("top1", "20240101", is_top=True), already_completed=False) is False
    assert tracker.kept_top_count == 1
    assert "top1" in tracker.eligible_ids
    for i in range(4):
        assert tracker.observe(_make_work(f"old{i}", "20260501"), already_completed=False) is False
    assert tracker.observe(_make_work("old4", "20260501"), already_completed=False) is True
    assert tracker.stop_reason == "date_cutoff"


def test_tracker_out_of_order_resets_date_streak() -> None:
    tracker = IncrementalStopTracker(since_date="2026-06-01", date_stop_consecutive=5)
    for i in range(4):
        tracker.observe(_make_work(f"old{i}", "20260401"), already_completed=False)
    tracker.observe(_make_work("new1", "20260701"), already_completed=False)
    assert tracker.consecutive_too_old == 0
    assert tracker.stopped_early is False


def test_tracker_max_items_cap_keeps_pinned_first() -> None:
    works = [
        _make_work("t1", "20230101", is_top=True),
        _make_work("n1", "20260801"),
        _make_work("n2", "20260701"),
        _make_work("n3", "20260601"),
    ]
    filtered = filter_works_by_range(works, since_date_yyyymmdd="20260501", max_items=2)
    assert [w.item_id for w in filtered] == ["t1", "n1"]


def test_tracker_force_full_rescan_ignores_completed_stop() -> None:
    tracker = IncrementalStopTracker(threshold=2, force_full_rescan=True)
    for i in range(5):
        assert tracker.observe(_make_work(f"done{i}", "20260801"), already_completed=True) is False
    assert tracker.stopped_early is False
    assert tracker.skipped_completed == 5


def test_tracker_rejects_invalid_since_date() -> None:
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        IncrementalStopTracker(since_date="2026/06/01")


def test_youtube_parse_all_url_forms() -> None:
    assert extract_youtube_video_id("https://youtu.be/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert parse_youtube_target("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=12s").canonical_url == (
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    )
    assert parse_youtube_target("https://www.youtube.com/shorts/abcDEF12345").canonical_url == (
        "https://www.youtube.com/shorts/abcDEF12345"
    )
    assert parse_youtube_target("https://www.youtube.com/@demo_channel").target_kind == "creator"
    assert parse_youtube_target("https://www.youtube.com/playlist?list=PL123456").target_kind == "playlist"


def test_youtube_clean_overlapping_vtt_subtitles() -> None:
    raw_vtt = """WEBVTT

00:00:01.000 --> 00:00:03.000
Hello world

00:00:02.500 --> 00:00:05.000
Hello world welcome to the demo

00:00:05.000 --> 00:00:07.000
welcome to the demo next sentence
"""
    segs = clean_overlapping_subtitles(raw_vtt)
    assert len(segs) == 2
    assert "welcome to the demo" in segs[0].text
    assert segs[1].text == "next sentence"


def test_youtube_long_video_anchors_chapters_and_windows() -> None:
    # > 30m with no chapters -> fixed 5m windows
    anchors = build_long_video_anchors(1900.0, None)
    assert len(anchors) >= 7
    assert anchors[1].start_sec == 300.0

    # With native chapters
    ch = [ChapterMarker(0.0, "Intro"), ChapterMarker(620.0, "Deep Dive")]
    segs = [SubtitleSegment(10.0, 20.0, "Opening"), SubtitleSegment(630.0, 650.0, "Analysis")]
    rendered = render_anchored_transcript(segs, duration_sec=1900.0, chapters=ch, subtitle_source="subtitle_direct")
    assert "字幕直通" in rendered
    assert "### [00:00:00] Intro" in rendered
    assert "### [00:10:20] Deep Dive" in rendered


def test_youtube_proxy_and_cookies_args(tmp_path: Path) -> None:
    ck = tmp_path / "cookies.txt"
    ck.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    yt = YouTubeAdapter(proxy_url="http://127.0.0.1:7897", cookies_path=ck)
    args = yt.build_ytdlp_base_args()
    assert "--proxy" in args and "http://127.0.0.1:7897" in args
    assert "--cookies" in args and str(ck) in args
    assert yt.check_auth().status == "logged_in"


def test_adapter_registry_and_reserved_slots(tmp_path: Path) -> None:
    reg = build_adapter_registry(douyin_profile_dir=tmp_path / "dy")
    assert set(reg.keys()) == {"douyin", "youtube", "xiaohongshu", "tiktok"}
    assert isinstance(detect_platform_adapter("https://www.xiaohongshu.com/explore/abc", reg), XiaohongshuAdapter)
    assert isinstance(detect_platform_adapter("https://www.tiktok.com/@u/video/1", reg), TikTokAdapter)
    assert reg["xiaohongshu"].implemented is False
    assert reg["tiktok"].implemented is False


def test_state_db_requires_canonical_url_and_persists(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.db")
    bad = WorkMetadata(platform="douyin", item_id="1", domain="d", creator_slug="c", work_type="video", canonical_url="")
    with pytest.raises(ValueError, match="canonical_url"):
        db.upsert_work(bad)

    good = _make_work("7411111111111111111", "20260901")
    db.upsert_work(good, status="completed")
    fetched = db.get_by_item_id("7411111111111111111")
    assert fetched is not None
    assert fetched["canonical_url"] == "https://www.douyin.com/video/7411111111111111111"


def test_redownload_media_api_uses_canonical_url_resolver(tmp_path: Path) -> None:
    from fixtures_media import make_synthetic_demo_video

    sample_mp4 = tmp_path / "fresh.mp4"
    make_synthetic_demo_video(sample_mp4, duration_sec=2, popup_at_sec=1.0)
    seen_urls: list[str] = []

    def fake_resolver(canonical_url: str) -> WorkMetadata:
        seen_urls.append(canonical_url)
        return WorkMetadata(
            platform="douyin",
            item_id="7422222222222222222",
            domain="tutorial_skills",
            creator_slug="_singles",
            work_type="video",
            canonical_url=canonical_url,
            video_url=str(sample_mp4),
            title="补下测试",
        )

    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    app = create_app(runtime_paths=paths, redownload_resolver=fake_resolver)
    app.state.db.upsert_work(
        WorkMetadata(
            platform="douyin",
            item_id="7422222222222222222",
            domain="tutorial_skills",
            creator_slug="_singles",
            work_type="video",
            canonical_url="https://www.douyin.com/video/7422222222222222222",
            title="补下测试",
            harvest_scope="single",
        ),
        status="completed",
    )
    client = TestClient(app)
    resp = client.post(
        "/api/items/7422222222222222222/redownload_media",
        headers={"Host": "127.0.0.1:18765"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert seen_urls == ["https://www.douyin.com/video/7422222222222222222"]
    archived = app.state.config_store.get_media_archive_dir() / data["media_archive_rel_path"]
    assert archived.is_file()
