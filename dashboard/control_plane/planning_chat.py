"""Multi-Agent Sequential Consensus Planning Group Chat Orchestrator.

Runs a natural, strictly sequential read-only group discussion inside a persistent
Control Plane conversation with 2-3 agents configured on distinct models / CLI adapters:
  - Every turn runs sequentially (1 CLI process at a time — respects Mac mini M4 24GB RAM
    and lets every agent read the full prior messages before responding).
  - Governed by 2 explicit principles:
      1. User Needs (nhu cầu người dùng)
      2. Technical Logic (logic kỹ thuật & thực tế codebase)
    Tie-breaker: when 2+ approaches are equally sound on technical logic, agents must NOT
    guess or loop — they signal NEED_USER_INPUT to ask the user focused clarifying questions.
  - Continues automatically round-by-round until:
      * Unanimous AGREE across all active agents -> Lead synthesizes Final Consensus Plan
      * Consensus NEED_USER_INPUT -> Lead posts a focused Clarification Card asking the user
      * Internal safety cap (`MAX_CONSENSUS_ROUNDS`) -> Lead synthesizes best plan & surfaces
        any remaining unresolved trade-off.

Every agent message is persisted to SQLite (`chat_messages`) immediately upon completion
so the UI streams each turn live in conversational order.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .contracts import is_real_cli_session_id, new_id

MIN_PLANNING_AGENTS = 2
MAX_PLANNING_AGENTS = 3
MAX_CONSENSUS_ROUNDS = 5  # Internal safety guardrail so stubborn models never loop infinitely
DEFAULT_MAX_REVIEW_CYCLES = 3
MAX_REVIEW_CYCLES_CAP = 5

VERDICT_AGREE = "AGREE"
VERDICT_REVISE = "REVISE"
VERDICT_NEED_USER_INPUT = "NEED_USER_INPUT"
VALID_VERDICTS = frozenset({VERDICT_AGREE, VERDICT_REVISE, VERDICT_NEED_USER_INPUT})

REVIEW_VERDICT_PASS = "PASS"
REVIEW_VERDICT_NEEDS_FIX = "NEEDS_FIX"
VALID_REVIEW_VERDICTS = frozenset({REVIEW_VERDICT_PASS, REVIEW_VERDICT_NEEDS_FIX})

_VERDICT_RE = re.compile(
    r"(?im)^[ \t>*-]*[`*_]*\[?\s*VERDICT\s*:\s*(AGREE|REVISE|NEED_USER_INPUT)\s*\]?[`*_]*[ \t]*$"
)
_VERDICT_INLINE_RE = re.compile(
    r"(?i)\[?\s*VERDICT\s*:\s*(AGREE|REVISE|NEED_USER_INPUT)\s*\]?"
)
_REVIEW_VERDICT_RE = re.compile(
    r"(?im)^[ \t>*-]*[`*_]*\[?\s*(?:REVIEW_)?VERDICT\s*:\s*(PASS|NEEDS_FIX)\s*\]?[`*_]*[ \t]*$"
)
_REVIEW_VERDICT_INLINE_RE = re.compile(
    r"(?i)\[?\s*(?:REVIEW_)?VERDICT\s*:\s*(PASS|NEEDS_FIX)\s*\]?"
)

_REVIEW_ROLE_PRIORITY: dict[str, int] = {
    "critic": 0,
    "security": 1,
    "architect": 2,
    "pragmatist": 3,
}

PLANNING_ROLE_PRESETS: dict[str, dict[str, str]] = {
    "architect": {
        "name": "Architect",
        "label": "Kiến trúc sư",
        "persona": (
            "Design clean system architecture, data contracts, module boundaries, "
            "backward compatibility, and maintainable interfaces aligned with the user's real goal."
        ),
    },
    "critic": {
        "name": "Critic",
        "label": "Phản biện",
        "persona": (
            "Act as a rigorous Devil's Advocate. Challenge hidden assumptions, "
            "uncover edge cases, race conditions, security/storage/RAM risks, "
            "tight coupling, over-engineering, and gaps between the plan and user needs."
        ),
    },
    "pragmatist": {
        "name": "Pragmatist",
        "label": "Thực thi & Tối ưu",
        "persona": (
            "Prioritize minimal blast radius, vertical incremental delivery, "
            "concrete file-level execution steps, testability, and operational simplicity."
        ),
    },
    "security": {
        "name": "Security & Ops",
        "label": "Bảo mật & Vận hành",
        "persona": (
            "Focus on threat modeling, auth/CSRF, sandbox and storage boundaries, "
            "failure recovery, observability, and safe migration/rollback."
        ),
    },
}

DEFAULT_ROLE_ORDER = ("architect", "critic", "pragmatist")

_GOVERNING_PRINCIPLES_BLOCK = "\n".join(
    [
        "## Two Governing Principles (MANDATORY)",
        "Evaluate every proposal, critique, and trade-off strictly by these two principles:",
        "1. **Nhu cầu người dùng (User Needs)**: Stay anchored to what the user actually wants to achieve, their workflow, UX expectations, and constraints. Never over-engineer or invent requirements that fight the user's goal.",
        "2. **Logic kỹ thuật (Technical Logic)**: Ground every claim in the actual codebase, correctness, edge cases, maintainability, and system constraints.",
        "- **Tie-breaker Rule**: If 2 or more approaches are **equally sound on Technical Logic** (Principle 2) and choosing between them depends on unclear user priorities/workflow (Principle 1), **DO NOT guess or argue endlessly**. Clearly present the competing options with their trade-offs, state 1–3 focused clarifying questions for the user, and end with `[VERDICT: NEED_USER_INPUT]`.",
    ]
)


def _participant_tag(p: dict[str, Any]) -> str:
    model_str = f"{p['adapter_id']}/{p['model']}" if p.get("model") else p["adapter_id"]
    role_str = p.get("role") or "member"
    return f"{p['name']} ({role_str} · {model_str})"


def parse_agent_verdict(
    reply_text: str,
    *,
    explicit_verdict: str | None = None,
    is_opening_turn: bool = False,
) -> tuple[str, str]:
    """Extract verdict (`AGREE` | `REVISE` | `NEED_USER_INPUT`) and clean raw tag line from reply."""
    text = str(reply_text or "").strip()
    found: str | None = None

    if explicit_verdict:
        ev = str(explicit_verdict).strip().upper()
        if ev in VALID_VERDICTS:
            found = ev

    # Strip standalone verdict line(s) from the text so chat UI renders a clean pill instead
    matches = list(_VERDICT_RE.finditer(text))
    if matches:
        if found is None:
            found = matches[-1].group(1).upper()
        text = _VERDICT_RE.sub("", text).strip()
    elif found is None:
        # Only inspect the last 3 non-empty lines for inline verdicts so prose discussion never misfires
        tail_lines = [ln for ln in text.splitlines() if ln.strip()][-3:]
        inline_matches = list(_VERDICT_INLINE_RE.finditer("\n".join(tail_lines)))
        if inline_matches:
            found = inline_matches[-1].group(1).upper()

    if found is None:
        # Opening speaker is proposing a plan (default REVISE semantics -> others must review it)
        # Subsequent speakers without an explicit tag default conservatively to REVISE
        found = VERDICT_REVISE if not is_opening_turn else "PROPOSAL"

    return found, text


def parse_review_verdict(
    reply_text: str,
    *,
    explicit_verdict: str | None = None,
) -> tuple[str, str]:
    """Extract post-execution review verdict (`PASS` | `NEEDS_FIX`) and strip raw tag line.

    Strictly fail-closed: if no explicit verdict tag is found, defaults to `NEEDS_FIX`
    so an ambiguous or truncated review can never falsely report 100% OK.
    """
    text = str(reply_text or "").strip()
    found: str | None = None

    if explicit_verdict:
        ev = str(explicit_verdict).strip().upper()
        if ev in VALID_REVIEW_VERDICTS:
            found = ev

    matches = list(_REVIEW_VERDICT_RE.finditer(text))
    if matches:
        if found is None:
            found = matches[-1].group(1).upper()
        text = _REVIEW_VERDICT_RE.sub("", text).strip()
    elif found is None:
        tail_lines = [ln for ln in text.splitlines() if ln.strip()][-3:]
        inline_matches = list(_REVIEW_VERDICT_INLINE_RE.finditer("\n".join(tail_lines)))
        if inline_matches:
            found = inline_matches[-1].group(1).upper()

    if found is None:
        found = REVIEW_VERDICT_NEEDS_FIX

    return found, text


def normalize_planning_config(
    raw_config: dict[str, Any] | None,
    *,
    verified_adapters: list[dict[str, Any]],
    allowed_adapters: list[str] | None = None,
) -> dict[str, Any]:
    """Validate and normalize a sequential consensus Planning Group Chat roster."""
    cfg = raw_config if isinstance(raw_config, dict) else {}
    verified_map = {
        str(a["adapter_id"]): a
        for a in verified_adapters
        if int(a.get("production_enabled") or 0) == 1
    }
    if allowed_adapters:
        allowed_set = {str(x).strip() for x in allowed_adapters if str(x).strip()}
        verified_map = {k: v for k, v in verified_map.items() if k in allowed_set}

    if not verified_map:
        raise ValueError(
            "Không có CLI adapter nào đã verify và được phép sử dụng cho project này."
        )

    raw_participants = cfg.get("participants")
    if not isinstance(raw_participants, list) or len(raw_participants) == 0:
        raise ValueError("Chế độ Planning cần cấu hình từ 2 đến 3 agent tham gia thảo luận.")
    if len(raw_participants) < MIN_PLANNING_AGENTS or len(raw_participants) > MAX_PLANNING_AGENTS:
        raise ValueError(
            f"Chế độ Planning hỗ trợ từ {MIN_PLANNING_AGENTS} đến {MAX_PLANNING_AGENTS} agent "
            f"(đang nhận {len(raw_participants)})."
        )

    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    lead_index: int | None = None

    for idx, item in enumerate(raw_participants):
        if not isinstance(item, dict):
            raise ValueError(f"Agent #{idx + 1} có định dạng không hợp lệ.")
        adapter_id = str(item.get("adapter_id") or "").strip()
        if not adapter_id:
            raise ValueError(f"Agent #{idx + 1} chưa chọn CLI adapter.")
        if adapter_id not in verified_map:
            raise ValueError(
                f"Adapter '{adapter_id}' của Agent #{idx + 1} chưa được verify hoặc không được phép theo policy."
            )

        default_role = DEFAULT_ROLE_ORDER[idx % len(DEFAULT_ROLE_ORDER)]
        role = str(item.get("role") or default_role).strip().lower()[:32] or default_role
        preset = PLANNING_ROLE_PRESETS.get(role, {})
        name = str(item.get("name") or preset.get("name") or f"Agent {idx + 1}").strip()[:40]
        persona = str(item.get("persona") or preset.get("persona") or "").strip()[:300]
        model = str(item.get("model") or "").strip()[:120]

        pid = str(item.get("id") or f"agent_{idx + 1}").strip()[:32] or f"agent_{idx + 1}"
        if pid in seen_ids:
            pid = f"agent_{idx + 1}"
        seen_ids.add(pid)

        is_lead = bool(item.get("is_lead", False))
        if is_lead and lead_index is None:
            lead_index = idx

        normalized.append(
            {
                "id": pid,
                "name": name,
                "role": role,
                "persona": persona,
                "adapter_id": adapter_id,
                "model": model,
                "is_lead": False,
            }
        )

    if lead_index is None:
        lead_index = 0
    normalized[lead_index]["is_lead"] = True

    try:
        max_rounds = int(cfg.get("max_rounds", MAX_CONSENSUS_ROUNDS))
    except (TypeError, ValueError):
        max_rounds = MAX_CONSENSUS_ROUNDS
    max_rounds = max(2, min(MAX_CONSENSUS_ROUNDS, max_rounds))

    exec_mode = str(cfg.get("execution_mode") or "sequential").strip().lower()
    if exec_mode not in ("sequential", "parallel_opening"):
        exec_mode = "sequential"

    auto_execute = bool(cfg.get("auto_execute", False))
    try:
        raw_cycles = cfg.get("max_review_cycles", cfg.get("max_fix_rounds", DEFAULT_MAX_REVIEW_CYCLES))
        max_review_cycles = int(raw_cycles)
    except (TypeError, ValueError):
        max_review_cycles = DEFAULT_MAX_REVIEW_CYCLES
    max_review_cycles = max(1, min(MAX_REVIEW_CYCLES_CAP, max_review_cycles))

    raw_perm = str(cfg.get("executor_permission_mode") or "turbo").strip().lower()
    executor_permission_mode = "auto" if raw_perm == "auto" else "turbo"

    # Resolve Execution Agent (defaults to Pragmatist if present, else Lead)
    default_exec_p = next(
        (p for p in normalized if p.get("role") == "pragmatist"),
        normalized[lead_index],
    )
    raw_exec = cfg.get("executor")
    norm_executor: dict[str, Any]
    if isinstance(raw_exec, dict):
        exec_pid = str(raw_exec.get("participant_id") or "").strip()[:32]
        matched_p = next((p for p in normalized if p["id"] == exec_pid), None) if exec_pid else None
        if matched_p is not None:
            norm_executor = {
                "participant_id": matched_p["id"],
                "adapter_id": matched_p["adapter_id"],
                "model": matched_p["model"],
                "name": matched_p["name"],
            }
        else:
            exec_aid = str(raw_exec.get("adapter_id") or "").strip()
            if exec_aid:
                if exec_aid not in verified_map:
                    if auto_execute:
                        raise ValueError(
                            f"Adapter '{exec_aid}' của Execution Agent chưa được verify hoặc không được phép theo policy."
                        )
                    norm_executor = {
                        "participant_id": default_exec_p["id"],
                        "adapter_id": default_exec_p["adapter_id"],
                        "model": default_exec_p["model"],
                        "name": default_exec_p["name"],
                    }
                else:
                    norm_executor = {
                        "participant_id": "",
                        "adapter_id": exec_aid,
                        "model": str(raw_exec.get("model") or "").strip()[:120],
                        "name": str(raw_exec.get("name") or "Executor").strip()[:40] or "Executor",
                    }
            else:
                norm_executor = {
                    "participant_id": default_exec_p["id"],
                    "adapter_id": default_exec_p["adapter_id"],
                    "model": default_exec_p["model"],
                    "name": default_exec_p["name"],
                }
    else:
        norm_executor = {
            "participant_id": default_exec_p["id"],
            "adapter_id": default_exec_p["adapter_id"],
            "model": default_exec_p["model"],
            "name": default_exec_p["name"],
        }

    distinct_pairs = {(p["adapter_id"], p["model"]) for p in normalized}
    return {
        "participants": normalized,
        "execution_mode": exec_mode,
        "stop_policy": "consensus",
        "max_rounds": max_rounds,
        "distinct_model_count": len(distinct_pairs),
        "auto_execute": auto_execute,
        "executor": norm_executor,
        "executor_permission_mode": executor_permission_mode,
        "max_review_cycles": max_review_cycles,
    }


def _format_transcript(
    entries: list[dict[str, Any]],
    *,
    max_chars_per_entry: int = 2400,
    max_total_chars: int = 12_000,
) -> str:
    blocks: list[str] = []
    used = 0
    # Prioritize newest entries if transcript exceeds total budget so argv stays bounded
    selected: list[dict[str, Any]] = []
    for entry in reversed(entries):
        est = min(len(str(entry.get("content") or "")), max_chars_per_entry) + 80
        if selected and (used + est) > max_total_chars:
            break
        selected.append(entry)
        used += est
    selected.reverse()
    if len(selected) < len(entries):
        blocks.append(f"*({len(entries) - len(selected)} lượt đầu đã được nén để tối ưu token)*")
    for entry in selected:
        p = entry["participant"]
        rnd = entry["round"]
        verdict = entry.get("verdict") or entry.get("phase") or ""
        text = str(entry.get("content") or "").strip()
        if len(text) > max_chars_per_entry:
            text = text[:max_chars_per_entry] + "\n... [truncated]"
        blocks.append(
            f"### [Vòng {rnd} · {verdict}] {_participant_tag(p)}\n{text}"
        )
    return "\n\n".join(blocks)


def build_opening_prompt(
    *,
    project_slug: str,
    feature_id: str | None,
    participant: dict[str, Any],
    all_participants: list[dict[str, Any]],
    compiled_prompt_context: str,
    user_goal: str,
) -> str:
    teammates = ", ".join(
        _participant_tag(p) for p in all_participants if p["id"] != participant["id"]
    )
    scope = f"project `{project_slug}`" + (f" (feature `{feature_id}`)" if feature_id else "")
    sections = [
        "\n".join(
            [
                f"You are **{participant['name']}** (role: `{participant['role']}`) speaking FIRST in a sequential Multi-Agent Planning Group Chat for {scope}.",
                f"Your perspective: {participant['persona'] or 'Provide a rigorous engineering plan.'}",
                f"Teammates who will read your message and respond next: {teammates}.",
                "Mode: STRICTLY READ-ONLY planning & codebase inspection. You MAY inspect at most 3–5 targeted source files in the workspace to ground your plan in real code (avoid scanning the entire repo), and DO NOT edit, create, or delete any repository files.",
                "Reply in the SAME language as the user using concise, high-signal Markdown.",
            ]
        ),
        _GOVERNING_PRINCIPLES_BLOCK,
    ]
    if compiled_prompt_context:
        sections.append(f"## Compiled Project & Thread Context\n{compiled_prompt_context}")
    sections.append(f"## User Planning Goal\n{user_goal}")
    sections.append(
        "\n".join(
            [
                "## Your Turn — Opening Proposal (Round 1)",
                "Inspect the codebase as needed and open the group discussion with a concrete proposal:",
                "1. **Hiểu nhu cầu người dùng & Phạm vi**: Clarify the core user need and concrete scope.",
                "2. **Đề xuất phương án & Thiết kế**: Concrete architecture, files/APIs/components affected, and logical rationale.",
                "3. **Rủi ro, Giả định hoặc Điểm cần làm rõ**: Call out edge cases or any genuinely equal trade-offs where user preference matters.",
                "",
                "End your message on the FINAL line with EXACTLY one verdict tag:",
                "- `[VERDICT: REVISE]` — if you are proposing a concrete plan for teammates to review/critique (normal opening turn).",
                "- `[VERDICT: NEED_USER_INPUT]` — ONLY if there are 2+ equally logical approaches and you cannot pick without clarifying the user's need first (list the options & 1–3 focused questions).",
                "Keep your response sharp and well-structured (~350–650 words).",
            ]
        )
    )
    return "\n\n".join(sections)


def build_sequential_turn_prompt(
    *,
    project_slug: str,
    feature_id: str | None,
    participant: dict[str, Any],
    all_participants: list[dict[str, Any]],
    round_num: int,
    max_rounds: int,
    compiled_prompt_context: str,
    user_goal: str,
    prior_entries: list[dict[str, Any]],
) -> str:
    teammates = ", ".join(
        _participant_tag(p) for p in all_participants if p["id"] != participant["id"]
    )
    scope = f"project `{project_slug}`" + (f" (feature `{feature_id}`)" if feature_id else "")
    transcript = _format_transcript(prior_entries)
    sections = [
        "\n".join(
            [
                f"You are **{participant['name']}** (role: `{participant['role']}`) in a sequential Multi-Agent Planning Group Chat for {scope}.",
                f"Your perspective: {participant['persona'] or 'Provide rigorous engineering critique and synthesis.'}",
                f"Other agents in the room: {teammates}.",
                "Mode: STRICTLY READ-ONLY debate & codebase inspection. Verify specific claims in at most 1–2 specific files if needed (do NOT re-scan the whole repo), and NEVER edit or create files.",
                "Reply in the SAME language as the user using concise, direct Markdown.",
            ]
        ),
        _GOVERNING_PRINCIPLES_BLOCK,
    ]
    if compiled_prompt_context:
        sections.append(f"## Compiled Project & Thread Context\n{compiled_prompt_context}")
    sections.append(f"## User Planning Goal\n{user_goal}")
    sections.append(f"## Group Chat So Far (Sequential History)\n{transcript}")
    sections.append(
        "\n".join(
            [
                f"## Your Turn — Sequential Critique & Convergence (Round {round_num}/{max_rounds})",
                "You have read everything your teammates wrote above. Respond directly to them by name:",
                "- **Do NOT blindly agree or give generic praise.** Challenge real logical flaws, missing edge cases, codebase mismatches, or deviations from the user's need.",
                "- **Do NOT invent nitpicks just to disagree.** If the latest proposed direction satisfies BOTH User Needs and Technical Logic with all important objections resolved, accept it cleanly so the group can finalize.",
                "- If a previous agent flagged `NEED_USER_INPUT`, check whether **Technical Logic / codebase evidence** actually resolves the tie. If yes, explain why and propose the winner (`[VERDICT: REVISE]`). If the options truly tie on logic and depend on user preference, confirm `[VERDICT: NEED_USER_INPUT]` and sharpen the clarifying question.",
                "",
                "End your message on the FINAL line with EXACTLY ONE verdict tag:",
                "- `[VERDICT: AGREE]` — You fully endorse the latest proposed plan/adjustments; ready to finalize.",
                "- `[VERDICT: REVISE]` — You are raising an unresolved logical/user-need objection or proposing a concrete revision that teammates must evaluate.",
                "- `[VERDICT: NEED_USER_INPUT]` — 2+ approaches are equally sound on logic and we need to clarify the user's preference before locking the plan.",
                "Keep it focused and direct (~200–500 words).",
            ]
        )
    )
    return "\n\n".join(sections)


def build_synthesis_prompt(
    *,
    project_slug: str,
    feature_id: str | None,
    lead: dict[str, Any],
    compiled_prompt_context: str,
    user_goal: str,
    all_entries: list[dict[str, Any]],
    reached_consensus: bool = True,
) -> str:
    scope = f"project `{project_slug}`" + (f" (feature `{feature_id}`)" if feature_id else "")
    transcript = _format_transcript(all_entries, max_chars_per_entry=2200)
    consensus_note = (
        "All participating agents have reached unanimous consensus on the plan."
        if reached_consensus
        else "The group reached the maximum discussion rounds with minor remaining trade-offs — synthesize the strongest consensus plan and explicitly highlight any remaining trade-off for the user."
    )
    sections = [
        "\n".join(
            [
                f"You are **{lead['name']}** acting as the **Lead Synthesizer** of this Multi-Agent Planning Group Chat for {scope}.",
                consensus_note,
                "Mode: STRICTLY READ-ONLY. Synthesize strictly from the discussion above and avoid extra codebase scans. DO NOT edit or create repository files.",
                "Reply in the SAME language as the user using clean, execution-ready Markdown.",
            ]
        ),
        _GOVERNING_PRINCIPLES_BLOCK,
    ]
    if compiled_prompt_context:
        sections.append(f"## Compiled Project & Thread Context\n{compiled_prompt_context}")
    sections.append(f"## User Planning Goal\n{user_goal}")
    sections.append(f"## Full Sequential Discussion\n{transcript}")
    sections.append(
        "\n".join(
            [
                "## Final Task — Final Consensus Plan",
                "Synthesize the group's agreed design into ONE authoritative, execution-ready plan:",
                "1. **Tóm tắt phương án chốt** (how it best satisfies User Needs + Technical Logic)",
                "2. **Tổng hợp phản biện & Quyết định chốt** (Markdown table: `Vấn đề tranh luận | Góc nhìn các Agent | Quyết định chốt & Lý do`)",
                "3. **Kế hoạch triển khai chi tiết** (ordered concrete steps, exact file paths, contracts, edge-case handling)",
                "4. **Rủi ro còn lại & Checklist kiểm chứng** (specific tests, verification checks, rollback notes)",
                "Do NOT include a `[VERDICT: ...]` tag in this final synthesis.",
            ]
        )
    )
    return "\n\n".join(sections)


def build_clarification_prompt(
    *,
    project_slug: str,
    feature_id: str | None,
    lead: dict[str, Any],
    compiled_prompt_context: str,
    user_goal: str,
    all_entries: list[dict[str, Any]],
) -> str:
    scope = f"project `{project_slug}`" + (f" (feature `{feature_id}`)" if feature_id else "")
    transcript = _format_transcript(all_entries, max_chars_per_entry=2200)
    sections = [
        "\n".join(
            [
                f"You are **{lead['name']}** summarizing a pause-for-clarification point in this Multi-Agent Planning Group Chat for {scope}.",
                "The group found 2+ logically sound approaches whose choice depends on the user's real needs/preferences (Principle 1 vs Principle 2 tie-breaker).",
                "Mode: STRICTLY READ-ONLY. Reply in the SAME language as the user using concise Markdown.",
            ]
        ),
    ]
    if compiled_prompt_context:
        sections.append(f"## Compiled Project & Thread Context\n{compiled_prompt_context}")
    sections.append(f"## User Planning Goal\n{user_goal}")
    sections.append(f"## Group Discussion So Far\n{transcript}")
    sections.append(
        "\n".join(
            [
                "## Task — Clarify User Needs Before Finalizing Plan",
                "Present a clear, concise briefing so the user can decide in one reply:",
                "1. **Điểm nhóm đã thống nhất** (brief bullets of what is already settled)",
                "2. **Các phương án cân bằng về logic** (concise comparison of Option A vs Option B: pros, cons, fit)",
                "3. **Câu hỏi cần bạn xác nhận** (1–3 crisp, direct questions — include a recommended default if helpful)",
                "End with a short note inviting the user to reply right here so the group can lock in the Final Consensus Plan.",
                "Do NOT include a `[VERDICT: ...]` tag.",
            ]
        )
    )
    return "\n\n".join(sections)


def _select_reviewers(
    participants: list[dict[str, Any]],
    executor: dict[str, Any],
) -> list[dict[str, Any]]:
    """Select independent post-execution reviewers, prioritizing Critic first."""
    exec_pid = str(executor.get("participant_id") or "").strip()
    exec_pair = (str(executor.get("adapter_id") or ""), str(executor.get("model") or ""))

    if exec_pid:
        peers = [p for p in participants if p.get("id") != exec_pid]
    else:
        peers = [
            p for p in participants
            if (str(p.get("adapter_id") or ""), str(p.get("model") or "")) != exec_pair
        ]
    chosen = peers if peers else list(participants)
    return [
        p
        for _idx, p in sorted(
            enumerate(chosen),
            key=lambda pair: (_REVIEW_ROLE_PRIORITY.get(str(pair[1].get("role") or ""), 9), pair[0]),
        )
    ]


def _git_ro(project_dir: str, args: list[str], *, timeout: float = 5.0) -> str | None:
    """Run a strictly read-only git command with a short timeout; returns stdout or None."""
    if not project_dir or not os.path.isdir(project_dir):
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", project_dir, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout
    except Exception:
        return None


def _parse_porcelain_paths(porcelain_out: str) -> dict[str, tuple[str, int, int]]:
    """Parse `git status --porcelain` lines into {rel_path: (xy_status, mtime_ns, size)}."""
    entries: dict[str, tuple[str, int, int]] = {}
    for raw_line in (porcelain_out or "").splitlines():
        if len(raw_line) < 4:
            continue
        xy = raw_line[:2]
        path_part = raw_line[3:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        path_part = path_part.strip('"')
        if not path_part:
            continue
        entries[path_part] = (xy, 0, 0)
    return entries


def _stat_paths(project_dir: str, raw_entries: dict[str, tuple[str, int, int]]) -> dict[str, tuple[str, int, int]]:
    base = Path(project_dir)
    out: dict[str, tuple[str, int, int]] = {}
    for rel, (xy, _, _) in raw_entries.items():
        fp = base / rel
        try:
            st = fp.stat()
            out[rel] = (xy, int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            out[rel] = (xy, -1, -1)
    return out


def _capture_workspace_baseline(project_dir: str) -> dict[str, Any]:
    """Capture a lightweight read-only baseline before execution so post-exec review isolates real changes."""
    head = (_git_ro(project_dir, ["rev-parse", "HEAD"]) or "").strip()
    porcelain = _git_ro(project_dir, ["status", "--porcelain"])
    if porcelain is None:
        return {"is_git": False, "head": "", "files": {}}
    files = _stat_paths(project_dir, _parse_porcelain_paths(porcelain))
    return {"is_git": True, "head": head, "files": files}


def _collect_workspace_changes(project_dir: str, baseline: dict[str, Any]) -> dict[str, Any]:
    """Compute files touched and commits created since `baseline` (strictly read-only)."""
    if not baseline.get("is_git"):
        return {
            "is_git": False,
            "changed_files": [],
            "new_commits": [],
            "diff_stat": "",
            "preexisting_dirty_count": 0,
            "summary_markdown": "*(Workspace không phải Git repo — phản biện hãy kiểm tra trực tiếp file đã sửa theo báo cáo của Execution Agent.)*",
        }

    base_head = str(baseline.get("head") or "")
    base_files: dict[str, tuple[str, int, int]] = dict(baseline.get("files") or {})
    cur_head = (_git_ro(project_dir, ["rev-parse", "HEAD"]) or "").strip()
    porcelain = _git_ro(project_dir, ["status", "--porcelain"]) or ""
    cur_files = _stat_paths(project_dir, _parse_porcelain_paths(porcelain))

    touched: list[str] = []
    seen_touched: set[str] = set()

    def _add_touched(p: str) -> None:
        if p and p not in seen_touched:
            seen_touched.add(p)
            touched.append(p)

    # 1. Files created, modified, or status-changed relative to baseline
    for rel, cur_sig in cur_files.items():
        if rel not in base_files or base_files[rel] != cur_sig:
            _add_touched(rel)
    for rel in base_files:
        if rel not in cur_files:
            _add_touched(rel)

    # 2. Files included in any new commits made during execution
    new_commits: list[str] = []
    commit_diff_stat = ""
    if base_head and cur_head and cur_head != base_head:
        log_out = _git_ro(project_dir, ["log", "--oneline", f"{base_head}..{cur_head}"]) or ""
        new_commits = [ln.strip() for ln in log_out.splitlines() if ln.strip()][:20]
        names_out = _git_ro(project_dir, ["diff", "--name-only", f"{base_head}..{cur_head}"]) or ""
        for ln in names_out.splitlines():
            _add_touched(ln.strip())
        commit_diff_stat = (_git_ro(project_dir, ["diff", "--stat", f"{base_head}..{cur_head}"]) or "").strip()

    # 3. Working-tree diff stat strictly scoped to touched files (ignores pre-existing dirty files!)
    wt_diff_stat = ""
    if touched:
        wt_diff_stat = (
            _git_ro(project_dir, ["diff", "--stat", "--", *touched[:40]]) or ""
        ).strip()

    preexisting_dirty_count = sum(
        1 for rel, sig in cur_files.items() if rel in base_files and base_files[rel] == sig
    )

    diff_parts = [p for p in (commit_diff_stat, wt_diff_stat) if p]
    diff_stat = "\n".join(diff_parts)[:3000]

    lines: list[str] = []
    if new_commits:
        lines.append("**New commits created during execution:**")
        for c in new_commits[:10]:
            lines.append(f"- `{c}`")
    if touched:
        lines.append(f"**Files created/modified during execution ({len(touched)}):**")
        for fp in touched[:40]:
            lines.append(f"- `{fp}`")
        if len(touched) > 40:
            lines.append(f"- *(... và {len(touched) - 40} file khác)*")
    else:
        lines.append("**Files created/modified during execution:** *(Chưa ghi nhận thay đổi file mới so với baseline — hãy kiểm tra kỹ xem tác vụ chỉ chạy lệnh hay đã bỏ sót sửa code!)*")
    if diff_stat:
        lines.append(f"\n```text\n{diff_stat}\n```")
    if preexisting_dirty_count > 0:
        lines.append(
            f"*(Lưu ý: Repo đã có sẵn {preexisting_dirty_count} file uncommitted không liên quan từ trước phiên thực thi — KHÔNG coi chúng là lỗi của nhiệm vụ này.)*"
        )

    return {
        "is_git": True,
        "changed_files": touched,
        "new_commits": new_commits,
        "diff_stat": diff_stat,
        "preexisting_dirty_count": preexisting_dirty_count,
        "summary_markdown": "\n".join(lines),
    }


def build_execution_prompt(
    *,
    project_slug: str,
    feature_id: str | None,
    executor: dict[str, Any],
    compiled_prompt_context: str,
    user_goal: str,
    final_plan_text: str,
    permission_mode: str = "turbo",
) -> str:
    scope = f"project `{project_slug}`" + (f" (feature `{feature_id}`)" if feature_id else "")
    perm_note = (
        "Mode: FULL PERMISSIONS (Turbo / Full-Auto). You have full authority to read/edit/create files and run build, test, and verification commands autonomously without asking for intermediate confirmations."
        if permission_mode == "turbo"
        else "Mode: Workspace Auto Execution. Implement the plan and verify changes directly in the workspace."
    )
    sections = [
        "\n".join(
            [
                f"You are **{executor['name']}** acting as the **Selected Execution Agent** for {scope}.",
                "The Multi-Agent Planning Group reached **100% unanimous consensus** on the Final Consensus Plan below.",
                perm_note,
                "Follow all repository and storage guardrails strictly (e.g., WD_BLACK-only policy where applicable; never delete unrelated user changes).",
                "Reply in the SAME language as the user using concise, evidence-backed Markdown.",
            ]
        ),
        _GOVERNING_PRINCIPLES_BLOCK,
    ]
    if compiled_prompt_context:
        sections.append(f"## Compiled Project Context\n{compiled_prompt_context[:4000]}")
    sections.append(f"## Original User Goal\n{user_goal}")
    sections.append(f"## 100% Unanimous Final Consensus Plan (AUTHORITATIVE SPEC)\n{final_plan_text[:14000]}")
    sections.append(
        "\n".join(
            [
                "## Execution Instructions (Cycle 1)",
                "Execute the ENTIRE Final Consensus Plan end-to-end right now:",
                "1. Implement every agreed step cleanly in the actual codebase (no stubs, no TODO placeholders).",
                "2. Run the relevant tests, syntax/type checks, or verification commands to PROVE your implementation works.",
                "3. Fix any errors you discover before finishing your turn.",
                "4. End with a structured execution report:",
                "   - **Các thay đổi đã thực hiện** (exact file paths + concise summary of changes)",
                "   - **Kết quả kiểm thử / verify** (exact commands executed and pass/fail outputs)",
                "   - **Lưu ý / Rủi ro còn lại** (if any)",
                "An independent Critic/Reviewer agent will inspect your actual files and test results immediately after your turn.",
                "Do NOT include `[VERDICT: ...]` or `[REVIEW_VERDICT: ...]` tags.",
            ]
        )
    )
    return "\n\n".join(sections)


def build_execution_fix_prompt(
    *,
    project_slug: str,
    feature_id: str | None,
    executor: dict[str, Any],
    user_goal: str,
    final_plan_text: str,
    review_feedback: str,
    cycle: int,
    max_cycles: int,
    has_warm_session: bool,
    last_exec_summary: str = "",
) -> str:
    scope = f"project `{project_slug}`" + (f" (feature `{feature_id}`)" if feature_id else "")
    if has_warm_session:
        return "\n\n".join(
            [
                f"[SoftwareFactory Auto-Execute · Vòng sửa {cycle}/{max_cycles} · Full quyền (Turbo) · {scope}]",
                "Phản biện (Critic/Reviewer) vừa kiểm tra kết quả thực thi của bạn và yêu cầu chỉnh sửa trước khi nghiệm thu 100%.",
                f"## Danh sách vấn đề cần khắc phục từ Phản biện\n{review_feedback[:8000]}",
                "\n".join(
                    [
                        "## Yêu cầu thực thi tiếp",
                        "1. Khắc phục TRIỆT ĐỂ từng điểm Phản biện đã nêu trong mã nguồn thực tế.",
                        "2. Chạy lại toàn bộ test / kiểm chứng liên quan để chứng minh lỗi đã được xử lý và không gây hồi quy.",
                        "3. Báo cáo ngắn gọn từng mục đã sửa (file/dòng cụ thể) và kết quả chạy lệnh kiểm chứng.",
                        "Do NOT include `[VERDICT: ...]` or `[REVIEW_VERDICT: ...]` tags.",
                    ]
                ),
            ]
        )
    sections = [
        "\n".join(
            [
                f"You are **{executor['name']}** resuming **Full-Permission Execution (Turbo Mode)** for {scope} — Fix Cycle {cycle}/{max_cycles}.",
                "The independent Critic/Reviewer inspected the previous implementation and requested fixes.",
                "Fix every single item thoroughly, re-run verification commands/tests, and report exact fixes + proof.",
                "Reply in the SAME language as the user using concise Markdown. Do NOT include `[VERDICT: ...]` or `[REVIEW_VERDICT: ...]` tags.",
            ]
        ),
        f"## Original User Goal\n{user_goal}",
        f"## 100% Unanimous Final Consensus Plan\n{final_plan_text[:10000]}",
    ]
    if last_exec_summary:
        sections.append(f"## Previous Execution Report\n{last_exec_summary[:3500]}")
    sections.append(f"## Reviewer Feedback (MUST FIX ALL ITEMS)\n{review_feedback[:8000]}")
    return "\n\n".join(sections)


def build_exec_review_prompt(
    *,
    project_slug: str,
    feature_id: str | None,
    reviewer: dict[str, Any],
    executor: dict[str, Any],
    user_goal: str,
    final_plan_text: str,
    exec_report_text: str,
    workspace_evidence_md: str,
    cycle: int,
    max_cycles: int,
    prior_review_notes: list[str] | None = None,
    peer_pass_notes: list[str] | None = None,
) -> str:
    scope = f"project `{project_slug}`" + (f" (feature `{feature_id}`)" if feature_id else "")
    sections = [
        "\n".join(
            [
                f"You are **{reviewer['name']}** (role: `{reviewer['role']}`) acting as an **Independent Post-Execution Reviewer (Phản biện kiểm chứng)** for {scope} — Check Cycle {cycle}/{max_cycles}.",
                f"Your perspective: {reviewer.get('persona') or 'Verify implementation completeness, correctness, edge cases, and real test evidence.'}",
                f"Execution Agent whose work you are auditing: **{_participant_tag(executor)}**.",
                "Mode: STRICTLY READ-ONLY verification. Inspect the actual modified files in the workspace to verify claims against real code. DO NOT edit, create, or delete any files.",
                "Reply in the SAME language as the user using concise, high-signal Markdown.",
            ]
        ),
        _GOVERNING_PRINCIPLES_BLOCK,
        f"## Original User Goal\n{user_goal}",
        f"## 100% Unanimous Final Consensus Plan (Expected Deliverables)\n{final_plan_text[:10000]}",
        f"## Execution Agent Report (Cycle {cycle})\n{exec_report_text[:6000]}",
        f"## Ground-Truth Workspace Changes Since Execution Started\n{workspace_evidence_md}",
    ]
    if prior_review_notes:
        prior_block = "\n\n---\n\n".join(prior_review_notes[-2:])
        sections.append(
            f"## Prior Review Defects (Verify ALL Were Resolved)\n{prior_block[:4000]}"
        )
    if peer_pass_notes:
        peer_block = "\n\n".join(peer_pass_notes)
        sections.append(
            f"## Peer Reviewer Checks Already Completed This Cycle\n{peer_block[:3000]}"
        )
    sections.append(
        "\n".join(
            [
                f"## Your Audit Task (Cycle {cycle}/{max_cycles})",
                "Audit the ACTUAL implementation on disk against the Final Consensus Plan:",
                "1. **Đầy đủ phạm vi Plan**: Were all agreed requirements & steps genuinely implemented (no missing steps, no stubs)?",
                "2. **Đúng kỹ thuật & An toàn**: Inspect key changed files directly. Check for bugs, edge cases, regressions, broken contracts, syntax errors, or storage/security policy violations.",
                "3. **Kiểm chứng thực tế**: Verify that tests/checks actually passed and match the code changes.",
                "4. **Công tâm & Thực tế**: Ignore unrelated pre-existing uncommitted files and minor style preferences. Return `NEEDS_FIX` ONLY for real defects, missing plan items, failing/missing verification, or genuine risks.",
                "",
                "End your message on the FINAL line with EXACTLY ONE review verdict tag:",
                "- `[REVIEW_VERDICT: PASS]` — Implementation is **100% OK** (complete, correct, verified, ready to report to the user).",
                "- `[REVIEW_VERDICT: NEEDS_FIX]` — Concrete defect(s) or gap(s) remain; provide a numbered list with exact file paths and required fixes so the Execution Agent can immediately fix them.",
            ]
        )
    )
    return "\n\n".join(sections)


def _build_exec_report_markdown(
    *,
    verified_ok: bool,
    outcome_code: str,
    cycles_used: int,
    max_cycles: int,
    executor: dict[str, Any],
    reviewers: list[dict[str, Any]],
    last_exec_res: dict[str, Any] | None,
    last_review_results: list[dict[str, Any]],
    workspace_changes: dict[str, Any],
    error_detail: str = "",
) -> str:
    exec_tag = _participant_tag(executor)
    changed_files: list[str] = list(workspace_changes.get("changed_files") or [])
    new_commits: list[str] = list(workspace_changes.get("new_commits") or [])

    if verified_ok:
        header = "## ✅ Báo cáo nghiệm thu hoàn tất (100% OK)"
        status_line = (
            f"Kế hoạch đã đạt đồng thuận 100%, được **{exec_tag}** thực thi full quyền (Turbo) "
            f"và được đội phản biện kiểm chứng **OK 100%** sau **{cycles_used}/{max_cycles}** vòng."
        )
    elif outcome_code == "execution_failed":
        header = "## ⚠️ Báo cáo thực thi — Execution Agent gặp lỗi"
        status_line = (
            f"**{exec_tag}** gặp lỗi trong vòng thực thi **{cycles_used}/{max_cycles}**"
            + (f": `{error_detail}`" if error_detail else ".")
        )
    elif outcome_code == "review_failed":
        header = "## ⚠️ Báo cáo thực thi — Phản biện gặp lỗi kiểm chứng"
        status_line = (
            f"Thực thi đã chạy tới vòng **{cycles_used}/{max_cycles}**, nhưng agent phản biện gặp lỗi CLI "
            "nên **chưa thể xác nhận 100% OK**."
        )
    else:
        header = f"## ⚠️ Báo cáo thực thi — Chưa đạt 100% sau {cycles_used}/{max_cycles} vòng"
        status_line = (
            f"**{exec_tag}** đã thực thi và sửa qua tối đa **{cycles_used}/{max_cycles}** vòng, "
            "nhưng phản biện vẫn còn yêu cầu chỉnh sửa. Xem chi tiết bên dưới để tiếp tục xử lý."
        )

    lines: list[str] = [header, "", status_line, ""]

    # Summary table
    lines.append("| Hạng mục | Chi tiết |")
    lines.append("|---|---|")
    lines.append(f"| **Trạng thái nghiệm thu** | {'✅ OK 100% (Đã xác minh)' if verified_ok else '⚠️ Chưa đạt 100%'} |")
    lines.append(f"| **Agent thực thi (Full quyền)** | {exec_tag} |")
    lines.append(f"| **Số vòng thực thi / kiểm tra** | {cycles_used} / {max_cycles} |")
    if last_review_results:
        rev_badges = ", ".join(
            f"{r['participant']['name']}: "
            + ("✅ PASS" if r.get("verdict") == REVIEW_VERDICT_PASS else ("❌ Lỗi" if not r.get("ok") else "↺ NEEDS_FIX"))
            for r in last_review_results
        )
        lines.append(f"| **Kết quả phản biện** | {rev_badges} |")
    elif reviewers:
        lines.append(f"| **Đội phản biện** | {', '.join(r['name'] for r in reviewers)} |")
    lines.append(f"| **File thay đổi ghi nhận** | {len(changed_files)} file" + (f" · {len(new_commits)} commit mới" if new_commits else "") + " |")
    lines.append("")

    if changed_files:
        lines.append("### 📁 Các file đã thay đổi trong phiên thực thi")
        for fp in changed_files[:25]:
            lines.append(f"- `{fp}`")
        if len(changed_files) > 25:
            lines.append(f"- *(... và {len(changed_files) - 25} file khác)*")
        lines.append("")

    if last_review_results:
        lines.append("### 🔍 Tóm tắt từ Phản biện")
        for r in last_review_results:
            rname = r["participant"]["name"]
            rmodel = r["participant"].get("model") or r["participant"]["adapter_id"]
            rv = r.get("verdict") or ("ERROR" if not r.get("ok") else "")
            excerpt = str(r.get("content") or "").strip()
            if len(excerpt) > 1200:
                excerpt = excerpt[:1200].rstrip() + "\n... *(xem đầy đủ ở thẻ phản biện phía trên)*"
            lines.append(f"**{rname}** (`{rmodel}` · `{rv}`):\n\n{excerpt}")
            lines.append("")

    if not verified_ok and last_exec_res and not last_exec_res.get("ok") and last_exec_res.get("content"):
        lines.append("### 🛠️ Chi tiết lỗi từ Execution Agent")
        lines.append(str(last_exec_res["content"])[:1200])
        lines.append("")

    return "\n".join(lines).strip()


def _default_stub_response(turn_ctx: dict[str, Any]) -> dict[str, Any]:
    p = turn_ctx["participant"]
    phase = turn_ctx["phase"]
    rnd = turn_ctx["round"]
    turn_idx = turn_ctx.get("turn_index", 0)
    slug = (turn_ctx.get("project") or {}).get("slug") or "project"
    model_lbl = p.get("model") or "cli-default"
    if phase == "opening":
        return {
            "ok": True,
            "reply": (
                f"### Đề xuất mở đầu từ {p['name']} (`{p['adapter_id']}` · `{model_lbl}`)\n\n"
                f"- **Nhu cầu người dùng**: Đáp ứng mục tiêu trên `{slug}` đơn giản, rõ ràng.\n"
                f"- **Logic kỹ thuật**: Tách rõ contract dữ liệu, triển khai theo vertical slice và giữ tương thích ngược.\n\n"
                f"[VERDICT: REVISE]"
            ),
            "model": p.get("model") or "",
        }
    if phase == "debate":
        # Stub converges cleanly: turn 1 critiques, subsequent turns agree
        if rnd == 1 and turn_idx == 1:
            return {
                "ok": True,
                "reply": (
                    f"### Phản biện từ {p['name']} (`{p['adapter_id']}` · `{model_lbl}`)\n\n"
                    f"- Đã đọc đề xuất của đồng đội. Cần bổ sung kiểm soát lỗi khi 1 agent fail và lưu metadata rõ ràng.\n\n"
                    f"[VERDICT: REVISE]"
                ),
                "model": p.get("model") or "",
            }
        return {
            "ok": True,
            "reply": (
                f"### Phản hồi từ {p['name']} (`{p['adapter_id']}` · `{model_lbl}`)\n\n"
                f"- Phương án sau chỉnh sửa đã đáp ứng đủ cả nhu cầu người dùng lẫn logic kỹ thuật. Tôi đồng thuận chốt plan.\n\n"
                f"[VERDICT: AGREE]"
            ),
            "model": p.get("model") or "",
        }
    if phase == "clarification":
        return {
            "ok": True,
            "reply": (
                f"## Cần làm rõ nhu cầu của bạn trước khi chốt Plan\n\n"
                f"1. **Điểm đã thống nhất**: Kiến trúc lõi trên `{slug}`.\n"
                f"2. **Phương án cân bằng về logic**: Phương án A (tối giản) vs Phương án B (mở rộng).\n"
                f"3. **Câu hỏi**: Bạn ưu tiên triển khai nhanh gọn hay tối ưu mở rộng dài hạn?"
            ),
            "model": p.get("model") or "",
        }
    if phase == "execution":
        return {
            "ok": True,
            "reply": (
                f"### ⚡ Kết quả thực thi Vòng {rnd} từ {p['name']} (`{p['adapter_id']}` · `{model_lbl}` · Full quyền)\n\n"
                f"- **Các thay đổi đã thực hiện**: Triển khai đầy đủ các bước trong Final Consensus Plan cho `{slug}`.\n"
                f"- **Kết quả kiểm thử**: Toàn bộ test pass 100%."
            ),
            "model": p.get("model") or "",
        }
    if phase == "exec_review":
        return {
            "ok": True,
            "reply": (
                f"### 🔍 Kiểm chứng sau thực thi (Vòng {rnd}) từ {p['name']} (`{p['adapter_id']}` · `{model_lbl}`)\n\n"
                f"- Đã đối chiếu mã nguồn và kết quả kiểm thử so với Final Consensus Plan trên `{slug}`.\n"
                f"- Toàn bộ hạng mục đạt yêu cầu, không phát hiện lỗi hồi quy.\n\n"
                f"[REVIEW_VERDICT: PASS]"
            ),
            "model": p.get("model") or "",
        }
    return {
        "ok": True,
        "reply": (
            f"## 1. Tóm tắt phương án chốt\n"
            f"Nhóm đã đạt đồng thuận và được tổng hợp bởi **{p['name']}** (`{p['adapter_id']}` · `{model_lbl}`) cho `{slug}`.\n\n"
            f"## 2. Tổng hợp phản biện & Quyết định chốt\n"
            f"| Vấn đề tranh luận | Quyết định chốt |\n|---|---|\n"
            f"| Xử lý lỗi & Tương thích ngược | Bổ sung fallback an toàn và giữ nguyên contract cũ |\n\n"
            f"## 3. Kế hoạch triển khai chi tiết\n"
            f"1. Cập nhật schema & contract.\n2. Triển khai service & API.\n3. Cập nhật UI & chạy test.\n\n"
            f"## 4. Checklist kiểm chứng\n"
            f"- Toàn bộ unit test pass 100%"
        ),
        "model": p.get("model") or "",
    }


def run_planning_discussion(
    *,
    chat_service: Any,
    conversation_id: str,
    content: str,
    planning_config: dict[str, Any] | None = None,
    feature_id: str | None = None,
    token_budget: int = 6000,
    agent_responder: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    execution_responder: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    cancel_event: threading.Event | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    governor: Any = None,
) -> dict[str, Any]:
    """Execute a sequential debate-until-consensus Planning Group Chat turn."""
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
    verified = chat_service.db.list_adapter_capabilities()

    effective_raw_cfg = planning_config if planning_config is not None else conv.get("planning_config")
    config = normalize_planning_config(
        effective_raw_cfg,
        verified_adapters=verified,
        allowed_adapters=policy.get("allowed_adapters") or None,
    )
    participants: list[dict[str, Any]] = config["participants"]
    max_rounds: int = int(config["max_rounds"])
    eff_feature_id = feature_id if feature_id is not None else conv.get("feature_id")

    turn_id = new_id("plan")
    lead = next((p for p in participants if p.get("is_lead")), participants[0])

    # Persist conversation mode & roster config so reopening the thread restores Planning Group Chat
    chat_service.update_conversation_planning_config(
        conversation_id,
        session_mode="planning",
        planning_config=config,
    )

    # Auto-title new conversations with default placeholder title
    cur_title = str(conv.get("title") or "").strip()
    if (
        not cur_title
        or cur_title in ("Project Agent Chat", "New Conversation", "Planning Group Chat")
        or cur_title.startswith("Engineering Thread")
    ):
        first_line = " ".join((content or "").strip().splitlines()[:1]).strip()
        if first_line:
            chat_service.rename_conversation(conversation_id, first_line[:68])

    # Persist human message first
    human_msg = chat_service.append_message(
        conversation_id=conversation_id,
        sender="human",
        content=content,
        adapter_id=lead["adapter_id"],
        model=lead["model"],
        metadata={
            "mode": "planning",
            "planning_turn_id": turn_id,
        },
    )

    # Compile shared project + conversation history ONCE (read-only, strictly budgeted)
    updated_detail = chat_service.get_conversation_detail(conversation_id)
    all_messages = updated_detail["messages"] if updated_detail else [human_msg]
    compiled = chat_service.compiler.compile_context(
        project_dir=proj["canonical_path"],
        project_slug=proj["slug"],
        feature_id=eff_feature_id,
        execution_profile="investigate",
        conversation_history=all_messages,
        token_budget=token_budget,
        custom_instructions=content,
    )
    prompt_ctx = str(compiled.get("prompt_context") or "").strip()

    # Post compact group header system message into thread
    roster_summary = " → ".join(_participant_tag(p) for p in participants)
    auto_exec_enabled = bool(config.get("auto_execute", False))
    executor_cfg: dict[str, Any] = dict(config.get("executor") or {})
    start_msg = chat_service.append_message(
        conversation_id=conversation_id,
        sender="system",
        content=(
            f"Nhóm Planning tuần tự ({len(participants)} agents · phản biện đến khi đồng thuận"
            + (
                f" → tự thực thi Full quyền bằng {executor_cfg.get('name') or executor_cfg.get('adapter_id')} & phản biện lại"
                if auto_exec_enabled
                else ""
            )
            + f"): {roster_summary}"
        ),
        adapter_id=lead["adapter_id"],
        metadata={
            "kind": "planning_start",
            "mode": "planning",
            "execution_mode": config.get("execution_mode", "sequential"),
            "stop_policy": "consensus",
            "planning_turn_id": turn_id,
            "participants": participants,
            "distinct_model_count": config["distinct_model_count"],
            "auto_execute": auto_exec_enabled,
            "executor": executor_cfg,
            "max_review_cycles": int(config.get("max_review_cycles") or DEFAULT_MAX_REVIEW_CYCLES),
        },
    )

    state_lock = threading.Lock()
    live_roster: list[dict[str, Any]] = list(participants)
    agent_states: dict[str, dict[str, Any]] = {
        p["id"]: {
            "id": p["id"],
            "name": p["name"],
            "role": p["role"],
            "adapter_id": p["adapter_id"],
            "model": p["model"],
            "is_lead": bool(p.get("is_lead")),
            "is_executor": bool(auto_exec_enabled and executor_cfg.get("participant_id") == p["id"]),
            "status": "queued",
            "verdict": "",
            "stage": "Chờ lượt",
            "duration_ms": 0,
        }
        for p in participants
    }
    posted_messages: list[dict[str, Any]] = [start_msg]
    messages_posted_count = 1
    recorded_adapters: set[str] = set()

    def _emit(event_type: str, extra: dict[str, Any] | None = None) -> None:
        if on_event is None:
            return
        with state_lock:
            status_snapshot = [dict(agent_states[p["id"]]) for p in live_roster if p["id"] in agent_states]
            posted_cnt = messages_posted_count
        payload = {
            "event": event_type,
            "planning_turn_id": turn_id,
            "participants_status": status_snapshot,
            "messages_posted": posted_cnt,
            **(extra or {}),
        }
        try:
            on_event(payload)
        except Exception:
            pass

    def _is_cancelled() -> bool:
        return bool(cancel_event is not None and cancel_event.is_set())

    def _record_adapter_usage(adapter_id: str) -> None:
        with state_lock:
            if adapter_id in recorded_adapters:
                return
            recorded_adapters.add(adapter_id)
        try:
            chat_service._upsert_adapter_session(
                conversation_id=conversation_id,
                adapter_id=adapter_id,
                native_session_id=new_id(f"plan_{adapter_id}"),
                context_digest=compiled["context_digest"],
                preserve_existing_session=True,
            )
        except Exception:
            pass

    participant_sessions: dict[str, str] = {}
    executor_session_id = ""
    participant_seen_indices: dict[str, set[int]] = {}

    def _invoke_one(
        participant: dict[str, Any],
        *,
        phase: str,
        round_num: int,
        turn_index: int,
        prompt_text: str,
        parse_verdict: bool = True,
        verdict_mode: str = "planning",
        is_opening_turn: bool = False,
        is_final_plan: bool = False,
        needs_user_input: bool = False,
        resume_session_id: str = "",
        readonly: bool = True,
        turn_execution_mode: str = "review",
        total_rounds_hint: int | None = None,
        extra_metadata: dict[str, Any] | None = None,
        responder_override: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        store_session_kind: str = "participant",
    ) -> dict[str, Any]:
        nonlocal messages_posted_count, executor_session_id
        pid = participant["id"]
        eff_total_rounds = total_rounds_hint if total_rounds_hint is not None else max_rounds
        phase_label = (
            "đề xuất mở đầu" if phase == "opening"
            else "đọc thảo luận & phản biện" if phase == "debate"
            else "tổng hợp câu hỏi làm rõ nhu cầu" if phase == "clarification"
            else "thực thi kế hoạch (Full quyền)" if phase == "execution"
            else "phản biện & kiểm chứng kết quả" if phase == "exec_review"
            else "chốt kế hoạch đồng thuận"
        )
        if _is_cancelled():
            with state_lock:
                if pid in agent_states:
                    agent_states[pid]["status"] = "cancelled"
                    agent_states[pid]["stage"] = "Đã dừng"
            return {
                "participant": participant,
                "phase": phase,
                "round": round_num,
                "ok": False,
                "cancelled": True,
                "verdict": "",
                "content": "",
                "message": None,
            }

        with state_lock:
            if pid in agent_states:
                agent_states[pid]["status"] = "running"
                agent_states[pid]["stage"] = f"Đang {phase_label}..."
        _emit(
            "agent_start",
            {
                "phase": phase,
                "round": round_num,
                "total_rounds": eff_total_rounds,
                "participant_id": pid,
                "stage": f"Vòng {round_num} · {participant['name']} đang {phase_label}...",
            },
        )

        started_mono = time.monotonic()

        def _agent_progress(prog: dict[str, Any]) -> None:
            st_txt = str(prog.get("stage") or "").strip()
            te = prog.get("tool_event") if isinstance(prog.get("tool_event"), dict) else None
            if not st_txt and te is not None:
                st_txt = str(te.get("label") or "").strip()
            if not st_txt and te is None:
                return
            should_emit = False
            with state_lock:
                if pid in agent_states and agent_states[pid]["status"] == "running":
                    if st_txt:
                        agent_states[pid]["stage"] = st_txt[:100]
                    should_emit = True
            if should_emit:
                ev_extra: dict[str, Any] = {
                    "phase": phase,
                    "round": round_num,
                    "total_rounds": eff_total_rounds,
                    "participant_id": pid,
                    "step": bool(prog.get("step")),
                    "stage": (
                        f"Vòng {round_num} · {participant['name']}: {st_txt[:100]}"
                        if st_txt
                        else f"Vòng {round_num} · {participant['name']} đang {phase_label}..."
                    ),
                }
                if te is not None:
                    ev_extra["tool_event"] = dict(te)
                _emit("agent_progress", ev_extra)

        session_slot = (
            f"exec:{pid}"
            if not readonly
            else (f"review:{pid}" if phase == "exec_review" else pid)
        )
        turn_ctx = {
            "conversation_id": conversation_id,
            "planning_turn_id": turn_id,
            "project": proj,
            "feature_id": eff_feature_id,
            "participant": participant,
            "adapter_id": participant["adapter_id"],
            "model": participant["model"],
            "phase": phase,
            "round": round_num,
            "turn_index": turn_index,
            "prompt": prompt_text,
            "session_id": resume_session_id,
            "session_slot": session_slot,
            "readonly": bool(readonly),
            "execution_mode": turn_execution_mode,
            "compiled_context": compiled,
            "cancel_event": cancel_event,
            "on_progress": _agent_progress,
        }

        chosen_responder = responder_override if responder_override is not None else agent_responder
        try:
            if chosen_responder is not None:
                resp = chosen_responder(turn_ctx)
            else:
                resp = _default_stub_response(turn_ctx)
        except Exception as exc:
            resp = {
                "ok": False,
                "error": str(exc),
                "reply": f"**⚠️ Lỗi từ {participant['name']} (`{participant['adapter_id']}`)**: `{exc}`",
                "model": participant["model"],
            }

        duration_ms = max(0, int((time.monotonic() - started_mono) * 1000))
        was_cancelled = bool(resp.get("cancelled")) or _is_cancelled()
        is_ok = bool(resp.get("ok", True)) and not was_cancelled
        used_model = str(resp.get("model") or participant["model"] or "").strip()
        returned_sid = str(resp.get("session_id") or "").strip()
        if is_ok and is_real_cli_session_id(returned_sid):
            with state_lock:
                if store_session_kind == "executor":
                    executor_session_id = returned_sid
                elif store_session_kind == "participant":
                    participant_sessions[pid] = returned_sid
        raw_reply = str(resp.get("reply") or "").strip()

        verdict = ""
        clean_reply = raw_reply
        if is_ok and parse_verdict:
            if verdict_mode == "review":
                verdict, clean_reply = parse_review_verdict(
                    raw_reply,
                    explicit_verdict=resp.get("verdict"),
                )
            else:
                verdict, clean_reply = parse_agent_verdict(
                    raw_reply,
                    explicit_verdict=resp.get("verdict"),
                    is_opening_turn=is_opening_turn,
                )

        if not clean_reply:
            clean_reply = (
                "⏹️ Đã dừng theo yêu cầu."
                if was_cancelled
                else f"({participant['name']} không trả về nội dung)"
            )

        status_str = "cancelled" if was_cancelled else ("ok" if is_ok else "error")

        msg: dict[str, Any] | None = None
        if not was_cancelled:
            _record_adapter_usage(participant["adapter_id"])
            msg_meta: dict[str, Any] = {
                "mode": "planning",
                "planning_turn_id": turn_id,
                "phase": phase,
                "round": round_num,
                "participant_id": pid,
                "agent_name": participant["name"],
                "agent_role": participant["role"],
                "is_lead": bool(participant.get("is_lead")),
                "verdict": verdict,
                "is_final_plan": bool(is_final_plan and is_ok),
                "needs_user_input": bool(needs_user_input and is_ok),
                "duration_ms": duration_ms,
                "status": status_str,
                "error": str(resp.get("error") or "")[:300] if not is_ok else "",
            }
            if not readonly:
                msg_meta["execution_mode"] = turn_execution_mode
                msg_meta["is_exec_turn"] = True
            if isinstance(resp.get("metadata"), dict):
                msg_meta.update(resp["metadata"])
            if extra_metadata:
                msg_meta.update(extra_metadata)
            msg = chat_service.append_message(
                conversation_id=conversation_id,
                sender="agent",
                content=clean_reply,
                adapter_id=participant["adapter_id"],
                model=used_model,
                metadata=msg_meta,
            )
            with state_lock:
                posted_messages.append(msg)
                messages_posted_count += 1

        with state_lock:
            if pid in agent_states:
                agent_states[pid]["status"] = "cancelled" if was_cancelled else ("done" if is_ok else "error")
                agent_states[pid]["verdict"] = verdict
                agent_states[pid]["duration_ms"] = duration_ms
                if used_model:
                    agent_states[pid]["model"] = used_model
                if was_cancelled:
                    agent_states[pid]["stage"] = "Đã dừng"
                elif not is_ok:
                    agent_states[pid]["stage"] = "Lỗi CLI"
                elif verdict == VERDICT_AGREE:
                    agent_states[pid]["stage"] = "Đồng thuận"
                elif verdict == VERDICT_NEED_USER_INPUT:
                    agent_states[pid]["stage"] = "Cần hỏi người dùng"
                elif verdict in (VERDICT_REVISE, "PROPOSAL"):
                    agent_states[pid]["stage"] = "Đã đề xuất / phản biện"
                elif verdict == REVIEW_VERDICT_PASS:
                    agent_states[pid]["stage"] = "OK 100%"
                elif verdict == REVIEW_VERDICT_NEEDS_FIX:
                    agent_states[pid]["stage"] = "Yêu cầu sửa thêm"
                elif phase == "execution":
                    agent_states[pid]["stage"] = "Đã thực thi"
                else:
                    agent_states[pid]["stage"] = "Hoàn tất"
                done_stage_label = agent_states[pid]["stage"]
            else:
                done_stage_label = "Hoàn tất"

        _emit(
            "agent_done",
            {
                "phase": phase,
                "round": round_num,
                "total_rounds": eff_total_rounds,
                "participant_id": pid,
                "status": status_str,
                "verdict": verdict,
                "duration_ms": duration_ms,
                "message_id": msg["id"] if msg else None,
                "stage": f"Vòng {round_num} · {participant['name']} hoàn tất ({done_stage_label})",
            },
        )
        return {
            "participant": {**participant, "model": used_model or participant["model"]},
            "phase": phase,
            "round": round_num,
            "ok": is_ok,
            "cancelled": was_cancelled,
            "verdict": verdict,
            "content": clean_reply,
            "duration_ms": duration_ms,
            "message": msg,
            "error": str(resp.get("error") or "") if not is_ok else "",
        }

    # ── Sequential Consensus Loop ──────────────────────────────────────────
    debate_entries: list[dict[str, Any]] = []
    healthy_participants: list[dict[str, Any]] = list(participants)
    failed_ids: set[str] = set()
    spoken_ids: set[str] = set()
    agreed_ids: set[str] = set()
    need_input_ids: set[str] = set()

    outcome = "max_rounds"  # "consensus" | "need_user_input" | "cancelled" | "failed" | "max_rounds"
    rounds_completed = 0
    global_turn_index = 0

    for rnd in range(1, max_rounds + 1):
        if _is_cancelled():
            outcome = "cancelled"
            break

        active_this_round = [p for p in healthy_participants if p["id"] not in failed_ids]
        if not active_this_round:
            outcome = "failed"
            break

        # If we're past Round 1 and fewer than 2 agents survived, no peer review is possible -> solo_fallback (NOT consensus!)
        if rnd > 1 and len(active_this_round) < 2:
            outcome = "solo_fallback"
            break

        round_had_revise = False
        _emit(
            "phase_start",
            {
                "phase": "opening" if rnd == 1 else "debate",
                "round": rnd,
                "total_rounds": max_rounds,
                "stage": (
                    f"Vòng 1 · Thảo luận ({len(active_this_round)} agents)..."
                    if rnd == 1
                    else f"Vòng {rnd} · Phản biện tiếp theo (tái dùng session)..."
                ),
            },
        )

        # Optional parallel fan-out for Round 1 when execution_mode == "parallel_opening",
        # strictly bounded by ResourceGovernor slots so 24GB RAM cap is never exceeded.
        if rnd == 1 and config.get("execution_mode") == "parallel_opening" and len(active_this_round) >= 2:
            from concurrent.futures import ThreadPoolExecutor
            from .contracts import ConcurrencyLimitError

            r1_prompts = {
                p["id"]: build_opening_prompt(
                    project_slug=proj["slug"],
                    feature_id=eff_feature_id,
                    participant=p,
                    all_participants=active_this_round,
                    compiled_prompt_context=prompt_ctx,
                    user_goal=content,
                )
                for p in active_this_round
            }
            eff_governor = governor if governor is not None else getattr(chat_service, "governor", None)
            if eff_governor is not None:
                try:
                    free_extra, _ = eff_governor.available_slots(kind="planning_turn", persist=False)
                except TypeError:
                    free_extra, _ = eff_governor.available_slots(persist=False)
                except Exception:
                    free_extra = 0
                # Parent planning job already holds 1 slot; allow at most 1 + free_extra parallel turns.
                max_workers = max(1, min(len(active_this_round), 1 + int(free_extra)))
            else:
                max_workers = len(active_this_round)

            parent_slot_lock = threading.Lock()

            def _invoke_governed(idx_in_round: int, participant_obj: dict[str, Any]) -> dict[str, Any]:
                if eff_governor is None or max_workers <= 1:
                    with parent_slot_lock:
                        return _invoke_one(
                            participant_obj,
                            phase="opening",
                            round_num=1,
                            turn_index=global_turn_index + idx_in_round,
                            prompt_text=r1_prompts[participant_obj["id"]],
                            parse_verdict=True,
                            is_opening_turn=True,
                        )
                # First try claiming the parent's already-held slot without blocking,
                # otherwise acquire an extra ResourceGovernor slot (or fall back to waiting on parent slot).
                if parent_slot_lock.acquire(blocking=False):
                    try:
                        return _invoke_one(
                            participant_obj,
                            phase="opening",
                            round_num=1,
                            turn_index=global_turn_index + idx_in_round,
                            prompt_text=r1_prompts[participant_obj["id"]],
                            parse_verdict=True,
                            is_opening_turn=True,
                        )
                    finally:
                        parent_slot_lock.release()
                extra_lease = None
                try:
                    extra_lease = eff_governor.try_acquire_slot(
                        "planning_turn",
                        f"{turn_id}_{participant_obj['id']}",
                        persist=False,
                    )
                except ConcurrencyLimitError:
                    extra_lease = None
                if extra_lease is not None:
                    try:
                        return _invoke_one(
                            participant_obj,
                            phase="opening",
                            round_num=1,
                            turn_index=global_turn_index + idx_in_round,
                            prompt_text=r1_prompts[participant_obj["id"]],
                            parse_verdict=True,
                            is_opening_turn=True,
                        )
                    finally:
                        eff_governor.release_slot(extra_lease["lease_id"])
                with parent_slot_lock:
                    return _invoke_one(
                        participant_obj,
                        phase="opening",
                        round_num=1,
                        turn_index=global_turn_index + idx_in_round,
                        prompt_text=r1_prompts[participant_obj["id"]],
                        parse_verdict=True,
                        is_opening_turn=True,
                    )

            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futs = [
                    (p, pool.submit(_invoke_governed, idx, p))
                    for idx, p in enumerate(active_this_round)
                ]
                global_turn_index += len(active_this_round)
                for p, fut in futs:
                    if _is_cancelled():
                        outcome = "cancelled"
                        for _p2, f2 in futs:
                            f2.cancel()
                        break
                    res = fut.result()
                    if res["cancelled"] or _is_cancelled():
                        outcome = "cancelled"
                        for _p2, f2 in futs:
                            f2.cancel()
                        break
                    if not res["ok"]:
                        failed_ids.add(p["id"])
                        continue
                    p["model"] = res["participant"]["model"]
                    my_idx = len(debate_entries)
                    debate_entries.append(res)
                    # Record ONLY this participant's own opening entry as seen,
                    # so in Round 2 every participant receives ALL peers' Round 1 proposals!
                    participant_seen_indices[p["id"]] = {my_idx}
                    spoken_ids.add(p["id"])
                    if res["verdict"] == VERDICT_NEED_USER_INPUT:
                        need_input_ids.add(p["id"])
                    else:
                        round_had_revise = True
            rounds_completed = 1
            if outcome in ("cancelled", "failed"):
                break
            surviving_ids = {x["id"] for x in healthy_participants if x["id"] not in failed_ids}
            if not surviving_ids or not debate_entries:
                outcome = "failed"
                break
            if len(surviving_ids) < 2:
                outcome = "solo_fallback"
                break
            if surviving_ids.issubset(need_input_ids) or (
                len(need_input_ids) >= 2 and len(need_input_ids) * 2 >= len(surviving_ids)
            ):
                outcome = "need_user_input"
                break
            continue

        for p in active_this_round:
            if _is_cancelled():
                outcome = "cancelled"
                break

            pid = p["id"]
            with state_lock:
                existing_p_sid = participant_sessions.get(pid, "")
            is_opening = len(debate_entries) == 0
            if is_opening:
                prompt_text = build_opening_prompt(
                    project_slug=proj["slug"],
                    feature_id=eff_feature_id,
                    participant=p,
                    all_participants=active_this_round,
                    compiled_prompt_context=prompt_ctx,
                    user_goal=content,
                )
                turn_phase = "opening"
                resume_sid_for_turn = ""
            elif existing_p_sid and pid in participant_seen_indices:
                # Token-efficient delta turn: agent already has full context in its warm CLI session!
                seen_set = participant_seen_indices[pid]
                new_peer_entries = [
                    entry for idx, entry in enumerate(debate_entries) if idx not in seen_set
                ]
                delta_transcript = _format_transcript(new_peer_entries, max_total_chars=7000)
                prompt_text = "\n\n".join([
                    f"[SoftwareFactory Planning · Vòng {rnd}/{max_rounds} · Tiếp tục phiên của {_participant_tag(p)}]",
                    f"## Ý kiến mới từ đồng đội kể từ lượt trước của bạn\n{delta_transcript}",
                    "Hãy đối chiếu bằng 2 nguyên tắc (Nhu cầu người dùng + Logic kỹ thuật), không đọc lại toàn bộ repo nếu không cần thiết, "
                    "và kết thúc bằng ĐÚNG 1 dòng cuối: `[VERDICT: AGREE]`, `[VERDICT: REVISE]`, hoặc `[VERDICT: NEED_USER_INPUT]`.",
                ])
                turn_phase = "debate"
                resume_sid_for_turn = existing_p_sid
            else:
                prompt_text = build_sequential_turn_prompt(
                    project_slug=proj["slug"],
                    feature_id=eff_feature_id,
                    participant=p,
                    all_participants=active_this_round,
                    round_num=rnd,
                    max_rounds=max_rounds,
                    compiled_prompt_context=prompt_ctx,
                    user_goal=content,
                    prior_entries=debate_entries,
                )
                turn_phase = "debate"
                resume_sid_for_turn = ""

            res = _invoke_one(
                p,
                phase=turn_phase,
                round_num=rnd,
                turn_index=global_turn_index,
                prompt_text=prompt_text,
                parse_verdict=True,
                is_opening_turn=is_opening,
                resume_session_id=resume_sid_for_turn,
            )
            global_turn_index += 1

            if res["cancelled"] or _is_cancelled():
                outcome = "cancelled"
                break

            if not res["ok"]:
                failed_ids.add(p["id"])
                agreed_ids.discard(p["id"])
                need_input_ids.discard(p["id"])
                continue

            # Keep latest model name on healthy participant
            p["model"] = res["participant"]["model"]
            debate_entries.append(res)
            participant_seen_indices[pid] = set(range(len(debate_entries)))
            spoken_ids.add(p["id"])

            v = res["verdict"]
            if is_opening:
                if v == VERDICT_NEED_USER_INPUT:
                    agreed_ids.clear()
                    need_input_ids.add(p["id"])
                else:
                    # Opening speaker stands behind its own proposal; teammates still need to review
                    agreed_ids = {p["id"]}
                    need_input_ids.discard(p["id"])
            else:
                if v == VERDICT_AGREE:
                    agreed_ids.add(p["id"])
                    need_input_ids.discard(p["id"])
                elif v == VERDICT_NEED_USER_INPUT:
                    agreed_ids.discard(p["id"])
                    need_input_ids.add(p["id"])
                else:  # VERDICT_REVISE
                    round_had_revise = True
                    # This agent proposed a revision/objection; everyone else must evaluate it
                    agreed_ids = {p["id"]}
                    need_input_ids.discard(p["id"])

            # Check immediate stopping conditions once every surviving agent has spoken at least once
            surviving_ids = {x["id"] for x in healthy_participants if x["id"] not in failed_ids}
            if surviving_ids and surviving_ids.issubset(spoken_ids):
                # Require >= 2 surviving agents to declare genuine peer consensus (never false consensus with 1 survivor!)
                if len(surviving_ids) < 2:
                    outcome = "solo_fallback"
                    break
                if surviving_ids.issubset(agreed_ids):
                    outcome = "consensus"
                    break
                if surviving_ids.issubset(need_input_ids) or (
                    len(need_input_ids) >= 2 and len(need_input_ids) * 2 >= len(surviving_ids)
                ):
                    outcome = "need_user_input"
                    break

        rounds_completed = rnd
        if outcome in ("consensus", "need_user_input", "cancelled", "failed", "solo_fallback"):
            break

        surviving_ids = {x["id"] for x in healthy_participants if x["id"] not in failed_ids}
        if not surviving_ids or not debate_entries:
            outcome = "failed"
            break

        # End-of-round check for NEED_USER_INPUT:
        # Once round >= 2 (meaning teammates have had a chance to refute with logic),
        # if any agent still holds NEED_USER_INPUT and nobody posted REVISE this round, pause & ask user.
        if rnd >= 2 and need_input_ids and not round_had_revise and surviving_ids.issubset(spoken_ids):
            outcome = "need_user_input"
            break

    if outcome == "cancelled" or _is_cancelled():
        cancel_msg = chat_service.append_message(
            conversation_id=conversation_id,
            sender="system",
            content="⏹️ Đã dừng phiên thảo luận Planning theo yêu cầu.",
            adapter_id=lead["adapter_id"],
            metadata={"kind": "planning_cancelled", "mode": "planning", "planning_turn_id": turn_id},
        )
        posted_messages.append(cancel_msg)
        return {
            "ok": True,
            "route_mode": "planning",
            "outcome": "cancelled",
            "cancelled": True,
            "needs_user_input": False,
            "rounds_completed": rounds_completed,
            "planning_turn_id": turn_id,
            "config": config,
            "human_message": human_msg,
            "messages": posted_messages,
            "final_plan_message": None,
            "context_tokens_est": compiled["context_tokens_est"],
        }

    surviving_participants = [p for p in healthy_participants if p["id"] not in failed_ids]
    if not surviving_participants or not debate_entries:
        fail_msg = chat_service.append_message(
            conversation_id=conversation_id,
            sender="system",
            content="⚠️ Tất cả các agent đều gặp lỗi nên đã dừng phiên Planning. Hãy kiểm tra kết nối CLI tại mục AI CLI.",
            adapter_id=lead["adapter_id"],
            metadata={"kind": "planning_failed", "mode": "planning", "planning_turn_id": turn_id},
        )
        posted_messages.append(fail_msg)
        return {
            "ok": False,
            "route_mode": "planning",
            "outcome": "failed",
            "cancelled": False,
            "needs_user_input": False,
            "rounds_completed": rounds_completed,
            "planning_turn_id": turn_id,
            "config": config,
            "error": "All planning agents failed during discussion",
            "human_message": human_msg,
            "messages": posted_messages,
            "final_plan_message": None,
            "context_tokens_est": compiled["context_tokens_est"],
        }

    synthesizer = next(
        (p for p in surviving_participants if p["id"] == lead["id"]),
        surviving_participants[0],
    )

    # ── Outcome A: Pause & Clarify User Needs (Principle 1 Tie-Breaker) ───
    if outcome == "need_user_input":
        _emit(
            "phase_start",
            {
                "phase": "clarification",
                "round": rounds_completed,
                "total_rounds": max_rounds,
                "stage": f"Có phương án cân bằng về logic — {synthesizer['name']} đang tổng hợp câu hỏi làm rõ nhu cầu của bạn...",
            },
        )
        clar_prompt = build_clarification_prompt(
            project_slug=proj["slug"],
            feature_id=eff_feature_id,
            lead=synthesizer,
            compiled_prompt_context=prompt_ctx,
            user_goal=content,
            all_entries=debate_entries,
        )
        clar_res = _invoke_one(
            synthesizer,
            phase="clarification",
            round_num=rounds_completed,
            turn_index=global_turn_index,
            prompt_text=clar_prompt,
            parse_verdict=False,
            needs_user_input=True,
            resume_session_id=participant_sessions.get(synthesizer["id"], ""),
        )
        if clar_res["cancelled"] or _is_cancelled():
            cancel_msg = chat_service.append_message(
                conversation_id=conversation_id,
                sender="system",
                content="⏹️ Đã dừng phiên Planning theo yêu cầu.",
                adapter_id=synthesizer["adapter_id"],
                metadata={"kind": "planning_cancelled", "mode": "planning", "planning_turn_id": turn_id},
            )
            posted_messages.append(cancel_msg)
            return {
                "ok": True,
                "route_mode": "planning",
                "outcome": "cancelled",
                "cancelled": True,
                "needs_user_input": False,
                "rounds_completed": rounds_completed,
                "planning_turn_id": turn_id,
                "config": config,
                "human_message": human_msg,
                "messages": posted_messages,
                "final_plan_message": None,
                "context_tokens_est": compiled["context_tokens_est"],
            }

        return {
            "ok": bool(clar_res["ok"]),
            "route_mode": "planning",
            "outcome": "need_user_input",
            "cancelled": False,
            "needs_user_input": True,
            "rounds_completed": rounds_completed,
            "planning_turn_id": turn_id,
            "adapter_id": synthesizer["adapter_id"],
            "model": synthesizer["model"],
            "config": config,
            "human_message": human_msg,
            "agent_message": clar_res["message"],
            "final_plan_message": None,
            "clarification_message": clar_res["message"] if clar_res["ok"] else None,
            "messages": posted_messages,
            "context_tokens_est": compiled["context_tokens_est"],
            "work_item": None,
            "run": None,
        }

    # ── Outcome B: Final Consensus Plan Synthesis ──────────────────────────
    reached_consensus = outcome == "consensus"
    _emit(
        "phase_start",
        {
            "phase": "synthesis",
            "round": rounds_completed,
            "total_rounds": max_rounds,
            "stage": (
                f"Nhóm đã đạt đồng thuận sau {rounds_completed} vòng! {synthesizer['name']} đang chốt kế hoạch cuối cùng..."
                if reached_consensus
                else f"Hoàn tất {rounds_completed} vòng thảo luận — {synthesizer['name']} đang tổng hợp kế hoạch tốt nhất..."
            ),
        },
    )
    synth_prompt = build_synthesis_prompt(
        project_slug=proj["slug"],
        feature_id=eff_feature_id,
        lead=synthesizer,
        compiled_prompt_context=prompt_ctx,
        user_goal=content,
        all_entries=debate_entries,
        reached_consensus=reached_consensus,
    )
    synth_res = _invoke_one(
        synthesizer,
        phase="synthesis",
        round_num=rounds_completed,
        turn_index=global_turn_index,
        prompt_text=synth_prompt,
        parse_verdict=False,
        is_final_plan=True,
        resume_session_id=participant_sessions.get(synthesizer["id"], ""),
    )

    if synth_res["cancelled"] or _is_cancelled():
        cancel_msg = chat_service.append_message(
            conversation_id=conversation_id,
            sender="system",
            content="⏹️ Đã dừng phiên Planning trước khi hoàn tất tổng hợp kế hoạch.",
            adapter_id=synthesizer["adapter_id"],
            metadata={"kind": "planning_cancelled", "mode": "planning", "planning_turn_id": turn_id},
        )
        posted_messages.append(cancel_msg)
        return {
            "ok": True,
            "route_mode": "planning",
            "outcome": "cancelled",
            "cancelled": True,
            "needs_user_input": False,
            "rounds_completed": rounds_completed,
            "planning_turn_id": turn_id,
            "config": config,
            "human_message": human_msg,
            "messages": posted_messages,
            "final_plan_message": None,
            "context_tokens_est": compiled["context_tokens_est"],
        }

    global_turn_index += 1

    if not auto_exec_enabled:
        return {
            "ok": bool(synth_res["ok"]),
            "route_mode": "planning",
            "outcome": outcome,
            "reached_consensus": reached_consensus,
            "cancelled": False,
            "needs_user_input": False,
            "rounds_completed": rounds_completed,
            "planning_turn_id": turn_id,
            "adapter_id": synthesizer["adapter_id"],
            "model": synthesizer["model"],
            "config": config,
            "human_message": human_msg,
            "agent_message": synth_res["message"],
            "final_plan_message": synth_res["message"] if synth_res["ok"] else None,
            "messages": posted_messages,
            "context_tokens_est": compiled["context_tokens_est"],
            "work_item": None,
            "run": None,
        }

    # ── Outcome C: Post-Consensus Auto-Execution (Full Permissions) + Critic Review Loop ──
    max_review_cycles = int(config.get("max_review_cycles") or DEFAULT_MAX_REVIEW_CYCLES)
    perm_mode = str(config.get("executor_permission_mode") or "turbo")
    unanimous_100_consensus = bool(reached_consensus and len(failed_ids) == 0 and synth_res["ok"])

    if not unanimous_100_consensus:
        if not synth_res["ok"]:
            skip_reason = "Tổng hợp Final Consensus Plan gặp lỗi CLI — tạm dừng trước bước tự động thực thi."
        elif failed_ids:
            skip_reason = (
                f"Có {len(failed_ids)} agent gặp lỗi trong phiên Planning nên chưa đạt đồng thuận 100% "
                "toàn bộ thành viên — tạm dừng trước bước tự động thực thi để bạn kiểm tra."
            )
        else:
            skip_reason = (
                f"Nhóm chưa đạt đồng thuận 100% sau {rounds_completed} vòng thảo luận — "
                "tạm dừng trước bước tự động thực thi để bạn xác nhận."
            )
        skip_msg = chat_service.append_message(
            conversation_id=conversation_id,
            sender="system",
            content=f"⏸️ {skip_reason}",
            adapter_id=synthesizer["adapter_id"],
            metadata={
                "kind": "planning_exec_skipped",
                "mode": "planning",
                "planning_turn_id": turn_id,
                "reason": skip_reason,
                "outcome": outcome,
            },
        )
        with state_lock:
            posted_messages.append(skip_msg)
            messages_posted_count += 1
        _emit(
            "phase_start",
            {
                "phase": "synthesis",
                "round": rounds_completed,
                "total_rounds": max_rounds,
                "stage": skip_reason,
            },
        )
        return {
            "ok": bool(synth_res["ok"]),
            "route_mode": "planning",
            "outcome": outcome,
            "reached_consensus": reached_consensus,
            "verified_ok": False,
            "execution_cycles": 0,
            "cancelled": False,
            "needs_user_input": False,
            "rounds_completed": rounds_completed,
            "planning_turn_id": turn_id,
            "adapter_id": synthesizer["adapter_id"],
            "model": synthesizer["model"],
            "config": config,
            "human_message": human_msg,
            "agent_message": synth_res["message"],
            "final_plan_message": synth_res["message"] if synth_res["ok"] else None,
            "exec_report_message": None,
            "execution_summary": {
                "ran": False,
                "verified_ok": False,
                "cycles": 0,
                "max_cycles": max_review_cycles,
                "executor": executor_cfg,
                "reviewers": [],
                "changed_files": [],
                "skipped_reason": skip_reason,
            },
            "messages": posted_messages,
            "context_tokens_est": compiled["context_tokens_est"],
            "work_item": None,
            "run": None,
        }

    # Resolve Execution Agent participant & independent Reviewers (Critic first)
    exec_pid = str(executor_cfg.get("participant_id") or "").strip()
    matched_exec_p = next((p for p in surviving_participants if p["id"] == exec_pid), None) if exec_pid else None
    if matched_exec_p is not None:
        exec_participant = {
            **matched_exec_p,
            "is_executor": True,
        }
    else:
        exec_participant = {
            "id": "executor",
            "name": str(executor_cfg.get("name") or "Executor"),
            "role": "executor",
            "persona": "Full-permission implementation and verification agent.",
            "adapter_id": str(executor_cfg.get("adapter_id") or synthesizer["adapter_id"]),
            "model": str(executor_cfg.get("model") or ""),
            "is_lead": False,
            "is_executor": True,
        }
        with state_lock:
            live_roster.append(exec_participant)
            agent_states[exec_participant["id"]] = {
                "id": exec_participant["id"],
                "name": exec_participant["name"],
                "role": "executor",
                "adapter_id": exec_participant["adapter_id"],
                "model": exec_participant["model"],
                "is_lead": False,
                "is_executor": True,
                "status": "queued",
                "verdict": "",
                "stage": "Chuẩn bị thực thi (Full quyền)",
                "duration_ms": 0,
            }

    reviewers = _select_reviewers(surviving_participants, executor_cfg)
    ws_baseline = _capture_workspace_baseline(proj["canonical_path"])
    final_plan_text = str(synth_res.get("content") or "")

    exec_start_msg = chat_service.append_message(
        conversation_id=conversation_id,
        sender="system",
        content=(
            f"⚡ Đạt đồng thuận 100% — Tự động chuyển sang thực thi Full quyền ({perm_mode.upper()}) "
            f"bằng {_participant_tag(exec_participant)}, sau đó {', '.join(r['name'] for r in reviewers)} "
            f"phản biện kiểm tra lại (tối đa {max_review_cycles} vòng)."
        ),
        adapter_id=exec_participant["adapter_id"],
        model=exec_participant["model"],
        metadata={
            "kind": "planning_exec_start",
            "mode": "planning",
            "planning_turn_id": turn_id,
            "permission_mode": perm_mode,
            "executor": {
                "id": exec_participant["id"],
                "name": exec_participant["name"],
                "role": exec_participant["role"],
                "adapter_id": exec_participant["adapter_id"],
                "model": exec_participant["model"],
            },
            "reviewers": [
                {
                    "id": r["id"],
                    "name": r["name"],
                    "role": r["role"],
                    "adapter_id": r["adapter_id"],
                    "model": r["model"],
                }
                for r in reviewers
            ],
            "max_review_cycles": max_review_cycles,
        },
    )
    with state_lock:
        posted_messages.append(exec_start_msg)
        messages_posted_count += 1

    final_exec_outcome = "executed_needs_fix"
    verified_ok = False
    cycles_used = 0
    last_exec_res: dict[str, Any] | None = None
    last_review_results: list[dict[str, Any]] = []
    last_ws_changes: dict[str, Any] = _collect_workspace_changes(proj["canonical_path"], ws_baseline)
    prior_review_notes: list[str] = []
    last_feedback = ""
    exec_error_detail = ""
    was_exec_cancelled = False

    for cycle in range(1, max_review_cycles + 1):
        if _is_cancelled():
            was_exec_cancelled = True
            break

        cycles_used = cycle
        with state_lock:
            for st_pid, st_obj in agent_states.items():
                if st_pid == exec_participant["id"]:
                    st_obj["status"] = "queued"
                    st_obj["verdict"] = ""
                    st_obj["stage"] = f"Chuẩn bị thực thi Vòng {cycle}/{max_review_cycles}..."
                elif any(r["id"] == st_pid for r in reviewers):
                    st_obj["status"] = "queued"
                    st_obj["verdict"] = ""
                    st_obj["stage"] = "Chờ phản biện kiểm tra"

        _emit(
            "phase_start",
            {
                "phase": "execution",
                "round": cycle,
                "total_rounds": max_review_cycles,
                "executor": {
                    "id": exec_participant["id"],
                    "name": exec_participant["name"],
                    "adapter_id": exec_participant["adapter_id"],
                    "model": exec_participant["model"],
                },
                "stage": (
                    f"⚡ Vòng {cycle}/{max_review_cycles} · {exec_participant['name']} đang tự động thực thi (Full quyền)..."
                    if cycle == 1
                    else f"⚡ Vòng sửa {cycle}/{max_review_cycles} · {exec_participant['name']} đang khắc phục theo phản biện..."
                ),
            },
        )

        if cycle == 1:
            exec_prompt = build_execution_prompt(
                project_slug=proj["slug"],
                feature_id=eff_feature_id,
                executor=exec_participant,
                compiled_prompt_context=prompt_ctx,
                user_goal=content,
                final_plan_text=final_plan_text,
                permission_mode=perm_mode,
            )
            exec_resume_sid = ""
        else:
            exec_resume_sid = executor_session_id
            exec_prompt = build_execution_fix_prompt(
                project_slug=proj["slug"],
                feature_id=eff_feature_id,
                executor=exec_participant,
                user_goal=content,
                final_plan_text=final_plan_text,
                review_feedback=last_feedback,
                cycle=cycle,
                max_cycles=max_review_cycles,
                has_warm_session=bool(exec_resume_sid),
                last_exec_summary=str((last_exec_res or {}).get("content") or ""),
            )

        exec_res = _invoke_one(
            exec_participant,
            phase="execution",
            round_num=cycle,
            turn_index=global_turn_index,
            prompt_text=exec_prompt,
            parse_verdict=False,
            resume_session_id=exec_resume_sid,
            readonly=False,
            turn_execution_mode=perm_mode,
            total_rounds_hint=max_review_cycles,
            responder_override=execution_responder,
            store_session_kind="executor",
            extra_metadata={
                "exec_cycle": cycle,
                "max_review_cycles": max_review_cycles,
                "permission_mode": perm_mode,
            },
        )
        global_turn_index += 1
        last_exec_res = exec_res

        if exec_res["cancelled"] or _is_cancelled():
            was_exec_cancelled = True
            break

        exec_participant["model"] = exec_res["participant"]["model"]
        last_ws_changes = _collect_workspace_changes(proj["canonical_path"], ws_baseline)

        if not exec_res["ok"]:
            final_exec_outcome = "execution_failed"
            exec_error_detail = str(exec_res.get("error") or "Execution agent failed")
            verified_ok = False
            break

        # ── Independent Post-Execution Critic / Peer Review ────────────────
        _emit(
            "phase_start",
            {
                "phase": "exec_review",
                "round": cycle,
                "total_rounds": max_review_cycles,
                "stage": f"🔍 Vòng {cycle}/{max_review_cycles} · Phản biện đang kiểm tra kết quả thực thi...",
            },
        )
        cycle_review_results: list[dict[str, Any]] = []
        peer_pass_notes: list[str] = []
        cycle_needs_fix = False
        review_had_error = False
        cycle_feedback_parts: list[str] = []

        for rev in reviewers:
            if _is_cancelled():
                was_exec_cancelled = True
                break
            rev_prompt = build_exec_review_prompt(
                project_slug=proj["slug"],
                feature_id=eff_feature_id,
                reviewer=rev,
                executor=exec_participant,
                user_goal=content,
                final_plan_text=final_plan_text,
                exec_report_text=str(exec_res.get("content") or ""),
                workspace_evidence_md=str(last_ws_changes.get("summary_markdown") or ""),
                cycle=cycle,
                max_cycles=max_review_cycles,
                prior_review_notes=prior_review_notes,
                peer_pass_notes=peer_pass_notes,
            )
            rev_res = _invoke_one(
                rev,
                phase="exec_review",
                round_num=cycle,
                turn_index=global_turn_index,
                prompt_text=rev_prompt,
                parse_verdict=True,
                verdict_mode="review",
                resume_session_id="",
                readonly=True,
                turn_execution_mode="review",
                total_rounds_hint=max_review_cycles,
                store_session_kind="none",
                extra_metadata={
                    "exec_cycle": cycle,
                    "max_review_cycles": max_review_cycles,
                },
            )
            global_turn_index += 1
            if rev_res["cancelled"] or _is_cancelled():
                was_exec_cancelled = True
                break

            rev["model"] = rev_res["participant"]["model"]
            cycle_review_results.append(rev_res)

            if not rev_res["ok"]:
                review_had_error = True
                continue
            if rev_res["verdict"] == REVIEW_VERDICT_NEEDS_FIX:
                cycle_needs_fix = True
                cycle_feedback_parts.append(
                    f"### Phản biện từ {rev['name']} ({rev['role']} · Vòng {cycle})\n{rev_res['content']}"
                )
                # Short-circuit remaining reviewers immediately so Execution Agent can fix right away
                break
            # Reviewer confirmed PASS
            peer_pass_notes.append(
                f"- **{rev['name']}** (`{rev['role']}`): Đã kiểm tra và xác nhận `PASS`."
            )

        last_review_results = cycle_review_results
        if was_exec_cancelled:
            break

        if (
            not cycle_needs_fix
            and not review_had_error
            and len(cycle_review_results) == len(reviewers)
            and all(r.get("ok") and r.get("verdict") == REVIEW_VERDICT_PASS for r in cycle_review_results)
        ):
            verified_ok = True
            final_exec_outcome = "executed_verified"
            break

        if cycle_needs_fix:
            last_feedback = "\n\n".join(cycle_feedback_parts)
            prior_review_notes.append(last_feedback)
            if cycle < max_review_cycles:
                retry_msg = chat_service.append_message(
                    conversation_id=conversation_id,
                    sender="system",
                    content=(
                        f"↺ Phản biện chưa duyệt 100% ở Vòng {cycle}/{max_review_cycles} — "
                        f"chuyển lại cho {exec_participant['name']} tiếp tục sửa (Vòng {cycle + 1}/{max_review_cycles})..."
                    ),
                    adapter_id=exec_participant["adapter_id"],
                    model=exec_participant["model"],
                    metadata={
                        "kind": "planning_exec_retry",
                        "mode": "planning",
                        "planning_turn_id": turn_id,
                        "cycle": cycle,
                        "next_cycle": cycle + 1,
                        "max_review_cycles": max_review_cycles,
                    },
                )
                with state_lock:
                    posted_messages.append(retry_msg)
                    messages_posted_count += 1
                _emit(
                    "phase_start",
                    {
                        "phase": "execution",
                        "round": cycle + 1,
                        "total_rounds": max_review_cycles,
                        "stage": f"↺ Phản biện yêu cầu sửa — chuẩn bị Vòng {cycle + 1}/{max_review_cycles}...",
                    },
                )
                continue
            final_exec_outcome = "executed_needs_fix"
            verified_ok = False
            break

        # Review encountered CLI error(s) and no reviewer produced NEEDS_FIX -> fail closed
        final_exec_outcome = "review_failed"
        verified_ok = False
        break

    if was_exec_cancelled or _is_cancelled():
        cancel_msg = chat_service.append_message(
            conversation_id=conversation_id,
            sender="system",
            content="⏹️ Đã dừng chu trình tự động thực thi & phản biện theo yêu cầu.",
            adapter_id=exec_participant["adapter_id"],
            metadata={"kind": "planning_cancelled", "mode": "planning", "planning_turn_id": turn_id},
        )
        with state_lock:
            posted_messages.append(cancel_msg)
            messages_posted_count += 1
        return {
            "ok": True,
            "route_mode": "planning",
            "outcome": "cancelled",
            "reached_consensus": True,
            "verified_ok": False,
            "execution_cycles": cycles_used,
            "cancelled": True,
            "needs_user_input": False,
            "rounds_completed": rounds_completed,
            "planning_turn_id": turn_id,
            "config": config,
            "human_message": human_msg,
            "final_plan_message": synth_res["message"] if synth_res["ok"] else None,
            "exec_report_message": None,
            "messages": posted_messages,
            "context_tokens_est": compiled["context_tokens_est"],
        }

    # ── Final Verification / Escalation Report Card ────────────────────────
    reporter = reviewers[0] if reviewers else synthesizer
    _emit(
        "phase_start",
        {
            "phase": "exec_report",
            "round": cycles_used,
            "total_rounds": max_review_cycles,
            "stage": (
                f"✅ Phản biện xác nhận OK 100% sau {cycles_used} vòng — đang xuất báo cáo nghiệm thu..."
                if verified_ok
                else f"⚠️ Xuất báo cáo tổng kết sau {cycles_used}/{max_review_cycles} vòng thực thi..."
            ),
        },
    )
    report_md = _build_exec_report_markdown(
        verified_ok=verified_ok,
        outcome_code=final_exec_outcome,
        cycles_used=cycles_used,
        max_cycles=max_review_cycles,
        executor=exec_participant,
        reviewers=reviewers,
        last_exec_res=last_exec_res,
        last_review_results=last_review_results,
        workspace_changes=last_ws_changes,
        error_detail=exec_error_detail,
    )
    report_msg = chat_service.append_message(
        conversation_id=conversation_id,
        sender="agent",
        content=report_md,
        adapter_id=reporter["adapter_id"],
        model=reporter.get("model") or "",
        metadata={
            "mode": "planning",
            "planning_turn_id": turn_id,
            "phase": "exec_report",
            "round": cycles_used,
            "participant_id": reporter["id"],
            "agent_name": reporter["name"],
            "agent_role": reporter["role"],
            "is_exec_report": True,
            "verified_ok": verified_ok,
            "exec_outcome": final_exec_outcome,
            "execution_cycles": cycles_used,
            "max_review_cycles": max_review_cycles,
            "permission_mode": perm_mode,
            "executor": {
                "id": exec_participant["id"],
                "name": exec_participant["name"],
                "adapter_id": exec_participant["adapter_id"],
                "model": exec_participant["model"],
            },
            "changed_files": list(last_ws_changes.get("changed_files") or []),
            "remaining_feedback": last_feedback[:4000] if not verified_ok else "",
            "status": "ok" if (verified_ok or final_exec_outcome == "executed_needs_fix") else "error",
            "error": exec_error_detail[:300] if final_exec_outcome == "execution_failed" else "",
        },
    )
    with state_lock:
        posted_messages.append(report_msg)
        messages_posted_count += 1
    _emit(
        "agent_done",
        {
            "phase": "exec_report",
            "round": cycles_used,
            "total_rounds": max_review_cycles,
            "participant_id": reporter["id"],
            "status": "ok" if verified_ok else "error",
            "verdict": REVIEW_VERDICT_PASS if verified_ok else REVIEW_VERDICT_NEEDS_FIX,
            "message_id": report_msg["id"],
            "stage": (
                f"✅ Hoàn tất thực thi & nghiệm thu 100% OK ({cycles_used} vòng)"
                if verified_ok
                else f"⚠️ Kết thúc sau {cycles_used}/{max_review_cycles} vòng ({final_exec_outcome})"
            ),
        },
    )

    overall_ok = final_exec_outcome in ("executed_verified", "executed_needs_fix")
    return {
        "ok": overall_ok,
        "route_mode": "planning",
        "outcome": final_exec_outcome,
        "reached_consensus": True,
        "verified_ok": verified_ok,
        "execution_cycles": cycles_used,
        "cancelled": False,
        "needs_user_input": False,
        "rounds_completed": rounds_completed,
        "planning_turn_id": turn_id,
        "adapter_id": exec_participant["adapter_id"],
        "model": exec_participant["model"],
        "config": config,
        "error": exec_error_detail if not overall_ok else "",
        "human_message": human_msg,
        "agent_message": report_msg,
        "final_plan_message": synth_res["message"] if synth_res["ok"] else None,
        "exec_report_message": report_msg,
        "execution_summary": {
            "ran": True,
            "verified_ok": verified_ok,
            "outcome": final_exec_outcome,
            "cycles": cycles_used,
            "max_cycles": max_review_cycles,
            "permission_mode": perm_mode,
            "executor": {
                "id": exec_participant["id"],
                "name": exec_participant["name"],
                "adapter_id": exec_participant["adapter_id"],
                "model": exec_participant["model"],
            },
            "reviewers": [
                {
                    "id": r["id"],
                    "name": r["name"],
                    "role": r["role"],
                    "adapter_id": r["adapter_id"],
                    "model": r["model"],
                }
                for r in reviewers
            ],
            "changed_files": list(last_ws_changes.get("changed_files") or []),
            "skipped_reason": "",
        },
        "messages": posted_messages,
        "context_tokens_est": compiled["context_tokens_est"],
        "work_item": None,
        "run": None,
    }
