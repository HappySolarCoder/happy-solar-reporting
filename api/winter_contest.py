# -*- coding: utf-8 -*-

"""GET /api/winter_contest

Winter Contest leaderboard for Bloom Data Center Other. Top demos (setters)
and top sales (closers) for a Caribbean trip. Window 2026-11-23 through
2027-02-23 inclusive, America/New_York.

The HTML shell has no people and no counts. It asks the Bloom parent for a
Goose token, then checks GET /api/winter_contest?format=json. JSON auth is
the EmPower+ Portal gate: settings basic auth, or a Bloom bearer whose role
is manager or coach. Closers stay unauthorized. This module does not read
Firestore. After the JSON gate, the browser reads the locked metric feeds:

- /api/metrics/demo_rate?oc_raw=1&format=json&start=2026-11-23&end=2027-02-23
  breakdowns.sit_by_setter_last_name from build_payload()
- /api/metrics/sales?oc_raw=1&format=json&start=2026-11-23&end=2027-02-23
  breakdowns.sales_by_owner from compute_sales()
- /api/metrics/fma_weekly_review?oc_raw=1&format=json&start=<today NY>&end=<today NY>
  people[].display_name and people[].ghl_setter_last_name

Pace rules live in winter_contest_logic.txt. Window totals are not adjusted.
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
WINDOW_START = "2026-11-23"
WINDOW_END = "2027-02-23"
TIMEZONE = "America/New_York"
SETTER_GOAL = 39
CLOSER_GOAL = 33
SETTER_MONTHLY = 13
CLOSER_MONTHLY = 11

DEMO_QUERY = f"/api/metrics/demo_rate?oc_raw=1&format=json&start={WINDOW_START}&end={WINDOW_END}"
SALES_QUERY = f"/api/metrics/sales?oc_raw=1&format=json&start={WINDOW_START}&end={WINDOW_END}"


def logic_js() -> str:
    return API_DIR.joinpath("winter_contest_logic.txt").read_text(encoding="utf-8")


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
    """Auth-gated description of the window. No people and no warehouse read."""
    return {
        "ok": True,
        "view": "winter_contest",
        "timezone": TIMEZONE,
        "window": {"start": WINDOW_START, "end": WINDOW_END, "inclusive": True},
        "qualify": {
            "setters": {"demos": SETTER_GOAL, "average_per_31_days": SETTER_MONTHLY},
            "closers": {"sales": CLOSER_GOAL, "average_per_31_days": CLOSER_MONTHLY},
        },
        "bonuses_applied": False,
        "demos_query": DEMO_QUERY,
        "sales_query": SALES_QUERY,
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
    '<svg class="wc-smile" viewBox="0 0 36 36" aria-hidden="true" focusable="false">'
    '<circle cx="18" cy="18" r="15" fill="none" stroke="currentColor" stroke-width="2.2"/>'
    '<circle cx="13" cy="15" r="1.5" fill="currentColor"/>'
    '<circle cx="23" cy="15" r="1.5" fill="currentColor"/>'
    '<path d="M11 19.5c1.6 5 12.4 5 14 0" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/>'
    "</svg>"
)

PALM_SVG = (
    '<svg class="wc-palm" viewBox="0 0 160 220" aria-hidden="true" focusable="false">'
    '<path d="M78 214c-2-52 4-96 14-138" stroke="currentColor" stroke-width="7" fill="none" stroke-linecap="round"/>'
    '<path fill="currentColor" d="M92 78c-18-28-52-36-84-22 28 2 50 14 62 32z"/>'
    '<path fill="currentColor" d="M92 78c6-32 30-54 62-56-22 14-36 34-40 56z"/>'
    '<path fill="currentColor" d="M92 78c-30-8-60 6-76 30 22-10 46-16 68-10z"/>'
    '<path fill="currentColor" d="M92 78c24-16 54-12 68 6-22-4-44-2-62 8z"/>'
    '<path fill="currentColor" d="M92 78c-8-28-2-54 16-70-6 22-6 46-8 68z"/>'
    "</svg>"
)

SUN_SVG = (
    '<svg class="wc-sun" viewBox="0 0 120 120" aria-hidden="true" focusable="false">'
    '<circle cx="60" cy="60" r="22" fill="currentColor"/>'
    '<g stroke="currentColor" stroke-width="4" stroke-linecap="round">'
    '<path d="M60 8v16M60 96v16M8 60h16M96 60h16M22 22l12 12M86 86l12 12M98 22L86 34M34 86L22 98"/>'
    "</g></svg>"
)

PLANE_SVG = (
    '<svg class="wc-plane" viewBox="0 0 320 90" aria-hidden="true" focusable="false">'
    '<defs><linearGradient id="wcTrail" x1="0" x2="1" y1="0" y2="0">'
    '<stop offset="0" stop-color="#e2b14a" stop-opacity="0"/>'
    '<stop offset="1" stop-color="#e2b14a" stop-opacity="0.75"/></linearGradient></defs>'
    '<rect x="0" y="43" width="190" height="4" rx="2" fill="url(#wcTrail)"/>'
    '<g fill="#e2b14a">'
    '<path d="M196 45c0-7 8-12 24-12h46c18 0 40 5 48 12-8 7-30 12-48 12h-46c-16 0-24-5-24-12z"/>'
    '<path d="M236 38L206 8h18l42 30z"/>'
    '<path d="M236 52L206 82h18l42-30z"/>'
    '<path d="M204 40l-14-20h13l16 20z"/>'
    "</g>"
    '<ellipse cx="288" cy="43" rx="9" ry="4" fill="#071526"/>'
    "</svg>"
)


HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Happy Solar — Winter Contest</title>
  <style>
__NAV_CSS__
    body.oc-root { margin: 0; }
    .wc { --gold: #e2b14a; --gold-ink: #071526; --sea: #1aa6b8; --foam: #f4efe2; box-sizing: border-box; color: var(--foam); font-family: "Avenir Next", "Segoe UI", sans-serif; }
    .wc * { box-sizing: border-box; }
    body.oc-root .wrap.wc { max-width: none; padding: 0 0 48px; background: #071526; min-height: 100vh; container-type: inline-size; container-name: wc; }
    .wc-hero {
      position: relative;
      overflow: hidden;
      min-height: 760px;
      padding: 28px 36px 46px;
      background:
        radial-gradient(circle at 78% 108%, rgba(26, 166, 184, 0.45) 0 16%, rgba(26, 166, 184, 0) 17%),
        radial-gradient(circle at 12% 100%, rgba(14, 120, 132, 0.4) 0 12%, rgba(14, 120, 132, 0) 13%),
        linear-gradient(180deg, #071526 0%, #0c2344 58%, #0e3c55 100%);
    }
    .wc-sun { position: absolute; right: 28px; top: 96px; width: 180px; height: 180px; color: #e2b14a; opacity: 1; pointer-events: none; z-index: 0; }
    .wc-palm { position: absolute; bottom: -8px; width: 210px; height: 280px; color: #0e6e78; opacity: 0.95; }
    .wc-palm.left { left: -20px; transform: scaleX(-1); }
    .wc-palm.right { right: -12px; color: #1493a4; }
    .wc-hero-top, .wc-hero-copy, .wc-qualify { position: relative; z-index: 1; }
    .wc-hero-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; }
    .wc-brand { display: flex; align-items: center; gap: 10px; color: var(--gold); font-weight: 800; font-size: 22px; letter-spacing: -0.02em; }
    .wc-smile { width: 34px; height: 34px; }
    .wc-conference { margin: 8px 0 0; color: #d5deea; font-size: 12px; font-weight: 700; letter-spacing: 0.16em; text-transform: uppercase; text-align: right; }
    .wc-hero-copy { text-align: center; margin-top: 18px; }
    body.oc-root .wc-kicker { margin: 0; color: var(--gold); font-size: 15px; font-weight: 800; letter-spacing: 0.22em; text-transform: uppercase; }
    body.oc-root h1.wc-title { margin: 10px 0 0; font-family: Georgia, "Iowan Old Style", "Palatino Linotype", Palatino, serif; font-size: 84px; font-weight: 650; font-style: italic; line-height: 0.95; letter-spacing: -0.02em; color: #ffffff; }
    body.oc-root h1.wc-title .wc-contest { color: var(--gold); }
    .wc-sub { margin: 14px auto 0; max-width: 720px; color: #f7f4ea; font-size: 20px; font-weight: 650; }
    .wc-qualify { display: flex; justify-content: center; align-items: stretch; gap: 22px; flex-wrap: wrap; margin-top: 28px; }
    .wc-box { width: min(100%, 400px); min-height: 367px; padding: 28px 24px; text-align: center; display: flex; flex-direction: column; justify-content: space-evenly; align-items: center; border: 2px solid transparent; }
    .wc-box-setters { background: var(--gold); color: var(--gold-ink); }
    .wc-box-closers { background: #10243f; color: #f7f4ea; border-color: #e2b14a; }
    .wc-box-kicker { margin: 0; font-size: 13px; font-weight: 800; letter-spacing: 0.14em; text-transform: uppercase; }
    .wc-box-setters .wc-box-kicker { color: #10233f; }
    .wc-box-closers .wc-box-kicker { color: var(--gold); }
    .wc-box-num { margin: 0; font-family: Georgia, "Iowan Old Style", Palatino, serif; font-size: 92px; font-weight: 700; line-height: 0.9; }
    .wc-box-setters .wc-box-num { color: #071526; }
    .wc-box-closers .wc-box-num { color: var(--gold); }
    .wc-box-line { margin: 0; font-size: 16px; font-weight: 750; }
    .wc-box-total { margin: 0; font-size: 15px; font-weight: 650; }
    .wc-box-closers .wc-box-total { color: #c5d0de; }
    .wc-extra { position: relative; z-index: 1; width: min(100%, 822px); margin: 22px auto 0; padding: 16px 24px; text-align: center; border: 2px solid #e2b14a; background: rgba(16, 36, 63, 0.92); color: #f7f4ea; }
    .wc-extra-kicker { margin: 0; color: var(--gold); font-size: 13px; font-weight: 800; letter-spacing: 0.14em; text-transform: uppercase; }
    .wc-extra-line { margin: 8px 0 0; font-family: Georgia, "Iowan Old Style", Palatino, serif; font-size: 26px; font-weight: 700; line-height: 1.2; }
    .wc-extra-chunk { white-space: nowrap; }
    .wc-extra-line b { color: var(--gold); }
    .wc-extra-note { margin: 8px 0 0; color: #c5d0de; font-size: 14px; font-weight: 650; }
    .wc-status, .wc-note { position: relative; z-index: 1; margin: 18px 28px 0; color: #d5deea; font-size: 15px; font-weight: 650; }
    .wc-status.alert, .wc-note { color: #ffe08a; }
    .wc-boards { position: relative; z-index: 1; display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 22px; padding: 8px 28px 0; }
    body.oc-root .wc-boards h2 { margin: 0 0 6px; color: var(--gold); font-size: 28px; letter-spacing: -0.02em; }
    .wc-legend { margin: 0 0 12px; color: #c5d0de; font-size: 14px; font-weight: 650; }
    .wc-list { display: flex; flex-direction: column; gap: 12px; }
    .wc-card { background: #10243f; border: 1px solid #2c5270; border-radius: 16px; padding: 14px 16px 12px; }
    .wc-card.is-qualified { border-color: #e2b14a; box-shadow: inset 0 0 0 1px #e2b14a; }
    .wc-card-top { display: flex; justify-content: space-between; align-items: baseline; gap: 10px; }
    body.oc-root .wc-card h3 { margin: 0; color: #ffffff; font-size: 20px; }
    .wc-mark { flex: 0 0 auto; background: var(--gold); color: #071526; font-size: 12px; font-weight: 800; letter-spacing: 0.08em; text-transform: uppercase; border-radius: 999px; padding: 4px 8px; }
    .wc-detail { margin: 4px 0 0; color: #c5d0de; font-size: 13px; }
    .wc-total { margin: 8px 0 0; color: #f7f4ea; font-size: 15px; }
    .wc-total b { font-size: 28px; color: var(--gold); }
    .wc-track { height: 12px; border-radius: 999px; background: #071526; overflow: hidden; margin-top: 8px; }
    .wc-track i { display: block; height: 100%; background: linear-gradient(90deg, #1493a4, var(--gold)); }
    .wc-of, .wc-avg { margin: 6px 0 0; color: #d5deea; font-size: 14px; font-weight: 650; }
    .wc-empty { background: rgba(7, 21, 38, 0.72); border: 1px dashed #2c5270; border-radius: 16px; padding: 22px 16px; color: #ffe08a; font-weight: 700; }
    #asOf { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); }
    .wc-plane-layer { position: fixed; inset: 0; overflow: hidden; pointer-events: none; z-index: 40; contain: strict; }
    .wc-plane { position: absolute; left: 0; top: 24vh; width: 320px; height: 90px; opacity: 0; filter: drop-shadow(0 6px 10px rgba(7, 21, 38, 0.45)); will-change: transform, opacity; animation: wc-fly 3.4s cubic-bezier(0.35, 0.1, 0.55, 0.9) 0.4s 1 both; }
    @keyframes wc-fly {
      0% { transform: translate3d(-340px, 14vh, 0) rotate(-4deg); opacity: 0; }
      8% { opacity: 1; }
      92% { opacity: 1; }
      100% { transform: translate3d(calc(100vw + 20px), -12vh, 0) rotate(-4deg); opacity: 0; }
    }
    @media (prefers-reduced-motion: reduce) { .wc-plane-layer { display: none; } }
    @media (max-width: 480px) { .wc-plane { width: 200px; height: 56px; top: 18vh; } }
    @container wc (min-width: 481px) and (max-width: 1253px) {
      .wc-hero { display: flex; flex-direction: column; }
      .wc-hero-top { order: 1; }
      .wc-hero-copy { order: 2; }
      .wc-sun { position: relative; order: 3; top: auto; right: auto; align-self: flex-end; width: 180px; height: 180px; margin: 16px 28px 0 0; z-index: 1; }
      .wc-qualify { order: 4; margin-top: 16px; }
      .wc-extra { order: 5; }
    }
    @media (max-width: 480px) {
      .wc-sun { display: none; }
      body.oc-root h1.wc-title { font-size: 48px; }
      .wc-hero { padding: 18px 14px 22px; min-height: 0; }
      .wc-hero-top { flex-wrap: wrap; }
      .wc-conference { text-align: left; letter-spacing: 0.08em; }
      .wc-kicker { letter-spacing: 0.12em; }
      .wc-extra { padding: 14px 14px; }
      .wc-extra-line { font-size: 21px; }
    }
  </style>
</head>
<body data-oc-native-filters="1">
  __NAV_HTML__
  <div class="wc-plane-layer" id="wcPlaneLayer" aria-hidden="true">__PLANE__</div>
  <div class="wrap wc">
    <header class="wc-hero">
      __SUN__
      __PALM_LEFT__
      __PALM_RIGHT__
      <div class="wc-hero-top">
        <div class="wc-brand">__SMILE__<span>Happy Solar</span></div>
        <p class="wc-conference">Leaders Conference · Scottsdale 2026</p>
      </div>
      <div class="wc-hero-copy">
        <p class="wc-kicker">Nov 23 – Feb 23</p>
        <h1 class="wc-title" id="wcTitle"><span class="wc-winter">Winter</span> <span class="wc-contest">Contest</span></h1>
        <p class="wc-sub">Top demos and top sales qualify for a Caribbean trip in March.</p>
      </div>
      <div class="wc-qualify">
        <article class="wc-box wc-box-setters">
          <p class="wc-box-kicker">Qualify · Setters</p>
          <p class="wc-box-num">13</p>
          <p class="wc-box-line">demos a month, on average</p>
          <p class="wc-box-total">≈ 39 demos total · FMAs only</p>
        </article>
        <article class="wc-box wc-box-closers">
          <p class="wc-box-kicker">Qualify · Closers</p>
          <p class="wc-box-num">11</p>
          <p class="wc-box-line">sales a month, on average</p>
          <p class="wc-box-total">≈ 33 sales total</p>
        </article>
      </div>
      <div class="wc-extra">
        <p class="wc-extra-kicker">Extra credit</p>
        <p class="wc-extra-line"><span class="wc-extra-chunk"><b>0.5</b> per efficiency sale</span> · <span class="wc-extra-chunk"><b>1</b> recruit = <b>5</b> demos</span></p>
        <p class="wc-extra-note">Counted here only. Not added to the totals below. Demos are FMAs only.</p>
      </div>
    </header>
    <p id="wcStatus" class="wc-status" role="status">Loading the leaderboard…</p>
    <p id="wcRosterNote" class="wc-note" hidden></p>
    <div class="wc-boards">
      <section aria-labelledby="wcSettersTitle">
        <h2 id="wcSettersTitle">Top FMA demos</h2>
        <p class="wc-legend">Window total, then average per 31 days so far. Qualify at 39 demos.</p>
        <div id="wcSetters" class="wc-list"></div>
      </section>
      <section aria-labelledby="wcClosersTitle">
        <h2 id="wcClosersTitle">Top sales</h2>
        <p class="wc-legend">Window total, then average per 31 days so far. Qualify at 33 sales.</p>
        <div id="wcClosers" class="wc-list"></div>
      </section>
    </div>
    <p id="asOf">Winter Contest</p>
  </div>
  <script>
    (function () {
      var WC = (function () {
__LOGIC_JS__
        return WinterContest;
      })();
      (function flyOnce() {
        var layer = document.getElementById("wcPlaneLayer");
        if (!layer) return;
        var reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
        var plane = layer.querySelector(".wc-plane");
        if (reduced || !plane) { layer.remove(); return; }
        var done = function () { if (layer.parentNode) layer.parentNode.removeChild(layer); };
        plane.addEventListener("animationend", done);
        window.setTimeout(done, 6000);
      })();
      var bloomParents = new Set(__BLOOM_ORIGINS__);
      var DEMO_URL = "__DEMO_QUERY__";
      var SALES_URL = "__SALES_QUERY__";
      var statusNode = document.getElementById("wcStatus");
      var rosterNote = document.getElementById("wcRosterNote");
      var authToken = "";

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

      function nyToday() {
        try {
          return new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit" }).format(new Date());
        } catch (err) {
          return "";
        }
      }

      function nyClock() {
        try {
          return new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", hour: "numeric", minute: "2-digit" }).format(new Date());
        } catch (err) {
          return "";
        }
      }

      function setStatus(text, alert) {
        statusNode.textContent = text;
        statusNode.classList.toggle("alert", Boolean(alert));
      }

      function emptyBox(message) {
        return '<div class="wc-empty">' + esc(message) + "</div>";
      }

      function formatAvg(value) {
        var rounded = Math.round(value * 10) / 10;
        if (Math.abs(rounded - Math.round(rounded)) < 1e-9) return String(Math.round(rounded));
        return rounded.toFixed(1);
      }

      function cardHtml(person) {
        var avg = person.monthlyAvg == null
          ? "Average per 31 days so far is empty."
          : "Average per 31 days so far: " + formatAvg(person.monthlyAvg);
        var pace = "";
        if (person.monthlyAvg != null) {
          pace = person.monthlyOnPace
            ? "At or above " + person.monthlyGoal
            : "Below " + person.monthlyGoal;
        }
        var mark = person.qualified ? '<span class="wc-mark">Qualified</span>' : "";
        var width = Math.max(0, Math.min(100, Math.round(person.progress * 100)));
        var detail = "";
        if (person.sharedNames && person.sharedNames.length > 1) {
          detail = '<p class="wc-detail">Shared last name: ' + esc(person.sharedNames.join(", ")) + "</p>";
        }
        return '<article class="wc-card' + (person.qualified ? " is-qualified" : "") + '">' +
          '<div class="wc-card-top"><h3>' + esc(person.name) + "</h3>" + mark + "</div>" +
          detail +
          '<p class="wc-total"><b>' + esc(person.total) + "</b> " + esc(person.unit) + "</p>" +
          '<div class="wc-track" role="img" aria-label="' + esc(person.ofLabel) + '"><i style="width:' + width + '%"></i></div>' +
          '<p class="wc-of">' + esc(person.ofLabel) + "</p>" +
          '<p class="wc-avg">' + esc(avg) + (pace ? " · " + esc(pace) : "") + "</p>" +
          "</article>";
      }

      function renderBoard(node, board, missingReason) {
        if (missingReason) {
          node.innerHTML = emptyBox(missingReason);
          return;
        }
        if (!board || !board.people || !board.people.length) {
          var quiet = board && board.unit === "sales" ? "No sales in this window yet." : "No FMA demos in this window yet.";
          if (board && board.avgReason) quiet = quiet + " " + board.avgReason;
          node.innerHTML = emptyBox(quiet);
          return;
        }
        var note = board.avgReason ? '<p class="wc-avg">' + esc(board.avgReason) + "</p>" : "";
        node.innerHTML = note + board.people.map(cardHtml).join("");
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
        setStatus("Loading the leaderboard…", false);
        rosterNote.hidden = true;
        rosterNote.textContent = "";
        document.getElementById("wcSetters").innerHTML = emptyBox("Loading the leaderboard…");
        document.getElementById("wcClosers").innerHTML = emptyBox("Loading the leaderboard…");
        var token = await requestBloomToken();
        if (!token) {
          setStatus("Sign in through Bloom Data Center.", true);
          document.getElementById("asOf").textContent = "Sign in required";
          renderBoard(document.getElementById("wcSetters"), null, "Sign in through Bloom Data Center.");
          renderBoard(document.getElementById("wcClosers"), null, "Sign in through Bloom Data Center.");
          return;
        }
        authToken = token;
        var gate = await getJson("/api/winter_contest?format=json");
        if (!gate.ok) {
          var locked = gate.status === 401 ? "Sign in through Bloom Data Center." : reasonText("Winter Contest", gate);
          setStatus(locked, true);
          document.getElementById("asOf").textContent = "Sign in required";
          renderBoard(document.getElementById("wcSetters"), null, locked);
          renderBoard(document.getElementById("wcClosers"), null, locked);
          return;
        }
        var today = nyToday();
        var rosterUrl = "/api/metrics/fma_weekly_review?oc_raw=1&format=json&start=" + encodeURIComponent(today) + "&end=" + encodeURIComponent(today);
        var results = await Promise.all([getJson(DEMO_URL), getJson(SALES_URL), getJson(rosterUrl)]);
        var demoResult = results[0];
        var salesResult = results[1];
        var rosterResult = results[2];
        var problems = [];
        var demoMap = null;
        var salesMap = null;
        if (!demoResult.ok) problems.push(reasonText("Demos", demoResult));
        else {
          demoMap = mapObject(demoResult.data && demoResult.data.breakdowns && demoResult.data.breakdowns.sit_by_setter_last_name);
          if (!demoMap) problems.push("Demos did not load (missing breakdown). No counts to show.");
        }
        if (!salesResult.ok) problems.push(reasonText("Sales", salesResult));
        else {
          salesMap = mapObject(salesResult.data && salesResult.data.breakdowns && salesResult.data.breakdowns.sales_by_owner);
          if (!salesMap) problems.push("Sales did not load (missing breakdown). No counts to show.");
        }
        var roster = [];
        var rosterUnavailable = !rosterResult.ok || !rosterResult.data || !Array.isArray(rosterResult.data.people);
        if (!rosterUnavailable) {
          roster = rosterResult.data.people.map(function (row) {
            return { name: row && (row.display_name || ""), setterLastName: row && (row.ghl_setter_last_name || "") };
          }).filter(function (row) { return row.name; });
          if (!roster.length) rosterUnavailable = true;
        }
        if (demoMap && rosterUnavailable) {
          problems.push("The FMA roster did not load. Demos are FMAs only, so no demo counts to show.");
        }
        var setters = demoMap ? WC.buildSetters({ today: today, demos: demoMap, roster: roster, rosterUnavailable: rosterUnavailable }) : null;
        var closers = salesMap ? WC.buildClosers({ today: today, sales: salesMap }) : null;
        var settersMissing = !demoMap ? (problems[0] || "Demos did not load (missing). No counts to show.") : (rosterUnavailable ? "The FMA roster did not load. Demos are FMAs only, so no demo counts to show." : "");
        renderBoard(document.getElementById("wcSetters"), setters, settersMissing);
        renderBoard(document.getElementById("wcClosers"), closers, salesMap ? "" : problems.filter(function (line) { return line.indexOf("Sales") === 0; })[0] || "Sales did not load (missing). No counts to show.");
        var avgNote = (setters && setters.avgReason) || (closers && closers.avgReason) || "";
        if (problems.length) {
          setStatus(problems.join(" "), true);
        } else if (avgNote) {
          setStatus(avgNote, true);
        } else {
          var setterCount = setters && setters.people ? setters.people.length : 0;
          var closerCount = closers && closers.people ? closers.people.length : 0;
          setStatus(setterCount + " setters and " + closerCount + " closers. Window totals from Nov 23, 2026 through Feb 23, 2027.", false);
        }
        document.getElementById("asOf").textContent = nyClock() ? ("Updated " + nyClock() + " ET") : "Winter Contest";
      }

      window.hsOpsReload = load;
      load();
    })();
  </script>
</body>
</html>
"""


def render_page() -> str:
    logic = logic_js().replace("</", "<\\/")
    origins = json.dumps(bloom_parent_origins())
    frame = bloom_frame_script(indent="      ")
    page = (
        HTML.replace("__NAV_CSS__", dashboard_nav_css())
        .replace("__NAV_HTML__", render_dashboard_nav("winter_contest"))
        .replace("__BLOOM_ORIGINS__", origins)
        .replace("__BLOOM_FRAME__", frame)
        .replace("__LOGIC_JS__", logic)
        .replace("__DEMO_QUERY__", DEMO_QUERY)
        .replace("__SALES_QUERY__", SALES_QUERY)
        .replace("__PLANE__", PLANE_SVG)
        .replace("__SUN__", SUN_SVG)
        .replace("__SMILE__", SMILE_SVG)
        .replace("__PALM_LEFT__", PALM_SVG.replace('class="wc-palm"', 'class="wc-palm left"', 1))
        .replace("__PALM_RIGHT__", PALM_SVG.replace('class="wc-palm"', 'class="wc-palm right"', 1))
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
