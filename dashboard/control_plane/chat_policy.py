"""Shared, per-turn authorization checks for interactive chat and its workers."""

from __future__ import annotations

from typing import Any

from .contracts import is_real_cli_session_id
from .run_manager import redact_secrets


def dropped_message_previews(items: list[dict]) -> list[str]:
    return [
        redact_secrets(content.splitlines()[0])[:100]
        for item in items[:5]
        if (content := str(item.get("content") or "").strip())
    ]


def completed_turn_stage(result: dict) -> str:
    """A finished worker may still need input or leave the objective unmet."""
    md = (result.get("agent_message") or {}).get("metadata") or {}
    outcome = result.get("goal_outcome")
    if outcome == "dry_run" or result.get("dry_run") or md.get("dry_run"):
        return "Mô phỏng · Chưa thực thi"
    if outcome == "blocked":
        return "Goal cần xác nhận"
    if outcome == "max_iterations":
        return "Goal thiếu trạng thái kết thúc" if md.get("untagged_reply") else "Goal hết số vòng · Chưa đạt"
    if outcome == "achieved":
        return "Mô hình báo đã đạt Goal"
    if result.get("needs_user_input") or md.get("needs_user_input"):
        return "Plan cần làm rõ yêu cầu"
    if (result.get("execution_summary") or {}).get("skipped_reason"):
        return "Đã lập kế hoạch · Chưa thực thi"
    if result.get("outcome") == "executed_needs_fix":
        return "Đã thực thi · Còn điểm cần sửa"
    return "Hoàn tất"


def execution_permission(value: Any = "auto") -> str:
    """A write-capable workflow must never reinterpret a read-only choice as Auto."""
    mode = str(value).strip().lower()
    if mode not in ("auto", "turbo"):
        raise ValueError("Chế độ thực thi cần chọn Auto hoặc Turbo. Dùng Review hoặc Plan để chỉ đọc.")
    return mode


def planning_turn_config(request: dict | None, saved: dict | None) -> dict:
    """Keep the roster across turns. Execution authority is valid for one turn only."""
    cfg = dict(request or {})
    if not cfg.get("participants") and saved and saved.get("participants"):
        cfg.pop("participants", None)
        cfg = {**saved, **cfg}
    current = request or {}
    cfg["auto_execute"] = current.get("auto_execute", False)
    cfg["executor_permission_mode"] = current.get("executor_permission_mode", "auto")
    if "execute_plan_message_id" not in current:
        cfg.pop("execute_plan_message_id", None)
    return cfg


def executable_plan(message: dict) -> bool:
    md = message.get("metadata") or {}
    return bool(
        message.get("sender") == "agent"
        and str(message.get("content") or "").strip()
        and md.get("is_final_plan", md.get("phase") == "synthesis") is True
        and md.get("status", "ok") == "ok"
        and not md.get("needs_user_input")
        and not md.get("dry_run")
        and md.get("phase") != "clarification"
        and not md.get("cancelled")
        and not md.get("interrupted")
        and not md.get("error_kind")
        and not md.get("error")
    )


def resumable_session(
    session: dict | None, history: list[dict], adapter: dict, permission: str,
) -> str:
    """Resume only the latest successful turn with a known, matching permission."""
    if not session or not int(adapter.get("supports_native_resume") or 0):
        return ""
    sid = str(session.get("native_session_id") or "").strip()
    if not is_real_cli_session_id(sid):
        return ""
    last_used = str(session.get("last_used_at") or session.get("updated_at") or "")
    for message in reversed(history):
        if message.get("sender") == "system":
            continue
        md = message.get("metadata") or {}
        if (
            message.get("sender") == "agent"
            and message.get("adapter_id") == adapter["adapter_id"]
            and str(message.get("created_at") or "") <= last_used
            and md.get("execution_mode") == permission
            and md.get("mode") != "planning"
            and md.get("status", "ok") == "ok"
            and not md.get("dry_run")
        ):
            return sid
        break
    return ""


def closing_status_line(text: str) -> str:
    """Ignore quoted examples and fenced output when deciding whether to execute or stop."""
    lines = text.rstrip().splitlines()
    if not lines:
        return ""
    last = lines[-1]
    if last.lstrip().startswith((">", "- ", "* ", "+ ")) or last.startswith(("    ", "\t")):
        return ""
    fence = ""
    for line in lines[:-1]:
        token = line.strip()
        if fence:
            if token.startswith(fence) and not token.strip(fence[0]):
                fence = ""
        elif token.startswith(("`" * 3, "~~~")):
            fence = token[:len(token) - len(token.lstrip(token[0]))]
    return "" if fence else last
