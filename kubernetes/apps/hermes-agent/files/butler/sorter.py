#!/usr/bin/env python3
"""Mail butler sorter: the only component with mail access. No AI involved.

MODE=sort (every 15 min):
  - INBOX rules (state "pending": uid -> target folder):
      spam -> the account's junk folder immediately
      junk (Quarantine, Notifications) -> stays in INBOX until Jonathan has read it (or deletes it), then filed
      everything else -> stays in INBOX for INBOX_DAYS (7), then filed
  - new INBOX mail (UID > last seen) is classified with the rules in dryrun.py
  - notifications -> Notifications (7-day rolling), marketing/unsubscribed/retention -> Quarantine,
    everything else -> its folder; uncertain mail stays in INBOX
  - every mail that is kept (not Notifications/Quarantine/Spam) is queued for hermes as one JSON file
    in QUEUE_DIR/pending/ (headers, folder, 800-char text snippet). hermes never touches the mailbox.
  - requests from hermes (STATE_DIR/requests/*.json, written when Jonathan replies in Telegram) are applied:
      {"action": "move", "message_id": "<...>", "folder": "Finance"}   folder must be in ALLOWED_FOLDERS
      {"action": "quarantine", "message_id": "<...>"}
      {"action": "unsubscribe", "message_id": "<...>"}                 RFC 8058 one-click only, public https only
    results go to requests/done/ with a status field
MODE=maint (daily):
  - Notifications older than 7 days -> Quarantine
  - Tickets older than 45 days -> Tickets/Past
Search requests: {"action": "search", "query": "netcup mahnung", "account": "gmail"} -> up to 10 matches
  (sender, subject, date, folder, message_id, snippet) in requests/done/<file> under "results".
Several accounts share one queue and one request channel; each item/request carries "account".
Replies (approval with a code hermes never sees):
  {"action": "draft_reply", "account": "netcup", "message_id": "<...>", "body": "..."} -> the sorter builds a reply to
  the original sender only, saves it in the account's Drafts folder and sends Jonathan the draft plus a 4-char code
  directly via the Telegram bot API. {"action": "send", "account": "...", "code": "K7Q2"} sends it via SMTP.
  Max 20 sends per day; drafts expire after 7 days; a new draft for the same mail replaces the old one.
Permanent rules (shared by all accounts, handled by the netcup sorter):
  {"action": "add_rule", "sender": "torsoelectronics.com" | "x@y.de", "folder": "Orders"}  exact sender/domain only;
     rules into Quarantine/Spam need Jonathan's code (sent by the sorter via Telegram, then {"action": "confirm_rule", "code": "..."}).
  {"action": "remove_rule", "sender": "..."}   {"action": "list_rules"}
PDF attachments of queued mails are converted to text (first 1500 chars, pypdf installed once on the PVC).
DRY_RUN=1: classify and print, move nothing, write no queue files.

Env: IMAP_* (as census.py), ACCOUNT (netcup|gmail), STATE_DIR (per account), BUTLER_ROOT (shared queue/requests),
     SPAM_FOLDER, SENT_FOLDERS, DRY_RUN, MODE.
"""

from __future__ import annotations

import glob
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import census as c  # noqa: E402
import dryrun as d  # noqa: E402
import tickets as t  # noqa: E402

