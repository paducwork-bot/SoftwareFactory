"""Permission mode shared by CLI and HTTP tool dispatch."""
from __future__ import annotations


def normalize_execution_mode(
    raw_mode: str | None = "",
    *,
    readonly: bool = False,
    probe_mode: bool = False,
) -> str:
    """Normalize chat execution mode into ('', 'review', 'auto', 'turbo').

    Returns '' only when caller omitted both execution_mode and readonly/probe flags.
    """
    if probe_mode or readonly:
        return "review"
    m = str(raw_mode or "").strip().lower()
    if not m:
        return ""
    if m == "auto":
        return "auto"
    if m in ("turbo", "full_auto", "full-auto", "yolo", "danger"):
        return "turbo"
    # Review, Plan (including their aliases) and unrecognized modes cannot grant writes.
    return "review"
