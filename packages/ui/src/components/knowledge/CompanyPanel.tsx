"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  deleteDocument,
  getDocument,
  getSyncedDocument,
  linkDocument,
  listDocumentsWithTags,
  listSyncSources,
  listSyncedDocuments,
  listUnansweredQuestions,
  markQuestionDocumented,
  releaseHiddenLinks,
  searchRecords,
  syncSourceNow,
  unlinkDocument,
  uploadDocument,
  type RecordTagsInfo,
  type SyncSourceStatus,
  type SyncedDoc,
  type SyncedSourceId,
  type CompanyDoc,
  type UnansweredQuestion,
} from "@/lib/api";
import {
  SOURCE_LABELS,
  filterDocs,
  formatInterval,
  formatSize,
  mergeDocs,
  recordLabel,
  recordSearchText,
  type DocRow,
  type DocSource,
} from "@/lib/companyDocs";
import { formatRelativeTime } from "@/lib/relativeTime";
import Icon from "@/components/Icon";
import Button, { buttonClass } from "@/components/ui/Button";
import OverflowMenu, { type OverflowItem } from "@/components/ui/OverflowMenu";
import SidePanel from "@/components/ui/SidePanel";
import { Spinner } from "@/components/ui/Spinner";
import UnansweredQuestions from "./UnansweredQuestions";

interface CompanyPanelProps {
  /** Reports how many documents are listed, for the tab's count. */
  onCountChange?: (count: number) => void;
}

interface Viewing {
  source: DocSource;
  name: string;
  url: string | null;
  content: string;
  /** "Linked to Customer …", for an uploaded document linked to an ERP record. */
  record: string | null;
}

/** A record chosen in the picker. */
interface PickedRecord {
  doctype: string;
  name: string;
}

/** What the record picker is choosing for: a document, or the next uploads. */
type Picking = { kind: "doc"; row: DocRow } | { kind: "uploads" };

const NO_TAGS: RecordTagsInfo = { enabled: false, doctypes: [] };

const ACCEPT = ".pdf,.docx,.doc,.xlsx,.xlsm,.csv,.md,.txt";
const POLL_MS = 3000;

const PROSE_CLASS =
  "prose prose-sm sm:prose-base max-w-none prose-p:text-fg prose-headings:text-fg prose-strong:text-fg prose-code:text-accent prose-code:bg-surface-overlay prose-code:px-1.5 prose-code:py-0.5 prose-code:rounded prose-code:text-xs prose-code:before:content-none prose-code:after:content-none prose-pre:bg-surface-overlay prose-pre:border prose-pre:border-line-strong prose-blockquote:border-line-strong prose-blockquote:text-fg-muted prose-ul:text-fg prose-ol:text-fg prose-li:marker:text-fg-muted prose-hr:border-line-strong prose-a:text-accent prose-a:no-underline hover:prose-a:underline prose-table:text-fg prose-th:text-fg prose-th:border-line-strong prose-td:border-line-strong";

// The dot beside a document's source name.
const SOURCE_DOT: Record<DocSource, string> = {
  upload: "bg-fg-subtle",
  drive: "bg-emerald-500",
  onedrive: "bg-blue-500",
  notion: "bg-sky-500",
};

