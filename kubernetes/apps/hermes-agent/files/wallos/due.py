#!/usr/bin/env python3
"""Monitor script for Bjørn's subscription reminders (hermes cron job "subscription-reminders").

Prints one stable line per thing that needs Jonathan's attention, no timestamps, so the cron
monitor only wakes the agent when an item enters or leaves the list:

  RENEWS  <date>  <name>  <price> <currency>  every <n> <cycle>  id=<id>
  NOTICE  <deadline>  <name>  renews <date>, notice <period>  id=<id>

RENEWS: active subscriptions billed yearly or once whose next payment is within RENEW_DAYS (default 7).
Monthly and shorter cycles are routine (rent, streaming) and would ping every month, so they are left out.
NOTICE: active auto-renewing ones whose notes state a notice period ("Kündigungsfrist 3 Monate",
"notice period 30 days", ...) and whose last day to cancel is within NOTICE_DAYS (default 21).
Prints nothing when nothing is due. Errors go to stdout as one ERROR line, so they surface too.
"""

from __future__ import annotations

import os
import re
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from subs import CYCLE_NAMES, Fail, api, options  # noqa: E402

RENEW_DAYS = int(os.environ.get("RENEW_DAYS", "7"))
NOTICE_DAYS = int(os.environ.get("NOTICE_DAYS", "21"))
RENEW_CYCLES = (4, 5)  # yearly, once
UNITS = {"tag": 1, "day": 1, "woche": 7, "week": 7, "monat": 30, "month": 30, "jahr": 365, "year": 365}
NOTICE = re.compile(
    r"(?:k(?:ü|ue)ndigungsfrist|notice(?:\s+period)?)\D{0,12}(\d+)\s*"
    r"(tag|day|woche|week|monat|month|jahr|year)", re.I)


def minus(d: date, n: int, unit: str) -> date:
    if unit in ("monat", "month"):
        m = d.month - n
        y = d.year + (m - 1) // 12
        m = (m - 1) % 12 + 1
        last = [31, 29 if y % 4 == 0 and (y % 100 or y % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
        return date(y, m, min(d.day, last[m - 1]))
    if unit in ("jahr", "year"):
        return minus(d, 12 * n, "month")
    return d - timedelta(days=n * UNITS[unit])


def main() -> None:
    today = date.today()
    opts = options()
    cur = {v: k for k, v in opts["currencies"].items()}
    lines = []
    for s in api("subscriptions/get_subscriptions", {"sort": "next_payment"})["subscriptions"]:
        if s.get("inactive") or not s.get("next_payment"):
            continue
        nxt = date.fromisoformat(s["next_payment"])
        name, sid = s.get("name", "?"), s.get("id")
        if s.get("cycle") in RENEW_CYCLES and today <= nxt <= today + timedelta(days=RENEW_DAYS):
            every = f"{s.get('frequency', 1)} {CYCLE_NAMES.get(s.get('cycle'), '?')}"
            lines.append(f"RENEWS  {nxt}  {name}  {s.get('price')} {cur.get(s.get('currency_id'), '')}  every {every}  id={sid}")
        m = NOTICE.search(s.get("notes") or "")
        if m and s.get("auto_renew", 1):
            n, unit = int(m.group(1)), m.group(2).lower()
            deadline = minus(nxt, n, unit)
            if today <= deadline <= today + timedelta(days=NOTICE_DAYS):
                lines.append(f"NOTICE  {deadline}  {name}  renews {nxt}, notice {n} {unit}  id={sid}")
    print("\n".join(sorted(lines)))


if __name__ == "__main__":
    try:
        main()
    except Fail as err:
        print(f"ERROR  {err}")