MODE = os.environ.get("MODE", "sort")
ACCOUNT = os.environ.get("ACCOUNT", "netcup")
BUTLER_ROOT = os.environ.get("BUTLER_ROOT", "/data/butler")
SPAM_FOLDER = os.environ.get("SPAM_FOLDER", "Spam")
SEARCH_FOLDERS = [x for x in os.environ.get("SEARCH_FOLDERS", "").split(",") if x]
PYLIB = os.path.join(BUTLER_ROOT, "pylib")
DRAFTS = os.path.join(BUTLER_ROOT, "drafts")
RULES = os.path.join(BUTLER_ROOT, "rules", "user_rules.json")
PENDING_RULES = os.path.join(BUTLER_ROOT, "rules", "pending")
SENDER_RE = re.compile(r"^([a-z0-9._%+-]+@)?[a-z0-9-]+(\.[a-z0-9-]+)+$")
DRAFTS_FOLDER = os.environ.get("DRAFTS_FOLDER", "Drafts")
SENT_FOLDER = os.environ.get("SENT_FOLDER", "Sent")  # empty: server stores sent mail itself (Gmail)
SMTP_HOST = os.environ.get("SMTP_HOST", "")
MAX_SENDS_PER_DAY = 20
DRY = os.environ.get("DRY_RUN") == "1"
STATE_DIR = os.environ.get("STATE_DIR", "/data/butler")
STATE = os.path.join(STATE_DIR, "sorter-state.json")
QUEUE = os.path.join(BUTLER_ROOT, "queue", "pending")
LOG = os.path.join(STATE_DIR, "sorter-log.jsonl")
COUNTS_CACHE = os.path.join(STATE_DIR, "sender-counts.json")
FIRST_RUN_SINCE = os.environ.get("FIRST_RUN_SINCE", "23-Dec-2026")
NO_QUEUE = {"Notifications", "Quarantine", "Spam"}
IMMEDIATE = {"Spam"}                        # spam leaves INBOX right away
AFTER_READ = {"Quarantine", "Notifications"}  # junk waits until read; everything else waits INBOX_DAYS
INBOX_DAYS = int(os.environ.get("INBOX_DAYS", "7"))
REQUESTS = os.path.join(BUTLER_ROOT, "requests")
ALLOWED_FOLDERS = ["INBOX", "Action", "Tickets", "Tickets/Past", "Finance", "Orders", "Travel & Mobility",
                   "Accounts & Security", "Domains & Hosting", "Newsletters", "Notifications", "Personal", "Quarantine", "Spam"]


def enc(name: str) -> str:
    if name == "Spam":
        name = SPAM_FOLDER
    return name.replace("&", "&-")


_existing: set[str] = set()


def ensure_folder(conn, name: str) -> None:
    """Create a target folder/label if missing (Gmail starts without the butler labels)."""
    if not _existing:
        _existing.update(f["name"] for f in c.list_folders(conn.imap))
    e = enc(name)
    if e not in _existing and not DRY:
        conn.imap.create(c.quote(e))
        conn.imap.subscribe(c.quote(e))
        _existing.add(e)


def pdf_texts(raw: bytes, limit: int = 1500) -> str:
    """Text of PDF attachments (invoices, dunning notices, tickets) so hermes sees amounts and deadlines."""
    if b"application/pdf" not in raw[:2_000_000].lower() and b".pdf" not in raw[:2_000_000].lower():
        return ""
    try:
        if not os.path.isdir(os.path.join(PYLIB, "pypdf")):
            import subprocess
            subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--no-cache-dir", "--target", PYLIB, "pypdf"],
                           check=True, capture_output=True, timeout=120)
        if PYLIB not in sys.path:
            sys.path.insert(0, PYLIB)
        import io
        from email import message_from_bytes, policy
        from pypdf import PdfReader
        out = []
        for part in message_from_bytes(raw, policy=policy.default).walk():
            fn = (part.get_filename() or "")
            if fn.lower().endswith(".pdf") or part.get_content_type() == "application/pdf":
                txt = "\n".join((pg.extract_text() or "") for pg in PdfReader(io.BytesIO(part.get_payload(decode=True))).pages[:3])
                out.append(f"[{fn}] " + re.sub(r"[ \t]+", " ", txt).strip())
            if sum(len(x) for x in out) > limit:
                break
        return "\n".join(out)[:limit]
    except Exception as e:  # noqa: BLE001
        return f"(pdf text unavailable: {e.__class__.__name__})"


def load(path, default):
    try:
        return json.load(open(path))
    except (OSError, ValueError):
        return default


def save(path, obj):
    if DRY:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    json.dump(obj, open(tmp, "w"), ensure_ascii=False, indent=1, default=str)
    os.replace(tmp, path)


