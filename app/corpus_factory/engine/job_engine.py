"""采集任务状态机、可恢复发现与串行消费。"""
from __future__ import annotations

import inspect
import json
import logging
import threading
import tempfile
import time
from collections import deque
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from ..db import ClientRequestConflictError, DatabaseRecoveryRequiredError, StaleExecutionGenError
from ..security import assert_no_reparse_point, sanitize_persisted_options, scrub_sensitive_text, validate_safe_slug
from .error_classifier import classify_error, ErrorClass
from .recovery import (commit_payload, encode, item_fields, metadata,
                       publish_artifacts_with_journal, uid_of)

_logger = logging.getLogger("corpus_factory.engine.job_engine")

JOB_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"discovering", "running", "interrupted", "cancelled"}),
    "discovering": frozenset({
        "pending_selection", "running", "pausing", "paused_auth",
        "failed_fatal", "interrupted", "completed", "completed_with_issues", "cancelled",
    }),
    "pending_selection": frozenset({"running", "interrupted", "cancelled"}),
    "running": frozenset({
        "pausing", "paused_auth", "paused_circuit_breaker",
        "failed_fatal", "interrupted", "completed", "completed_with_issues", "cancelled",
    }),
    "pausing": frozenset({
        "paused_user", "paused_auth", "cancelled",
        "completed", "completed_with_issues", "failed_fatal", "interrupted",
    }),
    "paused_user": frozenset({"discovering", "pending_selection", "running", "cancelled"}),
    "paused_auth": frozenset({"discovering", "pending_selection", "running", "cancelled"}),
    "paused_circuit_breaker": frozenset({"running", "cancelled"}),
    "interrupted": frozenset({"discovering", "pending_selection", "running", "cancelled"}),
    # 终态严格不可变：补抓/续扫一律创建带 parent_job_id 的子批次
    "completed": frozenset(),
    "completed_with_issues": frozenset(),
    "failed_fatal": frozenset(),
    "cancelled": frozenset(),
}

ITEM_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"running", "skipped_existing", "skipped_unselected", "cancelled"}),
    "running": frozenset({
        "succeeded", "skipped_existing", "skipped_permanent",
        "failed_retryable", "failed_fatal", "paused_auth",
        "pending", "interrupted", "cancelled",
    }),
    "paused_auth": frozenset({"pending", "cancelled"}),
    "interrupted": frozenset({"pending", "cancelled"}),
    "succeeded": frozenset(),
    "skipped_existing": frozenset(),
    "skipped_permanent": frozenset(),
    "skipped_unselected": frozenset(),
    "failed_retryable": frozenset(),
    "failed_fatal": frozenset(),
    "cancelled": frozenset(),
}


ACTIVE_JOB_STATUSES = frozenset(k for k, v in JOB_ALLOWED_TRANSITIONS.items() if v)


def _now():
    return datetime.now(timezone.utc).isoformat()


class JobConflictError(RuntimeError):
    status_code = 409


class ActiveWorkRegistry:
    kinds = frozenset(("capture_job", "single_capture", "redownload_media",
                       "distill_single", "distill_batched", "distill_fusion",
                       "cuda_runtime_install"))

    def __init__(self):
        self.active_work_registry_lock = threading.Lock()
        self._ops = {}
        self._accepting_new_work = True

    def try_register(self, op_id, op_kind, domain, cancel_event, thread_ref=None, *, token=None, stage="", model_id="", progress_pct=0, detail=""):
        if op_kind not in self.kinds:
            raise ValueError(op_kind)
        with self.active_work_registry_lock:
            if not self._accepting_new_work or op_id in self._ops:
                return False
            self._ops[op_id] = [
                op_kind, domain, cancel_event, thread_ref, token, time.monotonic(),
                str(stage or ""), str(model_id or ""),
                max(0, min(100, int(progress_pct or 0))), str(detail or ""),
            ]
            return True

    def update_stage(self, op_id, stage, *, model_id=None, progress_pct=None, detail=None):
        with self.active_work_registry_lock:
            entry = self._ops.get(op_id)
            if entry is not None:
                entry[6] = str(stage or "")
                if model_id is not None:
                    entry[7] = str(model_id or "")
                if progress_pct is not None:
                    if len(entry) < 10:
                        entry.extend([0, ""])
                    entry[8] = max(0, min(100, int(progress_pct)))
                if detail is not None:
                    if len(entry) < 10:
                        entry.extend([0, ""])
                    entry[9] = str(detail)

    def unregister(self, op_id):
        with self.active_work_registry_lock:
            return self._ops.pop(op_id, None) is not None

    def cancel_all(self):
        with self.active_work_registry_lock:
            for entry in self._ops.values():
                event, token = entry[2], entry[4]
                if token:
                    token.cancel_requested = True
                event.set()
            return len(self._ops)

    def _snapshot(self):
        now = time.monotonic()
        return [
            dict(
                op_id=k,
                op_kind=v[0],
                domain=v[1],
                cancelling=v[2].is_set(),
                elapsed_sec=round(max(0.0, now - v[5]), 2),
                last_stage=v[6],
                model_id=v[7] if len(v) > 7 else "",
                progress_pct=v[8] if len(v) > 8 else 0,
                detail=v[9] if len(v) > 9 else "",
            )
            for k, v in self._ops.items()
        ]

    def snapshot(self):
        with self.active_work_registry_lock:
            return self._snapshot()

    def has_active_work(self):
        return bool(self.snapshot())

    def try_begin_shutdown_if_idle(self):
        with self.active_work_registry_lock:
            if not self._accepting_new_work:
                return False, self._snapshot()
            if self._ops:
                return False, self._snapshot()
            self._accepting_new_work = False
            return True, []

    def reopen_accepting(self):
        with self.active_work_registry_lock:
            self._accepting_new_work = True


@dataclass
class JobRunToken:
    job_id: str
    execution_gen: int
    cancel_event: threading.Event = field(default_factory=threading.Event)
    pause_requested: bool = False
    cancel_requested: bool = False

    def check(self):
        if self.cancel_event.is_set():
            raise InterruptedError("作业已取消或暂停")


def has_active_job_conflict(db, *, domain=None, work_uid=None):
    if not domain and not work_uid:
        raise ValueError("需指定专题或作品")
    with db.transaction() as con:
        marks = ",".join("?" for _ in ACTIVE_JOB_STATUSES)
        return bool(con.execute(f"""SELECT 1 FROM capture_jobs j WHERE j.status IN ({marks})
            AND (? IS NULL OR j.domain=?) AND (? IS NULL OR EXISTS (
                SELECT 1 FROM capture_job_items i WHERE i.job_id=j.job_id AND i.work_uid=?)) LIMIT 1""",
            (*ACTIVE_JOB_STATUSES, domain, domain, work_uid, work_uid)).fetchone())


def _transition(db, con, token, status, **fields):
    job = db.get_job_in_tx(con, token.job_id)
    db.assert_execution_gen_in_tx(con, token.job_id, token.execution_gen)
    if status not in JOB_ALLOWED_TRANSITIONS[job["status"]]:
        raise JobConflictError(f"{job['status']} -> {status}")
    if status not in ACTIVE_JOB_STATUSES:
        fields["finished_at"] = _now()
    if status.startswith("paused_"):
        fields["paused_at"] = _now()
    return db.update_job_in_tx(con, token.job_id, token.execution_gen, status=status, **fields)


def _item(db, con, token, row, status, **fields):
    if status not in ITEM_ALLOWED_TRANSITIONS[row["status"]]:
        raise JobConflictError(f"{row['status']} -> {status}")
    return db.update_item_in_tx(con, token.job_id, token.execution_gen, row["work_uid"], status=status, **fields)


