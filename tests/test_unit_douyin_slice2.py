"""Slice 2 unit & integration regressions: Douyin discovery/failover, real resume scheduler, and batched distill UI API."""

from __future__ import annotations

import io
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from corpus_factory.adapters import IncrementalStopTracker, filter_works_by_range
from corpus_factory.adapters.douyin import (
    DouyinAdapter,
    VerificationRequiredError,
    extract_sec_uid_from_url,
    parse_post_response,
)
from corpus_factory.distill.llm_provider import CostEstimate, CostLimitExceededError, LLMResponse
from corpus_factory.models import WorkMetadata
from corpus_factory.paths import build_runtime_paths
from corpus_factory.web import create_app


def _make_jpeg_bytes(color: tuple[int, int, int] = (29, 116, 216)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, format="JPEG")
    return buf.getvalue()


def _make_fake_mp4_bytes(size: int = 2048) -> bytes:
    header = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
    return header + (b"\x00" * max(0, size - len(header)))


def _aweme(aid: str, ts: int, *, is_top: bool = False, is_image: bool = False, video_urls: list[str] | None = None) -> dict:
    base: dict = {
        "aweme_id": aid,
        "create_time": ts,
        "desc": f"作品 {aid}",
        "is_top": 1 if is_top else 0,
        "statistics": {"digg_count": 10},
        "author": {"nickname": "测试博主"},
    }
    if is_image:
        base["aweme_type"] = 68
        base["images"] = [{"url_list": ["https://img.example.test/1.jpg"]}]
    else:
        urls = video_urls or [f"https://cdn1.example.test/{aid}.mp4"]
        base["video"] = {
            "duration": 5000,
            "bit_rate": [{"bit_rate": 500000, "play_addr": {"width": 720, "height": 1280, "url_list": urls}}],
        }
    return base


class _FakeDouyinTransport:
    def __init__(self, pages: list[dict], *, resolved_map: dict[str, WorkMetadata] | None = None) -> None:
        self._pages = list(pages)
        self._resolved = dict(resolved_map or {})
        self.call_count = 0

    def fetch_creator_pages(self, creator_url: str, *, domain: str, creator_slug: str):
        self.call_count += 1
        for p in self._pages:
            yield p

    def resolve_single(self, canonical_url: str, *, domain: str, creator_slug: str) -> WorkMetadata:
        item = self._resolved.get(canonical_url)
        if isinstance(item, Exception):
            raise item
        if item is None:
            raise VerificationRequiredError("未登录或触发滑块验证码。")
        return item


def test_extract_sec_uid_and_parse_post_response() -> None:
    assert extract_sec_uid_from_url("https://www.douyin.com/user/MS4wLjABAAAA_demo_123?tab=post") == "MS4wLjABAAAA_demo_123"
    works, has_more, code = parse_post_response(
        {"status_code": 0, "has_more": 1, "aweme_list": [_aweme("7500000000000000001", 1767225600)]},
        creator_slug="demo_creator",
        domain="tech_demo",
    )
    assert code == 0 and has_more is True and len(works) == 1
    assert works[0].canonical_url == "https://www.douyin.com/video/7500000000000000001"


