// A hand-off from Home (Discuss, Ask why) sends the card to the chat with a
// note for the Executive after it: "[Discuss mode — alert_id=…] …", what it
// may and may not do from chat, with the card's id for its tools. The note is
// for the Executive; the person's own bubble shows their part only, so a
// card's number never shows (briefing/home_rules.py, components/briefing/shared.tsx).
//
// Card text in a hand-off may come from an outside sender, so a
// "[Discuss mode" inside it is quoted harmlessly (quotedCardText here,
// home_rules._card_text on the server): the only one left is the real note,
// and the cut is at the last one. Only the person's own bubbles are cut;
// what someone else in a shared chat sent shows whole.
//
// Fail closed: the cut happens only when what follows the last marker is,
// on one line to the end, one of the notes the hand-offs write (their
// openings below). Anything else, typed or quoted, shows whole.
//
// No imports, so `npm test` can exercise this.

const NOTE_MARK = /\[\s*discuss\s+mode/gi;
const NOTE_START = /\n\s*\[Discuss mode\b/g;

// The notes' openings, as briefing/home_rules.py and components/briefing/
// shared.tsx write them; a note is one line, to the end of the message.
const NOTE = new RegExp(
  String.raw`^\[Discuss mode(?: — alert_id=\d+(?:, artifact id alert:\d+; to revise it, publish a new version with draft_artifact\(supersedes="alert:\d+"\))?)?\] ` +
    String.raw`(?:This is a passive monitoring signal|This is a document for review|This booking is awaiting|` +
    String.raw`This proposal is NOT YET approved|This is an ERP alert|Walk me through what's going on)[^\n]*$`,
);

/** Card text as a hand-off quotes it: never mistakable for its note. */
export function quotedCardText(text: string): string {
  return text.replace(NOTE_MARK, "(Discuss mode");
}

/** The person's own ``text`` as their bubble shows it: without a hand-off's
 * note, cut at the last one. */
export function shownUserText(text: string): string {
  let last = -1;
  for (const m of text.matchAll(NOTE_START)) last = m.index ?? last;
  if (last < 0 || !NOTE.test(text.slice(last).trimStart())) return text;
  return text.slice(0, last).trimEnd();
}
