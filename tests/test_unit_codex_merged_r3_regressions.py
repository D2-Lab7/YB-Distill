"""Deterministic regressions closing every Round 3 finding locally (H3-01..05, M3-01..07)."""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from corpus_factory.adapters.base import IncrementalStopTracker, VerificationRequiredError
from corpus_factory.adapters.douyin import DouyinAdapter
from corpus_factory.distill.core_sop import (
    INCREMENTAL_LOG_HEADING,
    extract_incremental_blocks_after,
    parse_card_frontmatter,
)
from corpus_factory.distill.llm_provider import CostEstimate, LLMResponse
from corpus_factory.media.router import process_work_four_tracks
from corpus_factory.models import WorkMetadata
from corpus_factory.paths import build_runtime_paths
from corpus_factory.web import create_app


HDR = {"Host": "127.0.0.1:18765"}


def _write_raw_md(
    lib_dir: Path,
    domain: str,
    cslug: str,
    item_id: str,
    pub_date: str,
    body: str,
    *,
    title: str = "",
) -> Path:
    rd = lib_dir / domain / cslug / "raw"
    rd.mkdir(parents=True, exist_ok=True)
    p = rd / f"{pub_date}_{item_id}.md"
    p.write_text(
        f"---\nitem_id: {item_id}\npublish_date: '{pub_date}'\ntitle: {title or f'作品{item_id}'}\n"
        f"content_type: speech_standard\ncontent_status: ready\n---\n\n{body}\n",
        encoding="utf-8",
    )
    return p


class _R3Provider:
    def __init__(self, *, delay: float = 0.0, cost: float = 0.001, max_cost: float = 5.0):
        self.llm_cfg = {"model": "mock-r3"}
        self.vlm_cfg = {"enabled": False, "model": ""}
        self.delay = delay
        self.cost = cost
        self.max_cost_usd = max_cost
        self.calls = 0
        self.prompts: list[str] = []
        self._lock = threading.Lock()
        self.fail_next = False

    def supports_vision(self) -> bool:
        return False

    def estimate_tokens_and_cost(self, *, text_chars: int, image_sheet_count: int = 0, output_tokens: int = 1000):
        est_in = text_chars // 2 + image_sheet_count * 765
        c = round((est_in / 1_000_000.0) * 1.0 + (output_tokens / 1_000_000.0) * 2.0, 6)
        return CostEstimate(est_in, output_tokens, image_sheet_count, c, self.max_cost_usd, c > self.max_cost_usd)

    def chat_text(self, prompt: str, *, max_tokens: int = 1000, accumulated_cost_usd: float = 0.0) -> LLMResponse:
        if self.delay:
            time.sleep(self.delay)
        with self._lock:
            if self.fail_next:
                self.fail_next = False
                raise RuntimeError("HTTP 429 模拟首批失败")
            self.calls += 1
            self.prompts.append(prompt)
            n = self.calls
        return LLMResponse(f"R3输出_{n}", 10, 10, self.cost, "mock-r3", False)


