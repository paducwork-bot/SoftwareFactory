"""Phase 4 Multi-Run DAG Orchestrator & Resource-Aware Parallel Dispatcher (v4.0.1).

Coordinates independent Work Items across features with:
  - Acyclic `work_item_dependencies` DAG (cycle detection on insert -> `CycleDetectedError`)
  - Readiness evaluation (`finish_to_start` and `artifact` dependencies)
  - File-ownership overlap detection across `repairPaths` (blocks parallel write conflicts!)
  - Resource-aware scheduling: defers routine/proactive items (`schedule`, `event`) whenever
    `ram_pressure_level != 'normal'` (physical RAM <= 4 GB or explicit warn policy).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from .contracts import (
    CycleDetectedError,
    DiskHeadroomMode,
    ExecutionProfile,
    WorkItemStatus,
    utc_now_iso,
)
from .db import ControlPlaneDB
from .path_policy import match_glob_or_prefix
from .resource_governor import ResourceGovernor


def _norm_prefix(p: str) -> str:
    s = (p or "").strip()
    while s.startswith("./"):
        s = s[2:]
    return s.rstrip("/")


def _static_glob_root(p: str) -> str:
    """Return the leading non-wildcard directory prefix of a glob/path."""
    parts = [seg for seg in _norm_prefix(p).split("/") if seg]
    static: list[str] = []
    for seg in parts:
        if any(ch in seg for ch in ("*", "?", "[")):
            break
        static.append(seg)
    return "/".join(static)


def paths_overlap(paths_a: list[str], paths_b: list[str]) -> list[tuple[str, str]]:
    """Return pairs of overlapping path specs between two write Work Items' repairPaths."""
    overlaps: list[tuple[str, str]] = []
    for pa in paths_a:
        na = _norm_prefix(pa)
        if not na:
            continue
        has_wild_a = any(ch in na for ch in ("*", "?", "["))
        root_a = _static_glob_root(na)
        for pb in paths_b:
            nb = _norm_prefix(pb)
            if not nb:
                continue
            has_wild_b = any(ch in nb for ch in ("*", "?", "["))
            root_b = _static_glob_root(nb)
            wild_root_overlap = (
                (has_wild_a or has_wild_b)
                and (
                    not root_a
                    or not root_b
                    or root_a == root_b
                    or root_a.startswith(root_b + "/")
                    or root_b.startswith(root_a + "/")
                )
            )
            if (
                na == nb
                or na.startswith(nb + "/")
                or nb.startswith(na + "/")
                or match_glob_or_prefix(na, pb)
                or match_glob_or_prefix(nb, pa)
                or wild_root_overlap
            ):
                overlaps.append((pa, pb))
    return overlaps


def _load_feature_repair_paths(project_dir: Path | str, feature_id: str | None) -> list[str]:
    if not feature_id:
        return ["*"]  # Project-wide write conservatively conflicts with other writes in same project
    spec_p = Path(project_dir) / "project-os" / "verification" / "features" / f"{feature_id}.json"
    if not spec_p.is_file():
        return [f"__feature__:{feature_id}"]
    try:
        spec = json.loads(spec_p.read_text(encoding="utf-8"))
        paths = spec.get("repairPaths") or []
        return list(paths) if paths else [f"__feature__:{feature_id}"]
    except (OSError, json.JSONDecodeError):
        return [f"__feature__:{feature_id}"]


