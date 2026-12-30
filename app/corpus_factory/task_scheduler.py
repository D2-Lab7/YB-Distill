"""Persistent multi-task suspended store for manual verification pause & real resume scheduling."""

from __future__ import annotations

import json
import threading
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
        self._lock = threading.Lock()
        self.resume_lock = threading.Lock()

    def has_corrupt_file(self) -> bool:
        with self._lock:
            if not self.file_path.is_file():
                return False
            try:
                raw = json.loads(self.file_path.read_text(encoding="utf-8"))
            except Exception:
                return True
            if not isinstance(raw, dict):
                return True
            if "tasks" in raw:
                return not isinstance(raw["tasks"], dict)
            if raw and not raw.get("task_id"):
                return True
            return False

    def _read_all_unlocked(self) -> dict[str, dict[str, Any]]:
        if not self.file_path.is_file():
            return {}
        try:
            raw = json.loads(self.file_path.read_text(encoding="utf-8"))
        except Exception:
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
        tmp.write_text(json.dumps({"tasks": tasks}, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.file_path)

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
                raw = json.loads(self.file_path.read_text(encoding="utf-8"))
                corrupt = not isinstance(raw, dict) or ("tasks" in raw and not isinstance(raw["tasks"], dict))
            except Exception:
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
