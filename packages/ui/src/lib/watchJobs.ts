// Settings → <product> → Watch jobs: the words the card shows, kept apart
// from the card so they can be tested (scripts/watchJobs.test.mjs). Every
// line is ours: a code from the API is looked up here, and whatever the API
// says in prose is never shown, except a saved setting's own refusal
// (`bad_settings` / `bad_reviewer`, the API's words for what was wrong with
// the form), shown as plain text.

export interface WatchRun {
  day: string;
  // "HH:MM" for a scheduled slot, "" for a once-a-day job or a run on request.
  slot: string;
  status: string;
  // The notices it left.
  cards: number;
  // The draft cards it left for approval; absent on an older backend.
  draft_cards?: number;
  // A reason code (watch/runner.py REASONS), never ERPNext's text.
  error: string;
  run_now?: boolean;
  woken?: boolean;
}

export interface WatchJob {
  id: string;
  title: string;
  enabled: boolean;
  runs_at: string;
  slots?: string[];
  weekdays?: number[];
  card_cap_day: number;
  last_run: WatchRun | null;
  // The job's settings as it runs with them, and its defaults (the keys a
  // save must carry, exactly). Absent on an older backend.
  settings?: Record<string, unknown>;
  default_settings?: Record<string, unknown>;
  reviewer_person_id?: number | null;
  configured_by_person_id?: number | null;
  // What the card says beside the reviewer (watch_jobs.REVIEWER_NOTE).
  reviewer_note?: string;
}

export interface WatchJobs {
  master_switch: boolean;
  jobs: WatchJob[];
}

// What POST /watch/jobs/{id}/run answers when it won't start the run, by code.
export const RUN_NOW_REFUSALS: Record<string, string> = {
  job_off: "Turn the job on first. Only a job that's on can run.",
  // The sentence every refusal while paused shows (scheduler/pause.py refusal).
  paused: "{product} is paused, so it isn't doing anything on its own. Only the account owner can resume it.",
  held: "Jobs are on hold until the company is set up.",
  already_running: "It's running now. Try again once it's done.",
  run_now_cap: "It has already been run on request 3 times today.",
  unknown_job: "This server doesn't know that job.",
  run_now_unavailable: "Couldn't start it. Try again in a minute.",
  not_yours: "Only the account owner can run a watch job.",
  no_principal: "Watch jobs need the account owner's entry in People, with their email.",
  caller_signing_required: "Watch jobs need signed sign-ins on this server.",
};

export const RUN_NOW_FALLBACK = "Couldn't start it. Try again in a minute.";

/** The line for a refused run, from its code alone. */
export function runNowRefusal(code: unknown, product: string): string {
  return typeof code === "string" && Object.hasOwn(RUN_NOW_REFUSALS, code)
    ? RUN_NOW_REFUSALS[code].replace("{product}", () => product)
    : RUN_NOW_FALLBACK;
}

// Why a run failed, by its reason code; any other code reads "it failed".
// ERP stands for what the install calls ERPNext (productName.erpWords).
const ERP = "{erp}";
const RUN_ERRORS: Record<string, string> = {
  erpnext_not_connected: `${ERP} isn't connected`,
  read_refused: `${ERP} refused a read`,
  read_timeout: `${ERP} didn't answer in time`,
  read_failed: "a read couldn't be made",
  run_stalled: "it stopped before it finished",
};

const RUN_NOW_PREFIX = "now@";
const NOTICE_PREFIX = "notice@";

/** When the last run happened: its day, then its slot or "on request". `erp`
 * is what the install calls ERPNext (productName.erpWords). */
function whenLine(run: WatchRun, erp: string): string {
  // The API gives a run on request as run_now with no slot; a raw
  // "now@HH:MM:SS" key, if one ever reaches here, is read the same way and
  // never shown as a schedule slot.
  const slot = String(run.slot ?? "");
  if (slot.startsWith(RUN_NOW_PREFIX)) {
    const at = slot.slice(RUN_NOW_PREFIX.length).slice(0, 5);
    return /^\d\d:\d\d$/.test(at) ? `${run.day}, run on request at ${at}` : `${run.day}, run on request`;
  }
  if (run.run_now) return `${run.day}, run on request`;
  if (run.woken || slot.startsWith(NOTICE_PREFIX)) return `${run.day}, after a change in ${erp}`;
  return slot ? `${run.day} at ${slot}` : run.day;
}

