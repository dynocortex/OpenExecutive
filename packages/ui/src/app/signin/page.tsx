import { AuthError } from "next-auth";
import { cookies, headers } from "next/headers";
import { redirect } from "next/navigation";
import { GOOGLE_SIGN_IN, LOCAL_LOGIN, OIDC, auth, sessionStillAllowed, signIn } from "@/auth";
import { PRODUCT_NAME } from "@/lib/hostConfig";
import { LOCAL_LOGIN_PROVIDER_ID } from "@/lib/localLogin";
import { OIDC_PROVIDER_ID } from "@/lib/oidc";
import { safeCallbackUrl } from "@/lib/callbackUrl";
import { RETURN_COOKIE } from "@/lib/signinReturn";
import { describeError } from "@/lib/signinError";
import ProductMark from "@/components/ProductMark";
import { brandIconUrl } from "@/lib/brandIcon.server";
import EmbedSignIn, { EmbedProductName } from "@/components/embed/EmbedSignIn";
import { firstParam } from "@/lib/searchParam";

type SearchParams = Promise<{
  callbackUrl?: string | string[];
  error?: string | string[];
  reason?: string | string[];
}>;

export default async function SignInPage({ searchParams }: { searchParams: SearchParams }) {
  const query = await searchParams;
  // A repeated callbackUrl is no destination: safeCallbackUrl sends an
  // array home. The first value of the rest wins (firstParam).
  const callbackUrl = query.callbackUrl;
  const error = firstParam(query.error);
  const reason = firstParam(query.reason);
  const safeDest = safeCallbackUrl(callbackUrl);

  // If already signed in, bounce straight to the destination — but only with a
  // session the middleware still accepts. A revoked one would be sent straight
  // back here, forever.
  const session = await auth();
  if (session && (await sessionStillAllowed(session, (await headers()).get("host")))) {
    redirect(safeDest);
  }

  // A sign-in a host's page started (/signin/sso) that the provider refused
  // goes back to that page, which says so, instead of stopping here.
  if (error && (await cookies()).get(RETURN_COOKIE)) {
    redirect("/signin/sso?failed=1");
  }

  const errorMessage = error ? describeError(error, reason) : null;
  const googleConfigured = Boolean(process.env.AUTH_GOOGLE_ID?.trim());
  const buttonClass =
    "w-full rounded-md bg-white px-4 py-2 text-sm font-medium text-zinc-900 hover:bg-zinc-100 transition";

  return (
    <main className="min-h-screen flex items-center justify-center px-6">
      <div className="w-full max-w-sm rounded-2xl border border-line bg-surface/60 p-8 shadow-xl">
        <h1 className="flex items-center gap-2.5 font-display text-2xl font-extrabold tracking-tight text-fg">
          <EmbedProductName>
            {/* The deployment's icon (OE_BRAND_ICON_PATH), or this app's own mark under its own name. */}
            <ProductMark product={PRODUCT_NAME} brandIconUrl={brandIconUrl()} />
            {PRODUCT_NAME}
          </EmbedProductName>
        </h1>
        <p className="mt-2 text-sm text-fg-muted">
          {LOCAL_LOGIN
            ? "This copy runs on your computer, and only you can reach it — so there’s no sign-in."
            : "Sign in to continue."}
        </p>

        {errorMessage && (
          <p className="mt-4 rounded-md border border-red-900/50 bg-red-950/40 px-3 py-2 text-sm text-red-200">
            {errorMessage}
          </p>
        )}

        {LOCAL_LOGIN ? (
          <>
            <form
              action={async () => {
                "use server";
                try {
                  await signIn(LOCAL_LOGIN_PROVIDER_ID, { redirectTo: safeDest });
                } catch (err) {
                  // A refused sign-in throws; success throws Next's redirect, which must pass through.
                  if (err instanceof AuthError) {
                    redirect(
                      `/signin?error=${encodeURIComponent(err.type)}&callbackUrl=${encodeURIComponent(safeDest)}`,
                    );
                  }
                  throw err;
                }
              }}
              className="mt-6"
            >
              <button
                type="submit"
                className="w-full rounded-md bg-white px-4 py-2 text-sm font-medium text-zinc-900 hover:bg-zinc-100 transition"
              >
                Open
              </button>
            </form>
            <p className="mt-4 text-xs text-fg-subtle">
              To invite your team, or to run it on a server, set up Google or SSO sign-in (see docs/auth.md).
            </p>
          </>
        ) : (
          <EmbedSignIn destination={safeDest}>
            {OIDC && (
              <form
                action={async () => {
                  "use server";
                  await signIn(OIDC_PROVIDER_ID, { redirectTo: safeDest });
                }}
                className="mt-6"
              >
                <button type="submit" className={buttonClass}>
                  Sign in with {OIDC.name}
                </button>
              </form>
            )}
            {/* Google's button only when Google sign-in is set up: without
                AUTH_GOOGLE_ID it would lead to an error page. */}
            {GOOGLE_SIGN_IN && googleConfigured && (
              <form
                action={async () => {
                  "use server";
                  // Always Google's account picker: a browser already signed in
                  // to one account would otherwise go straight through as it,
                  // so another account could never be chosen.
                  await signIn("google", { redirectTo: safeDest }, { prompt: "select_account" });
                }}
                className={OIDC ? "mt-3" : "mt-6"}
              >
                <button type="submit" className={buttonClass}>
                  Sign in with Google
                </button>
              </form>
            )}
            {!googleConfigured && !OIDC && (
              <div className="mt-6 rounded-xl border border-line bg-surface-elevated px-4 py-3">
                <p className="text-sm font-medium text-fg">Sign-in isn’t set up here yet.</p>
                <p className="mt-1 text-sm text-fg-muted">
                  Ask whoever runs {PRODUCT_NAME} for you to turn on Google or SSO sign-in.
                </p>
                <p className="mt-2 text-xs text-fg-muted">If that’s you: see docs/auth.md.</p>
              </div>
            )}
          </EmbedSignIn>
        )}
      </div>
    </main>
  );
}