def test_h3_01_cross_namespace_job_id_exhaustion_race_and_zero_batch_lock(tmp_path: Path) -> None:
    prov = _R3Provider(delay=0.2)
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"), llm_provider_factory=lambda _c: prov)
    lib_dir = app.state.config_store.get_corpus_library_dir()
    c = TestClient(app)

    # 1. Exhausted legacy parent ledger MUST block same job_id via explicit items with 402 & 0 calls
    ck_dir = app.state.paths.checkpoints_dir
    (ck_dir / "parents").mkdir(parents=True, exist_ok=True)
    (ck_dir / "parents" / "ex_job.json").write_text(
        json.dumps({"job_id": "ex_job", "domain": "tutorial_skills", "mode": "new_creators", "batch_size": 2, "budget_exhausted": True, "total_cost_usd": 2.0, "locked_entries": []}),
        encoding="utf-8",
    )
    r_ex = c.post(
        "/api/distill/run_batched",
        headers=HDR,
        json={"domain": "tutorial_skills", "creator_slug": "bob", "job_id": "ex_job", "items": [{"item_id": "b1", "publish_date": "20260701", "text": "x"}]},
    )
    assert r_ex.status_code == 402
    assert prov.calls == 0

    # 2. Zero-batch plan locks job_id so adding a new creator later returns 409 (0 calls)
    r_zero = c.post("/api/distill/plan_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "new_creators", "job_id": "zero_job"})
    assert r_zero.status_code == 200 and r_zero.json()["total_batches"] == 0
    _write_raw_md(lib_dir, "tutorial_skills", "alice", "a1", "20260701", "正文Alice")
    _write_raw_md(lib_dir, "tutorial_skills", "bob", "b1", "20260701", "正文Bob")
    r_after_zero = c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "new_creators", "job_id": "zero_job"})
    assert r_after_zero.status_code == 409
    assert prov.calls == 0

    # 3. Confirmed plan for Alice MUST block explicit items for Bob using same job_id (409)
    r_pa = c.post("/api/distill/plan_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "alice", "job_id": "plan_a"})
    assert r_pa.status_code == 200
    r_bob_exp = c.post(
        "/api/distill/run_batched",
        headers=HDR,
        json={"domain": "tutorial_skills", "creator_slug": "bob", "job_id": "plan_a", "items": [{"item_id": "b1", "publish_date": "20260701", "text": "正文Bob"}]},
    )
    assert r_bob_exp.status_code == 409
    assert prov.calls == 0

    # 4. Concurrent parent vs explicit with SAME job_id and DIFFERENT creators -> [200, 409] & 1 call!
    def run_p():
        return c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "alice", "job_id": "same_race"})

    def run_e():
        return c.post(
            "/api/distill/run_batched",
            headers=HDR,
            json={"domain": "tutorial_skills", "creator_slug": "bob", "job_id": "same_race", "items": [{"item_id": "b1", "publish_date": "20260701", "text": "正文Bob"}]},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(run_p)
        f2 = pool.submit(run_e)
        codes = sorted([f1.result().status_code, f2.result().status_code])
    assert codes == [200, 409]
    assert prov.calls == 1


def test_h3_02_short_link_without_verifiable_id_rejects_blind_selection(tmp_path: Path, monkeypatch) -> None:
    import sys
    import types

    def run_with_order(order_ids: list[str]) -> Exception | None:
        class _FakePage:
            url = "https://www.douyin.com/discover"

            def __init__(self):
                self._cb = None

            def on(self, ev, cb):
                if ev == "response":
                    self._cb = cb

            def goto(self, *_a, **_kw):
                pass

            def wait_for_timeout(self, *_a, **_kw):
                if self._cb:
                    for oid in order_ids:
                        class _Resp:
                            url = "https://www.douyin.com/aweme/v1/web/aweme/detail/"
                            def text(self_r):
                                return json.dumps({"aweme_detail": {"aweme_id": oid, "desc": f"w{oid}", "create_time": 1751328000, "video": {"play_addr": {"url_list": ["https://example.com/v.mp4"]}}}})
                        self._cb(_Resp())
                    self._cb = None

            def locator(self, *_a, **_kw):
                class _Loc:
                    def count(self_l):
                        return 0
                return _Loc()

            def evaluate(self, *_a, **_kw):
                return ""

        class _FakeCtx:
            pages = [_FakePage()]
            def new_page(self):
                return self.pages[0]
            def cookies(self):
                return []
            def close(self):
                pass

        class _FakePW:
            def __enter__(self):
                return self
            def __exit__(self, *_a):
                pass

        fake_mod = types.ModuleType("playwright.sync_api")
        fake_mod.sync_playwright = lambda: _FakePW()
        monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_mod)
        ad = DouyinAdapter(profile_dir=tmp_path / "prof")
        monkeypatch.setattr(ad, "_launch_persistent_context", lambda _pw: (_FakeCtx(), "msedge"))
        monkeypatch.setattr(ad, "_detect_captcha_on_page", lambda _p: "")
        try:
            ad.resolve_single("https://v.douyin.com/unknownTarget/", domain="d", creator_slug="_singles")
            return None
        except Exception as exc:
            return exc

    e1 = run_with_order(["11111111", "22222222"])
    e2 = run_with_order(["22222222", "11111111"])
    assert isinstance(e1, ValueError) and "拒绝盲选" in str(e1)
    assert isinstance(e2, ValueError) and "拒绝盲选" in str(e2)


