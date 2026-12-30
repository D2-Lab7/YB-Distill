"""采集任务状态机、可恢复发现与串行消费。"""
from __future__ import annotations

import json
import threading
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from ..db import ClientRequestConflictError, StaleExecutionGenError
from ..security import assert_no_reparse_point, scrub_sensitive_text, validate_safe_slug
from .error_classifier import classify_error, ErrorClass
from .recovery import (commit_payload, encode, item_fields, metadata,
                       publish_artifacts_with_journal, uid_of)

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
                       "distill_single", "distill_batched", "distill_fusion"))

    def __init__(self):
        self.active_work_registry_lock = threading.Lock()
        self._ops = {}
        self._accepting_new_work = True

    def try_register(self, op_id, op_kind, domain, cancel_event, thread_ref=None, *, token=None):
        if op_kind not in self.kinds:
            raise ValueError(op_kind)
        with self.active_work_registry_lock:
            if not self._accepting_new_work or op_id in self._ops:
                return False
            self._ops[op_id] = (op_kind, domain, cancel_event, thread_ref, token)
            return True

    def unregister(self, op_id):
        with self.active_work_registry_lock:
            return self._ops.pop(op_id, None) is not None

    def cancel_all(self):
        with self.active_work_registry_lock:
            for _, _, event, _, token in self._ops.values():
                if token:
                    token.cancel_requested = True
                event.set()
            return len(self._ops)

    def _snapshot(self):
        return [dict(op_id=k, op_kind=v[0], domain=v[1], cancelling=v[2].is_set())
                for k, v in self._ops.items()]

    def snapshot(self):
        with self.active_work_registry_lock:
            return self._snapshot()

    def has_active_work(self):
        return bool(self.snapshot())

    def try_begin_shutdown_if_idle(self):
        with self.active_work_registry_lock:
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
                 _publish_fault_hook=None, backoff=(1, 2)):
        self.db = db
        self.paths = paths
        self.adapters = adapters
        self.library = Path(corpus_library_dir or paths.default_corpus_library_dir) if (
            corpus_library_dir or paths) else None
        self.registry = registry or ActiveWorkRegistry()
        self._publish_fault_hook = _publish_fault_hook
        self._lock = threading.RLock()
        self._tokens = {}
        self.backoff = backoff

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
        return self._stop(job_id, True, archive)

    def resume(self, job_id):
        with self._lock, self.db.transaction() as con:
            job = self.db.get_job_in_tx(con, job_id)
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
                                             "target_url", "options_json")}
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

        def scan(index, probe=False):
            token.check()
            try:
                page = fetch_page(index, token)
            except Exception as exc:
                if getattr(exc, "partial_works", None):
                    cursor.update(getattr(exc, "cursor", {}))
                    self.insert_discovery_page(token, exc.partial_works, cursor)
                raise
            rows, ids, hit = [], [], False
            for work in page.works:
                key = item_fields(work)["work_uid"]
                hit |= key in known
                ids.append(work.item_id)
                old = self.db.get_by_uid(key) if key in known else None
                stop = tracker.observe(work, already_completed=bool(old and old["status"] == "completed"))
                if work.item_id in tracker.eligible_ids:
                    rows.append(work)
                if stop and not probe:
                    break
            done = page.discovery_complete or (tracker.stopped_early and not probe)
            reason = tracker.stop_reason or page.stop_reason
            if not probe or done:
                cursor.update(next_page_index=index + 1, boundary_anchor_ids=ids[-5:])
            cursor["tracker"] = tracker.to_state_dict()
            self.insert_discovery_page(token, rows, cursor, complete=done, stop_reason=reason,
                                       rejected_count=len(ids) - len(rows) + page.extra.get("rejected_count", 0))
            if not done and not ids and not reason.startswith("incomplete_"):
                raise RuntimeError("发现页没有进展")
            if probe and not done and tracker.stopped_early:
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

    def _existing(self, row):
        from ..library.reader import validate_markdown_identity

        if self.library is None:
            raise ValueError("缺少语料库根目录")
        for key in ("platform", "domain", "creator_slug", "item_id"):
            if validate_safe_slug(row[key]) != row[key]:
                raise ValueError("WORK_UID_MISMATCH")
        domain = self.library / row["domain"]
        assert_no_reparse_point(domain, self.library)
        if not domain.is_dir() or domain.parent != self.library:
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

    def _fail(self, token, row, exc, result):
        category = result.error_class
        status, work_status, stop = {
            ErrorClass.PERMANENT_UNAVAILABLE: ("skipped_permanent", "skipped_permanent", None),
            ErrorClass.AUTH_OR_VERIFICATION_REQUIRED: ("paused_auth", "waiting_verification", "paused_auth"),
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
            if status == "failed_retryable":
                streak = job["consecutive_transient_failures"] + 1
                self.db.update_job_in_tx(con, token.job_id, token.execution_gen, consecutive_transient_failures=streak)
                if streak >= job["max_consecutive_failures"] and job["pending_count"]:
                    stop = "paused_circuit_breaker"
            if stop:
                _transition(self.db, con, token, stop, error_code=result.error_code,
                            error_class=category.value, error_summary=details["error_message"])
            return bool(stop)

    def _consume(self, token, job, processor):
        force = (json.loads(job["options_json"]).get("force_full_rescan") or
                 job["job_kind"] in ("redownload_media", "retry_failed_pool"))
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
            for attempt in range(min(3, row["max_attempts"])):
                token.check()
                row = self.db.update_item(token.job_id, token.execution_gen, uid,
                                          attempt_count=row["attempt_count"] + 1)
                try:
                    if self._existing(row) and not force:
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
                        output.setdefault("work", metadata(row))
                        output["execution_gen"] = token.execution_gen
                        self._existing(row)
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
                    if result.error_class == ErrorClass.TRANSIENT_RETRYABLE and attempt + 1 < min(3, row["max_attempts"]):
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
            event_key = "stop_event" if hasattr(adapter, "download_images") else "cancel_event"
            work = adapter.resolve_single(url, **args, **{event_key: token.cancel_event})
            if not work.item_id or work.platform != job["platform"]:
                raise ValueError("WORK_UID_MISMATCH")
            work.harvest_scope = "single"
            return DiscoveryResult([work])
        if hasattr(adapter, "discover_page"):
            return adapter.discover_page(url, **args, page_index=index, page_size=opts.get("page_size", 50),
                                         cancel_event=token.cancel_event)
        # 无独立分页能力的平台从头复扫，由数据库去重。
        return adapter.discover_works(url, **args, tracker=IncrementalStopTracker(force_full_rescan=True),
                                      is_completed_fn=lambda _: False, stop_event=token.cancel_event)

    def _process_adapter(self, row, token, job, stack):
        from ..adapters.base import VerificationRequiredError, _normalize_subtitle_fetch_result
        from ..library.reader import write_raw_markdown_and_index
        from ..media.router import process_work_four_tracks

        adapter = self.adapters[row["platform"]]
        work = metadata(row)
        opts = json.loads(job["options_json"])
        retain = job["job_kind"] == "redownload_media" or bool(opts.get("retain_raw_media"))
        visual = bool(opts.get("visual_demo"))
        base = self.library / work.domain / ("_singles" if work.harvest_scope == "single" else work.creator_slug)
        jid = uuid4().hex
        stage = Path(stack.enter_context(tempfile.TemporaryDirectory(
            dir=self.library / work.domain, prefix=f".staged.{jid}.")))
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=self.paths.tmp_dir, prefix="harvest_")))
        event = token.cancel_event
        video, images = None, []
        if hasattr(adapter, "fetch_subtitles_via_ytdlp"):
            if not work.subtitles and not retain:
                from ..adapters.youtube.adapter import _call_compatible
                result = _normalize_subtitle_fetch_result(_call_compatible(
                    adapter.fetch_subtitles_via_ytdlp, work.canonical_url, tmp, cancel_event=event))
                if result.status == "auth_required":
                    raise VerificationRequiredError(result.error_code)
                if result.status not in ("ok", "no_tracks"):
                    raise RuntimeError(result.error_code)
                work.subtitles = result.segments
            if not work.subtitles or retain or visual:
                video = adapter.download_media(work.canonical_url, tmp, item_id=work.item_id, cancel_event=event)
        else:
            fresh = dict(cancel_event=event, urls_fetched_at=row["urls_fetched_at"],
                         needs_url_refresh=row["needs_url_refresh"] or not (work.video_url or work.video_urls or work.image_urls))
            if work.work_type == "image":
                images = adapter.download_images(work, tmp, **fresh)
            else:
                video = adapter.download_media(work, tmp, prefer_clear_720p=visual, **fresh)
        token.check()
        archive = self.paths.media_archive_dir
        result = process_work_four_tracks(work, raw_dir=base / "raw", keyframes_dir=base / "keyframes" / work.item_id,
            images_dir=base / "images" / work.item_id, media_archive_dir=archive, tmp_dir=tmp, staged_dir=stage,
            video_path=video, image_paths=images, cancel_event=event, visual_demo=visual, retain_raw_media=retain,
            app_dir=self.paths.app_dir, model_cache_dir=self.paths.model_cache_dir,
            **{k: opts[k] for k in ("min_free_disk_gb", "asr_language", "whisper_model", "device_mode",
                                    "model_mirror", "max_keyframes", "sample_fps") if k in opts})
        fields = dict(content_type=result.content_type, subtitle_source=result.subtitle_source,
                      vad_speech_ratio=result.vad_speech_ratio, transcript_chars=result.transcript_chars,
                      ocr_chars=result.ocr_chars, keyframe_count=len(result.keyframes),
                      media_retained=bool(result.media_archived_path))
        entries = write_raw_markdown_and_index(corpus_library_dir=self.library, work=work,
            markdown_body=result.markdown_body, staged_dir=stage, journal_id=jid, **fields)
        fields.update(output_md_path=Path(entries[0]["target_path"]).relative_to(self.library).as_posix(),
                      delivery_mode=result.delivery_mode, ocr_status=result.ocr_status,
                      attempt_count=row["attempt_count"], last_attempt_at=_now())
        for entry in result.artifacts:
            if entry["kind"] == "media_archive":
                fields["media_archive_rel_path"] = entry["target_path"].relative_to(archive).as_posix()
        return dict(work=work, work_fields=fields, artifacts=entries + result.artifacts, journal_id=jid)

    def run_job(self, job_id, processor=None, *, fetch_page=None):
        db = self.db
        with self._lock:
            job = db.get_job(job_id)
            if job["status"] not in ("queued", "discovering", "running"):
                raise JobConflictError(job["status"])
            token = JobRunToken(job_id, job["execution_gen"])
            kind = job["job_kind"] if job["job_kind"] in ("single_capture", "redownload_media") else "capture_job"
            if not self.registry.try_register(job_id, kind, job["domain"], token.cancel_event, threading.current_thread(), token=token):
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
            with db.transaction() as con:
                if db.get_job_in_tx(con, job_id)["status"] != "discovering":
                    raise
                state = {ErrorClass.AUTH_OR_VERIFICATION_REQUIRED: "paused_auth",
                         ErrorClass.TRANSIENT_RETRYABLE: "interrupted"}.get(error.error_class, "failed_fatal")
                return _transition(db, con, token, state, error_class=error.error_class.value,
                    error_code=error.error_code, error_summary=scrub_sensitive_text(str(exc))[:500])
        finally:
            with self._lock:
                self._tokens.pop(job_id, None)
                self.registry.unregister(job_id)
