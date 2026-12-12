"use client";

// Whether the signed-in viewer is the principal (GET /people/me), for screens
// whose saves only the principal may make: they show read-only to anyone
// else instead of offering a save the API refuses. One request per page
// load, shared by every caller.
//
// `null` while it loads or when it can't be read. Callers treat that as "not
// the principal" for what they offer, so a control never flashes on and off;
// the API decides either way.

import { useEffect, useState } from "react";

import { getPeopleViewer } from "@/lib/api";

let viewer: Promise<boolean | null> | null = null;

function load(): Promise<boolean | null> {
  if (!viewer) {
    viewer = getPeopleViewer()
      .then((v) => v.is_principal)
      .catch(() => {
        viewer = null; // a later mount may try again
        return null;
      });
  }
  return viewer;
}

export function useIsPrincipal(): boolean | null {
  const [isPrincipal, setIsPrincipal] = useState<boolean | null>(null);
  useEffect(() => {
    let live = true;
    void load().then((v) => {
      if (live) setIsPrincipal(v);
    });
    return () => {
      live = false;
    };
  }, []);
  return isPrincipal;
}

/** Only for tests: forget the shared answer. */
export function resetIsPrincipalForTests(): void {
  viewer = null;
}
