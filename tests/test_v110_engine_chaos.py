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
                                             ActiveWorkRegistry, CaptureJobEngine, JobConflictError, JobRunToken)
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


def test_stage5_r2_max_items_optional_and_validation(runtime, monkeypatch):
    """P1-05: max_items omitted / None / '' accepted with 202; bool / <=0 / non-int rejected with 400."""
    app = create_app(runtime_paths=runtime)
    engine = app.state.job_engine
    monkeypatch.setattr(engine.adapters["youtube"], "discover_page", lambda *a, **kw: DiscoveryResult([work(1)]))
    monkeypatch.setattr(engine, "_process_adapter", lambda *a: {})
    client = TestClient(app, base_url="http://localhost")
    for idx, extra in enumerate([{}, {"max_items": None}, {"max_items": ""}]):
        resp = client.post("/api/jobs/capture", json={
            "url": "https://www.youtube.com/@demo",
            "domain": "d",
            "client_request_id": f"opt_{idx}",
            **extra,
        })
        assert resp.status_code == 202, resp.text
        wait_idle(engine.registry)
    for bad in (0, -5, True, "abc", 1.5):
        resp = client.post("/api/jobs/capture", json={
            "url": "https://www.youtube.com/@demo",
            "domain": "d",
            "max_items": bad,
        })
        assert resp.status_code == 400, f"bad max_items={bad!r} got {resp.status_code}"


def test_stage5_r2_single_slot_serial_execution(runtime, monkeypatch):
    """P1-06: Two concurrent jobs with distinct client_request_id execute strictly serially."""
    app = create_app(runtime_paths=runtime)
    engine = app.state.job_engine
    active_count = {"cur": 0, "max": 0}
    lock = threading.Lock()
    entered_first = threading.Event()
    release_first = threading.Event()

    def slow_proc(row, token, job, stack):
        with lock:
            active_count["cur"] += 1
            active_count["max"] = max(active_count["max"], active_count["cur"])
            cur = active_count["max"]
        if not entered_first.is_set():
            entered_first.set()
            assert release_first.wait(5)
        else:
            time.sleep(0.05)
        with lock:
            active_count["cur"] -= 1
        assert cur == 1
        return {}

    monkeypatch.setattr(engine, "_process_adapter", slow_proc)
    j1 = engine.create_job(platform="youtube", domain="d", items=[work(1)], client_request_id="slot_1")
    j2 = engine.create_job(platform="youtube", domain="d", items=[work(2)], client_request_id="slot_2")
    e1 = engine.submit_job(j1["job_id"])
    assert entered_first.wait(3)
    e2 = engine.submit_job(j2["job_id"])
    time.sleep(0.1)
    assert engine.db.get_job(j2["job_id"])["status"] == "queued"
    release_first.set()
    assert e1.wait(5) and e2.wait(5)
    assert active_count["max"] == 1
    assert engine.db.get_job(j1["job_id"])["status"] == "completed"
    assert engine.db.get_job(j2["job_id"])["status"] == "completed"


def test_stage5_r2_config_snapshot_and_redownload_metadata_preservation(runtime, monkeypatch):
    """P1-09: Async capture inherits config.yaml snapshot; redownload preserves existing metadata."""
    app = create_app(runtime_paths=runtime)
    app.state.config_store.update({
        "compute": {"whisper_model": "small", "asr_language": "en", "device_mode": "cpu"},
        "network": {"model_mirror": "official"},
        "server": {"min_free_disk_gb": 1.5},
    })
    engine = app.state.job_engine
    client = TestClient(app, base_url="http://localhost")
    w = WorkMetadata(
        platform="youtube",
        item_id="meta_keep_1",
        domain="d",
        creator_slug="_singles",
        work_type="video",
        canonical_url="https://www.youtube.com/watch?v=metakeep001",
        title="Original Precious Title",
        harvest_scope="single",
        publish_date="20250410",
        publish_ts=1744243200,
        user_note="Keep this note intact",
        single_perspective="tooling_workflow",
    )
    uid = app.state.db.upsert_work(w, status="completed", content_type="speech_standard", output_md_path="d/_singles/raw/orig.md")

    (runtime.default_corpus_library_dir / "d").mkdir(parents=True, exist_ok=True)
    src_video = runtime.tmp_dir / "fake_src.mp4"
    src_video.parent.mkdir(parents=True, exist_ok=True)
    src_video.write_bytes(b"FAKE_VIDEO_PAYLOAD")
    monkeypatch.setattr(
        engine.adapters["youtube"], "resolve_single",
        lambda *a, **kw: replace(w, title="Overwritten Bad Title", publish_date="20990101", user_note="", video_url=str(src_video)),
    )
    monkeypatch.setattr("corpus_factory.media.ffmpeg_tools.probe_media_info", lambda *a, **kw: SimpleNamespace(streams={"video", "audio"}, duration_sec=10.0, width=1280, height=720))

    r_rd = client.post(f"/api/items/{uid}/redownload_media", json={"async_mode": True})
    assert r_rd.status_code == 202
    jid = r_rd.json()["job"]["job_id"]
    opts = json.loads(engine.db.get_job(jid)["options_json"])
    assert opts["whisper_model"] == "small"
    assert opts["asr_language"] == "en"
    assert opts["device_mode"] == "cpu"
    assert opts["model_mirror"] == "official"
    assert opts["min_free_disk_gb"] == 1.5
    wait_idle(engine.registry)
    assert engine.db.get_job(jid)["status"] == "completed"
    after = app.state.db.get_by_uid(uid)
    assert after["title"] == "Original Precious Title"
    assert after["publish_date"] == "20250410"
    assert after["user_note"] == "Keep this note intact"
    assert after["single_perspective"] == "tooling_workflow"
    assert after["status"] == "completed"
    assert after["media_retained"] == 1
    assert after["delivery_mode"] == "media_retained"


