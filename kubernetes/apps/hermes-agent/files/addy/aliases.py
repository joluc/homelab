#!/usr/bin/env python3
"""Allowlisted addy.io client for Bjørn's email-aliases skill. Stdlib only.

Env: ADDY_URL (in-cluster, via the oauth2-proxy-addy /api route), ADDY_API_TOKEN, ADDY_DOMAIN (alias domain),
     ALIAS_LOG (butler's inbound alias log, default /opt/data/butler/aliases/inbound.jsonl).

  search <text> [--inactive | --all]       aliases whose address or service matches
  show <alias>                             one alias with counters
  create <service> [--format F]            new alias, description = service (e.g. netflix.com);
                                           without --format addy's default format (Settings) applies
  describe <alias> <service>               change the service an alias belongs to
  activate <alias>
  deactivate <alias> --confirm <alias>     only after Jonathan confirmed; --confirm must repeat the address
  stats [--top N]                          account totals and the busiest aliases
  leaks [--days N]                         senders that do not match an alias' service, from the butler log

Deliberately missing: deleting aliases, recipients, domains, usernames, catch-all, rules, API tokens.
Output is JSON on stdout; errors are JSON with "error" and exit code 1.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone

URL = os.environ.get("ADDY_URL", "http://oauth2-proxy-addy.oauth2-proxy-addy.svc:80").rstrip("/")
TOKEN = os.environ.get("ADDY_API_TOKEN", "")
DOMAIN = os.environ.get("ADDY_DOMAIN", "")
ALIAS_LOG = os.environ.get("ALIAS_LOG", "/opt/data/butler/aliases/inbound.jsonl")
FORMATS = ("random_characters", "random_words", "random_noun", "uuid")
FIELDS = ("id", "email", "description", "active", "emails_forwarded", "emails_blocked", "emails_replied",
          "emails_sent", "last_forwarded", "last_blocked", "created_at")


class Fail(Exception):
    pass


def api(method: str, path: str, params: dict | None = None, body: dict | None = None):
    if not TOKEN:
        raise Fail("ADDY_API_TOKEN is not set")
    url = f"{URL}/api/v1/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None)
    req.add_header("Authorization", f"Bearer {TOKEN}")
    req.add_header("Accept", "application/json")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-Requested-With", "XMLHttpRequest")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise Fail(f"addy {method} {path}: HTTP {e.code} {e.read()[:300].decode(errors='replace')}")
    except urllib.error.URLError as e:
        raise Fail(f"addy unreachable: {e.reason}")
    return json.loads(raw) if raw else {}


def slim(a: dict) -> dict:
    return {k: a.get(k) for k in FIELDS}


def all_aliases(active: str | None = None) -> list[dict]:
    out, page = [], 1
    while page <= 50:
        params = {"page[size]": 100, "page[number]": page}
        if active is not None:
            params["filter[active]"] = active
        data = api("GET", "aliases", params).get("data", [])
        out += data
        if len(data) < 100:
            break
        page += 1
    return out


def resolve(alias: str) -> dict:
    """Exact address match only: never act on a fuzzy hit."""
    alias = alias.strip().lower()
    if "@" not in alias:
        raise Fail(f"give the full alias address, not {alias!r}")
    for a in api("GET", "aliases", {"filter[search]": alias.split("@")[0], "page[size]": 100}).get("data", []):
        if a.get("email", "").lower() == alias:
            return a
    raise Fail(f"no alias {alias}")


def base_domain(host: str) -> str:
    parts = host.lower().strip(".").split(".")
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net", "gov", "ac"):  # co.uk, com.au, ...
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def matches_service(sender: str, service: str) -> bool:
    if not service:
        return True  # unknown service: nothing to compare against
    sdom = base_domain(sender.split("@")[-1])
    svc = service.lower()
    return sdom in svc or sdom.split(".")[0] in svc


def cmd_search(a) -> object:
    active = None if a.all else ("false" if a.inactive else "true")
    q = a.text.lower()
    hits = [x for x in all_aliases(active) if q in (x.get("email") or "").lower() or q in (x.get("description") or "").lower()]
    return [slim(x) for x in hits[:30]]


def cmd_create(a) -> object:
    if not DOMAIN:
        raise Fail("ADDY_DOMAIN is not set")
    body = {"domain": DOMAIN, "description": a.service}
    if a.format:
        if a.format not in FORMATS:
            raise Fail(f"format must be one of {FORMATS}")
        body["format"] = a.format
    return slim(api("POST", "aliases", body=body)["data"])


def cmd_describe(a) -> object:
    al = resolve(a.alias)
    return slim(api("PATCH", f"aliases/{al['id']}", body={"description": a.service})["data"])


def cmd_activate(a) -> object:
    al = resolve(a.alias)
    return slim(api("POST", "active-aliases", body={"id": al["id"]})["data"])


def cmd_deactivate(a) -> object:
    if (a.confirm or "").strip().lower() != a.alias.strip().lower():
        raise Fail("refused: --confirm must repeat the exact alias, and only after Jonathan confirmed")
    al = resolve(a.alias)
    api("DELETE", f"active-aliases/{al['id']}")
    return {"deactivated": al["email"], "service": al.get("description")}


def cmd_stats(a) -> object:
    acct = api("GET", "account-details").get("data", {})
    aliases = all_aliases()
    keys = ("total_emails_forwarded", "total_emails_blocked", "total_emails_replied", "total_emails_sent",
            "total_aliases", "total_active_aliases")
    top = lambda k: [slim(x) for x in sorted(aliases, key=lambda x: x.get(k) or 0, reverse=True)[:a.top] if x.get(k)]
    return {"totals": {k: acct.get(k) for k in keys},
            "inactive": sum(1 for x in aliases if not x.get("active")),
            "without_service": sum(1 for x in aliases if not x.get("description")),
            "top_forwarded": top("emails_forwarded"), "top_blocked": top("emails_blocked")}


def cmd_leaks(a) -> object:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=a.days)).isoformat()
    per = defaultdict(lambda: {"mails": 0, "spam": 0, "senders": defaultdict(int)})
    if os.path.exists(ALIAS_LOG):
        for ln in open(ALIAS_LOG):
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            if e.get("ts", "") < cutoff or not e.get("alias"):
                continue
            p = per[e["alias"].lower()]
            p["mails"] += 1
            p["spam"] += 1 if (e.get("addy_spam") or e.get("dest") in ("Spam", "Quarantine")) else 0
            p["senders"][e.get("from", "").lower()] += 1
    if not per:
        return {"days": a.days, "aliases": [], "note": "no alias mail in the butler log for this period"}
    known = {x["email"].lower(): x for x in all_aliases()}
    out = []
    for email, p in per.items():
        al = known.get(email, {})
        service = al.get("description") or ""
        foreign = {s: n for s, n in p["senders"].items() if not matches_service(s, service)}
        if foreign or p["spam"]:
            out.append({"alias": email, "service": service or None, "active": al.get("active"), "mails": p["mails"],
                        "spam": p["spam"], "foreign_senders": dict(sorted(foreign.items(), key=lambda kv: -kv[1])[:10])})
    out.sort(key=lambda x: (x["spam"] + sum(x["foreign_senders"].values())), reverse=True)
    return {"days": a.days, "aliases": out}


def main() -> int:
    ap = argparse.ArgumentParser(prog="aliases.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("search"); s.add_argument("text"); g = s.add_mutually_exclusive_group()
    g.add_argument("--inactive", action="store_true"); g.add_argument("--all", action="store_true")
    s = sub.add_parser("show"); s.add_argument("alias")
    s = sub.add_parser("create"); s.add_argument("service"); s.add_argument("--format")
    s = sub.add_parser("describe"); s.add_argument("alias"); s.add_argument("service")
    s = sub.add_parser("activate"); s.add_argument("alias")
    s = sub.add_parser("deactivate"); s.add_argument("alias"); s.add_argument("--confirm")
    s = sub.add_parser("stats"); s.add_argument("--top", type=int, default=10)
    s = sub.add_parser("leaks"); s.add_argument("--days", type=int, default=30)
    a = ap.parse_args()
    handlers = {"search": cmd_search, "show": lambda a: slim(resolve(a.alias)), "create": cmd_create,
                "describe": cmd_describe, "activate": cmd_activate, "deactivate": cmd_deactivate,
                "stats": cmd_stats, "leaks": cmd_leaks}
    try:
        print(json.dumps(handlers[a.cmd](a), ensure_ascii=False, indent=1))
        return 0
    except Fail as e:
        print(json.dumps({"error": str(e)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
