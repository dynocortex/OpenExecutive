// A hand-off from Home (Discuss, Ask why) sends the card to the chat with a
// note for the Executive after it: "[Discuss mode — alert_id=…] …", what it
// may and may not do from chat, with the card's id for its tools. The note is
// for the Executive; the person's bubble shows their part only, so a card's
// number never shows (briefing/home_rules.py, components/briefing/shared.tsx).
//
// No imports, so `npm test` can exercise this.

const NOTE_START = /\n\s*\[Discuss mode\b/;

/** ``text`` as the person's bubble shows it: without a hand-off's note. */
export function shownUserText(text: string): string {
  const m = NOTE_START.exec(text);
  if (!m) return text.startsWith("[Discuss mode") ? "" : text;
  return text.slice(0, m.index).trimEnd();
}
