"""Cloudflare zone analytics for free-plan zones, in Prometheus text format.

The free plan only allows one zone per GraphQL query and hourly granularity (httpRequests1hGroups),
which off-the-shelf exporters skip. Every SCRAPE_INTERVAL seconds this asks for the last 24 full
hours of each zone and serves the totals on :9199/metrics. Stdlib only, no state on disk.
Zones that are DNS only (grey cloud) carry no traffic through Cloudflare and report 0.
"""
import datetime
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API = "https://api.cloudflare.com/client/v4"
TOKEN = os.environ["CF_API_TOKEN"]
INTERVAL = int(os.environ.get("SCRAPE_INTERVAL", "300"))
PORT = int(os.environ.get("PORT", "9199"))
QUERY = """query($z: String!, $a: Time!, $b: Time!) { viewer { zones(filter: {zoneTag: $z}) {
  httpRequests1hGroups(limit: 1, filter: {datetime_geq: $a, datetime_lt: $b}) {
    sum { requests cachedRequests threats bytes responseStatusMap { edgeResponseStatus requests } }
    uniq { uniques } } } } }"""

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
state = {"body": "", "lock": threading.Lock()}


def api(path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(API + path, data=data, headers={
        "Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def zone_totals(zone_id, start, end):
    r = api("/graphql", {"query": QUERY, "variables": {"z": zone_id, "a": start, "b": end}})
    if r.get("errors"):
        raise RuntimeError("; ".join(e.get("message", "?") for e in r["errors"]))
    groups = r["data"]["viewer"]["zones"][0]["httpRequests1hGroups"]
    t = {"requests": 0, "cached": 0, "threats": 0, "bytes": 0, "uniques": 0,
         "2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0}
    for g in groups:
        s = g["sum"]
        t["requests"] += s["requests"]
        t["cached"] += s["cachedRequests"]
        t["threats"] += s["threats"]
        t["bytes"] += s["bytes"]
        t["uniques"] += g["uniq"]["uniques"]
        for st in s["responseStatusMap"]:
            cls = f"{st['edgeResponseStatus'] // 100}xx"
            if cls in t:
                t[cls] += st["requests"]
    return t


def esc(v):
    return v.replace("\\", "\\\\").replace('"', '\\"')


def scrape():
    end = datetime.datetime.now(datetime.timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = end - datetime.timedelta(hours=24)
    fmt = lambda d: d.strftime("%Y-%m-%dT%H:%M:%SZ")
    zones = api("/zones?per_page=50")["result"]
    metrics = {
        "requests": ("cloudflare_zone_requests_24h", "Requests in the last 24 full hours"),
        "cached": ("cloudflare_zone_cached_requests_24h", "Requests served from cache, last 24h"),
        "threats": ("cloudflare_zone_threats_24h", "Requests Cloudflare classified as threats, last 24h"),
        "bytes": ("cloudflare_zone_bytes_24h", "Bytes served, last 24h"),
        "uniques": ("cloudflare_zone_uniques_24h", "Unique visitor IPs (summed per hour), last 24h"),
    }
    lines = {k: [] for k in metrics}
    status_lines, ok_lines, failed = [], [], 0
    for z in zones:
        label = f'zone="{esc(z["name"])}",plan="{esc(z.get("plan", {}).get("name", ""))}"'
        try:
            t = zone_totals(z["id"], fmt(start), fmt(end))
        except (urllib.error.URLError, RuntimeError, KeyError, IndexError) as e:
            failed += 1
            logging.warning("zone %s: %s", z["name"], e)
            ok_lines.append(f"cloudflare_zone_scrape_success{{{label}}} 0")
            continue
        ok_lines.append(f"cloudflare_zone_scrape_success{{{label}}} 1")
        for k in metrics:
            lines[k].append(f"{metrics[k][0]}{{{label}}} {t[k]}")
        for cls in ("2xx", "3xx", "4xx", "5xx"):
            status_lines.append(f'cloudflare_zone_responses_24h{{{label},status_class="{cls}"}} {t[cls]}')
    out = []
    for k, (name, help_) in metrics.items():
        out += [f"# HELP {name} {help_}", f"# TYPE {name} gauge"] + lines[k]
    out += ["# HELP cloudflare_zone_responses_24h Edge responses by status class, last 24h",
            "# TYPE cloudflare_zone_responses_24h gauge"] + status_lines
    out += ["# HELP cloudflare_zone_scrape_success 1 if the last query for the zone worked",
            "# TYPE cloudflare_zone_scrape_success gauge"] + ok_lines
    out += ["# HELP cloudflare_exporter_last_success_timestamp_seconds End of the last fully successful scrape",
            "# TYPE cloudflare_exporter_last_success_timestamp_seconds gauge"]
    return out, failed, len(zones)


def loop():
    last_ok = 0
    while True:
        try:
            out, failed, total = scrape()
            if failed == 0:
                last_ok = time.time()
            out.append(f"cloudflare_exporter_last_success_timestamp_seconds {last_ok}")
            with state["lock"]:
                state["body"] = "\n".join(out) + "\n"
            logging.info("scraped %d zones, %d failed", total, failed)
        except Exception as e:  # keep serving the last good data
            logging.error("scrape failed: %s", e)
        time.sleep(INTERVAL)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/metrics":
            self.send_response(200 if self.path == "/healthz" else 404)
            self.end_headers()
            return
        with state["lock"]:
            body = state["body"].encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    threading.Thread(target=loop, daemon=True).start()
    ThreadingHTTPServer(("", PORT), Handler).serve_forever()
