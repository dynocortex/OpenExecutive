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
// No imports, so `npm test` can exercise this.

const NOTE_MARK = /\[\s*discuss\s+mode/gi;
const NOTE_START = /\n\s*\[Discuss mode\b/g;

/** Card text as a hand-off quotes it: never mistakable for its note. */
export function quotedCardText(text: string): string {
  return text.replace(NOTE_MARK, "(Discuss mode");
}

/** The person's own ``text`` as their bubble shows it: without a hand-off's
 * note, cut at the last one. */
export function shownUserText(text: string): string {
  let last = -1;
  for (const m of text.matchAll(NOTE_START)) last = m.index ?? last;
  return last < 0 ? text : text.slice(0, last).trimEnd();
}
