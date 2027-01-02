# Deployment

Open Executive ships as two containers — the FastAPI backend and the Next.js UI —
plus one persistent volume. Anything that can run a Docker image and attach a
disk will host it: `docker compose` on a single box, a container platform, or a
Kubernetes deployment.

[docker/docker-compose.yml](../docker/docker-compose.yml) is the reference
topology. It is also what `make docker` runs locally, with one difference: the
compose UI is a `next dev` server on a bind mount, not the production image
from `Dockerfile.ui`.

---

## ⚠️ Single instance only

**The API must run exactly one replica.** The scheduler claims due rows with
`UPDATE … RETURNING`, which is safe against concurrent claims *within* a process
but not across processes: a second API container fires every scheduled action a
second time — duplicate emails, duplicate Slack messages, duplicate briefings.

There is no leader election. Whatever you deploy on, pin the API to one instance
and use a replace-in-place rollout rather than one that briefly runs two
containers. The UI is stateless and scales freely.

---

## Topology

| Component | Dockerfile | Published image | State |
|---|---|---|---|
| API | [docker/Dockerfile](../docker/Dockerfile) | `ghcr.io/sentelabsai/openexecutive-api` | One persistent volume at `/data` |
| UI | [docker/Dockerfile.ui](../docker/Dockerfile.ui) | `ghcr.io/sentelabsai/openexecutive-ui` | Stateless |

The UI never talks to the API directly from the browser. It proxies through its
own server (`/api/backend/*`), stamping the shared secret on each upstream call,
so the UI origin is the only one that *needs* to be public. See [auth.md](auth.md).

> **The compose file binds the API to `127.0.0.1` on purpose.** The UI reaches it
> over the compose network, so nothing needs it on `0.0.0.0`. If you change that
> binding or put the API behind a proxy on its own hostname, you have made it
> internet-reachable — set `BACKEND_SHARED_SECRET` **and** `OE_PUBLIC_DEPLOYMENT=1`
> before you do. Neither is set by default, and without them the API serves every
> route unauthenticated with only a log line to say so.

## Images

[.github/workflows/release-images.yml](../.github/workflows/release-images.yml)
builds both images from the Dockerfiles above, with the repo root as build
context, and pushes them to GitHub Container Registry as
`ghcr.io/<owner>/openexecutive-api` and `-ui`, after the repository's owner
(here `sentelabsai`). It runs in this repository, and in a copy whose
repository variable `PUBLISH_IMAGES` is `true`, which then publishes its own
packages, private like the copy. A pull request that changes the images'
inputs (`docker/`, the workflow, the two output scripts) builds both without
pushing. Note that `make docker` builds only the API image — the
compose file runs the UI as a `next dev` server — so this workflow is the only
thing that builds `Dockerfile.ui`.

| Tag | Set by | Meaning |
|---|---|---|
| `X.Y.Z`, `X.Y` | pushing git tag `vX.Y.Z` | A release. Pin deployments to one of these. |
| `latest` | pushing git tag `vX.Y.Z` | The most recently published release, by push order, not the highest version. Pushing a `v0.2.1` patch after `v0.3.0` moves `latest` back to `0.2.1`. |
| `main` | every push to `main` | Current head of `main`; not a release. |
| `sha-<short>` | every push | The commit the image was built from. |
| `buildcache` | every push | BuildKit layer cache. Not an image; ignore it. |

**Cutting a release** is merging the release PR.
[.github/workflows/release-please.yml](../.github/workflows/release-please.yml)
runs release-please on every push to `main` and keeps one open PR,
"chore(main): release X.Y.Z", up to date. PRs are squash-merged, so each one
lands as a single commit whose subject is the PR title, and the version comes
from those titles' conventional-commit types since the last release. Before 1.0,
`feat` and `fix` both bump the patch version and a breaking change (`!` or a
`BREAKING CHANGE:` footer) bumps the minor; minor versions are kept for
milestones. From 1.0 the usual rule applies: `feat` → minor, `fix` → patch,
breaking → major. The PR bumps
every place the version is written (listed in `release-please-config.json`)
and adds the `CHANGELOG.md` entry, which can be edited in the PR before
merging. Merges that are only `chore`/`docs`/`test`/`refactor` wait for the
next `feat` or `fix`. Merging the release PR tags the merge commit `vX.Y.Z`
and creates the GitHub Release; the tag push then runs the image workflow.
It needs the `RELEASE_PLEASE_TOKEN` repository secret (a fine-grained token
for this repository with Contents and Pull requests read/write), because
events made with the default `GITHUB_TOKEN` start no workflows: without it
the release PR would get no CI and the tag would publish no images.

Pushing a `vX.Y.Z` tag by hand still works (`git tag v0.3.0 && git push
origin v0.3.0`) but bypasses the version bump and changelog, so the release
PR is the normal path.

The image workflow runs on the tag push and publishes the versioned tags. A
push to `main` builds no images (there is no rolling `main` tag); for the
images of one exact commit, dispatch Publish images with `ref` set to its
full SHA, which publishes only `sha-<full SHA>`. It does not check CI: it
publishes whatever commit the tag or dispatch names, so the release PR
should only be merged once its CI is green. The two images are separate jobs,
so a release is not atomic — if one fails, check the package pages and re-run
the failed job from the Actions UI.

Once both images are published, the same run creates the GitHub Release for
the tag if it does not exist yet (release-please normally already made it),
with that version's `CHANGELOG.md` section as the notes. A hand-pushed tag
with no `## [X.Y.Z]` section fails that job instead of publishing an empty
release. If the images fail, no release is
created; re-running the failed job from the Actions UI creates it once the
images succeed. A release that already exists for the tag is left alone.

**Pinning by digest.** Each run's summary (Actions → Publish images → the run)
lists, per image, the digest to pin and the tags that point at it, e.g.
`ghcr.io/sentelabsai/openexecutive-api@sha256:…` for commit `<sha>`. For a
commit or release from an older run, read it from its tag:

```bash
docker buildx imagetools inspect ghcr.io/<owner>/openexecutive-api:sha-<short commit>   # or :X.Y.Z
```

**What a host checks against, from the image.** The API image holds the
release's `embed-manifest.json`, `host-list.json` and `openapi.json` (what
`make embed-outputs` writes) at `/opt/embed-outputs`, so a server with no
checkout copies them out of the image it runs:

```bash
id=$(docker create ghcr.io/<owner>/openexecutive-api@sha256:…)
docker cp "$id":/opt/embed-outputs ./embed-outputs && docker rm "$id"
```

The images are `linux/amd64` only. The API image bakes the embedding models at
build time (see the Dockerfile), which makes an emulated arm64 build
impractically slow.

> **First publish:** GitHub creates each package as private. An org admin makes
> `openexecutive-api` and `openexecutive-ui` public once under the org's
> Packages settings; until then `docker pull` needs a token with `read:packages`.

---

## Persistent state

One volume, mounted at `/data`:

