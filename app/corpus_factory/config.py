"""Application configuration persistence (config.yaml), secret masking, and topic metadata."""

from __future__ import annotations

import copy
import re
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

import yaml

from corpus_factory.paths import RuntimePaths, resolve_configured_dir, resolve_configured_dir_raw
from corpus_factory.security import validate_safe_slug

VALID_WHISPER_MODELS = ("small", "medium", "large-v3-turbo")
VALID_DEVICE_MODES = ("auto", "cuda", "cpu")
VALID_ASR_LANGUAGES = ("auto", "zh", "en", "ja")
VALID_OUTPUT_LANGUAGES = ("zh-CN", "en", "source")
VALID_UI_LANGUAGES = ("zh-CN", "en")
VALID_MODEL_MIRRORS = ("hf-mirror", "modelscope", "official")
VALID_PREFERRED_DISTILL_MODES = ("copy_prompt", "api_auto")

_PROXY_MASK_MARKER = "****"

BUILTIN_DOMAIN_DEFAULTS: tuple[dict[str, Any], ...] = (
    {
        "slug": "general_inbox",
        "label": "通用干货与随手收藏",
        "label_en": "General Knowledge & Inbox",
        "lens_id": "general_inbox",
        "is_builtin": True,
        "custom_label": False,
        "custom_label_zh": False,
        "custom_label_en": False,
        "hidden": False,
    },
    {
        "slug": "coding_ai",
        "label": "编程开发与 AI 工程",
        "label_en": "Coding & AI Engineering",
        "lens_id": "coding_ai",
        "is_builtin": True,
        "custom_label": False,
        "custom_label_zh": False,
        "custom_label_en": False,
        "hidden": False,
    },
    {
        "slug": "research_business",
        "label": "金融投研与商业分析",
        "label_en": "Finance, Research & Business",
        "lens_id": "research_business",
        "is_builtin": True,
        "custom_label": False,
        "custom_label_zh": False,
        "custom_label_en": False,
        "hidden": False,
    },
    {
        "slug": "content_marketing",
        "label": "电商运营与营销增长",
        "label_en": "E-Commerce & Growth Marketing",
        "lens_id": "content_marketing",
        "is_builtin": True,
        "custom_label": False,
        "custom_label_zh": False,
        "custom_label_en": False,
        "hidden": False,
    },
    {
        "slug": "software_ui",
        "label": "软件产品与界面拆解",
        "label_en": "Software UI & Product Teardown",
        "lens_id": "software_ui",
        "is_builtin": True,
        "custom_label": False,
        "custom_label_zh": False,
        "custom_label_en": False,
        "hidden": False,
    },
    {
        "slug": "product_review",
        "label": "数码硬件与选购避坑",
        "label_en": "Tech Hardware & Buying Guide",
        "lens_id": "product_review",
        "is_builtin": True,
        "custom_label": False,
        "custom_label_zh": False,
        "custom_label_en": False,
        "hidden": False,
    },
    {
        "slug": "tutorial_skills",
        "label": "职场技能与效率工具",
        "label_en": "Workplace Skills & Productivity",
        "lens_id": "tutorial_skills",
        "is_builtin": True,
        "custom_label": False,
        "custom_label_zh": False,
        "custom_label_en": False,
        "hidden": False,
    },
    {
        "slug": "exam_language",
        "label": "备考考证与外语精学",
        "label_en": "Exam Prep & Language Learning",
        "lens_id": "exam_language",
        "is_builtin": True,
        "custom_label": False,
        "custom_label_zh": False,
        "custom_label_en": False,
        "hidden": False,
    },
    {
        "slug": "cooking_recipes",
        "label": "美食菜谱与料理复刻",
        "label_en": "Recipes & Culinary Guide",
        "lens_id": "cooking_recipes",
        "is_builtin": True,
        "custom_label": False,
        "custom_label_zh": False,
        "custom_label_en": False,
        "hidden": False,
    },
    {
        "slug": "fitness_health",
        "label": "健身康复与健康管理",
        "label_en": "Fitness, Rehab & Health",
        "lens_id": "fitness_health",
        "is_builtin": True,
        "custom_label": False,
        "custom_label_zh": False,
        "custom_label_en": False,
        "hidden": False,
    },
    {
        "slug": "humanities_podcast",
        "label": "人文社科与深度播客",
        "label_en": "Humanities & Deep Podcasts",
        "lens_id": "humanities_podcast",
        "is_builtin": True,
        "custom_label": False,
        "custom_label_zh": False,
        "custom_label_en": False,
        "hidden": False,
    },
)

