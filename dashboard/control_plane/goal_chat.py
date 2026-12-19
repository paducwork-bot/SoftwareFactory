"""Codex-style Autonomous Goal Mode Loop for Persistent Project Agent Chat.

Runs an iterative execute -> verify -> self-evaluate -> fix loop inside any normal
persistent Control Plane conversation using the user's currently selected model/adapter:
  - Never separates the conversation into a special chat type (`session_mode` stays
    untouched so normal chat, Plan turns, and Goal runs mix seamlessly in one thread).
  - Each iteration executes directly in the workspace (auto or turbo permissions),
    runs real verification checks, inspects objective git/workspace changes, and
    self-evaluates against the user's goal & acceptance criteria.
  - Emits live SSE-compatible progress (`tool_event`, `thought_delta`, `text_delta`)
    AND structured `goal` lifecycle events (`iteration_start`, `iteration_done`, `done`).
  - Stops deterministically when:
      * The model verifies all criteria and emits `[GOAL_STATUS: ACHIEVED]`
      * The model reports an external blocker via `[GOAL_STATUS: BLOCKED]`
      * The user cancels (`cancel_event`)
      * A CLI/provider error occurs
      * The configured iteration cap (`max_iterations`, clamped 1..10) is reached.
"""

from __future__ import annotations

import re
import threading
import time
from typing import Any, Callable

from .capabilities import select_adapter
from .chat_policy import closing_status_line, executable_plan, execution_permission, resumable_session
from .contracts import ExecutionProfile, is_real_cli_session_id, new_id
from .run_manager import redact_secrets
from .planning_chat import (
    _capture_workspace_baseline,
    _collect_workspace_changes,
    normalize_model_name,
    resolve_effective_model,
)

DEFAULT_GOAL_MAX_ITERATIONS = 5
MIN_GOAL_ITERATIONS = 1
MAX_GOAL_ITERATIONS = 10

GOAL_STATUS_ACHIEVED = "ACHIEVED"
GOAL_STATUS_CONTINUE = "CONTINUE"
GOAL_STATUS_BLOCKED = "BLOCKED"
VALID_GOAL_STATUSES = frozenset({
    GOAL_STATUS_ACHIEVED,
    GOAL_STATUS_CONTINUE,
    GOAL_STATUS_BLOCKED,
})

_GOAL_STATUS_RE = re.compile(
    r"(?i)(?:^|[ \t]+)[*_]*\[GOAL_STATUS[ \t]*:[ \t]*(ACHIEVED|CONTINUE|BLOCKED)\][*_]*$"
)


def normalize_goal_config(
    raw_config: dict[str, Any] | None = None,
    *,
    permission_mode: str = "auto",
) -> dict[str, Any]:
    """Normalize and clamp Goal Mode configuration safely."""
    cfg = raw_config if isinstance(raw_config, dict) else {}
    raw_max = cfg.get("max_iterations", DEFAULT_GOAL_MAX_ITERATIONS)
    try:
        max_iters = int(raw_max)
    except (TypeError, ValueError, OverflowError):
        max_iters = DEFAULT_GOAL_MAX_ITERATIONS
    max_iters = max(MIN_GOAL_ITERATIONS, min(MAX_GOAL_ITERATIONS, max_iters))

    criteria = str(cfg.get("success_criteria") or "").strip()[:2000]
    eff_perm = execution_permission(cfg.get("permission_mode", permission_mode))
    plan_context = str(cfg.get("plan_context") or "").strip()[:16000]

    return {
        "max_iterations": max_iters,
        "success_criteria": criteria,
        "permission_mode": eff_perm,
        "plan_context": plan_context,
        "from_plan_id": str(cfg.get("from_plan_id") or "").strip()[:80],
    }


def parse_goal_status(text: str) -> tuple[str, str, bool]:
    """Accept only a closing marker outside quotes, examples and code fences."""
    raw = str(text or "").rstrip()
    last = closing_status_line(raw)
    marker = _GOAL_STATUS_RE.search(last)
    if not marker or "GOAL_STATUS:" in last[:marker.start()].upper():
        return "", raw.strip(), False
    # A success tag must stand on its own, after the model's report.
    status = marker.group(1).upper()
    if status == GOAL_STATUS_ACHIEVED and (marker.start() or len(raw) == len(last)):
        return "", raw.strip(), False
    return status, raw[:len(raw) - len(last) + marker.start()].strip(), True