class CaptureJobEngine:
    def __init__(self, db, paths=None, *, corpus_library_dir=None, registry=None, adapters=None,
                 proc_manager=None, config_store=None, media_processor=None, _publish_fault_hook=None, backoff=(1, 2)):
        self.db = db
        self.paths = paths
        self.adapters = adapters
        self.proc_manager = proc_manager
        self.config_store = config_store
        self.media_processor = media_processor
        self.library = Path(corpus_library_dir or paths.default_corpus_library_dir) if (
            corpus_library_dir or paths) else None
        self.registry = registry or ActiveWorkRegistry()
        self._publish_fault_hook = _publish_fault_hook
        self._lock = threading.RLock()
        self._tokens = {}
        self.backoff = backoff
        # Single-slot FIFO scheduler guaranteeing at most 1 capture/redownload Job consumes at once (P1-06)
        self._slot_lock = threading.Lock()
        self._queue_lock = threading.Lock()
        self._pending_queue = deque()
        self._queued_handles = {}
        self._slot_worker = None
        self._last_results = {}
        self._last_errors = {}
        self._last_callback_errors = {}
        self._unsettled_drain_jobs = {}
        self._unsettled_drain_reservations = {}

    def unsettled_drain_jobs(self):
        with self._queue_lock:
            return dict(self._unsettled_drain_jobs)

    def reconcile_unsettled_drain_job(self, job_id):
        """Clear a previously recorded drain-cancel failure placeholder once the DB job is cancelled/terminal (H02-R)."""
        with self._queue_lock:
            self._unsettled_drain_jobs.pop(job_id, None)
            res_id = self._unsettled_drain_reservations.pop(job_id, None)
        if res_id:
            self.registry.unregister(res_id)
            return True
        return False

    def retry_unsettled_drains(self):
        """Retry cancelling all recorded unsettled drain jobs and clear their registry reservations."""
        with self._queue_lock:
            pending_ids = list(self._unsettled_drain_jobs.keys())
        cleared = []
        failed = {}
        for jid in pending_ids:
            try:
                self.cancel(jid)
                self.reconcile_unsettled_drain_job(jid)
                cleared.append(jid)
            except Exception as exc:
                failed[jid] = str(exc)
        return {"cleared": cleared, "failed": failed}

    def has_active_job_conflict(self, **filters):
        return has_active_job_conflict(self.db, **filters)

    def create_job(self, *, options=None, items=None, **fields):
        fields.setdefault("job_kind", "creator_harvest")
        fields.setdefault("target_kind", {"creator_harvest": "creator", "single_capture": "single",
                                         "redownload_media": "redownload", "retry_failed_pool": "retry_batch"
                                         }[fields["job_kind"]])
        opts = dict(options if options is not None else json.loads(fields.get("options_json", "{}")))
        for key in ("force_full_rescan", "auto_consume"):
            if key in fields:
                opts[key] = fields.pop(key)
        rows = [item_fields(w) for w in items] if items is not None else None
        if rows:
            fields.setdefault("creator_slug", rows[0]["creator_slug"])
        if rows is not None:
            import hashlib
            opts["initial_items_sha256"] = hashlib.sha256(encode(rows).encode()).hexdigest()
            fields.setdefault("discovery_complete", 1)
        opts = sanitize_persisted_options(opts)
        fields["options_json"] = encode(opts)
        jid = fields.setdefault("job_id", uuid4().hex)
        with self.db.transaction() as con:
            job = self.db.create_job_in_tx(con, **fields)
            if job["job_id"] == jid and rows is not None and not job["total_discovered"]:
                self._check_rows(job, rows)
                self.db.insert_discovery_page_in_tx(con, jid, job["execution_gen"], rows)
                return self.db.get_job_in_tx(con, jid)
            return job

    @staticmethod
    def _check_rows(job, rows):
        for row in rows:
            if any(row[k] != job[k] for k in ("domain", "platform", "creator_slug")):
                raise ValueError("WORK_UID_MISMATCH")

    def publish_artifacts_with_journal(self, *args, **kwargs):
        kwargs.setdefault("_publish_fault_hook", self._publish_fault_hook)
        return publish_artifacts_with_journal(self.db, *args, **kwargs)

    def _stop(self, job_id, cancel, archive=False):
        with self._lock, self.db.transaction() as con:
            job = self.db.get_job_in_tx(con, job_id)
            token = self._tokens.get(job_id) or JobRunToken(job_id, job["execution_gen"])
            if job["status"] not in ACTIVE_JOB_STATUSES:
                return job
            if not cancel and "pausing" not in JOB_ALLOWED_TRANSITIONS[job["status"]]:
                if job["status"] in ("pausing", "paused_user"):
                    return job
                raise JobConflictError("当前状态不可暂停")
            if cancel:
                token.cancel_requested = True
            elif token.cancel_requested or job["status"] == "pausing":
                return job
            else:
                token.pause_requested = True
            token.cancel_event.set()
            if not cancel:
                result = _transition(self.db, con, token, "pausing")
                if job_id not in self._tokens:
                    return _transition(self.db, con, token, "paused_user")
                return result
            for row in self.db.list_items_in_tx(con, job_id):
                if "cancelled" in ITEM_ALLOWED_TRANSITIONS[row["status"]]:
                    _item(self.db, con, token, row, "cancelled")
            _transition(self.db, con, token, "cancelled", archived=int(archive),
                        archived_at=_now() if archive else "")
            self.db.bump_execution_gen_in_tx(con, job_id, token.execution_gen)
            return self.db.get_job_in_tx(con, job_id)

    def pause(self, job_id):
        return self._stop(job_id, False)

    def cancel(self, job_id, *, archive=False):
        res = self._stop(job_id, True, archive)
        self.reconcile_unsettled_drain_job(job_id)
        return res

    def resume(self, job_id, *, expected_status: str | None = None, expected_execution_gen: int | None = None):
        with self._lock, self.db.transaction() as con:
            job = self.db.get_job_in_tx(con, job_id)
            if expected_status is not None and job["status"] != expected_status:
                raise JobConflictError(f"JOB_STATUS_CHANGED:{job['status']}")
            if expected_execution_gen is not None and int(job["execution_gen"]) != int(expected_execution_gen):
                raise StaleExecutionGenError(f"STALE_EXECUTION_GEN:{job_id}/{expected_execution_gen}")
            if job_id in self._tokens or job["status"] not in {
                    "paused_user", "paused_auth", "paused_circuit_breaker", "interrupted", "pending_selection"}:
                raise JobConflictError("不可恢复")
            gen = self.db.bump_execution_gen_in_tx(con, job_id, job["execution_gen"])
            token = JobRunToken(job_id, gen)
            for row in self.db.list_items_in_tx(con, job_id):
                if row["status"] in ("interrupted", "paused_auth"):
                    _item(self.db, con, token, row, "pending", needs_url_refresh=int(
                        row["platform"] == "douyin" or row["needs_url_refresh"]))
            state = "running" if job["discovery_complete"] or job["status"] in (
                "paused_circuit_breaker", "pending_selection") else "discovering"
            return _transition(self.db, con, token, state, resumed_count=job["resumed_count"] + 1,
                               consecutive_transient_failures=0, error_code="", error_class="", error_summary="")

    pause_job = pause
    cancel_job = cancel
    resume_job = resume

    def archive_job(self, job_id):
        with self.db.transaction() as con:
            job = self.db.get_job_in_tx(con, job_id)
            if job["status"] in ACTIVE_JOB_STATUSES:
                raise JobConflictError("ACTIVE_JOB_CONFLICT")
            return self.db.update_job_in_tx(con, job_id, job["execution_gen"], archived=1, archived_at=_now())

    def rebuild_remaining(self, job_id, *, scope="unfinished_all", resume_discovery=False, work_uid=None):
        if scope not in {"failed_retryable", "unfinished_all", "include_upcoming"}:
            raise ValueError(scope)
        with self.db.transaction() as con:
            parent = self.db.get_job_in_tx(con, job_id)
            if parent["status"] in ACTIVE_JOB_STATUSES:
                raise JobConflictError("ACTIVE_JOB_CONFLICT")
            gen = parent["execution_gen"] + 1
            fields = {k: parent[k] for k in ("domain", "platform", "creator_slug", "creator_name",
                                             "target_url")}
            parent_opts = sanitize_persisted_options(json.loads(parent.get("options_json") or "{}"))
            fields["options_json"] = encode(parent_opts)
            child = self.db.create_job_in_tx(con, **fields, parent_job_id=job_id, execution_gen=gen,
                job_kind=parent["job_kind"] if resume_discovery else "retry_failed_pool",
                target_kind=parent["target_kind"] if resume_discovery else "retry_batch",
                discovery_complete=int(not resume_discovery),
                cursor_json=parent["cursor_json"] if resume_discovery else "{}")
            rows = []
            for row in self.db.list_items_in_tx(con, job_id):
                wanted = row["status"] == "failed_retryable" or (
                    scope != "failed_retryable" and row["status"] in {"failed_fatal", "interrupted", "pending",
                                                                      "paused_auth", "cancelled"}) or (
                    scope == "include_upcoming" and row["error_code"] == "YT_PREMIERE_UPCOMING")
                if (row["work_uid"] == work_uid if work_uid else wanted):
                    rows.append({k: row[k] for k in ("platform", "domain", "creator_slug", "harvest_scope",
                        "item_id", "work_uid", "work_type", "title", "canonical_url", "metadata_json",
                        "needs_url_refresh", "urls_fetched_at")})
            if not rows and not resume_discovery:
                raise JobConflictError("没有可重试条目")
            self.db.insert_discovery_page_in_tx(con, child["job_id"], gen, rows)
            return self.db.get_job_in_tx(con, child["job_id"])

    def retry_failed(self, job_id):
        return self.rebuild_remaining(job_id, scope="failed_retryable")

    def retry_single_item(self, work_uid, *, job_id=None):
        if not job_id:
            with self.db.transaction() as con:
                row = con.execute("SELECT job_id FROM capture_job_items WHERE work_uid=? ORDER BY id DESC LIMIT 1",
                                  (work_uid,)).fetchone()
                if not row:
                    raise KeyError(work_uid)
                job_id = row[0]
        return self.rebuild_remaining(job_id, work_uid=work_uid)

    def retry_domain_failed(self, domain, *, include_upcoming=False):
        """Aggregate retryable failed items across ALL historical jobs in domain (P2-04)."""
        clean_domain = validate_safe_slug(str(domain or ""))
        with self.db.transaction() as con:
            marks = ",".join("?" for _ in ACTIVE_JOB_STATUSES)
            active_uids = {
                r[0] for r in con.execute(
                    f"""SELECT DISTINCT i.work_uid FROM capture_job_items i
                        JOIN capture_jobs j ON j.job_id=i.job_id
                        WHERE j.domain=? AND j.status IN ({marks})""",
                    (clean_domain, *ACTIVE_JOB_STATUSES),
                )
            }
            done_uids = {
                r[0] for r in con.execute(
                    "SELECT work_uid FROM works WHERE domain=? AND status='completed'",
                    (clean_domain,),
                )
            }
            rows = [
                dict(r) for r in con.execute(
                    """SELECT i.*, j.target_url, j.target_kind, j.creator_name, j.options_json
                       FROM capture_job_items i
                       JOIN capture_jobs j ON j.job_id=i.job_id
                       WHERE j.domain=? AND j.status NOT IN (""" + marks + """)
                       ORDER BY i.id DESC""",
                    (clean_domain, *ACTIVE_JOB_STATUSES),
                )
            ]
            latest_by_uid = {}
            for row in rows:
                uid = row["work_uid"]
                if uid not in latest_by_uid:
                    latest_by_uid[uid] = row
            groups = {}
            non_exec_retry_keys = {
                "max_items", "since_date", "force_full_rescan", "page_size",
                "auto_consume", "client_request_id", "initial_items_sha256",
            }
            for uid, row in latest_by_uid.items():
                if uid in active_uids or uid in done_uids:
                    continue
                hit = (row["status"] == "failed_retryable") or (
                    bool(include_upcoming) and row.get("error_code") == "YT_PREMIERE_UPCOMING"
                )
                if not hit:
                    continue
                raw_opts = sanitize_persisted_options(json.loads(row.get("options_json") or "{}"))
                exec_opts = {k: v for k, v in raw_opts.items() if k not in non_exec_retry_keys}
                norm_key = encode(exec_opts)
                gkey = (row["platform"], row["creator_slug"], norm_key)
                groups.setdefault(gkey, (exec_opts, []))[1].append(row)
            if not groups:
                raise JobConflictError("NO_RETRYABLE_ITEMS")
            created_jobs = []
            for (plat, slug, _norm_key), (clean_opts, items) in groups.items():
                sample = items[0]
                child = self.db.create_job_in_tx(
                    con,
                    domain=clean_domain,
                    platform=plat,
                    creator_slug=slug,
                    creator_name=sample.get("creator_name", ""),
                    target_url=sample.get("target_url", ""),
                    options_json=encode(clean_opts),
                    parent_job_id=sample["job_id"],
                    job_kind="retry_failed_pool",
                    target_kind="retry_batch",
                    discovery_complete=1,
                    cursor_json="{}",
                )
                page_rows = [
                    {k: r[k] for k in ("platform", "domain", "creator_slug", "harvest_scope",
                        "item_id", "work_uid", "work_type", "title", "canonical_url", "metadata_json",
                        "needs_url_refresh", "urls_fetched_at")}
                    for r in items
                ]
                self.db.insert_discovery_page_in_tx(con, child["job_id"], child["execution_gen"], page_rows)
                created_jobs.append(self.db.get_job_in_tx(con, child["job_id"]))
            return created_jobs

    def submit_job(self, job_id, processor=None, *, fetch_page=None, on_complete=None, cancel_event=None):
        """Enqueue a job onto the single-slot FIFO worker (at most 1 consuming job at a time)."""
        job = self.db.get_job(job_id)
        if not job:
            raise KeyError(job_id)
        kind = job["job_kind"] if job["job_kind"] in ("single_capture", "redownload_media") else "capture_job"
        reservation = "dispatch:" + job_id
        ev = threading.Event()
        done_ev = threading.Event()
        if cancel_event is not None and cancel_event.is_set():
            self.cancel(job_id)
            self._last_results[job_id] = self.db.get_job(job_id)
            done_ev.set()
            return done_ev
        if not self.registry.try_register(reservation, kind, job["domain"], ev, stage="queued"):
            self.cancel(job_id)
            raise JobConflictError("SHUTTING_DOWN")
        item = {
            "job_id": job_id,
            "job_gen": job["execution_gen"],
            "processor": processor,
            "fetch_page": fetch_page,
            "on_complete": on_complete,
            "ext_cancel": cancel_event,
            "res_event": ev,
            "reservation": reservation,
            "done_ev": done_ev,
        }
        with self._queue_lock:
            self._pending_queue.append(item)
            self._queued_handles[job_id] = item
            if self._slot_worker is None or not self._slot_worker.is_alive():
                t = threading.Thread(target=self._slot_worker_loop, name="yb-capture-slot-worker", daemon=False)
                self._slot_worker = t
                t.start()
        return done_ev

    def get_last_result(self, job_id):
        with self._queue_lock:
            return self._last_results.get(job_id), self._last_errors.get(job_id)

    def _slot_worker_loop(self):
        import logging as _logging

        def _drain_remaining(reason_exc):
            while True:
                with self._queue_lock:
                    if not self._pending_queue:
                        self._slot_worker = None
                        return
                    rem = self._pending_queue.popleft()
                    self._queued_handles.pop(rem["job_id"], None)
                    self._last_errors[rem["job_id"]] = reason_exc
                cancel_ok = False
                drain_result = None
                drain_err = reason_exc
                try:
                    drain_result = self.cancel(rem["job_id"])
                    cancel_ok = True
                    drain_err = None
                except Exception as cancel_exc:
                    drain_err = cancel_exc
                    _logging.exception("FIFO 排空取消队列任务失败 job_id=%s", rem["job_id"], exc_info=cancel_exc)
                    with self._queue_lock:
                        self._unsettled_drain_jobs[rem["job_id"]] = str(cancel_exc)
                        self._unsettled_drain_reservations[rem["job_id"]] = rem["reservation"]
                        self._last_errors[rem["job_id"]] = cancel_exc
                        self._last_callback_errors[rem["job_id"]] = cancel_exc
                    with self.registry.active_work_registry_lock:
                        self.registry._accepting_new_work = False
                    self.registry.update_stage(rem["reservation"], "drain_cancel_failed")
                if rem["on_complete"] is not None:
                    try:
                        rem["on_complete"](rem["job_id"], drain_result, drain_err)
                    except BaseException as cb_exc:
                        _logging.exception("FIFO 排空完成回调异常 job_id=%s", rem["job_id"], exc_info=cb_exc)
                        with self._queue_lock:
                            self._last_callback_errors[rem["job_id"]] = cb_exc
                if cancel_ok:
                    self.registry.unregister(rem["reservation"])
                rem["done_ev"].set()

        fatal_exc = None
        try:
            while True:
                with self._queue_lock:
                    if not self._pending_queue:
                        self._slot_worker = None
                        return
                    entry = self._pending_queue.popleft()
                    self._queued_handles.pop(entry["job_id"], None)
                jid = entry["job_id"]
                res_ev = entry["res_event"]
                ext_cancel = entry["ext_cancel"]
                result = None
                err = None
                try:
                    if res_ev.is_set() or (ext_cancel is not None and ext_cancel.is_set()):
                        result = self.cancel(jid)
                    else:
                        cur = self.db.get_job(jid)
                        if cur and cur["status"] in ("queued", "discovering", "running"):
                            result = self.run_job(jid, processor=entry["processor"], fetch_page=entry["fetch_page"])
                        else:
                            result = cur
                except BaseException as exc:
                    err = exc
                finally:
                    with self._queue_lock:
                        self._last_results[jid] = result
                        if err is not None:
                            self._last_errors[jid] = err
                        else:
                            self._last_errors.pop(jid, None)
                        if len(self._last_results) > 256:
                            oldest = next(iter(self._last_results))
                            self._last_results.pop(oldest, None)
                            self._last_errors.pop(oldest, None)
                    if entry["on_complete"] is not None:
                        try:
                            entry["on_complete"](jid, result, err)
                        except BaseException as cb_exc:
                            _logging.exception("FIFO 完成回调异常 job_id=%s", jid, exc_info=cb_exc)
                            with self._queue_lock:
                                self._last_callback_errors[jid] = cb_exc
                            if isinstance(cb_exc, DatabaseRecoveryRequiredError):
                                fatal_exc = cb_exc
                                with self.registry.active_work_registry_lock:
                                    self.registry._accepting_new_work = False
                    self.registry.unregister(entry["reservation"])
                    entry["done_ev"].set()
                if fatal_exc is not None:
                    _drain_remaining(fatal_exc)
                    return
        except BaseException as loop_exc:
            _logging.exception("FIFO Worker 未预期异常退出", exc_info=loop_exc)
            _drain_remaining(loop_exc)
        finally:
            with self._queue_lock:
                if not self._pending_queue and self._slot_worker is threading.current_thread():
                    self._slot_worker = None

    def insert_discovery_page(self, token, works, cursor, *, complete=False, stop_reason="", rejected_count=0):
        rows = [item_fields(w) for w in works]
        for row in rows:
            if not row.get("urls_fetched_at"):
                row["urls_fetched_at"] = _now()
        with self.db.transaction() as con:
            token.check()
            job = self.db.get_job_in_tx(con, token.job_id)
            self._check_rows(job, rows)
            if job["status"] != "discovering":
                raise JobConflictError(job["status"])
            stats = self.db.insert_discovery_page_in_tx(con, token.job_id, token.execution_gen, rows,
                cursor_json=encode(cursor), rejected_count=rejected_count)
            self.db.update_job_in_tx(con, token.job_id, token.execution_gen,
                discovery_complete=int(complete), discovery_stop_reason=stop_reason)
            return stats

    def discover_pages(self, token, fetch_page):
        """fetch_page 接收从 0 开始的页号和 token，返回 DiscoveryResult。"""
        from ..adapters.base import IncrementalStopTracker

        job = self.db.get_job(token.job_id)
        opts = json.loads(job["options_json"])
        cursor = json.loads(job["cursor_json"])
        tracker = (IncrementalStopTracker.from_state_dict(cursor["tracker"]) if cursor.get("tracker")
                   else IncrementalStopTracker(**{k: opts[k] for k in (
                       "threshold", "force_full_rescan", "since_date", "max_items") if k in opts}))
        start = cursor.get("next_page_index", cursor.get("resume_page_index", 0))
        anchors = set(cursor.get("boundary_anchor_ids", []))
        with self.db.transaction() as con:
            known = {r[0] for r in con.execute("""SELECT work_uid FROM capture_job_items
                WHERE job_id IN (?,?) UNION SELECT work_uid FROM works WHERE domain=?""",
                (token.job_id, job["parent_job_id"], job["domain"]))}

        def _apply_works_to_tracker(works, *, probe=False):
            rows, ids, hit = [], [], False
            for work in works:
                key = item_fields(work)["work_uid"]
                hit |= key in known
                ids.append(work.item_id)
                old = self.db.get_by_uid(key) if key in known else None
                already_done = bool(old and old["status"] == "completed")
                # P2-05 / M03: Never exceed max_items during probe OR partial_works exception recovery.
                at_cap_before = (
                    tracker.max_items is not None
                    and tracker.new_eligible_count >= tracker.max_items
                    and not already_done
                )
                if at_cap_before:
                    tracker.stopped_early = True
                    tracker.stop_reason = "max_items"
                    break
                stop = tracker.observe(work, already_completed=already_done)
                if work.item_id in tracker.eligible_ids:
                    rows.append(work)
                if stop and (not probe or tracker.stop_reason == "max_items"):
                    break
            max_items_hit = tracker.stopped_early and tracker.stop_reason == "max_items"
            return rows, ids, hit, max_items_hit

        def scan(index, probe=False):
            token.check()
            try:
                page = fetch_page(index, token)
            except Exception as exc:
                partial = getattr(exc, "partial_works", None)
                if partial:
                    cursor.update(getattr(exc, "cursor", {}))
                    p_rows, p_ids, _p_hit, p_cap = _apply_works_to_tracker(partial, probe=probe)
                    cursor["tracker"] = tracker.to_state_dict()
                    for rw in p_rows:
                        known.add(item_fields(rw)["work_uid"])
                    self.insert_discovery_page(
                        token, p_rows, cursor,
                        complete=p_cap,
                        stop_reason="max_items" if p_cap else "",
                        rejected_count=max(0, len(p_ids) - len(p_rows)),
                    )
                raise
            rows, ids, hit, max_items_hit = _apply_works_to_tracker(page.works, probe=probe)
            for rw in rows:
                known.add(item_fields(rw)["work_uid"])
            done = page.discovery_complete or max_items_hit or (tracker.stopped_early and not probe)
            reason = tracker.stop_reason or page.stop_reason
            if not probe or done:
                cursor.update(next_page_index=index + 1, boundary_anchor_ids=ids[-5:])
            cursor["tracker"] = tracker.to_state_dict()
            self.insert_discovery_page(token, rows, cursor, complete=done, stop_reason=reason,
                                       rejected_count=len(ids) - len(rows) + page.extra.get("rejected_count", 0))
            if not done and not ids and not reason.startswith("incomplete_"):
                raise RuntimeError("发现页没有进展")
            if probe and not done and tracker.stopped_early and tracker.stop_reason != "max_items":
                tracker.stopped_early = False
                tracker.stop_reason = tracker.stop_message = ""
                tracker.consecutive_done = tracker.consecutive_too_old = 0
            return done or reason.startswith("incomplete_"), hit, bool(anchors.intersection(ids))

        index = 0
        if start or job["resumed_count"] or job["parent_job_id"]:
            tracker.stopped_early = False
            tracker.stop_reason = tracker.stop_message = ""
            # 探头期间保留原尾部断点，二次中断后仍从第 1 页开始。
            while True:
                end, hit, _ = scan(index, True)
                if end:
                    return
                index += 1
                if hit or not known:
                    break
            index = 0
            if anchors:
                for overlap in (3, 6, 12, 24):
                    base = max(0, start - overlap)
                    for i in range(base, start):
                        end, _, matched = scan(i, True)
                        if end:
                            return
                        if matched:
                            index = i + 1
                            break
                    if index or not base:
                        break
        while True:
            end, _, _ = scan(index)
            if end:
                return
            index += 1

    def _existing(self, row, *, require_domain_dir=True):
        from ..library.reader import validate_markdown_identity

        if self.library is None:
            raise ValueError("缺少语料库根目录")
        for key in ("platform", "domain", "creator_slug", "item_id"):
            if validate_safe_slug(row[key]) != row[key]:
                raise ValueError("WORK_UID_MISMATCH")
        domain = self.library / row["domain"]
        assert_no_reparse_point(domain, self.library)
        if not domain.is_dir():
            if require_domain_dir:
                raise ValueError("DOMAIN_MISSING")
            return False
        if domain.parent != self.library:
            raise ValueError("DOMAIN_MISSING")
        uid = row["work_uid"]
        if uid_of(row) != uid:
            raise ValueError("WORK_UID_MISMATCH")
        old = self.db.get_by_uid(uid)
        if old and uid_of(old) != uid:
            raise ValueError("WORK_UID_MISMATCH")
        work = metadata(row)
        folder = "_singles" if work.harvest_scope == "single" else work.creator_slug
        target = domain / folder / "raw" / f"{work.publish_date}_{work.item_id}.md"
        assert_no_reparse_point(target, domain)
        validate_markdown_identity(target, uid)
        if old and old["output_md_path"]:
            md = self.library / old["output_md_path"]
            assert_no_reparse_point(md, domain)
            return validate_markdown_identity(md, uid) and old["status"] == "completed"
        return False

    def _set_item_stage(self, token, row, stage: str, *, model_id: str | None = None,
                        progress_pct: int | None = None, detail: str | None = None) -> None:
        clean = str(stage or "").strip()
        if not clean:
            return
        self.registry.update_stage(token.job_id, clean, model_id=model_id,
                                   progress_pct=progress_pct, detail=detail)
        if row.get("last_stage") == clean:
            return
        try:
            updated = self.db.update_item(token.job_id, token.execution_gen, row["work_uid"], last_stage=clean)
            if updated is not None:
                row["last_stage"] = clean
        except (StaleExecutionGenError, KeyError, ValueError):
            raise
        except Exception as exc:
            _logger.warning("回写条目阶段失败 job=%s item=%s stage=%s err=%s", token.job_id, row.get("item_id"), clean, exc)

    def _make_stage_progress_cb(self, token, row):
        cb_lock = threading.Lock()
        max_pct = [0]
        max_rank = [0]
        did_dl_model = [False]
        _RANK = {
            "resolving": 10,
            "subtitle_fetch": 20,
            "media_download": 30,
            "whisper_downloading": 40,
            "whisper_loading": 50,
            "asr_transcribe": 60,
            "visual_extract": 70,
            "publishing": 80,
        }

        def _stage_progress_cb(stage_name: str, info: dict | None = None) -> None:
            meta = info or {}
            st = str(stage_name or "").lower()
            model_id = str(meta.get("model_id") or "") or None
            detail = str(meta.get("detail") or meta.get("message") or "").strip() or None
            raw_sub_pct = meta.get("progress_pct")
            sub_pct = max(0, min(100, int(round(float(raw_sub_pct))))) if isinstance(raw_sub_pct, (int, float)) else None

            with cb_lock:
                if st == "media_download":
                    target_stage = "media_download"
                    raw_pct = 10 + round((sub_pct or 0) * 0.30)
                elif st == "whisper_downloading":
                    did_dl_model[0] = True
                    target_stage = "whisper_downloading"
                    raw_pct = 40 + round((sub_pct or 0) * 0.15)
                elif st == "whisper_loading":
                    target_stage = "whisper_loading"
                    raw_pct = 55 if did_dl_model[0] else 42
                elif st in ("whisper_transcribing", "whisper_segment", "whisper_window", "asr_transcribe"):
                    target_stage = "asr_transcribe"
                    raw_pct = 45 + round((sub_pct or 0) * 0.50)
                elif st in ("keyframes", "visual_extract", "ocr") or st.startswith("ocr"):
                    target_stage = "visual_extract"
                    raw_pct = 85
                else:
                    return

                rank = _RANK.get(target_stage, 0)
                clamped = max(0, min(99, int(raw_pct)))
                # Drop late events from an earlier stage or lower percentage so stage/detail never regress.
                if rank < max_rank[0] or (rank == max_rank[0] and clamped < max_pct[0]):
                    return
                if rank > max_rank[0]:
                    max_rank[0] = rank
                if clamped > max_pct[0]:
                    max_pct[0] = clamped
                out_pct = max_pct[0]

            self._set_item_stage(token, row, target_stage, model_id=model_id, progress_pct=out_pct, detail=detail)
        return _stage_progress_cb

    def _fail(self, token, row, exc, result):
        category = result.error_class
        status, work_status, stop = {
            ErrorClass.PERMANENT_UNAVAILABLE: ("skipped_permanent", "skipped_permanent", None),
            ErrorClass.AUTH_OR_VERIFICATION_REQUIRED: ("paused_auth", "waiting_verification", "paused_auth"),
            ErrorClass.ITEM_RETRYABLE: ("failed_retryable", "failed_retryable", None),
            ErrorClass.TRANSIENT_RETRYABLE: ("failed_retryable", "failed_retryable", None),
            ErrorClass.SYSTEM_FATAL: ("failed_fatal", "failed_fatal", "failed_fatal"),
        }[category]
        details = dict(error_code=result.error_code, error_class=category.value,
                       error_message=scrub_sensitive_text(str(exc))[:500])
        with self.db.transaction() as con:
            token.check()
            job = self.db.get_job_in_tx(con, token.job_id)
            extra = {}
            if result.deferred_upcoming:
                extra["metadata_json"] = encode({**json.loads(row["metadata_json"]), "deferred_upcoming": True})
            _item(self.db, con, token, row, status, **details, **extra)
            old = self.db.get_by_uid_in_tx(con, row["work_uid"])
            if (not old or old["status"] != "completed") and result.error_code != "IDENTITY_CONFLICT":
                self.db.upsert_work_in_tx(con, metadata(row), status=work_status, last_job_id=token.job_id,
                    execution_gen=token.execution_gen, attempt_count=row["attempt_count"], **details)
            if category == ErrorClass.TRANSIENT_RETRYABLE:
                streak = job["consecutive_transient_failures"] + 1
                self.db.update_job_in_tx(con, token.job_id, token.execution_gen, consecutive_transient_failures=streak)
                if streak >= job["max_consecutive_failures"] and job["pending_count"]:
                    stop = "paused_circuit_breaker"
            elif category == ErrorClass.ITEM_RETRYABLE and job["consecutive_transient_failures"]:
                self.db.update_job_in_tx(con, token.job_id, token.execution_gen, consecutive_transient_failures=0)
            if stop:
                _transition(self.db, con, token, stop, error_code=result.error_code,
                            error_class=category.value, error_summary=details["error_message"])
            return bool(stop)

    def _consume(self, token, job, processor):
        opts = json.loads(job["options_json"])
        force = (opts.get("force_full_rescan") or
                 job["job_kind"] in ("redownload_media", "retry_failed_pool"))
        require_domain_dir = not (job["job_kind"] == "redownload_media" and not opts.get("reextract_visual_demo"))
        sync_legacy_single = bool(opts.get("sync_legacy_caller")) and job["job_kind"] in ("single_capture", "redownload_media")
        while True:
            token.check()
            with self.db.transaction() as con:
                row = con.execute("""SELECT * FROM capture_job_items WHERE job_id=? AND status='pending'
                                     ORDER BY seq_index LIMIT 1""", (token.job_id,)).fetchone()
                if row is None:
                    return
                row = dict(row)
                if not row["selected"]:
                    _item(self.db, con, token, row, "skipped_unselected")
                    continue
                row = _item(self.db, con, token, row, "running", started_at=_now())
            uid = row["work_uid"]
            max_tries = 1 if sync_legacy_single else min(3, row["max_attempts"])
            for attempt in range(max_tries):
                token.check()
                row = self.db.update_item(token.job_id, token.execution_gen, uid,
                                          attempt_count=row["attempt_count"] + 1)
                try:
                    if self._existing(row, require_domain_dir=require_domain_dir) and not force:
                        with self.db.transaction() as con:
                            token.check()
                            _item(self.db, con, token, row, "skipped_existing")
                        break
                    # 回调只生成暂存产物及事务参数，正式发布统一在引擎中执行。
                    with ExitStack() as stack:
                        output = (dict(processor(row.copy(), token)) if processor else
                                  self._process_adapter(row, token, job, stack))
                        token.check()
                        artifacts = output.pop("artifacts", None)
                        jid = output.pop("journal_id", None)
                        if output.get("media_archive_update") is None:
                            output.setdefault("work", metadata(row))
                        output["execution_gen"] = token.execution_gen
                        self._existing(row, require_domain_dir=require_domain_dir)
                        self.registry.update_stage(token.job_id, "publishing", progress_pct=97, detail="正在校验并写入知识库...")
                        if artifacts:
                            self.publish_artifacts_with_journal(artifacts, output, journal_id=jid,
                                job_id=token.job_id, execution_gen=token.execution_gen, work_uid=uid,
                                cancel_event=token.cancel_event)
                        else:
                            with self.db.transaction() as con:
                                token.check()
                                commit_payload(self.db, con, token.job_id, uid, json.loads(encode(output)))
                    break
                except (InterruptedError, StaleExecutionGenError):
                    raise
                except Exception as exc:
                    token.check()
                    # 提交后清理失败或模拟崩溃不能把已成功的 Item 反向改写成失败。
                    current = self.db.get_item(token.job_id, uid)
                    if not current or current["status"] != "running":
                        raise
                    with self.db.transaction() as con:
                        if con.execute("""SELECT 1 FROM publish_journal
                            WHERE job_id=? AND work_uid=? AND phase='publishing'""",
                            (token.job_id, uid)).fetchone():
                            raise
                    result = classify_error(exc, row["platform"])
                    _logger.exception(
                        "采集条目异常 job=%s item=%s platform=%s stage=%s class=%s code=%s",
                        token.job_id,
                        row.get("item_id"),
                        row.get("platform"),
                        row.get("last_stage") or "unknown",
                        result.error_class.value,
                        result.error_code,
                    )
                    if result.error_class == ErrorClass.TRANSIENT_RETRYABLE and attempt + 1 < max_tries:
                        token.cancel_event.wait(self.backoff[attempt])
                        continue
                    if self._fail(token, row, exc, result):
                        return
                    break

    def _finish(self, token):
        with self.db.transaction() as con:
            token.check()
            job = self.db.get_job_in_tx(con, token.job_id)
            if job["status"] != "running":
                return job
            if any(job[k + "_count"] for k in ("pending", "running", "paused_auth", "interrupted")):
                raise JobConflictError("队列尚未收敛")
            issue = not job["discovery_complete"] or job["failed_retryable_count"] or job["skipped_permanent_count"]
            state = "failed_fatal" if job["failed_fatal_count"] else "completed_with_issues" if issue else "completed"
            code = "" if job["discovery_complete"] else (
                "DY_DISCOVERY_INCOMPLETE" if job["platform"] == "douyin" else "DISCOVERY_INCOMPLETE")
            return _transition(self.db, con, token, state, error_code=code)

    def _adapter_page(self, job, index, token):
        from ..adapters.base import DiscoveryResult, IncrementalStopTracker

        adapter = self.adapters[job["platform"]]
        url = job["target_url"]
        args = dict(domain=job["domain"], creator_slug=job["creator_slug"])
        opts = json.loads(job["options_json"])
        if job["target_kind"] == "single":
            parsed = adapter.parse_target(url)
            event_key = "stop_event" if hasattr(adapter, "download_images") else "cancel_event"
            work = adapter.resolve_single(url, **args, **{event_key: token.cancel_event})
            if not work.item_id or work.platform != job["platform"]:
                raise ValueError("WORK_UID_MISMATCH")
            if opts.get("sync_legacy_caller") and parsed.item_id and str(work.item_id).strip() != str(parsed.item_id).strip():
                raise ValueError(f"IDENTITY_CONFLICT: 解析作品 ID 与链接不一致（expected={parsed.item_id}, resolved={work.item_id}）")
            work.harvest_scope = "single"
            return DiscoveryResult([work])
        has_own_discover_page = hasattr(adapter, "discover_page") and not (
            type(adapter).__dict__.get("discover_works") is not None
            and type(adapter).__dict__.get("discover_page") is None
        )
        if has_own_discover_page:
            return adapter.discover_page(url, **args, page_index=index, page_size=opts.get("page_size", 50),
                                         cancel_event=token.cancel_event)
        tracker_kw = {k: opts[k] for k in ("threshold", "force_full_rescan", "since_date", "max_items") if k in opts}
        if not tracker_kw:
            tracker_kw["force_full_rescan"] = True
        with self.db.transaction() as con:
            done_ids = {r[0] for r in con.execute(
                "SELECT item_id FROM works WHERE domain=? AND status='completed'", (job["domain"],)
            )}
        # 无独立分页能力的平台从头复扫，由数据库去重。
        disc = adapter.discover_works(
            url, **args, tracker=IncrementalStopTracker(**tracker_kw),
            is_completed_fn=lambda iid: iid in done_ids, stop_event=token.cancel_event,
        )
        if opts.get("sync_legacy_caller") and getattr(disc, "works", None):
            for w in disc.works:
                w.domain = job["domain"]
                w.creator_slug = job["creator_slug"]
        return disc

    def _effective_options(self, job):
        opts = sanitize_persisted_options(json.loads(job.get("options_json") or "{}"))
        if self.config_store is not None:
            cfg = self.config_store.get_internal()
            compute = cfg.get("compute") or {}
            network = cfg.get("network") or {}
            server_cfg = cfg.get("server") or {}
            opts.setdefault("whisper_model", str(compute.get("whisper_model") or "large-v3-turbo"))
            opts.setdefault("device_mode", str(compute.get("device_mode") or "auto"))
            opts.setdefault("asr_language", str(compute.get("asr_language") or "auto"))
            opts.setdefault("output_language", str(compute.get("output_language") or "zh-CN"))
            opts.setdefault("model_mirror", str(network.get("model_mirror") or "hf-mirror"))
            raw_min = server_cfg.get("min_free_disk_gb")
            min_gb = 2.0 if (raw_min is None or (isinstance(raw_min, str) and not raw_min.strip())) else float(raw_min)
            opts.setdefault("min_free_disk_gb", min_gb)
        return opts

    def _effective_archive_dir(self, opts):
        if opts.get("media_archive_dir"):
            return Path(opts["media_archive_dir"])
        if self.config_store is not None:
            return self.config_store.get_media_archive_dir()
        return self.paths.media_archive_dir

    def _effective_model_cache_dir(self, opts):
        if opts.get("model_cache_dir"):
            return Path(opts["model_cache_dir"])
        if self.config_store is not None:
            return self.config_store.get_model_cache_dir()
        return self.paths.model_cache_dir

    def _validate_media_integrity(self, target_path, *, event=None):
        from ..media.ffmpeg_tools import MediaDecodeError, probe_media_info

        p = Path(target_path)
        if not p.is_file() or p.stat().st_size == 0:
            raise MediaDecodeError("MEDIA_CORRUPT: 下载媒体文件为空或写入失败。")
        ext = p.suffix.lower()
        if ext in (".mp4", ".mkv", ".webm", ".mov", ".avi", ".flv"):
            info = probe_media_info(p, app_dir=self.paths.app_dir, proc_manager=self.proc_manager, cancel_event=event)
            if "video" not in info.streams or info.width <= 0 or info.height <= 0:
                raise MediaDecodeError(f"MEDIA_CORRUPT: 文件缺少有效视频流（streams={sorted(info.streams)}），拒绝覆盖旧归档。")
        elif ext in (".jpg", ".jpeg", ".png", ".webp"):
            from PIL import Image

            try:
                with Image.open(p) as im:
                    im.verify()
                with Image.open(p) as im2:
                    im2.load()
                    if im2.size[0] <= 0 or im2.size[1] <= 0:
                        raise ValueError("图片尺寸非法")
            except Exception as exc:
                raise MediaDecodeError(f"MEDIA_CORRUPT: 图片校验失败（可能已截断损坏）：{exc}") from exc
        else:
            raise MediaDecodeError(f"MEDIA_CORRUPT: 不支持的归档媒体扩展名：{ext}")

    def _process_redownload_adapter(self, row, token, job, opts, stack):
        from ..adapters.base import VerificationRequiredError
        from ..adapters.youtube.adapter import _call_compatible
        from ..library.reader import write_raw_markdown_and_index
        from ..media.router import VisualOnlyNeedsVideoError, process_work_four_tracks

        import shutil

        proc_fn = self.media_processor or process_work_four_tracks
        existing = self.db.get_by_uid(row["work_uid"])
        if (
            existing is None
            or str(existing.get("domain") or "") != str(row["domain"])
            or str(existing.get("item_id") or "") != str(row["item_id"])
            or str(existing.get("harvest_scope") or "") != str(row["harvest_scope"])
        ):
            raise ValueError("IDENTITY_MISMATCH")

        adapter = self.adapters[row["platform"]]
        event = token.cancel_event
        reextract = bool(opts.get("reextract_visual_demo"))
        canonical_url = str(existing["canonical_url"])
        domain = str(existing["domain"])
        creator_slug = str(existing["creator_slug"])
        item_id = str(existing["item_id"])
        platform = str(existing["platform"])

        self.registry.update_stage(token.job_id, "resolving")
        if platform == "douyin":
            resolved = adapter.resolve_single(
                canonical_url, domain=domain, creator_slug=creator_slug, stop_event=event
            )
        else:
            resolved = _call_compatible(
                adapter.resolve_single, canonical_url, domain=domain, creator_slug=creator_slug, cancel_event=event
            )
        if resolved.platform and str(resolved.platform).strip() != platform:
            raise ValueError(f"IDENTITY_MISMATCH: platform db={platform} resolved={resolved.platform}")
        if resolved.item_id and str(resolved.item_id).strip() != item_id:
            raise ValueError(f"IDENTITY_MISMATCH: item_id db={item_id} resolved={resolved.item_id}")

        jid = uuid4().hex
        archive = self._effective_archive_dir(opts)
        archive.mkdir(parents=True, exist_ok=True)
        # Same-volume staging directory matching media_archive anchor (P1-08)
        media_stage = Path(stack.enter_context(tempfile.TemporaryDirectory(
            dir=archive, prefix=f".staging.{jid}.")))
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(
            dir=self.paths.tmp_dir, prefix="redl_")))

        self._set_item_stage(token, row, "media_download")
        staged_images = []
        video_file = None
        if resolved.work_type == "image" and resolved.image_urls and platform == "douyin":
            staged_images = adapter.download_images(resolved, tmp, stop_event=event)
        elif resolved.video_url and Path(resolved.video_url).is_file():
            src_p = Path(resolved.video_url)
            dst_p = tmp / f"{item_id}{src_p.suffix or '.mp4'}"
            shutil.copy2(src_p, dst_p)
            video_file = dst_p
        elif platform == "youtube":
            video_file = _call_compatible(
                adapter.download_media, canonical_url, tmp, item_id=item_id, cancel_event=event
            )
            if not video_file or not Path(video_file).is_file():
                raise ValueError("MEDIA_UNAVAILABLE: 未获取到可归档的真实原视频文件。")
        elif platform == "douyin" and resolved.video_url.startswith(("http://", "https://")):
            video_file = adapter.download_media(resolved, tmp, stop_event=event)
        else:
            raise ValueError("MEDIA_UNAVAILABLE: 未获取到可归档的真实原视频/原图文件。")

        token.check()
        if staged_images:
            for img_p in staged_images:
                self._validate_media_integrity(img_p, event=event)
        else:
            self._validate_media_integrity(video_file, event=event)

        arch_sub = Path(platform) / domain / str(existing["harvest_scope"]) / item_id
        if not reextract:
            # Metadata-preserving fast path: ONLY update media archive path, retained flag & delivery_mode (P1-09)
            staged_arch_dir = media_stage / arch_sub
            staged_arch_dir.mkdir(parents=True, exist_ok=True)
            target_arch_dir = archive / arch_sub
            if staged_images:
                for idx, img_p in enumerate(staged_images, start=1):
                    shutil.copy2(img_p, staged_arch_dir / f"img_{idx:02d}{img_p.suffix.lower() or '.jpg'}")
                rel_arch = (arch_sub / f"img_01{staged_images[0].suffix.lower() or '.jpg'}").as_posix()
                media_artifact = {"kind": "media_archive", "staged_path": staged_arch_dir, "target_path": target_arch_dir}
            else:
                fname = f"{item_id}{video_file.suffix.lower() or '.mp4'}"
                staged_file = staged_arch_dir / fname
                shutil.copy2(video_file, staged_file)
                rel_arch = (arch_sub / fname).as_posix()
                media_artifact = {"kind": "media_archive", "staged_path": staged_file, "target_path": target_arch_dir / fname}
            return {
                "media_archive_update": {
                    "media_archive_rel_path": rel_arch,
                    "media_retained": True,
                    "delivery_mode": "media_retained",
                },
                "artifacts": [media_artifact],
                "journal_id": jid,
            }

        # Re-extract visual_demo while preserving ALL existing non-empty metadata fields from works row (P1-09)
        work = metadata(existing)
        if not work.title and resolved.title:
            work.title = resolved.title
        if not work.publish_ts and resolved.publish_ts:
            work.publish_ts = resolved.publish_ts
        if (not work.publish_date or work.publish_date == "00000000") and resolved.publish_date:
            work.publish_date = resolved.publish_date
        if not work.source_creator and resolved.source_creator:
            work.source_creator = resolved.source_creator
        if not work.duration_sec and resolved.duration_sec:
            work.duration_sec = resolved.duration_sec
        if resolved.subtitles and not work.subtitles:
            work.subtitles = resolved.subtitles
        if resolved.chapters and not work.chapters:
            work.chapters = resolved.chapters
        domain_dir = self.library / work.domain
        assert_no_reparse_point(domain_dir, self.library)
        domain_dir.mkdir(parents=True, exist_ok=True)
        base = domain_dir / ("_singles" if work.harvest_scope == "single" else work.creator_slug)
        lib_stage = Path(stack.enter_context(tempfile.TemporaryDirectory(
            dir=domain_dir, prefix=f".staged.{jid}.")))
        self._set_item_stage(token, row, "visual_extract" if (staged_images and not video_file) else "asr_transcribe")
        redl_kwargs = dict(
            raw_dir=base / "raw",
            keyframes_dir=base / "keyframes" / work.item_id,
            images_dir=base / "images" / work.item_id,
            media_archive_dir=archive,
            tmp_dir=tmp,
            staged_dir=lib_stage,
            media_staged_dir=media_stage,
            video_path=video_file,
            image_paths=staged_images or None,
            cancel_event=event,
            visual_demo=True,
            retain_raw_media=True,
            app_dir=self.paths.app_dir,
            model_cache_dir=self._effective_model_cache_dir(opts),
            proc_manager=self.proc_manager,
            **{k: opts[k] for k in ("min_free_disk_gb", "asr_language", "whisper_model", "device_mode",
                                    "model_mirror", "max_keyframes", "sample_fps") if k in opts},
        )
        try:
            sig_params = inspect.signature(proc_fn).parameters
            if "progress_cb" in sig_params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig_params.values()):
                redl_kwargs["progress_cb"] = self._make_stage_progress_cb(token, row)
        except (TypeError, ValueError):
            pass
        result = proc_fn(work, **redl_kwargs)
        fields = dict(
            content_type=result.content_type, subtitle_source=result.subtitle_source,
            vad_speech_ratio=result.vad_speech_ratio, transcript_chars=result.transcript_chars,
            ocr_chars=result.ocr_chars, keyframe_count=len(result.keyframes),
            media_retained=bool(result.media_archived_path),
        )
        entries = write_raw_markdown_and_index(
            corpus_library_dir=self.library, work=work, markdown_body=result.markdown_body,
            staged_dir=lib_stage, journal_id=jid, **fields
        )
        delivery_mode = getattr(result, "delivery_mode", "") or (
            "media_retained" if result.media_archived_path else "visual_frames_only"
        )
        artifacts = list(getattr(result, "artifacts", []) or [])
        fields.update(
            output_md_path=Path(entries[0]["target_path"]).relative_to(self.library).as_posix(),
            delivery_mode=delivery_mode, ocr_status=getattr(result, "ocr_status", "not_needed"),
            attempt_count=row["attempt_count"], last_attempt_at=_now(),
        )
        for entry in artifacts:
            if entry["kind"] == "media_archive":
                fields["media_archive_rel_path"] = Path(entry["target_path"]).relative_to(archive).as_posix()
        return dict(work=work, work_fields=fields, artifacts=entries + artifacts, journal_id=jid)

    def _process_adapter(self, row, token, job, stack):
        from ..adapters.base import VerificationRequiredError, _normalize_subtitle_fetch_result
        from ..adapters.youtube.adapter import _call_compatible
        from ..library.reader import write_raw_markdown_and_index
        from ..media.router import VisualOnlyNeedsVideoError, process_work_four_tracks

        proc_fn = self.media_processor or process_work_four_tracks
        opts = self._effective_options(job)
        if job["job_kind"] == "redownload_media":
            return self._process_redownload_adapter(row, token, job, opts, stack)

        adapter = self.adapters[row["platform"]]
        work = metadata(row)
        retain = bool(opts.get("retain_raw_media"))
        visual = bool(opts.get("visual_demo"))
        if opts.get("user_note") and not work.user_note:
            work.user_note = str(opts["user_note"])
        if opts.get("perspective"):
            work.single_perspective = str(opts["perspective"])
        domain_dir = self.library / work.domain
        assert_no_reparse_point(domain_dir, self.library)
        domain_dir.mkdir(parents=True, exist_ok=True)
        base = domain_dir / ("_singles" if work.harvest_scope == "single" else work.creator_slug)
        jid = uuid4().hex
        archive = self._effective_archive_dir(opts)
        archive.mkdir(parents=True, exist_ok=True)
        # Same-volume staging directories per target anchor (P1-08)
        stage = Path(stack.enter_context(tempfile.TemporaryDirectory(
            dir=domain_dir, prefix=f".staged.{jid}.")))
        media_stage = Path(stack.enter_context(tempfile.TemporaryDirectory(
            dir=archive, prefix=f".staging.{jid}.")))
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=self.paths.tmp_dir, prefix="harvest_")))
        event = token.cancel_event
        video, images = None, []
        audio_only_used = False
        local_media_raw = str(opts.get("local_media_path") or "").strip()
        _stage_progress_cb = self._make_stage_progress_cb(token, row)
        self.registry.update_stage(token.job_id, "resolving", progress_pct=5, detail="")
        if local_media_raw and Path(local_media_raw).is_file():
            video = Path(local_media_raw)
        elif hasattr(adapter, "fetch_subtitles_via_ytdlp"):
            if not work.subtitles and not retain:
                self._set_item_stage(token, row, "subtitle_fetch", progress_pct=10, detail="正在直通提取字幕...")
                result = _normalize_subtitle_fetch_result(_call_compatible(
                    adapter.fetch_subtitles_via_ytdlp, work.canonical_url, tmp, cancel_event=event))
                if result.status == "auth_required":
                    detail = f"{result.error_code}: {result.raw_excerpt}" if result.raw_excerpt else result.error_code
                    raise VerificationRequiredError(detail)
                if result.status not in ("ok", "no_tracks"):
                    if opts.get("sync_legacy_caller"):
                        _logger.warning("同步兼容模式字幕直通回退下载 item=%s code=%s detail=%s",
                                        work.item_id, result.error_code, scrub_sensitive_text(result.raw_excerpt or "")[:240])
                        work.subtitles = []
                    else:
                        from ..adapters.base import StructuredPlatformError
                        detail = f"{result.error_code}: {result.raw_excerpt}" if result.raw_excerpt else result.error_code
                        sub_cls = classify_error(result.raw_excerpt or result.error_code, row["platform"], error_code=result.error_code)
                        raise StructuredPlatformError(
                            detail,
                            error_code=sub_cls.error_code,
                            error_class=sub_cls.error_class.value,
                            raw_excerpt=result.raw_excerpt,
                        )
                else:
                    work.subtitles = result.segments
            if not work.subtitles or retain or visual:
                self._set_item_stage(token, row, "media_download", progress_pct=10, detail="正在下载音视频媒体流...")
                dl_kwargs: dict[str, Any] = {"item_id": work.item_id, "cancel_event": event}
                try:
                    dl_params = inspect.signature(adapter.download_media).parameters
                    dl_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in dl_params.values())
                    if not retain and not visual and ("audio_only" in dl_params or dl_var_kw):
                        dl_kwargs["audio_only"] = True
                        audio_only_used = True
                    if "progress_cb" in dl_params or dl_var_kw:
                        dl_kwargs["progress_cb"] = _stage_progress_cb
                except (TypeError, ValueError):
                    pass
                video = _call_compatible(adapter.download_media, work.canonical_url, tmp, **dl_kwargs)
        else:
            self._set_item_stage(token, row, "media_download")
            if opts.get("sync_legacy_caller"):
                legacy_kw = dict(stop_event=event, needs_url_refresh=bool(row["needs_url_refresh"]))
                if work.work_type == "image":
                    if not work.image_urls and not row["needs_url_refresh"]:
                        raise ValueError(f"MEDIA_UNAVAILABLE: 作品 {work.item_id} 缺少可下载直链。")
                    images = adapter.download_images(work, tmp, **legacy_kw)
                else:
                    if not (work.video_url or work.video_urls) and not row["needs_url_refresh"]:
                        raise ValueError(f"MEDIA_UNAVAILABLE: 作品 {work.item_id} 缺少可下载直链。")
                    video = adapter.download_media(work, tmp, prefer_clear_720p=visual, **legacy_kw)
            else:
                fresh = dict(cancel_event=event, urls_fetched_at=row["urls_fetched_at"],
                             needs_url_refresh=row["needs_url_refresh"] or not (work.video_url or work.video_urls or work.image_urls))
                if work.work_type == "image":
                    images = adapter.download_images(work, tmp, **fresh)
                else:
                    video = adapter.download_media(work, tmp, prefer_clear_720p=visual, **fresh)
        if not video and not images and not work.subtitles:
            raise ValueError(f"MEDIA_UNAVAILABLE: 作品 {work.item_id} 未获取到可用媒体。")
        token.check()
        init_proc_stage = "visual_extract" if (images and not video) else ("asr_transcribe" if (video and not work.subtitles) else "media_process")
        self._set_item_stage(token, row, init_proc_stage)

        proc_kwargs = dict(
            raw_dir=base / "raw", keyframes_dir=base / "keyframes" / work.item_id,
            images_dir=base / "images" / work.item_id, media_archive_dir=archive, tmp_dir=tmp, staged_dir=stage,
            media_staged_dir=media_stage,
            video_path=video, image_paths=images, cancel_event=event, visual_demo=visual, retain_raw_media=retain,
            app_dir=self.paths.app_dir, model_cache_dir=self._effective_model_cache_dir(opts),
            proc_manager=self.proc_manager,
            **{k: opts[k] for k in ("min_free_disk_gb", "asr_language", "whisper_model", "device_mode",
                                    "model_mirror", "max_keyframes", "sample_fps") if k in opts},
        )
        try:
            sig_params = inspect.signature(proc_fn).parameters
            accepts_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig_params.values())
            if "progress_cb" in sig_params or accepts_kw:
                proc_kwargs["progress_cb"] = _stage_progress_cb
            if ("require_video_on_visual_only" in sig_params or accepts_kw) and audio_only_used:
                proc_kwargs["require_video_on_visual_only"] = True
        except (TypeError, ValueError):
            pass
        try:
            result = proc_fn(work, **proc_kwargs)
        except VisualOnlyNeedsVideoError:
            if not audio_only_used or not hasattr(adapter, "download_media"):
                raise
            # Pure-audio clip had no speech: upgrade to full video stream so visual_only delivers keyframes & archive.
            self._set_item_stage(token, row, "media_download")
            video_full = _call_compatible(
                adapter.download_media,
                work.canonical_url,
                tmp,
                item_id=work.item_id,
                audio_only=False,
                cancel_event=event,
            )
            token.check()
            self._set_item_stage(token, row, "visual_extract")
            proc_kwargs["video_path"] = video_full
            proc_kwargs["require_video_on_visual_only"] = False
            result = proc_fn(work, **proc_kwargs)
        fields = dict(content_type=result.content_type, subtitle_source=result.subtitle_source,
                      vad_speech_ratio=result.vad_speech_ratio, transcript_chars=result.transcript_chars,
                      ocr_chars=result.ocr_chars, keyframe_count=len(result.keyframes),
                      media_retained=bool(result.media_archived_path))
        entries = write_raw_markdown_and_index(corpus_library_dir=self.library, work=work,
            markdown_body=result.markdown_body, staged_dir=stage, journal_id=jid, **fields)
        delivery_mode = getattr(result, "delivery_mode", "") or (
            "media_retained" if result.media_archived_path else
            "subtitle_direct" if result.subtitle_source == "subtitle_direct" else "whisper_text_only"
        )
        artifacts = list(getattr(result, "artifacts", []) or [])
        fields.update(output_md_path=Path(entries[0]["target_path"]).relative_to(self.library).as_posix(),
                      delivery_mode=delivery_mode, ocr_status=getattr(result, "ocr_status", "not_needed"),
                      attempt_count=row["attempt_count"], last_attempt_at=_now())
        for entry in artifacts:
            if entry["kind"] == "media_archive":
                fields["media_archive_rel_path"] = Path(entry["target_path"]).relative_to(archive).as_posix()
        return dict(work=work, work_fields=fields, artifacts=entries + artifacts, journal_id=jid)

    def run_job(self, job_id, processor=None, *, fetch_page=None):
        with self._slot_lock:
            return self._run_job_locked(job_id, processor=processor, fetch_page=fetch_page)

    def _run_job_locked(self, job_id, processor=None, *, fetch_page=None):
        db = self.db
        with self._lock:
            job = db.get_job(job_id)
            if job["status"] not in ("queued", "discovering", "running"):
                raise JobConflictError(job["status"])
            token = JobRunToken(job_id, job["execution_gen"])
            kind = job["job_kind"] if job["job_kind"] in ("single_capture", "redownload_media") else "capture_job"
            init_stage = "running" if job["discovery_complete"] else "discovering"
            if not self.registry.try_register(job_id, kind, job["domain"], token.cancel_event, threading.current_thread(), token=token, stage=init_stage):
                raise JobConflictError("ACTIVE_JOB_CONFLICT")
            self._tokens[job_id] = token
        try:
            if job["status"] == "queued":
                with db.transaction() as con:
                    token.check()
                    job = _transition(db, con, token, "running" if job["discovery_complete"] else "discovering",
                                      started_at=_now())
            if not job["discovery_complete"]:
                if fetch_page is None:
                    if self.adapters is None:
                        raise ValueError("未完成发现，缺少 fetch_page")
                    def fetch_page(index, token):
                        return self._adapter_page(job, index, token)
                self.discover_pages(token, fetch_page)
            if job["status"] == "discovering":
                with db.transaction() as con:
                    token.check()
                    if not json.loads(job["options_json"]).get("auto_consume", True):
                        return _transition(db, con, token, "pending_selection")
                    job = _transition(db, con, token, "running")
            self._consume(token, job, processor)
            return self._finish(token)
        except (InterruptedError, StaleExecutionGenError):
            with self._lock:
                current = db.get_job(job_id)
                if current["execution_gen"] != token.execution_gen:
                    return current
                if token.pause_requested and not token.cancel_requested:
                    with db.transaction() as con:
                        for row in db.list_items_in_tx(con, job_id):
                            if row["status"] == "running":
                                _item(db, con, token, row, "pending")
                        return _transition(db, con, token, "paused_user")
                return self.cancel(job_id)
        except Exception as exc:
            error = classify_error(exc, job["platform"])
            _logger.exception(
                "发现阶段异常 job=%s platform=%s class=%s code=%s",
                job_id,
                job.get("platform"),
                error.error_class.value,
                error.error_code,
            )
            with db.transaction() as con:
                cur_job = db.get_job_in_tx(con, job_id)
                if cur_job["status"] != "discovering":
                    raise
                scrubbed_summary = scrub_sensitive_text(str(exc))[:500]
                if error.error_class == ErrorClass.ITEM_RETRYABLE:
                    if cur_job["target_kind"] == "single" and not db.list_items_in_tx(con, job_id):
                        adapter = (self.adapters or {}).get(cur_job["platform"])
                        item_id = ""
                        canonical_url = cur_job["target_url"]
                        if adapter is not None and hasattr(adapter, "parse_target"):
                            try:
                                parsed = adapter.parse_target(cur_job["target_url"])
                                item_id = parsed.item_id
                                canonical_url = parsed.canonical_url or canonical_url
                            except Exception:
                                pass
                        if item_id:
                            work = metadata({
                                "platform": cur_job["platform"],
                                "domain": cur_job["domain"],
                                "harvest_scope": "single",
                                "creator_slug": "_singles",
                                "item_id": item_id,
                                "canonical_url": canonical_url,
                                "work_type": "video",
                                "title": "",
                            })
                            db.create_item_in_tx(
                                con, job_id, token.execution_gen, seq_index=1,
                                **item_fields(work),
                                status="failed_retryable",
                                last_stage="discovering",
                                error_class=error.error_class.value,
                                error_code=error.error_code,
                                error_message=scrubbed_summary,
                            )
                    state = "completed_with_issues" if cur_job["target_kind"] == "single" else "interrupted"
                else:
                    state = {ErrorClass.AUTH_OR_VERIFICATION_REQUIRED: "paused_auth",
                             ErrorClass.TRANSIENT_RETRYABLE: "interrupted"}.get(error.error_class, "failed_fatal")
                return _transition(db, con, token, state, error_class=error.error_class.value,
                    error_code=error.error_code, error_summary=scrubbed_summary)
        finally:
            with self._lock:
                self._tokens.pop(job_id, None)
                self.registry.unregister(job_id)