def test_douyin_discover_since_date_pinned_max_items_and_force_rescan(tmp_path: Path) -> None:
    # 2026-06-01 ~= 1780272000; 2026-04-01 ~= 1775001600; 2024-01-01 ~= 1704067200
    page1 = {
        "status_code": 0,
        "has_more": 1,
        "aweme_list": [
            _aweme("900000000001", 1704067200, is_top=True),
            _aweme("900000000002", 1782000000),  # 2026-06-21
            _aweme("900000000003", 1781000000),  # 2026-06-09
        ],
    }
    page2 = {
        "status_code": 0,
        "has_more": 0,
        "aweme_list": [
            _aweme("900000000004", 1775001600),
            _aweme("900000000005", 1774915200),
            _aweme("900000000006", 1774828800),
            _aweme("900000000007", 1774742400),
            _aweme("900000000008", 1774656000),
            _aweme("900000000009", 1774569600),
        ],
    }
    adapter = DouyinAdapter(tmp_path / "prof", transport=_FakeDouyinTransport([page1, page2]))
    tracker = IncrementalStopTracker(since_date="2026-06-01", date_stop_consecutive=5)
    disc = adapter.discover_works(
        "https://www.douyin.com/user/MS4wLjAB_TEST",
        domain="demo",
        creator_slug="alice",
        tracker=tracker,
        is_completed_fn=lambda _: False,
    )
    assert disc.stopped_early is True
    assert disc.stop_reason == "date_cutoff"
    assert [w.item_id for w in disc.works] == ["900000000001", "900000000002", "900000000003"]

    # Force rescan skips already-completed head works without burning max_items quota
    tracker_force = IncrementalStopTracker(threshold=1, force_full_rescan=True, max_items=2)
    disc2 = adapter.discover_works(
        "https://www.douyin.com/user/MS4wLjAB_TEST",
        domain="demo",
        creator_slug="alice",
        tracker=tracker_force,
        is_completed_fn=lambda iid: iid in {"900000000001", "900000000002"},
    )
    assert disc2.stop_reason == "max_items"
    assert [w.item_id for w in disc2.works] == ["900000000003", "900000000004"]


def test_douyin_multi_cdn_failover_and_image_download(tmp_path: Path) -> None:
    seen_hosts: list[str] = []
    mp4_bytes = _make_fake_mp4_bytes()
    jpg_bytes = _make_jpeg_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host)
        if request.url.host == "cdn1.example.test":
            return httpx.Response(503, content=b"unavailable")
        if request.url.host == "cdn2.example.test":
            return httpx.Response(200, headers={"content-type": "video/mp4", "content-length": str(len(mp4_bytes))}, content=mp4_bytes)
        if request.url.host == "img.example.test":
            return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=jpg_bytes)
        return httpx.Response(404)

    adapter = DouyinAdapter(tmp_path / "prof", http_transport=httpx.MockTransport(handler))
    vwork = WorkMetadata(
        platform="douyin",
        item_id="760000000001",
        domain="demo",
        creator_slug="c1",
        work_type="video",
        canonical_url="https://www.douyin.com/video/760000000001",
        video_url="https://cdn1.example.test/v.mp4",
        video_urls={
            "low_br": ["https://cdn1.example.test/v.mp4", "https://cdn2.example.test/v.mp4"],
            "clear_720p": ["https://cdn2.example.test/v.mp4"],
            "all": ["https://cdn1.example.test/v.mp4", "https://cdn2.example.test/v.mp4"],
        },
    )
    out_mp4 = adapter.download_media(vwork, tmp_path / "dl")
    assert out_mp4.is_file() and out_mp4.read_bytes() == mp4_bytes
    assert seen_hosts[:2] == ["cdn1.example.test", "cdn2.example.test"]

    iwork = WorkMetadata(
        platform="douyin",
        item_id="760000000002",
        domain="demo",
        creator_slug="c1",
        work_type="image",
        canonical_url="https://www.douyin.com/note/760000000002",
        image_urls=["https://img.example.test/1.jpg"],
    )
    imgs = adapter.download_images(iwork, tmp_path / "imgs")
    assert len(imgs) == 1 and imgs[0].is_file()


