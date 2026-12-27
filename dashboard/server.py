#!/usr/bin/env python3
"""
Software Factory Dashboard — API Server v2
==========================================
Zero-dependency multi-threaded Python server powering the Software Factory Web Dashboard.
Includes a background read-only Auto-Watcher that detects dependency/git changes across
all canonical projects and automatically re-evaluates resources.

Run:  python3 dashboard/server.py
Open: http://localhost:3456
"""

import gzip
import hashlib
import hmac
import html as html_lib
import json
import logging
import math
import mimetypes
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

_SERVER_REPO_ROOT = Path(__file__).resolve().parent.parent
SF_ROOT = Path(os.environ.get("SF_ROOT") or _SERVER_REPO_ROOT)
for _code_dir in (_SERVER_REPO_ROOT / "scripts", _SERVER_REPO_ROOT / "dashboard"):
    _code_str = str(_code_dir)
    if _code_str not in sys.path:
        sys.path.insert(0, _code_str)
import factory_health  # noqa: E402
from resource_drift import (  # noqa: E402
    compute_project_drifts,
    is_enrichable_resource,
)
from resource_scoring import (  # noqa: E402
    compute_combined_score,
    compute_display_score,
    compute_resource_evidence,
    index_trials_by_resource,
    is_verified_trial,
    resource_role_for_type,
    summarize_resource_provenance,
)
import chrome_profiles  # noqa: E402
import project_scanner  # noqa: E402
import cli_adapters  # noqa: E402
import tool_connectors  # noqa: E402
import workspace_api  # noqa: E402
import preview_browser  # noqa: E402
import auth_store  # noqa: E402
from control_plane.contracts import (  # noqa: E402
    ApprovalStaleError,
    BudgetExceededError,
    ConcurrencyLimitError,
    CycleDetectedError,
    DirtyRepoError,
    LockConflictError,
    MergeConflictError,
    SandboxGateError,
    StorageGuardError,
    is_real_cli_session_id,
)
from control_plane.capabilities import select_adapter as cp_select_adapter  # noqa: E402
from control_plane.chat_job_worker import (  # noqa: E402
    atomic_write_json as _chat_atomic_write_json,
    enqueue_followup_locked as _chat_enqueue_followup_locked,
    init_queue_state as _chat_init_queue_state,
    read_queue_state as _chat_read_queue_state,
    request_cancel_locked as _chat_request_cancel_locked,
)
from control_plane.chat_policy import completed_turn_stage, dropped_message_previews, planning_turn_config  # noqa: E402
from control_plane.chat_service import classify_chat_intent, normalize_chat_execution_mode  # noqa: E402
from control_plane.gateway_cooldowns import (  # noqa: E402
    GatewayCooldown, clear_gateway, read_gateway_cooldown, save_gateway,
)
from control_plane.goal_chat import (  # noqa: E402
    build_single_plan_prompt_instruction,
    normalize_goal_config,
)
from control_plane.planning_chat import (  # noqa: E402
    _read_active_cooldowns as _cp_read_active_cooldowns,
    _readonly_tool_instruction,
    normalize_planning_config,
)
from control_plane.run_manager import redact_secrets, _pid_is_alive as _cp_pid_is_alive, _sig_matches as _cp_sig_matches  # noqa: E402
from control_plane.run_shim import get_host_boot_id as _cp_host_boot_id, get_process_start_sig as _cp_proc_start_sig  # noqa: E402
from control_plane import resource_feedback, finding_bridge, mcp_broker
from control_plane.github_scout import REGISTRY_LOCK, _repo_key
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402
from control_plane.telegram_agent import SoftwareFactoryTelegramAgent  # noqa: E402
from routes import chat as chat_routes  # noqa: E402
from routes import control_plane as control_plane_routes  # noqa: E402
from routes import projects as projects_routes  # noqa: E402

_LOGGER = logging.getLogger("sf.dashboard")

_CONTROL_PLANE_LOCK = threading.Lock()
_CONTROL_PLANE: ControlPlaneRuntime | None = None
_CONV_INJECTED_RESOURCES_LOCK = threading.Lock()
_CONV_INJECTED_RESOURCES: dict[str, set[str]] = {}


def _get_conv_injected_resources(conv_id: str) -> set[str]:
    if not conv_id:
        return set()
    with _CONV_INJECTED_RESOURCES_LOCK:
        return set(_CONV_INJECTED_RESOURCES.get(conv_id) or set())


def _record_conv_injected_resources(conv_id: str, ids: list[str] | set[str]) -> None:
    if not conv_id or not ids:
        return
    with _CONV_INJECTED_RESOURCES_LOCK:
        bucket = _CONV_INJECTED_RESOURCES.setdefault(conv_id, set())
        bucket.update(str(x).lower() for x in ids if x)
        if len(_CONV_INJECTED_RESOURCES) > 500:
            for old_key in list(_CONV_INJECTED_RESOURCES.keys())[:100]:
                if old_key != conv_id:
                    _CONV_INJECTED_RESOURCES.pop(old_key, None)


def _sync_ai_tooling_index_safe(cp: Any = None) -> None:
    """Best-effort sync of compact `shared/resource-registry/AI_TOOLING_INDEX.md`."""
    try:
        rt = cp if cp is not None else _CONTROL_PLANE
        if rt is not None and hasattr(rt, "scout"):
            rt.scout.sync_ai_tooling_index_markdown()
    except Exception:
        pass

_TELEGRAM_AGENT_LOCK = threading.Lock()
_TELEGRAM_AGENT: SoftwareFactoryTelegramAgent | None = None

_CHAT_JOBS_LOCK = threading.Lock()
_CHAT_JOBS: dict[str, dict] = {}
_SYNC_CHAT_TURNS: set[str] = set()
_MAX_CHAT_JOBS = 100

_CHAT_JOB_DURABILITY_LOCK = threading.Lock()
_CHAT_JOB_PERSIST_ERRORS: int = 0
_CHAT_JOB_LAST_PERSIST_ERROR: dict | None = None

_ACTIVE_CLI_RUNS_LOCK = threading.Lock()
_ACTIVE_CLI_RUNS: dict[str, dict] = {}


def _prune_chat_jobs_locked() -> None:
    if len(_CHAT_JOBS) <= _MAX_CHAT_JOBS:
        return
    terminal = [
        (jid, j.get("finished_at") or j.get("started_at") or 0.0)
        for jid, j in _CHAT_JOBS.items()
        if j.get("status") not in ("running", "cancelling")
    ]
    terminal.sort(key=lambda pair: pair[1])
    for jid, _ in terminal[: max(1, len(_CHAT_JOBS) - _MAX_CHAT_JOBS)]:
        _CHAT_JOBS.pop(jid, None)


def _push_chat_job_event_locked(job: dict, event_name: str, payload: dict) -> None:
    """Append an SSE event to a chat job's ring buffer and wake all SSE subscribers immediately."""
    seq = int(job.get("event_seq") or 0) + 1
    job["event_seq"] = seq
    events: list[dict] = job.setdefault("events", [])
    events.append({"seq": seq, "event": event_name, "data": payload})
    if len(events) > 500:
        del events[: len(events) - 400]
    cond = job.get("cond")
    if cond is not None:
        cond.notify_all()


def _append_job_stream_chunk_locked(
    job: dict,
    text_key: str,
    chunks_key: str,
    len_key: str,
    delta: str,
    max_chars: int,
    *,
    reset: bool = False,
) -> None:
    """O(1) amortized stream chunk append avoiding O(N^2) string concatenation under lock."""
    chunks: deque[str] | None = job.get(chunks_key)
    if reset or chunks is None:
        chunks = deque()
        if not reset:
            existing = job.get(text_key)
            if isinstance(existing, str) and existing:
                chunks.append(existing)
        job[chunks_key] = chunks
        job[len_key] = sum(len(c) for c in chunks)
    if delta:
        chunks.append(delta)
        total_len = int(job.get(len_key) or 0) + len(delta)
        # Trim oldest chunks when over cap (keeping a slight slack to avoid per-chunk slicing)
        while total_len > max_chars + 4096 and len(chunks) > 1:
            removed = chunks.popleft()
            total_len -= len(removed)
        if total_len > max_chars and len(chunks) == 1:
            trimmed = chunks[0][-max_chars:]
            chunks[0] = trimmed
            total_len = len(trimmed)
        job[len_key] = total_len
    job[text_key] = None  # Mark cached joined string stale; rebuilt lazily on serialize


def _join_job_stream_locked(job: dict, text_key: str, chunks_key: str, max_chars: int) -> str:
    cached = job.get(text_key)
    if isinstance(cached, str):
        return cached
    chunks = job.get(chunks_key)
    if not chunks:
        job[text_key] = ""
        return ""
    joined = "".join(chunks)
    if len(joined) > max_chars:
        joined = joined[-max_chars:]
        chunks.clear()
        chunks.append(joined)
    job[text_key] = joined
    return joined


def _serialize_chat_job_summary(job: dict) -> dict:
    """Lightweight summary for active-runs polling (avoids copying 120KB stream_text & tool payloads)."""
    now_mono = time.monotonic()
    started = float(job.get("started_mono") or now_mono)
    finished = job.get("finished_mono")
    elapsed_ms = int(((finished if finished is not None else now_mono) - started) * 1000)
    return {
        "job_id": job["job_id"],
        "conversation_id": job["conversation_id"],
        "project_slug": job.get("project_slug") or "",
        "project_name": job.get("project_name") or job.get("project_slug") or "",
        "feature_id": job.get("feature_id") or "",
        "conversation_title": job.get("conversation_title") or "",
        "prompt_preview": job.get("prompt_preview") or "",
        "started_at": job.get("started_at_iso") or "",
        "finished_at": job.get("finished_at_iso"),
        "status": job["status"],
        "mode": job.get("mode") or "standard",
        "execution_mode": job.get("execution_mode") or "auto",
        "adapter_id": job.get("adapter_id") or "",
        "model": job.get("model") or "",
        "stage": job.get("stage") or "",
        "steps": int(job.get("steps") or 0),
        "queued_followups": len(job.get("queued_followups") or []),
        "queued_count": len(job.get("queued_followups") or []),
        "durability_degraded": bool(job.get("durability_degraded", False)),
        "planning_phase": job.get("planning_phase") or "",
        "planning_round": int(job.get("planning_round") or 0),
        "planning_total_rounds": int(job.get("planning_total_rounds") or 0),
        "participants_status": [dict(p) for p in (job.get("participants_status") or [])],
        "goal_iteration": int(job.get("goal_iteration") or 0),
        "goal_max_iterations": int(job.get("goal_max_iterations") or 0),
        "goal_status": job.get("goal_status") or "",
        "goal_text": job.get("goal_text") or "",
        "messages_posted": int(job.get("messages_posted") or 0),
        "elapsed_ms": max(0, elapsed_ms),
        "detached": bool(job.get("detached", False)),
    }


def _serialize_chat_job(job: dict) -> dict:
    now_mono = time.monotonic()
    started = float(job.get("started_mono") or now_mono)
    finished = job.get("finished_mono")
    elapsed_ms = int(((finished if finished is not None else now_mono) - started) * 1000)
    return {
        "job_id": job["job_id"],
        "conversation_id": job["conversation_id"],
        "project_slug": job.get("project_slug") or "",
        "project_name": job.get("project_name") or job.get("project_slug") or "",
        "feature_id": job.get("feature_id") or "",
        "conversation_title": job.get("conversation_title") or "",
        "prompt_preview": job.get("prompt_preview") or "",
        "started_at": job.get("started_at_iso") or "",
        "finished_at": job.get("finished_at_iso"),
        "status": job["status"],
        "mode": job.get("mode") or "standard",
        "execution_mode": job.get("execution_mode") or "auto",
        "adapter_id": job.get("adapter_id") or "",
        "model": job.get("model") or "",
        "stage": job.get("stage") or "",
        "steps": int(job.get("steps") or 0),
        "preview": job.get("preview") or "",
        "stream_text": _join_job_stream_locked(job, "stream_text", "_stream_text_chunks", 120_000),
        "stream_thoughts": _join_job_stream_locked(job, "stream_thoughts", "_stream_thought_chunks", 16_000),
        "tool_events": [dict(t) for t in (job.get("tool_events") or [])[-30:]],
        "queued_followups": len(job.get("queued_followups") or []),
        "queued_count": len(job.get("queued_followups") or []),
        "dropped_queued_count": int(job.get("dropped_queued_count") or 0),
        "dropped_queued_previews": list(job.get("dropped_queued_previews") or []),
        "interrupted_reason": job.get("interrupted_reason") or "",
        "state_rev": int(job.get("state_rev") or 0),
        "durability_degraded": bool(job.get("durability_degraded", False)),
        "durability_error": job.get("durability_error") or "",
        "planning_phase": job.get("planning_phase") or "",
        "planning_round": int(job.get("planning_round") or 0),
        "planning_total_rounds": int(job.get("planning_total_rounds") or 0),
        "participants_status": [dict(p) for p in (job.get("participants_status") or [])],
        "goal_iteration": int(job.get("goal_iteration") or 0),
        "goal_max_iterations": int(job.get("goal_max_iterations") or 0),
        "goal_status": job.get("goal_status") or "",
        "goal_text": job.get("goal_text") or "",
        "messages_posted": int(job.get("messages_posted") or 0),
        "elapsed_ms": max(0, elapsed_ms),
        "detached": bool(job.get("detached", False)),
        "error": job.get("error") or "",
        "result": job.get("result"),
    }


def _serialize_persisted_chat_job(row: dict) -> dict:
    """Serialize a minimal SQLite `chat_jobs` row (e.g. reconciled `interrupted` job after restart)."""
    status = str(row.get("status") or "interrupted")
    reason = str(row.get("interrupted_reason") or "")
    stage = (
        "Bị gián đoạn do server khởi động lại"
        if status == "interrupted"
        else ("Hoàn tất" if status == "completed" else ("Đã dừng" if status == "cancelled" else "Lỗi xử lý"))
    )
    return {
        "job_id": row["job_id"],
        "conversation_id": row["conversation_id"],
        "project_slug": "",
        "project_name": "",
        "feature_id": "",
        "conversation_title": "",
        "prompt_preview": "",
        "started_at": row.get("started_at") or "",
        "finished_at": row.get("finished_at"),
        "status": status,
        "mode": row.get("mode") or "standard",
        "execution_mode": "planning" if row.get("mode") == "planning" else "auto",
        "adapter_id": "",
        "model": "",
        "stage": stage,
        "steps": 0,
        "preview": "",
        "stream_text": "",
        "stream_thoughts": "",
        "tool_events": [],
        "queued_followups": int(row.get("queued_count") or 0),
        "queued_count": int(row.get("queued_count") or 0),
        "dropped_queued_count": int(row.get("queued_count") or 0) if status == "interrupted" else 0,
        "dropped_queued_previews": [],
        "interrupted_reason": reason,
        "state_rev": int(row.get("state_rev") or 0),
        "durability_degraded": False,
        "durability_error": "",
        "planning_phase": "",
        "planning_round": 0,
        "planning_total_rounds": 0,
        "participants_status": [],
        "goal_iteration": 0,
        "goal_max_iterations": 0,
        "goal_status": "",
        "goal_text": "",
        "messages_posted": 0,
        "elapsed_ms": 0,
        "error": reason if status in ("interrupted", "failed") else "",
        "result": None,
        "persisted_only": True,
    }


def _snapshot_chat_job_lifecycle_locked(job: dict) -> dict:
    """Capture an atomic full lifecycle snapshot while holding `_CHAT_JOBS_LOCK`."""
    return {
        "job_id": str(job["job_id"]),
        "conversation_id": str(job["conversation_id"]),
        "status": str(job["status"]),
        "mode": str(job.get("mode") or "standard"),
        "started_at": job.get("started_at_iso"),
        "queued_count": len(job.get("queued_followups") or []),
        "finished_at": job.get("finished_at_iso"),
        "interrupted_reason": str(job.get("interrupted_reason") or "")[:300],
        "state_rev": int(job.get("state_rev") or 0),
    }


def _record_chat_job_persist_error(
    *,
    job_id: str,
    op: str,
    state_rev: int | None,
    exc: Exception,
) -> None:
    """Make chat_jobs persistence failures observable without crashing in-RAM execution or replaying side effects."""
    global _CHAT_JOB_PERSIST_ERRORS, _CHAT_JOB_LAST_PERSIST_ERROR
    err_text = f"{type(exc).__name__}: {exc}"[:300]
    ts_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    entry = {
        "job_id": job_id,
        "op": op,
        "state_rev": state_rev,
        "error": err_text,
        "ts": ts_iso,
    }
    with _CHAT_JOB_DURABILITY_LOCK:
        _CHAT_JOB_PERSIST_ERRORS += 1
        _CHAT_JOB_LAST_PERSIST_ERROR = entry
    with _CHAT_JOBS_LOCK:
        j = _CHAT_JOBS.get(job_id)
        if j is not None:
            j["durability_degraded"] = True
            j["durability_error"] = err_text
    _LOGGER.warning(
        "chat_job_persist_error %s",
        json.dumps({"event": "chat_job_persist_error", **entry}, ensure_ascii=False),
    )


def _get_chat_job_durability_status() -> dict:
    """Return lock-safe chat job durability health & persistence error counters for status/health endpoints."""
    with _CHAT_JOB_DURABILITY_LOCK:
        err_count = int(_CHAT_JOB_PERSIST_ERRORS)
        last_err = dict(_CHAT_JOB_LAST_PERSIST_ERROR) if _CHAT_JOB_LAST_PERSIST_ERROR else None
    with _CHAT_JOBS_LOCK:
        degraded_job_ids = [jid for jid, j in _CHAT_JOBS.items() if j.get("durability_degraded")]
        degraded_active_ids = [
            jid
            for jid, j in _CHAT_JOBS.items()
            if j.get("durability_degraded") and j.get("status") in ("running", "cancelling")
        ]
    degraded = bool(err_count > 0 or degraded_job_ids)
    return {
        "status": "degraded" if degraded else "ok",
        "degraded": degraded,
        "chat_job_persist_errors": err_count,
        "degraded_jobs_count": len(degraded_job_ids),
        "degraded_active_jobs_count": len(degraded_active_ids),
        "degraded_job_ids": degraded_job_ids[-20:],
        "last_error": last_err,
    }


def _reset_chat_job_durability_metrics() -> None:
    """Reset process-wide chat job persistence error counters (used by test harnesses)."""
    global _CHAT_JOB_PERSIST_ERRORS, _CHAT_JOB_LAST_PERSIST_ERROR
    with _CHAT_JOB_DURABILITY_LOCK:
        _CHAT_JOB_PERSIST_ERRORS = 0
        _CHAT_JOB_LAST_PERSIST_ERROR = None


def _persist_chat_job_create(
    cp: ControlPlaneRuntime | None,
    *,
    job_id: str,
    conversation_id: str,
    mode: str,
    started_at: str,
    state_rev: int = 0,
    worker_pid: int | None = None,
    worker_start_sig: str = "",
    host_boot_id: str = "",
    work_dir: str = "",
) -> bool:
    if cp is None:
        return False
    try:
        cp.db.create_chat_job(
            job_id=job_id,
            conversation_id=conversation_id,
            status="running",
            mode=mode,
            started_at=started_at,
            queued_count=0,
            interrupted_reason="",
            state_rev=state_rev,
            worker_pid=worker_pid,
            worker_start_sig=worker_start_sig,
            host_boot_id=host_boot_id,
            work_dir=work_dir,
        )
        return True
    except Exception as exc:
        with _CHAT_JOBS_LOCK:
            j = _CHAT_JOBS.get(job_id)
            if j is not None:
                j["_create_failed"] = True
        _record_chat_job_persist_error(job_id=job_id, op="create", state_rev=state_rev, exc=exc)
        return False


def _persist_chat_job_update(
    cp: ControlPlaneRuntime | None,
    job_id: str | None = None,
    *,
    snapshot: dict | None = None,
    status: str | None = None,
    mode: str | None = None,
    queued_count: int | None = None,
    finished_at: str | None = None,
    interrupted_reason: str | None = None,
    state_rev: int | None = None,
    only_if_active: bool = False,
) -> bool:
    if cp is None:
        return False
    use_full_snapshot = snapshot is not None
    if snapshot is not None:
        target_job_id = str(snapshot["job_id"])
        status = snapshot["status"]
        mode = snapshot["mode"]
        queued_count = snapshot["queued_count"]
        finished_at = snapshot["finished_at"]
        interrupted_reason = snapshot["interrupted_reason"]
        state_rev = snapshot["state_rev"]
    else:
        target_job_id = str(job_id or "")
    if not target_job_id:
        return False
    op_name = (
        "terminal_update"
        if status in ("completed", "cancelled", "failed", "interrupted")
        else "update"
    )
    try:
        updated_row = cp.db.update_chat_job(
            target_job_id,
            status=status,
            mode=mode,
            queued_count=queued_count,
            finished_at=finished_at,
            interrupted_reason=interrupted_reason,
            state_rev=state_rev,
            only_if_active=only_if_active,
            full_snapshot=use_full_snapshot,
        )
        if use_full_snapshot and updated_row is None and snapshot is not None:
            conv_id = str(snapshot.get("conversation_id") or "")
            started_at = snapshot.get("started_at")
            with _CHAT_JOBS_LOCK:
                j_ref = _CHAT_JOBS.get(target_job_id)
                prior_create_failed = bool(j_ref.get("_create_failed")) if j_ref is not None else False
                if not started_at and j_ref is not None:
                    started_at = j_ref.get("started_at_iso")
            if not conv_id:
                if not prior_create_failed:
                    _record_chat_job_persist_error(
                        job_id=target_job_id,
                        op=op_name,
                        state_rev=state_rev,
                        exc=RuntimeError("chat_jobs row missing and conversation_id unavailable for upsert"),
                    )
                return False
            try:
                cp.db.create_chat_job(
                    job_id=target_job_id,
                    conversation_id=conv_id,
                    status=str(status or "running"),
                    mode=str(mode or "standard"),
                    started_at=started_at,
                    queued_count=int(queued_count or 0),
                    interrupted_reason=str(interrupted_reason or ""),
                    state_rev=int(state_rev or 0),
                )
                if finished_at is not None:
                    cp.db.update_chat_job(
                        target_job_id,
                        finished_at=finished_at,
                        only_if_active=False,
                        full_snapshot=False,
                    )
                return True
            except Exception as upsert_exc:
                if not prior_create_failed:
                    _record_chat_job_persist_error(
                        job_id=target_job_id,
                        op=op_name,
                        state_rev=state_rev,
                        exc=upsert_exc,
                    )
                return False
        return True
    except Exception as exc:
        _record_chat_job_persist_error(job_id=target_job_id, op=op_name, state_rev=state_rev, exc=exc)
        return False


_CHAT_JOB_WORKER_SCRIPT = SF_ROOT / "dashboard" / "control_plane" / "chat_job_worker.py"


def _is_detached_chat_worker_enabled(use_real_cli: bool, *, force_detached: bool | None = None) -> bool:
    if force_detached is not None:
        return bool(force_detached)
    return bool(use_real_cli) and os.environ.get("SF_DETACHED_CHAT_WORKER", "1").strip() != "0"


def _apply_chat_progress_locked(j: dict, prog: dict, *, emit_sse: bool = True) -> None:
    if not j or j.get("status") not in ("running", "cancelling"):
        return
    if prog.get("model") and not j.get("model"):
        j["model"] = str(prog["model"])[:100]
    if prog.get("stage"):
        j["stage"] = str(prog["stage"])[:140]
    if prog.get("step"):
        j["steps"] = int(j.get("steps") or 0) + 1
    if prog.get("preview"):
        j["preview"] = str(prog["preview"])[:180]

    te = prog.get("tool_event")
    if isinstance(te, dict):
        j["saw_tool_since_text"] = True
        tools_list: list[dict] = j.setdefault("tool_events", [])
        tid = str(te.get("id") or "")
        updated = False
        if tid:
            for idx in range(len(tools_list) - 1, -1, -1):
                if tools_list[idx].get("id") == tid:
                    tools_list[idx] = {**tools_list[idx], **te}
                    updated = True
                    break
        if not updated:
            tools_list.append(dict(te))
            if len(tools_list) > 50:
                del tools_list[:-50]
        if emit_sse:
            _push_chat_job_event_locked(j, "tool", {"tool": te, "stage": j["stage"], "steps": j["steps"]})

    td = prog.get("thought_delta")
    if isinstance(td, str) and td:
        _append_job_stream_chunk_locked(
            j, "stream_thoughts", "_stream_thought_chunks", "_stream_thought_len", td, 16_000
        )
        if emit_sse:
            _push_chat_job_event_locked(j, "thought", {"delta": td, "stage": j["stage"]})

    delta = prog.get("text_delta")
    if isinstance(delta, str) and delta:
        reset_stream = bool(prog.get("replace_text")) or (bool(j.get("saw_tool_since_text")) and bool(delta.strip()))
        if reset_stream:
            _append_job_stream_chunk_locked(
                j, "stream_text", "_stream_text_chunks", "_stream_text_len", delta, 120_000, reset=True
            )
            j["saw_tool_since_text"] = False
        else:
            _append_job_stream_chunk_locked(
                j, "stream_text", "_stream_text_chunks", "_stream_text_len", delta, 120_000
            )
        if emit_sse:
            _push_chat_job_event_locked(j, "delta", {"delta": delta, "reset": reset_stream, "stage": j["stage"]})
    elif not te and not td and prog.get("stage"):
        if emit_sse:
            _push_chat_job_event_locked(j, "stage", {"stage": j["stage"], "steps": j["steps"], "preview": j["preview"]})


def _apply_planning_event_locked(j: dict, ev: dict, *, emit_sse: bool = True) -> None:
    if not j or j.get("status") not in ("running", "cancelling"):
        return
    ev_name = str(ev.get("event") or "")
    reset_tools = ev_name in ("agent_start", "phase_start")
    if reset_tools:
        j["tool_events"] = []
    if ev.get("phase"):
        j["planning_phase"] = str(ev["phase"])
    if ev.get("round") is not None:
        j["planning_round"] = int(ev["round"])
    if ev.get("total_rounds") is not None:
        j["planning_total_rounds"] = int(ev["total_rounds"])
    if isinstance(ev.get("participants_status"), list):
        j["participants_status"] = ev["participants_status"]
    if ev.get("messages_posted") is not None:
        j["messages_posted"] = int(ev["messages_posted"])
    if ev.get("stage"):
        j["stage"] = str(ev["stage"])[:160]
    if ev.get("step") or ev_name == "agent_done":
        j["steps"] = int(j.get("steps") or 0) + 1
    te = ev.get("tool_event") if isinstance(ev.get("tool_event"), dict) else None
    if te is not None:
        tools_list: list[dict] = j.setdefault("tool_events", [])
        tid = str(te.get("id") or "")
        updated = False
        if tid:
            for idx in range(len(tools_list) - 1, -1, -1):
                if tools_list[idx].get("id") == tid:
                    tools_list[idx] = {**tools_list[idx], **te}
                    updated = True
                    break
        if not updated:
            tools_list.append(dict(te))
            if len(tools_list) > 50:
                del tools_list[:-50]
    if emit_sse:
        sse_payload: dict[str, Any] = {
            "event": ev_name,
            "phase": j["planning_phase"],
            "round": j["planning_round"],
            "total_rounds": j["planning_total_rounds"],
            "participants_status": [dict(p) for p in (j.get("participants_status") or [])],
            "messages_posted": j["messages_posted"],
            "stage": j["stage"],
            "steps": j["steps"],
            "reset_tools": reset_tools,
        }
        if te is not None:
            sse_payload["tool_event"] = dict(te)
        if isinstance(ev.get("executor"), dict):
            sse_payload["executor"] = dict(ev["executor"])
        _push_chat_job_event_locked(j, "planning", sse_payload)


def _apply_goal_event_locked(j: dict, ev: dict, *, emit_sse: bool = True) -> None:
    if not j or j.get("status") not in ("running", "cancelling"):
        return
    ev_name = str(ev.get("event") or "")
    if ev_name == "iteration_start":
        j["stream_text"] = ""
        j["stream_thoughts"] = ""
        j.pop("_stream_text_chunks", None)
        j.pop("_stream_thought_chunks", None)
        j["_stream_text_len"] = 0
        j["_stream_thought_len"] = 0
        j["tool_events"] = []
        j["saw_tool_since_text"] = False
    if ev.get("iteration") is not None:
        j["goal_iteration"] = int(ev["iteration"])
    if ev.get("max_iterations") is not None:
        j["goal_max_iterations"] = int(ev["max_iterations"])
    if ev.get("goal_status"):
        j["goal_status"] = str(ev["goal_status"])
    elif ev.get("status"):
        j["goal_status"] = str(ev["status"])
    if ev.get("goal_text"):
        j["goal_text"] = str(ev["goal_text"])[:160]
    if ev.get("messages_posted") is not None:
        j["messages_posted"] = int(ev["messages_posted"])
    if ev.get("stage"):
        j["stage"] = str(ev["stage"])[:160]
    if ev_name == "iteration_done":
        j["steps"] = int(j.get("steps") or 0) + 1
    if emit_sse:
        _push_chat_job_event_locked(j, "goal", {
            "event": ev_name,
            "iteration": int(j.get("goal_iteration") or 0),
            "max_iterations": int(j.get("goal_max_iterations") or 0),
            "goal_status": j.get("goal_status") or "",
            "goal_outcome": str(ev.get("goal_outcome") or ""),
            "achieved": bool(ev.get("achieved", False)),
            "goal_text": j.get("goal_text") or "",
            "messages_posted": int(j.get("messages_posted") or 0),
            "stage": j["stage"],
            "steps": int(j.get("steps") or 0),
            "reset_stream": ev_name == "iteration_start",
        })


def _apply_detached_turn_complete_locked(j: dict, d: dict, *, emit_sse: bool = True) -> None:
    if not j or j.get("status") not in ("running", "cancelling"):
        return
    j["stream_text"] = ""
    j["stream_thoughts"] = ""
    j.pop("_stream_text_chunks", None)
    j.pop("_stream_thought_chunks", None)
    j["_stream_text_len"] = 0
    j["_stream_thought_len"] = 0
    j["tool_events"] = []
    j["saw_tool_since_text"] = False
    if d.get("mode"):
        j["mode"] = str(d["mode"])
    if d.get("execution_mode"):
        j["execution_mode"] = str(d["execution_mode"])
    if d.get("adapter_id"):
        j["adapter_id"] = str(d["adapter_id"])
    if d.get("model") is not None:
        j["model"] = str(d.get("model") or "")
    if d.get("feature_id") is not None:
        j["feature_id"] = str(d.get("feature_id") or "")
    if d.get("prompt_preview") is not None:
        j["prompt_preview"] = str(d.get("prompt_preview") or "")[:140]
    if j.get("mode") == "planning":
        j["planning_phase"] = "opening"
        j["planning_round"] = 1
        j["messages_posted"] = 0
        if d.get("planning_total_rounds"):
            j["planning_total_rounds"] = int(d["planning_total_rounds"])
        if isinstance(d.get("participants_status"), list) and d["participants_status"]:
            j["participants_status"] = d["participants_status"]
    else:
        j["planning_phase"] = ""
        j["planning_round"] = 0
        j["planning_total_rounds"] = 0
        j["participants_status"] = []
        j["messages_posted"] = 0
    if j.get("mode") == "goal":
        j["goal_iteration"] = 1
        j["goal_max_iterations"] = int(d.get("goal_max_iterations") or 5)
        j["goal_status"] = "running"
        j["goal_text"] = str(d.get("goal_text") or d.get("prompt_preview") or "")[:160]
    else:
        j["goal_iteration"] = 0
        j["goal_max_iterations"] = 0
        j["goal_status"] = ""
        j["goal_text"] = ""
    rem = max(0, int(d.get("queued_remaining") or 0))
    q_list = list(j.get("queued_followups") or [])
    if len(q_list) > rem:
        j["queued_followups"] = q_list[-rem:] if rem > 0 else []
    j["stage"] = str(d.get("stage") or "Đang xử lý tin nhắn tiếp theo trong hàng đợi...")[:160]
    if d.get("state_rev") is not None:
        j["state_rev"] = max(int(j.get("state_rev") or 0), int(d["state_rev"]))
    if emit_sse:
        _push_chat_job_event_locked(j, "turn_complete", {
            "result": {"ok": bool(d.get("result_ok", True))},
            "queued_remaining": rem,
            "stage": j["stage"],
        })


def _apply_detached_terminal_locked(j: dict, ex: dict, *, emit_sse: bool = True) -> bool:
    """Apply terminal exit summary to in-RAM detached job. Returns True if newly finalized."""
    if not j or j.get("status") not in ("running", "cancelling"):
        return False
    fin_status = str(ex.get("status") or "completed")
    if fin_status not in ("completed", "cancelled", "failed", "interrupted"):
        fin_status = "completed"
    j["status"] = fin_status
    j["queued_followups"] = []
    j["dropped_queued_count"] = int(ex.get("dropped_queued_count") or 0)
    j["dropped_queued_previews"] = list(ex.get("dropped_queued_previews") or [])
    if ex.get("adapter_id"):
        j["adapter_id"] = str(ex["adapter_id"])
    if ex.get("model"):
        j["model"] = str(ex["model"])
    if ex.get("mode"):
        j["mode"] = str(ex["mode"])
    j["stage"] = str(
        ex.get("stage")
        or ("Hoàn tất" if fin_status == "completed" else ("Đã dừng" if fin_status == "cancelled" else "Lỗi xử lý"))
    )[:180]
    j["error"] = str(ex.get("error") or "")[:300]
    j["interrupted_reason"] = str(ex.get("interrupted_reason") or "")[:300]
    if ex.get("state_rev") is not None:
        j["state_rev"] = max(int(j.get("state_rev") or 0), int(ex["state_rev"]))
    else:
        j["state_rev"] = int(j.get("state_rev") or 0) + 1
    j["finished_at"] = time.time()
    j["finished_at_iso"] = str(ex.get("finished_at_iso") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
    j["finished_mono"] = time.monotonic()
    j["result"] = {"ok": bool(ex.get("result_ok", fin_status == "completed")), "cancelled": fin_status == "cancelled"}
    for key in ("goal_outcome", "achieved", "goal_assessment", "iterations_used", "verified_ok", "outcome", "dry_run"):
        if key in ex:
            j["result"][key] = ex[key]
    if emit_sse:
        _push_chat_job_event_locked(j, "done", _serialize_chat_job(j))
    return True


def _is_detached_worker_alive(worker_pid: int | None, worker_sig: str, host_boot_id: str) -> bool:
    if not worker_pid or int(worker_pid) <= 0:
        return False
    if host_boot_id and host_boot_id != _cp_host_boot_id():
        return False
    if not _cp_pid_is_alive(int(worker_pid)):
        return False
    if worker_sig:
        return _cp_sig_matches(worker_sig, _cp_proc_start_sig(int(worker_pid)))
    return True


def _signal_detached_worker_cancel(worker_pid: int | None, worker_sig: str, host_boot_id: str) -> bool:
    if not _is_detached_worker_alive(worker_pid, worker_sig, host_boot_id):
        return False
    try:
        os.kill(int(worker_pid), signal.SIGTERM)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return False


def _cancel_chat_job_core(job_id: str, *, expected_conversation_id: str | None = None) -> dict | None:
    cp_ref = None
    persist_snapshot = None
    detached_info: tuple[Path, int | None, str, str] | None = None
    with _CHAT_JOBS_LOCK:
        job = _CHAT_JOBS.get(job_id)
        if not job:
            return None
        if expected_conversation_id is not None and job.get("conversation_id") != expected_conversation_id:
            return None
        if job.get("status") == "running":
            if job.get("detached") and job.get("work_dir"):
                detached_info = (
                    Path(str(job["work_dir"])),
                    job.get("worker_pid"),
                    str(job.get("worker_start_sig") or ""),
                    str(job.get("host_boot_id") or ""),
                )
            else:
                job["status"] = "cancelling"
                job["stage"] = "Đang dừng tiến trình CLI..."
                job["state_rev"] = int(job.get("state_rev") or 0) + 1
                ev = job.get("cancel_event")
                if ev is not None:
                    ev.set()
                _push_chat_job_event_locked(job, "stage", {"status": "cancelling", "stage": job["stage"]})
                cp_ref = job.get("_cp")
                persist_snapshot = _snapshot_chat_job_lifecycle_locked(job)
        serialized = _serialize_chat_job(job)

    if detached_info is not None:
        wdir, wpid, wsig, wboot = detached_info
        cancel_res = _chat_request_cancel_locked(wdir)
        with _CHAT_JOBS_LOCK:
            job2 = _CHAT_JOBS.get(job_id)
            if not job2:
                return None
            if cancel_res is not None and job2.get("status") == "running":
                job2["status"] = "cancelling"
                job2["stage"] = "Đang dừng tiến trình CLI..."
                job2["state_rev"] = max(int(job2.get("state_rev") or 0) + 1, int(cancel_res["state_rev"]))
                _push_chat_job_event_locked(job2, "stage", {"status": "cancelling", "stage": job2["stage"]})
                cp_ref = job2.get("_cp")
                persist_snapshot = _snapshot_chat_job_lifecycle_locked(job2)
            serialized = _serialize_chat_job(job2)
        if persist_snapshot is not None:
            _persist_chat_job_update(cp_ref, snapshot=persist_snapshot, only_if_active=True)
        _signal_detached_worker_cancel(wpid, wsig, wboot)
        return serialized

    if persist_snapshot is not None:
        _persist_chat_job_update(cp_ref, snapshot=persist_snapshot, only_if_active=True)
    return serialized


def _cancel_chat_job(conversation_id: str, job_id: str) -> dict | None:
    return _cancel_chat_job_core(job_id, expected_conversation_id=conversation_id)


def _interrupt_inprocess_chat_job_for_shutdown(job_id: str) -> dict | None:
    """Stop an in-process (non-detached) chat job during server shutdown and label it `interrupted` (never `cancelled_by_user`)."""
    cp_ref = None
    persist_snapshot = None
    with _CHAT_JOBS_LOCK:
        job = _CHAT_JOBS.get(job_id)
        if not job or job.get("detached"):
            return None
        if job.get("status") in ("running", "cancelling"):
            job["shutdown_interrupted"] = True
            sh_ev = job.get("_shutdown_event")
            if sh_ev is not None:
                sh_ev.set()
            job["stage"] = "Server Dashboard đang khởi động lại..."
            ev = job.get("cancel_event")
            if ev is not None:
                ev.set()
            _push_chat_job_event_locked(job, "stage", {"status": job["status"], "stage": job["stage"]})
            cp_ref = job.get("_cp")
            persist_snapshot = _snapshot_chat_job_lifecycle_locked(job)
        serialized = _serialize_chat_job(job)
    if persist_snapshot is not None:
        _persist_chat_job_update(cp_ref, snapshot=persist_snapshot, only_if_active=True)
    return serialized


def _queue_followup_on_active_job(
    conversation_id: str,
    payload: dict,
    *,
    job_id: str | None = None,
) -> dict | None:
    """Queue a follow-up message on an active running chat job so users can steer mid-turn.

    Explicitly refuses jobs that are no longer `running` (raises RuntimeError if `cancelling`,
    returns None if terminal or absent so callers never enqueue into a finished job).
    """
    cp_ref = None
    persist_snapshot = None
    serialized = None
    detached_target: tuple[str, Path] | None = None
    with _CHAT_JOBS_LOCK:
        if job_id and job_id not in _CHAT_JOBS:
            return None
        candidates = [_CHAT_JOBS[job_id]] if job_id else reversed(list(_CHAT_JOBS.values()))
        for job in candidates:
            if job.get("conversation_id") != conversation_id:
                continue
            status = job.get("status")
            ev = job.get("cancel_event")
            if status == "cancelling" or (status == "running" and ev is not None and ev.is_set()):
                raise RuntimeError("Yêu cầu hiện tại đang được dừng; không thể xếp thêm tin nhắn vào hàng đợi.")
            if status != "running":
                if job_id:
                    return None
                continue
            if "live_cli" in payload and payload["live_cli"] != job.get("_use_real_cli", True):
                raise RuntimeError("Không thể xếp chung tin nhắn mô phỏng và thực thi thật.")
            if job.get("detached") and job.get("work_dir"):
                detached_target = (str(job["job_id"]), Path(str(job["work_dir"])))
                break
            q: list[dict] = job.setdefault("queued_followups", [])
            if len(q) >= 5:
                raise RuntimeError("Hàng đợi tin nhắn tiếp theo đã đầy (tối đa 5).")
            q.append(payload)
            new_q_len = len(q)
            job["state_rev"] = int(job.get("state_rev") or 0) + 1
            _push_chat_job_event_locked(job, "queued", {"queued_followups": new_q_len, "queued_count": new_q_len})
            cp_ref = job.get("_cp")
            persist_snapshot = _snapshot_chat_job_lifecycle_locked(job)
            serialized = _serialize_chat_job(job)
            break

    if detached_target is not None:
        target_jid, wdir = detached_target
        q_res = _chat_enqueue_followup_locked(wdir, payload, max_queue=5)
        if q_res is None:
            return None
        with _CHAT_JOBS_LOCK:
            j_det = _CHAT_JOBS.get(target_jid)
            # The worker already accepted this message under its queue lock. A
            # late acknowledgement must not tell the route to start a second job.
            if not j_det or j_det.get("status") != "running" or int(j_det.get("state_rev") or 0) > int(q_res["state_rev"]):
                return _serialize_chat_job(j_det or job)
            j_det["queued_followups"] = list(q_res["queued"])
            new_q_len = int(q_res["queued_count"])
            j_det["state_rev"] = max(int(j_det.get("state_rev") or 0), int(q_res["state_rev"]))
            _push_chat_job_event_locked(j_det, "queued", {"queued_followups": new_q_len, "queued_count": new_q_len})
            cp_ref = j_det.get("_cp")
            persist_snapshot = _snapshot_chat_job_lifecycle_locked(j_det)
            serialized = _serialize_chat_job(j_det)

    if serialized is not None and persist_snapshot is not None:
        _persist_chat_job_update(cp_ref, snapshot=persist_snapshot, only_if_active=True)
    return serialized


def _get_chat_job(conversation_id: str, job_id: str, *, cp: ControlPlaneRuntime | None = None) -> dict | None:
    with _CHAT_JOBS_LOCK:
        job = _CHAT_JOBS.get(job_id)
        if job and job.get("conversation_id") == conversation_id:
            return _serialize_chat_job(job)
    if cp is not None:
        try:
            row = cp.db.get_chat_job(job_id)
            if row and row.get("conversation_id") == conversation_id:
                return _serialize_persisted_chat_job(row)
        except Exception as exc:
            _LOGGER.warning(
                "chat_job_read_error %s",
                json.dumps(
                    {"event": "chat_job_read_error", "job_id": job_id, "error": f"{type(exc).__name__}: {exc}"[:300]},
                    ensure_ascii=False,
                ),
            )
    return None


def _assert_chat_idle_locked(conversation_id: str) -> None:
    if conversation_id in _SYNC_CHAT_TURNS or any(
        job.get("conversation_id") == conversation_id and job.get("status") in ("running", "cancelling")
        for job in _CHAT_JOBS.values()
    ):
        raise RuntimeError("Cuộc hội thoại này đang xử lý một yêu cầu. Hãy chờ hoặc bấm Dừng.")


@contextmanager
def _sync_chat_turn(conversation_id: str):
    """Share the admission lock with async jobs, without holding it during execution."""
    with _CHAT_JOBS_LOCK:
        _assert_chat_idle_locked(conversation_id)
        _SYNC_CHAT_TURNS.add(conversation_id)
    try:
        yield
    finally:
        with _CHAT_JOBS_LOCK:
            _SYNC_CHAT_TURNS.discard(conversation_id)


def _get_active_chat_job_for_conv(conversation_id: str) -> dict | None:
    with _CHAT_JOBS_LOCK:
        for job in reversed(list(_CHAT_JOBS.values())):
            if job.get("conversation_id") == conversation_id and job.get("status") in ("running", "cancelling"):
                return _serialize_chat_job(job)
    return None


def _list_active_chat_jobs(project_slug: str = "", *, summary_only: bool = False) -> list[dict]:
    slug_filter = str(project_slug or "").strip()
    out: list[dict] = []
    serializer = _serialize_chat_job_summary if summary_only else _serialize_chat_job
    with _CHAT_JOBS_LOCK:
        for job in reversed(list(_CHAT_JOBS.values())):
            if job.get("status") not in ("running", "cancelling"):
                continue
            if slug_filter and (job.get("project_slug") or "") != slug_filter:
                continue
            out.append(serializer(job))
    return out


def _cancel_chat_job_by_id(job_id: str) -> dict | None:
    return _cancel_chat_job_core(job_id, expected_conversation_id=None)


def _start_detached_chat_monitor(
    cp: ControlPlaneRuntime,
    *,
    job_id: str,
    work_dir: Path,
    slot_lease: dict | None = None,
    proc: subprocess.Popen[Any] | None = None,
    is_reattach: bool = False,
) -> threading.Thread:
    """Tail `events.ndjson` and watch detached worker lifecycle until completion or server shutdown."""
    slot_release_lock = threading.Lock()
    slot_released = False

    def _release_slot_once() -> None:
        nonlocal slot_released
        if slot_lease is None:
            return
        with slot_release_lock:
            if slot_released:
                return
            slot_released = True
        try:
            cp.governor.release_slot(slot_lease["lease_id"])
        except Exception:
            pass

    def _drain_events_file(events_path: Path, offset: int, *, emit_sse: bool) -> tuple[int, bool]:
        """Read complete NDJSON lines from `offset`; returns `(new_offset, saw_done)`."""
        saw_done = False
        if not events_path.is_file():
            return offset, False
        try:
            with open(events_path, "rb") as fh:
                fh.seek(offset)
                raw = fh.read()
        except OSError:
            return offset, False
        if not raw:
            return offset, False
        last_nl = raw.rfind(b"\n")
        if last_nl < 0:
            return offset, False
        complete = raw[: last_nl + 1]
        new_offset = offset + len(complete)
        for bline in complete.splitlines():
            line = bline.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            ev_type = str(rec.get("type") or "")
            data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
            with _CHAT_JOBS_LOCK:
                j = _CHAT_JOBS.get(job_id)
                if not j:
                    continue
                if ev_type == "progress":
                    _apply_chat_progress_locked(j, data, emit_sse=emit_sse)
                elif ev_type == "planning":
                    _apply_planning_event_locked(j, data, emit_sse=emit_sse)
                elif ev_type == "goal":
                    _apply_goal_event_locked(j, data, emit_sse=emit_sse)
                elif ev_type == "turn_complete":
                    _apply_detached_turn_complete_locked(j, data, emit_sse=emit_sse)
                elif ev_type == "done":
                    _apply_detached_terminal_locked(j, data, emit_sse=True)
                    saw_done = True
        return new_offset, saw_done

    def _finalize_from_exit_or_crash(exit_path: Path, *, crashed_reason: str = "") -> None:
        ex_data: dict | None = None
        if exit_path.is_file():
            try:
                raw_ex = json.loads(exit_path.read_text(encoding="utf-8"))
                if isinstance(raw_ex, dict):
                    ex_data = raw_ex
            except Exception:
                ex_data = None
        if ex_data is None:
            ex_data = {
                "status": "interrupted",
                "stage": "Tiến trình chạy chat nền dừng bất thường",
                "error": crashed_reason or "Detached chat worker terminated without exit.json",
                "interrupted_reason": crashed_reason or "Detached chat worker terminated without exit.json",
                "result_ok": False,
            }
        snap = None
        with _CHAT_JOBS_LOCK:
            j = _CHAT_JOBS.get(job_id)
            if j is not None:
                newly = _apply_detached_terminal_locked(j, ex_data, emit_sse=True)
                if newly:
                    snap = _snapshot_chat_job_lifecycle_locked(j)
        if snap is not None:
            _persist_chat_job_update(cp, snapshot=snap, only_if_active=False)

    events_path_init = work_dir / "events.ndjson"
    initial_offset = 0
    initial_done = False
    if is_reattach:
        # Synchronously replay prior events into RAM before returning so first HTTP/SSE snapshot is immediately warm
        initial_offset, initial_done = _drain_events_file(events_path_init, 0, emit_sse=False)

    def _monitor() -> None:
        events_path = events_path_init
        exit_path = work_dir / "exit.json"
        meta_path = work_dir / "meta.json"
        offset = initial_offset
        done = initial_done
        meta_synced = is_reattach
        detached_on_shutdown = False

        with _CHAT_JOBS_LOCK:
            j_init = _CHAT_JOBS.get(job_id)
            stop_ev = j_init.get("_monitor_stop") if j_init else None
            done_ev = j_init.get("_done_event") if j_init else None

        try:
            while not done:
                if stop_ev is not None and stop_ev.is_set():
                    detached_on_shutdown = True
                    return

                # Sync worker_pid/sig from meta.json once written by newly spawned worker
                if not meta_synced and meta_path.is_file():
                    try:
                        m = json.loads(meta_path.read_text(encoding="utf-8"))
                        if isinstance(m, dict) and m.get("worker_pid"):
                            with _CHAT_JOBS_LOCK:
                                j_m = _CHAT_JOBS.get(job_id)
                                if j_m is not None:
                                    j_m["worker_pid"] = int(m["worker_pid"])
                                    j_m["worker_start_sig"] = str(m.get("worker_start_sig") or j_m.get("worker_start_sig") or "")
                                    j_m["host_boot_id"] = str(m.get("host_boot_id") or j_m.get("host_boot_id") or "")
                            meta_synced = True
                    except Exception:
                        pass

                offset, saw_done = _drain_events_file(events_path, offset, emit_sse=True)
                if saw_done:
                    done = True
                    break

                if exit_path.is_file():
                    # Drain any trailing events written just before exit.json
                    offset, saw_done = _drain_events_file(events_path, offset, emit_sse=True)
                    if not saw_done:
                        _finalize_from_exit_or_crash(exit_path)
                    done = True
                    break

                # Check worker liveness
                worker_dead = False
                if proc is not None:
                    if proc.poll() is not None:
                        worker_dead = True
                else:
                    with _CHAT_JOBS_LOCK:
                        j_cur = _CHAT_JOBS.get(job_id)
                        wpid = j_cur.get("worker_pid") if j_cur else None
                        wsig = str(j_cur.get("worker_start_sig") or "") if j_cur else ""
                        wboot = str(j_cur.get("host_boot_id") or "") if j_cur else ""
                    if not _is_detached_worker_alive(wpid, wsig, wboot):
                        worker_dead = True

                if worker_dead:
                    # Re-check events.ndjson & exit.json one final time to eliminate race on exit
                    offset, saw_done = _drain_events_file(events_path, offset, emit_sse=True)
                    if not saw_done:
                        _finalize_from_exit_or_crash(exit_path)
                    done = True
                    break

                if stop_ev is not None:
                    if stop_ev.wait(timeout=0.06):
                        detached_on_shutdown = True
                        return
                else:
                    time.sleep(0.06)
        finally:
            if detached_on_shutdown:
                # Server is shutting down gracefully — intentionally detach live worker!
                if proc is not None and proc.poll() is None:
                    proc._child_created = False  # type: ignore[attr-defined]
            else:
                if proc is not None and proc.poll() is None:
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
                _release_slot_once()
                try:
                    cp.run_manager.dispatch_queued()
                except Exception:
                    pass
                try:
                    cp.db._discard_local_conn()
                except Exception:
                    pass
                if done_ev is not None:
                    done_ev.set()

    t = threading.Thread(target=_monitor, daemon=True, name=f"ChatJobMon-{job_id[-6:]}")
    with _CHAT_JOBS_LOCK:
        j_ref = _CHAT_JOBS.get(job_id)
        if j_ref is not None:
            j_ref["_monitor_thread"] = t
    t.start()
    return t


def _reattach_detached_chat_jobs(cp: ControlPlaneRuntime) -> list[str]:
    """Re-hydrate in-RAM `_CHAT_JOBS` entries & live monitors for detached workers that survived restart."""
    reattached: list[str] = []
    active_rows: list[dict] = []
    for st in ("running", "cancelling"):
        try:
            active_rows.extend(cp.db.list_chat_jobs(status=st, limit=200))
        except Exception:
            pass

    for row in active_rows:
        jid = str(row.get("job_id") or "")
        conv_id = str(row.get("conversation_id") or "")
        work_dir_str = str(row.get("work_dir") or "").strip()
        if not jid or not conv_id or not work_dir_str:
            continue
        with _CHAT_JOBS_LOCK:
            if jid in _CHAT_JOBS:
                continue
        work_dir = Path(work_dir_str)
        exit_path = work_dir / "exit.json"
        if exit_path.is_file():
            try:
                ex = json.loads(exit_path.read_text(encoding="utf-8"))
                ex_status = str(ex.get("status") or "completed")
                if ex_status not in ("completed", "cancelled", "failed", "interrupted"):
                    ex_status = "completed"
                ex_rev = max(int(row.get("state_rev") or 0) + 1, int(ex.get("state_rev") or 0))
                cp.db.update_chat_job(
                    jid,
                    status=ex_status,
                    mode=str(ex.get("mode") or row.get("mode") or "standard"),
                    queued_count=0,
                    finished_at=str(ex.get("finished_at_iso") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")),
                    interrupted_reason=str(ex.get("interrupted_reason") or ex.get("error") or ""),
                    state_rev=ex_rev,
                    only_if_active=False,
                    full_snapshot=True,
                )
            except Exception:
                pass
            continue

        worker_pid = row.get("worker_pid")
        worker_sig = str(row.get("worker_start_sig") or "").strip()
        host_boot = str(row.get("host_boot_id") or "").strip()
        if not _is_detached_worker_alive(worker_pid, worker_sig, host_boot):
            continue

        meta: dict = {}
        spec: dict = {}
        for path, target in ((work_dir / "meta.json", meta), (work_dir / "spec.json", spec)):
            if path.is_file():
                try:
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        target.update(loaded)
                except Exception:
                    pass
        q_state = _chat_read_queue_state(work_dir)
        started_iso = str(meta.get("started_at_iso") or row.get("started_at") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
        elapsed_prior_sec = _iso_elapsed_ms(started_iso) / 1000.0
        now_mono = time.monotonic()
        mode_str = str(meta.get("mode") or row.get("mode") or "standard")
        is_plan = mode_str == "planning"
        eff_status = "cancelling" if (row.get("status") == "cancelling" or q_state.get("cancelling")) else "running"

        slot_lease = None
        try:
            slot_lease = cp.governor.try_acquire_slot(
                "planning" if is_plan else "chat",
                jid,
                metadata={"conversation_id": conv_id, "reattached": True},
            )
        except Exception:
            slot_lease = None

        job_obj = {
            "job_id": jid,
            "conversation_id": conv_id,
            "project_slug": str(meta.get("project_slug") or spec.get("project_slug") or ""),
            "project_name": str(meta.get("project_name") or spec.get("project_name") or ""),
            "feature_id": str(meta.get("feature_id") or spec.get("feature_id") or ""),
            "conversation_title": str(meta.get("conversation_title") or spec.get("conversation_title") or "")[:120],
            "prompt_preview": str(meta.get("prompt_preview") or spec.get("prompt_preview") or "")[:140],
            "started_at_iso": started_iso,
            "status": eff_status,
            "mode": mode_str,
            "execution_mode": str(meta.get("execution_mode") or ("planning" if is_plan else "auto")),
            "adapter_id": str(meta.get("adapter_id") or spec.get("resolved_adapter") or ""),
            "model": str(meta.get("model") or spec.get("resolved_model") or ""),
            "stage": "Đã kết nối lại tiến trình chạy nền..." if eff_status == "running" else "Đang dừng tiến trình CLI...",
            "steps": 0,
            "preview": "",
            "stream_text": "",
            "stream_thoughts": "",
            "tool_events": [],
            "saw_tool_since_text": False,
            "queued_followups": list(q_state.get("queued") or []),
            "dropped_queued_count": 0,
            "dropped_queued_previews": [],
            "interrupted_reason": "",
            "state_rev": max(int(row.get("state_rev") or 0), int(q_state.get("state_rev") or 0)),
            "durability_degraded": False,
            "durability_error": "",
            "events": [],
            "event_seq": 0,
            "cond": threading.Condition(_CHAT_JOBS_LOCK),
            "planning_phase": "opening" if is_plan else "",
            "planning_round": 1 if is_plan else 0,
            "planning_total_rounds": int(meta.get("total_rounds") or spec.get("total_rounds") or 0),
            "participants_status": list(meta.get("initial_participants_status") or spec.get("initial_participants_status") or []),
            "goal_iteration": 1 if mode_str == "goal" else 0,
            "goal_max_iterations": int(meta.get("goal_max_iterations") or (spec.get("goal_config") or {}).get("max_iterations") or 0) if mode_str == "goal" else 0,
            "goal_status": "running" if mode_str == "goal" else "",
            "goal_text": str(meta.get("goal_text") or meta.get("prompt_preview") or "") if mode_str == "goal" else "",
            "messages_posted": 0,
            "started_at": float(meta.get("started_at") or time.time()),
            "started_mono": max(0.0, now_mono - elapsed_prior_sec),
            "finished_at": None,
            "finished_at_iso": None,
            "finished_mono": None,
            "cancel_event": threading.Event(),
            "error": "",
            "result": None,
            "detached": True,
            "_use_real_cli": bool(spec.get("use_real_cli", True)),
            "work_dir": str(work_dir),
            "worker_pid": int(worker_pid),
            "worker_start_sig": worker_sig,
            "host_boot_id": host_boot,
            "_cp": cp,
            "_done_event": threading.Event(),
            "_monitor_stop": threading.Event(),
        }
        with _CHAT_JOBS_LOCK:
            _CHAT_JOBS[jid] = job_obj
            _prune_chat_jobs_locked()
        _start_detached_chat_monitor(
            cp,
            job_id=jid,
            work_dir=work_dir,
            slot_lease=slot_lease,
            proc=None,
            is_reattach=True,
        )
        reattached.append(jid)
    # Best-effort prune of finished detached chat job temp dirs older than 7 days on WD_BLACK
    try:
        chat_jobs_root = cp.guard.config.review_snapshots_dir.parent / "sf-chat-jobs"
        if chat_jobs_root.is_dir():
            cutoff = time.time() - (7 * 86400)
            active_jids = set(reattached)
            with _CHAT_JOBS_LOCK:
                active_jids.update(
                    jid for jid, j in _CHAT_JOBS.items() if j.get("status") in ("running", "cancelling")
                )
            for child in chat_jobs_root.iterdir():
                if not child.is_dir() or child.name in active_jids:
                    continue
                try:
                    if child.stat().st_mtime < cutoff:
                        shutil.rmtree(child, ignore_errors=True)
                except OSError:
                    pass
    except Exception:
        pass
    return reattached


def _cp_verified_adapter_ids(cp: ControlPlaneRuntime | None, project_id: str = "") -> list[str] | None:
    if cp is None:
        return None
    try:
        caps = cp.db.list_adapter_capabilities()
        policy = cp.gov.get_or_create_project_policy(project_id) if project_id else {}
        allowed = set(policy.get("allowed_adapters") or [])
        return [
            str(c["adapter_id"]).strip()
            for c in caps
            if isinstance(c, dict) and int(c.get("production_enabled") or 0) == 1
            and str(c.get("adapter_id") or "").strip()
            and (not allowed or c["adapter_id"] in allowed)
        ]
    except Exception:
        # None means unrestricted in the API fallback resolver.
        return []


def _cp_get_gateway_cooldown_reason(cp: ControlPlaneRuntime | None, adapter_id: str) -> str:
    """Read active gateway-wide cooldown from shared SQLite `gateway_cooldowns`."""
    cooldown = read_gateway_cooldown(getattr(cp, "db", None), adapter_id)
    return (cooldown.reason or "gateway_cooldown")[:200] if cooldown else ""


def _observe_codex(
    cp: ControlPlaneRuntime | None, adapter_id: str, allow_skip: bool,
) -> tuple[GatewayCooldown | None, str]:
    if cp is None or adapter_id != "codex_local":
        return None, ""
    observed = read_gateway_cooldown(getattr(cp, "db", None), adapter_id, include_expired=True)
    if allow_skip and observed and observed.remaining > 1.0:
        return observed, (observed.reason or "gateway_cooldown")[:200]
    return observed, ""


def _cp_set_gateway_cooldown(
    cp: ControlPlaneRuntime | None,
    adapter_id: str,
    *,
    reason: str = "",
    failure_kind: str = "quota_exhausted",
    ttl_seconds: float = 1800.0,
    clear: bool = False,
) -> None:
    aid = str(adapter_id or "").strip()
    db = getattr(cp, "db", None)
    if clear:
        clear_gateway(db, aid, read_gateway_cooldown(db, aid, include_expired=True))
    else:
        until = datetime.now(timezone.utc) + timedelta(seconds=max(60.0, float(ttl_seconds)))
        save_gateway(
            db, aid, reason=reason or failure_kind, failure_kind=failure_kind,
            expires_at=until.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        )


def _record_codex_cooldown(
    cp: ControlPlaneRuntime | None, adapter_id: str, run: dict, *,
    observed: GatewayCooldown | None, skip_requested: bool,
) -> None:
    """Only an actual CLI attempt can change its cooldown."""
    if cp is None or adapter_id != "codex_local":
        return
    if run.get("failover_from"):
        kind = run.get("failover_kind")
        if not skip_requested and kind in ("quota_exhausted", "auth_error", "binary_unavailable"):
            _cp_set_gateway_cooldown(cp, adapter_id, reason=str(run.get("failover_reason") or kind), failure_kind=kind)
    elif run.get("ok"):
        clear_gateway(getattr(cp, "db", None), adapter_id, observed)


def _execute_tracked_cli_prompt(body: dict, *, cp: ControlPlaneRuntime | None = None) -> dict:
    """Wrap direct `/api/ai-cli/run` execution with unified ResourceGovernor slot admission & cancellation."""
    run_id = f"clirun-{secrets.token_hex(6)}"
    cancel_ev = threading.Event()
    now_mono = time.monotonic()
    started_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    prompt_raw = str(body.get("prompt") or "").strip()
    prompt_preview = redact_secrets(prompt_raw.splitlines()[0])[:140] if prompt_raw else ""

    slot_lease = None
    if cp is not None:
        slot_lease = cp.governor.try_acquire_slot(
            "cli_run",
            run_id,
            metadata={"adapter_id": str(body.get("adapter_id") or "").strip()},
        )

    entry = {
        "id": run_id,
        "adapter_id": str(body.get("adapter_id") or "").strip(),
        "model": str(body.get("model") or "").strip(),
        "project_slug": str(body.get("project_slug") or "").strip(),
        "execution_mode": str(body.get("execution_mode") or "auto").strip(),
        "prompt_preview": prompt_preview,
        "status": "running",
        "stage": "Đang chạy AI CLI...",
        "steps": 0,
        "started_mono": now_mono,
        "started_at": started_iso,
        "cancel_event": cancel_ev,
    }
    with _ACTIVE_CLI_RUNS_LOCK:
        _ACTIVE_CLI_RUNS[run_id] = entry

    def _on_prog(prog: dict) -> None:
        with _ACTIVE_CLI_RUNS_LOCK:
            cur = _ACTIVE_CLI_RUNS.get(run_id)
            if not cur:
                return
            if prog.get("adapter_id"):
                cur["adapter_id"] = str(prog["adapter_id"])[:80]
            if prog.get("model"):
                cur["model"] = str(prog["model"])[:100]
            if prog.get("stage"):
                cur["stage"] = str(prog["stage"])[:140]
            if prog.get("step"):
                cur["steps"] = int(cur.get("steps") or 0) + 1

    try:
        req_aid = str(body.get("adapter_id") or "").strip()
        req_mode = str(body.get("execution_mode") or "").strip().lower()
        is_probe = bool(body.get("_probe_mode", False))
        run_body = dict(body)
        if "enable_tools" not in run_body and not is_probe:
            run_body["enable_tools"] = True
        allow_codex_fb = (
            req_aid == "codex_local"
            and not is_probe
            and body.get("allow_api_fallback", True) is not False
        )
        observed, cooled_reason = _observe_codex(cp, req_aid, allow_codex_fb)
        res = cli_adapters.execute_prompt_with_codex_api_fallback(
            run_body,
            verified_adapter_ids=_cp_verified_adapter_ids(cp) if cp is not None else None,
            allow_api_fallback=allow_codex_fb,
            allow_write_fallback=not bool(run_body.get("readonly", False)) and req_mode != "review",
            skip_codex_cli=bool(cooled_reason),
            skip_reason=cooled_reason,
            cancel_event=cancel_ev,
            on_progress=_on_prog,
        )
        _record_codex_cooldown(cp, req_aid, res, observed=observed, skip_requested=bool(cooled_reason))
        return res
    finally:
        with _ACTIVE_CLI_RUNS_LOCK:
            _ACTIVE_CLI_RUNS.pop(run_id, None)
        if slot_lease is not None and cp is not None:
            cp.governor.release_slot(slot_lease["lease_id"])
            try:
                cp.run_manager.dispatch_queued()
            except Exception:
                pass


def _list_active_cli_runs(project_slug: str = "") -> list[dict]:
    slug_filter = str(project_slug or "").strip()
    now_mono = time.monotonic()
    out: list[dict] = []
    with _ACTIVE_CLI_RUNS_LOCK:
        for item in reversed(list(_ACTIVE_CLI_RUNS.values())):
            if slug_filter and (item.get("project_slug") or "") != slug_filter:
                continue
            elapsed_ms = max(0, int((now_mono - float(item.get("started_mono") or now_mono)) * 1000))
            out.append({
                "id": item["id"],
                "source": "cli_playground",
                "kind": "cli_playground",
                "project_slug": item.get("project_slug") or "factory",
                "project_name": item.get("project_slug") or "AI CLI",
                "feature_id": "",
                "conversation_id": "",
                "conversation_title": "",
                "prompt_preview": item.get("prompt_preview") or "",
                "execution_profile": "cli",
                "execution_mode": item.get("execution_mode") or "auto",
                "adapter_id": item.get("adapter_id") or "",
                "model": item.get("model") or "",
                "execution_status": item.get("status") or "running",
                "stage": item.get("stage") or "Đang chạy AI CLI...",
                "steps": int(item.get("steps") or 0),
                "queued_followups": 0,
                "planning_phase": "",
                "planning_round": 0,
                "planning_total_rounds": 0,
                "participants_status": [],
                "elapsed_ms": elapsed_ms,
                "started_at": item.get("started_at") or "",
                "cancellable": True,
            })
    return out


def _cancel_active_cli_run(run_id: str) -> dict | None:
    with _ACTIVE_CLI_RUNS_LOCK:
        item = _ACTIVE_CLI_RUNS.get(run_id)
        if not item:
            return None
        item["status"] = "cancelling"
        item["stage"] = "Đang dừng tiến trình CLI..."
        ev = item.get("cancel_event")
        if ev is not None:
            ev.set()
        return {"id": item["id"], "status": item["status"], "stage": item["stage"]}


def _iso_elapsed_ms(iso_str: str | None) -> int:
    if not iso_str:
        return 0
    try:
        s = str(iso_str).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0, int((datetime.now(timezone.utc) - dt).total_seconds() * 1000))
    except Exception:
        return 0


def _list_unified_active_runs(cp: ControlPlaneRuntime | None, *, project_slug: str = "") -> list[dict]:
    """Return every live/queued run across Chat/Planning jobs, direct AI CLI runs, and Control Plane SQLite runs."""
    slug_filter = str(project_slug or "").strip()
    unified: list[dict] = []

    for j in _list_active_chat_jobs(project_slug=slug_filter, summary_only=True):
        is_plan = j.get("mode") == "planning"
        is_goal = j.get("mode") == "goal"
        unified.append({
            "id": j["job_id"],
            "source": "chat_job",
            "kind": "planning" if is_plan else ("goal" if is_goal else "chat_qa"),
            "project_slug": j.get("project_slug") or "",
            "project_name": j.get("project_name") or j.get("project_slug") or "",
            "feature_id": j.get("feature_id") or "",
            "conversation_id": j.get("conversation_id") or "",
            "conversation_title": j.get("conversation_title") or "",
            "prompt_preview": j.get("prompt_preview") or "",
            "execution_profile": "planning" if is_plan else ("build" if is_goal else "investigate"),
            "execution_mode": j.get("execution_mode") or "auto",
            "adapter_id": j.get("adapter_id") or "",
            "model": j.get("model") or "",
            "execution_status": j.get("status") or "running",
            "stage": j.get("stage") or "",
            "steps": int(j.get("steps") or 0),
            "queued_followups": int(j.get("queued_followups") or 0),
            "planning_phase": j.get("planning_phase") or "",
            "planning_round": int(j.get("planning_round") or 0),
            "planning_total_rounds": int(j.get("planning_total_rounds") or 0),
            "participants_status": j.get("participants_status") or [],
            "goal_iteration": int(j.get("goal_iteration") or 0),
            "goal_max_iterations": int(j.get("goal_max_iterations") or 0),
            "elapsed_ms": int(j.get("elapsed_ms") or 0),
            "started_at": j.get("started_at") or "",
            "durability_degraded": bool(j.get("durability_degraded", False)),
            "cancellable": True,
        })

    unified.extend(_list_active_cli_runs(project_slug=slug_filter))

    if cp is not None:
        try:
            proj_id = None
            if slug_filter:
                pref = cp.db.get_project_by_slug(slug_filter)
                proj_id = pref["project_id"] if pref else "__none__"
            cp_rows = cp.db.list_active_runs(project_id=proj_id, limit=50)
            for r in cp_rows:
                st = str(r.get("execution_status") or "running")
                ref_ts = r.get("started_at") or r.get("created_at")
                stage_map = {
                    "queued": "Đang chờ slot thực thi...",
                    "claimed": "Đã nhận slot, chuẩn bị chạy...",
                    "starting": "Đang khởi chạy tiến trình...",
                    "running": "Đang thực thi trên Control Plane...",
                }
                unified.append({
                    "id": r["id"],
                    "source": "cp_run",
                    "kind": str(r.get("run_kind") or r.get("execution_profile") or "cp_run"),
                    "project_slug": r.get("project_slug") or "",
                    "project_name": r.get("project_name") or r.get("project_slug") or "",
                    "feature_id": r.get("feature_id") or "",
                    "conversation_id": r.get("conversation_id") or "",
                    "conversation_title": "",
                    "prompt_preview": str(r.get("work_item_title") or "")[:140],
                    "execution_profile": r.get("execution_profile") or "review",
                    "execution_mode": r.get("execution_profile") or "review",
                    "adapter_id": r.get("adapter_id") or "",
                    "model": r.get("model") or "",
                    "execution_status": st,
                    "stage": stage_map.get(st, "Đang xử lý..."),
                    "steps": 0,
                    "queued_followups": 0,
                    "planning_phase": "",
                    "planning_round": 0,
                    "planning_total_rounds": 0,
                    "participants_status": [],
                    "elapsed_ms": _iso_elapsed_ms(ref_ts),
                    "started_at": ref_ts or "",
                    "cancellable": st in ("queued", "claimed", "starting", "running"),
                })
        except Exception:
            pass
        try:
            unified.extend(cp.missions.list_live_runs(project_slug=slug_filter))
        except Exception:
            pass
        try:
            unified.extend(cp.kaizen.list_live_runs(project_slug=slug_filter))
        except Exception:
            pass

    unified.sort(key=lambda item: str(item.get("started_at") or ""), reverse=True)
    return unified


def _cancel_unified_active_run(cp: ControlPlaneRuntime, run_id: str) -> dict | None:
    chat_res = _cancel_chat_job_by_id(run_id)
    if chat_res is not None:
        return {"source": "chat_job", "id": run_id, "job": chat_res}
    cli_res = _cancel_active_cli_run(run_id)
    if cli_res is not None:
        return {"source": "cli_playground", "id": run_id, "run": cli_res}
    mission_res = cp.missions.cancel_live_run(run_id)
    if mission_res is not None:
        return {"source": "mission_agent", "id": run_id, "mission": mission_res}
    kaizen_res = cp.kaizen.cancel_live_run(run_id)
    if kaizen_res is not None:
        return {"source": "kaizen_director", "id": run_id, "kaizen": kaizen_res}
    try:
        cp_res = cp.run_manager.cancel_run(run_id)
        return {"source": "cp_run", "id": run_id, "run": cp_res}
    except ValueError:
        return None


def get_control_plane() -> ControlPlaneRuntime:
    global _CONTROL_PLANE
    with _CONTROL_PLANE_LOCK:
        if _CONTROL_PLANE is None:
            _CONTROL_PLANE = ControlPlaneRuntime(sf_root=SF_ROOT)
            _CONTROL_PLANE.compiler.status_provider = lambda slug: build_live_status_context_markdown(
                cp=_CONTROL_PLANE, project_slug=slug
            )
        return _CONTROL_PLANE


def _dispatch_telegram_chat_task(
    *,
    conversation_id: str,
    content: str,
    project_slug: str = "factory",
    on_complete=None,
) -> dict:
    """Bridge SoftwareFactory Telegram Agent task messages to Dashboard async chat jobs."""
    cp = get_control_plane()
    cp.ensure_initialized()
    job = _start_async_chat_job(
        cp,
        conversation_id=conversation_id,
        content=content,
        mode="auto",
        adapter_override="",
        model="",
        execution_profile=None,
        feature_id=None,
        use_real_cli=True,
    )
    jid = str(job.get("job_id") or "")
    if on_complete is not None and jid:
        def _watch() -> None:
            done_ev = None
            with _CHAT_JOBS_LOCK:
                jobj = _CHAT_JOBS.get(jid)
                if jobj is not None:
                    done_ev = jobj.get("_done_event")
            if done_ev is not None:
                done_ev.wait(timeout=1800.0)
            snap = _get_chat_job(conversation_id, jid, cp=cp) or {"job_id": jid, "status": "failed", "error": "Job state unavailable"}
            try:
                on_complete(snap)
            except Exception:
                pass

        threading.Thread(target=_watch, daemon=True, name=f"SFTelegramWatch-{jid[-6:]}").start()
    return job


def get_telegram_agent() -> SoftwareFactoryTelegramAgent:
    global _TELEGRAM_AGENT
    with _TELEGRAM_AGENT_LOCK:
        if _TELEGRAM_AGENT is None:
            cp = get_control_plane()
            _TELEGRAM_AGENT = SoftwareFactoryTelegramAgent(
                cp,
                sf_root=SF_ROOT,
                chat_dispatcher=_dispatch_telegram_chat_task,
                active_runs_provider=lambda slug="": _list_unified_active_runs(cp, project_slug=slug),
                cancel_run_handler=lambda rid: _cancel_unified_active_run(cp, rid),
            )
        return _TELEGRAM_AGENT


def _is_benign_timeout_stderr_line(line: str) -> bool:
    low = line.strip().lower()
    if not low:
        return True
    if low in ("error: interrupted", "interrupted"):
        return True
    if low == "reading additional input from stdin...":
        return True
    if "rmcp::transport::worker" in low and "authrequired" in low:
        return True
    return False


def _format_cli_failure_details(run: dict) -> tuple[str, str]:
    """Return (stderr_hint, partial_reply) suppressing redundant SIGTERM/MCP-startup noise on timeout."""
    timed_out = bool(run.get("timed_out"))
    raw_stderr = str(run.get("raw_stderr") or "").strip()
    if timed_out:
        meaningful_lines = [ln for ln in raw_stderr.splitlines() if not _is_benign_timeout_stderr_line(ln)]
        stderr_hint = "\n".join(meaningful_lines).strip()[:500]
    else:
        stderr_hint = raw_stderr[:500]
    partial_reply = str(run.get("reply") or "").strip()[:8000] if timed_out else ""
    return stderr_hint, partial_reply


def _format_timeout_suggestion(adapter_id: str) -> str:
    fast_examples = {
        "agy_local": "`gemini-4-neon-medium`, `gemini-4-carbon-medium`",
        "codex_local": "`gpt-6.3-astra`, `gpt-5.6-sol` (hoặc API `custom_api_9router` · `cx/gpt-6.3-astra`)",
        "claude_local": "`sonnet`, `haiku`",
        "gemini_local": "`gemini-2.5-flash`",
    }
    ex = fast_examples.get(str(adapter_id or "").strip())
    if ex:
        return (
            f"- Gợi ý: Có thể tăng **Idle Timeout** trong mục **AI CLI** (tối đa 3600s; khi CLI còn hoạt động sẽ tự gia hạn đến 8 giờ), "
            f"chia nhỏ yêu cầu hoặc chọn model nhanh hơn (vd: {ex}).\n"
        )
    return "- Gợi ý: Có thể tăng **Idle Timeout** trong mục **AI CLI** (tối đa 3600s; khi CLI còn hoạt động sẽ tự gia hạn đến 8 giờ), chia nhỏ yêu cầu hoặc chọn model nhanh hơn.\n"


def _format_permission_denied_reply(
    adapter_id: str,
    run: dict,
    *,
    execution_mode: str = "",
    agent_name: str = "",
    used_model: str = "",
    retry_prompt: str = "",
    is_planning: bool = False,
) -> tuple[str, dict] | None:
    """Build a clear Vietnamese permission-denied reply + structured metadata when CLI auto-denies a tool."""
    perm_info = cli_adapters.extract_permission_denial_info(run)
    if not perm_info:
        return None

    mode_key = cli_adapters.normalize_execution_mode(execution_mode) or ("review" if is_planning else "")
    mode_labels = {
        "review": "Request Review (chỉ đọc)",
        "auto": "Auto",
        "turbo": "Turbo",
    }
    mode_txt = "Planning (chỉ đọc)" if is_planning else mode_labels.get(mode_key, mode_key or "Auto")

    perms = perm_info.get("permissions") or []
    displays = perm_info.get("display_names") or []
    blocked_tools = perm_info.get("blocked_tools") or []
    blocked_cmds = [str(t.get("command") or "").strip() for t in blocked_tools if str(t.get("command") or "").strip()]
    blocked_other = [
        t for t in blocked_tools
        if not str(t.get("command") or "").strip() and (t.get("tool_name") or t.get("target"))
    ]
    settings_hint = str(perm_info.get("settings_hint") or "").strip()
    raw_msg = str(perm_info.get("raw_message") or "").strip()

    if perms:
        perm_summary = ", ".join(f"`{p}`" for p in perms)
        if displays:
            perm_summary += f" ({', '.join(displays)})"
    elif displays:
        perm_summary = ", ".join(f"`{d}`" for d in displays)
    else:
        perm_summary = "`command`"

    if agent_name:
        model_suffix = f" · `{used_model}`" if used_model else ""
        title = f"**🔒 {agent_name} (`{adapter_id}`{model_suffix}) không có quyền thực thi ({mode_txt})**"
    else:
        what = "thực thi lệnh" if (blocked_cmds or "command" in perms) else "thực thi thao tác"
        title = f"**🔒 Không có quyền {what} (`{adapter_id}` · chế độ `{mode_txt}`)**"

    lines = [
        title,
        "",
        f"Agent cần quyền **{perm_summary}** vượt ngoài phạm vi tự duyệt hiện tại, nhưng chế độ headless không thể hiện hộp thoại xin phép nên thao tác đã bị tự động từ chối.",
        "",
    ]

    if blocked_cmds:
        label = "- **Lệnh bị chặn:**" if len(blocked_cmds) == 1 else "- **Các lệnh bị chặn:**"
        lines.append(label)
        lines.append("```bash\n" + "\n".join(blocked_cmds) + "\n```")
    elif blocked_other:
        for item in blocked_other[:3]:
            tname = item.get("tool_name") or "tool"
            tgt = item.get("target") or ""
            lines.append(f"- **Thao tác bị chặn:** `{tname}`" + (f" (`{tgt}`)" if tgt else ""))
    elif raw_msg:
        lines.append(f"- **Chi tiết từ CLI:**\n```text\n{raw_msg}\n```")

    read_only_denial = (
        adapter_id == "agy_local" and not blocked_cmds and bool(perms)
        and set(perms) <= {"read_file", "view_file", "list_dir", "grep_search", "find_by_name"}
    )
    tips: list[str] = []
    if read_only_denial:
        tips.append("Kiểm tra đường dẫn và quyền đọc của dự án. Có thể thử lại trong cùng chế độ.")
        if any("/.git/" in str(t.get("target") or "") for t in blocked_other):
            tips.append("Dùng thông tin Git trong ngữ cảnh dự án. Kho mới có thể chưa có commit đầu tiên.")
    elif is_planning:
        tips.append("Chế độ **Planning** là chỉ đọc để thảo luận; hãy chuyển sang **Auto** hoặc **⚡ Turbo** ở khung chat để thực thi lệnh.")
    elif mode_key == "review":
        tips.append("Chế độ **Request Review** là chỉ đọc; hãy chuyển sang **Auto** (lệnh trong workspace) hoặc **⚡ Turbo** (`/turbo`) rồi thử lại.")
    elif mode_key != "turbo":
        tips.append("Kiểm tra lệnh và phạm vi ảnh hưởng. Chỉ chọn Turbo nếu bạn muốn tự duyệt các thao tác được chính sách dự án cho phép.")

    if settings_hint and not read_only_denial:
        tips.append(f"Quyền CLI yêu cầu là `{settings_hint}`.")

    if tips:
        lines.append("- **Cách xử lý:**")
        for tip in tips:
            lines.append(f"  - {tip}")

    meta = {
        "status": "error",
        "error_kind": "permission_denied",
        "denied_permissions": perms,
        "denied_commands": blocked_cmds,
        "settings_hint": "" if read_only_denial else settings_hint,
        "retry_prompt": retry_prompt if len(retry_prompt or "") <= 4000 else "",
    }
    return "\n".join(lines), meta


_VISUAL_INTENT_RE = re.compile(
    r"(?:\b(?:overview|summary|summarize|report|status|dashboard|health|metric|metrics|kpi|chart|graph|plot|slide|deck|slides|compare|comparison|benchmark|audit|breakdown|roadmap|timeline|ranking|trend|trends|analytics|stats|statistics|storage|table|diagram|visual|visualize)\b"
    r"|tổng\s*quan|tóm\s*tắt|báo\s*cáo|tình\s*trạng|trạng\s*thái|sức\s*khỏe|chỉ\s*số|biểu\s*đồ|đồ\s*thị|slide|so\s*sánh|đánh\s*giá|thống\s*kê|phân\s*bổ|phân\s*tích\s*(?:số\s*liệu|chi\s*tiết|tổng)|lộ\s*trình|xếp\s*hạng|xu\s*hướng|lập\s*bảng|bảng\s*so\s*sánh|trực\s*quan|dữ\s*liệu\s*ổ|dung\s*lượng)",
    re.I,
)


def _has_visual_intent(content: str) -> bool:
    txt = str(content or "").strip()
    if not txt:
        return False
    return bool(_VISUAL_INTENT_RE.search(txt))


def _resolve_planning_config_for_request(
    cp: Any,
    raw_cfg: dict | None,
    *,
    allowed_adapters: list[str] | None = None,
    user_goal: str = "",
    conv_plan_cfg: dict | None = None,
) -> dict:
    """Normalize a planning config, auto-assembling a cooldown-aware diverse roster when omitted."""
    eff_raw = planning_turn_config(raw_cfg, conv_plan_cfg)
    needs_auto = not (isinstance(eff_raw, dict) and eff_raw.get("participants"))
    cooled_a: set[str] = set()
    cooled_p: set[tuple[str, str]] = set()
    catalog: list[dict] | None = None
    if needs_auto:
        cooled_a, cooled_p = _cp_read_active_cooldowns(cp.db)
        try:
            listed = cli_adapters.list_adapters(refresh_models=False, include_runs=False)
            if isinstance(listed, dict) and isinstance(listed.get("adapters"), list):
                catalog = listed["adapters"]
        except Exception:
            catalog = None
    return normalize_planning_config(
        eff_raw,
        verified_adapters=cp.db.list_adapter_capabilities(),
        allowed_adapters=allowed_adapters,
        adapter_catalog=catalog,
        cooldown_adapters=cooled_a,
        cooldown_pairs=cooled_p,
        user_goal=user_goal,
    )


def normalize_visual_mode(raw: object, project_slug: str = "") -> str:
    """Resolve visual output policy: factory defaults to 'auto', sub-projects default to 'off'."""
    if isinstance(raw, bool):
        return "auto" if raw else "off"
    s = str(raw or "").strip().lower()
    if s in ("auto", "slide", "report", "chart", "off"):
        return s
    if s in ("on", "true", "1", "yes", "visual"):
        return "auto"
    if s in ("false", "0", "no", "none", "text"):
        return "off"
    return "auto" if str(project_slug or "").strip() == "factory" else "off"


def build_visual_prompt_instruction(
    project_slug: str,
    visual_mode: str,
    *,
    compact: bool = False,
    content: str = "",
) -> str:
    """Return token-efficient instructions for SoftwareFactory declarative visual blocks.

    In `auto` mode when `content` is supplied, inject visual schema only if the prompt expresses
    reporting/overview/comparison/chart/slide intent so routine coding turns pay zero token overhead.
    """
    mode = normalize_visual_mode(visual_mode, project_slug)
    if mode == "off":
        return ""
    if mode == "auto" and str(content or "").strip() and not _has_visual_intent(content):
        return ""

    if mode == "slide":
        directive = (
            "Visual Output (REQUIRED — Slide Mode): Present the core answer using a rich ```sf-slide JSON block "
            "(either a single slide with 2–4 complementary blocks or a 2–3 slide `deck`) plus a brief 1–2 sentence intro/takeaway."
        )
    elif mode == "report":
        directive = (
            "Visual Output (REQUIRED — Executive Report): Present the analysis using a ```sf-slide JSON block combining "
            "a KPI strip, comparison chart (`bar`/`donut`/`line`), a color-coded `table`, and a `callout` action box."
        )
    elif mode == "chart":
        directive = (
            "Visual Output (REQUIRED — Chart Mode): Include a focused ```sf-viz JSON chart block (`bar`, `donut`, or `line`) "
            "visualizing the key numbers, followed by concise bullet insights."
        )
    else:
        directive = (
            "Visual Output (Auto — Executive Dashboard Style): Whenever the user asks for an overview, status summary, "
            "comparison, audit, metrics, project health, storage/RAM/Control Plane report, findings breakdown, or roadmap, "
            "enhance your answer with a ```sf-slide (wide slide card/deck) or ```sf-viz JSON block alongside brief prose. "
            "For simple quick questions or pure code edits, answer in normal concise Markdown without forcing charts."
        )

    grounding = "Data integrity rule: ONLY plot verified real figures from the provided live context or workspace files; never invent numbers."

    if compact and mode == "auto":
        return (
            f"{directive} {grounding} "
            "Supported JSON types inside ```sf-slide / ```sf-viz: `slide`, `deck`, `kpi`, `bar`, `donut`, `line`, `table`, `callout`, `timeline`, `comparison`."
        )

    schema = (
        "Visual JSON format — wrap valid JSON (strict double quotes, no comments/trailing commas) in ```sf-slide or ```sf-viz:\n"
        "- Single slide (expands wide): {\"type\":\"slide\",\"kicker\":\"FACTORY BRIEF\",\"title\":\"...\",\"subtitle\":\"...\",\"badge\":\"...\",\"tone\":\"accent|green|yellow|red\",\"blocks\":[...],\"footer\":\"...\"}\n"
        "- Multi-slide deck: {\"type\":\"deck\",\"title\":\"...\",\"slides\":[{\"tab\":\"Tổng quan\",\"title\":\"...\",\"blocks\":[...]}]}\n"
        "- Block types (set \"span\":1 for half-width side-by-side in 2-col grid, or \"span\":\"full\" for full-width):\n"
        "  * kpi: {\"type\":\"kpi\",\"items\":[{\"label\":\"...\",\"value\":\"15\",\"unit\":\"projects\",\"delta\":\"+2\",\"badge\":\"ok\",\"tone\":\"green\",\"note\":\"...\",\"progress\":93}]}\n"
        "  * bar: {\"type\":\"bar\",\"title\":\"...\",\"orientation\":\"horizontal|vertical\",\"unit\":\"...\",\"max\":100,\"items\":[{\"label\":\"...\",\"value\":94,\"tone\":\"green\",\"badge\":\"healthy\"}]}\n"
        "  * donut: {\"type\":\"donut\",\"title\":\"...\",\"unit\":\"...\",\"centerValue\":\"15\",\"centerLabel\":\"Tổng\",\"items\":[{\"label\":\"Active\",\"value\":2,\"tone\":\"green\"}]}\n"
        "  * line: {\"type\":\"line\",\"title\":\"...\",\"unit\":\"...\",\"labels\":[\"T1\",\"T2\"],\"series\":[{\"name\":\"...\",\"tone\":\"accent\",\"values\":[10,20]}]}\n"
        "  * table: {\"type\":\"table\",\"title\":\"...\",\"columns\":[{\"key\":\"p\",\"label\":\"Project\"},{\"key\":\"h\",\"label\":\"Health\",\"type\":\"bar\"},{\"key\":\"s\",\"label\":\"Status\",\"type\":\"badge\"}],\"rows\":[{\"p\":\"...\",\"h\":\"94/100\",\"s\":\"healthy\",\"_tone\":\"ok\"}]}\n"
        "  * callout: {\"type\":\"callout\",\"tone\":\"warn\",\"title\":\"...\",\"text\":\"...\",\"bullets\":[\"...\"]}\n"
        "  * timeline: {\"type\":\"timeline\",\"title\":\"...\",\"items\":[{\"title\":\"...\",\"status\":\"done|active|warn|pending\",\"meta\":\"...\",\"desc\":\"...\"}]}\n"
        "  * comparison: {\"type\":\"comparison\",\"title\":\"...\",\"items\":[{\"title\":\"Phương án A\",\"recommended\":true,\"pros\":[\"...\"],\"cons\":[\"...\"]}]}\n"
        "- Semantic tones: accent, green, yellow, red, purple, cyan, orange, neutral."
    )
    return f"{directive}\n{grounding}\n{schema}"


_STALE_SESSION_ERR_RE = re.compile(
    r"(?:conversation\s+[\"']?[^\s\"']+[\"']?\s+not\s+found"
    r"|no\s+(?:conversation|rollout|session|thread)\s+found"
    r"|thread\s+(?:id\s+)?[^\s]+\s+not\s+found"
    r"|session\s+(?:id\s+)?[\"']?[^\s\"']*[\"']?\s*not\s+found"
    r"|invalid\s+session\s+(?:id|identifier)"
    r"|error\s+resuming\s+session"
    r"|unknown\s+(?:conversation|session))",
    re.IGNORECASE,
)


def _is_stale_session_error(run: dict) -> bool:
    """Return True when a CLI run failed specifically because the resumed session ID no longer exists."""
    if not isinstance(run, dict) or run.get("ok") or run.get("cancelled") or run.get("timed_out"):
        return False
    if run.get("tool_events") or run.get("reply"):
        return False
    haystack = "\n".join(str(run.get(k) or "") for k in ("error", "raw_stderr"))
    return bool(_STALE_SESSION_ERR_RE.search(haystack))


def _make_tool_step_collector(inner_on_progress):
    """Wrap `on_progress` to collect compact deduplicated tool steps for persisted chat message metadata."""
    collected: list[dict[str, str]] = []

    def _record_event(te: dict[str, Any]) -> None:
        tid = str(te.get("id") or "")
        compact = {
            "id": tid,
            "name": str(te.get("name") or "tool")[:48],
            "state": str(te.get("state") or "done")[:16],
            "label": str(te.get("label") or te.get("name") or "tool")[:120],
            "detail": str(te.get("detail") or "")[:140],
        }
        rid = str(te.get("resource_id") or "").strip()
        if rid and compact["state"] == "done":
            compact["resource_id"] = rid[:120]
        if tid:
            for idx in range(len(collected) - 1, -1, -1):
                if collected[idx].get("id") == tid:
                    if "resource_id" not in compact and compact["state"] == "done" and collected[idx].get("resource_id"):
                        compact["resource_id"] = collected[idx]["resource_id"]
                    collected[idx] = compact
                    return
        collected.append(compact)
        if len(collected) > 30:
            del collected[:-30]

    def _wrapped(prog: dict[str, Any]) -> None:
        if isinstance(prog, dict):
            te = prog.get("tool_event")
            if isinstance(te, dict):
                _record_event(te)
        if inner_on_progress is not None:
            inner_on_progress(prog)

    def _finalize(run: dict[str, Any] | None = None) -> list[dict[str, str]]:
        if not collected and isinstance(run, dict) and isinstance(run.get("tool_events"), list):
            for te in run["tool_events"]:
                if isinstance(te, dict):
                    _record_event(te)
        return [dict(item) for item in collected]

    return _wrapped, _finalize


_CHAT_BROWSER_RULES = (
    " If browser work is requested and enabled, use only sf-tool-broker with Chrome shared. "
    "Start with chrome_list_pages, then chrome_new_page. Use its pageId for every further operation "
    "and close only your own tabs with chrome_close_page. Never access personal profiles or secrets. "
    "Stop for user login, verification, CAPTCHA, legal or billing confirmation."
)


def _make_chat_qa_responder(
    *,
    cp: ControlPlaneRuntime | None = None,
    cancel_event: threading.Event | None = None,
    shutdown_event: threading.Event | None = None,
    on_progress=None,
    timeout_seconds: int | None = None,
):
    """Bridge Persistent Project Agent Chat turns to local verified CLI adapters
    using Codex/Antigravity execution modes (`review` | `auto` | `turbo`)
    with unified Control Plane token/cache telemetry recording."""
    def _respond(handoff_ctx: dict) -> dict:
        adapter_id = str(handoff_ctx.get("adapter_id") or "")
        proj = handoff_ctx.get("project") or {}
        slug = str(proj.get("slug") or "")
        cwd = str(proj.get("canonical_path") or SF_ROOT)
        content = str(handoff_ctx.get("content") or "").strip()
        compiled = handoff_ctx.get("compiled_context") or {}
        prompt_ctx = str(compiled.get("prompt_context") or "").strip()
        context_mode = str(handoff_ctx.get("context_mode") or "")
        raw_sid = str(handoff_ctx.get("native_session_id") or "")
        feature_id = handoff_ctx.get("feature_id")
        req_model = str(handoff_ctx.get("model") or "").strip()
        conv_id = str(handoff_ctx.get("conversation_id") or "")
        exec_mode = cli_adapters.normalize_execution_mode(
            str(handoff_ctx.get("execution_mode") or "auto")
        ) or "auto"
        is_single_plan = str(handoff_ctx.get("plan_mode") or "").strip().lower() == "single"
        visual_mode = normalize_visual_mode(handoff_ctx.get("visual_mode"), slug)
        if is_single_plan:
            exec_mode = "review"
        is_review = exec_mode == "review"
        mode_labels = {
            "review": "Plan (1 model)" if is_single_plan else "Request Review",
            "auto": "Auto",
            "turbo": "Turbo",
        }
        mode_label = mode_labels.get(exec_mode, "Auto")

        # Only pass real CLI session IDs to --resume / --conversation (never synthetic sess_* / plan_* IDs)
        resume_sid = (
            raw_sid
            if (context_mode == "native_resume" and is_real_cli_session_id(raw_sid))
            else ""
        )

        shown_ids = []

        def _build_prompt(use_resume: bool, ctx_text: str) -> str:
            shown_ids.clear()
            tool_note = ""
            if adapter_id == "agy_local" and is_review:
                tool_note = " " + _readonly_tool_instruction(adapter_id)
            elif adapter_id == "agy_local" and exec_mode == "auto":
                tool_note = (
                    " For Git status prefer git status --short --branch. If HEAD has no commit yet, "
                    "report that and inspect workspace files. Do not open protected Git internals."
                )
            if not is_review:
                tool_note += _CHAT_BROWSER_RULES
            if use_resume:
                if is_single_plan:
                    mode_tag = build_single_plan_prompt_instruction(slug)
                elif is_review:
                    mode_tag = "Mode: Request Review (read-only) — inspect, analyze, and propose changes/plan for user approval without modifying files"
                elif exec_mode == "turbo":
                    mode_tag = "Mode: Turbo (full-auto) — execute end-to-end autonomously (edit files, run commands/tests, verify)"
                else:
                    mode_tag = "Mode: Auto (workspace) — inspect, edit files, and run safe workspace commands as needed"
                viz_instr = build_visual_prompt_instruction(slug, visual_mode, compact=True, content=content)
                viz_block = f"\n\n{viz_instr}" if viz_instr else ""
                res_delta_block = ""
                if cp is not None and hasattr(cp, "scout") and content:
                    try:
                        seen_ids = _get_conv_injected_resources(conv_id)
                        delta_txt, new_ids = cp.scout.build_turn_resource_delta(
                            project_slug=slug,
                            query=content,
                            already_injected_ids=seen_ids,
                            surface="chat_resume",
                            record_attribution=True,
                        )
                        if delta_txt:
                            res_delta_block = f"\n\n{delta_txt}"
                            shown_ids.extend(new_ids)
                    except Exception:
                        res_delta_block = ""
                return (
                    f"[SoftwareFactory · project `{slug}` · {mode_tag}] "
                    f"Respond in the user's language using concise Markdown.{tool_note}{viz_block}{res_delta_block}\n\n"
                    f"{content}"
                )
            shown_ids.extend(resource_feedback.from_refs(compiled, ctx_text))
            if is_single_plan:
                mode_instruction = build_single_plan_prompt_instruction(slug)
            elif is_review:
                mode_instruction = (
                    "Mode: Request Review (Read-only). Inspect files and analyze the codebase as needed, "
                    "then present a clear diagnosis, plan, or proposed diff for the user to review before applying changes. "
                    "Do NOT modify or create repository files and do NOT run mutating commands. "
                    "Reply in the same language as the user using clean Markdown."
                )
            elif exec_mode == "turbo":
                mode_instruction = (
                    "Mode: Turbo (Full Auto). Execute the user's request end-to-end autonomously inside the workspace: "
                    "inspect, edit files and run tests. Use Docker and managed Chrome shared only where policy allows. "
                    "Respect repository rules and required human confirmations. "
                    "Reply in the same language as the user using clean Markdown."
                )
            else:
                mode_instruction = (
                    "Mode: Auto (Workspace). You may inspect/edit project files and run workspace checks. "
                    "For Docker and managed Chrome shared, use only the available broker tools within policy. "
                    "Respect repository rules and required human confirmations. Verify changes and reply in the user's language."
                )
            if slug == "factory":
                header_lines = [
                    "You are the SoftwareFactory Control & Engineering Assistant overseeing the entire SoftwareFactory workspace and all managed projects.",
                    f"Use the Live SoftwareFactory Dashboard Status below as context. {mode_instruction}",
                ]
            else:
                header_lines = [
                    f"You are the SoftwareFactory Engineering Assistant for project `{slug}`"
                    + (f" (feature `{feature_id}`)" if feature_id else "") + ".",
                    mode_instruction,
                ]
            parts = ["\n".join(header_lines) + tool_note]
            viz_instr = build_visual_prompt_instruction(slug, visual_mode, compact=False, content=content)
            if viz_instr:
                parts.append(f"## Visual Report & Slide Templates\n{viz_instr}")
            if ctx_text:
                parts.append(f"## Compiled Project & Thread Context\n{ctx_text}")
            parts.append(f"## Current User Message\n{content}")
            return "\n\n".join(parts)

        if adapter_id == "codex_local" and (not req_model or req_model.lower().startswith("cx/")):
            req_model = cli_adapters.CODEX_ASTRA_MODEL
        elif cli_adapters.is_codex_proxy_api_adapter(adapter_id) and not req_model:
            req_model = cli_adapters.resolve_astra_model_for_adapter(adapter_id)

        prompt = _build_prompt(bool(resume_sid), prompt_ctx)

        wrapped_progress, finalize_tool_steps = _make_tool_step_collector(on_progress)

        if wrapped_progress is not None:
            try:
                wrapped_progress({"stage": f"Đang khởi chạy {adapter_id} ({mode_label})...", "step": False})
            except Exception:
                pass

        eff_timeout = (
            int(timeout_seconds)
            if timeout_seconds is not None
            else cli_adapters.resolve_effective_timeout(
                adapter_id,
                default_seconds=420 if is_review else 600,
            )
        )

        def _fresh_prompt() -> str:
            """Rebuild history only when a stale session or API fallback needs it."""
            nonlocal compiled
            if not prompt_ctx and resume_sid and cp is not None and conv_id:
                det = cp.chat.get_conversation_detail(conv_id)
                msgs = det["messages"] if det else []
                current_id = handoff_ctx.get("human_message_id")
                compiled = cp.compiler.compile_context(
                    project_dir=cwd,
                    project_slug=slug,
                    feature_id=feature_id,
                    execution_profile=str(handoff_ctx.get("execution_profile") or "build"),
                    conversation_history=[m for m in msgs if current_id is None or m.get("id") != current_id],
                    token_budget=int(compiled.get("budget_tokens") or 6000),
                    resource_query=content,
                    resource_surface="chat",
                )
            return _build_prompt(False, str(compiled.get("prompt_context") or "").strip())

        can_codex_api_fb = adapter_id == "codex_local"
        observed, codex_cooled_reason = _observe_codex(cp, adapter_id, can_codex_api_fb)
        chat_http_note = (
            "HTTP API AGENT MODE (READ-ONLY WORKSPACE TOOLS): "
            "Use the attached read-only workspace tools (list_dir, find_files, grep_search, read_file, workspace_stats) "
            "and read-only Broker tools (`sf_tools_list`, `sf_tool_call`) to inspect real project files before answering. Do NOT modify files."
            if is_review
            else (
                "HTTP API AGENT MODE (WORKSPACE): "
                "Use workspace tools (list_dir, find_files, grep_search, read_file, workspace_stats, "
                "edit_file, write_file, run_command) and only authorized Broker tools "
                "(`sf_tools_list`, `sf_tool_call` for `sf_docker_*`, `sf_chrome_*`, and `chrome_*` DevTools browser control) directly."
            )
        )

        run = cli_adapters.execute_prompt_with_codex_api_fallback(
            {
                "adapter_id": adapter_id,
                "prompt": prompt,
                "model": req_model,
                "cwd": cwd,
                "project_slug": slug,
                "conversation_id": conv_id,
                "session_id": resume_sid,
                "timeout_seconds": eff_timeout,
                "readonly": is_review,
                "execution_mode": exec_mode,
                "enable_tools": True,
            },
            verified_adapter_ids=_cp_verified_adapter_ids(cp, proj.get("project_id")),
            allow_api_fallback=can_codex_api_fb,
            allow_write_fallback=not is_review,
            skip_codex_cli=bool(codex_cooled_reason),
            skip_reason=codex_cooled_reason,
            http_prompt=_fresh_prompt if resume_sid else prompt,
            http_context_note=chat_http_note,
            cancel_event=cancel_event,
            on_progress=wrapped_progress,
        )

        # Automatic self-healing when a previously valid CLI session no longer exists:
        # drop stale session_id, recompile full thread context if fastpath skipped it, and retry once.
        session_reset = False
        if resume_sid and not run.get("failover_from") and _is_stale_session_error(run):
            session_reset = True
            if adapter_id == "agy_local" and conv_id:
                try:
                    cli_adapters._AGY_POOL.close_conversation(conv_id)
                except Exception:
                    pass
            if wrapped_progress is not None:
                try:
                    wrapped_progress({
                        "stage": f"Phiên {adapter_id} cũ không còn tồn tại — đang tạo phiên mới với đầy đủ ngữ cảnh...",
                        "step": False,
                    })
                except Exception:
                    pass
            retry_prompt = _fresh_prompt()
            observed, codex_cooled_reason = _observe_codex(cp, adapter_id, allow_skip=False)
            run = cli_adapters.execute_prompt_with_codex_api_fallback(
                {
                    "adapter_id": adapter_id,
                    "prompt": retry_prompt,
                    "model": req_model,
                    "cwd": cwd,
                    "project_slug": slug,
                    "conversation_id": conv_id,
                    "session_id": "",
                    "timeout_seconds": eff_timeout,
                    "readonly": is_review,
                    "execution_mode": exec_mode,
                    "enable_tools": True,
                },
                verified_adapter_ids=_cp_verified_adapter_ids(cp, proj.get("project_id")),
                allow_api_fallback=can_codex_api_fb,
                allow_write_fallback=not is_review,
                http_prompt=retry_prompt,
                http_context_note=chat_http_note,
                cancel_event=cancel_event,
                on_progress=wrapped_progress,
            )

        _record_codex_cooldown(cp, adapter_id, run, observed=observed, skip_requested=bool(codex_cooled_reason))

        actual_adapter_id = str(run.get("adapter_id") or adapter_id).strip() or adapter_id
        run_sid = str(run.get("session_id") or "").strip()
        # An HTTP fallback did not advance the local thread. Reconstruct next turn.
        if run.get("failover_from"):
            session_reset = True
            returned_sid = ""
        elif session_reset:
            returned_sid = run_sid if (run.get("ok") and is_real_cli_session_id(run_sid)) else ""
        else:
            returned_sid = run_sid or raw_sid
        used_model = str(run.get("model") or req_model or "").strip()
        failover_meta = (
            {
                "failover_from": str(run.get("failover_from") or ""),
                "failover_reason": str(run.get("failover_reason") or ""),
                "failover_adapter_id": actual_adapter_id,
            }
            if run.get("failover_from")
            else {}
        )

        if conv_id and shown_ids:
            _record_conv_injected_resources(conv_id, list(shown_ids))
        # Record conversational turn into unified Control Plane `runs` ledger for KPI & daily budgets
        if cp is not None and proj.get("project_id"):
            recorded = cp.db.record_conversational_run(
                project_id=str(proj["project_id"]),
                feature_id=feature_id,
                conversation_id=conv_id or None,
                adapter_id=actual_adapter_id,
                model=used_model,
                run_kind="chat_qa",
                title=redact_secrets(content)[:100] or "Chat Q&A",
                repo_root=cwd,
                execution_cwd=cwd,
                ok=bool(run.get("ok")),
                cancelled=bool(run.get("cancelled")),
                timed_out=bool(run.get("timed_out")),
                duration_ms=run.get("duration_ms"),
                usage=run.get("usage") or {},
                session_id=returned_sid,
                error_message=str(run.get("error") or ""),
                context_tokens_est=compiled.get("context_tokens_est"),
            )
            if isinstance(recorded, dict):
                observed_events = run.get("tool_events") or finalize_tool_steps(run)
                resource_feedback.observe(cp.db, recorded.get("run_id"), slug, "chat", shown_ids,
                                          events=observed_events, run_id=recorded.get("run_id"))
        if run.get("cancelled"):
            is_srv_shutdown = bool(shutdown_event is not None and shutdown_event.is_set())
            return {
                "reply": (
                    "⚡ Phiên xử lý bị gián đoạn do server Dashboard khởi động lại (không phải bạn bấm dừng)."
                    if is_srv_shutdown
                    else "⏹️ Đã dừng xử lý theo yêu cầu."
                ),
                "native_session_id": returned_sid,
                "model": used_model,
                "cancelled": not is_srv_shutdown,
                "interrupted": is_srv_shutdown,
                "reset_session": session_reset,
            }
        if run.get("ok"):
            reply = str(run.get("reply") or "").strip()
            if not reply:
                return {
                    "ok": False, "reply": "Mô hình không trả về nội dung.", "model": used_model,
                    "metadata": {"status": "error", "error_kind": "empty_reply"},
                }
            out_ok: dict[str, Any] = {
                "reply": reply,
                "native_session_id": returned_sid,
                "model": used_model,
                "reset_session": session_reset,
            }
            tool_steps = finalize_tool_steps(run)
            combined_meta: dict[str, Any] = {
                "context_mode": "native_resume" if resume_sid and not session_reset else "context_compiler_reconstructed",
            }
            if failover_meta:
                combined_meta.update(failover_meta)
            if tool_steps:
                combined_meta["tool_steps"] = tool_steps
            if combined_meta:
                out_ok["metadata"] = combined_meta
            return out_ok

        perm_formatted = _format_permission_denied_reply(
            adapter_id,
            run,
            execution_mode=exec_mode,
            used_model=used_model,
            retry_prompt=content,
        )
        if perm_formatted is not None:
            perm_md, perm_meta = perm_formatted
            return {
                "reply": perm_md,
                "native_session_id": returned_sid,
                "model": used_model,
                "reset_session": session_reset,
                "metadata": perm_meta,
            }

        err = str(run.get("error") or f"exit code {run.get('exit_code')}").strip()
        stderr_hint, partial_reply = _format_cli_failure_details(run)
        err_md = (
            f"**⚠️ Không thể nhận phản hồi từ `{adapter_id}`**\n\n"
            f"- Lỗi: `{err}`\n"
            + (f"- Chi tiết:\n```text\n{stderr_hint}\n```\n" if stderr_hint else "")
            + (
                _format_timeout_suggestion(adapter_id)
                if run.get("timed_out")
                else "\nKiểm tra kết nối / đăng nhập CLI tại mục **AI CLI** hoặc chọn adapter khác ngay trong khung chat."
            )
            + (
                f"\n---\n\n*Nội dung đã sinh trước khi chạm giới hạn thời gian (chưa hoàn tất):*\n\n{partial_reply}"
                if partial_reply
                else ""
            )
        )
        return {
            "reply": err_md,
            "native_session_id": "",
            "model": used_model,
            "reset_session": True,
            "metadata": {
                "status": "error",
                "error_kind": "timeout" if run.get("timed_out") else "cli_error",
            },
        }

    return _respond


def _make_chat_work_item_executor(cp: ControlPlaneRuntime):
    """Execute Chat-dispatched Work Items through real Control Plane ReviewRunner / FixRunner."""
    def _execute(handoff_ctx: dict) -> dict:
        proj = handoff_ctx.get("project") or {}
        slug = str(proj.get("slug") or "")
        feature_id = str(handoff_ctx.get("feature_id") or "").strip()
        profile = str(handoff_ctx.get("execution_profile") or "fix").strip()
        adapter_id = str(handoff_ctx.get("adapter_id") or "").strip()
        model = str(handoff_ctx.get("model") or "").strip()
        content = str(handoff_ctx.get("content") or "").strip()
        conv_id = str(handoff_ctx.get("conversation_id") or "").strip() or None

        # Auto-pick default feature if conversation isn't bound to one yet
        if not feature_id:
            try:
                idx_path = Path(str(proj.get("canonical_path") or "")) / "project-os" / "verification" / "feature-index.json"
                if idx_path.is_file():
                    idx_data = json.loads(idx_path.read_text(encoding="utf-8"))
                    feats = idx_data.get("features") if isinstance(idx_data, dict) else idx_data
                    if isinstance(feats, list) and feats:
                        first = feats[0]
                        feature_id = str(first.get("id") or "") if isinstance(first, dict) else ""
            except Exception:
                feature_id = ""

        if feature_id and profile == "review":
            try:
                run = cp.review_runner.start_feature_review(
                    project_slug=slug,
                    feature_id=feature_id,
                    adapter_override=adapter_id,
                    model=model,
                    custom_instructions=content,
                    origin_surface="chat",
                )
                wi = cp.db.get_work_item(run["work_item_id"])
                return {
                    "work_item": wi,
                    "run": run,
                    "reply": (
                        f"🚀 Đã khởi chạy **Read-Only Review** cho `{slug}/{feature_id}` qua Control Plane "
                        f"(Work Item `{run['work_item_id']}`, Run `{run['id']}`, adapter `{run['adapter_id']}`).\n\n"
                        "Bạn có thể bấm **🔎 Replay** hoặc mở **Control Plane** để theo dõi tiến trình & kết quả."
                    ),
                }
            except Exception as exc:
                wi = cp.db.create_work_item(
                    project_id=proj["project_id"],
                    feature_id=feature_id or None,
                    execution_profile=profile,
                    title=content[:120] or "Chat review",
                    origin_surface="chat",
                    conversation_id=conv_id,
                )
                return {
                    "work_item": wi,
                    "run": None,
                    "reply": f"⚠️ Đã tạo Work Item `{wi['id']}` nhưng chưa tự khởi chạy Review được: `{exc}`",
                }

        if feature_id and profile in ("fix", "build"):
            try:
                run = cp.fix_runner.start_feature_fix(
                    project_slug=slug,
                    feature_id=feature_id,
                    instructions=content,
                    execution_profile=profile,
                    origin_surface="chat",
                    adapter_override=adapter_id,
                    model=model,
                    conversation_id=conv_id,
                )
                wi = cp.db.get_work_item(run["work_item_id"])
                return {
                    "work_item": wi,
                    "run": run,
                    "reply": (
                        f"⚡ Đã khởi chạy **`{profile}`** trong Git Worktree + Seatbelt Sandbox cho `{slug}/{feature_id}` "
                        f"(Work Item `{run['work_item_id']}`, Run `{run['id']}`, adapter `{run['adapter_id']}`).\n\n"
                        "Sau khi agent hoàn tất và vượt qua H1/H2/H3, bạn có thể duyệt **🔀 Diff & Merge** ngay tại đây."
                    ),
                }
            except Exception as exc:
                wi = cp.db.create_work_item(
                    project_id=proj["project_id"],
                    feature_id=feature_id or None,
                    execution_profile=profile,
                    title=content[:120] or f"Chat {profile}",
                    origin_surface="chat",
                    conversation_id=conv_id,
                )
                return {
                    "work_item": wi,
                    "run": None,
                    "reply": (
                        f"⚠️ Đã tạo Work Item `{wi['id']}` (`{profile}`), nhưng chưa thể tự chạy trong Worktree: `{exc}`.\n"
                        "Kiểm tra repo git sạch & adapter đã verify trong **Control Plane**."
                    ),
                }

        # Fallback when project has no feature-index.json yet
        wi = cp.db.create_work_item(
            project_id=proj["project_id"],
            feature_id=None,
            execution_profile=profile,
            title=content[:120] or f"Chat {profile}",
            origin_surface="chat",
            conversation_id=conv_id,
        )
        return {
            "work_item": wi,
            "run": None,
            "reply": (
                f"📋 Đã tạo Work Item `{wi['id']}` (`{profile}`) cho dự án `{slug}`.\n"
                "Dự án chưa chọn `feature_id` (hoặc chưa có `feature-index.json`), hãy chọn Feature cụ thể để chạy tự động trong Worktree."
            ),
        }

    return _execute


def _make_planning_agent_responder(
    *,
    cp: ControlPlaneRuntime | None = None,
    shutdown_event: threading.Event | None = None,
    timeout_seconds: int | None = None,
):
    """Bridge one Multi-Agent Planning / Auto-Execute / Post-Exec Review turn to a verified local CLI adapter,
    enforcing read-only mode during debate/review and the selected workspace permission during execution,
    while preserving per-participant / executor sessions and recording token telemetry."""
    def _respond(turn_ctx: dict) -> dict:
        participant = turn_ctx.get("participant") or {}
        adapter_id = str(turn_ctx.get("adapter_id") or participant.get("adapter_id") or "").strip()
        req_model = str(turn_ctx.get("model") or participant.get("model") or "").strip()
        proj = turn_ctx.get("project") or {}
        slug = str(proj.get("slug") or "")
        cwd = str(proj.get("canonical_path") or SF_ROOT)
        prompt = str(turn_ctx.get("prompt") or "").strip()
        cancel_ev = turn_ctx.get("cancel_event")
        on_prog = turn_ctx.get("on_progress")
        resume_sid = str(turn_ctx.get("session_id") or "").strip()
        conv_id = str(turn_ctx.get("conversation_id") or "")
        phase = str(turn_ctx.get("phase") or "debate").strip().lower()
        turn_readonly = phase != "execution" or turn_ctx.get("readonly", False) is not False
        turn_exec_mode = (
            cli_adapters.normalize_execution_mode(
                str(turn_ctx.get("execution_mode") or ""),
                readonly=turn_readonly,
            )
            or ("review" if turn_readonly else "auto")
        )
        turn_readonly = turn_exec_mode == "review"
        if not turn_readonly:
            prompt += "\n\n" + _CHAT_BROWSER_RULES.strip()
        session_slot = str(turn_ctx.get("session_slot") or participant.get("id") or "").strip()
        conv_key = f"{conv_id}:{session_slot}" if (conv_id and session_slot) else conv_id

        wrapped_plan_prog, finalize_plan_tools = _make_tool_step_collector(on_prog)

        if wrapped_plan_prog is not None:
            try:
                mode_hint = " (Full quyền)" if (not turn_readonly and turn_exec_mode == "turbo") else ""
                wrapped_plan_prog({"stage": f"Đang khởi chạy {adapter_id}{mode_hint}...", "step": False})
            except Exception:
                pass

        if adapter_id == "codex_local" and (not req_model or req_model.lower().startswith("cx/")):
            req_model = cli_adapters.CODEX_ASTRA_MODEL
        elif cli_adapters.is_codex_proxy_api_adapter(adapter_id) and not req_model:
            req_model = cli_adapters.resolve_astra_model_for_adapter(adapter_id)

        eff_timeout = (
            int(timeout_seconds)
            if timeout_seconds is not None
            else cli_adapters.resolve_effective_timeout(
                adapter_id,
                default_seconds=420 if turn_readonly else 600,
            )
        )
        allow_plan_codex_fb = bool(adapter_id == "codex_local")
        observed, plan_codex_cooled = _observe_codex(cp, adapter_id, allow_plan_codex_fb)
        plan_http_note = (
            "HTTP API AGENT MODE (READ-ONLY WORKSPACE TOOLS): "
            "Use the attached read-only workspace tools (list_dir, find_files, grep_search, read_file, workspace_stats) "
            "to inspect real project code and end with the exact required verdict tag. Do NOT modify files."
            if turn_readonly
            else (
                f"HTTP API AGENT MODE (WORKSPACE · {turn_exec_mode.upper()}): "
                "Use the attached workspace tools (list_dir, find_files, grep_search, read_file, workspace_stats, "
                "edit_file, write_file, run_command) to implement and verify the approved plan end-to-end."
            )
        )
        run = cli_adapters.execute_prompt_with_codex_api_fallback(
            {
                "adapter_id": adapter_id,
                "prompt": prompt,
                "model": req_model,
                "cwd": cwd,
                "project_slug": slug,
                "conversation_id": conv_key,
                "session_id": resume_sid,
                "timeout_seconds": eff_timeout,
                "readonly": turn_readonly,
                "execution_mode": turn_exec_mode,
                "enable_tools": True,
            },
            verified_adapter_ids=_cp_verified_adapter_ids(cp, proj.get("project_id")),
            allow_api_fallback=allow_plan_codex_fb,
            allow_write_fallback=not turn_readonly,
            fallback_on_timeout=turn_readonly,
            skip_codex_cli=bool(plan_codex_cooled),
            skip_reason=plan_codex_cooled,
            http_context_note=plan_http_note,
            cancel_event=cancel_ev,
            on_progress=wrapped_plan_prog,
        )

        # Self-heal stale CLI session on multi-round / multi-cycle resumes
        if resume_sid and not run.get("failover_from") and _is_stale_session_error(run):
            if adapter_id == "agy_local" and conv_key:
                try:
                    cli_adapters._AGY_POOL.close_conversation(conv_key)
                except Exception:
                    pass
            observed, plan_codex_cooled = _observe_codex(cp, adapter_id, allow_skip=False)
            run = cli_adapters.execute_prompt_with_codex_api_fallback(
                {
                    "adapter_id": adapter_id,
                    "prompt": prompt,
                    "model": req_model,
                    "cwd": cwd,
                    "project_slug": slug,
                    "conversation_id": conv_key,
                    "session_id": "",
                    "timeout_seconds": eff_timeout,
                    "readonly": turn_readonly,
                    "execution_mode": turn_exec_mode,
                    "enable_tools": True,
                },
                verified_adapter_ids=_cp_verified_adapter_ids(cp, proj.get("project_id")),
                allow_api_fallback=allow_plan_codex_fb,
                allow_write_fallback=not turn_readonly,
                fallback_on_timeout=turn_readonly,
                http_context_note=plan_http_note,
                cancel_event=cancel_ev,
                on_progress=wrapped_plan_prog,
            )

        _record_codex_cooldown(cp, adapter_id, run, observed=observed, skip_requested=bool(plan_codex_cooled))

        actual_adapter_id = str(run.get("adapter_id") or adapter_id).strip() or adapter_id
        used_model = str(run.get("model") or req_model or "").strip()
        returned_sid = "" if run.get("failover_from") else (str(run.get("session_id") or "").strip() or resume_sid)
        plan_failover_meta = (
            {
                "failover_from": str(run.get("failover_from") or ""),
                "failover_reason": str(run.get("failover_reason") or ""),
                "failover_adapter_id": actual_adapter_id,
            }
            if run.get("failover_from")
            else {}
        )

        run_kind = (
            "planning_exec"
            if (phase == "execution" or not turn_readonly)
            else ("planning_review" if phase == "exec_review" else "planning_turn")
        )
        if cp is not None and proj.get("project_id"):
            observed_plan_events = run.get("tool_events") or finalize_plan_tools(run)
            recorded_plan = cp.db.record_conversational_run(
                project_id=str(proj["project_id"]),
                feature_id=turn_ctx.get("feature_id"),
                conversation_id=conv_id or None,
                adapter_id=actual_adapter_id,
                model=used_model,
                run_kind=run_kind,
                title=f"Planning · {participant.get('name') or actual_adapter_id} ({phase})",
                repo_root=cwd,
                execution_cwd=cwd,
                ok=bool(run.get("ok")),
                cancelled=bool(run.get("cancelled")),
                timed_out=bool(run.get("timed_out")),
                duration_ms=run.get("duration_ms"),
                usage=run.get("usage") or {},
                session_id=returned_sid,
                error_message=str(run.get("error") or ""),
            )
            plan_run = (recorded_plan or {}).get("run_id", "")
            resource_feedback.observe(cp.db, turn_ctx.get("planning_turn_id") or plan_run, slug, "planning",
                                      resource_feedback.from_refs(turn_ctx.get("compiled_context") or {}, prompt),
                                      events=observed_plan_events, run_id=plan_run)

        if run.get("cancelled"):
            is_srv_shutdown = bool(shutdown_event is not None and shutdown_event.is_set())
            return {
                "ok": False,
                "cancelled": not is_srv_shutdown,
                "interrupted": is_srv_shutdown,
                "reply": (
                    "⚡ Phiên xử lý bị gián đoạn do server Dashboard khởi động lại (không phải bạn bấm dừng)."
                    if is_srv_shutdown
                    else "⏹️ Đã dừng xử lý theo yêu cầu."
                ),
                "model": used_model,
                "session_id": returned_sid,
                "usage": run.get("usage") or {},
            }
        if run.get("ok"):
            reply = str(run.get("reply") or "").strip()
            if not reply:
                return {
                    "ok": False, "reply": "Mô hình không trả về nội dung.", "model": used_model,
                    "metadata": {"status": "error", "error_kind": "empty_reply"},
                }
            out_plan: dict[str, Any] = {"ok": True, "reply": reply, "model": used_model, "session_id": returned_sid, "usage": run.get("usage") or {}}
            plan_tool_steps = finalize_plan_tools(run)
            combined_plan_meta: dict[str, Any] = {}
            if plan_failover_meta:
                combined_plan_meta.update(plan_failover_meta)
            if plan_tool_steps:
                combined_plan_meta["tool_steps"] = plan_tool_steps
            if combined_plan_meta:
                out_plan["metadata"] = combined_plan_meta
            return out_plan

        err = str(run.get("error") or f"exit code {run.get('exit_code')}").strip()
        agent_name = str(participant.get("name") or adapter_id)
        perm_formatted = _format_permission_denied_reply(
            adapter_id,
            run,
            execution_mode=turn_exec_mode,
            agent_name=agent_name,
            used_model=used_model,
            is_planning=turn_readonly,
        )
        if perm_formatted is not None:
            perm_md, perm_meta = perm_formatted
            return {
                "ok": False,
                "error": err,
                "reply": perm_md,
                "model": used_model,
                "session_id": returned_sid,
                "usage": run.get("usage") or {},
                "metadata": perm_meta,
            }
        stderr_hint, partial_reply = _format_cli_failure_details(run)
        action_verb = (
            "tự động thực thi"
            if phase == "execution"
            else ("phản biện kiểm chứng" if phase == "exec_review" else "tham gia thảo luận")
        )
        err_md = (
            f"**⚠️ {agent_name} (`{adapter_id}`"
            + (f" · `{used_model}`" if used_model else "")
            + f") gặp lỗi khi {action_verb}**\n\n"
            f"- Lỗi: `{err}`\n"
            + (f"- Chi tiết:\n```text\n{stderr_hint}\n```\n" if stderr_hint else "")
            + (
                _format_timeout_suggestion(adapter_id)
                if run.get("timed_out")
                else ""
            )
            + (
                f"\n---\n\n*Nội dung {agent_name} đã sinh trước khi chạm giới hạn thời gian (chưa hoàn tất):*\n\n{partial_reply}"
                if partial_reply
                else ""
            )
        )
        return {"ok": False, "error": err, "reply": err_md, "model": used_model, "session_id": returned_sid, "usage": run.get("usage") or {}}

    return _respond


def _start_async_chat_job(
    cp: ControlPlaneRuntime,
    *,
    conversation_id: str,
    content: str,
    mode: str,
    adapter_override: str,
    model: str,
    execution_profile: str | None,
    feature_id: str | None,
    use_real_cli: bool,
    planning_config: dict | None = None,
    goal_config: dict | None = None,
    visual_mode: str | None = None,
    force_detached: bool | None = None,
    test_responder_cfg: dict | None = None,
    test_relaxed_guard: bool = False,
) -> dict:
    """Validate conversation & adapter/roster immediately, then run chat turn in a detached worker (real CLI) or background thread."""
    det = cp.chat.get_conversation_detail(conversation_id)
    if not det:
        raise ValueError(f"Conversation not found: {conversation_id}")
    conv = det["conversation"]
    if conv["status"] != "active":
        raise ValueError(f"Conversation {conversation_id} is archived")
    proj = cp.db.get_project_by_id(conv["project_id"])
    if not proj:
        raise ValueError(f"Project not found: {conv['project_id']}")

    policy = cp.gov.get_or_create_project_policy(proj["project_id"])
    mode_low = normalize_chat_execution_mode(mode)
    if not isinstance(content, str) or not content.strip():
        raise ValueError("Tin nhắn không được để trống.")
    is_planning = mode_low == "planning"
    is_goal = mode_low == "goal"
    is_single_plan = mode_low in ("plan_single", "plan-single")
    norm_goal_cfg: dict | None = normalize_goal_config(goal_config) if is_goal else None
    resolved_exec_mode = (
        "planning"
        if is_planning
        else (
            str(norm_goal_cfg["permission_mode"])
            if (is_goal and norm_goal_cfg is not None)
            else ("review" if is_single_plan else (cli_adapters.normalize_execution_mode(mode) or "auto"))
        )
    )
    norm_plan_cfg: dict | None = None

    if is_planning:
        norm_plan_cfg = _resolve_planning_config_for_request(
            cp,
            planning_config,
            allowed_adapters=policy.get("allowed_adapters") or None,
            user_goal=content,
            conv_plan_cfg=conv.get("planning_config") if isinstance(conv.get("planning_config"), dict) else None,
        )
        is_exec_only_plan = bool(norm_plan_cfg.get("execute_plan_message_id"))
        lead_p = next((p for p in norm_plan_cfg["participants"] if p.get("is_lead")), norm_plan_cfg["participants"][0])
        resolved_adapter = str(lead_p["adapter_id"])
        resolved_model = str(lead_p.get("model") or "")
        exec_pid_init = str((norm_plan_cfg.get("executor") or {}).get("participant_id") or "") if (is_exec_only_plan or norm_plan_cfg.get("auto_execute")) else ""
        initial_participants_status = [
            {
                "id": p["id"],
                "name": p["name"],
                "role": p["role"],
                "adapter_id": p["adapter_id"],
                "model": p["model"],
                "is_lead": bool(p.get("is_lead")),
                "is_executor": bool(exec_pid_init and exec_pid_init == p["id"]),
                "status": "queued",
                "verdict": "",
                "stage": "Chờ lượt",
                "duration_ms": 0,
            }
            for p in norm_plan_cfg["participants"]
        ]
        total_rounds = int(norm_plan_cfg.get("max_review_cycles") or 3) if is_exec_only_plan else int(norm_plan_cfg.get("max_rounds") or 5)
    else:
        is_exec_only_plan = False
        selected = cp_select_adapter(
            cp.db,
            project_default=str(policy.get("default_adapter") or ""),
            allowed_adapters=policy.get("allowed_adapters") or None,
            user_override=adapter_override,
            require_readonly=False,
            require_structured=False,
        )
        resolved_adapter = str(selected["adapter_id"])
        resolved_model = model
        initial_participants_status = []
        total_rounds = 0

    cancel_ev = threading.Event()
    shutdown_ev = threading.Event()
    job_id = f"chatjob-{secrets.token_hex(6)}"
    now_mono = time.monotonic()
    use_detached = _is_detached_chat_worker_enabled(use_real_cli, force_detached=force_detached) and _CHAT_JOB_WORKER_SCRIPT.is_file()

    # Check conversation busy state first (409) before consuming a global ResourceGovernor slot
    with _CHAT_JOBS_LOCK:
        _assert_chat_idle_locked(conversation_id)

    slot_lease = cp.governor.try_acquire_slot(
        "planning" if is_planning else "chat",
        job_id,
        metadata={"conversation_id": conversation_id, "project_slug": str(proj.get("slug") or "")},
    )

    work_dir_path: Path | None = None
    if use_detached:
        try:
            chat_jobs_root = cp.guard.config.review_snapshots_dir.parent / "sf-chat-jobs"
            work_dir_path = chat_jobs_root / job_id
            cp.guard.assert_volume_identity(work_dir_path, require_writable=True)
            work_dir_path.mkdir(parents=True, exist_ok=True, mode=0o700)
            _chat_init_queue_state(work_dir_path, initial_rev=0)
        except Exception:
            cp.governor.release_slot(slot_lease["lease_id"])
            raise

    try:
        with _CHAT_JOBS_LOCK:
            _assert_chat_idle_locked(conversation_id)
            job = {
                "job_id": job_id,
                "conversation_id": conversation_id,
                "project_slug": str(proj.get("slug") or ""),
                "project_name": str(proj.get("display_name") or proj.get("slug") or ""),
                "feature_id": str(feature_id or ""),
                "conversation_title": str(conv.get("title") or "")[:120],
                "prompt_preview": (redact_secrets(content.strip().splitlines()[0])[:140] if content.strip() else ""),
                "started_at_iso": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "status": "running",
                "mode": "planning" if is_planning else ("goal" if is_goal else "standard"),
                "execution_mode": resolved_exec_mode,
                "adapter_id": resolved_adapter,
                "model": resolved_model,
                "stage": (
                    "⚡ Đang khởi chạy thực thi & phản biện..."
                    if is_exec_only_plan
                    else (
                        f"Khởi tạo nhóm Planning ({len(initial_participants_status)} agents)..."
                        if is_planning
                        else (
                            f"🎯 Goal · Vòng 1/{int((norm_goal_cfg or {}).get('max_iterations') or 5)} · Đang khởi chạy..."
                            if is_goal
                            else (
                                "📋 Đang lập kế hoạch (1 model · chỉ đọc)..."
                                if is_single_plan
                                else "Đang tổng hợp ngữ cảnh dự án..."
                            )
                        )
                    )
                ),
                "steps": 0,
                "preview": "",
                "stream_text": "",
                "stream_thoughts": "",
                "tool_events": [],
                "saw_tool_since_text": False,
                "queued_followups": [],
                "dropped_queued_count": 0,
                "dropped_queued_previews": [],
                "interrupted_reason": "",
                "state_rev": 0,
                "durability_degraded": False,
                "durability_error": "",
                "events": [],
                "event_seq": 0,
                "cond": threading.Condition(_CHAT_JOBS_LOCK),
                "planning_phase": ("execution" if is_exec_only_plan else ("opening" if is_planning else "")),
                "planning_round": 1 if is_planning else 0,
                "planning_total_rounds": total_rounds,
                "participants_status": initial_participants_status,
                "goal_iteration": 1 if is_goal else 0,
                "goal_max_iterations": int((norm_goal_cfg or {}).get("max_iterations") or 0) if is_goal else 0,
                "goal_status": "running" if is_goal else "",
                "goal_text": (redact_secrets(content.strip().splitlines()[0])[:140] if (is_goal and content.strip()) else ""),
                "messages_posted": 0,
                "started_at": time.time(),
                "started_mono": now_mono,
                "finished_at": None,
                "finished_at_iso": None,
                "finished_mono": None,
                "cancel_event": cancel_ev,
                "error": "",
                "result": None,
                "detached": bool(use_detached),
                "_use_real_cli": use_real_cli,
                "work_dir": str(work_dir_path) if work_dir_path is not None else "",
                "worker_pid": None,
                "worker_start_sig": "",
                "host_boot_id": _cp_host_boot_id() if use_detached else "",
                "shutdown_interrupted": False,
                "_shutdown_event": shutdown_ev,
                "_monitor_stop": threading.Event(),
                "_cp": cp,
                "_done_event": threading.Event(),
            }
            _CHAT_JOBS[job_id] = job
            _prune_chat_jobs_locked()
            initial_started_iso = job["started_at_iso"]
            initial_mode = job["mode"]
            initial_started_at = job["started_at"]
    except Exception:
        cp.governor.release_slot(slot_lease["lease_id"])
        raise

    create_ok = _persist_chat_job_create(
        cp,
        job_id=job_id,
        conversation_id=conversation_id,
        mode=initial_mode,
        started_at=initial_started_iso,
        state_rev=0,
        host_boot_id=_cp_host_boot_id() if use_detached else "",
        work_dir=str(work_dir_path) if work_dir_path is not None else "",
    )
    if create_ok:
        catchup_snapshot = None
        with _CHAT_JOBS_LOCK:
            j_cur = _CHAT_JOBS.get(job_id)
            if j_cur and int(j_cur.get("state_rev") or 0) > 0:
                catchup_snapshot = _snapshot_chat_job_lifecycle_locked(j_cur)
        if catchup_snapshot is not None:
            _persist_chat_job_update(
                cp,
                snapshot=catchup_snapshot,
                only_if_active=catchup_snapshot["status"] in ("running", "cancelling"),
            )

    if use_detached and work_dir_path is not None:
        spec_payload = {
            "job_id": job_id,
            "conversation_id": conversation_id,
            "work_dir": str(work_dir_path),
            "sf_root": str(SF_ROOT),
            "volume_root": str(cp.guard.config.volume_root),
            "expected_volume_uuid": str(cp.guard.config.expected_volume_uuid or ""),
            "state_dir": str(cp.guard.config.state_dir),
            "runs_log_dir": str(cp.guard.config.runs_log_dir),
            "review_snapshots_dir": str(cp.guard.config.review_snapshots_dir),
            "worktrees_dir": str(cp.guard.config.worktrees_dir),
            "use_sandbox": bool(cp.sandbox_gate.enabled),
            "content": content,
            "mode": mode,
            "mode_kind": initial_mode,
            "adapter_override": adapter_override,
            "model": model,
            "execution_profile": execution_profile,
            "feature_id": feature_id,
            "use_real_cli": bool(use_real_cli),
            "planning_config": norm_plan_cfg,
            "goal_config": norm_goal_cfg,
            "visual_mode": visual_mode,
            "project_slug": str(proj.get("slug") or ""),
            "project_name": str(proj.get("display_name") or proj.get("slug") or ""),
            "conversation_title": str(conv.get("title") or "")[:120],
            "prompt_preview": (redact_secrets(content.strip().splitlines()[0])[:140] if content.strip() else ""),
            "resolved_adapter": resolved_adapter,
            "resolved_model": resolved_model,
            "resolved_exec_mode": resolved_exec_mode,
            "initial_participants_status": initial_participants_status,
            "total_rounds": total_rounds,
            "started_at_iso": initial_started_iso,
            "started_at": initial_started_at,
            "test_responder_cfg": test_responder_cfg,
            "test_relaxed_guard": bool(test_relaxed_guard),
        }
        spec_path = work_dir_path / "spec.json"
        _chat_atomic_write_json(spec_path, spec_payload, mode=0o600)
        worker_env = os.environ.copy()
        worker_env["PYTHONUNBUFFERED"] = "1"
        worker_env["SF_ROOT"] = str(SF_ROOT)
        err_log_path = work_dir_path / "worker.err.log"
        proc: subprocess.Popen[Any] | None = None
        try:
            with open(err_log_path, "ab") as err_fh:
                proc = subprocess.Popen(
                    [sys.executable, "-u", str(_CHAT_JOB_WORKER_SCRIPT), str(spec_path)],
                    cwd=str(SF_ROOT),
                    env=worker_env,
                    stdin=subprocess.DEVNULL,
                    stdout=err_fh,
                    stderr=err_fh,
                    start_new_session=True,
                )
            worker_pid = int(proc.pid)
            worker_sig = _cp_proc_start_sig(worker_pid)
            host_boot = _cp_host_boot_id()
            # Brief wait for meta.json so worker_start_sig is maximally accurate
            meta_path = work_dir_path / "meta.json"
            meta_deadline = time.monotonic() + 1.5
            while time.monotonic() < meta_deadline:
                if meta_path.is_file():
                    try:
                        m = json.loads(meta_path.read_text(encoding="utf-8"))
                        if isinstance(m, dict) and m.get("worker_pid"):
                            worker_pid = int(m["worker_pid"])
                            worker_sig = str(m.get("worker_start_sig") or worker_sig)
                            host_boot = str(m.get("host_boot_id") or host_boot)
                    except Exception:
                        pass
                    break
                if proc.poll() is not None:
                    break
                time.sleep(0.025)

            with _CHAT_JOBS_LOCK:
                j_det = _CHAT_JOBS.get(job_id) or job
                j_det["worker_pid"] = worker_pid
                j_det["worker_start_sig"] = worker_sig
                j_det["host_boot_id"] = host_boot
                j_det["_proc"] = proc
            try:
                cp.db.update_chat_job(
                    job_id,
                    worker_pid=worker_pid,
                    worker_start_sig=worker_sig,
                    host_boot_id=host_boot,
                    work_dir=str(work_dir_path),
                    only_if_active=True,
                    full_snapshot=False,
                )
            except Exception:
                pass
            _start_detached_chat_monitor(
                cp,
                job_id=job_id,
                work_dir=work_dir_path,
                slot_lease=slot_lease,
                proc=proc,
                is_reattach=False,
            )
            with _CHAT_JOBS_LOCK:
                return _serialize_chat_job(_CHAT_JOBS.get(job_id) or job)
        except Exception as exc:
            err_msg = f"Không thể khởi chạy detached chat worker: {exc}"[:300]
            fail_snapshot: dict | None = None
            done_ev = None
            with _CHAT_JOBS_LOCK:
                j_fail = _CHAT_JOBS.get(job_id) or job
                j_fail["queued_followups"] = []
                j_fail["status"] = "failed"
                j_fail["error"] = err_msg
                j_fail["interrupted_reason"] = err_msg
                j_fail["stage"] = "Lỗi khởi chạy worker"
                j_fail["finished_at"] = time.time()
                j_fail["finished_at_iso"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                j_fail["finished_mono"] = time.monotonic()
                j_fail["state_rev"] = int(j_fail.get("state_rev") or 0) + 1
                fail_snapshot = _snapshot_chat_job_lifecycle_locked(j_fail)
                done_ev = j_fail.get("_done_event")
            if fail_snapshot is not None:
                _persist_chat_job_update(cp, snapshot=fail_snapshot, only_if_active=False)
            with _CHAT_JOBS_LOCK:
                j_fail = _CHAT_JOBS.get(job_id) or job
                _push_chat_job_event_locked(j_fail, "done", _serialize_chat_job(j_fail))
            cp.governor.release_slot(slot_lease["lease_id"])
            try:
                cp.run_manager.dispatch_queued()
            except Exception:
                pass
            if done_ev is not None:
                done_ev.set()
            raise

    def _on_progress(prog: dict) -> None:
        with _CHAT_JOBS_LOCK:
            j = _CHAT_JOBS.get(job_id)
            if j is not None:
                _apply_chat_progress_locked(j, prog, emit_sse=True)

    def _on_planning_event(ev: dict) -> None:
        with _CHAT_JOBS_LOCK:
            j = _CHAT_JOBS.get(job_id)
            if j is not None:
                _apply_planning_event_locked(j, ev, emit_sse=True)

    def _on_goal_event(ev: dict) -> None:
        with _CHAT_JOBS_LOCK:
            j = _CHAT_JOBS.get(job_id)
            if j is not None:
                _apply_goal_event_locked(j, ev, emit_sse=True)

    slot_release_lock = threading.Lock()
    slot_released = False

    def _release_slot_once() -> None:
        nonlocal slot_released
        with slot_release_lock:
            if slot_released:
                return
            slot_released = True
        cp.governor.release_slot(slot_lease["lease_id"])

    def _worker() -> None:
        cur_content = content
        cur_mode = mode
        cur_adapter = resolved_adapter
        cur_model = model
        cur_profile = execution_profile
        cur_feat = feature_id
        cur_visual_mode = visual_mode
        cur_plan_cfg = norm_plan_cfg
        cur_goal_cfg = norm_goal_cfg
        cur_is_planning = is_planning
        cur_is_goal = is_goal

        try:
            while True:
                if cancel_ev.is_set():
                    res = {"ok": False, "cancelled": True}
                elif cur_is_planning:
                    res = cp.chat.send_planning_message(
                        conversation_id=conversation_id,
                        content=cur_content,
                        planning_config=cur_plan_cfg,
                        feature_id=cur_feat,
                        agent_responder=_make_planning_agent_responder(cp=cp, shutdown_event=shutdown_ev) if use_real_cli else None,
                        cancel_event=cancel_ev,
                        on_event=_on_planning_event,
                    )
                elif cur_is_goal:
                    res = cp.chat.send_goal_message(
                        conversation_id=conversation_id,
                        content=cur_content,
                        adapter_override=cur_adapter,
                        model=cur_model,
                        permission_mode=str((cur_goal_cfg or {}).get("permission_mode") or "auto"),
                        goal_config=cur_goal_cfg,
                        feature_id=cur_feat,
                        visual_mode=cur_visual_mode,
                        qa_responder=_make_chat_qa_responder(
                            cp=cp,
                            cancel_event=cancel_ev,
                            shutdown_event=shutdown_ev,
                            on_progress=_on_progress,
                        ) if use_real_cli else None,
                        cancel_event=cancel_ev,
                        on_progress=_on_progress,
                        on_goal_event=_on_goal_event,
                    )
                else:
                    res = cp.chat.send_message(
                        conversation_id=conversation_id,
                        content=cur_content,
                        mode=cur_mode,
                        adapter_override=cur_adapter,
                        model=cur_model,
                        execution_profile=cur_profile,
                        feature_id=cur_feat,
                        visual_mode=cur_visual_mode,
                        qa_responder=_make_chat_qa_responder(
                            cp=cp,
                            cancel_event=cancel_ev,
                            shutdown_event=shutdown_ev,
                            on_progress=_on_progress,
                        ) if use_real_cli else None,
                        work_item_executor=_make_chat_work_item_executor(cp) if use_real_cli else None,
                        cancel_event=cancel_ev,
                    )

                # Atomically pop next queued follow-up OR transition to terminal state
                # within a single _CHAT_JOBS_LOCK acquisition (eliminates TOCTOU message drop).
                next_q = None
                next_content = ""
                next_mode = cur_mode
                next_adapter = cur_adapter
                next_model = cur_model
                next_is_planning = cur_is_planning
                next_is_goal = cur_is_goal
                next_goal_cfg = cur_goal_cfg
                mode_switched = False
                continue_snapshot: dict | None = None
                terminal_snapshot: dict | None = None
                with _CHAT_JOBS_LOCK:
                    j = _CHAT_JOBS.get(job_id) or job
                    if j:
                        is_shutdown_interrupted = bool(
                            shutdown_ev.is_set()
                            or j.get("shutdown_interrupted")
                            or res.get("interrupted")
                        )
                        is_cancelled = (not is_shutdown_interrupted) and (
                            cancel_ev.is_set()
                            or bool(res.get("cancelled"))
                            or j.get("status") == "cancelling"
                        )
                        is_failed = (not is_cancelled) and (not is_shutdown_interrupted) and not res.get("ok", True)
                        q_list = j.get("queued_followups") or []
                        if not is_cancelled and not is_shutdown_interrupted and not is_failed and q_list:
                            next_q = q_list.pop(0)
                            next_content = str(next_q.get("content") or "")
                            next_mode = str(next_q.get("mode") or "auto")
                            next_adapter = str(next_q.get("adapter_id") or cur_adapter)
                            if next_adapter == cur_adapter:
                                next_model = str(next_q.get("model") or cur_model)
                            else:
                                next_model = str(next_q.get("model") or "")
                            next_is_planning = next_mode.strip().lower() == "planning"
                            next_is_goal = next_mode.strip().lower() == "goal"
                            next_goal_cfg = normalize_goal_config(next_q.get("goal_config")) if next_is_goal else None
                            mode_switched = (
                                (next_is_planning != cur_is_planning)
                                or (next_is_goal != cur_is_goal)
                                or (next_mode.strip().lower() != cur_mode.strip().lower())
                            )
                            j["stream_text"] = ""
                            j["stream_thoughts"] = ""
                            j.pop("_stream_text_chunks", None)
                            j.pop("_stream_thought_chunks", None)
                            j["_stream_text_len"] = 0
                            j["_stream_thought_len"] = 0
                            j["tool_events"] = []
                            j["saw_tool_since_text"] = False
                            j["mode"] = "planning" if next_is_planning else ("goal" if next_is_goal else "standard")
                            j["execution_mode"] = (
                                "planning"
                                if next_is_planning
                                else (
                                    str((next_goal_cfg or {}).get("permission_mode") or "auto")
                                    if next_is_goal
                                    else ("review" if next_mode.strip().lower() in ("plan_single", "plan-single") else (cli_adapters.normalize_execution_mode(next_mode) or "auto"))
                                )
                            )
                            j["adapter_id"] = next_adapter
                            j["model"] = next_model
                            if mode_switched:
                                j["feature_id"] = str(next_q.get("feature_id") or "")
                            elif next_q.get("feature_id"):
                                j["feature_id"] = str(next_q.get("feature_id") or "")
                            if next_is_planning:
                                j["planning_phase"] = "opening"
                                j["planning_round"] = 1
                                j["messages_posted"] = 0
                                if mode_switched or next_q.get("planning_config") is not None:
                                    j["participants_status"] = []
                                    j["planning_total_rounds"] = 0
                            else:
                                j["planning_phase"] = ""
                                j["planning_round"] = 0
                                j["planning_total_rounds"] = 0
                                j["participants_status"] = []
                                j["messages_posted"] = 0
                            if next_is_goal:
                                j["goal_iteration"] = 1
                                j["goal_max_iterations"] = int((next_goal_cfg or {}).get("max_iterations") or 5)
                                j["goal_status"] = "running"
                                j["goal_text"] = redact_secrets(next_content.strip().splitlines()[0])[:140] if next_content.strip() else ""
                            else:
                                j["goal_iteration"] = 0
                                j["goal_max_iterations"] = 0
                                j["goal_status"] = ""
                                j["goal_text"] = ""
                            j["prompt_preview"] = (
                                redact_secrets(next_content.strip().splitlines()[0])[:140] if next_content.strip() else ""
                            )
                            j["stage"] = "Đang xử lý tin nhắn tiếp theo trong hàng đợi..."
                            j["state_rev"] = int(j.get("state_rev") or 0) + 1
                            _push_chat_job_event_locked(j, "turn_complete", {
                                "result": res,
                                "queued_remaining": len(q_list),
                                "stage": j["stage"],
                            })
                            continue_snapshot = _snapshot_chat_job_lifecycle_locked(j)
                        else:
                            dropped_items = list(q_list)
                            dropped_count = len(dropped_items)
                            dropped_previews = dropped_message_previews(dropped_items)
                            j["queued_followups"] = []
                            j["dropped_queued_count"] = dropped_count
                            j["dropped_queued_previews"] = dropped_previews
                            if is_shutdown_interrupted:
                                j["status"] = "interrupted"
                                j["stage"] = "Bị gián đoạn do server khởi động lại"
                                j["interrupted_reason"] = (
                                    f"Server restarted while chat job was in flight ({dropped_count} queued follow-up message(s) were not executed)."
                                    if dropped_count > 0
                                    else "Server restarted while chat job was in flight."
                                )
                            elif is_cancelled:
                                j["status"] = "cancelled"
                                j["stage"] = (
                                    f"Đã dừng (hủy {dropped_count} tin nhắn chờ trong hàng đợi)"
                                    if dropped_count > 0
                                    else "Đã dừng"
                                )
                                j["interrupted_reason"] = j.get("error") or "cancelled_by_user"
                            elif is_failed:
                                j["status"] = "failed"
                                j["error"] = str(res.get("error") or ("Phiên Planning thất bại" if cur_is_planning else "Phiên chat thất bại"))[:300]
                                j["stage"] = "Lỗi xử lý"
                                j["interrupted_reason"] = j["error"]
                            else:
                                j["status"] = "completed"
                                j["stage"] = completed_turn_stage(res)
                                j["interrupted_reason"] = ""
                            j["model"] = str(res.get("model") or j.get("model") or "")
                            j["result"] = res
                            j["finished_at"] = time.time()
                            j["finished_at_iso"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                            j["finished_mono"] = time.monotonic()
                            j["state_rev"] = int(j.get("state_rev") or 0) + 1
                            terminal_snapshot = _snapshot_chat_job_lifecycle_locked(j)

                if next_q is not None:
                    if continue_snapshot is not None:
                        _persist_chat_job_update(
                            cp,
                            snapshot=continue_snapshot,
                            only_if_active=True,
                        )
                    cur_content = next_content
                    cur_mode = next_mode
                    cur_adapter = next_adapter
                    cur_model = next_model
                    if mode_switched:
                        cur_profile = next_q.get("execution_profile")
                        cur_feat = next_q.get("feature_id")
                    else:
                        cur_profile = next_q.get("execution_profile") or cur_profile
                        cur_feat = next_q.get("feature_id") or cur_feat
                    if next_q.get("visual_mode") is not None:
                        cur_visual_mode = next_q.get("visual_mode")
                    if next_is_planning:
                        raw_next_plan_cfg = next_q.get("planning_config")
                        latest_det = cp.chat.get_conversation_detail(conversation_id)
                        saved_cfg = (latest_det or {}).get("conversation", {}).get("planning_config")
                        cur_plan_cfg = _resolve_planning_config_for_request(
                            cp,
                            raw_next_plan_cfg if isinstance(raw_next_plan_cfg, dict) else None,
                            allowed_adapters=policy.get("allowed_adapters") or None,
                            user_goal=next_content,
                            conv_plan_cfg=saved_cfg if isinstance(saved_cfg, dict) else None,
                        )
                        lead_p = next(
                            (p for p in cur_plan_cfg["participants"] if p.get("is_lead")),
                            cur_plan_cfg["participants"][0],
                        )
                        cur_adapter = str(lead_p["adapter_id"])
                        cur_model = str(lead_p.get("model") or "")
                        next_participants_status = [
                            {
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
                            for p in cur_plan_cfg["participants"]
                        ]
                        with _CHAT_JOBS_LOCK:
                            j_p = _CHAT_JOBS.get(job_id) or job
                            j_p["adapter_id"] = cur_adapter
                            j_p["model"] = cur_model
                            j_p["planning_phase"] = "opening"
                            j_p["planning_round"] = 1
                            j_p["planning_total_rounds"] = int(cur_plan_cfg.get("max_rounds") or 5)
                            j_p["participants_status"] = next_participants_status
                    else:
                        cur_plan_cfg = None
                    cur_is_planning = next_is_planning
                    cur_is_goal = next_is_goal
                    cur_goal_cfg = next_goal_cfg
                    continue

                if terminal_snapshot is not None:
                    _persist_chat_job_update(
                        cp,
                        snapshot=terminal_snapshot,
                        only_if_active=False,
                    )
                    with _CHAT_JOBS_LOCK:
                        j_done = _CHAT_JOBS.get(job_id) or job
                        _push_chat_job_event_locked(j_done, "done", _serialize_chat_job(j_done))
                break
        except Exception as exc:
            err_status = (
                "interrupted"
                if shutdown_ev.is_set()
                else ("cancelled" if cancel_ev.is_set() else "failed")
            )
            err_msg = (
                "Server restarted while chat job was in flight."
                if shutdown_ev.is_set()
                else str(exc)[:300]
            )
            err_snapshot: dict | None = None
            with _CHAT_JOBS_LOCK:
                j = _CHAT_JOBS.get(job_id) or job
                if j:
                    q_list = j.get("queued_followups") or []
                    dropped_items = list(q_list)
                    dropped_count = len(dropped_items)
                    dropped_previews = dropped_message_previews(dropped_items)
                    j["queued_followups"] = []
                    j["dropped_queued_count"] = dropped_count
                    j["dropped_queued_previews"] = dropped_previews
                    j["status"] = err_status
                    j["error"] = err_msg
                    j["interrupted_reason"] = err_msg
                    j["stage"] = (
                        "Bị gián đoạn do server khởi động lại"
                        if j["status"] == "interrupted"
                        else (
                            f"Đã dừng (hủy {dropped_count} tin nhắn chờ trong hàng đợi)"
                            if (j["status"] == "cancelled" and dropped_count > 0)
                            else "Lỗi xử lý"
                        )
                    )
                    j["finished_at"] = time.time()
                    j["finished_at_iso"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                    j["finished_mono"] = time.monotonic()
                    j["state_rev"] = int(j.get("state_rev") or 0) + 1
                    err_snapshot = _snapshot_chat_job_lifecycle_locked(j)
            if err_snapshot is not None:
                _persist_chat_job_update(
                    cp,
                    snapshot=err_snapshot,
                    only_if_active=False,
                )
            with _CHAT_JOBS_LOCK:
                j_done = _CHAT_JOBS.get(job_id) or job
                _push_chat_job_event_locked(j_done, "done", _serialize_chat_job(j_done))
        finally:
            _release_slot_once()
            try:
                cp.run_manager.dispatch_queued()
            except Exception:
                pass
            try:
                cp.db._discard_local_conn()
            except Exception:
                pass
            with _CHAT_JOBS_LOCK:
                j_fin = _CHAT_JOBS.get(job_id) or job
                done_ev = j_fin.get("_done_event")
            if done_ev is not None:
                done_ev.set()

    try:
        t = threading.Thread(target=_worker, daemon=True, name=f"ChatJob-{job_id}")
        t.start()
    except Exception as exc:
        err_msg = f"Không thể khởi chạy worker thread: {exc}"[:300]
        fail_snapshot: dict | None = None
        done_ev = None
        with _CHAT_JOBS_LOCK:
            j_fail = _CHAT_JOBS.get(job_id) or job
            q_list = j_fail.get("queued_followups") or []
            dropped_items = list(q_list)
            j_fail["queued_followups"] = []
            j_fail["dropped_queued_count"] = len(dropped_items)
            j_fail["dropped_queued_previews"] = dropped_message_previews(dropped_items)
            j_fail["status"] = "failed"
            j_fail["error"] = err_msg
            j_fail["interrupted_reason"] = err_msg
            j_fail["stage"] = "Lỗi khởi chạy worker"
            j_fail["finished_at"] = time.time()
            j_fail["finished_at_iso"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            j_fail["finished_mono"] = time.monotonic()
            j_fail["state_rev"] = int(j_fail.get("state_rev") or 0) + 1
            fail_snapshot = _snapshot_chat_job_lifecycle_locked(j_fail)
            done_ev = j_fail.get("_done_event")
        if fail_snapshot is not None:
            _persist_chat_job_update(cp, snapshot=fail_snapshot, only_if_active=False)
        with _CHAT_JOBS_LOCK:
            j_fail = _CHAT_JOBS.get(job_id) or job
            _push_chat_job_event_locked(j_fail, "done", _serialize_chat_job(j_fail))
        _release_slot_once()
        try:
            cp.run_manager.dispatch_queued()
        except Exception:
            pass
        if done_ev is not None:
            done_ev.set()
        raise
    with _CHAT_JOBS_LOCK:
        return _serialize_chat_job(_CHAT_JOBS.get(job_id) or job)
WD_BLACK_ROOT = Path(os.environ.get("SF_STORAGE_VOLUME", "/Volumes/WD_BLACK"))
WD_BLACK_SYSTEM = WD_BLACK_ROOT / "System"
HOME_DIR = Path.home()
REGISTRY_PATH = SF_ROOT / "shared/resource-registry/registry.json"
STORAGE_HISTORY_PATH = SF_ROOT / "dashboard/data/storage-history.json"
STORAGE_EXCEPTIONS_PATH = SF_ROOT / "dashboard/data/storage-exceptions.json"
AUTH_CONFIG_PATH = SF_ROOT / "shared/credentials/dashboard-auth.json"
PORT = int(os.environ.get("SF_DASHBOARD_PORT", "3456") or "3456")
BIND_HOST = os.environ.get("SF_DASHBOARD_BIND", "127.0.0.1")
PREVIEW_PORT = int(os.environ.get("SF_PREVIEW_PORT", "3457") or "3457")
PREVIEW_BIND_HOST = os.environ.get("SF_PREVIEW_BIND", "127.0.0.1")
MAX_POST_BYTES = 256 * 1024
SESSION_COOKIE_NAME = "sf_session"
SESSION_TTL_SECONDS = max(
    300,
    min(24 * 3600, int(os.environ.get("SF_SESSION_TTL_SECONDS", str(24 * 3600)) or str(24 * 3600))),
)
_FALLBACK_SESSION_SECRET = secrets.token_hex(32)
_AUTH_RATE_LOCK = threading.Lock()
_AUTH_FAILURES: dict[str, list[float]] = {}
_AUTH_GLOBAL_FAILURES: list[float] = []
AUTH_MAX_FAILURES = 10
AUTH_GLOBAL_MAX_FAILURES = 25
AUTH_WINDOW_SECONDS = 15 * 60

LOGIN_PAGE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Login — SoftwareFactory Dashboard</title>
<link rel="icon" href="data:,">
<script>try{const t=localStorage.getItem('sf_theme');if(t==='light'||t==='dark')document.documentElement.dataset.theme=t;else if(window.matchMedia&&window.matchMedia('(prefers-color-scheme: light)').matches)document.documentElement.dataset.theme='light';else document.documentElement.dataset.theme='dark';}catch(_){document.documentElement.dataset.theme='dark';}</script>
<style>
  :root{color-scheme:dark;--bg:#0d1117;--bg2:#161b22;--bg3:#1c2129;--border:#30363d;--text:#e6edf3;--muted:#8b949e;--accent:#58a6ff;--red:#f85149;--shadow:0 16px 48px rgba(0,0,0,.45)}
  html[data-theme="light"]{color-scheme:light;--bg:#f6f8fa;--bg2:#ffffff;--bg3:#eef1f5;--border:#d0d7de;--text:#1f2328;--muted:#59636e;--accent:#0969da;--red:#cf222e;--shadow:0 16px 48px rgba(31,35,40,.12)}
  *{margin:0;padding:0;box-sizing:border-box}
  body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:var(--bg);color:var(--text);min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px;transition:background-color .15s,color .15s}
  .theme-fab{position:fixed;top:16px;right:16px;padding:6px 12px;border-radius:8px;border:1px solid var(--border);background:var(--bg2);color:var(--text);font-size:12px;font-weight:600;cursor:pointer;display:inline-flex;align-items:center;gap:6px;transition:border-color .15s,color .15s}
  .theme-fab:hover{border-color:var(--accent);color:var(--accent)}
  .card{width:100%;max-width:360px;background:var(--bg2);border:1px solid var(--border);border-radius:12px;padding:28px 24px;box-shadow:var(--shadow)}
  .brand{display:flex;align-items:center;gap:10px;margin-bottom:6px;font-size:20px;font-weight:700}
  .sub{font-size:13px;color:var(--muted);margin-bottom:22px}
  label{display:block;font-size:12px;color:var(--muted);margin-bottom:6px;font-weight:600}
  input[type=password]{width:100%;padding:10px 12px;border-radius:8px;border:1px solid var(--border);background:var(--bg);color:var(--text);font-size:15px;outline:none;transition:border-color .15s}
  input[type=password]:focus{border-color:var(--accent)}
  .submit-btn{margin-top:14px;width:100%;padding:10px 14px;border:none;border-radius:8px;background:#238636;color:#fff;font-size:14px;font-weight:600;cursor:pointer;transition:background .15s}
  .submit-btn:hover{background:#2ea043}
  .submit-btn:disabled{opacity:.6;cursor:not-allowed}
  .err{margin-top:12px;font-size:13px;color:var(--red);min-height:18px}
</style>
</head>
<body>
  <button type="button" class="theme-fab" id="login-theme-btn" aria-label="Chuyển chế độ sáng / tối"></button>
  <form class="card" id="login-form">
    <div class="brand"><span>🏭</span><span>SoftwareFactory</span></div>
    <div class="sub">Nhập mật khẩu để truy cập Dashboard</div>
    <label for="pw">Password</label>
    <input id="pw" name="password" type="password" autocomplete="current-password" placeholder="••••••••" autofocus required>
    <button type="submit" class="submit-btn" id="submit-btn">Đăng nhập</button>
    <div class="err" id="err"></div>
  </form>
<script>
const themeBtn=document.getElementById('login-theme-btn');
function syncLoginTheme(){
  const light=document.documentElement.dataset.theme==='light';
  themeBtn.textContent=light?'🌙 Dark':'☀️ Light';
}
themeBtn.addEventListener('click',()=>{
  const next=document.documentElement.dataset.theme==='light'?'dark':'light';
  document.documentElement.dataset.theme=next;
  try{localStorage.setItem('sf_theme',next);}catch(_){}
  syncLoginTheme();
});
syncLoginTheme();
const form=document.getElementById('login-form');
const pw=document.getElementById('pw');
const err=document.getElementById('err');
const btn=document.getElementById('submit-btn');
const defaultBtnText=btn.textContent;
form.addEventListener('submit',async(e)=>{
  e.preventDefault();
  if(btn.disabled)return;
  err.textContent='';
  btn.disabled=true;
  btn.textContent='Đang đăng nhập...';
  let navigating=false;
  let timer=null;
  const ctrl=typeof AbortController==='function'?new AbortController():null;
  if(ctrl)timer=setTimeout(()=>ctrl.abort(),15000);
  try{
    const r=await fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:pw.value}),signal:ctrl?ctrl.signal:undefined});
    const d=await r.json().catch(()=>({ok:false,error:'Login failed'}));
    if(r.ok&&d.ok){navigating=true;btn.textContent='Đang chuyển hướng...';window.location.href='/';return;}
    err.textContent=d.error||'Mật khẩu không đúng';
    pw.select();
  }catch(ex){
    err.textContent=(ex&&ex.name==='AbortError')?'Hết thời gian chờ phản hồi từ server':'Không kết nối được server';
  }finally{
    if(timer!==null)clearTimeout(timer);
    if(!navigating){btn.disabled=false;btn.textContent=defaultBtnText;}
  }
});
</script>
</body>
</html>
"""


_AUTH_CACHE_LOCK = threading.Lock()
_AUTH_CACHE: dict[str, Any] = {
    "mtime": -1.0,
    "size": -1,
    "password": "",
    "secret": "",
    "derived_key": None,
    "derived_secret": "",
}


def _load_auth_config() -> tuple[str, str]:
    """Return (credential_or_sentinel, session_secret).

    P1.4 Fail-Closed Contract:
    - Prefers `password_hash` (scrypt) from `dashboard-auth.json` (or `SF_DASHBOARD_PASSWORD_HASH`),
      with backwards-compatible verification of legacy `password` / `SF_DASHBOARD_PASSWORD`.
    - NEVER fails open: if auth config is missing, empty, or corrupt, returns
      `(auth_store.AUTH_UNCONFIGURED_SENTINEL, secret)` so protected routes deny access
      until `sf auth bootstrap` is executed locally.
    """
    env_pw_hash = (os.environ.get("SF_DASHBOARD_PASSWORD_HASH") or "").strip()
    env_pw = os.environ.get("SF_DASHBOARD_PASSWORD", "")
    env_sec = os.environ.get("SF_DASHBOARD_SESSION_SECRET", "")
    file_cred = ""
    file_sec = ""
    if AUTH_CONFIG_PATH.is_file():
        try:
            st = AUTH_CONFIG_PATH.stat()
            with _AUTH_CACHE_LOCK:
                if _AUTH_CACHE["mtime"] == st.st_mtime and _AUTH_CACHE["size"] == st.st_size:
                    file_cred = _AUTH_CACHE["password"]
                    file_sec = _AUTH_CACHE["secret"]
                else:
                    cfg = json.loads(AUTH_CONFIG_PATH.read_text(encoding="utf-8"))
                    if not isinstance(cfg, dict):
                        raise ValueError("Invalid auth config format")
                    raw_hash = str(cfg.get("password_hash") or "").strip()
                    raw_plain = str(cfg.get("password") or "")
                    if auth_store.is_scrypt_hash(raw_hash):
                        file_cred = raw_hash
                    elif raw_plain:
                        file_cred = raw_plain
                    else:
                        file_cred = ""
                    file_sec = str(cfg.get("session_secret") or "")
                    _AUTH_CACHE.update({
                        "mtime": st.st_mtime,
                        "size": st.st_size,
                        "password": file_cred,
                        "secret": file_sec,
                        "derived_key": None,
                    })
        except (OSError, json.JSONDecodeError, ValueError):
            with _AUTH_CACHE_LOCK:
                file_cred = _AUTH_CACHE["password"] or auth_store.AUTH_UNCONFIGURED_SENTINEL
                file_sec = _AUTH_CACHE["secret"] or _FALLBACK_SESSION_SECRET
    else:
        with _AUTH_CACHE_LOCK:
            if _AUTH_CACHE["password"]:
                file_cred = _AUTH_CACHE["password"]
                file_sec = _AUTH_CACHE["secret"] or _FALLBACK_SESSION_SECRET
    credential = env_pw_hash or env_pw or file_cred
    raw_secret = env_sec or file_sec or _FALLBACK_SESSION_SECRET
    if not credential:
        # Fail-closed when unconfigured — require local `sf auth bootstrap`.
        return auth_store.AUTH_UNCONFIGURED_SENTINEL, raw_secret
    if credential == auth_store.AUTH_UNCONFIGURED_SENTINEL:
        return auth_store.AUTH_UNCONFIGURED_SENTINEL, raw_secret
    dkey = (credential, raw_secret)
    with _AUTH_CACHE_LOCK:
        if _AUTH_CACHE["derived_key"] == dkey:
            return credential, _AUTH_CACHE["derived_secret"]
    pw_fp = hashlib.sha256(credential.encode("utf-8")).hexdigest()[:16]
    secret = f"{raw_secret}:{pw_fp}"
    with _AUTH_CACHE_LOCK:
        _AUTH_CACHE["derived_key"] = dkey
        _AUTH_CACHE["derived_secret"] = secret
    return credential, secret


def _session_signing_key(secret: str, password: str = "") -> bytes:
    if password and password != auth_store.AUTH_UNCONFIGURED_SENTINEL:
        pw_fp = hashlib.sha256(password.encode("utf-8")).hexdigest()[:16]
        suffix = f":{pw_fp}"
        if not secret.endswith(suffix):
            return f"{secret}{suffix}".encode("utf-8")
    return secret.encode("utf-8")


def _make_session_token(
    secret: str,
    ttl: int = SESSION_TTL_SECONDS,
    *,
    password: str = "",
    jti: str = "",
) -> str:
    exp = int(time.time()) + max(1, int(ttl))
    tok_jti = (jti or secrets.token_hex(16)).strip()
    if password:
        payload = f"sf:v3:{exp}:{tok_jti}"
        key = _session_signing_key(secret, password)
        sig = hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"v3.{exp}.{tok_jti}.{sig}"
    payload = f"sf:v3u:{exp}:{tok_jti}"
    key = secret.encode("utf-8")
    sig = hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"v3u.{exp}.{tok_jti}.{sig}"


def _parse_session_token(token: str) -> tuple[str, int, str, str] | None:
    if not token or "." not in token:
        return None
    parts = token.split(".")
    if len(parts) != 4:
        return None
    ver, exp_str, jti, sig = parts
    if ver not in ("v3", "v3u") or not jti or not sig:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", jti):
        return None
    try:
        exp = int(exp_str)
    except ValueError:
        return None
    return ver, exp, jti, sig


def _verify_session_token(token: str, secret: str, *, password: str = "") -> bool:
    parsed = _parse_session_token(token)
    if parsed is None:
        return False
    ver, exp, jti, sig = parsed
    if exp < int(time.time()):
        return False
    if auth_store.is_jti_revoked(jti):
        return False
    if ver == "v3":
        payload = f"sf:v3:{exp}:{jti}"
        key = _session_signing_key(secret, password)
    else:
        payload = f"sf:v3u:{exp}:{jti}"
        key = secret.encode("utf-8")
    expected = hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


_AUTH_FAILURES_MAX_ENTRIES = 1024


def _check_rate_limit(client_ip: str) -> bool:
    """Return True if request is allowed, False if per-IP or global rate-limited."""
    now = time.time()
    with _AUTH_RATE_LOCK:
        global _AUTH_GLOBAL_FAILURES
        _AUTH_GLOBAL_FAILURES = [t for t in _AUTH_GLOBAL_FAILURES if (now - t) < AUTH_WINDOW_SECONDS]
        if len(_AUTH_GLOBAL_FAILURES) >= AUTH_GLOBAL_MAX_FAILURES:
            return False
        raw = _AUTH_FAILURES.get(client_ip)
        if not raw:
            return True
        stamps = [t for t in raw if (now - t) < AUTH_WINDOW_SECONDS]
        if stamps:
            _AUTH_FAILURES[client_ip] = stamps
        else:
            _AUTH_FAILURES.pop(client_ip, None)
        return len(stamps) < AUTH_MAX_FAILURES


def _record_auth_failure(client_ip: str) -> None:
    now = time.time()
    with _AUTH_RATE_LOCK:
        global _AUTH_GLOBAL_FAILURES
        _AUTH_GLOBAL_FAILURES = [t for t in _AUTH_GLOBAL_FAILURES if (now - t) < AUTH_WINDOW_SECONDS]
        _AUTH_GLOBAL_FAILURES.append(now)
        stamps = [t for t in _AUTH_FAILURES.get(client_ip, []) if (now - t) < AUTH_WINDOW_SECONDS]
        stamps.append(now)
        _AUTH_FAILURES.pop(client_ip, None)
        _AUTH_FAILURES[client_ip] = stamps
        if len(_AUTH_FAILURES) > _AUTH_FAILURES_MAX_ENTRIES:
            stale = [k for k, v in _AUTH_FAILURES.items() if not any((now - t) < AUTH_WINDOW_SECONDS for t in v)]
            for k in stale:
                _AUTH_FAILURES.pop(k, None)
            while len(_AUTH_FAILURES) > _AUTH_FAILURES_MAX_ENTRIES:
                oldest_key = next(iter(_AUTH_FAILURES))
                if oldest_key == client_ip and len(_AUTH_FAILURES) > 1:
                    it = iter(_AUTH_FAILURES)
                    next(it)
                    oldest_key = next(it)
                _AUTH_FAILURES.pop(oldest_key, None)


def _clear_auth_failures(client_ip: str) -> None:
    with _AUTH_RATE_LOCK:
        _AUTH_FAILURES.pop(client_ip, None)

# Concurrency guard for registry mutations / scans / enrichments
_REGISTRY_SCAN_LOCK = REGISTRY_LOCK  # subprocesses also rewrite the entire registry
STORAGE_LOCK = threading.Lock()
_STORAGE_COND = threading.Condition(STORAGE_LOCK)
_STORAGE_REFRESHING = False
FEATURES_LOCK = threading.Lock()
STORAGE_CACHE = {"data": None, "fetched_at": 0.0}
STORAGE_CACHE_TTL = 300  # seconds

# High-speed hot-path caches (single-flight + mtime/TTL invalidation)
_FACTORY_HEALTH_LOCK = threading.Lock()
_FACTORY_HEALTH_COND = threading.Condition(_FACTORY_HEALTH_LOCK)
_FACTORY_HEALTH_CACHE: dict[str, Any] = {
    "data": None,
    "ts": 0.0,
    "manifest_mtime_ns": -1,
    "refreshing": False,
}
_FACTORY_HEALTH_TTL = 15.0

_GUARD_CACHE_LOCK = threading.Lock()
_GUARD_CACHE_COND = threading.Condition(_GUARD_CACHE_LOCK)
_GUARD_CACHE: dict[str, Any] = {"data": None, "ts": 0.0, "exc_mtime_ns": -1, "refreshing": False}
_GUARD_CACHE_TTL = 120.0

_STORAGE_SUMMARY_LOCK = threading.Lock()
_STORAGE_SUMMARY_COND = threading.Condition(_STORAGE_SUMMARY_LOCK)
_STORAGE_SUMMARY_CACHE: dict[str, Any] = {"data": None, "ts": 0.0, "refreshing": False}
_STORAGE_SUMMARY_TTL = 30.0

_SYS_DIR_KB_LOCK = threading.Lock()
_SYS_DIR_KB_CACHE: dict[str, Any] = {"kb": 0, "ts": 0.0}

_CHROME_OVERVIEW_LOCK = threading.Lock()
_CHROME_OVERVIEW_CACHE: dict[str, Any] = {"data": None, "ts": 0.0, "manifest_mtime_ns": -1}
_CHROME_OVERVIEW_TTL = 5.0

_FACTORY_GIT_LOCK = threading.Lock()
_FACTORY_GIT_CACHE: dict[str, Any] = {"data": None, "ts": 0.0}

_PROJECT_OVERVIEW_CACHE_LOCK = threading.Lock()
_PROJECT_OVERVIEW_CACHE: dict[str, tuple[float, str, dict]] = {}
_PROJECT_OVERVIEW_TTL = 30.0

_STATIC_CACHE_LOCK = threading.Lock()
_STATIC_ASSET_CACHE: dict[str, tuple[int, int, bytes, bytes | None, str, str]] = {}
_COMPRESSIBLE_EXTS = {".html", ".js", ".mjs", ".css", ".svg", ".json", ".map", ".txt"}

GUARDED_SYMLINK_PATHS = [
    ("Playwright Browsers", str(HOME_DIR / "Library/Caches/ms-playwright"), "browser"),
    ("pnpm Home & Store", str(HOME_DIR / "Library/pnpm"), "pkg"),
    ("pnpm Metadata Cache", str(HOME_DIR / "Library/Caches/pnpm"), "cache"),
    ("npm Cache (~/.npm)", str(HOME_DIR / ".npm"), "cache"),
    ("Bun Install (~/.bun)", str(HOME_DIR / ".bun"), "pkg"),
    ("Bun Cache", str(HOME_DIR / "Library/Caches/bun"), "cache"),
    ("HuggingFace Models", str(HOME_DIR / ".cache/huggingface"), "ai"),
    ("Expo Cache (~/.expo)", str(HOME_DIR / ".expo"), "cache"),
    ("CloakBrowser Runtime", str(HOME_DIR / ".cloakbrowser"), "browser"),
    ("node-gyp Headers", str(HOME_DIR / "Library/Caches/node-gyp"), "cache"),
    ("TypeScript Cache", str(HOME_DIR / "Library/Caches/typescript"), "cache"),
    ("VS Code Data", str(HOME_DIR / "Library/Application Support/Code"), "ide"),
    ("VS Code Extensions", str(HOME_DIR / ".vscode/extensions"), "ide"),
    ("VS Code Server", str(HOME_DIR / ".vscode-server"), "ide"),
    ("gstack", str(HOME_DIR / ".gstack"), "tool"),
    ("Codex Sessions", str(HOME_DIR / ".codex/sessions"), "app"),
    ("Downloads Folder", str(HOME_DIR / "Downloads"), "user"),
]

AUTO_ENRICH_INTERVAL_HOURS = max(1.0, float(os.environ.get("SF_AUTO_ENRICH_HOURS", "6")))

RESOURCE_DRIFT_FINDING_CATEGORIES: frozenset[str] = frozenset({
    "resource_security_advisory",
    "resource_version_drift",
    "resource_archived",
    "resource_license_changed",
})

WATCHER_STATE = {
    "running": False,
    "interval_seconds": 60,
    "auto_enrich_interval_hours": AUTO_ENRICH_INTERVAL_HOURS,
    "last_check": None,
    "last_auto_scan": None,
    "last_auto_enrich": None,
    "last_drift_sync": None,
    "auto_scans_count": 0,
    "drift_alerts_count": 0,
    "synced_findings_open": 0,
    "scanning_now": False,
    "enriching_now": False,
    "last_error": None,
}

# Pre-defined comparison groups for 1-click head-to-head views in Dashboard
COMPARE_PRESETS = [
    {
        "id": "agent-skills",
        "label": "🤖 Agent Skills",
        "ids": [
            "addyosmani-agent-skills",
            "cloudflare-skills",
            "anthropics-skills",
            "mattpocock-skills",
            "leonxlnx-taste-skill",
            "sickn33-agentic-awesome-skills",
        ],
    },
    {
        "id": "browser-automation",
        "label": "🌐 Browser Automation",
        "ids": ["playwright", "cloakbrowser", "patchright"],
    },
    {
        "id": "frameworks",
        "label": "🏗️ Frameworks",
        "ids": ["plasmo-framework", "nextjs", "hono-framework", "fastapi", "expo"],
    },
    {
        "id": "devtools",
        "label": "🔧 Dev & Workflow Tools",
        "ids": ["gstack", "dyad", "wrangler", "turborepo", "biomejs", "vitest"],
    },
    {
        "id": "services",
        "label": "☁️ Cloud Services",
        "ids": ["cloudflare-d1", "supabase"],
    },
    {
        "id": "ref-translation",
        "label": "📖 Translation / Dict Refs",
        "ids": ["ref-kiss-translator", "ref-ext-saladict", "ref-easysubs", "ref-ecdict"],
    },
    {
        "id": "ref-video",
        "label": "📖 Video Download Refs",
        "ids": ["ref-douyin-tiktok-download-api", "ref-youtube-dl"],
    },
]


# ── Helpers ────────────────────────────────────────────────


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _parse_int_param(
    raw: Any,
    default: int,
    *,
    min_val: int | None = None,
    max_val: int | None = None,
    name: str = "parameter",
) -> int:
    if raw is None or raw == "":
        val = default
    elif isinstance(raw, bool):
        raise ValueError(f"Invalid integer for {name}")
    else:
        try:
            val = int(str(raw).strip()) if isinstance(raw, str) else int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid integer for {name}") from exc
    if min_val is not None:
        val = max(min_val, val)
    if max_val is not None:
        val = min(max_val, val)
    return val


_DISK_SIZE_LOCK = threading.Lock()
_DISK_SIZE_CACHE: dict[str, tuple[float, str]] = {}  # path -> (timestamp, size_str)
_DISK_SIZE_INFLIGHT: set[str] = set()


def _refresh_disk_size_bg(key: str) -> None:
    try:
        result = subprocess.run(["du", "-sh", key], capture_output=True, text=True, timeout=60)
        if result.stdout:
            val = result.stdout.split()[0]
            with _DISK_SIZE_LOCK:
                _DISK_SIZE_CACHE[key] = (time.time(), val)
    except Exception:
        pass
    finally:
        with _DISK_SIZE_LOCK:
            _DISK_SIZE_INFLIGHT.discard(key)


def _schedule_disk_size_bg(key: str) -> None:
    with _DISK_SIZE_LOCK:
        if key in _DISK_SIZE_INFLIGHT:
            return
        _DISK_SIZE_INFLIGHT.add(key)
    try:
        threading.Thread(target=_refresh_disk_size_bg, args=(key,), daemon=True).start()
    except Exception:
        with _DISK_SIZE_LOCK:
            _DISK_SIZE_INFLIGHT.discard(key)


_DISK_SIZE_SEEDED = False


def _seed_disk_size_cache_once() -> None:
    global _DISK_SIZE_SEEDED
    if _DISK_SIZE_SEEDED:
        return
    _DISK_SIZE_SEEDED = True
    snap = SF_ROOT / "dashboard" / "data" / "projects-registry.json"
    if not snap.is_file():
        return
    try:
        items = json.loads(snap.read_text(encoding="utf-8"))
        if isinstance(items, list):
            # Seed with an aged timestamp so values display immediately while refreshing async
            seed_ts = time.time() - 240.0
            with _DISK_SIZE_LOCK:
                for p in items:
                    if isinstance(p, dict) and p.get("path") and p.get("size") and p.get("size") != "?":
                        _DISK_SIZE_CACHE.setdefault(str(p["path"]), (seed_ts, str(p["size"])))
    except Exception:
        pass


def disk_size(path: Path, async_if_slow: bool = False) -> str:
    _seed_disk_size_cache_once()
    key = str(path)
    now = time.time()
    with _DISK_SIZE_LOCK:
        cached = _DISK_SIZE_CACHE.get(key)
    if cached and (now - cached[0]) < 300:
        return cached[1]
    if async_if_slow:
        _schedule_disk_size_bg(key)
        if cached:
            return cached[1]
        return "~61G (updating)" if key == str(SF_ROOT) else "…"
    try:
        result = subprocess.run(
            ["du", "-sh", key], capture_output=True, text=True, timeout=5
        )
        val = result.stdout.split()[0] if result.stdout else "?"
        with _DISK_SIZE_LOCK:
            _DISK_SIZE_CACHE[key] = (time.time(), val)
        return val
    except Exception:
        _schedule_disk_size_bg(key)
        return cached[1] if cached else "…"


def last_modified(path: Path) -> str:
    try:
        ts = path.stat().st_mtime
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "?"


def resolve_link(path: Path) -> Path:
    try:
        return path.resolve()
    except Exception:
        return path


def load_registry_data() -> dict:
    if not REGISTRY_PATH.exists():
        return {"resources": [], "trials": []}
    return json.loads(REGISTRY_PATH.read_text())


_get_display_score = compute_display_score
_resource_evidence = compute_resource_evidence


def _is_significant(r: dict) -> bool:
    """Significant = hand-curated OR used in >= 2 canonical projects OR manually evaluated."""
    if r.get("curated"):
        return True
    ae = r.get("auto_experience") or {}
    if ae.get("usage_spread", 0) >= 2:
        return True
    if r.get("experience", {}).get("experience_score") is not None:
        return True
    if "auto-discovered" not in r.get("tags", []):
        return True
    return False


# ── Background Auto-Watcher (Read-Only) ────────────────────

_WATCH_MANIFEST_NAMES: frozenset[str] = frozenset({
    "package.json", "pnpm-lock.yaml", "package-lock.json", "yarn.lock", "bun.lock", "bun.lockb",
    "requirements.txt", "pyproject.toml", "uv.lock", "poetry.lock",
    "Cargo.toml", "go.mod", "wrangler.toml", "wrangler.jsonc", "wrangler.json",
    "turbo.json", "biome.json", "biome.jsonc",
})
_WATCH_SKIP_DIRS: frozenset[str] = frozenset({
    ".git", "node_modules", ".next", ".turbo", ".nuxt", ".svelte-kit", ".venv", "venv",
    "__pycache__", "dist", "build", "coverage", ".cache", ".pytest_cache", "target", "out",
    "project-os", "tmp", ".plasmo", ".expo", ".wrangler",
})
_WATCH_GIT_REFS: tuple[str, ...] = (".git/HEAD", ".git/index", "app/.git/HEAD", ".gstack")


def _iter_project_manifests(root: Path, *, max_depth: int = 3):
    """Yield `(abs_path, mtime)` for manifest/lockfiles up to `max_depth` (catches monorepo sub-apps)."""
    root_ignore = factory_health.load_project_ignore_dirs(root)
    stack: list[tuple[str, int]] = [(str(root), 0)]
    while stack:
        cur_dir, depth = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    name = entry.name
                    if name in _WATCH_MANIFEST_NAMES:
                        try:
                            yield entry.path, entry.stat(follow_symlinks=True).st_mtime
                        except OSError:
                            pass
                    elif depth < max_depth and name not in _WATCH_SKIP_DIRS and not name.startswith(".") and not (depth == 0 and name in root_ignore):
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append((entry.path, depth + 1))
                        except OSError:
                            pass
        except OSError:
            pass


def _compute_projects_fingerprint_with_mtime() -> tuple[str, float]:
    """Fast read-only fingerprint of project manifests (incl. monorepo sub-apps & lockfiles) & git refs."""
    sig_parts: list[str] = []
    seen: set[str] = set()
    max_manifest_mtime = 0.0
    scan_dirs: list[Path] = []
    for base in [SF_ROOT / "projects", SF_ROOT / "archive"]:
        if not base.exists():
            continue
        candidates = []
        for sub in base.iterdir():
            if sub.is_dir() and not sub.name.startswith("."):
                candidates.extend(sub.iterdir())
        scan_dirs.extend(sorted(candidates))
    scan_dirs.extend(sorted(factory_health.get_external_project_roots(SF_ROOT).values()))
    for d in scan_dirs:
        if not (d.is_dir() or d.is_symlink()):
            continue
        real = resolve_link(d)
        rkey = str(real)
        if rkey in seen or not real.is_dir():
            continue
        seen.add(rkey)
        for mpath, mtime in _iter_project_manifests(real, max_depth=3):
            sig_parts.append(f"{mpath}:{int(mtime)}")
            if mtime > max_manifest_mtime:
                max_manifest_mtime = mtime
        for rel in _WATCH_GIT_REFS:
            p = real / rel
            try:
                if p.exists():
                    st = p.stat()
                    sig_parts.append(f"{rkey}/{rel}:{int(st.st_mtime)}")
            except Exception:
                pass
    return "|".join(sorted(sig_parts)), max_manifest_mtime


def _compute_projects_fingerprint() -> str:
    """Fast read-only fingerprint of project manifests & git HEADs (~50ms across monorepos)."""
    return _compute_projects_fingerprint_with_mtime()[0]


def _is_scan_stale_for_manifests(reg: dict, max_manifest_mtime: float, *, now_ts: float | None = None) -> bool:
    """Return True if any project manifest/lockfile is newer than `last_scan.date` (with 60s minute-rounding grace)."""
    if max_manifest_mtime <= 0.0:
        return False
    cur_ts = time.time() if now_ts is None else float(now_ts)
    if max_manifest_mtime > cur_ts + 60.0:
        return False
    last_date = str((reg.get("last_scan") or {}).get("date") or "").strip()
    if not last_date:
        return True
    try:
        scan_ts = datetime.strptime(last_date[:16], "%Y-%m-%d %H:%M").timestamp()
    except ValueError:
        return True
    return max_manifest_mtime > (scan_ts + 60.0)


def _is_full_enrich_stale(reg: dict, max_age_hours: float | None = None) -> bool:
    """Return True if full GitHub/npm/PyPI enrichment is missing or older than `max_age_hours`.

    Checks `last_full_enriched` first; falls back to the oldest `fetched_at` among enrichable
    resources so a 0-target `--only-missing` run can never starve periodic full drift checks.
    """
    hours = float(max_age_hours if max_age_hours is not None else AUTO_ENRICH_INTERVAL_HOURS)
    resources = reg.get("resources") or []
    enrichable = [r for r in resources if is_enrichable_resource(r)]
    if not enrichable:
        return False

    now = datetime.now()
    last_full = str(reg.get("last_full_enriched") or "").strip()
    if last_full:
        try:
            dt = datetime.strptime(last_full[:16], "%Y-%m-%d %H:%M")
            return (now - dt).total_seconds() >= hours * 3600.0
        except ValueError:
            return True

    # Legacy fallback when last_full_enriched hasn't been written yet: check oldest enrichable fetched_at
    oldest_dt: datetime | None = None
    for r in enrichable:
        ft = str((r.get("auto_metrics") or {}).get("fetched_at") or "").strip()
        if not ft:
            return True
        try:
            dt = datetime.strptime(ft[:16], "%Y-%m-%d %H:%M")
        except ValueError:
            return True
        if oldest_dt is None or dt < oldest_dt:
            oldest_dt = dt
    if oldest_dt is None:
        return True
    return (now - oldest_dt).total_seconds() >= hours * 3600.0


def _safe_sync_drift_findings(trigger_source: str = "schedule") -> dict | None:
    """Sync registry drift alerts into Control Plane findings when runtime is available."""
    try:
        cp = _CONTROL_PLANE
        if cp is None:
            return None
        cp.ensure_initialized()
        return sync_resource_drift_findings(cp, trigger_source=trigger_source)
    except Exception:
        return None


def _auto_watcher_loop():
    WATCHER_STATE["running"] = True
    last_fp = None
    last_stale_enrich_ts = 0.0
    while True:
        try:
            WATCHER_STATE["last_check"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            fp, max_manifest_mtime = _compute_projects_fingerprint_with_mtime()
            startup_stale = False
            if last_fp is None:
                # Initial lightweight drift-count / findings sync on startup; also catch manifests modified during downtime
                reg0 = load_registry_data()
                WATCHER_STATE["drift_alerts_count"] = len(_collect_resource_drift_alerts(reg0.get("resources", [])))
                _safe_sync_drift_findings(trigger_source="schedule")
                startup_stale = _is_scan_stale_for_manifests(reg0, max_manifest_mtime)
            needs_scan = startup_stale or (last_fp is not None and fp != last_fp)
            if needs_scan:
                # Project manifest or git commit changed -> auto re-scan + instant drift recompute!
                reason = "stale manifests on startup" if startup_stale else "project changes"
                print(f"  🔄 [Auto-Watcher] Detected {reason}, running automatic resource scan...")
                res = api_rescan(mode="full")
                if res.get("ok"):
                    WATCHER_STATE["last_auto_scan"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    WATCHER_STATE["auto_scans_count"] += 1
                    WATCHER_STATE["last_error"] = None
                    # Auto-enrich only newly discovered ENRICHABLE resources lacking GitHub/npm metrics
                    reg = load_registry_data()
                    missing = [
                        r for r in reg.get("resources", [])
                        if (r.get("auto_metrics") or {}).get("auto_score") is None and is_enrichable_resource(r)
                    ]
                    if missing:
                        api_enrich(only_missing=True)
                    _safe_sync_drift_findings(trigger_source="event")
                else:
                    WATCHER_STATE["last_error"] = res.get("error") or "Resource scan failed"
            # A failed scan must retry even when no further files change.
            if not needs_scan or res.get("ok"):
                last_fp = fp

            # Periodic ETag-cached full GitHub/npm/PyPI drift & CVE refresh (uses 304 Not Modified -> ~0 quota)
            now_mono = time.monotonic()
            if (now_mono - last_stale_enrich_ts) >= 900.0:
                reg = load_registry_data()
                if _is_full_enrich_stale(reg):
                    enr = api_enrich(enrich_all=True)
                    if enr.get("ok"):
                        WATCHER_STATE["last_auto_enrich"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        _safe_sync_drift_findings(trigger_source="schedule")
                last_stale_enrich_ts = now_mono
        except Exception as e:
            WATCHER_STATE["last_error"] = str(e)
        time.sleep(WATCHER_STATE["interval_seconds"])


def start_auto_watcher():
    _schedule_disk_size_bg(str(SF_ROOT))
    t = threading.Thread(target=_auto_watcher_loop, daemon=True, name="ResourceAutoWatcher")
    t.start()


def _manifest_mtime_ns() -> int:
    try:
        return (SF_ROOT / "factory.yaml").stat().st_mtime_ns
    except OSError:
        return -1


def _invalidate_factory_health_cache() -> None:
    with _FACTORY_HEALTH_COND:
        _FACTORY_HEALTH_CACHE["data"] = None
        _FACTORY_HEALTH_CACHE["ts"] = 0.0
    with _PROJECT_OVERVIEW_CACHE_LOCK:
        _PROJECT_OVERVIEW_CACHE.clear()


def _invalidate_chrome_overview_cache() -> None:
    with _CHROME_OVERVIEW_LOCK:
        _CHROME_OVERVIEW_CACHE["data"] = None
        _CHROME_OVERVIEW_CACHE["ts"] = 0.0


def _get_factory_health_cached(*, force: bool = False) -> dict:
    """Single-flight, manifest-mtime-aware TTL cache for evaluate_factory_health(include_disk=False)."""
    now = time.monotonic()
    mtime_ns = _manifest_mtime_ns()
    with _FACTORY_HEALTH_COND:
        if (
            not force
            and _FACTORY_HEALTH_CACHE["data"] is not None
            and _FACTORY_HEALTH_CACHE["manifest_mtime_ns"] == mtime_ns
            and (now - _FACTORY_HEALTH_CACHE["ts"]) < _FACTORY_HEALTH_TTL
        ):
            return _FACTORY_HEALTH_CACHE["data"]
        if _FACTORY_HEALTH_CACHE["refreshing"]:
            while _FACTORY_HEALTH_CACHE["refreshing"]:
                _FACTORY_HEALTH_COND.wait(timeout=0.5)
            if _FACTORY_HEALTH_CACHE["data"] is not None:
                return _FACTORY_HEALTH_CACHE["data"]
        _FACTORY_HEALTH_CACHE["refreshing"] = True
    try:
        report = factory_health.evaluate_factory_health(SF_ROOT, include_disk=False)
        with _FACTORY_HEALTH_COND:
            _FACTORY_HEALTH_CACHE["data"] = report
            _FACTORY_HEALTH_CACHE["ts"] = time.monotonic()
            _FACTORY_HEALTH_CACHE["manifest_mtime_ns"] = mtime_ns
        return report
    finally:
        with _FACTORY_HEALTH_COND:
            _FACTORY_HEALTH_CACHE["refreshing"] = False
            _FACTORY_HEALTH_COND.notify_all()


# ── API Functions ──────────────────────────────────────────

def api_projects():
    """Unified project registry enriched with live Health Score, Gates G0-G4, and detected tech."""
    report = _get_factory_health_cached()
    projects = [dict(p) for p in report["projects"]]

    # Map project -> top detected resources from registry for richer tech tags
    reg = load_registry_data()
    proj_detected_tech = {}
    for r in reg.get("resources", []):
        ae = r.get("auto_experience") or {}
        for pname in ae.get("projects_list", []):
            proj_detected_tech.setdefault(pname, []).append(r["id"])

    known_tech = {
        "nextjs", "react", "typescript", "tailwindcss", "plasmo-framework",
        "hono-framework", "fastapi", "playwright", "cloakbrowser", "vitest",
        "wrangler", "cloudflare-d1", "zod", "radix-ui", "supabase", "expo",
        "better-auth", "turborepo", "biomejs", "pg", "vite", "drizzle-orm",
    }

    for p in projects:
        p["size"] = disk_size(Path(p["path"]), async_if_slow=True)
        tech = list(p.get("tech", []))
        for t in proj_detected_tech.get(p["name"], []):
            if t in known_tech and t not in tech:
                tech.append(t)
        p["tech"] = tech[:12]
        # Keep response compact (detailed per-check lists live in /api/health or CLI)
        p.pop("gates", None)

    return projects


def _factory_git_summary() -> dict:
    now = time.monotonic()
    with _FACTORY_GIT_LOCK:
        cached = _FACTORY_GIT_CACHE.get("data")
        if cached is not None and (now - _FACTORY_GIT_CACHE.get("ts", 0.0)) < 5.0:
            return dict(cached)
    branch = "main"
    dirty = 0
    try:
        # Fast direct .git/HEAD read avoids a git subprocess
        head_file = SF_ROOT / ".git" / "HEAD"
        if head_file.is_file():
            head_txt = head_file.read_text(encoding="utf-8", errors="ignore").strip()
            if head_txt.startswith("ref: refs/heads/"):
                branch = head_txt[len("ref: refs/heads/"):]
            elif head_txt:
                branch = head_txt[:8]
        rc2, out2, _ = factory_health._run_git(SF_ROOT, ["status", "--porcelain"])
        if rc2 == 0:
            dirty = len([ln for ln in out2.splitlines() if ln.strip()])
    except Exception:
        pass
    out = {"git_branch": branch, "git_dirty": dirty}
    with _FACTORY_GIT_LOCK:
        _FACTORY_GIT_CACHE["data"] = out
        _FACTORY_GIT_CACHE["ts"] = time.monotonic()
    return dict(out)


def api_dashboard_summary(cp: ControlPlaneRuntime | None = None) -> dict:
    """Compact high-signal operational snapshot for the unified Dashboard + Agent Chat workspace."""
    report = _get_factory_health_cached()
    projs = report.get("projects") or []
    active = [p for p in projs if p.get("status") == "active"]
    paused = [p for p in projs if p.get("status") == "paused"]
    archived = [p for p in projs if p.get("status") == "archived"]

    fg = _factory_git_summary()
    factory_project = {
        "name": "factory",
        "display_name": "SoftwareFactory",
        "status": "active",
        "category": "factory",
        "path": str(SF_ROOT.resolve()),
        "description": "SoftwareFactory Root — quản trị toàn bộ hệ thống & các project",
        "pinned": True,
        "pin_order": 1,
        "is_factory": True,
        "has_git": True,
        "git_branch": fg["git_branch"],
        "git_dirty": fg["git_dirty"],
    }

    storage: dict = {}
    try:
        storage = api_storage_summary() or {}
    except Exception:
        storage = {}

    cp_info: dict = {"ok": False}
    if cp is not None:
        try:
            try:
                st = cp.status_summary(include_toolchain=False, include_details=False)
            except TypeError:
                st = cp.status_summary()
            tot = cp.kpi.run_totals()
            open_findings_count = cp.gov.count_open_findings()
            open_findings = cp.gov.list_findings(status="open", limit=8)
            recent_runs_raw = cp.db.list_runs(limit=5)
            live_runs = _list_unified_active_runs(cp)
            gov = st.get("governor") or {}
            sg = st.get("sandbox_gate") or {}

            def _finding_preview(ev) -> str:
                if not isinstance(ev, dict):
                    return str(ev or "")[:120]
                for key in ("message", "error", "reason", "path", "summary", "detail"):
                    val = ev.get(key)
                    if val:
                        return str(val)[:140]
                try:
                    return json.dumps(ev, ensure_ascii=False)[:140]
                except Exception:
                    return ""

            cp_info = {
                "ok": True,
                "volume_name": (st.get("volume") or {}).get("name") or "WD_BLACK",
                "ram_available_mb": gov.get("ram_available_mb"),
                "warn_available_ram_mb": gov.get("warn_available_ram_mb", 4096),
                "min_available_ram_mb": gov.get("min_available_ram_mb", 4096),
                "swap_used_mb": gov.get("swap_used_mb"),
                "cpu_load_1m": gov.get("cpu_load_1m"),
                "ram_pressure_level": gov.get("ram_pressure_level") or "normal",
                "admitted_concurrency": gov.get("admitted_concurrency"),
                "admitted_background_concurrency": gov.get("admitted_background_concurrency"),
                "available_background_slots": gov.get("available_background_slots"),
                "unlimited_concurrency": bool(gov.get("unlimited_concurrency")),
                "active_slots": gov.get("active_slots", len(live_runs)),
                "active_interactive_slots": gov.get("active_interactive_slots", 0),
                "active_planning_extra_slots": gov.get("active_planning_extra_slots", 0),
                "active_background_slots": gov.get("active_background_slots", 0),
                "planning_extra_allowed": bool(gov.get("planning_extra_allowed", True)),
                "pending_background_runs": int(gov.get("pending_background_runs") or 0),
                "heavy_workloads": list(gov.get("heavy_workloads") or []),
                "governor_reasons": list(gov.get("reasons") or []),
                "sandbox_verified": bool(sg.get("sandbox_verified")),
                "active_runs": len(live_runs),
                "live_runs": live_runs[:8],
                "all_runs_count": int(tot.get("all_runs_count") or 0),
                "all_runs_tokens": int(tot.get("all_runs_tokens") or 0),
                "verified_adapters": list(st.get("verified_adapters") or []),
                "chat_job_durability": _get_chat_job_durability_status(),
                "open_findings_count": open_findings_count,
                "open_findings": [
                    {
                        "id": f.get("id"),
                        "project_slug": f.get("project_slug"),
                        "severity": f.get("severity"),
                        "category": f.get("category"),
                        "feature_id": f.get("feature_id"),
                        "occurrence_count": int(f.get("occurrence_count") or 1),
                        "evidence_preview": _finding_preview(f.get("evidence")),
                    }
                    for f in open_findings
                ],
                "recent_runs": [
                    {
                        "id": r.get("id"),
                        "project_slug": r.get("project_slug") or "",
                        "feature_id": r.get("feature_id") or "",
                        "execution_profile": r.get("execution_profile") or "",
                        "adapter_id": r.get("adapter_id") or "",
                        "model": r.get("model") or "",
                        "execution_status": r.get("execution_status") or "",
                        "verification_status": r.get("verification_status") or "",
                        "total_tokens": int(r.get("total_tokens") or 0),
                        "duration_ms": r.get("duration_ms"),
                        "created_at": r.get("created_at") or "",
                    }
                    for r in recent_runs_raw
                ],
            }
        except Exception as exc:
            cp_info = {"ok": False, "error": str(exc)[:200]}

    tools_summary: dict = {"connected": 0, "total": 0}
    try:
        tdata = tool_connectors.list_connectors()
        if isinstance(tdata, dict) and tdata.get("ok"):
            tsum = tdata.get("summary") or {}
            tools_summary = {
                "connected": int(tsum.get("connected") or tsum.get("enabled") or 0),
                "total": int(tsum.get("total") or len(tdata.get("connectors") or [])),
            }
    except Exception:
        pass

    def _compact_proj(p: dict) -> dict:
        fmap = p.get("feature_map") or {}
        issues = p.get("issues") or []
        return {
            "name": p.get("name"),
            "display_name": p.get("display_name") or p.get("name"),
            "status": p.get("status"),
            "category": p.get("category"),
            "pinned": bool(p.get("pinned")),
            "pin_order": int(p.get("pin_order", 999)) if p.get("pinned") else 999,
            "external": bool(p.get("external")),
            "description": p.get("description") or "",
            "health_score": p.get("health_score"),
            "health_status": p.get("health_status"),
            "git_branch": p.get("git_branch") or "",
            "git_dirty": int(p.get("git_dirty") or 0),
            "last_commit_date": p.get("last_commit_date") or "",
            "feature_count": int(fmap.get("total_features") or 0),
            "feature_covered": int(fmap.get("covered") or 0),
            "feature_valid": bool(fmap.get("valid", True)),
            "has_tests": bool(p.get("has_tests")),
            "doc_age_days": p.get("doc_age_days"),
            "doc_stale": bool(p.get("doc_stale")),
            "issues_count": len(issues),
            "top_issues": [str(i.get("msg") or "") for i in issues[:3]],
        }

    active_scores = [int(p["health_score"]) for p in active if p.get("health_score") is not None]
    avg_health = round(sum(active_scores) / len(active_scores)) if active_scores else None

    return {
        "ok": True,
        "generated_at": _utc_now_iso(),
        "factory": factory_project,
        "watcher": {
            "running": bool(WATCHER_STATE.get("running")),
            "interval_seconds": int(WATCHER_STATE.get("interval_seconds") or 60),
            "last_auto_scan": WATCHER_STATE.get("last_auto_scan"),
        },
        "tools_summary": tools_summary,
        "projects_summary": {
            "total": len(projs),
            "active": len(active),
            "paused": len(paused),
            "archived": len(archived),
            "healthy": sum(1 for p in active if p.get("health_status") == "healthy"),
            "warning": sum(1 for p in active if p.get("health_status") == "warning"),
            "critical": sum(1 for p in active if p.get("health_status") == "critical"),
            "avg_health_score": avg_health,
            "active_projects": [_compact_proj(p) for p in active],
            "all_projects_brief": [_compact_proj(p) for p in projs if p.get("status") != "archived"][:20],
        },
        "storage": storage,
        "control_plane": cp_info,
    }


def build_live_status_context_markdown(
    *,
    cp: ControlPlaneRuntime | None = None,
    project_slug: str = "factory",
) -> str:
    """Build a compact, secret-free live status digest for Agent Chat ContextCompiler."""
    try:
        summary = api_dashboard_summary(cp=cp)
    except Exception:
        return ""

    ps = summary.get("projects_summary") or {}
    st = summary.get("storage") or {}
    cpi = summary.get("control_plane") or {}
    vols = st.get("volumes") or {}
    int_v = vols.get("internal") or {}
    wd_v = vols.get("wd_black") or {}
    gs = (st.get("guard") or {}).get("summary") or {}

    if project_slug == "factory":
        fac = summary.get("factory") or {}
        lines = [
            f"- Factory Root: `{fac.get('path', SF_ROOT)}` (branch `{fac.get('git_branch', 'main')}`, dirty={fac.get('git_dirty', 0)})",
            f"- Projects: {ps.get('total', 0)} total ({ps.get('active', 0)} active, {ps.get('paused', 0)} paused, {ps.get('archived', 0)} archived)",
        ]
        active_list = ps.get("active_projects") or []
        if active_list:
            lines.append("- Active Projects:")
            for p in active_list[:10]:
                issue_txt = f" | issues: {'; '.join(p['top_issues'][:2])}" if p.get("top_issues") else ""
                lines.append(
                    f"  * `{p['name']}` ({p.get('category', '')}): health {p.get('health_score', '?')}/100 [{p.get('health_status', '?')}], "
                    f"branch `{p.get('git_branch') or 'none'}` (dirty={p.get('git_dirty', 0)}), "
                    f"features={p.get('feature_count', 0)}{issue_txt}"
                )
        non_passing = gs.get("non_passing_checks") or []
        unverified_cnt = int(gs.get("unverified") or 0)
        guard_extra = ""
        if unverified_cnt:
            guard_extra += f", {unverified_cnt} unverified"
        if non_passing:
            brief_np = "; ".join(
                f"{item.get('name')} [{item.get('status')}]: {item.get('note') or item.get('value') or ''}"[:70]
                for item in non_passing[:3]
            )
            guard_extra += f" — {brief_np}"
        lines.append(
            f"- Storage Guard: {gs.get('leaks_count', 0)} leaks ({gs.get('passed', 0)}/{gs.get('total', 0)} verified{guard_extra}) | "
            f"Internal SSD {int_v.get('avail_gb', '?')} GiB free / {int_v.get('total_gb', '?')} GiB | "
            f"WD_BLACK {wd_v.get('avail_gb', '?')} GiB free / {wd_v.get('total_gb', '?')} GiB"
        )
        if cpi.get("ok"):
            admitted_val = cpi.get("admitted_concurrency")
            admitted_bg = cpi.get("admitted_background_concurrency")
            active_bg = int(cpi.get("active_background_slots") or 0)
            active_inter = int(cpi.get("active_interactive_slots") or 0)
            pending_bg = int(cpi.get("pending_background_runs") or 0)
            gov_reasons = list(cpi.get("governor_reasons") or [])
            is_unlimited = bool(cpi.get("unlimited_concurrency")) or admitted_val is None or (
                isinstance(admitted_val, int) and admitted_val < 0
            )
            min_ram_mb = int(cpi.get("min_available_ram_mb") or 4096)
            if admitted_bg is not None:
                inter_desc = "interactive uncapped" if is_unlimited else f"interactive {admitted_val}"
                slot_desc = f"bg {active_bg}/{admitted_bg}, {inter_desc}"
                if active_inter > 0:
                    slot_desc += f" ({active_inter} active)"
                if pending_bg > 0:
                    slot_desc += f", {pending_bg} queued"
            else:
                slot_desc = (
                    f"unlimited when RAM > {min_ram_mb} MB"
                    if is_unlimited
                    else f"slots {admitted_val}"
                )
            reason_suffix = f"; {'; '.join(gov_reasons[:2])}" if gov_reasons else ""
            lines.append(
                f"- Control Plane: Governor {cpi.get('ram_pressure_level', 'normal')} "
                f"({slot_desc}, RAM {cpi.get('ram_available_mb', '?')} MB free{reason_suffix}) | "
                f"Sandbox {'Verified' if cpi.get('sandbox_verified') else 'Unverified'} | "
                f"Runs {cpi.get('all_runs_count', 0)} ({cpi.get('active_runs', 0)} active, {cpi.get('all_runs_tokens', 0)} tok) | "
                f"Open findings: {cpi.get('open_findings_count', 0)}"
            )
            fnds = cpi.get("open_findings") or []
            if fnds:
                lines.append("- Open Findings:")
                for f in fnds[:6]:
                    feat = f" ({f['feature_id']})" if f.get("feature_id") else ""
                    lines.append(
                        f"  * [{f.get('severity', 'info')}] `{f.get('project_slug', '?')}` · {f.get('category', '?')}{feat} ×{f.get('occurrence_count', 1)}"
                    )
        return "\n".join(lines)[:2200]

    # Sub-project live status snapshot
    all_brief = ps.get("all_projects_brief") or []
    match = next((p for p in all_brief if p.get("name") == project_slug), None)
    if not match:
        return ""
    lines = [
        f"- Project `{project_slug}` (status={match.get('status')}, category={match.get('category')}): "
        f"health {match.get('health_score', '?')}/100 [{match.get('health_status', '?')}], "
        f"branch `{match.get('git_branch') or 'none'}` (dirty={match.get('git_dirty', 0)}), "
        f"features={match.get('feature_count', 0)} (covered={match.get('feature_covered', 0)}), "
        f"doc_stale={bool(match.get('doc_stale'))}",
    ]
    if match.get("top_issues"):
        lines.append(f"- Active Issues: {'; '.join(match['top_issues'][:3])}")
    if cpi.get("ok"):
        pfnds = [f for f in (cpi.get("open_findings") or []) if f.get("project_slug") == project_slug]
        if pfnds:
            lines.append(
                "- Open Control Plane Findings: "
                + "; ".join(f"[{f.get('severity')}] {f.get('category')} (×{f.get('occurrence_count', 1)})" for f in pfnds[:4])
            )
    return "\n".join(lines)[:900]


def _read_repo_head_sha() -> str:
    try:
        sh = subprocess.run(
            ["/usr/bin/git", "rev-parse", "HEAD"],
            cwd=str(SF_ROOT),
            capture_output=True,
            text=True,
            timeout=3,
        )
        if sh.returncode == 0:
            return sh.stdout.strip()
    except Exception:
        pass
    return ""


# Captured ONCE at server process startup so `/api/health` and `/api/healthz` prove the
# running Python process actually booted on the committed build (never reads HEAD lazily).
_BOOT_BUILD_SHA: str = _read_repo_head_sha()
_HEALTHZ_TOKEN: str = secrets.token_hex(32)
_HEALTHZ_TOKEN_PATH: Path = Path(
    os.environ.get("SF_HEALTHZ_TOKEN_FILE")
    or "/Volumes/WD_BLACK/System/SoftwareFactory/.healthz.token"
)


def _write_healthz_token_file(token_path: Path | None = None) -> Path:
    """Atomically write per-boot 0600 healthz capability token for local reload verifier (fail-loud)."""
    target = Path(token_path) if token_path is not None else _HEALTHZ_TOKEN_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".healthz.token.{os.getpid()}.{secrets.token_hex(4)}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.write(fd, f"{os.getpid()}:{_HEALTHZ_TOKEN}\n".encode("utf-8"))
        os.fsync(fd)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        tmp.unlink(missing_ok=True)
        raise
    else:
        os.close(fd)
    os.replace(tmp, target)
    return target


def _cleanup_healthz_token_file(token_path: Path | None = None) -> None:
    """Remove healthz token file on clean shutdown if owned by current PID."""
    target = Path(token_path) if token_path is not None else _HEALTHZ_TOKEN_PATH
    try:
        if target.is_file() and target.read_text(encoding="utf-8").startswith(f"{os.getpid()}:"):
            target.unlink(missing_ok=True)
    except OSError:
        pass


def api_healthz() -> tuple[dict[str, Any], int]:
    """Fail-closed loopback+token readiness & build/schema/DB identity payload (HTTP 200 or 503)."""
    try:
        from control_plane.run_shim import get_host_boot_id

        boot_id = str(get_host_boot_id() or "").strip()
        if not boot_id:
            return {"ok": False, "error": "host boot_id unavailable"}, 503
        if not _BOOT_BUILD_SHA:
            return {"ok": False, "error": "build_sha unavailable"}, 503
        cp = get_control_plane()
        if cp is None or getattr(cp, "db", None) is None:
            return {"ok": False, "error": "control_plane db unavailable"}, 503
        db_path_str = str(Path(cp.db.db_path).resolve())
        schema_version = int(cp.db.get_schema_version())
        schema_epoch = 0
        with cp.db.connection() as conn:
            has_ep = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kaizen_schema_epoch'"
            ).fetchone()
            if has_ep:
                er = conn.execute("SELECT epoch FROM kaizen_schema_epoch WHERE id = 'global'").fetchone()
                if er:
                    schema_epoch = int(er["epoch"] or 0)
        if schema_version <= 0 or schema_epoch <= 0 or not db_path_str:
            return {
                "ok": False,
                "error": f"control_plane schema not ready (version={schema_version}, epoch={schema_epoch})",
            }, 503
        return {
            "ok": True,
            "pid": os.getpid(),
            "build_sha": _BOOT_BUILD_SHA,
            "schema_version": schema_version,
            "schema_epoch": schema_epoch,
            "boot_id": boot_id,
            "db_path": db_path_str,
        }, 200
    except Exception as exc:
        return {"ok": False, "error": f"healthz_unavailable: {type(exc).__name__}"}, 503


def api_health():
    """Unified factory-wide health report powered by scripts/factory_health.py."""
    storage_summary = api_storage_summary()
    report = factory_health.evaluate_factory_health(
        SF_ROOT,
        storage_summary=storage_summary,
        watcher_running=WATCHER_STATE["running"],
        include_disk=False,
    )
    report["disk_total"] = disk_size(SF_ROOT, async_if_slow=True)
    report["env_files_count"] = report["env_files"]["count"]
    report["env_files"] = report["env_files"]["count"]
    report["project_health"] = [
        {
            "name": p["name"],
            "status": p["status"],
            "category": p["category"],
            "health_score": p["health_score"],
            "health_status": p["health_status"],
            "feature_count": p["feature_map"]["total_features"],
            "feature_covered": p["feature_map"]["covered"],
            "feature_valid": p["feature_map"]["valid"],
            "doc_age_days": p["doc_age_days"],
            "doc_stale": p["doc_stale"],
            "current_state_date": p["current_state_date"],
            "has_git": p["has_git"],
            "git_branch": p["git_branch"],
            "git_dirty": p["git_dirty"],
            "last_commit_date": p["last_commit_date"],
            "has_tests": p["has_tests"],
            "gates_summary": p["gates_summary"],
            "issues": p["issues"],
        }
        for p in report["projects"]
        if p["status"] != "archived"
    ]
    report["chat_job_durability"] = _get_chat_job_durability_status()
    # Runtime build/schema fingerprint captured at boot for zero-ambiguity reload & deploy verification (P06)
    hz, _hz_code = api_healthz()
    report["build_sha"] = hz.get("build_sha", _BOOT_BUILD_SHA)
    report["schema_version"] = hz.get("schema_version", 0)
    report["schema_epoch"] = hz.get("schema_epoch", 0)
    report["pid"] = hz.get("pid", os.getpid())
    report["boot_id"] = hz.get("boot_id", "")
    report.pop("projects", None)
    return report


def api_health_scan():
    """On-demand snapshot refresh into dashboard/data/projects-registry.json and health-report.json."""
    try:
        _invalidate_factory_health_cache()
        report = factory_health.write_scan_snapshots(SF_ROOT, mode="all")
        return {
            "ok": True,
            "generated_at": report["generated_at"],
            "passed": report["passed"],
            "total": report["total"],
            "summary": report["summary"],
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


_SECURITY_AUDIT_LOCK = threading.Lock()
_SECURITY_AUDIT_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_SECURITY_AUDIT_TTL = 20.0


def api_security_audit(*, check_remote: bool = False, force_refresh: bool = False) -> dict[str, Any]:
    """Run fixed allowlisted `scripts/audit_security_guard.sh --json` + redacted auth/token status."""
    cache_key = "remote" if check_remote else "local"
    now = time.monotonic()
    if not force_refresh:
        with _SECURITY_AUDIT_LOCK:
            cached = _SECURITY_AUDIT_CACHE.get(cache_key)
            if cached and (now - cached[0]) < _SECURITY_AUDIT_TTL:
                return dict(cached[1])

    script_path = SF_ROOT / "scripts" / "audit_security_guard.sh"
    if not script_path.is_file():
        return {"ok": False, "error": f"Security guard script missing: {script_path}"}

    cmd = ["bash", str(script_path), "--json"]
    if check_remote:
        cmd.append("--check-remote")
    env = dict(os.environ)
    env["SF_ROOT"] = str(SF_ROOT)
    env["SF_DASHBOARD_PORT"] = str(PORT)
    env["SF_PREVIEW_PORT"] = str(PREVIEW_PORT)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=25,
            env=env,
            cwd=str(SF_ROOT),
        )
        raw_out = (proc.stdout or "").strip()
        parsed = json.loads(raw_out) if raw_out else {}
        if not isinstance(parsed, dict) or "summary" not in parsed:
            raise ValueError("Invalid JSON output from audit_security_guard.sh")
        auth_status = auth_store.inspect_auth_status()
        tokens = auth_store.list_bearer_tokens()
        payload: dict[str, Any] = {
            "ok": True,
            "audit_ok": bool(parsed.get("ok", False)),
            "check_remote": bool(check_remote),
            "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "summary": parsed.get("summary") or {"PASS": 0, "FAIL": 0, "WARN": 0, "UNVERIFIED": 0},
            "checks": parsed.get("checks") or [],
            "auth": auth_status,
            "tokens": tokens,
        }
        with _SECURITY_AUDIT_LOCK:
            _SECURITY_AUDIT_CACHE[cache_key] = (time.monotonic(), payload)
        return dict(payload)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Security audit timed out (25s)"}
    except Exception as exc:
        return {"ok": False, "error": f"Security audit failed: {exc}"}


def api_security_backup_drill() -> dict[str, Any]:
    """Run read-only OnlyDict encrypted backup verification drill (zero mutation to prod DB)."""
    script_path = SF_ROOT / "scripts" / "verify-onlydict-backup-restore.sh"
    if not script_path.is_file():
        return {"ok": False, "error": f"Backup drill script missing: {script_path}"}
    env = dict(os.environ)
    env["SF_ROOT"] = str(SF_ROOT)
    try:
        proc = subprocess.run(
            ["bash", str(script_path)],
            capture_output=True,
            text=True,
            timeout=25,
            env=env,
            cwd=str(SF_ROOT),
        )
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        err_lines = [ln.strip() for ln in (proc.stderr or "").splitlines() if ln.strip()]
        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "lines": lines[-20:],
            "error": "; ".join(err_lines[-5:]) if proc.returncode != 0 else "",
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Backup restore drill timed out (25s)"}
    except Exception as exc:
        return {"ok": False, "error": f"Backup restore drill failed: {exc}"}


def api_security_revoke_token(body: dict[str, Any]) -> dict[str, Any]:
    identifier = str((body or {}).get("identifier") or (body or {}).get("id") or "").strip()
    if not identifier:
        return {"ok": False, "error": "Token identifier is required"}
    revoked = auth_store.revoke_bearer_token(identifier)
    if not revoked:
        return {"ok": False, "error": f"Token not found: {identifier}"}
    with _SECURITY_AUDIT_LOCK:
        _SECURITY_AUDIT_CACHE.clear()
    return {"ok": True, "token": revoked}


def api_knowledge():
    try:
        from control_plane.knowledge_engine import KnowledgeBaseIndex

        cp = None
        try:
            cp = get_control_plane()
        except Exception:
            cp = None
        idx = getattr(cp, "knowledge", None) if cp is not None else None
        if idx is None:
            idx = KnowledgeBaseIndex(SF_ROOT, db=getattr(cp, "db", None) if cp is not None else None)
        return idx.scan_dashboard_payload()
    except Exception as exc:
        # Fail-closed: never fall back to unsanitized glob() that could read symlinks or secrets.
        return {
            "ok": False,
            "error": f"Knowledge index unavailable: {str(exc)[:180]}",
            "lessons": [],
            "patterns": [],
            "tech_radar": [],
            "postmortems": [],
            "antigravity_patterns": [],
        }


_CHROME_MANIFEST_LOCK = threading.Lock()


def api_chrome_profiles():
    return chrome_profiles.list_profiles(SF_ROOT, include_size=True)


def _scan_live_chrome_browsers() -> dict:
    empty_summary = {
        "total_clusters": 0,
        "total_procs": 0,
        "total_mem_mb": 0.0,
        "total_mem_human": "0 MB",
        "headed_count": 0,
        "headless_count": 0,
        "orphan_count": 0,
        "orphan_mem_mb": 0.0,
        "orphan_mem_human": "0 MB",
        "registered_running_count": 0,
    }
    try:
        cp = get_control_plane()
        if cp is not None and getattr(cp, "host_cleanup", None) is not None:
            res = cp.host_cleanup.scan_live_browsers()
            if isinstance(res, dict) and isinstance(res.get("live_browsers"), list):
                return res
    except Exception:
        pass
    return {
        "ok": True,
        "scanned_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "live_browsers": [],
        "live_summary": empty_summary,
    }


def api_chrome_overview(*, force: bool = False):
    now = time.monotonic()
    mtime_ns = _manifest_mtime_ns()
    if not force:
        with _CHROME_OVERVIEW_LOCK:
            cached = _CHROME_OVERVIEW_CACHE.get("data")
            if (
                cached is not None
                and _CHROME_OVERVIEW_CACHE.get("manifest_mtime_ns") == mtime_ns
                and (now - _CHROME_OVERVIEW_CACHE.get("ts", 0.0)) < _CHROME_OVERVIEW_TTL
            ):
                return cached
    manifest = chrome_profiles.parse_chrome_profiles_manifest(SF_ROOT)
    profiles = chrome_profiles.list_profiles(SF_ROOT, include_size=True)
    try:
        routes = chrome_profiles.list_project_routes(
            SF_ROOT, include_archived=False, manifest=manifest, profiles=profiles
        )
    except TypeError:
        routes = chrome_profiles.list_project_routes(SF_ROOT, include_archived=False)
    try:
        doctor = chrome_profiles.verify_profiles(SF_ROOT, manifest=manifest, profiles=profiles)
    except TypeError:
        doctor = chrome_profiles.verify_profiles(SF_ROOT)
    live = _scan_live_chrome_browsers()
    out = {
        "ok": True,
        "default_profile": manifest.get("default_profile") or "shared",
        "profiles_root": str(chrome_profiles.profiles_root(SF_ROOT)),
        "lifecycle_policy": manifest.get("lifecycle_policy") or {},
        "profiles": profiles,
        "routes": routes,
        "live_browsers": live.get("live_browsers") or [],
        "live_summary": live.get("live_summary") or {},
        "live_scanned_at": live.get("scanned_at") or "",
        "doctor": {
            "ok": doctor["ok"],
            "errors": doctor["errors"],
            "warnings": doctor["warnings"],
            "stray_project_profiles": doctor["stray_project_profiles"],
        },
    }
    with _CHROME_OVERVIEW_LOCK:
        _CHROME_OVERVIEW_CACHE["data"] = out
        _CHROME_OVERVIEW_CACHE["ts"] = time.monotonic()
        _CHROME_OVERVIEW_CACHE["manifest_mtime_ns"] = mtime_ns
    return out


def api_chrome_create(body: dict):
    name = str(body.get("name") or "").strip()
    if not name:
        return {"ok": False, "error": "Vui lòng nhập tên Chrome profile (ví dụ: my-project)."}
    scope = str(body.get("scope") or "dedicated").strip() or "dedicated"
    description = str(body.get("description") or "").strip()
    start_url = str(body.get("start_url") or "about:blank").strip() or "about:blank"
    route_project = str(body.get("route_project") or "").strip()
    project_rel = str(body.get("project") or "").strip()
    if route_project and not project_rel:
        reg = chrome_profiles.parse_registered_projects(SF_ROOT).get(route_project)
        if reg:
            project_rel = reg.get("path", "")

    raw_port = body.get("debug_port")
    debug_port: int | None = None
    if raw_port not in (None, ""):
        try:
            debug_port = int(raw_port)
        except (TypeError, ValueError):
            return {"ok": False, "error": f"Port không hợp lệ: {raw_port!r}"}

    try:
        with _CHROME_MANIFEST_LOCK:
            created = chrome_profiles.create_profile(
                SF_ROOT,
                name,
                project=project_rel,
                description=description,
                debug_port=debug_port,
                start_url=start_url,
                scope=scope,
                route_project=route_project,
            )
    except (ValueError, OSError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}
    _invalidate_chrome_overview_cache()
    return {"ok": True, "created": created, "overview": api_chrome_overview(force=True)}


def api_chrome_open(body: dict):
    profile = str(body.get("profile") or "").strip()
    project = str(body.get("project") or "").strip()
    url = str(body.get("url") or "").strip() or None
    if not profile and project:
        profile = chrome_profiles.resolve_project_chrome(SF_ROOT, project)["profile"]
    if not profile:
        profile = chrome_profiles.default_profile_name(SF_ROOT)
    raw_nw = body.get("new_window", "if_busy")
    if isinstance(raw_nw, str):
        nw_mode: bool | str = raw_nw.strip().lower() if raw_nw.strip().lower() in ("if_busy",) else (raw_nw.strip().lower() in ("1", "true", "yes"))
    else:
        nw_mode = bool(raw_nw)
    try:
        res = chrome_profiles.open_profile(
            SF_ROOT,
            profile,
            url,
            wait_ready=bool(body.get("wait_ready", True)),
            ready_timeout=float(body.get("ready_timeout", 15.0)),
            new_window_if_running=nw_mode,
        )
    except (ValueError, OSError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}
    _invalidate_chrome_overview_cache()
    return {"ok": True, "result": res, "overview": api_chrome_overview(force=True)}


def api_chrome_close(body: dict):
    profile = str(body.get("profile") or "").strip()
    project = str(body.get("project") or "").strip()
    if not profile and project:
        profile = chrome_profiles.resolve_project_chrome(SF_ROOT, project)["profile"]
    if not profile:
        profile = chrome_profiles.default_profile_name(SF_ROOT)
    raw_settle = body.get("settle_seconds")
    settle_seconds: float | None = None
    if raw_settle not in (None, ""):
        try:
            settle_seconds = max(0.0, min(15.0, float(raw_settle)))
        except (TypeError, ValueError):
            return {"ok": False, "error": f"settle_seconds không hợp lệ: {raw_settle!r}"}
    try:
        res = chrome_profiles.close_profile(SF_ROOT, profile, settle_seconds=settle_seconds)
    except (ValueError, OSError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}
    _invalidate_chrome_overview_cache()
    overview = None
    overview_error = None
    try:
        overview = api_chrome_overview(force=True)
    except Exception as exc:
        overview_error = str(exc)
    out = {"ok": bool(res.get("ok")), "result": res, "overview": overview}
    if overview_error:
        out["overview_error"] = overview_error
    return out


def api_chrome_repair(body: dict):
    try:
        profile = str(body.get("profile") or "").strip() if isinstance(body, dict) else ""
        project = str(body.get("project") or "").strip() if isinstance(body, dict) else ""
        if not profile and project:
            profile = chrome_profiles.resolve_project_chrome(SF_ROOT, project)["profile"]
        if not profile:
            profile = chrome_profiles.default_profile_name(SF_ROOT)
        res = chrome_profiles.repair_profile(SF_ROOT, profile)
    except chrome_profiles.ChromeProfileRepairError as exc:
        return {
            "ok": False,
            "status": int(exc.status_code),
            "error_code": exc.error_code,
            "error": str(exc),
        }
    except chrome_profiles.ProfileLockError as exc:
        return {
            "ok": False,
            "status": 409,
            "error_code": "busy",
            "error": str(exc),
        }
    except (ValueError, OSError, RuntimeError) as exc:
        return {"ok": False, "status": 400, "error_code": "repair_failed", "error": str(exc)}
    _invalidate_chrome_overview_cache()
    overview = None
    overview_error = None
    try:
        overview = api_chrome_overview(force=True)
    except Exception as exc:
        overview_error = str(exc)
    out = {"ok": bool(res.get("ok")), "result": res, "overview": overview}
    if overview_error:
        out["overview_error"] = overview_error
    return out


def api_chrome_save_routes(body: dict):
    updates: dict[str, str] = {}
    if isinstance(body.get("routes"), dict):
        for k, v in body["routes"].items():
            updates[str(k)] = str(v)
    elif body.get("project") and body.get("profile"):
        updates[str(body["project"])] = str(body["profile"])
    else:
        return {"ok": False, "error": "Cần truyền `routes: {project: profile}` hoặc `project` + `profile`."}

    try:
        with _CHROME_MANIFEST_LOCK:
            res = chrome_profiles.set_project_routes(SF_ROOT, updates)
    except (ValueError, OSError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}
    _invalidate_chrome_overview_cache()
    return {
        "ok": True,
        "updated": res["updated"],
        "synced_files": res["synced_files"],
        "overview": api_chrome_overview(force=True),
    }


def api_chrome_doctor():
    return chrome_profiles.verify_profiles(SF_ROOT)


def api_chrome_live_processes() -> dict:
    return _scan_live_chrome_browsers()


def api_chrome_stop_process(body: dict) -> dict:
    raw_pid = body.get("pid") if isinstance(body, dict) else None
    try:
        pid = int(raw_pid)
    except (TypeError, ValueError):
        return {"ok": False, "status": 400, "error": "PID không hợp lệ."}
    cp = get_control_plane()
    try:
        cp.ensure_initialized()
    except Exception:
        pass
    res = cp.host_cleanup.stop_browser_process(pid)
    _invalidate_chrome_overview_cache()
    if res.get("ok"):
        res["overview"] = api_chrome_overview(force=True)
    return res


def api_releases():
    releases_dir = SF_ROOT / "releases"
    result = {}
    if not releases_dir.exists():
        return result
    for project_dir in sorted(releases_dir.iterdir()):
        if not project_dir.is_dir():
            continue
        manifest = project_dir / "manifest.json"
        if manifest.exists():
            try:
                result[project_dir.name] = json.loads(manifest.read_text())
            except Exception:
                result[project_dir.name] = {"error": "invalid manifest"}
    return result


def api_standards():
    standards_dir = SF_ROOT / "standards"
    result = []
    if not standards_dir.exists():
        return result
    for f in sorted(standards_dir.glob("*.md")):
        content = f.read_text(errors="ignore")
        title = f.stem.replace("-", " ").title()
        for line in content.splitlines():
            if line.startswith("# "):
                title = line[2:].strip()
                break
        result.append({
            "file": f.name,
            "title": title,
            "path": str(f),
            "preview": content[:300],
        })
    return result


def api_new_project(data: dict):
    """Unified project creation: scaffolds project-os + feature map + registers in factory.yaml."""
    return factory_health.scaffold_project(
        sf_root=SF_ROOT,
        name=data.get("name", ""),
        category=data.get("category", "tools"),
        template=data.get("template", ""),
        status=data.get("status", "paused"),
        description=data.get("description", ""),
        register=True,
    )


def _is_row_auto_pickable(
    res_obj: dict,
    scout: Any = None,
    blocked: dict[str, str] | None = None,
    no_pattern: set[str] | None = None,
    unavailable: set[str] | None = None,
) -> bool:
    if scout is not None and hasattr(scout, "is_auto_pickable"):
        return bool(
            scout.is_auto_pickable(
                res_obj,
                blocked=blocked,
                no_pattern=no_pattern,
                unavailable=unavailable,
            )
        )
    return (
        res_obj.get("leverage_tier") != "baseline"
        and str(res_obj.get("verdict") or "").lower() in ("essential", "effective")
        and not res_obj.get("archived")
        and (res_obj.get("blueprint") or {}).get("safety_ok", True)
        and not ((res_obj.get("auto_metrics") or {}).get("data") or {}).get("archived")
    )


def api_resources(params: dict = None, cp: Any = None):
    data = load_registry_data()
    raw_resources = data.get("resources", [])

    # Build trial index once so every row and every summary share one exact provenance pass.
    trial_by_id = index_trials_by_resource(data.get("trials"))

    rt = cp if cp is not None else _CONTROL_PLANE
    scout = getattr(rt, "scout", None) if rt is not None else None
    blocked_map: dict[str, str] | None = None
    no_pattern_set: set[str] | None = None
    unavailable_set: set[str] | None = None
    if scout is not None and hasattr(scout, "catalog_with_safety"):
        raw_resources = scout.catalog_with_safety(raw_resources)
        if hasattr(scout, "auto_pick_context"):
            try:
                blocked_map, no_pattern_set, unavailable_set = scout.auto_pick_context()
            except Exception:
                blocked_map = no_pattern_set = unavailable_set = None

    auto_stats: dict[str, Any] = {"total_count": 0, "unique_resources": 0, "by_resource": {}, "recent": []}
    try:
        if scout is not None and hasattr(scout, "get_auto_selection_stats"):
            auto_stats = scout.get_auto_selection_stats(recent_limit=30)
    except Exception:
        pass
    by_res_auto = auto_stats.get("by_resource") or {}

    def _enrich_row(res_obj: dict) -> dict:
        rid = str(res_obj.get("id") or "")
        info = by_res_auto.get(rid)
        out = {
            **res_obj,
            "evidence": _resource_evidence(res_obj, trial_by_id),
            "auto_pickable": _is_row_auto_pickable(
                res_obj,
                scout=scout,
                blocked=blocked_map,
                no_pattern=no_pattern_set,
                unavailable=unavailable_set,
            ),
        }
        if info:
            out["auto_selection"] = info
        return out

    all_resources = [_enrich_row(r) for r in raw_resources if isinstance(r, dict)]

    significant_only = True
    include_baseline = False
    sort_by = "score"
    search = ""
    rtype = verdict = tag = scored = usage_filter = role_filter = benchmark_filter = ""

    if params:
        single_id = params.get("id", [""])[0].strip()
        if single_id:
            found = next((r for r in all_resources if r.get("id") == single_id), None)
            return {
                "ok": found is not None,
                "resource": found,
                "resources": [found] if found else [],
            }
        rtype = params.get("type", [""])[0].strip()
        verdict = params.get("verdict", [""])[0].strip()
        tag = params.get("tag", [""])[0].strip()
        scored = params.get("scored", [""])[0].strip()
        usage_filter = params.get("usage", [""])[0].strip().lower()
        role_filter = params.get("role", [""])[0].strip().lower()
        benchmark_filter = params.get("benchmark", [""])[0].strip().lower()
        sig = params.get("significant", ["significant"])[0]
        inc_b = str(params.get("include_baseline", ["0"])[0]).strip().lower()
        search = params.get("q", [""])[0].lower().strip()
        sort_by = params.get("sort", ["score"])[0]
        significant_only = sig != "all"
        include_baseline = inc_b in ("1", "true", "yes", "all")

    # Base pool matching significant + baseline visibility toggle (commodity stack hidden by default!)
    base_pool = [r for r in all_resources if _is_significant(r)] if significant_only else list(all_resources)
    if not include_baseline:
        base_pool = [r for r in base_pool if r.get("leverage_tier") != "baseline"]

    if search:
        base_pool = [
            r for r in base_pool
            if search in r.get("name", "").lower()
            or search in r.get("id", "").lower()
            or search in r.get("description", "").lower()
            or search in r.get("lessons", "").lower()
            or any(search in t.lower() for t in r.get("tags", []))
            or any(search in h.lower() for h in (r.get("recommended_for") or []))
            or any(search in p.lower() for p in (r.get("evidence") or {}).get("observed_projects", []))
            or any(search in p.lower() for p in (r.get("evidence") or {}).get("recorded_projects", []))
        ]

    # Pill counts match the base_pool (respecting Significant toggle + search!)
    view_types = {}
    view_verdicts = {}
    for r in base_pool:
        t = r.get("type", "other")
        view_types[t] = view_types.get(t, 0) + 1
        v = r.get("verdict", "not_tested")
        view_verdicts[v] = view_verdicts.get(v, 0) + 1

    # Apply secondary filters
    resources = list(base_pool)
    if rtype:
        resources = [r for r in resources if r.get("type") == rtype]
    if verdict:
        resources = [r for r in resources if r.get("verdict") == verdict]
    if tag:
        resources = [r for r in resources if tag in r.get("tags", [])]
    if role_filter == "runnable":
        resources = [r for r in resources if resource_role_for_type(r.get("type")) == "runnable_asset"]
    elif role_filter == "reference":
        resources = [r for r in resources if resource_role_for_type(r.get("type")) == "reference_knowledge"]
    elif role_filter == "blueprint":
        resources = [r for r in resources if resource_role_for_type(r.get("type")) == "architecture_blueprint"]
    if usage_filter in ("observed", "recorded_evidence", "inferred_fit", "catalog_only"):
        resources = [r for r in resources if (r.get("evidence") or {}).get("usage_status") == usage_filter]
    elif usage_filter == "recorded":
        resources = [r for r in resources if (r.get("evidence") or {}).get("usage_status") == "recorded_evidence"]
    elif usage_filter == "unobserved":
        resources = [r for r in resources if (r.get("evidence") or {}).get("usage_status") != "observed"]
    elif usage_filter == "no_usage":
        resources = [
            r for r in resources
            if (r.get("evidence") or {}).get("usage_status") in ("inferred_fit", "catalog_only")
        ]
    if benchmark_filter == "verified":
        resources = [
            r for r in resources
            if ((r.get("evidence") or {}).get("benchmark") or {}).get("status") in ("winner", "compared")
        ]
    elif benchmark_filter in ("winner", "compared", "recorded_unverified", "not_run"):
        resources = [
            r for r in resources
            if ((r.get("evidence") or {}).get("benchmark") or {}).get("status") == benchmark_filter
        ]
    elif benchmark_filter == "unverified":
        resources = [
            r for r in resources
            if ((r.get("evidence") or {}).get("benchmark") or {}).get("status") == "recorded_unverified"
        ]
    if scored == "auto":
        resources = [r for r in resources if r.get("auto_metrics", {}).get("auto_score") is not None]
    elif scored == "experience":
        resources = [r for r in resources if (r.get("evidence") or {}).get("has_experience")]
    elif scored == "both":
        resources = [
            r for r in resources
            if r.get("auto_metrics", {}).get("auto_score") is not None
            and (r.get("evidence") or {}).get("has_experience")
        ]

    # Single-source provenance summaries across all / pool / view (guaranteed mutually exclusive partitions)
    prov_all = summarize_resource_provenance(all_resources)
    prov_pool = summarize_resource_provenance(base_pool)
    prov_view = summarize_resource_provenance(resources)

    has_auto = sum(1 for r in all_resources if r.get("auto_metrics", {}).get("auto_score") is not None)
    has_auto_exp = sum(1 for r in all_resources if r.get("auto_experience", {}).get("experience_score") is not None)
    has_manual_exp = sum(1 for r in all_resources if r.get("experience", {}).get("experience_score") is not None)
    significant_count = sum(1 for r in all_resources if _is_significant(r))
    baseline_count = sum(1 for r in all_resources if r.get("leverage_tier") == "baseline")
    high_leverage_count = len(all_resources) - baseline_count
    blueprint_count = sum(1 for r in all_resources if r.get("type") == "blueprint" or r.get("blueprint"))
    drift_alerts = _collect_resource_drift_alerts(all_resources)

    # Sorting
    if sort_by == "auto_exp":
        resources.sort(key=lambda r: -(r.get("auto_experience", {}).get("experience_score") or 0))
    elif sort_by == "auto":
        resources.sort(key=lambda r: -(r.get("auto_metrics", {}).get("auto_score") or 0))
    elif sort_by == "spread":
        resources.sort(key=lambda r: -(r.get("auto_experience", {}).get("usage_spread") or 0))
    elif sort_by == "imports":
        resources.sort(key=lambda r: -(r.get("auto_experience", {}).get("total_imports") or 0))
    elif sort_by == "stars":
        resources.sort(key=lambda r: -(r.get("auto_metrics", {}).get("data", {}).get("stars") or r.get("stars") or 0))
    elif sort_by == "name":
        resources.sort(key=lambda r: r.get("name", "").lower())
    else:
        # Default: Battle-tested (has experience/combined) first, then display score, spread, stars
        resources.sort(
            key=lambda r: (
                0 if (r.get("combined_score") is not None or (r.get("evidence") or {}).get("has_experience")) else 1,
                -_get_display_score(r),
                -(r.get("auto_experience", {}).get("usage_spread") or 0),
                -(r.get("auto_metrics", {}).get("data", {}).get("stars") or 0),
            )
        )

    # Filter presets to IDs that actually exist in registry
    existing_ids = {r["id"] for r in all_resources}
    presets = [
        {**p, "ids": [i for i in p["ids"] if i in existing_ids]}
        for p in COMPARE_PRESETS
    ]
    presets = [p for p in presets if len(p["ids"]) >= 2]

    return {
        "resources": resources,
        "meta": {
            "total": len(all_resources),
            "high_leverage_count": high_leverage_count,
            "baseline_count": baseline_count,
            "blueprint_count": blueprint_count,
            "blueprint_type_count": prov_pool["role_counts"]["blueprint"],
            "include_baseline": include_baseline,
            "runnable_count": prov_pool["role_counts"]["runnable"],
            "reference_count": prov_pool["role_counts"]["reference"],
            "significant_count": significant_count,
            "filtered": len(resources),
            "types": view_types,
            "verdicts": view_verdicts,
            "has_auto_score": has_auto,
            "has_auto_experience": has_auto_exp,
            "has_experience_score": has_manual_exp,
            "observed_usage_count": prov_all["observed"],
            "unobserved_count": prov_all["unobserved"],
            "recorded_evidence_count": prov_all["recorded_evidence"],
            "inferred_fit_count": prov_all["inferred_fit"],
            "catalog_only_count": prov_all["catalog_only"],
            "no_usage_count": prov_all["no_usage_evidence"],
            "scan_target_count": int((data.get("last_scan") or {}).get("projects_scanned") or 0),
            "observed_usage_in_pool": prov_view["observed"],
            "evidence_in_pool": prov_view["recorded_evidence"],
            "inferred_fit_in_pool": prov_view["inferred_fit"],
            "catalog_only_in_pool": prov_view["catalog_only"],
            "no_usage_in_pool": prov_view["no_usage_evidence"],
            "benchmarked_count": prov_all["benchmarked"],
            "benchmarked_in_pool": prov_view["benchmarked"],
            "unverified_trials_count": prov_all["unverified_trials"],
            "unverified_trials_in_pool": prov_view["unverified_trials"],
            "provenance": {
                "all": prov_all,
                "pool": prov_pool,
                "view": prov_view,
            },
            "last_enriched": data.get("last_enriched"),
            "last_full_enriched": data.get("last_full_enriched"),
            "last_enrich_stats": data.get("last_enrich_stats") or {},
            "drift_alerts": drift_alerts,
            "auto_selections": {
                "total_count": auto_stats.get("total_count", 0),
                "unique_resources": auto_stats.get("unique_resources", 0),
                "recent": (auto_stats.get("recent") or [])[:15],
            },
            "ai_index_md_path": (
                str(_CONTROL_PLANE.scout.ai_index_md_path)
                if (_CONTROL_PLANE is not None and hasattr(_CONTROL_PLANE, "scout"))
                else "/Volumes/WD_BLACK/System/SoftwareFactory/runtime-docs/AI_TOOLING_INDEX.md"
            ),
            "last_scan": data.get("last_scan"),
            "watcher": dict(WATCHER_STATE),
        },
        "presets": presets,
        "trials": data.get("trials", []),
    }


def _normalize_resource_url(raw_url: str) -> dict:
    """Normalize a GitHub/npm/PyPI/web URL (or owner/repo shorthand) and extract defaults."""
    s = (raw_url or "").strip()
    if not s:
        return {"url": "", "source": "other", "name": "", "author": "", "install_method": ""}

    # Shorthand: owner/repo -> https://github.com/owner/repo
    if re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", s):
        s = f"https://github.com/{s}"
    elif re.match(r"^(?:www\.)?(github\.com|npmjs\.com|pypi\.org)/", s, re.IGNORECASE):
        s = f"https://{s}"
    elif not re.match(r"^https?://", s, re.IGNORECASE):
        s = f"https://{s}"

    s = s.rstrip("/")

    # GitHub URL
    gh = re.search(r"github\.com[:/]([^/\s]+)/([^/\s#?]+)", s, re.IGNORECASE)
    if gh:
        owner, repo = gh.group(1), gh.group(2)
        if repo.endswith(".git"):
            repo = repo[:-4]
        canonical = f"https://github.com/{owner}/{repo}"
        return {
            "url": canonical,
            "source": "github",
            "name": repo,
            "author": owner,
            "install_method": f"git clone {canonical}.git",
        }

    # npm URL
    npm = re.search(r"npmjs\.com/package/((?:@[^/\s#?]+/)?[^/\s#?]+)", s, re.IGNORECASE)
    if npm:
        pkg = unquote(npm.group(1))
        return {
            "url": s,
            "source": "npm",
            "name": pkg,
            "author": "",
            "install_method": f"npm install {pkg}",
        }

    # PyPI URL
    pypi = re.search(r"pypi\.org/project/([^/\s#?]+)", s, re.IGNORECASE)
    if pypi:
        pkg = unquote(pypi.group(1))
        return {
            "url": s,
            "source": "pypi",
            "name": pkg,
            "author": "",
            "install_method": f"pip install {pkg}",
        }

    parsed = urlparse(s)
    path_parts = [p for p in parsed.path.split("/") if p]
    fallback_name = path_parts[-1] if path_parts else (parsed.hostname or "").replace("www.", "")
    return {
        "url": s,
        "source": "other",
        "name": fallback_name,
        "author": "",
        "install_method": "",
    }


def api_resource_add(body: dict):
    raw_url = str(body.get("url") or "").strip()
    if not raw_url:
        return {"ok": False, "error": "URL is required (e.g. https://github.com/owner/repo or owner/repo)"}

    meta = _normalize_resource_url(raw_url)
    url = meta["url"]
    if not url or not urlparse(url).netloc:
        return {"ok": False, "error": "Invalid URL"}

    manual_name = str(body.get("name") or "").strip()
    name = manual_name or meta["name"]
    if not name:
        return {"ok": False, "error": "Could not infer name from URL — please fill Name in Advanced options"}

    raw_type = str(body.get("type") or "auto").strip()
    type_source = "auto" if raw_type in ("", "auto") else "manual"
    rtype = "tool" if type_source == "auto" else raw_type
    auto_enrich = bool(body.get("auto_enrich", True))

    rid = str(body.get("id") or "").strip()
    if not rid:
        rid = re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")[:40]
    if not rid:
        rid = f"res-{int(time.time())}"

    norm_url_key = url.rstrip("/").lower()

    with REGISTRY_LOCK:
        data = load_registry_data()
        existing = data.get("resources", [])
        dup_by_url = next((r for r in existing if (r.get("url") or "").rstrip("/").lower() == norm_url_key), None)
        if dup_by_url:
            return {"ok": False, "error": f"URL already exists as '{dup_by_url.get('name', dup_by_url['id'])}'"}
        if any(r["id"] == rid for r in existing):
            if meta["author"]:
                alt_rid = re.sub(r"[^a-z0-9-]+", "-", f"{meta['author']}-{name}".lower()).strip("-")[:48]
                if alt_rid and not any(r["id"] == alt_rid for r in existing):
                    rid = alt_rid
                else:
                    return {"ok": False, "error": f"Resource '{rid}' already exists"}
            else:
                return {"ok": False, "error": f"Resource '{rid}' already exists"}

        source = meta["source"] if meta["source"] != "other" else str(body.get("source") or "other")
        tags = body.get("tags") if isinstance(body.get("tags"), list) else []
        recommended_for = body.get("recommended_for") if isinstance(body.get("recommended_for"), list) else []
        alternatives = body.get("alternatives") if isinstance(body.get("alternatives"), list) else []
        resource = {
            "id": rid,
            "type": rtype,
            "type_source": type_source,
            "resource_role": resource_role_for_type(rtype),
            "leverage_tier": "high_leverage",
            "leverage_tier_source": "manual",
            "source": source,
            "url": url,
            "name": name,
            "author": str(body.get("author") or "").strip() or meta["author"],
            "description": str(body.get("description") or "").strip(),
            "stars": 0,
            "language": str(body.get("language") or ""),
            "tags": tags,
            "added_date": datetime.now().strftime("%Y-%m-%d"),
            "last_checked": datetime.now().strftime("%Y-%m-%d"),
            "install_method": str(body.get("install_method") or "").strip() or meta["install_method"],
            "usage": [],
            "recommended_for": recommended_for,
            "verdict": "not_tested",
            "verdict_source": "auto",
            "alternatives": alternatives,
            "lessons": "",
            "curated": True,
            "auto_metrics": {"fetched_at": None, "data": {}, "auto_score": None, "score_breakdown": {}},
            "experience": {},
            "auto_experience": {},
            "combined_score": None,
        }
        data["resources"].append(resource)
        data["last_updated"] = datetime.now().strftime("%Y-%m-%d")
        _atomic_write_text(REGISTRY_PATH, json.dumps(data, ensure_ascii=False, indent=2))

    # Immediately enrich if requested!
    if auto_enrich:
        api_enrich(resource_id=rid)
        data = load_registry_data()
        resource = next((r for r in data.get("resources", []) if r["id"] == rid), resource)

    return {"ok": True, "resource": resource}


def api_resource_set_tier(body: dict):
    """Toggle a resource's leverage tier (`high_leverage` vs `baseline`) manually."""
    rid = str(body.get("id") or "").strip()
    tier = str(body.get("leverage_tier") or "").strip().lower()
    if not rid:
        return {"ok": False, "error": "Resource id is required"}
    if tier not in ("high_leverage", "baseline"):
        return {"ok": False, "error": "leverage_tier must be 'high_leverage' or 'baseline'"}

    with REGISTRY_LOCK:
        data = load_registry_data()
        resource = next((r for r in data.get("resources", []) if r["id"] == rid), None)
        if not resource:
            return {"ok": False, "error": f"Resource '{rid}' not found"}
        resource["leverage_tier"] = tier
        resource["leverage_tier_source"] = "manual"
        data["last_updated"] = datetime.now().strftime("%Y-%m-%d")
        _atomic_write_text(REGISTRY_PATH, json.dumps(data, ensure_ascii=False, indent=2))
        _sync_ai_tooling_index_safe()
        return {"ok": True, "resource": resource}


def _find_or_create_playbook_conversation(
    cp: Any,
    *,
    project_id: str,
    title: str,
    playbook_md: str,
    metadata: dict[str, Any],
    match_keys: tuple[str, ...],
) -> tuple[str, bool]:
    """Create a Planning conversation seeded only with a system playbook message (no fake human turn).

    Reuses the most recent active unstarted planning conversation whose lone system message
    matches the same playbook identity and kickoff_prompt, avoiding duplicate orphan threads.
    """
    try:
        recent = cp.chat.list_conversations(project_id=project_id, status="active", limit=15)
    except Exception:
        recent = []
    for item in recent:
        if str(item.get("session_mode") or "") != "planning":
            continue
        if int(item.get("message_count") or 0) != 1:
            continue
        cid = str(item.get("id") or "")
        if not cid:
            continue
        det = cp.chat.get_conversation_detail(cid)
        msgs = (det or {}).get("messages") or []
        if len(msgs) != 1 or msgs[0].get("sender") != "system":
            continue
        existing_md = msgs[0].get("metadata") if isinstance(msgs[0].get("metadata"), dict) else {}
        if (
            msgs[0].get("content") == playbook_md[:6000]
            and all(existing_md.get(k) == metadata.get(k) for k in match_keys)
        ):
            return cid, True

    conv = cp.chat.create_conversation(
        project_id=project_id,
        title=title,
        session_mode="planning",
    )
    conv_id = str(conv["id"])
    cp.chat.append_message(
        conversation_id=conv_id,
        sender="system",
        content=playbook_md[:6000],
        metadata=metadata,
    )
    return conv_id, False


def api_resource_apply(cp: Any, body: dict) -> dict:
    """Open an Apply Gate from any GitHub Resource / Blueprint into a current or future SoftwareFactory project.

    Creates a clean, traceable Adoption Playbook (`.md`) and, for current projects or `factory`,
    optionally opens a real Control Plane Planning Conversation seeded with the distilled README/code
    insights and integration checklist.
    """
    cp.ensure_initialized()
    rid = str(body.get("resource_id") or body.get("id") or "").strip()
    raw_repo = str(body.get("repo_url") or body.get("repo_full_name") or "").strip()
    target_project = str(body.get("target_project") or "__future__").strip()
    apply_mode = str(body.get("apply_mode") or "adopt_pattern").strip().lower()
    custom_goal = str(body.get("custom_goal") or "").strip()[:1200]
    action = str(body.get("action") or "open_agent_chat").strip().lower()

    if apply_mode not in ("adopt_pattern", "integrate_tool", "prototype_feature"):
        return {"ok": False, "error": "apply_mode must be adopt_pattern, integrate_tool, or prototype_feature"}
    if action not in ("open_agent_chat", "save_playbook"):
        return {"ok": False, "error": "action must be open_agent_chat or save_playbook"}
    if not rid and not raw_repo:
        return {"ok": False, "error": "resource_id or repo_url is required"}

    # Validate target_project strictly (prevent path traversal!)
    if target_project not in ("__future__", "factory") and not re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$", target_project):
        return {"ok": False, "error": f"Invalid target_project slug: {target_project}"}

    resources = load_registry_data().get("resources", [])
    key = _repo_key(raw_repo)
    if raw_repo and not key:
        return {"ok": False, "error": "Địa chỉ GitHub không hợp lệ."}
    if rid:
        resource = next((r for r in resources if r.get("id") == rid), None)
    else:
        resource = next((r for r in resources if _repo_key(r.get("url")) == key), None)
    if not resource or (key and key != _repo_key(resource.get("url"))):
        return {"ok": False, "error": "Không tìm thấy tài nguyên khớp trong registry."}
    rid = resource["id"]
    req_sha = str(body.get("sha") or "").strip()
    apply_scope = None
    if target_project not in ("__future__", "factory"):
        from control_plane.resource_policy import resolve_project_scope
        scope_db = getattr(cp, "db", None) or getattr(cp.scout, "db", None)
        if scope_db is not None:
            try:
                apply_scope = resolve_project_scope(scope_db, target_project)
            except PermissionError:
                apply_scope = None
    error = cp.scout.adoption_error(resource, mode=apply_mode, sha=req_sha, scope=apply_scope)
    if error:
        return {"ok": False, "error": error}

    res_name = str((resource or {}).get("name") or raw_repo or rid).strip()
    res_url = str((resource or {}).get("url") or raw_repo).strip()
    if res_url and not res_url.startswith(("http://", "https://")) and "/" in res_url:
        res_url = f"https://github.com/{res_url.strip('/')}"

    deep = (resource or {}).get("deep_summary") if isinstance((resource or {}).get("deep_summary"), dict) else {}
    bp = (resource or {}).get("blueprint") if isinstance((resource or {}).get("blueprint"), dict) else {}
    if not bp and res_url and "github.com/" in res_url.lower():
        try:
            for item in cp.scout.list_blueprints(limit=50):
                if item.get("repo_url", "").rstrip("/").lower() == res_url.rstrip("/").lower():
                    bp = item
                    break
        except Exception:
            bp = {}

    tldr = str(deep.get("tldr") or bp.get("summary") or (resource or {}).get("description") or f"GitHub resource {res_name}").strip()
    caps = list(deep.get("key_capabilities") or [])[:5]
    patterns = list(bp.get("borrowable_patterns") or [])[:5]
    avoid = list(bp.get("avoid_copying") or [])[:4]
    how = deep.get("how_to_apply") if isinstance(deep.get("how_to_apply"), dict) else {}
    quick_cmd = str(how.get("quick_start_cmd") or (resource or {}).get("install_method") or "").strip()
    steps = list(how.get("steps") or [])[:4]
    if apply_mode == "adopt_pattern":
        quick_cmd, steps = "", []
    fp = deep.get("code_footprint") if isinstance(deep.get("code_footprint"), dict) else {}
    kb_bp_path = str(bp.get("kb_doc_path") or "").strip()

    mode_labels = {
        "adopt_pattern": "Học & áp dụng kiến trúc / pattern (clean-room)",
        "integrate_tool": "Tích hợp trực tiếp tool / CLI / skill / MCP",
        "prototype_feature": "Xây nhánh tính năng thử nghiệm dựa trên repo này",
    }
    today = datetime.now().strftime("%Y-%m-%d")
    safe_res_slug = re.sub(r"[^a-z0-9-]+", "-", (rid or res_name).lower().replace("/", "-")).strip("-")[:48] or "resource"

    # Resolve target project directory safely (if current project)
    proj_record = None
    proj_dir: Path | None = None
    if target_project not in ("__future__", "factory"):
        proj_record = cp.db.get_project_by_slug(target_project)
        proj_dir = _resolve_safe_project(target_project)
        if proj_dir is None:
            raw_proj_path = (proj_record.get("canonical_path") or proj_record.get("path")) if proj_record else ""
            if raw_proj_path:
                cand_dir = Path(str(raw_proj_path)).resolve()
                try:
                    cand_dir.relative_to(SF_ROOT.resolve())
                    if cand_dir.is_dir():
                        proj_dir = cand_dir
                except ValueError:
                    proj_dir = None
        if proj_dir is None:
            # Also check projects-registry.json fallback
            for p_item in _load_projects_registry_items():
                if p_item.get("name") == target_project and p_item.get("path"):
                    cand_dir = Path(str(p_item["path"])).resolve()
                    try:
                        cand_dir.relative_to(SF_ROOT.resolve())
                        if cand_dir.is_dir():
                            proj_dir = cand_dir
                            break
                    except ValueError:
                        pass
        if proj_record is None and proj_dir is None:
            return {"ok": False, "error": f"Project '{target_project}' not found"}

    # Build crisp, high-signal Adoption Playbook & Agent Prompt
    playbook_lines = [
        f"# Apply Playbook: {res_name} → {target_project if target_project != '__future__' else 'Future Project / Feature'}",
        "",
        f"- **Nguồn GitHub**: {res_url or '—'}",
        f"- **Chế độ áp dụng (`apply_mode`)**: `{apply_mode}` — {mode_labels[apply_mode]}",
        f"- **Ngày mở cổng**: `{today}`",
        *(["- **Blueprint KB Card**: `" + kb_bp_path + "`"] if kb_bp_path else []),
        *(["- **Lệnh khởi tạo / cài đặt nhanh**: `" + quick_cmd + "`"] if quick_cmd else []),
        "",
        "## Mục tiêu cụ thể",
        custom_goal or f"Áp dụng những cơ chế/năng lực giá trị nhất từ `{res_name}` vào `{target_project}` theo nguyên tắc gọn, an toàn và tuân thủ WD_BLACK.",
        "",
        "## Tóm tắt từ README & Cấu trúc code",
        tldr,
        "",
    ]
    if caps:
        playbook_lines.append("### Năng lực nổi bật")
        playbook_lines.extend([f"- {c}" for c in caps])
        playbook_lines.append("")
    if fp.get("main_dirs") or fp.get("entrypoints"):
        playbook_lines.append("### Bản đồ code trọng yếu")
        if fp.get("main_dirs"):
            playbook_lines.append("- Thư mục chính: " + ", ".join(f"`{d}`" for d in fp["main_dirs"][:6]))
        if fp.get("entrypoints"):
            playbook_lines.append("- Entrypoints: " + ", ".join(f"`{e}`" for e in fp["entrypoints"][:6]))
        playbook_lines.append("")
    if patterns:
        playbook_lines.append("### Pattern kiến trúc nên học / tái sử dụng")
        playbook_lines.extend([f"- {p}" for p in patterns])
        playbook_lines.append("")
    if steps:
        playbook_lines.append("### Lộ trình áp dụng đề xuất")
        playbook_lines.extend([f"{idx}. {st}" for idx, st in enumerate(steps, 1)])
        playbook_lines.append("")
    if avoid:
        playbook_lines.append("### Guardrails (Tránh bloat & bảo mật)")
        playbook_lines.extend([f"- {a}" for a in avoid])
        playbook_lines.append("")
    playbook_lines.extend([
        "### Yêu cầu bắt buộc của SoftwareFactory",
        *(["- Chỉ tham khảo kiến trúc. Không cài đặt hoặc chạy mã từ repo này."] if apply_mode == "adopt_pattern" else []),
        "- Toàn bộ cache, clone tạm, venv, dependencies PHẢI nằm trên `/Volumes/WD_BLACK` (tuyệt đối không ghi rác ra SSD nội bộ).",
        "- Không copy nguyên repo lớn hay install hook chưa audit — chỉ áp dụng phần cốt lõi và kèm test xác minh.",
        "",
    ])
    playbook_md = "\n".join(playbook_lines)

    # Write Playbook file atomically
    if proj_dir is not None:
        pb_file = proj_dir / "project-os" / "applied-resources" / f"{safe_res_slug}.md"
    else:
        prefix = "future" if target_project == "__future__" else "factory"
        pb_file = SF_ROOT / "knowledge-base" / "patterns" / "apply-playbooks" / f"{prefix}-{safe_res_slug}.md"
    pb_file.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(pb_file, playbook_md)
    try:
        pb_rel = pb_file.relative_to(SF_ROOT).as_posix()
    except ValueError:
        pb_rel = str(pb_file)

    apply_prompt = (
        f"Hãy lập kế hoạch chi tiết và triển khai áp dụng tài nguyên GitHub **{res_name}** ({res_url}) "
        f"vào dự án `{target_project}` theo chế độ `{apply_mode}` ({mode_labels[apply_mode]}).\n\n"
        f"- Đọc playbook chi tiết tại `{pb_rel}`"
        + (f" và Blueprint card `{kb_bp_path}`" if kb_bp_path else "")
        + ".\n"
        + (f"- Mục tiêu cụ thể: {custom_goal}\n" if custom_goal else "")
        + "- Đề xuất thiết kế tối giản (không bloat), danh sách file cần sửa/tạo, kiểm tra an toàn & tiêu chí verify trước khi code."
    )

    conv_id = None
    conv_url = None
    reused_conv = False
    if action == "open_agent_chat" and target_project != "__future__":
        db_proj = proj_record or cp.db.get_project_by_slug(target_project) or cp.db.get_project_by_slug("factory")
        if db_proj:
            conv_id, reused_conv = _find_or_create_playbook_conversation(
                cp,
                project_id=db_proj["project_id"],
                title=f"Apply {res_name[:32]} → {target_project}",
                playbook_md=playbook_md,
                metadata={
                    "kind": "resource_apply_playbook",
                    "resource_id": rid or safe_res_slug,
                    "resource_name": res_name,
                    "repo_url": res_url,
                    "target_project": target_project,
                    "apply_mode": apply_mode,
                    "playbook_path": pb_rel,
                    "kickoff_prompt": apply_prompt,
                },
                match_keys=("kind", "resource_id", "target_project", "apply_mode", "playbook_path", "kickoff_prompt"),
            )
            conv_url = f"/agent-chat/{conv_id}"

    # Record applied gate history inside registry.json when resource exists in registry
    if resource is not None:
        with REGISTRY_LOCK:
            data = load_registry_data()
            target_r = next((r for r in data.get("resources", []) if r.get("id") == resource["id"]), None)
            if target_r is not None:
                gates = list(target_r.get("applied_gates") or [])
                if not (reused_conv and conv_id and any(g.get("conversation_id") == conv_id for g in gates)):
                    gates.insert(0, {
                        "date": today,
                        "target_project": target_project,
                        "apply_mode": apply_mode,
                        "playbook_path": pb_rel,
                        "conversation_id": conv_id,
                        "goal": custom_goal[:140],
                    })
                    target_r["applied_gates"] = gates[:10]
                    data["last_updated"] = today
                    _atomic_write_text(REGISTRY_PATH, json.dumps(data, ensure_ascii=False, indent=2))

    return {
        "ok": True,
        "resource_name": res_name,
        "target_project": target_project,
        "apply_mode": apply_mode,
        "playbook_path": pb_rel,
        "conversation_id": conv_id,
        "conversation_url": conv_url,
        "reused_conversation": reused_conv,
        "apply_prompt": apply_prompt,
    }


def _load_projects_registry_items() -> list[dict]:
    pr_path = SF_ROOT / "dashboard" / "data" / "projects-registry.json"
    if not pr_path.is_file():
        return []
    try:
        raw = json.loads(pr_path.read_text(encoding="utf-8"))
        projs = raw.get("projects", raw) if isinstance(raw, dict) else raw
        return projs if isinstance(projs, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def _parse_optional_finite_number(val: Any, field: str) -> float | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        raise ValueError(f"{field} must be a number")
    try:
        num = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a number") from exc
    if not math.isfinite(num):
        raise ValueError(f"{field} must be finite")
    return num


def api_resource_rate(body: dict, cp: Any = None):
    """Update manual evidence-based experience rating (supplements auto-experience)."""
    rid = str(body.get("id") or "").strip()
    if not rid:
        return {"ok": False, "error": "Resource id is required"}

    exp = body.get("experience")
    if exp is not None and not isinstance(exp, dict):
        return {"ok": False, "error": "experience must be an object"}

    parsed_exp: dict[str, Any] | None = None
    if exp:
        try:
            st = _parse_optional_finite_number(exp.get("setup_time_minutes"), "setup_time_minutes")
            loc = _parse_optional_finite_number(exp.get("integration_loc"), "integration_loc")
            bugs = _parse_optional_finite_number(exp.get("bugs_hit"), "bugs_hit")
            dlr = _parse_optional_finite_number(exp.get("docs_lookup_ratio"), "docs_lookup_ratio")
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        wua = exp.get("would_use_again")
        if (any(x is not None and x < 0 for x in (st, loc, bugs, dlr))
                or any(x is not None and not x.is_integer() for x in (loc, bugs))
                or (dlr is not None and dlr > 1) or (wua is not None and not isinstance(wua, bool))):
            return {"ok": False, "error": "Số liệu trải nghiệm không hợp lệ."}
        parsed_exp = {
            "setup_time_minutes": st,
            "integration_loc": loc,
            "bugs_hit": bugs,
            "docs_lookup_ratio": dlr,
            "would_use_again": wua,
            "evidence_notes": str(exp.get("evidence_notes") or ""),
            "evaluated_date": datetime.now().strftime("%Y-%m-%d"),
            "sha": exp.get("sha"),
            "experience_score": None,
        }
        scores = []
        if st is not None:
            scores.append(10 if st <= 5 else 8 if st <= 15 else 6 if st <= 30 else 4 if st <= 60 else 2)
        if loc is not None:
            scores.append(10 if loc <= 10 else 8 if loc <= 50 else 6 if loc <= 100 else 4 if loc <= 300 else 2)
        if bugs is not None:
            scores.append(10 if bugs == 0 else 7 if bugs <= 2 else 4 if bugs <= 5 else 2)
        if dlr is not None:
            scores.append(10 if dlr <= 0.1 else 7 if dlr <= 0.3 else 5 if dlr <= 0.5 else 3)
        if wua is not None:
            scores.append(10 if wua else 2)
        if scores:
            parsed_exp["experience_score"] = round(sum(scores) / len(scores), 1)

    with REGISTRY_LOCK:
        data = load_registry_data()
        resource = next((r for r in data.get("resources", []) if r["id"] == rid), None)
        if not resource:
            return {"ok": False, "error": f"Resource '{rid}' not found"}

        if parsed_exp is not None:
            resource["experience"] = parsed_exp
            resource["combined_score"] = compute_combined_score(resource)

        verdict = str(body.get("verdict") or "").strip()
        if verdict:
            if verdict not in ("essential", "effective", "partial", "ineffective", "replaced", "not_tested"):
                return {"ok": False, "error": "Xếp loại không hợp lệ."}
            if verdict in ("essential", "effective"):
                if not parsed_exp or not parsed_exp["evidence_notes"].strip() or all(
                        parsed_exp[x] is None for x in ("setup_time_minutes", "integration_loc", "bugs_hit", "docs_lookup_ratio")):
                    return {"ok": False, "error": "Cần số đo và ghi chú minh chứng để xếp loại."}
                error = _validate_resource_evidence(cp, resource, parsed_exp)
                if error:
                    return {"ok": False, "error": error}
            resource["verdict"] = verdict
            resource["verdict_source"] = "manual"
            if parsed_exp and parsed_exp.get("sha"):
                resource["verdict_sha"] = parsed_exp["sha"]
        if "lessons" in body:
            resource["lessons"] = str(body["lessons"] or "")
        if "usage" in body and body["usage"] is not None:
            resource.setdefault("usage", []).append(body["usage"])

        data["last_updated"] = datetime.now().strftime("%Y-%m-%d")
        _atomic_write_text(REGISTRY_PATH, json.dumps(data, ensure_ascii=False, indent=2))
        _sync_ai_tooling_index_safe(cp)
        return {"ok": True, "resource": resource}


def _validate_resource_evidence(cp, resource, evidence):
    rt = cp or _CONTROL_PLANE
    if rt is None:
        return "Chưa thể kiểm tra chính sách tài nguyên."
    repo = _repo_key(resource.get("url"))
    if repo:
        with rt.scout.db.connection() as conn:
            row = conn.execute("SELECT sha FROM resource_reviews WHERE repo=? AND decision='screened'", (repo,)).fetchone()
        if not row or not row[0] or evidence.get("sha") not in (None, "", row[0]):
            return "Cần xác minh đúng phiên bản GitHub."
        evidence["sha"] = row[0]
    return rt.scout.adoption_error(resource, mode="evaluation", sha=evidence.get("sha", ""))


def api_resource_trial(body: dict, cp: Any = None):
    """Record a head-to-head trial following the Trial Protocol."""
    raw = body.get("contenders")
    winner_id = str(body.get("winner_id") or "").strip() or None
    task = str(body.get("task") or "").strip()
    notes = str(body.get("notes") or "").strip()
    if not task or not isinstance(raw, list) or not 2 <= len(raw) <= 12 or not all(isinstance(c, dict) for c in raw):
        return {"ok": False, "error": "Cần một tác vụ và 2–12 đối thủ."}
    ids = [str(c.get("id") or "").strip() for c in raw]
    if not all(ids) or len(set(ids)) != len(ids) or (winner_id and (winner_id not in ids or not notes)):
        return {"ok": False, "error": "Kiểm tra danh sách đối thủ, người thắng và ghi chú minh chứng."}
    with REGISTRY_LOCK:
        data = load_registry_data()
        catalog = {r["id"]: r for r in data.get("resources", [])}
        contenders, seen = [], set()
        for cid, entry in zip(ids, raw):
            item = catalog.get(cid)
            if not item:
                return {"ok": False, "error": f"Không tìm thấy {cid}."}
            url = str(item.get("url") or "").lower().rstrip("/")
            key = _repo_key(url) or url or cid
            if key in seen:
                return {"ok": False, "error": "Các đối thủ trùng nguồn."}
            seen.add(key)
            try:
                duration = _parse_optional_finite_number(entry.get("duration_ms"), "duration_ms")
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            if (winner_id and duration is None) or (duration is not None and duration <= 0):
                return {"ok": False, "error": f"Cần thời gian chạy dương cho {cid}."}
            contender = {"id": cid, "duration_ms": duration, "sha": entry.get("sha")}
            if winner_id:
                error = _validate_resource_evidence(cp, item, contender)
                if error:
                    return {"ok": False, "error": error}
            contenders.append(contender)
        trial = {
            "id": f"trial-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}",
            "date": datetime.now().strftime("%Y-%m-%d"),
            "task": task,
            "contenders": contenders,
            "winner_id": winner_id,
            "notes": notes,
        }
        data.setdefault("trials", []).append(trial)

        if trial["winner_id"]:
            winner_name = next(
                (r["name"] for r in data["resources"] if r["id"] == trial["winner_id"]),
                trial["winner_id"],
            )
            for r in data["resources"]:
                if r["id"] == trial["winner_id"]:
                    r["verdict"] = "essential"
                    r["verdict_source"] = "trial"
                    winner = next(item for item in contenders if item["id"] == winner_id)
                    if winner.get("sha"):
                        r["verdict_sha"] = winner["sha"]
            for c in trial["contenders"]:
                cid = c.get("id")
                if cid and cid != trial["winner_id"]:
                    for r in data["resources"]:
                        if r["id"] == cid:
                            r["verdict"] = "replaced"
                            r["verdict_source"] = "trial"
                            r["replaced_by"] = trial["winner_id"]
                            if not r.get("lessons"):
                                r["lessons"] = f"Replaced by {winner_name} after trial: {trial['task']}"

        data["last_updated"] = datetime.now().strftime("%Y-%m-%d")
        _atomic_write_text(REGISTRY_PATH, json.dumps(data, ensure_ascii=False, indent=2))
        if winner_id:
            _sync_ai_tooling_index_safe(cp)
        return {"ok": True, "trial": trial}


def api_resource_compare(params: dict, cp: Any = None):
    data = load_registry_data()
    ids = [i.strip() for i in params.get("ids", [""])[0].split(",") if i.strip()]
    id_order = {i: idx for idx, i in enumerate(ids)}
    raw_matches = [r for r in data.get("resources", []) if r["id"] in id_order]
    raw_by_id = {r["id"]: r for r in raw_matches}
    rt = cp or _CONTROL_PLANE
    scout = getattr(rt, "scout", None) if rt is not None else None
    resources = scout.catalog_with_safety(raw_matches) if scout else []
    trial_by_id = index_trials_by_resource(data.get("trials"))
    has_scout_db = bool(scout is not None and getattr(scout, "db", None) is not None)
    enriched = []
    for r in resources:
        raw_item = raw_by_id.get(r["id"], r)
        if has_scout_db:
            block_err = _validate_resource_evidence(rt, raw_item, {})
        elif scout and hasattr(scout, "adoption_error"):
            block_err = scout.adoption_error(r, mode="evaluation")
        else:
            block_err = ""
        enriched.append({
            **r,
            "evidence": _resource_evidence(r, trial_by_id),
            "trial_eligible": not bool(block_err),
            "trial_block_reason": block_err,
        })
    resources = enriched
    resources.sort(key=lambda r: id_order[r["id"]])
    trials = [
        {**t, "verified": is_verified_trial(t)}
        for t in data.get("trials", [])
        if isinstance(t, dict)
        and any(isinstance(c, dict) and c.get("id") in id_order for c in t.get("contenders", []))
    ]
    return {"resources": resources, "trials": trials}


def api_rescan(mode: str = "full"):
    """Trigger scan-resources.py safely."""
    scan_script = SF_ROOT / "scripts" / "scan-resources.py"
    if not scan_script.exists():
        return {"ok": False, "error": "scan-resources.py not found"}
    if not _REGISTRY_SCAN_LOCK.acquire(timeout=5):
        return {"ok": False, "error": "Another scan or enrich is already running"}
    WATCHER_STATE["scanning_now"] = True
    try:
        cmd = ["python3", str(scan_script)]
        if mode == "quick":
            cmd.append("--quick")
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=180, cwd=str(SF_ROOT))
        if result.returncode == 0:
            _sync_ai_tooling_index_safe()
        scan_info = load_registry_data().get("last_scan", {})
        return {
            "ok": result.returncode == 0,
            "mode": mode,
            "scan_info": scan_info,
            "output": result.stdout[-600:] if result.stdout else "",
            "errors": result.stderr[-300:] if result.stderr else "",
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Scan timed out (180s)"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        WATCHER_STATE["scanning_now"] = False
        _REGISTRY_SCAN_LOCK.release()


_ALERT_SEV_RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1}


def _collect_resource_drift_alerts(resources: list[dict]) -> list[dict]:
    """Extract actionable, version-verified GitHub maintenance, CVE/GHSA, license-change & version-drift alerts."""
    alerts: list[dict] = []
    for r in resources:
        am = (r.get("auto_metrics") or {}).get("data") or {}
        ae = r.get("auto_experience") or {}
        rid = str(r.get("id") or "")
        rname = str(r.get("name") or rid)
        tier = str(r.get("leverage_tier") or "high_leverage")
        proj_versions = ae.get("project_versions") if isinstance(ae.get("project_versions"), dict) else {}
        used_projs = list(ae.get("projects_list") or list(proj_versions.keys()))
        latest_ver = str(
            am.get("npm_latest_version")
            or am.get("pypi_latest_version")
            or am.get("latest_release_tag")
            or ""
        ).strip()

        if am.get("archived"):
            aff = [{"project": p, "version": str(proj_versions.get(p) or "")} for p in used_projs]
            alerts.append({
                "id": rid,
                "name": rname,
                "kind": "archived",
                "severity": "high",
                "leverage_tier": tier,
                "latest_version": latest_ver,
                "affected_projects": aff,
                "advisories": [],
                "message": "Repository đã bị archived trên GitHub",
            })

        # Version-verified Security Advisories (only alert when locally installed project versions are affected)
        if "applicable_advisories" in am:
            app_advs = [
                a for a in (am.get("applicable_advisories") or [])
                if isinstance(a, dict) and str(a.get("severity") or "").lower() in ("critical", "high")
            ]
            if app_advs:
                top_sev = max(
                    (str(a.get("severity") or "high").lower() for a in app_advs),
                    key=lambda s: _ALERT_SEV_RANK.get(s, 0),
                )
                aff_map: dict[str, dict] = {}
                for adv in app_advs:
                    for ap in adv.get("affected_projects") or []:
                        if isinstance(ap, dict) and ap.get("project"):
                            pname = str(ap["project"])
                            if pname not in aff_map:
                                aff_map[pname] = {
                                    "project": pname,
                                    "version": str(ap.get("version") or proj_versions.get(pname) or ""),
                                    "patched": str(ap.get("patched") or adv.get("first_patched_version") or ""),
                                }
                aff_list = sorted(aff_map.values(), key=lambda x: x["project"].lower())
                proj_hint = f" ({', '.join(p['project'] for p in aff_list[:3])}{'…' if len(aff_list) > 3 else ''})" if aff_list else ""
                alerts.append({
                    "id": rid,
                    "name": rname,
                    "kind": "security_advisory",
                    "severity": top_sev,
                    "leverage_tier": tier,
                    "latest_version": latest_ver,
                    "affected_projects": aff_list,
                    "advisories": app_advs[:5],
                    "message": f"Có {len(app_advs)} CVE/GHSA ảnh hưởng {len(aff_list)} project{proj_hint} ({top_sev.upper()})",
                })
        else:
            # Legacy fallback before full re-enrich: only surface if resource is actually used in local projects
            sev = str(am.get("highest_cve_severity") or "").lower()
            if sev in ("critical", "high") and used_projs:
                aff = [{"project": p, "version": str(proj_versions.get(p) or "")} for p in used_projs]
                alerts.append({
                    "id": rid,
                    "name": rname,
                    "kind": "security_advisory",
                    "severity": sev,
                    "leverage_tier": tier,
                    "latest_version": latest_ver,
                    "affected_projects": aff,
                    "advisories": [],
                    "message": f"Có {am.get('security_advisories_count', 1)} GitHub Security Advisory ({sev.upper()}) — chạy Check Drift để đối chiếu version",
                })

        if am.get("license_changed"):
            aff = [{"project": p, "version": str(proj_versions.get(p) or "")} for p in used_projs]
            alerts.append({
                "id": rid,
                "name": rname,
                "kind": "license_changed",
                "severity": "high",
                "leverage_tier": tier,
                "latest_version": latest_ver,
                "affected_projects": aff,
                "advisories": [],
                "message": f"Đổi license: {am.get('previous_license')} → {am.get('license')}",
            })

        if am.get("version_drift") == "major_behind":
            pdrifts = list(am.get("project_drifts") or [])
            if not pdrifts and proj_versions and latest_ver:
                pdrifts = compute_project_drifts(proj_versions, latest_ver)
            major_projs = [p for p in pdrifts if p.get("drift") == "major_behind"] or pdrifts
            if major_projs:
                names = ", ".join(p["project"] for p in major_projs[:3])
                more = f" +{len(major_projs) - 3}" if len(major_projs) > 3 else ""
                msg = f"{len(major_projs)} project chậm major so với {latest_ver or '?'} ({names}{more})"
            else:
                msg = f"Đang chậm major version so với bản mới nhất ({latest_ver or '?'})"
            alerts.append({
                "id": rid,
                "name": rname,
                "kind": "version_drift",
                "severity": "medium",
                "leverage_tier": tier,
                "latest_version": latest_ver,
                "affected_projects": major_projs,
                "advisories": [],
                "message": msg,
            })

    alerts.sort(
        key=lambda a: (
            -_ALERT_SEV_RANK.get(str(a.get("severity") or "low"), 0),
            -len(a.get("affected_projects") or []),
            str(a.get("name") or "").lower(),
        )
    )
    return alerts


def sync_resource_drift_findings(
    cp: Any,
    *,
    trigger_source: str = "schedule",
    registry_data: dict | None = None,
) -> dict:
    """Sync verified Resource Drift & CVE alerts into Control Plane Findings and auto-resolve cleared ones."""
    cp.ensure_initialized()
    reg = registry_data if isinstance(registry_data, dict) else load_registry_data()
    alerts = _collect_resource_drift_alerts(reg.get("resources", []))
    kind_to_cat = {
        "security_advisory": "resource_security_advisory",
        "version_drift": "resource_version_drift",
        "archived": "resource_archived",
        "license_changed": "resource_license_changed",
    }

    active_keys: set[tuple[str, str]] = set()
    created = 0
    deduplicated = 0
    factory_proj = cp.db.get_project_by_slug("factory")

    for alert in alerts:
        kind = str(alert.get("kind") or "")
        category = kind_to_cat.get(kind)
        if not category:
            continue
        rid = str(alert.get("id") or "")
        rname = str(alert.get("name") or rid)
        severity = str(alert.get("severity") or "medium").lower()
        if severity not in ("critical", "high", "medium", "low"):
            severity = "medium"

        targets: list[tuple[dict, dict]] = []
        seen_slugs: set[str] = set()
        for ap in alert.get("affected_projects") or []:
            slug = str(ap.get("project") or "").strip()
            if not slug or slug in seen_slugs:
                continue
            proj = cp.db.get_project_by_slug(slug)
            if proj and str(proj.get("status") or "").strip() == "active":
                seen_slugs.add(slug)
                targets.append((proj, ap))

        if not targets and kind in ("archived", "license_changed") and factory_proj:
            targets.append((factory_proj, {"project": "factory", "version": ""}))

        for proj, ap in targets:
            slug = str(proj["slug"])
            fp = hashlib.sha256(f"res_drift|{category}|{rid}|{slug}".encode("utf-8")).hexdigest()[:24]
            active_keys.add((proj["project_id"], fp))
            all_advisories = [a for a in (alert.get("advisories") or []) if isinstance(a, dict)]
            advisories_payload = [
                {
                    "ghsa_id": a.get("ghsa_id"),
                    "cve_id": a.get("cve_id"),
                    "severity": a.get("severity"),
                    "vulnerable_version_range": a.get("vulnerable_version_range"),
                    "first_patched_version": a.get("first_patched_version"),
                    "html_url": a.get("html_url"),
                }
                for a in all_advisories[:5]
            ]
            all_advisory_ids = sorted(
                {
                    str(a.get("ghsa_id") or a.get("cve_id") or "").strip()
                    for a in all_advisories
                    if str(a.get("ghsa_id") or a.get("cve_id") or "").strip()
                }
            )
            sig_canonical = json.dumps(
                {
                    "v": 1,
                    "category": category,
                    "resource_id": rid,
                    "project": slug,
                    "current_version": str(ap.get("version") or ""),
                    "latest_version": str(alert.get("latest_version") or ""),
                    "patched_version": str(ap.get("patched") or ""),
                    "advisory_ids": all_advisory_ids,
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            content_sig = f"v1:{hashlib.sha256(sig_canonical.encode('utf-8')).hexdigest()}"
            evidence = {
                "source": "resource_drift_tracker",
                "resource_id": rid,
                "resource_name": rname,
                "kind": kind,
                "project": slug,
                "current_version": str(ap.get("version") or ""),
                "latest_version": str(alert.get("latest_version") or ""),
                "patched_version": str(ap.get("patched") or ""),
                "message": str(alert.get("message") or ""),
                "unique_advisory_count": len(all_advisory_ids) if all_advisory_ids else len(all_advisories),
                "advisories": advisories_payload,
                "content_signature": content_sig,
            }
            res = cp.gov.upsert_finding(
                project_id=proj["project_id"],
                feature_id=None,
                trigger_source=trigger_source if trigger_source in ("event", "schedule", "manual") else "schedule",
                category=category,
                severity=severity,
                evidence=evidence,
                fingerprint=fp,
            )
            if res.get("created"):
                created += 1
            else:
                deduplicated += 1

    # Auto-resolve previously open resource drift findings that are no longer active
    # (and suppress any lingering inactive-project findings while preserving historical records)
    cp.gov.suppress_inactive_project_findings()
    resolved = 0
    for fnd in cp.gov.list_findings(status="open", limit=500):
        if fnd.get("category") not in RESOURCE_DRIFT_FINDING_CATEGORIES:
            continue
        key = (str(fnd.get("project_id") or ""), str(fnd.get("fingerprint") or ""))
        if key not in active_keys:
            if fnd["category"] == finding_bridge.ADVISORY:
                proj = cp.db.get_project_by_slug(str(fnd.get("project_slug") or ""))
                if not proj:
                    with cp.db.connection() as conn:
                        proj = conn.execute("SELECT canonical_path FROM projects_ref WHERE project_id=?",
                                            (fnd["project_id"],)).fetchone()
                if not proj:
                    continue
                _, scopes = finding_bridge.inspect_finding(dict(fnd, canonical_path=proj["canonical_path"]))
                if not all(state == "pending_recheck" for _, state in scopes):
                    continue
            cp.gov.resolve_finding(str(fnd["id"]), status="resolved")
            resolved += 1

    WATCHER_STATE["last_drift_sync"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    WATCHER_STATE["drift_alerts_count"] = len(alerts)
    WATCHER_STATE["synced_findings_open"] = len(active_keys)
    return {
        "ok": True,
        "alerts_count": len(alerts),
        "created": created,
        "deduplicated": deduplicated,
        "resolved": resolved,
        "open_synced": len(active_keys),
    }


def api_resources_drift_check(cp: Any, *, rescan: bool = True, enrich: bool = True) -> dict:
    """Run immediate end-to-end drift check: project rescan + ETag GitHub/npm/PyPI enrich + Control Plane findings sync."""
    cp.ensure_initialized()
    scan_res = api_rescan(mode="full") if rescan else {"ok": True, "skipped": True}
    if rescan and not scan_res.get("ok"):
        return {"ok": False, "error": scan_res.get("error") or "Resource rescan failed", "scan": scan_res}
    enrich_res = api_enrich(enrich_all=True) if enrich else {"ok": True, "skipped": True}
    if enrich and not enrich_res.get("ok"):
        return {"ok": False, "error": enrich_res.get("error") or "Resource enrich failed", "scan": scan_res, "enrich": enrich_res}
    if enrich and enrich_res.get("ok"):
        WATCHER_STATE["last_auto_enrich"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    reg = load_registry_data()
    sync_res = sync_resource_drift_findings(cp, trigger_source="manual", registry_data=reg)
    alerts = _collect_resource_drift_alerts(reg.get("resources", []))
    return {
        "ok": True,
        "drift_alerts": alerts,
        "sync": sync_res,
        "last_scan": reg.get("last_scan") or {},
        "last_enriched": reg.get("last_enriched"),
        "last_full_enriched": reg.get("last_full_enriched"),
        "last_enrich_stats": reg.get("last_enrich_stats") or {},
    }


def api_resources_drift_remediate(cp: Any, body: dict) -> dict:
    """Create a targeted Upgrade / CVE Patch Playbook & optional Planning Chat for a drifted resource + project."""
    cp.ensure_initialized()
    rid = str(body.get("resource_id") or "").strip()
    target_project = str(body.get("target_project") or "").strip()
    req_kind = str(body.get("kind") or "").strip()
    action = str(body.get("action") or "open_agent_chat").strip()
    custom_goal = str(body.get("custom_goal") or "").strip()

    if not rid:
        return {"ok": False, "error": "resource_id is required"}
    if not target_project:
        return {"ok": False, "error": "target_project is required"}
    if action not in ("open_agent_chat", "save_playbook"):
        return {"ok": False, "error": "action must be open_agent_chat or save_playbook"}
    if target_project != "factory" and not re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$", target_project):
        return {"ok": False, "error": f"Invalid target_project slug: {target_project}"}

    reg_data = load_registry_data()
    resource = next((r for r in reg_data.get("resources", []) if r.get("id") == rid), None)
    if resource is None:
        return {"ok": False, "error": f"Resource '{rid}' not found"}

    alerts = _collect_resource_drift_alerts([resource])
    alert = next((a for a in alerts if req_kind and a.get("kind") == req_kind), None) or (alerts[0] if alerts else None)
    kind = req_kind or (alert.get("kind") if alert else "version_drift")

    am = (resource.get("auto_metrics") or {}).get("data") or {}
    ae = resource.get("auto_experience") or {}
    proj_versions = ae.get("project_versions") if isinstance(ae.get("project_versions"), dict) else {}
    cur_ver = str(proj_versions.get(target_project) or "").strip()
    latest_ver = str(
        am.get("npm_latest_version")
        or am.get("pypi_latest_version")
        or am.get("latest_release_tag")
        or ""
    ).strip()
    advisories = list((alert or {}).get("advisories") or am.get("applicable_advisories") or [])
    patched_candidates = [str(a.get("first_patched_version") or "").strip() for a in advisories if a.get("first_patched_version")]
    target_ver = latest_ver or (patched_candidates[0] if patched_candidates else "latest")

    # Resolve project directory safely
    proj_record = None if target_project == "factory" else cp.db.get_project_by_slug(target_project)
    proj_dir: Path | None = None
    if target_project != "factory":
        proj_dir = _resolve_safe_project(target_project)
        if proj_dir is None:
            raw_proj_path = (proj_record.get("canonical_path") or proj_record.get("path")) if proj_record else ""
            if raw_proj_path:
                cand_dir = Path(str(raw_proj_path)).resolve()
                try:
                    cand_dir.relative_to(SF_ROOT.resolve())
                    if cand_dir.is_dir():
                        proj_dir = cand_dir
                except ValueError:
                    proj_dir = None
        if proj_dir is None:
            for p_item in _load_projects_registry_items():
                if p_item.get("name") == target_project and p_item.get("path"):
                    cand_dir = Path(str(p_item["path"])).resolve()
                    try:
                        cand_dir.relative_to(SF_ROOT.resolve())
                        if cand_dir.is_dir():
                            proj_dir = cand_dir
                            break
                    except ValueError:
                        pass
        if proj_record is None and proj_dir is None:
            return {"ok": False, "error": f"Project '{target_project}' not found"}

    res_name = str(resource.get("name") or rid)
    res_url = str(resource.get("url") or "")
    today = datetime.now().strftime("%Y-%m-%d")
    safe_slug = re.sub(r"[^a-z0-9-]+", "-", rid.lower()).strip("-")[:48] or "resource"

    kind_labels = {
        "security_advisory": "Security Advisory / CVE Patch",
        "version_drift": "Major Version Upgrade",
        "archived": "Replace Archived Dependency",
        "license_changed": "Review License Change",
    }
    kind_label = kind_labels.get(kind, "Drift Remediation")

    lines = [
        f"# Drift Remediation Playbook: {res_name} → {target_project}",
        "",
        f"- **Loại cảnh báo**: `{kind}` ({kind_label})",
        f"- **Tài nguyên**: {res_name} ({res_url or '—'})",
        f"- **Dự án mục tiêu**: `{target_project}`",
        f"- **Phiên bản hiện tại**: `{cur_ver or 'không rõ'}` → **Đích nâng cấp**: `{target_ver}`",
        f"- **Ngày tạo**: `{today}`",
        "",
        "## Mục tiêu xử lý",
        custom_goal or (
            f"Nâng cấp / vá `{res_name}` trong dự án `{target_project}` từ `{cur_ver or 'bản cũ'}` lên `{target_ver}` "
            "an toàn, kiểm tra breaking changes, cập nhật lockfile và verify pass toàn bộ test/build."
        ),
        "",
    ]
    if advisories:
        lines.append("## GitHub Security Advisories (CVE/GHSA) ảnh hưởng")
        for a in advisories[:6]:
            aid = a.get("cve_id") or a.get("ghsa_id") or "GHSA"
            sev = str(a.get("severity") or "").upper()
            rng = a.get("vulnerable_version_range") or "—"
            pat = a.get("first_patched_version") or target_ver
            url = a.get("html_url") or ""
            summary = a.get("summary") or ""
            lines.append(f"- **[{sev}] {aid}** (`{rng}` → patched: `{pat}`): {summary}" + (f" ({url})" if url else ""))
        lines.append("")
    if am.get("latest_release_notes"):
        lines.extend([
            "## Ghi chú phát hành mới nhất",
            str(am["latest_release_notes"]),
            "",
        ])
    lines.extend([
        "## Quy trình xử lý bắt buộc (SoftwareFactory)",
        "1. Đọc manifest (`package.json` / `pyproject.toml` / lockfile) trong dự án mục tiêu và xác định mọi chỗ import/cấu hình liên quan.",
        "2. Kiểm tra breaking changes / migration guide trước khi nâng cấp major version (không mù quáng bump gây gãy runtime).",
        "3. Mọi cache/store PHẢI nằm trên `/Volumes/WD_BLACK` (sandbox của SoftwareFactory đã tự nạp sẵn `NPM_CONFIG_CACHE`, `PNPM_STORE_DIR`, `PIP_CACHE_DIR`, `UV_CACHE_DIR`, `TMPDIR` — không cần dừng lại vì `source wd_black_env.sh`; chỉ chạy `source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh` khi chạy trực tiếp ngoài sandbox).",
        "4. Chạy typecheck, lint, unit test và build của dự án để chứng minh không regression.",
        "5. Sau khi hoàn tất, Auto-Tracker (60s) hoặc `Check Drift` sẽ tự quét lại manifest và tự động đóng (resolve) Drift Finding.",
        "",
    ])
    playbook_md = "\n".join(lines)

    if proj_dir is not None:
        pb_file = proj_dir / "project-os" / "applied-resources" / f"drift-fix-{safe_slug}.md"
    else:
        pb_file = SF_ROOT / "knowledge-base" / "patterns" / "apply-playbooks" / f"factory-drift-fix-{safe_slug}.md"
    pb_file.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(pb_file, playbook_md)
    try:
        pb_rel = pb_file.relative_to(SF_ROOT).as_posix()
    except ValueError:
        pb_rel = str(pb_file)

    remediation_prompt = (
        f"Hãy lập kế hoạch và xử lý cảnh báo **{kind_label}** cho `{res_name}` trong dự án `{target_project}` "
        f"(hiện tại: `{cur_ver or 'unknown'}` → đích: `{target_ver}`).\n\n"
        f"- Đọc playbook chi tiết tại `{pb_rel}`.\n"
        + (f"- Yêu cầu bổ sung: {custom_goal}\n" if custom_goal else "")
        + "- Kiểm tra breaking changes, cập nhật dependency + lockfile trên WD_BLACK cache, và chạy đủ test/build để xác nhận không lỗi."
    )

    conv_id = None
    conv_url = None
    reused_conv = False
    if action == "open_agent_chat":
        db_proj = proj_record or cp.db.get_project_by_slug(target_project) or cp.db.get_project_by_slug("factory")
        if db_proj:
            conv_id, reused_conv = _find_or_create_playbook_conversation(
                cp,
                project_id=db_proj["project_id"],
                title=f"Fix {kind_label[:24]}: {res_name[:22]} → {target_project}",
                playbook_md=playbook_md,
                metadata={
                    "kind": "resource_drift_playbook",
                    "kind_label": kind_label,
                    "resource_id": rid,
                    "resource_name": res_name,
                    "drift_kind": kind,
                    "target_project": target_project,
                    "current_version": cur_ver,
                    "target_version": target_ver,
                    "playbook_path": pb_rel,
                    "kickoff_prompt": remediation_prompt,
                },
                match_keys=("kind", "resource_id", "drift_kind", "target_project", "target_version", "playbook_path", "kickoff_prompt"),
            )
            conv_url = f"/agent-chat/{conv_id}"

    with REGISTRY_LOCK:
        data = load_registry_data()
        target_r = next((r for r in data.get("resources", []) if r.get("id") == rid), None)
        if target_r is not None:
            rems = list(target_r.get("drift_remediations") or [])
            if not (reused_conv and conv_id and any(r.get("conversation_id") == conv_id for r in rems)):
                rems.insert(0, {
                    "date": today,
                    "kind": kind,
                    "target_project": target_project,
                    "current_version": cur_ver,
                    "target_version": target_ver,
                    "playbook_path": pb_rel,
                    "conversation_id": conv_id,
                })
                target_r["drift_remediations"] = rems[:10]
                data["last_updated"] = today
                _atomic_write_text(REGISTRY_PATH, json.dumps(data, ensure_ascii=False, indent=2))

    return {
        "ok": True,
        "resource_id": rid,
        "resource_name": res_name,
        "kind": kind,
        "target_project": target_project,
        "current_version": cur_ver,
        "target_version": target_ver,
        "playbook_path": pb_rel,
        "conversation_id": conv_id,
        "conversation_url": conv_url,
        "reused_conversation": reused_conv,
        "remediation_prompt": remediation_prompt,
    }


def api_resources_auto_select(cp: Any, body: dict) -> dict:
    """Preview task-aware AI auto-selection for any prompt/project (read-only simulation)."""
    cp.ensure_initialized()
    query = str(body.get("query") or body.get("q") or "").strip()[:800]
    project_slug = str(body.get("project_slug") or body.get("project") or "").strip()[:64]
    limit = _parse_int_param(body.get("limit"), 5, min_val=1, max_val=12, name="limit")
    selection = cp.scout.select_relevant_resources(
        project_slug=project_slug,
        query=query,
        limit=limit,
        include_watchlist=True,
    )
    brief = cp.scout.build_agent_tooling_brief(
        project_slug=project_slug,
        query=query,
        max_chars=2200,
        record_attribution=False,
    )
    return {
        "ok": True,
        "selection": selection,
        "tooling_brief": brief,
        "tooling_brief_tokens_est": max(1, (len(brief.encode("utf-8")) + 3) // 4) if brief else 0,
        "ai_index_md_path": str(cp.scout.ai_index_md_path),
    }


def api_resources_intelligence(cp: Any) -> dict:
    """Unified Resource Intelligence payload combining Registry Drift Alerts + GitHub Scout + Capability Slots."""
    cp.ensure_initialized()
    scout = cp.scout.get_scout_status()
    reg = load_registry_data()
    raw_resources = reg.get("resources", [])
    safe_resources = cp.scout.catalog_with_safety(raw_resources)
    trial_by_id = index_trials_by_resource(reg.get("trials"))
    enriched = [{**r, "evidence": _resource_evidence(r, trial_by_id)} for r in safe_resources if isinstance(r, dict)]
    high_lev = [r for r in enriched if r.get("leverage_tier") != "baseline"]
    alerts = _collect_resource_drift_alerts(raw_resources)
    WATCHER_STATE["drift_alerts_count"] = len(alerts)
    return {
        **scout,
        "intelligence": cp.resources.summary(),
        "registry_provenance": {
            "all": summarize_resource_provenance(enriched),
            "high_leverage": summarize_resource_provenance(high_lev),
            "baseline_count": len(enriched) - len(high_lev),
            "scan_target_count": int((reg.get("last_scan") or {}).get("projects_scanned") or 0),
        },
        "drift_alerts": alerts,
        "last_enrich_stats": reg.get("last_enrich_stats") or {},
        "last_enriched": reg.get("last_enriched"),
        "last_full_enriched": reg.get("last_full_enriched"),
        "watcher": dict(WATCHER_STATE),
    }


def api_enrich(resource_id: str = "", enrich_all: bool = False, only_missing: bool = False):
    """Trigger enrich-registry.py (GitHub + npm + PyPI) from Dashboard."""
    enrich_script = SF_ROOT / "scripts" / "enrich-registry.py"
    if not enrich_script.exists():
        return {"ok": False, "error": "enrich-registry.py not found"}
    if not _REGISTRY_SCAN_LOCK.acquire(timeout=5):
        return {"ok": False, "error": "Another scan or enrich is already running"}
    WATCHER_STATE["enriching_now"] = True
    try:
        cmd = ["python3", str(enrich_script)]
        if resource_id:
            cmd.extend(["--id", resource_id])
        elif only_missing:
            cmd.append("--only-missing")
        elif enrich_all:
            cmd.append("--all")
        timeout = 30 if resource_id else 240
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=str(SF_ROOT))
        if result.returncode == 0:
            _sync_ai_tooling_index_safe()
        reg = load_registry_data()
        failed = (reg.get("last_enrich_stats") or {}).get("failed_ids", [])
        return {
            "ok": result.returncode == 0 and not failed,
            "error": f"{len(failed)} resources pending retry" if failed else "",
            "resource_id": resource_id or None,
            "last_enriched": reg.get("last_enriched"),
            "last_enrich_stats": reg.get("last_enrich_stats") or {},
            "output": result.stdout[-600:] if result.stdout else "",
            "errors": result.stderr[-300:] if result.stderr else "",
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Enrichment timed out"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        WATCHER_STATE["enriching_now"] = False
        _REGISTRY_SCAN_LOCK.release()


def api_top_resources(params: dict = None, cp: Any = None):
    data = load_registry_data()
    rt = cp or _CONTROL_PLANE
    catalog = rt.scout.catalog_with_safety(data.get("resources", [])) if rt else []
    trial_by_id = index_trials_by_resource(data.get("trials"))
    significant = [
        {**r, "evidence": _resource_evidence(r, trial_by_id)}
        for r in catalog
        if _is_significant(r) and r.get("verdict") in ("essential", "effective")
    ]
    significant.sort(
        key=lambda r: (
            -_get_display_score(r),
            -(r.get("auto_experience", {}).get("usage_spread") or 0),
        )
    )
    raw_limit = params.get("limit", ["10"])[0] if params else 10
    limit = _parse_int_param(raw_limit, 10, min_val=1, max_val=500, name="limit")
    return significant[:limit]


def api_read_file(path: str):
    if not path or "\x00" in str(path):
        return {"ok": False, "error": "Access denied"}
    p = Path(path)
    if not p.is_absolute():
        p = SF_ROOT / p
    root_resolved = SF_ROOT.resolve()
    allowed_roots = [root_resolved, *factory_health.get_external_project_roots(SF_ROOT).values()]
    owner_root: Path | None = None
    try:
        resolved = p.resolve(strict=False)
        for cand_root in allowed_roots:
            if resolved.is_relative_to(cand_root):
                owner_root = cand_root
                break
    except (OSError, ValueError):
        return {"ok": False, "error": "Access denied"}
    if owner_root is None:
        return {"ok": False, "error": "Access denied"}
    # Dashboard file previews must never expose credentials, runtime secret configs, backups, chrome profiles, or dependencies.
    blocked_parts = {
        ".git", "node_modules", ".pnpm", ".next", ".venv",
        "admin-data", "credentials", "Backups", "chrome-profiles",
    }
    blocked_names = {
        "tool-connectors-config.json", "ai-cli-config.json", "ai-cli-runs.json",
        "dashboard-auth.json", "web-qa-accounts.json", "credentials.json",
        "rclone.conf", ".dev.vars", "id_rsa", "id_ed25519",
    }
    blocked_suffixes = {".pem", ".key", ".p8", ".p12", ".pfx", ".jks", ".enc", ".session", ".keystore"}
    if (
        blocked_parts.intersection(resolved.parts)
        or any(part.startswith(".chrome-") for part in resolved.parts)
        or resolved.name.startswith(".env")
        or resolved.name in blocked_names
        or resolved.suffix.lower() in blocked_suffixes
    ):
        return {"ok": False, "error": "Access denied"}
    if not resolved.exists() or not resolved.is_file():
        return {"ok": False, "error": "File not found"}
    try:
        strict_resolved = resolved.resolve(strict=True)
        strict_resolved.relative_to(owner_root)
    except (OSError, ValueError):
        return {"ok": False, "error": "Access denied"}
    if (
        blocked_parts.intersection(strict_resolved.parts)
        or any(part.startswith(".chrome-") for part in strict_resolved.parts)
        or strict_resolved.name.startswith(".env")
        or strict_resolved.name in blocked_names
        or strict_resolved.suffix.lower() in blocked_suffixes
    ):
        return {"ok": False, "error": "Access denied"}
    max_preview_bytes = 2 * 1024 * 1024
    try:
        with strict_resolved.open("rb") as fh:
            raw = fh.read(max_preview_bytes + 1)
        truncated = len(raw) > max_preview_bytes
        text = raw[:max_preview_bytes].decode("utf-8", errors="ignore")
        if truncated:
            text += "\n\n... [truncated at 2 MiB] ..."
        return {"ok": True, "content": text, "path": str(strict_resolved), "truncated": truncated}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ── Storage Guard & Resource Tracker ───────────────────────

def _fmt_kb(kb: int) -> str:
    if kb < 0:
        return "?"
    gb = kb / (1024 * 1024)
    if gb >= 1024:
        return f"{gb / 1024:.2f} TiB"
    if gb >= 10:
        return f"{gb:.1f} GiB"
    if gb >= 1:
        return f"{gb:.2f} GiB"
    mb = kb / 1024
    if mb >= 1:
        return f"{mb:.0f} MiB"
    return f"{kb} KiB"


def _du_kb(path: Path, timeout: int = 12) -> int:
    try:
        res = subprocess.run(
            ["du", "-sk", str(path)],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if res.returncode == 0 and res.stdout:
            return int(res.stdout.split()[0])
    except Exception:
        pass
    return -1


def _df_volume(mount_path: str, threshold_gb: int) -> dict:
    mounted = Path(mount_path).exists()
    if mount_path == "/Volumes/WD_BLACK":
        mounted = (WD_BLACK_SYSTEM).is_dir()
    if not mounted:
        return {
            "mount": mount_path,
            "mounted": False,
            "total_gb": 0,
            "avail_gb": 0,
            "used_gb": 0,
            "used_pct": 0,
            "threshold_gb": threshold_gb,
            "status": "critical",
        }
    try:
        stv = os.statvfs(mount_path)
        frsize = stv.f_frsize or stv.f_bsize
        total_kb = (stv.f_blocks * frsize) // 1024
        avail_kb = (stv.f_bavail * frsize) // 1024
        free_kb = (stv.f_bfree * frsize) // 1024
        df_used_kb = max(0, total_kb - free_kb)
        total_gb = round(total_kb / (1024 * 1024), 1)
        avail_gb = round(avail_kb / (1024 * 1024), 1)
        # On macOS APFS shared containers, (total - avail) matches Finder/real space consumed
        effective_used_gb = round(max(0.0, total_gb - avail_gb), 1)
        effective_used_pct = round((effective_used_gb / total_gb) * 100, 1) if total_gb > 0 else 0
        status = "ok"
        if avail_gb < threshold_gb:
            status = "critical"
        elif mount_path == "/" and avail_gb < 50:
            status = "warn"
        elif mount_path != "/" and avail_gb < threshold_gb * 1.5:
            status = "warn"
        return {
            "mount": mount_path,
            "mounted": True,
            "device": "",
            "total_gb": total_gb,
            "avail_gb": avail_gb,
            "used_gb": effective_used_gb,
            "df_used_gb": round(df_used_kb / (1024 * 1024), 1),
            "used_pct": effective_used_pct,
            "threshold_gb": threshold_gb,
            "status": status,
            "filesystem": "APFS (Case-sensitive)" if mount_path == "/Volumes/WD_BLACK" else "APFS",
        }
    except Exception:
        pass
    return {
        "mount": mount_path,
        "mounted": mounted,
        "total_gb": 0,
        "avail_gb": 0,
        "used_gb": 0,
        "used_pct": 0,
        "threshold_gb": threshold_gb,
        "status": "warn",
    }


def _check_storage_tools() -> list:
    tools = []

    def run_cmd(cmd, timeout=5) -> tuple[str, bool, str]:
        """Return `(stdout_last_line, verified, probe_note)` separating probe errors from real leaks."""
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            if r.returncode == 0:
                val = r.stdout.strip().splitlines()[-1].strip() if r.stdout.strip() else ""
                return val, True, ""
            err_msg = (r.stderr or r.stdout or "").strip().splitlines()
            return "", False, (err_msg[-1][:120] if err_msg else f"exit={r.returncode}")
        except FileNotFoundError:
            return "", False, f"binary not found: {cmd[0]}"
        except PermissionError as exc:
            return "", False, f"permission denied: {exc}"
        except Exception as exc:
            return "", False, str(exc)[:120]

    def add_tool(
        name,
        value,
        expected_prefix="/Volumes/WD_BLACK/",
        source="live",
        *,
        verified: bool = True,
        note: str = "",
    ):
        if not verified:
            tools.append({
                "name": name,
                "value": value or "(unverified)",
                "ok": False,
                "verified": False,
                "status": "unverified",
                "source": source,
                "note": note or "Probe unavailable / permission blocked",
            })
            return
        ok = bool(value) and value.startswith(expected_prefix)
        tools.append({
            "name": name,
            "value": value or "(unset)",
            "ok": ok,
            "verified": True,
            "status": "ok" if ok else "leak",
            "source": source,
            "note": note or ("Verified on WD_BLACK" if ok else "Config points outside /Volumes/WD_BLACK/"),
        })

    # Live package manager configs (probed in parallel instead of 4 sequential Node/Python boots)
    probe_cmds = [
        ["npm", "prefix", "-g"],
        ["npm", "config", "get", "cache"],
        ["pnpm", "store", "path"],
        ["pip3", "config", "get", "global.cache-dir"],
    ]
    with ThreadPoolExecutor(max_workers=4) as _probe_pool:
        probe_results = list(_probe_pool.map(run_cmd, probe_cmds))
    (npm_prefix, npm_p_ok, npm_p_note) = probe_results[0]
    (npm_cache, npm_c_ok, npm_c_note) = probe_results[1]
    (pnpm_store, pnpm_ok, pnpm_note) = probe_results[2]
    (pip_cache, pip_ok, pip_note) = probe_results[3]
    add_tool("npm global prefix", npm_prefix, source="~/.npmrc", verified=npm_p_ok, note=npm_p_note)
    add_tool("npm cache", npm_cache, source="~/.npmrc", verified=npm_c_ok, note=npm_c_note)
    add_tool("pnpm store", pnpm_store, source="pnpm rc", verified=pnpm_ok, note=pnpm_note)
    add_tool("pip cache", pip_cache, source="~/.config/pip/pip.conf", verified=pip_ok, note=pip_note)

    # Bun config (~/.bunfig.toml)
    bunfig = HOME_DIR / ".bunfig.toml"
    bun_val = ""
    bun_verified = True
    bun_note = ""
    try:
        if bunfig.exists():
            m = re.search(r'dir\s*=\s*"([^"]+)"', bunfig.read_text(errors="ignore"))
            if m:
                bun_val = m.group(1)
    except PermissionError as exc:
        bun_verified = False
        bun_note = f"Permission blocked reading ~/.bunfig.toml ({exc})"
    except OSError as exc:
        bun_verified = False
        bun_note = str(exc)[:120]
    add_tool("bun cache & global", bun_val, source="~/.bunfig.toml", verified=bun_verified, note=bun_note)

    # Passive runtime check only: never open ~/Library/Group Containers/group.com.docker/settings-store.json
    # in background dashboard paths, which triggers unattended macOS TCC modals on ad-hoc Python binaries.
    from control_plane.docker_manager import _default_probe_storage
    storage = _default_probe_storage(WD_BLACK_ROOT, HOME_DIR, running=True, allow_settings_probe=False)
    active = bool(storage.get("active_disk_verified"))
    tools.append({
        "name": "Docker DataFolder",
        "value": storage["docker_data_dir"] if active else "(unverified — Docker stopped)",
        "ok": active,
        "verified": active,
        "status": "ok" if active else "unverified",
        "source": "Docker VM disk" if active else "Docker VM disk (passive)",
        "note": storage.get("note") or (
            "Verified active Docker.raw on WD_BLACK"
            if active
            else "Docker Desktop đang tắt — bỏ qua đọc settings-store.json trong nền để tránh popup TCC macOS."
        ),
    })

    # Shell env guard (~/.zshrc -> wd_black_env.sh)
    env_script = WD_BLACK_SYSTEM / "Scripts/wd_black_env.sh"
    zshrc = HOME_DIR / ".zshrc"
    zsh_verified = True
    zsh_ok = False
    zsh_note = ""
    try:
        zsh_ok = env_script.exists() and zshrc.exists() and "wd_black_env.sh" in zshrc.read_text(errors="ignore")
    except PermissionError as exc:
        zsh_verified = False
        zsh_note = f"Permission blocked reading ~/.zshrc ({exc})"
    except OSError as exc:
        zsh_verified = False
        zsh_note = str(exc)[:120]
    tools.append({
        "name": "Shell Guard (~/.zshrc)",
        "value": str(env_script) if zsh_ok else ("(unverified)" if not zsh_verified else "Not wired in ~/.zshrc"),
        "ok": zsh_ok,
        "verified": zsh_verified,
        "status": "ok" if zsh_ok else ("unverified" if not zsh_verified else "leak"),
        "source": "~/.zshrc",
        "note": zsh_note or ("Wired to wd_black_env.sh" if zsh_ok else "wd_black_env.sh not sourced in ~/.zshrc"),
    })

    # AI Agent Rules (AGENTS.md + GEMINI.md)
    agents_ok = (SF_ROOT / "AGENTS.md").exists() and (SF_ROOT / "GEMINI.md").exists()
    tools.append({
        "name": "AI Agent Rules (AGENTS.md / GEMINI.md)",
        "value": str(SF_ROOT / "AGENTS.md") if agents_ok else "Missing",
        "ok": agents_ok,
        "verified": True,
        "status": "ok" if agents_ok else "warn",
        "source": "SoftwareFactory",
        "note": "AGENTS.md & GEMINI.md present" if agents_ok else "Missing agent storage rules",
    })

    return tools


def _check_guarded_symlinks() -> list:
    items = []
    for label, path_str, category in GUARDED_SYMLINK_PATHS:
        p = Path(path_str)
        try:
            is_link = p.is_symlink()
        except PermissionError as exc:
            items.append({
                "name": label,
                "path": path_str,
                "target": "(unverified)",
                "category": category,
                "verified": False,
                "status": "unverified",
                "note": f"Permission blocked inspecting path ({exc})",
            })
            continue
        if is_link:
            target = os.readlink(p)
            if target.startswith("/Volumes/WD_BLACK/"):
                items.append({
                    "name": label,
                    "path": path_str,
                    "target": target,
                    "category": category,
                    "verified": True,
                    "status": "ok",
                    "note": "Protected symlink → WD_BLACK",
                })
            else:
                # Check if mountpoint is still /Volumes/WD_BLACK (e.g. legacy WD_Black casing)
                mount_pt = ""
                try:
                    r = subprocess.run(["df", "-P", path_str + "/"], capture_output=True, text=True, timeout=3)
                    lines = r.stdout.strip().splitlines()
                    if len(lines) >= 2:
                        mount_pt = lines[1].split()[-1]
                except Exception:
                    pass
                if mount_pt == "/Volumes/WD_BLACK":
                    items.append({
                        "name": label,
                        "path": path_str,
                        "target": target,
                        "category": category,
                        "verified": True,
                        "status": "warn",
                        "note": "Mounted on WD_BLACK (legacy casing)",
                    })
                else:
                    items.append({
                        "name": label,
                        "path": path_str,
                        "target": target,
                        "category": category,
                        "verified": True,
                        "status": "leak",
                        "note": "Symlink points outside WD_BLACK",
                    })
        elif p.exists():
            kb = _du_kb(p, timeout=8)
            items.append({
                "name": label,
                "path": path_str,
                "target": "(real directory on internal SSD)",
                "category": category,
                "verified": True,
                "status": "leak",
                "size_kb": kb,
                "size_human": _fmt_kb(kb),
                "note": f"LEAK: real folder on internal SSD ({_fmt_kb(kb)})",
            })
        else:
            items.append({
                "name": label,
                "path": path_str,
                "target": "(not present)",
                "category": category,
                "verified": True,
                "status": "missing",
                "note": "Not created yet",
            })
    return items


def _scan_wd_black_breakdown() -> dict:
    zones_spec = [
        ("SoftwareFactory", WD_BLACK_ROOT / "Documents/SoftwareFactory", "workspace", 45),
        ("MovedFromInternal", WD_BLACK_SYSTEM / "MovedFromInternal", "offloaded", 20),
        ("System Caches", WD_BLACK_SYSTEM / "Caches", "cache", 20),
        ("Environments", WD_BLACK_SYSTEM / "Environments", "env", 20),
        ("pnpm Store", WD_BLACK_ROOT / ".pnpm-store", "pkg", 20),
        ("Chrome Profiles", WD_BLACK_SYSTEM / "Chrome_Profiles", "browser", 15),
        ("Downloads", WD_BLACK_ROOT / "Downloads", "user", 15),
        ("Temp", WD_BLACK_SYSTEM / "Temp", "temp", 15),
        ("Docker Data", WD_BLACK_ROOT / "DockerData", "docker", 15),
        ("Logs", WD_BLACK_SYSTEM / "Logs", "logs", 10),
    ]

    def measure_zone(spec):
        name, path, cat, to = spec
        if not path.exists():
            return None
        kb = _du_kb(path, timeout=to)
        return {
            "name": name,
            "path": str(path),
            "category": cat,
            "size_kb": max(0, kb),
            "size_human": _fmt_kb(kb),
        }

    detail_specs = []
    for group_label, parent in [("Cache", WD_BLACK_SYSTEM / "Caches"), ("Env", WD_BLACK_SYSTEM / "Environments")]:
        if not parent.is_dir():
            continue
        for child in sorted(parent.iterdir()):
            if child.name.startswith(".") or child.is_symlink():
                continue
            detail_specs.append((group_label, child))

    def measure_detail(spec):
        group_label, child = spec
        kb = _du_kb(child, timeout=15)
        if kb >= 1024:  # >= 1 MiB
            return {
                "name": child.name,
                "group": group_label,
                "path": str(child),
                "size_kb": kb,
                "size_human": _fmt_kb(kb),
            }
        return None

    with ThreadPoolExecutor(max_workers=6) as pool:
        zone_results = list(pool.map(measure_zone, zones_spec))
        detail_results = list(pool.map(measure_detail, detail_specs))

    zones = [z for z in zone_results if z is not None]
    zones.sort(key=lambda x: -x["size_kb"])
    sub_items = [d for d in detail_results if d is not None]
    sub_items.sort(key=lambda x: -x["size_kb"])
    return {"zones": zones, "details": sub_items}


def _read_host_automount_status(
    plist_path: Path = Path("/Library/Preferences/SystemConfiguration/autodiskmount.plist"),
) -> dict:
    """Read-only defense-in-depth check for macOS AutomountDisksWithoutUserLogin (no subprocess, no TCC)."""
    cmd = (
        "sudo defaults write /Library/Preferences/SystemConfiguration/autodiskmount "
        "AutomountDisksWithoutUserLogin -bool true"
    )
    try:
        if not plist_path.is_file():
            return {
                "enabled": False,
                "configured": False,
                "plist_path": str(plist_path),
                "command": cmd,
                "note": "Chưa bật AutomountDisksWithoutUserLogin (defense-in-depth khi GUI logout).",
            }
        import plistlib

        data = plistlib.loads(plist_path.read_bytes())
        enabled = bool(isinstance(data, dict) and data.get("AutomountDisksWithoutUserLogin") is True)
        return {
            "enabled": enabled,
            "configured": True,
            "plist_path": str(plist_path),
            "command": cmd,
            "note": (
                "AutomountDisksWithoutUserLogin đã bật (defense-in-depth)."
                if enabled
                else "AutomountDisksWithoutUserLogin đang tắt."
            ),
        }
    except Exception as exc:
        return {
            "enabled": False,
            "configured": False,
            "plist_path": str(plist_path),
            "command": cmd,
            "note": f"Không đọc được autodiskmount.plist: {str(exc)[:100]}",
        }


def _scan_internal_heavy(min_mb: int = 150) -> list:
    """Measure explicit non-TCC developer/AI directories on the internal SSD (on-demand only).

    Never enumerates `~/Library/Application Support` or `~/Library/Caches` blindly to avoid
    triggering macOS `kTCCServiceSystemPolicyAppData` prompts on third-party app containers.
    """
    min_kb = min_mb * 1024
    notes_map = {
        "vm_bundles": "Claude VM bundles on internal SSD — offload manually if desired",
        "CoreSimulator": "Xcode iOS Simulator devices (xcrun simctl erase all to trim)",
        "Xcode": "Xcode DerivedData / toolchains on internal SSD",
        "codex-runtimes": "Codex local runtime cache (active while Codex runs)",
        "Homebrew": "Homebrew local cache (should live on WD_BLACK)",
        "pip": "Python pip cache (should live on WD_BLACK)",
        "uv": "Python uv cache (should live on WD_BLACK)",
        "homebrew": "Apple Silicon core binaries (Homebrew cache is on WD_BLACK)",
        ".codex": "Codex CLI packages & history (~/.codex/sessions already on WD_BLACK)",
        ".gemini": "Antigravity / Gemini local state & artifacts",
        ".local": "Local CLI binaries (agy)",
        ".docker": "Docker CLI plugins & config (VM disk is on WD_BLACK)",
    }

    allowlisted_dirs = [
        (Path("/opt/homebrew"), "System Binaries"),
        (HOME_DIR / ".codex", "AI Tool"),
        (HOME_DIR / ".gemini", "AI Tool"),
        (HOME_DIR / ".local", "CLI Binaries"),
        (HOME_DIR / ".docker", "Dev Tool"),
        (HOME_DIR / ".cache/codex-runtimes", "CLI Cache"),
        (HOME_DIR / ".cache/pip", "CLI Cache"),
        (HOME_DIR / ".cache/uv", "CLI Cache"),
        (HOME_DIR / "Library/Caches/Homebrew", "App Cache"),
        (HOME_DIR / "Library/Developer/CoreSimulator", "Xcode / Dev"),
        (HOME_DIR / "Library/Developer/Xcode", "Xcode / Dev"),
        (HOME_DIR / "Library/Application Support/Claude/vm_bundles", "App Data"),
    ]
    candidates = []
    seen_paths = set()
    for path, cat in allowlisted_dirs:
        try:
            if path.is_symlink() or not path.is_dir():
                continue
        except OSError:
            continue
        sp = str(path)
        if sp in seen_paths:
            continue
        seen_paths.add(sp)
        candidates.append((path, cat))

    def measure_candidate(item):
        path, cat = item
        kb = _du_kb(path, timeout=15)
        if kb >= min_kb:
            return {
                "name": path.name,
                "path": str(path),
                "category": cat,
                "size_kb": kb,
                "size_human": _fmt_kb(kb),
                "note": notes_map.get(path.name, ""),
            }
        return None

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(measure_candidate, candidates))

    found = [r for r in results if r is not None]
    found.sort(key=lambda x: -x["size_kb"])
    return found


def _load_and_record_storage_history(volumes: dict, guard_summary: dict) -> list:
    history = []
    if STORAGE_HISTORY_PATH.exists():
        try:
            history = json.loads(STORAGE_HISTORY_PATH.read_text())
        except Exception:
            history = []

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    entry = {
        "timestamp": now_str,
        "internal_avail_gb": volumes["internal"].get("avail_gb", 0),
        "internal_used_pct": volumes["internal"].get("used_pct", 0),
        "wd_avail_gb": volumes["wd_black"].get("avail_gb", 0),
        "wd_used_gb": volumes["wd_black"].get("used_gb", 0),
        "leaks_count": guard_summary.get("leaks_count", 0),
        "passed": guard_summary.get("passed", 0),
        "total": guard_summary.get("total", 0),
    }

    should_append = True
    if history:
        last = history[-1]
        same_metrics = (
            last.get("internal_avail_gb") == entry["internal_avail_gb"]
            and last.get("wd_used_gb") == entry["wd_used_gb"]
            and last.get("leaks_count") == entry["leaks_count"]
        )
        if same_metrics and last.get("timestamp", "")[:13] == now_str[:13]:
            should_append = False

    if should_append:
        history.append(entry)
        history = history[-60:]
        try:
            _atomic_write_text(STORAGE_HISTORY_PATH, json.dumps(history, ensure_ascii=False, indent=2))
        except Exception:
            pass
    return history


def _load_storage_exceptions() -> dict:
    if STORAGE_EXCEPTIONS_PATH.is_file():
        try:
            data = json.loads(STORAGE_EXCEPTIONS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _save_storage_exceptions(exceptions: dict) -> None:
    _atomic_write_text(STORAGE_EXCEPTIONS_PATH, json.dumps(exceptions, ensure_ascii=False, indent=2))


def _apply_storage_exceptions(items: list, kind: str, exceptions: dict) -> list:
    out = []
    for raw in items:
        item = dict(raw)
        item_id = f"tool:{item['name']}" if kind == "tool" else f"symlink:{item['path']}"
        item["id"] = item_id
        item["raw_status"] = item.get("status", "ok")
        exc = exceptions.get(item_id)
        if exc and item["raw_status"] in ("leak", "warn", "missing"):
            item["status"] = "accepted"
            item["accepted"] = True
            item["accepted_reason"] = str(exc.get("reason") or "")
            item["accepted_at"] = str(exc.get("accepted_at") or "")
            if kind == "tool":
                item["ok"] = True
        else:
            item["accepted"] = False
        out.append(item)
    return out


def _storage_exceptions_mtime_ns() -> int:
    try:
        return STORAGE_EXCEPTIONS_PATH.stat().st_mtime_ns
    except OSError:
        return -1


def _build_guard_payload(*, force: bool = False) -> dict:
    now = time.monotonic()
    exc_mtime = _storage_exceptions_mtime_ns()
    fn_sig = (id(_load_storage_exceptions), id(_check_storage_tools), id(_check_guarded_symlinks))

    def _compute_and_store() -> dict:
        try:
            exceptions = _load_storage_exceptions()
            tools = _apply_storage_exceptions(_check_storage_tools(), "tool", exceptions)
            symlinks = _apply_storage_exceptions(_check_guarded_symlinks(), "symlink", exceptions)
            all_checks = tools + symlinks
            passed = sum(1 for x in all_checks if x["status"] == "ok")
            unverified = sum(1 for x in all_checks if x["status"] == "unverified")
            accepted = sum(1 for x in all_checks if x["status"] == "accepted")
            warnings = sum(1 for x in all_checks if x["status"] in ("warn", "missing"))
            leaks = [x for x in all_checks if x["status"] == "leak"]
            non_passing_checks = [
                {
                    "id": x["id"],
                    "name": x["name"],
                    "status": x["status"],
                    "verified": bool(x.get("verified", x["status"] != "unverified")),
                    "note": str(x.get("note") or x.get("value") or ""),
                }
                for x in all_checks
                if x["status"] not in ("ok", "accepted")
            ]
            overall = (
                "leak_detected"
                if leaks
                else ("warning" if (warnings or unverified) else "protected")
            )
            payload = {
                "tools": tools,
                "symlinks": symlinks,
                "exceptions": exceptions,
                "summary": {
                    "passed": passed,
                    "unverified": unverified,
                    "accepted": accepted,
                    "warnings": warnings,
                    "leaks_count": len(leaks),
                    "total": len(all_checks),
                    "overall_status": overall,
                    "non_passing_checks": non_passing_checks,
                },
            }
            with _GUARD_CACHE_COND:
                _GUARD_CACHE["data"] = payload
                _GUARD_CACHE["ts"] = time.monotonic()
                _GUARD_CACHE["exc_mtime_ns"] = _storage_exceptions_mtime_ns()
                _GUARD_CACHE["fn_sig"] = fn_sig
            return payload
        finally:
            with _GUARD_CACHE_COND:
                _GUARD_CACHE["refreshing"] = False
                _GUARD_CACHE_COND.notify_all()

    spawn_bg = False
    with _GUARD_CACHE_COND:
        cached = _GUARD_CACHE.get("data")
        same_entry = (
            cached is not None
            and _GUARD_CACHE.get("exc_mtime_ns") == exc_mtime
            and _GUARD_CACHE.get("fn_sig") == fn_sig
        )
        if not force and same_entry:
            if (now - _GUARD_CACHE.get("ts", 0.0)) < _GUARD_CACHE_TTL:
                return cached
            # Stale-while-revalidate: avoid blocking interactive login/dashboard on npm/pnpm/pip3 probes
            if not _GUARD_CACHE.get("refreshing"):
                _GUARD_CACHE["refreshing"] = True
                spawn_bg = True
        elif not force and _GUARD_CACHE.get("refreshing"):
            while _GUARD_CACHE.get("refreshing"):
                _GUARD_CACHE_COND.wait(timeout=0.5)
            refreshed = _GUARD_CACHE.get("data")
            if (
                refreshed is not None
                and _GUARD_CACHE.get("exc_mtime_ns") == exc_mtime
                and _GUARD_CACHE.get("fn_sig") == fn_sig
            ):
                return refreshed
            _GUARD_CACHE["refreshing"] = True
        else:
            _GUARD_CACHE["refreshing"] = True

    if spawn_bg:
        threading.Thread(target=_compute_and_store, daemon=True, name="GuardCacheRefresh").start()
        return cached
    return _compute_and_store()


def api_storage_exception(body: dict) -> dict:
    action = str(body.get("action") or "").strip().lower()
    item_id = str(body.get("id") or "").strip()
    name = str(body.get("name") or "").strip()[:120]
    reason = str(body.get("reason") or "").strip()[:300]

    if action not in ("accept", "revoke"):
        return {"ok": False, "error": "Invalid action (must be 'accept' or 'revoke')"}
    if not item_id or len(item_id) > 256 or not (item_id.startswith("tool:") or item_id.startswith("symlink:")):
        return {"ok": False, "error": "Invalid storage guard item id"}

    with STORAGE_LOCK:
        exceptions = _load_storage_exceptions()
        if action == "accept":
            exceptions[item_id] = {
                "id": item_id,
                "name": name or item_id.split(":", 1)[1],
                "reason": reason,
                "accepted_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
        else:
            exceptions.pop(item_id, None)
        _save_storage_exceptions(exceptions)

    guard = _build_guard_payload(force=True)
    with _STORAGE_SUMMARY_LOCK:
        _STORAGE_SUMMARY_CACHE["data"] = None
        _STORAGE_SUMMARY_CACHE["ts"] = 0.0
    with STORAGE_LOCK:
        cur_data = STORAGE_CACHE.get("data")
        if cur_data:
            STORAGE_CACHE["data"] = {
                **cur_data,
                "guard": guard,
                "scanned_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }

    return {"ok": True, "action": action, "id": item_id, "guard": guard}


def _cached_sys_dir_kb(sys_dir: Path) -> int:
    now = time.monotonic()
    with _SYS_DIR_KB_LOCK:
        if (now - _SYS_DIR_KB_CACHE.get("ts", 0.0)) < 60.0:
            return int(_SYS_DIR_KB_CACHE.get("kb", 0))
    kb = _du_kb(sys_dir, timeout=4) if sys_dir.exists() else 0
    kb = max(0, kb)
    with _SYS_DIR_KB_LOCK:
        _SYS_DIR_KB_CACHE["kb"] = kb
        _SYS_DIR_KB_CACHE["ts"] = time.monotonic()
    return kb


def api_storage_summary(*, force: bool = False) -> dict:
    """Fast (<5ms warm, single-flight + SWR) storage status for Dashboard home strip, health check, and sidebar badge."""
    now = time.monotonic()
    fn_sig = (
        id(_df_volume),
        id(_build_guard_payload),
        id(_load_storage_exceptions),
        id(_check_storage_tools),
        id(_check_guarded_symlinks),
    )

    def _compute_and_store() -> dict:
        try:
            volumes = {
                "internal": _df_volume("/", 20),
                "wd_black": _df_volume("/Volumes/WD_BLACK", 200),
            }
            guard = _build_guard_payload(force=force)
            sys_dir = HOME_DIR / "System"
            sys_kb = _cached_sys_dir_kb(sys_dir)
            out = {
                "volumes": volumes,
                "guard": guard,
                "host_automount": _read_host_automount_status(),
                "internal_exception": {
                    "path": str(sys_dir),
                    "size_kb": max(0, sys_kb),
                    "size_human": _fmt_kb(sys_kb),
                    "reason": "macOS launchd control-plane (SystemSync)",
                },
                "scanned_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            with _STORAGE_SUMMARY_COND:
                _STORAGE_SUMMARY_CACHE["data"] = out
                _STORAGE_SUMMARY_CACHE["ts"] = time.monotonic()
                _STORAGE_SUMMARY_CACHE["fn_sig"] = fn_sig
            return out
        finally:
            with _STORAGE_SUMMARY_COND:
                _STORAGE_SUMMARY_CACHE["refreshing"] = False
                _STORAGE_SUMMARY_COND.notify_all()

    spawn_bg = False
    with _STORAGE_SUMMARY_COND:
        cached = _STORAGE_SUMMARY_CACHE.get("data")
        same_entry = cached is not None and _STORAGE_SUMMARY_CACHE.get("fn_sig") == fn_sig
        if not force and same_entry:
            if (now - _STORAGE_SUMMARY_CACHE.get("ts", 0.0)) < _STORAGE_SUMMARY_TTL:
                return cached
            if not _STORAGE_SUMMARY_CACHE.get("refreshing"):
                _STORAGE_SUMMARY_CACHE["refreshing"] = True
                spawn_bg = True
        elif not force and _STORAGE_SUMMARY_CACHE.get("refreshing"):
            while _STORAGE_SUMMARY_CACHE.get("refreshing"):
                _STORAGE_SUMMARY_COND.wait(timeout=0.5)
            refreshed = _STORAGE_SUMMARY_CACHE.get("data")
            if refreshed is not None and _STORAGE_SUMMARY_CACHE.get("fn_sig") == fn_sig:
                return refreshed
            _STORAGE_SUMMARY_CACHE["refreshing"] = True
        else:
            _STORAGE_SUMMARY_CACHE["refreshing"] = True

    if spawn_bg:
        threading.Thread(target=_compute_and_store, daemon=True, name="StorageSummaryRefresh").start()
        return cached
    return _compute_and_store()


def api_storage(force_refresh: bool = False) -> dict:
    """Full storage guard & breakdown tracker with 5-minute TTL cache and coalesced refreshes."""
    global _STORAGE_REFRESHING
    with _STORAGE_COND:
        now = time.time()
        if not force_refresh and STORAGE_CACHE["data"] and (now - STORAGE_CACHE["fetched_at"]) < STORAGE_CACHE_TTL:
            cached = dict(STORAGE_CACHE["data"])
            cached["cached"] = True
            return cached
        if _STORAGE_REFRESHING:
            while _STORAGE_REFRESHING:
                _STORAGE_COND.wait(timeout=1.0)
            if STORAGE_CACHE["data"] is not None:
                cached = dict(STORAGE_CACHE["data"])
                cached["cached"] = not force_refresh
                return cached
        _STORAGE_REFRESHING = True

    try:
        volumes = {
            "internal": _df_volume("/", 20),
            "wd_black": _df_volume("/Volumes/WD_BLACK", 200),
        }
        guard = _build_guard_payload(force=force_refresh)

        sys_dir = HOME_DIR / "System"
        sys_children = []
        sys_kb = 0
        if sys_dir.is_dir():
            sys_kb = max(0, _du_kb(sys_dir, timeout=5))
            for child in sorted(sys_dir.iterdir()):
                if child.name.startswith("."):
                    continue
                ckb = _du_kb(child, timeout=5)
                if ckb > 0:
                    sys_children.append({
                        "name": child.name,
                        "path": str(child),
                        "size_kb": ckb,
                        "size_human": _fmt_kb(ckb),
                    })

        wd_breakdown = _scan_wd_black_breakdown()
        internal_heavy = _scan_internal_heavy(min_mb=150)
        history = _load_and_record_storage_history(volumes, guard["summary"])

        payload = {
            "volumes": volumes,
            "guard": guard,
            "host_automount": _read_host_automount_status(),
            "internal_exception": {
                "path": str(sys_dir),
                "size_kb": sys_kb,
                "size_human": _fmt_kb(sys_kb),
                "reason": "macOS launchd rejects external volumes (Operation not permitted)",
                "children": sys_children,
            },
            "wd_black_breakdown": wd_breakdown,
            "internal_heavy": internal_heavy,
            "history": history,
            "standard_doc": str(SF_ROOT / "standards/storage-and-resources.md"),
            "agent_rules_doc": str(SF_ROOT / "AGENTS.md"),
            "scanned_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "cached": False,
        }
        finished_at = time.time()
        with _STORAGE_COND:
            STORAGE_CACHE["data"] = payload
            STORAGE_CACHE["fetched_at"] = finished_at
        return dict(payload)
    finally:
        with _STORAGE_COND:
            _STORAGE_REFRESHING = False
            _STORAGE_COND.notify_all()


def api_storage_cleanup(force_refresh: bool = False) -> dict:
    """Scan host RAM/Swap telemetry, tiered cleanup proposals, policy, and audit history."""
    cp = get_control_plane()
    try:
        cp.ensure_initialized()
    except Exception:
        pass
    return cp.host_cleanup.scan(force=force_refresh)


def api_storage_cleanup_run(body: dict) -> dict:
    """Execute safe_auto or explicitly confirmed manual cleanup actions."""
    cp = get_control_plane()
    try:
        cp.ensure_initialized()
    except Exception:
        pass
    mode = str(body.get("mode") or "selected").strip().lower()
    if mode not in ("selected", "safe_auto"):
        return {"ok": False, "error": "Invalid cleanup mode (must be 'selected' or 'safe_auto')"}
    proposal_ids = body.get("proposal_ids")
    if proposal_ids is not None and not isinstance(proposal_ids, list):
        return {"ok": False, "error": "proposal_ids must be a list of strings"}
    dry_run = bool(body.get("dry_run", False))
    allow_manual = bool(body.get("allow_manual", False))
    sub_target = str(body.get("sub_target") or "").strip() or None
    res = cp.host_cleanup.execute_cleanup(
        proposal_ids=proposal_ids,
        mode=mode,
        dry_run=dry_run,
        trigger="manual",
        allow_manual=allow_manual,
        sub_target=sub_target,
    )
    if not dry_run:
        _invalidate_chrome_overview_cache()
        with _STORAGE_SUMMARY_LOCK:
            _STORAGE_SUMMARY_CACHE["data"] = None
            _STORAGE_SUMMARY_CACHE["ts"] = 0.0
        with STORAGE_LOCK:
            STORAGE_CACHE["fetched_at"] = 0.0
    if res.get("ok") or res.get("entry"):
        res["scan"] = cp.host_cleanup.scan(force=True)
    return res


def api_storage_cleanup_policy(body: dict) -> dict:
    """Update persistent auto-cleanup schedule and threshold policy."""
    cp = get_control_plane()
    res = cp.host_cleanup.update_policy(body)
    if res.get("ok"):
        res["scan"] = cp.host_cleanup.scan(force=True)
    return res


# ── Docker Engine Lifecycle & Per-Project Permission API ──


def _list_docker_project_permissions(cp: Any) -> list[dict]:
    from control_plane.docker_manager import project_has_docker_files, sanitize_project_docker_policy

    projects_out: list[dict] = []
    try:
        cp.ensure_initialized()
        with cp.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT p.project_id, p.slug, p.display_name, p.canonical_path, p.status,
                       pol.env_network_policy_json
                  FROM projects_ref p
                  LEFT JOIN project_policies pol ON pol.project_id = p.project_id
                 WHERE p.status != 'archived'
                 ORDER BY CASE p.status WHEN 'active' THEN 0 ELSE 1 END, p.slug
                """
            ).fetchall()
        for r in rows:
            raw_en = r["env_network_policy_json"]
            en_dict = {}
            if raw_en:
                try:
                    parsed = json.loads(raw_en)
                    if isinstance(parsed, dict):
                        en_dict = parsed
                except Exception:
                    en_dict = {}
            dpol = sanitize_project_docker_policy(en_dict.get("docker"))
            eff_dpol = cp.docker.effective_project_policy(dpol) if hasattr(cp, "docker") else dpol
            cpath = str(r["canonical_path"] or "")
            pdir = (SF_ROOT / cpath) if cpath and not os.path.isabs(cpath) else Path(cpath) if cpath else None
            projects_out.append({
                "project_id": r["project_id"],
                "slug": r["slug"],
                "name": r["display_name"] or r["slug"],
                "status": r["status"],
                "has_docker_files": project_has_docker_files(pdir) if pdir else False,
                "docker_policy": dpol,
                "effective_docker_policy": eff_dpol,
            })
    except Exception:
        pass
    return projects_out


def _get_docker_manager_safe():
    from control_plane.docker_manager import DockerEngineManager

    try:
        cp = get_control_plane()
        return cp, cp.docker
    except StorageGuardError:
        return None, DockerEngineManager(sf_root=SF_ROOT)


def api_docker_status(force_refresh: bool = False) -> dict:
    """Return live Docker Desktop state, WD_BLACK guard status, policy, and per-project permissions."""
    cp, mgr = _get_docker_manager_safe()
    res = mgr.status(force=force_refresh)
    res["projects"] = _list_docker_project_permissions(cp) if cp is not None else []
    return res


def api_docker_start(body: dict) -> dict:
    """Start Docker Desktop with mandatory WD_BLACK mount guard and RAM headroom check."""
    cp, mgr = _get_docker_manager_safe()
    reason = str(body.get("reason") or "manual").strip() or "manual"
    project_slug = str(body.get("project") or "").strip()
    wait_ready = bool(body.get("wait_ready", True))
    force_ram = bool(body.get("force_ram", False))
    res = mgr.start(
        reason=reason,
        project_slug=project_slug,
        wait_ready=wait_ready,
        force_ram=force_ram,
    )
    if isinstance(res.get("status"), dict):
        res["status"]["projects"] = _list_docker_project_permissions(cp) if cp is not None else []
    return res


def api_docker_stop(body: dict) -> dict:
    """Gracefully stop Docker Desktop (guards running containers & active factory leases)."""
    cp, mgr = _get_docker_manager_safe()
    reason = str(body.get("reason") or "manual").strip() or "manual"
    stop_containers = bool(body.get("stop_containers", False))
    force = bool(body.get("force", False))
    res = mgr.stop(
        reason=reason,
        stop_containers=stop_containers,
        force=force,
    )
    if isinstance(res.get("status"), dict):
        res["status"]["projects"] = _list_docker_project_permissions(cp) if cp is not None else []
    return res


def api_docker_policy(body: dict) -> dict:
    """Update global Docker Desktop auto-stop and preflight guard policy."""
    cp, mgr = _get_docker_manager_safe()
    res = mgr.update_policy(body)
    if res.get("ok"):
        st = mgr.status(force=True)
        st["projects"] = _list_docker_project_permissions(cp) if cp is not None else []
        res["status"] = st
    return res


def api_docker_project_permission(body: dict) -> dict:
    """Update a single project's per-project Docker permission policy (`disabled|verify_only|agent_allowed`)."""
    slug = str(body.get("project") or body.get("slug") or "").strip()
    if not slug:
        return {"ok": False, "error": "project slug is required"}
    cp = get_control_plane()
    cp.ensure_initialized()
    proj = cp.db.get_project_by_slug(slug)
    if not proj:
        return {"ok": False, "error": f"Unknown project: {slug}"}
    raw_dp = body.get("docker_policy") if isinstance(body.get("docker_policy"), dict) else {
        "access": body.get("access", "disabled"),
        "auto_start": body.get("auto_start", True),
        "auto_stop_after_run": body.get("auto_stop_after_run", False),
    }
    try:
        updated = cp.gov.update_project_policy(proj["project_id"], {"docker_policy": raw_dp})
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return {
        "ok": True,
        "project": slug,
        "docker_policy": updated["docker_policy"],
        "policy": updated,
        "projects": _list_docker_project_permissions(cp),
    }


# ── Feature Workbench API ─────────────────────────────────

FEATURE_ID_RE = re.compile(r"^[a-z][a-z0-9.-]+$")
CRITERION_ID_RE = re.compile(r"^[a-z][a-z0-9-]+$")
FEATURE_PILLARS = {
    "functional": 35,
    "security": 20,
    "uxBenchmark": 20,
    "reliability": 15,
    "aiQuality": 10,
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


_PROJECT_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")


def _resolve_safe_project(project_name: str) -> Path | None:
    if (
        not project_name
        or project_name in (".", "..")
        or "/" in project_name
        or "\\" in project_name
        or ".." in project_name
        or not _PROJECT_SLUG_RE.match(project_name)
    ):
        return None
    root_resolved = SF_ROOT.resolve()
    if project_name == "factory":
        return root_resolved
    for base_name in ("projects", "archive"):
        base_dir = SF_ROOT / base_name
        if not base_dir.is_dir():
            continue
        base_resolved = base_dir.resolve()
        for sub_dir in sorted(base_dir.iterdir()):
            if not sub_dir.is_dir() or sub_dir.name.startswith("."):
                continue
            cand = sub_dir / project_name
            if cand.is_dir():
                try:
                    cand_resolved = cand.resolve()
                    cand_resolved.relative_to(base_resolved)
                    cand_resolved.relative_to(root_resolved)
                except (OSError, ValueError):
                    return None
                return cand_resolved
    ext_root = factory_health.resolve_registered_external_project(SF_ROOT, project_name)
    if ext_root is not None:
        return ext_root
    return None


def _is_valid_http_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


def _analyze_benchmark_health(benchmark: dict | None) -> dict:
    if not isinstance(benchmark, dict):
        return {
            "configured": False,
            "stale": False,
            "ageDays": None,
            "maxAgeDays": 90,
            "divergenceRatio": 0.0,
            "divergenceWarning": False,
            "warnings": [],
        }
    warnings = []
    max_age = int(benchmark.get("maxAgeDays") or 90)
    age_days = None
    stale = False
    captured_at = benchmark.get("capturedAt")
    if isinstance(captured_at, str) and len(captured_at) >= 10:
        try:
            iso = captured_at.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age_days = max(0, int((datetime.now(timezone.utc) - dt).total_seconds() // 86400))
            if age_days > max_age:
                stale = True
                warnings.append(
                    f"Benchmark capture đã cũ ({age_days} ngày > {max_age} ngày) — nên cập nhật lại ảnh đối chiếu."
                )
        except ValueError:
            warnings.append("capturedAt không đúng định dạng ISO date.")

    criteria = benchmark.get("parityCriteria") or []
    deltas = benchmark.get("intentionalDeltas") or []
    divergence_ratio = round(len(deltas) / len(criteria), 2) if criteria else 0.0
    divergence_warning = bool(criteria) and divergence_ratio > 0.5
    if divergence_warning:
        warnings.append(
            f"Feature khác benchmark >50% ({len(deltas)}/{len(criteria)} tiêu chí có intentional delta) — cân nhắc đổi benchmark hoặc tách feature."
        )
    if benchmark.get("autoReview") and not criteria:
        warnings.append("autoReview đang bật nhưng chưa có parityCriteria — thêm tiêu chí để Agent chấm điểm khách quan.")

    return {
        "configured": True,
        "stale": stale,
        "ageDays": age_days,
        "maxAgeDays": max_age,
        "divergenceRatio": divergence_ratio,
        "divergenceWarning": divergence_warning,
        "warnings": warnings,
    }


def _default_review_record(spec: dict) -> dict:
    bench = spec.get("benchmark")
    review_mode = "benchmark_auto" if (isinstance(bench, dict) and bench.get("autoReview")) else "human_first"
    return {
        "version": 1,
        "featureId": spec["id"],
        "reviewMode": review_mode,
        "agentReview": {
            "status": "not_run",
            "score": None,
            "maxScore": 100,
            "gates": {
                "h1DeterministicPass": None,
                "h2SecurityInvariants": None,
                "h3SourceIntegrity": None,
            },
            "breakdown": {k: {"score": None, "max": v} for k, v in FEATURE_PILLARS.items()},
            "benchmarkStatus": "aligned" if isinstance(bench, dict) else "none",
            "sourceHash": None,
            "lastRunAt": None,
            "summary": "",
            "findings": [],
        },
        "humanReview": {
            "status": "pending",
            "reviewedAt": None,
            "notes": [],
        },
        "history": [],
    }


def _load_or_default_review(project_dir: Path, spec: dict) -> dict:
    review_path = project_dir / "project-os/verification/reviews" / f"{spec['id']}.review.json"
    if review_path.is_file():
        try:
            data = json.loads(review_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("featureId") == spec["id"]:
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return _default_review_record(spec)


def _save_review_record(project_dir: Path, feature_id: str, review: dict) -> None:
    reviews_dir = project_dir / "project-os/verification/reviews"
    target = reviews_dir / f"{feature_id}.review.json"
    _atomic_write_text(target, json.dumps(review, indent=2, ensure_ascii=False) + "\n")


def _load_project_feature_bundle(project_name: str, project_dir: Path) -> dict:
    ver_dir = project_dir / "project-os/verification"
    index_path = ver_dir / "feature-index.json"
    if not index_path.is_file():
        return {
            "ok": True,
            "project": project_name,
            "path": str(project_dir),
            "has_feature_map": False,
            "stats": {
                "total": 0, "covered": 0, "mapped": 0, "benchmarked": 0,
                "auto_review_ready": 0, "approved": 0, "needs_fix": 0,
                "pending": 0, "open_notes": 0, "warnings": 0, "avg_agent_score": None,
            },
            "features": [],
        }

    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": f"Invalid feature-index.json: {exc}"}

    items = []
    scores = []
    stats = {
        "total": 0, "covered": 0, "mapped": 0, "benchmarked": 0,
        "auto_review_ready": 0, "approved": 0, "needs_fix": 0,
        "pending": 0, "open_notes": 0, "warnings": 0, "avg_agent_score": None,
    }

    for entry in index.get("features", []):
        fid = entry.get("id")
        spec_rel = entry.get("spec")
        if not fid or not spec_rel:
            continue
        spec_path = ver_dir / spec_rel
        if not spec_path.is_file():
            continue
        try:
            spec = json.loads(spec_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue

        review = _load_or_default_review(project_dir, spec)
        bench = spec.get("benchmark")
        bench_health = _analyze_benchmark_health(bench)

        notes = review.get("humanReview", {}).get("notes", [])
        open_notes = sum(1 for n in notes if n.get("status") == "open")
        h_status = review.get("humanReview", {}).get("status", "pending")
        a_score = review.get("agentReview", {}).get("score")

        stats["total"] += 1
        if spec.get("status") == "covered":
            stats["covered"] += 1
        else:
            stats["mapped"] += 1
        if bench_health["configured"]:
            stats["benchmarked"] += 1
            if bench.get("autoReview"):
                stats["auto_review_ready"] += 1
        if h_status == "approved":
            stats["approved"] += 1
        elif h_status == "needs_fix":
            stats["needs_fix"] += 1
        elif h_status == "pending":
            stats["pending"] += 1
        stats["open_notes"] += open_notes
        stats["warnings"] += len(bench_health["warnings"])
        if isinstance(a_score, (int, float)):
            scores.append(float(a_score))

        context_abs = str((project_dir / spec["context"]).resolve()) if spec.get("context") else ""
        items.append({
            "id": fid,
            "summary": entry.get("summary", ""),
            "spec_rel": f"project-os/verification/{spec_rel}",
            "context_abs": context_abs,
            "spec": spec,
            "review": review,
            "benchmark_health": bench_health,
            "open_notes": open_notes,
        })

    if scores:
        stats["avg_agent_score"] = round(sum(scores) / len(scores), 1)

    return {
        "ok": True,
        "project": project_name,
        "path": str(project_dir),
        "has_feature_map": True,
        "stats": stats,
        "features": items,
    }


def api_features_overview() -> dict:
    """Return feature workbench summary across all projects."""
    report = _get_factory_health_cached()
    projs = report["projects"]
    summaries = []
    totals = {"projects_with_features": 0, "total_features": 0, "covered": 0, "benchmarked": 0, "needs_fix": 0, "open_notes": 0}
    with ThreadPoolExecutor(max_workers=6) as pool:
        bundles = list(pool.map(lambda p: _load_project_feature_bundle(p["name"], Path(p["path"])), projs))
    for p, bundle in zip(projs, bundles):
        st = bundle.get("stats", {}) if bundle.get("ok") else {}
        total = st.get("total", 0)
        if total > 0:
            totals["projects_with_features"] += 1
        totals["total_features"] += total
        totals["covered"] += st.get("covered", 0)
        totals["benchmarked"] += st.get("benchmarked", 0)
        totals["needs_fix"] += st.get("needs_fix", 0)
        totals["open_notes"] += st.get("open_notes", 0)
        summaries.append({
            "name": p["name"],
            "category": p.get("category", ""),
            "status": p.get("status", ""),
            "has_feature_map": bundle.get("has_feature_map", False),
            "stats": st,
        })
    summaries.sort(key=lambda x: (-x["stats"].get("total", 0), x["status"] != "active", x["name"]))
    return {"ok": True, "totals": totals, "projects": summaries}


def api_project_features(project_name: str) -> dict:
    proj_dir = _resolve_safe_project(project_name)
    if not proj_dir:
        return {"ok": False, "error": f"Unknown project: {project_name}"}
    return _load_project_feature_bundle(project_name, proj_dir)


def _fast_project_overview_sig(proj_dir: Path) -> str:
    parts = []
    for rel in (
        ".git/HEAD",
        ".git/index",
        "app/.git/HEAD",
        "app/.git/index",
        "project-os/verification/feature-index.json",
        "project-os/current-state.md",
    ):
        p = proj_dir / rel
        try:
            st = p.stat()
            parts.append(f"{rel}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            pass
    return "|".join(parts)


def api_project_overview(project_name: str, force: bool = False) -> dict:
    proj_dir = _resolve_safe_project(project_name)
    if not proj_dir:
        return {"ok": False, "error": f"Unknown project: {project_name}"}
    sig = _fast_project_overview_sig(proj_dir)
    if not force:
        now = time.monotonic()
        with _PROJECT_OVERVIEW_CACHE_LOCK:
            hit = _PROJECT_OVERVIEW_CACHE.get(project_name)
            if hit and (now - hit[0]) < _PROJECT_OVERVIEW_TTL and hit[1] == sig:
                return hit[2]
    proj_meta = factory_health.evaluate_project(SF_ROOT, proj_dir, include_disk=False)
    proj_meta = dict(proj_meta)
    proj_meta["size"] = disk_size(proj_dir, async_if_slow=True)
    feat_payload = _load_project_feature_bundle(project_name, proj_dir)
    result = project_scanner.scan_project_overview(
        project_name=project_name,
        proj_dir=proj_dir,
        proj_meta=proj_meta,
        feat_payload=feat_payload,
        force=force,
    )
    with _PROJECT_OVERVIEW_CACHE_LOCK:
        _PROJECT_OVERVIEW_CACHE[project_name] = (time.monotonic(), sig, result)
        if len(_PROJECT_OVERVIEW_CACHE) > 32:
            oldest = next(iter(_PROJECT_OVERVIEW_CACHE))
            _PROJECT_OVERVIEW_CACHE.pop(oldest, None)
    return result


def api_update_feature_review(project_name: str, feature_id: str, body: dict) -> dict:
    proj_dir = _resolve_safe_project(project_name)
    if not proj_dir:
        return {"ok": False, "error": f"Unknown project: {project_name}"}
    if not FEATURE_ID_RE.match(feature_id):
        return {"ok": False, "error": "Invalid feature ID"}

    spec_path = proj_dir / "project-os/verification/features" / f"{feature_id}.json"
    if not spec_path.is_file():
        return {"ok": False, "error": f"Feature spec not found: {feature_id}"}

    with FEATURES_LOCK:
        try:
            spec = json.loads(spec_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return {"ok": False, "error": f"Invalid spec: {exc}"}

        review = _load_or_default_review(proj_dir, spec)
        action = str(body.get("action") or "").strip()
        now = _utc_now_iso()
        node_ids = {n["id"] for n in (spec.get("flow") or []) if isinstance(n, dict) and n.get("id")}
        scenario_ids = {s["id"] for s in (spec.get("scenarios") or []) if isinstance(s, dict) and s.get("id")}

        if action == "set_human_status":
            status = str(body.get("status") or "").strip()
            if status not in ("pending", "approved", "needs_fix", "deferred"):
                return {"ok": False, "error": "Invalid human review status"}
            prev = review["humanReview"].get("status")
            review["humanReview"]["status"] = status
            review["humanReview"]["reviewedAt"] = now if status != "pending" else None
            reason = str(body.get("reason") or "").strip()
            summary = f"Human status: {prev} → {status}" + (f" ({reason})" if reason else "")
            review["history"].append({"timestamp": now, "actor": "human", "action": "status_change", "summary": summary})

        elif action == "add_note":
            target_type = str(body.get("targetType") or "feature").strip()
            target_id = str(body.get("targetId") or feature_id).strip()
            severity = str(body.get("severity") or "major").strip()
            text = str(body.get("text") or "").strip()
            if target_type not in ("feature", "node", "scenario"):
                return {"ok": False, "error": "Invalid targetType"}
            if target_type == "feature":
                target_id = feature_id
            elif target_type == "node" and target_id not in node_ids:
                return {"ok": False, "error": f"Unknown flow node: {target_id}"}
            elif target_type == "scenario" and target_id not in scenario_ids:
                return {"ok": False, "error": f"Unknown scenario: {target_id}"}
            if severity not in ("blocker", "major", "minor", "idea"):
                return {"ok": False, "error": "Invalid severity"}
            if not text:
                return {"ok": False, "error": "Note text is required"}
            note_id = f"n-{int(time.time())}-{secrets.token_hex(3)}"
            note = {
                "id": note_id,
                "targetType": target_type,
                "targetId": target_id,
                "severity": severity,
                "text": text,
                "status": "open",
                "createdAt": now,
                "resolvedAt": None,
            }
            review["humanReview"]["notes"].append(note)
            if body.get("markNeedsFix") or severity == "blocker":
                review["humanReview"]["status"] = "needs_fix"
                review["humanReview"]["reviewedAt"] = now
            review["history"].append({
                "timestamp": now,
                "actor": "human",
                "action": "note_added",
                "summary": f"[{severity}] on {target_type}:{target_id} — {text[:120]}",
            })

        elif action == "toggle_note":
            note_id = str(body.get("noteId") or "").strip()
            target_note = next((n for n in review["humanReview"]["notes"] if n.get("id") == note_id), None)
            if not target_note:
                return {"ok": False, "error": "Note not found"}
            new_status = "resolved" if target_note.get("status") == "open" else "open"
            target_note["status"] = new_status
            target_note["resolvedAt"] = now if new_status == "resolved" else None
            review["history"].append({
                "timestamp": now,
                "actor": "human",
                "action": f"note_{new_status}",
                "summary": f"Marked note {note_id} ({target_note['targetType']}:{target_note['targetId']}) as {new_status}",
            })

        elif action == "delete_note":
            note_id = str(body.get("noteId") or "").strip()
            before = len(review["humanReview"]["notes"])
            review["humanReview"]["notes"] = [n for n in review["humanReview"]["notes"] if n.get("id") != note_id]
            if len(review["humanReview"]["notes"]) == before:
                return {"ok": False, "error": "Note not found"}
            review["history"].append({
                "timestamp": now,
                "actor": "human",
                "action": "note_deleted",
                "summary": f"Deleted note {note_id}",
            })

        elif action == "record_agent_review":
            ar_in = body.get("agentReview")
            if not isinstance(ar_in, dict):
                return {"ok": False, "error": "agentReview payload required"}
            status = str(ar_in.get("status") or "not_run")
            if status not in ("not_run", "passed", "needs_fix", "blocked"):
                return {"ok": False, "error": "Invalid agentReview.status"}
            raw_gates = ar_in.get("gates")
            if raw_gates is not None and not isinstance(raw_gates, dict):
                return {"ok": False, "error": "agentReview.gates must be an object"}
            gates = raw_gates or {}
            h1 = gates.get("h1DeterministicPass")
            h2 = gates.get("h2SecurityInvariants")
            h3 = gates.get("h3SourceIntegrity")
            if status == "passed" and not (h1 is True and h2 is True and h3 is True):
                return {"ok": False, "error": "Hard gate violation: agentReview cannot pass unless H1, H2, and H3 all pass"}
            raw_breakdown = ar_in.get("breakdown")
            if raw_breakdown is not None and not isinstance(raw_breakdown, dict):
                return {"ok": False, "error": "agentReview.breakdown must be an object"}
            breakdown_in = raw_breakdown or {}
            breakdown = {}
            computed_total = 0.0
            has_any_pillar = False
            for pillar, max_pts in FEATURE_PILLARS.items():
                raw = breakdown_in.get(pillar)
                val = raw.get("score") if isinstance(raw, dict) else raw
                if val is not None:
                    if isinstance(val, bool):
                        return {"ok": False, "error": f"Invalid score for pillar {pillar}"}
                    try:
                        val = float(val)
                    except (TypeError, ValueError):
                        return {"ok": False, "error": f"Invalid score for pillar {pillar}"}
                    if not math.isfinite(val) or val < 0 or val > max_pts:
                        return {"ok": False, "error": f"Pillar {pillar} score out of range 0..{max_pts}"}
                    computed_total += val
                    has_any_pillar = True
                breakdown[pillar] = {"score": val, "max": max_pts}
            score = ar_in.get("score")
            if score is None and has_any_pillar:
                score = round(computed_total, 1)
            if score is not None:
                if isinstance(score, bool):
                    return {"ok": False, "error": "Score must be 0..100"}
                try:
                    score_f = float(score)
                except (TypeError, ValueError):
                    return {"ok": False, "error": "Score must be 0..100"}
                if not math.isfinite(score_f) or score_f < 0 or score_f > 100:
                    return {"ok": False, "error": "Score must be 0..100"}
                score = score_f
            bench_status = str(ar_in.get("benchmarkStatus") or review["agentReview"].get("benchmarkStatus") or "none")
            if bench_status not in ("none", "aligned", "diverged", "stale"):
                return {"ok": False, "error": "Invalid benchmarkStatus"}
            raw_findings = ar_in.get("findings")
            findings = list(raw_findings) if isinstance(raw_findings, list) else []
            review["agentReview"] = {
                "status": status,
                "score": score,
                "maxScore": 100,
                "gates": {
                    "h1DeterministicPass": h1 if isinstance(h1, bool) else None,
                    "h2SecurityInvariants": h2 if isinstance(h2, bool) else None,
                    "h3SourceIntegrity": h3 if isinstance(h3, bool) else None,
                },
                "breakdown": breakdown,
                "benchmarkStatus": bench_status,
                "sourceHash": ar_in.get("sourceHash"),
                "lastRunAt": now,
                "summary": str(ar_in.get("summary") or "").strip(),
                "findings": findings,
            }
            review["history"].append({
                "timestamp": now,
                "actor": "agent",
                "action": "agent_review",
                "summary": f"Agent review {status} (score: {score if score is not None else '—'}/100) — {review['agentReview']['summary'][:120]}",
            })

        elif action == "override_agent_review":
            reason = str(body.get("reason") or "").strip()
            if not reason:
                return {"ok": False, "error": "Override reason is required (learning signal)"}
            review["humanReview"]["status"] = "needs_fix"
            review["humanReview"]["reviewedAt"] = now
            note_id = f"n-{int(time.time())}-{secrets.token_hex(3)}"
            review["humanReview"]["notes"].append({
                "id": note_id,
                "targetType": "feature",
                "targetId": feature_id,
                "severity": "major",
                "text": f"[Override Agent Review] {reason}",
                "status": "open",
                "createdAt": now,
                "resolvedAt": None,
            })
            review["history"].append({
                "timestamp": now,
                "actor": "human",
                "action": "override_agent_review",
                "summary": f"Human disagreed with agent review: {reason[:160]}",
            })

        else:
            return {"ok": False, "error": f"Unknown review action: {action}"}

        _save_review_record(proj_dir, feature_id, review)
        return {"ok": True, "review": review}


def api_update_feature_benchmark(project_name: str, feature_id: str, body: dict) -> dict:
    proj_dir = _resolve_safe_project(project_name)
    if not proj_dir:
        return {"ok": False, "error": f"Unknown project: {project_name}"}
    if not FEATURE_ID_RE.match(feature_id):
        return {"ok": False, "error": "Invalid feature ID"}

    spec_path = proj_dir / "project-os/verification/features" / f"{feature_id}.json"
    if not spec_path.is_file():
        return {"ok": False, "error": f"Feature spec not found: {feature_id}"}

    with FEATURES_LOCK:
        try:
            spec = json.loads(spec_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return {"ok": False, "error": f"Invalid spec: {exc}"}

        now = _utc_now_iso()
        review = _load_or_default_review(proj_dir, spec)

        if body.get("clear") is True:
            spec.pop("benchmark", None)
            _atomic_write_text(spec_path, json.dumps(spec, indent=2, ensure_ascii=False) + "\n")
            review["reviewMode"] = "human_first"
            review["agentReview"]["benchmarkStatus"] = "none"
            review["history"].append({
                "timestamp": now,
                "actor": "human",
                "action": "benchmark_cleared",
                "summary": "Removed benchmark link; switched reviewMode to human_first",
            })
            _save_review_record(proj_dir, feature_id, review)
            return {"ok": True, "spec": spec, "review": review, "benchmark_health": _analyze_benchmark_health(None)}

        name = str(body.get("name") or "").strip()
        url = str(body.get("url") or "").strip()
        auto_review = bool(body.get("autoReview", True))
        captured_at = str(body.get("capturedAt") or now[:10]).strip()
        try:
            max_age_days = int(body.get("maxAgeDays") or 90)
        except (TypeError, ValueError):
            return {"ok": False, "error": "maxAgeDays must be an integer (1-365)"}
        if not name:
            return {"ok": False, "error": "Benchmark name is required"}
        if not _is_valid_http_url(url):
            return {"ok": False, "error": "Benchmark URL must start with http:// or https://"}
        if max_age_days < 1 or max_age_days > 365:
            return {"ok": False, "error": "maxAgeDays must be between 1 and 365"}

        raw_criteria = body.get("parityCriteria") or []
        criteria = []
        seen_cids = set()
        for idx, item in enumerate(raw_criteria):
            if not isinstance(item, dict):
                continue
            cid = str(item.get("id") or "").strip().lower()
            desc = str(item.get("description") or "").strip()
            if not desc:
                continue
            if not cid:
                cid = re.sub(r"[^a-z0-9]+", "-", desc.lower()).strip("-")[:32] or f"crit-{idx + 1}"
                if not cid[0].isalpha():
                    cid = f"c-{cid}"
            if not CRITERION_ID_RE.match(cid):
                return {"ok": False, "error": f"Invalid criterion id: {cid}"}
            if cid in seen_cids:
                return {"ok": False, "error": f"Duplicate criterion id: {cid}"}
            seen_cids.add(cid)
            criteria.append({"id": cid, "description": desc})

        raw_deltas = body.get("intentionalDeltas") or []
        deltas = []
        for item in raw_deltas:
            if not isinstance(item, dict):
                continue
            crit = str(item.get("criterion") or "").strip()
            reason = str(item.get("reason") or "").strip()
            if not crit and not reason:
                continue
            if not crit or not reason:
                return {"ok": False, "error": "Every intentionalDelta requires both criterion and non-empty reason"}
            deltas.append({
                "criterion": crit,
                "reason": reason,
                "reviewedAt": str(item.get("reviewedAt") or now[:10]).strip(),
            })

        existing_captures = (spec.get("benchmark") or {}).get("captures") or []
        raw_captures = body.get("captures") if isinstance(body.get("captures"), list) else existing_captures
        captures = []
        for cap in raw_captures:
            if not isinstance(cap, dict):
                continue
            cpath = str(cap.get("path") or "").strip()
            clabel = str(cap.get("label") or "").strip()
            if not cpath or not clabel:
                continue
            if not cpath.startswith("project-os/verification/") or ".." in cpath or not (proj_dir / cpath).is_file():
                return {"ok": False, "error": f"Capture file not found under project-os/verification/: {cpath}"}
            captures.append({"path": cpath, "label": clabel})

        benchmark = {
            "name": name,
            "url": url,
            "autoReview": auto_review,
            "capturedAt": captured_at,
            "maxAgeDays": max_age_days,
            "captures": captures,
            "parityCriteria": criteria,
            "intentionalDeltas": deltas,
        }
        spec["benchmark"] = benchmark
        _atomic_write_text(spec_path, json.dumps(spec, indent=2, ensure_ascii=False) + "\n")

        health = _analyze_benchmark_health(benchmark)
        review["reviewMode"] = "benchmark_auto" if auto_review else "human_first"
        if health["stale"]:
            review["agentReview"]["benchmarkStatus"] = "stale"
        elif health["divergenceWarning"]:
            review["agentReview"]["benchmarkStatus"] = "diverged"
        else:
            review["agentReview"]["benchmarkStatus"] = "aligned"
        review["history"].append({
            "timestamp": now,
            "actor": "human",
            "action": "benchmark_updated",
            "summary": f"Linked benchmark '{name}' ({url}) · autoReview={auto_review} · {len(criteria)} criteria, {len(deltas)} deltas",
        })
        _save_review_record(proj_dir, feature_id, review)
        return {"ok": True, "spec": spec, "review": review, "benchmark_health": health}


# ── HTTP Handler ───────────────────────────────────────────

class DashboardHandler(SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    _control_plane_override: ControlPlaneRuntime | None = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(SF_ROOT / "dashboard"), **kwargs)

    def handle_one_request(self):
        # HTTP/1.1 keep-alive reuses the same handler instance across requests; never leak auth state.
        self._auth_ctx_cache = None
        try:
            super().handle_one_request()
        finally:
            self._auth_ctx_cache = None

    def finish(self):
        try:
            super().finish()
        finally:
            cp = self._control_plane_override or _CONTROL_PLANE
            if cp is not None:
                try:
                    cp.db._discard_local_conn()
                except Exception:
                    pass

    def _cp(self) -> ControlPlaneRuntime:
        if self._control_plane_override is not None:
            return self._control_plane_override
        return get_control_plane()

    def _peer_ip(self) -> str:
        return self.client_address[0] if self.client_address else "unknown"

    def _is_trusted_local_proxy(self) -> bool:
        return self._peer_ip() in ("127.0.0.1", "::1")

    def _is_trusted_forward_proxy(self) -> bool:
        """Only trust CF-Connecting-IP / X-Forwarded-For when peer is loopback AND
        SF_TRUST_PROXY=1 is explicitly enabled (plus optional SF_PROXY_SHARED_SECRET)."""
        if not self._is_trusted_local_proxy():
            return False
        if (os.environ.get("SF_TRUST_PROXY") or "0").strip().lower() not in ("1", "true", "yes"):
            return False
        shared = (os.environ.get("SF_PROXY_SHARED_SECRET") or "").strip()
        if shared:
            supplied = (self.headers.get("X-SF-Proxy-Secret") or "").strip()
            if not supplied or not hmac.compare_digest(supplied, shared):
                return False
        return True

    def _client_ip(self) -> str:
        """For logging & rate limiting ONLY — NEVER used for Authentication or Authorization."""
        if self._is_trusted_forward_proxy():
            cf_ip = (self.headers.get("CF-Connecting-IP") or "").strip()
            if cf_ip:
                return cf_ip
            xff = self.headers.get("X-Forwarded-For")
            if xff:
                trusted_proxies = {"127.0.0.1", "::1"}
                parts = [p.strip() for p in xff.split(",") if p.strip()]
                for ip in reversed(parts):
                    if ip not in trusted_proxies:
                        return ip
                if parts:
                    return parts[-1]
        return self._peer_ip()

    def _is_https_request(self) -> bool:
        return self._is_trusted_local_proxy() and (
            (self.headers.get("X-Forwarded-Proto") or "").lower() == "https"
        )

    @staticmethod
    def _parse_host_hostname(raw_host: str) -> str:
        h = (raw_host or "").strip().lower()
        if not h or any(ch in h for ch in (" ", "\t", "/", "\\", "@", "\r", "\n")):
            return ""
        if h.startswith("["):
            end = h.find("]")
            if end < 0:
                return ""
            rest = h[end + 1:]
            if rest and not re.fullmatch(r":\d{1,5}", rest):
                return ""
            return h[1:end]
        if ":" in h:
            name, port_s = h.rsplit(":", 1)
            if not re.fullmatch(r"\d{1,5}", port_s):
                return ""
            return name
        return h

    def _allowed_hosts(self) -> set[str]:
        hosts = {"127.0.0.1", "localhost", "::1"}
        ts_host = (os.environ.get("SF_TAILSCALE_HOST") or "").strip().lower()
        if ts_host:
            parsed_ts = self._parse_host_hostname(ts_host)
            if parsed_ts:
                hosts.add(parsed_ts)
        raw_extra = os.environ.get("SF_DASHBOARD_ORIGIN", "").strip()
        for item in raw_extra.split(","):
            val = item.strip().rstrip("/")
            if not val or val == "*":
                continue
            try:
                p = urlparse(val)
                if p.hostname:
                    hosts.add(p.hostname.lower())
            except ValueError:
                continue
        return hosts

    def _validate_host_header(self) -> bool:
        """Enforce exact Host header allowlist on ALL HTTP methods (anti-DNS-rebinding)."""
        raw_host = (self.headers.get("Host") or "").strip()
        if not raw_host:
            if self._is_trusted_local_proxy():
                return True
            self._json_response({"ok": False, "error": "Misdirected Request: missing Host header"}, status=421)
            return False
        hostname = self._parse_host_hostname(raw_host)
        if not hostname or hostname not in self._allowed_hosts():
            self._json_response({"ok": False, "error": "Misdirected Request: disallowed Host header"}, status=421)
            return False
        return True

    def _allowed_origins(self) -> set[str]:
        origins = {
            f"http://127.0.0.1:{PORT}",
            f"http://localhost:{PORT}",
            f"https://127.0.0.1:{PORT}",
            f"https://localhost:{PORT}",
        }
        host_hdr = (self.headers.get("Host") or "").strip().lower()
        parsed_host = self._parse_host_hostname(host_hdr)
        if host_hdr and parsed_host in self._allowed_hosts():
            origins.add(f"http://{host_hdr}")
            origins.add(f"https://{host_hdr}")
        ts_host = (os.environ.get("SF_TAILSCALE_HOST") or "").strip().lower()
        if ts_host:
            parsed_ts = self._parse_host_hostname(ts_host)
            if parsed_ts:
                origins.add(f"http://{parsed_ts}")
                origins.add(f"https://{parsed_ts}")
                origins.add(f"http://{parsed_ts}:{PORT}")
                origins.add(f"https://{parsed_ts}:{PORT}")
        raw_extra = os.environ.get("SF_DASHBOARD_ORIGIN", "").strip()
        for item in raw_extra.split(","):
            val = item.strip().rstrip("/")
            if val and val != "*":
                origins.add(val)
        return origins

    def _dashboard_csp_header(self) -> str:
        pub_domain = (os.environ.get("SF_PREVIEW_PUBLIC_DOMAIN") or "preview.mexxai.com").strip().lower()
        frame_srcs = [
            "'self'",
            f"http://*.localhost:{PREVIEW_PORT}",
            f"http://localhost:{PREVIEW_PORT}",
        ]
        if pub_domain and re.fullmatch(r"[a-z0-9.-]+", pub_domain):
            frame_srcs.append(f"https://*.{pub_domain}")
        return (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; "
            "font-src 'self' data:; "
            "connect-src 'self'; "
            f"frame-src {' '.join(frame_srcs)}; "
            "object-src 'none'; "
            "base-uri 'self'; "
            "form-action 'self'; "
            "frame-ancestors 'none'"
        )

    def _sent_headers_set(self) -> set[str]:
        names = set(getattr(self, "_sent_header_names", set()) or ())
        buf = getattr(self, "_headers_buffer", None)
        if isinstance(buf, list):
            for raw in buf:
                try:
                    line = raw.decode("latin-1") if isinstance(raw, (bytes, bytearray)) else str(raw)
                except Exception:
                    continue
                if ":" in line:
                    names.add(line.split(":", 1)[0].strip().lower())
        return names

    def _inject_security_headers(self) -> None:
        if getattr(self, "_sec_headers_injected", False):
            return
        self._sec_headers_injected = True
        existing = self._sent_headers_set()
        defaults = [
            ("X-Frame-Options", "DENY"),
            ("X-Content-Type-Options", "nosniff"),
            ("Referrer-Policy", "no-referrer"),
            ("Permissions-Policy", "camera=(), microphone=(), geolocation=()"),
            ("Content-Security-Policy", self._dashboard_csp_header()),
        ]
        if self._is_https_request():
            defaults.append(("Strict-Transport-Security", "max-age=31536000; includeSubDomains"))
        for k, v in defaults:
            if k.lower() not in existing:
                self.send_header(k, v)

    def send_response(self, code, message=None):
        self._sent_header_names = set()
        self._sec_headers_injected = False
        super().send_response(code, message)

    def send_header(self, keyword, value):
        names = getattr(self, "_sent_header_names", None)
        if names is None:
            names = set()
            self._sent_header_names = names
        names.add(str(keyword).lower())
        super().send_header(keyword, value)

    def end_headers(self):
        self._inject_security_headers()
        super().end_headers()

    def _validate_csrf(self, *, require_custom_header: bool = False) -> tuple[bool, str]:
        """Enforce exact Origin allowlist, Sec-Fetch-Site, and optional X-SF-Requested-With header (AC-17)."""
        origin = (self.headers.get("Origin") or "").strip().rstrip("/")
        if origin and origin not in self._allowed_origins():
            return False, f"CSRF blocked: disallowed Origin ({origin})"
        sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs == "cross-site":
            return False, "CSRF blocked: cross-site request denied"
        if require_custom_header:
            hdr = (self.headers.get("X-SF-Requested-With") or "").strip()
            if hdr != "SoftwareFactory":
                return False, "CSRF blocked: missing X-SF-Requested-With header"
        return True, ""

    def _extract_session_cookie(self) -> str:
        cookie_hdr = self.headers.get("Cookie", "")
        if not cookie_hdr:
            return ""
        cookie = SimpleCookie()
        try:
            cookie.load(cookie_hdr)
        except Exception:
            return ""
        morsel = cookie.get(SESSION_COOKIE_NAME)
        return str(morsel.value or "").strip() if morsel else ""

    def _authenticate_request(self) -> dict[str, Any]:
        """Dual authentication (P1.4): scoped Bearer token OR HttpOnly v3 `sf_session` cookie."""
        cached = getattr(self, "_auth_ctx_cache", None)
        if cached is not None:
            return cached

        auth_hdr = (self.headers.get("Authorization") or "").strip()
        if auth_hdr:
            if auth_hdr.lower().startswith("bearer "):
                raw_tok = auth_hdr[7:].strip()
                tok_info = auth_store.verify_bearer_token(raw_tok)
                if tok_info:
                    ctx = {
                        "authenticated": True,
                        "method": "bearer",
                        "scopes": tok_info["scopes"],
                        "principal": f"token:{tok_info['id']}",
                        "token_info": tok_info,
                        "jti": "",
                        "exp": 0,
                        "unconfigured": False,
                    }
                    self._auth_ctx_cache = ctx
                    return ctx
            ctx = {
                "authenticated": False,
                "method": "bearer_invalid",
                "scopes": frozenset(),
                "principal": "",
                "jti": "",
                "exp": 0,
                "unconfigured": False,
            }
            self._auth_ctx_cache = ctx
            return ctx

        credential, secret = _load_auth_config()
        if credential == auth_store.AUTH_UNCONFIGURED_SENTINEL:
            ctx = {
                "authenticated": False,
                "method": "none",
                "scopes": frozenset(),
                "principal": "",
                "jti": "",
                "exp": 0,
                "unconfigured": True,
            }
            self._auth_ctx_cache = ctx
            return ctx

        if not credential:
            # Reachable ONLY when explicitly mocked to ("", ...) in local unit tests.
            # Refuse fail-open if bound non-locally or forwarding headers are present.
            has_fwd = bool(
                (self.headers.get("CF-Connecting-IP") or "").strip()
                or (self.headers.get("X-Forwarded-For") or "").strip()
            )
            if BIND_HOST not in ("127.0.0.1", "::1", "localhost") or has_fwd:
                ctx = {
                    "authenticated": False,
                    "method": "none",
                    "scopes": frozenset(),
                    "principal": "",
                    "jti": "",
                    "exp": 0,
                    "unconfigured": True,
                }
            else:
                ctx = {
                    "authenticated": True,
                    "method": "test_bypass",
                    "scopes": frozenset({"admin"}),
                    "principal": "test",
                    "jti": "",
                    "exp": 0,
                    "unconfigured": False,
                }
            self._auth_ctx_cache = ctx
            return ctx

        tok = self._extract_session_cookie()
        if tok and _verify_session_token(tok, secret, password=credential):
            parsed = _parse_session_token(tok)
            ctx = {
                "authenticated": True,
                "method": "cookie",
                "scopes": frozenset({"admin"}),
                "principal": "browser",
                "jti": parsed[2] if parsed else "",
                "exp": parsed[1] if parsed else 0,
                "unconfigured": False,
            }
        else:
            ctx = {
                "authenticated": False,
                "method": "none",
                "scopes": frozenset(),
                "principal": "",
                "jti": "",
                "exp": 0,
                "unconfigured": False,
            }
        self._auth_ctx_cache = ctx
        return ctx

    def _is_authenticated(self) -> bool:
        return bool(self._authenticate_request().get("authenticated"))

    def _check_bearer_scope(self, method: str, path: str) -> bool:
        ctx = self._authenticate_request()
        if ctx.get("method") != "bearer":
            return True
        allowed, req_scope = auth_store.bearer_scope_allows(ctx.get("scopes") or frozenset(), method, path)
        if not allowed:
            self._json_response(
                {"ok": False, "error": f"Forbidden: insufficient Bearer token scope (requires '{req_scope}')"},
                status=403,
            )
            return False
        return True

    def _is_preview_iframe_request(self) -> bool:
        sfd = (self.headers.get("Sec-Fetch-Dest") or "").strip().lower()
        if sfd == "iframe":
            return True
        referer = (self.headers.get("Referer") or "").strip()
        if referer:
            try:
                ref_path = urlparse(referer).path or ""
                if ref_path.startswith("/api/preview-proxy/"):
                    return True
            except Exception:
                pass
        return False

    def _accepts_gzip(self) -> bool:
        return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

    def _resolve_gmail_oauth_redirect_uri(self, requested: str = "") -> tuple[str, str]:
        """Resolve and validate the trusted Google OAuth2 callback URI for this Dashboard origin."""
        allowed = self._allowed_origins()
        cb_path = "/api/tools/gmail/oauth/callback"
        req_str = str(requested or "").strip()
        if req_str:
            parsed = urlparse(req_str)
            req_origin = f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
            if parsed.path != cb_path or parsed.query or parsed.fragment or req_origin not in allowed:
                return "", f"Disallowed redirect_uri origin ({req_origin or req_str})"
            return f"{req_origin}{cb_path}", ""

        origin_hdr = (self.headers.get("Origin") or "").strip().rstrip("/")
        if origin_hdr and origin_hdr in allowed:
            return f"{origin_hdr}{cb_path}", ""

        host_hdr = (self.headers.get("Host") or "").strip().lower()
        if host_hdr:
            scheme = "https" if self._is_https_request() else "http"
            cand = f"{scheme}://{host_hdr}"
            if cand in allowed:
                return f"{cand}{cb_path}", ""

        raw_extra = os.environ.get("SF_DASHBOARD_ORIGIN", "").strip()
        for item in raw_extra.split(","):
            val = item.strip().rstrip("/")
            if val and val in allowed:
                return f"{val}{cb_path}", ""

        return f"http://localhost:{PORT}{cb_path}", ""

    def _render_gmail_oauth_callback_html(self, res: dict[str, Any]) -> str:
        ok = bool(res.get("ok"))
        email_addr = str(res.get("email") or "")
        label = str(res.get("label") or email_addr or "Gmail")
        allow_send = bool(res.get("allow_send"))
        ws_granted = bool(res.get("workspace_scopes_granted"))
        allow_ws_write = bool(res.get("allow_workspace_write"))
        err = str(res.get("error") or "")
        warn = str(res.get("gmail_api_warning") or "")
        event_payload = {
            "type": "sf_gmail_oauth_result",
            "ok": ok,
            "email": email_addr,
            "profile_id": str(res.get("profile_id") or ""),
            "label": label,
            "allow_send": allow_send,
            "workspace_scopes_granted": ws_granted,
            "allow_workspace_write": allow_ws_write,
            "is_new": bool(res.get("is_new", False)),
            "error": err,
            "ts": int(time.time() * 1000),
        }
        safe_json = (
            json.dumps(event_payload, ensure_ascii=False)
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026")
        )
        title = ("Đã kết nối Google (Gmail + Workspace)!" if ws_granted else "Đã kết nối Gmail!") if ok else "Kết nối Google OAuth thất bại"
        accent = "#3fb950" if ok else "#f85149"
        icon = "✓" if ok else "✕"
        ws_bit = (
            f" · Google Workspace (Drive/Docs/Sheets/Slides/Calendar): {'Đọc &amp; Ghi' if allow_ws_write else 'Chỉ đọc'}"
            if ws_granted
            else ""
        )
        body_msg = (
            f"Tài khoản <strong>{html_lib.escape(email_addr)}</strong> đã được lưu an toàn vào SoftwareFactory Vault "
            f"({'Cho phép đọc &amp; gửi mail' if allow_send else 'Chế độ Chỉ đọc + Soạn nháp'}{ws_bit})."
            if ok
            else html_lib.escape(err or "Không thể hoàn tất Google OAuth.")
        )
        warn_html = (
            f'<div style="margin-top:10px;padding:10px;border-radius:8px;background:rgba(210,153,34,0.14);border:1px solid rgba(210,153,34,0.35);font-size:12.5px;color:#e3b341">'
            f'Lưu ý Gmail API: {html_lib.escape(warn)}</div>'
            if (ok and warn)
            else ""
        )
        return f"""<!doctype html>
<html lang="vi">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{html_lib.escape(title)} · SoftwareFactory</title>
  <style>
    body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0d1117;color:#e6edf3;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;padding:20px;box-sizing:border-box}}
    .card{{max-width:440px;width:100%;background:#161b22;border:1px solid #30363d;border-radius:14px;padding:24px;box-shadow:0 12px 32px rgba(0,0,0,.45);text-align:center}}
    .badge{{width:48px;height:48px;margin:0 auto 14px;border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:24px;font-weight:700;background:rgba(255,255,255,.06);border:2px solid {accent};color:{accent}}}
    h1{{margin:0 0 10px;font-size:18px}}
    p{{margin:0;font-size:13.5px;line-height:1.55;color:#8b949e}}
    strong{{color:#e6edf3}}
    .actions{{margin-top:18px;display:flex;justify-content:center;gap:10px}}
    a,button{{display:inline-flex;align-items:center;gap:6px;padding:8px 14px;border-radius:8px;border:1px solid #30363d;background:#21262d;color:#e6edf3;text-decoration:none;font-size:13px;font-weight:500;cursor:pointer}}
    .primary{{background:#238636;border-color:#2ea043;color:#fff}}
  </style>
</head>
<body>
  <div class="card">
    <div class="badge">{icon}</div>
    <h1>{html_lib.escape(title)}</h1>
    <p>{body_msg}</p>
    {warn_html}
    <div class="actions">
      <a href="/tools" class="primary">← Quay lại Tools &amp; MCP</a>
      <button type="button" onclick="window.close()">Đóng cửa sổ</button>
    </div>
  </div>
  <script>
    (function() {{
      var payload = {safe_json};
      try {{ localStorage.setItem('sf_gmail_oauth_event', JSON.stringify(payload)); }} catch (_) {{}}
      try {{
        if (window.opener && !window.opener.closed) {{
          window.opener.postMessage(payload, window.location.origin);
        }}
      }} catch (_) {{}}
      if (payload.ok && window.opener) {{
        setTimeout(function() {{ try {{ window.close(); }} catch (_) {{}} }}, 1200);
      }}
    }})();
  </script>
</body>
</html>"""

    def _send_html(self, html: str, status: int = 200):
        body = html.encode("utf-8")
        use_gzip = len(body) >= 1024 and self._accepts_gzip()
        payload = gzip.compress(body, compresslevel=4) if use_gzip else body
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self._inject_security_headers()
        self.end_headers()
        self.wfile.write(payload)

    def _redirect(self, location: str):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self._inject_security_headers()
        self.end_headers()

    @staticmethod
    def _load_static_asset_entry(target: Path) -> tuple[bytes, bytes | None, str, str] | None:
        try:
            st = target.stat()
        except OSError:
            return None
        key = str(target)
        with _STATIC_CACHE_LOCK:
            cached = _STATIC_ASSET_CACHE.get(key)
            if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                return cached[2], cached[3], cached[4], cached[5]
        try:
            raw = target.read_bytes()
        except OSError:
            return None
        ext = target.suffix.lower()
        ctype = (
            "text/html; charset=utf-8" if ext == ".html"
            else "application/javascript; charset=utf-8" if ext in (".js", ".mjs")
            else "text/css; charset=utf-8" if ext == ".css"
            else "image/svg+xml" if ext == ".svg"
            else (mimetypes.guess_type(str(target))[0] or "application/octet-stream")
        )
        gz = gzip.compress(raw, compresslevel=6) if (ext in _COMPRESSIBLE_EXTS and len(raw) >= 512) else None
        etag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
        with _STATIC_CACHE_LOCK:
            _STATIC_ASSET_CACHE[key] = (st.st_mtime_ns, st.st_size, raw, gz, etag, ctype)
            if len(_STATIC_ASSET_CACHE) > 256:
                _STATIC_ASSET_CACHE.pop(next(iter(_STATIC_ASSET_CACHE)), None)
        return raw, gz, etag, ctype

    def _serve_static_file(self, target: Path, *, head_only: bool = False, cache_control: str = "no-cache") -> None:
        entry = self._load_static_asset_entry(target)
        if entry is None:
            self.send_error(404)
            return
        raw, gz, etag, ctype = entry
        inm = (self.headers.get("If-None-Match") or "").strip()
        if inm and (inm == etag or etag in [t.strip() for t in inm.split(",")]):
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache_control)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        use_gzip = gz is not None and self._accepts_gzip()
        payload = gz if use_gzip else raw
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        if gz is not None:
            self.send_header("Vary", "Accept-Encoding")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self._inject_security_headers()
        self.end_headers()
        if not head_only:
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def _reject_legacy_preview_proxy_if_matched(self, parsed) -> bool:
        """Same-origin `/api/preview-proxy/*` is permanently removed from Dashboard :3456 (P1.2)."""
        if parsed.path.startswith("/api/preview-proxy/"):
            self._json_response(
                {
                    "ok": False,
                    "error": (
                        "Same-origin /api/preview-proxy/* has been removed for origin isolation (P1.2). "
                        "Use POST /api/preview/ticket to obtain an isolated preview origin ticket."
                    ),
                },
                status=410,
            )
            return True
        return False

    def _current_dashboard_origin(self) -> str:
        origin_hdr = (self.headers.get("Origin") or "").strip()
        if origin_hdr:
            norm = preview_browser._normalize_origin(origin_hdr)
            if norm:
                return norm
        host_hdr = (self.headers.get("Host") or f"127.0.0.1:{PORT}").strip()
        scheme = "https" if self._is_https_request() else "http"
        return preview_browser._normalize_origin(f"{scheme}://{host_hdr}") or f"http://127.0.0.1:{PORT}"

    def _caller_session_owner_id(self) -> str:
        raw_ck = self.headers.get("Cookie") or ""
        tok = ""
        if raw_ck:
            try:
                c = SimpleCookie()
                c.load(raw_ck)
                if SESSION_COOKIE_NAME in c:
                    tok = str(c[SESSION_COOKIE_NAME].value or "").strip()
            except Exception:
                tok = ""
        if tok:
            return "sess_" + hashlib.sha256(tok.encode("utf-8")).hexdigest()[:12]
        auth_hdr = (self.headers.get("Authorization") or "").strip()
        if auth_hdr:
            return "tok_" + hashlib.sha256(auth_hdr.encode("utf-8")).hexdigest()[:12]
        client_id = (self.headers.get("X-SF-Client-Id") or "").strip()[:32]
        if client_id:
            return f"cli_{client_id}"
        return f"ip_{self._client_ip()}"

    def do_HEAD(self):
        self._auth_ctx_cache = None
        if not self._validate_host_header():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/login":
            if self._is_authenticated():
                self._redirect("/")
            else:
                body = LOGIN_PAGE_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self._inject_security_headers()
                self.end_headers()
            return
        if not self._is_authenticated():
            if path.startswith("/api/"):
                self.send_response(401)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", "0")
                self.send_header("X-Content-Type-Options", "nosniff")
                self._inject_security_headers()
                self.end_headers()
            else:
                self._redirect("/login")
            return
        if not self._check_bearer_scope("HEAD", path):
            return
        if self._reject_legacy_preview_proxy_if_matched(parsed):
            return
        if self._is_spa_route(path):
            index_file = SF_ROOT / "dashboard" / "index.html"
            self._serve_static_file(index_file, head_only=True, cache_control="no-cache")
            return
        static_target = self._resolve_allowed_static_path(path)
        if static_target is not None:
            cc = "public, max-age=31536000, immutable" if ("v=" in (parsed.query or "")) else "public, max-age=60, stale-while-revalidate=300"
            self._serve_static_file(static_target, head_only=True, cache_control=cc)
            return
        self.send_error(403, "Forbidden")

    def do_PUT(self):
        if not self._validate_host_header():
            return
        self._json_response({"ok": False, "error": "Method not allowed"}, status=405)

    def do_PATCH(self):
        if not self._validate_host_header():
            return
        self._json_response({"ok": False, "error": "Method not allowed"}, status=405)

    def do_DELETE(self):
        if not self._validate_host_header():
            return
        self._json_response({"ok": False, "error": "Method not allowed"}, status=405)

    def do_OPTIONS(self):
        if not self._validate_host_header():
            return
        self._json_response({"ok": False, "error": "Method not allowed"}, status=405)

    def do_GET(self):
        self._auth_ctx_cache = None
        if not self._validate_host_header():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

        if path == "/login":
            if self._is_authenticated():
                self._redirect("/")
            else:
                self._send_html(LOGIN_PAGE_HTML)
            return

        if path == "/api/healthz":
            client_ip = str((getattr(self, "client_address", None) or ("",))[0] or "")
            proxy_hdrs = (
                "CF-Connecting-IP",
                "X-Forwarded-For",
                "Forwarded",
                "X-Real-IP",
                "True-Client-IP",
                "Via",
            )
            has_fwd = any((self.headers.get(h) or "").strip() for h in proxy_hdrs)
            provided_tok = (self.headers.get("X-SF-Healthz-Token") or "").strip()
            token_ok = bool(provided_tok) and hmac.compare_digest(provided_tok, _HEALTHZ_TOKEN)
            if client_ip not in ("127.0.0.1", "::1") or has_fwd or not token_ok:
                self._json_response({"ok": False, "error": "Local authenticated healthz token required"}, status=403)
                return
            payload, status_code = api_healthz()
            self._json_response(payload, status=status_code)
            return

        if path == "/api/auth/status":
            credential, _ = _load_auth_config()
            ctx = self._authenticate_request()
            self._json_response({
                "auth_enabled": bool(credential),
                "auth_configured": credential != auth_store.AUTH_UNCONFIGURED_SENTINEL,
                "authenticated": bool(ctx.get("authenticated")),
                "auth_method": ctx.get("method", "none"),
            })
            return

        if not self._is_authenticated():
            if path == "/api/tools/gmail/oauth/callback":
                self._send_html(
                    self._render_gmail_oauth_callback_html({
                        "ok": False,
                        "error": "Phiên đăng nhập Dashboard chưa xác thực hoặc đã hết hạn. Hãy đăng nhập SoftwareFactory rồi thử kết nối Gmail lại.",
                    }),
                    status=401,
                )
            elif path.startswith("/api/"):
                ctx = self._authenticate_request()
                err_msg = (
                    "Dashboard authentication is not configured. Run `sf auth bootstrap` locally."
                    if ctx.get("unconfigured")
                    else "Unauthorized"
                )
                self._json_response({"ok": False, "error": err_msg}, status=401)
            else:
                self._redirect("/login")
            return

        if not self._check_bearer_scope("GET", path):
            return

        if path == "/api/tools/gmail/oauth/callback":
            res = tool_connectors.complete_gmail_oauth_callback(
                state=params.get("state", [""])[0],
                code=params.get("code", [""])[0],
                error=params.get("error", [""])[0],
                error_description=params.get("error_description", [""])[0],
                session_owner_id=self._caller_session_owner_id(),
            )
            self._send_html(self._render_gmail_oauth_callback_html(res), status=200 if res.get("ok") else 400)
            return

        if self._reject_legacy_preview_proxy_if_matched(parsed):
            return

        if path == "/api/preview/ports":
            proj_slug = params.get("project", [""])[0].strip()
            proj_dir = _resolve_safe_project(proj_slug) if proj_slug else None
            ports = preview_browser.discover_local_dev_ports(proj_dir, exclude_ports={PORT})
            extensions = preview_browser.discover_project_extensions(proj_dir, project_slug=proj_slug)
            workspace_extensions = preview_browser.discover_workspace_extensions(SF_ROOT, current_project=proj_slug)
            cdp_stat = preview_browser.get_cdp_manager().status()
            self._json_response({
                "ok": True,
                "project": proj_slug,
                "ports": ports,
                "extensions": extensions,
                "workspace_extensions": workspace_extensions,
                "chrome_available": cdp_stat.get("chrome_available", False),
                "has_pil": cdp_stat.get("has_pil", False),
                "cdp": cdp_stat,
            })
            return
        if path == "/api/preview/bridge-status":
            try:
                req_port = _parse_int_param(params.get("port", ["0"])[0], 0, min_val=1024, max_val=65535, name="port")
            except ValueError as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=400)
                return
            self._json_response({"ok": True, **preview_browser.get_preview_bridge_status(req_port)})
            return
        if path == "/api/preview/cdp/status":
            self._json_response(preview_browser.get_cdp_manager().status())
            return
        if path == "/api/preview/cdp/stream":
            self._serve_cdp_mjpeg_stream()
            return
        if path == "/api/preview/cdp/extensions/view/stream":
            self._serve_cdp_ext_view_stream()
            return
        if path == "/api/preview/cdp/frame":
            sess = preview_browser.get_cdp_manager().get_session()
            if not sess:
                self._json_response({"ok": False, "error": "No active Chrome preview session"}, status=404)
                return
            try:
                quality = _parse_int_param(params.get("quality", ["75"])[0], 75, min_val=1, max_val=100, name="quality")
            except ValueError as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=400)
                return
            try:
                jpeg_bytes, meta = sess.capture_frame_jpeg(quality=quality)
            except Exception as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=500)
                return
            try:
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpeg_bytes)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-SF-Preview-Url", quote(str(meta.get("url") or ""), safe=":/?#[]@!$&'()*+,;=-._~%"))
                self.send_header("X-SF-Preview-Title", quote(str(meta.get("title") or ""), safe=""))
                self.send_header("X-SF-Preview-Width", str(meta.get("width") or 1280))
                self.send_header("X-SF-Preview-Height", str(meta.get("height") or 800))
                self.send_header("X-SF-Preview-Error-Count", str(len(meta.get("console_errors") or [])))
                self.end_headers()
                if jpeg_bytes:
                    self.wfile.write(jpeg_bytes)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return

        srv_mod = sys.modules[__name__]
        if projects_routes.handle_projects_get(self, path, params, srv_mod):
            pass
        elif path == "/api/ai-cli":
            refresh_models = params.get("refresh_models", ["0"])[0] in ("1", "true", "yes")
            include_runs = params.get("include_runs", ["1"])[0] not in ("0", "false", "no")
            self._json_response(cli_adapters.list_adapters(refresh_models=refresh_models, include_runs=include_runs))
        elif path == "/api/tools":
            payload = tool_connectors.list_connectors()
            if isinstance(payload, dict):
                cb_uri, _ = self._resolve_gmail_oauth_redirect_uri("")
                payload["gmail_oauth_redirect_uri"] = cb_uri
                payload["gmail_oauth_local_redirect_uri"] = f"http://localhost:{PORT}/api/tools/gmail/oauth/callback"
                payload["broker"] = mcp_broker.get_broker_status()
            self._json_response(payload)
        elif path == "/api/tools/broker/status":
            self._json_response({"ok": True, **mcp_broker.get_broker_status()})
        elif path == "/api/docker/status":
            force_refresh = params.get("refresh", ["0"])[0] in ("1", "true", "yes")
            self._json_response(api_docker_status(force_refresh=force_refresh))
        elif path == "/api/telegram-agent/status":
            try:
                ag = get_telegram_agent()
                self._json_response({
                    **ag.status(),
                    "preflight": tool_connectors.get_telegram_auto_create_preflight(),
                })
            except StorageGuardError as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=503)
        elif control_plane_routes.handle_control_plane_get(self, path, params, srv_mod):
            pass
        elif chat_routes.handle_chat_get(self, path, params, srv_mod):
            pass
        elif path.startswith("/api/workspace/"):
            rest = path[len("/api/workspace/"):].strip("/")
            parts = [unquote(p) for p in rest.split("/") if p]
            if len(parts) < 2:
                self._json_response({"ok": False, "error": "Invalid workspace path"}, status=400)
                return
            proj_slug = parts[0]
            proj_dir = _resolve_safe_project(proj_slug)
            if not proj_dir:
                self._json_response({"ok": False, "error": f"Unknown project: {proj_slug}"}, status=404)
                return
            sub = "/".join(parts[1:])
            if sub == "tree":
                rel = params.get("path", [""])[0]
                try:
                    depth = _parse_int_param(params.get("depth", ["2"])[0], 2, min_val=1, max_val=10, name="depth")
                except ValueError as exc:
                    self._json_response({"ok": False, "error": str(exc)}, status=400)
                    return
                include_hidden = params.get("hidden", ["1"])[0] not in ("0", "false")
                res = workspace_api.workspace_tree(proj_dir, rel, depth=depth, include_hidden=include_hidden)
                self._json_response(res, status=200 if res.get("ok") else 400)
            elif sub == "file":
                rel = params.get("path", [""])[0]
                res = workspace_api.workspace_read_file(proj_dir, rel)
                status_code = 200 if res.get("ok") else (404 if "not found" in str(res.get("error", "")).lower() else 403)
                self._json_response(res, status=status_code)
            elif sub == "search":
                q = params.get("q", [""])[0]
                case_s = params.get("case", ["0"])[0] in ("1", "true", "yes")
                use_re = params.get("regex", ["0"])[0] in ("1", "true", "yes")
                glob_s = params.get("glob", [""])[0]
                try:
                    limit = _parse_int_param(params.get("limit", ["200"])[0], 200, min_val=1, max_val=1000, name="limit")
                except ValueError as exc:
                    self._json_response({"ok": False, "error": str(exc)}, status=400)
                    return
                res = workspace_api.workspace_search(proj_dir, q, case_sensitive=case_s, use_regex=use_re, file_glob=glob_s, limit=limit)
                self._json_response(res, status=200 if res.get("ok") else 400)
            elif sub == "git":
                self._json_response(workspace_api.workspace_git_status(proj_dir))
            elif sub == "git/diff":
                rel = params.get("path", [""])[0]
                res = workspace_api.workspace_git_diff(proj_dir, rel)
                self._json_response(res, status=200 if res.get("ok") else 400)
            elif sub == "git/log":
                rel = params.get("path", [""])[0]
                try:
                    limit = _parse_int_param(params.get("limit", ["15"])[0], 15, min_val=1, max_val=200, name="limit")
                except ValueError as exc:
                    self._json_response({"ok": False, "error": str(exc)}, status=400)
                    return
                res = workspace_api.workspace_git_file_log(proj_dir, rel, limit=limit)
                self._json_response(res, status=200 if res.get("ok") else 400)
            elif sub == "diagnostics":
                problems = []
                runs_out = []
                try:
                    cp = self._cp()
                    cp.ensure_initialized()
                    pref = cp.db.get_project_by_slug(proj_slug)
                    if pref:
                        fnds = cp.gov.list_findings(project_id=pref["project_id"], status="open", limit=100)
                        for f in fnds:
                            ev = f.get("evidence") if isinstance(f.get("evidence"), dict) else {}
                            ev_msg = (
                                ev.get("message")
                                or ev.get("summary")
                                or ev.get("detail")
                                or ev.get("reason")
                                or ev.get("error")
                                or ev.get("msg")
                            )
                            ev_file = ev.get("file") or ev.get("file_path") or ev.get("path")
                            raw_line = ev.get("line") if ev.get("line") is not None else ev.get("line_number")
                            if raw_line is None:
                                raw_line = f.get("line_number")
                            try:
                                line_num = max(1, int(raw_line)) if raw_line is not None else 1
                            except (TypeError, ValueError):
                                line_num = 1
                            problems.append({
                                "id": f.get("id") or f.get("finding_id") or "",
                                "severity": f.get("severity") or "warning",
                                "source": f.get("category") or "control-plane",
                                "message": str(ev_msg or f.get("summary") or f.get("title") or f.get("category") or "Open finding"),
                                "file": str(ev_file or f.get("file_path") or f.get("feature_id") or ""),
                                "line": line_num,
                                "status": f.get("status") or "open",
                            })
                        runs_out = cp.db.list_runs(project_id=pref["project_id"], limit=20)
                except Exception:
                    pass
                try:
                    hp = None
                    try:
                        cached_rep = _get_factory_health_cached()
                        for item in cached_rep.get("projects", []):
                            if item.get("name") == proj_slug:
                                hp = item
                                break
                    except Exception:
                        hp = None
                    if hp is None:
                        hp = factory_health.evaluate_project(SF_ROOT, proj_dir, include_disk=False)
                    for iss in (hp or {}).get("issues", []):
                        msg = (iss.get("msg") or iss.get("message") or "") if isinstance(iss, dict) else str(iss)
                        sev = (iss.get("severity") if isinstance(iss, dict) else "warning") or "warning"
                        problems.append({
                            "id": f"health-{len(problems)}",
                            "severity": sev,
                            "source": "factory-health",
                            "message": str(msg),
                            "file": "",
                            "line": 1,
                            "status": "open",
                        })
                except Exception:
                    pass
                self._json_response({
                    "ok": True,
                    "project": proj_slug,
                    "problems": problems,
                    "runs": runs_out,
                })
            else:
                self._json_response({"ok": False, "error": "Not found"}, status=404)
        elif self._is_spa_route(path):
            index_file = SF_ROOT / "dashboard" / "index.html"
            self._serve_static_file(index_file, head_only=False, cache_control="no-cache")
        else:
            static_target = self._resolve_allowed_static_path(path)
            if static_target is not None:
                cc = "public, max-age=31536000, immutable" if ("v=" in (parsed.query or "")) else "public, max-age=60, stale-while-revalidate=300"
                self._serve_static_file(static_target, head_only=False, cache_control=cc)
            else:
                self.send_error(403, "Forbidden")

    @staticmethod
    def _resolve_allowed_static_path(path: str) -> Path | None:
        """Allowlist ONLY public UI assets — never expose /data/*, *.py, /control_plane/*, or directory listings."""
        clean = unquote(path or "")
        if ".." in clean or "\\" in clean or "\x00" in clean:
            return None
        base = Path(SF_ROOT / "dashboard").resolve()
        if clean in ("/index.html", "/favicon.ico"):
            target = (base / clean.lstrip("/")).resolve()
            return target if target.is_file() else None
        if not (clean.startswith("/static/") or clean.startswith("/assets/")):
            return None
        if clean.endswith("/"):
            return None
        target = (base / clean.lstrip("/")).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            return None
        if not target.is_file():
            return None
        if target.suffix.lower() not in {
            ".js", ".mjs", ".css", ".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".woff", ".woff2", ".map",
        }:
            return None
        return target

    @classmethod
    def _is_allowed_static_path(cls, path: str) -> bool:
        return cls._resolve_allowed_static_path(path) is not None

    @staticmethod
    def _is_spa_route(path: str) -> bool:
        clean = path.rstrip("/") or "/"
        if clean in (
            "/", "/projects", "/control-plane", "/agent-chat", "/workspace", "/feature-map", "/features",
            "/resources", "/ai-cli", "/tools", "/knowledge", "/chrome", "/releases",
            "/storage", "/health", "/standards",
        ):
            return True
        if re.match(r"^/workspace/[^/]+$", clean):
            return True
        if re.match(r"^/agent-chat/[^/]+$", clean):
            return True
        if re.match(r"^/projects?/[^/]+(?:/(?:overview|feature-map|changes|database|api|architecture|quality|chat|governance)(?:/[^/]+)?)?$", clean):
            return True
        return False

    def _serve_feature_asset(self, project_name: str, rel_path: str):
        proj_dir = _resolve_safe_project(project_name)
        if not proj_dir or not rel_path or ".." in rel_path or rel_path.startswith("/"):
            self._json_response({"ok": False, "error": "Invalid asset path"}, status=400)
            return
        if not rel_path.startswith("project-os/verification/"):
            self._json_response({"ok": False, "error": "Asset must live under project-os/verification/"}, status=403)
            return
        allowed_ext = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"}
        target = (proj_dir / rel_path).resolve()
        ver_root = (proj_dir / "project-os/verification").resolve()
        try:
            target.relative_to(ver_root)
        except ValueError:
            self._json_response({"ok": False, "error": "Forbidden"}, status=403)
            return
        if not target.is_file() or target.suffix.lower() not in allowed_ext:
            self._json_response({"ok": False, "error": "Asset not found"}, status=404)
            return
        try:
            st = target.stat()
        except OSError:
            self._json_response({"ok": False, "error": "Asset not found"}, status=404)
            return
        etag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
        inm = (self.headers.get("If-None-Match") or "").strip()
        if inm and (inm == etag or etag in [t.strip() for t in inm.split(",")]):
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "private, max-age=300")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        ctype, _ = mimetypes.guess_type(str(target))
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("ETag", etag)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
        if target.suffix.lower() == ".svg":
            self.send_header("Content-Disposition", "attachment")
        self.send_header("Cache-Control", "private, max-age=300")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        self._auth_ctx_cache = None
        if not self._validate_host_header():
            return
        parsed = urlparse(self.path)
        if self._reject_legacy_preview_proxy_if_matched(parsed):
            return
        if parsed.path.startswith("/api/") and self._is_preview_iframe_request():
            self._json_response(
                {"ok": False, "error": "Forbidden: preview iframe cannot call SoftwareFactory API"},
                status=403,
            )
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            self._json_response({"ok": False, "error": "Invalid Content-Length"}, status=400)
            return
        if length < 0:
            self._json_response({"ok": False, "error": "Invalid Content-Length"}, status=400)
            return
        max_bytes = (
            32 * 1024
            if parsed.path == "/api/resources/ingest-batch"
            else (
                2 * 1024 * 1024
                if parsed.path.startswith("/api/workspace/") and parsed.path.endswith("/file/save")
                else (
                    9 * 1024 * 1024
                    if parsed.path.endswith("/attachments")
                    else (
                        1024 * 1024
                        if parsed.path.startswith("/api/conversations/") and (parsed.path.endswith("/messages") or parsed.path.endswith("/messages/stream") or parsed.path.endswith("/send"))
                        else MAX_POST_BYTES
                    )
                )
            )
        )
        if length > max_bytes:
            self._json_response({"ok": False, "error": "Request body too large"}, status=413)
            return
        try:
            body = json.loads(self.rfile.read(length)) if length else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._json_response({"ok": False, "error": "Invalid JSON"}, status=400)
            return
        if not isinstance(body, dict):
            self._json_response({"ok": False, "error": "JSON body must be an object"}, status=400)
            return
        if parsed.path == "/api/auth/login":
            csrf_ok, csrf_err = self._validate_csrf(require_custom_header=False)
            if not csrf_ok:
                self._json_response({"ok": False, "error": csrf_err}, status=403)
                return
            credential, secret = _load_auth_config()
            if credential == auth_store.AUTH_UNCONFIGURED_SENTINEL:
                self._json_response(
                    {
                        "ok": False,
                        "error": "Dashboard authentication is not configured. Run `sf auth bootstrap` locally on the host.",
                    },
                    status=503,
                )
                return
            if not credential:
                self._json_response({"ok": True, "auth_enabled": False})
                return
            ip = self._client_ip()
            if not _check_rate_limit(ip):
                self._json_response({"ok": False, "error": "Quá nhiều lần thử sai, thử lại sau 15 phút"}, status=429)
                return
            supplied = str(body.get("password") or "")
            if auth_store.verify_password(supplied, credential):
                _clear_auth_failures(ip)
                token = _make_session_token(secret, ttl=SESSION_TTL_SECONDS, password=credential)
                cookie_val = f"{SESSION_COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL_SECONDS}"
                if self._is_https_request():
                    cookie_val += "; Secure"
                self._json_response({"ok": True}, extra_headers={"Set-Cookie": cookie_val})
            else:
                _record_auth_failure(ip)
                self._json_response({"ok": False, "error": "Mật khẩu không đúng"}, status=401)
            return

        if parsed.path == "/api/auth/logout":
            csrf_ok, csrf_err = self._validate_csrf(require_custom_header=True)
            if not csrf_ok:
                self._json_response({"ok": False, "error": csrf_err}, status=403)
                return
            raw_tok = self._extract_session_cookie()
            parsed_tok = _parse_session_token(raw_tok)
            if parsed_tok is not None:
                _, exp_ts, tok_jti, _ = parsed_tok
                auth_store.revoke_jti(tok_jti, exp_ts)
            cookie_val = f"{SESSION_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
            if self._is_https_request():
                cookie_val += "; Secure"
            self._json_response({"ok": True, "revoked": bool(parsed_tok)}, extra_headers={"Set-Cookie": cookie_val})
            return

        auth_ctx = self._authenticate_request()
        if not auth_ctx.get("authenticated"):
            err_msg = (
                "Dashboard authentication is not configured. Run `sf auth bootstrap` locally."
                if auth_ctx.get("unconfigured")
                else "Unauthorized"
            )
            self._json_response({"ok": False, "error": err_msg}, status=401)
            return

        if not self._check_bearer_scope("POST", parsed.path):
            return

        require_browser_csrf_hdr = auth_ctx.get("method") != "bearer"
        csrf_ok, csrf_err = self._validate_csrf(require_custom_header=require_browser_csrf_hdr)
        if not csrf_ok:
            self._json_response({"ok": False, "error": csrf_err}, status=403)
            return

        srv_mod = sys.modules[__name__]
        if projects_routes.handle_projects_post(self, parsed.path, body, srv_mod):
            pass
        elif parsed.path == "/api/preview/ticket":
            try:
                req_port = _parse_int_param(body.get("port"), 0, min_val=1024, max_val=65535, name="port")
                target_path = str(body.get("path") or "/").strip() or "/"
                if not target_path.startswith("/"):
                    target_path = "/" + target_path
                dash_origin = self._current_dashboard_origin()
                contract = preview_browser.resolve_preview_access_contract(
                    dashboard_origin=dash_origin,
                    port=req_port,
                    target_path=target_path,
                    preview_port=PREVIEW_PORT,
                )
                if contract["mode"] != "isolated_iframe":
                    self._json_response({
                        "ok": True,
                        "port": req_port,
                        **contract,
                    })
                else:
                    _, session_secret = _load_auth_config()
                    ticket, meta = preview_browser.issue_preview_ticket(
                        req_port,
                        dashboard_origin=dash_origin,
                        session_key=self._caller_session_owner_id(),
                        signing_secret=session_secret,
                    )
                    base_u = contract["preview_base_url"]
                    # Preserve hash fragment while attaching _sf_ticket query param cleanly
                    frag = ""
                    if "#" in base_u:
                        base_u, frag = base_u.split("#", 1)
                        frag = "#" + frag
                    sep = "&" if "?" in base_u else "?"
                    preview_url = f"{base_u}{sep}_sf_ticket={quote(ticket, safe='')}{frag}"
                    self._json_response({
                        "ok": True,
                        "mode": "isolated_iframe",
                        "port": req_port,
                        "preview_origin": contract["preview_origin"],
                        "preview_url": preview_url,
                        "dashboard_origin": meta["dashboard_origin"],
                        "expires_at": meta["exp"],
                    })
            except (ValueError, TypeError) as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=400)
        elif parsed.path == "/api/preview/cdp/start":
            try:
                url = str(body.get("url") or "about:blank")
                width = _parse_int_param(body.get("width"), 1280, min_val=200, max_val=4096, name="width")
                height = _parse_int_param(body.get("height"), 800, min_val=200, max_val=4096, name="height")
                proj_slug = str(body.get("project") or "").strip()
                ext_proj_slug = str(body.get("extension_project") or proj_slug).strip()
                ext_rel = str(body.get("extension_path") or "").strip()
                persistent_profile = bool(body.get("persistent_profile", False))
                force_takeover = bool(body.get("force_takeover", False))
                owner_id = str(body.get("owner_id") or "").strip() or self._caller_session_owner_id()
                ext_dir = None
                ext_meta = None
                if ext_rel:
                    proj_dir = _resolve_safe_project(ext_proj_slug) if ext_proj_slug else None
                    if not ext_rel.startswith("/") and ext_proj_slug and not proj_dir:
                        self._json_response({"ok": False, "error": f"Unknown project for extension: {ext_proj_slug}"}, status=404)
                        return
                    ext_dir, ext_meta = preview_browser.resolve_safe_unpacked_extension_dir(
                        SF_ROOT,
                        project_dir=proj_dir,
                        project_slug=ext_proj_slug,
                        ext_path=ext_rel,
                    )
                stat = preview_browser.get_cdp_manager().start_session(
                    url=url,
                    width=width,
                    height=height,
                    extension_dir=ext_dir,
                    extension_meta=ext_meta,
                    persistent_profile_key=(proj_slug or "default") if persistent_profile else "",
                    owner_id=owner_id,
                    task_label=proj_slug or "workspace",
                    force_takeover=force_takeover,
                )
                self._json_response({"ok": True, **stat})
            except preview_browser.CDPSessionBusyError as exc:
                self._json_response(
                    {
                        "ok": False,
                        "busy": True,
                        "code": "cdp_session_busy",
                        "error": str(exc),
                        "active_session": exc.active_session,
                    },
                    status=409,
                )
            except (ValueError, TypeError) as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=400)
            except Exception as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=500)
        elif parsed.path == "/api/preview/cdp/extensions/load":
            try:
                proj_slug = str(body.get("project") or "").strip()
                ext_proj_slug = str(body.get("extension_project") or proj_slug).strip()
                ext_rel = str(body.get("extension_path") or "").strip()
                reload_page = bool(body.get("reload_page", True))
                open_view = bool(body.get("open_view", False))
                persistent_profile = bool(body.get("persistent_profile", False))
                proj_dir = _resolve_safe_project(ext_proj_slug) if ext_proj_slug else None
                if not ext_rel.startswith("/") and ext_proj_slug and not proj_dir:
                    self._json_response({"ok": False, "error": f"Unknown project for extension: {ext_proj_slug}"}, status=404)
                    return
                ext_dir, ext_meta = preview_browser.resolve_safe_unpacked_extension_dir(
                    SF_ROOT,
                    project_dir=proj_dir,
                    project_slug=ext_proj_slug,
                    ext_path=ext_rel,
                )
                mgr = preview_browser.get_cdp_manager()
                sess = mgr.get_session()
                if not sess:
                    start_url = str(body.get("url") or "").strip() or "https://example.com"
                    width = _parse_int_param(body.get("width"), 1280, min_val=200, max_val=4096, name="width")
                    height = _parse_int_param(body.get("height"), 800, min_val=200, max_val=4096, name="height")
                    stat = mgr.start_session(
                        url=start_url,
                        width=width,
                        height=height,
                        extension_dirs=[(ext_dir, ext_meta)],
                        persistent_profile_key=(proj_slug or "default") if persistent_profile else "",
                    )
                    sess = mgr.get_session()
                    loaded_ext = (stat.get("extensions") or [None])[-1]
                else:
                    req_url = str(body.get("url") or "").strip()
                    cur_url = str(sess.current_url or "").strip()
                    need_nav = False
                    if req_url and not req_url.startswith("chrome-extension://") and req_url != "about:blank":
                        if not cur_url or cur_url == "about:blank" or cur_url.startswith("chrome-extension://"):
                            need_nav = True
                        else:
                            try:
                                need_nav = urlparse(req_url).netloc != urlparse(cur_url).netloc
                            except Exception:
                                need_nav = False
                    stat = sess.load_extension(ext_dir, ext_meta, reload_page=(reload_page and not need_nav))
                    loaded_ext = stat.get("extension")
                    if need_nav:
                        stat = sess.navigate(req_url)
                if open_view and sess and loaded_ext and loaded_ext.get("id"):
                    try:
                        time.sleep(0.35)
                        view_w = _parse_int_param(body.get("view_width"), 380, min_val=150, max_val=4096, name="view_width")
                        view_h = _parse_int_param(body.get("view_height"), 720, min_val=150, max_val=4096, name="view_height")
                        stat = sess.trigger_extension_action(
                            str(loaded_ext["id"]),
                            mode="action",
                            width=view_w,
                            height=view_h,
                        )
                    except Exception:
                        pass
                self._json_response({"ok": True, "extension": loaded_ext, **stat})
            except (ValueError, TypeError) as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=400)
            except Exception as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=500)
        elif parsed.path == "/api/preview/cdp/extensions/unload":
            sess = preview_browser.get_cdp_manager().get_session()
            if not sess:
                self._json_response({"ok": False, "error": "No active Chrome preview session"}, status=404)
                return
            try:
                stat = sess.unload_extension(
                    str(body.get("id") or ""),
                    reload_page=bool(body.get("reload_page", False)),
                )
                self._json_response({"ok": True, **stat})
            except ValueError as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=400)
            except Exception as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=500)
        elif parsed.path == "/api/preview/cdp/extensions/reload":
            sess = preview_browser.get_cdp_manager().get_session()
            if not sess:
                self._json_response({"ok": False, "error": "No active Chrome preview session"}, status=404)
                return
            try:
                stat = sess.reload_extension(
                    str(body.get("id") or ""),
                    reload_page=bool(body.get("reload_page", True)),
                )
                self._json_response({"ok": True, **stat})
            except ValueError as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=400)
            except Exception as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=500)
        elif parsed.path == "/api/preview/cdp/extensions/action":
            sess = preview_browser.get_cdp_manager().get_session()
            if not sess:
                self._json_response({"ok": False, "error": "No active Chrome preview session"}, status=404)
                return
            try:
                width = _parse_int_param(body.get("width"), 380, min_val=150, max_val=4096, name="width")
                height = _parse_int_param(body.get("height"), 720, min_val=150, max_val=4096, name="height")
                stat = sess.trigger_extension_action(
                    str(body.get("id") or ""),
                    mode=str(body.get("mode") or "action"),
                    width=width,
                    height=height,
                )
                self._json_response({"ok": True, **stat})
            except (ValueError, TypeError) as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=400)
            except Exception as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=500)
        elif parsed.path == "/api/preview/cdp/extensions/view/close":
            sess = preview_browser.get_cdp_manager().get_session()
            if not sess:
                self._json_response({"ok": True, "ext_view": None})
                return
            self._json_response({"ok": True, **sess.close_extension_view()})
        elif parsed.path == "/api/preview/cdp/extensions/view/reload":
            sess = preview_browser.get_cdp_manager().get_session()
            ev = sess.get_extension_view() if sess else None
            if not ev:
                self._json_response({"ok": False, "error": "No active extension view"}, status=404)
                return
            try:
                self._json_response({"ok": True, "ext_view": ev.reload()})
            except Exception as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=500)
        elif parsed.path == "/api/preview/cdp/extensions/view/input":
            sess = preview_browser.get_cdp_manager().get_session()
            ev = sess.get_extension_view() if sess else None
            if not ev:
                self._json_response({"ok": False, "error": "No active extension view"}, status=404)
                return
            try:
                ev.dispatch_input(body if isinstance(body, dict) else {})
                self._json_response({"ok": True})
            except Exception as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=400)
        elif parsed.path == "/api/preview/cdp/extensions/view/viewport":
            sess = preview_browser.get_cdp_manager().get_session()
            ev = sess.get_extension_view() if sess else None
            if not sess or not ev:
                self._json_response({"ok": False, "error": "No active extension view"}, status=404)
                return
            try:
                view_w = _parse_int_param(body.get("width"), 380, min_val=150, max_val=4096, name="width")
                view_h = _parse_int_param(body.get("height"), 720, min_val=150, max_val=4096, name="height")
                stat = sess.resize_extension_view(view_w, view_h)
                if not stat:
                    self._json_response({"ok": False, "error": "No active extension view"}, status=404)
                    return
                self._json_response({"ok": True, "ext_view": stat})
            except Exception as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=400)
        elif parsed.path == "/api/preview/cdp/stop":
            self._json_response(preview_browser.get_cdp_manager().stop_session())
        elif parsed.path == "/api/preview/cdp/navigate":
            sess = preview_browser.get_cdp_manager().get_session()
            if not sess:
                self._json_response({"ok": False, "error": "No active Chrome preview session"}, status=404)
                return
            try:
                action = str(body.get("action") or "").strip().lower()
                if action == "back":
                    stat = sess.history_step(-1)
                elif action == "forward":
                    stat = sess.history_step(1)
                elif action == "reload":
                    stat = sess.reload()
                else:
                    stat = sess.navigate(str(body.get("url") or ""))
                self._json_response({"ok": True, **stat})
            except ValueError as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=400)
            except Exception as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=500)
        elif parsed.path == "/api/preview/cdp/viewport":
            sess = preview_browser.get_cdp_manager().get_session()
            if not sess:
                self._json_response({"ok": False, "error": "No active Chrome preview session"}, status=404)
                return
            try:
                stat = sess.set_viewport(int(body.get("width") or 1280), int(body.get("height") or 800))
                self._json_response({"ok": True, **stat})
            except Exception as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=400)
        elif parsed.path == "/api/preview/cdp/input":
            sess = preview_browser.get_cdp_manager().get_session()
            if not sess:
                self._json_response({"ok": False, "error": "No active Chrome preview session"}, status=404)
                return
            try:
                sess.dispatch_input(body if isinstance(body, dict) else {})
                self._json_response({"ok": True})
            except Exception as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=400)
        elif parsed.path == "/api/preview/cdp/inspect":
            sess = preview_browser.get_cdp_manager().get_session()
            if not sess:
                self._json_response({"ok": False, "error": "No active Chrome preview session"}, status=404)
                return
            try:
                inspect_mode = str(body.get("mode") or "point").strip().lower()
                if inspect_mode == "point":
                    px = _parse_optional_finite_number(body.get("x"), "x")
                    py = _parse_optional_finite_number(body.get("y"), "y")
                    info = sess.inspect_point(
                        0.0 if px is None else px,
                        0.0 if py is None else py,
                        light=bool(body.get("light", False)),
                    )
                    self._json_response({"ok": True, "element": info, "target": info})
                elif inspect_mode == "region":
                    raw_rect = body.get("rect")
                    if not isinstance(raw_rect, dict):
                        raise ValueError("rect object is required for region inspect")
                    rx = _parse_optional_finite_number(raw_rect.get("x"), "rect.x")
                    ry = _parse_optional_finite_number(raw_rect.get("y"), "rect.y")
                    rw = _parse_optional_finite_number(raw_rect.get("width"), "rect.width")
                    rh = _parse_optional_finite_number(raw_rect.get("height"), "rect.height")
                    if rx is None or ry is None or rw is None or rh is None:
                        raise ValueError("rect.x, rect.y, rect.width, rect.height are required")
                    info = sess.inspect_region({"x": rx, "y": ry, "width": rw, "height": rh})
                    self._json_response({"ok": True, "target": info, "region": info})
                elif inspect_mode == "selector":
                    sel = str(body.get("selector") or "").strip()
                    raw_hosts = body.get("shadowHostSelectors")
                    hosts = raw_hosts if isinstance(raw_hosts, list) else None
                    info = sess.inspect_selector(sel, shadow_host_selectors=hosts)
                    self._json_response({"ok": True, "element": info, "target": info})
                else:
                    raise ValueError(f"Unsupported inspect mode: {inspect_mode}")
            except (ValueError, TypeError) as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=400)
            except Exception as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=500)
        elif parsed.path == "/api/preview/cdp/pins":
            sess = preview_browser.get_cdp_manager().get_session()
            if not sess:
                self._json_response({"ok": False, "error": "No active Chrome preview session"}, status=404)
                return
            try:
                raw_items = body.get("items") if isinstance(body.get("items"), list) else None
                if raw_items is None:
                    raw_sels = body.get("selectors") if isinstance(body.get("selectors"), list) else []
                    raw_items = [str(s) for s in raw_sels]
                pin_state = sess.query_pin_state(raw_items)
                self._json_response({"ok": True, "rects": pin_state["rects"], "scroll": pin_state["scroll"]})
            except Exception as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=500)
        elif parsed.path == "/api/preview/cdp/screenshot":
            sess = preview_browser.get_cdp_manager().get_session()
            if not sess:
                self._json_response({"ok": False, "error": "No active Chrome preview session"}, status=404)
                return
            try:
                import base64 as _b64
                rect = body.get("rect") if isinstance(body.get("rect"), dict) else None
                png_bytes = sess.capture_screenshot_png(rect=rect)
                data_url = "data:image/png;base64," + _b64.b64encode(png_bytes).decode("ascii")
                self._json_response({"ok": True, "data_url": data_url, "size_bytes": len(png_bytes)})
            except Exception as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=500)
        elif parsed.path == "/api/ai-cli/config":
            res = cli_adapters.save_adapter_config(body)
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/ai-cli/custom":
            res = cli_adapters.create_custom_adapter(body)
            if res.get("ok"):
                try:
                    cp_sync = self._cp()
                    cp_sync.ensure_initialized()
                    cp_sync.harness.seed_unverified_catalog()
                except Exception:
                    pass
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/ai-cli/delete":
            res = cli_adapters.delete_custom_adapter(str(body.get("adapter_id") or body.get("id") or ""))
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/ai-cli/models":
            res = cli_adapters.fetch_adapter_models(body)
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/ai-cli/test":
            self._json_response(cli_adapters.test_environment(body))
        elif parsed.path == "/api/ai-cli/run":
            try:
                cp_for_cli = None
                try:
                    cp_for_cli = self._cp()
                    cp_for_cli.ensure_initialized()
                except StorageGuardError:
                    raise
                except Exception:
                    cp_for_cli = None
                # Health probes are server-internal and cannot be requested by Playground clients.
                if any(str(key).startswith("_") for key in body):
                    self._json_response({"ok": False, "error": "Internal CLI options are not allowed"}, status=400)
                    return
                self._json_response(_execute_tracked_cli_prompt(body, cp=cp_for_cli))
            except StorageGuardError as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=503)
            except ConcurrencyLimitError as exc:
                self._json_response(
                    exc.to_dict(),
                    status=exc.http_status,
                    extra_headers={"Retry-After": str(exc.retry_after_seconds)},
                )
        elif parsed.path == "/api/tools/config":
            res = tool_connectors.save_connector_config(body)
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/tools/custom":
            res = tool_connectors.create_custom_connector(body)
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/tools/delete":
            res = tool_connectors.delete_custom_connector(str(body.get("connector_id") or body.get("id") or ""))
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/tools/import-mcp":
            res = tool_connectors.import_mcp_json(body)
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/tools/test":
            res = tool_connectors.test_connector(body)
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/tools/sync":
            res = tool_connectors.sync_connector_to_agent(body)
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/tools/profile/save":
            res = tool_connectors.save_connector_profile(body)
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/tools/profile/delete":
            res = tool_connectors.delete_connector_profile(
                str(body.get("connector_id") or ""),
                str(body.get("profile_id") or ""),
            )
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/tools/profile/default":
            res = tool_connectors.set_default_profile(
                str(body.get("connector_id") or ""),
                str(body.get("profile_id") or ""),
            )
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/tools/profile/test":
            res = tool_connectors.test_connector_profile(body)
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/tools/telegram/auth/start":
            res = tool_connectors.start_telegram_mtproto_auth(body)
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/tools/telegram/auth/verify":
            res = tool_connectors.verify_telegram_mtproto_auth(body)
            self._json_response(res, status=200 if (res.get("ok") or res.get("needs_2fa")) else 400)
        elif parsed.path == "/api/tools/telegram/bot/create":
            res = tool_connectors.create_telegram_bot_via_botfather(body)
            if res.get("ok") and (body.get("bootstrap_factory_agent") or body.get("role") == "factory_agent"):
                try:
                    ag_res = get_telegram_agent().reload(announce=True)
                    res["agent_status"] = ag_res.get("status")
                except Exception as ag_exc:
                    res["agent_start_error"] = str(ag_exc)
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/tools/telegram/bot/register-token":
            res = tool_connectors.register_factory_telegram_bot_by_token(body)
            if res.get("ok"):
                try:
                    ag_res = get_telegram_agent().reload(announce=bool(body.get("announce", True)))
                    res["agent_status"] = ag_res.get("status")
                except Exception as ag_exc:
                    res["agent_start_error"] = str(ag_exc)
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/tools/gmail/oauth/app":
            res = tool_connectors.save_gmail_oauth_app(body)
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/tools/gmail/oauth/start":
            cb_uri, cb_err = self._resolve_gmail_oauth_redirect_uri(str(body.get("redirect_uri") or ""))
            if cb_err:
                self._json_response({"ok": False, "error": cb_err}, status=400)
            else:
                res = tool_connectors.start_gmail_oauth(
                    body,
                    redirect_uri=cb_uri,
                    session_owner_id=self._caller_session_owner_id(),
                )
                self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/tools/gmail/profile/send-toggle":
            res = tool_connectors.toggle_gmail_profile_send(body)
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/tools/google/workspace-write-toggle":
            res = tool_connectors.toggle_google_workspace_write(body)
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/tools/google/export-rclone":
            res = tool_connectors.export_rclone_google_oauth_config(body)
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/docker/start":
            res = api_docker_start(body)
            status_code = 200 if res.get("ok") else (
                409
                if res.get("code") in (
                    "ram_pressure_critical",
                    "wd_black_not_mounted",
                    "docker_raw_invalid",
                    "docker_data_not_on_wd_black",
                    "docker_storage_unverified",
                    "docker_running_storage_unverified",
                    "docker_started_externally_during_preflight",
                    "start_verification_pending",
                )
                else 400
            )
            self._json_response(res, status=status_code)
        elif parsed.path == "/api/docker/stop":
            res = api_docker_stop(body)
            status_code = 200 if res.get("ok") else (409 if res.get("code") in ("containers_running", "active_factory_leases") else 400)
            self._json_response(res, status=status_code)
        elif parsed.path == "/api/docker/policy":
            res = api_docker_policy(body)
            self._json_response(res, status=200 if res.get("ok") else 400)
        elif parsed.path == "/api/docker/project-permission":
            try:
                res = api_docker_project_permission(body)
                status_code = 200 if res.get("ok") else (404 if "Unknown project" in str(res.get("error", "")) else 400)
                self._json_response(res, status=status_code)
            except StorageGuardError as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=503)
        elif parsed.path == "/api/telegram-agent/start":
            try:
                res = get_telegram_agent().start(announce=bool(body.get("announce", False)))
                self._json_response(res, status=200 if res.get("ok") else 400)
            except StorageGuardError as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=503)
        elif parsed.path == "/api/telegram-agent/stop":
            try:
                res = get_telegram_agent().stop()
                self._json_response(res)
            except StorageGuardError as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=503)
        elif parsed.path == "/api/telegram-agent/reload":
            try:
                res = get_telegram_agent().reload(announce=bool(body.get("announce", False)))
                self._json_response(res, status=200 if res.get("ok") else 400)
            except StorageGuardError as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=503)
        elif parsed.path == "/api/telegram-agent/notify":
            try:
                text = str(body.get("text") or "🏭 Test notification from SoftwareFactory Dashboard").strip()
                res = get_telegram_agent().send_notification(text, chat_id=body.get("chat_id"))
                self._json_response(res, status=200 if res.get("ok") else 400)
            except StorageGuardError as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=503)
        elif control_plane_routes.handle_control_plane_post(self, parsed.path, body, srv_mod):
            pass
        elif chat_routes.handle_chat_post(self, parsed.path, body, srv_mod):
            pass
        elif parsed.path.startswith("/api/workspace/"):
            rest = parsed.path[len("/api/workspace/"):].strip("/")
            parts = [unquote(p) for p in rest.split("/") if p]
            if len(parts) < 2:
                self._json_response({"ok": False, "error": "Invalid workspace path"}, status=400)
                return
            proj_slug = parts[0]
            proj_dir = _resolve_safe_project(proj_slug)
            if not proj_dir:
                self._json_response({"ok": False, "error": f"Unknown project: {proj_slug}"}, status=404)
                return
            sub = "/".join(parts[1:])
            if sub == "file/save":
                res = workspace_api.workspace_save_file(
                    proj_dir,
                    str(body.get("path") or ""),
                    str(body.get("content") if body.get("content") is not None else ""),
                    expected_mtime_ms=body.get("expected_mtime_ms"),
                )
                st = 200 if res.get("ok") else (409 if res.get("conflict") else 400)
                self._json_response(res, status=st)
            elif sub == "file/create":
                res = workspace_api.workspace_create_entry(
                    proj_dir,
                    str(body.get("path") or ""),
                    kind=str(body.get("kind") or "file"),
                    content=str(body.get("content") or ""),
                )
                self._json_response(res, status=201 if res.get("ok") else 400)
            elif sub == "file/rename":
                res = workspace_api.workspace_rename_entry(
                    proj_dir,
                    str(body.get("old_path") or ""),
                    str(body.get("new_path") or ""),
                )
                self._json_response(res, status=200 if res.get("ok") else 400)
            elif sub == "file/copy":
                res = workspace_api.workspace_copy_entry(
                    proj_dir,
                    str(body.get("old_path") or body.get("path") or ""),
                    str(body.get("new_path") or ""),
                    dest_dir=str(body.get("dest_dir") or ""),
                )
                self._json_response(res, status=201 if res.get("ok") else 400)
            elif sub == "file/delete":
                res = workspace_api.workspace_delete_entry(proj_dir, str(body.get("path") or ""))
                self._json_response(res, status=200 if res.get("ok") else 400)
            elif sub == "terminal/exec":
                try:
                    exec_timeout = _parse_int_param(body.get("timeout"), 25, min_val=1, max_val=300, name="timeout")
                except ValueError as exc:
                    self._json_response({"ok": False, "error": str(exc)}, status=400)
                    return
                res = workspace_api.workspace_terminal_exec(
                    proj_dir,
                    str(body.get("command") or ""),
                    rel_cwd=str(body.get("cwd") or ""),
                    timeout=exec_timeout,
                )
                self._json_response(res, status=200 if res.get("ok") else 400)
            else:
                self._json_response({"ok": False, "error": "Not found"}, status=404)
        else:
            self.send_error(404)

    def _serve_cdp_mjpeg_stream(self):
        """Low-latency push-based MJPEG stream driven directly by CDP Page.startScreencast."""
        mgr = preview_browser.get_cdp_manager()
        sess = mgr.get_session()
        if not sess:
            self._json_response({"ok": False, "error": "No active Chrome preview session"}, status=404)
            return

        stream_sid = sess.session_id
        boundary = "sf-frame"
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={boundary}")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        last_seq = 0
        while True:
            cur = mgr.get_session()
            if cur is None or cur.session_id != stream_sid or not cur.is_alive():
                return
            seq, frame = cur.wait_for_frame(last_seq, timeout=20.0)
            if not frame:
                if not cur.is_alive():
                    return
                continue
            last_seq = seq
            header = (
                f"--{boundary}\r\n"
                "Content-Type: image/jpeg\r\n"
                f"Content-Length: {len(frame)}\r\n"
                "\r\n"
            ).encode("ascii")
            try:
                self.wfile.write(header)
                self.wfile.write(frame)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

    def _serve_cdp_ext_view_stream(self):
        """Low-latency push-based MJPEG stream for the docked Extension Side Panel / Popup / Options view."""
        mgr = preview_browser.get_cdp_manager()
        sess = mgr.get_session()
        ev = sess.get_extension_view() if sess else None
        if not sess or not ev:
            self._json_response({"ok": False, "error": "No active extension view"}, status=404)
            return

        stream_vid = ev.view_id
        boundary = "sf-ext-frame"
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={boundary}")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        last_seq = 0
        while True:
            cur_sess = mgr.get_session()
            cur_ev = cur_sess.get_extension_view() if cur_sess else None
            if cur_ev is None or cur_ev.view_id != stream_vid or not cur_ev.is_alive():
                return
            seq, frame = cur_ev.wait_for_frame(last_seq, timeout=20.0)
            if not frame:
                if not cur_ev.is_alive():
                    return
                continue
            last_seq = seq
            header = (
                f"--{boundary}\r\n"
                "Content-Type: image/jpeg\r\n"
                f"Content-Length: {len(frame)}\r\n"
                "\r\n"
            ).encode("ascii")
            try:
                self.wfile.write(header)
                self.wfile.write(frame)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

    def _serve_chat_job_sse(self, conversation_id: str, job_id: str, params: dict):
        """Real-time SSE stream of live token deltas, thoughts, tool calls & planning updates for a chat job."""
        chat_routes.serve_chat_job_sse(self, conversation_id, job_id, params, sys.modules[__name__])

    def _serve_run_sse(self, run_id: str, params: dict):
        cp = self._cp()
        cp.ensure_initialized()
        if not cp.db.get_run(run_id):
            self._json_response({"ok": False, "error": "Run not found"}, status=404)
            return

        raw_cursor = (
            self.headers.get("Last-Event-ID")
            or params.get("cursor", [""])[0]
            or ""
        ).strip()
        try:
            # Validate composite cursor format before sending 200 SSE headers
            if raw_cursor:
                from control_plane.contracts import CompositeCursor
                CompositeCursor.parse(raw_cursor)
        except ValueError as exc:
            self._json_response({"ok": False, "error": str(exc)}, status=400)
            return

        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Content-Type-Options", "nosniff")
        origin = (self.headers.get("Origin") or "").strip().rstrip("/")
        if origin and origin in self._allowed_origins():
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.end_headers()

        def _write_frame(frame_bytes: bytes) -> bool:
            try:
                self.wfile.write(frame_bytes)
                self.wfile.flush()
                return True
            except (BrokenPipeError, ConnectionResetError, OSError):
                return False

        cp.stream_run_sse(run_id, raw_cursor=raw_cursor or None, write_frame=_write_frame)

    def _json_response(self, data, status=200, extra_headers: dict | None = None):
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
        use_gzip = len(body) >= 1024 and self._accepts_gzip()
        payload = gzip.compress(body, compresslevel=4) if use_gzip else body
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        vary_vals = []
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            vary_vals.append("Accept-Encoding")
        origin = (self.headers.get("Origin") or "").strip().rstrip("/")
        if origin and origin in self._allowed_origins():
            self.send_header("Access-Control-Allow-Origin", origin)
            vary_vals.append("Origin")
        if vary_vals:
            self.send_header("Vary", ", ".join(vary_vals))
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self._inject_security_headers()
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        msg = str(args[0]) if args else ""
        if "/api/" in msg and "/api/preview/cdp/input" not in msg and "/api/preview/cdp/inspect" not in msg:
            print(f"  API: {msg}")


# ── Main ───────────────────────────────────────────────────


def _graceful_shutdown_active_jobs(timeout: float = 2.0) -> None:
    """On server shutdown: detach live detached chat workers untouched; interrupt only in-process jobs."""
    done_events: list[threading.Event] = []
    inprocess_chat_ids: list[str] = []
    detached_monitors: list[tuple[threading.Event | None, threading.Thread | None]] = []
    with _CHAT_JOBS_LOCK:
        for jid, j in _CHAT_JOBS.items():
            if j.get("status") in ("running", "cancelling"):
                if j.get("detached"):
                    detached_monitors.append((j.get("_monitor_stop"), j.get("_monitor_thread")))
                else:
                    inprocess_chat_ids.append(jid)
                    ev = j.get("_done_event")
                    if ev is not None:
                        done_events.append(ev)
    # 1) Stop monitor tailers for detached workers WITHOUT signalling or cancelling the workers!
    for stop_ev, _mon_t in detached_monitors:
        if stop_ev is not None:
            stop_ev.set()
    # 2) Gracefully stop any in-process fallback jobs and mark them `interrupted` (NOT `cancelled_by_user`)
    for jid in inprocess_chat_ids:
        try:
            _interrupt_inprocess_chat_job_for_shutdown(jid)
        except Exception:
            pass
    with _ACTIVE_CLI_RUNS_LOCK:
        active_cli_ids = list(_ACTIVE_CLI_RUNS.keys())
    for rid in active_cli_ids:
        try:
            _cancel_active_cli_run(rid)
        except Exception:
            pass
    deadline = time.monotonic() + max(0.0, float(timeout))
    for _stop_ev, mon_t in detached_monitors:
        if mon_t is not None and mon_t.is_alive():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            mon_t.join(timeout=min(0.8, remaining))
    for ev in done_events:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        ev.wait(timeout=remaining)


def _redirect_legacy_launchd_logs() -> None:
    """Move only the legacy launchd streams to WD_BLACK. Leave terminals and pipes alone."""
    if not SF_ROOT.is_relative_to("/Volumes/WD_BLACK"):
        return
    legacy = Path.home() / "Library/Logs/softwarefactory"
    for fd, name in ((1, "dashboard.out.log"), (2, "dashboard.err.log")):
        try:
            redirect = os.path.samefile(fd, legacy / name)
        except OSError:
            continue
        if redirect:
            with (Path("/Volumes/WD_BLACK/System/Logs") / name).open("ab") as stream:
                os.dup2(stream.fileno(), fd)


class IsolatedPreviewProxyHandler(BaseHTTPRequestHandler):
    """Dedicated origin-isolated Preview HTTP listener (default `127.0.0.1:3457`).

    Serves ONLY `preview-<port>.localhost:<PREVIEW_PORT>` (or `p-<port>.<SF_PREVIEW_PUBLIC_DOMAIN>`)
    and requires a valid HMAC ticket minted by Dashboard (`POST /api/preview/ticket`).
    Never accepts or forwards Dashboard `sf_session` cookies.
    """

    def log_message(self, format: str, *args):
        return

    def _send_json(self, obj: dict[str, Any], status: int = 200) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def _parse_cookies(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for part in (self.headers.get("Cookie") or "").split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    def _handle_request(self, method: str) -> None:
        if (self.headers.get("X-SF-Preview-Proxy") or "").strip() == "1":
            self._send_json({"ok": False, "error": "Preview proxy loop detected"}, status=508)
            return
        host_hdr = (self.headers.get("Host") or "").strip()
        parsed_host = preview_browser.parse_preview_host_port(host_hdr)
        if not parsed_host:
            self._send_json(
                {
                    "ok": False,
                    "error": "Misdirected Request: isolated preview requires preview-<port>.localhost host",
                },
                status=421,
            )
            return
        target_port, clean_host = parsed_host
        try:
            valid_port = preview_browser.validate_local_port(target_port)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=403)
            return

        parsed = urlparse(self.path)
        qparams = parse_qs(parsed.query, keep_blank_values=True)
        _, session_secret = _load_auth_config()
        query_ticket = (qparams.get("_sf_ticket") or [""])[0].strip()
        cookie_ticket = self._parse_cookies().get(preview_browser.PREVIEW_COOKIE_NAME, "").strip()

        if query_ticket:
            verified = preview_browser.verify_preview_ticket(
                query_ticket,
                expected_port=valid_port,
                signing_secret=session_secret,
            )
            if not verified:
                self._send_json({"ok": False, "error": "Invalid or expired preview ticket"}, status=403)
                return
            # Strip _sf_ticket from query string, set Host-only HttpOnly preview cookie, and redirect cleanly
            remaining_q = [(k, v) for k, vs in qparams.items() if k != "_sf_ticket" for v in vs]
            clean_path = parsed.path or "/"
            if remaining_q:
                clean_path = f"{clean_path}?{urlencode(remaining_q)}"
            peer_ip = self.client_address[0] if self.client_address else ""
            is_https = peer_ip in ("127.0.0.1", "::1") and (
                (self.headers.get("X-Forwarded-Proto") or "").strip().lower() == "https"
            )
            is_localhost_preview = clean_host.split(":", 1)[0].endswith(".localhost")
            cookie_parts = [
                f"{preview_browser.PREVIEW_COOKIE_NAME}={query_ticket}",
                "Path=/",
                "HttpOnly",
                f"Max-Age={max(60, int(verified['exp'] - time.time()))}",
            ]
            if is_localhost_preview:
                cookie_parts.extend(["SameSite=None", "Secure", "Partitioned"])
            else:
                cookie_parts.append("SameSite=Lax")
                if is_https:
                    cookie_parts.append("Secure")
            self.send_response(302)
            self.send_header("Set-Cookie", "; ".join(cookie_parts))
            self.send_header("Location", clean_path)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        verified = preview_browser.verify_preview_ticket(
            cookie_ticket,
            expected_port=valid_port,
            signing_secret=session_secret,
        )
        if not verified:
            self._send_json({"ok": False, "error": "Preview authentication ticket required"}, status=403)
            return

        # Serve exact virtual inspector assets strictly AFTER host, port, and HMAC ticket verification
        if method in ("GET", "HEAD") and parsed.path in (
            preview_browser.INSPECTOR_JS_PATH,
            preview_browser.INSPECTOR_CSS_PATH,
        ):
            is_js = parsed.path == preview_browser.INSPECTOR_JS_PATH
            asset_bytes = (
                preview_browser.build_inspector_bridge_js()
                if is_js
                else preview_browser.INSPECTOR_BRIDGE_CSS
            ).encode("utf-8")
            ctype = "application/javascript; charset=utf-8" if is_js else "text/css; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(asset_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if verified.get("dashboard_origin"):
                self.send_header("Content-Security-Policy", f"frame-ancestors {verified['dashboard_origin']}")
            self.end_headers()
            if method != "HEAD":
                try:
                    self.wfile.write(asset_bytes)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
            return

        req_body: bytes | None = None
        if method in ("POST", "PUT", "PATCH", "DELETE"):
            try:
                length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                self._send_json({"ok": False, "error": "Invalid Content-Length"}, status=400)
                return
            if length < 0 or length > 16 * 1024 * 1024:
                self._send_json({"ok": False, "error": "Request body too large"}, status=413)
                return
            req_body = self.rfile.read(length) if length > 0 else b""

        peer_ip = self.client_address[0] if self.client_address else ""
        scheme = (
            "https"
            if peer_ip in ("127.0.0.1", "::1") and (self.headers.get("X-Forwarded-Proto") or "").strip().lower() == "https"
            else "http"
        )
        isolated_origin = f"{scheme}://{clean_host}"
        target_path_with_qs = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        req_hdrs = {k: v for k, v in self.headers.items()}
        status, resp_headers, resp_body = preview_browser.proxy_local_http(
            valid_port,
            method,
            target_path_with_qs,
            req_hdrs,
            req_body,
            inject_inspector=(method == "GET"),
            dashboard_origin=verified["dashboard_origin"],
            isolated_origin=isolated_origin,
        )
        self.send_response(status)
        has_cl = False
        for k, v in resp_headers:
            if k.lower() == "content-length":
                has_cl = True
            self.send_header(k, v)
        if not has_cl:
            self.send_header("Content-Length", str(len(resp_body)))
        self.end_headers()
        if method != "HEAD" and resp_body:
            try:
                self.wfile.write(resp_body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def do_GET(self):
        self._handle_request("GET")

    def do_HEAD(self):
        self._handle_request("HEAD")

    def do_POST(self):
        self._handle_request("POST")

    def do_PUT(self):
        self._handle_request("PUT")

    def do_PATCH(self):
        self._handle_request("PATCH")

    def do_DELETE(self):
        self._handle_request("DELETE")

    def do_OPTIONS(self):
        self._handle_request("OPTIONS")


if __name__ == "__main__":
    _redirect_legacy_launchd_logs()
    start_auto_watcher()
    def _prewarm_boot_caches() -> None:
        for _fn in (api_storage_summary, _get_factory_health_cached):
            try:
                _fn()
            except Exception:
                pass
    threading.Thread(target=_prewarm_boot_caches, daemon=True, name="BootCachePrewarm").start()
    try:
        cp_rt = get_control_plane()
        cp_init = cp_rt.ensure_initialized()
        reattached_chats = _reattach_detached_chat_jobs(cp_rt)
        if reattached_chats:
            print(f"   Reattached detached chat jobs: {reattached_chats}")
        if cp_rt.sandbox_gate.enabled and not cp_rt.sandbox_gate.verified:
            try:
                sb_rep = cp_rt.sandbox_gate.verify(base_dir=cp_rt.guard.config.review_snapshots_dir)
                print(
                    f"   Sandbox Gate: {'Verified' if sb_rep.get('ok') else 'Unverified'} "
                    f"({len(sb_rep.get('checks') or [])} checks)"
                )
            except Exception as sb_exc:
                print(f"   ⚠️ Sandbox Gate verification skipped: {sb_exc}")
        cp_rt.start_maintenance_scheduler(interval_seconds=float(os.environ.get("SF_MAINTENANCE_INTERVAL_SECONDS", "1800")))
        cp_rt.missions.start_scheduler(poll_interval_seconds=float(os.environ.get("SF_MISSION_POLL_SECONDS", "15")))
        cp_rt.kaizen.start_scheduler(poll_interval_seconds=float(os.environ.get("SF_KAIZEN_POLL_SECONDS", "30")))
        print(f"   Control Plane: ready ({cp_init.get('reconciliation', {})})")
        if os.environ.get("SF_DISABLE_TELEGRAM_AGENT", "").strip() != "1":
            try:
                tg_cfg = tool_connectors.resolve_factory_telegram_agent_config()
                if tg_cfg.get("configured") and tg_cfg.get("enabled"):
                    tg_start = get_telegram_agent().start(announce=False)
                    print(
                        f"   Telegram Agent: {'active' if tg_start.get('ok') else 'deferred'} "
                        f"({tg_cfg.get('username') or tg_cfg.get('profile_id') or 'env'} · admin={','.join(tg_cfg.get('admin_ids') or [])})"
                    )
            except Exception as tg_exc:
                print(f"   ⚠️ Telegram Agent auto-start skipped: {tg_exc}")
    except Exception as exc:
        print(f"   ⚠️ Control Plane init deferred: {exc}")
    print("🏭 Software Factory Dashboard v2")
    print(f"   http://{BIND_HOST}:{PORT}")
    print(f"   Root: {SF_ROOT}")
    print(f"   Auto-Watcher: active (every {WATCHER_STATE['interval_seconds']}s, read-only)")
    print("   Press Ctrl+C to stop\n")
    ThreadingHTTPServer.allow_reuse_address = True
    ThreadingHTTPServer.daemon_threads = True
    server = ThreadingHTTPServer((BIND_HOST, PORT), DashboardHandler)
    _write_healthz_token_file()
    if "cp_init" in globals() and cp_init.get("ok"):
        cp_rt.deploy_coord.clear_on_boot(current_sha=cp_rt.boot_sha)
    preview_server = None
    try:
        preview_server = ThreadingHTTPServer((PREVIEW_BIND_HOST, PREVIEW_PORT), IsolatedPreviewProxyHandler)
        threading.Thread(target=preview_server.serve_forever, daemon=True, name="IsolatedPreviewProxy").start()
        print(f"   Isolated Preview Proxy: http://preview-<port>.localhost:{PREVIEW_PORT}")
    except OSError as prev_exc:
        print(f"   ⚠️ Isolated Preview Proxy port {PREVIEW_PORT} unavailable (CDP stream remains available): {prev_exc}")
    try:
        brk = mcp_broker.start_broker()
        print(f"   Local MCP Tool Broker: {brk.url} (loopback, per-run bearer token)")
    except Exception as brk_exc:
        print(f"   ⚠️ Local MCP Tool Broker unavailable: {brk_exc}")
    _shutdown_started = threading.Event()

    def _handle_sigterm(_signum, _frame):
        if not _shutdown_started.is_set():
            _shutdown_started.set()
            threading.Thread(target=server.shutdown, daemon=True, name="ServerShutdown").start()
            if preview_server is not None:
                threading.Thread(target=preview_server.shutdown, daemon=True, name="PreviewShutdown").start()

    signal.signal(signal.SIGTERM, _handle_sigterm)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        print("\n👋 Dashboard stopped")
        if preview_server is not None:
            try:
                preview_server.shutdown()
                preview_server.server_close()
            except Exception:
                pass
        try:
            mcp_broker.stop_broker()
        except Exception:
            pass
        _graceful_shutdown_active_jobs(timeout=2.0)
        preview_browser.get_cdp_manager().stop_session()
        cli_adapters.shutdown_persistent_sessions()
        if _TELEGRAM_AGENT is not None:
            _TELEGRAM_AGENT.stop(timeout=2.0)
        if _CONTROL_PLANE is not None:
            _CONTROL_PLANE.shutdown()
        _cleanup_healthz_token_file()
        server.server_close()
