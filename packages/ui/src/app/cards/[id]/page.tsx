"use client";

import Link from "next/link";
import { useParams, usePathname } from "next/navigation";
import { useEffect, useState } from "react";

import { ChatActionCards } from "@/components/ActionCards";
import { DecidedHead, useCardPageReturn } from "@/components/cards/Decided";
import { ErpnextDraftCardItem, useErpnextDraftCards } from "@/components/ErpnextDraftCards";
import { PassedCard } from "@/components/PassedCard";
import { ChatPromiseCard } from "@/components/PromiseCards";
import { RuleCardItem, useRuleCards } from "@/components/RuleCards";
import { ReplyCardItem, useReplyCards } from "@/components/RepliesWaiting";
import { ServerToolsCard } from "@/components/ServerToolsCard";
import { BackToHost, useCardReturn } from "@/components/shell/CardReturn";
import { usePageCrumb } from "@/components/shell/PageCrumb";
import { getDecision, type DecisionInstance } from "@/lib/api";
import { BACK_TO_LIST, type Decided } from "@/lib/cardDecided";
import { PageSpinner } from "@/components/ui/Spinner";

// One card on a page of its own, by its decision id: what a host's frame
// opens to have a card approved (in a frame its Yes is asked in a window of its own,
// lib/cardActions.ts), and a link anyone can keep. It shows the card with
// the same component Home and the chat use (an ERPNext draft card, such as
// one ERPNext's panel links to, as Home shows it); the server answers only
// the card's own person, so anyone else sees that it isn't there.
//
// Once decided here, the card says so first ("Approved", "Declined",
// "Couldn't approve"), with what was proposed folded away. On success the
// page goes back to everything waiting after a short pause, and in a host's
// frame tells the host so it goes back to its own list; on a failure it
// stays so the reason can be read (useCardPageReturn, lib/cardDecided.ts).
// Opened from a host's page, the way back there is offered and never
// followed on its own (shell/CardReturn.tsx). The card is named by what it is about, never by its
// number.
export default function CardPage() {
  const params = useParams<{ id: string }>();
  const id = /^\d+$/.test(params?.id ?? "") ? Number(params.id) : null;
  const back = useCardReturn(usePathname() ?? "/");
  const [instance, setInstance] = useState<DecisionInstance | null | undefined>(undefined);
  const [decided, setDecided] = useState<Decided | null>(null);
  // A reply card leaves its list once decided; the page then says how it went,
  // with the reply list's own line for it.
  const [replyDecided, setReplyDecided] = useState<Decided | null>(null);
  const replies = useReplyCards();
  const reply = replies.cards.find((c) => c.decision_id === id);
  const drafts = useErpnextDraftCards();
  const draft = drafts.cards.find((c) => c.decision_id === id);
  const rules = useRuleCards();
  const ruleCard = rules.cards.find((c) => c.decision_id === id);
  usePageCrumb(draft?.why || ruleCard?.view.rule || "Card");

  // Back to the list once a success has been shown; a failure stays.
  useCardPageReturn(decided, back);

  useEffect(() => {
    if (id === null) return;
    const controller = new AbortController();
    getDecision(id, controller.signal)
      .then(setInstance)
      .catch(() => setInstance(null));
    return () => controller.abort();
  }, [id]);

  const waiting = instance?.status === "proposed" || instance?.status === "executing";
  const isDraft = instance?.decision_class === "erpnext_draft" || instance?.decision_class === "erpnext_rule";
  return (
    <main className="mx-auto w-full max-w-2xl px-4 sm:px-6 py-6 space-y-4">
      {replyDecided ? (
        <DecidedHead decided={replyDecided} line={replies.notice} />
      ) : decided === "declined" ? (
        // Declined here: the card has left every list, so the page says so.
        <DecidedHead decided="declined" line="Nothing was done." />
      ) : id === null || instance === null ? (
        <p className="text-sm text-fg-muted">This card isn&rsquo;t here: it may be someone else&rsquo;s, or gone.</p>
      ) : instance === undefined ? (
        <PageSpinner label="Loading the card" />
      ) : instance.passed_at ? (
        // Waited on someone who has left: read and dismissed, never approved.
        <PassedCard instance={instance} onDecided={setDecided} />
      ) : instance.decision_class === "mcp_server_tools" ? (
        // A tool server's tools to allow: the principal's, here alone.
        !waiting ? (
          <p className="text-sm text-fg-muted">This card is no longer waiting ({instance.status.replace(/_/g, " ")}).</p>
        ) : (
          <ServerToolsCard instance={instance} onDecided={setDecided} />
        )
      ) : instance.decision_class === "erpnext_promise" ? (
        // A promise to record: theirs alone, recorded only on their tap.
        <ChatPromiseCard id={instance.id} onDecided={setDecided} />
      ) : ruleCard ? (
        // An approval limit to propose: approved here, never in the ERP.
        <RuleCardItem card={ruleCard} onGone={rules.gone} onDecided={setDecided} emphasized />
      ) : instance.decision_class === "erpnext_rule" && !rules.loaded ? (
        <PageSpinner label="Loading the card" />
      ) : draft ? (
        // Kept on screen once approved here, with what it made.
        <ErpnextDraftCardItem card={draft} onGone={drafts.gone} onDecided={setDecided} emphasized />
      ) : isDraft && !drafts.loaded ? (
        <PageSpinner label="Loading the card" />
      ) : !waiting || isDraft ? (
        <p className="text-sm text-fg-muted">
          {/* A draft card still proposed but no longer listed has expired. */}
          This card is no longer waiting{waiting ? "" : ` (${instance.status.replace(/_/g, " ")})`}.
        </p>
      ) : reply ? (
        <ReplyCardItem
          card={reply}
          onGone={replies.gone}
          onRefresh={replies.refresh}
          onChanged={replies.replace}
          onDecided={(d) => {
            setReplyDecided(d);
            setDecided(d);
          }}
          emphasized
        />
      ) : (
        <ChatActionCards ids={[id]} onDecided={setDecided} />
      )}
      {replies.notice && !replyDecided && <p className="text-sm text-fg-muted">{replies.notice}</p>}
      <p className={decided ? "text-base font-medium" : "text-sm"}>
        {/* Opened from a host's frame: back there, not into this app's Home. */}
        {back ? (
          <BackToHost to={back} />
        ) : (
          <Link href="/" className="text-accent hover:underline">
            {decided ? BACK_TO_LIST : "Everything waiting for you"}
          </Link>
        )}
      </p>
    </main>
  );
}
