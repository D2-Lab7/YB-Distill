"""SQLite WAL state store persisting canonical_url, four-track metadata, and media archive links."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from corpus_factory.models import WorkMetadata, classify_content_status

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS works (
    work_uid TEXT PRIMARY KEY,
    item_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    domain TEXT NOT NULL,
    creator_slug TEXT NOT NULL,
    harvest_scope TEXT NOT NULL DEFAULT 'creator',
    work_type TEXT NOT NULL DEFAULT 'video',
    content_type TEXT NOT NULL DEFAULT 'speech_standard',
    canonical_url TEXT NOT NULL,
    is_top INTEGER NOT NULL DEFAULT 0,
    publish_ts INTEGER NOT NULL DEFAULT 0,
    publish_date TEXT NOT NULL DEFAULT '00000000',
    duration_sec REAL NOT NULL DEFAULT 0.0,
    title TEXT NOT NULL DEFAULT '',
    source_creator TEXT NOT NULL DEFAULT '',
    digg_count INTEGER NOT NULL DEFAULT 0,
    collect_count INTEGER NOT NULL DEFAULT 0,
    comment_count INTEGER NOT NULL DEFAULT 0,
    share_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    content_status TEXT NOT NULL DEFAULT 'pending',
    subtitle_source TEXT NOT NULL DEFAULT '',
    vad_speech_ratio REAL NOT NULL DEFAULT 0.0,
    transcript_chars INTEGER NOT NULL DEFAULT 0,
    ocr_status TEXT NOT NULL DEFAULT '',
    ocr_chars INTEGER NOT NULL DEFAULT 0,
    keyframe_count INTEGER NOT NULL DEFAULT 0,
    output_md_path TEXT NOT NULL DEFAULT '',
    media_archive_rel_path TEXT NOT NULL DEFAULT '',
    media_retained INTEGER NOT NULL DEFAULT 0,
    user_note TEXT NOT NULL DEFAULT '',
    single_perspective TEXT NOT NULL DEFAULT 'domain_lens',
    error_message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_works_item_id ON works(item_id);
CREATE INDEX IF NOT EXISTS idx_works_domain_scope ON works(domain, harvest_scope);
CREATE INDEX IF NOT EXISTS idx_works_creator ON works(platform, domain, creator_slug);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def make_work_uid(platform: str, domain: str, harvest_scope: str, creator_slug: str, item_id: str) -> str:
    return f"{platform}:{domain}:{harvest_scope}:{creator_slug}:{item_id}"


class StateDB:
    """Thread-safe SQLite store closing every connection cleanly in finally blocks."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path.resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.db_path), timeout=30.0)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute("PRAGMA synchronous=NORMAL;")
        return con

    def _init_schema(self) -> None:
        con = self._connect()
        try:
            con.executescript(SCHEMA_SQL)
            con.commit()
        finally:
            con.close()

    def upsert_work(
        self,
        work: WorkMetadata,
        *,
        status: str = "completed",
        content_type: str = "",
        subtitle_source: str = "",
        vad_speech_ratio: float = 0.0,
        transcript_chars: int = 0,
        ocr_status: str = "",
        ocr_chars: int = 0,
        keyframe_count: int = 0,
        output_md_path: str = "",
        media_archive_rel_path: str = "",
        media_retained: bool = False,
        error_message: str = "",
    ) -> str:
        if not (work.canonical_url or "").strip():
            raise ValueError(f"Fail-Loud：作品 {work.item_id} 缺少永久 canonical_url，禁止入库。")

        uid = make_work_uid(work.platform, work.domain, work.harvest_scope, work.creator_slug, work.item_id)
        eff_ctype = content_type or work.content_type_hint or (
            "image_carousel" if work.work_type == "image" else "speech_standard"
        )
        content_status = classify_content_status(
            status=status,
            content_type=eff_ctype,
            transcript_chars=transcript_chars,
            ocr_chars=ocr_chars,
            keyframe_count=keyframe_count,
            image_count=len(work.image_urls),
        )
        now = _now_iso()

        con = self._connect()
        try:
            con.execute(
                """
                INSERT INTO works (
                    work_uid, item_id, platform, domain, creator_slug, harvest_scope,
                    work_type, content_type, canonical_url, is_top, publish_ts, publish_date,
                    duration_sec, title, source_creator, digg_count, collect_count, comment_count,
                    share_count, status, content_status, subtitle_source, vad_speech_ratio,
                    transcript_chars, ocr_status, ocr_chars, keyframe_count, output_md_path,
                    media_archive_rel_path, media_retained, user_note, single_perspective,
                    error_message, created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                ON CONFLICT(work_uid) DO UPDATE SET
                    work_type=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.work_type ELSE excluded.work_type END,
                    content_type=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.content_type ELSE excluded.content_type END,
                    canonical_url=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.canonical_url ELSE excluded.canonical_url END,
                    is_top=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.is_top ELSE excluded.is_top END,
                    publish_ts=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.publish_ts ELSE excluded.publish_ts END,
                    publish_date=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.publish_date ELSE excluded.publish_date END,
                    duration_sec=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.duration_sec ELSE excluded.duration_sec END,
                    title=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.title ELSE excluded.title END,
                    source_creator=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.source_creator ELSE excluded.source_creator END,
                    digg_count=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.digg_count ELSE excluded.digg_count END,
                    collect_count=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.collect_count ELSE excluded.collect_count END,
                    comment_count=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.comment_count ELSE excluded.comment_count END,
                    share_count=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.share_count ELSE excluded.share_count END,
                    status=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.status ELSE excluded.status END,
                    content_status=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.content_status ELSE excluded.content_status END,
                    subtitle_source=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.subtitle_source ELSE excluded.subtitle_source END,
                    vad_speech_ratio=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.vad_speech_ratio ELSE excluded.vad_speech_ratio END,
                    transcript_chars=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.transcript_chars ELSE excluded.transcript_chars END,
                    ocr_status=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.ocr_status ELSE excluded.ocr_status END,
                    ocr_chars=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.ocr_chars ELSE excluded.ocr_chars END,
                    keyframe_count=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.keyframe_count ELSE excluded.keyframe_count END,
                    output_md_path=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.output_md_path ELSE excluded.output_md_path END,
                    media_archive_rel_path=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.media_archive_rel_path WHEN excluded.media_archive_rel_path != '' THEN excluded.media_archive_rel_path ELSE works.media_archive_rel_path END,
                    media_retained=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.media_retained WHEN excluded.media_retained = 1 THEN 1 ELSE works.media_retained END,
                    user_note=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.user_note ELSE excluded.user_note END,
                    single_perspective=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.single_perspective ELSE excluded.single_perspective END,
                    error_message=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.error_message ELSE excluded.error_message END,
                    updated_at=CASE WHEN works.status = 'completed' AND excluded.status != 'completed' THEN works.updated_at ELSE excluded.updated_at END
                """,
                (
                    uid,
                    work.item_id,
                    work.platform,
                    work.domain,
                    work.creator_slug,
                    work.harvest_scope,
                    work.work_type,
                    eff_ctype,
                    work.canonical_url,
                    1 if work.is_top else 0,
                    int(work.publish_ts or 0),
                    work.publish_date or "00000000",
                    float(work.duration_sec or 0.0),
                    work.title or "",
                    work.source_creator or "",
                    int(work.digg_count or 0),
                    int(work.collect_count or 0),
                    int(work.comment_count or 0),
                    int(work.share_count or 0),
                    status,
                    content_status,
                    subtitle_source,
                    float(vad_speech_ratio or 0.0),
                    int(transcript_chars or 0),
                    ocr_status,
                    int(ocr_chars or 0),
                    int(keyframe_count or 0),
                    output_md_path,
                    media_archive_rel_path,
                    1 if media_retained else 0,
                    work.user_note or "",
                    work.single_perspective or "domain_lens",
                    error_message,
                    now,
                    now,
                ),
            )
            con.commit()
            return uid
        finally:
            con.close()

    def get_by_uid(self, work_uid: str) -> dict[str, Any] | None:
        con = self._connect()
        try:
            row = con.execute("SELECT * FROM works WHERE work_uid = ? LIMIT 1", (work_uid,)).fetchone()
            return dict(row) if row else None
        finally:
            con.close()

    def get_by_output_md_path(self, rel_path: str) -> dict[str, Any] | None:
        norm = (rel_path or "").replace("\\", "/").strip()
        if not norm:
            return None
        con = self._connect()
        try:
            row = con.execute(
                "SELECT * FROM works WHERE output_md_path = ? ORDER BY updated_at DESC LIMIT 1",
                (norm,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            con.close()

    def get_by_item_id(self, item_id: str, *, domain: str = "", creator_slug: str = "") -> dict[str, Any] | None:
        """Exact lookup by work_uid first; fallback to scoped item_id (fails if ambiguous across domains)."""
        con = self._connect()
        try:
            row = con.execute("SELECT * FROM works WHERE work_uid = ? LIMIT 1", (item_id,)).fetchone()
            if row:
                return dict(row)
            clauses = ["item_id = ?"]
            params: list[Any] = [item_id]
            if domain:
                clauses.append("domain = ?")
                params.append(domain)
            if creator_slug:
                clauses.append("creator_slug = ?")
                params.append(creator_slug)
            rows = con.execute(
                f"SELECT * FROM works WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC",
                params,
            ).fetchall()
            if not rows:
                return None
            if len(rows) > 1:
                raise ValueError(
                    f"Fail-Loud：作品 {item_id} 存在 {len(rows)} 条歧义记录，请使用精确 work_uid 操作以防串写。"
                )
            return dict(rows[0])
        finally:
            con.close()

    def list_works(
        self,
        *,
        domain: str = "",
        harvest_scope: str = "",
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if domain:
            clauses.append("domain = ?")
            params.append(domain)
        if harvest_scope:
            clauses.append("harvest_scope = ?")
            params.append(harvest_scope)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM works {where} ORDER BY updated_at DESC LIMIT ?"
        params.append(int(limit))
        con = self._connect()
        try:
            rows = con.execute(sql, params).fetchall()
            return [dict(r) for r in rows]
        finally:
            con.close()

    def update_media_archive(
        self,
        work_uid: str,
        *,
        media_archive_rel_path: str,
        media_retained: bool = True,
        status: str | None = None,
        content_type: str | None = None,
        keyframe_count: int | None = None,
        output_md_path: str | None = None,
        subtitle_source: str | None = None,
        vad_speech_ratio: float | None = None,
        transcript_chars: int | None = None,
        ocr_status: str | None = None,
        ocr_chars: int | None = None,
        error_message: str | None = None,
    ) -> bool:
        """Strictly update ONE row matched by primary key work_uid (H05)."""
        sets = ["media_archive_rel_path = ?", "media_retained = ?", "updated_at = ?"]
        params: list[Any] = [media_archive_rel_path, 1 if media_retained else 0, _now_iso()]
        optional_fields: tuple[tuple[str, Any], ...] = (
            ("status", status),
            ("content_type", content_type),
            ("keyframe_count", int(keyframe_count) if keyframe_count is not None else None),
            ("output_md_path", output_md_path),
            ("subtitle_source", subtitle_source),
            ("vad_speech_ratio", float(vad_speech_ratio) if vad_speech_ratio is not None else None),
            ("transcript_chars", int(transcript_chars) if transcript_chars is not None else None),
            ("ocr_status", ocr_status),
            ("ocr_chars", int(ocr_chars) if ocr_chars is not None else None),
            ("error_message", error_message),
        )
        for col, val in optional_fields:
            if val is not None:
                sets.append(f"{col} = ?")
                params.append(val)
        con = self._connect()
        try:
            cur_row = con.execute("SELECT * FROM works WHERE work_uid = ? LIMIT 1", (work_uid,)).fetchone()
            if cur_row is None:
                raise ValueError(f"Fail-Loud：按 work_uid={work_uid!r} 未找到目标记录。")
            eff_status = status if status is not None else str(cur_row["status"])
            eff_ctype = content_type if content_type is not None else str(cur_row["content_type"])
            eff_t_chars = int(transcript_chars) if transcript_chars is not None else int(cur_row["transcript_chars"])
            eff_o_chars = int(ocr_chars) if ocr_chars is not None else int(cur_row["ocr_chars"])
            eff_kf = int(keyframe_count) if keyframe_count is not None else int(cur_row["keyframe_count"])
            new_cs = classify_content_status(
                status=eff_status,
                content_type=eff_ctype,
                transcript_chars=eff_t_chars,
                ocr_chars=eff_o_chars,
                keyframe_count=eff_kf,
            )
            sets.append("content_status = ?")
            params.append(new_cs)
            params.append(work_uid)
            cur = con.execute(
                f"UPDATE works SET {', '.join(sets)} WHERE work_uid = ?",
                params,
            )
            if cur.rowcount != 1:
                con.rollback()
                raise ValueError(f"Fail-Loud：按 work_uid={work_uid!r} 更新命中行数异常（actual={cur.rowcount}）。")
            con.commit()
            return True
        finally:
            con.close()

    def is_completed(self, platform: str, domain: str, item_id: str) -> bool:
        con = self._connect()
        try:
            row = con.execute(
                "SELECT 1 FROM works WHERE platform = ? AND domain = ? AND item_id = ? AND status = 'completed' LIMIT 1",
                (platform, domain, item_id),
            ).fetchone()
            return row is not None
        finally:
            con.close()

    def summary(self) -> dict[str, Any]:
        con = self._connect()
        try:
            total = int(con.execute("SELECT COUNT(*) FROM works").fetchone()[0])
            by_platform = {
                str(r[0]): int(r[1])
                for r in con.execute("SELECT platform, COUNT(*) FROM works GROUP BY platform").fetchall()
            }
            by_track = {
                str(r[0]): int(r[1])
                for r in con.execute("SELECT content_type, COUNT(*) FROM works GROUP BY content_type").fetchall()
            }
            retained = int(con.execute("SELECT COUNT(*) FROM works WHERE media_retained = 1").fetchone()[0])
            return {
                "total_works": total,
                "by_platform": by_platform,
                "by_track": by_track,
                "media_retained_count": retained,
            }
        finally:
            con.close()

    def count_by_domain(self, domain: str) -> int:
        con = self._connect()
        try:
            row = con.execute("SELECT COUNT(*) FROM works WHERE domain = ?", (domain,)).fetchone()
            return int(row[0]) if row else 0
        finally:
            con.close()

    def counts_by_domain(self) -> dict[str, int]:
        con = self._connect()
        try:
            rows = con.execute("SELECT domain, COUNT(*) FROM works GROUP BY domain").fetchall()
            return {str(r[0]): int(r[1]) for r in rows}
        finally:
            con.close()

    def delete_work(self, work_uid: str) -> dict[str, Any] | None:
        con = self._connect()
        try:
            row = con.execute("SELECT * FROM works WHERE work_uid = ? LIMIT 1", (work_uid,)).fetchone()
            if row is None:
                return None
            cur = con.execute("DELETE FROM works WHERE work_uid = ?", (work_uid,))
            if cur.rowcount != 1:
                con.rollback()
                raise ValueError(f"Fail-Loud：按 work_uid={work_uid!r} 删除命中行数异常（actual={cur.rowcount}）。")
            con.commit()
            return dict(row)
        finally:
            con.close()

    def delete_by_domain(self, domain: str) -> int:
        con = self._connect()
        try:
            cur = con.execute("DELETE FROM works WHERE domain = ?", (domain,))
            count = int(cur.rowcount or 0)
            con.commit()
            return count
        finally:
            con.close()

    def move_work_domain(
        self,
        old_work_uid: str,
        *,
        new_domain: str,
        new_output_md_path: str,
        new_media_archive_rel_path: str | None = None,
    ) -> dict[str, Any]:
        """Atomically move one work row to a target domain and recompute its primary work_uid."""
        con = self._connect()
        try:
            cur_row = con.execute("SELECT * FROM works WHERE work_uid = ? LIMIT 1", (old_work_uid,)).fetchone()
            if cur_row is None:
                raise ValueError(f"Fail-Loud：未找到待移动记录 work_uid={old_work_uid!r}。")
            row = dict(cur_row)
            new_uid = make_work_uid(
                str(row["platform"]),
                new_domain,
                str(row["harvest_scope"]),
                str(row["creator_slug"]),
                str(row["item_id"]),
            )
            if new_uid != old_work_uid:
                exists = con.execute("SELECT 1 FROM works WHERE work_uid = ? LIMIT 1", (new_uid,)).fetchone()
                if exists is not None:
                    raise ValueError(f"目标专题已存在相同作品记录（work_uid={new_uid}），已拒绝覆盖。")
            eff_arch = (
                new_media_archive_rel_path
                if new_media_archive_rel_path is not None
                else str(row.get("media_archive_rel_path") or "")
            )
            cur = con.execute(
                """
                UPDATE works
                SET work_uid = ?, domain = ?, output_md_path = ?, media_archive_rel_path = ?, updated_at = ?
                WHERE work_uid = ?
                """,
                (new_uid, new_domain, new_output_md_path, eff_arch, _now_iso(), old_work_uid),
            )
            if cur.rowcount != 1:
                con.rollback()
                raise ValueError(f"Fail-Loud：移动作品命中行数异常（actual={cur.rowcount}）。")
            updated = con.execute("SELECT * FROM works WHERE work_uid = ? LIMIT 1", (new_uid,)).fetchone()
            con.commit()
            return dict(updated) if updated else {**row, "work_uid": new_uid, "domain": new_domain, "output_md_path": new_output_md_path, "media_archive_rel_path": eff_arch}
        finally:
            con.close()
