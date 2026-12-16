import { brandMark, iconSvg } from "@/lib/brandIcon.server";

// The tab icon: the deployment's SVG (OE_BRAND_ICON_PATH, checked at
// startup) or Open Executive's own mark. Every page links it, the sign-in
// page included, so it is served with no session (src/middleware.ts's
// matcher skips exactly /icon.svg) and with next.config.ts's policy. It
// takes no input: the same bytes every time. X-Brand-Mark says what the header
// shows beside the name ("brand", "own" or "none"), for a deploy's check: "none"
// is a deployment with a name of its own and no icon.
export const dynamic = "force-dynamic";

export function GET(): Response {
  return new Response(iconSvg(), {
    headers: {
      "content-type": "image/svg+xml; charset=utf-8",
      "cache-control": "public, max-age=0, must-revalidate",
      "x-brand-mark": brandMark(),
    },
  });
}