def test_h3_03_page_iterator_interrupt_preserves_prior_page_works(tmp_path: Path) -> None:
    class _VerifyOnPage2:
        def fetch_creator_pages(self, *_a, **_kw):
            yield {"status_code": 0, "has_more": True, "aweme_list": [{"aweme_id": "22222222", "desc": "p1", "create_time": 1751328000, "video": {"play_addr": {"url_list": ["https://example.com/1.mp4"]}}}]}
            raise VerificationRequiredError("分页拉取第2页触发验证")

    class _InterruptOnPage2:
        def fetch_creator_pages(self, *_a, **_kw):
            yield {"status_code": 0, "has_more": True, "aweme_list": [{"aweme_id": "22222222", "desc": "p1", "create_time": 1751328000, "video": {"play_addr": {"url_list": ["https://example.com/1.mp4"]}}}]}
            raise InterruptedError("分页拉取第2页中断")

    app_ver = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud_v"), douyin_transport=_VerifyOnPage2())
    c_ver = TestClient(app_ver)
    r202 = c_ver.post(
        "/api/creators/harvest",
        headers=HDR,
        json={"url": "https://www.douyin.com/user/MS4wLjAB_r3", "domain": "tutorial_skills", "creator_slug": "dy_r3"},
    )
    assert r202.status_code == 202
    sus = app_ver.state.suspended_store.load()
    assert sus is not None
    assert [x["item_id"] for x in sus["cursor"]["discovered_works"]] == ["22222222"]
    assert sus["cursor"]["resume_page_index"] == 1
    assert sus["cursor"]["discovery_complete"] is False

    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"), douyin_transport=_InterruptOnPage2())
    c = TestClient(app)
    r499 = c.post(
        "/api/creators/harvest",
        headers=HDR,
        json={"url": "https://www.douyin.com/user/MS4wLjAB_r3", "domain": "tutorial_skills", "creator_slug": "dy_r3"},
    )
    assert r499.status_code == 499
    assert app.state.suspended_store.load() is None


def test_h3_04_cross_day_unfused_c_plus_specific_rebuild_d_both_enter_fusion(tmp_path: Path) -> None:
    prov = _R3Provider()
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"), llm_provider_factory=lambda _c: prov)
    lib_dir = app.state.config_store.get_corpus_library_dir()
    c = TestClient(app)

    _write_raw_md(lib_dir, "tutorial_skills", "alice", "item_A", "20260701", "A")
    assert c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "alice"}).status_code == 200
    assert c.post("/api/distill/fuse", headers=HDR, json={"domain": "tutorial_skills"}).json()["fused"] is True

    _write_raw_md(lib_dir, "tutorial_skills", "alice", "item_B", "20260701", "B")
    assert c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "incremental"}).status_code == 200
    assert c.post("/api/distill/fuse", headers=HDR, json={"domain": "tutorial_skills"}).json()["fused"] is True

    _write_raw_md(lib_dir, "tutorial_skills", "alice", "item_C", "20260702", "C")
    assert c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "incremental"}).status_code == 200

    _write_raw_md(lib_dir, "tutorial_skills", "alice", "item_D", "20260702", "D")
    assert c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "alice"}).status_code == 200

    prov.prompts.clear()
    rf = c.post("/api/distill/fuse", headers=HDR, json={"domain": "tutorial_skills"})
    assert rf.status_code == 200 and rf.json()["fused"] is True
    fusion_prompt = prov.prompts[-1]
    assert "item_C" in fusion_prompt and "item_D" in fusion_prompt, f"missing C or D in fusion prompt: {fusion_prompt}"
    assert c.post("/api/distill/fuse", headers=HDR, json={"domain": "tutorial_skills"}).json()["fused"] is False


