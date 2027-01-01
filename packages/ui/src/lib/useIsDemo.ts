"use client";

// Whether the signed-in viewer is a demo person (GET /people/me `is_demo`, the
// demo gate's own test, true while the roster can't be read). One request per
// page load, shared by every caller.
//
// `null` while it loads or when it can't be read. Callers hide what a demo
// person may not use only on a clear `true`, so nothing flashes for anyone
// else; the API refuses a demo person either way.

import { useEffect, useState } from "react";

import { getPeopleViewer } from "@/lib/api";

let viewer: Promise<boolean | null> | null = null;

function load(): Promise<boolean | null> {
  if (!viewer) {
    viewer = getPeopleViewer()
      .then((v) => v.is_demo)
      .catch(() => {
        viewer = null; // a later mount may try again
        return null;
      });
  }
  return viewer;
}

export function useIsDemo(): boolean | null {
  const [isDemo, setIsDemo] = useState<boolean | null>(null);
  useEffect(() => {
    let live = true;
    void load().then((v) => {
      if (live) setIsDemo(v);
    });
    return () => {
      live = false;
    };
  }, []);
  return isDemo;
}
