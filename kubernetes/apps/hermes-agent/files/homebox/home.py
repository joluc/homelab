#!/usr/bin/env python3
"""Allowlisted Homebox client for Bjørn's home-inventory skill. Stdlib only.

Env: HOMEBOX_URL (Traefik in-cluster, default http://traefik.traefik.svc), HOMEBOX_HOST (Host header of the
     agent-only route, homebox-agent.internal), HOMEBOX_API_KEY (hb_... key "bjorn" on Jonathan's account).

  locations                                  location tree with full paths
  tags                                       all tags
  search [TEXT] [--location PATH] [--all]    items (archived ones only with --all)
  show <id>                                  one item with every field
  add --name N --location PATH [--qty N] [--description T] [--tag T ...] [--manufacturer M] [--model M]
      [--serial S] [--price P] [--purchased YYYY-MM-DD] [--from SHOP] [--warranty YYYY-MM-DD|lifetime]
      [--notes T]
  add-location --name N [--parent PATH]      new location (room, shelf, box)
  edit <id> [any add option] [--move PATH] [--archive | --unarchive]
  add-tag <name>

PATH is a location name or a path like "Kitchen/Drawer 2" (case-insensitive). Tags must exist (add-tag).
Deliberately missing: deleting, attachments, import/export, account, API keys, wipe. Traefik only lets
the routes used here through for this host, and refuses hb_ keys on the public hostname.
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

URL = os.environ.get("HOMEBOX_URL", "http://traefik.traefik.svc").rstrip("/")
HOST = os.environ.get("HOMEBOX_HOST", "homebox-agent.internal")
KEY = os.environ.get("HOMEBOX_API_KEY", "")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
UPDATE_FIELDS = ("id", "name", "description", "quantity", "insured", "archived", "assetId", "serialNumber",
                 "modelNumber", "manufacturer", "lifetimeWarranty", "warrantyExpires", "warrantyDetails",
                 "purchaseDate", "purchaseFrom", "purchasePrice", "soldDate", "soldTo", "soldPrice", "soldNotes",
                 "notes", "fields", "syncChildEntityLocations")


class Fail(Exception):
    pass


def api(method: str, path: str, params: dict | list | None = None, body: dict | None = None):
    if not KEY:
        raise Fail("HOMEBOX_API_KEY is not set")
    url = f"{URL}/api/v1/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None)
    req.add_header("Host", HOST)
    req.add_header("Authorization", f"Bearer {KEY}")
    req.add_header("Accept", "application/json")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise Fail(f"homebox {method} {path}: HTTP {e.code} {e.read()[:300].decode(errors='replace')}")
    except urllib.error.URLError as e:
        raise Fail(f"homebox {method} {path}: {e.reason}")
    return json.loads(raw) if raw else None


def entity_types() -> tuple[str, str]:
    types = api("GET", "entity-types")
    def first(is_loc: bool, preferred: str) -> str:
        cands = [t for t in types if t.get("isLocation") == is_loc]
        if not cands:
            raise Fail(f"no {'location' if is_loc else 'item'} entity type in Homebox")
        return next((t["id"] for t in cands if t.get("name", "").lower() == preferred), cands[0]["id"])
    return first(False, "item"), first(True, "location")


def location_paths() -> dict[str, str]:
    """full path (lowercase) -> id, plus bare names when unique."""
    paths: dict[str, str] = {}
    names: dict[str, list[str]] = {}

    def walk(nodes, prefix):
        for n in nodes or []:
            if n.get("type") not in (None, "location"):
                continue
            p = f"{prefix}/{n['name']}" if prefix else n["name"]
            paths[p] = n["id"]
            names.setdefault(n["name"].lower(), []).append(n["id"])
            walk(n.get("children"), p)

    walk(api("GET", "entities/tree"), "")
    out = {p.lower(): i for p, i in paths.items()}
    for name, ids in names.items():
        if len(ids) == 1:
            out.setdefault(name, ids[0])
    out["__display__"] = paths  # type: ignore[assignment]
    return out


def resolve_location(paths: dict, want: str) -> str:
    key = want.strip().strip("/").lower()
    if key in paths and key != "__display__":
        return paths[key]
    hits = [p for p in paths["__display__"] if p.lower().endswith(key)]
    if len(hits) == 1:
        return paths["__display__"][hits[0]]
    raise Fail(f"unknown or ambiguous location '{want}'"
               + (f", candidates: {', '.join(hits)}" if hits else ", see `locations`"))


def resolve_tags(names: list[str]) -> list[str]:
    tags = {t["name"].lower(): t["id"] for t in api("GET", "tags")}
    missing = [n for n in names if n.lower() not in tags]
    if missing:
        raise Fail(f"unknown tags: {', '.join(missing)} (create with add-tag first)")
    return [tags[n.lower()] for n in names]


def slim(e: dict) -> dict:
    out = {"id": e["id"], "name": e["name"]}
    loc = e.get("location") or e.get("parent")
    if loc:
        out["location"] = loc.get("name")
    for k in ("description", "quantity", "manufacturer", "modelNumber", "serialNumber", "purchasePrice",
              "purchaseFrom", "purchaseDate", "warrantyExpires", "notes"):
        v = e.get(k)
        if v not in (None, "", 0, 0.0) and not (isinstance(v, str) and v.startswith("0001-01-01")):
            out[k] = v
    if e.get("lifetimeWarranty"):
        out["warranty"] = "lifetime"
    if e.get("tags"):
        out["tags"] = [t["name"] for t in e["tags"]]
    if e.get("archived"):
        out["archived"] = True
    return out


def check_dates(*ds):
    for d in ds:
        if d and d != "lifetime" and not DATE.match(d):
            raise Fail(f"dates must be YYYY-MM-DD, got '{d}'")


def apply_details(eid: str, a, paths: dict | None = None) -> dict:
    """GET the item, change the given fields, PUT it back (PUT replaces the whole item)."""
    cur = api("GET", f"entities/{eid}")
    body = {k: cur.get(k) for k in UPDATE_FIELDS if k in cur}
    body["tagIds"] = [t["id"] for t in cur.get("tags") or []]
    body["entityTypeId"] = (cur.get("entityType") or {}).get("id")
    if cur.get("parent"):
        body["parentId"] = cur["parent"]["id"]
    changed = []
    simple = {"name": a.name, "description": a.description, "manufacturer": a.manufacturer,
              "modelNumber": a.model, "serialNumber": a.serial, "purchaseFrom": a.shop, "notes": a.notes,
              "purchaseDate": a.purchased}
    for k, v in simple.items():
        if v is not None:
            body[k] = v
            changed.append(k)
    if a.qty is not None:
        body["quantity"] = a.qty
        changed.append("quantity")
    if a.price is not None:
        body["purchasePrice"] = a.price
        changed.append("purchasePrice")
    if a.warranty:
        if a.warranty == "lifetime":
            body["lifetimeWarranty"] = True
        else:
            body["lifetimeWarranty"] = False
            body["warrantyExpires"] = a.warranty
        changed.append("warranty")
    if a.tag:
        body["tagIds"] = resolve_tags(a.tag)
        changed.append("tags")
    if getattr(a, "move", None):
        body["parentId"] = resolve_location(paths or location_paths(), a.move)
        changed.append("location")
    if getattr(a, "archive", False):
        body["archived"] = True
        changed.append("archived")
    if getattr(a, "unarchive", False):
        body["archived"] = False
        changed.append("archived")
    if changed:
        api("PUT", f"entities/{eid}", body=body)
    return {"id": eid, "changed": changed}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("locations")
    sub.add_parser("tags")
    s = sub.add_parser("search")
    s.add_argument("text", nargs="?")
    s.add_argument("--location")
    s.add_argument("--all", action="store_true")
    sub.add_parser("show").add_argument("id")
    sub.add_parser("add-tag").add_argument("name")
    al = sub.add_parser("add-location")
    al.add_argument("--name", required=True)
    al.add_argument("--parent")

    def item_opts(sp, adding: bool):
        sp.add_argument("--name", required=adding)
        if adding:
            sp.add_argument("--location", required=True)
        sp.add_argument("--qty", type=float)
        sp.add_argument("--description")
        sp.add_argument("--tag", action="append")
        sp.add_argument("--manufacturer")
        sp.add_argument("--model")
        sp.add_argument("--serial")
        sp.add_argument("--price", type=float)
        sp.add_argument("--purchased")
        sp.add_argument("--from", dest="shop")
        sp.add_argument("--warranty")
        sp.add_argument("--notes")

    item_opts(sub.add_parser("add"), True)
    e = sub.add_parser("edit")
    e.add_argument("id")
    item_opts(e, False)
    e.add_argument("--move")
    g = e.add_mutually_exclusive_group()
    g.add_argument("--archive", action="store_true")
    g.add_argument("--unarchive", action="store_true")
    a = p.parse_args()

    if a.cmd == "locations":
        out = sorted(location_paths()["__display__"])
    elif a.cmd == "tags":
        out = sorted(t["name"] for t in api("GET", "tags"))
    elif a.cmd == "add-tag":
        t = api("POST", "tags", body={"name": a.name})
        out = {"added_tag": t.get("name"), "id": t.get("id")}
    elif a.cmd == "show":
        out = slim(api("GET", f"entities/{a.id}"))
    elif a.cmd == "search":
        item_type, _ = entity_types()
        params: list = [("pageSize", 100), ("entityTypeIds", item_type), ("orderBy", "name")]
        if a.text:
            params.append(("q", a.text))
        if a.location:
            params.append(("parentIds", resolve_location(location_paths(), a.location)))
        res = api("GET", "entities", params)
        items = [i for i in res.get("items", []) if a.all or not i.get("archived")]
        out = {"total": len(items), "items": [slim(i) for i in items]}
    elif a.cmd == "add-location":
        _, loc_type = entity_types()
        body = {"name": a.name, "entityTypeId": loc_type, "quantity": 1}
        if a.parent:
            body["parentId"] = resolve_location(location_paths(), a.parent)
        r = api("POST", "entities", body=body)
        out = {"added_location": r.get("name"), "id": r.get("id")}
    else:
        check_dates(a.purchased, a.warranty)
        if a.cmd == "add":
            item_type, _ = entity_types()
            paths = location_paths()
            body = {"name": a.name, "entityTypeId": item_type, "quantity": a.qty or 1,
                    "parentId": resolve_location(paths, a.location), "description": a.description or "",
                    "tagIds": resolve_tags(a.tag) if a.tag else []}
            if a.manufacturer:
                body["manufacturer"] = a.manufacturer
            if a.model:
                body["modelNumber"] = a.model
            r = api("POST", "entities", body=body)
            # Price, serial, purchase, warranty and notes are not part of create: set them with a PUT.
            a.name = a.description = a.manufacturer = a.model = a.tag = None
            a.qty = None
            details = apply_details(r["id"], a)
            out = {"added": r["id"], "name": r.get("name"), "also_set": details["changed"]}
        else:
            out = apply_details(a.id, a)
            if not out["changed"]:
                raise Fail("nothing to change")
    json.dump(out, sys.stdout, ensure_ascii=False, indent=1, default=str)
    print()


if __name__ == "__main__":
    try:
        main()
    except Fail as err:
        json.dump({"error": str(err)}, sys.stdout)
        print()
        sys.exit(1)
