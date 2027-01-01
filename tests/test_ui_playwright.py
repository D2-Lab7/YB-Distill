"""Gate 3 Playwright real-browser UI smoke test on isolated user_data and ephemeral loopback port."""

from __future__ import annotations

import socket
import threading
import time
import zipfile
from pathlib import Path

import uvicorn
from docx import Document
from playwright.sync_api import sync_playwright

from corpus_factory.distill.core_sop import format_incremental_log_entry, render_creator_card_markdown
from corpus_factory.library import write_raw_markdown_and_index
from corpus_factory.media import process_work_four_tracks
from corpus_factory.models import SubtitleSegment, WorkMetadata
from corpus_factory.paths import build_runtime_paths
from corpus_factory.web import create_app
from fixtures_media import make_synthetic_demo_video


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_ui_playwright_smoke_zero_errors(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CF_NO_OS_OPEN", "1")
    monkeypatch.setenv("CF_NO_OS_OPEN_MEDIA", "1")
    sample_mp4 = tmp_path / "fresh_ui.mp4"
    make_synthetic_demo_video(sample_mp4, duration_sec=4, popup_at_sec=2.0)

    def fake_resolver(canonical_url: str) -> WorkMetadata:
        import re as _re

        m = _re.search(r"/(?:video|note)/(\d+)", canonical_url)
        iid = m.group(1) if m else "7488888888888888888"
        return WorkMetadata(
            platform="douyin",
            item_id=iid,
            domain="coding_ai",
            creator_slug="_singles",
            work_type="video",
            canonical_url=canonical_url,
            video_url=str(sample_mp4),
            title="UI 演示作品",
            subtitles=[SubtitleSegment(0.2, 1.5, "打开面板"), SubtitleSegment(2.2, 3.5, "弹窗出现")],
        )

    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    app = create_app(runtime_paths=paths, redownload_resolver=fake_resolver)
    lib_dir = app.state.config_store.get_corpus_library_dir()
    arch_dir = app.state.config_store.get_media_archive_dir()

    # Seed one visual_demo document with real keyframes for reader & docx export check
    work = WorkMetadata(
        platform="douyin",
        item_id="7488888888888888888",
        domain="coding_ai",
        creator_slug="_singles",
        work_type="video",
        canonical_url="https://www.douyin.com/video/7488888888888888888",
        harvest_scope="single",
        title="UI 演示作品",
        subtitles=[SubtitleSegment(0.2, 1.5, "打开面板"), SubtitleSegment(2.2, 3.5, "弹窗出现")],
    )
    tr = process_work_four_tracks(
        work,
        raw_dir=lib_dir / "coding_ai" / "_singles" / "raw",
        keyframes_dir=lib_dir / "coding_ai" / "_singles" / "keyframes" / work.item_id,
        images_dir=lib_dir / "coding_ai" / "_singles" / "images" / work.item_id,
        media_archive_dir=arch_dir,
        tmp_dir=paths.tmp_dir,
        visual_demo=True,
        video_path=sample_mp4,
    )
    md_path = write_raw_markdown_and_index(
        corpus_library_dir=lib_dir,
        work=work,
        content_type=tr.content_type,
        markdown_body=tr.markdown_body + "\n\n| 指标 | 值 |\n| --- | --- |\n| 关键帧 | 2 |\n",
        keyframe_count=len(tr.keyframes),
    )
    app.state.db.upsert_work(
        work,
        status="completed",
        content_type=tr.content_type,
        keyframe_count=len(tr.keyframes),
        output_md_path=md_path.relative_to(lib_dir).as_posix(),
    )

    # Seed one distilled creator card (with verbose incremental log) for Agent pack export check
    inc = format_incremental_log_entry(
        log_date="20261220",
        old_date="20261201",
        new_date="20261220",
        summary_body="冗长历史过程流水-应当被过滤掉",
        source_item_ids=["old_9"],
    )
    raw_c = lib_dir / "coding_ai" / "ui_demo_creator" / "raw"
    raw_c.mkdir(parents=True, exist_ok=True)
    (raw_c / "20260701_u1.md").write_text(
        "---\nitem_id: u1\npublish_date: '20260701'\ntitle: 演示\ncontent_type: speech_standard\ncontent_status: ready\n---\n\n测试正文内容\n",
        encoding="utf-8",
    )
    card_dir = lib_dir / "coding_ai" / "ui_demo_creator" / "distilled"
    card_dir.mkdir(parents=True, exist_ok=True)
    (card_dir / "ui_demo_creator_方法论与信号卡片.md").write_text(
        render_creator_card_markdown(
            creator="ui_demo_creator",
            domain="coding_ai",
            archetype="A",
            source_total_ready=1,
            deep_read_count=1,
            latest_publish_date="20261220",
            methodology_body="## 核心方法\n- 给 Agent 的高信噪比规则。\n\n```python\ndef demo(x):\n    return x + 1\n```\n",
            incremental_entries=[inc],
        ),
        encoding="utf-8",
    )

    port = _pick_free_port()
    base_url = f"http://127.0.0.1:{port}"
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    srv_thread = threading.Thread(target=server.run, daemon=True)
    srv_thread.start()
    for _ in range(50):
        if server.started:
            break
        time.sleep(0.1)
    assert server.started

    page_errors: list[str] = []
    console_errors: list[str] = []
    http_500s: list[str] = []
    secret_key = "sk-" + "PLAYWRIGHT" + "9988"

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True, chromium_sandbox=True)
            context = browser.new_context(viewport={"width": 1440, "height": 900}, accept_downloads=True, locale="zh-CN")
            page = context.new_page()
            page.on("pageerror", lambda exc: page_errors.append(str(exc)))
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("response", lambda resp: http_500s.append(f"{resp.status} {resp.url}") if resp.status >= 500 else None)

            page.goto(base_url, wait_until="networkidle")

            # 0. First-run onboarding modal auto-opens with yb_hero.jpg + embedded language switcher + strict geometry
            page.wait_for_selector("#onboardingModal:not(.hidden)")
            # Verify Cache-Control: no-cache on root & versioned static stylesheet
            root_resp = page.goto(base_url, wait_until="networkidle")
            assert root_resp is not None and "no-cache" in (root_resp.headers.get("cache-control") or "").lower()
            css_cc = page.evaluate(
                """async () => {
                    const r = await fetch('/static/styles.css?v=1.1.3', { cache: 'reload' });
                    return r.headers.get('cache-control') || '';
                }"""
            )
            assert "no-cache" in css_cc.lower(), f"Expected no-cache on static CSS, got {css_cc!r}"

            def _assert_onboarding_geometry(label: str) -> None:
                g = page.evaluate(
                    """() => {
                        const card = document.querySelector('#onboardingModal .onboarding-modal-card');
                        const btn = document.getElementById('btnOnboardLangToggle');
                        const img = document.querySelector('#onboardingModal img.onboarding-hero-img');
                        const h2 = document.getElementById('onboardingTitle');
                        const desc = document.getElementById('onboardingDesc');
                        const br = btn.getBoundingClientRect();
                        const ir = img.getBoundingClientRect();
                        const hr = h2.getBoundingClientRect();
                        const pr = desc.getBoundingClientRect();
                        const cr = card.getBoundingClientRect();
                        const overlaps = (a, b) => !(a.right <= b.left + 1 || a.left >= b.right - 1 || a.bottom <= b.top + 1 || a.top >= b.bottom - 1);
                        return {
                            btnW: br.width,
                            btnH: br.height,
                            imgW: ir.width,
                            imgH: ir.height,
                            h2W: hr.width,
                            h2H: hr.height,
                            pW: pr.width,
                            pH: pr.height,
                            btnOverlapsH2: overlaps(br, hr),
                            imgOverlapsH2: overlaps(ir, hr),
                            imgOverlapsP: overlaps(ir, pr),
                            cardScrollW: card.scrollWidth,
                            cardClientW: card.clientWidth,
                            docScrollW: document.documentElement.scrollWidth,
                            docClientW: document.documentElement.clientWidth,
                            cardH: cr.height,
                        };
                    }"""
                )
                assert g["btnW"] <= 120, f"[{label}] lang btn too wide: {g}"
                assert not g["btnOverlapsH2"], f"[{label}] lang btn overlaps h2: {g}"
                assert not g["imgOverlapsH2"] and not g["imgOverlapsP"], f"[{label}] hero img overlaps text: {g}"
                assert g["h2W"] >= 320, f"[{label}] h2 squeezed: {g}"
                assert g["pW"] >= 320, f"[{label}] desc squeezed: {g}"
                assert g["h2H"] <= 120, f"[{label}] h2 abnormally tall: {g}"
                assert g["pH"] <= 150, f"[{label}] desc abnormally tall: {g}"
                assert 196 <= g["imgW"] <= 204 and 196 <= g["imgH"] <= 204, f"[{label}] hero img size drift: {g}"
                assert g["cardScrollW"] <= g["cardClientW"] + 1, f"[{label}] onboarding card horiz overflow: {g}"
                assert g["docScrollW"] <= g["docClientW"] + 1, f"[{label}] page horiz overflow: {g}"

            for vp in ({"width": 1280, "height": 800}, {"width": 1920, "height": 1080}):
                page.set_viewport_size(vp)
                page.wait_for_timeout(120)
                if page.evaluate("() => document.documentElement.lang") != "zh-CN":
                    page.click("#btnOnboardLangToggle")
                    page.wait_for_timeout(120)
                assert page.evaluate("() => document.documentElement.lang") == "zh-CN"
                assert page.locator("#onboardOutputLang").input_value() == "zh-CN"
                _assert_onboarding_geometry(f"zh-{vp['width']}x{vp['height']}")

                page.click("#btnOnboardLangToggle")
                page.wait_for_timeout(120)
                assert page.evaluate("() => document.documentElement.lang") == "en"
                assert page.locator("#onboardOutputLang").input_value() == "en"
                _assert_onboarding_geometry(f"en-{vp['width']}x{vp['height']}")

            # Restore zh-CN before continuing
            page.click("#btnOnboardLangToggle")
            page.wait_for_timeout(120)
            page.set_viewport_size({"width": 1440, "height": 900})
            hero_ok = page.evaluate(
                """() => {
                    const img = document.querySelector('img.onboarding-hero-img');
                    return Boolean(img && img.complete && img.naturalWidth > 0);
                }"""
            )
            assert hero_ok, "onboarding yb_hero.jpg failed to load"
            page.click("#btnOnboardSkip")
            page.wait_for_selector("#onboardingModal", state="hidden")

            # Reload confirms onboarding stays dismissed
            page.reload(wait_until="networkidle")
            assert page.locator("#onboardingModal").is_hidden()

            # 1. Brand mascot + strict 1120px left-edge alignment <= 2px + single-row topbar zero overflow
            mascot_ok = page.evaluate(
                """() => {
                    const img = document.querySelector('img.brand-mascot');
                    return Boolean(img && img.complete && img.naturalWidth > 0);
                }"""
            )
            assert mascot_ok, "brand mascot image failed to load"

            def _assert_topbar_clean(label: str) -> None:
                stats = page.evaluate(
                    """() => {
                        const header = document.querySelector('.topbar-inner');
                        const actions = document.querySelector('.topbar-actions');
                        const brand = document.querySelector('.brand');
                        const hRect = header.getBoundingClientRect();
                        const aRect = actions.getBoundingClientRect();
                        const items = Array.from(actions.children).filter(el => !el.classList.contains('hidden'));
                        const tops = items.map(el => Math.round(el.getBoundingClientRect().top));
                        return {
                            scrollW: header.scrollWidth,
                            clientW: header.clientWidth,
                            brandBottom: brand.getBoundingClientRect().bottom,
                            actionsRight: aRect.right,
                            headerRight: hRect.right,
                            maxTopDiff: tops.length ? Math.max(...tops) - Math.min(...tops) : 0,
                        };
                    }"""
                )
                assert stats["scrollW"] <= stats["clientW"] + 2, f"Topbar overflow in {label}: {stats}"
                assert stats["actionsRight"] <= stats["headerRight"] + 2, f"Topbar right clip in {label}: {stats}"
                assert stats["maxTopDiff"] <= 6, f"Topbar wrapped in {label}: {stats}"

            for vp in ({"width": 1440, "height": 900}, {"width": 1280, "height": 800}):
                page.set_viewport_size(vp)
                page.wait_for_timeout(100)
                _assert_topbar_clean(f"zh-{vp['width']}")
                page.click("#btnLangToggle")
                page.wait_for_timeout(150)
                _assert_topbar_clean(f"en-{vp['width']}")
                # Verify preset topic translated & 5-QA manual works in EN
                assert "General Knowledge" in page.inner_text("#activeDomainSelect")
                page.click("#btnLangToggle")
                page.wait_for_timeout(150)

            page.set_viewport_size({"width": 1440, "height": 900})
            rects = page.evaluate(
                """() => {
                    const brand = document.querySelector('.brand').getBoundingClientRect().left;
                    const tab = document.querySelector('button.tab').getBoundingClientRect().left;
                    const card = document.querySelector('#tab-capture .card').getBoundingClientRect().left;
                    return { brand, tab, card };
                }"""
            )
            assert abs(rects["brand"] - rects["tab"]) <= 2.0, f"Alignment drift brand vs tab: {rects}"
            assert abs(rects["brand"] - rects["card"]) <= 2.0, f"Alignment drift brand vs card: {rects}"
            assert page.locator("#btnStopTask").is_hidden(), "Stop button must stay hidden when idle"

            def _assert_no_horiz_overflow(sel: str, label: str) -> None:
                st = page.evaluate(
                    """(s) => {
                        const el = document.querySelector(s);
                        return {
                            elSW: el ? el.scrollWidth : 0,
                            elCW: el ? el.clientWidth : 0,
                            docSW: document.documentElement.scrollWidth,
                            docCW: document.documentElement.clientWidth,
                        };
                    }""",
                    sel,
                )
                assert st["elSW"] <= st["elCW"] + 1, f"[{label}] modal/drawer horiz overflow: {st}"
                assert st["docSW"] <= st["docCW"] + 1, f"[{label}] page horiz overflow: {st}"

            # 2. Slide-out offline manual drawer (5 Q&A items)
            page.click("#btnOpenManual")
            page.wait_for_selector("#manualDrawer:not(.hidden)")
            assert page.locator("#manualDrawer .qa-item").count() == 5
            _assert_no_horiz_overflow("#manualDrawer .drawer-body", "manualDrawer")
            page.click("#btnCloseManual")
            page.wait_for_selector("#manualDrawer", state="hidden")

            # 2b. Topbar Douyin & YouTube capsules + modals (cookies upload & clear)
            assert page.locator("#btnDouyinCapsule").is_visible()
            assert "免登" in page.inner_text("#douyinCapsuleText")
            page.click("#btnDouyinCapsule")
            page.wait_for_selector("#douyinModal:not(.hidden)")
            assert page.locator("#btnDouyinLogin").is_visible()
            _assert_no_horiz_overflow("#douyinModal .modal-card", "douyinModal")
            page.click("#btnCloseDouyinModal")

            assert page.locator("#btnYoutubeCapsule").is_visible()
            assert "免登直连" in page.inner_text("#youtubeCapsuleText")
            page.click("#btnYoutubeCapsule")
            page.wait_for_selector("#youtubeModal:not(.hidden)")
            # v1.1.2: Dual-channel YouTube auth modal — both methods visible by default (no hidden <details>)
            assert page.locator("#btnOpenYtBrowserLogin").is_visible()
            assert page.locator("#btnSyncYtBrowserLogin").is_visible()
            assert page.locator("#btnOpenYtExtStore").is_visible()
            assert page.locator("#btnCopyYtExtUrl").is_visible()
            assert page.locator("#btnUploadYtCookies").is_visible()
            assert page.locator("#ytAdvancedDetails").count() == 0
            assert page.locator("#ytPasskeyBypassBar").is_hidden()
            _assert_no_horiz_overflow("#youtubeModal .modal-card", "youtubeModal")

            # Copy extension URL button gives immediate feedback with zero console/page errors
            page.click("#btnCopyYtExtUrl")
            page.wait_for_timeout(150)
            assert page.locator("#ytExtCopyResult").inner_text().strip() != ""

            # Bad cookies imports show diagnostic error and never flip status to logged-in
            # (Real HTTP 400 responses log Chromium's standard "Failed to load resource ... 400"; track & restore strict zero-error listener.)
            prev_len = len(console_errors)
            bad_json_file = tmp_path / "yt_bad_json.txt"
            bad_json_file.write_text('[{"domain": ".youtube.com", "name": "SID", "value": "BAD"}]', encoding="utf-8")
            page.set_input_files("#ytCookiesFileInput", str(bad_json_file))
            page.wait_for_timeout(250)
            assert "JSON" in page.inner_text("#ytCookiesActionResult")
            assert "免登直连" in page.inner_text("#youtubeCapsuleText")

            bad_guest_file = tmp_path / "yt_bad_guest.txt"
            bad_guest_file.write_text("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tPREF\tGUEST\n", encoding="utf-8")
            page.set_input_files("#ytCookiesFileInput", str(bad_guest_file))
            page.wait_for_timeout(250)
            assert "未包含已登录账号" in page.inner_text("#ytCookiesActionResult")
            assert "免登直连" in page.inner_text("#youtubeCapsuleText")

            # v1.1.2 P1-03: Raw FormData upload catches invalid UTF-8 bytes inside otherwise valid Netscape record
            bad_utf8_file = tmp_path / "yt_bad_utf8.txt"
            bad_utf8_file.write_bytes(b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\t\xff\xfeBAD\n")
            page.set_input_files("#ytCookiesFileInput", str(bad_utf8_file))
            page.wait_for_timeout(250)
            assert "Netscape" in page.inner_text("#ytCookiesActionResult")
            assert "免登直连" in page.inner_text("#youtubeCapsuleText")
            bad_ck_logs = console_errors[prev_len:]
            assert len(bad_ck_logs) == 3 and all("400 (Bad Request)" in m for m in bad_ck_logs), f"Unexpected logs during bad cookie check: {bad_ck_logs}"
            del console_errors[prev_len:]

            # Valid cookies import updates status cleanly
            cookie_file = tmp_path / "yt_test_cookies.txt"
            cookie_file.write_text("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tUI_TEST_COOKIE\n", encoding="utf-8")
            page.set_input_files("#ytCookiesFileInput", str(cookie_file))
            page.wait_for_timeout(300)
            assert "已挂凭证" in page.inner_text("#youtubeCapsuleText")
            page.click("#btnClearYtCookies")
            page.wait_for_timeout(300)
            assert "免登直连" in page.inner_text("#youtubeCapsuleText")

            # Opening isolated browser triggers Passkey bypass bar & close button calls /api/youtube/browser/close
            close_calls: list[str] = []
            def _mock_yt_open(route):
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body='{"ok":true,"already_open":false,"browser_open":true,"has_cookies":false,"has_browser_profile":true,"can_clear_auth":true,"cookie_health":"missing","platform_verification_state":"clear"}',
                )
            def _mock_yt_close(route):
                close_calls.append(route.request.url)
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body='{"ok":true,"stopped":true,"browser_open":false,"has_cookies":false,"has_browser_profile":true,"can_clear_auth":true,"cookie_health":"missing","platform_verification_state":"clear"}',
                )
            page.route("**/api/youtube/browser/open", _mock_yt_open)
            page.route("**/api/youtube/browser/close", _mock_yt_close)
            page.click("#btnOpenYtBrowserLogin")
            page.wait_for_selector("#ytPasskeyBypassBar:not(.hidden)")
            assert page.locator("#btnCloseYtBrowserLogin").is_visible()
            page.click("#btnCloseYtBrowserLogin")
            page.wait_for_timeout(200)
            assert len(close_calls) == 1
            page.unroute("**/api/youtube/browser/open", _mock_yt_open)
            page.unroute("**/api/youtube/browser/close", _mock_yt_close)
            page.click("#btnCloseYoutubeModal")

            # v1.1.1: URL mismatch quick-switch (both directions) & zero fake progress bars
            page.fill("#singleUrlInput", "https://www.youtube.com/@%E4%BA%9A%E9%87%8CYaRi")
            page.click("#btnCaptureSingle")
            page.wait_for_selector("#singleMismatchBar:not(.hidden)")
            assert page.locator("#singleProgressBox").is_hidden()
            page.click("#btnSwitchToCreatorPane")
            page.wait_for_selector("#capturePaneCreator.active")
            assert page.locator("#creatorUrlInput").input_value() == "https://www.youtube.com/@亚里YaRi/videos"

            page.fill("#creatorUrlInput", "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
            page.click("#btnHarvestCreator")
            page.wait_for_selector("#creatorMismatchBar:not(.hidden)")
            assert page.locator("#creatorProgressBox").is_hidden()
            page.click("#btnSwitchToSinglePane")
            page.wait_for_selector("#capturePaneSingle.active")
            assert page.locator("#singleUrlInput").input_value() == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
            page.fill("#singleUrlInput", "")

            # Server 4xx mismatch/error must never leave #singleProgressBox visible, and in-flight state uses indeterminate (zero fake 1/4 or 20%)
            p_4xx = context.new_page()
            p_4xx.goto(base_url, wait_until="networkidle")
            if p_4xx.locator("#onboardingModal:not(.hidden)").is_visible():
                p_4xx.click("#btnOnboardSkip")
                p_4xx.wait_for_selector("#onboardingModal", state="hidden")
            p_4xx.evaluate(
                """() => {
                    const orig = window.fetch.bind(window);
                    window.fetch = (url, opts) => {
                        if (String(url).includes('/api/singles/capture')) {
                            return new Promise((resolve) => {
                                window.__resolveFake400 = () => resolve(new Response(
                                    JSON.stringify({ ok: false, code: 'INVALID_CAPTURE', error: 'bad input' }),
                                    { status: 400, headers: { 'Content-Type': 'application/json' } }
                                ));
                            });
                        }
                        return orig(url, opts);
                    };
                }"""
            )
            p_4xx.fill("#singleUrlInput", "https://www.youtube.com/watch?v=bad4xx00001")
            p_4xx.click("#btnCaptureSingle")
            p_4xx.wait_for_selector("#singleProgressBox:not(.hidden)")
            assert p_4xx.locator("#singleProgressFill.indeterminate").count() == 1
            assert p_4xx.inner_text("#singleProgressStats").strip() == "..."
            assert "20%" not in (p_4xx.locator("#singleProgressFill").get_attribute("style") or "")
            p_4xx.evaluate("() => window.__resolveFake400()")
            p_4xx.wait_for_timeout(250)
            assert p_4xx.locator("#singleProgressBox").is_hidden()
            p_4xx.close()

            # v1.1.1 R1 P1-02: Modal opened for Job A MUST resume Job A even if UI switches to Job B before skip/sync
            import json as _j

            p_ctx = context.new_page()
            resumed_paths: list[str] = []

            def _make_ctx_job(jid, st, total=1):
                return {
                    "job_id": jid,
                    "job_kind": "creator_harvest",
                    "target_kind": "creator",
                    "platform": "youtube",
                    "domain": "coding_ai",
                    "target_url": "https://www.youtube.com/@demo/videos",
                    "status": st,
                    "total_discovered": total,
                    "succeeded_count": 0,
                    "skipped_existing_count": 0,
                    "skipped_permanent_count": 0,
                    "failed_retryable_count": 0,
                    "failed_fatal_count": 0,
                    "cancelled_count": 0,
                    "archived": 0,
                }

            def _mock_ctx_jobs(rt):
                u = rt.request.url
                if rt.request.method == "POST" and "/resume" in u:
                    resumed_paths.append(u)
                    rt.fulfill(
                        status=200,
                        content_type="application/json",
                        body=_j.dumps({"ok": True, "job": _make_ctx_job("job_modal_A", "running", total=1)}),
                    )
                    return
                if u.endswith("/api/jobs/job_modal_A"):
                    rt.fulfill(
                        status=200,
                        content_type="application/json",
                        body=_j.dumps({"ok": True, "job": _make_ctx_job("job_modal_A", "paused_auth", total=1), "items": []}),
                    )
                    return
                if u.endswith("/api/jobs/job_modal_B"):
                    rt.fulfill(
                        status=200,
                        content_type="application/json",
                        body=_j.dumps({"ok": True, "job": _make_ctx_job("job_modal_B", "paused_auth", total=1), "items": []}),
                    )
                    return
                if "status=interrupted" in u:
                    rt.fulfill(
                        status=200,
                        content_type="application/json",
                        body=_j.dumps({"ok": True, "jobs": [_make_ctx_job("job_modal_B", "paused_auth", total=1)]}),
                    )
                    return
                rt.continue_()

            eng_ctx = app.state.job_engine
            j_modal_a = eng_ctx.create_job(
                job_id="job_modal_A",
                job_kind="creator_harvest",
                target_kind="creator",
                platform="youtube",
                domain="coding_ai",
                target_url="https://www.youtube.com/@demoA/videos",
                creator_slug="demoA",
                items=[],
            )
            with app.state.db.transaction() as con:
                app.state.db.update_job_in_tx(con, "job_modal_A", j_modal_a["execution_gen"], status="paused_auth")

            p_ctx.route("**/api/jobs**", _mock_ctx_jobs)
            p_ctx.goto(base_url, wait_until="networkidle")
            if p_ctx.locator("#onboardingModal:not(.hidden)").is_visible():
                p_ctx.click("#btnOnboardSkip")
                p_ctx.wait_for_selector("#onboardingModal", state="hidden")
            p_ctx.click("#segCaptureCreator")
            p_ctx.wait_for_selector("#btnJobVerifyAuth:not(.hidden)")
            p_ctx.click("#btnJobVerifyAuth")
            p_ctx.wait_for_selector("#youtubeModal:not(.hidden)")
            # Trigger UI switch to Job B via recovery jump button while modal remains open for Job A
            p_ctx.evaluate("() => { document.getElementById('btnRecoveryJump').click(); }")
            p_ctx.wait_for_timeout(200)
            p_ctx.click("#btnYtSkipLoginRetry")
            p_ctx.wait_for_timeout(300)
            assert resumed_paths and all("job_modal_A" in rp for rp in resumed_paths), f"Wrong resume target: {resumed_paths}"

            # v1.1.1 R2 P1-01: Unlinked waiting_verification item MUST NOT bind or resume unrelated activeJob B
            with app.state.db.transaction() as con:
                w_unlinked = WorkMetadata(
                    platform="youtube",
                    item_id="v111_unlink_1",
                    domain="coding_ai",
                    creator_slug="_singles",
                    work_type="video",
                    canonical_url="https://www.youtube.com/watch?v=v111unlk001",
                    title="Unlinked Auth Video",
                )
                app.state.db.upsert_work_in_tx(
                    con, w_unlinked, status="waiting_verification", error_class="AUTH_OR_VERIFICATION_REQUIRED", error_code="YT_BOT_OR_LOGIN", last_job_id=""
                )
            p_ctx.click("#btnRefreshItems")
            p_ctx.wait_for_timeout(200)
            unlink_row = p_ctx.locator("#itemsTableBody tr", has_text="Unlinked Auth Video")
            unlink_row.locator('button[data-verify-platform="youtube"]').click()
            p_ctx.wait_for_selector("#youtubeModal:not(.hidden)")
            assert "继续采集" not in p_ctx.inner_text("#btnSyncYtBrowserLogin")
            assert "继续采集" not in p_ctx.inner_text("#btnUploadYtCookies")
            assert p_ctx.locator("#btnYtSkipLoginRetry").is_hidden()
            p_ctx.click("#btnCloseYoutubeModal")
            p_ctx.close()
            with app.state.db.transaction() as con:
                con.execute("DELETE FROM capture_jobs WHERE job_id='job_modal_A'")
                con.execute("DELETE FROM works WHERE item_id='v111_unlink_1'")

            # 2b2. Language toggle persists across reload
            page.click("#btnLangToggle")
            page.wait_for_timeout(200)
            page.reload(wait_until="networkidle")
            assert page.evaluate("() => document.documentElement.lang") == "en"
            page.click("#btnLangToggle")
            page.wait_for_timeout(200)
            assert page.evaluate("() => document.documentElement.lang") == "zh-CN"

            # 2b3. Settings proxy detect button exists
            assert page.locator("#btnDetectProxyOnboard").count() == 1
            assert page.locator("#btnDetectProxySettings").count() == 1

            # 2c. Single perspective dropdown has exactly 4 primary options & dynamic note textarea expand
            persp_count = page.locator("#singlePerspectiveSelect option").count()
            assert persp_count == 4, f"Expected 4 primary perspectives, got {persp_count}"
            assert page.locator("#singleNoteInput").get_attribute("rows") == "1"
            page.select_option("#singlePerspectiveSelect", "free_note")
            assert page.locator("#singleNoteInput").get_attribute("rows") == "4"
            assert "自定义拆解要求" in page.inner_text("#singleNoteLabel")
            page.select_option("#singlePerspectiveSelect", "domain_lens")
            assert page.locator("#singleNoteInput").get_attribute("rows") == "1"

            # 2d. Check Distill API unconfigured warning bar & direct jump to Settings API card
            page.click('button.tab[data-tab="distill"]')
            page.wait_for_selector("#copyModeCallout")
            assert "Antigravity" in page.inner_text("#copyModeCallout")
            assert "Codex" in page.inner_text("#copyModeCallout")
            page.click("#segDistillApi")
            page.wait_for_selector("#apiConnStatusBar")
            assert "未连接 API" in page.inner_text("#apiConnStatusBar")
            page.click("#btnGoConfigApi")
            page.wait_for_selector("#tab-settings.active")
            page.fill("#setLlmBaseUrl", "https://api.example.com/v1")
            page.fill("#setLlmModel", "demo-model")
            assert page.locator("#btnTestLlm").is_visible()
            assert page.locator("#btnTestVlm").is_visible()
            page.click("#btnBackFromSettings")

            # 3. Settings view (via topbar button), password eye toggle, mask API key & export redacted diagnostics zip
            page.click("#btnOpenSettings")
            assert page.locator("#setLlmApiKey").get_attribute("type") == "password"
            assert page.locator("#setVlmApiKey").get_attribute("type") == "password"
            page.click("#btnToggleLlmKeyVis")
            assert page.locator("#setLlmApiKey").get_attribute("type") == "text"
            page.click("#btnToggleLlmKeyVis")
            assert page.locator("#setLlmApiKey").get_attribute("type") == "password"
            page.fill("#setLlmApiKey", secret_key)
            page.select_option("#setOutputLang", "zh-CN")
            page.click("#btnSaveSettings")
            page.wait_for_timeout(400)
            assert "****9988" in page.input_value("#setLlmApiKey")
            assert secret_key not in page.input_value("#setLlmApiKey")

            with page.expect_download() as diag_dl:
                page.click("#btnExportDiag")
            diag_path = tmp_path / "ui_diag.zip"
            diag_dl.value.save_as(str(diag_path))
            with zipfile.ZipFile(diag_path, "r") as zf:
                blob = "\n".join(zf.read(n).decode("utf-8") for n in zf.namelist())
            assert "PLAYWRIGHT" + "9988" not in blob
            page.click("#btnBackFromSettings")

            # 4. Capture tab: segmented switch, new topic, topic manager, rule editor + reset, single capture, resume
            page.click('button.tab[data-tab="capture"]')
            page.click("#segCaptureCreator")
            assert page.locator("#capturePaneCreator.active").is_visible()
            page.click("#segCaptureSingle")
            assert page.locator("#capturePaneSingle.active").is_visible()

            page.click("#btnOpenDomainModal")
            page.fill("#newDomainLabel", "自动化测试专题")
            page.fill("#newDomainSlug", "auto_lab")
            page.click("#btnConfirmDomain")
            page.wait_for_timeout(300)
            assert page.input_value("#activeDomainSelect") == "auto_lab"

            # Open Topic Manager, pin & delete custom empty topic
            page.click("#btnOpenTopicManager")
            page.wait_for_selector("#topicManagerModal:not(.hidden)")
            _assert_no_horiz_overflow("#topicManagerModal .modal-card", "topicManagerModal")
            page.click('button[data-tm-pin="auto_lab"]')
            page.wait_for_timeout(250)
            page.click('button[data-tm-delete="auto_lab"]')
            page.wait_for_timeout(250)
            page.click("#btnCloseTopicManager")
            page.select_option("#activeDomainSelect", "coding_ai")

            page.click("#btnOpenRuleModal")
            page.wait_for_selector("#ruleModal:not(.hidden)")
            _assert_no_horiz_overflow("#ruleModal .modal-card", "ruleModal")
            page.fill("#customRuleIntent", "提炼操作步骤与参数阈值")
            page.click("#btnGenerateRuleFromIntent")
            page.wait_for_timeout(300)
            assert page.locator("#btnResetRule").is_visible()
            page.click("#btnResetRule")
            page.wait_for_timeout(300)
            assert "强制保留量化与具体锚点" in page.input_value("#customRuleMarkdown")
            page.click("#btnCancelRule")

            page.check("#chkVisualDemo")
            page.select_option("#singlePerspectiveSelect", "ui_ux_structure")
            page.fill("#singleUrlInput", "https://www.douyin.com/video/7477777777777777777")
            page.click("#btnCaptureSingle")
            page.wait_for_timeout(500)

            page.click('button[data-redownload="7488888888888888888"]')
            page.wait_for_timeout(500)

            page.click("#btnResumeTask")
            page.wait_for_function(
                "() => document.getElementById('captureStatusText').textContent.includes('已重置急停状态')",
                timeout=5000,
            )

            # Suspended banner: YouTube opens YouTube modal (zero Douyin verify requests) + discard persists across reload
            yt_url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
            app.state.suspended_store.save(
                task_kind="single_capture",
                platform="youtube",
                payload={"url": yt_url, "domain": "coding_ai"},
                suspend_reason="Sign in to confirm you're not a bot",
                cursor={"canonical_url": yt_url},
                task_id="sus_ui_yt_1",
            )
            page.reload(wait_until="networkidle")
            assert page.locator("#suspendedBanner:not(.hidden)").is_visible()
            banner_txt = page.inner_text("#suspendedBanner")
            assert "YouTube" in banner_txt and yt_url in banner_txt
            assert page.locator("#btnBannerDiscard").is_visible()
            dy_verify_hits: list[str] = []
            page.on(
                "request",
                lambda req: dy_verify_hits.append(req.url) if "/api/adapters/douyin/verify" in req.url else None,
            )
            page.click("#btnBannerVerify")
            page.wait_for_selector("#youtubeModal:not(.hidden)")
            assert dy_verify_hits == [], f"YouTube suspended task triggered Douyin verify: {dy_verify_hits}"
            page.click("#btnCloseYoutubeModal")
            page.wait_for_selector("#youtubeModal.hidden", state="attached")
            page.click("#btnBannerDiscard")
            page.wait_for_timeout(400)
            assert not page.locator("#suspendedBanner:not(.hidden)").is_visible()
            page.reload(wait_until="networkidle")
            assert not page.locator("#suspendedBanner:not(.hidden)").is_visible()

            # Suspended banner binds task_id when resuming Douyin task
            sus = app.state.suspended_store.save(
                task_kind="single_capture",
                platform="douyin",
                payload={"url": "https://www.douyin.com/video/7477777777777777777", "domain": "coding_ai"},
                suspend_reason="请滑动完成验证",
                task_id="sus_ui_test_1",
            )
            app.state.suspended_store.save(
                task_kind="single_capture",
                platform="douyin",
                payload={"url": "https://www.douyin.com/video/7488888888888888888", "domain": "coding_ai"},
                suspend_reason="请滑动完成验证2",
                task_id="sus_ui_test_2",
            )
            page.reload(wait_until="networkidle")
            assert page.locator("#suspendedBanner:not(.hidden)").is_visible()
            dy_banner_txt = page.inner_text("#suspendedBanner")
            assert "抖音" in dy_banner_txt and (
                "7477777777777777777" in dy_banner_txt or "7488888888888888888" in dy_banner_txt
            )
            resume_req_ids: list[str] = []
            page.on(
                "request",
                lambda req: resume_req_ids.append(req.post_data or "") if req.url.endswith("/api/tasks/resume") else None,
            )
            page.click("#btnBannerResume")
            page.wait_for_timeout(600)
            assert any("task_id" in d for d in resume_req_ids), f"resume did not bind task_id: {resume_req_ids}"
            app.state.suspended_store.clear("sus_ui_test_1")
            app.state.suspended_store.clear("sus_ui_test_2")
            app.state.suspended_store.clear(sus["task_id"])

            # 5. Distill tab: cross-tab topic sync + copy prompt mode + API connected bar + cost modals
            page.click('button.tab[data-tab="capture"]')
            page.select_option("#activeDomainSelect", "coding_ai")
            page.click('button.tab[data-tab="distill"]')
            page.wait_for_timeout(300)
            assert page.input_value("#distillDomainMirror") == "coding_ai"
            page.click('button.tab[data-tab="library"]')
            page.wait_for_timeout(250)
            assert page.input_value("#libraryDomainSelect") == "coding_ai"
            page.click('button.tab[data-tab="distill"]')
            page.wait_for_timeout(250)
            page.click("#segDistillCopy")
            page.wait_for_timeout(150)
            page.click("#btnGenCopyPrompt")
            page.wait_for_timeout(250)
            assert "YB-Distill" in page.input_value("#copyPromptOutput")

            page.click("#segDistillApi")
            page.wait_for_timeout(200)
            assert "已连接主模型：demo-model" in page.inner_text("#apiConnStatusBar")
            page.select_option("#batchDistillMode", "specific_creator")
            page.select_option("#batchCreatorSelect", "ui_demo_creator")
            page.click("#btnPlanBatchedDistill")
            page.wait_for_selector("#costModal:not(.hidden)")
            modal_txt = page.inner_text("#costModalBody")
            assert "已消费费用" in modal_txt and "剩余预计费用" in modal_txt and "累计预计总费用" in modal_txt
            page.click("#btnCancelCost")

            page.click("#btnEstimateDistill")
            page.wait_for_selector("#costModal:not(.hidden)")
            assert "预估费用" in page.inner_text("#costModalBody")
            page.click("#btnCancelCost")

            # 6. Library reader: images, table, .docx export & Agent knowledge pack .md export
            page.click('button.tab[data-tab="library"]')
            page.wait_for_selector('button.tree-item:has-text("7488888888888888888")')
            page.click('button.tree-item:has-text("7488888888888888888")')
            page.wait_for_selector("#readerContent img")
            page.wait_for_function(
                "() => Array.from(document.querySelectorAll('#readerContent img')).every(i => i.complete && i.naturalWidth > 0)",
                timeout=5000,
            )
            assert page.locator("#readerContent table").count() >= 1

            with page.expect_download() as docx_dl:
                page.click("#btnExportDocx")
            docx_file = tmp_path / "ui_export.docx"
            docx_dl.value.save_as(str(docx_file))
            doc = Document(str(docx_file))
            assert len(doc.paragraphs) > 0
            assert len(doc.inline_shapes) > 0

            # Verify fenced code block indentation preserved in reader
            page.click('button.tree-item:has-text("ui_demo_creator_方法论与信号卡片")')
            page.wait_for_selector("#readerContent pre code")
            code_txt = page.locator("#readerContent pre code").inner_text()
            assert "    return x + 1" in code_txt, f"Code block indentation lost: {code_txt!r}"

            # Verify live Agent pack stats populated & dual-tier export works
            page.wait_for_function("() => document.getElementById('agentPackStats').textContent.includes('tokens')", timeout=5000)
            page.select_option("#agentPackScope", "topic:full")
            with page.expect_download() as pack_dl:
                page.click("#btnExportAgentPack")
            pack_file = tmp_path / "agent_pack.md"
            pack_dl.value.save_as(str(pack_file))
            pack_txt = pack_file.read_text(encoding="utf-8")
            assert "## 目录" in pack_txt
            assert "高信噪比规则" in pack_txt
            assert "## 增量更新日志" not in pack_txt
            assert "冗长历史过程流水" not in pack_txt

            # 7. v1.1.0 batch report card, filter pills, delivery badges, and YouTube expired amber lamp
            page.click('button.tab[data-tab="capture"]')
            page.click("#segCaptureCreator")
            eng = app.state.job_engine
            v110_works = [
                WorkMetadata(
                    platform="youtube",
                    item_id="v110_ok_1",
                    domain="coding_ai",
                    creator_slug="demo_v110",
                    work_type="video",
                    canonical_url="https://www.youtube.com/watch?v=v110ok00001",
                    title="Subtitle Direct Demo",
                ),
                WorkMetadata(
                    platform="youtube",
                    item_id="v110_mem_1",
                    domain="coding_ai",
                    creator_slug="demo_v110",
                    work_type="video",
                    canonical_url="https://www.youtube.com/watch?v=v110mem0001",
                    title="Members Only Video",
                ),
                WorkMetadata(
                    platform="youtube",
                    item_id="v110_fail_1",
                    domain="coding_ai",
                    creator_slug="demo_v110",
                    work_type="video",
                    canonical_url="https://www.youtube.com/watch?v=v110fail001",
                    title="Timeout Video",
                ),
            ]
            j_ui = eng.create_job(
                job_id="ui_v110_job",
                job_kind="creator_harvest",
                target_kind="creator",
                platform="youtube",
                domain="coding_ai",
                target_url="https://www.youtube.com/@demo_v110/videos",
                creator_slug="demo_v110",
                items=v110_works,
            )
            with app.state.db.transaction() as con:
                con.execute(
                    "UPDATE capture_job_items SET status='succeeded', delivery_mode='subtitle_direct' WHERE job_id='ui_v110_job' AND item_id='v110_ok_1'"
                )
                con.execute(
                    "UPDATE capture_job_items SET status='skipped_permanent', error_class='PERMANENT_UNAVAILABLE', error_code='YT_MEMBERS_ONLY' WHERE job_id='ui_v110_job' AND item_id='v110_mem_1'"
                )
                con.execute(
                    "UPDATE capture_job_items SET status='failed_retryable', error_class='TRANSIENT_RETRYABLE', error_code='PROC_HARD_TIMEOUT' WHERE job_id='ui_v110_job' AND item_id='v110_fail_1'"
                )
                app.state.db.update_job_in_tx(
                    con,
                    j_ui["job_id"],
                    j_ui["execution_gen"],
                    status="completed_with_issues",
                    discovery_complete=1,
                    succeeded_count=1,
                    skipped_permanent_count=1,
                    failed_retryable_count=1,
                    pending_count=0,
                )
                app.state.db.upsert_work_in_tx(
                    con,
                    v110_works[2],
                    status="failed_retryable",
                    error_class="TRANSIENT_RETRYABLE",
                    error_code="PROC_HARD_TIMEOUT",
                )
                app.state.db.upsert_work_in_tx(
                    con,
                    v110_works[1],
                    status="skipped_permanent",
                    error_class="PERMANENT_UNAVAILABLE",
                    error_code="YT_MEMBERS_ONLY",
                )
            page.reload(wait_until="networkidle")
            page.click("#segCaptureCreator")
            page.wait_for_selector("#batchReportCard:not(.hidden)")
            assert page.inner_text("#kpiTotalDiscovered") == "3"
            assert page.inner_text("#kpiSucceeded") == "1"
            assert page.inner_text("#kpiSkippedPermanent") == "1"
            assert page.inner_text("#kpiFailedRetryable") == "1"
            page.click("#btnBatchToggleDetail")
            page.wait_for_selector("#batchItemsDetailPanel:not(.hidden)")
            detail_txt = page.inner_text("#batchItemsTableBody")
            assert "会员专享" in detail_txt and "超时" in detail_txt
            assert "字幕直通" in detail_txt
            assert "仅文稿（历史记录）" not in detail_txt
            _assert_no_horiz_overflow("#batchReportCard", "batchReportCard")

            # v1.1.1: Unfinished items in recent records show '—' delivery and hide redownload/reextract/move
            with app.state.db.transaction() as con:
                w_auth = WorkMetadata(
                    platform="youtube",
                    item_id="v111_auth_1",
                    domain="coding_ai",
                    creator_slug="demo_v110",
                    work_type="video",
                    canonical_url="https://www.youtube.com/watch?v=v111auth001",
                    title="Waiting Auth Video",
                )
                app.state.db.upsert_work_in_tx(
                    con, w_auth, status="waiting_verification", error_class="AUTH_OR_VERIFICATION_REQUIRED", error_code="YT_BOT_OR_LOGIN"
                )
            page.click("#btnRefreshItems")
            page.wait_for_timeout(200)
            auth_row = page.locator("#itemsTableBody tr", has_text="Waiting Auth Video")
            assert auth_row.count() == 1
            assert "仅文稿（历史记录）" not in auth_row.inner_text()
            assert "—" in auth_row.locator("td").nth(4).inner_text()
            assert auth_row.locator('button[data-verify-platform="youtube"]').is_visible()
            assert auth_row.locator("button[data-redownload]").count() == 0
            assert auth_row.locator("button[data-reextract]").count() == 0
            assert auth_row.locator("button[data-move-uid]").count() == 0
            fail_row = page.locator("#itemsTableBody tr", has_text="Timeout Video")
            assert "—" in fail_row.locator("td").nth(4).inner_text()
            assert fail_row.locator("button[data-retry-uid]").is_visible()
            assert fail_row.locator("button[data-redownload]").count() == 0
            assert fail_row.locator("button[data-reextract]").count() == 0
            assert fail_row.locator("button[data-move-uid]").count() == 0

            # v1.1.1: paused_auth batch shows direct YouTube login button & upgrades sync button label
            with app.state.db.transaction() as con:
                app.state.db.update_job_in_tx(
                    con, j_ui["job_id"], j_ui["execution_gen"], status="paused_auth"
                )
            page.reload(wait_until="networkidle")
            page.click("#segCaptureCreator")
            page.wait_for_selector("#btnJobVerifyAuth:not(.hidden)")
            assert "YouTube" in page.inner_text("#btnJobVerifyAuth")
            page.click("#btnJobVerifyAuth")
            page.wait_for_selector("#youtubeModal:not(.hidden)")
            assert "继续采集" in page.inner_text("#btnSyncYtBrowserLogin")
            assert "导入 cookies.txt 并继续采集" in page.inner_text("#btnUploadYtCookies")
            # v1.1.2: importing valid cookies.txt on paused_auth closes modal and auto-resumes frozen job_id/execution_gen
            resume_requests: list[dict] = []
            def _mock_cookies_resume(route):
                payload_r = route.request.post_data_json or {}
                resume_requests.append({"url": route.request.url, "body": payload_r})
                route.fulfill(status=200, content_type="application/json", body='{"ok":true}')
            page.route(f"**/api/jobs/{j_ui['job_id']}/resume", _mock_cookies_resume)
            cookie_resume_file = tmp_path / "yt_resume_cookies.txt"
            cookie_resume_file.write_text("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSAPISID\tUI_RESUME_COOKIE\n", encoding="utf-8")
            page.set_input_files("#ytCookiesFileInput", str(cookie_resume_file))
            page.wait_for_selector("#youtubeModal", state="hidden")
            page.wait_for_timeout(200)
            assert len(resume_requests) == 1
            assert resume_requests[0]["body"].get("expected_status") == "paused_auth"
            assert resume_requests[0]["body"].get("expected_execution_gen") == j_ui["execution_gen"]
            page.unroute(f"**/api/jobs/{j_ui['job_id']}/resume", _mock_cookies_resume)
            # Clear cookies uploaded for this sub-check
            page.request.delete(f"{base_url}/api/auth/youtube/cookies", headers={"Origin": base_url})
            # Restore job status for subsequent assertions
            with app.state.db.transaction() as con:
                app.state.db.update_job_in_tx(
                    con, j_ui["job_id"], j_ui["execution_gen"], status="completed_with_issues"
                )
            page.reload(wait_until="networkidle")
            page.click("#segCaptureCreator")
            page.wait_for_selector("#batchReportCard:not(.hidden)")

            # Filter pills on recent items table
            page.click("#pillFilterRetryable")
            page.wait_for_timeout(200)
            assert "Timeout Video" in page.inner_text("#itemsTableBody")
            page.click("#pillFilterSkipped")
            page.wait_for_timeout(200)
            assert "Members Only Video" in page.inner_text("#itemsTableBody")
            page.click("#pillFilterAll")
            page.wait_for_timeout(200)

            # YouTube three-state health lamp: expired cookies MUST show amber warning, NOT fake green
            auth_snap = app.state.youtube_auth_store.upload("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tUI_EXP_COOKIE\n")
            app.state.youtube_auth_store.mark_expired(auth_snap["cookies_sha256"], auth_snap["cookies_generation"])
            page.reload(wait_until="networkidle")
            assert "dot-warn" in (page.locator("#youtubeCapsuleDot").get_attribute("class") or "")
            assert "失效" in page.inner_text("#youtubeCapsuleText")

            # Verify EN mode clean on batch report & alignment
            page.click("#btnLangToggle")
            page.wait_for_timeout(200)
            page.click("#segCaptureCreator")
            assert "Batch Report" in page.inner_text("#batchReportTitle")
            _assert_topbar_clean("en-v110")
            page.click("#btnLangToggle")
            page.wait_for_timeout(150)

            # P1-05: Blank max_items form submission omits max_items (no 400 error)
            import json as _json
            captured_bodies: list[dict] = []
            def _mock_capture(route):
                try:
                    captured_bodies.append(_json.loads(route.request.post_data or "{}"))
                except Exception:
                    captured_bodies.append({})
                route.fulfill(
                    status=202,
                    content_type="application/json",
                    body=_json.dumps({
                        "ok": True,
                        "job": {
                            "job_id": "ui_blank_max_job",
                            "status": "completed",
                            "total_discovered": 1,
                            "succeeded_count": 1,
                            "skipped_existing_count": 0,
                            "skipped_permanent_count": 0,
                            "failed_retryable_count": 0,
                            "failed_fatal_count": 0,
                            "cancelled_count": 0,
                        },
                    }),
                )
            def _mock_job_detail(route):
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=_json.dumps({
                        "ok": True,
                        "job": {
                            "job_id": "ui_blank_max_job",
                            "status": "completed",
                            "total_discovered": 1,
                            "succeeded_count": 1,
                            "skipped_existing_count": 0,
                            "skipped_permanent_count": 0,
                            "failed_retryable_count": 0,
                            "failed_fatal_count": 0,
                            "cancelled_count": 0,
                        },
                        "items": [],
                        "total": 1,
                        "filtered_total": 1,
                        "offset": 0,
                        "limit": 50,
                    }),
                )
            page.route("**/api/jobs/capture", _mock_capture)
            page.route("**/api/jobs/ui_blank_max_job*", _mock_job_detail)
            page.fill("#creatorUrlInput", "https://www.youtube.com/@blankmaxdemo/videos")
            page.fill("#creatorMaxItems", "")
            page.click("#btnHarvestCreator")
            page.wait_for_timeout(400)
            assert len(captured_bodies) == 1
            assert "max_items" not in captured_bodies[0], f"Unexpected max_items sent: {captured_bodies[0]}"
            page.unroute("**/api/jobs/capture", _mock_capture)
            page.unroute("**/api/jobs/ui_blank_max_job*", _mock_job_detail)

            # Stage 5 R3: M06 state-button parity (queued hides pause; interrupted hides per-item retry)
            # and M02 pagination race guard (slow Job A page-2 response never overwrites Job B items)
            def _make_job(jid: str, st: str, total: int = 1, fail_ret: int = 0) -> dict:
                return {
                    "job_id": jid,
                    "status": st,
                    "total_discovered": total,
                    "succeeded_count": 0,
                    "skipped_existing_count": 0,
                    "skipped_permanent_count": 0,
                    "failed_retryable_count": fail_ret,
                    "failed_fatal_count": 0,
                    "cancelled_count": 0,
                    "archived": 0,
                    "discovery_complete": 1,
                }

            page.evaluate(
                """() => {
                    window.__r3_job_state = { active: 'queued' };
                }"""
            )
            def _mock_r3_jobs(route):
                u = route.request.url
                if "job_r3_a" in u and "page=2" in u:
                    time.sleep(0.35)
                    route.fulfill(
                        status=200, content_type="application/json",
                        body=_json.dumps({
                            "ok": True,
                            "job": _make_job("job_r3_a", "completed", total=100),
                            "items": [{"work_uid": "u_a2", "item_id": "item_A2", "title": "ITEM_A2_STALE", "status": "succeeded", "delivery_mode": "subtitle_direct"}],
                            "total": 100, "filtered_total": 100, "offset": 50, "limit": 50,
                        }),
                    )
                    return
                if "job_r3_a" in u:
                    route.fulfill(
                        status=200, content_type="application/json",
                        body=_json.dumps({
                            "ok": True,
                            "job": _make_job("job_r3_a", "completed", total=100),
                            "items": [{"work_uid": "u_a1", "item_id": "item_A1", "title": "ITEM_A1", "status": "succeeded", "delivery_mode": "subtitle_direct"}],
                            "total": 100, "filtered_total": 100, "offset": 0, "limit": 50,
                        }),
                    )
                    return
                if "job_r3_b" in u:
                    route.fulfill(
                        status=200, content_type="application/json",
                        body=_json.dumps({
                            "ok": True,
                            "job": _make_job("job_r3_b", "completed", total=1),
                            "items": [{"work_uid": "u_b1", "item_id": "item_B1", "title": "ITEM_B1_FRESH", "status": "succeeded", "delivery_mode": "subtitle_direct"}],
                            "total": 1, "filtered_total": 1, "offset": 0, "limit": 50,
                        }),
                    )
                    return
                if "job_r3_int" in u:
                    route.fulfill(
                        status=200, content_type="application/json",
                        body=_json.dumps({
                            "ok": True,
                            "job": _make_job("job_r3_int", "interrupted", total=1, fail_ret=1),
                            "items": [{"work_uid": "u_i1", "item_id": "item_I1", "title": "ITEM_I1", "status": "failed_retryable", "error_code": "NET_TIMEOUT"}],
                            "total": 1, "filtered_total": 1, "offset": 0, "limit": 50,
                        }),
                    )
                    return
                if "job_r3_q" in u:
                    route.fulfill(
                        status=200, content_type="application/json",
                        body=_json.dumps({
                            "ok": True,
                            "job": _make_job("job_r3_q", "queued", total=1),
                            "items": [], "total": 1, "filtered_total": 1, "offset": 0, "limit": 50,
                        }),
                    )
                    return
                route.continue_()

            def _mock_r3_retry_switch(route):
                target = route.request.headers.get("x-test-switch") or "job_r3_q"
                route.fulfill(
                    status=202, content_type="application/json",
                    body=_json.dumps({"ok": True, "job": _make_job(target, "queued" if target == "job_r3_q" else "completed", total=100 if target == "job_r3_a" else 1)}),
                )

            page.route("**/api/jobs/job_r3_*", _mock_r3_jobs)
            page.route("**/api/domains/*/retry_failed", _mock_r3_retry_switch)

            # Trigger queued job via domain retry mock
            page.click("#btnTopicRetryFailed")
            page.wait_for_timeout(200)
            assert page.locator("#btnJobPause").is_hidden(), "M06: queued job must hide Pause button"

            # Trigger Job A (total=100), expand detail, click next page (delayed 350ms), immediately switch to Job B
            page.unroute("**/api/domains/*/retry_failed", _mock_r3_retry_switch)
            page.route("**/api/domains/*/retry_failed", lambda rt: rt.fulfill(status=202, content_type="application/json", body=_json.dumps({"ok": True, "job": _make_job("job_r3_a", "completed", total=100)})))
            page.click("#btnTopicRetryFailed")
            page.wait_for_timeout(200)
            if page.locator("#batchItemsDetailPanel").is_hidden():
                page.click("#btnBatchToggleDetail")
                page.wait_for_timeout(200)
            page.click("#btnBatchNextPage")
            page.unroute("**/api/domains/*/retry_failed")
            page.route("**/api/domains/*/retry_failed", lambda rt: rt.fulfill(status=202, content_type="application/json", body=_json.dumps({"ok": True, "job": _make_job("job_r3_b", "completed", total=1)})))
            page.click("#btnTopicRetryFailed")
            page.wait_for_timeout(600)
            tbody_txt = page.locator("#batchItemsTableBody").inner_text()
            assert "ITEM_B1_FRESH" in tbody_txt and "ITEM_A2_STALE" not in tbody_txt, f"M02 race failed: {tbody_txt}"

            # M06: interrupted batch must hide per-item retry buttons and show Resume button
            page.unroute("**/api/domains/*/retry_failed")
            page.route("**/api/domains/*/retry_failed", lambda rt: rt.fulfill(status=202, content_type="application/json", body=_json.dumps({"ok": True, "job": _make_job("job_r3_int", "interrupted", total=1, fail_ret=1)})))
            page.click("#btnTopicRetryFailed")
            page.wait_for_timeout(250)
            assert page.locator("#btnJobResume").is_visible(), "M06: interrupted job must show Resume button"
            assert page.locator("[data-batch-retry-uid]").count() == 0, "M06: interrupted job must not show per-item retry buttons"

            page.unroute("**/api/jobs/job_r3_*", _mock_r3_jobs)
            page.unroute("**/api/domains/*/retry_failed")

            # M02 (poll vs page-switch): slow page-1 poll must NOT overwrite page-2 rows
            poll_release = {"hold": True, "hit": False}
            def _mock_m02_poll(route):
                u = route.request.url
                if "page=1" in u and poll_release["hold"]:
                    poll_release["hit"] = True
                    import time as _t
                    _t.sleep(0.45)
                    route.fulfill(
                        status=200, content_type="application/json",
                        body=_json.dumps({
                            "ok": True,
                            "job": _make_job("job_m02_race", "running", total=100),
                            "items": [{"work_uid": "u_p1", "item_id": "p1", "title": "STALE_PAGE_1_POLL", "status": "succeeded", "delivery_mode": "subtitle_direct"}],
                            "total": 100, "filtered_total": 100, "offset": 0, "limit": 50,
                        }),
                    )
                    return
                route.fulfill(
                    status=200, content_type="application/json",
                    body=_json.dumps({
                        "ok": True,
                        "job": _make_job("job_m02_race", "running", total=100),
                        "items": [{"work_uid": "u_p2", "item_id": "p2", "title": "FRESH_PAGE_2_CLICK", "status": "succeeded", "delivery_mode": "subtitle_direct"}],
                        "total": 100, "filtered_total": 100, "offset": 50, "limit": 50,
                    }),
                )

            page.route("**/api/jobs/job_m02_race*", _mock_m02_poll)
            page.route("**/api/domains/*/retry_failed", lambda rt: rt.fulfill(status=202, content_type="application/json", body=_json.dumps({"ok": True, "job": _make_job("job_m02_race", "running", total=100)})))
            page.click("#btnTopicRetryFailed")
            page.wait_for_timeout(120)
            if page.locator("#batchItemsDetailPanel").is_hidden():
                page.click("#btnBatchToggleDetail")
                page.wait_for_timeout(80)
            # Switch to page 2 while page-1 poll is still in flight
            page.click("#btnBatchNextPage")
            page.wait_for_timeout(700)
            m02_txt = page.locator("#batchItemsTableBody").inner_text()
            assert "FRESH_PAGE_2_CLICK" in m02_txt and "STALE_PAGE_1_POLL" not in m02_txt, f"M02 poll race: {m02_txt}"
            page.unroute("**/api/domains/*/retry_failed")

            # M04 (frontend guard): clicking Discard when currentSuspendedTaskId is empty sends ZERO DELETE requests
            del_hits = []
            page.route("**/api/tasks/suspended*", lambda rt: (del_hits.append(rt.request.method) or rt.continue_()) if rt.request.method == "DELETE" else rt.continue_())
            page.evaluate("""() => {
                const b = document.getElementById('suspendedBanner');
                if (b) b.classList.remove('hidden');
            }""")
            page.click("#btnBannerDiscard")
            page.wait_for_timeout(150)
            assert del_hits == [], f"M04: blank discard sent DELETE request: {del_hits}"
            page.unroute("**/api/tasks/suspended*")
            # Stop main-page mock poll timer before switching to secondary browser contexts
            page.goto("about:blank")
            page.unroute("**/api/jobs/job_m02_race*", _mock_m02_poll)

            # M09 & N02: separate fresh page tests for hung bridge failure notify and post-ready panel 500
            ctx_m09 = browser.new_context(viewport={"width": 1280, "height": 800})
            p_m09 = ctx_m09.new_page()
            p_m09.add_init_script("""
                window.__bootFailedCalls = 0;
                window.pywebview = {
                    api: {
                        get_capabilities: () => new Promise(() => {}),
                        notify_ui_boot_failed: () => { window.__bootFailedCalls += 1; return new Promise(() => {}); }
                    }
                };
            """)
            p_m09.goto(f"{base_url}/", wait_until="domcontentloaded")
            p_m09.wait_for_timeout(7200)
            assert p_m09.evaluate("() => window.__bootFailedCalls") >= 1
            # Verify UI toast appeared (meaning initDesktopBridge resolved instead of hanging forever)
            assert p_m09.locator("#toast").is_visible()
            ctx_m09.close()

            ctx_n02 = browser.new_context(viewport={"width": 1280, "height": 800})
            p_n02 = ctx_n02.new_page()
            p_n02.add_init_script("""
                window.__readyCalls = 0;
                window.__failedCalls = 0;
                window.pywebview = {
                    api: {
                        get_capabilities: () => Promise.resolve({ ok: true, desktop: true, fts5_enabled: true }),
                        get_session_token: () => Promise.resolve('tok_n02_dummy'),
                        notify_ui_ready: () => { window.__readyCalls += 1; return Promise.resolve({ ok: true }); },
                        notify_ui_boot_failed: () => { window.__failedCalls += 1; return Promise.resolve({ ok: true }); }
                    }
                };
            """)
            p_n02.route("**/api/items*", lambda rt: rt.fulfill(status=500, content_type="application/json", body='{"error":"panel boom"}'))
            p_n02.goto(f"{base_url}/", wait_until="domcontentloaded")
            p_n02.wait_for_timeout(800)
            n02_res = p_n02.evaluate("() => ({ ready: window.__readyCalls, failed: window.__failedCalls })")
            assert n02_res["ready"] == 1 and n02_res["failed"] == 0, f"N02 failed: {n02_res}"
            ctx_n02.close()

            # M02 cross-Job regression: late poll from Job A arriving after switching to Job B must NOT hijack activeJobId or cancel target
            ctx_m02x = browser.new_context(viewport={"width": 1280, "height": 800})
            p_m02x = ctx_m02x.new_page()
            cancelled_targets = []
            def _mock_m02x_jobs(route):
                u = route.request.url
                if route.request.method == "POST" and "/cancel" in u:
                    cancelled_targets.append(u)
                    route.fulfill(status=200, content_type="application/json", body=_json.dumps({"ok": True, "job": _make_job("job_m02x_b", "cancelled", total=1)}))
                    return
                if "job_m02x_a" in u:
                    import time as _t
                    _t.sleep(0.45)
                    route.fulfill(
                        status=200, content_type="application/json",
                        body=_json.dumps({
                            "ok": True,
                            "job": _make_job("job_m02x_a", "running", total=1),
                            "items": [{"work_uid": "u_a", "item_id": "a1", "title": "CROSS_STALE_A", "status": "running"}],
                            "total": 1, "filtered_total": 1, "offset": 0, "limit": 50,
                        }),
                    )
                    return
                if "job_m02x_b" in u:
                    route.fulfill(
                        status=200, content_type="application/json",
                        body=_json.dumps({
                            "ok": True,
                            "job": _make_job("job_m02x_b", "running", total=1),
                            "items": [{"work_uid": "u_b", "item_id": "b1", "title": "CROSS_FRESH_B", "status": "running"}],
                            "total": 1, "filtered_total": 1, "offset": 0, "limit": 50,
                        }),
                    )
                    return
                if "status=interrupted" in u:
                    route.fulfill(status=200, content_type="application/json", body=_json.dumps({"ok": True, "jobs": [_make_job("job_m02x_b", "interrupted", total=1)]}))
                    return
                route.continue_()
            p_m02x.route("**/api/jobs*", _mock_m02x_jobs)
            p_m02x.route("**/api/domains/*/retry_failed", lambda rt: rt.fulfill(status=202, content_type="application/json", body=_json.dumps({"ok": True, "job": _make_job("job_m02x_a", "running", total=1)})))
            p_m02x.goto(f"{base_url}/", wait_until="networkidle")
            p_m02x.click("#btnOnboardSkip") if p_m02x.locator("#btnOnboardSkip").is_visible() else None
            p_m02x.click('[data-tab="capture"]')
            p_m02x.click("#segCaptureCreator")
            p_m02x.click("#btnTopicRetryFailed")
            p_m02x.wait_for_timeout(120)
            # Switch via recovery jump button to Job B while Job A's poll is still in flight
            if p_m02x.locator("#recoveryAlertBanner").is_visible():
                p_m02x.click("#btnRecoveryJump")
            p_m02x.wait_for_timeout(650)
            # Cancel button must target Job B, never stale Job A
            if p_m02x.locator("#btnJobCancel").is_visible():
                p_m02x.click("#btnJobCancel")
                p_m02x.wait_for_timeout(150)
                assert all("job_m02x_a" not in t for t in cancelled_targets), f"M02 cross-job hijack: {cancelled_targets}"
            ctx_m02x.close()

            browser.close()
    finally:
        server.should_exit = True
        srv_thread.join(timeout=5)

    assert page_errors == [], f"pageerror: {page_errors}"
    assert console_errors == [], f"console.error: {console_errors}"
    assert http_500s == [], f"HTTP 500s: {http_500s}"


