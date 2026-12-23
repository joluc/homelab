#!/usr/bin/env python3
"""Sender-based triage of the remaining INBOX. Rules (folder, regex on 'sender subject') come from
inbox_rules.json (local, not committed: it names real people). Unmatched: generic/marketing sender
-> Quarantine, otherwise Personal. EXECUTE=1 moves; otherwise preview."""
import json, os, re, sys
from collections import Counter, defaultdict
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import census as c, dryrun as d
EXECUTE = os.environ.get("EXECUTE") == "1"
rules = [(f, re.compile(rx, re.I)) for f, rx in json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "inbox_rules.json")))]
conn = c.Conn(); conn.connect()
typ, data = conn.imap.select("INBOX", readonly=not EXECUTE)
n = int(data[0]); moves = defaultdict(list); why = Counter(); fallback = defaultdict(Counter)
for start in range(1, n + 1, 2000):
    typ, data = conn.imap.fetch(f"{start}:{min(start + 1999, n)}", c.FETCH_ITEMS)
    for m in c.parse_fetch(data):
        s = d.real_sender(m["from_addr"]) or "(none)"; text = f"{s} {m['subject']}"
        dest = next((f for f, rx in rules if rx.search(text)), None)
        if dest is None:
            dest = "Quarantine" if (d.m(d.GENERIC, s) or d.m(d.MARKETING_SENDER, s) or m["list_id"] or m["unsub"]) else "Personal"
            fallback[dest][s] += 1
            why[dest + " (fallback)"] += 1
        else:
            why[dest] += 1
        if dest != "INBOX":
            moves[dest].append(m["uid"])
print(f"== INBOX triage {'APPLY' if EXECUTE else 'PREVIEW'}: {n} mails")
for k, v in sorted(why.items(), key=lambda i: -i[1]): print(f"  {v:5}  {k}")
for dest in fallback:
    print(f"\n-- fallback -> {dest}: {len(fallback[dest])} senders")
    print("   " + ", ".join(f"{s}({k})" for s, k in fallback[dest].most_common(80)))
if EXECUTE:
    for dest, uids in moves.items():
        for i in range(0, len(uids), 500):
            typ, resp = conn.imap.uid("MOVE", ",".join(map(str, uids[i:i + 500])), c.quote(dest.replace("&", "&-")))
            if typ != "OK": raise SystemExit(f"MOVE {dest} failed: {resp}")
    print("moved.")
conn.imap.logout()
