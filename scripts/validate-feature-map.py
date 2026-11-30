#!/usr/bin/env python3
"""Validate the minimal factory feature-map contract for one project."""

from __future__ import annotations

import json
import sys
from pathlib import Path


def fail(message: str) -> int:
    print(f"feature map: {message}", file=sys.stderr)
    return 1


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
        index = json.loads(index_path.read_text())
    except (OSError, json.JSONDecodeError) as error:
        return fail(f"invalid index: {error}")
    if index.get("version") != 1 or not isinstance(index.get("features"), list):
        return fail("index requires version 1 and a features array")
    ids = set()
    for entry in index["features"]:
        if not isinstance(entry, dict):
            return fail("feature registry entry must be an object")
        feature_id = entry.get("id")
        status = entry.get("status")
        spec_ref = entry.get("spec")
        if not isinstance(feature_id, str) or feature_id in ids:
            return fail("feature IDs must be unique strings")
        ids.add(feature_id)
        if status not in {"mapped", "covered"}:
            return fail(f"{feature_id}: status must be mapped or covered")
        if not isinstance(spec_ref, str) or not spec_ref.startswith("features/"):
            return fail(f"{feature_id}: invalid spec path")
        spec_path = verification / spec_ref
        if not spec_path.is_file():
            return fail(f"{feature_id}: spec is missing")
        try:
            spec = json.loads(spec_path.read_text())
        except (OSError, json.JSONDecodeError) as error:
            return fail(f"{feature_id}: invalid spec: {error}")
        if spec.get("id") != feature_id or spec.get("status") != status:
            return fail(f"{feature_id}: registry/spec identity or status mismatch")
        for field in ("context", "flow", "scenarios", "coverage", "repairPaths"):
            if field not in spec:
                return fail(f"{feature_id}: missing {field}")
        context = project / spec["context"]
        if not context.is_file():
            return fail(f"{feature_id}: context path is missing")
        for node in spec["flow"]:
            if not (project / node["path"]).exists():
                return fail(f"{feature_id}: flow path is missing: {node['path']}")
        for entry in spec["coverage"]:
            if not (project / entry["path"]).exists():
                return fail(f"{feature_id}: coverage path is missing: {entry['path']}")
        for path in spec["repairPaths"]:
            if not (project / path).exists():
                return fail(f"{feature_id}: repair path is missing: {path}")
        if status == "covered" and not isinstance(spec.get("test"), str):
            return fail(f"{feature_id}: covered feature needs a test path")
        if isinstance(spec.get("test"), str) and not (project / spec["test"]).exists():
            return fail(f"{feature_id}: test path is missing")
    print(f"feature map valid: {len(ids)} feature(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
