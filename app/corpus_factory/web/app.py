"""FastAPI local backend (127.0.0.1 only) with same-origin guard, task stop, settings, and library APIs."""

from __future__ import annotations

import copy
import inspect
import logging
import sqlite3
from contextvars import ContextVar
from uuid import uuid4
import json as _json
import mimetypes
import os
import re
import subprocess
import sys
import threading
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from corpus_factory import APP_ID, __version__
from corpus_factory.adapters import IncrementalStopTracker, build_adapter_registry, detect_platform_adapter
from corpus_factory.adapters.douyin import VerificationRequiredError, build_fallback_stream_groups
from corpus_factory.config import ConfigStore, _merge_secret_update, is_masked_placeholder
from corpus_factory.db import (StateDB, make_work_uid, ClientRequestConflictError,
                               DatabaseRecoveryRequiredError, StaleExecutionGenError)
from corpus_factory.adapters.base import _normalize_subtitle_fetch_result
from corpus_factory.engine.error_classifier import YouTubeAuthStateStore, classify_error
from corpus_factory.engine.job_engine import (ActiveWorkRegistry, CaptureJobEngine, JobConflictError,
                                             JobRunToken, ITEM_ALLOWED_TRANSITIONS)
from corpus_factory.engine.recovery import run_startup_recovery
from corpus_factory.security import SessionTokenManager
from corpus_factory.distill import (
    BUILTIN_LENSES,
    CostLimitExceededError,
    MissingIncrementalLogError,
    OpenAICompatibleProvider,
    OutputTruncatedError,
    VisualModelRequiredError,
    build_custom_lens_markdown,
    distill_creator_batched_mode_a,
    distill_single_work_mode_a,
    generate_mode_b_prompt,
    get_lens_for_domain,
    list_builtin_lenses,
    list_single_perspectives,
    render_custom_topic_skeleton,
    run_incremental_fusion_mode_a,
    scan_domain_sync_status,
)
from corpus_factory.distill.core_sop import (
    is_item_ready,
    mark_derived_stale_for_item,
    parse_card_frontmatter,
    plan_creator_batches,
)
from corpus_factory.distill.mode_a import _compute_run_fingerprint
from corpus_factory.hardware import invalidate_hardware_cache, probe_compute_environment
from corpus_factory.library import (
    build_library_tree,
    compute_agent_pack_stats,
    export_agent_knowledge_pack,
    export_markdown_to_docx_bytes,
    read_library_document,
    write_raw_markdown_and_index,
)
from corpus_factory.library.reader import (
    remove_index_csv_row,
    rewrite_markdown_frontmatter_domain,
    upsert_index_csv_row,
    validate_markdown_frontmatter,
)
from corpus_factory.media import KeyframeRecord, process_work_four_tracks
from corpus_factory.media.ffmpeg_tools import MediaDecodeError, probe_media_info
from corpus_factory.media.whisper_engine import apply_hf_mirror_endpoint
from corpus_factory.models import WorkMetadata
from corpus_factory.paths import RuntimePaths, apply_cache_env, build_runtime_paths
from corpus_factory.proc_guard import DiskSpaceLowError, ProcessTreeManager, check_all_target_volumes, check_disk_free_space
from corpus_factory.security import (
    OriginBlockedError,
    PathTraversalError,
    export_diagnostics_zip,
    resolve_safe_subpath,
    validate_safe_slug,
    validate_same_origin,
)
from corpus_factory.task_scheduler import (
    SuspendedTaskStore,
    deserialize_work_metadata,
    serialize_work_metadata,
)
import yaml

STATIC_DIR = Path(__file__).resolve().parents[2] / "static"


def _record_truncation_cost(
    checkpoints_dir: Path,
    *,
    kind: str,
    domain: str,
    exc: OutputTruncatedError,
    ref_id: str = "",
) -> float:
    """Persist billed cost from any truncated LLM call to an append-only sanitized JSONL ledger."""
    cost_val = round(float(getattr(exc, "actual_cost_usd", 0.0) or 0.0), 6)
    incurred = bool(getattr(exc, "incurred", False))
    if incurred and cost_val > 0:
        try:
            checkpoints_dir.mkdir(parents=True, exist_ok=True)
            ledger_path = checkpoints_dir / "truncation_cost_ledger.jsonl"
            rec = {
                "timestamp": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
                "kind": kind,
                "domain": domain,
                "ref_id": ref_id,
                "finish_reason": str(getattr(exc, "finish_reason", "") or ""),
                "actual_cost_usd": cost_val,
                "incurred": True,
            }
            with ledger_path.open("a", encoding="utf-8") as fh:
                fh.write(_json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception as log_exc:
            print(f"[WARN] Failed to persist truncation cost ledger: {log_exc}", file=sys.stderr)
    return cost_val


class TaskRuntimeState:
    _TERMINAL_STATES = frozenset({"idle", "stopped", "error", "waiting_verification"})

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.status = "idle"  # idle | running | waiting_verification | stopped | error
        self.message = "就绪"
        self.last_stop_result: dict[str, Any] = {}
        self.task_id = ""
        self.generation = 0
        self.task_kind = ""
        self.stage = ""
        self.current = 0
        self.total = 0
        self.sub_current = 0
        self.sub_total = 0
        self.active_batch = 0
        self.detail = ""
        self.model_id = ""
        self.cost_usd = 0.0
        self.whisper_downloading = False

    def begin_task(self, task_kind: str, stage: str, message: str, *, current: int = 0, total: int = 0) -> tuple[str, int]:
        import uuid as _uuid

        with self._lock:
            self.generation += 1
            self.task_id = f"{task_kind}_{_uuid.uuid4().hex[:8]}"
            self.status = "running"
            self.task_kind = task_kind
            self.stage = stage
            self.message = message
            self.current = int(current)
            self.total = int(total)
            self.sub_current = 0
            self.sub_total = 0
            self.active_batch = 0
            self.detail = ""
            self.model_id = ""
            self.cost_usd = 0.0
            self.whisper_downloading = False
            return self.task_id, self.generation

    def set(self, status: str, message: str, **extra: Any) -> None:
        with self._lock:
            if status in self._TERMINAL_STATES:
                self.generation += 1
                self.whisper_downloading = False
                if status == "idle":
                    self.task_kind = ""
                    self.stage = ""
                    self.current = 0
                    self.total = 0
                    self.sub_current = 0
                    self.sub_total = 0
                    self.active_batch = 0
                    self.detail = ""
                    self.model_id = ""
            self.status = status
            self.message = message
            for k, v in extra.items():
                if hasattr(self, k):
                    setattr(self, k, v)

    def set_progress(
        self,
        *,
        task_kind: str,
        stage: str,
        message: str,
        current: int = 0,
        total: int = 0,
        sub_current: int = 0,
        sub_total: int = 0,
        active_batch: int = 0,
        detail: str = "",
        model_id: str = "",
        cost_usd: float = 0.0,
        whisper_downloading: bool = False,
        status: str = "running",
        task_id: str | None = None,
        generation: int | None = None,
    ) -> bool:
        with self._lock:
            if generation is not None and (generation != self.generation or self.status != "running"):
                return False
            if task_id is not None and task_id != self.task_id:
                return False
            if generation is None and self.status in ("stopped", "error", "waiting_verification"):
                return False
            self.status = status
            self.message = message
            self.task_kind = task_kind
            self.stage = stage
            self.current = int(current)
            self.total = int(total)
            self.sub_current = int(sub_current)
            self.sub_total = int(sub_total)
            self.active_batch = int(active_batch)
            self.detail = str(detail or "")
            self.model_id = str(model_id or "")
            self.cost_usd = float(cost_usd or 0.0)
            self.whisper_downloading = bool(whisper_downloading)
            return True

    def set_if_not_running(self, status: str, message: str) -> bool:
        with self._lock:
            if self.status == "running":
                return False
            self.status = status
            self.message = message
            if status != "running":
                self.whisper_downloading = False
            return True

    def finish_task(self, task_id: str, generation: int, status: str, message: str) -> bool:
        with self._lock:
            if generation != self.generation or task_id != self.task_id:
                return False
            self.generation += 1
            self.status = status
            self.message = message
            self.whisper_downloading = False
            if status == "idle":
                self.task_kind = ""
                self.stage = ""
                self.current = 0
                self.total = 0
                self.sub_current = 0
                self.sub_total = 0
                self.active_batch = 0
                self.detail = ""
                self.model_id = ""
            return True

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "status": self.status,
                "message": self.message,
                "last_stop_result": self.last_stop_result,
                "task_id": self.task_id,
                "generation": self.generation,
                "task_kind": self.task_kind,
                "stage": self.stage,
                "current": self.current,
                "total": self.total,
                "sub_current": self.sub_current,
                "sub_total": self.sub_total,
                "active_batch": self.active_batch,
                "detail": self.detail,
                "model_id": self.model_id,
                "cost_usd": round(self.cost_usd, 6),
                "whisper_downloading": self.whisper_downloading,
            }


def _call_compatible(fn, *args, cancel_event, **kwargs):
    """支持旧适配器扩展，同时保证取消后的迟到结果不会继续流转。"""
    if cancel_event.is_set():
        raise InterruptedError("已取消")
    params = inspect.signature(fn).parameters
    if "cancel_event" in params or any(p.kind == p.VAR_KEYWORD for p in params.values()):
        kwargs["cancel_event"] = cancel_event
    result = fn(*args, **kwargs)
    if cancel_event.is_set():
        raise InterruptedError("已取消")
    return result


class _WebRegistry(ActiveWorkRegistry):
    def try_register(self, op_id, op_kind, domain, cancel_event, thread_ref=None, *, token=None):
        # 工作线程接手前已急停时，将取消信号转交引擎签发的专属令牌。
        if not super().try_register(op_id, op_kind, domain, cancel_event, thread_ref, token=token):
            return False
        if token:
            with self.active_work_registry_lock:
                pending = self._ops.get("dispatch:" + op_id)
                if pending and pending[2].is_set():
                    token.cancel_requested = True
                    cancel_event.set()
        return True

    def _snapshot(self):
        return [op for op in super()._snapshot()
                if not (op["op_id"].startswith("dispatch:") and op["op_id"][9:] in self._ops)]

    @property
    def accepting_new_work(self) -> bool:
        with self.active_work_registry_lock:
            return self._accepting_new_work


class _ProviderCompat:
    """旧扩展未声明取消参数时，仍在调用前后检查取消。"""

    def __init__(self, provider):
        self.provider = provider

    def __getattr__(self, name):
        fn = getattr(self.provider, name)
        if name not in ("chat_text", "chat_vision"):
            return fn

        def chat(*args, cancel_event=None, **kwargs):
            if cancel_event is None:
                return fn(*args, **kwargs)
            return _call_compatible(fn, *args, cancel_event=cancel_event, **kwargs)

        return chat