def sender_counts(conn) -> None:
    """Sender volume across all folders (rule 13 needs it); cached for 24h."""
    cache = load(COUNTS_CACHE, {})
    if cache.get("ts", 0) > time.time() - 86400:
        d.SENDER_COUNTS.update(cache["counts"])
        return
    for f in c.list_folders(conn.imap):
        if "\\Noselect" in f["flags"]:
            continue
        typ, data = conn.imap.select(c.quote(f["name"]), readonly=True)
        if typ != "OK" or int(data[0]) == 0:
            continue
        typ, data = conn.imap.fetch("1:*", "(UID BODY.PEEK[HEADER.FIELDS (FROM)])")
        for m in c.parse_fetch(data):
            d.SENDER_COUNTS[d.real_sender(m["from_addr"])] += 1
    save(COUNTS_CACHE, {"ts": time.time(), "counts": dict(d.SENDER_COUNTS)})


def live_target(action: str, target: str, reason: str) -> str:
    if reason.startswith("spam"):
        return "Spam"
    if action == "delete":
        return "Notifications" if reason.startswith("notification") else "Quarantine"
    if action == "keep" or reason in ("personal: unknown person", "review: recent company mail, model decides"):
        return "INBOX"
    return target


def snippet(conn, uid: int, with_pdf: bool = False) -> tuple[str, list[str], str, str]:
    part = "BODY.PEEK[]" if with_pdf else "BODY.PEEK[]<0.65536>"
    typ, data = conn.imap.uid("FETCH", str(uid), f"({part})")
    raw = next((it[1] for it in data if isinstance(it, tuple)), b"")
    try:
        text, atts = c_extract(raw)
    except Exception as e:  # noqa: BLE001
        text, atts = f"(could not parse: {e.__class__.__name__})", []
    mid = re.search(rb"(?im)^message-id:\s*(<[^>\r\n]+>)", raw)
    pdf = pdf_texts(raw) if with_pdf and len(raw) < 15_000_000 else ""
    return text, atts, mid.group(1).decode(errors="replace") if mid else "", pdf


def c_extract(raw: bytes):
    # reuse the census snippet extractor (800 chars)
    c.SNIPPET_CHARS = 800
    return c.extract_snippet(raw)


def move_uids(conn, dest: str, uids: list[int]) -> None:
    ensure_folder(conn, dest)
    conn.imap.select("INBOX")
    typ, resp = conn.imap.uid("MOVE", ",".join(map(str, uids)), c.quote(enc(dest)))
    if typ != "OK":
        raise SystemExit(f"MOVE to {dest} failed: {resp}")


def file_aged_pending(conn, state: dict) -> None:
    """File pending mails: junk once read, everything else after INBOX_DAYS."""
    pending = state.get("pending", {})
    if not pending:
        return
    conn.imap.select("INBOX", readonly=DRY)
    typ, data = conn.imap.uid("FETCH", ",".join(pending), "(UID FLAGS INTERNALDATE)")
    present, aged, seen = set(), set(), set()
    cutoff = datetime.now(timezone.utc) - timedelta(days=INBOX_DAYS)
    for item in data:
        raw = item[0] if isinstance(item, tuple) else item
        mu = re.search(rb"UID (\d+)", raw or b"")
        md = re.search(rb'INTERNALDATE "([^"]+)"', raw or b"")
        if mu:
            u = mu.group(1).decode()
            present.add(u)
            if md and datetime.strptime(md.group(1).decode(), "%d-%b-%Y %H:%M:%S %z") < cutoff:
                aged.add(u)
            if b"\\Seen" in (raw or b""):
                seen.add(u)
    moves: dict[str, list[int]] = {}
    for uid in list(pending):
        if uid not in present:
            pending.pop(uid)  # moved or deleted by Jonathan
        elif (pending[uid] in AFTER_READ and uid in seen) or (pending[uid] not in AFTER_READ and uid in aged):
            moves.setdefault(pending.pop(uid), []).append(int(uid))
    if moves and not DRY:
        for dest, us in moves.items():
            move_uids(conn, dest, us)
    if moves:
        c.log("filed from INBOX (junk after reading, rest after "
              f"{INBOX_DAYS} days): " + ", ".join(f"{k}={len(v)}" for k, v in moves.items()))
    state["pending"] = pending


