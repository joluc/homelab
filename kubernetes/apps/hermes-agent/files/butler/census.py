#!/usr/bin/env python3
"""Read-only IMAP mailbox census.

Fetches only metadata (size, flags, date and a few headers), never message bodies.
Opens every folder with EXAMINE (read-only), so nothing is marked read or changed.

Outputs (in OUTPUT_DIR):
  report.md    human readable summary incl. slowness diagnosis
  census.json  full aggregated data (input for the mail butler rules)
  senders.csv  one row per sender address

Environment:
  IMAP_HOST       default mxe97a.netcup.net (cert is *.netcup.net)
  IMAP_PORT       default 993
  IMAP_USER       required, e.g. you@example.com
  IMAP_PASSWORD   required
  MODE            full (default) | quick (latency, quota and folder stats only)
  OUTPUT_DIR      default ./census-out
  BATCH_SIZE      messages per FETCH, default 500
  FOLDERS         optional comma separated list of folders to scan (default: all)
  SAMPLE_SENDERS  top N senders to sample message content from (default 300, 0 = off)
  SAMPLE_PER_SENDER  recent messages sampled per sender (default 2)
  SNIPPET_CHARS   text snippet length per sampled message (default 800)

Sampling uses BODY.PEEK on the first 64 KB of a message, so nothing is marked read.
Snippets go to samples.jsonl (folder design input for the mail butler).

Stdlib only, Python 3.10+.
"""

from __future__ import annotations

import csv
import imaplib
import json
import os
import re
import socket
import ssl
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from email.header import decode_header, make_header
from email.parser import BytesHeaderParser
from email.utils import parseaddr

imaplib._MAXLINE = 50_000_000  # large LIST/FETCH lines

HOST = os.environ.get("IMAP_HOST", "mxe97a.netcup.net")
PORT = int(os.environ.get("IMAP_PORT", "993"))
USER = os.environ.get("IMAP_USER", "")
PASSWORD = os.environ.get("IMAP_PASSWORD", "")
MODE = os.environ.get("MODE", "full")
OUTPUT_DIR = os.environ.get("OUTPUT_DIR", "./census-out")
BATCH_SIZE = int(os.environ.get("BATCH_SIZE", "500"))
SAMPLE_SENDERS = int(os.environ.get("SAMPLE_SENDERS", "300"))
SAMPLE_PER_SENDER = int(os.environ.get("SAMPLE_PER_SENDER", "2"))
SNIPPET_CHARS = int(os.environ.get("SNIPPET_CHARS", "800"))
ONLY_FOLDERS = [f.strip() for f in os.environ.get("FOLDERS", "").split(",") if f.strip()]

HEADER_FIELDS = ("FROM SUBJECT DATE LIST-ID LIST-UNSUBSCRIBE LIST-UNSUBSCRIBE-POST CONTENT-TYPE PRECEDENCE AUTO-SUBMITTED"
                 " X-ANONADDY-ORIGINAL-FROM-HEADER X-ANONADDY-ORIGINAL-SENDER X-ANONADDY-SPAM")
FETCH_ITEMS = f"(UID RFC822.SIZE FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS ({HEADER_FIELDS})])"

META_RE = {
    "uid": re.compile(rb"UID (\d+)"),
    "size": re.compile(rb"RFC822\.SIZE (\d+)"),
    "flags": re.compile(rb"FLAGS \(([^)]*)\)"),
    "date": re.compile(rb'INTERNALDATE "([^"]+)"'),
}
LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\) (?P<delim>"[^"]*"|NIL) (?P<name>.+)')


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def decode_mutf7(name: str) -> str:
    """Decode IMAP modified UTF-7 folder names for display."""
    out, i = [], 0
    while i < len(name):
        if name[i] == "&":
            j = name.index("-", i)
            if j == i + 1:
                out.append("&")
            else:
                import base64
                b64 = name[i + 1 : j].replace(",", "/")
                b64 += "=" * (-len(b64) % 4)
                out.append(base64.b64decode(b64).decode("utf-16-be"))
            i = j + 1
        else:
            out.append(name[i])
            i += 1
    return "".join(out)


