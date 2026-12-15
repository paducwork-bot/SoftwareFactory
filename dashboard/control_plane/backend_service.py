"""Pinned multi-runtime service discovery and synthetic REST contract validation for Mission."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import re
import tarfile
import tempfile
import urllib.request

from .backend_sandbox import TEMP
from .github_scout import run_static_safety_audit
from .mission_playbooks import scan_clean_room_compliance

MAX_BYTES = 8 * 1024 * 1024
PATH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,180}")
ENTRY = re.compile(r"(?:[a-zA-Z0-9_-]+/)*(?:[a-zA-Z0-9_-]+)\.[cm]?[jt]s")
PKG = r"(?:@[a-zA-Z0-9_-]+/)?[a-zA-Z0-9_-][a-zA-Z0-9_.-]*"
ROUTE = re.compile(r"""\b\w+\.(get|post|put|patch|delete)\s*\(\s*['"](/[a-zA-Z0-9_./:{}-]*)['"]""", re.I)
METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}


RUNTIME_ENTRY = re.compile(r"(?:[a-zA-Z0-9_]+/)*[a-zA-Z0-9_]+\.(?:py|go|java)")


def detect_runtime(tree, package):
    if "package.json" in tree:
        entry = entrypoint(package, tree)
        if entry:
            return "node", entry
    for entry in ("manage.py", "main.py", "app.py", "app/main.py", "src/main.py",
                  "main.go", "cmd/api/main.go", "cmd/server/main.go", "Main.java", "Server.java"):
        if entry in tree:
            if entry == "manage.py":
                return "django", entry
            return {"py": "fastapi", "go": "go", "java": "java"}[entry.split(".")[-1]], entry
    return "", ""


def entrypoint(package: dict, tree: dict) -> str:
    start = (package.get("scripts") or {}).get("start", "")
    options = [start.removeprefix("node ") if start.startswith("node ") else "", package.get("main", ""),
               "server.js", "src/server.js", "app.js", "src/index.js", "index.js", "src/server.ts", "src/index.ts"]
    for value in options:
        path = str(value).removeprefix("./")
        if ENTRY.fullmatch(path) and path in tree:
            return path
    return ""


def locked_install(files: dict[str, bytes]) -> dict:
    """Only send registry-pinned package metadata into the dependency fetch container."""
    pkg = json.loads(files["package.json"])
    deps = pkg.get("dependencies") or {}
    if not deps:
        return {}
    if "package-lock.json" not in files:
        raise ValueError("service_needs_npm_lock")
    lock = json.loads(files["package-lock.json"])
    packages = lock.get("packages") or {}
    if lock.get("lockfileVersion") not in (2, 3) or not 1 < len(packages) <= 1600:
        raise ValueError("unsupported_npm_lock")
    root = {"name": "sf-trial", "version": "1.0.0", "dependencies": deps}
    clean = {"": root}
    if packages.get("", {}).get("dependencies") != deps:
        raise ValueError("service_lock_mismatch")
    for path, meta in packages.items():
        if not path:
            continue
        if (not re.fullmatch(rf"node_modules/{PKG}(?:/node_modules/{PKG})*", path)
                or meta.get("link") or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+[a-zA-Z0-9+.-]*", meta.get("version", ""))
                or not re.fullmatch(rf"https://registry\.npmjs\.org/{PKG}/-/[\w.+-]+\.tgz", meta.get("resolved", ""))
                or not re.fullmatch(r"sha512-[A-Za-z0-9+/]{86}==", meta.get("integrity", ""))):
            raise ValueError("untrusted_npm_lock")
        clean[path] = {k: meta[k] for k in ("version", "resolved", "integrity", "dependencies", "dev",
                                           "optional", "optionalDependencies", "peerDependencies", "peerDependenciesMeta",
                                           "os", "cpu") if k in meta}
    for meta in clean.values():
        for key in ("dependencies", "optionalDependencies", "peerDependencies"):
            for name, constraint in meta.get(key, {}).items():
                if not re.fullmatch(PKG, name) or not re.fullmatch(r"[A-Za-z0-9~^*|<>=. +_-]{1,140}", constraint):
                    raise ValueError("untrusted_npm_spec")
    return {"package.json": root, "package-lock.json": {"lockfileVersion": 3, "packages": clean}}


