#!/usr/bin/env python3
"""Deliver queued project notifications (new project, purchase flagged). Runs on the box, not on Render.

Safety, in order:
  1. The suite already addresses every message under the delivery restriction (PROJECT_MAIL_ALLOWLIST, default only
     scottg@continuant.com; everyone else's copy is addressed to Scott as a "[Review copy] ... would have gone to" message).
  2. This script enforces the same allowlist again (env PROJECT_MAIL_ALLOWLIST, default scottg@continuant.com; * = none) and
     drops any other address before writing or sending.
  3. Default transport is LOG: writes one .eml per message to --out. Nothing is sent and nothing is acked.
  4. --send uses SMTP (SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, SMTP_FROM from the environment; never printed) and acks a
     notification only after every one of its messages was accepted.

  python scripts/project_mail_deliver.py --base https://<suite> --out /tmp/chs-mail-log          # log only
  python scripts/project_mail_deliver.py --base https://<suite> --send                           # real SMTP, allowlist enforced
Needs CRED_SYNC_TOKEN (or --from-json for a saved feed)."""
from __future__ import annotations

import argparse
import email.message
import email.utils
import json
import os
import smtplib
import ssl
import sys
from pathlib import Path


def allowlist() -> list[str] | None:
    v = os.environ.get("PROJECT_MAIL_ALLOWLIST", "scottg@continuant.com")
    items = [x.strip().lower() for x in v.replace(";", ",").split(",") if x.strip()]
    return None if "*" in items else items


def render(m: dict, sender: str, to: list[str]) -> email.message.EmailMessage:
    e = email.message.EmailMessage()
    e["From"] = sender
    e["To"] = ", ".join(to)
    if m.get("reply_to"):
        e["Reply-To"] = m["reply_to"]
    e["Subject"] = m.get("subject") or ""
    e["Date"] = email.utils.formatdate(localtime=True)
    if m.get("message_id"):
        e["Message-ID"] = m["message_id"]
    e.set_content(m.get("body") or "")
    return e


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", default=os.environ.get("SUITE_BASE", "http://127.0.0.1:8000"))
    ap.add_argument("--from-json", help="a saved /api/sync/project-notifications response")
    ap.add_argument("--out", default="/tmp/chs-project-mail-log")
    ap.add_argument("--send", action="store_true", help="send through SMTP (default: log only)")
    ap.add_argument("--sender", default=os.environ.get("SMTP_FROM", "Continuant Healthcare Solutions <scott.graham@drcred.com>"))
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
    allow = allowlist()
    out = Path(a.out)
    smtp = None
    if a.send:
        host = os.environ.get("SMTP_HOST", "")
        if not host:
            print("SMTP_HOST is not set; not sending", file=sys.stderr)
            return 2
        smtp = smtplib.SMTP(host, int(os.environ.get("SMTP_PORT", "587")), timeout=60)
        smtp.starttls(context=ssl.create_default_context())
        if os.environ.get("SMTP_USER"):
            smtp.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
    else:
        out.mkdir(parents=True, exist_ok=True)
        os.chmod(out, 0o700)
    done, dropped, acked = 0, 0, []
    for n in rows:
        ok = True
        for k, m in enumerate(n.get("messages") or []):
            to = [t for t in m.get("to") or [] if allow is None or t.lower() in allow]
            dropped += len(m.get("to") or []) - len(to)
            if not to:
                ok = False
                continue
            msg = render(m, a.sender, to)
            if smtp:
                try:
                    smtp.send_message(msg, to_addrs=to)
                    done += 1
                except Exception as e:  # noqa: BLE001
                    print(f"notification {n.get('id')} message {k}: send failed ({type(e).__name__})", file=sys.stderr)
                    ok = False
            else:
                p = out / f"notification-{n.get('id')}-{k}-{n.get('kind')}.eml"
                p.write_bytes(bytes(msg))
                done += 1
                print(f"logged (not sent): {p}")
        if smtp and ok and n.get("messages"):
            acked.append(n["id"])
    if smtp:
        smtp.quit()
        if acked and not a.from_json:
            import httpx
            httpx.post(a.base.rstrip("/") + "/cred/api/sync/project-notifications/ack", json={"ids": acked, "delivered_by": "project_mail_deliver"},
                       headers={"Authorization": "Bearer " + os.environ["CRED_SYNC_TOKEN"]}, timeout=60).raise_for_status()
    print(f"{done} message(s) {'sent' if smtp else 'logged, nothing sent'}; {dropped} non-allowlisted address(es) dropped; {len(acked)} notification(s) acked")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
