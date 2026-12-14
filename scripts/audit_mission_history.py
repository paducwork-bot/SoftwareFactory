"""Read-only mission timing audit. Bound stale intervals by the next dispatch, never sum them as runtime."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from statistics import median


def stamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() if value else None


def classify(row):
    summary = row["work_summary"] or ""
    if row["status"] == "failed":
        if "giới hạn chạy đồng thời" in summary:
            return "resource_busy"
        if "Interrupted before completion" in summary:
            return "interrupted"
        if "dừng theo yêu cầu" in summary:
            return "operator_stop"
    return row["status"]


def audit(db, mission_id):
    m = db.execute("SELECT * FROM missions WHERE id=?", (mission_id,)).fetchone()
    iterations = db.execute("SELECT * FROM mission_iterations WHERE mission_id=? ORDER BY iteration_number",
                            (mission_id,)).fetchall()
    events = defaultdict(list)
    votes = defaultdict(list)
    failovers, decisions = Counter(), Counter()
    for event in db.execute("SELECT * FROM mission_events WHERE mission_id=? ORDER BY seq", (mission_id,)):
        events[event["iteration_number"]].append(event)
        if event["event_type"] == "model_failover":
            failovers[json.loads(event["payload_json"]).get("reason", "other")] += 1
    for vote in db.execute("SELECT * FROM mission_consensus_votes WHERE mission_id=? ORDER BY created_at", (mission_id,)):
        votes[vote["iteration_id"]].append(vote)
        decisions[vote["vote"]] += 1
    counts, gates, seconds, metrics = Counter(), Counter(), Counter(), Counter()
    timed, rounds = [], []
    for idx, row in enumerate(iterations):
        n = row["iteration_number"]
        kind = classify(row)
        counts[kind] += 1
        start, end = stamp(row["started_at"]), stamp(row["completed_at"])
        next_start = stamp(iterations[idx + 1]["started_at"]) if idx + 1 < len(iterations) else None
        bounded = min((t for t in (end, next_start) if t is not None), default=start)
        duration = max(0, bounded - start)
        seconds[kind] += duration
        ev = [e for e in events[n] if start <= stamp(e["created_at"]) <= bounded]
        art = json.loads(row["artifacts_json"] or "{}")
        report = art.get("acceptance") or {}
        failed_gates = report.get("failed_gates") or []
        rounds.append(dict(number=n, start=row["started_at"], outcome=kind, bounded_seconds=round(duration, 1),
                           parity=row["overall_parity_pct"], e2e=[row["e2e_passed"], row["e2e_total"]],
                           mobile=row["visual_diff_mobile"], votes=len(votes[row["id"]]),
                           failovers=sum(e["event_type"] == "model_failover" for e in ev),
                           tokens=art.get("round_tokens_used"), failed_gates=failed_gates))
        if kind not in ("approved", "rejected"):
            continue
        timed.append(duration)
        metrics["generic_ux_objective"] += "tối ưu UX/pixel" in row["objective"]
        metrics["at_target"] += row["overall_parity_pct"] >= m["target_parity_pct"]
        metrics["gate_reports"] += bool(report)
        metrics["tokens_in_decided_rounds"] += art.get("round_tokens_used") or 0
        gates.update(failed_gates)
        for issue in report.get("gates", {}).get("G3_build", {}).get("issues", []):
            metrics["build_not_run"] += "status=not_run" in issue
        audit_at = next((stamp(e["created_at"]) for e in ev if e["event_type"] == "clean_room_audit"), None)
        first_vote = next((stamp(v["created_at"]) for v in votes[row["id"]]), None)
        if audit_at and first_vote and start <= audit_at <= first_vote <= bounded:
            metrics["timed_with_votes"] += 1
            seconds["start_to_audit"] += audit_at - start
            seconds["audit_to_first_vote"] += first_vote - audit_at
            seconds["first_vote_to_end"] += bounded - first_vote
    return dict(project=m["project_slug"], status=m["status"], iterations=len(iterations),
                events=sum(map(len, events.values())), votes=decisions, total_tokens=m["total_tokens"],
                outcomes=counts, failovers=failovers, failed_gates=gates, metrics=metrics,
                median_decided_seconds=round(median(timed), 1) if timed else None,
                seconds={k: round(v, 1) for k, v in seconds.items()}, rounds=rounds)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("/Volumes/WD_BLACK/System/SoftwareFactory/factory.db"))
    parser.add_argument("--project")
    parser.add_argument("--rounds", action="store_true")
    args = parser.parse_args()
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        results = []
        for row in db.execute("SELECT id FROM missions WHERE ? IS NULL OR project_slug=?", (args.project, args.project)):
            report = audit(db, row["id"])
            if not args.rounds:
                del report["rounds"]
            results.append(report)
        print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
