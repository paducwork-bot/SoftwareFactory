#!/usr/bin/env python3
"""SoftwareFactory Phase 10C Daily GitHub Scout & Capability Slot Arena CLI.

Usage:
    python3 scripts/discover-github.py --slots              # Print Clean Capability Slot Matrix (1 Champion/Slot)
    python3 scripts/discover-github.py --daily --dry-run    # Discover & 2-track triage without cloning
    python3 scripts/discover-github.py --daily              # Full Daily Scout + Safety Audit + Head-to-Head Arena
    python3 scripts/discover-github.py --repo https://github.com/owner/repo --slot code-pruning-analysis
    python3 scripts/discover-github.py --prune              # Enforce Anti-Entropy slot cap & sweep sandbox
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

SF_ROOT = Path(os.environ.get("SF_ROOT") or Path(__file__).resolve().parent.parent)
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from control_plane.runtime import ControlPlaneRuntime  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SoftwareFactory Daily GitHub Scout & Capability Slot Arena")
    parser.add_argument("--daily", action="store_true", help="Run Daily GitHub Scout (2-Track Triage + Arena)")
    parser.add_argument("--dry-run", action="store_true", help="Discover & triage only without cloning/arena")
    parser.add_argument("--repo", default="", help="Evaluate a single GitHub URL or owner/repo")
    parser.add_argument("--slot", default="", help="Optional target Capability Slot key for --repo / --promote")
    parser.add_argument("--goal", default="", help="Find GitHub resources matching a natural-language goal")
    parser.add_argument("--blueprint", default="", help="Distill zero-disk Architectural Blueprint from a GitHub repo")
    parser.add_argument("--sync-starred", action="store_true", help="Sync authenticated GitHub user's starred repos")
    parser.add_argument("--promote", default="", help="Promote a candidate owner/repo into --slot")
    parser.add_argument("--install-wrapper", action="store_true", help="Install wrapper in WD_BLACK/System/Tools on --promote")
    parser.add_argument("--slots", action="store_true", help="Show the Clean Capability Slot Matrix")
    parser.add_argument("--prune", action="store_true", help="Run Anti-Entropy slot cap & sandbox janitor")
    parser.add_argument("--brief", action="store_true", help="Print compact Factory Tooling Brief for AI agents")
    parser.add_argument("--json", action="store_true", help="Output raw JSON")
    args = parser.parse_args(argv)

    rt = ControlPlaneRuntime(sf_root=SF_ROOT)
    try:
        rt.ensure_initialized()
        if args.brief:
            print(rt.scout.build_agent_tooling_brief())
            return 0
        if args.blueprint.strip():
            res = rt.scout.distill_repo_blueprint(args.blueprint.strip())
        elif args.goal.strip():
            res = rt.scout.discover_by_goal(args.goal.strip(), run_pre_audit=not args.dry_run)
        elif args.sync_starred:
            res = rt.scout.sync_user_starred_repos()
        elif args.promote.strip():
            res = rt.scout.promote_candidate(
                args.promote.strip(),
                slot_key=args.slot.strip(),
                install_wrapper=args.install_wrapper,
            )
        elif args.repo.strip():
            res = rt.scout.evaluate_manual_repo(
                args.repo.strip(),
                slot_key=args.slot.strip(),
                run_arena=not args.dry_run,
            )
        elif args.prune:
            res = rt.scout.enforce_anti_entropy_cleanup()
        elif args.daily:
            res = rt.scout.run_daily_scout(trigger_source="cli", dry_run=args.dry_run)
        else:
            res = rt.scout.get_scout_status()

        if args.json or not args.slots:
            print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
            return 0 if res.get("ok", True) else 1

        print("=== SoftwareFactory Capability Slot Matrix (Max 1 Primary + 1 Fallback per Slot) ===")
        for s in res.get("slot_matrix") or []:
            p = s.get("primary") or {}
            fbs = ", ".join(f["resource_id"] for f in (s.get("fallbacks") or [])) or "none"
            print(
                f"  [{s['axis_focus'].upper():6s}] {s['slot_key']:28s} | "
                f"CHAMPION: {p.get('resource_id', 'empty'):34s} (score={p.get('arena_score', 0):5.1f}) | "
                f"fallback: {fbs} | retired: {s.get('retired_count', 0)}"
            )
        return 0
    finally:
        rt.shutdown()


if __name__ == "__main__":
    sys.exit(main())
