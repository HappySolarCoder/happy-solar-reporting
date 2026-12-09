# -*- coding: utf-8 -*-

"""GET /api/christmas_contest

Christmas Competition dashboard for Bloom Data Center Other, next to the Winter
Contest. Source: December 2026 Kick Off, slides 12 and 13.

FMAs (door-to-door setters), three weeks. Each week pays when the FMA hits both
the demo goal and the door goal ("5 demos, 500 doors"):
  Week 1 12/2-12/9 5 demos, $500. Week 2 12/10-12/16 5 demos, $500.
  Week 3 12/17-12/23 4 demos, $500.
Solar Consultants: 9 sales by 12/23 earns $2,000. 12 sales by 1/1 earns an
extra $1,000. Self Gen is worth 2.

The HTML shell has no people and no counts. It asks the Bloom parent for a
Goose token, then checks GET /api/christmas_contest?format=json. JSON auth is
the Winter Contest gate: settings basic auth, or a Bloom bearer whose role is
manager or coach. Closers stay unauthorized. This module does not read
Firestore and writes nothing. After the JSON gate, the browser reads the locked
metric feeds (read-only GETs):

- /api/metrics/demo_rate?oc_raw=1&format=json&start=<week start>&end=<week end>
  breakdowns.sit_by_setter_last_name from build_payload(), once per week.
  Locked demo rules apply there: one demo per contact, One Leggers are not
  demos, and the Sweeper/Rehash exception. Credit is the setter last name.
- /api/metrics/fma_weekly_review?oc_raw=1&format=json&start=2026-12-02&end=2026-12-23
  people[].display_name, ghl_setter_last_name and daily[date].knocks (doors).
- /api/metrics/sales?oc_raw=1&format=json&start=2026-12-01&end=<12/23 or 1/1>
  breakdowns.sales_by_owner (the opportunity owner), and the same call with
  lead_source=Self Gen for the Self Gen count that is worth 2.
  Consultant sales windows start 2026-12-01.

Demo-only FMA: Ollie Calabrese sets inbound and 3PL appointments and does not
knock doors, so he is scored on demos alone (same $500, windows, and goals).
His demos come from the same demo_rate setter last name feed as every other FMA
(setter last name "Calabrese"). He is listed in DEMO_ONLY_FMAS and served by the
JSON config, never in the HTML shell. No other FMA's count changes.

Dates, countdowns, and the clock are America/Phoenix. The metric feeds cut
their days in America/New_York and ignore a timezone parameter (locked).
Rules live in christmas_contest_logic.txt.
"""

from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse


API_DIR = Path(__file__).resolve().parent
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from copilot.auth import (
    SETTINGS_ADMIN_ROLE,
    bloom_parent_origins,
    identity_from_bloom_bearer,
    identity_from_headers,
)
from copilot.bloom_frame import bloom_frame_script
from dashboard_nav import dashboard_nav_css, render_dashboard_nav


FRAME_ANCESTORS = (
    "frame-ancestors 'self' https://bloom.happyslr.com "
    "https://*.happyslr.com https://happy-solar-bloom-portal.vercel.app"
)
BLOOM_VIEW_ROLES = frozenset({"manager", "coach"})
TIMEZONE = "America/Phoenix"
METRICS_TIMEZONE = "America/New_York"
CONTEST_START = "2026-12-02"
SC_START = "2026-12-01"
DOOR_GOAL = 500
SELF_GEN_WEIGHT = 2

FMA_WEEKS = (
    {"id": "w1", "label": "Week 1", "start": "2026-12-02", "end": "2026-12-09", "demos": 5, "doors": DOOR_GOAL, "cash": 500},
    {"id": "w2", "label": "Week 2", "start": "2026-12-10", "end": "2026-12-16", "demos": 5, "doors": DOOR_GOAL, "cash": 500},
    {"id": "w3", "label": "Week 3", "start": "2026-12-17", "end": "2026-12-23", "demos": 4, "doors": DOOR_GOAL, "cash": 500},
)
DEMO_ONLY_FMAS = (
    {"name": "Ollie Calabrese", "setterLastName": "Calabrese"},
)
SC_GOALS = (
    {"id": "g1", "label": "9 sales by 12/23", "start": SC_START, "end": "2026-12-23", "sales": 9, "cash": 2000},
    {"id": "g2", "label": "12 sales by 1/1", "start": SC_START, "end": "2027-01-01", "sales": 12, "cash": 1000},
)

ROSTER_QUERY = (
    "/api/metrics/fma_weekly_review?oc_raw=1&format=json"
    f"&start={CONTEST_START}&end={FMA_WEEKS[-1]['end']}"
)


def demo_query(week: dict) -> str:
    return f"/api/metrics/demo_rate?oc_raw=1&format=json&start={week['start']}&end={week['end']}"


def sales_query(goal: dict, self_gen: bool = False) -> str:
    base = f"/api/metrics/sales?oc_raw=1&format=json&start={goal['start']}&end={goal['end']}"
    return base + "&lead_source=Self%20Gen" if self_gen else base


FEEDS = {
    "demos": {week["id"]: demo_query(week) for week in FMA_WEEKS},
    "roster": ROSTER_QUERY,
    "sales": {goal["id"]: sales_query(goal) for goal in SC_GOALS},
    "self_gen": {goal["id"]: sales_query(goal, True) for goal in SC_GOALS},
}


def logic_js() -> str:
    return API_DIR.joinpath("christmas_contest_logic.txt").read_text(encoding="utf-8")


def wants_json(path: str) -> bool:
    query = parse_qs(urlparse(path).query)
    return (query.get("format", [""])[0] or "").strip().lower() == "json"


def view_identity(headers):
    """Manager, coach, or settings basic auth. Closers stay unauthorized."""
    basic = identity_from_headers(headers)
    if basic is not None and basic.role == SETTINGS_ADMIN_ROLE:
        return basic
    bloom = identity_from_bloom_bearer(headers)
    if bloom is not None and bloom.role in BLOOM_VIEW_ROLES:
        return bloom
    return None


