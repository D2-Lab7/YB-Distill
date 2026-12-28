"""Automated tests for YB-Distill v1.0.0-rc upgrades."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import numpy as np
import pytest
import yaml
from fastapi.testclient import TestClient

from corpus_factory.config import ConfigStore
from corpus_factory.distill.lenses import BUILTIN_LENSES
from corpus_factory.distill.llm_provider import OpenAICompatibleProvider
from corpus_factory.library import write_raw_markdown_and_index
from corpus_factory.media.whisper_engine import is_whisper_model_cached, transcribe_wav_with_vad
from corpus_factory.models import SubtitleSegment, WorkMetadata
from corpus_factory.paths import build_runtime_paths
from corpus_factory.web import create_app

HDR = {"Host": "127.0.0.1:18765"}


def _seed_single_work(app, *, domain: str = "coding_ai", item_id: str = "111222333", retain_media: bool = True):
    lib_dir = app.state.config_store.get_corpus_library_dir()
    arch_dir = app.state.config_store.get_media_archive_dir()
    work = WorkMetadata(
        platform="douyin",
        item_id=item_id,
        domain=domain,
        creator_slug="_singles",
        work_type="video",
        canonical_url=f"https://www.douyin.com/video/{item_id}",
        harvest_scope="single",
        publish_date="20261228",
        title=f"测试作品_{item_id}",
    )
    kf_dir = lib_dir / domain / "_singles" / "keyframes" / item_id
    kf_dir.mkdir(parents=True, exist_ok=True)
    (kf_dir / "kf_001_1000ms.jpg").write_bytes(b"\xff\xd8\xff\xd9")

    md_path = write_raw_markdown_and_index(
        corpus_library_dir=lib_dir,
        work=work,
        content_type="visual_demo",
        markdown_body="## 转写正文\n\n- 关键参数 42。\n",
        keyframe_count=1,
        media_retained=retain_media,
    )
    dist_dir = lib_dir / domain / "_singles" / "distilled"
    dist_dir.mkdir(parents=True, exist_ok=True)
    dist_md = dist_dir / f"20261228_{item_id}_精拆笔记.md"
    dist_md.write_text(
        f"---\nwork_uid: douyin:{domain}:single:_singles:{item_id}\nitem_id: '{item_id}'\ndomain: {domain}\n---\n\n# 精拆\n",
        encoding="utf-8",
    )

    arch_rel = ""
    if retain_media:
        arch_file = arch_dir / "douyin" / domain / "single" / item_id / f"{item_id}.mp4"
        arch_file.parent.mkdir(parents=True, exist_ok=True)
        arch_file.write_bytes(b"fake-mp4")
        arch_rel = arch_file.relative_to(arch_dir).as_posix()

    uid = app.state.db.upsert_work(
        work,
        status="completed",
        content_type="visual_demo",
        keyframe_count=1,
        output_md_path=md_path.relative_to(lib_dir).as_posix(),
        media_archive_rel_path=arch_rel,
        media_retained=retain_media,
    )
    return uid, md_path, dist_md, arch_rel


def test_legacy_10_domain_config_prepends_general_inbox(tmp_path: Path) -> None:
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    paths.config_path.parent.mkdir(parents=True, exist_ok=True)
    legacy = {
        "domains": [
            {"slug": "coding_ai", "label": "编程开发与 AI 工程", "lens_id": "coding_ai"},
            {"slug": "research_business", "label": "自定义投研名称", "lens_id": "research_business"},
        ]
    }
    paths.config_path.write_text(yaml.safe_dump(legacy, allow_unicode=True), encoding="utf-8")
    store = ConfigStore(paths)
    domains = store.list_domains()
    assert domains[0]["slug"] == "general_inbox"
    assert domains[0]["is_builtin"] is True
    assert domains[0]["custom_label"] is False
    rb = store.get_domain("research_business")
    assert rb is not None and rb["custom_label"] is True
    ca = store.get_domain("coding_ai")
    assert ca is not None and ca["custom_label"] is False and ca["label_en"] == "Coding & AI Engineering"


def test_topic_management_rename_reorder_hide_delete_and_reset_rule(tmp_path: Path) -> None:
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"))
    c = TestClient(app)
    uid, _md, _dist, _arch = _seed_single_work(app, domain="coding_ai", item_id="900001")

    # Rename preserves slug & work_uid mapping
    r_ren = c.patch("/api/domains/coding_ai", headers=HDR, json={"label": "AI 工程实战"})
    assert r_ren.status_code == 200
    assert r_ren.json()["domain"]["slug"] == "coding_ai"
    assert r_ren.json()["domain"]["custom_label"] is True
    assert app.state.db.get_by_uid(uid) is not None

    # Reorder persists & orders library tree
    all_slugs = [d["slug"] for d in c.get("/api/domains").json()["domains"]]
    reordered = ["coding_ai"] + [s for s in all_slugs if s != "coding_ai"]
    r_ord = c.put("/api/domains/reorder", headers=HDR, json={"order": reordered})
    assert r_ord.status_code == 200
    assert r_ord.json()["domains"][0]["slug"] == "coding_ai"

    # Seed another domain folder to check tree order
    lib_dir = app.state.config_store.get_corpus_library_dir()
    (lib_dir / "general_inbox").mkdir(parents=True, exist_ok=True)
    tree_doms = [t["domain"] for t in c.get("/api/library/tree").json()["tree"]]
    assert tree_doms.index("coding_ai") < tree_doms.index("general_inbox")

    # Reject invalid reorder
    assert c.put("/api/domains/reorder", headers=HDR, json={"order": ["coding_ai"]}).status_code == 400

    # Hide/show works and refuses hiding the last visible topic
    for slug in reordered[1:]:
        assert c.patch(f"/api/domains/{slug}", headers=HDR, json={"hidden": True}).status_code == 200
    r_last = c.patch(f"/api/domains/{reordered[0]}", headers=HDR, json={"hidden": True})
    assert r_last.status_code == 400
    assert c.patch("/api/domains/general_inbox", headers=HDR, json={"hidden": False}).status_code == 200

    # Built-in empty topic delete guides to use Hide
    r_bi_empty = c.delete("/api/domains/humanities_podcast", headers=HDR)
    assert r_bi_empty.status_code == 400
    assert r_bi_empty.json()["code"] == "BUILTIN_USE_HIDE"

    # Custom topic create & delete
    r_new = c.post("/api/domains", headers=HDR, json={"label": "临时测试专题", "slug": "temp_topic", "lens_id": "general_inbox"})
    assert r_new.status_code == 200
    assert c.delete("/api/domains/temp_topic", headers=HDR).status_code == 200

    # Non-empty built-in requires confirmation, then cleans DB/docs and hides
    r_need = c.delete("/api/domains/coding_ai", headers=HDR)
    assert r_need.status_code == 409
    assert r_need.json()["code"] == "CONFIRM_REQUIRED"
    assert r_need.json()["item_count"] == 1
    r_ok = c.delete("/api/domains/coding_ai?confirm=true&delete_media=true", headers=HDR)
    assert r_ok.status_code == 200
    assert r_ok.json()["hidden"] is True
    assert app.state.db.count_by_domain("coding_ai") == 0

    # Custom rule save + Restore default rule
    c.put("/api/domains/general_inbox/lens", headers=HDR, json={"markdown": "# 自定义测试规则\n"})
    assert c.get("/api/domains/general_inbox/lens").json()["has_custom_markdown"] is True
    r_reset = c.delete("/api/domains/general_inbox/lens", headers=HDR)
    assert r_reset.status_code == 200
    assert r_reset.json()["has_custom_markdown"] is False
    assert "强制保留量化与具体锚点" in r_reset.json()["default_markdown_zh"]


def test_item_move_and_delete_atomic_and_lock_guards(tmp_path: Path) -> None:
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"))
    c = TestClient(app)
    lib_dir = app.state.config_store.get_corpus_library_dir()
    arch_dir = app.state.config_store.get_media_archive_dir()
    uid, _old_md, _old_dist, old_arch = _seed_single_work(app, domain="coding_ai", item_id="777888")

    # Traversal rejected
    assert c.post("/api/items/move", headers=HDR, json={"work_uid": uid, "target_domain": "../evil"}).status_code == 400
    assert c.post("/api/items/delete", headers=HDR, json={"doc_path": "../secret.md"}).status_code == 400

    # Move item from coding_ai -> general_inbox
    r_mv = c.post("/api/items/move", headers=HDR, json={"work_uid": uid, "target_domain": "general_inbox"})
    assert r_mv.status_code == 200
    new_uid = r_mv.json()["new_work_uid"]
    assert new_uid.startswith("douyin:general_inbox:")
    assert app.state.db.get_by_uid(uid) is None
    new_rec = app.state.db.get_by_uid(new_uid)
    assert new_rec is not None and new_rec["domain"] == "general_inbox"
    new_md = lib_dir / new_rec["output_md_path"]
    assert new_md.is_file()
    assert "domain: general_inbox" in new_md.read_text(encoding="utf-8")
    assert (lib_dir / "general_inbox" / "_singles" / "keyframes" / "777888" / "kf_001_1000ms.jpg").is_file()
    assert (lib_dir / "general_inbox" / "_singles" / "distilled" / "20261228_777888_精拆笔记.md").is_file()
    assert (arch_dir / new_rec["media_archive_rel_path"]).is_file()
    assert not (arch_dir / old_arch).exists()

    # Delete keeping local media archive
    r_del_keep = c.post("/api/items/delete", headers=HDR, json={"work_uid": new_uid, "delete_media": False})
    assert r_del_keep.status_code == 200
    assert r_del_keep.json()["media_deleted"] is False
    assert app.state.db.get_by_uid(new_uid) is None
    assert not new_md.exists()
    assert (arch_dir / new_rec["media_archive_rel_path"]).is_file()

    # Seed another and delete WITH local media archive
    uid2, md2, dist2, arch2 = _seed_single_work(app, domain="coding_ai", item_id="777999")
    r_del_all = c.post("/api/items/delete", headers=HDR, json={"work_uid": uid2, "delete_media": True})
    assert r_del_all.status_code == 200
    assert r_del_all.json()["media_deleted"] is True
    assert not md2.exists()
    assert not dist2.exists()
    assert not (arch_dir / arch2).exists()
    assert app.state.db.get_by_uid(uid2) is None


def test_youtube_cookies_upload_validation_diagnostics_and_clear(tmp_path: Path) -> None:
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"))
    c = TestClient(app)

    assert c.get("/api/auth/youtube/status").json()["has_cookies"] is False

    # Reject invalid / binary content
    assert c.post("/api/auth/youtube/cookies", headers=HDR, json={"content": "not a netscape file"}).status_code == 400
    assert c.post("/api/auth/youtube/cookies", headers=HDR, files={"file": ("c.txt", b"\x00\x01binary", "text/plain")}).status_code == 400

    valid_netscape = (
        "# Netscape HTTP Cookie File\n"
        ".youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tSECRET_COOKIE_TOKEN_XYZ\n"
    )
    r_up = c.post("/api/auth/youtube/cookies", headers=HDR, files={"file": ("cookies.txt", valid_netscape.encode("utf-8"), "text/plain")})
    assert r_up.status_code == 200
    body = r_up.json()
    assert body["has_cookies"] is True
    assert body["cookies_count"] == 1
    assert "SECRET_COOKIE_TOKEN_XYZ" not in json.dumps(body)

    # Diagnostics export must NEVER contain cookie contents
    r_diag = c.post("/api/diagnostics/export", headers=HDR)
    assert r_diag.status_code == 200
    diag_zip = tmp_path / "diag.zip"
    diag_zip.write_bytes(r_diag.content)
    with zipfile.ZipFile(diag_zip, "r") as zf:
        blob = "\n".join(zf.read(n).decode("utf-8", errors="ignore") for n in zf.namelist())
    assert "SECRET_COOKIE_TOKEN_XYZ" not in blob

    # Clear removes file cleanly
    r_clr = c.delete("/api/auth/youtube/cookies", headers=HDR)
    assert r_clr.status_code == 200
    assert r_clr.json()["has_cookies"] is False
    assert not app.state.paths.youtube_cookies_path.exists()


def test_settings_test_llm_handles_masked_key_and_error_codes(tmp_path: Path, monkeypatch) -> None:
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"))
    secret = "sk-TESTLIVEKEY9876"
    app.state.config_store.update({"llm": {"base_url": "https://api.example.com/v1", "model": "demo-llm", "api_key": secret}})
    c = TestClient(app)

    seen_auth: list[str] = []
    mode = {"resp": "ok"}

    class _FakeClient:
        def __init__(self, **_kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def post(self, _url, headers=None, json=None):
            seen_auth.append((headers or {}).get("Authorization", ""))
            if mode["resp"] == "ok":
                return httpx.Response(
                    200,
                    json={
                        "choices": [{"message": {"content": "OK"}}],
                        "usage": {"prompt_tokens": 2, "completion_tokens": 1},
                    },
                )
            if mode["resp"] == "401":
                return httpx.Response(401, json={"error": "bad key"})
            if mode["resp"] == "404":
                return httpx.Response(404, json={"error": "not found"})
            if mode["resp"] == "timeout":
                raise httpx.ReadTimeout("timeout")
            raise httpx.ConnectError("refused")

    monkeypatch.setattr("corpus_factory.distill.llm_provider.httpx.Client", _FakeClient)

    # Masked placeholder unmasks real stored key without echoing it
    r_ok = c.post("/api/settings/test_llm", headers=HDR, json={"target": "llm", "api_key": "sk-****9876"})
    assert r_ok.status_code == 200
    assert r_ok.json()["ok"] is True
    assert "ms" in r_ok.json()["message"]
    assert secret not in json.dumps(r_ok.json())
    assert seen_auth[-1] == f"Bearer {secret}"

    # VLM blank key falls back to main LLM key
    r_vlm = c.post("/api/settings/test_llm", headers=HDR, json={"target": "vlm", "base_url": "https://api.example.com/v1", "model": "v-model", "api_key": ""})
    assert r_vlm.json()["ok"] is True
    assert seen_auth[-1] == f"Bearer {secret}"

    mode["resp"] = "401"
    assert c.post("/api/settings/test_llm", headers=HDR, json={"target": "llm"}).json()["code"] == "AUTH_FAILED"
    mode["resp"] = "404"
    assert c.post("/api/settings/test_llm", headers=HDR, json={"target": "llm"}).json()["code"] == "NOT_FOUND"
    mode["resp"] = "timeout"
    assert c.post("/api/settings/test_llm", headers=HDR, json={"target": "llm"}).json()["code"] == "TIMEOUT"
    mode["resp"] = "connect"
    assert c.post("/api/settings/test_llm", headers=HDR, json={"target": "llm"}).json()["code"] == "CONNECT_ERROR"


def test_whisper_model_cache_probe_and_download_callback(tmp_path: Path, monkeypatch) -> None:
    cache_dir = tmp_path / "models"
    cache_dir.mkdir()
    assert is_whisper_model_cached("small", cache_dir) is False

    # M07: Similar model prefix (small.en) MUST NOT match small
    en_snap = cache_dir / "models--Systran--faster-whisper-small.en" / "snapshots" / "abc"
    en_snap.mkdir(parents=True)
    (en_snap / "model.bin").write_bytes(b"weights")
    (en_snap / "config.json").write_text("{}", encoding="utf-8")
    assert is_whisper_model_cached("small", cache_dir) is False

    # M07: Partial snapshot missing config.json MUST NOT count as cached
    part_snap = cache_dir / "models--Systran--faster-whisper-small" / "snapshots" / "abc"
    part_snap.mkdir(parents=True)
    (part_snap / "model.bin").write_bytes(b"weights")
    assert is_whisper_model_cached("small", cache_dir) is False

    # Complete exact snapshot returns True only when refs/main AND tokenizer.json exist (M07)
    (part_snap / "config.json").write_text("{}", encoding="utf-8")
    assert is_whisper_model_cached("small", cache_dir) is False
    (part_snap / "vocabulary.txt").write_text("tok\n", encoding="utf-8")
    assert is_whisper_model_cached("small", cache_dir) is False
    (part_snap / "tokenizer.json").write_text("{}", encoding="utf-8")
    # Missing refs/main must return False even if a complete snapshot folder exists
    assert is_whisper_model_cached("small", cache_dir) is False
    refs_dir = cache_dir / "models--Systran--faster-whisper-small" / "refs"
    refs_dir.mkdir(parents=True, exist_ok=True)
    (refs_dir / "main").write_text("abc", encoding="utf-8")
    assert is_whisper_model_cached("small", cache_dir) is True

    # Verify hot-test launcher exists and has required directives
    bat = Path(__file__).resolve().parents[1] / "本地热测启动.bat"
    assert bat.is_file()
    bat_txt = bat.read_text(encoding="utf-8")
    assert "18765" in bat_txt
    assert "app\\bin" in bat_txt
    assert "user_data" in bat_txt
    assert "corpus_factory.server" in bat_txt


def test_codex_r1_closures_rollback_locks_cookies_vlm_and_task_guard(tmp_path: Path, monkeypatch) -> None:
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"))
    c = TestClient(app)
    lib_dir = app.state.config_store.get_corpus_library_dir()
    arch_dir = app.state.config_store.get_media_archive_dir()

    # 1. H01 + M01: Move rollback on DB failure & abort on media archive collision
    uid, md_p, dist_p, arch_rel = _seed_single_work(app, domain="coding_ai", item_id="555001")
    conflict_arch = arch_dir / "douyin" / "general_inbox" / "single" / "555001" / "555001.mp4"
    conflict_arch.parent.mkdir(parents=True, exist_ok=True)
    conflict_arch.write_bytes(b"existing-conflict")
    r_col = c.post("/api/items/move", headers=HDR, json={"work_uid": uid, "target_domain": "general_inbox"})
    assert r_col.status_code == 409
    assert r_col.json()["code"] == "ITEM_EXISTS"
    assert app.state.db.get_by_uid(uid) is not None
    assert md_p.is_file()
    conflict_arch.unlink()

    orig_move_db = app.state.db.move_work_domain

    def _boom_move(*_a, **_kw):
        raise RuntimeError("simulated DB failure")

    monkeypatch.setattr(app.state.db, "move_work_domain", _boom_move)
    r_rb = c.post("/api/items/move", headers=HDR, json={"work_uid": uid, "target_domain": "general_inbox"})
    assert r_rb.status_code in (400, 500)
    assert app.state.db.get_by_uid(uid) is not None
    assert md_p.is_file() and "domain: coding_ai" in md_p.read_text(encoding="utf-8")
    assert dist_p.is_file()
    assert (arch_dir / arch_rel).is_file()
    monkeypatch.setattr(app.state.db, "move_work_domain", orig_move_db)

    # 2. H03: Delete with mismatched work_uid + doc_path returns 409 and deletes NEITHER
    uid2, md2, _dist2, _arch2 = _seed_single_work(app, domain="general_inbox", item_id="555002")
    r_mis = c.post(
        "/api/items/delete",
        headers=HDR,
        json={"work_uid": uid, "doc_path": md2.relative_to(lib_dir).as_posix()},
    )
    assert r_mis.status_code == 409
    assert r_mis.json()["code"] == "IDENTITY_MISMATCH"
    assert md_p.is_file() and md2.is_file()

    # 3. H02: Delete rollback on DB failure restores staged files intact
    orig_del_db = app.state.db.delete_work

    def _boom_del(*_a, **_kw):
        raise RuntimeError("simulated delete DB failure")

    monkeypatch.setattr(app.state.db, "delete_work", _boom_del)
    r_drb = c.post("/api/items/delete", headers=HDR, json={"work_uid": uid2, "delete_media": True})
    assert r_drb.status_code == 500
    assert md2.is_file()
    assert app.state.db.get_by_uid(uid2) is not None
    monkeypatch.setattr(app.state.db, "delete_work", orig_del_db)

    # 4. M02: Strict yt-dlp Netscape cookie checks & status ignores invalid non-empty file
    assert c.post("/api/auth/youtube/cookies", headers=HDR, json={"content": '[{"name":"SID"}]'}).status_code == 400
    assert c.post("/api/auth/youtube/cookies", headers=HDR, json={"content": ".youtube.com\tTRUE\t/\tTRUE\tnotanumber\tSID\tv\n"}).status_code == 400
    assert c.post("/api/auth/youtube/cookies", headers=HDR, json={"content": ".youtube.com\tTRUE\t/\tTRUE\t2147\tSID\n"}).status_code == 400
    app.state.paths.youtube_cookies_path.parent.mkdir(parents=True, exist_ok=True)
    app.state.paths.youtube_cookies_path.write_text("garbage text", encoding="utf-8")
    assert c.get("/api/auth/youtube/status").json()["has_cookies"] is False

    # 5. M03 + H05: test_connection rejects choices=[None] and sends image_url for VLM with shared key fallback
    seen_payloads: list[dict] = []

    class _StrictFakeClient:
        def __init__(self, **_kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def post(self, _url, headers=None, json=None):
            seen_payloads.append({"headers": headers, "json": json})
            if json.get("model") == "bad-null":
                return httpx.Response(200, json={"choices": [None], "usage": {"prompt_tokens": 2, "completion_tokens": 1}})
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "OK"}}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 1},
                },
            )

    monkeypatch.setattr("corpus_factory.distill.llm_provider.httpx.Client", _StrictFakeClient)
    prov = OpenAICompatibleProvider(
        {
            "llm": {"base_url": "https://api.example.com/v1", "model": "bad-null", "api_key": "sk-MAIN1234"},
            "vlm": {"enabled": True, "base_url": "https://api.example.com/v1", "model": "vlm-ok", "api_key": ""},
        }
    )
    assert prov.test_connection(target="llm")["code"] == "INVALID_RESPONSE"
    r_v = prov.test_connection(target="vlm")
    assert r_v["ok"] is True and r_v["vision_tested"] is True
    assert seen_payloads[-1]["headers"]["Authorization"] == "Bearer sk-MAIN1234"
    content_parts = seen_payloads[-1]["json"]["messages"][0]["content"]
    assert isinstance(content_parts, list) and any(p.get("type") == "image_url" for p in content_parts)

    # 6. M04: EN rename sets custom_label_en independently without breaking label display
    r_en = c.patch("/api/domains/coding_ai", headers=HDR, json={"label_en": "Updated EN Topic"})
    assert r_en.status_code == 200
    d_en = r_en.json()["domain"]
    assert d_en["label_en"] == "Updated EN Topic"
    assert d_en["custom_label_en"] is True
    assert d_en["custom_label_zh"] is False

    # 7. M06: TaskRuntimeState ignores late progress callback after stopped
    tid, gen = app.state.task_state.begin_task("creator_harvest", "harvesting", "running", current=1, total=5)
    app.state.task_state.set("stopped", "已停止")
    applied = app.state.task_state.set_progress(
        task_kind="creator_harvest",
        stage="harvesting",
        message="late update",
        current=2,
        total=5,
        task_id=tid,
        generation=gen,
    )
    assert applied is False
    assert app.state.task_state.to_dict()["status"] == "stopped"


def test_codex_r2_closures_strict_contracts(tmp_path: Path, monkeypatch) -> None:
    import base64
    import io
    import shutil
    from PIL import Image

    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"))
    c = TestClient(app)
    lib_dir = app.state.config_store.get_corpus_library_dir()
    arch_dir = app.state.config_store.get_media_archive_dir()

    # 1. H01: Move byte-exact MD rollback preserves comments & malformed YAML is rejected pre-flight
    uid, md_p, _dist_p, _arch_rel = _seed_single_work(app, domain="coding_ai", item_id="666001")
    commented_md = (
        "---\n"
        "# user comment kept verbatim\n"
        f"work_uid: {uid}\n"
        "item_id: '666001'\n"
        "domain: coding_ai\n"
        "---\n\n# 保留注释\n"
    )
    md_p.write_text(commented_md, encoding="utf-8")
    orig_bytes = md_p.read_bytes()
    orig_move_db = app.state.db.move_work_domain

    def _boom_move(*_a, **_kw):
        raise RuntimeError("boom move DB")

    monkeypatch.setattr(app.state.db, "move_work_domain", _boom_move)
    r_rb = c.post("/api/items/move", headers=HDR, json={"work_uid": uid, "target_domain": "general_inbox"})
    assert r_rb.status_code in (400, 500)
    assert md_p.read_bytes() == orig_bytes
    monkeypatch.setattr(app.state.db, "move_work_domain", orig_move_db)

    md_p.write_text("---\nbad: [unclosed\n---\n# broken\n", encoding="utf-8")
    r_bad_yaml = c.post("/api/items/move", headers=HDR, json={"work_uid": uid, "target_domain": "general_inbox"})
    assert r_bad_yaml.status_code == 400
    assert app.state.db.get_by_uid(uid) is not None

    # 2. M01: media_retained=1 with empty path OR non-empty missing path (even media_retained=0) rejected 409
    uid_m1, md_m1, _d_m1, arch_m1 = _seed_single_work(app, domain="coding_ai", item_id="666002", retain_media=True)
    with app.state.db._connect() as con:
        con.execute("UPDATE works SET media_archive_rel_path = '' WHERE work_uid = ?", (uid_m1,))
        con.commit()
    assert c.post("/api/items/move", headers=HDR, json={"work_uid": uid_m1, "target_domain": "general_inbox"}).status_code == 409

    (arch_dir / arch_m1).unlink(missing_ok=True)
    with app.state.db._connect() as con:
        con.execute("UPDATE works SET media_retained = 0, media_archive_rel_path = ? WHERE work_uid = ?", (arch_m1, uid_m1))
        con.commit()
    assert c.post("/api/items/move", headers=HDR, json={"work_uid": uid_m1, "target_domain": "general_inbox"}).status_code == 409

    # 3. H02: Post-commit staging purge failure returns 200 + cleanup_warning (NEVER rolls back committed DB!)
    uid_d1, md_d1, _d_d1, _a_d1 = _seed_single_work(app, domain="coding_ai", item_id="666003")
    orig_rmtree = shutil.rmtree

    def _boom_rmtree(path, *a, **kw):
        if "delete_item_stage_" in str(path):
            raise OSError("staging dir busy")
        return orig_rmtree(path, *a, **kw)

    monkeypatch.setattr(shutil, "rmtree", _boom_rmtree)
    r_del_warn = c.post("/api/items/delete", headers=HDR, json={"work_uid": uid_d1})
    assert r_del_warn.status_code == 200
    assert r_del_warn.json()["ok"] is True
    assert "cleanup_warning" in r_del_warn.json()
    assert app.state.db.get_by_uid(uid_d1) is None
    assert not md_d1.exists()
    monkeypatch.setattr(shutil, "rmtree", orig_rmtree)

    # ConfigStore._save_raw failure preserves in-memory _data
    store = app.state.config_store
    before_lang = store.get_internal()["ui_language"]

    def _boom_save(_data):
        raise OSError("disk full")

    orig_save = store._save_raw
    monkeypatch.setattr(store, "_save_raw", _boom_save)
    with pytest.raises(OSError):
        store.update({"ui_language": "en" if before_lang == "zh-CN" else "zh-CN"})
    assert store.get_internal()["ui_language"] == before_lang
    monkeypatch.setattr(store, "_save_raw", orig_save)

    # 4. H03: Passing doc_path in topic B whose frontmatter carries stale topic A work_uid returns 409
    uid_a, _md_a, _da, _aa = _seed_single_work(app, domain="coding_ai", item_id="666004")
    spoof_md = lib_dir / "general_inbox" / "_singles" / "raw" / "20261228_666004.md"
    spoof_md.parent.mkdir(parents=True, exist_ok=True)
    spoof_md.write_text(f"---\nwork_uid: {uid_a}\nitem_id: '666004'\ndomain: general_inbox\n---\n# spoof\n", encoding="utf-8")
    r_spoof = c.post("/api/items/delete", headers=HDR, json={"doc_path": spoof_md.relative_to(lib_dir).as_posix()})
    assert r_spoof.status_code == 409
    assert r_spoof.json()["code"] == "IDENTITY_MISMATCH"
    assert app.state.db.get_by_uid(uid_a) is not None
    assert spoof_md.is_file()

    # 5. H04: Single distill rejects mismatched request domain with 409
    r_dd = c.post("/api/distill/run_single", headers=HDR, json={"work_uid": uid_a, "domain": "general_inbox"})
    assert r_dd.status_code == 409
    assert r_dd.json()["code"] == "IDENTITY_MISMATCH"

    # 6. H05 + M03: Explicit llm_api_key="" sends NO Auth header; cross-host VLM doesn't reuse LLM key; missing usage rejected; Pillow decodes JPEG
    app.state.config_store.update({"llm": {"base_url": "https://llm.example.com/v1", "model": "llm-m", "api_key": "sk-SECRET99"}})
    seen_calls: list[dict] = []
    fake_mode = {"no_usage": False}

    class _R2FakeClient:
        def __init__(self, **_kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def post(self, url, headers=None, json=None):
            seen_calls.append({"url": url, "headers": headers or {}, "json": json})
            body = {"choices": [{"message": {"content": "OK"}}]}
            if not fake_mode["no_usage"]:
                body["usage"] = {"prompt_tokens": 3, "completion_tokens": 1}
            return httpx.Response(200, json=body)

    monkeypatch.setattr("corpus_factory.distill.llm_provider.httpx.Client", _R2FakeClient)
    r_clr_key = c.post(
        "/api/settings/test_llm",
        headers=HDR,
        json={"target": "vlm", "base_url": "https://llm.example.com/v1", "model": "vlm-m", "api_key": "", "llm_api_key": ""},
    )
    assert r_clr_key.json()["ok"] is True
    assert "Authorization" not in seen_calls[-1]["headers"]

    r_xhost = c.post(
        "/api/settings/test_llm",
        headers=HDR,
        json={"target": "vlm", "base_url": "https://other.example.org/v1", "model": "vlm-m", "api_key": ""},
    )
    assert r_xhost.json()["ok"] is True
    assert "Authorization" not in seen_calls[-1]["headers"]

    img_url = seen_calls[-1]["json"]["messages"][0]["content"][1]["image_url"]["url"]
    img_bytes = base64.b64decode(img_url.split(",", 1)[1])
    with Image.open(io.BytesIO(img_bytes)) as im:
        assert im.format == "JPEG" and im.size == (4, 4)

    fake_mode["no_usage"] = True
    r_nousage = c.post("/api/settings/test_llm", headers=HDR, json={"target": "llm"})
    assert r_nousage.json()["ok"] is False and r_nousage.json()["code"] == "INVALID_RESPONSE"

    # 7. M02: Whitespace-padded cookie expires rejected
    ws_cookie = ".youtube.com\tTRUE\t/\tTRUE\t 2147483647 \tSID\tval\n"
    assert c.post("/api/auth/youtube/cookies", headers=HDR, json={"content": ws_cookie}).status_code == 400

    # 8. M06: Old task finish_task cannot overwrite a newer active task
    t1, g1 = app.state.task_state.begin_task("single_capture", "resolving", "t1", current=1, total=4)
    t2, g2 = app.state.task_state.begin_task("creator_harvest", "discovering", "t2", current=0, total=5)
    assert app.state.task_state.finish_task(t1, g1, "idle", "stale close") is False
    st = app.state.task_state.to_dict()
    assert st["task_id"] == t2 and st["status"] == "running"
    assert app.state.task_state.finish_task(t2, g2, "idle", "done") is True

    # 9. M07: refs/main pointing to incomplete revision fails even if another complete snapshot exists
    cache_dir = tmp_path / "hf_cache"
    repo_dir = cache_dir / "models--Systran--faster-whisper-small"
    good_snap = repo_dir / "snapshots" / "rev_good"
    good_snap.mkdir(parents=True)
    for fn in ("model.bin", "config.json", "tokenizer.json"):
        (good_snap / fn).write_text("x", encoding="utf-8")
    bad_snap = repo_dir / "snapshots" / "rev_bad"
    bad_snap.mkdir(parents=True)
    (bad_snap / "model.bin").write_text("x", encoding="utf-8")
    refs_dir = repo_dir / "refs"
    refs_dir.mkdir(parents=True)
    (refs_dir / "main").write_text("rev_bad", encoding="utf-8")
    assert is_whisper_model_cached("small", cache_dir) is False
    (refs_dir / "main").write_text("rev_good", encoding="utf-8")
    assert is_whisper_model_cached("small", cache_dir) is True


def test_post_r3_deterministic_closures(tmp_path: Path, monkeypatch) -> None:
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "ud"))
    c = TestClient(app)
    lib_dir = app.state.config_store.get_corpus_library_dir()
    arch_dir = app.state.config_store.get_media_archive_dir()

    # H01: Non-finite duration_sec rejected pre-flight; post-commit response error never rolls back moved files
    uid_h1, md_h1, _d_h1, _a_h1 = _seed_single_work(app, domain="coding_ai", item_id="888001")
    with app.state.db._connect() as con:
        con.execute("UPDATE works SET duration_sec = 9e999 WHERE work_uid = ?", (uid_h1,))
        con.commit()
    assert c.post("/api/items/move", headers=HDR, json={"work_uid": uid_h1, "target_domain": "general_inbox"}).status_code == 400
    assert md_h1.is_file()
    with app.state.db._connect() as con:
        con.execute("UPDATE works SET duration_sec = 12.5 WHERE work_uid = ?", (uid_h1,))
        con.commit()

    # H02: Concurrent delete_domain rollback of aa preserves committed deletion of bb
    c.post("/api/domains", headers=HDR, json={"slug": "dom_aa", "label": "专题AA", "lens_id": "general_inbox"})
    c.post("/api/domains", headers=HDR, json={"slug": "dom_bb", "label": "专题BB", "lens_id": "general_inbox"})
    _seed_single_work(app, domain="dom_aa", item_id="888010")
    orig_del_dom = app.state.db.delete_by_domain

    def _interleaved_del_dom(slug: str) -> int:
        if slug == "dom_aa":
            # Simulate concurrent successful deletion of dom_bb before dom_aa DB delete fails
            app.state.config_store.remove_domain_entry("dom_bb", hide_if_builtin=False)
            raise RuntimeError("simulated DB failure on aa")
        return orig_del_dom(slug)

    monkeypatch.setattr(app.state.db, "delete_by_domain", _interleaved_del_dom)
    r_aa = c.delete("/api/domains/dom_aa?confirm=true", headers=HDR)
    assert r_aa.status_code == 500
    remaining_slugs = {d["slug"] for d in app.state.config_store.list_domains()}
    assert "dom_aa" in remaining_slugs
    assert "dom_bb" not in remaining_slugs
    monkeypatch.setattr(app.state.db, "delete_by_domain", orig_del_dom)

    # H03: Registered raw doc with stale work_uid returns 409; mismatched distilled note NOT deleted
    uid_h3, md_h3, dist_h3, _a_h3 = _seed_single_work(app, domain="coding_ai", item_id="888003")
    raw_txt = md_h3.read_text(encoding="utf-8")
    md_h3.write_text(raw_txt.replace(uid_h3, "douyin:coding_ai:single:_singles:STALE_UID"), encoding="utf-8")
    r_stale = c.post("/api/items/delete", headers=HDR, json={"doc_path": md_h3.relative_to(lib_dir).as_posix()})
    assert r_stale.status_code == 409
    assert r_stale.json()["code"] == "IDENTITY_MISMATCH"
    assert md_h3.is_file() and app.state.db.get_by_uid(uid_h3) is not None
    md_h3.write_text(raw_txt, encoding="utf-8")

    foreign_dist = dist_h3.parent / "20261228_888003_他主精拆.md"
    foreign_dist.write_text(
        "---\nwork_uid: douyin:coding_ai:single:_singles:OTHER999\nitem_id: 'OTHER999'\ndomain: coding_ai\n---\n# foreign\n",
        encoding="utf-8",
    )
    r_del_h3 = c.post("/api/items/delete", headers=HDR, json={"work_uid": uid_h3})
    assert r_del_h3.status_code == 200
    assert not dist_h3.exists()
    assert foreign_dist.is_file()

    # H04: Redownload re-verifies record after lock acquisition and refuses recreating deleted archive dir
    uid_h4, _md_h4, _d_h4, arch_h4 = _seed_single_work(app, domain="coding_ai", item_id="888004")
    (arch_dir / arch_h4).unlink(missing_ok=True)
    orig_acq = app.state.db.get_by_uid

    call_n = {"n": 0}

    def _vanish_after_first(uid_arg: str):
        call_n["n"] += 1
        if uid_arg == uid_h4:
            return None
        return orig_acq(uid_arg)

    monkeypatch.setattr(app.state.db, "get_by_uid", _vanish_after_first)
    r_rd = c.post("/api/items/888004/redownload_media", headers=HDR, json={"work_uid": uid_h4})
    assert r_rd.status_code == 409
    assert r_rd.json()["code"] == "IDENTITY_MISMATCH"
    monkeypatch.setattr(app.state.db, "get_by_uid", orig_acq)

    # H05: VLM test honors submitted llm_base_url (matches live config merge)
    app.state.config_store.update({"llm": {"base_url": "https://a.example.com/v1", "model": "m1", "api_key": "sk-H05KEY"}})
    seen_auth: list[bool] = []

    class _H05Client:
        def __init__(self, **_kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def post(self, _url, headers=None, json=None):
            seen_auth.append("Authorization" in (headers or {}))
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "OK"}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}},
            )

    monkeypatch.setattr("corpus_factory.distill.llm_provider.httpx.Client", _H05Client)
    # LLM base moved A -> B while VLM stays A => must NOT reuse key
    c.post(
        "/api/settings/test_llm",
        headers=HDR,
        json={"target": "vlm", "base_url": "https://a.example.com/v1", "llm_base_url": "https://b.example.com/v1", "model": "v1", "api_key": ""},
    )
    assert seen_auth[-1] is False
    # Both moved A -> B => MUST reuse key
    c.post(
        "/api/settings/test_llm",
        headers=HDR,
        json={"target": "vlm", "base_url": "https://b.example.com/v1", "llm_base_url": "https://b.example.com/v1", "model": "v1", "api_key": ""},
    )
    assert seen_auth[-1] is True

    # M01: media_retained=0 with existing path OR another work's path returns 409
    uid_m1a, _md_m1a, _d_m1a, arch_m1a = _seed_single_work(app, domain="coding_ai", item_id="888021", retain_media=True)
    uid_m1b, _md_m1b, _d_m1b, arch_m1b = _seed_single_work(app, domain="coding_ai", item_id="888022", retain_media=True)
    with app.state.db._connect() as con:
        con.execute("UPDATE works SET media_retained = 0 WHERE work_uid = ?", (uid_m1a,))
        con.commit()
    assert c.post("/api/items/move", headers=HDR, json={"work_uid": uid_m1a, "target_domain": "general_inbox"}).status_code == 409
    with app.state.db._connect() as con:
        con.execute("UPDATE works SET media_retained = 1, media_archive_rel_path = ? WHERE work_uid = ?", (arch_m1b, uid_m1a))
        con.commit()
    r_cross = c.post("/api/items/move", headers=HDR, json={"work_uid": uid_m1a, "target_domain": "general_inbox"})
    assert r_cross.status_code == 409
    assert r_cross.json()["code"] == "IDENTITY_MISMATCH"
    assert (arch_dir / arch_m1a).is_file() and (arch_dir / arch_m1b).is_file()

    # M06: Empty resume queue does NOT overwrite active running task
    tid_m6, gen_m6 = app.state.task_state.begin_task("batch_distill", "distilling", "active", current=1, total=3)
    r_res = c.post("/api/tasks/resume", headers=HDR, json={})
    assert r_res.status_code == 200
    assert app.state.task_state.to_dict()["status"] == "running"
    assert app.state.task_state.finish_task(tid_m6, gen_m6, "idle", "done") is True


def test_all_11_builtin_lenses_have_3_hard_constraints() -> None:
    assert len(BUILTIN_LENSES) == 11
    for lid, lens in BUILTIN_LENSES.items():
        p_zh = lens.build_creator_prompt({"creator": "c"}, output_language="zh-CN")
        p_en = lens.build_creator_prompt({"creator": "c"}, output_language="en")
        assert "强制保留量化与具体锚点" in p_zh, lid
        assert "客观事实与主观观点硬分离" in p_zh, lid
        assert "场景 -> 动作 -> 踩坑红线" in p_zh, lid
        assert "Scenario -> Action -> Pitfall Redline" in p_en, lid
