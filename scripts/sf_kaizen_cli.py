#!/usr/bin/env python3
"""SoftwareFactory Autonomous Kaizen Governance & Budget CLI (P2.3).

Allows inspecting and configuring `merge_policy`, `daily_token_budget`, and
`max_cycles_per_day` in `factory.db` without hand-editing SQLite.
Setting tokens/cycles to 0 keeps operator-managed unlimited mode; setting positive
integers enforces hard daily ceilings.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

DEFAULT_DB_PATH = Path(
    os.environ.get("SF_FACTORY_DB")
    or "/Volumes/WD_BLACK/System/SoftwareFactory/factory.db"
)
SENSITIVE_AUTO_BRANCH_PROJECTS = frozenset({
    "factory",
    "onlydict",
    "language-extension",
    "bottradeforex-clone",
})
VALID_MERGE_POLICIES = frozenset({"auto_branch", "auto_merge_main", "manual"})


def _connect(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise FileNotFoundError(f"factory.db not found at {db_path}")
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def list_profiles(db_path: Path = DEFAULT_DB_PATH) -> list[dict]:
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT project_slug, enabled, merge_policy, daily_token_budget, max_cycles_per_day "
            "FROM kaizen_profiles ORDER BY project_slug"
        ).fetchall()
    return [dict(r) for r in rows]


def update_profile_budget(
    project_slug: str,
    *,
    tokens: int | None = None,
    cycles: int | None = None,
    merge_policy: str | None = None,
    enabled: int | None = None,
    allow_auto_merge_sensitive: bool = False,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict:
    slug = str(project_slug or "").strip()
    if not slug:
        raise ValueError("project_slug is required")
    if tokens is not None and int(tokens) < 0:
        raise ValueError("daily_token_budget must be >= 0 (0 = unlimited)")
    if cycles is not None and int(cycles) < 0:
        raise ValueError("max_cycles_per_day must be >= 0 (0 = unlimited)")
    if merge_policy is not None:
        mp = str(merge_policy).strip()
        if mp not in VALID_MERGE_POLICIES:
            raise ValueError(f"Invalid merge_policy {mp!r}; expected one of {sorted(VALID_MERGE_POLICIES)}")
        if mp == "auto_merge_main" and slug in SENSITIVE_AUTO_BRANCH_PROJECTS and not allow_auto_merge_sensitive:
            raise ValueError(
                f"Refusing auto_merge_main on sensitive project {slug!r} without --allow-auto-merge-sensitive"
            )
    if enabled is not None and int(enabled) not in (0, 1):
        raise ValueError("enabled must be 0 or 1")

    with _connect(db_path) as conn:
        cur = conn.execute(
            "SELECT project_slug, enabled, merge_policy, daily_token_budget, max_cycles_per_day "
            "FROM kaizen_profiles WHERE project_slug = ?",
            (slug,),
        ).fetchone()
        if not cur:
            raise ValueError(f"Project {slug!r} not found in kaizen_profiles")

        sets: list[str] = []
        vals: list[object] = []
        if tokens is not None:
            sets.append("daily_token_budget = ?")
            vals.append(int(tokens))
        if cycles is not None:
            sets.append("max_cycles_per_day = ?")
            vals.append(int(cycles))
        if merge_policy is not None:
            sets.append("merge_policy = ?")
            vals.append(str(merge_policy).strip())
        if enabled is not None:
            sets.append("enabled = ?")
            vals.append(int(enabled))
        if not sets:
            return dict(cur)
        vals.append(slug)
        conn.execute(f"UPDATE kaizen_profiles SET {', '.join(sets)} WHERE project_slug = ?", vals)
        conn.commit()
        updated = conn.execute(
            "SELECT project_slug, enabled, merge_policy, daily_token_budget, max_cycles_per_day "
            "FROM kaizen_profiles WHERE project_slug = ?",
            (slug,),
        ).fetchone()
        return dict(updated)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sf kaizen", description="SoftwareFactory Autonomous Kaizen Governance CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status", help="Show merge_policy and budget limits for all Kaizen profiles")
    p_st.add_argument("--json", action="store_true", dest="as_json")

    p_b = sub.add_parser("budget", help="Update optional daily token/cycle caps or merge_policy for a project")
    p_b.add_argument("project", help="Project slug (e.g. factory, bottradeforex-clone, language-extension)")
    p_b.add_argument("--tokens", type=int, default=None, help="Daily token cap (0 = unlimited / operator-managed)")
    p_b.add_argument("--cycles", type=int, default=None, help="Max cycles per day (0 = unlimited / operator-managed)")
    p_b.add_argument("--merge-policy", default=None, choices=sorted(VALID_MERGE_POLICIES))
    p_b.add_argument("--enable", action="store_true", help="Enable Kaizen for this project")
    p_b.add_argument("--disable", action="store_true", help="Disable Kaizen for this project")
    p_b.add_argument("--allow-auto-merge-sensitive", action="store_true", help="Override safety block for sensitive projects")

    sub.add_parser("feedback", help="Report findings, resource evidence and before/after metrics")
    sub.add_parser("workflows", help="Preview the audit rotation without starting a worker or writing to the DB")
    record = sub.add_parser("evaluate", help="Record a resource evaluation for an observed task and run")
    for name in ("task", "run", "resource"):
        record.add_argument(name)
    record.add_argument("decision", choices=["trial", "applied", "benefit", "failed", "rejected"])
    record.add_argument("--reason", required=True)

    args = parser.parse_args(argv)
    if args.cmd == "workflows":
        from contextlib import closing
        root = Path(__file__).resolve().parents[1]
        sys.path.insert(0, str(root / "dashboard"))
        from control_plane import factory_self_optimizer, kaizen_workflows
        from control_plane.autonomous_director import _live_repo_dirty_paths, _main_available
        with closing(sqlite3.connect(DEFAULT_DB_PATH.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            profile = conn.execute("SELECT merge_policy FROM kaizen_profiles WHERE project_slug='factory'").fetchone()
            isolated = bool(profile and profile[0] == "auto_merge_main")
            busy = set(_live_repo_dirty_paths(root)) if isolated else set()
            if isolated and ("<git-status-failed>" in busy or not _main_available(root)):
                print(json.dumps({"eligible": [], "reason": "main_unavailable"}))
                return 1
            available = factory_self_optimizer.workflow_paths(root, busy)
            plan = kaizen_workflows.plan(conn, available)
            active = {item["workflow"] for item in plan}
            excluded = {key: {"available_files": len(set(spec.paths).intersection(available)),
                              "busy_files": len(set(spec.paths).intersection(busy))}
                        for key, spec in kaizen_workflows.WORKFLOWS.items() if key not in active}
            print(json.dumps({"eligible": plan, "coverage": kaizen_workflows.coverage(conn),
                              "excluded_workflows": excluded},
                             ensure_ascii=False, indent=2))
        return 0
    if args.cmd in ("feedback", "evaluate"):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
        from control_plane import factory_self_optimizer, resource_feedback
        from control_plane.db import ControlPlaneDB
        db = ControlPlaneDB(db_path=DEFAULT_DB_PATH)
        try:
            if args.cmd == "evaluate":
                resource_feedback.evaluate(db, args.task, args.run, args.resource, args.decision, args.reason)
            with db.connection() as conn:
                result = {"resources": resource_feedback.effectiveness(conn, limit=500),
                          "reflection": factory_self_optimizer.report(conn),
                          "findings": [dict(r) for r in conn.execute("""
                            SELECT p.slug,r.finding_id,r.target_path,r.state,r.recurrence_count,r.verified_at
                            FROM director_remediations r JOIN findings f ON f.id=r.finding_id
                            JOIN projects_ref p USING(project_id)
                            WHERE f.status IN ('open','linked') AND p.status='active'""")]}
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        except (ValueError,sqlite3.Error) as exc:
            parser.error(str(exc))
        finally:
            db.close_all_connections()
    if args.cmd == "status":
        rows = list_profiles()
        if args.as_json:
            print(json.dumps({"ok": True, "profiles": rows}, indent=2, ensure_ascii=False))
        else:
            print(f"{'PROJECT':<24} {'ENABLED':<8} {'MERGE_POLICY':<16} {'TOKEN_CAP':<14} {'MAX_CYCLES'}")
            for r in rows:
                tcap = "unlimited (0)" if int(r["daily_token_budget"] or 0) == 0 else str(r["daily_token_budget"])
                ccap = "unlimited (0)" if int(r["max_cycles_per_day"] or 0) == 0 else str(r["max_cycles_per_day"])
                print(
                    f"{r['project_slug']:<24} {'on' if r['enabled'] else 'off':<8} "
                    f"{r['merge_policy']:<16} {tcap:<14} {ccap}"
                )
        return 0

    if args.cmd == "budget":
        en = 1 if args.enable else (0 if args.disable else None)
        try:
            row = update_profile_budget(
                args.project,
                tokens=args.tokens,
                cycles=args.cycles,
                merge_policy=args.merge_policy,
                enabled=en,
                allow_auto_merge_sensitive=bool(args.allow_auto_merge_sensitive),
            )
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        print(
            f"✅ Updated {row['project_slug']}: enabled={'on' if row['enabled'] else 'off'}, "
            f"merge_policy={row['merge_policy']}, daily_token_budget={row['daily_token_budget']}, "
            f"max_cycles_per_day={row['max_cycles_per_day']}"
        )
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
