"""OpenAI-compatible LLM & VLM provider with cost estimation, hard budget guard, and dedicated proxy."""

from __future__ import annotations

import base64
from functools import lru_cache
import io
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from corpus_factory.adapters.base import observe_http


class CostLimitExceededError(RuntimeError):
    """Fail-Loud error raised when estimated or actual LLM cost exceeds max_cost_per_run_usd."""

    def __init__(self, message: str, *, actual_cost_usd: float = 0.0, incurred: bool = False) -> None:
        super().__init__(message)
        self.actual_cost_usd = float(actual_cost_usd)
        self.incurred = bool(incurred)


class VisualModelRequiredError(RuntimeError):
    """Fail-Loud error raised when visual_only content is sent for distillation without a configured VLM."""


class OutputTruncatedError(RuntimeError):
    """Fail-Loud error raised when LLM output is truncated (length/content_filter/unclosed fence)."""

    def __init__(
        self,
        message: str,
        *,
        finish_reason: str = "length",
        actual_cost_usd: float = 0.0,
        incurred: bool = False,
    ) -> None:
        super().__init__(message)
        self.finish_reason = str(finish_reason or "length")
        self.actual_cost_usd = float(actual_cost_usd)
        self.incurred = bool(incurred)


def _has_unclosed_code_fence(text: str) -> bool:
    """Return True if a Markdown fenced code block (``` or ~~~) remains unclosed at EOF."""
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in (text or "").replace("\r\n", "\n").splitlines():
        st = line.lstrip()
        if not in_fence:
            if st.startswith("```") or st.startswith("~~~"):
                ch = st[0]
                n = len(st) - len(st.lstrip(ch))
                if n >= 3:
                    in_fence = True
                    fence_char = ch
                    fence_len = n
        else:
            if st.startswith(fence_char * fence_len):
                tail = st.lstrip(fence_char).strip()
                if not tail:
                    in_fence = False
                    fence_char = ""
                    fence_len = 0
    return in_fence


@dataclass(frozen=True)
class CostEstimate:
    input_tokens: int
    output_tokens: int
    image_sheet_count: int
    estimated_cost_usd: float
    max_cost_usd: float
    exceeds_limit: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "image_sheet_count": self.image_sheet_count,
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
            "max_cost_usd": round(self.max_cost_usd, 6),
            "exceeds_limit": self.exceeds_limit,
        }


@dataclass(frozen=True)
class LLMResponse:
    content: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    model: str
    used_vision: bool = False
    finish_reason: str = ""