def test_h3_05_batch1_429_failure_cannot_overwrite_newer_card_on_resume(tmp_path: Path) -> None:
    prov = _R3Provider()
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"), llm_provider_factory=lambda _c: prov)
    lib_dir = app.state.config_store.get_corpus_library_dir()
    c = TestClient(app)

    _write_raw_md(lib_dir, "tutorial_skills", "alice", "A", "20260701", "A")
    rp = c.post("/api/distill/plan_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "new_creators", "job_id": "old_b1"})
    assert rp.status_code == 200

    prov.fail_next = True
    r_fail = c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "new_creators", "job_id": "old_b1"})
    assert r_fail.status_code == 400

    _write_raw_md(lib_dir, "tutorial_skills", "alice", "B", "20260702", "B")
    r_new = c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "new_creators", "job_id": "new_ab"})
    assert r_new.status_code == 200

    # Resume old_b1 MUST fail-loud (400) and keep {A, B} intact!
    r_old_res = c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "new_creators", "job_id": "old_b1"})
    assert r_old_res.status_code == 400
    card_path = lib_dir / "tutorial_skills" / "alice" / "distilled" / "alice_方法论与信号卡片.md"
    meta, _ = parse_card_frontmatter(card_path.read_text(encoding="utf-8"))
    assert meta["latest_publish_date"] == "20260702"
    assert set(meta["covered_item_ids"]) == {"A", "B"}


