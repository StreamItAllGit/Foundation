// @module: Foundation.UI.Web.GlobalTerminalDrawer
// @purpose: Docked resizable bottom terminal pane with S/M/L height presets, collapsible mobile filters,
//           auto-scroll observation, and dual job cancellation confirmation.
// @depends-on: react, ./ModalDialog, ./TerminalToolbarAndFilters, ./terminalDrawerCore
// @exports: GlobalTerminalDrawer, GlobalTerminalDrawerProps, TerminalJobStatusDto, isReplaceableProgressLine

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ConfirmActionModal } from "./ModalDialog";
import { TerminalToolbarAndFilters } from "./TerminalToolbarAndFilters";
import {
  clampTerminalDrawerHeight,
  coalesceTerminalLogBatch,
  computeTerminalDrawerPresetHeight,
  DEFAULT_TERMINAL_HEIGHT,
  getTerminalDrawerHeightBounds,
  isMobileTerminalViewport,
  isReplaceableProgressLine,
  isTerminalToggleShortcut,
  logBadgeColor,
  shouldShowLogLine,
  type TerminalActiveJobDto,
  type TerminalDrawerHeightBounds,
  type TerminalHeightPreset,
  type TerminalLogLine,
  type TerminalVerbosityLevel
} from "./terminalDrawerCore";

export { isReplaceableProgressLine };

export interface TerminalJobStatusDto {
  isRunning: boolean;
  jobName: string;
  phase: string;
  currentItem: string;
  processedItems: number;
  totalItems: number;
  percentComplete: number;
  lastSummary: string;
}

export interface GlobalTerminalDrawerProps {
  jobStatus?: TerminalActiveJobDto | null;
  job?: TerminalJobStatusDto | null;
  logs?: TerminalLogLine[];
  logLines?: string[];
  connected?: boolean;
  storagePrefix?: string;
  configuredVerbosity?: TerminalVerbosityLevel;
  configuredHistoryLimit?: number;
  onJobUpdated?: (status: TerminalActiveJobDto) => void;
  onFetchInitialState?: (
    historyLimit: number
  ) => Promise<{ logs: TerminalLogLine[]; activeJob?: TerminalActiveJobDto | null }>;
  onClearTerminal?: () => Promise<TerminalLogLine[] | void> | void;
  onClearLogs?: () => void;
  onAppendLogLine?: (line: string) => void;
  onCancelCurrentJob?: () => Promise<unknown> | void;
  onCancelAllJobs?: () => Promise<unknown> | void;
  onOpenQueueModal?: () => void;
  onPreferencesChanged?: (verbosity: TerminalVerbosityLevel, historyLimit: number) => void;
  onUpdatePreferences?: (prefs: {
    verbosity?: TerminalVerbosityLevel;
    historyLimit?: number;
  }) => Promise<unknown> | void;
}

const DEFAULT_HISTORY_LIMIT = 250;
const MIN_HISTORY_LIMIT = 50;
const LOG_TIME_FORMATTER = new Intl.DateTimeFormat(undefined, { timeStyle: "medium" });
const VALID_VERBOSITY_LEVELS: ReadonlySet<string> = new Set<TerminalVerbosityLevel>([
  "Quiet",
  "Normal",
  "Verbose",
  "Trace"
]);
const LEGACY_PREFIX_PATTERN = /^\[([A-Za-z]+)\]\s*(.*)$/;

function isTerminalVerbosityLevel(value: unknown): value is TerminalVerbosityLevel {
  return typeof value === "string" && VALID_VERBOSITY_LEVELS.has(value);
}

function normalizeHistoryLimit(value: unknown, fallback = DEFAULT_HISTORY_LIMIT): number {
  if (typeof value !== "number" || !Number.isFinite(value) || value < MIN_HISTORY_LIMIT) return fallback;

  return Math.floor(value);
}

function clampPercent(value: unknown): number | null {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;

  return Math.max(0, Math.min(100, Math.round(value)));
}

function toOptionalNonNegativeInt(value: unknown): number | null {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;

  return Math.max(0, Math.trunc(value));
}

function formatLogTime(timestampUtc: string): string {
  if (typeof timestampUtc !== "string" || !timestampUtc.trim()) return "";

  const parsedDate = new Date(timestampUtc);
  return Number.isNaN(parsedDate.getTime()) ? "" : LOG_TIME_FORMATTER.format(parsedDate);
}

