# -*- coding: utf-8 -*-

"""Hidden NYHEP steps: where an enrollment is after it drops off our portal export.

Evan (Dec 2, 2026, 8:10 PM): when an enrollment goes from a visible step to off
the portal export, it is in the step that follows in the EmPower+ / NYHEP Stage
Guide (official May 2026 lifecycle). No count-based glitch hold. A returning row
uses its returned step. An explicit Cancelled stays Cancelled.
"""

from __future__ import annotations

# Step -> the step that follows it in the Stage Guide. Owner in the comment.
NYHEP_NEXT_STEP = {
    # EmPower+
    "Customer Application": "Contractor Assignment",  # -> CLEAResult
    "Contractor Assignment": "Enrollment Acceptance",  # -> contractor
    "Enrollment Acceptance": "Workscope Submission",  # -> contractor
    "Workscope Submission": "Workscope Review",  # -> CLEAResult
    "Workscope Review": "Provisional Approval",  # -> CLEAResult
    "Provisional Approval": "Final Project Submission",  # -> contractor
    "Final Project Submission": "Final Project Review",  # -> CLEAResult
    "Final Project Review": "Funding Allocations",  # -> CLEAResult (Final Technical Review only when thresholds trip)
    "Final Technical Review": "Funding Allocations",  # -> CLEAResult
    "Funding Allocations": "Payment",  # -> NYSERDA
    "Payment": "Payment",
    # Comfort Home
    "Create an Enrollment": "Assessment Started",  # -> contractor
    "Assessment Started": "Assessment Review",  # -> CLEAResult
    "Assessment Review": "Install Started",  # -> contractor
    "Install Started": "Installation Review",  # -> CLEAResult
    "Installation Review": "Installation Funding Allocations",  # -> CLEAResult
    "Installation Funding Allocations": "Payment",  # -> NYSERDA
    # Residential Energy Assessments: the guide documents no step after
    # Assessment Submission, so it is not listed and the row keeps its step.
}

HIDDEN_FIELDS = ("hidden", "lastSeenStep", "lastSeenSnapshot", "hiddenNextUnknown")


def _text(value: object) -> str:
    return str(value or "").strip()


def next_hidden_step(step: str) -> str:
    """The step after this one in the Stage Guide, or "" when the guide has none."""
    return NYHEP_NEXT_STEP.get(_text(step), "")


def hidden_row(previous: dict, previous_snapshot: str) -> dict:
    """The row an enrollment gets while it is off the export.

    A row already carried keeps its inferred step (no second advance).
    Cancelled keeps its step. Open and Closed advance one step.
    """
    row = dict(previous)
    row["onTodo"] = False
    row["stepStatus"] = ""
    row["due"] = ""
    row.pop("todoStep", None)
    if previous.get("hidden"):
        row["hidden"] = True
        return row
    step = _text(previous.get("step"))
    row["hidden"] = True
    row["lastSeenStep"] = step
    row["lastSeenSnapshot"] = _text(previous_snapshot)
    if _text(previous.get("status")).lower() in {"cancelled", "canceled"}:
        return row
    nxt = next_hidden_step(step)
    if nxt:
        row["step"] = nxt
    else:
        row["hiddenNextUnknown"] = True
    return row


def carry_hidden_steps(
    previous_projects: object,
    projects: list[dict],
    *,
    previous_snapshot: str = "",
) -> tuple[list[dict], list[dict]]:
    """Current export rows plus a hidden row for each enrollment that dropped off.

    Returns (all rows, carried rows). Rows in the current export always win.
    """
    current = [row for row in projects if isinstance(row, dict)]
    seen = {_text(row.get("id")) for row in current}
    carried: list[dict] = []
    for row in previous_projects if isinstance(previous_projects, list) else []:
        if not isinstance(row, dict):
            continue
        enrollment_id = _text(row.get("id"))
        if not enrollment_id or enrollment_id in seen:
            continue
        seen.add(enrollment_id)
        carried.append(hidden_row(row, previous_snapshot))
    return current + carried, carried


def fold_hidden_steps(snapshots: list[dict]) -> tuple[list[dict], list[dict]]:
    """Replay checks in order. Returns the last check's rows and its carried rows."""
    rows: list[dict] = []
    carried: list[dict] = []
    label = ""
    for snap in snapshots:
        if not isinstance(snap, dict):
            continue
        rows, carried = carry_hidden_steps(rows, list(snap.get("projects") or []), previous_snapshot=label)
        label = _text(snap.get("snapshot"))
    return rows, carried
