#!/usr/bin/env python3
"""Allowlisted Wallos client for Bjørn's subscriptions skill. Stdlib only.

Env: WALLOS_URL (Traefik in-cluster, default http://traefik.traefik.svc), WALLOS_HOST (Host header, subs.joluc.de),
     WALLOS_API_KEY (Jonathan's key; sent only in POST bodies, never in URLs, so it stays out of access logs).

  list [--search TEXT] [--inactive | --all]     subscriptions, active ones by default
  show <id>                                     one subscription
  options                                       categories, currencies, payment methods, household members
  cost [--month M --year Y]                     monthly cost (default: this month)
  add --name N --price P --cycle C --next YYYY-MM-DD [--every N] [--currency EUR] [--category NAME]
      [--payment NAME] [--payer NAME] [--start YYYY-MM-DD] [--url URL] [--notes TEXT] [--no-auto-renew]
      [--notify-days N]
  edit <id> [any add option] [--inactive | --active] [--cancel YYYY-MM-DD]

C is daily, weekly, monthly, yearly or once; --every 3 with monthly means every 3 months.
Names (category, payment, payer, currency code) are matched case-insensitively.
Deliberately missing: deleting, admin, users, API keys, import/export (also blocked at the ingress).
Output is JSON on stdout; errors are JSON with "error" and exit code 1.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date

URL = os.environ.get("WALLOS_URL", "http://traefik.traefik.svc").rstrip("/")
HOST = os.environ.get("WALLOS_HOST", "subs.joluc.de")
KEY = os.environ.get("WALLOS_API_KEY", "")
CYCLES = {"daily": 1, "weekly": 2, "monthly": 3, "yearly": 4, "once": 5}
CYCLE_NAMES = {v: k for k, v in CYCLES.items()}
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class Fail(Exception):
    pass


def api(path: str, fields: dict | None = None) -> dict:
    if not KEY:
        raise Fail("WALLOS_API_KEY is not set")
    body = [("api_key", KEY)]
    for k, v in (fields or {}).items():
        if v is not None:
            body.append((k, str(v)))
    req = urllib.request.Request(f"{URL}/api/{path}.php", data=urllib.parse.urlencode(body).encode(), method="POST")
    req.add_header("Host", HOST)
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise Fail(f"wallos {path}: HTTP {e.code}")
    except urllib.error.URLError as e:
        raise Fail(f"wallos {path}: {e.reason}")
    try:
        data = json.loads(raw)
    except ValueError:
        raise Fail(f"wallos {path}: not JSON: {raw[:200].decode(errors='replace')}")
    if not data.get("success", False):
        raise Fail(f"wallos {path}: {data.get('title', '')} {data.get('message', '')}".strip())
    return data


def options() -> dict:
    cur = api("currencies/get_currencies")
    return {
        "categories": {c["name"]: c["id"] for c in api("categories/get_categories")["categories"]},
        "currencies": {c["code"]: c["id"] for c in cur["currencies"]},
        "main_currency": next((c["code"] for c in cur["currencies"] if c["id"] == cur.get("main_currency")), None),
        "payment_methods": {p["name"]: p["id"] for p in api("payment_methods/get_payment_methods")["payment_methods"]
                            if p.get("enabled", 1)},
        "household": {h["name"]: h["id"] for h in api("household/get_household")["household"]},
    }


def pick(table: dict, name: str, what: str) -> int:
    for k, v in table.items():
        if k.lower() == name.lower():
            return v
    hits = [(k, v) for k, v in table.items() if name.lower() in k.lower()]
    if len(hits) == 1:
        return hits[0][1]
    raise Fail(f"unknown {what} '{name}', choose one of: {', '.join(sorted(table))}")


def slim(s: dict, opts: dict | None = None) -> dict:
    out = {k: s.get(k) for k in ("id", "name", "price", "next_payment", "start_date", "url", "notes",
                                 "cancellation_date") if s.get(k) not in (None, "")}
    out["every"] = f"{s.get('frequency', 1)} {CYCLE_NAMES.get(s.get('cycle'), s.get('cycle'))}"
    out["active"] = not s.get("inactive")
    out["auto_renew"] = bool(s.get("auto_renew", 1))
    if opts:
        rev = lambda t, i: next((k for k, v in opts[t].items() if v == i), i)
        out["currency"] = rev("currencies", s.get("currency_id"))
        out["category"] = rev("categories", s.get("category_id"))
        out["payment"] = rev("payment_methods", s.get("payment_method_id"))
        out["payer"] = rev("household", s.get("payer_user_id"))
    return out


def fields_from(a, opts: dict, adding: bool) -> dict:
    f: dict = {}
    for d in (a.next, a.start, a.cancel):
        if d and not DATE.match(d):
            raise Fail(f"dates must be YYYY-MM-DD, got '{d}'")
    if a.name is not None:
        f["name"] = a.name
    if a.price is not None:
        if a.price < 0:
            raise Fail("price must not be negative")
        f["price"] = a.price
    if a.cycle:
        f["cycle"] = CYCLES[a.cycle]
        f["frequency"] = a.every or 1
    elif a.every:
        f["frequency"] = a.every
    if a.next:
        f["next_payment"] = a.next
    if a.start:
        f["start_date"] = a.start
    if a.currency:
        f["currency_id"] = pick(opts["currencies"], a.currency, "currency")
    elif adding and opts.get("main_currency"):
        f["currency_id"] = opts["currencies"][opts["main_currency"]]
    if a.category:
        f["category_id"] = pick(opts["categories"], a.category, "category")
    if a.payment:
        f["payment_method_id"] = pick(opts["payment_methods"], a.payment, "payment method")
    if a.payer:
        f["payer_user_id"] = pick(opts["household"], a.payer, "household member")
    if a.url is not None:
        f["url"] = a.url
    if a.notes is not None:
        f["notes"] = a.notes
    if a.no_auto_renew:
        f["auto_renew"] = 0
    if a.notify_days is not None:
        f["notify"] = 1
        f["notify_days_before"] = a.notify_days
    return f


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list")
    ls.add_argument("--search")
    g = ls.add_mutually_exclusive_group()
    g.add_argument("--inactive", action="store_true")
    g.add_argument("--all", action="store_true")
    sub.add_parser("show").add_argument("id", type=int)
    sub.add_parser("options")
    c = sub.add_parser("cost")
    c.add_argument("--month", type=int)
    c.add_argument("--year", type=int)

    def sub_opts(sp, adding: bool):
        sp.add_argument("--name", required=adding)
        sp.add_argument("--price", type=float, required=adding)
        sp.add_argument("--cycle", choices=CYCLES, required=adding)
        sp.add_argument("--every", type=int)
        sp.add_argument("--next", required=adding)
        sp.add_argument("--start")
        sp.add_argument("--currency")
        sp.add_argument("--category")
        sp.add_argument("--payment")
        sp.add_argument("--payer")
        sp.add_argument("--url")
        sp.add_argument("--notes")
        sp.add_argument("--no-auto-renew", action="store_true")
        sp.add_argument("--notify-days", type=int)
        sp.add_argument("--cancel")

    sub_opts(sub.add_parser("add"), True)
    e = sub.add_parser("edit")
    e.add_argument("id", type=int)
    sub_opts(e, False)
    ge = e.add_mutually_exclusive_group()
    ge.add_argument("--inactive", action="store_true")
    ge.add_argument("--active", action="store_true")
    a = p.parse_args()

    if a.cmd == "options":
        out = options()
    elif a.cmd == "cost":
        today = date.today()
        r = api("subscriptions/get_monthly_cost", {"month": a.month or today.month, "year": a.year or today.year})
        out = {k: v for k, v in r.items() if k not in ("success", "notes")}
    elif a.cmd in ("list", "show"):
        opts = options()
        subs = api("subscriptions/get_subscriptions", {"sort": "next_payment"})["subscriptions"]
        if a.cmd == "show":
            hit = [s for s in subs if s.get("id") == a.id]
            if not hit:
                raise Fail(f"no subscription with id {a.id}")
            out = slim(hit[0], opts)
        else:
            if not a.all:
                subs = [s for s in subs if bool(s.get("inactive")) == a.inactive]
            if a.search:
                subs = [s for s in subs if a.search.lower() in (s.get("name") or "").lower()]
            out = [slim(s, opts) for s in subs]
    else:
        opts = options()
        f = fields_from(a, opts, a.cmd == "add")
        if a.cancel:
            f["cancellation_date"] = a.cancel
        if a.cmd == "add":
            r = api("subscriptions/set_subscriptions", {"action": "add", **f})
            out = {"added": r.get("subscriptionId"), "name": a.name}
        else:
            if getattr(a, "inactive", False):
                f["inactive"] = 1
            if getattr(a, "active", False):
                f["inactive"] = 0
            if not f:
                raise Fail("nothing to change")
            api("subscriptions/set_subscriptions", {"action": "edit", "id": a.id, **f})
            out = {"edited": a.id, "changed": sorted(f)}
    json.dump(out, sys.stdout, ensure_ascii=False, indent=1, default=str)
    print()


if __name__ == "__main__":
    try:
        main()
    except Fail as err:
        json.dump({"error": str(err)}, sys.stdout)
        print()
        sys.exit(1)
