#!/usr/bin/env python3
"""Read-only: verify the server state against the backup manifest.
Every message in the backup (by Message-ID + size) must exist in some folder on the server.
Prints missing messages, per-folder counts and random samples per folder."""
import json, os, random, re, sys
from collections import Counter
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import census as c

man = json.load(open(os.environ["MANIFEST"]))
backup = Counter()
backup_noid = 0
for f in man["folders"]:
    for m in f["messages"]:
        if m["message_id"]:
            backup[m["message_id"]] += 1
        else:
            backup_noid += 1
backup_sizes = Counter((m["size"]) for f in man["folders"] for m in f["messages"] if not m["message_id"])

conn = c.Conn(); conn.connect()
server = Counter(); server_noid_sizes = Counter(); per_folder = {}; samples = {}
random.seed(3)
for f in c.list_folders(conn.imap):
    if "\\Noselect" in f["flags"]:
        continue
    typ, d = conn.imap.select(c.quote(f["name"]), readonly=True)
    n = int(d[0]); per_folder[f["display"]] = n
    if not n:
        continue
    typ, data = conn.imap.fetch("1:*", "(RFC822.SIZE BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT DATE)])")
    rows = []
    for item in data:
        if not isinstance(item, tuple):
            continue
        h = item[1].decode(errors="replace")
        mid = re.search(r"(?im)^message-id:\s*(.*(?:\r?\n[ \t].*)*)", h)
        mid = re.sub(r"\s+", "", mid.group(1)) if mid else ""
        size = int(re.search(rb"RFC822\.SIZE (\d+)", item[0]).group(1))
        if mid:
            server[mid] += 1
        else:
            server_noid_sizes[size] += 1
        frm = re.search(r"(?im)^from:\s*(.*)$", h); sub = re.search(r"(?im)^subject:\s*(.*)$", h)
        rows.append(f"{c.dec(frm.group(1)) if frm else ''}"[:38].ljust(38) + " | " + (c.dec(sub.group(1)) if sub else "")[:60])
    samples[f["display"]] = random.sample(rows, min(6, len(rows)))
conn.imap.logout()

# normalise backup ids the same way (strip whitespace)
backup = Counter({re.sub(r"\s+", "", k): v for k, v in backup.items()})
missing = {k: v - server.get(k, 0) for k, v in backup.items() if server.get(k, 0) < v}
missing_noid = sum(max(0, v - server_noid_sizes.get(s, 0)) for s, v in backup_sizes.items())
print("== Totals")
print(f"backup: {sum(backup.values()) + backup_noid:,} messages ({backup_noid} without Message-ID)")
print(f"server: {sum(per_folder.values()):,} messages now")
print(f"missing on server (by Message-ID): {sum(missing.values())}")
print(f"missing on server (no Message-ID, matched by size): {missing_noid}")
for k in list(missing)[:20]:
    print("   missing:", k)
print("\n== Per folder"); [print(f"  {n:>7,}  {k}") for k, n in per_folder.items()]
print("\n== Random samples per folder")
for k, rows in samples.items():
    print(f"-- {k}"); [print("   ", r) for r in rows]