def create_app(
    *,
    runtime_paths: RuntimePaths | None = None,
    redownload_resolver: Any = None,
    douyin_transport: Any = None,
    douyin_http_transport: Any = None,
    llm_provider_factory: Any = None,
    require_session_token: bool = False,
    bound_port: int | None = None,
    desktop_hooks: Any | None = None,
) -> FastAPI:
    paths = runtime_paths or build_runtime_paths()
    paths.ensure_dirs()
    config_store = ConfigStore(paths)
    apply_cache_env(paths, model_cache_dir=config_store.get_model_cache_dir())
    apply_hf_mirror_endpoint(str((config_store.get_internal().get("network") or {}).get("model_mirror") or "hf-mirror"))
    if require_session_token and (bound_port is None or not 1 <= bound_port <= 65535):
        raise ValueError("桌面模式必须提供有效的 bound_port")
    registry = _WebRegistry()
    tokens = SessionTokenManager()
    auth = YouTubeAuthStateStore(paths)
    operation = ContextVar("operation")
    recovery_error = None
    try:
        db = StateDB(paths.state_db_path, recovery_pending_path=paths.recovery_pending_path)
    except (DatabaseRecoveryRequiredError, ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
        if not isinstance(exc, DatabaseRecoveryRequiredError) and not paths.recovery_pending_path.exists():
            raise
        recovery_error = str(exc)
        db = None
    proc_manager = ProcessTreeManager()
    task_state = TaskRuntimeState()
    suspended_store = SuspendedTaskStore(paths.tmp_dir / "suspended_task.json")
    batch_jobs_lock = threading.Lock()
    active_distill_locks: set[str] = set()
    domain_distill_refcount: dict[str, int] = {}
    domain_mutating: set[str] = set()
    work_locks_guard = threading.Lock()
    work_commit_locks: dict[str, threading.Lock] = {}

    def _acquire_domain_distill(domain_slug: str) -> bool:
        with batch_jobs_lock:
            if domain_slug in domain_mutating:
                return False
            domain_distill_refcount[domain_slug] = domain_distill_refcount.get(domain_slug, 0) + 1
            return True

    def _release_domain_distill(domain_slug: str) -> None:
        with batch_jobs_lock:
            cnt = domain_distill_refcount.get(domain_slug, 0) - 1
            if cnt <= 0:
                domain_distill_refcount.pop(domain_slug, None)
            else:
                domain_distill_refcount[domain_slug] = cnt

    def _acquire_domain_mutation(domain_slugs: list[str]) -> bool:
        uniq = sorted({s for s in domain_slugs if s})
        with batch_jobs_lock:
            for s in uniq:
                if s in domain_mutating or domain_distill_refcount.get(s, 0) > 0:
                    return False
            for s in uniq:
                domain_mutating.add(s)
            return True

    def _release_domain_mutation(domain_slugs: list[str]) -> None:
        with batch_jobs_lock:
            for s in domain_slugs:
                domain_mutating.discard(s)

    def _make_media_progress_cb(
        task_kind: str,
        *,
        task_id: str,
        generation: int,
        current: int = 0,
        total: int = 0,
        base_msg: str = "",
    ):
        def _cb(stage: str, info: dict[str, Any]) -> None:
            msg = str(info.get("message") or base_msg or "正在处理...")
            is_dl = stage == "whisper_downloading"
            task_state.set_progress(
                task_kind=task_kind,
                stage=stage,
                message=msg,
                current=current,
                total=total,
                detail="",
                model_id=str(info.get("model_id") or ""),
                whisper_downloading=is_dl,
                task_id=task_id,
                generation=generation,
            )
        return _cb

    def _get_work_lock(work_uid: str) -> threading.Lock:
        with work_locks_guard:
            lk = work_commit_locks.get(work_uid)
            if lk is None:
                lk = threading.Lock()
                work_commit_locks[work_uid] = lk
            return lk

    def _merge_works_preserving_order(prev: list[WorkMetadata], new_items: list[WorkMetadata]) -> list[WorkMetadata]:
        by_id: dict[str, WorkMetadata] = {w.item_id: w for w in prev if w.item_id}
        order: list[str] = [w.item_id for w in prev if w.item_id]
        for nw in new_items:
            if not nw.item_id:
                continue
            if nw.item_id not in by_id:
                order.append(nw.item_id)
            by_id[nw.item_id] = nw
        return [by_id[i] for i in order]

    def _make_provider(cfg: dict[str, Any]) -> OpenAICompatibleProvider:
        if llm_provider_factory is not None:
            return _ProviderCompat(llm_provider_factory(cfg))
        return OpenAICompatibleProvider(cfg)

    def _build_registry() -> dict[str, Any]:
        cfg = config_store.get_internal()
        reg = build_adapter_registry(
            douyin_profile_dir=paths.douyin_profile_dir,
            youtube_cookies_path=paths.youtube_cookies_path,
            youtube_auth_store=auth,
            youtube_proxy=str((cfg.get("network") or {}).get("youtube_proxy") or ""),
            app_dir=paths.app_dir,
            proc_manager=proc_manager,
        )
        dy = reg.get("douyin")
        if dy is not None:
            if douyin_transport is not None:
                dy._transport = douyin_transport
            if douyin_http_transport is not None:
                dy._http_transport = douyin_http_transport
        if redownload_resolver is not None:
            for a in reg.values():
                if hasattr(a, "_resolver"):
                    a._resolver = redownload_resolver
        return reg

    app = FastAPI(title="YB-Distill", version=__version__)
    app.state.paths = paths
    app.state.config_store = config_store
    app.state.db = db
    app.state.proc_manager = proc_manager
    app.state.task_state = task_state
    app.state.suspended_store = suspended_store

    app.state.active_work_registry = registry
    app.state.youtube_auth_store = auth
    app.state.session_token_manager = tokens
    engine_paths = replace(paths, media_archive_dir=config_store.get_media_archive_dir(),
                           model_cache_dir=config_store.get_model_cache_dir())
    engine = CaptureJobEngine(db, engine_paths, registry=registry, adapters=_build_registry(),
                              corpus_library_dir=config_store.get_corpus_library_dir())
    app.state.job_engine = engine
    projection_lock = threading.RLock()

    def _paused_jobs():
        with db.transaction() as con:
            return [dict(row) for row in con.execute(
                "SELECT * FROM capture_jobs WHERE status='paused_auth' AND archived=0 ORDER BY updated_at DESC"
            )]

    def _refresh_projection():
        with projection_lock:
            suspended_store.sync_from_jobs(_paused_jobs(), preserve_legacy=True)

    invalid_startup_context = False
    if db is not None:
        quarantined = set(paths.tmp_dir.glob("suspended_task.corrupt_*.json"))
        suspended_store.prepare_legacy_import()
        try:
            run_startup_recovery(db, engine_paths, corpus_library_dir=engine.library)
            invalid_startup_context = bool(set(paths.tmp_dir.glob("suspended_task.corrupt_*.json")) - quarantined)
            _refresh_projection()
        except DatabaseRecoveryRequiredError as exc:
            recovery_error = str(exc)
    app.state.startup_recovery_report = (
        {"ok": False, "code": "DB_RECOVERY_REQUIRED", "error": recovery_error}
        if recovery_error is not None else {"ok": True, "steps_completed": 4}
    )

    def _error(status, code, message=""):
        return JSONResponse({"ok": False, "code": code, "error": message or code}, status_code=status)

    @app.middleware("http")
    async def same_origin_guard(request: Request, call_next: Any) -> Response:
        path, headers = request.url.path, request.headers
        read = request.method == "GET"
        wake = request.method == "POST" and path in ("/api/desktop/activate", "/api/desktop/shutdown")
        public = read and (path in ("/api/health", "/favicon.ico") or path.startswith("/static/"))
        try:
            if require_session_token and not public:
                for key in ("host", "origin", "referer", "x-yb-session-token", "x-yb-wake-token"):
                    if len(headers.getlist(key)) > 1:
                        raise OriginBlockedError("重复的来源或授权请求头")
            validate_same_origin(
                method=request.method, host_header=headers.get("host", ""),
                origin_header=headers.get("origin", ""), referer_header=headers.get("referer", ""),
                bound_port=bound_port if require_session_token and not public else None,
            )
        except OriginBlockedError as exc:
            return _error(403, "WAKE_TOKEN_INVALID" if wake else "ORIGIN_BLOCKED", str(exc))
        if require_session_token and not public:
            cookie_ok = tokens.validate_session_token(request.cookies.get("yb_session"))
            if read and path == "/_desktop_boot":
                ticket = request.query_params.get("ticket") or request.query_params.get("boot_ticket")
                if not tokens.consume_boot_ticket(ticket):
                    return _error(403, "BOOT_TICKET_INVALID")
                response = RedirectResponse("/", status_code=302, headers={
                    "Cache-Control": "no-store, max-age=0", "Referrer-Policy": "no-referrer"})
                response.set_cookie("yb_session", tokens.session_token, httponly=True, samesite="strict", path="/")
                return response
            if read and path == "/":
                if not cookie_ok:
                    return HTMLResponse('<meta charset="utf-8"><p>正在等待桌面授权，请从桌面程序重新打开。</p>',
                                        headers={"Cache-Control": "no-store"})
            elif wake:
                if not tokens.validate_wake_token(headers.get("x-yb-wake-token")):
                    return _error(403, "WAKE_TOKEN_INVALID")
                name = path.rsplit("/", 1)[1]
                cb = desktop_hooks.get(name) if isinstance(desktop_hooks, dict) else getattr(desktop_hooks, name, None)
                if not callable(cb):
                    return _error(503, "DESKTOP_HOOK_UNAVAILABLE")
                result = cb() if inspect.iscoroutinefunction(cb) else await run_in_threadpool(cb)
                if inspect.isawaitable(result):
                    result = await result
                return JSONResponse(result if isinstance(result, dict) else {"ok": True, "action": name})
            elif not (read and cookie_ok or tokens.validate_session_token(headers.get("x-yb-session-token"))):
                return _error(401, "SESSION_TOKEN_INVALID")
        if path.startswith("/api/") and not public and not wake:
            writing = not read or path.startswith("/api/library/export")
            if db is None or writing and (paths.recovery_pending_path.exists() or
                    app.state.startup_recovery_report.get("code") == "DB_RECOVERY_REQUIRED"):
                return _error(503, "DB_RECOVERY_REQUIRED")
            if writing and not registry.accepting_new_work and path != "/api/tasks/stop":
                return _error(503, "SHUTTING_DOWN")
        response = await call_next(request)
        if path == "/" or path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    def _registered(kind, payload, fn, *args, **kwargs):
        if not isinstance(payload, dict):
            return _error(400, "INVALID_PAYLOAD")
        token = JobRunToken(uuid4().hex, 0)
        domain = payload.get("domain") or "tutorial_skills"
        if kind == "redownload_media":
            try:
                record = db.get_by_item_id(payload.get("work_uid") or args[0])
            except ValueError as exc:
                return _error(409, "IDENTITY_MISMATCH", str(exc))
            if record:
                domain = record["domain"]
        if not registry.try_register(token.job_id, kind, domain, token.cancel_event,
                                     threading.current_thread(), token=token):
            return _error(503, "SHUTTING_DOWN")
        context = operation.set(token)
        try:
            token.check()
            return fn(*args, **kwargs)
        except InterruptedError as exc:
            return _error(499, "CANCELLED", str(exc))
        finally:
            operation.reset(context)
            registry.unregister(token.job_id)

    def _checkpoint(job):
        # 分页及启动由底层执行全量复核。其余检查点在调度边界复核当前代次。
        with db.transaction() as con:
            current = db.get_job_in_tx(con, job["job_id"])
            if current["execution_gen"] != job["execution_gen"]:
                return current
            counts = db.reconcile_counts_in_tx(con, job["job_id"], job["execution_gen"])
            if any(current[k] != value for k, value in counts.items()):
                raise RuntimeError(f"JOB_COUNT_MISMATCH {job['job_id']}")
            return current

    def _dispatch(job):
        jid = job["job_id"]
        kind = job["job_kind"]
        if kind not in ("single_capture", "redownload_media"):
            kind = "capture_job"
        # 接单至工作线程真正注册之间保留占位，覆盖关窗和急停的竞争窗口。
        reservation = "dispatch:" + jid
        event = threading.Event()

        def worker():
            try:
                if event.is_set():
                    result = engine.cancel(jid)
                else:
                    result = engine.run_job(jid)
                _checkpoint(result)
            except Exception:
                logging.exception("采集线程异常退出 job_id=%s", jid)
                with db.transaction() as con:
                    current = db.get_job_in_tx(con, jid)
                    if (current["execution_gen"] == job["execution_gen"] and
                            current["status"] in ("queued", "discovering", "running", "pausing")):
                        # 发布日志未收敛时必须保留 running 行供启动事务补提交。
                        if con.execute("SELECT 1 FROM publish_journal WHERE job_id=? AND phase='publishing'",
                                       (jid,)).fetchone():
                            app.state.startup_recovery_report = {"ok": False, "code": "DB_RECOVERY_REQUIRED"}
                            return
                        con.execute("UPDATE capture_job_items SET status='interrupted', "
                                    "needs_url_refresh=CASE WHEN platform='douyin' THEN 1 ELSE needs_url_refresh END "
                                    "WHERE job_id=? AND status='running'", (jid,))
                        db.update_job_in_tx(con, jid, job["execution_gen"], status="interrupted",
                                            error_code="WORKER_INTERRUPTED")
                        db.reconcile_counts_in_tx(con, jid, job["execution_gen"])
            finally:
                try:
                    _refresh_projection()
                finally:
                    registry.unregister(reservation)

        thread = threading.Thread(target=worker, name=f"capture-{jid}")
        if not registry.try_register(reservation, kind, job["domain"], event, thread):
            engine.cancel(jid)
            return _error(503, "SHUTTING_DOWN")
        try:
            thread.start()
        except RuntimeError:
            registry.unregister(reservation)
            engine.cancel(jid)
            raise
        return JSONResponse({"ok": True, "job": job}, status_code=202)

    def _submit_capture(payload, kind=None, item_id=""):
        if not isinstance(payload, dict):
            return _error(400, "INVALID_CAPTURE")
        try:
            url = str(payload.get("target_url") or payload.get("url") or "").strip()
            if not isinstance(payload.get("options", {}), dict):
                raise ValueError("options")
            options = dict(payload.get("options", {}))
            for key in ("auto_consume", "force_full_rescan", "max_items", "since_date", "page_size",
                        "retain_raw_media", "visual_demo", "threshold", "user_note", "perspective"):
                if key in payload:
                    options[key] = payload[key]
            for key in ("auto_consume", "force_full_rescan", "retain_raw_media", "visual_demo"):
                if key in options and not isinstance(options[key], bool):
                    raise ValueError(key)
            for key in ("max_items", "page_size", "threshold"):
                if key in options and (type(options[key]) is not int or options[key] < 1):
                    raise ValueError(key)
            items = None
            name = str(payload.get("creator_name") or "")
            kind = kind or payload.get("job_kind")
            if kind == "redownload_media":
                record = db.get_by_item_id(payload.get("work_uid") or item_id or payload.get("item_id"))
                if not record:
                    return _error(404, "WORK_NOT_FOUND")
                domain, slug, platform, url = (record[k] for k in ("domain", "creator_slug", "platform", "canonical_url"))
                target = "redownload"
                # 幂等键只绑定作品身份，不绑定重试后会变化的状态、计数或时间。
                items = [{k: record[k] for k in ("platform", "domain", "creator_slug", "harvest_scope",
                                                "item_id", "work_type", "canonical_url", "work_uid")}]
            else:
                domain = validate_safe_slug(payload.get("domain", "tutorial_skills"))
                adapter = detect_platform_adapter(url, engine.adapters)
                parsed = adapter.parse_target(url)
                platform = parsed.platform
                target = parsed.target_kind
                kind = kind or ("single_capture" if target == "single" else "creator_harvest")
                if (not adapter.implemented or payload.get("platform", platform) != platform
                        or payload.get("target_kind", target) != target
                        or kind not in ("creator_harvest", "single_capture")
                        or (target == "single") != (kind == "single_capture")):
                    raise ValueError("目标类型或平台不匹配")
                slug = "_singles" if target == "single" else _derive_safe_creator_slug(
                    payload.get("creator_slug", ""), name, parsed, url)
            request_id = payload.get("client_request_id")
            if request_id is not None and (not isinstance(request_id, str) or not request_id.strip()):
                raise ValueError("client_request_id")
            jid = uuid4().hex
            with batch_jobs_lock:
                if domain in domain_mutating:
                    return _error(409, "ACTIVE_JOB_CONFLICT")
                meta = config_store.get_domain(domain)
                if meta and meta["slug"] == domain and meta.get("is_builtin") and not meta.get("hidden"):
                    (engine.library / domain).mkdir(exist_ok=True)
                job = engine.create_job(job_id=jid, job_kind=kind, target_kind=target, platform=platform,
                                        domain=domain, target_url=url, creator_slug=slug, creator_name=name,
                                        options=options, items=items, client_request_id=request_id)
            if job["job_id"] != jid:
                return JSONResponse({"ok": True, "job": job}, status_code=202)
            proc_manager.reset_stop()
            return _dispatch(job)
        except ClientRequestConflictError:
            return _error(409, "CLIENT_REQUEST_ID_CONFLICT")
        except (TypeError, ValueError, AttributeError, NotImplementedError, sqlite3.IntegrityError) as exc:
            return _error(400, "INVALID_CAPTURE", str(exc))

    @app.post("/api/jobs/capture", status_code=202)
    def create_capture_job(payload: dict[str, Any]):
        return _submit_capture(payload)

    @app.get("/api/jobs")
    def list_capture_jobs(status: str = "", domain: str = "", include_archived: bool = False,
                          limit: int = Query(50, ge=1, le=1000)):
        with db.transaction() as con:
            rows = con.execute("""SELECT * FROM capture_jobs WHERE (? OR archived=0)
                AND (?='' OR status=?) AND (?='' OR domain=?) ORDER BY updated_at DESC, rowid DESC LIMIT ?""",
                (include_archived, status, status, domain, domain, limit))
            return {"ok": True, "jobs": [dict(row) for row in rows]}

    @app.get("/api/jobs/{job_id}")
    def job_details(job_id: str, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=1000),
                    page: int | None = Query(None, ge=1)):
        if page:
            offset = (page - 1) * limit
        with db.transaction() as con:
            job = db.get_job_in_tx(con, job_id)
            if not job:
                return _error(404, "JOB_NOT_FOUND")
            items = [dict(r) for r in con.execute("""SELECT * FROM capture_job_items
                     WHERE job_id=? ORDER BY seq_index LIMIT ? OFFSET ?""", (job_id, limit, offset))]
            kpi = {k + "_count": job[k + "_count"] for k in ITEM_ALLOWED_TRANSITIONS}
            kpi["difference"] = job["total_discovered"] - sum(kpi.values())
            kpi["total_discovered"] = job["total_discovered"]
            return dict(ok=True, job=job, kpi=kpi, items=items, offset=offset, limit=limit, total=job["total_discovered"])

    def _job_action(job_id, action, archive=False, payload=None):
        job = db.get_job(job_id)
        if not job:
            return _error(404, "JOB_NOT_FOUND")
        try:
            if action == "pause":
                result = engine.pause(job_id)
            elif action == "cancel":
                result = engine.cancel(job_id, archive=archive)
            elif action == "archive":
                result = engine.archive_job(job_id)
            elif action == "resume":
                if any(op["op_id"] in (job_id, "dispatch:" + job_id) for op in registry.snapshot()):
                    return _error(409, "ACTIVE_JOB_CONFLICT")
                result = engine.resume(job_id)
            elif action == "retry_failed":
                with batch_jobs_lock:
                    if job["domain"] in domain_mutating:
                        return _error(409, "ACTIVE_JOB_CONFLICT")
                    result = engine.retry_failed(job_id)
            else:
                opts = payload or {}
                resume = opts.get("resume_discovery", False)
                if not isinstance(resume, bool):
                    return _error(400, "INVALID_RESUME_DISCOVERY")
                if job["status"] not in ("failed_fatal", "completed_with_issues"):
                    return _error(409, "JOB_STATE_CONFLICT")
                with batch_jobs_lock:
                    if job["domain"] in domain_mutating:
                        return _error(409, "ACTIVE_JOB_CONFLICT")
                    result = engine.rebuild_remaining(job_id, scope=opts.get("scope", "unfinished_all"),
                                                      resume_discovery=resume)
            if action in ("pause", "resume", "cancel"):
                result = _checkpoint(result)
            if action in ("resume", "retry_failed", "rebuild_remaining"):
                proc_manager.reset_stop()
                _refresh_projection()
                return _dispatch(result)
            _refresh_projection()
            return JSONResponse({"ok": True, "job": result})
        except (JobConflictError, StaleExecutionGenError) as exc:
            return _error(409, "ACTIVE_JOB_CONFLICT" if str(exc) == "ACTIVE_JOB_CONFLICT"
                          else "JOB_STATE_CONFLICT", str(exc))
        except (TypeError, ValueError) as exc:
            return _error(400, "INVALID_JOB_OPTIONS", str(exc))

    @app.post("/api/jobs/{job_id}/pause")
    def pause_job(job_id: str):
        return _job_action(job_id, "pause")

    @app.post("/api/jobs/{job_id}/resume")
    def resume_job(job_id: str):
        return _job_action(job_id, "resume")

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: str, archive: bool = False):
        return _job_action(job_id, "cancel", archive)

    @app.post("/api/jobs/{job_id}/archive")
    def archive_job(job_id: str):
        return _job_action(job_id, "archive")

    @app.post("/api/jobs/{job_id}/retry_failed")
    def retry_failed(job_id: str):
        return _job_action(job_id, "retry_failed")

    @app.post("/api/jobs/{job_id}/rebuild_remaining")
    def rebuild_remaining(job_id: str, payload: dict[str, Any] | None = None):
        return _job_action(job_id, "rebuild_remaining", payload=payload)

    @app.post("/api/items/{work_uid}/retry")
    def retry_item(work_uid: str):
        try:
            with batch_jobs_lock:
                parts = work_uid.split(":")
                if len(parts) != 5:
                    return _error(400, "WORK_UID_MISMATCH")
                if parts[1] in domain_mutating:
                    return _error(409, "ACTIVE_JOB_CONFLICT")
                child = engine.retry_single_item(work_uid)
            proc_manager.reset_stop()
            return _dispatch(child)
        except KeyError:
            return _error(404, "WORK_NOT_FOUND")
        except JobConflictError as exc:
            return _error(409, "ACTIVE_JOB_CONFLICT", str(exc))

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "ok": True,
            "app_id": APP_ID,
            "version": __version__,
            "instance_id": paths.instance_id,
        }

    @app.get("/api/system/status")
    def system_status() -> dict[str, Any]:
        cfg = config_store.get_internal()
        device_mode = str((cfg.get("compute") or {}).get("device_mode") or "auto")
        hw = probe_compute_environment(device_mode)
        arch_dir = config_store.get_media_archive_dir()
        min_gb = float((cfg.get("server") or {}).get("min_free_disk_gb") or 2.0)
        disk_info: dict[str, Any]
        try:
            disk_info = {**check_disk_free_space(arch_dir, min_gb), "low": False}
        except DiskSpaceLowError as exc:
            disk_info = {"free_gb": 0.0, "total_gb": 0.0, "min_free_disk_gb": min_gb, "low": True, "warning": str(exc)}
        return {
            "hardware": hw,
            "disk": disk_info,
            "task": task_state.to_dict(),
            "active_pids": proc_manager.active_pids(),
            "db_summary": db.summary(),
            "network_summary": {
                "douyin_direct_ipv4": bool((cfg.get("network") or {}).get("douyin_direct_ipv4", True)),
                "youtube_proxy_configured": bool((cfg.get("network") or {}).get("youtube_proxy")),
                "llm_proxy_configured": bool((cfg.get("network") or {}).get("llm_proxy")),
                "model_mirror": str((cfg.get("network") or {}).get("model_mirror") or "hf-mirror"),
            },
            "vlm_enabled": _make_provider(cfg).supports_vision(),
            "suspended_task": suspended_store.load(),
        }

    @app.get("/api/system/detect_proxy")
    def detect_system_proxy() -> dict[str, Any]:
        from corpus_factory.network_proxy import detect_windows_system_proxy

        return detect_windows_system_proxy()

    @app.get("/api/auth/douyin/status")
    def douyin_auth_status() -> dict[str, Any]:
        reg = _build_registry()
        dy = reg.get("douyin")
        if dy is None:
            return {
                "platform": "douyin",
                "status": "not_logged_in",
                "logged_in": False,
                "verification_active": False,
                "message": "抖音适配器未启用。",
            }
        res = dy.check_auth()
        verifying = False
        shared = getattr(dy, "_shared", None)
        if shared is not None and hasattr(shared, "state_lock"):
            with shared.state_lock:
                verifying = bool(getattr(shared, "verification_active", False))
        return {
            "platform": "douyin",
            "status": res.status,
            "logged_in": res.status == "logged_in",
            "account_label": res.account_label,
            "verification_active": verifying,
            "message": res.message,
        }

    def _count_domain_docs(domain_slug: str) -> int:
        d_dir = config_store.get_corpus_library_dir() / domain_slug
        if not d_dir.is_dir():
            return 0
        return sum(1 for p in d_dir.rglob("*.md") if p.is_file() and p.name != "_domain_lens.md")

    def _parse_and_validate_netscape_cookies(raw_text: str) -> tuple[int, str]:
        """Validate Netscape cookies.txt strictly matching yt-dlp's YoutubeDLCookieJar rules."""
        import io as _io

        text = (raw_text or "").replace("\r\n", "\n").replace("\r", "\n")
        for line in text.splitlines():
            st = line.strip()
            if not st:
                continue
            if st[0] in '[{"':
                return 0, "检测到 JSON 格式；请导出 Netscape 纯文本格式（制表符分隔 7 列）的 cookies.txt。"
            break

        valid_count = 0
        normalized_lines: list[str] = []
        for idx, raw_line in enumerate(text.splitlines(), start=1):
            line = raw_line
            if line.startswith("#HttpOnly_"):
                check = line[len("#HttpOnly_"):]
            elif line.startswith("#") or not line.strip():
                normalized_lines.append(line)
                continue
            else:
                check = line
            parts = check.split("\t")
            if len(parts) != 7:
                return 0, f"第 {idx} 行格式非法（需要严格制表符分隔的 7 列 Netscape 记录，实际 {len(parts)} 列）。"
            dom, inc_sub, path_val, secure_val, expires_at, name_val, _val = parts
            if not dom.strip() or not name_val.strip():
                return 0, f"第 {idx} 行缺少 domain 或 cookie name 字段。"
            if inc_sub.strip().upper() not in ("TRUE", "FALSE"):
                return 0, f"第 {idx} 行 include_subdomains 字段必须为 TRUE/FALSE。"
            if not path_val.strip().startswith("/"):
                return 0, f"第 {idx} 行 path 字段必须以 / 开头。"
            if secure_val.strip().upper() not in ("TRUE", "FALSE"):
                return 0, f"第 {idx} 行 secure 字段必须为 TRUE/FALSE。"
            if expires_at != expires_at.strip():
                return 0, f"第 {idx} 行 expires 字段不能包含首尾空白字符。"
            if expires_at and not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", expires_at):
                return 0, f"第 {idx} 行 expires 字段非法（必须为空或非负数字时间戳）。"
            valid_count += 1
            normalized_lines.append(line)

        if valid_count <= 0:
            return 0, "未识别到任何有效的 Netscape Cookie 记录。"

        try:
            from yt_dlp.cookies import YoutubeDLCookieJar  # type: ignore

            jar = YoutubeDLCookieJar("cookies.txt")
            text_payload = "\n".join(normalized_lines) + "\n"
            jar.open = lambda _fn, *_a, **_kw: _io.StringIO(text_payload)  # type: ignore[method-assign]
            jar.load(ignore_discard=True, ignore_expires=True)
            if len(jar) <= 0:
                return 0, "yt-dlp 未能解析出任何有效 Cookie 记录。"
            return len(jar), ""
        except ImportError:
            return valid_count, ""
        except Exception:
            return 0, "Netscape Cookie 解析失败，请确认文件为标准 Netscape 7 列制表符文本格式。"

    def _youtube_auth_status_payload() -> dict[str, Any]:
        cfg = config_store.get_internal()
        net = cfg.get("network") or {}
        proxy_raw = str(net.get("youtube_proxy") or "").strip()
        from corpus_factory.config import mask_proxy_url

        health_state = auth.snapshot()
        cp = auth.cookies_path
        has_cookies = False
        cookies_count = 0
        size_bytes = 0
        updated_at = ""
        if cp.is_file():
            try:
                size_bytes = int(cp.stat().st_size)
                if size_bytes > 0:
                    raw_txt = cp.read_text(encoding="utf-8", errors="replace")
                    cookies_count, _err = _parse_and_validate_netscape_cookies(raw_txt)
                    has_cookies = cookies_count > 0
                    if has_cookies:
                        updated_at = datetime.fromtimestamp(cp.stat().st_mtime, tz=timezone.utc).astimezone().isoformat(timespec="seconds")
            except OSError:
                has_cookies = False
        return {
            "platform": "youtube",
            "status": "cookies_loaded" if has_cookies else "direct",
            "cookie_health": health_state["cookie_health"],
            "platform_verification_state": health_state["platform_verification_state"],
            "has_cookies": has_cookies,
            "cookies_count": cookies_count,
            "cookies_size_bytes": size_bytes,
            "updated_at": updated_at,
            "proxy_configured": bool(proxy_raw),
            "proxy_masked": mask_proxy_url(proxy_raw),
        }

    @app.get("/api/auth/youtube/status")
    def youtube_auth_status() -> dict[str, Any]:
        return _youtube_auth_status_payload()

    def _extract_multipart_file_bytes(raw_body: bytes, content_type: str) -> bytes:
        """Stdlib-only single-file multipart parser (avoids requiring python-multipart dependency)."""
        m = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', content_type, re.IGNORECASE)
        if not m:
            return b""
        boundary = (m.group(1) or m.group(2)).encode("latin-1", errors="ignore")
        delim = b"--" + boundary
        for part in raw_body.split(delim):
            if b"Content-Disposition:" not in part and b"content-disposition:" not in part:
                continue
            sep_idx = part.find(b"\r\n\r\n")
            sep_len = 4
            if sep_idx < 0:
                sep_idx = part.find(b"\n\n")
                sep_len = 2
            if sep_idx < 0:
                continue
            headers_blob = part[:sep_idx].decode("latin-1", errors="ignore").lower()
            if 'name="file"' not in headers_blob and "filename=" not in headers_blob:
                continue
            payload = part[sep_idx + sep_len :]
            if payload.endswith(b"\r\n"):
                payload = payload[:-2]
            elif payload.endswith(b"\n"):
                payload = payload[:-1]
            return payload
        return b""

    @app.post("/api/auth/youtube/cookies")
    async def upload_youtube_cookies(request: Request) -> JSONResponse:
        ctype = (request.headers.get("content-type") or "").lower()
        raw_bytes = b""
        if "multipart/form-data" in ctype:
            body_bytes = await request.body()
            if len(body_bytes) > 3 * 1024 * 1024:
                return JSONResponse(status_code=400, content={"error": "cookies.txt 文件过大（上限 2MB）。", "code": "COOKIES_TOO_LARGE"})
            raw_bytes = _extract_multipart_file_bytes(body_bytes, request.headers.get("content-type") or "")
            if not raw_bytes:
                return JSONResponse(status_code=400, content={"error": "请选择有效的 cookies.txt 文件。", "code": "COOKIES_MISSING"})
        else:
            try:
                body = await request.json()
                text_val = str(body.get("content") or "")
                raw_bytes = text_val.encode("utf-8")
            except Exception:
                return JSONResponse(status_code=400, content={"error": "请求格式无效，请上传 cookies.txt 或提交文本内容。", "code": "COOKIES_INVALID"})

        if not raw_bytes:
            return JSONResponse(status_code=400, content={"error": "cookies.txt 内容为空。", "code": "COOKIES_EMPTY"})
        if len(raw_bytes) > 2 * 1024 * 1024:
            return JSONResponse(status_code=400, content={"error": "cookies.txt 文件过大（上限 2MB）。", "code": "COOKIES_TOO_LARGE"})
        if b"\x00" in raw_bytes:
            return JSONResponse(status_code=400, content={"error": "文件包含二进制内容，请确认上传的是 Netscape 格式的纯文本 cookies.txt。", "code": "COOKIES_INVALID"})
        try:
            text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            return JSONResponse(status_code=400, content={"error": "cookies.txt 编码必须为 UTF-8 / ASCII 纯文本。", "code": "COOKIES_INVALID"})

        cnt, err_msg = _parse_and_validate_netscape_cookies(text)
        if cnt <= 0:
            return JSONResponse(
                status_code=400,
                content={"error": err_msg or "未识别到有效的 Netscape Cookie 记录。", "code": "COOKIES_INVALID"},
            )
        auth.upload(text.replace("\r\n", "\n"))
        return JSONResponse({"ok": True, **_youtube_auth_status_payload()})

    @app.delete("/api/auth/youtube/cookies")
    def delete_youtube_cookies() -> JSONResponse:
        auth.delete()
        return JSONResponse({"ok": True, **_youtube_auth_status_payload()})

    @app.post("/api/auth/youtube/test")
    async def test_youtube_connectivity(request: Request) -> JSONResponse:
        import time as _time
        import httpx as _httpx

        incoming_proxy: str | None = None
        raw_body = (await request.body()).strip()
        if raw_body:
            try:
                body = await request.json()
                if isinstance(body, dict) and "proxy_url" in body:
                    incoming_proxy = str(body.get("proxy_url") or "").strip()
            except Exception:
                return JSONResponse(status_code=400, content={"error": "请求体必须为合法 JSON。"})

        stored_proxy = str((config_store.get_internal().get("network") or {}).get("youtube_proxy") or "").strip()
        if incoming_proxy is None or is_masked_placeholder(incoming_proxy):
            eff_proxy = stored_proxy
        else:
            eff_proxy = incoming_proxy

        kwargs: dict[str, Any] = {
            "timeout": _httpx.Timeout(connect=8.0, read=10.0, write=8.0, pool=8.0),
            "trust_env": False,
        }
        if eff_proxy:
            kwargs["proxy"] = eff_proxy

        def _probe() -> dict[str, Any]:
            snapshot = auth.snapshot()
            t0 = _time.perf_counter()
            try:
                with _httpx.Client(**kwargs) as client:
                    resp = client.get("https://www.youtube.com/generate_204")
                ms = int(round((_time.perf_counter() - t0) * 1000))
                code = classify_error(getattr(resp, "text", ""), "youtube").error_code
                if code == "YT_COOKIES_EXPIRED":
                    auth.mark_expired(snapshot)
                elif code == "YT_BOT_OR_LOGIN":
                    auth.mark_bot_verification(snapshot)
                if resp.status_code in (200, 204, 301, 302):
                    return {
                        "ok": True,
                        "code": "OK",
                        "status_code": resp.status_code,
                        "latency_ms": ms,
                        "proxy_used": bool(eff_proxy),
                        "message": f"YouTube 连通正常 ({ms}ms)",
                    }
                return {
                    "ok": False,
                    "code": "HTTP_ERROR",
                    "status_code": resp.status_code,
                    "latency_ms": ms,
                    "proxy_used": bool(eff_proxy),
                    "message": f"YouTube 返回异常状态 (HTTP {resp.status_code})",
                }
            except _httpx.TimeoutException:
                ms = int(round((_time.perf_counter() - t0) * 1000))
                return {
                    "ok": False,
                    "code": "TIMEOUT",
                    "latency_ms": ms,
                    "proxy_used": bool(eff_proxy),
                    "message": "连接 YouTube 超时，请检查代理是否启动或尝试留空代理（TUN 全局模式）。",
                }
            except (_httpx.ProxyError, _httpx.ConnectError):
                ms = int(round((_time.perf_counter() - t0) * 1000))
                return {
                    "ok": False,
                    "code": "CONNECT_ERROR",
                    "latency_ms": ms,
                    "proxy_used": bool(eff_proxy),
                    "message": "无法连接 YouTube 或代理服务器，请点击「一键读取本机代理」后重试。",
                }
            except _httpx.HTTPError:
                ms = int(round((_time.perf_counter() - t0) * 1000))
                return {
                    "ok": False,
                    "code": "CONNECT_ERROR",
                    "latency_ms": ms,
                    "proxy_used": bool(eff_proxy),
                    "message": "网络请求异常，请核对代理地址格式。",
                }

        res = await run_in_threadpool(_probe)
        return JSONResponse(res)

    @app.post("/api/settings/test_llm")
    async def test_llm_connection(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse(status_code=400, content={"error": "请求体必须为合法 JSON。"})
        if not isinstance(body, dict):
            return JSONResponse(status_code=400, content={"error": "请求体必须为 JSON 对象。"})

        target = str(body.get("target") or "llm").strip().lower()
        if target not in ("llm", "vlm"):
            return JSONResponse(status_code=400, content={"error": f"不支持的测试目标：{target}"})

        cfg = config_store.get_internal()
        sec_cfg = cfg.get(target) or {}
        net_cfg = cfg.get("network") or {}

        base_url = str(body["base_url"]).strip() if "base_url" in body and body["base_url"] is not None else str(sec_cfg.get("base_url") or "")
        model = str(body["model"]).strip() if "model" in body and body["model"] is not None else str(sec_cfg.get("model") or "")

        stored_key = str(sec_cfg.get("api_key") or "").strip()
        if "api_key" in body:
            api_key = _merge_secret_update(stored_key, body.get("api_key"), bool(body.get("clear_api_key")))
        else:
            api_key = stored_key

        # H05: Mirror exact _merge_secret_update semantics on llm_api_key (explicit "" clears main key for temp test cfg)
        temp_cfg = copy.deepcopy(cfg)
        temp_cfg.setdefault("llm", {})
        temp_cfg.setdefault("vlm", {})
        temp_cfg.setdefault("network", {})
        if target == "llm":
            temp_cfg["llm"]["base_url"] = base_url
            temp_cfg["llm"]["model"] = model
            temp_cfg["llm"]["api_key"] = api_key
        else:
            llm_stored = str((cfg.get("llm") or {}).get("api_key") or "").strip()
            if "llm_api_key" in body:
                eff_llm_key = _merge_secret_update(
                    llm_stored,
                    body.get("llm_api_key"),
                    bool(body.get("clear_llm_api_key")),
                )
            else:
                eff_llm_key = llm_stored
            temp_cfg["llm"]["api_key"] = eff_llm_key
            if "llm_base_url" in body and body["llm_base_url"] is not None:
                temp_cfg["llm"]["base_url"] = str(body["llm_base_url"]).strip()
            temp_cfg["vlm"]["base_url"] = base_url
            temp_cfg["vlm"]["model"] = model
            temp_cfg["vlm"]["api_key"] = api_key

        stored_proxy = str(net_cfg.get("llm_proxy") or "").strip()
        if "proxy_url" in body:
            proxy_url = _merge_secret_update(stored_proxy, body.get("proxy_url"), bool(body.get("clear_proxy_url")))
        else:
            proxy_url = stored_proxy
        temp_cfg["network"]["llm_proxy"] = proxy_url

        provider = _make_provider(temp_cfg)
        res = await run_in_threadpool(
            lambda: provider.test_connection(
                target=target,
                base_url=base_url,
                model=model,
                api_key=api_key,
                proxy_url=proxy_url,
                allow_cross_host_key_reuse=False,
            )
        )
        return JSONResponse(res)

    @app.get("/api/domains")
    def list_domains_enriched() -> dict[str, Any]:
        counts = db.counts_by_domain()
        out: list[dict[str, Any]] = []
        for d in config_store.list_domains():
            slug = str(d.get("slug") or "")
            out.append(
                {
                    **d,
                    "item_count": int(counts.get(slug, 0)),
                    "doc_count": _count_domain_docs(slug),
                }
            )
        return {"domains": out}

    @app.get("/api/settings")
    def get_settings() -> dict[str, Any]:
        return {
            "settings": config_store.get_public(),
            "lenses": list_builtin_lenses(),
            "perspectives": list_single_perspectives(),
        }

    @app.put("/api/settings")
    async def update_settings(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
            with batch_jobs_lock:
                if isinstance(payload, dict) and "paths" in payload and registry.has_active_work():
                    return _error(409, "ACTIVE_JOB_CONFLICT")
                updated = config_store.update(payload)
                if "paths" in payload:
                    engine.library = config_store.get_corpus_library_dir()
                    engine.paths = replace(paths, media_archive_dir=config_store.get_media_archive_dir(),
                                           model_cache_dir=config_store.get_model_cache_dir())
                if "network" in payload:
                    engine.adapters = _build_registry()
            apply_cache_env(paths, model_cache_dir=config_store.get_model_cache_dir())
            if isinstance(payload, dict):
                if isinstance(payload.get("compute"), dict) and "device_mode" in payload["compute"]:
                    invalidate_hardware_cache()
                if isinstance(payload.get("network"), dict) and "model_mirror" in payload["network"]:
                    apply_hf_mirror_endpoint(str(payload["network"]["model_mirror"]))
            return JSONResponse({"ok": True, "settings": updated})
        except (ValueError, PathTraversalError) as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})

    @app.get("/api/domains/default_rule_skeleton")
    def get_default_rule_skeleton(label: str = "", lang: str = "zh-CN") -> dict[str, Any]:
        eff_lang = "en" if str(lang).strip().lower() == "en" else "zh-CN"
        return {"ok": True, "markdown": render_custom_topic_skeleton(label, ui_lang=eff_lang)}

    @app.post("/api/domains")
    async def create_domain(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
            label = str(payload.get("label") or "").strip()
            label_en = str(payload.get("label_en") or "").strip()
            slug = str(payload.get("slug") or label).strip()
            lens_id = str(payload.get("lens_id") or "general_inbox").strip()
            rule_md = str(payload.get("rule_markdown") or "").strip()
            entry = config_store.add_domain(slug=slug, label=label, label_en=label_en, lens_id=lens_id)
            if rule_md or bool(payload.get("init_skeleton", False)):
                dom_dir = config_store.get_corpus_library_dir() / str(entry["slug"])
                dom_dir.mkdir(parents=True, exist_ok=True)
                ui_lang = str(payload.get("lang") or config_store.get_internal().get("ui_language") or "zh-CN")
                body = rule_md if rule_md else render_custom_topic_skeleton(label, ui_lang="en" if ui_lang == "en" else "zh-CN")
                (dom_dir / "_domain_lens.md").write_text(body.strip() + "\n", encoding="utf-8")
            return JSONResponse({"ok": True, "domain": entry, "domains": config_store.list_domains()})
        except (ValueError, PathTraversalError) as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})

    @app.put("/api/domains/reorder")
    async def reorder_domains(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
            order = payload.get("order") if isinstance(payload, dict) else None
            domains = config_store.reorder_domains(order)
            return JSONResponse({"ok": True, "domains": domains})
        except (ValueError, PathTraversalError) as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})

    @app.patch("/api/domains/{domain_slug}")
    async def update_domain(domain_slug: str, request: Request) -> JSONResponse:
        try:
            safe_slug = validate_safe_slug(domain_slug, field_name="专题")
            payload = await request.json()
            if not isinstance(payload, dict):
                return JSONResponse(status_code=400, content={"error": "请求体必须为 JSON 对象。"})
            updated = config_store.update_domain(
                safe_slug,
                label=payload["label"] if "label" in payload else None,
                label_en=payload["label_en"] if "label_en" in payload else None,
                hidden=payload["hidden"] if "hidden" in payload else None,
            )
            return JSONResponse({"ok": True, "domain": updated, "domains": config_store.list_domains()})
        except KeyError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc)})
        except (ValueError, PathTraversalError) as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})

    @app.delete("/api/domains/{domain_slug}")
    def delete_domain(
        domain_slug: str,
        confirm: bool = Query(False),
        delete_media: bool = Query(False),
    ) -> JSONResponse:
        import shutil as _shutil
        import uuid as _uuid

        try:
            safe_slug = validate_safe_slug(domain_slug, field_name="专题")
        except PathTraversalError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})

        meta = config_store.get_domain(safe_slug)
        if meta is None:
            return JSONResponse(status_code=404, content={"error": f"未找到专题：{safe_slug}"})
        if not _acquire_domain_mutation([safe_slug]):
            return JSONResponse(
                status_code=409,
                content={"error": "该专题正在执行知识蒸馏或其他修改，请等待完成或停止后再删除。", "code": "TOPIC_LOCKED"},
            )

        lib_stage: Path | None = None
        arch_stage: Path | None = None
        staged_moves: list[tuple[Path, Path]] = []
        removed_from_config = False
        committed = False
        prev_domains_backup: list[dict[str, Any]] | None = None
        try:
            if engine.has_active_job_conflict(domain=safe_slug):
                return _error(409, "ACTIVE_JOB_CONFLICT")
            item_count = db.count_by_domain(safe_slug)
            doc_count = _count_domain_docs(safe_slug)
            is_builtin = bool(meta.get("is_builtin"))

            if is_builtin and item_count == 0 and doc_count == 0:
                return JSONResponse(
                    status_code=400,
                    content={"error": "预置空专题建议使用「隐藏」功能收起，而非物理删除。", "code": "BUILTIN_USE_HIDE"},
                )
            if (item_count > 0 or doc_count > 0) and not confirm:
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": f"该专题包含 {item_count} 条采集记录 / {doc_count} 篇笔记，请二次确认后再清理。",
                        "code": "CONFIRM_REQUIRED",
                        "item_count": item_count,
                        "doc_count": doc_count,
                    },
                )

            lib_dir = config_store.get_corpus_library_dir()
            dom_dir = resolve_safe_subpath(lib_dir, safe_slug)
            stage_token = _uuid.uuid4().hex[:10]
            if dom_dir.is_dir():
                lib_stage = lib_dir / f".delete_domain_stage_{stage_token}"
                lib_stage.mkdir(parents=True, exist_ok=True)
                staged_dom = lib_stage / dom_dir.name
                _shutil.move(str(dom_dir), str(staged_dom))
                staged_moves.append((staged_dom, dom_dir))

            if delete_media:
                arch_dir = config_store.get_media_archive_dir()
                for plat_dir in list(arch_dir.iterdir()) if arch_dir.is_dir() else []:
                    if not plat_dir.is_dir() or plat_dir.name.startswith("."):
                        continue
                    cand = plat_dir / safe_slug
                    if cand.is_dir():
                        safe_cand = resolve_safe_subpath(arch_dir, f"{plat_dir.name}/{safe_slug}")
                        if arch_stage is None:
                            arch_stage = arch_dir / f".delete_domain_stage_{stage_token}"
                            arch_stage.mkdir(parents=True, exist_ok=True)
                        staged_arch = arch_stage / f"{plat_dir.name}__{safe_slug}"
                        _shutil.move(str(safe_cand), str(staged_arch))
                        staged_moves.append((staged_arch, safe_cand))

            # Commit config & DB after files are safely staged on the same volume
            prev_domains = config_store.list_domains()
            prev_idx = next((i for i, d in enumerate(prev_domains) if d.get("slug") == safe_slug), None)
            prev_entry = copy.deepcopy(meta)
            res = config_store.remove_domain_entry(safe_slug, hide_if_builtin=True)
            removed_from_config = True
            was_removed_builtin = bool(is_builtin and not bool(res.get("hidden")))
            cleaned_items = db.delete_by_domain(safe_slug)
            committed = True

            # Purge staging directories ONLY after commit in isolated best-effort block (H02)
            cleanup_warnings: list[str] = []
            for st_dir in (lib_stage, arch_stage):
                if st_dir is not None and st_dir.exists():
                    try:
                        _shutil.rmtree(st_dir)
                    except OSError as purge_exc:
                        cleanup_warnings.append(f"{st_dir.name}: {purge_exc}")

            resp_body: dict[str, Any] = {
                "ok": True,
                "hidden": bool(res["hidden"]),
                "domains": res["domains"],
                "cleaned_items": cleaned_items,
                "cleaned_docs": doc_count,
            }
            if cleanup_warnings:
                resp_body["cleanup_warning"] = "; ".join(cleanup_warnings)
            return JSONResponse(resp_body)
        except Exception as exc:
            if committed:
                return JSONResponse({"ok": True, "cleanup_warning": str(exc)})
            rb_errors: list[str] = []
            if removed_from_config:
                try:
                    config_store.restore_domain_entry(
                        prev_entry,
                        index=prev_idx,
                        was_removed_builtin=was_removed_builtin,
                    )
                except Exception as cfg_exc:
                    rb_errors.append(f"配置回滚失败：{cfg_exc}")
            for staged_p, orig_p in reversed(staged_moves):
                if staged_p.exists():
                    try:
                        orig_p.parent.mkdir(parents=True, exist_ok=True)
                        _shutil.move(str(staged_p), str(orig_p))
                    except Exception as mv_exc:
                        rb_errors.append(f"目录恢复失败 {orig_p.name}：{mv_exc}")
            for st_dir in (lib_stage, arch_stage):
                if st_dir is not None and st_dir.exists() and not any(st_dir.iterdir()):
                    try:
                        st_dir.rmdir()
                    except OSError:
                        pass
            if rb_errors:
                return JSONResponse(
                    status_code=500,
                    content={"error": f"删除专题失败且回滚未完全成功：{exc}；{'; '.join(rb_errors)}"},
                )
            if isinstance(exc, ValueError):
                return JSONResponse(status_code=400, content={"error": str(exc)})
            return JSONResponse(status_code=500, content={"error": f"删除专题失败（已回滚恢复）：{exc}"})
        finally:
            _release_domain_mutation([safe_slug])

    @app.get("/api/domains/{domain_slug}/lens")
    def get_domain_lens(domain_slug: str) -> JSONResponse:
        try:
            safe_slug = validate_safe_slug(domain_slug, field_name="专题")
            domain_dir = config_store.get_corpus_library_dir() / safe_slug
            dom_meta = config_store.get_domain(safe_slug) or {}
            lens_id = str(dom_meta.get("lens_id") or "general_inbox")
            lens = get_lens_for_domain(domain_dir, lens_id)
            builtin_lens = BUILTIN_LENSES.get(lens_id)
            custom_path = domain_dir / "_domain_lens.md"
            custom_md = custom_path.read_text(encoding="utf-8") if custom_path.is_file() else ""
            return JSONResponse(
                {
                    "lens": lens.to_dict(),
                    "custom_markdown": custom_md,
                    "has_custom_markdown": bool(custom_md.strip()),
                    "is_builtin": builtin_lens is not None,
                    "default_markdown_zh": builtin_lens.default_markdown_zh if builtin_lens else "",
                    "default_markdown_en": builtin_lens.default_markdown_en if builtin_lens else "",
                }
            )
        except PathTraversalError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})

    @app.put("/api/domains/{domain_slug}/lens")
    async def save_domain_lens(domain_slug: str, request: Request) -> JSONResponse:
        try:
            safe_slug = validate_safe_slug(domain_slug, field_name="专题")
            payload = await request.json()
            intent = str(payload.get("intent") or "").strip()
            markdown = str(payload.get("markdown") or "").strip()
            ui_lang = str(payload.get("ui_lang") or config_store.get_internal().get("ui_language") or "zh-CN")
            domain_dir = config_store.get_corpus_library_dir() / safe_slug
            domain_dir.mkdir(parents=True, exist_ok=True)
            if not markdown:
                dom_meta = config_store.get_domain(safe_slug) or {"label": safe_slug}
                label = str(dom_meta.get("label_en") if ui_lang == "en" and not dom_meta.get("custom_label") else dom_meta.get("label") or safe_slug)
                markdown = build_custom_lens_markdown(intent, domain_label=label, ui_lang=ui_lang)
            lens_path = domain_dir / "_domain_lens.md"
            lens_path.write_text(markdown.strip() + "\n", encoding="utf-8")
            return JSONResponse({"ok": True, "path": str(lens_path), "markdown": markdown.strip() + "\n"})
        except (ValueError, PathTraversalError) as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})

    def _reset_domain_lens_impl(domain_slug: str) -> JSONResponse:
        try:
            safe_slug = validate_safe_slug(domain_slug, field_name="专题")
            dom_meta = config_store.get_domain(safe_slug) or {}
            lens_id = str(dom_meta.get("lens_id") or "")
            builtin_lens = BUILTIN_LENSES.get(lens_id)
            if builtin_lens is None:
                return JSONResponse(status_code=400, content={"error": "仅套用预置规则的专题支持恢复出厂默认规则。"})
            domain_dir = resolve_safe_subpath(config_store.get_corpus_library_dir(), safe_slug)
            custom_path = domain_dir / "_domain_lens.md"
            if custom_path.is_file():
                custom_path.unlink()
            return JSONResponse(
                {
                    "ok": True,
                    "lens": builtin_lens.to_dict(),
                    "custom_markdown": "",
                    "has_custom_markdown": False,
                    "default_markdown_zh": builtin_lens.default_markdown_zh,
                    "default_markdown_en": builtin_lens.default_markdown_en,
                }
            )
        except PathTraversalError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})

    @app.delete("/api/domains/{domain_slug}/lens")
    def reset_domain_lens_delete(domain_slug: str) -> JSONResponse:
        return _reset_domain_lens_impl(domain_slug)

    @app.post("/api/domains/{domain_slug}/lens/reset")
    def reset_domain_lens_post(domain_slug: str) -> JSONResponse:
        return _reset_domain_lens_impl(domain_slug)

    @app.get("/api/tasks/suspended")
    def get_suspended_task() -> dict[str, Any]:
        return {
            "suspended_task": suspended_store.load(),
            "suspended_tasks": suspended_store.list_all(),
        }

    def _clear_suspended_sync(task_id: str = "") -> JSONResponse:
        with projection_lock:
            cleared_count = suspended_store.clear_projection(task_id, paused_jobs=_paused_jobs())
        reg = _build_registry()
        dy = reg.get("douyin")
        if dy is not None and hasattr(dy, "stop_manual_verification"):
            dy.stop_manual_verification(wait_timeout=4.0)
        proc_manager.reset_stop()
        msg = "已放弃挂起任务，状态已恢复就绪。"
        task_state.set_if_not_running("idle", msg)
        return JSONResponse(
            {
                "ok": True,
                "cleared_count": cleared_count,
                "suspended_task": suspended_store.load(),
                "suspended_tasks": suspended_store.list_all(),
                "task": task_state.to_dict(),
                "message": msg,
            }
        )

    async def _extract_optional_task_id(request: Request) -> tuple[str | None, JSONResponse | None]:
        query_tid = str(request.query_params.get("task_id") or "").strip()
        raw_bytes = (await request.body()).strip()
        if not raw_bytes:
            return query_tid, None
        try:
            raw_body = _json.loads(raw_bytes.decode("utf-8"))
        except Exception as exc:
            return None, JSONResponse(status_code=400, content={"error": f"Fail-Loud：请求体必须为合法 JSON：{exc}"})
        if not isinstance(raw_body, dict):
            return None, JSONResponse(status_code=400, content={"error": "Fail-Loud：请求体必须为 JSON 对象。"})
        tid_val = raw_body.get("task_id")
        if tid_val is not None and not isinstance(tid_val, str):
            return None, JSONResponse(status_code=400, content={"error": "Fail-Loud：task_id 必须为字符串。"})
        return str(tid_val or query_tid).strip(), None

    @app.delete("/api/tasks/suspended")
    async def delete_suspended_task(request: Request) -> JSONResponse:
        tid, err_resp = await _extract_optional_task_id(request)
        if err_resp is not None:
            return err_resp
        return await run_in_threadpool(_clear_suspended_sync, tid or "")

    @app.post("/api/tasks/suspended/clear")
    async def clear_suspended_task(request: Request) -> JSONResponse:
        tid, err_resp = await _extract_optional_task_id(request)
        if err_resp is not None:
            return err_resp
        return await run_in_threadpool(_clear_suspended_sync, tid or "")

    @app.post("/api/tasks/stop")
    def stop_tasks() -> JSONResponse:
        registry.cancel_all()
        res = proc_manager.stop_all()
        reg = _build_registry()
        dy = reg.get("douyin")
        if dy is not None and hasattr(dy, "stop_manual_verification"):
            dy.stop_manual_verification(wait_timeout=4.0)
        with projection_lock:
            cleared_sus = suspended_store.clear_projection(paused_jobs=_paused_jobs())
        task_state.last_stop_result = res
        if not res["stopped"] or res.get("watermark_errors"):
            task_state.set(
                "error",
                f"停止任务时遇到异常（残留 PID：{res['lingering_pids']}；进度保存异常：{res.get('watermark_errors')}）",
            )
            return JSONResponse(
                status_code=500,
                content={
                    **res,
                    "suspended_cleared": True,
                    "cleared_suspended_count": cleared_sus,
                    "suspended_tasks": [],
                    "suspended_task": None,
                    "task": task_state.to_dict(),
                },
            )
        wm_note = "采集进度已保存" if res["watermark_saved"] else "当前没有需要刷新的进度"
        task_state.set("stopped", f"已停止当前任务并清理 {res['killed_count']} 个子进程树，{wm_note}。")
        return JSONResponse(
            {
                **res,
                "suspended_cleared": True,
                "cleared_suspended_count": cleared_sus,
                "suspended_tasks": [],
                "suspended_task": None,
                "task": task_state.to_dict(),
            }
        )

    def _validate_suspended_record(suspended: dict[str, Any], reg: dict[str, Any]) -> str | None:
        if not isinstance(suspended, dict):
            return "挂起任务上下文格式非法，已自动清理。请重新发起采集。"
        kind = str(suspended.get("task_kind") or "").strip()
        platform = str(suspended.get("platform") or "").strip().lower()
        payload = suspended.get("payload")
        cursor = suspended.get("cursor") or {}
        suspend_reason = str(suspended.get("suspend_reason") or "")
        stop_reason = str((cursor if isinstance(cursor, dict) else {}).get("stop_reason") or "").strip().lower()

        if stop_reason in ("stopped", "error"):
            return "该挂起记录来自已停止或异常中断的历史任务，已自动清理。"
        if any(tok in suspend_reason for tok in ("任务已被用户停止", "已被用户急停", "扫描异常中断")):
            return "该挂起记录来自已停止或异常中断的历史任务，已自动清理。"
        if kind not in ("creator_harvest", "single_capture", "redownload_media"):
            return f"未知挂起任务类型（{kind or '空'}），已自动清理。"
        if platform not in reg or not reg[platform].implemented:
            return f"挂起任务平台非法（{platform or '空'}），已自动清理。"
        if not isinstance(payload, dict):
            return "挂起任务参数已损坏，已自动清理。"

        suspended_at = str(suspended.get("suspended_at") or "").strip()
        if suspended_at:
            try:
                dt = datetime.fromisoformat(suspended_at.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                age_sec = (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds()
                if age_sec > 7 * 86400:
                    return "挂起任务已超过 7 天过期，已自动清理。请重新发起采集。"
            except Exception:
                return "挂起任务时间戳已损坏，已自动清理。请重新发起采集。"

        if kind in ("creator_harvest", "single_capture"):
            raw_url = str(payload.get("url") or "").strip()
            if not raw_url:
                return "挂起任务缺少目标链接，已自动清理。请重新发起采集。"
            try:
                detect_platform_adapter(raw_url, reg)
            except ValueError:
                return "挂起任务目标链接已无法识别平台，已自动清理。请重新发起采集。"
        elif kind == "redownload_media":
            item_id = str(payload.get("item_id") or "").strip()
            work_uid = str(payload.get("work_uid") or "").strip()
            if not item_id and not work_uid:
                return "挂起补下任务缺少作品标识，已自动清理。"
            rec = db.get_by_uid(work_uid) if work_uid else None
            if rec is None and item_id:
                rec = db.get_by_item_id(item_id)
            if rec is None:
                return "挂起补下任务对应的作品记录已不存在，已自动清理。"
        return None

    def _is_safe_douyin_verify_url(raw_url: str) -> bool:
        try:
            u = urlparse((raw_url or "").strip())
            if u.scheme != "https":
                return False
            host = (u.hostname or "").lower()
            return host == "douyin.com" or host.endswith(".douyin.com") or host == "iesdouyin.com" or host.endswith(".iesdouyin.com")
        except Exception:
            return False

    @app.post("/api/tasks/resume")
    async def resume_tasks(request: Request) -> JSONResponse:
        requested_task_id = ""
        raw_bytes = (await request.body()).strip()
        if raw_bytes:
            try:
                raw_body = _json.loads(raw_bytes.decode("utf-8"))
            except Exception as exc:
                return JSONResponse(status_code=400, content={"error": f"Fail-Loud：恢复请求体必须为合法 JSON：{exc}"})
            if not isinstance(raw_body, dict):
                return JSONResponse(status_code=400, content={"error": "Fail-Loud：恢复请求体必须为 JSON 对象。"})
            tid_val = raw_body.get("task_id")
            if tid_val is not None and not isinstance(tid_val, str):
                return JSONResponse(status_code=400, content={"error": "Fail-Loud：task_id 必须为字符串。"})
            requested_task_id = str(tid_val or "").strip()
        return await run_in_threadpool(_resume_tasks_sync, requested_task_id)

    def _resume_tasks_sync(requested_task_id: str = "") -> JSONResponse:
        nonlocal invalid_startup_context
        # M-R2-06: Acquire resume_lock BEFORE inspecting queue or resetting stop_event!
        if not suspended_store.resume_lock.acquire(blocking=False):
            return JSONResponse(status_code=409, content={"error": "已有挂起任务正在恢复执行，请勿重复点击。"})
        try:
            if suspended_store.has_corrupt_file() or (invalid_startup_context and not suspended_store.list_all()):
                invalid_startup_context = False
                suspended_store.quarantine_corrupt_file()
                proc_manager.reset_stop()
                msg = "挂起任务上下文文件已损坏，已自动清理。请重新发起采集。"
                task_state.set_if_not_running("idle", msg)
                return JSONResponse(
                    status_code=400,
                    content={
                        "ok": False,
                        "code": "SUSPENDED_CONTEXT_INVALID",
                        "error": msg,
                        "suspended_task": None,
                        "task": task_state.to_dict(),
                    },
                )

            invalid_startup_context = False
            all_sus = suspended_store.list_all()
            if not requested_task_id and len(all_sus) > 1:
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": "当前存在多个挂起任务，请明确指定要恢复的 task_id。",
                        "pending_task_ids": [str(x.get("task_id") or "") for x in all_sus],
                    },
                )
            if requested_task_id:
                suspended = suspended_store.load(requested_task_id)
                if not suspended:
                    return JSONResponse(
                        status_code=404,
                        content={"error": f"未找到指定的挂起任务：{requested_task_id}"},
                    )
            else:
                suspended = all_sus[0] if all_sus else None

            if not suspended:
                proc_manager.reset_stop()
                reg = _build_registry()
                dy = reg.get("douyin")
                if dy is not None and hasattr(dy, "stop_manual_verification"):
                    dy.stop_manual_verification(wait_timeout=6.0)
                task_state.set_if_not_running("idle", "已重置急停状态，可断点续跑。")
                return JSONResponse({"ok": True, "resumed": False, "suspended_task": None, "task": task_state.to_dict()})

            reg = _build_registry()
            task_id = str(suspended.get("task_id") or "")
            if suspended.get("job_id"):
                job = db.get_job(suspended["job_id"])
                if (job and job["status"] == "paused_auth" and
                        job["execution_gen"] == suspended.get("execution_gen") and job["target_url"].strip()
                        and _json.loads(job["cursor_json"]).get("stop_reason") not in ("stopped", "error")):
                    proc_manager.reset_stop()
                    response = _job_action(job["job_id"], "resume")
                    if response.status_code == 202:
                        return JSONResponse({**_json.loads(response.body), "resumed": True,
                                             "resumed_task_id": task_id, "resumed_task_kind": job["job_kind"],
                                             "suspended_task": suspended_store.load()}, status_code=202)
                    return response
                invalid_reason = "挂起作业已失效。"
            else:
                invalid_reason = _validate_suspended_record(suspended, reg)
            if invalid_reason:
                suspended_store.clear_projection(task_id)
                proc_manager.reset_stop()
                task_state.set_if_not_running("idle", invalid_reason)
                return JSONResponse(
                    status_code=400,
                    content={
                        "ok": False,
                        "code": "SUSPENDED_CONTEXT_INVALID",
                        "error": invalid_reason,
                        "suspended_task": suspended_store.load(),
                        "task": task_state.to_dict(),
                    },
                )

            proc_manager.reset_stop()
            dy = reg.get("douyin")
            if dy is not None and hasattr(dy, "stop_manual_verification"):
                dy.stop_manual_verification(wait_timeout=6.0)

            kind = str(suspended.get("task_kind") or "")
            payload = dict(suspended.get("payload") or {})
            cursor = dict(suspended.get("cursor") or {})
            if kind == "creator_harvest":
                resp = _registered("capture_job", payload, _harvest_creator_sync, payload, resume_cursor=cursor, resume_task_id=task_id)
            elif kind == "single_capture":
                resp = _registered("single_capture", payload, _capture_single_sync, payload, resume_task_id=task_id)
            elif kind == "redownload_media":
                item_id = str(payload.get("item_id") or "")
                resp = _registered("redownload_media", payload, _redownload_media_sync, item_id, payload, resume_task_id=task_id)
            else:
                suspended_store.clear(task_id)
                return JSONResponse(
                    status_code=400,
                    content={
                        "ok": False,
                        "code": "SUSPENDED_CONTEXT_INVALID",
                        "error": f"未知挂起任务类型：{kind}",
                        "suspended_task": suspended_store.load(),
                        "task": task_state.to_dict(),
                    },
                )

            if resp.status_code != 202:
                suspended_store.clear(task_id)

            body = _json.loads(bytes(resp.body).decode("utf-8"))
            body["resumed"] = True
            body["resumed_task_kind"] = kind
            body["resumed_task_id"] = task_id
            body["suspended_task"] = suspended_store.load()
            body["task"] = task_state.to_dict()
            return JSONResponse(status_code=resp.status_code, content=body)
        finally:
            suspended_store.resume_lock.release()

    @app.post("/api/adapters/{platform}/verify")
    async def adapter_verify(platform: str, request: Request) -> JSONResponse:
        body: dict[str, Any] = {}
        try:
            if (request.headers.get("content-length") or "0") != "0":
                raw = await request.json()
                if isinstance(raw, dict):
                    body = raw
        except Exception:
            body = {}
        mode = str(body.get("mode") or "").strip().lower()
        req_task_id = str(body.get("task_id") or "").strip()
        req_target_url = str(body.get("target_url") or "").strip()
        reg = _build_registry()
        adapter = reg.get(platform)
        if adapter is None:
            return JSONResponse(status_code=404, content={"error": f"未知平台：{platform}"})
        if platform == "youtube":
            res = adapter.start_manual_verification()
            return JSONResponse(res)
        target_url = ""
        if platform == "douyin":
            if mode == "login":
                target_url = "https://www.douyin.com/"
            else:
                if req_target_url and _is_safe_douyin_verify_url(req_target_url):
                    target_url = req_target_url
                else:
                    sus = suspended_store.load(req_task_id) if req_task_id else suspended_store.load()
                    if sus and str(sus.get("platform") or "") == "douyin":
                        cur = sus.get("cursor") or {}
                        pl = sus.get("payload") or {}
                        cand_url = str(cur.get("canonical_url") or cur.get("creator_url") or pl.get("url") or "").strip()
                        if cand_url and _is_safe_douyin_verify_url(cand_url):
                            target_url = cand_url
                if not target_url:
                    target_url = "https://www.douyin.com/"
            res = adapter.start_manual_verification(target_url=target_url)
            res.setdefault("target_url", target_url)
        else:
            res = adapter.start_manual_verification()
        if res.get("started") and mode != "login":
            task_state.set("waiting_verification", str(res.get("message") or "如页面出现滑块或登录弹窗，请完成操作后再点继续"))
        return JSONResponse(res)

    @app.post("/api/diagnostics/export")
    def export_diagnostics() -> FileResponse:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        out_zip = paths.tmp_dir / f"diagnostics_redacted_{stamp}.zip"
        cfg = config_store.get_internal()
        hw = probe_compute_environment(str((cfg.get("compute") or {}).get("device_mode") or "auto"))
        export_diagnostics_zip(
            output_zip_path=out_zip,
            redacted_config=config_store.get_public(),
            env_summary={"hardware": hw, "app_version": __version__},
            db_summary=db.summary(),
            logs_dir=paths.logs_dir,
            extra_secrets=config_store.collect_extra_secrets(),
        )
        return FileResponse(
            path=str(out_zip),
            media_type="application/zip",
            filename=out_zip.name,
        )

    @app.get("/api/items")
    def list_items(domain: str = "", harvest_scope: str = "", limit: int = 100) -> dict[str, Any]:
        items = db.list_works(domain=domain, harvest_scope=harvest_scope, limit=limit)
        arch_dir = config_store.get_media_archive_dir()
        for row in items:
            rel = str(row.get("media_archive_rel_path") or "")
            row["media_exists"] = bool(rel and (arch_dir / rel).exists())
        return {"items": items}

    def _snapshot_file_bytes(path: Path) -> bytes | None:
        return path.read_bytes() if path.is_file() else None

    def _restore_file_bytes(path: Path, snap: bytes | None) -> None:
        if snap is None:
            if path.is_file():
                path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".rb.tmp")
            tmp.write_bytes(snap)
            tmp.replace(path)

    def _verify_doc_matches_record(
        lib_dir: Path,
        rec: dict[str, Any],
        doc_file: Path,
        doc_info: dict[str, Any] | None,
    ) -> None:
        """Bidirectional ownership check run unconditionally whenever both record & doc_file exist (H03)."""
        rec_dom = str(rec.get("domain") or "")
        rec_scope = "_singles" if str(rec.get("harvest_scope") or "") == "single" else str(rec.get("creator_slug") or "")
        rec_item_id = str(rec.get("item_id") or "")
        expected_base = resolve_safe_subpath(lib_dir, f"{rec_dom}/{rec_scope}")
        try:
            doc_file.resolve().relative_to(expected_base.resolve())
        except ValueError as exc:
            raise ValueError("CONFLICT:作品标识与文档路径不属于同一专题或博主，已拒绝操作。") from exc
        if doc_info is not None:
            d_uid = str(doc_info.get("work_uid") or "").strip()
            d_iid = str(doc_info.get("item_id") or "").strip()
            if d_uid and d_uid != str(rec["work_uid"]):
                raise ValueError("CONFLICT:文档内记录的 work_uid 与请求不一致，已拒绝操作。")
            if d_iid and d_iid != rec_item_id:
                raise ValueError("CONFLICT:文档内记录的 item_id 与请求不一致，已拒绝操作。")
        out_md_rel = str(rec.get("output_md_path") or "").strip()
        same_raw = bool(out_md_rel and doc_file.resolve() == resolve_safe_subpath(lib_dir, out_md_rel).resolve())
        is_matching_dist = bool(
            doc_file.parent.name == "distilled"
            and (f"_{rec_item_id}_" in doc_file.name or doc_file.stem == rec_item_id or doc_file.stem.endswith(f"_{rec_item_id}"))
        )
        if not same_raw and not is_matching_dist:
            raise ValueError("CONFLICT:文档路径并非该作品的原稿或精拆笔记，已拒绝操作。")

    def _distilled_doc_matches_record(lib_dir: Path, df: Path, rec: dict[str, Any]) -> bool:
        """Verify auto-collected distilled note frontmatter belongs to rec (H03)."""
        try:
            rel_norm = df.resolve().relative_to(lib_dir.resolve()).as_posix()
            info = read_library_document(lib_dir, rel_norm)
        except Exception:
            return False
        d_uid = str(info.get("work_uid") or "").strip()
        d_iid = str(info.get("item_id") or "").strip()
        if d_uid and d_uid != str(rec["work_uid"]):
            return False
        if d_iid and d_iid != str(rec["item_id"]):
            return False
        m_dom = re.search(r"^domain:\s*['\"]?([^\r\n'\"]+)['\"]?", str(info.get("content") or "")[:1200], flags=re.M)
        if m_dom and m_dom.group(1).strip() != str(rec["domain"]):
            return False
        return True

    def _resolve_item_target_from_payload(payload: dict[str, Any]) -> tuple[dict[str, Any] | None, Path | None, str]:
        """Resolve (db_record, doc_file, domain_slug) with strict bidirectional ownership check (H03)."""
        lib_dir = config_store.get_corpus_library_dir()
        work_uid = str(payload.get("work_uid") or "").strip()
        doc_path = str(payload.get("doc_path") or "").strip()
        rec: dict[str, Any] | None = None
        doc_file: Path | None = None
        doc_info: dict[str, Any] | None = None

        if work_uid:
            rec = db.get_by_uid(work_uid)
            if rec is None:
                raise LookupError(f"未找到指定的作品记录（work_uid={work_uid}）。")

        if doc_path:
            doc_file = resolve_safe_subpath(lib_dir, doc_path)
            if doc_file.is_file() and doc_file.suffix.lower() == ".md":
                rel_norm = doc_file.relative_to(lib_dir.resolve()).as_posix()
                doc_info = read_library_document(lib_dir, rel_norm)

        if rec is None and doc_file is not None and doc_info is not None:
            rel_norm = doc_file.relative_to(lib_dir.resolve()).as_posix()
            doc_uid = str(doc_info.get("work_uid") or "").strip()
            if doc_uid:
                rec = db.get_by_uid(doc_uid)
            if rec is None:
                by_path = db.get_by_output_md_path(rel_norm)
                if by_path is not None:
                    if doc_uid and doc_uid != str(by_path["work_uid"]):
                        raise ValueError("CONFLICT:文档内 work_uid 已过期或与数据库登记路径冲突，已拒绝操作。")
                    rec = by_path
            if rec is None and not doc_uid and doc_info.get("item_id"):
                dom_guess = rel_norm.split("/", 1)[0] if "/" in rel_norm else ""
                rec = db.get_by_item_id(str(doc_info["item_id"]), domain=dom_guess)

        if rec is not None and doc_file is not None:
            _verify_doc_matches_record(lib_dir, rec, doc_file, doc_info)

        dom_slug = ""
        if rec:
            dom_slug = str(rec.get("domain") or "")
        elif doc_file is not None:
            rel_norm = doc_file.relative_to(lib_dir.resolve()).as_posix()
            dom_slug = rel_norm.split("/", 1)[0] if "/" in rel_norm else ""
        return rec, doc_file, dom_slug

    @app.post("/api/items/move")
    async def move_item(request: Request) -> JSONResponse:
        import shutil as _shutil

        try:
            payload = await request.json()
        except Exception:
            return JSONResponse(status_code=400, content={"error": "请求体必须为合法 JSON。"})
        if not isinstance(payload, dict):
            return JSONResponse(status_code=400, content={"error": "请求体必须为 JSON 对象。"})

        try:
            target_domain = validate_safe_slug(str(payload.get("target_domain") or "").strip(), field_name="目标专题")
        except PathTraversalError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        if config_store.get_domain(target_domain) is None:
            return JSONResponse(status_code=404, content={"error": f"目标专题不存在：{target_domain}"})

        lib_dir = config_store.get_corpus_library_dir()
        arch_dir = config_store.get_media_archive_dir()
        try:
            rec, _doc_file, src_domain = _resolve_item_target_from_payload(payload)
        except LookupError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc)})
        except PathTraversalError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        except ValueError as exc:
            msg = str(exc)
            if msg.startswith("CONFLICT:"):
                return JSONResponse(status_code=409, content={"error": msg.removeprefix("CONFLICT:"), "code": "IDENTITY_MISMATCH"})
            return JSONResponse(status_code=400, content={"error": msg})

        if rec is None:
            return JSONResponse(status_code=404, content={"error": "未找到对应的已采集条目记录（仅支持移动已入库素材）。"})
        if not src_domain:
            return JSONResponse(status_code=400, content={"error": "源条目缺少专题信息。"})
        if engine.has_active_job_conflict(work_uid=rec["work_uid"]):
            return _error(409, "ACTIVE_JOB_CONFLICT")
        if src_domain == target_domain:
            return JSONResponse({"ok": True, "moved": False, "item": rec, "message": "条目已在目标专题中。"})

        safe_src_domain = validate_safe_slug(src_domain, field_name="源专题")
        if not _acquire_domain_mutation([safe_src_domain, target_domain]):
            return JSONResponse(
                status_code=409,
                content={"error": "源专题或目标专题正在执行知识蒸馏或其他变更，请稍后重试。", "code": "TOPIC_LOCKED"},
            )

        old_uid = str(rec["work_uid"])
        platform = str(rec["platform"])
        harvest_scope = str(rec["harvest_scope"])
        creator_slug = str(rec["creator_slug"])
        item_id = validate_safe_slug(str(rec["item_id"]), field_name="作品ID")
        new_uid = make_work_uid(platform, target_domain, harvest_scope, creator_slug, item_id)

        locks = [_get_work_lock(k) for k in sorted({old_uid, new_uid})]
        for lk in locks:
            lk.acquire()
        moved_ops: list[tuple[Path, Path]] = []
        rewritten_mds: list[Path] = []
        md_raw_snapshots: dict[Path, bytes] = {}
        src_csv_path: Path | None = None
        dst_csv_path: Path | None = None
        src_csv_snap: bytes | None = None
        dst_csv_snap: bytes | None = None
        csv_touched = False
        committed = False
        try:
            if engine.has_active_job_conflict(work_uid=old_uid) or engine.has_active_job_conflict(work_uid=new_uid):
                return _error(409, "ACTIVE_JOB_CONFLICT")
            # --- Pre-flight ALL checks BEFORE touching disk or DB (H01 + M01) ---
            try:
                _json.dumps(rec, allow_nan=False)
            except (TypeError, ValueError) as ser_exc:
                return JSONResponse(
                    status_code=400,
                    content={"error": f"源条目包含不可序列化的异常字段，已中止移动：{ser_exc}"},
                )
            if db.get_by_uid(new_uid) is not None:
                return JSONResponse(
                    status_code=409,
                    content={"error": f"目标专题已存在相同作品（{item_id}），已拒绝覆盖。", "code": "ITEM_EXISTS"},
                )

            scope_seg = "_singles" if harvest_scope == "single" else creator_slug
            src_base = resolve_safe_subpath(lib_dir, f"{safe_src_domain}/{scope_seg}")
            dst_base = resolve_safe_subpath(lib_dir, f"{target_domain}/{scope_seg}")
            planned_moves: list[tuple[Path, Path, bool]] = []  # (src, dst, is_md)

            old_md_rel = str(rec.get("output_md_path") or "").strip()
            new_md_rel = old_md_rel
            if old_md_rel:
                src_md = resolve_safe_subpath(lib_dir, old_md_rel)
                if not src_md.is_file():
                    return JSONResponse(
                        status_code=409,
                        content={"error": f"源文稿文件缺失（{old_md_rel}），拒绝移动并保留旧路径。", "code": "SOURCE_MISSING"},
                    )
                validate_markdown_frontmatter(src_md)
                dst_md = resolve_safe_subpath(lib_dir, f"{target_domain}/{scope_seg}/raw/{src_md.name}")
                if dst_md.exists():
                    return JSONResponse(status_code=409, content={"error": f"目标目录已存在同名文件：{src_md.name}", "code": "ITEM_EXISTS"})
                planned_moves.append((src_md, dst_md, True))
                new_md_rel = dst_md.relative_to(lib_dir.resolve()).as_posix()

            for asset_sub in ("keyframes", "images"):
                src_asset = resolve_safe_subpath(lib_dir, f"{safe_src_domain}/{scope_seg}/{asset_sub}/{item_id}")
                if src_asset.exists():
                    dst_asset = resolve_safe_subpath(lib_dir, f"{target_domain}/{scope_seg}/{asset_sub}/{item_id}")
                    if dst_asset.exists():
                        return JSONResponse(status_code=409, content={"error": f"目标素材目录已存在：{asset_sub}/{item_id}", "code": "ITEM_EXISTS"})
                    planned_moves.append((src_asset, dst_asset, False))

            src_dist_dir = src_base / "distilled"
            if harvest_scope == "single" and src_dist_dir.is_dir():
                for df in sorted(src_dist_dir.glob("*.md")):
                    if f"_{item_id}_" in df.name or df.stem == item_id or df.stem.endswith(f"_{item_id}"):
                        if not _distilled_doc_matches_record(lib_dir, df, rec):
                            continue
                        validate_markdown_frontmatter(df)
                        dst_df = resolve_safe_subpath(lib_dir, f"{target_domain}/{scope_seg}/distilled/{df.name}")
                        if dst_df.exists():
                            return JSONResponse(status_code=409, content={"error": f"目标精拆笔记已存在：{df.name}", "code": "ITEM_EXISTS"})
                        planned_moves.append((df, dst_df, True))

            old_arch_rel = str(rec.get("media_archive_rel_path") or "").strip()
            media_retained_flag = int(rec.get("media_retained") or 0) == 1
            new_arch_rel = old_arch_rel
            if media_retained_flag and not old_arch_rel:
                return JSONResponse(
                    status_code=409,
                    content={"error": "记录标记为已保留本地原片，但缺少归档路径，已中止移动。", "code": "SOURCE_MISSING"},
                )
            if not media_retained_flag and old_arch_rel:
                return JSONResponse(
                    status_code=409,
                    content={"error": "记录标记为未保留本地原片但仍存在归档路径，状态不一致，已中止移动。", "code": "SOURCE_MISSING"},
                )
            if old_arch_rel:
                norm_arch_rel = old_arch_rel.replace("\\", "/").lstrip("/")
                expected_prefix = f"{platform}/{safe_src_domain}/{harvest_scope}/{item_id}"
                if norm_arch_rel != expected_prefix and not norm_arch_rel.startswith(f"{expected_prefix}/"):
                    return JSONResponse(
                        status_code=409,
                        content={
                            "error": f"媒体归档路径与作品归属不一致（{old_arch_rel}），已中止移动。",
                            "code": "IDENTITY_MISMATCH",
                        },
                    )
                src_arch = resolve_safe_subpath(arch_dir, old_arch_rel)
                if not src_arch.exists():
                    return JSONResponse(
                        status_code=409,
                        content={"error": f"登记的本地原片文件已缺失（{old_arch_rel}），已中止移动。", "code": "SOURCE_MISSING"},
                    )
                parts = norm_arch_rel.split("/")
                if len(parts) < 4 or parts[1] != safe_src_domain:
                    return JSONResponse(
                        status_code=409,
                        content={"error": f"媒体归档路径结构异常（{old_arch_rel}），无法安全迁移。", "code": "SOURCE_MISSING"},
                    )
                parts[1] = target_domain
                cand_rel = "/".join(parts)
                dst_arch = resolve_safe_subpath(arch_dir, cand_rel)
                if dst_arch.exists():
                    return JSONResponse(
                        status_code=409,
                        content={"error": f"目标原片归档路径已存在冲突文件（{cand_rel}），拒绝跳过并中止移动。", "code": "ITEM_EXISTS"},
                    )
                planned_moves.append((src_arch, dst_arch, False))
                new_arch_rel = dst_arch.relative_to(arch_dir.resolve()).as_posix()

            # Snapshot raw Markdown & index.csv bytes before any mutation
            for src_p, dst_p, is_md in planned_moves:
                if is_md:
                    md_raw_snapshots[dst_p] = src_p.read_bytes()
            src_csv_path = src_base / "index.csv"
            dst_csv_path = dst_base / "index.csv"
            src_csv_snap = _snapshot_file_bytes(src_csv_path)
            dst_csv_snap = _snapshot_file_bytes(dst_csv_path)

            # --- Phase 1: Move files/dirs & rewrite frontmatter ---
            for src_p, dst_p, is_md in planned_moves:
                dst_p.parent.mkdir(parents=True, exist_ok=True)
                _shutil.move(str(src_p), str(dst_p))
                moved_ops.append((dst_p, src_p))
                if is_md:
                    rewrite_markdown_frontmatter_domain(dst_p, new_domain=target_domain, new_work_uid=new_uid)
                    rewritten_mds.append(dst_p)

            # --- Phase 2: Update CSV indexes BEFORE DB commit ---
            csv_touched = True
            removed_csv_row = remove_index_csv_row(src_base, item_id)
            if removed_csv_row is not None:
                removed_csv_row["domain"] = target_domain
                upsert_index_csv_row(dst_base, removed_csv_row)

            # --- Phase 3: Commit SQLite LAST ---
            updated_row = db.move_work_domain(
                old_uid,
                new_domain=target_domain,
                new_output_md_path=new_md_rel,
                new_media_archive_rel_path=new_arch_rel,
            )
            committed = True
            stale_warning = ""
            try:
                mark_derived_stale_for_item(
                    lib_dir / safe_src_domain,
                    creator_slug=scope_seg,
                    item_id=item_id,
                    action="moved",
                )
            except Exception as stale_exc:
                stale_warning = str(stale_exc)
                print(f"[WARN] Failed to mark derived artifacts stale after move ({item_id}): {stale_exc}", file=sys.stderr)

            resp_move: dict[str, Any] = {
                "ok": True,
                "moved": True,
                "old_work_uid": old_uid,
                "new_work_uid": new_uid,
                "source_domain": safe_src_domain,
                "target_domain": target_domain,
                "item": updated_row,
            }
            if stale_warning:
                resp_move["stale_mark_warning"] = stale_warning
            return JSONResponse(resp_move)
        except Exception as exc:
            if committed:
                return JSONResponse(
                    status_code=200,
                    content={
                        "ok": True,
                        "moved": True,
                        "old_work_uid": old_uid,
                        "new_work_uid": new_uid,
                        "source_domain": safe_src_domain,
                        "target_domain": target_domain,
                        "response_warning": str(exc),
                    },
                )
            rb_errors: list[str] = []
            if csv_touched:
                for p, snap in ((src_csv_path, src_csv_snap), (dst_csv_path, dst_csv_snap)):
                    if p is not None:
                        try:
                            _restore_file_bytes(p, snap)
                        except Exception as c_exc:
                            rb_errors.append(f"CSV 恢复失败 {p}: {c_exc}")
            for dst_p, src_p in reversed(moved_ops):
                if dst_p.exists():
                    try:
                        if dst_p in rewritten_mds and dst_p in md_raw_snapshots:
                            _restore_file_bytes(dst_p, md_raw_snapshots[dst_p])
                        src_p.parent.mkdir(parents=True, exist_ok=True)
                        _shutil.move(str(dst_p), str(src_p))
                    except Exception as m_exc:
                        rb_errors.append(f"文件恢复失败 {src_p}: {m_exc}")
            if rb_errors:
                return JSONResponse(
                    status_code=500,
                    content={"error": f"跨专题移动失败且回滚未完全成功：{exc}；{'; '.join(rb_errors)}"},
                )
            if isinstance(exc, FileExistsError):
                return JSONResponse(status_code=409, content={"error": str(exc), "code": "ITEM_EXISTS"})
            return JSONResponse(status_code=400, content={"error": f"跨专题移动失败（已完整回滚）：{exc}"})
        finally:
            for lk in reversed(locks):
                lk.release()
            _release_domain_mutation([safe_src_domain, target_domain])

    @app.post("/api/items/delete")
    async def delete_item(request: Request) -> JSONResponse:
        import shutil as _shutil
        import uuid as _uuid

        try:
            payload = await request.json()
        except Exception:
            return JSONResponse(status_code=400, content={"error": "请求体必须为合法 JSON。"})
        if not isinstance(payload, dict):
            return JSONResponse(status_code=400, content={"error": "请求体必须为 JSON 对象。"})

        delete_media = bool(payload.get("delete_media", False))
        lib_dir = config_store.get_corpus_library_dir()
        arch_dir = config_store.get_media_archive_dir()
        try:
            rec, doc_file, dom_slug = _resolve_item_target_from_payload(payload)
        except LookupError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc)})
        except PathTraversalError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        except ValueError as exc:
            msg = str(exc)
            if msg.startswith("CONFLICT:"):
                return JSONResponse(status_code=409, content={"error": msg.removeprefix("CONFLICT:"), "code": "IDENTITY_MISMATCH"})
            return JSONResponse(status_code=400, content={"error": msg})

        if dom_slug and not _acquire_domain_mutation([dom_slug]):
            return JSONResponse(
                status_code=409,
                content={"error": "当前专题正在执行知识蒸馏或其他变更，请稍后重试。", "code": "TOPIC_LOCKED"},
            )

        try:
            if rec and engine.has_active_job_conflict(work_uid=rec["work_uid"]):
                return _error(409, "ACTIVE_JOB_CONFLICT")
            if rec is None:
                if doc_file is not None and doc_file.is_file() and doc_file.suffix.lower() == ".md":
                    if doc_file.name == "_domain_lens.md":
                        return JSONResponse(status_code=400, content={"error": "专题规则文件请通过「编辑提炼规则」弹窗管理或恢复默认。"})
                    doc_file.unlink()
                    return JSONResponse({"ok": True, "deleted": True, "deleted_doc_only": True, "media_deleted": False})
                return JSONResponse(status_code=404, content={"error": "未找到要删除的条目或文档。"})

            work_uid = str(rec["work_uid"])
            domain = validate_safe_slug(str(rec["domain"]), field_name="专题")
            harvest_scope = str(rec["harvest_scope"])
            creator_slug = str(rec["creator_slug"])
            item_id = validate_safe_slug(str(rec["item_id"]), field_name="作品ID")
            scope_seg = "_singles" if harvest_scope == "single" else creator_slug
            base_dir = resolve_safe_subpath(lib_dir, f"{domain}/{scope_seg}")

            media_deleted = False
            lib_stage: Path | None = None
            arch_stage: Path | None = None
            staged_moves: list[tuple[Path, Path]] = []
            csv_path = base_dir / "index.csv"
            csv_snap: bytes | None = None
            csv_touched = False

            with _get_work_lock(work_uid):
                committed = False
                cleanup_warnings: list[str] = []
                try:
                    stage_token = _uuid.uuid4().hex[:10]
                    targets_lib: list[Path] = []
                    old_md_rel = str(rec.get("output_md_path") or "").strip()
                    if old_md_rel:
                        md_p = resolve_safe_subpath(lib_dir, old_md_rel)
                        if md_p.is_file():
                            targets_lib.append(md_p)
                    if doc_file is not None and doc_file.is_file() and doc_file.suffix.lower() == ".md":
                        if all(doc_file.resolve() != t.resolve() for t in targets_lib):
                            targets_lib.append(doc_file)
                    for asset_sub in ("keyframes", "images"):
                        a_dir = resolve_safe_subpath(lib_dir, f"{domain}/{scope_seg}/{asset_sub}/{item_id}")
                        if a_dir.is_dir():
                            targets_lib.append(a_dir)
                    dist_dir = base_dir / "distilled"
                    if harvest_scope == "single" and dist_dir.is_dir():
                        for df in sorted(dist_dir.glob("*.md")):
                            if f"_{item_id}_" in df.name or df.stem == item_id or df.stem.endswith(f"_{item_id}"):
                                if not _distilled_doc_matches_record(lib_dir, df, rec):
                                    continue
                                if all(df.resolve() != t.resolve() for t in targets_lib):
                                    targets_lib.append(df)

                    # Stage library files onto same-volume staging folder
                    if targets_lib:
                        lib_stage = lib_dir / f".delete_item_stage_{stage_token}"
                        lib_stage.mkdir(parents=True, exist_ok=True)
                        for idx, tp in enumerate(targets_lib):
                            dst_st = lib_stage / f"{idx:03d}_{tp.name}"
                            _shutil.move(str(tp), str(dst_st))
                            staged_moves.append((dst_st, tp))

                    if delete_media:
                        arch_rel = str(rec.get("media_archive_rel_path") or "").strip()
                        if arch_rel:
                            arch_p = resolve_safe_subpath(arch_dir, arch_rel)
                            if arch_p.exists():
                                arch_stage = arch_dir / f".delete_item_stage_{stage_token}"
                                arch_stage.mkdir(parents=True, exist_ok=True)
                                dst_a = arch_stage / arch_p.name
                                _shutil.move(str(arch_p), str(dst_a))
                                staged_moves.append((dst_a, arch_p))
                                media_deleted = True

                    csv_snap = _snapshot_file_bytes(csv_path)
                    csv_touched = True
                    remove_index_csv_row(base_dir, item_id)

                    # Commit SQLite delete LAST before purging staged files
                    db.delete_work(work_uid)
                    committed = True
                    try:
                        mark_derived_stale_for_item(
                            lib_dir / domain,
                            creator_slug=scope_seg,
                            item_id=item_id,
                            action="deleted",
                        )
                    except Exception as stale_exc:
                        cleanup_warnings.append(f"stale_mark_warning: {stale_exc}")
                        print(f"[WARN] Failed to mark derived artifacts stale after delete ({item_id}): {stale_exc}", file=sys.stderr)
                except Exception as exc:
                    if not committed:
                        rb_errors: list[str] = []
                        if csv_touched:
                            try:
                                _restore_file_bytes(csv_path, csv_snap)
                            except Exception as c_exc:
                                rb_errors.append(f"CSV 恢复失败：{c_exc}")
                        for dst_st, orig_p in reversed(staged_moves):
                            if dst_st.exists():
                                try:
                                    orig_p.parent.mkdir(parents=True, exist_ok=True)
                                    _shutil.move(str(dst_st), str(orig_p))
                                except Exception as m_exc:
                                    rb_errors.append(f"文件恢复失败 {orig_p}：{m_exc}")
                        for st_dir in (lib_stage, arch_stage):
                            if st_dir is not None and st_dir.exists() and not any(st_dir.iterdir()):
                                try:
                                    st_dir.rmdir()
                                except OSError:
                                    pass
                        if rb_errors:
                            return JSONResponse(
                                status_code=500,
                                content={"error": f"删除失败且回滚未完全成功：{exc}；{'; '.join(rb_errors)}"},
                            )
                        return JSONResponse(status_code=500, content={"error": f"删除失败（已完整回滚）：{exc}"})

                # Best-effort purge staging directories ONLY after commit (H02: never roll back committed DB!)
                for st_dir in (lib_stage, arch_stage):
                    if st_dir is not None and st_dir.exists():
                        try:
                            _shutil.rmtree(st_dir)
                        except OSError as purge_exc:
                            cleanup_warnings.append(f"{st_dir.name}: {purge_exc}")

            resp_data: dict[str, Any] = {
                "ok": True,
                "deleted": True,
                "work_uid": work_uid,
                "item_id": item_id,
                "domain": domain,
                "media_deleted": media_deleted,
            }
            if cleanup_warnings:
                resp_data["cleanup_warning"] = "; ".join(cleanup_warnings)
            return JSONResponse(resp_data)
        finally:
            if dom_slug:
                _release_domain_mutation([dom_slug])

    @app.post("/api/items/{item_id}/redownload_media")
    async def redownload_media(item_id: str, request: Request) -> JSONResponse:
        try:
            body = await request.json() if (request.headers.get("content-length") or "0") != "0" else {}
        except Exception:
            body = {}
        if not isinstance(body, dict):
            return _error(400, "INVALID_CAPTURE")
        if body.get("async_mode") is True or request.query_params.get("async_mode") == "true":
            return await run_in_threadpool(_submit_capture, body, "redownload_media", item_id)
        return await run_in_threadpool(_registered, "redownload_media", body, _redownload_media_sync, item_id, body or {})

    def _redownload_media_sync(item_id: str, body: dict[str, Any], *, resume_task_id: str = "") -> JSONResponse:
        work_uid_hint = str(body.get("work_uid") or item_id).strip()
        try:
            record = db.get_by_item_id(work_uid_hint)
        except ValueError as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})
        if not record:
            return JSONResponse(status_code=404, content={"error": f"未在状态库找到作品：{item_id}"})
        dom_slug = str(record.get("domain") or "")
        if dom_slug and not _acquire_domain_distill(dom_slug):
            return JSONResponse(
                status_code=409,
                content={"error": "当前专题正在执行移动或删除操作，请稍后重试。", "code": "TOPIC_LOCKED"},
            )
        proc_manager.reset_stop()
        try:
            return _redownload_media_impl(item_id, body, record=record, resume_task_id=resume_task_id)
        finally:
            if dom_slug:
                _release_domain_distill(dom_slug)

    def _redownload_media_impl(
        item_id: str,
        body: dict[str, Any],
        *,
        record: dict[str, Any],
        resume_task_id: str = "",
    ) -> JSONResponse:
        # H04: Re-verify authoritative DB record immediately after acquiring domain distill lock
        dom_slug = str(record.get("domain") or "")
        fresh_after_dom_lock = db.get_by_uid(str(record["work_uid"]))
        if (
            fresh_after_dom_lock is None
            or str(fresh_after_dom_lock.get("domain") or "") != dom_slug
            or str(fresh_after_dom_lock.get("item_id") or "") != str(record["item_id"])
            or str(fresh_after_dom_lock.get("harvest_scope") or "") != str(record["harvest_scope"])
        ):
            return JSONResponse(
                status_code=409,
                content={"error": "作品记录已失效或归属已变更，已拒绝重下与归档。", "code": "IDENTITY_MISMATCH"},
            )
        record = fresh_after_dom_lock
        reextract = bool(body.get("reextract_visual_demo", False))

        cfg = config_store.get_internal()
        min_gb = float((cfg.get("server") or {}).get("min_free_disk_gb") or 2.0)
        arch_dir = config_store.get_media_archive_dir()
        lib_dir = config_store.get_corpus_library_dir()
        try:
            check_all_target_volumes(arch_dir, paths.tmp_dir, lib_dir, min_free_gb=min_gb)
        except DiskSpaceLowError as exc:
            return JSONResponse(status_code=507, content={"error": str(exc)})

        reg = _build_registry()
        platform = str(record["platform"])
        adapter = reg.get(platform)
        if adapter is None:
            return JSONResponse(status_code=400, content={"error": f"不支持的平台适配器：{platform}"})

        canonical_url = str(record["canonical_url"])
        try:
            if platform == "douyin":
                resolved = adapter.resolve_single(
                    canonical_url,
                    domain=str(record["domain"]),
                    creator_slug=str(record["creator_slug"]),
                    stop_event=operation.get().cancel_event,
                )
            else:
                resolved = _call_compatible(
                    adapter.resolve_single, canonical_url, domain=str(record["domain"]),
                    creator_slug=str(record["creator_slug"]), cancel_event=operation.get().cancel_event,
                )
        except VerificationRequiredError as exc:
            if operation.get().cancel_event.is_set():
                if resume_task_id:
                    suspended_store.clear(resume_task_id)
                return JSONResponse(status_code=499, content={"error": "任务已被用户停止。", "status": "stopped"})
            suspended_store.save(
                task_kind="redownload_media",
                platform=platform,
                payload={"item_id": item_id, "work_uid": str(record["work_uid"]), "reextract_visual_demo": reextract},
                suspend_reason=str(exc),
                cursor={"canonical_url": canonical_url},
                task_id=resume_task_id,
            )
            task_state.set_if_not_running("waiting_verification", str(exc))
            return JSONResponse(status_code=202, content={"error": str(exc), "status": "waiting_verification"})
        except ValueError as exc:
            if "不一致" in str(exc) or "拒绝盲选" in str(exc):
                return JSONResponse(status_code=409, content={"error": str(exc)})
            return JSONResponse(status_code=502, content={"error": f"通过 canonical_url 重解析失败：{exc}"})
        except Exception as exc:
            return JSONResponse(status_code=502, content={"error": f"通过 canonical_url 重解析失败：{exc}"})

        # H04: Verify resolved identity matches DB record BEFORE staging/replacing ANY file!
        if resolved.platform and str(resolved.platform).strip() != platform:
            return JSONResponse(
                status_code=409,
                content={"error": f"Fail-Loud：重解析平台不一致（db={platform}, resolved={resolved.platform}），拒绝覆盖归档。"},
            )
        if resolved.item_id and str(resolved.item_id).strip() != str(record["item_id"]).strip():
            return JSONResponse(
                status_code=409,
                content={"error": f"Fail-Loud：重解析作品 ID 不一致（db={record['item_id']}, resolved={resolved.item_id}），拒绝覆盖原归档。"},
            )

        # H03: Stage download to tmp_dir, validate real stream, THEN atomically move into media_archive!
        import shutil
        import uuid

        dest_dir = arch_dir / platform / str(record["domain"]) / str(record["harvest_scope"]) / str(record["item_id"])
        stage_dir = paths.tmp_dir / f"redl_{uuid.uuid4().hex[:8]}"
        stage_dir.mkdir(parents=True, exist_ok=True)
        staged_file: Path | None = None
        staged_images: list[Path] = []
        work_lk = _get_work_lock(str(record["work_uid"]))
        work_lk_held = False
        archive_done = False
        try:
            if resolved.work_type == "image" and resolved.image_urls and platform == "douyin":
                try:
                    staged_images = adapter.download_images(resolved, stage_dir, stop_event=operation.get().cancel_event)
                except VerificationRequiredError as exc:
                    if operation.get().cancel_event.is_set():
                        if resume_task_id:
                            suspended_store.clear(resume_task_id)
                        return JSONResponse(status_code=499, content={"error": "任务已被用户停止。", "status": "stopped"})
                    suspended_store.save(
                        task_kind="redownload_media",
                        platform=platform,
                        payload={"item_id": item_id, "work_uid": str(record["work_uid"]), "reextract_visual_demo": reextract},
                        suspend_reason=str(exc),
                        cursor={"canonical_url": canonical_url},
                        task_id=resume_task_id,
                    )
                    task_state.set_if_not_running("waiting_verification", str(exc))
                    return JSONResponse(status_code=202, content={"error": str(exc), "status": "waiting_verification"})
                staged_file = staged_images[0]
            elif resolved.video_url and Path(resolved.video_url).is_file():
                src_p = Path(resolved.video_url)
                staged_file = stage_dir / f"{record['item_id']}{src_p.suffix or '.mp4'}"
                shutil.copy2(src_p, staged_file)
            elif platform == "youtube" and resolved.video_url.startswith(("http://", "https://")):
                try:
                    staged_file = _call_compatible(adapter.download_media, canonical_url, stage_dir,
                                                   item_id=str(record["item_id"]), cancel_event=operation.get().cancel_event)
                except VerificationRequiredError as exc:
                    if operation.get().cancel_event.is_set():
                        if resume_task_id:
                            suspended_store.clear(resume_task_id)
                        return JSONResponse(status_code=499, content={"error": "任务已被用户停止。", "status": "stopped"})
                    suspended_store.save(
                        task_kind="redownload_media",
                        platform=platform,
                        payload={"item_id": item_id, "work_uid": str(record["work_uid"]), "reextract_visual_demo": reextract},
                        suspend_reason=str(exc),
                        cursor={"canonical_url": canonical_url},
                        task_id=resume_task_id,
                    )
                    task_state.set_if_not_running("waiting_verification", str(exc))
                    return JSONResponse(status_code=202, content={"error": str(exc), "status": "waiting_verification"})
            elif platform == "douyin" and resolved.video_url.startswith(("http://", "https://")):
                try:
                    staged_file = adapter.download_media(resolved, stage_dir, stop_event=operation.get().cancel_event)
                except VerificationRequiredError as exc:
                    if operation.get().cancel_event.is_set():
                        if resume_task_id:
                            suspended_store.clear(resume_task_id)
                        return JSONResponse(status_code=499, content={"error": "任务已被用户停止。", "status": "stopped"})
                    suspended_store.save(
                        task_kind="redownload_media",
                        platform=platform,
                        payload={"item_id": item_id, "work_uid": str(record["work_uid"]), "reextract_visual_demo": reextract},
                        suspend_reason=str(exc),
                        cursor={"canonical_url": canonical_url},
                        task_id=resume_task_id,
                    )
                    task_state.set_if_not_running("waiting_verification", str(exc))
                    return JSONResponse(status_code=202, content={"error": str(exc), "status": "waiting_verification"})
            else:
                return JSONResponse(
                    status_code=422,
                    content={
                        "error": "未获取到可归档的真实原视频/原图文件（在线下载需先完成平台登录会话或导入 cookies）。",
                        "canonical_url": canonical_url,
                        "media_retained": False,
                    },
                )

            work_lk.acquire()
            work_lk_held = True
            # H04: Second verification inside work lock BEFORE creating dest_dir or moving archived files
            fresh_locked = db.get_by_uid(str(record["work_uid"]))
            if (
                fresh_locked is None
                or str(fresh_locked.get("domain") or "") != dom_slug
                or str(fresh_locked.get("item_id") or "") != str(record["item_id"])
                or str(fresh_locked.get("harvest_scope") or "") != str(record["harvest_scope"])
            ):
                return JSONResponse(
                    status_code=409,
                    content={"error": "作品记录在归档前已失效或归属变更，已拒绝写入归档目录。", "code": "IDENTITY_MISMATCH"},
                )
            record = fresh_locked
            dest_dir.mkdir(parents=True, exist_ok=True)
            archived_images: list[Path] = []
            if staged_images:
                # M03: Transactional swap with backup rollback so old/new image sets never mix or lose old files!
                archived_file = dest_dir / f"img_01{staged_images[0].suffix.lower()}"
                img_backup = dest_dir / f".backup_{uuid.uuid4().hex[:8]}"
                img_backup.mkdir(parents=True, exist_ok=True)
                backed_imgs: list[tuple[Path, Path]] = []
                moved_imgs: list[Path] = []
                img_cleanup_ok = False
                try:
                    for old_img in list(dest_dir.glob("img_*")):
                        if old_img.is_file():
                            bak = img_backup / old_img.name
                            old_img.replace(bak)
                            backed_imgs.append((bak, old_img))
                    for idx, img_p in enumerate(staged_images, start=1):
                        dst_img = dest_dir / f"img_{idx:02d}{img_p.suffix.lower()}"
                        dest_tmp = dest_dir / f".tmp_{uuid.uuid4().hex[:8]}_{dst_img.name}"
                        try:
                            shutil.copy2(img_p, dest_tmp)
                            dest_tmp.replace(dst_img)
                            moved_imgs.append(dst_img)
                            archived_images.append(dst_img)
                        finally:
                            if dest_tmp.exists():
                                dest_tmp.unlink()
                    img_cleanup_ok = True
                except Exception as exc:
                    rb_errors: list[str] = []
                    for mp in moved_imgs:
                        if mp.exists():
                            try:
                                mp.unlink()
                            except OSError as rm_exc:
                                rb_errors.append(f"删除新图 {mp.name} 失败: {rm_exc}")
                    for bak, orig in backed_imgs:
                        if bak.exists():
                            try:
                                bak.replace(orig)
                            except OSError as rb_exc:
                                rb_errors.append(f"恢复原图 {orig.name} 失败: {rb_exc}")
                    if rb_errors:
                        raise OSError(f"归档图文替换失败且回滚未完全成功，备份已保留在 {img_backup}：{'; '.join(rb_errors)}") from exc
                    img_cleanup_ok = True
                    raise
                finally:
                    if img_cleanup_ok and img_backup.exists():
                        shutil.rmtree(img_backup, ignore_errors=True)
            else:
                if not staged_file.is_file() or staged_file.stat().st_size == 0:
                    return JSONResponse(status_code=502, content={"error": "下载媒体文件为空或写入失败。"})

                ext = staged_file.suffix.lower()
                if ext in (".mp4", ".mkv", ".webm", ".mov", ".avi", ".flv"):
                    try:
                        info = probe_media_info(staged_file, app_dir=paths.app_dir, proc_manager=proc_manager)
                    except Exception as exc:
                        return JSONResponse(status_code=422, content={"error": f"归档视频流校验失败：{exc}"})
                    if "video" not in info.streams or info.width <= 0 or info.height <= 0:
                        return JSONResponse(status_code=422, content={"error": f"文件缺少有效视频流（streams={sorted(info.streams)}），拒绝覆盖旧归档。"})
                elif ext in (".jpg", ".jpeg", ".png", ".webp"):
                    from PIL import Image

                    try:
                        with Image.open(staged_file) as im:
                            im.verify()
                        # H03-1: Re-open and fully decode pixels to reject truncated JPEGs!
                        with Image.open(staged_file) as im2:
                            im2.load()
                            if im2.size[0] <= 0 or im2.size[1] <= 0:
                                raise ValueError("图片尺寸非法")
                    except Exception as exc:
                        return JSONResponse(status_code=422, content={"error": f"图片校验失败（可能已截断损坏）：{exc}"})
                else:
                    return JSONResponse(status_code=422, content={"error": f"不支持的归档媒体扩展名：{ext}"})

                # M02: Copy to a unique temp file INSIDE dest_dir so replace() is always same-volume atomic!
                archived_file = dest_dir / f"{record['item_id']}{ext}"
                dest_tmp = dest_dir / f".tmp_{uuid.uuid4().hex[:8]}_{record['item_id']}{ext}"
                try:
                    shutil.copy2(staged_file, dest_tmp)
                    dest_tmp.replace(archived_file)
                finally:
                    if dest_tmp.exists():
                        dest_tmp.unlink()
            archive_done = True
        finally:
            if stage_dir.exists():
                shutil.rmtree(stage_dir, ignore_errors=True)
            if work_lk_held and not archive_done:
                work_lk_held = False
                work_lk.release()

        rel_arch = (
            dest_dir.relative_to(arch_dir).as_posix()
            if archived_images
            else archived_file.relative_to(arch_dir).as_posix()
        )
        new_ctype = str(record["content_type"])
        new_kf = int(record["keyframe_count"] or 0)
        new_md_rel = str(record["output_md_path"] or "")
        did_reextract = False
        tr_meta: dict[str, Any] = {}

        try:
          if reextract and (archived_images or archived_file.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov")):
            # H05-1: Restore authoritative identity fields from DB record so work_uid NEVER drifts!
            resolved.platform = str(record["platform"])
            resolved.domain = str(record["domain"])
            resolved.harvest_scope = str(record["harvest_scope"])  # type: ignore[assignment]
            resolved.creator_slug = str(record["creator_slug"])
            resolved.item_id = str(record["item_id"])
            resolved.user_note = str(record.get("user_note") or "")
            resolved.single_perspective = str(record.get("single_perspective") or "domain_lens")
            rebuilt_uid = make_work_uid(
                resolved.platform,
                resolved.domain,
                resolved.harvest_scope,
                resolved.creator_slug,
                resolved.item_id,
            )
            if rebuilt_uid != str(record["work_uid"]):
                return JSONResponse(
                    status_code=409,
                    content={"error": f"Fail-Loud：重提身份不一致（db={record['work_uid']} != rebuilt={rebuilt_uid}）。"},
                )

            base_dir = (
                lib_dir / str(record["domain"]) / "_singles"
                if record["harvest_scope"] == "single"
                else lib_dir / str(record["domain"]) / str(record["creator_slug"])
            )
            compute = cfg.get("compute") or {}
            tr = process_work_four_tracks(
                resolved,
                raw_dir=base_dir / "raw",
                keyframes_dir=base_dir / "keyframes" / str(record["item_id"]),
                images_dir=base_dir / "images" / str(record["item_id"]),
                media_archive_dir=arch_dir,
                tmp_dir=paths.tmp_dir,
                visual_demo=False if archived_images else True,
                retain_raw_media=True,
                min_free_disk_gb=min_gb,
                video_path=None if archived_images else archived_file,
                image_paths=archived_images or None,
                asr_language=str(compute.get("asr_language") or "auto"),
                whisper_model=str(compute.get("whisper_model") or "large-v3-turbo"),
                device_mode=str(compute.get("device_mode") or "auto"),
                model_cache_dir=config_store.get_model_cache_dir(),
                model_mirror=str((cfg.get("network") or {}).get("model_mirror") or "hf-mirror"),
                app_dir=paths.app_dir,
                proc_manager=proc_manager,
                cancel_event=operation.get().cancel_event,
            )
            md_path = write_raw_markdown_and_index(
                corpus_library_dir=lib_dir,
                work=resolved,
                content_type=tr.content_type,
                markdown_body=tr.markdown_body,
                subtitle_source=tr.subtitle_source,
                vad_speech_ratio=tr.vad_speech_ratio,
                transcript_chars=tr.transcript_chars,
                ocr_chars=tr.ocr_chars,
                keyframe_count=len(tr.keyframes),
                media_retained=True,
            )
            new_ctype = tr.content_type
            new_kf = len(tr.keyframes)
            new_md_rel = md_path.relative_to(lib_dir).as_posix()
            did_reextract = True
            tr_meta = {
                "subtitle_source": tr.subtitle_source,
                "vad_speech_ratio": tr.vad_speech_ratio,
                "transcript_chars": tr.transcript_chars,
                "ocr_status": tr.ocr_status,
                "ocr_chars": tr.ocr_chars,
            }

          db.update_media_archive(
            str(record["work_uid"]),
            media_archive_rel_path=rel_arch,
            media_retained=True,
            content_type=new_ctype,
            keyframe_count=new_kf,
            output_md_path=new_md_rel,
            **tr_meta,
          )
        finally:
          if work_lk_held:
            work_lk_held = False
            work_lk.release()
        return JSONResponse(
            {
                "ok": True,
                "work_uid": record["work_uid"],
                "item_id": record["item_id"],
                "canonical_url": canonical_url,
                "media_archive_rel_path": rel_arch,
                "reextracted": did_reextract,
                "content_type": new_ctype,
                "keyframe_count": new_kf,
            }
        )

    @app.post("/api/open_media_dir")
    async def open_media_dir(request: Request) -> JSONResponse:
        arch_dir = config_store.get_media_archive_dir()
        try:
            body = await request.json() if (request.headers.get("content-length") or "0") != "0" else {}
        except Exception:
            body = {}
        sub = str((body or {}).get("rel_path") or "").strip()
        target = arch_dir
        if sub:
            try:
                cand = resolve_safe_subpath(arch_dir, sub)
                target = cand.parent if cand.is_file() else cand
            except PathTraversalError as exc:
                return JSONResponse(status_code=400, content={"error": str(exc)})
        target.mkdir(parents=True, exist_ok=True)
        if os.environ.get("CF_NO_OS_OPEN") != "1":
            try:
                if sys.platform == "win32":
                    os.startfile(str(target))  # type: ignore[attr-defined]
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", str(target)])
                else:
                    subprocess.Popen(["xdg-open", str(target)])
            except Exception as exc:
                return JSONResponse(status_code=500, content={"error": f"打开目录失败：{exc}"})
        return JSONResponse({"ok": True, "dir": str(target)})

    @app.post("/api/singles/capture")
    async def capture_single(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse(status_code=400, content={"error": "请求体必须为合法 JSON。"})
        if not isinstance(payload, dict):
            return _error(400, "INVALID_CAPTURE")
        if payload.get("async_mode") is True or request.query_params.get("async_mode") == "true":
            return await run_in_threadpool(_submit_capture, payload, "single_capture")
        return await run_in_threadpool(_registered, "single_capture", payload, _capture_single_sync, payload)

    def _capture_single_sync(payload: dict[str, Any], *, resume_task_id: str = "") -> JSONResponse:
        try:
            domain = validate_safe_slug(str(payload.get("domain") or "tutorial_skills"), field_name="赛道")
        except PathTraversalError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        if not _acquire_domain_distill(domain):
            return JSONResponse(
                status_code=409,
                content={"error": "当前专题正在执行移动或删除操作，请稍后重试。", "code": "TOPIC_LOCKED"},
            )
        task_id, task_gen = task_state.begin_task(
            "single_capture", "resolving", "正在解析链接与作品信息...", current=1, total=4
        )
        proc_manager.reset_stop()
        task_closed = False
        try:
            raw_url = str(payload.get("url") or "").strip()
            perspective = str(payload.get("perspective") or "domain_lens").strip()
            visual_demo = bool(payload.get("visual_demo", False))
            retain_raw = bool(payload.get("retain_raw_media", False))
            user_note = str(payload.get("user_note") or "").strip()
            local_media = str(payload.get("local_media_path") or "").strip()

            reg = _build_registry()
            adapter = detect_platform_adapter(raw_url, reg)
            parsed = adapter.parse_target(raw_url)

            cfg = config_store.get_internal()
            min_gb = float((cfg.get("server") or {}).get("min_free_disk_gb") or 2.0)
            lib_dir = config_store.get_corpus_library_dir()
            arch_dir = config_store.get_media_archive_dir()
            check_all_target_volumes(lib_dir, paths.tmp_dir, arch_dir, min_free_gb=min_gb)

            md_rel = ""
            kf_count = 0
            arch_rel = ""
            media_to_process: Path | None = Path(local_media) if (local_media and Path(local_media).is_file()) else None
            images_to_process: list[Path] = []
            resolved: WorkMetadata | None = None

            import shutil
            import uuid

            # H04: Resolve real work identity FIRST for short links before computing work_uid or output paths!
            stage_dl_dir = paths.tmp_dir / f"single_dl_{uuid.uuid4().hex[:10]}"
            try:
                if media_to_process is None:
                    task_state.set_progress(
                        task_kind="single_capture",
                        stage="resolving",
                        message="正在解析链接与作品信息...",
                        current=1,
                        total=4,
                        task_id=task_id,
                        generation=task_gen,
                    )
                    try:
                        resolve_url = parsed.canonical_url if parsed.item_id else parsed.raw_url
                        if parsed.platform == "douyin":
                            resolved = adapter.resolve_single(
                                resolve_url,
                                domain=domain,
                                creator_slug="_singles",
                                stop_event=operation.get().cancel_event,
                            )
                        else:
                            resolved = _call_compatible(adapter.resolve_single, resolve_url, domain=domain,
                                                        creator_slug="_singles", cancel_event=operation.get().cancel_event)
                    except ValueError as exc:
                        if "不一致" in str(exc) or "拒绝盲选" in str(exc):
                            return JSONResponse(status_code=409, content={"ok": False, "error": str(exc)})
                        raise
                    except VerificationRequiredError as exc:
                        if operation.get().cancel_event.is_set():
                            if resume_task_id:
                                suspended_store.clear(resume_task_id)
                            raise InterruptedError("任务已被用户停止。")
                        suspended_store.save(
                            task_kind="single_capture",
                            platform=parsed.platform,
                            payload=payload,
                            suspend_reason=str(exc),
                            cursor={"canonical_url": parsed.canonical_url if parsed.item_id else parsed.raw_url, "item_id": parsed.item_id},
                            task_id=resume_task_id,
                        )
                        if parsed.item_id:
                            hint_uid = make_work_uid(parsed.platform, domain, "single", "_singles", parsed.item_id)
                            hint_rec = db.get_by_uid(hint_uid)
                            if hint_rec and hint_rec.get("status") == "completed":
                                task_closed = task_state.finish_task(task_id, task_gen, "waiting_verification", str(exc)) or True
                                return JSONResponse(
                                    status_code=202,
                                    content={
                                        "ok": False,
                                        "status": "waiting_verification",
                                        "work_uid": hint_uid,
                                        "item_id": parsed.item_id,
                                        "canonical_url": parsed.canonical_url,
                                        "message": f"{exc}（已保留上一版已完成记录）",
                                    },
                                )
                            tmp_work = WorkMetadata(
                                platform=parsed.platform,
                                item_id=parsed.item_id,
                                domain=domain,
                                creator_slug="_singles",
                                work_type=parsed.work_type_hint,  # type: ignore[arg-type]
                                canonical_url=parsed.canonical_url,
                                title=str(payload.get("title") or parsed.item_id).strip(),
                                harvest_scope="single",
                                user_note=user_note,
                                single_perspective=perspective,
                                content_type_hint="visual_demo" if visual_demo else "",
                            )
                            ct_tmp = "visual_demo" if visual_demo else ("image_carousel" if tmp_work.work_type == "image" else "speech_standard")
                            uid_tmp = db.upsert_work(tmp_work, status="waiting_verification", content_type=ct_tmp, error_message=str(exc))
                            task_closed = task_state.finish_task(task_id, task_gen, "waiting_verification", str(exc)) or True
                            return JSONResponse(
                                status_code=202,
                                content={
                                    "ok": False,
                                    "status": "waiting_verification",
                                    "work_uid": uid_tmp,
                                    "item_id": parsed.item_id,
                                    "canonical_url": parsed.canonical_url,
                                    "message": str(exc),
                                },
                            )
                        task_closed = task_state.finish_task(task_id, task_gen, "waiting_verification", str(exc)) or True
                        return JSONResponse(
                            status_code=202,
                            content={
                                "ok": False,
                                "status": "waiting_verification",
                                "work_uid": "",
                                "item_id": "",
                                "canonical_url": parsed.raw_url,
                                "message": str(exc),
                            },
                        )

                # H-R2-04: Verify resolved platform & item_id match explicit target BEFORE any download or DB write!
                if resolved is not None and parsed.item_id:
                    if resolved.platform != parsed.platform or str(resolved.item_id).strip() != str(parsed.item_id).strip():
                        return JSONResponse(
                            status_code=409,
                            content={
                                "ok": False,
                                "error": (
                                    f"Fail-Loud：解析返回作品身份与目标不一致"
                                    f"（expected={parsed.platform}:{parsed.item_id}, "
                                    f"actual={resolved.platform}:{resolved.item_id}），已拒绝下载与写入。"
                                ),
                            },
                        )

                real_item_id = str(
                    (resolved.item_id if resolved is not None else "")
                    or parsed.item_id
                    or (media_to_process.stem if media_to_process is not None else "")
                ).strip()
                if not real_item_id or real_item_id == "single_item":
                    return JSONResponse(
                        status_code=422,
                        content={"ok": False, "error": "Fail-Loud：未能解析到真实作品 ID，拒绝写入共用占位身份 single_item。"},
                    )

                real_canonical = str(
                    (resolved.canonical_url if resolved is not None and resolved.canonical_url else "") or parsed.canonical_url
                ).strip()
                if parsed.platform == "douyin" and "/video/" not in real_canonical and "/note/" not in real_canonical and real_item_id.isdigit():
                    wt_eff = resolved.work_type if resolved is not None else parsed.work_type_hint
                    real_canonical = f"https://www.douyin.com/{'note' if wt_eff == 'image' else 'video'}/{real_item_id}"

                work = WorkMetadata(
                    platform=parsed.platform,
                    item_id=real_item_id,
                    domain=domain,
                    creator_slug="_singles",
                    work_type=(resolved.work_type if resolved is not None else parsed.work_type_hint),  # type: ignore[arg-type]
                    canonical_url=real_canonical,
                    title=str((resolved.title if resolved is not None and resolved.title else "") or payload.get("title") or real_item_id).strip(),
                    harvest_scope="single",
                    is_top=bool(resolved.is_top) if resolved is not None else False,
                    publish_ts=int(resolved.publish_ts or 0) if resolved is not None else 0,
                    publish_date=str(resolved.publish_date or "00000000") if resolved is not None else "00000000",
                    duration_sec=float(resolved.duration_sec or 0.0) if resolved is not None else 0.0,
                    source_creator=str(resolved.source_creator or "") if resolved is not None else "",
                    chapters=(resolved.chapters if resolved is not None else []),
                    subtitles=(resolved.subtitles if resolved is not None else []),
                    video_url=(resolved.video_url if resolved is not None else ""),
                    video_urls=(resolved.video_urls if resolved is not None else {}),
                    image_urls=(resolved.image_urls if resolved is not None else []),
                    user_note=user_note,
                    single_perspective=perspective,
                    content_type_hint="visual_demo" if visual_demo else "",
                )
                content_type = "visual_demo" if visual_demo else (
                    "image_carousel" if work.work_type == "image" else "speech_standard"
                )
                existing_uid = make_work_uid(work.platform, work.domain, work.harvest_scope, work.creator_slug, work.item_id)
                existing_rec = db.get_by_uid(existing_uid)
                has_direct_subs = parsed.platform == "youtube" and any(
                    (s.text or "").strip() for s in (work.subtitles or [])
                )

                if media_to_process is None and resolved is not None:
                    try:
                        if work.work_type == "image" and work.image_urls and parsed.platform == "douyin":
                            content_type = "image_carousel"
                            images_to_process = adapter.download_images(
                                work, stage_dl_dir, stop_event=operation.get().cancel_event
                            )
                        elif resolved.video_url and Path(resolved.video_url).is_file():
                            media_to_process = Path(resolved.video_url)
                        elif parsed.platform == "youtube":
                            if has_direct_subs and not visual_demo and not retain_raw:
                                media_to_process = None
                            elif resolved.video_url.startswith(("http://", "https://")):
                                media_to_process = _call_compatible(adapter.download_media, parsed.canonical_url, stage_dl_dir,
                                                                    item_id=work.item_id, cancel_event=operation.get().cancel_event)
                        elif parsed.platform == "douyin" and resolved.video_url.startswith(("http://", "https://")):
                            groups = build_fallback_stream_groups(work, prefer_clear_720p=visual_demo, max_switches=2)
                            if not groups:
                                groups = [[resolved.video_url]]
                            last_dec_err: Exception | None = None
                            tr_override = None
                            target_uid_dy = make_work_uid(work.platform, domain, "single", "_singles", work.item_id)
                            with _get_work_lock(target_uid_dy):
                                for grp in groups:
                                    media_to_process = adapter.download_media(
                                        work,
                                        stage_dl_dir,
                                        candidate_urls=grp,
                                        prefer_clear_720p=visual_demo,
                                        stop_event=operation.get().cancel_event,
                                    )
                                    try:
                                        base_dir = lib_dir / domain / "_singles"
                                        compute = cfg.get("compute") or {}
                                        task_state.set_progress(
                                            task_kind="single_capture",
                                            stage="transcribing",
                                            message=f"正在转译单条作品 {work.item_id}...",
                                            current=3,
                                            total=4,
                                            task_id=task_id,
                                            generation=task_gen,
                                        )
                                        tr_override = process_work_four_tracks(
                                            work,
                                            raw_dir=base_dir / "raw",
                                            keyframes_dir=base_dir / "keyframes" / work.item_id,
                                            images_dir=base_dir / "images" / work.item_id,
                                            media_archive_dir=arch_dir,
                                            tmp_dir=paths.tmp_dir,
                                            visual_demo=visual_demo,
                                            retain_raw_media=retain_raw,
                                            min_free_disk_gb=min_gb,
                                            video_path=media_to_process,
                                            asr_language=str(compute.get("asr_language") or "auto"),
                                            whisper_model=str(compute.get("whisper_model") or "large-v3-turbo"),
                                            device_mode=str(compute.get("device_mode") or "auto"),
                                            model_cache_dir=config_store.get_model_cache_dir(),
                                            model_mirror=str((cfg.get("network") or {}).get("model_mirror") or "hf-mirror"),
                                            app_dir=paths.app_dir,
                                            proc_manager=proc_manager,
                                            cancel_event=operation.get().cancel_event,
                                            progress_cb=_make_media_progress_cb(
                                                "single_capture",
                                                task_id=task_id,
                                                generation=task_gen,
                                                current=3,
                                                total=4,
                                                base_msg=f"正在转译单条作品 {work.item_id}...",
                                            ),
                                        )
                                        last_dec_err = None
                                        break
                                    except MediaDecodeError as dec_exc:
                                        last_dec_err = dec_exc
                                        continue
                                if last_dec_err is not None:
                                    raise last_dec_err
                                if tr_override is not None:
                                    md_path = write_raw_markdown_and_index(
                                        corpus_library_dir=lib_dir,
                                        work=work,
                                        content_type=tr_override.content_type,
                                        markdown_body=tr_override.markdown_body,
                                        subtitle_source=tr_override.subtitle_source,
                                        vad_speech_ratio=tr_override.vad_speech_ratio,
                                        transcript_chars=tr_override.transcript_chars,
                                        ocr_chars=tr_override.ocr_chars,
                                        keyframe_count=len(tr_override.keyframes),
                                        media_retained=bool(tr_override.media_archived_path),
                                    )
                                    md_rel = md_path.relative_to(lib_dir).as_posix()
                                    arch_rel = (
                                        tr_override.media_archived_path.relative_to(arch_dir).as_posix()
                                        if tr_override.media_archived_path
                                        else ""
                                    )
                                    uid = db.upsert_work(
                                        work,
                                        status="completed",
                                        content_type=tr_override.content_type,
                                        subtitle_source=tr_override.subtitle_source,
                                        vad_speech_ratio=tr_override.vad_speech_ratio,
                                        transcript_chars=tr_override.transcript_chars,
                                        ocr_status=tr_override.ocr_status,
                                        ocr_chars=tr_override.ocr_chars,
                                        keyframe_count=len(tr_override.keyframes),
                                        output_md_path=md_rel,
                                        media_archive_rel_path=arch_rel,
                                        media_retained=bool(arch_rel),
                                    )
                            if tr_override is not None:
                                task_closed = task_state.finish_task(task_id, task_gen, "idle", f"单条 {work.item_id} 已完成转译入库（轨道：{tr_override.content_type}）") or True
                                return JSONResponse(
                                    {
                                        "ok": True,
                                        "status": "completed",
                                        "work_uid": uid,
                                        "item_id": work.item_id,
                                        "platform": work.platform,
                                        "canonical_url": work.canonical_url,
                                        "content_type": tr_override.content_type,
                                        "perspective": perspective,
                                        "output_md_path": md_rel,
                                    }
                                )
                    except VerificationRequiredError as exc:
                        if operation.get().cancel_event.is_set():
                            if resume_task_id:
                                suspended_store.clear(resume_task_id)
                            raise InterruptedError("任务已被用户停止。")
                        suspended_store.save(
                            task_kind="single_capture",
                            platform=parsed.platform,
                            payload=payload,
                            suspend_reason=str(exc),
                            cursor={"canonical_url": parsed.canonical_url, "item_id": work.item_id},
                            task_id=resume_task_id,
                        )
                        if existing_rec and existing_rec.get("status") == "completed":
                            task_closed = task_state.finish_task(task_id, task_gen, "waiting_verification", str(exc)) or True
                            return JSONResponse(
                                status_code=202,
                                content={
                                    "ok": False,
                                    "status": "waiting_verification",
                                    "work_uid": existing_uid,
                                    "item_id": work.item_id,
                                    "canonical_url": work.canonical_url,
                                    "message": f"{exc}（已保留上一版已完成记录）",
                                },
                            )
                        uid = db.upsert_work(
                            work,
                            status="waiting_verification",
                            content_type=content_type,
                            error_message=str(exc),
                        )
                        task_closed = task_state.finish_task(task_id, task_gen, "waiting_verification", str(exc)) or True
                        return JSONResponse(
                            status_code=202,
                            content={
                                "ok": False,
                                "status": "waiting_verification",
                                "work_uid": uid,
                                "item_id": work.item_id,
                                "canonical_url": work.canonical_url,
                                "message": str(exc),
                            },
                        )

                if (
                    images_to_process
                    or (media_to_process is not None and media_to_process.is_file())
                    or (has_direct_subs and not visual_demo and not retain_raw)
                ):
                    base_dir = lib_dir / domain / "_singles"
                    compute = cfg.get("compute") or {}
                    target_uid = make_work_uid(work.platform, domain, "single", "_singles", work.item_id)
                    task_state.set_progress(
                        task_kind="single_capture",
                        stage="transcribing",
                        message=f"正在转译单条作品 {work.item_id}...",
                        current=3,
                        total=4,
                        task_id=task_id,
                        generation=task_gen,
                    )
                    with _get_work_lock(target_uid):
                        tr = process_work_four_tracks(
                            work,
                            raw_dir=base_dir / "raw",
                            keyframes_dir=base_dir / "keyframes" / work.item_id,
                            images_dir=base_dir / "images" / work.item_id,
                            media_archive_dir=arch_dir,
                            tmp_dir=paths.tmp_dir,
                            visual_demo=visual_demo,
                            retain_raw_media=retain_raw,
                            min_free_disk_gb=min_gb,
                            video_path=media_to_process,
                            image_paths=images_to_process or None,
                            asr_language=str(compute.get("asr_language") or "auto"),
                            whisper_model=str(compute.get("whisper_model") or "large-v3-turbo"),
                            device_mode=str(compute.get("device_mode") or "auto"),
                            model_cache_dir=config_store.get_model_cache_dir(),
                            model_mirror=str((cfg.get("network") or {}).get("model_mirror") or "hf-mirror"),
                            app_dir=paths.app_dir,
                            proc_manager=proc_manager,
                            cancel_event=operation.get().cancel_event,
                            progress_cb=_make_media_progress_cb(
                                "single_capture",
                                task_id=task_id,
                                generation=task_gen,
                                current=3,
                                total=4,
                                base_msg=f"正在转译单条作品 {work.item_id}...",
                            ),
                        )
                        md_path = write_raw_markdown_and_index(
                            corpus_library_dir=lib_dir,
                            work=work,
                            content_type=tr.content_type,
                            markdown_body=tr.markdown_body,
                            subtitle_source=tr.subtitle_source,
                            vad_speech_ratio=tr.vad_speech_ratio,
                            transcript_chars=tr.transcript_chars,
                            ocr_chars=tr.ocr_chars,
                            keyframe_count=len(tr.keyframes),
                            media_retained=bool(tr.media_archived_path),
                        )
                        content_type = tr.content_type
                        kf_count = len(tr.keyframes)
                        md_rel = md_path.relative_to(lib_dir).as_posix()
                        if tr.media_archived_path:
                            arch_rel = tr.media_archived_path.relative_to(arch_dir).as_posix()
                        uid = db.upsert_work(
                            work,
                            status="completed",
                            content_type=content_type,
                            subtitle_source=tr.subtitle_source,
                            vad_speech_ratio=tr.vad_speech_ratio,
                            transcript_chars=tr.transcript_chars,
                            ocr_status=tr.ocr_status,
                            ocr_chars=tr.ocr_chars,
                            keyframe_count=kf_count,
                            output_md_path=md_rel,
                            media_archive_rel_path=arch_rel,
                            media_retained=bool(arch_rel),
                        )
                    task_closed = task_state.finish_task(task_id, task_gen, "idle", f"单条 {work.item_id} 已完成转译入库（轨道：{content_type}）") or True
                    return JSONResponse(
                        {
                            "ok": True,
                            "status": "completed",
                            "work_uid": uid,
                            "item_id": work.item_id,
                            "platform": work.platform,
                            "canonical_url": work.canonical_url,
                            "content_type": content_type,
                            "perspective": perspective,
                            "output_md_path": md_rel,
                        }
                    )

                # M08: No usable media resolved -> return 422 and NEVER overwrite an existing completed record!
                if existing_rec and existing_rec.get("status") == "completed":
                    return JSONResponse(
                        status_code=422,
                        content={
                            "ok": False,
                            "error": "未获取到可用媒体文件（已保留上一版已完成记录）。",
                            "work_uid": existing_uid,
                            "canonical_url": work.canonical_url,
                        },
                    )
                uid = db.upsert_work(
                    work,
                    status="failed",
                    content_type=content_type,
                    error_message="未获取到可用媒体文件",
                )
                return JSONResponse(
                    status_code=422,
                    content={
                        "ok": False,
                        "status": "failed",
                        "work_uid": uid,
                        "item_id": work.item_id,
                        "canonical_url": work.canonical_url,
                        "error": "未获取到可用媒体文件，请检查链接或完成平台登录。",
                    },
                )
            finally:
                if stage_dl_dir.exists():
                    shutil.rmtree(stage_dl_dir, ignore_errors=True)
        except InterruptedError as exc:
            if resume_task_id:
                suspended_store.clear(resume_task_id)
            task_closed = task_state.finish_task(task_id, task_gen, "stopped", str(exc)) or True
            return JSONResponse(status_code=499, content={"error": str(exc), "status": "stopped"})
        except DiskSpaceLowError as exc:
            task_closed = task_state.finish_task(task_id, task_gen, "error", str(exc)) or True
            return JSONResponse(status_code=507, content={"error": str(exc)})
        except (ValueError, PathTraversalError, NotImplementedError, RuntimeError) as exc:
            task_closed = task_state.finish_task(task_id, task_gen, "error", str(exc)) or True
            return JSONResponse(status_code=400, content={"error": str(exc)})
        finally:
            if not task_closed:
                task_state.finish_task(task_id, task_gen, "idle", "单条采集已结束")
            _release_domain_distill(domain)

    @app.post("/api/creators/harvest")
    async def harvest_creator(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse(status_code=400, content={"error": "请求体必须为合法 JSON。"})
        if not isinstance(payload, dict):
            return _error(400, "INVALID_CAPTURE")
        if payload.get("async_mode") is True or request.query_params.get("async_mode") == "true":
            return await run_in_threadpool(_submit_capture, payload, "creator_harvest")
        return await run_in_threadpool(_registered, "capture_job", payload, _harvest_creator_sync, payload)

    def _derive_safe_creator_slug(
        raw_slug: str,
        raw_name: str,
        parsed_target: Any,
        raw_url: str,
    ) -> str:
        import hashlib

        explicit = (raw_slug or "").strip()
        if explicit:
            return validate_safe_slug(explicit, field_name="创作者")
        platform = str(getattr(parsed_target, "platform", "") or "creator").strip().lower()
        item_id = str(getattr(parsed_target, "item_id", "") or "").strip()
        canon = str(getattr(parsed_target, "canonical_url", "") or raw_url or "").strip()
        digest = hashlib.sha256((f"{platform}:{item_id or canon or raw_url}").encode("utf-8")).hexdigest()[:8]
        display = (raw_name or "").strip()
        if display:
            cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f\s]+', "_", display).strip("._ ")
            if cleaned:
                return validate_safe_slug(f"{cleaned[:32]}_{platform}_{digest}", field_name="创作者")
        if platform == "youtube" and item_id:
            cand = item_id.lstrip("@")
            cand = re.sub(r"[^A-Za-z0-9._-]+", "_", cand).strip("._-")
            if cand:
                return validate_safe_slug(cand[:40] if cand.startswith("yt_") else f"yt_{cand[:36]}", field_name="创作者")
        if platform == "douyin" and "/user/" in canon:
            sec = canon.split("/user/", 1)[1].split("/", 1)[0].strip()
            prefix = re.sub(r"[^A-Za-z0-9]+", "", sec)[:8]
            return validate_safe_slug(f"dy_{prefix}_{digest}" if prefix else f"dy_{digest}", field_name="创作者")
        return validate_safe_slug(f"{re.sub(r'[^a-z0-9]+', '', platform) or 'creator'}_{digest}", field_name="创作者")

    def _harvest_creator_sync(
        payload: dict[str, Any],
        *,
        resume_cursor: dict[str, Any] | None = None,
        resume_task_id: str = "",
    ) -> JSONResponse:
        import shutil
        import uuid

        try:
            domain = validate_safe_slug(str(payload.get("domain") or "tutorial_skills"), field_name="赛道")
        except PathTraversalError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        if not _acquire_domain_distill(domain):
            return JSONResponse(
                status_code=409,
                content={"error": "当前专题正在执行移动或删除操作，请稍后重试。", "code": "TOPIC_LOCKED"},
            )
        task_id, task_gen = task_state.begin_task(
            "creator_harvest", "discovering", "正在扫描创作者主页作品...", current=0, total=0
        )
        proc_manager.reset_stop()
        task_closed = False
        try:
            raw_url = str(payload.get("url") or "").strip()
            since_date = str(payload.get("since_date") or "").strip()
            raw_max = payload.get("max_items")
            max_items = int(raw_max) if raw_max not in (None, "", 0, "0") else None
            force_full_rescan = bool(payload.get("force_full_rescan", False))
            visual_demo = bool(payload.get("visual_demo", False))
            retain_raw = bool(payload.get("retain_raw_media", False))

            reg = _build_registry()
            adapter = detect_platform_adapter(raw_url, reg)
            parsed = adapter.parse_target(raw_url)
            creator_slug = _derive_safe_creator_slug(
                str(payload.get("creator_slug") or ""),
                str(payload.get("creator_name") or ""),
                parsed,
                raw_url,
            )
            cfg = config_store.get_internal()
            compute = cfg.get("compute") or {}
            min_gb = float((cfg.get("server") or {}).get("min_free_disk_gb") or 2.0)
            lib_dir = config_store.get_corpus_library_dir()
            arch_dir = config_store.get_media_archive_dir()
            check_all_target_volumes(lib_dir, paths.tmp_dir, arch_dir, min_free_gb=min_gb)

            cursor = dict(resume_cursor or {})
            discovered: list[WorkMetadata] = [
                deserialize_work_metadata(w) for w in (cursor.get("discovered_works") or []) if isinstance(w, dict)
            ]
            completed_ids: set[str] = {str(x) for x in (cursor.get("completed_item_ids") or [])}
            needs_refresh_ids: set[str] = {str(x) for x in (cursor.get("needs_refresh_ids") or [])}
            stop_reason = str(cursor.get("stop_reason") or "completed")
            discovery_complete = bool(cursor.get("discovery_complete", False))
            resume_page_index = int(cursor.get("resume_page_index") or 0)

            if not discovery_complete:
                tracker = IncrementalStopTracker(
                    threshold=int(payload.get("early_stop_consecutive") or 10),
                    force_full_rescan=force_full_rescan,
                    since_date=since_date,
                    date_stop_consecutive=5,
                    max_items=max_items,
                )
                task_state.set_progress(
                    task_kind="creator_harvest",
                    stage="discovering",
                    message=f"正在扫描创作者 {creator_slug} 主页作品...",
                    current=0,
                    total=0,
                    task_id=task_id,
                    generation=task_gen,
                )
                try:
                    disc = adapter.discover_works(
                        parsed.canonical_url,
                        domain=domain,
                        creator_slug=creator_slug,
                        tracker=tracker,
                        is_completed_fn=lambda iid: db.is_completed(parsed.platform, domain, iid),
                        stop_event=operation.get().cancel_event,
                        start_page_index=resume_page_index,
                        seed_works=discovered,
                    )
                    discovered = _merge_works_preserving_order(discovered, list(disc.works))
                    stop_reason = disc.stop_reason or "completed"
                    discovery_complete = bool(disc.extra.get("discovery_complete", True)) and not stop_reason.startswith("incomplete_")
                    if not discovery_complete and not discovered:
                        raise RuntimeError(disc.stop_message or f"扫描未获取到有效作品（{stop_reason}），请稍后重试。")
                except InterruptedError:
                    if resume_task_id:
                        suspended_store.clear(resume_task_id)
                    raise
                except VerificationRequiredError as exc:
                    if operation.get().cancel_event.is_set():
                        if resume_task_id:
                            suspended_store.clear(resume_task_id)
                        raise InterruptedError("任务已被用户停止。")
                    discovered = _merge_works_preserving_order(discovered, list(exc.partial_works or []))
                    for pw in discovered:
                        pw.domain = domain
                        pw.creator_slug = creator_slug
                        pw.harvest_scope = "creator"
                        ex_uid = make_work_uid(pw.platform, domain, "creator", creator_slug, pw.item_id)
                        ex_rec = db.get_by_uid(ex_uid)
                        if not (ex_rec and ex_rec.get("status") == "completed"):
                            db.upsert_work(pw, status="waiting_verification", error_message=str(exc))
                    suspended_store.save(
                        task_kind="creator_harvest",
                        platform=parsed.platform,
                        payload=payload,
                        suspend_reason=str(exc),
                        cursor={
                            "creator_url": parsed.canonical_url,
                            "canonical_url": parsed.canonical_url,
                            "creator_slug": creator_slug,
                            "discovered_works": [serialize_work_metadata(w) for w in discovered],
                            "completed_item_ids": sorted(completed_ids),
                            "needs_refresh_ids": sorted(needs_refresh_ids),
                            "stop_reason": "waiting_verification",
                            **exc.cursor,
                            "discovery_complete": False,
                        },
                        task_id=resume_task_id,
                    )
                    task_closed = task_state.finish_task(task_id, task_gen, "waiting_verification", str(exc)) or True
                    return JSONResponse(
                        status_code=202,
                        content={
                            "ok": False,
                            "status": "waiting_verification",
                            "creator_slug": creator_slug,
                            "discovered_count": len(discovered),
                            "processed_count": len(completed_ids),
                            "message": str(exc),
                        },
                    )
                except Exception:
                    raise

            base_dir = lib_dir / domain / creator_slug
            processed_ids: list[str] = []
            total_disc = len(discovered)
            for w_idx, work in enumerate(discovered, start=1):
                if operation.get().cancel_event.is_set():
                    if resume_task_id:
                        suspended_store.clear(resume_task_id)
                    raise InterruptedError("任务已被用户停止。")

                if work.item_id in completed_ids:
                    continue
                if not force_full_rescan and db.is_completed(work.platform, domain, work.item_id):
                    completed_ids.add(work.item_id)
                    continue

                work.domain = domain
                work.creator_slug = creator_slug
                work.harvest_scope = "creator"
                task_state.set_progress(
                    task_kind="creator_harvest",
                    stage="harvesting",
                    message=f"正在采集第 {w_idx} / {total_disc} 条作品",
                    current=w_idx,
                    total=total_disc,
                    detail=work.title or work.item_id,
                    task_id=task_id,
                    generation=task_gen,
                )
                stage_dir = paths.tmp_dir / f"harvest_{uuid.uuid4().hex[:10]}"
                try:
                    # H-R2-04 / H06: Re-resolve expired/suspended Douyin work URLs AND strictly verify platform/item_id!
                    if work.platform == "douyin" and work.item_id in needs_refresh_ids:
                        try:
                            fresh = adapter.resolve_single(work.canonical_url, domain=domain, creator_slug=creator_slug,
                                                           stop_event=operation.get().cancel_event)
                        except ValueError as val_exc:
                            if "不一致" in str(val_exc):
                                return JSONResponse(status_code=409, content={"ok": False, "error": str(val_exc)})
                            raise
                        if fresh.platform != work.platform or str(fresh.item_id).strip() != str(work.item_id).strip():
                            return JSONResponse(
                                status_code=409,
                                content={
                                    "ok": False,
                                    "error": (
                                        f"Fail-Loud：恢复刷新返回作品身份不一致"
                                        f"（expected={work.platform}:{work.item_id}, actual={fresh.platform}:{fresh.item_id}），"
                                        "已拒绝下载与覆盖原作品。"
                                    ),
                                },
                            )
                        if fresh.video_url:
                            work.video_url = fresh.video_url
                        if fresh.video_urls:
                            work.video_urls = fresh.video_urls
                        if fresh.image_urls:
                            work.image_urls = fresh.image_urls
                        needs_refresh_ids.discard(work.item_id)

                    # M3-05: Hold work-level lock across ALL media processing + Markdown + DB commit!
                    target_h_uid = make_work_uid(work.platform, domain, "creator", creator_slug, work.item_id)
                    with _get_work_lock(target_h_uid):
                        images_list: list[Path] = []
                        video_path: Path | None = None
                        has_direct_subs = False
                        if work.work_type == "image" and work.image_urls and work.platform == "douyin":
                            images_list = adapter.download_images(work, stage_dir, stop_event=operation.get().cancel_event)
                        elif work.platform == "douyin":
                            groups = build_fallback_stream_groups(work, prefer_clear_720p=visual_demo, max_switches=2)
                            if not groups and work.video_url:
                                groups = [[work.video_url]]
                            if not groups:
                                raise RuntimeError(f"作品 {work.item_id} 缺少可下载媒体直链。")
                            last_err: Exception | None = None
                            for grp in groups:
                                try:
                                    video_path = adapter.download_media(
                                        work,
                                        stage_dir,
                                        candidate_urls=grp,
                                        prefer_clear_720p=visual_demo,
                                        stop_event=operation.get().cancel_event,
                                    )
                                except (VerificationRequiredError, InterruptedError):
                                    raise
                                except Exception as dl_exc:
                                    last_err = dl_exc
                                    continue
                                try:
                                    tr = process_work_four_tracks(
                                        work,
                                        raw_dir=base_dir / "raw",
                                        keyframes_dir=base_dir / "keyframes" / work.item_id,
                                        images_dir=base_dir / "images" / work.item_id,
                                        media_archive_dir=arch_dir,
                                        tmp_dir=paths.tmp_dir,
                                        visual_demo=visual_demo,
                                        retain_raw_media=retain_raw,
                                        min_free_disk_gb=min_gb,
                                        video_path=video_path,
                                        asr_language=str(compute.get("asr_language") or "auto"),
                                        whisper_model=str(compute.get("whisper_model") or "large-v3-turbo"),
                                        device_mode=str(compute.get("device_mode") or "auto"),
                                        model_cache_dir=config_store.get_model_cache_dir(),
                                        model_mirror=str((cfg.get("network") or {}).get("model_mirror") or "hf-mirror"),
                                        app_dir=paths.app_dir,
                                        proc_manager=proc_manager,
                                        cancel_event=operation.get().cancel_event,
                                        progress_cb=_make_media_progress_cb(
                                            "creator_harvest",
                                            task_id=task_id,
                                            generation=task_gen,
                                            current=w_idx,
                                            total=total_disc,
                                            base_msg=f"正在采集第 {w_idx} / {total_disc} 条作品",
                                        ),
                                    )
                                    last_err = None
                                    break
                                except MediaDecodeError as dec_exc:
                                    last_err = dec_exc
                                    continue
                            if last_err is not None:
                                raise last_err
                        elif work.platform == "youtube":
                            # P0-5: YouTube batch subtitle fast-path (skip download & Whisper when subtitles exist)
                            if not work.subtitles and hasattr(adapter, "fetch_subtitles_via_ytdlp"):
                                sub = _normalize_subtitle_fetch_result(_call_compatible(
                                    adapter.fetch_subtitles_via_ytdlp, work.canonical_url, stage_dir / "subs",
                                    cancel_event=operation.get().cancel_event))
                                if sub.status == "auth_required":
                                    raise VerificationRequiredError(sub.error_code)
                                if sub.status == "permanent_unavailable":
                                    raise RuntimeError(sub.error_code)
                                if sub.status not in ("ok", "no_tracks"):
                                    logging.warning("字幕提取失败，旧同步入口将尝试原片转写 %s", sub.error_code)
                                work.subtitles = sub.segments
                            has_direct_subs = any((s.text or "").strip() for s in (work.subtitles or []))
                            if has_direct_subs and not visual_demo and not retain_raw:
                                video_path = None
                            else:
                                video_path = _call_compatible(
                                    adapter.download_media, work.canonical_url, stage_dir, item_id=work.item_id,
                                    cancel_event=operation.get().cancel_event
                                )

                        if images_list or (work.platform != "douyin" and (video_path is not None or (has_direct_subs and not visual_demo and not retain_raw))):
                            tr = process_work_four_tracks(
                                work,
                                raw_dir=base_dir / "raw",
                                keyframes_dir=base_dir / "keyframes" / work.item_id,
                                images_dir=base_dir / "images" / work.item_id,
                                media_archive_dir=arch_dir,
                                tmp_dir=paths.tmp_dir,
                                visual_demo=visual_demo,
                                retain_raw_media=retain_raw,
                                min_free_disk_gb=min_gb,
                                video_path=video_path,
                                image_paths=images_list or None,
                                asr_language=str(compute.get("asr_language") or "auto"),
                                whisper_model=str(compute.get("whisper_model") or "large-v3-turbo"),
                                device_mode=str(compute.get("device_mode") or "auto"),
                                model_cache_dir=config_store.get_model_cache_dir(),
                                model_mirror=str((cfg.get("network") or {}).get("model_mirror") or "hf-mirror"),
                                app_dir=paths.app_dir,
                                proc_manager=proc_manager,
                                cancel_event=operation.get().cancel_event,
                                progress_cb=_make_media_progress_cb(
                                    "creator_harvest",
                                    task_id=task_id,
                                    generation=task_gen,
                                    current=w_idx,
                                    total=total_disc,
                                    base_msg=f"正在采集第 {w_idx} / {total_disc} 条作品",
                                ),
                            )

                        md_path = write_raw_markdown_and_index(
                            corpus_library_dir=lib_dir,
                            work=work,
                            content_type=tr.content_type,
                            markdown_body=tr.markdown_body,
                            subtitle_source=tr.subtitle_source,
                            vad_speech_ratio=tr.vad_speech_ratio,
                            transcript_chars=tr.transcript_chars,
                            ocr_chars=tr.ocr_chars,
                            keyframe_count=len(tr.keyframes),
                            media_retained=bool(tr.media_archived_path),
                        )
                        arch_rel = tr.media_archived_path.relative_to(arch_dir).as_posix() if tr.media_archived_path else ""
                        db.upsert_work(
                            work,
                            status="completed",
                            content_type=tr.content_type,
                            subtitle_source=tr.subtitle_source,
                            vad_speech_ratio=tr.vad_speech_ratio,
                            transcript_chars=tr.transcript_chars,
                            ocr_status=tr.ocr_status,
                            ocr_chars=tr.ocr_chars,
                            keyframe_count=len(tr.keyframes),
                            output_md_path=md_path.relative_to(lib_dir).as_posix(),
                            media_archive_rel_path=arch_rel,
                            media_retained=bool(arch_rel),
                        )
                    completed_ids.add(work.item_id)
                    processed_ids.append(work.item_id)
                except InterruptedError:
                    if resume_task_id:
                        suspended_store.clear(resume_task_id)
                    raise
                except VerificationRequiredError as exc:
                    if operation.get().cancel_event.is_set():
                        if resume_task_id:
                            suspended_store.clear(resume_task_id)
                        raise InterruptedError("任务已被用户停止。")
                    needs_refresh_ids.add(work.item_id)
                    ex_uid = make_work_uid(work.platform, domain, "creator", creator_slug, work.item_id)
                    ex_rec = db.get_by_uid(ex_uid)
                    if not (ex_rec and ex_rec.get("status") == "completed"):
                        db.upsert_work(work, status="waiting_verification", error_message=str(exc))
                    suspended_store.save(
                        task_kind="creator_harvest",
                        platform=parsed.platform,
                        payload=payload,
                        suspend_reason=str(exc),
                        cursor={
                            "creator_url": parsed.canonical_url,
                            "canonical_url": work.canonical_url or parsed.canonical_url,
                            "creator_slug": creator_slug,
                            "discovered_works": [serialize_work_metadata(w) for w in discovered],
                            "completed_item_ids": sorted(completed_ids),
                            "needs_refresh_ids": sorted(needs_refresh_ids),
                            "stop_reason": "waiting_verification",
                            "discovery_complete": True,
                        },
                        task_id=resume_task_id,
                    )
                    task_closed = task_state.finish_task(task_id, task_gen, "waiting_verification", str(exc)) or True
                    return JSONResponse(
                        status_code=202,
                        content={
                            "ok": False,
                            "status": "waiting_verification",
                            "creator_slug": creator_slug,
                            "discovered_count": len(discovered),
                            "processed_count": len(completed_ids),
                            "message": str(exc),
                        },
                    )
                except Exception:
                    raise
                finally:
                    if stage_dir.exists():
                        shutil.rmtree(stage_dir, ignore_errors=True)

            task_closed = task_state.finish_task(task_id, task_gen, "idle", f"创作者 {creator_slug} 采集完成（本轮入库 {len(processed_ids)} 条）") or True
            return JSONResponse(
                {
                    "ok": True,
                    "status": "completed",
                    "creator_slug": creator_slug,
                    "domain": domain,
                    "discovered_count": len(discovered),
                    "processed_count": len(processed_ids),
                    "completed_item_ids": sorted(completed_ids),
                    "stop_reason": stop_reason,
                }
            )
        except InterruptedError as exc:
            if resume_task_id:
                suspended_store.clear(resume_task_id)
            task_closed = task_state.finish_task(task_id, task_gen, "stopped", str(exc)) or True
            return JSONResponse(status_code=499, content={"error": str(exc), "status": "stopped"})
        except DiskSpaceLowError as exc:
            task_closed = task_state.finish_task(task_id, task_gen, "error", str(exc)) or True
            return JSONResponse(status_code=507, content={"error": str(exc)})
        except (ValueError, PathTraversalError, NotImplementedError, RuntimeError) as exc:
            task_closed = task_state.finish_task(task_id, task_gen, "error", str(exc)) or True
            return JSONResponse(status_code=400, content={"error": str(exc)})
        finally:
            if not task_closed:
                task_state.finish_task(task_id, task_gen, "idle", "创作者采集已结束")
            _release_domain_distill(domain)

    def _prepare_single_distill_inputs(
        *,
        cfg: dict[str, Any],
        lib_dir: Path,
        rec: dict[str, Any] | None,
        fallback_ctype: str,
        raw_source_markdown: str,
        perspective_id: str,
        user_note: str,
        domain: str,
    ) -> dict[str, Any]:
        ctype = str(rec.get("content_type") if rec else fallback_ctype) or "speech_standard"
        source_md = str(raw_source_markdown or "")
        keyframes: list[KeyframeRecord] = []
        image_paths: list[Path] = []
        if rec:
            if not source_md.strip():
                rel_md = str(rec.get("output_md_path") or "").strip()
                if rel_md:
                    md_path = resolve_safe_subpath(lib_dir, rel_md)
                    if md_path.is_file():
                        _, source_md = _strip_frontmatter_body(md_path.read_text(encoding="utf-8", errors="replace"))
            keyframes, image_paths = _load_visual_assets_for_work(
                lib_dir,
                str(rec["domain"]),
                str(rec["creator_slug"]),
                str(rec["item_id"]),
            )
        provider = _make_provider(cfg)
        has_vlm = provider.supports_vision()
        n_assets = len(keyframes) + len(image_paths)
        sheet_count = max(1, (n_assets + 3) // 4) if (has_vlm and ctype in ("visual_demo", "visual_only", "image_carousel") and n_assets > 0) else 0
        dom_meta = config_store.get_domain(domain) or {}
        lens = get_lens_for_domain(lib_dir / domain, str(dom_meta.get("lens_id") or "coding_ai"))
        output_lang = str((cfg.get("compute") or {}).get("output_language") or "zh-CN")
        full_prompt = (
            lens.build_single_prompt(
                perspective_id,
                user_note=user_note,
                content_type=ctype,
                output_language=output_lang,
            )
            + "\n\n【原始素材】\n"
            + source_md
        )
        planned_out = 1500 if (has_vlm and sheet_count > 0) else 1200
        return {
            "content_type": ctype,
            "source_markdown": source_md,
            "text_chars": len(source_md),
            "prompt_chars": len(full_prompt),
            "keyframes": keyframes,
            "image_paths": image_paths,
            "image_sheet_count": sheet_count,
            "planned_output_tokens": planned_out,
            "vlm_enabled": has_vlm,
            "vlm_blocked": bool(ctype == "visual_only" and (not has_vlm or n_assets == 0)),
            "missing_text": bool(
                ctype in ("speech_standard", "visual_demo", "image_carousel")
                and not source_md.strip()
                and not (has_vlm and ctype == "image_carousel" and image_paths)
            ),
        }

    @app.post("/api/distill/estimate")
    async def estimate_distill(request: Request) -> JSONResponse:
        payload = await request.json()
        cfg = config_store.get_internal()
        provider = _make_provider(cfg)
        work_uid = str(payload.get("work_uid") or "").strip()
        domain = validate_safe_slug(str(payload.get("domain") or "coding_ai"), field_name="专题")
        ctype = str(payload.get("content_type") or "speech_standard")
        perspective_id = str(payload.get("perspective") or "domain_lens")
        user_note = str(payload.get("user_note") or "")
        if work_uid:
            rec = db.get_by_uid(work_uid)
            if rec is None:
                return JSONResponse(status_code=404, content={"error": f"未找到指定作品记录（work_uid={work_uid!r}）。"})
            try:
                prep = _prepare_single_distill_inputs(
                    cfg=cfg,
                    lib_dir=config_store.get_corpus_library_dir(),
                    rec=rec,
                    fallback_ctype=ctype,
                    raw_source_markdown=str(payload.get("source_markdown") or ""),
                    perspective_id=perspective_id,
                    user_note=user_note,
                    domain=str(rec.get("domain") or domain),
                )
            except PathTraversalError as exc:
                return JSONResponse(status_code=403, content={"error": str(exc)})
            est = provider.estimate_tokens_and_cost(
                text_chars=prep["prompt_chars"],
                image_sheet_count=prep["image_sheet_count"],
                output_tokens=prep["planned_output_tokens"],
            )
            return JSONResponse(
                {
                    "estimate": est.to_dict(),
                    "vlm_enabled": prep["vlm_enabled"],
                    "vlm_blocked": prep["vlm_blocked"],
                    "missing_text": prep["missing_text"],
                    "content_type": prep["content_type"],
                    "text_chars": prep["text_chars"],
                    "image_sheet_count": prep["image_sheet_count"],
                }
            )
        text_chars = int(payload.get("text_chars") or 2000)
        image_sheet_count = int(payload.get("image_sheet_count") or 0)
        out_tokens = int(payload.get("output_tokens") or (1500 if image_sheet_count > 0 and provider.supports_vision() else 1200))
        est = provider.estimate_tokens_and_cost(
            text_chars=text_chars,
            image_sheet_count=image_sheet_count,
            output_tokens=out_tokens,
        )
        vlm_on = provider.supports_vision()
        return JSONResponse(
            {
                "estimate": est.to_dict(),
                "vlm_enabled": vlm_on,
                "vlm_blocked": bool(ctype == "visual_only" and not vlm_on),
                "missing_text": False,
                "content_type": ctype,
                "text_chars": text_chars,
                "image_sheet_count": image_sheet_count,
            }
        )

    @app.post("/api/distill/run_single")
    async def run_distill_single(request: Request) -> JSONResponse:
        payload = await request.json()
        return await run_in_threadpool(_registered, "distill_single", payload, _run_distill_single_sync, payload)

    def _run_distill_single_sync(payload: dict[str, Any]) -> JSONResponse:
        cfg = config_store.get_internal()
        provider = _make_provider(cfg)
        domain = validate_safe_slug(str(payload.get("domain") or "tutorial_skills"), field_name="赛道")
        if not _acquire_domain_distill(domain):
            return JSONResponse(
                status_code=409,
                content={"error": "当前专题正在执行移动或删除操作，请稍后重试。", "code": "TOPIC_LOCKED"},
            )
        proc_manager.reset_stop()
        try:
            return _run_distill_single_impl(payload, cfg=cfg, provider=provider, domain=domain)
        finally:
            _release_domain_distill(domain)

    def _run_distill_single_impl(
        payload: dict[str, Any],
        *,
        cfg: dict[str, Any],
        provider: OpenAICompatibleProvider,
        domain: str,
    ) -> JSONResponse:
        dom_meta = config_store.get_domain(domain) or {}
        lib_dir = config_store.get_corpus_library_dir()
        lens = get_lens_for_domain(
            lib_dir / domain,
            str(dom_meta.get("lens_id") or "tutorial_skills"),
        )
        content_type = str(payload.get("content_type") or "speech_standard")
        work_uid = str(payload.get("work_uid") or "").strip()
        item_id = str(payload.get("item_id") or "").strip()

        # M01: Independently validate every explicitly provided identifier (missing -> 404, ambiguous/conflict -> 409)
        keyframes: list[KeyframeRecord] = []
        image_paths: list[Path] = []
        record: dict[str, Any] | None = None
        if work_uid or item_id:
            rec_uid = db.get_by_uid(work_uid) if work_uid else None
            if work_uid and rec_uid is None:
                return JSONResponse(status_code=404, content={"error": f"未找到指定作品记录（work_uid={work_uid!r}）。"})
            rec_item = None
            if item_id:
                try:
                    rec_item = db.get_by_item_id(item_id, domain=domain)
                except ValueError as exc:
                    return JSONResponse(status_code=409, content={"error": str(exc)})
                if rec_item is None:
                    return JSONResponse(status_code=404, content={"error": f"未找到指定作品记录（item_id={item_id!r}）。"})
            if work_uid and item_id and rec_uid and rec_item and rec_uid["work_uid"] != rec_item["work_uid"]:
                return JSONResponse(status_code=409, content={"error": "work_uid 与 item_id 指向不同记录。"})
            record = rec_uid if work_uid else rec_item
        if record:
            if str(record.get("domain") or "") != domain:
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": f"专题冲突：数据库记录归属 {record.get('domain')}，与请求专题 {domain} 不一致。",
                        "code": "IDENTITY_MISMATCH",
                    },
                )
            fresh_rec = db.get_by_uid(str(record["work_uid"]))
            if fresh_rec is None or str(fresh_rec.get("domain") or "") != domain:
                return JSONResponse(
                    status_code=409,
                    content={"error": "作品记录已被移动或删除，请刷新列表后重试。", "code": "IDENTITY_MISMATCH"},
                )
            record = fresh_rec
        # H01: Lock authoritative track from DB when record is linked; reject conflicting client overrides!
        if record:
            db_ctype = str(record.get("content_type") or content_type)
            requested_ctype = str(payload.get("content_type") or "").strip()
            if requested_ctype and requested_ctype != db_ctype:
                return JSONResponse(
                    status_code=409,
                    content={"error": f"轨道冲突：数据库记录为 {db_ctype}，拒绝按 {requested_ctype} 覆盖拆解。"},
                )
            content_type = db_ctype
            base_dir = (
                lib_dir / str(record["domain"]) / "_singles"
                if record["harvest_scope"] == "single"
                else lib_dir / str(record["domain"]) / str(record["creator_slug"])
            )
            kf_dir = base_dir / "keyframes" / str(record["item_id"])
            if kf_dir.is_dir():
                for idx, p in enumerate(sorted(kf_dir.glob("*.jpg")), start=1):
                    m_ms = re.search(r"_(\d+)ms\.jpg$", p.name)
                    ts_sec = float(int(m_ms.group(1))) / 1000.0 if m_ms else float(idx - 1)
                    keyframes.append(KeyframeRecord(index=idx, timestamp_sec=ts_sec, path=p, change_score=1.0, dhash_int=0))
            img_dir = base_dir / "images" / str(record["item_id"])
            if img_dir.is_dir():
                image_paths = sorted(p for p in img_dir.iterdir() if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"))

        import uuid

        sheet_dir = paths.tmp_dir / "contact_sheets" / (
            f"{re.sub(r'[^A-Za-z0-9_-]', '_', str(record['work_uid']))}_{uuid.uuid4().hex[:6]}"
            if record
            else f"ad_hoc_{uuid.uuid4().hex[:6]}"
        )
        source_markdown = str(payload.get("source_markdown") or "")
        if record and not source_markdown.strip():
            rel_md = str(record.get("output_md_path") or "").strip()
            if rel_md:
                try:
                    md_path = resolve_safe_subpath(lib_dir, rel_md)
                    if md_path.is_file():
                        _, source_markdown = _strip_frontmatter_body(md_path.read_text(encoding="utf-8", errors="replace"))
                except PathTraversalError:
                    pass

        try:
            res = distill_single_work_mode_a(
                cancel_event=operation.get().cancel_event,
                provider=provider,
                lens=lens,
                content_type=content_type,
                perspective_id=str(payload.get("perspective") or "domain_lens"),
                source_markdown=source_markdown,
                keyframes=keyframes,
                image_paths=image_paths,
                contact_sheet_dir=sheet_dir,
                user_note=str(payload.get("user_note") or ""),
                output_language=str((cfg.get("compute") or {}).get("output_language") or "zh-CN"),
            )
            saved_rel_path = ""
            if record and str(res.get("markdown") or "").strip():
                safe_dom = validate_safe_slug(str(record["domain"]), field_name="专题")
                safe_iid = validate_safe_slug(str(record["item_id"]), field_name="作品ID")
                pdate = str(record.get("publish_date") or "00000000").strip() or "00000000"
                out_dir = lib_dir / safe_dom / "_singles" / "distilled"
                out_dir.mkdir(parents=True, exist_ok=True)
                out_file = out_dir / f"{pdate}_{safe_iid}_精拆笔记.md"
                fm = yaml.safe_dump(
                    {
                        "work_uid": str(record["work_uid"]),
                        "item_id": safe_iid,
                        "domain": safe_dom,
                        "title": str(record.get("title") or safe_iid),
                        "content_type": content_type,
                        "perspective": str(payload.get("perspective") or "domain_lens"),
                        "distilled_at": datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M"),
                    },
                    allow_unicode=True,
                    sort_keys=False,
                ).strip()
                out_file.write_text(
                    f"---\n{fm}\n---\n\n# {record.get('title') or safe_iid}\n\n{str(res['markdown']).strip()}\n",
                    encoding="utf-8",
                )
                saved_rel_path = out_file.relative_to(lib_dir).as_posix()
            return JSONResponse({"ok": True, "saved_rel_path": saved_rel_path, **res})
        except VisualModelRequiredError as exc:
            return JSONResponse(status_code=422, content={"error": str(exc), "code": "VLM_REQUIRED"})
        except OutputTruncatedError as exc:
            cost_val = _record_truncation_cost(
                paths.checkpoints_dir,
                kind="single_distill",
                domain=domain,
                exc=exc,
                ref_id=str((record or {}).get("work_uid") or item_id or ""),
            )
            return JSONResponse(
                status_code=422,
                content={
                    "error": str(exc),
                    "code": "OUTPUT_TRUNCATED",
                    "finish_reason": exc.finish_reason,
                    "actual_cost_usd": cost_val,
                    "incurred": bool(exc.incurred),
                },
            )
        except CostLimitExceededError as exc:
            return JSONResponse(status_code=402, content={"error": str(exc), "code": "COST_LIMIT"})
        except (ValueError, RuntimeError) as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})

    def _load_visual_assets_for_work(lib_dir: Path, domain: str, creator_slug: str, item_id: str) -> tuple[list[KeyframeRecord], list[str]]:
        base_dir = lib_dir / domain / ("_singles" if creator_slug == "_singles" else creator_slug)
        kfs: list[KeyframeRecord] = []
        kf_dir = base_dir / "keyframes" / item_id
        if kf_dir.is_dir():
            for idx, p in enumerate(sorted(kf_dir.glob("*.jpg")), start=1):
                m_ms = re.search(r"_(\d+)ms\.jpg$", p.name)
                ts_sec = float(int(m_ms.group(1))) / 1000.0 if m_ms else float(idx - 1)
                kfs.append(KeyframeRecord(index=idx, timestamp_sec=ts_sec, path=p, change_score=1.0, dhash_int=0))
        imgs: list[str] = []
        img_dir = base_dir / "images" / item_id
        if img_dir.is_dir():
            imgs = [
                str(p)
                for p in sorted(img_dir.iterdir())
                if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")
            ]
        return kfs, imgs

    def _strip_frontmatter_body(raw_txt: str) -> tuple[dict[str, Any], str]:
        fm: dict[str, Any] = {}
        body = (raw_txt or "").strip()
        if body.startswith("---"):
            end_idx = body.find("\n---", 3)
            if end_idx > 0:
                parsed_fm = yaml.safe_load(body[3:end_idx]) or {}
                if isinstance(parsed_fm, dict):
                    fm = parsed_fm
                body = body[end_idx + 4 :].strip()
        return fm, body

    def _collect_domain_creators_for_distill(domain: str) -> list[dict[str, Any]]:
        lib_dir = config_store.get_corpus_library_dir()
        domain_dir = lib_dir / domain
        creator_map: dict[str, list[dict[str, Any]]] = {}

        # 回扫磁盘上的历史 Markdown 时也要排除永久跳过项，包括首千条之外的记录。
        with db.transaction() as con:
            skipped = {(r[0], r[1]) for r in con.execute(
                "SELECT creator_slug,item_id FROM works WHERE domain=? AND harvest_scope='creator' "
                "AND status='skipped_permanent'", (domain,))}
            rows = db.list_works_in_tx(con, domain=domain, harvest_scope="creator", limit=1000)
        for row in rows:
            if row.get("status") == "skipped_permanent":
                continue
            cslug = str(row.get("creator_slug") or "").strip()
            if not cslug or cslug == "_singles":
                continue
            md_body = ""
            rel_md = str(row.get("output_md_path") or "")
            if rel_md:
                cand = lib_dir / rel_md
                if cand.is_file():
                    _, md_body = _strip_frontmatter_body(cand.read_text(encoding="utf-8", errors="replace"))
            cstatus = str(row.get("content_status") or "pending")
            missing_body = bool(cstatus == "ready" and not md_body.strip())
            kfs, imgs = _load_visual_assets_for_work(lib_dir, domain, cslug, str(row["item_id"]))
            n_vis = len(kfs) + len(imgs)
            creator_map.setdefault(cslug, []).append(
                {
                    "item_id": str(row["item_id"]),
                    "publish_date": str(row.get("publish_date") or "00000000"),
                    "title": str(row.get("title") or row["item_id"]),
                    "content_status": cstatus,
                    "content_type": str(row.get("content_type") or "speech_standard"),
                    "text": md_body,
                    "total_chars": len(md_body),
                    "visual_asset_count": n_vis,
                    "contact_sheet_count": ((n_vis + 3) // 4) if n_vis > 0 else 0,
                    "missing_body": missing_body,
                    "keyframes": kfs,
                    "image_paths": imgs,
                }
            )

        if domain_dir.is_dir():
            for sub in sorted(domain_dir.iterdir()):
                if not sub.is_dir() or sub.name.startswith("_") or sub.name == "_singles":
                    continue
                raw_dir = sub / "raw"
                if not raw_dir.is_dir():
                    continue
                existing_ids = {it["item_id"] for it in creator_map.get(sub.name, [])}
                for md_file in sorted(raw_dir.glob("*.md")):
                    raw_txt = md_file.read_text(encoding="utf-8", errors="replace")
                    fm, body = _strip_frontmatter_body(raw_txt)
                    iid = str(fm.get("item_id") or md_file.stem)
                    if (iid in existing_ids or (sub.name, iid) in skipped
                            or fm.get("status") == "skipped_permanent"):
                        continue
                    cstatus = str(fm.get("content_status") or "ready")
                    kfs, imgs = _load_visual_assets_for_work(lib_dir, domain, sub.name, iid)
                    n_vis = len(kfs) + len(imgs)
                    creator_map.setdefault(sub.name, []).append(
                        {
                            "item_id": iid,
                            "publish_date": str(fm.get("publish_date") or "00000000"),
                            "title": str(fm.get("title") or md_file.stem),
                            "content_status": cstatus,
                            "content_type": str(fm.get("content_type") or "speech_standard"),
                            "text": body,
                            "total_chars": len(body),
                            "visual_asset_count": n_vis,
                            "contact_sheet_count": ((n_vis + 3) // 4) if n_vis > 0 else 0,
                            "missing_body": bool(cstatus == "ready" and not body.strip()),
                            "keyframes": kfs,
                            "image_paths": imgs,
                        }
                    )

        summaries: list[dict[str, Any]] = []
        for cslug, items_list in sorted(creator_map.items()):
            card_path = domain_dir / cslug / "distilled" / f"{cslug}_方法论与信号卡片.md"
            has_card = card_path.is_file()
            card_latest = ""
            covered_ids: set[str] = set()
            snapshot_ids: set[str] = set()
            excluded_ids: set[str] = set()
            if has_card:
                raw_card = card_path.read_text(encoding="utf-8", errors="replace")
                meta, _ = parse_card_frontmatter(raw_card)
                card_latest = str(meta.get("latest_publish_date") or "")
                if isinstance(meta.get("covered_item_ids"), list):
                    covered_ids.update(str(x).strip() for x in meta["covered_item_ids"] if str(x).strip())
                else:
                    # M3-02: Only fall back to scanning incremental log IDs for legacy cards lacking covered_item_ids!
                    for m_id in re.finditer(r"关联原作品 ID[：:]\s*(.+)", raw_card):
                        for part in m_id.group(1).split(","):
                            tok = part.strip()
                            if tok and tok != "无":
                                covered_ids.add(tok)
                # M-R2-02: Keep snapshot_item_ids & excluded_item_ids STRICTLY separate from covered_ids!
                if isinstance(meta.get("snapshot_item_ids"), list):
                    snapshot_ids.update(str(x).strip() for x in meta["snapshot_item_ids"] if str(x).strip())
                if isinstance(meta.get("excluded_item_ids"), list):
                    excluded_ids.update(str(x).strip() for x in meta["excluded_item_ids"] if str(x).strip())
            snapshot_ids -= covered_ids
            excluded_ids -= covered_ids
            ready = [it for it in items_list if is_item_ready(it)]
            unprocessed_ids = (
                sorted(str(it["item_id"]) for it in ready if str(it.get("item_id") or "") and str(it["item_id"]) not in covered_ids)
                if has_card
                else sorted(str(it["item_id"]) for it in ready if str(it.get("item_id") or ""))
            )
            summaries.append(
                {
                    "creator_slug": cslug,
                    "has_card": has_card,
                    "card_latest_date": card_latest,
                    "covered_item_ids": sorted(covered_ids),
                    "snapshot_item_ids": sorted(snapshot_ids),
                    "excluded_item_ids": sorted(excluded_ids),
                    "unprocessed_item_ids": unprocessed_ids,
                    "deep_read_count": len(covered_ids),
                    "snapshot_count": len(snapshot_ids),
                    "excluded_count": len(excluded_ids),
                    "unprocessed_count": len(unprocessed_ids),
                    "total_count": len(items_list),
                    "ready_count": len(ready),
                    "items": items_list,
                }
            )
        return summaries

    def _select_creators_for_mode(
        all_creators: list[dict[str, Any]],
        *,
        mode: str,
        creator_slug: str = "",
    ) -> list[dict[str, Any]]:
        selected: list[dict[str, Any]] = []
        for info in all_creators:
            if mode == "specific_creator":
                if creator_slug and info["creator_slug"] == creator_slug:
                    selected.append({**info, "incremental_from_date": "", "allow_compensation": False})
            elif mode == "new_creators":
                if not info["has_card"] and info["ready_count"] > 0:
                    selected.append({**info, "incremental_from_date": "", "allow_compensation": False})
            else:  # incremental
                card_date = info["card_latest_date"]
                covered_ids = set(info.get("covered_item_ids") or [])
                if not info["has_card"]:
                    if info["ready_count"] > 0:
                        selected.append({**info, "incremental_from_date": "", "allow_compensation": False})
                else:
                    # H07 / M-R2-02: Include strictly newer dates AND any ready item not yet in covered_item_ids
                    # (same-day late arrivals, snapshot items, or excluded items pending compensation).
                    newer = [
                        it
                        for it in info["items"]
                        if (
                            str(it.get("publish_date") or "00000000") > card_date
                            or (
                                is_item_ready(it)
                                and bool(covered_ids)
                                and str(it.get("item_id") or "") not in covered_ids
                            )
                        )
                    ]
                    if newer:
                        has_older_comp = any(str(it.get("publish_date") or "00000000") < card_date for it in newer)
                        selected.append({**info, "incremental_from_date": card_date, "allow_compensation": has_older_comp, "items": newer})
        return selected

    def _load_json_strict(path: Path, label: str) -> dict[str, Any] | None:
        import json as _json
        import math as _math

        if not path.is_file():
            return None

        def _reject_const(tok: str) -> Any:
            raise ValueError(f"非有限 JSON 常量: {tok}")

        try:
            data = _json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject_const)
        except Exception as exc:
            raise ValueError(f"Fail-Loud：{label} 文件损坏（{path.name}）：{exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"Fail-Loud：{label} 格式非法（须为 JSON 对象）：{path.name}")
        # M3-06: Validate ledger field types strictly so bad types return HTTP 400 instead of 500!
        if "total_cost_usd" in data and data["total_cost_usd"] is not None:
            tc = data["total_cost_usd"]
            if isinstance(tc, bool) or not isinstance(tc, (int, float)) or not _math.isfinite(float(tc)) or float(tc) < 0:
                raise ValueError(f"Fail-Loud：{label} 的 total_cost_usd 非法（{tc!r}）：{path.name}")
        if "completed_batches" in data and data["completed_batches"] is not None:
            if not isinstance(data["completed_batches"], dict):
                raise ValueError(f"Fail-Loud：{label} 的 completed_batches 须为字典：{path.name}")
        for bk in ("budget_exhausted", "committed", "planned_only"):
            if bk in data and data[bk] is not None and not isinstance(data[bk], bool):
                raise ValueError(f"Fail-Loud：{label} 的 {bk} 须为布尔值：{path.name}")
        if "locked_entries" in data and data["locked_entries"] is not None:
            if not isinstance(data["locked_entries"], list) or not all(isinstance(x, dict) for x in data["locked_entries"]):
                raise ValueError(f"Fail-Loud：{label} 的 locked_entries 须为对象列表：{path.name}")
        return data

    def _save_json_atomic(path: Path, data: dict[str, Any]) -> None:
        import json as _json

        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(_json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    # H-R2-03: Physically isolate parent, child, and explicit checkpoint namespaces!
    def _parent_ckpt_path(job_id: str) -> Path:
        return paths.checkpoints_dir / "parents" / f"{job_id}.json"

    def _child_ckpt_dir(job_id: str) -> Path:
        return paths.checkpoints_dir / "children" / job_id

    def _explicit_ckpt_dir() -> Path:
        return paths.checkpoints_dir / "explicit"

    def _acquire_distill_locks(lock_keys: list[str]) -> bool:
        unique_keys = list(dict.fromkeys(lock_keys))
        with batch_jobs_lock:
            if any(k in active_distill_locks for k in unique_keys):
                return False
            active_distill_locks.update(unique_keys)
            return True

    def _release_distill_locks(lock_keys: list[str]) -> None:
        with batch_jobs_lock:
            for k in lock_keys:
                active_distill_locks.discard(k)

    def _find_legacy_checkpoints(job_id: str) -> list[Path]:
        """Scan legacy flat checkpoint directory for pre-upgrade job.json / job_*.json files (H-R2-02)."""
        root = paths.checkpoints_dir
        if not root.is_dir():
            return []
        hits: list[Path] = []
        exact = root / f"{job_id}.json"
        if exact.is_file():
            hits.append(exact)
        for p in sorted(root.glob(f"{job_id}_*.json")):
            if p.is_file() and p not in hits:
                hits.append(p)
        return hits

    def _migrate_or_block_legacy_parent(
        *,
        job_id: str,
        domain: str,
        mode: str,
        creator_slug: str,
        batch_size: int,
        all_by_slug: dict[str, dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Migrate legacy flat checkpoints into isolated parents/children layout or fail-loud if ambiguous (H-R2-02)."""
        import shutil as _shutil

        p_path = _parent_ckpt_path(job_id)
        if p_path.is_file():
            return _load_json_strict(p_path, "父任务账本")

        legacy_files = _find_legacy_checkpoints(job_id)
        if not legacy_files:
            return None

        legacy_parent: dict[str, Any] | None = None
        legacy_children: dict[str, dict[str, Any]] = {}
        parent_only_cost = 0.0
        children_cost_sum = 0.0
        any_exhausted = False
        ambiguous_files: list[str] = []

        for lf in legacy_files:
            data = _load_json_strict(lf, "旧版 checkpoint")
            if data is None:
                continue
            c_cost = float(data.get("total_cost_usd") or 0.0)
            c_ex = data.get("budget_exhausted") is True
            c_done = len(data.get("completed_batches") or {})
            if c_ex:
                any_exhausted = True

            if lf.name == f"{job_id}__parent.json":
                legacy_parent = data
                parent_only_cost = max(parent_only_cost, c_cost)
                continue

            # M3-01: Sum independent child costs separately from parent aggregate to prevent double counting!
            children_cost_sum += c_cost
            inferred_slug = str(data.get("creator_slug") or "").strip()
            if not inferred_slug:
                if lf.name.startswith(f"{job_id}__"):
                    inferred_slug = lf.stem[len(f"{job_id}__") :]
                elif lf.name.startswith(f"{job_id}_"):
                    inferred_slug = lf.stem[len(f"{job_id}_") :]
                elif creator_slug:
                    inferred_slug = creator_slug
            if inferred_slug and inferred_slug in all_by_slug:
                dst = _child_ckpt_dir(job_id) / f"{inferred_slug}.json"
                dst.parent.mkdir(parents=True, exist_ok=True)
                if not dst.is_file():
                    _shutil.copy2(lf, dst)
                legacy_children[inferred_slug] = data
            elif c_ex or c_cost > 0 or c_done > 0:
                ambiguous_files.append(lf.name)

        legacy_cost_total = round(max(parent_only_cost, children_cost_sum), 6)

        if any_exhausted:
            migrated_exhausted = {
                "job_id": job_id,
                "domain": str((legacy_parent or {}).get("domain") or domain),
                "mode": str((legacy_parent or {}).get("mode") or mode),
                "batch_size": int((legacy_parent or {}).get("batch_size") or batch_size),
                "request_params": {
                    "domain": str((legacy_parent or {}).get("domain") or domain),
                    "mode": str((legacy_parent or {}).get("mode") or mode),
                    "creator_slug": creator_slug,
                    "batch_size": int((legacy_parent or {}).get("batch_size") or batch_size),
                },
                "locked_entries": list((legacy_parent or {}).get("locked_entries") or []),
                "migrated_legacy_cost_usd": round(legacy_cost_total, 6),
                "total_cost_usd": round(legacy_cost_total, 6),
                "budget_exhausted": True,
                "committed": False,
                "migrated_from_legacy": True,
            }
            _save_json_atomic(p_path, migrated_exhausted)
            return migrated_exhausted

        if ambiguous_files:
            raise ValueError(
                f"CONFLICT:检测到旧版未归属 checkpoint（{', '.join(ambiguous_files)}，累计费用 ${legacy_cost_total:.6f}），"
                "无法无歧义自动迁移，拒绝静默新建账本重复计费。"
            )

        if legacy_parent is not None:
            legacy_parent.setdefault(
                "request_params",
                {
                    "domain": str(legacy_parent.get("domain") or domain),
                    "mode": str(legacy_parent.get("mode") or mode),
                    "creator_slug": creator_slug,
                    "batch_size": int(legacy_parent.get("batch_size") or batch_size),
                },
            )
            legacy_parent["migrated_legacy_cost_usd"] = round(legacy_cost_total, 6)
            legacy_parent["total_cost_usd"] = round(legacy_cost_total, 6)
            legacy_parent["migrated_from_legacy"] = True
            _save_json_atomic(p_path, legacy_parent)
            return legacy_parent

        # Unambiguous legacy child files exist without a parent ledger -> migrate with locked entries
        if legacy_children:
            locked_migrated = []
            for cslug, cdata in sorted(legacy_children.items()):
                info = all_by_slug.get(cslug)
                if not info:
                    continue
                locked_migrated.append(
                    {
                        "creator_slug": cslug,
                        "incremental_from_date": "",
                        "allow_compensation": False,
                        "preserve_fusion_watermark": "",
                        "item_ids": [str(it.get("item_id") or "") for it in info["items"]],
                        "total_batches": len(cdata.get("completed_batches") or {}),
                        "expected_fingerprint": str(cdata.get("fingerprint") or ""),
                    }
                )
            migrated_parent = {
                "job_id": job_id,
                "domain": domain,
                "mode": mode,
                "batch_size": batch_size,
                "request_params": {
                    "domain": domain,
                    "mode": mode,
                    "creator_slug": creator_slug,
                    "batch_size": batch_size,
                },
                "locked_entries": locked_migrated,
                "migrated_legacy_cost_usd": round(legacy_cost_total, 6),
                "total_cost_usd": round(legacy_cost_total, 6),
                "budget_exhausted": False,
                "committed": False,
                "migrated_from_legacy": True,
            }
            _save_json_atomic(p_path, migrated_parent)
            return migrated_parent
        return None

    def _summarize_parent_progress(job_id: str, locked_creators: list[dict[str, Any]], *, legacy_floor: float = 0.0) -> tuple[float, int, int, bool]:
        total_cost = 0.0
        completed_batches = 0
        total_batches = 0
        any_exhausted = False
        c_dir = _child_ckpt_dir(job_id)
        for c_entry in locked_creators:
            cslug = str(c_entry.get("creator_slug") or "")
            total_batches += int(c_entry.get("total_batches") or 0)
            ck = _load_json_strict(c_dir / f"{cslug}.json", "子任务 checkpoint")
            if ck:
                total_cost += float(ck.get("total_cost_usd") or 0.0)
                completed_batches += len(ck.get("completed_batches") or {})
                if ck.get("budget_exhausted") is True:
                    any_exhausted = True
        return round(max(total_cost, legacy_floor), 6), completed_batches, total_batches, any_exhausted

    def _summarize_parent_progress_safe(
        job_id: str,
        locked_creators: list[dict[str, Any]],
        *,
        legacy_floor: float = 0.0,
        fallback_cost: float = 0.0,
    ) -> tuple[float, int, int, bool]:
        """Safe progress summary for exception handlers so a corrupt child ledger never triggers HTTP 500 (M3-06)."""
        try:
            return _summarize_parent_progress(job_id, locked_creators, legacy_floor=legacy_floor)
        except ValueError:
            tot_b = sum(int(e.get("total_batches") or 0) for e in locked_creators)
            return round(max(legacy_floor, fallback_cost), 6), 0, tot_b, False

    def _parse_batch_size(raw_val: Any) -> int:
        if raw_val is None or raw_val == "":
            return 2
        if isinstance(raw_val, bool):
            raise ValueError("Fail-Loud：batch_size 不能为布尔值。")
        if isinstance(raw_val, int):
            if raw_val <= 0:
                raise ValueError("Fail-Loud：batch_size 必须为正整数。")
            return raw_val
        if isinstance(raw_val, str) and raw_val.strip().isdigit():
            v = int(raw_val.strip())
            if v <= 0:
                raise ValueError("Fail-Loud：batch_size 必须为正整数。")
            return v
        raise ValueError(f"Fail-Loud：batch_size 必须为正整数（actual={raw_val!r}）。")

    def _check_cross_namespace_conflict(job_id: str, *, caller: str) -> JSONResponse | None:
        """H3-01: Block reusing the same job_id across explicit vs batched/legacy namespaces."""
        if caller == "explicit":
            p_path = _parent_ckpt_path(job_id)
            c_dir = _child_ckpt_dir(job_id)
            legacy_hits = [p for p in _find_legacy_checkpoints(job_id) if p.name != f"{job_id}.json"]
            cand_paths: list[Path] = []
            if p_path.is_file():
                cand_paths.append(p_path)
            if c_dir.is_dir():
                cand_paths.extend(sorted(c_dir.glob("*.json")))
            cand_paths.extend(legacy_hits)
            # Also check flat legacy job.json if it already belongs to a budget-exhausted or parent-style job
            flat_same = paths.checkpoints_dir / f"{job_id}.json"
            if flat_same.is_file():
                cand_paths.append(flat_same)
            if not cand_paths:
                return None
            exhausted = False
            max_cost = 0.0
            for cp in cand_paths:
                try:
                    d = _load_json_strict(cp, "跨命名空间账本")
                except ValueError as exc:
                    return JSONResponse(status_code=400, content={"error": str(exc), "job_id": job_id})
                if d:
                    max_cost = max(max_cost, float(d.get("total_cost_usd") or 0.0))
                    if d.get("budget_exhausted") is True:
                        exhausted = True
            # Allow pure single-file legacy explicit migration ONLY when no parent/child ledger exists
            has_batched_ledger = p_path.is_file() or (c_dir.is_dir() and any(c_dir.glob("*.json"))) or bool(legacy_hits)
            if exhausted:
                return JSONResponse(
                    status_code=402,
                    content={
                        "error": f"Fail-Loud：任务 ID ({job_id}) 在批量/历史账本中已触发预算熔断（已记费用 ${max_cost:.6f}），禁止改走显式 items 绕过。",
                        "code": "COST_LIMIT",
                        "job_id": job_id,
                        "total_cost_usd": round(max_cost, 6),
                    },
                )
            if has_batched_ledger:
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": f"Fail-Loud：任务 ID ({job_id}) 已被批量提纯账本占用，禁止改走显式 items 绕过已确认清单或并发执行。",
                        "job_id": job_id,
                    },
                )
            return None
        # caller == "batched"
        exp_path = _explicit_ckpt_dir() / f"{job_id}.json"
        if exp_path.is_file():
            try:
                d = _load_json_strict(exp_path, "显式任务 checkpoint")
            except ValueError as exc:
                return JSONResponse(status_code=400, content={"error": str(exc), "job_id": job_id})
            if d and d.get("budget_exhausted") is True:
                return JSONResponse(
                    status_code=402,
                    content={
                        "error": f"Fail-Loud：任务 ID ({job_id}) 在显式任务中已触发预算熔断（已记费用 ${float(d.get('total_cost_usd') or 0.0):.6f}），禁止复用到批量模式。",
                        "code": "COST_LIMIT",
                        "job_id": job_id,
                        "total_cost_usd": round(float(d.get("total_cost_usd") or 0.0), 6),
                    },
                )
            return JSONResponse(
                status_code=409,
                content={"error": f"任务 ID ({job_id}) 已被显式单创作者任务占用，请更换新的 job_id。", "job_id": job_id},
            )
        return None

    def _compute_entry_fingerprint(
        *,
        domain: str,
        creator_slug: str,
        lens: Any,
        provider: Any,
        output_lang: str,
        batch_size: int,
        incremental_from_date: str,
        items: list[dict[str, Any]],
    ) -> str:
        has_vlm = provider.supports_vision()
        vlm_model = str((getattr(provider, "vlm_cfg", None) or {}).get("model") or "") if has_vlm else ""
        return _compute_run_fingerprint(
            domain_name=domain,
            creator_slug=creator_slug,
            lens=lens,
            model_name=str(provider.llm_cfg.get("model") or ""),
            output_language=output_lang,
            batch_size=batch_size,
            incremental_from_date=incremental_from_date,
            items=items,
            has_vlm=has_vlm,
            vlm_model=vlm_model,
        )

    def _validate_parent_request_params(parent_ckpt: dict[str, Any], *, domain: str, mode: str, creator_slug: str, batch_size: int) -> str | None:
        rp = parent_ckpt.get("request_params")
        if isinstance(rp, dict):
            exp_domain = str(rp.get("domain") or parent_ckpt.get("domain") or "")
            exp_mode = str(rp.get("mode") or parent_ckpt.get("mode") or "")
            exp_creator = str(rp.get("creator_slug") or "")
            exp_bs = int(rp.get("batch_size") or parent_ckpt.get("batch_size") or 0)
        else:
            exp_domain = str(parent_ckpt.get("domain") or "")
            exp_mode = str(parent_ckpt.get("mode") or "")
            exp_creator = ""
            exp_bs = int(parent_ckpt.get("batch_size") or 0)
        if exp_domain and exp_domain != domain:
            return f"任务 ID ({parent_ckpt.get('job_id')}) 已绑定赛道 {exp_domain}，与当前请求 {domain} 不一致，请重新确认或更换任务 ID。"
        if exp_mode and exp_mode != mode:
            return f"任务 ID ({parent_ckpt.get('job_id')}) 已绑定模式 {exp_mode}，与当前请求 {mode} 不一致，请重新确认或更换任务 ID。"
        if exp_creator != creator_slug:
            return f"任务 ID ({parent_ckpt.get('job_id')}) 已绑定创作者 {exp_creator!r}，与当前请求 {creator_slug!r} 不一致，请重新确认或更换任务 ID。"
        if exp_bs and exp_bs != batch_size:
            return f"任务 ID ({parent_ckpt.get('job_id')}) 已绑定批大小 {exp_bs}，与当前请求 {batch_size} 不一致，请重新确认或更换任务 ID。"
        return None

    _VALID_BATCH_MODES = ("incremental", "new_creators", "specific_creator")

    @app.get("/api/distill/overview")
    def distill_overview(domain: str = "coding_ai") -> JSONResponse:
        try:
            safe_domain = validate_safe_slug(domain, field_name="专题")
            lib_dir = config_store.get_corpus_library_dir()
            domain_dir = lib_dir / safe_domain
            creators_rows = _collect_domain_creators_for_distill(safe_domain)
            sync_info = scan_domain_sync_status(domain_dir)
            sync_map = {str(c.get("slug") or c.get("creator") or ""): c for c in sync_info.get("creators") or []}

            pending_works_count = 0
            creators_public: list[dict[str, Any]] = []
            for row in creators_rows:
                slug = str(row["creator_slug"])
                pending_works_count += int(row.get("unprocessed_count") or 0)
                sc = sync_map.get(slug) or {}
                pub = {k: v for k, v in row.items() if k != "items"}
                pub["sync_status"] = sc.get("status", "pending")
                pub["sync_label"] = sc.get("label", "待提炼")
                creators_public.append(pub)

            creators_to_fuse_count = sum(
                1 for c in (sync_info.get("creators") or []) if c.get("status") == "updated"
            )

            singles_list: list[dict[str, Any]] = []
            singles_dist_dir = domain_dir / "_singles" / "distilled"
            all_singles_rows = db.list_works(domain=safe_domain, harvest_scope="single", limit=10000)
            for row in all_singles_rows:
                if str(row.get("status") or "") != "completed":
                    continue
                iid = str(row.get("item_id") or "")
                pdate = str(row.get("publish_date") or "00000000")
                rel_md = str(row.get("output_md_path") or "")
                text_chars = 0
                if rel_md:
                    cand = resolve_safe_subpath(lib_dir, rel_md)
                    if cand.is_file():
                        _, btxt = _strip_frontmatter_body(cand.read_text(encoding="utf-8", errors="replace"))
                        text_chars = len(btxt)
                ctype_s = str(row.get("content_type") or "speech_standard")
                if ctype_s != "visual_only" and text_chars == 0:
                    continue
                row_uid = str(row.get("work_uid") or "")
                has_dist = False
                if singles_dist_dir.is_dir():
                    for dp in sorted(singles_dist_dir.glob("*.md")):
                        if not dp.is_file():
                            continue
                        try:
                            dmeta, _ = parse_card_frontmatter(dp.read_text(encoding="utf-8", errors="replace")[:1500])
                        except Exception:
                            dmeta = {}
                        d_uid = str(dmeta.get("work_uid") or "").strip()
                        d_iid = str(dmeta.get("item_id") or "").strip()
                        if row_uid and d_uid:
                            if d_uid == row_uid:
                                has_dist = True
                                break
                            continue
                        if iid and (d_iid == iid or f"_{iid}_" in dp.name or dp.stem.endswith(f"_{iid}")):
                            has_dist = True
                            break
                if not has_dist:
                    pending_works_count += 1
                singles_list.append(
                    {
                        "work_uid": str(row.get("work_uid") or ""),
                        "item_id": iid,
                        "platform": str(row.get("platform") or ""),
                        "title": str(row.get("title") or iid),
                        "content_type": ctype_s,
                        "keyframe_count": int(row.get("keyframe_count") or 0),
                        "publish_date": pdate,
                        "text_chars": text_chars,
                        "has_distilled": has_dist,
                        "output_md_path": rel_md,
                    }
                )

            incomplete_jobs: list[dict[str, Any]] = []
            corrupt_jobs: list[dict[str, str]] = []
            parents_dir = paths.checkpoints_dir / "parents"
            if parents_dir.is_dir():
                for pf in sorted(parents_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
                    try:
                        pobj = _load_json_strict(pf, f"parent:{pf.stem}")
                    except ValueError as exc:
                        corrupt_jobs.append({"file": pf.name, "error": str(exc)})
                        continue
                    if not isinstance(pobj, dict):
                        continue
                    if str(pobj.get("domain") or "") != safe_domain:
                        continue
                    if bool(pobj.get("committed", False)) or bool(pobj.get("completed", False)) or bool(pobj.get("budget_exhausted", False)):
                        continue
                    jid = str(pobj.get("job_id") or pf.stem)
                    req_params = pobj.get("request_params") if isinstance(pobj.get("request_params"), dict) else {}
                    cslug_req = str(req_params.get("creator_slug") or pobj.get("creator_slug") or "")
                    locked_entries = pobj.get("locked_entries")
                    legacy_floor = float(pobj.get("migrated_legacy_cost_usd") or 0.0)
                    if isinstance(locked_entries, list) and locked_entries:
                        try:
                            child_cost, done_count, total_count, child_ex = _summarize_parent_progress(
                                jid,
                                locked_entries,
                                legacy_floor=legacy_floor,
                            )
                        except ValueError as exc:
                            corrupt_jobs.append({"file": pf.name, "error": str(exc)})
                            continue
                        if child_ex or total_count <= 0:
                            continue
                        spent_cost = max(child_cost, float(pobj.get("total_cost_usd") or pobj.get("spent_cost_usd") or 0.0))
                    else:
                        raw_done = pobj.get("completed_batches")
                        done_count = len(raw_done) if isinstance(raw_done, dict) else int(raw_done or 0)
                        total_count = int(pobj.get("total_batches") or 0)
                        spent_cost = float(pobj.get("total_cost_usd") or pobj.get("spent_cost_usd") or 0.0)
                    if bool(pobj.get("planned_only", False)) and done_count == 0:
                        continue
                    incomplete_jobs.append(
                        {
                            "job_id": jid,
                            "mode": str(pobj.get("mode") or "incremental"),
                            "creator_slug": cslug_req,
                            "batch_size": int(pobj.get("batch_size") or 2),
                            "completed_batches": done_count,
                            "total_batches": total_count,
                            "spent_cost_usd": spent_cost,
                        }
                    )

            return JSONResponse(
                {
                    "domain": safe_domain,
                    "pending_works_count": pending_works_count,
                    "creators_to_fuse_count": creators_to_fuse_count,
                    "creators": creators_public,
                    "singles": singles_list,
                    "incomplete_jobs": incomplete_jobs,
                    "corrupt_jobs": corrupt_jobs,
                }
            )
        except PathTraversalError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})

    @app.get("/api/distill/creators")
    def list_distill_creators(domain: str = "tutorial_skills") -> JSONResponse:
        try:
            safe_domain = validate_safe_slug(domain, field_name="赛道")
            rows = _collect_domain_creators_for_distill(safe_domain)
            return JSONResponse(
                {
                    "domain": safe_domain,
                    "creators": [
                        {k: v for k, v in r.items() if k != "items"}
                        for r in rows
                    ],
                }
            )
        except PathTraversalError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})

    @app.post("/api/distill/plan_batched")
    async def plan_distill_batched(request: Request) -> JSONResponse:
        import uuid
        from corpus_factory.distill.core_sop import count_incremental_blocks, load_fusion_state

        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                return JSONResponse(status_code=400, content={"error": "请求体必须为 JSON 对象。"})
            domain = validate_safe_slug(str(payload.get("domain") or "tutorial_skills"), field_name="赛道")
            mode = str(payload.get("mode") or "incremental").strip()
            if mode not in _VALID_BATCH_MODES:
                return JSONResponse(status_code=400, content={"error": f"不支持的批量提纯模式：{mode!r}"})
            creator_slug_raw = str(payload.get("creator_slug") or "").strip()
            creator_slug = validate_safe_slug(creator_slug_raw, field_name="创作者") if creator_slug_raw else ""
            if mode == "specific_creator" and not creator_slug:
                return JSONResponse(status_code=400, content={"error": "重提指定创作者模式必须选择目标创作者。"})
            batch_size = _parse_batch_size(payload.get("batch_size"))
            job_id_raw = str(payload.get("job_id") or "").strip()
            job_id = validate_safe_slug(job_id_raw or f"batch_{domain}_{mode}_{uuid.uuid4().hex[:8]}", field_name="任务ID")
        except (ValueError, PathTraversalError) as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})

        cfg = config_store.get_internal()
        output_lang = str((cfg.get("compute") or {}).get("output_language") or "zh-CN")
        provider = _make_provider(cfg)
        has_vlm = provider.supports_vision()
        domain_dir = config_store.get_corpus_library_dir() / domain
        dom_meta = config_store.get_domain(domain) or {}
        lens = get_lens_for_domain(domain_dir, str(dom_meta.get("lens_id") or "tutorial_skills"))
        all_creators = _collect_domain_creators_for_distill(domain)
        all_by_slug = {c["creator_slug"]: c for c in all_creators}
        fusion_state = load_fusion_state(domain_dir / "_summary")
        fusion_creators = fusion_state.get("creators") or {}

        # H3-01: Acquire canonical job:{job_id} lock BEFORE cross-namespace check, migration, and plan write!
        plan_lock_keys = [f"job:{job_id}"]
        if not _acquire_distill_locks(plan_lock_keys):
            return JSONResponse(status_code=409, content={"error": f"任务 ID ({job_id}) 正在执行或规划中，请勿并发冲突提交。", "job_id": job_id})
        try:
            if job_id_raw:
                x_conflict = _check_cross_namespace_conflict(job_id, caller="batched")
                if x_conflict is not None:
                    return x_conflict

            try:
                parent_ckpt = (
                    _migrate_or_block_legacy_parent(
                        job_id=job_id,
                        domain=domain,
                        mode=mode,
                        creator_slug=creator_slug,
                        batch_size=batch_size,
                        all_by_slug=all_by_slug,
                    )
                    if job_id_raw
                    else None
                )
            except ValueError as exc:
                msg = str(exc)
                code = 409 if msg.startswith("CONFLICT:") else 400
                return JSONResponse(status_code=code, content={"error": msg.removeprefix("CONFLICT:")})

            if parent_ckpt is not None:
                mismatch = _validate_parent_request_params(
                    parent_ckpt,
                    domain=domain,
                    mode=mode,
                    creator_slug=creator_slug,
                    batch_size=batch_size,
                )
                if mismatch:
                    return JSONResponse(status_code=409, content={"error": mismatch})

            return _build_plan_response(
                job_id=job_id,
                domain=domain,
                mode=mode,
                creator_slug=creator_slug,
                batch_size=batch_size,
                output_lang=output_lang,
                provider=provider,
                has_vlm=has_vlm,
                domain_dir=domain_dir,
                lens=lens,
                all_creators=all_creators,
                all_by_slug=all_by_slug,
                fusion_creators=fusion_creators,
                parent_ckpt=parent_ckpt,
            )
        finally:
            _release_distill_locks(plan_lock_keys)

    def _build_plan_response(
        *,
        job_id: str,
        domain: str,
        mode: str,
        creator_slug: str,
        batch_size: int,
        output_lang: str,
        provider: Any,
        has_vlm: bool,
        domain_dir: Path,
        lens: Any,
        all_creators: list[dict[str, Any]],
        all_by_slug: dict[str, dict[str, Any]],
        fusion_creators: dict[str, Any],
        parent_ckpt: dict[str, Any] | None,
    ) -> JSONResponse:
        from corpus_factory.distill.core_sop import count_incremental_blocks

        if parent_ckpt and isinstance(parent_ckpt.get("locked_entries"), list) and parent_ckpt["locked_entries"]:
            selected = []
            for le in parent_ckpt["locked_entries"]:
                cslug = str(le.get("creator_slug") or "")
                base_info = all_by_slug.get(cslug)
                if base_info:
                    wanted_ids = set(le.get("item_ids") or [])
                    items_sub = [it for it in base_info["items"] if not wanted_ids or it["item_id"] in wanted_ids]
                    selected.append(
                        {
                            **base_info,
                            "incremental_from_date": str(le.get("incremental_from_date") or ""),
                            "allow_compensation": bool(le.get("allow_compensation", False)),
                            "preserve_fusion_watermark": str(le.get("preserve_fusion_watermark") or ""),
                            "preserve_fused_item_ids": le.get("preserve_fused_item_ids"),
                            "preserve_fused_block_count": int(le.get("preserve_fused_block_count") or 0),
                            "base_card_sha256": str(le.get("base_card_sha256") or ""),
                            "items": items_sub,
                        }
                    )
        else:
            selected = _select_creators_for_mode(all_creators, mode=mode, creator_slug=creator_slug)

        legacy_floor = float((parent_ckpt or {}).get("migrated_legacy_cost_usd") or 0.0)
        try:
            spent_cost_now, _, _, child_ex_now = _summarize_parent_progress(
                job_id,
                list((parent_ckpt or {}).get("locked_entries") or []),
                legacy_floor=legacy_floor,
            )
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc), "job_id": job_id})
        spent_cost_now = max(spent_cost_now, float((parent_ckpt or {}).get("total_cost_usd") or 0.0))

        if not selected:
            # H3-01: Persist empty locked manifest even for 0-batch plans so future creators cannot reuse this job_id!
            if parent_ckpt is None:
                _save_json_atomic(
                    _parent_ckpt_path(job_id),
                    {
                        "job_id": job_id,
                        "domain": domain,
                        "mode": mode,
                        "batch_size": batch_size,
                        "request_params": {
                            "domain": domain,
                            "mode": mode,
                            "creator_slug": creator_slug,
                            "batch_size": batch_size,
                        },
                        "locked_entries": [],
                        "migrated_legacy_cost_usd": 0.0,
                        "total_cost_usd": round(spent_cost_now, 6),
                        "budget_exhausted": bool(child_ex_now),
                        "committed": False,
                        "planned_only": True,
                    },
                )
            est_zero = provider.estimate_tokens_and_cost(text_chars=0, output_tokens=0).to_dict()
            return JSONResponse(
                {
                    "job_id": job_id,
                    "domain": domain,
                    "mode": mode,
                    "creators": [],
                    "total_batches": 0,
                    "resumed_batches": 0,
                    "budget_exhausted": bool((parent_ckpt and parent_ckpt.get("budget_exhausted") is True) or child_ex_now),
                    "spent_cost_usd": round(spent_cost_now, 6),
                    "remaining_estimated_cost_usd": 0.0,
                    "cumulative_estimated_cost_usd": round(spent_cost_now, 6),
                    "estimate": est_zero,
                    "message": (
                        f"任务 {job_id} 上轮已触发预算熔断（累计已记费用 ${spent_cost_now:.6f}），禁止自动重跑。"
                        if (parent_ckpt and parent_ckpt.get("budget_exhausted") is True)
                        else "当前筛选条件下没有需要提纯的新语料或创作者。"
                    ),
                }
            )

        total_chars = 0
        total_sheets = 0
        total_batches = 0
        resumed_batches = 0
        budget_exhausted = bool((parent_ckpt and parent_ckpt.get("budget_exhausted") is True) or child_ex_now)
        vlm_blocked = False
        plan_rows: list[dict[str, Any]] = []
        locked_entries_new: list[dict[str, Any]] = []
        child_cost_sum = 0.0
        c_dir = _child_ckpt_dir(job_id)

        for entry in selected:
            cslug = entry["creator_slug"]
            ready = [it for it in entry["items"] if is_item_ready(it)]
            if not has_vlm and any(str(it.get("content_type") or "") == "visual_only" for it in ready):
                vlm_blocked = True
            plan_info = plan_creator_batches(cslug, ready, batch_size=batch_size)
            n_batches = len(plan_info.batches)
            try:
                ck = _load_json_strict(c_dir / f"{cslug}.json", "子任务 checkpoint")
            except ValueError as exc:
                return JSONResponse(status_code=400, content={"error": str(exc)})
            expected_fp = _compute_entry_fingerprint(
                domain=domain,
                creator_slug=cslug,
                lens=lens,
                provider=provider,
                output_lang=output_lang,
                batch_size=batch_size,
                incremental_from_date=str(entry.get("incremental_from_date") or ""),
                items=entry["items"],
            )
            c_resumed = 0
            completed_keys: set[str] = set()
            if ck:
                child_cost_sum += float(ck.get("total_cost_usd") or 0.0)
                ck_fp = str(ck.get("fingerprint") or "")
                if ck.get("budget_exhausted") is True:
                    budget_exhausted = True
                if ck_fp and ck_fp == expected_fp:
                    completed_keys = set((ck.get("completed_batches") or {}).keys())
                    c_resumed = len(completed_keys)
            # M3-06: Reject plan_batched with HTTP 409 if locked content changed since plan creation!
            if parent_ckpt is not None:
                for _le in parent_ckpt.get("locked_entries") or []:
                    if str(_le.get("creator_slug") or "") == cslug and _le.get("expected_fingerprint"):
                        if str(_le["expected_fingerprint"]) != expected_fp:
                            return JSONResponse(
                                status_code=409,
                                content={
                                    "error": f"Fail-Loud：锁定创作者 {cslug} 的作品内容/模型/VLM 状态已变化，请使用新的 job_id 重新确认费用。",
                                    "job_id": job_id,
                                },
                            )
            for b_idx, batch in enumerate(plan_info.batches, start=1):
                if f"batch_{b_idx:03d}" in completed_keys:
                    continue
                total_chars += sum(len(str(it.get("text") or "")) for it in batch)
                if has_vlm:
                    for it in batch:
                        if str(it.get("content_type") or "") in ("visual_only", "visual_demo", "image_carousel"):
                            n_assets = len(it.get("keyframes") or []) + len(it.get("image_paths") or [])
                            total_sheets += max(1, (n_assets + 3) // 4) if n_assets > 0 else 1
            total_batches += n_batches
            resumed_batches += c_resumed
            pfw = str(entry.get("preserve_fusion_watermark") or "")
            pf_ids = entry.get("preserve_fused_item_ids")
            pf_blocks = int(entry.get("preserve_fused_block_count") or 0)
            if not pfw and mode == "specific_creator" and isinstance(fusion_creators.get(cslug), dict):
                f_rec = fusion_creators[cslug]
                pfw = str(f_rec.get("fused_latest_publish_date") or "")
                pf_ids = list(f_rec.get("fused_covered_item_ids") or []) if "fused_covered_item_ids" in f_rec else []
                card_p = domain_dir / cslug / "distilled" / f"{cslug}_方法论与信号卡片.md"
                pf_blocks = int(f_rec.get("fused_log_block_count") or (count_incremental_blocks(card_p.read_text(encoding="utf-8", errors="replace")) if card_p.is_file() else 0))
            card_p_plan = domain_dir / cslug / "distilled" / f"{cslug}_方法论与信号卡片.md"
            from corpus_factory.distill.mode_a import _card_sha256

            locked_entries_new.append(
                {
                    "creator_slug": cslug,
                    "incremental_from_date": str(entry.get("incremental_from_date") or ""),
                    "allow_compensation": bool(entry.get("allow_compensation", False)),
                    "preserve_fusion_watermark": pfw,
                    "preserve_fused_item_ids": pf_ids,
                    "preserve_fused_block_count": pf_blocks,
                    "base_card_sha256": _card_sha256(card_p_plan),
                    "item_ids": [str(it.get("item_id") or "") for it in entry["items"]],
                    "total_batches": n_batches,
                    "expected_fingerprint": expected_fp,
                }
            )
            plan_rows.append(
                {
                    "creator_slug": cslug,
                    "ready_count": len(ready),
                    "total_batches": n_batches,
                    "resumed_batches": c_resumed,
                    "incremental_from_date": entry.get("incremental_from_date", ""),
                }
            )

        # H-R2-09 / H3-01: Lock immutable manifest at plan_batched time for ALL plans (INCLUDING 0-batch selected plans)!
        if parent_ckpt is None:
            parent_ckpt = {
                "job_id": job_id,
                "domain": domain,
                "mode": mode,
                "batch_size": batch_size,
                "request_params": {
                    "domain": domain,
                    "mode": mode,
                    "creator_slug": creator_slug,
                    "batch_size": batch_size,
                },
                "locked_entries": locked_entries_new,
                "migrated_legacy_cost_usd": 0.0,
                "total_cost_usd": round(spent_cost_now, 6),
                "budget_exhausted": budget_exhausted,
                "committed": False,
                "planned_only": True,
            }
            _save_json_atomic(_parent_ckpt_path(job_id), parent_ckpt)

        spent_cost_now = round(max(spent_cost_now, child_cost_sum), 6)
        rem_batches = max(0, total_batches - resumed_batches)
        max_out_per_batch = 4096
        est = provider.estimate_tokens_and_cost(
            text_chars=total_chars if rem_batches > 0 else 0,
            image_sheet_count=total_sheets if rem_batches > 0 else 0,
            output_tokens=rem_batches * max_out_per_batch,
        )
        est_typical = provider.estimate_tokens_and_cost(
            text_chars=total_chars if rem_batches > 0 else 0,
            image_sheet_count=total_sheets if rem_batches > 0 else 0,
            output_tokens=rem_batches * 1500,
        )
        rem_cost = float(est.estimated_cost_usd)
        cum_cost = round(spent_cost_now + rem_cost, 6)
        return JSONResponse(
            {
                "job_id": job_id,
                "domain": domain,
                "mode": mode,
                "creators": plan_rows,
                "total_batches": total_batches,
                "resumed_batches": resumed_batches,
                "budget_exhausted": budget_exhausted,
                "vlm_blocked": vlm_blocked,
                "max_output_tokens_per_batch": max_out_per_batch,
                "spent_cost_usd": round(spent_cost_now, 6),
                "typical_estimated_cost_usd": round(float(est_typical.estimated_cost_usd), 6),
                "remaining_estimated_cost_usd": round(rem_cost, 6),
                "cumulative_estimated_cost_usd": cum_cost,
                "estimate": est.to_dict(),
            }
        )

    @app.post("/api/distill/run_batched")
    async def run_distill_batched(request: Request) -> JSONResponse:
        """Web API entry point for checkpoint-resumable Mode A batched creator distillation (H-R2-02/03/07/09/M-R2-07)."""
        payload = await request.json()
        return await run_in_threadpool(_registered, "distill_batched", payload, _run_distill_batched_sync, payload)

    def _run_distill_batched_sync(payload: dict[str, Any]) -> JSONResponse:
        import shutil as _shutil
        import uuid
        from corpus_factory.distill.core_sop import count_incremental_blocks, load_fusion_state

        if not isinstance(payload, dict):
            return JSONResponse(status_code=400, content={"error": "请求体必须为 JSON 对象。"})

        cfg = config_store.get_internal()
        try:
            domain = validate_safe_slug(str(payload.get("domain") or "tutorial_skills"), field_name="赛道")
            batch_size = _parse_batch_size(payload.get("batch_size"))
        except (ValueError, PathTraversalError) as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        domain_dir = config_store.get_corpus_library_dir() / domain
        dom_meta = config_store.get_domain(domain) or {}
        lens = get_lens_for_domain(domain_dir, str(dom_meta.get("lens_id") or "tutorial_skills"))
        output_lang = str((cfg.get("compute") or {}).get("output_language") or "zh-CN")
        provider = _make_provider(cfg)

        # H04: Acquire domain distill read-lock BEFORE inspecting inputs in BOTH explicit and mode branches!
        if not _acquire_domain_distill(domain):
            return JSONResponse(
                status_code=409,
                content={"error": "当前专题正在执行移动或删除操作，请稍后重试。", "code": "TOPIC_LOCKED"},
            )
        proc_manager.reset_stop()
        try:
            return _run_distill_batched_locked(
                payload,
                cfg=cfg,
                domain=domain,
                batch_size=batch_size,
                domain_dir=domain_dir,
                lens=lens,
                output_lang=output_lang,
                provider=provider,
            )
        finally:
            _release_domain_distill(domain)

    def _run_distill_batched_locked(
        payload: dict[str, Any],
        *,
        cfg: dict[str, Any],
        domain: str,
        batch_size: int,
        domain_dir: Path,
        lens: Any,
        output_lang: str,
        provider: OpenAICompatibleProvider,
    ) -> JSONResponse:
        import shutil as _shutil
        import uuid
        from corpus_factory.distill.core_sop import count_incremental_blocks, load_fusion_state

        # H02 / H-R2-03 / M-R2-07: Explicitly passing "items" must be a non-empty list of dicts;
        # isolate checkpoint under explicit/ AND lock creator card path to block cross-namespace races!
        if "items" in payload:
            raw_items = payload.get("items")
            if not isinstance(raw_items, list) or len(raw_items) == 0 or not all(isinstance(x, dict) for x in raw_items):
                return JSONResponse(status_code=400, content={"error": "显式传入的 items 必须为非空对象列表（禁止 null 或非对象项）。"})
            try:
                creator_slug = validate_safe_slug(str(payload.get("creator_slug") or "creator"), field_name="创作者")
                job_id = validate_safe_slug(str(payload.get("job_id") or f"{domain}_{creator_slug}"), field_name="任务ID")
            except PathTraversalError as exc:
                return JSONResponse(status_code=400, content={"error": str(exc)})
            exp_dir = _explicit_ckpt_dir()
            exp_ckpt_path = exp_dir / f"{job_id}.json"
            card_lock_key = f"card:{(domain_dir / creator_slug).resolve()}"
            lock_keys = [f"job:{job_id}", f"ckpt:{exp_ckpt_path.resolve()}", card_lock_key]
            if not _acquire_distill_locks(lock_keys):
                return JSONResponse(status_code=409, content={"error": f"任务 {job_id} 或目标创作者 {creator_slug} 正在提纯中，请勿并发重复提交。"})
            try:
                # H3-01: Reject explicit items reusing ANY batched/parent/exhausted job_id!
                x_conflict = _check_cross_namespace_conflict(job_id, caller="explicit")
                if x_conflict is not None:
                    return x_conflict
                # H-R2-02: Migrate legacy flat explicit checkpoint if present
                legacy_exp = paths.checkpoints_dir / f"{job_id}.json"
                if not exp_ckpt_path.is_file() and legacy_exp.is_file():
                    exp_dir.mkdir(parents=True, exist_ok=True)
                    _shutil.copy2(legacy_exp, exp_ckpt_path)
                res = distill_creator_batched_mode_a(
                    job_id=job_id,
                    creator_slug=creator_slug,
                    domain_dir=domain_dir,
                    lens=lens,
                    provider=provider,
                    items=raw_items,
                    checkpoints_dir=exp_dir,
                    output_language=output_lang,
                    batch_size=batch_size,
                    incremental_from_date=str(payload.get("incremental_from_date") or ""),
                    cancel_event=operation.get().cancel_event,
                    allow_compensation=bool(payload.get("allow_compensation", False)),
                )
                return JSONResponse({"ok": True, **res})
            except VisualModelRequiredError as exc:
                return JSONResponse(status_code=422, content={"error": str(exc), "code": "VLM_REQUIRED"})
            except OutputTruncatedError as exc:
                cost_val = _record_truncation_cost(
                    paths.checkpoints_dir,
                    kind="batch_explicit",
                    domain=domain,
                    exc=exc,
                    ref_id=job_id,
                )
                return JSONResponse(
                    status_code=422,
                    content={
                        "error": str(exc),
                        "code": "OUTPUT_TRUNCATED",
                        "finish_reason": exc.finish_reason,
                        "actual_cost_usd": cost_val,
                        "incurred": bool(exc.incurred),
                    },
                )
            except InterruptedError as exc:
                return JSONResponse(status_code=499, content={"error": str(exc), "status": "stopped"})
            except CostLimitExceededError as exc:
                return JSONResponse(status_code=402, content={"error": str(exc), "code": "COST_LIMIT"})
            except (ValueError, RuntimeError) as exc:
                return JSONResponse(status_code=400, content={"error": str(exc)})
            finally:
                _release_distill_locks(lock_keys)

        # Slice 2 mode-based batch creator distillation with isolated namespaces & immutable locked plans
        mode = str(payload.get("mode") or "incremental").strip()
        if mode not in _VALID_BATCH_MODES:
            return JSONResponse(status_code=400, content={"error": f"不支持的批量提纯模式：{mode!r}"})
        try:
            target_raw = str(payload.get("creator_slug") or "").strip()
            target_slug = validate_safe_slug(target_raw, field_name="创作者") if target_raw else ""
            if mode == "specific_creator" and not target_slug:
                return JSONResponse(status_code=400, content={"error": "重提指定创作者模式必须选择目标创作者。"})
            job_id_raw = str(payload.get("job_id") or "").strip()
            job_id = validate_safe_slug(
                job_id_raw or f"batch_{domain}_{mode}_{uuid.uuid4().hex[:8]}",
                field_name="任务ID",
            )
        except PathTraversalError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})

        parent_path = _parent_ckpt_path(job_id)
        c_dir = _child_ckpt_dir(job_id)
        parent_lock_keys = [f"job:{job_id}", f"parent:{parent_path.resolve()}"]
        if not _acquire_distill_locks(parent_lock_keys):
            return JSONResponse(status_code=409, content={"error": f"批量任务 {job_id} 正在执行中，请勿并发重复提交。"})
        if job_id_raw:
            x_conflict = _check_cross_namespace_conflict(job_id, caller="batched")
            if x_conflict is not None:
                _release_distill_locks(parent_lock_keys)
                return x_conflict

        # M-R2-07: Always initialize exception-handler variables BEFORE try block!
        parent_ckpt: dict[str, Any] | None = None
        locked_entries: list[dict[str, Any]] = []
        legacy_floor = 0.0
        acquired_creator_locks: list[str] = []
        b_task_id = ""
        b_task_gen = -1
        try:
            all_creators = _collect_domain_creators_for_distill(domain)
            all_by_slug = {c["creator_slug"]: c for c in all_creators}
            fusion_state = load_fusion_state(domain_dir / "_summary")
            fusion_creators = fusion_state.get("creators") or {}

            parent_ckpt = _migrate_or_block_legacy_parent(
                job_id=job_id,
                domain=domain,
                mode=mode,
                creator_slug=target_slug,
                batch_size=batch_size,
                all_by_slug=all_by_slug,
            )

            if parent_ckpt is not None:
                mismatch = _validate_parent_request_params(
                    parent_ckpt,
                    domain=domain,
                    mode=mode,
                    creator_slug=target_slug,
                    batch_size=batch_size,
                )
                if mismatch:
                    return JSONResponse(status_code=409, content={"error": mismatch, "job_id": job_id})

                locked_entries = list(parent_ckpt.get("locked_entries") or [])
                legacy_floor = float(parent_ckpt.get("migrated_legacy_cost_usd") or 0.0)
                spent_cost, done_b, tot_b, child_exhausted = _summarize_parent_progress(
                    job_id, locked_entries, legacy_floor=legacy_floor
                )
                spent_cost = max(spent_cost, float(parent_ckpt.get("total_cost_usd") or 0.0))
                if parent_ckpt.get("budget_exhausted") is True or child_exhausted:
                    parent_ckpt["budget_exhausted"] = True
                    parent_ckpt["total_cost_usd"] = spent_cost
                    _save_json_atomic(parent_path, parent_ckpt)
                    return JSONResponse(
                        status_code=402,
                        content={
                            "error": f"Fail-Loud：批量任务 {job_id} 已触发预算硬熔断（累计已记费用 ${spent_cost:.6f}），禁止自动重跑。",
                            "code": "COST_LIMIT",
                            "job_id": job_id,
                            "total_cost_usd": spent_cost,
                            "completed_batches": done_b,
                            "total_batches": tot_b,
                        },
                    )

                # M3-01: Refuse marking a cost-bearing empty-manifest migrated legacy job as committed/$0!
                if parent_ckpt.get("migrated_from_legacy") is True and not locked_entries and legacy_floor > 0:
                    return JSONResponse(
                        status_code=409,
                        content={
                            "error": f"Fail-Loud：旧版父任务 {job_id} 存在已记费用 ${legacy_floor:.6f} 但锁定清单为空，拒绝直接置为完成或清零费用。",
                            "job_id": job_id,
                            "total_cost_usd": round(legacy_floor, 6),
                        },
                    )

                # H-R2-09: If plan hasn't executed any batch yet, reject if live candidate set expanded/changed!
                if done_b == 0 and spent_cost == 0.0 and parent_ckpt.get("planned_only") is True:
                    live_sel = _select_creators_for_mode(all_creators, mode=mode, creator_slug=target_slug)
                    live_sig = [
                        (
                            e["creator_slug"],
                            sorted(str(it.get("item_id") or "") for it in e["items"]),
                        )
                        for e in live_sel
                    ]
                    locked_sig = [
                        (
                            str(le.get("creator_slug") or ""),
                            sorted(str(x) for x in (le.get("item_ids") or [])),
                        )
                        for le in locked_entries
                    ]
                    if live_sig != locked_sig:
                        return JSONResponse(
                            status_code=409,
                            content={
                                "error": (
                                    f"Fail-Loud：费用确认后任务 {job_id} 的候选创作者或作品清单已发生变化，"
                                    "已拦截执行，请重新点击「预估费用」确认最新清单。"
                                ),
                                "job_id": job_id,
                            },
                        )

                selected: list[dict[str, Any]] = []
                for le in locked_entries:
                    cslug = str(le.get("creator_slug") or "")
                    base_info = all_by_slug.get(cslug)
                    if not base_info:
                        raise ValueError(f"Fail-Loud：父任务锁定的创作者 {cslug} 当前已不存在。")
                    wanted_ids = set(le.get("item_ids") or [])
                    items_sub = [it for it in base_info["items"] if it["item_id"] in wanted_ids]
                    exp_fp = str(le.get("expected_fingerprint") or "")
                    if exp_fp:
                        cur_fp = _compute_entry_fingerprint(
                            domain=domain,
                            creator_slug=cslug,
                            lens=lens,
                            provider=provider,
                            output_lang=output_lang,
                            batch_size=batch_size,
                            incremental_from_date=str(le.get("incremental_from_date") or ""),
                            items=items_sub,
                        )
                        if cur_fp != exp_fp:
                            return JSONResponse(
                                status_code=409,
                                content={
                                    "error": f"Fail-Loud：锁定创作者 {cslug} 的作品内容/模型/VLM 状态自确认后已变化，请重新确认费用。",
                                    "job_id": job_id,
                                },
                            )
                    selected.append(
                        {
                            **base_info,
                            "incremental_from_date": str(le.get("incremental_from_date") or ""),
                            "allow_compensation": bool(le.get("allow_compensation", False)),
                            "preserve_fusion_watermark": str(le.get("preserve_fusion_watermark") or ""),
                            "preserve_fused_item_ids": le.get("preserve_fused_item_ids"),
                            "preserve_fused_block_count": int(le.get("preserve_fused_block_count") or 0),
                            "base_card_sha256": str(le.get("base_card_sha256") or ""),
                            "items": items_sub,
                        }
                    )
            else:
                selected = _select_creators_for_mode(all_creators, mode=mode, creator_slug=target_slug)
                if not selected:
                    return JSONResponse(status_code=400, content={"error": "当前筛选条件下无待提纯创作者或新增语料。"})
                locked_entries = []
                for entry in selected:
                    cslug = entry["creator_slug"]
                    ready = [it for it in entry["items"] if is_item_ready(it)]
                    plan_info = plan_creator_batches(cslug, ready, batch_size=batch_size)
                    n_batches = len(plan_info.batches)
                    pfw = ""
                    pf_ids: list[str] | None = None
                    pf_blocks = 0
                    if mode == "specific_creator" and isinstance(fusion_creators.get(cslug), dict):
                        f_rec = fusion_creators[cslug]
                        pfw = str(f_rec.get("fused_latest_publish_date") or "")
                        pf_ids = list(f_rec.get("fused_covered_item_ids") or []) if "fused_covered_item_ids" in f_rec else []
                        card_p = domain_dir / cslug / "distilled" / f"{cslug}_方法论与信号卡片.md"
                        pf_blocks = int(f_rec.get("fused_log_block_count") or (count_incremental_blocks(card_p.read_text(encoding="utf-8", errors="replace")) if card_p.is_file() else 0))
                    entry["preserve_fusion_watermark"] = pfw
                    entry["preserve_fused_item_ids"] = pf_ids
                    entry["preserve_fused_block_count"] = pf_blocks
                    exp_fp = _compute_entry_fingerprint(
                        domain=domain,
                        creator_slug=cslug,
                        lens=lens,
                        provider=provider,
                        output_lang=output_lang,
                        batch_size=batch_size,
                        incremental_from_date=str(entry.get("incremental_from_date") or ""),
                        items=entry["items"],
                    )
                    from corpus_factory.distill.mode_a import _card_sha256

                    card_p_run = domain_dir / cslug / "distilled" / f"{cslug}_方法论与信号卡片.md"
                    base_sha_entry = _card_sha256(card_p_run)
                    entry["base_card_sha256"] = base_sha_entry
                    locked_entries.append(
                        {
                            "creator_slug": cslug,
                            "incremental_from_date": str(entry.get("incremental_from_date") or ""),
                            "allow_compensation": bool(entry.get("allow_compensation", False)),
                            "preserve_fusion_watermark": pfw,
                            "preserve_fused_item_ids": pf_ids,
                            "preserve_fused_block_count": pf_blocks,
                            "base_card_sha256": base_sha_entry,
                            "item_ids": [str(it.get("item_id") or "") for it in entry["items"]],
                            "total_batches": n_batches,
                            "expected_fingerprint": exp_fp,
                        }
                    )
                parent_ckpt = {
                    "job_id": job_id,
                    "domain": domain,
                    "mode": mode,
                    "batch_size": batch_size,
                    "request_params": {
                        "domain": domain,
                        "mode": mode,
                        "creator_slug": target_slug,
                        "batch_size": batch_size,
                    },
                    "locked_entries": locked_entries,
                    "migrated_legacy_cost_usd": 0.0,
                    "total_cost_usd": 0.0,
                    "budget_exhausted": False,
                    "committed": False,
                    "planned_only": False,
                }
                _save_json_atomic(parent_path, parent_ckpt)

            # H-R2-03: Acquire creator-card mutexes for ALL target creators before starting LLM calls!
            creator_lock_keys = [f"card:{(domain_dir / str(e['creator_slug'])).resolve()}" for e in selected]
            if not _acquire_distill_locks(creator_lock_keys):
                return JSONResponse(status_code=409, content={"error": "目标创作者正在其他提纯任务中执行，请勿并发重复提交。", "job_id": job_id})
            acquired_creator_locks = creator_lock_keys

            parent_ckpt["planned_only"] = False
            _save_json_atomic(parent_path, parent_ckpt)

            results: list[dict[str, Any]] = []
            resumed_batches = 0
            executed_batches = 0
            total_creators = len(selected)
            b_task_id, b_task_gen = task_state.begin_task(
                "batch_distill", "distilling", "正在批量提炼博主卡片...", current=0, total=total_creators
            )
            b_task_closed = False
            for c_idx, entry in enumerate(selected, start=1):
                cslug = entry["creator_slug"]
                prior_total, _d, _t, _ex = _summarize_parent_progress(job_id, locked_entries, legacy_floor=legacy_floor)
                own_ck = _load_json_strict(c_dir / f"{cslug}.json", "子任务 checkpoint")
                own_prior = float((own_ck or {}).get("total_cost_usd") or 0.0)
                initial_other_cost = max(0.0, prior_total - own_prior)

                def _batch_cb(
                    completed_b: int,
                    b_tot: int,
                    cur_cost: float,
                    active_b: int = 0,
                    _ci: int = c_idx,
                    _cs: str = cslug,
                ) -> None:
                    task_state.set_progress(
                        task_kind="batch_distill",
                        stage="distilling",
                        message=f"正在提炼第 {_ci} / {total_creators} 位博主 · 已完成 {completed_b}/{b_tot} 批",
                        current=_ci,
                        total=total_creators,
                        sub_current=completed_b,
                        sub_total=b_tot,
                        active_batch=active_b,
                        detail=_cs,
                        cost_usd=cur_cost,
                        task_id=b_task_id,
                        generation=b_task_gen,
                    )

                res = distill_creator_batched_mode_a(
                    job_id=cslug,
                    creator_slug=cslug,
                    domain_dir=domain_dir,
                    lens=lens,
                    provider=provider,
                    items=entry["items"],
                    checkpoints_dir=c_dir,
                    output_language=output_lang,
                    batch_size=batch_size,
                    incremental_from_date=str(entry.get("incremental_from_date") or ""),
                    cancel_event=operation.get().cancel_event,
                    initial_cost_usd=initial_other_cost,
                    preserve_fusion_watermark=str(entry.get("preserve_fusion_watermark") or ""),
                    preserve_fused_item_ids=entry.get("preserve_fused_item_ids"),
                    preserve_fused_block_count=int(entry.get("preserve_fused_block_count") or 0),
                    allow_compensation=bool(entry.get("allow_compensation", False)),
                    expected_base_card_sha256=str(entry.get("base_card_sha256") or ""),
                    require_base_card_sha256=bool(
                        parent_ckpt.get("migrated_from_legacy") is True and not str(entry.get("base_card_sha256") or "")
                    ),
                    progress_cb=_batch_cb,
                )
                results.append({"creator_slug": cslug, **res})
                resumed_batches += int(res.get("resumed_batches") or 0)
                executed_batches += int(res.get("executed_batches") or 0)
                cur_cost, _done_b, _tot_b, _ex_b = _summarize_parent_progress(job_id, locked_entries, legacy_floor=legacy_floor)
                parent_ckpt["total_cost_usd"] = cur_cost
                _save_json_atomic(parent_path, parent_ckpt)

            final_cost, final_done, final_tot, _ex = _summarize_parent_progress(job_id, locked_entries, legacy_floor=legacy_floor)
            parent_ckpt["total_cost_usd"] = final_cost
            parent_ckpt["committed"] = True
            _save_json_atomic(parent_path, parent_ckpt)
            task_state.finish_task(b_task_id, b_task_gen, "idle", f"批量提炼完成：共处理 {len(results)} 位博主")
            b_task_closed = True
            return JSONResponse(
                {
                    "ok": True,
                    "job_id": job_id,
                    "mode": mode,
                    "results": results,
                    "total_batches": final_tot,
                    "resumed_batches": resumed_batches,
                    "executed_batches": executed_batches,
                    "total_cost_usd": final_cost,
                }
            )
        except VisualModelRequiredError as exc:
            if b_task_id:
                task_state.finish_task(b_task_id, b_task_gen, "error", str(exc))
                b_task_closed = True
            spent, done_b, tot_b, _ = _summarize_parent_progress_safe(job_id, locked_entries, legacy_floor=legacy_floor, fallback_cost=float((parent_ckpt or {}).get("total_cost_usd") or 0.0)) if locked_entries else (0.0, 0, 0, False)
            return JSONResponse(status_code=422, content={"error": str(exc), "code": "VLM_REQUIRED", "job_id": job_id, "total_cost_usd": spent, "completed_batches": done_b, "total_batches": tot_b})
        except OutputTruncatedError as exc:
            cost_val = _record_truncation_cost(
                paths.checkpoints_dir,
                kind="batch_mode",
                domain=domain,
                exc=exc,
                ref_id=job_id,
            )
            if b_task_id:
                task_state.finish_task(b_task_id, b_task_gen, "error", str(exc))
                b_task_closed = True
            spent, done_b, tot_b, _ = _summarize_parent_progress_safe(job_id, locked_entries, legacy_floor=legacy_floor, fallback_cost=float((parent_ckpt or {}).get("total_cost_usd") or 0.0)) if locked_entries else (0.0, 0, 0, False)
            if isinstance(parent_ckpt, dict):
                parent_ckpt["total_cost_usd"] = spent
                _save_json_atomic(parent_path, parent_ckpt)
            return JSONResponse(
                status_code=422,
                content={
                    "error": str(exc),
                    "code": "OUTPUT_TRUNCATED",
                    "finish_reason": exc.finish_reason,
                    "job_id": job_id,
                    "actual_cost_usd": cost_val,
                    "incurred": bool(exc.incurred),
                    "total_cost_usd": spent,
                    "completed_batches": done_b,
                    "total_batches": tot_b,
                },
            )
        except InterruptedError as exc:
            if b_task_id:
                task_state.finish_task(b_task_id, b_task_gen, "stopped", str(exc))
                b_task_closed = True
            spent, done_b, tot_b, _ = _summarize_parent_progress_safe(job_id, locked_entries, legacy_floor=legacy_floor, fallback_cost=float((parent_ckpt or {}).get("total_cost_usd") or 0.0)) if locked_entries else (0.0, 0, 0, False)
            if isinstance(parent_ckpt, dict):
                parent_ckpt["total_cost_usd"] = spent
                _save_json_atomic(parent_path, parent_ckpt)
            return JSONResponse(status_code=499, content={"error": str(exc), "status": "stopped", "job_id": job_id, "total_cost_usd": spent, "completed_batches": done_b, "total_batches": tot_b})
        except CostLimitExceededError as exc:
            if b_task_id:
                task_state.finish_task(b_task_id, b_task_gen, "error", str(exc))
                b_task_closed = True
            spent, done_b, tot_b, _ = _summarize_parent_progress_safe(job_id, locked_entries, legacy_floor=legacy_floor, fallback_cost=float((parent_ckpt or {}).get("total_cost_usd") or 0.0)) if locked_entries else (0.0, 0, 0, False)
            if isinstance(parent_ckpt, dict):
                parent_ckpt["budget_exhausted"] = True
                parent_ckpt["total_cost_usd"] = spent
                _save_json_atomic(parent_path, parent_ckpt)
            return JSONResponse(status_code=402, content={"error": str(exc), "code": "COST_LIMIT", "job_id": job_id, "total_cost_usd": spent, "completed_batches": done_b, "total_batches": tot_b})
        except (ValueError, RuntimeError) as exc:
            msg = str(exc)
            if b_task_id:
                task_state.finish_task(b_task_id, b_task_gen, "error", msg.removeprefix("CONFLICT:"))
                b_task_closed = True
            status_code = 409 if msg.startswith("CONFLICT:") else 400
            spent, done_b, tot_b, _ = _summarize_parent_progress_safe(job_id, locked_entries, legacy_floor=legacy_floor, fallback_cost=float((parent_ckpt or {}).get("total_cost_usd") or 0.0)) if locked_entries else (0.0, 0, 0, False)
            if isinstance(parent_ckpt, dict) and status_code == 400:
                parent_ckpt["total_cost_usd"] = spent
                _save_json_atomic(parent_path, parent_ckpt)
            return JSONResponse(status_code=status_code, content={"error": msg.removeprefix("CONFLICT:"), "job_id": job_id, "total_cost_usd": spent, "completed_batches": done_b, "total_batches": tot_b})
        finally:
            if b_task_id and not b_task_closed:
                task_state.finish_task(b_task_id, b_task_gen, "error", "批量提炼因系统异常中断")
            if acquired_creator_locks:
                _release_distill_locks(acquired_creator_locks)
            _release_distill_locks(parent_lock_keys)

    @app.post("/api/distill/fuse")
    async def run_fusion(request: Request) -> JSONResponse:
        payload = await request.json()
        return await run_in_threadpool(_registered, "distill_fusion", payload, _run_fusion_sync, payload)

    def _run_fusion_sync(payload: dict[str, Any]) -> JSONResponse:
        cfg = config_store.get_internal()
        domain = validate_safe_slug(str(payload.get("domain") or "tutorial_skills"), field_name="赛道")
        domain_dir = config_store.get_corpus_library_dir() / domain
        dom_meta = config_store.get_domain(domain) or {}
        lens = get_lens_for_domain(domain_dir, str(dom_meta.get("lens_id") or "tutorial_skills"))
        if not _acquire_domain_distill(domain):
            return JSONResponse(
                status_code=409,
                content={"error": "当前专题正在执行移动或删除操作，请稍后重试。", "code": "TOPIC_LOCKED"},
            )
        proc_manager.reset_stop()
        try:
            res = run_incremental_fusion_mode_a(
                cancel_event=operation.get().cancel_event,
                domain_dir=domain_dir,
                lens=lens,
                provider=_make_provider(cfg),
                output_language=str((cfg.get("compute") or {}).get("output_language") or "zh-CN"),
                fusion_mode=str(payload.get("fusion_mode") or "incremental"),
            )
            return JSONResponse({"ok": True, **res})
        except MissingIncrementalLogError as exc:
            return JSONResponse(status_code=422, content={"error": str(exc), "code": "MISSING_INCREMENTAL_LOG"})
        except OutputTruncatedError as exc:
            cost_val = _record_truncation_cost(
                paths.checkpoints_dir,
                kind="fusion",
                domain=domain,
                exc=exc,
                ref_id=str(payload.get("fusion_mode") or "incremental"),
            )
            return JSONResponse(
                status_code=422,
                content={
                    "error": str(exc),
                    "code": "OUTPUT_TRUNCATED",
                    "finish_reason": exc.finish_reason,
                    "actual_cost_usd": cost_val,
                    "incurred": bool(exc.incurred),
                },
            )
        except CostLimitExceededError as exc:
            return JSONResponse(status_code=402, content={"error": str(exc), "code": "COST_LIMIT"})
        except (ValueError, RuntimeError) as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        finally:
            _release_domain_distill(domain)

    @app.post("/api/mode_b/prompt")
    async def mode_b_prompt(request: Request) -> JSONResponse:
        payload = await request.json()
        cfg = config_store.get_internal()
        domain = validate_safe_slug(str(payload.get("domain") or "tutorial_skills"), field_name="赛道")
        lib_dir = config_store.get_corpus_library_dir()
        arch_dir = config_store.get_media_archive_dir()
        domain_dir = lib_dir / domain
        dom_meta = config_store.get_domain(domain) or {}
        lens = get_lens_for_domain(domain_dir, str(dom_meta.get("lens_id") or "tutorial_skills"))
        action = str(payload.get("action") or "distill_incremental")
        perspective = str(payload.get("perspective") or "domain_lens")
        user_note = str(payload.get("user_note") or "").strip()
        work_uid = str(payload.get("work_uid") or "").strip()

        single_target: dict[str, Any] | None = None
        if action == "single_breakdown":
            if not work_uid:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "请先选择要深度拆解的目标作品（work_uid 不能为空）。",
                        "code": "WORK_UID_REQUIRED",
                    },
                )
            rec = db.get_by_uid(work_uid)
            if rec is None:
                return JSONResponse(status_code=404, content={"error": f"未找到指定作品记录（work_uid={work_uid}）。"})
            if str(rec.get("domain") or "") != domain:
                return JSONResponse(
                    status_code=409,
                    content={"error": f"作品归属专题为 {rec.get('domain')}，与当前专题 {domain} 不一致。", "code": "IDENTITY_MISMATCH"},
                )
            if rec is not None:
                scope_seg = "_singles" if str(rec.get("harvest_scope") or "") == "single" else str(rec.get("creator_slug") or "_singles")
                iid = str(rec.get("item_id") or "")
                base_dir = lib_dir / domain / scope_seg
                raw_rel = str(rec.get("output_md_path") or "").strip()
                raw_abs = str((lib_dir / raw_rel).resolve()) if raw_rel else ""
                kf_dir = base_dir / "keyframes" / iid
                img_dir = base_dir / "images" / iid
                arch_rel = str(rec.get("media_archive_rel_path") or "").strip()
                arch_abs = str((arch_dir / arch_rel).resolve()) if (arch_rel and (arch_dir / arch_rel).exists()) else ""
                single_target = {
                    "work_uid": str(rec["work_uid"]),
                    "item_id": iid,
                    "title": str(rec.get("title") or iid),
                    "publish_date": str(rec.get("publish_date") or "00000000"),
                    "canonical_url": str(rec.get("canonical_url") or ""),
                    "content_type": str(rec.get("content_type") or "speech_standard"),
                    "raw_md_path": raw_abs,
                    "keyframes_dir": str(kf_dir.resolve()) if kf_dir.is_dir() else "",
                    "images_dir": str(img_dir.resolve()) if img_dir.is_dir() else "",
                    "media_archive_path": arch_abs,
                    "user_note": str(rec.get("user_note") or "").strip(),
                }
                if not user_note:
                    user_note = single_target["user_note"]
                if not payload.get("perspective") and rec.get("single_perspective"):
                    perspective = str(rec["single_perspective"])

        prompt = generate_mode_b_prompt(
            domain_dir=domain_dir,
            media_archive_dir=arch_dir,
            lens=lens,
            action=action,
            output_language=str((cfg.get("compute") or {}).get("output_language") or "zh-CN"),
            perspective_id=perspective,
            content_type=str((single_target or {}).get("content_type") or payload.get("content_type") or "speech_standard"),
            single_target=single_target,
            user_note=user_note,
        )
        return JSONResponse({"ok": True, "prompt": prompt, "bound_work_uid": (single_target or {}).get("work_uid", "")})

    @app.post("/api/mode_b/sync_status")
    async def mode_b_sync(request: Request) -> JSONResponse:
        payload = await request.json()
        domain = validate_safe_slug(str(payload.get("domain") or "tutorial_skills"), field_name="赛道")
        domain_dir = config_store.get_corpus_library_dir() / domain
        return JSONResponse(scan_domain_sync_status(domain_dir))

    @app.get("/api/library/tree")
    def library_tree(keyword: str = "") -> dict[str, Any]:
        order = [str(d.get("slug") or "") for d in config_store.list_domains() if d.get("slug")]
        return {"tree": build_library_tree(config_store.get_corpus_library_dir(), keyword=keyword, domain_order=order)}

    @app.get("/api/library/doc")
    def library_doc(path: str = Query(..., alias="path")) -> JSONResponse:
        try:
            doc = read_library_document(config_store.get_corpus_library_dir(), path)
            doc_domain = doc["rel_path"].split("/", 1)[0] if "/" in doc["rel_path"] else ""
            item_meta = (
                db.get_by_uid(doc["work_uid"])
                if doc.get("work_uid")
                else (db.get_by_item_id(doc["item_id"], domain=doc_domain) if doc.get("item_id") else None)
            )
            media_exists = False
            if item_meta and item_meta.get("media_archive_rel_path"):
                media_exists = (config_store.get_media_archive_dir() / str(item_meta["media_archive_rel_path"])).exists()
            return JSONResponse({**doc, "item_meta": item_meta, "media_exists": media_exists})
        except PathTraversalError as exc:
            return JSONResponse(status_code=403, content={"error": str(exc)})
        except FileNotFoundError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc)})

    @app.get("/api/library/asset")
    def library_asset(path: str = Query(..., alias="path")) -> Response:
        try:
            target = resolve_safe_subpath(config_store.get_corpus_library_dir(), path)
        except PathTraversalError as exc:
            return JSONResponse(status_code=403, content={"error": str(exc)})
        if not target.is_file():
            return JSONResponse(status_code=404, content={"error": "资源不存在"})
        mime, _ = mimetypes.guess_type(str(target))
        return FileResponse(path=str(target), media_type=mime or "application/octet-stream")

    @app.get("/api/library/agent_pack_stats")
    def agent_pack_stats(
        domain: str = Query("", alias="domain"),
        scope: str = Query("topic", alias="scope"),
        tier: str = Query("full", alias="tier"),
        doc: str = Query("", alias="doc"),
    ) -> JSONResponse:
        try:
            dom_label = ""
            if domain:
                dm = config_store.get_domain(domain)
                if dm:
                    dom_label = str(dm.get("label") or domain)
            stats = compute_agent_pack_stats(
                corpus_library_dir=config_store.get_corpus_library_dir(),
                domain=domain,
                domain_label=dom_label,
                scope=scope,
                tier=tier,
                rel_doc_path=doc,
            )
            return JSONResponse(stats)
        except PathTraversalError as exc:
            return JSONResponse(status_code=403, content={"error": str(exc)})
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})

    @app.get("/api/library/export_agent_pack")
    def export_agent_pack(
        domain: str = Query("", alias="domain"),
        scope: str = Query("topic", alias="scope"),
        tier: str = Query("full", alias="tier"),
        doc: str = Query("", alias="doc"),
    ) -> Response:
        try:
            dom_label = ""
            if domain:
                dm = config_store.get_domain(domain)
                if dm:
                    dom_label = str(dm.get("label") or domain)
            data, filename = export_agent_knowledge_pack(
                corpus_library_dir=config_store.get_corpus_library_dir(),
                domain=domain,
                domain_label=dom_label,
                scope=scope,
                tier=tier,
                rel_doc_path=doc,
            )
            encoded = quote(filename, safe="")
            return Response(
                content=data,
                media_type="text/markdown; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="Agent_Knowledge_Pack.md"; filename*=UTF-8\'\'{encoded}'
                },
            )
        except PathTraversalError as exc:
            return JSONResponse(status_code=403, content={"error": str(exc)})
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        except FileNotFoundError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc)})

    @app.get("/api/library/export_docx")
    def export_docx(doc: str = Query(..., alias="doc")) -> Response:
        try:
            data, filename = export_markdown_to_docx_bytes(
                corpus_library_dir=config_store.get_corpus_library_dir(),
                rel_md_path=doc,
            )
            ascii_fallback = "export.docx"
            encoded = quote(filename, safe="")
            return Response(
                content=data,
                media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                headers={
                    "Content-Disposition": f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded}"
                },
            )
        except PathTraversalError as exc:
            return JSONResponse(status_code=403, content={"error": str(exc)})
        except FileNotFoundError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc)})

    eff_static_dir = (paths.app_dir / "static") if (paths.app_dir / "static").is_dir() else STATIC_DIR
    if eff_static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(eff_static_dir)), name="static")

    @app.get("/")
    def index_page() -> FileResponse:
        return FileResponse(str(eff_static_dir / "index.html"))

    @app.get("/favicon.ico")
    def favicon() -> Response:
        ico = eff_static_dir / "assets" / "favicon.ico"
        if ico.is_file():
            return FileResponse(path=str(ico), media_type="image/x-icon")
        return Response(status_code=204)

    return app
