"""Phase 10A 3D Pareto Frontier Ratchet Evaluator (Anti-Goodhart & Anti-Oscillation).

Ensures autonomous optimization cycles only ratchet forward:
  1. Hard Invariant Gate: Immutable Verification Harness must be intact, ZERO new test
     failures, ZERO dropped test count, ZERO new type/lint errors.
  2. Target-Axis Minimum Gain Gate: Prevents token-wasting diminishing-returns churn by
     requiring >= `min_improvement_pct` gain on the targeted axis (`space`, `time`, or `energy`).
  3. Cross-Axis Non-Degradation Gate: Prevents oscillation (e.g., speed pass bloating LOC
     past tolerance, or space pass slowing latency past tolerance).
"""

from __future__ import annotations

from typing import Any

DEFAULT_TOLERANCES: dict[str, float] = {
    "max_space_regression_pct": 8.0,
    "max_time_regression_pct": 5.0,
    "max_energy_regression_pct": 5.0,
}


def comparable_duplicate_baseline(baseline: dict[str, Any], candidate: dict[str, Any]) -> int | None:
    """Persisted snapshots carry the counting version in metrics_detail, raw reports at top level."""
    def version(metrics: dict[str, Any]) -> int:
        details = metrics.get("metrics_detail") or {}
        return metrics.get("duplicate_lines_version") or details.get("duplicate_lines_version", 1)

    return baseline.get("duplicate_lines_est") if version(baseline) == version(candidate) else None


def _pct_improvement(
    base_val: Any,
    cand_val: Any,
    *,
    lower_is_better: bool = True,
    min_abs_delta: float = 0.0,
) -> float | None:
    if base_val is None or cand_val is None:
        return None
    try:
        b = float(base_val)
        c = float(cand_val)
    except (TypeError, ValueError):
        return None
    if b <= 0:
        if lower_is_better and b == 0 and c > 0:
            # Introduced errors/bloat from zero -> penalize strongly
            return -100.0
        return None
    if min_abs_delta > 0 and abs(c - b) < min_abs_delta:
        return 0.0
    if lower_is_better:
        return round(((b - c) / b) * 100.0, 2)
    return round(((c - b) / b) * 100.0, 2)


def _weighted_axis_gain(components: list[tuple[float, float | None]]) -> float:
    num = 0.0
    den = 0.0
    for weight, val in components:
        if val is not None:
            num += weight * val
            den += weight
    if den <= 0:
        return 0.0
    return round(num / den, 2)


