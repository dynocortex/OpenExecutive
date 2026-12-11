"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef } from "react";

import { useEmbed } from "@/components/embed/EmbedProvider";
import {
  AUTO_RETURN_MS,
  DECIDED_HEADING,
  HOST_RETURN_MS,
  PROPOSAL_SUMMARY,
  returnsOnItsOwn,
  type Decided,
} from "@/lib/cardDecided";
import { cardDecidedMessage } from "@/lib/embed";

// The decided state shared by every card (lib/cardDecided.ts): the outcome
// heading with its result line, announced to screen readers, and what was
// proposed folded under "What was proposed".

const TONE: Record<Decided, string> = {
  approved: "text-emerald-700 dark:text-emerald-300",
  declined: "text-fg",
  failed: "text-red-600 dark:text-red-400",
};

export function DecidedHead({
  decided,
  line,
  heading,
}: {
  decided: Decided;
  line?: string | null;
  // A success with its own word ("Snoozed"), in place of "Approved".
  heading?: string;
}) {
  return (
    <div role="status" aria-live="polite" className="mb-3">
      <h2 className={`text-base sm:text-[17px] font-semibold leading-snug ${TONE[decided]}`}>
        {heading ?? DECIDED_HEADING[decided]}
      </h2>
      {line && <p className="mt-1 text-sm text-fg break-words">{line}</p>}
    </div>
  );
}

/** The proposal: as it is while the card waits, folded once it's decided
 * (left open on a failure, where its details say what didn't happen). */
export function Proposal({ decided, children }: { decided: Decided | null; children: React.ReactNode }) {
  if (!decided) return <>{children}</>;
  return (
    <details className="mt-2 group" open={decided === "failed"}>
      <summary className="cursor-pointer text-sm font-medium text-fg-muted hover:text-fg">
        {PROPOSAL_SUMMARY}
      </summary>
      <div className="mt-1">{children}</div>
    </details>
  );
}

/**
 * Once a card is decided: on its own page (``onDecided`` given) the page is
 * told, once, and goes back to the list itself; anywhere else (Needs you, the
 * chat) the card leaves its list after AUTO_RETURN_MS on success. A failure
 * stays in both, so its reason can be read.
 */
export function useDecided(
  decided: Decided | null,
  onDecided: ((decided: Decided) => void) | undefined,
  leave: () => void,
): void {
  const told = useRef(false);
  const leaveRef = useRef(leave);
  useEffect(() => {
    leaveRef.current = leave;
  }, [leave]);
  useEffect(() => {
    if (!decided) return;
    if (onDecided) {
      if (!told.current) {
        told.current = true;
        onDecided(decided);
      }
      return;
    }
    if (!returnsOnItsOwn(decided)) return;
    const timer = window.setTimeout(() => leaveRef.current(), AUTO_RETURN_MS);
    return () => window.clearTimeout(timer);
  }, [decided, onDecided]);
}

/**
 * A card's own page once decided (app/cards/[id], app/cards/alert/[id]). On
 * success, once the outcome has been on screen: in a host's frame the host
 * is told, once, with `card-decided` (lib/embed.ts) addressed to exactly the
 * origin that sent `init`, and goes back to its own list; anywhere else the
 * page goes back to everything waiting. Nothing is sent before the server
 * confirmed the decision (``decided`` is set only then), and a failure, or
 * ``hold`` (an approval whose work failed), stays so the reason can be read.
 * Opened from a host's page (``back``), the way back is offered and never
 * followed on its own.
 */
export function useCardPageReturn(
  decided: Decided | null | undefined,
  back: string | null | undefined,
  hold = false,
): void {
  const router = useRouter();
  const { embedded, hostOrigin } = useEmbed();
  const told = useRef(false);
  useEffect(() => {
    if (hold || !returnsOnItsOwn(decided) || back) return;
    if (embedded && hostOrigin) {
      if (told.current) return;
      const outcome = decided;
      const timer = window.setTimeout(() => {
        told.current = true;
        window.parent.postMessage(cardDecidedMessage(outcome), hostOrigin);
      }, HOST_RETURN_MS);
      return () => window.clearTimeout(timer);
    }
    const timer = window.setTimeout(() => router.push("/"), AUTO_RETURN_MS);
    return () => window.clearTimeout(timer);
  }, [decided, back, hold, embedded, hostOrigin, router]);
}
