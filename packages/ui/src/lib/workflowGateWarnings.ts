// Warnings the workflow designer (app/jobs/new) shows beside a step. They
// change nothing about how a run goes: the server's gates stay as they are.

import type { DynamicStep } from "./api";

type Gate = Extract<DynamicStep, { kind: "approval_gate" }>;

/** Whether a sign-off holds the run until someone says yes: it asks for
 * approve/reject (the default) and doesn't go on by itself on a timeout. A
 * question (any other reply shape) never held the run back. */
function holdsTheRun(gate: Gate): boolean {
  if (gate.expected_reply_shape && gate.expected_reply_shape !== "approve_reject") return false;
  return gate.on_timeout !== "auto_proceed";
}

/** True when the step at ``index`` is a sign-off set to go on without the
 * OK, and a Do something step comes after it before any sign-off that
 * holds the run. An unanswered sign-off then lets that step run as if it
 * had been approved. */
export function goesOnUnapprovedIntoAnAction(steps: readonly DynamicStep[], index: number): boolean {
  const gate = steps[index];
  if (!gate || gate.kind !== "approval_gate") return false;
  if (gate.on_timeout !== "auto_proceed") return false;
  if (gate.expected_reply_shape && gate.expected_reply_shape !== "approve_reject") return false;
  for (const next of steps.slice(index + 1)) {
    if (next.kind === "action") return true;
    if (next.kind === "approval_gate" && holdsTheRun(next)) return false;
  }
  return false;
}

// "Do something" is STEP_KIND_LABELS.action (lib/workflowEditorWords.ts);
// scripts/workflowGateWarnings.test.mjs holds the two together.
export const AUTO_PROCEED_BEFORE_ACTION =
  "If nobody answers in time, the Do something step after it runs as if it had been approved. " +
  "Choose Stop and flag it unless that's what you want.";

/** The designer's warning for the step at ``index``, or "" when there is none. */
export function stepWarning(steps: readonly DynamicStep[], index: number): string {
  return goesOnUnapprovedIntoAnAction(steps, index) ? AUTO_PROCEED_BEFORE_ACTION : "";
}
