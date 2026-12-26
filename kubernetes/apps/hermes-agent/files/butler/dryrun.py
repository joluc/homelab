#!/usr/bin/env python3
"""Dry run of the mail butler rules. Read-only: computes where every mail would go.

For each message: target folder (move/keep) or delete reason, based on the final
folder structure and retention rules in docs/plans/hermes-mail-butler.md.

Outputs (OUTPUT_DIR):
  dryrun.md     summary: counts and sizes per target, delete reasons, top senders and examples
  plan.jsonl    one line per message: folder, uid, target, action, reason (input for execution)
  folders.txt   LIST with SPECIAL-USE flags (which leftover folders are safe to delete)

Same env vars as census.py.
"""

from __future__ import annotations

import json
import os
import random
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from email.parser import BytesHeaderParser
from email.utils import getaddresses

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import census as c  # noqa: E402
import tickets as t  # noqa: E402

NOW = datetime.now(timezone.utc)
# Personal rule data lives outside the public repo: personal.json next to this file
# (or BUTLER_PERSONAL). In the cluster it is rendered from homelab-secrets.
PERSONAL = {}
for _p in (os.environ.get("BUTLER_PERSONAL", ""), os.path.join(os.path.dirname(os.path.abspath(__file__)), "personal.json")):
    if _p and os.path.exists(_p):
        PERSONAL = json.load(open(_p))
        break
NEVER = r"(?!x)x"  # matches nothing


def _alt(key: str) -> str:
    items = PERSONAL.get(key) or []
    return "|".join(items) if items else NEVER


SELF = {a.lower() for a in PERSONAL.get("self_addresses", [])}
# Explicit sender -> folder rules from personal.json: [[folder, sender_regex, subject_regex or ""], ...]
# First match wins; they override every other rule and are exempt from retention.
SENDER_RULES = [(f, re.compile(sr, re.I), re.compile(su, re.I) if su else None) for f, sr, su in PERSONAL.get("sender_rules", [])]
# Rules Bjørn saved on Jonathan's request (USER_RULES file, written by the sorter): exact sender or domain -> folder.
USER_RULES_FILE = os.environ.get("USER_RULES", "/data/butler/rules/user_rules.json")
try:
    for _r in json.load(open(USER_RULES_FILE)):
        _s = re.escape(_r["sender"].lower())
        SENDER_RULES.insert(0, (_r["folder"], re.compile(("^" + _s + "$") if "@" in _r["sender"] else ("(^|[@.])" + _s + "$"), re.I), None))
except (OSError, ValueError, KeyError):
    pass
SCAN_FOLDERS = ["INBOX", "Archive"] + PERSONAL.get("extra_scan_folders", [])


def ago(days: int) -> datetime:
    return NOW - timedelta(days=days)


def real_sender(addr: str) -> str:
    return re.sub(r"_at_(.+?)_[a-z0-9]{8,16}_[a-z0-9]{8}@(icloud\.com|privaterelay\.appleid\.com)$",
                  lambda x: "@" + x.group(1).replace("_", "."), addr or "")


# ------------------------------------------------------------------ rules
# Patterns match against the real (Hide-My-Email decoded) sender address and the subject.

SHIPPING = (r"shipment-tracking@amazon|versandbestaetigung@amazon|order-update@amazon|@(\S+\.)?(dhl|dpd|ups|postnl)\.|hermesworld|myhermes|hermes-europe|gls-group|deutschepost|parcel|sendungsverfolgung",
            r"versendet|in zustellung|zugestellt|unterwegs|wird heute|delivered|shipped|out for delivery|ihr paket|your package|sendung|paket ist|abholbereit|zustellung|track(ing)?\b|lieferung (ist|kommt|erfolgt)|retourenlabel|rücksendung eingegangen")
