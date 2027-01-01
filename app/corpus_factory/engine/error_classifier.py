"""单次操作的错误判定及 YouTube 健康状态。"""
from __future__ import annotations

import errno
import hashlib
import logging
import sqlite3
import json
import os
import re
import threading
import weakref
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from uuid import uuid4


class ErrorClass(str, Enum):
    SYSTEM_FATAL = "SYSTEM_FATAL"
    PERMANENT_UNAVAILABLE = "PERMANENT_UNAVAILABLE"
    AUTH_OR_VERIFICATION_REQUIRED = "AUTH_OR_VERIFICATION_REQUIRED"
    ITEM_RETRYABLE = "ITEM_RETRYABLE"
    TRANSIENT_RETRYABLE = "TRANSIENT_RETRYABLE"


@dataclass(frozen=True)
class ClassifiedError:
    error_class: ErrorClass
    error_code: str
    deferred_upcoming: bool = False


CUDA_DLL_ERR_RE = re.compile(
    r"CUDA_RUNTIME_MISSING|cublas(?:Lt)?64_12|cudnn(?:_(?:ops|cnn|adv|graph|heuristic|engines_[a-z_]+))?64_[89]|"
    r"cudart64_12|nvrtc64_12|"
    r"library\s+(?:cublas|cudnn|cudart)[^\r\n]{0,60}(?:not found|cannot be loaded|missing)|"
    r"CUDA.*运行库.*(?:缺失|未检出)",
    re.IGNORECASE,
)


def is_cuda_runtime_dll_error(value: BaseException | str) -> bool:
    if isinstance(value, str):
        return bool(CUDA_DLL_ERR_RE.search(value))
    cur: BaseException | None = value
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if CUDA_DLL_ERR_RE.search(str(cur)):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _has_all_jsc_providers_unavailable(raw: str) -> bool:
    m = re.search(r"JS Challenge Providers:\s*([^\r\n]+)", raw, re.IGNORECASE)
    if not m:
        return False
    parts = [p.strip() for p in m.group(1).split(",") if p.strip()]
    return bool(parts) and all("(unavailable)" in p.lower() for p in parts)


_RULES = (
    (ErrorClass.SYSTEM_FATAL, {
        "DISK_SPACE_LOW": r"DiskSpaceLowError|no space left|disk (?:is )?full|磁盘.*不足|WinError 112",
        "BINARY_MISSING": r"BinaryNotFoundError|executable not found|找不到.*可执行",
        "AV_ACCESS_DENIED": r"PermissionError|access denied|permission denied|拒绝访问|WinError 5\b",
        "DB_READONLY": r"readonly database|database is locked|database disk image|只读数据库",
        "CUDA_RUNTIME_MISSING": CUDA_DLL_ERR_RE.pattern,
        "YT_JS_CHALLENGE_FAILED": r"yt_dlp_ejs.*(?:missing|not found|unavailable)|no supported javascript runtime could be found|challenge solver.*(?:missing|not found)",
        "ASR_ENGINE_FATAL": r"faster.whisper.*导入失败|模型加载失败|CUDA 不可用|out of memory",
        "IDENTITY_CONFLICT": r"DOMAIN_MISSING|WORK_UID_MISMATCH|frontmatter|RefreshIdentityError",
    }),
    (ErrorClass.PERMANENT_UNAVAILABLE, {
        "YT_MEMBERS_ONLY": r"members?[- ]only|join this channel|channel.s members|available to members|members of this channel|membership required|会员专享",
        "YT_AGE_RESTRICTED": r"age[- ]restrict|confirm your age|age verification|年龄限制",
        "YT_PREMIERE_UPCOMING": r"premiere[s d]*(?:in|on|at|will|from)|upcoming (?:premiere|live)|premiere will begin|premiere starts|scheduled for|will begin in|首映",
        "YT_GEO_COPYRIGHT": r"geo[- ]restrict|not available in your country|copyright|版权",
        "YT_UNAVAILABLE_DELETED": r"private video|video unavailable|has been removed|video is private|video has been deleted",
        "DY_ITEM_DELETED": r"作品.*(?:删除|不存在|下架)",
        "DY_ITEM_PRIVATE": r"私密作品|作品.*私密",
    }),
    (ErrorClass.AUTH_OR_VERIFICATION_REQUIRED, {
        "YT_COOKIES_EXPIRED": r"cookies?.{0,80}(?:expired|no longer valid|rotated(?: in the browser)?|已失效|过期)|invalid cookies",
        "DY_LINK_EXPIRED_403": r"直链已失效|HTML 验证页",
        "YT_BOT_OR_LOGIN": r"sign in|not a bot|login required|use --cookies|人机校验",
        "DY_CAPTCHA_OR_LOGIN": r"captcha|滑块|需人工验证|请登录",
    }),
    (ErrorClass.ITEM_RETRYABLE, {
        "YT_FORMAT_UNAVAILABLE": r"requested format is not available|only images are available(?: for download)?|no video formats found",
        "YT_JS_CHALLENGE_FAILED": r"n challenge solving failed|challenge solver.*(?:failed|unavailable|not supported)",
    }),
    (ErrorClass.TRANSIENT_RETRYABLE, {
        "PROC_HARD_TIMEOUT": r"hard timeout|TimeoutExpired",
        "PROC_STALL_TIMEOUT": r"stall timeout|停滞超时",
        "NET_TIMEOUT": r"timed? ?out|connection (?:reset|refused|aborted)|network is unreachable|ConnectError|断网|连接超时|网络超时",
        "HTTP_429_5XX": r"\b(?:429|5\d\d)\b",
        "MEDIA_CORRUPT_FINAL": r"MediaDecodeError|corrupt|容器头|下载不完整|解码失败",
    }),
)


