#!/usr/bin/env python3
"""
Software Factory — Unified Project Knowledge Scanner
====================================================
Lightweight, zero-dependency code/config/git scanner that produces a unified
Project Workspace overview for any canonical project in SoftwareFactory.

Distinguishes three data provenances explicitly:
  - observed: discovered directly from repo code, SQL/schema, git, and config files
  - declared: authored intent from project-os/verification feature manifests & reviews
  - verified: evidence from automated gates, tests, and agent/human reviews

Security invariant: NEVER reads or exposes secret values from `.env` / `.env.local`.
Environment variable names are scanned strictly from `.env.example` / `.env.sample`
/ `.env.template` and `wrangler.toml` bindings.
"""

from __future__ import annotations

import collections
import hashlib
import json
import os
import re
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

SKIP_DIRS = {
    ".git",
    "node_modules",
    ".next",
    "dist",
    "build",
    "out",
    ".venv",
    "venv",
    "__pycache__",
    ".turbo",
    "coverage",
    ".plasmo",
    ".expo",
    ".cache",
    ".wrangler",
    ".wrangler-config",
    "referral",
    "referrals",
    "reference",
    "references",
    "vendor",
    "tmp",
    "logs",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "playwright-report",
    "test-results",
    ".mission-artifacts",
}

AUTH_SIGNAL_PATTERNS = [
    ("session", re.compile(r"\b(getSession|getServerSession|resolveSession|requireSession|validateSession|auth\.api\.getSession|verifySession)\b")),
    ("auth-guard", re.compile(r"\b(requireAuth|requireUser|authenticateRequest|withAuth|verifyAuth|getAuthenticatedUser|getCurrentUser|ensureAuth|verifyAccessToken|verifyToken|jwtVerify)\b")),
    ("supabase-auth", re.compile(r"\b(supabase\.auth\.getUser|createServerClient)\b")),
    ("bearer/header", re.compile(r"(authorization|x-api-key|x-cron-secret|webhook-signature|paddle-signature|stripe-signature)", re.I)),
]

BILLING_SIGNAL_RE = re.compile(r"\b(entitlement|quota|reserveQuota|checkQuota|subscription|billing|planTier|isPro|tier)\b", re.I)
RATELIMIT_SIGNAL_RE = re.compile(r"\b(rateLimit|rate_limit|checkRateLimit|enforceRateLimit|ratelimit)\b", re.I)

EXTERNAL_DEP_MAP: list[tuple[str, str, str]] = [
    ("pg", "PostgreSQL", "database"),
    ("@neondatabase/serverless", "Neon PostgreSQL", "database"),
    ("postgres", "PostgreSQL", "database"),
    ("@supabase/supabase-js", "Supabase", "database"),
    ("prisma", "Prisma ORM", "database"),
    ("@prisma/client", "Prisma ORM", "database"),
    ("drizzle-orm", "Drizzle ORM", "database"),
    ("better-sqlite3", "SQLite", "database"),
    ("sqlite3", "SQLite", "database"),
    ("openai", "OpenAI API", "ai"),
    ("@anthropic-ai/sdk", "Anthropic Claude", "ai"),
    ("@google/genai", "Google Gemini API", "ai"),
    ("@google/generative-ai", "Google Gemini API", "ai"),
    ("ai", "Vercel AI SDK", "ai"),
    ("stripe", "Stripe Billing", "billing"),
    ("@paddle/paddle-node-sdk", "Paddle Billing", "billing"),
    ("@paddle/paddle-js", "Paddle Billing", "billing"),
    ("better-auth", "Better Auth", "auth"),
    ("next-auth", "NextAuth", "auth"),
    ("@clerk/nextjs", "Clerk Auth", "auth"),
    ("ioredis", "Redis", "cache"),
    ("@upstash/redis", "Upstash Redis", "cache"),
    ("resend", "Resend Email", "messaging"),
    ("nodemailer", "SMTP Email", "messaging"),
    ("@sentry/nextjs", "Sentry", "observability"),
    ("@sentry/node", "Sentry", "observability"),
    ("playwright", "Playwright", "automation"),
    ("puppeteer", "Puppeteer", "automation"),
    ("telegraf", "Telegram Bot", "messaging"),
    ("grammy", "Telegram Bot", "messaging"),
    ("wrangler", "Cloudflare Workers", "cloud"),
    ("hono", "Hono Framework", "backend"),
    ("express", "Express", "backend"),
    ("fastify", "Fastify", "backend"),
]

_CACHE_LOCK = threading.Lock()
_CACHE: collections.OrderedDict[str, tuple[float, dict[str, Any]]] = collections.OrderedDict()
_CACHE_TTL_SECONDS = 30.0
_CACHE_MAX_ENTRIES = 32


def _strip_dot_slash(s: str) -> str:
    while s.startswith("./"):
        s = s[2:]
    return s


def _should_skip_dir(name: str) -> bool:
    if name in SKIP_DIRS:
        return True
    if name.startswith(".chrome-") or name.startswith(".wrangler"):
        return True
    return False