FINANCE = (r"paypal|traderepublic|n26|dkb|ing\.de|comdirect|sparkasse|volksbank|commerzbank|deutsche-bank|consorsbank|klarna|finanzamt|elster|steuer|allianz|huk|ergo|axa|generali|debeka|techniker|tk\.de|aok|barmer|krankenkasse|versicherung|adac|volders|vattenfall|stromio|eon|ewe|swm|telekom|vodafone|o2online|congstar|1und1|rundfunk|beitragsservice|scalable|vanguard|buchhaltung|billing|invoice|rechnung@|receipts?@",
           r"rechnung|invoice|beleg|receipt|quittung|zahlung|payment|abrechnung|kontoauszug|lastschrift|gutschrift|beitrag|vertrag|police|steuer|mahnung|kündigung|tarif|your bill|ihre bestellung bei paypal|geld (gesendet|erhalten)|sie haben .* (gesendet|erhalten)")
ORDERS = (r"bestellbestaetigung@amazon|auto-confirm@amazon|amazon|ebay|zalando|otto\.de|thalia|rebuy|ikea|mediamarkt|saturn|conrad|alternate|cyberport|notebooksbilliger|galaxus|decathlon|apple\.com|etsy|aliexpress|shop|store",
          r"bestellung|bestellt|order (confirm|#|no|number)|your order|ihre bestellung|deine bestellung|bestellbestätigung|kaufbestätigung|auftragsbestätigung|gekauft|purchase|höchstbietender|zuschlag")
TRAVEL = (r"airbnb|booking\.com|hotels?\.|expedia|hostelworld|homeexchange|outsite|habyt|trivago|hrs\.|bahn\.de|deutschebahn|flixbus|easyjet|eurowings|lufthansa|norwegian|ryanair|sas|finnair|emmy-sharing|share-now|car2go|drive-now|sixt|miles|bolt\.eu|lime|li\.me|voi|tier|moia|donkeyrepublic|we-share|blablacar|uber|freenow|nextbike|bvg|rejsekort|getyourguide",
          r".")
ACCOUNTS_ALERT = r"security|sicherheit|passwor|password|anmeld(ung|en) (bei|auf)|new (sign|login|device)|neue anmeldung|login|log in|verif|bestätigungscode|code|2fa|two-factor|passkey|account data access|zugriff|ungewöhnliche"
ACCOUNTS_SIGNUP = r"willkommen|welcome|registrier|registration|account (created|erstellt)|bestätige (deine|ihre) (e-mail|anmeldung)|confirm your (email|subscription|account)|aktivier|activation|zugangsdaten"
HOSTING = r"my-ssl|antagus|namecheap|netcup|tld-global|softaculous|web-hosting|cpanel|synology|grafana|cloudflare|hetzner|letsencrypt|github|gitlab|docker|noip|plesk|digitalocean|aws|amazonaws|google\.com.*cloud|cloudplatform|ovh|strato|ionos|1blu|mailer-daemon" + ("|" + _alt("extra_hosting") if PERSONAL.get("extra_hosting") else "")
EDITORIAL = r"zeit\.de|substack|medium\.com|nytimes|taz\.de|spiegel|sueddeutsche|faz\.net|guardian|heise|golem|t3n|hackernoon|monocle"
NOTIFY = r"linkedin|xing|facebookmail|instagram|pinterest|nebenan|meetup|komoot|strava|duolingo|netflix|spotify|audible|twitter|x\.com|reddit|discord|slack|splitwise|doctolib|treatwell|wg-gesucht|immobilienscout|kleinanzeigen|songkick|bandsintown|idealo|google\.com|youtube|gitter|notifications?@|noreply@github|apple\.com|icloud|tiktok|telegram|whatsapp|signal|zoom|calendly|doodle|dropbox|evernote|notion|trello|asana|todoist|ifttt|babbel|7mind|balanceapp|meditopia|thefabulous|beat81|urbansportsclub|kinoheld|cinetixx|bahncard|payback|deutschlandcard|miles-and-more"
FREEMAIL = r"@(gmail|googlemail|gmx|web\.de|icloud|me\.com|mac\.com|hotmail|outlook|live\.|posteo|yahoo|t-online|freenet|aol|mailbox\.org|protonmail|proton\.me|arcor|online\.de)"