def contest_config() -> dict:
    """Auth-gated description of the contest. No people and no warehouse read."""
    return {
        "ok": True,
        "view": "christmas_contest",
        "timezone": TIMEZONE,
        "metrics_timezone": METRICS_TIMEZONE,
        "fma_weeks": [dict(week) for week in FMA_WEEKS],
        "demo_only_fmas": [dict(person) for person in DEMO_ONLY_FMAS],
        "solar_consultants": {
            "goals": [dict(goal) for goal in SC_GOALS],
            "self_gen_weight": SELF_GEN_WEIGHT,
        },
        "feeds": FEEDS,
    }


def _send(handler, status: int, body: bytes, content_type: str, cache_control: str, vary: str | None = None) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Cache-Control", cache_control)
    if vary:
        handler.send_header("Vary", vary)
    handler.send_header("Content-Security-Policy", FRAME_ANCESTORS)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def send_json(handler, status: int, payload: dict) -> None:
    _send(
        handler,
        status,
        json.dumps(payload).encode("utf-8"),
        "application/json; charset=utf-8",
        "private, max-age=300",
        "Authorization",
    )


def send_html(handler, html: str) -> None:
    _send(handler, 200, html.encode("utf-8"), "text/html; charset=utf-8", "no-store")


SMILE_SVG = (
    '<svg class="cc-smile" viewBox="0 0 36 36" aria-hidden="true" focusable="false">'
    '<circle cx="18" cy="18" r="15" fill="none" stroke="currentColor" stroke-width="2.2"/>'
    '<circle cx="13" cy="15" r="1.5" fill="currentColor"/>'
    '<circle cx="23" cy="15" r="1.5" fill="currentColor"/>'
    '<path d="M11 19.5c1.6 5 12.4 5 14 0" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/>'
    "</svg>"
)

TREE_SVG = (
    '<svg class="cc-tree" viewBox="0 0 120 160" aria-hidden="true" focusable="false">'
    '<path fill="currentColor" d="M60 6l30 44H74l26 36H78l30 44H12l30-44H20l26-36H30z"/>'
    '<circle cx="60" cy="12" r="7" fill="#e2b14a"/>'
    '<circle cx="46" cy="70" r="4.5" fill="#b81c1c"/><circle cx="74" cy="92" r="4.5" fill="#e2b14a"/>'
    '<circle cx="42" cy="108" r="4.5" fill="#e2b14a"/><circle cx="78" cy="52" r="4.5" fill="#b81c1c"/>'
    "</svg>"
)

SANTA_SVG = (
    '<svg class="cc-santa" viewBox="0 0 600 170" aria-hidden="true" focusable="false">'
    '<defs><linearGradient id="ccTrail" x1="0" x2="1" y1="0" y2="0">'
    '<stop offset="0" stop-color="#e2b14a" stop-opacity="0"/>'
    '<stop offset="1" stop-color="#e2b14a" stop-opacity="0.85"/></linearGradient></defs>'
    '<rect x="0" y="112" width="190" height="4" rx="2" fill="url(#ccTrail)"/>'
    '<g fill="#e2b14a"><path d="M40 90l4 8 8-4-6 8 8 4-9 1 2 9-7-6-6 7 1-9-9-2 8-5-5-8 8 3z" opacity="0.8"/>'
    '<path d="M120 76l3 6 6-3-4 6 6 3-7 1 2 7-5-5-5 5 1-7-7-1 6-4-4-6 6 2z" opacity="0.9"/></g>'
    '<g transform="translate(-250 0)">'
    # sleigh
    '<path d="M430 118h140c20 0 26-26 20-44l-4-12h-20l4 14h-120c-8 0-14 4-14 14z" fill="#b81c1c"/>'
    '<path d="M424 78c-12 0-18 8-14 18l8 22h18l-6-24z" fill="#b81c1c"/>'
    '<path d="M416 136h166c18 0 28-12 28-26" fill="none" stroke="#e2b14a" stroke-width="6" stroke-linecap="round"/>'
    '<path d="M450 118v18M520 118v18M570 118v18" stroke="#e2b14a" stroke-width="4"/>'
    '<path d="M430 112h138" stroke="#e2b14a" stroke-width="4"/>'
    # gift sack
    '<path d="M456 76c-6-22 6-38 20-38 16 0 24 18 16 38z" fill="#145a3c"/>'
    '<path d="M466 40c4-6 14-6 18 0" stroke="#e2b14a" stroke-width="4" fill="none" stroke-linecap="round"/>'
    # santa
    '<circle cx="526" cy="60" r="12" fill="#f4d3bd"/>'
    '<path d="M514 64c2 14 22 14 24 0z" fill="#ffffff"/>'
    '<circle cx="526" cy="62" r="3" fill="#f4d3bd"/>'
    '<path d="M512 56c0-18 8-26 18-26 4 0 8 2 10 6l12-4-6 12c2 4 2 8 0 12z" fill="#c8102e"/>'
    '<rect x="512" y="52" width="28" height="7" rx="3" fill="#ffffff"/>'
    '<circle cx="552" cy="40" r="5" fill="#ffffff"/>'
    '<path d="M510 74c0-6 8-10 16-10s16 4 16 10v26h-32z" fill="#c8102e"/>'
    '<rect x="510" y="86" width="32" height="5" fill="#10243f"/>'
    '<rect x="522" y="85" width="8" height="7" fill="#e2b14a"/>'
    '<circle cx="522" cy="58" r="1.6" fill="#10243f"/><circle cx="531" cy="58" r="1.6" fill="#10243f"/>'
    "</g>"
    '<path d="M344 106L380 100M438 100L478 102" fill="none" stroke="#e2b14a" stroke-width="3"/>'
    '<g transform="translate(170 0)">'
    # rear reindeer
    '<g class="cc-deer">'
    '<ellipse cx="238" cy="98" rx="30" ry="15" fill="#f7efe0"/>'
    '<path d="M258 90l16-22 10 6-12 26z" fill="#f7efe0"/>'
    '<circle cx="284" cy="66" r="11" fill="#f7efe0"/>'
    '<circle cx="294" cy="68" r="4.2" fill="#10243f"/><circle cx="286" cy="62" r="1.8" fill="#10243f"/>'
    '<path d="M280 56l-6-18m6 18l4-20m-4 20l-14-12" stroke="#e2b14a" stroke-width="3.4" fill="none" stroke-linecap="round"/>'
    '<g stroke="#f7efe0" stroke-width="5" stroke-linecap="round"><path d="M220 108l-12 24m26-24l-4 26m36-26l8 24m-20-24l2 26"/></g>'
    "</g>"
    # lead reindeer
    '<g class="cc-deer">'
    '<ellipse cx="338" cy="100" rx="30" ry="15" fill="#f7efe0"/>'
    '<path d="M358 92l16-22 10 6-12 26z" fill="#f7efe0"/>'
    '<circle cx="384" cy="68" r="11" fill="#f7efe0"/>'
    '<circle cx="394" cy="70" r="5" fill="#b81c1c"/><circle cx="386" cy="64" r="1.8" fill="#10243f"/>'
    '<path d="M380 58l-6-18m6 18l4-20m-4 20l-14-12" stroke="#e2b14a" stroke-width="3.4" fill="none" stroke-linecap="round"/>'
    '<g stroke="#f7efe0" stroke-width="5" stroke-linecap="round"><path d="M320 110l-12 24m26-24l-4 26m36-26l8 24m-20-24l2 26"/></g>'
    "</g>"
    "</g>"
    "</svg>"
)

HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Happy Solar · Christmas Competition</title>
  <style>
__NAV_CSS__
    body.oc-root { margin: 0; }
    .cc { --green: #145a3c; --green-deep: #0b2e20; --red: #b81c1c; --gold: #e2b14a; --cream: #f7efe0; --ink: #1b2430; box-sizing: border-box; color: var(--cream); font-family: "Avenir Next", "Segoe UI", sans-serif; }
    .cc * { box-sizing: border-box; }
    body.oc-root .wrap.cc { max-width: none; padding: 0 0 56px; min-height: 100vh; background: linear-gradient(180deg, #0b2e20 0%, #0f3d2b 46%, #0b2e20 100%); container-type: inline-size; container-name: cc; overflow-x: hidden; }
    .cc-hero { position: relative; overflow: hidden; padding: 54px 36px 40px; background: linear-gradient(180deg, #145a3c 0%, #0f4a31 70%, #0b2e20 100%); border-bottom: 8px solid var(--red); }
    .cc-lights { position: absolute; left: 0; right: 0; top: 0; height: 34px; display: flex; justify-content: space-between; padding: 0 10px; pointer-events: none; z-index: 2; }
    .cc-lights::before { content: ""; position: absolute; left: 0; right: 0; top: 6px; height: 2px; background: #07251a; }
    .cc-bulb { position: relative; display: block; width: 14px; height: 20px; margin-top: 8px; border-radius: 50% 50% 46% 46%; background: var(--c, #b81c1c); box-shadow: 0 0 12px 3px var(--c, #b81c1c); animation: cc-twinkle 2.4s ease-in-out infinite; animation-delay: calc(var(--i) * -0.37s); }
    .cc-bulb::before { content: ""; position: absolute; left: 3px; top: -6px; width: 8px; height: 7px; border-radius: 2px; background: #07251a; }
    .cc-bulb:nth-child(4n+1) { --c: #b81c1c; }
    .cc-bulb:nth-child(4n+2) { --c: #e2b14a; }
    .cc-bulb:nth-child(4n+3) { --c: #2fbf71; }
    .cc-bulb:nth-child(4n+4) { --c: #f7efe0; }
    @keyframes cc-twinkle { 0%, 100% { opacity: 1; } 50% { opacity: 0.45; } }
    .cc-tree { position: absolute; bottom: -6px; width: 150px; height: 200px; color: #0b2e20; opacity: 0.9; pointer-events: none; }
    .cc-tree.left { left: -10px; }
    .cc-tree.right { right: -10px; color: #1a7a4f; transform: scaleX(-1); }
    .cc-hero-top, .cc-hero-copy, .cc-prize-row { position: relative; z-index: 1; }
    .cc-hero-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; }
    .cc-brand { display: flex; align-items: center; gap: 10px; color: var(--gold); font-weight: 800; font-size: 22px; letter-spacing: -0.02em; }
    .cc-smile { width: 34px; height: 34px; }
    .cc-hero-copy { text-align: center; margin-top: 14px; }
    body.oc-root .cc-kicker { margin: 0; color: var(--gold); font-size: 15px; font-weight: 800; letter-spacing: 0.22em; text-transform: uppercase; }
    body.oc-root h1.cc-title { margin: 10px 0 0; font-family: Georgia, "Iowan Old Style", "Palatino Linotype", Palatino, serif; font-size: 76px; font-weight: 700; font-style: italic; line-height: 0.98; letter-spacing: -0.02em; color: #ffffff; text-shadow: 0 3px 0 rgba(7, 37, 26, 0.55); }
    body.oc-root h1.cc-title .cc-red { color: #ff5a4f; }
    .cc-sub { margin: 14px auto 0; max-width: 720px; color: #f7efe0; font-size: 20px; font-weight: 650; }
    .cc-prize-row { display: flex; justify-content: center; align-items: stretch; gap: 22px; flex-wrap: wrap; margin-top: 28px; }
    .cc-prize { width: min(100%, 400px); padding: 22px 22px; text-align: center; border-radius: 18px; border: 2px solid transparent; display: flex; flex-direction: column; gap: 6px; align-items: center; }
    .cc-prize-fma { background: var(--cream); color: var(--ink); border-top: 10px solid var(--red); }
    .cc-prize-sc { background: #10243f; color: var(--cream); border-color: var(--gold); border-top: 10px solid var(--gold); }
    .cc-prize-kicker { margin: 0; font-size: 14px; font-weight: 800; letter-spacing: 0.06em; }
    .cc-prize-fma .cc-prize-kicker { color: var(--green); }
    .cc-prize-sc .cc-prize-kicker { color: var(--gold); }
    .cc-prize-big { margin: 0; font-family: Georgia, "Iowan Old Style", Palatino, serif; font-size: 40px; font-weight: 700; line-height: 1; }
    .cc-prize-fma .cc-prize-big { color: var(--red); }
    .cc-prize-sc .cc-prize-big { color: var(--gold); }
    .cc-prize-line { margin: 0; font-size: 15px; font-weight: 700; }
    .cc-status, .cc-note { position: relative; z-index: 1; margin: 18px 28px 0; color: #d9e8df; font-size: 15px; font-weight: 650; }
    .cc-status.alert, .cc-note { color: #ffe08a; }
    .cc-section { position: relative; z-index: 1; padding: 26px 28px 0; }
    body.oc-root .cc-section h2 { margin: 0 0 6px; color: var(--gold); font-size: 28px; letter-spacing: -0.02em; }
    .cc-legend { margin: 0 0 14px; color: #d9e8df; font-size: 14px; font-weight: 650; }
    .cc-cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 18px; margin-bottom: 28px; }
    .cc-wcard { background: var(--cream); color: var(--ink); border-radius: 16px; padding: 16px 18px 16px; border-top: 8px solid var(--green); box-shadow: 0 6px 18px rgba(0, 0, 0, 0.25); }
    .cc-wcard:nth-child(odd) { border-top-color: var(--red); }
    .cc-wcard.is-live { box-shadow: 0 0 0 3px var(--gold), 0 6px 18px rgba(0, 0, 0, 0.3); }
    .cc-wcard.is-final { opacity: 0.88; }
    .cc-wcard h3 { margin: 0; font-size: 22px; color: var(--green); }
    .cc-wcard:nth-child(odd) h3 { color: var(--red); }
    .cc-wdates { margin: 2px 0 0; font-size: 14px; font-weight: 700; color: #4d5663; }
    .cc-wgoal { margin: 8px 0 0; font-size: 17px; font-weight: 800; }
    .cc-wcash { margin: 4px 0 0; font-family: Georgia, "Iowan Old Style", Palatino, serif; font-size: 40px; font-weight: 700; color: var(--green); line-height: 1; }
    .cc-wcard:nth-child(odd) .cc-wcash { color: var(--red); }
    .cc-wmeta { margin: 10px 0 0; display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px; align-items: center; }
    .cc-clock { font-variant-numeric: tabular-nums; font-size: 14px; font-weight: 800; color: var(--ink); background: #ece2cc; border-radius: 999px; padding: 5px 10px; }
    .cc-clock.is-live { background: var(--green); color: #ffffff; }
    .cc-earners { font-size: 13px; font-weight: 700; color: #4d5663; }
    .cc-list { display: flex; flex-direction: column; gap: 14px; }
    .cc-card { background: var(--cream); color: var(--ink); border-radius: 16px; padding: 14px 16px 14px; border-left: 8px solid var(--green); box-shadow: 0 4px 14px rgba(0, 0, 0, 0.22); }
    .cc-card.is-earner { border-left-color: var(--gold); }
    .cc-card-top { display: flex; justify-content: space-between; align-items: baseline; gap: 10px; flex-wrap: wrap; }
    body.oc-root .cc-card h3 { margin: 0; color: var(--ink); font-size: 21px; }
    .cc-detail { margin: 3px 0 0; color: #4d5663; font-size: 13px; }
    .cc-cash { flex: 0 0 auto; background: var(--green); color: #ffffff; font-size: 13px; font-weight: 800; letter-spacing: 0.04em; border-radius: 999px; padding: 4px 10px; }
    .cc-cash.is-zero { background: #e5ddc9; color: #4d5663; }
    .cc-weeks { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; margin-top: 12px; }
    .cc-goals { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; margin-top: 12px; }
    .cc-wk { border: 1px solid #d9cfb8; border-radius: 12px; padding: 10px 12px 12px; background: #fffaf0; }
    .cc-wk.state-earned { border-color: var(--green); background: #e6f3ea; }
    .cc-wk.state-on-pace { border-color: var(--gold); }
    .cc-wk.state-behind { border-color: #e0a3a3; background: #fdf1f1; }
    .cc-wk.state-missed { background: #eee8da; opacity: 0.85; }
    .cc-wk.state-upcoming { opacity: 0.72; }
    .cc-wk-top { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
    .cc-wk-top strong { font-size: 14px; }
    .cc-chip { flex: 0 0 auto; font-size: 11px; font-weight: 800; letter-spacing: 0.06em; text-transform: uppercase; border-radius: 999px; padding: 3px 8px; background: #e5ddc9; color: #4d5663; }
    .cc-chip.is-earned { background: var(--green); color: #ffffff; }
    .cc-chip.is-on-pace { background: var(--gold); color: #071526; }
    .cc-chip.is-behind { background: #f6d6d6; color: #8f1414; }
    .cc-chip.is-missed { background: #d9d2c0; color: #4d5663; }
    .cc-meter { margin-top: 8px; }
    .cc-meter-top { margin: 0; font-size: 13px; font-weight: 650; color: #3a4350; }
    .cc-meter-top b { font-size: 19px; color: var(--ink); }
    .cc-track { height: 10px; border-radius: 999px; background: #e3dac4; overflow: hidden; margin-top: 4px; }
    .cc-track i { display: block; height: 100%; background: linear-gradient(90deg, var(--green), #2fbf71); }
    .cc-meter.is-doors .cc-track i { background: linear-gradient(90deg, var(--red), #e2574c); }
    .cc-meter.is-met .cc-track i { background: var(--gold); }
    .cc-sub-line { margin: 6px 0 0; font-size: 12px; font-weight: 650; color: #4d5663; }
    .cc-empty { background: rgba(7, 37, 26, 0.7); border: 1px dashed #3d7a5b; border-radius: 16px; padding: 22px 16px; color: #ffe08a; font-weight: 700; }
    #asOf { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); }
    .cc-snow { position: fixed; inset: 0; overflow: hidden; pointer-events: none; z-index: 30; contain: strict; }
    .cc-flake { position: absolute; top: -14px; left: var(--x); width: var(--s); height: var(--s); border-radius: 50%; background: #ffffff; opacity: 0.85; box-shadow: 0 0 4px rgba(255, 255, 255, 0.9), 0 0 1px rgba(11, 46, 32, 0.5); animation: cc-fall var(--d) linear var(--delay) infinite; will-change: transform; }
    @keyframes cc-fall { 0% { transform: translate3d(0, 0, 0); } 50% { transform: translate3d(calc(var(--drift) * 0.5), 55vh, 0); } 100% { transform: translate3d(var(--drift), 112vh, 0); } }
    .cc-santa-layer { position: fixed; inset: 0; overflow: hidden; pointer-events: none; z-index: 40; contain: strict; }
    .cc-santa { position: absolute; left: 0; top: 22vh; width: 600px; height: 170px; opacity: 0; filter: drop-shadow(0 8px 12px rgba(7, 21, 38, 0.5)); will-change: transform, opacity; animation: cc-fly 6s cubic-bezier(0.35, 0.1, 0.55, 0.9) 0.4s 1 both; }
    @keyframes cc-fly {
      0% { transform: translate3d(-640px, 14vh, 0) rotate(-3deg); opacity: 0; }
      6% { opacity: 1; }
      50% { transform: translate3d(42vw, -4vh, 0) rotate(-5deg); }
      94% { opacity: 1; }
      100% { transform: translate3d(calc(100vw + 40px), -16vh, 0) rotate(-3deg); opacity: 0; }
    }
    @media (prefers-reduced-motion: reduce) {
      .cc-santa-layer, .cc-snow { display: none; }
      .cc-bulb { animation: none; }
    }
    @media (max-width: 900px) { .cc-weeks, .cc-goals { grid-template-columns: 1fr; } }
    @media (max-width: 480px) {
      .cc-santa { width: 340px; height: 96px; top: 16vh; }
      @keyframes cc-fly {
        0% { transform: translate3d(-360px, 10vh, 0) rotate(-3deg); opacity: 0; }
        6% { opacity: 1; }
        94% { opacity: 1; }
        100% { transform: translate3d(calc(100vw + 20px), -10vh, 0) rotate(-3deg); opacity: 0; }
      }
      .cc-tree { display: none; }
      .cc-bulb:nth-child(even) { display: none; }
      .cc-hero { padding: 48px 14px 26px; }
      body.oc-root h1.cc-title { font-size: 42px; }
      .cc-sub { font-size: 17px; }
      .cc-hero-top { flex-direction: column; align-items: center; }
      .cc-prize-big { font-size: 32px; }
      .cc-section { padding: 22px 14px 0; }
      .cc-status, .cc-note { margin: 16px 14px 0; }
    }
  </style>
</head>
<body data-oc-native-filters="1">
  __NAV_HTML__
  <div class="cc-snow" aria-hidden="true">__FLAKES__</div>
  <div class="cc-santa-layer" id="ccSantaLayer" aria-hidden="true">__SANTA__</div>
  <div class="wrap cc">
    <header class="cc-hero">
      <div class="cc-lights" aria-hidden="true">__BULBS__</div>
      __TREE_LEFT__
      __TREE_RIGHT__
      <div class="cc-hero-top">
        <div class="cc-brand">__SMILE__<span>Happy Solar</span></div>
      </div>
      <div class="cc-hero-copy">
        <p class="cc-kicker">Dec 2 – Jan 1</p>
        <h1 class="cc-title"><span class="cc-white">Christmas</span> <span class="cc-red">Competition</span></h1>
        <p class="cc-sub">Hit your numbers, earn Christmas cash.</p>
      </div>
      <div class="cc-prize-row">
        <article class="cc-prize cc-prize-fma">
          <p class="cc-prize-kicker">FMAs · 3 Weeks of Christmas</p>
          <p class="cc-prize-big">$500 · $500 · $500</p>
          <p class="cc-prize-line">5 demos, 500 doors in weeks 1 and 2. 4 demos, 500 doors in week 3.</p>
        </article>
        <article class="cc-prize cc-prize-sc">
          <p class="cc-prize-kicker">Solar Consultants · Self Gen worth 2</p>
          <p class="cc-prize-big">$2,000 + $1,000</p>
          <p class="cc-prize-line">9 sales by 12/23 earns $2,000. 12 sales by 1/1 earns an extra $1,000.</p>
        </article>
      </div>
    </header>
    <p id="ccStatus" class="cc-status" role="status">Loading the standings…</p>
    <p id="ccNote" class="cc-note" hidden></p>
    <section class="cc-section" aria-labelledby="ccFmaTitle">
      <h2 id="ccFmaTitle">FMAs: 3 Weeks of Christmas</h2>
      <p class="cc-legend">Each week pays when you hit both the demo goal and the door goal. Demos are FMAs only.</p>
      <div id="ccWeekCards" class="cc-cards"></div>
      <div id="ccFmas" class="cc-list"></div>
    </section>
    <section class="cc-section" aria-labelledby="ccScTitle">
      <h2 id="ccScTitle">Solar Consultants</h2>
      <p class="cc-legend">Sales by opportunity owner, from 12/1. A Self Gen sale counts twice.</p>
      <div id="ccGoalCards" class="cc-cards"></div>
      <div id="ccClosers" class="cc-list"></div>
    </section>
    <p class="cc-note" id="ccFoot">Dates and countdowns use Phoenix time. Counts come from the locked reporting feeds, which cut each day in Eastern time. One demo per contact, One Leggers do not count, and the Sweeper/Rehash exception applies. Credit goes to the setter.</p>
    <p id="asOf">Christmas Competition</p>
  </div>
  <script>
    (function () {
      var CC = (function () {
__LOGIC_JS__
        return ChristmasContest;
      })();
      (function flyOnce() {
        var layer = document.getElementById("ccSantaLayer");
        if (!layer) return;
        var reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
        var santa = layer.querySelector(".cc-santa");
        if (reduced || !santa) { layer.remove(); return; }
        var done = function () { if (layer.parentNode) layer.parentNode.removeChild(layer); };
        santa.addEventListener("animationend", done);
        window.setTimeout(done, 9000);
      })();
      var bloomParents = new Set(__BLOOM_ORIGINS__);
      var FEEDS = __FEEDS__;
      var statusNode = document.getElementById("ccStatus");
      var authToken = "";
      var state = { today: "", fmas: null, closers: null };

      function esc(value) {
        return String(value == null ? "" : value).replace(/[&<>"']/g, function (ch) {
          return {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[ch];
        });
      }

__BLOOM_FRAME__

      function rememberToken(data) {
        if (!data || data.type !== "happy-solar-goose" || data.action !== "token") return "";
        if (typeof data.token !== "string") return "";
        var token = data.token;
        if (token.length < 20 || token.length > 4000 || token.indexOf(" ") !== -1 || token.indexOf(".") < 1) return "";
        return token;
      }

      function requestBloomToken() {
        var targets = bloomFrameTargets();
        if (!targets.length) return Promise.resolve("");
        return new Promise(function (resolve) {
          var timer = window.setTimeout(function () {
            window.removeEventListener("message", onMessage);
            resolve("");
          }, 2500);
          function onMessage(event) {
            if (!bloomParents.has(event.origin)) return;
            var data = event.data;
            if (data && data.type === "happy-solar-goose" && data.action === "token-unavailable") {
              window.clearTimeout(timer);
              window.removeEventListener("message", onMessage);
              resolve("");
              return;
            }
            var token = rememberToken(data);
            if (!token) return;
            window.clearTimeout(timer);
            window.removeEventListener("message", onMessage);
            resolve(token);
          }
          window.addEventListener("message", onMessage);
          targets.forEach(function (origin) {
            window.parent.postMessage({ type: "happy-solar-goose", action: "request-token" }, origin);
          });
        });
      }

      function phxToday() {
        try {
          return new Intl.DateTimeFormat("en-CA", { timeZone: "America/Phoenix", year: "numeric", month: "2-digit", day: "2-digit" }).format(new Date());
        } catch (err) {
          return "";
        }
      }

      function phxClock() {
        try {
          return new Intl.DateTimeFormat("en-US", { timeZone: "America/Phoenix", weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit", second: "2-digit" }).format(new Date());
        } catch (err) {
          return "";
        }
      }

      function md(ymd) {
        return String(+ymd.slice(5, 7)) + "/" + String(+ymd.slice(8, 10));
      }

      function range(r) {
        return md(r.start) + "–" + md(r.end);
      }

      function money(n) {
        return "$" + Number(n).toLocaleString("en-US");
      }

      function setStatus(text, alert) {
        statusNode.textContent = text;
        statusNode.classList.toggle("alert", Boolean(alert));
      }

      function emptyBox(message) {
        return '<div class="cc-empty">' + esc(message) + "</div>";
      }

      function pct(m) {
        return Math.max(0, Math.min(100, Math.round((m.progress || 0) * 100)));
      }

      var STATE_TEXT = { earned: "Earned", met: "Qualified", "on-pace": "On pace", behind: "Behind pace", missed: "Missed", upcoming: "Upcoming", unknown: "No data" };

      function chip(stateName, label) {
        return '<span class="cc-chip is-' + esc(stateName) + '">' + esc(label || STATE_TEXT[stateName] || stateName) + "</span>";
      }

      function meter(m, noun, kind) {
        var total = m.total == null ? "n/a" : m.total;
        var cls = "cc-meter" + (kind === "doors" ? " is-doors" : "") + (m.met ? " is-met" : "");
        return '<div class="' + cls + '"><p class="cc-meter-top"><b>' + esc(total) + "</b> of " + esc(m.goal) + " " + esc(noun) + (m.met ? " ✓" : "") + "</p>" +
          '<div class="cc-track" role="img" aria-label="' + esc(m.ofLabel + " " + noun) + '"><i style="width:' + pct(m) + '%"></i></div></div>';
      }

      function weekBlock(w) {
        var label = w.state === "upcoming" ? "Starts " + md(CC.FMA_WEEKS.filter(function (x) { return x.id === w.id; })[0].start) : null;
        var pace = "";
        if (w.status === "live" && w.state !== "earned") {
          var left = w.demos.length - w.demos.elapsed;
          var doorsLeft = w.doors ? ", " + esc(Math.max(0, w.doors.remaining || 0)) + " doors" : "";
          pace = '<p class="cc-sub-line">' + esc(Math.max(0, w.demos.remaining || 0)) + " " + CC.countUnit(w.demos.remaining, "demo", "demos") + doorsLeft + " to go · " + esc(left) + " " + CC.countUnit(left, "day", "days") + " left</p>";
        }
        return '<div class="cc-wk state-' + esc(w.state) + '"><div class="cc-wk-top"><strong>' + esc(w.label) + (w.state === "earned" ? " · " + esc(money(w.cash)) : "") + "</strong>" + chip(w.state, label) + "</div>" +
          meter(w.demos, CC.countUnit(w.demos.goal, "demo", "demos"), "demos") + (w.doors ? meter(w.doors, "doors", "doors") : "") + pace + "</div>";
      }

      function fmaCard(person) {
        var detail = person.sharedNames && person.sharedNames.length > 1 ? '<p class="cc-detail">Shared last name: ' + esc(person.sharedNames.join(", ")) + "</p>" : "";
        if (person.demoOnly) detail += '<p class="cc-detail">Scored on demos only. Sets inbound and 3PL appointments.</p>';
        var cash = person.earnedCash > 0
          ? '<span class="cc-cash">' + esc(money(person.earnedCash)) + " earned</span>"
          : '<span class="cc-cash is-zero">$0 so far</span>';
        return '<article class="cc-card' + (person.earnedCash > 0 ? " is-earner" : "") + '">' +
          '<div class="cc-card-top"><h3>' + esc(person.name) + "</h3>" + cash + "</div>" + detail +
          '<div class="cc-weeks">' + person.weeks.map(weekBlock).join("") + "</div></article>";
      }

      function goalBlock(g) {
        var gen = g.selfGenKnown ? g.selfGen : 0;
        var line = g.plain == null ? "Sales did not load." : esc(g.plain) + " " + CC.countUnit(g.plain, "sale", "sales") + (g.selfGenKnown ? " + " + esc(gen) + " Self Gen counted twice" : "");
        var pace = "";
        if (g.status === "live" && !g.met) {
          var left = g.length - g.elapsed;
          pace = '<p class="cc-sub-line">' + esc(g.remaining) + " to go · " + esc(left) + " " + CC.countUnit(left, "day", "days") + " left</p>";
        }
        var stateName = g.state;
        var text = g.met ? "Qualified" : null;
        return '<div class="cc-wk state-' + esc(g.met ? "earned" : stateName) + '"><div class="cc-wk-top"><strong>' + esc(g.label) + " · " + esc(money(g.cash)) + "</strong>" + chip(g.met ? "earned" : stateName, text) + "</div>" +
          meter(g, "sales", "sales") + '<p class="cc-sub-line">' + line + "</p>" + pace + "</div>";
      }

      function closerCard(person) {
        var cash = person.earnedCash > 0
          ? '<span class="cc-cash">' + esc(money(person.earnedCash)) + " earned</span>"
          : '<span class="cc-cash is-zero">$0 so far</span>';
        var breakdown = CC.closerBreakdown(person);
        var detail = breakdown ? '<p class="cc-detail">' + esc(breakdown) + "</p>" : "";
        return '<article class="cc-card' + (person.earnedCash > 0 ? " is-earner" : "") + '">' +
          '<div class="cc-card-top"><h3>' + esc(person.name) + "</h3>" + cash + "</div>" +
          detail +
          '<div class="cc-goals">' + person.goals.map(goalBlock).join("") + "</div></article>";
      }

      function clockHtml(r, id) {
        return '<span class="cc-clock" data-cc-range="' + esc(id) + '">--</span>';
      }

      function weekCards(board) {
        var today = state.today;
        return CC.FMA_WEEKS.map(function (w) {
          var status = CC.rangeStatus(w, today);
          var summary = board && board.weeks ? board.weeks.filter(function (x) { return x.id === w.id; })[0] : null;
          var earners = summary && status !== "upcoming" ? summary.earners + " " + CC.countUnit(summary.earners, "FMA", "FMAs") + " earned" + (status === "live" ? " so far" : "") : "";
          return '<article class="cc-wcard is-' + esc(status) + '"><h3>' + esc(w.label) + '</h3><p class="cc-wdates">' + esc(range(w)) + "</p>" +
            '<p class="cc-wgoal">' + esc(w.demos) + " " + CC.countUnit(w.demos, "demo", "demos") + ", " + esc(w.doors) + ' doors</p><p class="cc-wcash">' + esc(money(w.cash)) + "</p>" +
            '<div class="cc-wmeta">' + clockHtml(w, w.id) + '<span class="cc-earners">' + esc(earners) + "</span></div></article>";
        }).join("");
      }

      function goalCards(board) {
        var today = state.today;
        return CC.SC_GOALS.map(function (g, idx) {
          var status = CC.rangeStatus(g, today);
          var count = 0;
          if (board && board.people) board.people.forEach(function (p) { if (p.goals[idx].met) count += 1; });
          var earners = board && status !== "upcoming" ? count + " " + CC.countUnit(count, "consultant", "consultants") + " qualified" : "";
          return '<article class="cc-wcard is-' + esc(status) + '"><h3>' + esc(g.sales + " sales by " + md(g.end)) + '</h3><p class="cc-wdates">' + esc(range(g)) + "</p>" +
            '<p class="cc-wgoal">' + (idx === 1 ? "Extra " : "") + "Self Gen worth 2</p>" + '<p class="cc-wcash">' + esc(money(g.cash)) + "</p>" +
            '<div class="cc-wmeta">' + clockHtml(g, g.id) + '<span class="cc-earners">' + esc(earners) + "</span></div></article>";
        }).join("");
      }

      var RANGES = {};
      CC.FMA_WEEKS.concat(CC.SC_GOALS).forEach(function (r) { RANGES[r.id] = r; });

      function tick() {
        var now = Date.now();
        Array.prototype.forEach.call(document.querySelectorAll("[data-cc-range]"), function (node) {
          var r = RANGES[node.getAttribute("data-cc-range")];
          if (!r) return;
          var c = CC.countdown(r, now);
          node.classList.toggle("is-live", c.kind === "ends");
          if (c.kind === "starts") node.textContent = "Starts in " + CC.formatClock(c.ms);
          else if (c.kind === "ends") node.textContent = "Ends in " + CC.formatClock(c.ms);
          else if (c.kind === "final") node.textContent = "Final";
          else node.textContent = "--";
        });
        var today = phxToday();
        if (state.today && today && today !== state.today && authToken) {
          state.today = today;
          load();
        }
      }

      function renderBoards(missing) {
        document.getElementById("ccWeekCards").innerHTML = weekCards(state.fmas);
        document.getElementById("ccGoalCards").innerHTML = goalCards(state.closers);
        var fmas = state.fmas;
        var closers = state.closers;
        var fmaNode = document.getElementById("ccFmas");
        var scNode = document.getElementById("ccClosers");
        if (missing.fmas) fmaNode.innerHTML = emptyBox(missing.fmas);
        else if (!fmas || !fmas.people.length) fmaNode.innerHTML = emptyBox("No FMA demos or doors in the contest yet.");
        else fmaNode.innerHTML = fmas.people.map(fmaCard).join("");
        if (missing.closers) scNode.innerHTML = emptyBox(missing.closers);
        else if (!closers || !closers.people.length) scNode.innerHTML = emptyBox("No Solar Consultant sales in the contest yet.");
        else scNode.innerHTML = closers.people.map(closerCard).join("");
        tick();
      }

      function getJson(url) {
        return fetch(url, {
          headers: { Authorization: "Bearer " + authToken, Accept: "application/json" },
          cache: "no-store"
        }).then(function (response) {
          if (!response.ok) {
            return { ok: false, status: response.status };
          }
          return response.json().then(function (data) {
            return { ok: true, data: data };
          }, function () {
            return { ok: false, status: "not-json" };
          });
        }, function () {
          return { ok: false, status: "unavailable" };
        });
      }

      function reasonText(label, result) {
        var status = result && result.status != null ? String(result.status) : "missing";
        return label + " did not load (" + status + "). No counts to show.";
      }

      function mapObject(value) {
        if (!value || typeof value !== "object" || Array.isArray(value)) return null;
        return value;
      }

      async function load() {
        state.today = phxToday();
        setStatus("Loading the standings…", false);
        var noteNode = document.getElementById("ccNote");
        noteNode.hidden = true;
        noteNode.textContent = "";
        state.fmas = null;
        state.closers = null;
        renderBoards({ fmas: "Loading the standings…", closers: "Loading the standings…" });
        var token = await requestBloomToken();
        if (!token) {
          setStatus("Sign in through Bloom Data Center.", true);
          document.getElementById("asOf").textContent = "Sign in required";
          renderBoards({ fmas: "Sign in through Bloom Data Center.", closers: "Sign in through Bloom Data Center." });
          return;
        }
        authToken = token;
        var gate = await getJson("/api/christmas_contest?format=json");
        if (!gate.ok) {
          var locked = gate.status === 401 ? "Sign in through Bloom Data Center." : reasonText("Christmas Competition", gate);
          setStatus(locked, true);
          document.getElementById("asOf").textContent = "Sign in required";
          renderBoards({ fmas: locked, closers: locked });
          return;
        }
        var today = state.today;
        var jobs = [];
        var demoJobs = {};
        CC.FMA_WEEKS.forEach(function (w) {
          if (CC.rangeStatus(w, today) === "upcoming") { demoJobs[w.id] = Promise.resolve({ ok: true, data: { breakdowns: { sit_by_setter_last_name: {} } } }); return; }
          demoJobs[w.id] = getJson(FEEDS.demos[w.id]);
        });
        var rosterJob = getJson(FEEDS.roster);
        var salesJobs = {};
        var genJobs = {};
        CC.SC_GOALS.forEach(function (g) {
          salesJobs[g.id] = getJson(FEEDS.sales[g.id]);
          genJobs[g.id] = getJson(FEEDS.self_gen[g.id]);
        });
        var problems = [];
        var demosByWeek = {};
        for (var i = 0; i < CC.FMA_WEEKS.length; i++) {
          var w = CC.FMA_WEEKS[i];
          var res = await demoJobs[w.id];
          var map = res.ok ? mapObject(res.data && res.data.breakdowns && res.data.breakdowns.sit_by_setter_last_name) : null;
          demosByWeek[w.id] = map;
          if (!map) problems.push(w.label + " demos did not load (" + (res.ok ? "missing" : res.status) + ").");
        }
        var rosterRes = await rosterJob;
        var roster = [];
        var rosterUnavailable = !rosterRes.ok || !rosterRes.data || !Array.isArray(rosterRes.data.people);
        if (!rosterUnavailable) {
          roster = rosterRes.data.people.map(function (row) {
            return { name: row && (row.display_name || ""), setterLastName: row && (row.ghl_setter_last_name || ""), personKey: row && (row.person_key || ""), daily: (row && row.daily) || {} };
          }).filter(function (row) { return row.name; });
          if (!roster.length) rosterUnavailable = true;
        }
        if (rosterUnavailable) problems.push("The FMA roster and door counts did not load. Demos are FMAs only, so no FMA counts to show.");
        var sales = {};
        var selfGen = {};
        for (var j = 0; j < CC.SC_GOALS.length; j++) {
          var g = CC.SC_GOALS[j];
          var sres = await salesJobs[g.id];
          var gres = await genJobs[g.id];
          sales[g.id] = sres.ok ? mapObject(sres.data && sres.data.breakdowns && sres.data.breakdowns.sales_by_owner) : null;
          selfGen[g.id] = gres.ok ? mapObject(gres.data && gres.data.breakdowns && gres.data.breakdowns.sales_by_owner) : null;
          if (!sales[g.id]) problems.push("Sales for " + g.label + " did not load (" + (sres.ok ? "missing" : sres.status) + ").");
          else if (!selfGen[g.id]) problems.push("Self Gen sales for " + g.label + " did not load, so Self Gen shows as one sale for now.");
        }
        var demoOnly = gate.data && Array.isArray(gate.data.demo_only_fmas) ? gate.data.demo_only_fmas : [];
        state.fmas = CC.buildFmas({ today: today, demosByWeek: demosByWeek, roster: roster, rosterUnavailable: rosterUnavailable, demoOnly: demoOnly });
        state.closers = CC.buildClosers({ today: today, sales: sales, selfGen: selfGen });
        var missing = {
          fmas: rosterUnavailable ? "The FMA roster and door counts did not load. Demos are FMAs only, so no FMA counts to show." : "",
          closers: !sales.g1 && !sales.g2 ? "Sales did not load. No counts to show." : ""
        };
        renderBoards(missing);
        if (problems.length) setStatus(problems.join(" "), true);
        else setStatus(state.fmas.people.length + " FMAs and " + state.closers.people.length + " Solar Consultants on the board.", false);
        document.getElementById("asOf").textContent = "Updated " + phxClock() + " Phoenix time";
      }

      window.hsOpsReload = load;
      state.today = phxToday();
      renderBoards({ fmas: "Loading the standings…", closers: "Loading the standings…" });
      window.setInterval(tick, 1000);
      load();
    })();
  </script>
</body>
</html>
"""


def snow_flakes(count: int = 46) -> str:
    flakes = []
    for i in range(count):
        x = (i * 37) % 100 + (i % 3) * 0.7
        size = 3 + (i * 5) % 6
        duration = 9 + (i * 7) % 11
        delay = -((i * 13) % 17)
        drift = ((i * 11) % 80) - 40
        flakes.append(
            f'<i class="cc-flake" style="--x:{x:.1f}%;--s:{size}px;--d:{duration}s;--delay:{delay}s;--drift:{drift}px"></i>'
        )
    return "".join(flakes)


def light_bulbs(count: int = 30) -> str:
    return "".join(f'<i class="cc-bulb" style="--i:{i}"></i>' for i in range(count))


def render_page() -> str:
    logic = logic_js().replace("</", "<\\/")
    origins = json.dumps(bloom_parent_origins())
    frame = bloom_frame_script(indent="      ")
    page = (
        HTML.replace("__NAV_CSS__", dashboard_nav_css())
        .replace("__NAV_HTML__", render_dashboard_nav("christmas_contest"))
        .replace("__BLOOM_ORIGINS__", origins)
        .replace("__BLOOM_FRAME__", frame)
        .replace("__LOGIC_JS__", logic)
        .replace("__FEEDS__", json.dumps(FEEDS))
        .replace("__SANTA__", SANTA_SVG)
        .replace("__SMILE__", SMILE_SVG)
        .replace("__FLAKES__", snow_flakes())
        .replace("__BULBS__", light_bulbs())
        .replace("__TREE_LEFT__", TREE_SVG.replace('class="cc-tree"', 'class="cc-tree left"', 1))
        .replace("__TREE_RIGHT__", TREE_SVG.replace('class="cc-tree"', 'class="cc-tree right"', 1))
    )
    return page


class handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        return

    def do_GET(self) -> None:
        if not wants_json(self.path):
            send_html(self, render_page())
            return
        if view_identity(self.headers) is None:
            send_json(self, 401, {"ok": False, "error": "unauthorized"})
            return
        send_json(self, 200, contest_config())


Handler = handler
