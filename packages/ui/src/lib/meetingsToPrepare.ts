// Home's "Meetings to prepare" (GET /today `meetings_to_prepare`) and each
// meeting's own page (/briefing/prepare/<ref>): the words for a row. Times
// are the company's, as the API writes them (ISO 8601 with its offset), so
// a row reads the same wherever it's opened.
//
// No imports, so `npm test` can exercise this (scripts/meetingsToPrepare.test.mjs).

// What a meeting's ref looks like (the API makes it; anything else is no ref).
export const MEETING_REF_RE = /^[A-Za-z0-9_-]{8,32}$/;

export function isMeetingRef(value: string): boolean {
  return MEETING_REF_RE.test(value);
}

export function preparePath(ref: string): string {
  return `/briefing/prepare/${encodeURIComponent(ref)}`;
}

const WALL_RE = /^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2})(?::\d{2}(?:\.\d+)?)?(Z|[+-]\d{2}:\d{2})$/;

/** "14:00" from an ISO 8601 time with an offset, as written there; "" when unreadable. */
export function wallTime(iso: string): string {
  const m = WALL_RE.exec(iso);
  return m ? `${m[2]}:${m[3]}` : "";
}

function offsetMinutes(iso: string): number | null {
  const m = WALL_RE.exec(iso);
  if (!m) return null;
  if (m[4] === "Z") return 0;
  const sign = m[4][0] === "-" ? -1 : 1;
  return sign * (Number(m[4].slice(1, 3)) * 60 + Number(m[4].slice(4, 6)));
}

function addDays(day: string, days: number): string {
  const d = new Date(`${day}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
}

/** "Today", "Tomorrow", or the date, for a meeting on `day` starting at `start`. */
export function dayLabel(day: string, start: string, now: Date): string {
  const offset = offsetMinutes(start);
  if (offset === null) return day;
  const today = new Date(now.getTime() + offset * 60_000).toISOString().slice(0, 10);
  if (day === today) return "Today";
  if (day === addDays(today, 1)) return "Tomorrow";
  return day;
}

/** "Today, 14:00–15:00". */
export function meetingWhen(item: { day: string; start: string; end: string }, now: Date): string {
  const from = wallTime(item.start);
  const to = wallTime(item.end);
  const times = from && to && to !== from ? `${from}–${to}` : from;
  const label = dayLabel(item.day, item.start, now);
  return times ? `${label}, ${times}` : label;
}

/** "1 person from outside the company" / "3 people from outside the company". */
export function outsideLabel(count: number): string {
  return `${count} ${count === 1 ? "person" : "people"} from outside the company`;
}

// A brief's conversation, as the API links it (/chats/<uuid>): anything else
// is no link.
const BRIEF_HREF_RE = /^\/chats\/[A-Za-z0-9-]{8,64}$/;

/** The conversation a prepared meeting's brief is in, or null. */
export function briefPath(item: { prepared: boolean; brief_href?: string | null }): string | null {
  const href = item.brief_href ?? "";
  return item.prepared && BRIEF_HREF_RE.test(href) ? href : null;
}

/** What the picker sends: the typed letters as one line, or null when not 3 to 60. */
export function searchText(raw: string): string | null {
  const text = raw.split(/\s+/).filter(Boolean).join(" ");
  return text.length >= 3 && text.length <= 60 ? text : null;
}

/** "customer" / "supplier", for "a customer in the ERP". */
export function partyKind(partyType: string): string {
  return partyType === "Supplier" ? "supplier" : "customer";
}
