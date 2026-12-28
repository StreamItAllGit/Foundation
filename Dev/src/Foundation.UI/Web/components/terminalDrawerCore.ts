// @module: Foundation.UI.Web.TerminalDrawerCore
// @purpose: Shared pure types, constants, log coalescing, verbosity filters, shortcut matching, and responsive
//           height geometry for docked terminal drawers.
// @depends-on: none
// @exports: TerminalVerbosityLevel, TerminalHeightPreset, TerminalLogFilter, TerminalLogLine, TerminalActiveJobDto,
//           TerminalDrawerHeightBounds, MIN_TERMINAL_HEIGHT, DEFAULT_TERMINAL_HEIGHT, MAX_TERMINAL_HEIGHT,
//           shouldShowLogLine, getProgressStreamKind, isReplaceableProgressLine, coalesceTerminalLogBatch,
//           logBadgeColor, isMobileTerminalViewport, isTerminalToggleShortcut, getTerminalDrawerHeightBounds,
//           clampTerminalDrawerHeight, computeTerminalDrawerPresetHeight, filterTerminalLines

export type TerminalVerbosityLevel = "Quiet" | "Normal" | "Verbose" | "Trace";
export type TerminalHeightPreset = "S" | "M" | "L" | "custom";
export type TerminalLogFilter = "all" | "error" | "warn" | "job";

export interface TerminalLogLine {
  seq: number;
  timestampUtc: string;
  level: string;
  message: string;
}

export interface TerminalActiveJobDto {
  isRunning: boolean;
  jobName?: string | null;
  currentStep?: string | null;
  phase?: string | null;
  currentItem?: string | null;
  currentItemIndex?: number | null;
  totalItemCount?: number | null;
  processedItems?: number | null;
  totalItems?: number | null;
  progressPercent?: number | null;
  percentComplete?: number | null;
  queuedCount?: number | null;
  upNext?: string[] | null;
  lastSummary?: string | null;
}

export interface TerminalDrawerHeightBounds {
  minHeight: number;
  maxHeight: number;
}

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
const PROGRESS_INDEX_PATTERN = /^\(\d+\s*\/\s*([1-9]\d*)\)/;
const ERROR_LEVEL_TOKEN_PATTERN = /\[(?:ERROR|ERR|FATAL|CRITICAL)\]|\b(?:ERROR|ERR|FATAL|CRITICAL)\b/;
const FAILED_COUNT_PATTERN = /\b(?:0\s+FAILED|FAILED\s*[:=]\s*0|NON-FAILED)\b/g;
const WARN_LEVEL_TOKEN_PATTERN = /\[(?:WARN|WARNING)\]|\bWARN(?:ING)?\b/;
const ZERO_WARN_COUNT_PATTERN = /\b(?:0\s+WARNINGS?|WARNINGS?\s*[:=]\s*0)\b/g;
const ZERO_ERROR_COUNT_PATTERN = /\b(?:0\s+ERRORS?|ERRORS?\s*[:=]\s*0|NON-CRITICAL)\b/g;

function normalizeLogLevel(level: string | null | undefined): string {
  if (typeof level !== "string") return "INFO";

  return level.trim().toUpperCase() || "INFO";
}

function getViewportHeight(): number | null {
  if (typeof window === "undefined") return null;

  const height = window.innerHeight;
  return typeof height === "number" && Number.isFinite(height) && height > 0 ? height : null;
}

function isMobileLandscapeViewport(): boolean {
  if (typeof window === "undefined") return false;

  const width = window.innerWidth;
  const height = window.innerHeight;
  return (
    typeof width === "number" &&
    typeof height === "number" &&
    Number.isFinite(width) &&
    Number.isFinite(height) &&
    width <= 900 &&
    height <= 480
  );
}

export function shouldShowLogLine(level: string, verbosity: TerminalVerbosityLevel): boolean {
  const normalizedLevel = normalizeLogLevel(level);
  if (ERROR_LEVELS.has(normalizedLevel) || WARN_LEVELS.has(normalizedLevel)) return true;
  if (JOB_LEVELS.has(normalizedLevel))
    return verbosity === "Normal" || verbosity === "Verbose" || verbosity === "Trace";
  if (INFO_LEVELS.has(normalizedLevel)) return verbosity === "Verbose" || verbosity === "Trace";

  return verbosity === "Trace";
}

