"""发布日志和启动恢复共用同一套提交、还原逻辑。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import threading
import time
from dataclasses import asdict, is_dataclass
from pathlib import Path
from uuid import uuid4

from ..db import StaleExecutionGenError, make_work_uid
from ..models import WorkMetadata
from ..security import assert_no_reparse_point, is_reparse_point

_publish_lock = threading.RLock()
_ID = ("platform", "domain", "harvest_scope", "creator_slug", "item_id")


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      default=lambda v: str(v) if isinstance(v, Path) else asdict(v))


def uid_of(row):
    return make_work_uid(*(row[k] for k in _ID))


def item_fields(work):
    row = asdict(work) if is_dataclass(work) else dict(work)
    result = {k: row[k] for k in (*_ID, "canonical_url", "work_type", "title") if k in row}
    result.update(work_uid=uid_of(row), metadata_json=encode(row))
    if row.get("work_uid", result["work_uid"]) != result["work_uid"]:
        raise ValueError("WORK_UID_MISMATCH")
    for k in ("needs_url_refresh", "urls_fetched_at"):
        if k in row:
            result[k] = row[k]
    return result


def metadata(row):
    data = json.loads(row.get("metadata_json", "{}"))
    data.update({k: v for k, v in row.items() if k in WorkMetadata.__dataclass_fields__})
    from ..models import ChapterMarker, SubtitleSegment
    for key, model in (("chapters", ChapterMarker), ("subtitles", SubtitleSegment)):
        data[key] = [model(**v) if isinstance(v, dict) else v for v in data.get(key, [])]
    return WorkMetadata(**{k: v for k, v in data.items() if k in WorkMetadata.__dataclass_fields__})


def _hash(path, sync=False):
    assert_no_reparse_point(path)
    if path.is_dir():
        files = {}
        for entry in path.iterdir():
            value = _hash(entry, sync)
            if isinstance(value, dict):
                files.update({f"{entry.name}/{key}": digest for key, digest in value.items()})
            else:
                files[entry.name] = value
        return files
    digest = hashlib.sha256()
    with path.open("r+b" if sync else "rb") as f:
        if sync:
            os.fsync(f.fileno())
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_manifest_entry(kind, staged_path, target_path, journal_id):
    staged, target = Path(staged_path).absolute(), Path(target_path).absolute()
    assert_no_reparse_point(target)
    if not journal_id or Path(journal_id).name != journal_id or target.anchor.lower() != staged.anchor.lower():
        raise ValueError("非法发布编号或暂存目录跨卷")
    backup = target.with_name(f"{target.name}.bak.{journal_id}")
    if backup.exists() or is_reparse_point(backup):
        raise FileExistsError(backup)
    expected = _hash(staged, True)
    old = _hash(target) if target.exists() else None
    entry = dict(kind=kind, target_path=str(target), staged_path=str(staged),
                 backup_path=str(backup), existed_before=old is not None)
    entry["file_hashes" if isinstance(expected, dict) else "expected_sha256"] = expected
    entry["old_file_hashes" if isinstance(old, dict) else "old_sha256"] = old
    return entry


def _entries(manifest):
    if isinstance(manifest, dict):
        manifest = manifest.get("artifacts", manifest.get("items", manifest))
        if isinstance(manifest, dict):
            manifest = [dict(v, kind=k) for k, v in manifest.items()]
    if not manifest:
        raise ValueError("发布清单为空")
    return manifest


def _check_paths(entries, jid, roots=None):
    seen = []
    for entry in entries:
        target = Path(entry["target_path"])
        if Path(entry["backup_path"]) != target.with_name(f"{target.name}.bak.{jid}"):
            raise ValueError("发布备份路径不符")
        for key in ("target_path", "backup_path", "staged_path"):
            path = Path(entry[key])
            assert_no_reparse_point(path)
            if not path.is_absolute() or (roots and not any(root in path.parents for root in roots)):
                raise ValueError(f"发布路径越界 {path}")
            if any(path == p or path in p.parents or p in path.parents for p in seen):
                raise ValueError("发布路径重叠")
            seen.append(path)


def _matches(path, entry, old=False):
    expected = (entry.get("old_file_hashes", entry.get("old_sha256")) if old
                else entry.get("file_hashes", entry.get("expected_sha256")))
    return path.exists() and expected is not None and _hash(path) == expected


def _remove(path):
    assert_no_reparse_point(path)
    if _protected(path) or path.is_dir() and any(_protected(p) for p in path.rglob("*")):
        raise ValueError(f"拒绝清理受保护文件 {path}")
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _cleanup(entries):
    for entry in entries:
        for key in ("backup_path", "staged_path"):
            _remove(Path(entry[key]))


def _rollback(db, journal, entries):
    # 先确认每份旧稿仍可恢复。中途再次崩溃时已还原的目标也可作为凭据。
    for entry in entries:
        if entry["existed_before"] and not any(
                _matches(Path(entry[k]), entry, True) for k in ("target_path", "backup_path")):
            raise RuntimeError(f"旧版本校验失败，保留现场 {entry['target_path']}")
    for entry in entries:
        target = Path(entry["target_path"])
        if not entry["existed_before"]:
            _remove(target)
        elif not _matches(target, entry, True):
            _remove(target)
            os.replace(entry["backup_path"], target)
    db.update_journal(journal["journal_id"], phase="rolled_back")
    _cleanup(entries)


def commit_payload(db, con, job_id, uid, payload):
    gen = payload.get("execution_gen")
    if job_id:
        db.assert_execution_gen_in_tx(con, job_id, gen)
    work = payload.get("work", payload.get("works"))
    fields = dict(payload.get("work_fields", payload.get("work_kwargs", {})))
    if payload.get("media_archive_update") is not None:
        upd = dict(payload["media_archive_update"])
        upd.setdefault("last_job_id", job_id or None)
        db.update_media_archive_in_tx(con, uid, **upd)
    elif work is not None:
        if "work" in work:
            fields.update({k: v for k, v in work.items() if k != "work"})
            work = work["work"]
        if uid_of(work) != uid:
            raise ValueError("WORK_UID_MISMATCH")
        for key in ("output_md_path", "content_type", "subtitle_source", "delivery_mode", "media_retained",
                    "media_archive_rel_path", "transcript_chars", "ocr_chars", "keyframe_count", "ocr_status"):
            if key in work:
                fields.setdefault(key, work[key])
        fields.update(last_job_id=job_id, execution_gen=gen)
        db.upsert_work_in_tx(con, metadata(work), **fields)
    if job_id:
        item = db.get_item_in_tx(con, job_id, uid)
        if not item or item["status"] != "running" or uid_of(item) != uid:
            raise StaleExecutionGenError("发布条目已失效")
        changes = dict(payload.get("item_updates", payload.get("capture_job_items", {})))
        if set(changes) - {"status", "delivery_mode", "finished_at", "last_stage", "attempt_count", "needs_url_refresh"}:
            raise ValueError("非法发布条目字段")
        changes.update(status="succeeded", error_class="", error_code="", error_message="")
        changes.setdefault("delivery_mode", fields.get("delivery_mode", ""))
        db.update_item_in_tx(con, job_id, gen, uid, **changes)
        updates = dict(payload.get("job_updates", payload.get("capture_jobs", {})))
        if set(updates) - {"status", "cursor_json", "discovery_complete", "discovery_stop_reason",
                           "consecutive_transient_failures", "finished_at", "error_code", "error_class", "error_summary"}:
            raise ValueError("非法发布任务字段")
        if updates.get("status") and updates["status"] != "running":
            from .job_engine import JOB_ALLOWED_TRANSITIONS
            current = db.get_job_in_tx(con, job_id)
            if updates["status"] not in JOB_ALLOWED_TRANSITIONS[current["status"]]:
                raise ValueError("非法发布状态")
        updates["consecutive_transient_failures"] = 0
        if "cursor" in payload:
            updates["cursor_json"] = encode(payload["cursor"])
        elif "cursor_json" in payload:
            updates["cursor_json"] = payload["cursor_json"]
        db.update_job_in_tx(con, job_id, gen, **updates)


def _commit(db, journal, *, recovery=False, cancel_event=None):
    payload = json.loads(journal["tx_payload_json"])
    with db.transaction() as con:
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("发布已取消")
        commit_payload(db, con, journal["job_id"], journal["work_uid"], payload)
        if recovery and journal["job_id"]:
            db.reconcile_counts_in_tx(con, journal["job_id"], payload["execution_gen"])
        db.update_journal_in_tx(con, journal["journal_id"], phase="committed",
                                execution_gen=payload.get("execution_gen"))


def publish_artifacts_with_journal(db, artifacts, tx_payload, *, work_uid, job_id="", execution_gen=None,
                                   journal_id=None, _publish_fault_hook=None, cancel_event=None):
    jid = journal_id or uuid4().hex
    payload = dict(tx_payload)
    if job_id:
        if execution_gen is None or payload.setdefault("execution_gen", execution_gen) != execution_gen:
            raise StaleExecutionGenError(job_id)
    with _publish_lock:
        entries = []
        for src in _entries(artifacts):
            entry = build_manifest_entry(src.get("kind", ""), src["staged_path"], src["target_path"], jid)
            for key in ("old_sha256", "old_file_hashes", "existed_before", "expected_sha256", "file_hashes"):
                if key in src and src[key] != entry.get(key):
                    raise RuntimeError("暂存后产物发生变化，拒绝覆盖")
            entries.append(entry)
        _check_paths(entries, jid)
        journal = db.create_journal(journal_id=jid, job_id=job_id, execution_gen=execution_gen,
                                    work_uid=work_uid, phase="publishing", manifest_json=encode(entries),
                                    tx_payload_json=encode(payload))
        # 故障钩子模拟进程消失，保留未收敛日志供下次启动处理。
        def fault(stage):
            if _publish_fault_hook:
                _publish_fault_hook(stage)

        fault("publishing")
        for phase in ("backup", "replace"):
            for i, entry in enumerate(entries):
                if phase == "backup" and not entry["existed_before"]:
                    continue
                fault(f"before_{phase}:{i}")
                try:
                    target = Path(entry["target_path"])
                    if phase == "backup":
                        os.replace(target, entry["backup_path"])
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(entry["staged_path"], target)
                except Exception:
                    _rollback(db, journal, entries)
                    raise
                fault(f"after_{phase}:{i}")
        fault("before_commit")
        try:
            if not all(_matches(Path(e["target_path"]), e) for e in entries):
                raise RuntimeError("发布产物哈希不一致")
            _commit(db, journal, cancel_event=cancel_event)
        except Exception:
            _rollback(db, journal, entries)
            raise
        fault("committed")
        _cleanup(entries)
        return db.get_journal(jid)


def _migrate_task(db, con, task):
    tid = task["task_id"]
    if not isinstance(tid, str) or not tid.strip():
        raise ValueError("缺少历史任务编号")
    if con.execute("SELECT 1 FROM capture_jobs WHERE legacy_task_id=?", (tid,)).fetchone():
        return
    kind, platform, payload = task["task_kind"], task["platform"], task["payload"]
    cursor = task.get("cursor") or {}
    domain = (payload.get("domain") or "").strip()
    slug = cursor.get("creator_slug") or payload.get("creator_slug") or "_singles"
    url = payload.get("url") or cursor.get("creator_url") or cursor.get("canonical_url", "")
    target = {"redownload_media": "redownload", "single_capture": "single", "creator_harvest": "creator"}[kind]
    items, orphan = [], False
    complete = bool(cursor.get("discovery_complete"))
    if kind == "redownload_media":
        row = (db.get_by_uid_in_tx(con, payload["work_uid"]) if payload.get("work_uid")
               else db.get_by_item_id_in_tx(con, payload["item_id"], domain=domain))
        if row:
            domain, slug, url, platform = (row[k] for k in ("domain", "creator_slug", "canonical_url", "platform"))
            items.append(item_fields(row))
            complete = True
        else:
            orphan = True
            domain = domain or "_legacy_orphan"
    elif kind == "single_capture":
        from ..adapters.youtube.parser import extract_youtube_video_id
        from ..adapters.douyin.parser import extract_douyin_item_id
        slug = "_singles"
        item_id = cursor.get("item_id") or payload.get("item_id")
        if not item_id:
            item_id = (extract_youtube_video_id(url) if platform == "youtube" else extract_douyin_item_id(url))
        complete = bool(item_id)
        if item_id:
            items.append(item_fields(WorkMetadata(platform, str(item_id), domain, slug,
                         "image" if "/note/" in url else "video", cursor.get("canonical_url") or url,
                         harvest_scope="single")))
        elif not url or platform != "douyin":
            raise ValueError("无法恢复单条链接")
    else:
        done = set(map(str, cursor.get("completed_item_ids", [])))
        refresh = set(map(str, cursor.get("needs_refresh_ids", [])))
        for w in cursor.get("discovered_works", []):
            row = item_fields(dict({"platform": platform, "domain": domain, "creator_slug": slug,
                                    "harvest_scope": "creator"}, **w))
            key = str(row["item_id"])
            row.update(status="skipped_existing" if key in done else "pending",
                       needs_url_refresh=int(key in refresh))
            items.append(row)
    if any(row["platform"] != platform or row["domain"] != domain or row["creator_slug"] != slug
           for row in items):
        raise ValueError("旧任务作品与专题不一致")
    if not domain or not platform:
        raise ValueError("挂起任务缺少专题或平台")
    from corpus_factory.security import sanitize_persisted_options
    safe_opts = sanitize_persisted_options(payload)
    job = db.create_job_in_tx(con, legacy_task_id=tid, job_kind=kind, platform=platform, domain=domain,
                              creator_slug=slug, target_kind=target, target_url=url, options_json=encode(safe_opts),
                              cursor_json=encode(cursor), discovery_complete=int(complete),
                              status="cancelled" if orphan else "paused_auth",
                              error_code="LEGACY_ORPHAN_WORK_MISSING" if orphan else "")
    for i, row in enumerate(items, 1):
        row.setdefault("status", "paused_auth")
        db.create_item_in_tx(con, job["job_id"], 0, seq_index=i, **row)
    if db.reconcile_counts_in_tx(con, job["job_id"], 0)["total_discovered"] != len(items):
        raise RuntimeError("旧队列计数不守恒")


def _legacy(db, path):
    if not path.exists():
        return
    try:
        record = json.loads(path.read_text("utf-8-sig"))
        if record.get("schema_role") == "v110_db_projection":
            return
        tasks = record["tasks"].values() if "tasks" in record else [record]
        with db.transaction() as con:
            for task in tasks:
                _migrate_task(db, con, task)
    except (ValueError, KeyError, TypeError, AttributeError, sqlite3.IntegrityError) as exc:
        dest = path.with_name(f"suspended_task.corrupt_{time.time_ns()}.json")
        path.rename(dest)
        logging.warning("旧任务损坏，已隔离到 %s (%s)", dest, type(exc).__name__)
        return
    dest = path.with_name("suspended_task.migrated.json")
    if dest.exists():
        dest = dest.with_name(f"suspended_task.migrated_{time.time_ns()}.json")
    path.rename(dest)


def _protected(path):
    name = path.name.lower()
    return (name in {"checkpoints", "server_instance.json", "instance_wake.key", ".data_dir.lock",
                     ".db_recovery_pending.json", "window_state.json", "youtube_auth_health.json"}
            or name.startswith("suspended_task") and name.endswith(".json") or is_reparse_point(path))


def run_startup_recovery(db, paths, *, corpus_library_dir=None, media_archive_dir=None, suspended_file=None, tmp_dir=None,
                         deadline=None):
    tmp = Path(tmp_dir or paths.tmp_dir)
    roots = {Path(p).absolute() for p in (corpus_library_dir or paths.default_corpus_library_dir,
                                         media_archive_dir or getattr(paths, "media_archive_dir", None), tmp) if p}
    if deadline is None:
        deadline = time.monotonic() + 15

    def check():
        if time.monotonic() >= deadline:
            raise TimeoutError("启动恢复超时")

    with _publish_lock:
        # 已完成事务若在清理备份前退出，仅处理带本日志唯一后缀的遗留备份。
        with db.transaction() as con:
            finished = con.execute("""SELECT journal_id,manifest_json FROM publish_journal
                                       WHERE phase IN ('committed','rolled_back') AND manifest_json LIKE '%backup_path%'""").fetchall()
        for jid, raw in finished:
            check()
            for entry in _entries(json.loads(raw)):
                if "backup_path" not in entry or "target_path" not in entry:
                    continue
                target, backup = Path(entry["target_path"]), Path(entry["backup_path"])
                if (backup == target.with_name(f"{target.name}.bak.{jid}") and
                        any(root in backup.parents for root in roots) and backup.exists()):
                    _remove(backup)
        for phase in ("staged", "publishing"):
            for journal in db.list_journals(phase):
                check()
                entries = _entries(json.loads(journal["manifest_json"]))
                jid = journal["journal_id"]
                if phase == "staged":
                    for e in entries:
                        path = Path(e["staged_path"])
                        if not any(root in path.parents for root in roots) or (
                                ".staged" not in str(path) and ".staging" not in str(path)):
                            raise ValueError("非法暂存路径")
                        _remove(path)
                    db.update_journal(jid, phase="rolled_back")
                    continue
                _check_paths(entries, jid, roots)
                if all(_matches(Path(e["target_path"]), e) for e in entries):
                    try:
                        _commit(db, journal, recovery=True)
                    except StaleExecutionGenError:
                        _rollback(db, journal, entries)
                    else:
                        _cleanup(entries)
                else:
                    _rollback(db, journal, entries)

    check()
    with db.transaction() as con:
        con.execute("""UPDATE capture_jobs SET status='interrupted'
                       WHERE status IN ('queued','discovering','running','pausing')""")
        con.execute("""UPDATE capture_job_items SET status='interrupted',
                       needs_url_refresh=CASE WHEN platform='douyin' THEN 1 ELSE needs_url_refresh END
                       WHERE status='running'""")
        con.execute("UPDATE works SET status='pending',content_status='pending' WHERE status='running'")
        for jid, gen in con.execute("SELECT job_id,execution_gen FROM capture_jobs").fetchall():
            check()
            db.reconcile_counts_in_tx(con, jid, gen)
    check()
    _legacy(db, Path(suspended_file or tmp / "suspended_task.json"))
    if tmp.is_dir():
        assert_no_reparse_point(tmp)
        for path in tmp.iterdir():
            check()
            if _protected(path):
                continue
            if path.name.startswith(("harvest_", "single_", "kf_", "cf_yt_sub_")) or (
                    path.is_file() and (
                        path.suffix.lower() in {".part", ".ytdl", ".wav", ".tmp"}
                        or (path.name.startswith("diagnostics_redacted_") and path.suffix.lower() == ".zip")
                    )):
                if not path.is_dir() or not any(_protected(p) for p in path.rglob("*")):
                    _remove(path)
