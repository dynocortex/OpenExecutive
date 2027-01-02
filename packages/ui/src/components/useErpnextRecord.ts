"use client";

import { useCallback } from "react";

import { useDeskRoot, useEmbed } from "@/components/embed/EmbedProvider";
import { openMessage } from "@/lib/embed";
import { erpnextLink, erpnextRecordHref, type ErpnextRecord } from "@/lib/erpnextLinks";

// How to open an ERPNext record an alert names (lib/erpnextLinks.ts): its
// address, and in a host's frame `openInHost`, which asks the host to open it
// in its own desk. Null when it can't be linked; the page then shows text.
export type OpensRecord = { href: string; openInHost: (() => void) | null };

export function useErpnextRecord(): (record: ErpnextRecord | null | undefined) => OpensRecord | null {
  const { hostOrigin } = useEmbed();
  const configured = useDeskRoot();
  // In a frame, the desk is the one that framed the page.
  const deskRoot = hostOrigin ? `${hostOrigin}/desk` : configured;
  return useCallback(
    (record) => {
      const href = erpnextRecordHref(deskRoot, record);
      if (!href) return null;
      const link = erpnextLink(href, hostOrigin);
      const message = link.kind === "host" ? openMessage({ kind: "host", route: link.route }) : null;
      if (!message || !hostOrigin) return { href, openInHost: null };
      return { href, openInHost: () => window.parent.postMessage(message, hostOrigin) };
    },
    [deskRoot, hostOrigin],
  );
}