const count = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/** What a run left: its cards to approve and its notices. */
function leftLine(run: WatchRun): string {
  const drafts = typeof run.draft_cards === "number" && run.draft_cards > 0 ? run.draft_cards : 0;
  const notices = run.cards > 0 ? run.cards : 0;
  if (!drafts && !notices) return "nothing new";
  return [
    drafts ? count(drafts, "card to approve", "cards to approve") : "",
    notices ? count(notices, "notice", "notices") : "",
  ].filter(Boolean).join(", ");
}

/** The job's last run in one line, or that it hasn't run yet. `erp` is what
 * the install calls ERPNext (productName.erpWords). */
export function lastRunLine(run: WatchRun | null, erp = "ERPNext"): string {
  if (!run) return "Hasn't run yet.";
  const when = whenLine(run, erp);
  if (run.status === "running") return `Running now (started ${when}).`;
  if (run.status === "failed") {
    const why = Object.hasOwn(RUN_ERRORS, run.error) ? RUN_ERRORS[run.error].split(ERP).join(erp) : "it failed";
    return `Last run ${when}: didn't finish, ${why}.`;
  }
  if (run.status === "capped") {
    // A spend limit stopped it (the server's cost caps); it runs again once the limit resets.
    return `Last run ${when}: stopped at a spend limit.`;
  }
  if (run.status === "done") {
    return `Last run ${when}: done, ${leftLine(run)}.`;
  }
  return `Last run ${when}.`;
}

/** Whether to offer the button (the server decides either way). */
export function canRunNow(jobs: WatchJobs, job: WatchJob): boolean {
  return jobs.master_switch && job.enabled && job.last_run?.status !== "running";
}

// After a run starts, the card reads the jobs again this many ms apart, then
// stops: at most this many reads, never an open-ended interval.
export const REREAD_DELAYS_MS: readonly number[] = [3000, 6000, 12000, 24000, 45000];

/** Whether a re-read shows the asked-for run has finished (a new last run
 * that isn't running), so the re-reads can stop early. */
export function runSettled(before: WatchRun | null, after: WatchRun | null): boolean {
  if (!after || after.status === "running") return false;
  if (!before) return true;
  return after.day !== before.day || after.slot !== before.slot || after.status !== before.status
    || after.cards !== before.cards || after.run_now !== before.run_now || after.woken !== before.woken;
}

// ── Setting a job up (PUT /watch/jobs/{id}, the account owner only) ──────

/** The form's fields for one job. Company and bank accounts are typed as the
 * ERP names them; every other setting of the job is kept as it is. */
export interface WatchJobForm {
  enabled: boolean;
  company: string;
  // One per line, as typed.
  bankAccounts: string;
  reviewerId: number | null;
}

/** Whether the job has a company setting the form offers. */
export function hasCompany(job: WatchJob): boolean {
  return typeof job.default_settings?.company === "string";
}

/** Whether the job matches bank lines, so the form offers its bank accounts. */
export function hasBankAccounts(job: WatchJob): boolean {
  return Array.isArray(job.default_settings?.bank_accounts);
}

/** Whether the card can offer the form at all: an older backend sends no
 * settings, and a save must carry them exactly. */
export function canSetUp(job: WatchJob): boolean {
  return Boolean(job.settings && job.default_settings);
}

/** The form as the job stands now. */
export function formFor(job: WatchJob): WatchJobForm {
  const settings = job.settings ?? {};
  const accounts = Array.isArray(settings.bank_accounts) ? settings.bank_accounts : [];
  return {
    enabled: job.enabled,
    company: typeof settings.company === "string" ? settings.company : "",
    bankAccounts: accounts.filter((a): a is string => typeof a === "string").join("\n"),
    reviewerId: typeof job.reviewer_person_id === "number" ? job.reviewer_person_id : null,
  };
}

/** The bank accounts typed one per line: trimmed, blank lines dropped, each
 * once. */
