"""Stage 3A-1：迁移、恢复、实例隔离与 Win64 Job Object 回归。"""

import ctypes
import hashlib
import json
import os
import socket
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import psutil
import pytest

from corpus_factory import db, paths, proc_guard as guard, security
from corpus_factory.models import WorkMetadata, classify_content_status


def legacy(path, status="failed"):
    con = sqlite3.connect(path, isolation_level=None)
    con.execute("PRAGMA journal_mode=WAL")
    for statement in db.SCHEMA_SQL.split(";"):
        if statement.strip():
            con.execute(statement)
    con.execute("""INSERT INTO works(work_uid,item_id,platform,domain,creator_slug,canonical_url,
                   status,content_status,created_at,updated_at) VALUES('u','1','yt','d','c','url',?,?, 't','t')""",
                (status, status))
    return con


def columns(con):
    return len(con.execute("PRAGMA table_info(works)").fetchall())


def test_wal_upgrade(tmp_path):
    path = tmp_path / "state.db"
    with closing(legacy(path)):
        assert (tmp_path / "state.db-wal").stat().st_size
        store = db.StateDB(path)
        assert store.list_works(status="failed")[0]["status"] == "failed_retryable"
        with store.transaction() as con:
            assert columns(con) == 41
            assert con.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    db.StateDB(path)
    backup, = store.backups_dir.glob("*.db")
    with closing(sqlite3.connect(backup)) as con:
        assert con.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert columns(con) == 35
        assert con.execute("SELECT status FROM works").fetchone() == ("failed",)


@pytest.mark.parametrize("mode", ["DELETE", "WAL"])
def test_future_untouched(tmp_path, mode):
    path = tmp_path / "state.db"
    with closing(sqlite3.connect(path)) as con:
        con.execute(f"PRAGMA journal_mode={mode}")
        con.execute("PRAGMA user_version=9")
    before = path.read_bytes()
    with pytest.raises(db.UnsupportedSchemaVersionError):
        db.StateDB(path)
    assert before == path.read_bytes()
    assert list(tmp_path.iterdir()) == [path]


def test_same_second_change(tmp_path):
    path = tmp_path / "state.db"
    with closing(legacy(path, "pending")) as old:
        backups = []

        def mutate(stage):
            if stage == "after_backup":
                backups.append(stage)
                if len(backups) == 1:
                    old.execute("UPDATE works SET status='completed',content_status='ready'")

        store = db.StateDB(path, _migration_fault_hook=mutate)
        assert len(backups) == 2
        assert store.get_by_uid("u")["delivery_mode"] == "legacy_unknown"
        with store.transaction() as con:
            backup = con.execute("SELECT backup_path FROM schema_migrations").fetchone()[0]
        with closing(sqlite3.connect(backup)) as snapshot:
            assert snapshot.execute("SELECT status FROM works").fetchone()[0] == "completed"


def test_every_ddl_prefix_rollback(tmp_path):
    probe = tmp_path / "probe.db"
    legacy(probe).close()
    steps = []
    db.StateDB(probe, _migration_fault_hook=steps.append)
    ddl = [s for s in steps if s.startswith(("ALTER", "CREATE"))]
    assert len(ddl) == 6 + 4 + 10
    for index, statement in enumerate(ddl + ["before_verify"]):
        path = tmp_path / f"legacy{index}.db"
        legacy(path).close()

        def fault(stage):
            if stage == statement:
                raise RuntimeError("injected")

        with pytest.raises(RuntimeError, match="injected"):
            db.StateDB(path, _migration_fault_hook=fault)
        with closing(sqlite3.connect(path)) as con:
            assert columns(con) == 35
            assert con.execute("PRAGMA user_version").fetchone()[0] == 0
            assert con.execute("SELECT status FROM works").fetchone()[0] == "failed"
            assert con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [("works",)]


def reject(con):
    assert columns(con) == 41
    raise RuntimeError("post_commit")


