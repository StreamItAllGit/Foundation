// @module: Foundation.UI.Web.UniversalDataTable
// @purpose: Declarative sortable data table with tabular-nums, bulk selection, and formula-safe CSV/JSON export.
// @depends-on: react, lucide-react
// @exports: UniversalDataTable, UniversalColumnDef, UniversalDataTableProps

import React, { useEffect, useMemo, useRef, useState } from "react";
import { ArrowDown, ArrowUp, ArrowUpDown, Download } from "lucide-react";

export interface UniversalColumnDef<T> {
  key: string;
  header: string;
  sortable?: boolean;
  sortValue?: (row: T) => string | number;
  render: (row: T, index: number) => React.ReactNode;
  isRowHeader?: boolean;
}

export interface UniversalDataTableProps<T extends object> {
  ariaLabel: string;
  rows: T[];
  rowKey: (row: T, index: number) => string;
  columns: UniversalColumnDef<T>[];
  maxHeight?: string;
  exportBaseFilename?: string;
  emptyMessage?: string;
  selectable?: boolean;
  selectedKeys?: Set<string>;
  onToggleSelectKey?: (key: string) => void;
  onToggleSelectAll?: (keys: string[]) => void;
}

const NUMERIC_COLLATOR = new Intl.Collator(undefined, { numeric: true });
const CSV_FORMULA_PREFIX_RE = /^[=+\-@\t\r\n]/;
const UNSAFE_FILENAME_RE = /[^a-zA-Z0-9._-]+/g;

function sanitizeCsvCell(raw: unknown): string {
  const str = raw === null || raw === undefined ? "" : typeof raw === "object" ? JSON.stringify(raw) : String(raw);
  const safe = !Number.isFinite(raw) && CSV_FORMULA_PREFIX_RE.test(str) ? `'${str}` : str;

  return `"${safe.replace(/"/g, '""')}"`;
}

function sanitizeFilename(base: string): string {
  return (
    base
      .trim()
      .replace(UNSAFE_FILENAME_RE, "_")
      .replace(/^\.+|\.+$/g, "") || "export"
  );
}

function downloadExportFile<T extends object>(rows: T[], baseFilename: string, format: "csv" | "json"): void {
  if (!rows.length) return;

  let content = "";
  let mime = "application/json;charset=utf-8";

  if (format === "json") {
    content = JSON.stringify(rows, null, 2);
  } else {
    mime = "text/csv;charset=utf-8";
    const keySet = new Set<string>();
    for (const row of rows) {
      for (const k of Object.keys(row as Record<string, unknown>)) keySet.add(k);
    }

    const keys = [...keySet];
    const headerLine = keys.map(sanitizeCsvCell).join(",");
    const bodyLines = rows.map((r) => keys.map((k) => sanitizeCsvCell((r as Record<string, unknown>)[k])).join(","));
    content = [headerLine, ...bodyLines].join("\r\n");
  }

  const blob = new Blob([content], { type: mime });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `${sanitizeFilename(baseFilename)}.${format}`;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  window.setTimeout(() => URL.revokeObjectURL(url), 10000);
}

function compareSortKeys(va: string | number, vb: string | number, dir: 1 | -1): number {
  if (typeof va === "number" && typeof vb === "number") {
    const aNan = Number.isNaN(va);
    const bNan = Number.isNaN(vb);
    if (aNan || bNan) return aNan && bNan ? 0 : aNan ? 1 : -1;
    if (va === vb) return 0;

    return (va - vb) * dir;
  }

  return NUMERIC_COLLATOR.compare(String(va), String(vb)) * dir;
}