def sort_new(conn) -> None:
    state = load(STATE, {})
    typ, resp = conn.imap.status("INBOX", "(UIDVALIDITY)")
    uidvalidity = int(re.search(rb"UIDVALIDITY (\d+)", resp[0]).group(1))
    if state.get("uidvalidity") == uidvalidity:
        file_aged_pending(conn, state)
    else:
        state["pending"] = {}
    conn.imap.select("INBOX", readonly=DRY)
    same = state.get("uidvalidity") == uidvalidity and state.get("last_uid")
    if same:
        typ, data = conn.imap.uid("SEARCH", None, f"UID {state['last_uid'] + 1}:*")
    else:
        c.log(f"first run (or UIDVALIDITY changed): INBOX mail since {FIRST_RUN_SINCE}")
        typ, data = conn.imap.uid("SEARCH", None, f"SINCE {FIRST_RUN_SINCE}")
    uids = sorted(int(u) for u in data[0].split() if not same or int(u) > state["last_uid"])
    if not uids:
        c.log(f"no new mail ({len(state.get('pending', {}))} waiting in INBOX)")
        if not DRY:
            if not state.get("last_uid"):
                allu = conn.imap.uid("SEARCH", None, "ALL")[1][0].split()
                state["last_uid"] = int(allu[-1]) if allu else 0
            state["uidvalidity"] = uidvalidity
            save(STATE, state)
        return
    known = d.known_correspondents(conn)
    sender_counts(conn)
    conn.imap.select("INBOX", readonly=DRY)
    uidset = ",".join(map(str, uids))
    typ, data = conn.imap.uid("FETCH", uidset, "(UID BODYSTRUCTURE)")
    bss = {}
    for item in data:
        raw = item[0] if isinstance(item, tuple) else item
        if raw:
            mm = re.search(rb"UID (\d+) BODYSTRUCTURE (.*)", raw, re.S)
            if mm:
                bss[int(mm.group(1))] = mm.group(2).decode(errors="replace")
    typ, data = conn.imap.uid("FETCH", uidset, c.FETCH_ITEMS)
    msgs = c.parse_fetch(data)
    moves: dict[str, list[int]] = {}
    if not DRY:
        os.makedirs(QUEUE, exist_ok=True)
    log = open(LOG, "a") if not DRY else None
    for m in msgs:
        action, target, reason = d.classify(m, bss.get(m["uid"], ""), known, "INBOX")
        dest = live_target(action, target, reason)
        sender = d.real_sender(m["from_addr"])
        c.log(f"  {dest:22} {reason[:34]:34} {sender[:34]:34} {m['subject'][:50]}")
        if dest not in NO_QUEUE:
            has_pdf = t.has_attachment(bss.get(m["uid"], ""))[0]
            text, atts, mid, pdf = snippet(conn, m["uid"], with_pdf=has_pdf)
            item = {"account": ACCOUNT, "uid": m["uid"], "uidvalidity": uidvalidity, "message_id": mid, "folder": dest, "reason": reason,
                    "pdf_text": pdf,
                    "from": sender, "from_name": m["from_name"], "subject": m["subject"],
                    "date": m["date"].isoformat() if m["date"] else "", "attachments": atts, "snippet": text}
            if not DRY:
                path = os.path.join(QUEUE, f"{int(time.time())}-{ACCOUNT}-{m['uid']}.json")
                json.dump(item, open(path + ".tmp", "w"), ensure_ascii=False, indent=1)
                os.replace(path + ".tmp", path)
        if log:
            log.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(), "account": ACCOUNT, "uid": m["uid"], "dest": dest, "reason": reason,
                                  "from": sender, "subject": m["subject"][:120]}, ensure_ascii=False) + "\n")
        if dest in IMMEDIATE:
            moves.setdefault(dest, []).append(m["uid"])
        elif dest != "INBOX":
            state.setdefault("pending", {})[str(m["uid"])] = dest
    if log:
        log.close()
    if not DRY:
        for dest, us in moves.items():
            move_uids(conn, dest, us)
        state.update({"uidvalidity": uidvalidity, "last_uid": max(uids), "updated": datetime.now(timezone.utc).isoformat()})
        save(STATE, state)
    c.log(f"processed {len(msgs)} new mails: " + ", ".join(f"{k}={len(v)}" for k, v in moves.items())
          + f"; {len(state.get('pending', {}))} waiting in INBOX ({INBOX_DAYS} days)")