export default function CompanyPanel({ onCountChange }: CompanyPanelProps) {
  const [uploads, setUploads] = useState<CompanyDoc[]>([]);
  const [synced, setSynced] = useState<Record<SyncedSourceId, SyncedDoc[]>>({
    drive: [],
    onedrive: [],
    notion: [],
  });
  const [sources, setSources] = useState<SyncSourceStatus[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [uploadProgress, setUploadProgress] = useState<string | null>(null);
  const [dragOver, setDragOver] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [sourceFilter, setSourceFilter] = useState<DocSource | "all">("all");
  const [query, setQuery] = useState("");
  const [viewing, setViewing] = useState<Viewing | null>(null);
  const [viewLoading, setViewLoading] = useState<string | null>(null);
  const [syncMessage, setSyncMessage] = useState<Partial<Record<SyncedSourceId, string>>>({});
  const [recordTags, setRecordTags] = useState<RecordTagsInfo>(NO_TAGS);
  const [uploadRecord, setUploadRecord] = useState<PickedRecord | null>(null);
  const [picking, setPicking] = useState<Picking | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  // What people asked that no document covered (GET /knowledge/questions:
  // the principal's list; empty for anyone else). Adding a document for one
  // marks it covered once the upload lands.
  const [questions, setQuestions] = useState<UnansweredQuestion[]>([]);
  const [addingFor, setAddingFor] = useState<number | null>(null);
  const addingForRef = useRef<number | null>(null);

  useEffect(() => {
    listUnansweredQuestions()
      .then((page) => setQuestions(page.questions))
      .catch(() => {});
  }, []);

  function addDocumentFor(id: number) {
    addingForRef.current = id;
    fileInputRef.current?.click();
  }

  const loadUploads = useCallback(async () => {
    const list = await listDocumentsWithTags();
    setUploads(list.documents);
    setRecordTags(list.record_tags);
  }, []);

  const loadSynced = useCallback(async (ids: SyncedSourceId[]) => {
    const lists = await Promise.all(
      ids.map((id) => listSyncedDocuments(id).then((l) => [id, l.files] as const))
    );
    setSynced((prev) => {
      const next = { ...prev };
      for (const [id, files] of lists) next[id] = files;
      return next;
    });
  }, []);

  const loadAll = useCallback(async () => {
    try {
      const [, srcs] = await Promise.all([loadUploads(), listSyncSources()]);
      setSources(srcs);
      // A source that was connected once keeps its files listed until the
      // next sync purges them, so list any source with a run on record.
      await loadSynced(srcs.filter((s) => s.enabled || s.last_run).map((s) => s.id));
    } catch {
      setError("Failed to load documents");
    } finally {
      setLoaded(true);
    }
  }, [loadSynced, loadUploads]);

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  const rows = useMemo(
    () => mergeDocs(uploads, synced.drive, synced.notion, synced.onedrive),
    [uploads, synced]
  );
  const shown = useMemo(() => filterDocs(rows, sourceFilter, query), [rows, sourceFilter, query]);

  useEffect(() => {
    if (loaded) onCountChange?.(rows.length);
  }, [loaded, rows.length, onCountChange]);

  // While any source is syncing, poll its status; refresh its files when it
  // finishes.
  const syncingIds = sources.filter((s) => s.syncing).map((s) => s.id);
  const syncingKey = syncingIds.join(",");
  useEffect(() => {
    if (!syncingKey) return;
    const timer = window.setInterval(async () => {
      try {
        const next = await listSyncSources();
        setSources(next);
        const finished = syncingKey
          .split(",")
          .filter((id) => !next.find((s) => s.id === id)?.syncing) as SyncedSourceId[];
        if (finished.length) await loadSynced(finished);
      } catch {
        // keep polling; a transient error shouldn't stop the spinner forever
      }
    }, POLL_MS);
    return () => window.clearInterval(timer);
  }, [syncingKey, loadSynced]);

  async function handleFiles(files: File[]) {
    const forQuestion = addingForRef.current;
    addingForRef.current = null;
    if (!files.length) return;
    setError(null);
    setAddingFor(forQuestion);
    const failed: string[] = [];
    for (const [i, file] of files.entries()) {
      setUploadProgress(
        files.length > 1 ? `Adding ${i + 1} of ${files.length}: ${file.name}…` : `Adding ${file.name}…`
      );
      try {
        await uploadDocument(file, "general", recordTags.enabled ? uploadRecord : null);
      } catch (e) {
        failed.push(e instanceof Error ? e.message : `Failed to upload ${file.name}`);
      }
    }
    setUploadProgress(null);
    if (fileInputRef.current) fileInputRef.current.value = "";
    if (failed.length) setError(failed.join(" · "));
    if (forQuestion !== null && failed.length < files.length) {
      try {
        setQuestions((await markQuestionDocumented(forQuestion)).questions);
      } catch {
        // The document is in; the question stays listed and can be dismissed.
      }
    }
    setAddingFor(null);
    try {
      await loadUploads();
    } catch {
      setError("Failed to refresh documents");
    }
  }

  async function handlePicked(record: PickedRecord) {
    const target = picking;
    setPicking(null);
    if (!target) return;
    if (target.kind === "uploads") {
      setUploadRecord(record);
      return;
    }
    setError(null);
    try {
      await linkDocument(target.row.ref, record.doctype, record.name);
      await loadUploads();
    } catch (e) {
      setError(e instanceof Error ? e.message : "The document couldn't be linked.");
    }
  }

  async function handleUnlink(row: DocRow) {
    if (!confirm(`Remove the link from "${row.name}"? Everyone will find it in search again.`)) return;
    setError(null);
    try {
      await unlinkDocument(row.ref);
      await loadUploads();
    } catch (e) {
      setError(e instanceof Error ? e.message : "The link couldn't be removed.");
    }
  }

  async function handleReleaseHidden() {
    const count = recordTags.hidden ?? 0;
    if (
      !confirm(
        `Remove the links of ${count} ${count === 1 ? "document" : "documents"} you can't open? ` +
          "They go back into everyone's search."
      )
    )
      return;
    setError(null);
    try {
      await releaseHiddenLinks();
      await loadUploads();
    } catch (e) {
      setError(e instanceof Error ? e.message : "The links couldn't be removed.");
    }
  }

  async function handleDelete(row: DocRow) {
    if (!confirm(`Delete "${row.name}"? It won't be used any more.`)) return;
    setError(null);
    try {
      await deleteDocument(row.ref);
      setUploads((prev) => prev.filter((d) => d.filename !== row.ref));
    } catch {
      setError("Failed to delete document");
    }
  }

  async function handleView(row: DocRow) {
    setError(null);
    setViewLoading(row.key);
    try {
      if (row.source === "upload") {
        const doc = await getDocument(row.ref);
        setViewing({
          source: "upload",
          name: doc.filename,
          url: null,
          content: doc.content,
          record: recordLabel(row.record),
        });
      } else {
        const doc = await getSyncedDocument(row.source, row.ref);
        setViewing({ source: row.source, name: doc.name, url: doc.url, content: doc.content, record: null });
      }
    } catch {
      setError("Failed to load document");
    } finally {
      setViewLoading(null);
    }
  }

  async function handleSyncNow(id: SyncedSourceId) {
    setSyncMessage((m) => ({ ...m, [id]: undefined }));
    const problem = await syncSourceNow(id);
    if (problem) {
      setSyncMessage((m) => ({ ...m, [id]: problem }));
      return;
    }
    setSources((prev) => prev.map((s) => (s.id === id ? { ...s, syncing: true } : s)));
  }

  const connected = sources.filter((s) => s.enabled);
  const usedSources = new Set(rows.map((r) => r.source));
  const filterOptions: (DocSource | "all")[] = [
    "all",
    ...(["upload", "drive", "onedrive", "notion"] as DocSource[]).filter((s) => usedSources.has(s)),
  ];

  return (
    <div className="space-y-6 max-w-4xl">
      <UnansweredQuestions
        questions={questions}
        onChange={(page) => setQuestions(page.questions)}
        onAddDocument={addDocumentFor}
        addingFor={addingFor}
      />
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <p className="text-[15px] text-fg-muted max-w-xl">
          Your own files, plus anything synced from a connected source.
        </p>
        <label
          // Adding documents from here is not for a listed question.
          // (A click forwarded to the input bubbles here too: keep that one.)
          onClick={(e) => {
            if (e.target !== fileInputRef.current) addingForRef.current = null;
          }}
          className={buttonClass(
            "primary",
            "md",
            "self-start sm:self-auto flex-shrink-0 cursor-pointer focus-within:ring-2 focus-within:ring-accent/60"
          )}
        >
          <Icon name="plus" size="w-5 h-5" />
          Add documents
          <input
            ref={fileInputRef}
            type="file"
            multiple
            className="sr-only"
            accept={ACCEPT}
            onChange={(e) => handleFiles(Array.from(e.target.files ?? []))}
          />
        </label>
      </div>

      {error && (
        <p className="text-sm text-red-500 bg-red-500/10 border border-red-500/20 rounded-xl px-4 py-3">
          {error}
        </p>
      )}

      <SourcesStrip
        connected={connected}
        anyKnown={sources.length > 0}
        messages={syncMessage}
        onSyncNow={handleSyncNow}
      />

      {(recordTags.hidden ?? 0) > 0 && (
        <div className="flex flex-col sm:flex-row sm:items-center gap-3 rounded-2xl border border-line bg-surface-overlay/50 px-5 py-4">
          <p className="flex-1 text-[15px] text-fg-muted">
            {recordTags.hidden === 1
              ? "1 document is linked to an ERP record you can't open, so it isn't listed."
              : `${recordTags.hidden} documents are linked to ERP records you can't open, so they aren't listed.`}
          </p>
          <Button className="self-start sm:self-auto" onClick={handleReleaseHidden}>
            Remove their links
          </Button>
        </div>
      )}

      {recordTags.enabled && (
        <div className="flex flex-wrap items-center gap-2 text-sm text-fg-muted">
          {uploadRecord ? (
            <>
              <span>
                New uploads will be linked to {uploadRecord.doctype} {uploadRecord.name}, and shown only to
                people who can see it in the ERP.
              </span>
              <Button size="sm" variant="ghost" onClick={() => setPicking({ kind: "uploads" })}>
                Change
              </Button>
              <Button size="sm" variant="ghost" onClick={() => setUploadRecord(null)}>
                Don&apos;t link
              </Button>
            </>
          ) : (
            <>
              <span>New uploads are for everyone.</span>
              <Button size="sm" variant="ghost" onClick={() => setPicking({ kind: "uploads" })}>
                Link them to an ERP record
              </Button>
            </>
          )}
        </div>
      )}

      <div
        onDragOver={(e) => {
          e.preventDefault();
          setDragOver(true);
        }}
        onDragLeave={() => setDragOver(false)}
        onDrop={(e) => {
          e.preventDefault();
          setDragOver(false);
          addingForRef.current = null; // a drop is never for a listed question
          handleFiles(Array.from(e.dataTransfer.files));
        }}
        className={`rounded-2xl border-2 border-dashed transition-colors text-center ${
          rows.length === 0 && loaded ? "p-10" : "px-4 py-5"
        } ${dragOver ? "border-accent bg-accent/5" : "border-line-strong/70"}`}
      >
        {uploadProgress ? (
          <p className="text-[15px] text-accent animate-pulse">{uploadProgress}</p>
        ) : (
          <p className="text-[15px] text-fg-muted">
            {rows.length === 0 && loaded
              ? "No documents yet. Drop files here to add your first ones."
              : "Drop files here to add them"}
            <span className="block text-sm text-fg-subtle mt-1">
              PDF, Word, Excel, CSV, Markdown or text, up to 50 MB each
            </span>
          </p>
        )}
      </div>

      {rows.length > 0 && (
        <div className="space-y-3">
          {(filterOptions.length > 2 || rows.length > 8) && (
            <div className="flex items-center gap-2 flex-wrap">
              {filterOptions.length > 2 &&
                filterOptions.map((opt) => (
                  <button
                    key={opt}
                    onClick={() => setSourceFilter(opt)}
                    aria-pressed={sourceFilter === opt}
                    className={`h-10 text-sm font-medium px-4 rounded-xl border transition-colors ${
                      sourceFilter === opt
                        ? "bg-accent/10 text-accent border-accent/30"
                        : "text-fg-muted border-line hover:text-fg hover:bg-surface-overlay"
                    }`}
                  >
                    {opt === "all" ? `All (${rows.length})` : SOURCE_LABELS[opt]}
                  </button>
                ))}
              {rows.length > 8 && (
                <input
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  placeholder="Search by name…"
                  aria-label="Search documents by name"
                  className="w-full sm:w-60 sm:ml-auto h-10 rounded-xl border border-line bg-surface-elevated px-3 text-sm text-fg placeholder-fg-subtle focus:outline-none focus:ring-2 focus:ring-accent/40"
                />
              )}
            </div>
          )}

          <ul className="divide-y divide-line rounded-2xl border border-line bg-surface-elevated">
            {shown.map((row) => (
              <DocListRow
                key={row.key}
                row={row}
                loading={viewLoading === row.key}
                tagsEnabled={recordTags.enabled}
                onView={() => handleView(row)}
                onDelete={() => handleDelete(row)}
                onLink={() => setPicking({ kind: "doc", row })}
                onUnlink={() => handleUnlink(row)}
              />
            ))}
            {shown.length === 0 && (
              <li className="px-5 py-8 text-[15px] text-fg-subtle text-center">
                No documents match.
              </li>
            )}
          </ul>
        </div>
      )}

      <Viewer doc={viewing} onClose={() => setViewing(null)} />
      <RecordPicker
        open={picking !== null}
        doctypes={recordTags.doctypes}
        forUploads={picking?.kind === "uploads"}
        onClose={() => setPicking(null)}
        onPick={handlePicked}
      />
    </div>
  );
}

/**
 * Choose an ERP record to link a document to: its kind, then a search of the
 * records whose names start with what was typed, as the ERP shows them to
 * the person (so only what they may see there).
 */
function RecordPicker({
  open,
  doctypes,
  forUploads,
  onClose,
  onPick,
}: {
  open: boolean;
  doctypes: string[];
  forUploads: boolean;
  onClose: () => void;
  onPick: (record: PickedRecord) => void;
}) {
  const [doctype, setDoctype] = useState("");
  const [typed, setTyped] = useState("");
  const [found, setFound] = useState<string[] | null>(null);
  const [searching, setSearching] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);

  useEffect(() => {
    if (open) {
      setDoctype((d) => (d && doctypes.includes(d) ? d : (doctypes[0] ?? "")));
      setTyped("");
      setFound(null);
      setProblem(null);
    }
  }, [open, doctypes]);

  async function search() {
    const text = recordSearchText(typed);
    if (!doctype || !text) return;
    setSearching(true);
    setProblem(null);
    try {
      setFound(await searchRecords(doctype, text));
    } catch (e) {
      setFound(null);
      setProblem(e instanceof Error ? e.message : "The ERP couldn't be searched just now.");
    } finally {
      setSearching(false);
    }
  }

  return (
    <SidePanel
      open={open}
      onClose={onClose}
      title="Link to an ERP record"
      subtitle={
        forUploads
          ? "New uploads will be shown only to people who can see this record in the ERP."
          : "The document will be shown only to people who can see this record in the ERP."
      }
    >
      <div className="space-y-4">
        <label className="block text-sm font-medium text-fg">
          Kind of record
          <select
            value={doctype}
            onChange={(e) => {
              setDoctype(e.target.value);
              setFound(null);
            }}
            className="mt-1.5 block w-full h-10 rounded-xl border border-line bg-surface-elevated px-3 text-sm text-fg focus:outline-none focus:ring-2 focus:ring-accent/40"
          >
            {doctypes.map((d) => (
              <option key={d} value={d}>
                {d}
              </option>
            ))}
          </select>
        </label>
        <form
          className="flex gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            search();
          }}
        >
          <input
            value={typed}
            onChange={(e) => setTyped(e.target.value)}
            placeholder="Its name starts with…"
            aria-label="The record's name starts with"
            maxLength={60}
            className="flex-1 h-10 rounded-xl border border-line bg-surface-elevated px-3 text-sm text-fg placeholder-fg-subtle focus:outline-none focus:ring-2 focus:ring-accent/40"
          />
          <Button size="sm" className="!h-10" type="submit" disabled={searching || !recordSearchText(typed)}>
            {searching ? "Searching…" : "Search"}
          </Button>
        </form>
        {problem && <p className="text-sm text-red-500">{problem}</p>}
        {found !== null &&
          (found.length === 0 ? (
            <p className="text-sm text-fg-muted">No {doctype} you can see in the ERP starts with that.</p>
          ) : (
            <ul className="divide-y divide-line rounded-xl border border-line">
              {found.map((name) => (
                <li key={name}>
                  <button
                    onClick={() => onPick({ doctype, name })}
                    className="block w-full text-left px-4 py-3 text-[15px] text-fg hover:bg-surface-overlay"
                  >
                    {name}
                  </button>
                </li>
              ))}
            </ul>
          ))}
      </div>
    </SidePanel>
  );
}

