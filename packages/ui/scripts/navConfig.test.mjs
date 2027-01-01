import assert from "node:assert/strict";
import test from "node:test";
import {
  ADVANCED_GROUPS,
  ADVANCED_ITEMS,
  PROFILE_NAV,
  SETTINGS_GROUPS,
  SETTINGS_PAGES,
  advancedItemsByGroup,
  buildDestinations,
  buildHubs,
  buildMobilePrimary,
  groupSettingsPages,
  hubForPath,
  isDestinationActive,
  profileWording,
  settingsHrefForHash,
  settingsPageForHash,
} from "../src/components/shell/navConfig.ts";

const links = (items) => items.map((i) => `${i.label} → ${i.href}`);
const ROLE_KINDS = ["owner", "in_house", "independent", "other", null, undefined];

test("the main menu is seven places, team is the default", () => {
  assert.deepEqual(links(buildDestinations()), [
    "Home → /",
    "Conversations → /chats",
    "Work → /tasks",
    "Company → /people",
    "Delegate → /delegate",
    "Knowledge → /knowledge",
    "Memory → /memories",
  ]);
  assert.deepEqual(buildDestinations({ mode: "team" }), buildDestinations());
});

test("solo swaps Company for You, which opens on Goals", () => {
  const solo = links(buildDestinations({ mode: "solo", roleKind: "owner" }));
  assert.equal(solo[3], "You → /goals");
  assert.equal(solo[4], "Delegate → /delegate");
  assert.equal(solo.length, 7);
});

test("team hubs: Work and Company tabs", () => {
  const [work, company] = buildHubs();
  assert.deepEqual(links(work.tabs), ["Tasks → /tasks", "Workflows → /jobs", "Documents → /artifacts", "Watch list → /watchlist"]);
  assert.deepEqual(links(company.tabs), [
    "People → /people",
    "Goals → /goals",
    "Departments → /departments",
    "Company profile → /company-profile",
  ]);
  const notOnboarded = buildHubs({ isOnboarded: false })[1].tabs.at(-1);
  assert.deepEqual([notOnboarded.label, notOnboarded.href], ["Set up company", "/onboard"]);
  assert.equal(
    company.tabs.at(-1).description,
    "Your company's identity and strategy — set up once, edited any time.",
  );
});

test("a demo person's Work hub has no Documents tab", () => {
  const [work] = buildHubs({ isDemo: true });
  assert.deepEqual(links(work.tabs), ["Tasks → /tasks", "Workflows → /jobs", "Watch list → /watchlist"]);
  assert.doesNotMatch(work.description, /documents/i);
  // With Promises on, it still comes last, and the menu entry opens Tasks.
  assert.deepEqual(links(buildHubs({ isDemo: true, promisesOn: true })[0].tabs).at(-1), "Promises → /promises");
  const entry = buildDestinations({ isDemo: true }).find((d) => d.key === "work");
  assert.equal(entry.href, "/tasks");
  assert.ok(!entry.alsoActiveOn.includes("/artifacts"));
  // The Documents page is in no hub for them, so it shows no tab row.
  assert.equal(hubForPath("/artifacts", { isDemo: true }), null);
  assert.equal(hubForPath("/artifacts").key, "work");
});

test("Delegate is one page, not a hub of tab pages", () => {
  for (const opts of [{}, { mode: "solo", roleKind: "owner" }]) {
    assert.equal(buildHubs(opts).find((h) => h.key === "delegate"), undefined);
    const delegate = buildDestinations(opts).find((d) => d.key === "delegate");
    assert.equal(delegate.href, "/delegate");
  }
});

test("team hubs ignore the role", () => {
  for (const roleKind of ROLE_KINDS) {
    assert.deepEqual(buildHubs({ roleKind }), buildHubs());
    assert.deepEqual(buildDestinations({ roleKind }), buildDestinations());
  }
});

test("solo: You holds Goals, People and the profile, and no Departments", () => {
  const you = buildHubs({ mode: "solo", roleKind: "owner" })[1];
  assert.equal(you.key, "you");
  assert.deepEqual(links(you.tabs), ["Goals → /goals", "People → /people", "Business profile → /company-profile"]);
  assert.ok(!JSON.stringify(buildHubs({ mode: "solo" })).includes("/departments"));
  const notOnboarded = buildHubs({ mode: "solo", roleKind: "owner", isOnboarded: false })[1].tabs[2];
  assert.deepEqual([notOnboarded.label, notOnboarded.href], ["Set up your business", "/onboard"]);
});

