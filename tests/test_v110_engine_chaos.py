"""Stage 3A-3 的 SQLite、线程、进程和 ASGI 故障注入。"""

import json
import os
import sqlite3
import sys
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import psutil
import pytest
from fastapi.testclient import TestClient

from corpus_factory import proc_guard as guard
from corpus_factory.adapters import DouyinAdapter, YouTubeAdapter
from corpus_factory.adapters.base import DiscoveryResult, IncrementalStopTracker, observe_http
from corpus_factory.adapters.douyin.adapter import RefreshIdentityError
from corpus_factory.db import StateDB, StaleExecutionGenError
from corpus_factory.distill.llm_provider import OpenAICompatibleProvider
from corpus_factory.engine.error_classifier import YouTubeAuthStateStore, classify_error
from corpus_factory.engine.job_engine import (ACTIVE_JOB_STATUSES, ITEM_ALLOWED_TRANSITIONS,
                                             ActiveWorkRegistry, CaptureJobEngine, JobConflictError)
from corpus_factory.engine.recovery import item_fields
from corpus_factory.media import whisper_engine as whisper
from corpus_factory.media.ffmpeg_tools import run_observed
from corpus_factory.models import SubtitleSegment, WorkMetadata
from corpus_factory.paths import build_runtime_paths
from corpus_factory.web import create_app


@pytest.fixture
def runtime(tmp_path):
    paths = build_runtime_paths(user_data_dir=tmp_path / "ud")
    paths.ensure_dirs()
    (paths.default_corpus_library_dir / "d").mkdir()
    return paths


@pytest.fixture
def engine(runtime):
    return CaptureJobEngine(StateDB(runtime.state_db_path), runtime, backoff=(0, 0))


def work(i):
    return WorkMetadata("youtube", str(i), "d", "c", "video", f"https://youtu.be/{i:011d}")


def batch(engine, n, **kw):
    return engine.create_job(platform="youtube", domain="d", creator_slug="c",
                             items=[work(i) for i in range(n)], **kw)["job_id"]


def conserved(engine, jid):
    job = engine.db.get_job(jid)
    rows = engine.db.list_items(jid)
    assert sum(job[k + "_count"] for k in ITEM_ALLOWED_TRANSITIONS) == len(rows) == job["total_discovered"]
    for key in ITEM_ALLOWED_TRANSITIONS:
        assert job[key + "_count"] == sum(r["status"] == key for r in rows)
    return rows


def scripted(*errors):
    def process(row, token):
        message = errors[int(row["item_id"])]
        if message:
            raise RuntimeError(message)
        return {}
    return process


def test_c01_mixed_18_real_publish_and_stall(engine):
    auth = YouTubeAuthStateStore(engine.paths)
    adapter = YouTubeAdapter(auth_store=auth)
    engine.adapters = {"youtube": adapter}
    attempts = []
    pm = guard.ProcessTreeManager()

    def subtitles(url, tmp, cancel_event):
        idx = int(url.rsplit("/", 1)[1])
        if idx in (2, 3, 4):
            raise RuntimeError(["Sign in members-only", "confirm your age", "upcoming premiere"][idx - 2])
        if idx == 5:
            attempts.append(idx)
            run_observed(pm, [sys.executable, "-B", "-c", "import time;time.sleep(30)"],
                         timeout=5, stall_timeout=0.15, cancel_event=cancel_event)
        return [SubtitleSegment(0, 2, "正文直通")]

    adapter.fetch_subtitles_via_ytdlp = subtitles
    adapter.download_media = lambda *a, **kw: pytest.fail("字幕直通不得下载")
    jid = batch(engine, 18)
    result = engine.run_job(jid)
    rows = conserved(engine, jid)
    assert result["status"] == "completed_with_issues" and result["succeeded_count"] == 14, result["error_summary"]
    assert result["skipped_permanent_count"] == 3 and attempts == [5] * 3
    assert rows[5]["error_code"] == "PROC_STALL_TIMEOUT" and rows[5]["status"] == "failed_retryable"
    assert rows[-1]["delivery_mode"] == "subtitle_direct" and not pm.active_pids()
    assert auth.snapshot()["platform_verification_state"] == "clear"


@pytest.mark.parametrize("errors,paused,streak", [
    (["断网", "503", "NET_TIMEOUT", ""], True, 3),
    (["503", "members-only", "503", "503", ""], True, 3),
    (["503", "503", "", "503"], False, 1),
    (["503"] * 3, False, 3),
])
def test_c02_c03_breaker(engine, errors, paused, streak):
    jid = batch(engine, len(errors))
    result = engine.run_job(jid, scripted(*errors))
    assert result["status"] == ("paused_circuit_breaker" if paused else "completed_with_issues")
    assert result["consecutive_transient_failures"] == streak
    rows = conserved(engine, jid)
    assert all(r["attempt_count"] == 3 for r in rows if r["status"] == "failed_retryable")
    if paused:
        assert rows[-1]["status"] == "pending"
        assert engine.resume(jid)["consecutive_transient_failures"] == 0
        assert engine.run_job(jid, scripted(*errors))["status"] == "completed_with_issues"


