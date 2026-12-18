"""Correlate task/run/backend IDs with explicit tool evidence. Never infer use from a model's reply.

P2.5 / P2.6 attribution invariants (in-place on the existing pipeline — no `ToolOutcomeReceipt`):
  1. Never overwrite observed `used` evidence with a narrower `command_id(test_command)` inference.
  2. Key work-item attribution by `(task_id, run_id, resource_id)` so retry Run 2 never rewards Run 1's failed resource.
  3. Mark a Kaizen cycle `verified` ONLY when `status='merged' AND verification_passed AND NOT rolled_back`.
  4. Key Mission attribution per backend via `mission_backend_outcomes` so a `fallback` on Backend B never penalizes `integrated` Backend A.
  5. Separate `suggested`, `used`, and `verified`: never penalize quality when a resource was suggested but unused.
  6. Keep `reconcile()` strictly idempotent and `weights()` bounded in `[-3, 2]`.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shlex
from pathlib import Path
from typing import Any

from .contracts import utc_now_iso

_KAIZEN_NEUTRAL_OUTCOME_CLASSES: frozenset[str] = frozenset({
    "DEFERRED",
    "CANCELLED",
    "INFRA_ERROR",
    "GATEWAY_UNAVAILABLE",
    "BASELINE_FAILED",
    "DRY_RUN_PASSED",
})


def _safe_json_list(raw: Any) -> list[str]:
    if not raw:
        return []
    try:
        val = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return []
    if not isinstance(val, list):
        return []
    return [str(x).strip() for x in val if x is not None and str(x).strip()]


def _safe_json_dict(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        val = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return {}
    return val if isinstance(val, dict) else {}


def _table_exists(conn: Any, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        is not None
    )


def _upsert_outcome(
    conn: Any,
    *,
    attribution_key: str,
    kind: str,
    task_id: str,
    run_id: str,
    backend_id: str,
    resource_id: str,
    project: str,
    surface: str,
    outcome: str,
    rollback: int,
    manual: int,
    recorded_at: str,
) -> None:
    rid = str(resource_id or "").strip()
    if not rid:
        return
    conn.execute(
        """
        INSERT INTO resource_outcome_records (
            attribution_key, kind, task_id, run_id, backend_id, resource_id,
            project, surface, outcome, rollback, manual, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(attribution_key) DO UPDATE SET
            run_id = excluded.run_id,
            resource_id = excluded.resource_id,
            outcome = excluded.outcome,
            rollback = excluded.rollback,
            manual = excluded.manual,
            project = excluded.project,
            surface = excluded.surface,
            recorded_at = excluded.recorded_at
        """,
        (
            attribution_key,
            kind,
            task_id,
            run_id,
            backend_id,
            rid,
            project,
            surface,
            outcome,
            1 if rollback else 0,
            1 if manual else 0,
            recorded_at,
        ),
    )


# Stable registry IDs shared by slot champions, adapters and backend references.
_ALIASES = {
    "microsoft/playwright": "playwright", "vitest-dev/vitest": "vitest",
    "biomejs/biome": "biomejs", "manish-tamang/dittu": "manish-tamang-dittu",
    "morluto/rea": "morluto-rea", "eshaangulati123/perfectclone": "eshaangulati123-perfectclone",
    "garrytan/gstack": "gstack", "dietrichgebert/ponytail": "dietrichgebert-ponytail",
    "cloudflare/skills": "cloudflare-skills", "addyosmani/agent-skills": "addyosmani-agent-skills",
}


def canonical(rid):
    key = str(rid or "").strip().lower()
    return _ALIASES.get(key, key)


def brief_ids(brief):
    # Only apply to the factory-generated section, never to user messages.
    ids = re.findall(r"^- `([\w./-]+)` \(|^- `[\w-]+`: \*\*([\w./-]+)\*\*|\x60([\w.-]+/[\w.-]+)\x60 \([^)]*doc:", brief, re.M)
    return list(dict.fromkeys(a or b or c for a, b, c in ids))


def from_refs(compiled, prompt):
    return [rid for ref in compiled.get("injected_context_refs", []) if ref.get("kind") == "factory_tooling_brief"
            for rid in ref.get("resource_ids", []) if f"`{rid}`" in prompt or f"**{rid}**" in prompt]


def observe(db, task, project, surface, ids, *, required=False, events=None, run_id="", verification=False, turn_ok=True):
    used_entries: dict[str, str] = {}
    for e in events or []:
        if not isinstance(e, dict) or e.get("state") != "done":
            continue
        rid = canonical(e.get("resource_id"))
        ename = str(e.get("name") or "")
        if not rid and ename in ("read_file", "view_file"):
            # Only attribute the generated local IDs present in this particular brief.
            path = str(e.get("detail") or "").replace("\\", "/")
            match = re.search(r"(?:^|/)(scripts/test_[a-z0-9_]+|dashboard/control_plane/[a-z0-9_]+)\.py$", path)
            if match:
                key = "softwarefactory/" + Path(match[1]).name.replace("_", "-")
                if key == "softwarefactory/context-compiler":
                    key += "-v3"
                if key in (ids or []):
                    rid = key
        if not rid:
            continue
        if ename in ("run_command", "command_execution", "sf_resource_run"):
            used_entries[rid] = "verification" if verification else ("run_command" if turn_ok else "incomplete_turn")
        elif ename in ("read_file", "view_file") or e.get("kind") == "blueprint_read":
            used_entries.setdefault(rid, "read_file")
    used = {rid for rid, src in used_entries.items() if src != "read_file"}
    clean_ids = list(dict.fromkeys(canonical(x) for x in (ids or []) if canonical(x)))
    if not task or not (clean_ids or required or used_entries):
        return
    eff_run_id = str(run_id or "").strip()
    if surface in ("director", "mission", "chat") and not eff_run_id:
        eff_run_id = task
    now = utc_now_iso()
    try:
        with db.transaction() as conn:
            old = conn.execute("SELECT suggested_json,used_json FROM resource_tasks WHERE task_id=?", (task,)).fetchone()
            shown = list(dict.fromkeys(_safe_json_list(old[0] if old else None) + clean_ids))[:20]
            conn.execute(
                """INSERT INTO resource_tasks(task_id,project,surface,suggested_json,created_at)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(task_id) DO UPDATE SET suggested_json=excluded.suggested_json""",
                (task, project, surface, json.dumps(shown), now),
            )
            if used:
                merged_used = sorted(used | set(_safe_json_list(old[1] if old else None)))
                conn.execute("UPDATE resource_tasks SET used_json=? WHERE task_id=?", (json.dumps(merged_used), task))

            if _table_exists(conn, "resource_run_evidence"):
                for sid in clean_ids[:20]:
                    conn.execute(
                        """INSERT INTO resource_run_evidence(
                               task_id, run_id, resource_id, project, surface, signal, evidence_src, recorded_at
                           ) VALUES (?, ?, ?, ?, ?, 'suggested', 'brief', ?)
                           ON CONFLICT(task_id, run_id, resource_id, signal) DO NOTHING""",
                        (task, eff_run_id, sid, project or "", surface or "", now),
                    )
                for uid, src in sorted(used_entries.items()):
                    conn.execute(
                        """INSERT INTO resource_run_evidence(
                               task_id, run_id, resource_id, project, surface, signal, evidence_src, recorded_at
                           ) VALUES (?, ?, ?, ?, ?, 'used', ?, ?)
                           ON CONFLICT(task_id, run_id, resource_id, signal) DO UPDATE SET
                               evidence_src = CASE WHEN evidence_src='run_command' THEN evidence_src
                                                   ELSE excluded.evidence_src END,
                               recorded_at = excluded.recorded_at""",
                        (task, eff_run_id, uid, project or "", surface or "", src, now),
                    )
    except Exception:
        logging.exception("Resource telemetry unavailable")


def completed_commands(path, adapter):
    """Read bounded structured CLI output. Plain text never counts as execution."""
    from adapters.parsing import _extract_progress_event
    if not path.is_file() or path.is_symlink() or adapter not in ("codex_local", "agy_local"):
        return []
    events = {}
    with path.open("rb") as log:
        if log.seek(0, 2) > 2_000_000:
            log.seek(-2_000_000, 2)
            log.readline()
        else:
            log.seek(0)
        for line in log:
            if len(line) > 128_000:
                continue
            parsed = _extract_progress_event(adapter, line.decode("utf-8", "replace")) or {}
            event = parsed.get("tool_event") or {}
            if event.get("state") == "done" and event.get("resource_id"):
                events[event["resource_id"]] = event
    return list(events.values())


def command_id(command):
    if isinstance(command,str):
        action = re.fullmatch(r"sf resources run ([a-z]+)(?:\s*<\s*[\w./-]+)?",command.strip())
        if action:
            from .resource_actions import SLOTS
            if action[1] in SLOTS:
                return "softwarefactory/action-"+action[1]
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
    if exe in ("python", "python3"):
        while len(args) > 1 and args[1] in ("-B", "-u", "-q", "-I"):
            args.pop(1)
    if exe in ("python", "python3") and len(args) == 2 and re.fullmatch(r"(?:\./)?scripts/test_[\w-]+\.py", args[1]):
        return "softwarefactory/stdlib-test-runners"
    if exe in ("npx", "pnpm", "bunx", "yarn", "npm") and len(args) > 1:
        rest = args[1:]
        if rest[0] in ("exec", "dlx"):
            rest = rest[1:]
        elif exe == "npm":
            return None
        while rest and rest[0] in ("--", "--yes", "-y", "--no-install"):
            rest = rest[1:]
        if not rest:
            return None
        exe = rest[0]
    elif exe in ("python", "python3") and args[1:2] == ["-m"] and len(args) > 2:
        exe = args[2]
    return {"vitest": "vitest", "playwright": "playwright", "biome": "biomejs", "dittu-run.sh": "manish-tamang-dittu",
            "rea-run.sh": "morluto-rea", "perfectclone-run.sh": "eshaangulati123-perfectclone",
            "wrangler": "wrangler", "turbo": "turborepo", "next": "nextjs", "expo": "expo",
            "unittest": "softwarefactory/stdlib-test-runners"}.get(exe)


def _kaizen_verification_passed(row: Any) -> bool:
    pm = _safe_json_dict(row["post_merge_h1_json"])
    return bool(pm.get("ok") is True or pm.get("passed") is True)


def reconcile(db):
    now = utc_now_iso()
    with db.transaction() as conn:
        if _table_exists(conn, "resource_evaluations"):
            conn.execute("DELETE FROM resource_evaluations WHERE julianday(recorded_at)<julianday('now','-90 days')")
        conn.execute("DELETE FROM resource_tasks WHERE julianday(created_at)<julianday('now','-90 days')")
        has_rre = _table_exists(conn, "resource_run_evidence")
        has_ror = _table_exists(conn, "resource_outcome_records")
        if has_rre:
            conn.execute("DELETE FROM resource_run_evidence WHERE julianday(recorded_at)<julianday('now','-90 days')")
        if has_ror:
            conn.execute("DELETE FROM resource_outcome_records WHERE julianday(recorded_at)<julianday('now','-90 days')")

        # ── 1) Work items: per-run attribution (task_id, run_id, resource_id) ──
        run_rows = conn.execute(
            """
            SELECT t.task_id, t.project, t.surface, t.used_json AS task_used_json,
                   r.id AS run_id, r.execution_status, r.verification_status, r.finished_at,
                   r.created_at AS run_created_at, r.total_tokens, r.duration_ms,
                   w.status AS wi_status, w.human_interventions_count, w.integration_status,
                   v.test_command, v.test_exit_code
              FROM resource_tasks t
              JOIN work_items w ON w.id = t.task_id AND t.surface IN ('review','fix','build')
              JOIN runs r ON r.work_item_id = w.id
              LEFT JOIN verification_results v ON v.id = (
                  SELECT id FROM verification_results WHERE run_id = r.id
                  ORDER BY created_at DESC, rowid DESC LIMIT 1
              )
             WHERE r.finished_at IS NOT NULL
               AND julianday(t.created_at) >= julianday('now', '-30 days')
             ORDER BY t.task_id ASC, r.created_at ASC, r.rowid ASC
            """
        ).fetchall()

        # Legacy callers can submit a task-scoped suggestion before creating a run.
        # Bind only when a single attempt exists, never across two runs.
        conn.execute("""INSERT OR IGNORE INTO resource_run_evidence
            SELECT s.task_id,r.id,s.resource_id,s.project,s.surface,s.signal,'single_run',s.recorded_at
            FROM resource_run_evidence s JOIN runs r ON r.work_item_id=s.task_id
            WHERE s.signal='suggested' AND s.run_id='' AND s.surface IN ('review','fix','build')
              AND s.recorded_at<=r.created_at AND NOT EXISTS
                (SELECT 1 FROM runs r2 WHERE r2.work_item_id=r.work_item_id AND r2.id!=r.id)""")

        latest_by_task: dict[str, tuple[Any, set[str], str]] = {}
        seen_task_ids: set[str] = set()
        for row in run_rows:
            tid = str(row["task_id"])
            rid = str(row["run_id"])
            seen_task_ids.add(tid)

            # Collect explicit `used` evidence for THIS run_id only (never union across retries!)
            used_for_run: set[str] = set()
            if has_rre:
                for er in conn.execute(
                    """
                    SELECT resource_id FROM resource_run_evidence
                     WHERE task_id = ? AND run_id = ? AND signal = 'used' AND evidence_src != 'read_file'
                    """,
                    (tid, rid),
                ).fetchall():
                    if er["resource_id"]:
                        used_for_run.add(str(er["resource_id"]))

            # Augment (never overwrite!) with `command_id(test_command)` from this run's own verification
            cmd_res = command_id(row["test_command"]) if row["test_exit_code"] not in (None, 124, 126, 127) else None
            if cmd_res:
                used_for_run.add(cmd_res)
                conn.execute("""INSERT OR IGNORE INTO resource_run_evidence VALUES
                    (?,?,?,?,?,'used','verification',?)""",
                    (tid, rid, cmd_res, row["project"], row["surface"], row["finished_at"]))

            passed = row["verification_status"] == "passed" and row["execution_status"] == "succeeded"
            outcome = "unknown"
            if row["wi_status"] == "deferred_clean_merge":
                # Dirty repo deferral is NOT a resource failure
                outcome = "verified" if (passed and row["test_exit_code"] == 0) else "unknown"
            elif row["test_exit_code"] not in (None, 0) or row["verification_status"] == "failed":
                outcome = "failed"
            elif passed and row["test_exit_code"] == 0:
                outcome = "verified"

            manual = 1 if int(row["human_interventions_count"] or 0) > 0 else 0
            rollback = 1 if str(row["integration_status"] or "") == "rolled_back" else 0

            if has_ror:
                for res_id in sorted(used_for_run):
                    _upsert_outcome(
                        conn,
                        attribution_key=f"wi:{tid}:{rid}:{res_id.lower()}",
                        kind="work_item_run",
                        task_id=tid,
                        run_id=rid,
                        backend_id="",
                        resource_id=res_id,
                        project=str(row["project"] or ""),
                        surface=str(row["surface"] or ""),
                        outcome=outcome,
                        rollback=rollback if outcome == "verified" else 0,
                        manual=manual,
                        recorded_at=str(row["finished_at"] or now),
                    )
                # Preserve legacy un-keyed (run_id='') evidence as `unknown` instead of misattributing to retry runs
                if has_rre:
                    for legacy in conn.execute(
                        """
                        SELECT resource_id FROM resource_run_evidence
                         WHERE task_id = ? AND run_id = '' AND signal = 'used' AND evidence_src != 'read_file'
                        """,
                        (tid,),
                    ).fetchall():
                        l_res = str(legacy["resource_id"] or "").strip()
                        if l_res and l_res not in used_for_run:
                            _upsert_outcome(
                                conn,
                                attribution_key=f"wi:{tid}:unknown:{l_res.lower()}",
                                kind="work_item_run",
                                task_id=tid,
                                run_id="",
                                backend_id="",
                                resource_id=l_res,
                                project=str(row["project"] or ""),
                                surface=str(row["surface"] or ""),
                                outcome="unknown",
                                rollback=0,
                                manual=manual,
                                recorded_at=now,
                            )

            latest_by_task[tid] = (row, used_for_run, outcome)

        for tid, (row, latest_used, latest_outcome) in latest_by_task.items():
            # Earlier attempts live in the per-run ledger, never on the latest result.
            final_used = sorted(latest_used)
            conn.execute(
                """
                UPDATE resource_tasks
                   SET used_json = ?, outcome = ?, manual = ?, rollback = ?,
                       tokens = ?, duration_ms = ?, finished_at = ?
                 WHERE task_id = ?
                """,
                (
                    json.dumps(final_used),
                    latest_outcome,
                    1 if int(row["human_interventions_count"] or 0) > 0 else 0,
                    1 if str(row["integration_status"] or "") == "rolled_back" else 0,
                    row["total_tokens"],
                    row["duration_ms"],
                    row["finished_at"],
                    tid,
                ),
            )

        # Chat and Planning can have multiple participants. Only verified runs
        # with execution evidence receive credit. A reply alone stays unknown.
        conversations = conn.execute("""
            SELECT DISTINCT t.task_id,t.surface,r.id,r.execution_status,r.verification_status,
                   r.finished_at,r.duration_ms,r.total_tokens,w.human_interventions_count,w.integration_status
            FROM resource_tasks t JOIN runs r ON r.id=t.task_id OR r.id IN
                (SELECT run_id FROM resource_run_evidence WHERE task_id=t.task_id AND run_id!='')
            JOIN work_items w ON w.id=r.work_item_id
            WHERE t.surface IN ('chat','planning') AND r.finished_at IS NOT NULL
              AND julianday(t.created_at)>=julianday('now','-30 days')
            ORDER BY t.task_id,r.finished_at,r.id
        """).fetchall()
        conversation_totals = {}
        for run in conversations:
            tid = run["task_id"]
            executed = list(conn.execute("""SELECT * FROM resource_run_evidence
                WHERE task_id=? AND run_id=? AND signal='used' AND evidence_src='run_command'""",
                (tid,run["id"])))
            rollback = int(run["integration_status"] == "rolled_back")
            manual = int(bool(run["human_interventions_count"]))
            outcome = "unknown"
            if executed and run["verification_status"] == "passed" and run["execution_status"] == "succeeded":
                outcome = "verified"
            elif executed and run["verification_status"] == "failed":
                outcome = "failed"
            for event in executed:
                _upsert_outcome(conn, attribution_key=f"chat:{tid}:{run['id']}:{event['resource_id']}",
                    kind="chat",task_id=tid,run_id=run["id"],backend_id="",resource_id=event["resource_id"],
                    project=event["project"],surface=event["surface"],outcome=outcome,
                    rollback=rollback,manual=manual,recorded_at=run["finished_at"])
            totals = conversation_totals.setdefault(tid, dict(tokens=0, duration=0, manual=0, rollback=0, outcomes=set()))
            totals["tokens"] += run["total_tokens"] or 0
            totals["duration"] += run["duration_ms"] or 0
            totals["manual"] |= manual
            totals["rollback"] |= rollback
            totals["finished"] = run["finished_at"]
            if executed:
                totals["outcomes"].add(outcome)
        for tid, totals in conversation_totals.items():
            outcomes = totals["outcomes"]
            result = "failed" if "failed" in outcomes else ("verified" if outcomes == {"verified"} else "unknown")
            conn.execute("""UPDATE resource_tasks SET tokens=?,duration_ms=?,finished_at=?,outcome=?,manual=?,
                         rollback=? WHERE task_id=?""", (totals["tokens"], totals["duration"], totals["finished"],
                         result, totals["manual"], totals["rollback"], tid))

        # ── 3) Kaizen cycles: verified ONLY when merged AND verification_passed AND NOT rolled_back ──
        kc_rows = conn.execute(
            """
            SELECT t.task_id, t.project, t.surface, t.used_json,
                   k.status, k.outcome_class, k.tokens_used, k.duration_ms, k.finished_at,
                   k.rollback_reason, k.approved_by, k.merge_policy, k.baseline_snapshot_id, k.candidate_snapshot_id,
                   k.post_merge_h1_json, k.pareto_verdict_json
              FROM resource_tasks t
              JOIN kaizen_cycles k ON k.id = t.task_id
             WHERE k.finished_at IS NOT NULL
               AND julianday(t.created_at) >= julianday('now', '-30 days')
            """
        ).fetchall()
        for krow in kc_rows:
            cid = str(krow["task_id"])
            kst = str(krow["status"] or "")
            oc = str(krow["outcome_class"] or "").upper()
            rolled_back = 1 if (kst == "rolled_back" or bool(str(krow["rollback_reason"] or "").strip())) else 0
            manual = 1 if str(krow["approved_by"] or "").strip() else (0 if krow["merge_policy"] == "auto_merge_main" else None)
            if rolled_back:
                k_outcome = "failed"
            elif kst == "merged":
                k_outcome = "verified" if _kaizen_verification_passed(krow) else "unknown"
            elif kst == "deferred" or oc in _KAIZEN_NEUTRAL_OUTCOME_CLASSES:
                k_outcome = "unknown"
            elif kst in ("failed", "discarded"):
                k_outcome = "failed"
            else:
                k_outcome = "unknown"

            saved_loc = None
            if kst == "merged" and not rolled_back:
                loc_row = conn.execute(
                    """SELECT b.effective_loc - c.effective_loc
                         FROM kaizen_snapshots b, kaizen_snapshots c
                        WHERE b.id = ? AND c.id = ?""",
                    (krow["baseline_snapshot_id"], krow["candidate_snapshot_id"]),
                ).fetchone()
                saved_loc = loc_row[0] if loc_row else None

            conn.execute(
                """
                UPDATE resource_tasks
                   SET tokens = ?, duration_ms = ?, finished_at = ?,
                       rollback = ?, manual = ?, outcome = ?, saved_loc = ?
                 WHERE task_id = ?
                """,
                (
                    krow["tokens_used"],
                    krow["duration_ms"],
                    krow["finished_at"],
                    rolled_back,
                    manual,
                    k_outcome,
                    saved_loc,
                    cid,
                ),
            )
            if has_ror:
                for er in conn.execute("""SELECT resource_id,run_id,evidence_src FROM resource_run_evidence
                        WHERE task_id=? AND signal='used' AND evidence_src!='read_file'""",(cid,)):
                    res_id, attempt, source = er
                    key = f"kc:{cid}" if attempt == cid else f"kc:{cid}:{attempt}"
                    _upsert_outcome(
                        conn,
                        attribution_key=f"{key}:{res_id.lower()}",
                        kind="kaizen_cycle",
                        task_id=cid,
                        run_id=attempt,
                        backend_id="",
                        resource_id=res_id,
                        project=str(krow["project"] or ""),
                        surface=str(krow["surface"] or ""),
                        outcome="unknown" if source == "incomplete_turn" else k_outcome,
                        rollback=rolled_back,
                        manual=1 if manual else 0,
                        recorded_at=str(krow["finished_at"] or now),
                    )

        # ── 4) Missions: per-backend attribution via mission_backend_outcomes ──
        m_rows = conn.execute(
            """
            SELECT t.task_id, t.project, t.surface,
                   m.total_tokens, m.completed_at, m.clean_room_verified,
                   m.obligations_total, m.obligations_verified,
                   EXISTS(SELECT 1 FROM mission_resource_requests q WHERE q.mission_id=m.id
                          AND q.status IN ('fulfilled','dismissed')) AS human_help
              FROM resource_tasks t
              JOIN missions m ON m.id = t.task_id
             WHERE m.status = 'completed'
               AND julianday(t.created_at) >= julianday('now', '-30 days')
            """
        ).fetchall()
        for mrow in m_rows:
            mid = str(mrow["task_id"])
            m_verified = bool(
                int(mrow["clean_room_verified"] or 0) == 1
                and int(mrow["obligations_total"] or 0) > 0
                and int(mrow["obligations_verified"] or 0) == int(mrow["obligations_total"] or 0)
            )
            backends = conn.execute(
                """
                SELECT repo, sha, outcome
                  FROM mission_backend_outcomes
                 WHERE mission_id = ? AND outcome IN ('integrated', 'fallback')
                """,
                (mid,),
            ).fetchall()
            turns = conn.execute("""
                SELECT u.resource_id,u.run_id,i.status,i.consensus_passed,i.clean_room_passed
                FROM resource_run_evidence u LEFT JOIN mission_iterations i
                  ON i.mission_id=u.task_id AND i.resource_run_id=u.run_id AND i.resource_run_id!=''
                WHERE u.task_id=? AND u.signal='used' AND u.evidence_src='run_command'
                """, (mid,)).fetchall()
            repos = sorted({canonical(b["repo"]) for b in backends if b["repo"]} | {r["resource_id"] for r in turns})
            human = int(mrow["human_help"])
            turn_verified = False
            for turn in turns:
                passed = m_verified and turn["status"] == "approved" and turn["consensus_passed"] and turn["clean_room_passed"]
                turn_verified |= bool(passed)
                _upsert_outcome(conn, attribution_key=f"mt:{mid}:{turn['run_id']}:{turn['resource_id']}",
                    kind="work_item_run", task_id=mid, run_id=turn["run_id"], backend_id="",
                    resource_id=turn["resource_id"], project=mrow["project"], surface="mission",
                    outcome="verified" if passed else "unknown", rollback=0, manual=human,
                    recorded_at=mrow["completed_at"] or now)
            has_fb = any(b["outcome"] == "fallback" for b in backends)
            has_int = any(b["outcome"] == "integrated" for b in backends)
            # Overall Mission outcome remains distinct from individual backend outcomes
            mission_outcome = "fallback" if has_fb else ("verified" if (m_verified and (has_int or turn_verified)) else "unknown")
            conn.execute(
                """
                UPDATE resource_tasks
                   SET tokens = ?, finished_at = ?, used_json = ?, outcome = ?, manual = ?
                 WHERE task_id = ?
                """,
                (mrow["total_tokens"], mrow["completed_at"], json.dumps(repos), mission_outcome, human, mid),
            )
            if has_ror:
                for b in backends:
                    repo = str(b["repo"] or "").strip()
                    if not repo:
                        continue
                    sha = str(b["sha"] or "head").strip() or "head"
                    bid = f"{repo}@{sha}"
                    repo = canonical(repo)
                    conn.execute("""INSERT OR IGNORE INTO resource_run_evidence VALUES
                        (?,?,?,?,?,'used','backend',?)""",
                        (mid,bid,repo,mrow["project"],mrow["surface"],mrow["completed_at"] or now))
                    b_out = "fallback" if b["outcome"] == "fallback" else ("verified" if m_verified else "unknown")
                    _upsert_outcome(
                        conn,
                        attribution_key=f"mb:{mid}:{bid.lower()}:{repo.lower()}",
                        kind="mission_backend",
                        task_id=mid,
                        run_id=bid,
                        backend_id=bid,
                        resource_id=repo,
                        project=str(mrow["project"] or ""),
                        surface=str(mrow["surface"] or ""),
                        outcome=b_out,
                        rollback=0,
                        manual=human,
                        recorded_at=str(mrow["completed_at"] or now),
                    )

        # Rebuild rolling slot counters from distinct task evidence. This is
        # idempotent on every reconciliation, including restored snapshots.
        counters = {}
        for item in conn.execute("""SELECT resource_id, task_id, max(recorded_at)
                FROM resource_run_evidence WHERE signal='used' AND evidence_src!='read_file'
                AND julianday(recorded_at)>=julianday('now','-30 days') GROUP BY resource_id,task_id"""):
            tasks, last = counters.setdefault(canonical(item[0]), (set(), ""))
            tasks.add(item[1])
            counters[canonical(item[0])] = (tasks, max(last, item[2]))
        for slot in conn.execute("SELECT id,resource_id,usage_count,last_used_at FROM capability_slot_entries").fetchall():
            tasks, last = counters.get(canonical(slot[1]), ((), None))
            count = len(tasks)
            if (count,last)!=(slot[2],slot[3]):
                conn.execute("UPDATE capability_slot_entries SET usage_count=?,last_used_at=? WHERE id=?",
                             (count,last,slot[0]))

    return {
        "work_items": len(seen_task_ids),
        "runs": len(run_rows),
        "kaizen_cycles": len(kc_rows),
        "missions": len(m_rows),
    }


def weights(db, project, surface):
    """Return bounded `[-3, 2]` quality weights strictly from attributed `used` outcome records.

    Never penalizes resources that were merely suggested without usage evidence.
    """
    with db.connection() as conn:
        if _table_exists(conn, "resource_outcome_records"):
            rows = conn.execute(
                """
                SELECT lower(ror.resource_id) AS key,
                       SUM(CASE
                           WHEN ror.rollback = 1 OR COALESCE(rt.rollback, 0) = 1 OR ror.outcome IN ('failed', 'fallback') THEN -2
                           WHEN ror.outcome = 'verified' THEN 1
                           ELSE 0
                       END) AS score
                  FROM resource_outcome_records ror
                  LEFT JOIN resource_tasks rt ON rt.task_id = ror.task_id
                 WHERE ror.project = ?
                   AND (ror.surface = ? OR ? = '')
                   AND NOT EXISTS (SELECT 1 FROM resource_run_evidence e WHERE e.task_id=ror.task_id
                     AND e.run_id=ror.run_id AND e.resource_id=ror.resource_id AND e.signal='used'
                     AND (e.evidence_src IN ('snapshot_unittest','incomplete_turn') OR
                         (ror.kind='kaizen_cycle' AND (e.evidence_src='verification'
                          OR (e.run_id=e.task_id AND e.resource_id='softwarefactory/stdlib-test-runners')))))
                   AND julianday(ror.recorded_at) >= julianday('now', '-30 days')
                 GROUP BY lower(ror.resource_id)
                """,
                (project, surface, surface),
            ).fetchall()
            return {canonical(key): max(-3, min(2, value * 0.5)) for key, value in rows if key}
        rows = conn.execute(
            """SELECT lower(j.value),sum(CASE WHEN rollback=1 OR outcome IN ('failed','fallback')
               THEN -2 WHEN outcome='verified' THEN 1 ELSE 0 END) FROM resource_tasks t, json_each(t.used_json) j
               WHERE project=? AND (surface=? OR ?='') AND julianday(created_at)>=julianday('now','-30 days')
               GROUP BY lower(j.value)""",
            (project, surface, surface),
        ).fetchall()
        return {canonical(key): max(-3, min(2, value * 0.5)) for key, value in rows if key}


def proven_fit(db, project, surface):
    """Small tie-break only after repeated, same-run, self-selected successes.
    Raw outcome weights remain in shadow. Any rollback or negative evidence
    suspends the bonus until the observations age out.
    """
    if os.getenv("SF_RESOURCE_VERIFIED_FIT", "1") != "1":
        return {}
    with db.connection() as conn:
        rows = conn.execute("""
            SELECT o.resource_id,count(DISTINCT o.task_id) n
            FROM resource_outcome_records o JOIN resource_tasks t USING(task_id)
            JOIN resource_run_evidence u ON u.task_id=o.task_id AND u.run_id=o.run_id
                AND u.resource_id=o.resource_id AND u.signal='used' AND u.evidence_src IN ('run_command','backend')
            JOIN resource_run_evidence s ON s.task_id=o.task_id AND s.run_id=o.run_id
                AND s.resource_id=o.resource_id AND s.signal='suggested'
            WHERE o.project=? AND o.surface=? AND o.run_id!='' AND o.manual=0 AND t.manual=0
                AND julianday(o.recorded_at)>=julianday('now','-30 days')
                AND o.outcome='verified' AND t.outcome='verified' AND t.rollback=0 AND o.rollback=0
                AND NOT EXISTS (SELECT 1 FROM resource_outcome_records f
                    WHERE f.project=o.project AND f.surface=o.surface AND f.resource_id=o.resource_id
                      AND (f.outcome IN ('failed','fallback') OR f.rollback=1)
                      AND julianday(f.recorded_at)>=julianday('now','-30 days'))
                AND NOT EXISTS (SELECT 1 FROM resource_evaluations e JOIN resource_tasks a USING(task_id)
                    WHERE a.project=o.project AND a.surface=o.surface AND e.resource_id=o.resource_id
                      AND e.decision IN ('failed','rejected') AND julianday(e.recorded_at)>=julianday('now','-30 days'))
            GROUP BY o.resource_id HAVING n>=3""", (project,surface))
        return {canonical(key):min(1.0,n*0.15) for key,n in rows}


def unused_suggestion_counts(db, project, surface=""):
    """Count recent tasks where a resource was suggested without any `used` evidence.

    Used purely for repeated-suggestion frequency decay in `select_relevant_resources`;
    NEVER alters quality weights, license status, or security gates.
    """
    with db.connection() as conn:
        rows = conn.execute(
            """
            SELECT lower(s.value) AS key, COUNT(DISTINCT t.task_id) AS cnt
              FROM resource_tasks t, json_each(t.suggested_json) s
             WHERE t.project = ?
               AND (t.surface = ? OR ? = '')
               AND julianday(t.created_at) >= julianday('now', '-30 days')
               AND NOT EXISTS (SELECT 1 FROM resource_run_evidence e WHERE e.task_id=t.task_id
                               AND lower(e.resource_id)=lower(s.value) AND e.signal='used')
               AND NOT EXISTS (
                   SELECT 1 FROM json_each(t.used_json) u WHERE lower(u.value) = lower(s.value)
               )
             GROUP BY lower(s.value)
            """,
            (project, surface, surface),
        ).fetchall()
        return {str(key): int(cnt) for key, cnt in rows if key}


def evaluate(db, task, run_id, resource_id, decision, reason):
    """Record an explicit evaluation, independently of automated task success."""
    resource_id = canonical(resource_id)
    if decision not in ("trial", "rejected", "applied", "benefit", "failed"):
        raise ValueError("Invalid evaluation decision")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("Evaluation requires evidence")
    with db.transaction() as conn:
        if not conn.execute("""SELECT 1 FROM resource_run_evidence WHERE task_id=? AND run_id=?
            AND resource_id=?""", (task, run_id, resource_id)).fetchone():
            raise ValueError("Unattributed resource")
        if decision in ("applied", "benefit") and not conn.execute("""SELECT 1 FROM resource_run_evidence
            WHERE task_id=? AND run_id=? AND resource_id=? AND signal='used'
              AND evidence_src IN ('run_command','command_execution','snapshot_unittest','verification','backend')""",
            (task, run_id, resource_id)).fetchone():
            raise ValueError("No execution evidence")
        if decision == "benefit" and not conn.execute("""SELECT 1 FROM resource_outcome_records o
            JOIN resource_tasks t USING(task_id)
            WHERE o.task_id=? AND o.run_id=? AND o.resource_id=? AND o.outcome='verified'
              AND o.rollback=0 AND COALESCE(t.rollback,0)=0 AND t.outcome='verified'""",
            (task, run_id, resource_id)).fetchone():
            raise ValueError("Benefit requires a verified outcome")
        conn.execute("""INSERT INTO resource_evaluations VALUES(?,?,?,?,?,?)
            ON CONFLICT(task_id,run_id,resource_id,decision) DO NOTHING""",
            (task, run_id, resource_id, decision, reason.strip()[:500], utc_now_iso()))


def effectiveness(conn, limit=50):
    """30-day counts. Compare outcomes within a run, never across retries."""
    rows = conn.execute("""
        WITH tasks AS (
          SELECT * FROM resource_tasks WHERE julianday(created_at)>=julianday('now','-30 days')
        ), signals AS (
          SELECT t.task_id,t.project,t.surface,j.value rid,1 shown,0 reads,0 executed,0 gap,0 verified
          FROM tasks t,json_each(t.suggested_json) j
          UNION ALL
          SELECT e.task_id,e.project,e.surface,e.resource_id,e.signal='suggested',
            e.signal='used' AND e.evidence_src='read_file',
            e.signal='used' AND e.evidence_src IN ('run_command','command_execution','snapshot_unittest','verification','backend'),
            e.signal='used' AND e.evidence_src IN ('run_command','command_execution','snapshot_unittest','verification','backend') AND t.finished_at IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM resource_outcome_records o WHERE o.task_id=e.task_id
             AND o.run_id=e.run_id AND o.resource_id=e.resource_id),0
          FROM resource_run_evidence e JOIN tasks t USING(task_id)
          UNION ALL
          SELECT o.task_id,o.project,o.surface,o.resource_id,0,0,1,0,
            o.outcome='verified' AND o.rollback=0 AND COALESCE(t.rollback,0)=0
          FROM resource_outcome_records o JOIN tasks t USING(task_id)
        ), per_task AS (
          SELECT project,surface,rid,task_id,max(shown) shown,max(reads) reads,max(executed) executed,
                 max(gap) gap,max(verified) verified FROM signals GROUP BY project,surface,rid,task_id
        ), decisions AS (
          SELECT task_id,resource_id rid,max(decision='rejected') rejected,max(decision='benefit') benefit,
                 max(decision='trial') trial,max(decision='applied') applied
          FROM resource_evaluations GROUP BY task_id,resource_id
        )
        SELECT project,surface,rid resource,sum(shown) suggested,sum(reads) patterns,sum(executed) executed,
               sum(gap) gaps,sum(verified) verified,count(d.rejected) evaluated,
               coalesce(sum(rejected),0) rejected,coalesce(sum(benefit),0) benefits,
               coalesce(sum(trial),0) trials,coalesce(sum(applied),0) applied
        FROM per_task LEFT JOIN decisions d USING(task_id,rid)
        GROUP BY project,surface,rid ORDER BY gaps DESC,suggested DESC,project,surface,rid LIMIT ?
    """, (limit,))
    result = []
    for row in rows:
        r = dict(row)
        r["decision"] = ("telemetry_gap" if r["gaps"] else "benefit" if r["benefits"] else
                         "pattern_reference" if r["patterns"] and not r["executed"] else
                         "unadopted" if r["rejected"] and not r["applied"] and not r["executed"] else
                         "unknown")
        result.append(r)
    return result


def pruning(db, project, surface):
    """Only repeated, explicit rejections in this context. A later adoption clears the penalty."""
    if os.getenv("SF_RESOURCE_PRUNING") != "active":
        return {}
    with db.connection() as conn:
        return dict(conn.execute("""
          SELECT lower(e.resource_id),count(DISTINCT e.task_id) FROM resource_evaluations e
          JOIN resource_tasks t USING(task_id)
          WHERE t.project=? AND t.surface=? AND e.decision='rejected'
          AND julianday(e.recorded_at)>=julianday('now','-30 days')
          AND NOT EXISTS (SELECT 1 FROM resource_evaluations a JOIN resource_tasks b USING(task_id)
            WHERE b.project=t.project AND b.surface=t.surface AND a.resource_id=e.resource_id
            AND a.decision IN ('benefit','applied') AND a.recorded_at>=e.recorded_at)
          AND NOT EXISTS (SELECT 1 FROM resource_run_evidence r WHERE r.project=t.project AND r.surface=t.surface
            AND r.resource_id=e.resource_id AND r.signal='used' AND r.recorded_at>=e.recorded_at)
          GROUP BY lower(e.resource_id),e.reason HAVING count(DISTINCT e.task_id)>1
        """, (project,surface)))


def recover_runner_evidence(db):
    """Recover only matching unittest counts from saved candidate test results."""
    rid = "softwarefactory/stdlib-test-runners"
    recovered = 0
    with db.transaction() as conn:
        rows = conn.execute("""SELECT k.id,k.project_slug,k.finished_at,s.metrics_json,t.used_json
            FROM kaizen_cycles k JOIN kaizen_snapshots s ON s.id=k.candidate_snapshot_id
            JOIN resource_tasks t ON t.task_id=k.id AND t.project=k.project_slug AND t.surface='director'
            WHERE k.finished_at IS NOT NULL AND s.project_slug=k.project_slug
            AND julianday(k.finished_at)>=julianday('now','-30 days')
            AND NOT EXISTS (SELECT 1 FROM resource_run_evidence e WHERE e.task_id=k.id
                AND e.resource_id=? AND e.signal='used') ORDER BY k.finished_at DESC LIMIT 200""",(rid,))
        for row in rows:
            checks = _safe_json_dict(row["metrics_json"]).get("checks")
            check = checks.get("verify_command") if isinstance(checks,dict) else None
            if not isinstance(check,dict) or check.get("infra_error") or check.get("returncode") not in (0,1):
                continue
            match = re.search(r"(?m)^Ran ([1-9]\d*) tests? in [0-9.]+s\s*$",str(check.get("summary","")))
            if not match or int(match[1]) != (check.get("passed") or 0)+(check.get("failed") or 0):
                continue
            conn.execute("""INSERT INTO resource_run_evidence
                (task_id,run_id,resource_id,project,surface,signal,evidence_src,recorded_at)
                VALUES(?,?,?,?,'director','used','snapshot_unittest',?)""",
                (row["id"],row["id"],rid,row["project_slug"],row["finished_at"]))
            used = set(_safe_json_list(row["used_json"]))
            conn.execute("UPDATE resource_tasks SET used_json=? WHERE task_id=?",
                         (json.dumps(sorted(used | {rid})),row["id"]))
            recovered += 1
    return recovered