export function UniversalDataTable<T extends object>({
  ariaLabel,
  rows,
  rowKey,
  columns,
  maxHeight,
  exportBaseFilename,
  emptyMessage = "No matching records found.",
  selectable = false,
  selectedKeys,
  onToggleSelectKey,
  onToggleSelectAll
}: UniversalDataTableProps<T>) {
  const [sortKey, setSortKey] = useState<string | null>(null);
  const [sortAsc, setSortAsc] = useState(true);
  const selectAllRef = useRef<HTMLInputElement | null>(null);
  const activeCol = useMemo(
    () => (sortKey ? (columns.find((c) => c.key === sortKey) ?? null) : null),
    [columns, sortKey]
  );
  const activeSortValue = activeCol?.sortValue;
  const hasActiveCol = Boolean(activeCol);
  const sortedEntries = useMemo(() => {
    const indexed = rows.map((row, origIdx) => ({ row, origIdx }));
    if (!sortKey || !hasActiveCol) return indexed;

    const decorated = indexed.map(({ row, origIdx }) => {
      const raw = activeSortValue ? activeSortValue(row) : (row as Record<string, unknown>)[sortKey];
      const key = typeof raw === "number" ? raw : String(raw ?? "");

      return { row, origIdx, key };
    });

    const dir: 1 | -1 = sortAsc ? 1 : -1;
    decorated.sort((a, b) => compareSortKeys(a.key, b.key, dir) || a.origIdx - b.origIdx);

    return decorated.map(({ row, origIdx }) => ({ row, origIdx }));
  }, [rows, sortKey, hasActiveCol, activeSortValue, sortAsc]);

  const handleSort = (key: string) => {
    if (sortKey === key) {
      setSortAsc((prev) => !prev);
    } else {
      setSortKey(key);
      setSortAsc(true);
    }
  };

  const colVars: Record<string, string> = {};
  const offset = selectable ? 1 : 0;
  columns.forEach((c, idx) => {
    const colIdx = idx + 1 + offset;
    if (colIdx >= 2) {
      colVars[`--col-${colIdx}`] = JSON.stringify(c.header);
    }
  });

  const rowEntries = useMemo(
    () => sortedEntries.map(({ row, origIdx }) => ({ row, key: rowKey(row, origIdx) })),
    [sortedEntries, rowKey]
  );
  const allRowKeys = useMemo(() => (selectable ? rowEntries.map((e) => e.key) : []), [selectable, rowEntries]);
  const selectedCount = useMemo(
    () => (selectable && selectedKeys ? allRowKeys.reduce((acc, k) => acc + (selectedKeys.has(k) ? 1 : 0), 0) : 0),
    [selectable, selectedKeys, allRowKeys]
  );
  const allSelected = selectable && allRowKeys.length > 0 && selectedCount === allRowKeys.length;
  const someSelected = selectable && selectedCount > 0 && selectedCount < allRowKeys.length;

  useEffect(() => {
    if (selectAllRef.current) selectAllRef.current.indeterminate = someSelected;
  }, [someSelected]);

  const exportSorted = (format: "csv" | "json") => {
    if (!exportBaseFilename) return;

    downloadExportFile(
      sortedEntries.map((entry) => entry.row),
      exportBaseFilename,
      format
    );
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "0.45rem" }}>
      {exportBaseFilename && sortedEntries.length > 0 ? (
        <div className="sl-row" style={{ justifyContent: "flex-end" }}>
          <button type="button" className="sl-btn sl-btn-sm" onClick={() => exportSorted("csv")}>
            <Download size={13} /> Export CSV
          </button>
          <button type="button" className="sl-btn sl-btn-sm" onClick={() => exportSorted("json")}>
            <Download size={13} /> Export JSON
          </button>
        </div>
      ) : null}

      <div
        tabIndex={0}
        role="region"
        aria-label={ariaLabel}
        className="sl-table-wrapper"
        style={maxHeight ? { maxBlockSize: maxHeight } : undefined}
      >
        <table className="sl-table" style={colVars as React.CSSProperties}>
          <thead>
            <tr>
              {selectable ? (
                <th scope="col" style={{ width: 34 }}>
                  <input
                    ref={selectAllRef}
                    type="checkbox"
                    checked={Boolean(allSelected)}
                    onChange={() => onToggleSelectAll?.(allRowKeys)}
                    aria-label="Select all rows"
                  />
                </th>
              ) : null}
              {columns.map((col) => {
                const ariaSort = col.sortable
                  ? sortKey === col.key
                    ? sortAsc
                      ? "ascending"
                      : "descending"
                    : "none"
                  : undefined;

                return (
                  <th key={col.key} scope="col" aria-sort={ariaSort}>
                    {col.sortable ? (
                      <button type="button" className="sl-table-sort-btn" onClick={() => handleSort(col.key)}>
                        <span>{col.header}</span>
                        {sortKey === col.key ? (
                          sortAsc ? (
                            <ArrowUp size={12} />
                          ) : (
                            <ArrowDown size={12} />
                          )
                        ) : (
                          <ArrowUpDown size={12} style={{ opacity: 0.45 }} />
                        )}
                      </button>
                    ) : (
                      col.header
                    )}
                  </th>
                );
              })}
            </tr>
          </thead>
          <tbody>
            {rowEntries.length === 0 ? (
              <tr>
                <td
                  colSpan={columns.length + (selectable ? 1 : 0)}
                  style={{ color: "var(--sl-text-secondary)", padding: "0.85rem" }}
                >
                  {emptyMessage}
                </td>
              </tr>
            ) : (
              rowEntries.map(({ row, key }, idx) => (
                <tr key={key}>
                  {selectable ? (
                    <td>
                      <input
                        type="checkbox"
                        checked={Boolean(selectedKeys?.has(key))}
                        onChange={() => onToggleSelectKey?.(key)}
                        aria-label={`Select row ${idx + 1}`}
                      />
                    </td>
                  ) : null}
                  {columns.map((col, cIdx) =>
                    col.isRowHeader || (!selectable && cIdx === 0) ? (
                      <th key={col.key} scope="row">
                        {col.render(row, idx)}
                      </th>
                    ) : (
                      <td key={col.key}>{col.render(row, idx)}</td>
                    )
                  )}
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}
