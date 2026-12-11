"use client";

import Link from "next/link";

import SettingsCard from "@/components/settings/SettingsCard";

// Take the lead has no switch of its own: when the Executive looks over your
// day it acts on what it finds, and each step waits on an Approve card at
// every level: nobody watches it (orchestrator.levels, UNATTENDED).
export default function TakeTheLeadCard() {
  return (
    <SettingsCard title="Take the lead">
      <div className="flex flex-col gap-3 text-[15px] leading-snug">
        <p>
          When it looks over your day it acts on what it finds: it messages people, books meetings, starts workflows
          and makes changes in your connected apps.
        </p>
        <p className="text-fg-muted">
          Nobody is there to see these happen, so each one comes to you as an Approve card first, whatever the
          Approvals level.
        </p>
        <p>
          <Link href="/settings/executive" className="font-medium text-accent underline-offset-2 hover:underline">
            Change Approvals
          </Link>
        </p>
      </div>
    </SettingsCard>
  );
}
