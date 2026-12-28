// @module: Foundation.UI.WebAssets.TerminalJs
// @purpose: Self-contained Vanilla ES Module for the docked resizable bottom terminal with incremental DOM patching.
// @depends-on: foundation-terminal.css
// @exports: MIN_TERMINAL_HEIGHT, DEFAULT_TERMINAL_HEIGHT, MAX_TERMINAL_HEIGHT, shouldShowLogLine,
//           getProgressStreamKind, isReplaceableProgressLine, coalesceTerminalLogBatch, logBadgeColor,
//           isMobileTerminalViewport, isTerminalToggleShortcut, getTerminalDrawerHeightBounds,
//           clampTerminalDrawerHeight, computeTerminalDrawerPresetHeight, mountFoundationTerminalDrawer

export const MIN_TERMINAL_HEIGHT = 168;
export const DEFAULT_TERMINAL_HEIGHT = 280;
export const MAX_TERMINAL_HEIGHT = 600;

const ERROR_LEVELS = new Set(["ERROR", "ERR", "FATAL", "CRITICAL"]);
const WARN_LEVELS = new Set(["WARN", "WARNING"]);
const NON_REPLACEABLE_LEVELS = new Set([...ERROR_LEVELS, ...WARN_LEVELS, "JOB"]);
const JOB_LEVELS = new Set(["JOB", "PROGRESS", "HEARTBEAT"]);
const INFO_LEVELS = new Set(["INFO", "VERBOSE", "NET", "VERIFY", "SYNC"]);
const TRACE_LEVELS = new Set(["DEBUG", "TRACE", "CMD", "CACHE"]);
const ACCENT_LEVELS = new Set(["NET", "VERIFY", "SYNC"]);
const PROGRESS_INDEX_RE = /^\(\d+\s*\/\s*([1-9]\d*)\)/;
const TIME_FMT = new Intl.DateTimeFormat(undefined, { timeStyle: "medium" });

const normalizeLevel = (level) => (typeof level === "string" ? level.trim().toUpperCase() || "INFO" : "INFO");
const readStorage = (k) => {
  try {
    return localStorage.getItem(k);
  } catch {
    return null;
  }
};
const writeStorage = (k, v) => {
  try {
    localStorage.setItem(k, v);
  } catch {
    /* ignore */
  }
};
const setShown = (el, show) => {
  el.hidden = !show;
  el.style.display = show ? "" : "none";
};
const escapeHtml = (s) =>
  String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
const formatTime = (ts) => {
  if (ts === null || ts === undefined || ts === "") return "";
  const d = new Date(ts);
  return Number.isNaN(d.getTime()) ? "" : TIME_FMT.format(d);
};

export function shouldShowLogLine(level, verbosity = "Verbose") {
  const upper = normalizeLevel(level);
  if (ERROR_LEVELS.has(upper) || WARN_LEVELS.has(upper)) return true;
  if (JOB_LEVELS.has(upper)) return verbosity === "Normal" || verbosity === "Verbose" || verbosity === "Trace";
  if (INFO_LEVELS.has(upper)) return verbosity === "Verbose" || verbosity === "Trace";
  return verbosity === "Trace";
}

export function getProgressStreamKind(line) {
  if (!line || typeof line.message !== "string" || !line.message) return null;
  if (NON_REPLACEABLE_LEVELS.has(normalizeLevel(line.level))) return null;
  const t = line.message.trimStart();
  if (t.startsWith("[HEARTBEAT]")) return "heartbeat";
  if (t.startsWith("[SQLite Commit] Upserting catalog entries:")) return "sqlite-commit";
  if (t.startsWith("Overall:") && t.includes("Speed:")) return "overall";
  if (
    t.includes("Hashing ") &&
    t.includes(" MB)...") &&
    !t.startsWith("Finished Hashing ") &&
    !t.startsWith("Skipped Hashing ")
  )
    return "hashing";
  const match = PROGRESS_INDEX_RE.exec(t);
  return match ? `index:${match[1]}` : null;
}

export const isReplaceableProgressLine = (line) => getProgressStreamKind(line) !== null;

