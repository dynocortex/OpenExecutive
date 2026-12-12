"use client";

// Whether the signed-in viewer is the principal (GET /people/me), for screens
// whose saves only the principal may make: they show read-only to anyone
// else instead of offering a save the API refuses. One request per page
// load, shared by every caller.
//
// `null` while it loads or when it can't be read. Callers treat that as "not
// the principal" for what they offer, so a control never flashes on and off;
// the API decides either way.
//
// Before anyone is the principal, /people/me says false for everyone, though
// PUT /workspace still takes a save from whoever may claim the install. That
// is on purpose: a local caller with no sign-in counts as the principal, and a
// signed-in one is sent through setup first (useFirstRunRedirect). One who
// skips it with "later" sees Workspace locked until someone claims it.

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
