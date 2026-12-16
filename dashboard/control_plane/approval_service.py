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

import contextlib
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
            git_root = resolve_git_root(Path(run["repo_root"]))
            cur_branch_res = run_git(git_root, ["symbolic-ref", "--short", "HEAD"])
            initial_target_branch = (
                cur_branch_res.stdout.strip()
                if cur_branch_res.returncode == 0 and cur_branch_res.stdout.strip()
                else ""
            )
            if not initial_target_branch:
                origin_head = run_git(git_root, ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"])
                if origin_head.returncode == 0 and origin_head.stdout.strip():
                    ref = origin_head.stdout.strip()
                    initial_target_branch = ref.split("/", 1)[1] if "/" in ref else ref
            if not initial_target_branch:
                for candidate_br in ("main", "master"):
                    chk = run_git(git_root, ["show-ref", "--verify", "--quiet", f"refs/heads/{candidate_br}"])
                    if chk.returncode == 0:
                        initial_target_branch = candidate_br
                        break
            try:
                res = self.decide_approval(
                    run_id=run_id,
                    action="auto_approve_merge",
                    actor="policy_engine",
                    expected_diff_hash=verif_row["diff_hash"],
                    reason="Auto-approved by project low-risk policy",
                    post_merge_test_command=verif_row.get("test_command") or None,
                    expected_target_branch=initial_target_branch or None,
                )
                return {"ok": True, "routed": "auto_approved_merged", **res}
            except DirtyRepoError as exc:
                # P1.1 / P1.2: Repo dirty or detached HEAD is NOT a merge conflict or agent failure.
                # Transition to non-terminal `deferred_clean_merge`; preserve worktree & skip export_branch/Telegram.
                msg_low = str(exc).lower()
                defer_reason = "detached_head" if "detached" in msg_low else "dirty_repo"
                now = utc_now_iso()
                ttl_sec = max(600, int((policy.get("retention_policy") or {}).get("deferred_merge_ttl_seconds") or 86400))
                base_commit = str(diff_manifest.get("base_commit") or run.get("base_git_commit") or "")
                wt_path_str = str(run.get("worktree_path") or "")
                with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                    conn.execute(
                        "UPDATE runs SET approval_status = ?, updated_at = ? WHERE id = ?",
                        (ApprovalStatus.PENDING.value, now, run_id),
                    )
                    conn.execute(
                        """
                        UPDATE work_items
                           SET status = ?,
                               deferred_at = COALESCE(deferred_at, ?),
                               deferred_reason = ?,
                               deferred_target_branch = ?,
                               deferred_base_commit = ?,
                               deferred_diff_hash = ?,
                               deferred_worktree_path = ?,
                               deferred_ttl_seconds = ?,
                               updated_at = ?
                         WHERE id = ?
                        """,
                        (
                            WorkItemStatus.DEFERRED_CLEAN_MERGE.value,
                            now,
                            defer_reason,
                            initial_target_branch,
                            base_commit,
                            str(verif_row["diff_hash"] or ""),
                            wt_path_str,
                            ttl_sec,
                            now,
                            wi["id"],
                        ),
                    )
                self.db.append_run_event(
                    run_id,
                    "warning",
                    {
                        "code": "auto_merge_deferred",
                        "reason": defer_reason,
                        "target_branch": initial_target_branch,
                        "message": str(exc),
                    },
                )
                return {
                    "ok": True,
                    "routed": WorkItemStatus.DEFERRED_CLEAN_MERGE.value,
                    "reason": defer_reason,
                    "risk": risk,
                    "verification": verif_row,
                    "diff_hash": diff_manifest["diff_hash"],
                    "target_branch": initial_target_branch,
                    "worktree_path": wt_path_str,
                }
            except MergeConflictError as exc:
                # Real merge conflict -> keep existing conflict / approval flow (distinct from DirtyRepoError)
                self.db.append_run_event(
                    run_id,
                    "warning",
                    {"code": "auto_merge_conflict", "reason": "merge_conflict", "message": str(exc)},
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
        expected_target_branch: str | None = None,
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
                expected_target_branch=expected_target_branch,
                holds_repo_lock=False,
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
        expected_target_branch: str | None = None,
        holds_repo_lock: bool = False,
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
            # P1.4: verify exported branch ref is retrievable before finalizing or removing worktree
            verify_ref = run_git(resolve_git_root(project_dir), ["rev-parse", "--verify", f"refs/heads/{branch_name}"])
            if verify_ref.returncode != 0 or verify_ref.stdout.strip() != head_commit:
                raise RuntimeError(
                    f"Exported branch verification failed for refs/heads/{branch_name}: {verify_ref.stderr.strip()[:200]}"
                )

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

        repo_lock_ctx = contextlib.nullcontext() if holds_repo_lock else _get_repo_merge_lock(git_root)
        with repo_lock_ctx:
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
            if expected_target_branch and target_branch != expected_target_branch:
                raise DirtyRepoError(
                    f"Live repository {git_root} is checked out on {target_branch!r}, expected {expected_target_branch!r}; refusing merge."
                )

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

    # ── P1.3 / P1.4: Safe Deferred Clean Merge Retry & Controlled Export ──────

    def _get_work_item(self, work_item_id: str) -> dict[str, Any] | None:
        with self.db.connection() as conn:
            row = conn.execute("SELECT * FROM work_items WHERE id = ?", (work_item_id,)).fetchone()
            return dict(row) if row else None

    def _get_latest_run_for_work_item(self, work_item_id: str) -> dict[str, Any] | None:
        with self.db.connection() as conn:
            row = conn.execute(
                """
                SELECT r.*
                  FROM runs r
                 WHERE r.work_item_id = ?
                 ORDER BY r.created_at DESC, r.rowid DESC
                 LIMIT 1
                """,
                (work_item_id,),
            ).fetchone()
            return dict(row) if row else None

    def retry_deferred_merge(
        self,
        work_item_id: str,
        *,
        reverify_fn: Callable[[Path, str], Any] | None = None,
    ) -> dict[str, Any]:
        """Safely retry a `deferred_clean_merge` work item following the 14-step locked protocol."""
        wi = self._get_work_item(work_item_id)
        if not wi:
            return {"ok": False, "reason": "work_item_not_found", "work_item_id": work_item_id}
        if wi.get("status") != WorkItemStatus.DEFERRED_CLEAN_MERGE.value:
            return {
                "ok": True,
                "skipped": True,
                "reason": "status_changed",
                "status": wi.get("status"),
                "work_item_id": work_item_id,
            }

        run_id = str(wi.get("active_run_id") or "")
        run = self.db.get_run(run_id) if run_id else self._get_latest_run_for_work_item(work_item_id)
        if not run:
            return {"ok": False, "reason": "run_not_found", "work_item_id": work_item_id}
        run_id = str(run["id"])
        git_root = resolve_git_root(Path(run["repo_root"]))

        # Always acquire run lock BEFORE repo merge lock (matches `decide_approval` order; zero deadlock).
        with self._get_run_lock(run_id), _get_repo_merge_lock(git_root):
            wi = self._get_work_item(work_item_id)
            if not wi or wi.get("status") != WorkItemStatus.DEFERRED_CLEAN_MERGE.value:
                return {
                    "ok": True,
                    "skipped": True,
                    "reason": "status_changed",
                    "status": (wi or {}).get("status"),
                    "work_item_id": work_item_id,
                }

            detail = self.db.get_run_detail(run_id)
            if not detail or not (detail.get("verifications") or []):
                return {"ok": False, "reason": "missing_verification", "work_item_id": work_item_id}
            run = detail["run"]
            verif = detail["verifications"][0]
            saved_wt = str(wi.get("deferred_worktree_path") or run.get("worktree_path") or "")
            saved_hash = str(wi.get("deferred_diff_hash") or verif.get("diff_hash") or "")
            saved_base = str(wi.get("deferred_base_commit") or run.get("base_git_commit") or "")
            saved_target = str(wi.get("deferred_target_branch") or "").strip()

            def _bump_retry(reason: str) -> dict[str, Any]:
                now = utc_now_iso()
                with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                    conn.execute(
                        """
                        UPDATE work_items
                           SET deferred_retry_count = deferred_retry_count + 1,
                               deferred_reason = ?,
                               updated_at = ?
                         WHERE id = ? AND status = ?
                        """,
                        (reason, now, work_item_id, WorkItemStatus.DEFERRED_CLEAN_MERGE.value),
                    )
                return {
                    "ok": True,
                    "merged": False,
                    "status": WorkItemStatus.DEFERRED_CLEAN_MERGE.value,
                    "reason": reason,
                    "work_item_id": work_item_id,
                }

            # Step 5: verify worktree still exists
            wt_path = Path(saved_wt) if saved_wt else None
            if not wt_path or not wt_path.is_dir():
                now = utc_now_iso()
                with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                    conn.execute(
                        "UPDATE work_items SET status = ?, integration_status = ?, updated_at = ? WHERE id = ?",
                        (WorkItemStatus.BLOCKED.value, IntegrationStatus.FAILED.value, now, work_item_id),
                    )
                return {"ok": False, "merged": False, "status": "blocked", "reason": "worktree_missing", "work_item_id": work_item_id}

            # Step 6: verify immutable diff_hash
            manifest = compute_worktree_diff_manifest(wt_path, base_commit=run.get("base_git_commit") or "")
            if saved_hash and manifest["diff_hash"] != saved_hash:
                self.gov.invalidate_run_approvals(run_id, reason="Deferred worktree diff_hash drifted")
                now = utc_now_iso()
                with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                    conn.execute(
                        "UPDATE work_items SET status = ?, updated_at = ? WHERE id = ?",
                        (WorkItemStatus.BLOCKED.value, now, work_item_id),
                    )
                return {"ok": False, "merged": False, "status": "blocked", "reason": "diff_hash_drifted", "work_item_id": work_item_id}

            # Step 7 & 8: verify not detached HEAD and on expected target branch
            branch_res = run_git(git_root, ["symbolic-ref", "--short", "HEAD"])
            if branch_res.returncode != 0 or not branch_res.stdout.strip():
                return _bump_retry("detached_head")
            current_branch = branch_res.stdout.strip()
            if not saved_target and str(wi.get("deferred_reason") or "").strip() == "detached_head":
                now = utc_now_iso()
                with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                    conn.execute(
                        "UPDATE work_items SET status = ?, updated_at = ? WHERE id = ?",
                        (WorkItemStatus.AWAITING_APPROVAL.value, now, work_item_id),
                    )
                    conn.execute(
                        "UPDATE runs SET approval_status = ?, updated_at = ? WHERE id = ?",
                        (ApprovalStatus.PENDING.value, now, run_id),
                    )
                return {
                    "ok": True,
                    "merged": False,
                    "status": WorkItemStatus.AWAITING_APPROVAL.value,
                    "reason": "unknown_target_branch",
                    "work_item_id": work_item_id,
                }
            if saved_target and current_branch != saved_target:
                return {
                    **_bump_retry("branch_mismatch"),
                    "current_branch": current_branch,
                    "expected_branch": saved_target,
                }

            # Verify live repo is clean (never stash/reset user edits!)
            live_st = run_git(git_root, ["status", "--porcelain"])
            if live_st.returncode != 0:
                return _bump_retry("git_status_failed")
            if live_st.stdout.strip():
                return _bump_retry("dirty_repo")

            # Step 9 & 10: compare HEAD vs base_commit; re-run H1 if HEAD advanced
            head_res = run_git(git_root, ["rev-parse", "HEAD"])
            live_head = head_res.stdout.strip() if head_res.returncode == 0 else ""
            reverified = False
            test_cmd = str(verif.get("test_command") or "").strip()
            if saved_base and live_head and live_head != saved_base:
                if reverify_fn is not None:
                    raw_rv = reverify_fn(wt_path, test_cmd)
                    rv_passed = bool(raw_rv.get("passed")) if isinstance(raw_rv, dict) else bool(raw_rv)
                    rv_tail = str(raw_rv.get("output_tail") or "") if isinstance(raw_rv, dict) else ""
                    rv_rc = raw_rv.get("exit_code") if isinstance(raw_rv, dict) else (0 if rv_passed else 1)
                elif test_cmd:
                    rv = run_h1_test_command(
                        cwd=wt_path,
                        test_command=test_cmd,
                        volume_root=self.guard.config.volume_root,
                    )
                    rv_passed = bool(rv.get("passed"))
                    rv_tail = str(rv.get("output_tail") or "")
                    rv_rc = rv.get("exit_code")
                else:
                    return _bump_retry("missing_reverify_command")
                reverified = True
                if not rv_passed:
                    self.db.record_verification_result(
                        run_id=run_id,
                        h1_deterministic=False,
                        h2_security=True,
                        h3_source_integrity=True,
                        score=0.0,
                        pillars={},
                        violations=[{"code": "deferred_reverify_h1_failed", "message": rv_tail[:300]}],
                        summary=f"Deferred merge pre-retry H1 FAILED after base HEAD changed to {live_head[:10]}",
                        findings=[],
                        verification_status=VerificationStatus.FAILED.value,
                        work_item_status=None,
                        diff_hash=manifest["diff_hash"],
                        test_command=test_cmd,
                        test_exit_code=rv_rc,
                    )
                    now = utc_now_iso()
                    with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                        conn.execute(
                            "UPDATE work_items SET status = ?, integration_status = ?, updated_at = ? WHERE id = ?",
                            (WorkItemStatus.BLOCKED.value, IntegrationStatus.FAILED.value, now, work_item_id),
                        )
                    return {
                        "ok": False,
                        "merged": False,
                        "reverified": True,
                        "status": "blocked",
                        "reason": "reverify_failed",
                        "work_item_id": work_item_id,
                    }

            # Step 11: re-apply approval policy & sandbox gate
            policy = self.gov.get_or_create_project_policy(run["project_id"])
            risk = evaluate_diff_risk(diff_manifest=manifest, policy=policy)
            can_auto = bool(risk["auto_merge_eligible"])
            if can_auto and wi.get("origin_surface") in ("event", "schedule"):
                if self._sandbox_gate_check is None:
                    can_auto = False
                else:
                    try:
                        self._sandbox_gate_check(policy)
                    except Exception:
                        can_auto = False
            if not can_auto:
                now = utc_now_iso()
                with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                    conn.execute(
                        "UPDATE work_items SET status = ?, updated_at = ? WHERE id = ?",
                        (WorkItemStatus.AWAITING_APPROVAL.value, now, work_item_id),
                    )
                return {
                    "ok": True,
                    "merged": False,
                    "status": WorkItemStatus.AWAITING_APPROVAL.value,
                    "reason": "policy_requires_approval",
                    "work_item_id": work_item_id,
                }

            # Step 12–14: merge exactly once, record outcome, and remove worktree
            try:
                res = self._decide_approval_locked(
                    run_id=run_id,
                    action="auto_approve_merge",
                    actor="policy_engine",
                    expected_diff_hash=saved_hash or None,
                    reason="Deferred clean merge retried automatically",
                    post_merge_test_command=test_cmd or None,
                    expected_target_branch=saved_target or current_branch,
                    holds_repo_lock=True,
                )
            except DirtyRepoError as exc:
                reason = "detached_head" if "detached" in str(exc).lower() else "dirty_repo"
                return _bump_retry(reason)
            except MergeConflictError as exc:
                self.db.append_run_event(
                    run_id,
                    "warning",
                    {"code": "auto_merge_conflict", "reason": "merge_conflict", "message": str(exc)},
                )
                return {
                    "ok": False,
                    "merged": False,
                    "status": "blocked",
                    "reason": "merge_conflict",
                    "work_item_id": work_item_id,
                }

            return {
                **res,
                "merged": bool(res.get("ok") and res.get("integration_status") == IntegrationStatus.MERGED.value),
                "reverified": reverified,
                "work_item_id": work_item_id,
            }

    def retry_all_deferred_merges(
        self,
        *,
        project_id: str | None = None,
        reverify_fn: Callable[[Path, str], Any] | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Retry all pending `deferred_clean_merge` work items (oldest first)."""
        clauses = ["status = ?"]
        params: list[Any] = [WorkItemStatus.DEFERRED_CLEAN_MERGE.value]
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        params.append(max(1, min(100, int(limit))))
        with self.db.connection() as conn:
            rows = conn.execute(
                f"SELECT id FROM work_items WHERE {' AND '.join(clauses)} ORDER BY COALESCE(deferred_at, updated_at) ASC LIMIT ?",
                params,
            ).fetchall()
        results: list[dict[str, Any]] = []
        merged_count = 0
        for r in rows:
            res = self.retry_deferred_merge(str(r["id"]), reverify_fn=reverify_fn)
            results.append(res)
            if res.get("merged"):
                merged_count += 1
        return {"checked": len(rows), "merged": merged_count, "results": results}

    def expire_or_export_deferred(
        self,
        work_item_id: str,
        *,
        reason: str = "ttl_exceeded",
    ) -> dict[str, Any]:
        """Export a TTL/quota-expired deferred work item to a verified local branch before removing its worktree.

        Never removes the worktree or marks terminal if export or branch verification fails.
        """
        wi = self._get_work_item(work_item_id)
        if not wi or wi.get("status") != WorkItemStatus.DEFERRED_CLEAN_MERGE.value:
            return {"ok": False, "exported": False, "reason": "not_deferred", "work_item_id": work_item_id}
        run_id = str(wi.get("active_run_id") or "")
        run = self.db.get_run(run_id) if run_id else self._get_latest_run_for_work_item(work_item_id)
        if not run:
            return {"ok": False, "exported": False, "reason": "run_not_found", "work_item_id": work_item_id}
        run_id = str(run["id"])
        try:
            res = self.decide_approval(
                run_id=run_id,
                action="export_branch",
                actor="policy_engine",
                expected_diff_hash=str(wi.get("deferred_diff_hash") or "") or None,
                reason=f"Controlled deferred merge export ({reason})",
            )
            return {"ok": True, "exported": True, "work_item_id": work_item_id, **res}
        except Exception as exc:
            return {
                "ok": False,
                "exported": False,
                "reason": f"export_failed: {str(exc)[:200]}",
                "work_item_id": work_item_id,
            }
