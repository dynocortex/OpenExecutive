// The paths src/middleware.ts lets through without a session: Auth.js's own
// routes, exactly `/signin`, exactly `/signin/sso`, where a host's page
// sends someone with no session to get one (app/signin/sso), and exactly
// `/signout/sso`, its way out whether or not a session is left (app/signout/sso), each with an
// optional trailing slash. Auth.js's routes end at a segment boundary and the
// sign-in pages are exact matches, so a future `/api/authorizations`,
// `/signin-help` or `/signin/return` stays gated
// (scripts/middleware-matcher.test.mjs).
//
// No imports, so `npm test` can exercise it.
export const SESSION_FREE_PATH = /^\/(?:api\/auth(?:\/|$)|signin(?:\/sso)?\/?$|signout\/sso\/?$)/;

// The tab icon's own spelling. The matcher skips exactly this path, and
// next.config.ts gives exactly this path its policy (default-src 'none',
// sandbox). Next also routes a spelling that only decodes to it
// (`/%69con.svg`) to the icon's handler, which then gets a page's policy
// instead; the middleware answers every such spelling 404 (iconAlias).
export const ICON_PATH = "/icon.svg";

/** Whether `pathname`, which reached the middleware, is another spelling of
 * the icon's path: the icon's own spelling never runs it, so any path that
 * is, or decodes to, ICON_PATH here is one. */
export function iconAlias(pathname: string): boolean {
  if (pathname === ICON_PATH) return true;
  try {
    return decodeURIComponent(pathname) === ICON_PATH;
  } catch {
    return false;
  }
}