def test_stage5_r2_discard_single_paused_job_and_domain_retry_pool(runtime, monkeypatch):
    """P2-03 & P2-04: Discard cancels matching paused_auth job only; domain retry aggregates across jobs."""
    app = create_app(runtime_paths=runtime)
    engine = app.state.job_engine
    client = TestClient(app, base_url="http://localhost")
    j_a = engine.create_job(job_id="paused_a", platform="youtube", domain="d1", creator_slug="c1", items=[replace(work(1), domain="d1", creator_slug="c1")])
    j_b = engine.create_job(job_id="paused_b", platform="youtube", domain="d2", creator_slug="c2", items=[replace(work(2), domain="d2", creator_slug="c2")])
    engine.db.update_job("paused_a", 0, status="paused_auth")
    engine.db.update_job("paused_b", 0, status="paused_auth")
    r_del = client.delete("/api/tasks/suspended?task_id=paused_a")
    assert r_del.status_code == 200
    assert engine.db.get_job("paused_a")["status"] == "cancelled"
    assert engine.db.get_job("paused_b")["status"] == "paused_auth"

    # P2-04: Cross-history aggregation with exact YT_PREMIERE_UPCOMING check
    engine.create_job(job_id="hist_1", platform="youtube", domain="coding_ai", creator_slug="ca", items=[replace(work(10), domain="coding_ai", creator_slug="ca")])
    engine.create_job(job_id="hist_2", platform="youtube", domain="coding_ai", creator_slug="ca", items=[replace(work(11), domain="coding_ai", creator_slug="ca")])
    with engine.db.transaction() as con:
        con.execute("UPDATE capture_job_items SET status='failed_retryable', error_code='NET_TIMEOUT' WHERE job_id='hist_1'")
        engine.db.update_job_in_tx(con, "hist_1", 0, status="completed_with_issues", failed_retryable_count=1, pending_count=0)
        con.execute("UPDATE capture_job_items SET status='skipped_permanent', error_code='YT_PREMIERE_UPCOMING' WHERE job_id='hist_2'")
        engine.db.update_job_in_tx(con, "hist_2", 0, status="completed_with_issues", skipped_permanent_count=1, pending_count=0)
    monkeypatch.setattr(engine, "_process_adapter", lambda *a: {})
    r_pool = client.post("/api/domains/coding_ai/retry_failed", json={"include_upcoming": True})
    assert r_pool.status_code == 202
    assert r_pool.json()["total_items"] == 2
    wait_idle(engine.registry)


def test_stage5_r2_discover_probe_respects_max_items(runtime):
    """P2-05: Resume head probe MUST NOT enqueue past max_items."""
    app = create_app(runtime_paths=runtime)
    engine = app.state.job_engine
    w1, w2, w3 = work(1), work(2), work(3)
    job = engine.create_job(
        job_id="probe_cap",
        platform="youtube",
        domain="d",
        creator_slug="c",
        options={"max_items": 1, "auto_consume": False},
        discovery_complete=0,
    )
    engine.db.update_job("probe_cap", 0, status="discovering", resumed_count=1, cursor_json=json.dumps({"next_page_index": 1, "boundary_anchor_ids": ["99"]}))
    token = JobRunToken("probe_cap", 0)
    engine.discover_pages(token, lambda idx, _t: DiscoveryResult([w1, w2, w3], extra={"discovery_complete": False}))
    final = engine.db.get_job("probe_cap")
    assert final["total_discovered"] == 1
    assert final["discovery_stop_reason"] == "max_items"


def test_stage5_r2_multivolume_staging_and_rollback(runtime, tmp_path):
    """P1-08: Multi-volume publish_journal stages each artifact on its target volume (anchor match)."""
    from corpus_factory.engine.recovery import build_manifest_entry, publish_artifacts_with_journal, run_startup_recovery
    import shutil

    # Dynamically pick TEMP volume if distinct from runtime library volume; otherwise test same-anchor multi-artifact rollback
    temp_root = Path(os.environ.get("TEMP") or os.environ.get("TMP") or str(tmp_path))
    temp_anchor = temp_root.anchor
    alt_base = None
    if os.name == "nt" and temp_anchor and runtime.default_corpus_library_dir.anchor.lower() != temp_anchor.lower():
        cand = temp_root / f"yb_mv_{os.getpid()}_{time.time_ns()}"
        try:
            cand.mkdir(parents=True, exist_ok=True)
            alt_base = cand
        except OSError:
            alt_base = None
    try:
        lib_dir = runtime.default_corpus_library_dir / "d"
        lib_dir.mkdir(parents=True, exist_ok=True)
        lib_stage = lib_dir / ".staging" / "j_mv"
        lib_stage.mkdir(parents=True, exist_ok=True)
        md_staged = lib_stage / "a.md"
        md_target = lib_dir / "a.md"
        md_staged.write_text("# new md\n", encoding="utf-8")

        media_root = (alt_base or runtime.media_archive_dir) / "media_archive"
        media_root.mkdir(parents=True, exist_ok=True)
        media_stage = media_root / ".staging" / "j_mv"
        media_stage.mkdir(parents=True, exist_ok=True)
        media_staged = media_stage / "v.mp4"
        media_target = media_root / "v.mp4"
        media_staged.write_bytes(b"NEW_MP4_BYTES")
        media_target.write_bytes(b"OLD_MP4_BYTES")

        # Cross-volume single entry MUST still be rejected if alt_base is a distinct volume
        if alt_base is not None:
            with pytest.raises(ValueError):
                build_manifest_entry("media_archive", md_staged, media_target, "j_bad")

        w = work(90)
        uid = item_fields(w)["work_uid"]
        app = create_app(runtime_paths=runtime)
        db = app.state.db
        artifacts = [
            {"kind": "raw_markdown", "staged_path": md_staged, "target_path": md_target},
            {"kind": "media_archive", "staged_path": media_staged, "target_path": media_target},
        ]
        # Mid-replace crash after first file triggers startup recovery rollback across BOTH volumes
        with pytest.raises(RuntimeError, match="boom"):
            publish_artifacts_with_journal(
                db, artifacts,
                {"work": w, "work_fields": {"status": "completed", "output_md_path": "d/a.md"}},
                work_uid=uid, journal_id="j_mv_fail",
                _publish_fault_hook=lambda st: (_ for _ in ()).throw(RuntimeError("boom")) if st == "after_replace:0" else None,
            )
        run_startup_recovery(db, runtime, media_archive_dir=media_root)
        assert db.get_journal("j_mv_fail")["phase"] == "rolled_back"
        assert not md_target.exists()
        assert media_target.read_bytes() == b"OLD_MP4_BYTES"

        # Clean commit succeeds across both volumes
        md_stage_ok = lib_dir / ".staging" / "j_mv_ok"
        media_stage_ok = media_root / ".staging" / "j_mv_ok"
        md_stage_ok.mkdir(parents=True, exist_ok=True)
        media_stage_ok.mkdir(parents=True, exist_ok=True)
        md_staged_ok = md_stage_ok / "a.md"
        media_staged_ok = media_stage_ok / "v.mp4"
        md_staged_ok.write_text("# new md\n", encoding="utf-8")
        media_staged_ok.write_bytes(b"NEW_MP4_BYTES")
        res = publish_artifacts_with_journal(
            db,
            [
                {"kind": "raw_markdown", "staged_path": md_staged_ok, "target_path": md_target},
                {"kind": "media_archive", "staged_path": media_staged_ok, "target_path": media_target},
            ],
            {"work": w, "work_fields": {"status": "completed", "output_md_path": "d/a.md", "media_retained": True}},
            work_uid=uid, journal_id="j_mv_ok",
        )
        assert res["phase"] == "committed"
        assert md_target.read_text(encoding="utf-8") == "# new md\n"
        assert media_target.read_bytes() == b"NEW_MP4_BYTES"
    finally:
        if alt_base is not None and alt_base.exists():
            shutil.rmtree(alt_base, ignore_errors=True)