def dec(value) -> str:
    if value is None:
        return ""
    try:
        return str(make_header(decode_header(str(value)))).strip()
    except Exception:
        return str(value).strip()


def quote(folder: str) -> str:
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


# ---------------------------------------------------------------- connection


class Conn:
    def __init__(self) -> None:
        self.imap: imaplib.IMAP4_SSL | None = None
        self.timings: dict[str, float] = {}

    def connect(self, measure: bool = False) -> None:
        t0 = time.perf_counter()
        addr = socket.getaddrinfo(HOST, PORT, proto=socket.IPPROTO_TCP)[0][4][0]
        t_dns = time.perf_counter()
        raw = socket.create_connection((addr, PORT), timeout=60)
        t_tcp = time.perf_counter()
        ctx = ssl.create_default_context()
        sock = ctx.wrap_socket(raw, server_hostname=HOST)
        t_tls = time.perf_counter()
        sock.close()
        # imaplib opens its own socket; the probe above isolates DNS/TCP/TLS cost.
        t1 = time.perf_counter()
        self.imap = imaplib.IMAP4_SSL(HOST, PORT, ssl_context=ctx, timeout=120)
        t_greet = time.perf_counter()
        self.imap.login(USER, PASSWORD)
        t_login = time.perf_counter()
        if measure:
            self.timings = {
                "resolved_ip": addr,
                "dns_ms": (t_dns - t0) * 1000,
                "tcp_connect_ms": (t_tcp - t_dns) * 1000,
                "tls_handshake_ms": (t_tls - t_tcp) * 1000,
                "imap_connect_and_greeting_ms": (t_greet - t1) * 1000,
                "login_ms": (t_login - t_greet) * 1000,
            }

    def reconnect(self) -> None:
        try:
            if self.imap:
                self.imap.logout()
        except Exception:
            pass
        self.connect()


def noop_rtt(imap: imaplib.IMAP4_SSL, n: int = 5) -> list[float]:
    out = []
    for _ in range(n):
        t = time.perf_counter()
        imap.noop()
        out.append((time.perf_counter() - t) * 1000)
    return out


def list_folders(imap: imaplib.IMAP4_SSL) -> list[dict]:
    typ, data = imap.list()
    folders = []
    items = list(data)
    i = 0
    while i < len(items):
        item = items[i]
        if isinstance(item, tuple):  # literal folder name
            m = LIST_RE.match(item[0])
            name = item[1].decode()
            flags = m.group("flags").decode() if m else ""
        else:
            if item is None:
                i += 1
                continue
            m = LIST_RE.match(item)
            if not m:
                i += 1
                continue
            flags = m.group("flags").decode()
            name = m.group("name").decode()
            if name.startswith('"') and name.endswith('"'):
                name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        delim = m.group("delim").decode().strip('"') if m else "/"
        folders.append({"name": name, "display": decode_mutf7(name), "flags": flags, "delim": delim})
        i += 1
    return folders


def get_quota(imap: imaplib.IMAP4_SSL) -> dict:
    try:
        typ, data = imap.getquotaroot("INBOX")
        text = b" ".join(d for d in data if isinstance(d, bytes)).decode(errors="replace")
        for d in data:
            if isinstance(d, list):
                text += " " + " ".join(x.decode(errors="replace") for x in d if isinstance(x, bytes))
        m = re.search(r"STORAGE (\d+) (\d+)", text)
        res = {"raw": text}
        if m:
            used, limit = int(m.group(1)) * 1024, int(m.group(2)) * 1024
            res.update(used_bytes=used, limit_bytes=limit, used_pct=used / limit * 100 if limit else None)
        m = re.search(r"MESSAGE (\d+) (\d+)", text)
        if m:
            res.update(messages_used=int(m.group(1)), messages_limit=int(m.group(2)))
        return res
    except Exception as e:
        return {"error": str(e)}