test("solo: any other role, or none, is 'Your work'", () => {
  // null covers an unset role and one GET /workspace hides from a non-principal.
  for (const roleKind of ["in_house", "independent", "other", null, undefined]) {
    const item = buildHubs({ mode: "solo", roleKind })[1].tabs[2];
    assert.deepEqual([item.label, item.href], ["Your work", "/company-profile"], String(roleKind));
    assert.equal(item.description, "Your work — the organisation you work in, who it serves, your priorities.");
    assert.ok(!/business|company/i.test(item.label + item.description), String(roleKind));
    const notOnboarded = buildHubs({ mode: "solo", roleKind, isOnboarded: false })[1].tabs[2];
    assert.deepEqual([notOnboarded.label, notOnboarded.href], ["Set up your work", "/onboard"]);
  }
  assert.deepEqual(buildHubs({ mode: "solo" }), buildHubs({ mode: "solo", roleKind: null }));
});

test("a hub's menu entry stays lit on every one of its tabs", () => {
  const dests = buildDestinations();
  const lit = (path) => dests.filter((d) => isDestinationActive(d, path)).map((d) => d.key);
  assert.deepEqual(lit("/"), ["home"]);
  assert.deepEqual(lit("/jobs/runs/42"), ["work"]);
  assert.deepEqual(lit("/artifacts/7"), ["work"]);
  assert.deepEqual(lit("/watchlist"), ["work"]);
  assert.deepEqual(lit("/goals"), ["company"]);
  assert.deepEqual(lit("/departments/finance"), ["company"]);
  assert.deepEqual(lit("/company-profile"), ["company"]);
  assert.deepEqual(lit("/settings"), []);
});

test("team: the Departments tab shows only once a department exists", () => {
  const company = buildHubs({ hasDepartments: false })[1];
  assert.deepEqual(links(company.tabs), [
    "People → /people",
    "Goals → /goals",
    "Company profile → /company-profile",
  ]);
  // The Departments pages keep it: that is where the first one is added.
  const onDepts = hubForPath("/departments/new", { hasDepartments: false });
  assert.ok(onDepts?.tabs.some((t) => t.href === "/departments"));
  assert.ok(!hubForPath("/goals", { hasDepartments: false })?.tabs.some((t) => t.href === "/departments"));
  // Solo never shows it, departments or not.
  assert.ok(!JSON.stringify(buildHubs({ mode: "solo", hasDepartments: true })).includes("/departments"));
});

test("hubForPath finds the hub a page belongs to", () => {
  assert.equal(hubForPath("/jobs/new")?.key, "work");
  assert.equal(hubForPath("/people/3")?.key, "company");
  assert.equal(hubForPath("/goals", { mode: "solo" })?.key, "you");
  assert.equal(hubForPath("/departments", { mode: "solo" }), null);
  assert.equal(hubForPath("/settings"), null);
  assert.equal(hubForPath("/"), null);
});

test("profileWording: company for a team, business for a solo owner, work otherwise", () => {
  for (const roleKind of ROLE_KINDS) {
    assert.equal(profileWording("team", roleKind), "company");
  }
  assert.equal(profileWording(), "company");
  assert.equal(profileWording("solo", "owner"), "business");
  for (const roleKind of ["in_house", "independent", "other", null, undefined]) {
    assert.equal(profileWording("solo", roleKind), "work");
  }
  // Every wording has a label, a setup label and a description.
  for (const [wording, copy] of Object.entries(PROFILE_NAV)) {
    for (const [key, text] of Object.entries(copy)) assert.ok(text.trim(), `${wording}.${key}`);
  }
});

test("the review badge rides on Knowledge in both modes", () => {
  for (const mode of ["team", "solo"]) {
    const kb = buildDestinations({ mode, reviewBadge: 4 }).find((d) => d.key === "knowledge");
    assert.equal(kb.badge, 4);
  }
});