def test_fresh_and_corrupt(tmp_path):
    path = tmp_path / "state.db"
    steps = []
    store = db.StateDB(path, _migration_fault_hook=steps.append)
    assert not any(s.startswith("ALTER") for s in steps)
    with store.transaction() as con:
        assert columns(con) == 41
        assert con.execute("SELECT name FROM schema_migrations").fetchone()[0] == "v110_fresh_init"
        con.execute("DROP INDEX idx_job_items_queue")
    with pytest.raises(db.DatabaseSchemaCorruptError):
        db.StateDB(path)


def test_fresh_failure(tmp_path):
    path = tmp_path / "state.db"
    with pytest.raises(db.DatabaseRecoveryRequiredError, match="新库已隔离"):
        db.StateDB(path, _post_commit_verify_hook=reject)
    assert not path.exists() and list(tmp_path.glob("state.db.failed_*"))
    assert not (tmp_path / "backups").exists()
    assert not (tmp_path / "tmp" / ".db_recovery_pending.json").exists()


def test_reentrant_recovery(tmp_path):
    path = tmp_path / "state.db"
    legacy(path).close()
    marker = tmp_path / "tmp" / ".db_recovery_pending.json"

    def crash(stage):
        if stage == "after_isolation":
            assert not path.exists() and marker.exists()
            raise InterruptedError("power loss")

    with pytest.raises(InterruptedError):
        db.StateDB(path, _post_commit_verify_hook=reject, _migration_fault_hook=crash)
    data = json.loads(marker.read_text())
    backup = Path(data["backup_path"])
    assert hashlib.sha256(backup.read_bytes()).hexdigest() == data["sha256"]
    assert list(tmp_path.glob("state.db.failed_*"))
    marker.write_text(json.dumps(dict(data, sha256="invalid")))
    with pytest.raises(db.DatabaseRecoveryRequiredError, match="SHA-256"):
        db.StateDB(path)
    assert marker.exists() and not path.exists()
    marker.write_text(json.dumps(data))

    def verify_old(stage):
        if stage == "after_backup":
            assert not marker.exists()
            with closing(sqlite3.connect(path)) as con:
                assert columns(con) == 35
                assert con.execute("PRAGMA quick_check").fetchone()[0] == "ok"

    store = db.StateDB(path, _migration_fault_hook=verify_old)
    assert not marker.exists()
    assert store.get_by_uid("u")["status"] == "failed_retryable"


def test_jobs_atomic_page_and_publish(tmp_path):
    store = db.StateDB(tmp_path / "state.db")
    args = dict(client_request_id="request", platform="yt", domain="d", target_kind="creator",
                job_kind="creator_harvest", options_json={"b": 2, "a": 1})
    with ThreadPoolExecutor(4) as pool:
        jobs = list(pool.map(lambda _: store.create_job(**args), range(8)))
    assert len({j["job_id"] for j in jobs}) == 1
    job = jobs[0]["job_id"]
    with pytest.raises(db.ClientRequestConflictError):
        store.create_job(**dict(args, domain="other"))
    row = dict(platform="yt", domain="d", creator_slug="c", harvest_scope="creator", item_id="1",
               work_uid="yt:d:creator:c:1", canonical_url="url")
    uid = row["work_uid"]
    stats = store.insert_discovery_page(job, 0, [row, row], rejected_count=1, cursor_json={"page": 1})
    assert stats == dict(page_raw_count=3, page_valid_count=2, page_rejected_count=1,
                         page_inserted_count=1, page_duplicate_count=1)
    with pytest.raises(sqlite3.IntegrityError):
        store.insert_discovery_page(job, 0, [dict(row, work_uid="2"), dict(row, work_uid="3", canonical_url="")],
                                    cursor_json={"page": 2})
    assert len(store.list_items(job)) == 1
    assert json.loads(store.get_job(job)["cursor_json"]) == {"page": 1}
    store.update_item(job, 0, uid, status="running")
    assert store.get_job(job)["running_count"] == 1
    journal = store.create_journal(job_id=job, execution_gen=0, work_uid=uid, phase="publishing",
                                   manifest_json=[{"kind": "raw_markdown"}], tx_payload_json={"execution_gen": 0})
    assert store.bump_execution_gen(job, 0) == 1
    work = WorkMetadata("yt", "1", "d", "c", "video", "url")
    with pytest.raises(db.StaleExecutionGenError):
        with store.transaction() as con:
            store.upsert_work_in_tx(con, work)
            store.update_journal_in_tx(con, journal["journal_id"], phase="committed", execution_gen=0)
    assert store.get_by_uid(uid) is None
    with pytest.raises(db.StaleExecutionGenError):
        store.update_item(job, 0, uid, status="succeeded")
    store.update_journal(journal["journal_id"], phase="rolled_back")
    store.delete_journal(journal["journal_id"])
    store.update_item(job, 1, uid, status="skipped_unselected")
    assert store.reconcile_counts(job, 1)["skipped_unselected_count"] == 1
    store.delete_job(job, 1)
    assert not store.list_items(job)