def find_message(conn, message_id: str) -> tuple[str, int] | None:
    mid = message_id.strip()
    if not re.fullmatch(r"<[^<>\s\"]{3,250}>", mid):
        return None
    for folder in ALLOWED_FOLDERS + SEARCH_FOLDERS:
        typ, _ = conn.imap.select(c.quote(enc(folder)))
        if typ != "OK":
            continue
        typ, data = conn.imap.uid("SEARCH", None, "HEADER", "Message-ID", f'"{mid}"')
        uids = data[0].split() if typ == "OK" and data and data[0] else []
        if uids:
            return folder, int(uids[-1])
    return None


def process_requests(conn) -> None:
    import glob
    import unsubscribe as u  # one-click helper with public-https check
    files = sorted(glob.glob(os.path.join(REQUESTS, "*.json")))
    if not files:
        return
    os.makedirs(os.path.join(REQUESTS, "done"), exist_ok=True)
    for f in files[:50]:
        try:
            req = json.load(open(f))
        except FileNotFoundError:
            continue  # the other account's sorter (same schedule, shared queue) took it meanwhile
        except ValueError:
            req = {}
        if req.get("account", "netcup") != ACCOUNT:
            continue  # another account's sorter handles it
        try:
            action, mid = req.get("action"), req.get("message_id", "")
            if action == "search":
                req["results"] = search(conn, str(req.get("query", "")))
                status = f"{len(req['results'])} result(s)"
                found = None
            elif action in ("add_rule", "remove_rule", "list_rules", "confirm_rule"):
                status = rule_action(req)
                found = None
                action = "search"
            elif action in ("draft_reply", "send"):
                status = draft_reply(conn, req) if action == "draft_reply" else send_draft(conn, req)
                req.pop("body", None) if action == "send" else None
                found = None
                action = "search"  # skip the move/quarantine branch below
            else:
                found = find_message(conn, mid)
            if action == "search":
                pass
            elif not found:
                status = "not found"
            elif action == "move" and req.get("folder") in ALLOWED_FOLDERS:
                src, uid = found
                conn.imap.select(c.quote(enc(src)))
                ensure_folder(conn, req["folder"])
                conn.imap.select(c.quote(enc(src)))
                typ, _ = conn.imap.uid("MOVE", str(uid), c.quote(enc(req["folder"])))
                status = f"moved {src} -> {req['folder']}: {typ}"
            elif action == "quarantine":
                src, uid = found
                conn.imap.select(c.quote(enc(src)))
                ensure_folder(conn, "Quarantine")
                conn.imap.select(c.quote(enc(src)))
                typ, _ = conn.imap.uid("MOVE", str(uid), c.quote("Quarantine"))
                status = f"quarantined from {src}: {typ}"
            elif action == "unsubscribe":
                src, uid = found
                conn.imap.select(c.quote(enc(src)), readonly=True)
                typ, data = conn.imap.uid("FETCH", str(uid), "(BODY.PEEK[HEADER.FIELDS (LIST-UNSUBSCRIBE LIST-UNSUBSCRIBE-POST)])")
                h = next((it[1].decode(errors="replace") for it in data if isinstance(it, tuple)), "")
                https, _ = u.parse_unsub(h)
                if https and "one-click" in h.lower() and u.public_https(https[0]):
                    status = "unsubscribe " + (u.one_click(https[0]) if not DRY else "(dry run)")
                else:
                    status = "no one-click unsubscribe available"
            else:
                status = "rejected: unknown action or folder not allowed"
        except Exception as e:  # noqa: BLE001
            keep = {k: req.get(k) for k in ("action", "account", "query") if req.get("action") == "search"}
            req, status = {"raw": os.path.basename(f), **keep}, f"error: {e.__class__.__name__}"
        c.log(f"request {os.path.basename(f)}: {status}")
        if not DRY:
            req["status"], req["processed"] = status, datetime.now(timezone.utc).isoformat()
            json.dump(req, open(os.path.join(REQUESTS, "done", os.path.basename(f)), "w"), ensure_ascii=False, indent=1, default=str)
            os.remove(f)


