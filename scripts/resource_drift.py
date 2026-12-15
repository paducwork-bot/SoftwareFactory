#!/usr/bin/env python3
"""
Shared Resource Drift & Security Advisory Evaluation Engine
===========================================================
Single source of truth used by:
  - scripts/scan-resources.py       (recomputes drift immediately on project manifest changes)
  - scripts/enrich-registry.py      (computes drift + matches GHSA advisories on GitHub/npm/PyPI fetch)
  - dashboard/server.py             (collects actionable alerts, 24h/periodic auto-enrich guard, Control Plane sync)

Design principles:
  - Zero third-party dependencies (stdlib only).
  - Never flag historical/patched GHSA advisories that do not match any locally installed version.
  - Track per-project version drift so 1 upgraded project never hides outdated sibling projects.
"""

from __future__ import annotations

import re
from typing import Any

_DRIFT_SEVERITY_RANK: dict[str, int] = {
    "major_behind": 3,
    "minor_behind": 2,
    "patch_behind": 1,
    "up_to_date": 0,
    "unknown": -1,
}

_CVE_SEVERITY_RANK: dict[str, int] = {
    "critical": 4,
    "high": 3,
    "medium": 2,
    "moderate": 2,
    "low": 1,
    "none": 0,
}

_NON_VERSION_LABELS = frozenset({
    "configured",
    "cloned repo",
    "installed tool",
    "d1 binding",
    "imported",
    "pyproject.toml",
    "latest",
    "*",
    "workspace:*",
    "workspace:^",
    "workspace:~",
})

_SEMVER_DOT_RE = re.compile(
    r"(?:^|[^0-9A-Za-z])v?(\d+)\.(\d+)(?:\.(\d+))?(?:[-+][0-9A-Za-z._-]+)?(?=$|[^0-9A-Za-z.])"
)
_BARE_MAJOR_RE = re.compile(r"^(?:[~^=<>!]+|\s)*v?(\d+)(?:\.x|\.\*)?$")
_RANGE_CLAUSE_RE = re.compile(r"(<=|>=|==|<|>|=)\s*([^\s,|]+)")
_HYPHEN_RANGE_RE = re.compile(r"^\s*v?(\d+\.\d+(?:\.\d+)?)\s*-\s*v?(\d+\.\d+(?:\.\d+)?)\s*$")


def parse_semver_tuple(raw: str) -> tuple[int, int, int] | None:
    """Parse a version specifier like '^4.7.0', 'v5.0.1', '^4', 'next@15.3.4' into (major, minor, patch).

    Rejects non-version prose labels like 'configured', '1 artifacts', '24 skills installed', 'D1 binding'.
    """
    s = str(raw or "").strip()
    if not s:
        return None
    low = s.lower()
    if low in _NON_VERSION_LABELS:
        return None
    if any(tok in low for tok in ("artifacts", "skills", "binding", "cloned", "installed", "configured", "imported")):
        return None

    # Handle package@version specs like '@cloudflare/vite-plugin@1.72.2' or 'fastapi>=0.115.0'
    if "@" in s and not s.startswith("@"):
        s = s.rsplit("@", 1)[-1].strip()
    elif s.startswith("@") and s.count("@") >= 2:
        s = s.rsplit("@", 1)[-1].strip()

    # If a range specifier like '>=1.2.0 <2.0.0' or '^1.0.0 || ^2.0.0', take the first concrete version token
    first_branch = s.split("||")[0].split(",")[0].strip()

    # Prefer dotted semver match (e.g. '4.7.0', 'v1.45.2', 'chromium-v158.0.8127.36.1-pro', 'fastapi>=0.115.0')
    m = _SEMVER_DOT_RE.search(first_branch)
    if m:
        return int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)

    # Support bare major ranges in package.json like '^4', '~16', '4.x', 'v4'
    m_bare = _BARE_MAJOR_RE.match(first_branch)
    if m_bare:
        return int(m_bare.group(1)), 0, 0

    return None


def evaluate_version_drift_single(used_version: str, latest_tag: str) -> str:
    """Compare one installed version against the latest release version."""
    latest = parse_semver_tuple(latest_tag)
    used = parse_semver_tuple(used_version)
    if not latest or not used:
        return "unknown"
    if used >= latest:
        return "up_to_date"
    if latest[0] > used[0]:
        return "major_behind"
    if latest[1] > used[1]:
        return "minor_behind"
    return "patch_behind"


