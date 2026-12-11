import assert from "node:assert/strict";
import test from "node:test";

import { buildDestinations } from "../src/components/shell/navConfig.ts";
import { cardQuestion, cardSource, linkLine } from "../src/lib/partyLinks.ts";

const METRO = { party_type: "Customer", party_name: "Metro Transit Works", title: "Metro Transit Works" };
const SUPPLY = { party_type: "Supplier", party_name: "Brightline Supply", title: "Brightline Supply" };

test("one party asks yes or no, several ask which", () => {
  const one = { decision_id: 1, domain: "metrotransit.example", parties: [METRO], met_through: "Lorraine", created_at: "" };
  assert.equal(cardQuestion(one), "Is metrotransit.example Metro Transit Works?");
  assert.equal(cardSource(one), "You correspond with Lorraine at this domain (a customer in the ERP).");
  const two = { ...one, domain: "brightline.example", parties: [METRO, SUPPLY], met_through: "" };
  assert.equal(cardQuestion(two), "Which of these is brightline.example?");
  assert.equal(cardSource(two), "Someone you correspond with writes from this domain.");
});

test("a contact's link says how it was made", () => {
  assert.equal(linkLine(null, "domain"), "Not linked to a customer or supplier in the ERP.");
  assert.equal(linkLine(SUPPLY, "domain"), "Brightline Supply, a supplier in the ERP (by web domain).");
  assert.equal(linkLine(METRO, "confirmed"), "Metro Transit Works, a customer in the ERP (confirmed).");
});

test("the menu entry holding People carries the cards' count", () => {
  const withPeople = buildDestinations({ peopleBadge: 3 }).filter((d) => d.badge === 3);
  assert.equal(withPeople.length, 1);
  assert.ok([withPeople[0].href, ...(withPeople[0].alsoActiveOn ?? [])].includes("/people"));
});
