"""Douyin profile scroll engine & process-local browser profile mutex lock."""

from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

_SCROLL_TARGET_ATTR = "data-cf-scroll-target"

OWNER_LABELS = {
    "login": "扫码登录 / 人工验证",
    "harvest": "整号 / 单条采集",
}


class ProfileLockBusyError(RuntimeError):
    """Raised when login/verification and harvesting contend for the same isolated profile directory."""

    def __init__(self, current_owner: str, requested_owner: str) -> None:
        self.current_owner = current_owner
        self.requested_owner = requested_owner
        cur_label = OWNER_LABELS.get(current_owner, current_owner)
        req_label = OWNER_LABELS.get(requested_owner, requested_owner)
        super().__init__(
            f"浏览器隔离配置目录当前正被【{cur_label}】占用，无法同时启动【{req_label}】。"
            "请先关闭现有验证窗口或等待当前任务结束。"
        )


class BrowserProfileLock:
    """Non-blocking exclusive lock guarding user_data/.local_profile/douyin."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._owner: str | None = None
        self._acquired_at: str | None = None

    def acquire(self, owner: str) -> None:
        if not owner:
            raise ValueError("Lock owner must be non-empty.")
        with self._guard:
            if self._owner is not None:
                raise ProfileLockBusyError(self._owner, owner)
            self._owner = owner
            self._acquired_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

    def release(self, owner: str | None = None) -> None:
        with self._guard:
            if self._owner is None:
                return
            if owner is not None and self._owner != owner:
                raise RuntimeError(
                    f"锁释放不匹配：当前持有者为 {self._owner}，请求释放者为 {owner}。"
                )
            self._owner = None
            self._acquired_at = None

    def status(self) -> dict[str, Any]:
        with self._guard:
            return {
                "locked": self._owner is not None,
                "owner": self._owner,
                "owner_label": OWNER_LABELS.get(self._owner, "") if self._owner else "",
                "acquired_at": self._acquired_at,
            }


_DETECT_CONTAINER_JS = r"""
() => {
  const TARGET_ATTR = 'data-cf-scroll-target';
  const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
  const vh = window.innerHeight || document.documentElement.clientHeight || 860;
  const isScrollableOverflow = (ov) => ov === 'auto' || ov === 'scroll' || ov === 'overlay';

  const countWorkCards = (root) => {
    try {
      const links = root.querySelectorAll(
        'a[href*="/video/"], a[href*="/note/"], [data-e2e="user-post-list"] li, [data-e2e="scroll-list"] li, [data-work-card="1"]'
      );
      return links ? links.length : 0;
    } catch (_) {
      return 0;
    }
  };

  const clampRect = (rect) => {
    const left = Math.max(0, Math.min(vw, rect.left));
    const top = Math.max(0, Math.min(vh, rect.top));
    const right = Math.max(left, Math.min(vw, rect.right));
    const bottom = Math.max(top, Math.min(vh, rect.bottom));
    return { left, top, right, bottom, width: right - left, height: bottom - top };
  };

  const pickSafePoint = (el, r, isDocRoot) => {
    const xOffsets = [
      Math.min(44, Math.max(24, r.width * 0.038)),
      Math.min(72, Math.max(32, r.width * 0.065)),
      r.width * 0.14,
    ];
    const yRatios = [0.55, 0.68, 0.42, 0.78];
    const minSafeY = Math.min(r.bottom - 24, Math.max(r.top + 110, r.top + r.height * 0.25));
    for (const yr of yRatios) {
      const y = Math.round(Math.max(minSafeY, Math.min(r.bottom - 24, r.top + r.height * yr)));
      for (const xo of xOffsets) {
        const x = Math.round(Math.max(r.left + 20, Math.min(r.right - 22, r.right - xo)));
        const stack = document.elementsFromPoint(x, y) || [];
        if (isDocRoot) {
          const topEl = stack[0];
          if (!topEl) return { x, y };
          const st = window.getComputedStyle(topEl);
          if (st.position !== 'fixed' && st.position !== 'sticky') {
            return { x, y };
          }
        } else if (stack.includes(el)) {
          const topEl = stack[0];
          const insideCardVideo = topEl && topEl.tagName === 'VIDEO';
          const topPos = topEl ? window.getComputedStyle(topEl).position : '';
          const blockedBySticky = topEl && topEl !== el && (topPos === 'fixed' || topPos === 'sticky');
          if (!insideCardVideo && !blockedBySticky) {
            return { x, y };
          }
        }
      }
    }
    return {
      x: Math.round(Math.max(r.left + 20, r.right - Math.min(32, Math.max(16, r.width * 0.04)))),
      y: Math.round(Math.max(r.top + 40, Math.min(r.bottom - 24, r.top + r.height * 0.62))),
    };
  };

  document.querySelectorAll(`[${TARGET_ATTR}="1"]`).forEach((n) => n.removeAttribute(TARGET_ATTR));

  const docScrollEl = document.scrollingElement || document.documentElement || document.body;
  const candidates = [];
  const all = document.querySelectorAll('div, main, section, ul, article');
  for (const el of all) {
    if (el === docScrollEl || el === document.documentElement || el === document.body) continue;
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden') continue;
    if (!isScrollableOverflow(style.overflowY)) continue;

    const scrollHeight = el.scrollHeight || 0;
    const clientHeight = el.clientHeight || 0;
    if (scrollHeight <= clientHeight + 50) continue;

    const rawRect = el.getBoundingClientRect();
    const r = clampRect(rawRect);
    if (r.width < 280 || r.height < 220) continue;

    const cards = countWorkCards(el);
    const area = r.width * r.height;
    const scrollRange = scrollHeight - clientHeight;
    let score = area * 0.001 + Math.min(scrollRange, 8000) * 0.05;
    if (cards > 0) score += 10000 + Math.min(cards, 80) * 80;

    const idAndCls = `${el.id || ''} ${typeof el.className === 'string' ? el.className : ''}`.toLowerCase();
    if (idAndCls.includes('douyin-right-container') || idAndCls.includes('post') || idAndCls.includes('feed') || idAndCls.includes('main')) {
      score += 2000;
    }
    if (el.querySelector('[data-e2e="user-post-list"], [data-e2e="scroll-list"]')) {
      score += 6000;
    }
    if (r.left < 40 && r.width < 340) {
      score -= 8000;
    }
    candidates.push({ el, r, cards, score, scrollHeight, clientHeight });
  }

  if (candidates.length > 0) {
    candidates.sort((a, b) => b.score - a.score);
    const best = candidates[0];
    best.el.setAttribute(TARGET_ATTR, '1');
    const pt = pickSafePoint(best.el, best.r, false);
    return {
      found: true,
      is_document_root: false,
      tag: best.el.tagName.toLowerCase(),
      elem_id: best.el.id || '',
      class_hint: typeof best.el.className === 'string' ? best.el.className.slice(0, 80) : '',
      rect: best.r,
      safe_x: pt.x,
      safe_y: pt.y,
      scroll_top: best.el.scrollTop || 0,
      scroll_height: best.scrollHeight,
      client_height: best.clientHeight,
      card_count: best.cards,
    };
  }

  const rootRect = { left: 0, top: 0, right: vw, bottom: vh, width: vw, height: vh };
  const rootScrollHeight = docScrollEl ? (docScrollEl.scrollHeight || 0) : 0;
  const rootClientHeight = window.innerHeight || (docScrollEl ? docScrollEl.clientHeight : vh);
  const pt = pickSafePoint(docScrollEl, rootRect, true);
  return {
    found: rootScrollHeight > rootClientHeight + 50,
    is_document_root: true,
    tag: docScrollEl ? docScrollEl.tagName.toLowerCase() : 'html',
    elem_id: docScrollEl ? (docScrollEl.id || '') : '',
    class_hint: 'document.scrollingElement',
    rect: rootRect,
    safe_x: pt.x,
    safe_y: pt.y,
    scroll_top: docScrollEl ? (docScrollEl.scrollTop || window.scrollY || 0) : 0,
    scroll_height: rootScrollHeight,
    client_height: rootClientHeight,
    card_count: countWorkCards(document),
  };
}
"""

_READ_METRICS_JS = r"""
(isDocRoot) => {
  const TARGET_ATTR = 'data-cf-scroll-target';
  const el = isDocRoot
    ? (document.scrollingElement || document.documentElement || document.body)
    : document.querySelector(`[${TARGET_ATTR}="1"]`);
  if (!el) return { valid: false, scroll_top: 0, scroll_height: 0, client_height: 0 };
  const scrollTop = isDocRoot ? (el.scrollTop || window.scrollY || 0) : (el.scrollTop || 0);
  const clientHeight = isDocRoot ? (window.innerHeight || el.clientHeight || 0) : (el.clientHeight || 0);
  return {
    valid: true,
    scroll_top: scrollTop,
    scroll_height: el.scrollHeight || 0,
    client_height: clientHeight,
  };
}
"""

_FALLBACK_SCROLL_JS = r"""
({ isDocRoot, deltaY }) => {
  const TARGET_ATTR = 'data-cf-scroll-target';
  const el = isDocRoot
    ? (document.scrollingElement || document.documentElement || document.body)
    : document.querySelector(`[${TARGET_ATTR}="1"]`);
  if (!el) return { applied: false, scroll_top: 0, scroll_height: 0, client_height: 0, card_scrolled: false };

  const beforeTop = isDocRoot ? (el.scrollTop || window.scrollY || 0) : (el.scrollTop || 0);
  if (isDocRoot) {
    el.scrollTop = beforeTop + deltaY;
    window.scrollBy(0, deltaY);
  } else {
    el.scrollTop = beforeTop + deltaY;
    el.dispatchEvent(new Event('scroll', { bubbles: true }));
  }

  let cardScrolled = false;
  try {
    const scope = isDocRoot ? document : el;
    const containerBottom = isDocRoot
      ? (window.innerHeight || el.clientHeight || 860)
      : el.getBoundingClientRect().bottom;
    const cards = scope.querySelectorAll(
      'a[href*="/video/"], a[href*="/note/"], [data-e2e="user-post-list"] li, [data-e2e="scroll-list"] li, [data-work-card="1"]'
    );
    if (cards && cards.length > 0) {
      for (let i = cards.length - 1; i >= 0; i--) {
        const c = cards[i];
        const r = c.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) {
          if (r.bottom > containerBottom + 2) {
            c.scrollIntoView({ block: 'end', behavior: 'instant' });
            cardScrolled = true;
          }
          break;
        }
      }
    }
  } catch (_) {}

  const curTop = isDocRoot ? (el.scrollTop || window.scrollY || 0) : (el.scrollTop || 0);
  if (curTop < beforeTop) {
    el.scrollTop = beforeTop;
  }

  const afterTop = isDocRoot ? (el.scrollTop || window.scrollY || 0) : (el.scrollTop || 0);
  const clientHeight = isDocRoot ? (window.innerHeight || el.clientHeight || 0) : (el.clientHeight || 0);
  return {
    applied: true,
    scroll_top: afterTop,
    scroll_height: el.scrollHeight || 0,
    client_height: clientHeight,
    card_scrolled: cardScrolled,
  };
}
"""

_PAUSE_VIDEOS_JS = r"""
() => {
  let count = 0;
  document.querySelectorAll('video').forEach((v) => {
    try {
      v.muted = true;
      v.autoplay = false;
      if (!v.paused) {
        v.pause();
        count += 1;
      }
    } catch (_) {}
  });
  return count;
}
"""

_CLICK_LOAD_MORE_JS = r"""
() => {
  const TARGET_TEXTS = ['加载更多', '点击重试', '重新加载', '点击加载更多', '重试'];
  const nodes = document.querySelectorAll('button, a, div, span');
  for (const el of nodes) {
    if (!el || el.children.length > 2) continue;
    const txt = (el.innerText || '').trim();
    if (!txt || txt.length > 16) continue;
    if (!TARGET_TEXTS.some((t) => txt === t || txt.includes(t))) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 20 || r.height < 14 || r.bottom <= 0 || r.top >= window.innerHeight) continue;
    const st = window.getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden' || st.pointerEvents === 'none') continue;
    el.click();
    return txt;
  }
  return '';
}
"""


@dataclass
class ScrollContainerInfo:
    found: bool
    is_document_root: bool
    tag: str
    elem_id: str
    class_hint: str
    safe_x: float
    safe_y: float
    rect_left: float
    rect_top: float
    rect_right: float
    rect_bottom: float
    scroll_top: float
    scroll_height: float
    client_height: float
    card_count: int

    @property
    def description(self) -> str:
        if self.is_document_root:
            return "document.scrollingElement"
        id_part = f"#{self.elem_id}" if self.elem_id else ""
        return f"<{self.tag}{id_part}>(cards={self.card_count}, safe=({int(self.safe_x)},{int(self.safe_y)}))"


@dataclass
class ScrollStepOutcome:
    moved: bool
    used_fallback: bool
    before_top: float
    after_top: float
    scroll_height: float
    client_height: float
    at_bottom: bool
    container_desc: str
    new_response_arrived: bool


class DouyinScrollEngine:
    """Dynamic nested-container detector and monotonic triple-insurance scroller for Douyin profile pages."""

    def __init__(
        self,
        *,
        step_min_px: int = 350,
        step_max_px: int = 600,
        step_pause_min_ms: int = 120,
        step_pause_max_ms: int = 250,
        round_wait_min_sec: float = 1.2,
        round_wait_max_sec: float = 2.2,
    ) -> None:
        self.step_min_px = step_min_px
        self.step_max_px = step_max_px
        self.step_pause_min_ms = step_pause_min_ms
        self.step_pause_max_ms = step_pause_max_ms
        self.round_wait_min_sec = round_wait_min_sec
        self.round_wait_max_sec = round_wait_max_sec
        self._container: ScrollContainerInfo | None = None

    @property
    def container(self) -> ScrollContainerInfo | None:
        return self._container

    @staticmethod
    def wait_for_initial_feed_ready(
        page: Any,
        state_box: dict[str, Any],
        stop_event: threading.Event,
        max_wait_sec: float = 5.0,
    ) -> None:
        deadline = time.monotonic() + max_wait_sec
        while time.monotonic() < deadline and not stop_event.is_set():
            has_cards = False
            try:
                has_cards = bool(
                    page.evaluate(
                        "() => document.querySelectorAll('a[href*=\"/video/\"], a[href*=\"/note/\"], [data-e2e=\"user-post-list\"] li, [data-work-card=\"1\"]').length > 0"
                    )
                )
            except Exception:
                has_cards = False
            if has_cards or state_box.get("post_responses", 0) > 0:
                page.wait_for_timeout(350)
                return
            page.wait_for_timeout(250)

    def detect_container(self, page: Any, *, force: bool = False) -> ScrollContainerInfo:
        if not force and self._container is not None and self._container.found:
            metrics = self._read_metrics(page, self._container.is_document_root)
            if metrics.get("valid"):
                self._container.scroll_top = float(metrics.get("scroll_top", 0.0))
                self._container.scroll_height = float(metrics.get("scroll_height", 0.0))
                self._container.client_height = float(metrics.get("client_height", 0.0))
                return self._container

        raw = page.evaluate(_DETECT_CONTAINER_JS)
        rect = raw.get("rect") or {}
        info = ScrollContainerInfo(
            found=bool(raw.get("found")),
            is_document_root=bool(raw.get("is_document_root")),
            tag=str(raw.get("tag") or "div"),
            elem_id=str(raw.get("elem_id") or ""),
            class_hint=str(raw.get("class_hint") or ""),
            safe_x=float(raw.get("safe_x") or 640.0),
            safe_y=float(raw.get("safe_y") or 460.0),
            rect_left=float(rect.get("left") or 0.0),
            rect_top=float(rect.get("top") or 0.0),
            rect_right=float(rect.get("right") or 1280.0),
            rect_bottom=float(rect.get("bottom") or 860.0),
            scroll_top=float(raw.get("scroll_top") or 0.0),
            scroll_height=float(raw.get("scroll_height") or 0.0),
            client_height=float(raw.get("client_height") or 0.0),
            card_count=int(raw.get("card_count") or 0),
        )
        self._container = info
        return info

    @staticmethod
    def _read_metrics(page: Any, is_doc_root: bool) -> dict[str, Any]:
        try:
            res = page.evaluate(_READ_METRICS_JS, is_doc_root)
            return res if isinstance(res, dict) else {"valid": False}
        except Exception:
            return {"valid": False}

    @staticmethod
    def pause_preview_videos(page: Any) -> int:
        try:
            return int(page.evaluate(_PAUSE_VIDEOS_JS) or 0)
        except Exception:
            return 0

    @staticmethod
    def try_click_load_more(page: Any) -> str:
        try:
            return str(page.evaluate(_CLICK_LOAD_MORE_JS) or "")
        except Exception:
            return ""

    @staticmethod
    def _interruptible_wait(
        page: Any,
        duration_sec: float,
        stop_event: threading.Event,
        state_box: dict[str, Any],
        before_responses: int,
    ) -> bool:
        deadline = time.monotonic() + duration_sec
        new_resp = False
        while time.monotonic() < deadline:
            if stop_event.is_set():
                return new_resp
            if (
                state_box.get("should_early_stop")
                or state_box.get("target_found_all")
                or state_box.get("captcha_from_api")
            ):
                return new_resp
            if state_box.get("post_responses", 0) > before_responses:
                new_resp = True
                page.wait_for_timeout(300)
                return True
            remaining_ms = int(max(50, min(180, (deadline - time.monotonic()) * 1000)))
            page.wait_for_timeout(remaining_ms)
        return state_box.get("post_responses", 0) > before_responses

    def scroll_round(
        self,
        page: Any,
        state_box: dict[str, Any],
        stop_event: threading.Event,
    ) -> ScrollStepOutcome:
        self.pause_preview_videos(page)
        info = self.detect_container(page, force=(self._container is None or not self._container.found))
        before_metrics = self._read_metrics(page, info.is_document_root)
        if not before_metrics.get("valid"):
            info = self.detect_container(page, force=True)
            before_metrics = self._read_metrics(page, info.is_document_root)

        before_top = float(before_metrics.get("scroll_top", 0.0))
        before_responses = int(state_box.get("post_responses", 0))

        target_x = max(info.rect_left + 12.0, min(info.rect_right - 10.0, info.safe_x + random.uniform(-4.0, 4.0)))
        target_y = max(info.rect_top + 20.0, min(info.rect_bottom - 16.0, info.safe_y + random.uniform(-6.0, 6.0)))
        page.mouse.move(target_x, target_y)

        sub_steps = random.choice((2, 3))
        for step_idx in range(sub_steps):
            if stop_event.is_set():
                break
            page.mouse.wheel(0, random.randint(self.step_min_px, self.step_max_px))
            if step_idx < sub_steps - 1:
                page.wait_for_timeout(random.randint(self.step_pause_min_ms, self.step_pause_max_ms))

        if stop_event.is_set():
            return ScrollStepOutcome(
                moved=False,
                used_fallback=False,
                before_top=before_top,
                after_top=before_top,
                scroll_height=info.scroll_height,
                client_height=info.client_height,
                at_bottom=False,
                container_desc=info.description,
                new_response_arrived=False,
            )

        page.wait_for_timeout(160)
        after_wheel = self._read_metrics(page, info.is_document_root)
        after_top = float(after_wheel.get("scroll_top", before_top))
        scroll_height = float(after_wheel.get("scroll_height", info.scroll_height))
        client_height = float(after_wheel.get("client_height", info.client_height))

        used_fallback = False
        if after_top <= before_top + 4.0:
            used_fallback = True
            fb = page.evaluate(
                _FALLBACK_SCROLL_JS,
                {"isDocRoot": info.is_document_root, "deltaY": random.randint(750, 1200)},
            )
            if isinstance(fb, dict):
                after_top = float(fb.get("scroll_top", after_top))
                scroll_height = float(fb.get("scroll_height", scroll_height))
                client_height = float(fb.get("client_height", client_height))
            if after_top <= before_top + 4.0 and info.is_document_root:
                reprobed = self.detect_container(page, force=True)
                if not reprobed.is_document_root and reprobed.found:
                    fb2 = page.evaluate(
                        _FALLBACK_SCROLL_JS,
                        {"isDocRoot": False, "deltaY": random.randint(750, 1200)},
                    )
                    if isinstance(fb2, dict):
                        after_top = float(fb2.get("scroll_top", after_top))
                        scroll_height = float(fb2.get("scroll_height", scroll_height))
                        client_height = float(fb2.get("client_height", client_height))
                        info = reprobed

        new_resp = self._interruptible_wait(
            page,
            random.uniform(self.round_wait_min_sec, self.round_wait_max_sec),
            stop_event,
            state_box,
            before_responses,
        )
        final_metrics = self._read_metrics(page, info.is_document_root)
        if final_metrics.get("valid"):
            after_top = float(final_metrics.get("scroll_top", after_top))
            scroll_height = float(final_metrics.get("scroll_height", scroll_height))
            client_height = float(final_metrics.get("client_height", client_height))

        self.pause_preview_videos(page)
        moved = (after_top - before_top) > 2.0
        at_bottom = scroll_height > 0 and (after_top + client_height >= scroll_height - 24.0)
        return ScrollStepOutcome(
            moved=moved,
            used_fallback=used_fallback,
            before_top=before_top,
            after_top=after_top,
            scroll_height=scroll_height,
            client_height=client_height,
            at_bottom=at_bottom,
            container_desc=info.description,
            new_response_arrived=new_resp,
        )