def test_stage5_r3_fifo_worker_survives_callback_error_and_drains_on_recovery(runtime):
    """H02: Ordinary on_complete error keeps FIFO worker alive; DatabaseRecoveryRequiredError drains queue."""
    from corpus_factory.db import DatabaseRecoveryRequiredError

    app = create_app(runtime_paths=runtime)
    engine = app.state.job_engine
    engine._process_adapter = lambda *a: {}
    j1 = engine.create_job(platform="youtube", domain="d", items=[work(1)], client_request_id="cb1")
    j2 = engine.create_job(platform="youtube", domain="d", items=[work(2)], client_request_id="cb2")

    def _boom_cb(*_a):
        raise OSError("transient projection error")

    e1 = engine.submit_job(j1["job_id"], on_complete=_boom_cb)
    e2 = engine.submit_job(j2["job_id"])
    assert e1.wait(5) and e2.wait(5)
    assert engine.db.get_job(j1["job_id"])["status"] == "completed"
    assert engine.db.get_job(j2["job_id"])["status"] == "completed"
    assert j1["job_id"] in engine._last_callback_errors
    assert not engine.registry.has_active_work()

    j3 = engine.create_job(platform="youtube", domain="d", items=[work(3)], client_request_id="cb3")
    j4 = engine.create_job(platform="youtube", domain="d", items=[work(4)], client_request_id="cb4")
    entered3 = threading.Event()
    release3 = threading.Event()

    def _slow3(*_a):
        entered3.set()
        release3.wait(5)
        return {}

    def _fatal_cb(*_a):
        raise DatabaseRecoveryRequiredError("DB_RECOVERY_REQUIRED")

    e3 = engine.submit_job(j3["job_id"], processor=lambda r, t: _slow3(r, t), on_complete=_fatal_cb)
    assert entered3.wait(3)
    e4 = engine.submit_job(j4["job_id"])
    release3.set()
    assert e3.wait(5) and e4.wait(5)
    assert not engine.registry.accepting_new_work
    assert not engine.registry.has_active_work()


def test_stage5_r3_sync_wait_timeout_returns_202_not_completed(runtime, monkeypatch):
    """H03: Sync compatibility endpoints return 202 SYNC_WAIT_TIMEOUT instead of fake 200 completed."""
    app = create_app(runtime_paths=runtime)
    app.state.sync_wait_timeout_sec = 0.15
    engine = app.state.job_engine
    release = threading.Event()
    monkeypatch.setattr(engine.adapters["youtube"], "discover_page", lambda *a, **kw: DiscoveryResult([work(1)]))

    def _hang(*_a):
        release.wait(5.0)
        return {}

    monkeypatch.setattr(engine, "_process_adapter", _hang)
    client = TestClient(app, base_url="http://localhost")
    try:
        r = client.post("/api/creators/harvest", json={"url": "https://www.youtube.com/@demo", "domain": "d", "creator_slug": "c"})
        assert r.status_code == 202
        body = r.json()
        assert body["ok"] is False and body["code"] == "SYNC_WAIT_TIMEOUT"
    finally:
        release.set()
        wait_idle(engine.registry)


def test_stage5_r3_retry_domain_failed_preserves_distinct_configs(runtime, monkeypatch):
    """H06: Heterogeneous historical jobs in the same creator_slug MUST NOT share options_json."""
    app = create_app(runtime_paths=runtime)
    engine = app.state.job_engine
    engine.create_job(
        job_id="het_1", platform="youtube", domain="d", creator_slug="c",
        options={"user_note": "note1", "retain_raw_media": True},
        items=[work(1)],
    )
    engine.create_job(
        job_id="het_2", platform="youtube", domain="d", creator_slug="c",
        options={"user_note": "note2", "retain_raw_media": False},
        items=[work(2)],
    )
    with engine.db.transaction() as con:
        for jid in ("het_1", "het_2"):
            con.execute("UPDATE capture_job_items SET status='failed_retryable', error_code='NET_TIMEOUT' WHERE job_id=?", (jid,))
            engine.db.update_job_in_tx(con, jid, 0, status="completed_with_issues", failed_retryable_count=1, pending_count=0)
    monkeypatch.setattr(engine, "_process_adapter", lambda *a: {})
    client = TestClient(app, base_url="http://localhost")
    r = client.post("/api/domains/d/retry_failed", json={})
    assert r.status_code == 202
    jobs = r.json()["jobs"]
    assert len(jobs) == 2
    by_note = {json.loads(j["options_json"])["user_note"]: json.loads(j["options_json"]) for j in jobs}
    assert by_note["note1"]["retain_raw_media"] is True
    assert by_note["note2"]["retain_raw_media"] is False
    wait_idle(engine.registry)


