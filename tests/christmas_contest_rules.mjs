/**
 * Rules checks for the Christmas Competition dashboard.
 * Feeds are small hand-built samples. Nothing here calls the network.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const source = fs.readFileSync(path.join(root, "api", "christmas_contest_logic.txt"), "utf8");
const CC = new Function(`${source}\nreturn ChristmasContest;`)();

// Deck slides 12 and 13.
assert.equal(CC.TIMEZONE, "America/Phoenix");
assert.deepEqual(
  CC.FMA_WEEKS.map((w) => [w.id, w.start, w.end, w.demos, w.doors, w.cash]),
  [
    ["w1", "2026-12-02", "2026-12-09", 5, 500, 500],
    ["w2", "2026-12-10", "2026-12-16", 5, 500, 500],
    ["w3", "2026-12-17", "2026-12-23", 4, 500, 500],
  ],
);
assert.deepEqual(
  CC.SC_GOALS.map((g) => [g.id, g.start, g.end, g.sales, g.cash]),
  [
    ["g1", "2026-12-01", "2026-12-23", 9, 2000],
    ["g2", "2026-12-01", "2027-01-01", 12, 1000],
  ],
);
assert.equal(CC.rangeStatus(CC.SC_GOALS[0], "2026-12-01"), "live");
assert.equal(CC.lengthDays(CC.SC_GOALS[0]), 23);
assert.equal(CC.lengthDays(CC.SC_GOALS[1]), 32);
assert.equal(CC.SELF_GEN_WEIGHT, 2);

// Phoenix calendar: a week is live through its last Phoenix day.
const w1 = CC.FMA_WEEKS[0];
assert.equal(CC.rangeStatus(w1, "2026-12-01"), "upcoming");
assert.equal(CC.rangeStatus(w1, "2026-12-02"), "live");
assert.equal(CC.rangeStatus(w1, "2026-12-09"), "live");
assert.equal(CC.rangeStatus(w1, "2026-12-10"), "final");
assert.equal(CC.rangeStatus(w1, ""), "unknown");
assert.equal(CC.lengthDays(w1), 8);
assert.equal(CC.lengthDays(CC.FMA_WEEKS[1]), 7);
assert.equal(CC.elapsedDays(w1, "2026-12-03"), 2);
assert.equal(CC.elapsedDays(w1, "2026-12-01"), 0);
assert.equal(CC.elapsedDays(w1, "2026-12-30"), 8);

// Countdown runs to the last second of the Phoenix end date (UTC-7, no DST).
assert.equal(CC.endMs(w1), Date.parse("2026-12-10T06:59:59.999Z"));
assert.equal(CC.startMs(CC.FMA_WEEKS[1]), Date.parse("2026-12-10T07:00:00.000Z"));
const mid = CC.countdown(w1, Date.parse("2026-12-09T06:59:58.999Z"));
assert.equal(mid.kind, "ends");
assert.equal(CC.countdown(w1, Date.parse("2026-12-10T07:00:00Z")).kind, "final");
assert.equal(CC.countdown(CC.FMA_WEEKS[1], Date.parse("2026-12-09T20:00:00Z")).kind, "starts");
assert.equal(CC.countdown(w1, NaN).kind, "unknown");
assert.equal(CC.formatClock(1000 * (2 * 86400 + 3 * 3600 + 4 * 60 + 5)), "2d 03h 04m 05s");
assert.equal(CC.formatClock(1000 * (3 * 3600 + 4 * 60 + 5)), "03h 04m 05s");
assert.equal(CC.formatClock(-5), "00h 00m 00s");

// measure(): met, on pace, behind, missed, upcoming, unknown.
assert.equal(CC.measure(5, 5, w1, "2026-12-03").state, "met");
assert.equal(CC.measure(2, 5, w1, "2026-12-03").state, "on-pace"); // 2 in 2 days over 8 days = 8
assert.equal(CC.measure(1, 5, w1, "2026-12-05").state, "behind"); // 1 in 4 days over 8 days = 2
assert.equal(CC.measure(4, 5, w1, "2026-12-10").state, "missed");
assert.equal(CC.measure(0, 5, w1, "2026-12-01").state, "upcoming");
assert.equal(CC.measure(null, 5, w1, "2026-12-03").state, "unknown");
assert.equal(CC.measure(3, 5, w1, "2026-12-03").remaining, 2);
assert.equal(CC.measure(3, 5, w1, "2026-12-03").ofLabel, "3 of 5");
assert.equal(CC.measure(9, 5, w1, "2026-12-03").progress, 1);

const roster = [
  { name: "Ada Frost", setterLastName: "Frost", personKey: "frost", daily: { "2026-12-02": { knocks: 300 }, "2026-12-09": { knocks: 200 }, "2026-12-10": { knocks: 90 } } },
  { name: "Ben Holly", setterLastName: "Holly", personKey: "holly", daily: { "2026-12-03": { knocks: 120 } } },
  { name: "Cy Pine", setterLastName: "Pine", personKey: "pine", daily: {} },
  { name: "Di Smith", setterLastName: "Smith", personKey: "dsmith", daily: { "2026-12-04": { knocks: 10 } } },
  { name: "Ed Smith", setterLastName: "Smith", personKey: "esmith", daily: { "2026-12-04": { knocks: 15 } } },
];
const demosByWeek = {
  w1: { Frost: 5, Holly: 2, none: 3, Maecker: 9, Smith: 1 },
  w2: { Frost: 1 },
  w3: {},
};

// Mid week 1: Ada has both goals, so she earns the $500. Closers in the feed are not FMAs.
const live = CC.buildFmas({ today: "2026-12-03", demosByWeek, roster });
assert.equal(live.fmaOnly, true);
assert.deepEqual(live.people.map((p) => p.name), ["Ada Frost", "Ben Holly", "Smith"]);
const ada = live.people[0];
assert.equal(ada.weeks[0].demos.total, 5);
assert.equal(ada.weeks[0].doors.total, 500); // 12/10 knocks fall in week 2
assert.equal(ada.weeks[0].state, "earned");
assert.equal(ada.earnedCash, 500);
assert.equal(ada.earnedWeeks, 1);
assert.equal(ada.weeks[1].doors.total, 90);
assert.equal(ada.weeks[1].state, "upcoming");
assert.equal(ada.totalDoors, 590);
const ben = live.people[1];
assert.equal(ben.weeks[0].demos.total, 2);
assert.equal(ben.weeks[0].doors.total, 120);
assert.equal(ben.weeks[0].demos.state, "on-pace");
assert.equal(ben.weeks[0].doors.state, "behind"); // 120 in 2 days over 8 = 480
assert.equal(ben.weeks[0].state, "behind");
assert.equal(ben.earnedCash, 0);
// A shared last name is one row and sums doors, no guessing between the two people.
const smith = live.people[2];
assert.equal(smith.name, "Smith");
assert.deepEqual(smith.sharedNames, ["Di Smith", "Ed Smith"]);
assert.equal(smith.weeks[0].demos.total, 1);
assert.equal(smith.weeks[0].doors.total, 25);
// Nobody off the roster gets a row, and blank buckets are ignored.
assert.equal(live.people.some((p) => /Maecker|none/i.test(p.name)), false);
assert.equal(live.people.some((p) => p.name === "Cy Pine"), false);
assert.equal(live.weeks[0].earners, 1);
assert.equal(live.weeks[0].demosHit, 1);

// Demos alone do not earn the week: the slide reads "5 demos, 500 doors".
const demosOnly = CC.buildFmas({
  today: "2026-12-12",
  demosByWeek: { w1: { Frost: 6 }, w2: { Frost: 1 }, w3: {} },
  roster: [{ name: "Ada Frost", setterLastName: "Frost", daily: { "2026-12-04": { knocks: 499 } } }],
});
assert.equal(demosOnly.people[0].weeks[0].demos.met, true);
assert.equal(demosOnly.people[0].weeks[0].doors.met, false);
assert.equal(demosOnly.people[0].weeks[0].state, "missed");
assert.equal(demosOnly.people[0].earnedCash, 0);
assert.equal(demosOnly.people[0].weeks[1].status, "live");
assert.equal(demosOnly.people[0].weeks[2].state, "upcoming");

// Week 2 uses the 5-demo goal. Week 3 stays at 4. Four demos in week 2 do not earn.
const week2short = CC.buildFmas({
  today: "2026-12-20",
  demosByWeek: { w1: {}, w2: { Frost: 4 }, w3: { Frost: 4 } },
  roster: [{ name: "Ada Frost", setterLastName: "Frost", daily: { "2026-12-12": { knocks: 500 }, "2026-12-18": { knocks: 700 } } }],
});
assert.equal(week2short.people[0].weeks[1].demos.met, false);
assert.equal(week2short.people[0].weeks[1].state, "missed");
assert.equal(week2short.people[0].weeks[2].state, "earned");
assert.equal(week2short.people[0].earnedCash, 500);

const later = CC.buildFmas({
  today: "2026-12-20",
  demosByWeek: { w1: {}, w2: { Frost: 5 }, w3: { Frost: 4 } },
  roster: [{ name: "Ada Frost", setterLastName: "Frost", daily: { "2026-12-12": { knocks: 500 }, "2026-12-18": { knocks: 700 } } }],
});
assert.equal(later.people[0].weeks[1].state, "earned");
assert.equal(later.people[0].weeks[2].state, "earned");
assert.equal(later.people[0].earnedCash, 1000);

// A feed that did not load is unknown, not zero.
const partial = CC.buildFmas({ today: "2026-12-03", demosByWeek: { w1: null, w2: {}, w3: {} }, roster });
assert.equal(partial.people.length > 0, true);
assert.equal(partial.people.find((p) => p.name === "Ada Frost").weeks[0].demos.state, "unknown");
assert.equal(partial.people.find((p) => p.name === "Ada Frost").weeks[0].state, "unknown");

// No roster, no board: demos are FMAs only.
const noRoster = CC.buildFmas({ today: "2026-12-03", demosByWeek, roster: [], rosterUnavailable: true });
assert.equal(noRoster.people.length, 0);
assert.equal(noRoster.rosterUnavailable, true);

// Solar Consultants: opp owner, Self Gen counts twice.
const closers = CC.buildClosers({
  today: "2026-12-05",
  sales: {
    g1: { "Nick Sleigh": 9, "Rudy Evergreen": 6, "Jolie Ivy": 2, unassigned: 4 },
    g2: { "Nick Sleigh": 12, "Rudy Evergreen": 6, "Jolie Ivy": 2, unassigned: 4 },
  },
  selfGen: {
    g1: { "Rudy Evergreen": 3, "Jolie Ivy": 1 },
    g2: { "Rudy Evergreen": 3, "Jolie Ivy": 1 },
  },
});
assert.deepEqual(closers.people.map((p) => p.name), ["Nick Sleigh", "Rudy Evergreen", "Jolie Ivy"]);
const nick = closers.people[0];
assert.equal(nick.goals[0].met, true);
assert.equal(nick.goals[1].met, true);
assert.equal(nick.earnedCash, 3000);
const rudy = closers.people[1];
assert.equal(rudy.goals[0].plain, 6);
assert.equal(rudy.goals[0].selfGen, 3);
assert.equal(rudy.goals[0].total, 9); // 6 sales plus 3 more for Self Gen counted twice
assert.equal(rudy.goals[0].met, true);
assert.equal(rudy.goals[1].total, 9);
assert.equal(rudy.goals[1].met, false);
assert.equal(rudy.earnedCash, 2000);
const jolie = closers.people[2];
assert.equal(jolie.goals[0].total, 3);
assert.equal(jolie.goals[0].state, "on-pace"); // 3 in 5 days over 23 days projects to about 14
assert.equal(CC.closerBreakdown(nick), "12 total sales, 0 self gen");
assert.equal(CC.closerBreakdown(rudy), "6 total sales, 3 self gen");
assert.equal(CC.closerBreakdown(jolie), "2 total sales, 1 self gen");
const slow = CC.buildClosers({ today: "2026-12-20", sales: { g1: { A: 3 }, g2: { A: 3 } }, selfGen: { g1: {}, g2: {} } });
assert.equal(slow.people[0].goals[0].state, "behind"); // 3 in 20 days over 23 days projects to about 3.5
assert.equal(closers.people.some((p) => /unassigned/i.test(p.name)), false);

// Self Gen feed missing: plain sales stand, flagged.
const noGen = CC.buildClosers({ today: "2026-12-05", sales: { g1: { A: 2 }, g2: { A: 2 } }, selfGen: { g1: null, g2: null } });
assert.equal(noGen.people[0].goals[0].total, 2);
assert.equal(noGen.people[0].goals[0].selfGenKnown, false);
assert.equal(CC.closerBreakdown(noGen.people[0]), "2 total sales");
assert.equal(CC.closerBreakdown(slow.people[0]), "3 total sales, 0 self gen");
assert.equal(CC.closerBreakdown({}), "");
// Sales feed missing: unknown, not zero.
const noSales = CC.buildClosers({ today: "2026-12-05", sales: { g1: null, g2: null }, selfGen: {} });
assert.equal(noSales.people.length, 0);
// Final: 12/24 is past the 9-by-12/23 goal but still inside the 1/1 goal.
const after = CC.buildClosers({ today: "2026-12-24", sales: { g1: { A: 8 }, g2: { A: 8 } }, selfGen: { g1: {}, g2: {} } });
assert.equal(after.people[0].goals[0].state, "missed");
assert.equal(after.people[0].goals[1].status, "live");
assert.equal(after.people[0].goals[1].state, "behind");

assert.equal(CC.countUnit(1, "demo", "demos"), "demo");
assert.equal(CC.countUnit(0, "demo", "demos"), "demos");

console.log("christmas contest rules ok");