def compute_project_drifts(
    project_versions: dict[str, str] | None,
    latest_tag: str,
) -> list[dict[str, str]]:
    """Return per-project drift entries for every project lagging behind `latest_tag`."""
    latest = parse_semver_tuple(latest_tag)
    if not latest or not isinstance(project_versions, dict):
        return []
    out: list[dict[str, str]] = []
    for proj, ver in project_versions.items():
        if not proj or not ver:
            continue
        drift = evaluate_version_drift_single(str(ver), str(latest_tag))
        if drift in ("major_behind", "minor_behind", "patch_behind"):
            out.append({
                "project": str(proj),
                "version": str(ver),
                "latest": str(latest_tag),
                "drift": drift,
            })
    out.sort(key=lambda item: (-_DRIFT_SEVERITY_RANK.get(item["drift"], -1), item["project"].lower()))
    return out


def compute_version_drift(
    used_versions: list[str],
    latest_tag: str,
    project_versions: dict[str, str] | None = None,
) -> str:
    """Compute overall version drift using the worst (oldest) installed version across projects.

    Taking the worst/oldest version ensures that upgrading 1 project does not mask 3 outdated siblings.
    """
    latest = parse_semver_tuple(latest_tag)
    if not latest:
        return "unknown"
    candidates: list[str] = []
    if isinstance(project_versions, dict) and project_versions:
        candidates.extend(str(v) for v in project_versions.values() if v)
    if used_versions:
        candidates.extend(str(v) for v in used_versions if v)

    parsed_used = [v for v in (parse_semver_tuple(u) for u in candidates) if v is not None]
    if not parsed_used:
        return "unknown"

    oldest_used = min(parsed_used)
    if oldest_used >= latest:
        return "up_to_date"
    if latest[0] > oldest_used[0]:
        return "major_behind"
    if latest[1] > oldest_used[1]:
        return "minor_behind"
    return "patch_behind"


def _eval_and_ops(ver: tuple[int, int, int], text: str) -> bool | None:
    """Evaluate space/comma-separated operator clauses as logical AND; returns None if no valid clause."""
    ops = _RANGE_CLAUSE_RE.findall(text)
    if not ops:
        target = parse_semver_tuple(text)
        return (ver == target) if target is not None else None
    matched_any = False
    for op, rhs in ops:
        target = parse_semver_tuple(rhs.rstrip(","))
        if target is None:
            return False
        matched_any = True
        if op == "<" and not (ver < target):
            return False
        if op == "<=" and not (ver <= target):
            return False
        if op == ">" and not (ver > target):
            return False
        if op == ">=" and not (ver >= target):
            return False
        if op in ("=", "==") and not (ver == target):
            return False
    return matched_any


def version_in_range(version_str: str, range_expr: str) -> bool:
    """Evaluate a GitHub Advisory vulnerable_version_range expression against a semver string.

    Supports:
      - comma-separated AND clauses: '>= 2.0.0, < 2.1.9'
      - whitespace-separated AND clauses: '>= 10.0.0  <= 15.5.27'
      - hyphen ranges & multi-branch lists: '>=2.0.15, 3.0.0 - 3.114.16, 4.0.0 - 4.59.0'
      - '||' OR branches: '< 1.2.3 || >= 2.0.0, < 2.0.5'
      - operators: <=, >=, <, >, =, ==
    """
    ver = parse_semver_tuple(version_str)
    expr = str(range_expr or "").strip()
    if ver is None or not expr:
        return False

    for or_branch in expr.split("||"):
        branch = or_branch.strip()
        if not branch:
            continue
        comma_parts = [p.strip() for p in branch.split(",") if p.strip()]
        has_hyphen = any(_HYPHEN_RANGE_RE.match(p) for p in comma_parts)
        if has_hyphen:
            # Multi-line branch list (e.g. '>=2.0.15, 3.0.0 - 3.114.16, 4.0.0 - 4.59.0') -> OR across branches
            explicit_majors: set[int] = set()
            for p in comma_parts:
                mh = _HYPHEN_RANGE_RE.match(p)
                if mh:
                    lo = parse_semver_tuple(mh.group(1))
                    hi = parse_semver_tuple(mh.group(2))
                    if lo and hi:
                        explicit_majors.update(range(lo[0], hi[0] + 1))
            for p in comma_parts:
                mh = _HYPHEN_RANGE_RE.match(p)
                if mh:
                    lo = parse_semver_tuple(mh.group(1))
                    hi = parse_semver_tuple(mh.group(2))
                    if lo and hi and lo <= ver <= hi:
                        return True
                    continue
                # Non-hyphen clause beside higher-major hyphen ranges only applies to its own major line
                ops = _RANGE_CLAUSE_RE.findall(p)
                if len(ops) == 1 and ops[0][0] in (">", ">=") and explicit_majors:
                    lo = parse_semver_tuple(ops[0][1])
                    if lo is not None and ver[0] == lo[0]:
                        if (ops[0][0] == ">=" and ver >= lo) or (ops[0][0] == ">" and ver > lo):
                            return True
                    continue
                if _eval_and_ops(ver, p) is True:
                    return True
            continue

        if _eval_and_ops(ver, branch) is True:
            return True
    return False


