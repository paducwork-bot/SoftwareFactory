"""Small, deterministic decision layer. No repository access or code execution."""
from __future__ import annotations

import hashlib
from itertools import combinations
import json
import re

# Ratios for measured criteria only. Missing evidence of scalability earns no bonus.
_WEIGHTS = {
    # behavior, customization, integration, latency, memory, maintenance, documentation
    "ecommerce_marketplace": (30, 15, 15, 10, 5, 10, 5),
    "learning_platform": (30, 20, 15, 5, 10, 10, 5),
    "saas_dashboard": (25, 15, 15, 10, 10, 10, 5),
    "trading_terminal": (25, 10, 10, 25, 10, 10, 5),
}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False,
                                     separators=(",", ":")).encode()).hexdigest()


def common_contracts(contracts, catalog, required, holdouts):
    """Freeze a single public workload per obligation before running any candidate."""
    shared, result = {}, []
    for spec in contracts[:12] if isinstance(contracts, list) else ():
        if not isinstance(spec, dict):
            continue
        key, repo = spec.get("obligation"), spec.get("repo")
        if not isinstance(key, str) or not isinstance(repo, str):
            continue
        kind = spec.get("kind", "function")
        if key not in required or repo not in catalog or kind not in ("docker", "http", "function"):
            continue
        docker = kind == "docker"
        if docker and "docker_service" not in catalog[repo]:
            continue
        if not docker and (not isinstance(spec.get("symbol"), str) or not isinstance(spec.get("path"), str)
                           or spec["symbol"] not in catalog[repo].get(spec["path"], [])):
            continue
        cases = spec.get("cases")
        if not isinstance(cases, list) or not 2 <= len(cases) <= (8 if docker else 6):
            continue
        if not all(isinstance(c, dict) and "expected" in c for c in cases):
            continue
        base = shared.setdefault(key, spec)
        if base.get("kind", "function") != kind:
            continue
        cases0 = base["cases"]
        if docker:
            if (spec.get("target_path") != base.get("target_path")
                    or [c.get("method") for c in cases] != [c.get("method") for c in cases0]):
                continue
            # Preserve only candidate routing. Inputs, expected results and order stay fixed.
            paths = {}
            if any(paths.setdefault(str(c.get("path")), d.get("path")) != d.get("path")
                   for c, d in zip(cases0, cases)):
                continue
            cases = [{**c, "path": paths[str(c.get("path"))]} for c in cases0]
        else:
            cases = cases0
        extra = holdouts.get(key, [])
        if not isinstance(extra, list) or not all(isinstance(c, dict) for c in extra):
            continue
        if docker:
            extra = [{**c, "path": paths.get(str(c.get("path")), c.get("path"))} for c in extra]
        result.append({**spec, "cases": cases + extra, "suite": digest([key, kind, cases0, holdouts.get(key)])[:16],
                       "holdouts": len(extra)})
    return result


def _memory(samples):
    total = 0
    for sample in samples:
        m = re.match(r"([\d.]+)([KMGT]?i?B)", sample)
        if not m or m[2] not in ("B", "KiB", "MiB", "GiB"):
            return None
        total += float(m[1]) * 1024 ** (("B", "KiB", "MiB", "GiB").index(m[2]) - 2)
    return round(total, 2) if samples else None


def rank(row, files, domain):
    points, tests = row["points"], row["benchmarks"]
    ms = sum(t["elapsed_ms"] for t in tests)
    ram = _memory(tests[0].get("memory_samples", []))
    size = sum(map(len, files.values()))
    costs = row.get("service", {})
    deps = int(bool(costs.get("postgres"))) + int(bool(costs.get("redis")))
    routes = {tuple(r.split()[:2]) for t in tests for r in t.get("routes", [])}
    n = len(tests)
    build = 4 * n + 2 * len(routes) + 3 * deps
    reuse = 2 * n + len(routes) + 2 * deps + (len(files) - 1) // 25 + size // 524288
    weights = _WEIGHTS.get(domain, _WEIGHTS["saas_dashboard"])
    metrics = (points["functional"]/35, points["customization"]/20, points["integration"]/15,
               1/(1+ms/5000), 1/(1+ram/256) if ram is not None else None,
               points["maintenance"]/15, points["documentation"]/5)
    pairs = [(w, x) for w, x in zip(weights, metrics) if x is not None]
    quality = 100 * sum(w*x for w, x in pairs) / sum(w for w, _ in pairs)
    history = row.get("history", {})
    bonus = history.get("weight", 0) if history.get("successes", 0) + history.get("fallbacks", 0) >= 3 else 0
    if history.get("mean_trial_ms") and history.get("successes", 0) >= 6:
        row.update(predicted_ms=history["mean_trial_ms"], prediction_error_ms=ms-history["mean_trial_ms"])
    row.update(rank_score=round(min(100, quality+bonus), 2), file_count=len(files), source_bytes=size,
               trial_ms=ms, memory_mib=ram, build_units=build, reuse_units=reuse)


def scope(row):
    return {t["obligation"] for t in row["benchmarks"]}


def choose(rows, required, multi, *, prefer_reuse=False):
    """At most seven combinations. Cover distinct obligations, avoid duplicate owners and expensive bundles."""
    unit = {k: 4 for k in required}
    for row in rows:
        for key in scope(row):
            unit[key] = max(unit[key], row["build_units"] / len(scope(row)))
    build = sum(unit.values())
    choices = {"custom": {"effort": build, "covered": 0, "repos": []}}
    best, winner = (0,), ()
    for count in range(1, min(len(rows), 3 if multi else 1)+1):
        for group in combinations(rows, count):
            keys = set().union(*(scope(r) for r in group))
            if len(keys) != sum(len(scope(r)) for r in group) or len({r["repo"] for r in group}) != count:
                continue
            if sum(r["decision"] == "foundation" for r in group) > 1:
                continue
            endpoints = [p for r in group for p in r.get("service", {}).get("public_routes", [])]
            if len(endpoints) != len(set(endpoints)):
                continue
            cost = sum(unit[k] for k in required if k not in keys) + sum(r["reuse_units"] for r in group)
            cost += count-1  # joining two codebases incurs extra review and integration work
            label = "multi_repo" if count > 1 else "reuse" if len(keys) == len(required) else "hybrid"
            value = (len(keys), round(sum(r["rank_score"] * len(scope(r)) for r in group)/len(keys) - cost, 2),
                     -count, -sum(r["source_bytes"] for r in group))
            if label not in choices or value > choices[label]["rank"]:
                choices[label] = {"rank": value, "effort": cost, "covered": len(keys), "repos": [r["repo"] for r in group]}
            economical = cost <= build and all(r["reuse_units"] <= r["build_units"] for r in group)
            if value > best and (prefer_reuse or economical):
                best, winner = value, group
    for opt in choices.values():
        opt.pop("rank", None)
    covered = set().union(*(scope(r) for r in winner))
    for row in rows:
        if row in winner:
            row["role"] = "champion"
        else:
            row["reason"] = "overlapping_scope" if scope(row) & covered else "integration_cost_or_limit"
    for champion in winner:
        alternatives = [r for r in rows if r not in winner and scope(r) == scope(champion)
                        and r["decision"] == champion["decision"]]
        if alternatives:
            fallback = max(alternatives, key=lambda r: r["rank_score"])
            fallback["role"] = "fallback"
            champion["fallback_repo"] = fallback["repo"]
            champion["fallback_sha"] = fallback["sha"]
    return winner, choices