_BUILTIN_BY_SLUG: dict[str, dict[str, Any]] = {d["slug"]: d for d in BUILTIN_DOMAIN_DEFAULTS}


def mask_secret(value: str) -> str:
    """Mask an API key into sk-****xxxx format (never expose full secret to frontend)."""
    raw = (value or "").strip()
    if not raw:
        return ""
    if _PROXY_MASK_MARKER in raw:
        return raw
    if len(raw) <= 8:
        return "****"
    m = re.match(r"^([A-Za-z]{2,8}[-_])", raw)
    if m and len(raw) > len(m.group(1)) + 4:
        return f"{m.group(1)}****{raw[-4:]}"
    return f"{raw[:2]}****{raw[-4:]}"


def mask_proxy_url(url: str) -> str:
    """Mask password inside proxy URL such as http://user:pass@127.0.0.1:7897."""
    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.password is None:
        return raw
    user = parsed.username or ""
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    netloc = f"{user}:****@{host}{port}"
    return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))


def is_masked_placeholder(value: str | None) -> bool:
    return bool(value and _PROXY_MASK_MARKER in value)


def _merge_secret_update(existing: str, incoming: Any, clear_flag: bool = False) -> str:
    if clear_flag:
        return ""
    if incoming is None:
        return existing
    text = str(incoming).strip()
    if not text:
        return ""
    if is_masked_placeholder(text):
        return existing
    return text


def _validate_display_label(label: str, *, field_name: str = "专题名称") -> str:
    cleaned = (label or "").strip()
    if not cleaned:
        raise ValueError(f"{field_name}不能为空。")
    if re.search(r"[\x00-\x1f]", cleaned):
        raise ValueError(f"{field_name}包含非法控制字符。")
    if len(cleaned) > 64:
        raise ValueError(f"{field_name}长度不能超过 64 个字符。")
    return cleaned


def _normalize_domain_entry(raw: dict[str, Any]) -> dict[str, Any]:
    slug = str(raw.get("slug") or "").strip()
    builtin = _BUILTIN_BY_SLUG.get(slug)
    is_builtin = bool(raw.get("is_builtin")) if "is_builtin" in raw else (builtin is not None)
    default_zh = builtin["label"] if builtin else slug
    default_en = builtin["label_en"] if builtin else (str(raw.get("label") or slug).strip())
    label = str(raw.get("label") or default_zh).strip()
    label_en = str(raw.get("label_en") or (default_en if is_builtin else label)).strip()
    if "custom_label_zh" in raw:
        custom_label_zh = bool(raw.get("custom_label_zh"))
    elif "custom_label" in raw:
        custom_label_zh = bool(raw.get("custom_label")) if (not is_builtin or (builtin is not None and label != builtin["label"])) else False
    elif is_builtin and builtin is not None:
        custom_label_zh = label != builtin["label"]
    else:
        custom_label_zh = True
    if "custom_label_en" in raw:
        custom_label_en = bool(raw.get("custom_label_en"))
    elif is_builtin and builtin is not None:
        custom_label_en = label_en != builtin["label_en"]
    else:
        custom_label_en = bool(label_en and label_en != label) or not is_builtin
    return {
        "slug": slug,
        "label": label,
        "label_en": label_en,
        "lens_id": str(raw.get("lens_id") or (builtin["lens_id"] if builtin else "general_inbox")).strip(),
        "is_builtin": is_builtin,
        "custom_label": bool(custom_label_zh or custom_label_en),
        "custom_label_zh": custom_label_zh,
        "custom_label_en": custom_label_en,
        "hidden": bool(raw.get("hidden", False)),
    }


