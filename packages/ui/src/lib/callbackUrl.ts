// Where to send someone after signing in: a path on this site, else "/".
// Ported from upstream OpenExecutive (ForeactLabs/OpenExecutive#815, Apache-2.0).
//
// Only a leading `/` that isn't followed by another `/` (a browser reads
// `//host` as another site). Control characters and backslashes are refused
// anywhere: browsers drop tabs and newlines from an address before reading
// it, and read `\` as `/`. Anything that isn't one string (a repeated
// `?callbackUrl=`) goes to "/" too.
//
// No imports, so `npm test` can exercise this.
export function safeCallbackUrl(raw: unknown): string {
  if (typeof raw !== "string" || !raw) return "/";
  if (!raw.startsWith("/") || raw.startsWith("//")) return "/";
  if (/[\u0000-\u001f\u007f\\]/.test(raw)) return "/";
  return raw;
}
