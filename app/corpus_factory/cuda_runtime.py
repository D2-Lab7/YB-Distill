"""On-demand persistent CUDA 12 runtime DLL installer for Windows (zero bloat in base installer)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlparse
from uuid import uuid4

import httpx
from packaging.version import InvalidVersion, Version

from corpus_factory.hardware import (
    _REQUIRED_CUDA_DLLS,
    activate_cuda_runtime_path,
    invalidate_hardware_cache,
    probe_compute_environment,
)
from corpus_factory.paths import RuntimePaths
from corpus_factory.proc_guard import check_disk_free_space
from corpus_factory.security import assert_no_reparse_point, scrub_sensitive_text

CUDA_RUNTIME_PACKAGES: tuple[tuple[str, str], ...] = (
    ("nvidia-cublas-cu12", "12.0.0"),
    ("nvidia-cudnn-cu12", "9.10.0"),
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)
_WHEEL_VER_RE = re.compile(r"^[^-]+-([0-9][^-]*)-.*win_amd64\.whl$", re.IGNORECASE)
_DLL_BASENAME_RE = re.compile(r"^[A-Za-z0-9_.-]+\.dll$", re.IGNORECASE)
_LICENSE_NAME_RE = re.compile(r"(?:^|[._-])(license|notice|copying)", re.IGNORECASE)
_ALIYUN_ANCHOR_RE = re.compile(r"<a\s+([^>]+)>", re.IGNORECASE)
_HREF_ATTR_RE = re.compile(r'href\s*=\s*"([^"]*win_amd64\.whl[^"]*)"', re.IGNORECASE)
_MIN_FREE_DISK_GB = 3.0
_SIMPLE_JSON_ACCEPT = "application/vnd.pypi.simple.v1+json"
_REGISTRY_OP_ID = "cuda_runtime_install"


@dataclass(frozen=True)
class WheelMeta:
    package: str
    version: str
    filename: str
    url: str
    sha256: str
    size_bytes: int
    source: str


def _parse_version_safe(raw: str) -> Version | None:
    try:
        return Version(str(raw).strip())
    except InvalidVersion:
        return None


def _is_safe_wheel_url(url: str, expected_filename: str = "") -> bool:
    """Require strict HTTPS wheel URL without userinfo, traversal, or filename mismatch."""
    parsed = urlparse(str(url or "").strip())
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    parts = [p for p in parsed.path.split("/") if p]
    if any(p in (".", "..") for p in parts):
        return False
    if not parts:
        return False
    fname = parts[-1]
    if not fname.lower().endswith("win_amd64.whl"):
        return False
    if expected_filename and fname != expected_filename:
        return False
    return True


def _select_best_simple_file(
    pkg_name: str,
    files: list[dict[str, Any]],
    *,
    base_url: str,
    min_version: str,
    source: str,
) -> WheelMeta | None:
    min_ver = Version(min_version)
    pkg_norm = pkg_name.lower().replace("-", "_")
    candidates: list[tuple[Version, WheelMeta]] = []
    for item in files:
        if not isinstance(item, dict) or item.get("yanked"):
            continue
        fname = str(item.get("filename") or "").strip()
        if not fname.lower().endswith("win_amd64.whl"):
            continue
        if not fname.lower().startswith(pkg_norm + "-"):
            continue
        m_ver = _WHEEL_VER_RE.match(fname)
        if not m_ver:
            continue
        ver = _parse_version_safe(m_ver.group(1))
        if ver is None or ver < min_ver or ver.is_prerelease:
            continue
        hashes = item.get("hashes") or {}
        sha = str(hashes.get("sha256") or "").strip().lower()
        if not _SHA256_RE.match(sha):
            continue
        raw_u = str(item.get("url") or "").strip()
        if not raw_u:
            continue
        full_url = urljoin(base_url, raw_u)
        if not _is_safe_wheel_url(full_url, fname):
            continue
        size_b = int(item.get("size") or 0)
        candidates.append(
            (
                ver,
                WheelMeta(
                    package=pkg_name,
                    version=str(ver),
                    filename=fname,
                    url=full_url,
                    sha256=sha,
                    size_bytes=size_b,
                    source=source,
                ),
            )
        )
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates[0][1]


def _select_best_aliyun_html(
    pkg_name: str,
    html_text: str,
    *,
    base_url: str,
    min_version: str,
) -> WheelMeta | None:
    min_ver = Version(min_version)
    pkg_norm = pkg_name.lower().replace("-", "_")
    candidates: list[tuple[Version, WheelMeta]] = []
    for m_anchor in _ALIYUN_ANCHOR_RE.finditer(html_text or ""):
        attrs = m_anchor.group(1)
        if re.search(r"\bdata-yanked\b", attrs, re.IGNORECASE):
            continue
        m_href = _HREF_ATTR_RE.search(attrs)
        if not m_href:
            continue
        href = m_href.group(1).strip()
        full = urljoin(base_url, href)
        parsed = urlparse(full)
        fname = Path(parsed.path).name
        if not fname.lower().startswith(pkg_norm + "-"):
            continue
        m_ver = _WHEEL_VER_RE.match(fname)
        if not m_ver:
            continue
        ver = _parse_version_safe(m_ver.group(1))
        if ver is None or ver < min_ver or ver.is_prerelease:
            continue
        frag = parsed.fragment or ""
        if not frag.lower().startswith("sha256="):
            continue
        sha = frag.split("=", 1)[1].strip().lower()
        if not _SHA256_RE.match(sha):
            continue
        clean_url = full.split("#", 1)[0]
        if not _is_safe_wheel_url(clean_url, fname):
            continue
        candidates.append(
            (
                ver,
                WheelMeta(
                    package=pkg_name,
                    version=str(ver),
                    filename=fname,
                    url=clean_url,
                    sha256=sha,
                    size_bytes=0,
                    source="aliyun-simple",
                ),
            )
        )
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates[0][1]


def _select_best_pypi_json(
    pkg_name: str,
    data: dict[str, Any],
    *,
    min_version: str,
    source: str,
    rewrite_mirror_prefix: str = "",
) -> WheelMeta | None:
    min_ver = Version(min_version)
    pkg_norm = pkg_name.lower().replace("-", "_")
    candidates: list[tuple[Version, WheelMeta]] = []

    def _inspect_list(ver_str: str, items: Any) -> None:
        if not isinstance(items, list):
            return
        ver = _parse_version_safe(ver_str)
        if ver is None or ver < min_ver or ver.is_prerelease:
            return
        for u in items:
            if not isinstance(u, dict) or u.get("yanked"):
                continue
            if u.get("packagetype") != "bdist_wheel":
                continue
            fname = str(u.get("filename") or "").strip()
            if not fname.lower().endswith("win_amd64.whl"):
                continue
            if not fname.lower().startswith(pkg_norm + "-"):
                continue
            sha = str((u.get("digests") or {}).get("sha256") or "").strip().lower()
            if not _SHA256_RE.match(sha):
                continue
            dl_url = str(u.get("url") or "").strip()
            if not dl_url:
                continue
            if rewrite_mirror_prefix and dl_url.startswith("https://files.pythonhosted.org/"):
                dl_url = rewrite_mirror_prefix.rstrip("/") + "/" + dl_url.removeprefix("https://files.pythonhosted.org/")
            if not _is_safe_wheel_url(dl_url, fname):
                continue
            candidates.append(
                (
                    ver,
                    WheelMeta(
                        package=pkg_name,
                        version=str(ver),
                        filename=fname,
                        url=dl_url,
                        sha256=sha,
                        size_bytes=int(u.get("size") or 0),
                        source=source,
                    ),
                )
            )

    _inspect_list(str((data.get("info") or {}).get("version") or ""), data.get("urls") or [])
    releases = data.get("releases") or {}
    if isinstance(releases, dict):
        for ver_k, rel_files in releases.items():
            _inspect_list(str(ver_k), rel_files)
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates[0][1]


def _make_httpx_client(*, proxy_url: str = "", timeout: float = 20.0) -> httpx.Client:
    kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(timeout, connect=10.0),
        "follow_redirects": True,
        "trust_env": False,
        "headers": {"User-Agent": "YB-Distill-CUDA-Installer/1.1.5"},
    }
    if proxy_url:
        kwargs["proxy"] = proxy_url
    return httpx.Client(**kwargs)


def resolve_cuda_wheel_metadata(
    pkg_name: str,
    *,
    min_version: str,
    proxy_url: str = "",
    client_factory: Callable[..., httpx.Client] | None = None,
) -> WheelMeta:
    """Resolve latest verified win_amd64 wheel metadata with mandatory SHA-256 across mirrors."""
    factory = client_factory or _make_httpx_client
    attempts: list[tuple[str, str, str]] = [
        ("tuna-simple", f"https://pypi.tuna.tsinghua.edu.cn/simple/{pkg_name}/", ""),
        ("aliyun-simple", f"https://mirrors.aliyun.com/pypi/simple/{pkg_name}/", ""),
        ("tuna-json", f"https://pypi.tuna.tsinghua.edu.cn/pypi/{pkg_name}/json", ""),
        ("pypi-simple", f"https://pypi.org/simple/{pkg_name}/", proxy_url),
        ("pypi-json", f"https://pypi.org/pypi/{pkg_name}/json", proxy_url),
    ]
    if proxy_url:
        attempts.append(("pypi-simple-direct", f"https://pypi.org/simple/{pkg_name}/", ""))
    errors: list[str] = []
    for source, url, eff_proxy in attempts:
        try:
            with factory(proxy_url=eff_proxy, timeout=15.0) as cli:
                hdrs = {"Accept": _SIMPLE_JSON_ACCEPT} if "simple" in source and "aliyun" not in source else {}
                resp = cli.get(url, headers=hdrs)
            if resp.status_code != 200:
                errors.append(f"{source}: HTTP {resp.status_code}")
                continue
            if str(resp.url).lower().startswith("http://"):
                errors.append(f"{source}: 拒绝非 HTTPS 重定向")
                continue
            ct = (resp.headers.get("content-type") or "").lower()
            meta: WheelMeta | None = None
            if source in ("tuna-simple", "pypi-simple", "pypi-simple-direct") and "json" in ct:
                meta = _select_best_simple_file(
                    pkg_name,
                    resp.json().get("files") or [],
                    base_url=str(resp.url),
                    min_version=min_version,
                    source=source,
                )
            elif source == "aliyun-simple":
                meta = _select_best_aliyun_html(
                    pkg_name,
                    resp.text,
                    base_url=str(resp.url),
                    min_version=min_version,
                )
            elif "json" in ct:
                rewrite = "https://pypi.tuna.tsinghua.edu.cn" if source == "tuna-json" else ""
                meta = _select_best_pypi_json(
                    pkg_name,
                    resp.json(),
                    min_version=min_version,
                    source=source,
                    rewrite_mirror_prefix=rewrite,
                )
            if meta is not None:
                return meta
            errors.append(f"{source}: 未找到 >= {min_version} 且含 SHA-256 的 win_amd64 wheel")
        except Exception as exc:
            errors.append(f"{source}: {type(exc).__name__}: {scrub_sensitive_text(str(exc))[:120]}")
    raise RuntimeError(f"无法获取 {pkg_name} 的 CUDA 12 安装包元数据：{' | '.join(errors)}")


def _extract_dlls_and_licenses_from_wheel(wheel_path: Path, bin_dir: Path, lic_dir: Path, pkg_name: str) -> list[str]:
    """Safely extract flat DLLs and NVIDIA license files from a verified wheel archive."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    lic_dir.mkdir(parents=True, exist_ok=True)
    extracted_dlls: list[str] = []
    with zipfile.ZipFile(wheel_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            member_norm = info.filename.replace("\\", "/")
            if member_norm.startswith("/") or ".." in member_norm.split("/"):
                raise RuntimeError(f"CUDA_WHEEL_UNSAFE_PATH: wheel 包含非法路径成员 {member_norm}")
            base = Path(member_norm).name
            if not base:
                continue
            low_norm = member_norm.lower()
            if _DLL_BASENAME_RE.match(base) and "/bin/" in f"/{low_norm}":
                dst = bin_dir / base
                with zf.open(info, "r") as src, dst.open("wb") as out:
                    shutil.copyfileobj(src, out, length=1024 * 1024)
                extracted_dlls.append(base)
            elif ".dist-info/" in low_norm and _LICENSE_NAME_RE.search(base):
                safe_name = f"{pkg_name}_{base}"
                dst = lic_dir / safe_name
                with zf.open(info, "r") as src, dst.open("wb") as out:
                    shutil.copyfileobj(src, out, length=256 * 1024)
    return extracted_dlls


class CudaRuntimeInstaller:
    """Thread-safe single-flight CUDA 12 runtime downloader with full transactional rollback."""

    def __init__(
        self,
        *,
        paths: RuntimePaths,
        config_store: Any = None,
        registry: Any = None,
        client_factory: Callable[..., httpx.Client] | None = None,
        metadata_resolver: Callable[..., WheelMeta] | None = None,
    ) -> None:
        self.paths = paths
        self.config_store = config_store
        self.registry = registry
        self._client_factory = client_factory or _make_httpx_client
        self._metadata_resolver = metadata_resolver or resolve_cuda_wheel_metadata
        self._lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._worker: threading.Thread | None = None
        self._max_pct = 0
        self._state: dict[str, Any] = {
            "status": "idle",
            "progress_pct": 0,
            "downloaded_mb": 0.0,
            "total_mb": 0.0,
            "current_package": "",
            "detail": "",
            "error": "",
            "packages": [],
            "updated_at": "",
        }

    def _update(self, *, progress_pct: int | None = None, reset_pct: bool = False, **kwargs: Any) -> None:
        with self._lock:
            if reset_pct:
                self._max_pct = 0
            if progress_pct is not None:
                clamped = max(0, min(100, int(progress_pct)))
                if clamped >= self._max_pct:
                    self._max_pct = clamped
                self._state["progress_pct"] = self._max_pct
            self._state.update(kwargs)
            self._state["updated_at"] = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
            snap_pct = int(self._state["progress_pct"])
            snap_stage = str(self._state["status"])
            snap_detail = str(self._state["detail"])
        if self.registry is not None and hasattr(self.registry, "update_stage"):
            try:
                self.registry.update_stage(_REGISTRY_OP_ID, snap_stage, progress_pct=snap_pct, detail=snap_detail)
            except Exception:
                pass

    def status_dict(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def is_running(self) -> bool:
        with self._lock:
            return self._worker is not None and self._worker.is_alive()

    def cancel(self) -> None:
        self._cancel_event.set()

    def _effective_proxy(self) -> str:
        if self.config_store is None:
            return ""
        net = (self.config_store.get_internal() or {}).get("network") or {}
        return str(net.get("youtube_proxy") or net.get("llm_proxy") or "").strip()

    def start_install(self) -> tuple[bool, dict[str, Any]]:
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return False, dict(self._state)
            self._cancel_event = threading.Event()
            self._max_pct = 0
            self._state.update(
                status="resolving",
                progress_pct=0,
                downloaded_mb=0.0,
                total_mb=0.0,
                current_package="",
                detail="正在查询 NVIDIA CUDA 12 加速组件版本...",
                error="",
                packages=[],
                updated_at=datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            )
            if self.registry is not None:
                registered = self.registry.try_register(
                    _REGISTRY_OP_ID,
                    "cuda_runtime_install",
                    "system",
                    self._cancel_event,
                    stage="resolving",
                    progress_pct=0,
                    detail="正在查询 NVIDIA CUDA 12 加速组件版本...",
                )
                if not registered:
                    raise RuntimeError("系统正在关闭或存在同名安装任务，暂无法启动 CUDA 12 安装。")
            t = threading.Thread(target=self._run_worker, name="cuda12-installer", daemon=True)
            self._worker = t
            t.start()
            return True, dict(self._state)

    def run_sync(self) -> dict[str, Any]:
        """Synchronous helper used by tests and CLI verification scripts."""
        self._cancel_event = threading.Event()
        with self._lock:
            self._max_pct = 0
        if self.registry is not None:
            registered = self.registry.try_register(
                _REGISTRY_OP_ID,
                "cuda_runtime_install",
                "system",
                self._cancel_event,
                stage="resolving",
                progress_pct=0,
                detail="正在查询 NVIDIA CUDA 12 加速组件版本...",
            )
            if not registered:
                raise RuntimeError("系统正在关闭或存在同名安装任务，暂无法启动 CUDA 12 安装。")
        self._run_worker()
        return self.status_dict()

    def _check_cancel(self) -> None:
        if self._cancel_event.is_set():
            raise InterruptedError("CUDA 12 加速组件安装已取消。")

    def _download_wheel(
        self,
        meta: WheelMeta,
        dest_file: Path,
        *,
        completed_bytes_before: int,
        est_total_bytes: int,
    ) -> int:
        if not _is_safe_wheel_url(meta.url, meta.filename):
            raise RuntimeError(f"CUDA_WHEEL_UNSAFE_URL: 非法或非 HTTPS 下载地址：{meta.url}")
        proxy_candidates = [""]
        cfg_proxy = self._effective_proxy()
        if cfg_proxy:
            proxy_candidates.append(cfg_proxy)
        last_exc: Exception | None = None
        for eff_proxy in proxy_candidates:
            hasher = hashlib.sha256()
            written = 0
            try:
                with self._client_factory(proxy_url=eff_proxy, timeout=60.0) as cli:
                    with cli.stream("GET", meta.url) as resp:
                        if str(resp.url).lower().startswith("http://"):
                            raise RuntimeError(f"CUDA_WHEEL_UNSAFE_URL: 拒绝非 HTTPS 重定向：{resp.url}")
                        if resp.status_code != 200:
                            raise RuntimeError(f"下载 {meta.filename} 失败：HTTP {resp.status_code}")
                        header_len = int(resp.headers.get("content-length") or 0)
                        pkg_total = header_len or meta.size_bytes
                        dyn_total = max(est_total_bytes, completed_bytes_before + pkg_total, 1)
                        with dest_file.open("wb") as fh:
                            for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                                self._check_cancel()
                                if not chunk:
                                    continue
                                fh.write(chunk)
                                hasher.update(chunk)
                                written += len(chunk)
                                cur_total = completed_bytes_before + written
                                dl_mb = round(cur_total / (1024.0 * 1024.0), 1)
                                tot_mb = round(dyn_total / (1024.0 * 1024.0), 1)
                                # Downloads occupy strictly monotonic 2..88% across all packages combined.
                                pct = min(88, max(2, 2 + int(round((cur_total / dyn_total) * 86))))
                                self._update(
                                    status="downloading",
                                    progress_pct=pct,
                                    downloaded_mb=dl_mb,
                                    total_mb=tot_mb,
                                    current_package=meta.package,
                                    detail=f"正在下载 {meta.package} ({meta.version})：{pct}% ({dl_mb:.1f} MB / {tot_mb:.1f} MB)",
                                )
                actual_sha = hasher.hexdigest().lower()
                if actual_sha != meta.sha256.lower():
                    dest_file.unlink(missing_ok=True)
                    raise RuntimeError(
                        f"CUDA_WHEEL_SHA256_MISMATCH: {meta.filename} 校验失败（expected={meta.sha256}, actual={actual_sha}）"
                    )
                return written
            except InterruptedError:
                dest_file.unlink(missing_ok=True)
                raise
            except RuntimeError as exc:
                if "CUDA_WHEEL_SHA256_MISMATCH" in str(exc) or "CUDA_WHEEL_UNSAFE_URL" in str(exc):
                    dest_file.unlink(missing_ok=True)
                    raise
                dest_file.unlink(missing_ok=True)
                last_exc = exc
            except Exception as exc:
                dest_file.unlink(missing_ok=True)
                last_exc = exc
        raise RuntimeError(f"下载 {meta.filename} 失败：{scrub_sensitive_text(str(last_exc))}")

    def _run_worker(self) -> None:
        stage_dir: Path | None = None
        bak_tag = uuid4().hex[:8]
        final_bin = self.paths.cuda_runtime_dir / "bin"
        final_lic = self.paths.cuda_runtime_dir / "licenses"
        manifest_path = self.paths.cuda_runtime_dir / "manifest.json"
        bak_bin = self.paths.cuda_runtime_dir / f".bin.bak.{bak_tag}"
        bak_lic = self.paths.cuda_runtime_dir / f".licenses.bak.{bak_tag}"
        bak_manifest = self.paths.cuda_runtime_dir / f".manifest.bak.{bak_tag}"
        had_bin = had_lic = had_manifest = False
        swapped = False
        old_path_env = os.environ.get("PATH", "")

        try:
            cuda_root = self.paths.cuda_runtime_dir
            assert_no_reparse_point(cuda_root, self.paths.user_data_dir)
            self.paths.cache_dir.mkdir(parents=True, exist_ok=True)
            check_disk_free_space(self.paths.cache_dir, _MIN_FREE_DISK_GB)
            cuda_root.mkdir(parents=True, exist_ok=True)
            assert_no_reparse_point(final_bin, self.paths.user_data_dir)
            assert_no_reparse_point(final_lic, self.paths.user_data_dir)

            proxy_url = self._effective_proxy()
            self._update(status="resolving", progress_pct=1, reset_pct=True, detail="正在查询清华 / 阿里镜像源 CUDA 12 组件元数据...")
            metas: list[WheelMeta] = []
            for pkg_name, min_ver in CUDA_RUNTIME_PACKAGES:
                self._check_cancel()
                meta = self._metadata_resolver(pkg_name, min_version=min_ver, proxy_url=proxy_url)
                metas.append(meta)

            est_total = sum(max(m.size_bytes, 400 * 1024 * 1024) for m in metas)
            self._update(
                status="downloading",
                progress_pct=2,
                total_mb=round(est_total / (1024.0 * 1024.0), 1),
                packages=[{"package": m.package, "version": m.version, "source": m.source, "sha256": m.sha256} for m in metas],
                detail="正在准备流式下载 CUDA 12 加速组件...",
            )

            stage_dir = cuda_root / f".staging_{uuid4().hex[:10]}"
            whl_dir = stage_dir / "wheels"
            bin_stage = stage_dir / "bin"
            lic_stage = stage_dir / "licenses"
            whl_dir.mkdir(parents=True, exist_ok=True)
            bin_stage.mkdir(parents=True, exist_ok=True)
            lic_stage.mkdir(parents=True, exist_ok=True)

            done_bytes = 0
            downloaded_whls: list[tuple[WheelMeta, Path]] = []
            for meta in metas:
                self._check_cancel()
                whl_path = whl_dir / meta.filename
                got = self._download_wheel(
                    meta,
                    whl_path,
                    completed_bytes_before=done_bytes,
                    est_total_bytes=est_total,
                )
                done_bytes += got
                downloaded_whls.append((meta, whl_path))

            # Extraction occupies strictly monotonic 89..94% AFTER all downloads finish.
            all_dlls: list[str] = []
            for idx, (meta, whl_path) in enumerate(downloaded_whls, start=1):
                self._check_cancel()
                ext_pct = 88 + int(round((idx / max(len(downloaded_whls), 1)) * 6))
                self._update(
                    status="extracting",
                    progress_pct=ext_pct,
                    current_package=meta.package,
                    detail=f"全部组件 SHA-256 校验通过，正在提取 {meta.package} 动态库...",
                )
                all_dlls.extend(_extract_dlls_and_licenses_from_wheel(whl_path, bin_stage, lic_stage, meta.package))
                whl_path.unlink(missing_ok=True)

            missing_req = [d for d in _REQUIRED_CUDA_DLLS if not (bin_stage / d).is_file()]
            if missing_req:
                raise RuntimeError(f"CUDA_WHEEL_MISSING_DLL: 解压后缺少必要运行库 {missing_req}")

            self._check_cancel()
            self._update(status="verifying", progress_pct=96, detail="正在原子提交加速组件并验证 NVIDIA 显卡...")

            # Build complete manifest inside staging before touching live files.
            manifest = {
                "installed_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
                "packages": [
                    {
                        "package": m.package,
                        "version": m.version,
                        "filename": m.filename,
                        "sha256": m.sha256,
                        "source": m.source,
                    }
                    for m in metas
                ],
                "dll_files": sorted(set(all_dlls)),
            }
            staged_manifest = stage_dir / "manifest.json"
            staged_manifest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

            # Transactional swap: retain ALL backups until activation & CUDA self-check PASS.
            had_bin = final_bin.exists()
            had_lic = final_lic.exists()
            had_manifest = manifest_path.exists()
            swapped = True
            if had_bin:
                final_bin.replace(bak_bin)
            if had_lic:
                final_lic.replace(bak_lic)
            if had_manifest:
                manifest_path.replace(bak_manifest)

            bin_stage.replace(final_bin)
            lic_stage.replace(final_lic)
            staged_manifest.replace(manifest_path)

            activate_cuda_runtime_path(
                final_bin,
                base_dir=self.paths.user_data_dir,
                force_invalidate=True,
                require_manifest=True,
            )

            import ctranslate2  # type: ignore

            cuda_cnt = int(ctranslate2.get_cuda_device_count())
            hw = probe_compute_environment("auto", use_cache=False)
            if cuda_cnt <= 0 or not hw.get("cuda_ready"):
                raise RuntimeError(
                    f"CUDA 运行库已下载但硬件自检未通过（cuda_count={cuda_cnt}, detail={hw.get('cuda_detail')}）"
                )
            self._check_cancel()

            # Commit succeeded: remove backups now.
            swapped = False
            for bk in (bak_bin, bak_lic):
                if bk.exists():
                    shutil.rmtree(bk, ignore_errors=True)
            bak_manifest.unlink(missing_ok=True)

            short = str(hw.get("gpu_short_name") or hw.get("gpu_name") or "CUDA GPU")
            self._update(
                status="ready",
                progress_pct=100,
                current_package="",
                detail=f"NVIDIA 显卡加速已启用：CUDA · {short}（升级软件自动保留）",
                error="",
            )
        except BaseException as exc:
            # Roll back entire transaction (bin, licenses, manifest, PATH, hardware cache) on any failure/cancel.
            if swapped:
                os.environ["PATH"] = old_path_env
                try:
                    if final_bin.exists():
                        shutil.rmtree(final_bin, ignore_errors=True)
                    if had_bin and bak_bin.exists():
                        bak_bin.replace(final_bin)
                except OSError:
                    pass
                try:
                    if final_lic.exists():
                        shutil.rmtree(final_lic, ignore_errors=True)
                    if had_lic and bak_lic.exists():
                        bak_lic.replace(final_lic)
                except OSError:
                    pass
                try:
                    manifest_path.unlink(missing_ok=True)
                    if had_manifest and bak_manifest.exists():
                        bak_manifest.replace(manifest_path)
                except OSError:
                    pass
                invalidate_hardware_cache()

            if isinstance(exc, InterruptedError):
                self._update(status="cancelled", error=str(exc), detail=str(exc))
            elif isinstance(exc, Exception):
                msg = scrub_sensitive_text(str(exc))[:400]
                self._update(status="error", error=msg, detail=f"启用失败：{msg}")
            else:
                raise
        finally:
            if stage_dir is not None and stage_dir.exists():
                shutil.rmtree(stage_dir, ignore_errors=True)
            if self.registry is not None:
                try:
                    self.registry.unregister(_REGISTRY_OP_ID)
                except Exception:
                    pass
