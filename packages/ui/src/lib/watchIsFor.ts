// "It is for" on a watch's page (components/watchlist/WatchIsFor.tsx): the
// choices its pickers offer, kept apart from the page so they can be tested
// (scripts/watchIsFor.test.mjs).

export interface IsForChoice {
  id: number;
  label: string;
}

/** Who a watch may tell, besides the account owner: an active teammate,
 * never a contact, a suspended or archived person, a demo account, or the
 * account owner (the picker's own "You" choice). The server refuses anyone
 * but an active teammate on save. */
export function isForPeople(
  people: Array<{
    id: number;
    full_name: string;
    role?: string;
    kind?: string;
    is_principal?: boolean;
    archived?: boolean;
    suspended?: boolean;
    demo?: boolean;
  }>,
): IsForChoice[] {
  return people
    .filter((p) => (p.kind ?? "team") === "team" && !p.is_principal && !p.archived && !p.suspended && !p.demo)
    .map((p) => ({ id: p.id, label: p.role ? `${p.full_name} · ${p.role}` : p.full_name }))
    .sort((a, b) => a.label.localeCompare(b.label));
}

/** The goals a watch may serve: every saved goal that isn't done, by its
 * words, plus the one it serves now even when done. */
export function isForGoals(
  goals: Array<{ id: number | null; key_result: string; status?: string }>,
  current: number | null,
): IsForChoice[] {
  return goals
    .filter((g): g is { id: number; key_result: string; status?: string } => typeof g.id === "number")
    .filter((g) => g.status !== "done" || g.id === current)
    .map((g) => ({ id: g.id, label: g.key_result }))
    .sort((a, b) => a.label.localeCompare(b.label));
}
