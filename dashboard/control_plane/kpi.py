"""Phase 3 North-Star KPI Engine & Token/Cost Ledger (v4.0.1 Section 9.2 & P0 #5).

Computes the 3 official SoftwareFactory North-Star KPIs strictly over verified merged
`feature_deliveries` (`status = 'merged' AND post_merge_verified = 1 AND post_merge_verified_at IS NOT NULL`):
  1. Cost per Verified Feature (USD) & Tokens per Verified Feature
  2. Time to Verified Output: AVG(post_merge_verified_at - created_at) in seconds
  3. Human Interventions per Completed Feature: SUM(work_items.human_interventions_count) / COUNT(DISTINCT delivery)

Guarantees:
  - `exported` branches (`feature_deliveries.status = 'exported'`) are NEVER counted as completed/merged KPIs.
  - Multiple `work_items` or repair `runs` belonging to a single `delivery_id` are aggregated
    without double-counting the denominator!
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .db import ControlPlaneDB


def _iso_to_epoch(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class KPIEngine:
    """Computes normalized 3 North-Star KPIs and resource/cost telemetry from `factory.db`."""

    def __init__(self, db: ControlPlaneDB) -> None:
        self.db = db

    def compute_summary(
        self,
        *,
        project_id: str | None = None,
        from_iso: str | None = None,
        to_iso: str | None = None,
    ) -> dict[str, Any]:
        deliv_clauses = [
            "d.status = 'merged'",
            "d.post_merge_verified = 1",
            "d.post_merge_verified_at IS NOT NULL",
        ]
        deliv_params: list[Any] = []
        if project_id:
            deliv_clauses.append("d.project_id = ?")
            deliv_params.append(project_id)
        if from_iso:
            deliv_clauses.append("d.post_merge_verified_at >= ?")
            deliv_params.append(from_iso)
        if to_iso:
            deliv_clauses.append("d.post_merge_verified_at <= ?")
            deliv_params.append(to_iso)
        deliv_where = " AND ".join(deliv_clauses)

        with self.db.connection() as conn:
            # 1) Verified merged deliveries
            deliveries = [
                dict(r)
                for r in conn.execute(
                    f"""
                    SELECT d.*, p.slug AS project_slug
                      FROM feature_deliveries d
                      JOIN projects_ref p ON p.project_id = d.project_id
                     WHERE {deliv_where}
                     ORDER BY d.post_merge_verified_at DESC
                    """,
                    deliv_params,
                ).fetchall()
            ]
            verified_count = len(deliveries)
            delivery_ids = [d["id"] for d in deliveries]

            # Time to Verified Output = AVG(post_merge_verified_at - created_at)
            durations_sec: list[float] = []
            for d in deliveries:
                t0 = _iso_to_epoch(d["created_at"])
                t1 = _iso_to_epoch(d["post_merge_verified_at"])
                if t0 is not None and t1 is not None and t1 >= t0:
                    durations_sec.append(t1 - t0)
            avg_ttvo_sec = round(sum(durations_sec) / len(durations_sec), 3) if durations_sec else None

            total_verified_cost_usd = 0.0
            total_verified_tokens = 0
            total_human_interventions = 0

            if delivery_ids:
                # Chunk IN queries (max 400 per chunk) to avoid SQLite bind-parameter limit
                for i in range(0, len(delivery_ids), 400):
                    chunk = delivery_ids[i : i + 400]
                    ph = ",".join("?" for _ in chunk)
                    hi_row = conn.execute(
                        f"""
                        SELECT COALESCE(SUM(human_interventions_count), 0) AS hi
                          FROM work_items
                         WHERE delivery_id IN ({ph})
                        """,
                        chunk,
                    ).fetchone()
                    total_human_interventions += int(hi_row["hi"] or 0)

                    rc_row = conn.execute(
                        f"""
                        SELECT
                            COALESCE(SUM(COALESCE(r.cost_usd, 0.0)), 0.0) AS cost_usd,
                            COALESCE(SUM(COALESCE(r.total_tokens, COALESCE(r.input_tokens, 0) + COALESCE(r.output_tokens, 0))), 0) AS tokens
                          FROM runs r
                          JOIN work_items w ON w.id = r.work_item_id
                         WHERE w.delivery_id IN ({ph})
                        """,
                        chunk,
                    ).fetchone()
                    total_verified_cost_usd += float(rc_row["cost_usd"] or 0.0)
                    total_verified_tokens += int(rc_row["tokens"] or 0)

            # Delivery status breakdown (aligned with date window when supplied)
            b_clauses: list[str] = []
            b_params: list[Any] = []
            if project_id:
                b_clauses.append("project_id = ?")
                b_params.append(project_id)
            if from_iso:
                b_clauses.append("created_at >= ?")
                b_params.append(from_iso)
            if to_iso:
                b_clauses.append("created_at <= ?")
                b_params.append(to_iso)
            b_where = f"WHERE {' AND '.join(b_clauses)}" if b_clauses else ""
            status_counts = {
                r["status"]: int(r["cnt"])
                for r in conn.execute(
                    f"SELECT status, COUNT(*) AS cnt FROM feature_deliveries {b_where} GROUP BY status",
                    b_params,
                ).fetchall()
            }

            # Overall Token/Cost/Cache ledger across ALL runs (control_plane + chat_qa + planning_turn)
            r_clauses: list[str] = []
            r_params: list[Any] = []
            if project_id:
                r_clauses.append("project_id = ?")
                r_params.append(project_id)
            if from_iso:
                r_clauses.append("created_at >= ?")
                r_params.append(from_iso)
            if to_iso:
                r_clauses.append("created_at <= ?")
                r_params.append(to_iso)
            r_where = f"WHERE {' AND '.join(r_clauses)}" if r_clauses else ""
            ledger = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS total_runs,
                    COALESCE(SUM(COALESCE(input_tokens, 0)), 0) AS input_tokens,
                    COALESCE(SUM(COALESCE(output_tokens, 0)), 0) AS output_tokens,
                    COALESCE(SUM(COALESCE(total_tokens, COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0))), 0) AS total_tokens,
                    COALESCE(SUM(COALESCE(cached_input_tokens, 0)), 0) AS cached_input_tokens,
                    COALESCE(SUM(COALESCE(thinking_tokens, 0)), 0) AS thinking_tokens,
                    COALESCE(SUM(COALESCE(cost_usd, 0.0)), 0.0) AS total_cost_usd,
                    COALESCE(SUM(CASE WHEN run_kind IN ('chat_qa', 'planning_turn') THEN COALESCE(total_tokens, COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)) ELSE 0 END), 0) AS conversational_tokens,
                    SUM(CASE WHEN run_kind IN ('chat_qa', 'planning_turn') THEN 1 ELSE 0 END) AS conversational_runs
                  FROM runs
                  {r_where}
                """,
                r_params,
            ).fetchone()

        in_tok = int(ledger["input_tokens"] or 0)
        cached_tok = int(ledger["cached_input_tokens"] or 0)
        cache_hit_rate = round(cached_tok / in_tok, 4) if in_tok > 0 else None

        return {
            "ok": True,
            "scope": {"project_id": project_id, "from": from_iso, "to": to_iso},
            "north_star_kpis": {
                "verified_merged_features": verified_count,
                "cost_per_verified_feature_usd": (
                    round(total_verified_cost_usd / verified_count, 6) if verified_count > 0 else None
                ),
                "tokens_per_verified_feature": (
                    round(total_verified_tokens / verified_count, 1) if verified_count > 0 else None
                ),
                "time_to_verified_output_seconds": avg_ttvo_sec,
                "human_interventions_per_completed_feature": (
                    round(total_human_interventions / verified_count, 3) if verified_count > 0 else None
                ),
            },
            "totals": {
                "verified_deliveries_cost_usd": round(total_verified_cost_usd, 6),
                "verified_deliveries_tokens": total_verified_tokens,
                "verified_deliveries_human_interventions": total_human_interventions,
                "delivery_status_counts": {
                    "merged_verified": verified_count,
                    "exported": status_counts.get("exported", 0),
                    "in_progress": status_counts.get("in_progress", 0),
                    "abandoned": status_counts.get("abandoned", 0),
                },
                "all_runs_count": int(ledger["total_runs"] or 0),
                "all_runs_tokens": int(ledger["total_tokens"] or 0),
                "all_runs_input_tokens": in_tok,
                "all_runs_output_tokens": int(ledger["output_tokens"] or 0),
                "all_runs_cached_input_tokens": cached_tok,
                "all_runs_thinking_tokens": int(ledger["thinking_tokens"] or 0),
                "cache_hit_rate": cache_hit_rate,
                "conversational_runs_count": int(ledger["conversational_runs"] or 0),
                "conversational_runs_tokens": int(ledger["conversational_tokens"] or 0),
                "all_runs_cost_usd": round(float(ledger["total_cost_usd"] or 0.0), 6),
            },
        }