def _archive(repo, sha, wanted, check):
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", repo) or not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("invalid_repo")
    url = f"https://codeload.github.com/{repo}/tar.gz/{sha}"
    with urllib.request.urlopen(url, timeout=12) as response:
        raw = response.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("service_archive_too_large")
    try:
        return _archive_files(raw, wanted, check)
    except (tarfile.TarError, EOFError) as exc:
        raise ValueError("service_archive_invalid") from exc


def _archive_files(raw, wanted, check):
    files = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r|gz") as archive:
        for idx, member in enumerate(archive):
            check()
            if idx > 5000 or archive.offset > MAX_BYTES * 4:
                raise ValueError("service_archive_limit")
            path = member.name.partition("/")[2]
            if path not in wanted:
                continue
            if not member.isfile() or member.size != wanted[path]["size"] or path in files:
                raise ValueError("service_archive_mismatch")
            files[path] = archive.extractfile(member).read()
    return files


def inspect_service(row, tree, package, docs, target, read, check):
    runtime, entry = detect_runtime(tree, package)
    if not entry:
        return None
    suffixes = {"node": r"[cm]?[jt]s|json|sql", "go": "go|mod|sum|json|sql",
                "java": "java|json|sql"}.get(runtime, "py|json|sql")
    wanted = {}
    for path, node in tree.items():
        if (not PATH.fullmatch(path) or ".." in path or "//" in path or "/." in path
                or re.search(r"(^|/)(tests?|__tests__|docs|examples?|fixtures|coverage|dist|build|vendor|node_modules|public)(/|$)", path)
                or not re.search(rf"\.(?:{suffixes})$", path)
                or re.search(r"\.(?:test|spec|min|d)\.", path)):
            continue
        if node["size"] > (2 * 1024 * 1024 if path == "package-lock.json" else 131072):
            raise ValueError("service_file_too_large")
        wanted[path] = node
    if (entry not in wanted or (runtime == "node" and "package.json" not in wanted) or len(wanted) > 225
            or sum(n["size"] for n in wanted.values()) > MAX_BYTES):
        raise ValueError("service_size_limit")
    if any("/" in p and Path(p).name.lower().startswith(("license", "copying", "notice")) for p in tree):
        raise ValueError("service_nested_license")
    if len(wanted) <= 8 and all(n["size"] <= 131072 for n in wanted.values()):
        files = {p: read(p) for p in wanted}
    else:
        files = _archive(row["repo"], row["sha"], wanted, check)
    if files.keys() != wanted.keys():
        raise ValueError("service_missing_files")
    routes, tables, fields = set(), set(), set()
    listens = False
    uses_redis = uses_pg = False
    with tempfile.TemporaryDirectory(dir=TEMP, prefix="sf-service-audit-") as tmp:
        for name, data in files.items():
            if hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest() != wanted[name]["sha"]:
                raise ValueError("service_blob_mismatch")
            text = data.decode()
            if any(x.strip() != row["license"] for x in re.findall(r"SPDX-License-Identifier:\s*([^\n*]+)", text)):
                raise ValueError("service_file_license")
            if name.endswith((".js", ".ts", ".mjs", ".cjs", ".mts", ".cts")):
                listens |= bool(re.search(r"\.listen\s*\(", text))
                routes.update(f"{m.upper()} {p}" for m, p in ROUTE.findall(text))
                routes.update(f"{m} {p}" for m, p in re.findall(
                    r"""\broute\(\s*['"](GET|POST|PUT|DELETE|PATCH)['"]\s*,\s*['"](/[\w./:-]*)['"]""", text))
                fields.update(re.findall(r"\b(?:input|req\.body|body|data)\.([a-zA-Z_]\w{0,50})", text))
                routes.update(f"{m} {p}" for m, p in re.findall(r"""['"](GET|POST|PUT|DELETE|PATCH) (/[\w./:-]*)['"]""", text))
            if name.endswith((".py", ".go", ".java")):
                listens |= bool(re.search(r"FastAPI\s*\(|execute_from_command_line|ListenAndServe|HttpServer\.create", text))
                uses_redis |= bool(re.search(r"\b(?:import redis|REDIS_URL|redis\.Redis)\b", text))
                uses_pg |= bool(re.search(r"\b(?:psycopg|DATABASE_URL|django\.db\.backends\.postgresql)\b", text))
                routes.update(f"{m.upper()} {p}" for m, p in ROUTE.findall(text))
                routes.update(f"{m or '?'} /{p.lstrip('/')}" for m, p in re.findall(
                    r"""(?:HandleFunc|createContext|path)\(\s*['"](?:(GET|POST|PUT|PATCH|DELETE) )?([\w./:{}<>-]*)['"]""", text))
            if not name.endswith(".json"):
                tables.update(re.findall(r"(?i)create\s+table\s+(?:if\s+not\s+exists\s+)?([a-zA-Z_]\w*)", text))
            dest = Path(tmp) / name
            dest.parent.mkdir(exist_ok=True, parents=True)
            dest.write_bytes(data)
        if not listens:
            return None
        if not run_static_safety_audit(tmp)["ok"] or not scan_clean_room_compliance(tmp, target)["passed"]:
            raise ValueError("service_audit_failed")
    if runtime == "node":
        locked_install(files)
    deps = (package.get("dependencies") or {}) if runtime == "node" else {}
    postgres = uses_pg or bool(set(deps) & {"pg", "postgres", "pg-promise", "pg-native"})
    return {"runtime": runtime, "redis": uses_redis or bool(set(deps) & {"redis", "ioredis"}),
            "files": {**files, **docs}, "entry": entry, "postgres": postgres,
            "routes": sorted(routes)[:40], "tables": sorted(tables)[:30], "fields": sorted(fields)[:40]}