def m(pat: str, s: str) -> bool:
    return bool(re.search(pat, s or "", re.I))


SENDER_COUNTS: Counter = Counter()
# Senders the user unsubscribed from / wants gone: always Quarantine (personal.json)
UNSUBSCRIBED = _alt("unsubscribed")
# Newsletters the user explicitly keeps: Newsletters folder, 6-month retention (personal.json)
KEEP_NEWSLETTERS = _alt("keep_newsletters")
GROUP_LIST = r"googlegroups|groups\.io|lists?\.|mailman|listserv|freelists|framalistes|@lists|riseup|nongnu" + ("|" + _alt("group_lists") if PERSONAL.get("group_lists") else "")
MARKETING_SENDER = r"^(news|newsletter|marketing|promo\w*|mailing|deals|offers?|angebote|aktionen|sale|shop|store|vip|club|insider)@|@(news|newsletter|mail|mails|email|e-?mail|emails|mkt|marketing|mailing|mailings|edm|em|e|m|t|go|engage|comms|communications|updates|info|service|crm|trx|cmp|campaign|send|sender|hs-send)\.|hubspot|hs-send|sendgrid|mailchimp|mcsv\.net|rsgsv|klaviyo|cmail\d|sendinblue|brevo|mailjet|list-manage|mandrill|mailgun|customer\.io|exacttarget|salesforce|emarsys|newsletter2go|cleverreach|rapidmail|getresponse|substack"
GENERIC = r"^(hola|bonjour|ciao|salut|hej|moin|servus|info|service|support|kundenservice|customer|we-care|hallo|hello|hi|hey|team|kontakt|contact|mail|billing|buchhaltung|news|newsletter|veranstaltungen|events?|workshop|tickets?|marketing|promo\w*|shop|store|members|learn|ship|early|vip|announce|termine|anmeldung|account\S*|auto-confirm|cs-reply|answers|benachrichtigung|postfach|listen|wow|ebon|bonjour|office|admin|webmaster|bookings?|reservations?|orders?|receipts?|rechnung\S*|invoice\S*|status|alerts?|updates?|notify|notifications?|community|welcome|editorial|redaktion|kampagne|aktion|sales|vertrieb|press|presse|jobs?|career|karriere|bewerbung|feedback|survey|umfrage|help|hilfe|care|crew|squad|club|friends|freunde|abo|abonnement|subscription|subscriptions|info-\S+|\S*no-?reply\S*|\S*nicht-?antworten\S*|keineantwortadresse|\S*donotreply\S*|\S*do-not-reply\S*|bounce\S*|mailer\S*|postmaster)@"
TRAVEL_KEEP = r"reserv|booking|buchung|bestätig|confirm|receipt|beleg|quittung|rechnung|invoice|ride|fahrt|trip|reise|journey|flug|flight|check-?in|aufenthalt|stay|gastgeber|host|guest|gast|nachricht|message|\bre:|\baw:|kostenübersicht|ebilling|abgeschlossen|completed|itinerary|stornier|cancel|review|bewertung|anfrage|inquiry|request|anreise|arrival|ankunft|abfahrt|departure|verspät|delay|gleis|platform|upgrade|zahlung|payment"
AMAZON_PROMO = r"promotion|marketing|deals|angebote|newsletter|wishlist|empfehlung|recommend"


