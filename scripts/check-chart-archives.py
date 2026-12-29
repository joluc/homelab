#!/usr/bin/env python3
"""Fail when a vendored chart archive in charts/ does not match the version in Chart.yaml.

Argo CD deploys the archive, not the Chart.yaml version, so a mismatch means the bump never deploys.
Usage: check-chart-archives.py [chart-dir ...]   (no args: every kubernetes/*/*/ chart)
"""
import glob, os, re, sys
import yaml

dirs = sys.argv[1:] or sorted(os.path.dirname(p) for p in glob.glob("kubernetes/*/*/Chart.yaml"))
errors = 0
for d in dirs:
    chart = os.path.join(d, "Chart.yaml")
    if not os.path.exists(chart):
        continue
    deps = (yaml.safe_load(open(chart)) or {}).get("dependencies") or []
    archives = [os.path.basename(p) for p in glob.glob(os.path.join(d, "charts", "*.tgz"))]
    for dep in deps:
        if str(dep.get("repository", "")).startswith("file://"):
            continue
        name, want = dep["name"], str(dep["version"])
        found = [a[len(name) + 1:-4] for a in archives if re.fullmatch(re.escape(name) + r"-\d[^/]*\.tgz", a)]
        if not found:
            continue  # not vendored: Argo CD fetches the Chart.yaml version
        if found != [want]:
            errors += 1
            print(f"::error file={chart}::{name}: Chart.yaml wants {want}, charts/ has {', '.join(sorted(found))}. "
                  f"Run 'helm dependency update {d}' and commit the archive.")
print(f"{len(dirs)} chart dir(s) checked, {errors} mismatch(es)")
sys.exit(1 if errors else 0)