def classify_error(error="", platform="", *, error_code="", stdout="", stderr=""):
    if error in ("youtube", "douyin") and platform not in ("youtube", "douyin", ""):
        platform, error = error, platform
    # Respect pre-classified structured platform errors so localized hints never trigger reclassification.
    pre_cls = getattr(error, "error_class", "")
    pre_code = getattr(error, "error_code", "")
    if pre_cls and pre_code:
        try:
            cls_enum = ErrorClass(str(pre_cls))
            return ClassifiedError(cls_enum, str(pre_code), str(pre_code) == "YT_PREMIERE_UPCOMING")
        except ValueError:
            pass
    if isinstance(error, OSError) and error.errno == errno.ENOSPC:
        return ClassifiedError(ErrorClass.SYSTEM_FATAL, "DISK_SPACE_LOW")
    if isinstance(error, sqlite3.Error):
        return ClassifiedError(ErrorClass.SYSTEM_FATAL, "DB_READONLY" if "readonly" in str(error) else "DB_ERROR")
    raw = f"{error_code} {getattr(error, 'code', '')} {type(error).__name__} {error} {stderr} {stdout}"
    # If stderr explicitly reports ALL JSC providers unavailable (systemic environment gap), treat as SYSTEM_FATAL.
    if _has_all_jsc_providers_unavailable(raw) and not re.search(
        r"sign in|not a bot|login required|cookies?.{0,55}(?:expired|no longer valid)", raw, re.I
    ):
        return ClassifiedError(ErrorClass.SYSTEM_FATAL, "YT_JS_CHALLENGE_FAILED")
    for category, rules in _RULES:
        for code, pattern in rules.items():
            # Avoid matching generic YT_JS_CHALLENGE_FAILED token inside SYSTEM_FATAL unless systemically missing.
            token_match = (code != "YT_JS_CHALLENGE_FAILED" or category != ErrorClass.SYSTEM_FATAL)
            if (token_match and re.search(rf"\b{code}\b", raw, re.I)) or re.search(pattern, raw, re.I):
                if platform == "douyin" and code == "YT_BOT_OR_LOGIN":
                    code = "DY_CAPTCHA_OR_LOGIN"
                return ClassifiedError(category, code, code == "YT_PREMIERE_UPCOMING")
        if category == ErrorClass.PERMANENT_UNAVAILABLE:
            match = re.search(r"\bDY_ITEM_[A-Z0-9_]+", raw)
            if match:
                return ClassifiedError(category, match[0])
        if category == ErrorClass.AUTH_OR_VERIFICATION_REQUIRED:
            if platform == "douyin" and re.search(r"\b(401|403|410)\b", raw):
                return ClassifiedError(category, "DY_LINK_EXPIRED_403")
            if "VerificationRequiredError" in raw:
                return ClassifiedError(category, "DY_CAPTCHA_OR_LOGIN" if platform == "douyin" else "YT_BOT_OR_LOGIN")
    if isinstance(error, (TimeoutError, ConnectionError)):
        return ClassifiedError(ErrorClass.TRANSIENT_RETRYABLE, "NET_TIMEOUT")
    return ClassifiedError(ErrorClass.SYSTEM_FATAL, "UNCLASSIFIED_ERROR")