def evaluate_pareto_ratchet(
    baseline: dict[str, Any],
    candidate: dict[str, Any],
    *,
    target_axis: str,
    tolerances: dict[str, Any] | None = None,
    min_improvement_pct: float = 3.0,
    immutable_guard: dict[str, Any] | None = None,
    opportunity_mode: str = "metric_3d",
) -> dict[str, Any]:
    """Evaluate whether a candidate 3D snapshot strictly Pareto-improves over the frontier baseline.

    Modes:
      - `metric_3d` (default): Requires `target_gain >= min_improvement_pct` + zero invariant failures + zero cross-axis regression.
      - `reliability_upgrade`: Used for Factory self-optimization & bug/workflow hardening cycles; enforces ALL
        hard invariants (Immutable Harness, 0 failing tests, no dropped tests, no new type/lint errors) and
        cross-axis non-degradation tolerances without rejecting valid bugfixes for not shrinking LOC by 3%.
    """
    axis = str(target_axis or "space").strip().lower()
    if axis not in ("space", "time", "energy"):
        raise ValueError(f"Unsupported target_axis: {target_axis!r}")
    mode = str(opportunity_mode or "metric_3d").strip().lower()
    if mode not in ("metric_3d", "reliability_upgrade"):
        mode = "metric_3d"

    tol = {**DEFAULT_TOLERANCES, **(tolerances or {})}
    reasons: list[str] = []

    # ── Gate 1: Immutable Verification Harness (Anti-Goodhart) ────────────────
    if immutable_guard is not None and not bool(immutable_guard.get("ok")):
        viols = immutable_guard.get("violations") or []
        summary_v = "; ".join(str(v.get("message") or v.get("code") or "") for v in viols[:3])
        return {
            "accepted": False,
            "verdict": "invariant_failed",
            "target_axis": axis,
            "target_gain_pct": 0.0,
            "min_improvement_pct": float(min_improvement_pct),
            "axis_gains_pct": {"space": 0.0, "time": 0.0, "energy": 0.0},
            "deltas": {},
            "reasons": [f"Immutable verification harness violation: {summary_v or 'failed'}"],
        }

    # ── Gate 2: Functional & Static Correctness Invariants ────────────────────
    base_passed = int(baseline.get("test_passed") or 0)
    cand_passed = int(candidate.get("test_passed") or 0)
    cand_failed = int(candidate.get("test_failed") or 0)
    base_type_err = int(baseline.get("type_errors") or 0)
    cand_type_err = int(candidate.get("type_errors") or 0)
    base_lint_err = int(baseline.get("lint_errors") or 0)
    cand_lint_err = int(candidate.get("lint_errors") or 0)

    invariant_failures: list[str] = []
    if cand_failed > 0:
        invariant_failures.append(f"Candidate has {cand_failed} failing test(s) (must be 0)")
    if base_passed > 0 and cand_passed < base_passed:
        invariant_failures.append(
            f"Passing test count dropped from {base_passed} to {cand_passed} (possible skipped/deleted tests)"
        )
    if cand_type_err > base_type_err:
        invariant_failures.append(f"Type errors regressed from {base_type_err} to {cand_type_err}")
    if cand_lint_err > base_lint_err:
        invariant_failures.append(f"Lint errors regressed from {base_lint_err} to {cand_lint_err}")

    # Compute exact per-metric % deltas (positive = improvement, negative = regression)
    # In `reliability_upgrade` mode, tiny absolute line/token additions (e.g. a 1–40 line bugfix guard)
    # should not trip percentage bloat thresholds on small repos, while real large bloat is still caught.
    loc_min_delta = 40.0 if mode == "reliability_upgrade" else 0.0
    ctx_min_delta = 500.0 if mode == "reliability_upgrade" else 0.0
    deltas = {
        "effective_loc_pct": _pct_improvement(baseline.get("effective_loc"), candidate.get("effective_loc"), min_abs_delta=loc_min_delta),
        "bundle_size_kb_pct": _pct_improvement(baseline.get("bundle_size_kb"), candidate.get("bundle_size_kb")),
        "duplicate_lines_pct": _pct_improvement(comparable_duplicate_baseline(baseline, candidate), candidate.get("duplicate_lines_est")),
        "dead_exports_pct": _pct_improvement(baseline.get("dead_export_candidates"), candidate.get("dead_export_candidates")),
        "dependency_count_pct": _pct_improvement(baseline.get("dependency_count"), candidate.get("dependency_count")),
        "http_p95_ms_pct": _pct_improvement(baseline.get("http_p95_ms"), candidate.get("http_p95_ms"), min_abs_delta=5.0),
        "http_ttfb_ms_pct": _pct_improvement(baseline.get("http_ttfb_ms"), candidate.get("http_ttfb_ms"), min_abs_delta=5.0),
        "test_ms_pct": _pct_improvement(baseline.get("test_ms"), candidate.get("test_ms"), min_abs_delta=150.0),
        "typecheck_ms_pct": _pct_improvement(baseline.get("typecheck_ms"), candidate.get("typecheck_ms"), min_abs_delta=150.0),
        "perf_hotspots_pct": _pct_improvement(baseline.get("perf_hotspots_count"), candidate.get("perf_hotspots_count")),
        "context_tokens_pct": _pct_improvement(baseline.get("context_tokens_est"), candidate.get("context_tokens_est"), min_abs_delta=ctx_min_delta),
        "oversized_files_pct": _pct_improvement(baseline.get("oversized_files_count"), candidate.get("oversized_files_count")),
        "lint_errors_pct": _pct_improvement(baseline.get("lint_errors"), candidate.get("lint_errors")),
        "type_errors_pct": _pct_improvement(baseline.get("type_errors"), candidate.get("type_errors")),
        "cache_hit_rate_pct": _pct_improvement(baseline.get("cache_hit_rate"), candidate.get("cache_hit_rate"), lower_is_better=False),
    }

    axis_gains = {
        "space": _weighted_axis_gain([
            (0.45, deltas["effective_loc_pct"]),
            (0.25, deltas["bundle_size_kb_pct"]),
            (0.15, deltas["duplicate_lines_pct"]),
            (0.10, deltas["dead_exports_pct"]),
            (0.05, deltas["dependency_count_pct"]),
        ]),
        "time": _weighted_axis_gain([
            (0.35, deltas["http_p95_ms_pct"]),
            (0.20, deltas["http_ttfb_ms_pct"]),
            (0.20, deltas["test_ms_pct"]),
            (0.15, deltas["typecheck_ms_pct"]),
            (0.10, deltas["perf_hotspots_pct"]),
        ]),
        "energy": _weighted_axis_gain([
            (0.45, deltas["context_tokens_pct"]),
            (0.20, deltas["oversized_files_pct"]),
            (0.15, deltas["lint_errors_pct"]),
            (0.10, deltas["type_errors_pct"]),
            (0.10, deltas["cache_hit_rate_pct"]),
        ]),
    }

    target_gain = axis_gains[axis]

    if invariant_failures:
        return {
            "accepted": False,
            "verdict": "invariant_failed",
            "target_axis": axis,
            "target_gain_pct": target_gain,
            "min_improvement_pct": float(min_improvement_pct),
            "axis_gains_pct": axis_gains,
            "deltas": deltas,
            "reasons": invariant_failures,
        }

    # ── Gate 3: Target-Axis Minimum Gain (Anti-Diminishing-Returns) ───────────
    min_req = float(min_improvement_pct)
    if mode == "metric_3d" and target_gain < min_req:
        reasons.append(
            f"Target axis '{axis}' gain ({target_gain:+.2f}%) is below minimum ratchet threshold (+{min_req:.2f}%)"
        )
        return {
            "accepted": False,
            "verdict": "insufficient_gain",
            "target_axis": axis,
            "target_gain_pct": target_gain,
            "min_improvement_pct": min_req,
            "axis_gains_pct": axis_gains,
            "deltas": deltas,
            "reasons": reasons,
        }

    # ── Gate 4: Cross-Axis Non-Degradation (Anti-Oscillation) ─────────────────
    tol_map = {
        "space": abs(float(tol.get("max_space_regression_pct", 8.0))),
        "time": abs(float(tol.get("max_time_regression_pct", 5.0))),
        "energy": abs(float(tol.get("max_energy_regression_pct", 5.0))),
    }
    # In `reliability_upgrade` mode, adding defensive checks/hardening naturally adds modest LOC/context
    # without deleting existing code — keep strict 0-test-failure & immutable guards while allowing up to 12% LOC/context headroom.
    if mode == "reliability_upgrade":
        tol_map["space"] = max(tol_map["space"], 12.0)
        tol_map["energy"] = max(tol_map["energy"], 12.0)
    regressions: list[str] = []
    for other_axis in ("space", "time", "energy"):
        if mode == "metric_3d" and other_axis == axis:
            continue
        other_gain = axis_gains[other_axis]
        # Dampen single-sample wall-clock `test_ms` CPU jitter on shared host when evaluating `time`:
        # - In `reliability_upgrade` mode (where invariants already passed with 0 test failures), always exclude
        #   noisy single-sample `test_ms` whenever HTTP latency is healthy (real HTTP/typecheck/hotspot regressions still fail!).
        # - In `metric_3d` mode (non-target `time`), dampen `test_ms` only when both HTTP latency and static hotspots are healthy.
        if other_axis == "time" and (mode == "reliability_upgrade" or axis != "time"):
            http_ok = (deltas["http_p95_ms_pct"] is None or deltas["http_p95_ms_pct"] >= -tol_map["time"]) and (
                deltas["http_ttfb_ms_pct"] is None or deltas["http_ttfb_ms_pct"] >= -tol_map["time"]
            )
            hotspots_ok = deltas["perf_hotspots_pct"] is None or deltas["perf_hotspots_pct"] >= 0.0
            if http_ok and (mode == "reliability_upgrade" or hotspots_ok):
                other_gain = _weighted_axis_gain([
                    (0.35, deltas["http_p95_ms_pct"]),
                    (0.20, deltas["http_ttfb_ms_pct"]),
                    (0.15, deltas["typecheck_ms_pct"]),
                    (0.10, deltas["perf_hotspots_pct"]),
                ])
        max_reg = tol_map[other_axis]
        if other_gain < -max_reg:
            axis_label = "Axis" if other_axis == axis else "Non-target axis"
            regressions.append(
                f"{axis_label} '{other_axis}' regressed {other_gain:.2f}% (exceeds max tolerance -{max_reg:.2f}%)"
            )

    if regressions:
        return {
            "accepted": False,
            "verdict": "cross_axis_regression",
            "target_axis": axis,
            "target_gain_pct": target_gain,
            "min_improvement_pct": min_req,
            "axis_gains_pct": axis_gains,
            "deltas": deltas,
            "reasons": regressions,
        }

    if mode == "reliability_upgrade":
        reasons.append(
            f"Reliability & Workflow Upgrade PASSED invariants (tests={cand_passed} passed, 0 failed), "
            f"zero cross-axis regression breaches (3D delta {axis}={target_gain:+.2f}%); gated by Adversarial Council"
        )
        return {
            "accepted": True,
            "verdict": "reliability_verified",
            "target_axis": axis,
            "target_gain_pct": target_gain,
            "min_improvement_pct": min_req,
            "axis_gains_pct": axis_gains,
            "deltas": deltas,
            "reasons": reasons,
        }

    reasons.append(
        f"Pareto Ratchet PASSED on '{axis}' ({target_gain:+.2f}% >= +{min_req:.2f}%), "
        f"invariants intact (tests={cand_passed} passed, 0 failed), zero cross-axis tolerance breaches"
    )
    return {
        "accepted": True,
        "verdict": "pareto_improved",
        "target_axis": axis,
        "target_gain_pct": target_gain,
        "min_improvement_pct": min_req,
        "axis_gains_pct": axis_gains,
        "deltas": deltas,
        "reasons": reasons,
    }
