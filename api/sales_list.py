# -*- coding: utf-8 -*-

"""Vercel Python function: /api/sales_list

Sales List dashboard: Essential / Momentum / 3rd Roc / All on the locked
Sales grain. Dashboard notes, email, phone, WC, and ASI Tyler persist in
Firestore sales_list_notes_v1. Welcome call logs append on that same
document. Data: /api/metrics/sales_list. Overlay write:
POST /api/metrics/sales_list_notes. Welcome call write:
POST /api/metrics/sales_list_welcome_calls.
"""

from __future__ import annotations

import sys
from datetime import datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

API_DIR = Path(__file__).resolve().parent
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from dashboard_nav import dashboard_nav_css, render_dashboard_nav

MONTH_DROPDOWN_COUNT = 24


def recent_month_options(now: datetime, count: int = MONTH_DROPDOWN_COUNT) -> list[dict[str, object]]:
    year = now.year
    month = now.month
    options: list[dict[str, object]] = []
    for _ in range(max(0, int(count))):
        options.append(
            {
                "year": year,
                "month": month,
                "value": f"{year:04d}-{month:02d}",
                "label": datetime(year, month, 1).strftime("%b %Y"),
            }
        )
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    return options


def render_html(
    timeframe: str = "all",
    year: int | None = None,
    month: int | None = None,
    quarter: int | None = None,
    installer: str = "all",
    salesperson: str = "",
) -> str:
    nav_css = dashboard_nav_css()
    nav_html = render_dashboard_nav("sales_list")
    now = datetime.now(ZoneInfo("America/New_York"))
    year = int(year) if year else now.year
    month = int(month) if month else now.month
    quarter = int(quarter) if quarter else ((month - 1) // 3) + 1
    timeframe = (timeframe or "all").strip().lower().replace("_", "-")
    if timeframe in {"this-year", "thisyear"}:
        timeframe = "year"
    if timeframe not in {"all", "year", "month"}:
        timeframe = "all"
    selected_month = f"{year:04d}-{month:02d}" if timeframe == "month" else ""
    month_options = recent_month_options(now)
    if selected_month and selected_month not in {item["value"] for item in month_options}:
        month_options.append(
            {
                "year": year,
                "month": month,
                "value": selected_month,
                "label": datetime(year, month, 1).strftime("%b %Y"),
            }
        )
    month_options_html = '<option value="">Month…</option>' + "".join(
        (
            f'<option value="{item["value"]}"'
            f'{" selected" if item["value"] == selected_month else ""}>'
            f'{item["label"]}</option>'
        )
        for item in month_options
    )
    html = r"""<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Happy Solar — Sales List</title>
  <style>
    :root {
      --bg:#f5f7fa; --card:#fff; --border:#e8ecf0; --text:#111827; --muted:#6b7280; --muted2:#9ca3af;
      --green:#00C853; --blue:#2196F3;
    }
    body { font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif; margin:0; background:var(--bg); color:var(--text); }
    .wrap { padding:22px; max-width:1700px; margin:0 auto; }
    .topbar { display:flex; align-items:flex-start; justify-content:space-between; gap:18px; flex-wrap:wrap; padding:18px 20px; border-radius:14px; background:var(--card); border:1px solid var(--border); box-shadow:0 1px 3px rgba(17,24,39,.05); }
    .title { font-size:22px; font-weight:900; color:#1a2b4a; letter-spacing:-.02em; }
    .subtitle { margin-top:4px; color:var(--muted); font-size:13px; max-width:900px; }
    .accentline { height:3px; width:220px; border-radius:999px; background:linear-gradient(90deg,var(--green) 0%, var(--blue) 55%, rgba(33,150,243,0) 100%); margin-top:10px; }
__DASHBOARD_NAV_CSS__
    .navbtn { display:inline-flex; align-items:center; padding:9px 12px; border-radius:12px; border:1px solid var(--border); background:#fff; color:#1f2937; font-size:13px; font-weight:800; text-decoration:none; }
    .navbtn.active { background:rgba(0,200,83,.10); border-color:rgba(0,200,83,.45); color:#0a7a34; }
    .filters { display:flex; align-items:center; gap:10px; flex-wrap:wrap; }
    .filter { display:flex; align-items:center; gap:8px; }
    .filter-label { font-size:12px; color:var(--muted); background:#f0f2f5; padding:9px 10px; border-radius:10px; border:1px solid var(--border); }
    select, button, textarea, input[type="search"], input.dash-field { background:var(--card); color:var(--text); border:1px solid var(--border); border-radius:10px; padding:9px 12px; font-size:13px; }
    select.monthpick { min-width:132px; }
    button { background:#0a7a34; border-color:#0a7a34; color:#fff; font-weight:900; cursor:pointer; }
    button.tab { background:#fff; color:#1f2937; border-color:var(--border); font-weight:800; }
    button.tab.active { background:rgba(0,200,83,.10); border-color:rgba(0,200,83,.45); color:#0a7a34; }
    .tabs { display:flex; gap:8px; flex-wrap:wrap; }
    .grid { display:grid; grid-template-columns:repeat(12,1fr); gap:14px; margin-top:14px; }
    .card { background:var(--card); border:1px solid var(--border); border-radius:14px; padding:16px 18px; box-shadow:0 1px 3px rgba(17,24,39,.06); }
    .span-3 { grid-column:span 3; } .span-12 { grid-column:span 12; }
    .card-title { font-size:13px; font-weight:800; color:var(--muted); }
    .kpi { font-size:42px; font-weight:950; margin-top:8px; letter-spacing:-.02em; }
    .meta { margin-top:6px; color:var(--muted2); font-size:12px; }
    .tableWrap { overflow:auto; max-height:70vh; border:1px solid var(--border); border-radius:12px; }
    table { width:100%; border-collapse:collapse; min-width:1600px; }
    th, td { border-bottom:1px solid var(--border); padding:9px 10px; text-align:left; font-size:13px; vertical-align:top; }
    th { color:#64748b; font-weight:900; background:#fafbfc; position:sticky; top:0; z-index:1; white-space:nowrap; }
    td.notes { max-width:260px; white-space:pre-wrap; word-break:break-word; }
    td.dashboard-note { min-width:220px; }
    td.dash-edit { min-width:170px; }
    textarea.dash-note { width:100%; min-height:64px; resize:vertical; font-family:inherit; }
    input.dash-field { width:100%; padding:7px 8px; box-sizing:border-box; }
    .note-status { display:block; margin-top:4px; font-size:11px; color:var(--muted2); min-height:14px; }
    .note-status.ok { color:#0a7a34; }
    .note-status.err { color:#b91c1c; }
    .table-toolbar { display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; margin-bottom:10px; }
    .searchbox { min-width:260px; width:min(420px, 100%); }
    button.sortbtn { background:#fff; color:#1f2937; border-color:var(--border); font-weight:800; }
    th.sortable { cursor:pointer; user-select:none; }
    th.sortable:hover { color:#0a7a34; }
    th.sortable .sort-ind { color:#0a7a34; font-weight:900; }
    a.clientlink { color:#0a7a34; font-weight:800; text-decoration:none; }
    a.clientlink:hover { text-decoration:underline; }
    .jsonlink { color:#0a7a34; font-weight:800; text-decoration:none; }
    td.welcome-call { min-width:168px; }
    .wc-badge { display:inline-block; margin:0 4px 6px 0; padding:2px 7px; border-radius:999px; font-size:11px; font-weight:800; line-height:1.4; white-space:nowrap; }
    .wc-needs { background:#f3f4f6; color:#4b5563; }
    .wc-outcome { background:#e8f1fe; color:#1d4ed8; }
    .wc-risk-low { background:#dcfce7; color:#0a7a34; }
    .wc-risk-med { background:#fef3c7; color:#92400e; }
    .wc-risk-high { background:#fee2e2; color:#b91c1c; }
    button.welcome-btn { display:inline-flex; background:#fff; color:#0a7a34; border-color:rgba(0,200,83,.45); font-weight:800; padding:6px 10px; }
    .welcome-backdrop { display:none; position:fixed; inset:0; background:rgba(17,24,39,.45); z-index:10000; align-items:flex-start; justify-content:center; padding:40px 16px; overflow:auto; }
    .welcome-backdrop.open { display:flex; }
    .welcome-card { background:#fff; border-radius:14px; border:1px solid var(--border); max-width:560px; width:100%; padding:18px 20px; box-shadow:0 12px 40px rgba(17,24,39,.18); }
    .welcome-card h2 { margin:0; font-size:18px; color:#1a2b4a; }
    .welcome-customer { margin:6px 0 0; font-size:14px; font-weight:800; }
    .welcome-card label { display:block; font-size:12px; font-weight:800; color:var(--muted); margin-top:12px; }
    .welcome-card select, .welcome-card textarea, .welcome-card input { width:100%; box-sizing:border-box; margin-top:4px; }
    .welcome-card textarea { min-height:96px; resize:vertical; font-family:inherit; }
    .welcome-history { margin-top:16px; border-top:1px solid var(--border); padding-top:10px; }
    .welcome-history h3 { margin:0 0 6px; font-size:13px; color:var(--muted); }
    .welcome-entry { padding:8px 0; border-bottom:1px solid var(--border); font-size:13px; }
    .welcome-entry .when { color:var(--muted2); font-size:11px; }
    .welcome-actions { display:flex; gap:8px; margin-top:14px; align-items:center; flex-wrap:wrap; }
    button.welcome-cancel { background:#fff; color:#1f2937; border-color:var(--border); font-weight:800; }
    button:disabled { opacity:.6; cursor:progress; }
    body.oc-root .welcome-card { background:#0d293f; color:#f1f6ff; border-color:#2b4e66; }
    body.oc-root .welcome-card h2,
    body.oc-root .welcome-customer { color:#f1f6ff; }
    body.oc-root .welcome-card label,
    body.oc-root .welcome-history h3,
    body.oc-root .welcome-entry .when { color:#91abc0; }
    body.oc-root .welcome-entry { color:#d5e3ec; border-bottom-color:#1b384c; }
    body.oc-root .welcome-history { border-top-color:#1b384c; }
    body.oc-root .welcome-card textarea,
    body.oc-root .welcome-card input,
    body.oc-root .welcome-card select { background:#091e30; color:#f1f6ff; border-color:#29485e; }
    body.oc-root button.welcome-cancel { background:#0c3045; color:#f1f6ff; border-color:#36657a; }
    @media (max-width:980px) { .span-3,.span-12 { grid-column:span 12; } }
    @media (max-width:640px) { .wrap { padding:12px; } .topbar { padding:12px; } .title { font-size:20px; } .kpi { font-size:34px; } }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="topbar">
      <div>
        <div class="title">Sales List</div>
        <div class="subtitle">Live GHL sales board for Essential, Momentum, and 3rd Roc. Defaults to all-time sales and All installers. Grain matches locked Sales / Essential Sales (distinct contact, Sold / Sale Cancelled). Dashboard notes, email, phone, WC, ASI Tyler, and welcome call logs save to Firestore only — GHL appointment notes stay read-only.</div>
        <div class="accentline"></div>
__DASHBOARD_NAV_HTML__
      </div>
      <div class="filters">
        <div class="filter"><div class="filter-label">Installer</div>
          <div class="tabs" id="installerTabs">
            <button type="button" class="tab" data-installer="all">All</button>
            <button type="button" class="tab" data-installer="essential">Essential</button>
            <button type="button" class="tab" data-installer="momentum">Momentum</button>
            <button type="button" class="tab" data-installer="3rd_roc">3rd Roc</button>
          </div>
        </div>
        <div class="filter"><div class="filter-label">Timeframe</div>
          <div class="tabs" id="timeframeTabs">
            <button type="button" class="tab" data-timeframe="all">All time</button>
            <button type="button" class="tab" data-timeframe="year">This year</button>
          </div>
        </div>
        <div class="filter" id="monthFilter">
          <select id="month" class="monthpick" aria-label="Month">__MONTH_OPTIONS__</select>
        </div>
        <div class="filter"><div class="filter-label">Salesperson</div><select id="salesperson"></select></div>
        <button id="apply">Apply</button>
      </div>
    </div>

    <div class="grid">
      <div class="card span-3">
        <div class="card-title">Sales</div>
        <div class="kpi" id="result">—</div>
        <div class="meta" id="windowMeta">Locked Sales grain</div>
      </div>
      <div class="card span-3">
        <div class="card-title">Rows</div>
        <div class="kpi" id="rowCount">—</div>
        <div class="meta" id="rowMeta">Filtered row count</div>
      </div>
      <div class="card span-12">
        <div class="card-title">Sales list</div>
        <div class="table-toolbar">
          <div class="meta">Essential-tab columns plus welcome call status, editable WC, email, phone, ASI Tyler, and Dashboard notes. <a class="jsonlink" id="jsonLink" href="#">JSON</a></div>
          <div class="filters">
            <div class="filter"><div class="filter-label">Search</div>
              <input type="search" id="searchBox" class="searchbox" placeholder="Name, address, email, phone…" autocomplete="off" />
            </div>
            <div class="filter"><div class="filter-label">Date sold</div>
              <button type="button" class="sortbtn" id="sortBtn" aria-pressed="false">Oldest first</button>
            </div>
          </div>
        </div>
        <div class="tableWrap"><table id="salesTable"></table></div>
      </div>
    </div>
  </div>
  <div id="welcomePanel" class="welcome-backdrop" aria-hidden="true">
    <div class="welcome-card" role="dialog" aria-modal="true" aria-labelledby="welcomeTitle">
      <h2 id="welcomeTitle">Welcome call</h2>
      <p id="welcomeCustomer" class="welcome-customer"></p>
      <form id="welcomeForm">
        <label for="welcomeOutcome">Outcome
          <select id="welcomeOutcome" required>
            <option value="">Select outcome…</option>
            <option>Completed</option>
            <option>No Answer - Attempt 1</option>
            <option>No Answer - Attempt 2</option>
            <option>No Answer - Attempt 3</option>
          </select>
        </label>
        <label for="welcomeNotes">Notes
          <textarea id="welcomeNotes" maxlength="4000" placeholder="What happened on the call"></textarea>
        </label>
        <label for="welcomeRisk">Cancel sentiment
          <select id="welcomeRisk" required>
            <option value="">Select risk…</option>
            <option>Low risk</option>
            <option>Medium risk</option>
            <option>High risk</option>
          </select>
        </label>
        <label for="welcomeLoggedBy">Logged by
          <input id="welcomeLoggedBy" maxlength="80" required autocomplete="name" placeholder="Your name" />
        </label>
        <div class="welcome-history">
          <h3>Call history</h3>
          <div id="welcomeHistory"></div>
        </div>
        <div class="welcome-actions">
          <button type="submit" id="welcomeSave">Save welcome call</button>
          <button type="button" class="welcome-cancel" id="welcomeCancel">Cancel</button>
          <span id="welcomeStatus" class="note-status"></span>
        </div>
      </form>
    </div>
  </div>
  <a href="/api/settings#secret-lab" title="Secret Lab" aria-label="Secret Lab" style="position:fixed; right:12px; bottom:10px; z-index:9999; width:34px; height:34px; display:flex; align-items:center; justify-content:center; border-radius:999px; border:1px solid #d1d5db; background:rgba(255,255,255,.38); color:#475569; text-decoration:none; font-size:16px; backdrop-filter: blur(2px); opacity:.35;">🧪</a>
<script>
var currentYear = __NOW_YEAR__;
var defaultYear = __YEAR__;
var defaultMonth = __MONTH__;
var defaultTimeframe = "__TIMEFRAME__";
var defaultInstaller = "__INSTALLER__";
var defaultSalesperson = "__SALESPERSON__";
var monthSel = document.getElementById('month');
var salespersonSel = document.getElementById('salesperson');
var installer = defaultInstaller || 'all';
var timeframe = defaultTimeframe || 'all';
var allRows = [];
var allColumns = [];
var grainResult = '—';
var tabRowCount = 0;
var searchQuery = '';
var sortDesc = false;
var searchTimer = null;
function setOptions(sel, options, value) {
  sel.innerHTML = '';
  options.forEach(function(opt) {
    var o = document.createElement('option');
    o.value = String(opt.value);
    o.textContent = opt.label;
    if (String(opt.value) === String(value)) o.selected = true;
    sel.appendChild(o);
  });
}
function selectedMonthValue() {
  return String(monthSel.value || '').trim();
}
function parseMonthValue(value) {
  var match = /^(\d{4})-(\d{2})$/.exec(String(value || ''));
  if (!match) return null;
  return { year: match[1], month: String(parseInt(match[2], 10)) };
}
setOptions(salespersonSel, [{value: '', label: 'All'}], defaultSalesperson);
function esc(v) {
  return String(v == null ? '' : v)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}
function markTabs() {
  document.querySelectorAll('#installerTabs .tab').forEach(function(btn) {
    btn.classList.toggle('active', btn.getAttribute('data-installer') === installer);
  });
  document.querySelectorAll('#timeframeTabs .tab').forEach(function(btn) {
    btn.classList.toggle('active', btn.getAttribute('data-timeframe') === timeframe);
  });
  if (timeframe !== 'month' && selectedMonthValue()) monthSel.value = '';
}
function query() {
  var params = new URLSearchParams({
    timeframe: timeframe,
    installer: installer
  });
  if (timeframe === 'month') {
    var picked = parseMonthValue(selectedMonthValue());
    if (picked) {
      params.set('year', picked.year);
      params.set('month', picked.month);
    }
  } else if (timeframe === 'year') {
    params.set('year', String(currentYear));
  }
  if (salespersonSel.value) params.set('salesperson', salespersonSel.value);
  return params.toString();
}
function syncPageUrl() {
  if (!window.history || !window.history.replaceState) return;
  var next = '/api/sales_list' + (query() ? '?' + query() : '');
  window.history.replaceState({}, '', next);
}
// oc_raw=1 keeps the shared Data Center date filter (hsOpsFilters / page URL start+end)
// out of Sales List requests: this page has its own Timeframe/Month controls, and an
// injected start/end would otherwise bound "All time". Guarded by tests/test_sales_list_shared_filter.py.
function metricsQuery() {
  var params = new URLSearchParams(query());
  params.set('oc_raw', '1');
  return params.toString();
}
function viewQuery() {
  var params = new URLSearchParams(metricsQuery());
  if (searchQuery) params.set('q', searchQuery);
  params.set('order', sortDesc ? 'desc' : 'asc');
  return params.toString();
}
function digitsOnly(v) {
  return String(v == null ? '' : v).replace(/\D/g, '');
}
function ghlContactHref(row) {
  var url = String((row && row.ghlContactUrl) || '');
  if (/^https:\/\/app\.gohighlevel\.com\/v2\/location\/[A-Za-z0-9_-]+\/contacts\/detail\/[A-Za-z0-9_-]+$/.test(url)) {
    return url;
  }
  return '';
}
function welcomeBlob(row) {
  var parts = [row.welcomeCallOutcome, row.welcomeCallRisk, row.welcomeCallBy];
  var calls = row.welcomeCalls || [];
  for (var i = 0; i < calls.length; i++) {
    var call = calls[i] || {};
    parts.push(call.outcome, call.risk, call.loggedBy, call.notes);
  }
  return parts.join(' ');
}
function identityBlob(row) {
  return [
    row.client, row.address, row.email, row.phone,
    row.salesperson, row.installer, row.contactId,
    row.notes, row.dashboardNote, row.wc, row.asiTyler, row.saleType,
    welcomeBlob(row)
  ].join(' ').toLowerCase();
}
function rowMatchesSearch(row, q) {
  q = String(q || '').trim().toLowerCase();
  if (!q) return true;
  if (identityBlob(row).indexOf(q) !== -1) return true;
  var qd = digitsOnly(q);
  return qd.length >= 4 && digitsOnly(row.phone).indexOf(qd) !== -1;
}
function visibleRows() {
  var rows = allRows.filter(function(r) { return rowMatchesSearch(r, searchQuery); });
  rows.sort(function(a, b) {
    var da = String(a.submissionDate || '');
    var db = String(b.submissionDate || '');
    if (da !== db) return sortDesc ? db.localeCompare(da) : da.localeCompare(db);
    var ca = String(a.client || '').toLowerCase();
    var cb = String(b.client || '').toLowerCase();
    if (ca !== cb) return ca.localeCompare(cb);
    return String(a.contactId || '').localeCompare(String(b.contactId || ''));
  });
  return rows;
}
function markSort() {
  var btn = document.getElementById('sortBtn');
  btn.textContent = sortDesc ? 'Newest first' : 'Oldest first';
  btn.setAttribute('aria-pressed', sortDesc ? 'true' : 'false');
}
function renderVisible() {
  var wrap = document.querySelector('.tableWrap');
  var top = wrap ? wrap.scrollTop : 0;
  var left = wrap ? wrap.scrollLeft : 0;
  var rows = visibleRows();
  renderTable(document.getElementById('salesTable'), allColumns, rows);
  if (wrap) {
    wrap.scrollTop = top;
    wrap.scrollLeft = left;
  }
  document.getElementById('rowCount').textContent = String(rows.length);
  var suffix = searchQuery ? (' · search "' + searchQuery + '"') : '';
  document.getElementById('rowMeta').textContent = 'Locked grain ' + String(grainResult) + ' · filtered ' + String(tabRowCount) + ' · showing ' + String(rows.length) + suffix;
  document.getElementById('jsonLink').href = '/api/metrics/sales_list?' + viewQuery();
  markSort();
}
function renderTable(el, columns, rows) {
  var html = '<thead><tr>';
  columns.forEach(function(c) {
    if (c.key === 'submissionDate') {
      html += '<th class="sortable" data-sort="submissionDate" title="Sort by date sold">' + esc(c.label) + ' <span class="sort-ind">' + (sortDesc ? '▼' : '▲') + '</span></th>';
    } else {
      html += '<th>' + esc(c.label) + '</th>';
    }
  });
  html += '</tr></thead><tbody>';
  if (!rows || !rows.length) {
    html += '<tr><td colspan="' + columns.length + '">No sales in this window.</td></tr>';
  } else {
    rows.forEach(function(r) {
      html += '<tr data-contact="' + esc(r.contactId || '') + '">';
      columns.forEach(function(c) {
        var cid = String(r.contactId || '');
        if (c.key === 'dashboardNote') {
          html += '<td class="dashboard-note">';
          if (cid) {
            html += '<textarea class="dash-note" data-contact="' + esc(cid) + '" data-field="note" data-original="' + esc(r.dashboardNote) + '" aria-label="Dashboard notes">' + esc(r.dashboardNote) + '</textarea>';
            html += '<span class="note-status" data-status-for="note:' + esc(cid) + '"></span>';
          }
          html += '</td>';
        } else if (c.key === 'client') {
          var href = ghlContactHref(r);
          html += '<td>';
          if (href) {
            html += '<a class="clientlink" href="' + esc(href) + '" target="_blank" rel="noopener">' + esc(r.client) + '</a>';
          } else {
            html += esc(r.client);
          }
          html += '</td>';
        } else if (c.key === 'wc' || c.key === 'email' || c.key === 'phone') {
          html += '<td class="dash-edit">';
          if (cid) {
            html += '<input class="dash-field" data-contact="' + esc(cid) + '" data-field="' + esc(c.key) + '" data-original="' + esc(r[c.key]) + '" aria-label="' + esc(c.label) + '" value="' + esc(r[c.key]) + '" />';
            html += '<span class="note-status" data-status-for="' + esc(c.key) + ':' + esc(cid) + '"></span>';
          } else {
            html += esc(r[c.key]);
          }
          html += '</td>';
        } else if (c.key === 'asiTyler') {
          html += '<td class="dash-edit">';
          if (cid) {
            var asi = (r.asiTyler === 'Yes' || r.asiTyler === 'No') ? r.asiTyler : '';
            html += '<select class="dash-field" data-contact="' + esc(cid) + '" data-field="asiTyler" data-original="' + esc(asi) + '" aria-label="ASI Tyler">';
            html += '<option value=""' + (asi === '' ? ' selected' : '') + '></option>';
            html += '<option value="Yes"' + (asi === 'Yes' ? ' selected' : '') + '>Yes</option>';
            html += '<option value="No"' + (asi === 'No' ? ' selected' : '') + '>No</option>';
            html += '</select>';
            html += '<span class="note-status" data-status-for="asiTyler:' + esc(cid) + '"></span>';
          } else {
            html += esc(r.asiTyler);
          }
          html += '</td>';
        } else if (c.key === 'welcomeCall') {
          html += '<td class="welcome-call">';
          if (cid) {
            if (r.welcomeCallOutcome) {
              html += '<span class="wc-badge wc-outcome">' + esc(r.welcomeCallOutcome) + '</span>';
            } else {
              html += '<span class="wc-badge wc-needs">Needs call</span>';
            }
            if (r.welcomeCallRisk) {
              var riskClass = 'wc-risk-low';
              if (r.welcomeCallRisk === 'High risk') riskClass = 'wc-risk-high';
              else if (r.welcomeCallRisk === 'Medium risk') riskClass = 'wc-risk-med';
              html += '<span class="wc-badge ' + riskClass + '">' + esc(r.welcomeCallRisk) + '</span>';
            }
            html += '<button type="button" class="welcome-btn" data-contact="' + esc(cid) + '">Welcome Call</button>';
          }
          html += '</td>';
        } else if (c.key === 'saleType') {
          html += '<td>' + (r.saleType ? esc(r.saleType) : '&mdash;') + '</td>';
        } else {
          var cls = (c.key === 'notes') ? ' class="notes"' : '';
          html += '<td' + cls + '>' + esc(r[c.key]) + '</td>';
        }
      });
      html += '</tr>';
    });
  }
  html += '</tbody>';
  el.innerHTML = html;
  var dateHead = el.querySelector('th.sortable');
  if (dateHead) {
    dateHead.addEventListener('click', function() {
      sortDesc = !sortDesc;
      renderVisible();
    });
  }
  el.querySelectorAll('button.welcome-btn').forEach(function(btn) {
    btn.addEventListener('click', function() {
      openWelcome(btn.getAttribute('data-contact') || '');
    });
  });
  el.querySelectorAll('textarea.dash-note, input.dash-field, select.dash-field').forEach(function(field) {
    field.addEventListener('blur', function() {
      if (field.tagName === 'SELECT') return;
      saveField(field);
    });
    field.addEventListener('change', function() {
      if (field.tagName === 'SELECT') saveField(field);
    });
    field.addEventListener('keydown', function(ev) {
      if (ev.key === 'Enter' && field.tagName === 'INPUT') {
        ev.preventDefault();
        field.blur();
      }
      if ((ev.metaKey || ev.ctrlKey) && ev.key === 'Enter') {
        ev.preventDefault();
        field.blur();
      }
    });
  });
}
function setFieldStatus(contactId, field, text, kind) {
  var el = document.querySelector('[data-status-for="' + field + ':' + contactId + '"]');
  if (!el) return;
  el.textContent = text;
  el.className = 'note-status' + (kind ? ' ' + kind : '');
}
function rememberField(contactId, field, value) {
  allRows.forEach(function(row) {
    if (String(row.contactId || '') !== String(contactId)) return;
    if (field === 'note') row.dashboardNote = value;
    else row[field] = value;
  });
}
async function saveField(el) {
  var contactId = el.getAttribute('data-contact') || '';
  var field = el.getAttribute('data-field') || '';
  if (!contactId || !field) return;
  var next = el.value;
  if (next === (el.getAttribute('data-original') || '')) return;
  var body = { contactId: contactId };
  body[field] = next;
  setFieldStatus(contactId, field, 'Saving…', '');
  var res = await fetch('/api/metrics/sales_list_notes', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body)
  });
  var data = {};
  try { data = await res.json(); } catch (_err) { data = {}; }
  if (!res.ok || data.ok === false) {
    setFieldStatus(contactId, field, data.error || 'Save failed', 'err');
    if (el.tagName === 'SELECT') el.value = el.getAttribute('data-original') || '';
    return;
  }
  rememberField(contactId, field, next);
  el.setAttribute('data-original', next);
  setFieldStatus(contactId, field, 'Saved', 'ok');
}
async function saveNote(area) {
  if (!area.getAttribute('data-field')) area.setAttribute('data-field', 'note');
  return saveField(area);
}
var welcomeContactId = '';
function rowByContact(contactId) {
  for (var i = 0; i < allRows.length; i++) {
    if (String(allRows[i].contactId || '') === String(contactId)) return allRows[i];
  }
  return null;
}
function setWelcomeStatus(text, kind) {
  var el = document.getElementById('welcomeStatus');
  el.textContent = text;
  el.className = 'note-status' + (kind ? ' ' + kind : '');
}
function riskBadgeClass(risk) {
  if (risk === 'High risk') return 'wc-risk-high';
  if (risk === 'Medium risk') return 'wc-risk-med';
  if (risk === 'Low risk') return 'wc-risk-low';
  return 'wc-needs';
}
function renderWelcomeHistory(calls) {
  var el = document.getElementById('welcomeHistory');
  if (!calls || !calls.length) {
    el.innerHTML = '<div class="meta">No welcome calls yet.</div>';
    return;
  }
  var html = '';
  calls.forEach(function(call, index) {
    var when = String(call.loggedAt || '').replace('T', ' ').replace('Z', ' UTC');
    html += '<div class="welcome-entry">';
    html += '<div><span class="wc-badge wc-outcome">' + esc(call.outcome) + '</span>';
    html += '<span class="wc-badge ' + riskBadgeClass(call.risk) + '">' + esc(call.risk) + '</span></div>';
    html += '<div class="when">' + esc(String(index + 1) + '. ' + (call.loggedBy || 'Unknown') + (when ? ' · ' + when : '')) + '</div>';
    if (call.notes) html += '<div>' + esc(call.notes) + '</div>';
    html += '</div>';
  });
  el.innerHTML = html;
}
// Mirrors welcome_call_local_date in api/metrics/sales_list.py: date-only loggedAt is
// used as-is, ISO timestamps become the America/New_York calendar date, '' if unknown.
function welcomeCallDate(loggedAt) {
  var text = String(loggedAt == null ? '' : loggedAt).trim();
  if (!text) return '';
  if (/^\d{4}-\d{2}-\d{2}$/.test(text)) return text;
  if (/T\d{2}:\d{2}(:\d{2}(\.\d+)?)?$/.test(text)) text += 'Z';
  var ms = Date.parse(text);
  if (isNaN(ms)) return '';
  try {
    var parts = {};
    new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit' })
      .formatToParts(new Date(ms))
      .forEach(function(p) { parts[p.type] = p.value; });
    return parts.year + '-' + parts.month + '-' + parts.day;
  } catch (_err) {
    return '';
  }
}
// Mirrors current_welcome_call: the latest call (stored order) logged on or after the
// row's current Sold Date sets the status; calls from before a re-sale are history only.
// Unknown loggedAt still counts. No usable Sold Date -> plain latest call.
function currentWelcomeCall(calls, soldDate) {
  calls = calls || [];
  var sold = String(soldDate == null ? '' : soldDate).trim();
  if (!/^\d{4}-\d{2}-\d{2}$/.test(sold)) return calls.length ? calls[calls.length - 1] : null;
  for (var i = calls.length - 1; i >= 0; i--) {
    var call = calls[i];
    if (!call) continue;
    var logged = welcomeCallDate(call.loggedAt);
    if (!logged || logged >= sold) return call;
  }
  return null;
}
function applyWelcome(contactId, data) {
  var calls = data.welcomeCalls || [];
  if (!calls.length && data.latest) calls = [data.latest];
  allRows.forEach(function(row) {
    if (String(row.contactId || '') !== String(contactId)) return;
    var current = currentWelcomeCall(calls, row.submissionDate) || {};
    row.welcomeCalls = calls;
    row.welcomeCallOutcome = current.outcome || '';
    row.welcomeCallRisk = current.risk || '';
    row.welcomeCallAt = current.loggedAt || '';
    row.welcomeCallBy = current.loggedBy || '';
  });
  renderVisible();
}
function closeWelcome() {
  welcomeContactId = '';
  var panel = document.getElementById('welcomePanel');
  panel.classList.remove('open');
  panel.setAttribute('aria-hidden', 'true');
  setWelcomeStatus('', '');
}
async function openWelcome(contactId) {
  var row = rowByContact(contactId);
  if (!row) return;
  welcomeContactId = contactId;
  document.getElementById('welcomeCustomer').textContent = row.client || 'Customer';
  document.getElementById('welcomeOutcome').value = '';
  document.getElementById('welcomeNotes').value = '';
  document.getElementById('welcomeRisk').value = '';
  setWelcomeStatus('', '');
  var panel = document.getElementById('welcomePanel');
  panel.classList.add('open');
  panel.setAttribute('aria-hidden', 'false');
  renderWelcomeHistory(row.welcomeCalls || []);
  document.getElementById('welcomeOutcome').focus();
  try {
    var res = await fetch('/api/metrics/sales_list_welcome_calls?contactId=' + encodeURIComponent(contactId));
    var data = {};
    try { data = await res.json(); } catch (_err) { data = {}; }
    if (!res.ok || data.ok === false || welcomeContactId !== contactId) return;
    applyWelcome(contactId, data);
    renderWelcomeHistory(data.welcomeCalls || []);
  } catch (_err) {}
}
async function saveWelcome() {
  var contactId = welcomeContactId;
  if (!contactId) return;
  var outcome = document.getElementById('welcomeOutcome').value;
  var notes = document.getElementById('welcomeNotes').value;
  var risk = document.getElementById('welcomeRisk').value;
  var loggedBy = document.getElementById('welcomeLoggedBy').value;
  var saveBtn = document.getElementById('welcomeSave');
  saveBtn.disabled = true;
  setWelcomeStatus('Saving…', '');
  try {
    var res = await fetch('/api/metrics/sales_list_welcome_calls', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        contactId: contactId,
        outcome: outcome,
        notes: notes,
        risk: risk,
        loggedBy: loggedBy
      })
    });
    var data = {};
    try { data = await res.json(); } catch (_err) { data = {}; }
    if (!res.ok || data.ok === false) {
      setWelcomeStatus(data.error || 'Save failed', 'err');
      return;
    }
    try { localStorage.setItem('salesListWelcomeLoggedBy', loggedBy); } catch (_err) {}
    applyWelcome(contactId, data);
    document.getElementById('welcomeOutcome').value = '';
    document.getElementById('welcomeNotes').value = '';
    document.getElementById('welcomeRisk').value = '';
    renderWelcomeHistory(data.welcomeCalls || []);
    setWelcomeStatus('Saved', 'ok');
  } catch (_err) {
    setWelcomeStatus('Save failed', 'err');
  } finally {
    saveBtn.disabled = false;
  }
}
async function load() {
  try {
  document.getElementById('jsonLink').href = '/api/metrics/sales_list?' + viewQuery();
  var res = await fetch('/api/metrics/sales_list?' + metricsQuery());
  if (!res) return;
  var data = await res.json();
  if (!res.ok) {
    document.getElementById('result').textContent = 'Error';
    document.getElementById('rowCount').textContent = '—';
    document.getElementById('windowMeta').textContent = data.error || 'Failed to load';
    return;
  }
  grainResult = data.result == null ? '—' : data.result;
  allRows = data.rows || [];
  allColumns = data.columns || [];
  tabRowCount = data.sales_count != null ? data.sales_count : allRows.length;
  document.getElementById('result').textContent = String(grainResult);
  var start = String(data.window_start_local || '').slice(0, 10);
  var end = String(data.window_end_local || '').slice(0, 10);
  var locked = data.debug && data.debug.sales_result != null ? data.debug.sales_result : data.result;
  grainResult = locked == null ? grainResult : locked;
  var frame = data.timeframe === 'all' ? 'All time' : (data.timeframe === 'year' ? 'This year' : (data.timeframe === 'month' ? 'Month' : (data.timeframe === 'quarter' ? 'Quarter' : (data.timeframe || ''))));
  if (data.timeframe === 'month' && data.year && data.month) {
    frame = new Date(Number(data.year), Number(data.month) - 1, 1).toLocaleString('en-US', {month: 'short', year: 'numeric'});
  }
  document.getElementById('windowMeta').textContent = (frame ? frame + ' · ' : '') + start + ' to ' + end + ' (' + (data.timezone || '') + ')';
  syncPageUrl();
  var people = [{value: '', label: 'All'}].concat((data.salespeople || []).map(function(name) {
    return {value: name, label: name};
  }));
  var keep = salespersonSel.value || defaultSalesperson;
  setOptions(salespersonSel, people, keep);
  defaultSalesperson = keep;
  renderVisible();
  } catch (error) {
    if (error && error.name === 'AbortError') return;
    throw error;
  }
}
document.getElementById('apply').addEventListener('click', load);
document.getElementById('sortBtn').addEventListener('click', function() {
  sortDesc = !sortDesc;
  document.getElementById('jsonLink').href = '/api/metrics/sales_list?' + viewQuery();
  renderVisible();
});
document.getElementById('searchBox').addEventListener('input', function(ev) {
  searchQuery = ev.target.value || '';
  if (searchTimer) clearTimeout(searchTimer);
  searchTimer = setTimeout(function() {
    document.getElementById('jsonLink').href = '/api/metrics/sales_list?' + viewQuery();
    renderVisible();
  }, 120);
});
document.querySelectorAll('#installerTabs .tab').forEach(function(btn) {
  btn.addEventListener('click', function() {
    installer = btn.getAttribute('data-installer') || 'all';
    markTabs();
    load();
  });
});
document.querySelectorAll('#timeframeTabs .tab').forEach(function(btn) {
  btn.addEventListener('click', function() {
    timeframe = btn.getAttribute('data-timeframe') || 'all';
    monthSel.value = '';
    markTabs();
    load();
  });
});
monthSel.addEventListener('change', function() {
  var picked = parseMonthValue(selectedMonthValue());
  if (!picked) {
    timeframe = 'all';
  } else {
    timeframe = 'month';
    defaultYear = Number(picked.year);
    defaultMonth = Number(picked.month);
  }
  markTabs();
  load();
});
document.getElementById('welcomeForm').addEventListener('submit', function(ev) {
  ev.preventDefault();
  saveWelcome();
});
document.getElementById('welcomeCancel').addEventListener('click', closeWelcome);
document.getElementById('welcomePanel').addEventListener('click', function(ev) {
  if (ev.target.id === 'welcomePanel') closeWelcome();
});
document.addEventListener('keydown', function(ev) {
  if (ev.key === 'Escape') closeWelcome();
});
try {
  var remembered = localStorage.getItem('salesListWelcomeLoggedBy') || '';
  if (remembered) document.getElementById('welcomeLoggedBy').value = remembered;
} catch (_err) {}
markTabs();
load();
</script>
</body>
</html>
"""
    return (
        html.replace("__NOW_YEAR__", str(now.year))
        .replace("__YEAR__", str(year))
        .replace("__MONTH__", str(month))
        .replace("__MONTH_OPTIONS__", month_options_html)
        .replace("__TIMEFRAME__", timeframe.replace('"', ""))
        .replace("__INSTALLER__", installer.replace('"', ""))
        .replace("__SALESPERSON__", salesperson.replace('"', "").replace("<", ""))
        .replace("__DASHBOARD_NAV_CSS__", nav_css)
        .replace("__DASHBOARD_NAV_HTML__", nav_html)
    )


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            qs = parse_qs(urlparse(self.path).query)
            now = datetime.now(ZoneInfo("America/New_York"))
            timeframe = (qs.get("timeframe", ["all"])[0] or "all").strip() or "all"
            year_raw = (qs.get("year", [""])[0] or "").strip()
            month_raw = (qs.get("month", [""])[0] or "").strip()
            quarter_raw = (qs.get("quarter", [""])[0] or "").strip()
            year = int(year_raw) if year_raw else now.year
            month = int(month_raw) if month_raw else now.month
            quarter = int(quarter_raw) if quarter_raw.isdigit() else None
            installer = (qs.get("installer", ["all"])[0] or "all").strip() or "all"
            salesperson = (qs.get("salesperson", [""])[0] or "").strip()
            body = render_html(timeframe, year, month, quarter, installer, salesperson).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except Exception as e:
            body = ("ERROR: " + str(e)).encode("utf-8")
            self.send_response(500)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
