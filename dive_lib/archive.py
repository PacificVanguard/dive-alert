"""Log archival and falsification review-log checks extracted from dive_alert.py."""
from __future__ import annotations

import csv
import os
import re
from datetime import datetime, timedelta

from .utils import now_pt


def rotate_score_log(
    keep_days=120,
    log_path=None,
    archive_dir=None,
    dry_run=False,
    today=None,
    *,
    default_cols=(),
    append_fn=None,
):
    """Archive score_log rows older than keep_days into quarterly files under
    data/archive/score_log_YYYY-Q#.csv so the active score_log.csv stays bounded
    in git history without losing any historical rows."""
    if not log_path or not os.path.exists(log_path):
        return {"kept": 0, "archived": 0, "quarters": []}
    today = today or now_pt().date()
    cutoff = today - timedelta(days=keep_days)
    with open(log_path, newline="") as f:
        rdr = csv.DictReader(f)
        cols = list(rdr.fieldnames or default_cols)
        rows = list(rdr)
    keep, by_q = [], {}
    for r in rows:
        try:
            d = datetime.fromisoformat(r.get("run_ts", "")).date()
        except ValueError:
            keep.append(r)
            continue
        if d < cutoff:
            q = "%d-Q%d" % (d.year, (d.month - 1) // 3 + 1)
            by_q.setdefault(q, []).append(r)
        else:
            keep.append(r)
    if not by_q:
        return {"kept": len(keep), "archived": 0, "quarters": []}
    if not dry_run:
        os.makedirs(archive_dir, exist_ok=True)
        for q, qrows in sorted(by_q.items()):
            qpath = os.path.join(archive_dir, "score_log_%s.csv" % q)
            if append_fn is not None:
                append_fn(qpath, cols, qrows, dry_run=False)
            else:
                exists = os.path.exists(qpath) and os.path.getsize(qpath) > 0
                with open(qpath, "a", newline="") as af:
                    wr = csv.DictWriter(af, fieldnames=cols, extrasaction="ignore")
                    if not exists:
                        wr.writeheader()
                    for r in qrows:
                        wr.writerow(r)
        tmp = log_path + ".rotating"
        with open(tmp, "w", newline="") as f:
            wr = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            wr.writeheader()
            for r in keep:
                wr.writerow(r)
        os.replace(tmp, log_path)
    return {
        "kept": len(keep),
        "archived": sum(len(v) for v in by_q.values()),
        "quarters": sorted(by_q.keys()),
    }


def check_review_log(path=None, today=None):
    """Parse REVIEW_LOG.md and return open entries whose check-by date has passed."""
    today = today or now_pt().date()
    overdue = []
    if not path or not os.path.exists(path):
        return overdue
    with open(path) as f:
        for line in f:
            if not line.startswith("|"):
                continue
            parts = [p.strip() for p in line.strip().strip("|").split("|")]
            if len(parts) < 6 or parts[0] in ("date", "---") or parts[0].startswith("-"):
                continue
            status = parts[5].lower()
            if status != "open":
                continue
            m = re.search(r"(\d{4}-\d{2}-\d{2})", parts[4])
            if not m:
                continue
            try:
                due = datetime.fromisoformat(m.group(1)).date()
            except ValueError:
                continue
            if due <= today:
                overdue.append({
                    "date": parts[0],
                    "change": parts[1],
                    "check_by": m.group(1),
                    "days_overdue": (today - due).days,
                })
    return overdue
