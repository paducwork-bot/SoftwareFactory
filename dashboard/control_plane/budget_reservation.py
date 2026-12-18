"""Atomic SQLite Budget Reservation & Scoped Factory Core Verification Selector (P0.4 / P0.5).

Extracted via Strangler Pattern so `autonomous_director.py` stays focused on orchestration.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .contracts import DiskHeadroomMode, utc_now_iso
from .db import ControlPlaneDB


def _utc_today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class BudgetReservationStore:
    """Transactional, idempotent token-budget reservation ledger backed by SQLite `BEGIN IMMEDIATE`."""

    def __init__(self, db: ControlPlaneDB) -> None:
        self.db = db

    def project_used_today(
        self,
        project_slug: str,
        *,
        budget_date_utc: str | None = None,
    ) -> int:
        slug = str(project_slug or "").strip()
        if not slug:
            return 0
        day = budget_date_utc or _utc_today()
        with self.db.connection() as conn:
            has_cycles = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'kaizen_cycles'"
            ).fetchone() is not None
            if not has_cycles:
                return 0
            row = conn.execute(
                """
                SELECT COALESCE(SUM(tokens_used), 0) AS total
                  FROM kaizen_cycles
                 WHERE project_slug = ?
                   AND substr(started_at, 1, 10) = ?
                   AND status != 'running'
                """,
                (slug, day),
            ).fetchone()
            return int(row["total"] or 0) if row else 0

    def active_reserved_total(
        self,
        *,
        scope: str = "global",
        budget_date_utc: str | None = None,
    ) -> int:
        day = budget_date_utc or _utc_today()
        with self.db.connection() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(estimated_cost), 0) AS total
                  FROM budget_reservations
                 WHERE scope = ? AND budget_date_utc = ? AND status = 'reserved'
                """,
                (scope, day),
            ).fetchone()
            return int(row["total"] or 0) if row else 0

    def reserve(
        self,
        cycle_id: str,
        estimated_cost: int,
        *,
        scope: str = "global",
        project_slug: str = "",
        daily_cap: int | None = None,
        used_today: int | None = None,
    ) -> dict[str, Any]:
        """Atomically reserve `estimated_cost` tokens for `cycle_id` inside a single SQLite transaction.

        Idempotent: calling `reserve()` repeatedly with the same `cycle_id` returns the existing
        reservation without double-counting against the daily cap.
        """
        cid = str(cycle_id or "").strip()
        if not cid:
            raise ValueError("cycle_id is required for budget reservation")
        est = max(0, int(estimated_cost or 0))
        day = _utc_today()
        now = utc_now_iso()

        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            existing = conn.execute(
                "SELECT * FROM budget_reservations WHERE cycle_id = ?",
                (cid,),
            ).fetchone()
            if existing is not None:
                ex = dict(existing)
                if ex["status"] in ("reserved", "committed"):
                    return {
                        "ok": True,
                        "idempotent": True,
                        "reservation": ex,
                    }

            if daily_cap is None or used_today is None:
                if scope.startswith("project:"):
                    pslug = str(project_slug or scope[len("project:"):]).strip()
                    if daily_cap is not None:
                        eff_cap = int(daily_cap)
                    else:
                        prow = conn.execute(
                            "SELECT daily_token_budget FROM kaizen_profiles WHERE project_slug = ?",
                            (pslug,),
                        ).fetchone()
                        eff_cap = int((prow["daily_token_budget"] if prow else 0) or 0)
                    if used_today is not None:
                        eff_used = max(0, int(used_today))
                    else:
                        crow_u = conn.execute(
                            """
                            SELECT COALESCE(SUM(tokens_used), 0) AS total
                              FROM kaizen_cycles
                             WHERE project_slug = ?
                               AND substr(started_at, 1, 10) = ?
                               AND status != 'running'
                            """,
                            (pslug, day),
                        ).fetchone()
                        eff_used = max(0, int(crow_u["total"] or 0)) if crow_u else 0
                else:
                    drow = conn.execute(
                        "SELECT daily_token_cap, tokens_used_today, budget_date_utc FROM kaizen_director_state WHERE id = 'global'"
                    ).fetchone()
                    eff_cap = int(daily_cap) if daily_cap is not None else int((drow["daily_token_cap"] if drow else 0) or 0)
                    if used_today is not None:
                        eff_used = max(0, int(used_today))
                    elif drow and str(drow["budget_date_utc"] or "") == day:
                        eff_used = max(0, int(drow["tokens_used_today"] or 0))
                    else:
                        eff_used = 0
            else:
                eff_cap = int(daily_cap)
                eff_used = max(0, int(used_today))

            reserved_row = conn.execute(
                """
                SELECT COALESCE(SUM(estimated_cost), 0) AS total
                  FROM budget_reservations
                 WHERE scope = ? AND budget_date_utc = ? AND status = 'reserved'
                """,
                (scope, day),
            ).fetchone()
            currently_reserved = int(reserved_row["total"] or 0) if reserved_row else 0

            if eff_cap > 0 and (eff_used + currently_reserved + est > eff_cap or (est == 0 and eff_used + currently_reserved >= eff_cap)):
                return {
                    "ok": False,
                    "reason": (
                        f"daily_token_budget_insufficient "
                        f"(used={eff_used}, reserved={currently_reserved}, requested={est}, cap={eff_cap})"
                    ),
                    "used_today": eff_used,
                    "reserved_today": currently_reserved,
                    "requested": est,
                    "daily_cap": eff_cap,
                }

            conn.execute(
                """
                INSERT INTO budget_reservations (
                    cycle_id, scope, project_slug, estimated_cost, actual_cost,
                    status, budget_date_utc, reserved_at, updated_at, released_reason
                ) VALUES (?, ?, ?, ?, NULL, 'reserved', ?, ?, ?, '')
                ON CONFLICT(cycle_id) DO UPDATE SET
                    scope = excluded.scope,
                    project_slug = excluded.project_slug,
                    estimated_cost = excluded.estimated_cost,
                    actual_cost = NULL,
                    status = 'reserved',
                    budget_date_utc = excluded.budget_date_utc,
                    reserved_at = excluded.reserved_at,
                    updated_at = excluded.updated_at,
                    released_reason = ''
                WHERE budget_reservations.status = 'released'
                """,
                (cid, scope, str(project_slug or ""), est, day, now, now),
            )
            saved = dict(conn.execute("SELECT * FROM budget_reservations WHERE cycle_id = ?", (cid,)).fetchone())
            return {
                "ok": True,
                "idempotent": False,
                "reservation": saved,
                "used_today": eff_used,
                "reserved_after": currently_reserved + est,
                "daily_cap": eff_cap,
            }

    def commit(self, cycle_id: str, actual_cost: int) -> dict[str, Any]:
        """Finalize a reservation with `actual_cost`, returning unused reserved budget."""
        cid = str(cycle_id or "").strip()
        if not cid:
            return {"ok": False, "reason": "missing_cycle_id"}
        actual = max(0, int(actual_cost or 0))
        now = utc_now_iso()
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            row = conn.execute("SELECT * FROM budget_reservations WHERE cycle_id = ?", (cid,)).fetchone()
            if row is None:
                return {"ok": False, "reason": "not_found", "cycle_id": cid}
            ex = dict(row)
            if ex["status"] == "committed":
                return {
                    "ok": True,
                    "idempotent": True,
                    "reservation": ex,
                    "refunded": max(0, int(ex["estimated_cost"]) - int(ex.get("actual_cost") or 0)),
                }
            if ex["status"] == "released":
                return {"ok": False, "reason": "already_released", "reservation": ex}
            conn.execute(
                """
                UPDATE budget_reservations
                   SET status = 'committed', actual_cost = ?, updated_at = ?
                 WHERE cycle_id = ? AND status = 'reserved'
                """,
                (actual, now, cid),
            )
            updated = dict(conn.execute("SELECT * FROM budget_reservations WHERE cycle_id = ?", (cid,)).fetchone())
            return {
                "ok": True,
                "idempotent": False,
                "reservation": updated,
                "refunded": max(0, int(ex["estimated_cost"]) - actual),
            }

    def release(self, cycle_id: str, *, reason: str = "") -> dict[str, Any]:
        """Release an uncommitted reservation back to the pool. Idempotent."""
        cid = str(cycle_id or "").strip()
        if not cid:
            return {"ok": False, "reason": "missing_cycle_id"}
        now = utc_now_iso()
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            row = conn.execute("SELECT * FROM budget_reservations WHERE cycle_id = ?", (cid,)).fetchone()
            if row is None:
                return {"ok": True, "idempotent": True, "released": False, "reason": "not_found"}
            ex = dict(row)
            if ex["status"] == "released":
                return {"ok": True, "idempotent": True, "released": False, "reservation": ex}
            if ex["status"] == "committed":
                return {"ok": True, "idempotent": True, "released": False, "reason": "already_committed", "reservation": ex}
            conn.execute(
                """
                UPDATE budget_reservations
                   SET status = 'released', released_reason = ?, updated_at = ?
                 WHERE cycle_id = ? AND status = 'reserved'
                """,
                (str(reason or "released")[:200], now, cid),
            )
            updated = dict(conn.execute("SELECT * FROM budget_reservations WHERE cycle_id = ?", (cid,)).fetchone())
            return {"ok": True, "idempotent": False, "released": True, "reservation": updated}

    def reconcile_orphaned(self, *, active_cycle_ids: set[str] | None = None) -> dict[str, Any]:
        """Release reservations left behind by stopped/restarted processes or previous UTC days."""
        live = set(active_cycle_ids or set())
        today = _utc_today()
        now = utc_now_iso()
        released_ids: list[str] = []
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            rows = conn.execute(
                "SELECT cycle_id, budget_date_utc FROM budget_reservations WHERE status = 'reserved'"
            ).fetchall()
            has_cycles = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'kaizen_cycles'"
            ).fetchone() is not None
            has_wi_runs = (
                conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'work_items'").fetchone() is not None
                and conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'runs'").fetchone() is not None
            )
            for r in rows:
                cid = str(r["cycle_id"])
                if cid in live:
                    continue
                reason = ""
                if str(r["budget_date_utc"] or "") < today:
                    reason = "expired_previous_utc_day"
                elif cid.startswith("repair:"):
                    finding_id = cid[len("repair:"):].strip()
                    if not finding_id:
                        reason = "orphaned_repair_empty"
                    elif has_wi_runs:
                        arow = conn.execute(
                            """
                            SELECT 1
                              FROM work_items w
                              JOIN runs rn ON rn.work_item_id = w.id
                             WHERE w.finding_id = ?
                               AND rn.finished_at IS NULL
                               AND rn.execution_status NOT IN ('succeeded', 'failed', 'cancelled', 'timed_out', 'interrupted')
                             LIMIT 1
                            """,
                            (finding_id,),
                        ).fetchone()
                        if arow is None:
                            reason = "orphaned_repair_no_active_run"
                    else:
                        reason = "orphaned_restart"
                else:
                    base_cid = cid.split("::proj:", 1)[0]
                    if base_cid in live:
                        continue
                    if has_cycles:
                        crow = conn.execute(
                            "SELECT status FROM kaizen_cycles WHERE id = ?", (base_cid,)
                        ).fetchone()
                        if crow is None or str(crow["status"] or "") != "running":
                            reason = f"orphaned_cycle_{crow['status'] if crow else 'missing'}"
                    else:
                        reason = "orphaned_restart"
                if reason:
                    conn.execute(
                        """
                        UPDATE budget_reservations
                           SET status = 'released', released_reason = ?, updated_at = ?
                         WHERE cycle_id = ? AND status = 'reserved'
                        """,
                        (reason[:200], now, cid),
                    )
                    released_ids.append(cid)
        return {"released_count": len(released_ids), "released_ids": released_ids}