test("phone bar: five, with New Conversation in the middle", () => {
  assert.deepEqual(buildMobilePrimary().map((i) => i.href), ["/", "/chats", "/chats/new", "/tasks", "/people"]);
  assert.deepEqual(buildMobilePrimary({ mode: "solo" }).map((i) => i.href), ["/", "/chats", "/chats/new", "/tasks", "/goals"]);
});

test("every destination and tab explains itself", () => {
  for (const mode of ["team", "solo"]) {
    for (const roleKind of ROLE_KINDS) {
      const items = [
        ...buildDestinations({ mode, roleKind }),
        ...buildHubs({ mode, roleKind }).flatMap((h) => [h, ...h.tabs]),
        ...buildMobilePrimary({ mode, roleKind }),
      ];
      for (const item of items) assert.ok(item.description.trim(), `${item.label} needs a description`);
    }
  }
});

test("every Settings tool is in exactly one group, and no group is empty", () => {
  const keys = ADVANCED_GROUPS.map((g) => g.key);
  for (const item of ADVANCED_ITEMS) {
    assert.ok(keys.includes(item.group), `${item.href} has group ${item.group}`);
    assert.ok(item.description.trim(), `${item.href} needs a description`);
  }
  assert.equal(new Set(ADVANCED_ITEMS.map((i) => i.href)).size, ADVANCED_ITEMS.length);
  for (const group of advancedItemsByGroup()) assert.ok(group.items.length > 0, group.key);
});

test("the Settings tools are grouped by what you'd use them for", () => {
  const grouped = advancedItemsByGroup(true, true).map((g) => ({
    key: g.key,
    label: g.label,
    items: g.items.map((i) => `${i.label} → ${i.href}`),
  }));
  assert.deepEqual(grouped, [
    {
      key: "diagnose",
      label: "Check & diagnose",
      items: ["Setup status → /settings/status", "Audit log → /audit", "Token usage → /audit/usage"],
    },
    {
      key: "configure",
      label: "Configure",
      items: ["Agent Council → /council", "Tools I built → /settings/tools", "Company Simulator → /demo", "Client Companies → /clients"],
    },
    { key: "learn", label: "Learn", items: ["User Guide → /guide", "Architecture → /architecture"] },
  ]);
  // Grouping reorders nothing and drops nothing.
  assert.equal(grouped.flatMap((g) => g.items).length, ADVANCED_ITEMS.length);
});

test("Token usage is listed to the principal only, as GET /audit/usage answers", () => {
  const hrefs = (isPrincipal) => advancedItemsByGroup(isPrincipal).flatMap((g) => g.items.map((i) => i.href));
  assert.ok(hrefs(true).includes("/audit/usage"));
  assert.ok(!hrefs(false).includes("/audit/usage"));
  assert.ok(!hrefs(undefined).includes("/audit/usage"));
  assert.deepEqual(ADVANCED_ITEMS.filter((i) => i.principalOnly).map((i) => i.href), ["/audit/usage", "/demo"]);
});

test("the Company Simulator is listed only to the principal, and only where /fixtures is served", () => {
  const listed = (isPrincipal, simulatorOn) =>
    advancedItemsByGroup(isPrincipal, simulatorOn).some((g) => g.items.some((i) => i.href === "/demo"));
  assert.equal(listed(true, true), true);
  // OE_FIXTURES_ENABLED off (/fixtures not mounted): its page could only fail.
  assert.equal(listed(true, false), false);
  // Anyone but the principal: /fixtures refuses them (principal_only).
  assert.equal(listed(false, true), false);
  assert.equal(listed(false, false), false);
  assert.equal(listed(undefined, undefined), false);
});

test("the Settings hub: one tile per page, each with its own route", () => {
  assert.deepEqual(
    SETTINGS_PAGES.map((p) => `${p.label} → ${p.href}`),
    [
      // The product's own page, named where it renders (lib/productName.ts).
      "{product} → /settings/executive",
      "Notifications → /settings/notifications",
      "About you → /settings/memory",
      "Workspace → /settings/workspace",
      "Advanced → /settings/advanced",
      "About → /settings/about",
    ],
  );
  assert.equal(new Set(SETTINGS_PAGES.map((p) => p.id)).size, SETTINGS_PAGES.length);
  for (const p of SETTINGS_PAGES) {
    assert.ok(p.label.trim() && p.description.trim(), p.id);
    assert.ok(p.href.startsWith("/settings/"), p.id);
  }
  // Setup status keeps its own route, outside the tiles.
  assert.ok(!SETTINGS_PAGES.some((p) => p.href === "/settings/status"));
});