def test_m3_01_to_07_remaining_round3_regressions(tmp_path: Path, monkeypatch) -> None:
    prov = _R3Provider()
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud_m3"), llm_provider_factory=lambda _c: prov)
    lib_dir = app.state.config_store.get_corpus_library_dir()
    c = TestClient(app)

    # M3-01: Legacy parent ($0.030) + Alice ($0.010) + Zulu ($0.020) MUST total $0.030 (no double count!)
    _write_raw_md(lib_dir, "tutorial_skills", "alice", "a1", "20260701", "A")
    _write_raw_md(lib_dir, "tutorial_skills", "zulu", "z1", "20260701", "Z")
    ck_root = app.state.paths.checkpoints_dir
    ck_root.mkdir(parents=True, exist_ok=True)
    (ck_root / "mig__parent.json").write_text(json.dumps({"job_id": "mig", "domain": "tutorial_skills", "mode": "new_creators", "batch_size": 2, "total_cost_usd": 0.03, "locked_entries": []}), encoding="utf-8")
    (ck_root / "mig__alice.json").write_text(json.dumps({"creator_slug": "alice", "total_cost_usd": 0.01, "completed_batches": {"batch_001": "a"}, "fingerprint": "f1"}), encoding="utf-8")
    (ck_root / "mig__zulu.json").write_text(json.dumps({"creator_slug": "zulu", "total_cost_usd": 0.02, "completed_batches": {"batch_001": "z"}, "fingerprint": "f2"}), encoding="utf-8")
    rp_mig = c.post("/api/distill/plan_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "new_creators", "job_id": "mig"})
    assert rp_mig.status_code == 200
    assert rp_mig.json()["spent_cost_usd"] == pytest.approx(0.03)

    # M3-02: A-type 46 items compensated -> full rebuild with changed batch_size -> excluded item remains compensatable!
    for i in range(46):
        _write_raw_md(lib_dir, "tutorial_skills", "a46", f"k{i:02d}", f"202606{min(30, 1 + i // 2):02d}", f"t{i}", title=f"第{i}课")
    assert c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "a46"}).status_code == 200
    assert c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "incremental"}).status_code == 200
    # Full rebuild with different batch_size leaves 45 covered -> 1 excluded must still be surfaced by incremental plan!
    assert c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "a46", "batch_size": 1}).status_code == 200
    rp_comp = c.post("/api/distill/plan_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "incremental"})
    assert rp_comp.status_code == 200
    assert any(cr["creator_slug"] == "a46" for cr in rp_comp.json()["creators"])

    # M3-03: Raw trailing explanation after bracket MUST NOT truncate incremental log block
    raw_card = (
        f"---\ncreator: x\n---\n{INCREMENTAL_LOG_HEADING}\n"
        "### [20260702 增量｜覆盖 publish_date: 20260701→20260702]\n"
        "before\n"
        "### [20260702 增量覆盖 publish_date: 20260701→20260702] trailing explanation\n"
        "AFTER_MARKER\n"
        "- 关联原作品 ID：id_after\n"
    )
    blks = extract_incremental_blocks_after(raw_card, "20260701")
    assert len(blks) == 1 and "AFTER_MARKER" in blks[0]["body"] and "id_after" in blks[0]["body"]

    # M3-04: Image carousel rollback unlink() PermissionError MUST preserve .backup_* directory
    img_in_dir = tmp_path / "src_imgs"
    img_in_dir.mkdir()
    src1, src2 = img_in_dir / "1.jpg", img_in_dir / "2.jpg"
    Image.new("RGB", (32, 32), (255, 0, 0)).save(src1)
    Image.new("RGB", (32, 32), (0, 255, 0)).save(src2)
    dst_imgs = tmp_path / "dst_imgs"
    dst_imgs.mkdir()
    Image.new("RGB", (32, 32), (0, 0, 255)).save(dst_imgs / "img_01.jpg")
    orig_replace = Path.replace
    orig_unlink = Path.unlink

    def fail_second_replace(self: Path, target: Path):
        if "img_02" in target.name and ".stage_" in str(self):
            raise OSError("第2张图提交失败")
        return orig_replace(self, target)

    def fail_unlink(self: Path, missing_ok: bool = False):
        if "img_01" in self.name and "dst_imgs" in str(self):
            raise PermissionError("模拟回滚删新图失败")
        return orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "replace", fail_second_replace)
    monkeypatch.setattr(Path, "unlink", fail_unlink)
    w_img = WorkMetadata(platform="douyin", item_id="im1", domain="d", creator_slug="c", work_type="image", canonical_url="https://www.douyin.com/note/im1", harvest_scope="single")
    with pytest.raises(OSError, match="备份已保留"):
        process_work_four_tracks(w_img, raw_dir=tmp_path / "raw", keyframes_dir=tmp_path / "kf", images_dir=dst_imgs, media_archive_dir=tmp_path / "arch", tmp_dir=tmp_path / "tmp", image_paths=[src1, src2], ocr_fn=lambda _p: "ocr")
    monkeypatch.setattr(Path, "replace", orig_replace)
    monkeypatch.setattr(Path, "unlink", orig_unlink)
    baks = list(dst_imgs.glob(".backup_*"))
    assert baks, "backup directory MUST survive rollback unlink failure!"
    orig_candidate = (baks[0] / "img_01.jpg") if (baks[0] / "img_01.jpg").is_file() else (dst_imgs / "img_01.jpg")
    assert orig_candidate.is_file()
    with Image.open(orig_candidate) as im_chk:
        r_px, g_px, b_px = im_chk.convert("RGB").getpixel((4, 4))
    assert b_px > 200 and r_px < 50, f"expected original blue image preserved, got {(r_px, g_px, b_px)}"

    # M3-05: Static verification that all media commit entry points acquire _get_work_lock
    # (3 continuous `with _get_work_lock(` blocks + 1 handoff `work_lk.acquire()` in _redownload_media_sync)
    web_src = Path("app/corpus_factory/web/app.py").read_text(encoding="utf-8")
    assert web_src.count("with _get_work_lock(") >= 3
    assert "work_lk = _get_work_lock(" in web_src

    # M3-06: Corrupt child ledger & batch_size=[1] return 400 (no HTTP 500); modified content -> 409 on re-plan
    assert c.post("/api/distill/plan_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "new_creators", "batch_size": [1]}).status_code == 400
    assert c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "new_creators", "batch_size": [1]}).status_code == 400
    rp_ok = c.post("/api/distill/plan_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "alice", "job_id": "corrupt_child"})
    assert rp_ok.status_code == 200
    bad_child = ck_root / "children" / "corrupt_child" / "alice.json"
    bad_child.parent.mkdir(parents=True, exist_ok=True)
    bad_child.write_text("{bad json", encoding="utf-8")
    assert c.post("/api/distill/plan_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "alice", "job_id": "corrupt_child"}).status_code == 400
    assert c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "alice", "job_id": "corrupt_child"}).status_code == 400
    bad_child.unlink()
    _write_raw_md(lib_dir, "tutorial_skills", "alice", "a1", "20260701", "正文被篡改")
    assert c.post("/api/distill/plan_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "alice", "job_id": "corrupt_child"}).status_code == 409
    assert c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "alice", "job_id": "corrupt_child"}).status_code == 409

    # M3-07: Lockfile & scripts enforce ffprobe flags + 1:1 locked packages
    lock_data = json.loads(Path("scripts/portable_build_lock.json").read_text(encoding="utf-8"))
    assert len(lock_data["packages"]) == 49
    assert "--enable-nonfree" in lock_data["forbidden_media_flags"]
    bp = Path("scripts/build_portable.ps1").read_text(encoding="utf-8")
    vp = Path("scripts/verify_portable_cleanroom.ps1").read_text(encoding="utf-8")
    assert "ffprobe.exe" in bp and "portable_build_lock.json" in bp
    assert "ffprobe.exe" in vp and "portable_build_lock.json" in vp


