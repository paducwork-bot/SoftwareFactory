"""Central Resource Intelligence v2 policy, authority scopes, triage, and artifact integrity.

Single source of truth shared by `github_scout.py`, `resource_intelligence.py`,
`resource_trials.py`, `project_labs.py`, `dashboard/server.py`, and `scripts/sf_resources.py`:
  1. Unforgeable internal authority (`FactoryCoreAuthority` vs `ProjectScope`) — never
     trust raw user-supplied scope strings.
  2. Four-state repository policy classifier (`eligible`, `hard_exclusion`,
     `revalidation_required`, `operational_retry`, `study_only`).
  3. Enforced commercial-safe license triage (`requires_human_review` gates adoption).
  4. Conservative 0-disk host-fit triage (`heuristic_only: true`, defaults to `unknown`).
  5. Two-phase digest + per-artifact SQLite lease + read-once `O_NOFOLLOW` verification
     for runtime Markdown projections stored outside the tracked Git worktree.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .contracts import new_id, utc_now_iso
from .run_manager import redact_secrets

# Strict commercial-unencumbered SPDX allowlist for unattended automated adoption.
# Explicitly excludes MPL-2.0 (weak copyleft file-level disclosure) and Unlicense
# (jurisdiction ambiguity) so they require explicit human review before auto-install.
AUTO_ADOPT_LICENSES: frozenset[str] = frozenset({
    "mit",
    "apache-2.0",
    "bsd-2-clause",
    "bsd-3-clause",
    "isc",
    "0bsd",
    "cc0-1.0",
})

# Broader permissive family used solely for tier labeling (NOT unattended auto-adoption).
PERMISSIVE_LABEL_LICENSES: frozenset[str] = AUTO_ADOPT_LICENSES | frozenset({"mpl-2.0", "unlicense"})

COPYLEFT_PREFIXES: tuple[str, ...] = ("gpl", "lgpl", "agpl", "eupl", "cc-by-sa", "osl", "cpl", "epl")
CONDITIONAL_SPDX_TOKENS: tuple[str, ...] = ("bsl", "elastic", "sspl", "fsl", "commons", "polyform", "noassertion")

HARD_EXCLUSION_REASONS: frozenset[str] = frozenset({
    "safety_failed",
    "blocked",
    "archived",
    "replaced",
    "ineffective",
    "global_rejected",
    "rejected",
    "inactive",
})
REVALIDATION_REASONS: frozenset[str] = frozenset({
    "review_expired",
    "review_changed",
    "needs_benchmark",
})
STUDY_ONLY_REASONS: frozenset[str] = frozenset({
    "license_review",
    "watchlist",
    "stale",
    "lost_arena",
    "blueprint",
    "reference",
})

SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
PROJECT_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

_NON_COMMERCIAL_RE = re.compile(
    r"(?:\bcc[-_\s]?by[-_\s]?nc\b|\bnon[-_\s]?commercial\b|\bnoncommercial\b|"
    r"\bresearch[-_\s]+only\b|\bno\s+commercial\s+use\b|\bproprietary\s+license\b|"
    r"\ball\s+rights\s+reserved\b|\bprohibited\s+from\s+reverse[-_\s]?engineering\b)",
    re.IGNORECASE,
)
_WEIGHTS_TERM_RE = re.compile(
    r"(?:\bweights?\b|\bcheckpoint(?:s)?\b|\bmodel\s+files?\b|\bgguf\b|\bonnx\b|\bhuggingface\b|\bdataset\b)",
    re.IGNORECASE,
)
_CONDITIONAL_COMMERCIAL_RE = re.compile(
    r"(?:\bcompany\s+license\b|\bsource[-_\s]?available\b|\bremotion\s+license\b|"
    r"\bbusiness\s+source\s+license\b|\bcommercial\s+license\s+required\b|"
    r"\bfree\s+for\s+(?:individuals|small\s+teams|organizations\s+with)\b)",
    re.IGNORECASE,
)
_CUDA_ONLY_RE = re.compile(
    r"(?:\bcuda\s*(?:required|only|\d+\.\d+\+?\s*required)\b|\bnvidia\s+gpu\s+required\b|"
    r"\bnvenc\b|\btensorrt\b|\bwindows\s+only\b|\brequires?\s+nvidia\s+cuda\b)",
    re.IGNORECASE,
)
_ARM64_EXPLICIT_RE = re.compile(
    r"(?:\bmlx[-_\s]?(?:audio|lm|whisper)?\b|\bapple\s+silicon\b|\bmetal\s+gpu\b|\bcoreml\b|"
    r"\bdarwin[-_]arm64\b|\bmacosx[-_]arm64\b|\barm64\s+apple\b|\bm[1-4]\s+(?:mac|chip|metal)\b)",
    re.IGNORECASE,
)
_GUI_ONLY_RE = re.compile(
    r"(?:\bdesktop\s+gui\s+only\b|\bno\s+(?:cli|headless)\b|\binteractive\s+browser\s+editor\b|"
    r"\belectron\s+app\b|\bwindows\s+installer\b|\.exe\b)",
    re.IGNORECASE,
)
_HEADLESS_CLI_RE = re.compile(
    r"(?:\bheadless\s+(?:cli|render|export|mode)\b|\bcommand[-_\s]line\s+(?:tool|interface|render)\b|"
    r"\bnpx\s+[a-z0-9@/_-]+\s+(?:render|run|build|export)\b)",
    re.IGNORECASE,
)

# Private module-level sentinel: external callers/HTTP payloads CANNOT forge FactoryCoreAuthority.
_INTERNAL_AUTHORITY_SENTINEL = object()
_ARTIFACT_SCHEMA_VERSION = 2


class IdempotencyConflictError(ValueError):
    """Raised when an idempotency key is reused with a different payload or ownership is lost (HTTP 409)."""


class IdempotencyInProgressError(IdempotencyConflictError):
    """Raised when an idempotency key is currently claimed by another in-flight request (HTTP 409)."""


def assert_idempotency_fence(conn: Any, fence: tuple[str, str] | None) -> None:
    """Assert inside an active SQLite `BEGIN IMMEDIATE` transaction that `(idempotency_key, owner)` still holds the claim."""
    if not fence:
        return
    idem_key, owner = fence
    row = conn.execute(
        """SELECT 1 FROM resource_batch_idempotency
            WHERE idempotency_key = ?
              AND json_extract(response_json, '$.owner') = ?
              AND json_extract(response_json, '$.state') = 'claimed'""",
        (idem_key, owner),
    ).fetchone()
    if row is None:
        raise IdempotencyConflictError(f"Lost idempotency claim ownership for '{idem_key}' inside transaction")


class PolicyState:
    ELIGIBLE = "eligible"
    HARD_EXCLUSION = "hard_exclusion"
    REVALIDATION_REQUIRED = "revalidation_required"
    OPERATIONAL_RETRY = "operational_retry"
    STUDY_ONLY = "study_only"


@dataclass(frozen=True)
class FactoryCoreAuthority:
    """Internal server-side capability for Factory Core execution paths only."""

    caller: str
    _token: object

    def __post_init__(self) -> None:
        if self._token is not _INTERNAL_AUTHORITY_SENTINEL:
            raise PermissionError("FactoryCoreAuthority cannot be instantiated from untrusted caller input")
        if not self.caller or not isinstance(self.caller, str):
            raise ValueError("FactoryCoreAuthority requires a non-empty caller label")


@dataclass(frozen=True)
class ProjectScope:
    """Server-validated project-bound execution scope."""

    project_slug: str

    def __post_init__(self) -> None:
        slug = str(self.project_slug or "").strip()
        if not slug or not PROJECT_SLUG_RE.fullmatch(slug):
            raise ValueError(f"Invalid or missing project_slug: {self.project_slug!r}")
        if slug == "factory":
            raise PermissionError("ProjectScope cannot claim Factory Core authority; use internal FactoryCoreAuthority")


def internal_factory_core_authority(caller: str) -> FactoryCoreAuthority:
    """Mint an internal Factory Core authority capability (for trusted internal modules only)."""
    return FactoryCoreAuthority(caller=str(caller or "internal").strip(), _token=_INTERNAL_AUTHORITY_SENTINEL)


def resolve_project_scope(db: Any, project_slug: str) -> ProjectScope:
    """Authorize a non-factory `project_slug` strictly against active rows in `projects_ref`."""
    slug = str(project_slug or "").strip()
    if not slug or not PROJECT_SLUG_RE.fullmatch(slug):
        raise ValueError(f"Invalid project_slug: {project_slug!r}")
    if slug == "factory":
        raise PermissionError("HTTP/project callers cannot forge factory_core authority via project_slug='factory'")
    with db.connection() as conn:
        row = conn.execute(
            "SELECT slug, status FROM projects_ref WHERE slug = ? LIMIT 1",
            (slug,),
        ).fetchone()
    if not row or str(row["status"] or "").lower() != "active":
        raise PermissionError(f"Project '{slug}' is not an active registered project")
    return ProjectScope(project_slug=slug)


def is_valid_sha40(sha: Any) -> bool:
    return isinstance(sha, str) and bool(SHA40_RE.fullmatch(sha.strip()))


def resolve_runtime_docs_dir(guard: Any) -> Path:
    """Return WD_BLACK runtime-docs directory outside the tracked Git repository."""
    state_dir = getattr(getattr(guard, "config", None), "state_dir", None)
    if state_dir is None:
        return Path("/Volumes/WD_BLACK/System/SoftwareFactory/runtime-docs")
    return Path(state_dir) / "runtime-docs"


def sanitize_untrusted_markdown(text: Any, *, max_len: int = 200) -> str:
    """Sanitize untrusted GitHub/lab prose before embedding in Markdown tables or agent briefs."""
    raw = str(text or "")
    if not raw:
        return ""
    cleaned = redact_secrets(raw)
    # Strip HTML/script-like tags, code fences, backticks, Markdown link syntax, control chars, newlines, pipes
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", cleaned)
    cleaned = re.sub(r"<[^>]{0,120}>", " ", cleaned)
    cleaned = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", cleaned)
    cleaned = cleaned.replace("```", " ").replace("`", "'").replace("|", "/")
    cleaned = re.sub(r"^\s*#+\s*", "", cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned[:max_len]


def evaluate_license_triage(
    *,
    repo_meta: dict[str, Any],
    manifests: dict[str, str] | None = None,
    tree_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Conservative, enforced commercial-safe license triage over GitHub metadata & manifests."""
    manifests = manifests or {}
    paths = [str(p) for p in (tree_paths or [])]
    lic_raw = repo_meta.get("license")
    spdx = (
        str(lic_raw.get("spdx_id") or lic_raw.get("key") or "").strip()
        if isinstance(lic_raw, dict)
        else str(lic_raw or "").strip()
    )
    spdx_low = spdx.lower()
    signals: list[str] = []

    has_license_file = any(
        Path(p).name.lower().startswith(("license", "copying", "licence"))
        for p in paths
    )
    if len(paths) >= 5 and not has_license_file:
        signals.append("missing_license_file")

    readme_txt = str(manifests.get("README.md") or "")
    license_txt = str(manifests.get("LICENSE") or manifests.get("LICENSE.md") or manifests.get("LICENSE.txt") or "")
    combined_doc = f"{readme_txt}\n{license_txt}"

    non_commercial_hit = bool(_NON_COMMERCIAL_RE.search(combined_doc))
    weights_hit = bool(_WEIGHTS_TERM_RE.search(combined_doc))
    conditional_hit = bool(_CONDITIONAL_COMMERCIAL_RE.search(combined_doc))
    conflicting_license_file = bool(
        spdx_low in AUTO_ADOPT_LICENSES
        and license_txt
        and re.search(r"\b(?:gnu\s+general\s+public\s+license|affero\s+general\s+public|gplv[23]|agplv?3)\b", license_txt, re.I)
    )
    if conflicting_license_file:
        signals.append("conflicting_license_file")

    code_vs_weights_mismatch = False
    if non_commercial_hit:
        signals.append("non_commercial_text_signal")
        if spdx_low in PERMISSIVE_LABEL_LICENSES and weights_hit:
            code_vs_weights_mismatch = True
            signals.append("code_vs_weights_license_mismatch")
    if conditional_hit:
        signals.append("conditional_commercial_terms_signal")

    # Detect binary-release-only repo with no source code tree
    has_code_files = any(
        Path(p).suffix.lower() in {
            ".py", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs", ".go", ".rs",
            ".c", ".cc", ".cpp", ".h", ".hpp", ".swift", ".java", ".kt", ".rb", ".sh",
        }
        for p in paths
    )
    if paths and not has_code_files and any(p.lower().endswith((".exe", ".msi", ".dmg", ".bin")) for p in paths):
        signals.append("binary_only_no_source")

    if non_commercial_hit or "binary_only_no_source" in signals:
        tier = "non_commercial_signal"
    elif not spdx_low or spdx_low in ("none", "other"):
        tier = "unknown"
        signals.append("missing_spdx")
    elif any(spdx_low.startswith(p) for p in COPYLEFT_PREFIXES):
        tier = "copyleft_spdx"
        signals.append(f"copyleft:{spdx}")
    elif any(tok in spdx_low for tok in CONDITIONAL_SPDX_TOKENS) or conditional_hit:
        tier = "conditional_or_custom"
        signals.append(f"conditional:{spdx or 'text'}")
    elif spdx_low in AUTO_ADOPT_LICENSES:
        tier = "permissive_spdx"
    elif spdx_low in PERMISSIVE_LABEL_LICENSES:
        tier = "conditional_or_custom"
        signals.append(f"manual_review_spdx:{spdx}")
    else:
        tier = "unknown"
        signals.append(f"unrecognized_spdx:{spdx}")

    requires_human_review = bool(
        spdx_low not in AUTO_ADOPT_LICENSES
        or non_commercial_hit
        or code_vs_weights_mismatch
        or conditional_hit
        or conflicting_license_file
        or "binary_only_no_source" in signals
    )

    return {
        "spdx_id": spdx or "UNKNOWN",
        "tier": tier,
        "code_vs_weights_mismatch": code_vs_weights_mismatch,
        "non_commercial_signal": non_commercial_hit,
        "requires_human_review": requires_human_review,
        "signals": signals[:10],
    }