def test_ui_playwright_desktop_shell_zero_scrollbars(tmp_path: Path) -> None:
    """App-shell fixed topbar/tabs, zero scrollbars on initial tabs, <=710px height, and scrollable long list."""
    import json as _json

    user_data = tmp_path / "ud_shell"
    paths = build_runtime_paths(user_data_dir=user_data)
    paths.ensure_dirs()
    app = create_app(runtime_paths=paths)
    port = _pick_free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    srv_thread = threading.Thread(target=server.run, daemon=True)
    srv_thread.start()
    for _ in range(50):
        if server.started:
            break
        time.sleep(0.1)
    assert server.started

    page_errors: list[str] = []
    console_errors: list[str] = []
    base_url = f"http://127.0.0.1:{port}"

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True, chromium_sandbox=True)
            context = browser.new_context(viewport={"width": 1400, "height": 880}, locale="zh-CN")
            page = context.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
            )

            page.goto(base_url, wait_until="networkidle")
            if page.locator("#onboardingModal:not(.hidden)").is_visible():
                page.click("#btnOnboardSkip")
                page.wait_for_selector("#onboardingModal", state="hidden")
            page.wait_for_timeout(150)

            for vp in (
                {"width": 1400, "height": 920},
                {"width": 1400, "height": 880},
                {"width": 1280, "height": 780},
                {"width": 1920, "height": 1000},
            ):
                page.set_viewport_size(vp)
                page.wait_for_timeout(120)
                for tab_key in ("capture", "distill", "library"):
                    page.click(f'button.tab[data-tab="{tab_key}"]')
                    page.wait_for_timeout(140)
                    metrics = page.evaluate(
                        """(tk) => {
                            const doc = document.documentElement;
                            const ws = document.getElementById('workspaceScroll');
                            const main = document.querySelector('main.container');
                            const panel = document.getElementById(`tab-${tk}`);
                            const cs = getComputedStyle(main);
                            const wsr = ws.getBoundingClientRect();
                            const contentH = Math.round(
                                panel.getBoundingClientRect().height +
                                parseFloat(cs.paddingTop || '0') +
                                parseFloat(cs.paddingBottom || '0')
                            );
                            return {
                                docSH: doc.scrollHeight,
                                docCH: doc.clientHeight,
                                docSW: doc.scrollWidth,
                                docCW: doc.clientWidth,
                                wsSH: ws.scrollHeight,
                                wsCH: ws.clientHeight,
                                wsSW: ws.scrollWidth,
                                wsCW: ws.clientWidth,
                                contentH,
                                wsBottom: Math.round(wsr.bottom),
                            };
                        }""",
                        tab_key,
                    )
                    tag = f"{vp['width']}x{vp['height']}:{tab_key}"
                    assert metrics["docSH"] <= metrics["docCH"], f"[{tag}] outer vertical scroll: {metrics}"
                    assert metrics["docSW"] <= metrics["docCW"], f"[{tag}] outer horiz scroll: {metrics}"
                    assert metrics["wsSH"] <= metrics["wsCH"], f"[{tag}] workspace vertical scroll: {metrics}"
                    assert metrics["wsSW"] <= metrics["wsCW"], f"[{tag}] workspace horiz scroll: {metrics}"
                    assert metrics["contentH"] <= 710, f"[{tag}] initial main content taller than 710px: {metrics}"

                    if tab_key == "capture":
                        cap_geo = page.evaluate(
                            """() => {
                                const ws = document.getElementById('workspaceScroll');
                                const brand = document.querySelector('.brand').getBoundingClientRect().left;
                                const tab = document.querySelector('button.tab').getBoundingClientRect().left;
                                const card = document.querySelector('#tab-capture .card').getBoundingClientRect().left;
                                const recentCard = document.querySelectorAll('#tab-capture .card')[1].getBoundingClientRect();
                                return {
                                    brand,
                                    tab,
                                    card,
                                    recentBottom: recentCard.bottom,
                                    wsBottom: ws.getBoundingClientRect().bottom,
                                };
                            }"""
                        )
                        assert abs(cap_geo["brand"] - cap_geo["tab"]) <= 2.0, f"[{tag}] align drift: {cap_geo}"
                        assert abs(cap_geo["brand"] - cap_geo["card"]) <= 2.0, f"[{tag}] align drift: {cap_geo}"
                        assert cap_geo["recentBottom"] <= cap_geo["wsBottom"] + 1, (
                            f"[{tag}] recent records card clipped below fold: {cap_geo}"
                        )
                        # v1.1.2: verify #youtubeModal opens cleanly with zero horizontal overflow at key viewports
                        if (vp["width"], vp["height"]) in ((1400, 880), (1280, 780)):
                            page.click("#btnYoutubeCapsule")
                            page.wait_for_selector("#youtubeModal:not(.hidden)")
                            yt_geo = page.evaluate(
                                """() => {
                                    const card = document.querySelector('#youtubeModal .modal-card');
                                    const doc = document.documentElement;
                                    return { cardSW: card.scrollWidth, cardCW: card.clientWidth, docSW: doc.scrollWidth, docCW: doc.clientWidth };
                                }"""
                            )
                            assert yt_geo["cardSW"] <= yt_geo["cardCW"] + 1, f"[{tag}] youtubeModal horiz overflow: {yt_geo}"
                            assert yt_geo["docSW"] <= yt_geo["docCW"] + 1, f"[{tag}] page horiz overflow with youtubeModal: {yt_geo}"
                            page.click("#btnCloseYoutubeModal")
                            page.wait_for_selector("#youtubeModal", state="hidden")

            # Verify #singleNoteInput compact default height (38-42px), focus expand, blur collapse, and free_note/multiline
            page.set_viewport_size({"width": 1280, "height": 780})
            page.click('button.tab[data-tab="capture"]')
            page.wait_for_timeout(120)
            note_h_idle = page.evaluate("() => Math.round(document.getElementById('singleNoteInput').getBoundingClientRect().height)")
            assert 38 <= note_h_idle <= 42, f"Expected compact singleNoteInput 38-42px, got {note_h_idle}"
            page.click("#singleNoteInput")
            page.wait_for_timeout(220)
            note_h_focus = page.evaluate("() => Math.round(document.getElementById('singleNoteInput').getBoundingClientRect().height)")
            assert note_h_focus >= 76, f"Expected focused singleNoteInput expanded, got {note_h_focus}"
            page.click("#brandHome")
            page.wait_for_timeout(220)
            note_h_blur = page.evaluate("() => Math.round(document.getElementById('singleNoteInput').getBoundingClientRect().height)")
            assert 38 <= note_h_blur <= 42, f"Expected blurred empty singleNoteInput collapsed, got {note_h_blur}"
            page.select_option("#singlePerspectiveSelect", "free_note")
            page.wait_for_timeout(220)
            assert page.locator("#singleNoteInput").get_attribute("rows") == "4"
            assert page.evaluate("() => Math.round(document.getElementById('singleNoteInput').getBoundingClientRect().height)") >= 76
            page.select_option("#singlePerspectiveSelect", "domain_lens")
            page.wait_for_timeout(220)
            assert page.locator("#singleNoteInput").get_attribute("rows") == "1"
            page.fill("#singleNoteInput", "line1\nline2")
            page.click("#brandHome")
            page.wait_for_timeout(220)
            assert page.evaluate("() => Math.round(document.getElementById('singleNoteInput').getBoundingClientRect().height)") >= 76
            page.fill("#singleNoteInput", "")
            page.click("#brandHome")
            page.wait_for_timeout(220)

            # Inject 30 items and verify internal workspace scrolls while topbar & tabs stay pinned
            mock_items = [
                {
                    "work_uid": f"uid_scroll_{i:02d}",
                    "item_id": f"scroll_{i:02d}",
                    "title": f"Scroll Test Item {i:02d}",
                    "domain": "general",
                    "platform": "douyin",
                    "content_type": "speech_standard",
                    "delivery_mode": "subtitle_direct",
                    "status": "succeeded",
                }
                for i in range(30)
            ]
            page.route(
                "**/api/items*",
                lambda rt: rt.fulfill(
                    status=200,
                    content_type="application/json",
                    body=_json.dumps({"items": mock_items, "total": len(mock_items)}),
                ),
            )
            page.click("#btnRefreshItems")
            page.wait_for_timeout(250)
            scroll_check = page.evaluate(
                """() => {
                    const doc = document.documentElement;
                    const ws = document.getElementById('workspaceScroll');
                    const topBefore = Math.round(document.querySelector('.topbar').getBoundingClientRect().top);
                    const tabsBefore = Math.round(document.querySelector('.tabs').getBoundingClientRect().top);
                    ws.scrollTop = 260;
                    const topAfter = Math.round(document.querySelector('.topbar').getBoundingClientRect().top);
                    const tabsAfter = Math.round(document.querySelector('.tabs').getBoundingClientRect().top);
                    return {
                        docSH: doc.scrollHeight,
                        docCH: doc.clientHeight,
                        wsSH: ws.scrollHeight,
                        wsCH: ws.clientHeight,
                        wsScrollTop: ws.scrollTop,
                        topDrift: Math.abs(topAfter - topBefore),
                        tabsDrift: Math.abs(tabsAfter - tabsBefore),
                    };
                }"""
            )
            assert scroll_check["wsSH"] > scroll_check["wsCH"], f"Expected inner workspace scrollable: {scroll_check}"
            assert scroll_check["docSH"] <= scroll_check["docCH"], f"Outer document must not scroll: {scroll_check}"
            assert scroll_check["wsScrollTop"] >= 200, f"Inner workspace failed to scroll: {scroll_check}"
            assert scroll_check["topDrift"] <= 1 and scroll_check["tabsDrift"] <= 1, (
                f"Topbar/tabs moved during scroll: {scroll_check}"
            )
            page.unroute("**/api/items*")

            # v1.1.3: GPU chip short/long/fallback end-to-end via real /api/system/status reload (no manual DOM writes)
            page.set_default_timeout(10000)

            def _make_status_payload(gpu_name: str, effective_device: str, cuda_ready: bool, runtime_missing: bool) -> str:
                return _json.dumps({
                    "hardware": {
                        "requested_mode": "auto",
                        "effective_device": effective_device,
                        "gpu_present": True,
                        "gpu_name": gpu_name,
                        "vram_total_mb": 16384,
                        "vram_free_mb": 14200,
                        "cuda_ready": cuda_ready,
                        "cuda_runtime_missing": runtime_missing,
                        "cuda_detail": "missing cublas64_12.dll" if runtime_missing else "ctranslate2 CUDA ready",
                        "warning": "",
                    },
                    "disk": {"free_gb": 100, "total_gb": 500, "min_free_disk_gb": 2, "low": False},
                    "task": {"status": "idle", "message": ""},
                    "active_pids": [],
                    "active_ops": [],
                    "unsettled_drain_jobs": [],
                    "db_summary": {"total_works": 0},
                    "network_summary": {
                        "douyin_direct_ipv4": True,
                        "youtube_proxy_configured": False,
                        "llm_proxy_configured": False,
                        "model_mirror": "hf-mirror",
                    },
                    "vlm_enabled": False,
                    "suspended_task": None,
                })

            for vp in ({"width": 1400, "height": 880}, {"width": 1280, "height": 780}):
                page.set_viewport_size(vp)
                # (a) Short model: RTX 4060 Ti
                page.route(
                    "**/api/system/status",
                    lambda rt: rt.fulfill(
                        status=200,
                        content_type="application/json",
                        body=_make_status_payload("NVIDIA GeForce RTX 4060 Ti", "cuda", True, False),
                    ),
                )
                page.reload(wait_until="networkidle")
                page.wait_for_function("() => document.getElementById('chipGpu').textContent.includes('RTX 4060 Ti')")
                short_txt = page.locator("#chipGpu").inner_text()
                short_title = page.locator("#chipGpu").get_attribute("title") or ""
                assert "CUDA · RTX 4060 Ti" in short_txt, f"Unexpected short GPU chip: {short_txt!r}"
                assert "NVIDIA GeForce RTX 4060 Ti" in short_title and "14200" in short_title and "16384" in short_title
                page.unroute("**/api/system/status")

                # (b) Ultra-long model: single-row zero wrap, zero overflow
                page.route(
                    "**/api/system/status",
                    lambda rt: rt.fulfill(
                        status=200,
                        content_type="application/json",
                        body=_make_status_payload(
                            "NVIDIA GeForce RTX 5090 Laptop GPU Ultra Long Edition",
                            "cuda",
                            True,
                            False,
                        ),
                    ),
                )
                page.reload(wait_until="networkidle")
                page.wait_for_function("() => document.getElementById('chipGpu').textContent.includes('RTX 5090')")
                geo_gpu = page.evaluate(
                    """() => {
                        const chip = document.getElementById('chipGpu');
                        const tb = document.querySelector('.topbar-inner');
                        const cr = chip.getBoundingClientRect();
                        const tr = tb.getBoundingClientRect();
                        return {
                            chipText: chip.textContent,
                            chipH: cr.height,
                            chipW: cr.width,
                            tbScrollW: tb.scrollWidth,
                            tbClientW: tb.clientWidth,
                            docScrollW: document.documentElement.scrollWidth,
                            docClientW: document.documentElement.clientWidth,
                            chipRightInBar: cr.right <= tr.right + 1,
                        };
                    }"""
                )
                assert geo_gpu["chipH"] <= 34, f"chipGpu wrapped at {vp}: {geo_gpu}"
                assert geo_gpu["chipW"] <= 192, f"chipGpu exceeded max-width at {vp}: {geo_gpu}"
                assert geo_gpu["tbScrollW"] <= geo_gpu["tbClientW"] + 1, f"topbar overflow at {vp}: {geo_gpu}"
                assert geo_gpu["docScrollW"] <= geo_gpu["docClientW"] + 1, f"doc overflow at {vp}: {geo_gpu}"
                assert geo_gpu["chipRightInBar"], f"chipGpu clipped outside topbar at {vp}: {geo_gpu}"
                page.unroute("**/api/system/status")

            # (c) CUDA DLL missing fallback: CPU chip + CUDA 12 fallback tooltip
            page.route(
                "**/api/system/status",
                lambda rt: rt.fulfill(
                    status=200,
                    content_type="application/json",
                    body=_make_status_payload("NVIDIA GeForce RTX 4060 Ti", "cpu", False, True),
                ),
            )
            page.reload(wait_until="networkidle")
            page.wait_for_function("() => document.getElementById('chipGpu').textContent.includes('CPU')")
            fb_txt = page.locator("#chipGpu").inner_text()
            fb_title = page.locator("#chipGpu").get_attribute("title") or ""
            assert "CPU" in fb_txt
            assert "NVIDIA GeForce RTX 4060 Ti" in fb_title and "CUDA 12" in fb_title
            page.unroute("**/api/system/status")

            # v1.1.3: Chinese/English i18n keys remain 100% symmetric
            i18n_diff = page.evaluate(
                """() => {
                    const zh = Object.keys(window.YB_I18N['zh-CN'] || {}).sort();
                    const en = Object.keys(window.YB_I18N['en'] || {}).sort();
                    return {
                        missingInEn: zh.filter(k => !en.includes(k)),
                        missingInZh: en.filter(k => !zh.includes(k)),
                    };
                }"""
            )
            assert i18n_diff["missingInEn"] == [] and i18n_diff["missingInZh"] == [], f"i18n asymmetry: {i18n_diff}"

            # v1.1.3: Recent records & batch report detail render localized readable errors (never bare UNCLASSIFIED_ERROR)
            page.route(
                "**/api/items*",
                lambda rt: rt.fulfill(
                    status=200,
                    content_type="application/json",
                    body=_json.dumps({
                        "items": [
                            {
                                "work_uid": "youtube:general:single:_singles:errdemo1",
                                "item_id": "errdemo1",
                                "title": "Error Demo Item",
                                "domain": "general",
                                "platform": "youtube",
                                "content_type": "speech_standard",
                                "delivery_mode": "",
                                "status": "failed_fatal",
                                "error_code": "UNCLASSIFIED_ERROR",
                                "error_message": "UNCLASSIFIED_ERROR: sample diagnostic excerpt",
                            }
                        ]
                    }),
                ),
            )
            page.click("#btnRefreshItems")
            page.wait_for_timeout(200)
            err_txt = page.locator("#itemsTableBody").inner_text()
            assert "采集处理出现异常" in err_txt, f"Expected localized error explanation, got: {err_txt!r}"
            assert err_txt.strip() != "UNCLASSIFIED_ERROR"
            assert "sample diagnostic excerpt" in err_txt
            page.unroute("**/api/items*")

            page.route(
                "**/api/jobs/recent*",
                lambda rt: rt.fulfill(
                    status=200,
                    content_type="application/json",
                    body=_json.dumps({
                        "job": {
                            "job_id": "v113_err_job",
                            "platform": "youtube",
                            "domain": "general",
                            "status": "completed_with_issues",
                            "total_discovered": 3,
                            "succeeded_count": 0,
                            "skipped_existing_count": 0,
                            "skipped_permanent_count": 0,
                            "failed_retryable_count": 1,
                            "failed_fatal_count": 2,
                            "pending_count": 0,
                            "running_count": 0,
                            "paused_auth_count": 0,
                            "interrupted_count": 0,
                            "cancelled_count": 0,
                            "execution_gen": 1,
                        }
                    }),
                ),
            )
            page.route(
                "**/api/jobs/v113_err_job*",
                lambda rt: rt.fulfill(
                    status=200,
                    content_type="application/json",
                    body=_json.dumps({
                        "job": {
                            "job_id": "v113_err_job",
                            "platform": "youtube",
                            "domain": "general",
                            "status": "completed_with_issues",
                            "total_discovered": 3,
                            "succeeded_count": 0,
                            "skipped_existing_count": 0,
                            "skipped_permanent_count": 0,
                            "failed_retryable_count": 1,
                            "failed_fatal_count": 2,
                            "pending_count": 0,
                            "running_count": 0,
                            "paused_auth_count": 0,
                            "interrupted_count": 0,
                            "cancelled_count": 0,
                            "execution_gen": 1,
                        },
                        "items": [
                            {"work_uid": "u1", "item_id": "i1", "title": "FmtErr", "status": "failed_retryable", "error_code": "YT_FORMAT_UNAVAILABLE", "error_message": "Requested format is not available"},
                            {"work_uid": "u2", "item_id": "i2", "title": "JscErr", "status": "failed_fatal", "error_code": "YT_JS_CHALLENGE_FAILED", "error_message": "n challenge solving failed"},
                            {"work_uid": "u3", "item_id": "i3", "title": "UnclErr", "status": "failed_fatal", "error_code": "UNCLASSIFIED_ERROR", "error_message": "UNCLASSIFIED_ERROR: trace snippet"},
                        ],
                        "total": 3,
                        "page": 1,
                        "limit": 20,
                    }),
                ),
            )
            page.reload(wait_until="networkidle")
            if page.locator("#btnBatchToggleDetail").is_visible():
                page.click("#btnBatchToggleDetail")
                page.wait_for_selector("#batchItemsDetailPanel:not(.hidden)")
                batch_txt = page.locator("#batchItemsTableBody").inner_text()
                assert "暂无法解析可用音视频流" in batch_txt, f"Missing YT_FORMAT_UNAVAILABLE text: {batch_txt!r}"
                assert "JS 挑战求解组件未就绪" in batch_txt, f"Missing YT_JS_CHALLENGE_FAILED text: {batch_txt!r}"
                assert "采集处理出现异常" in batch_txt, f"Missing UNCLASSIFIED_ERROR text: {batch_txt!r}"
                assert "trace snippet" in batch_txt
            page.unroute("**/api/jobs/recent*")
            page.unroute("**/api/jobs/v113_err_job*")

            browser.close()
    finally:
        server.should_exit = True
        srv_thread.join(timeout=5)

    assert page_errors == [], f"pageerror: {page_errors}"
    assert console_errors == [], f"console.error: {console_errors}"
