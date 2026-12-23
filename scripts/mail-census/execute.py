#!/usr/bin/env python3
"""Apply the mail butler rules: create folders and MOVE mail. Nothing is expunged.

- Reclassifies every message with dryrun.classify() right before acting (fresh UIDs).
- move   -> target folder
- delete -> "Quarantine" (real deletion happens later, after 30 days, via SAVEDATE)
- uncertain buckets stay in INBOX for model triage
- leftover folders: only removed when empty and not special-use; 'spam' is merged into 'Spam'

Without EXECUTE=1 it only prints what it would do.
Writes executed.jsonl (every move) and execute.md (summary) to OUTPUT_DIR.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import census as c  # noqa: E402
import dryrun as d  # noqa: E402
import tickets as t  # noqa: E402

EXECUTE = os.environ.get("EXECUTE") == "1"
QUARANTINE = "Quarantine"
FOLDERS = ["Action", "Tickets", "Tickets/Past", "Finance", "Orders", "Travel & Mobility",
           "Accounts & Security", "Domains & Hosting", "Newsletters", "Notifications",
           "Personal", QUARANTINE]
STAY_IN_INBOX = {"personal: unknown person", "review: recent company mail, model decides"}
LEFTOVERS = ["[Airmail]/To Do", "[Airmail]/Snooze", "[Airmail]/Send Later", "[Airmail]/Memo", "[Airmail]/Done",
             "[Airmail]", "Black Hole", "Deleted Messages", "Junk"] + d.PERSONAL.get("extra_scan_folders", [])
CHUNK = 500


def enc(name: str) -> str:
    """IMAP modified UTF-7 for ASCII names: '&' must be written as '&-'. Spam maps to the account's junk folder."""
    if name == "Spam":
        name = os.environ.get("SPAM_FOLDER", "Spam")
    return name.replace("&", "&-")


def ok(typ, data, what):
    if typ != "OK":
        raise RuntimeError(f"{what} failed: {typ} {data}")


