// Runs once when the server starts. A deployment's icon (OE_BRAND_ICON_PATH,
// lib/brandIcon.server.ts) that can't be read or fails the check stops the
// server here, before it serves anything: a bad file is a deploy error to
// fix, never a silent fallback. Unset, nothing is read.
export async function register(): Promise<void> {
  if (process.env.NEXT_RUNTIME !== "nodejs") return;
  const { checkBrandIconOrExit } = await import("@/lib/brandIcon.server");
  checkBrandIconOrExit();
}
