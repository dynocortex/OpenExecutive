// The account owner's list of every live share link (GET /artifact-shares),
// as the Share links page shows it. The API gives only each document's id,
// who shared it and when, so a title comes from the owner's own documents;
// a teammate's own document, which the owner can't open, shows without one
// and can still be stopped.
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
