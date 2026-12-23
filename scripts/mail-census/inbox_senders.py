#!/usr/bin/env python3
"""Read-only: group INBOX by real sender (count, newest date, sample subjects) -> OUTPUT_DIR/inbox_senders.json"""
import json, os, sys
from collections import defaultdict
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import census as c, dryrun as d
conn = c.Conn(); conn.connect()
typ, data = conn.imap.select("INBOX", readonly=True)
n = int(data[0]); g = defaultdict(lambda: {"count": 0, "last": "", "first": "9999", "subjects": [], "names": set(), "list": 0})
for start in range(1, n + 1, 2000):
    typ, data = conn.imap.fetch(f"{start}:{min(start + 1999, n)}", c.FETCH_ITEMS)
    for m in c.parse_fetch(data):
        s = d.real_sender(m["from_addr"]) or "(none)"; x = g[s]
        x["count"] += 1; dt = m["date"].date().isoformat() if m["date"] else ""
        x["last"] = max(x["last"], dt); x["first"] = min(x["first"], dt or "9999")
        x["list"] += 1 if (m["list_id"] or m["unsub"]) else 0
        if m["from_name"]: x["names"].add(m["from_name"][:30])
        if len(x["subjects"]) < 3 and m["subject"] not in x["subjects"]: x["subjects"].append(m["subject"][:70])
conn.imap.logout()
os.makedirs(c.OUTPUT_DIR, exist_ok=True)
out = [{"sender": s, **{k: (sorted(v)[:2] if k == "names" else v) for k, v in x.items()}} for s, x in sorted(g.items(), key=lambda i: -i[1]["count"])]
json.dump(out, open(os.path.join(c.OUTPUT_DIR, "inbox_senders.json"), "w"), ensure_ascii=False)
print(f"{n} mails, {len(out)} senders")