function SourcesStrip({
  connected,
  anyKnown,
  messages,
  onSyncNow,
}: {
  connected: SyncSourceStatus[];
  anyKnown: boolean;
  messages: Partial<Record<SyncedSourceId, string>>;
  onSyncNow: (id: SyncedSourceId) => void;
}) {
  if (!anyKnown) return null;
  if (connected.length === 0) {
    return (
      <div className="flex flex-col sm:flex-row sm:items-center gap-3 rounded-2xl border border-line bg-surface-overlay/50 px-5 py-4">
        <p className="flex-1 text-[15px] text-fg-muted">
          Connect Google Drive, OneDrive or Notion to bring documents in automatically.
        </p>
        {/* Sources are connected with environment settings; the guide says how. */}
        <Link
          href="/guide#knowledge"
          className={buttonClass("secondary", "md", "self-start sm:self-auto")}
        >
          How to connect
        </Link>
      </div>
    );
  }
  return (
    <div className="grid gap-3 sm:grid-cols-2">
      {connected.map((s) => {
        const dot = s.syncing
          ? "bg-accent animate-pulse"
          : s.last_error
            ? "bg-red-500"
            : s.last_run
              ? "bg-emerald-500"
              : "bg-fg-subtle";
        const message = messages[s.id];
        return (
          <div key={s.id} className="rounded-2xl border border-line bg-surface-elevated px-4 py-3.5">
            <div className="flex items-center gap-2.5">
              <span className={`h-2.5 w-2.5 rounded-full flex-shrink-0 ${dot}`} aria-hidden />
              <span className="text-base font-semibold text-fg truncate">{s.label}</span>
              <Button
                size="sm"
                className="ml-auto !h-10"
                onClick={() => onSyncNow(s.id)}
                disabled={s.syncing}
              >
                {s.syncing ? "Syncing…" : "Sync now"}
              </Button>
            </div>
            <p className="text-sm text-fg-muted mt-1.5">
              {s.syncing
                ? "Checking for new and changed files…"
                : s.last_run
                  ? `Last synced ${formatRelativeTime(s.last_run)} · ${s.file_count} ${
                      s.file_count === 1 ? "file" : "files"
                    }`
                  : "Not synced yet"}
              <span className="text-fg-subtle"> · syncs {formatInterval(s.interval_minutes)}</span>
            </p>
            {(s.last_error || message) && (
              <p className="text-sm text-red-500 mt-1.5">
                {message ?? s.last_error}{" "}
                {!message && (
                  <Link href="/guide#knowledge" className="underline">
                    How to fix
                  </Link>
                )}
              </p>
            )}
          </div>
        );
      })}
    </div>
  );
}

