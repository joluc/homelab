#!/usr/bin/env python3
"""hermes cron --monitor-script: list pending queue files (stable output; changes only when new mail is queued)."""
import glob, os
for f in sorted(glob.glob(os.environ.get("BUTLER_DIR", "/opt/data/butler") + "/queue/pending/*.json")):
    print(os.path.basename(f))
