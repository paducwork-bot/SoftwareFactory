"""Phase 2 Risk-Based Approval Gate, Immutable Diff-Hash & Fail-Safe Integration (v4.0.1).

Covers:
  - Per-project Risk Evaluation (`human_required` vs `auto_approve_low_risk`,
    `high_risk_paths`, `max_auto_merge_files`, `max_auto_merge_lines`, AC-16)
  - Immutable `diff_hash` Verification & Auto-Invalidation (`approvals.invalidated_at`, AC-22)
  - Fail-Safe Integration:
      * `approve_merge` / `auto_approve_merge`: refuses dirty live repo (409 -> suggest
        `export_branch`), merges cleanly, runs **Post-Merge H1 Verification** on live repo,
        auto-rolls back (`git reset --hard <pre_head>`) if post-merge H1 fails, and stamps
        `feature_deliveries.post_merge_verified_at` (KPI P0 #5 & AC-22)
      * `export_branch`: commits diff to local branch `sf/<feature>-<run>` even when live
        repo is dirty; sets `work_items.status='done'`, `integration_status='exported'`,
        and `feature_deliveries.status='exported'` (explicitly excluded from Merged KPI!)
      * `request_changes` / `reject` / `discard`: tracks `human_interventions_count` cleanly.
"""

from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable

from .contracts import (
    ApprovalStaleError,
    ApprovalStatus,
    DirtyRepoError,
    DiskHeadroomMode,
    IntegrationStatus,
    MergeConflictError,
    VerificationStatus,
    WorkItemStatus,
    utc_now_iso,
)
from .db import ControlPlaneDB
from .governance_store import GovernanceStore
from .path_policy import is_sensitive_path, match_glob_or_prefix
from .storage_guard import StorageGuard
from .verifier import run_h1_test_command
from .worktree_manager import (
    WorktreeManager,
    _is_benign_build_path,
    compute_worktree_diff_manifest,
    get_git_bin,
    parse_porcelain_z,
    resolve_git_root,
    run_git,
)

_REPO_LOCKS_GUARD = threading.Lock()
_REPO_MERGE_LOCKS: dict[str, threading.Lock] = {}


def _get_repo_merge_lock(git_root: Path) -> threading.Lock:
    key = str(git_root.resolve())
    with _REPO_LOCKS_GUARD:
        lock = _REPO_MERGE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _REPO_MERGE_LOCKS[key] = lock
        return lock


