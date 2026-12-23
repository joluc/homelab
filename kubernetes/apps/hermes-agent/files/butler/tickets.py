#!/usr/bin/env python3
"""Read-only scan for ticket mails (concerts, flights, trains, cinema, ...).

A mail counts as a ticket when it has a PDF or Apple Wallet pass (.pkpass) AND
either the sender is a known ticket/travel provider, or the subject or attachment
name looks like a ticket. Marketing mails from the same providers usually have no
such attachment, so they are not matched.

Uses BODYSTRUCTURE (attachment metadata only) + a few headers. Never downloads
attachments. Same env vars as census.py; writes tickets.json and tickets.md.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import census as c  # noqa: E402

FOLDERS = [f.strip() for f in os.environ.get("TICKET_FOLDERS", "INBOX,Archive,Trash").split(",") if f.strip()]

VENDORS = r"eventim|tixforgigs|ticketmaster|dice\.fm|residentadvisor|@ra\.co|billetto|koka36|reservix|adticket|ticketino|seetickets|eventbrite|tickettailor|pretix|eventive|eventix|ticketfritz|tickettoaster|ticket\.io|gewandhaus|ticketdirect|fusion-festival|bassliner|cccv\.de|yorck|kinoheld|cinetixx|luma-mail|wixevents|eventim-light|hellotickets|myticket|ticketswap|stubhub|viagogo|universe\.com|fever|dok-leipzig|visit\.dac\.dk"
ORDER_SUBJECT = r"bestellung|order|auftrag|tickets? (im anhang|for|für|zu)|your tickets|deine tickets|ihre tickets|billetter|kinokarte|eintrittskarte|ordrebekr|kaufbest|buchungsbest|booking confirm|registration confirmed|anmeldebest"
MARKETING = r"newsletter|kun få|tilbage til|early bird|komm zum|nicht vergessen|tickets zum fest|erhältlich|nur noch|last chance|sold out|udsolgt|rabatt|discount|gewinne|presale|vorverkauf|jetzt bei|zusatztermin|highlights?|empfehlung|entdecke|neu!|welcome|willkommen|verify|bestätige|passwor|zugangsdaten|login|security|meinung|bewerte|terms|policies|survey|umfrage"
SENDER_CATEGORY = [
    ("train/bus", r"bahn\.de|deutschebahn|flixbus|meinfernbus|berlinlinienbus|blablacar|dsb\.dk|rejsekort|sncf|oebb|vr\.fi|trenitalia|eurostar|bvg|hochbahn|leipzigmove"),
    ("flight", r"easyjet|ryanair|lufthansa|eurowings|norwegian|flysas|klm|airfrance|condor|wizzair|vueling|transavia|finnair|austrian|turkishairlines|thy\.com|amadeus|seajets"),
]
CATEGORIES = [
    ("concert/event", r"eventim|tixforgigs|ticketmaster|dice\.fm|residentadvisor|ra\.co|billetto|koka36|reservix|ticketino|seetickets|eventbrite|tickettailor|pretix|fever|myticket|adticket|ticketswap|stubhub|viagogo|fusion-festival|kulturkosmos|dgtl|bassliner|ueberstunde|tickets@|festival|konzert|concert"),
    ("flight", r"easyjet|ryanair|lufthansa|eurowings|norwegian|flysas|sas\.(se|dk|no)|klm|airfrance|condor|wizzair|vueling|transavia|boarding|bordkarte|flug|flight"),
    ("train/bus", r"bahn\.de|deutschebahn|bahn|flixbus|meinfernbus|blablacar|dsb\.dk|rejsekort|sncf|oebb|trenitalia|eurostar|sj\.se|bvg|hochbahn|hvv|leipzigmove|fahrkarte|fahrschein|zugbindung"),
    ("cinema/culture", r"kinoheld|cinetixx|yorck|cinestar|uci|museum|theater|oper|philharmonie"),
]
TICKETISH = r"ticket|e-ticket|eticket|boarding|bordkarte|fahrkarte|fahrschein|eintritt|einlass|wallet|pkpass|buchungsbest|booking confirm|your booking|ihre buchung|reservierung|order confirm|bestellbest|tickets?\b"
EXCLUDE = r"rechnung|invoice|agb|geschäftsbedingungen|terms|widerruf|datenschutz|privacy"


def has_attachment(bs: str) -> tuple[bool, bool, list[str]]:
    low = bs.lower()
    pkpass = "vnd.apple.pkpass" in low or ".pkpass" in low
    pdf = '"application" "pdf"' in low or ".pdf" in low
    names = re.findall(r'"(?:name|filename)" "([^"]+)"', bs, re.I)
    return pdf, pkpass, names


def fetch_bodystructures(conn: c.Conn, folder: str, count: int) -> dict[int, str]:
    out: dict[int, str] = {}
    for start in range(1, count + 1, 1000):
        end = min(start + 999, count)
        typ, data = conn.imap.fetch(f"{start}:{end}", "(UID BODYSTRUCTURE)")
        # Re-join literals (non-ASCII filenames) into one stream, then split per message.
        buf = b""
        for item in data:
            if isinstance(item, tuple):
                buf += re.sub(rb"\{\d+\}$", b"", item[0]) + b'"' + item[1].replace(b'"', b"") + b'"'
            elif item:
                buf += item + b"\n"
        for m in re.finditer(rb"UID (\d+) BODYSTRUCTURE (.*?)(?=\n\d+ \(|\Z)", buf, re.S):
            out[int(m.group(1))] = m.group(2).decode(errors="replace")
        c.log(f"  {folder}: bodystructure {end}/{count}")
    return out


def main() -> int:
    conn = c.Conn()
    conn.connect()
    results = []
    for folder in FOLDERS:
        typ, data = conn.imap.select(c.quote(folder), readonly=True)
        if typ != "OK":
            continue
        count = int(data[0])
        bss = fetch_bodystructures(conn, folder, count)
        cand = {uid: bs for uid, bs in bss.items() if any(has_attachment(bs)[:2])}
        c.log(f"{folder}: {len(cand)} of {count} mails have a PDF or pkpass")
        uids = sorted(cand)
        for i in range(0, len(uids), 500):
            chunk = ",".join(map(str, uids[i : i + 500]))
            typ, data = conn.imap.uid("FETCH", chunk, c.FETCH_ITEMS)
            for m in c.parse_fetch(data):
                pdf, pkpass, names = has_attachment(cand.get(m["uid"], ""))
                sender = m["from_addr"]
                realsender = re.sub(r"_at_(.+?)_[a-z0-9]{8,16}_[a-z0-9]{8}@(icloud\.com|privaterelay\.appleid\.com)$",
                                    lambda x: "@" + x.group(1).replace("_", "."), sender)
                text = f"{realsender} {m['from_name']} {m['subject']} {' '.join(names)}"
                cat = next((name for name, rx in SENDER_CATEGORY if re.search(rx, realsender, re.I)), None) \
                    or next((name for name, rx in CATEGORIES if re.search(rx, text, re.I)), None)
                ticketish = re.search(TICKETISH, f"{m['subject']} {' '.join(names)}", re.I)
                only_legal = names and all(re.search(EXCLUDE, n, re.I) for n in names) and not pkpass
                ticket_name = re.search(r"ticket|boarding|bordkarte|fahrkarte|eintritt|pkpass", " ".join(names), re.I) \
                    and not re.search(r"ticket de caisse|retoure", f"{m['subject']} {' '.join(names)}", re.I)
                if only_legal or not (pkpass or (cat and ticketish) or (ticketish and ticket_name)):
                    continue
                results.append({
                    "folder": folder, "uid": m["uid"], "date": m["date"].isoformat() if m["date"] else "",
                    "from": realsender, "subject": m["subject"], "attachments": names,
                    "pkpass": pkpass, "category": cat or "other",
                })
        # Vendor order confirmations without PDF (tickets in app or behind a link).
        found = {r["uid"] for r in results if r["folder"] == folder}
        for start in range(1, count + 1, 2000):
            typ, data = conn.imap.fetch(f"{start}:{min(start + 1999, count)}", c.FETCH_ITEMS)
            for m in c.parse_fetch(data):
                if m["uid"] in found:
                    continue
                realsender = re.sub(r"_at_(.+?)_[a-z0-9]{8,16}_[a-z0-9]{8}@(icloud\.com|privaterelay\.appleid\.com)$",
                                    lambda x: "@" + x.group(1).replace("_", "."), m["from_addr"])
                subj = m["subject"]
                if re.search(VENDORS, realsender, re.I) and re.search(ORDER_SUBJECT, subj, re.I) and not re.search(MARKETING, subj, re.I):
                    results.append({
                        "folder": folder, "uid": m["uid"], "date": m["date"].isoformat() if m["date"] else "",
                        "from": realsender, "subject": subj, "attachments": [], "pkpass": False,
                        "category": "concert/event" if not re.search(r"kino|yorck|cinetixx", realsender) else "cinema/culture",
                        "no_attachment": True,
                    })
    conn.imap.logout()

    results.sort(key=lambda r: r["date"], reverse=True)
    out_dir = c.OUTPUT_DIR
    os.makedirs(out_dir, exist_ok=True)
    json.dump(results, open(os.path.join(out_dir, "tickets.json"), "w"), indent=1, ensure_ascii=False)
    cats = Counter(r["category"] for r in results)
    senders = Counter(r["from"] for r in results)
    years = Counter(r["date"][:4] for r in results)
    L = [f"# Ticket mails: {len(results)}", "", "## By category", ""] + [f"- {k}: {v}" for k, v in cats.most_common()]
    L += ["", f"Without attachment (ticket in app/link): {sum(1 for r in results if r.get('no_attachment'))}"]
    L += ["", "## By year", ""] + [f"- {y}: {years[y]}" for y in sorted(years, reverse=True)]
    L += ["", "## Top senders", ""] + [f"- {s}: {n}" for s, n in senders.most_common(40)]
    L += ["", "## Latest 60", "", "| Date | Category | From | Subject | Attachments |", "|---|---|---|---|---|"]
    for r in results[:60]:
        L.append(f"| {r['date'][:10]} | {r['category']} | {r['from'][:35]} | {r['subject'][:55]} | {', '.join(r['attachments'])[:60]} |")
    report = "\n".join(L) + "\n"
    open(os.path.join(out_dir, "tickets.md"), "w").write(report)
    print("\n===== REPORT BEGIN =====\n" + report + "===== REPORT END =====", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
