#!/usr/bin/env python3
"""Validate the SoftwareFactory feature-map, benchmark, and review contract for one project."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

FEATURE_ID_RE = re.compile(r"^[a-z][a-z0-9.-]+$")
SCENARIO_ID_RE = re.compile(r"^[a-z][a-z0-9-]+$")
BROAD_REPAIR_ROOTS = {".", "app", "src", "project-os", "app/apps", "app/packages"}
BROAD_SOURCE_ROOT_RE = re.compile(
    r"^(?:app/apps/[^/]+(?:/src(?:/(?:app|app/api|server|lib|background))?)?|app/packages/[^/]+(?:/src)?)$"
)
PROTECTED_REPAIR_RE = re.compile(
    r"^(?:app/e2e/verification(?:/|$)|project-os/verification(?:/|$)|app/scripts/verify-feature\.mjs$)|(?:\.(?:test|spec)\.[cm]?[jt]sx?$)"
)
SCORE_PILLARS = {
    "functional": 35,
    "security": 20,
    "uxBenchmark": 20,
    "reliability": 15,
    "aiQuality": 10,
}


def fail(message: str) -> int:
    print(f"feature map: {message}", file=sys.stderr)
    return 1


def safe_rel(value: object) -> bool:
    if not isinstance(value, str) or not value or "\\" in value or value.startswith("/"):
        return False
    return ".." not in value.split("/")


def is_bounded_repair_path(value: str) -> bool:
    normalized = value.rstrip("/")
    if not normalized or normalized in BROAD_REPAIR_ROOTS:
        return False
    if BROAD_SOURCE_ROOT_RE.match(normalized):
        return False
    if PROTECTED_REPAIR_RE.search(normalized):
        return False
    return True


def is_http_url(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    parsed = urlparse(value)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def validate_benchmark(feature_id: str, bench: object, project: Path) -> str | None:
    if not isinstance(bench, dict):
        return f"{feature_id}: benchmark must be an object"
    if not isinstance(bench.get("name"), str) or not bench["name"].strip():
        return f"{feature_id}: benchmark.name is required"
    if not is_http_url(bench.get("url")):
        return f"{feature_id}: benchmark.url must be a valid http(s) URL"
    if not isinstance(bench.get("autoReview"), bool):
        return f"{feature_id}: benchmark.autoReview must be boolean"
    max_age = bench.get("maxAgeDays")
    if max_age is not None and (not isinstance(max_age, int) or isinstance(max_age, bool) or not (1 <= max_age <= 365)):
        return f"{feature_id}: benchmark.maxAgeDays must be integer 1..365"
    captures = bench.get("captures")
    if captures is not None:
        if not isinstance(captures, list):
            return f"{feature_id}: benchmark.captures must be a list"
        for cap in captures:
            if not isinstance(cap, dict) or not safe_rel(cap.get("path")) or not str(cap["path"]).startswith("project-os/verification/"):
                return f"{feature_id}: invalid benchmark capture path"
            if not (project / cap["path"]).is_file():
                return f"{feature_id}: benchmark capture missing: {cap['path']}"
            if not isinstance(cap.get("label"), str) or not cap["label"].strip():
                return f"{feature_id}: benchmark capture label is required"
    criteria = bench.get("parityCriteria")
    if criteria is not None:
        if not isinstance(criteria, list):
            return f"{feature_id}: benchmark.parityCriteria must be a list"
        seen_cids = set()
        for item in criteria:
            if not isinstance(item, dict):
                return f"{feature_id}: parityCriteria entry must be an object"
            cid = item.get("id")
            if not isinstance(cid, str) or not SCENARIO_ID_RE.match(cid) or cid in seen_cids:
                return f"{feature_id}: invalid or duplicate parityCriteria id: {cid}"
            seen_cids.add(cid)
            if not isinstance(item.get("description"), str) or not item["description"].strip():
                return f"{feature_id}: parityCriteria description required"
    deltas = bench.get("intentionalDeltas")
    if deltas is not None:
        if not isinstance(deltas, list):
            return f"{feature_id}: benchmark.intentionalDeltas must be a list"
        for item in deltas:
            if not isinstance(item, dict):
                return f"{feature_id}: intentionalDeltas entry must be an object"
            if not isinstance(item.get("criterion"), str) or not item["criterion"].strip():
                return f"{feature_id}: intentionalDelta criterion is required"
            if not isinstance(item.get("reason"), str) or not item["reason"].strip():
                return f"{feature_id}: intentionalDelta requires non-empty reason"
    return None


def validate_review(feature_id: str, review: object, node_ids: set[str], scenario_ids: set[str]) -> str | None:
    if not isinstance(review, dict):
        return f"{feature_id}: review must be an object"
    if review.get("version") != 1 or review.get("featureId") != feature_id:
        return f"{feature_id}: review version/featureId mismatch"
    if review.get("reviewMode") not in {"benchmark_auto", "human_first"}:
        return f"{feature_id}: invalid reviewMode"
    ar = review.get("agentReview")
    if not isinstance(ar, dict) or ar.get("status") not in {"not_run", "passed", "needs_fix", "blocked"}:
        return f"{feature_id}: invalid agentReview"
    ar_score = ar.get("score")
    if ar_score is not None and (
        not isinstance(ar_score, (int, float))
        or isinstance(ar_score, bool)
        or not (0 <= ar_score <= 100)
    ):
        return f"{feature_id}: agentReview.score out of range"
    gates = ar.get("gates")
    if not isinstance(gates, dict):
        return f"{feature_id}: agentReview.gates missing"
    if ar["status"] == "passed":
        if not (
            gates.get("h1DeterministicPass") is True
            and gates.get("h2SecurityInvariants") is True
            and gates.get("h3SourceIntegrity") is True
        ):
            return f"{feature_id}: agentReview cannot pass unless H1, H2, and H3 hard gates all pass"
    breakdown = ar.get("breakdown")
    if not isinstance(breakdown, dict):
        return f"{feature_id}: agentReview.breakdown missing"
    for pillar, max_pts in SCORE_PILLARS.items():
        p = breakdown.get(pillar)
        if not isinstance(p, dict) or p.get("max") != max_pts:
            return f"{feature_id}: invalid breakdown.{pillar}"
        sc = p.get("score")
        if sc is not None and (not isinstance(sc, (int, float)) or isinstance(sc, bool) or not (0 <= sc <= max_pts)):
            return f"{feature_id}: breakdown.{pillar}.score out of range"

    hr = review.get("humanReview")
    if not isinstance(hr, dict) or hr.get("status") not in {"pending", "approved", "needs_fix", "deferred"}:
        return f"{feature_id}: invalid humanReview"
    notes = hr.get("notes")
    if not isinstance(notes, list):
        return f"{feature_id}: humanReview.notes must be a list"
    for note in notes:
        if not isinstance(note, dict):
            return f"{feature_id}: review note must be an object"
        ttype = note.get("targetType")
        tid = note.get("targetId")
        if ttype == "node" and tid not in node_ids:
            return f"{feature_id}: review note references unknown node '{tid}'"
        if ttype == "scenario" and tid not in scenario_ids:
            return f"{feature_id}: review note references unknown scenario '{tid}'"
        if ttype == "feature" and tid != feature_id:
            return f"{feature_id}: review note feature targetId mismatch"
        if ttype not in {"feature", "node", "scenario"}:
            return f"{feature_id}: invalid review note targetType"
        if note.get("severity") not in {"blocker", "major", "minor", "idea"}:
            return f"{feature_id}: invalid review note severity"
        if note.get("status") not in {"open", "resolved"}:
            return f"{feature_id}: invalid review note status"
        if not isinstance(note.get("text"), str) or not note["text"].strip():
            return f"{feature_id}: review note text is empty"
    if not isinstance(review.get("history"), list):
        return f"{feature_id}: review.history must be a list"
    return None


def main() -> int:
    if len(sys.argv) != 2:
        return fail("usage: validate-feature-map.py PROJECT_DIR")
    project = Path(sys.argv[1]).resolve()
    verification = project / "project-os" / "verification"
    index_path = verification / "feature-index.json"
    readme = verification / "README.md"
    if not readme.is_file() or not index_path.is_file():
        return fail("README.md or feature-index.json is missing")
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        return fail(f"invalid index: {error}")
    if index.get("version") != 1 or not isinstance(index.get("features"), list):
        return fail("index requires version 1 and a features array")

    ids = set()
    registered_specs = set()
    features_dir = verification / "features"
    reviews_dir = verification / "reviews"

    for entry in index["features"]:
        if not isinstance(entry, dict):
            return fail("feature registry entry must be an object")
        feature_id = entry.get("id")
        status = entry.get("status")
        spec_ref = entry.get("spec")
        if not isinstance(feature_id, str) or not FEATURE_ID_RE.match(feature_id) or feature_id in ids:
            return fail(f"feature IDs must be unique valid identifiers: {feature_id}")
        ids.add(feature_id)
        if status not in {"mapped", "covered"}:
            return fail(f"{feature_id}: status must be mapped or covered")
        if not safe_rel(spec_ref) or not spec_ref.startswith("features/") or not spec_ref.endswith(".json"):
            return fail(f"{feature_id}: invalid spec path")
        registered_specs.add(Path(spec_ref).name)
        spec_path = verification / spec_ref
        if not spec_path.is_file():
            return fail(f"{feature_id}: spec is missing")
        try:
            spec = json.loads(spec_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            return fail(f"{feature_id}: invalid spec: {error}")
        if spec.get("id") != feature_id or spec.get("status") != status:
            return fail(f"{feature_id}: registry/spec identity or status mismatch")
        for field in ("context", "flow", "scenarios", "coverage", "repairPaths"):
            if field not in spec:
                return fail(f"{feature_id}: missing {field}")
        if not safe_rel(spec["context"]) or not (project / spec["context"]).is_file():
            return fail(f"{feature_id}: context path is missing")

        flow = spec["flow"]
        if not isinstance(flow, list) or not flow:
            return fail(f"{feature_id}: flow must be a non-empty array")
        node_ids = set()
        for node in flow:
            nid = node.get("id") if isinstance(node, dict) else None
            if not isinstance(nid, str) or not nid or nid in node_ids:
                return fail(f"{feature_id}: duplicate or invalid flow node id")
            node_ids.add(nid)
            if not safe_rel(node.get("path")) or not (project / node["path"]).exists():
                return fail(f"{feature_id}: flow path is missing: {node.get('path')}")
        for node in flow:
            nxt = node.get("next")
            if not isinstance(nxt, list) or not all(t in node_ids for t in nxt):
                return fail(f"{feature_id}: invalid flow edge in node {node['id']}")

        scenarios = spec["scenarios"]
        if not isinstance(scenarios, list) or not scenarios:
            return fail(f"{feature_id}: scenarios must be a non-empty array")
        scenario_ids = set()
        covered_nodes = set()
        for sc in scenarios:
            sid = sc.get("id") if isinstance(sc, dict) else None
            if not isinstance(sid, str) or not SCENARIO_ID_RE.match(sid) or sid in scenario_ids:
                return fail(f"{feature_id}: duplicate or invalid scenario id: {sid}")
            scenario_ids.add(sid)
            sc_nodes = sc.get("nodes")
            if not isinstance(sc_nodes, list) or not sc_nodes or not all(n in node_ids for n in sc_nodes):
                return fail(f"{feature_id}: scenario {sid} references invalid flow nodes")
            covered_nodes.update(sc_nodes)
        if covered_nodes != node_ids:
            missing_nodes = sorted(node_ids - covered_nodes)
            return fail(f"{feature_id}: uncovered flow node(s): {', '.join(missing_nodes)}")

        coverage = spec["coverage"]
        if not isinstance(coverage, list) or not coverage:
            return fail(f"{feature_id}: coverage must be a non-empty array")
        cov_paths = set()
        for cov in coverage:
            cpath = cov.get("path") if isinstance(cov, dict) else None
            if not safe_rel(cpath) or not (project / cpath).exists():
                return fail(f"{feature_id}: coverage path is missing: {cpath}")
            if cpath in cov_paths:
                return fail(f"{feature_id}: duplicate coverage path: {cpath}")
            cov_paths.add(cpath)

        repair_paths = spec["repairPaths"]
        if not isinstance(repair_paths, list) or not repair_paths:
            return fail(f"{feature_id}: repairPaths must be a non-empty array")
        repair_set = set()
        for rpath in repair_paths:
            if not safe_rel(rpath) or not (project / rpath).exists():
                return fail(f"{feature_id}: repair path is missing: {rpath}")
            if not is_bounded_repair_path(rpath):
                return fail(f"{feature_id}: unbounded or protected repair path: {rpath}")
            if rpath in repair_set:
                return fail(f"{feature_id}: duplicate repair path: {rpath}")
            repair_set.add(rpath)

        if status == "covered" and not isinstance(spec.get("test"), str):
            return fail(f"{feature_id}: covered feature needs a test path")
        if isinstance(spec.get("test"), str) and (not safe_rel(spec["test"]) or not (project / spec["test"]).exists()):
            return fail(f"{feature_id}: test path is missing")

        if "benchmark" in spec and spec["benchmark"] is not None:
            err = validate_benchmark(feature_id, spec["benchmark"], project)
            if err:
                return fail(err)

        review_file = reviews_dir / f"{feature_id}.review.json"
        if review_file.is_file():
            try:
                rev = json.loads(review_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as error:
                return fail(f"{feature_id}: invalid review file: {error}")
            err = validate_review(feature_id, rev, node_ids, scenario_ids)
            if err:
                return fail(err)

    if features_dir.is_dir():
        disk_specs = {p.name for p in features_dir.glob("*.json")}
        orphans = sorted(disk_specs - registered_specs)
        if orphans:
            return fail(f"orphan feature spec(s) not in feature-index.json: {', '.join(orphans)}")

    if reviews_dir.is_dir():
        disk_reviews = {p.name.removesuffix(".review.json") for p in reviews_dir.glob("*.review.json")}
        orphan_reviews = sorted(disk_reviews - ids)
        if orphan_reviews:
            return fail(f"orphan review file(s) not in feature-index.json: {', '.join(orphan_reviews)}")

    print(f"feature map valid: {len(ids)} feature(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