@pytest.mark.parametrize("status", ["failed_fatal", "failed_retryable", "skipped_permanent"])
def test_classification(status):
    expected = "failed" if status.startswith("failed") else status
    assert classify_content_status(status=status, content_type="visual_only", transcript_chars=1,
                                   keyframe_count=1, ocr_chars=0) == expected


@pytest.mark.parametrize("version", [None, "1.0.2"])
def test_lock_and_probe(tmp_path, version):
    runtime = paths.build_runtime_paths(repo_root=tmp_path)
    runtime.ensure_dirs()
    assert runtime.backups_dir.exists()
    path = runtime.instance_file_path
    path.write_text(json.dumps({"pid": os.getpid(), "version": version, "url": "http://127.0.0.1:1"}))
    with pytest.raises(paths.LegacyInstanceActiveError) as caught:
        paths.DataDirFileLock(runtime.data_dir_lock_path).acquire()
    assert caught.value.exit_code == 11 and caught.value.code == "LEGACY_INSTANCE_ACTIVE"
    assert not runtime.data_dir_lock_path.exists()
    with paths.DataDirFileLock(runtime.data_dir_lock_path, process_verifier=lambda _: False):
        with pytest.raises(OSError):
            paths.DataDirFileLock(runtime.data_dir_lock_path, process_verifier=lambda _: False).acquire()
    path.write_text(json.dumps({"pid": 123}))
    paths.probe_legacy_active_instance(path, process_verifier=lambda pid: pid != 123)


def test_socket_and_origin():
    with security.bind_available_socket(0) as sock:
        port = sock.getsockname()[1]
        with socket.socket() as other, pytest.raises(OSError):
            other.bind(sock.getsockname())
        headers = dict(method="POST", host_header=f"localhost:{port}", origin_header=f"http://localhost:{port}",
                       referer_header=f"http://localhost:{port}/test", bound_port=port)
        security.validate_same_origin(**headers)
        for key in ("host_header", "origin_header", "referer_header"):
            with pytest.raises(security.OriginBlockedError):
                security.validate_same_origin(**dict(headers, **{key: headers[key].replace(str(port), "1")}))


def test_session_and_scrub():
    now = [0]
    tokens = security.SessionTokenManager(clock=lambda: now[0])
    assert tokens.validate_session_token(tokens.session_token)
    assert not tokens.validate_wake_token(tokens.session_token)
    ticket = tokens.issue_boot_ticket()
    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(tokens.consume_boot_ticket, [ticket] * 16)) == 1
    ticket = tokens.issue_boot_ticket()
    now[0] = 30
    assert not tokens.consume_boot_ticket(ticket)
    for key in ("ticket", "boot_ticket", "yb_session", "X-YB-Session-Token", "X-YB-Wake-Token", "instance_wake.key"):
        raw = f"?{key}=private123&next=1 {key}: private123 " + json.dumps({key: "private123"})
        assert "private123" not in security.scrub_sensitive_text(raw)


def test_reparse(tmp_path):
    security.assert_no_reparse_point(tmp_path / "missing", tmp_path)
    with pytest.raises(security.PathTraversalError):
        security.assert_no_reparse_point(tmp_path.parent, tmp_path)
    link = tmp_path / "link"
    target = tmp_path / "real"
    target.mkdir()
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)
    assert security.is_reparse_point(link)
    with pytest.raises(security.PathTraversalError):
        security.assert_no_reparse_point(link / "child", tmp_path)