def evaluate_diff_risk(
    *,
    diff_manifest: dict[str, Any],
    policy: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate diff risk level and auto-merge eligibility against per-project policy."""
    high_risk_patterns = list(policy.get("high_risk_paths") or [])
    raw_max_files = policy.get("max_auto_merge_files")
    raw_max_lines = policy.get("max_auto_merge_lines")
    max_files = 5 if raw_max_files is None else int(raw_max_files)
    max_lines = 250 if raw_max_lines is None else int(raw_max_lines)

    changed_files = diff_manifest.get("changed_files") or []
    files_cnt = int(diff_manifest.get("files_changed_count", len(changed_files)))
    lines_cnt = int(diff_manifest.get("lines_changed_count", 0))

    high_risk_hits: list[str] = []
    for item in changed_files:
        p = str(item.get("path") or "")
        orig = str(item.get("orig_path") or "")
        for cand in (p, orig):
            if cand and any(match_glob_or_prefix(cand, pat) for pat in high_risk_patterns):
                if cand not in high_risk_hits:
                    high_risk_hits.append(cand)

    reasons: list[str] = []
    if high_risk_hits:
        reasons.append(f"Touches high-risk path(s): {', '.join(high_risk_hits[:5])}")
    if files_cnt > max_files:
        reasons.append(f"Files changed ({files_cnt}) exceeds max_auto_merge_files ({max_files})")
    if lines_cnt > max_lines:
        reasons.append(f"Lines changed ({lines_cnt}) exceeds max_auto_merge_lines ({max_lines})")
    if files_cnt == 0:
        reasons.append("Empty diff (0 files changed)")

    if high_risk_hits:
        risk_level = "high"
    elif files_cnt > max_files or lines_cnt > max_lines:
        risk_level = "medium"
    else:
        risk_level = "low"

    auto_eligible = (
        policy.get("approval_mode") == "auto_approve_low_risk"
        and int(policy.get("autonomy_integrate") or 0) == 1
        and risk_level == "low"
        and files_cnt > 0
    )
    return {
        "risk_level": risk_level,
        "auto_merge_eligible": auto_eligible,
        "high_risk_hits": high_risk_hits,
        "files_changed_count": files_cnt,
        "lines_changed_count": lines_cnt,
        "reasons": reasons,
    }


def _ensure_worktree_committed(worktree_path: Path, message: str) -> str:
    """Stage and commit verified edits in the isolated worktree (excluding benign build dirs)."""
    git = get_git_bin()
    st = subprocess.run(
        [git, "-C", str(worktree_path), "status", "--porcelain=v1", "-z", "-uall"],
        capture_output=True,
        timeout=20,
    )
    if st.returncode != 0:
        raise RuntimeError(f"git status failed in worktree: {st.stderr.decode('utf-8', 'replace').strip()}")
    entries = parse_porcelain_z(st.stdout)
    stage_paths: list[str] = []
    for entry in entries:
        xy = entry.get("xy") or ""
        p = entry.get("path") or ""
        orig = entry.get("orig_path") or ""
        if xy == "??" and not orig and not is_sensitive_path(p) and _is_benign_build_path(p):
            continue
        if p:
            stage_paths.append(p)
        if orig:
            stage_paths.append(orig)
    if stage_paths:
        # Stage only explicit non-benign paths so dist/build/coverage never sneak past diff_hash/H3!
        add_res = run_git(worktree_path, ["add", "--", *sorted(set(stage_paths))])
        if add_res.returncode != 0:
            raise RuntimeError(f"git add failed in worktree: {add_res.stderr.strip()}")
        commit_res = run_git(
            worktree_path,
            [
                "-c", "user.name=SoftwareFactory Control Plane",
                "-c", "user.email=control-plane@softwarefactory.local",
                "commit", "-m", message,
            ],
        )
        if commit_res.returncode != 0:
            raise RuntimeError(f"git commit failed in worktree: {commit_res.stderr.strip()}")
    head_res = run_git(worktree_path, ["rev-parse", "HEAD"])
    if head_res.returncode != 0:
        raise RuntimeError(f"git rev-parse HEAD failed: {head_res.stderr.strip()}")
    return head_res.stdout.strip()


class ApprovalService:
    """Enforces Risk-Based Approval Policy, Immutable `diff_hash`, and Fail-Safe Integration."""

    def __init__(
        self,
        db: ControlPlaneDB,
        storage_guard: StorageGuard,
        gov_store: GovernanceStore,
        worktree_mgr: WorktreeManager,
        *,
        sandbox_gate_check: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.db = db
        self.guard = storage_guard
        self.gov = gov_store
        self.wt = worktree_mgr
        self._sandbox_gate_check = sandbox_gate_check
        self._run_locks_guard = threading.Lock()
        self._run_locks: dict[str, threading.Lock] = {}

    def _get_run_lock(self, run_id: str) -> threading.Lock:
        with self._run_locks_guard:
            lock = self._run_locks.get(run_id)
            if lock is None:
                lock = threading.Lock()
                self._run_locks[run_id] = lock
            return lock

    def set_sandbox_gate_check(self, checker: Callable[[dict[str, Any]], None]) -> None:
        self._sandbox_gate_check = checker

    def get_run_diff(self, run_id: str) -> dict[str, Any]:
        """Compute live diff manifest + risk evaluation + staleness check for a run's worktree."""
        detail = self.db.get_run_detail(run_id)
        if not detail:
            raise ValueError(f"Run not found: {run_id}")
        run = detail["run"]
        wt_path = run.get("worktree_path")
        if not wt_path or not Path(wt_path).is_dir():
            raise FileNotFoundError(f"Worktree no longer exists for run {run_id}")

        manifest = compute_worktree_diff_manifest(wt_path, base_commit=run.get("base_git_commit") or "")
        policy = self.gov.get_or_create_project_policy(run["project_id"])
        risk = evaluate_diff_risk(diff_manifest=manifest, policy=policy)
        verifs = detail.get("verifications") or []
        verified_hash = verifs[0]["diff_hash"] if verifs else None
        stale = bool(verified_hash and manifest["diff_hash"] != verified_hash)
        return {
            "run_id": run_id,
            "worktree_path": wt_path,
            "worktree_branch": run.get("worktree_branch"),
            "verified_diff_hash": verified_hash,
            "live_diff_hash": manifest["diff_hash"],
            "diff_stale": stale,
            "risk": risk,
            "manifest": manifest,
        }

    def route_after_verification(
        self,
        run_id: str,
        verif_row: dict[str, Any],
        diff_manifest: dict[str, Any],
    ) -> dict[str, Any]:
        """Route a verified run: auto-approve low-risk if policy allows, else awaiting_approval."""
        detail = self.db.get_run_detail(run_id)
        if not detail:
            raise ValueError(f"Run not found: {run_id}")
        run = detail["run"]
        wi = detail["work_item"]
        policy = self.gov.get_or_create_project_policy(run["project_id"])
        risk = evaluate_diff_risk(diff_manifest=diff_manifest, policy=policy)

        # Update work_item risk_level with evaluated diff risk
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            conn.execute(
                "UPDATE work_items SET risk_level = ?, updated_at = ? WHERE id = ?",
                (risk["risk_level"], utc_now_iso(), wi["id"]),
            )

        can_auto = risk["auto_merge_eligible"]
        # If unattended proactive run, auto-integrate also requires verified sandbox gate
        if can_auto and wi.get("origin_surface") in ("event", "schedule"):
            if self._sandbox_gate_check is None:
                can_auto = False
            else:
                try:
                    self._sandbox_gate_check(policy)
                except Exception:
                    can_auto = False

        if can_auto:
            try:
                res = self.decide_approval(
                    run_id=run_id,
                    action="auto_approve_merge",
                    actor="policy_engine",
                    expected_diff_hash=verif_row["diff_hash"],
                    reason="Auto-approved by project low-risk policy",
                    post_merge_test_command=verif_row.get("test_command") or None,
                )
                return {"ok": True, "routed": "auto_approved_merged", **res}
            except (DirtyRepoError, MergeConflictError) as exc:
                # Live repo dirty or merge conflict -> gracefully fall back to awaiting_approval
                self.db.append_run_event(
                    run_id,
                    "warning",
                    {"code": "auto_merge_deferred", "message": str(exc)},
                )

        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            now = utc_now_iso()
            conn.execute(
                "UPDATE runs SET approval_status = ?, updated_at = ? WHERE id = ?",
                (ApprovalStatus.PENDING.value, now, run_id),
            )
            conn.execute(
                "UPDATE work_items SET status = ?, updated_at = ? WHERE id = ?",
                (WorkItemStatus.AWAITING_APPROVAL.value, now, wi["id"]),
            )
        return {
            "ok": True,
            "routed": "awaiting_approval",
            "risk": risk,
            "verification": verif_row,
            "diff_hash": diff_manifest["diff_hash"],
        }

    def decide_approval(
        self,
        *,
        run_id: str,
        action: str,
        actor: str = "human",
        expected_diff_hash: str | None = None,
        reason: str = "",
        post_merge_test_command: list[str] | str | None = None,
    ) -> dict[str, Any]:
        """Execute an immutable approval decision (`approve_merge`, `auto_approve_merge`,
        `export_branch`, `request_changes`, `reject`, `discard`)."""
        valid_actions = (
            "auto_approve_merge",
            "approve_merge",
            "export_branch",
            "request_changes",
            "reject",
            "discard",
        )
        if action not in valid_actions:
            raise ValueError(f"Unsupported approval action: {action!r}")

        with self._get_run_lock(run_id):
            return self._decide_approval_locked(
                run_id=run_id,
                action=action,
                actor=actor,
                expected_diff_hash=expected_diff_hash,
                reason=reason,
                post_merge_test_command=post_merge_test_command,
            )

    def _decide_approval_locked(
        self,
        *,
        run_id: str,
        action: str,
        actor: str,
        expected_diff_hash: str | None,
        reason: str,
        post_merge_test_command: list[str] | str | None,
    ) -> dict[str, Any]:
        detail = self.db.get_run_detail(run_id)
        if not detail:
            raise ValueError(f"Run not found: {run_id}")
        run = detail["run"]
        wi = detail["work_item"]
        verifs = detail.get("verifications") or []
        if not verifs:
            raise ValueError(f"Run {run_id} has no verification_result to approve")
        verif = verifs[0]

        if action in ("approve_merge", "auto_approve_merge", "export_branch"):
            if run["verification_status"] != VerificationStatus.PASSED.value:
                raise ValueError(
                    f"Cannot execute {action} on run {run_id}: verification_status={run['verification_status']}"
                )

        # Terminal-state idempotency guard: prevent double-deciding an already-finalized approval
        terminal_approvals = (
            ApprovalStatus.APPROVED.value,
            ApprovalStatus.AUTO_APPROVED.value,
            ApprovalStatus.REJECTED.value,
            ApprovalStatus.DISCARDED.value,
        )
        if run.get("approval_status") in terminal_approvals:
            raise ValueError(
                f"Run {run_id} already has terminal approval_status={run['approval_status']!r}"
            )

        wt_path_str = run.get("worktree_path") or ""
        wt_path = Path(wt_path_str) if wt_path_str else None
        branch_name = run.get("worktree_branch") or ""
        project_dir = Path(run["repo_root"])
        policy = self.gov.get_or_create_project_policy(run["project_id"])
        delivery_id = wi.get("delivery_id")
        verified_hash = str(verif.get("diff_hash") or "")

        def _count_human_intervention() -> None:
            if actor != "policy_engine" and action in ("request_changes", "reject", "discard", "approve_merge", "export_branch"):
                self.gov.increment_human_interventions(wi["id"], delta=1)

        def _verify_live_diff_or_invalidate() -> tuple[dict[str, Any], dict[str, Any]]:
            if not wt_path or not wt_path.is_dir():
                raise ApprovalStaleError(f"Worktree missing for run {run_id}; cannot integrate.")
            manifest = compute_worktree_diff_manifest(wt_path, base_commit=run.get("base_git_commit") or "")
            risk_eval = evaluate_diff_risk(diff_manifest=manifest, policy=policy)
            live_hash = manifest["diff_hash"]
            mismatch_reason = ""
            if verified_hash and live_hash != verified_hash:
                mismatch_reason = f"Worktree diff_hash drifted after verification ({verified_hash[:12]} != {live_hash[:12]})"
            elif expected_diff_hash and live_hash != expected_diff_hash:
                mismatch_reason = f"Client diff_hash stale ({expected_diff_hash[:12]} != {live_hash[:12]})"
            if mismatch_reason:
                self.gov.invalidate_run_approvals(run_id, reason=mismatch_reason)
                invalid_rec = self.gov.record_approval(
                    run_id=run_id,
                    work_item_id=wi["id"],
                    verification_result_id=verif["id"],
                    action=action,
                    actor=actor,
                    diff_hash=verified_hash or live_hash,
                    base_commit=manifest["base_commit"],
                    head_commit=manifest["head_commit"],
                    risk_evaluation=risk_eval,
                    reason=reason,
                    invalidated_at=utc_now_iso(),
                    invalidation_reason=mismatch_reason,
                )
                with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                    conn.execute(
                        "UPDATE runs SET approval_status = 'rejected', verification_status = 'failed', updated_at = ? WHERE id = ?",
                        (utc_now_iso(), run_id),
                    )
                    conn.execute(
                        "UPDATE work_items SET status = 'blocked', updated_at = ? WHERE id = ?",
                        (utc_now_iso(), wi["id"]),
                    )
                raise ApprovalStaleError(f"{mismatch_reason} [approval_id={invalid_rec['id']}]")
            return manifest, risk_eval

        # ── Action 1: request_changes / reject / discard ───────────────────────
        if action in ("request_changes", "reject", "discard"):
            live_manifest: dict[str, Any] | None = None
            if wt_path and wt_path.is_dir():
                live_manifest = compute_worktree_diff_manifest(wt_path, base_commit=run.get("base_git_commit") or "")
            risk = evaluate_diff_risk(
                diff_manifest=live_manifest or {"changed_files": [], "files_changed_count": 0, "lines_changed_count": 0},
                policy=policy,
            )
            _count_human_intervention()
            appr_status = (
                ApprovalStatus.CHANGES_REQUESTED.value
                if action == "request_changes"
                else ApprovalStatus.REJECTED.value
                if action == "reject"
                else ApprovalStatus.DISCARDED.value
            )
            wi_status = WorkItemStatus.TODO.value if action == "request_changes" else WorkItemStatus.CANCELLED.value

            rec = self.gov.record_approval(
                run_id=run_id,
                work_item_id=wi["id"],
                verification_result_id=verif["id"],
                action=action,
                actor=actor,
                diff_hash=verified_hash or (live_manifest["diff_hash"] if live_manifest else ""),
                base_commit=(live_manifest["base_commit"] if live_manifest else run.get("base_git_commit", "")),
                head_commit=(live_manifest["head_commit"] if live_manifest else run.get("base_git_commit", "")),
                risk_evaluation=risk,
                reason=reason,
            )
            with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                now = utc_now_iso()
                conn.execute(
                    "UPDATE runs SET approval_status = ?, updated_at = ? WHERE id = ?",
                    (appr_status, now, run_id),
                )
                conn.execute(
                    "UPDATE work_items SET status = ?, updated_at = ? WHERE id = ?",
                    (wi_status, now, wi["id"]),
                )
            if action in ("reject", "discard"):
                if delivery_id:
                    self.gov.mark_delivery_abandoned(delivery_id)
                if wt_path and wt_path.exists():
                    self.wt.remove_worktree(
                        project_dir=project_dir,
                        worktree_path=wt_path,
                        branch_name=branch_name,
                        delete_branch=True,
                    )
            return {"approval": rec, "status": appr_status, "work_item_status": wi_status}

        # ── Action 2: export_branch (Safe even when live repo is dirty!) ───────
        if action == "export_branch":
            live_manifest, risk = _verify_live_diff_or_invalidate()
            assert wt_path is not None
            _count_human_intervention()
            # Re-verify diff_hash immediately before committing worktree
            live_manifest, risk = _verify_live_diff_or_invalidate()
            commit_msg = f"sf({run.get('feature_id') or 'work'}): {wi['title']} [{run_id}]"
            head_commit = _ensure_worktree_committed(wt_path, commit_msg)

            rec = self.gov.record_approval(
                run_id=run_id,
                work_item_id=wi["id"],
                verification_result_id=verif["id"],
                action="export_branch",
                actor=actor,
                diff_hash=live_manifest["diff_hash"],
                base_commit=live_manifest["base_commit"],
                head_commit=head_commit,
                risk_evaluation=risk,
                reason=reason,
                target_branch=branch_name,
                resulting_commit=head_commit,
            )
            now = utc_now_iso()
            with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                conn.execute(
                    "UPDATE runs SET approval_status = ?, updated_at = ? WHERE id = ?",
                    (ApprovalStatus.APPROVED.value, now, run_id),
                )
                conn.execute(
                    """
                    UPDATE work_items
                       SET status = ?, integration_status = ?, completed_at = ?, updated_at = ?
                     WHERE id = ?
                    """,
                    (WorkItemStatus.DONE.value, IntegrationStatus.EXPORTED.value, now, now, wi["id"]),
                )
            if delivery_id:
                self.gov.mark_delivery_exported(delivery_id)

            # Remove temp worktree directory while PRESERVING local branch `sf/...`
            self.wt.remove_worktree(
                project_dir=project_dir,
                worktree_path=wt_path,
                branch_name=branch_name,
                delete_branch=False,
            )
            return {
                "approval": rec,
                "integration_status": IntegrationStatus.EXPORTED.value,
                "exported_branch": branch_name,
                "resulting_commit": head_commit,
            }

        # ── Action 3: approve_merge / auto_approve_merge (Fail-Safe + Repo Mutex + Post-Merge H1) ─
        git_root = resolve_git_root(project_dir)

        with _get_repo_merge_lock(git_root):
            # Re-check approval_status inside repo lock to eliminate TOCTOU races
            fresh_run = self.db.get_run(run_id)
            if not fresh_run or fresh_run.get("approval_status") in terminal_approvals:
                raise ValueError(
                    f"Run {run_id} already has terminal approval_status={(fresh_run or {}).get('approval_status')!r}"
                )

            # Verify diff_hash INSIDE repo lock BEFORE touching repo or committing!
            live_manifest, risk = _verify_live_diff_or_invalidate()
            assert wt_path is not None

            # Check live repo is clean and on a branch (not detached HEAD)
            live_st = run_git(git_root, ["status", "--porcelain"])
            if live_st.returncode != 0:
                raise RuntimeError(f"git status failed on live repo: {live_st.stderr.strip()}")
            if live_st.stdout.strip():
                raise DirtyRepoError(
                    f"Live repository {git_root} has uncommitted changes; refusing merge. Use 'export_branch' instead."
                )

            branch_res = run_git(git_root, ["symbolic-ref", "--short", "HEAD"])
            if branch_res.returncode != 0 or not branch_res.stdout.strip():
                raise DirtyRepoError(
                    f"Live repository {git_root} is in detached HEAD state; refusing merge. Use 'export_branch' instead."
                )
            target_branch = branch_res.stdout.strip()

            pre_merge_head_res = run_git(git_root, ["rev-parse", "HEAD"])
            pre_merge_head = pre_merge_head_res.stdout.strip()

            # Re-verify diff_hash right before committing worktree changes!
            live_manifest, risk = _verify_live_diff_or_invalidate()

            # Commit worktree changes onto temp branch
            commit_msg = f"sf({run.get('feature_id') or 'work'}): {wi['title']} [{run_id}]"
            wt_head = _ensure_worktree_committed(wt_path, commit_msg)

            # Merge worktree branch into live repo
            merge_res = run_git(
                git_root,
                [
                    "-c", "user.name=SoftwareFactory Control Plane",
                    "-c", "user.email=control-plane@softwarefactory.local",
                    "merge", "--no-ff", branch_name, "-m", f"Merge {branch_name}: {wi['title']}",
                ],
                timeout=30.0,
            )
            if merge_res.returncode != 0:
                run_git(git_root, ["merge", "--abort"])
                with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                    conn.execute(
                        "UPDATE work_items SET integration_status = ?, status = ?, updated_at = ? WHERE id = ?",
                        (IntegrationStatus.FAILED.value, WorkItemStatus.BLOCKED.value, utc_now_iso(), wi["id"]),
                    )
                raise MergeConflictError(f"Merge conflict merging {branch_name} into {target_branch}: {merge_res.stderr.strip()[:240]}")

            merged_commit = run_git(git_root, ["rev-parse", "HEAD"]).stdout.strip()

            # Preconditions succeeded -> count human intervention now (never on rejected 409 calls!)
            _count_human_intervention()

            # ── Post-Merge Verification (H1 on Live Repo — P0 #5 & AC-22) ──────────
            # Never allow empty string override to bypass stored test_command!
            pm_cmd = post_merge_test_command if (post_merge_test_command is not None and str(post_merge_test_command).strip()) else (verif.get("test_command") or "")
            if pm_cmd:
                pm_h1 = run_h1_test_command(
                    cwd=git_root,
                    test_command=pm_cmd,
                    volume_root=self.guard.config.volume_root,
                )
            else:
                pm_h1 = {
                    "passed": False,
                    "exit_code": None,
                    "command_str": "",
                    "output_tail": "No post-merge test command configured — refusing to stamp post_merge_verified=True",
                }

            pm_verif_row = self.db.record_verification_result(
                run_id=run_id,
                h1_deterministic=bool(pm_h1["passed"]),
                h2_security=True,
                h3_source_integrity=True,
                score=100.0 if pm_h1["passed"] else 0.0,
                pillars={},
                violations=[] if pm_h1["passed"] else [{"code": "post_merge_h1_failed", "message": pm_h1["output_tail"][:300]}],
                summary=f"Post-Merge Verification on {target_branch} ({merged_commit[:10]}): {'PASS' if pm_h1['passed'] else 'FAIL'}",
                findings=[],
                verification_status=VerificationStatus.PASSED.value if pm_h1["passed"] else VerificationStatus.FAILED.value,
                work_item_status=None,
                diff_hash=live_manifest["diff_hash"],
                test_command=pm_h1["command_str"],
                test_exit_code=pm_h1["exit_code"],
            )

            if not pm_h1["passed"]:
                # Safe automatic rollback of live repo to pre_merge_head!
                reset_res = run_git(git_root, ["reset", "--hard", pre_merge_head])
                rolled_back = reset_res.returncode == 0
                if not rolled_back:
                    self.db.append_run_event(
                        run_id,
                        "error",
                        {
                            "code": "post_merge_rollback_failed",
                            "pre_merge_head": pre_merge_head,
                            "stderr": (reset_res.stderr or "")[:300],
                        },
                    )
                with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                    conn.execute(
                        "UPDATE work_items SET integration_status = ?, status = ?, updated_at = ? WHERE id = ?",
                        (IntegrationStatus.FAILED.value, WorkItemStatus.BLOCKED.value, utc_now_iso(), wi["id"]),
                    )
                result_rb: dict[str, Any] = {
                    "ok": False,
                    "rolled_back": rolled_back,
                    "post_merge_verified": False,
                    "post_merge_verification": pm_verif_row,
                }
                if not rolled_back:
                    result_rb["rollback_error"] = (reset_res.stderr or "").strip()[:300]
                return result_rb

            # Post-merge verified PASS! Record approval, update delivery KPI timestamp, clean worktree!
            appr_status = (
                ApprovalStatus.AUTO_APPROVED.value
                if action == "auto_approve_merge"
                else ApprovalStatus.APPROVED.value
            )
            rec = self.gov.record_approval(
                run_id=run_id,
                work_item_id=wi["id"],
                verification_result_id=verif["id"],
                action=action,
                actor=actor,
                diff_hash=live_manifest["diff_hash"],
                base_commit=live_manifest["base_commit"],
                head_commit=wt_head,
                risk_evaluation=risk,
                reason=reason,
                target_branch=target_branch,
                resulting_commit=merged_commit,
            )
            now = utc_now_iso()
            with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                conn.execute(
                    "UPDATE runs SET approval_status = ?, updated_at = ? WHERE id = ?",
                    (appr_status, now, run_id),
                )
                conn.execute(
                    """
                    UPDATE work_items
                       SET status = ?, integration_status = ?, completed_at = ?, updated_at = ?
                     WHERE id = ?
                    """,
                    (WorkItemStatus.DONE.value, IntegrationStatus.MERGED.value, now, now, wi["id"]),
                )
                # Mark linked finding as resolved if any
                if wi.get("finding_id"):
                    conn.execute(
                        "UPDATE findings SET status = 'resolved', resolved_at = ?, last_seen_at = ? WHERE id = ?",
                        (now, now, wi["finding_id"]),
                    )

            delivery = None
            if delivery_id:
                delivery = self.gov.mark_delivery_merged(
                    delivery_id,
                    post_merge_verified=True,
                    post_merge_verification_result_id=pm_verif_row["id"],
                    merged_at=now,
                    post_merge_verified_at=pm_verif_row["created_at"],
                )

            # Clean up temporary worktree & temp branch after clean merge
            if (policy.get("retention_policy") or {}).get("auto_cleanup_worktree", True):
                self.wt.remove_worktree(
                    project_dir=project_dir,
                    worktree_path=wt_path,
                    branch_name=branch_name,
                    delete_branch=True,
                )

            return {
                "ok": True,
                "approval": rec,
                "integration_status": IntegrationStatus.MERGED.value,
                "target_branch": target_branch,
                "resulting_commit": merged_commit,
                "post_merge_verified": True,
                "post_merge_verification": pm_verif_row,
                "delivery": delivery,
            }
