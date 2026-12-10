#!/usr/bin/env python3
"""QuickBooks queue CLI for the connector sync job (onboarding v2, item 7). Talks only to the suite's sync API
(bearer CRED_SYNC_TOKEN from the env; never printed). It does not call QuickBooks itself.

  python scripts/qb_queue.py list [--all]                 # ready items (customer, invoices, recurring, payments), in order
  python scripts/qb_queue.py show 12                      # one item with its resolved payload (parent QBO ids filled in)
  python scripts/qb_queue.py synced 12 --qbo-id 145 [--doc-number P-00012-1] [--matched-existing]
  python scripts/qb_queue.py failed 12 --error "ValidationFault: ..."

--base defaults to $SUITE_BASE (e.g. https://chs-onboarding-suite.onrender.com).
"""
from __future__ import annotations

import argparse
import json
import os
import sys

import httpx


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", default=os.environ.get("SUITE_BASE", "http://127.0.0.1:8000"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list"); ls.add_argument("--all", action="store_true", help="include items blocked on a parent"); ls.add_argument("--include-test", action="store_true", help="include synthetic test projects"); ls.add_argument("--json", action="store_true")
    sh = sub.add_parser("show"); sh.add_argument("id", type=int)
    sy = sub.add_parser("synced"); sy.add_argument("id", type=int); sy.add_argument("--qbo-id", required=True)
    sy.add_argument("--doc-number", default=""); sy.add_argument("--matched-existing", action="store_true")
    fl = sub.add_parser("failed"); fl.add_argument("id", type=int); fl.add_argument("--error", required=True)
    a = ap.parse_args(argv)
    tok = os.environ.get("CRED_SYNC_TOKEN", "")
    if not tok:
        print("CRED_SYNC_TOKEN is not set", file=sys.stderr)
        return 2
    c = httpx.Client(base_url=a.base.rstrip("/") + "/cred/api/sync/qb", headers={"Authorization": "Bearer " + tok}, timeout=60)
    if a.cmd == "list":
        items = c.get("/pending", params={"include_blocked": int(a.all), "include_test": int(a.include_test)}).raise_for_status().json()["items"]
        if a.json:
            print(json.dumps(items, indent=1))
        else:
            for i in items:
                amt = i["payload"].get("expected_TotalAmt") or (i["payload"].get("amount_cents") or 0) / 100 or ""
                print(f"{i['id']:>5}  {i.get('project_code') or i['project_id']:<9} {i['item_key']:<13} {i['status']:<8} "
                      f"{'ready' if i['ready'] else i['blocked_by']:<34} {amt}")
            print(f"{len(items)} item(s)")
        return 0
    if a.cmd == "show":
        r = c.get(f"/items/{a.id}")
    elif a.cmd == "synced":
        r = c.post(f"/items/{a.id}/synced", json={"qbo_id": a.qbo_id, "doc_number": a.doc_number, "matched_existing": a.matched_existing, "by": "qb_queue.py"})
    else:
        r = c.post(f"/items/{a.id}/failed", json={"error": a.error, "by": "qb_queue.py"})
    if r.status_code >= 400:
        print(f"{r.status_code}: {r.json().get('detail')}", file=sys.stderr)
        return 1
    print(json.dumps(r.json(), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
