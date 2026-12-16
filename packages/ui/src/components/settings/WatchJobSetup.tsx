"use client";

import { useState } from "react";

import Switch from "@/components/Switch";
import Button from "@/components/ui/Button";
import { saveWatchJob } from "@/lib/api";
import {
  formFor,
  hasBankAccounts,
  hasCompany,
  saveRefusal,
  updateFor,
  type ReviewerChoice,
  type WatchJob,
  type WatchJobForm,
} from "@/lib/watchJobs";

// One watch job's setup, under its row in Settings → Watch jobs: on or off,
// its company, its bank accounts (a job that matches bank lines) and its
// reviewer, saved with PUT /watch/jobs/{id}. Only the account owner sees the
// card at all (GET /watch/jobs refuses anyone else); the server checks who
// is asking, the settings and the reviewer on every save, and its refusal is
// shown as plain text. Every other setting of the job is sent back as it is.

const FIELD =
  "w-full px-3.5 rounded-xl text-[15px] bg-surface border border-line text-fg focus:outline-none focus:border-line-strong disabled:opacity-60";

export default function WatchJobSetup({
  job,
  reviewers,
  erp,
  onSaved,
  onCancel,
}: {
  job: WatchJob;
  // Who may review a job (watchJobs.reviewerChoices); null while loading.
  reviewers: ReviewerChoice[] | null;
  // What the install calls ERPNext (productName.erpWords).
  erp: string;
  onSaved: (job: WatchJob) => void;
  onCancel: () => void;
}) {
  const [form, setForm] = useState<WatchJobForm>(() => formFor(job));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const set = (patch: Partial<WatchJobForm>) => setForm((f) => ({ ...f, ...patch }));
  const id = (name: string) => `watch-job-${job.id}-${name}`;

  // A reviewer no longer offered (archived, now a demo account) stays
  // listed as it is saved, so opening the form never changes it unasked.
  const current = form.reviewerId;
  const listed = reviewers ?? [];
  const missing = current !== null && !listed.some((r) => r.id === current);

  const save = async () => {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const answer = await saveWatchJob(job.id, updateFor(job, form));
      if ("job" in answer) onSaved(answer.job);
      else setError(saveRefusal(answer.code, answer.message));
    } catch {
      setError(saveRefusal("", ""));
    } finally {
      setBusy(false);
    }
  };

  return (
    <form
      className="mt-3 flex flex-col gap-4 rounded-xl border border-line bg-surface p-4"
      onSubmit={(e) => {
        e.preventDefault();
        void save();
      }}
    >
      <div className="flex items-center justify-between gap-4">
        <span id={id("on")} className="text-[15px] font-medium text-fg">
          {form.enabled ? "On" : "Off"}
        </span>
        <Switch checked={form.enabled} onChange={(on) => set({ enabled: on })} disabled={busy} labelledBy={id("on")} />
      </div>

      {hasCompany(job) && (
        <div>
          <label htmlFor={id("company")} className="text-sm font-medium text-fg">
            Company
          </label>
          <p id={id("company-hint")} className="mb-1.5 text-sm text-fg-muted">
            The company&apos;s name exactly as {erp} shows it in its Company list, such as &ldquo;Acme Ltd&rdquo;.
          </p>
          <input
            id={id("company")}
            value={form.company}
            disabled={busy}
            maxLength={200}
            aria-describedby={id("company-hint")}
            onChange={(e) => set({ company: e.target.value })}
            className={`${FIELD} h-11`}
          />
        </div>
      )}

      {hasBankAccounts(job) && (
        <div>
          <label htmlFor={id("accounts")} className="text-sm font-medium text-fg">
            Bank accounts to match
          </label>
          <p id={id("accounts-hint")} className="mb-1.5 text-sm text-fg-muted">
            One per line, each exactly as {erp} names it in its Bank Account list. Someone who looks after {erp} lists
            the same accounts there for matching.
          </p>
          <textarea
            id={id("accounts")}
            value={form.bankAccounts}
            disabled={busy}
            rows={3}
            aria-describedby={id("accounts-hint")}
            onChange={(e) => set({ bankAccounts: e.target.value })}
            className={`${FIELD} py-2.5`}
          />
        </div>
      )}

      <div>
        <label htmlFor={id("reviewer")} className="text-sm font-medium text-fg">
          Reviewer
        </label>
        {job.reviewer_note && (
          <p id={id("reviewer-hint")} className="mb-1.5 text-sm text-fg-muted">
            {job.reviewer_note}
          </p>
        )}
        <select
          id={id("reviewer")}
          value={current === null ? "" : String(current)}
          disabled={busy || reviewers === null}
          aria-describedby={job.reviewer_note ? id("reviewer-hint") : undefined}
          onChange={(e) => set({ reviewerId: e.target.value ? Number(e.target.value) : null })}
          className={`${FIELD} h-11`}
        >
          <option value="">{reviewers === null ? "Loading…" : "No reviewer: you get the notices only"}</option>
          {missing && <option value={String(current)}>The reviewer saved now</option>}
          {listed.map((r) => (
            <option key={r.id} value={String(r.id)}>
              {r.role ? `${r.full_name} · ${r.role}` : r.full_name}
            </option>
          ))}
        </select>
      </div>

      {error && (
        <p role="alert" className="text-sm text-red-500">
          {error}
        </p>
      )}
      <div className="flex flex-wrap gap-2">
        <Button type="submit" variant="primary" disabled={busy}>
          {busy ? "Saving…" : "Save"}
        </Button>
        <Button type="button" variant="secondary" disabled={busy} onClick={onCancel}>
          Cancel
        </Button>
      </div>
    </form>
  );
}