export function getProgressStreamKind(line: TerminalLogLine | null | undefined): string | null {
  if (!line || typeof line.message !== "string" || !line.message) return null;

  const normalizedLevel = normalizeLogLevel(line.level);
  if (NON_REPLACEABLE_LEVELS.has(normalizedLevel)) return null;

  const trimmedMessage = line.message.trimStart();
  if (trimmedMessage.startsWith("[HEARTBEAT]")) return "heartbeat";
  if (trimmedMessage.startsWith("[SQLite Commit] Upserting catalog entries:")) return "sqlite-commit";
  if (trimmedMessage.startsWith("Overall:") && trimmedMessage.includes("Speed:")) return "overall";
  if (
    trimmedMessage.includes("Hashing ") &&
    trimmedMessage.includes(" MB)...") &&
    !trimmedMessage.startsWith("Finished Hashing ") &&
    !trimmedMessage.startsWith("Skipped Hashing ")
  ) {
    return "hashing";
  }

  const indexMatch = PROGRESS_INDEX_PATTERN.exec(trimmedMessage);
  if (indexMatch) return `index:${indexMatch[1]}`;

  return null;
}

export function isReplaceableProgressLine(line: TerminalLogLine | null | undefined): boolean {
  return getProgressStreamKind(line) !== null;
}

export function coalesceTerminalLogBatch(
  previous: TerminalLogLine[],
  batch: TerminalLogLine[],
  cap = 250
): TerminalLogLine[] {
  const previousLines = Array.isArray(previous) ? previous : [];
  const effectiveCap = typeof cap === "number" && Number.isFinite(cap) ? Math.max(50, Math.floor(cap)) : 250;
  if (!Array.isArray(batch) || batch.length === 0) {
    return previousLines.length > effectiveCap
      ? previousLines.slice(previousLines.length - effectiveCap)
      : previousLines;
  }

  let existingMaxSequence = -Infinity;
  for (const existingLine of previousLines) {
    const sequence = existingLine?.seq;
    if (typeof sequence === "number" && Number.isFinite(sequence) && sequence > existingMaxSequence) {
      existingMaxSequence = sequence;
    }
  }

  const freshLines: TerminalLogLine[] = [];
  let isSorted = true;
  let lastSeenSequence = -Infinity;
  for (const candidateLine of batch) {
    if (!candidateLine || typeof candidateLine.seq !== "number" || !Number.isFinite(candidateLine.seq)) continue;
    if (candidateLine.seq <= existingMaxSequence) continue;

    if (candidateLine.seq < lastSeenSequence) isSorted = false;
    lastSeenSequence = candidateLine.seq;
    freshLines.push(candidateLine);
  }

  if (freshLines.length === 0) {
    return previousLines.length > effectiveCap
      ? previousLines.slice(previousLines.length - effectiveCap)
      : previousLines;
  }

  if (!isSorted) freshLines.sort((firstLine, secondLine) => firstLine.seq - secondLine.seq);

  const nextLines = previousLines.slice();
  let highestAppliedSequence = existingMaxSequence;
  for (const incomingLine of freshLines) {
    if (incomingLine.seq <= highestAppliedSequence) continue;

    highestAppliedSequence = incomingLine.seq;
    const trailingLine = nextLines.length > 0 ? nextLines[nextLines.length - 1] : null;
    const incomingKind = getProgressStreamKind(incomingLine);
    if (trailingLine && incomingKind !== null && incomingKind === getProgressStreamKind(trailingLine)) {
      nextLines[nextLines.length - 1] = incomingLine;
    } else {
      nextLines.push(incomingLine);
    }
  }

  return nextLines.length > effectiveCap ? nextLines.slice(nextLines.length - effectiveCap) : nextLines;
}

export function logBadgeColor(level: string): string {
  const normalizedLevel = normalizeLogLevel(level);
  if (ERROR_LEVELS.has(normalizedLevel)) return "#f87171";
  if (WARN_LEVELS.has(normalizedLevel)) return "#fbbf24";
  if (JOB_LEVELS.has(normalizedLevel)) return "#38bdf8";
  if (ACCENT_LEVELS.has(normalizedLevel)) return "#34d399";
  if (TRACE_LEVELS.has(normalizedLevel)) return "#94a3b8";

  return "#c084fc";
}

