"use client";

import { useEffect, useState } from "react";
import { getPeopleViewer, type PeopleViewer } from "@/lib/api";
import { mayShareChats } from "@/lib/shareAction";

// One GET /people/me for every Share on the page (each chat row asks); a
// failed one is forgotten, so the next mount asks again.
let viewer: Promise<PeopleViewer> | null = null;

function loadViewer(): Promise<PeopleViewer> {
  if (!viewer) {
    const pending = getPeopleViewer();
    viewer = pending;
    pending.catch(() => {
      if (viewer === pending) viewer = null;
    });
  }
  return viewer;
}

/** Whether to offer Share on the viewer's own chats (lib/shareAction.ts):
 * false until the viewer is known, and for a demo person. */
export function useMayShareChats(): boolean {
  const [may, setMay] = useState(false);
  useEffect(() => {
    let live = true;
    loadViewer()
      .then((v) => {
        if (live) setMay(mayShareChats(v));
      })
      .catch(() => {});
    return () => {
      live = false;
    };
  }, []);
  return may;
}
