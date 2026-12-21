# -*- coding: utf-8 -*-

"""GET /api/momentum_pipeline

Momentum Pipeline dashboard. Replaces the Project Hub after the Monday /
Essential Power feed stopped. Data is Momentum's daily "TPP CA Pipeline
Report" stored by /api/momentum_pipeline_ingest.

The HTML has no project rows. JSON (?format=json) needs a Bloom manager or
coach token, or the settings admin password. One Firestore read per JSON
call: momentum_pipeline_v1/latest. Customer names show on screen only; the
report and the stored snapshot carry no phone, email or address.
"""

from __future__ import annotations

import html
import json
import os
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
from metrics.momentum_pipeline_report import (
    DESIGN_AGING_COLUMN,
    DESIGN_AGING_RED_AFTER_DAYS,
    DESIGN_AGING_YELLOW_AFTER_DAYS,
    JEFF_SA_BUSINESS_DAYS,
    MISSING_SALE_BUSINESS_DAYS,
    MISSING_SALE_LOOKBACK_DAYS,
    build_view,
)

FRAME_ANCESTORS = (
    "frame-ancestors 'self' https://bloom.happyslr.com "
    "https://*.happyslr.com https://happy-solar-bloom-portal.vercel.app"
)
BLOOM_VIEW_ROLES = frozenset({"manager", "coach"})
NAV_KEY = "momentum_pipeline"


def wants_json(path: str) -> bool:
    return (parse_qs(urlparse(path).query).get("format", [""])[0] or "").strip().lower() == "json"


def view_identity(headers):
    basic = identity_from_headers(headers)
    if basic is not None and basic.role == SETTINGS_ADMIN_ROLE:
        return basic
    bloom = identity_from_bloom_bearer(headers)
    if bloom is not None and bloom.role in BLOOM_VIEW_ROLES:
        return bloom
    return None


def load_snapshot() -> dict | None:
    from momentum_pipeline_ingest import get_db, load_latest

    return load_latest(get_db())


def _send(handler, status: int, body: bytes, content_type: str, cache_control: str) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Cache-Control", cache_control)
    handler.send_header("Vary", "Authorization")
    handler.send_header("Content-Security-Policy", FRAME_ANCESTORS)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def send_json(handler, status: int, payload: dict) -> None:
    _send(handler, status, json.dumps(payload, default=str).encode("utf-8"), "application/json; charset=utf-8", "private, max-age=300")


