// What a proposed bank rule says on Home (components/ProposedRules.tsx).
// Kept free of runtime imports so scripts/proposedRuleWords.test.mjs runs it
// under plain Node.
import type { ProposedRule } from "./api";

const DIRECTION: Record<string, string> = {
  Withdrawal: "money going out",
  Deposit: "money coming in",
  Any: "any bank line",
};

type Line = Pick<ProposedRule, "word" | "account" | "transaction_type" | "lines" | "misses"> &
  Partial<Pick<ProposedRule, "kind" | "transaction" | "at_or_above" | "currency" | "approving_role" | "asked_by_you">>;

/** An approval limit: which documents, from what amount, need which role. */
export function approvalRuleLine(
  rule: Partial<Pick<ProposedRule, "transaction" | "at_or_above" | "currency" | "approving_role" | "asked_by_you">>,
): string {
  const amount = (rule.at_or_above ?? 0).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const line = `${rule.transaction}s from ${rule.currency} ${amount} can be submitted only by someone with the ${rule.approving_role} role.`;
  return rule.asked_by_you ? `${line} Asked by you; another System Manager decides.` : line;
}

/** One sentence: which lines the rule tags, as what, and on how much evidence;
 * or, for an approval limit, which documents need which role. */
export function proposedRuleLine(rule: Line): string {
  if (rule.kind === "Authorization Rule") return approvalRuleLine(rule);
  const which = DIRECTION[rule.transaction_type] ?? "bank lines";
  const seen = rule.lines === 1 ? "1 reconciled line" : `${rule.lines} reconciled lines`;
  const missed = rule.misses === 0 ? ", none of them booked elsewhere" : `, ${rule.misses} booked elsewhere`;
  return `Tag ${which} whose description contains “${rule.word}” as ${rule.account}. Seen in ${seen}${missed}.`;
}
