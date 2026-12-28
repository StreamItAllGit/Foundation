// @module: Foundation.UI.Web.CoexistenceWarningBanner
// @purpose: Shared sister-app coexistence detection and one-click recommended non-destructive settings banner.
// @depends-on: react, lucide-react
// @exports: CoexistenceDetectedAppDto, CoexistenceStatusDto, CoexistenceApplyOptions, CoexistenceApplyResult,
//           CoexistenceWarningBannerProps, CoexistenceWarningBanner

import React, { useEffect, useRef, useState } from "react";
import { AlertCircle, CheckCircle2, ShieldAlert, Sparkles, X } from "lucide-react";

export interface CoexistenceDetectedAppDto {
  name: string;
  category: string;
  detectedVia: string;
  evidencePath: string;
}

export interface CoexistenceStatusDto {
  sisterAppsDetected: boolean;
  detectedApps: CoexistenceDetectedAppDto[];
  recommendationsApplied: boolean;
  bannerDismissed: boolean;
  recommendationsSummary: string[];
}

export interface CoexistenceApplyOptions {
  applyRecommendedSettings: boolean;
  dismissBanner: boolean;
}

export interface CoexistenceApplyResult {
  message: string;
  status: CoexistenceStatusDto;
}

export interface CoexistenceWarningBannerProps {
  onApplied?: () => void;
  fetchStatus?: (signal?: AbortSignal) => Promise<CoexistenceStatusDto>;
  applyRecommendations?: (options: CoexistenceApplyOptions, signal?: AbortSignal) => Promise<CoexistenceApplyResult>;
  refreshKey?: string | number;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function isDetectedAppDto(value: unknown): value is CoexistenceDetectedAppDto {
  if (!isRecord(value)) return false;

  return (
    typeof value.name === "string" &&
    typeof value.category === "string" &&
    typeof value.detectedVia === "string" &&
    typeof value.evidencePath === "string"
  );
}

function isCoexistenceStatusDto(value: unknown): value is CoexistenceStatusDto {
  if (!isRecord(value)) return false;

  return (
    typeof value.sisterAppsDetected === "boolean" &&
    typeof value.recommendationsApplied === "boolean" &&
    typeof value.bannerDismissed === "boolean" &&
    Array.isArray(value.detectedApps) &&
    value.detectedApps.every(isDetectedAppDto) &&
    Array.isArray(value.recommendationsSummary) &&
    value.recommendationsSummary.every((item) => typeof item === "string")
  );
}

function isAbortError(error: unknown): boolean {
  return error instanceof DOMException && error.name === "AbortError";
}

async function readErrorMessage(response: Response): Promise<string> {
  const fallbackMessage = `HTTP ${response.status}`;
  try {
    const rawText = (await response.text()).trim();
    if (!rawText) return fallbackMessage;

    try {
      const parsed: unknown = JSON.parse(rawText);
      if (isRecord(parsed)) {
        for (const fieldName of ["error", "message", "detail"]) {
          const candidate = parsed[fieldName];
          if (typeof candidate === "string" && candidate.trim()) return candidate.trim();
        }
      }
    } catch {
      // Plain-text error response.
    }

    return rawText.slice(0, 200);
  } catch {
    return fallbackMessage;
  }
}

async function defaultFetchCoexistenceStatus(signal?: AbortSignal): Promise<CoexistenceStatusDto> {
  const response = await fetch("/api/v1/coexistence/status", {
    headers: { Accept: "application/json" },
    signal
  });
  if (!response.ok) throw new Error(await readErrorMessage(response));

  const payload: unknown = await response.json();
  if (!isCoexistenceStatusDto(payload)) throw new Error("Invalid coexistence status response.");

  return payload;
}

async function defaultApplyCoexistenceRecommendations(
  options: CoexistenceApplyOptions,
  signal?: AbortSignal
): Promise<CoexistenceApplyResult> {
  const response = await fetch("/api/v1/coexistence/apply-recommendations", {
    method: "POST",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json"
    },
    body: JSON.stringify(options),
    signal
  });
  if (!response.ok) throw new Error(await readErrorMessage(response));

  const payload: unknown = await response.json();
  if (!isRecord(payload) || typeof payload.message !== "string" || !isCoexistenceStatusDto(payload.status)) {
    throw new Error("Invalid coexistence update response.");
  }

  return { message: payload.message, status: payload.status };
}

