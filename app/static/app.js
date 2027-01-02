(() => {
  "use strict";

  const state = {
    lang: "zh-CN",
    settings: null,
    lenses: [],
    perspectives: [],
    domainsEnriched: [],
    activeDomain: "",
    currentDoc: null,
    pendingCostAction: null,
    pendingBatchPlan: null,
    pendingMoveItem: null,
    pendingDeleteItem: null,
    currentSuspendedTaskId: "",
    currentSuspendedTask: null,
    incompleteJob: null,
    lastActiveTab: "capture",
    distillSingles: [],
    vlmEnabled: false,
    ruleIsBuiltin: false,
    pollTimer: null,
    pollActive: false,
    pollInFlight: false,
    pollToken: 0,
    statusReqSeq: 0,
    lastAppliedReqSeq: 0,
    lastAppliedTaskGen: -1,
    _lastTask: null,
    _lastLlmTest: null,
    _lastVlmTest: null,
    _lastYtTest: null,
    _lastYtAuth: null,
    _lastDouyinAuth: null,
    _ytModalTargetUrl: "",
    _ytModalResumeCtx: null,
    _ytModalDisableAutoResume: false,
    _ytShowPasskeyHint: false,
    _ytModalOpenGen: 0,
    _ytAuthBusy: false,
    _pendingMismatchCreatorUrl: "",
    _pendingMismatchSingleUrl: "",
    isDesktop: false,
    desktopCaps: null,
    desktopBridgeFailed: false,
    activeJobId: "",
    activeJob: null,
    activeJobItems: [],
    jobPollTimer: null,
    jobPollGen: 0,
    jobPollAbort: null,
    jobPollFailCount: 0,
    jobDetailFilter: "all",
    jobDetailExpanded: false,
    jobDetailPage: 1,
    jobDetailLimit: 50,
    jobDetailTotal: 0,
    jobDetailReqGen: 0,
    jobDetailAbort: null,
    itemStatusFilter: "all",
    interruptedJobs: [],
  };

  // In-memory only session token for desktop mode (never persisted to localStorage)
  let desktopSessionToken = "";

  const $ = (id) => document.getElementById(id);

  function t(key, vars = {}) {
    const dict = (window.YB_I18N && window.YB_I18N[state.lang]) || (window.YB_I18N && window.YB_I18N["zh-CN"]) || {};
    const fallback = (window.YB_I18N && window.YB_I18N["zh-CN"]) || {};
    let str = dict[key] !== undefined ? dict[key] : (fallback[key] !== undefined ? fallback[key] : key);
    for (const [k, v] of Object.entries(vars || {})) {
      str = str.replaceAll(`{${k}}`, String(v));
    }
    return str;
  }

  function formatTestResult(res, { isYoutube = false } = {}) {
    if (!res) return "";
    const code = String(res.code || "");
    if (res.ok) {
      if (isYoutube) return t("test.YT_OK", { ms: res.latency_ms || 0 });
      return t(res.vision_tested ? "test.OK_VLM" : "test.OK", { ms: res.latency_ms || 0 });
    }
    const key = `test.${code}`;
    const dict = (window.YB_I18N && window.YB_I18N[state.lang]) || {};
    if (dict[key]) {
      return t(key, { code: res.status_code || "", ms: res.latency_ms || 0 });
    }
    return String(res.message || "Error");
  }

  function formatTaskMessage(task) {
    if (!task) return "";
    if (task.status === "running" && task.stage) {
      const key = `stage.${task.stage}`;
      const dict = (window.YB_I18N && window.YB_I18N[state.lang]) || {};
      if (dict[key]) {
        return t(key, {
          cur: task.current || 0,
          tot: task.total || 0,
          done: task.sub_current || 0,
          btot: task.sub_total || 0,
          model: task.model_id || "",
        });
      }
    }
    if (state.lang === "en") {
      if (task.status === "idle") return t("capture.status_idle").replace(/^Status:\s*/i, "");
      if (task.status === "waiting_verification") return t("capture.status_paused");
      if (task.status === "stopped") return t("capture.status_stopped");
      if (task.status === "error") return t("capture.status_error");
      if (task.status === "running") return t("distill.badge_running");
    }
    return String(task.message || "");
  }

  function applyI18n() {
    document.documentElement.lang = state.lang;
    document.title = t("app.title");
    document.querySelectorAll("[data-i18n]").forEach((el) => {
      el.textContent = t(el.getAttribute("data-i18n"));
    });
    document.querySelectorAll("[data-i18n-placeholder]").forEach((el) => {
      el.setAttribute("placeholder", t(el.getAttribute("data-i18n-placeholder")));
    });
    document.querySelectorAll("[data-i18n-title]").forEach((el) => {
      el.setAttribute("title", t(el.getAttribute("data-i18n-title")));
    });
    populateSelectors();
    updateNoteBoxByPerspective();
    updateApiConnStatusBar();
    updateDouyinCapsuleUi(state._lastDouyinAuth || { logged_in: false, verification_active: false });
    updateYoutubeCapsuleUi(state._lastYtAuth || { has_cookies: false, cookies_count: 0, updated_at: "" });
    if (state._lastHardware) renderGpuChip(state._lastHardware);
    if (state._lastTask) renderTaskProgressFromRuntime(state._lastTask);
    if (state.activeJob) renderJobReport(state.activeJob);
    if (state.interruptedJobs && state.interruptedJobs.length > 0 && $("recoveryAlertText")) {
      $("recoveryAlertText").textContent = t("recovery.interrupted_banner", { n: state.interruptedJobs.length });
    }
    if (state.currentSuspendedTask) updateSuspendedBanner(state.currentSuspendedTask);
    if (state.currentDoc) {
      $("readerTitle").textContent = state.currentDoc.name;
      $("btnReaderRedownload").textContent = state.currentDoc.media_exists
        ? t("library.btn_open_media")
        : t("library.btn_redownload");
    }
    if ($("btnOnboardLangToggle")) {
      $("btnOnboardLangToggle").textContent = state.lang === "en" ? "中文" : "EN";
    }
    if (state._lastLlmTest) $("llmTestResult").textContent = formatTestResult(state._lastLlmTest);
    if (state._lastVlmTest) $("vlmTestResult").textContent = formatTestResult(state._lastVlmTest);
    if (state._lastYtTest) $("ytConnTestResult").textContent = formatTestResult(state._lastYtTest, { isYoutube: true });
  }

  function setLang(nextLang, { persist = true } = {}) {
    const eff = nextLang === "en" ? "en" : "zh-CN";
    state.lang = eff;
    try { localStorage.setItem("yb_ui_lang", eff); } catch (_) {}
    if ($("onboardingModal") && !$("onboardingModal").classList.contains("hidden") && $("onboardOutputLang")) {
      $("onboardOutputLang").value = eff === "en" ? "en" : "zh-CN";
    }
    applyI18n();
    loadItems().catch(() => {});
    loadDistillOverview().catch(() => {});
    loadLibraryTree($("libSearchInput").value || "").catch(() => {});
    if (!$("topicManagerModal").classList.contains("hidden")) {
      renderTopicManagerList();
    }
    if (persist) {
      apiFetch("/api/settings", { method: "PUT", body: { ui_language: eff } }).catch(() => {});
    }
  }

  function showToast(msg, isError = false) {
    const el = $("toast");
    el.textContent = msg;
    el.className = isError ? "toast error" : "toast";
    el.classList.remove("hidden");
    clearTimeout(showToast._timer);
    showToast._timer = setTimeout(() => el.classList.add("hidden"), isError ? 9000 : 5000);
  }

  function formatErr(err) {
    if (window.YB_I18N_UTILS) {
      return window.YB_I18N_UTILS.translateError(err, state.lang);
    }
    return String((err && err.message) || err || "");
  }

  function withTimeout(promise, ms, label) {
    let timer = null;
    const timeoutPromise = new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(`${label}_timeout`)), Math.max(100, ms));
    });
    return Promise.race([promise, timeoutPromise]).finally(() => {
      if (timer) clearTimeout(timer);
    });
  }

  async function initDesktopBridge() {
    const hasWv = Boolean(window.pywebview || (window.chrome && window.chrome.webview));
    if (!hasWv) return true;
    const deadline = Date.now() + 6000;
    const remaining = () => Math.max(100, deadline - Date.now());
    const reportFail = async (reason) => {
      state.desktopBridgeFailed = true;
      showToast(t("desktop.bridge_init_failed"), true);
      try {
        if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.notify_ui_boot_failed === "function") {
          await withTimeout(
            Promise.resolve(window.pywebview.api.notify_ui_boot_failed(String(reason || "bridge_init_failed"))),
            500,
            "notify_ui_boot_failed"
          );
        }
      } catch (_) {}
      return false;
    };
    if (!(window.pywebview && window.pywebview.api)) {
      await new Promise((resolve) => {
        const timer = setTimeout(resolve, remaining());
        window.addEventListener("pywebviewready", () => {
          clearTimeout(timer);
          resolve();
        }, { once: true });
      });
    }
    if (!(window.pywebview && window.pywebview.api)) {
      return reportFail("pywebview_api_missing");
    }
    try {
      const api = window.pywebview.api;
      const caps = await withTimeout(Promise.resolve(api.get_capabilities()), remaining(), "get_capabilities");
      if (!caps || caps.ok === false) {
        return reportFail("get_capabilities_failed");
      }
      if (caps.desktop) {
        state.isDesktop = true;
        state.desktopCaps = caps;
        const tok = await withTimeout(Promise.resolve(api.get_session_token()), remaining(), "get_session_token");
        if (!tok) {
          return reportFail("get_session_token_empty");
        }
        desktopSessionToken = String(tok);
        document.querySelectorAll(".desktop-only").forEach((el) => el.classList.remove("hidden"));
      }
      return true;
    } catch (err) {
      return reportFail(err && err.message ? err.message : "bridge_exception");
    }
  }

  function showToastWithReveal(msg, allowlistId) {
    const el = $("toast");
    el.innerHTML = "";
    const span = document.createElement("span");
    span.textContent = msg;
    el.appendChild(span);
    if (state.isDesktop && allowlistId && window.pywebview && window.pywebview.api) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "toast-action-btn";
      btn.textContent = t("desktop.reveal_folder");
      btn.addEventListener("click", () => {
        window.pywebview.api.reveal_in_explorer("allowlist", allowlistId).catch(() => {});
      });
      el.appendChild(btn);
    }
    el.className = "toast";
    el.classList.remove("hidden");
    clearTimeout(showToast._timer);
    showToast._timer = setTimeout(() => el.classList.add("hidden"), 7000);
  }

  function formatErrorReason(errCode, fallbackMsg = "") {
    const rawDetail = String(fallbackMsg || "").replace(/\s+/g, " ").trim();
    const cleanedDetail = errCode
      ? rawDetail.replace(new RegExp(`^${String(errCode).replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}\\s*[:：]?\\s*`, "i"), "").trim()
      : rawDetail;
    const shortDetail = cleanedDetail.length > 120 ? cleanedDetail.slice(0, 117) + "..." : cleanedDetail;
    if (errCode) {
      const key = `err.${errCode}`;
      const dict = (window.YB_I18N && window.YB_I18N[state.lang]) || {};
      if (dict[key]) {
        const base = t(key);
        if (shortDetail && shortDetail.toUpperCase() !== String(errCode).toUpperCase() && !base.includes(shortDetail)) {
          return `${base}（${shortDetail}）`;
        }
        return base;
      }
    }
    return shortDetail || String(errCode || "");
  }

  const YT_VIDEO_ID_RE = /^[A-Za-z0-9_-]{11}$/;

  function isWorkCompleted(item) {
    return String((item && item.status) || "").toLowerCase() === "completed";
  }

  function isBatchItemCompleted(item) {
    return String((item && item.status) || "").toLowerCase() === "succeeded";
  }

  function formatDeliveryBadge(item, { source = "work" } = {}) {
    const isCompleted = source === "batch" ? isBatchItemCompleted(item) : isWorkCompleted(item);
    if (!isCompleted) {
      return { text: "—", cls: "muted" };
    }
    const mode = String((item && item.delivery_mode) || "");
    if (mode === "media_retained" || (item && item.media_exists)) {
      return { text: t("delivery.media_retained"), cls: "delivery-badge ok" };
    }
    if (mode === "subtitle_direct") {
      return { text: t("delivery.subtitle_direct"), cls: "delivery-badge ok" };
    }
    if (mode === "image_carousel_only" || mode === "visual_frames_only") {
      return { text: t(`delivery.${mode}`), cls: "delivery-badge" };
    }
    if (mode === "whisper_text_only") {
      return { text: t("delivery.whisper_text_only"), cls: "delivery-badge" };
    }
    if (mode === "legacy_unknown") {
      return { text: t("delivery.legacy_unknown"), cls: "delivery-badge" };
    }
    return { text: "—", cls: "muted" };
  }

  function encodePathSegKeepUnicode(decodedSeg) {
    let out = "";
    for (const ch of String(decodedSeg || "")) {
      const cp = ch.codePointAt(0);
      if (cp > 127) {
        out += ch;
      } else if (/^[A-Za-z0-9@._~-]$/.test(ch)) {
        out += ch;
      } else {
        out += encodeURIComponent(ch);
      }
    }
    return out;
  }

  function safeDecodeUrlPath(rawUrl) {
    try {
      const hasScheme = /^https?:\/\//i.test(rawUrl);
      const u = new URL(hasScheme ? rawUrl : `https://${rawUrl}`);
      const decodedPath = u.pathname
        .split("/")
        .map((seg) => {
          try {
            const dec = decodeURIComponent(seg);
            if (/[\x00-\x1f\x7f/\\]/.test(dec) || dec === "..") return seg;
            return dec;
          } catch (_) {
            return seg;
          }
        })
        .join("/");
      return { url: u, decodedPath };
    } catch (_) {
      return null;
    }
  }

  function inspectInputUrlMismatch(rawInput, currentPane) {
    const raw = String(rawInput || "").trim();
    if (!raw) return null;
    const match = raw.match(/(?:https?:\/\/)?(?:(?:v|www|m|live)\.)?(?:youtube\.com|youtu\.be|douyin\.com|iesdouyin\.com)\/[^\s，。！？、；：（）【】《》"'<>]+/i);
    if (!match) return null;
    const candidate = match[0].trim().replace(/[.,;!?)]+$/, "");
    const parsed = safeDecodeUrlPath(candidate);
    if (!parsed) return null;
    const host = parsed.url.hostname.toLowerCase();
    const p = parsed.decodedPath;
    const pLow = p.toLowerCase();

    if (host.includes("youtube.com") || host.endsWith("youtu.be")) {
      let vid = "";
      if (host.endsWith("youtu.be")) {
        const cand = p.replace(/^\/+/, "").split("/")[0];
        if (YT_VIDEO_ID_RE.test(cand)) vid = cand;
      } else {
        const qv = (parsed.url.searchParams.get("v") || "").trim();
        if (YT_VIDEO_ID_RE.test(qv)) {
          vid = qv;
        } else {
          const mSeg = p.match(/\/(?:shorts|embed|live)\/([A-Za-z0-9_-]{11})(?:\/|$)/i);
          if (mSeg && YT_VIDEO_ID_RE.test(mSeg[1])) vid = mSeg[1];
        }
      }
      if (vid) {
        if (currentPane === "creator") {
          const norm = pLow.includes("/shorts/")
            ? `https://www.youtube.com/shorts/${vid}`
            : `https://www.youtube.com/watch?v=${vid}`;
          return { suggested_mode: "single", normalized_url: norm, platform: "youtube" };
        }
        return null;
      }
      const isPlaylist = pLow.includes("/playlist") && Boolean(parsed.url.searchParams.get("list"));
      const chanMatch = p.match(/^\/(@[^/]+|(?:channel|c|user)\/[^/]+)(?:\/.*)?$/);
      if (isPlaylist || chanMatch) {
        if (currentPane === "single") {
          const norm = isPlaylist
            ? `https://www.youtube.com/playlist?list=${encodeURIComponent(parsed.url.searchParams.get("list"))}`
            : `https://www.youtube.com/${chanMatch[1].split("/").map(encodePathSegKeepUnicode).join("/")}/videos`;
          return { suggested_mode: "creator", normalized_url: norm, platform: "youtube" };
        }
        return null;
      }
      return null;
    }

    if (host.includes("douyin.com") || host.includes("iesdouyin.com")) {
      const itemMatch = p.match(/\/(?:video|note|slides|share\/video|share\/note)\/(\d{8,24})/i);
      const modalId = parsed.url.searchParams.get("modal_id") || parsed.url.searchParams.get("aweme_id");
      if (itemMatch || (modalId && /^\d{8,24}$/.test(modalId))) {
        if (currentPane === "creator") {
          const id = itemMatch ? itemMatch[1] : modalId;
          const isNote = /\/(?:note|share\/note|slides)\//i.test(p);
          return { suggested_mode: "single", normalized_url: `https://www.douyin.com/${isNote ? "note" : "video"}/${id}`, platform: "douyin" };
        }
        return null;
      }
      if (pLow.includes("/user/")) {
        if (currentPane === "single") {
          const sec = p.split(/\/user\//i)[1].split("/")[0].trim();
          return { suggested_mode: "creator", normalized_url: sec ? `https://www.douyin.com/user/${encodePathSegKeepUnicode(sec)}` : parsed.url.href, platform: "douyin" };
        }
        return null;
      }
    }
    return null;
  }

  function hideAndResetSingleProgress() {
    const box = $("singleProgressBox");
    if (box) box.classList.add("hidden");
    if ($("singleProgressStats")) $("singleProgressStats").textContent = "...";
    if ($("singleProgressFill")) {
      $("singleProgressFill").classList.remove("indeterminate");
      $("singleProgressFill").style.width = "0%";
    }
    if ($("singleProgressDetail")) $("singleProgressDetail").textContent = "";
    if ($("singleWhisperDlAlert")) $("singleWhisperDlAlert").classList.add("hidden");
  }

  function clearMismatchBars() {
    state._pendingMismatchCreatorUrl = "";
    state._pendingMismatchSingleUrl = "";
    if ($("singleMismatchBar")) $("singleMismatchBar").classList.add("hidden");
    if ($("creatorMismatchBar")) $("creatorMismatchBar").classList.add("hidden");
  }

  function showMismatchBar(currentPane, normalizedUrl) {
    if (currentPane === "single") {
      state._pendingMismatchCreatorUrl = normalizedUrl;
      if ($("singleMismatchText")) $("singleMismatchText").textContent = t("capture.mismatch_to_creator");
      if ($("singleMismatchBar")) $("singleMismatchBar").classList.remove("hidden");
    } else {
      state._pendingMismatchSingleUrl = normalizedUrl;
      if ($("creatorMismatchText")) $("creatorMismatchText").textContent = t("capture.mismatch_to_single");
      if ($("creatorMismatchBar")) $("creatorMismatchBar").classList.remove("hidden");
    }
  }

  async function apiFetch(url, options = {}) {
    const opts = { ...options };
    const method = String(opts.method || "GET").toUpperCase();
    if (state.desktopBridgeFailed && method !== "GET" && method !== "HEAD") {
      throw new Error(t("desktop.bridge_init_failed"));
    }
    opts.headers = { ...(opts.headers || {}) };
    if (desktopSessionToken) {
      opts.headers["X-YB-Session-Token"] = desktopSessionToken;
    }
    if (opts.body && typeof opts.body !== "string" && !(opts.body instanceof FormData)) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(opts.body);
    }
    const resp = await fetch(url, opts);
    if (!resp.ok) {
      let detail = `HTTP ${resp.status}`;
      let payload = null;
      try {
        const j = await resp.json();
        payload = j;
        detail = j.error || j.message || detail;
      } catch (_) {}
      if (resp.status === 503 && payload && payload.code === "DB_RECOVERY_REQUIRED") {
        const rb = $("recoveryAlertBanner");
        if (rb) {
          $("recoveryAlertText").textContent = t("recovery.db_recovery_required");
          rb.classList.remove("hidden");
        }
      }
      const err = new Error(detail);
      err.status = resp.status;
      err.payload = payload;
      throw err;
    }
    return resp;
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function displayDomainLabel(domainObj) {
    if (!domainObj) return "";
    if (state.lang === "en") {
      if (domainObj.custom_label_en) return domainObj.label_en || domainObj.label || domainObj.slug;
      if (domainObj.custom_label_zh) return domainObj.label || domainObj.label_en || domainObj.slug;
      return domainObj.label_en || domainObj.label || domainObj.slug;
    }
    return domainObj.label || domainObj.label_en || domainObj.slug;
  }

  function domainLabelBySlug(slug) {
    const list = (state.settings && state.settings.domains) || [];
    const hit = list.find((d) => d.slug === slug);
    return hit ? displayDomainLabel(hit) : slug;
  }

  function visibleDomains() {
    const list = (state.settings && state.settings.domains) || [];
    const vis = list.filter((d) => !d.hidden);
    return vis.length ? vis : list;
  }

  function resolveRelativeAsset(mdRelPath, src) {
    if (!src || /^https?:|^data:/i.test(src)) return src;
    const parts = mdRelPath.split("/");
    parts.pop();
    const rawParts = src.replace(/\\/g, "/").split("/");
    for (const seg of rawParts) {
      if (seg === "..") parts.pop();
      else if (seg && seg !== ".") parts.push(seg);
    }
    return `/api/library/asset?path=${encodeURIComponent(parts.join("/"))}`;
  }

  function formatInline(raw) {
    let s = escapeHtml(raw);
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/`([^`]+)`/g, "<code>$1</code>");
    return s;
  }

  function renderMarkdownToHtml(mdText, mdRelPath) {
    let text = String(mdText || "");
    if (text.startsWith("---")) {
      const idx = text.indexOf("\n---", 3);
      if (idx > 0) text = text.slice(idx + 4).trim();
    }
    const lines = text.replace(/\r\n/g, "\n").split("\n");
    const out = [];
    let tableRows = [];
    let inFence = false;
    let fenceChar = "";
    let fenceLen = 0;
    let fenceLang = "";
    let fenceLines = [];

    const flushTable = () => {
      if (!tableRows.length) return;
      const bodyRows = tableRows.filter((r) => !r.every((c) => /^:?-{2,}:?$/.test(c.trim())));
      if (bodyRows.length) {
        out.push("<table><thead><tr>" + bodyRows[0].map((c) => `<th>${formatInline(c)}</th>`).join("") + "</tr></thead><tbody>");
        for (const r of bodyRows.slice(1)) {
          out.push("<tr>" + r.map((c) => `<td>${formatInline(c)}</td>`).join("") + "</tr>");
        }
        out.push("</tbody></table>");
      }
      tableRows = [];
    };

    const flushFence = () => {
      const langCls = fenceLang ? ` class="language-${escapeHtml(fenceLang)}"` : "";
      out.push(`<pre><code${langCls}>${escapeHtml(fenceLines.join("\n"))}</code></pre>`);
      inFence = false;
      fenceChar = "";
      fenceLen = 0;
      fenceLang = "";
      fenceLines = [];
    };

    for (const line of lines) {
      if (inFence) {
        const trimmedLeft = line.trimStart();
        if (trimmedLeft.startsWith(fenceChar.repeat(fenceLen)) && trimmedLeft.slice(fenceLen).replace(new RegExp(`^\\${fenceChar}*`), "").trim() === "") {
          flushFence();
        } else {
          // Preserve exact leading indentation and blank lines inside code blocks!
          fenceLines.push(line);
        }
        continue;
      }
      const openFence = line.match(/^\s*(`{3,}|~{3,})([A-Za-z0-9_+-]*)\s*$/);
      if (openFence) {
        flushTable();
        inFence = true;
        fenceChar = openFence[1][0];
        fenceLen = openFence[1].length;
        fenceLang = openFence[2] || "";
        fenceLines = [];
        continue;
      }
      const s = line.trim();
      if (s.startsWith("|") && s.endsWith("|")) {
        tableRows.push(s.slice(1, -1).split("|").map((c) => c.trim()));
        continue;
      }
      flushTable();
      if (!s) continue;
      if (s.startsWith("#### ")) { out.push(`<h4>${formatInline(s.slice(5))}</h4>`); continue; }
      if (s.startsWith("### ")) { out.push(`<h3>${formatInline(s.slice(4))}</h3>`); continue; }
      if (s.startsWith("## ")) { out.push(`<h2>${formatInline(s.slice(3))}</h2>`); continue; }
      if (s.startsWith("# ")) { out.push(`<h1>${formatInline(s.slice(2))}</h1>`); continue; }
      if (s.startsWith(">")) { out.push(`<blockquote>${formatInline(s.replace(/^>\s?/, ""))}</blockquote>`); continue; }
      const imgMatch = s.match(/^!\[(.+?)\]\(([^)]+)\)$/);
      if (imgMatch) {
        const assetUrl = resolveRelativeAsset(mdRelPath, imgMatch[2]);
        out.push(`<figure><img src="${escapeHtml(assetUrl)}" alt="${escapeHtml(imgMatch[1])}" /><figcaption class="muted">${escapeHtml(imgMatch[1])}</figcaption></figure>`);
        continue;
      }
      if (s.startsWith("- ") || s.startsWith("* ")) {
        out.push(`<p>• ${formatInline(s.slice(2))}</p>`);
        continue;
      }
      out.push(`<p>${formatInline(s)}</p>`);
    }
    if (inFence) flushFence();
    flushTable();
    return out.join("\n");
  }

  function switchTab(tabKey) {
    $("toast").classList.add("hidden");
    if (tabKey !== "settings") {
      state.lastActiveTab = tabKey;
    }
    document.querySelectorAll(".tab").forEach((el) => {
      el.classList.toggle("active", el.getAttribute("data-tab") === tabKey);
    });
    $("btnOpenSettings").classList.toggle("active", tabKey === "settings");
    document.querySelectorAll(".panel").forEach((p) => {
      p.classList.toggle("active", p.id === `tab-${tabKey}`);
    });
    const ws = $("workspaceScroll");
    if (ws) ws.scrollTop = 0;
    syncDomainSelectElements();
    if (tabKey === "library") {
      loadLibraryTree($("libSearchInput").value).catch(() => {});
      refreshAgentPackStats().catch(() => {});
    }
    if (tabKey === "distill") {
      updateApiConnStatusBar();
      loadDistillOverview().catch(() => {});
    }
    if (tabKey === "settings") {
      refreshCudaRuntimeStatus().catch(() => {});
    }
  }

  function syncDomainSelectElements() {
    if (!state.activeDomain) return;
    ["activeDomainSelect", "distillDomainMirror", "libraryDomainSelect"].forEach((id) => {
      const el = $(id);
      if (el && el.value !== state.activeDomain && [...el.options].some((o) => o.value === state.activeDomain)) {
        el.value = state.activeDomain;
      }
    });
  }

  function setActiveDomain(slug, { refreshOverview = true } = {}) {
    const domains = (state.settings && state.settings.domains) || [];
    if (!slug || !domains.some((d) => d.slug === slug)) return;
    state.activeDomain = slug;
    try { localStorage.setItem("yb_active_domain", slug); } catch (_) {}
    syncDomainSelectElements();
    if (refreshOverview) {
      loadDistillOverview().catch(() => {});
    }
  }

  function syncSingleNoteExpanded() {
    const sel = $("singlePerspectiveSelect");
    const noteEl = $("singleNoteInput");
    if (!noteEl) return;
    const isCustom = Boolean(sel && sel.value === "free_note");
    const expanded = isCustom || noteEl.value.includes("\n") || noteEl.value.trim().length > 40;
    noteEl.classList.toggle("is-expanded", expanded);
  }

  function updateNoteBoxByPerspective() {
    const sel = $("singlePerspectiveSelect");
    const noteEl = $("singleNoteInput");
    const labelEl = $("singleNoteLabel");
    if (!sel || !noteEl || !labelEl) return;
    const isCustom = sel.value === "free_note";
    noteEl.rows = isCustom ? 4 : 1;
    labelEl.textContent = isCustom ? t("capture.note_custom_label") : t("capture.note_label");
    noteEl.placeholder = isCustom ? t("capture.note_custom_placeholder") : t("capture.note_placeholder");
    syncSingleNoteExpanded();
  }

  function updateApiConnStatusBar() {
    const bar = $("apiConnStatusBar");
    const dot = $("apiConnDot");
    const txt = $("apiConnText");
    const btn = $("btnGoConfigApi");
    if (!bar || !dot || !txt || !btn) return;
    const s = state.settings || {};
    const llm = s.llm || {};
    const vlm = s.vlm || {};
    const llmReady = Boolean((llm.api_key || "").trim() && (llm.model || "").trim() && (llm.base_url || "").trim());
    const vlmReady = Boolean(vlm.enabled && (vlm.model || "").trim() && (vlm.base_url || "").trim() && ((vlm.api_key || "").trim() || (llm.api_key || "").trim()));
    if (llmReady) {
      bar.className = "api-status-bar ok";
      dot.className = "status-dot dot-ok";
      txt.textContent = t("distill.api_connected", {
        llm: llm.model,
        vlm: vlmReady ? t("distill.vlm_connected", { model: vlm.model }) : t("distill.vlm_unconfigured"),
      });
      btn.textContent = t("distill.btn_edit_api");
    } else {
      bar.className = "api-status-bar warn";
      dot.className = "status-dot dot-warn";
      txt.textContent = t("distill.api_disconnected");
      btn.textContent = t("distill.btn_go_config_api");
    }
  }

  function jumpToSettingsApiCard() {
    switchTab("settings");
    const card = $("settingsApiCard");
    if (card) {
      card.scrollIntoView({ behavior: "smooth", block: "center" });
      card.classList.remove("highlight-pulse");
      void card.offsetWidth;
      card.classList.add("highlight-pulse");
      clearTimeout(jumpToSettingsApiCard._timer);
      jumpToSettingsApiCard._timer = setTimeout(() => card.classList.remove("highlight-pulse"), 2400);
    }
    const targetInput = ($("setLlmBaseUrl").value || "").trim() ? $("setLlmApiKey") : $("setLlmBaseUrl");
    if (targetInput) setTimeout(() => targetInput.focus(), 180);
  }

  function formatGpuShortModel(name) {
    const raw = String(name || "").replace(/\s+/g, " ").trim();
    if (!raw) return "";
    const stripped = raw.replace(/^(?:NVIDIA\s+Corporation\s+|NVIDIA\s+GeForce\s+|NVIDIA\s+|GeForce\s+)/i, "").trim() || raw;
    return stripped.length > 18 ? stripped.slice(0, 17).trimEnd() + "…" : stripped;
  }

  function updateCpuLargeModelHint() {
    const hint = $("cpuLargeModelHint");
    const sel = $("setWhisperModel");
    if (!hint || !sel) return;
    const hw = state._lastHardware || {};
    const isCpuOnly = hw.gpu_present === false;
    const modelVal = String(sel.value || "").trim().toLowerCase();
    hint.classList.toggle("hidden", !(isCpuOnly && modelVal === "large-v3-turbo"));
  }

  function renderCudaInstallState(st) {
    const box = $("cudaInstallProgressBox");
    const fill = $("cudaInstallProgressFill");
    const stats = $("cudaInstallProgressStats");
    const detail = $("cudaInstallProgressDetail");
    const btn = $("btnInstallCudaRuntime");
    if (!box || !fill || !stats || !detail || !st) return;
    const status = String(st.status || "idle");
    const active = ["resolving", "downloading", "extracting", "verifying"].includes(status);
    const pct = Math.max(0, Math.min(100, Number(st.progress_pct || 0)));
    if (btn) {
      btn.disabled = active;
      btn.textContent = active ? t("settings.cuda_btn_installing") : t("settings.cuda_btn_install");
    }
    if (active || status === "error") {
      box.classList.remove("hidden");
      fill.classList.remove("indeterminate");
      fill.classList.toggle("danger", status === "error");
      fill.style.width = `${active ? Math.max(2, pct) : pct}%`;
      stats.textContent = `${pct}%`;
      detail.textContent = String(st.detail || st.error || "");
    } else if (status === "ready") {
      box.classList.add("hidden");
      fill.classList.remove("danger");
      fill.style.width = "100%";
    } else {
      box.classList.add("hidden");
    }
  }

  function renderCudaComputeBanner(hw) {
    const banner = $("cudaAccelBanner");
    const txt = $("cudaAccelText");
    const btn = $("btnInstallCudaRuntime");
    if (!banner || !txt || !btn || !hw) return;
    const missing = Boolean(
      hw.gpu_present && !hw.cuda_ready && (hw.cuda_runtime_missing || /cublas|cudnn|CUDA 12/i.test(String(hw.cuda_detail || hw.warning || "")))
    );
    if (hw.gpu_present && hw.effective_device === "cuda" && hw.cuda_ready) {
      const shortModel = String(hw.gpu_short_name || "").trim() || formatGpuShortModel(hw.gpu_name);
      banner.classList.remove("hidden");
      banner.classList.add("is-ready");
      txt.textContent = t("settings.cuda_ready_banner", { model: shortModel || "GPU" });
      btn.classList.add("hidden");
      const box = $("cudaInstallProgressBox");
      if (box && !state._cudaInstallActive) box.classList.add("hidden");
    } else if (missing) {
      banner.classList.remove("hidden", "is-ready");
      txt.textContent = t("settings.cuda_need_install", { name: hw.gpu_name || "NVIDIA GPU" });
      btn.classList.remove("hidden");
    } else {
      banner.classList.add("hidden");
      btn.classList.add("hidden");
    }
    updateCpuLargeModelHint();
  }

  function jumpToComputeSettings() {
    switchTab("settings");
    const card = $("settingsComputeCard");
    if (card && typeof card.scrollIntoView === "function") {
      card.scrollIntoView({ behavior: "smooth", block: "center" });
    }
    refreshCudaRuntimeStatus().catch(() => {});
  }

  function stopCudaInstallPolling() {
    if (state._cudaPollTimer) {
      clearTimeout(state._cudaPollTimer);
      state._cudaPollTimer = null;
    }
  }

  async function refreshCudaRuntimeStatus() {
    const data = await (await apiFetch("/api/system/cuda-runtime/status")).json();
    if (data.hardware) renderGpuChip(data.hardware);
    const st = data.state || {};
    state._cudaInstallActive = ["resolving", "downloading", "extracting", "verifying"].includes(String(st.status || ""));
    renderCudaInstallState(st);
    return data;
  }

  function startCudaInstallPolling() {
    stopCudaInstallPolling();
    const tick = async () => {
      try {
        const data = await refreshCudaRuntimeStatus();
        const st = data.state || {};
        const status = String(st.status || "idle");
        if (["resolving", "downloading", "extracting", "verifying"].includes(status)) {
          state._cudaPollTimer = setTimeout(tick, 500);
          return;
        }
        state._cudaInstallActive = false;
        if (status === "ready") {
          const shortModel = (data.hardware && (data.hardware.gpu_short_name || formatGpuShortModel(data.hardware.gpu_name))) || "CUDA";
          showToast(t("settings.cuda_install_ok", { model: shortModel }));
          await refreshStatus().catch(() => {});
        } else if (status === "error") {
          showToast(t("settings.cuda_install_failed", { msg: st.error || st.detail || "unknown" }), true);
        }
      } catch (err) {
        state._cudaInstallActive = false;
        showToast(formatErr(err), true);
      }
    };
    state._cudaPollTimer = setTimeout(tick, 400);
  }

  function renderGpuChip(hw) {
    state._lastHardware = hw;
    const gpuChip = $("chipGpu");
    if (!gpuChip || !hw) return;
    if (hw.gpu_present && hw.effective_device === "cuda") {
      const shortModel = String(hw.gpu_short_name || "").trim() || formatGpuShortModel(hw.gpu_name);
      gpuChip.textContent = shortModel ? t("topbar.gpu_cuda_model", { model: shortModel }) : t("topbar.gpu_cuda");
      gpuChip.title = t("topbar.gpu_tooltip_cuda", {
        name: hw.gpu_name || "CUDA GPU",
        free: hw.vram_free_mb || 0,
        total: hw.vram_total_mb || 0,
      });
      gpuChip.className = "chip chip-ok";
      gpuChip.removeAttribute("role");
      gpuChip.removeAttribute("tabindex");
    } else if (hw.gpu_present && (hw.cuda_runtime_missing || /cublas|CUDA 12/i.test(String(hw.cuda_detail || hw.warning || "")))) {
      gpuChip.textContent = t("topbar.gpu_cpu_upgradable");
      gpuChip.title = t("topbar.gpu_tooltip_cpu_fallback", {
        name: hw.gpu_name || "NVIDIA GPU",
      });
      gpuChip.className = "chip chip-warn chip-upgradable";
      gpuChip.setAttribute("role", "button");
      gpuChip.setAttribute("tabindex", "0");
    } else {
      gpuChip.textContent = t("topbar.gpu_cpu");
      gpuChip.title = t("topbar.gpu_tooltip_cpu", {
        detail: hw.cuda_detail || hw.gpu_name || "CPU",
      });
      gpuChip.className = "chip";
      gpuChip.removeAttribute("role");
      gpuChip.removeAttribute("tabindex");
    }
    renderCudaComputeBanner(hw);
  }

  function updateDouyinCapsuleUi(data) {
    state._lastDouyinAuth = data;
    const cap = $("btnDouyinCapsule");
    const dot = $("douyinCapsuleDot");
    const txt = $("douyinCapsuleText");
    const mDot = $("douyinModalDot");
    const mTxt = $("douyinModalStatusText");
    const loginBtn = $("btnDouyinLogin");
    if (data && data.logged_in) {
      cap.classList.add("is-ok");
      dot.className = "status-dot dot-ok";
      txt.textContent = t("topbar.douyin_logged_in");
      if (mDot) mDot.className = "status-dot dot-ok";
      if (mTxt) mTxt.textContent = t("modal.douyin_status_ok");
      if (loginBtn) loginBtn.textContent = t("modal.douyin_btn_relogin");
    } else {
      cap.classList.remove("is-ok");
      dot.className = "status-dot dot-warn";
      txt.textContent = t("topbar.douyin_guest");
      if (mDot) mDot.className = "status-dot dot-warn";
      if (mTxt) {
        mTxt.textContent = (data && data.verification_active)
          ? t("modal.douyin_status_verifying")
          : t("modal.douyin_status_guest");
      }
      if (loginBtn) loginBtn.textContent = t("modal.douyin_btn_login");
    }
  }

  async function refreshDouyinAuthStatus({ quiet = true } = {}) {
    try {
      const data = await (await apiFetch("/api/auth/douyin/status")).json();
      updateDouyinCapsuleUi(data);
      if (!quiet) {
        showToast(data.logged_in ? t("modal.douyin_status_ok") : (data.message || t("modal.douyin_status_guest")), !data.logged_in);
      }
    } catch (err) {
      if (!quiet) showToast(formatErr(err), true);
    }
  }

  function resolveYoutubeResumeContext(opts = {}) {
    if (opts && opts.disableAutoResume) return null;
    if (opts && opts.jobId) {
      const id = String(opts.jobId);
      const matchActive = state.activeJob && String(state.activeJob.job_id) === id;
      const gen = (opts && typeof opts.executionGen === "number")
        ? opts.executionGen
        : (matchActive && typeof state.activeJob.execution_gen === "number" ? state.activeJob.execution_gen : null);
      if (typeof gen !== "number") return null;
      return { kind: "job", id, executionGen: gen };
    }
    if (opts && opts.suspendedTaskId) {
      return { kind: "suspended", id: String(opts.suspendedTaskId) };
    }
    if (state.activeJob && state.activeJob.status === "paused_auth" && String(state.activeJob.platform || "").toLowerCase() === "youtube") {
      if (typeof state.activeJob.execution_gen !== "number") return null;
      return {
        kind: "job",
        id: String(state.activeJob.job_id),
        executionGen: state.activeJob.execution_gen,
      };
    }
    if (state.currentSuspendedTask && String(state.currentSuspendedTask.platform || "").toLowerCase() === "youtube") {
      return { kind: "suspended", id: String(state.currentSuspendedTask.task_id) };
    }
    if (
      state._lastYtAuth &&
      state._lastYtAuth.paused_youtube_job_id &&
      typeof state._lastYtAuth.paused_youtube_execution_gen === "number"
    ) {
      return {
        kind: "job",
        id: String(state._lastYtAuth.paused_youtube_job_id),
        executionGen: state._lastYtAuth.paused_youtube_execution_gen,
      };
    }
    return null;
  }

  function hasPendingYoutubeResumeContext() {
    if (state._ytModalDisableAutoResume) return false;
    if (state._ytModalResumeCtx && state._ytModalResumeCtx.id) return true;
    return Boolean(resolveYoutubeResumeContext());
  }

  const YT_COOKIES_EXT_URL = "https://chromewebstore.google.com/detail/get-cookiestxt-locally/cclelndahbckbenkjhflpdbgdldlbecc";

  function syncYtAuthBusyUi() {
    const busy = Boolean(state._ytAuthBusy);
    ["btnOpenYtBrowserLogin", "btnSyncYtBrowserLogin", "btnCloseYtBrowserLogin", "btnUploadYtCookies"].forEach((id) => {
      const el = $(id);
      if (el) el.disabled = busy;
    });
    const clearBtn = $("btnClearYtCookies");
    if (clearBtn) {
      const data = state._lastYtAuth || {};
      const canClear = Boolean(data.has_cookies || data.has_browser_profile || data.browser_open || data.can_clear_auth);
      clearBtn.disabled = busy || !canClear;
    }
  }

  function updateYoutubeCapsuleUi(data) {
    state._lastYtAuth = data;
    const cap = $("btnYoutubeCapsule");
    const dot = $("youtubeCapsuleDot");
    const txt = $("youtubeCapsuleText");
    const cDot = $("ytCookiesDot");
    const cTxt = $("ytCookiesStatusText");
    const syncBtn = $("btnSyncYtBrowserLogin");
    const uploadBtn = $("btnUploadYtCookies");
    const closeBrowserBtn = $("btnCloseYtBrowserLogin");
    const passkeyBar = $("ytPasskeyBypassBar");
    const skipBtn = $("btnYtSkipLoginRetry");
    const health = String((data && data.cookie_health) || "unknown");
    const verify = String((data && data.platform_verification_state) || "clear");
    const pendingResume = hasPendingYoutubeResumeContext();
    const browserOpen = Boolean(data && data.browser_open);

    if (syncBtn) {
      syncBtn.textContent = pendingResume
        ? t("modal.yt_btn_sync_and_resume")
        : t("modal.yt_btn_sync_browser");
    }
    if (uploadBtn) {
      uploadBtn.textContent = pendingResume
        ? t("modal.yt_btn_upload_and_resume")
        : t("modal.yt_btn_upload");
    }
    if (passkeyBar) {
      passkeyBar.classList.toggle("hidden", !(browserOpen || state._ytShowPasskeyHint));
    }
    if (closeBrowserBtn) {
      closeBrowserBtn.classList.toggle("hidden", !browserOpen);
    }
    if (skipBtn) {
      skipBtn.classList.toggle("hidden", !pendingResume);
    }
    syncYtAuthBusyUi();

    if (health === "expired") {
      cap.classList.remove("is-ok");
      dot.className = "status-dot dot-warn";
      txt.textContent = t("topbar.youtube_warn_expired");
      if (cDot) cDot.className = "status-dot dot-warn";
      if (cTxt) cTxt.textContent = t("modal.yt_cookies_expired");
      return;
    }
    if (verify === "required") {
      cap.classList.remove("is-ok");
      dot.className = "status-dot dot-warn";
      txt.textContent = t("topbar.youtube_warn_verify");
      if (cDot) cDot.className = "status-dot dot-warn";
      if (cTxt) cTxt.textContent = t("modal.yt_verify_required");
      return;
    }
    if (data && data.has_cookies) {
      cap.classList.add("is-ok");
      dot.className = "status-dot dot-ok";
      txt.textContent = t("topbar.youtube_cookies");
      if (cDot) cDot.className = "status-dot dot-ok";
      if (cTxt) {
        cTxt.textContent = t("modal.yt_cookies_loaded", {
          count: data.cookies_count || 0,
          time: data.updated_at || "",
        });
      }
    } else {
      cap.classList.remove("is-ok");
      dot.className = "status-dot dot-info";
      txt.textContent = t("topbar.youtube_direct");
      if (cDot) cDot.className = "status-dot dot-info";
      if (cTxt) cTxt.textContent = t("modal.yt_cookies_none");
    }
  }

  async function refreshYoutubeAuthStatus() {
    try {
      const data = await (await apiFetch("/api/auth/youtube/status")).json();
      updateYoutubeCapsuleUi(data);
      if ($("ytModalProxyInput") && !$("ytModalProxyInput").matches(":focus")) {
        $("ytModalProxyInput").value = data.proxy_masked || "";
      }
    } catch (_) {}
  }

  async function detectProxyIntoInput(inputId, hintId = "") {
    const hintEl = hintId ? $(hintId) : null;
    try {
      const data = await (await apiFetch("/api/system/detect_proxy")).json();
      if (data.found && data.proxy_url) {
        $(inputId).value = data.proxy_url;
        const okMsg = data.message || data.proxy_url;
        if (hintEl) {
          hintEl.textContent = okMsg;
          hintEl.className = "field-hint text-ok";
        }
        showToast(okMsg);
      } else {
        const missMsg = data.message || "No system proxy detected.";
        if (hintEl) {
          hintEl.textContent = missMsg;
          hintEl.className = "field-hint text-warn";
        }
        showToast(missMsg, true);
      }
    } catch (err) {
      const errMsg = formatErr(err);
      if (hintEl) {
        hintEl.textContent = errMsg;
        hintEl.className = "field-hint text-danger";
      }
      showToast(errMsg, true);
    }
  }

  function setCapturePane(paneKey) {
    const isSingle = paneKey !== "creator";
    $("segCaptureSingle").classList.toggle("active", isSingle);
    $("segCaptureCreator").classList.toggle("active", !isSingle);
    $("capturePaneSingle").classList.toggle("active", isSingle);
    $("capturePaneCreator").classList.toggle("active", !isSingle);
  }

  function setDistillPane(modeKey, persist = false) {
    const isCopy = modeKey !== "api_auto";
    $("segDistillCopy").classList.toggle("active", isCopy);
    $("segDistillApi").classList.toggle("active", !isCopy);
    $("distillPaneCopy").classList.toggle("active", isCopy);
    $("distillPaneApi").classList.toggle("active", !isCopy);
    if (persist) {
      try { localStorage.setItem("yb_distill_mode", isCopy ? "copy_prompt" : "api_auto"); } catch (_) {}
      apiFetch("/api/settings", {
        method: "PUT",
        body: { preferred_distill_mode: isCopy ? "copy_prompt" : "api_auto" },
      }).catch(() => {});
    }
  }

  function populateSelectors() {
    const vis = visibleDomains();
    let savedSlug = state.activeDomain || "";
    if (!savedSlug) {
      try { savedSlug = localStorage.getItem("yb_active_domain") || ""; } catch (_) {}
    }
    const optsHtml = vis.map((d) => `<option value="${escapeHtml(d.slug)}">${escapeHtml(displayDomainLabel(d))}</option>`).join("");
    ["activeDomainSelect", "distillDomainMirror", "libraryDomainSelect"].forEach((id) => {
      if ($(id)) $(id).innerHTML = optsHtml;
    });
    if (savedSlug && vis.some((d) => d.slug === savedSlug)) {
      state.activeDomain = savedSlug;
    } else if (vis.length) {
      state.activeDomain = vis[0].slug;
    }
    syncDomainSelectElements();

    const prevPersp = $("singlePerspectiveSelect").value;
    const prevDistillPersp = $("distillPerspectiveSelect").value;
    const primaryPersp = state.perspectives.filter((p) => p.primary !== false);
    const perspList = primaryPersp.length ? primaryPersp : state.perspectives;
    const perspHtml = perspList.map((p) => {
      const label = state.lang === "en" ? (p.label_en || p.label) : p.label;
      return `<option value="${escapeHtml(p.id)}">${escapeHtml(label)}</option>`;
    }).join("");
    $("singlePerspectiveSelect").innerHTML = perspHtml;
    $("distillPerspectiveSelect").innerHTML = perspHtml;
    if ($("copySinglePerspectiveSelect")) $("copySinglePerspectiveSelect").innerHTML = perspHtml;
    if (prevPersp && [...$("singlePerspectiveSelect").options].some((o) => o.value === prevPersp)) {
      $("singlePerspectiveSelect").value = prevPersp;
    }
    if (prevDistillPersp && [...$("distillPerspectiveSelect").options].some((o) => o.value === prevDistillPersp)) {
      $("distillPerspectiveSelect").value = prevDistillPersp;
    }

    $("newDomainLens").innerHTML = state.lenses.map((l) => {
      const name = state.lang === "en" ? (l.name_en || l.name) : l.name;
      return `<option value="${escapeHtml(l.lens_id)}">${escapeHtml(name)}</option>`;
    }).join("");
  }

  function fillSettingsForm() {
    const s = state.settings;
    if (!s) return;
    $("setCorpusDir").value = s.paths.corpus_library_dir || "";
    $("setArchiveDir").value = s.paths.media_archive_dir || "";
    $("setCacheDir").value = s.paths.model_cache_dir || "";
    $("setYtProxy").value = s.network.youtube_proxy || "";
    $("setLlmProxy").value = s.network.llm_proxy || "";
    $("setModelMirror").value = s.network.model_mirror || "hf-mirror";
    $("setWhisperModel").value = s.compute.whisper_model || "large-v3-turbo";
    $("setDeviceMode").value = s.compute.device_mode || "auto";
    $("setAsrLang").value = s.compute.asr_language || "auto";
    $("setOutputLang").value = s.compute.output_language || "zh-CN";
    $("setLlmBaseUrl").value = s.llm.base_url || "";
    $("setLlmModel").value = s.llm.model || "";
    $("setLlmApiKey").value = s.llm.api_key || "";
    $("setVlmEnabled").value = String(Boolean(s.vlm.enabled));
    $("setVlmBaseUrl").value = s.vlm.base_url || "";
    $("setVlmModel").value = s.vlm.model || "";
    $("setVlmApiKey").value = s.vlm.api_key || "";
  }

  function openOnboardingModal() {
    const s = state.settings || {};
    $("onboardCorpusDir").value = (s.paths && s.paths.corpus_library_dir) || "";
    $("onboardYtProxy").value = (s.network && s.network.youtube_proxy) || "";
    $("onboardDistillMode").value = s.preferred_distill_mode || "copy_prompt";
    if ($("onboardOutputLang")) {
      $("onboardOutputLang").value = state.lang === "en" ? "en" : ((s.compute && s.compute.output_language) || "zh-CN");
    }
    $("onboardingModal").classList.remove("hidden");
  }

  function updateSuspendedBanner(sus) {
    const banner = $("suspendedBanner");
    const metaEl = $("suspendedBannerMeta");
    const verifyBtn = $("btnBannerVerify");
    if (!sus || !sus.task_id) {
      state.currentSuspendedTaskId = "";
      state.currentSuspendedTask = null;
      if (metaEl) {
        metaEl.textContent = "";
        metaEl.classList.add("hidden");
      }
      if (verifyBtn) verifyBtn.textContent = t("capture.banner_open_verify");
      banner.classList.add("hidden");
      return;
    }
    state.currentSuspendedTaskId = String(sus.task_id);
    state.currentSuspendedTask = sus;
    const plat = String(sus.platform || "").toLowerCase();
    const platLabel = plat === "youtube"
      ? t("platform.youtube")
      : (plat === "douyin" ? t("platform.douyin") : (plat || "-"));
    const cursor = sus.cursor || {};
    const payload = sus.payload || {};
    const done = Array.isArray(cursor.completed_item_ids) ? cursor.completed_item_ids.length : 0;
    const total = Array.isArray(cursor.discovered_works) ? cursor.discovered_works.length : 0;
    const progressHint = total > 0 ? ` (${done}/${total})` : "";
    const headlineKey = plat === "youtube"
      ? "capture.banner_verify_youtube"
      : (plat === "douyin" ? "capture.banner_verify_douyin" : "capture.banner_verify");
    $("suspendedBannerText").textContent = `${t(headlineKey, { platform: platLabel })}${progressHint}`;

    const target = String(
      cursor.canonical_url || cursor.creator_url || payload.url || payload.creator_slug || payload.item_id || ""
    ).trim();
    const reason = String(sus.suspend_reason || "").trim();
    const metaParts = [];
    if (target) metaParts.push(t("capture.banner_meta_target", { target }));
    if (reason) metaParts.push(t("capture.banner_meta_reason", { reason }));
    if (metaEl) {
      if (metaParts.length > 0) {
        metaEl.textContent = metaParts.join(" | ");
        metaEl.classList.remove("hidden");
      } else {
        metaEl.textContent = "";
        metaEl.classList.add("hidden");
      }
    }
    if (verifyBtn) {
      verifyBtn.textContent = plat === "youtube"
        ? t("capture.banner_open_verify_yt")
        : t("capture.banner_open_verify");
    }
    banner.classList.remove("hidden");
  }

  function renderTaskProgressFromRuntime(task) {
    if (!task) return;
    state._lastTask = task;
    const running = task.status === "running";
    const stopBtn = $("btnStopTask");
    stopBtn.classList.toggle("hidden", !running);
    const localMsg = formatTaskMessage(task);
    $("captureStatusText").textContent = `${t("capture.status_prefix")}${localMsg}`;

    const sBox = $("singleProgressBox");
    const cBox = $("creatorProgressBox");
    const isWhisperDl = Boolean(task.whisper_downloading);

    if (running && task.task_kind === "single_capture") {
      sBox.classList.remove("hidden");
      const activePct = Math.max(0, Math.min(99, Number(task.active_item_progress_pct || 0)));
      const tot = Number(task.total || 0);
      const cur = Math.max(0, Number(task.current || 0));
      const fill = $("singleProgressFill");
      if (activePct > 0) {
        $("singleProgressStats").textContent = `${activePct}%`;
        fill.classList.remove("indeterminate");
        fill.style.width = `${activePct}%`;
      } else if (tot > 0 && cur > 0) {
        const pct = Math.min(99, Math.round((Math.min(tot, cur) / tot) * 100));
        $("singleProgressStats").textContent = `${Math.min(tot, cur)} / ${tot} (${pct}%)`;
        fill.classList.remove("indeterminate");
        fill.style.width = `${pct}%`;
      } else {
        $("singleProgressStats").textContent = "...";
        fill.style.width = "";
        fill.classList.add("indeterminate");
      }
      $("singleProgressDetail").textContent = String(task.active_item_detail || localMsg);
      $("singleWhisperDlAlert").classList.toggle("hidden", !isWhisperDl);
    } else if (!running && task.task_kind !== "single_capture") {
      $("singleWhisperDlAlert").classList.add("hidden");
    }

    if (running && task.task_kind === "creator_harvest") {
      cBox.classList.remove("hidden");
      const tot = Number(task.total || 0);
      const cur = Number(task.current || 0);
      const activePct = Math.max(0, Math.min(99, Number(task.active_item_progress_pct || 0)));
      const fill = $("creatorProgressFill");
      if (tot > 0) {
        const smoothPct = Math.min(99, Math.round(((cur + activePct / 100) / tot) * 100));
        $("creatorProgressStats").textContent = `${Math.min(tot, cur)} / ${tot} (${smoothPct}%)`;
        fill.classList.remove("indeterminate");
        fill.style.width = `${smoothPct}%`;
      } else {
        $("creatorProgressStats").textContent = "...";
        fill.style.width = "";
        fill.classList.add("indeterminate");
      }
      const liveDetail = String(task.active_item_detail || "");
      const detailSuffix = (state.lang !== "en" && task.detail) ? ` · ${task.detail}` : "";
      $("creatorProgressDetail").textContent = liveDetail ? `${localMsg} · ${liveDetail}` : `${localMsg}${detailSuffix}`;
      $("creatorWhisperDlAlert").classList.toggle("hidden", !isWhisperDl);
    } else if (!running) {
      $("creatorWhisperDlAlert").classList.add("hidden");
    }

    if (running && task.task_kind === "batch_distill") {
      const totC = Number(task.total || 0);
      const curC = Number(task.current || 0);
      const totB = Number(task.sub_total || 0);
      const doneB = Number(task.sub_current || 0);
      const rawPct = totC > 0 ? Math.round((((Math.max(1, curC) - 1) + (totB > 0 ? doneB / totB : 0)) / totC) * 100) : 0;
      const pct = Math.min(99, Math.max(0, rawPct));
      renderBatchProgress({
        title: t("distill.progress_title"),
        completed: doneB,
        total: totB,
        costUsd: task.cost_usd || 0,
        detail: localMsg,
        overridePct: totC > 0 ? pct : null,
        badgeText: t("distill.badge_running"),
      });
    }
  }

  function startTaskPolling() {
    if (state.pollActive) return;
    state.pollActive = true;
    const myToken = ++state.pollToken;
    const tick = async () => {
      if (!state.pollActive || myToken !== state.pollToken) return;
      if (!state.pollInFlight) {
        state.pollInFlight = true;
        try {
          await refreshStatus(myToken);
        } catch (_) {
        } finally {
          state.pollInFlight = false;
        }
      }
      if (state.pollActive && myToken === state.pollToken) {
        state.pollTimer = setTimeout(tick, 700);
      }
    };
    state.pollTimer = setTimeout(tick, 700);
  }

  function stopTaskPolling() {
    state.pollActive = false;
    state.pollToken += 1;
    if (state.pollTimer) {
      clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
  }

  async function refreshStatus(expectedPollToken = null) {
    const reqSeq = ++state.statusReqSeq;
    const data = await (await apiFetch("/api/system/status")).json();
    if (expectedPollToken !== null && (!state.pollActive || expectedPollToken !== state.pollToken)) {
      return;
    }
    if (reqSeq < state.lastAppliedReqSeq) return;
    const task = data.task || {};
    const taskGen = Number(task.generation ?? -1);
    if (taskGen >= 0 && state.lastAppliedTaskGen >= 0 && taskGen < state.lastAppliedTaskGen) {
      return;
    }
    state.lastAppliedReqSeq = reqSeq;
    if (taskGen >= 0) state.lastAppliedTaskGen = taskGen;
    renderGpuChip(data.hardware);
    state.vlmEnabled = Boolean(data.vlm_enabled);
    renderTaskProgressFromRuntime(task);
    updateSuspendedBanner(data.suspended_task || null);
    updateSingleVlmWarning();
  }

  function updateSingleVlmWarning() {
    const sel = $("distillWorkSelect");
    const warn = $("singleVlmWarn");
    if (!sel || !warn) return;
    const opt = sel.options[sel.selectedIndex];
    const ctype = opt ? (opt.getAttribute("data-ctype") || "") : "";
    warn.classList.toggle("hidden", !(ctype === "visual_only" && !state.vlmEnabled));
  }

  async function loadSettings() {
    const data = await (await apiFetch("/api/settings")).json();
    state.settings = data.settings;
    state.lenses = data.lenses || [];
    state.perspectives = data.perspectives || [];

    let initLang = "";
    try { initLang = localStorage.getItem("yb_ui_lang") || ""; } catch (_) {}
    const onboardDone = Boolean(state.settings.onboarding_done || state.settings.wizard_completed);
    if (!initLang) {
      if (!onboardDone && typeof navigator !== "undefined" && navigator.language) {
        initLang = String(navigator.language).toLowerCase().startsWith("zh") ? "zh-CN" : "en";
      } else {
        initLang = state.settings.ui_language || "zh-CN";
      }
    }
    state.lang = initLang === "en" ? "en" : "zh-CN";

    fillSettingsForm();
    applyI18n();

    let savedMode = state.settings.preferred_distill_mode || "";
    if (!savedMode) {
      try { savedMode = localStorage.getItem("yb_distill_mode") || ""; } catch (_) {}
    }
    setDistillPane(savedMode || "copy_prompt", false);

    if (!onboardDone) {
      openOnboardingModal();
      if ($("onboardOutputLang")) $("onboardOutputLang").value = state.lang === "en" ? "en" : "zh-CN";
    }
  }

  async function loadDistillOverview() {
    const domain = state.activeDomain || $("activeDomainSelect").value;
    if (!domain) return;
    syncDomainSelectElements();
    try {
      const data = await (await apiFetch(`/api/distill/overview?domain=${encodeURIComponent(domain)}`)).json();
      $("statPendingWorks").textContent = t("distill.unit_items", { n: data.pending_works_count || 0 });
      $("statCreatorsToFuse").textContent = t("distill.unit_creators", { n: data.creators_to_fuse_count || 0 });
      const creators = data.creators || [];
      $("statCreatorsTotal").textContent = t("distill.unit_creators", { n: creators.length });

      const sel = $("batchCreatorSelect");
      sel.innerHTML =
        `<option value="">${escapeHtml(t("distill.auto_select"))}</option>` +
        creators
          .map(
            (c) =>
              `<option value="${escapeHtml(c.creator_slug)}">${escapeHtml(c.creator_slug)} (${c.ready_count})</option>`
          )
          .join("");

      const singles = data.singles || [];
      state.distillSingles = singles;
      const singleOptsHtml = !singles.length
        ? `<option value="">${escapeHtml(t("distill.no_singles"))}</option>`
        : singles
            .map((it) => {
              const cLabel = t(`ctype.${it.content_type || "speech_standard"}`);
              const doneMark = it.has_distilled ? " · OK" : "";
              return `<option value="${escapeHtml(it.work_uid)}" data-ctype="${escapeHtml(it.content_type)}">${escapeHtml(it.title)} | ${escapeHtml(cLabel)}${doneMark}</option>`;
            })
            .join("");
      $("distillWorkSelect").innerHTML = singleOptsHtml;
      if ($("copySingleWorkSelect")) $("copySingleWorkSelect").innerHTML = singleOptsHtml;
      updateSingleVlmWarning();

      const incJobs = data.incomplete_jobs || [];
      const corruptJobs = data.corrupt_jobs || [];
      const incBanner = $("incompleteJobBanner");
      if (corruptJobs.length) {
        state.incompleteJob = null;
        $("incompleteJobText").textContent = t("distill.corrupt_jobs", { n: corruptJobs.length, file: corruptJobs[0].file });
        incBanner.classList.remove("hidden");
      } else if (incJobs.length) {
        state.incompleteJob = incJobs[0];
        $("incompleteJobText").textContent =
          `${t("distill.btn_resume_batch")} (${state.incompleteJob.completed_batches}/${state.incompleteJob.total_batches})`;
        incBanner.classList.remove("hidden");
      } else {
        state.incompleteJob = null;
        incBanner.classList.add("hidden");
      }
    } catch (err) {
      showToast(formatErr(err), true);
    }
  }

  function renderBatchProgress({ title, completed, total, costUsd, detail, stateClass = "", badgeText = "", overridePct = null }) {
    const box = $("batchProgressBox");
    box.classList.remove("hidden");
    $("batchProgressTitle").textContent = title;
    $("batchProgressStats").textContent = `${completed} / ${total} · $${Number(costUsd || 0).toFixed(4)}`;
    const rawPct = overridePct !== null ? overridePct : (total > 0 ? Math.round((completed / total) * 100) : 0);
    const pct = stateClass === "ok" ? Math.min(100, Math.max(0, rawPct)) : Math.min(99, Math.max(0, rawPct));
    const fill = $("batchProgressFill");
    fill.style.width = `${pct}%`;
    fill.className = stateClass ? `progress-fill ${stateClass}` : "progress-fill";
    $("batchProgressDetail").textContent = detail;
    if (badgeText) {
      const badge = $("batchJobStateBadge");
      badge.textContent = badgeText;
      badge.className = stateClass === "danger" ? "badge danger" : stateClass === "ok" ? "badge ok" : "badge pending";
    }
  }

  const TERMINAL_JOB_STATUSES = new Set(["completed", "completed_with_issues", "failed_fatal", "cancelled"]);

  function renderJobReport(job, items = null) {
    const card = $("batchReportCard");
    if (!card || !job) return;
    const prevJobId = state.activeJobId;
    if (prevJobId && prevJobId !== job.job_id) {
      // M02: Stop prior job poll and invalidate any in-flight detail/pagination/filter request
      stopJobPolling();
      state.jobDetailReqGen += 1;
      if (state.jobDetailAbort) {
        try { state.jobDetailAbort.abort(); } catch (_) {}
        state.jobDetailAbort = null;
      }
      state.jobDetailPage = 1;
    }
    state.activeJobId = job.job_id;
    state.activeJob = job;
    if (Array.isArray(items)) state.activeJobItems = items;
    card.classList.remove("hidden");
    $("creatorProgressBox").classList.remove("hidden");

    const st = String(job.status || "queued");
    const badge = $("batchReportStatusBadge");
    badge.textContent = t(`batch.status_${st}`);
    badge.className = st === "completed"
      ? "badge ok"
      : (st === "failed_fatal" || st === "paused_circuit_breaker" ? "badge danger" : "badge pending");

    const tot = Number(job.total_discovered || 0);
    const okN = Number(job.succeeded_count || 0);
    const skipEx = Number(job.skipped_existing_count || 0);
    const skipPerm = Number(job.skipped_permanent_count || 0);
    const failRet = Number(job.failed_retryable_count || 0);
    const done = okN + skipEx + skipPerm + failRet + Number(job.failed_fatal_count || 0) + Number(job.cancelled_count || 0);

    $("kpiTotalDiscovered").textContent = String(tot);
    $("kpiSucceeded").textContent = String(okN);
    $("kpiSkippedExisting").textContent = String(skipEx);
    $("kpiSkippedPermanent").textContent = String(skipPerm);
    $("kpiFailedRetryable").textContent = String(failRet);

    const harvestStatusEl = $("creatorHarvestStatus");
    if (harvestStatusEl) {
      if (st === "queued" || st === "discovering") {
        harvestStatusEl.textContent = t("capture.harvest_scanning");
      } else if (st === "running") {
        harvestStatusEl.textContent = tot > 0
          ? t("capture.harvest_consuming", { cur: Math.min(tot, done + 1), tot })
          : t("batch.status_running");
      } else if (st === "completed") {
        harvestStatusEl.textContent = t("capture.harvest_done", { n: okN });
      } else if (st === "completed_with_issues") {
        harvestStatusEl.textContent = t("capture.harvest_done_issues", {
          ok: okN,
          fail: failRet + Number(job.failed_fatal_count || 0),
        });
      } else if (st === "cancelled") {
        harvestStatusEl.textContent = t("capture.harvest_cancelled");
      } else if (st === "failed_fatal") {
        harvestStatusEl.textContent = t("capture.harvest_fatal");
      } else if (["paused_user", "paused_auth", "paused_circuit_breaker", "interrupted", "pausing"].includes(st)) {
        harvestStatusEl.textContent = t("capture.harvest_paused", { msg: t(`batch.status_${st}`) });
      }
    }

    const cFill = $("creatorProgressFill");
    const activeItemPct = Math.max(0, Math.min(99, Number(job.active_item_progress_pct || 0)));
    const activeItemDetail = String(job.active_item_detail || "").trim();
    if (st === "discovering" || st === "queued") {
      $("creatorProgressStats").textContent = `${tot}`;
      cFill.style.width = "";
      cFill.classList.add("indeterminate");
      $("creatorProgressDetail").textContent = t("batch.progress_discovering", {
        tot,
        ins: Number(job.page_inserted_count || 0),
        dup: Number(job.page_duplicate_count || 0),
      });
    } else if (tot > 0) {
      const pct = TERMINAL_JOB_STATUSES.has(st)
        ? Math.min(100, Math.round((done / tot) * 100))
        : Math.min(99, Math.round(((done + (st === "running" ? activeItemPct / 100 : 0)) / tot) * 100));
      $("creatorProgressStats").textContent = `${done} / ${tot} (${pct}%)`;
      cFill.classList.remove("indeterminate");
      cFill.style.width = `${pct}%`;
      let detailLine = t("batch.progress_running", {
        done,
        tot,
        ok: okN,
        skip: skipEx + skipPerm,
        fail: failRet + Number(job.failed_fatal_count || 0),
      });
      if (st === "running") {
        const runningItem = (state.activeJobItems || []).find((it) => it && it.status === "running" && it.last_stage);
        const liveStage = String(job.active_item_stage || (runningItem ? runningItem.last_stage : "") || "");
        if (activeItemDetail) {
          detailLine += ` · ${activeItemDetail}`;
        } else if (liveStage) {
          const stKey = `stage.${liveStage}`;
          const dict = (window.YB_I18N && window.YB_I18N[state.lang]) || {};
          if (dict[stKey]) {
            const curModel = String(job.active_model_id || (state.settings && state.settings.compute && state.settings.compute.whisper_model) || "");
            detailLine += ` · ${t(stKey, { model: curModel })}`;
          }
        }
        const dlAlert = $("creatorWhisperDlAlert");
        if (dlAlert) dlAlert.classList.toggle("hidden", liveStage !== "whisper_downloading");
      } else {
        const dlAlert = $("creatorWhisperDlAlert");
        if (dlAlert) dlAlert.classList.add("hidden");
      }
      $("creatorProgressDetail").textContent = detailLine;
    } else if (TERMINAL_JOB_STATUSES.has(st)) {
      $("creatorProgressStats").textContent = `${done} / 0`;
      cFill.classList.remove("indeterminate");
      cFill.style.width = "100%";
      $("creatorProgressDetail").textContent = t("batch.progress_running", {
        done,
        tot: 0,
        ok: okN,
        skip: skipEx + skipPerm,
        fail: failRet + Number(job.failed_fatal_count || 0),
      });
    } else if (["paused_auth", "paused_user", "paused_circuit_breaker", "interrupted"].includes(st)) {
      $("creatorProgressStats").textContent = `${done}`;
      cFill.classList.remove("indeterminate");
      cFill.style.width = "0%";
      $("creatorProgressDetail").textContent = t("batch.progress_running", {
        done,
        tot: 0,
        ok: okN,
        skip: skipEx + skipPerm,
        fail: failRet + Number(job.failed_fatal_count || 0),
      });
    } else {
      $("creatorProgressStats").textContent = `${done}`;
      cFill.style.width = "";
      cFill.classList.add("indeterminate");
      $("creatorProgressDetail").textContent = t("batch.progress_running", {
        done,
        tot: 0,
        ok: okN,
        skip: skipEx + skipPerm,
        fail: failRet + Number(job.failed_fatal_count || 0),
      });
    }

    const active = !TERMINAL_JOB_STATUSES.has(st);
    // M06: Match backend JOB_ALLOWED_TRANSITIONS (queued cannot pause directly)
    $("btnJobPause").classList.toggle("hidden", !(st === "running" || st === "discovering"));
    $("btnJobResume").classList.toggle("hidden", !["paused_user", "paused_auth", "paused_circuit_breaker", "interrupted"].includes(st));
    $("btnJobCancel").classList.toggle("hidden", !active);
    $("btnJobArchive").classList.toggle("hidden", active || Boolean(job.archived));
    $("btnJobRetryFailed").classList.toggle("hidden", active || failRet <= 0);
    $("btnJobRebuildRemaining").classList.toggle("hidden", !["failed_fatal", "completed_with_issues"].includes(st));

    const alertBar = $("batchAlertBanner");
    const alertTxt = $("batchAlertText");
    const verifyTopBtn = $("btnJobVerifyAuth");
    const verifyBannerBtn = $("btnBatchBannerVerify");
    const isYtJob = String(job.platform || "").toLowerCase() === "youtube";
    const verifyLabel = isYtJob ? t("batch.btn_verify_yt") : t("batch.btn_verify_dy");
    if (verifyTopBtn) {
      verifyTopBtn.textContent = verifyLabel;
      verifyTopBtn.classList.toggle("hidden", st !== "paused_auth");
    }
    if (verifyBannerBtn) {
      verifyBannerBtn.textContent = verifyLabel;
      verifyBannerBtn.classList.toggle("hidden", st !== "paused_auth");
    }
    if (st === "paused_circuit_breaker") {
      alertTxt.textContent = t("batch.alert_cb");
      alertBar.classList.remove("hidden");
    } else if (st === "paused_auth") {
      alertTxt.textContent = t("batch.alert_auth");
      alertBar.classList.remove("hidden");
    } else if (st === "interrupted") {
      alertTxt.textContent = t("batch.alert_interrupted");
      alertBar.classList.remove("hidden");
    } else if (st === "failed_fatal") {
      alertTxt.textContent = t("batch.alert_fatal");
      alertBar.classList.remove("hidden");
    } else {
      alertBar.classList.add("hidden");
    }

    const toggleBtn = $("btnBatchToggleDetail");
    if (toggleBtn) {
      toggleBtn.textContent = state.jobDetailExpanded ? t("batch.btn_collapse_detail") : t("batch.btn_expand_detail");
    }
    if (state.jobDetailExpanded) renderBatchItemsDetail();
  }

  function renderBatchItemsDetail() {
    const panel = $("batchItemsDetailPanel");
    const tbody = $("batchItemsTableBody");
    const toggleBtn = $("btnBatchToggleDetail");
    if (!panel || !tbody) return;
    panel.classList.toggle("hidden", !state.jobDetailExpanded);
    if (toggleBtn) {
      toggleBtn.textContent = state.jobDetailExpanded ? t("batch.btn_collapse_detail") : t("batch.btn_expand_detail");
    }
    if (!state.jobDetailExpanded) return;
    const filt = state.jobDetailFilter || "all";
    const rows = state.activeJobItems || [];
    const total = Number(state.jobDetailTotal || rows.length || 0);
    const totalPages = Math.max(1, Math.ceil(total / state.jobDetailLimit));
    const curPage = Math.min(totalPages, Math.max(1, Number(state.jobDetailPage || 1)));
    const pageInfoEl = $("batchPageInfo");
    const prevBtn = $("btnBatchPrevPage");
    const nextBtn = $("btnBatchNextPage");
    if (pageInfoEl) pageInfoEl.textContent = t("batch.page_info", { page: curPage, pages: totalPages, total });
    if (prevBtn) prevBtn.disabled = curPage <= 1;
    if (nextBtn) nextBtn.disabled = curPage >= totalPages;
    if (!rows.length) {
      tbody.innerHTML = `<tr><td colspan="5" class="empty-row">${escapeHtml(t("batch.empty_detail"))}</td></tr>`;
      return;
    }
    const parentTerminal = Boolean(state.activeJob && TERMINAL_JOB_STATUSES.has(state.activeJob.status));
    tbody.innerHTML = rows.map((r) => {
      const dbadge = formatDeliveryBadge(r, { source: "batch" });
      const reason = formatErrorReason(r.error_code, r.error_message);
      const canRetry = parentTerminal && ["failed_retryable", "failed_fatal", "interrupted"].includes(r.status);
      return `
        <tr>
          <td>${escapeHtml(r.title || r.item_id)}</td>
          <td><span class="badge">${escapeHtml(t(`batch.item_${r.status}`))}</span></td>
          <td><span class="${dbadge.cls}">${escapeHtml(dbadge.text)}</span></td>
          <td class="muted">${escapeHtml(reason || "-")}</td>
          <td>${canRetry ? `<button class="btn btn-secondary btn-sm" data-batch-retry-uid="${escapeHtml(r.work_uid)}" type="button">${escapeHtml(t("capture.action_retry"))}</button>` : "-"}</td>
        </tr>
      `;
    }).join("");
    tbody.querySelectorAll("[data-batch-retry-uid]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const uid = btn.getAttribute("data-batch-retry-uid");
        await triggerRetrySingleItem(uid);
      });
    });
  }

  function stopJobPolling() {
    state.jobPollGen += 1;
    if (state.jobPollTimer) {
      clearTimeout(state.jobPollTimer);
      state.jobPollTimer = null;
    }
    if (state.jobPollAbort) {
      try { state.jobPollAbort.abort(); } catch (_) {}
      state.jobPollAbort = null;
    }
  }

  async function fetchJobDetailPage(jobId, page = 1, filter = state.jobDetailFilter, signal = undefined) {
    const safePage = Math.max(1, Number(page || 1));
    const stParam = filter && filter !== "all" ? `&status=${encodeURIComponent(filter)}` : "";
    const resp = await apiFetch(
      `/api/jobs/${encodeURIComponent(jobId)}?page=${safePage}&limit=${state.jobDetailLimit}${stParam}`,
      signal ? { signal } : {}
    );
    return resp.json();
  }

  async function fetchAndApplyActiveJobDetail(jobId, page, filter) {
    if (!jobId) return;
    state.jobDetailReqGen += 1;
    const myGen = state.jobDetailReqGen;
    if (state.jobDetailAbort) {
      try { state.jobDetailAbort.abort(); } catch (_) {}
      state.jobDetailAbort = null;
    }
    const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    state.jobDetailAbort = ctrl;
    const targetPage = Math.max(1, Number(page || 1));
    const targetFilter = filter || "all";
    try {
      const detail = await fetchJobDetailPage(jobId, targetPage, targetFilter, ctrl ? ctrl.signal : undefined);
      if (
        myGen !== state.jobDetailReqGen ||
        state.activeJobId !== jobId ||
        Number(state.jobDetailPage || 1) !== targetPage ||
        (state.jobDetailFilter || "all") !== targetFilter
      ) {
        return;
      }
      state.jobDetailTotal = Number(detail.filtered_total !== undefined ? detail.filtered_total : (detail.total || 0));
      state.activeJobItems = detail.items || [];
      renderBatchItemsDetail();
    } catch (err) {
      if (err && err.name === "AbortError") return;
      if (myGen === state.jobDetailReqGen) showToast(formatErr(err), true);
    } finally {
      if (state.jobDetailAbort === ctrl) state.jobDetailAbort = null;
    }
  }

  async function pollJobStatus(jobId) {
    stopJobPolling();
    if (!jobId) return;
    const myGen = state.jobPollGen;
    const pollPage = Math.max(1, Number(state.jobDetailPage || 1));
    const pollFilter = state.jobDetailFilter || "all";
    const pollDetailGen = state.jobDetailReqGen;
    const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    state.jobPollAbort = ctrl;
    try {
      const data = await fetchJobDetailPage(jobId, pollPage, pollFilter, ctrl ? ctrl.signal : undefined);
      // M02: Drop entire stale response if polling generation moved or activeJobId switched to another job
      if (myGen !== state.jobPollGen || (state.activeJobId && state.activeJobId !== jobId)) return;
      const job = data.job;
      if (!job || job.job_id !== jobId) return;
      state.jobPollFailCount = 0;
      const detailStillFresh = (
        pollDetailGen === state.jobDetailReqGen &&
        state.activeJobId === jobId &&
        Math.max(1, Number(state.jobDetailPage || 1)) === pollPage &&
        (state.jobDetailFilter || "all") === pollFilter
      );
      if (detailStillFresh) {
        state.jobDetailTotal = Number(data.filtered_total !== undefined ? data.filtered_total : (data.total || 0));
        renderJobReport(job, data.items || []);
      } else {
        // User switched page/filter while this poll was in flight: update summary only, never overwrite newer rows (M02).
        renderJobReport(job);
      }
      if (!TERMINAL_JOB_STATUSES.has(job.status) && !["paused_user", "paused_auth", "paused_circuit_breaker", "interrupted"].includes(job.status)) {
        state.jobPollTimer = setTimeout(() => pollJobStatus(jobId), 1000);
      } else {
        await loadItems();
        await loadDistillOverview();
        if (job.status === "completed") {
          $("creatorHarvestStatus").textContent = t("capture.harvest_done", { n: job.succeeded_count || 0 });
        } else if (job.status === "completed_with_issues") {
          $("creatorHarvestStatus").textContent = t("capture.harvest_done_issues", {
            ok: job.succeeded_count || 0,
            fail: Number(job.failed_retryable_count || 0) + Number(job.failed_fatal_count || 0),
          });
        } else if (job.status === "cancelled") {
          $("creatorHarvestStatus").textContent = t("capture.harvest_cancelled");
        } else if (job.status === "failed_fatal") {
          $("creatorHarvestStatus").textContent = t("capture.harvest_fatal");
        } else if (["paused_user", "paused_auth", "paused_circuit_breaker", "interrupted"].includes(job.status)) {
          $("creatorHarvestStatus").textContent = t("capture.harvest_paused", { msg: t(`batch.status_${job.status}`) });
        }
      }
    } catch (err) {
      if (myGen !== state.jobPollGen || (err && err.name === "AbortError")) return;
      state.jobPollFailCount = (state.jobPollFailCount || 0) + 1;
      if (state.jobPollFailCount <= 3) {
        showToast(t("batch.poll_retry_warn", { n: state.jobPollFailCount }), true);
        state.jobPollTimer = setTimeout(() => pollJobStatus(jobId), 1500 * state.jobPollFailCount);
      } else {
        showToast(t("batch.poll_failed"), true);
      }
    } finally {
      if (state.jobPollAbort === ctrl) state.jobPollAbort = null;
    }
  }

  async function triggerRetrySingleItem(workUid) {
    if (!workUid) return;
    try {
      const resp = await apiFetch(`/api/items/${encodeURIComponent(workUid)}/retry`, { method: "POST" });
      const data = await resp.json();
      showToast(t("batch.item_retry_started"));
      if (data.job && data.job.job_id) {
        setCapturePane("creator");
        renderJobReport(data.job, []);
        pollJobStatus(data.job.job_id);
      }
    } catch (err) {
      showToast(formatErr(err), true);
    }
  }

  async function loadRecentJobsForBanner() {
    try {
      const intData = await (await apiFetch("/api/jobs?status=interrupted&include_archived=false&limit=10")).json();
      state.interruptedJobs = intData.jobs || [];
      const banner = $("recoveryAlertBanner");
      if (banner && state.interruptedJobs.length > 0) {
        $("recoveryAlertText").textContent = t("recovery.interrupted_banner", { n: state.interruptedJobs.length });
        banner.classList.remove("hidden");
      }
      if (!state.activeJobId) {
        const allData = await (await apiFetch("/api/jobs?include_archived=false&limit=10")).json();
        const jobs = allData.jobs || [];
        if (jobs.length > 0) {
          // P2-01: Auto-resume polling for any active in-flight batch after reload
          const activeOne = jobs.find((j) => ["queued", "discovering", "running", "pausing"].includes(j.status));
          const latest = activeOne || jobs[0];
          state.jobDetailPage = 1;
          const detail = await fetchJobDetailPage(latest.job_id, 1, state.jobDetailFilter || "all");
          if (state.activeJobId) return;
          state.jobDetailTotal = Number(detail.filtered_total !== undefined ? detail.filtered_total : (detail.total || 0));
          renderJobReport(detail.job, detail.items || []);
          if (activeOne) {
            pollJobStatus(activeOne.job_id);
          }
        }
      }
    } catch (_) {}
  }

  async function loadItems() {
    const data = await (await apiFetch("/api/items")).json();
    const tbody = $("itemsTableBody");
    const allItems = data.items || [];
    const filt = state.itemStatusFilter || "all";
    const items = allItems.filter((it) => {
      if (filt === "failed_retryable") {
        return ["failed_retryable", "failed_fatal", "failed"].includes(it.status);
      }
      if (filt === "skipped_permanent") {
        return it.status === "skipped_permanent";
      }
      return true;
    });
    if (!items.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-row">${escapeHtml(t("capture.empty_items"))}</td></tr>`;
      return;
    }
    tbody.innerHTML = items.map((it) => {
      const pName = t(`platform.${it.platform}`);
      const cName = t(`ctype.${it.content_type || "speech_standard"}`);
      const domName = domainLabelBySlug(it.domain);
      const hasMd = Boolean(it.output_md_path);
      const dbadge = formatDeliveryBadge(it, { source: "work" });
      const st = String(it.status || "").toLowerCase();
      const isCompleted = isWorkCompleted(it);
      const isWaitingAuth = st === "waiting_verification" || st === "paused_auth";
      const isFailed = ["failed_retryable", "failed_fatal", "failed", "interrupted"].includes(st);
      const verifyUrl = String(it.canonical_url || "");
      let actionHtml = "";
      if (isWaitingAuth) {
        actionHtml += `<button class="btn btn-primary btn-sm" data-verify-platform="${escapeHtml(it.platform)}" data-verify-url="${escapeHtml(verifyUrl)}" data-verify-job-id="${escapeHtml(it.last_job_id || "")}" type="button">${escapeHtml(t("capture.action_verify_login"))}</button>`;
      } else if (isFailed) {
        actionHtml += `<button class="btn btn-primary btn-sm" data-retry-uid="${escapeHtml(it.work_uid)}" type="button">${escapeHtml(t("capture.action_retry"))}</button>`;
      } else if (isCompleted) {
        actionHtml += `
          <button class="btn btn-secondary btn-sm" data-redownload="${escapeHtml(it.item_id)}" data-work-uid="${escapeHtml(it.work_uid)}" data-has-media="${it.media_exists ? "1" : "0"}" type="button">
            ${escapeHtml(it.media_exists ? t("capture.action_open_media") : t("capture.action_redownload"))}
          </button>
          <button class="btn btn-secondary btn-sm" data-reextract="${escapeHtml(it.item_id)}" data-work-uid="${escapeHtml(it.work_uid)}" type="button">${escapeHtml(t("capture.action_reextract"))}</button>
          ${hasMd ? `<button class="btn btn-secondary btn-sm" data-view-doc="${escapeHtml(it.output_md_path)}" type="button">${escapeHtml(t("capture.action_view_doc"))}</button>` : ""}
          <button class="btn btn-secondary btn-sm" data-handoff-copy="${escapeHtml(it.work_uid)}" data-handoff-domain="${escapeHtml(it.domain)}" data-handoff-persp="${escapeHtml(it.single_perspective || "domain_lens")}" data-handoff-note="${escapeHtml(it.user_note || "")}" data-handoff-title="${escapeHtml(it.title || it.item_id)}" type="button">${escapeHtml(t("capture.action_copy_short"))}</button>
          <button class="btn btn-secondary btn-sm" data-handoff-api="${escapeHtml(it.work_uid)}" data-handoff-domain="${escapeHtml(it.domain)}" data-handoff-persp="${escapeHtml(it.single_perspective || "domain_lens")}" data-handoff-title="${escapeHtml(it.title || it.item_id)}" type="button">${escapeHtml(t("capture.action_api_short"))}</button>
          <button class="btn btn-secondary btn-sm" data-move-uid="${escapeHtml(it.work_uid)}" data-move-domain="${escapeHtml(it.domain)}" data-move-title="${escapeHtml(it.title || it.item_id)}" type="button">${escapeHtml(t("capture.action_move"))}</button>
        `;
      }
      actionHtml += `<button class="btn btn-link-danger btn-sm" data-delete-uid="${escapeHtml(it.work_uid)}" data-delete-title="${escapeHtml(it.title || it.item_id)}" type="button">${escapeHtml(t("capture.action_delete"))}</button>`;
      return `
        <tr>
          <td><strong>${escapeHtml(it.title || it.item_id)}</strong>${(it.error_code || it.error_message) ? `<div class="muted">${escapeHtml(formatErrorReason(it.error_code, it.error_message))}</div>` : ""}</td>
          <td><span class="badge">${escapeHtml(domName)}</span></td>
          <td>${escapeHtml(pName)}</td>
          <td><span class="badge pending">${escapeHtml(cName)}</span></td>
          <td><span class="${dbadge.cls}">${escapeHtml(dbadge.text)}</span></td>
          <td>
            <div class="row-actions">${actionHtml}</div>
          </td>
        </tr>
      `;
    }).join("");

    tbody.querySelectorAll("[data-verify-platform]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const plat = String(btn.getAttribute("data-verify-platform") || "").toLowerCase();
        const url = String(btn.getAttribute("data-verify-url") || "").trim();
        const jobId = String(btn.getAttribute("data-verify-job-id") || "").trim();
        if (plat === "youtube") {
          if (jobId) {
            await openYoutubeModal({ targetUrl: url, jobId });
          } else {
            // Do not bind or resume an unrelated activeJob when item has no unambiguous job_id (R2 P1-01).
            await openYoutubeModal({ targetUrl: url, disableAutoResume: true });
          }
        } else {
          await triggerVerifyDouyin("", { targetUrl: url });
        }
      });
    });

    tbody.querySelectorAll("[data-retry-uid]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await triggerRetrySingleItem(btn.getAttribute("data-retry-uid"));
      });
    });

    tbody.querySelectorAll("[data-redownload]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const id = btn.getAttribute("data-redownload");
        const workUid = btn.getAttribute("data-work-uid") || id;
        if (btn.getAttribute("data-has-media") === "1") {
          await apiFetch("/api/open_media_dir", { method: "POST", body: {} });
          showToast(t("capture.action_open_media"));
          return;
        }
        try {
          const resp = await apiFetch(`/api/items/${encodeURIComponent(id)}/redownload_media`, {
            method: "POST",
            body: { work_uid: workUid },
          });
          const res = await resp.json();
          if (resp.status === 202 || res.ok === false || res.status === "waiting_verification") {
            showToast(res.message || res.error || t("capture.banner_verify"), true);
            await refreshStatus();
            return;
          }
          showToast(t("capture.media_saved"));
          await loadItems();
        } catch (err) {
          showToast(formatErr(err), true);
        }
      });
    });

    tbody.querySelectorAll("[data-reextract]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const id = btn.getAttribute("data-reextract");
        const workUid = btn.getAttribute("data-work-uid") || id;
        try {
          const resp = await apiFetch(`/api/items/${encodeURIComponent(id)}/redownload_media`, {
            method: "POST",
            body: { work_uid: workUid, reextract_visual_demo: true },
          });
          const res = await resp.json();
          if (resp.status === 202 || res.ok === false || res.status === "waiting_verification") {
            showToast(res.message || res.error || t("capture.banner_verify"), true);
            await refreshStatus();
            return;
          }
          showToast(res.reextracted ? t("capture.action_reextract") + " OK" : (res.message || "OK"), !res.reextracted);
          await loadItems();
          await loadLibraryTree($("libSearchInput").value);
        } catch (err) {
          showToast(formatErr(err), true);
        }
      });
    });

    tbody.querySelectorAll("[data-view-doc]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const rel = btn.getAttribute("data-view-doc");
        switchTab("library");
        await loadLibraryTree($("libSearchInput").value);
        await openDoc(rel);
      });
    });

    tbody.querySelectorAll("[data-handoff-copy]").forEach((btn) => {
      btn.addEventListener("click", () => {
        handoffToDistillCopy({
          work_uid: btn.getAttribute("data-handoff-copy"),
          domain: btn.getAttribute("data-handoff-domain"),
          perspective: btn.getAttribute("data-handoff-persp") || "domain_lens",
          user_note: btn.getAttribute("data-handoff-note") || "",
          title: btn.getAttribute("data-handoff-title") || "",
        });
      });
    });

    tbody.querySelectorAll("[data-handoff-api]").forEach((btn) => {
      btn.addEventListener("click", () => {
        handoffToDistillApi({
          work_uid: btn.getAttribute("data-handoff-api"),
          domain: btn.getAttribute("data-handoff-domain"),
          perspective: btn.getAttribute("data-handoff-persp") || "domain_lens",
          title: btn.getAttribute("data-handoff-title") || "",
        });
      });
    });

    tbody.querySelectorAll("[data-move-uid]").forEach((btn) => {
      btn.addEventListener("click", () => {
        openMoveItemModal({
          work_uid: btn.getAttribute("data-move-uid"),
          source_domain: btn.getAttribute("data-move-domain"),
          title: btn.getAttribute("data-move-title"),
          doc_path: "",
        });
      });
    });

    tbody.querySelectorAll("[data-delete-uid]").forEach((btn) => {
      btn.addEventListener("click", () => {
        openDeleteItemModal({
          work_uid: btn.getAttribute("data-delete-uid"),
          title: btn.getAttribute("data-delete-title"),
          doc_path: "",
        });
      });
    });
  }

  async function loadLibraryTree(keyword = "") {
    const data = await (await apiFetch(`/api/library/tree?keyword=${encodeURIComponent(keyword)}`)).json();
    const box = $("libraryTree");
    const tree = data.tree || [];
    if (!tree.length) {
      box.innerHTML = `<p class="muted" style="padding: 8px 0;">${escapeHtml(t("library.tree_empty"))}</p>`;
      return;
    }
    const labels = {
      fusion: t("library.group_fusion"),
      cards: t("library.group_cards"),
      singles: t("library.group_singles"),
      raw: t("library.group_raw"),
    };
    const html = [];
    for (const dom of tree) {
      const displayDom = domainLabelBySlug(dom.domain);
      let domHasItems = false;
      const domChunks = [];
      for (const key of ["fusion", "cards", "singles", "raw"]) {
        const list = (dom.groups && dom.groups[key]) || [];
        if (!list.length) continue;
        domHasItems = true;
        domChunks.push(`<div class="tree-group">${escapeHtml(labels[key])}</div>`);
        for (const entry of list) {
          const isActive = state.currentDoc && state.currentDoc.rel_path === entry.rel_path;
          const staleTag = entry.stale ? `<span class="stale-badge">${escapeHtml(t("library.stale_badge"))}</span>` : "";
          domChunks.push(
            `<button class="tree-item${isActive ? " active" : ""}" type="button" data-doc="${escapeHtml(entry.rel_path)}" data-stale="${entry.stale ? "1" : "0"}">${escapeHtml(entry.name)}${staleTag}</button>`
          );
        }
      }
      if (domHasItems) {
        html.push(`<div class="tree-domain">${escapeHtml(displayDom)}</div>`);
        html.push(...domChunks);
      }
    }
    box.innerHTML = html.length
      ? html.join("")
      : `<p class="muted" style="padding: 8px 0;">${escapeHtml(t("library.tree_no_match"))}</p>`;
    box.querySelectorAll("[data-doc]").forEach((btn) => {
      btn.addEventListener("click", () => openDoc(btn.getAttribute("data-doc")));
    });
  }

  function resetReaderToEmpty() {
    state.currentDoc = null;
    $("readerTitle").textContent = t("library.default_title");
    $("readerContent").innerHTML = `<div class="reader-empty"><h3>${escapeHtml(t("library.empty_heading"))}</h3><p>${escapeHtml(t("library.empty_body"))}</p></div>`;
    ["btnCopyRich", "btnExportDocx", "btnReaderRedownload", "btnReaderReextract", "btnReaderMove", "btnReaderDelete"].forEach((id) => {
      if ($(id)) $(id).disabled = true;
    });
  }

  async function refreshAgentPackStats() {
    const el = $("agentPackStats");
    if (!el) return;
    const rawScope = ($("agentPackScope") && $("agentPackScope").value) || "topic:full";
    const domain = $("activeDomainSelect").value;
    if (rawScope === "doc" && !state.currentDoc) {
      el.textContent = "";
      return;
    }
    const [scope, tier] = rawScope.startsWith("topic:") ? rawScope.split(":") : ["doc", "full"];
    const qs = scope === "doc"
      ? `scope=doc&doc=${encodeURIComponent(state.currentDoc.rel_path)}`
      : `scope=topic&tier=${encodeURIComponent(tier || "full")}&domain=${encodeURIComponent(domain)}`;
    try {
      const data = await (await apiFetch(`/api/library/agent_pack_stats?${qs}`)).json();
      if (!data.ok || data.empty) {
        el.textContent = t("library.pack_empty");
        el.className = "agent-pack-stats muted";
        return;
      }
      const txt = t("library.pack_stats", {
        docs: data.doc_count || 0,
        chars: (data.char_count || 0).toLocaleString(),
        tokens: (data.estimated_tokens || 0).toLocaleString(),
      });
      el.textContent = data.stale_warning ? `${txt} · ${t("library.stale_badge")}` : txt;
      el.className = data.stale_warning ? "agent-pack-stats text-warn" : "agent-pack-stats muted";
    } catch (_) {
      el.textContent = "";
    }
  }

  function ensureSelectWorkOption(selectEl, workUid, title) {
    if (!selectEl || !workUid) return;
    const exists = Array.from(selectEl.options).some((opt) => opt.value === workUid);
    if (!exists) {
      const opt = document.createElement("option");
      opt.value = workUid;
      opt.textContent = title || workUid;
      selectEl.appendChild(opt);
    }
    selectEl.value = workUid;
  }

  async function handoffToDistillCopy(info) {
    if (info.domain) setActiveDomain(info.domain, { refreshOverview: false });
    switchTab("distill");
    setDistillPane("copy_prompt", false);
    const radio = document.querySelector('input[name="copyTaskAction"][value="single_breakdown"]');
    if (radio) {
      radio.checked = true;
      radio.dispatchEvent(new Event("change"));
    }
    await loadDistillOverview();
    const sel = $("copySingleWorkSelect");
    if (sel && info.work_uid) {
      ensureSelectWorkOption(sel, info.work_uid, info.title || info.item_id || info.work_uid);
    }
    if ($("copySinglePerspectiveSelect") && info.perspective) $("copySinglePerspectiveSelect").value = info.perspective;
    if ($("copySingleNoteInput")) $("copySingleNoteInput").value = info.user_note || "";
    if (!sel || !info.work_uid || sel.value !== info.work_uid) {
      showToast(t("distill.single_empty"), true);
      return;
    }
    $("btnGenCopyPrompt").click();
  }

  async function handoffToDistillApi(info) {
    if (info.domain) setActiveDomain(info.domain, { refreshOverview: false });
    switchTab("distill");
    setDistillPane("api_auto", false);
    await loadDistillOverview();
    const sel = $("distillWorkSelect");
    if (sel && info.work_uid) {
      ensureSelectWorkOption(sel, info.work_uid, info.title || info.item_id || info.work_uid);
    }
    if ($("distillPerspectiveSelect") && info.perspective) $("distillPerspectiveSelect").value = info.perspective;
    updateSingleVlmWarning();
    if (sel) sel.focus();
  }

  function openDoc(relPath) {
    return apiFetch(`/api/library/doc?path=${encodeURIComponent(relPath)}`).then((r) => r.json()).then((data) => {
      state.currentDoc = data;
      if (data.rel_path && data.rel_path.includes("/")) {
        const docDomain = data.rel_path.split("/")[0];
        setActiveDomain(docDomain, { refreshOverview: false });
      }
      $("readerTitle").textContent = data.name;
      $("readerContent").className = "md-body";
      const activeTreeBtn = document.querySelector(`.tree-item[data-doc="${CSS.escape(data.rel_path)}"]`);
      const isStaleDoc = Boolean(activeTreeBtn && activeTreeBtn.getAttribute("data-stale") === "1");
      const staleHtml = isStaleDoc ? `<div class="stale-banner">${escapeHtml(t("library.stale_banner"))}</div>` : "";
      $("readerContent").innerHTML = staleHtml + renderMarkdownToHtml(data.content, data.rel_path);
      refreshAgentPackStats().catch(() => {});
      $("btnCopyRich").disabled = false;
      $("btnExportDocx").disabled = false;
      const hasWork = Boolean(data.work_uid || (data.item_meta && data.item_meta.work_uid) || data.item_id);
      $("btnReaderRedownload").disabled = !data.item_id;
      $("btnReaderReextract").disabled = !data.item_id;
      $("btnReaderMove").disabled = !hasWork;
      $("btnReaderDelete").disabled = data.name === "_domain_lens.md";
      $("btnReaderRedownload").textContent = data.media_exists ? t("library.btn_open_media") : t("library.btn_redownload");
      document.querySelectorAll(".tree-item").forEach((el) => {
        el.classList.toggle("active", el.getAttribute("data-doc") === data.rel_path);
      });
    });
  }

  function openMoveItemModal(item) {
    state.pendingMoveItem = item;
    const all = visibleDomains().filter((d) => d.slug !== item.source_domain);
    const list = all.length ? all : ((state.settings && state.settings.domains) || []).filter((d) => d.slug !== item.source_domain);
    $("moveTargetDomainSelect").innerHTML = list.map((d) => `<option value="${escapeHtml(d.slug)}">${escapeHtml(displayDomainLabel(d))}</option>`).join("");
    $("moveItemDesc").textContent = `${t("modal.move_desc")} (${item.title || item.work_uid})`;
    $("btnConfirmMoveItem").disabled = list.length === 0;
    $("moveItemModal").classList.remove("hidden");
  }

  function openDeleteItemModal(item) {
    state.pendingDeleteItem = item;
    $("deleteItemDesc").textContent = t("modal.delete_desc", { title: item.title || item.doc_path || item.work_uid });
    $("chkDeleteLocalMedia").checked = false;
    $("deleteItemModal").classList.remove("hidden");
  }

  async function refreshDomainsAndUi() {
    const data = await (await apiFetch("/api/domains")).json();
    state.domainsEnriched = data.domains || [];
    if (state.settings) {
      state.settings.domains = state.domainsEnriched.map((d) => ({
        slug: d.slug,
        label: d.label,
        label_en: d.label_en,
        lens_id: d.lens_id,
        is_builtin: d.is_builtin,
        custom_label: d.custom_label,
        custom_label_zh: d.custom_label_zh,
        custom_label_en: d.custom_label_en,
        hidden: d.hidden,
      }));
    }
    populateSelectors();
    await loadItems();
    await loadDistillOverview();
    await loadLibraryTree($("libSearchInput").value);
  }

  function renderTopicManagerList() {
    const box = $("topicManagerList");
    const list = state.domainsEnriched || [];
    box.innerHTML = list.map((d, idx) => {
      const shownName = displayDomainLabel(d);
      const isHidden = Boolean(d.hidden);
      const tag = d.is_builtin ? t("modal.topics_builtin_tag") : t("modal.topics_custom_tag");
      const countsText = t("modal.topics_counts", { items: d.item_count || 0, docs: d.doc_count || 0 });
      return `
        <div class="topic-manager-row${isHidden ? " is-hidden" : ""}" data-slug="${escapeHtml(d.slug)}">
          <div class="topic-manager-name">
            <span class="badge${isHidden ? "" : " ok"}">${escapeHtml(tag)}</span>
            <input type="text" value="${escapeHtml(shownName)}" data-tm-input="${escapeHtml(d.slug)}" aria-label="${escapeHtml(d.slug)}" />
            <span class="muted" style="white-space: nowrap;">${escapeHtml(countsText)}</span>
          </div>
          <div class="topic-manager-controls">
            <button class="btn btn-secondary btn-sm" type="button" data-tm-rename="${escapeHtml(d.slug)}">${escapeHtml(t("modal.topics_rename_save"))}</button>
            <button class="btn btn-secondary btn-sm" type="button" data-tm-pin="${escapeHtml(d.slug)}" ${idx === 0 ? "disabled" : ""}>${escapeHtml(t("modal.topics_pin"))}</button>
            <button class="btn btn-secondary btn-sm" type="button" data-tm-up="${escapeHtml(d.slug)}" ${idx === 0 ? "disabled" : ""}>${escapeHtml(t("modal.topics_up"))}</button>
            <button class="btn btn-secondary btn-sm" type="button" data-tm-down="${escapeHtml(d.slug)}" ${idx === list.length - 1 ? "disabled" : ""}>${escapeHtml(t("modal.topics_down"))}</button>
          </div>
          <div class="topic-manager-controls">
            <button class="btn btn-secondary btn-sm" type="button" data-tm-toggle-hide="${escapeHtml(d.slug)}" data-cur-hidden="${isHidden ? "1" : "0"}">${escapeHtml(isHidden ? t("modal.topics_hidden") : t("modal.topics_visible"))}</button>
            <button class="btn btn-link-danger btn-sm" type="button" data-tm-delete="${escapeHtml(d.slug)}">${escapeHtml(t("modal.topics_delete"))}</button>
          </div>
        </div>
      `;
    }).join("");

    const submitOrder = async (newSlugs) => {
      try {
        await apiFetch("/api/domains/reorder", { method: "PUT", body: { order: newSlugs } });
        await refreshDomainsAndUi();
        renderTopicManagerList();
      } catch (err) {
        showToast(formatErr(err), true);
      }
    };

    box.querySelectorAll("[data-tm-rename]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const slug = btn.getAttribute("data-tm-rename");
        const inp = box.querySelector(`[data-tm-input="${CSS.escape(slug)}"]`);
        const nextVal = inp ? inp.value.trim() : "";
        if (!nextVal) return;
        const body = state.lang === "en" ? { label_en: nextVal } : { label: nextVal };
        try {
          await apiFetch(`/api/domains/${encodeURIComponent(slug)}`, { method: "PATCH", body });
          await refreshDomainsAndUi();
          renderTopicManagerList();
          showToast(t("modal.topics_rename_save") + ": " + nextVal);
        } catch (err) {
          showToast(formatErr(err), true);
        }
      });
    });

    box.querySelectorAll("[data-tm-pin]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const slug = btn.getAttribute("data-tm-pin");
        const slugs = list.map((d) => d.slug).filter((s) => s !== slug);
        submitOrder([slug, ...slugs]);
      });
    });

    box.querySelectorAll("[data-tm-up]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const slug = btn.getAttribute("data-tm-up");
        const slugs = list.map((d) => d.slug);
        const i = slugs.indexOf(slug);
        if (i > 0) {
          [slugs[i - 1], slugs[i]] = [slugs[i], slugs[i - 1]];
          submitOrder(slugs);
        }
      });
    });

    box.querySelectorAll("[data-tm-down]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const slug = btn.getAttribute("data-tm-down");
        const slugs = list.map((d) => d.slug);
        const i = slugs.indexOf(slug);
        if (i >= 0 && i < slugs.length - 1) {
          [slugs[i + 1], slugs[i]] = [slugs[i], slugs[i + 1]];
          submitOrder(slugs);
        }
      });
    });

    box.querySelectorAll("[data-tm-toggle-hide]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const slug = btn.getAttribute("data-tm-toggle-hide");
        const curHidden = btn.getAttribute("data-cur-hidden") === "1";
        try {
          await apiFetch(`/api/domains/${encodeURIComponent(slug)}`, { method: "PATCH", body: { hidden: !curHidden } });
          await refreshDomainsAndUi();
          renderTopicManagerList();
        } catch (err) {
          showToast(formatErr(err), true);
        }
      });
    });

    box.querySelectorAll("[data-tm-delete]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const slug = btn.getAttribute("data-tm-delete");
        try {
          await apiFetch(`/api/domains/${encodeURIComponent(slug)}`, { method: "DELETE" });
          await refreshDomainsAndUi();
          renderTopicManagerList();
          showToast("OK");
        } catch (err) {
          if (err.payload && err.payload.code === "CONFIRM_REQUIRED") {
            const ok = window.confirm(err.message);
            if (!ok) return;
            try {
              await apiFetch(`/api/domains/${encodeURIComponent(slug)}?confirm=true`, { method: "DELETE" });
              await refreshDomainsAndUi();
              renderTopicManagerList();
              showToast("OK");
            } catch (err2) {
              showToast(formatErr(err2), true);
            }
            return;
          }
          showToast(formatErr(err), true);
        }
      });
    });
  }

  async function openTopicManagerModal() {
    try {
      const data = await (await apiFetch("/api/domains")).json();
      state.domainsEnriched = data.domains || [];
      renderTopicManagerList();
      $("topicManagerModal").classList.remove("hidden");
    } catch (err) {
      showToast(formatErr(err), true);
    }
  }

  async function openYoutubeModal(opts = {}) {
    const openGen = ++state._ytModalOpenGen;
    state._ytModalTargetUrl = String((opts && opts.targetUrl) || "").trim();
    state._ytModalDisableAutoResume = Boolean(opts && opts.disableAutoResume);
    state._ytShowPasskeyHint = false;
    state._ytPendingCookiesResumeCtx = undefined;
    // Freeze the resume target at modal-open time with authoritative execution_gen (P1-01 / P1-02).
    let frozenCtx = null;
    if (!state._ytModalDisableAutoResume) {
      if (opts && opts.jobId) {
        const jid = String(opts.jobId);
        const matchActive = state.activeJob && String(state.activeJob.job_id) === jid;
        let gen = (typeof opts.executionGen === "number")
          ? opts.executionGen
          : (matchActive && typeof state.activeJob.execution_gen === "number" ? state.activeJob.execution_gen : null);
        if (typeof gen !== "number") {
          try {
            const jRes = await (await apiFetch(`/api/jobs/${encodeURIComponent(jid)}?limit=1`)).json();
            if (jRes && jRes.job && jRes.job.status === "paused_auth" && typeof jRes.job.execution_gen === "number") {
              gen = jRes.job.execution_gen;
            }
          } catch (_) {
            gen = null;
          }
        }
        if (typeof gen === "number") {
          frozenCtx = { kind: "job", id: jid, executionGen: gen };
        }
      } else {
        frozenCtx = resolveYoutubeResumeContext(opts);
      }
    }
    await refreshYoutubeAuthStatus();
    if (openGen !== state._ytModalOpenGen) return;
    if (!state._ytModalDisableAutoResume && !frozenCtx && !(opts && (opts.jobId || opts.suspendedTaskId))) {
      frozenCtx = resolveYoutubeResumeContext({});
    }
    state._ytModalResumeCtx = frozenCtx;
    updateYoutubeCapsuleUi(state._lastYtAuth || {});
    $("ytConnTestResult").textContent = "";
    if ($("ytBrowserActionResult")) $("ytBrowserActionResult").textContent = "";
    if ($("ytCookiesActionResult")) $("ytCookiesActionResult").textContent = "";
    if ($("ytExtCopyResult")) $("ytExtCopyResult").textContent = "";
    $("youtubeModal").classList.remove("hidden");
  }

  function closeYoutubeModal() {
    state._ytModalOpenGen += 1;
    $("youtubeModal").classList.add("hidden");
    state._ytModalResumeCtx = null;
    state._ytModalDisableAutoResume = false;
    state._ytModalTargetUrl = "";
    state._ytShowPasskeyHint = false;
    state._ytPendingCookiesResumeCtx = undefined;
  }

  async function resumePendingYoutubeOrJob(frozenCtx = null) {
    const ctx = frozenCtx || state._ytModalResumeCtx;
    if (!ctx || !ctx.id) return false;
    if (ctx.kind === "job") {
      if (typeof ctx.executionGen !== "number") {
        showToast(t("modal.yt_resume_state_changed"), true);
        return false;
      }
      try {
        const body = { expected_status: "paused_auth", expected_execution_gen: ctx.executionGen };
        const data = await (await apiFetch(`/api/jobs/${encodeURIComponent(ctx.id)}/resume`, {
          method: "POST",
          body,
        })).json();
        if (data.job) {
          setCapturePane("creator");
          renderJobReport(data.job);
          pollJobStatus(data.job.job_id);
          showToast(t("batch.resumed_ok"));
        }
        return true;
      } catch (err) {
        if (err && err.status === 409) {
          showToast(t("modal.yt_resume_state_changed"), true);
        } else {
          showToast(formatErr(err), true);
        }
        return false;
      }
    }
    if (ctx.kind === "suspended") {
      await triggerResumeFlow(ctx.id);
      return true;
    }
    return false;
  }

  async function triggerActiveJobVerify() {
    const job = state.activeJob;
    if (!job) return;
    const plat = String(job.platform || "").toLowerCase();
    const targetUrl = String(job.target_url || "").trim();
    if (plat === "youtube") {
      await openYoutubeModal({ targetUrl, jobId: job.job_id });
    } else {
      await triggerVerifyDouyin("", { targetUrl });
    }
  }

  async function triggerResumeFlow(explicitTaskId = "") {
    try {
      const explicit = typeof explicitTaskId === "string" ? explicitTaskId : "";
      const tid = String(explicit || state.currentSuspendedTaskId || "").trim();
      const body = tid ? { task_id: tid } : {};
      const resp = await apiFetch("/api/tasks/resume", { method: "POST", body });
      const res = await resp.json();
      // P2-02: Recognize async 202 + job resume response distinctly from waiting_verification
      if (resp.status === 202 && res.resumed && res.job && res.job.job_id) {
        updateSuspendedBanner(null);
        setCapturePane("creator");
        state.jobDetailPage = 1;
        renderJobReport(res.job, []);
        pollJobStatus(res.job.job_id);
        showToast(t("batch.resumed_ok"));
      } else if (resp.status === 202 || res.status === "waiting_verification") {
        showToast(res.message || t("capture.banner_verify"), true);
      } else {
        showToast((res.task && res.task.message) || res.message || "OK");
      }
      await loadItems();
      await loadLibraryTree($("libSearchInput").value);
    } catch (err) {
      showToast(formatErr(err), true);
    } finally {
      await refreshStatus().catch(() => {});
    }
  }

  async function triggerDiscardSuspendedTask() {
    const btn = $("btnBannerDiscard");
    const tid = String(state.currentSuspendedTaskId || "").trim();
    if (!tid) {
      showToast(
        state.lang === "en"
          ? "Missing suspended task ID; refusing to discard without explicit target."
          : "缺少挂起任务标识，已阻止无目标放弃请求。",
        true
      );
      return;
    }
    if (btn) btn.disabled = true;
    try {
      // P2-03 / M04: Always pass explicit task_id so only the selected suspended projection/job is discarded
      const url = `/api/tasks/suspended?task_id=${encodeURIComponent(tid)}`;
      const opts = { method: "DELETE", body: { task_id: tid } };
      const res = await (await apiFetch(url, opts)).json();
      updateSuspendedBanner(res.suspended_task || null);
      showToast(t("capture.banner_discarded"));
      await refreshStatus();
    } catch (err) {
      showToast(formatErr(err), true);
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function triggerVerifySuspendedTask() {
    const sus = state.currentSuspendedTask;
    const plat = sus ? String(sus.platform || "").toLowerCase() : "douyin";
    const cursor = (sus && sus.cursor) || {};
    const payload = (sus && sus.payload) || {};
    const targetUrl = String(cursor.canonical_url || cursor.creator_url || payload.url || "").trim();
    if (plat === "youtube") {
      const susJobId = String((sus && sus.job_id) || cursor.job_id || payload.job_id || "").trim();
      const susTaskId = String(state.currentSuspendedTaskId || (sus && sus.task_id) || "").trim();
      if (susJobId) {
        await openYoutubeModal({ targetUrl, jobId: susJobId });
      } else if (susTaskId) {
        await openYoutubeModal({ targetUrl, suspendedTaskId: susTaskId });
      } else {
        await openYoutubeModal({ targetUrl, disableAutoResume: true });
      }
      showToast(t("capture.banner_verify_youtube", { platform: t("platform.youtube") }));
      return;
    }
    await triggerVerifyDouyin("", {
      taskId: state.currentSuspendedTaskId || "",
      targetUrl,
    });
  }

  async function triggerVerifyDouyin(mode = "", { taskId = "", targetUrl = "" } = {}) {
    try {
      const reqBody = {};
      if (mode) reqBody.mode = mode;
      if (taskId) reqBody.task_id = taskId;
      if (targetUrl) reqBody.target_url = targetUrl;
      const res = await (await apiFetch("/api/adapters/douyin/verify", {
        method: "POST",
        body: reqBody,
      })).json();
      showToast(res.message || "OK");
      await refreshStatus();
      await refreshDouyinAuthStatus({ quiet: true });
    } catch (err) {
      showToast(formatErr(err), true);
    }
  }

  async function openRuleEditorModal() {
    const slug = $("activeDomainSelect").value;
    if (!slug) return;
    $("ruleModalTitle").textContent = `${t("modal.rule_title")} · ${domainLabelBySlug(slug)}`;
    $("customRuleIntent").value = "";
    try {
      const data = await (await apiFetch(`/api/domains/${encodeURIComponent(slug)}/lens`)).json();
      state.ruleIsBuiltin = Boolean(data.is_builtin);
      $("btnResetRule").classList.toggle("hidden", !state.ruleIsBuiltin);
      const customMd = (data.custom_markdown || "").trim();
      if (customMd) {
        $("customRuleMarkdown").value = customMd;
      } else {
        const defMd = state.lang === "en"
          ? (data.default_markdown_en || data.default_markdown_zh || "")
          : (data.default_markdown_zh || "");
        $("customRuleMarkdown").value = defMd;
      }
      $("ruleModal").classList.remove("hidden");
    } catch (err) {
      showToast(formatErr(err), true);
    }
  }

  async function testModelEndpoint(target) {
    const isVlm = target === "vlm";
    const btn = $(isVlm ? "btnTestVlm" : "btnTestLlm");
    const out = $(isVlm ? "vlmTestResult" : "llmTestResult");
    btn.disabled = true;
    btn.textContent = t("settings.btn_testing");
    out.textContent = "";
    out.className = "inline-test-result muted";
    try {
      const res = await (await apiFetch("/api/settings/test_llm", {
        method: "POST",
        body: {
          target,
          base_url: $(isVlm ? "setVlmBaseUrl" : "setLlmBaseUrl").value.trim(),
          model: $(isVlm ? "setVlmModel" : "setLlmModel").value.trim(),
          api_key: $(isVlm ? "setVlmApiKey" : "setLlmApiKey").value.trim(),
          llm_api_key: isVlm ? $("setLlmApiKey").value.trim() : "",
          llm_base_url: isVlm ? $("setLlmBaseUrl").value.trim() : "",
          proxy_url: $("setLlmProxy").value.trim(),
        },
      })).json();
      if (isVlm) state._lastVlmTest = res;
      else state._lastLlmTest = res;
      out.textContent = formatTestResult(res);
      out.className = res.ok ? "inline-test-result text-ok" : "inline-test-result text-danger";
    } catch (err) {
      out.textContent = formatErr(err);
      out.className = "inline-test-result text-danger";
    } finally {
      btn.disabled = false;
      btn.textContent = t("settings.btn_test_conn");
    }
  }

  async function launchBatchPlanModal(overridePlan = null) {
    try {
      const domain = (overridePlan && overridePlan.domain) || $("activeDomainSelect").value;
      const mode = (overridePlan && overridePlan.mode) || $("batchDistillMode").value;
      const creatorSlug = (overridePlan && overridePlan.creator_slug) || $("batchCreatorSelect").value;
      const batchSize = (overridePlan && overridePlan.batch_size) || (parseInt($("batchSizeInput").value || "2", 10) || 2);
      const jobId = (overridePlan && overridePlan.job_id) || "";
      const plan = await (await apiFetch("/api/distill/plan_batched", {
        method: "POST",
        body: { domain, mode, creator_slug: creatorSlug, batch_size: batchSize, job_id: jobId },
      })).json();
      if (!plan.total_batches) {
        showToast(plan.message || "Nothing pending to distill.", true);
        return;
      }
      state.pendingCostAction = "batched";
      state.pendingBatchPlan = { domain, mode, creator_slug: creatorSlug, batch_size: batchSize, job_id: plan.job_id };
      const creatorSummary = (plan.creators || [])
        .map((c) => `${escapeHtml(c.creator_slug)} (${c.ready_count} / ${c.total_batches})`)
        .join("<br/>");
      const spentVal = Number(plan.spent_cost_usd || 0);
      const remVal = Number(plan.remaining_estimated_cost_usd ?? plan.estimate.estimated_cost_usd ?? 0);
      const cumVal = Number(plan.cumulative_estimated_cost_usd ?? (spentVal + remVal));
      $("costModalTitle").textContent = t("modal.cost_title");
      $("costModalBody").innerHTML = [
        t("modal.cost_batch_summary", { n: plan.creators.length, tot: plan.total_batches, resumed: plan.resumed_batches }),
        creatorSummary,
        t("modal.cost_tokens", { in: plan.estimate.input_tokens, out: plan.estimate.output_tokens }),
        t("modal.cost_batch_money", {
          spent: spentVal.toFixed(6),
          rem: remVal.toFixed(6),
          cum: cumVal.toFixed(6),
          cap: plan.estimate.max_cost_usd,
        }),
        plan.budget_exhausted ? `<span class="text-danger">${escapeHtml(t("modal.cost_exhausted"))}</span>` : "",
        plan.vlm_blocked ? `<span class="text-danger">${escapeHtml(t("distill.vlm_warn"))}</span>` : "",
      ].filter(Boolean).join("<br/>");
      $("btnConfirmCost").disabled = Boolean(plan.budget_exhausted || plan.vlm_blocked);
      $("costModal").classList.remove("hidden");
    } catch (err) {
      showToast(formatErr(err), true);
    }
  }

  function bindTabs() {
    document.querySelectorAll(".tab").forEach((tab) => {
      tab.addEventListener("click", () => switchTab(tab.getAttribute("data-tab")));
    });
    $("brandHome").addEventListener("click", () => switchTab("capture"));
    $("btnOpenSettings").addEventListener("click", () => switchTab("settings"));
    $("btnBackFromSettings").addEventListener("click", () => switchTab(state.lastActiveTab || "capture"));
  }

  function bindEvents() {
    // Topbar language switcher
    $("btnLangToggle").addEventListener("click", () => {
      setLang(state.lang === "en" ? "zh-CN" : "en", { persist: true });
    });

    // Topbar Douyin & YouTube capsules + modals
    $("btnDouyinCapsule").addEventListener("click", async () => {
      await refreshDouyinAuthStatus({ quiet: true });
      $("douyinModal").classList.remove("hidden");
    });
    $("btnCloseDouyinModal").addEventListener("click", () => $("douyinModal").classList.add("hidden"));
    $("btnDouyinLogin").addEventListener("click", () => triggerVerifyDouyin("login"));
    $("btnDouyinRefreshAuth").addEventListener("click", () => refreshDouyinAuthStatus({ quiet: false }));

    const openYtModal = () => openYoutubeModal();
    $("btnYoutubeCapsule").addEventListener("click", openYtModal);
    $("btnOpenYtModalFromSettings").addEventListener("click", openYtModal);
    $("btnCloseYoutubeModal").addEventListener("click", closeYoutubeModal);
    $("btnDetectProxyYtModal").addEventListener("click", () => detectProxyIntoInput("ytModalProxyInput"));
    $("btnSaveYtProxyModal").addEventListener("click", async () => {
      try {
        const res = await (await apiFetch("/api/settings", {
          method: "PUT",
          body: { network: { youtube_proxy: $("ytModalProxyInput").value.trim() } },
        })).json();
        state.settings = res.settings;
        fillSettingsForm();
        await refreshYoutubeAuthStatus();
        showToast(t("modal.yt_btn_save_proxy") + " OK");
      } catch (err) {
        showToast(formatErr(err), true);
      }
    });
    $("btnTestYtConn").addEventListener("click", async () => {
      const btn = $("btnTestYtConn");
      const out = $("ytConnTestResult");
      btn.disabled = true;
      out.textContent = t("settings.btn_testing");
      out.className = "inline-test-result muted";
      try {
        const res = await (await apiFetch("/api/auth/youtube/test", {
          method: "POST",
          body: { proxy_url: $("ytModalProxyInput").value.trim() },
        })).json();
        state._lastYtTest = res;
        out.textContent = formatTestResult(res, { isYoutube: true });
        out.className = res.ok ? "inline-test-result text-ok" : "inline-test-result text-danger";
      } catch (err) {
        out.textContent = formatErr(err);
        out.className = "inline-test-result text-danger";
      } finally {
        btn.disabled = false;
      }
    });
    const setYtCookiesFeedback = (text, toneClass = "muted") => {
      const out = $("ytCookiesActionResult");
      if (!out) return;
      out.textContent = text || "";
      out.className = `inline-test-result ${toneClass}`;
    };
    const handleYtCookiesImported = async (importRes, frozenCtx, opGen) => {
      const count = (importRes && importRes.cookies_count) || 0;
      let latestStatus = importRes || null;
      try {
        const stResp = await apiFetch("/api/auth/youtube/status");
        latestStatus = await stResp.json();
        updateYoutubeCapsuleUi(latestStatus);
      } catch (_) {
        const warnMsg = t("modal.yt_cookies_status_refresh_failed");
        setYtCookiesFeedback(warnMsg, "text-warn");
        showToast(warnMsg, true);
        return;
      }
      if (opGen !== state._ytModalOpenGen) return;
      const okMsg = t("modal.yt_cookies_import_ok", { count });
      setYtCookiesFeedback(okMsg, "text-ok");
      showToast(okMsg);
      const authReady = Boolean(
        latestStatus &&
        latestStatus.has_cookies === true &&
        latestStatus.cookie_health !== "expired" &&
        latestStatus.platform_verification_state !== "required"
      );
      if (frozenCtx && frozenCtx.id && authReady) {
        closeYoutubeModal();
        await resumePendingYoutubeOrJob(frozenCtx);
      }
    };
    const copyTextWithFallback = async (value) => {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        try {
          await navigator.clipboard.writeText(value);
          return true;
        } catch (_) {}
      }
      let ta = null;
      try {
        ta = document.createElement("textarea");
        ta.value = value;
        ta.setAttribute("readonly", "readonly");
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        ta.style.pointerEvents = "none";
        document.body.appendChild(ta);
        ta.select();
        ta.setSelectionRange(0, value.length);
        return Boolean(document.execCommand && document.execCommand("copy"));
      } catch (_) {
        return false;
      } finally {
        if (ta && ta.parentNode) ta.parentNode.removeChild(ta);
      }
    };
    if ($("btnOpenYtExtStore")) {
      $("btnOpenYtExtStore").addEventListener("click", async () => {
        const out = $("ytExtCopyResult");
        if (state.isDesktop && window.pywebview && window.pywebview.api && typeof window.pywebview.api.open_external_url === "function") {
          try {
            const res = await window.pywebview.api.open_external_url(YT_COOKIES_EXT_URL);
            if (!res || res.ok === false || (res.opened === false && !res.suppressed_by_env)) {
              const msg = formatErr({ message: (res && res.error) || t("modal.yt_ext_open_failed"), payload: res });
              if (out) {
                out.textContent = msg;
                out.className = "inline-test-result text-danger";
              }
              showToast(msg, true);
              return;
            }
            if (out) out.textContent = "";
          } catch (_) {
            const msg = t("modal.yt_ext_open_failed");
            if (out) {
              out.textContent = msg;
              out.className = "inline-test-result text-danger";
            }
            showToast(msg, true);
          }
          return;
        }
        window.open(YT_COOKIES_EXT_URL, "_blank", "noopener,noreferrer");
      });
    }
    if ($("btnCopyYtExtUrl")) {
      $("btnCopyYtExtUrl").addEventListener("click", async () => {
        const out = $("ytExtCopyResult");
        const copied = await copyTextWithFallback(YT_COOKIES_EXT_URL);
        const msg = copied ? t("modal.yt_ext_copied") : t("modal.yt_ext_copy_failed");
        if (out) {
          out.textContent = msg;
          out.className = copied ? "inline-test-result text-ok" : "inline-test-result text-danger";
        }
        showToast(msg, !copied);
      });
    }
    $("btnUploadYtCookies").addEventListener("click", async () => {
      if (state._ytAuthBusy) return;
      const opGen = state._ytModalOpenGen;
      const frozenCtx = state._ytModalResumeCtx ? { ...state._ytModalResumeCtx } : null;
      if (state.isDesktop && window.pywebview && window.pywebview.api) {
        state._ytAuthBusy = true;
        syncYtAuthBusyUi();
        setYtCookiesFeedback("");
        try {
          const res = await window.pywebview.api.pick_youtube_cookies_file();
          if (opGen !== state._ytModalOpenGen) return;
          if (res && res.cancelled) return;
          if (!res || res.ok === false) {
            const msg = formatErr({ message: (res && res.error) || "Import failed", payload: res });
            setYtCookiesFeedback(msg, "text-danger");
            showToast(msg, true);
            return;
          }
          await handleYtCookiesImported(res, frozenCtx, opGen);
        } catch (err) {
          if (opGen === state._ytModalOpenGen) {
            const msg = formatErr(err);
            setYtCookiesFeedback(msg, "text-danger");
            showToast(msg, true);
          }
        } finally {
          state._ytAuthBusy = false;
          syncYtAuthBusyUi();
        }
        return;
      }
      state._ytPendingCookiesResumeCtx = { ctx: frozenCtx, opGen };
      $("ytCookiesFileInput").click();
    });
    $("ytCookiesFileInput").addEventListener("change", async () => {
      if (state._ytAuthBusy) {
        $("ytCookiesFileInput").value = "";
        return;
      }
      const file = $("ytCookiesFileInput").files && $("ytCookiesFileInput").files[0];
      const pending = state._ytPendingCookiesResumeCtx;
      const opGen = pending ? pending.opGen : state._ytModalOpenGen;
      const frozenCtx = pending ? pending.ctx : (state._ytModalResumeCtx ? { ...state._ytModalResumeCtx } : null);
      state._ytPendingCookiesResumeCtx = undefined;
      if (!file) return;
      if (file.size > 2 * 1024 * 1024) {
        const msg = t("modal.yt_cookies_too_large");
        setYtCookiesFeedback(msg, "text-danger");
        showToast(msg, true);
        $("ytCookiesFileInput").value = "";
        return;
      }
      state._ytAuthBusy = true;
      syncYtAuthBusyUi();
      setYtCookiesFeedback("");
      try {
        const fd = new FormData();
        fd.append("file", file, file.name || "cookies.txt");
        const res = await (await apiFetch("/api/auth/youtube/cookies", {
          method: "POST",
          body: fd,
        })).json();
        if (opGen !== state._ytModalOpenGen) return;
        updateYoutubeCapsuleUi(res);
        await handleYtCookiesImported(res, frozenCtx, opGen);
      } catch (err) {
        if (opGen === state._ytModalOpenGen) {
          const msg = formatErr(err);
          setYtCookiesFeedback(msg, "text-danger");
          showToast(msg, true);
        }
      } finally {
        state._ytAuthBusy = false;
        syncYtAuthBusyUi();
        $("ytCookiesFileInput").value = "";
      }
    });
    $("btnClearYtCookies").addEventListener("click", async () => {
      if (state._ytAuthBusy) return;
      const opGen = state._ytModalOpenGen;
      const out = $("ytBrowserActionResult");
      state._ytAuthBusy = true;
      syncYtAuthBusyUi();
      try {
        const res = await (await apiFetch("/api/auth/youtube/cookies?wipe_profile=true", { method: "DELETE" })).json();
        if (opGen !== state._ytModalOpenGen) return;
        state._ytShowPasskeyHint = false;
        updateYoutubeCapsuleUi(res);
        if (out) out.textContent = "";
        setYtCookiesFeedback("");
        showToast(t("topbar.youtube_direct"));
      } catch (err) {
        if (opGen === state._ytModalOpenGen) {
          if (err && err.payload) updateYoutubeCapsuleUi(err.payload);
          const msg = t("modal.yt_clear_failed", { msg: formatErr(err) });
          if (out) {
            out.textContent = msg;
            out.className = "inline-test-result text-danger";
          }
          showToast(msg, true);
        }
      } finally {
        state._ytAuthBusy = false;
        updateYoutubeCapsuleUi(state._lastYtAuth || {});
      }
    });
    if ($("btnOpenYtBrowserLogin")) {
      $("btnOpenYtBrowserLogin").addEventListener("click", async () => {
        if (state._ytAuthBusy) return;
        const opGen = state._ytModalOpenGen;
        const out = $("ytBrowserActionResult");
        state._ytAuthBusy = true;
        syncYtAuthBusyUi();
        if (out) {
          out.textContent = t("modal.yt_browser_opening");
          out.className = "inline-test-result muted";
        }
        try {
          const payload = state._ytModalTargetUrl ? { target_url: state._ytModalTargetUrl } : {};
          const res = await (await apiFetch("/api/youtube/browser/open", { method: "POST", body: payload })).json();
          if (opGen !== state._ytModalOpenGen) return;
          state._ytShowPasskeyHint = true;
          updateYoutubeCapsuleUi(res);
          const msg = res.already_open ? t("modal.yt_browser_already_open") : t("modal.yt_browser_open_ok");
          if (out) {
            out.textContent = msg;
            out.className = "inline-test-result text-ok";
          }
          showToast(msg);
        } catch (err) {
          if (opGen === state._ytModalOpenGen) {
            state._ytShowPasskeyHint = true;
            updateYoutubeCapsuleUi(state._lastYtAuth || {});
            const msg = formatErr(err);
            if (out) {
              out.textContent = msg;
              out.className = "inline-test-result text-danger";
            }
            showToast(msg, true);
          }
        } finally {
          state._ytAuthBusy = false;
          syncYtAuthBusyUi();
        }
      });
    }
    if ($("btnSyncYtBrowserLogin")) {
      $("btnSyncYtBrowserLogin").addEventListener("click", async () => {
        if (state._ytAuthBusy) return;
        const opGen = state._ytModalOpenGen;
        const out = $("ytBrowserActionResult");
        const frozenCtx = state._ytModalResumeCtx ? { ...state._ytModalResumeCtx } : null;
        const allowGuest = Boolean($("chkYtGuestPass") && $("chkYtGuestPass").checked);
        state._ytAuthBusy = true;
        syncYtAuthBusyUi();
        if (out) {
          out.textContent = t("modal.yt_browser_syncing");
          out.className = "inline-test-result muted";
        }
        try {
          const res = await (await apiFetch("/api/youtube/browser/sync", {
            method: "POST",
            body: { allow_guest_pass: allowGuest },
          })).json();
          if (opGen !== state._ytModalOpenGen) return;
          state._ytShowPasskeyHint = res.closed === false;
          updateYoutubeCapsuleUi(res);
          const closedOk = res.closed !== false;
          const okMsg = closedOk
            ? t("modal.yt_browser_sync_ok", { count: res.cookies_count || 0 })
            : t("modal.yt_browser_sync_close_warn", { count: res.cookies_count || 0 });
          if (out) {
            out.textContent = okMsg;
            out.className = closedOk ? "inline-test-result text-ok" : "inline-test-result text-warn";
          }
          showToast(okMsg, !closedOk);
          if (frozenCtx && closedOk && res.has_cookies === true) {
            closeYoutubeModal();
            await resumePendingYoutubeOrJob(frozenCtx);
          }
        } catch (err) {
          if (opGen === state._ytModalOpenGen) {
            state._ytShowPasskeyHint = true;
            const msg = formatErr(err);
            if (err && err.payload && typeof err.payload.browser_open === "boolean") {
              updateYoutubeCapsuleUi(err.payload);
            } else {
              updateYoutubeCapsuleUi(state._lastYtAuth || {});
            }
            if (out) {
              out.textContent = msg;
              out.className = "inline-test-result text-danger";
            }
            showToast(msg, true);
          }
        } finally {
          state._ytAuthBusy = false;
          updateYoutubeCapsuleUi(state._lastYtAuth || {});
        }
      });
    }
    if ($("btnCloseYtBrowserLogin")) {
      $("btnCloseYtBrowserLogin").addEventListener("click", async () => {
        if (state._ytAuthBusy) return;
        const opGen = state._ytModalOpenGen;
        const out = $("ytBrowserActionResult");
        state._ytAuthBusy = true;
        syncYtAuthBusyUi();
        try {
          const res = await (await apiFetch("/api/youtube/browser/close", { method: "POST" })).json();
          if (opGen !== state._ytModalOpenGen) return;
          state._ytShowPasskeyHint = false;
          updateYoutubeCapsuleUi(res);
          if (out) {
            out.textContent = t("modal.yt_browser_closed_ok");
            out.className = "inline-test-result muted";
          }
        } catch (err) {
          if (opGen === state._ytModalOpenGen) {
            if (err && err.payload) updateYoutubeCapsuleUi(err.payload);
            showToast(formatErr(err), true);
          }
        } finally {
          state._ytAuthBusy = false;
          syncYtAuthBusyUi();
        }
      });
    }
    if ($("btnYtSkipLoginRetry")) {
      $("btnYtSkipLoginRetry").addEventListener("click", async () => {
        const frozenCtx = state._ytModalResumeCtx ? { ...state._ytModalResumeCtx } : null;
        closeYoutubeModal();
        await resumePendingYoutubeOrJob(frozenCtx);
      });
    }
    if ($("btnSwitchToCreatorPane")) {
      $("btnSwitchToCreatorPane").addEventListener("click", () => {
        const target = state._pendingMismatchCreatorUrl || $("singleUrlInput").value.trim();
        clearMismatchBars();
        hideAndResetSingleProgress();
        setCapturePane("creator");
        $("creatorUrlInput").value = target;
        $("btnHarvestCreator").focus();
      });
    }
    if ($("btnSwitchToSinglePane")) {
      $("btnSwitchToSinglePane").addEventListener("click", () => {
        const target = state._pendingMismatchSingleUrl || $("creatorUrlInput").value.trim();
        clearMismatchBars();
        setCapturePane("single");
        $("singleUrlInput").value = target;
        $("btnCaptureSingle").focus();
      });
    }
    if ($("btnJobVerifyAuth")) $("btnJobVerifyAuth").addEventListener("click", triggerActiveJobVerify);
    if ($("btnBatchBannerVerify")) $("btnBatchBannerVerify").addEventListener("click", triggerActiveJobVerify);

    // Segmented controls
    $("segCaptureSingle").addEventListener("click", () => setCapturePane("single"));
    $("segCaptureCreator").addEventListener("click", () => setCapturePane("creator"));
    $("segDistillCopy").addEventListener("click", () => setDistillPane("copy_prompt", true));
    $("segDistillApi").addEventListener("click", () => setDistillPane("api_auto", true));

    // Sync topic dropdowns across all 3 tabs
    $("activeDomainSelect").addEventListener("change", () => setActiveDomain($("activeDomainSelect").value));
    $("distillDomainMirror").addEventListener("change", () => setActiveDomain($("distillDomainMirror").value));
    if ($("libraryDomainSelect")) {
      $("libraryDomainSelect").addEventListener("change", () => setActiveDomain($("libraryDomainSelect").value));
    }

    $("singlePerspectiveSelect").addEventListener("change", updateNoteBoxByPerspective);
    if ($("singleNoteInput")) {
      $("singleNoteInput").addEventListener("input", syncSingleNoteExpanded);
      $("singleNoteInput").addEventListener("blur", syncSingleNoteExpanded);
    }
    $("btnDetectProxyOnboard").addEventListener("click", () => detectProxyIntoInput("onboardYtProxy", "onboardProxyHint"));
    $("btnDetectProxySettings").addEventListener("click", () => detectProxyIntoInput("setYtProxy"));
    $("btnGoConfigApi").addEventListener("click", jumpToSettingsApiCard);

    // Settings LLM/VLM connection tests
    $("btnTestLlm").addEventListener("click", () => testModelEndpoint("llm"));
    $("btnTestVlm").addEventListener("click", () => testModelEndpoint("vlm"));

    // Copy-prompt radio card styling & single target toggle
    const updateCopySingleRow = () => {
      const checked = document.querySelector('input[name="copyTaskAction"]:checked');
      const isSingle = Boolean(checked && checked.value === "single_breakdown");
      if ($("copySingleTargetRow")) $("copySingleTargetRow").classList.toggle("hidden", !isSingle);
    };
    document.querySelectorAll('input[name="copyTaskAction"]').forEach((radio) => {
      radio.addEventListener("change", () => {
        document.querySelectorAll("#copyTaskGrid .radio-card").forEach((card) => {
          const inp = card.querySelector('input[type="radio"]');
          card.classList.toggle("selected", Boolean(inp && inp.checked));
        });
        updateCopySingleRow();
      });
    });
    updateCopySingleRow();

    // Sync single work selectors between Copy Prompt & API Auto panes
    if ($("copySingleWorkSelect")) {
      $("copySingleWorkSelect").addEventListener("change", () => {
        if ($("distillWorkSelect").value !== $("copySingleWorkSelect").value) {
          $("distillWorkSelect").value = $("copySingleWorkSelect").value;
          updateSingleVlmWarning();
        }
      });
    }
    $("distillWorkSelect").addEventListener("change", () => {
      if ($("copySingleWorkSelect") && $("copySingleWorkSelect").value !== $("distillWorkSelect").value) {
        $("copySingleWorkSelect").value = $("distillWorkSelect").value;
      }
    });

    // Onboarding embedded language toggle
    if ($("btnOnboardLangToggle")) {
      $("btnOnboardLangToggle").addEventListener("click", () => {
        setLang(state.lang === "en" ? "zh-CN" : "en");
      });
    }

    // API Key password eye toggles
    const bindEyeToggle = (btnId, inputId) => {
      const btn = $(btnId);
      const inp = $(inputId);
      if (!btn || !inp) return;
      btn.addEventListener("click", () => {
        inp.type = inp.type === "password" ? "text" : "password";
      });
    };
    bindEyeToggle("btnToggleLlmKeyVis", "setLlmApiKey");
    bindEyeToggle("btnToggleVlmKeyVis", "setVlmApiKey");

    // Agent pack scope/tier stats refresh
    $("agentPackScope").addEventListener("change", () => refreshAgentPackStats().catch(() => {}));

    // Topbar stop / manual
    $("btnStopTask").addEventListener("click", async () => {
      try {
        const res = await (await apiFetch("/api/tasks/stop", { method: "POST" })).json();
        updateSuspendedBanner(null);
        showToast(res.task.message);
        stopTaskPolling();
        await refreshStatus();
      } catch (err) { showToast(formatErr(err), true); }
    });
    $("btnOpenManual").addEventListener("click", () => $("manualDrawer").classList.remove("hidden"));
    $("btnCloseManual").addEventListener("click", () => $("manualDrawer").classList.add("hidden"));
    $("manualDrawer").addEventListener("click", (e) => {
      if (e.target === $("manualDrawer")) $("manualDrawer").classList.add("hidden");
    });

    // Topic Manager modal
    $("btnOpenTopicManager").addEventListener("click", openTopicManagerModal);
    $("btnCloseTopicManager").addEventListener("click", () => $("topicManagerModal").classList.add("hidden"));

    // Resume / Verify / Discard
    $("btnResumeTask").addEventListener("click", () => triggerResumeFlow());
    $("btnBannerResume").addEventListener("click", () => triggerResumeFlow());
    $("btnBannerVerify").addEventListener("click", triggerVerifySuspendedTask);
    if ($("btnBannerDiscard")) {
      $("btnBannerDiscard").addEventListener("click", triggerDiscardSuspendedTask);
    }

    // Add topic modal (auto-prefill universal 5-rule skeleton)
    $("btnOpenDomainModal").addEventListener("click", async () => {
      $("domainModal").classList.remove("hidden");
      if ($("newDomainRuleInput")) {
        try {
          const labelVal = $("newDomainLabel").value.trim();
          const sk = await (await apiFetch(`/api/domains/default_rule_skeleton?lang=${encodeURIComponent(state.lang)}&label=${encodeURIComponent(labelVal)}`)).json();
          $("newDomainRuleInput").value = sk.markdown || "";
        } catch (_) {}
      }
    });
    $("btnCancelDomain").addEventListener("click", () => $("domainModal").classList.add("hidden"));
    $("btnConfirmDomain").addEventListener("click", async () => {
      try {
        const label = $("newDomainLabel").value.trim();
        const rawSlug = $("newDomainSlug").value.trim();
        const ruleMd = $("newDomainRuleInput") ? $("newDomainRuleInput").value.trim() : "";
        const res = await (await apiFetch("/api/domains", {
          method: "POST",
          body: {
            label,
            slug: rawSlug || label,
            lens_id: $("newDomainLens").value,
            rule_markdown: ruleMd,
            lang: state.lang,
          },
        })).json();
        state.settings.domains = res.domains;
        populateSelectors();
        setActiveDomain(res.domain.slug, { refreshOverview: false });
        $("domainModal").classList.add("hidden");
        $("newDomainLabel").value = "";
        $("newDomainSlug").value = "";
        if ($("newDomainRuleInput")) $("newDomainRuleInput").value = "";
        showToast(res.domain.label);
        await loadDistillOverview();
      } catch (err) { showToast(formatErr(err), true); }
    });

    // Edit topic rule modal (+ restore default)
    $("btnOpenRuleModal").addEventListener("click", openRuleEditorModal);
    $("btnCancelRule").addEventListener("click", () => $("ruleModal").classList.add("hidden"));
    $("btnGenerateRuleFromIntent").addEventListener("click", async () => {
      const intent = $("customRuleIntent").value.trim();
      if (!intent) { showToast(t("modal.rule_intent_ph"), true); return; }
      const slug = $("activeDomainSelect").value;
      try {
        const res = await (await apiFetch(`/api/domains/${encodeURIComponent(slug)}/lens`, {
          method: "PUT",
          body: { intent, ui_lang: state.lang },
        })).json();
        $("customRuleMarkdown").value = res.markdown || "";
        showToast("OK");
      } catch (err) { showToast(formatErr(err), true); }
    });
    $("btnResetRule").addEventListener("click", async () => {
      const slug = $("activeDomainSelect").value;
      try {
        const res = await (await apiFetch(`/api/domains/${encodeURIComponent(slug)}/lens`, { method: "DELETE" })).json();
        $("customRuleMarkdown").value = state.lang === "en"
          ? (res.default_markdown_en || res.default_markdown_zh || "")
          : (res.default_markdown_zh || "");
        showToast(t("modal.rule_btn_reset") + " OK");
      } catch (err) { showToast(formatErr(err), true); }
    });
    $("btnSaveRule").addEventListener("click", async () => {
      const slug = $("activeDomainSelect").value;
      try {
        await apiFetch(`/api/domains/${encodeURIComponent(slug)}/lens`, {
          method: "PUT",
          body: {
            markdown: $("customRuleMarkdown").value.trim(),
            intent: $("customRuleIntent").value.trim(),
            ui_lang: state.lang,
          },
        });
        $("ruleModal").classList.add("hidden");
        showToast(t("modal.rule_btn_save") + " OK");
      } catch (err) { showToast(formatErr(err), true); }
    });

    // Move & Delete item modals
    $("btnCancelMoveItem").addEventListener("click", () => $("moveItemModal").classList.add("hidden"));
    $("btnConfirmMoveItem").addEventListener("click", async () => {
      const item = state.pendingMoveItem;
      if (!item) return;
      const targetDomain = $("moveTargetDomainSelect").value;
      try {
        await apiFetch("/api/items/move", {
          method: "POST",
          body: { work_uid: item.work_uid || "", doc_path: item.doc_path || "", target_domain: targetDomain },
        });
        $("moveItemModal").classList.add("hidden");
        state.pendingMoveItem = null;
        showToast(t("modal.move_confirm") + " -> " + domainLabelBySlug(targetDomain));
        await loadItems();
        await loadDistillOverview();
        await loadLibraryTree($("libSearchInput").value);
        if (state.currentDoc && item.doc_path && state.currentDoc.rel_path === item.doc_path) {
          resetReaderToEmpty();
        }
      } catch (err) {
        showToast(formatErr(err), true);
      }
    });

    $("btnCancelDeleteItem").addEventListener("click", () => $("deleteItemModal").classList.add("hidden"));
    $("btnConfirmDeleteItem").addEventListener("click", async () => {
      const item = state.pendingDeleteItem;
      if (!item) return;
      try {
        await apiFetch("/api/items/delete", {
          method: "POST",
          body: {
            work_uid: item.work_uid || "",
            doc_path: item.doc_path || "",
            delete_media: $("chkDeleteLocalMedia").checked,
          },
        });
        $("deleteItemModal").classList.add("hidden");
        state.pendingDeleteItem = null;
        showToast(t("modal.delete_confirm") + " OK");
        await loadItems();
        await loadDistillOverview();
        await loadLibraryTree($("libSearchInput").value);
        if (state.currentDoc) resetReaderToEmpty();
      } catch (err) {
        showToast(formatErr(err), true);
      }
    });

    // Capture single
    $("btnCaptureSingle").addEventListener("click", async () => {
      clearMismatchBars();
      const rawUrl = $("singleUrlInput").value.trim();
      if (!rawUrl) {
        hideAndResetSingleProgress();
        showToast(t("capture.url_placeholder"), true);
        return;
      }
      const mismatch = inspectInputUrlMismatch(rawUrl, "single");
      if (mismatch && mismatch.suggested_mode === "creator") {
        hideAndResetSingleProgress();
        showMismatchBar("single", mismatch.normalized_url);
        showToast(t("capture.mismatch_to_creator"), true);
        return;
      }
      $("singleProgressBox").classList.remove("hidden");
      $("singleProgressStats").textContent = "...";
      $("singleProgressFill").style.width = "";
      $("singleProgressFill").classList.add("indeterminate");
      $("singleProgressDetail").textContent = t("stage.resolving");
      startTaskPolling();
      try {
        const resp = await apiFetch("/api/singles/capture", {
          method: "POST",
          body: {
            url: rawUrl,
            domain: $("activeDomainSelect").value,
            perspective: $("singlePerspectiveSelect").value,
            visual_demo: $("chkVisualDemo").checked,
            retain_raw_media: $("chkRetainRaw").checked,
            user_note: $("singleNoteInput").value.trim(),
          },
        });
        const res = await resp.json();
        if (resp.status === 202 || res.ok === false || res.status === "waiting_verification") {
          hideAndResetSingleProgress();
          $("singleResultActions").classList.add("hidden");
          showToast(res.message || t("capture.banner_verify"), true);
        } else {
          $("singleProgressFill").classList.remove("indeterminate");
          $("singleProgressStats").textContent = "4 / 4";
          $("singleProgressFill").style.width = "100%";
          $("singleProgressDetail").textContent = t(`ctype.${res.content_type || "speech_standard"}`);
          state._lastCapturedSingle = {
            work_uid: res.work_uid || "",
            domain: $("activeDomainSelect").value,
            output_md_path: res.output_md_path || "",
            perspective: res.perspective || $("singlePerspectiveSelect").value,
            user_note: $("singleNoteInput").value.trim(),
            content_type: res.content_type || "speech_standard",
          };
          $("singleResultLabel").textContent = `${t(`ctype.${res.content_type || "speech_standard"}`)} · ${res.item_id || ""}`;
          $("singleResultActions").classList.remove("hidden");
          showToast(`OK (${t(`ctype.${res.content_type || "speech_standard"}`)})`);
        }
        await loadItems();
        await loadDistillOverview();
        await refreshStatus();
      } catch (err) {
        hideAndResetSingleProgress();
        $("singleResultActions").classList.add("hidden");
        if (err && err.payload && err.payload.code === "TARGET_KIND_MISMATCH") {
          showMismatchBar("single", String(err.payload.normalized_url || rawUrl));
        }
        showToast(formatErr(err), true);
      } finally {
        stopTaskPolling();
        $("singleWhisperDlAlert").classList.add("hidden");
        await refreshStatus().catch(() => {});
      }
    });

    // Capture creator batch (v1.1.0 async two-layer job engine)
    $("btnHarvestCreator").addEventListener("click", async () => {
      clearMismatchBars();
      const maxVal = $("creatorMaxItems").value.trim();
      const targetUrl = $("creatorUrlInput").value.trim();
      if (!targetUrl) {
        if (!state.activeJobId) $("creatorProgressBox").classList.add("hidden");
        showToast(t("capture.creator_url_placeholder"), true);
        return;
      }
      const mismatch = inspectInputUrlMismatch(targetUrl, "creator");
      if (mismatch && mismatch.suggested_mode === "single") {
        if (!state.activeJobId) $("creatorProgressBox").classList.add("hidden");
        showMismatchBar("creator", mismatch.normalized_url);
        showToast(t("capture.mismatch_to_single"), true);
        return;
      }
      $("creatorHarvestStatus").textContent = t("capture.harvest_scanning");
      $("creatorProgressBox").classList.remove("hidden");
      const reqId = (window.crypto && window.crypto.randomUUID) ? window.crypto.randomUUID() : `req_${Date.now()}_${Math.random().toString(16).slice(2)}`;
      try {
        const reqBody = {
          job_kind: "creator_harvest",
          target_url: targetUrl,
          domain: $("activeDomainSelect").value,
          creator_name: $("creatorNameInput").value.trim(),
          since_date: $("creatorSinceDate").value.trim(),
          force_full_rescan: $("chkCreatorForceRescan").checked,
          visual_demo: $("chkCreatorVisualDemo").checked,
          client_request_id: reqId,
        };
        // P1-05: Omit max_items when left blank so backend applies default cap rule
        if (maxVal !== "") {
          const parsedMax = Number(maxVal);
          reqBody.max_items = Number.isInteger(parsedMax) ? parsedMax : maxVal;
        }
        const resp = await apiFetch("/api/jobs/capture", {
          method: "POST",
          body: reqBody,
        });
        const res = await resp.json();
        if (res.job && res.job.job_id) {
          state.jobDetailPage = 1;
          renderJobReport(res.job, []);
          pollJobStatus(res.job.job_id);
        }
      } catch (err) {
        if (!state.activeJobId) $("creatorProgressBox").classList.add("hidden");
        if (err && err.payload && err.payload.code === "TARGET_KIND_MISMATCH") {
          showMismatchBar("creator", String(err.payload.normalized_url || targetUrl));
        }
        const msg = formatErr(err);
        $("creatorHarvestStatus").textContent = t("capture.harvest_failed", { msg });
        showToast(msg, true);
      }
    });

    // Batch report controls
    $("btnJobPause").addEventListener("click", async () => {
      if (!state.activeJobId) return;
      try {
        const data = await (await apiFetch(`/api/jobs/${encodeURIComponent(state.activeJobId)}/pause`, { method: "POST" })).json();
        renderJobReport(data.job);
      } catch (err) { showToast(formatErr(err), true); }
    });
    $("btnJobResume").addEventListener("click", async () => {
      if (!state.activeJobId) return;
      if (state.activeJob && state.activeJob.status === "paused_auth") {
        const plat = String(state.activeJob.platform || "").toLowerCase();
        if (plat === "youtube") {
          await refreshYoutubeAuthStatus();
          if (state._lastYtAuth && state._lastYtAuth.verification_required) {
            await openYoutubeModal({ targetUrl: String(state.activeJob.target_url || ""), jobId: state.activeJob.job_id });
            showToast(t("batch.alert_auth"), true);
            return;
          }
        } else if (plat === "douyin") {
          await refreshDouyinAuthStatus({ quiet: true });
          if (!(state._lastDouyinAuth && state._lastDouyinAuth.logged_in)) {
            await triggerVerifyDouyin("", { targetUrl: String(state.activeJob.target_url || "") });
            return;
          }
        }
      }
      try {
        const data = await (await apiFetch(`/api/jobs/${encodeURIComponent(state.activeJobId)}/resume`, { method: "POST" })).json();
        renderJobReport(data.job);
        pollJobStatus(data.job.job_id);
      } catch (err) { showToast(formatErr(err), true); }
    });
    $("btnJobCancel").addEventListener("click", async () => {
      if (!state.activeJobId) return;
      try {
        const data = await (await apiFetch(`/api/jobs/${encodeURIComponent(state.activeJobId)}/cancel`, { method: "POST" })).json();
        stopJobPolling();
        renderJobReport(data.job);
      } catch (err) { showToast(formatErr(err), true); }
    });
    $("btnJobArchive").addEventListener("click", async () => {
      if (!state.activeJobId) return;
      try {
        await apiFetch(`/api/jobs/${encodeURIComponent(state.activeJobId)}/archive`, { method: "POST" });
        stopJobPolling();
        $("batchReportCard").classList.add("hidden");
        state.activeJobId = "";
        state.activeJob = null;
        showToast(t("batch.archived_ok"));
      } catch (err) { showToast(formatErr(err), true); }
    });
    $("btnJobRetryFailed").addEventListener("click", async () => {
      if (!state.activeJobId) return;
      try {
        const data = await (await apiFetch(`/api/jobs/${encodeURIComponent(state.activeJobId)}/retry_failed`, { method: "POST" })).json();
        showToast(t("batch.retry_started"));
        if (data.job) {
          renderJobReport(data.job, []);
          pollJobStatus(data.job.job_id);
        }
      } catch (err) { showToast(formatErr(err), true); }
    });
    $("btnJobRebuildRemaining").addEventListener("click", async () => {
      if (!state.activeJobId) return;
      const includeUpcoming = Boolean($("chkIncludeUpcoming") && $("chkIncludeUpcoming").checked);
      const scope = includeUpcoming ? "include_upcoming" : "unfinished_all";
      const resumeDiscovery = Boolean(state.activeJob && !state.activeJob.discovery_complete);
      try {
        const data = await (await apiFetch(`/api/jobs/${encodeURIComponent(state.activeJobId)}/rebuild_remaining`, {
          method: "POST",
          body: { scope, resume_discovery: resumeDiscovery },
        })).json();
        showToast(t("batch.retry_started"));
        if (data.job) {
          renderJobReport(data.job, []);
          pollJobStatus(data.job.job_id);
        }
      } catch (err) { showToast(formatErr(err), true); }
    });
    $("btnBatchToggleDetail").addEventListener("click", async () => {
      state.jobDetailExpanded = !state.jobDetailExpanded;
      if (state.jobDetailExpanded && state.activeJobId) {
        await fetchAndApplyActiveJobDetail(state.activeJobId, state.jobDetailPage || 1, state.jobDetailFilter || "all");
        return;
      }
      renderBatchItemsDetail();
    });
    if ($("btnBatchPrevPage")) {
      $("btnBatchPrevPage").addEventListener("click", async () => {
        if (!state.activeJobId || (state.jobDetailPage || 1) <= 1) return;
        state.jobDetailPage -= 1;
        await fetchAndApplyActiveJobDetail(state.activeJobId, state.jobDetailPage, state.jobDetailFilter || "all");
      });
    }
    if ($("btnBatchNextPage")) {
      $("btnBatchNextPage").addEventListener("click", async () => {
        if (!state.activeJobId) return;
        const totalPages = Math.max(1, Math.ceil((state.jobDetailTotal || 0) / state.jobDetailLimit));
        if ((state.jobDetailPage || 1) >= totalPages) return;
        state.jobDetailPage += 1;
        await fetchAndApplyActiveJobDetail(state.activeJobId, state.jobDetailPage, state.jobDetailFilter || "all");
      });
    }
    document.querySelectorAll("[data-kpi-filter]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        state.jobDetailFilter = btn.getAttribute("data-kpi-filter") || "all";
        state.jobDetailPage = 1;
        state.jobDetailExpanded = true;
        if (state.activeJobId) {
          await fetchAndApplyActiveJobDetail(state.activeJobId, 1, state.jobDetailFilter);
          return;
        }
        renderBatchItemsDetail();
      });
    });

    // Recent items filter pills & topic retry pool
    document.querySelectorAll("[data-item-filter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.itemStatusFilter = btn.getAttribute("data-item-filter") || "all";
        document.querySelectorAll("[data-item-filter]").forEach((b) => {
          b.classList.toggle("active", b === btn);
        });
        loadItems();
      });
    });
    $("btnTopicRetryFailed").addEventListener("click", async () => {
      const domain = $("activeDomainSelect").value;
      const includeUpcoming = Boolean($("chkIncludeUpcoming") && $("chkIncludeUpcoming").checked);
      try {
        // P2-04: Cross-history domain-wide aggregation endpoint
        const resp = await apiFetch(`/api/domains/${encodeURIComponent(domain)}/retry_failed`, {
          method: "POST",
          body: { include_upcoming: includeUpcoming },
        });
        const data = await resp.json();
        const jobList = Array.isArray(data.jobs) ? data.jobs : (data.job ? [data.job] : []);
        const suffix = jobList.length > 1 ? ` (${jobList.length} / ${data.total_items || 0})` : "";
        showToast(t("batch.retry_started") + suffix);
        if (data.job) {
          setCapturePane("creator");
          state.jobDetailPage = 1;
          renderJobReport(data.job, []);
          pollJobStatus(data.job.job_id);
        }
      } catch (err) {
        if (err && err.payload && err.payload.code === "NO_RETRYABLE_ITEMS") {
          showToast(t("batch.no_retryable_items"), true);
          return;
        }
        showToast(formatErr(err), true);
      }
    });

    // Recovery alert banner buttons
    $("btnRecoveryJump").addEventListener("click", async () => {
      switchTab("capture");
      setCapturePane("creator");
      if (state.interruptedJobs && state.interruptedJobs.length > 0) {
        stopJobPolling();
        const target = state.interruptedJobs[0];
        const detail = await (await apiFetch(`/api/jobs/${encodeURIComponent(target.job_id)}?limit=200`)).json();
        renderJobReport(detail.job, detail.items || []);
      }
      $("recoveryAlertBanner").classList.add("hidden");
    });
    $("btnRecoveryDismiss").addEventListener("click", () => {
      $("recoveryAlertBanner").classList.add("hidden");
    });

    // Native directory pickers (desktop mode only)
    document.querySelectorAll("[data-pick-dir]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        if (!(state.isDesktop && window.pywebview && window.pywebview.api)) return;
        const purpose = btn.getAttribute("data-pick-dir");
        const targetId = btn.getAttribute("data-pick-target");
        const curVal = targetId && $(targetId) ? $(targetId).value.trim() : "";
        try {
          const res = await window.pywebview.api.pick_directory(purpose, curVal);
          if (res && !res.cancelled && res.ok && res.path && $(targetId)) {
            $(targetId).value = res.path;
          }
        } catch (err) {
          showToast(formatErr(err), true);
        }
      });
    });

    // Intercept external links inside desktop WebView2 shell
    document.addEventListener("click", (ev) => {
      if (!(state.isDesktop && window.pywebview && window.pywebview.api)) return;
      const anchor = ev.target && ev.target.closest ? ev.target.closest("a[href]") : null;
      if (!anchor) return;
      const href = anchor.getAttribute("href") || "";
      if (/^https?:\/\//i.test(href) && !href.startsWith(window.location.origin)) {
        ev.preventDefault();
        window.pywebview.api.open_external_url(href).catch(() => {});
      }
    });

    $("btnRefreshItems").addEventListener("click", () => loadItems());
    $("btnRefreshOverview").addEventListener("click", () => loadDistillOverview());

    // Distill mode 1: Copy prompt (+ exact single_breakdown binding)
    $("btnGenCopyPrompt").addEventListener("click", async () => {
      const checked = document.querySelector('input[name="copyTaskAction"]:checked');
      const action = checked ? checked.value : "distill_incremental";
      const bodyPayload = {
        domain: $("activeDomainSelect").value,
        action,
        perspective: (action === "single_breakdown" && $("copySinglePerspectiveSelect"))
          ? $("copySinglePerspectiveSelect").value
          : $("singlePerspectiveSelect").value,
      };
      if (action === "single_breakdown") {
        bodyPayload.work_uid = $("copySingleWorkSelect") ? $("copySingleWorkSelect").value : "";
        bodyPayload.user_note = $("copySingleNoteInput") ? $("copySingleNoteInput").value.trim() : "";
        if (!bodyPayload.work_uid) {
          showToast(t("distill.single_empty"), true);
          return;
        }
      }
      try {
        const res = await (await apiFetch("/api/mode_b/prompt", {
          method: "POST",
          body: bodyPayload,
        })).json();
        if (action === "single_breakdown" && res.bound_work_uid && res.bound_work_uid !== bodyPayload.work_uid) {
          showToast(`Binding mismatch: expected ${bodyPayload.work_uid}, got ${res.bound_work_uid}`, true);
          return;
        }
        $("copyPromptOutput").value = res.prompt;
        if (navigator.clipboard && navigator.clipboard.writeText) {
          try {
            await navigator.clipboard.writeText(res.prompt);
            showToast(t("distill.btn_copy_prompt") + " OK");
            return;
          } catch (_) {}
        }
        showToast("OK");
      } catch (err) { showToast(formatErr(err), true); }
    });

    // Quick handoff buttons below single capture
    if ($("btnQuickViewDraft")) {
      $("btnQuickViewDraft").addEventListener("click", async () => {
        const last = state._lastCapturedSingle;
        if (!last || !last.output_md_path) return;
        switchTab("library");
        await loadLibraryTree($("libSearchInput").value);
        await openDoc(last.output_md_path);
      });
    }
    if ($("btnQuickCopyPrompt")) {
      $("btnQuickCopyPrompt").addEventListener("click", () => {
        if (state._lastCapturedSingle) handoffToDistillCopy(state._lastCapturedSingle);
      });
    }
    if ($("btnQuickApiDistill")) {
      $("btnQuickApiDistill").addEventListener("click", () => {
        if (state._lastCapturedSingle) handoffToDistillApi(state._lastCapturedSingle);
      });
    }

    $("btnOpenMediaDir").addEventListener("click", () => apiFetch("/api/open_media_dir", { method: "POST", body: {} }));
    $("btnOpenMediaDirFromWarn").addEventListener("click", () => apiFetch("/api/open_media_dir", { method: "POST", body: {} }));

    $("btnScanSyncStatus").addEventListener("click", async () => {
      const res = await (await apiFetch("/api/mode_b/sync_status", {
        method: "POST",
        body: { domain: $("activeDomainSelect").value },
      })).json();
      const box = $("syncStatusBox");
      const badges = [];
      for (const c of (res.creators || [])) {
        const stLabel = t(`distill.sync_${c.status || "pending"}`);
        badges.push(`<span class="badge ${escapeHtml(c.status)}">${escapeHtml(c.creator)}: ${escapeHtml(stLabel)}</span>`);
      }
      if (res.singles && (res.counts.singles_total || 0) > 0) {
        const sBadge = t("distill.sync_singles_badge", {
          done: res.counts.singles_distilled || 0,
          tot: res.counts.singles_total || 0,
        });
        badges.push(`<span class="badge ${res.counts.singles_pending > 0 ? "updated" : "fused"}">${escapeHtml(sBadge)}</span>`);
      }
      box.innerHTML = badges.length ? badges.join("") : `<span class="muted">${escapeHtml(t("distill.no_singles"))}</span>`;
      await loadDistillOverview();
    });

    // Distill mode 2: API Auto
    $("btnPlanBatchedDistill").addEventListener("click", () => launchBatchPlanModal(null));
    $("btnResumeBatchJob").addEventListener("click", () => {
      if (state.incompleteJob) launchBatchPlanModal(state.incompleteJob);
    });
    $("distillWorkSelect").addEventListener("change", updateSingleVlmWarning);

    $("btnEstimateDistill").addEventListener("click", async () => {
      const workUid = $("distillWorkSelect").value;
      if (!workUid) { showToast(t("distill.no_singles"), true); return; }
      try {
        const opt = $("distillWorkSelect").options[$("distillWorkSelect").selectedIndex];
        const ctype = opt ? (opt.getAttribute("data-ctype") || "speech_standard") : "speech_standard";
        const data = await (await apiFetch("/api/distill/estimate", {
          method: "POST",
          body: {
            work_uid: workUid,
            domain: $("activeDomainSelect").value,
            content_type: ctype,
            perspective: $("distillPerspectiveSelect").value,
          },
        })).json();
        const est = data.estimate;
        state.pendingCostAction = "single";
        $("costModalTitle").textContent = t("modal.cost_title");
        $("costModalBody").innerHTML = [
          t("modal.cost_single_type", {
            type: escapeHtml(t(`ctype.${data.content_type || "speech_standard"}`)),
            chars: data.text_chars || 0,
            sheets: data.image_sheet_count || 0,
          }),
          t("modal.cost_tokens", { in: est.input_tokens, out: est.output_tokens }),
          t("modal.cost_single_money", { est: est.estimated_cost_usd, cap: est.max_cost_usd }),
          data.missing_text ? `<span class="text-danger">${escapeHtml(t("modal.cost_missing_text"))}</span>` : "",
          data.vlm_blocked ? `<span class="text-danger">${escapeHtml(t("distill.vlm_warn"))}</span>` : "",
        ].filter(Boolean).join("<br/>");
        $("btnConfirmCost").disabled = Boolean(data.vlm_blocked || data.missing_text);
        $("costModal").classList.remove("hidden");
      } catch (err) { showToast(formatErr(err), true); }
    });

    $("btnCancelCost").addEventListener("click", () => {
      $("costModal").classList.add("hidden");
      state.pendingCostAction = null;
      state.pendingBatchPlan = null;
    });

    $("btnConfirmCost").addEventListener("click", async () => {
      $("costModal").classList.add("hidden");
      const action = state.pendingCostAction || "single";
      state.pendingCostAction = null;

      if (action === "batched" && state.pendingBatchPlan) {
        const req = state.pendingBatchPlan;
        state.pendingBatchPlan = null;
        startTaskPolling();
        renderBatchProgress({
          title: t("distill.progress_title"),
          completed: 0,
          total: 1,
          costUsd: 0,
          detail: t("distill.progress_waiting"),
          badgeText: t("distill.badge_running"),
        });
        try {
          const res = await (await apiFetch("/api/distill/run_batched", { method: "POST", body: req })).json();
          const doneBatches = Number(res.resumed_batches || 0) + Number(res.executed_batches || 0);
          renderBatchProgress({
            title: t("distill.badge_done"),
            completed: doneBatches,
            total: Number(res.total_batches || doneBatches),
            costUsd: res.total_cost_usd || 0,
            detail: `${(res.results || []).length} creators`,
            stateClass: "ok",
            badgeText: t("distill.badge_done"),
          });
          showToast(t("distill.badge_done"));
          await loadDistillOverview();
          await loadLibraryTree($("libSearchInput").value);
        } catch (err) {
          const isBudget = err.status === 402;
          const p = err.payload || {};
          renderBatchProgress({
            title: isBudget ? t("distill.badge_limit") : t("distill.badge_blocked"),
            completed: Number(p.completed_batches || 0),
            total: Number(p.total_batches || 0),
            costUsd: Number(p.total_cost_usd || 0),
            detail: formatErr(err),
            stateClass: "danger",
            badgeText: isBudget ? t("distill.badge_limit") : t("distill.badge_blocked"),
          });
          showToast(formatErr(err), true);
        } finally {
          stopTaskPolling();
          await refreshStatus().catch(() => {});
        }
        return;
      }

      try {
        const workUid = $("distillWorkSelect").value;
        const opt = $("distillWorkSelect").options[$("distillWorkSelect").selectedIndex];
        const ctype = opt ? (opt.getAttribute("data-ctype") || "speech_standard") : "speech_standard";
        const res = await (await apiFetch("/api/distill/run_single", {
          method: "POST",
          body: {
            domain: $("activeDomainSelect").value,
            work_uid: workUid,
            content_type: ctype,
            perspective: $("distillPerspectiveSelect").value,
          },
        })).json();
        $("distillOutput").textContent = res.markdown;
        $("distillOutput").classList.remove("hidden");
        showToast("OK");
        await loadDistillOverview();
        await loadLibraryTree($("libSearchInput").value);
      } catch (err) {
        $("distillOutput").textContent = formatErr(err);
        $("distillOutput").classList.remove("hidden");
        showToast(formatErr(err), true);
      }
    });

    $("btnRunFusionInc").addEventListener("click", async () => {
      try {
        const res = await (await apiFetch("/api/distill/fuse", {
          method: "POST",
          body: { domain: $("activeDomainSelect").value, fusion_mode: "incremental" },
        })).json();
        showToast(res.fused ? "OK" : res.message);
        await loadDistillOverview();
        await loadLibraryTree($("libSearchInput").value);
      } catch (err) { showToast(formatErr(err), true); }
    });

    $("btnRunFusionFull").addEventListener("click", async () => {
      try {
        const res = await (await apiFetch("/api/distill/fuse", {
          method: "POST",
          body: { domain: $("activeDomainSelect").value, fusion_mode: "full" },
        })).json();
        showToast(res.fused ? "OK" : res.message);
        await loadDistillOverview();
        await loadLibraryTree($("libSearchInput").value);
      } catch (err) { showToast(formatErr(err), true); }
    });

    // Library search, move, delete & exports
    $("libSearchInput").addEventListener("input", () => loadLibraryTree($("libSearchInput").value));

    $("btnReaderMove").addEventListener("click", () => {
      if (!state.currentDoc) return;
      const meta = state.currentDoc.item_meta || {};
      const srcDom = meta.domain || (state.currentDoc.rel_path.includes("/") ? state.currentDoc.rel_path.split("/")[0] : state.activeDomain);
      openMoveItemModal({
        work_uid: meta.work_uid || state.currentDoc.work_uid || "",
        source_domain: srcDom,
        title: meta.title || state.currentDoc.name,
        doc_path: state.currentDoc.rel_path,
      });
    });

    $("btnReaderDelete").addEventListener("click", () => {
      if (!state.currentDoc) return;
      const meta = state.currentDoc.item_meta || {};
      openDeleteItemModal({
        work_uid: meta.work_uid || state.currentDoc.work_uid || "",
        title: meta.title || state.currentDoc.name,
        doc_path: state.currentDoc.rel_path,
      });
    });

    $("btnExportAgentPack").addEventListener("click", async () => {
      const rawScope = $("agentPackScope").value || "topic:full";
      const domain = $("activeDomainSelect").value;
      if (rawScope === "doc" && !state.currentDoc) {
        showToast(t("library.empty_heading"), true);
        return;
      }
      const [scope, tier] = rawScope.startsWith("topic:") ? rawScope.split(":") : ["doc", "full"];
      if (state.isDesktop && window.pywebview && window.pywebview.api) {
        try {
          const res = await window.pywebview.api.save_export_file("agent_pack", {
            domain,
            scope,
            tier: tier || "full",
            doc: scope === "doc" && state.currentDoc ? state.currentDoc.rel_path : "",
          });
          if (res && res.cancelled) {
            showToast(t("desktop.export_cancelled"));
          } else if (res && res.ok) {
            showToastWithReveal(t("desktop.export_saved", { name: res.filename || "Agent_Knowledge_Pack.md" }), res.allowlist_id);
          } else {
            showToast((res && res.error) || "Export failed", true);
          }
        } catch (err) {
          showToast(formatErr(err), true);
        }
        return;
      }
      const qs = scope === "doc"
        ? `scope=doc&doc=${encodeURIComponent(state.currentDoc.rel_path)}`
        : `scope=topic&tier=${encodeURIComponent(tier || "full")}&domain=${encodeURIComponent(domain)}`;
      const exportLabel = scope === "doc" ? state.currentDoc.name : domainLabelBySlug(domain);
      try {
        const resp = await apiFetch(`/api/library/export_agent_pack?${qs}`);
        const blob = await resp.blob();
        const cd = resp.headers.get("Content-Disposition") || "";
        let fname = `${exportLabel}_Agent_Knowledge_Pack.md`;
        const mStar = cd.match(/filename\*=UTF-8''([^;]+)/i);
        if (mStar) fname = decodeURIComponent(mStar[1]);
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = fname;
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(url);
        showToast(fname);
      } catch (err) {
        showToast(formatErr(err), true);
      }
    });

    $("btnCopyRich").addEventListener("click", async () => {
      const html = $("readerContent").innerHTML;
      const plain = $("readerContent").innerText;
      if (navigator.clipboard && window.ClipboardItem) {
        try {
          await navigator.clipboard.write([
            new ClipboardItem({
              "text/html": new Blob([html], { type: "text/html" }),
              "text/plain": new Blob([plain], { type: "text/plain" }),
            }),
          ]);
          showToast("OK");
          return;
        } catch (_) {}
      }
      showToast("OK");
    });

    $("btnExportDocx").addEventListener("click", async () => {
      if (!state.currentDoc) return;
      if (state.isDesktop && window.pywebview && window.pywebview.api) {
        try {
          const res = await window.pywebview.api.save_export_file("docx", { doc: state.currentDoc.rel_path });
          if (res && res.cancelled) {
            showToast(t("desktop.export_cancelled"));
          } else if (res && res.ok) {
            showToastWithReveal(t("desktop.export_saved", { name: res.filename || "export.docx" }), res.allowlist_id);
          } else {
            showToast((res && res.error) || "Export failed", true);
          }
        } catch (err) {
          showToast(formatErr(err), true);
        }
        return;
      }
      const a = document.createElement("a");
      a.href = `/api/library/export_docx?doc=${encodeURIComponent(state.currentDoc.rel_path)}`;
      a.download = `${state.currentDoc.name.replace(/\.md$/i, "")}.docx`;
      document.body.appendChild(a);
      a.click();
      a.remove();
    });

    $("btnReaderRedownload").addEventListener("click", async () => {
      if (!state.currentDoc || !state.currentDoc.item_id) return;
      if (state.currentDoc.media_exists) {
        await apiFetch("/api/open_media_dir", { method: "POST", body: {} });
        return;
      }
      try {
        const workUid = (state.currentDoc.item_meta && state.currentDoc.item_meta.work_uid) || state.currentDoc.item_id;
        const resp = await apiFetch(`/api/items/${encodeURIComponent(state.currentDoc.item_id)}/redownload_media`, {
          method: "POST",
          body: { work_uid: workUid },
        });
        const data = await resp.json();
        if (resp.status === 202 || data.ok === false || data.status === "waiting_verification") {
          showToast(data.message || data.error || t("capture.banner_verify"), true);
          await refreshStatus();
          return;
        }
        await openDoc(state.currentDoc.rel_path);
      } catch (err) { showToast(formatErr(err), true); }
    });

    $("btnReaderReextract").addEventListener("click", async () => {
      if (!state.currentDoc || !state.currentDoc.item_id) return;
      try {
        const workUid = (state.currentDoc.item_meta && state.currentDoc.item_meta.work_uid) || state.currentDoc.item_id;
        const resp = await apiFetch(`/api/items/${encodeURIComponent(state.currentDoc.item_id)}/redownload_media`, {
          method: "POST",
          body: { work_uid: workUid, reextract_visual_demo: true },
        });
        const data = await resp.json();
        if (resp.status === 202 || data.ok === false || data.status === "waiting_verification") {
          showToast(data.message || data.error || t("capture.banner_verify"), true);
          await refreshStatus();
          return;
        }
        await loadLibraryTree($("libSearchInput").value);
        await openDoc(state.currentDoc.rel_path);
      } catch (err) { showToast(formatErr(err), true); }
    });

    // Settings & Onboarding
    $("btnReplayOnboarding").addEventListener("click", openOnboardingModal);

    $("btnOnboardSkip").addEventListener("click", async () => {
      try {
        const res = await (await apiFetch("/api/settings", {
          method: "PUT",
          body: { onboarding_done: true, ui_language: state.lang },
        })).json();
        state.settings = res.settings;
        $("onboardingModal").classList.add("hidden");
      } catch (err) { showToast(formatErr(err), true); }
    });

    $("btnOnboardSave").addEventListener("click", async () => {
      try {
        const mode = $("onboardDistillMode").value;
        const patch = {
          onboarding_done: true,
          ui_language: state.lang,
          preferred_distill_mode: mode,
          network: { youtube_proxy: $("onboardYtProxy").value.trim() },
          compute: { output_language: $("onboardOutputLang").value },
        };
        const dir = $("onboardCorpusDir").value.trim();
        if (dir) patch.paths = { corpus_library_dir: dir };
        const res = await (await apiFetch("/api/settings", { method: "PUT", body: patch })).json();
        state.settings = res.settings;
        fillSettingsForm();
        setDistillPane(mode, false);
        $("onboardingModal").classList.add("hidden");
        await refreshYoutubeAuthStatus();
        showToast("OK");
      } catch (err) { showToast(formatErr(err), true); }
    });

    if ($("chipGpu")) {
      $("chipGpu").addEventListener("click", () => {
        if ($("chipGpu").classList.contains("chip-upgradable")) {
          jumpToComputeSettings();
        }
      });
      $("chipGpu").addEventListener("keydown", (ev) => {
        if ((ev.key === "Enter" || ev.key === " ") && $("chipGpu").classList.contains("chip-upgradable")) {
          ev.preventDefault();
          jumpToComputeSettings();
        }
      });
    }
    if ($("setWhisperModel")) {
      $("setWhisperModel").addEventListener("change", updateCpuLargeModelHint);
    }
    if ($("btnInstallCudaRuntime")) {
      $("btnInstallCudaRuntime").addEventListener("click", async () => {
        try {
          state._cudaInstallActive = true;
          const resp = await apiFetch("/api/system/cuda-runtime/install", { method: "POST" });
          const data = await resp.json();
          if (data.hardware) renderGpuChip(data.hardware);
          if (data.already_ready) {
            state._cudaInstallActive = false;
            const shortModel = (data.hardware && (data.hardware.gpu_short_name || formatGpuShortModel(data.hardware.gpu_name))) || "CUDA";
            showToast(t("settings.cuda_install_ok", { model: shortModel }));
            return;
          }
          renderCudaInstallState(data.state || { status: "resolving", progress_pct: 1 });
          startCudaInstallPolling();
        } catch (err) {
          state._cudaInstallActive = false;
          showToast(formatErr(err), true);
        }
      });
    }

    $("btnSaveSettings").addEventListener("click", async () => {
      try {
        const res = await (await apiFetch("/api/settings", {
          method: "PUT",
          body: {
            ui_language: state.lang,
            paths: {
              corpus_library_dir: $("setCorpusDir").value.trim(),
              media_archive_dir: $("setArchiveDir").value.trim(),
              model_cache_dir: $("setCacheDir").value.trim(),
            },
            network: {
              youtube_proxy: $("setYtProxy").value.trim(),
              llm_proxy: $("setLlmProxy").value.trim(),
              model_mirror: $("setModelMirror").value,
            },
            compute: {
              whisper_model: $("setWhisperModel").value,
              device_mode: $("setDeviceMode").value,
              asr_language: $("setAsrLang").value,
              output_language: $("setOutputLang").value,
            },
            llm: {
              base_url: $("setLlmBaseUrl").value.trim(),
              model: $("setLlmModel").value.trim(),
              api_key: $("setLlmApiKey").value.trim(),
            },
            vlm: {
              enabled: $("setVlmEnabled").value === "true",
              base_url: $("setVlmBaseUrl").value.trim(),
              model: $("setVlmModel").value.trim(),
              api_key: $("setVlmApiKey").value.trim(),
            },
            onboarding_done: true,
          },
        })).json();
        state.settings = res.settings;
        fillSettingsForm();
        updateApiConnStatusBar();
        await refreshStatus();
        await refreshYoutubeAuthStatus();
        showToast(t("settings.btn_save") + " OK");
      } catch (err) { showToast(formatErr(err), true); }
    });

    $("btnExportDiag").addEventListener("click", async () => {
      if (state.isDesktop && window.pywebview && window.pywebview.api && typeof window.pywebview.api.save_export_file === "function") {
        try {
          const res = await window.pywebview.api.save_export_file("diagnostics", {});
          if (res && res.cancelled) {
            return;
          }
          if (res && res.ok && res.saved !== false) {
            showToastWithReveal(t("desktop.export_saved", { name: res.filename || "yb_distill_diagnostics.zip" }), res.allowlist_id);
          } else {
            showToast((res && res.error) || "Export failed", true);
          }
        } catch (err) {
          showToast(formatErr(err), true);
        }
        return;
      }
      try {
        const resp = await apiFetch("/api/diagnostics/export", { method: "POST" });
        const blob = await resp.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = "yb_distill_diagnostics.zip";
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(url);
        showToast("yb_distill_diagnostics.zip");
      } catch (err) { showToast(formatErr(err), true); }
    });
  }

  async function init() {
    const bridgeOk = await initDesktopBridge();
    bindTabs();
    bindEvents();
    if (!bridgeOk) {
      return;
    }
    let uiReadySent = false;
    try {
      await loadSettings();
      await refreshStatus();
      if (state.isDesktop && window.pywebview && window.pywebview.api && typeof window.pywebview.api.notify_ui_ready === "function") {
        await withTimeout(
          Promise.resolve(window.pywebview.api.notify_ui_ready({ url: location.href })),
          2000,
          "notify_ui_ready"
        );
      }
      uiReadySent = true;
    } catch (err) {
      if (!uiReadySent && state.isDesktop && window.pywebview && window.pywebview.api && typeof window.pywebview.api.notify_ui_boot_failed === "function") {
        state.desktopBridgeFailed = true;
        try {
          await withTimeout(
            Promise.resolve(window.pywebview.api.notify_ui_boot_failed(String(err && err.message ? err.message : err))),
            500,
            "notify_ui_boot_failed"
          );
        } catch (_) {}
      }
      showToast(formatErr(err), true);
      return;
    }
    try {
      await Promise.all([
        refreshDouyinAuthStatus({ quiet: true }),
        refreshYoutubeAuthStatus(),
        loadItems(),
        loadDistillOverview(),
        loadLibraryTree(),
        loadRecentJobsForBanner(),
      ]);
    } catch (err) {
      // Never call notify_ui_boot_failed after notify_ui_ready() has succeeded (N02).
      showToast(formatErr(err), true);
    }
  }

  document.addEventListener("DOMContentLoaded", init);
})();
