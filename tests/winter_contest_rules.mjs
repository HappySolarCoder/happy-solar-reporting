/**
 * Rules checks for the Winter Contest leaderboard.
 * Feeds are small hand-built samples. Nothing here calls the network.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const source = fs.readFileSync(path.join(root, "api", "winter_contest_logic.txt"), "utf8");
const WC = new Function(`${source}\nreturn WinterContest;`)();

assert.equal(WC.WINDOW.start, "2026-11-23");
assert.equal(WC.WINDOW.end, "2027-02-23");
assert.equal(WC.WINDOW.timezone, "America/New_York");
assert.equal(WC.WINDOW.inclusiveDays, 93);
assert.equal(WC.WINDOW.daysPerMonth, 31);
assert.equal(WC.SETTER_GOAL, 39);
assert.equal(WC.SETTER_MONTHLY, 13);
assert.equal(WC.CLOSER_GOAL, 33);
assert.equal(WC.CLOSER_MONTHLY, 11);

assert.equal(WC.elapsedInclusiveDays("2026-11-22"), 0);
assert.equal(WC.elapsedInclusiveDays("2026-11-23"), 1);
assert.equal(WC.elapsedInclusiveDays("2026-12-02"), 10);
assert.equal(WC.elapsedInclusiveDays("2027-02-23"), 93);
assert.equal(WC.elapsedInclusiveDays("2027-02-24"), 93);
assert.equal(WC.elapsedInclusiveDays(""), null);
assert.equal(WC.elapsedInclusiveDays("02-12-2026"), null);

assert.equal(WC.monthlyAverage(10, 0), null);
assert.equal(WC.monthlyAverage(10, null), null);
assert.equal(WC.monthlyAverage(10, 10), 31);
assert.equal(WC.monthlyAverage(39, 93), 13);
assert.equal(WC.monthlyAverage(33, 93), 11);
assert.equal(WC.monthlyAverage(38, 93), (38 * 31) / 93);

const setters = WC.buildSetters({
  today: "2026-12-02",
  demos: { Hill: 10, "O'Connell": 39, none: 8, Day: 0, hillman: 4 },
  roster: [
    { name: "Bo Hill", setterLastName: "Hill" },
    { name: "Ada OConnell", setterLastName: "OConnell" },
  ],
  recruitCredits: [{ name: "Bo Hill", demos: 5 }],
});
assert.equal(setters.bonusesApplied, false);
assert.equal(setters.fmaOnly, true);
assert.equal(setters.people.length, 2);
assert.equal(setters.people[0].name, "Ada OConnell");
assert.equal(setters.people[0].total, 39);
assert.equal(setters.people[0].qualified, true);
assert.equal(setters.people[0].monthlyAvg, (39 * 31) / 10);
assert.equal(setters.people[0].monthlyOnPace, true);
assert.equal(setters.people[0].ofLabel, "39 of 39");
assert.equal(setters.people[1].name, "Bo Hill");
assert.equal(setters.people[1].total, 10);
assert.equal(setters.people[1].qualified, false);
assert.equal(setters.people[1].monthlyAvg, 31);
assert.equal(setters.people[1].monthlyOnPace, true);
// "hillman" is not on the FMA roster, so its demos are not shown.
assert.equal(setters.people.map((row) => row.total).reduce((a, b) => a + b, 0), 49);

const shared = WC.buildSetters({
  today: "2027-02-23",
  demos: { Hill: 40 },
  roster: [
    { name: "Bo Hill", setterLastName: "Hill" },
    { name: "Ada Hill", setterLastName: "hill" },
  ],
});
assert.equal(shared.people.length, 1);
assert.equal(shared.people[0].name, "Hill");
assert.deepEqual(shared.people[0].sharedNames, ["Ada Hill", "Bo Hill"]);
assert.equal(shared.people[0].total, 40);
assert.equal(shared.people[0].qualified, true);
assert.equal(shared.people[0].monthlyAvg, (40 * 31) / 93);
assert.equal(shared.elapsed, 93);

const early = WC.buildSetters({
  today: "2026-11-22",
  demos: { Hill: 3 },
  roster: [{ name: "Bo Hill", setterLastName: "Hill" }],
});
assert.equal(early.elapsed, 0);
assert.equal(early.people[0].monthlyAvg, null);
assert.equal(early.people[0].monthlyOnPace, false);
assert.equal(early.people[0].total, 3);
assert.match(early.avgReason, /empty/);

const missingRoster = WC.buildSetters({
  today: "2026-12-02",
  demos: { Nguyen: 2 },
  roster: null,
  rosterUnavailable: true,
});
assert.equal(missingRoster.rosterUnavailable, true);
assert.equal(missingRoster.people.length, 0);

const closerOnly = WC.buildSetters({
  today: "2026-12-02",
  demos: { Hill: 3, Lane: 7 },
  roster: [{ name: "Bo Hill", setterLastName: "Hill" }],
});
assert.equal(closerOnly.people.length, 1);
assert.equal(closerOnly.people[0].name, "Bo Hill");

const closers = WC.buildClosers({
  today: "2027-02-23",
  sales: { "Casey Lane": 33, "Pat Smith": 32, unassigned: 9, "Evan Day": 11 },
  halfSales: [{ name: "Casey Lane", count: 2 }],
});
assert.equal(closers.bonusesApplied, false);
assert.equal(closers.people.length, 3);
assert.equal(closers.people[0].name, "Casey Lane");
assert.equal(closers.people[0].total, 33);
assert.equal(closers.people[0].qualified, true);
assert.equal(closers.people[0].monthlyAvg, 11);
assert.equal(closers.people[0].monthlyOnPace, true);
assert.equal(closers.people[0].ofLabel, "33 of 33");
assert.equal(closers.people[1].name, "Pat Smith");
assert.equal(closers.people[1].total, 32);
assert.equal(closers.people[1].monthlyAvg, (32 * 31) / 93);
assert.equal(closers.people[1].monthlyOnPace, false);
assert.equal(closers.people[2].name, "Evan Day");
assert.equal(closers.people[2].total, 11);
assert.equal(closers.people[2].qualified, false);
assert.equal(closers.people[2].monthlyOnPace, false);
assert.equal(closers.goal, 33);

const below = WC.buildSetters({
  today: "2027-02-23",
  demos: { Hill: 38 },
  roster: [{ name: "Bo Hill", setterLastName: "Hill" }],
});
assert.equal(below.people[0].qualified, false);
assert.equal(below.people[0].monthlyOnPace, false);
assert.equal(below.people[0].monthlyAvg, (38 * 31) / 93);

const oneDemo = WC.buildSetters({
  today: "2026-12-02",
  demos: { Hill: 1 },
  roster: [{ name: "Bo Hill", setterLastName: "Hill" }],
});
assert.equal(oneDemo.people[0].total, 1);
assert.equal(oneDemo.people[0].unit, "demo");
assert.equal(WC.countUnit(1, "demo", "demos"), "demo");
assert.equal(WC.countUnit(2, "demo", "demos"), "demos");

const oneSale = WC.buildClosers({
  today: "2026-12-02",
  sales: { "Casey Lane": 1 },
});
assert.equal(oneSale.people[0].total, 1);
assert.equal(oneSale.people[0].unit, "sale");
assert.equal(WC.countUnit(1, "sale", "sales"), "sale");
assert.equal(WC.countUnit(33, "sale", "sales"), "sales");

// Rueben Hand is a consultant, not an FMA: off the Top FMA demos board, still on Top sales.
const winterRoster = [
  { name: "Seth Zimmer", setterLastName: "Zimmer" },
  { name: "Bo Hill", setterLastName: "Hill" },
  { name: "Sawyer Vermeesch", setterLastName: "Vermeesch" },
  { name: "Jordan Meehan", setterLastName: "Meehan" },
  { name: "Marissa Mancini", setterLastName: "Mancini" },
];
const winterDemos = { Zimmer: 11, Hill: 9, Vermeesch: 7, Meehan: 5, Mancini: 3 };
const withRuebenRoster = winterRoster.concat([{ name: "Rueben Hand", setterLastName: "Hand" }]);
const withRuebenDemos = { ...winterDemos, Hand: 3 };
const ruebenBoard = WC.buildSetters({ today: "2026-12-31", demos: withRuebenDemos, roster: withRuebenRoster });
assert.equal(ruebenBoard.people.some((p) => /Hand/.test(p.name) || /Hand/.test(p.lastName)), false);
assert.deepEqual(
  ruebenBoard.people.map((p) => p.name),
  ["Seth Zimmer", "Bo Hill", "Sawyer Vermeesch", "Jordan Meehan", "Marissa Mancini"],
);
// Same inputs with and without Rueben: every other FMA row is identical.
assert.deepEqual(
  ruebenBoard.people,
  WC.buildSetters({ today: "2026-12-31", demos: winterDemos, roster: winterRoster }).people,
);
const salesWithRueben = WC.buildClosers({
  today: "2026-12-31",
  sales: { "Zachary Maecker": 9, "Quincy Sermons": 8, "Allen Frazier": 5, "Rueben Hand": 5, "Brooke Simpson": 3 },
});
const ruebenSales = salesWithRueben.people.find((p) => p.name === "Rueben Hand");
assert.equal(Boolean(ruebenSales), true);
assert.equal(ruebenSales.total, 5);

console.log("winter contest rules ok");