export function bankAccountList(text: string): string[] {
  const out: string[] = [];
  for (const line of text.split(/\r?\n/)) {
    const name = line.trim();
    if (name && !out.includes(name)) out.push(name);
  }
  return out;
}

/** What PUT /watch/jobs/{id} takes: on/off, and the settings with the
 * reviewer unless the job is only being turned off. */
export interface WatchJobUpdate {
  enabled: boolean;
  settings?: Record<string, unknown>;
  reviewer_person_id?: number | null;
}

/** Whether the form turns the job off and changes nothing else. */
function onlyTurnsOff(job: WatchJob, form: WatchJobForm): boolean {
  const saved = formFor(job);
  return job.enabled && !form.enabled
    && form.company.trim() === saved.company.trim()
    && bankAccountList(form.bankAccounts).join("\n") === bankAccountList(saved.bankAccounts).join("\n")
    && form.reviewerId === saved.reviewerId;
}

/** What to send: the job's own keys, exactly, with the form's company and
 * bank accounts in place; on/off and the reviewer beside them. A job only
 * turned off is sent as that alone: the server always takes it, even while
 * watch jobs are off there or a saved setting has since gone bad. */
export function updateFor(job: WatchJob, form: WatchJobForm): WatchJobUpdate {
  if (onlyTurnsOff(job, form)) return { enabled: false };
  const settings: Record<string, unknown> = {};
  for (const key of Object.keys(job.default_settings ?? {})) {
    settings[key] = Object.hasOwn(job.settings ?? {}, key) ? job.settings![key] : job.default_settings![key];
  }
  if (hasCompany(job)) settings.company = form.company.trim();
  if (hasBankAccounts(job)) settings.bank_accounts = bankAccountList(form.bankAccounts);
  return { enabled: form.enabled, settings, reviewer_person_id: form.reviewerId };
}

/** Someone the reviewer picker offers. */
export interface ReviewerChoice {
  id: number;
  full_name: string;
  role?: string;
}

/** Who may review a job: an active teammate, never the account owner (who
 * sets up every job, so never approves its cards) nor a demo account. The
 * server holds the same rule on save. */
export function reviewerChoices(
  people: Array<{
    id: number;
    full_name: string;
    role?: string;
    kind?: string;
    is_principal?: boolean;
    archived?: boolean;
    suspended?: boolean;
    demo?: boolean;
  }>,
): ReviewerChoice[] {
  return people
    .filter((p) => (p.kind ?? "team") === "team" && !p.is_principal && !p.archived && !p.suspended && !p.demo)
    .map((p) => ({ id: p.id, full_name: p.full_name, role: p.role }))
    .sort((a, b) => a.full_name.localeCompare(b.full_name));
}

// What PUT /watch/jobs/{id} answers when it won't save, by code.
export const SAVE_REFUSALS: Record<string, string> = {
  not_yours: "Only the account owner can set up a watch job.",
  no_principal: "Watch jobs need the account owner's entry in People, with their email.",
  caller_signing_required: "Setting up a watch job needs signed sign-ins on this server.",
  unknown_job: "This server doesn't know that job.",
  // The server's own switch (ERPNEXT_WATCH_JOBS_ENABLED), not one in Settings.
  master_off: "Watch jobs are off on this server. You can turn a job off, but not change anything else.",
};

export const SAVE_FALLBACK = "Couldn't save it. Try again.";

// The codes whose message is the API's own account of what was wrong with
// the form (a reviewer it refuses, a setting out of bounds), shown as is.
const SAVE_OWN_WORDS = new Set(["bad_settings", "bad_reviewer"]);
const MAX_MESSAGE = 300;

/** The line for a refused save: our words by code, or the API's own words
 * for a setting or reviewer it refused, as plain text. */
export function saveRefusal(code: unknown, message: unknown): string {
  if (typeof code === "string" && Object.hasOwn(SAVE_REFUSALS, code)) return SAVE_REFUSALS[code];
  if (typeof code === "string" && SAVE_OWN_WORDS.has(code) && typeof message === "string" && message.trim()) {
    return message.trim().slice(0, MAX_MESSAGE);
  }
  return SAVE_FALLBACK;
}