win64 = pytest.mark.skipif(sys.platform != "win32" or ctypes.sizeof(ctypes.c_void_p) != 8, reason="Win64")


def command(script):
    return [sys.executable, "-B", "-c", script]


@win64
@pytest.mark.parametrize("early_exit", [True, False])
def test_job_tree(tmp_path, early_exit):
    assert ctypes.sizeof(guard.JOBOBJECT_EXTENDED_LIMIT_INFORMATION) == 144
    locked = tmp_path / "child.lock"
    ready = tmp_path / "ready"
    leaf = command(f"import time,os; f=open({str(locked)!r},'w'); "
                   f"open({str(ready)!r},'w').write(str(os.getpid())); time.sleep(60)")
    middle = command(f"import subprocess,time; subprocess.Popen({leaf!r}); time.sleep(60)")
    script = f"import subprocess,time; subprocess.Popen({middle!r}); time.sleep({0 if early_exit else 60})"
    proc = guard.Win32SuspendedProcess(command(script))
    try:
        assert proc.hThread is None
        deadline = time.monotonic() + 8
        while not (ready.exists() and ready.stat().st_size) and time.monotonic() < deadline:
            time.sleep(0.05)
        leaf_pid = int(ready.read_text())
        if early_exit:
            assert guard._wait(proc.hProcess, 3000) == guard.WAIT_OBJECT_0
        assert proc._active() >= 2
        with pytest.raises(PermissionError):
            locked.unlink()
    finally:
        result = proc.stop()
    assert result.stopped and not result.still_alive and result.eof_ok
    locked.unlink()  # 文件锁须立即释放；Windows PID 枚举可能稍晚刷新。
    assert result.active_processes_remaining == 0
    deadline = time.monotonic() + 2
    while psutil.pid_exists(leaf_pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not psutil.pid_exists(leaf_pid)
    assert not any((proc.hThread, proc.hJob, proc.hProcess, proc.out_r, proc.err_r))


@win64
@pytest.mark.parametrize("stage", ["_resume", "_assign"])
def test_startup_cleanup(monkeypatch, stage):
    proc = guard.Win32SuspendedProcess.__new__(guard.Win32SuspendedProcess)
    monkeypatch.setattr(guard, stage, lambda *args: guard.WAIT_FAILED if stage == "_resume" else 0)
    with pytest.raises(OSError) as caught:
        proc.__init__(command("import time; time.sleep(60)"))
    assert caught.value.stop_result.stopped
    assert not any((proc.hThread, proc.hJob, proc.hProcess, proc.out_r, proc.err_r))
    assert not psutil.pid_exists(proc.pid)


@win64
@pytest.mark.parametrize("failure", [guard.WAIT_FAILED, guard.WAIT_TIMEOUT])
@pytest.mark.parametrize("bind_error", [False, True])
def test_uncertain_wait_retains_handles(monkeypatch, failure, bind_error):
    proc = guard.Win32SuspendedProcess.__new__(guard.Win32SuspendedProcess)
    with monkeypatch.context() as patch:
        patch.setattr(guard, "_wait", lambda *args: failure)
        cmd = command("import time; time.sleep(60)")
        if bind_error:
            patch.setattr(guard, "_assign", lambda *args: 0)
            with pytest.raises(OSError) as caught:
                proc.__init__(cmd)
            result = caught.value.stop_result
        else:
            proc.__init__(cmd)
            result = proc.stop()
    try:
        assert not result.stopped and result.still_alive
        assert proc.unsettled[proc.pid] is proc and proc.hProcess and proc.hJob
        assert ("WAIT_FAILED" if failure == guard.WAIT_FAILED else "WAIT_TIMEOUT") in result.io_errors[0]
    finally:
        assert proc.stop().stopped
    assert proc.pid not in proc.unsettled


@win64
def test_spill_and_ring(tmp_path):
    signals = []
    script = "import sys; sys.stdout.buffer.write(b'x'*5000000); sys.stderr.buffer.write(b'y'*3000000+b'end')"
    proc = guard.Win32SuspendedProcess(command(script), tmp_dir=tmp_path,
                                       progress_callback=lambda name, size: signals.append((name, size)))
    result = proc.wait(10)
    assert result.stopped and result.eof_ok and not result.io_errors
    assert proc.stdout_spill_path.name.endswith(".stdout_spill.tmp")
    assert proc.stdout == b"x" * 5000000
    assert proc.stderr == b"y" * ((2 << 20) - 3) + b"end"
    assert sum(n for name, n in signals if name == "stdout") == 5000000
    proc.stdout_spill_path.unlink()


@win64
def test_pump_error():
    def broken(channel, size):
        raise OSError("progress failed")

    proc = guard.Win32SuspendedProcess(command("print(42)"), progress_callback=broken)
    result = proc.wait(5)
    if result.still_alive:
        result = proc.stop()
    assert not result.stopped and not result.eof_ok
    assert "progress failed" in str(result.io_errors)
    assert proc.unsettled[proc.pid] is proc
    proc.close_after_io_error()


@win64
def test_manager_interrupts_wait():
    manager = guard.ProcessTreeManager()
    proc = manager.spawn_suspended(command("import time; time.sleep(20)"))
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(proc.wait, 5)
        time.sleep(0.1)
        assert proc.pid in manager.active_pids()
        assert manager.stop_all(timeout=3)["stopped"]
        assert waiting.result(timeout=1).stopped
    assert not manager.active_pids()
    assert manager.stop_event.is_set()
    manager.reset_stop()
    assert not manager.stop_event.is_set()


@pytest.mark.parametrize("name,active", [("YB-Distill.exe", True), ("pythonw.exe", True), ("editor.exe", False),
                                         (None, False)])
def test_process_identity(tmp_path, monkeypatch, name, active):
    instance = tmp_path / "server_instance.json"
    instance.write_text(json.dumps(dict(pid=42, url="http://127.0.0.1:1")))

    class Process:
        def __init__(self, pid):
            if name is None:
                raise psutil.NoSuchProcess(pid)

        def name(self):
            return name

        def is_running(self):
            return True

        def status(self):
            return psutil.STATUS_RUNNING

    monkeypatch.setattr(paths.psutil, "Process", Process)
    if active:
        with pytest.raises(paths.LegacyInstanceActiveError):
            paths.probe_legacy_active_instance(instance, expected_id="different")
    else:
        paths.probe_legacy_active_instance(instance)


def test_restored_before_marker_removed(tmp_path):
    path = tmp_path / "state.db"
    legacy(path).close()

    def crash(stage):
        if stage == "after_restore":
            raise InterruptedError("before marker removal")

    with pytest.raises(InterruptedError):
        db.StateDB(path, _migration_fault_hook=crash, _post_commit_verify_hook=reject)
    failed, = tmp_path.glob("state.db.failed_*")
    digest = hashlib.sha256(failed.read_bytes()).digest()
    store = db.StateDB(path)
    assert not store.recovery_pending_path.exists()
    assert store.get_by_uid("u")["status"] == "failed_retryable"
    assert digest == hashlib.sha256(failed.read_bytes()).digest()


def test_work_generation_and_completed_guard(tmp_path):
    store = db.StateDB(tmp_path / "state.db")
    job = store.create_job(job_kind="single_capture", target_kind="single", platform="yt", domain="d")
    work = WorkMetadata("yt", "x", "d", "c", "video", "url")
    uid = store.upsert_work(work, last_job_id=job["job_id"], execution_gen=0, delivery_mode="subtitle_direct")
    store.bump_execution_gen(job["job_id"], 0)
    with pytest.raises(db.StaleExecutionGenError):
        store.upsert_work(work, last_job_id=job["job_id"], execution_gen=0)
    store.upsert_work(work, status="skipped_permanent")
    assert store.get_by_uid(uid)["delivery_mode"] == "subtitle_direct"
    assert store.get_by_uid(uid)["status"] == "completed"


@pytest.fixture
def recovery_env(tmp_path):
    runtime = paths.build_runtime_paths(user_data_dir=tmp_path / "ud")
    runtime.ensure_dirs()
    return runtime, db.StateDB(runtime.state_db_path)


@pytest.mark.parametrize("original_domain", ["", "d"])
def test_c16_legacy_reentry_projection_and_stop(recovery_env, monkeypatch, original_domain):
    from fastapi.testclient import TestClient
    from corpus_factory.engine.recovery import run_startup_recovery
    from corpus_factory.task_scheduler import SuspendedTaskStore
    from corpus_factory.web import create_app

    runtime, store = recovery_env
    file = runtime.tmp_dir / "suspended_task.json"
    suspended = SuspendedTaskStore(file)
    original = WorkMetadata("douyin", "11", "d", "c", "video", "https://www.douyin.com/video/11")
    store.upsert_work(original)
    short = "https://v.douyin.com/demo/"
    for tid, kind, payload, cursor in [
        ("creator", "creator_harvest", dict(domain="d", creator_slug="c", url="https://www.douyin.com/user/demo"),
         dict(discovered_works=[dict(item_id=i, canonical_url=f"https://www.douyin.com/video/{i}")
                                for i in ("11", "12", "13")], completed_item_ids=["11"], needs_refresh_ids=["12"])),
        ("short", "single_capture", dict(domain="d", url=short), dict(item_id="")),
        ("known", "single_capture", dict(domain="d", url=original.canonical_url), dict(item_id="11")),
        ("missing", "redownload_media", dict(item_id="999", domain=original_domain), {}),
        ("found", "redownload_media", dict(work_uid="douyin:d:creator:c:11"), {}),
    ]:
        suspended.save(task_id=tid, task_kind=kind, platform="douyin", suspend_reason="滑块",
                       payload=payload, cursor=cursor)

    rename = Path.rename

    def crash(path, dest):
        if path == file:
            raise OSError("before archive")
        return rename(path, dest)

    with monkeypatch.context() as m:
        m.setattr(Path, "rename", crash)
        with pytest.raises(OSError, match="before archive"):
            run_startup_recovery(store, runtime)
    ids = {j["job_id"] for j in store.list_jobs()}
    assert len(ids) == 5 and file.exists()
    app = create_app(runtime_paths=runtime)
    assert file.with_suffix(".migrated.json").exists()
    jobs = {j["legacy_task_id"]: j for j in store.list_jobs()}
    assert {j["job_id"] for j in jobs.values()} == ids
    rows = store.list_items(jobs["creator"]["job_id"])
    assert [(r["status"], r["needs_url_refresh"]) for r in rows] == [
        ("skipped_existing", 0), ("pending", 1), ("pending", 0)]
    assert jobs["creator"]["total_discovered"] == 3
    assert jobs["short"]["target_url"] == short and jobs["short"]["total_discovered"] == 0
    assert jobs["short"]["status"] == "paused_auth" and jobs["known"]["paused_auth_count"] == 1
    assert jobs["found"]["target_url"] == original.canonical_url
    assert store.list_items(jobs["found"]["job_id"])[0]["work_uid"] == "douyin:d:creator:c:11"
    orphan = jobs["missing"]
    assert orphan["domain"] == (original_domain or "_legacy_orphan")
    assert orphan["error_code"] == "LEGACY_ORPHAN_WORK_MISSING"
    assert orphan["status"] == "cancelled" and orphan["total_discovered"] == 0
    projection = json.loads(file.read_text("utf8"))
    assert projection["schema_role"] == "v110_db_projection" and projection["source_db_version"] == 2
    assert len(projection["tasks"]) == 4
    projection["tasks"]["fake"] = dict(projection["tasks"]["short"], task_id="fake")
    file.write_text(json.dumps(projection), "utf8")
    app = create_app(runtime_paths=runtime)
    assert not suspended.load("fake") and len(store.list_jobs()) == 5
    response = TestClient(app, base_url="http://localhost").post("/api/tasks/stop").json()
    assert response["suspended_cleared"] and response["suspended_tasks"] == [] and response["suspended_task"] is None
    assert suspended.is_projection_suppressed() and not file.exists()
    assert not create_app(runtime_paths=runtime).state.suspended_store.list_all()
    assert not file.exists()


def test_c16_quarantine_and_cleanup(recovery_env):
    from corpus_factory.engine.recovery import run_startup_recovery
    from corpus_factory.task_scheduler import SuspendedTaskStore

    runtime, store = recovery_env
    tmp = runtime.tmp_dir
    file = tmp / "suspended_task.json"
    suspended = SuspendedTaskStore(file)
    file.write_bytes(b"{bad")
    assert suspended.has_corrupt_file()
    assert suspended.quarantine_corrupt_file().read_bytes() == b"{bad"
    file.write_bytes(b"{broken")
    keep = ["checkpoints/keep.tmp", "server_instance.json", "instance_wake.key", ".data_dir.lock",
            ".db_recovery_pending.json", "window_state.json", "youtube_auth_health.json",
            "suspended_task.previous.json", "harvest_safe/checkpoints/keep.wav", "other.bin"]
    remove = ["harvest_x", "single_x", "kf_x", "cf_yt_sub_x", "x.part", "x.ytdl", "x.wav", "x.tmp"]
    for name in keep + remove:
        path = tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"keep")
    run_startup_recovery(store, runtime)
    assert len(list(tmp.glob("suspended_task.corrupt_*.json"))) == 2
    assert all((tmp / name).read_bytes() == b"keep" for name in keep)
    assert all(not (tmp / name).exists() for name in remove)