def _is_patched_by_major(version_str: str, patched_spec: str) -> bool:
    """Return True if `version_str` meets or exceeds the explicit patched version for its major release line."""
    ver = parse_semver_tuple(version_str)
    if ver is None or not patched_spec:
        return False
    for token in re.split(r"[,;|\s]+", str(patched_spec)):
        pv = parse_semver_tuple(token.strip())
        if pv is not None and pv[0] == ver[0] and ver >= pv:
            return True
    return False


def _extract_patched_version(raw_patched: Any) -> str:
    if isinstance(raw_patched, dict):
        return str(raw_patched.get("identifier") or "").strip()
    return str(raw_patched or "").strip()


def normalize_github_advisories(raw_advisories: list[Any], limit: int = 10) -> list[dict[str, Any]]:
    """Compact raw GitHub `/security-advisories` JSON into a clean, serializable schema."""
    normalized: list[dict[str, Any]] = []
    if not isinstance(raw_advisories, list):
        return normalized
    for adv in raw_advisories:
        if not isinstance(adv, dict):
            continue
        state = str(adv.get("state") or "published").lower().strip()
        if state not in ("published", ""):
            continue
        sev = str(adv.get("severity") or "low").lower().strip()
        if sev == "moderate":
            sev = "medium"
        vulns_out: list[dict[str, str]] = []
        for v in adv.get("vulnerabilities") or []:
            if not isinstance(v, dict):
                continue
            pkg_obj = v.get("package") if isinstance(v.get("package"), dict) else {}
            pkg_name = str(pkg_obj.get("name") or v.get("package") or "").strip()
            ecosystem = str(pkg_obj.get("ecosystem") or v.get("ecosystem") or "").strip().lower()
            v_range = str(v.get("vulnerable_version_range") or "").strip()
            patched = _extract_patched_version(v.get("first_patched_version") or v.get("patched_versions"))
            if pkg_name or v_range or patched:
                vulns_out.append({
                    "ecosystem": ecosystem,
                    "package": pkg_name,
                    "vulnerable_version_range": v_range,
                    "first_patched_version": patched,
                })
        normalized.append({
            "ghsa_id": str(adv.get("ghsa_id") or "").strip(),
            "cve_id": str(adv.get("cve_id") or "").strip(),
            "severity": sev,
            "summary": str(adv.get("summary") or "").strip()[:180],
            "html_url": str(adv.get("html_url") or "").strip(),
            "published_at": str(adv.get("published_at") or "")[:10],
            "vulnerabilities": vulns_out,
        })
        if len(normalized) >= limit:
            break
    return normalized


def evaluate_advisories(
    advisories: list[dict[str, Any]] | None,
    *,
    package_names: list[str] | set[str] | None = None,
    project_versions: dict[str, str] | None = None,
    used_versions: list[str] | None = None,
) -> dict[str, Any]:
    """Match stored GHSA advisories against locally installed project versions.

    Returns only advisories that actually affect a tracked local project version,
    eliminating false-positive alarms on unused repos or already-patched installations.
    """
    all_advs = [a for a in (advisories or []) if isinstance(a, dict)]
    repo_count = len(all_advs)
    pkg_allow = {str(p).strip().lower() for p in (package_names or []) if str(p).strip()}

    # Build (project, version) pairs with parseable semver versions
    installed_pairs: list[tuple[str, str]] = []
    if isinstance(project_versions, dict) and project_versions:
        for proj, ver in sorted(project_versions.items()):
            if parse_semver_tuple(str(ver)) is not None:
                installed_pairs.append((str(proj), str(ver)))
    elif used_versions:
        for ver in used_versions:
            if parse_semver_tuple(str(ver)) is not None:
                installed_pairs.append(("workspace", str(ver)))

    if not all_advs or not installed_pairs:
        return {
            "applicable_advisories": [],
            "security_advisories_count": 0,
            "highest_cve_severity": "none",
            "repo_advisories_count": repo_count,
        }

    applicable: list[dict[str, Any]] = []
    top_sev = "none"
    top_rank = 0

    for adv in all_advs:
        vulns = adv.get("vulnerabilities") or []
        if not isinstance(vulns, list) or not vulns:
            continue

        affected_projects: list[dict[str, str]] = []
        seen_proj: set[tuple[str, str]] = set()
        matched_range = ""
        matched_patched = ""
        matched_pkg = ""

        for v in vulns:
            if not isinstance(v, dict):
                continue
            v_pkg = str(v.get("package") or "").strip().lower()
            if pkg_allow and v_pkg and v_pkg not in pkg_allow:
                continue
            v_range = str(v.get("vulnerable_version_range") or "").strip()
            patched = _extract_patched_version(v.get("first_patched_version"))
            eff_range = v_range or (f"< {patched}" if patched else "")
            if not eff_range:
                continue

            for proj, ver in installed_pairs:
                if patched and _is_patched_by_major(ver, patched):
                    continue
                if version_in_range(ver, eff_range):
                    key = (proj, ver)
                    if key not in seen_proj:
                        seen_proj.add(key)
                        affected_projects.append({
                            "project": proj,
                            "version": ver,
                            "patched": patched,
                            "package": str(v.get("package") or ""),
                        })
                    if not matched_range:
                        matched_range = eff_range
                    if not matched_patched and patched:
                        matched_patched = patched
                    if not matched_pkg and v.get("package"):
                        matched_pkg = str(v.get("package"))

        if affected_projects:
            sev = str(adv.get("severity") or "low").lower().strip()
            if sev == "moderate":
                sev = "medium"
            rank = _CVE_SEVERITY_RANK.get(sev, 0)
            if rank > top_rank:
                top_rank = rank
                top_sev = sev
            applicable.append({
                "ghsa_id": str(adv.get("ghsa_id") or ""),
                "cve_id": str(adv.get("cve_id") or ""),
                "severity": sev,
                "summary": str(adv.get("summary") or ""),
                "html_url": str(adv.get("html_url") or ""),
                "published_at": str(adv.get("published_at") or ""),
                "package": matched_pkg,
                "vulnerable_version_range": matched_range,
                "first_patched_version": matched_patched,
                "affected_projects": affected_projects,
            })

    applicable.sort(
        key=lambda a: (
            -_CVE_SEVERITY_RANK.get(a.get("severity", "none"), 0),
            -len(a.get("affected_projects") or []),
            a.get("ghsa_id", ""),
        )
    )
    return {
        "applicable_advisories": applicable,
        "security_advisories_count": len(applicable),
        "highest_cve_severity": top_sev,
        "repo_advisories_count": repo_count,
    }


