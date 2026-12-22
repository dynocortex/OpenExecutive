"use client";

// The account owner's list of every share link (GET /artifact-shares), also
// one that doesn't open right now, each with Stop: also a link on a teammate's own document, which the owner
// can't open, so no link is ever left that nobody can take down.

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";

import {
  getArtifact,
  getPeopleViewer,
  listArtifacts,
  listPeople,
  listShareLinks,
  stopSharingArtifact,
} from "@/lib/api";
import { usePageCrumb } from "@/components/shell/PageCrumb";
import Button from "@/components/ui/Button";
import { PageSpinner } from "@/components/ui/Spinner";
import { formatRelativeTime } from "@/lib/relativeTime";
import {
  type ShareLinkRow,
  UNOPENED_TITLE,
  idsWithoutTitle,
  shareLinkRows,
} from "@/lib/shareLinks";
import { useIsPrincipal } from "@/lib/useIsPrincipal";

async function loadRows(): Promise<ShareLinkRow[]> {
  const [links, active, archived, people, viewer] = await Promise.all([
    listShareLinks(),
    listArtifacts(),
    listArtifacts({ archived: true }),
    // Names only: a list that can't be read leaves "someone" in their place.
    listPeople({ includeSuspended: true }).catch(() => []),
    getPeopleViewer().catch(() => null),
  ]);
  const titles = new Map([...active, ...archived].map((a) => [a.id, a.title] as const));
  // The lists stop at their first page: look up the rest one by one. One the
  // owner can't open (a teammate's own document) answers 404 and stays untitled.
  const found = await Promise.all(
    idsWithoutTitle(links, titles).map((id) =>
      getArtifact(id).then(
        (a) => [id, a.title] as const,
        () => null,
      ),
    ),
  );
  for (const hit of found) if (hit) titles.set(hit[0], hit[1]);
  const names = new Map(people.map((p) => [p.id, p.full_name] as const));
  return shareLinkRows(links, titles, names, viewer?.person_id ?? null);
}

export default function ShareLinksPage() {
  usePageCrumb("Share links");
  const isPrincipal = useIsPrincipal();
  const [rows, setRows] = useState<ShareLinkRow[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [stopping, setStopping] = useState<string | null>(null);

  useEffect(() => {
    if (isPrincipal !== true) return;
    let live = true;
    loadRows()
      .then((r) => {
        if (live) setRows(r);
      })
      .catch((e) => {
        if (live) setError(e instanceof Error ? e.message : String(e));
      });
    return () => {
      live = false;
    };
  }, [isPrincipal]);

  const stop = useCallback(async (row: ShareLinkRow) => {
    setStopping(row.id);
    setError(null);
    try {
      await stopSharingArtifact(row.id);
      setRows((current) => (current ?? []).filter((r) => r.id !== row.id));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setStopping(null);
    }
  }, []);

  return (
    <div className="flex flex-col h-full bg-surface text-fg">
      <main className="flex-1 overflow-y-auto px-4 sm:px-6 py-8">
        <div className="max-w-3xl mx-auto">
          <div className="mb-6">
            <Link href="/artifacts" className="text-[15px] text-fg-muted hover:text-fg">
              ← Documents
            </Link>
            <h1 className="mt-2 text-2xl sm:text-3xl font-bold tracking-tight text-fg mb-2">
              Share links
            </h1>
            <p className="text-[15px] text-fg-muted">
              Every document anyone has shared by link, newest first, also a link that
              doesn&apos;t open right now because its document is archived or sharing by link
              is turned off. Stop one and the link is gone for good. A teammate&apos;s own
              document is listed without its title, and you can still stop its link.
            </p>
          </div>

          {isPrincipal === false && (
            <p className="text-[15px] text-fg-muted">Only the account owner sees this page.</p>
          )}
          {isPrincipal === true && rows === null && !error && (
            <PageSpinner label="Loading share links" />
          )}
          {error && <div className="mb-4 text-[15px] text-red-400">{error}</div>}

          {rows !== null && rows.length === 0 && (
            <p className="text-[15px] text-fg-muted">No document is shared by link.</p>
          )}
          {rows !== null && rows.length > 0 && (
            <ul className="divide-y divide-line rounded-2xl border border-line bg-surface-elevated">
              {rows.map((row) => (
                <li key={row.id} className="flex flex-wrap items-center gap-3 px-4 py-3">
                  <div className="min-w-0 flex-1">
                    {row.title !== null ? (
                      <Link
                        href={`/artifacts/${encodeURIComponent(row.id)}`}
                        className="block truncate text-[15px] font-medium text-fg hover:underline"
                      >
                        {row.title}
                      </Link>
                    ) : (
                      <span className="block truncate text-[15px] italic text-fg-muted">
                        {UNOPENED_TITLE}
                      </span>
                    )}
                    <span className="text-sm text-fg-subtle">
                      Shared by {row.sharedBy}
                      {row.createdAt ? ` · ${formatRelativeTime(row.createdAt)}` : ""}
                    </span>
                  </div>
                  <Button
                    size="sm"
                    disabled={stopping === row.id}
                    onClick={() => void stop(row)}
                    aria-label={`Stop the link to ${row.title ?? UNOPENED_TITLE}`}
                  >
                    Stop
                  </Button>
                </li>
              ))}
            </ul>
          )}
        </div>
      </main>
    </div>
  );
}
