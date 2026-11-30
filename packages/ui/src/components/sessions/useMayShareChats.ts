"use client";

import { useEffect, useState } from "react";
import { getPeopleViewer, type PeopleViewer } from "@/lib/api";
import { mayShareChats } from "@/lib/shareAction";

// One GET /people/me for the Share actions mounted together (each chat row
// asks), kept briefly: an answer given while the roster couldn't be read
// (is_demo true, fail closed) or for someone since signed in as another is
// asked again on the next mount after that. A failed one is forgotten at once.
const KEEP_MS = 30_000;
let viewer: { pending: Promise<PeopleViewer>; at: number } | null = null;

function loadViewer(): Promise<PeopleViewer> {
  if (!viewer || Date.now() - viewer.at > KEEP_MS) {
    const pending = getPeopleViewer();
    const entry = { pending, at: Date.now() };
    viewer = entry;
    pending.catch(() => {
      if (viewer === entry) viewer = null;
    });
  }
  return viewer.pending;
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
