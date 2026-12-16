"use client";

import { useState } from "react";

import ModePicker from "@/components/settings/ModePicker";
import { ConfirmDown, useReachSave } from "@/components/settings/ReachCard";
import SettingsCard from "@/components/settings/SettingsCard";
import { setReach, type DelegationSettings, type OutsideContentMode } from "@/lib/api";
import { APPROVALS_SENDS, HANDLE_IT_ANCHOR } from "@/lib/reach";

type Sends = "off" | "on";

// Handle it for me, in the Act as me block of Delegate: its own switch, the
// person's own choice (delegation/handle_it.py). Off, every reply waits for
// them to send; on, the Approvals level decides which go on their own. It
// moves through PUT /delegation/reach's "handle_it" step (on) and back to
// "inbox" (off), so turning it on runs the same checks as its own route. A
// switch left on from before it was a choice of its own holds everything
// until it is set again (needs_choice), and says so here.
export default function HandleItCard({
  settings,
  onSettings,
  level,
}: {
  settings: DelegationSettings;
  onSettings: (next: DelegationSettings) => void;
  level: OutsideContentMode | null;
}) {
  const { busy, error, save } = useReachSave(onSettings);
  const [confirming, setConfirming] = useState(false);
  const handleIt = settings.handle_it;
  if (!handleIt || !settings.enabled || !settings.inbox?.enabled) return null;

  const current: Sends = handleIt.enabled ? "on" : "off";
  const levelText = level ? APPROVALS_SENDS[level] : null;
  const pick = (to: Sends) => {
    if (to === current && !(to === "on" && handleIt.needs_choice)) return;
    if (to === "off") {
      setConfirming(true);
      return;
    }
    void save(() => setReach("handle_it"));
  };

  return (
    <div id={HANDLE_IT_ANCHOR} className="scroll-mt-24">
      <SettingsCard
        title="Handle it for me"
        titleId="handle-it-label"
        description="What it may do on its own as you: send replies it writes for your inbox and follow-ups, accept meeting invites (with Read your calendar on) and take the actions your mail suggests."
      >
        {handleIt.needs_choice && (
          <div className="mb-4 rounded-lg border border-line bg-surface-overlay px-3 py-2 text-sm text-fg">
            <p>
              Handle it for me is now your own choice, decided by Approvals. Until you choose again, everything it
              would send waits for you.
            </p>
            <button
              type="button"
              disabled={busy}
              onClick={() => void save(() => setReach("handle_it"))}
              className="mt-2 font-semibold text-accent hover:underline disabled:opacity-60"
            >
              {busy ? "Saving…" : "Keep it on"}
            </button>
          </div>
        )}
        <ModePicker<Sends>
          labelledBy="handle-it-label"
          value={current}
          disabled={busy}
          options={[
            { value: "off", label: "Off" },
            { value: "on", label: "On", disabled: !handleIt.available },
          ]}
          onPick={pick}
        />
        <p className="mt-3 text-sm text-fg-muted leading-relaxed">
          {current === "off"
            ? handleIt.available
              ? "Every reply, follow-up, invite and suggested action waits for you."
              : "Needs signed sign-ins on this server."
            : handleIt.needs_choice
              ? "Everything waits for you until you choose again."
              : levelText
                ? `Approvals is on ${levelText.label}. ${levelText.line}`
                : "Approvals decides what goes on its own."}
        </p>
        {confirming && (
          <ConfirmDown
            text="Turn Handle it for me off? Every reply, follow-up, invite and suggested action will wait for you."
            busy={busy}
            onConfirm={() => void save(() => setReach("inbox")).then((ok) => ok && setConfirming(false))}
            onCancel={() => setConfirming(false)}
          />
        )}
        {error && <p className="mt-3 text-sm text-red-500">{error}</p>}
      </SettingsCard>
    </div>
  );
}
