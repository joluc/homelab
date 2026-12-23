#!/usr/bin/env python3
"""Unsubscribe from senders that are still active and now land in Quarantine.

Selection: newest mail per sender in 'Quarantine' dated on/after SINCE, minus KEEP senders.
Method per sender (only the List-Unsubscribe header is used, never body links):
  one-click  RFC 8058 POST (List-Unsubscribe-Post: List-Unsubscribe=One-Click) to a public https URL
  mailto     unsubscribe mail via SMTP; skipped for Hide-My-Email senders (would reveal the real address)
  alias      Hide-My-Email sender without one-click: deactivate the alias in iCloud (manual)
  manual     only an https link without one-click, or nothing: listed for the user

EXECUTE=1 performs one-click (and mailto if MAILTO=1). Otherwise preview only.
Writes unsubscribe.json + unsubscribe.md to OUTPUT_DIR.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import smtplib
import socket
import ssl
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.message import EmailMessage
from email.parser import BytesHeaderParser
from email.utils import getaddresses

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import census as c  # noqa: E402
import dryrun as d  # noqa: E402

EXECUTE = os.environ.get("EXECUTE") == "1"
MAILTO = os.environ.get("MAILTO") == "1"
SINCE = os.environ.get("SINCE", "01-Sep-2026")
SMTP_HOST = os.environ.get("SMTP_HOST", c.HOST)
Q = "Quarantine"

# Never unsubscribe: newsletters you keep, services whose notifications you want, transactional senders
KEEP = (d.KEEP_NEWSLETTERS + r"|@(\S+\.)?apple\.com|icloud\.com$|splitwise|doctolib|eversports"
        r"|dhl\.|booking\.com|airbnb|idealo|github|accounts\.google|paypal|bank|traderepublic\.com$|bestellstatus@eventim"
        r"|security@|mailer-daemon|postmaster|@(\S+\.)?ups\.com$|united\.com$|lufthansa|uber\.com$|" + d._alt("keep_unsubscribe"))
KEPT_FOLDERS = ["Finance", "Orders", "Travel & Mobility", "Accounts & Security", "Tickets", "Tickets/Past", "Personal", "Domains & Hosting"]
HME_RE = r"_at_.+_[a-z0-9]{8,16}_[a-z0-9]{8}@(icloud\.com|privaterelay\.appleid\.com)$"


def public_https(url: str) -> bool:
    p = urllib.parse.urlparse(url)
    if p.scheme != "https" or not p.hostname:
        return False
    try:
        for info in socket.getaddrinfo(p.hostname, 443):
            ip = ipaddress.ip_address(info[4][0])
            if not ip.is_global or ip in ipaddress.ip_network("100.64.0.0/10"):
                return False
    except OSError:
        return False
    return True


def parse_unsub(value: str) -> tuple[list[str], list[str]]:
    urls = re.findall(r"<([^>]+)>", value or "")
    return [u for u in urls if u.lower().startswith("https://")], [u for u in urls if u.lower().startswith("mailto:")]


def one_click(url: str) -> str:
    req = urllib.request.Request(url, data=b"List-Unsubscribe=One-Click", method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "mail-butler/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20, context=ssl.create_default_context()) as r:
            return f"HTTP {r.status}"
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001
        return f"error: {e.__class__.__name__}"


def send_mailto(url: str) -> str:
    p = urllib.parse.urlparse(url)
    q = urllib.parse.parse_qs(p.query)
    msg = EmailMessage()
    msg["From"], msg["To"] = c.USER, urllib.parse.unquote(p.path)
    msg["Subject"] = q.get("subject", ["unsubscribe"])[0]
    msg.set_content(q.get("body", ["unsubscribe"])[0])
    try:
        with smtplib.SMTP_SSL(SMTP_HOST, 465, context=ssl.create_default_context(), timeout=30) as s:
            s.login(c.USER, c.PASSWORD)
            s.send_message(msg)
        return "sent"
    except Exception as e:  # noqa: BLE001
        return f"error: {e.__class__.__name__}"


def main() -> int:
    conn = c.Conn()
    conn.connect()
    # aliases in use for accounts/orders/tickets: never suggest deactivating those
    in_use: set[str] = set()
    for f in KEPT_FOLDERS:
        typ, data = conn.imap.select(c.quote(f.replace("&", "&-")), readonly=True)
        if typ != "OK" or int(data[0]) == 0:
            continue
        typ, data = conn.imap.fetch("1:*", "(BODY.PEEK[HEADER.FIELDS (TO DELIVERED-TO)])")
        for item in data:
            if isinstance(item, tuple):
                h = BytesHeaderParser().parsebytes(item[1])
                in_use |= {a.lower() for _, a in getaddresses([str(h.get("To", "")), str(h.get("Delivered-To", ""))]) if a}
    c.log(f"{len(in_use)} addresses in use in kept folders")
    latest: dict[str, dict] = {}
    seen: set[tuple[str, bytes]] = set()
    parser = BytesHeaderParser()
    for folder, crit in ((Q, f"SINCE {SINCE}"), (Q, "ALL"), ("INBOX", "ALL"), ("Newsletters", "ALL")):
        typ, data = conn.imap.select(c.quote(folder), readonly=True)
        typ, data = conn.imap.uid("SEARCH", None, crit)
        uids = data[0].split()
        forced_only = crit == "ALL"
        c.log(f"{folder} {crit}: {len(uids)} mails{' (forced senders only)' if forced_only else ''}")
        collect(conn, folder, uids, latest, parser, forced_only, seen)
    conn.imap.logout()
    return finish(latest, in_use)


def collect(conn, folder, uids, latest, parser, forced_only, seen):
    uids = [u for u in uids if (folder, u) not in seen]
    seen.update((folder, u) for u in uids)
    for i in range(0, len(uids), 500):
        chunk = b",".join(uids[i:i + 500]).decode()
        typ, data = conn.imap.uid("FETCH", chunk, "(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM TO DELIVERED-TO SUBJECT LIST-UNSUBSCRIBE LIST-UNSUBSCRIBE-POST)])")
        for item in data:
            if not isinstance(item, tuple):
                continue
            h = parser.parsebytes(item[1])
            raw_from = getaddresses([str(h.get("From", ""))])
            addr = (raw_from[0][1] if raw_from else "").lower()
            date = datetime.strptime(re.search(rb'INTERNALDATE "([^"]+)"', item[0]).group(1).decode(), "%d-%b-%Y %H:%M:%S %z")
            if forced_only and not d.m(d.UNSUBSCRIBED, d.real_sender(addr)):
                continue
            prev = latest.get(addr)
            entry = {"addr": addr, "real": d.real_sender(addr), "hme": bool(re.search(HME_RE, addr)), "date": date,
                     "subject": c.dec(h.get("Subject"))[:80], "unsub": c.dec(h.get("List-Unsubscribe")),
                     "post": "one-click" in str(h.get("List-Unsubscribe-Post", "")).lower(),
                     "to": ", ".join(a for _, a in getaddresses([str(h.get("To", "")), str(h.get("Delivered-To", ""))]) if a)}
            if prev:
                entry["count"] = prev["count"] + 1
                if prev["date"] > date:
                    prev["count"] = entry["count"]
                    continue
            else:
                entry["count"] = 1
            latest[addr] = entry


def finish(latest, in_use):
    results = []
    for e in sorted(latest.values(), key=lambda e: -e["count"]):
        forced = d.m(d.UNSUBSCRIBED, e["real"])
        if d.m(KEEP, e["real"]) and not forced:
            continue
        https, mailto = parse_unsub(e["unsub"])
        if https and e["post"] and public_https(https[0]):
            method, target = "one-click", https[0]
        elif mailto and not e["hme"]:
            method, target = "mailto", mailto[0]
        elif e["hme"]:
            alias = next((a for a in re.split(r",\s*", e["to"]) if a.endswith(("@icloud.com", "@privaterelay.appleid.com"))), e["to"])
            if alias.lower() in in_use:
                method, target = "manual", (https[0] if https else "") + f"  [alias {alias} also used for account mail: do NOT deactivate]"
            else:
                method, target = "alias", alias
        else:
            method, target = "manual", https[0] if https else ""
        status = ""
        if EXECUTE and method == "one-click":
            status = one_click(target)
        elif EXECUTE and MAILTO and method == "mailto":
            status = send_mailto(target)
        results.append({**{k: v for k, v in e.items() if k != "date"}, "last": e["date"].date().isoformat(),
                        "method": method, "target": target, "status": status})
        if status:
            c.log(f"  {method:9} {e['real'][:40]:40} {status}")

    out = c.OUTPUT_DIR
    os.makedirs(out, exist_ok=True)
    json.dump(results, open(os.path.join(out, "unsubscribe.json"), "w"), indent=1, ensure_ascii=False)
    by = {}
    for r in results:
        by.setdefault(r["method"], []).append(r)
    L = [f"# Unsubscribe ({'applied' if EXECUTE else 'preview'}): {len(results)} senders", ""]
    for method in ("one-click", "mailto", "alias", "manual"):
        rows = by.get(method, [])
        L += [f"## {method} ({len(rows)})", "", "| Mails | Sender | Last | Subject | Target | Status |", "|---:|---|---|---|---|---|"]
        for r in rows:
            tgt = r["target"] if method in ("alias", "mailto") else ((urllib.parse.urlparse(r["target"]).hostname or "") + (" " + r["target"].split("  ", 1)[1] if "  [" in r["target"] else ""))
            L.append(f"| {r['count']} | {r['real'][:40]} | {r['last']} | {r['subject'][:40]} | {tgt[:45]} | {r['status']} |")
        L.append("")
    report = "\n".join(L) + "\n"
    open(os.path.join(out, "unsubscribe.md"), "w").write(report)
    print("\n===== REPORT BEGIN =====\n" + report + "===== REPORT END =====", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
