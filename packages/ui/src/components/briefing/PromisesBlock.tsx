"use client";

import Link from "next/link";
import { useEffect, useRef } from "react";

import { checkPromises, type PromiseItem } from "@/lib/api";
import { homePromises, promiseCheckLine, promiseHomeLine, promiseWho, restLine } from "@/lib/promiseWords";

// Your promises on Home (GET /today `promises`): what a customer promised to
// pay, or a supplier to deliver, that is missed or past its date, each
// linking to its place on the Promises page, and how many more are open.
// Only yours: /today never lists anyone else's. Every word is the code's
// own, and party names and document names are shown as text, never markup.
//
// A promise past its date and not checked since is checked against the ERP
// as you once when Home shows it (POST /promises/check, a few reads at most),
// and Home reads again after.

const CHIP: Record<PromiseItem["state"], string> = {
  missed: "bg-rose-500/10 text-rose-700 dark:text-rose-300",
  due: "bg-amber-500/10 text-amber-700 dark:text-amber-300",
  open: "bg-surface text-fg-muted",
};

const CHIP_LABEL: Record<PromiseItem["state"], string> = {
  missed: "Not kept",
  due: "Due",
  open: "Open",
};

export default function PromisesBlock({
  items,
  total,
  onChecked,
}: {
  items: PromiseItem[];
  total: number;
  // Read Home again once a check has run.
  onChecked?: () => void;
}) {
  const { listed, rest } = homePromises(items, total);
  const anyDue = listed.some((p) => p.state === "due");
  const checked = useRef(false);

  useEffect(() => {
    if (!anyDue || checked.current) return;
    checked.current = true;
    checkPromises()
      .then((result) => {
        if (result.reads > 0) onChecked?.();
      })
      .catch(() => {
        /* Check now on the Promises page says why */
      });
  }, [anyDue, onChecked]);

  if (total === 0) return null;
  const more = restLine(rest, listed.length > 0);
  return (
    <section aria-labelledby="sec-promises" className="mb-8 scroll-mt-4">
      <h2 id="sec-promises" className="mb-3 text-lg font-semibold text-fg">
        Promises <span className="font-normal text-fg-muted">({total})</span>
      </h2>
      <ul className="rounded-2xl border border-line bg-surface-elevated px-4 sm:px-5">
        {listed.map((p) => {
          const check = promiseCheckLine(p);
          return (
            <li key={p.id} className="border-t border-line py-3 first:border-t-0">
              <Link href={p.href} className="flex flex-wrap items-start gap-x-3 gap-y-1 group">
                <span className="min-w-0 flex-1">
                  <span className="block text-[15px] font-medium text-fg break-words group-hover:underline underline-offset-4">
                    {promiseWho(p)}
                  </span>
                  <span className="block text-[15px] text-fg break-words">{promiseHomeLine(p)}</span>
                  {check && <span className="block text-sm text-fg-muted break-words">{check}</span>}
                  {p.note && <span className="block text-sm text-fg-muted break-words">{p.note}</span>}
                </span>
                <span className={`rounded-full px-2.5 py-0.5 text-xs font-semibold ${CHIP[p.state]}`}>
                  {CHIP_LABEL[p.state]}
                </span>
              </Link>
            </li>
          );
        })}
        <li className="border-t border-line py-3 first:border-t-0">
          <Link href="/promises" className="text-sm font-medium text-accent hover:underline">
            {more ? `${more}: see all promises` : "See all promises"}
          </Link>
        </li>
      </ul>
    </section>
  );
}
