"""Three-layer physical path isolation, cache redirection, and portable binary resolution."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import psutil

_ARCHIVE_TEMP_PATTERNS = (
    re.compile(r"[\\/]temp[\\/](?:rar\$|7z|wz)[a-z0-9._-]*", re.IGNORECASE),
    re.compile(r"\.zip[\\/]", re.IGNORECASE),
    re.compile(r"[\\/]inetcache[\\/]", re.IGNORECASE),
)


class BinaryNotFoundError(FileNotFoundError):
    """Fail-Loud error raised when ffmpeg/ffprobe/yt-dlp cannot be found in app/bin or PATH."""


class RuntimeDirectoryNotWritableError(PermissionError):
    """Fail-Loud error raised when running from a read-only or temporary archive directory."""


@dataclass(frozen=True)
class RuntimePaths:
    """Resolved runtime paths strictly isolating app/, user_data/, and Corpus_Library/."""

    repo_root: Path
    app_dir: Path
    bin_dir: Path
    user_data_dir: Path
    config_path: Path
    creators_path: Path
    state_db_path: Path
    profile_dir: Path
    douyin_profile_dir: Path
    youtube_cookies_path: Path
    media_archive_dir: Path
    cache_dir: Path
    model_cache_dir: Path
    tmp_dir: Path
    checkpoints_dir: Path
    logs_dir: Path
    instance_file_path: Path
    default_corpus_library_dir: Path

    @property
    def instance_id(self) -> str:
        norm = str(self.user_data_dir.resolve()).lower()
        return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]

    @property
    def cuda_runtime_dir(self) -> Path:
        return self.cache_dir / "cuda12_runtime"

    @property
    def cuda_runtime_bin_dir(self) -> Path:
        return self.cuda_runtime_dir / "bin"

    @property
    def backups_dir(self) -> Path:
        return self.user_data_dir / "backups"

    @property
    def data_dir_lock_path(self) -> Path:
        return self.tmp_dir / ".data_dir.lock"

    @property
    def wake_key_path(self) -> Path:
        return self.tmp_dir / "instance_wake.key"

    @property
    def recovery_pending_path(self) -> Path:
        return self.tmp_dir / ".db_recovery_pending.json"

    @property
    def youtube_auth_health_path(self) -> Path:
        return self.tmp_dir / "youtube_auth_health.json"

    @property
    def youtube_browser_profile_dir(self) -> Path:
        return self.profile_dir / "youtube_browser"

    def ensure_dirs(self) -> None:
        for path in (
            self.user_data_dir,
            self.backups_dir,
            self.profile_dir,
            self.douyin_profile_dir,
            self.media_archive_dir,
            self.cache_dir,
            self.model_cache_dir,
            self.tmp_dir,
            self.checkpoints_dir,
            self.logs_dir,
            self.default_corpus_library_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)


def get_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def build_runtime_paths(
    *,
    repo_root: Path | None = None,
    user_data_dir: Path | None = None,
) -> RuntimePaths:
    root = (repo_root or get_repo_root()).resolve()
    app_dir = root / "app"
    bin_dir = app_dir / "bin"

    if user_data_dir is None:
        env_override = (os.environ.get("CF_USER_DATA_DIR") or "").strip()
        if env_override:
            ud = Path(env_override).resolve()
        else:
            ud = (root / "user_data").resolve()
    else:
        ud = Path(user_data_dir).resolve()

    cache_dir = ud / "cache"
    tmp_dir = ud / "tmp"
    return RuntimePaths(
        repo_root=root,
        app_dir=app_dir,
        bin_dir=bin_dir,
        user_data_dir=ud,
        config_path=ud / "config.yaml",
        creators_path=ud / "creators.yaml",
        state_db_path=ud / "state.db",
        profile_dir=ud / ".local_profile",
        douyin_profile_dir=ud / ".local_profile" / "douyin",
        youtube_cookies_path=ud / ".local_profile" / "youtube_cookies.txt",
        media_archive_dir=ud / "media_archive",
        cache_dir=cache_dir,
        model_cache_dir=cache_dir / "models",
        tmp_dir=tmp_dir,
        checkpoints_dir=tmp_dir / "checkpoints",
        logs_dir=ud / "logs",
        instance_file_path=tmp_dir / "server_instance.json",
        default_corpus_library_dir=ud / "Corpus_Library",
    )


def apply_cache_env(paths: RuntimePaths, *, model_cache_dir: Path | None = None) -> dict[str, str]:
    """Redirect model/cache/temp environment variables strictly inside user_data/."""
    target_models = (model_cache_dir or paths.model_cache_dir).resolve()
    target_models.mkdir(parents=True, exist_ok=True)
    paths.tmp_dir.mkdir(parents=True, exist_ok=True)
    paths.cache_dir.mkdir(parents=True, exist_ok=True)

    mapping = {
        "HF_HOME": str(target_models / "huggingface"),
        "HUGGINGFACE_HUB_CACHE": str(target_models / "huggingface" / "hub"),
        "MODELSCOPE_CACHE": str(target_models / "modelscope"),
        "TORCH_HOME": str(target_models / "torch"),
        "PIP_CACHE_DIR": str(paths.cache_dir / "pip"),
    }
    for key, value in mapping.items():
        Path(value).mkdir(parents=True, exist_ok=True)
        os.environ[key] = value
    from corpus_factory.hardware import activate_cuda_runtime_path

    if paths.cuda_runtime_bin_dir.is_dir() and (paths.cuda_runtime_dir / "manifest.json").is_file():
        activate_cuda_runtime_path(
            paths.cuda_runtime_bin_dir,
            base_dir=paths.user_data_dir,
            force_invalidate=False,
            require_manifest=True,
        )
    else:
        activate_cuda_runtime_path(
            paths.cuda_runtime_bin_dir,
            base_dir=paths.user_data_dir,
            force_invalidate=False,
            require_manifest=False,
        )
    return mapping


def resolve_js_runtime(app_dir: Path | None = None) -> tuple[str, Path] | None:
    """Resolve bundled JS runtime strictly inside app/bin/ or .tools/bin/ (never host node.exe)."""
    base_app = (app_dir or (get_repo_root() / "app")).resolve()
    search_dirs = [base_app / "bin", base_app.parent / ".tools" / "bin"]
    candidates = (
        ("deno", "deno.exe" if sys.platform == "win32" else "deno"),
        ("quickjs", "qjs.exe" if sys.platform == "win32" else "qjs"),
    )
    for rt_name, exe_name in candidates:
        for sdir in search_dirs:
            cand = sdir / exe_name
            if cand.is_file():
                return rt_name, cand.resolve()
    return None


def build_subprocess_env_with_bin(
    app_dir: Path | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return subprocess env with bundled bin dirs prepended to a single canonical PATH key."""
    env = dict(os.environ if base_env is None else base_env)
    existing_path = ""
    for k in [k for k in env if k.lower() == "path"]:
        if not existing_path and env[k]:
            existing_path = str(env[k])
        env.pop(k, None)

    base_app = (app_dir or (get_repo_root() / "app")).resolve()
    prepend: list[str] = []
    for cand in (base_app / "bin", base_app.parent / ".tools" / "bin"):
        if cand.is_dir():
            prepend.append(str(cand.resolve()))
    parts = prepend + ([existing_path] if existing_path else [])
    env["PATH"] = os.pathsep.join(parts)
    return env