function parseLegacyStringLines(lines: string[]): TerminalLogLine[] {
  return lines.map((rawLine, index) => {
    const safeText = typeof rawLine === "string" ? rawLine : String(rawLine ?? "");
    const match = LEGACY_PREFIX_PATTERN.exec(safeText.trim());
    return {
      seq: index + 1,
      timestampUtc: "",
      level: match ? match[1].toUpperCase() : "INFO",
      message: match ? match[2] : safeText
    };
  });
}

function readSavedOpen(storagePrefix: string): boolean {
  try {
    return localStorage.getItem(`${storagePrefix}-open`) === "true";
  } catch {
    return false;
  }
}

function readSavedHeight(storagePrefix: string): number {
  try {
    const savedValue = Number(localStorage.getItem(`${storagePrefix}-height`));
    if (Number.isFinite(savedValue) && savedValue >= 140) return clampTerminalDrawerHeight(savedValue);
  } catch {
    // Ignore storage access errors in restricted webviews.
  }

  return clampTerminalDrawerHeight(DEFAULT_TERMINAL_HEIGHT);
}

function readSavedPreset(storagePrefix: string): TerminalHeightPreset {
  try {
    const savedPreset = localStorage.getItem(`${storagePrefix}-preset`);
    if (savedPreset === "S" || savedPreset === "M" || savedPreset === "L" || savedPreset === "custom") {
      return savedPreset;
    }
  } catch {
    // Ignore storage access errors in restricted webviews.
  }

  return "M";
}

function ensureOkResponse(result: unknown): void {
  if (typeof Response !== "undefined" && result instanceof Response && !result.ok) {
    throw new Error(`HTTP ${result.status}`);
  }
}