def _walk_project_files(proj_dir: Path, max_files: int = 4000) -> list[Path]:
    """Fast pruned os.scandir walker avoiding double lstat() calls per file."""
    files: list[Path] = []
    if not proj_dir.is_dir():
        return files
    root_ignore: set[str] = set()
    ign_file = proj_dir / ".sfignore"
    if ign_file.is_file():
        try:
            for raw in ign_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw.strip().strip("/")
                if line and not line.startswith("#") and "/" not in line and "\\" not in line:
                    root_ignore.add(line)
        except OSError:
            pass
    root_str = str(proj_dir)

    def _walk(cur_path: str) -> None:
        if len(files) >= max_files:
            return
        try:
            with os.scandir(cur_path) as it:
                dirs: list[tuple[str, str]] = []
                local_files: list[tuple[str, str]] = []
                for de in it:
                    name = de.name
                    try:
                        if de.is_symlink():
                            continue
                        if de.is_dir(follow_symlinks=False):
                            if not _should_skip_dir(name) and not name.startswith((".venv", "venv-")) and not (cur_path == root_str and name in root_ignore):
                                dirs.append((name, de.path))
                        elif de.is_file(follow_symlinks=False):
                            local_files.append((name, de.path))
                    except OSError:
                        continue
        except OSError:
            return
        local_files.sort(key=lambda pair: pair[0])
        for _, fpath in local_files:
            files.append(Path(fpath))
            if len(files) >= max_files:
                return
        dirs.sort(key=lambda pair: pair[0])
        for _, dpath in dirs:
            _walk(dpath)
            if len(files) >= max_files:
                return

    _walk(str(proj_dir))
    return files


def _read_text_safe(path: Path, max_bytes: int = 256 * 1024) -> str:
    try:
        with path.open("rb") as fh:
            data = fh.read(max_bytes)
        return data.decode("utf-8", errors="replace")
    except OSError:
        return ""


def _rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _match_path_to_features(rel_path: str, features: list[dict[str, Any]]) -> list[str]:
    norm = _strip_dot_slash(rel_path)
    matched: list[str] = []
    for f in features:
        fid = f.get("id")
        if not fid:
            continue
        spec = f.get("spec") or {}
        hit = False
        for node in spec.get("flow") or []:
            np = _strip_dot_slash(str(node.get("path") or ""))
            if not np:
                continue
            if norm == np or norm.endswith("/" + np) or np.endswith("/" + norm):
                hit = True
                break
        if not hit:
            for rp in spec.get("repairPaths") or []:
                rp_clean = _strip_dot_slash(str(rp or "")).rstrip("/")
                if not rp_clean:
                    continue
                if norm == rp_clean or norm.startswith(rp_clean + "/") or norm.endswith("/" + rp_clean):
                    hit = True
                    break
        if not hit:
            for cov in spec.get("coverage") or []:
                cp = _strip_dot_slash(str(cov.get("path") or ""))
                if cp and (norm == cp or norm.endswith("/" + cp)):
                    hit = True
                    break
        if hit and fid not in matched:
            matched.append(fid)
    return matched