def build_goal_iteration_prompt(
    *,
    project_slug: str,
    goal_text: str,
    success_criteria: str,
    iteration: int,
    max_iterations: int,
    permission_mode: str,
    plan_context: str = "",
    prior_summary: str = "",
    workspace_evidence_md: str = "",
    has_warm_session: bool = False,
    verify_only_nudge: bool = False,
) -> str:
    """Build a crisp, self-contained or warm-resumed prompt for one Goal Mode iteration."""
    perm_label = "Turbo (Full Auto)" if permission_mode == "turbo" else "Auto (Workspace)"
    criteria_block = (
        f"## Success Criteria\n{success_criteria}\n\n"
        if success_criteria
        else (
            "## Success Criteria\n"
            "No custom criteria were provided — on this iteration, define concrete, objective, verifiable "
            "acceptance checks matching the goal (tests, lint/syntax, build, runtime behavior) and verify ALL of them.\n\n"
        )
    )
    status_contract = (
        "## Mandatory Closing Tag\n"
        "On the VERY LAST line of your response, output EXACTLY ONE of:\n"
        "- `[GOAL_STATUS: ACHIEVED]` — ONLY when every criterion is implemented AND verified passing with real command/file evidence.\n"
        "- `[GOAL_STATUS: CONTINUE]` — when more implementation, fixes, or verification steps remain (include a concise **Remaining** bullet list).\n"
        "- `[GOAL_STATUS: BLOCKED]` — ONLY when blocked on external user action (credentials, 2FA, missing product decision, unavailable service) and list exact questions/actions needed."
    )

    if iteration == 1:
        parts = [
            f"[SoftwareFactory · GOAL MODE · Iteration 1/{max_iterations} · project `{project_slug}` · {perm_label}]",
            (
                "You are running in **Codex-style Autonomous Goal Mode**. Work persistently and methodically "
                "until the objective below is 100% achieved and verified — do NOT stop after a partial plan or unverified edit. "
                "Inspect the codebase, implement the required changes, run real tests/verification, fix failures, "
                "and report concise factual evidence in the user's language."
            ),
            f"## Goal\n{goal_text}",
            criteria_block.strip(),
        ]
        if plan_context:
            parts.append(f"## Approved Plan Reference\n{plan_context}")
        parts.append(status_contract)
        return "\n\n".join(parts)

    if verify_only_nudge:
        nudge_parts = [
            f"[SoftwareFactory · GOAL MODE · Iteration {iteration}/{max_iterations} · Verification & Completion Check]",
            (
                "Your previous iteration did not include an explicit `[GOAL_STATUS: ...]` tag. "
                "Verify EVERY goal requirement right now against actual files and test/command outputs. "
                "If anything is incomplete or failing, fix and re-verify it now."
            ),
        ]
        if workspace_evidence_md:
            nudge_parts.append(f"## Current Workspace Changes\n{workspace_evidence_md}")
        if not has_warm_session:
            nudge_parts.append(f"## Original Goal\n{goal_text}")
            if success_criteria:
                nudge_parts.append(f"## Success Criteria\n{success_criteria}")
            if plan_context:
                nudge_parts.append(f"## Approved Plan Reference\n{plan_context[:8000]}")
            if prior_summary:
                nudge_parts.append(f"## Previous Iteration Output\n{prior_summary[:5000]}")
        nudge_parts.append(status_contract)
        return "\n\n".join(nudge_parts)

    cont_parts = [
        f"[SoftwareFactory · GOAL MODE · Iteration {iteration}/{max_iterations} · Continue Until Achieved]",
        (
            "Continue executing autonomously toward the Goal. Address every remaining item or failing check "
            "from the previous iteration, re-run verification commands, and confirm real results."
        ),
    ]
    if workspace_evidence_md:
        cont_parts.append(f"## Current Workspace Changes\n{workspace_evidence_md}")
    if not has_warm_session:
        cont_parts.append(f"## Original Goal\n{goal_text}")
        if success_criteria:
            cont_parts.append(f"## Success Criteria\n{success_criteria}")
        if plan_context:
            cont_parts.append(f"## Approved Plan Reference\n{plan_context[:8000]}")
        if prior_summary:
            cont_parts.append(f"## Previous Iteration Summary\n{prior_summary[:5000]}")
    cont_parts.append(status_contract)
    return "\n\n".join(cont_parts)