def _atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    try:
        with temp.open("xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    except BaseException:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


class YouTubeAuthStateStore:
    # 同一路径的适配器和 Web 入口共享同一个版本序列。
    _stores = weakref.WeakValueDictionary()
    _stores_lock = threading.Lock()

    def __new__(cls, cookies_path, state_path=None):
        path = Path(getattr(cookies_path, "youtube_cookies_path", cookies_path)).resolve()
        with cls._stores_lock:
            store = cls._stores.get(path)
            if store is None:
                store = super().__new__(cls)
                store._init_lock = threading.Lock()
                cls._stores[path] = store
            return store

    def __init__(self, cookies_path, state_path=None):
        with self._init_lock:
            if not hasattr(self, "_state"):
                self._initialize(cookies_path, state_path)

    def _initialize(self, cookies_path, state_path):
        if hasattr(cookies_path, "youtube_cookies_path"):
            state_path = state_path or cookies_path.youtube_auth_health_path
            cookies_path = cookies_path.youtube_cookies_path
        self.cookies_path = Path(cookies_path).resolve()
        if not state_path and self.cookies_path.parent.name == ".local_profile":
            state_path = self.cookies_path.parent.parent / "tmp" / "youtube_auth_health.json"
        self.state_path = Path(state_path or self.cookies_path.with_name("youtube_auth_health.json")).resolve()
        if self.cookies_path == self.state_path:
            raise ValueError("健康文件与凭证路径重叠")
        self.youtube_auth_lock = threading.Lock()
        # 写入队列在叶子锁之外串行化，旧代次不能晚于新代次落盘。
        self._writer = threading.Lock()
        saved = json.loads(self.state_path.read_text("utf8")) if self.state_path.exists() else {}
        digest = self._digest()
        changed = bool(saved and saved.get("cookies_sha256") != digest)
        self._state = self._fresh(saved.get("cookies_generation", 0) + int(changed), digest)
        if saved.get("cookies_sha256") == self._state["cookies_sha256"]:
            self._state.update({k: saved[k] for k in self._state})

    def _digest(self):
        try:
            return hashlib.sha256(self.cookies_path.read_bytes()).hexdigest()
        except FileNotFoundError:
            return ""

    @staticmethod
    def _fresh(gen, digest):
        return dict(cookies_generation=gen, cookies_sha256=digest,
                    cookie_health="unknown" if digest else "missing", platform_verification_state="clear")

    def _read(self):
        with self.youtube_auth_lock:
            return self._state.copy()

    def _cas(self, old, new):
        with self.youtube_auth_lock:
            if self._state != old:
                return False
            self._state = new
        try:
            _atomic_write(self.state_path, json.dumps(new).encode())
        except OSError:
            with self.youtube_auth_lock:
                self._state = old
            raise
        return True

    def _sync(self):
        old = self._read()
        digest = self._digest()
        if old["cookies_sha256"] != digest:
            self._cas(old, self._fresh(old["cookies_generation"] + 1, digest))
        return self._read()

    def snapshot(self):
        with self._writer:
            return self._sync()

    def _replace(self, data):
        with self._writer:
            old = self._read()
            if data is None:
                self.cookies_path.unlink(missing_ok=True)
            else:
                _atomic_write(self.cookies_path, data)
            self._cas(old, self._fresh(old["cookies_generation"] + 1, self._digest()))
            return self._read()

    def upload(self, data):
        if not data:
            raise ValueError("cookies 文件为空")
        return self._replace(data.encode() if isinstance(data, str) else data)

    def save_verified_cookies(self, data):
        if not data:
            raise ValueError("cookies 文件为空")
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        with self._writer:
            old = self._read()
            had_prev = self.cookies_path.is_file()
            prev_bytes = self.cookies_path.read_bytes() if had_prev else None
            try:
                _atomic_write(self.cookies_path, raw)
                new = self._fresh(old["cookies_generation"] + 1, self._digest())
                new["cookie_health"] = "valid"
                new["platform_verification_state"] = "clear"
                cas_ok = self._cas(old, new)
                if not cas_ok:
                    raise RuntimeError("YouTube 登录状态提交冲突，请重试。")
            except BaseException as orig_exc:
                # Roll back cookies file to keep data and health state consistent; never swallow rollback failure.
                try:
                    if had_prev and prev_bytes is not None:
                        _atomic_write(self.cookies_path, prev_bytes)
                    elif not had_prev:
                        self.cookies_path.unlink(missing_ok=True)
                except OSError as rb_exc:
                    logging.error("回滚 YouTube cookies 失败：%s", type(rb_exc).__name__)
                    raise RuntimeError(f"YouTube 登录状态提交失败且回滚失败：{rb_exc}") from orig_exc
                raise
            return self._read()

    def delete(self):
        return self._replace(None)

    def import_file(self, path):
        return self.upload(Path(path).read_bytes())

    import_cookies = import_file

    def _mark(self, digest, generation, **change):
        if isinstance(digest, dict):
            generation, digest = digest["cookies_generation"], digest["cookies_sha256"]
        with self._writer:
            old = self._sync()
            if digest is not None and old["cookies_sha256"] != digest:
                return False
            if generation is not None and old["cookies_generation"] != generation:
                return False
            return self._cas(old, {**old, **change})

    def mark_expired(self, cookies_sha256, cookies_generation=None):
        if not cookies_sha256 or isinstance(cookies_sha256, dict) and not cookies_sha256["cookies_sha256"]:
            return False
        return self._mark(cookies_sha256, cookies_generation, cookie_health="expired")

    def mark_bot_verification(self, cookies_sha256=None, cookies_generation=None):
        return self._mark(cookies_sha256, cookies_generation, platform_verification_state="required")