def telegram(text: str) -> None:
    """Message Jonathan directly from the sorter (bypasses hermes, so the send code never enters its context)."""
    import urllib.parse, urllib.request
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_ALLOWED_USERS", "").split(",")[0].strip()
    if not token or not chat or DRY:
        c.log("telegram (not sent): " + text[:120].replace("\n", " | "))
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text[:4000], "disable_web_page_preview": "true"}).encode()
    for attempt in range(3):
        try:
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20).read()
            return
        except Exception as e:  # noqa: BLE001  never fail a request because the notification failed
            c.log(f"telegram attempt {attempt + 1} failed: {e.__class__.__name__}")
            time.sleep(3)


def code_hash(code: str) -> str:
    """Keyed hash: the PVC is readable by hermes, so only an HMAC keyed with a sorter-only secret is stored."""
    import hashlib, hmac
    return hmac.new(("butler-send:" + c.PASSWORD).encode(), code.encode(), hashlib.sha256).hexdigest()


def draft_reply(conn, req: dict) -> str:
    import secrets
    from email.message import EmailMessage
    from email.parser import BytesHeaderParser
    from email.utils import formatdate, getaddresses, make_msgid
    body = str(req.get("body", "")).strip()
    if not body or len(body) > 5000:
        return "rejected: empty or too long body"
    found = find_message(conn, req.get("message_id", ""))
    if not found:
        return "not found"
    src, uid = found
    conn.imap.select(c.quote(enc(src)), readonly=True)
    typ, data = conn.imap.uid("FETCH", str(uid), "(BODY.PEEK[HEADER] BODY.PEEK[]<0.65536>)")
    parts = [it[1] for it in data if isinstance(it, tuple)]
    h = BytesHeaderParser().parsebytes(parts[0])
    to = getaddresses([str(h.get("Reply-To") or h.get("From") or "")])
    if not to or "@" not in to[0][1]:
        return "rejected: original has no usable sender"
    to_name, to_addr = to[0]
    if d.m(r"no-?reply|do-?not-?reply|mailer-daemon|notifications?@", to_addr):
        return "rejected: original sender does not accept replies"
    subj = c.dec(h.get("Subject"))
    orig_text, _ = c_extract(parts[1] if len(parts) > 1 else b"")
    quoted = "\n".join("> " + ln for ln in orig_text.splitlines()[:25])
    msg = EmailMessage()
    msg["From"], msg["To"] = c.USER, (f'"{to_name}" <{to_addr}>' if to_name else to_addr)
    msg["Subject"] = subj if subj.lower().startswith(("re:", "aw:")) else f"Re: {subj}"
    msg["Date"], msg["Message-ID"] = formatdate(localtime=True), make_msgid(domain=c.USER.split("@")[-1])
    mid = str(h.get("Message-ID", "")).strip()
    if mid:
        msg["In-Reply-To"] = mid
        msg["References"] = (str(h.get("References", "")) + " " + mid).strip()
    date_line = str(h.get("Date", ""))
    msg.set_content(f"{body}\n\nAm {date_line} schrieb {to_name or to_addr}:\n{quoted}\n")
    code = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(4))
    os.makedirs(DRAFTS, exist_ok=True)
    for old in glob.glob(os.path.join(DRAFTS, "*.json")):  # replace an older draft for the same mail
        o = load(old, {})
        if o.get("in_reply_to") == mid and o.get("account") == ACCOUNT and o.get("status") == "pending":
            o["status"] = "replaced"
            save(old, o)
    did = f"{int(time.time())}-{secrets.token_hex(3)}"
    save(os.path.join(DRAFTS, did + ".json"), {"id": did, "code_hmac": code_hash(code), "account": ACCOUNT, "status": "pending",
         "created": time.time(), "in_reply_to": mid, "to": to_addr, "subject": msg["Subject"], "eml": msg.as_string()})
    if not DRY:
        conn.imap.append(c.quote(enc(DRAFTS_FOLDER)), "(\\Draft)", None, msg.as_bytes())
    telegram(f"📝 Draft reply ({ACCOUNT})\nTo: {to_name or to_addr} <{to_addr}>\nSubject: {msg['Subject']}\n\n{body}\n\n"
             f"To send it, reply:  send {code}\nTo change it, tell Bjørn what to change. Also in your Drafts folder.")
    return f"draft ready, code sent to Jonathan via Telegram (id {did})"


