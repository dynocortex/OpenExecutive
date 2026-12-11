// What promise cards and lines say (lib/promiseWords.ts).
import assert from "node:assert/strict";
import test from "node:test";
import {
  checkedLabel,
  focusedId,
  homePromises,
  money,
  promiseCardRows,
  promiseCheckLine,
  promiseHomeLine,
  promiseStateLabel,
  promiseTerms,
  promiseWho,
  promisedWhat,
  recordLabel,
  restLine,
  shortDay,
  yourPromiseLine,
} from "../src/lib/promiseWords.ts";

test("a day reads as month and day, anything else as it is", () => {
  assert.equal(shortDay("2026-12-05"), "Dec 5");
  assert.equal(shortDay("soon"), "soon");
});

test("your promise to pay names the amount and the day", () => {
  assert.equal(
    yourPromiseLine({ kind: "pay", amount: 8320, currency: "USD", lines: null, by: "2026-12-05" }),
    "Customer promised: 8,320.00 USD by Dec 5",
  );
  assert.equal(money(3200.5, null), "3,200.50");
});

test("your promise to deliver counts its lines", () => {
  assert.equal(
    yourPromiseLine({ kind: "deliver", amount: null, currency: null, lines: 1, by: "2026-12-06" }),
    "Supplier promised: 1 line delivered by Dec 6",
  );
  assert.equal(
    yourPromiseLine({ kind: "deliver", amount: null, currency: null, lines: 3, by: "2026-12-06" }),
    "Supplier promised: 3 lines delivered by Dec 6",
  );
});

test("a promise card shows what will be kept", () => {
  const rows = promiseCardRows({
    doctype: "Sales Invoice", name: "ACC-SINV-1", party: "Metro", amount: null, by: "2026-12-05", source: "speaker",
  });
  assert.deepEqual(rows.map((r) => r.label), ["Customer", "Invoice", "Amount", "By", "From"]);
  assert.equal(rows[2].value, "Everything outstanding");
  const order = promiseCardRows({ doctype: "Purchase Order", name: "PO-1", lines: ["BOLT"], by: "2026-12-05" });
  assert.equal(order.find((r) => r.label === "Lines")?.value, "BOLT");
  assert.equal(recordLabel("supplier"), "Record a promise to deliver");
});

test("a promise card from mail says it came from their email", () => {
  const rows = promiseCardRows({
    doctype: "Sales Invoice", name: "ACC-SINV-1", party: "Metro", amount: 100, by: "2026-12-05", source: "mail",
  });
  assert.equal(rows.find((r) => r.label === "From")?.value, "Their email to you");
});

const PAY = {
  id: 7, state: "missed", kind: "pay", party: "Metro Transit Works", name: "ACC-SINV-2026-00107", amount: 8320,
  currency: "USD", lines: null, by: "2026-12-05", outstanding: 8320, checked_at: "2026-12-08T09:14:00+00:00",
};

test("Home's line names who and the document, then the cards' own words", () => {
  assert.equal(promiseWho(PAY), "Metro Transit Works, ACC-SINV-2026-00107");
  assert.equal(promiseHomeLine(PAY), "Customer promised: 8,320.00 USD by Dec 5");
  assert.equal(
    promiseHomeLine({ ...PAY, state: "open", kind: "deliver", amount: null, currency: null, lines: 2 }),
    "Supplier promised: 2 lines delivered by Dec 5",
  );
  assert.equal(promisedWhat({ kind: "deliver", amount: null, currency: null, lines: 1 }), "1 line");
});

test("what the last check found, in the time zone given", () => {
  assert.equal(checkedLabel("2026-12-08T09:14:00+00:00", "UTC"), "Dec 8, 09:14");
  assert.equal(checkedLabel("soon", "UTC"), "");
  assert.equal(promiseCheckLine(PAY, "UTC"), "8,320.00 USD still outstanding (checked Dec 8, 09:14).");
  assert.equal(promiseCheckLine({ ...PAY, state: "due", checked_at: null }, "UTC"), "Not checked yet.");
  assert.equal(promiseCheckLine({ ...PAY, state: "open", checked_at: null }, "UTC"), "");
  assert.equal(
    promiseCheckLine({ ...PAY, kind: "deliver", outstanding: null }, "UTC"),
    "Checked Dec 8, 09:14.",
  );
});

test("Home lists the missed and due ones and counts the rest", () => {
  const items = [{ state: "missed" }, { state: "due" }, { state: "open" }];
  assert.deepEqual(homePromises(items, 14), { listed: items.slice(0, 2), rest: 12 });
  assert.equal(restLine(12, true), "12 more open promises");
  assert.equal(restLine(1, false), "1 open promise, none due yet");
  assert.equal(restLine(0, true), "");
});

test("the Promises page's words for where one stands and its terms", () => {
  assert.equal(promiseStateLabel({ state: "missed" }), "Not kept");
  assert.equal(promiseStateLabel({ state: "canceled", reason: "order_closed" }), "Order closed");
  assert.equal(promiseStateLabel({ state: "canceled", doctype: "Purchase Order" }), "Order canceled");
  assert.equal(promiseStateLabel({ state: "closed_by_owner", reason: "owner_kept" }), "You closed it: kept");
  assert.equal(promiseStateLabel({ state: "replaced" }), "Replaced by a new date");
  assert.equal(
    promiseTerms({ doctype: "Sales Invoice", amount: 3200.5, currency: "USD", by: "2026-12-05" }),
    "Customer promised: 3,200.50 USD by Dec 5",
  );
  assert.equal(
    promiseTerms({
      doctype: "Purchase Order", amount: null, currency: "", by: "2026-12-05",
      lines: [{ item: "BOLT", qty: 100 }],
    }),
    "Supplier promised: 1 line delivered by Dec 5",
  );
});

test("only a plain id focuses one promise", () => {
  assert.equal(focusedId("42"), 42);
  for (const raw of [null, "", "0", "-1", "4.2", "42abc", "1e3", "99999999999999999"]) {
    assert.equal(focusedId(raw), null, String(raw));
  }
});