test("old /settings#anchors land on the matching page", () => {
  const to = (hash) => settingsPageForHash(hash)?.href ?? null;
  assert.equal(to("#executive"), "/settings/executive");
  assert.equal(to("#on-its-own"), "/settings/executive");
  assert.equal(to("#workspace"), "/settings/workspace");
  assert.equal(to("act-as-me"), null);
  // Act as me moved out of Settings: its old anchor opens its Delegate tab.
  assert.equal(settingsHrefForHash("#act-as-me"), "/delegate#act-as-me");
  assert.equal(settingsHrefForHash("#workspace"), "/settings/workspace");
  assert.equal(settingsHrefForHash("#nope"), null);
  assert.equal(to("#memory"), "/settings/memory");
  assert.equal(to("#tools"), "/settings/advanced");
  for (const g of ADVANCED_GROUPS) assert.equal(to(`#tools-${g.key}`), "/settings/advanced");
  assert.equal(to("#about"), "/settings/about");
  assert.equal(to(""), null);
  assert.equal(to("#"), null);
  assert.equal(to("#nope"), null);
  assert.equal(to("#%E0%A4%A"), null);
  // Every anchor belongs to exactly one page.
  const all = SETTINGS_PAGES.flatMap((p) => p.hashes);
  assert.equal(new Set(all).size, all.length);
});

test("every Settings page sits in a known group, and the hub lists the groups in order", () => {
  const ids = SETTINGS_GROUPS.map((g) => g.id);
  for (const p of SETTINGS_PAGES) assert.ok(ids.includes(p.group), `${p.id} has group ${p.group}`);
  assert.deepEqual(
    groupSettingsPages(SETTINGS_PAGES).map(({ group, pages }) => [group.label, pages.map((p) => p.label)]),
    [
      ["You and {product}", ["{product}", "Notifications", "About you"]],
      ["Company", ["Workspace"]],
      ["More", ["Advanced", "About"]],
    ],
  );
});

test("a Settings group with no page left is dropped", () => {
  const pages = SETTINGS_PAGES.filter((p) => p.group !== "company");
  assert.deepEqual(
    groupSettingsPages(pages).map(({ group }) => group.id),
    ["you", "more"],
  );
});

test("Work's Promises tab shows only for a viewer the page answers", () => {
  const work = (opts) => links(buildHubs(opts)[0].tabs);
  assert.ok(!work().includes("Promises → /promises"));
  assert.deepEqual(work({ promisesOn: true }), [
    "Tasks → /tasks",
    "Workflows → /jobs",
    "Documents → /artifacts",
    "Watch list → /watchlist",
    "Promises → /promises",
  ]);
  // Solo too, and the main menu lights Work on it.
  assert.ok(work({ mode: "solo", promisesOn: true }).includes("Promises → /promises"));
  const workEntry = buildDestinations({ promisesOn: true }).find((d) => d.key === "work");
  assert.ok(isDestinationActive(workEntry, "/promises"));
  // The page itself keeps its tab, and no other page shows it.
  assert.equal(hubForPath("/promises")?.key, "work");
  assert.ok(hubForPath("/promises")?.tabs.some((t) => t.href === "/promises"));
  assert.ok(!hubForPath("/jobs")?.tabs.some((t) => t.href === "/promises"));
});

test("Settings counts the Advanced tools this viewer sees, as Advanced lists them", async () => {
  const { readFileSync } = await import("node:fs");
  const read = (path) => readFileSync(new URL(path, import.meta.url), "utf8");
  const hook = read("../src/components/settings/useAdvancedItems.ts");
  // The principal-only tools and the Company Simulator where it is off.
  assert.match(hook, /advancedItemsByGroup\(isPrincipal, simulator\)/);
  assert.match(hook, /getFixtureStatus\(\)/);
  assert.match(read("../src/app/settings/advanced/page.tsx"), /const groups = useAdvancedItems\(\);/);
  const settings = read("../src/app/settings/page.tsx");
  assert.match(settings, /useAdvancedItems\(\)\.reduce\(/);
  assert.doesNotMatch(settings, /ADVANCED_ITEMS\.length/);
});