def folder_status(imap: imaplib.IMAP4_SSL, folder: str) -> dict:
    t = time.perf_counter()
    typ, data = imap.status(quote(folder), "(MESSAGES UNSEEN RECENT)")
    status_ms = (time.perf_counter() - t) * 1000
    text = data[0].decode(errors="replace") if data and data[0] else ""
    res = {"status_ms": status_ms}
    for key in ("MESSAGES", "UNSEEN", "RECENT"):
        m = re.search(rf"{key} (\d+)", text)
        res[key.lower()] = int(m.group(1)) if m else None
    return res


# ---------------------------------------------------------------- scanning


def parse_fetch(data) -> list[dict]:
    msgs = []
    parser = BytesHeaderParser()
    for item in data:
        if not isinstance(item, tuple):
            continue
        meta, hdr = item[0], item[1]
        m = {k: r.search(meta) for k, r in META_RE.items()}
        if not m["uid"]:
            continue
        flags = m["flags"].group(1).decode() if m["flags"] else ""
        h = parser.parsebytes(hdr or b"")
        name, addr = parseaddr(dec(h.get("From")))
        # addy forwards with From: <word>+<sender>=<domain>@<alias domain>; the real sender
        # is in its X-AnonAddy-Original-* headers. Rules match the real sender, and the
        # alias is kept so spam can be traced to the alias that leaked.
        alias = ""
        orig = dec(h.get("X-AnonAddy-Original-From-Header")) or dec(h.get("X-AnonAddy-Original-Sender"))
        if orig and "+" in addr.split("@")[0]:
            oname, oaddr = parseaddr(orig)
            if "@" in oaddr:
                alias = re.sub(r"\+[^@]*@", "@", addr.lower(), count=1)
                name, addr = oname or name, oaddr
        idate = None
        if m["date"]:
            try:
                idate = datetime.strptime(m["date"].group(1).decode(), "%d-%b-%Y %H:%M:%S %z")
            except ValueError:
                pass
        msgs.append(
            {
                "uid": int(m["uid"].group(1)),
                "size": int(m["size"].group(1)) if m["size"] else 0,
                "seen": "\\Seen" in flags,
                "deleted": "\\Deleted" in flags,
                "flagged": "\\Flagged" in flags,
                "date": idate,
                "from_name": name,
                "from_addr": addr.lower(),
                "subject": dec(h.get("Subject"))[:150],
                "list_id": dec(h.get("List-Id"))[:150],
                "unsub": dec(h.get("List-Unsubscribe")),
                "unsub_post": bool(h.get("List-Unsubscribe-Post")),
                "multipart_mixed": "multipart/mixed" in (h.get("Content-Type") or "").lower(),
                "bulk": (h.get("Precedence") or "").lower() in ("bulk", "list", "junk")
                or (h.get("Auto-Submitted") or "no").lower() != "no",
                "alias": alias,
                "addy_spam": (h.get("X-AnonAddy-Spam") or "").strip().lower() == "yes",
            }
        )
    return msgs


def scan_folder(conn: Conn, folder: str, count: int) -> tuple[list[dict], dict]:
    t = time.perf_counter()
    conn.imap.select(quote(folder), readonly=True)
    examine_ms = (time.perf_counter() - t) * 1000
    msgs: list[dict] = []
    fetch_s = 0.0
    start = 1
    while start <= count:
        end = min(start + BATCH_SIZE - 1, count)
        for attempt in range(4):
            try:
                t = time.perf_counter()
                typ, data = conn.imap.fetch(f"{start}:{end}", FETCH_ITEMS)
                fetch_s += time.perf_counter() - t
                if typ != "OK":
                    raise imaplib.IMAP4.error(f"FETCH {typ}")
                msgs.extend(parse_fetch(data))
                break
            except (imaplib.IMAP4.abort, imaplib.IMAP4.error, OSError, ssl.SSLError) as e:
                log(f"  batch {start}:{end} failed ({e}), retry {attempt + 1}/3")
                if attempt == 3:
                    raise
                time.sleep(2 * (attempt + 1))
                conn.reconnect()
                conn.imap.select(quote(folder), readonly=True)
        log(f"  {folder}: {end}/{count} ({len(msgs) / fetch_s if fetch_s else 0:.0f} msg/s)")
        start = end + 1
    perf = {
        "examine_ms": examine_ms,
        "fetch_s": fetch_s,
        "msgs_per_s": len(msgs) / fetch_s if fetch_s else None,
    }
    return msgs, perf