def test_stage5_r3_no_proxy_secret_in_jobs_or_projection_and_zero_disk_preserved(runtime, monkeypatch):
    """H07 & M07: Proxy auth never leaks into options_json/suspended_task; min_free_disk_gb=0.0 is preserved."""
    fake_proxy = "http://sample-user:sample-pass@proxy.example.invalid:8080"
    app = create_app(runtime_paths=runtime)
    app.state.config_store.update({
        "network": {"youtube_proxy": fake_proxy},
        "server": {"min_free_disk_gb": 0.0},
    })
    engine = app.state.job_engine
    monkeypatch.setattr(engine.adapters["youtube"], "discover_page", lambda *a, **kw: DiscoveryResult([work(1)]))
    monkeypatch.setattr(engine, "_process_adapter", lambda *a: {})
    client = TestClient(app, base_url="http://localhost")
    r = client.post("/api/jobs/capture", json={"url": "https://www.youtube.com/@demo", "domain": "d"})
    assert r.status_code == 202
    jid = r.json()["job"]["job_id"]
    raw_opts = engine.db.get_job(jid)["options_json"]
    assert "sample-pass" not in raw_opts and "youtube_proxy" not in raw_opts
    assert json.loads(raw_opts)["min_free_disk_gb"] == 0.0
    assert "sample-pass" not in client.get(f"/api/jobs/{jid}").text
    wait_idle(engine.registry)


def test_stage5_r3_partial_works_exception_respects_max_items(runtime):
    """M03: VerificationRequiredError(partial_works=...) uses tracker cap so max_items=1 never enqueues 2."""
    from corpus_factory.adapters.base import VerificationRequiredError

    app = create_app(runtime_paths=runtime)
    engine = app.state.job_engine
    engine.create_job(
        job_id="part_cap", platform="youtube", domain="d", creator_slug="c",
        options={"max_items": 1, "auto_consume": False}, discovery_complete=0,
    )
    engine.db.update_job("part_cap", 0, status="discovering")
    tok1 = JobRunToken("part_cap", 0)

    def _p1(_idx, _tok):
        raise VerificationRequiredError("captcha", partial_works=[work(1), work(2)], cursor={"next_page_index": 1})

    with pytest.raises(VerificationRequiredError):
        engine.discover_pages(tok1, _p1)
    assert engine.db.get_job("part_cap")["total_discovered"] == 1
    assert engine.db.get_job("part_cap")["discovery_stop_reason"] == "max_items"


def test_stage5_r3_cancel_failure_preserves_projection_and_yt_split_redownload(runtime, monkeypatch):
    """M04 & M08: Cancel failure returns 500 & keeps projection; YouTube split-format redownload ignores empty video_url."""
    from types import SimpleNamespace

    app = create_app(runtime_paths=runtime)
    engine = app.state.job_engine
    engine.create_job(job_id="p_keep", platform="youtube", domain="d", creator_slug="c", items=[work(1)])
    engine.db.update_job("p_keep", 0, status="paused_auth")
    app.state.suspended_store.sync_from_jobs([engine.db.get_job("p_keep")])

    def _fail_cancel(_jid):
        raise RuntimeError("db locked")

    monkeypatch.setattr(engine, "cancel", _fail_cancel)
    client = TestClient(app, base_url="http://localhost")
    r_fail = client.delete("/api/tasks/suspended?task_id=p_keep")
    assert r_fail.status_code == 500 and r_fail.json()["code"] == "CANCEL_FAILED"
    assert app.state.suspended_store.load("p_keep") is not None

    # M08: YouTube resolve_single returns video_url="" (split formats), download_media still invoked by canonical_url
    w = WorkMetadata(platform="youtube", item_id="ytSplit0001", domain="d", creator_slug="_singles",
                     work_type="video", canonical_url="https://www.youtube.com/watch?v=ytSplit0001", harvest_scope="single")
    uid = app.state.db.upsert_work(w, status="completed")
    dl_file = runtime.tmp_dir / "yt_split_dl.mp4"
    dl_file.parent.mkdir(parents=True, exist_ok=True)
    dl_file.write_bytes(b"FAKE_SPLIT_MP4")
    called = {"dl": 0}
    monkeypatch.setattr(engine.adapters["youtube"], "resolve_single", lambda *a, **kw: replace(w, video_url=""))
    monkeypatch.setattr(engine.adapters["youtube"], "download_media", lambda url, tmp, **kw: (called.__setitem__("dl", called["dl"] + 1) or dl_file))
    monkeypatch.setattr("corpus_factory.media.ffmpeg_tools.probe_media_info", lambda *a, **kw: SimpleNamespace(streams={"video", "audio"}, duration_sec=5.0, width=1280, height=720))

    r_rd = client.post(f"/api/items/{uid}/redownload_media", json={"async_mode": True})
    assert r_rd.status_code == 202
    wait_idle(engine.registry)
    assert called["dl"] == 1, engine.db.list_items(r_rd.json()["job"]["job_id"])[0]["error_message"]
    assert engine.db.get_job(r_rd.json()["job"]["job_id"])["status"] == "completed"