export function isMobileTerminalViewport(): boolean {
  return typeof window !== "undefined" && (window.innerWidth <= 820 || window.innerHeight <= 480);
}

export function isTerminalToggleShortcut(event: {
  ctrlKey?: boolean;
  metaKey?: boolean;
  altKey?: boolean;
  shiftKey?: boolean;
  repeat?: boolean;
  key?: string;
  code?: string;
}): boolean {
  return Boolean(
    event &&
    (event.ctrlKey || event.metaKey) &&
    !event.altKey &&
    !event.shiftKey &&
    !event.repeat &&
    (event.key === "`" || event.code === "Backquote")
  );
}

export function getTerminalDrawerHeightBounds(): TerminalDrawerHeightBounds {
  const viewportHeight = getViewportHeight();
  const isLandscape = isMobileLandscapeViewport();
  const minHeight = isLandscape ? 140 : MIN_TERMINAL_HEIGHT;
  if (viewportHeight === null) return { minHeight, maxHeight: MAX_TERMINAL_HEIGHT };

  if (viewportHeight < minHeight) {
    return { minHeight: Math.round(viewportHeight), maxHeight: Math.round(viewportHeight) };
  }

  const reservedHeight = isLandscape ? 120 : 165;
  const availableHeight = Math.max(minHeight + 20, viewportHeight - reservedHeight);
  const maxHeight = Math.round(Math.min(MAX_TERMINAL_HEIGHT, availableHeight, viewportHeight));
  return { minHeight, maxHeight: Math.max(minHeight, maxHeight) };
}

export function clampTerminalDrawerHeight(heightPx: number): number {
  const { minHeight, maxHeight } = getTerminalDrawerHeightBounds();
  const safeHeightPx = typeof heightPx === "number" && Number.isFinite(heightPx) ? heightPx : DEFAULT_TERMINAL_HEIGHT;
  return Math.round(Math.max(minHeight, Math.min(maxHeight, safeHeightPx)));
}

export function computeTerminalDrawerPresetHeight(preset: "S" | "M" | "L", filtersOpenOnMobile: boolean): number {
  const viewportHeight = getViewportHeight();
  if (viewportHeight === null) return DEFAULT_TERMINAL_HEIGHT;

  const isMobile = isMobileTerminalViewport();
  if (isMobile && isMobileLandscapeViewport()) {
    const ratio = preset === "S" ? 0.42 : preset === "M" ? 0.54 : 0.66;
    return clampTerminalDrawerHeight(viewportHeight * ratio);
  }

  const extraMobileFilterChrome = isMobile && filtersOpenOnMobile ? 64 : 0;
  if (preset === "S") return clampTerminalDrawerHeight(Math.max(178, viewportHeight * 0.25) + extraMobileFilterChrome);
  if (preset === "M") return clampTerminalDrawerHeight(Math.max(275, viewportHeight * 0.4) + extraMobileFilterChrome);

  return clampTerminalDrawerHeight(Math.max(390, viewportHeight * 0.58));
}

export function filterTerminalLines(lines: string[], filter: TerminalLogFilter): string[] {
  if (!Array.isArray(lines)) return [];
  if (filter === "all") return lines;

  return lines.filter((line) => {
    if (typeof line !== "string") return false;

    const upperLine = line.toUpperCase();
    if (filter === "error") {
      const sanitizedLine = upperLine.replace(ZERO_ERROR_COUNT_PATTERN, "").replace(FAILED_COUNT_PATTERN, "");
      return ERROR_LEVEL_TOKEN_PATTERN.test(sanitizedLine) || sanitizedLine.includes("FAILED");
    }
    if (filter === "warn") {
      const sanitizedLine = upperLine.replace(ZERO_WARN_COUNT_PATTERN, "");
      return WARN_LEVEL_TOKEN_PATTERN.test(sanitizedLine);
    }
    if (filter === "job") {
      return (
        upperLine.includes("[JOB]") ||
        upperLine.includes("[PROGRESS]") ||
        upperLine.includes("[HEARTBEAT]") ||
        upperLine.includes("SCAN ") ||
        upperLine.includes("FIX &") ||
        upperLine.includes("VERIFY ") ||
        upperLine.includes("ORGANIZ") ||
        upperLine.includes("BATCH ")
      );
    }

    return true;
  });
}