def evaluate_host_fit(
    *,
    repo_meta: dict[str, Any],
    tree_paths: list[str] | None = None,
    manifests: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Conservative 0-disk Apple Silicon M4 & headless-automation triage.

    Always sets `heuristic_only: true` and defaults strictly to `unknown` unless
    explicit concrete signals exist. Never implies verified execution.
    """
    paths = [str(p) for p in (tree_paths or [])]
    lower_paths = {p.lower() for p in paths}
    manifests = manifests or {}
    readme = str(manifests.get("README.md") or "")
    pkg_raw = str(manifests.get("package.json") or "")
    pyproj_raw = str(manifests.get("pyproject.toml") or "")
    desc = str(repo_meta.get("description") or "")
    topics = " ".join(str(t) for t in (repo_meta.get("topics") or []))
    text = f"{desc}\n{topics}\n{readme[:12000]}\n{pyproj_raw[:4000]}"

    runtime_signals: list[str] = []
    if "mlx" in text.lower() or "mlx-audio" in text.lower():
        runtime_signals.append("mlx")
    if "onnxruntime" in text.lower() or "onnx" in topics.lower():
        runtime_signals.append("onnx")
    if "torch" in pyproj_raw.lower() or "pytorch" in topics.lower():
        runtime_signals.append("pytorch")
    if "ffmpeg" in text.lower():
        runtime_signals.append("ffmpeg")
    if "playwright" in pkg_raw.lower() or "puppeteer" in pkg_raw.lower() or "remotion" in pkg_raw.lower():
        runtime_signals.append("chromium")
    if "cmakelists.txt" in lower_paths:
        runtime_signals.append("cmake")
    if "cargo.toml" in lower_paths:
        runtime_signals.append("rust")
    if "package.json" in lower_paths:
        runtime_signals.append("node")
    if "pyproject.toml" in lower_paths or "setup.py" in lower_paths:
        runtime_signals.append("python")
    if any(p.endswith("dockerfile") for p in lower_paths):
        runtime_signals.append("docker")

    signals: list[str] = []
    has_arm64_signal = bool(_ARM64_EXPLICIT_RE.search(text))
    has_cuda_win_signal = bool(_CUDA_ONLY_RE.search(text))
    has_exe_paths = any(p.endswith((".exe", ".msi")) for p in lower_paths)
    has_code_files = any(
        Path(p).suffix.lower() in {".py", ".js", ".ts", ".tsx", ".mjs", ".go", ".rs", ".c", ".cpp", ".swift"}
        for p in paths
    )

    if (has_cuda_win_signal or (has_exe_paths and not has_code_files)) and not has_arm64_signal:
        apple_silicon_fit = "cuda_or_windows_only"
        signals.append("cuda_or_windows_only_signal")
    elif has_arm64_signal and not has_cuda_win_signal:
        apple_silicon_fit = "explicit_arm64_signal"
        signals.append("explicit_arm64_signal")
    else:
        apple_silicon_fit = "unknown"
        if has_arm64_signal and has_cuda_win_signal:
            signals.append("mixed_platform_signals")

    # Automation mode (strictly conservative)
    has_cli_manifest = False
    if pkg_raw:
        try:
            pkg = json.loads(pkg_raw)
            if isinstance(pkg, dict) and pkg.get("bin"):
                has_cli_manifest = True
        except (ValueError, TypeError):
            pass
    if "[project.scripts]" in pyproj_raw or "[tool.poetry.scripts]" in pyproj_raw:
        has_cli_manifest = True

    if paths and not has_code_files and has_exe_paths:
        automation_mode = "binary_release_only"
        signals.append("binary_release_only")
    elif _GUI_ONLY_RE.search(text) and not _HEADLESS_CLI_RE.search(text):
        automation_mode = "gui_only_signal"
        signals.append("gui_only_signal")
    elif has_cli_manifest and _HEADLESS_CLI_RE.search(text):
        automation_mode = "headless_cli_signal"
        signals.append("cli_entrypoint_and_headless_docs")
    elif "pyproject.toml" in lower_paths or "package.json" in lower_paths or "cargo.toml" in lower_paths:
        automation_mode = "library_sdk"
    else:
        automation_mode = "unknown"

    return {
        "apple_silicon_fit": apple_silicon_fit,
        "automation_mode": automation_mode,
        "runtime_signals": sorted(set(runtime_signals))[:8],
        "signals": signals[:8],
        "size_kb": int(repo_meta.get("size") or 0),
        "heuristic_only": True,
    }


def strip_auto_timestamp_lines(content: str) -> str:
    """Canonical body view excluding volatile timestamp header lines for unchanged detection."""
    lines = [
        ln
        for ln in str(content or "").splitlines()
        if not ln.startswith("> Cập nhật tự động:") and not ln.startswith("> Cập nhật lần cuối:")
    ]
    return "\n".join(lines)


def _fsync_dir(dir_path: Path) -> None:
    dfd = -1
    try:
        dfd = os.open(str(dir_path), os.O_RDONLY)
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        if dfd >= 0:
            try:
                os.close(dfd)
            except OSError:
                pass


_ARTIFACT_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _open_verified_runtime_dir_fd(
    target_path: Path,
    *,
    create: bool,
    anchor_dir: Path | None = None,
) -> tuple[int, str, str, str]:
    """Traverse from trusted anchor down to `target_path.parent` using `O_DIRECTORY | O_NOFOLLOW`.

    Prevents parent-directory symlink swaps (e.g. replacing `runtime-docs` with a symlink).
    Returns `(dir_fd, leaf_name, artifact_key, status)`. Caller MUST close `dir_fd` when `>= 0`.
    """
    target = Path(target_path)
    leaf = target.name
    if not leaf or leaf in (".", "..") or not _ARTIFACT_NAME_RE.fullmatch(leaf):
        return -1, "", "", "invalid_artifact_name"

    parent_dir = target.parent
    # Default anchor is `state_dir` (parent of `runtime-docs`), traversing `parent_dir.name` with O_NOFOLLOW.
    raw_anchor = Path(anchor_dir) if anchor_dir is not None else parent_dir.parent
    try:
        rel_parts = parent_dir.relative_to(raw_anchor).parts
    except ValueError:
        return -1, "", "", "outside_anchor_dir"
    if not rel_parts or any(p in ("", ".", "..") for p in rel_parts):
        return -1, "", "", "invalid_parent_path"

    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofol = getattr(os, "O_NOFOLLOW", 0)
    cur_fd = -1
    try:
        # Verify anchor exists without following a symlink at the anchor leaf itself.
        if create:
            raw_anchor.mkdir(parents=True, exist_ok=True)
        try:
            cur_fd = os.open(str(raw_anchor), os.O_RDONLY | o_dir | o_nofol)
        except FileNotFoundError:
            return -1, "", "", "parent_missing"
        except OSError:
            return -1, "", "", "parent_symlink_or_unreadable"

        anchor_st = os.fstat(cur_fd)
        if not stat.S_ISDIR(anchor_st.st_mode):
            os.close(cur_fd)
            return -1, "", "", "parent_not_dir"
        if anchor_st.st_uid != os.getuid():
            os.close(cur_fd)
            return -1, "", "", "parent_owner_mismatch"

        for part in rel_parts:
            try:
                nxt_fd = os.open(part, os.O_RDONLY | o_dir | o_nofol, dir_fd=cur_fd)
            except FileNotFoundError:
                if not create:
                    os.close(cur_fd)
                    return -1, "", "", "parent_missing"
                try:
                    os.mkdir(part, 0o755, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                except OSError:
                    os.close(cur_fd)
                    return -1, "", "", "parent_symlink_or_unreadable"
                try:
                    nxt_fd = os.open(part, os.O_RDONLY | o_dir | o_nofol, dir_fd=cur_fd)
                except OSError:
                    os.close(cur_fd)
                    return -1, "", "", "parent_symlink_or_unreadable"
            except OSError:
                os.close(cur_fd)
                return -1, "", "", "parent_symlink_or_unreadable"

            nxt_st = os.fstat(nxt_fd)
            os.close(cur_fd)
            cur_fd = nxt_fd
            if not stat.S_ISDIR(nxt_st.st_mode):
                os.close(cur_fd)
                return -1, "", "", "parent_not_dir"
            if nxt_st.st_dev != anchor_st.st_dev:
                os.close(cur_fd)
                return -1, "", "", "parent_device_mismatch"
            if nxt_st.st_uid != os.getuid():
                os.close(cur_fd)
                return -1, "", "", "parent_owner_mismatch"

        # Derive canonical artifact_key from verified anchor + verified relative components (never resolving target/parent!)
        artifact_key = str(raw_anchor.resolve().joinpath(*rel_parts, leaf))
        return cur_fd, leaf, artifact_key, "ok"
    except Exception:
        if cur_fd >= 0:
            try:
                os.close(cur_fd)
            except OSError:
                pass
        return -1, "", "", "parent_symlink_or_unreadable"


def write_runtime_artifact(
    db: Any,
    target_path: Path,
    content: str,
    *,
    schema_version: int = _ARTIFACT_SCHEMA_VERSION,
    anchor_dir: Path | None = None,
    _crash_hook: Any = None,
) -> dict[str, Any]:
    """Serialize Markdown projection writes via per-artifact SQLite lease, `dir_fd` `O_NOFOLLOW`, and two-phase digest CAS.

    Write protocol:
      1. Open and verify the parent directory descriptor via `O_DIRECTORY | O_NOFOLLOW` (fail-closed on symlinked parent).
      2. Acquire SQLite lease `artifact-write:<filename>`.
      3. Compute canonical `body_sha256` (excluding volatile timestamp line). If unchanged AND
         existing on-disk bytes already match `active_sha256` with `pending_sha256 IS NULL`,
         skip rewriting cleanly.
      4. Phase 1 DB commit (`BEGIN IMMEDIATE`): increment `artifact_gen` CAS and record
         `pending_sha256 = sha256(content_bytes)`.
      5. Write temp file relative to `dir_fd` (`O_CREAT | O_EXCL | O_NOFOLLOW`), `fsync`,
         atomic `os.replace(..., src_dir_fd=dir_fd, dst_dir_fd=dir_fd)`, `os.fsync(dir_fd)`.
      6. Phase 2 DB commit (`BEGIN IMMEDIATE`): set `active_sha256 = sha256`, `pending_sha256 = NULL`,
         `body_sha256 = body_hash` guarded by `WHERE artifact_gen = new_gen`.

    `_crash_hook(stage)` is a test-only injection point (`after_pending`, `after_replace`).
    """
    target = Path(target_path)
    dir_fd, leaf, artifact_key, dir_status = _open_verified_runtime_dir_fd(
        target, create=True, anchor_dir=anchor_dir
    )
    if dir_fd < 0:
        raise PermissionError(f"Runtime artifact directory rejected ({dir_status}): {target.parent}")

    lease_key = f"artifact-write:{leaf}"
    holder = new_id("art")
    acquired = False
    try:
        # Acquire per-artifact lease (short wait retry to serialize concurrent writers cleanly)
        for _ in range(20):
            res = db.acquire_execution_leases(
                [lease_key],
                holder_id=holder,
                workload_kind="artifact_write",
                project_slug="factory",
                ttl_seconds=60,
            )
            if res.get("acquired"):
                acquired = True
                break
            import time as _time
            _time.sleep(0.05)
        if not acquired:
            raise RuntimeError(f"Could not acquire artifact write lease for {leaf}")

        raw_bytes = content.encode("utf-8")
        full_sha = hashlib.sha256(raw_bytes).hexdigest()
        body_sha = hashlib.sha256(strip_auto_timestamp_lines(content).encode("utf-8")).hexdigest()
        now = utc_now_iso()

        # Skip rewrite only if body unchanged AND disk already verified cleanly against active_sha256
        with db.connection() as conn:
            row = conn.execute(
                "SELECT artifact_gen, active_sha256, pending_sha256, body_sha256 FROM resource_artifact_digests WHERE artifact_path = ?",
                (artifact_key,),
            ).fetchone()
        if row and row["pending_sha256"] is None and row["body_sha256"] == body_sha:
            ok_disk, _, _ = read_verified_runtime_artifact(db, target, anchor_dir=anchor_dir)
            if ok_disk:
                return {
                    "written": False,
                    "path": str(target),
                    "sha256": str(row["active_sha256"]),
                    "artifact_gen": int(row["artifact_gen"]),
                }

        # Phase 1: record pending_sha256 + CAS bump artifact_gen BEFORE modifying disk
        with db.transaction() as conn:
            cur = conn.execute(
                "SELECT artifact_gen FROM resource_artifact_digests WHERE artifact_path = ?",
                (artifact_key,),
            ).fetchone()
            prev_gen = int(cur["artifact_gen"]) if cur else 0
            new_gen = prev_gen + 1
            if cur is None:
                conn.execute(
                    """
                    INSERT INTO resource_artifact_digests (
                        artifact_path, artifact_gen, active_sha256, pending_sha256,
                        body_sha256, schema_version, generated_at
                    ) VALUES (?, ?, '', ?, '', ?, ?)
                    """,
                    (artifact_key, new_gen, full_sha, int(schema_version), now),
                )
            else:
                updated = conn.execute(
                    """
                    UPDATE resource_artifact_digests
                       SET artifact_gen = ?, pending_sha256 = ?, schema_version = ?, generated_at = ?
                     WHERE artifact_path = ? AND artifact_gen = ?
                    """,
                    (new_gen, full_sha, int(schema_version), now, artifact_key, prev_gen),
                )
                if updated.rowcount != 1:
                    raise RuntimeError(f"Concurrent artifact_gen CAS conflict for {leaf}")

        if _crash_hook is not None:
            _crash_hook("after_pending")

        tmp_name = f".{leaf}.{new_id('tmp')}"
        tmp_created = False
        try:
            fd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o644,
                dir_fd=dir_fd,
            )
            tmp_created = True
            try:
                view = memoryview(raw_bytes)
                written_n = 0
                while written_n < len(raw_bytes):
                    n = os.write(fd, view[written_n:])
                    if n <= 0:
                        raise OSError("Short write while persisting runtime artifact")
                    written_n += n
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp_name, leaf, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            tmp_created = False
            try:
                os.fsync(dir_fd)
            except OSError:
                pass
        finally:
            if tmp_created:
                try:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                except OSError:
                    pass

        if _crash_hook is not None:
            _crash_hook("after_replace")

        # Phase 2: promote pending -> active under CAS guard
        with db.transaction() as conn:
            done = conn.execute(
                """
                UPDATE resource_artifact_digests
                   SET active_sha256 = ?, pending_sha256 = NULL, body_sha256 = ?, generated_at = ?
                 WHERE artifact_path = ? AND artifact_gen = ?
                """,
                (full_sha, body_sha, now, artifact_key, new_gen),
            )
            if done.rowcount != 1:
                raise RuntimeError(f"Artifact finalization CAS conflict for {leaf}")

        return {
            "written": True,
            "path": str(target),
            "sha256": full_sha,
            "artifact_gen": new_gen,
        }
    finally:
        if acquired:
            try:
                db.release_execution_leases([lease_key], holder)
            except Exception:
                pass
        try:
            os.close(dir_fd)
        except OSError:
            pass


def read_verified_runtime_artifact(
    db: Any,
    target_path: Path,
    *,
    anchor_dir: Path | None = None,
    max_bytes: int = 2 * 1024 * 1024,
) -> tuple[bool, str | None, str]:
    """Read-once `dir_fd` + `O_NOFOLLOW` artifact verification against SQLite `active_sha256`.

    Traverses from trusted anchor to parent directory with `O_DIRECTORY | O_NOFOLLOW`, opens the
    leaf relative to `dir_fd` with `O_NOFOLLOW`, verifies regular file & device match, hashes
    the exact byte buffer returned, and fails closed on any symlink, tamper, or pending crash state.
    """
    target = Path(target_path)
    dir_fd, leaf, artifact_key, dir_status = _open_verified_runtime_dir_fd(
        target, create=False, anchor_dir=anchor_dir
    )
    if dir_fd < 0:
        return False, None, dir_status

    try:
        dir_st = os.fstat(dir_fd)
        try:
            fd = os.open(leaf, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dir_fd)
        except FileNotFoundError:
            return False, None, "missing"
        except OSError:
            return False, None, "symlink_or_unreadable"

        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return False, None, "not_regular_file"
            if st.st_dev != dir_st.st_dev:
                return False, None, "device_mismatch"
            if st.st_size > max_bytes:
                return False, None, "oversized_artifact"
            chunks: list[bytes] = []
            total = 0
            while True:
                blk = os.read(fd, 65536)
                if not blk:
                    break
                total += len(blk)
                if total > max_bytes:
                    return False, None, "oversized_artifact"
                chunks.append(blk)
            raw = b"".join(chunks)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            pass

    with db.connection() as conn:
        row = conn.execute(
            "SELECT active_sha256, pending_sha256, artifact_gen FROM resource_artifact_digests WHERE artifact_path = ?",
            (artifact_key,),
        ).fetchone()
    if not row:
        return False, None, "missing_digest_record"
    if row["pending_sha256"] is not None:
        return False, None, "pending_crash_recovery"
    expected_sha = str(row["active_sha256"] or "")
    if not expected_sha:
        return False, None, "empty_active_digest"

    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != expected_sha:
        return False, None, "digest_mismatch"
    return True, raw.decode("utf-8", errors="replace"), "verified"


def verify_runtime_artifacts_status(db: Any, paths: dict[str, Path]) -> dict[str, Any]:
    """Return integrity status map for all runtime Markdown artifacts without mutating disk."""
    items: dict[str, Any] = {}
    all_ok = True
    for name, path in paths.items():
        ok, _, reason = read_verified_runtime_artifact(db, path)
        items[name] = {"ok": ok, "status": reason, "path": str(path)}
        if not ok:
            all_ok = False
    return {"ok": all_ok, "artifacts": items}