def build_single_plan_prompt_instruction(project_slug: str) -> str:
    """Codex-style single-model `/plan` read-only planning instruction."""
    return (
        f"[SoftwareFactory · PLAN MODE (1 model · Read-only) · project `{project_slug}`]\n"
        "You are operating in **Codex-style Plan Mode (STRICTLY READ-ONLY)**:\n"
        "- Inspect real workspace files and architecture as needed, but DO NOT edit/create files or run mutating commands.\n"
        "- If key requirements or product trade-offs are genuinely ambiguous, ask focused questions and end with [PLAN_STATUS: NEED_USER_INPUT].\n"
        "- Otherwise produce a sharp, implementation-ready plan in the user's language with:\n"
        "  1) **Tóm tắt phương án** (goal & approach)\n"
        "  2) **Kế hoạch triển khai** (ordered concrete steps with exact file paths, contracts, and edge cases)\n"
        "  3) **Rủi ro & Checklist kiểm chứng** (tests / verification commands to prove completion)."
    )


def run_goal_loop(
    *,
    chat_service: Any,
    conversation_id: str,
    content: str,
    adapter_override: str = "",
    model: str = "",
    permission_mode: str = "auto",
    goal_config: dict[str, Any] | None = None,
    feature_id: str | None = None,
    visual_mode: str | None = None,
    token_budget: int = 6000,
    qa_responder: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    on_goal_event: Callable[[dict[str, Any]], None] | None = None,
    deadline_mono: float | None = None,
) -> dict[str, Any]:
    """Run an autonomous Codex-style Goal loop inside an existing persistent conversation."""
    if not isinstance(content, str) or not content.strip():
        raise ValueError("Mục tiêu không được để trống.")
    detail = chat_service.get_conversation_detail(conversation_id)
    if not detail:
        raise ValueError(f"Conversation not found: {conversation_id}")
    conv = detail["conversation"]
    if conv["status"] != "active":
        raise ValueError(f"Conversation {conversation_id} is archived")

    proj = chat_service.db.get_project_by_id(conv["project_id"])
    if not proj:
        raise ValueError(f"Project not found: {conv['project_id']}")

    policy = chat_service.gov.get_or_create_project_policy(proj["project_id"])
    eff_feature_id = feature_id if feature_id is not None else conv.get("feature_id")
    cfg = normalize_goal_config(goal_config, permission_mode=permission_mode)
    max_iters: int = cfg["max_iterations"]
    criteria: str = cfg["success_criteria"]
    eff_perm: str = cfg["permission_mode"]
    plan_ctx: str = cfg["plan_context"]
    from_plan_id = cfg["from_plan_id"]
    if from_plan_id:
        source = next((msg for msg in detail["messages"] if str(msg["id"]) == from_plan_id), None)
        if not source or not executable_plan(source):
            raise ValueError("Kế hoạch gốc không hợp lệ hoặc chưa được chốt trong cuộc hội thoại này.")
        plan_ctx = source["content"][:16000]

    selected = select_adapter(
        chat_service.db,
        project_default=str(policy.get("default_adapter") or ""),
        allowed_adapters=policy.get("allowed_adapters") or None,
        user_override=adapter_override,
        require_readonly=False,
        require_structured=False,
    )
    adapter_id = str(selected["adapter_id"])
    req_model = normalize_model_name(model, max_len=120)
    supports_native_resume = int(selected.get("supports_native_resume") or 0) == 1
    goal_turn_id = new_id("goal")
    goal_preview = redact_secrets(content.strip().splitlines()[0])[:140]

    def _is_cancelled() -> bool:
        return bool(cancel_event is not None and cancel_event.is_set())

    def _emit_goal(event_name: str, payload: dict[str, Any]) -> None:
        if on_goal_event is None:
            return
        try:
            on_goal_event({
                "event": event_name,
                "goal_turn_id": goal_turn_id,
                "goal_text": goal_preview,
                "max_iterations": max_iters,
                **payload,
            })
        except Exception:
            pass

    # Persist human turn first (preserving unified conversation history)
    human_msg = chat_service.append_message(
        conversation_id=conversation_id,
        sender="human",
        content=content,
        adapter_id=adapter_id,
        model=req_model,
        metadata={
            "mode": "goal",
            "goal_turn_id": goal_turn_id,
            "from_plan_id": from_plan_id,
            "execution_mode": eff_perm,
            "max_iterations": max_iters,
            "success_criteria": criteria,
        },
    )

    # Auto-title new conversations that still have a placeholder title
    cur_title = str(conv.get("title") or "").strip()
    if (
        not cur_title
        or cur_title in ("Project Agent Chat", "New Conversation", "Planning Group Chat")
        or cur_title.startswith("Engineering Thread")
    ):
        if goal_preview:
            chat_service.rename_conversation(conversation_id, goal_preview[:68])

    history = detail["messages"]
    existing_sess = next(
        (row for row in detail["adapter_sessions"] if row["adapter_id"] == adapter_id), None,
    )
    current_sid = resumable_session(existing_sess, history, selected, eff_perm)

    compiled = chat_service.compiler.compile_context(
        project_dir=proj["canonical_path"],
        project_slug=proj["slug"],
        feature_id=eff_feature_id,
        execution_profile=ExecutionProfile.BUILD.value,
        conversation_history=history,
        token_budget=token_budget,
        custom_instructions="",
        resource_query=content,
        resource_surface="chat",
    )

    ws_baseline = _capture_workspace_baseline(proj["canonical_path"])

    # Record a compact system marker (collapsed inside Goal trace when multiple iterations run)
    posted_messages: list[dict[str, Any]] = []
    start_msg = chat_service.append_message(
        conversation_id=conversation_id,
        sender="system",
        content=(
            f"🎯 Goal Mode ({eff_perm.upper()} · tối đa {max_iters} vòng): {goal_preview}"
            + (f" · Tiêu chí: {criteria[:120]}" if criteria else "")
        ),
        adapter_id=adapter_id,
        model=req_model,
        metadata={
            "kind": "goal_start",
            "mode": "goal",
            "goal_turn_id": goal_turn_id,
            "max_iterations": max_iters,
            "success_criteria": criteria,
            "permission_mode": eff_perm,
        },
    )
    posted_messages.append(start_msg)

    last_model = req_model
    last_reply_clean = ""
    last_agent_msg: dict[str, Any] | None = None
    final_outcome = "max_iterations"
    achieved = False
    was_cancelled = False
    was_interrupted = False
    error_detail = ""
    iterations_used = 0
    untagged_streak = 0
    verify_nudge_next = False
    last_ws_changes: dict[str, Any] = {}

    for iteration in range(1, max_iters + 1):
        if _is_cancelled():
            was_cancelled = True
            final_outcome = "cancelled"
            break

        if deadline_mono is not None and time.monotonic() >= deadline_mono:
            final_outcome = "failed"
            error_detail = "timeout"
            break
        iterations_used = iteration
        use_warm = bool(current_sid and supports_native_resume and is_real_cli_session_id(current_sid))
        iter_stage = (
            f"🎯 Goal · Vòng {iteration}/{max_iters} · Đang kiểm chứng tiêu chí hoàn thành..."
            if verify_nudge_next
            else (
                f"🎯 Goal · Vòng {iteration}/{max_iters} · Đang thực thi & kiểm chứng..."
                if iteration == 1
                else f"🎯 Goal · Vòng {iteration}/{max_iters} · Đang tiếp tục sửa & kiểm chứng..."
            )
        )
        _emit_goal(
            "iteration_start",
            {
                "iteration": iteration,
                "phase": "goal_verify" if verify_nudge_next else "goal_exec",
                "status": "running",
                "stage": iter_stage,
                "messages_posted": len(posted_messages),
            },
        )

        iter_prompt = build_goal_iteration_prompt(
            project_slug=proj["slug"],
            goal_text=content,
            success_criteria=criteria,
            iteration=iteration,
            max_iterations=max_iters,
            permission_mode=eff_perm,
            plan_context=plan_ctx,
            prior_summary=last_reply_clean,
            workspace_evidence_md=str(last_ws_changes.get("summary_markdown") or "") if iteration > 1 else "",
            has_warm_session=use_warm,
            verify_only_nudge=verify_nudge_next,
        )
        verify_nudge_next = False

        handoff_ctx: dict[str, Any] = {
            "conversation_id": conversation_id,
            "project": proj,
            "feature_id": eff_feature_id,
            "adapter": selected,
            "adapter_id": adapter_id,
            "model": req_model,
            "native_session_id": current_sid if use_warm else "",
            "context_mode": "native_resume" if use_warm else "context_compiler_reconstructed",
            "switched_adapter": False,
            "compiled_context": (
                {
                    "compiler_version": "v3-goal-resume-fastpath",
                    "prompt_context": "",
                    "context_tokens_est": max(1, len(iter_prompt) // 4),
                    "budget_tokens": int(token_budget),
                    "within_budget": True,
                    "context_digest": str(compiled.get("context_digest") or ""),
                    "injected_context_refs": [],
                    "truncated_sections": [],
                }
                if use_warm
                else compiled
            ),
            "content": iter_prompt,
            "human_message_id": human_msg["id"],
            "execution_profile": ExecutionProfile.BUILD.value,
            "execution_mode": eff_perm,
            "visual_mode": (visual_mode or "").strip().lower(),
        }
        if deadline_mono is not None:
            handoff_ctx["deadline_mono"] = deadline_mono

        t0 = time.monotonic()
        if qa_responder is not None:
            resp = qa_responder(handoff_ctx) or {}
        else:
            resp = {
                "reply": (
                    f"[Goal · {adapter_id} · Vòng {iteration}/{max_iters}] "
                    f"Chạy mô phỏng cho `{proj['slug']}`. Chưa thực thi hoặc kiểm chứng mục tiêu."
                ),
                "native_session_id": current_sid or new_id(f"sess_{adapter_id}"),
                "model": req_model,
            }
        dur_ms = int((time.monotonic() - t0) * 1000)

        resp_cancelled = bool(resp.get("cancelled")) or _is_cancelled()
        resp_interrupted = bool(resp.get("interrupted"))
        resp_meta = resp.get("metadata") if isinstance(resp.get("metadata"), dict) else {}
        resp_failed = (resp.get("ok") is False) or (resp_meta.get("status") == "error")
        used_model = resolve_effective_model(resp.get("model"), req_model, max_len=120)
        if used_model:
            last_model = used_model

        if not (resp_cancelled or resp_interrupted or resp_failed):
            resp_sid = str(resp.get("native_session_id") or "").strip()
            if resp.get("reset_session") and not is_real_cli_session_id(resp_sid):
                current_sid = ""
            elif is_real_cli_session_id(resp_sid):
                current_sid = resp_sid

        raw_reply = str(resp.get("reply") or "").strip()
        parsed_status, clean_reply, found_tag = parse_goal_status(raw_reply)
        last_ws_changes = _collect_workspace_changes(proj["canonical_path"], ws_baseline)
        changed_files = list(last_ws_changes.get("changed_files") or [])

        if resp_interrupted:
            was_interrupted = True
            final_outcome = "interrupted"
            iter_status = "interrupted"
            is_terminal = True
        elif resp_cancelled:
            was_cancelled = True
            final_outcome = "cancelled"
            iter_status = "cancelled"
            is_terminal = True
        elif resp_failed:
            error_detail = str(resp.get("error") or resp_meta.get("error_kind") or "cli_error")[:300]
            final_outcome = "failed"
            iter_status = "error"
            is_terminal = True
        elif qa_responder is None:
            final_outcome = "dry_run"
            iter_status = "dry_run"
            is_terminal = True
        elif parsed_status == GOAL_STATUS_ACHIEVED:
            achieved = True
            final_outcome = "achieved"
            iter_status = GOAL_STATUS_ACHIEVED
            is_terminal = True
        elif parsed_status == GOAL_STATUS_BLOCKED:
            final_outcome = "blocked"
            iter_status = GOAL_STATUS_BLOCKED
            is_terminal = True
        elif parsed_status == GOAL_STATUS_CONTINUE:
            untagged_streak = 0
            iter_status = GOAL_STATUS_CONTINUE
            is_terminal = iteration >= max_iters
            if is_terminal:
                final_outcome = "max_iterations"
        else:
            untagged_streak += 1
            iter_status = GOAL_STATUS_CONTINUE
            if iteration >= max_iters:
                final_outcome = "max_iterations"
                is_terminal = True
            elif untagged_streak >= 2:
                # Model ignored status tags twice in a row -> avoid infinite unverified loop
                final_outcome = "max_iterations"
                is_terminal = True
            else:
                verify_nudge_next = True
                is_terminal = False

        display_body = clean_reply or raw_reply or f"({adapter_id} hoàn tất vòng {iteration})"
        last_reply_clean = display_body

        msg_meta: dict[str, Any] = {
            **resp_meta,
            "mode": "goal",
            "goal_turn_id": goal_turn_id,
            "from_plan_id": from_plan_id,
            "phase": "goal_final" if is_terminal else "goal_iter",
            "iteration": iteration,
            "max_iterations": max_iters,
            "goal_status": iter_status,
            "goal_outcome": final_outcome if is_terminal else "running",
            "goal_achieved": achieved if is_terminal else False,
            "goal_assessment": "model_reported" if achieved else "",
            "status": iter_status if iter_status in ("cancelled", "interrupted", "error") else "ok",
            "dry_run": qa_responder is None,
            "is_goal_final": is_terminal,
            "execution_mode": eff_perm,
            "duration_ms": dur_ms,
            "changed_files": changed_files,
            "goal_text": goal_preview,
            "success_criteria": criteria,
        }
        if qa_responder is not None and not found_tag and not (resp_cancelled or resp_interrupted or resp_failed):
            msg_meta["untagged_reply"] = True

        agent_msg = chat_service.append_message(
            conversation_id=conversation_id,
            sender="agent",
            content=display_body,
            adapter_id=adapter_id,
            model=used_model,
            metadata=msg_meta,
        )
        posted_messages.append(agent_msg)
        last_agent_msg = agent_msg

        done_stage = (
            f"Mô hình báo đã đạt mục tiêu sau {iteration}/{max_iters} vòng!"
            if achieved
            else (
                f"⏸️ Goal cần bạn xác nhận (Vòng {iteration}/{max_iters})"
                if final_outcome == "blocked"
                else (
                    "⏹️ Đã dừng Goal theo yêu cầu"
                    if was_cancelled
                    else (
                        f"⚠️ Kết thúc sau {iteration}/{max_iters} vòng"
                        if is_terminal
                        else f"↻ Xong vòng {iteration}/{max_iters} — chuyển sang vòng {iteration + 1}/{max_iters}..."
                    )
                )
            )
        )
        _emit_goal(
            "iteration_done",
            {
                "iteration": iteration,
                "phase": "goal_final" if is_terminal else "goal_iter",
                "status": "done" if is_terminal else "running",
                "goal_status": iter_status,
                "goal_outcome": final_outcome if is_terminal else "running",
                "achieved": achieved,
                "message_id": agent_msg["id"],
                "messages_posted": len(posted_messages),
                "changed_files_count": len(changed_files),
                "stage": done_stage,
            },
        )

        if is_terminal:
            break

    # Persist adapter session so subsequent normal chat turns continue smoothly!
    sess_row = existing_sess
    if not (was_cancelled or was_interrupted or final_outcome in ("failed", "dry_run")):
        eff_sid = current_sid if is_real_cli_session_id(current_sid) else new_id(f"sess_{adapter_id}")
        sess_row = chat_service._upsert_adapter_session(
            conversation_id=conversation_id,
            adapter_id=adapter_id,
            native_session_id=eff_sid,
            context_digest=str(compiled.get("context_digest") or ""),
        )

    overall_ok = final_outcome in ("achieved", "blocked", "max_iterations", "dry_run")
    return {
        "ok": overall_ok and not was_cancelled and not was_interrupted,
        "cancelled": was_cancelled,
        "interrupted": was_interrupted,
        "error": error_detail if final_outcome == "failed" else "",
        "route_mode": "goal",
        "execution_mode": eff_perm,
        "goal_turn_id": goal_turn_id,
        "goal_outcome": final_outcome,
        "dry_run": qa_responder is None,
        "goal_assessment": "model_reported" if achieved else "",
        "achieved": achieved,
        "iterations_used": iterations_used,
        "max_iterations": max_iters,
        "changed_files": list(last_ws_changes.get("changed_files") or []),
        "adapter_id": adapter_id,
        "model": last_model,
        "adapter_session": sess_row,
        "human_message": human_msg,
        "agent_message": last_agent_msg,
        "messages": posted_messages,
        "work_item": None,
        "run": None,
    }
