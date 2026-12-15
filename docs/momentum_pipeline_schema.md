# Momentum "TPP CA Pipeline Report": schema (as of 12-10-2026)

Source: daily email from SThiesfeld@momentumsolar.com, subject "TPP CA Pipeline Report" (also arrives as "Re:" in the same thread).
To: tyler@, jeff@, brooke@, projectupdates@, projectupdates+owners@happyslr.com, TPPOps@momentumsolar.com.
Attachment: "TPP - Group CA - Pipeline and Stips Report as of MM-DD-YYYY.xlsx" (~205 KB). Every sheet has a header block (TPP Group, Report Date, totals).

| Sheet | Data rows | Content |
|---|---|---|
| Pipeline Summary | 17 stages / 5 sections | Operational Status, Count, % of Total; subtotals per section; Grand Total 107 |
| Financial Partner Milestones | 107 | Project Number, TPP Group Identifier, Sale Date, State, Customer Name, System Size, Financing, Ops Step, Sub Status, M1/M2/M3 Submitted, Approved, Paid, Status |
| Cycle Times | 7 + 7 summary, 94 per project | Stage-to-stage and contract-to-stage Avg/Min/Max/# Projects; per-project day counts |
| Milestone Review | 8 | Milestone, Current Week, Prior Week, WoW Change (W/E 12/09 vs 12/02) |
| Project Listing | 107 (28 cols) | Sectioned by the 5 sections; see columns below |
| Ops Stop Stips | 19 | Stips sheet columns + Last Notification, Total Times Notified |
| All Stips | 33 | Project Number, Rep Name, Sale Date, Customer Name, State, Savajo Status, Stip Initial Reported Date, Current Active Stip(s) (";"-separated), Finance Stip Details, Operations Stips ("STIP: ... | Holding Up: ..."), Other TPP Action Needed, Last Stip Added, Days Outanding, Ops Stop Stip |
| Stips Summary | 12 statuses, 10 stip types | Counts by Savajo Status and by Active Stip Type (45 stip instances on 33 projects) |

Project Listing columns: Project Number (TPP-CA-######), TPP Group Identifier, Sale Date, State (all NY), Rep Name, Customer Name, Current System Size (kW), Current Financing (IGS / LightReach / Participate - CASH), Current Ops Step, Sub Status, Site Assessment Date (survey; future dates = scheduled), Site Assessment Upload Date (assessment photos), Design Complete, PTI Sent/Approved, Permit Sent/Approved, Checkpoint 1 Enter/Approved, Scheduled Installed, Racking Installed, Panels Installed, Construction Complete, M2 Approved, PTO Sent/Received, Energization, M3 Approved.

Sections (12-10): Pre-Install Pipeline 64, CP1 Pending + Install 8, Post-Install Not System Energized 2, Retention / Cancelled 29, System Energized 4.
Stages: Retention 29; Permit Not Sent, PTI Ok 16; Permit Sent Not Approved, PTI Ok 13; SA Scheduled 7; Design Not Complete 6; SA Pending Review 6; CP1 Pending 5; Permit Sent Not Approved, PTI Sent Not Received 4; System Energized 4; Permit Not Sent, PTI Sent Not Received 3; SA Initial Not Scheduled 3; Permit Ok, PTI Sent Not Received 2; Permit Ok, PTI Not Sent 2; Permit Not Sent, PTI Not Sent 2; Initial Install Scheduled 2; Electric Inspection Scheduled 2; RTS 1.

Join keys: no GHL contactId/opp id. Available: Momentum Project Number, Customer Name ("First Last"), Sale Date, Rep Name (= our closer). Match to our sales is name + sale date (see api/metrics/momentum_pipeline_report.py match_tier).
## Stored snapshot additions (2026-12-14 requests)

- `retention_check` (added at ingest, read-only from the warehouse mirror): `{checked_at, total, flagged, rows: [{project_number, customer, sale_date, contact_id|null, match, uncertain, ghl_stage, ghl_stages, flag}]}`. One row per project with `ops_step == "Retention"`. Linking: `missing_sales.matched_rows` first (`match` = `sale:<tier>`), then `match_tier` against `ghl_contacts_v2` by `lastName` (queried spellings from `last_name_variants`: case variants of the report spelling, its hyphen parts and its apostrophe-free form, plus up to 30 Title-case one-letter typo spellings — confusable-letter swaps n/m and vowel pairs, adjacent transpositions, deletions — for names of 4+ letters; a fetched contact still has to pass `match_tier`, so a typo spelling links only as tier `spelling` with a compatible first name and sale dates within 7 days) (tier `name_only` = same last name + compatible first name on a contact with no Sold Date). Stage: all non-deleted `ghl_opportunities_v2` rows of that contact (`contactId in`, chunks of 30), stage names from `ghl_pipelines_v2`. `flag` is false only for Sale Cancelled (the four ids in `metrics/sales_cancellations.py`) with no Sold opp; Sold, any other stage, no opportunity and not found are flagged. `uncertain` marks household / spelling / name-only / ambiguous matches. On failure: `{"error": "retention_unavailable"}`. Snapshots before this change have no block; the page shows "Retention check not available for this report".
- View-only (not stored): `MISSING_SALES_DASHBOARD_EXCLUSIONS` hides reviewed contact_ids from "Sales missing from the report"; stip rows gain `sale_date`, `stage_since`, `days_in_stage` and `aging` (literal stage `DESIGN_COMPLETE_AGING_STAGE = "Design Complete"`, yellow > 7 days, red > 21 days; colors nothing until the intended stage is confirmed).

Contact info: none (no phone, email or street address). The parser drops any future header containing phone/email/address/street/zip/postal.