def default_config_dict(paths: RuntimePaths) -> dict[str, Any]:
    return {
        "server": {
            "port": 18765,
            "min_free_disk_gb": 2.0,
        },
        "paths": {
            "corpus_library_dir": str(paths.default_corpus_library_dir),
            "media_archive_dir": str(paths.media_archive_dir),
            "model_cache_dir": str(paths.model_cache_dir),
        },
        "network": {
            "douyin_direct_ipv4": True,
            "youtube_proxy": "",
            "llm_proxy": "",
            "model_mirror": "hf-mirror",
        },
        "compute": {
            "whisper_model": "large-v3-turbo",
            "device_mode": "auto",
            "asr_language": "auto",
            "output_language": "zh-CN",
        },
        "llm": {
            "base_url": "",
            "api_key": "",
            "model": "",
            "input_price_per_1m": 0.5,
            "output_price_per_1m": 1.5,
            "max_cost_per_run_usd": 1.0,
        },
        "vlm": {
            "enabled": False,
            "base_url": "",
            "api_key": "",
            "model": "",
            "input_price_per_1m": 1.0,
            "output_price_per_1m": 3.0,
        },
        "domains": copy.deepcopy(list(BUILTIN_DOMAIN_DEFAULTS)),
        "removed_builtin_domains": [],
        "ui_language": "zh-CN",
        "onboarding_done": False,
        "wizard_completed": False,
        "preferred_distill_mode": "copy_prompt",
    }


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


