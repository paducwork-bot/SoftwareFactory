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

_INFRA_EXIT_CODES = frozenset({124, 127})
_CANONICAL_STATUSES = frozenset({"passed", "failed", "skipped", "unavailable"})


def _extract_checks(snapshot: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if not isinstance(snapshot, dict):
        return {}
    for container_key in ("metrics_detail", "details"):
        container = snapshot.get(container_key)
        if isinstance(container, dict):
            checks = container.get("checks")
            if isinstance(checks, dict):
                return {str(k): v for k, v in checks.items() if isinstance(v, dict)}
    return {}


def _parse_int_metric(snapshot: dict[str, Any], key: str) -> tuple[bool, int | None]:
    if not isinstance(snapshot, dict) or key not in snapshot:
        return False, None
    val = snapshot.get(key)
    if val is None or isinstance(val, bool):
        return False, None
    try:
        return True, int(val)
    except (TypeError, ValueError):
        return False, None


def _parse_returncode(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _extract_check_meta(snapshot: dict[str, Any], check_name: str) -> tuple[str | None, int | None, bool]:
    status: str | None = None
    rc: int | None = None
    infra = False

    if isinstance(snapshot, dict):
        raw_status = snapshot.get(f"{check_name}_status")
        if isinstance(raw_status, str) and raw_status.strip():
            status = raw_status.strip().lower()
        rc = _parse_returncode(snapshot.get(f"{check_name}_returncode"))

    checks = _extract_checks(snapshot)
    lookup_keys = ("test", "verify_command") if check_name == "test" else (check_name,)
    for key in lookup_keys:
        entry = checks.get(key)
        if not isinstance(entry, dict):
            continue
        if status is None:
            raw_s = entry.get("status")
            if isinstance(raw_s, str) and raw_s.strip():
                status = raw_s.strip().lower()
        if rc is None:
            rc = _parse_returncode(entry.get("returncode"))
        if bool(entry.get("infra_error")):
            infra = True

    if rc in _INFRA_EXIT_CODES:
        infra = True
    return status, rc, infra


def _format_infra_reason(check_name: str, rc: int | None) -> str:
    if rc == 124:
        return f"Infrastructure error during '{check_name}' check (exit code 124: timeout)"
    if rc == 127:
        return f"Infrastructure error during '{check_name}' check (exit code 127: command not found / execution error)"
    return f"Infrastructure error during '{check_name}' check (exit code {rc})"


def _detect_candidate_infra_errors(candidate: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    seen_checks: set[tuple[str, int | None]] = set()

    for cname in ("test", "typecheck", "lint", "build"):
        _, rc, infra = _extract_check_meta(candidate, cname)
        if infra or (rc in _INFRA_EXIT_CODES):
            sig = (cname, rc)
            if sig not in seen_checks:
                seen_checks.add(sig)
                reasons.append(_format_infra_reason(cname, rc))

    checks = _extract_checks(candidate)
    for cname, cdata in checks.items():
        if cname in ("test", "typecheck", "lint", "build"):
            continue
        rc = _parse_returncode(cdata.get("returncode"))
        if bool(cdata.get("infra_error")) or (rc in _INFRA_EXIT_CODES):
            # Avoid duplicating the same exit code already reported via canonical 'test'
            if cname == "verify_command" and ("test", rc) in seen_checks:
                continue
            sig = (cname, rc)
            if sig not in seen_checks:
                seen_checks.add(sig)
                reasons.append(_format_infra_reason(cname, rc))

    top_infra = bool(candidate.get("infra_error")) if isinstance(candidate, dict) else False
    detail_infra = False
    if isinstance(candidate, dict):
        for container_key in ("metrics_detail", "details"):
            container = candidate.get(container_key)
            if isinstance(container, dict) and bool(container.get("infra_error")):
                detail_infra = True

    if (top_infra or detail_infra) and not reasons:
        reasons.append("Infrastructure error reported by benchmark (exit code 124/127)")
    return reasons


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
            "infra_error": False,
            "target_axis": axis,
            "target_gain_pct": 0.0,
            "min_improvement_pct": float(min_improvement_pct),
            "axis_gains_pct": {"space": 0.0, "time": 0.0, "energy": 0.0},
            "deltas": {},
            "reasons": [f"Immutable verification harness violation: {summary_v or 'failed'}"],
        }

    # ── Gate 1.5: Infrastructure Error Separation (exit 124 timeout / 127 env) ─
    infra_reasons = _detect_candidate_infra_errors(candidate)
    if infra_reasons:
        return {
            "accepted": False,
            "verdict": "infra_error",
            "infra_error": True,
            "target_axis": axis,
            "target_gain_pct": 0.0,
            "min_improvement_pct": float(min_improvement_pct),
            "axis_gains_pct": {"space": 0.0, "time": 0.0, "energy": 0.0},
            "deltas": {},
            "reasons": infra_reasons,
        }

    # ── Gate 2: Functional & Static Correctness Invariants (Fail-Closed) ──────
    base_checks = _extract_checks(baseline)
    cand_checks = _extract_checks(candidate)
    invariant_failures: list[str] = []

    _, base_passed_opt = _parse_int_metric(baseline, "test_passed")
    base_passed = base_passed_opt if base_passed_opt is not None else 0
    has_cand_passed, cand_passed = _parse_int_metric(candidate, "test_passed")
    has_cand_failed, cand_failed = _parse_int_metric(candidate, "test_failed")
    base_test_status, base_test_rc, _ = _extract_check_meta(baseline, "test")
    cand_test_status, cand_test_rc, _ = _extract_check_meta(candidate, "test")

    has_structured_checks = bool(
        base_checks
        or cand_checks
        or base_test_status is not None
        or base_test_rc is not None
        or cand_test_status is not None
        or cand_test_rc is not None
        or any(
            _extract_check_meta(snap, cname)[:2] != (None, None)
            for snap in (baseline, candidate)
            for cname in ("typecheck", "lint", "build")
        )
    )

    if has_structured_checks or base_passed > 0:
        if not has_cand_passed or cand_passed is None:
            invariant_failures.append("Candidate is missing 'test_passed' metric (fail-closed)")
        elif cand_passed < 0:
            invariant_failures.append(f"Candidate has invalid negative test_passed={cand_passed}")
        if not has_cand_failed or cand_failed is None:
            if has_structured_checks:
                invariant_failures.append("Candidate is missing 'test_failed' metric (fail-closed)")
        elif cand_failed < 0:
            invariant_failures.append(f"Candidate has invalid negative test_failed={cand_failed}")
    else:
        if cand_passed is not None and cand_passed < 0:
            invariant_failures.append(f"Candidate has invalid negative test_passed={cand_passed}")
        if cand_failed is not None and cand_failed < 0:
            invariant_failures.append(f"Candidate has invalid negative test_failed={cand_failed}")

    if cand_test_status is not None:
        if cand_test_status != "passed":
            rc_note = f" (returncode={cand_test_rc})" if cand_test_rc is not None else ""
            invariant_failures.append(
                f"Mandatory test check did not pass: status='{cand_test_status}'{rc_note}"
            )
        if cand_test_rc is not None and cand_test_rc != 0:
            invariant_failures.append(
                f"Mandatory test check exited with non-zero returncode={cand_test_rc}"
            )
    else:
        if cand_test_rc is not None and cand_test_rc != 0:
            invariant_failures.append(
                f"Candidate test check exited with non-zero returncode={cand_test_rc}"
            )

    if has_structured_checks and cand_passed is not None and cand_passed == 0 and (cand_failed or 0) == 0:
        invariant_failures.append(
            "Candidate reported 0 executed tests (test_passed=0, test_failed=0; fail-closed)"
        )

    for cname in ("test", "verify_command"):
        cdata = cand_checks.get(cname)
        if not isinstance(cdata, dict):
            continue
        c_status = str(cdata.get("status") or "").strip().lower() or None
        c_rc = _parse_returncode(cdata.get("returncode"))
        c_ok = cdata.get("ok")
        if c_status == "failed" or c_ok is False or (c_rc is not None and c_rc != 0):
            if not any(
                f"'{cname}'" in r or "Mandatory test check" in r or "test check exited" in r
                for r in invariant_failures
            ):
                invariant_failures.append(
                    f"Check '{cname}' failed (status='{c_status or 'failed'}', returncode={c_rc})"
                )

    if cand_failed is not None and cand_failed > 0:
        invariant_failures.append(f"Candidate has {cand_failed} failing test(s) (must be 0)")
    if base_passed > 0 and cand_passed is not None and cand_passed < base_passed:
        invariant_failures.append(
            f"Passing test count dropped from {base_passed} to {cand_passed} (possible skipped/deleted tests)"
        )

    # Secondary static checks (`typecheck`, `lint`): enforce when baseline executed them or had errors > 0,
    # while permitting incremental debt reduction (`base_err > 0` and `cand_err <= base_err`).
    for check_name, err_key, label in (
        ("typecheck", "type_errors", "Type"),
        ("lint", "lint_errors", "Lint"),
    ):
        base_status, base_rc, _ = _extract_check_meta(baseline, check_name)
        _, base_err_opt = _parse_int_metric(baseline, err_key)
        base_err = base_err_opt if base_err_opt is not None else 0
        base_executed = (
            base_status in ("passed", "failed")
            or base_rc is not None
            or (has_structured_checks and baseline.get(f"{check_name}_ms") is not None)
        )

        cand_status, cand_rc, _ = _extract_check_meta(candidate, check_name)
        has_cand_err, cand_err = _parse_int_metric(candidate, err_key)

        if not has_cand_err or cand_err is None:
            if base_executed or base_err > 0 or cand_status in ("passed", "failed"):
                invariant_failures.append(
                    f"Candidate is missing '{err_key}' metric for active '{check_name}' check (fail-closed)"
                )
        elif cand_err < 0:
            invariant_failures.append(f"Candidate has invalid negative {err_key}={cand_err}")
        elif cand_err > base_err:
            invariant_failures.append(f"{label} errors regressed from {base_err} to {cand_err}")

        both_via_verify = (
            check_name == "typecheck"
            and base_status in (None, "skipped")
            and cand_status == "skipped"
            and "verify_command" in base_checks
            and (
                "verify_command" in cand_checks
                or (isinstance(cand_checks.get("test"), dict) and cand_checks["test"].get("via") == "verify_command")
                or (not cand_checks and cand_test_status == "passed")
            )
        )
        incremental_ok = base_err > 0 and cand_err is not None and 0 < cand_err <= base_err

        if cand_status in ("unavailable", "skipped"):
            if base_executed or (base_err > 0 and not both_via_verify):
                invariant_failures.append(
                    f"Baseline-active '{check_name}' check is '{cand_status}' in candidate (fail-closed)"
                )
            if cand_rc is not None and cand_rc != 0 and not incremental_ok:
                invariant_failures.append(
                    f"'{check_name}' check exited with non-zero returncode={cand_rc}"
                )
        elif cand_status == "failed" or (cand_rc is not None and cand_rc != 0):
            if not incremental_ok and not any(f"{label} errors regressed" in r for r in invariant_failures):
                invariant_failures.append(
                    f"'{check_name}' check failed (status='{cand_status or 'failed'}', returncode={cand_rc})"
                )
        elif cand_status is None:
            if base_executed and candidate.get(f"{check_name}_ms") is None and cand_rc is None:
                invariant_failures.append(
                    f"Baseline-active '{check_name}' check evidence is missing in candidate (fail-closed)"
                )
        elif cand_status != "passed":
            invariant_failures.append(f"Invalid '{check_name}' check status '{cand_status}'")

        cdata = cand_checks.get(check_name)
        if (
            isinstance(cdata, dict)
            and cdata.get("ok") is False
            and not incremental_ok
            and not any(
                f"'{check_name}' check failed" in r or f"{label} errors regressed" in r
                for r in invariant_failures
            )
        ):
            invariant_failures.append(f"'{check_name}' check failed in candidate details")

    # Secondary `build` check
    base_b_status, base_b_rc, _ = _extract_check_meta(baseline, "build")
    base_b_active = (
        base_b_status in ("passed", "failed")
        or base_b_rc is not None
        or (has_structured_checks and baseline.get("build_ms") is not None)
    )
    cand_b_status, cand_b_rc, _ = _extract_check_meta(candidate, "build")
    cand_b_ok = cand_checks["build"].get("ok") if isinstance(cand_checks.get("build"), dict) else None
    if cand_b_status == "failed" or (cand_b_rc is not None and cand_b_rc != 0) or cand_b_ok is False:
        invariant_failures.append(
            f"Build check failed (status='{cand_b_status or 'failed'}', returncode={cand_b_rc})"
        )
    elif base_b_active:
        if cand_b_status in ("unavailable", "skipped"):
            invariant_failures.append(
                f"Baseline-active 'build' check is '{cand_b_status}' in candidate (fail-closed)"
            )
        elif cand_b_status is not None and cand_b_status != "passed":
            invariant_failures.append(f"Invalid 'build' check status '{cand_b_status}'")
        elif cand_b_status is None and candidate.get("build_ms") is None:
            invariant_failures.append(
                "Baseline-active 'build' check evidence is missing in candidate (fail-closed)"
            )
    elif cand_b_status is not None and cand_b_status not in _CANONICAL_STATUSES:
        invariant_failures.append(f"Invalid 'build' check status '{cand_b_status}'")

    # Catch any other custom failed check in candidate `details['checks']`
    for cname, cdata in cand_checks.items():
        if cname in ("test", "verify_command", "typecheck", "lint", "build"):
            continue
        c_status = str(cdata.get("status") or "").strip().lower() or None
        c_rc = _parse_returncode(cdata.get("returncode"))
        c_ok = cdata.get("ok")
        if c_status == "failed" or c_ok is False or (c_rc is not None and c_rc != 0):
            invariant_failures.append(
                f"Check '{cname}' failed (status='{c_status or 'failed'}', returncode={c_rc})"
            )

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
            "infra_error": False,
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
            "infra_error": False,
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
            "infra_error": False,
            "target_axis": axis,
            "target_gain_pct": target_gain,
            "min_improvement_pct": min_req,
            "axis_gains_pct": axis_gains,
            "deltas": deltas,
            "reasons": regressions,
        }

    energy_reason: str | None = None
    if axis == "energy":
        def _fmt_energy_delta(val: float | None) -> str:
            if val is None:
                return "N/A"
            num = float(val)
            return "0.00%" if abs(num) < 0.005 else f"{num:+.2f}%"

        energy_reason = (
            f"Energy proxy deltas: context_tokens={_fmt_energy_delta(deltas['context_tokens_pct'])}, "
            f"oversized_files={_fmt_energy_delta(deltas['oversized_files_pct'])}, "
            f"lint_errors={_fmt_energy_delta(deltas['lint_errors_pct'])}, "
            f"type_errors={_fmt_energy_delta(deltas['type_errors_pct'])}, "
            f"cache_hit_rate(historical)={_fmt_energy_delta(deltas['cache_hit_rate_pct'])}"
        )[:200]

    if mode == "reliability_upgrade":
        reasons.append(
            f"Reliability & Workflow Upgrade PASSED invariants (tests={cand_passed} passed, 0 failed), "
            f"zero cross-axis regression breaches (3D delta {axis}={target_gain:+.2f}%); gated by Adversarial Council"
        )
        if energy_reason is not None:
            reasons.append(energy_reason)
        return {
            "accepted": True,
            "verdict": "reliability_verified",
            "infra_error": False,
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
    if energy_reason is not None:
        reasons.append(energy_reason)
    return {
        "accepted": True,
        "verdict": "pareto_improved",
        "infra_error": False,
        "target_axis": axis,
        "target_gain_pct": target_gain,
        "min_improvement_pct": min_req,
        "axis_gains_pct": axis_gains,
        "deltas": deltas,
        "reasons": reasons,
    }