def reference_paths(mission):
    """Pass path templates to the architect, never raw request data or query strings."""
    discovered = (mission.get("summary", {}).get("discovery") or {}).get("discovered_routes", [])
    return sorted({p.split("?")[0] for p in discovered if isinstance(p, str)
                   and re.fullmatch(r"/api/[A-Za-z0-9_./:{}$-]{1,120}", p.split("?")[0])
                   and ".." not in p and "//" not in p})[:25]


def validate_contract(spec, required, reference=()):
    cases = spec.get("cases")
    if (not isinstance(cases, list) or not 2 <= len(cases) <= 8 or len(json.dumps(cases)) > 16384
            or spec.get("obligation") not in required or not str(spec["obligation"]).startswith("api:")):
        raise ValueError("invalid_service_contract")
    if reference and spec.get("target_path") not in reference:
        raise ValueError("unmatched_reference_api")
    # Contracts are persisted and replayed. Never stage authentication material.
    if re.search(r'(?i)"(?:password|passwd|authorization|cookie|access[_-]?token|refresh[_-]?token|api[_-]?key|secret)"\s*:', json.dumps(cases)):
        raise ValueError("sensitive_contract")
    paths = set()
    for case in cases:
        method, path, expected = case["method"], case["path"], case["expected"]
        if (method not in METHODS or not re.fullmatch(r"/[a-zA-Z0-9_./?=&%-]{0,250}", path)
                or "//" in path or ".." in path or (method == "GET" and "body" in case)
                or re.search(r"(?i)[?&](?:password|token|secret|access_token|api[_-]?key|cookie)=", path)
                or type(expected["status"]) is not int or not 200 <= expected["status"] <= 499
                or set(expected) != {"status", "body"} or set(case) - {"method", "path", "body", "expected"}):
            raise ValueError("invalid_service_case")
        paths.add((method, path))
    if (not any(200 <= c["expected"]["status"] < 300 and c["expected"]["body"] not in (None, {}, [])
                for c in cases) or len(paths) < 2
            or len({json.dumps(c["expected"], sort_keys=True) for c in cases}) < 2):
        raise ValueError("weak_service_contract")
    return cases


def matches(actual, expected):
    """Required object fields must match. Extra generated IDs/timestamps are allowed."""
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return all(k in actual and matches(actual[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(matches(a, b) for a, b in zip(actual, expected))
    return actual == expected
