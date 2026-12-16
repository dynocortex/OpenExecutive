"use client";

import { useEffect, useState } from "react";

import { listGoals, listPeople, patchWatchlistItem, type WatchlistItem } from "@/lib/api";
import { useIsPrincipal } from "@/lib/useIsPrincipal";
import { isForGoals, isForPeople, type IsForChoice } from "@/lib/watchIsFor";

// "It is for" on a watch's page: the goal it serves and the teammate it
// tells (PATCH /watchlist/{slug} goal_id / person_id). The account owner
// changes them here; anyone else reads them. The server holds who it tells
// to the account owner and to an active teammate, whatever this offers.

const SELECT =
  "w-full h-11 px-3 rounded-xl text-[15px] bg-surface border border-line text-fg focus:outline-none focus:border-line-strong disabled:opacity-60";

export default function WatchIsFor({
  item,
  onSaved,
}: {
  item: WatchlistItem;
  onSaved: (item: WatchlistItem) => void;
}) {
  const owner = useIsPrincipal() === true;
  const [goals, setGoals] = useState<IsForChoice[] | null>(null);
  const [people, setPeople] = useState<IsForChoice[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!owner) return;
    let alive = true;
    listGoals()
      .then((all) => alive && setGoals(isForGoals(all, item.goal_id ?? null)))
      .catch(() => alive && setGoals([]));
    listPeople()
      .then((all) => alive && setPeople(isForPeople(all)))
      .catch(() => alive && setPeople([]));
    return () => {
      alive = false;
    };
    // Read once per page: a goal saved since keeps its own option below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [owner]);

  const save = async (patch: { goal_id?: number | null; person_id?: number | null }) => {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      onSaved(await patchWatchlistItem(item.slug, patch));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't save the watch. Try again.");
    } finally {
      setBusy(false);
    }
  };

  const goalId = item.goal_id ?? null;
  const personId = item.route_to_person_id ?? null;

  return (
    <div className="rounded-2xl border border-line bg-surface-elevated p-5 mb-4">
      <h2 className="text-base font-semibold text-fg mb-1">It is for</h2>
      {!owner ? (
        <dl className="grid grid-cols-2 gap-x-4 gap-y-2.5 text-sm">
          <dt className="text-fg-muted">Goal</dt>
          <dd className="text-fg">{item.goal_title || "None"}</dd>
          <dt className="text-fg-muted">Tells</dt>
          <dd className="text-fg">{item.person_name || "The account owner"}</dd>
        </dl>
      ) : (
        <div className="flex flex-col gap-4">
          <p className="text-sm text-fg-muted">
            The goal it serves lists it under Watching. What it finds goes to the person it tells.
          </p>
          <div>
            <label htmlFor="watch-goal" className="text-sm font-medium text-fg">
              Goal
            </label>
            <select
              id="watch-goal"
              className={`${SELECT} mt-1.5`}
              value={goalId === null ? "" : String(goalId)}
              disabled={busy || goals === null}
              onChange={(e) => void save({ goal_id: e.target.value ? Number(e.target.value) : null })}
            >
              <option value="">{goals === null ? "Loading…" : "None"}</option>
              {goalId !== null && goals !== null && !goals.some((g) => g.id === goalId) && (
                <option value={String(goalId)}>{item.goal_title || "The goal saved now"}</option>
              )}
              {(goals ?? []).map((g) => (
                <option key={g.id} value={String(g.id)}>
                  {g.label}
                </option>
              ))}
            </select>
          </div>
          <div>
            <label htmlFor="watch-person" className="text-sm font-medium text-fg">
              Tells
            </label>
            <select
              id="watch-person"
              className={`${SELECT} mt-1.5`}
              value={personId === null ? "" : String(personId)}
              disabled={busy || people === null}
              onChange={(e) => void save({ person_id: e.target.value ? Number(e.target.value) : null })}
            >
              <option value="">{people === null ? "Loading…" : "You (the account owner)"}</option>
              {personId !== null && people !== null && !people.some((p) => p.id === personId) && (
                <option value={String(personId)}>{item.person_name || "The person saved now"}</option>
              )}
              {(people ?? []).map((p) => (
                <option key={p.id} value={String(p.id)}>
                  {p.label}
                </option>
              ))}
            </select>
          </div>
          {error && (
            <p role="alert" className="text-sm text-red-500">
              {error}
            </p>
          )}
        </div>
      )}
    </div>
  );
}
