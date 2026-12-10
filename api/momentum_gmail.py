# -*- coding: utf-8 -*-

"""Read-only Gmail fetch for the Momentum pipeline report.

One mailbox (projectupdates@happyslr.com) through an OAuth refresh token with
the gmail.readonly scope only. No send, modify, label or filter calls exist
here. Env (names only, values live in Vercel):

- MOMENTUM_GMAIL_CLIENT_ID
- MOMENTUM_GMAIL_CLIENT_SECRET
- MOMENTUM_GMAIL_REFRESH_TOKEN
- MOMENTUM_GMAIL_USER        optional, default "me"
- MOMENTUM_REPORT_QUERY      optional Gmail search override
"""

from __future__ import annotations

import base64
import json
import os
import urllib.parse
import urllib.request
from typing import Any, Callable

from metrics.momentum_pipeline_report import FILENAME_RE

TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://gmail.googleapis.com/gmail/v1/users/"
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
DEFAULT_QUERY = (
    'from:SThiesfeld@momentumsolar.com subject:"TPP CA Pipeline Report" '
    "has:attachment filename:xlsx newer_than:3d"
)
ENV_KEYS = ("MOMENTUM_GMAIL_CLIENT_ID", "MOMENTUM_GMAIL_CLIENT_SECRET", "MOMENTUM_GMAIL_REFRESH_TOKEN")

Http = Callable[[str, str, dict[str, str], bytes | None], dict[str, Any]]


def _urllib_http(method: str, url: str, headers: dict[str, str], body: bytes | None) -> dict[str, Any]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=25) as resp:  # noqa: S310 (fixed Google hosts)
        return json.loads(resp.read().decode("utf-8") or "{}")


def missing_env(env: dict[str, str] | None = None) -> list[str]:
    env = env if env is not None else os.environ
    return [k for k in ENV_KEYS if not str(env.get(k) or "").strip()]


def access_token(http: Http, env: dict[str, str] | None = None) -> str:
    env = env if env is not None else os.environ
    body = urllib.parse.urlencode({
        "client_id": env["MOMENTUM_GMAIL_CLIENT_ID"],
        "client_secret": env["MOMENTUM_GMAIL_CLIENT_SECRET"],
        "refresh_token": env["MOMENTUM_GMAIL_REFRESH_TOKEN"],
        "grant_type": "refresh_token",
    }).encode("utf-8")
    data = http("POST", TOKEN_URL, {"Content-Type": "application/x-www-form-urlencoded"}, body)
    token = str(data.get("access_token") or "")
    if not token:
        raise RuntimeError("gmail token refresh failed")
    return token


def _walk_parts(part: dict[str, Any]):
    yield part
    for child in part.get("parts") or []:
        yield from _walk_parts(child)


def report_attachments(message: dict[str, Any]) -> list[dict[str, str]]:
    out = []
    for part in _walk_parts(message.get("payload") or {}):
        name = str(part.get("filename") or "")
        aid = str((part.get("body") or {}).get("attachmentId") or "")
        if aid and FILENAME_RE.search(name) and name.lower().endswith(".xlsx"):
            out.append({"filename": name, "attachment_id": aid})
    return out


def find_latest_report(http: Http | None = None, env: dict[str, str] | None = None) -> dict[str, Any] | None:
    """Newest matching message + its xlsx bytes, or None. Read-only."""
    http = http or _urllib_http
    env = env if env is not None else os.environ
    user = urllib.parse.quote(str(env.get("MOMENTUM_GMAIL_USER") or "me"), safe="@.")
    query = str(env.get("MOMENTUM_REPORT_QUERY") or DEFAULT_QUERY)
    token = access_token(http, env)
    auth = {"Authorization": "Bearer " + token}
    listing = http("GET", API + user + "/messages?" + urllib.parse.urlencode({"q": query, "maxResults": "10"}), auth, None)
    candidates = []
    for ref in listing.get("messages") or []:
        mid = str(ref.get("id") or "")
        if not mid:
            continue
        msg = http("GET", API + user + "/messages/" + urllib.parse.quote(mid) + "?format=full", auth, None)
        for att in report_attachments(msg):
            candidates.append((int(msg.get("internalDate") or 0), mid, att))
    if not candidates:
        return None
    candidates.sort(key=lambda c: (c[0], c[2]["filename"]), reverse=True)
    internal_ms, mid, att = candidates[0]
    blob = http(
        "GET",
        API + user + "/messages/" + urllib.parse.quote(mid) + "/attachments/" + urllib.parse.quote(att["attachment_id"]),
        auth,
        None,
    )
    raw = str(blob.get("data") or "")
    data = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    return {"message_id": mid, "filename": att["filename"], "received_ms": internal_ms, "data": data}