@pytest.mark.parametrize("message,code", [
    ("Sign in members-only", "YT_MEMBERS_ONLY"), ("Sign in to confirm your age", "YT_AGE_RESTRICTED"),
    ("Sign in upcoming premiere", "YT_PREMIERE_UPCOMING"), ("Sign in not a bot", "YT_BOT_OR_LOGIN"),
    ("cookies expired", "YT_COOKIES_EXPIRED"),
])
@pytest.mark.parametrize("change", ["missing", "same", "replace", "delete", "aba"])
def test_c04_c05_c22_auth_concurrent(runtime, monkeypatch, message, code, change):
    store = YouTubeAuthStateStore(runtime)
    digest = store._digest

    def unlocked_digest():
        assert not store.youtube_auth_lock.locked()
        return digest()

    monkeypatch.setattr(store, "_digest", unlocked_digest)
    if change != "missing":
        store.upload(b"first")
    assert classify_error(message, "youtube").error_code == code
    entered, release = threading.Event(), threading.Event()

    def probe(*a, **kw):
        entered.set()
        assert release.wait(5)
        return SimpleNamespace(returncode=1, stdout=b"", stderr=message.encode())

    monkeypatch.setattr("corpus_factory.media.ffmpeg_tools.run_observed", probe)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(YouTubeAdapter(auth_store=store)._execute, [], 1, None)
        assert entered.wait(3)
        if change == "replace":
            store.upload(b"next")
        elif change == "delete":
            store.delete()
        elif change == "aba":
            store.delete()
            store.upload(b"first")
        release.set()
        future.result(5)
    state = store.snapshot()
    assert (state["cookie_health"] == "expired") == (change == "same" and code == "YT_COOKIES_EXPIRED")
    assert (state["platform_verification_state"] == "required") == (
        code == "YT_BOT_OR_LOGIN" and change in ("missing", "same"))


@pytest.mark.parametrize("cancel", [False, True])
def test_c08_pause_insert_resume_c21_cancel_priority(engine, cancel):
    jid = batch(engine, 2)
    entered, release = threading.Event(), threading.Event()

    def blocked(row, token):
        entered.set()
        assert release.wait(5)
        return {}

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(engine.run_job, jid, blocked)
        assert entered.wait(3)
        assert engine.pause(jid)["status"] == "pausing"
        if cancel:
            assert engine.cancel(jid)["status"] == "cancelled"
        release.set()
        assert future.result(5)["status"] == ("cancelled" if cancel else "paused_user")
    assert not engine.registry.has_active_work()
    if not cancel:
        assert engine.run_job(batch(engine, 1), scripted(""))["status"] == "completed"
        assert engine.resume(jid)["execution_gen"] == 1
        assert engine.run_job(jid, scripted("", ""))["status"] == "completed"
    with pytest.raises(StaleExecutionGenError):
        engine.db.update_item(jid, 0, conserved(engine, jid)[0]["work_uid"], status="running")


@pytest.mark.parametrize("case", ["deleted", "uid", "conflict", "empty", "missing", "valid", "force"])
def test_c08_c19_file_identity(engine, case):
    jid = batch(engine, 1, force_full_rescan=case == "force")
    uid = engine.db.list_items(jid)[0]["work_uid"]
    md = engine.library / "d" / "old.md"
    engine.db.upsert_work(work(0), status="completed", output_md_path="d/old.md")
    if case == "deleted":
        md.parent.rename(engine.library / "gone")
    elif case == "uid":
        with engine.db.transaction() as con:
            con.execute("UPDATE capture_job_items SET creator_slug='other'")
    elif case != "missing":
        key = "foreign" if case == "conflict" else uid
        md.write_text("" if case == "empty" else f"---\nwork_uid: {key}\n---\n旧稿", "utf8")
    result = engine.run_job(jid, scripted("503" if case == "force" else ""))
    if case in ("deleted", "uid", "conflict"):
        assert result["status"] == "failed_fatal" and result["error_code"] == "IDENTITY_CONFLICT"
    elif case == "force":
        assert result["failed_retryable_count"] == 1 and engine.db.get_by_uid(uid)["status"] == "completed"
        assert "旧稿" in md.read_text("utf8")
    elif case == "valid":
        assert result["skipped_existing_count"] == 1
    else:
        assert result["succeeded_count"] == 1


