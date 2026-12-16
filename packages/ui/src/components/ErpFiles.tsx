"use client";

import { useCallback, useEffect, useState } from "react";

import { deleteErpFile, listErpFiles } from "@/lib/api";
import {
  ErpFileSummary,
  erpFileDownloadPath,
  erpFileKeptFor,
  erpFileReadOn,
  erpFileSubtitle,
} from "@/lib/erpFiles";
import Button from "@/components/ui/Button";

// The Documents page's "ERP files" section: the signed-in person's own files
// of ERP rows, made in their own chat, to download or delete. Nobody else's
// ever shows here, the account owner's included; the API answers for the
// person the request is verified as. Left out when they hold none.
export default function ErpFiles() {
  const [files, setFiles] = useState<ErpFileSummary[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState<string | null>(null);

  const load = useCallback(() => {
    listErpFiles()
      .then((list) => setFiles(list.available ? list.files : []))
      .catch(() => setFiles([]));
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const remove = useCallback(
    async (f: ErpFileSummary) => {
      if (!confirm(`Delete "${f.name}"? It can't be undone; you can ask for a fresh one in chat.`)) return;
      setPending(f.id);
      setError(null);
      try {
        await deleteErpFile(f.id);
        setFiles((prev) => prev.filter((x) => x.id !== f.id));
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
        load();
      } finally {
        setPending(null);
      }
    },
    [load],
  );

  if (files.length === 0) return null;

  return (
    <section aria-labelledby="erp-files-heading" className="mt-10">
      <h2 id="erp-files-heading" className="text-base font-semibold text-fg mb-1">
        ERP files
      </h2>
      <p className="text-[15px] text-fg-muted mb-3 max-w-2xl">
        Files of your ERP data you asked for in chat, read from the ERP as you. They are yours alone, and each
        is deleted 7 days after it was read; ask in chat for a fresh one when you need today&apos;s figures.
      </p>
      {error && <div className="text-[15px] text-red-400 mb-3">Error: {error}</div>}
      <div className="overflow-hidden rounded-2xl border border-line bg-surface-elevated divide-y divide-line">
        {files.map((f) => (
          <div key={f.id} className="flex flex-wrap items-center gap-x-3 gap-y-1 px-4 py-3">
            <div className="min-w-0 flex-1">
              <div className="truncate text-[15px] font-medium text-fg">{f.name}</div>
              <div className="text-sm text-fg-muted">{erpFileSubtitle(f)}</div>
              <div className="text-sm text-fg-subtle">
                {[erpFileReadOn(f), erpFileKeptFor(f)].filter(Boolean).join(" · ")}
              </div>
            </div>
            <div className="flex items-center gap-2">
              <a
                href={erpFileDownloadPath(f.id)}
                download
                className="min-h-10 inline-flex items-center rounded-lg border border-line px-3.5 text-sm font-medium text-fg hover:bg-surface-overlay focus:outline-none focus-visible:ring-2 focus-visible:ring-accent/40"
              >
                Download
              </a>
              <Button onClick={() => remove(f)} disabled={pending === f.id}>
                Delete
              </Button>
            </div>
          </div>
        ))}
      </div>
    </section>
  );
}
