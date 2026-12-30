"""批量采集和启动自愈的公共接口。"""
from .error_classifier import ClassifiedError, ErrorClass, YouTubeAuthStateStore, classify_error
from .recovery import build_manifest_entry, publish_artifacts_with_journal, run_startup_recovery
from .job_engine import (
    ACTIVE_JOB_STATUSES, ITEM_ALLOWED_TRANSITIONS, JOB_ALLOWED_TRANSITIONS,
    ActiveWorkRegistry, CaptureJobEngine, ClientRequestConflictError, JobConflictError,
    JobRunToken, StaleExecutionGenError, has_active_job_conflict,
)

__all__ = [
    "ACTIVE_JOB_STATUSES", "ITEM_ALLOWED_TRANSITIONS", "JOB_ALLOWED_TRANSITIONS",
    "ActiveWorkRegistry", "CaptureJobEngine", "ClientRequestConflictError", "JobConflictError",
    "JobRunToken", "StaleExecutionGenError", "has_active_job_conflict", "ClassifiedError",
    "ErrorClass", "YouTubeAuthStateStore", "classify_error", "build_manifest_entry",
    "publish_artifacts_with_journal", "run_startup_recovery",
]
