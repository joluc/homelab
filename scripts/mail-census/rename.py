#!/usr/bin/env python3
"""Rename the numbered butler folders to plain names (RENAME keeps all mail). EXECUTE=1 to apply."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import census as c

EXECUTE = os.environ.get("EXECUTE") == "1"
enc = lambda n: n.replace("&", "&-")
RENAMES = [("01 Action", "Action"), ("05 Tickets", "Tickets"), ("10 Finance", "Finance"), ("20 Orders", "Orders"),
           ("30 Travel & Mobility", "Travel & Mobility"), ("40 Accounts & Security", "Accounts & Security"),
           ("45 Domains & Hosting", "Domains & Hosting"), ("50 Newsletters", "Newsletters"),
           ("60 Notifications", "Notifications"), ("70 Personal", "Personal"), ("90 Quarantine", "Quarantine")]
conn = c.Conn(); conn.connect()
existing = {f["name"] for f in c.list_folders(conn.imap)}
for old, new in RENAMES:
    if enc(old) not in existing:
        print(f"skip {old}: missing"); continue
    if enc(new) in existing:
        raise SystemExit(f"target {new} already exists, aborting")
for old, new in RENAMES:
    if enc(old) not in existing:
        continue
    before = c.folder_status(conn.imap, enc(old))["messages"]
    print(f"{'RENAME' if EXECUTE else 'would rename'} {old} -> {new} ({before} msgs)")
    if EXECUTE:
        typ, data = conn.imap.rename(c.quote(enc(old)), c.quote(enc(new)))
        if typ != "OK":
            raise SystemExit(f"RENAME failed: {data}")
        conn.imap.unsubscribe(c.quote(enc(old)))
        conn.imap.subscribe(c.quote(enc(new)))
        if old == "05 Tickets":
            conn.imap.unsubscribe(c.quote("05 Tickets/Past"))
            conn.imap.subscribe(c.quote("Tickets/Past"))
        after = c.folder_status(conn.imap, enc(new))["messages"]
        if after != before:
            raise SystemExit(f"count changed for {new}: {before} -> {after}")
typ, data = conn.imap.lsub()
print("\nsubscribed:", ", ".join(c.decode_mutf7(d.decode().split('"/" ')[-1].strip('"')) for d in data if d))
conn.imap.logout()
