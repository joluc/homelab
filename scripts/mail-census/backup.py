#!/usr/bin/env python3
"""Full read-only IMAP backup: one mbox file per folder + manifest.

Fetches every message with BODY.PEEK[] (nothing is marked read) and writes
  <BACKUP_DIR>/<folder>.mbox     standard mbox (Apple Mail: File > Import Mailboxes)
  <BACKUP_DIR>/manifest.json     per folder: server count, written count, bytes, sha256,
                                 per message: uid, size, flags, internaldate, message-id
Exit code 1 if any folder's written count differs from the server count.

Env: IMAP_HOST/IMAP_PORT/IMAP_USER/IMAP_PASSWORD (as census.py), BACKUP_DIR.
"""

from __future__ import annotations

import hashlib
import imaplib
import json
import mailbox
import os
import re
import ssl
import sys
import time
from datetime import datetime, timezone
from email.parser import BytesHeaderParser

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import census as c  # noqa: E402

BACKUP_DIR = os.environ.get("BACKUP_DIR", "./backup")
MAX_BATCH_BYTES = 40 * 1024 * 1024
MAX_BATCH_MSGS = 200


def safe_name(folder: str) -> str:
    return re.sub(r"[^\w.\- \[\]]", "_", c.decode_mutf7(folder)).replace("/", "__")


def sizes_and_uids(conn: c.Conn) -> list[tuple[int, int]]:
    typ, data = conn.imap.uid("FETCH", "1:*", "(RFC822.SIZE)")
    out = []
    for item in data:
        raw = item[0] if isinstance(item, tuple) else item
        if not raw:
            continue
        u = re.search(rb"UID (\d+)", raw)
        s = re.search(rb"RFC822\.SIZE (\d+)", raw)
        if u and s:
            out.append((int(u.group(1)), int(s.group(1))))
    return sorted(out)


def batches(items: list[tuple[int, int]]):
    batch, size = [], 0
    for uid, sz in items:
        if batch and (size + sz > MAX_BATCH_BYTES or len(batch) >= MAX_BATCH_MSGS):
            yield batch
            batch, size = [], 0
        batch.append(uid)
        size += sz
    if batch:
        yield batch


def mbox_flags(flags: str) -> str:
    out = ""
    if "\\Seen" in flags:
        out += "R"
    out += "O"
    if "\\Deleted" in flags:
        out += "D"
    if "\\Flagged" in flags:
        out += "F"
    if "\\Answered" in flags:
        out += "A"
    return out


def backup_folder(conn: c.Conn, folder: str, out_dir: str) -> dict:
    typ, data = conn.imap.select(c.quote(folder), readonly=True)
    server_count = int(data[0]) if typ == "OK" else 0
    info = {"folder": c.decode_mutf7(folder), "server_count": server_count, "written": 0, "bytes": 0, "messages": []}
    if server_count == 0:
        return info
    items = sizes_and_uids(conn)
    path = os.path.join(out_dir, safe_name(folder) + ".mbox")
    box = mailbox.mbox(path, create=True)
    box.lock()
    parser = BytesHeaderParser()
    done = 0
    try:
        for batch in batches(items):
            uidset = ",".join(map(str, batch))
            for attempt in range(4):
                try:
                    typ, data = conn.imap.uid("FETCH", uidset, "(UID FLAGS INTERNALDATE BODY.PEEK[])")
                    if typ != "OK":
                        raise imaplib.IMAP4.error(typ)
                    break
                except (imaplib.IMAP4.abort, imaplib.IMAP4.error, OSError, ssl.SSLError) as e:
                    c.log(f"  retry {attempt + 1}/3 for {len(batch)} msgs ({e})")
                    if attempt == 3:
                        raise
                    time.sleep(3 * (attempt + 1))
                    conn.reconnect()
                    conn.imap.select(c.quote(folder), readonly=True)
            for item in data:
                if not isinstance(item, tuple):
                    continue
                meta, raw = item[0], item[1]
                u = re.search(rb"UID (\d+)", meta)
                f = re.search(rb"FLAGS \(([^)]*)\)", meta)
                d = re.search(rb'INTERNALDATE "([^"]+)"', meta)
                flags = f.group(1).decode() if f else ""
                msg = mailbox.mboxMessage(raw)
                msg.set_flags(mbox_flags(flags))
                if d:
                    try:
                        dt = datetime.strptime(d.group(1).decode(), "%d-%b-%Y %H:%M:%S %z").astimezone(timezone.utc)
                        msg.set_from("MAILER-DAEMON", dt.timetuple())
                    except ValueError:
                        pass
                box.add(msg)
                hdr = parser.parsebytes(raw[:65536])
                info["messages"].append({
                    "uid": int(u.group(1)) if u else None, "size": len(raw), "flags": flags,
                    "internaldate": d.group(1).decode() if d else None,
                    "message_id": (hdr.get("Message-ID") or "").strip(),
                })
                info["written"] += 1
                info["bytes"] += len(raw)
            done += len(batch)
            box.flush()
            c.log(f"  {info['folder']}: {done}/{len(items)} ({c.human(info['bytes'])})")
    finally:
        box.unlock()
        box.close()
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    info["file"] = os.path.basename(path)
    info["file_bytes"] = os.path.getsize(path)
    info["sha256"] = h.hexdigest()
    return info


def main() -> int:
    started = time.time()
    os.makedirs(BACKUP_DIR, exist_ok=True)
    conn = c.Conn()
    conn.connect()
    folders = [f for f in c.list_folders(conn.imap) if "\\Noselect" not in f["flags"]]
    only = [x.strip() for x in os.environ.get("BACKUP_FOLDERS", "").split(",") if x.strip()]
    if only:  # e.g. Gmail: back up "[Gmail]/All Mail" only (labels are views of it)
        folders = [f for f in folders if f["name"] in only or f["display"] in only]
    manifest = {"account": c.USER, "host": c.HOST, "started": datetime.now(timezone.utc).isoformat(), "folders": []}
    ok = True
    for f in folders:
        c.log(f"backing up '{f['display']}'")
        info = backup_folder(conn, f["name"], BACKUP_DIR)
        status = "OK" if info["written"] == info["server_count"] else "MISMATCH"
        ok &= status == "OK"
        info["status"] = status
        c.log(f"  -> {status}: {info['written']}/{info['server_count']} messages, {c.human(info['bytes'])}")
        manifest["folders"].append(info)
    conn.imap.logout()
    manifest["finished"] = datetime.now(timezone.utc).isoformat()
    manifest["total_messages"] = sum(f["written"] for f in manifest["folders"])
    manifest["total_bytes"] = sum(f["bytes"] for f in manifest["folders"])
    manifest["ok"] = ok
    with open(os.path.join(BACKUP_DIR, "manifest.json"), "w") as fh:
        json.dump(manifest, fh, indent=1, ensure_ascii=False)
    print("\n===== BACKUP SUMMARY =====")
    for f in manifest["folders"]:
        if f["server_count"]:
            print(f"{f['status']:8} {f['folder'][:30]:30} {f['written']:>6}/{f['server_count']:<6} {c.human(f['bytes']):>10}  {f.get('sha256', '')[:16]}")
    print(f"TOTAL    {manifest['total_messages']:,} messages, {c.human(manifest['total_bytes'])}, {time.time() - started:.0f}s, ok={ok}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
