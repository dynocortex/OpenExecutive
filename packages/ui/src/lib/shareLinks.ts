// The account owner's list of every share link (GET /artifact-shares), also
// one that doesn't open right now (its document archived, or sharing by link
// turned off), as the Share links page shows it. The API gives only each
// document's id, who shared it and when, so a title comes from the documents
// the owner can open; a teammate's own document, which the owner can't open,
// shows without one and can still be stopped.
//
// No imports, so `npm test` can exercise it (scripts/shareLinks.test.mjs).

export interface ShareLinkRow {
  id: string;
  /** The title, or null for a document the owner can't open. */
  title: string | null;
  /** Who shared it, in plain words. */
  sharedBy: string;
  createdAt: string | null;
}

export const UNOPENED_TITLE = "A teammate\u2019s own document";
export const UNKNOWN_SHARER = "Someone no longer on the People list";

/** At most this many documents are looked up one by one for a title. */
export const MAX_TITLE_LOOKUPS = 50;

/**
 * The linked documents the owner's document lists didn't name: the lists
 * stop at their first page, so an older document of the owner's own may be
 * missing from them. Each is looked up on its own; one the owner can't open
 * stays without a title.
 */
export function idsWithoutTitle(
  links: { id: string }[],
  titles: ReadonlyMap<string, string>,
  max: number = MAX_TITLE_LOOKUPS,
): string[] {
  const ids = [...new Set(links.map((l) => l.id))].filter((id) => !titles.has(id));
  return ids.slice(0, max);
}

export function shareLinkRows(
  links: { id: string; shared_by: number | null; created_at: string | null }[],
  titles: ReadonlyMap<string, string>,
  names: ReadonlyMap<number, string>,
  me: number | null = null,
): ShareLinkRow[] {
  return links
    .map((link) => ({
      id: link.id,
      title: titles.get(link.id) ?? null,
      sharedBy:
        link.shared_by !== null && link.shared_by === me
          ? "You"
          : (link.shared_by !== null ? names.get(link.shared_by) : undefined) ?? UNKNOWN_SHARER,
      createdAt: link.created_at,
    }))
    .sort((a, b) => (b.createdAt ?? "").localeCompare(a.createdAt ?? ""));
}
