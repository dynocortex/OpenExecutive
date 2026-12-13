// Warnings the workflow designer (app/jobs/new) shows beside a step. They
// change nothing about how a run goes: the server's gates stay as they are.

import type { DynamicStep } from "./api";

/** True when the step at ``index`` is a sign-off set to go on without the
 * OK, and the step right after it does something. An unanswered sign-off
 * then lets that step run as if it had been approved. A gate that asks a
 * question (any reply shape but approve/reject) never held the run back,
 * so it isn't flagged. */
export function goesOnUnapprovedIntoAnAction(steps: readonly DynamicStep[], index: number): boolean {
  const gate = steps[index];
  const next = steps[index + 1];
  if (!gate || gate.kind !== "approval_gate" || !next) return false;
  if (gate.on_timeout !== "auto_proceed") return false;
  if (gate.expected_reply_shape && gate.expected_reply_shape !== "approve_reject") return false;
  return next.kind === "action";
}

// "Do something" is STEP_KIND_LABELS.action (lib/workflowEditorWords.ts);
// scripts/workflowGateWarnings.test.mjs holds the two together.
export const AUTO_PROCEED_BEFORE_ACTION =
  "If nobody answers in time, the next step, Do something, runs as if it had been approved. " +
  "Choose Stop and flag it unless that's what you want.";

/** The designer's warning for the step at ``index``, or "" when there is none. */
export function stepWarning(steps: readonly DynamicStep[], index: number): string {
  return goesOnUnapprovedIntoAnAction(steps, index) ? AUTO_PROCEED_BEFORE_ACTION : "";
}
