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

import re
import threading
import time
from typing import Any, Callable

from .contracts import is_real_cli_session_id, new_id

MIN_PLANNING_AGENTS = 2
MAX_PLANNING_AGENTS = 3
MAX_CONSENSUS_ROUNDS = 5  # Internal safety guardrail so stubborn models never loop infinitely

VERDICT_AGREE = "AGREE"
VERDICT_REVISE = "REVISE"
VERDICT_NEED_USER_INPUT = "NEED_USER_INPUT"
VALID_VERDICTS = frozenset({VERDICT_AGREE, VERDICT_REVISE, VERDICT_NEED_USER_INPUT})

_VERDICT_RE = re.compile(
    r"(?im)^[ \t>*-]*[`*_]*\[?\s*VERDICT\s*:\s*(AGREE|REVISE|NEED_USER_INPUT)\s*\]?[`*_]*[ \t]*$"
)
_VERDICT_INLINE_RE = re.compile(
    r"(?i)\[?\s*VERDICT\s*:\s*(AGREE|REVISE|NEED_USER_INPUT)\s*\]?"
)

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

    distinct_pairs = {(p["adapter_id"], p["model"]) for p in normalized}
    return {
        "participants": normalized,
        "execution_mode": exec_mode,
        "stop_policy": "consensus",
        "max_rounds": max_rounds,
        "distinct_model_count": len(distinct_pairs),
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
    start_msg = chat_service.append_message(
        conversation_id=conversation_id,
        sender="system",
        content=(
            f"Nhóm Planning tuần tự ({len(participants)} agents · phản biện đến khi đồng thuận): "
            f"{roster_summary}"
        ),
        adapter_id=lead["adapter_id"],
        metadata={
            "kind": "planning_start",
            "mode": "planning",
            "execution_mode": "sequential",
            "stop_policy": "consensus",
            "planning_turn_id": turn_id,
            "participants": participants,
            "distinct_model_count": config["distinct_model_count"],
        },
    )

    agent_states: dict[str, dict[str, Any]] = {
        p["id"]: {
            "id": p["id"],
            "name": p["name"],
            "role": p["role"],
            "adapter_id": p["adapter_id"],
            "model": p["model"],
            "is_lead": bool(p.get("is_lead")),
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
        payload = {
            "event": event_type,
            "planning_turn_id": turn_id,
            "participants_status": [dict(agent_states[p["id"]]) for p in participants],
            "messages_posted": messages_posted_count,
            **(extra or {}),
        }
        try:
            on_event(payload)
        except Exception:
            pass

    def _is_cancelled() -> bool:
        return bool(cancel_event is not None and cancel_event.is_set())

    def _record_adapter_usage(adapter_id: str) -> None:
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
    participant_seen_idx: dict[str, int] = {}

    def _invoke_one(
        participant: dict[str, Any],
        *,
        phase: str,
        round_num: int,
        turn_index: int,
        prompt_text: str,
        parse_verdict: bool = True,
        is_opening_turn: bool = False,
        is_final_plan: bool = False,
        needs_user_input: bool = False,
        resume_session_id: str = "",
    ) -> dict[str, Any]:
        nonlocal messages_posted_count
        pid = participant["id"]
        phase_label = (
            "đề xuất mở đầu" if phase == "opening"
            else "đọc thảo luận & phản biện" if phase == "debate"
            else "tổng hợp câu hỏi làm rõ nhu cầu" if phase == "clarification"
            else "chốt kế hoạch đồng thuận"
        )
        if _is_cancelled():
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

        agent_states[pid]["status"] = "running"
        agent_states[pid]["stage"] = f"Đang {phase_label}..."
        _emit(
            "agent_start",
            {
                "phase": phase,
                "round": round_num,
                "total_rounds": max_rounds,
                "participant_id": pid,
                "stage": f"Vòng {round_num} · {participant['name']} đang {phase_label}...",
            },
        )

        started_mono = time.monotonic()

        def _agent_progress(prog: dict[str, Any]) -> None:
            st_txt = str(prog.get("stage") or "").strip()
            if st_txt and agent_states[pid]["status"] == "running":
                agent_states[pid]["stage"] = st_txt[:100]
                _emit(
                    "agent_progress",
                    {
                        "phase": phase,
                        "round": round_num,
                        "total_rounds": max_rounds,
                        "participant_id": pid,
                        "step": bool(prog.get("step")),
                        "stage": f"Vòng {round_num} · {participant['name']}: {st_txt[:100]}",
                    },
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
            "compiled_context": compiled,
            "cancel_event": cancel_event,
            "on_progress": _agent_progress,
        }

        try:
            if agent_responder is not None:
                resp = agent_responder(turn_ctx)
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
            participant_sessions[pid] = returned_sid
        raw_reply = str(resp.get("reply") or "").strip()

        verdict = ""
        clean_reply = raw_reply
        if is_ok and parse_verdict:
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
            msg = chat_service.append_message(
                conversation_id=conversation_id,
                sender="agent",
                content=clean_reply,
                adapter_id=participant["adapter_id"],
                model=used_model,
                metadata={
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
                },
            )
            posted_messages.append(msg)
            messages_posted_count += 1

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
        else:
            agent_states[pid]["stage"] = "Hoàn tất"

        _emit(
            "agent_done",
            {
                "phase": phase,
                "round": round_num,
                "total_rounds": max_rounds,
                "participant_id": pid,
                "status": status_str,
                "verdict": verdict,
                "duration_ms": duration_ms,
                "message_id": msg["id"] if msg else None,
                "stage": f"Vòng {round_num} · {participant['name']} hoàn tất ({agent_states[pid]['stage']})",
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
                    res = fut.result()
                    if res["cancelled"] or _is_cancelled():
                        outcome = "cancelled"
                        break
                    if not res["ok"]:
                        failed_ids.add(p["id"])
                        continue
                    p["model"] = res["participant"]["model"]
                    debate_entries.append(res)
                    participant_seen_idx[p["id"]] = len(debate_entries)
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
            continue

        for p in active_this_round:
            if _is_cancelled():
                outcome = "cancelled"
                break

            pid = p["id"]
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
            elif existing_p_sid and pid in participant_seen_idx:
                # Token-efficient delta turn: agent already has full context in its warm CLI session!
                new_peer_entries = debate_entries[participant_seen_idx[pid]:]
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
            participant_seen_idx[pid] = len(debate_entries)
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
        if outcome in ("consensus", "need_user_input", "cancelled", "failed"):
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