def resolve_binary(name: str, app_dir: Path | None = None) -> Path:
    """Resolve external CLI binary: app/bin/ first -> venv Scripts -> system PATH."""
    clean = (name or "").strip()
    if not clean:
        raise ValueError("二进制名称不能为空。")

    base_app = (app_dir or (get_repo_root() / "app")).resolve()
    bin_dir = base_app / "bin"
    candidates_names = [clean]
    if sys.platform == "win32" and not clean.lower().endswith(".exe"):
        candidates_names.insert(0, f"{clean}.exe")

    # 1. Portable slot: app/bin/
    for cname in candidates_names:
        cand = bin_dir / cname
        if cand.is_file():
            return cand.resolve()

    # 2. Active Python environment Scripts/ or bin/
    py_dir = Path(sys.executable).resolve().parent
    for cname in candidates_names:
        cand = py_dir / cname
        if cand.is_file():
            return cand.resolve()

    # 3. System PATH fallback
    found = shutil.which(clean)
    if found:
        return Path(found).resolve()

    raise BinaryNotFoundError(
        f"未找到可执行文件 '{clean}'。请将其放入 ./app/bin/ 目录或加入系统 PATH 后重试。"
    )


def verify_runtime_writable(target_dir: Path) -> None:
    """Verify the runtime directory is not an archive temp folder and accepts writes."""
    resolved = target_dir.resolve()
    path_str = str(resolved)
    for pat in _ARCHIVE_TEMP_PATTERNS:
        if pat.search(path_str):
            raise RuntimeDirectoryNotWritableError(
                f"检测到当前正在压缩包临时目录中运行（{path_str}）。"
                "请先将程序完整解压到有读写权限的独立文件夹后再启动。"
            )

    probe = resolved / f".write_probe_{os.getpid()}"
    try:
        resolved.mkdir(parents=True, exist_ok=True)
        probe.write_text("ok", encoding="utf-8")
        content = probe.read_text(encoding="utf-8")
        if content != "ok":
            raise OSError("读写回环校验不一致。")
    except Exception as exc:
        raise RuntimeDirectoryNotWritableError(
            f"运行目录不可写：{path_str}（原因：{exc}）。"
            "请确认已完整解压至普通用户可写目录，避免放在系统只读目录。"
        ) from exc
    finally:
        if probe.exists():
            try:
                probe.unlink()
            except OSError as exc:
                raise RuntimeDirectoryNotWritableError(
                    f"清理写权限探测文件失败：{probe}（{exc}）"
                ) from exc