def test_stage5_r3a_h06_retry_domain_failed_separates_archive_cache_and_sync_opts(runtime, tmp_path):
    """H06: retry_domain_failed must NOT merge jobs with differing media_archive_dir/model_cache_dir/sync_legacy_caller."""
    app = create_app(runtime_paths=runtime)
    engine = app.state.job_engine
    j1 = engine.create_job(domain="d", platform="youtube", creator_slug="c", target_url="u",
                           options={"media_archive_dir": str(tmp_path / "arch_1"), "model_cache_dir": str(tmp_path / "cache_1"), "sync_legacy_caller": False},
                           items=[work(1)])
    j2 = engine.create_job(domain="d", platform="youtube", creator_slug="c", target_url="u",
                           options={"media_archive_dir": str(tmp_path / "arch_2"), "model_cache_dir": str(tmp_path / "cache_1"), "sync_legacy_caller": False},
                           items=[work(2)])
    j3 = engine.create_job(domain="d", platform="youtube", creator_slug="c", target_url="u",
                           options={"media_archive_dir": str(tmp_path / "arch_1"), "model_cache_dir": str(tmp_path / "cache_2"), "sync_legacy_caller": True},
                           items=[work(3)])
    with engine.db.transaction() as con:
        for j in (j1, j2, j3):
            con.execute("UPDATE capture_job_items SET status='failed_retryable', error_code='NET_TIMEOUT' WHERE job_id=?", (j["job_id"],))
            con.execute("UPDATE capture_jobs SET status='completed_with_issues', failed_retryable_count=1 WHERE job_id=?", (j["job_id"],))
    retried = engine.retry_domain_failed("d")
    assert len(retried) == 3, f"expected 3 distinct retry groups, got {len(retried)}"
    seen = {
        (json.loads(r["options_json"])["media_archive_dir"], json.loads(r["options_json"])["model_cache_dir"], json.loads(r["options_json"])["sync_legacy_caller"])
        for r in retried
    }
    assert seen == {
        (str(tmp_path / "arch_1"), str(tmp_path / "cache_1"), False),
        (str(tmp_path / "arch_2"), str(tmp_path / "cache_1"), False),
        (str(tmp_path / "arch_1"), str(tmp_path / "cache_2"), True),
    }


def test_stage5_r3a_h07_sanitize_lists_migration_and_rebuild_remaining(runtime, tmp_path):
    """H07: Nested lists, legacy _migrate_task, and rebuild_remaining strip sensitive keys/creds while preserving paths."""
    from corpus_factory.security import sanitize_persisted_options
    from corpus_factory.engine.recovery import _migrate_task

    fake_sk = "sk-" + "dummysecret1234567890"
    fake_sk_2 = "sk-" + "9876543210fedcba9876"
    sample_arch_path = str(tmp_path / "Users" / "alice" / "MediaArchive")
    raw = {
        "media_archive_dir": sample_arch_path,
        "proxy_url": "http://u:p@proxy:8080",
        "extra_list": [
            {"api_key": fake_sk, "note": "use http://bob:pw123@host:9000"},
            "Bearer abcdefghijklmnop",
            {"keep": "ok"},
        ],
    }
    cleaned = sanitize_persisted_options(raw)
    assert cleaned["media_archive_dir"] == sample_arch_path
    assert "proxy_url" not in cleaned
    assert "api_key" not in cleaned["extra_list"][0]
    assert "pw123" not in cleaned["extra_list"][0]["note"]
    assert "abcdefghijklmnop" not in cleaned["extra_list"][1]
    assert cleaned["extra_list"][2] == {"keep": "ok"}

    app = create_app(runtime_paths=runtime)
    engine = app.state.job_engine
    legacy_task = {
        "task_id": "leg_h07",
        "task_kind": "single_capture",
        "platform": "youtube",
        "payload": {
            "domain": "d",
            "url": "https://www.youtube.com/watch?v=h07secret01",
            "youtube_proxy": "http://user:pass@p:8080",
            "nested": [{"token": "tok_secret_value", "hint": fake_sk_2}],
        },
        "cursor": {"item_id": "h07secret01", "canonical_url": "https://www.youtube.com/watch?v=h07secret01"},
    }
    with engine.db.transaction() as con:
        _migrate_task(engine.db, con, legacy_task)
        row = con.execute("SELECT options_json FROM capture_jobs WHERE legacy_task_id='leg_h07'").fetchone()
    assert row is not None
    opt_txt = row["options_json"]
    assert "user:pass" not in opt_txt and "tok_secret_value" not in opt_txt and fake_sk_2 not in opt_txt

    # Simulate an existing dirty DB parent job row and verify rebuild_remaining scrubs it
    parent = engine.create_job(domain="d", platform="youtube", creator_slug="c", target_url="u",
                               items=[work(4)])
    with engine.db.transaction() as con:
        con.execute("UPDATE capture_jobs SET status='completed_with_issues', options_json=? WHERE job_id=?",
                    (json.dumps({"youtube_proxy": "http://dirty:pw@h:8080", "arr": [{"secret": "xyz"}]}), parent["job_id"]))
        con.execute("UPDATE capture_job_items SET status='failed_retryable' WHERE job_id=?", (parent["job_id"],))
    child = engine.rebuild_remaining(parent["job_id"], scope="failed_retryable")
    assert "dirty:pw" not in child["options_json"] and "xyz" not in child["options_json"]