export function coalesceTerminalLogBatch(prev = [], batch = [], cap = 250) {
  const prevLines = Array.isArray(prev) ? prev : [];
  const numCap = Number(cap);
  const effCap = Number.isFinite(numCap) ? Math.max(50, Math.floor(numCap)) : 250;
  const trim = (arr) => (arr.length > effCap ? arr.slice(arr.length - effCap) : arr);
  if (!Array.isArray(batch) || batch.length === 0) return trim(prevLines);

  let existingMax = -Infinity;
  for (const item of prevLines) if (Number.isFinite(item?.seq) && item.seq > existingMax) existingMax = item.seq;

  const fresh = [];
  let isSorted = true;
  let lastSeen = -Infinity;
  for (const item of batch) {
    if (!item || !Number.isFinite(item.seq) || item.seq <= existingMax) continue;
    if (item.seq < lastSeen) isSorted = false;
    lastSeen = item.seq;
    fresh.push(item);
  }
  if (fresh.length === 0) return trim(prevLines);
  if (!isSorted) fresh.sort((a, b) => a.seq - b.seq);

  const next = prevLines.slice();
  let highSeq = existingMax;
  for (const item of fresh) {
    if (item.seq <= highSeq) continue;
    highSeq = item.seq;
    const last = next[next.length - 1];
    const kind = getProgressStreamKind(item);
    if (last && kind !== null && kind === getProgressStreamKind(last)) next[next.length - 1] = item;
    else next.push(item);
  }
  return trim(next);
}

export function logBadgeColor(level) {
  const upper = normalizeLevel(level);
  if (ERROR_LEVELS.has(upper)) return "#f87171";
  if (WARN_LEVELS.has(upper)) return "#fbbf24";
  if (JOB_LEVELS.has(upper)) return "#38bdf8";
  if (ACCENT_LEVELS.has(upper)) return "#34d399";
  return TRACE_LEVELS.has(upper) ? "#94a3b8" : "#c084fc";
}

export const isMobileTerminalViewport = () =>
  typeof window !== "undefined" && (window.innerWidth <= 820 || window.innerHeight <= 480);
