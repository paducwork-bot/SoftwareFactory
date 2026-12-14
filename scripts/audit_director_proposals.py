#!/usr/bin/env python3
"""Read-only Factory proposal funnel. Use --since with a UTC ISO timestamp for a new cohort."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
from control_plane.kaizen_proposals import evidence_error


def parse(raw, default):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def funnel(cycles):
    kept = [c for c in cycles if c["status"] in ("exported", "merged")]
    ids = {c["opportunity_id"] for c in cycles if c["opportunity_id"]}
    kept_ids = {c["opportunity_id"] for c in kept if c["opportunity_id"]}
    return {
        "cycles": len(cycles), "kept": len(kept),
        "merged": sum(c["status"] == "merged" for c in cycles),
        "kept_pct": round(100 * len(kept) / len(cycles), 1) if cycles else None,
        "unique_proposals": len(ids), "unique_kept": len(kept_ids),
        "unique_kept_pct": round(100 * len(kept_ids) / len(ids), 1) if ids else None,
    }


def audit(conn, root, since=""):
    rows = conn.execute("""
        SELECT opportunity_id, status, outcome_class, failure_reason, council_verdict_json
          FROM kaizen_cycles WHERE project_slug='factory' AND started_at >= ?
        """, (since,))
    excluded, reasons, decisions = Counter(), Counter(), Counter()
    completed, scoped, approved = [], [], []
    for row in rows:
        status, outcome = row["status"], row["outcome_class"]
        if outcome in ("CANCELLED", "DRY_RUN_PASSED") or status not in (
            "failed", "discarded", "rolled_back", "exported", "merged"
        ):
            excluded[outcome or status] += 1
            continue
        completed.append(row)
        verdict = parse(row["council_verdict_json"], {})
        pre = verdict.get("pre_critique")
        decision = pre.get("decision") if isinstance(pre, dict) else None
        decisions[str(decision or "unknown")] += 1
        if decision in ("proceed", "refine_scope") and row["failure_reason"] != "proposal_evidence_missing":
            scoped.append(row)
        if verdict.get("approved", verdict.get("passed")) is True:
            approved.append(row)
        if status not in ("exported", "merged"):
            reasons[row["failure_reason"] or outcome or status] += 1
    queue = Counter()
    for row in conn.execute("""
        SELECT category, evidence_json, target_paths_json FROM kaizen_opportunities
         WHERE project_slug='factory' AND status='open'
    """):
        queue["open"] += 1
        if row["category"] == "critic_suggestion":
            suggestion = parse(row["evidence_json"], {}).get("raw_suggestion")
            paths = parse(row["target_paths_json"], [])
            issue = not isinstance(suggestion, dict) or evidence_error(suggestion, paths, root)
            queue["critic_needs_evidence" if issue else "critic_evidence_present"] += 1
    return {"cycles_since_utc": since or "all", "all_completed": funnel(completed),
            "pre_review_decisions": decisions, "pre_review_proceed_or_refined": funnel(scoped),
            "final_approved": funnel(approved), "failure_reasons": dict(reasons.most_common()),
            "excluded": excluded, "current_queue": queue}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("/Volumes/WD_BLACK/System/SoftwareFactory/factory.db"))
    parser.add_argument("--since", default="", help="Cycle start lower bound, e.g. 2026-12-14T08:00:00Z")
    args = parser.parse_args()
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        print(json.dumps(audit(conn, ROOT, args.since), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