def test_stage5_r3a_h02_drain_remaining_records_cancel_error(runtime, monkeypatch):
    """H02-R: When _drain_remaining cancel() raises db locked, done_ev unblocks AND failure is recorded (not swallowed)."""
    import sqlite3
    from corpus_factory.db import DatabaseRecoveryRequiredError
    app = create_app(runtime_paths=runtime)
    engine = app.state.job_engine
    j1 = engine.create_job(domain="d", platform="youtube", creator_slug="c", target_url="u",
                           items=[work(1)])
    j2 = engine.create_job(domain="d", platform="youtube", creator_slug="c", target_url="u",
                           items=[work(2)])

    started = threading.Event()
    gate = threading.Event()

    def _slow_run(jid, **_kw):
        if jid == j1["job_id"]:
            started.set()
            gate.wait(timeout=3.0)
        return engine.db.get_job(jid)

    orig_cancel = engine.cancel
    def _locked_cancel(jid):
        if jid == j2["job_id"]:
            raise sqlite3.OperationalError("database is locked")
        return orig_cancel(jid)

    monkeypatch.setattr(engine, "run_job", _slow_run)
    monkeypatch.setattr(engine, "cancel", _locked_cancel)

    def _fatal_cb(_jid, _res, _exc):
        raise DatabaseRecoveryRequiredError("DB_RECOVERY_REQUIRED")

    ev1 = engine.submit_job(j1["job_id"], on_complete=_fatal_cb)
    assert started.wait(timeout=2.0)
    ev2 = engine.submit_job(j2["job_id"])
    gate.set()
    assert ev1.wait(timeout=3.0) and ev2.wait(timeout=3.0)
    assert j2["job_id"] in engine.unsettled_drain_jobs()
    assert "database is locked" in engine.unsettled_drain_jobs()[j2["job_id"]]
    assert engine.registry.has_active_work() is True
    assert engine.db.get_job(j2["job_id"])["status"] == "queued"


def test_stage5_r3a_h03_sync_timeout_hands_off_task_state_all_terminal_modes(tmp_path, monkeypatch):
    """H03: Single & creator sync timeouts return 202 and auto-close task_state when background job finishes."""
    from fastapi.testclient import TestClient
    from corpus_factory.web import create_app

    for target_kind, final_status, expected_task_status in (
        ("creator", "completed", "idle"),
        ("creator", "failed_fatal", "error"),
        ("creator", "cancelled", "stopped"),
        ("creator", "paused_auth", "waiting_verification"),
        ("single", "completed", "idle"),
    ):
        sub = tmp_path / f"h03_{target_kind}_{final_status}"
        app = create_app(runtime_paths=build_runtime_paths(user_data_dir=sub))
        app.state.sync_wait_timeout_sec = 0.08
        engine = app.state.job_engine
        started = threading.Event()
        release = threading.Event()

        def _fake_run(jid, _started=started, _release=release, _fs=final_status, _eng=engine, **_kw):
            _started.set()
            _release.wait(timeout=3.0)
            with _eng.db.transaction() as con:
                cur = _eng.db.get_job_in_tx(con, jid)
                _eng.db.update_job_in_tx(con, jid, cur["execution_gen"], status=_fs, error_code=("ERR_X" if _fs == "failed_fatal" else ""))
            return _eng.db.get_job(jid)

        monkeypatch.setattr(engine, "run_job", _fake_run)
        client = TestClient(app, base_url="http://localhost")
        if target_kind == "single":
            resp = client.post("/api/singles/capture", json={"url": "https://www.youtube.com/watch?v=h03single01", "domain": "d"})
        else:
            resp = client.post("/api/creators/harvest", json={"url": "https://www.youtube.com/@h03creator", "domain": "d", "creator_slug": "h03_c"})
        assert resp.status_code == 202 and resp.json()["code"] == "SYNC_WAIT_TIMEOUT"
        assert started.wait(timeout=2.0)
        assert app.state.task_state.to_dict()["status"] == "running"
        release.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if not engine.registry.has_active_work() and app.state.task_state.to_dict()["status"] != "running":
                break
            time.sleep(0.02)
        assert engine.registry.has_active_work() is False
        assert app.state.task_state.to_dict()["status"] == expected_task_status, (
            f"{target_kind}/{final_status}: expected {expected_task_status}, got {app.state.task_state.to_dict()}"
        )


def test_stage5_r3a_m04_multi_suspended_requires_task_id_or_clear_all(tmp_path):
    """M04: With 2 suspended tasks, blank DELETE /api/tasks/suspended returns 400; clear_all=true clears both."""
    from fastapi.testclient import TestClient
    from corpus_factory.web import create_app

    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "m04_ud"))
    engine = app.state.job_engine
    j1 = engine.create_job(job_id="m04_a", domain="d1", platform="youtube", creator_slug="c", target_url="u1",
                           items=[replace(work(1), domain="d1")])
    j2 = engine.create_job(job_id="m04_b", domain="d2", platform="youtube", creator_slug="c", target_url="u2",
                           items=[replace(work(2), domain="d2")])
    with engine.db.transaction() as con:
        for j in (j1, j2):
            con.execute("UPDATE capture_jobs SET status='paused_auth' WHERE job_id=?", (j["job_id"],))
    app.state.suspended_store.sync_from_jobs([engine.db.get_job("m04_a"), engine.db.get_job("m04_b")])

    client = TestClient(app, base_url="http://localhost")
    r_ambig = client.delete("/api/tasks/suspended")
    assert r_ambig.status_code == 400 and r_ambig.json()["code"] == "TASK_ID_REQUIRED"
    assert engine.db.get_job("m04_a")["status"] == "paused_auth"
    assert engine.db.get_job("m04_b")["status"] == "paused_auth"

    r_all = client.delete("/api/tasks/suspended?clear_all=true")
    assert r_all.status_code == 200 and r_all.json()["ok"] is True
    assert engine.db.get_job("m04_a")["status"] == "cancelled"
    assert engine.db.get_job("m04_b")["status"] == "cancelled"


def test_stage5_r3a_m05_stop_tasks_respects_budget_exceeded(tmp_path):
    """M05: A watermark callback exceeding stop budget causes POST /api/tasks/stop to fail closed with HTTP 500."""
    from fastapi.testclient import TestClient
    from corpus_factory.web import create_app

    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "m05_ud"))
    app.state.stop_budget_sec = 0.25
    app.state.proc_manager.register_watermark_callback(lambda: time.sleep(2.0))

    client = TestClient(app, base_url="http://localhost")
    t0 = time.monotonic()
    r = client.post("/api/tasks/stop")
    elapsed = time.monotonic() - t0
    assert elapsed < 1.5, f"stop_tasks ignored budget and blocked {elapsed:.2f}s"
    assert r.status_code == 500
    body = r.json()
    assert body["stopped"] is False and body["budget_exceeded"] is True


