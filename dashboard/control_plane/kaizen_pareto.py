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

import json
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
        reasons.append("Infrastructure error reported by benchmark")
    return reasons


def _parse_nonneg_int(val: Any) -> tuple[bool, int | None]:
    if val is None or isinstance(val, (bool, float)):
        return False, None
    if isinstance(val, int):
        return (val >= 0), val
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return False, None
        try:
            parsed = int(s)
        except ValueError:
            return False, None
        return (parsed >= 0), parsed
    return False, None


def _inspect_test_evidence(snapshot: Any, side: str) -> dict[str, Any]:
    """Extract producer-authentic test evidence and structural validity markers from a snapshot."""
    invalid_issues: list[str] = []
    invalid_reasons: list[str] = []

    if not isinstance(snapshot, dict):
        return {
            "side": side,
            "has_passed": False,
            "passed": None,
            "has_failed": False,
            "failed": None,
            "status": None,
            "rc": None,
            "infra": False,
            "has_structured_checks": False,
            "core_passed": None,
            "core_failed": None,
            "test_entry_failed": None,
            "verify_entry_failed": None,
            "added_passed": None,
            "added_failed": None,
            "added_ok": None,
            "added_rc": None,
            "added_infra": False,
            "added_files": (),
            "execution_mode": None,
            "invalid_issues": [f"{side}_malformed_snapshot"],
            "invalid_reasons": [f"{side.capitalize()} snapshot is not a JSON object"],
        }

    # Check persisted metrics_json for truncation/corruption (autonomous_director._save_snapshot caps at 32KB)
    raw_metrics_json = snapshot.get("metrics_json")
    if "metrics_json" in snapshot and raw_metrics_json is not None:
        if not isinstance(raw_metrics_json, str):
            invalid_issues.append(f"{side}_malformed_metrics_json")
            invalid_reasons.append(f"{side.capitalize()} 'metrics_json' is not a string")
        elif raw_metrics_json.strip():
            try:
                parsed_mj = json.loads(raw_metrics_json)
            except (ValueError, TypeError):
                invalid_issues.append(f"{side}_truncated_metrics_json")
                invalid_reasons.append(
                    f"{side.capitalize()} 'metrics_json' is truncated or invalid JSON (incomplete snapshot metadata)"
                )
            else:
                if not isinstance(parsed_mj, dict):
                    invalid_issues.append(f"{side}_malformed_metrics_json")
                    invalid_reasons.append(f"{side.capitalize()} 'metrics_json' did not decode to a JSON object")

    # Validate container & checks structure without mutating input
    active_container: dict[str, Any] | None = None
    for container_key in ("metrics_detail", "details"):
        if container_key in snapshot and snapshot.get(container_key) is not None:
            container_val = snapshot.get(container_key)
            if not isinstance(container_val, dict):
                invalid_issues.append(f"{side}_malformed_details_container")
                invalid_reasons.append(f"{side.capitalize()} '{container_key}' must be a JSON object")
            elif active_container is None:
                active_container = container_val

    checks_raw: dict[str, Any] = {}
    if active_container is not None and "checks" in active_container and active_container.get("checks") is not None:
        raw_c = active_container.get("checks")
        if not isinstance(raw_c, dict):
            invalid_issues.append(f"{side}_malformed_checks_container")
            invalid_reasons.append(f"{side.capitalize()} 'checks' metadata must be a JSON object")
        else:
            checks_raw = {str(k): v for k, v in raw_c.items()}

    # Validate top-level test_passed / test_failed types (non-None, non-bool unparseable values are malformed)
    has_passed, passed = _parse_int_metric(snapshot, "test_passed")
    has_failed, failed = _parse_int_metric(snapshot, "test_failed")
    for metric_key, has_metric, parsed_metric in (
        ("test_passed", has_passed, passed),
        ("test_failed", has_failed, failed),
    ):
        raw_val = snapshot.get(metric_key)
        if metric_key in snapshot and raw_val is not None and not isinstance(raw_val, bool):
            if isinstance(raw_val, float) or not has_metric:
                invalid_issues.append(f"{side}_malformed_{metric_key}")
                invalid_reasons.append(f"{side.capitalize()} '{metric_key}' has invalid non-integer value")
            elif side == "baseline" and parsed_metric is not None and parsed_metric < 0:
                invalid_issues.append(f"{side}_malformed_{metric_key}")
                invalid_reasons.append(f"{side.capitalize()} '{metric_key}' has invalid negative value {parsed_metric}")

    status, rc, infra = _extract_check_meta(snapshot, "test")
    if status is not None and status not in _CANONICAL_STATUSES:
        invalid_issues.append(f"{side}_malformed_test_status")
        invalid_reasons.append(f"{side.capitalize()} test status '{status}' is not a canonical status")

    test_entry: dict[str, Any] | None = None
    verify_entry: dict[str, Any] | None = None
    added_entry: dict[str, Any] | None = None
    for ck_name in ("test", "verify_command", "added_regression_tests"):
        if ck_name in checks_raw and checks_raw[ck_name] is not None:
            if not isinstance(checks_raw[ck_name], dict):
                invalid_issues.append(f"{side}_malformed_check_{ck_name}")
                invalid_reasons.append(f"{side.capitalize()} check '{ck_name}' entry must be a JSON object")
            elif ck_name == "test":
                test_entry = checks_raw[ck_name]
            elif ck_name == "verify_command":
                verify_entry = checks_raw[ck_name]
            else:
                added_entry = checks_raw[ck_name]

    has_structured_checks = bool(test_entry is not None or verify_entry is not None or added_entry is not None)

    def _entry_count(entry: dict[str, Any] | None, ck_name: str, field: str) -> int | None:
        if entry is None or field not in entry or entry.get(field) is None:
            return None
        ok_int, val = _parse_nonneg_int(entry.get(field))
        if not ok_int:
            invalid_issues.append(f"{side}_malformed_{ck_name}_{field}")
            invalid_reasons.append(f"{side.capitalize()} check '{ck_name}.{field}' is not a valid non-negative integer")
            return None
        return val

    test_entry_passed = _entry_count(test_entry, "test", "passed")
    test_entry_failed = _entry_count(test_entry, "test", "failed")
    verify_entry_passed = _entry_count(verify_entry, "verify_command", "passed")
    verify_entry_failed = _entry_count(verify_entry, "verify_command", "failed")
    added_passed = _entry_count(added_entry, "added_regression_tests", "passed")
    added_failed = _entry_count(added_entry, "added_regression_tests", "failed")
    added_ok = added_entry.get("ok") if isinstance(added_entry, dict) else None
    added_rc = _parse_returncode(added_entry.get("returncode")) if isinstance(added_entry, dict) else None
    added_infra = bool(
        isinstance(added_entry, dict)
        and (bool(added_entry.get("infra_error")) or (added_rc in _INFRA_EXIT_CODES))
    )
    test_entry_rc = _parse_returncode(test_entry.get("returncode")) if isinstance(test_entry, dict) else None
    verify_entry_rc = _parse_returncode(verify_entry.get("returncode")) if isinstance(verify_entry, dict) else None
    infra = bool(infra or (test_entry_rc in _INFRA_EXIT_CODES) or (verify_entry_rc in _INFRA_EXIT_CODES))

    added_files: tuple[str, ...] = ()
    if isinstance(added_entry, dict) and "files" in added_entry and added_entry.get("files") is not None:
        raw_files = added_entry.get("files")
        if not isinstance(raw_files, (list, tuple)) or any(not isinstance(f, str) for f in raw_files):
            invalid_issues.append(f"{side}_malformed_added_test_files")
            invalid_reasons.append(f"{side.capitalize()} 'added_regression_tests.files' must be a list of paths")
        else:
            added_files = tuple(sorted(f.strip() for f in raw_files if f.strip()))

    if (
        test_entry_passed is not None
        and verify_entry_passed is not None
        and test_entry_passed != verify_entry_passed
    ):
        invalid_issues.append(f"{side}_inconsistent_test_and_verify_passed")
        invalid_reasons.append(
            f"{side.capitalize()} checks disagree on passing count "
            f"(test.passed={test_entry_passed} vs verify_command.passed={verify_entry_passed})"
        )

    if (
        test_entry_failed is not None
        and verify_entry_failed is not None
        and test_entry_failed != verify_entry_failed
    ):
        invalid_issues.append(f"{side}_inconsistent_test_and_verify_failed")
        invalid_reasons.append(
            f"{side.capitalize()} checks disagree on failing count "
            f"(test.failed={test_entry_failed} vs verify_command.failed={verify_entry_failed})"
        )

    core_passed = test_entry_passed if test_entry_passed is not None else verify_entry_passed
    present_core_failed = [v for v in (test_entry_failed, verify_entry_failed) if v is not None]
    core_failed = max(present_core_failed) if present_core_failed else None

    if passed is not None and passed >= 0 and core_passed is not None:
        expected_total = core_passed + (added_passed if added_passed is not None else 0)
        # Total passing count can never be lower than the structured check sum, and when
        # `added_regression_tests` explicitly reports a count, total must match `core + added`.
        # When `added_regression_tests` is absent and `passed > core_passed` (e.g. extra test
        # suites or callers overriding top-level `test_passed`), core/total drops are still
        # evaluated fail-closed below without falsely rejecting higher passing totals.
        if passed < expected_total or (added_passed is not None and passed != expected_total):
            invalid_issues.append(f"{side}_inconsistent_total_test_passed")
            invalid_reasons.append(
                f"{side.capitalize()} total test_passed={passed} contradicts structured check counts "
                f"(core={core_passed}, added={added_passed or 0})"
            )

    if failed is not None and failed >= 0:
        if core_failed is not None:
            expected_failed = core_failed + (added_failed if added_failed is not None else 0)
            if failed != expected_failed:
                invalid_issues.append(f"{side}_inconsistent_total_test_failed")
                invalid_reasons.append(
                    f"{side.capitalize()} total test_failed={failed} contradicts structured check failing counts "
                    f"(core={core_failed}, added={added_failed or 0})"
                )
        elif added_failed is not None and failed < added_failed:
            invalid_issues.append(f"{side}_inconsistent_total_test_failed")
            invalid_reasons.append(
                f"{side.capitalize()} total test_failed={failed} contradicts "
                f"added_regression_tests.failed={added_failed}"
            )

    if status in ("skipped", "unavailable") and (
        (passed is not None and passed > 0) or (core_passed is not None and core_passed > 0)
    ):
        invalid_issues.append(f"{side}_inconsistent_status_and_passed")
        invalid_reasons.append(
            f"{side.capitalize()} test status is '{status}' while reporting positive passed count"
        )

    # Producer-authentic execution mode:
    # - kaizen_benchmark.py sets checks["test"]["via"] = "verify_command" for verify_command runs.
    # - npm test / unittest discover runs omit "via" & checks["verify_command"] and set elapsed_ms + passed/failed status.
    # - Missing metadata stays None (never inferred as mismatch).
    execution_mode: str | None = None
    if test_entry is not None:
        raw_via = test_entry.get("via")
        if "via" in test_entry and raw_via is not None:
            if not isinstance(raw_via, str) or not raw_via.strip():
                invalid_issues.append(f"{side}_malformed_test_via")
                invalid_reasons.append(f"{side.capitalize()} check 'test.via' must be a non-empty string")
            else:
                execution_mode = raw_via.strip().lower()
        elif status in ("skipped", "unavailable"):
            execution_mode = status
        elif (
            status in ("passed", "failed")
            and verify_entry is None
            and "elapsed_ms" in test_entry
            and test_entry.get("elapsed_ms") is not None
        ):
            execution_mode = "default_runner"
    elif status in ("skipped", "unavailable"):
        execution_mode = status

    return {
        "side": side,
        "has_passed": has_passed,
        "passed": passed,
        "has_failed": has_failed,
        "failed": failed,
        "status": status,
        "rc": rc,
        "infra": infra,
        "has_structured_checks": has_structured_checks,
        "core_passed": core_passed,
        "core_failed": core_failed,
        "test_entry_failed": test_entry_failed,
        "verify_entry_failed": verify_entry_failed,
        "added_passed": added_passed,
        "added_failed": added_failed,
        "added_ok": added_ok,
        "added_rc": added_rc,
        "added_infra": added_infra,
        "added_files": added_files,
        "execution_mode": execution_mode,
        "invalid_issues": invalid_issues,
        "invalid_reasons": invalid_reasons,
    }


