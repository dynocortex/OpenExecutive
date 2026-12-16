// What a refused request tells the person, in plain words: the server's own
// reason (FastAPI's `detail`, a string or `{ message }`), never the HTTP
// status or the raw response body, else `fallback`. Card pages and the hosts
// that frame them show this text as it is.
export function plainRefusal(body: string, fallback: string): string {
  let parsed: unknown;
  try {
    parsed = JSON.parse(body);
  } catch {
    return fallback;
  }
  const detail = (parsed as { detail?: unknown } | null)?.detail;
  if (typeof detail === "string" && detail.trim()) return detail.trim();
  const message = (detail as { message?: unknown } | null)?.message;
  if (typeof message === "string" && message.trim()) return message.trim();
  return fallback;
}