def test_c09_c10_immutable_fatal_and_retry(engine):
    jid = batch(engine, 4)
    with pytest.raises(JobConflictError):
        engine.archive_job(jid)
    result = engine.run_job(jid, scripted("503", "upcoming premiere", "no space left", ""))
    rows = conserved(engine, jid)
    assert result["status"] == "failed_fatal" and rows[2]["attempt_count"] == 1
    assert rows[3]["status"] == "pending"
    for child, ids in [(engine.retry_failed(jid), ["0"]), (engine.rebuild_remaining(jid), ["0", "2", "3"]),
                       (engine.rebuild_remaining(jid, scope="include_upcoming"), ["0", "1", "2", "3"])]:
        assert child["parent_job_id"] == jid
        assert [r["item_id"] for r in conserved(engine, child["job_id"])] == ids
    assert engine.db.get_job(jid) == result
    assert engine.archive_job(jid)["archived"] == 1


def test_c18_c19_transaction_and_page_invariants(engine):
    db = engine.db
    jid = batch(engine, 0)
    a, b, c = [item_fields(work(i)) for i in range(3)]
    stats = db.insert_discovery_page(jid, 0, [a, a, b], raw_count=4, rejected_count=1)
    assert stats == dict(page_raw_count=4, page_valid_count=3, page_inserted_count=2,
                         page_duplicate_count=1, page_rejected_count=1)
    for seq, row in [(2, a), (3, b), (1, c), (3, dict(c, canonical_url=""))]:
        with pytest.raises(sqlite3.IntegrityError):
            with db.transaction() as con:
                db.upsert_work_in_tx(con, work(2))
                db.create_item_in_tx(con, jid, 0, seq_index=seq, **row)
        assert not db.get_by_uid(c["work_uid"])
        assert len(conserved(engine, jid)) == 2
    with db.transaction() as con:
        db.upsert_work_in_tx(con, work(0))
        for status in ("running", "pending", "running", "interrupted", "succeeded"):
            db.update_item_in_tx(con, jid, 0, a["work_uid"], status=status)
            before = db.get_job_in_tx(con, jid)
            counts = db.reconcile_counts_in_tx(con, jid, 0)
            assert counts["total_discovered"] == 2 and all(before[k] == n for k, n in counts.items())
    assert db.get_by_uid(a["work_uid"]) and conserved(engine, jid)[0]["status"] == "succeeded"


def test_p3_01_10000(engine):
    jid = batch(engine, 10000)
    start = time.perf_counter()
    counts = engine.db.reconcile_counts(jid, 0)
    elapsed = time.perf_counter() - start
    print(f"P3-01 10000 items {elapsed * 1000:.2f} ms")
    assert counts["total_discovered"] == sum(v for k, v in counts.items() if k.endswith("_count")) == 10000
    assert elapsed < 2


@pytest.mark.parametrize("case", ["expired", "403", "html", "mixed", "mismatch"])
def test_c08_c12_refresh(tmp_path, case):
    calls = []
    iid = "7411111111111111111"
    old = WorkMetadata("douyin", iid, "d", "c", "video", f"https://www.douyin.com/video/{iid}",
                       video_url="https://cdn.test/old")
    data = b"ftyp" + bytes(512)

    def resolve(url):
        calls.append("refresh")
        return replace(old, video_url="https://cdn.test/new", item_id="999" if case == "mismatch" else iid)

    def serve(req):
        calls.append(req.url.path)
        if req.url.path == "/new":
            return httpx.Response(200, content=data)
        if case == "html":
            return httpx.Response(200, text="<html>verification</html>", headers={"Content-Type": "text/html"})
        return httpx.Response(503 if req.url.path == "/backup" else 403)

    adapter = DouyinAdapter(tmp_path / "profile", resolver=resolve, http_transport=httpx.MockTransport(serve))
    opts = dict(cancel_event=threading.Event(), urls_fetched_at=time.time() - (901 if case == "expired" else 30))
    if case == "mixed":
        opts["candidate_urls"] = [old.video_url, "https://backup.test/backup"]
    if case == "mismatch":
        with pytest.raises(RefreshIdentityError) as err:
            adapter.download_media(old, tmp_path, **opts)
        assert err.value.status_code == 409 and not (tmp_path / f"{iid}.mp4").exists()
        return
    assert adapter.download_media(old, tmp_path, **opts).read_bytes() == data
    assert calls.count("refresh") == 1 and calls[-1] == "/new"
    assert ("/old" in calls) == (case != "expired")
    if case == "mixed":
        assert "/backup" in calls