def compare_test_manifests(
    baseline: dict[str, Any],
    candidate: dict[str, Any],
) -> dict[str, Any]:
    """Compare producer-authentic test evidence between baseline and candidate snapshots.

    Separates merge-blocking (`blocking=True`, always fail-closed) from diagnostic classification:
      - `comparable_ok`: no regression or manifest invalidity detected.
      - `confirmed_regression`: confirmed test failure, non-zero returncode, zero executed tests,
        core suite pass-count drop under comparable execution, or core drop masked by added tests.
      - `incomparable_manifest`: proven data corruption/truncation/malformation, execution-mode
        mismatch, or added-test discovery scope mismatch without confirmed independent test failure.
      - `indeterminate`: pass count dropped or required count missing on either side while no
        independent failure or proven data corruption exists — never inferred as infrastructure error.
    """
    base_ev = _inspect_test_evidence(baseline, "baseline")
    cand_ev = _inspect_test_evidence(candidate, "candidate")

    data_invalid_issues = list(base_ev["invalid_issues"]) + list(cand_ev["invalid_issues"])
    data_invalid_reasons = list(base_ev["invalid_reasons"]) + list(cand_ev["invalid_reasons"])

    def _side_summary(ev: dict[str, Any]) -> dict[str, Any]:
        return {
            "total_passed": ev["passed"],
            "total_failed": ev["failed"],
            "core_passed": ev["core_passed"],
            "core_failed": ev["core_failed"],
            "added_passed": ev["added_passed"],
            "added_failed": ev["added_failed"],
            "added_files": list(ev["added_files"]),
            "execution_mode": ev["execution_mode"],
            "status": ev["status"],
            "has_structured_checks": ev["has_structured_checks"],
        }

    # Collect infra evidence alongside independent test failures and manifest checks before routing.
    cand_infra_reasons = _detect_candidate_infra_errors(candidate) if isinstance(candidate, dict) else []
    infra_issues: list[str] = ["candidate_infra_error"] if cand_infra_reasons else []
    infra_reasons: list[str] = list(cand_infra_reasons)
    test_check_has_infra = bool(
        cand_ev["infra"]
        or (cand_infra_reasons == ["Infrastructure error reported by benchmark"])
    )

    has_structured_checks = bool(
        base_ev["has_structured_checks"]
        or cand_ev["has_structured_checks"]
        or base_ev["status"] is not None
        or base_ev["rc"] is not None
        or cand_ev["status"] is not None
        or cand_ev["rc"] is not None
    )
    base_passed: int | None = base_ev["passed"]
    cand_passed: int | None = cand_ev["passed"]
    cand_failed: int | None = cand_ev["failed"]
    base_has_positive_passed = base_passed is not None and base_passed > 0
    base_is_explicit_zero = base_ev["has_passed"] and base_passed == 0

    confirmed_issues: list[str] = []
    confirmed_reasons: list[str] = []
    incomp_issues: list[str] = []
    incomp_reasons: list[str] = []
    missing_issues: list[str] = []
    missing_reasons: list[str] = []
    patch_attributable_incomp = False

    # Independent confirmed test failures (NEVER masked by manifest or infra issues)
    if cand_failed is not None and cand_failed > 0:
        confirmed_issues.append("candidate_test_failures")
        confirmed_reasons.append(f"Candidate has {cand_failed} failing test(s) (must be 0)")
    if cand_ev["test_entry_failed"] is not None and cand_ev["test_entry_failed"] > 0:
        confirmed_issues.append("candidate_check_test_failures")
        confirmed_reasons.append(
            f"Check 'test' reported {cand_ev['test_entry_failed']} failing test(s) (must be 0)"
        )
    if cand_ev["verify_entry_failed"] is not None and cand_ev["verify_entry_failed"] > 0:
        confirmed_issues.append("candidate_check_verify_command_failures")
        confirmed_reasons.append(
            f"Check 'verify_command' reported {cand_ev['verify_entry_failed']} failing test(s) (must be 0)"
        )
    if not test_check_has_infra:
        if cand_ev["status"] == "failed":
            confirmed_issues.append("candidate_test_status_failed")
            rc_note = f" (returncode={cand_ev['rc']})" if cand_ev["rc"] is not None else ""
            confirmed_reasons.append(f"Mandatory test check did not pass: status='failed'{rc_note}")
        if cand_ev["rc"] is not None and cand_ev["rc"] != 0 and cand_ev["rc"] not in _INFRA_EXIT_CODES:
            confirmed_issues.append("candidate_nonzero_returncode")
            confirmed_reasons.append(
                f"Candidate test check exited with non-zero returncode={cand_ev['rc']}"
            )
        if has_structured_checks and cand_passed is not None and cand_passed == 0 and (cand_failed or 0) == 0:
            confirmed_issues.append("candidate_zero_executed_tests")
            confirmed_reasons.append(
                "Candidate reported 0 executed tests (test_passed=0, test_failed=0; fail-closed)"
            )
    if cand_ev["added_failed"] is not None and cand_ev["added_failed"] > 0:
        confirmed_issues.append("candidate_added_tests_failed")
        confirmed_reasons.append(
            f"Check 'added_regression_tests' reported {cand_ev['added_failed']} failing test(s) (must be 0)"
        )
    elif cand_ev["added_ok"] is False and not cand_ev["added_infra"]:
        confirmed_issues.append("candidate_added_tests_failed")
        confirmed_reasons.append("Check 'added_regression_tests' failed (ok=False)")
    elif (
        cand_ev["added_rc"] is not None
        and cand_ev["added_rc"] != 0
        and not cand_ev["added_infra"]
    ):
        confirmed_issues.append("candidate_added_tests_failed")
        confirmed_reasons.append(
            f"Check 'added_regression_tests' exited with non-zero returncode={cand_ev['added_rc']}"
        )
    if (cand_passed is not None and cand_passed < 0) or (cand_failed is not None and cand_failed < 0):
        confirmed_issues.append("candidate_negative_test_count")
        confirmed_reasons.append("Candidate reported invalid negative test count")

    # Execution mode / runner comparability (only when evidenced by producer-authentic fields)
    b_mode = base_ev["execution_mode"]
    c_mode = cand_ev["execution_mode"]
    if c_mode in ("unavailable", "skipped") and (base_has_positive_passed or base_ev["status"] == "passed"):
        incomp_issues.append("candidate_runner_unavailable_or_skipped")
        incomp_reasons.append(
            f"Candidate test execution is '{c_mode}' while baseline executed passing tests (incompatible test run)"
        )
        patch_attributable_incomp = True
    elif (
        b_mode is not None
        and c_mode is not None
        and b_mode != c_mode
        and not (b_mode in ("skipped", "unavailable") and base_is_explicit_zero and cand_ev["status"] == "passed")
    ):
        incomp_issues.append("execution_mode_mismatch")
        incomp_reasons.append(
            f"Test execution mode mismatch (baseline='{b_mode}' vs candidate='{c_mode}')"
        )
        patch_attributable_incomp = True

    total_dropped = base_has_positive_passed and cand_passed is not None and cand_passed < base_passed
    missing_baseline_count = not base_ev["has_passed"] or base_passed is None
    missing_candidate_count = (has_structured_checks or base_has_positive_passed) and (
        not cand_ev["has_passed"] or cand_passed is None
    )
    missing_candidate_failed = has_structured_checks and (not cand_ev["has_failed"] or cand_failed is None)
    missing_required_count = missing_baseline_count or missing_candidate_count or missing_candidate_failed
    if missing_baseline_count and "baseline_malformed_test_passed" not in base_ev["invalid_issues"]:
        missing_issues.append("missing_baseline_test_passed")
        missing_reasons.append(
            "Baseline is missing 'test_passed' metric (cannot verify passing test parity; fail-closed)"
        )
    if (
        missing_candidate_count
        and not test_check_has_infra
        and "candidate_malformed_test_passed" not in cand_ev["invalid_issues"]
    ):
        missing_issues.append("missing_candidate_test_passed")
        missing_reasons.append("Candidate is missing 'test_passed' metric (fail-closed)")
    if (
        missing_candidate_failed
        and not test_check_has_infra
        and "candidate_malformed_test_failed" not in cand_ev["invalid_issues"]
    ):
        missing_issues.append("missing_candidate_test_failed")
        missing_reasons.append("Candidate is missing 'test_failed' metric (fail-closed)")

    # Core suite comparison (detects core regressions even when masked by newly added tests)
    b_core = base_ev["core_passed"]
    c_core = cand_ev["core_passed"]
    core_verified_intact = False
    if b_core is not None and c_core is not None and b_core > 0:
        if c_core < b_core:
            if not test_check_has_infra:
                if not data_invalid_issues and not incomp_issues:
                    if not total_dropped:
                        confirmed_issues.append("core_suite_drop_masked_by_added_tests")
                        confirmed_reasons.append(
                            f"Core test suite passing count dropped from {b_core} to {c_core} "
                            f"(masked by added_regression_tests total={cand_passed})"
                        )
                    else:
                        confirmed_issues.append("core_suite_pass_count_dropped")
                        confirmed_reasons.append(
                            f"Confirmed core test suite regression: passing count dropped from {b_core} to {c_core} "
                            f"under comparable execution"
                        )
                else:
                    incomp_issues.append("core_suite_pass_count_dropped")
                    incomp_reasons.append(
                        f"Core test suite passing count dropped from {b_core} to {c_core} alongside manifest mismatch"
                    )
                    patch_attributable_incomp = True
        else:
            core_verified_intact = True

    # Discovery / added_regression_tests scope mismatch when total dropped
    b_added = base_ev["added_passed"] or 0
    c_added = cand_ev["added_passed"] or 0
    if total_dropped and not test_check_has_infra and (b_added > 0 or bool(base_ev["added_files"])):
        if cand_ev["has_structured_checks"]:
            if b_added > c_added or base_ev["added_files"] != cand_ev["added_files"]:
                incomp_issues.append("discovery_scope_mismatch")
                incomp_reasons.append(
                    f"Test discovery scope mismatch: baseline total ({base_passed}) included {b_added} "
                    f"cycle-scoped added_regression_tests (files={list(base_ev['added_files'])[:5]}), "
                    f"whereas candidate ran {c_added} added_regression_tests"
                )
                if not core_verified_intact:
                    patch_attributable_incomp = True
        else:
            incomp_issues.append("baseline_added_scope_unmatched")
            incomp_reasons.append(
                f"Baseline total ({base_passed}) included {b_added} added_regression_tests, "
                f"but candidate lacks structured check breakdown to verify core test parity"
            )
            patch_attributable_incomp = True

    all_issues = confirmed_issues + infra_issues + data_invalid_issues + incomp_issues + missing_issues
    all_reasons = confirmed_reasons + infra_reasons + data_invalid_reasons + incomp_reasons + missing_reasons

    # Determine comparability, classification, blocking, and conservative infra-verification routing
    has_incomparability = bool(infra_issues or data_invalid_issues or incomp_issues)
    both_structured = bool(base_ev["has_structured_checks"] and cand_ev["has_structured_checks"])
    both_have_core = b_core is not None and c_core is not None

    if has_incomparability:
        comparable: bool | None = False
    elif both_structured and both_have_core and not missing_required_count:
        comparable = True
    else:
        comparable = None

    if confirmed_issues:
        classification = "confirmed_regression"
        blocking = True
        route_to_infra = False
    elif has_incomparability:
        classification = "incomparable_manifest"
        blocking = True
        # Only route to infra verification for proven infra error, data invalidity, or verified-intact
        # core scope mismatch; never auto-exempt patch-attributable runner/discovery drift.
        route_to_infra = not patch_attributable_incomp
    elif total_dropped or missing_required_count:
        comparable = None
        classification = "indeterminate"
        blocking = True
        route_to_infra = False
        if not both_structured:
            all_issues.append("missing_check_metadata")
        elif not both_have_core:
            all_issues.append("missing_core_test_count")
        elif core_verified_intact and b_core is not None and base_passed is not None and base_passed > b_core:
            all_issues.append("unaccounted_baseline_extra_tests")
            all_reasons.append(
                f"Baseline total ({base_passed}) exceeded core check count ({b_core}) without "
                f"added_regression_tests metadata; candidate core count ({c_core}) stayed intact"
            )
    else:
        classification = "comparable_ok"
        blocking = False
        route_to_infra = False

    return {
        "comparable": comparable,
        "classification": classification,
        "blocking": blocking,
        "route_to_infra_verification": route_to_infra,
        "issues": all_issues,
        "reasons": all_reasons,
        "baseline": _side_summary(base_ev),
        "candidate": _side_summary(cand_ev),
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
            "infra_error": False,
            "target_axis": axis,
            "target_gain_pct": 0.0,
            "min_improvement_pct": float(min_improvement_pct),
            "axis_gains_pct": {"space": 0.0, "time": 0.0, "energy": 0.0},
            "deltas": {},
            "reasons": [f"Immutable verification harness violation: {summary_v or 'failed'}"],
        }

    # ── Gate 1.5: Infrastructure Error Separation (exit 124 timeout / 127 env) ─
    manifest_cmp = compare_test_manifests(baseline, candidate)
    infra_reasons = _detect_candidate_infra_errors(candidate)
    if infra_reasons and manifest_cmp["classification"] != "confirmed_regression":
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
    base_passed_pos = base_passed_opt is not None and base_passed_opt > 0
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

    if has_structured_checks or base_passed_pos:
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
        _, c_failed = _parse_int_metric(cdata, "failed")
        if (
            c_status == "failed"
            or c_ok is False
            or (c_rc is not None and c_rc != 0)
            or (c_failed is not None and c_failed > 0)
        ):
            if not any(
                f"'{cname}'" in r or "Mandatory test check" in r or "test check exited" in r
                for r in invariant_failures
            ):
                if (
                    c_failed is not None
                    and c_failed > 0
                    and c_status != "failed"
                    and c_ok is not False
                    and (c_rc is None or c_rc == 0)
                ):
                    invariant_failures.append(
                        f"Check '{cname}' reported {c_failed} failing test(s) (must be 0)"
                    )
                else:
                    invariant_failures.append(
                        f"Check '{cname}' failed (status='{c_status or 'failed'}', returncode={c_rc})"
                    )

    if cand_failed is not None and cand_failed > 0:
        invariant_failures.append(f"Candidate has {cand_failed} failing test(s) (must be 0)")
    if base_passed_pos and cand_passed is not None and cand_passed < base_passed_opt:
        invariant_failures.append(
            f"Passing test count dropped from {base_passed_opt} to {cand_passed} (possible skipped/deleted tests)"
        )

    if manifest_cmp["blocking"]:
        for m_reason in manifest_cmp["reasons"]:
            if m_reason not in invariant_failures:
                invariant_failures.append(m_reason)
        if not invariant_failures:
            invariant_failures.append(
                f"Test manifest comparability check blocked merge ({manifest_cmp['classification']})"
            )
    manifest_failure_count_before_secondary = len(invariant_failures)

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

    # Never allow manifest incomparability to route to infra verification when any independent
    # static/build/custom invariant also failed (guardrail: preserve full coexisting evidence).
    if len(invariant_failures) > manifest_failure_count_before_secondary and manifest_cmp["route_to_infra_verification"]:
        manifest_cmp = {**manifest_cmp, "route_to_infra_verification": False}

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
            "test_manifest_comparison": manifest_cmp,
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
            "test_manifest_comparison": manifest_cmp,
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
            "test_manifest_comparison": manifest_cmp,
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
            "test_manifest_comparison": manifest_cmp,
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
        "test_manifest_comparison": manifest_cmp,
    }
