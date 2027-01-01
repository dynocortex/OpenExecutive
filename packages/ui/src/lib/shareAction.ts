// Whether the viewer is offered Share on their own chats. A demo person
// shares nothing (PUT /sessions/{id}/shares answers them 403), so they are
// not offered it, nor shown the roster the Share panel lists. A viewer not
// known yet (still loading, or GET /people/me failed) is offered nothing.
//
// No imports, so `npm test` can exercise it (scripts/shareAction.test.mjs).
export function mayShareChats(viewer: { is_demo?: boolean } | null | undefined): boolean {
  return viewer?.is_demo === false;
}
