/**
 * A person's own files of ERP rows (the API's /erp-files): what the
 * Documents page says about each. Plain functions, so scripts/erpFiles.test.mjs
 * can hold them to their words.
 *
 * Each file is the person's alone, read from the ERP as them at one moment
 * (`as_of`), and deleted a fixed time later (`expires_at`); using it never
 * moves that date.
 */

export interface ErpFileSummary {
  id: string;
  handle: string;
  name: string;
  source_kind: string;
  source_name: string;
  grain: string;
  company: string | null;
  period_from: string | null;
  period_to: string | null;
  rows: number;
  bytes: number;
  truncated: boolean;
  as_of: string;
  time_zone: string | null;
  expires_at: string;
  created_at: string;
}

export interface ErpFileList {
  available: boolean;
  files: ErpFileSummary[];
}

/** Where a file downloads from, through the app's own backend path. */
export function erpFileDownloadPath(id: string): string {
  return `/api/backend/erp-files/${encodeURIComponent(id)}/download`;
}

/** "2.4 MB", "12 KB", "512 bytes". */
export function formatFileSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return "";
  if (bytes < 1024) return `${bytes} ${bytes === 1 ? "byte" : "bytes"}`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

const DAY_FORMAT: Intl.DateTimeFormatOptions = { month: "short", day: "numeric", year: "numeric" };

/**
 * The day `iso` falls on in the ERP's own time zone (`timeZone`, the
 * summary's `time_zone`), as the ERP dates its rows. Without a zone this
 * browser knows, the date `iso` is written with: the ERP writes `as_of`
 * with its site's UTC offset, so that is the site's own day too.
 */
function day(iso: string, timeZone: string | null): string {
  const when = new Date(iso);
  if (!Number.isFinite(when.getTime())) return "";
  if (timeZone) {
    try {
      return when.toLocaleDateString("en-US", { ...DAY_FORMAT, timeZone });
    } catch {
      // Not a zone this browser knows: the written date below.
    }
  }
  const written = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso);
  const local = written ? new Date(Date.UTC(Number(written[1]), Number(written[2]) - 1, Number(written[3]))) : when;
  return local.toLocaleDateString("en-US", { ...DAY_FORMAT, timeZone: "UTC" });
}

/** What the file holds: its source, rows, period and company, in one line. */
export function erpFileSubtitle(f: ErpFileSummary): string {
  const rows = `${f.rows.toLocaleString("en-US")} ${f.rows === 1 ? "row" : "rows"}`;
  const parts = [f.source_name, f.truncated ? `${rows}, stopped at the limit` : rows];
  if (f.period_from && f.period_to) parts.push(`${f.period_from} to ${f.period_to}`);
  if (f.company) parts.push(f.company);
  parts.push(formatFileSize(f.bytes));
  return parts.filter(Boolean).join(" · ");
}

/** When it was read from the ERP, on the ERP's own day: "Read from the ERP Dec 2, 2026". */
export function erpFileReadOn(f: ErpFileSummary): string {
  const on = day(f.as_of, f.time_zone);
  return on ? `Read from the ERP ${on}` : "";
}

/** How long it stays: "Deleted in 6 days", "Deleted within a day", "Deleted". */
export function erpFileKeptFor(f: ErpFileSummary, now: Date = new Date()): string {
  const ends = new Date(f.expires_at).getTime();
  if (!Number.isFinite(ends)) return "";
  const left = ends - now.getTime();
  if (left <= 0) return "Deleted";
  const days = Math.floor(left / 86_400_000);
  if (days === 0) return "Deleted within a day";
  return `Deleted in ${days} ${days === 1 ? "day" : "days"}`;
}

/** One ERP file a document lists: what the API's artifact detail carries. */
export interface ArtifactErpFile {
  handle: string;
  name?: string;
  as_of?: string;
  expires_at?: string;
  expired: boolean;
}

/** A listed file's line on the document's page: its name and the day it was
 * read, or that it is no longer kept (deleted, or 7 days after it was read). */
export function artifactErpFileLine(f: ArtifactErpFile): string {
  if (f.expired || !f.name) return "An ERP file that is no longer kept";
  const read = f.as_of ? erpFileReadOn({ as_of: f.as_of } as ErpFileSummary) : "";
  return read ? `${f.name} · ${read.replace("Read from the ERP", "read from the ERP")}` : f.name;
}

/** The note on a document made from the person's ERP files. */
export const FROM_ERP_FILES_NOTE =
  "Made from your ERP files, so it is never emailed as a file: download it here and send it yourself.";
