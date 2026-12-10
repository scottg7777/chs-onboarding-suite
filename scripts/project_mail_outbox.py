#!/usr/bin/env python3
"""Render queued project notifications (new project, purchase flagged) as .eml files. LOG TRANSPORT ONLY.

This never sends mail and never acks: it pulls GET /cred/api/sync/project-notifications (bearer CRED_SYNC_TOKEN, or
--from-json for a saved feed) and writes one RFC 822 file per notification to --out, so the exact message (To,
Reply-To = the project's +proj-<id> address, Message-ID for reply matching, body) can be reviewed. Wiring a real
transport needs Scott's approval.

  python scripts/project_mail_outbox.py --base http://127.0.0.1:8197 --out /tmp/chs-mail-log
"""
from __future__ import annotations

import argparse
import email.message
import email.utils
import json
import os
import sys
from pathlib import Path


def render(n: dict, sender: str) -> email.message.EmailMessage:
    rec = n.get("recipients") or {}
    to = []
    for v in rec.values():
        v = (v or "").strip()
        if v and v.lower() not in [t.lower() for t in to]:
            to.append(v)
    m = email.message.EmailMessage()
    m["From"] = sender
    m["To"] = ", ".join(to)
    if n.get("reply_to"):
        m["Reply-To"] = n["reply_to"]
    m["Subject"] = n.get("subject") or ""
    m["Date"] = email.utils.formatdate(localtime=True)
    if n.get("message_id"):
        m["Message-ID"] = n["message_id"]
    m["X-CHS-Notification"] = f"{n.get('kind')} #{n.get('id')} project {n.get('project_id')}"
    m.set_content(n.get("body") or "")
    return m


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", default=os.environ.get("SUITE_BASE", "http://127.0.0.1:8000"))
    ap.add_argument("--from-json", help="a saved /api/sync/project-notifications response instead of fetching")
    ap.add_argument("--out", default="/tmp/chs-project-mail-log")
    ap.add_argument("--sender", default=os.environ.get("PROJECT_MAIL_FROM", "Continuant Healthcare Solutions <scott.graham@drcred.com>"))
    a = ap.parse_args(argv)
    if a.from_json:
        feed = json.loads(Path(a.from_json).read_text())
    else:
        import httpx
        tok = os.environ.get("CRED_SYNC_TOKEN", "")
        if not tok:
            print("CRED_SYNC_TOKEN is not set", file=sys.stderr)
            return 2
        r = httpx.get(a.base.rstrip("/") + "/cred/api/sync/project-notifications", headers={"Authorization": "Bearer " + tok}, timeout=60)
        r.raise_for_status()
        feed = r.json()
    rows = feed.get("notifications", feed) if isinstance(feed, dict) else feed
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    os.chmod(out, 0o700)
    for n in rows:
        p = out / f"notification-{n.get('id')}-{n.get('kind')}.eml"
        p.write_bytes(bytes(render(n, a.sender)))
        print(f"logged (not sent): {p}")
    print(f"{len(rows)} notification(s) rendered; nothing sent, nothing acked")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