def send_draft(conn, req: dict) -> str:
    import smtplib, ssl
    code = str(req.get("code", "")).strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{4}", code):
        return "rejected: invalid code"
    fails_path = os.path.join(STATE_DIR, "send-failures.json")
    fails = [t for t in load(fails_path, []) if time.time() - t < 86400]
    if len(fails) >= 5:
        return "rejected: sending locked after 5 wrong codes today"
    h = code_hash(code)
    cand = [x for x in (load(f, {}) for f in glob.glob(os.path.join(DRAFTS, "*.json")))
            if x.get("code_hmac") == h and x.get("status") == "pending" and x.get("account") == ACCOUNT
            and time.time() - x.get("created", 0) < 7 * 86400]
    if not cand:
        fails.append(time.time())
        save(fails_path, fails)
        if len(fails) >= 5:
            telegram("⚠️ Mail sending locked for 24h: 5 wrong send codes today. If that wasn't you, check Bjørn (hermes-agent).")
        return "rejected: no pending draft with this code"
    sent_today = [x for x in (load(f, {}) for f in glob.glob(os.path.join(DRAFTS, "*.json")))
                  if x.get("status") == "sent" and time.time() - x.get("sent_at", 0) < 86400]
    if len(sent_today) >= MAX_SENDS_PER_DAY:
        return "rejected: daily send limit reached"
    dr = cand[0]
    if DRY:
        return f"(dry run) would send to {dr['to']}"
    from email import message_from_string, policy
    msg = message_from_string(dr["eml"], policy=policy.default)
    with smtplib.SMTP_SSL(SMTP_HOST or c.HOST, 465, context=ssl.create_default_context(), timeout=30) as smtp:
        smtp.login(c.USER, c.PASSWORD)
        smtp.send_message(msg)
    if SENT_FOLDER:
        conn.imap.append(c.quote(enc(SENT_FOLDER)), "(\\Seen)", None, msg.as_bytes())
    # remove the stored draft copy
    typ, _ = conn.imap.select(c.quote(enc(DRAFTS_FOLDER)))
    if typ == "OK":
        typ, data = conn.imap.uid("SEARCH", None, "HEADER", "Message-ID", f'"{msg["Message-ID"]}"')
        for u in (data[0].split() if data and data[0] else []):
            conn.imap.uid("STORE", u.decode(), "+FLAGS", "(\\Deleted)")
        conn.imap.expunge()
    dr.update(status="sent", sent_at=time.time())
    save(os.path.join(DRAFTS, dr["id"] + ".json"), dr)
    telegram(f"✅ Sent to {dr['to']}: {dr['subject']}")
    return f"sent to {dr['to']}"


def rule_action(req: dict) -> str:
    import secrets
    a = req.get("action")
    rules = load(RULES, [])
    if a == "list_rules":
        req["rules"] = rules
        return f"{len(rules)} rule(s)"
    sender = str(req.get("sender", "")).strip().lower()
    if a == "remove_rule":
        new = [r for r in rules if r["sender"] != sender]
        if len(new) == len(rules):
            return "no such rule"
        save(RULES, new)
        telegram(f"🗂️ Rule removed: {sender}")
        return "removed"
    if a == "confirm_rule":
        h = code_hash(str(req.get("code", "")).strip().upper())
        for f in glob.glob(os.path.join(PENDING_RULES, "*.json")):
            p = load(f, {})
            if p.get("code_hmac") == h and time.time() - p.get("created", 0) < 86400:
                os.remove(f)
                return add_rule(p["sender"], p["folder"], rules)
        return "rejected: no pending rule with this code"
    folder = req.get("folder")
    if not SENDER_RE.match(sender) or folder not in ALLOWED_FOLDERS or folder == "INBOX":
        return "rejected: sender must be an exact address or domain, folder an existing folder"
    if folder in ("Quarantine", "Spam"):
        code = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(4))
        os.makedirs(PENDING_RULES, exist_ok=True)
        save(os.path.join(PENDING_RULES, f"{int(time.time())}-{secrets.token_hex(3)}.json"),
             {"sender": sender, "folder": folder, "code_hmac": code_hash(code), "created": time.time()})
        telegram(f"🗂️ Bjørn wants a rule: always move mail from {sender} to {folder}.\nThis hides mail, so it needs your OK.\nTo allow it, reply to Bjørn:  confirm rule {code}")
        return "waiting for Jonathan's confirmation (code sent via Telegram)"
    return add_rule(sender, folder, rules)


