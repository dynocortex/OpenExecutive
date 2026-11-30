// Runs once when the server starts. A deployment's icon (OE_BRAND_ICON_PATH,
// lib/brandIcon.server.ts) that can't be read or fails the check stops the
// server here, before it serves anything: a bad file is a deploy error to
// fix, never a silent fallback. Unset, nothing is read.
export async function register(): Promise<void> {
  if (process.env.NEXT_RUNTIME !== "nodejs") return;
  const { brandIcon } = await import("@/lib/brandIcon.server");
  try {
    brandIcon();
  } catch (err) {
    console.error(`[brand icon] ${err instanceof Error ? err.message : String(err)}; not starting`);
    process.exit(1);
  }
}
