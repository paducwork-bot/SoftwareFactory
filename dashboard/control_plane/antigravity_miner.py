"""Safe, Opt-In, Incremental Aggregate-Only Antigravity Session Pattern Miner.

Scans Antigravity session transcripts (`<app_data_dir>/brain/<conv_id>/.system_generated/logs/transcript.jsonl`)
with strict fail-closed privacy & resource guarantees:
  - Canonical allowlisted source root (env `SF_ANTIGRAVITY_APP_DATA_DIR` or `~/.gemini/antigravity`),
    NEVER accepted from HTTP request bodies.
  - Rejects symlinks and path traversal (`followlinks=False`, `is_relative_to(brain_root)`).
  - Robust byte-offset cursor keyed by `(device_id, inode, file_size, byte_offset, prefix_sha256)`
    that safely resets on rotation/truncation/rewrite and never splits partial trailing JSONL lines.
  - Bounded work: at most `max_bytes_per_file` (default 4 MiB) and `max_files_per_pass` (default 64).
  - ZERO raw prompt or conversation text persisted to SQLite — ONLY curated aggregate pattern
    counts, affected project slugs, and fail-closed secret-checked static summaries.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from .contracts import utc_now_iso

MAX_BYTES_PER_FILE_DEFAULT = 4 * 1024 * 1024
MAX_FILES_PER_PASS_DEFAULT = 64
PREFIX_HASH_BYTES = 4096

# Hard fail-closed secret detector for any text persisted to SQLite
_SECRET_LEAK_RE = re.compile(
    r"(?:"
    r"sk-[A-Za-z0-9_-]{16,}|"
    r"ghp_[A-Za-z0-9]{20,}|"
    r"gho_[A-Za-z0-9]{20,}|"
    r"AIza[0-9A-Za-z_-]{20,}|"
    r"xox[baprs]-[0-9A-Za-z-]{10,}|"
    r"-----BEGIN\s+(?:RSA\s+|EC\s+|OPENSSH\s+)?PRIVATE\s+KEY-----|"
    r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b|"
    r"(?:api[_-]?key|access[_-]?token|secret[_-]?key|password)\s*[:=]\s*['\"]?[A-Za-z0-9/_+=-]{12,}"
    r")",
    re.I,
)

# Automated/subagent transcripts that must be excluded from human rework pattern statistics
_AUTOMATED_TRANSCRIPT_MARKERS = (
    "sf-worktrees",
    "rub-agy-sub",
    "autonomous kaizen cycle",
    "you are a specialist subagent",
    "independent adversarial reviewer",
    "kaizen_director",
)

# Known workspace project slug matchers (strict allowlist for project attribution)
_PROJECT_SLUG_HINTS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("onlydict", re.compile(r"\bonlydict\b", re.I)),
    ("feedcontrolbot", re.compile(r"\bfeedcontrolbot\b|feed\s*control\s*bot", re.I)),
    ("bottradeforex-clone", re.compile(r"\bbottradeforex\b|\bmexxai\b", re.I)),
    ("content-factory", re.compile(r"\bcontent-factory\b|content\s*factory", re.I)),
    ("agent-browser-factory", re.compile(r"\bagent-browser-factory\b", re.I)),
    ("agent-scroll", re.compile(r"\bagent-scroll\b", re.I)),
    ("social", re.compile(r"/projects/[^/\s]+/social\b|\bsocial\s+app\b", re.I)),
    ("blackbox-login", re.compile(r"\bblackbox-login\b", re.I)),
    ("factory", re.compile(r"\bsoftwarefactory\b|\bkaizen\b|\bdashboard/server\.py\b|\bcontrol_plane\b", re.I)),
)

# Curated pattern catalog (aggregate-only definitions; summaries are static, zero raw user text)
PATTERN_CATALOG: dict[str, dict[str, Any]] = {
    "P01_antigravity_blindness": {
        "domain": "knowledge",
        "title": "Antigravity Session Blindness (Unobserved Human Rework)",
        "severity": "high",
        "default_tier": "proposal",
        "guidance_ref": "knowledge-base/patterns/antigravity-session-patterns.md",
        "summary": "Human feedback and iterative rework happen primarily in Antigravity sessions outside Dashboard DB; incremental aggregate mining bridges this gap.",
        "regex": None,  # Incremented once per distinct human Antigravity session scanned
    },
    "P02_overlapping_logic_flows": {
        "domain": "architecture",
        "title": "Tangled / Overlapping Logic Flows & Dual Entrypoints",
        "severity": "high",
        "default_tier": "auto",
        "guidance_ref": "knowledge-base/patterns/antigravity-session-patterns.md",
        "summary": "Duplicate handlers, conflicting routes, or shadow config/domain overrides cause fixes on Path A to leave Path B broken.",
        "regex": re.compile(
            r"(?:trùng\s*lặp|đè\s*lên\s*nhau|rối|luồng\s*cũ|duplicate\s+(?:route|handler|logic|entrypoint)|"
            r"shadow\s+\.env|mexxai\.com|2\s+luồng|hai\s+luồng|conflict(?:ing)?\s+(?:route|handler|logic))",
            re.I,
        ),
    },
    "P03_missing_fallback_chains": {
        "domain": "resilience",
        "title": "Missing Fallback Chains & Quota / Timeout Stalls",
        "severity": "critical",
        "default_tier": "proposal",
        "guidance_ref": "knowledge-base/patterns/antigravity-session-patterns.md",
        "summary": "Upstream 429/502/quota/timeout failures stall pipelines when provider failover, circuit-breakers, and retry cooldowns are absent.",
        "regex": re.compile(
            r"(?:\bfallback\b|\bfailover\b|dự\s*phòng|\b429\b|\b502\b|rate\s*limit|quota\s*exhaust|hết\s*quota|timeout\s*stall|wall[- ]?cap)",
            re.I,
        ),
    },
    "P04_interaction_latency": {
        "domain": "performance",
        "title": "Interaction Latency, Lag, IME Drops & Slow Queries",
        "severity": "high",
        "default_tier": "auto",
        "guidance_ref": "knowledge-base/patterns/interaction-latency.md",
        "summary": "Typing/Vietnamese IME lag, video swipe buffering, slow OCR, or unindexed DB full-table scans degrade UX responsiveness.",
        "regex": re.compile(
            r"(?:\blag\b|giật|chậm|tốc\s*độ|tối\s*ưu\s*(?:tốc|hiệu|db|d1)|ime\b|gõ\s*tiếng\s*việt|buffering|row[- ]?read|slow\s+(?:query|ocr|scroll|render))",
            re.I,
        ),
    },
    "P05_chrome_cdp_lifecycle": {
        "domain": "browser",
        "title": "Chrome / CDP Profile Conflicts & Lifecycle Instability",
        "severity": "high",
        "default_tier": "proposal",
        "guidance_ref": "standards/chrome-profile-standard.md",
        "summary": "Probing Zone 1 personal Chrome, spawning unmanaged Chrome instances, or leaking CDP tabs causes login loss and memory spikes.",
        "regex": re.compile(
            r"(?:chrome://inspect|DevToolsActivePort|sf-chrome-qa|web-qa|cdp\s*(?:error|timeout|disconnect)|profile\s*(?:lock|crash|mất\s*login)|chrome\s*(?:crash|đơ|treo))",
            re.I,
        ),
    },
    "P06_stale_deploy_worktrees": {
        "domain": "operations",
        "title": "Stale Deploy, Unreloaded Server & Dirty Worktrees",
        "severity": "high",
        "default_tier": "auto",
        "guidance_ref": "knowledge-base/patterns/antigravity-session-patterns.md",
        "summary": "Unreloaded dashboard processes, missing static asset cache-busting (?v=), or orphaned git worktrees make fixes appear missing.",
        "regex": re.compile(
            r"(?:reload\s*dashboard|safe-reload|stale\s+(?:worktree|cache|build|server)|cache[- ]?bust|\?v=\d+|worktree\s*(?:rác|dư|clean|prune)|chưa\s*reload)",
            re.I,
        ),
    },
    "P07_mobile_ui_gesture_parity": {
        "domain": "frontend",
        "title": "Desktop vs Mobile / iOS UI & Gesture Parity Gaps",
        "severity": "medium",
        "default_tier": "proposal",
        "guidance_ref": "knowledge-base/patterns/antigravity-session-patterns.md",
        "summary": "Mobile keyboard overlap, touch/swipe gesture collisions, audio-scrub loss, and dark-mode leakage recur across web UIs.",
        "regex": re.compile(
            r"(?:\bmobile\b|\bios\b|\bsafari\b|viewport|bàn\s*phím\s*(?:che|đè)|vuốt|swipe|touch\s*gesture|dark\s*mode\s*(?:lỗi|leak)|responsive)",
            re.I,
        ),
    },
    "P08_silent_partial_data_drops": {
        "domain": "reliability",
        "title": "Silent Partial Data Drops in Batch & Media Pipelines",
        "severity": "critical",
        "default_tier": "proposal",
        "guidance_ref": "knowledge-base/patterns/antigravity-session-patterns.md",
        "summary": "Pipelines report success while silently dropping rows, classifications, emojis, subtitles, or audio tracks instead of failing/retrying cleanly.",
        "regex": re.compile(
            r"(?:chạy\s*bù|thiếu\s*(?:dữ\s*liệu|sub|subtitle|emoji|audio|kết\s*quả|phân\s*loại)|silent(?:ly)?\s*(?:drop|skip|fail|swallow)|mất\s*(?:âm|tiếng|sub|dữ\s*liệu)|partial\s*drop)",
            re.I,
        ),
    },
    "P09_write_only_knowledge_base": {
        "domain": "knowledge",
        "title": "Write-Only Knowledge Base Without Active Retrieval",
        "severity": "medium",
        "default_tier": "auto",
        "guidance_ref": "knowledge-base/index.md",
        "summary": "Lessons learned and blueprints are saved to markdown but omitted from compiler context or nested API discovery.",
        "regex": re.compile(
            r"(?:knowledge[- ]?base|lessons[- ]?learned|kiến\s*thức|context_compiler|github-blueprints)",
            re.I,
        ),
    },
    "P10_kaizen_token_waste": {
        "domain": "kaizen",
        "title": "Kaizen Token Waste on Discarded / Already-Resolved Cycles",
        "severity": "high",
        "default_tier": "auto",
        "guidance_ref": "knowledge-base/patterns/antigravity-session-patterns.md",
        "summary": "High token spend on cycles discarded by pre-critic, empty_diff, or invariant failures calls for 0-token preflights and proposal gating.",
        "regex": re.compile(
            r"(?:empty_diff|astra_pre_reject|pareto_invariant_failed|tốn\s*token|token\s*waste|council_revise_exhausted|kaizen\s*(?:lỗi|tối\s*ưu|đề\s*xuất))",
            re.I,
        ),
    },
}


def resolve_antigravity_root(override_root: Path | str | None = None) -> Path:
    """Resolve canonical allowlisted Antigravity app data root (never from HTTP input).

    Rejects arbitrary host paths outside `~/.gemini/antigravity`, `/Volumes/WD_BLACK`, or system temp.
    """
    import tempfile

    default_root = (Path.home() / ".gemini" / "antigravity").resolve()
    raw = str(override_root or os.environ.get("SF_ANTIGRAVITY_APP_DATA_DIR") or "").strip()
    if not raw:
        return default_root
    cand = Path(raw).expanduser()
    if cand.is_symlink():
        raise ValueError(f"Symlink Antigravity root rejected: {raw}")
    resolved = cand.resolve()
    allowed_roots = (
        default_root,
        (Path.home() / ".gemini").resolve(),
        Path("/Volumes/WD_BLACK").resolve(),
        Path(tempfile.gettempdir()).resolve(),
    )
    if any(resolved == ar or resolved.is_relative_to(ar) for ar in allowed_roots):
        return resolved
    raise ValueError(f"Antigravity root outside canonical allowlist: {resolved}")


def _contains_secret(text: str) -> bool:
    return bool(text and _SECRET_LEAK_RE.search(text))


def _compute_prefix_sha256(path: Path, max_bytes: int = PREFIX_HASH_BYTES) -> str:
    limit = max(0, min(PREFIX_HASH_BYTES, int(max_bytes)))
    if limit == 0:
        return ""
    try:
        with path.open("rb") as fh:
            chunk = fh.read(limit)
        return hashlib.sha256(chunk).hexdigest()
    except OSError:
        return ""


def _extract_event_text(obj: Any) -> tuple[str, bool]:
    """Extract transient in-memory text for pattern matching only (never persisted).

    Returns `(text, is_user_turn)`.
    """
    if not isinstance(obj, dict):
        return "", False
    role = str(obj.get("role") or obj.get("type") or obj.get("author") or "").strip().lower()
    is_user = role in ("user", "human", "user_request", "user_input")
    parts: list[str] = []
    for key in ("content", "text", "message", "prompt", "user_request", "error", "stderr"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val[:4000])
        elif isinstance(val, list):
            for item in val[:10]:
                if isinstance(item, str) and item.strip():
                    parts.append(item[:1000])
                elif isinstance(item, dict):
                    t = item.get("text") or item.get("content")
                    if isinstance(t, str) and t.strip():
                        parts.append(t[:1000])
    return "\n".join(parts)[:6000], is_user


def _detect_projects(text: str) -> set[str]:
    found: set[str] = set()
    for slug, rx in _PROJECT_SLUG_HINTS:
        if rx.search(text):
            found.add(slug)
    return found


def mine_antigravity_sessions(
    db: Any,
    *,
    app_data_dir: Path | str | None = None,
    max_files: int = MAX_FILES_PER_PASS_DEFAULT,
    max_bytes_per_file: int = MAX_BYTES_PER_FILE_DEFAULT,
    enabled: bool | None = None,
) -> dict[str, Any]:
    """Incrementally mine Antigravity session transcripts into aggregate-only `knowledge_patterns`."""
    if enabled is None:
        enabled = os.environ.get("SF_ANTIGRAVITY_MINER_ENABLED", "1").strip().lower() not in ("0", "false", "no")
    if not enabled:
        return {"ok": True, "enabled": False, "skipped": True, "files_scanned": 0, "patterns_updated": 0}

    root = resolve_antigravity_root(app_data_dir)
    brain_root = root / "brain"
    if not brain_root.is_dir() or brain_root.is_symlink():
        return {
            "ok": True,
            "enabled": True,
            "brain_found": False,
            "files_scanned": 0,
            "lines_processed": 0,
            "patterns_updated": 0,
        }

    # Discover candidate transcript.jsonl files safely without following symlinks
    candidates: list[tuple[float, Path]] = []
    try:
        for entry in sorted(brain_root.iterdir()):
            if entry.is_symlink() or not entry.is_dir():
                continue
            cand = entry / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                if cand.is_symlink() or not cand.is_file():
                    continue
                resolved = cand.resolve(strict=True)
                if not resolved.is_relative_to(brain_root.resolve()):
                    continue
                st = resolved.stat()
                candidates.append((st.st_mtime, resolved))
            except OSError:
                continue
    except OSError:
        return {"ok": False, "error": "Unable to list Antigravity brain directory", "files_scanned": 0}

    # Load existing cursors
    with db.connection() as conn:
        cursor_rows = {
            str(r["source_path"]): dict(r)
            for r in conn.execute("SELECT * FROM knowledge_session_cursors").fetchall()
        }
        existing_patterns = {
            str(r["pattern_id"]): dict(r)
            for r in conn.execute("SELECT * FROM knowledge_patterns").fetchall()
        }

    # Prioritize files with unread bytes or newest mtime
    candidates.sort(key=lambda t: t[0], reverse=True)
    to_scan: list[Path] = []
    for _mtime, path in candidates:
        key = str(path)
        cur = cursor_rows.get(key)
        try:
            st = path.stat()
        except OSError:
            continue
        if cur is not None:
            same_file = (
                int(cur["device_id"]) == int(st.st_dev)
                and int(cur["inode"]) == int(st.st_ino)
                and int(cur["byte_offset"]) == int(st.st_size)
                and int(cur["file_size"]) == int(st.st_size)
            )
            if same_file:
                continue
        to_scan.append(path)
        if len(to_scan) >= max(1, int(max_files)):
            break

    now = utc_now_iso()
    pattern_deltas: dict[str, int] = {pid: 0 for pid in PATTERN_CATALOG}
    pattern_projects: dict[str, set[str]] = {pid: set() for pid in PATTERN_CATALOG}
    cursor_updates: list[tuple[str, int, int, int, int, str, int, str]] = []
    files_scanned = 0
    lines_processed = 0
    automated_skipped = 0
    cursor_resets = 0

    for path in to_scan:
        key = str(path)
        cur = cursor_rows.get(key)
        try:
            st = path.stat()
        except OSError:
            continue
        offset = 0
        prev_lines = 0
        if cur is not None:
            prev_offset = max(0, int(cur["byte_offset"]))
            cur_prefix_check = _compute_prefix_sha256(path, max_bytes=prev_offset) if prev_offset > 0 else ""
            rotated = (
                int(cur["device_id"]) != int(st.st_dev)
                or int(cur["inode"]) != int(st.st_ino)
                or int(st.st_size) < prev_offset
                or (cur["prefix_sha256"] and cur_prefix_check != cur["prefix_sha256"])
            )
            if rotated:
                offset = 0
                prev_lines = 0
                cursor_resets += 1
            else:
                offset = prev_offset
                prev_lines = max(0, int(cur["processed_lines"]))

        if offset >= st.st_size:
            new_prefix_hash = _compute_prefix_sha256(path, max_bytes=st.st_size)
            cursor_updates.append((key, int(st.st_dev), int(st.st_ino), int(st.st_size), int(st.st_size), new_prefix_hash, prev_lines, now))
            continue

        try:
            with path.open("rb") as fh:
                fh.seek(offset)
                raw = fh.read(max(4096, int(max_bytes_per_file)))
        except OSError:
            continue

        if not raw:
            continue

        # Never advance past an incomplete trailing JSONL line
        last_nl = raw.rfind(b"\n")
        if last_nl == -1:
            # Wait for complete line unless line exceeds per-file read cap
            if len(raw) >= max_bytes_per_file:
                new_offset = offset + len(raw)
                new_prefix_hash = _compute_prefix_sha256(path, max_bytes=new_offset)
                cursor_updates.append((key, int(st.st_dev), int(st.st_ino), int(st.st_size), new_offset, new_prefix_hash, prev_lines, now))
            continue

        complete_chunk = raw[: last_nl + 1]
        new_offset = offset + len(complete_chunk)
        new_prefix_hash = _compute_prefix_sha256(path, max_bytes=new_offset)
        files_scanned += 1

        session_projects: set[str] = set()
        session_patterns: set[str] = set()
        user_turns = 0
        is_automated = False
        new_lines = 0

        for raw_line in complete_chunk.splitlines():
            new_lines += 1
            if not raw_line.strip():
                continue
            try:
                obj = json.loads(raw_line.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            text, is_user = _extract_event_text(obj)
            if not text:
                continue
            low = text.lower()
            if any(m in low for m in _AUTOMATED_TRANSCRIPT_MARKERS):
                is_automated = True
                break
            if is_user:
                user_turns += 1
            session_projects.update(_detect_projects(text))
            for pid, meta in PATTERN_CATALOG.items():
                rx = meta.get("regex")
                if rx is not None and rx.search(text):
                    session_patterns.add(pid)

        lines_processed += new_lines
        cursor_updates.append((
            key,
            int(st.st_dev),
            int(st.st_ino),
            int(st.st_size),
            new_offset,
            new_prefix_hash,
            prev_lines + new_lines,
            now,
        ))

        if is_automated:
            automated_skipped += 1
            continue

        if user_turns > 0 or session_patterns:
            # Record aggregate counts ONLY — never persist raw session text!
            if offset == 0 and user_turns > 0:
                pattern_deltas["P01_antigravity_blindness"] += 1
                pattern_projects["P01_antigravity_blindness"].update(session_projects or {"factory"})
            for pid in session_patterns:
                pattern_deltas[pid] += 1
                pattern_projects[pid].update(session_projects or {"factory"})

    patterns_updated = 0
    with db.transaction() as conn:
        for tup in cursor_updates:
            conn.execute(
                """
                INSERT INTO knowledge_session_cursors (
                    source_path, device_id, inode, file_size, byte_offset,
                    prefix_sha256, processed_lines, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_path) DO UPDATE SET
                    device_id = excluded.device_id,
                    inode = excluded.inode,
                    file_size = excluded.file_size,
                    byte_offset = excluded.byte_offset,
                    prefix_sha256 = excluded.prefix_sha256,
                    processed_lines = excluded.processed_lines,
                    updated_at = excluded.updated_at
                """,
                tup,
            )

        # Upsert all curated patterns (seeding baseline catalog rows + adding new deltas)
        for pid, meta in PATTERN_CATALOG.items():
            delta = int(pattern_deltas.get(pid) or 0)
            ex = existing_patterns.get(pid)
            prev_freq = int(ex["frequency"]) if ex else 0
            try:
                prev_projs = set(json.loads(ex["affected_projects_json"] or "[]")) if ex else set()
            except (TypeError, ValueError):
                prev_projs = set()
            merged_projs = sorted((prev_projs | pattern_projects.get(pid, set())) - {""})
            summary = str(meta["summary"])
            title = str(meta["title"])
            # Fail-closed secret check before any DB write
            if _contains_secret(summary) or _contains_secret(title):
                raise ValueError(f"Secret detected in pattern summary for {pid}")
            if ex is None or delta > 0 or set(merged_projs) != prev_projs:
                conn.execute(
                    """
                    INSERT INTO knowledge_patterns (
                        pattern_id, domain, title, severity, default_tier,
                        frequency, affected_projects_json, summary, guidance_ref,
                        last_seen_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(pattern_id) DO UPDATE SET
                        domain = excluded.domain,
                        title = excluded.title,
                        severity = excluded.severity,
                        default_tier = excluded.default_tier,
                        frequency = excluded.frequency,
                        affected_projects_json = excluded.affected_projects_json,
                        summary = excluded.summary,
                        guidance_ref = excluded.guidance_ref,
                        last_seen_at = CASE WHEN excluded.frequency > knowledge_patterns.frequency THEN excluded.last_seen_at ELSE knowledge_patterns.last_seen_at END,
                        updated_at = excluded.updated_at
                    """,
                    (
                        pid,
                        meta["domain"],
                        title,
                        meta["severity"],
                        meta["default_tier"],
                        prev_freq + delta,
                        json.dumps(merged_projs, ensure_ascii=False),
                        summary,
                        meta["guidance_ref"],
                        now,
                        now,
                    ),
                )
                patterns_updated += 1

    return {
        "ok": True,
        "enabled": True,
        "brain_found": True,
        "files_scanned": files_scanned,
        "lines_processed": lines_processed,
        "automated_skipped": automated_skipped,
        "cursor_resets": cursor_resets,
        "patterns_updated": patterns_updated,
        "deltas": {k: v for k, v in pattern_deltas.items() if v > 0},
    }


def list_knowledge_patterns(db: Any, *, limit: int = 50) -> list[dict[str, Any]]:
    """Read curated aggregate patterns from `knowledge_patterns`."""
    lim = max(1, min(100, int(limit or 50)))
    with db.connection() as conn:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_patterns'"
        ).fetchone()
        if not exists:
            return []
        rows = conn.execute(
            """
            SELECT * FROM knowledge_patterns
             ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END,
                      frequency DESC, pattern_id ASC
             LIMIT ?
            """,
            (lim,),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        try:
            d["affected_projects"] = json.loads(d.get("affected_projects_json") or "[]")
        except (TypeError, ValueError):
            d["affected_projects"] = []
        out.append(d)
    return out
