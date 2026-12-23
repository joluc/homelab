#!/usr/bin/env python3
"""Mark every message in every folder as read (\\Seen). Unread state is preserved in the backup manifest."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import census as c
conn = c.Conn(); conn.connect()
total = 0
for f in c.list_folders(conn.imap):
    if "\\Noselect" in f["flags"]:
        continue
    typ, d = conn.imap.select(c.quote(f["name"]))
    n = int(d[0])
    if not n:
        continue
    typ, data = conn.imap.search(None, "UNSEEN")
    unseen = data[0].split()
    if unseen:
        for i in range(0, len(unseen), 1000):
            typ, _ = conn.imap.store(b",".join(unseen[i:i + 1000]).decode(), "+FLAGS.SILENT", "(\\Seen)")
            if typ != "OK":
                raise SystemExit(f"STORE failed in {f['display']}")
        total += len(unseen)
    typ, data = conn.imap.search(None, "UNSEEN")
    print(f"{f['display']:24} marked {len(unseen):6}  still unread: {len(data[0].split())}")
print(f"TOTAL marked read: {total}")
conn.imap.logout()