def main() -> int:
    out = c.OUTPUT_DIR
    os.makedirs(out, exist_ok=True)
    conn = c.Conn()
    conn.connect()
    caps = {x.decode() if isinstance(x, bytes) else x for x in conn.imap.capabilities}
    if "MOVE" not in caps:
        raise SystemExit("server lacks MOVE")
    existing = {f["name"] for f in c.list_folders(conn.imap)}

    # 1. folders
    for name in FOLDERS:
        if enc(name) not in existing:
            c.log(f"{'CREATE' if EXECUTE else 'would create'} {name}")
            if EXECUTE:
                ok(*conn.imap.create(c.quote(enc(name))), f"CREATE {name}")
                conn.imap.subscribe(c.quote(enc(name)))

    # 2. classify fresh
    known = d.known_correspondents(conn)
    plan: dict[tuple[str, str], list[dict]] = defaultdict(list)
    loaded = []
    for folder in d.SCAN_FOLDERS:
        typ, data = conn.imap.select(c.quote(folder), readonly=True)
        if typ != "OK" or int(data[0]) == 0:
            continue
        count = int(data[0])
        bss = t.fetch_bodystructures(conn, folder, count)
        for start in range(1, count + 1, 2000):
            typ, data = conn.imap.fetch(f"{start}:{min(start + 1999, count)}", c.FETCH_ITEMS)
            for msg in c.parse_fetch(data):
                msg["_bs"], msg["_folder"] = bss.get(msg["uid"], ""), folder
                loaded.append(msg)
                d.SENDER_COUNTS[d.real_sender(msg["from_addr"])] += 1
    summary = Counter()
    for msg in loaded:
        action, target, reason = d.classify(msg, msg["_bs"], known, msg["_folder"])
        if reason in STAY_IN_INBOX or action == "keep":
            dest = "INBOX"
        elif action == "delete":
            dest = QUARANTINE
        else:
            dest = target
        if dest == msg["_folder"]:
            summary[("stay", dest)] += 1
            continue
        msg["_reason"] = reason
        plan[(msg["_folder"], dest)].append(msg)
        summary[("move", dest)] += 1

    for (src, dest), msgs in sorted(plan.items()):
        c.log(f"{src} -> {dest}: {len(msgs)}")

    # 3. move
    log = open(os.path.join(out, "executed.jsonl"), "a")
    moved = Counter()
    if EXECUTE:
        for (src, dest), msgs in sorted(plan.items()):
            ok(*conn.imap.select(c.quote(src)), f"SELECT {src}")
            for i in range(0, len(msgs), CHUNK):
                chunk = msgs[i : i + CHUNK]
                uidset = ",".join(str(m["uid"]) for m in chunk)
                for attempt in range(3):
                    try:
                        typ, data = conn.imap.uid("MOVE", uidset, c.quote(enc(dest)))
                        ok(typ, data, f"MOVE {src}->{dest}")
                        break
                    except Exception as e:
                        c.log(f"  retry {attempt + 1}: {e}")
                        if attempt == 2:
                            raise
                        conn.reconnect()
                        conn.imap.select(c.quote(src))
                for m in chunk:
                    log.write(json.dumps({"src": src, "dest": dest, "uid": m["uid"], "reason": m["_reason"],
                                          "from": d.real_sender(m["from_addr"]), "subject": m["subject"][:120],
                                          "date": m["date"].isoformat() if m["date"] else ""}, ensure_ascii=False) + "\n")
                moved[dest] += len(chunk)
                log.flush()
                c.log(f"  {src} -> {dest}: {min(i + CHUNK, len(msgs))}/{len(msgs)}")
    log.close()

    # 4. leftovers: merge spam -> Spam, delete empty non-special folders
    folder_info = {f["name"]: f for f in c.list_folders(conn.imap)}
    if "spam" in folder_info and "Spam" in folder_info:
        typ, data = conn.imap.select('"spam"')
        n = int(data[0]) if typ == "OK" else 0
        c.log(f"{'merge' if EXECUTE else 'would merge'} spam ({n}) -> Spam")
        if EXECUTE and n:
            ok(*conn.imap.uid("MOVE", "1:*", '"Spam"'), "MOVE spam->Spam")
        LEFTOVERS.append("spam")
    conn.imap.select("INBOX", readonly=True)
    for name in LEFTOVERS:
        f = folder_info.get(name)
        if not f:
            continue
        if re.search(r"\\(Sent|Trash|Junk|Drafts|Archive|All|Flagged)", f["flags"]):
            c.log(f"skip {name}: special-use {f['flags']}")
            continue
        st = c.folder_status(conn.imap, name)
        if st.get("messages") or 0:
            c.log(f"skip {name}: not empty ({st['messages']})")
            continue
        c.log(f"{'DELETE' if EXECUTE else 'would delete'} folder {name}")
        if EXECUTE:
            conn.imap.unsubscribe(c.quote(name))
            ok(*conn.imap.delete(c.quote(name)), f"DELETE {name}")

    # 5. verify
    L = [f"# Execute ({'applied' if EXECUTE else 'preview'})", "", "| Folder | Messages after |", "|---|---:|"]
    for f in c.list_folders(conn.imap):
        if "\\Noselect" in f["flags"]:
            continue
        st = c.folder_status(conn.imap, f["name"])
        L.append(f"| {f['display']} | {st.get('messages') or 0:,} |")
    L += ["", "## Planned moves", "", "| Target | Mails |", "|---|---:|"]
    for (kind, dest), n in sorted(summary.items()):
        L.append(f"| {kind} {dest} | {n:,} |")
    if EXECUTE:
        L += ["", f"Moved: {sum(moved.values()):,}"]
    conn.imap.logout()
    report = "\n".join(L) + "\n"
    open(os.path.join(out, "execute.md"), "w").write(report)
    print("\n===== REPORT BEGIN =====\n" + report + "===== REPORT END =====", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