function DocListRow({
  row,
  loading,
  tagsEnabled,
  onView,
  onDelete,
  onLink,
  onUnlink,
}: {
  row: DocRow;
  loading: boolean;
  tagsEnabled: boolean;
  onView: () => void;
  onDelete: () => void;
  onLink: () => void;
  onUnlink: () => void;
}) {
  const details: string[] = [];
  if (row.source === "upload") {
    if (row.addedAt) details.push(`Added ${new Date(row.addedAt).toLocaleDateString()}`);
    if (row.sizeBytes !== null) details.push(formatSize(row.sizeBytes));
  } else {
    if (!row.indexed)
      details.push(row.unreadableReason ? `No readable text: ${row.unreadableReason}` : "No readable text");
    if (row.addedAt) details.push(`Synced ${formatRelativeTime(row.addedAt)}`);
    if (row.editedAt)
      details.push(
        `edited in ${SOURCE_LABELS[row.source]} ${new Date(row.editedAt).toLocaleDateString()}`
      );
  }
  const source = SOURCE_LABELS[row.source];
  const menu: OverflowItem[] = [];
  if (row.url) menu.push({ label: `Open in ${source} ↗`, href: row.url, external: true });
  if (row.source === "upload") {
    if (tagsEnabled && row.mayTag) {
      menu.push({
        label: row.record ? "Link to another ERP record…" : "Link to an ERP record…",
        onSelect: onLink,
      });
      if (row.record) menu.push({ label: "Remove the link", onSelect: onUnlink });
    }
    // Its uploader's or the owner's to delete, a standing rule the owner's
    // only; the server refuses anyone else.
    if (row.mayDelete) menu.push({ label: "Delete", danger: true, onSelect: onDelete });
  } else {
    // Synced files are removed at their source; say so where Delete would be.
    menu.push({ label: `Managed in ${source}: remove it there`, disabled: true });
  }
  return (
    <li className="flex items-center gap-3 sm:gap-4 px-4 sm:px-5 py-3.5">
      <span className="hidden sm:flex h-10 w-10 flex-shrink-0 items-center justify-center rounded-xl bg-surface-overlay text-fg-muted">
        <Icon name="doc" size="w-5 h-5" />
      </span>
      <div className="min-w-0 flex-1">
        <button
          onClick={onView}
          disabled={!row.indexed}
          className="block max-w-full text-[15px] text-fg font-semibold truncate hover:text-accent disabled:hover:text-fg text-left transition-colors"
        >
          {row.name}
        </button>
        <p className="text-sm text-fg-muted mt-0.5 flex items-center gap-1.5 min-w-0">
          <span className={`h-2 w-2 rounded-full flex-shrink-0 ${SOURCE_DOT[row.source]}`} aria-hidden />
          <span className="flex-shrink-0">{source}</span>
          {row.domain && (
            <span className="hidden sm:inline flex-shrink-0 capitalize text-fg-subtle">· {row.domain}</span>
          )}
          {row.record && (
            <span
              className="truncate flex-shrink text-fg-subtle"
              title="Shown only to people who can see this record in the ERP, and never in the general search."
            >
              · {recordLabel(row.record)}
            </span>
          )}
          {row.standing && (
            <span
              className="flex-shrink-0 text-fg-subtle"
              title="A standing rule: every conversation is given it, whatever the question."
            >
              · Standing rule
            </span>
          )}
          {details.length > 0 && <span className="truncate">· {details.join(" · ")}</span>}
        </p>
      </div>
      <div className="flex items-center gap-1 flex-shrink-0">
        {row.indexed && (
          <Button size="sm" className="!h-10" onClick={onView} disabled={loading}>
            <span className="inline-flex items-center gap-2">
              {loading && <Spinner />}
              View
            </span>
          </Button>
        )}
        <OverflowMenu items={menu} label={`More actions for ${row.name}`} />
      </div>
    </li>
  );
}

