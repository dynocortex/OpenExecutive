"use client";

import { useEffect, useState } from "react";

import { type AdvancedItem, advancedItemsByGroup } from "@/components/shell/navConfig";
import { getFixtureStatus } from "@/lib/api";
import { useIsPrincipal } from "@/lib/useIsPrincipal";

const SIMULATOR = "/demo";

/** Settings → Advanced's tools as this viewer sees them, by group: the
 * principal-only ones for the principal alone, and the Company Simulator only
 * where the server turns it on (OE_FIXTURES_ENABLED, never a public
 * deployment). The Advanced page lists these, and Settings counts them. */
export function useAdvancedItems(): ReturnType<typeof advancedItemsByGroup> {
  const isPrincipal = useIsPrincipal() === true;
  const [simulator, setSimulator] = useState(false);
  useEffect(() => {
    let live = true;
    getFixtureStatus()
      .then(() => live && setSimulator(true))
      .catch(() => live && setSimulator(false));
    return () => {
      live = false;
    };
  }, []);
  return advancedItemsByGroup(isPrincipal).map((group) => ({
    ...group,
    items: group.items.filter((item: AdvancedItem) => item.href !== SIMULATOR || simulator),
  }));
}