- `/data/chroma_db/` — ChromaDB vector index (built-in knowledge + uploaded company docs)
- `/data/episodic_memory.db` — SQLite: episodic memory, people, alerts, scheduled actions, audit log
- `/data/company/profile.yaml` + `/data/company/docs/` — onboarding output + uploaded docs
- `/data/company/mcp_servers.json` — MCP gateway config. Placing this file is what **enables** MCP when `MCP_ENABLED` is unset; set `MCP_ENABLED=false` to keep MCP off with the file in place. A config defining no servers under `mcpServers`, or a gateway that fails to start, is logged and skipped — the API boots without MCP tools (and without the email poller) rather than failing to boot.
- `/data/company/tokens` — Bearer tokens for URL MCP servers, one `name=token` per line (the ERPNext service user's key and secret), if any is configured. It sits next to `mcp_servers.json` because the gateway reads it from there
- `/data/google_credentials/` — Google Workspace OAuth token, if that integration is enabled
- `/data/ms365_credentials/` — Microsoft 365 MSAL token cache (+ its `.cache-key`), if that integration is enabled
- `/data/company/erp_files/` — each person's own files of ERP rows, kept 7 days (`ERPNEXT_FILES`); leave it out of backups by name

Nothing hardcodes those paths. Each is an env var, and the defaults are
repo-relative so a local checkout works with no configuration:

```
VECTOR_STORE_PATH             = /data/chroma_db
EPISODIC_DB_PATH              = /data/episodic_memory.db
COMPANY_PROFILE_PATH          = /data/company/profile.yaml
MCP_SERVERS_CONFIG_PATH       = /data/company/mcp_servers.json
WORKSPACE_MCP_CREDENTIALS_DIR = /data/google_credentials
MS365_MCP_CREDENTIALS_DIR     = /data/ms365_credentials
```

On first boot the volume is empty. ChromaDB rebuilds the built-in knowledge index
from files shipped inside the Python package (`openexecutive/knowledge/builtin/`),
and the SQLite database is created on demand. The company profile stays empty
until you run the onboarding wizard against the deployed URL — the wizard failing
with "no company profile" on a fresh volume is expected, not a fault.

> **Set the owner before anyone else can sign in.** Until the install has a
> principal, anyone signed in with an address in the API's `ALLOWED_EMAILS`
> can claim it. Before you add anyone beyond the owner to `ALLOWED_EMAILS`, or
> turn on directory sync, set the owner: either the owner completes setup (the
> onboarding wizard) first, or run
> `openexecutive principal --email <their sign-in address> --name "<full name>"`
> in the API container (below).

An install that takes its company from elsewhere instead of onboarding (a demo
installation loads it with `openexecutive demo-reset --bundle <dir>`) names its
principal from the API's container:
`openexecutive principal --email <their sign-in address> --name "<full name>" [--role <role>]`.
It adds them, or makes the team member with that address the principal, with
the authority onboarding gives, and changes nothing while someone else is the
principal. Run it before anyone else can sign in: until there is a principal,
anyone signed in with an address in the API's `ALLOWED_EMAILS` may edit People. For the same reason it refuses a row that
also carries chat ids, other addresses or approval scopes, or another name than
`--name`: remove what isn't theirs on the People page, then run it again.
Run it before the first `demo-reset` too: claiming the install strips every
approval scope other rows hold (they could have been put there by anyone while
nobody was the principal), the demo roster's included, so a roster loaded
before the claim keeps its scopes only from the next reset on.
A chat started before there is a principal is kept as no one's: its lines are
labelled as from someone no longer in the chat (except to the person who
started it, until the API restarts), a later caller never takes it over, and it isn't listed as the principal's. Seed the principal first, so
their own first chats are theirs.

A reset keeps the last watch-list research run when the install already holds
the bundle's company and one of that run's alerts is still open, so the research
scan runs about once a week on a demo instead of after every reset.

---

## Required configuration

| Variable | Why |
|---|---|
| `ANTHROPIC_API_KEY` | Every agent call. The app will not start without it. |
| `BACKEND_SHARED_SECRET` | Gates every API route via `x-api-key`. Generate with `openssl rand -hex 32`; the UI needs the same value. |
| `CALLER_ASSERTION_PUBLIC_KEYS` (API), `CALLER_ASSERTION_PRIVATE_KEY` (UI) | Signed callers: the UI signs who is signed in and the API checks it, so the shared secret alone can't act as the owner. Recommended. Make the pair with `scripts/make-caller-keys.py`; see [auth.md](auth.md#signed-callers). |
| `OE_PUBLIC_DEPLOYMENT=1` | **Set this on every internet-reachable instance.** See below. |
| `OE_FIXTURES_ENABLED` | Leave unset on a server. Serves the `/fixtures` routes (the Demo page's load, unload, snapshot, reset and generate; a reset wipes the whole install) to the principal only. Off by default, `make dev` included, and never served with `OE_PUBLIC_DEPLOYMENT` set. The `openexecutive demo-reset` CLI does not need it. |
| `BACKEND_ALLOWED_ORIGINS` | Comma-separated UI origins allowed through CORS, e.g. `https://exec.example.com`. With `OE_PUBLIC_DEPLOYMENT` set these are the only ones: the `localhost:3000` origins `make dev` uses are dropped. |
| `OE_PRODUCT_NAME` (UI and API) | Optional. What the app calls itself: on the UI's own pages (the browser tab, `/signin`, a card's page opened from a host's frame), and on the API in what the Executive tells someone to do "in <product> itself", e.g. the host product's name when Open Executive runs inside it. Set it on both. Unset: Open Executive. |
| `OE_BRAND_ICON_PATH` (UI) | Optional. The absolute path of an SVG, mounted read-only into the UI container, used as the tab icon (`/icon.svg`) and as the mark beside the name in the header and on `/signin`. Plain drawing only: a short list of SVG shapes and their attributes, references only to ids in the same file; no script, event handler, style, link, image, external or data URL, DOCTYPE or entity; at most 64 KB (`packages/ui/src/lib/brandIcon.ts`). It's read and checked once when the UI starts, and a file that can't be read or fails the check stops the UI, with the reason in its log. `/icon.svg` is served to signed-out visitors too, with `Content-Security-Policy: default-src 'none'; frame-ancestors 'none'; sandbox`. Unset: Open Executive's own mark, shown in the header only under its own name; with `OE_PRODUCT_NAME` set to a name of the deployment's own, the header and `/signin` show no mark at all, and the UI says so in its log at startup (`[brand icon] OE_PRODUCT_NAME is set to … but OE_BRAND_ICON_PATH is not`). `/icon.svg` reports what the header shows in its `X-Brand-Mark` header: `brand` (the deployment's icon), `own` (Open Executive's) or `none`. |
| `OE_HOST_ORIGINS` (UI) | Optional. Origins of other apps that may frame the UI and call its short host list from their pages, e.g. `https://erp.example.com`. Unset, only the UI frames itself. See [below](#showing-open-executive-inside-another-app-oe_host_origins). |
| `OE_DESK_BASE` (UI) | Optional, needs `OE_HOST_ORIGINS`. The host's desk route that frames the UI's pages, e.g. `https://erp.example.com/desk/<page>`: a direct visit to a page then opens the same screen there. Unset, nothing is redirected. See [below](#sending-direct-visits-to-the-desk-oe_desk_base). |
| `AUTH_SECRET`, `AUTH_GOOGLE_ID`, `AUTH_GOOGLE_SECRET`, `AUTH_OIDC_ISSUER`, `AUTH_OIDC_ID`, `AUTH_OIDC_SECRET`, `AUTH_URL`, `ALLOWED_EMAILS` | UI sign-in (Google and/or SSO). Give the API the same `ALLOWED_EMAILS`, exact addresses (the compose file's `api` service reads the same `.env`): until the install has an owner, only someone signed in with one of those addresses may set it up, and with none on the API nobody signed in may (run `openexecutive principal` instead, below). The API says which at startup while nobody owns it. See [auth.md](auth.md). With SSO, register at the provider the back-channel logout URL `<UI origin>/api/auth/backchannel-logout` (session required on) and the post-logout redirect `<UI origin>/signin`, and let the provider reach the UI origin: signing out at the provider then signs out here too (auth.md, "Signing out (SSO)"). |

Integrations (Slack, Discord, email, Google Workspace, Microsoft 365) are all
optional and off unless their variables are set. [.env.example](../.env.example) is the full list.

### `OE_PUBLIC_DEPLOYMENT`

If `BACKEND_SHARED_SECRET` is unset the API serves every route unauthenticated.
That is the intended default for local development and a serious incident
anywhere else, so a deployment declares itself public:

```
OE_PUBLIC_DEPLOYMENT=1
```

With it set and no shared secret, `create_app()` raises at startup instead of
booting an open API. The check is deliberately fail-safe — any value other than
`0`/`false`/`no`/`off`/empty arms it, so a typo requires the secret rather than
skipping the check.

### Showing Open Executive inside another app (`OE_HOST_ORIGINS`)

A host app (another web app that frames Open Executive's pages and calls a short list of
its routes, [auth.md](auth.md#host-origins-showing-open-executive-inside-another-app)) is
listed on the **UI** by its exact origin:

```
OE_HOST_ORIGINS=https://erp.example.com
```

Host it like this:

- **A sibling host, one site.** Serve the UI at the root of its own host under the host
  app's registrable domain (`exec.example.com` beside `erp.example.com`), never under a
  path of the host app and never on an unrelated domain: the session cookie is
  `SameSite=Lax`, so a host on another site would get no cookie in its frame or with its
  calls (Safari and Firefox block third-party cookies).
- **Its own server block** (or its own proxy), not a location inside the host app's, with
  its own TLS, buffering off for `/api/backend/` (streamed chat), and a body limit of
  55 MB (the largest upload the API takes, with room). A header added inside a location
  can drop the server's other headers; keep the UI's own `Content-Security-Policy` as it
  sends it.
- **A fixed sign-in address.** Set `AUTH_URL=https://exec.example.com` and leave
  `AUTH_TRUST_HOST` unset, so no request's `Host` header steers where sign-in returns.
  The sign-in provider's client returns to that host.
- **Internal ports stay internal.** The API, the UI's own port and the host app's
  application port are reachable only from their proxies.
- **Nothing else on the domain serves outsiders' content.** Every host under the same
  registrable domain can make same-site requests that carry both apps' cookies. Keep a
  public website, a customer portal or uploaded files off this domain, or accept that a
  script on one of them can make same-site requests to both apps. Each app's own checks
  still stand: the UI's proxy refuses every same-site write except the host list from the
  exact host origin.

The origin also gives an ERP alert's documents their address: *Open* on the alert's card
and the document names under *What moved* link to `<origin>/desk/<doctype>/<name>`, and
ERPNext decides who may open them. With several origins listed, a page outside a frame
uses `OE_DESK_BASE`'s; without that it shows the names as text, since nothing says which
host is ERPNext. So if the only origin listed isn't an ERPNext site, its links lead
nowhere useful.

Never list the UI's own origin: its pages' writes would then be judged as a host's and
refused.

Removing an origin from `OE_HOST_ORIGINS` (and restarting the UI) stops that host's
framing and every call from its pages at once (for ERPNext, see
[Inside ERPNext's desk](#inside-erpnexts-desk-the-single-ui)). `make embed-outputs` writes the files a
host app checks itself against (`embed-manifest.json`, `host-list.json`,
`openapi.json`).

### Sending direct visits to the desk (`OE_DESK_BASE`)

When people use Open Executive inside a host's desk, a typed address or a link to one of
its pages can open the same screen there instead. Set, on the **UI**, the desk route
that frames its pages, on one of the `OE_HOST_ORIGINS`:

```
OE_DESK_BASE=https://erp.example.com/desk/<page>
```

The UI checks it at startup: an https route of one desk page (`/desk/<page>` or
`/app/<page>`; http only on localhost) with no query, fragment, user info or encoded
separator, on a listed host origin. Otherwise it
logs why and redirects nothing.

With it set, a top-level page load (`Sec-Fetch-Dest: document`, a GET or HEAD, no
prefetch) is answered with a `302` to `<desk base><path>`, `/` to the base itself
(`src/lib/deskRedirect.ts`, `docs/desk-redirect-plan.md`):

- **Not redirected:**
  - the framed page and Next's own fetches;
  - a browser that sends no fetch metadata;
  - `/api/*`, sign-in and sign-out (`/signin`, `/signin/done`, `/signin/return`,
    `/signin/sso`, `/signout/sso`);
  - a card's page (`/cards/*`), `/embed/*`, a shared chat (`/chats/shared/*`);
  - files at the root, such as `/icon.svg`;
  - any link with `standalone=1`, which the frame's confirm fallback adds.
- **Only screen-state query keys go along** (`FORWARDED_KEYS` there), and the others are
  dropped. A link whose query holds a way back, a sign-in hint, someone's own words
  (`prefill`, `draft`, `describe`) or a key that looks like a secret (`token`, `code`,
  `state`, `key`, `sig`, …) isn't redirected at all.
- **It isn't an access control:** every page keeps its own session check. Unset the
  variable and restart the UI to turn it off.

---

### Following the identity provider's directory (optional)

With SSO through Keycloak, the API can keep People in step with one group of
the realm and suspend people who leave it (`DIRECTORY_SYNC_*`, docs/auth.md,
"Following your identity provider's directory"). On the compose network the
admin API is `http://keycloak:8180`; the API container reads the same
repo-root `.env` as everything else, which is also how it checks
`DIRECTORY_SYNC_ISSUER` against `AUTH_OIDC_ISSUER`. Turn it on after a dry
run (`docker compose exec api openexecutive directory-sync --dry-run`) lists
what you expect: on a fresh install, only you, as "linked". Give the UI
`DIRECTORY_SYNC_ENABLED` too (the compose file passes it through), so someone
just added to the group is let in when they first sign in rather than after
the next run.

## Health checks

`GET /health` is exempt from the shared-secret gate so a platform health checker
can reach it unauthenticated. It returns:

```json
{"status": "ok", "builtin_knowledge_chunks": 1234, "google_tools_missing": [], "version": "0.1.0"}
```

`google_tools_missing` is the pinned Google tools startup priming could not
find. `[]` means it checked and they are all there — the only value that says
so. A list of names means a `workspace-mcp` update renamed one, or the
configured services and tool tier never loaded it; Settings → Setup status
names them too. `null` means no answer: Google Workspace is not configured, or
the probe has not finished, or it failed. Expect `null` during the startup
grace period below, so alert on a non-empty list rather than on "not `[]`".

**Give it a startup grace period of about 5 minutes.** A cold container builds
the MCP tool-discovery vector index and loads Chroma before it serves. The
embedding model is baked into the image, so no network fetch is involved, but
the work is real — a short grace period will kill the container mid-boot in a
crash loop that looks like a deploy failure.

## Resources

**2 GB of memory for the API.** 1 GB out-of-memories during ingest, where the
ONNX embedder and Chroma writes run concurrently. One shared CPU is sufficient;
the workload is I/O-bound on the Anthropic API.

---

## Google Workspace credentials

The Gmail/Calendar/Drive tools come from `workspace-mcp`, which runs co-located
inside the API as a stdio child of the MCP gateway rather than as its own
service — the product is single-tenant, so the server is inherently one per
install. It is baked into the API image and launched by
[docker/workspace-mcp-launch.sh](../docker/workspace-mcp-launch.sh) from the
`google_workspace` entry in `/data/company/mcp_servers.json` (see
[packages/core/mcp_servers.json.example](../packages/core/mcp_servers.json.example)
for the exact block).

`GWORKSPACE_AUTH_MODE` picks the auth mode; it defaults to `oauth`.

**Option A — `oauth` (single user).** Set `GOOGLE_OAUTH_CLIENT_ID` and
`GOOGLE_OAUTH_CLIENT_SECRET`. The API serves no OAuth callback, so the token has
to be seeded: complete the flow once locally with `WORKSPACE_MCP_CREDENTIALS_DIR`
pointed at a local folder, then copy the credential file onto the volume.

```bash
docker compose exec api mkdir -p /data/google_credentials
docker compose cp <local-credentials-dir>/<token-file> api:/data/google_credentials/
docker compose restart api        # the gateway reads config and credentials at startup
```

**Option B — `service_account` (domain-wide delegation).** No browser flow, but a
Workspace admin must authorize the service account's client ID for the
Gmail/Calendar/Drive scopes:

```
GWORKSPACE_AUTH_MODE=service_account
USER_GOOGLE_EMAIL=exec@yourcompany.com
GOOGLE_SERVICE_ACCOUNT_KEY_JSON=<contents of service-account.json>
```

(`GOOGLE_SERVICE_ACCOUNT_KEY_FILE`, a path to a key already on the volume, works
too. The launcher fails fast if neither the key nor `USER_GOOGLE_EMAIL` is set.)

Outbound egress is gated either way: the Executive can only email, invite, or
share with People on the roster.

Every Google Workspace call acts as the Executive's own account: the gateway
refuses a call whose `user_google_email` names any other address.

#### Narrowing the Google tool surface (optional)

Two variables decide how much of Google Workspace the co-located child loads.
Both default to everything; leave them unset unless you want less.

| Variable | Default | Values |
|---|---|---|
| `WORKSPACE_MCP_TOOLS` | `all` | `all`, or comma-separated service names: `gmail`, `calendar`, `drive`, `docs`, `sheets` (also `chat`, `forms`, `slides`, `tasks`, `contacts`, `search`, `appscript`) |
| `WORKSPACE_MCP_TOOL_TIER` | `complete` | `core`, `extended`, `complete` |

`WORKSPACE_MCP_TOOLS` reaches workspace-mcp as `--tools`, which decides which
service **modules** it imports. A service you leave out is never imported, so
none of its tools exist — not in the index, and not callable. The tier decides
how many tools per service are registered; tiers are cumulative, and `core` is
the smallest.

Both are prompt-visible. The Connected Systems block in the cached system
prompt names only the services actually loaded and pins only the tool names
that exist at the active tier, and startup priming probes the same set — so the
Executive is never told a tool is "already available" when it is not. If you
narrow these, expect the block to name fewer services; that is the intended
effect, not a fault.

Two things worth knowing before narrowing:

- `core` leaves out ten of the pinned tools — Gmail drafts, threads and
  attachments, Drive item listing, calendar freebusy, and the Docs/Sheets
  listing and info tools. `extended` and `complete` both cover all of them.
- `all` means every service only as the **whole** value (surrounding commas or
  spaces are fine). `gmail,all` is passed through as the two names `gmail` and
  `all`, and since `all` is not a service name, workspace-mcp's argument parser
  rejects it and **the child does not start at all** — you lose every Google
  tool, not just the misspelled one. Write `all` on its own, or list only real
  service names.
- Both variables reach the child through the `env` block of the
  `google_workspace` entry in `mcp_servers.json`, which must forward them
  (`"WORKSPACE_MCP_TOOLS": "$WORKSPACE_MCP_TOOLS"` and the same for
  `WORKSPACE_MCP_TOOL_TIER`, as
  [mcp_servers.json.example](../packages/core/mcp_servers.json.example) does).
  A config that forwards only one of them leaves the API filtering the prompt
  on a value the child never saw, which hides tools that are in fact callable.

A pinned tool that priming cannot find is logged once at startup, naming both
possible causes — the service list or tier excluding it, or workspace-mcp having
renamed it since the pin in `docker/Dockerfile`.

### Your own Gmail or Outlook (Act as me, optional)

Act as me lets the Executive draft replies **as the owner**, in the owner's
own Drafts (Gmail or Outlook), when they ask it to, and (with **Draft replies to my
inbox** on) for mail that needs them. Nothing goes out unless the owner sends
it: from their mailbox, or with **Send** on a reply card on Today, which needs signed
sign-ins on a server (see `docs/auth.md`). It uses a separate
credential for the owner's mailbox, read by the API directly and never handed
to workspace-mcp, so it must not live in the credentials directory above.

```bash
# On a machine with a browser, with the same OAuth client exported:
uv run --with google-auth-oauthlib python scripts/connect-own-gmail.py --email you@example.com
docker compose exec api mkdir -p /data/delegation_google
docker compose cp delegation-credentials/<file>.json api:/data/delegation_google/
```

For an Outlook mailbox (work, school or personal), run
`scripts/connect-own-outlook.py` instead, with the Microsoft 365 app from
`.env.example` exported (`MS365_MCP_CLIENT_ID`, and `MS365_MCP_TENANT_ID` if
it is single-tenant). It prints a code to enter at Microsoft's sign-in page,
from any browser, and writes the same kind of file, which goes in the same
directory. The app needs public client flows on and the delegated Graph
permissions `User.Read`, `Mail.ReadWrite` and `Mail.Send`. A person has one
mailbox for Act as me: connecting the other kind replaces the file.
The address is checked against Microsoft's directory, never the mail itself:
a personal account that signs in with another address (a Gmail one, say) and
has no Outlook address of its own on file is matched by that sign-in address,
so use it on the People page and with `--email`.

**Read my calendar (optional).** Run either script with `--calendar` to also
grant access to the person's own calendar (`calendar.events` on Google, which
the OAuth client's consent screen must list; the delegated
`Calendars.ReadWrite` permission on the Microsoft app). Then turn on **Read my
calendar** in Delegate → Act as me. The Executive reads events fresh each time
and keeps nothing. The one change it makes there is answering a meeting
invite: Accept or Decline on an invite card on Home, or an accept on its own
under Handle it for me. A credential minted without `--calendar` keeps working
for mail, and the switch says to reconnect with the flag; one minted earlier
with read-only calendar access (`calendar.readonly`, `Calendars.Read`) keeps
reading, and its invite cards say to connect again to answer.

```bash
MS365_MCP_CLIENT_ID=<app id> uv run python scripts/connect-own-outlook.py --email you@example.com
```

No restart is needed. The address must be the owner's email on the People
page, and it must not be the Executive's own `EXEC_EMAIL_ADDRESS`. Then turn
it on in Delegate → Act as me; the setup status page shows the connection.

**The file is a standing key to that mailbox.** It holds the person's
long-lived refresh token (and, for Gmail, the OAuth client's secret): whoever
reads it can read, draft and send from that mailbox until the person revokes
the app's access in their Google or Microsoft account settings. So the API
keeps it encrypted:

```bash
# Once, kept with the deployment's other secrets, never on /data:
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# → DELEGATION_CREDENTIALS_KEY=<that value> in the API's environment
docker compose stop api
docker compose run --rm --no-deps api openexecutive delegation-credentials --encrypt
docker compose start api
```

The connect scripts write a plain file, 0600; the API encrypts it in place
the first time it reads it, and the command above does every file at once
(`--dry-run` counts first; without `--encrypt` it reports, counts only).
Run `--encrypt` with the API stopped, as above: the API guards its own
rewrites, but not against another process writing the same file.
With `OE_PUBLIC_DEPLOYMENT` set the key is required: a plain file is never
used there, and the setup status page names how many are plain or can't be
opened with the key. A backup of `/data` then holds only encrypted files,
which are useless without the key, so keep the key out of that backup. Lose
the key, and each person connects their mailbox again.

Encrypting doesn't reach copies made before it: a backup, snapshot or
deleted file from when the file was plain still holds a working token. If
plain files existed, have each person revoke the app's access and connect
again (or wait until those backups have expired). Likewise, to disconnect
someone, they revoke the access in their Google or Microsoft account and
you delete the file; deleting it alone leaves older copies usable.

**Team members (optional).** Set `DELEGATION_TEAM_MEMBERS=true` and the owner
gets **Let team members use it** in Delegate → Act as me. Once they turn it
on, each team member connects their own Gmail or Outlook the same way (the script with
their own address, one file each in the same directory) and turns it on for
themselves. A team member's mail, drafts, reply cards and audit rows are
theirs alone: the owner sees only who uses it and how much.

**When someone leaves.** Archiving a person on the People page deletes their
credential file from `DELEGATION_GOOGLE_CREDENTIALS_DIR` (each of their
addresses). That stops the Executive using the grant, but the grant itself
lives at Google or Microsoft: revoke it there too (the Google account's
third-party access, or the Microsoft account's app permissions). The owner
can't be archived; make someone else the owner first.

---

## Upgrading

**Settings → About** shows the version you are running. When a newer release
is out it says so and links the release notes and this section. The API asks
GitHub's public releases API for the latest release at most every six hours,
and sends nothing about your install. Set `UPDATE_CHECK_ENABLED=false` to turn
the check off (for an air-gapped host, say); the running version is still shown.
`GET /version` returns the same facts as JSON.

There is no in-app update button: updating means replacing the containers,
which the app cannot do from inside one without being given control of the
host's Docker. Upgrade from the host instead.

1. **Read the release notes.** Each release's entry in
   [CHANGELOG.md](../CHANGELOG.md) (also on the GitHub Release) lists what
   changed. Before 1.0 a minor bump (`0.4.x` → `0.5.0`) marks a breaking
   change, such as a new required env var; do what its entry says first.
2. **Back up the database.** `/data/episodic_memory.db` is the part you cannot
   rebuild; see Backups under [Operations](#operations).
3. **Replace the containers.** Your data lives in the `executive_data` volume,
   which survives both of these.

   From a checkout, with `make docker`:

   ```bash
   git fetch --tags
   git checkout vX.Y.Z     # or `git pull` on main to follow unreleased changes
   make docker             # rebuilds the API image and restarts the stack
   ```

   From the published images: change the image tags to the new release
   (`ghcr.io/sentelabsai/openexecutive-api:X.Y.Z` and
   `ghcr.io/sentelabsai/openexecutive-ui:X.Y.Z`), then

   ```bash
   docker compose pull
   docker compose up -d
   ```

   Never run `docker compose down -v` to upgrade: `-v` deletes the volume.
4. **Check it came back.** `curl -s http://localhost:8000/health` reports the
   new `version`, and Settings → About shows it. On a deployment with a name of
   its own (`OE_PRODUCT_NAME`), `curl -sI http://localhost:3000/icon.svg`
   carries `X-Brand-Mark: brand`; `none` means its icon is not set
   (`OE_BRAND_ICON_PATH`), so the header shows no mark.

To go back, see **Rollback** under [Operations](#operations).

### One-time data changes

The API makes these itself the first time it starts on a release that has
them, once per database (each is recorded by name in `delegation_upgrades`):

- `handle_it_opt_in`: everyone with Act as me or the inbox watcher set up who
  had never turned Handle it for me on is put In training.
- `handle_it_kept_on`: everyone who had Handle it for me on keeps it acting at
  their own level. The re-confirmation (the **Keep it on** notice) is skipped
  for these existing users. It writes one audit event,
  `delegation_handle_it_kept_on`, with the count (`kept_on`) and no names,
  when it keeps any on. Right after the upgrade (before anyone sets their
  switch again), this counts how many it kept on:
  `SELECT COUNT(*) FROM delegation_handle_it WHERE chosen_at = (SELECT done_at FROM delegation_upgrades WHERE name = 'handle_it_kept_on');`

**Conversation words in the audit log.** From this release the audit log
keeps people's words (the text of each turn, tool call, specialist consult,
incoming message and knowledge search, and of the checks and passes over them)
for `CHAT_TURN_TEXT_DAYS`, 90 days by default, and clears them at once when a
conversation is deleted or a person is removed; the rows themselves stay, with
their times, codes and counts. Records of decisions keep their wording for 6
months (183 days): changed company facts, alert and approval cards, what was
done from a card, goals and watches, what a watched public source said,
document and workflow names, and the reason typed when pausing. After that
their words go too, from the audit log's rows (counted from each row's time),
from cards that were decided, dismissed or closed (counted from when they
closed; an open or snoozed card keeps its words), and from the stored text of
watched sources' signals (counted from when they were dealt with; one held for
a digest keeps its text until sent). Cards closed before the upgrade count from the
upgrade unless they were approved and their approval's finishing time is
known. A card whose words were cleared can't be reopened. The
email address of whoever acted or signed in becomes their person number after
the same period (never on a delete or a removal). An email from someone outside
the team belongs to no conversation and no person here, so only the period
clears it. There is no grace period: the first daily run after the upgrade
clears every row older than the period, and at any age those of people already
archived, in the live database and in every client slot's saved copy, then
compacts the database file once. An installation that
must keep these words, or needs time first, sets `CHAT_TURN_TEXT_DAYS=keep`
**before upgrading**: the audit log then keeps them through the period, a
delete and a removal, decision records and closed cards keep theirs past 6
months, and the answer check's record of changed sentences keeps
its text past its 30 days. It holds the audit log alone, so it isn't a full
legal hold. Two things it doesn't stop: deleting a conversation still deletes
the conversation itself, and the nightly demo reset still deletes demo people's
chats. In both cases the audit log keeps its own copy of those words. Other
tables with a time limit of their own (promises, notes about people, offers
to repeat a task) keep to it. It can be set only here, never
from the web app; the API logs `chat_text_hold=true|false` at boot. Backups
keep older copies until they expire, so keep them no longer than the period. A
conversation deleted while `keep` is set keeps its words in the audit log until
they reach the period, also after `keep` is taken off.

**What the audit log keeps with no end date, for an erasure request.** Look in
these places for a person's name or address:
- Records of decisions (the kinds in `audit/kept_text.py`): a card's headline
  or text, a company fact, a goal or a document's name can name a person, and
  "may go on its own" rows a recipient's address.
- `session_id`: a conversation in a chat app carries an id from outside (a
  Slack, Discord or Telegram user, a Google Chat space), and a mail
  conversation without a thread id the sender's address (`email:<address>`).
- Rows about mail that keep a message's or a thread's id.

---

## Microsoft 365 credentials

Outlook mail and calendar tools come from `@softeria/ms-365-mcp-server`, a
Node MCP server that — like `workspace-mcp` — runs co-located inside the API as
a stdio child of the MCP gateway. It is baked into the API image (a Node build
stage copies the pinned package and the `node` binary in; there is no npm in
the runtime image) and launched by
[docker/ms365-mcp-launch.sh](../docker/ms365-mcp-launch.sh) from the
`microsoft_365` entry in `/data/company/mcp_servers.json` (see
[packages/core/mcp_servers.json.example](../packages/core/mcp_servers.json.example)
for the exact block). Both servers can be configured at once; the Executive
discovers whichever tools are present.

Auth is the MSAL **device-code** flow against your own Entra app registration
(the server's built-in public client id is refused). Register the app (Entra
admin center → App registrations → New; *Allow public client flows: Yes*;
delegated Graph permissions `Mail.ReadWrite`, `Mail.Send`, `Calendars.ReadWrite`,
`Files.ReadWrite` and `Files.Read.All` (only with `MS365_MCP_ONEDRIVE=true`, below),
plus `User.Read` and `offline_access` for the sign-in, with admin consent —
`ms365-mcp-launch.sh --list-permissions` prints exactly what the configured
tool list requests), then set:

```
MS365_MCP_CLIENT_ID=<application (client) id>
MS365_MCP_TENANT_ID=<directory (tenant) id>          # or "common" / "consumers"
MS365_MCP_EXPECTED_USERNAME=exec@yourcompany.com     # pins the signed-in account
MS365_MCP_CLIENT_SECRET=<only for a confidential app registration>
```

The API serves no OAuth callback and needs none: sign in once from inside the
container and the refresh token lands on the volume.

```bash
docker compose exec api /usr/local/bin/ms365-mcp-launch.sh --login          # prints a URL + code; sign in as the exec mailbox
docker compose exec api /usr/local/bin/ms365-mcp-launch.sh --verify-login
docker compose restart api        # the gateway reads config and credentials at startup
```

Setup is the launcher's `--login`, never chat: `MS365_MCP_EXPECTED_USERNAME`
is what stops a different account being bound. Run `--login` again if the
refresh token is ever revoked — until then every Microsoft 365 call answers
with an error payload and the API keeps serving. The server registers its
account tools whatever `--enabled-tools` says, so the gateway refuses
`microsoft_365__login`, `logout`, `select-account` and `remove-account`
itself and leaves them out of `search_tools` results — a chat turn cannot
sign the mailbox out, wipe the seeded token or switch accounts, whatever
`mcp_servers.json` says. The example config denies them too (defense in
depth). The read-only `verify-login` and `list-accounts` stay callable.

The launcher scrubs `$VAR` placeholders that extensible-mcp leaves literal for
unset variables, refuses to start without `MS365_MCP_CLIENT_ID`, keeps the
token cache under `MS365_MCP_CREDENTIALS_DIR` (0700), and starts the server
with an **explicit allow-list** of tools (`--enabled-tools`, an anchored regex
in the launcher) rather than the upstream `mail,calendar` preset: the preset
also registers inbox forwarding rules, mailbox settings (external auto-reply),
calendar sharing and event forwarding, which can address people the gateway
never sees. Exactly the Outlook mail + calendar tools and the OneDrive tools
(plus the login tools) are exposed. Egress is gated like Google: `send-mail`, forward and every draft
tool have their recipients roster-checked from the arguments; reply,
reply-all and send-draft — whose recipient is whoever the referenced message
names — have the gateway read that message first and check the sender /
original recipients / draft recipients (reply-all checks `replyTo` and the
sender together); `create-/update-calendar-event` attendees must be People
on the roster. Every mail write's `from`, `sender` and `replyTo` may name
only `EXEC_EMAIL_ADDRESS` (the Outlook twin of the Gmail acting-account pin),
and `move-mail-message` into Deleted Items, Junk Email or Recoverable Items
is refused, so the model cannot trash mail through a move. OneDrive gets the
surface Google Drive has (search, list, upload and edit, folders, move,
rename, copy, share; no delete), but only with `MS365_MCP_ONEDRIVE=true`
and a fresh `--login`: the server asks for its tools' permissions on every
token refresh, so the file tools are off until the sign-in grants them. `download-bytes` is pinned to mail
attachments and OneDrive file content, and a OneDrive file comes back as its
text rather than base64. `share-drive-item` invitees must be on the roster
and named by email, and `create-drive-item-share-link` must be scoped to
specific people (`scope: "users"`); an invite must require sign-in and grant
only view or edit. Writes (upload, new folder, move, copy) land only in the
Executive's own drives, so nothing is written into a folder someone else
shared, and `search-onedrive-files` takes plain words only (its query goes
into the request path unencoded). The same sign-in feeds the optional
OneDrive folder sync ([onedrive_sync_setup.md](onedrive_sync_setup.md)),
which asks the launcher for a token (`--access-token`) rather than keeping a
credential of its own. Widening the allow-list
(`MS365_MCP_ENABLED_TOOLS` / `MS365_MCP_PRESET`) is an operator decision that
must come with a matching gate change in `orchestrator/mcp_gateway.py`.

### Switching the mailbox and calendar to Microsoft 365

Adding the server only gives the Executive Outlook *tools*. Three code paths
call a fixed backend without the model choosing — the inbound mailbox poller,
alert email dispatch and the scheduler's email hint, and the typed
`create_calendar_event` / `create_instant_meeting` tools with their approval
ledger. They follow two switches, both defaulting to `google`:

```
EMAIL_PROVIDER=microsoft      # poll the Outlook inbox; reply via microsoft_365__reply-mail-message
CALENDAR_PROVIDER=microsoft   # book on the Outlook calendar with a Teams link
```

The switches are independent. A chosen backend whose MCP server is missing
from `mcp_servers.json` is logged at startup and the poller skips its cycle;
boot never fails. On Microsoft the approval-time conflict check reads only the
Executive's own calendar (delegated permissions cannot read attendees'
free/busy), so it is advisory in a narrower sense than Google's.

---

## Outside URL tool servers

Any server in `company/mcp_servers.json` with a `url` and no `command`
(streamable HTTP or SSE) other than `erpnext` is behind a read-only gate
(`orchestrator/url_gate.py`). Its tools are refused unless its entry says
otherwise, in one of two keys:

```json
"issues": {
  "url": "https://issues.example.com/mcp",
  "read_only_tools": ["get_issue", "list_issues", "search_issues"]
}
```

- **`read_only_tools`**: the exact tool names the server lists, without the
  `issues__` prefix; no globs and no prefixes. Only those are offered by
  search and callable; every other tool of the server is refused, at every
  approval level and inside an approved card, and the refusal is audited as
  `mcp_url_tool_not_allowed`. A tool the server adds later is refused until
  you list it. A call goes out under the name as the server spells it in
  search results, and a name seen in two spellings (after case and hyphens
  are folded) is refused until the next restart.
- **`"writes": "approvals"`**: the server is meant to act. Its tools run
  under the safety level like any other tool, so on a level that lets the
  Executive act on its own they run with no card, and nothing checks that
  they only read. The boot log and the setup check (Settings → Advanced →
  Setup status, "Connected tool servers") name it.
- **Neither**: no tool of that server is offered or called.

`erpnext` is governed by its pin instead (only the pinned tools, each held to
its definition's digest), so either key on it is an error. The two keys can't
both be set and apply to URL servers only. Every server's name, stdio ones
included, must be letters and digits with single underscores or hyphens
between them, and can't read the same as another's: every tool call is
matched to exactly one configured server by that name, and a call that fits
none, or more than one, is refused. An entry that breaks one of these rules
has every tool refused, and the setup check and the boot log name it; the
other servers and ERPNext keep working. If the file can't be read when the
API restarts, the gate keeps what it read last (or, with nothing read,
refuses every server's tools).

**A server connected in a chat.** The principal can connect one by its
HTTPS address in their own conversation (`load_mcp_server`, naming in
`read_tools` the tools that only read). It has no entry in the file, so all
its tools start refused, and nothing connects to it yet: the app leaves the
principal a card showing the address and the names asked for. Only when
they approve it, in this app's own page (never from another site's page or
a chat app's buttons), does the app connect it, find the named tools as the
server spells them, and let those run, only on the principal's own turns in
that conversation, until the API restarts; nothing is written to
`mcp_servers.json`. The approved card lists the tools found, each
description shown as the server's own words; a server that can't be
connected, or lists none of them, closes the card as failed. Its name must
be plain and can't read as a configured server's, and its address is
checked when the card is left and again on approval: it must resolve only
to public addresses, none on this machine or a private network
(extensible-mcp resolves it again to connect, and verifies the server's
certificate). A card is tied to the registration it was left for: after a
restart, connecting the server again needs a new card.

Calls are refused exactly; search hides an unlisted tool's description on a
best-effort basis, since its text is the server's own. A listed tool is trusted by its name alone: unlike ERPNext's, these servers'
descriptions and schemas aren't pinned, so list only tools the server's own
documentation says only read, and give its token the narrowest scope it
offers. The keys are read by the gateway at each start; extensible-mcp, which
reads the same file, ignores them. The top-level `filters` block keeps its
meaning and runs first: the gate never lets through what a filter denies.

## ERPNext (oe_connector)

ERPNext's data and reports come from the oe_connector Frappe app, which
runs inside the ERPNext site and is not part of this repository. Unlike the
two servers above it is not a child of the gateway: the app serves MCP over
HTTP inside ERPNext, and the gateway reaches it by URL. It offers six read tools (`erpnext__search_catalog`,
`erpnext__run_report`, `erpnext__list_records`, …), all read-only, under a
service user that holds only the "OE Reader" role.

1. In the ERPNext bench, with the app installed, create the service user:

   ```bash
   bench --site <site> oe-connector-setup-reader [--company "Acme Ltd"]
   ```

   The last command prints the API key and secret once (`--rotate-keys`
   issues new ones). `--company` limits the user to that company.

2. Add the server to `/data/company/mcp_servers.json`:

   ```json
   "erpnext": {"url": "https://<site>/api/method/oe_connector.mcp.endpoint.handle"}
   ```

3. Put the credential in `/data/company/tokens`, next to it:

   ```
   erpnext=<api_key>:<api_secret>
   ```

   The gateway sends it as `Authorization: Bearer <api_key>:<api_secret>`, and
   oe_connector accepts that form on its MCP endpoint only. The file holds a
   live credential, so create it readable by the API's user alone before
   writing the line, and never put the key in `mcp_servers.json`:

   ```bash
   install -m 600 -o <api-user> /dev/null /data/company/tokens
   ```

   Client slots save and restore this file with `mcp_servers.json`, so each
   client's key stays with that client's config.

4. Restart the API. The Executive's Connected Systems section then names
   ERPNext and its tools, and the first call to each tool discovers it.

Use HTTPS for any site not on the same machine: the token is the
credential, and over plain `http://` on a network it travels in clear text.
`http://localhost` is fine for local development (the `http://*` deny in
`load_control` applies to `load_mcp_server` only, not to configured
servers, so nothing stops a plain-HTTP site URL). Keep `erpnext` in
`load_control.deny_names` as the example does; the gateway also refuses a
runtime server under any configured or `tokens` name, which would otherwise
be sent that name's credential.

**Who sees ERPNext data.** Out of the box every call runs as the one service
user, which can see more than most people can in ERPNext itself. So the
gateway answers `erpnext__*` calls only on the principal's own verified turn
(the web chat as the principal, their own Slack, Discord or secret-verified
Telegram, or their own Gmail-authenticated email). A teammate, an unverified
sender, Google Chat, the scheduler, workflows and other unattended runs are
refused, and the refusal is audited. A site the gateway cannot reach at
startup is skipped with a warning, but is still named as connected, so its
calls fail until the next restart after the site is back.

**Each person as themselves (phase 2).** With a signing key on both sides,
every call runs as the asking person's own ERPNext user, found by the email on
their People entry, with their roles and user permissions:

```bash
uv run --with cryptography python scripts/make-caller-keys.py --erpnext
# or, from the API image without a checkout:
docker compose run --rm api openexecutive make-caller-keys --erpnext
```

It prints `ERPNEXT_CALLER_PRIVATE_KEY`, for the API's environment only, and a
`bench set-config` line that gives oe_connector the public key. (From the
image, on a Docker daemon that keeps container output in journald, syslog or a
cloud log, add `--log-driver none` through `docker run --rm --log-driver none
<api image> openexecutive make-caller-keys …`: see [auth.md](auth.md#signed-callers).) Make a pair of
its own; never reuse the web app's. Then restart both. From then on:

- The gateway signs who is asking into each call (Ed25519, one call, those
  exact arguments, 60 seconds, once), and oe_connector refuses any call
  without a valid assertion, or presented by any user but the service user.
  A site without the public key refuses a signed call rather than ignore it.
- The principal is asked as on any verified surface, as before. A verified
  teammate is asked only where nobody else reads the reply (the web chat, a
  Slack or Discord DM, a Telegram chat), so their view never lands in a
  shared thread; in the web chat only with signed callers on
  (`CALLER_ASSERTION_PUBLIC_KEYS`, `docs/auth.md`), since without them the
  signed-in email is whatever the holder of the shared secret sends.
- Someone with no enabled ERPNext System User under that email (or whose
  email is the service user's) gets nothing, not the service user's view.
- Runs nobody is watching (the scheduler, scheduled follow-ups, workflows)
  are still refused: whoever scheduled one wrote its text and chose its
  recipient. The one exception is the morning brief's own ERP numbers
  (below), whose audience is fixed: they are signed as a `service` caller
  that oe_connector holds to the reports you list.

To rotate, add the new public key to `oe_connector_caller_public_keys`
(comma-separated), move the API to the new private key, then drop the old one.
A malformed key on either side refuses every call rather than falling back.

**Ask the Dynocortex inside ERPNext (phase 2b).** oe_connector docks an "Ask
the Dynocortex" chat panel on the right of every desk page, always open (along
the bottom on narrow screens), and adds a full page at
`/desk/ask-the-executive`. It needs per-person access (above), and a
second pair of its own that signs the other way:

```bash
uv run --with cryptography python scripts/make-caller-keys.py --erpnext-panel
# or, from the API image without a checkout:
docker compose run --rm api openexecutive make-caller-keys --erpnext-panel
```

It prints a `bench set-config` line for the private key, which stays in
ERPNext, and `ERPNEXT_PANEL_PUBLIC_KEYS` for the API. Then tell the site where
the API is, and restart both:

```bash
bench --site <site> set-config oe_connector_openexecutive_url https://<api-host>
```

- The panel posts to the site, never to OpenExecutive: oe_connector forwards
  each question to `POST /webhook/erpnext/chat`, signed (Ed25519, that exact
  body, 60 seconds, once) as the signed-in ERPNext user's email. The route
  is exempt from `BACKEND_SHARED_SECRET` because it checks that signature,
  and answers 503 without the keys or per-person access.
- Only someone on the People page as a team member gets answers; anyone else
  sees the panel disabled. ERPNext's word is all that names them, and an
  ERPNext administrator can change a user's email, so a panel turn is never
  treated as the principal or a verified teammate: it can only read ERPNext
  (as that same ERPNext user) and consult the specialists. With ERPNext
  drafts on (below), it can also leave that person a draft card, under the
  same rules as in chat (the owner, and teammates only with
  `ERPNEXT_DRAFTS_TEAMMATES`). The card says it was asked for in the panel,
  and it is approved only in the OpenExecutive web app, signed in, so
  ERPNext's word alone never creates anything. It cannot send, schedule,
  save, or reach any other system. It reads no one's memory,
  standing facts or department memory, and nothing it says is mirrored
  anywhere; it does read the company knowledge base, as a teammate on any
  channel does.
- The panel tells the turn what is open beside it: the document, list or
  report, a list's or report's filters and a list's sort, or beside Home the
  headline of the card in focus (text only; the turn never reads the card).
  All of it is treated as untrusted text, and anything malformed is dropped.
  Nothing to set up.
- The site URL must be HTTPS (plain HTTP only to the same machine); replies
  are shown with no images or live links.
- One question at a time per person, thirty an hour; conversations last an
  idle hour and end when the API restarts.

**ERP numbers in the morning brief (phase 3b).** Name the company and the
principal's morning brief ends with a few totals from ERPNext's own reports:
cash this month, receivables and payables by days past due, and yesterday's
sales. Only totals, never customer or supplier names, and only in a brief for
the principal:

```bash
ERPNEXT_BRIEF_COMPANY="Acme Ltd"   # the API's environment
```

With per-person access on, these are the only ERPNext calls a scheduled run
may make, signed as the service caller, so list the four reports in the bench:

```bash
bench --site <site> set-config -p oe_connector_unattended_reports '["Cash Flow", "Accounts Receivable Summary", "Accounts Payable Summary", "Sales Register"]'
```

A report ERPNext refuses is simply left out of the brief.

**Scheduled ERP metrics.** With the same setting, the owner can ask in chat
for one ERPNext figure on a schedule, e.g. "send me DSO every Monday at 8".
The figures are a fixed set computed from the same four reports: days sales
outstanding (receivables today against the last 90 days of sales), cash this
month, receivables, payables, and sales last week. Each goes to the owner's
own channel the way the brief does, daily or weekly at a time in their zone.
The owner can have five at most, and asks again to change or stop one.
A metric whose report ERPNext refuses is skipped for that run. The chat tools
for this, like the drafts below, are an extension the API loads only when
listed:

```bash
OPENEXECUTIVE_EXTENSIONS=openexecutive.integrations.erpnext_extension   # the API's environment
```

**Meetings to prepare.** Home can list a person's own meetings with someone
outside the company, the rest of today's and tomorrow's, each opening a page
with who is outside. It reads their own calendar through Act as me, so it
needs per-person access (above), and each person needs Act as me and Read my
calendar on, signed in as themselves (a teammate by signed sign-in only, never
local login). Demo people never see it. It is off until set:

```bash
MEETING_BRIEF=principal   # the API's environment: `principal` alone, or `all` for teammates with Act as me too
```

The list is read in the background after Home loads, at most every 15
minutes per person, and held in memory without attendees; neither it nor the
meeting's page calls ERPNext, and the scheduler never reads it. Its links are
keyed with a random key the API makes once and keeps in its own database, so
they stay the same across restarts and mean nothing on another install. Once a day per
person a `meeting_brief_offered` audit row records how many were listed, and
nothing else. Unset it and restart the API to stop it: the block leaves Home
and the meeting pages answer 404.

On a meeting's page the person picks the customer or supplier (typing part
of its name searches ERPNext as them) and presses **Prepare**: one
`party_brief` call to oe_connector as their own ERPNext user makes a
one-page brief, saved as a new conversation of theirs, private to them and
counted as having read ERPNext. It never sends ERPNext the meeting's title or
who is coming, only the party, its type and, when chosen, the company.
Above the brief, one model call (`DEFAULT_MODEL`, no tools, at most 300
tokens out) writes three or four sentences on what is open and what changed.
It is given the ERP's answer, the meeting's day and time, whether the
party is a customer or a supplier and, when the answer has a credit section,
who decides on credit (the names and roles People holds for it, or "your
credit controller"), never the meeting's title, place or who is coming. What
it writes passes the same content check as the ERP's answer before it is
kept. It runs under the cost caps and counts in `GET /audit/usage?erpnext=1`
under the `meeting_brief` kind: about $0.01 a brief at Sonnet 5.5's prices
(about 4,000 tokens in, at most 300 out). The answer check's code holds its
figures to the ERP's answer and takes out any it can't place. If the call
fails, runs out of time or hits a cost cap, or the check can't hold it
(`ERPNEXT_ANSWER_CHECK=off` included), the brief is saved without it: the
one-pager stands alone. Before
a brief is saved, the ERP's answer goes through the same content check as
every other ERP read; if it is flagged or can't be checked, no brief is made.
Each brief writes a `meeting_brief_prepared` audit row (the tool and the party
type only, private to the person) and a `meeting_briefs` row kept two days. A
person can press Prepare 10 times a day, one at a time (a press the ERP
answered counts even when it made no brief), and search 30 times an hour,
from a meeting's page they opened that day. Nothing runs unattended, and
neither route is on the host list. These caps, the one-press-at-a-time
lock and the record of which meeting pages a person opened are kept in the
API process: with more than one worker each keeps its own, so the caps
multiply and a search can miss the page opened on another worker. Run one
API worker, or move them to shared storage first.

The two tools, `party_brief` and `find_parties`, are oe_connector's
(`oe_connector_party_brief: 1` in its site config) and are pinned in
`orchestrator/erpnext_tool_pin.py` (from `bench oe-connector-tool-digests`).
With either tool unpinned, Prepare answers that the ERP doesn't share briefs
here and calls nothing; with them off on the site, the ERP refuses and
Prepare gives the same answer.

**ERPNext alerts (phase 3).** oe_connector can raise alerts on the
principal's board: a receivable overdue past a threshold, stock below its
reorder level on a best-selling item (both checked daily, as the service
user), and a purchase invoice far above the supplier's usual size (on
submit). It signs them with the panel's site key (above) and posts them to
`POST /webhook/erpnext/events`, so set those up first, then turn the rules on
in the bench:

```bash
bench --site <site> set-config -p oe_connector_alerts '{"enabled": 1, "overdue_days": 60, "overdue_min_amount": 1000, "top_items": 20, "large_invoice_factor": 3}'
```

Every ERPNext alert is private to the principal, because the checks see the
service user's view; each goes through the usual triage, and a rule keeps
one open alert per document. OpenExecutive takes 20 ERPNext events a minute
(the alert pipeline's budget is shared with mail and chat); oe_connector
keeps to that pace and retries the rest on its next run.

Two more rules use ERPNext's own report logic: a budget line whose actual
this fiscal year is above its budget (daily, by the Budget Variance Report),
and last week's gross margin well below the weeks before it (weekly, by Gross
Profit). Each stays off until its own key is set in `oe_connector_alerts`
(`budget_variance`, `weekly_margin`; the options are in oe_connector's
`alerts.py`). OpenExecutive accepts both kinds from this release on.

**Alerts to the people who own the work.** An alert can also go to the
people whose work it is: a credit hold to the order's owner and the credit
authority, an overdue invoice to the credit controller, low stock to the
Stock Manager, and so on. oe_connector checks, as each of them, which of the
alert's records they may read, and sends each group with the same records
an alert of its own, holding only those records; where someone's access is
narrowed, its totals read "a total that includes records you can't see".
Each reader sees their group's copy on their own Home, under Needs you, and
gets a message in their own private chat. Dismissing or snoozing it changes
only their own copy. The principal still sees every alert, as one card per
situation, and a reader's copy never reaches the principal, a team room or
anyone's brief.

A kind names readers only when both sides list it: `oe_connector_alert_readers`
on the site, and `ERPNEXT_NAMED_KINDS` here (comma-separated, default
`credit_hold`; `none` names no one). Turn on one kind at a time, by
setting both together, and check that each reader sees
only their records.

The same list holds the stalled-approvals watch job: with
`stalled-approvals` in `ERPNEXT_NAMED_KINDS` (and the job's
`oe_connector_alert_readers` entry, `"approvers"`, on the site), each
approval's own people get a notice of their own besides the principal's:
those who may cover for someone away or a slow approval, the people it waits
on, and whoever asked. Each sees only their own rows, can dismiss a row through the API (Home has no button for it),
and gets the notice's title alone in their own chat, outside their quiet
hours. Until it is listed, the principal alone hears of stalled approvals;
taking it off the list closes the readers' notices at the job's next run.

**ERPNext drafts (phase 4).** The owner can ask the Executive to prepare a
ToDo (a follow-up assigned to someone) or a Material Request (a restock) in
ERPNext, and, once listed (below), a Quotation for a customer or a Purchase
Order to a supplier. The Executive checks the draft with ERPNext and leaves a card on
Today and in the chat showing exactly what will be written; only when the
owner taps Approve is it created, unsubmitted, as their own ERPNext user, to
review and submit in ERPNext. Nothing is ever submitted, cancelled or deleted
from OpenExecutive, and nothing is drafted in a run nobody is watching. It
needs per-person access (above) and signed sign-ins
(`CALLER_ASSERTION_PUBLIC_KEYS`, or local login), and both sides turn it on:

```bash
ERPNEXT_DRAFTS_ENABLED=true   # the API's environment
# Which DocTypes (default: ToDo,Material Request); list the same on the site.
ERPNEXT_DRAFT_DOCTYPES=ToDo,Material Request
# The draft tool is an extension, as the metrics' are (above).
OPENEXECUTIVE_EXTENSIONS=openexecutive.integrations.erpnext_extension
```

```bash
bench --site <site> set-config -p oe_connector_draft_doctypes '["ToDo", "Material Request"]'
bench --site <site> set-config -p oe_connector_draft_max_value '{"Material Request": 5000}'
bench --site <site> set-config -p oe_connector_draft_daily_limit 20
```

The value cap is in company currency (quantity times the item's valuation
rate, else its last purchase rate); with a cap set, an item with neither is
refused.

Quotation and Purchase Order (phase 4b) face a customer or commit money once
submitted, so turn them on after running ToDo and Material Request for a
while, by listing them on both sides:

```bash
ERPNEXT_DRAFT_DOCTYPES=ToDo,Material Request,Quotation,Purchase Order
```

```bash
bench --site <site> set-config -p oe_connector_draft_doctypes '["ToDo", "Material Request", "Quotation", "Purchase Order"]'
bench --site <site> set-config -p oe_connector_draft_max_value '{"Material Request": 5000, "Quotation": 20000, "Purchase Order": 10000}'
```

Their cap is on ERPNext's own grand total, in company currency. ERPNext
prices them: the Executive gives a line's rate only when the owner states
one, and ERPNext's price list sets the rest; discounts, taxes and terms are
never taken from it. A Purchase Order can also come from a submitted
Material Request or Supplier Quotation, whose lines ERPNext's own "Create >
Purchase Order" brings over. The card shows each line's rate and amount and
the grand total as ERPNext worked them out. Approving makes only the draft,
and OpenExecutive sends nothing to the customer or supplier. ERPNext's own
Notifications and hooks on a new Quotation or Purchase Order still run when
the draft is inserted, so check that none of yours emails the customer or
supplier on "New" before listing these DocTypes. Leaving a DocType off
`ERPNEXT_DRAFT_DOCTYPES` later also stops its cards already waiting from being
approved. Each draft is tagged "OpenExecutive", commented with who asked and
approved, and logged in ERPNext's "OE Draft" list; OpenExecutive's audit log
has a row for each card proposed, created, failed or dismissed.

A Dunning (a payment reminder for one overdue Sales Invoice) is made through
ERPNext's own "Create > Dunning", with the Dunning Type's fee, interest and
letter (the company's default type unless one is named). List it on both
sides to turn it on:

```bash
ERPNEXT_DRAFT_DOCTYPES=ToDo,Material Request,Dunning
```

```bash
bench --site <site> set-config -p oe_connector_draft_doctypes '["ToDo", "Material Request", "Dunning"]'
bench --site <site> set-config -p oe_connector_draft_max_value '{"Material Request": 5000, "Dunning": 500}'
```

Its cap is on what the letter adds, the fee and interest, in company
currency. The card shows each overdue installment, the charges and the
letter's text as ERPNext renders it, and keeps the letter date its check
used, so approving it on a later day makes the same letter. A payment, an
edited letter template or an installment falling due since the card closes
it, and asking again shows the letter as it is now. Submitting a Dunning
sends nothing: the letter reaches the customer only when someone prints or
emails it.

A customer's dispute, and a credit note or a return against it, are three
more kinds, each off until listed on both sides. Their oe_connector tools
(`draft_dispute`, `draft_credit_note`, `draft_return_delivery`) are pinned
with this release; with a tool unpinned, listing its kind changes nothing.

- **OE Dispute** records what a customer disputes on one submitted invoice:
  its rows, a reason from a fixed list and a short plain note: the person's
  account of what the customer says. Anyone who may read the invoice in
  ERPNext reads the dispute, note included. It
  decides nothing about who is right; while it is open, ERPNext refuses a
  Dunning for that invoice, the collections job leaves it out of the morning's
  chase (the customer's row names it with how long it has been open), a
  reminder card for it closes when approved, and the reminder cards already
  waiting for it say so. The card shows the records behind the invoice as
  ERPNext reads them for the person: what was delivered and invoiced, the
  prices and any inspection.
- **Sales Invoice** is only ever a credit note against an invoice with an
  open dispute, for the rows it names. It settles against that invoice and
  the delivery stays billed; the card shows its lines, taxes and totals and
  says so.
- **Delivery Note** is only ever a return of goods behind an open dispute;
  the card names the warehouse they come back into.

```bash
ERPNEXT_DRAFT_DOCTYPES=ToDo,Material Request,Dunning,OE Dispute,Sales Invoice,Delivery Note
```

```bash
bench --site <site> set-config -p oe_connector_disputes 1
bench --site <site> set-config -p oe_connector_draft_doctypes '["ToDo", "Material Request", "Dunning", "OE Dispute", "Sales Invoice", "Delivery Note"]'
bench --site <site> set-config -p oe_connector_draft_max_value '{"Sales Invoice": 2000, "Delivery Note": 2000}'
```

Set the caps first: they are on the credit's or the return's size, and
ERPNext's own approval limits don't apply to a credit note. A person submits
a credit note or a return in ERPNext. A demo account is refused all three,
and a teammate approves a card of these kinds only signed in as themselves
(signed sign-ins on). The nightly demo reset closes the demo company's
waiting cards of the three kinds. To stop: take them off
`ERPNEXT_DRAFT_DOCTYPES`, which stops their waiting cards too; with
`oe_connector_disputes` off on the site, collections chase disputed invoices
again and the records stay.

Two more kinds of card change what is already in ERPNext, each off until
listed on both sides. An update changes listed fields of an unsubmitted
Purchase Invoice the person owns or was assigned (an open ToDo they were
given counts, so it gives nothing beyond their own write permission): the
supplier's invoice number and date, the dates, remarks, cost center,
project and hold, the supplier only while empty, and each line's qty, rate,
UOM, expense account, cost center, project and description; never its
company, currency, taxes or links. A comment adds the person's words, as
plain text, to a listed document.

```bash
ERPNEXT_DRAFT_UPDATE_DOCTYPES=Purchase Invoice
ERPNEXT_DRAFT_COMMENT_DOCTYPES=Purchase Invoice,Sales Invoice
```

```bash
bench --site <site> set-config -p oe_connector_update_doctypes '["Purchase Invoice"]'
bench --site <site> set-config -p oe_connector_comment_doctypes '["Purchase Invoice", "Sales Invoice"]'
bench --site <site> set-config -p oe_connector_draft_max_value '{"Purchase Invoice": 20000}'
```

Set the Purchase Invoice cap before listing updates: a rate or qty can
change, and the cap is on the grand total after the change. The card shows
every field, line and total before and after, as ERPNext reads it, or the
comment's whole text; a document changed since the card refuses, and the
card closes. Nothing is ever submitted, and the workflow never moves.

Teammates (phase 4b) can have drafts prepared too, each for themselves, once
the API's environment says so:

```bash
ERPNEXT_DRAFTS_TEAMMATES=true
```

A teammate is offered drafts where ERPNext already answers them as their own
user: verified, in a conversation nobody else reads (the web chat with
signed sign-ins, or their own Slack, Discord or Telegram DM). The card is
theirs alone, on their Today; only they can approve it, signed in, and the
draft is made as their ERPNext user, so their own ERPNext roles decide what
they can create. oe_connector's daily limit counts per person. Turned off
again, teammates' waiting cards can no longer be approved.

ERPNext alerts can suggest a draft (phase 4b; oe_connector from #11). A
low-stock alert carries the restock ERPNext's own reorder would raise, and an
overdue-invoice alert the invoice to follow up. On Today such an alert shows
**Prepare restock** or **Prepare follow-up** to the owner. Nothing is
checked or written when the alert arrives. The tap, signed in, has ERPNext
check the draft as the owner and leaves the usual card to approve. The
follow-up ToDo is worded from the invoice's figures and assigned to the
owner. The DocType must be listed in `ERPNEXT_DRAFT_DOCTYPES` (both are by
default); nothing else needs setting.

A credit-hold alert (a draft Sales Order over its customer's credit limit)
can suggest raising that customer's credit limit at its company, so the
order fits, only for a customer that is a company (ERPNext's customer type
Company): for an individual or a partnership the alert suggests nothing,
and ERPNext refuses a raise. Off by default: it is the one card whose
approval changes ERPNext at once, and the order itself is never submitted
(its owner submits it in ERPNext). To turn it on:

```bash
ERPNEXT_DRAFTS_ENABLED=true
ERPNEXT_CREDIT_RAISE=true
# Set as the site's oe_connector_draft_sod: "agent" there means "agent" here.
ERPNEXT_DRAFT_SOD=off
```

and on the site list Customer in `oe_connector_update_doctypes` and set
`oe_connector_credit_raise_max` (the most one raise may add, in company
currency; unset refuses every raise). **Prepare the raise** shows to the
owner and to the people the alert names (each needs
`ERPNEXT_DRAFTS_TEAMMATES` and signed sign-ins). ERPNext checks the raise as
whoever taps; someone it won't let prepare one gets no card, and is told who
can (the people given customer credit authority in People, else "your credit
controller"). The card is approved by whoever tapped when they have customer
credit authority in People and separation of duties is off, otherwise by the
owner; with it on and the owner tapping, no card is left. Approval needs the
credit authority role in ERPNext as well, within the site's cap. Keep
`ERPNEXT_DRAFT_SOD` the same as the site's `oe_connector_draft_sod`: on there
and off here, ERPNext refuses the approval and the card closes; on here and
off there, only the owner approves raises. Demo people never approve one.

**Party links** (`ERPNEXT_PARTY_LINKS`, off by default; `principal`, or `all`
for every team member with Act as me) label a person's own correspondents
with the ERPNext customer or supplier whose web domain they write from, from
that person's own list read as them (oe_connector's `party_domains`, its
site's `oe_connector_party_domains: 1`). It needs per-person access (above)
and does nothing while `party_domains` isn't pinned. The list is kept for at
most 7 days and read again at most once a day, when they open Home; the
company's own domains, teammates' and free-mail ones never match. Turning
it off stops every read and label; the links stay unused, and a person can
still delete theirs.

**Promises from customers and suppliers.** A person can record what a
customer promised to pay on a Sales Invoice, or what a supplier promised to
deliver on a Purchase Order, and have it checked against that document. The
promise is theirs alone: nobody else lists, checks or closes it, the
principal included. Recording reads the document in ERPNext as that person,
and keeps it only when it is submitted, belongs to the party, still has
something to pay or receive, and the date is from 30 days ago to 60 days
ahead. Checks also read as that person, only on their own request (at most
three reads a request, each promise at most once a minute), and close a
promise as kept, kept late, credited, canceled or gone. One still unkept a
working day after its date shows as missed. Nothing is ever written to
ERPNext, and no message is sent. Off by default:

```bash
ERPNEXT_PROMISES=principal       # or "all" for verified teammates too
ERPNEXT_PROMISE_GRACE_DAYS=1     # working days before an unkept one is missed
```

It needs per-person access (`ERPNEXT_CALLER_PRIVATE_KEY`) and a request the
API can verify as the person (signed sign-ins, or local login for the
principal); a teammate always needs signed sign-ins. Demo people never get
one, and a promise shows only while its owner keeps the People email it was
recorded under. At most 20 record attempts a day count per person. Unset again, nothing is
recorded or checked, and people can still list and forget their own. An
open promise ends 30 days after its date, a quote is dropped 30 days after
its promise closes, and a closed promise is deleted after 12 months. The
nightly demo reset closes the demo company's open promises.

In chat, someone can say what a customer or supplier promised, and a card
under the reply shows what would be kept; nothing is recorded until they tap
Record. Their own reminder (Dunning) and late-delivery cards, and the
principal's overdue-invoice alerts, offer **Record a promise**, show
**Customer promised** or **Supplier promised** once one is recorded, and offer **Prepare follow-up** (a ToDo draft
card) once it is missed. The chat tools come with the ERPNext extension, so
`OPENEXECUTIVE_EXTENSIONS` must list `openexecutive.integrations.erpnext_extension`;
Prepare follow-up needs ERPNext drafts on (`ERPNEXT_DRAFTS_ENABLED`, with ToDo
listed), and for teammates `ERPNEXT_DRAFTS_TEAMMATES`.

A promise can also come from the person's own mail, again only as a card
they tap, never recorded on its own:

```bash
ERPNEXT_PROMISES_MAIL=turn       # or "scan" to have the inbox watcher look too
```

Under `turn`, when someone's chat reads an email (Act as me) in which a
customer promises to pay or a supplier to deliver, a card can be proposed
from it. The email is read again from their mailbox, and a card is left only
when its sender isn't them, their mail service authenticated the sender, the
sender's web domain links to one of their customers or suppliers
(party links, above), a customer promises to pay or a
supplier to deliver, the quoted words are the sender's own (not earlier mail
quoted below or a signature), the email or the person's own words name the
invoice or order, and the safety check finds nothing in them trying to steer
an assistant. Otherwise, when neither names an invoice or order, it leaves
no card. A card shows an amount only when the sentence it quotes from the
email states that figure; otherwise it shows **Everything outstanding**, and
recording it keeps the invoice's whole outstanding (the person taps
**Dismiss** if only part was promised). Never on the ERP's panel, in the desk's
Conversations or another AI app's turn. Under `scan`, the inbox watcher also
looks at each email it handles for someone whose **Draft replies to my
inbox** is on: from an authenticated, linked sender, an email that mentions
paying, transferring, shipping or delivering with a date gets one small
model call with no tools and no memory (the classifier's model,
`DELEGATION_CLASSIFIER_MODEL`), and code keeps what it finds only on the
same checks. At most 5 cards from mail a day per person, 10 waiting, and one
per email. A card the watcher leaves is listed on the Promises page under
**Waiting for you**, not on Home. The audit and the process log keep counts
and codes only, never
the email's words, an address or a party's name.

Home lists each person's own missed promises, and those past their date and
not checked since, and counts them in its Needs you; the rest are counted.
**Work → Promises** (`/promises`) lists their open promises and those closed
in the last 12 months, and records, checks, closes, reopens and forgets them;
it shows in the navigation only for someone the switch covers. Opening Home
with a promise past its date, or the Promises page, checks it against
ERPNext as that person (at most three reads each time). `GET /today` and
`GET /badges` read only the app's own rows; the check is a separate call Home
makes when it shows a promise past its date (at most three reads).

With [change notices](#change-notices-from-erpnext-optional) on as well, a
payment, credit note, receipt or a change to the invoice or order flags the
promises it may have moved. Opening the Promises page checks up to three
of its owner's promises: the flagged ones first, then those past their date
and not checked in six hours. The web app's Home runs the same check when it
shows a promise past its date (the ERP's Home doesn't), and **Check now**
checks the one promise it's pressed on. So a paid invoice closes as kept on
the next of these rather than once its date has passed. A flag is all a
notice does: nothing reads ERPNext, calls a model or sends a message until
the owner checks, and the check still reads as them. Without notices, a
promise is checked on **Check now**, and once its date has passed. At most
100 promises close by a check in an hour across the install; past that the
rest stay open and flagged for a later check.

After restoring ERPNext from an older backup, its change notices number
from where that backup left off, so a promise flagged since then stays
unflagged by new notices until the numbers pass the old ones. After such a
restore, clear both numbers in the `erpnext_promises` table of the app's
database:

```bash
docker compose exec api sqlite3 /data/episodic_memory.db "UPDATE erpnext_promises SET flag_seq = 0, checked_seq = 0"
```

Checks from the Promises page and **Check now** work either way.

**Documents linked to ERP records.** A company document uploaded on the
Knowledge page can be linked (tagged) to one ERP record: a customer,
supplier, sales or purchase order, delivery note, purchase receipt,
invoice, journal entry,
asset, project or contract. A linked document leaves the company's general
search: no chat or panel turn, specialist, Knowledge page search or
scheduled run finds it. It is listed, opened, deleted and uploaded over only
for people who may read that record in ERPNext, checked as them
(`list_records` as their own ERPNext user, so their read permission and user
permissions decide; cached 10 minutes), and found in their own private
conversation by `documents_about`, never on the panel, a desk page's
conversation, a demo person's or an email turn. Only the person who uploaded
a document, or the principal, links it or removes its link, verified as
themselves: the principal as for Home, a teammate only by their own signed
sign-in. Off by default:

```bash
ERPNEXT_RECORD_TAGS=true
```

It needs per-person access (`ERPNEXT_CALLER_PRIVATE_KEY`); teammates need
signed sign-ins. The links live in the `document_records` table of the app's
database, so a client slot carries them, and the nightly demo reset clears
the links of the documents it loads. Nothing is written to ERPNext. Each
link and unlink writes one audit row, the person's own, with the file's name
and the record's kind, never the record's name; a check ERPNext's gateway
refuses writes only its `integration_outbound_blocked` row.

*Going live:* deploy with it unset, add the use of linked documents to the
record of processing, then set it and restart the API, ideally at a quiet
hour. Check: as the principal, link a document on the Knowledge page; it
leaves the Knowledge page's **Query test** results and the chat's answers,
it is listed for someone who can see the record in the desk and not for
someone who can't, and it is back in everyone's search once its link is
removed.

*Turning it off:* unset it and restart. Nothing is linked or looked up any
more, and linked documents stay hidden from every search and list (off fails
closed) until it is on again, or until the principal removes their links
with **Remove their links** on the Knowledge page (`POST
/documents/records/release`), which works while it is off.

`ERPNEXT_DRAFT_SOD=all` (with `ERPNEXT_ROLE_READS`, and the site's
`oe_connector_draft_sod` set to all) sends each person's own draft card, a
ToDo aside, to someone else ERPNext's rules let decide it, checked again as
them; the asker is told only whom it waits for. It does nothing unless who
decides is read from ERPNext (`ERPNEXT_ROLE_READS`, with `may_decide` pinned). At most 3 such cards wait for one
asker and 4 for one approver. A full approver stops the route instead of
passing it to the next person, so two people's waiting cards can hold up
every draft whose first approver is that person until they approve or
dismiss them, or the cards close after 3 days: tell approvers to dismiss
cards they won't act on.

**Suppliers' agents over A2A.** A supplier's own AI agent can ask, over A2A
(Agent2Agent, JSON-RPC `message/send`), about that supplier's own submitted
purchase orders and invoices: status, dates, quantities and amounts. A narrow
agent answers with no one approving the reply. It is offered only
oe_connector's three supplier tools, and has no memory, specialists,
knowledge base, mail or other tools. Every exchange is in the audit log.
It needs per-person access (above). For each supplier, make a key pair:

```bash
uv run --with cryptography python scripts/make-caller-keys.py --erpnext-a2a-supplier "Northwind Cables Ltd"
```

The name must be the Supplier's name in ERPNext. The script prints the
private key, which goes to the supplier privately, and one entry for
`ERPNEXT_A2A_SUPPLIERS` on the API. A supplier can also make its own pair and
send you only the public key. Merge the entries into one JSON object, set the
public HTTPS URL suppliers reach the endpoint at, and restart the API:

```bash
ERPNEXT_A2A_SUPPLIERS='{"nw1": {"supplier": "Northwind Cables Ltd", "key": "<public key>"}}'
ERPNEXT_A2A_URL=https://<api-host>/a2a/suppliers
```

Every request is signed for that URL, so one a supplier sent another of its
customers can't be replayed here. A2A stays off until it is set (plain HTTP
only to this machine).

Then list the same Suppliers in the bench, which answers no supplier it
doesn't list:

```bash
bench --site <site> set-config -p oe_connector_a2a_suppliers '["Northwind Cables Ltd"]'
```

- Give the supplier the agent card's URL,
  `https://<api-host>/.well-known/agent-card.json`. It names two skills,
  orders and invoices, and the endpoint, `POST /a2a/suppliers`. Both are
  exempt from `BACKEND_SHARED_SECRET`, and the card is 404 until A2A is set
  up.
- Every request carries `x-oe-a2a-assertion`: the panel's format, with claims
  `{aud, body, exp, iat, jti, kid}` signed by the supplier's key: `aud` is
  `ERPNEXT_A2A_URL`, `body` the SHA-256 of the exact body, 60 seconds, each
  `jti` once. An unknown key, a bad signature or a replay gets nothing (401)
  and is audited.
- Each supplier may ask 30 times an hour, one question at a time. Each
  message is answered on its own: nothing is kept between messages, and
  there is no streaming, push notification or task. The used `jti`s, the
  rate limit and the one-at-a-time rule live in the API process, so run one
  API worker, as the image does.
- The supplier is the one registered for the key that signed, never anything
  the message says. The agent sees only that supplier's documents, and
  another supplier's order answers the same as one that doesn't exist.
- If oe_connector serves a tool whose description or schema doesn't match the
  digest this release pins (below), the agent doesn't answer until both are
  updated.
- To rotate a supplier's key, add the new key id beside the old one for the
  same supplier, then remove the old one once they use the new key. Remove
  the supplier's entry to stop answering it at once.

**Pinned tool definitions.** OpenExecutive pins a digest of each tool
definition oe_connector serves (`orchestrator/erpnext_tool_pin.py`). A tool
whose description or input schema doesn't match is never shown to the
model, any call to it is refused, and the API logs which tool and why.
Upgrade oe_connector and OpenExecutive together: a release that changes a
tool updates both. To check a site, compare `bench --site <site>
oe-connector-tool-digests` with the pin.

Once a conversation has read ERPNext, none of its replies, then or later,
is added to peer or department memory, which other people's turns read, nor
opens a follow-up loop, so one person's figures do not resurface for someone
else.

What the Executive can reach is decided in ERPNext, not here: business modules
only, never payroll, employee, bank-account or personal contact data, standard
reports only, rows capped at 500, and a company required for totals when the
user sees several. Every `erpnext__*` call is in the audit log as a
`tool_invocation` row, and its result reaches the model inside an
`<untrusted_content source="erpnext">` block, since customers and suppliers
write some of ERPNext's text. The design is in the oe_connector app's
own documentation.

### Turning a watch job on

Settings → Watch jobs shows each job's status and its last run, and lets the
owner run one once now. It has no switch and no settings: a job is turned on
in three places, all needed.

1. **OpenExecutive's env:** `ERPNEXT_WATCH_JOBS_ENABLED=true` (needs
   `ERPNEXT_CALLER_PRIVATE_KEY`). Off, no job runs, whatever its row says.
2. **The ERPNext site:** the job's entry in `oe_connector_watch_jobs`, with
   exactly the job's reads: its `listing()` where it has one (bank matching,
   bank rules, invoice capture, month-end, stock cash), else the `reads` of its
   `WatchJob` (`JOB`) in its module under `watch/jobs/`. Its `configured_by` is the email of
   the owner who sets the job up in step 3, in lowercase as on People (also
   their ERPNext user): each card from the job is signed with it, and ERPNext
   refuses a card whose signer doesn't match. It is written with
   `bench --site <site> set-config -p oe_connector_watch_jobs '<json>'`,
   then `bench --site <site> clear-cache` and a restart of web and workers.
   A missing or different entry refuses the job's reads and cards.
3. **The job's row in OpenExecutive:** `PUT /watch/jobs/{job_id}` as the
   owner, with `enabled`, `settings` and `reviewer_person_id`. It checks the
   settings against the job, checks the reviewer, records the owner as who set
   the job up, and writes a `watch_job_configured` audit row. Never write the
   `watch_jobs` table directly: that skips the checks and the audit.

Turning a job off is the same call with `"enabled": false`.

### Watch jobs with cards: cash tied up in stock

The stock-cash job (`watch/jobs/stock_cash.py`): weekly, it reads oe_connector's Stock Cover report and leaves a notice of cash tied up in stock, a transfer card where one warehouse is short of what another has spare, and a ToDo on open purchase lines still bringing stock already over cover. Each step is an operator's, one per nightly reset:

- **On the ERPNext site:**
  - `oe-connector-setup-reader` again, so "OE Reader" runs Stock Cover;
  - the job's user (`oe-connector-setup-watch --job stock-cash --company <company>`) and `oe_connector_watch_jobs["stock-cash"]` exactly as `listing()` gives it, with `"as_job_user": true` and `"configured_by"`;
  - for transfers, Stock Entry in `oe_connector_draft_doctypes` with a cap in `oe_connector_draft_max_value["Stock Entry"]` (company currency). Without a cap, ERPNext drafts no transfer.
- **On OpenExecutive:**
  - Stock Entry in `ERPNEXT_DRAFT_DOCTYPES`, for transfer cards;
  - the job on (see [Turning a watch job on](#turning-a-watch-job-on)), with its company, `cover_months` (6), `slow_days` (90), `dead_days` (365), `min_value`, `assign_to` (the buyer, else the reviewer), `skip_warehouses`, `skip_items` and its reviewer, who needs create on Stock Entry and read on Bin, Item and Warehouse.
- **Stopping it:** the job off stops the notice and cards; Stock Entry off `ERPNEXT_DRAFT_DOCTYPES` stops new transfer cards; Stock Entry off `oe_connector_draft_doctypes` stops any transfer draft.

### Watch jobs with cards: orders at risk

The orders-at-risk job (`watch/jobs/orders_at_risk.py`): each weekday at 07:45 it reads oe_connector's Orders at Risk report and leaves a notice of customer orders whose promised date the stock and supply won't meet, a ToDo card per order for the sales desk to check the date with the buyer and then tell the customer, a ToDo card per Work Order short of a late component for a planner, and on Mondays a list of customers waiting on back orders. It never gives a customer a date. Each step is an operator's, one per nightly reset:

- **On the ERPNext site:**
  - `oe-connector-setup-reader` again, so "OE Reader" reads Stock Reservation Entry and runs Orders at Risk;
  - the job's user (`oe-connector-setup-watch --job orders-at-risk --company <company>`) and `oe_connector_watch_jobs["orders-at-risk"]` with exactly the `reads` of the `JOB` in `watch/jobs/orders_at_risk.py`, with `"as_job_user": true` and `"configured_by"`;
  - ToDo in `oe_connector_draft_doctypes`, as late deliveries already needs.
- **On OpenExecutive:** the job on (see [Turning a watch job on](#turning-a-watch-job-on)), with its company, `horizon_days` (21), `assign_to` (the sales desk, else the reviewer), `assign_to_planner` (else the reviewer), `skip_customers` and its reviewer. ToDo is in `ERPNEXT_DRAFT_DOCTYPES` by default.
- **Stopping it:** the job off stops the notices and cards; `ERPNEXT_WATCH_JOBS_ENABLED` off stops every job; its entry out of `oe_connector_watch_jobs` makes ERPNext refuse its reads.

### Watch jobs with cards: bank matching

A watch job runs unattended on a schedule and leaves cards a person approves. Each one needs settings on both sides, and refuses everything until both agree.

A notice "Some of this job's reads aren't listed on ERPNext's side" means the site's `oe_connector_watch_jobs` entry for that job no longer matches what the job reads. An account may have been added in ERPNext but never listed, for example. Until an ERPNext operator updates the entry from the job's `listing(...)`, those reads are refused and shown as not read, never as clear.

**On the ERPNext site (an ERPNext operator, in `site_config.json`):**

- **`oe_connector_watch_jobs["bank-matching"]`:** the job's reads, as `watch/jobs/bank_matching.py`'s `listing(accounts)` prints them, plus:
  - `"as_job_user": true`. The job runs as its own ERP user, `oe-watch-bank-matching@<site>`, set up with `oe-connector-setup-watch`.
  - `"configured_by": "<email>"`: the person who sets the job up in OpenExecutive's Settings. Every card is signed with this person. ERPNext refuses a card naming anyone else, or a job with no configurer recorded, and OpenExecutive then closes the card (`configurer_not_recorded`).
- **`oe_connector_bank_matching`:** per company, the Bank Accounts the job may read, each company marked as carrying no payroll: `{"<Company>": {"accounts": ["<Bank Account>"], "no_payroll": true}}`.

**On OpenExecutive:**

- `ERPNEXT_CALLER_PRIVATE_KEY`, as for every ERPNext write.
- `ERPNEXT_BANK_MATCH=true`, the pin as released, and the job on (see [Turning a watch job on](#turning-a-watch-job-on)), with:
  - its company;
  - the same bank accounts;
  - `amount_cap_day` (50,000 by default, at most 1,000,000, the job's day across all approvers);
  - its reviewer.
- The configurer may not approve the job's cards. ERPNext also refuses a card to whoever imported the statement or made a voucher on it.

### Watch jobs with cards: invoice capture

The fill card for a supplier's mailed invoice. It needs everything bank matching needs on both sides (the job listing with `as_job_user` and `configured_by`, and the caller key), and:

**On the ERPNext site:**

- **`oe_connector_watch_jobs["invoice-capture"]`:** `watch/jobs/invoice_capture.py`'s `listing()`, including the per-draft read exactly as `{"tool": "read_attachment", "doctype": "Purchase Invoice", "name": "$mail_draft", "file": "$mail_file"}`, with `"as_job_user": true` and `"configured_by"`.
- **The job's ERP user,** `oe-watch-invoice-capture@<site>`, limited to **exactly one Company** by User Permission. Otherwise every mailed-draft read is refused.
- **`oe_connector_read_attachment: 1`.**
- **An Email Account** with incoming mail on, appending to Purchase Invoice from **INBOX only**.
- **On that Email Account,** set by a System Manager:
  - **`oe_dmarc_enforced`:** its receiving mail server enforces DMARC (reject or quarantine).
  - **`oe_dmarc_authserv_id`:** that server's authserv-id. Optional, but without it a `quarantine` domain gets no card. Leave it empty for a server that writes no authserv-id (Microsoft 365); then only `reject` domains get cards.
- **An Assignment Rule on Purchase Invoice** that assigns each mailed draft to the job's reviewer. Only the person the mail pull assigned a draft to approves its fill, never someone who assigned it to themselves. Otherwise the draft is filled by hand.

**On OpenExecutive:**

- `ERPNEXT_INVOICE_FILL=true`, the pin as released, and the job on (see [Turning a watch job on](#turning-a-watch-job-on)), with:
  - its company;
  - `days_back` (14);
  - `amount_cap_day`;
  - its reviewer.
- **What gets a card:** only mail whose own From was checked (`sender_checked` "dmarc-enforced", `sender_from` set) from a domain asking `reject`, or `quarantine` when the authserv-id check passed. Every other mail gets a "can't be filled from here" notice.

**Bills with no order or receipt, from the supplier's last bills** (optional, each switch off until turned on):

- **On OpenExecutive:** `ERPNEXT_INVOICE_FILL_HISTORY=true`, beside `ERPNEXT_INVOICE_FILL`. Off, the job reads no history and such bills are "a person fills these", as before; turned off later, waiting cards are refused at approval.
- **On the ERPNext site:** `oe_connector_fill_history: 1`, and the job's sixth read, the `list_records` on Purchase Invoice with `"supplier": "$party"`, in `oe_connector_watch_jobs["invoice-capture"]` exactly as `listing()` gives it, as one change. The job's user needs no new role.
- **What gets a card:** the supplier's newest 6 bills of the last 13 months, at least 3, all agree on the item, unit, expense account, cost center, currency and tax template, and none bills goods. The line is the bill's amount before tax, and the bill is under 3 times their average. **The fill never sets a tax:** the card shows the bill's tax and the template the last bills used, and a person sets it in ERPNext before submitting. The day's cap counts the bill's total, tax included. Nobody who made, changed or submitted a followed bill, or approved an earlier fill of one, approves the card.
- **Stopping it:** set either switch off. oe_connector's stop runbook names oe_connector's.

### Attachments read as evidence (optional)

A person can ask about a document attached to a record in the ERP (a proof
of delivery on a Delivery Note, say), and the Executive lists the record's
attachments and reads one's text, as that person's own ERPNext user. It is
off by default: `ERPNEXT_ATTACHMENT_READS=false` keeps
`erpnext__read_attachment` withheld from every turn, as before. The
invoice-capture job's own read of the same tool is unchanged either way.

**Where it reads:** only in a conversation private to the person asking, the
principal's included: the web chat (a teammate only under signed sign-ins),
or a Slack, Discord or Telegram DM. Never on ERPNext's panel, a host page's
turn, a shared chat, an email turn, another AI app's turn, a demo person's,
a queued or unattended run, or from a script; there the model is told to
point the person to their own conversation. Each call is signed with
`purpose: "evidence"`, which oe_connector requires.

**What holds it:** at most 5 files a turn (listings aren't counted), 15,000
characters each. The text reaches the model labelled as an outsider's,
after the content check, and only in the shape the contract sets: an answer
from the ERP in any other shape reaches it only as "The ERP's answer for
this attachment couldn't be read." At Careful and Balanced the rest of that turn
sends, writes, messages and invites nothing, and leaves no draft card or
script; the person's next message does. Hands-off on the principal's own
turn holds nothing, as for every read. Nothing of the text is kept: the
audit log keeps one row per read, the reader's own (the DocType, the record,
the file's id, each only when it has the ERP's own shape, pages and
characters, and whether the check flagged it), and the process log shows
`<private>`.

**On the ERPNext site:**

- **`oe_connector_read_attachment: 1`.**
- **`oe_connector_evidence_doctypes`:** the DocTypes people may read
  attachments from, of Delivery Note, Purchase Receipt, Sales Order and
  Purchase Order. Unset, nobody reads one. Purchase Invoice is never a
  person's; it stays the job's.
- **The caller key** (`oe_connector_caller_public_keys`), as for every
  per-person read.

**On OpenExecutive:**

- `ERPNEXT_CALLER_PRIVATE_KEY` set, and the pin as released with the
  oe_connector version that serves the tool for people. Until this install
  pins that definition, a person's read is refused ("has not pinned") and
  the job's goes on.
- `ERPNEXT_ATTACHMENT_READS=true`, then restart the API.

**Going live:** OpenExecutive's release first, with the switch off, then
oe_connector's in the same window, since they change the pin together.
Invoice capture skips its reads while the two pins differ and catches up at
its next slot. Before the switch goes on, add attachment reads to the record
of processing (what is read, why, who sees it, what is kept). Turn on
`oe_connector_evidence_doctypes` and `ERPNEXT_ATTACHMENT_READS` together.
Then check:

- attach a one-page text PDF to a Delivery Note (with Delivery Note in
  `oe_connector_evidence_doctypes`), then, as the principal in a private
  conversation, ask what is attached to that Delivery Note and what the
  document says: the reply names the file and quotes it;
- the same question on the panel reads no attachment, and a demo user gets
  none;
- neither the audit log nor the process log holds any of the document's text.

### A customer's or supplier's story (optional)

A person can ask what is going on with one customer or supplier ("What's
going on with Corlington before my call?"). Two reads answer it, each as the
person asking: the ERP's `party_activity` (that party's open orders,
deliveries, unpaid invoices, payments, reminders, quotations, projects,
issues, feedback and contracts in one company), and `my_dealings_with`, their
own mail and meetings with the party's people through their party links. It
is off by default: with `ERPNEXT_PARTY_STORY` unset, neither tool is offered
or run, and `erpnext__party_activity` stays withheld from every turn.

**Where it's answered:** only in a conversation private to the person asking, in
the web app's own Conversations (in the desk, "Open in full view"), the
principal's included. Never on the ERP's panel, the desk's own Conversations
screen (its turns are a host page's), a Slack, Discord, Telegram or Google
Chat conversation (also when one is continued in the web app), a conversation
someone else owns, a chat others read (the principal's too), a demo
account, by email, another AI app's turn, or a queued or unattended run.
Elsewhere, the model says where to ask instead. Each `party_activity` call is
signed with `purpose: "story"`, which oe_connector requires.

**What holds it:** two stories a turn (two calls of each tool). The mail half
is one search of the person's own mailbox, from or to the party's linked web
domains over the last 90 days, at most 10 threads, keeping only those whose
newest message is theirs, a teammate's or from a sender the mail service
verified on a linked domain (theirs and a teammate's only with someone on a
linked domain on that message). On Outlook each thread's newest message is
read first, counted against the turn's twenty thread reads. A linked domain
too long to search reads nothing. With Read my calendar on, their meetings
with the party's people in the last 30 days and the next 14 that they organized or
accepted, at most 10; for the principal, up to 5 of their People contacts
there. It counts as three of the turn's ten mailbox searches, marks the turn
as every mailbox read does, and opens no thread itself. Nothing new is kept,
and the process log carries counts only, never a party, an address or a
subject. The usage report counts a turn that called `party_activity` as
`party_story`.

**How it's told:** the ERP's side first, on its own, then the person's own
side; the model opens at most the three newest threads that bear on the
question, and answers in the conversation in three parts: what the ERP shows
(with its company, currency and period), what their own mail and meetings
show, with dates, and what is open now. It describes and doesn't advise, and
says nothing about credit. The answer check holds the reply's figures and
names to the ERP's answer, as on any turn that read the ERP. With the switch
and per-person access on, the cached system prompt carries one more constant paragraph saying so,
so turning it on (or off) misses the prompt cache once.

**On the ERPNext site:** `oe_connector_party_activity: 1`, and the caller key
(`oe_connector_caller_public_keys`), as for every per-person read.

**On OpenExecutive:**

- `ERPNEXT_CALLER_PRIVATE_KEY` set, and the pin as released with the
  oe_connector version that serves the tool. Until this install pins it, the
  tool is refused ("has not pinned").
- For the mail half, Act as me on for the person and `ERPNEXT_PARTY_LINKS`
  covering them. Without links, the answer says none are linked and how to
  link them.
- `ERPNEXT_PARTY_STORY=true`, then restart the API.

**Going live:** party links first, then oe_connector's release and this one
with every switch off. Before the switch goes on, add this purpose (account
questions in the person's own turn) to the party links' entry in the record
of processing. Then, as the principal in the web app's Conversations, ask what
is going on with one customer: one `party_activity` call, then one
`my_dealings_with`, in that order, in their private audit rows; the desk's
Conversations screen, the panel and a demo user's chat get neither tool.

### A person's own file of ERP rows (optional)

A person can ask for a file of their ERP data, past what one read returns
("every sales invoice line for last year, as a file"). The `erp_file` tool
exports what they may export from one DocType or report into a CSV, read
once as them through oe_connector's `export_rows`, and keeps it on their own
Documents page, under **ERP files**, to download. It is off by default: with
`ERPNEXT_FILES` unset, the tool is offered nowhere and `erpnext__export_rows`
stays withheld from every turn.

**Where it's made:** only in a conversation private to the person asking,
on their own turn: the principal (`ERPNEXT_FILES=principal`), or every
verified teammate too, each for themselves (`ERPNEXT_FILES=all`; in the web
app only with signed sign-ins). Never on the ERP's panel, the desk's own
Conversations screen, a chat app's shared space, a demo account, by email,
another AI app's turn, or a queued or unattended run, and never while the
mail lockdown holds. Each `export_rows` call is signed with `purpose:
"export"`, which oe_connector requires, and only the tool's own code makes
them: the model gets the file's label (what it holds, its rows and the time
it was read), never its rows.

**What it holds and how long:** only what the person may export in the ERP
(the ERP's own Export right, as the desk's Export button checks it), from the
fixed list of DocTypes and reports oe_connector serves, with account numbers,
email addresses and phone numbers masked cell by cell. A file stops at
50,000 rows or 20 MB and then says so. Every chunk's SHA-256 and then the whole file's is checked
before anything is kept. A file is kept 7 days from when it was read, never
longer however often it is used, then deleted by the store's hourly sweep;
it is deleted at once when its owner deletes it on Documents, when they are
archived or suspended, and when a client slot is switched. At most 10 files
and 100 MB a person, and 500 MB for the install.

**Who sees it:** only its owner, verified as themselves (`GET /erp-files`,
`GET /erp-files/{id}/download`, `DELETE /erp-files/{id}`): never the
principal for a teammate's, the local operator acting for a teammate, or a
host origin's page. Anyone else's answers 404. Audit rows are private to the
owner. The one for a file made carries its handle, the DocType or report it
came from, the column field names, its grain, row and byte counts, its
SHA-256 and its dates; the rows for a download, a deletion or a refusal carry
the handle and a code. None carries a row, a filter value or the company. The
process log carries codes and counts only.

**Using a file:** only a Python job takes one (`run_python_job` with its
`erp:` handle, the principal's own turns), and a document may list it by
reference (`draft_artifact`'s `files`). Every other file tool refuses an
`erp:` handle, so mail and Drive never take one. A job on a file:

- runs in this server's own sandbox only, never on `PYTHON_JOB_RUNNER_URL`'s
  runner, and is refused where the sandbox isn't installed, so the rows never
  leave the host;
- never runs beside a mail attachment or a file made from mail;
- gives the model at most 4,000 characters of what it printed, as the ERP's
  content (file names included: a job may have made them from a row), after
  a line in code's words naming each file's source and when it was read, and
  runs at most 3 times a turn; the turn is held as after an ERP read;
- keeps what it makes as the person's own ERP files, deleted with the file
  they came from, never as download links or files mail could attach;
- leaves a tool row with none of what it printed.

A document drafted in a conversation that ran such a job, one listing files,
or a revision of either is never emailed as a file (the person downloads it
from Documents and sends it themselves), never indexed for search and never
previewed in a listing. Nothing is kept as a Custom tool in a conversation
that ran such a job.

**At rest:** the bytes are under `/data/company/erp_files/` (one folder per
file, readable by the API's user alone). The name `erp_files` is used for
nothing else: leave that folder out of every backup by name, at any depth, so
a file never outlives its 7 days in one. A disk snapshot still holds it until
the snapshot expires; say so in the instructions for use and the record of
processing before the switch goes on.

**On the ERPNext site:** `oe_connector_export_rows: 1`, and the caller key
(`oe_connector_caller_public_keys`), as for every per-person read. The
person's ERPNext roles need the Export right on what they export.

**On OpenExecutive:**

- `ERPNEXT_CALLER_PRIVATE_KEY` set, and the pin as released with the
  oe_connector version that serves the tool. With `export_rows` unpinned, the
  tool is offered nowhere and `export_rows` is refused ("has not pinned").
- `ERPNEXT_FILES=principal` (or `all`), then restart the API.

**Going live:** oe_connector's release, then this one, with both switches
off; the record of processing and the instructions for use gain the 7 days
at rest; then the site's switch, then `ERPNEXT_FILES=principal`, then, later,
`all`. After each, as the person in the web app's Conversations, ask for one
file: the start and one call per chunk in their private audit rows, the file
on their Documents page only, gone 7 days after it was read, and none in the
night's backup.

### Approval limits from plain words (optional)

A person can state an approval limit in a sentence ("purchase orders over
$5,000 need the Accounts Manager's approval"). It becomes one ERP
Authorization Rule: from an amount up, one kind of document (sales or
purchase order, quotation, delivery note, sales or purchase invoice, purchase
receipt) can be submitted only by someone with one role. It is based on the
grand total only; discount limits stay with the ERP's own Authorization Rule
screen. It is off by default: with `ERPNEXT_APPROVAL_RULES` unset,
`propose_erpnext_rule` is neither offered nor run, and `rule_check` stays
withheld from every turn.

**How it goes:**

1. The model fills fixed fields (company, document, amount, role, optional
   currency and its own one-line "why"); it asks when the sentence doesn't
   say which document, the amount or the role, and a person's name is never
   a role.
2. OpenExecutive's code asks the ERP's `rule_check` as the person asking. It
   checks the role, the same rule already there or asked for, the company's
   daily room for proposals and the currency, and returns who approves at
   each amount before and after the rule, and how many of the last 90 days'
   documents the person may read it would have reached. Nothing is written.
3. A card is left for that person alone, in this app's chat and on Today,
   with every line in fixed words built from that check: the rule, the
   bands, the preview, what the rule can't stop (Administrator, the role's
   own submits, split documents), and that another System Manager turns it on.
   One a turn, three waiting, three days.
4. Their tap, in this app's own page or frame (never the desk's page, never
   a chat app's buttons), makes one `propose_approval_rule` call exactly as stored,
   signed as them with `purpose: "rule"` and the check's fingerprint. If
   another rule, the role or the setting moved since, the ERP proposes
   nothing and the card closes with that reason.
5. A System Manager other than the asker enables it in the desk. From then
   on the ERP checks it at every submit of that document for that company.

**Who may ask:** the principal, or a verified teammate who is a System
Manager in the ERP, in their own chat in this app or a private message.
Never in the desk's Conversations, the ERP's panel, a chat app's shared
space, by email, on a demo account, from another AI app, in a queued or
unattended run, or in a turn that read mail (a turn that read only the ERP
may still ask).

**What is kept:** the card holds the rule and the proposal's seal
(`row_hash`, `chain_index`), and a private audit row records the seal by
ids only. `openexecutive draft-seals` lists it under the proposal's own key,
`rule:<name>:propose`, so `oe-connector-verify-drafts --expect` can excuse
the desk's later rows on it. Logs and audit rows carry codes, never the
rule's values or the ERP's words. Home's "Needs you" shows the waiting
proposal to a principal who is a System Manager, saying when they asked for
it themselves (another System Manager decides).

**On the ERPNext site:** "Authorization Rule" in the company's
`oe_connector_rule_proposals` kinds (then clear the cache and restart web and
workers), the caller key (`oe_connector_caller_public_keys`), and a System
Manager other than the asker to enable it.

**On OpenExecutive:**

- `ERPNEXT_CALLER_PRIVATE_KEY` set, and the pin as released with the
  oe_connector version that serves `rule_check` and `propose_approval_rule`.
  With either unpinned, nothing reaches the ERP ("has not pinned").
- `ERPNEXT_APPROVAL_RULES=true`, then restart the API.

**Going live:** oe_connector's release and this one with the kind unlisted
and the switch off; then both on together. Ask for a
rule whose role someone may use, approve the card, enable the proposal as
another System Manager, and check `verify-drafts --expect` with a fresh
`draft-seals`.

### Change notices from ERPNext (optional)

With change notices on, a mailed supplier invoice, a submitted one, an
imported bank line or a purchase order's new dates wake the watch job that
handles it within a minute or so, instead of at its next slot. A notice only
says that a document changed. The job then makes its usual listed reads,
under its own caps: at most 12 woken runs a job a day, 10 minutes apart.

- **On OpenExecutive:** `ERPNEXT_CHANGE_NOTICES=true`, with
  `ERPNEXT_PANEL_PUBLIC_KEYS` set (the notices are signed with the panel's
  site key). Restart the API. Off, `POST /webhook/erpnext/changes` answers
  503 and the site keeps its notices until it is on.
- **On the ERPNext site:** `oe_connector_change_notices` lists the DocTypes to
  notify (oe_connector's own documentation). Turn them on one at a time:
  Purchase Invoice first, then Bank Transaction, then Purchase Order.
- **For promises** (`ERPNEXT_PROMISES` on): the site must also send Sales
  Invoice (submit, cancel, status), Payment Entry and Journal Entry (submit,
  cancel), Purchase Order (cancel, update_after_submit, status), Purchase
  Receipt (submit, cancel) and Purchase Invoice (submit). A notice only flags
  the promises it may have moved: those on the invoice or order it names, or,
  for a payment, journal, credit note or receipt, which doesn't say what it
  settles, every open promise in its company. Opening the Promises page
  checks the flagged ones first, as that person, and so does the web app's
  Home when it shows a promise past its date. Without a DocType, its promises are checked only on
  Check now and once past their date.
- **Checking it:** a woken run shows in Settings → Watch jobs as "after a
  change in ERPNext". The audit has one `integration_inbound` row (kind
  `erpnext_changes`) a batch, with counts only, and one
  `watch_job_run_notice` row for each run a notice started. Refused wakes are
  counted, by reason, on the batch's row.

Notices never start a job that is off, paused or already running, nor one
inside `ERPNEXT_WATCH_QUIET_HOURS` or with `SCHEDULER_ENABLED=false`. A wake that is refused isn't queued: the
job's next slot catches up.

### Alerts that keep up with their documents (optional)

With keep-up on, an ERPNext alert closes when its document moves: an overdue
invoice once it's paid, a credit hold once the order is submitted or back
within its limit, low stock once it's ordered. oe_connector runs the alert's
own rule again for the one document that moved, as the service user that
raised it, and posts the answer to `POST /webhook/erpnext/alert-updates`. An
alert that still applies gets a note of what changed instead, and one this
closed that applies again is reopened. A person's Reopen holds: a later
"cleared" only adds a note.

- **On OpenExecutive:** `ERPNEXT_KEEP_UP` lists the kinds, e.g.
  `overdue_receivable,credit_hold,stock_below_reorder`, with
  `ERPNEXT_PANEL_PUBLIC_KEYS` set (the answers are signed with the panel's
  site key, for their own audience). Restart the API. Empty, the route
  answers 503 and alerts end at their TTL, as before.
- **On the ERPNext site:** `keep_up` in `oe_connector_alerts` lists the same
  kinds (oe_connector's own documentation), with change notices on there. A
  kind acts only while both list it.
- **Checking it:** a closed alert shows in Home's activity with its reason
  ("Paid on Dec 2"). The audit has one `integration_inbound` row (kind
  `erpnext_alert_updates`) a batch, with counts only, and one
  `erpnext_alert_kept_up` row for each alert closed, noted, updated or
  reopened.

Cards keep up with them. A card an alert suggested (a follow-up ToDo, a
restock, a credit raise) closes with that alert, unless it is being
approved. With `dunning` also in `ERPNEXT_KEEP_UP`, an answer for an overdue
invoice flags its waiting Dunning card: when its approver next opens their
cards, the page asks ERPNext to check it again, as them, and the card closes
if nothing is outstanding any more or ERPNext now reads it differently.
Closed cards show in Done for you and, in the oversight export, as "closed:
no longer needed in ERPNext".

No text crosses: kinds, keys, states, reason codes, a day, a document name,
a sequence number and figures. Figures and the document that moved go only
on the principal's own row; its named and reader group copies close and
reopen with it, with a line that leaves them out. At most 100 alerts close an hour; past that,
closing waits and the rest close on a later answer or at their TTL.

### Inside ERPNext's desk (the single UI)

With oe_connector's single UI, ERPNext's desk shows Open Executive's pages in a
frame and its own screens (Home, Chats, Watch list) through a short list of
calls. This is the general [host app setup](#showing-open-executive-inside-another-app-oe_host_origins)
with ERPNext as the host. The design is oe_connector's
`docs/erpnext-single-ui-plan.md`, "Hosting".

**The sibling host.**

- Serve the UI at the root of its own host under ERPNext's registrable domain:
  `exec.example.com` beside `erp.example.com`. It gets its own server block (or
  its own proxy), never a location inside bench's nginx, with its own TLS,
  buffering off for `/api/backend/` (streamed chat), and a body limit of 55 MB
  (the largest upload the API takes, with room).
- Leave `erp.example.com` as bench's nginx generates it, with nothing in front
  of it. Frappe takes a request's address from the first `X-Forwarded-For`
  entry, which bench's nginx overwrites with the address it received the
  request from. A load balancer or CDN in front would make every request come
  from that one address, which then passes the "OE Reader" key's address pin
  (oe_connector's `docs/stop-runbook.md`, "What the address pin trusts").
- The internal ports (the API's, the UI server's and ERPNext's web port) are
  reachable only from the two proxies and the gateway, never from outside.

**Settings.** On the UI:

```bash
OE_HOST_ORIGINS=https://erp.example.com   # exactly ERPNext's origin, no trailing slash
AUTH_URL=https://exec.example.com         # and AUTH_TRUST_HOST unset
AUTH_OIDC_ISSUER=...                      # AUTH_OIDC_*: the provider ERPNext's
                                          # Social Login Key signs in with
```

`AUTH_URL` without `AUTH_TRUST_HOST` keeps a request's `Host` header from
steering where sign-in returns. Signing in through the same provider as ERPNext
is what makes one sign-in serve both, and one sign-out end both.

**The provider.** On Open Executive's client at the provider, set the
back-channel logout URL (`https://exec.example.com/api/auth/backchannel-logout`)
with the session required, and `https://exec.example.com/signin` as a valid
post-logout redirect. The provider must be able to reach the UI's origin for the
back-channel post. When someone signs out of ERPNext at the provider, the desk's
frame and its calls then ask for sign-in again
([auth.md, "Signing out (SSO)"](auth.md#signing-out-sso)).

**Signing in without a popup.** The desk can sign someone in to Open Executive
in one pass: the tab goes to `https://exec.example.com/signin/sso?to=<the desk
page>`, through the provider, and back. With the provider's session already
open from ERPNext's own sign-in, there is nothing to type. Nothing needs setting
for it: the provider redirect is the client's usual
`https://exec.example.com/api/auth/callback/oidc`, and `to` must be a desk page
on an origin in `OE_HOST_ORIGINS`
([auth.md, "Host origins"](auth.md#host-origins-showing-open-executive-inside-another-app)).

**What ERPNext's origin may do.** Its pages may frame Open Executive's and make
the calls on the host list (`packages/ui/src/lib/host-list.json`): reads, alert
handling, chatting and the watch list, never approving a card, sending,
settings or People. A chat turn sent from the desk is on the `host` surface,
which only reads and advises. A change made inside the frame asks first, inside
the frame, and its Yes counts only once the browser reports the question seen;
a browser that can't report it opens Open Executive's own page for it in the
same tab instead. So the desk's page can't click it unseen. Every change to the host list, the `host` surface's tools or
the CSP headers is read with `security-reviewer`
([auth.md, "Host origins"](auth.md#host-origins-showing-open-executive-inside-another-app)).

**The docked panel on the chat route (F1).** With oe_connector's
`oe_connector_panel_via_chat` on, ERPNext's docked panel asks through
`POST /chat` as a host turn, with the page beside it and, on Home, the card last
clicked. The API uses them only with `ERPNEXT_HOST_PAGE_TURNS=true`; off (the
default), it drops both with a log line and answers as a plain Chats turn. The
page and card reach the model as untrusted text, never as the person's words,
and never in a chat shared with others. Every host turn, the panel's and native
Chats' in the desk alike, counts against one limit per person: one in flight at
a time and 60 an hour (demo people only by their daily caps: their own,
`DEMO_DAILY_QUESTIONS`, and all of theirs together, `DEMO_DAILY_QUESTIONS_TOTAL`,
off by default; docs/auth.md, "Demo people"), answered `429` past it. On a
public demo, set the total cap as well as a spend limit on the model account:
the account's limit stops the principal too, while the total cap stops only
demo people and tells the principal. Stop it by setting `ERPNEXT_HOST_PAGE_TURNS=false` and restarting the
API, or with `oe_connector_panel_via_chat: 0` on the site.

**The trade accepted by design.** A panel conversation is saved as
the person's, as a native Chats one is. Any script on ERPNext's origin can read
it with the person's Open Executive session, through the host list's
`/sessions` reads, as it can read native Chats today. F1 adds no endpoint or
right, only more saved conversations (oe_connector's `docs/panel-f1-plan.md`,
"Threat model").

**Stopping it.** Remove ERPNext's origin from `OE_HOST_ORIGINS` and restart the
UI, which reads it at start. Nothing in ERPNext needs restarting. From then on:

- no page of Open Executive can be framed by the desk (CSP `frame-ancestors`);
- every write from the desk's pages gets 403, and their reads come back without
  CORS headers, so those pages can't read them.

Each app keeps working on its own: Open Executive at `exec.example.com`, ERPNext
without the Dynocortex screens. oe_connector's half of the stop is in its
own stop runbook:
`bench --site <site> set-config oe_connector_openexecutive_ui_url None` removes
every Dynocortex screen from the desk.

**After an upgrade.** Before releasing a new Open Executive version to the desk,
write the files a host checks itself against and check oe_connector against
them:

```bash
make embed-outputs EMBED_OUT=dist/embed          # embed-manifest.json, host-list.json, openapi.json
bench --site <site> oe-connector-check-ui --outputs <path to dist/embed>
```

A server running the published images takes the same three files from the API
image instead (`/opt/embed-outputs`, see [Images](#images)).

Fix what the check names first: a changed contract, a navigation entry the
desk lacks, or an endpoint a native screen reads that changed.

### What ERPNext work costs (the pilot report)

`GET /audit/usage?erpnext=1` adds `erpnext`: what each kind of ERPNext work
cost in model calls over the window (`since`, `until`), for the pilot report.
Only the owner sees it, as all of `GET /audit/usage`; anyone else gets 403. The kinds:

| Kind | One unit is |
|---|---|
| `watch_run_woken` | a watch job's run that a change in ERPNext started early (counted even with no model call) |
| `party_story` | a chat turn that called `erpnext__party_activity`: a customer's or supplier's story |
| `question` | any other chat turn that called an `erpnext__*` tool |
| `panel_question` | a turn of ERPNext's "Ask the Dynocortex" panel |
| `draft` | a turn that left an ERPNext draft card |
| `morning_brief` | one morning brief (its narrative and grounding) |
| `alert_triage` | the triage of one ERPNext alert |

Each kind gives its count, its token and cost totals, and the median and 90th
percentile of one unit's tokens and cost. A turn counts once, with every call
it made, specialists included. The figures carry no question, answer or
ERPNext data.

Anthropic's API reports no cost, so a call to it is priced from its tokens at
the model price table, a config file: by default the dated
`packages/core/openexecutive/audit/model_prices.json`, copied from Anthropic's
pricing page (`prices_as_of` in the answer). OpenRouter's own reported cost is kept as it
is. Rows written before calls recorded their cost are priced on read and
counted in `estimated_calls`; calls to a model the table doesn't price are in
`unpriced_calls`. Rows already written keep the cost they recorded.

To use other prices (a negotiated rate, or a price change before the next
release), copy that file, edit it and its `prices_as_of`, and point
`MODEL_PRICES_PATH` at it, for example `/data/company/model_prices.json` on
the volume. It is read again when it changes, so no restart is needed. A model
it leaves out is unpriced. If the file is missing or malformed, the API logs
`model prices: … can't be used` and uses the shipped table.

```bash
curl -s -H "x-api-key: $BACKEND_SHARED_SECRET" \
  "http://127.0.0.1:8000/audit/usage?erpnext=1&since=2026-11-01T00:00:00"
```

### Checking the drafts log against the cards

oe_connector seals each draft OpenExecutive makes in a hash chain, and each
approval card keeps its row's seal. To check that no newest row was removed and
the log wasn't rewritten, export the cards' seals and let oe_connector compare:

```bash
docker compose exec -T api openexecutive draft-seals > seals.json
bench --site <site> oe-connector-verify-drafts --expect seals.json
```

`draft-seals` reads the API's ledger and its private `watch_proposal` audit rows,
and prints row hashes and their places in the chain: each draft card's, and each
rule a watch job proposed (keyed `rule:<name>:propose`, the proposal's name in
ERPNext). It exits 1 when there are no seals, so a wrong or empty ledger never
passes. Listing a rule's proposal lets `--expect` excuse that rule's decision rows
made in the desk (enable, dismiss, stale, withdraw) without a seal of their own;
one after the last recorded row is not compared, so check the chain's tail too.
A proposal that timed out but was written stays flagged for good (there is no way to record its seal afterwards), so look at it once.

### Stopping ERPNext access

OpenExecutive's half of the stop runbook. ERPNext's half, its own switches
and the quarterly rehearsal are in oe_connector's own stop runbook.
Each setting below is read at start, so restart the API after changing it.

- **No new drafts:** `ERPNEXT_DRAFTS_ENABLED=false`. No card is offered, and
  a card already waiting refuses to approve (`drafts_off`). Drafts already
  made stay unsubmitted in ERPNext until someone submits or deletes them.
  Reads, the panel and alerts go on.
- **No calls into ERPNext at all:** remove the `erpnext` line from
  `/data/company/tokens`, or the `erpnext` entry from `mcp_servers.json`.
  The gateway can no longer reach ERPNext. What was already done there
  stays.
- **No Open Executive in the desk:** remove ERPNext's origin from
  `OE_HOST_ORIGINS` and restart the UI ([Inside ERPNext's desk](#inside-erpnexts-desk-the-single-ui),
  "Stopping it"). Both apps go on working on their own.
- **No alert closed by ERPNext's answers:** leave `ERPNEXT_KEEP_UP` empty. The
  route answers 503 and alerts end at their TTL.
- **No ERPNext alert to anyone but the principal:** `ERPNEXT_NAMED_KINDS=none`.
  Every reader is dropped from new alerts, and a reader group's alert is
  dropped whole, never given to the principal instead. Copies already sent
  stay on their readers' Home until they dismiss them or they expire. A
  watch job's readers' notices (stalled approvals) are hidden at once and
  closed at its next run.
- **No early runs from ERPNext's change notices:** `ERPNEXT_CHANGE_NOTICES=false`.
  The route answers 503, the site keeps its notices, and every watch job
  keeps its schedule. Promises are no longer flagged, so each is checked on
  Check now and once past its date.
- **No documents linked to ERP records:** unset `ERPNEXT_RECORD_TAGS`.
  Nothing is linked, checked or looked up, and documents already linked
  stay hidden from every search and list until it is on again or the
  principal removes their links (Knowledge page, **Remove their links**),
  which works while it is off.
- **No attachments read in conversations:** `ERPNEXT_ATTACHMENT_READS=false`.
  The tool is withheld from every turn again, as before; the invoice-capture
  job's own reads go on. On the site, unsetting
  `oe_connector_evidence_doctypes` refuses every person's read, and
  `oe_connector_read_attachment` not 1 refuses every read, the job's
  included.
- **No approval limits asked for here:** unset `ERPNEXT_APPROVAL_RULES`. The
  tool is neither offered nor run, and a waiting card refuses to approve
  (`rules_off`). Rules already enabled stay in the ERP until withdrawn there.
- **No approval limits proposed in the ERP:** take "Authorization Rule" out
  of the company's `oe_connector_rule_proposals` kinds, then clear the cache
  and restart web and workers. Checking, proposing and enabling stop for it.
- **No customer's or supplier's story:** unset `ERPNEXT_PARTY_STORY`.
  Neither `party_activity` nor `my_dealings_with` is offered or run;
  conversations answer from the ERP's other reads, as before.
- **No story from ERPNext:** unset `oe_connector_party_activity` in the site
  config. The tool refuses, and conversations answer from the six pinned
  reads, as before.
- **No new files of ERP rows:** unset `ERPNEXT_FILES`. `erp_file` is
  offered nowhere; files already made stay downloadable by their owners on
  Documents until their 7 days end.
- **No files from ERPNext:** unset `oe_connector_export_rows` in the site
  config. `export_rows` refuses; files already made stay to their 7 days.
- **No files of ERP rows at all, now:** `openexecutive erp-files --delete-all`
  from the API's container deletes every person's files at once, with one
  audit row of counts.
- **No meetings to prepare:** unset `MEETING_BRIEF`. Home's block goes and
  the meeting pages answer 404; nothing reads a calendar for them, and
  nobody can prepare a brief. Briefs already made stay in their owners'
  Conversations.
- **No meeting briefs from ERPNext:** unset `oe_connector_party_brief` in
  the site config. Both tools refuse, and Prepare says the ERP doesn't share
  briefs; the meetings list stays.
- **No unattended ERP calls:** leave `ERPNEXT_BRIEF_COMPANY` unset. The
  brief drops its ERP block and scheduled metrics send nothing, so neither
  calls ERPNext. Conversations still can.
- **Rotating a key,** without a stop: add the new key on the other side
  first, then switch, then drop the old one.
  - `ERPNEXT_CALLER_PRIVATE_KEY` (who is asking): add the new public half
    to the site's `oe_connector_caller_public_keys` beside the old one, set
    the new private key here, then remove the old public key there.
  - `ERPNEXT_PANEL_PUBLIC_KEYS` (the panel, alert events and change notices): add the new
    public half here beside the old one (it takes several), set the new
    private key in ERPNext, then remove the old public key here.

  Removing the old key first, on either side, is a stop: every call that
  key signs is refused.
- **The widest stop needs no access to OpenExecutive:** an ERPNext operator
  disables the service user `oe-connector-setup-reader` made (first name
  "OpenExecutive", role "OE Reader"). Every call from OpenExecutive then
  fails, whoever it acts for, from the next request. Use it first when it
  isn't clear what is wrong.

For the evidence, take `GET /erpnext/drafts/oversight?erpnext=1` before
cutting ERPNext off, if you can: it lists every card, who decided it and
what became of each draft in ERPNext. Once the gateway can't reach ERPNext,
`erpnext=1` answers 502, and the plain export still lists the cards and who
decided them. The audit log has every `erpnext__*` call either way.

---

## Operations

```bash
# Logs
docker compose logs -f api

# Smoke the API directly
curl -s -H "x-api-key: $BACKEND_SHARED_SECRET" https://api.example.com/health

# Same JSON, proxied through the UI (exercises the shared secret end to end)
curl -s https://exec.example.com/api/backend/health

# Inspect state on the volume — SELECT only unless you mean it
docker compose exec api sqlite3 /data/episodic_memory.db \
  "SELECT id, kind, status, run_at FROM scheduled_actions WHERE status='pending' LIMIT 10;"
```

**Rollback** is an image-tag rollback: redeploy the previous release tag
(see [Images](#images)). The volume is
not versioned with the image, so a release that migrates schema forward is not
undone by rolling the image back — check what changed under `*/store.py` before
relying on it. Additive column migrations (the common case — every column has a
default and older builds name their columns explicitly) are safe to roll back
over; a rolled-back build simply ignores the newer columns.

**Erasing a former teammate's chats and notes.** On the client's written
request, and only for someone already archived:

```bash
# 1. Dry run: lists what would go (ids, dates, counts; never what was said) and prints a code
docker compose exec api openexecutive erase-former-teammate --person-id 42
# 2. Erase exactly that list, naming the request (a reference, never its text)
docker compose exec api openexecutive erase-former-teammate --person-id 42 \
  --code <the dry run's code> --request-ref <the request's reference>
```

The person id is on their People page, or in `GET /people?include_archived=true`
as the owner.

What goes: their conversations, and with them the words of those
conversations in the audit log (not under a legal hold,
`CHAT_TURN_TEXT_DAYS=keep`). **A chat they shared goes for everyone it was
shared with.** Also what peer memory (Honcho) holds of them and of those
chats, their chat topics, their notes (pinned ones included), their "How I
write" profile, the lessons drawn from their chats and the figures worked
out in them.

The command doesn't touch their Act as me credential file. Archiving deletes
it now, but not for someone archived on an older version, so check for it, for
each address they had, and delete it if it's there, unless someone on the team
uses that address now (archiving frees it, and the file is then theirs):

```bash
docker compose exec api python -c "from openexecutive.delegation.gmail import credential_path as p; print(p('<their address>'))"
```

Then revoke the grant itself (**When someone leaves**, above). If someone on the
team uses that address now, this can end their own connection too, and they then
have to connect it again.

What stays: their messages in chats other people own, and company facts
recorded from their words, which are the company's. So do these, which the
command counts when it lists and when it erases, for the answer to the client:

- the approval cards they were the approver of, with their full text (a reply
  drafted for their mailbox, for example), whether decided or passed to the
  account owner when they were archived;
- the account owner's Home notices about those cards and about their
  workflows, which name them;
- the workflows that passed to the account owner, whose steps can hold their
  words. They are counted from the archive's audit row, so 0 can also mean
  that the row is missing;
- the workflow runs they started, with their output;
- the documents they uploaded. An upload from before uploaders were recorded
  isn't counted.

Backups taken before
still hold the data until they age out (14 days for a hosted install's
nightly backups); the command says so, for the answer to the client.

It writes a `person_data_erasure_started` audit row with the reference and
everything planned before it deletes anything, and `person_data_erased`
with the counts and peer memory's status when it's done. Then it rewrites
the database file (`VACUUM`, and empties its write-ahead log), so the
deleted words aren't readable in it. It can't be undone.

- A changed list makes the code stale: run the dry run again.
- If peer memory can't be reached, it stops before deleting anything here: run it again.
- If it stops partway, it says so: run the dry run again and erase what it lists. The started row keeps the full plan.
- If another connection (the running API) holds the file, it retries, then exits with "Not finished": the rows are gone, but deleted words may still be in the file. Run the dry run and the erase again when the API is quiet (stop it if need be); with nothing left to delete, it only rewrites the file.

**Backups.** There is no snapshot cron in this repo. `/data/episodic_memory.db`
is the irreplaceable part (Chroma rebuilds from source documents), so back it up
with `sqlite3 /data/episodic_memory.db ".backup /tmp/backup.db"` and copy it off
the host — a plain file copy of a live SQLite database can be torn.

---

## Common failure modes

| Symptom | Likely cause | Fix |
|---|---|---|
| Deploy reports success, `/health` never responds | Crash during boot, usually a missing env var | Read the API logs; look for a Pydantic `ValidationError` naming the variable |
| Container is killed and restarted repeatedly during startup | Health-check grace period too short | Raise it to ~5 minutes (see above) |
| API refuses to start: `BACKEND_SHARED_SECRET is required` | `OE_PUBLIC_DEPLOYMENT` is set with no secret | Working as intended — set the secret |
| Every UI request errors, API is healthy | UI proxy can't reach the API, or the shared secret differs between them | Check `BACKEND_BASE_URL` on the UI and that both sides carry the same `BACKEND_SHARED_SECRET` |
| Every UI request is `401` with a `caller_assertion_*` code | Signed callers are half set up | See [auth.md → Debugging](auth.md#debugging) |
| Browser console shows CORS errors | UI origin missing from `BACKEND_ALLOWED_ORIGINS` | Add the exact scheme + host |
| Scheduled actions firing twice | More than one API replica | Scale the API to exactly 1 (see the warning at the top) |
| Onboarding wizard says "no company profile" | Empty volume on first boot | Expected — complete the wizard; output lands at `/data/company/profile.yaml` |

---

## Optional: self-hosted Honcho

Per-person memory can run against hosted Honcho (set `HONCHO_API_KEY` and
`HONCHO_BASE_URL`) or a self-hosted instance. [docker/honcho/](../docker/honcho/)
carries the image and configuration for the self-hosted path.