export const GlobalTerminalDrawer: React.FC<GlobalTerminalDrawerProps> = ({
  jobStatus,
  job,
  logs: controlledLogs,
  logLines,
  connected = true,
  storagePrefix = "sl-terminal",
  configuredVerbosity,
  configuredHistoryLimit,
  onJobUpdated,
  onFetchInitialState,
  onClearTerminal,
  onClearLogs,
  onAppendLogLine,
  onCancelCurrentJob,
  onCancelAllJobs,
  onOpenQueueModal,
  onPreferencesChanged,
  onUpdatePreferences
}) => {
  const effectiveJob: TerminalActiveJobDto | null = useMemo(() => {
    if (jobStatus !== undefined) return jobStatus;
    if (!job) return null;

    return {
      isRunning: job.isRunning,
      jobName: job.jobName,
      currentStep: job.phase,
      phase: job.phase,
      currentItem: job.currentItem,
      processedItems: job.processedItems,
      totalItems: job.totalItems,
      progressPercent: job.percentComplete,
      lastSummary: job.lastSummary
    };
  }, [jobStatus, job]);

  const [expanded, setExpanded] = useState<boolean>(() => readSavedOpen(storagePrefix));
  const [filtersOpen, setFiltersOpen] = useState<boolean>(() => !isMobileTerminalViewport());
  const [heightPx, setHeightPx] = useState<number>(() => readSavedHeight(storagePrefix));
  const [heightBounds, setHeightBounds] = useState<TerminalDrawerHeightBounds>(() => getTerminalDrawerHeightBounds());
  const [activePreset, setActivePreset] = useState<TerminalHeightPreset>(() => readSavedPreset(storagePrefix));
  const [isDragging, setIsDragging] = useState(false);
  const [confirmKind, setConfirmKind] = useState<"current" | "all" | null>(null);
  const [internalLogs, setInternalLogs] = useState<TerminalLogLine[]>([]);
  const [verbosity, setVerbosity] = useState<TerminalVerbosityLevel>(() =>
    isTerminalVerbosityLevel(configuredVerbosity) ? configuredVerbosity : "Verbose"
  );
  const [historyLimit, setHistoryLimit] = useState<number>(() => normalizeHistoryLimit(configuredHistoryLimit));
  const [searchFilter, setSearchFilter] = useState("");
  const [wrapLines, setWrapLines] = useState(true);
  const [autoScroll, setAutoScroll] = useState(true);

  const asideRef = useRef<HTMLElement | null>(null);
  const bodyRef = useRef<HTMLDivElement | null>(null);
  const isMountedRef = useRef(false);
  const clearGenerationRef = useRef(0);
  const dragCleanupRef = useRef<((shouldCommit: boolean) => void) | null>(null);
  const dragHeightRef = useRef<number | null>(null);
  const lastIsMobileRef = useRef<boolean>(isMobileTerminalViewport());
  const autoScrollRef = useRef(autoScroll);
  autoScrollRef.current = autoScroll;

  const layoutRef = useRef({ heightPx, activePreset, expanded, filtersOpen });
  layoutRef.current = { heightPx, activePreset, expanded, filtersOpen };

  const callbacksRef = useRef({ onFetchInitialState, onJobUpdated, onAppendLogLine });
  callbacksRef.current = { onFetchInitialState, onJobUpdated, onAppendLogLine };

  const historyLimitRef = useRef(historyLimit);
  historyLimitRef.current = historyLimit;

  const activeLogs: TerminalLogLine[] = useMemo(() => {
    if (controlledLogs) return coalesceTerminalLogBatch([], controlledLogs, historyLimit);
    if (logLines) return coalesceTerminalLogBatch([], parseLegacyStringLines(logLines), historyLimit);

    return internalLogs.length > historyLimit ? internalLogs.slice(internalLogs.length - historyLimit) : internalLogs;
  }, [controlledLogs, logLines, internalLogs, historyLimit]);

  const persistLayout = useCallback(
    (isOpen: boolean, nextHeightPx: number, preset: TerminalHeightPreset) => {
      try {
        localStorage.setItem(`${storagePrefix}-open`, String(isOpen));
        localStorage.setItem(`${storagePrefix}-height`, String(nextHeightPx));
        localStorage.setItem(`${storagePrefix}-preset`, preset);
      } catch {
        // Ignore storage access errors in restricted webviews.
      }
    },
    [storagePrefix]
  );

  const toggleExpanded = useCallback(() => {
    const nextExpanded = !layoutRef.current.expanded;
    layoutRef.current.expanded = nextExpanded;
    setExpanded(nextExpanded);
    persistLayout(nextExpanded, layoutRef.current.heightPx, layoutRef.current.activePreset);
  }, [persistLayout]);

  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
      dragCleanupRef.current?.(false);
    };
  }, []);

  useEffect(() => {
    if (isTerminalVerbosityLevel(configuredVerbosity)) setVerbosity(configuredVerbosity);
  }, [configuredVerbosity]);

  useEffect(() => {
    if (typeof configuredHistoryLimit === "number" && Number.isFinite(configuredHistoryLimit)) {
      if (configuredHistoryLimit >= MIN_HISTORY_LIMIT) setHistoryLimit(Math.floor(configuredHistoryLimit));
    }
  }, [configuredHistoryLimit]);

  const hasFetchInitialState = Boolean(onFetchInitialState);
  useEffect(() => {
    if (!hasFetchInitialState) return;

    const fetchInitial = callbacksRef.current.onFetchInitialState;
    if (!fetchInitial) return;

    let isDisposed = false;
    const startClearGeneration = clearGenerationRef.current;

    Promise.resolve()
      .then(() => fetchInitial(historyLimitRef.current))
      .then((result) => {
        if (isDisposed || !isMountedRef.current || !result) return;

        if (Array.isArray(result.logs) && clearGenerationRef.current === startClearGeneration) {
          setInternalLogs(coalesceTerminalLogBatch([], result.logs, historyLimitRef.current));
        }
        if (result.activeJob) callbacksRef.current.onJobUpdated?.(result.activeJob);
      })
      .catch(() => {
        // Ignore unavailable initial state endpoint during startup.
      });

    return () => {
      isDisposed = true;
    };
  }, [hasFetchInitialState]);

  useEffect(() => {
    const handleWindowKeyDown = (event: KeyboardEvent) => {
      if (isTerminalToggleShortcut(event)) {
        event.preventDefault();
        toggleExpanded();
      }
    };

    const handleWindowResize = () => {
      const nextBounds = getTerminalDrawerHeightBounds();
      setHeightBounds((previousBounds) =>
        previousBounds.minHeight === nextBounds.minHeight && previousBounds.maxHeight === nextBounds.maxHeight
          ? previousBounds
          : nextBounds
      );
      setHeightPx((previousHeight) => clampTerminalDrawerHeight(previousHeight));

      const isMobileNow = isMobileTerminalViewport();
      if (isMobileNow !== lastIsMobileRef.current) {
        lastIsMobileRef.current = isMobileNow;
        setFiltersOpen(!isMobileNow);
      }
    };

    window.addEventListener("keydown", handleWindowKeyDown);
    window.addEventListener("resize", handleWindowResize);
    return () => {
      window.removeEventListener("keydown", handleWindowKeyDown);
      window.removeEventListener("resize", handleWindowResize);
    };
  }, [toggleExpanded]);

  const filteredLogs = useMemo(() => {
    const normalizedQuery = searchFilter.trim().toLowerCase();
    return activeLogs.filter((line) => {
      if (!shouldShowLogLine(line.level, verbosity)) return false;
      if (!normalizedQuery) return true;

      return line.message.toLowerCase().includes(normalizedQuery) || line.level.toLowerCase().includes(normalizedQuery);
    });
  }, [activeLogs, verbosity, searchFilter]);

  const lastEntryKey =
    filteredLogs.length > 0 ? `${filteredLogs[filteredLogs.length - 1].seq}-${filteredLogs.length}` : "empty";

  const scrollToBottom = useCallback(() => {
    if (autoScrollRef.current && bodyRef.current) bodyRef.current.scrollTop = bodyRef.current.scrollHeight;
  }, []);

  useEffect(() => {
    if (!expanded || !autoScroll) return;

    const frameId = window.requestAnimationFrame(scrollToBottom);
    return () => window.cancelAnimationFrame(frameId);
  }, [lastEntryKey, expanded, autoScroll, heightPx, filtersOpen, scrollToBottom]);

  useEffect(() => {
    if (!expanded || !bodyRef.current || typeof ResizeObserver === "undefined") return;

    const resizeObserver = new ResizeObserver(() => scrollToBottom());
    resizeObserver.observe(bodyRef.current);
    return () => resizeObserver.disconnect();
  }, [expanded, scrollToBottom]);

  const handleSelectPreset = (preset: "S" | "M" | "L") => {
    const nextHeightPx = computeTerminalDrawerPresetHeight(preset, layoutRef.current.filtersOpen);
    layoutRef.current.heightPx = nextHeightPx;
    layoutRef.current.activePreset = preset;
    setHeightPx(nextHeightPx);
    setActivePreset(preset);
    persistLayout(true, nextHeightPx, preset);
  };

  const handleToggleFilters = () => {
    const nextFiltersOpen = !layoutRef.current.filtersOpen;
    layoutRef.current.filtersOpen = nextFiltersOpen;
    setFiltersOpen(nextFiltersOpen);

    const currentPreset = layoutRef.current.activePreset;
    if (currentPreset === "S" || currentPreset === "M" || currentPreset === "L") {
      const nextHeightPx = computeTerminalDrawerPresetHeight(currentPreset, nextFiltersOpen);
      layoutRef.current.heightPx = nextHeightPx;
      setHeightPx(nextHeightPx);
    }
  };

  const handleDragPointerDown = (event: React.PointerEvent<HTMLDivElement>) => {
    if (event.pointerType === "mouse" && event.button !== 0) return;

    event.preventDefault();
    dragCleanupRef.current?.(false);

    const handleElement = event.currentTarget;
    const activePointerId = event.pointerId;
    try {
      handleElement.setPointerCapture(activePointerId);
    } catch {
      // Ignore pointer capture errors on synthetic events.
    }

    setIsDragging(true);
    const startClientY = event.clientY;
    const startHeightPx = layoutRef.current.heightPx;
    let latestHeightPx = startHeightPx;
    dragHeightRef.current = startHeightPx;

    const handlePointerMove = (moveEvent: PointerEvent) => {
      if (moveEvent.pointerId !== activePointerId) return;

      latestHeightPx = clampTerminalDrawerHeight(startHeightPx + (startClientY - moveEvent.clientY));
      dragHeightRef.current = latestHeightPx;
      if (asideRef.current) asideRef.current.style.height = `${latestHeightPx}px`;
      handleElement.setAttribute("aria-valuenow", String(latestHeightPx));
    };

    const cleanupDrag = (shouldCommit: boolean) => {
      if (handleElement.hasPointerCapture?.(activePointerId)) {
        try {
          handleElement.releasePointerCapture(activePointerId);
        } catch {
          // Ignore release errors when capture was already lost.
        }
      }

      window.removeEventListener("pointermove", handlePointerMove);
      window.removeEventListener("pointerup", handlePointerFinish);
      window.removeEventListener("pointercancel", handlePointerFinish);
      dragCleanupRef.current = null;
      dragHeightRef.current = null;

      if (!shouldCommit || !isMountedRef.current) return;

      setIsDragging(false);
      if (latestHeightPx !== startHeightPx) {
        layoutRef.current.heightPx = latestHeightPx;
        layoutRef.current.activePreset = "custom";
        setHeightPx(latestHeightPx);
        setActivePreset("custom");
        persistLayout(layoutRef.current.expanded, latestHeightPx, "custom");
      }
    };

    const handlePointerFinish = (finishEvent: PointerEvent) => {
      if (finishEvent.pointerId !== activePointerId) return;

      cleanupDrag(true);
    };

    dragCleanupRef.current = cleanupDrag;
    window.addEventListener("pointermove", handlePointerMove);
    window.addEventListener("pointerup", handlePointerFinish);
    window.addEventListener("pointercancel", handlePointerFinish);
  };

  const handleSeparatorKeyDown = (event: React.KeyboardEvent) => {
    let nextHeightPx = heightPx;
    if (event.key === "ArrowUp") nextHeightPx = clampTerminalDrawerHeight(heightPx + 24);
    else if (event.key === "ArrowDown") nextHeightPx = clampTerminalDrawerHeight(heightPx - 24);
    else if (event.key === "PageUp") nextHeightPx = clampTerminalDrawerHeight(heightPx + 96);
    else if (event.key === "PageDown") nextHeightPx = clampTerminalDrawerHeight(heightPx - 96);
    else if (event.key === "Home") nextHeightPx = clampTerminalDrawerHeight(heightBounds.maxHeight);
    else if (event.key === "End") nextHeightPx = clampTerminalDrawerHeight(heightBounds.minHeight);
    else return;

    event.preventDefault();
    layoutRef.current.heightPx = nextHeightPx;
    layoutRef.current.activePreset = "custom";
    setHeightPx(nextHeightPx);
    setActivePreset("custom");
    persistLayout(expanded, nextHeightPx, "custom");
  };

  const handleClear = (event: React.MouseEvent) => {
    event.stopPropagation();
    clearGenerationRef.current += 1;

    if (!onClearTerminal) {
      onClearLogs?.();
      setInternalLogs([]);
      return;
    }

    Promise.resolve()
      .then(() => onClearTerminal())
      .then((result) => {
        if (!isMountedRef.current) return;

        setInternalLogs(Array.isArray(result) ? coalesceTerminalLogBatch([], result, historyLimitRef.current) : []);
      })
      .catch(() => {
        callbacksRef.current.onAppendLogLine?.("[ERROR] Failed to clear terminal logs.");
      });
  };

  const handleConfirmCancel = () => {
    if (confirmKind === null) return;

    const cancelMode = confirmKind;
    setConfirmKind(null);

    const cancelAction = cancelMode === "all" ? onCancelAllJobs : onCancelCurrentJob;
    const fallbackUrl = cancelMode === "all" ? "/api/v1/jobs/cancel-all" : "/api/v1/jobs/cancel-current";
    const successMessage =
      cancelMode === "all" ? "[JOB] Cancel All requested." : "[JOB] Active job cancellation requested.";

    Promise.resolve()
      .then(async () => {
        const result = cancelAction ? await cancelAction() : await fetch(fallbackUrl, { method: "POST" });
        ensureOkResponse(result);
        callbacksRef.current.onAppendLogLine?.(successMessage);
      })
      .catch(() => {
        callbacksRef.current.onAppendLogLine?.("[ERROR] Job cancellation request failed.");
      });
  };

  const renderedHeightPx = dragHeightRef.current ?? heightPx;
  const queuedCount =
    toOptionalNonNegativeInt(effectiveJob?.queuedCount) ?? toOptionalNonNegativeInt(effectiveJob?.upNext?.length) ?? 0;
  const rawPercent = clampPercent(effectiveJob?.progressPercent) ?? clampPercent(effectiveJob?.percentComplete);
  const progressPercent = effectiveJob?.isRunning ? rawPercent : null;

  return (
    <aside
      ref={asideRef}
      className="sl-terminal-docked fn-terminal-docked"
      style={expanded ? { height: `${renderedHeightPx}px` } : undefined}
      aria-label="Docked Terminal and Active Job Pane"
      data-testid="global-terminal-drawer"
    >
      {expanded ? (
        <div
          role="separator"
          aria-orientation="horizontal"
          aria-label="Resize docked terminal pane"
          aria-valuemin={heightBounds.minHeight}
          aria-valuemax={heightBounds.maxHeight}
          aria-valuenow={renderedHeightPx}
          tabIndex={0}
          className={`sl-terminal-resize-handle fn-terminal-resize-handle${isDragging ? " dragging" : ""}`}
          onPointerDown={handleDragPointerDown}
          onKeyDown={handleSeparatorKeyDown}
          onDoubleClick={() => handleSelectPreset("M")}
        />
      ) : null}

      <TerminalToolbarAndFilters
        expanded={expanded}
        onToggleExpand={toggleExpanded}
        filtersOpen={filtersOpen}
        onToggleFilters={handleToggleFilters}
        connected={connected}
        jobStatus={effectiveJob}
        latestLine={filteredLogs[filteredLogs.length - 1] ?? activeLogs[activeLogs.length - 1] ?? null}
        queuedCount={queuedCount}
        pct={progressPercent}
        activePreset={activePreset}
        onSelectPreset={handleSelectPreset}
        onOpenQueueModal={onOpenQueueModal}
        onStopCurrentJob={(event) => {
          event.stopPropagation();
          setConfirmKind("current");
        }}
        onStopAllJobs={(event) => {
          event.stopPropagation();
          setConfirmKind("all");
        }}
        onClear={handleClear}
        verbosity={verbosity}
        onVerbosityChange={(nextVerbosity) => {
          setVerbosity(nextVerbosity);
          onPreferencesChanged?.(nextVerbosity, historyLimit);
          if (onUpdatePreferences) {
            Promise.resolve()
              .then(() => onUpdatePreferences({ verbosity: nextVerbosity }))
              .catch(() => {
                callbacksRef.current.onAppendLogLine?.("[ERROR] Failed to save terminal verbosity preference.");
              });
          }
        }}
        historyLimit={historyLimit}
        onHistoryLimitChange={(nextLimit) => {
          const normalizedLimit = normalizeHistoryLimit(nextLimit, historyLimit);
          setHistoryLimit(normalizedLimit);
          onPreferencesChanged?.(verbosity, normalizedLimit);
          if (onUpdatePreferences) {
            Promise.resolve()
              .then(() => onUpdatePreferences({ historyLimit: normalizedLimit }))
              .catch(() => {
                callbacksRef.current.onAppendLogLine?.("[ERROR] Failed to save terminal history preference.");
              });
          }
        }}
        searchFilter={searchFilter}
        onSearchFilterChange={setSearchFilter}
        wrapLines={wrapLines}
        onWrapLinesChange={setWrapLines}
        autoScroll={autoScroll}
        onAutoScrollChange={setAutoScroll}
        filteredCount={filteredLogs.length}
        totalCount={activeLogs.length}
      />

      {expanded ? (
        <div
          ref={bodyRef}
          className="sl-terminal-body fn-terminal-body"
          onScroll={(event) => {
            const bodyElement = event.currentTarget;
            const isAtBottom = bodyElement.scrollHeight - bodyElement.scrollTop - bodyElement.clientHeight <= 35;
            autoScrollRef.current = isAtBottom;
            if (!isAtBottom && autoScroll) setAutoScroll(false);
            else if (isAtBottom && !autoScroll) setAutoScroll(true);
          }}
        >
          {filteredLogs.map((logLine) => {
            const formattedTime = formatLogTime(logLine.timestampUtc);
            return (
              <div key={logLine.seq} className={`sl-log-line fn-log-line${wrapLines ? "" : " nowrap"}`}>
                {formattedTime ? <span style={{ color: "#94a3b8" }}>{formattedTime} </span> : null}
                <span style={{ color: logBadgeColor(logLine.level), fontWeight: 700 }}>[{logLine.level}]</span>{" "}
                <span>{logLine.message}</span>
              </div>
            );
          })}
          <div data-last-entry-key={lastEntryKey} />
        </div>
      ) : null}

      <ConfirmActionModal
        open={confirmKind !== null}
        title={confirmKind === "all" ? "Stop Active Job & Clear Queue?" : "Stop Current Job?"}
        message={
          confirmKind === "all"
            ? `Are you sure you want to stop "${effectiveJob?.jobName || "Active Job"}" and cancel all ` +
              `${queuedCount} waiting job(s) in the FIFO queue?`
            : `Are you sure you want to stop "${effectiveJob?.jobName || "Active Job"}"? ` +
              "Any remaining queued jobs will still proceed."
        }
        confirmLabel={confirmKind === "all" ? "Stop All Jobs" : "Stop Current Job"}
        cancelLabel="Keep Running"
        onConfirm={handleConfirmCancel}
        onCancel={() => setConfirmKind(null)}
      />
    </aside>
  );
};