@pytest.mark.parametrize("stage", [
    f"{when}_{phase}:{idx}" for phase in ("backup", "replace") for idx in range(5)
    for when in ("before", "after")
] + ["publishing", "before_commit", "stale", "rollback", "new_target", "tampered"])
def test_c20_all_artifacts_crash_reentry(recovery_env, monkeypatch, stage):
    from corpus_factory.engine.recovery import item_fields, publish_artifacts_with_journal, run_startup_recovery

    runtime, store = recovery_env
    job = store.create_job(platform="youtube", domain="d", job_kind="creator_harvest",
                           creator_slug="c", target_kind="creator", status="running")["job_id"]
    work = WorkMetadata("youtube", "1", "d", "c", "video", "https://youtu.be/abcdefghijk")
    entry = item_fields(work)
    uid = entry["work_uid"]
    store.create_item(job, 0, seq_index=1, status="running", **entry)
    artifacts, files = [], []
    for i, (kind, filename) in enumerate([("raw_markdown", "work.md"), ("index_csv", "index.csv"),
                                         ("media_archive", "a.mp4"), ("keyframes_dir", "kf"),
                                         ("images_dir", "images")]):
        root = runtime.media_archive_dir if i == 2 else runtime.default_corpus_library_dir
        target, staged = root / filename, root / (filename + ".staged")
        artifacts.append(dict(kind=kind, target_path=target, staged_path=staged))
        for path, version in [(target, "old"), (staged, "new")]:
            leaf = path / "nested" / "1.jpg" if i >= 3 else path
            if path == target:
                files.append(leaf)
                if stage == "new_target" and i == 1:
                    continue
            leaf.parent.mkdir(parents=True, exist_ok=True)
            leaf.write_text(version + str(i), "utf8")

    def crash(point):
        if point == {"rollback": "after_replace:3", "new_target": "after_replace:2",
                     "stale": "before_commit", "tampered": "before_commit"}.get(stage, stage):
            assert store.get_journal("test")["phase"] == "publishing"
            raise RuntimeError("power loss")

    with pytest.raises(RuntimeError, match="power loss"):
        publish_artifacts_with_journal(store, artifacts, dict(work=work, cursor={"next": 2},
            job_updates={"status": "completed"}, work_fields={"output_md_path": "work.md"}),
            job_id=job, work_uid=uid, execution_gen=0, journal_id="test", _publish_fault_hook=crash)
    assert store.get_by_uid(uid) is None
    if stage == "stale":
        store.bump_execution_gen(job, 0)
    if stage == "tampered":
        files[4].write_bytes(b"tampered")
    if stage == "rollback":
        replace = os.replace

        def break_restore(src, dest):
            if Path(dest) == files[2]:
                raise OSError("rollback interrupted")
            return replace(src, dest)

        with monkeypatch.context() as m:
            m.setattr(os, "replace", break_restore)
            with pytest.raises(OSError, match="rollback interrupted"):
                run_startup_recovery(store, runtime)
        assert files[0].read_bytes() == b"old0" and store.get_journal("test")["phase"] == "publishing"
    for _ in range(2):
        run_startup_recovery(store, runtime)
        committed = stage in ("after_replace:4", "before_commit")
        current = store.get_job(job)
        assert store.get_journal("test")["phase"] == ("committed" if committed else "rolled_back")
        assert current["status"] == ("completed" if committed else "interrupted")
        assert current["succeeded_count"] == int(committed)
        assert store.get_item(job, uid)["status"] == ("succeeded" if committed else "interrupted")
        assert json.loads(current["cursor_json"]) == ({"next": 2} if committed else {})
        assert bool(store.get_by_uid(uid)) == committed
        for i, file in enumerate(files):
            if stage == "new_target" and i == 1:
                assert not file.exists()
            else:
                assert file.read_text("utf8") == ("new" if committed else "old") + str(i)
        assert not list(runtime.user_data_dir.rglob("*.bak.test"))