# P0.5 — Mandatory Factory Core verification tests mapped by touched file scope.
# Kaizen may NEVER bypass these tests via a narrower `verify_command`.
FACTORY_CORE_VERIFY_MAP: dict[str, tuple[str, ...]] = {
    "dashboard/control_plane/approval_service.py": (
        "scripts/test_control_plane_phase2.py",
        "scripts/test_autonomy_plan_regressions.py",
    ),
    "dashboard/control_plane/retention.py": (
        "scripts/test_control_plane_phase4.py",
        "scripts/test_autonomy_plan_regressions.py",
    ),
    "dashboard/control_plane/routines.py": (
        "scripts/test_control_plane_phase4.py",
        "scripts/test_autonomy_plan_regressions.py",
    ),
    "dashboard/control_plane/governance_store.py": (
        "scripts/test_observer_review_occurrence.py",
        "scripts/test_control_plane_phase2.py",
        "scripts/test_autonomy_plan_regressions.py",
    ),
    "dashboard/control_plane/proactive_observer.py": (
        "scripts/test_observer_review_occurrence.py",
        "scripts/test_control_plane_phase4.py",
    ),
    "dashboard/control_plane/resource_actions.py": ("scripts/test_resource_supply.py",),
    "dashboard/control_plane/resource_actions.mjs": ("scripts/test_resource_supply.py",),
    "dashboard/control_plane/resource_trials.py": ("scripts/test_resource_supply.py",),
    "dashboard/control_plane/resource_supply.py": ("scripts/test_resource_supply.py",),
    "dashboard/control_plane/resource_components.py": ("scripts/test_resource_components.py",),
    "dashboard/control_plane/resource_intelligence.py": (
        "scripts/test_resource_components.py",
        "scripts/test_resource_intelligence_v3.py",
    ),
    "dashboard/control_plane/resource_feedback.py": (
        "scripts/test_resource_intelligence_v3.py",
        "scripts/test_autonomy_plan_regressions.py",
    ),
    "dashboard/control_plane/autonomous_director.py": (
        "scripts/test_autonomous_kaizen.py",
        "scripts/test_kaizen_conflict_prevention.py",
        "scripts/test_autonomy_plan_regressions.py",
    ),
    "dashboard/control_plane/contracts.py": (
        "scripts/test_control_plane_cp1.py",
        "scripts/test_autonomy_plan_regressions.py",
    ),
    "dashboard/control_plane/budget_reservation.py": (
        "scripts/test_autonomy_plan_regressions.py",
    ),
    "dashboard/control_plane/db.py": (
        "scripts/test_control_plane_cp1.py",
        "scripts/test_control_plane_phase2.py",
    ),
    "dashboard/control_plane/github_scout.py": (
        "scripts/test_github_scout_arena.py",
        "scripts/test_resource_components.py",
        "scripts/test_resource_intelligence_v3.py",
    ),
    "dashboard/control_plane/mission_engine.py": (
        "scripts/test_mission_control.py",
        "scripts/test_mission_finalize_lease_atomicity.py",
        "scripts/test_mission_pacing.py",
        "scripts/test_mission_chrome_ownership.py",
    ),
    "dashboard/control_plane/mission_pacing.py": ("scripts/test_mission_pacing.py", "scripts/test_mission_pacing_gate_stall.py"),
    "dashboard/control_plane/mission_flows.py": ("scripts/test_mission_offline.py",),
    "dashboard/control_plane/mission_backend.py": ("scripts/test_mission_offline.py",),
    "scripts/chrome_profiles.py": ("scripts/test_chrome_profiles.py",),
    "shared/libs/chrome-manager/chrome_session.py": (
        "scripts/test_chrome_profiles.py", "scripts/test_web_qa_flow.py", "scripts/test_mission_chrome_ownership.py",
    ),
    "shared/libs/web-qa/web_qa/cdp_driver.py": ("scripts/test_web_qa_flow.py",),
    "dashboard/control_plane/kaizen_workflows.py": ("scripts/test_kaizen_workflows.py",),
    "dashboard/control_plane/factory_self_optimizer.py": ("scripts/test_kaizen_workflows.py", "scripts/test_factory_self_audit_evidence_gate.py"),
    "dashboard/control_plane/kaizen_proposals.py": ("scripts/test_kaizen_proposals.py", "scripts/test_kaizen_workflows.py"),
    "dashboard/control_plane/runtime.py": (
        "scripts/test_control_plane_phase4.py",
        "scripts/test_autonomy_plan_regressions.py",
    ),
}


def select_scoped_verify_tests(
    repo_root: Path,
    touched_paths: list[str] | tuple[str, ...],
    *,
    base_verify_command: str = "",
) -> list[str]:
    """Return mandatory existing unittest files for `touched_paths` not already covered by `base_verify_command`."""
    vcmd = str(base_verify_command or "")
    selected: list[str] = []
    seen: set[str] = set()
    for raw in touched_paths or ():
        rel = str(raw or "").strip().replace("\\", "/").lstrip("./")
        if not rel:
            continue
        for test_rel in FACTORY_CORE_VERIFY_MAP.get(rel, ()):
            if test_rel in seen:
                continue
            mod_name = test_rel.removesuffix(".py").replace("/", ".")
            if test_rel in vcmd or mod_name in vcmd or Path(test_rel).name in vcmd:
                continue
            if (repo_root / test_rel).is_file():
                seen.add(test_rel)
                selected.append(test_rel)
    return selected
