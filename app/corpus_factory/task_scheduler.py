"""Persistent multi-task suspended store for manual verification pause & real resume scheduling."""

from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from corpus_factory.models import ChapterMarker, SubtitleSegment, WorkMetadata


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def serialize_work_metadata(work: WorkMetadata) -> dict[str, Any]:
    return asdict(work)


def deserialize_work_metadata(raw: dict[str, Any]) -> WorkMetadata:
    chapters = [
        ChapterMarker(start_sec=float(c.get("start_sec") or 0.0), title=str(c.get("title") or ""))
        for c in (raw.get("chapters") or [])
        if isinstance(c, dict)
    ]
    subtitles = [
        SubtitleSegment(
            start_sec=float(s.get("start_sec") or 0.0),
            end_sec=float(s.get("end_sec") or 0.0),
            text=str(s.get("text") or ""),
        )
        for s in (raw.get("subtitles") or [])
        if isinstance(s, dict)
    ]
    return WorkMetadata(
        platform=str(raw.get("platform") or ""),
        item_id=str(raw.get("item_id") or ""),
        domain=str(raw.get("domain") or ""),
        creator_slug=str(raw.get("creator_slug") or "_singles"),
        work_type="image" if raw.get("work_type") == "image" else "video",
        canonical_url=str(raw.get("canonical_url") or ""),
        title=str(raw.get("title") or ""),
        harvest_scope="single" if raw.get("harvest_scope") == "single" else "creator",
        is_top=bool(raw.get("is_top", False)),
        publish_ts=int(raw.get("publish_ts") or 0),
        publish_date=str(raw.get("publish_date") or "00000000"),
        duration_sec=float(raw.get("duration_sec") or 0.0),
        digg_count=int(raw.get("digg_count") or 0),
        collect_count=int(raw.get("collect_count") or 0),
        comment_count=int(raw.get("comment_count") or 0),
        share_count=int(raw.get("share_count") or 0),
        video_url=str(raw.get("video_url") or ""),
        video_urls=dict(raw.get("video_urls") or {}),
        image_urls=[str(u) for u in (raw.get("image_urls") or []) if u],
        source_creator=str(raw.get("source_creator") or ""),
        chapters=chapters,
        subtitles=subtitles,
        user_note=str(raw.get("user_note") or ""),
        single_perspective=str(raw.get("single_perspective") or "domain_lens"),
        content_type_hint=str(raw.get("content_type_hint") or ""),
    )


