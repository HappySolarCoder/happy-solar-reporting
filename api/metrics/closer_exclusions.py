# -*- coding: utf-8 -*-

"""Closers left out of owner rollups.

Steven Emerson is an auditor. He owns opportunities, so assignedTo puts him
on closer and consultant rows. Company totals and setter-last-name credit
do not use this list. Matching collapses whitespace and casefold.
"""

from __future__ import annotations

from typing import Any


EXCLUDED_CLOSERS: tuple[dict[str, str], ...] = (
    {
        "ghl_user_id": "y39YIlgRGCJFhZkBzF0h",
        "name": "Steven Emerson",
        "role": "auditor",
    },
)


def _norm(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).split()).casefold()


def assigned_user_id(value: Any) -> str:
    """String id, or a user dict's id / userId. Empty when neither is present."""
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, dict):
        for key in ("id", "userId"):
            raw = value.get(key)
            if raw is None:
                continue
            text = " ".join(str(raw).split())
            if text:
                return text
    return ""


def is_excluded_closer(*, user_id: Any = None, name: Any = None, role: Any = None) -> bool:
    """True when this owner should be omitted from a closer rollup.

    A GHL user id match wins even if the display name is "Unknown User (...)".
    The full name matches on its own. Role matches only when it is the only
    identity supplied, so a different person with role auditor stays.
    """
    uid = _norm(user_id)
    nm = _norm(name)
    rl = _norm(role)
    for record in EXCLUDED_CLOSERS:
        record_id = _norm(record.get("ghl_user_id"))
        record_name = _norm(record.get("name"))
        record_role = _norm(record.get("role"))
        if uid and record_id and uid == record_id:
            return True
        if nm and record_name and nm == record_name:
            return True
        if rl and record_role and rl == record_role and not nm and not uid:
            return True
    return False