def _compute_shared_hotspots(features: list[dict[str, Any]]) -> list[dict[str, Any]]:
    file_to_features: dict[str, set[str]] = {}
    for f in features:
        fid = f.get("id")
        if not fid:
            continue
        for node in (f.get("spec") or {}).get("flow") or []:
            np = _strip_dot_slash(str(node.get("path") or ""))
            if np:
                file_to_features.setdefault(np, set()).add(fid)
    return [
        {"path": p, "feature_ids": sorted(fset), "count": len(fset)}
        for p, fset in sorted(file_to_features.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        if len(fset) >= 2
    ][:15]


# ── 1. Git Changes & Blast Radius Scanner ────────────────────────────────────

_CACHED_GIT_BIN: str | None = None


def _get_cached_git_bin() -> str:
    global _CACHED_GIT_BIN
    if _CACHED_GIT_BIN is not None:
        return _CACHED_GIT_BIN
    for cand in (
        "/opt/homebrew/bin/git",
        "/Library/Developer/CommandLineTools/usr/bin/git",
        "/usr/local/bin/git",
    ):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            _CACHED_GIT_BIN = cand
            return cand
    _CACHED_GIT_BIN = "git"
    return _CACHED_GIT_BIN


def _scan_changes_and_impact(proj_dir: Path, features: list[dict[str, Any]]) -> dict[str, Any]:
    shared_hotspots = _compute_shared_hotspots(features)
    git_root = proj_dir
    if not (proj_dir / ".git").exists():
        # Check if app/ subfolder is the git repo
        if (proj_dir / "app" / ".git").exists():
            git_root = proj_dir / "app"
        else:
            return {
                "provenance": "observed",
                "has_git": False,
                "branch": None,
                "dirty_count": 0,
                "dirty_files": [],
                "recent_commits": [],
                "impacted_features": [],
                "unmapped_dirty_files": [],
                "shared_hotspots": shared_hotspots,
            }

    git_bin = _get_cached_git_bin()
    git_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}

    def run_git(args: list[str]) -> str:
        try:
            r = subprocess.run(
                [git_bin, "-C", str(git_root), "-c", "core.quotepath=false", *args],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=4,
                env=git_env,
            )
            return r.stdout if r.returncode == 0 else ""
        except Exception:
            return ""

    # Read branch directly from .git/HEAD (0.02ms), run status & log in parallel
    branch = ""
    head_file = git_root / ".git" / "HEAD"
    if head_file.is_file():
        try:
            htxt = head_file.read_text(encoding="utf-8", errors="ignore").strip()
            if htxt.startswith("ref: refs/heads/"):
                branch = htxt[len("ref: refs/heads/"):]
            elif htxt:
                branch = "HEAD"
        except OSError:
            pass
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_status = pool.submit(run_git, ["status", "--porcelain=v1", "-uall"])
        f_log = pool.submit(run_git, ["log", "-n", "8", "--pretty=format:%h|%ad|%an|%s", "--date=short"])
        if not branch:
            branch = run_git(["rev-parse", "--abbrev-ref", "HEAD"]).strip() or "HEAD"
        status_out = f_status.result()
        log_out = f_log.result()
    prefix = "" if git_root == proj_dir else _rel(git_root, proj_dir) + "/"

    dirty_files: list[dict[str, Any]] = []
    impact_map: dict[str, list[str]] = {}
    unmapped_dirty: list[str] = []

    for line in status_out.splitlines():
        if len(line) < 4:
            continue
        code = line[:2]
        raw_path = line[3:].strip()
        if " -> " in raw_path:
            raw_path = raw_path.split(" -> ", 1)[1].strip()
        raw_path = raw_path.strip('"')
        full_rel = prefix + raw_path
        fids = _match_path_to_features(full_rel, features)
        status_label = (
            "untracked" if code == "??"
            else "deleted" if "D" in code
            else "added" if "A" in code
            else "modified"
        )
        dirty_files.append({
            "path": full_rel,
            "code": code.strip() or "M",
            "status": status_label,
            "feature_ids": fids,
        })
        if fids:
            for fid in fids:
                impact_map.setdefault(fid, []).append(full_rel)
        else:
            unmapped_dirty.append(full_rel)

    recent_commits: list[dict[str, Any]] = []
    for line in log_out.splitlines():
        parts = line.split("|", 3)
        if len(parts) == 4:
            recent_commits.append({
                "hash": parts[0],
                "date": parts[1],
                "author": parts[2],
                "subject": parts[3],
            })

    impacted_features = [
        {"feature_id": fid, "files": flist, "count": len(flist)}
        for fid, flist in sorted(impact_map.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    ]

    return {
        "provenance": "observed",
        "has_git": True,
        "branch": branch,
        "dirty_count": len(dirty_files),
        "dirty_files": dirty_files[:80],
        "recent_commits": recent_commits,
        "impacted_features": impacted_features,
        "unmapped_dirty_files": unmapped_dirty[:50],
        "shared_hotspots": shared_hotspots,
    }


# ── 2. Database Schema & Auto-ERD Scanner ────────────────────────────────────

_SQL_CREATE_TABLE_RE = re.compile(
    r"CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?\s+([`\"'\w\.]+)\s*\(",
    re.I,
)
_SQL_ALTER_ADD_COL_RE = re.compile(
    r"ALTER\s+TABLE(?:\s+IF\s+EXISTS)?\s+(?:ONLY\s+)?([`\"'\w\.]+)\s+ADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?([`\"\w]+)\s+([^;,\n]+)",
    re.I,
)
_SQL_REF_RE = re.compile(
    r"REFERENCES\s+([`\"'\w\.]+)\s*(?:\(\s*([`\"\w]+)\s*\))?",
    re.I,
)
_SQL_TBL_FK_RE = re.compile(
    r"FOREIGN\s+KEY\s*\(\s*([`\"\w,\s]+)\s*\)\s*REFERENCES\s+([`\"'\w\.]+)\s*(?:\(\s*([`\"\w,\s]+)\s*\))?",
    re.I,
)
_SQL_INDEX_RE = re.compile(
    r"CREATE\s+(?:UNIQUE\s+)?INDEX(?:\s+CONCURRENTLY)?(?:\s+IF\s+NOT\s+EXISTS)?\s+([`\"\w\.]+)\s+ON\s+([`\"'\w\.]+)",
    re.I,
)
_PRISMA_MODEL_RE = re.compile(r"model\s+(\w+)\s*\{(.*?)\}", re.S)


def _clean_ident(raw: str) -> tuple[str, str]:
    cleaned = raw.strip().strip('`"\'')
    if "." in cleaned:
        sc, tbl = cleaned.split(".", 1)
        return sc.strip('`"\''), tbl.strip('`"\'')
    return "public", cleaned


def _extract_balanced_parens(text: str, open_idx: int) -> str:
    depth = 0
    in_single = False
    in_double = False
    start = open_idx + 1
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return text[start:i]
        i += 1
    return ""


def _split_top_level_commas(body: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_single = False
    in_double = False
    for ch in body:
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                item = "".join(buf).strip()
                if item:
                    parts.append(item)
                buf = []
                continue
        buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _strip_sql_comments(sql: str) -> str:
    """Strip SQL `--` and `/* ... */` comments only outside string/identifier literals."""
    out: list[str] = []
    i = 0
    n = len(sql)
    in_single = False
    in_double = False
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if in_single:
            out.append(ch)
            if ch == "'":
                if nxt == "'":
                    out.append(nxt)
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            out.append(ch)
            if ch == '"':
                if nxt == '"':
                    out.append(nxt)
                    i += 2
                    continue
                in_double = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            out.append(ch)
            i += 1
        elif ch == '"':
            in_double = True
            out.append(ch)
            i += 1
        elif ch == "-" and nxt == "-":
            i += 2
            while i < n and sql[i] != "\n":
                i += 1
        elif ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (sql[i] == "*" and sql[i + 1] == "/"):
                i += 1
            i = min(n, i + 2)
            out.append(" ")
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _scan_database(proj_dir: Path, files: list[Path], features: list[dict[str, Any]]) -> dict[str, Any]:
    tables: dict[tuple[str, str], dict[str, Any]] = {}
    relations: list[dict[str, Any]] = []
    rel_seen: set[tuple[str, str, str, str]] = set()
    migrations: list[str] = []
    engines: set[str] = set()

    def ensure_table(schema: str, name: str, source_file: str) -> dict[str, Any]:
        key = (schema.lower(), name.lower())
        if key not in tables:
            tables[key] = {
                "name": name,
                "schema": schema,
                "source_file": source_file,
                "columns": [],
                "col_set": set(),
                "indexes": [],
            }
        return tables[key]

    def add_rel(from_tbl: str, from_col: str, to_tbl: str, to_col: str):
        sig = (from_tbl.lower(), from_col.lower(), to_tbl.lower(), to_col.lower())
        if sig not in rel_seen:
            rel_seen.add(sig)
            relations.append({
                "from_table": from_tbl,
                "from_col": from_col,
                "to_table": to_tbl,
                "to_col": to_col or "id",
            })

    # 1) SQL files (sorted so migrations apply in order)
    sql_files = sorted(
        (f for f in files if f.suffix.lower() == ".sql"),
        key=lambda p: _rel(p, proj_dir),
    )
    for sf in sql_files:
        rel_sf = _rel(sf, proj_dir)
        if "migration" in rel_sf.lower() or "schema" in rel_sf.lower():
            migrations.append(rel_sf)
        if "supabase" in rel_sf.lower():
            engines.add("Supabase PostgreSQL")
        raw_sql = _strip_sql_comments(_read_text_safe(sf))
        if not raw_sql.strip():
            continue
        if re.search(r"\b(uuid|jsonb|timestamptz|serial|bigserial|text\[\])\b", raw_sql, re.I):
            engines.add("PostgreSQL")
        elif re.search(r"\b(AUTOINCREMENT|PRAGMA)\b", raw_sql, re.I):
            engines.add("SQLite / D1")

        for m in _SQL_CREATE_TABLE_RE.finditer(raw_sql):
            sc, tname = _clean_ident(m.group(1))
            body = _extract_balanced_parens(raw_sql, m.end() - 1)
            if not body:
                continue
            tbl = ensure_table(sc, tname, rel_sf)
            for item in _split_top_level_commas(body):
                up = item.strip().upper()
                if up.startswith(("PRIMARY KEY", "UNIQUE", "CHECK", "EXCLUDE")):
                    continue
                if up.startswith("CONSTRAINT") or up.startswith("FOREIGN KEY"):
                    fkm = _SQL_TBL_FK_RE.search(item)
                    if fkm:
                        fcol = fkm.group(1).split(",")[0].strip().strip('`"')
                        _, rt = _clean_ident(fkm.group(2))
                        rcol = (fkm.group(3) or "id").split(",")[0].strip().strip('`"')
                        add_rel(tname, fcol, rt, rcol)
                    continue
                toks = item.strip().split()
                if len(toks) < 2:
                    continue
                cname = toks[0].strip('`"')
                if cname.upper() in ("CONSTRAINT", "PRIMARY", "FOREIGN", "UNIQUE", "CHECK"):
                    continue
                ctype = toks[1]
                # Preserve parameterized types like varchar(255) or numeric(10,2)
                if len(toks) >= 3 and toks[1].upper() in ("DOUBLE", "CHARACTER", "TIMESTAMP", "TIME"):
                    ctype = toks[1] + " " + toks[2]
                is_pk = bool(re.search(r"\bPRIMARY\s+KEY\b", item, re.I))
                not_null = bool(re.search(r"\bNOT\s+NULL\b", item, re.I)) or is_pk
                ref_m = _SQL_REF_RE.search(item)
                ref_str = None
                if ref_m:
                    _, rt = _clean_ident(ref_m.group(1))
                    rcol = (ref_m.group(2) or "id").strip('`"')
                    ref_str = f"{rt}.{rcol}"
                    add_rel(tname, cname, rt, rcol)
                if cname.lower() not in tbl["col_set"]:
                    tbl["col_set"].add(cname.lower())
                    tbl["columns"].append({
                        "name": cname,
                        "type": ctype[:28],
                        "pk": is_pk,
                        "nullable": not not_null,
                        "ref": ref_str,
                    })

        for am in _SQL_ALTER_ADD_COL_RE.finditer(raw_sql):
            sc, tname = _clean_ident(am.group(1))
            cname = am.group(2).strip('`"')
            rest = am.group(3).strip()
            ctype = rest.split()[0] if rest.split() else "unknown"
            tbl = ensure_table(sc, tname, rel_sf)
            ref_m = _SQL_REF_RE.search(rest)
            ref_str = None
            if ref_m:
                _, rt = _clean_ident(ref_m.group(1))
                rcol = (ref_m.group(2) or "id").strip('`"')
                ref_str = f"{rt}.{rcol}"
                add_rel(tname, cname, rt, rcol)
            if cname.lower() not in tbl["col_set"]:
                tbl["col_set"].add(cname.lower())
                tbl["columns"].append({
                    "name": cname,
                    "type": ctype[:28],
                    "pk": False,
                    "nullable": "NOT NULL" not in rest.upper(),
                    "ref": ref_str,
                })

        for im in _SQL_INDEX_RE.finditer(raw_sql):
            iname = im.group(1).strip('`"')
            sc, tname = _clean_ident(im.group(2))
            key = (sc.lower(), tname.lower())
            target_tbl = tables.get(key)
            if target_tbl is None and sc.lower() == "public":
                matches_by_name = [t for (_, tn), t in tables.items() if tn == tname.lower()]
                if len(matches_by_name) == 1:
                    target_tbl = matches_by_name[0]
            if target_tbl is not None and iname not in target_tbl["indexes"]:
                target_tbl["indexes"].append(iname)

    # 2) Prisma schemas
    for pf in files:
        if pf.suffix.lower() != ".prisma":
            continue
        engines.add("Prisma")
        rel_pf = _rel(pf, proj_dir)
        text = _read_text_safe(pf)
        for mm in _PRISMA_MODEL_RE.finditer(text):
            tname = mm.group(1)
            tbl = ensure_table("prisma", tname, rel_pf)
            for line in mm.group(2).splitlines():
                line = line.strip()
                if not line or line.startswith("//") or line.startswith("@@"):
                    continue
                toks = line.split()
                if len(toks) < 2:
                    continue
                cname, ctype = toks[0], toks[1]
                is_pk = "@id" in line
                if cname.lower() not in tbl["col_set"]:
                    tbl["col_set"].add(cname.lower())
                    tbl["columns"].append({
                        "name": cname,
                        "type": ctype[:28],
                        "pk": is_pk,
                        "nullable": ctype.endswith("?"),
                        "ref": None,
                    })

    # Finalize clean table list (drop internal col_set)
    out_tables = []
    for tbl in sorted(tables.values(), key=lambda t: (t["schema"], t["name"])):
        out_tables.append({
            "name": tbl["name"],
            "schema": tbl["schema"],
            "source_file": tbl["source_file"],
            "column_count": len(tbl["columns"]),
            "columns": tbl["columns"],
            "index_count": len(tbl["indexes"]),
            "indexes": tbl["indexes"][:10],
        })

    # Keep only relations whose endpoints exist or mark external refs cleanly
    known_names = {t["name"].lower() for t in out_tables}
    clean_relations = [
        {**r, "external": r["to_table"].lower() not in known_names}
        for r in relations
    ]

    return {
        "provenance": "observed",
        "engines": sorted(engines) if engines else (["SQL"] if out_tables else []),
        "table_count": len(out_tables),
        "relation_count": len(clean_relations),
        "migration_count": len(migrations),
        "migrations": migrations[:60],
        "tables": out_tables,
        "relations": clean_relations,
    }


# ── 3. API & Auth Boundary Scanner ───────────────────────────────────────────

_NEXT_EXPORT_METHOD_RE = re.compile(
    r"export\s+(?:async\s+)?(?:function|const)\s+(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b"
)
_EXPRESS_ROUTE_RE = re.compile(
    r"\b(?:app|router|api)\.(get|post|put|patch|delete|all)\s*\(\s*['\"`]([^'\"`]+)['\"`]",
    re.I,
)
_FASTAPI_ROUTE_RE = re.compile(
    r"@\w+\.(get|post|put|patch|delete)\s*\(\s*['\"]([^'\"]+)['\"]",
    re.I,
)


def _derive_next_api_path(rel_path: str) -> str:
    # e.g. app/apps/web/src/app/api/chat/sessions/[id]/route.ts -> /api/chat/sessions/[id]
    norm = "/" + _strip_dot_slash(rel_path).lstrip("/")
    idx = norm.rfind("/app/")
    if idx != -1:
        after = norm[idx + len("/app"):]
        derived = re.sub(r"/route\.[jt]sx?$", "", after)
        return derived or "/"
    return norm


def _inspect_route_signals(content: str) -> dict[str, Any]:
    auth_signals = [name for name, rx in AUTH_SIGNAL_PATTERNS if rx.search(content)]
    return {
        "has_auth": len(auth_signals) > 0,
        "auth_signals": auth_signals,
        "has_billing": bool(BILLING_SIGNAL_RE.search(content)),
        "has_rate_limit": bool(RATELIMIT_SIGNAL_RE.search(content)),
    }


def _scan_api_boundaries(proj_dir: Path, files: list[Path], features: list[dict[str, Any]]) -> dict[str, Any]:
    endpoints: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    for f in files:
        rel_f = _rel(f, proj_dir)
        low_name = f.name.lower()

        # 1) Next.js App Router route.ts / route.js
        if low_name in ("route.ts", "route.js", "route.tsx", "route.jsx"):
            content = _read_text_safe(f)
            methods = sorted(set(_NEXT_EXPORT_METHOD_RE.findall(content)))
            if not methods:
                methods = ["HANDLER"]
            api_path = _derive_next_api_path(rel_f)
            sigs = _inspect_route_signals(content)
            fids = _match_path_to_features(rel_f, features)
            for meth in methods:
                key = (meth, api_path, rel_f)
                if key not in seen:
                    seen.add(key)
                    endpoints.append({
                        "method": meth,
                        "path": api_path,
                        "file": rel_f,
                        "framework": "nextjs",
                        **sigs,
                        "feature_ids": fids,
                        "is_mapped": len(fids) > 0,
                    })
            continue

        # 2) Express / Hono / Fastify / Worker JS/TS routers
        if f.suffix.lower() in (".ts", ".js", ".mjs") and any(
            k in rel_f.lower() for k in ("route", "server", "api", "worker", "index")
        ) and not any(t in rel_f.lower() for t in (".test.", ".spec.", "__tests__", "e2e/")):
            content = _read_text_safe(f, max_bytes=128 * 1024)
            matches = _EXPRESS_ROUTE_RE.findall(content)
            if matches:
                sigs = _inspect_route_signals(content)
                fids = _match_path_to_features(rel_f, features)
                for meth, rpath in matches[:40]:
                    meth_u = meth.upper()
                    key = (meth_u, rpath, rel_f)
                    if key not in seen:
                        seen.add(key)
                        endpoints.append({
                            "method": meth_u,
                            "path": rpath,
                            "file": rel_f,
                            "framework": "router",
                            **sigs,
                            "feature_ids": fids,
                            "is_mapped": len(fids) > 0,
                        })
            continue

        # 3) Python FastAPI / Flask routes
        if f.suffix.lower() == ".py" and any(k in rel_f.lower() for k in ("route", "server", "api", "app")):
            if "test_" in low_name or "_test.py" in low_name:
                continue
            content = _read_text_safe(f, max_bytes=128 * 1024)
            matches = _FASTAPI_ROUTE_RE.findall(content)
            if matches:
                sigs = _inspect_route_signals(content)
                fids = _match_path_to_features(rel_f, features)
                for meth, rpath in matches[:40]:
                    meth_u = meth.upper()
                    key = (meth_u, rpath, rel_f)
                    if key not in seen:
                        seen.add(key)
                        endpoints.append({
                            "method": meth_u,
                            "path": rpath,
                            "file": rel_f,
                            "framework": "python",
                            **sigs,
                            "feature_ids": fids,
                            "is_mapped": len(fids) > 0,
                        })

    endpoints.sort(key=lambda e: (e["path"], e["method"]))
    with_auth = sum(1 for e in endpoints if e["has_auth"])
    mapped = sum(1 for e in endpoints if e["is_mapped"])
    return {
        "provenance": "observed",
        "total": len(endpoints),
        "with_auth": with_auth,
        "without_auth": len(endpoints) - with_auth,
        "mapped": mapped,
        "unmapped": len(endpoints) - mapped,
        "endpoints": endpoints[:150],
    }


# ── 4. Architecture, Surfaces, 3rd-party & Env Scanner ───────────────────────

def _scan_architecture_and_env(proj_dir: Path, files: list[Path]) -> dict[str, Any]:
    surfaces: list[dict[str, Any]] = []
    surface_seen: set[tuple[str, str]] = set()
    deploy_configs: list[dict[str, str]] = []
    external_services: dict[str, dict[str, str]] = {}
    env_vars: dict[str, dict[str, str]] = {}

    def add_surface(kind: str, label: str, rel_path: str):
        sig = (kind, rel_path)
        if sig not in surface_seen:
            surface_seen.add(sig)
            surfaces.append({"kind": kind, "label": label, "path": rel_path})

    for f in files:
        rel_f = _rel(f, proj_dir)
        rel_dir = str(Path(rel_f).parent.as_posix())
        if rel_dir == ".":
            rel_dir = ""
        name = f.name
        low = name.lower()

        # Package.json inspection
        if name == "package.json":
            try:
                pkg = json.loads(_read_text_safe(f))
            except Exception:
                pkg = {}
            if not isinstance(pkg, dict):
                pkg = {}
            raw_deps = pkg.get("dependencies")
            raw_dev_deps = pkg.get("devDependencies")
            deps = {
                **(raw_deps if isinstance(raw_deps, dict) else {}),
                **(raw_dev_deps if isinstance(raw_dev_deps, dict) else {}),
            }
            pkg_name = str(pkg.get("name") or rel_dir or proj_dir.name)
            if "next" in deps:
                add_surface("web", f"Next.js Web ({pkg_name})", rel_dir or ".")
            elif "plasmo" in deps or "wxt" in deps:
                add_surface("extension", f"Browser Extension ({pkg_name})", rel_dir or ".")
            elif "expo" in deps or "react-native" in deps:
                add_surface("mobile", f"Expo / Mobile ({pkg_name})", rel_dir or ".")
            elif "vite" in deps and "react" in deps:
                add_surface("web", f"React + Vite ({pkg_name})", rel_dir or ".")
            elif "wrangler" in deps or "@cloudflare/workers-types" in deps:
                add_surface("worker", f"Cloudflare Worker ({pkg_name})", rel_dir or ".")
            elif "express" in deps or "fastify" in deps or "hono" in deps:
                add_surface("backend", f"Node API Server ({pkg_name})", rel_dir or ".")

            for dep_key, svc_label, cat in EXTERNAL_DEP_MAP:
                if dep_key in deps and svc_label not in external_services:
                    external_services[svc_label] = {"name": svc_label, "category": cat, "source": rel_f}

        # Manifest for Chrome extensions without plasmo
        if name == "manifest.json" and ("extension" in rel_f.lower() or "chrome" in rel_f.lower()):
            text = _read_text_safe(f, max_bytes=32 * 1024)
            if '"manifest_version"' in text:
                add_surface("extension", "Chrome Extension", rel_dir or ".")

        # Wrangler config (Cloudflare Workers + bindings)
        if low in ("wrangler.toml", "wrangler.json", "wrangler.jsonc"):
            deploy_configs.append({"type": "cloudflare-worker", "file": rel_f})
            add_surface("worker", f"Cloudflare Worker ({rel_dir or proj_dir.name})", rel_dir or ".")
            wtext = _read_text_safe(f)
            if "d1_databases" in wtext:
                external_services.setdefault("Cloudflare D1", {"name": "Cloudflare D1", "category": "database", "source": rel_f})
            if "kv_namespaces" in wtext:
                external_services.setdefault("Cloudflare KV", {"name": "Cloudflare KV", "category": "cache", "source": rel_f})
            if "r2_buckets" in wtext:
                external_services.setdefault("Cloudflare R2", {"name": "Cloudflare R2", "category": "storage", "source": rel_f})
            if "durable_objects" in wtext:
                external_services.setdefault("Cloudflare Durable Objects", {"name": "Cloudflare Durable Objects", "category": "cloud", "source": rel_f})
            if "queues" in wtext:
                external_services.setdefault("Cloudflare Queues", {"name": "Cloudflare Queues", "category": "cloud", "source": rel_f})

        if low in ("dockerfile", "docker-compose.yml", "docker-compose.yaml", "vercel.json", "fly.toml", "railway.json"):
            deploy_configs.append({"type": low, "file": rel_f})

        if low in ("pyproject.toml", "requirements.txt") and rel_dir.count("/") <= 2:
            add_surface("python", f"Python Service ({rel_dir or proj_dir.name})", rel_dir or ".")

        # Env templates ONLY (strictly never read .env / .env.local values!)
        if low in (".env.example", ".env.sample", ".env.template", "env.example"):
            text = _read_text_safe(f)
            for line in text.splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    continue
                k = stripped.split("=", 1)[0].strip()
                if re.match(r"^[A-Z][A-Z0-9_]{1,64}$", k) and k not in env_vars:
                    grp = (
                        "database" if any(x in k for x in ("DB_", "DATABASE", "POSTGRES", "SUPABASE", "SQL"))
                        else "auth" if any(x in k for x in ("AUTH", "JWT", "SECRET", "SESSION", "COOKIE", "OAUTH"))
                        else "ai" if any(x in k for x in ("OPENAI", "GEMINI", "ANTHROPIC", "LLM", "AI_"))
                        else "billing" if any(x in k for x in ("STRIPE", "PADDLE", "BILLING"))
                        else "app"
                    )
                    env_vars[k] = {"name": k, "group": grp, "source": rel_f}

    return {
        "provenance": "observed",
        "surfaces": surfaces,
        "deploy_configs": deploy_configs,
        "external_services": sorted(external_services.values(), key=lambda x: (x["category"], x["name"])),
        "env_var_count": len(env_vars),
        "env_vars": sorted(env_vars.values(), key=lambda x: (x["group"], x["name"]))[:120],
    }


# ── 5. Quality & Release Readiness Aggregator ────────────────────────────────

def _build_quality_readiness(
    proj_meta: dict[str, Any],
    files: list[Path],
    proj_dir: Path,
    feat_payload: dict[str, Any],
    changes: dict[str, Any],
    api_map: dict[str, Any],
) -> dict[str, Any]:
    test_files: list[str] = []
    for f in files:
        rel_f = _rel(f, proj_dir)
        low = rel_f.lower()
        if any(pat in low for pat in (".test.", ".spec.", "/tests/", "/__tests__/", "/e2e/")) and f.suffix.lower() in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".py"):
            test_files.append(rel_f)

    fstats = feat_payload.get("stats") or {}
    features = feat_payload.get("features") or []
    blocker_notes = 0
    major_notes = 0
    for f in features:
        for n in ((f.get("review") or {}).get("humanReview") or {}).get("notes") or []:
            if n.get("status") == "open":
                if n.get("severity") == "blocker":
                    blocker_notes += 1
                elif n.get("severity") == "major":
                    major_notes += 1

    checks: list[dict[str, Any]] = []
    total_f = fstats.get("total", 0)
    needs_fix = fstats.get("needs_fix", 0)
    open_notes = fstats.get("open_notes", 0)
    warnings = fstats.get("warnings", 0)

    if total_f == 0:
        checks.append({
            "id": "feature_map",
            "label": "Feature Map đã khởi tạo",
            "status": "warn",
            "provenance": "declared",
            "detail": "Chưa đăng ký feature nào trong project-os/verification/feature-index.json",
        })
    elif blocker_notes > 0 or needs_fix > 0:
        checks.append({
            "id": "feature_map",
            "label": "Feature Review & Blocker Notes",
            "status": "fail",
            "provenance": "verified",
            "detail": f"{needs_fix} feature needs_fix · {blocker_notes} blocker / {major_notes} major notes đang mở",
        })
    elif open_notes > 0:
        checks.append({
            "id": "feature_map",
            "label": "Feature Review & Open Notes",
            "status": "warn",
            "provenance": "verified",
            "detail": f"{open_notes} note đang mở ({fstats.get('approved', 0)}/{total_f} approved)",
        })
    else:
        checks.append({
            "id": "feature_map",
            "label": "Feature Review & Open Notes",
            "status": "pass",
            "provenance": "verified",
            "detail": f"{fstats.get('approved', 0)}/{total_f} features approved · 0 open notes",
        })

    has_git = bool(changes.get("has_git"))
    dirty_cnt = changes.get("dirty_count", 0)
    if not has_git:
        checks.append({
            "id": "git_clean",
            "label": "Working Tree sạch trước khi release",
            "status": "warn",
            "provenance": "observed",
            "detail": "Không phát hiện kho Git (.git) — skipped working tree check",
        })
    else:
        checks.append({
            "id": "git_clean",
            "label": "Working Tree sạch trước khi release",
            "status": "pass" if dirty_cnt == 0 else ("warn" if dirty_cnt <= 5 else "fail"),
            "provenance": "observed",
            "detail": "Clean working tree" if dirty_cnt == 0 else f"{dirty_cnt} file chưa commit ({len(changes.get('impacted_features') or [])} features bị chạm)",
        })

    checks.append({
        "id": "tests",
        "label": "Automated Tests trong repo",
        "status": "pass" if len(test_files) > 0 else "warn",
        "provenance": "observed",
        "detail": f"Phát hiện {len(test_files)} file test" if test_files else "Chưa phát hiện file test tự động",
    })

    if api_map.get("total", 0) > 0:
        unmapped_api = api_map.get("unmapped", 0)
        checks.append({
            "id": "api_mapping",
            "label": "API Endpoints gắn với Feature Map",
            "status": "pass" if unmapped_api == 0 else "warn",
            "provenance": "observed",
            "detail": f"{api_map.get('mapped', 0)}/{api_map.get('total', 0)} endpoints đã map ({unmapped_api} chưa gắn feature)",
        })

    if "no_secrets_committed" not in proj_meta or proj_meta.get("no_secrets_committed") is None:
        checks.append({
            "id": "secrets",
            "label": "Không lộ Secrets trong Git",
            "status": "warn",
            "provenance": "observed",
            "detail": "Chưa có kết quả quét secret (skipped)",
        })
    else:
        sec_ok = bool(proj_meta.get("no_secrets_committed"))
        checks.append({
            "id": "secrets",
            "label": "Không lộ Secrets trong Git",
            "status": "pass" if sec_ok else "fail",
            "provenance": "verified",
            "detail": "Passed secret scan" if sec_ok else "Phát hiện nghi vấn secret trong repo",
        })

    if warnings > 0:
        checks.append({
            "id": "benchmarks",
            "label": "Benchmark Parity còn hạn",
            "status": "warn",
            "provenance": "declared",
            "detail": f"{warnings} cảnh báo benchmark stale / divergence",
        })

    fails = sum(1 for c in checks if c["status"] == "fail")
    warns = sum(1 for c in checks if c["status"] == "warn")
    readiness = "blocked" if fails > 0 else ("caution" if warns > 0 else "ready")

    return {
        "provenance": "verified",
        "readiness": readiness,
        "fail_count": fails,
        "warn_count": warns,
        "pass_count": len(checks) - fails - warns,
        "test_file_count": len(test_files),
        "test_files": test_files[:60],
        "gates": proj_meta.get("gates") or {},
        "health_score": proj_meta.get("health_score"),
        "checks": checks,
    }


# ── Public Entrypoint ────────────────────────────────────────────────────────

def _overview_cache_key(project_name: str, proj_dir: Path, proj_meta: dict[str, Any], feat_payload: dict[str, Any]) -> str:
    try:
        blob = json.dumps(
            {"name": project_name, "dir": str(proj_dir), "meta": proj_meta, "feat": feat_payload},
            sort_keys=True,
            default=str,
        )
    except Exception:
        blob = f"{project_name}|{proj_dir}"
    return f"{project_name}:{hashlib.sha1(blob.encode('utf-8', errors='replace')).hexdigest()[:16]}"


def scan_project_overview(
    project_name: str,
    proj_dir: Path,
    proj_meta: dict[str, Any],
    feat_payload: dict[str, Any],
    force: bool = False,
) -> dict[str, Any]:
    now = time.time()
    cache_key = _overview_cache_key(project_name, proj_dir, proj_meta, feat_payload)
    if not force:
        with _CACHE_LOCK:
            cached = _CACHE.get(cache_key)
            if cached and (now - cached[0]) < _CACHE_TTL_SECONDS:
                _CACHE.move_to_end(cache_key)
                return cached[1]

    t0 = time.time()
    features = feat_payload.get("features") or []
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_files = pool.submit(_walk_project_files, proj_dir)
        f_changes = pool.submit(_scan_changes_and_impact, proj_dir, features)
        files = f_files.result()
        changes = f_changes.result()
    database = _scan_database(proj_dir, files, features)
    api_map = _scan_api_boundaries(proj_dir, files, features)
    architecture = _scan_architecture_and_env(proj_dir, files)
    quality = _build_quality_readiness(proj_meta, files, proj_dir, feat_payload, changes, api_map)

    result = {
        "ok": True,
        "project": {
            "name": project_name,
            "path": str(proj_dir),
            "category": proj_meta.get("category") or "unknown",
            "status": proj_meta.get("status") or "active",
            "description": proj_meta.get("description") or "",
            "tech": proj_meta.get("tech") or [],
            "size": proj_meta.get("size") or "—",
            "health_score": proj_meta.get("health_score"),
            "gates": proj_meta.get("gates") or {},
            "has_project_os": bool(proj_meta.get("has_project_os")),
        },
        "feature_map": {
            "provenance": "declared",
            "stats": feat_payload.get("stats") or {},
            "top_attention": [
                {
                    "id": f.get("id"),
                    "summary": f.get("summary"),
                    "human_status": ((f.get("review") or {}).get("humanReview") or {}).get("status", "pending"),
                    "agent_score": ((f.get("review") or {}).get("agentReview") or {}).get("score"),
                    "open_notes": f.get("open_notes", 0),
                }
                for f in sorted(
                    features,
                    key=lambda x: (
                        0 if ((x.get("review") or {}).get("humanReview") or {}).get("status") == "needs_fix" else 1,
                        -int(x.get("open_notes", 0)),
                        str(x.get("id", "")),
                    ),
                )[:6]
            ],
        },
        "changes": changes,
        "database": database,
        "api": api_map,
        "architecture": architecture,
        "quality": quality,
        "scanned_files": len(files),
        "scan_ms": round((time.time() - t0) * 1000, 1),
    }

    with _CACHE_LOCK:
        _CACHE[cache_key] = (now, result)
        _CACHE.move_to_end(cache_key)
        while len(_CACHE) > _CACHE_MAX_ENTRIES:
            _CACHE.popitem(last=False)
    return result