function Viewer({ doc, onClose }: { doc: Viewing | null; onClose: () => void }) {
  return (
    <SidePanel
      open={doc !== null}
      onClose={onClose}
      width="lg"
      title={<span className="block truncate">{doc?.name}</span>}
      subtitle={
        doc
          ? doc.source === "upload"
            ? doc.record
              ? `Uploaded document · ${doc.record}`
              : "Uploaded document"
            : `From ${SOURCE_LABELS[doc.source]}`
          : undefined
      }
      footer={
        doc?.url ? (
          <a
            href={doc.url}
            target="_blank"
            rel="noopener noreferrer"
            className={buttonClass("secondary", "md")}
          >
            Open original ↗
          </a>
        ) : undefined
      }
    >
      {doc && (
        <div className={PROSE_CLASS}>
          <ReactMarkdown remarkPlugins={[remarkGfm]} components={SAFE_MARKDOWN}>
            {doc.content}
          </ReactMarkdown>
        </div>
      )}
    </SidePanel>
  );
}

// Synced Drive / OneDrive / Notion text is written by anyone who can edit the shared
// folder or page, so the viewer never fetches its images (a remote image is a
// read beacon) and opens its links in a new tab, away from the app.
const SAFE_MARKDOWN: Components = {
  img: ({ alt }) => <span className="text-fg-subtle">[image{alt ? `: ${alt}` : ""}]</span>,
  a: ({ href, children }) => (
    <a href={href} target="_blank" rel="noopener noreferrer nofollow">
      {children}
    </a>
  ),
};