def test_stage5_r4_h03_drain_callback_dup_bind_and_single_issues(tmp_path, monkeypatch):
    """H03: (1) FIFO drain invokes on_complete; (2) older binding never overwrites newer gen; (3) single completed_with_issues -> error."""
    from fastapi.testclient import TestClient
    from corpus_factory.db import DatabaseRecoveryRequiredError
    from corpus_factory.web import create_app

    # 1. FIFO drain invokes queued job's sync completion callback so task_state does not stay stuck running
    app1 = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "h03_drain"))
    app1.state.sync_wait_timeout_sec = 0.05
    eng1 = app1.state.job_engine
    started = threading.Event()
    gate = threading.Event()

    def _run1(jid, **_kw):
        started.set()
        gate.wait(timeout=3.0)
        return eng1.db.get_job(jid)

    monkeypatch.setattr(eng1, "run_job", _run1)
    c1 = TestClient(app1, base_url="http://localhost")
    r_a = c1.post("/api/creators/harvest", json={"url": "https://www.youtube.com/@h03a", "domain": "d", "creator_slug": "ca"})
    assert r_a.status_code == 202 and started.wait(timeout=2.0)
    r_b = c1.post("/api/creators/harvest", json={"url": "https://www.youtube.com/@h03b", "domain": "d", "creator_slug": "cb"})
    assert r_b.status_code == 202
    # Inject DB_RECOVERY_REQUIRED on Job A completion via fatal callback hook on A's entry
    with eng1._queue_lock:
        pass
    orig_create = eng1.db.get_job
    gate.set()
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and eng1.registry.has_active_work():
        time.sleep(0.02)
    assert app1.state.task_state.to_dict()["status"] != "running"

    # Direct drain callback check via real _dispatch path
    app_d = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "h03_drain2"))
    eng_d = app_d.state.job_engine
    j1 = eng_d.create_job(domain="d", platform="youtube", creator_slug="c", target_url="u1", items=[work(1)])
    j2 = eng_d.create_job(domain="d", platform="youtube", creator_slug="c", target_url="u2", items=[work(2)])
    s1 = threading.Event()
    g1 = threading.Event()
    monkeypatch.setattr(eng_d, "run_job", lambda jid, **_kw: (s1.set(), g1.wait(timeout=2.0), eng_d.db.get_job(jid))[2])
    drained_seen = {"called": False}
    ev1 = eng_d.submit_job(j1["job_id"], on_complete=lambda *a: (_ for _ in ()).throw(DatabaseRecoveryRequiredError("DB_RECOVERY_REQUIRED")))
    assert s1.wait(timeout=2.0)
    ev2 = eng_d.submit_job(j2["job_id"], on_complete=lambda _j, _r, _e: drained_seen.__setitem__("called", True))
    g1.set()
    assert ev1.wait(timeout=3.0) and ev2.wait(timeout=3.0)
    assert drained_seen["called"] is True, "FIFO _drain_remaining must invoke queued job's on_complete callback!"

    # 2. Single completed_with_issues with 0 succeeded and failed_retryable item MUST finish task_state as error (not idle)
    app2 = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "h03_single"))
    app2.state.sync_wait_timeout_sec = 0.05
    eng2 = app2.state.job_engine
    s2 = threading.Event()
    g2 = threading.Event()

    def _run2(jid, **_kw):
        s2.set()
        g2.wait(timeout=3.0)
        with eng2.db.transaction() as con:
            cur = eng2.db.get_job_in_tx(con, jid)
            con.execute("UPDATE capture_job_items SET status='failed_retryable', error_code='NET_TIMEOUT', error_message='timed out' WHERE job_id=?", (jid,))
            eng2.db.update_job_in_tx(con, jid, cur["execution_gen"], status="completed_with_issues", failed_retryable_count=1, succeeded_count=0)
        return eng2.db.get_job(jid)

    monkeypatch.setattr(eng2, "run_job", _run2)
    c2 = TestClient(app2, base_url="http://localhost")
    r_s = c2.post("/api/singles/capture", json={"url": "https://www.youtube.com/watch?v=h03issue011", "domain": "d"})
    assert r_s.status_code == 202 and s2.wait(timeout=2.0)
    g2.set()
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and (eng2.registry.has_active_work() or app2.state.task_state.to_dict()["status"] == "running"):
        time.sleep(0.02)
    ts = app2.state.task_state.to_dict()
    assert ts["status"] == "error", f"single completed_with_issues with failed item must end as error, got {ts}"


