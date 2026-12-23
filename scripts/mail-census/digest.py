#!/usr/bin/env python3
"""hermes cron --script for the morning digest: what the sorter did in the last 24h."""
import json, os
from collections import Counter
from datetime import datetime, timedelta, timezone
B = os.environ.get("BUTLER_DIR", "/opt/data/butler")
since = datetime.now(timezone.utc) - timedelta(hours=24)
rows = []
import glob
for path in [B + "/sorter-log.jsonl"] + glob.glob(B + "/*/sorter-log.jsonl"):
    try:
        for line in open(path):
            r = json.loads(line)
            if datetime.fromisoformat(r["ts"]) >= since:
                rows.append(r)
    except FileNotFoundError:
        pass
print(f"Mail in the last 24h: {len(rows)}")
for (acct, dest), n in Counter((r.get("account", "netcup"), r["dest"]) for r in rows).most_common():
    print(f"  {acct} {dest}: {n}")
inbox = [r for r in rows if r["dest"] == "INBOX"]
if inbox:
    print("\nStill in INBOX (uncertain, untrusted subjects):")
    for r in inbox[:25]:
        print(f'  - [{r.get("account", "netcup")}] {r["from"]}: {r["subject"][:90]}')
