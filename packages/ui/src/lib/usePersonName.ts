"use client";

// A People entry's name for a screen that only has its id (a workflow
// waiting on someone's sign-off). One GET /people per page load, shared by
// every caller. While it loads, or for an id the reader can't see, it is
// `fallback`, never the bare id.

import { useEffect, useState } from "react";

import { listPeople } from "@/lib/api";

let names: Promise<Map<number, string>> | null = null;

function load(): Promise<Map<number, string>> {
  if (!names) {
    names = listPeople()
      .then((people) => new Map(people.map((p) => [p.id, p.full_name] as [number, string])))
      .catch(() => {
        names = null; // a later mount may try again
        return new Map<number, string>();
      });
  }
  return names;
}

export function usePersonName(id: number | null | undefined, fallback = "someone on your team"): string {
  const [name, setName] = useState<string | null>(null);
  useEffect(() => {
    if (id == null) return;
    let live = true;
    void load().then((m) => {
      if (live) setName(m.get(id) ?? null);
    });
    return () => {
      live = false;
    };
  }, [id]);
  return (id != null && name) || fallback;
}