class SuspendedTaskStore:
    """Atomically persists multiple suspended tasks keyed by task_id inside user_data/tmp/ (M05)."""

    def __init__(self, file_path: Path) -> None:
        self.file_path = file_path.resolve()
        self._lock = threading.RLock()
        self._suppression = self.file_path.with_suffix(".suppressed.json")
        self.resume_lock = threading.Lock()

    def has_corrupt_file(self) -> bool:
        with self._lock:
            if not self.file_path.is_file():
                return False
            try:
                raw = json.loads(self.file_path.read_text(encoding="utf-8-sig"))
            except ValueError:
                return True
            if not isinstance(raw, dict):
                return True
            if raw.get("schema_role") == "v110_db_projection" and (
                    raw.get("source_db_version") != 2 or "tasks" not in raw):
                return True
            if "tasks" in raw:
                return not isinstance(raw["tasks"], dict) or any(
                    not isinstance(v, dict) or not k or v.get("task_id") != k
                    for k, v in raw["tasks"].items()
                )
            if raw and not raw.get("task_id"):
                return True
            return False

    def _read_all_unlocked(self) -> dict[str, dict[str, Any]]:
        if not self.file_path.is_file():
            return {}
        try:
            raw = json.loads(self.file_path.read_text(encoding="utf-8-sig"))
        except ValueError:
            return {}
        if not isinstance(raw, dict):
            return {}
        # Migrate legacy single-record format transparently
        if "tasks" in raw and isinstance(raw["tasks"], dict):
            return {str(k): dict(v) for k, v in raw["tasks"].items() if isinstance(v, dict) and v.get("task_id")}
        if raw.get("task_id"):
            tid = str(raw["task_id"])
            return {tid: raw}
        return {}

    def _write_all_unlocked(self, tasks: dict[str, dict[str, Any]]) -> None:
        if not tasks:
            if self.file_path.exists():
                self.file_path.unlink()
            tmp = self.file_path.with_suffix(".json.tmp")
            if tmp.exists():
                tmp.unlink()
            return
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.file_path.with_suffix(".json.tmp")
        data = {"tasks": tasks}
        if all(t.get("job_id") for t in tasks.values()):
            data.update(schema_role="v110_db_projection", source_db_version=2)
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.file_path)

    def quarantine_corrupt_file(self) -> Path | None:
        with self._lock:
            if not self.has_corrupt_file():
                return None
            dest = self.file_path.with_suffix(f".corrupt_{time.time_ns()}.json")
            return self.file_path.rename(dest)

    def prepare_legacy_import(self) -> None:
        # 兼容同步任务和投影同时存在。只让旧记录进入迁移事务。
        with self._lock:
            if not self.file_path.exists() or self.has_corrupt_file():
                return
            raw = json.loads(self.file_path.read_text("utf-8-sig"))
            if raw.get("schema_role") != "v110_db_projection":
                tasks = self._read_all_unlocked()
                legacy = {k: t for k, t in tasks.items() if not t.get("job_id")}
                if len(legacy) != len(tasks):
                    self._write_all_unlocked(legacy)

    def _suppressed(self) -> dict[str, int]:
        if not self._suppression.exists():
            return {}
        return json.loads(self._suppression.read_text("utf8"))

    def is_projection_suppressed(self, job_id: str = "") -> bool:
        with self._lock:
            hidden = self._suppressed()
            return job_id in hidden if job_id else bool(hidden)

    def clear_projection(self, task_id: str = "", *, paused_jobs=()) -> int:
        # 先持久化被清理的代次，再移除文件。新一代重新挂起仍可见。
        with self._lock:
            hidden = self._suppressed()
            for t in self.list_all():
                if t.get("job_id") and "execution_gen" in t and (not task_id or task_id == t["task_id"]):
                    hidden[t["job_id"]] = t["execution_gen"]
            for job in paused_jobs:
                if not task_id or task_id == (job.get("legacy_task_id") or job["job_id"]):
                    hidden[job["job_id"]] = job["execution_gen"]
            if hidden:
                self.file_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._suppression.with_suffix(".tmp")
                tmp.write_text(json.dumps(hidden), encoding="utf8")
                tmp.replace(self._suppression)
            return self.clear(task_id)

    def sync_from_jobs(self, paused_jobs, *, preserve_legacy: bool = False, items_by_job: dict | None = None) -> None:
        with self._lock:
            tasks = {}
            if preserve_legacy and self.file_path.is_file():
                if self.has_corrupt_file():
                    self.quarantine_corrupt_file()
                elif json.loads(self.file_path.read_text("utf-8-sig")).get("schema_role") != "v110_db_projection":
                    tasks = {k: t for k, t in self._read_all_unlocked().items() if not t.get("job_id")}
            hidden = self._suppressed()
            for job in paused_jobs:
                jid = job["job_id"]
                gen = job.get("execution_gen", 0)
                if job.get("status") != "paused_auth" or hidden.get(jid) == gen:
                    continue
                tid = job.get("legacy_task_id") or jid
                from corpus_factory.security import sanitize_persisted_options
                payload = sanitize_persisted_options(json.loads(job.get("options_json") or "{}"))
                payload.update(domain=job["domain"], url=job.get("target_url", ""),
                               creator_slug=job.get("creator_slug", ""))
                cursor = json.loads(job.get("cursor_json") or "{}")
                if not isinstance(cursor, dict):
                    cursor = {}
                if items_by_job and jid in items_by_job:
                    job_items = items_by_job[jid] or []
                    if "discovered_works" not in cursor:
                        disc = []
                        for it in job_items:
                            raw_meta = it.get("metadata_json")
                            if raw_meta:
                                try:
                                    disc.append(json.loads(raw_meta))
                                except Exception:
                                    pass
                        cursor["discovered_works"] = disc
                    if "completed_item_ids" not in cursor:
                        cursor["completed_item_ids"] = sorted(
                            str(it.get("item_id") or "")
                            for it in job_items
                            if it.get("status") in ("succeeded", "skipped_existing") and it.get("item_id")
                        )
                cursor.setdefault("discovery_complete", bool(job.get("discovery_complete")))
                cursor.setdefault("resume_page_index", int(cursor.get("next_page_index") or 0))
                tasks[tid] = dict(task_id=tid, job_id=jid, execution_gen=gen,
                                  task_kind=job["job_kind"], platform=job["platform"], payload=payload,
                                  cursor=cursor,
                                  suspend_reason=job.get("error_summary", ""),
                                  suspended_at=job.get("paused_at") or job.get("updated_at"))
            self._write_all_unlocked(tasks)

    def save(
        self,
        *,
        task_kind: str,
        platform: str,
        payload: dict[str, Any],
        suspend_reason: str,
        cursor: dict[str, Any] | None = None,
        task_id: str = "",
    ) -> dict[str, Any]:
        tid = task_id or f"sus_{uuid.uuid4().hex[:10]}"
        record = {
            "task_id": tid,
            "task_kind": task_kind,
            "platform": platform,
            "payload": payload,
            "suspend_reason": suspend_reason,
            "cursor": cursor or {},
            "suspended_at": _now_iso(),
        }
        with self._lock:
            tasks = self._read_all_unlocked()
            tasks[tid] = record
            self._write_all_unlocked(tasks)
        return record

    def list_all(self) -> list[dict[str, Any]]:
        with self._lock:
            tasks = self._read_all_unlocked()
            return sorted(tasks.values(), key=lambda x: str(x.get("suspended_at") or ""), reverse=True)

    def load(self, task_id: str = "") -> dict[str, Any] | None:
        with self._lock:
            tasks = self._read_all_unlocked()
            if task_id:
                return tasks.get(task_id)
            if not tasks:
                return None
            return sorted(tasks.values(), key=lambda x: str(x.get("suspended_at") or ""), reverse=True)[0]

    def clear(self, task_id: str = "") -> int:
        with self._lock:
            tmp = self.file_path.with_suffix(".json.tmp")
            if not self.file_path.is_file():
                if not task_id and tmp.exists():
                    tmp.unlink()
                return 0
            try:
                raw = json.loads(self.file_path.read_text(encoding="utf-8-sig"))
                corrupt = not isinstance(raw, dict) or ("tasks" in raw and not isinstance(raw["tasks"], dict))
            except ValueError:
                raw = None
                corrupt = True
            if corrupt:
                if self.file_path.exists():
                    self.file_path.unlink()
                if tmp.exists():
                    tmp.unlink()
                return 1
            tasks = self._read_all_unlocked()
            if not task_id:
                removed = len(tasks)
                self._write_all_unlocked({})
                return removed
            if task_id in tasks:
                tasks.pop(task_id, None)
                self._write_all_unlocked(tasks)
                return 1
            return 0