def resolve_configured_dir(raw_path: str, base_root: Path, fallback: Path) -> Path:
    """Resolve user-configured directory (supports relative paths anchored at repo root)."""
    text = (raw_path or "").strip()
    if not text:
        return fallback.resolve()
    p = Path(text)
    if not p.is_absolute():
        return (base_root / p).resolve()
    return p.resolve()


def resolve_configured_dir_raw(raw_path: str, base_root: Path, fallback: Path) -> Path:
    """Return absolute path WITHOUT resolving symlinks/reparse points for layered validation."""
    text = (raw_path or "").strip()
    if not text:
        return Path(fallback).absolute()
    p = Path(text)
    if not p.is_absolute():
        return (Path(base_root) / p).absolute()
    return p.absolute()


class LegacyInstanceActiveError(RuntimeError):
    exit_code = 11
    code = "LEGACY_INSTANCE_ACTIVE"


def _is_instance_process(pid: int) -> bool:
    try:
        process = psutil.Process(pid)
        name = process.name().lower()
        return bool(re.fullmatch(r"(?:pythonw?(?:\d+(?:\.\d+)*)?|yb-distill)(?:\.exe)?", name)
                    and process.is_running() and process.status() != psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        return False


def probe_legacy_active_instance(instance_file: Path, expected_id="", timeout=1.0, *,
                                 process_verifier=None) -> None:
    # HTTP 就绪状态和旧版 instance_id 均不能否决活进程证据。
    try:
        info = json.loads(Path(instance_file).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return
    pid = info["pid"]
    if type(pid) is not int or pid <= 0:
        raise ValueError("server_instance.json 中的 PID 无效")
    if (process_verifier or _is_instance_process)(pid):
        raise LegacyInstanceActiveError(f"LEGACY_INSTANCE_ACTIVE: 请先关闭旧实例 (PID={pid})")


class DataDirFileLock:
    def __init__(self, path: Path, *, process_verifier=None):
        self.path = Path(path)
        self.process_verifier = process_verifier
        self._file = None

    def acquire(self):
        if self._file is not None:
            raise RuntimeError("目录锁不可重入")
        probe_legacy_active_instance(self.path.with_name("server_instance.json"),
                                     process_verifier=self.process_verifier)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stream = self.path.open("a+b")
        try:
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            stream.close()
            raise
        self._file = stream
        return self

    def release(self):
        if self._file is not None:
            self._file.close()  # 关闭唯一持有的描述符，内核释放字节锁。
            self._file = None

    __enter__ = acquire

    def __exit__(self, *exc):
        self.release()