PAGE = """<!doctype html>
<html class="oc-root" lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Momentum Pipeline</title>
  <style>__NAV_CSS__</style>
  <style>
    .mp-dash[hidden], #mpLocked[hidden], #mpLogin[hidden], #mpUpload[hidden] { display: none !important; }
    .oc-page .mp-gold { color: #f4c95d; }
    .oc-page .kpi:before { background: #f4c95d; }
    body.oc-root .panel td.mp-best, body.oc-root .panel tbody tr td.mp-best { background: #d7f5df !important; color: #0b3d22 !important; font-weight: 700; }
    .oc-page td.mp-num, .oc-page th.mp-num { text-align: right; }
    .oc-page .mp-section td { background: #0a2236 !important; color: #f4c95d !important; font-size: 10px; letter-spacing: .6px; text-transform: uppercase; }
    .oc-page .mp-wrap { white-space: normal; min-width: 220px; max-width: 380px; }
    .oc-page .mp-grid { display: grid; grid-template-columns: 1.4fr 1fr; gap: 18px; margin-bottom: 18px; }
    .oc-page .mp-grid > .panel { margin: 0; }
    .oc-page section.panel { margin-bottom: 18px; }
    .oc-page .mp-controls { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; }
    body.oc-root .panel tbody tr.mp-age-yellow td { background: #f4c95d !important; color: #1f1700 !important; }
    body.oc-root .panel tbody tr.mp-age-red td { background: #e5534b !important; color: #ffffff !important; }
    body.oc-root .panel tbody tr.mp-flag td { background: rgba(229, 83, 75, .18) !important; }
    .oc-page .mp-redflag { display: inline-block; padding: 1px 8px; border-radius: 10px; background: #e5534b; color: #ffffff; font-weight: 700; font-size: 11px; }
    .oc-page .mp-check { display: inline-block; padding: 1px 8px; border-radius: 10px; background: #f4c95d; color: #1f1700; font-size: 11px; }
    .oc-page .mp-login { display: flex; gap: 8px; align-items: center; margin-bottom: 18px; }
    @media (max-width: 1000px) { .oc-page .mp-grid { grid-template-columns: 1fr; } }
  </style>
</head>
<body class="oc-root" data-oc-native-filters="1">
  __NAV_HTML__
  <div class="workspace oc-page">
    <header class="topbar">
      <div class="crumb">WORKSPACE <span>/</span> <strong>Momentum Pipeline</strong></div>
      <div class="top-right"><span id="asOf">Sign in required</span></div>
    </header>
    <main>
      <div class="pagehead">
        <div>
          <div class="eyebrow">Project management</div>
          <h1>Momentum Pipeline</h1>
          <p class="subtitle">Momentum's daily TPP CA Pipeline Report. Report date <b class="mp-gold" id="reportDate">—</b>.</p>
        </div>
      </div>
      <p id="mpLocked" class="notice" role="status">Sign in through Bloom Data Center</p>
      <form id="mpLogin" class="mp-login" hidden>
        <input id="mpPassword" type="password" autocomplete="current-password" placeholder="Settings password" aria-label="Settings password" />
        <button type="submit" class="primary">Open</button>
      </form>
      <div id="dashboard" class="mp-dash" hidden>
        <div class="kpis" style="--n:6">
          <div class="kpi"><div class="label">Projects on report</div><div class="number" id="kTotal">—</div></div>
          <div class="kpi"><div class="label">Active</div><div class="number" id="kActive">—</div></div>
          <div class="kpi"><div class="label">Projects with stips</div><div class="number" id="kStips">—</div></div>
          <div class="kpi"><div class="label">Ops stop stips</div><div class="number" id="kOpsStop">—</div></div>
          <div class="kpi"><div class="label">Survey done, no photos __JEFF__+ bus. days</div><div class="number" id="kSa">—</div></div>
          <div class="kpi"><div class="label">Sales missing from report</div><div class="number" id="kMissing">—</div></div>
        </div>
        <div class="mp-grid">
          <section class="panel">
            <div class="panel-head"><h2>Pipeline by stage</h2><div class="meta">Days in stage track daily snapshots; before the first change they count from the last milestone date.</div></div>
            <div class="panel-body tablewrap">
              <table><thead><tr><th>Stage</th><th class="mp-num">Projects</th><th class="mp-num">Median days since sale</th><th class="mp-num">Median days in stage</th><th class="mp-num">Max days in stage</th></tr></thead><tbody id="stageBody"></tbody></table>
            </div>
          </section>
          <section class="panel">
            <div class="panel-head"><h2>Projects by stage</h2></div>
            <div class="panel-body" id="stageBars"></div>
          </section>
        </div>
        <section class="panel">
          <div class="panel-head"><h2>Survey done, no assessment photos</h2><div class="meta">Site Assessment Date set, Upload Date blank, __JEFF__+ full business days (Mon–Fri, US holidays off). Cancelled and energized skipped.</div></div>
          <div class="panel-body tablewrap">
            <table><thead><tr><th>Project</th><th>Customer</th><th>Rep</th><th>Survey date</th><th class="mp-num">Business days</th><th>Stage</th></tr></thead><tbody id="saBody"></tbody></table>
          </div>
        </section>
        <section class="panel">
          <div class="panel-head"><h2>Sales missing from the report</h2><div class="meta" id="missingMeta"></div></div>
          <div class="panel-body tablewrap">
            <table><thead><tr><th>Contact ID</th><th>Customer</th><th>Sold date</th><th>Salesperson</th><th class="mp-num">Business days</th><th>Same rep + date on report</th></tr></thead><tbody id="missingBody"></tbody></table>
          </div>
        </section>
        <div class="mp-grid">
          <section class="panel">
            <div class="panel-head"><h2>Stips and blockers</h2><div class="meta">__AGING_COLUMN__ date more than __AGING_YELLOW__ days ago: yellow; more than __AGING_RED__ days ago: red.</div></div>
            <div class="panel-body">
              <div class="mp-controls">
                <label>Sort by stip type <select id="stipTypeSort" aria-label="Sort by stip type"><option value="">Report order</option></select></label>
                <label>Sale date <select id="stipSaleSort" aria-label="Sort by sale date"><option value="">Default</option><option value="new">Newest first</option><option value="old">Oldest first</option></select></label>
              </div>
              <div class="tablewrap">
                <table><thead><tr><th>Project</th><th>Customer</th><th>Rep</th><th>Sale date</th><th>Stage</th><th class="mp-num">Days in stage</th><th>Active stips</th><th>Holding up</th><th>Ops stop</th><th class="mp-num">Days open</th></tr></thead><tbody id="stipBody"></tbody></table>
              </div>
            </div>
          </section>
          <section class="panel">
            <div class="panel-head"><h2>Stips by type</h2></div>
            <div class="panel-body" id="stipBars"></div>
          </section>
        </div>
        <section class="panel">
          <div class="panel-head"><h2>Retention vs GHL</h2><div class="meta" id="retentionMeta"></div></div>
          <div class="panel-body tablewrap">
            <table><thead><tr><th>Project</th><th>Customer</th><th>Sale date</th><th>GHL stage</th><th>Flag</th><th>Contact ID</th><th>Match</th></tr></thead><tbody id="retentionBody"></tbody></table>
          </div>
        </section>
        <div class="mp-grid">
          <section class="panel">
            <div class="panel-head"><h2>Milestones this week</h2><div class="meta" id="weekMeta"></div></div>
            <div class="panel-body tablewrap">
              <table><thead><tr><th>Milestone</th><th class="mp-num">This week</th><th class="mp-num">Prior week</th><th class="mp-num">Change</th></tr></thead><tbody id="milestoneBody"></tbody></table>
            </div>
          </section>
          <section class="panel">
            <div class="panel-head"><h2>Cycle times (days)</h2></div>
            <div class="panel-body tablewrap">
              <table><thead><tr><th>Step</th><th class="mp-num">Avg</th><th class="mp-num">Min</th><th class="mp-num">Max</th><th class="mp-num">Projects</th></tr></thead><tbody id="cycleBody"></tbody></table>
            </div>
          </section>
        </div>
        <section class="panel">
          <div class="panel-head"><h2>All projects</h2><div class="meta" id="projectMeta"></div></div>
          <div class="panel-body">
            <div class="mp-controls">
              <input id="projectSearch" type="search" placeholder="Project, customer, rep, stage" aria-label="Search projects" />
              <select id="sectionFilter" aria-label="Section"><option value="">All sections</option></select>
            </div>
            <div class="tablewrap">
              <table><thead><tr><th>Project</th><th>Customer</th><th>Rep</th><th>Sale date</th><th>Stage</th><th>Sub status</th><th>Financing</th><th class="mp-num">kW</th><th class="mp-num">Days since sale</th><th class="mp-num">Days in stage</th></tr></thead><tbody id="projectBody"></tbody></table>
            </div>
          </div>
        </section>
        <section class="panel" id="mpUpload" hidden>
          <div class="panel-head"><h2>Upload a report</h2><div class="meta">Admin only. Use when the daily email did not load.</div></div>
          <div class="panel-body mp-controls">
            <input id="uploadFile" type="file" accept=".xlsx" aria-label="Pipeline report xlsx" />
            <button type="button" id="uploadBtn">Upload</button>
            <label><input id="uploadDryRun" type="checkbox"__DRY_CHECKED__ /> Dry run (no save)</label>
            <span id="uploadStatus" class="chart-note"></span>
          </div>
        </section>
      </div>
    </main>
    <footer><span>HAPPY SOLAR <b>/</b> OPERATIONS CONTROL</span><span id="sourceLine">Momentum TPP CA Pipeline Report</span></footer>
  </div>
  <script>
    (function () {
      const bloomParents = new Set(__BLOOM_ORIGINS__);
      let authHeader = "";
      let view = null;
      function esc(value) {
        return String(value == null ? "" : value).replace(/[&<>"']/g, function (ch) {
          return {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[ch];
        });
      }
      function dash(v) { return v == null || v === "" ? "—" : v; }
      function num(v) { if (v == null || v === "") return "—"; const n = Number(v); return Number.isInteger(n) ? String(n) : n.toFixed(1); }
__BLOOM_FRAME__
      function rememberToken(data) {
        if (!data || data.type !== "happy-solar-goose" || data.action !== "token") return "";
        const token = data.token;
        if (typeof token !== "string" || token.length < 20 || token.length > 4000 || token.indexOf(" ") !== -1 || token.indexOf(".") < 1) return "";
        return token;
      }
      function requestBloomToken() {
        const targets = bloomFrameTargets();
        if (!targets.length) return Promise.resolve("");
        return new Promise(function (resolve) {
          const timer = window.setTimeout(function () { window.removeEventListener("message", onMessage); resolve(""); }, 2500);
          function onMessage(event) {
            if (!bloomParents.has(event.origin)) return;
            const data = event.data;
            if (data && data.type === "happy-solar-goose" && data.action === "token-unavailable") {
              window.clearTimeout(timer); window.removeEventListener("message", onMessage); resolve(""); return;
            }
            const token = rememberToken(data);
            if (!token) return;
            window.clearTimeout(timer); window.removeEventListener("message", onMessage); resolve(token);
          }
          window.addEventListener("message", onMessage);
          targets.forEach(function (origin) { window.parent.postMessage({ type: "happy-solar-goose", action: "request-token" }, origin); });
        });
      }
      function showLocked(message) {
        document.getElementById("mpLocked").hidden = false;
        document.getElementById("mpLocked").textContent = message || "Sign in through Bloom Data Center";
        document.getElementById("mpLogin").hidden = false;
        document.getElementById("dashboard").hidden = true;
      }
      function rowsHtml(rows, cells, cols) {
        if (!rows.length) return '<tr><td colspan="' + cols + '">None today.</td></tr>';
        return rows.map(function (row) { return "<tr>" + cells(row).join("") + "</tr>"; }).join("");
      }
      function td(v, cls) { return '<td' + (cls ? ' class="' + cls + '"' : "") + ">" + v + "</td>"; }
      function bestOf(rows, key, mode) {
        const vals = rows.map(function (r) { return r[key]; }).filter(function (v) { return v != null && v !== ""; }).map(Number);
        if (!vals.length) return null;
        return mode === "max" ? Math.max.apply(null, vals) : Math.min.apply(null, vals);
      }
      function numCell(row, key, best) {
        const v = row[key];
        const isBest = best != null && v != null && v !== "" && Number(v) === best;
        return td(num(v), "mp-num" + (isBest ? " mp-best" : ""));
      }
      function bars(hostId, rows, labelKey, valueKey) {
        let max = 1;
        rows.forEach(function (r) { if (Number(r[valueKey]) > max) max = Number(r[valueKey]); });
        document.getElementById(hostId).innerHTML = rows.map(function (r) {
          const width = Math.max(4, Math.round(100 * Number(r[valueKey] || 0) / max));
          return '<div class="barrow"><div class="barlabel"><span>' + esc(r[labelKey]) + "</span><span>" + esc(r[valueKey]) + '</span></div><div class="track" role="img" aria-label="' + esc(r[labelKey]) + " " + esc(r[valueKey]) + '"><i style="width:' + width + '%"></i></div></div>';
        }).join("") || '<p class="chart-note">None today.</p>';
      }
      function renderStages() {
        const stages = view.stages || [];
        const active = stages.filter(function (r) { return r.section !== "Retention / Cancelled" && r.section !== "System Energized"; });
        const best = {
          count: bestOf(active, "count", "max"),
          sale: bestOf(active, "median_days_since_sale", "min"),
          stage: bestOf(active, "median_days_in_stage", "min"),
          max: bestOf(active, "max_days_in_stage", "min")
        };
        let html = "";
        let section = null;
        stages.forEach(function (r) {
          if (r.section !== section) {
            section = r.section;
            html += '<tr class="mp-section"><td colspan="5">' + esc(section) + "</td></tr>";
          }
          const isActive = active.indexOf(r) !== -1;
          html += "<tr>" + td(esc(r.stage)) +
            numCell(r, "count", isActive ? best.count : null) +
            numCell(r, "median_days_since_sale", isActive ? best.sale : null) +
            numCell(r, "median_days_in_stage", isActive ? best.stage : null) +
            numCell(r, "max_days_in_stage", isActive ? best.max : null) + "</tr>";
        });
        document.getElementById("stageBody").innerHTML = html;
        bars("stageBars", active, "stage", "count");
      }
      function renderProjects() {
        const q = String(document.getElementById("projectSearch").value || "").trim().toLowerCase();
        const sec = document.getElementById("sectionFilter").value;
        const rows = (view.projects || []).filter(function (r) {
          if (sec && r.section !== sec) return false;
          if (!q) return true;
          return [r.project_number, r.customer, r.rep, r.ops_step, r.sub_status].join(" ").toLowerCase().indexOf(q) !== -1;
        });
        document.getElementById("projectMeta").textContent = rows.length + " of " + (view.projects || []).length;
        document.getElementById("projectBody").innerHTML = rowsHtml(rows, function (r) {
          return [td(esc(r.project_number)), td(esc(r.customer)), td(esc(r.rep)), td(esc(dash(r.sale_date))), td(esc(r.ops_step)), td(esc(dash(r.sub_status)), "mp-wrap"), td(esc(dash(r.financing))), td(num(r.system_kw), "mp-num"), td(num(r.days_since_sale), "mp-num"), td(num(r.days_in_stage), "mp-num")];
        }, 10);
      }
      function firstStip(r) { return String((r.active_stips || [])[0] || "").toLowerCase(); }
      function hasStip(r, type) { return (r.active_stips || []).indexOf(type) !== -1 ? 1 : 0; }
      function sortStips(rows, type, saleSort) {
        const keyed = rows.map(function (r, i) { return { r: r, i: i }; });
        keyed.sort(function (a, b) {
          let c = 0;
          if (type === "__az" || type === "__za") {
            const fa = firstStip(a.r), fb = firstStip(b.r);
            if (!fa && fb) c = 1; else if (fa && !fb) c = -1; else c = fa.localeCompare(fb) * (type === "__za" ? -1 : 1);
          } else if (type) {
            c = hasStip(b.r, type) - hasStip(a.r, type);
          }
          if (!c && saleSort) {
            const sa = a.r.sale_date || "", sb = b.r.sale_date || "";
            if (!sa && sb) c = 1; else if (sa && !sb) c = -1; else if (sa !== sb) c = (sa < sb ? -1 : 1) * (saleSort === "new" ? -1 : 1);
          }
          return c || a.i - b.i;
        });
        return keyed.map(function (k) { return k.r; });
      }
      function renderStips() {
        const rows = sortStips(view.stips || [], document.getElementById("stipTypeSort").value, document.getElementById("stipSaleSort").value);
        if (!rows.length) { document.getElementById("stipBody").innerHTML = '<tr><td colspan="10">None today.</td></tr>'; return; }
        document.getElementById("stipBody").innerHTML = rows.map(function (r) {
          const cls = r.aging === "red" ? "mp-age-red" : (r.aging === "yellow" ? "mp-age-yellow" : "");
          const tips = [];
          if (r.design_complete) tips.push("Design complete " + r.design_complete + (r.days_since_design_complete != null ? " (" + r.days_since_design_complete + " days ago)" : ""));
          if (r.stage_since) tips.push("In stage since " + r.stage_since + (r.stage_since_basis === "milestone" ? " (last milestone date)" : ""));
          const since = tips.join("; ");
          return '<tr' + (cls ? ' class="' + cls + '"' : "") + ">" + [
            td(esc(r.project_number)), td(esc(r.customer)), td(esc(r.rep)), td(esc(dash(r.sale_date))), td(esc(r.ops_step || r.savajo_status)),
            '<td class="mp-num" title="' + esc(since) + '">' + num(r.days_in_stage) + "</td>",
            td(esc((r.active_stips || []).join("; ")), "mp-wrap"), td(esc(dash(r.operations_stips)), "mp-wrap"),
            td(r.ops_stop ? '<span class="badge warn">Ops stop</span>' : "—"), td(num(r.days_open), "mp-num")
          ].join("") + "</tr>";
        }).join("");
      }
      function renderRetention(rc) {
        const body = document.getElementById("retentionBody");
        const meta = document.getElementById("retentionMeta");
        if (!rc.available) {
          meta.textContent = "Retention check not available for this report.";
          body.innerHTML = '<tr><td colspan="7">Retention check not available for this report.</td></tr>';
          return;
        }
        meta.textContent = (rc.flagged || 0) + " of " + (rc.total || 0) + " Retention projects are not Sale Cancelled in GHL (flagged red)." +
          (rc.uncertain ? " " + rc.uncertain + " name matches need a check." : "") +
          (rc.unconfirmed ? " " + rc.unconfirmed + " are kept red because the GHL match is not reliable." : "") + " Matched by name + sale date; verify the contact ID.";
        const rows = rc.rows || [];
        if (!rows.length) { body.innerHTML = '<tr><td colspan="7">No Retention projects on this report.</td></tr>'; return; }
        body.innerHTML = rows.map(function (r) {
          const stages = (r.ghl_stages || []).length > 1 ? " (" + (r.ghl_stages || []).join(", ") + ")" : "";
          return '<tr' + (r.flag ? ' class="mp-flag"' : "") + ">" + [
            td(esc(r.project_number)), td(esc(r.customer)), td(esc(dash(r.sale_date))), td(esc(r.ghl_stage) + esc(stages)),
            td(r.flag ? '<span class="mp-redflag">' + (r.contact_id ? (r.unconfirmed ? "Unconfirmed match" : "Not cancelled") : "No GHL match") + "</span>" : "—"),
            td(esc(dash(r.contact_id))), td(esc(dash(r.match)) + (r.uncertain ? ' <span class="mp-check">check</span>' : ""))
          ].join("") + "</tr>";
        }).join("");
      }
      function render(data) {
        view = data;
        document.getElementById("mpLocked").hidden = true;
        document.getElementById("mpLogin").hidden = true;
        document.getElementById("dashboard").hidden = false;
        if (!data.report_date) {
          document.getElementById("mpLocked").hidden = false;
          document.getElementById("mpLocked").textContent = "No report loaded yet.";
        }
        document.getElementById("reportDate").textContent = data.report_date || "—";
        document.getElementById("asOf").textContent = data.report_date ? "Report " + data.report_date : "No report yet";
        const k = data.kpis || {};
        document.getElementById("kTotal").textContent = dash(k.total_projects);
        document.getElementById("kActive").textContent = dash(k.active_projects);
        document.getElementById("kStips").textContent = dash(k.projects_with_stips);
        document.getElementById("kOpsStop").textContent = dash(k.ops_stop_stips);
        document.getElementById("kSa").textContent = dash(k.sa_photos_overdue);
        document.getElementById("kMissing").textContent = dash(k.missing_sales);
        renderStages();
        document.getElementById("saBody").innerHTML = rowsHtml(data.sa_photo_overdue || [], function (r) {
          return [td(esc(r.project_number)), td(esc(r.customer)), td(esc(r.rep)), td(esc(r.sa_date)), td(num(r.business_days), "mp-num"), td(esc(r.ops_step))];
        }, 6);
        const ms = data.missing_sales || {};
        document.getElementById("missingMeta").textContent = ms.error ? "Sales check unavailable for this report." :
          "Momentum installer sales sold " + esc(ms.window_start) + " to " + esc(ms.window_end) + ", __MISSING_DAYS__+ business days old, with no name + sale date match. " + (ms.matched || 0) + " matched; " + ((ms.waiting || []).length) + " too new to flag." + (ms.excluded ? " " + ms.excluded + " reviewed and hidden from this list." : "");
        document.getElementById("missingBody").innerHTML = rowsHtml(ms.missing || [], function (r) {
          return [td(esc(r.contact_id)), td(esc(r.customer)), td(esc(r.sold_date)), td(esc(r.salesperson)), td(num(r.business_days), "mp-num"), td(esc(dash(r.possible_project)))];
        }, 6);
        const typeSel = document.getElementById("stipTypeSort");
        const keepType = typeSel.value;
        typeSel.innerHTML = '<option value="">Report order</option><option value="__az">First stip A–Z</option><option value="__za">First stip Z–A</option>' +
          (data.stip_types || []).map(function (t) { return '<option value="' + esc(t.type) + '">' + esc(t.type) + " (" + esc(t.count) + ")</option>"; }).join("");
        typeSel.value = keepType;
        if (typeSel.value !== keepType) typeSel.value = "";
        renderStips();
        bars("stipBars", data.stip_types || [], "type", "count");
        renderRetention(data.retention_check || {});
        document.getElementById("weekMeta").textContent = data.report_week || "";
        document.getElementById("milestoneBody").innerHTML = rowsHtml(data.milestones || [], function (r) {
          return [td(esc(r.milestone)), td(num(r.current), "mp-num"), td(num(r.prior), "mp-num"), td(num(r.change), "mp-num")];
        }, 4);
        const cycles = (data.cycle_times || {}).stage_to_stage || [];
        const bestAvg = bestOf(cycles, "avg_days", "min");
        document.getElementById("cycleBody").innerHTML = rowsHtml(cycles, function (r) {
          return [td(esc(r.transition)), numCell(r, "avg_days", bestAvg), td(num(r.min_days), "mp-num"), td(num(r.max_days), "mp-num"), td(num(r.projects), "mp-num")];
        }, 5);
        const sel = document.getElementById("sectionFilter");
        const seen = {};
        sel.innerHTML = '<option value="">All sections</option>' + (data.projects || []).map(function (r) { return r.section; }).filter(function (s) { if (!s || seen[s]) return false; seen[s] = 1; return true; }).map(function (s) { return '<option value="' + esc(s) + '">' + esc(s) + "</option>"; }).join("");
        renderProjects();
        document.getElementById("mpUpload").hidden = !data.can_upload;
        document.getElementById("sourceLine").textContent = "Momentum TPP CA Pipeline Report" + (data.ingested_at ? " · loaded " + String(data.ingested_at).slice(0, 16).replace("T", " ") + " UTC" : "");
      }
      function load() {
        return fetch("/api/momentum_pipeline?format=json", { headers: { Authorization: authHeader, Accept: "application/json" }, cache: "no-store" })
          .then(function (r) { if (!r.ok) { showLocked(r.status === 401 ? "Sign in through Bloom Data Center" : "Report unavailable."); return null; } return r.json(); })
          .then(function (data) { if (data) render(data); })
          .catch(function () { showLocked("Report unavailable."); });
      }
      document.getElementById("projectSearch").addEventListener("input", renderProjects);
      document.getElementById("sectionFilter").addEventListener("change", renderProjects);
      document.getElementById("stipTypeSort").addEventListener("change", function () { if (view) renderStips(); });
      document.getElementById("stipSaleSort").addEventListener("change", function () { if (view) renderStips(); });
      document.getElementById("mpLogin").addEventListener("submit", function (event) {
        event.preventDefault();
        authHeader = "Basic " + btoa("admin:" + document.getElementById("mpPassword").value);
        load();
      });
      document.getElementById("uploadBtn").addEventListener("click", function () {
        const file = document.getElementById("uploadFile").files[0];
        const status = document.getElementById("uploadStatus");
        if (!file) { status.textContent = "Pick the .xlsx first."; return; }
        const dry = document.getElementById("uploadDryRun").checked;
        status.textContent = "Uploading…";
        fetch("/api/momentum_pipeline_ingest" + (dry ? "?dry_run=1" : ""), { method: "POST", headers: { Authorization: authHeader, "X-Filename": file.name, "Content-Type": "application/octet-stream" }, body: file })
          .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d }; }); })
          .then(function (res) {
            if (res.ok && dry) {
              status.textContent = "Dry run " + res.d.report_date + ": " + res.d.projects + " projects, " + res.d.stips + " stips, " + res.d.missing_sales + " missing sales. Not saved.";
              return;
            }
            status.textContent = res.ok ? "Loaded report " + res.d.report_date + "." : "Upload failed.";
            if (res.ok) load();
          })
          .catch(function () { status.textContent = "Upload failed."; });
      });
      requestBloomToken().then(function (token) {
        if (!token) { showLocked(); return; }
        authHeader = "Bearer " + token;
        load();
      });
    })();
  </script>
</body>
</html>"""


