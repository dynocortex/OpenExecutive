// A hand-off from Home (Discuss, Ask why) sends the card to the chat with a
// note for the Executive after it: "[Discuss mode — alert_id=…] …", what it
// may and may not do from chat, with the card's id for its tools. The note is
// for the Executive; the person's own bubble shows their part only, so a
// card's number never shows (briefing/home_rules.py, components/briefing/shared.tsx).
//
// Card text in a hand-off may come from an outside sender, so a
// "[Discuss mode" inside it is quoted harmlessly (quotedCardText here,
// home_rules._card_text on the server). Only the person's own bubbles are
// cut; what someone else in a shared chat sent shows whole.
//
// Fail closed: a bubble is cut only when it ends in one of the notes below,
// word for word, ids aside. Nothing a sender writes can match one in full
// unless it is that note, so nothing else is ever hidden.
// tests/unit/test_handoff_seeds.py renders every seed the server writes and
// checks it ends in exactly one of these.
//
// No imports, so `npm test` can exercise this.

// The notes, word for word; {id} is the card's id. JSON strings, read by the
// Python test between the two markers.
// HANDOFF-NOTES-BEGIN
export const HANDOFF_NOTES: readonly string[] = [
  "[Discuss mode — alert_id={id}] This proposal is NOT YET approved. Answer my questions conversationally. When I explicitly approve (\"ok\", \"approve\", \"go ahead\", \"do it\"), switch to execute mode: actually attempt the work (use web_search and your other tools — don't just promise), reply inline with the deliverable, schedule a fresh follow-up via schedule_followup if it's time-bound, and call ack_alert(alert_id={id}, status=\"ack\"). If I dismiss it (\"never mind\", \"drop it\"), call ack_alert(alert_id={id}, status=\"dismissed\") and stop. Until explicit approval/dismissal, take no action and do not ack.",
  "[Discuss mode — alert_id={id}, artifact id alert:{id}; to revise it, publish a new version with draft_artifact(supersedes=\"alert:{id}\")] This is a document for review, not an action to approve. Answer my questions about it conversationally. When I say I'm done (\"got it\", \"reviewed\", \"thanks\"), call ack_alert(alert_id={id}, status=\"ack\") to clear it from my queue. Take no other action.",
  "[Discuss mode — alert_id={id}] This is a passive monitoring signal, not a proposal to approve. Explain why it matters, whether it warrants any action, and what you'd recommend. Answer conversationally. Only if I explicitly ask you to act should you do more than advise; do not ack or dismiss the alert yourself.",
  "[Discuss mode] This booking is awaiting your approval on the briefing. Help me decide whether the time, attendees, and purpose make sense. Do NOT book, cancel, or ack anything from chat — I'll approve or dismiss it from the card itself.",
  "[Discuss mode — alert_id={id}] This is an ERP alert, not a proposal to approve. Explain what caused it from the ERP's own records, starting with what moved most. Answer conversationally. Only if I explicitly ask you to act should you do more than explain; do not ack or dismiss the alert yourself.",
  "[Discuss mode] Walk me through what's going on, why it matters, and what you'd recommend. The full details are in your briefing context. Answer conversationally — don't take any action unless I explicitly ask."
];
// HANDOFF-NOTES-END

const NOTE_MARK = /\[\s*discuss\s+mode/gi;
const NOTE_START = /\n\s*\[Discuss mode\b/g;

function escape(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

// Each note as a whole-string pattern: its words exactly, and one card's id
// wherever it names it (the first {id} captured, the rest the same number).
function notePattern(note: string): RegExp {
  let first = true;
  const body = escape(note).replace(/\\\{id\\\}/g, () => {
    if (first) {
      first = false;
      return "(\\d+)";
    }
    return "\\1";
  });
  return new RegExp(`^${body}$`);
}

const NOTES = HANDOFF_NOTES.map(notePattern);

/** Card text as a hand-off quotes it: never mistakable for its note. */
export function quotedCardText(text: string): string {
  return text.replace(NOTE_MARK, "(Discuss mode");
}

/** The person's own ``text`` as their bubble shows it: without a hand-off's
 * note, when it ends in one, word for word. */
export function shownUserText(text: string): string {
  let last = -1;
  for (const m of text.matchAll(NOTE_START)) last = m.index ?? last;
  if (last < 0) return text;
  const tail = text.slice(last).trim();
  return NOTES.some((note) => note.test(tail)) ? text.slice(0, last).trimEnd() : text;
}
