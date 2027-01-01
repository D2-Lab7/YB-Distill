"""SQLite WAL state store persisting canonical_url, four-track metadata, and media archive links."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import sqlite3
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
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


_EXTRA_COLUMNS = (
    "last_job_id TEXT NOT NULL DEFAULT ''",
    "error_class TEXT NOT NULL DEFAULT ''",
    "error_code TEXT NOT NULL DEFAULT ''",
    "attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0)",
    "last_attempt_at TEXT NOT NULL DEFAULT ''",
    "delivery_mode TEXT NOT NULL DEFAULT ''",
)
_WORKS_DDL, _OLD_INDEXES = SCHEMA_SQL.split(");", 1)
_NEW_SCHEMA = """
CREATE INDEX IF NOT EXISTS idx_works_status_domain ON works(domain, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    backup_path TEXT NOT NULL DEFAULT '',
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS capture_jobs (
    job_id TEXT PRIMARY KEY,
    client_request_id TEXT UNIQUE,
    job_kind TEXT NOT NULL CHECK (job_kind IN ('creator_harvest', 'single_capture', 'redownload_media', 'retry_failed_pool')),
    legacy_task_id TEXT UNIQUE,
    platform TEXT NOT NULL CHECK (length(platform) > 0),
    domain TEXT NOT NULL CHECK (length(domain) > 0),
    target_kind TEXT NOT NULL CHECK (target_kind IN ('creator', 'playlist', 'single', 'redownload', 'retry_batch')),
    target_url TEXT NOT NULL DEFAULT '',
    creator_slug TEXT NOT NULL DEFAULT '_singles',
    creator_name TEXT NOT NULL DEFAULT '',
    options_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN (
        'queued', 'discovering', 'pending_selection', 'running', 'pausing',
        'paused_user', 'paused_auth', 'paused_circuit_breaker', 'interrupted',
        'completed', 'completed_with_issues', 'failed_fatal', 'cancelled'
    )),
    archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
    archived_at TEXT NOT NULL DEFAULT '',
    discovery_complete INTEGER NOT NULL DEFAULT 0 CHECK (discovery_complete IN (0, 1)),
    discovery_stop_reason TEXT NOT NULL DEFAULT '',
    cursor_json TEXT NOT NULL DEFAULT '{}',
    page_raw_count INTEGER NOT NULL DEFAULT 0 CHECK (page_raw_count >= 0),
    page_valid_count INTEGER NOT NULL DEFAULT 0 CHECK (page_valid_count >= 0),
    page_inserted_count INTEGER NOT NULL DEFAULT 0 CHECK (page_inserted_count >= 0),
    page_duplicate_count INTEGER NOT NULL DEFAULT 0 CHECK (page_duplicate_count >= 0),
    page_rejected_count INTEGER NOT NULL DEFAULT 0 CHECK (page_rejected_count >= 0),
    total_discovered INTEGER NOT NULL DEFAULT 0 CHECK (total_discovered >= 0),
    pending_count INTEGER NOT NULL DEFAULT 0 CHECK (pending_count >= 0),
    running_count INTEGER NOT NULL DEFAULT 0 CHECK (running_count >= 0),
    succeeded_count INTEGER NOT NULL DEFAULT 0 CHECK (succeeded_count >= 0),
    skipped_existing_count INTEGER NOT NULL DEFAULT 0 CHECK (skipped_existing_count >= 0),
    skipped_permanent_count INTEGER NOT NULL DEFAULT 0 CHECK (skipped_permanent_count >= 0),
    skipped_unselected_count INTEGER NOT NULL DEFAULT 0 CHECK (skipped_unselected_count >= 0),
    failed_retryable_count INTEGER NOT NULL DEFAULT 0 CHECK (failed_retryable_count >= 0),
    failed_fatal_count INTEGER NOT NULL DEFAULT 0 CHECK (failed_fatal_count >= 0),
    paused_auth_count INTEGER NOT NULL DEFAULT 0 CHECK (paused_auth_count >= 0),
    interrupted_count INTEGER NOT NULL DEFAULT 0 CHECK (interrupted_count >= 0),
    cancelled_count INTEGER NOT NULL DEFAULT 0 CHECK (cancelled_count >= 0),
    consecutive_transient_failures INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_transient_failures >= 0),
    max_consecutive_failures INTEGER NOT NULL DEFAULT 3 CHECK (max_consecutive_failures >= 1),
    execution_gen INTEGER NOT NULL DEFAULT 0 CHECK (execution_gen >= 0),
    pause_reason TEXT NOT NULL DEFAULT '',
    error_class TEXT NOT NULL DEFAULT '',
    error_code TEXT NOT NULL DEFAULT '',
    error_summary TEXT NOT NULL DEFAULT '',
    parent_job_id TEXT NOT NULL DEFAULT '',
    resumed_count INTEGER NOT NULL DEFAULT 0 CHECK (resumed_count >= 0),
    created_at TEXT NOT NULL,
    started_at TEXT NOT NULL DEFAULT '',
    paused_at TEXT NOT NULL DEFAULT '',
    finished_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_jobs_status_updated ON capture_jobs(status, archived, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_domain_creator ON capture_jobs(domain, platform, creator_slug);

CREATE TABLE IF NOT EXISTS capture_job_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    seq_index INTEGER NOT NULL CHECK (seq_index >= 1),
    work_uid TEXT NOT NULL CHECK (length(work_uid) > 0),
    platform TEXT NOT NULL CHECK (length(platform) > 0),
    domain TEXT NOT NULL CHECK (length(domain) > 0),
    creator_slug TEXT NOT NULL CHECK (length(creator_slug) > 0),
    harvest_scope TEXT NOT NULL CHECK (harvest_scope IN ('creator', 'single')),
    item_id TEXT NOT NULL CHECK (length(item_id) > 0),
    canonical_url TEXT NOT NULL CHECK (length(canonical_url) > 0),
    title TEXT NOT NULL DEFAULT '',
    work_type TEXT NOT NULL DEFAULT 'video' CHECK (work_type IN ('video', 'image', 'audio', 'document')),
    selected INTEGER NOT NULL DEFAULT 1 CHECK (selected IN (0, 1)),
    metadata_json TEXT NOT NULL DEFAULT '{}',
    urls_fetched_at TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
        'pending', 'running', 'succeeded', 'skipped_existing', 'skipped_permanent',
        'skipped_unselected', 'failed_retryable', 'failed_fatal', 'paused_auth',
        'interrupted', 'cancelled'
    )),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    max_attempts INTEGER NOT NULL DEFAULT 3 CHECK (max_attempts >= 1),
    needs_url_refresh INTEGER NOT NULL DEFAULT 0 CHECK (needs_url_refresh IN (0, 1)),
    error_class TEXT NOT NULL DEFAULT '',
    error_code TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    delivery_mode TEXT NOT NULL DEFAULT '',
    last_stage TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL DEFAULT '',
    finished_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    UNIQUE(job_id, seq_index),
    UNIQUE(job_id, work_uid),
    FOREIGN KEY(job_id) REFERENCES capture_jobs(job_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_job_items_queue ON capture_job_items(job_id, status, selected, seq_index);
CREATE INDEX IF NOT EXISTS idx_job_items_work_uid ON capture_job_items(work_uid);
CREATE INDEX IF NOT EXISTS idx_job_items_status ON capture_job_items(status, domain);

CREATE TABLE IF NOT EXISTS publish_journal (
    journal_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL DEFAULT '',
    work_uid TEXT NOT NULL,
    phase TEXT NOT NULL CHECK (phase IN ('staged', 'publishing', 'committed', 'rolled_back')),
    manifest_json TEXT NOT NULL CHECK (length(manifest_json) > 2),
    tx_payload_json TEXT NOT NULL DEFAULT '{}',
    error_message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_publish_journal_phase ON publish_journal(phase, updated_at);
"""
SCHEMA_V2_SQL = (_WORKS_DDL.rstrip() + ",\n    " + ",\n    ".join(_EXTRA_COLUMNS)
                 + "\n);" + _OLD_INDEXES + _NEW_SCHEMA + "PRAGMA user_version = 2;")
_ITEM_STATUSES = (
    "pending", "running", "succeeded", "skipped_existing", "skipped_permanent",
    "skipped_unselected", "failed_retryable", "failed_fatal", "paused_auth",
    "interrupted", "cancelled",
)


class UnsupportedSchemaVersionError(RuntimeError):
    code = "UNSUPPORTED_SCHEMA_VERSION"


class DatabaseRecoveryRequiredError(RuntimeError):
    code = "DB_RECOVERY_REQUIRED"


class DatabaseSchemaCorruptError(RuntimeError):
    code = "DB_SCHEMA_CORRUPT"


class ClientRequestConflictError(RuntimeError):
    code = "CLIENT_REQUEST_ID_CONFLICT"
    status_code = 409


class StaleExecutionGenError(RuntimeError):
    code = "STALE_EXECUTION_GEN"


def _statements(script):
    return [sql.strip() for sql in script.split(";") if sql.strip()]


def _snapshot(con):
    digest = hashlib.sha256()
    count, latest = 0, None
    for row in con.execute("SELECT work_uid,status,content_status,updated_at FROM works ORDER BY work_uid"):
        count += 1
        latest = max(latest, row[3]) if latest is not None else row[3]
        digest.update((json.dumps(tuple(row), ensure_ascii=False, separators=(",", ":")) + "\n").encode())
    return count, latest, digest.hexdigest()


def _sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _version(con):
    return con.execute("PRAGMA user_version").fetchone()[0]


def _check(con, *, full=False):
    result = con.execute("PRAGMA integrity_check" if full else "PRAGMA quick_check").fetchall()
    if len(result) != 1 or result[0][0] != "ok":
        raise DatabaseSchemaCorruptError(f"DB_SCHEMA_CORRUPT: {result[:3]}")


def _schema_spec(con):
    tables = {}
    indexes = {}
    for kind, name, sql in con.execute(
        "SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' AND type IN ('table','index')"
    ):
        if kind == "table":
            tables[name] = tuple(tuple(row) for row in con.execute("SELECT * FROM pragma_table_info(?)", (name,)))
        else:
            indexes[name] = "".join(sql.lower().split())
    return tables, indexes


# 从同一份 DDL 派生列名、默认值及索引定义，避免另维护一份易漂移的清单。
with closing(sqlite3.connect(":memory:")) as _reference:
    for _sql in _statements(SCHEMA_V2_SQL):
        _reference.execute(_sql)
    _TABLES, _INDEXES = _schema_spec(_reference)
_FIELDS = {table: {row[1] for row in rows} for table, rows in _TABLES.items()}


def _verify(con, *, full=False):
    try:
        tables, indexes = _schema_spec(con)
        missing = [k for k, v in _TABLES.items() if tables.get(k) != v]
        missing += [k for k, v in _INDEXES.items() if indexes.get(k) != v]
        if missing or _version(con) != 2:
            raise DatabaseSchemaCorruptError(f"DB_SCHEMA_CORRUPT: 版本或结构异常 {missing}")
        if full and (con.execute("SELECT 1 FROM works WHERE status='failed' LIMIT 1").fetchone()
                     or con.execute("PRAGMA foreign_key_check").fetchone()):
            raise DatabaseSchemaCorruptError("DB_SCHEMA_CORRUPT: 旧失败状态或外键异常")
        _check(con, full=full)
    except sqlite3.DatabaseError as exc:
        raise DatabaseSchemaCorruptError(f"DB_SCHEMA_CORRUPT: {exc}") from exc


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def verify_fts5_available() -> bool:
    """Authoritative SQLite FTS5 availability probe shared by runtime, build, and cleanroom."""
    try:
        con = sqlite3.connect(":memory:")
        try:
            opts = {str(r[0]).upper() for r in con.execute("PRAGMA compile_options").fetchall()}
            if not any("ENABLE_FTS5" in o for o in opts):
                return False
            con.execute("CREATE VIRTUAL TABLE temp._fts5_probe USING fts5(content)")
            con.execute("INSERT INTO temp._fts5_probe VALUES ('yb distill probe')")
            row = con.execute(
                "SELECT count(*) FROM temp._fts5_probe WHERE _fts5_probe MATCH 'distill'"
            ).fetchone()
            con.execute("DROP TABLE temp._fts5_probe")
            return bool(row and row[0] == 1)
        finally:
            con.close()
    except sqlite3.Error:
        return False


def make_work_uid(platform: str, domain: str, harvest_scope: str, creator_slug: str, item_id: str) -> str:
    return f"{platform}:{domain}:{harvest_scope}:{creator_slug}:{item_id}"


class StateDB:
    """Thread-safe SQLite store closing every connection cleanly in finally blocks."""

    def __init__(self, db_path: Path, *, backups_dir=None, recovery_pending_path=None,
                 _migration_fault_hook=None, _post_commit_verify_hook=None) -> None:
        self.db_path = Path(db_path).resolve()
        base = self.db_path.parent
        base.mkdir(parents=True, exist_ok=True)
        self.backups_dir = Path(backups_dir or base / "backups").resolve()
        self.recovery_pending_path = Path(recovery_pending_path or base / "tmp" / ".db_recovery_pending.json")
        self._migration_fault_hook = _migration_fault_hook
        self._post_commit_verify_hook = _post_commit_verify_hook
        self._init_schema()

    def _fault(self, stage):
        if self._migration_fault_hook:
            self._migration_fault_hook(stage)

    @staticmethod
    def _configure(con, busy_timeout_ms=15000):
        if con.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise sqlite3.OperationalError("无法启用 WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute(f"PRAGMA busy_timeout={max(50, int(busy_timeout_ms))}")
        con.execute("PRAGMA foreign_keys=ON")

    def _connect(self, timeout_sec: float | None = None):
        py_timeout = 30.0 if timeout_sec is None else max(0.05, float(timeout_sec))
        busy_ms = 15000 if timeout_sec is None else max(50, int(float(timeout_sec) * 1000))
        con = sqlite3.connect(self.db_path, timeout=py_timeout)
        try:
            con.row_factory = sqlite3.Row
            self._configure(con, busy_timeout_ms=busy_ms)
            return con
        except BaseException:
            con.close()
            raise

    @contextmanager
    def transaction(self, timeout_sec: float | None = None):
        with closing(self._connect(timeout_sec=timeout_sec)) as con, con:
            con.execute("BEGIN IMMEDIATE")
            yield con

    @contextmanager
    def readonly_connection(self, timeout_sec: float = 1.0):
        """Open a lightweight read-only SQLite connection without acquiring BEGIN IMMEDIATE write lock."""
        eff_timeout = max(0.05, float(timeout_sec))
        busy_ms = max(50, int(eff_timeout * 1000))
        uri = f"{self.db_path.resolve().as_uri()}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=eff_timeout)
        try:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA query_only=ON")
            con.execute(f"PRAGMA busy_timeout={busy_ms}")
            yield con
        finally:
            con.close()

    def _backup(self, con):
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        stamp = f"{time.time_ns()}_{os.getpid()}_{secrets.token_hex(2)}"
        path = self.backups_dir / f"state_pre_v110_{stamp}.db"
        path.touch(exist_ok=False)
        with closing(sqlite3.connect(path)) as dest:
            con.backup(dest)
        if not path.stat().st_size:
            raise DatabaseSchemaCorruptError("备份为空")
        with closing(sqlite3.connect(path.as_uri() + "?immutable=1", uri=True)) as check:
            _check(check, full=True)
            return path, _snapshot(check), _sha256(path)

    def _begin_upgrade(self, con):
        for _ in range(3):
            before = _snapshot(con)
            backup, copied, digest = self._backup(con)
            if before != copied:
                continue
            self._fault("after_backup")
            con.execute("BEGIN IMMEDIATE")
            if _version(con) >= 2:
                con.rollback()
                raise DatabaseSchemaCorruptError("备份期间数据库版本变化，请重新打开")
            if before == _snapshot(con):
                return backup, digest
            con.rollback()
        raise DatabaseRecoveryRequiredError("备份期间旧库持续变动，请关闭旧实例")

    def _migrate(self, con, backup):
        if backup:
            statements = ["ALTER TABLE works ADD COLUMN " + col for col in _EXTRA_COLUMNS]
            statements += _statements(_OLD_INDEXES + _NEW_SCHEMA)
        else:
            statements = _statements(SCHEMA_V2_SQL)[:-1]
        for sql in statements:
            con.execute(sql)
            self._fault(sql)
        if backup:
            con.execute("UPDATE works SET status='failed_retryable', content_status='failed' WHERE status='failed'")
            con.execute("""
                UPDATE works SET delivery_mode = CASE
                    WHEN status != 'completed' THEN ''
                    WHEN media_retained=1 THEN 'media_retained'
                    WHEN subtitle_source='subtitle_direct' THEN 'subtitle_direct'
                    WHEN content_type='image_carousel' THEN 'image_carousel_only'
                    WHEN keyframe_count>0 AND transcript_chars=0 THEN 'visual_frames_only'
                    WHEN subtitle_source='whisper' AND keyframe_count=0 THEN 'whisper_text_only'
                    ELSE 'legacy_unknown' END
            """)
        con.execute("INSERT INTO schema_migrations(version,name,backup_path,applied_at) VALUES(2,?,?,?)",
                    ("v110_upgrade" if backup else "v110_fresh_init", str(backup or ""), _now_iso()))
        con.execute("PRAGMA user_version = 2")
        self._fault("before_verify")
        _verify(con, full=True)
        con.commit()

    def _isolate(self, stamp):
        if not stamp.isdecimal():
            raise DatabaseRecoveryRequiredError("恢复标记时间戳无效")
        for suffix in ("", "-wal", "-shm"):
            source = Path(str(self.db_path) + suffix)
            if source.exists():
                target = Path(f"{self.db_path}.failed_{stamp}{suffix}")
                if target.exists():
                    # 还原完成但清标记前崩溃时，保留第一次隔离的原始现场。
                    target = Path(f"{target}.{time.time_ns()}")
                source.rename(target)

    def _mark_pending(self, stamp, backup, digest):
        marker = self.recovery_pending_path
        marker.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=marker.parent, delete=False, mode="w", encoding="utf-8") as out:
            json.dump(dict(timestamp=stamp, backup_path=str(backup), sha256=digest), out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(out.name, marker)

    def _recover(self):
        marker = self.recovery_pending_path
        record = json.loads(marker.read_text(encoding="utf-8"))
        backup = Path(record["backup_path"]).resolve(strict=True)
        if backup.parent != self.backups_dir or not backup.match("state_pre_v110_*.db"):
            raise DatabaseRecoveryRequiredError("备份路径不可信")
        if _sha256(backup) != record["sha256"]:
            raise DatabaseRecoveryRequiredError("备份 SHA-256 不匹配")
        with closing(sqlite3.connect(backup.as_uri() + "?immutable=1", uri=True)) as check:
            _check(check)
        self._isolate(record["timestamp"])
        self._fault("after_isolation")
        with tempfile.NamedTemporaryFile(dir=self.db_path.parent, delete=False) as out, backup.open("rb") as src:
            shutil.copyfileobj(src, out)
            out.flush()
            os.fsync(out.fileno())
        if _sha256(Path(out.name)) != record["sha256"]:
            raise DatabaseRecoveryRequiredError("还原副本 SHA-256 不匹配")
        os.replace(out.name, self.db_path)
        self._fault("after_restore")
        with closing(sqlite3.connect(self.db_path)) as check:
            _check(check)
        marker.unlink()

    def _init_schema(self):
        if self.recovery_pending_path.exists():
            self._recover()
        # WAL 模式即便只读 PRAGMA 也可能创建旁文件。先预读主库，再用实际连接读取 WAL 中的版本。
        if self.db_path.exists():
            with closing(sqlite3.connect(self.db_path.as_uri() + "?immutable=1", uri=True)) as reader:
                if _version(reader) > 2:
                    raise UnsupportedSchemaVersionError(f"不支持数据库版本 {_version(reader)}")
        backup = digest = None
        with closing(sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)) as con:
            version = _version(con)
            if version > 2:
                raise UnsupportedSchemaVersionError(f"不支持数据库版本 {version}")
            self._configure(con)
            if version == 2:
                _verify(con)
                return
            exists = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='works'").fetchone()
            if exists:
                backup, digest = self._begin_upgrade(con)
            elif version == 0:
                con.execute("BEGIN IMMEDIATE")
                if _version(con) != 0 or con.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
                    raise DatabaseSchemaCorruptError("DB_SCHEMA_CORRUPT: 非空数据库缺少 works 或初始化期间版本变化")
            else:
                raise DatabaseSchemaCorruptError("DB_SCHEMA_CORRUPT: 缺少 works")
            try:
                self._migrate(con, backup)
            except BaseException:
                con.rollback()
                raise

        try:
            with closing(sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)) as check:
                if self._post_commit_verify_hook:
                    self._post_commit_verify_hook(check)
                _verify(check)
        except Exception as exc:
            stamp = str(time.time_ns())
            if backup:
                self._mark_pending(stamp, backup, digest)
                self._recover()
                action = "旧库已还原"
            else:
                self._isolate(stamp)
                action = "新库已隔离"
            raise DatabaseRecoveryRequiredError(f"DB_RECOVERY_REQUIRED: {action}，请重新启动") from exc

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
        last_job_id: str = "",
        execution_gen: int | None = None,
        error_class: str = "",
        error_code: str = "",
        attempt_count: int = 0,
        last_attempt_at: str = "",
        delivery_mode: str = "",
    ) -> str:
        with self.transaction() as con:
            return self.upsert_work_in_tx(
                con, work, status=status, content_type=content_type,
                subtitle_source=subtitle_source, vad_speech_ratio=vad_speech_ratio,
                transcript_chars=transcript_chars, ocr_status=ocr_status,
                ocr_chars=ocr_chars, keyframe_count=keyframe_count,
                output_md_path=output_md_path,
                media_archive_rel_path=media_archive_rel_path,
                media_retained=media_retained, error_message=error_message,
                last_job_id=last_job_id, execution_gen=execution_gen,
                error_class=error_class, error_code=error_code,
                attempt_count=attempt_count, last_attempt_at=last_attempt_at,
                delivery_mode=delivery_mode
            )

    def upsert_work_in_tx(
        self, con,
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
        last_job_id: str = "",
        execution_gen: int | None = None,
        error_class: str = "",
        error_code: str = "",
        attempt_count: int = 0,
        last_attempt_at: str = "",
        delivery_mode: str = "",
    ) -> str:
        if status == "failed":
            status = "failed_retryable"
        if last_job_id:
            self.assert_execution_gen_in_tx(con, last_job_id, execution_gen)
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

        con.execute(
            """
            INSERT INTO works (
                work_uid, item_id, platform, domain, creator_slug, harvest_scope,
                work_type, content_type, canonical_url, is_top, publish_ts, publish_date,
                duration_sec, title, source_creator, digg_count, collect_count, comment_count,
                share_count, status, content_status, subtitle_source, vad_speech_ratio,
                transcript_chars, ocr_status, ocr_chars, keyframe_count, output_md_path,
                media_archive_rel_path, media_retained, user_note, single_perspective,
                error_message, created_at, updated_at, last_job_id, error_class, error_code,
                attempt_count, last_attempt_at, delivery_mode
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            ON CONFLICT(work_uid) DO UPDATE SET
                work_type=excluded.work_type,
                content_type=excluded.content_type,
                canonical_url=excluded.canonical_url,
                is_top=excluded.is_top,
                publish_ts=excluded.publish_ts,
                publish_date=excluded.publish_date,
                duration_sec=excluded.duration_sec,
                title=excluded.title,
                source_creator=excluded.source_creator,
                digg_count=excluded.digg_count,
                collect_count=excluded.collect_count,
                comment_count=excluded.comment_count,
                share_count=excluded.share_count,
                status=excluded.status,
                content_status=excluded.content_status,
                subtitle_source=excluded.subtitle_source,
                vad_speech_ratio=excluded.vad_speech_ratio,
                transcript_chars=excluded.transcript_chars,
                ocr_status=excluded.ocr_status,
                ocr_chars=excluded.ocr_chars,
                keyframe_count=excluded.keyframe_count,
                output_md_path=excluded.output_md_path,
                user_note=excluded.user_note,
                single_perspective=excluded.single_perspective,
                error_message=excluded.error_message,
                updated_at=excluded.updated_at,
                last_job_id=excluded.last_job_id,
                error_class=excluded.error_class,
                error_code=excluded.error_code,
                attempt_count=excluded.attempt_count,
                last_attempt_at=excluded.last_attempt_at,
                delivery_mode=excluded.delivery_mode,
                media_retained=max(works.media_retained,excluded.media_retained),
                media_archive_rel_path=coalesce(nullif(excluded.media_archive_rel_path,''),works.media_archive_rel_path)
            WHERE works.status != 'completed' OR excluded.status = 'completed'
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
                last_job_id, error_class, error_code, attempt_count, last_attempt_at, delivery_mode,
            ),
        )
        return uid

    def get_by_uid(self, work_uid: str) -> dict[str, Any] | None:
        with closing(self._connect()) as con:
            return self.get_by_uid_in_tx(con, work_uid)

    def get_by_uid_in_tx(self, con, work_uid: str) -> dict[str, Any] | None:
        row = con.execute("SELECT * FROM works WHERE work_uid = ? LIMIT 1", (work_uid,)).fetchone()
        return dict(row) if row else None

    def get_by_output_md_path(self, rel_path: str) -> dict[str, Any] | None:
        with closing(self._connect()) as con:
            return self.get_by_output_md_path_in_tx(con, rel_path)

    def get_by_output_md_path_in_tx(self, con, rel_path: str) -> dict[str, Any] | None:
        norm = (rel_path or "").replace("\\", "/").strip()
        if not norm:
            return None
        row = con.execute(
            "SELECT * FROM works WHERE output_md_path = ? ORDER BY updated_at DESC LIMIT 1",
            (norm,),
        ).fetchone()
        return dict(row) if row else None

    def get_by_item_id(self, item_id: str, *, domain: str = "", creator_slug: str = "") -> dict[str, Any] | None:
        with closing(self._connect()) as con:
            return self.get_by_item_id_in_tx(con, item_id, domain=domain, creator_slug=creator_slug)

    def get_by_item_id_in_tx(self, con, item_id: str, *, domain: str = "", creator_slug: str = "") -> dict[str, Any] | None:
        """Exact lookup by work_uid first; fallback to scoped item_id (fails if ambiguous across domains)."""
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

    def list_works(
        self,
        *,
        domain: str = "",
        harvest_scope: str = "",
        limit: int = 200,
        status: str = "",
    ) -> list[dict[str, Any]]:
        with closing(self._connect()) as con:
            return self.list_works_in_tx(
                con, domain=domain, harvest_scope=harvest_scope, limit=limit, status=status
            )

    def list_works_in_tx(
        self, con,
        *,
        domain: str = "",
        harvest_scope: str = "",
        limit: int = 200,
        status: str = "",
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if domain:
            clauses.append("domain = ?")
            params.append(domain)
        if harvest_scope:
            clauses.append("harvest_scope = ?")
            params.append(harvest_scope)
        if status == "failed":
            clauses.append("status IN ('failed','failed_retryable','failed_fatal')")
        elif status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM works {where} ORDER BY updated_at DESC LIMIT ?"
        params.append(int(limit))
        rows = con.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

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
        delivery_mode: str | None = None,
        last_job_id: str | None = None,
    ) -> bool:
        with self.transaction() as con:
            return self.update_media_archive_in_tx(
                con, work_uid, media_archive_rel_path=media_archive_rel_path,
                media_retained=media_retained, status=status, content_type=content_type,
                keyframe_count=keyframe_count, output_md_path=output_md_path,
                subtitle_source=subtitle_source, vad_speech_ratio=vad_speech_ratio,
                transcript_chars=transcript_chars, ocr_status=ocr_status,
                ocr_chars=ocr_chars, error_message=error_message,
                delivery_mode=delivery_mode, last_job_id=last_job_id,
            )

    def update_media_archive_in_tx(
        self, con,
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
        delivery_mode: str | None = None,
        last_job_id: str | None = None,
    ) -> bool:
        """Strictly update ONE row matched by primary key work_uid (H05)."""
        if status == "failed":
            status = "failed_retryable"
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
            ("delivery_mode", delivery_mode),
            ("last_job_id", last_job_id),
        )
        for col, val in optional_fields:
            if val is not None:
                sets.append(f"{col} = ?")
                params.append(val)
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
            raise ValueError(f"Fail-Loud：按 work_uid={work_uid!r} 更新命中行数异常（actual={cur.rowcount}）。")
        return True

    def is_completed(self, platform: str, domain: str, item_id: str) -> bool:
        with closing(self._connect()) as con:
            return self.is_completed_in_tx(con, platform, domain, item_id)

    def is_completed_in_tx(self, con, platform: str, domain: str, item_id: str) -> bool:
        row = con.execute(
            "SELECT 1 FROM works WHERE platform = ? AND domain = ? AND item_id = ? AND status = 'completed' LIMIT 1",
            (platform, domain, item_id),
        ).fetchone()
        return row is not None

    def summary(self) -> dict[str, Any]:
        with closing(self._connect()) as con:
            return self.summary_in_tx(con)

    def summary_in_tx(self, con) -> dict[str, Any]:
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

    def summary_readonly(self) -> dict[str, Any]:
        with self.readonly_connection() as con:
            return self.summary_in_tx(con)

    def recent_failed_diagnostics(self, limit: int = 20) -> dict[str, Any]:
        """Return redacted-ready summary of recent failed capture jobs and items (read-only)."""
        safe_limit = max(1, min(100, int(limit or 20)))
        with self.readonly_connection() as con:
            job_rows = con.execute(
                """SELECT job_id, job_kind, platform, domain, status, error_class,
                          error_code, error_summary, failed_retryable_count, failed_fatal_count,
                          updated_at
                   FROM capture_jobs
                   WHERE status IN ('failed_fatal', 'completed_with_issues', 'paused_auth', 'paused_circuit_breaker', 'interrupted')
                      OR error_code != ''
                   ORDER BY updated_at DESC
                   LIMIT ?""",
                (safe_limit,),
            ).fetchall()
            item_rows = con.execute(
                """SELECT job_id, item_id, platform, domain, status, last_stage,
                          error_class, error_code, error_message, attempt_count, updated_at
                   FROM capture_job_items
                   WHERE status IN ('failed_retryable', 'failed_fatal', 'paused_auth', 'skipped_permanent', 'interrupted')
                      OR error_code != ''
                   ORDER BY updated_at DESC
                   LIMIT ?""",
                (safe_limit,),
            ).fetchall()
        return {
            "failed_jobs": [dict(r) for r in job_rows],
            "failed_items": [dict(r) for r in item_rows],
        }

    def count_by_domain(self, domain: str) -> int:
        with closing(self._connect()) as con:
            return self.count_by_domain_in_tx(con, domain)

    def count_by_domain_in_tx(self, con, domain: str) -> int:
        row = con.execute("SELECT COUNT(*) FROM works WHERE domain = ?", (domain,)).fetchone()
        return int(row[0]) if row else 0

    def counts_by_domain(self) -> dict[str, int]:
        with closing(self._connect()) as con:
            return self.counts_by_domain_in_tx(con)

    def counts_by_domain_in_tx(self, con) -> dict[str, int]:
        rows = con.execute("SELECT domain, COUNT(*) FROM works GROUP BY domain").fetchall()
        return {str(r[0]): int(r[1]) for r in rows}

    def delete_work(self, work_uid: str) -> dict[str, Any] | None:
        with self.transaction() as con:
            return self.delete_work_in_tx(con, work_uid)

    def delete_work_in_tx(self, con, work_uid: str) -> dict[str, Any] | None:
        row = con.execute("SELECT * FROM works WHERE work_uid = ? LIMIT 1", (work_uid,)).fetchone()
        if row is None:
            return None
        cur = con.execute("DELETE FROM works WHERE work_uid = ?", (work_uid,))
        if cur.rowcount != 1:
            raise ValueError(f"Fail-Loud：按 work_uid={work_uid!r} 删除命中行数异常（actual={cur.rowcount}）。")
        return dict(row)

    def delete_by_domain(self, domain: str) -> int:
        with self.transaction() as con:
            return self.delete_by_domain_in_tx(con, domain)

    def delete_by_domain_in_tx(self, con, domain: str) -> int:
        cur = con.execute("DELETE FROM works WHERE domain = ?", (domain,))
        count = int(cur.rowcount or 0)
        return count

    def move_work_domain(
        self,
        old_work_uid: str,
        *,
        new_domain: str,
        new_output_md_path: str,
        new_media_archive_rel_path: str | None = None,
    ) -> dict[str, Any]:
        with self.transaction() as con:
            return self.move_work_domain_in_tx(
                con, old_work_uid, new_domain=new_domain,
                new_output_md_path=new_output_md_path,
                new_media_archive_rel_path=new_media_archive_rel_path
            )

    def move_work_domain_in_tx(
        self, con,
        old_work_uid: str,
        *,
        new_domain: str,
        new_output_md_path: str,
        new_media_archive_rel_path: str | None = None,
    ) -> dict[str, Any]:
        """Atomically move one work row to a target domain and recompute its primary work_uid."""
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
            raise ValueError(f"Fail-Loud：移动作品命中行数异常（actual={cur.rowcount}）。")
        updated = con.execute("SELECT * FROM works WHERE work_uid = ? LIMIT 1", (new_uid,)).fetchone()
        return dict(updated) if updated else {**row, "work_uid": new_uid, "domain": new_domain, "output_md_path": new_output_md_path, "media_archive_rel_path": eff_arch}

    @staticmethod
    def _fields(table, values, forbidden=()):
        invalid = values.keys() - (_FIELDS[table] - set(forbidden))
        if invalid:
            raise ValueError(f"{table} 非法写入列 {invalid}")
        data = dict(values, updated_at=_now_iso())
        for key in data:
            if key.endswith("_json"):
                obj = json.loads(data[key]) if isinstance(data[key], str) else data[key]
                data[key] = json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return data

    @staticmethod
    def _insert(con, table, data):
        cols = ",".join(data)
        params = ",".join("?" for _ in data)
        return con.execute(f"INSERT INTO {table} ({cols}) VALUES ({params})", tuple(data.values()))

    @staticmethod
    def _update(con, table, data, where, params):
        sets = ",".join(f"{key}=?" for key in data)
        return con.execute(f"UPDATE {table} SET {sets} WHERE {where}", (*data.values(), *params)).rowcount

    @staticmethod
    def _one(con, sql, params):
        row = con.execute(sql, params).fetchone()
        return dict(row) if row else None

    def get_job_in_tx(self, con, job_id):
        return self._one(con, "SELECT * FROM capture_jobs WHERE job_id=?", (job_id,))

    def list_jobs_in_tx(self, con, *, archived=False):
        return [dict(r) for r in con.execute(
            "SELECT * FROM capture_jobs WHERE archived=? ORDER BY updated_at DESC,job_id", (archived,))]

    def create_job_in_tx(self, con, **fields):
        data = self._fields("capture_jobs", fields)
        data.setdefault("job_id", uuid.uuid4().hex)
        data.setdefault("created_at", data["updated_at"])
        if not data["job_id"]:
            raise ValueError("job_id 不能为空")
        try:
            self._insert(con, "capture_jobs", data)
        except sqlite3.IntegrityError as exc:
            key = data.get("client_request_id")
            old = self._one(con, "SELECT * FROM capture_jobs WHERE client_request_id=?", (key,))
            if not old:
                raise
            # 只比较接单参数，忽略执行中不断变化的状态、计数与时间戳。
            defaults = dict(target_url="", creator_slug="_singles", creator_name="", options_json="{}",
                            legacy_task_id=None, max_consecutive_failures=3, parent_job_id="")
            params = {**defaults, **data}
            if any(old[k] != params[k] for k in (*defaults, "job_kind", "platform", "domain", "target_kind")):
                raise ClientRequestConflictError("CLIENT_REQUEST_ID_CONFLICT") from exc
            return old
        return self.get_job_in_tx(con, data["job_id"])

    def assert_execution_gen_in_tx(self, con, job_id, execution_gen):
        if not con.in_transaction:
            raise RuntimeError("代次校验必须位于事务内")
        if not con.execute("SELECT 1 FROM capture_jobs WHERE job_id=? AND execution_gen=?",
                           (job_id, execution_gen)).fetchone():
            raise StaleExecutionGenError(f"STALE_EXECUTION_GEN: {job_id}/{execution_gen}")

    def update_job_in_tx(self, con, job_id, execution_gen, **changes):
        data = self._fields("capture_jobs", changes, ("job_id", "client_request_id", "legacy_task_id", "created_at"))
        if not self._update(con, "capture_jobs", data, "job_id=? AND execution_gen=?", (job_id, execution_gen)):
            raise StaleExecutionGenError(f"STALE_EXECUTION_GEN: {job_id}/{execution_gen}")
        if data.get("status") in {
            "paused_user", "paused_auth", "paused_circuit_breaker", "interrupted", "completed",
            "completed_with_issues", "failed_fatal", "cancelled",
        }:
            self.reconcile_counts_in_tx(con, job_id, execution_gen)
        return self.get_job_in_tx(con, job_id)

    def bump_execution_gen_in_tx(self, con, job_id, execution_gen):
        cur = con.execute("""UPDATE capture_jobs SET execution_gen=execution_gen+1, updated_at=?
                             WHERE job_id=? AND execution_gen=?""", (_now_iso(), job_id, execution_gen))
        if cur.rowcount != 1:
            raise StaleExecutionGenError(job_id)
        self.reconcile_counts_in_tx(con, job_id, execution_gen + 1)
        return execution_gen + 1

    def delete_job_in_tx(self, con, job_id, execution_gen):
        if not con.execute("DELETE FROM capture_jobs WHERE job_id=? AND execution_gen=?",
                           (job_id, execution_gen)).rowcount:
            raise StaleExecutionGenError(job_id)

    def get_item_in_tx(self, con, job_id, work_uid):
        return self._one(con, "SELECT * FROM capture_job_items WHERE job_id=? AND work_uid=?", (job_id, work_uid))

    def list_items_in_tx(self, con, job_id):
        return [dict(r) for r in con.execute(
            "SELECT * FROM capture_job_items WHERE job_id=? ORDER BY seq_index", (job_id,))]

    @staticmethod
    def _adjust_counts(con, job_id, execution_gen, before, after):
        if before == after:
            return
        changes = ["updated_at=?"]
        for status, sign in ((before, "-"), (after, "+")):
            if status is not None:
                if status not in _ITEM_STATUSES:
                    raise ValueError(status)
                changes.append(f"{status}_count={status}_count{sign}1")
        if not before or not after:
            changes.append("total_discovered=total_discovered" + ("+1" if after else "-1"))
        if not con.execute(f"UPDATE capture_jobs SET {','.join(changes)} WHERE job_id=? AND execution_gen=?",
                           (_now_iso(), job_id, execution_gen)).rowcount:
            raise StaleExecutionGenError(job_id)

    def create_item_in_tx(self, con, job_id, execution_gen, **fields):
        self.assert_execution_gen_in_tx(con, job_id, execution_gen)
        data = self._fields("capture_job_items", fields, ("id",))
        self._insert(con, "capture_job_items", dict(data, job_id=job_id))
        self._adjust_counts(con, job_id, execution_gen, None, data.get("status", "pending"))
        return self.get_item_in_tx(con, job_id, data["work_uid"])

    def update_item_in_tx(self, con, job_id, execution_gen, work_uid, **changes):
        self.assert_execution_gen_in_tx(con, job_id, execution_gen)
        old = self.get_item_in_tx(con, job_id, work_uid)
        if not old:
            raise KeyError(work_uid)
        data = self._fields("capture_job_items", changes, ("id", "seq_index"))
        self._update(con, "capture_job_items", data, "id=?", (old["id"],))
        self._adjust_counts(con, job_id, execution_gen, old["status"], data.get("status", old["status"]))
        return self.get_item_in_tx(con, job_id, work_uid)

    def delete_item_in_tx(self, con, job_id, execution_gen, work_uid):
        self.assert_execution_gen_in_tx(con, job_id, execution_gen)
        old = self.get_item_in_tx(con, job_id, work_uid)
        if not old:
            raise KeyError(work_uid)
        con.execute("DELETE FROM capture_job_items WHERE id=?", (old["id"],))
        self._adjust_counts(con, job_id, execution_gen, old["status"], None)

    def reconcile_counts_in_tx(self, con, job_id, execution_gen):
        counts = dict.fromkeys(_ITEM_STATUSES, 0)
        counts.update(con.execute("SELECT status,count(*) FROM capture_job_items WHERE job_id=? GROUP BY status",
                                  (job_id,)))
        data = {f"{key}_count": n for key, n in counts.items()}
        data["total_discovered"] = sum(counts.values())
        self.update_job_in_tx(con, job_id, execution_gen, **data)
        return data

    def insert_discovery_page_in_tx(self, con, job_id, execution_gen, items, *, rejected_count=0,
                                    raw_count=None, cursor_json=None):
        self.assert_execution_gen_in_tx(con, job_id, execution_gen)
        rows = list(items)
        raw = len(rows) + rejected_count
        if rejected_count < 0 or (raw_count is not None and raw_count != raw):
            raise ValueError("发现页原始数量不守恒")
        seen = {r[0] for r in con.execute("SELECT work_uid FROM capture_job_items WHERE job_id=?", (job_id,))}
        seq = con.execute("SELECT coalesce(max(seq_index),0) FROM capture_job_items WHERE job_id=?",
                          (job_id,)).fetchone()[0]
        inserted = 0
        for item in rows:
            uid = item["work_uid"]
            if uid in seen:
                continue
            data = self._fields("capture_job_items", item, ("job_id", "seq_index", "id"))
            self._insert(con, "capture_job_items", dict(data, job_id=job_id, seq_index=seq + inserted + 1))
            inserted += 1
            seen.add(uid)
        stats = dict(page_raw_count=raw, page_valid_count=len(rows), page_inserted_count=inserted,
                     page_duplicate_count=len(rows) - inserted, page_rejected_count=rejected_count)
        cursor = {} if cursor_json is None else {"cursor_json": cursor_json}
        self.update_job_in_tx(con, job_id, execution_gen, **stats, **cursor)
        self.reconcile_counts_in_tx(con, job_id, execution_gen)
        return stats

    def get_journal_in_tx(self, con, journal_id):
        return self._one(con, "SELECT * FROM publish_journal WHERE journal_id=?", (journal_id,))

    def list_journals_in_tx(self, con, phase):
        return [dict(r) for r in con.execute(
            "SELECT * FROM publish_journal WHERE phase=? ORDER BY updated_at", (phase,))]

    def create_journal_in_tx(self, con, *, execution_gen=None, **fields):
        data = self._fields("publish_journal", fields)
        data.setdefault("journal_id", uuid.uuid4().hex)
        data.setdefault("created_at", data["updated_at"])
        if data.get("job_id"):
            self.assert_execution_gen_in_tx(con, data["job_id"], execution_gen)
            payload = json.loads(data.get("tx_payload_json", "{}"))
            if payload.get("execution_gen") != execution_gen:
                raise StaleExecutionGenError("发布载荷缺少匹配的 execution_gen")
        self._insert(con, "publish_journal", data)
        return self.get_journal_in_tx(con, data["journal_id"])

    def update_journal_in_tx(self, con, journal_id, *, execution_gen=None, **changes):
        old = self.get_journal_in_tx(con, journal_id)
        if not old:
            raise KeyError(journal_id)
        if old["job_id"] and changes.get("phase") != "rolled_back":
            self.assert_execution_gen_in_tx(con, old["job_id"], execution_gen)
            if json.loads(old["tx_payload_json"]).get("execution_gen") != execution_gen:
                raise StaleExecutionGenError("拒绝使用新代次提交旧发布载荷")
        data = self._fields("publish_journal", changes, ("job_id", "work_uid", "created_at"))
        if old["phase"] in ("committed", "rolled_back") and changes.get("phase", old["phase"]) != old["phase"]:
            raise ValueError("已收敛的发布日志禁止反向流转")
        if old["job_id"] and "tx_payload_json" in data:
            if json.loads(data["tx_payload_json"]).get("execution_gen") != execution_gen:
                raise StaleExecutionGenError("发布载荷代次不匹配")
        self._update(con, "publish_journal", data, "journal_id=?", (journal_id,))
        return self.get_journal_in_tx(con, journal_id)

    def delete_journal_in_tx(self, con, journal_id):
        if not con.execute("DELETE FROM publish_journal WHERE journal_id=? AND phase IN ('committed','rolled_back')",
                           (journal_id,)).rowcount:
            raise ValueError("发布日志不存在或尚未收敛")

    def get_job(self, *args, **kwargs):
        with closing(self._connect()) as con:
            return self.get_job_in_tx(con, *args, **kwargs)

    def list_jobs(self, *args, **kwargs):
        with closing(self._connect()) as con:
            return self.list_jobs_in_tx(con, *args, **kwargs)

    def create_job(self, *args, **kwargs):
        with self.transaction() as con:
            return self.create_job_in_tx(con, *args, **kwargs)

    def update_job(self, *args, **kwargs):
        with self.transaction() as con:
            return self.update_job_in_tx(con, *args, **kwargs)

    def bump_execution_gen(self, *args, **kwargs):
        with self.transaction() as con:
            return self.bump_execution_gen_in_tx(con, *args, **kwargs)

    def delete_job(self, *args, **kwargs):
        with self.transaction() as con:
            return self.delete_job_in_tx(con, *args, **kwargs)

    def get_item(self, *args, **kwargs):
        with closing(self._connect()) as con:
            return self.get_item_in_tx(con, *args, **kwargs)

    def list_items(self, *args, **kwargs):
        with closing(self._connect()) as con:
            return self.list_items_in_tx(con, *args, **kwargs)

    def create_item(self, *args, **kwargs):
        with self.transaction() as con:
            return self.create_item_in_tx(con, *args, **kwargs)

    def update_item(self, *args, **kwargs):
        with self.transaction() as con:
            return self.update_item_in_tx(con, *args, **kwargs)

    def delete_item(self, *args, **kwargs):
        with self.transaction() as con:
            return self.delete_item_in_tx(con, *args, **kwargs)

    def reconcile_counts(self, *args, **kwargs):
        with self.transaction() as con:
            return self.reconcile_counts_in_tx(con, *args, **kwargs)

    def insert_discovery_page(self, *args, **kwargs):
        with self.transaction() as con:
            return self.insert_discovery_page_in_tx(con, *args, **kwargs)

    def get_journal(self, *args, **kwargs):
        with closing(self._connect()) as con:
            return self.get_journal_in_tx(con, *args, **kwargs)

    def list_journals(self, *args, **kwargs):
        with closing(self._connect()) as con:
            return self.list_journals_in_tx(con, *args, **kwargs)

    def create_journal(self, *args, **kwargs):
        with self.transaction() as con:
            return self.create_journal_in_tx(con, *args, **kwargs)

    def update_journal(self, *args, **kwargs):
        with self.transaction() as con:
            return self.update_journal_in_tx(con, *args, **kwargs)

    def delete_journal(self, *args, **kwargs):
        with self.transaction() as con:
            return self.delete_journal_in_tx(con, *args, **kwargs)