def classify(msg: dict, bs: str, known: set[str], folder: str) -> tuple[str, str, str]:
    """Return (action, target, reason). action: keep|move|delete."""
    sender = real_sender(msg["from_addr"])
    subj = msg["subject"]
    date = msg["date"] or NOW
    has_list = bool(msg["list_id"] or msg["unsub"])
    generic = m(GENERIC, sender) or not sender
    pdf, pkpass, names = t.has_attachment(bs)
    att = " ".join(names)


    # 0a. Explicit sender rules (personal.json)
    for folder_, srx, surx in SENDER_RULES:
        if srx.search(sender) and (surx is None or surx.search(subj)):
            return "move", folder_, "sender rule"

    # 0. Tagged by netcup's spam filter (delivered to INBOX with ***SPAM*** in the subject)
    if re.match(r"\s*\*{3}\s*spam\s*\*{3}", subj, re.I):
        return "move", "Spam", "spam: tagged by server filter"

    # 1. Tickets
    text = f"{sender} {msg['from_name']} {subj} {att}"
    cat = next((n for n, rx in t.SENDER_CATEGORY if m(rx, sender)), None) or next((n for n, rx in t.CATEGORIES if m(rx, text)), None)
    ticketish = m(t.TICKETISH, f"{subj} {att}")
    ticket_name = m(r"ticket|boarding|bordkarte|fahrkarte|eintritt|pkpass", att) and not m(r"ticket de caisse|retoure", f"{subj} {att}")
    only_legal = names and all(m(t.EXCLUDE, n) for n in names) and not pkpass
    is_ticket = (pdf or pkpass) and not only_legal and (pkpass or (cat and ticketish) or (ticketish and ticket_name))
    is_ticket |= m(t.VENDORS, sender) and m(t.ORDER_SUBJECT, subj) and not m(t.MARKETING, subj)
    if is_ticket:
        return "move", "Tickets" if date > ago(45) else "Tickets/Past", "ticket"

    # 2. Personal: real people (not generic company addresses)
    if sender in SELF:
        return "move", "Personal", "personal: own address"
    if not generic and not has_list and not msg["bulk"] and (sender in known or m(FREEMAIL, sender)):
        return "move", "Personal", "personal: person"

    # 3. Shipping updates -> notifications (backlog: delete)
    if (m(SHIPPING[0], sender) and m(SHIPPING[1], subj)) or m(r"@(\S+\.)?(dhl|dpd|ups|gls-group|gls-pakete|postnl|hermesworld|myhermes)\.", sender) \
            or m(r"arriving|has shipped|wurde versandt|versandbestätigung|dispatched|ist unterwegs|out for delivery|zugestellt|in zustellung", subj) and m(r"amazon|ikea|zalando|otto|ebay|shop|store", sender):
        return "delete", "", "notification: shipping update"

    # 4. Finance (10 years)
    finance_sender = m(r"paypal|bank|versicherung|finanzamt|elster|steuer|traderepublic|tk\.de|techniker|aok|barmer|krankenkasse|allianz|huk|debeka|beitragsservice", sender)
    if ((m(FINANCE[0], sender) and (m(FINANCE[1], subj) or finance_sender))
            or (m(r"rechnung|invoice|kontoauszug|steuerbescheid|beitragsrechnung|lohnsteuer|gehaltsabrechnung|ebilling|your receipt|ihre quittung|abschlag|lastschrift|zahlungseingang|mahnung", subj) and not has_list)) \
            and not (has_list and m(r"news|newsletter|marketing|promo|angebot|rabatt|deal|sale|gewinn|% off|gutschein", sender + " " + subj)):
        if date < ago(3650):
            return "delete", "", "retention: finance older than 10 years"
        return "move", "Finance", "finance"

    # 5. Amazon/eBay specifics
    if m(r"amazon\.", sender):
        if m(AMAZON_PROMO, sender) or has_list:
            return "delete", "", "marketing"
        if m(r"account-update|sicherheit|security|sign-in|anmeld|passwor", sender + " " + subj):
            return ("delete", "", "retention: security alert older than 1 year") if date < ago(365) else ("move", "Accounts & Security", "account alert")
        return ("delete", "", "retention: order older than 3 years") if date < ago(3 * 365) else ("move", "Orders", "order")

    # 6. Orders (3 years)
    if m(ORDERS[1], subj) and (m(ORDERS[0], sender) or not has_list) and not m(r"angebot|rabatt|deal|sale|gutschein|% off", subj):
        if date < ago(3 * 365):
            return "delete", "", "retention: order older than 3 years"
        return "move", "Orders", "order"

    # 7. Account security alerts (any sender, not lists)
    if m(ACCOUNTS_ALERT + r"|aktualisiert|updated|geändert|changed|freigeschaltet|gesperrt|locked", subj) and not has_list:
        if date < ago(365):
            return "delete", "", "retention: security alert older than 1 year"
        return "move", "Accounts & Security", "account alert"

    # 7b. Unsubscribed senders (after finance/orders/tickets/security, so invoices are kept)
    if m(UNSUBSCRIBED, sender):
        return "delete", "", "unsubscribed sender"

    # 8. Domains & hosting (invoices caught above; notices 1 year)
    if m(HOSTING, sender):
        if date < ago(365):
            return "delete", "", "retention: hosting notice older than 1 year"
        return "move", "Domains & Hosting", "hosting"

    # 9. Travel & mobility: bookings, receipts, rides, host messages; marketing dropped
    if m(TRAVEL[0], sender):
        if m(TRAVEL_KEEP, subj) and not m(r"angebot|rabatt|deal|sale|gutschein|% off|ab \d+ ?€|from €|inspiration|newsletter|punkte|cashpoints|bewerbung", subj):
            return "move", "Travel & Mobility", "travel/mobility"
        return "delete", "", "marketing" if has_list else "notification: travel/app"

    # 10. Newsletters (editorial + explicitly kept: 6 months)
    if m(EDITORIAL, sender) or m(KEEP_NEWSLETTERS, sender):
        if date < ago(183):
            return "delete", "", "retention: newsletter older than 6 months"
        return "move", "Newsletters", "newsletter"

    # 11. Notifications: delete
    if m(NOTIFY, sender):
        return "delete", "", "notification: social/app"

    # 12. Sign-ups for services (non-list mail only)
    if m(ACCOUNTS_SIGNUP, subj) and not has_list and not m(r"newsletter|angebot|rabatt|sale|verteiler", subj):
        return "move", "Accounts & Security", "account sign-up"

    if has_list and (not generic or m(GROUP_LIST, msg["list_id"])) and not m(MARKETING_SENDER, sender) and (
            m(FREEMAIL, sender) or m(GROUP_LIST, msg["list_id"] + " " + sender) or m(r"^\s*(re|aw|fw|fwd|wg)?\s*:?\s*\[[^\]]{2,30}\]", subj)):
        return "move", "Personal", "personal: group mailing list"
    if has_list or msg["bulk"] or m(MARKETING_SENDER, sender):
        return "delete", "", "marketing"

    # 13. Remaining non-bulk mail: people send few mails or reply; high-volume senders are companies
    if not generic and (SENDER_COUNTS[sender] <= 20 or m(r"^(re|aw|fw|fwd|wg|sv|antw)\s*:", subj)):
        return "move", "Personal", "personal: unknown person"
    if date > ago(365):
        return "keep", "INBOX", "review: recent company mail, model decides"
    return "delete", "", "notification: automated, older than 1 year"