export const CoexistenceWarningBanner: React.FC<CoexistenceWarningBannerProps> = ({
  onApplied,
  fetchStatus = defaultFetchCoexistenceStatus,
  applyRecommendations = defaultApplyCoexistenceRecommendations,
  refreshKey
}) => {
  const [status, setStatus] = useState<CoexistenceStatusDto | null>(null);
  const [isBusy, setIsBusy] = useState(false);
  const [successMessage, setSuccessMessage] = useState("");
  const [errorMessage, setErrorMessage] = useState("");

  const isMountedRef = useRef(false);
  const isMutationInFlightRef = useRef(false);
  const shouldFocusToastRef = useRef(false);
  const toastRef = useRef<HTMLDivElement | null>(null);
  const fetchStatusRef = useRef(fetchStatus);
  fetchStatusRef.current = fetchStatus;

  useEffect(() => {
    isMountedRef.current = true;
    const abortController = new AbortController();

    const loadStatus = async () => {
      try {
        const loadedStatus = await fetchStatusRef.current(abortController.signal);
        if (!abortController.signal.aborted && isMountedRef.current) {
          if (isCoexistenceStatusDto(loadedStatus)) setStatus(loadedStatus);
        }
      } catch (error) {
        if (isAbortError(error)) return;
      }
    };

    void loadStatus();

    return () => {
      isMountedRef.current = false;
      abortController.abort();
    };
  }, [refreshKey]);

  const shouldHideWarningBanner =
    !status || !status.sisterAppsDetected || status.bannerDismissed || status.recommendationsApplied;

  useEffect(() => {
    if (shouldFocusToastRef.current && shouldHideWarningBanner && toastRef.current) {
      toastRef.current.focus();
      shouldFocusToastRef.current = false;
    }
  }, [shouldHideWarningBanner, successMessage]);

  const runMutation = async (
    options: CoexistenceApplyOptions,
    fallbackErrorMessage: string,
    successFallback?: string
  ) => {
    if (isMutationInFlightRef.current) return;

    isMutationInFlightRef.current = true;
    setIsBusy(true);
    setErrorMessage("");
    try {
      const result = await applyRecommendations(options);
      if (!isMountedRef.current) return;

      if (!isCoexistenceStatusDto(result.status)) {
        setErrorMessage(fallbackErrorMessage);
        return;
      }

      setStatus(result.status);
      if (successFallback) {
        setSuccessMessage(result.message.trim() || successFallback);
        shouldFocusToastRef.current = true;
        onApplied?.();
      } else {
        setSuccessMessage("");
      }
    } catch (error) {
      if (!isMountedRef.current || isAbortError(error)) return;

      setErrorMessage(
        error instanceof Error && error.message ? `${fallbackErrorMessage}: ${error.message}` : fallbackErrorMessage
      );
    } finally {
      isMutationInFlightRef.current = false;
      if (isMountedRef.current) setIsBusy(false);
    }
  };

  const handleApply = () =>
    void runMutation(
      { applyRecommendedSettings: true, dismissBanner: false },
      "Failed to apply coexistence settings",
      "Recommended coexistence settings applied."
    );

  const handleDismiss = () =>
    void runMutation({ applyRecommendedSettings: false, dismissBanner: true }, "Failed to dismiss coexistence banner");

  const errorAlert = errorMessage ? (
    <div
      className="sl-coexistence-banner sl-coexistence-error"
      role="alert"
      aria-live="assertive"
      data-testid="coexistence-error-toast"
    >
      <AlertCircle size={16} aria-hidden="true" />
      <span>{errorMessage}</span>
      <button
        type="button"
        className="sl-icon-btn"
        onClick={() => setErrorMessage("")}
        title="Dismiss error"
        aria-label="Dismiss error"
      >
        <X size={14} aria-hidden="true" />
      </button>
    </div>
  ) : null;

  if (!status || shouldHideWarningBanner) {
    if (!errorAlert && !successMessage) return null;

    return (
      <>
        {errorAlert}
        {successMessage ? (
          <div
            ref={toastRef}
            tabIndex={-1}
            className="sl-coexistence-banner sl-coexistence-applied"
            role="status"
            aria-live="polite"
            data-testid="coexistence-applied-toast"
          >
            <CheckCircle2 size={16} aria-hidden="true" />
            <span>{successMessage}</span>
            <button
              type="button"
              className="sl-icon-btn"
              onClick={() => setSuccessMessage("")}
              title="Dismiss notification"
              aria-label="Dismiss notification"
            >
              <X size={14} aria-hidden="true" />
            </button>
          </div>
        ) : null}
      </>
    );
  }

  const detectedAppsLabel = status.detectedApps
    .map((detectedApp) => `${detectedApp.name} (${detectedApp.category})`)
    .join(", ");

  return (
    <>
      {errorAlert}
      <div
        className="sl-coexistence-banner"
        role="status"
        aria-live="polite"
        aria-busy={isBusy}
        data-testid="coexistence-warning-banner"
      >
        <div className="sl-coexistence-icon">
          <ShieldAlert size={18} aria-hidden="true" />
        </div>
        <div className="sl-coexistence-body">
          <div className="sl-coexistence-title">
            Sister-App Coexistence Detected
            {detectedAppsLabel ? (
              <>
                : <strong>{detectedAppsLabel}</strong>
              </>
            ) : null}
          </div>
          <div className="sl-coexistence-sub">
            Recommended non-destructive coexistence settings are available so both apps can safely share the same
            library root without duplicate moves or sidecar collisions.
          </div>
          {status.recommendationsSummary.length > 0 ? (
            <ul className="sl-coexistence-summary">
              {status.recommendationsSummary.map((summaryItem, itemIndex) => (
                <li key={`${itemIndex}-${summaryItem}`}>{summaryItem}</li>
              ))}
            </ul>
          ) : null}
        </div>
        <div className="sl-coexistence-actions">
          <button
            type="button"
            className="sl-btn sl-btn-primary sl-btn-sm"
            disabled={isBusy}
            onClick={handleApply}
            data-testid="btn-apply-coexistence"
          >
            <Sparkles size={14} aria-hidden="true" />
            <span>Apply Recommended Coexistence Settings</span>
          </button>
          <button
            type="button"
            className="sl-icon-btn"
            disabled={isBusy}
            onClick={handleDismiss}
            title="Dismiss coexistence banner"
            aria-label="Dismiss coexistence banner"
          >
            <X size={15} aria-hidden="true" />
          </button>
        </div>
      </div>
    </>
  );
};