# ---------------------------------------------------------------- sampling


def html_to_text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", " ", html)
    html = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", html)
    text = re.sub(r"<[^>]+>", " ", html)
    import html as h
    return h.unescape(text)


def extract_snippet(raw: bytes) -> tuple[str, list[str]]:
    from email import message_from_bytes, policy
    msg = message_from_bytes(raw, policy=policy.default)
    plain, html, attachments = None, None, []
    for part in msg.walk():
        if part.is_multipart():
            continue
        fn = part.get_filename()
        if fn or part.get_content_disposition() == "attachment":
            attachments.append(dec(fn) or part.get_content_type())
            continue
        ctype = part.get_content_type()
        try:
            content = part.get_content()
        except Exception:
            payload = part.get_payload(decode=True) or b""
            content = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        if ctype == "text/plain" and plain is None:
            plain = content
        elif ctype == "text/html" and html is None:
            html = content
    text = plain if plain and plain.strip() else html_to_text(html or "")
    text = re.sub(r"[ \t\u00a0\u200c\u034f]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    return text[:SNIPPET_CHARS], attachments


def sample_messages(conn: Conn, analysis: dict, out_path: str) -> int:
    by_folder: dict[str, list[tuple]] = defaultdict(list)
    for s in analysis["senders"][:SAMPLE_SENDERS]:
        for raw, disp, uid in s.get("_sample_refs", []):
            by_folder[raw].append((uid, disp, s))
    n = 0
    with open(out_path, "w") as fh:
        for raw, items in by_folder.items():
            conn.imap.select(quote(raw), readonly=True)
            for i in range(0, len(items), 50):
                chunk = items[i : i + 50]
                uids = ",".join(str(u) for u, _, _ in chunk)
                info = {u: (d, s) for u, d, s in chunk}
                try:
                    typ, data = conn.imap.uid("FETCH", uids, "(UID BODY.PEEK[]<0.65536>)")
                except (imaplib.IMAP4.abort, OSError, ssl.SSLError) as e:
                    log(f"  sample fetch failed in {raw} ({e}), reconnecting")
                    conn.reconnect()
                    conn.imap.select(quote(raw), readonly=True)
                    continue
                for item in data:
                    if not isinstance(item, tuple):
                        continue
                    m = META_RE["uid"].search(item[0])
                    if not m or int(m.group(1)) not in info:
                        continue
                    disp, s = info[int(m.group(1))]
                    try:
                        snippet, atts = extract_snippet(item[1])
                        hdr = BytesHeaderParser().parsebytes(item[1])
                    except Exception as e:
                        snippet, atts, hdr = f"(parse error: {e})", [], {}
                    fh.write(json.dumps({
                        "sender": s["address"],
                        "sender_name": s["name"],
                        "sender_kind": s["kind"],
                        "sender_count": s["count"],
                        "folder": disp,
                        "date": dec(hdr.get("Date")) if hdr else "",
                        "subject": dec(hdr.get("Subject")) if hdr else "",
                        "to": dec(hdr.get("To"))[:200] if hdr else "",
                        "list_id": s["list_id"],
                        "attachments": atts,
                        "snippet": snippet,
                    }, ensure_ascii=False) + "\n")
                    n += 1
            log(f"  sampled {n} messages so far")
    return n


# ---------------------------------------------------------------- analysis


def domain_of(addr: str) -> str:
    return addr.split("@", 1)[1] if "@" in addr else addr or "(none)"


def analyze(folders: list[dict], all_msgs: dict[str, list[dict]]) -> dict:
    senders: dict[str, dict] = {}
    domains: Counter = Counter()
    domain_size: Counter = Counter()
    years: dict[int, dict] = defaultdict(lambda: {"count": 0, "size": 0})
    largest: list[tuple] = []
    lists: dict[str, dict] = {}

    for folder, msgs in all_msgs.items():
        for m in msgs:
            a = m["from_addr"] or "(none)"
            s = senders.setdefault(
                a,
                {
                    "address": a,
                    "name": m["from_name"],
                    "domain": domain_of(a),
                    "count": 0,
                    "unread": 0,
                    "size": 0,
                    "folders": Counter(),
                    "list_id": "",
                    "has_unsubscribe": False,
                    "one_click_unsubscribe": False,
                    "bulk": 0,
                    "first": None,
                    "last": None,
                    "subjects": [],
                    "_refs": [],
                },
            )
            s["_refs"].append((m["date"] or datetime.min.replace(tzinfo=timezone.utc), m.get("folder_raw", folder), folder, m["uid"]))
            s["count"] += 1
            s["unread"] += 0 if m["seen"] else 1
            s["size"] += m["size"]
            s["folders"][folder] += 1
            s["bulk"] += 1 if m["bulk"] else 0
            if m["list_id"]:
                s["list_id"] = m["list_id"]
            if m["unsub"]:
                s["has_unsubscribe"] = True
                s["one_click_unsubscribe"] |= m["unsub_post"] and "https://" in m["unsub"]
            if m["date"]:
                s["first"] = min(filter(None, [s["first"], m["date"]]))
                s["last"] = max(filter(None, [s["last"], m["date"]]))
                y = years[m["date"].year]
                y["count"] += 1
                y["size"] += m["size"]
            if len(s["subjects"]) < 5 and m["subject"] and m["subject"] not in s["subjects"]:
                s["subjects"].append(m["subject"])
            domains[s["domain"]] += 1
            domain_size[s["domain"]] += m["size"]
            if m["list_id"]:
                li = lists.setdefault(m["list_id"], {"list_id": m["list_id"], "count": 0, "unread": 0})
                li["count"] += 1
                li["unread"] += 0 if m["seen"] else 1
            largest.append((m["size"], folder, a, m["subject"], m["date"].isoformat() if m["date"] else ""))

    largest.sort(reverse=True)
    for s in senders.values():
        refs = sorted(s.pop("_refs"), key=lambda r: r[0], reverse=True)
        s["_sample_refs"] = [(raw, disp, uid) for _, raw, disp, uid in refs[:SAMPLE_PER_SENDER]]
        s["read_ratio"] = 1 - s["unread"] / s["count"] if s["count"] else 0
        s["folders"] = dict(s["folders"])
        s["first"] = s["first"].isoformat() if s["first"] else None
        s["last"] = s["last"].isoformat() if s["last"] else None
        s["kind"] = (
            "newsletter/list" if s["has_unsubscribe"] or s["list_id"]
            else "automated" if s["bulk"] or re.match(r"(no-?reply|notification|info|news|mailer|bounce)", s["address"])
            else "person/other"
        )

    return {
        "senders": sorted(senders.values(), key=lambda s: -s["count"]),
        "domains": [{"domain": d, "count": c, "size": domain_size[d]} for d, c in domains.most_common()],
        "years": {y: years[y] for y in sorted(years)},
        "lists": sorted(lists.values(), key=lambda li: -li["count"]),
        "largest": [
            {"size": sz, "folder": f, "from": a, "subject": subj, "date": d} for sz, f, a, subj, d in largest[:50]
        ],
    }


def diagnose(t: dict, rtt: list[float], caps: list[str], quota: dict, folders: list[dict], analysis: dict | None) -> list[str]:
    out = []
    med_rtt = sorted(rtt)[len(rtt) // 2] if rtt else 0
    if med_rtt > 150:
        out.append(f"High IMAP round-trip time ({med_rtt:.0f} ms median NOOP). Every command waits this long; clients doing many small requests feel slow.")
    if t.get("login_ms", 0) > 1500:
        out.append(f"Slow login ({t['login_ms']:.0f} ms). Usually server-side load or authentication backend on shared hosting.")
    if t.get("tls_handshake_ms", 0) > 500:
        out.append(f"Slow TLS handshake ({t['tls_handshake_ms']:.0f} ms).")
    for cap, why in (
        ("IDLE", "no push; clients must poll"),
        ("CONDSTORE", "clients cannot fetch only changed flags; full resyncs per folder"),
        ("QRESYNC", "no quick resync after reconnect; Apple Mail re-downloads flag state of whole folders"),
        ("COMPRESS=DEFLATE", "no compression of IMAP traffic"),
    ):
        if cap not in caps:
            out.append(f"Server lacks {cap}: {why}.")
    if quota.get("used_pct") and quota["used_pct"] > 85:
        out.append(f"Mailbox is at {quota['used_pct']:.0f}% of quota ({human(quota['used_bytes'])} of {human(quota['limit_bytes'])}). Near-full mailboxes can reject mail and slow writes.")
    big = [f for f in folders if (f.get("messages") or 0) > 10_000]
    for f in big:
        out.append(f"Folder '{f['display']}' has {f['messages']:,} messages. Folders above ~10k make every resync and search slow; archive by year.")
    slow = [f for f in folders if f.get("examine_ms", 0) > 2000]
    for f in slow:
        out.append(f"Opening '{f['display']}' took {f['examine_ms'] / 1000:.1f} s (server-side index is slow for this folder).")
    deleted = sum(f.get("deleted", 0) for f in folders)
    if deleted:
        out.append(f"{deleted:,} messages are flagged \\Deleted but not expunged. They still count against quota and are synced by clients.")
    if len(folders) > 80:
        out.append(f"{len(folders)} folders. Apple Mail checks every folder on each sync.")
    unread_inbox = next((f.get("unseen") for f in folders if f["name"].upper() == "INBOX"), 0) or 0
    if unread_inbox > 2000:
        out.append(f"INBOX has {unread_inbox:,} unread messages.")
    if analysis and analysis["largest"]:
        top50 = sum(m["size"] for m in analysis["largest"])
        total = sum(f.get("size", 0) for f in folders) or 1
        if top50 / total > 0.15:
            out.append(f"The 50 largest messages make up {top50 / total * 100:.0f}% of the mailbox ({human(top50)}). Moving them out frees a lot of space.")
    rates = [f["msgs_per_s"] for f in folders if f.get("msgs_per_s")]
    if rates and min(rates) < 100:
        out.append(f"Header fetch throughput as low as {min(rates):.0f} msg/s in some folders (server-side slowness).")
    if not out:
        out.append("No obvious server-side problem found. If the client is still slow, compare with a local run (MODE=quick) to check your own connection, and consider rebuilding the Apple Mail mailbox index.")
    return out


# ---------------------------------------------------------------- report


def write_report(ctx: dict) -> str:
    t, quota, folders = ctx["timings"], ctx["quota"], ctx["folders"]
    rtt = ctx["noop_rtt_ms"]
    L = [f"# Mailbox census: {USER}", "", f"Generated {ctx['generated']} from `{socket.gethostname()}` (mode: {MODE}).", ""]
    L += ["## Why is it slow? (diagnosis)", ""] + [f"- {d}" for d in ctx["diagnosis"]] + [""]
    L += ["## Connection timings", "", "| Step | Time |", "|---|---|"]
    for k, v in t.items():
        L.append(f"| {k} | {v if isinstance(v, str) else f'{v:.0f} ms'} |")
    if rtt:
        L.append(f"| NOOP round-trip (min/median/max) | {min(rtt):.0f} / {sorted(rtt)[len(rtt) // 2]:.0f} / {max(rtt):.0f} ms |")
    L += ["", f"Server capabilities: `{' '.join(ctx['capabilities'])}`", ""]
    L += ["## Quota", ""]
    if "used_bytes" in quota:
        L.append(f"{human(quota['used_bytes'])} of {human(quota['limit_bytes'])} used ({quota['used_pct']:.1f}%).")
    else:
        L.append(f"Not available: `{quota.get('error') or quota.get('raw')}`")
    L += ["", "## Folders", "", "| Folder | Messages | Unread | Size | \\Deleted | Open (EXAMINE) | Fetch rate |", "|---|---:|---:|---:|---:|---:|---:|"]
    for f in sorted(folders, key=lambda f: -(f.get("messages") or 0)):
        rate = f"{f['msgs_per_s']:.0f} msg/s" if f.get("msgs_per_s") else ""
        size = human(f["size"]) if "size" in f else ""
        exm = f"{f['examine_ms']:.0f} ms" if "examine_ms" in f else f"{f['status_ms']:.0f} ms (STATUS)"
        L.append(f"| {f['display']} | {f.get('messages') or 0:,} | {f.get('unseen') or 0:,} | {size} | {f.get('deleted', '')} | {exm} | {rate} |")

    a = ctx.get("analysis")
    if a:
        L += ["", "## Mail per year", "", "| Year | Messages | Size |", "|---|---:|---:|"]
        for y, v in a["years"].items():
            L.append(f"| {y} | {v['count']:,} | {human(v['size'])} |")
        L += ["", "## Top 40 senders", "", "| Sender | Kind | Count | Read | Size | Unsubscribe | Last |", "|---|---|---:|---:|---:|---|---|"]
        for s in a["senders"][:40]:
            unsub = "one-click" if s["one_click_unsubscribe"] else ("yes" if s["has_unsubscribe"] else "")
            L.append(f"| {s['name'] or ''} <{s['address']}> | {s['kind']} | {s['count']:,} | {s['read_ratio'] * 100:.0f}% | {human(s['size'])} | {unsub} | {(s['last'] or '')[:10]} |")
        never_read = [s for s in a["senders"] if s["has_unsubscribe"] and s["count"] >= 5 and s["read_ratio"] < 0.1]
        L += ["", f"## Unsubscribe candidates ({len(never_read)} senders, >=5 mails, <10% read)", "", "| Sender | Count | Size | One-click |", "|---|---:|---:|---|"]
        for s in never_read[:60]:
            L.append(f"| {s['name'] or ''} <{s['address']}> | {s['count']:,} | {human(s['size'])} | {'yes' if s['one_click_unsubscribe'] else ''} |")
        L += ["", "## Top 25 domains", "", "| Domain | Messages | Size |", "|---|---:|---:|"]
        for d in a["domains"][:25]:
            L.append(f"| {d['domain']} | {d['count']:,} | {human(d['size'])} |")
        L += ["", "## 20 largest messages", "", "| Size | Folder | From | Subject | Date |", "|---:|---|---|---|---|"]
        for m in a["largest"][:20]:
            L.append(f"| {human(m['size'])} | {m['folder']} | {m['from']} | {m['subject'][:60]} | {m['date'][:10]} |")
        kinds = Counter()
        for s in a["senders"]:
            kinds[s["kind"]] += s["count"]
        L += ["", "## Mail by kind", ""] + [f"- {k}: {v:,}" for k, v in kinds.most_common()]
    if a and a.get("samples"):
        L += ["", f"Content samples: {a['samples']} messages in `samples.jsonl`."]
    L += ["", f"Total runtime: {ctx['runtime_s']:.0f} s"]
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------- main


def main() -> int:
    if not USER or not PASSWORD:
        print("IMAP_USER and IMAP_PASSWORD are required", file=sys.stderr)
        return 2
    started = time.perf_counter()
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    conn = Conn()
    log(f"connecting to {HOST}:{PORT} as {USER}")
    conn.connect(measure=True)
    log("timings: " + ", ".join(f"{k}={v if isinstance(v, str) else f'{v:.0f}ms'}" for k, v in conn.timings.items()))
    caps = sorted(c.decode() if isinstance(c, bytes) else c for c in conn.imap.capabilities)
    rtt = noop_rtt(conn.imap)
    quota = get_quota(conn.imap)
    folders = list_folders(conn.imap)
    log(f"{len(folders)} folders, quota: {quota.get('used_pct', '?')}")

    selectable = [f for f in folders if "\\Noselect" not in f["flags"] and "\\NonExistent" not in f["flags"]]
    if ONLY_FOLDERS:
        selectable = [f for f in selectable if f["name"] in ONLY_FOLDERS or f["display"] in ONLY_FOLDERS]
    for f in selectable:
        f.update(folder_status(conn.imap, f["name"]))
    total_msgs = sum(f.get("messages") or 0 for f in selectable)
    log(f"{total_msgs:,} messages in {len(selectable)} selectable folders")

    all_msgs: dict[str, list[dict]] = {}
    analysis = None
    if MODE == "full":
        for f in sorted(selectable, key=lambda f: f.get("messages") or 0):
            n = f.get("messages") or 0
            log(f"scanning '{f['display']}' ({n:,} messages)")
            if n == 0:
                conn.imap.select(quote(f["name"]), readonly=True)
                f.update(size=0, deleted=0)
                continue
            msgs, perf = scan_folder(conn, f["name"], n)
            for m in msgs:
                m["folder_raw"] = f["name"]
            f.update(perf)
            f["size"] = sum(m["size"] for m in msgs)
            f["deleted"] = sum(1 for m in msgs if m["deleted"])
            f["oldest"] = min((m["date"] for m in msgs if m["date"]), default=None)
            f["oldest"] = f["oldest"].isoformat() if f["oldest"] else None
            all_msgs[f["display"]] = msgs
        analysis = analyze(selectable, all_msgs)
        del all_msgs
        if SAMPLE_SENDERS > 0:
            log(f"sampling content from top {SAMPLE_SENDERS} senders ({SAMPLE_PER_SENDER} each)")
            try:
                conn.reconnect()
                analysis["samples"] = sample_messages(conn, analysis, os.path.join(OUTPUT_DIR, "samples.jsonl"))
            except Exception as e:
                log(f"sampling failed: {e}")
                analysis["samples"] = 0
        for s in analysis["senders"]:
            s.pop("_sample_refs", None)

    try:
        conn.imap.logout()
    except Exception:
        pass

    ctx = {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "host": HOST,
        "user": USER,
        "timings": conn.timings,
        "noop_rtt_ms": rtt,
        "capabilities": caps,
        "quota": quota,
        "folders": selectable,
        "analysis": analysis,
        "runtime_s": time.perf_counter() - started,
    }
    ctx["diagnosis"] = diagnose(conn.timings, rtt, caps, quota, selectable, analysis)

    report = write_report(ctx)
    with open(os.path.join(OUTPUT_DIR, "report.md"), "w") as fh:
        fh.write(report)
    with open(os.path.join(OUTPUT_DIR, "census.json"), "w") as fh:
        json.dump(ctx, fh, indent=1, default=str, ensure_ascii=False)
    if analysis:
        with open(os.path.join(OUTPUT_DIR, "senders.csv"), "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["address", "name", "domain", "kind", "count", "unread", "read_ratio", "size_bytes", "list_id", "has_unsubscribe", "one_click", "first", "last", "folders", "sample_subjects"])
            for s in analysis["senders"]:
                w.writerow([s["address"], s["name"], s["domain"], s["kind"], s["count"], s["unread"], f"{s['read_ratio']:.2f}", s["size"], s["list_id"], s["has_unsubscribe"], s["one_click_unsubscribe"], s["first"], s["last"], json.dumps(s["folders"], ensure_ascii=False), " | ".join(s["subjects"])])

    print("\n===== REPORT BEGIN =====\n" + report + "===== REPORT END =====", flush=True)
    log(f"done, output in {OUTPUT_DIR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