def test_c22_short_page_corruption_and_sets():
    adapter = YouTubeAdapter()
    seen = []
    payload = {"entries": [{"id": "abcdefghijk"}]}

    def fake(args):
        seen.append(args)
        return payload

    adapter._run_ytdlp_json = fake
    args = dict(domain="d", creator_slug="c", page_size=2, page_index=1)
    url = "https://www.youtube.com/@example"
    assert adapter.discover_page(url, **args).discovery_complete
    assert seen[0][-1] == url + "/videos" and seen[0][-4] == "3" and seen[0][-2] == "4"
    for invalid in ({"bad_lines": 1}, {"truncated": True}, {"entries": [{}]}, {"exit_code": 1}):
        payload = {"entries": [], **invalid}
        with pytest.raises(RuntimeError, match="MEDIA_CORRUPT_FINAL"):
            adapter.discover_page(url, **args)
    tracker = IncrementalStopTracker(since_date="2025-01-01")
    tracker.observe(replace(work(1), publish_date="20240101"), already_completed=False)
    tracker.observe(work(2), already_completed=True)
    tracker.observe(work(3), already_completed=False)
    saved = json.loads(json.dumps(tracker.to_state_dict()))
    restored = IncrementalStopTracker.from_state_dict(saved)
    assert restored.new_eligible_ids == {"3"}
    assert restored.eligible_ids == {"2", "3"} and restored.seen_ids == {"1", "2", "3"}


def test_c22_head_before_partial_anchor_and_doubled_tail(engine):
    jid = batch(engine, 2)
    engine.db.update_job(jid, 0, status="interrupted", discovery_complete=0,
                         cursor_json={"next_page_index": 10, "boundary_anchor_ids": ["1", "missing"]})
    engine.resume(jid)
    pages = []

    def fetch(index, token):
        pages.append(index)
        ids = {0: [100], 1: [101, 0], 4: [1]}.get(index, [10 + index])
        return DiscoveryResult([work(i) for i in ids], extra={"discovery_complete": index == 5})

    result = engine.run_job(jid, lambda *_: {}, fetch_page=fetch)
    assert result["status"] == "completed"
    assert pages == [0, 1, 7, 8, 9, 4, 5]
    assert {"100", "101"} <= {r["item_id"] for r in conserved(engine, jid)}
    state = IncrementalStopTracker.from_state_dict(json.loads(result["cursor_json"])["tracker"])
    assert {"100", "101"} <= state.new_eligible_ids


@pytest.mark.parametrize("llm", [False, True])
def test_c07_c23_stalled_body_close(llm, monkeypatch):
    entered, closed, drained, cancel = (threading.Event() for _ in range(4))

    class Body(httpx.SyncByteStream):
        def __iter__(self):
            entered.set()
            assert closed.wait(3)
            assert drained.wait(20)
            raise httpx.ReadError("closed")
            yield b""  # 生成器在首字节前阻塞

    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, stream=Body())))
    close = client.close

    def closing():
        close()
        closed.set()

    monkeypatch.setattr(client, "close", closing)

    def run():
        if llm:
            provider = OpenAICompatibleProvider({"llm": {"base_url": "https://example.test", "model": "demo"}})
            monkeypatch.setattr(provider, "_build_client", lambda: client)
            provider.chat_text("hello", cancel_event=cancel)
        else:
            with observe_http(client, None, stall_timeout=0.15):
                client.get("https://example.test")

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(run)
        assert entered.wait(2)
        start = time.monotonic()
        if llm:
            cancel.set()
        assert closed.wait(1) and client.is_closed and not future.done()
        assert time.monotonic() - start < 1
        if llm:
            # 模拟关闭 Client 后底层读取仍未退出，超过桌面排空预算也不能提前返回。
            assert not drained.wait(15.05) and not future.done()
        drained.set()
        with pytest.raises(InterruptedError if llm else TimeoutError, match="已取消" if llm else "PROC_STALL_TIMEOUT"):
            future.result(3)


@pytest.mark.parametrize("case", ["cpu", "cancel", "deadline"])
def test_c23_whisper_worker_cpu_and_drain(tmp_path, monkeypatch, case):
    path = tmp_path / "long.wav"
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, 100, 0, "NONE", ""))
        wav.writeframes(bytes(122000))
    event, entered, release, exited = (threading.Event() for _ in range(4))

    def inference(*args):
        entered.set()
        try:
            if case == "cpu":
                end = time.monotonic() + 0.65
                while time.monotonic() < end:
                    sum(range(10000))
            else:
                assert release.wait(4)
            return "late"
        finally:
            exited.set()

    monkeypatch.setattr(whisper, "_transcribe", inference)
    before = whisper.process_cpu_seconds()
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(whisper.transcribe_wav_with_vad, path, cancel_event=event, stall_timeout=0.1,
                             observation_deadline=time.monotonic() + (0.15 if case == "deadline" else 5))
        assert entered.wait(2)
        if case == "cpu":
            assert future.result(3) == "late" and whisper.process_cpu_seconds() - before > 0.1
        else:
            if case == "cancel":
                event.set()
            time.sleep(0.35)
            assert not future.done() and path.exists() and not exited.is_set()
            release.set()
            with pytest.raises(InterruptedError if case == "cancel" else TimeoutError):
                future.result(3)
        assert exited.is_set()


