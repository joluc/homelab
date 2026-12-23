#!/usr/bin/env python3
"""Read-only: special-use flags and newest mails per folder (which folder is really used)."""
import os, re, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import census as c

conn = c.Conn(); conn.connect()
typ, data = conn.imap._simple_command("LIST", '""', '"*"', "RETURN", "(SPECIAL-USE SUBSCRIBED)")
typ, data = conn.imap._untagged_response(typ, data, "LIST")
print("== LIST (SPECIAL-USE SUBSCRIBED)")
for d in data:
    print("  ", d.decode(errors="replace") if isinstance(d, bytes) else d)
for f in c.list_folders(conn.imap):
    if "\\Noselect" in f["flags"]:
        continue
    typ, d = conn.imap.select(c.quote(f["name"]), readonly=True)
    n = int(d[0])
    print(f"\n== {f['display']}  ({n} msgs)  {f['flags']}")
    if not n:
        continue
    typ, data = conn.imap.fetch(f"{max(1, n - 4)}:{n}", "(INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM SUBJECT X-SPAM-FLAG X-SPAM-STATUS)])")
    for item in data:
        if isinstance(item, tuple):
            date = re.search(rb'INTERNALDATE "([^"]+)"', item[0]).group(1).decode()
            h = item[1].decode(errors="replace")
            frm = re.search(r"(?im)^from:\s*(.*)$", h); sub = re.search(r"(?im)^subject:\s*(.*)$", h); spam = re.search(r"(?im)^x-spam-(flag|status):\s*(\S+)", h)
            print(f"   {date[:17]} | {(frm.group(1) if frm else '')[:35]:35} | {(sub.group(1) if sub else '')[:45]:45} | {spam.group(2) if spam else ''}")
try:
    typ, data = conn.imap._simple_command("GETMETADATA", '""', "(/shared/vendor/vendor.dovecot /private/specialuse)")
except Exception as e:
    pass
conn.imap.logout()