def test_douyin_html_intercept_raises_verification_error(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html"}, content=b"<!doctype html><html>captcha</html>")

    adapter = DouyinAdapter(tmp_path / "prof", http_transport=httpx.MockTransport(handler))
    vwork = WorkMetadata(
        platform="douyin",
        item_id="760000000003",
        domain="demo",
        creator_slug="c1",
        work_type="video",
        canonical_url="https://www.douyin.com/video/760000000003",
        video_url="https://cdn1.example.test/v.mp4",
    )
    with pytest.raises(VerificationRequiredError):
        adapter.download_media(vwork, tmp_path / "dl")


def test_suspend_and_real_resume_creator_harvest_image_carousel(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CF_NO_OS_OPEN", "1")
    jpg_bytes = _make_jpeg_bytes((240, 200, 120))
    phase = {"captcha": True}

    class _ToggleTransport:
        def fetch_creator_pages(self, creator_url: str, *, domain: str, creator_slug: str):
            yield {"status_code": 0, "has_more": 1, "aweme_list": [_aweme("770000000001", 1782000000, is_image=True)]}
            if phase["captcha"]:
                yield {"captcha": True, "reason": "触发测试滑块验证"}
            else:
                yield {"status_code": 0, "has_more": 0, "aweme_list": [_aweme("770000000002", 1782086400, is_image=True)]}

    def http_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=jpg_bytes)

    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    app = create_app(
        runtime_paths=paths,
        douyin_transport=_ToggleTransport(),
        douyin_http_transport=httpx.MockTransport(http_handler),
    )
    client = TestClient(app)
    hdr = {"Host": "127.0.0.1:18765"}

    # First run suspends on captcha at page 2 and persists partial works + discovery_complete=False
    r1 = client.post(
        "/api/creators/harvest",
        headers=hdr,
        json={"url": "https://www.douyin.com/user/MS4wLjAB_RESUME", "domain": "tutorial_skills", "creator_slug": "cat_lab"},
    )
    assert r1.status_code == 202
    assert r1.json()["status"] == "waiting_verification"
    sus = client.get("/api/tasks/suspended").json()["suspended_task"]
    assert sus is not None and sus["task_kind"] == "creator_harvest"
    assert sus["cursor"]["discovery_complete"] is False
    assert sus["cursor"]["resume_page_index"] == 1
    assert len(sus["cursor"]["discovered_works"]) == 1

    # Complete verification and call REAL resume endpoint -> resumes page 2 and ingests BOTH works!
    phase["captcha"] = False
    r2 = client.post("/api/tasks/resume", headers=hdr)
    assert r2.status_code == 200
    body = r2.json()
    assert body["ok"] is True and body["resumed"] is True
    assert body["processed_count"] == 2
    assert client.get("/api/tasks/suspended").json()["suspended_task"] is None
    items = client.get("/api/items").json()["items"]
    got_ids = {it["item_id"] for it in items if it["content_type"] == "image_carousel"}
    assert {"770000000001", "770000000002"}.issubset(got_ids)


def test_batched_distill_mode_plan_resume_and_budget_breaker(tmp_path: Path) -> None:
    calls = {"n": 0, "fail_budget": False}

    class _FakeProvider:
        def __init__(self, cfg: dict) -> None:
            self.llm_cfg = {"model": "mock-model"}
            self.max_cost = float((cfg.get("llm") or {}).get("max_cost_per_run_usd") or 0.5)

        def supports_vision(self) -> bool:
            return False

        def estimate_tokens_and_cost(self, *, text_chars: int = 0, image_sheet_count: int = 0, output_tokens: int = 1000) -> CostEstimate:
            est_cost = round((text_chars / 4000.0) * 0.001 + (output_tokens / 1000.0) * 0.002, 6)
            return CostEstimate(
                input_tokens=max(1, text_chars // 4),
                output_tokens=output_tokens,
                image_sheet_count=image_sheet_count,
                estimated_cost_usd=est_cost,
                max_cost_usd=self.max_cost,
                exceeds_limit=est_cost > self.max_cost,
            )

        def chat_text(self, prompt: str, *, max_tokens: int = 1000, accumulated_cost_usd: float = 0.0) -> LLMResponse:
            calls["n"] += 1
            if calls["fail_budget"]:
                raise CostLimitExceededError("超出单轮预算硬上限", actual_cost_usd=0.05, incurred=True)
            return LLMResponse(content="## 核心方法\n\n稳定工程方法论正文。", used_vision=False, model="mock-model", prompt_tokens=100, completion_tokens=80, cost_usd=0.002)

    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    app = create_app(runtime_paths=paths, llm_provider_factory=_FakeProvider)
    lib_dir = app.state.config_store.get_corpus_library_dir()
    raw_dir = lib_dir / "tutorial_skills" / "demo_coder" / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    for idx in (1, 2):
        (raw_dir / f"2026070{idx}_item{idx}.md").write_text(
            f"---\nitem_id: item{idx}\npublish_date: '2026070{idx}'\ntitle: 测试作品{idx}\ncontent_status: ready\n---\n\n正文内容 {idx}\n",
            encoding="utf-8",
        )

    client = TestClient(app)
    hdr = {"Host": "127.0.0.1:18765"}

    creators = client.get("/api/distill/creators?domain=tutorial_skills").json()["creators"]
    assert len(creators) == 1 and creators[0]["creator_slug"] == "demo_coder" and creators[0]["ready_count"] == 2

    plan = client.post(
        "/api/distill/plan_batched",
        headers=hdr,
        json={"domain": "tutorial_skills", "mode": "new_creators", "batch_size": 1, "job_id": "job_demo_1"},
    ).json()
    assert plan["total_batches"] == 2 and plan["resumed_batches"] == 0

    # Budget breaker triggers HTTP 402 and locks checkpoint
    calls["fail_budget"] = True
    r_fail = client.post(
        "/api/distill/run_batched",
        headers=hdr,
        json={"domain": "tutorial_skills", "mode": "new_creators", "batch_size": 1, "job_id": "job_demo_1"},
    )
    assert r_fail.status_code == 402
    plan_locked = client.post(
        "/api/distill/plan_batched",
        headers=hdr,
        json={"domain": "tutorial_skills", "mode": "new_creators", "batch_size": 1, "job_id": "job_demo_1"},
    ).json()
    assert plan_locked["budget_exhausted"] is True

    # Fresh job_id completes all batches
    calls["fail_budget"] = False
    r_ok = client.post(
        "/api/distill/run_batched",
        headers=hdr,
        json={"domain": "tutorial_skills", "mode": "new_creators", "batch_size": 1, "job_id": "job_demo_2"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["executed_batches"] == 2

    # P3: specific_creator requires non-empty valid slug; traversal rejected with 400
    assert client.post(
        "/api/distill/plan_batched",
        headers=hdr,
        json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": ""},
    ).status_code == 400
    assert client.post(
        "/api/distill/run_batched",
        headers=hdr,
        json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "../escape"},
    ).status_code == 400


def test_batched_distill_cross_creator_accumulated_budget_guard(tmp_path: Path) -> None:
    seen_acc: list[float] = []

    class _AccProvider:
        def __init__(self, cfg: dict) -> None:
            self.llm_cfg = {"model": "mock-model"}

        def supports_vision(self) -> bool:
            return False

        def estimate_tokens_and_cost(self, *, text_chars: int = 0, image_sheet_count: int = 0, output_tokens: int = 1000) -> CostEstimate:
            return CostEstimate(input_tokens=10, output_tokens=10, image_sheet_count=0, estimated_cost_usd=0.001, max_cost_usd=0.5, exceeds_limit=False)

        def chat_text(self, prompt: str, *, max_tokens: int = 1000, accumulated_cost_usd: float = 0.0) -> LLMResponse:
            seen_acc.append(round(accumulated_cost_usd, 6))
            return LLMResponse(content="## 核心方法\n\n跨创作者累计费用校验正文。", used_vision=False, model="mock-model", prompt_tokens=10, completion_tokens=10, cost_usd=0.015)

    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    app = create_app(runtime_paths=paths, llm_provider_factory=_AccProvider)
    lib_dir = app.state.config_store.get_corpus_library_dir()
    for cslug in ("creator_a", "creator_b"):
        rd = lib_dir / "tutorial_skills" / cslug / "raw"
        rd.mkdir(parents=True, exist_ok=True)
        (rd / "20260701_w1.md").write_text(
            "---\nitem_id: w1\npublish_date: '20260701'\ntitle: 测试\ncontent_status: ready\n---\n\n内容\n",
            encoding="utf-8",
        )
    client = TestClient(app)
    r = client.post(
        "/api/distill/run_batched",
        headers={"Host": "127.0.0.1:18765"},
        json={"domain": "tutorial_skills", "mode": "new_creators", "batch_size": 1, "job_id": "job_acc"},
    )
    assert r.status_code == 200
    assert seen_acc == [0.0, 0.015]
