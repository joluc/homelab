#!/usr/bin/env python3
"""Reclassify '90 Quarantine' with the current rules and move everything that should be kept
out again (only direction: Quarantine -> kept folders). Without EXECUTE=1 it only previews."""
import json, os, sys
from collections import Counter, defaultdict
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import census as c, dryrun as d, tickets as t, execute as x

EXECUTE = os.environ.get("EXECUTE") == "1"
Q = "Quarantine"
SOURCE = os.environ.get("SOURCE", Q)
ONLY_REASONS = {r.strip() for r in os.environ.get("ONLY_REASONS", "").split(",") if r.strip()}  # Quarantine: move kept mail out; other folder: move now-deleted mail to Quarantine
conn = c.Conn(); conn.connect()
known = d.known_correspondents(conn)
# sender volume across all mail (same basis as the original run)
for f in ["INBOX", Q] + [n for n in x.FOLDERS if n != Q]:
    typ, data = conn.imap.select(c.quote(x.enc(f)), readonly=True)
    if typ == "OK" and int(data[0]):
        typ, data = conn.imap.fetch("1:*", "(UID BODY.PEEK[HEADER.FIELDS (FROM)])")
        for m in c.parse_fetch(data):
            d.SENDER_COUNTS[d.real_sender(m["from_addr"])] += 1
typ, data = conn.imap.select(c.quote(x.enc(SOURCE)), readonly=not EXECUTE)
count = int(data[0])
bss = t.fetch_bodystructures(conn, SOURCE, count)
moves = defaultdict(list); why = Counter(); senders = defaultdict(Counter)
for start in range(1, count + 1, 2000):
    typ, data = conn.imap.fetch(f"{start}:{min(start + 1999, count)}", c.FETCH_ITEMS)
    for m in c.parse_fetch(data):
        action, target, reason = d.classify(m, bss.get(m["uid"], ""), known, "INBOX")
        if ONLY_REASONS and reason not in ONLY_REASONS:
            continue
        if SOURCE != Q:
            if action != "delete":
                continue
            dest = Q
        elif action == "delete":
            continue
        else:
            dest = "INBOX" if (action == "keep" or reason in x.STAY_IN_INBOX) else target
        moves[dest].append(m); why[(dest, reason)] += 1; senders[reason][d.real_sender(m["from_addr"])] += 1
print(f"== Reclassify {SOURCE} {'APPLY' if EXECUTE else 'PREVIEW'}: {sum(len(v) for v in moves.values())} of {count} move")
for (dest, reason), n in why.most_common():
    print(f"  {n:5}  -> {dest:24} {reason:40} {', '.join(f'{s}({k})' for s, k in senders[reason].most_common(4))[:120]}")
if EXECUTE:
    os.makedirs(c.OUTPUT_DIR, exist_ok=True); log = open(os.path.join(c.OUTPUT_DIR, "rescued.jsonl"), "a")
    for dest, msgs in moves.items():
        for i in range(0, len(msgs), 500):
            chunk = msgs[i:i + 500]
            typ, data = conn.imap.uid("MOVE", ",".join(str(m["uid"]) for m in chunk), c.quote(x.enc(dest)))
            if typ != "OK":
                raise SystemExit(f"MOVE failed: {data}")
            for m in chunk:
                log.write(json.dumps({"dest": dest, "from": d.real_sender(m["from_addr"]), "subject": m["subject"][:120]}, ensure_ascii=False) + "\n")
    print("moved.")
conn.imap.logout()