WIN = pytest.mark.skipif(os.name != "nt", reason="Win32 Job Object")


def command(script):
    return [sys.executable, "-B", "-c", script]


@WIN
@pytest.mark.parametrize("early", [True, False])
def test_c06_c24_tree_zero_before_close(tmp_path, monkeypatch, early):
    locked = tmp_path / "held"
    leaf = command(f"import os,time;f=open({str(locked)!r},'w');print(os.getpid(),file=f,flush=True);time.sleep(60)")
    middle = command(f"import subprocess,time;subprocess.Popen({leaf!r});time.sleep(60)")
    parent = command(f"import subprocess,time;subprocess.Popen({middle!r});time.sleep({0 if early else 60})")
    proc = guard.Win32SuspendedProcess(parent)
    zero = []
    read = proc._active

    def active():
        assert proc.hJob
        value = read()
        zero.append(value)
        return value

    monkeypatch.setattr(proc, "_active", active)
    try:
        assert not proc.hThread
        deadline = time.monotonic() + 8
        while not (locked.exists() and locked.stat().st_size):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        pid = int(locked.read_text())
        if early:
            assert guard._wait(proc.hProcess, 3000) == guard.WAIT_OBJECT_0
        assert active() >= (2 if early else 3)  # venv 启动器也可能留在 Job 内
        with pytest.raises(PermissionError):
            locked.rename(tmp_path / "moved")
    finally:
        result = proc.stop()
    assert result.stopped and not result.still_alive and zero[-1] == 0 and not proc.hJob
    locked.rename(tmp_path / "released")
    deadline = time.monotonic() + 2
    while psutil.pid_exists(pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not psutil.pid_exists(pid)


@WIN
@pytest.mark.parametrize("failure", ["resume", "assign", "timeout", "wait_failed"])
def test_c06_c24_startup_handles(monkeypatch, failure):
    p = guard.Win32SuspendedProcess.__new__(guard.Win32SuspendedProcess)
    with monkeypatch.context() as m:
        if failure == "resume":
            m.setattr(guard, "_resume", lambda *_: guard.WAIT_FAILED)
        else:
            m.setattr(guard, "_assign", lambda *_: 0)
        if failure in ("timeout", "wait_failed"):
            m.setattr(guard, "_wait", lambda *_: guard.WAIT_TIMEOUT if failure == "timeout" else guard.WAIT_FAILED)
        with pytest.raises(OSError) as exc:
            p.__init__(command("import time; time.sleep(60)"))
        result = exc.value.stop_result
    if failure in ("timeout", "wait_failed"):
        try:
            assert result.still_alive and not result.stopped
            assert p.hProcess and p.hJob and p.unsettled[p.pid] is p
        finally:
            assert p.stop().stopped
    else:
        assert result.stopped
    assert not any((p.hProcess, p.hThread, p.hJob, p.out_r, p.err_r))


@WIN
@pytest.mark.parametrize("broken", [False, True])
def test_c24_full_json_eof_pump(tmp_path, broken):
    def progress(name, size):
        if broken:
            raise OSError("pump broken")

    proc = guard.Win32SuspendedProcess(command("import json;print(json.dumps({'value':'x'*5000000}))"),
                                       progress_callback=progress, tmp_dir=tmp_path)
    result = proc.wait(6)
    if result.still_alive:
        result = proc.stop()
    if broken:
        assert not result.stopped and not result.eof_ok and "pump broken" in str(result.io_errors)
        proc.close_after_io_error()
    else:
        assert result.stopped and result.eof_ok and proc.stdout_spill_path.is_file()
        assert json.loads(proc.stdout)["value"] == "x" * 5000000


def test_desktop_tokens_and_gate(runtime):
    called = []
    app = create_app(runtime_paths=runtime, require_session_token=True, bound_port=18765,
                     desktop_hooks={k: (lambda name=k: called.append(name)) for k in ("activate", "shutdown")})
    tokens = app.state.session_token_manager
    client = TestClient(app, base_url="http://127.0.0.1:18765", follow_redirects=False)
    assert client.get("/api/health").status_code == 200
    assert "等待桌面" in client.get("/").text
    assert client.get("/api/jobs").json()["code"] == "SESSION_TOKEN_INVALID"
    assert client.get("/api/library/asset").status_code == 401
    session = {"X-YB-Session-Token": tokens.session_token}
    assert client.get("/api/jobs", headers=session).status_code == 200
    tokens._clock = lambda: 1
    expired = tokens.issue_boot_ticket()
    tokens._clock = lambda: 32
    assert client.get("/_desktop_boot?ticket=" + expired).status_code == 403
    url = "/_desktop_boot?ticket=" + tokens.issue_boot_ticket()
    res = client.get(url)
    assert res.status_code == 302 and res.headers["location"] == "/"
    assert res.headers["cache-control"] == "no-store, max-age=0" and res.headers["referrer-policy"] == "no-referrer"
    assert all(v in res.headers["set-cookie"].lower() for v in ("httponly", "samesite=strict", "path=/"))
    assert client.get(url).json()["code"] == "BOOT_TICKET_INVALID"
    assert "等待桌面" not in client.get("/").text and client.get("/api/jobs").status_code == 200
    assert client.get("/api/library/asset").status_code == 422
    assert client.post("/api/tasks/stop").status_code == 401
    for key in ("Host", "Origin", "Referer"):
        value = "localhost:18766" if key == "Host" else "http://localhost:18766"
        assert client.post("/api/tasks/stop", headers={**session, key: value}).status_code == 403
    assert client.post("/api/tasks/stop", headers=session).status_code == 200
    for name in ("activate", "shutdown"):
        path = "/api/desktop/" + name
        wake = {"X-YB-Wake-Token": tokens.wake_token}
        assert client.post(path, headers=session).json()["code"] == "WAKE_TOKEN_INVALID"
        assert client.post(path, headers={**wake, "Host": "localhost:1"}).status_code == 403
        assert client.post(path, headers=wake).status_code == 200
    assert called == ["activate", "shutdown"]
    runtime.recovery_pending_path.write_text("{}", "utf8")
    assert client.post("/api/jobs/capture", headers=session).json()["code"] == "DB_RECOVERY_REQUIRED"
    runtime.recovery_pending_path.rename(runtime.tmp_dir / "done.json")
    assert app.state.active_work_registry.try_begin_shutdown_if_idle() == (True, [])
    for res in (client.post("/api/jobs/capture", headers=session), client.get("/api/library/export_docx")):
        assert res.status_code == 503 and res.json()["code"] == "SHUTTING_DOWN"


def test_registry_six_and_atomic_gate():
    registry = ActiveWorkRegistry()
    events = {k: threading.Event() for k in ("capture_job", "single_capture", "redownload_media",
                                             "distill_single", "distill_batched", "distill_fusion")}
    for kind, event in events.items():
        assert registry.try_register(kind, kind, "d", event)
    ok, active = registry.try_begin_shutdown_if_idle()
    assert not ok and {r["op_kind"] for r in active} == set(events)
    assert registry.cancel_all() == 6 and all(e.is_set() for e in events.values())
    for kind in events:
        assert registry.unregister(kind)
    barrier = threading.Barrier(2)

    def submit():
        barrier.wait()
        return registry.try_register("new", "single_capture", "d", threading.Event())

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(submit)
        barrier.wait()
        closed, snapshot = registry.try_begin_shutdown_if_idle()
        assert closed != future.result() and bool(snapshot) != closed


def wait_idle(registry):
    deadline = time.monotonic() + 6
    while registry.has_active_work():
        assert time.monotonic() < deadline, registry.snapshot()
        time.sleep(0.02)


def test_c21_parallel_idempotent_resume_fuse_stop(runtime, monkeypatch):
    app = create_app(runtime_paths=runtime)
    engine = app.state.job_engine
    registry = app.state.active_work_registry
    client = TestClient(app, base_url="http://localhost")
    capture, fusion = threading.Event(), threading.Event()
    signals = []
    attempts = []

    def discover(*args, cancel_event, **kw):
        attempts.append(cancel_event)
        if len(attempts) == 1:
            raise RuntimeError("Sign in not a bot")
        signals.append(cancel_event)
        capture.set()
        assert cancel_event.wait(8)
        raise InterruptedError("cancelled")

    def fuse(*, cancel_event, **kw):
        signals.append(cancel_event)
        fusion.set()
        assert cancel_event.wait(8)
        raise InterruptedError("cancelled")

    monkeypatch.setattr(engine.adapters["youtube"], "discover_page", discover)
    monkeypatch.setattr("corpus_factory.web.app.run_incremental_fusion_mode_a", fuse)
    payload = dict(domain="d", url="https://www.youtube.com/@example", client_request_id="request")
    with ThreadPoolExecutor(4) as pool:
        responses = list(pool.map(lambda _: client.post("/api/jobs/capture", json=payload), range(4)))
        assert all(r.status_code == 202 for r in responses), responses[0].text
        ids = {r.json()["job"]["job_id"] for r in responses}
        assert len(ids) == 1
        jid = ids.pop()
        wait_idle(registry)
        assert len(attempts) == 1 and engine.db.get_job(jid)["status"] == "paused_auth"
        conflict = client.post("/api/jobs/capture", json=dict(payload, domain="other"))
        assert conflict.status_code == 409 and conflict.json()["code"] == "CLIENT_REQUEST_ID_CONFLICT"
        assert client.post(f"/api/jobs/{jid}/archive").status_code == 409
        app.state.proc_manager.stop_event.set()
        res = client.post("/api/tasks/resume", json={"task_id": jid})
        assert res.status_code == 202 and res.json()["job"]["execution_gen"] == 1
        assert capture.wait(3) and not app.state.proc_manager.stop_event.is_set()
        f = pool.submit(client.post, "/api/distill/fuse", json={"domain": "tutorial_skills"})
        assert fusion.wait(3) and len(set(signals)) == 2
        assert {x["op_kind"] for x in registry.snapshot()} == {"capture_job", "distill_fusion"}
        assert client.post("/api/tasks/stop").status_code == 200
        assert f.result(5).status_code == 499
    wait_idle(registry)
    assert all(s.is_set() for s in signals) and app.state.proc_manager.stop_event.is_set()
    assert engine.db.get_job(jid)["status"] == "cancelled"
    assert client.post(f"/api/jobs/{jid}/archive").json()["job"]["archived"]
    assert not client.get("/api/jobs").json()["jobs"]
    assert len(client.get("/api/jobs?include_archived=true&domain=d&status=cancelled").json()["jobs"]) == 1


def test_c09_job_routes_and_pagination(runtime, monkeypatch):
    app = create_app(runtime_paths=runtime)
    engine = app.state.job_engine
    engine.backoff = (0, 0)
    client = TestClient(app, base_url="http://localhost")
    jid = batch(engine, 3)
    engine.run_job(jid, scripted("503", "no space left", ""))
    page = client.get(f"/api/jobs/{jid}?limit=1&page=2").json()
    assert page["kpi"]["difference"] == 0 and page["items"][0]["item_id"] == "1"
    monkeypatch.setattr(engine, "_process_adapter", lambda *a: {})
    for path, count in [(f"jobs/{jid}/retry_failed", 1), (f"jobs/{jid}/rebuild_remaining", 3),
                        ("items/youtube:d:creator:c:2/retry", 1)]:
        response = client.post("/api/" + path)
        assert response.status_code == 202
        child = response.json()["job"]
        wait_idle(engine.registry)
        assert engine.db.get_job(child["job_id"])["succeeded_count"] == count
    assert client.post(f"/api/jobs/{jid}/rebuild_remaining", json={"scope": "bad"}).status_code == 400
    assert client.post(f"/api/jobs/{jid}/archive").status_code == 200


def test_nine_active_status_mutation_conflicts(runtime):
    app = create_app(runtime_paths=runtime)
    engine = app.state.job_engine
    client = TestClient(app, base_url="http://localhost")
    domain = "tutorial_skills"
    w = replace(work(0), domain=domain)
    engine.db.upsert_work(w)
    jid = engine.create_job(platform="youtube", domain=domain, items=[w])["job_id"]
    assert len(ACTIVE_JOB_STATUSES) == 9
    for status in ACTIVE_JOB_STATUSES:
        engine.db.update_job(jid, 0, status=status)
        body = dict(work_uid=item_fields(w)["work_uid"], target_domain="coding_ai")
        for response in [client.delete(f"/api/domains/{domain}"), client.post("/api/items/delete", json=body),
                         client.post("/api/items/move", json=body)]:
            assert response.status_code == 409 and response.json()["code"] == "ACTIVE_JOB_CONFLICT", response.text


def test_c18_real_checkpoints_and_legacy_async_routes(runtime, monkeypatch):
    app = create_app(runtime_paths=runtime)
    client = TestClient(app, base_url="http://localhost")
    engine = app.state.job_engine
    db = engine.db
    entered = threading.Event()
    observed = []
    reconcile = StateDB.reconcile_counts_in_tx

    def verify(self, con, jid, gen):
        job = self.get_job_in_tx(con, jid)
        counts = reconcile(self, con, jid, gen)
        # 分页使用批量插入，直到本次聚合才写入计数。
        updated = self.get_job_in_tx(con, jid)
        assert all(updated[key] == value for key, value in counts.items())
        assert updated["total_discovered"] == len(self.list_items_in_tx(con, jid))
        observed.append((jid, job["status"], gen))
        return counts

    def process(row, token, job, stack):
        if job["job_kind"] == "creator_harvest" and token.execution_gen == 0:
            entered.set()
            assert token.cancel_event.wait(6)
            token.check()
        return {}

    monkeypatch.setattr(StateDB, "reconcile_counts_in_tx", verify)
    monkeypatch.setattr(engine, "_process_adapter", process)
    monkeypatch.setattr(engine.adapters["youtube"], "discover_page", lambda *a, **kw: DiscoveryResult([work(1)]))
    monkeypatch.setattr(engine.adapters["youtube"], "resolve_single",
                        lambda *a, **kw: replace(work(2), creator_slug="_singles"))
    response = client.post("/api/creators/harvest?async_mode=true",
                           json=dict(url="https://www.youtube.com/@demo", domain="d", creator_slug="c"))
    assert response.status_code == 202
    jid = response.json()["job"]["job_id"]
    assert entered.wait(3), db.get_job(jid)
    assert client.post(f"/api/jobs/{jid}/pause").status_code == 200
    wait_idle(engine.registry)
    assert db.get_job(jid)["status"] == "paused_user"
    single = client.post("/api/singles/capture", json=dict(domain="d", url=work(2).canonical_url, async_mode=True))
    assert single.status_code == 202
    wait_idle(engine.registry)
    assert db.get_job(single.json()["job"]["job_id"])["status"] == "completed"
    response = client.post("/api/items/2/redownload_media", json={"async_mode": True})
    assert response.status_code == 202
    wait_idle(engine.registry)
    assert db.get_job(response.json()["job"]["job_id"])["status"] == "completed"
    assert client.post(f"/api/jobs/{jid}/resume").status_code == 202
    wait_idle(engine.registry)
    assert db.get_job(jid)["status"] == "completed"
    for status, gen in [("discovering", 0), ("paused_user", 0), ("running", 1), ("completed", 1)]:
        assert (jid, status, gen) in observed
    observed.clear()
    assert create_app(runtime_paths=runtime).state.startup_recovery_report["ok"]
    assert (jid, "completed", 1) in observed


def test_real_routes_register_all_six_and_release_on_errors(runtime, monkeypatch):
    app = create_app(runtime_paths=runtime)
    client = TestClient(app, base_url="http://localhost")
    registry = app.state.active_work_registry
    register = registry.try_register
    observed = []

    def observe(op_id, kind, domain, event, *args, **kw):
        ok = register(op_id, kind, domain, event, *args, **kw)
        assert ok
        observed.append((kind, event))
        event.set()
        return ok

    monkeypatch.setattr(registry, "try_register", observe)
    for endpoint, kind in [("creators/harvest", "capture_job"), ("singles/capture", "single_capture"),
                           ("items/x/redownload_media", "redownload_media"), ("distill/run_single", "distill_single"),
                           ("distill/run_batched", "distill_batched"), ("distill/fuse", "distill_fusion")]:
        assert client.post("/api/" + endpoint, json={}).status_code == 499
        assert observed[-1][0] == kind and not registry.has_active_work()
    assert len({e for _, e in observed}) == 6


def test_recovery_block_and_missing_hook(runtime):
    runtime.recovery_pending_path.write_text("{}", "utf8")
    app = create_app(runtime_paths=runtime, require_session_token=True, bound_port=18765)
    tokens = app.state.session_token_manager
    client = TestClient(app, base_url="http://localhost:18765")
    assert app.state.startup_recovery_report["code"] == "DB_RECOVERY_REQUIRED"
    res = client.post("/api/jobs/capture", headers={"X-YB-Session-Token": tokens.session_token})
    assert res.status_code == 503 and res.json()["code"] == "DB_RECOVERY_REQUIRED"
    res = client.post("/api/desktop/activate", headers={"X-YB-Wake-Token": tokens.wake_token})
    assert res.json()["code"] == "DESKTOP_HOOK_UNAVAILABLE"


def test_p2_07_permanent_skip_cannot_reenter_from_disk(runtime):
    app = create_app(runtime_paths=runtime)
    app.state.db.upsert_work(work(1), status="skipped_permanent")
    folder = runtime.default_corpus_library_dir / "d" / "c" / "raw"
    folder.mkdir(parents=True)
    (folder / "old.md").write_text('---\nitem_id: "1"\n---\nold body', "utf8")
    res = TestClient(app).get("/api/distill/creators?domain=d")
    assert res.status_code == 200 and res.json()["creators"] == []