export const isTerminalToggleShortcut = (e) =>
  Boolean(
    e && (e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && !e.repeat && (e.key === "`" || e.code === "Backquote")
  );

export function getTerminalDrawerHeightBounds() {
  const isLand = typeof window !== "undefined" && window.innerWidth <= 900 && window.innerHeight <= 480;
  const minHeight = isLand ? 140 : MIN_TERMINAL_HEIGHT;
  if (typeof window === "undefined" || !Number.isFinite(window.innerHeight) || window.innerHeight <= 0)
    return { minHeight, maxHeight: MAX_TERMINAL_HEIGHT };
  if (window.innerHeight < minHeight) {
    const h = Math.round(window.innerHeight);
    return { minHeight: h, maxHeight: h };
  }
  const avail = Math.max(minHeight + 20, window.innerHeight - (isLand ? 120 : 165));
  return {
    minHeight,
    maxHeight: Math.max(minHeight, Math.round(Math.min(MAX_TERMINAL_HEIGHT, avail, window.innerHeight)))
  };
}

export function clampTerminalDrawerHeight(px) {
  const { minHeight, maxHeight } = getTerminalDrawerHeightBounds();
  const raw = px === "" || px === null || px === undefined ? NaN : Number(px);
  return Math.round(Math.max(minHeight, Math.min(maxHeight, Number.isFinite(raw) ? raw : DEFAULT_TERMINAL_HEIGHT)));
}

export function computeTerminalDrawerPresetHeight(preset, filtersOpenOnMobile) {
  if (typeof window === "undefined") return DEFAULT_TERMINAL_HEIGHT;
  const mobile = isMobileTerminalViewport();
  if (mobile && window.innerWidth <= 900 && window.innerHeight <= 480)
    return clampTerminalDrawerHeight(window.innerHeight * (preset === "S" ? 0.42 : preset === "M" ? 0.54 : 0.66));
  const extra = mobile && filtersOpenOnMobile ? 64 : 0;
  if (preset === "S") return clampTerminalDrawerHeight(Math.max(178, window.innerHeight * 0.25) + extra);
  if (preset === "M") return clampTerminalDrawerHeight(Math.max(275, window.innerHeight * 0.4) + extra);
  return clampTerminalDrawerHeight(Math.max(390, window.innerHeight * 0.58));
}

export function mountFoundationTerminalDrawer(options = {}) {
  const container =
    typeof options.container === "string" ? document.querySelector(options.container) : options.container;
  if (!container) throw new Error("mountFoundationTerminalDrawer requires a valid container element.");

  const prefix = options.storagePrefix || "sl-terminal";
  const toolbarId = `${prefix}-toolbar`;
  const savedHRaw = readStorage(`${prefix}-height`);
  const savedH = savedHRaw !== null && savedHRaw !== "" ? Number(savedHRaw) : NaN;
  const savedP = readStorage(`${prefix}-preset`);
  const initLimRaw = Number(options.historyLimit);
  const initLimit = Number.isFinite(initLimRaw) && initLimRaw >= 50 ? Math.floor(initLimRaw) : 250;
  const state = {
    expanded: readStorage(`${prefix}-open`) === "true",
    filtersOpen: !isMobileTerminalViewport(),
    heightPx: Number.isFinite(savedH) && savedH >= 140 ? clampTerminalDrawerHeight(savedH) : DEFAULT_TERMINAL_HEIGHT,
    activePreset: savedP === "S" || savedP === "M" || savedP === "L" || savedP === "custom" ? savedP : "M",
    connected: options.connected !== undefined ? Boolean(options.connected) : true,
    jobStatus: options.jobStatus || null,
    logs: Array.isArray(options.logs) ? coalesceTerminalLogBatch([], options.logs, initLimit) : [],
    verbosity: options.verbosity || "Verbose",
    historyLimit: initLimit,
    searchFilter: "",
    wrapLines: true,
    autoScroll: true,
    confirmKind: null
  };

  let lastIsMobile = isMobileTerminalViewport();
  let destroyed = false;
  let activeDragCleanup = null;
  let prevFocus = null;
  let lastHistoryLimit = null;
  let lastConfirmKind = null;
  const htmlCache = {};
  const patch = (el, key, html) => {
    if (htmlCache[key] !== html) {
      htmlCache[key] = html;
      el.innerHTML = html;
    }
  };
  const persist = () => {
    writeStorage(`${prefix}-open`, String(state.expanded));
    writeStorage(`${prefix}-height`, String(state.heightPx));
    writeStorage(`${prefix}-preset`, state.activePreset);
  };
  const pushErr = (message) => {
    const maxSeq = state.logs.reduce((m, l) => (Number.isFinite(l?.seq) && l.seq > m ? l.seq : m), 0);
    state.logs = coalesceTerminalLogBatch(
      state.logs,
      [{ seq: maxSeq + 1, timestampUtc: new Date().toISOString(), level: "ERROR", message }],
      state.historyLimit
    );
    if (!destroyed) render();
  };

  const aside = document.createElement("aside");
  aside.className = "sl-terminal-docked fn-terminal-docked";
  aside.setAttribute("aria-label", "Docked Terminal and Active Job Pane");
  aside.innerHTML = [
    '<div role="separator" aria-orientation="horizontal" aria-label="Resize docked terminal pane" tabindex="0" class="sl-terminal-resize-handle fn-terminal-resize-handle"></div>',
    '<div class="sl-terminal-header fn-terminal-header"><div class="sl-row sl-terminal-title-row fn-terminal-title-row"><button type="button" data-action="toggle-expand" data-slot="title-btn" class="sl-row" style="background:none;border:0;padding:0;color:inherit;cursor:pointer;gap:0.4rem"></button><span data-slot="status" style="display:contents"></span></div><div class="sl-row sl-terminal-actions-row fn-terminal-actions-row" data-slot="actions"></div></div>',
    `<div id="${escapeHtml(toolbarId)}" class="sl-terminal-toolbar fn-terminal-toolbar" data-slot="toolbar"><div class="sl-row sl-terminal-toolbar-selects fn-terminal-toolbar-selects"><label class="sl-row sl-terminal-filter-field fn-terminal-filter-field"><span>Verbosity:</span><select data-field="verbosity" class="sl-select sl-btn-sm" aria-label="Terminal log verbosity">${["Quiet", "Normal", "Verbose", "Trace"].map((v) => `<option value="${v}">${v}</option>`).join("")}</select></label><label class="sl-row sl-terminal-filter-field fn-terminal-filter-field"><span>History:</span><select data-field="history" class="sl-select sl-btn-sm" aria-label="Live terminal history line cap"></select></label><input type="search" data-field="search" class="sl-input sl-btn-sm sl-terminal-search-input fn-terminal-search-input" placeholder="Filter logs..." aria-label="Filter terminal output" /></div><div class="sl-row sl-terminal-toolbar-toggles fn-terminal-toolbar-toggles"><label class="sl-row" style="cursor:pointer;gap:4px"><input type="checkbox" data-field="wrap" /><span>Wrap lines</span></label><label class="sl-row" style="cursor:pointer;gap:4px"><input type="checkbox" data-field="autoscroll" /><span>Auto-scroll</span></label><span class="sl-mono" style="color:#94a3b8" data-slot="count"></span></div></div>`,
    `<div class="sl-terminal-body fn-terminal-body" data-slot="body"></div><div class="fn-terminal-modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="${escapeHtml(prefix)}-modal-title" data-slot="modal" hidden></div>`
  ].join("");
  container.appendChild(aside);

  const q = (sel) => aside.querySelector(sel);
  const [sep, titleBtn, statusSlot, actionsRow, toolbar, bodyEl, modalEl, lineCountEl] = [
    '[role="separator"]',
    '[data-slot="title-btn"]',
    '[data-slot="status"]',
    '[data-slot="actions"]',
    '[data-slot="toolbar"]',
    '[data-slot="body"]',
    '[data-slot="modal"]',
    '[data-slot="count"]'
  ].map(q);
  const [verbosityEl, historyEl, searchEl, wrapEl, autoScrollEl] = [
    "verbosity",
    "history",
    "search",
    "wrap",
    "autoscroll"
  ].map((f) => q(`[data-field="${f}"]`));
  const getFilteredLogs = () => {
    const term = state.searchFilter.trim().toLowerCase();
    return state.logs.filter(
      (l) =>
        shouldShowLogLine(l.level, state.verbosity) &&
        (!term || String(l.message).toLowerCase().includes(term) || String(l.level).toLowerCase().includes(term))
    );
  };
  const scrollToBottom = () => {
    if (!destroyed && state.expanded && state.autoScroll) bodyEl.scrollTop = bodyEl.scrollHeight;
  };

  const render = () => {
    if (destroyed) return;
    const filtered = getFilteredLogs();
    const latest = filtered[filtered.length - 1] || state.logs[state.logs.length - 1] || null;
    const job = state.jobStatus;
    const queued = job?.queuedCount ?? (Array.isArray(job?.upNext) ? job.upNext.length : 0);
    const rawPct = job?.progressPercent ?? job?.percentComplete ?? null;
    const pct = job?.isRunning && Number.isFinite(rawPct) ? Math.max(0, Math.min(100, Math.round(rawPct))) : null;
    const { minHeight, maxHeight } = getTerminalDrawerHeightBounds();

    aside.style.height = state.expanded ? `${state.heightPx}px` : "";
    setShown(sep, state.expanded);
    sep.setAttribute("aria-valuemin", String(minHeight));
    sep.setAttribute("aria-valuemax", String(maxHeight));
    sep.setAttribute("aria-valuenow", String(state.heightPx));
    titleBtn.setAttribute("aria-expanded", String(state.expanded));
    patch(
      titleBtn,
      "titleBtn",
      `<span class="sl-badge ${state.connected ? "sl-badge-ok" : "sl-badge-neutral"}">${state.connected ? "LIVE" : "POLL"}</span><strong class="sl-mono" style="font-size:0.8rem;white-space:nowrap">Terminal<span class="sl-desktop-only"> (Ctrl/Cmd+\`)</span></strong>`
    );
    patch(
      statusSlot,
      "status",
      job?.isRunning
        ? `<div class="sl-row sl-terminal-running-row fn-terminal-running-row"><span class="sl-badge sl-badge-pr sl-terminal-running-badge fn-terminal-running-badge">RUNNING: ${escapeHtml(job.jobName || "Active Job")}${pct !== null ? ` (${pct}%)` : ""}${job.currentStep ? ` — ${escapeHtml(job.currentStep)}` : ""}</span>${pct !== null ? `<div class="sl-progress-track sl-terminal-mini-progress fn-terminal-mini-progress"><div class="sl-progress-fill" style="width:${pct}%"></div></div>` : ""}</div>`
        : latest
          ? `<span class="sl-mono sl-terminal-latest-preview fn-terminal-latest-preview">[${escapeHtml(latest.level)}] ${escapeHtml(latest.message)}</span>`
          : ""
    );

    const presetHtml = state.expanded
      ? `<div class="sl-row" style="gap:0.2rem">${["S", "M", "L"].map((p) => `<button type="button" data-preset="${p}" aria-pressed="${state.activePreset === p}" aria-label="Terminal height ${p}" class="sl-btn sl-btn-sm ${state.activePreset === p ? "sl-btn-primary" : ""}">${p}</button>`).join("")}</div>`
      : "";
    const stopHtml = job?.isRunning
      ? `<button type="button" data-action="stop-current" class="sl-btn sl-btn-danger sl-btn-sm" title="Stop Current Job"><span aria-hidden="true">⏹</span> Stop<span class="sl-desktop-only"> Current Job</span></button><button type="button" data-action="stop-all" class="sl-btn sl-btn-danger sl-btn-sm" title="Stop All Jobs"><span aria-hidden="true">⏹</span> <span class="sl-desktop-only">Stop </span>All<span class="sl-desktop-only"> Jobs</span>${queued > 0 ? ` (${queued})` : ""}</button>`
      : "";
    const fltHtml = state.expanded
      ? `<button type="button" data-action="toggle-filters" aria-label="Toggle terminal filters" aria-expanded="${state.filtersOpen}" aria-controls="${escapeHtml(toolbarId)}" class="sl-btn sl-btn-sm ${state.filtersOpen ? "sl-btn-primary" : ""}"><span aria-hidden="true">⚙</span> <span class="sl-desktop-only">Filters</span><span class="sl-mobile-only">Flt</span></button>`
      : "";
    patch(
      actionsRow,
      "actions",
      `${presetHtml}${stopHtml}${fltHtml}<button type="button" data-action="clear" aria-label="Clear terminal logs" class="sl-btn sl-btn-sm"><span class="sl-desktop-only">Clear Logs</span><span class="sl-mobile-only">Clr</span></button><button type="button" data-action="toggle-expand" aria-label="${state.expanded ? "Hide terminal" : "Expand terminal"}" aria-expanded="${state.expanded}" class="sl-btn sl-btn-sm">${state.expanded ? '<span aria-hidden="true">▼</span><span class="sl-desktop-only"> Hide</span>' : '<span aria-hidden="true">▲</span><span class="sl-desktop-only"> Expand</span>'}</button>`
    );

    setShown(toolbar, state.expanded && state.filtersOpen);
    setShown(bodyEl, state.expanded);
    verbosityEl.value = state.verbosity;
    if (lastHistoryLimit !== state.historyLimit) {
      lastHistoryLimit = state.historyLimit;
      const choices = [100, 250, 500, 1000];
      if (!choices.includes(state.historyLimit)) choices.push(state.historyLimit);
      choices.sort((a, b) => a - b);
      historyEl.innerHTML = choices.map((h) => `<option value="${h}">${h} lines</option>`).join("");
    }
    historyEl.value = String(state.historyLimit);
    if (document.activeElement !== searchEl) searchEl.value = state.searchFilter;
    wrapEl.checked = state.wrapLines;
    autoScrollEl.checked = state.autoScroll;
    lineCountEl.textContent = `${filtered.length}/${state.logs.length} lines`;

    setShown(modalEl, Boolean(state.confirmKind));
    patch(
      modalEl,
      "modal",
      state.confirmKind
        ? `<div class="fn-terminal-modal"><strong id="${escapeHtml(prefix)}-modal-title">${state.confirmKind === "all" ? "Stop Active Job & Clear Queue?" : "Stop Current Job?"}</strong><p style="margin:0;font-size:0.85rem;color:#94a3b8">${state.confirmKind === "all" ? "Terminate the active job and clear all queued items?" : "Stop the current job while allowing queued jobs to proceed?"}</p><div class="sl-row" style="justify-content:flex-end"><button type="button" data-action="confirm-cancel" class="sl-btn sl-btn-sm">Keep Running</button><button type="button" data-action="confirm-proceed" class="sl-btn sl-btn-danger sl-btn-sm">${state.confirmKind === "all" ? "Stop All Jobs" : "Stop Current Job"}</button></div></div>`
        : ""
    );
    if (state.confirmKind && !lastConfirmKind) {
      prevFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      modalEl.querySelector('[data-action="confirm-cancel"]')?.focus();
    } else if (!state.confirmKind && lastConfirmKind) {
      prevFocus?.focus?.();
      prevFocus = null;
    }
    lastConfirmKind = state.confirmKind;

    if (state.expanded) {
      const bodyHtml = filtered
        .map((l) => {
          const ts = formatTime(l.timestampUtc);
          return `<div class="sl-log-line fn-log-line${state.wrapLines ? "" : " nowrap"}">${ts ? `<span style="color:#94a3b8">${ts} </span>` : ""}<span style="color:${logBadgeColor(l.level)};font-weight:700">[${escapeHtml(l.level)}]</span> <span>${escapeHtml(l.message)}</span></div>`;
        })
        .join("");
      if (htmlCache.body !== bodyHtml) {
        htmlCache.body = bodyHtml;
        bodyEl.innerHTML = bodyHtml;
        requestAnimationFrame(scrollToBottom);
      }
    }
  };

  aside.addEventListener("click", (e) => {
    const target = e.target instanceof Element ? e.target : null;
    const presetBtn = target?.closest("[data-preset]");
    if (presetBtn) {
      e.stopPropagation();
      state.activePreset = presetBtn.getAttribute("data-preset");
      state.heightPx = computeTerminalDrawerPresetHeight(state.activePreset, state.filtersOpen);
      persist();
      render();
      return;
    }
    const actionBtn = target?.closest("[data-action]");
    if (actionBtn) {
      e.stopPropagation();
      const act = actionBtn.getAttribute("data-action");
      if (act === "toggle-expand") {
        state.expanded = !state.expanded;
        persist();
      } else if (act === "toggle-filters") {
        state.filtersOpen = !state.filtersOpen;
        if (state.activePreset !== "custom")
          state.heightPx = computeTerminalDrawerPresetHeight(state.activePreset, state.filtersOpen);
      } else if (act === "clear") {
        const maxSeqBefore = state.logs.reduce((m, l) => (Number.isFinite(l?.seq) && l.seq > m ? l.seq : m), -Infinity);
        Promise.resolve(options.onClearTerminal?.())
          .then(() => {
            if (destroyed) return;
            state.logs = state.logs.filter((l) => Number.isFinite(l?.seq) && l.seq > maxSeqBefore);
            render();
          })
          .catch((err) => pushErr(`Failed to clear logs: ${err?.message || err}`));
        return;
      } else if (act === "stop-current") state.confirmKind = "current";
      else if (act === "stop-all") state.confirmKind = "all";
      else if (act === "confirm-cancel") state.confirmKind = null;
      else if (act === "confirm-proceed") {
        const fn = state.confirmKind === "all" ? options.onCancelAllJobs : options.onCancelCurrentJob;
        state.confirmKind = null;
        if (typeof fn === "function")
          Promise.resolve()
            .then(() => fn())
            .catch((err) => pushErr(`Cancel failed: ${err?.message || err}`));
      }
      render();
      return;
    }
    if (target?.closest(".fn-terminal-header") && !target.closest(".fn-terminal-actions-row")) {
      state.expanded = !state.expanded;
      persist();
      render();
    }
  });

  verbosityEl.addEventListener("change", (e) => {
    state.verbosity = e.target.value;
    render();
  });
  historyEl.addEventListener("change", (e) => {
    const n = Number(e.target.value);
    if (Number.isFinite(n) && n >= 50) {
      state.historyLimit = Math.floor(n);
      state.logs = coalesceTerminalLogBatch(state.logs, [], state.historyLimit);
    }
    render();
  });
  searchEl.addEventListener("input", (e) => {
    state.searchFilter = e.target.value;
    render();
  });
  wrapEl.addEventListener("change", (e) => {
    state.wrapLines = e.target.checked;
    render();
  });
  autoScrollEl.addEventListener("change", (e) => {
    state.autoScroll = e.target.checked;
    render();
  });
  bodyEl.addEventListener("scroll", () => {
    const atBottom = bodyEl.scrollHeight - bodyEl.scrollTop - bodyEl.clientHeight <= 35;
    if (atBottom !== state.autoScroll) {
      state.autoScroll = atBottom;
      autoScrollEl.checked = atBottom;
    }
  });
  sep.addEventListener("dblclick", () => {
    state.activePreset = "M";
    state.heightPx = computeTerminalDrawerPresetHeight("M", state.filtersOpen);
    persist();
    render();
  });
  sep.addEventListener("keydown", (e) => {
    const { minHeight, maxHeight } = getTerminalDrawerHeightBounds();
    const map = { ArrowUp: 24, ArrowDown: -24, PageUp: 96, PageDown: -96 };
    const next = Object.hasOwn(map, e.key)
      ? clampTerminalDrawerHeight(state.heightPx + map[e.key])
      : e.key === "Home"
        ? maxHeight
        : e.key === "End"
          ? minHeight
          : null;
    if (next === null) return;
    e.preventDefault();
    state.heightPx = next;
    state.activePreset = "custom";
    persist();
    render();
  });
  sep.addEventListener("pointerdown", (e) => {
    if (e.pointerType === "mouse" && e.button !== 0) return;
    e.preventDefault();
    activeDragCleanup?.();
    const pid = e.pointerId;
    const startY = e.clientY;
    const startH = state.heightPx;
    try {
      sep.setPointerCapture(pid);
    } catch {
      /* ignore */
    }
    sep.classList.add("dragging");
    const onMove = (me) => {
      if (me.pointerId !== pid) return;
      state.heightPx = clampTerminalDrawerHeight(startH + (startY - me.clientY));
      state.activePreset = "custom";
      aside.style.height = `${state.heightPx}px`;
      sep.setAttribute("aria-valuenow", String(state.heightPx));
    };
    const cleanup = (commit = true) => {
      sep.classList.remove("dragging");
      if (sep.hasPointerCapture?.(pid)) {
        try {
          sep.releasePointerCapture(pid);
        } catch {
          /* ignore */
        }
      }
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onEnd);
      window.removeEventListener("pointercancel", onEnd);
      activeDragCleanup = null;
      if (commit && !destroyed) {
        persist();
        render();
      }
    };
    const onEnd = (pe) => {
      if (pe.pointerId === pid) cleanup(true);
    };
    activeDragCleanup = () => cleanup(false);
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onEnd);
    window.addEventListener("pointercancel", onEnd);
  });

  const ro = typeof ResizeObserver !== "undefined" ? new ResizeObserver(() => scrollToBottom()) : null;
  ro?.observe(bodyEl);
  const onWindowResize = () => {
    state.heightPx = clampTerminalDrawerHeight(state.heightPx);
    const mobile = isMobileTerminalViewport();
    if (mobile !== lastIsMobile) {
      lastIsMobile = mobile;
      if (document.activeElement !== searchEl) state.filtersOpen = !mobile;
    }
    render();
  };
  const onWindowKeyDown = (e) => {
    if (e.key === "Escape" && state.confirmKind) {
      e.preventDefault();
      e.stopPropagation();
      state.confirmKind = null;
      render();
      return;
    }
    if (isTerminalToggleShortcut(e)) {
      e.preventDefault();
      state.expanded = !state.expanded;
      persist();
      render();
    }
  };
  if (typeof window !== "undefined") {
    window.addEventListener("resize", onWindowResize);
    window.addEventListener("keydown", onWindowKeyDown);
  }

  render();
  return {
    appendLogs(batch) {
      state.logs = coalesceTerminalLogBatch(state.logs, batch, state.historyLimit);
      render();
    },
    setLogs(logs) {
      state.logs = coalesceTerminalLogBatch([], logs, state.historyLimit);
      render();
    },
    setJobStatus(status) {
      state.jobStatus = status;
      render();
    },
    setConnected(c) {
      state.connected = Boolean(c);
      render();
    },
    setExpanded(open) {
      state.expanded = Boolean(open);
      persist();
      render();
    },
    destroy() {
      destroyed = true;
      activeDragCleanup?.();
      if (typeof window !== "undefined") {
        window.removeEventListener("resize", onWindowResize);
        window.removeEventListener("keydown", onWindowKeyDown);
      }
      ro?.disconnect();
      aside.remove();
    }
  };
}

if (typeof window !== "undefined") {
  window.FoundationTerminalDrawer = {
    MIN_TERMINAL_HEIGHT,
    DEFAULT_TERMINAL_HEIGHT,
    MAX_TERMINAL_HEIGHT,
    shouldShowLogLine,
    getProgressStreamKind,
    isReplaceableProgressLine,
    coalesceTerminalLogBatch,
    logBadgeColor,
    isMobileTerminalViewport,
    isTerminalToggleShortcut,
    getTerminalDrawerHeightBounds,
    clampTerminalDrawerHeight,
    computeTerminalDrawerPresetHeight,
    mountFoundationTerminalDrawer
  };
}