def is_enrichable_resource(resource: dict[str, Any]) -> bool:
    """Return True if a resource has a GitHub repo, npm package, or PyPI package that enrich-registry.py can fetch."""
    if not isinstance(resource, dict):
        return False
    url = str(resource.get("url") or "").strip().lower()
    if "github.com/" in url:
        m = re.search(r"github\.com/([^/\s#?]+)/([^/\s#?]+)", url)
        if m:
            return True
    if "npmjs.com/package/" in url or "pypi.org/project/" in url:
        return True
    pkg_ref = resource.get("package_ref")
    if isinstance(pkg_ref, dict) and (str(pkg_ref.get("npm") or "").strip() or str(pkg_ref.get("pypi") or "").strip()):
        return True
    return False


def recompute_resource_drift(resource: dict[str, Any], *, package_names: list[str] | None = None) -> dict[str, Any]:
    """Refresh version_drift, project_drifts, and version-filtered CVE fields in-place from cached auto_metrics + auto_experience."""
    am = resource.get("auto_metrics")
    if not isinstance(am, dict):
        return {}
    metrics = am.get("data")
    if not isinstance(metrics, dict) or not metrics:
        return {}

    ae = resource.get("auto_experience") if isinstance(resource.get("auto_experience"), dict) else {}
    project_versions = ae.get("project_versions") if isinstance(ae.get("project_versions"), dict) else {}
    used_versions = list(ae.get("versions_used") or [])

    latest_ver = str(
        metrics.get("npm_latest_version")
        or metrics.get("pypi_latest_version")
        or metrics.get("latest_release_tag")
        or ""
    ).strip()

    if latest_ver:
        metrics["version_drift"] = compute_version_drift(
            used_versions, latest_ver, project_versions=project_versions
        )
        metrics["project_drifts"] = compute_project_drifts(project_versions, latest_ver)
    else:
        metrics["version_drift"] = "unknown"
        metrics["project_drifts"] = []

    if "security_advisories" in metrics and isinstance(metrics["security_advisories"], list):
        pkgs = list(package_names or metrics.get("package_names") or [])
        pkg_ref = resource.get("package_ref") if isinstance(resource.get("package_ref"), dict) else {}
        for k in ("npm", "pypi"):
            val = str(pkg_ref.get(k) or "").strip()
            if val and val not in pkgs:
                pkgs.append(val)
        adv_eval = evaluate_advisories(
            metrics["security_advisories"],
            package_names=pkgs,
            project_versions=project_versions,
            used_versions=used_versions,
        )
        metrics["applicable_advisories"] = adv_eval["applicable_advisories"]
        metrics["security_advisories_count"] = adv_eval["security_advisories_count"]
        metrics["highest_cve_severity"] = adv_eval["highest_cve_severity"]
        metrics["repo_advisories_count"] = adv_eval["repo_advisories_count"]

    return metrics
