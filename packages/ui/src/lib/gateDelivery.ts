import type { GateDelivery } from "@/lib/api";

// The line under a workflow paused for sign-off: whether the approver has the
// question (workflows/gate_delivery.py's delivery state), in words. Only
// `sent` and `self` put it where they can answer; for the others the line
// says what happened, never the state's code.

function capital(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1);
}

/** Whether the approver has the question somewhere they can answer it. */
export function gateReached(delivery: GateDelivery | null | undefined): boolean {
  return delivery === "sent" || delivery === "self";
}

/** The line for `signer` (a person's name, or "someone on your team"). */
export function gateDeliveryLine(delivery: GateDelivery | null | undefined, signer: string): string {
  switch (delivery) {
    case "sent":
    case "self":
      return `Sent to ${signer}, waiting on their reply.`;
    case "alerted":
      return `${capital(signer)} couldn't be reached in a chat app, so the question is on their Home as an alert.`;
    case "suppressed":
      return `${capital(signer)} hasn't been asked yet: the message was held back (they're on leave or outside their hours, the same message went to them moments ago, or too many messages in a short time).`;
    case "failed":
      return `${capital(signer)} hasn't been asked: sending the question failed.`;
    default:
      return `${capital(signer)} hasn't been asked yet.`;
  }
}
