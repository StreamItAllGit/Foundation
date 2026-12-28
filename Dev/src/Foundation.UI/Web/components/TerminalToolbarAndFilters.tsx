// @module: Foundation.UI.Web.TerminalToolbarAndFilters
// @purpose: Docked terminal header and collapsible filter toolbar with S/M/L height presets, verbosity, history,
//           search, wrap, and auto-scroll controls, plus split Stop Current Job vs Stop All Jobs actions.
// @depends-on: react, lucide-react, ./StyledTooltip, ./terminalDrawerCore
// @exports: TerminalToolbarAndFilters, TerminalToolbarAndFiltersProps, filterTerminalLines, TerminalLogFilter

import React, { useId } from "react";
import { SlidersHorizontal, Square } from "lucide-react";
import { StyledTooltip } from "./StyledTooltip";
import {
  filterTerminalLines,
  type TerminalActiveJobDto,
  type TerminalHeightPreset,
  type TerminalLogFilter,
  type TerminalLogLine,
  type TerminalVerbosityLevel
} from "./terminalDrawerCore";

export { filterTerminalLines, type TerminalLogFilter };

export interface TerminalToolbarAndFiltersProps {
  expanded: boolean;
  onToggleExpand: () => void;
  filtersOpen: boolean;
  onToggleFilters: () => void;
  connected: boolean;
  jobStatus: TerminalActiveJobDto | null;
  latestLine: TerminalLogLine | null;
  queuedCount: number;
  pct: number | null;
  activePreset: TerminalHeightPreset;
  onSelectPreset: (preset: "S" | "M" | "L") => void;
  onOpenQueueModal?: () => void;
  onStopCurrentJob: (event: React.MouseEvent) => void;
  onStopAllJobs: (event: React.MouseEvent) => void;
  onClear: (event: React.MouseEvent) => void;
  verbosity: TerminalVerbosityLevel;
  onVerbosityChange: (verbosity: TerminalVerbosityLevel) => void;
  historyLimit: number;
  onHistoryLimitChange: (limit: number) => void;
  searchFilter: string;
  onSearchFilterChange: (query: string) => void;
  wrapLines: boolean;
  onWrapLinesChange: (wrap: boolean) => void;
  autoScroll: boolean;
  onAutoScrollChange: (auto: boolean) => void;
  filteredCount: number;
  totalCount: number;
}

const TERMINAL_HEIGHT_PRESETS: ReadonlyArray<{
  id: "S" | "M" | "L";
  desktopPercent: number;
  landscapePercent: number;
}> = [
  { id: "S", desktopPercent: 25, landscapePercent: 42 },
  { id: "M", desktopPercent: 40, landscapePercent: 54 },
  { id: "L", desktopPercent: 58, landscapePercent: 66 }
];

const VERBOSITY_LEVEL_SET: ReadonlySet<string> = new Set<TerminalVerbosityLevel>([
  "Quiet",
  "Normal",
  "Verbose",
  "Trace"
]);
const HISTORY_LIMIT_OPTIONS = [100, 250, 500, 1000] as const;
const ALLOWED_HISTORY_LIMITS: ReadonlySet<number> = new Set(HISTORY_LIMIT_OPTIONS);

const SR_ONLY_STYLE: React.CSSProperties = {
  position: "absolute",
  width: 1,
  height: 1,
  padding: 0,
  margin: -1,
  overflow: "hidden",
  clip: "rect(0, 0, 0, 0)",
  whiteSpace: "nowrap",
  border: 0
};

function isTerminalVerbosityLevel(value: string): value is TerminalVerbosityLevel {
  return VERBOSITY_LEVEL_SET.has(value);
}

function clampPercent(value: number | null | undefined): number | null {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;

  return Math.max(0, Math.min(100, Math.round(value)));
}

function toOptionalNonNegativeInt(value: number | null | undefined): number | null {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;

  return Math.max(0, Math.trunc(value));
}

function toNonNegativeInt(value: number | null | undefined): number {
  return toOptionalNonNegativeInt(value) ?? 0;
}

function readTrimmedText(value: string | null | undefined): string {
  return typeof value === "string" ? value.trim() : "";
}

