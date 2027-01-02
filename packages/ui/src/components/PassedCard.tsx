"use client";

import { useState } from "react";

import Button from "@/components/ui/Button";
import { rejectDecision, type DecisionInstance } from "@/lib/api";
import type { Decided } from "@/lib/cardDecided";

// A card that waited on someone who has since left, passed to the account
// owner (people/leaver_cards.py on the server). It can't be carried out as
// them any more, so there is no Approve: the owner reads it, does what still
// matters themselves (Copy helps), and dismisses it.
export function PassedCard({
  instance,
  onDecided,
}: {
  instance: DecisionInstance;
  onDecided: (decided: Decided) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const from = instance.passed_from || "someone who left";
  const text = instance.passed_text || "";
  const waiting = instance.status === "proposed";

  const dismiss = () => {
    setBusy(true);
    setError(null);
    rejectDecision(instance.id)
      .then(() => onDecided("declined"))
      .catch((e: unknown) => setError(e instanceof Error ? e.message : "Couldn't dismiss it. Try again."))
      .finally(() => setBusy(false));
  };
  const copy = () => {
    navigator.clipboard
      .writeText(text)
      .then(() => {
        setCopied(true);
        setTimeout(() => setCopied(false), 1500);
      })
      .catch(() => {
        // No clipboard (an insecure page, or permission refused): nothing to show.
      });
  };

  return (
    <section className="rounded-lg border border-line bg-surface p-4 space-y-3">
      <p className="text-sm font-medium">Passed to you from {from}, who has left.</p>
      {text && <p className="text-sm whitespace-pre-wrap break-words">{text}</p>}
      {waiting ? (
        <>
          <p className="text-sm text-fg-muted">
            It can&rsquo;t be carried out as {from} any more. Do it yourself if it still matters, then dismiss it.
          </p>
          <div className="flex flex-wrap gap-2">
            <Button variant="primary" onClick={dismiss} disabled={busy}>
              Dismiss
            </Button>
            {text && (
              <Button onClick={copy}>
                <span role="status">{copied ? "Copied" : "Copy the text"}</span>
              </Button>
            )}
          </div>
          {error && <p className="text-sm text-red-500">{error}</p>}
        </>
      ) : (
        <p className="text-sm text-fg-muted">This card is no longer waiting ({instance.status.replace(/_/g, " ")}).</p>
      )}
    </section>
  );
}