class DAGOrchestrator:
    """Manages `work_item_dependencies` DAG & conflict-free parallel dispatch planning."""

    def __init__(self, db: ControlPlaneDB, governor: ResourceGovernor) -> None:
        self.db = db
        self.governor = governor

    def add_dependency(
        self,
        *,
        work_item_id: str,
        depends_on_work_item_id: str,
        dependency_type: str = "finish_to_start",
    ) -> dict[str, Any]:
        """Add a directed dependency `work_item_id -> depends_on_work_item_id`, rejecting cycles."""
        if dependency_type not in ("finish_to_start", "artifact"):
            raise ValueError(f"Invalid dependency_type: {dependency_type!r}")
        if work_item_id == depends_on_work_item_id:
            raise CycleDetectedError(f"Self-dependency cycle rejected: {work_item_id}")

        now = utc_now_iso()
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            # Verify both work items exist
            for wid in (work_item_id, depends_on_work_item_id):
                if not conn.execute("SELECT 1 FROM work_items WHERE id = ?", (wid,)).fetchone():
                    raise ValueError(f"Work item not found: {wid}")

            # Cycle check: if `work_item_id` is reachable from `depends_on_work_item_id`, adding edge closes a cycle!
            edges = conn.execute(
                "SELECT work_item_id, depends_on_work_item_id FROM work_item_dependencies"
            ).fetchall()
            adj: dict[str, list[str]] = {}
            for r in edges:
                adj.setdefault(r["work_item_id"], []).append(r["depends_on_work_item_id"])

            visited: set[str] = set()
            stack = [depends_on_work_item_id]
            while stack:
                cur = stack.pop()
                if cur == work_item_id:
                    raise CycleDetectedError(
                        f"Adding dependency {work_item_id} -> {depends_on_work_item_id} would form a cycle"
                    )
                if cur in visited:
                    continue
                visited.add(cur)
                stack.extend(adj.get(cur, []))

            conn.execute(
                """
                INSERT OR REPLACE INTO work_item_dependencies(
                    work_item_id, depends_on_work_item_id, dependency_type, created_at
                ) VALUES (?, ?, ?, ?)
                """,
                (work_item_id, depends_on_work_item_id, dependency_type, now),
            )
            row = conn.execute(
                """
                SELECT * FROM work_item_dependencies
                 WHERE work_item_id = ? AND depends_on_work_item_id = ?
                """,
                (work_item_id, depends_on_work_item_id),
            ).fetchone()
            return dict(row)

    def is_work_item_ready(self, work_item_id: str) -> tuple[bool, list[str]]:
        """Return `(is_ready, unmet_dependency_ids)` for `work_item_id`."""
        with self.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT d.depends_on_work_item_id, d.dependency_type, w.status, w.integration_status
                  FROM work_item_dependencies d
                  JOIN work_items w ON w.id = d.depends_on_work_item_id
                 WHERE d.work_item_id = ?
                """,
                (work_item_id,),
            ).fetchall()

        unmet: list[str] = []
        for r in rows:
            if r["status"] != WorkItemStatus.DONE.value:
                unmet.append(r["depends_on_work_item_id"])
            elif r["dependency_type"] == "artifact" and r["integration_status"] not in (
                "merged",
                "exported",
                "not_applicable",
            ):
                unmet.append(r["depends_on_work_item_id"])
        return len(unmet) == 0, unmet

    def _batch_unmet_dependencies(self, conn: Any, item_ids: list[str]) -> dict[str, list[str]]:
        """Evaluate unmet dependencies for many work items in ONE batched query (eliminates N+1)."""
        if not item_ids:
            return {}
        unmet_map: dict[str, list[str]] = {wid: [] for wid in item_ids}
        for i in range(0, len(item_ids), 400):
            chunk = item_ids[i : i + 400]
            ph = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"""
                SELECT d.work_item_id, d.depends_on_work_item_id, d.dependency_type, w.status, w.integration_status
                  FROM work_item_dependencies d
                  JOIN work_items w ON w.id = d.depends_on_work_item_id
                 WHERE d.work_item_id IN ({ph})
                """,
                chunk,
            ).fetchall()
            for r in rows:
                wid = r["work_item_id"]
                if r["status"] != WorkItemStatus.DONE.value:
                    unmet_map.setdefault(wid, []).append(r["depends_on_work_item_id"])
                elif r["dependency_type"] == "artifact" and r["integration_status"] not in (
                    "merged",
                    "exported",
                    "not_applicable",
                ):
                    unmet_map.setdefault(wid, []).append(r["depends_on_work_item_id"])
        return unmet_map

    def get_dag(self, *, project_id: str | None = None) -> dict[str, Any]:
        with self.db.connection() as conn:
            if project_id:
                nodes = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM work_items WHERE project_id = ? AND archived_at IS NULL ORDER BY created_at ASC",
                        (project_id,),
                    ).fetchall()
                ]
            else:
                nodes = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM work_items WHERE archived_at IS NULL ORDER BY created_at ASC"
                    ).fetchall()
                ]
            node_ids = {n["id"] for n in nodes}
            edges = [
                dict(r)
                for r in conn.execute("SELECT * FROM work_item_dependencies ORDER BY created_at ASC").fetchall()
                if r["work_item_id"] in node_ids and r["depends_on_work_item_id"] in node_ids
            ]
            todo_ids = [n["id"] for n in nodes if n["status"] == WorkItemStatus.TODO.value]
            unmet_map = self._batch_unmet_dependencies(conn, todo_ids)

        ready_ids: list[str] = []
        waiting_by_deps: dict[str, list[str]] = {}
        for tid in todo_ids:
            unmet = unmet_map.get(tid) or []
            if not unmet:
                ready_ids.append(tid)
            else:
                waiting_by_deps[tid] = unmet

        return {
            "ok": True,
            "nodes": nodes,
            "edges": edges,
            "ready_work_item_ids": ready_ids,
            "waiting_by_deps": waiting_by_deps,
        }

    def plan_parallel_dispatch(
        self,
        *,
        project_id: str | None = None,
        feature_paths_resolver: Callable[[str, str | None], list[str]] | None = None,
        resource_eval: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Compute conflict-free, DAG-ready, critical-path prioritized batch of Work Items safe to run in parallel."""
        with self.db.connection() as conn:
            proj_paths = {
                r["project_id"]: r["canonical_path"]
                for r in conn.execute("SELECT project_id, canonical_path FROM projects_ref").fetchall()
            }
            active_items = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM work_items WHERE status = 'in_progress' AND archived_at IS NULL"
                ).fetchall()
            ]
            if project_id:
                todo_items = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM work_items WHERE project_id = ? AND status = 'todo' AND archived_at IS NULL ORDER BY created_at ASC",
                        (project_id,),
                    ).fetchall()
                ]
            else:
                todo_items = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM work_items WHERE status = 'todo' AND archived_at IS NULL ORDER BY created_at ASC"
                    ).fetchall()
                ]
            unmet_map = self._batch_unmet_dependencies(conn, [w["id"] for w in todo_items])
            # Count downstream fan-out so critical-path blockers dispatch ahead of leaf tasks
            fanout_rows = conn.execute(
                "SELECT depends_on_work_item_id, COUNT(*) AS cnt FROM work_item_dependencies GROUP BY depends_on_work_item_id"
            ).fetchall()
            fanout = {r["depends_on_work_item_id"]: int(r["cnt"]) for r in fanout_rows}

        # Critical-path ordering: higher downstream fanout first, then FIFO created_at
        todo_items.sort(key=lambda w: (-fanout.get(w["id"], 0), str(w.get("created_at") or "")))

        gov = resource_eval or self.governor.evaluate(active_agent_runs=len(active_items), persist=False)
        pressure = str(gov.get("ram_pressure_level") or "normal")
        has_bg_admitted = (
            "admitted_background_concurrency" in gov
            and gov.get("admitted_background_concurrency") is not None
        )
        raw_global = gov.get("admitted_concurrency")
        raw_bg = gov.get("admitted_background_concurrency") if has_bg_admitted else raw_global

        if pressure == "critical":
            unlimited = False
            admitted: int | None = (
                0
                if raw_bg is None or (isinstance(raw_bg, int) and raw_bg < 0)
                else max(0, int(raw_bg))
            )
            if isinstance(raw_global, int) and raw_global >= 0:
                admitted = min(admitted, raw_global)
        elif has_bg_admitted:
            bg_int = int(raw_bg)
            if bg_int < 0:
                unlimited = True
                admitted = None
            else:
                unlimited = False
                admitted = max(0, bg_int)
            if isinstance(raw_global, int) and raw_global >= 0:
                unlimited = False
                admitted = raw_global if admitted is None else min(admitted, raw_global)
        else:
            # Backward-compatible fallback for minimal/legacy resource_eval dicts
            unlimited = bool(gov.get("unlimited_concurrency")) or raw_global is None or (
                isinstance(raw_global, int) and raw_global < 0
            )
            admitted = None if unlimited else max(0, int(raw_global))

        has_bg_active = (
            "active_background_slots" in gov
            and gov.get("active_background_slots") is not None
        )
        gov_bg_active = (
            max(0, int(gov["active_background_slots"]))
            if has_bg_active
            else max(0, int(gov.get("active_slots") or 0))
        )
        effective_active = max(len(active_items), gov_bg_active)
        slots: int | None = None if unlimited else max(0, int(admitted or 0) - effective_active)
        if isinstance(raw_global, int) and raw_global >= 0 and "active_slots" in gov and gov.get("active_slots") is not None:
            global_free = max(0, raw_global - max(len(active_items), int(gov["active_slots"])))
            slots = global_free if slots is None else min(slots, global_free)
        heavy = list(gov.get("heavy_workloads") or [])
        defer_proactive = pressure != "normal"

        def _paths_for(wi: dict[str, Any]) -> list[str]:
            if feature_paths_resolver is not None:
                return feature_paths_resolver(wi["project_id"], wi.get("feature_id"))
            pdir = proj_paths.get(wi["project_id"], "")
            return _load_feature_repair_paths(pdir, wi.get("feature_id")) if pdir else []

        # Track active write path footprints per project_id
        active_write_paths: dict[str, list[tuple[str, list[str]]]] = {}
        for act in active_items:
            if act["execution_profile"] in (ExecutionProfile.FIX.value, ExecutionProfile.BUILD.value):
                active_write_paths.setdefault(act["project_id"], []).append((act["id"], _paths_for(act)))

        dispatchable: list[dict[str, Any]] = []
        blocked_by_deps: list[dict[str, Any]] = []
        deferred_resource: list[dict[str, Any]] = []
        blocked_by_path_conflict: list[dict[str, Any]] = []

        for wi in todo_items:
            # 1) Batched DAG dependency check (zero N+1 queries)
            unmet = unmet_map.get(wi["id"]) or []
            if unmet:
                blocked_by_deps.append({"work_item_id": wi["id"], "unmet_dependencies": unmet})
                continue

            # 2) Resource-aware scheduling: defer scheduled/event proactive runs when host is under pressure!
            if defer_proactive and wi.get("origin_surface") in ("schedule", "event"):
                deferred_resource.append({
                    "work_item_id": wi["id"],
                    "reason": f"pressure={pressure}, heavy={heavy}",
                })
                continue

            if slots is not None and slots <= 0:
                deferred_resource.append({
                    "work_item_id": wi["id"],
                    "reason": f"concurrency_slots_exhausted (admitted={admitted}, active={effective_active})",
                })
                continue

            # 3) File-ownership overlap check for parallel write Work Items in the same project
            is_write = wi["execution_profile"] in (ExecutionProfile.FIX.value, ExecutionProfile.BUILD.value)
            if is_write:
                cand_paths = _paths_for(wi)
                conflict_owner = None
                conflict_pairs: list[tuple[str, str]] = []
                for owner_id, owner_paths in active_write_paths.get(wi["project_id"], []):
                    ov = paths_overlap(cand_paths, owner_paths)
                    if ov:
                        conflict_owner = owner_id
                        conflict_pairs = ov
                        break
                if conflict_owner is not None:
                    blocked_by_path_conflict.append({
                        "work_item_id": wi["id"],
                        "conflicts_with": conflict_owner,
                        "overlapping_paths": conflict_pairs,
                    })
                    continue
                active_write_paths.setdefault(wi["project_id"], []).append((wi["id"], cand_paths))

            dispatchable.append(wi)
            if slots is not None:
                slots -= 1

        return {
            "ok": True,
            "governor": gov,
            "admitted_concurrency": admitted,
            "admitted_background_concurrency": admitted,
            "active_count": effective_active,
            "active_background_count": effective_active,
            "dispatchable": dispatchable,
            "blocked_by_deps": blocked_by_deps,
            "deferred_resource": deferred_resource,
            "blocked_by_path_conflict": blocked_by_path_conflict,
        }