def test_c16_selective_clear_and_new_generation(recovery_env):
    from corpus_factory.task_scheduler import SuspendedTaskStore
    from corpus_factory.web import create_app
    from fastapi.testclient import TestClient

    runtime, store = recovery_env
    for jid in ("one", "two"):
        store.create_job(job_id=jid, job_kind="creator_harvest", target_kind="creator", status="paused_auth",
                         domain="d", platform="youtube", target_url="https://www.youtube.com/@test")
    client = TestClient(create_app(runtime_paths=runtime), base_url="http://localhost")
    assert client.delete("/api/tasks/suspended?task_id=one&hide_only=true").json()["cleared_count"] == 1
    tasks = create_app(runtime_paths=runtime).state.suspended_store
    assert not tasks.load("one") and tasks.load("two")
    store.bump_execution_gen("one", 0)
    tasks.sync_from_jobs(store.list_jobs())
    assert tasks.load("one")["execution_gen"] == 1 and tasks.load("two")
    tasks.save(task_kind="single_capture", platform="douyin", payload=dict(domain="d", url="https://v.douyin.com/a/"),
               suspend_reason="验证", task_id="legacy")
    restarted = create_app(runtime_paths=runtime)
    assert len(restarted.state.suspended_store.list_all()) == len(store.list_jobs()) == 3
    assert SuspendedTaskStore(tasks.file_path).load("legacy")["job_id"]
    # P2-03: Default discard (without hide_only) cancels matching paused_auth DB job
    assert client.delete("/api/tasks/suspended?task_id=two").json()["cancelled_job_ids"] == ["two"]
    assert store.get_job("two")["status"] == "cancelled"
    assert store.get_job("one")["status"] == "paused_auth"


