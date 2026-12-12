#!/usr/bin/env python3
"""Zero-Token 3D Benchmark CLI (Space · Time · Energy) for SoftwareFactory projects.

Examples:
    python3 scripts/benchmark_3d.py --project bottradeforex-clone
    python3 scripts/benchmark_3d.py --project bottradeforex-clone --write-symbol-index --json
    python3 scripts/benchmark_3d.py --project bottradeforex-clone --url https://trade.mexxai.com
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

import factory_health  # noqa: E402
from control_plane.kaizen_benchmark import discover_opportunities, run_3d_benchmark  # noqa: E402


def _resolve_project_dir(sf_root: Path, project_arg: str) -> tuple[str, Path]:
    cand = Path(project_arg)
    if cand.is_dir():
        return cand.name, cand.resolve()
    manifest = factory_health.parse_factory_manifest(sf_root)
    projects = manifest.get("projects") or {}
    if project_arg in projects:
        rel = projects[project_arg].get("path") or ""
        p = (sf_root / rel).resolve()
        if p.is_dir():
            return project_arg, p
    for cat in ("products", "learning", "automation", "ai", "tools"):
        p = (sf_root / "projects" / cat / project_arg).resolve()
        if p.is_dir():
            return project_arg, p
    raise FileNotFoundError(f"Could not locate project '{project_arg}' under {sf_root}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SoftwareFactory Phase 10 Zero-Token 3D Benchmark (Space/Time/Energy)")
    parser.add_argument("--project", required=True, help="Project slug from factory.yaml or absolute directory path")
    parser.add_argument("--no-checks", action="store_true", help="Skip running typecheck/test subprocesses (pure static scan)")
    parser.add_argument("--lint", action="store_true", help="Also run project lint script")
    parser.add_argument("--build", action="store_true", help="Also run project build script")
    parser.add_argument("--url", default="", help="Optional HTTP URL to probe median TTFB & P95 latency")
    parser.add_argument("--verify-command", default="", help="Optional explicit verification command override")
    parser.add_argument("--write-symbol-index", action="store_true", help="Write/refresh project-os/symbol-index.json")
    parser.add_argument("--json", action="store_true", help="Emit raw JSON report")
    args = parser.parse_args(argv)

    slug, pdir = _resolve_project_dir(SF_ROOT, args.project)
    report = run_3d_benchmark(
        pdir,
        project_slug=slug,
        run_checks=not args.no_checks,
        run_lint=args.lint,
        run_build=args.build,
        benchmark_url=args.url.strip(),
        verify_command=args.verify_command.strip(),
        write_symbol_index=args.write_symbol_index,
    )
    opportunities = discover_opportunities(report, project_slug=slug)
    out = {**report, "opportunities": opportunities}

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    m = report["metrics"]
    print(f"=== SoftwareFactory 3D Benchmark: {slug} ({m.get('branch') or '-'} @ {(m.get('git_sha') or '-')[:8]}) ===")
    print(
        f"[SPACE]  files={m['source_files_count']}  effective_LOC={m['effective_loc']}  "
        f"dup_lines~={m['duplicate_lines_est']}  dead_exports={m['dead_export_candidates']}  "
        f"deps={m['dependency_count']}  bundle={m['bundle_size_kb']}KB (JS={m['client_js_kb']}KB, CSS={m['css_kb']}KB)"
    )
    print(
        f"[TIME]   typecheck={m['typecheck_ms']}ms  test={m['test_ms']}ms  "
        f"symbol_index={m['symbol_index_ms']}ms  http_p95={m['http_p95_ms']}ms  "
        f"perf_hotspots={m['perf_hotspots_count']}"
    )
    print(
        f"[ENERGY] context_tokens~={m['context_tokens_est']}  tests_passed={m['test_passed']}  "
        f"tests_failed={m['test_failed']}  type_errors={m['type_errors']}  "
        f"oversized_files={m['oversized_files_count']}"
    )
    print(
        f"[SCORES] space={m['space_score']}  time={m['time_score']}  "
        f"energy={m['energy_score']}  composite={m['composite_score']}"
    )
    print(f"\nTop ROI Opportunities ({len(opportunities)}):")
    for idx, opp in enumerate(opportunities[:8], start=1):
        print(
            f"  {idx}. [{opp['axis'].upper():6s}] ROI={opp['roi_score']:5.2f} "
            f"(+{opp['expected_gain_pct']}% / ~{opp['estimated_tokens']} tok) — {opp['title']}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