class ConfigStore:
    """Thread-safe YAML config manager with secret masking, safe updates, and topic metadata."""

    def __init__(self, paths: RuntimePaths) -> None:
        self.paths = paths
        self.paths.ensure_dirs()
        self._lock = threading.RLock()
        self._data = self.load()

    def load(self) -> dict[str, Any]:
        defaults = default_config_dict(self.paths)
        if not self.paths.config_path.is_file():
            self._save_raw(defaults)
            return defaults
        raw_text = self.paths.config_path.read_text(encoding="utf-8")
        loaded = yaml.safe_load(raw_text) or {}
        if not isinstance(loaded, dict):
            raise ValueError(f"配置文件格式非法：{self.paths.config_path}")
        merged = _deep_merge(defaults, loaded)

        # Normalize domain entries & migrate legacy 10-topic configs by prepending general_inbox
        raw_domains = merged.get("domains") or []
        norm_domains: list[dict[str, Any]] = []
        seen_slugs: set[str] = set()
        for item in raw_domains:
            if not isinstance(item, dict):
                continue
            norm = _normalize_domain_entry(item)
            if not norm["slug"] or norm["slug"] in seen_slugs:
                continue
            seen_slugs.add(norm["slug"])
            norm_domains.append(norm)
        if not norm_domains:
            norm_domains = copy.deepcopy(list(BUILTIN_DOMAIN_DEFAULTS))
            seen_slugs = {d["slug"] for d in norm_domains}
        removed_builtins = {str(s) for s in (merged.get("removed_builtin_domains") or []) if s}
        if "general_inbox" not in seen_slugs and "general_inbox" not in removed_builtins:
            norm_domains.insert(0, copy.deepcopy(_BUILTIN_BY_SLUG["general_inbox"]))
        merged["domains"] = norm_domains
        merged["removed_builtin_domains"] = sorted(removed_builtins)

        # Guarantee at least one visible domain
        if merged["domains"] and not any(not d.get("hidden") for d in merged["domains"]):
            merged["domains"][0]["hidden"] = False

        # Backward compatibility: sync legacy wizard_completed -> onboarding_done
        if "onboarding_done" not in loaded and bool(loaded.get("wizard_completed")):
            merged["onboarding_done"] = True
        elif bool(merged.get("onboarding_done")) and not bool(merged.get("wizard_completed")):
            merged["wizard_completed"] = True
        if str(merged.get("preferred_distill_mode") or "") not in VALID_PREFERRED_DISTILL_MODES:
            merged["preferred_distill_mode"] = "copy_prompt"
        if str(merged.get("ui_language") or "") not in VALID_UI_LANGUAGES:
            merged["ui_language"] = "zh-CN"
        return merged

    def _save_raw(self, data: dict[str, Any]) -> None:
        self.paths.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.paths.config_path.with_suffix(".yaml.tmp")
        tmp.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
        tmp.replace(self.paths.config_path)

    def get_internal(self) -> dict[str, Any]:
        return copy.deepcopy(self._data)

    def get_public(self) -> dict[str, Any]:
        """Return config safe for frontend display (API keys and proxy passwords masked)."""
        data = copy.deepcopy(self._data)
        data["llm"]["api_key"] = mask_secret(data["llm"].get("api_key", ""))
        data["llm"]["has_api_key"] = bool(self._data["llm"].get("api_key", "").strip())
        data["vlm"]["api_key"] = mask_secret(data["vlm"].get("api_key", ""))
        data["vlm"]["has_api_key"] = bool(self._data["vlm"].get("api_key", "").strip())
        data["network"]["youtube_proxy"] = mask_proxy_url(data["network"].get("youtube_proxy", ""))
        data["network"]["llm_proxy"] = mask_proxy_url(data["network"].get("llm_proxy", ""))
        return data

    def collect_extra_secrets(self) -> list[str]:
        secrets: list[str] = []
        for candidate in (
            self._data.get("llm", {}).get("api_key", ""),
            self._data.get("vlm", {}).get("api_key", ""),
        ):
            if candidate:
                secrets.append(str(candidate))
        for proxy_key in ("youtube_proxy", "llm_proxy"):
            raw = str(self._data.get("network", {}).get(proxy_key, "") or "")
            if raw:
                parsed = urlparse(raw)
                if parsed.password:
                    secrets.append(parsed.password)
        return secrets

    def get_corpus_library_dir(self) -> Path:
        raw = str(self._data.get("paths", {}).get("corpus_library_dir", "") or "")
        p = resolve_configured_dir(raw, self.paths.repo_root, self.paths.default_corpus_library_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p

    def get_media_archive_dir(self) -> Path:
        raw = str(self._data.get("paths", {}).get("media_archive_dir", "") or "")
        p = resolve_configured_dir(raw, self.paths.repo_root, self.paths.media_archive_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p

    def get_model_cache_dir(self) -> Path:
        raw = str(self._data.get("paths", {}).get("model_cache_dir", "") or "")
        p = resolve_configured_dir(raw, self.paths.repo_root, self.paths.model_cache_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p

    def get_corpus_library_dir_raw(self) -> Path:
        raw = str(self._data.get("paths", {}).get("corpus_library_dir", "") or "")
        return resolve_configured_dir_raw(raw, self.paths.repo_root, self.paths.default_corpus_library_dir)

    def get_media_archive_dir_raw(self) -> Path:
        raw = str(self._data.get("paths", {}).get("media_archive_dir", "") or "")
        return resolve_configured_dir_raw(raw, self.paths.repo_root, self.paths.media_archive_dir)

    def get_model_cache_dir_raw(self) -> Path:
        raw = str(self._data.get("paths", {}).get("model_cache_dir", "") or "")
        return resolve_configured_dir_raw(raw, self.paths.repo_root, self.paths.model_cache_dir)

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("配置更新参数必须为 JSON 对象。")

        with self._lock:
            return self._update_locked(patch)

    def _update_locked(self, patch: dict[str, Any]) -> dict[str, Any]:
        cur = copy.deepcopy(self._data)

        if isinstance(patch.get("server"), dict):
            s = patch["server"]
            if "port" in s:
                port = int(s["port"])
                if not (1024 <= port <= 65535):
                    raise ValueError("服务端口必须在 1024..65535 之间。")
                cur["server"]["port"] = port
            if "min_free_disk_gb" in s:
                min_gb = float(s["min_free_disk_gb"])
                if min_gb < 0.0:
                    raise ValueError("磁盘安全阈值不能为负数。")
                cur["server"]["min_free_disk_gb"] = min_gb

        if isinstance(patch.get("paths"), dict):
            p = patch["paths"]
            for key in ("corpus_library_dir", "media_archive_dir", "model_cache_dir"):
                if key in p and str(p[key]).strip():
                    cur["paths"][key] = str(p[key]).strip()

        if isinstance(patch.get("network"), dict):
            n = patch["network"]
            if "douyin_direct_ipv4" in n:
                cur["network"]["douyin_direct_ipv4"] = bool(n["douyin_direct_ipv4"])
            if "youtube_proxy" in n:
                cur["network"]["youtube_proxy"] = _merge_secret_update(
                    cur["network"].get("youtube_proxy", ""),
                    n.get("youtube_proxy"),
                    bool(n.get("clear_youtube_proxy")),
                )
            if "llm_proxy" in n:
                cur["network"]["llm_proxy"] = _merge_secret_update(
                    cur["network"].get("llm_proxy", ""),
                    n.get("llm_proxy"),
                    bool(n.get("clear_llm_proxy")),
                )
            if "model_mirror" in n:
                mirror = str(n["model_mirror"]).strip()
                if mirror not in VALID_MODEL_MIRRORS:
                    raise ValueError(f"不支持的模型镜像源：{mirror}")
                cur["network"]["model_mirror"] = mirror

        if isinstance(patch.get("compute"), dict):
            c = patch["compute"]
            if "whisper_model" in c:
                wm = str(c["whisper_model"]).strip()
                if wm not in VALID_WHISPER_MODELS:
                    raise ValueError(f"不支持的 Whisper 档位：{wm}")
                cur["compute"]["whisper_model"] = wm
            if "device_mode" in c:
                dm = str(c["device_mode"]).strip()
                if dm not in VALID_DEVICE_MODES:
                    raise ValueError(f"不支持的推理设备模式：{dm}")
                cur["compute"]["device_mode"] = dm
            if "asr_language" in c:
                al = str(c["asr_language"]).strip()
                if al not in VALID_ASR_LANGUAGES:
                    raise ValueError(f"不支持的识别语言：{al}")
                cur["compute"]["asr_language"] = al
            if "output_language" in c:
                ol = str(c["output_language"]).strip()
                if ol not in VALID_OUTPUT_LANGUAGES:
                    raise ValueError(f"不支持的蒸馏输出语言：{ol}")
                cur["compute"]["output_language"] = ol

        if isinstance(patch.get("llm"), dict):
            llm = patch["llm"]
            for key in ("base_url", "model"):
                if key in llm:
                    cur["llm"][key] = str(llm[key] or "").strip()
            for num_key in ("input_price_per_1m", "output_price_per_1m", "max_cost_per_run_usd"):
                if num_key in llm:
                    val = float(llm[num_key])
                    if val < 0:
                        raise ValueError(f"{num_key} 不能为负数。")
                    cur["llm"][num_key] = val
            if "api_key" in llm or llm.get("clear_api_key"):
                cur["llm"]["api_key"] = _merge_secret_update(
                    cur["llm"].get("api_key", ""),
                    llm.get("api_key"),
                    bool(llm.get("clear_api_key")),
                )

        if isinstance(patch.get("vlm"), dict):
            vlm = patch["vlm"]
            if "enabled" in vlm:
                cur["vlm"]["enabled"] = bool(vlm["enabled"])
            for key in ("base_url", "model"):
                if key in vlm:
                    cur["vlm"][key] = str(vlm[key] or "").strip()
            for num_key in ("input_price_per_1m", "output_price_per_1m"):
                if num_key in vlm:
                    val = float(vlm[num_key])
                    if val < 0:
                        raise ValueError(f"{num_key} 不能为负数。")
                    cur["vlm"][num_key] = val
            if "api_key" in vlm or vlm.get("clear_api_key"):
                cur["vlm"]["api_key"] = _merge_secret_update(
                    cur["vlm"].get("api_key", ""),
                    vlm.get("api_key"),
                    bool(vlm.get("clear_api_key")),
                )

        if "ui_language" in patch:
            ul = str(patch["ui_language"]).strip()
            if ul not in VALID_UI_LANGUAGES:
                raise ValueError(f"不支持的界面语言：{ul}")
            cur["ui_language"] = ul

        if "onboarding_done" in patch or "wizard_completed" in patch:
            done_val = bool(patch["onboarding_done"]) if "onboarding_done" in patch else bool(patch["wizard_completed"])
            cur["onboarding_done"] = done_val
            cur["wizard_completed"] = done_val

        if "preferred_distill_mode" in patch:
            pm = str(patch["preferred_distill_mode"]).strip()
            if pm not in VALID_PREFERRED_DISTILL_MODES:
                raise ValueError(f"不支持的偏好蒸馏方式：{pm}")
            cur["preferred_distill_mode"] = pm

        self._save_raw(cur)
        self._data = cur
        return self.get_public()

    def list_domains(self, *, include_hidden: bool = True) -> list[dict[str, Any]]:
        items = [copy.deepcopy(d) for d in self._data.get("domains", [])]
        if include_hidden:
            return items
        return [d for d in items if not d.get("hidden")]

    def get_domain(self, slug_or_label: str) -> dict[str, Any] | None:
        key = (slug_or_label or "").strip()
        for item in self._data.get("domains", []):
            if item.get("slug") == key or item.get("label") == key or item.get("label_en") == key:
                return copy.deepcopy(item)
        return None

    def add_domain(self, *, slug: str, label: str, lens_id: str, label_en: str = "") -> dict[str, Any]:
        with self._lock:
            return self._add_domain_locked(slug=slug, label=label, lens_id=lens_id, label_en=label_en)

    def _add_domain_locked(self, *, slug: str, label: str, lens_id: str, label_en: str = "") -> dict[str, Any]:
        safe_label = validate_safe_slug(label, field_name="专题显示名")
        raw_slug = (slug or "").strip()
        if not raw_slug:
            auto_slug = re.sub(r'[<>:"/\\|?*\x00-\x1f\s]+', "_", safe_label).strip("._ ")
            raw_slug = auto_slug[:48] or safe_label
        safe_slug = validate_safe_slug(raw_slug, field_name="专题目录名")
        existing = self._data.get("domains", [])
        for d in existing:
            if d.get("slug") == safe_slug or d.get("label") == safe_label:
                raise ValueError(f"专题已存在：{safe_label}（{safe_slug}）")

        safe_label_en = _validate_display_label(label_en, field_name="专题英文名") if (label_en or "").strip() else safe_label
        entry: dict[str, Any] = {
            "slug": safe_slug,
            "label": safe_label,
            "label_en": safe_label_en,
            "lens_id": (lens_id or "general_inbox").strip(),
            "is_builtin": False,
            "custom_label": True,
            "custom_label_zh": True,
            "custom_label_en": bool((label_en or "").strip()),
            "hidden": False,
        }
        cur = copy.deepcopy(self._data)
        cur.setdefault("domains", []).append(entry)
        self._save_raw(cur)
        self._data = cur

        # Ensure domain library folders exist
        domain_dir = self.get_corpus_library_dir() / safe_slug
        for sub in ("_summary", "_singles/raw", "_singles/distilled"):
            (domain_dir / sub).mkdir(parents=True, exist_ok=True)
        return copy.deepcopy(entry)

    def update_domain(
        self,
        slug: str,
        *,
        label: str | None = None,
        label_en: str | None = None,
        hidden: bool | None = None,
    ) -> dict[str, Any]:
        """Update topic display metadata (rename / hide) without altering slug or filesystem paths."""
        with self._lock:
            return self._update_domain_locked(slug, label=label, label_en=label_en, hidden=hidden)

    def _update_domain_locked(
        self,
        slug: str,
        *,
        label: str | None = None,
        label_en: str | None = None,
        hidden: bool | None = None,
    ) -> dict[str, Any]:
        safe_slug = validate_safe_slug(slug, field_name="专题标识")
        cur = copy.deepcopy(self._data)
        domains: list[dict[str, Any]] = cur.get("domains", [])
        target_idx = next((i for i, d in enumerate(domains) if d.get("slug") == safe_slug), -1)
        if target_idx < 0:
            raise KeyError(f"未找到专题：{safe_slug}")

        entry = domains[target_idx]
        entry.setdefault("custom_label_zh", False)
        entry.setdefault("custom_label_en", False)
        if label is not None:
            new_label = _validate_display_label(label, field_name="专题显示名")
            for i, d in enumerate(domains):
                if i != target_idx and str(d.get("label") or "") == new_label:
                    raise ValueError(f"专题名称已存在：{new_label}")
            entry["label"] = new_label
            entry["custom_label_zh"] = True
            if label_en is None and not bool(entry.get("is_builtin")) and not bool(entry.get("custom_label_en")):
                entry["label_en"] = new_label
            entry["custom_label"] = bool(entry.get("custom_label_zh") or entry.get("custom_label_en"))

        if label_en is not None:
            new_label_en = _validate_display_label(label_en, field_name="专题英文名")
            entry["label_en"] = new_label_en
            entry["custom_label_en"] = True
            entry["custom_label"] = bool(entry.get("custom_label_zh") or entry.get("custom_label_en"))

        if hidden is not None:
            want_hidden = bool(hidden)
            if want_hidden:
                remaining_visible = sum(
                    1 for i, d in enumerate(domains) if i != target_idx and not bool(d.get("hidden"))
                )
                if remaining_visible == 0:
                    raise ValueError("至少需要保留一个可见专题，不能隐藏最后一个可见专题。")
            entry["hidden"] = want_hidden

        self._save_raw(cur)
        self._data = cur
        return copy.deepcopy(entry)

    def reorder_domains(self, order: list[str]) -> list[dict[str, Any]]:
        """Persist custom topic order matching the exact set of existing domain slugs."""
        if not isinstance(order, list) or not order:
            raise ValueError("专题排序列表不能为空。")
        with self._lock:
            cur = copy.deepcopy(self._data)
            domains: list[dict[str, Any]] = cur.get("domains", [])
            by_slug = {str(d["slug"]): d for d in domains}
            cleaned = [str(s or "").strip() for s in order]
            if len(cleaned) != len(set(cleaned)):
                raise ValueError("专题排序列表包含重复项。")
            if set(cleaned) != set(by_slug.keys()):
                raise ValueError("专题排序列表必须与当前全部专题一一对应。")
            cur["domains"] = [by_slug[s] for s in cleaned]
            self._save_raw(cur)
            self._data = cur
            return self.list_domains()

    def remove_domain_entry(self, slug: str, *, hide_if_builtin: bool = True) -> dict[str, Any]:
        """Remove custom topic from config (or hide built-in topic) while keeping >= 1 visible topic."""
        safe_slug = validate_safe_slug(slug, field_name="专题标识")
        with self._lock:
            cur = copy.deepcopy(self._data)
            domains: list[dict[str, Any]] = cur.get("domains", [])
            target_idx = next((i for i, d in enumerate(domains) if d.get("slug") == safe_slug), -1)
            if target_idx < 0:
                raise KeyError(f"未找到专题：{safe_slug}")

            entry = domains[target_idx]
            entry.setdefault("custom_label_zh", False)
            entry.setdefault("custom_label_en", False)
            remaining_visible = sum(
                1 for i, d in enumerate(domains) if i != target_idx and not bool(d.get("hidden"))
            )
            if remaining_visible == 0:
                raise ValueError("至少需要保留一个可见专题，不能移除或隐藏最后一个可见专题。")

            was_hidden_instead = False
            if bool(entry.get("is_builtin")) and hide_if_builtin:
                entry["hidden"] = True
                was_hidden_instead = True
            else:
                domains.pop(target_idx)
                if bool(entry.get("is_builtin")):
                    removed = set(cur.get("removed_builtin_domains") or [])
                    removed.add(safe_slug)
                    cur["removed_builtin_domains"] = sorted(removed)

            self._save_raw(cur)
            self._data = cur
            return {"hidden": was_hidden_instead, "domains": self.list_domains()}

    def restore_domain_entry(
        self,
        entry: dict[str, Any],
        *,
        index: int | None = None,
        was_removed_builtin: bool = False,
    ) -> None:
        """Restore ONLY the specified topic entry without overwriting unrelated concurrent topic edits (H02)."""
        slug = str(entry.get("slug") or "").strip()
        if not slug:
            return
        with self._lock:
            cur = copy.deepcopy(self._data)
            domains: list[dict[str, Any]] = cur.setdefault("domains", [])
            existing_idx = next((i for i, d in enumerate(domains) if d.get("slug") == slug), -1)
            if existing_idx >= 0:
                domains[existing_idx]["hidden"] = bool(entry.get("hidden", False))
            else:
                insert_at = len(domains) if index is None else max(0, min(len(domains), int(index)))
                domains.insert(insert_at, copy.deepcopy(entry))
            if was_removed_builtin:
                removed = {str(s) for s in (cur.get("removed_builtin_domains") or []) if s}
                removed.discard(slug)
                cur["removed_builtin_domains"] = sorted(removed)
            self._save_raw(cur)
            self._data = cur