export const TerminalToolbarAndFilters: React.FC<TerminalToolbarAndFiltersProps> = ({
  expanded,
  onToggleExpand,
  filtersOpen,
  onToggleFilters,
  connected,
  jobStatus,
  latestLine,
  queuedCount,
  pct,
  activePreset,
  onSelectPreset,
  onOpenQueueModal,
  onStopCurrentJob,
  onStopAllJobs,
  onClear,
  verbosity,
  onVerbosityChange,
  historyLimit,
  onHistoryLimitChange,
  searchFilter,
  onSearchFilterChange,
  wrapLines,
  onWrapLinesChange,
  autoScroll,
  onAutoScrollChange,
  filteredCount,
  totalCount
}) => {
  const filtersToolbarId = useId();
  const isJobRunning = Boolean(jobStatus?.isRunning);
  const activeJobName = readTrimmedText(jobStatus?.jobName) || "Active Job";
  const processedCount =
    toOptionalNonNegativeInt(jobStatus?.processedItems) ?? toOptionalNonNegativeInt(jobStatus?.currentItemIndex);
  const totalItemCount =
    toOptionalNonNegativeInt(jobStatus?.totalItems) ?? toOptionalNonNegativeInt(jobStatus?.totalItemCount);
  const stepText = readTrimmedText(jobStatus?.currentStep) || readTrimmedText(jobStatus?.phase);
  const progressPercent = clampPercent(pct);
  const safeQueuedCount = toNonNegativeInt(queuedCount);
  const safeFilteredCount = toNonNegativeInt(filteredCount);
  const safeTotalCount = toNonNegativeInt(totalCount);

  const liveJobAnnouncement = isJobRunning
    ? stepText
      ? `Running ${activeJobName}: ${stepText}.`
      : `Running ${activeJobName}.`
    : "No active background job.";

  const handleHeaderClick = (event: React.MouseEvent<HTMLDivElement>) => {
    if (event.target === event.currentTarget) onToggleExpand();
  };

  const handleVerbosityChange = (event: React.ChangeEvent<HTMLSelectElement>) => {
    const selectedValue = event.target.value;
    if (isTerminalVerbosityLevel(selectedValue)) onVerbosityChange(selectedValue);
  };

  const handleHistoryLimitChange = (event: React.ChangeEvent<HTMLSelectElement>) => {
    const parsedLimit = Number(event.target.value);
    if (Number.isFinite(parsedLimit) && parsedLimit > 0 && ALLOWED_HISTORY_LIMITS.has(parsedLimit)) {
      onHistoryLimitChange(parsedLimit);
    }
  };

  return (
    <>
      <div className="sl-terminal-header fn-terminal-header" onClick={handleHeaderClick}>
        <span style={SR_ONLY_STYLE} role="status" aria-live="polite" aria-atomic="true">
          {liveJobAnnouncement}
        </span>

        <div className="sl-row sl-terminal-title-row fn-terminal-title-row">
          <button
            type="button"
            className="sl-row"
            aria-expanded={expanded}
            aria-label={expanded ? "Collapse terminal drawer" : "Expand terminal drawer"}
            onClick={onToggleExpand}
            style={{
              background: "transparent",
              border: 0,
              color: "inherit",
              padding: 0,
              cursor: "pointer",
              font: "inherit"
            }}
          >
            <span className={`sl-badge ${connected ? "sl-badge-ok" : "sl-badge-neutral"}`}>
              {connected ? "LIVE" : "POLL"}
            </span>
            <strong className="sl-mono" style={{ fontSize: "0.8rem", whiteSpace: "nowrap" }}>
              Terminal<span className="sl-desktop-only"> (Ctrl/Cmd+`)</span>
            </strong>
          </button>

          {isJobRunning ? (
            <div className="sl-row sl-terminal-running-row fn-terminal-running-row">
              <span className="sl-badge sl-badge-pr sl-terminal-running-badge fn-terminal-running-badge">
                RUNNING: {activeJobName}
                {processedCount !== null && totalItemCount !== null && totalItemCount > 0
                  ? ` [${processedCount.toLocaleString()}/${totalItemCount.toLocaleString()}]`
                  : ""}
                {progressPercent !== null ? ` (${progressPercent}%)` : ""}
                {stepText ? ` — ${stepText}` : ""}
              </span>
              {progressPercent !== null ? (
                <div
                  className="sl-progress-track sl-terminal-mini-progress fn-terminal-mini-progress"
                  role="progressbar"
                  aria-label={`${activeJobName} progress`}
                  aria-valuemin={0}
                  aria-valuemax={100}
                  aria-valuenow={progressPercent}
                >
                  <div className="sl-progress-fill" style={{ width: `${progressPercent}%` }} />
                </div>
              ) : null}
            </div>
          ) : latestLine ? (
            <span className="sl-mono sl-terminal-latest-preview fn-terminal-latest-preview">
              [{latestLine.level}] {latestLine.message}
            </span>
          ) : null}
        </div>

        <div
          className="sl-row sl-terminal-actions-row fn-terminal-actions-row"
          onClick={(event) => event.stopPropagation()}
        >
          {expanded ? (
            <div className="sl-row" style={{ gap: "0.2rem" }}>
              {TERMINAL_HEIGHT_PRESETS.map((preset) => (
                <StyledTooltip
                  key={preset.id}
                  title={`Terminal Size Preset ${preset.id}`}
                  body={
                    `Sets docked terminal height to ${preset.desktopPercent}% of workspace height ` +
                    `(${preset.landscapePercent}% on compact landscape).`
                  }
                >
                  <button
                    type="button"
                    className={`sl-btn sl-btn-sm ${activePreset === preset.id ? "sl-btn-primary" : ""}`}
                    style={{ minHeight: "1.5rem", padding: "0.1rem 0.42rem" }}
                    aria-pressed={activePreset === preset.id}
                    aria-label={`Set terminal size preset ${preset.id} (${preset.desktopPercent}%)`}
                    onClick={() => onSelectPreset(preset.id)}
                  >
                    {preset.id}
                  </button>
                </StyledTooltip>
              ))}
            </div>
          ) : null}

          {(safeQueuedCount > 0 || isJobRunning) && onOpenQueueModal ? (
            <button
              type="button"
              className="sl-btn sl-btn-sm"
              aria-label={`Open job queue (${safeQueuedCount} queued)`}
              onClick={onOpenQueueModal}
            >
              <span>
                <span className="sl-desktop-only">Queued </span>
                <span className="sl-mobile-only">Q</span>({safeQueuedCount})
              </span>
            </button>
          ) : null}

          {isJobRunning ? (
            <>
              <StyledTooltip
                title="Stop Current Job"
                body="Cancels the active job while allowing remaining queued jobs in the FIFO queue to proceed."
              >
                <button
                  type="button"
                  className="sl-btn sl-btn-danger sl-btn-sm"
                  aria-label="Stop current job"
                  data-testid="btn-cancel-current-job"
                  onClick={onStopCurrentJob}
                >
                  <Square size={10} fill="currentColor" aria-hidden="true" />
                  <span>
                    Stop<span className="sl-desktop-only"> Current Job</span>
                  </span>
                </button>
              </StyledTooltip>
              <StyledTooltip
                title="Stop All Jobs"
                body="Terminates the active job and clears all waiting items in the FIFO queue."
              >
                <button
                  type="button"
                  className="sl-btn sl-btn-danger sl-btn-sm"
                  aria-label={safeQueuedCount > 0 ? `Stop all jobs (${safeQueuedCount} queued)` : "Stop all jobs"}
                  data-testid="btn-cancel-all-jobs"
                  onClick={onStopAllJobs}
                >
                  <Square size={10} fill="currentColor" aria-hidden="true" />
                  <span>
                    <span className="sl-desktop-only">Stop </span>All<span className="sl-desktop-only"> Jobs</span>
                    {safeQueuedCount > 0 ? ` (${safeQueuedCount})` : ""}
                  </span>
                </button>
              </StyledTooltip>
            </>
          ) : null}

          {expanded ? (
            <StyledTooltip
              title="Toggle Terminal Filters"
              body="Shows or hides verbosity, history cap, search filter, and line-wrap controls."
            >
              <button
                type="button"
                className={`sl-btn sl-btn-sm ${filtersOpen ? "sl-btn-primary" : ""}`}
                aria-expanded={filtersOpen}
                aria-controls={filtersToolbarId}
                aria-label="Toggle terminal filters"
                onClick={onToggleFilters}
              >
                <SlidersHorizontal size={12} aria-hidden="true" />
                <span className="sl-desktop-only">Filters</span>
              </button>
            </StyledTooltip>
          ) : null}

          <button
            type="button"
            className="sl-btn sl-btn-sm"
            aria-label="Clear terminal logs"
            data-testid="btn-clear-terminal-logs"
            onClick={onClear}
          >
            <span>
              <span className="sl-desktop-only">Clear Logs</span>
              <span className="sl-mobile-only">Clr</span>
            </span>
          </button>
          <button
            type="button"
            className="sl-btn sl-btn-sm"
            aria-expanded={expanded}
            aria-label={expanded ? "Hide terminal" : "Expand terminal"}
            onClick={onToggleExpand}
          >
            <span aria-hidden="true">{expanded ? "▼" : "▲"}</span>
            <span className="sl-desktop-only">{expanded ? " Hide" : " Expand"}</span>
          </button>
        </div>
      </div>

      {expanded && filtersOpen ? (
        <div
          id={filtersToolbarId}
          className="sl-terminal-toolbar fn-terminal-toolbar"
          onClick={(event) => event.stopPropagation()}
        >
          <div className="sl-row sl-terminal-toolbar-selects fn-terminal-toolbar-selects">
            <label className="sl-row sl-terminal-filter-field fn-terminal-filter-field">
              <span>Verbosity:</span>
              <select
                className="sl-select sl-btn-sm"
                aria-label="Terminal log verbosity"
                value={verbosity}
                onChange={handleVerbosityChange}
              >
                <option value="Quiet">Quiet (Errors &amp; Warnings)</option>
                <option value="Normal">Normal (+ Jobs &amp; Progress)</option>
                <option value="Verbose">Verbose (Default — + Info &amp; Verify)</option>
                <option value="Trace">Trace (+ Cache, Cmd &amp; Debug)</option>
              </select>
            </label>

            <label className="sl-row sl-terminal-filter-field fn-terminal-filter-field">
              <span>History:</span>
              <select
                className="sl-select sl-btn-sm"
                aria-label="Live terminal history line cap"
                value={historyLimit}
                onChange={handleHistoryLimitChange}
              >
                {HISTORY_LIMIT_OPTIONS.map((optionValue) => (
                  <option key={optionValue} value={optionValue}>
                    {optionValue.toLocaleString()} lines{optionValue === 250 ? " (Default)" : ""}
                  </option>
                ))}
              </select>
            </label>

            <input
              type="search"
              className="sl-input sl-btn-sm sl-terminal-search-input fn-terminal-search-input"
              placeholder="Filter logs..."
              aria-label="Filter terminal output"
              value={searchFilter}
              onChange={(event) => onSearchFilterChange(event.target.value)}
            />
          </div>

          <div className="sl-row sl-terminal-toolbar-toggles fn-terminal-toolbar-toggles">
            <label className="sl-row" style={{ cursor: "pointer", gap: 4 }}>
              <input
                type="checkbox"
                checked={wrapLines}
                onChange={(event) => onWrapLinesChange(event.target.checked)}
              />
              <span>Wrap lines</span>
            </label>
            <label className="sl-row" style={{ cursor: "pointer", gap: 4 }}>
              <input
                type="checkbox"
                checked={autoScroll}
                onChange={(event) => onAutoScrollChange(event.target.checked)}
              />
              <span>Auto-scroll</span>
            </label>
            <span className="sl-mono" style={{ color: "var(--sl-text-muted, #94a3b8)" }}>
              {safeFilteredCount.toLocaleString()}/{safeTotalCount.toLocaleString()} lines
            </span>
          </div>
        </div>
      ) : null}
    </>
  );
};
