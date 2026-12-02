// What promise cards and lines say (lib/promiseWords.ts).
import assert from "node:assert/strict";
import test from "node:test";
import { money, promiseCardRows, recordLabel, shortDay, yourPromiseLine } from "../src/lib/promiseWords.ts";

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