def test_c20_live_generation_rejection_and_staged_cleanup(recovery_env):
    from corpus_factory.engine.recovery import publish_artifacts_with_journal, run_startup_recovery

    runtime, store = recovery_env
    job = store.create_job(platform="youtube", domain="d", job_kind="creator_harvest",
                           target_kind="creator", status="running")["job_id"]
    uid = "youtube:d:creator:c:1"
    target = runtime.default_corpus_library_dir / "old.md"
    staged = target.with_suffix(".staged.tmp")
    target.write_bytes(b"old")
    staged.write_bytes(b"new")
    entry = dict(kind="raw_markdown", staged_path=staged, target_path=target)

    def bump(stage):
        if stage == "before_commit":
            store.bump_execution_gen(job, 0)

    with pytest.raises(db.StaleExecutionGenError):
        publish_artifacts_with_journal(store, [entry], {}, job_id=job, execution_gen=0, work_uid=uid,
                                       journal_id="live", _publish_fault_hook=bump)
    assert store.get_journal("live")["phase"] == "rolled_back" and target.read_bytes() == b"old"
    staged.write_bytes(b"staged")
    store.create_journal(journal_id="staging", work_uid=uid, phase="staged",
                         manifest_json=[dict(staged_path=str(staged))], tx_payload_json={})
    run_startup_recovery(store, runtime)
    assert not staged.exists() and target.read_bytes() == b"old"
    assert store.get_journal("staging")["phase"] == "rolled_back"
