"""Phase 1 Read-Only Feature Review Runner (AC-10, AC-11, H1=null — v4.0.1).

Responsibilities:
  1. Create a Detached Read-Only Snapshot (`git archive HEAD` + POSIX `chmod -R a-w`)
     on `/Volumes/WD_BLACK/System/Temp/sf-review-snapshots/<snapshot_id>/` so the live
     project repository is NEVER passed as the Reviewer's `cwd`.
  2. Assemble minimal Review Prompt + reproducibility provenance (`standards_hash`,
     `context_compiler_version`, `project_os_digest`, `policy_snapshot`).
  3. Launch Reviewer through `RunManager` with `use_sandbox=True` (macOS Seatbelt)
     and verified adapter capabilities.
  4. On completion: verify snapshot immutability (H3), parse strict `sf-agent-review`
     JSON rubric (forcing `H1 = null` for Phase 1), persist to `verification_results`
     in `factory.db`, AND project to `project-os/verification/reviews/<id>.review.json`
     reusing SoftwareFactory's single Review Record format (no duplicate Review Engine).
  5. Clean up temporary read-only snapshot & scratch directories safely.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

_MODULE_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SF_ROOT = Path(os.environ.get("SF_ROOT") or _MODULE_REPO_ROOT)
if str(_MODULE_REPO_ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(_MODULE_REPO_ROOT / "dashboard"))

import cli_adapters  # noqa: E402

from .capabilities import (  # noqa: E402
    _cleanup_readonly_dir,
    _make_readonly_dir,
    compute_dir_digest,
    select_adapter,
)
from .contracts import (  # noqa: E402
    DiskHeadroomMode,
    ExecutionProfile,
    ExecutionStatus,
    VerificationStatus,
    WorkItemStatus,
    new_id,
    utc_now_iso,
)
from .db import ControlPlaneDB  # noqa: E402
from .path_policy import is_sensitive_path  # noqa: E402
from .run_manager import RunManager  # noqa: E402
from .storage_guard import StorageGuard  # noqa: E402

_SAFE_FEATURE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _strip_dot_slash(p: str) -> str:
    s = p
    while s.startswith("./"):
        s = s[2:]
    return s


def _validate_feature_id(fid: str, label: str = "feature_id") -> str:
    clean = str(fid or "").strip()
    if not clean or ".." in clean or "/" in clean or "\\" in clean or not _SAFE_FEATURE_ID_RE.match(clean):
        raise ValueError(f"Invalid {label}: {fid!r}")
    return clean

FEATURE_PILLARS: dict[str, int] = {
    "functional": 35,
    "security": 20,
    "uxBenchmark": 20,
    "reliability": 15,
    "aiQuality": 10,
}

_FENCED_REVIEW_RE = re.compile(r"```(?:sf-agent-review|json)\s*\n(.*?)\n```", re.S | re.I)


def _git_bin() -> str:
    for cand in (
        "/opt/homebrew/bin/git",
        "/Library/Developer/CommandLineTools/usr/bin/git",
        "/usr/local/bin/git",
    ):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return "git"


def _resolve_git_root(project_dir: Path) -> Path | None:
    if (project_dir / ".git").exists():
        return project_dir
    if (project_dir / "app" / ".git").exists():
        return project_dir / "app"
    return None


def _file_sha256(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def create_readonly_review_snapshot(
    *,
    project_dir: Path,
    snapshots_root: Path,
    snapshot_name: str,
) -> dict[str, Any]:
    """Export a clean committed `git archive HEAD` snapshot and lock it POSIX read-only (`a-w`)."""
    git_root = _resolve_git_root(project_dir)
    if not git_root:
        raise ValueError(f"Project {project_dir} has no git repository for read-only snapshot")

    git = _git_bin()
    head_res = subprocess.run(
        [git, "-C", str(git_root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if head_res.returncode != 0:
        raise RuntimeError(f"git rev-parse HEAD failed: {head_res.stderr.strip()}")
    base_commit = head_res.stdout.strip()

    snap_dir = snapshots_root / snapshot_name
    snap_dir.mkdir(parents=True, exist_ok=True)
    # Stream git archive directly to a temp tar file on WD_BLACK (never buffers full repo in Python RAM!)
    tmp_tar = snapshots_root / f".{snapshot_name}.tar"
    try:
        with open(tmp_tar, "wb") as tar_out:
            arch_res = subprocess.run(
                [git, "-C", str(git_root), "archive", "--format=tar", "HEAD"],
                stdout=tar_out,
                stderr=subprocess.PIPE,
                timeout=45,
            )
        if arch_res.returncode != 0:
            raise RuntimeError(f"git archive HEAD failed: {arch_res.stderr.decode('utf-8', 'replace')[:240]}")

        with tarfile.open(name=tmp_tar, mode="r:") as tf:
            # Filter out any unsafe paths or secrets (.env, .env.*, *.pem, *.key, etc.)
            safe_members = []
            for m in tf.getmembers():
                norm = _strip_dot_slash(m.name)
                if not norm or norm == "." or ".." in Path(norm).parts or norm.startswith("/"):
                    continue
                if is_sensitive_path(norm):
                    continue
                base = Path(norm).name
                if base == ".env" or (base.startswith(".env.") and base not in (".env.example", ".env.sample", ".env.template")):
                    continue
                if base.endswith((".pem", ".key", ".session")):
                    continue
                if m.issym() or m.islnk():
                    # Skip symlinks pointing outside snapshot
                    if m.linkname.startswith("/") or ".." in Path(m.linkname).parts:
                        continue
                safe_members.append(m)
            tf.extractall(path=snap_dir, members=safe_members, filter="data")
    finally:
        try:
            if tmp_tar.exists():
                tmp_tar.unlink()
        except OSError:
            pass

    pre_digest = compute_dir_digest(snap_dir)
    _make_readonly_dir(snap_dir)

    return {
        "snapshot_dir": snap_dir,
        "base_git_commit": base_commit,
        "pre_snapshot_digest": pre_digest,
        "git_root": git_root,
    }


def build_feature_review_prompt(
    *,
    project_slug: str,
    feature_id: str,
    spec: dict[str, Any],
    review: dict[str, Any],
    custom_instructions: str = "",
) -> str:
    """Build concise, Phase-1 read-only Agent Review prompt with strict JSON output contract."""
    open_notes = [n for n in (review.get("humanReview", {}).get("notes") or []) if n.get("status") == "open"]
    lines = [
        f"You are performing a READ-ONLY Phase 1 Engineering Review for feature `{feature_id}` in project `{project_slug}`.",
        "",
        "STRICT RULES:",
        "1. You are inside a detached READ-ONLY snapshot. Do NOT create, edit, or delete any files.",
        "2. Do NOT execute tests or install packages (H1 deterministic tests are NOT assessed in Phase 1; set h1DeterministicPass to null).",
        "3. Be time-efficient: inspect the key flow node implementation files, context card, and test assertions in at most 2–4 concise batched reads (do not dump entire repo or search unrelated files).",
        "4. Evaluate honestly across the 5 scoring pillars (total 100 pts) and H2 Security & Invariants, then immediately emit the final JSON block.",
        "",
        f"Feature Spec (`project-os/verification/features/{feature_id}.json`):",
        f"- Summary/Owner: {spec.get('owner', '')} · status: {spec.get('status', '')}",
        f"- Context card: `{spec.get('context', '')}`",
        f"- Repair paths: {', '.join('`' + p + '`' for p in (spec.get('repairPaths') or []))}",
        "- Flow nodes:",
    ]
    for node in spec.get("flow") or []:
        lines.append(f"  - `{node.get('id')}` (`{node.get('path')}`): {node.get('check')}")
    lines.append("- Scenarios:")
    for sc in spec.get("scenarios") or []:
        lines.append(f"  - `{sc.get('id')}` [{sc.get('lane')}]: {sc.get('expect')}")
    if spec.get("coverage"):
        lines.append("- Declared coverage files:")
        for cov in spec["coverage"]:
            lines.append(f"  - `{cov.get('path')}` ({cov.get('kind')})")
    if open_notes:
        lines.append(f"- Open human notes ({len(open_notes)}):")
        for n in open_notes:
            lines.append(f"  - [{n.get('severity')}] {n.get('targetType')}:{n.get('targetId')}: {n.get('text')}")
    if custom_instructions.strip():
        lines.append(f"- Extra focus from operator: {custom_instructions.strip()}")

    lines.extend([
        "",
        "OUTPUT CONTRACT (MANDATORY):",
        "End your response with ONE fenced JSON block tagged ```sf-agent-review matching this exact schema:",
        "```sf-agent-review",
        json.dumps({
            "status": "needs_fix",
            "gates": {
                "h1DeterministicPass": None,
                "h2SecurityInvariants": True,
                "h3SourceIntegrity": True,
            },
            "breakdown": {
                "functional": 30,
                "security": 18,
                "uxBenchmark": 16,
                "reliability": 13,
                "aiQuality": 8,
            },
            "benchmarkStatus": "none",
            "summary": "Concise evidence-backed summary citing specific files read.",
            "findings": [
                {
                    "severity": "minor",
                    "targetType": "node",
                    "targetId": "<node_id_or_feature_id>",
                    "path": "<relative_file_path>",
                    "message": "Specific finding backed by code evidence.",
                }
            ],
        }, indent=2),
        "```",
    ])
    return "\n".join(lines)


def parse_agent_review_payload(raw_reply: str) -> tuple[dict[str, Any] | None, str]:
    """Extract and validate the fenced `sf-agent-review` JSON object from CLI reply text."""
    text = (raw_reply or "").strip()
    if not text:
        return None, "Empty reply from reviewer CLI"

    matches = _FENCED_REVIEW_RE.findall(text)
    candidates: list[str] = list(reversed(matches))
    if not candidates:
        # Try parsing whole text or last JSON object brace span
        candidates.append(text)
        brace_start = text.rfind("{")
        brace_end = text.rfind("}")
        if 0 <= brace_start < brace_end:
            # Walk backward to find outermost valid JSON object containing "breakdown" or "gates"
            for m in re.finditer(r"\{", text):
                sub = text[m.start() : brace_end + 1]
                if '"gates"' in sub or '"breakdown"' in sub:
                    candidates.append(sub)
                    break

    parsed: dict[str, Any] | None = None
    for cand in candidates:
        try:
            obj = json.loads(cand.strip())
            if isinstance(obj, dict) and ("gates" in obj or "breakdown" in obj or "summary" in obj):
                parsed = obj
                break
        except json.JSONDecodeError:
            continue

    if parsed is None:
        return None, "Could not find a valid sf-agent-review JSON block in reviewer output"

    # Validate & normalize 5 pillars
    raw_bd = parsed.get("breakdown") or {}
    breakdown: dict[str, dict[str, Any]] = {}
    total = 0.0
    has_any = False
    for pillar, max_pts in FEATURE_PILLARS.items():
        raw_val = raw_bd.get(pillar)
        val = raw_val.get("score") if isinstance(raw_val, dict) else raw_val
        if val is not None:
            try:
                fval = float(val)
            except (TypeError, ValueError):
                return None, f"Invalid numeric score for pillar {pillar}: {val!r}"
            if fval < 0 or fval > max_pts:
                fval = max(0.0, min(float(max_pts), fval))
            total += fval
            has_any = True
            breakdown[pillar] = {"score": round(fval, 1), "max": max_pts}
        else:
            breakdown[pillar] = {"score": None, "max": max_pts}

    gates_in = parsed.get("gates") or {}
    h2 = gates_in.get("h2SecurityInvariants")
    h2_bool = h2 if isinstance(h2, bool) else None

    bench_status = str(parsed.get("benchmarkStatus") or "none").strip()
    if bench_status not in ("none", "aligned", "diverged", "stale"):
        bench_status = "none"

    findings_raw = parsed.get("findings") or []
    findings = [f for f in findings_raw if isinstance(f, dict)][:50]

    normalized = {
        "raw_status": str(parsed.get("status") or "needs_fix").strip(),
        "score": round(total, 1) if has_any else None,
        "gates": {
            "h1DeterministicPass": None,  # Phase 1 locked policy: H1 = null (not assessed)
            "h2SecurityInvariants": h2_bool,
            "h3SourceIntegrity": None,    # Filled deterministically by Control Plane
        },
        "breakdown": breakdown,
        "benchmarkStatus": bench_status,
        "summary": str(parsed.get("summary") or "").strip()[:1000],
        "findings": findings,
    }
    return normalized, ""


def _save_review_projection(
    project_dir: Path,
    spec: dict[str, Any],
    *,
    run_id: str,
    review_payload: dict[str, Any],
    source_hash: str,
) -> Path:
    """Write Review Record projection in the exact canonical schema of `dashboard/server.py`."""
    fid = _validate_feature_id(str(spec.get("id") or ""), "spec.id")
    reviews_dir = project_dir / "project-os" / "verification" / "reviews"
    reviews_dir.mkdir(parents=True, exist_ok=True)
    review_path = reviews_dir / f"{fid}.review.json"
    review_path.resolve(strict=False).relative_to(reviews_dir.resolve())

    if review_path.is_file():
        try:
            review = json.loads(review_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            review = None
    else:
        review = None

    if not isinstance(review, dict) or review.get("featureId") != fid:
        bench = spec.get("benchmark")
        review = {
            "version": 1,
            "featureId": fid,
            "reviewMode": "benchmark_auto" if (isinstance(bench, dict) and bench.get("autoReview")) else "human_first",
            "agentReview": {
                "status": "not_run",
                "score": None,
                "maxScore": 100,
                "gates": {"h1DeterministicPass": None, "h2SecurityInvariants": None, "h3SourceIntegrity": None},
                "breakdown": {k: {"score": None, "max": v} for k, v in FEATURE_PILLARS.items()},
                "benchmarkStatus": "aligned" if isinstance(bench, dict) else "none",
                "sourceHash": None,
                "lastRunAt": None,
                "summary": "",
                "findings": [],
            },
            "humanReview": {"status": "pending", "reviewedAt": None, "notes": []},
            "history": [],
        }

    now = utc_now_iso()
    review["agentReview"] = {
        "status": review_payload["status"],
        "score": review_payload["score"],
        "maxScore": 100,
        "gates": review_payload["gates"],
        "breakdown": review_payload["breakdown"],
        "benchmarkStatus": review_payload["benchmarkStatus"],
        "sourceHash": source_hash,
        "lastRunAt": now,
        "summary": review_payload["summary"],
        "findings": review_payload["findings"],
    }
    review.setdefault("history", []).append({
        "timestamp": now,
        "actor": "agent",
        "action": "agent_review",
        "runId": run_id,
        "summary": (
            f"Phase 1 Read-Only Review ({run_id}): {review_payload['status']} "
            f"(score: {review_payload['score'] if review_payload['score'] is not None else '—'}/100, H1=null) "
            f"— {review_payload['summary'][:140]}"
        ),
    })

    tmp = review_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(review, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, review_path)
    return review_path


class ReviewRunner:
    """Orchestrates Phase 1 Read-Only Agent Review vertical slice end-to-end."""

    def __init__(
        self,
        db: ControlPlaneDB,
        storage_guard: StorageGuard,
        run_manager: RunManager,
        *,
        sf_root: Path = SF_ROOT,
        use_sandbox: bool = True,
        compiler: Any = None,
    ) -> None:
        self.db = db
        self.guard = storage_guard
        self.rm = run_manager
        self.sf_root = sf_root
        self.use_sandbox = use_sandbox
        self.compiler = compiler

    def start_feature_review(
        self,
        *,
        project_slug: str,
        feature_id: str,
        adapter_override: str = "",
        model: str = "",
        timeout_seconds: int = 180,
        custom_instructions: str = "",
        origin_surface: str = "feature",
    ) -> dict[str, Any]:
        """Create read-only snapshot, select verified adapter, and dispatch Agent Review run."""
        feature_id = _validate_feature_id(feature_id, "feature_id")
        self.guard.assert_disk_headroom(DiskHeadroomMode.NEW_RUN)
        proj = self.db.get_project_by_slug(project_slug)
        if not proj:
            self.db.sync_projects_from_manifest(self.sf_root)
            proj = self.db.get_project_by_slug(project_slug)
        if not proj:
            raise ValueError(f"Unknown project: {project_slug}")
        if proj["status"] in ("archived",):
            raise PermissionError(f"Project '{project_slug}' is archived; reviews blocked by policy.")

        project_dir = Path(proj["canonical_path"])
        features_dir = project_dir / "project-os" / "verification" / "features"
        spec_path = features_dir / f"{feature_id}.json"
        try:
            spec_path.resolve(strict=False).relative_to(features_dir.resolve())
        except ValueError as exc:
            raise ValueError(f"Invalid feature spec path for {feature_id!r}") from exc
        if not spec_path.is_file():
            raise ValueError(f"Feature spec not found: {spec_path}")

        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        if spec.get("id"):
            _validate_feature_id(str(spec["id"]), "spec.id")
        review_path = project_dir / "project-os" / "verification" / "reviews" / f"{feature_id}.review.json"
        review = json.loads(review_path.read_text(encoding="utf-8")) if review_path.is_file() else {"humanReview": {"notes": []}}

        # Respect project policy default_adapter & allowed_adapters (consistent with ChatService/FixRunner)
        from .context_compiler import ContextCompiler
        from .governance_store import GovernanceStore
        policy = GovernanceStore(self.db).get_or_create_project_policy(proj["project_id"])
        adapter_rec = select_adapter(
            self.db,
            project_default=str(policy.get("default_adapter") or ""),
            allowed_adapters=policy.get("allowed_adapters") or None,
            user_override=adapter_override,
            require_readonly=True,
            require_structured=True,
        )
        adapter_id = adapter_rec["adapter_id"]
        adapter_spec = cli_adapters.get_adapter_spec(adapter_id) or {"id": adapter_id, "env_keys": [], "binaries": []}
        cli_cfg = cli_adapters._load_config().get("adapters", {}).get(adapter_id, {})
        binary_path = adapter_rec["binary_path"] or cli_adapters._resolve_binary(
            adapter_spec, cli_cfg, cli_adapters._build_env(cli_cfg.get("env_overrides"), adapter_id=adapter_id)
        )
        if not binary_path:
            raise RuntimeError(f"Adapter binary unavailable for {adapter_id}")

        # Build Detached Read-Only Snapshot (live repo is NEVER execution_cwd!)
        snap_name = new_id(f"rev_{project_slug}_{feature_id.replace('.', '_')}")
        snap_target = self.guard.config.review_snapshots_dir / snap_name
        self.guard.assert_volume_identity(snap_target, require_writable=True)
        try:
            snap_target.resolve(strict=False).relative_to(self.guard.config.review_snapshots_dir.resolve())
        except ValueError as exc:
            raise ValueError(f"Snapshot path escapes review_snapshots_dir: {snap_target}") from exc

        snap_info = create_readonly_review_snapshot(
            project_dir=project_dir,
            snapshots_root=self.guard.config.review_snapshots_dir,
            snapshot_name=snap_name,
        )
        snap_dir: Path = snap_info["snapshot_dir"]

        try:
            # Compile token-budgeted context pack (P1-B) using shared compiler (with task-aware resource auto-selection)
            compiler = self.compiler if self.compiler is not None else ContextCompiler()
            compiled_ctx = compiler.compile_context(
                project_dir=project_dir,
                project_slug=project_slug,
                feature_id=feature_id,
                execution_profile=ExecutionProfile.REVIEW.value,
                token_budget=5000,
                custom_instructions=custom_instructions,
            )
            prompt = build_feature_review_prompt(
                project_slug=project_slug,
                feature_id=feature_id,
                spec=spec,
                review=review,
                custom_instructions=custom_instructions,
            )
            if compiled_ctx.get("prompt_context"):
                prompt = (
                    f"{prompt}\n\n"
                    "## Pre-Compiled Budgeted Feature Context (use this first; avoid redundant full-repo scans)\n"
                    f"{compiled_ctx['prompt_context']}"
                )

            eff_model = str(model or cli_cfg.get("default_model") or "").strip()
            if adapter_id == "codex_local" and (not eff_model or eff_model.lower().startswith("cx/")):
                eff_model = cli_adapters.CODEX_ASTRA_MODEL
            cmd = cli_adapters.build_command(
                adapter_id,
                binary_path,
                prompt,
                model=eff_model,
                cwd=str(snap_dir),
                timeout_seconds=timeout_seconds,
                adapter_cfg=cli_cfg,
                probe_mode=True,  # Enables native read-only / plan flags!
            )

            # Reproducibility provenance (P1 #11)
            standards_hash = _file_sha256(self.sf_root / "standards" / "feature-mapping.md")
            project_os_digest = _file_sha256(project_dir / "project-os" / "current-state.md")
            injected_refs = list(compiled_ctx.get("injected_context_refs") or [])
            if not any(r.get("kind") == "feature_spec" for r in injected_refs):
                injected_refs.insert(0, {"kind": "feature_spec", "path": f"project-os/verification/features/{feature_id}.json", "sha256": _file_sha256(spec_path)})

            extra_read = [str(Path(binary_path).resolve().parent)]

            return self.rm.submit_run(
                project_id=proj["project_id"],
                feature_id=feature_id,
                execution_profile=ExecutionProfile.REVIEW.value,
                title=f"Agent Review: {feature_id}",
                adapter_id=adapter_id,
                cmd=cmd,
                repo_root=str(project_dir),
                execution_cwd=str(snap_dir),
                rendered_prompt=prompt,
                adapter_env_keys=list(adapter_spec.get("env_keys") or []),
                env_overrides=cli_cfg.get("env_overrides"),
                model=eff_model,
                base_git_commit=snap_info["base_git_commit"],
                origin_surface=origin_surface,
                timeout_seconds=timeout_seconds,
                use_sandbox=self.use_sandbox,
                readonly_workspace=True,
                sandbox_extra_read_paths=extra_read,
                injected_context_refs=injected_refs,
                adapter_capabilities=adapter_rec,
                standards_hash=standards_hash,
                context_compiler_version=str(compiled_ctx.get("compiler_version") or "v3-smart-compacted"),
                context_tokens_est=compiled_ctx.get("context_tokens_est"),
                project_os_digest=project_os_digest,
                policy_snapshot={
                    "phase": 1,
                    "h1_policy": "null_not_assessed",
                    "readonly_snapshot": True,
                    "sandbox_enabled": self.use_sandbox,
                },
                pre_snapshot_digest=snap_info["pre_snapshot_digest"],
            )
        except Exception:
            if snap_dir.is_dir():
                _cleanup_readonly_dir(snap_dir)
            raise

    def finalize_review_run(self, run_id: str) -> dict[str, Any] | None:
        """Verify snapshot H3 immutability, parse review JSON, persist to DB & project review JSON."""
        detail = self.db.get_run_detail(run_id)
        if not detail:
            return None
        run = detail["run"]
        if run["execution_profile"] != ExecutionProfile.REVIEW.value:
            return None
        if run["verification_status"] != VerificationStatus.NOT_RUN.value:
            return None

        # Atomically claim verification ('not_run' -> 'running') to prevent duplicate finalization races
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            claim_res = conn.execute(
                """
                UPDATE runs
                   SET verification_status = ?, updated_at = ?
                 WHERE id = ? AND verification_status = ?
                """,
                (
                    VerificationStatus.RUNNING.value,
                    utc_now_iso(),
                    run_id,
                    VerificationStatus.NOT_RUN.value,
                ),
            )
            if claim_res.rowcount != 1:
                return None

        snap_dir = Path(run["execution_cwd"])
        scratch_dir = self.guard.config.review_snapshots_dir / f"{run_id}_scratch"
        replay = detail.get("replay") or {}
        pre_digest = str(replay.get("pre_snapshot_digest") or "")

        try:
            # 1) Non-succeeded execution -> mark verification skipped & work item blocked
            if run["execution_status"] != ExecutionStatus.SUCCEEDED.value:
                with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                    now = utc_now_iso()
                    conn.execute(
                        "UPDATE runs SET verification_status = 'skipped', updated_at = ? WHERE id = ?",
                        (now, run_id),
                    )
                    wi_status = (
                        WorkItemStatus.CANCELLED.value
                        if run["execution_status"] == ExecutionStatus.CANCELLED.value
                        else WorkItemStatus.BLOCKED.value
                    )
                    conn.execute(
                        "UPDATE work_items SET status = ?, updated_at = ? WHERE id = ?",
                        (wi_status, now, run["work_item_id"]),
                    )
                return {"ok": False, "reason": f"execution_status={run['execution_status']}"}

            # 2) H3 Read-Only Snapshot Integrity Check (deterministic!)
            violations: list[dict[str, Any]] = []
            h3_ok = True
            if snap_dir.is_dir() and pre_digest:
                post_digest = compute_dir_digest(snap_dir)
                if post_digest != pre_digest:
                    h3_ok = False
                    violations.append({
                        "code": "h3_snapshot_mutated",
                        "message": f"Read-only snapshot digest changed ({pre_digest[:12]} -> {post_digest[:12]})",
                    })

            # 3) Parse CLI stdout/stderr using existing cli_adapters.parse_cli_output() (capped at 2 MiB)
            log_dir = Path(run["log_dir"])
            max_log_read = 2 * 1024 * 1024
            stdout_p = log_dir / "stdout.log"
            stderr_p = log_dir / "stderr.log"
            stdout_text = stdout_p.read_bytes()[-max_log_read:].decode("utf-8", errors="replace") if stdout_p.is_file() else ""
            stderr_text = stderr_p.read_bytes()[-max_log_read:].decode("utf-8", errors="replace") if stderr_p.is_file() else ""
            cli_parsed = cli_adapters.parse_cli_output(run["adapter_id"], stdout_text, stderr_text)
            usage = cli_parsed.get("usage") or {}

            with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                conn.execute(
                    """
                    UPDATE runs
                       SET adapter_session_id = COALESCE(NULLIF(?, ''), adapter_session_id),
                           model = COALESCE(NULLIF(?, ''), model),
                           input_tokens = ?,
                           output_tokens = ?,
                           total_tokens = ?,
                           cost_usd = ?,
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (
                        str(cli_parsed.get("session_id") or ""),
                        str(cli_parsed.get("model_used") or ""),
                        usage.get("input_tokens"),
                        usage.get("output_tokens"),
                        usage.get("total_tokens"),
                        usage.get("cost_usd"),
                        utc_now_iso(),
                        run_id,
                    ),
                )

            review_obj, parse_err = parse_agent_review_payload(cli_parsed.get("reply") or stdout_text)
            if not review_obj:
                violations.append({"code": "review_parse_error", "message": parse_err})
                verif = self.db.record_verification_result(
                    run_id=run_id,
                    h1_deterministic=None,
                    h2_security=None,
                    h3_source_integrity=h3_ok,
                    score=None,
                    pillars={},
                    violations=violations,
                    summary=f"Review output parse failed: {parse_err}",
                    findings=[],
                    verification_status=VerificationStatus.FAILED.value,
                    work_item_status=WorkItemStatus.BLOCKED.value,
                )
                self.db.update_replay_outcome(run_id, parsed_output={"parse_error": parse_err})
                return {"ok": False, "verification": verif}

            # 4) Enforce Phase 1 Hard Gates: H1 = null, H3 deterministic, status cannot be 'passed' while H1 is null
            review_obj["gates"]["h1DeterministicPass"] = None
            review_obj["gates"]["h3SourceIntegrity"] = h3_ok
            h2_val = review_obj["gates"]["h2SecurityInvariants"]

            if not h3_ok:
                final_agent_status = "blocked"
                verif_status = VerificationStatus.FAILED.value
                wi_status = WorkItemStatus.BLOCKED.value
            else:
                raw_st = review_obj.get("raw_status", "needs_fix")
                # Hard Gate invariant (server.py:2159): agentReview.status cannot be 'passed' without H1=True
                if raw_st == "blocked" or h2_val is False:
                    final_agent_status = "blocked" if raw_st == "blocked" else "needs_fix"
                else:
                    final_agent_status = "needs_fix"
                verif_status = VerificationStatus.PASSED.value
                wi_status = WorkItemStatus.DONE.value

            review_payload = {
                "status": final_agent_status,
                "score": review_obj["score"],
                "gates": review_obj["gates"],
                "breakdown": review_obj["breakdown"],
                "benchmarkStatus": review_obj["benchmarkStatus"],
                "summary": review_obj["summary"] or "Phase 1 Read-Only Review completed (H1 not assessed).",
                "findings": review_obj["findings"],
            }

            verif = self.db.record_verification_result(
                run_id=run_id,
                h1_deterministic=None,
                h2_security=h2_val,
                h3_source_integrity=h3_ok,
                score=review_payload["score"],
                pillars=review_payload["breakdown"],
                violations=violations,
                summary=review_payload["summary"],
                findings=review_payload["findings"],
                verification_status=verif_status,
                work_item_status=wi_status,
            )
            self.db.update_replay_outcome(run_id, changed_files=[], parsed_output=review_payload)

            # 5) Project verified review record to project-os/verification/reviews/<feature_id>.review.json
            project_dir = Path(run["repo_root"])
            feature_id = run["feature_id"]
            if feature_id and h3_ok:
                spec_path = project_dir / "project-os" / "verification" / "features" / f"{feature_id}.json"
                if spec_path.is_file():
                    spec = json.loads(spec_path.read_text(encoding="utf-8"))
                    _save_review_projection(
                        project_dir,
                        spec,
                        run_id=run_id,
                        review_payload=review_payload,
                        source_hash=run["base_git_commit"][:12] if run.get("base_git_commit") else "",
                    )

            return {"ok": h3_ok, "verification": verif, "review": review_payload}
        finally:
            # Always clean up temporary read-only snapshot & scratch dir on WD_BLACK (strict containment check)
            try:
                snap_root_resolved = self.guard.config.review_snapshots_dir.resolve()
                snap_resolved = snap_dir.resolve(strict=False)
                snap_resolved.relative_to(snap_root_resolved)
                if snap_dir.is_dir() and snap_resolved != snap_root_resolved:
                    self.guard.assert_volume_identity(snap_dir, require_writable=True)
                    _cleanup_readonly_dir(snap_dir)
            except Exception:
                pass
            if scratch_dir.is_dir():
                _cleanup_readonly_dir(scratch_dir)
