#!/usr/bin/env python3
"""Move specific senders from Quarantine back to a folder. FROM_RE (regex on sender), DEST (default INBOX)."""
import os, re, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import census as c, dryrun as d
rx, dest = os.environ["FROM_RE"], os.environ.get("DEST", "INBOX")
conn = c.Conn(); conn.connect()
conn.imap.select('"Quarantine"')
typ, data = conn.imap.uid("FETCH", "1:*", "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
hits = [m for m in c.parse_fetch(data) if re.search(rx, d.real_sender(m["from_addr"]), re.I)]
for m in hits:
    print(f"  {m['from_addr'][:40]:40} {m['subject'][:60]}")
if hits:
    typ, _ = conn.imap.uid("MOVE", ",".join(str(m["uid"]) for m in hits), c.quote(dest.replace("&", "&-")))
    print(f"moved {len(hits)} -> {dest}: {typ}")
conn.imap.logout()