# ------------------------------------------------------------------ helpers


def special_use(conn: c.Conn) -> str:
    try:
        typ, data = conn.imap._simple_command("LIST", '""', '"*"', "RETURN", "(SPECIAL-USE)")
        typ, data = conn.imap._untagged_response(typ, data, "LIST")
        return "\n".join(d.decode(errors="replace") if isinstance(d, bytes) else str(d) for d in data if d)
    except Exception as e:
        return f"error: {e}"


def known_correspondents(conn: c.Conn) -> set[str]:
    known: set[str] = set()
    for folder in [x for x in os.environ.get("SENT_FOLDERS", "Sent,Drafts").split(",") if x]:
        typ, data = conn.imap.select(c.quote(folder), readonly=True)
        if typ != "OK" or int(data[0]) == 0:
            continue
        typ, data = conn.imap.fetch("1:*", "(BODY.PEEK[HEADER.FIELDS (TO CC)])")
        for item in data:
            if isinstance(item, tuple):
                h = BytesHeaderParser().parsebytes(item[1])
                for _, a in getaddresses([str(h.get("To", "")), str(h.get("Cc", ""))]):
                    if a and "@" in a:
                        known.add(a.lower())
    return known - SELF


def main() -> int:
    conn = c.Conn()
    conn.connect()
    out = c.OUTPUT_DIR
    os.makedirs(out, exist_ok=True)

    open(os.path.join(out, "folders.txt"), "w").write(special_use(conn))
    known = known_correspondents(conn)
    c.log(f"{len(known)} known correspondents from Sent/Drafts")

    plan = open(os.path.join(out, "plan.jsonl"), "w")
    by_target: dict[str, list] = defaultdict(lambda: [0, 0])
    by_reason: dict[str, list] = defaultdict(lambda: [0, 0])
    senders: dict[str, Counter] = defaultdict(Counter)
    examples: dict[str, list] = defaultdict(list)
    total = [0, 0]
    loaded: list[dict] = []

    for folder in SCAN_FOLDERS:
        typ, data = conn.imap.select(c.quote(folder), readonly=True)
        if typ != "OK":
            continue
        count = int(data[0])
        if not count:
            continue
        c.log(f"{folder}: {count} messages")
        bss = t.fetch_bodystructures(conn, folder, count)
        for start in range(1, count + 1, 2000):
            typ, data = conn.imap.fetch(f"{start}:{min(start + 1999, count)}", c.FETCH_ITEMS)
            for msg in c.parse_fetch(data):
                msg["_bs"] = bss.get(msg["uid"], "")
                msg["_folder"] = folder
                loaded.append(msg)
                SENDER_COUNTS[real_sender(msg["from_addr"])] += 1
            c.log(f"  loaded {min(start + 1999, count)}/{count}")
    conn.imap.logout()

    for msg in loaded:
        folder = msg["_folder"]
        action, target, reason = classify(msg, msg["_bs"], known, folder)
        key = target if action != "delete" else "DELETE"
        by_target[key][0] += 1
        by_target[key][1] += msg["size"]
        by_reason[reason][0] += 1
        by_reason[reason][1] += msg["size"]
        total[0] += 1
        total[1] += msg["size"]
        s = real_sender(msg["from_addr"])
        senders[reason][s] += 1
        if len(examples[reason]) < 400:
            examples[reason].append(f"{(msg['date'] or NOW).date()} | {s[:40]} | {msg['subject'][:70]}")
        plan.write(json.dumps({"folder": folder, "uid": msg["uid"], "action": action, "target": target,
                               "reason": reason, "from": s, "subject": msg["subject"][:120],
                               "date": msg["date"].isoformat() if msg["date"] else "", "size": msg["size"]},
                              ensure_ascii=False) + "\n")
    plan.close()

    L = [f"# Dry run: {total[0]:,} mails, {c.human(total[1])}", "", f"Generated {NOW.isoformat(timespec='seconds')}. Nothing was changed.", ""]
    L += ["## Result per target", "", "| Target | Mails | Size |", "|---|---:|---:|"]
    for k, (n, sz) in sorted(by_target.items(), key=lambda x: (x[0] == "DELETE", x[0])):
        L.append(f"| {k} | {n:,} | {c.human(sz)} |")
    kept = total[0] - by_target["DELETE"][0]
    L += ["", f"After cleanup: **{kept:,} mails, {c.human(total[1] - by_target['DELETE'][1])}** (from {total[0]:,}, {c.human(total[1])}).", ""]
    L += ["## By rule", "", "| Rule | Mails | Size | Top senders |", "|---|---:|---:|---|"]
    for r, (n, sz) in sorted(by_reason.items(), key=lambda x: -x[1][0]):
        top = ", ".join(f"{s} ({k})" for s, k in senders[r].most_common(5))
        L.append(f"| {r} | {n:,} | {c.human(sz)} | {top} |")
    random.seed(1)
    L += ["", "## Random examples per rule", ""]
    for r in sorted(examples, key=lambda r: -by_reason[r][0]):
        L += [f"### {r}", "", "```"] + random.sample(examples[r], min(12, len(examples[r]))) + ["```", ""]
    report = "\n".join(L) + "\n"
    open(os.path.join(out, "dryrun.md"), "w").write(report)
    print("\n===== REPORT BEGIN =====\n" + report + "===== REPORT END =====", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