def add_rule(sender: str, folder: str, rules: list) -> str:
    rules = [r for r in rules if r["sender"] != sender] + [{"sender": sender, "folder": folder, "added": datetime.now(timezone.utc).isoformat()}]
    save(RULES, rules)
    telegram(f"🗂️ New rule: mail from {sender} → {folder}")
    return f"rule saved: {sender} -> {folder}"


def search_uids(conn, since: str, field: str, word: str) -> set[int]:
    """UIDs with word in FROM or SUBJECT. imaplib only sends ASCII, so non-ASCII words (umlauts) go as a
    UTF-8 literal with CHARSET UTF-8; imaplib allows one literal per command, appended last."""
    if word.isascii():
        typ, data = conn.imap.uid("SEARCH", None, "SINCE", since, field, f'"{word}"')
    else:
        conn.imap.literal = word.encode()
        typ, data = conn.imap.uid("SEARCH", "CHARSET", "UTF-8", "SINCE", since, field)
    return {int(u) for u in (data[0].split() if typ == "OK" and data and data[0] else [])}


def search(conn, query: str) -> list[dict]:
    """Read-only search for hermes: every word must appear in sender or subject; last 2 years, newest first."""
    words = [w for w in re.findall(r"[\w@.\-]{2,40}", query)][:5]
    if not words:
        return []
    since = (datetime.now() - timedelta(days=730)).strftime("%d-%b-%Y")
    results = []
    for folder in (SEARCH_FOLDERS or ["INBOX"] + ALLOWED_FOLDERS[1:]):
        typ, _ = conn.imap.select(c.quote(enc(folder)), readonly=True)
        if typ != "OK":
            continue
        hits = None
        for w in words:
            word_uids = set()
            for field in ("FROM", "SUBJECT"):
                word_uids |= search_uids(conn, since, field, w)
            hits = word_uids if hits is None else hits & word_uids
            if not hits:
                break
        uids = sorted(hits or (), reverse=True)[:10]
        if not uids:
            continue
        typ, data = conn.imap.uid("FETCH", ",".join(map(str, uids)), c.FETCH_ITEMS)
        for m in c.parse_fetch(data):
            text, atts, mid, pdf = snippet(conn, m["uid"], with_pdf=True)
            results.append({"account": ACCOUNT, "folder": folder, "uid": m["uid"], "message_id": mid,
                            "from": d.real_sender(m["from_addr"]), "subject": m["subject"],
                            "date": m["date"].isoformat() if m["date"] else "", "attachments": atts,
                            "snippet": text[:400], "pdf_text": pdf[:800]})
        if len(results) >= 10:
            break
    return sorted(results, key=lambda r: r["date"], reverse=True)[:10]


def maint(conn) -> None:
    for src, dest, days in (("Notifications", "Quarantine", 7), ("Tickets", "Tickets/Past", 45)):
        typ, data = conn.imap.select(c.quote(enc(src)), readonly=DRY)
        if typ != "OK":
            continue
        before = (datetime.now() - timedelta(days=days)).strftime("%d-%b-%Y")
        typ, data = conn.imap.uid("SEARCH", None, f"BEFORE {before}")
        uids = data[0].split()
        c.log(f"{src}: {len(uids)} older than {days} days -> {dest}")
        if uids and not DRY:
            typ, resp = conn.imap.uid("MOVE", b",".join(uids).decode(), c.quote(enc(dest)))
            if typ != "OK":
                raise SystemExit(f"MOVE failed: {resp}")


def main() -> int:
    conn = c.Conn()
    conn.connect()
    if MODE == "maint":
        maint(conn)
    else:
        process_requests(conn)
        sort_new(conn)
    conn.imap.logout()
    return 0


if __name__ == "__main__":
    sys.exit(main())