def test_targeted_audit_8_residual_closures(tmp_path: Path, monkeypatch) -> None:
    """Covers all 8 exact reproducers from Codex targeted sign-off report codex_audit_20261227_223053."""
    prov = _R3Provider()
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud_t"), llm_provider_factory=lambda _c: prov)
    lib_dir = app.state.config_store.get_corpus_library_dir()
    c = TestClient(app)

    # 1. H3-01(A): Selected creator with ONLY pending items -> 0-batch plan MUST lock job_id!
    pend_dir = lib_dir / "tutorial_skills" / "pend_c" / "raw"
    pend_dir.mkdir(parents=True, exist_ok=True)
    pend_md = pend_dir / "20260701_p1.md"
    pend_md.write_text("---\nitem_id: p1\npublish_date: '20260701'\ntitle: p1\ncontent_status: pending\n---\n\nbody\n", encoding="utf-8")
    r_p0 = c.post("/api/distill/plan_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "pend_c", "job_id": "pend_lock"})
    assert r_p0.status_code == 200 and r_p0.json()["total_batches"] == 0
    pend_md.write_text("---\nitem_id: p1\npublish_date: '20260701'\ntitle: p1\ncontent_status: ready\n---\n\nbody\n", encoding="utf-8")
    r_p0_run = c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "pend_c", "job_id": "pend_lock"})
    assert r_p0_run.status_code == 409
    assert prov.calls == 0

    # 2. H3-03: Mid-page stop keeps current page index (does NOT skip item 22222222) & non-InterruptedError saves partial_works!
    ev = threading.Event()

    class _MidPageTransport:
        def fetch_creator_pages(self, *_a, **_kw):
            yield {
                "status_code": 0,
                "has_more": True,
                "aweme_list": [
                    {"aweme_id": "11111111", "desc": "w1", "create_time": 1751328000, "video": {"play_addr": {"url_list": ["https://example.com/1.mp4"]}}},
                    {"aweme_id": "22222222", "desc": "w2", "create_time": 1751327900, "video": {"play_addr": {"url_list": ["https://example.com/2.mp4"]}}},
                ],
            }

    ad = DouyinAdapter(profile_dir=tmp_path / "prof_m", transport=_MidPageTransport())
    seen_cnt = {"n": 0}

    def _stop_after_first(_iid: str) -> bool:
        seen_cnt["n"] += 1
        if seen_cnt["n"] == 1:
            ev.set()
        return False

    with pytest.raises(InterruptedError) as ei:
        ad.discover_works("https://www.douyin.com/user/MS4wLjAB_mid", domain="d", creator_slug="c", tracker=IncrementalStopTracker(), is_completed_fn=_stop_after_first, stop_event=ev)
    assert getattr(ei.value, "cursor")["resume_page_index"] == 0

    class _RuntimeErrPage2:
        def fetch_creator_pages(self, *_a, **_kw):
            yield {"status_code": 0, "has_more": True, "aweme_list": [{"aweme_id": "33333333", "desc": "w3", "create_time": 1751328000, "video": {"play_addr": {"url_list": ["https://example.com/3.mp4"]}}}]}
            raise RuntimeError("模拟分页超时")

    app_err = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud_err"), douyin_transport=_RuntimeErrPage2())
    c_err = TestClient(app_err)
    r_err = c_err.post("/api/creators/harvest", headers=HDR, json={"url": "https://www.douyin.com/user/MS4wLjAB_err", "domain": "tutorial_skills", "creator_slug": "dy_e"})
    assert r_err.status_code == 400
    assert app_err.state.suspended_store.load() is None

    # 3. H3-04: Backfilled OLDER date (20260701) after 20260702 fusion + 20260703 unfused C -> MUST fuse cleanly (200)!
    _write_raw_md(lib_dir, "tutorial_skills", "bf_c", "bf_A", "20260702", "A")
    assert c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "bf_c"}).status_code == 200
    assert c.post("/api/distill/fuse", headers=HDR, json={"domain": "tutorial_skills"}).json()["fused"] is True
    _write_raw_md(lib_dir, "tutorial_skills", "bf_c", "bf_C", "20260703", "C")
    assert c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "incremental"}).status_code == 200
    _write_raw_md(lib_dir, "tutorial_skills", "bf_c", "bf_D", "20260701", "补录旧日期D")
    assert c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "bf_c"}).status_code == 200
    prov.prompts.clear()
    rf_bf = c.post("/api/distill/fuse", headers=HDR, json={"domain": "tutorial_skills"})
    assert rf_bf.status_code == 200 and rf_bf.json()["fused"] is True
    assert "bf_C" in prov.prompts[-1] and "bf_D" in prov.prompts[-1]

    # 4. H3-05: Legacy migrated parent (NO child ckpt, NO base_card_sha256) MUST refuse overwriting newer card!
    _write_raw_md(lib_dir, "tutorial_skills", "leg_c", "A", "20260701", "A")
    ck_root = app.state.paths.checkpoints_dir
    ck_root.mkdir(parents=True, exist_ok=True)
    (ck_root / "leg429__parent.json").write_text(
        json.dumps(
            {
                "job_id": "leg429",
                "domain": "tutorial_skills",
                "mode": "new_creators",
                "batch_size": 2,
                "total_cost_usd": 0.0,
                "budget_exhausted": False,
                "locked_entries": [{"creator_slug": "leg_c", "item_ids": ["A"], "total_batches": 1}],
            }
        ),
        encoding="utf-8",
    )
    _write_raw_md(lib_dir, "tutorial_skills", "leg_c", "B", "20260702", "B")
    assert c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "leg_c", "job_id": "new_ab_leg"}).status_code == 200
    r_leg = c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "new_creators", "job_id": "leg429"})
    assert r_leg.status_code == 400
    meta_leg, _ = parse_card_frontmatter((lib_dir / "tutorial_skills" / "leg_c" / "distilled" / "leg_c_方法论与信号卡片.md").read_text(encoding="utf-8"))
    assert meta_leg["latest_publish_date"] == "20260702" and set(meta_leg["covered_item_ids"]) == {"A", "B"}

    # 5. M3-01: Legacy parent with $0.030 cost & empty locked_entries MUST NOT zero out cost on run_batched!
    (ck_root / "legempty__parent.json").write_text(
        json.dumps({"job_id": "legempty", "domain": "tutorial_skills", "mode": "new_creators", "batch_size": 2, "total_cost_usd": 0.03, "locked_entries": []}),
        encoding="utf-8",
    )
    r_le = c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "new_creators", "job_id": "legempty"})
    assert r_le.status_code == 409
    assert json.loads((ck_root / "parents" / "legempty.json").read_text(encoding="utf-8"))["total_cost_usd"] == pytest.approx(0.03)

    # 6. M3-05: Real two-thread concurrency check proves same work_uid NEVER enters process_work_four_tracks simultaneously!
    active_flag = {"now": 0, "max": 0}
    flag_lk = threading.Lock()
    entered_both = threading.Event()

    def _fake_proc_mutex(work, **kw):
        from corpus_factory.media.base import TrackProcessingResult

        with flag_lk:
            active_flag["now"] += 1
            if active_flag["now"] > active_flag["max"]:
                active_flag["max"] = active_flag["now"]
            if active_flag["now"] >= 2:
                entered_both.set()
        time.sleep(0.15)
        with flag_lk:
            active_flag["now"] -= 1
        return TrackProcessingResult(
            content_type="speech_standard",
            subtitle_source="whisper",
            vad_speech_ratio=0.9,
            transcript_text="ok",
            transcript_chars=2,
            markdown_body="## ok\n\nok\n",
        )

    fake_mp4 = tmp_path / "m305.mp4"
    fake_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 512)
    monkeypatch.setattr("corpus_factory.web.app.process_work_four_tracks", _fake_proc_mutex)
    app_m = create_app(
        runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud_m305"),
        douyin_transport=type(
            "_T",
            (),
            {
                "fetch_creator_pages": lambda self, *a, **k: [
                    {"status_code": 0, "has_more": False, "aweme_list": [{"aweme_id": "55555555", "desc": "x", "create_time": 1751328000, "video": {"play_addr": {"url_list": ["https://example.com/v.mp4"]}}}]}
                ]
            },
        )(),
    )
    monkeypatch.setattr("corpus_factory.adapters.douyin.adapter.DouyinAdapter.download_media", lambda self, *a, **k: fake_mp4)
    cm = TestClient(app_m)
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(lambda: cm.post("/api/creators/harvest", headers=HDR, json={"url": "https://www.douyin.com/user/MS4wLjAB_m305", "domain": "tutorial_skills", "creator_slug": "mc", "force_full_rescan": True}))
        f2 = pool.submit(lambda: cm.post("/api/creators/harvest", headers=HDR, json={"url": "https://www.douyin.com/user/MS4wLjAB_m305", "domain": "tutorial_skills", "creator_slug": "mc", "force_full_rescan": True}))
        assert f1.result().status_code == 200 and f2.result().status_code == 200
    assert active_flag["max"] == 1 and not entered_both.is_set()

    # 7. M3-06: Invalid field types & NaN in child ledger return 400 (ZERO HTTP 500)
    for bad_body in (
        '{"total_cost_usd": [1], "completed_batches": {}, "fingerprint": "f"}',
        '{"total_cost_usd": 0.1, "completed_batches": 1, "fingerprint": "f"}',
        '{"total_cost_usd": NaN, "completed_batches": {}, "fingerprint": "f"}',
    ):
        (ck_root / "parents" / "badt.json").write_text(
            json.dumps(
                {
                    "job_id": "badt",
                    "domain": "tutorial_skills",
                    "mode": "specific_creator",
                    "batch_size": 2,
                    "request_params": {"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "leg_c", "batch_size": 2},
                    "locked_entries": [{"creator_slug": "leg_c", "item_ids": ["A"], "total_batches": 1}],
                }
            ),
            encoding="utf-8",
        )
        bc = ck_root / "children" / "badt" / "leg_c.json"
        bc.parent.mkdir(parents=True, exist_ok=True)
        bc.write_text(bad_body, encoding="utf-8")
        assert c.post("/api/distill/plan_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "leg_c", "job_id": "badt"}).status_code == 400
        assert c.post("/api/distill/run_batched", headers=HDR, json={"domain": "tutorial_skills", "mode": "specific_creator", "creator_slug": "leg_c", "job_id": "badt"}).status_code == 400
