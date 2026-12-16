"use client";

import { useState } from "react";

import { DecidedHead, Proposal, useDecided } from "@/components/cards/Decided";
import Button from "@/components/ui/Button";
import { approveDecision, rejectDecision, type DecisionInstance } from "@/lib/api";
import type { Decided } from "@/lib/cardDecided";

// A tool server the principal asked to connect in a chat (load_mcp_server,
// orchestrator/runtime_servers.py): nothing connects to it until they approve
// here, on this app's own page. Approving connects the address shown and lets
// those of the named tools the server lists run, only in that conversation.
// Once approved, each tool's description is the server's own text, shown as
// such and never as the app's words.

interface ServerTool {
  name: string;
  bare: string;
  description: string;
}

interface ServerToolsPayload {
  server?: string;
  url?: string;
  read_tools?: string[];
  tools?: ServerTool[];
  missing?: string[];
}

// Codes the approve route answers when the card closed without connecting.
const CLOSED_FAILED = new Set(["not_public", "not_connected", "none_listed"]);

function payloadOf(raw: string | null | undefined): ServerToolsPayload {
  try {
    const parsed: unknown = JSON.parse(raw || "{}");
    return parsed && typeof parsed === "object" ? (parsed as ServerToolsPayload) : {};
  } catch {
    return {};
  }
}

// The route's own words for a refusal ({"detail": {"code": …, "message": …}}), else a plain line.
function refusalOf(err: unknown): { code: string; message: string } {
  const text = err instanceof Error ? err.message : "";
  const at = text.indexOf("{");
  if (at >= 0) {
    try {
      const detail = (JSON.parse(text.slice(at)) as { detail?: { code?: unknown; message?: unknown } }).detail;
      if (detail && typeof detail.message === "string") {
        return { code: typeof detail.code === "string" ? detail.code : "", message: detail.message };
      }
    } catch {
      // not JSON: fall through
    }
  }
  return { code: "", message: "Couldn't approve this card. Try again." };
}

export function ServerToolsCard({
  instance,
  onDecided,
}: {
  instance: DecisionInstance;
  onDecided?: (decided: Decided) => void;
}) {
  const payload = payloadOf(instance.proposed_payload_json);
  const asked = Array.isArray(payload.read_tools) ? payload.read_tools.filter((t) => typeof t === "string") : [];
  const [busy, setBusy] = useState(false);
  const [decided, setDecided] = useState<Decided | null>(null);
  const [result, setResult] = useState<ServerToolsPayload | null>(null);
  const [error, setError] = useState<string | null>(null);
  useDecided(decided, onDecided, () => undefined);
  const tools = Array.isArray(result?.tools) ? result.tools : [];
  const missing = Array.isArray(result?.missing) ? result.missing : [];

  if (!payload.server || asked.length === 0) {
    return <p className="text-sm text-fg-muted">This card isn&rsquo;t here: it may be someone else&rsquo;s, or gone.</p>;
  }

  const approve = async () => {
    setBusy(true);
    setError(null);
    try {
      const done = await approveDecision(instance.id);
      setResult(payloadOf(done.final_payload_json));
      setDecided("approved");
    } catch (err) {
      const refusal = refusalOf(err);
      setError(refusal.message);
      if (CLOSED_FAILED.has(refusal.code)) setDecided("failed");
    } finally {
      setBusy(false);
    }
  };
  const dismiss = async () => {
    setBusy(true);
    try {
      await rejectDecision(instance.id);
      setDecided("declined");
    } catch {
      setError("Couldn't dismiss this card. Try again.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <article className="rounded-2xl border border-accent/60 bg-surface-elevated p-4 sm:p-5 ring-1 ring-accent/25 shadow-sm">
      {decided && (
        <DecidedHead
          decided={decided}
          line={
            decided === "approved"
              ? "These tools can now be used in that conversation."
              : decided === "failed"
                ? error
                : "Nothing of it will run."
          }
        />
      )}
      {decided === "approved" && tools.length > 0 && (
        <>
          <ul className="mb-3 space-y-2">
            {tools.map((tool) => (
              <li key={tool.name} className="rounded-xl border border-line bg-surface px-3 py-2">
                <div className="font-mono text-sm text-fg break-all">{tool.bare}</div>
                {tool.description && (
                  <div className="mt-1 text-sm text-fg-muted break-words whitespace-pre-line">
                    In the server&rsquo;s own words: {tool.description}
                  </div>
                )}
              </li>
            ))}
          </ul>
          {missing.length > 0 && (
            <p className="mb-3 text-sm text-fg-muted break-words">It doesn&rsquo;t list: {missing.join(", ")}.</p>
          )}
        </>
      )}
      <div className="mb-2 flex items-center gap-2">
        {!decided && (
          <span className="inline-flex items-center rounded-lg bg-surface-overlay px-2 py-0.5 text-[13px] font-medium text-fg-muted">
            To approve
          </span>
        )}
        <span className="text-[12px] font-medium text-fg-muted">Tool server</span>
      </div>
      <div className="text-base sm:text-[17px] font-semibold leading-snug text-fg break-words">
        Use these tools of {payload.server}?
      </div>
      {payload.url && <div className="mt-1 text-sm text-fg-muted break-all">{payload.url}</div>}

      <Proposal decided={decided}>
        <p className="mt-3 text-sm text-fg break-words">
          Nothing connects to this address until you approve. Approving connects it and lets only those of these tools
          it lists run, in the conversation you asked in, until the app restarts. Nothing checks that they only read:
          approve only an address and tools you trust.
        </p>
        <ul className="mt-3 space-y-2">
          {asked.map((name) => (
            <li key={name} className="rounded-xl border border-line bg-surface px-3 py-2 font-mono text-sm text-fg break-all">
              {name}
            </li>
          ))}
        </ul>
      </Proposal>

      {!decided && (
        <div className="mt-4 flex flex-wrap items-center gap-2">
          <Button variant="primary" onClick={() => void approve()} disabled={busy}>
            Approve
          </Button>
          <Button variant="ghost" className="ml-auto" onClick={() => void dismiss()} disabled={busy}>
            Dismiss
          </Button>
        </div>
      )}
      {error && !decided && <p className="mt-2 text-sm text-red-500 break-words">{error}</p>}
    </article>
  );
}
