"""Correlate task IDs with explicit tool evidence. Never infer use from a model's reply."""
from __future__ import annotations

import json
import logging
import re
import shlex
from pathlib import Path

from .contracts import utc_now_iso


def brief_ids(brief):
    # Only apply to the factory-generated section, never to user messages.
    ids = re.findall(r"^- `([\w./-]+)` \(|^- `[\w-]+`: \*\*([\w./-]+)\*\*|\x60([\w.-]+/[\w.-]+)\x60 \([^)]*doc:", brief, re.M)
    return list(dict.fromkeys(a or b or c for a,b,c in ids))[:5]


def from_refs(compiled, prompt):
    return [rid for ref in compiled.get("injected_context_refs", []) if ref.get("kind") == "factory_tooling_brief"
            for rid in ref.get("resource_ids", []) if f"`{rid}`" in prompt or f"**{rid}**" in prompt]


def observe(db, task, project, surface, ids, *, required=False, events=None):
    used = {e["resource_id"] for e in events or [] if isinstance(e, dict)
            and e.get("name")=="run_command" and e.get("resource_id") and e.get("state")=="done"}
    if not task or not (ids or required or used):
        return
    try:
        with db.transaction() as conn:
            old = conn.execute("SELECT suggested_json,used_json FROM resource_tasks WHERE task_id=?", (task,)).fetchone()
            shown = list(dict.fromkeys((json.loads(old[0]) if old else []) + list(ids)))[:20]
            conn.execute("""INSERT INTO resource_tasks(task_id,project,surface,suggested_json,created_at)
                VALUES(?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET suggested_json=excluded.suggested_json""",
                (task, project, surface, json.dumps(shown), utc_now_iso()))
            if used:
                used.update(json.loads(old[1]) if old else [])
                conn.execute("UPDATE resource_tasks SET used_json=? WHERE task_id=?", (json.dumps(sorted(used)),task))
    except Exception:
        logging.exception("Resource telemetry unavailable")


def command_id(command):
    if not isinstance(command, str) or not command or re.search(r"[;&|<>$\n`]", command):
        return None
    try:
        args = shlex.split(command)
    except ValueError:
        return None
    if not args:
        return None
    exe = Path(args[0]).name
    if exe == "node" and "--test" in args[1:]:
        return "softwarefactory/stdlib-test-runners"
    if exe in ("npx","pnpm","bunx") and len(args)>1:
        exe = args[1]
    elif exe in ("python","python3") and args[1:2] == ["-m"] and len(args)>2:
        exe = args[2]
    return {"vitest":"vitest", "playwright":"playwright", "biome":"biomejs","dittu-run.sh":"manish-tamang-dittu",
            "unittest":"softwarefactory/stdlib-test-runners"}.get(exe)


def reconcile(db):
    with db.transaction() as conn:
        conn.execute("DELETE FROM resource_tasks WHERE julianday(created_at)<julianday('now','-90 days')")
        # One logical work item across retries. Only its latest verification is authoritative.
        tasks = conn.execute("""SELECT t.task_id,r.execution_status,r.verification_status,r.finished_at,
              r.total_tokens,r.duration_ms,w.human_interventions_count,w.integration_status,
              v.test_command,v.test_exit_code FROM resource_tasks t JOIN work_items w ON w.id=t.task_id
              JOIN runs r ON r.id=(SELECT id FROM runs WHERE work_item_id=w.id ORDER BY created_at DESC LIMIT 1)
              LEFT JOIN verification_results v ON v.id=(SELECT id FROM verification_results WHERE run_id=r.id
              ORDER BY created_at DESC LIMIT 1) WHERE r.finished_at IS NOT NULL AND
              julianday(t.created_at)>=julianday('now','-30 days')""").fetchall()
        for row in tasks:
            used = command_id(row["test_command"]) if row["test_exit_code"] not in (None, 124, 126, 127) else None
            passed = row["verification_status"] == "passed" and row["execution_status"] == "succeeded"
            outcome = "unknown"
            if row["test_exit_code"] not in (None, 0) or row["verification_status"] == "failed":
                outcome = "failed"
            elif passed and row["test_exit_code"] == 0:
                outcome = "verified"
            conn.execute("""UPDATE resource_tasks SET used_json=?,outcome=?,manual=?,rollback=?,tokens=?,
                duration_ms=?,finished_at=? WHERE task_id=?""",
                (json.dumps([used] if used else []),outcome,int(row["human_interventions_count"]>0),
                 int(row["integration_status"]=="rolled_back"),row["total_tokens"],row["duration_ms"],
                 row["finished_at"],row["task_id"]))
        conn.execute("""UPDATE resource_tasks AS t SET tokens=r.total_tokens,duration_ms=r.duration_ms,
            finished_at=r.finished_at FROM runs r WHERE t.task_id=r.id AND t.surface='chat' AND t.finished_at IS NULL""")
        conn.execute("""UPDATE resource_tasks AS t SET tokens=k.tokens_used,duration_ms=k.duration_ms,
            finished_at=k.finished_at,rollback=(COALESCE(k.rollback_reason,'')!=''),
            manual=CASE WHEN k.approved_by!='' THEN 1 END,
            outcome=CASE WHEN k.status IN ('failed','discarded') THEN 'failed' ELSE 'unknown' END,
            saved_loc=CASE WHEN k.status='merged' AND COALESCE(k.rollback_reason,'')=''
                THEN (SELECT b.effective_loc-c.effective_loc FROM kaizen_snapshots b, kaizen_snapshots c
                WHERE b.id=k.baseline_snapshot_id AND c.id=k.candidate_snapshot_id) END
            FROM kaizen_cycles k WHERE t.task_id=k.id AND k.finished_at IS NOT NULL AND julianday(t.created_at)>=julianday('now','-30 days')""")
        conn.execute("""UPDATE resource_tasks AS t SET tokens=m.total_tokens,finished_at=m.completed_at,
            used_json=(SELECT json_group_array(DISTINCT repo) FROM mission_backend_outcomes
                WHERE mission_id=m.id AND outcome IN ('integrated','fallback')),
            outcome=CASE WHEN EXISTS(SELECT 1 FROM mission_backend_outcomes WHERE mission_id=m.id AND outcome='fallback')
                THEN 'fallback' WHEN m.clean_room_verified=1 AND m.obligations_total>0
                AND m.obligations_verified=m.obligations_total AND EXISTS(SELECT 1 FROM mission_backend_outcomes
                WHERE mission_id=m.id AND outcome='integrated') THEN 'verified' ELSE 'unknown' END
            FROM missions m WHERE t.task_id=m.id AND m.status='completed'""")
    return {"work_items": len(tasks)}


def weights(db, project, surface):
    with db.connection() as conn:
        rows = conn.execute("""SELECT lower(j.value),sum(CASE WHEN rollback=1 OR outcome IN ('failed','fallback')
            THEN -2 WHEN outcome='verified' THEN 1 ELSE 0 END) FROM resource_tasks t, json_each(t.used_json) j
            WHERE project=? AND (surface=? OR ?='') AND julianday(created_at)>=julianday('now','-30 days')
            GROUP BY lower(j.value)""", (project, surface, surface))
        return {key: max(-3, min(2, value * .5)) for key, value in rows if key}
