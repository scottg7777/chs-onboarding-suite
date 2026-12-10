#!/usr/bin/env python3
"""File project emails into the suite's per-project email repository (onboarding v2, item 9).

Stakeholders CC <inbox local>+proj-<id>@<domain> (PROJECT_EMAIL_INBOX, default scott.graham@drcred.com).
Replies from a product owner to the new-project email (Reply-To is the same +proj-<id> address) also set that product's
Lead from the reply's first line; the suite does the matching. This script reads messages that were
already exported from that inbox (.eml files or a JSON list) and POSTs only header metadata and a short snippet
to /cred/api/sync/project-messages, which files each message to the project from its +proj-<id> tag.

It never connects to a mailbox (no IMAP/Gmail login) and never sends mail. Default is --dry-run: it prints the
parsed subjects / tags and posts nothing. Use --post to send to the suite (needs CRED_SYNC_TOKEN in the env).

  python scripts/ingest_project_email.py exported/*.eml            # dry run
  python scripts/ingest_project_email.py --post --base https://chs-onboarding-suite.onrender.com msgs.json
"""
from __future__ import annotations

import argparse
import email
import email.policy
import email.utils
import json
import os
import re
import sys
from pathlib import Path

SNIPPET = 280
TAG = re.compile(r"\+proj-(\d+)@", re.I)


def _addrs(v) -> list[str]:
    return [a for _, a in email.utils.getaddresses([str(x) for x in (v if isinstance(v, list) else [v]) if x]) if a]


def _text(msg) -> str:
    part = msg.get_body(preferencelist=("plain", "html")) if hasattr(msg, "get_body") else None
    if part is None:
        return ""
    try:
        t = part.get_content()
    except Exception:  # noqa: BLE001 - undecodable body: keep headers only
        return ""
    if part.get_content_type() == "text/html":
        t = re.sub(r"<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", t).strip()[:SNIPPET]


def _first_line(msg) -> str:
    """First typed line of the plain-text body (a product owner's Lead reply). Quoted history is not read."""
    part = msg.get_body(preferencelist=("plain",)) if hasattr(msg, "get_body") else None
    try:
        t = part.get_content() if part is not None else ""
    except Exception:  # noqa: BLE001
        t = ""
    for line in t.splitlines():
        ln = line.strip()
        if ln:
            return "" if ln.startswith(">") else ln[:200]
    return ""


def parse_eml(raw: bytes) -> dict:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    date = msg.get("Date")
    try:
        sent = email.utils.parsedate_to_datetime(date).isoformat() if date else ""
    except (TypeError, ValueError):
        sent = ""
    return {"message_id": str(msg.get("Message-ID") or "").strip(), "from": (_addrs(msg.get("From")) or [""])[0],
            "to": _addrs(msg.get_all("To") or []), "cc": _addrs(msg.get_all("Cc") or []),
            "delivered_to": _addrs(msg.get_all("Delivered-To") or []) + _addrs(msg.get_all("X-Original-To") or []),
            "subject": str(msg.get("Subject") or "")[:300], "date": sent, "snippet": _text(msg),
            "first_line": _first_line(msg),
            "in_reply_to": str(msg.get("In-Reply-To") or "").strip()[:500], "references": str(msg.get("References") or "").split()[-20:]}


def load(paths: list[str]) -> list[dict]:
    out: list[dict] = []
    for p in paths:
        f = Path(p)
        if f.suffix.lower() == ".json":
            d = json.loads(f.read_text())
            out.extend(d if isinstance(d, list) else d.get("messages", []))
        else:
            out.append(parse_eml(f.read_bytes()))
    return out


def tags(m: dict) -> list[str]:
    hay = " ".join(sum((m.get(k) or [] for k in ("to", "cc", "delivered_to")), []))
    return sorted(set(TAG.findall(hay + " ")))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("files", nargs="+", help=".eml files or a .json list of {message_id, from, to, cc, subject, date, snippet}")
    ap.add_argument("--post", action="store_true", help="POST to the suite (default: dry run)")
    ap.add_argument("--base", default=os.environ.get("SUITE_BASE", "http://127.0.0.1:8000"))
    a = ap.parse_args(argv)
    msgs = load(a.files)
    for m in msgs:
        print(f"{','.join('proj-' + t for t in tags(m)) or 'no +proj tag':<16} {m.get('date', '')[:16]:<16} {str(m.get('subject', ''))[:70]}")
    if not a.post:
        print(f"dry run: {len(msgs)} message(s) parsed, nothing posted (use --post)")
        return 0
    import httpx
    tok = os.environ.get("CRED_SYNC_TOKEN", "")
    if not tok:
        print("CRED_SYNC_TOKEN is not set", file=sys.stderr)
        return 2
    r = httpx.post(a.base.rstrip("/") + "/cred/api/sync/project-messages", json={"messages": msgs},
                   headers={"Authorization": "Bearer " + tok}, timeout=60)
    r.raise_for_status()
    print(json.dumps(r.json()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
