// Where to send someone after signing in: a path on this site, else "/".
// Ported from upstream OpenExecutive (ForeactLabs/OpenExecutive#815, Apache-2.0).
//
// Only a leading `/` that isn't followed by another `/` (a browser reads
// `//host` as another site). Control characters and backslashes are refused
// anywhere: browsers drop tabs and newlines from an address before reading
// it, and read `\` as `/`. Anything that isn't one string (a repeated
// `?callbackUrl=`) goes to "/" too.
//
// Beyond upstream: the path is resolved the way a browser resolves it, and
// what comes back is that resolved path. Dot segments (`/.//host`,
// `/x/..//host`, `/%2e//host`) resolve to `//host`, which the next
// `new URL(path, origin)` would read as another site, so they go to "/".
//
// No imports, so `npm test` can exercise this.

const BASE = "https://callback.invalid";

export function safeCallbackUrl(raw: unknown): string {
  if (typeof raw !== "string" || !raw) return "/";
  if (!raw.startsWith("/") || raw.startsWith("//")) return "/";
  if (/[\u0000-\u001f\u007f\\]/.test(raw)) return "/";
  let url: URL;
  try {
    url = new URL(raw, BASE);
  } catch {
    return "/";
  }
  if (url.origin !== BASE) return "/";
  const path = url.pathname + url.search + url.hash;
  if (!path.startsWith("/") || path.startsWith("//") || /%2f|%5c/i.test(url.pathname.slice(0, 4))) return "/";
  return path;
}

// Whether `path`, read against this page's origin, stays on it: for the
// client-side hops after sign-in (EmbedSignIn and FrameSignIn), which resolve
// the path again.
export function staysOnOrigin(path: string, origin: string): boolean {
  try {
    return new URL(path, origin).origin === origin;
  } catch {
    return false;
  }
}