class OpenAICompatibleProvider:
    """OpenAI-compatible provider supporting independent LLM proxy and optional VLM endpoint."""

    def __init__(self, config_dict: dict[str, Any]) -> None:
        self.llm_cfg = dict(config_dict.get("llm") or {})
        self.vlm_cfg = dict(config_dict.get("vlm") or {})
        self.proxy_url = str((config_dict.get("network") or {}).get("llm_proxy") or "").strip()

    @property
    def has_text_llm(self) -> bool:
        return bool(str(self.llm_cfg.get("base_url") or "").strip() and str(self.llm_cfg.get("model") or "").strip())

    def supports_vision(self) -> bool:
        return bool(
            self.vlm_cfg.get("enabled")
            and str(self.vlm_cfg.get("base_url") or "").strip()
            and str(self.vlm_cfg.get("model") or "").strip()
        )

    @property
    def max_cost_usd(self) -> float:
        raw = self.llm_cfg.get("max_cost_per_run_usd")
        if raw is None or raw == "":
            return 1.0
        return float(raw)

    def _build_client(self) -> httpx.Client:
        kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=15.0),
            "trust_env": False,
        }
        if self.proxy_url:
            kwargs["proxy"] = self.proxy_url
        return httpx.Client(**kwargs)

    @staticmethod
    def _normalize_endpoint(base_url: str) -> str:
        url = (base_url or "").strip().rstrip("/")
        if url.endswith("/chat/completions"):
            return url
        if url.endswith("/v1"):
            return f"{url}/chat/completions"
        return f"{url}/v1/chat/completions"

    def estimate_tokens_and_cost(
        self,
        *,
        text_chars: int,
        image_sheet_count: int = 0,
        output_tokens: int = 800,
    ) -> CostEstimate:
        # Rough bilingual token heuristic: ~1 token per 1.8 chars + ~765 tokens per 2x2 contact sheet
        in_toks = int(max(0, text_chars) / 1.8) + max(0, image_sheet_count) * 765 + 200
        out_toks = max(100, int(output_tokens))

        if image_sheet_count > 0 and self.supports_vision():
            in_price = float(self.vlm_cfg.get("input_price_per_1m") or 1.0)
            out_price = float(self.vlm_cfg.get("output_price_per_1m") or 3.0)
        else:
            in_price = float(self.llm_cfg.get("input_price_per_1m") or 0.5)
            out_price = float(self.llm_cfg.get("output_price_per_1m") or 1.5)

        est_cost = (in_toks / 1_000_000.0) * in_price + (out_toks / 1_000_000.0) * out_price
        return CostEstimate(
            input_tokens=in_toks,
            output_tokens=out_toks,
            image_sheet_count=image_sheet_count,
            estimated_cost_usd=est_cost,
            max_cost_usd=self.max_cost_usd,
            exceeds_limit=est_cost > self.max_cost_usd,
        )

    def _call_endpoint(
        self,
        *,
        cfg: dict[str, Any],
        messages: list[dict[str, Any]],
        max_tokens: int,
        used_vision: bool,
        image_sheet_count: int = 0,
        accumulated_cost_usd: float = 0.0,
        cancel_event=None,
    ) -> LLMResponse:
        # Enforce budget breaker inside the provider call itself using actual max_tokens & ALL text parts (H09)
        est_text_chars = 0
        for m in messages:
            content_val = m.get("content")
            if isinstance(content_val, str):
                est_text_chars += len(content_val)
            elif isinstance(content_val, list):
                for part in content_val:
                    if isinstance(part, dict) and part.get("type") == "text":
                        est_text_chars += len(str(part.get("text") or ""))
        est = self.estimate_tokens_and_cost(
            text_chars=est_text_chars,
            image_sheet_count=image_sheet_count,
            output_tokens=max_tokens,
        )
        if accumulated_cost_usd + est.estimated_cost_usd > self.max_cost_usd:
            raise CostLimitExceededError(
                f"累计预估费用 ${accumulated_cost_usd + est.estimated_cost_usd:.6f} 超出硬上限 ${self.max_cost_usd:.6f}，已熔断。"
            )

        endpoint = self._normalize_endpoint(str(cfg.get("base_url") or ""))
        model = str(cfg.get("model") or "").strip()
        api_key = str(cfg.get("api_key") or "").strip()
        if not endpoint or not model:
            raise ValueError("尚未配置模型 base_url 或 model。")

        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        payload = {
            "model": model,
            "messages": messages,
            "max_tokens": int(max_tokens),
            "temperature": 0.2,
        }
        with self._build_client() as client, observe_http(client, cancel_event):
            resp = client.post(endpoint, headers=headers, json=payload)
            if resp.status_code == 429:
                raise RuntimeError("HTTP 429: 上游模型触发限流（已保留断点，可稍后重跑续传）。")
            if resp.status_code >= 400:
                raise RuntimeError(f"模型接口返回异常 HTTP {resp.status_code}：{resp.text[:300]}")
            data = resp.json()

        # H-R2-10: Parse, validate, and account usage/cost BEFORE inspecting choices/content!
        if "usage" in data and data["usage"] is not None and not isinstance(data["usage"], dict):
            raise RuntimeError(f"Fail-Loud：模型响应 usage 格式非法（actual={type(data['usage']).__name__}）。")
        usage = data.get("usage")
        cost = 0.0
        p_tok = 0
        c_tok = 0
        if isinstance(usage, dict):
            p_raw = usage.get("prompt_tokens")
            c_raw = usage.get("completion_tokens")
            if not (isinstance(p_raw, int) and not isinstance(p_raw, bool) and p_raw >= 0):
                raise RuntimeError(f"Fail-Loud：模型响应 prompt_tokens 必须为非负整数（actual={p_raw!r}）。")
            if not (isinstance(c_raw, int) and not isinstance(c_raw, bool) and c_raw >= 0):
                raise RuntimeError(f"Fail-Loud：模型响应 completion_tokens 必须为非负整数（actual={c_raw!r}）。")
            p_tok = p_raw
            c_tok = c_raw
            in_price = float(cfg.get("input_price_per_1m") or 0.5)
            out_price = float(cfg.get("output_price_per_1m") or 1.5)
            cost = (p_tok / 1_000_000.0) * in_price + (c_tok / 1_000_000.0) * out_price
            if accumulated_cost_usd + cost > self.max_cost_usd:
                raise CostLimitExceededError(
                    f"实际累计费用 ${accumulated_cost_usd + cost:.6f} 超出硬上限 ${self.max_cost_usd:.6f}，已熔断停止后续批次。",
                    actual_cost_usd=cost,
                    incurred=True,
                )

        def _raise_billed(msg: str) -> None:
            err = RuntimeError(msg)
            if isinstance(usage, dict) and cost > 0:
                err.actual_cost_usd = cost  # type: ignore[attr-defined]
                err.incurred = True  # type: ignore[attr-defined]
            raise err

        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            _raise_billed("模型接口返回空 choices。")
        first_choice = choices[0]
        if not isinstance(first_choice, dict):
            _raise_billed("模型接口返回非法 choices[0] 结构。")
        message_obj = first_choice.get("message")
        if message_obj is None:
            message_obj = {}
        if not isinstance(message_obj, dict):
            _raise_billed("模型接口返回非法 message 结构。")
        raw_content = message_obj.get("content")
        if isinstance(raw_content, str):
            content = raw_content.strip()
        elif isinstance(raw_content, list):
            parts_txt = [
                str(p.get("text") or "").strip()
                for p in raw_content
                if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
            ]
            content = "\n".join(t for t in parts_txt if t).strip()
        else:
            content = ""
        finish_reason = str(first_choice.get("finish_reason") or "").strip().lower()
        billed_flag = bool(isinstance(usage, dict) and cost > 0)
        if finish_reason in ("length", "max_tokens"):
            raise OutputTruncatedError(
                "模型输出超长被截断，请调小每批处理条数或更换长上下文模型后继续（已消耗费用已记录，未写入结果且未推进水位线）。",
                finish_reason=finish_reason,
                actual_cost_usd=cost,
                incurred=billed_flag,
            )
        if finish_reason == "content_filter":
            raise OutputTruncatedError(
                "模型输出触发安全过滤截断（content_filter），未写入结果且未推进水位线。",
                finish_reason=finish_reason,
                actual_cost_usd=cost,
                incurred=billed_flag,
            )
        if not content:
            _raise_billed("Fail-Loud：模型返回空正文，已中断写入与水位线推进（已发生费用将保留记账）。")
        if not isinstance(usage, dict):
            raise RuntimeError("Fail-Loud：模型响应缺少 usage 计费字段，已暂停后续扣费批次防止失控。")
        # Note: omitted finish_reason ("") with non-empty, structurally complete content is accepted
        # for compatibility with OpenAI-compatible gateways that omit finish_reason on normal stop.
        if _has_unclosed_code_fence(content):
            raise OutputTruncatedError(
                "模型输出超长被截断（存在未闭合代码块），请调小每批处理条数或更换长上下文模型后继续（已消耗费用已记录，未写入结果且未推进水位线）。",
                finish_reason="unclosed_fence",
                actual_cost_usd=cost,
                incurred=billed_flag,
            )
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("蒸馏已取消")
        return LLMResponse(
            content=content,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            cost_usd=cost,
            model=model,
            used_vision=used_vision,
            finish_reason=finish_reason,
        )

    def chat_text(
        self,
        prompt: str,
        *,
        system_prompt: str = "",
        max_tokens: int = 4096,
        accumulated_cost_usd: float = 0.0,
        cancel_event=None,
    ) -> LLMResponse:
        if not self.has_text_llm:
            raise ValueError("尚未配置主文本模型（base_url / model）。")
        messages: list[dict[str, Any]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        return self._call_endpoint(
            cfg=self.llm_cfg,
            messages=messages,
            max_tokens=max_tokens,
            used_vision=False,
            accumulated_cost_usd=accumulated_cost_usd,
            cancel_event=cancel_event,
        )

    @staticmethod
    def _normalize_origin_prefix(base_url: str) -> str:
        raw = (base_url or "").strip().rstrip("/")
        if not raw:
            return ""
        if raw.endswith("/chat/completions"):
            raw = raw[: -len("/chat/completions")].rstrip("/")
        if raw.endswith("/v1"):
            raw = raw[: -len("/v1")].rstrip("/")
        parsed = urlparse(raw)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path.rstrip('/')}"
        return raw.lower()

    @staticmethod
    @lru_cache(maxsize=1)
    def _make_probe_jpeg_b64() -> str:
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (4, 4), (255, 255, 255)).save(buf, format="JPEG", quality=85)
        return base64.b64encode(buf.getvalue()).decode("ascii")

    def _resolve_cfg_for_target(
        self,
        target: str,
        *,
        base_url: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
        allow_cross_host_key_reuse: bool = False,
    ) -> dict[str, Any]:
        """Unified credential resolution shared by live calls and test_connection (H05)."""
        eff_target = (target or "llm").strip().lower()
        if eff_target not in ("llm", "vlm"):
            raise ValueError(f"不支持的模型目标：{eff_target}")
        base_cfg = dict(self.vlm_cfg if eff_target == "vlm" else self.llm_cfg)
        if base_url is not None:
            base_cfg["base_url"] = base_url.strip()
        if model is not None:
            base_cfg["model"] = model.strip()
        if api_key is not None:
            base_cfg["api_key"] = api_key.strip()
        eff_key = str(base_cfg.get("api_key") or "").strip()
        if eff_target == "vlm" and not eff_key:
            llm_key = str(self.llm_cfg.get("api_key") or "").strip()
            vlm_origin = self._normalize_origin_prefix(str(base_cfg.get("base_url") or ""))
            llm_origin = self._normalize_origin_prefix(str(self.llm_cfg.get("base_url") or ""))
            if llm_key and (allow_cross_host_key_reuse or (vlm_origin and llm_origin and vlm_origin == llm_origin)):
                base_cfg["api_key"] = llm_key
        return base_cfg

    @staticmethod
    def _extract_choice_text(data: Any) -> tuple[bool, str]:
        if not isinstance(data, dict):
            return False, ""
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            return False, ""
        first_choice = choices[0]
        if not isinstance(first_choice, dict):
            return False, ""
        message_obj = first_choice.get("message")
        if not isinstance(message_obj, dict):
            return False, ""
        raw_content = message_obj.get("content")
        if isinstance(raw_content, str):
            text = raw_content.strip()
        elif isinstance(raw_content, list):
            parts_txt = [
                str(p.get("text") or "").strip()
                for p in raw_content
                if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
            ]
            text = "\n".join(t for t in parts_txt if t).strip()
        else:
            text = ""
        return bool(text), text

    def chat_vision(
        self,
        prompt: str,
        image_paths: list[Path],
        *,
        max_tokens: int = 4096,
        accumulated_cost_usd: float = 0.0,
        cancel_event=None,
    ) -> LLMResponse:
        if not self.supports_vision():
            raise VisualModelRequiredError(
                "未配置视觉模型（VLM），拒绝纯文本模型对纯画面内容进行猜测。"
                "请前往「系统设置」启用并配置 VLM，或打开本地原片目录人工核验。"
            )
        content_parts: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for img_path in image_paths:
            b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
            content_parts.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                }
            )
        messages = [{"role": "user", "content": content_parts}]
        resolved_vlm_cfg = self._resolve_cfg_for_target("vlm")
        return self._call_endpoint(
            cfg=resolved_vlm_cfg,
            messages=messages,
            max_tokens=max_tokens,
            used_vision=True,
            image_sheet_count=len(image_paths),
            accumulated_cost_usd=accumulated_cost_usd,
            cancel_event=cancel_event,
        )

    def test_connection(
        self,
        *,
        target: str = "llm",
        base_url: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
        proxy_url: str | None = None,
        allow_cross_host_key_reuse: bool = False,
    ) -> dict[str, Any]:
        """Run a minimal-token live probe (multimodal 4x4 JPEG probe for VLM) with strict validation."""
        eff_target = (target or "llm").strip().lower()
        if eff_target not in ("llm", "vlm"):
            raise ValueError(f"不支持的模型测试目标：{eff_target}")
        resolved_cfg = self._resolve_cfg_for_target(
            eff_target,
            base_url=base_url,
            model=model,
            api_key=api_key,
            allow_cross_host_key_reuse=allow_cross_host_key_reuse,
        )
        eff_base = str(resolved_cfg.get("base_url") or "").strip()
        eff_model = str(resolved_cfg.get("model") or "").strip()
        eff_key = str(resolved_cfg.get("api_key") or "").strip()
        eff_proxy = (proxy_url if proxy_url is not None else self.proxy_url).strip()

        if not eff_base or not eff_model:
            return {
                "ok": False,
                "target": eff_target,
                "code": "MISSING_CONFIG",
                "latency_ms": 0,
                "model": eff_model,
                "vision_tested": eff_target == "vlm",
                "message": "请先填写接口地址（Base URL）和模型名称。",
            }

        endpoint = self._normalize_endpoint(eff_base)
        headers = {"Content-Type": "application/json"}
        if eff_key:
            headers["Authorization"] = f"Bearer {eff_key}"

        if eff_target == "vlm":
            # Minimal valid 4x4 white RGB JPEG generated dynamically via Pillow (privacy-free probe)
            tiny_jpeg_b64 = self._make_probe_jpeg_b64()
            messages: list[dict[str, Any]] = [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Reply OK."},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{tiny_jpeg_b64}"}},
                    ],
                }
            ]
        else:
            messages = [{"role": "user", "content": "Reply OK."}]

        payload = {
            "model": eff_model,
            "messages": messages,
            "max_tokens": 8,
            "temperature": 0,
        }
        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(connect=10.0, read=25.0, write=10.0, pool=10.0),
            "trust_env": False,
        }
        if eff_proxy:
            client_kwargs["proxy"] = eff_proxy

        started = time.perf_counter()
        try:
            with httpx.Client(**client_kwargs) as client:
                resp = client.post(endpoint, headers=headers, json=payload)
            latency_ms = int(round((time.perf_counter() - started) * 1000))
        except httpx.TimeoutException:
            latency_ms = int(round((time.perf_counter() - started) * 1000))
            return {
                "ok": False,
                "target": eff_target,
                "code": "TIMEOUT",
                "latency_ms": latency_ms,
                "model": eff_model,
                "message": "连接超时，请检查外网 AI 接口代理配置或网络状态。",
            }
        except (httpx.ProxyError, httpx.ConnectError):
            latency_ms = int(round((time.perf_counter() - started) * 1000))
            return {
                "ok": False,
                "target": eff_target,
                "code": "CONNECT_ERROR",
                "latency_ms": latency_ms,
                "model": eff_model,
                "message": "无法连接到接口或代理服务器，请确认代理已启动且地址正确。",
            }
        except httpx.HTTPError:
            latency_ms = int(round((time.perf_counter() - started) * 1000))
            return {
                "ok": False,
                "target": eff_target,
                "code": "CONNECT_ERROR",
                "latency_ms": latency_ms,
                "model": eff_model,
                "message": "网络请求异常，请核对接口地址与代理协议。",
            }

        if resp.status_code in (401, 403):
            return {
                "ok": False,
                "target": eff_target,
                "code": "AUTH_FAILED",
                "status_code": resp.status_code,
                "latency_ms": latency_ms,
                "model": eff_model,
                "message": f"API Key 无效或无权限 (HTTP {resp.status_code})，请核对密钥及账号余额。",
            }
        if resp.status_code == 404:
            return {
                "ok": False,
                "target": eff_target,
                "code": "NOT_FOUND",
                "status_code": 404,
                "latency_ms": latency_ms,
                "model": eff_model,
                "message": "接口地址或模型名称不存在 (HTTP 404)，请核对 Base URL（通常以 /v1 结尾）与模型名。",
            }
        if resp.status_code == 429:
            return {
                "ok": False,
                "target": eff_target,
                "code": "RATE_LIMIT",
                "status_code": 429,
                "latency_ms": latency_ms,
                "model": eff_model,
                "message": "接口已连通但触发限流或配额不足 (HTTP 429)，请检查服务商配额。",
            }
        if resp.status_code >= 400:
            return {
                "ok": False,
                "target": eff_target,
                "code": "HTTP_ERROR",
                "status_code": resp.status_code,
                "latency_ms": latency_ms,
                "model": eff_model,
                "message": f"模型接口返回错误 (HTTP {resp.status_code})。",
            }

        try:
            data = resp.json()
        except Exception:
            return {
                "ok": False,
                "target": eff_target,
                "code": "INVALID_RESPONSE",
                "status_code": resp.status_code,
                "latency_ms": latency_ms,
                "model": eff_model,
                "message": "接口返回的不是有效 JSON，请核对 Base URL 是否指向 OpenAI 兼容接口。",
            }
        ok_content, _txt = self._extract_choice_text(data)
        if not ok_content:
            return {
                "ok": False,
                "target": eff_target,
                "code": "INVALID_RESPONSE",
                "status_code": resp.status_code,
                "latency_ms": latency_ms,
                "model": eff_model,
                "vision_tested": eff_target == "vlm",
                "message": "接口响应结构非法或正文为空（choices[0].message.content），请核对模型名与接口协议。",
            }
        usage = data.get("usage")
        if not isinstance(usage, dict):
            return {
                "ok": False,
                "target": eff_target,
                "code": "INVALID_RESPONSE",
                "status_code": resp.status_code,
                "latency_ms": latency_ms,
                "model": eff_model,
                "vision_tested": eff_target == "vlm",
                "message": "接口响应缺少有效的 usage 计费字段，请核对接口协议兼容性。",
            }
        p_raw = usage.get("prompt_tokens")
        c_raw = usage.get("completion_tokens")
        if not (
            isinstance(p_raw, int)
            and not isinstance(p_raw, bool)
            and p_raw >= 0
            and isinstance(c_raw, int)
            and not isinstance(c_raw, bool)
            and c_raw >= 0
        ):
            return {
                "ok": False,
                "target": eff_target,
                "code": "INVALID_RESPONSE",
                "status_code": resp.status_code,
                "latency_ms": latency_ms,
                "model": eff_model,
                "vision_tested": eff_target == "vlm",
                "message": "接口响应 usage 中的 token 计数必须为非负整数。",
            }
        return {
            "ok": True,
            "target": eff_target,
            "code": "OK",
            "status_code": resp.status_code,
            "latency_ms": latency_ms,
            "model": eff_model,
            "vision_tested": eff_target == "vlm",
            "message": f"连接正常 ({latency_ms}ms)",
        }