def render_momentum_pipeline_html() -> str:
    dry_checked = "" if os.environ.get("VERCEL_ENV") == "production" else " checked"
    return (
        PAGE.replace("__NAV_CSS__", dashboard_nav_css())
        .replace("__NAV_HTML__", render_dashboard_nav(NAV_KEY))
        .replace("__BLOOM_ORIGINS__", json.dumps(bloom_parent_origins()))
        .replace("__BLOOM_FRAME__", bloom_frame_script(indent="      "))
        .replace("__JEFF__", str(JEFF_SA_BUSINESS_DAYS))
        .replace("__MISSING_DAYS__", str(MISSING_SALE_BUSINESS_DAYS))
        .replace("__AGING_COLUMN__", html.escape(DESIGN_AGING_COLUMN))
        .replace("__AGING_YELLOW__", str(DESIGN_AGING_YELLOW_AFTER_DAYS))
        .replace("__AGING_RED__", str(DESIGN_AGING_RED_AFTER_DAYS))
        .replace("__DRY_CHECKED__", dry_checked)
    )


def json_view(snapshot: dict | None, identity) -> dict:
    body = {"ok": True, "can_upload": bool(identity is not None and identity.role == SETTINGS_ADMIN_ROLE)}
    if snapshot:
        body.update(build_view(snapshot))
    else:
        body.update({"report_date": "", "kpis": {}, "stages": [], "projects": []})
    body["rules"] = {
        "sa_photo_business_days": JEFF_SA_BUSINESS_DAYS,
        "missing_sale_business_days": MISSING_SALE_BUSINESS_DAYS,
        "missing_sale_lookback_days": MISSING_SALE_LOOKBACK_DAYS,
        "design_aging_column": DESIGN_AGING_COLUMN,
        "design_aging_yellow_after_days": DESIGN_AGING_YELLOW_AFTER_DAYS,
        "design_aging_red_after_days": DESIGN_AGING_RED_AFTER_DAYS,
    }
    return body


class handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        return

    def do_GET(self) -> None:
        if not wants_json(self.path):
            _send(self, 200, render_momentum_pipeline_html().encode("utf-8"), "text/html; charset=utf-8", "no-store")
            return
        identity = view_identity(self.headers)
        if identity is None:
            send_json(self, 401, {"ok": False, "error": "unauthorized"})
            return
        try:
            snapshot = load_snapshot()
        except Exception:
            send_json(self, 502, {"ok": False, "error": "unavailable"})
            return
        send_json(self, 200, json_view(snapshot, identity))


Handler = handler