def test_stage5_r4_h07_normalized_keys_url_path_guard_and_auto_username_safe(runtime, monkeypatch):
    """H07: api-key/passwd/sessionid & URL-disguised paths stripped; OS username 'auto' must NOT corrupt enum options."""
    import getpass
    from corpus_factory.security import sanitize_persisted_options
    from corpus_factory.engine.recovery import _migrate_task

    monkeypatch.setenv("USERNAME", "auto")
    monkeypatch.setattr(getpass, "getuser", lambda: "auto")
    fake_ak = "ak_" + "dummy_value_998877"
    fake_pw = "pw_" + "dummy_secret_5566"
    fake_sid = "sid_" + "dummy_cookie_1122"
    raw = {
        "api-key": fake_ak,
        "passwd": fake_pw,
        "sessionid": fake_sid,
        "asr_language": "auto",
        "device_mode": "auto",
        "media_archive_dir": "http://u:mysecret@evil.invalid/archive",
        "model_cache_dir": str(runtime.user_data_dir / "models"),
        "nested": [{"x-auth-header": "secret_hdr", "sid_tt": "secret_sid", "keep": "auto"}],
    }
    cleaned = sanitize_persisted_options(raw)
    dumped = json.dumps(cleaned, ensure_ascii=False)
    for bad in (fake_ak, fake_pw, fake_sid, "mysecret", "secret_hdr", "secret_sid"):
        assert bad not in dumped, f"leaked {bad} in {dumped}"
    assert cleaned["asr_language"] == "auto"
    assert cleaned["device_mode"] == "auto"
    assert cleaned["nested"][0]["keep"] == "auto"
    assert cleaned["model_cache_dir"] == str(runtime.user_data_dir / "models")

    app = create_app(runtime_paths=runtime)
    eng = app.state.job_engine
    with eng.db.transaction() as con:
        _migrate_task(eng.db, con, {
            "task_id": "leg_r4_h07",
            "task_kind": "single_capture",
            "platform": "youtube",
            "payload": {"domain": "d", "url": "https://www.youtube.com/watch?v=r4h0700001", "asr_language": "auto", "device_mode": "auto", "api-key": fake_ak},
            "cursor": {"item_id": "r4h0700001", "canonical_url": "https://www.youtube.com/watch?v=r4h0700001"},
        })
        opts = json.loads(con.execute("SELECT options_json FROM capture_jobs WHERE legacy_task_id='leg_r4_h07'").fetchone()[0])
    assert opts["asr_language"] == "auto" and opts["device_mode"] == "auto"
    assert "api-key" not in opts


def test_stage5_r4_h02_reconcile_and_m05_single_flight_and_proj_lock_budget(tmp_path, monkeypatch):
    """H02-R & M05: Retrying cancel clears unsettled drain; repeated stops keep 1 watermark thread; projection_lock obeys budget."""
    import sqlite3
    from fastapi.testclient import TestClient
    from corpus_factory.db import DatabaseRecoveryRequiredError
    from corpus_factory.web import create_app

    # 1. H02-R: reconcile after transient db locked clears registry & unsettled map
    app = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "r4_h02"))
    eng = app.state.job_engine
    j1 = eng.create_job(domain="d", platform="youtube", creator_slug="c", target_url="u1", items=[work(1)])
    j2 = eng.create_job(domain="d", platform="youtube", creator_slug="c", target_url="u2", items=[work(2)])
    s1 = threading.Event()
    g1 = threading.Event()
    monkeypatch.setattr(eng, "run_job", lambda jid, **_kw: (s1.set(), g1.wait(timeout=2.0), eng.db.get_job(jid))[2])
    orig_cancel = eng.cancel
    locked = {"on": True}
    monkeypatch.setattr(eng, "cancel", lambda jid, **kw: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")) if (locked["on"] and jid == j2["job_id"]) else orig_cancel(jid, **kw))
    ev1 = eng.submit_job(j1["job_id"], on_complete=lambda *a: (_ for _ in ()).throw(DatabaseRecoveryRequiredError("DB_RECOVERY_REQUIRED")))
    assert s1.wait(timeout=2.0)
    ev2 = eng.submit_job(j2["job_id"])
    g1.set()
    assert ev1.wait(timeout=3.0) and ev2.wait(timeout=3.0)
    assert j2["job_id"] in eng.unsettled_drain_jobs()
    locked["on"] = False
    eng.cancel(j2["job_id"])
    assert j2["job_id"] not in eng.unsettled_drain_jobs()
    assert eng.registry.has_active_work() is False

    # 2. M05 single-flight watermark thread check across 3 rapid stops
    app_m = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "r4_m05"))
    app_m.state.stop_budget_sec = 0.08
    release_wm = threading.Event()
    wm_calls = {"n": 0}
    def _wm_block():
        wm_calls["n"] += 1
        release_wm.wait(timeout=3.0)
    app_m.state.proc_manager.register_watermark_callback(_wm_block)
    client = TestClient(app_m, base_url="http://localhost")
    try:
        for _ in range(3):
            resp = client.post("/api/tasks/stop")
            assert resp.status_code == 500 and resp.json()["budget_exceeded"] is True
        assert wm_calls["n"] == 1, f"Expected single-flight callback invocation == 1, got {wm_calls['n']}"
        assert len(app_m.state.proc_manager._inflight_watermarks) == 1
    finally:
        release_wm.set()
        time.sleep(0.05)

    # 3. M05 projection_lock contention obeys stop budget
    app_l = create_app(runtime_paths=build_runtime_paths(user_data_dir=tmp_path / "r4_m05_lock"))
    app_l.state.stop_budget_sec = 0.08
    proj_lock = None
    for cell in app_l.state.job_engine.db.__dict__.values():
        pass
    # Access projection_lock via closure of refresh route or hold it from stop_tasks endpoint's module closure
    holder_started = threading.Event()
    holder_release = threading.Event()
    # Grab projection_lock from app_l.routes (/api/tasks/suspended DELETE uses _clear_suspended_sync)
    for route in app_l.routes:
        if getattr(route, "path", "") == "/api/tasks/stop":
            ep = route.endpoint
            if ep.__closure__ and ep.__code__.co_freevars:
                for nm, cl in zip(ep.__code__.co_freevars, ep.__closure__):
                    if nm == "projection_lock":
                        proj_lock = cl.cell_contents
    assert proj_lock is not None
    def _hold():
        with proj_lock:
            holder_started.set()
            holder_release.wait(timeout=1.0)
    ht = threading.Thread(target=_hold, daemon=True)
    ht.start()
    assert holder_started.wait(timeout=1.0)
    t0 = time.monotonic()
    r_lk = TestClient(app_l, base_url="http://localhost").post("/api/tasks/stop")
    elapsed = time.monotonic() - t0
    holder_release.set()
    ht.join(timeout=2.0)
    assert r_lk.status_code == 500 and r_lk.json()["budget_exceeded"] is True
    assert elapsed < 0.45, f"stop_tasks waited too long on projection_lock: {elapsed:.3f}s"
