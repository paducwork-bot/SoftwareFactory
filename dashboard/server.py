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

import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

SF_ROOT = Path(os.environ.get("SF_ROOT") or Path(__file__).resolve().parent.parent)
if str(SF_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "scripts"))
if str(SF_ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "dashboard"))
import factory_health  # noqa: E402
import project_scanner  # noqa: E402
import cli_adapters  # noqa: E402
import tool_connectors  # noqa: E402
import workspace_api  # noqa: E402
import preview_browser  # noqa: E402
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
from control_plane.planning_chat import normalize_planning_config  # noqa: E402
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402
from routes import chat as chat_routes  # noqa: E402
from routes import control_plane as control_plane_routes  # noqa: E402
from routes import projects as projects_routes  # noqa: E402

_LOGGER = logging.getLogger("sf.dashboard")

_CONTROL_PLANE_LOCK = threading.Lock()
_CONTROL_PLANE: ControlPlaneRuntime | None = None

_CHAT_JOBS_LOCK = threading.Lock()
_CHAT_JOBS: dict[str, dict] = {}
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
        "stream_text": job.get("stream_text") or "",
        "stream_thoughts": job.get("stream_thoughts") or "",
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
        "messages_posted": int(job.get("messages_posted") or 0),
        "elapsed_ms": max(0, elapsed_ms),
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
        )
        return True
    except Exception as exc:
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
        cp.db.update_chat_job(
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
        return True
    except Exception as exc:
        _record_chat_job_persist_error(job_id=target_job_id, op=op_name, state_rev=state_rev, exc=exc)
        return False


def _cancel_chat_job(conversation_id: str, job_id: str) -> dict | None:
    cp_ref = None
    persist_snapshot = None
    with _CHAT_JOBS_LOCK:
        job = _CHAT_JOBS.get(job_id)
        if not job or job.get("conversation_id") != conversation_id:
            return None
        if job.get("status") == "running":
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
    with _CHAT_JOBS_LOCK:
        candidates = (
            [_CHAT_JOBS[job_id]]
            if (job_id and job_id in _CHAT_JOBS and _CHAT_JOBS[job_id].get("conversation_id") == conversation_id)
            else reversed(list(_CHAT_JOBS.values()))
        )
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


def _get_active_chat_job_for_conv(conversation_id: str) -> dict | None:
    with _CHAT_JOBS_LOCK:
        for job in reversed(list(_CHAT_JOBS.values())):
            if job.get("conversation_id") == conversation_id and job.get("status") in ("running", "cancelling"):
                return _serialize_chat_job(job)
    return None


def _list_active_chat_jobs(project_slug: str = "") -> list[dict]:
    slug_filter = str(project_slug or "").strip()
    out: list[dict] = []
    with _CHAT_JOBS_LOCK:
        for job in reversed(list(_CHAT_JOBS.values())):
            if job.get("status") not in ("running", "cancelling"):
                continue
            if slug_filter and (job.get("project_slug") or "") != slug_filter:
                continue
            out.append(_serialize_chat_job(job))
    return out


def _cancel_chat_job_by_id(job_id: str) -> dict | None:
    cp_ref = None
    persist_snapshot = None
    with _CHAT_JOBS_LOCK:
        job = _CHAT_JOBS.get(job_id)
        if not job:
            return None
        if job.get("status") == "running":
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
    if persist_snapshot is not None:
        _persist_chat_job_update(cp_ref, snapshot=persist_snapshot, only_if_active=True)
    return serialized


def _execute_tracked_cli_prompt(body: dict, *, cp: ControlPlaneRuntime | None = None) -> dict:
    """Wrap direct `/api/ai-cli/run` execution with unified ResourceGovernor slot admission & cancellation."""
    run_id = f"clirun-{secrets.token_hex(6)}"
    cancel_ev = threading.Event()
    now_mono = time.monotonic()
    started_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    prompt_raw = str(body.get("prompt") or "").strip()
    prompt_preview = prompt_raw.splitlines()[0][:140] if prompt_raw else ""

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
            if prog.get("model") and not cur.get("model"):
                cur["model"] = str(prog["model"])[:100]
            if prog.get("stage"):
                cur["stage"] = str(prog["stage"])[:140]
            if prog.get("step"):
                cur["steps"] = int(cur.get("steps") or 0) + 1

    try:
        return cli_adapters.execute_prompt(body, cancel_event=cancel_ev, on_progress=_on_prog)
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

    for j in _list_active_chat_jobs(project_slug=slug_filter):
        is_plan = j.get("mode") == "planning"
        unified.append({
            "id": j["job_id"],
            "source": "chat_job",
            "kind": "planning" if is_plan else "chat_qa",
            "project_slug": j.get("project_slug") or "",
            "project_name": j.get("project_name") or j.get("project_slug") or "",
            "feature_id": j.get("feature_id") or "",
            "conversation_id": j.get("conversation_id") or "",
            "conversation_title": j.get("conversation_title") or "",
            "prompt_preview": j.get("prompt_preview") or "",
            "execution_profile": "planning" if is_plan else "investigate",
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

    unified.sort(key=lambda item: str(item.get("started_at") or ""), reverse=True)
    return unified


def _cancel_unified_active_run(cp: ControlPlaneRuntime, run_id: str) -> dict | None:
    chat_res = _cancel_chat_job_by_id(run_id)
    if chat_res is not None:
        return {"source": "chat_job", "id": run_id, "job": chat_res}
    cli_res = _cancel_active_cli_run(run_id)
    if cli_res is not None:
        return {"source": "cli_playground", "id": run_id, "run": cli_res}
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
        "codex_local": "`gpt-5.6-sol`, `gpt-5.5`",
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
) -> str:
    """Return token-efficient instructions for SoftwareFactory declarative visual blocks."""
    mode = normalize_visual_mode(visual_mode, project_slug)
    if mode == "off":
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
    r"|no\s+conversation\s+found"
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
    haystack = "\n".join(str(run.get(k) or "") for k in ("error", "raw_stderr", "raw_stdout"))
    return bool(_STALE_SESSION_ERR_RE.search(haystack))


def _make_chat_qa_responder(
    *,
    cp: ControlPlaneRuntime | None = None,
    cancel_event: threading.Event | None = None,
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
        visual_mode = normalize_visual_mode(handoff_ctx.get("visual_mode"), slug)
        is_review = exec_mode == "review"
        mode_labels = {
            "review": "Request Review",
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

        def _build_prompt(use_resume: bool, ctx_text: str) -> str:
            if use_resume:
                if is_review:
                    mode_tag = "Mode: Request Review (read-only) — inspect, analyze, and propose changes/plan for user approval without modifying files"
                elif exec_mode == "turbo":
                    mode_tag = "Mode: Turbo (full-auto) — execute end-to-end autonomously (edit files, run commands/tests, verify)"
                else:
                    mode_tag = "Mode: Auto (workspace) — inspect, edit files, and run safe workspace commands as needed"
                viz_instr = build_visual_prompt_instruction(slug, visual_mode, compact=True)
                viz_block = f"\n\n{viz_instr}" if viz_instr else ""
                return (
                    f"[SoftwareFactory · project `{slug}` · {mode_tag}] "
                    f"Respond in the user's language using concise Markdown.{viz_block}\n\n"
                    f"{content}"
                )
            if is_review:
                mode_instruction = (
                    "Mode: Request Review (Read-only). Inspect files and analyze the codebase as needed, "
                    "then present a clear diagnosis, plan, or proposed diff for the user to review before applying changes. "
                    "Do NOT modify or create repository files and do NOT run mutating commands. "
                    "Reply in the same language as the user using clean Markdown."
                )
            elif exec_mode == "turbo":
                mode_instruction = (
                    "Mode: Turbo (Full Auto). Execute the user's request end-to-end autonomously inside the workspace: "
                    "inspect, edit/create files, run build/test commands, fix errors, and verify the result without waiting "
                    "for intermediate confirmations. Follow repository rules strictly. "
                    "Reply in the same language as the user using clean Markdown."
                )
            else:
                mode_instruction = (
                    "Mode: Auto (Workspace). You may answer questions, inspect files, edit/create files, and run safe "
                    "workspace build/test commands as needed to fulfill the user's request. Keep changes minimal, clean, "
                    "and well-verified. Reply in the same language as the user using clean Markdown."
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
            parts = ["\n".join(header_lines)]
            viz_instr = build_visual_prompt_instruction(slug, visual_mode, compact=False)
            if viz_instr:
                parts.append(f"## Visual Report & Slide Templates\n{viz_instr}")
            if ctx_text:
                parts.append(f"## Compiled Project & Thread Context\n{ctx_text}")
            parts.append(f"## Current User Message\n{content}")
            return "\n\n".join(parts)

        prompt = _build_prompt(bool(resume_sid), prompt_ctx)

        if on_progress is not None:
            try:
                on_progress({"stage": f"Đang khởi chạy {adapter_id} ({mode_label})...", "step": False})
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
        run = cli_adapters.execute_prompt(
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
            },
            cancel_event=cancel_event,
            on_progress=on_progress,
        )

        # Automatic self-healing when a previously valid CLI session no longer exists:
        # drop stale session_id, recompile full thread context if fastpath skipped it, and retry once.
        session_reset = False
        if resume_sid and _is_stale_session_error(run):
            session_reset = True
            if adapter_id == "agy_local" and conv_id:
                try:
                    cli_adapters._AGY_POOL.close_conversation(conv_id)
                except Exception:
                    pass
            fallback_ctx = prompt_ctx
            if not fallback_ctx and cp is not None and conv_id:
                try:
                    det = cp.chat.get_conversation_detail(conv_id)
                    msgs = det["messages"] if det else []
                    recompiled = cp.compiler.compile_context(
                        project_dir=cwd,
                        project_slug=slug,
                        feature_id=feature_id,
                        execution_profile=str(handoff_ctx.get("execution_profile") or "build"),
                        conversation_history=msgs,
                        token_budget=int(compiled.get("budget_tokens") or 6000),
                        custom_instructions=content,
                    )
                    fallback_ctx = str(recompiled.get("prompt_context") or "").strip()
                except Exception:
                    fallback_ctx = prompt_ctx
            if on_progress is not None:
                try:
                    on_progress({
                        "stage": f"Phiên {adapter_id} cũ không còn tồn tại — đang tạo phiên mới với đầy đủ ngữ cảnh...",
                        "step": False,
                    })
                except Exception:
                    pass
            retry_prompt = _build_prompt(False, fallback_ctx)
            run = cli_adapters.execute_prompt(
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
                },
                cancel_event=cancel_event,
                on_progress=on_progress,
            )

        run_sid = str(run.get("session_id") or "").strip()
        if session_reset:
            returned_sid = run_sid if (run.get("ok") and is_real_cli_session_id(run_sid)) else ""
        else:
            returned_sid = run_sid or raw_sid
        used_model = str(run.get("model") or req_model or "").strip()

        # Record conversational turn into unified Control Plane `runs` ledger for KPI & daily budgets
        if cp is not None and proj.get("project_id"):
            cp.db.record_conversational_run(
                project_id=str(proj["project_id"]),
                feature_id=feature_id,
                conversation_id=conv_id or None,
                adapter_id=adapter_id,
                model=used_model,
                run_kind="chat_qa",
                title=content[:100] or "Chat Q&A",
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
        if run.get("cancelled"):
            return {
                "reply": "⏹️ Đã dừng xử lý theo yêu cầu.",
                "native_session_id": returned_sid,
                "model": used_model,
                "cancelled": True,
                "reset_session": session_reset,
            }
        if run.get("ok"):
            reply = str(run.get("reply") or "").strip()
            if not reply:
                reply = str(run.get("raw_stdout") or "").strip()[:4000] or f"({adapter_id} completed with empty output)"
            return {
                "reply": reply,
                "native_session_id": returned_sid,
                "model": used_model,
                "reset_session": session_reset,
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
            "native_session_id": returned_sid,
            "model": used_model,
            "reset_session": session_reset,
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


def _make_planning_agent_responder(*, cp: ControlPlaneRuntime | None = None, timeout_seconds: int | None = None):
    """Bridge one Multi-Agent Planning turn to a verified local CLI adapter (strictly read-only)
    preserving per-participant session_id across rounds and recording token telemetry."""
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

        if on_prog is not None:
            try:
                on_prog({"stage": f"Đang khởi chạy {adapter_id}...", "step": False})
            except Exception:
                pass

        eff_timeout = (
            int(timeout_seconds)
            if timeout_seconds is not None
            else cli_adapters.resolve_effective_timeout(adapter_id, default_seconds=420)
        )
        run = cli_adapters.execute_prompt(
            {
                "adapter_id": adapter_id,
                "prompt": prompt,
                "model": req_model,
                "cwd": cwd,
                "project_slug": slug,
                "conversation_id": f"{conv_id}:{participant.get('id', '')}" if conv_id else "",
                "session_id": resume_sid,
                "timeout_seconds": eff_timeout,
                "readonly": True,
            },
            cancel_event=cancel_ev,
            on_progress=on_prog,
        )

        used_model = str(run.get("model") or req_model or "").strip()
        returned_sid = str(run.get("session_id") or "").strip() or resume_sid

        if cp is not None and proj.get("project_id"):
            cp.db.record_conversational_run(
                project_id=str(proj["project_id"]),
                feature_id=turn_ctx.get("feature_id"),
                conversation_id=conv_id or None,
                adapter_id=adapter_id,
                model=used_model,
                run_kind="planning_turn",
                title=f"Planning · {participant.get('name') or adapter_id} ({turn_ctx.get('phase') or 'debate'})",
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

        if run.get("cancelled"):
            return {
                "ok": False,
                "cancelled": True,
                "reply": "⏹️ Đã dừng xử lý theo yêu cầu.",
                "model": used_model,
                "session_id": returned_sid,
                "usage": run.get("usage") or {},
            }
        if run.get("ok"):
            reply = str(run.get("reply") or "").strip()
            if not reply:
                reply = str(run.get("raw_stdout") or "").strip()[:4000] or f"({adapter_id} completed with empty output)"
            return {"ok": True, "reply": reply, "model": used_model, "session_id": returned_sid, "usage": run.get("usage") or {}}

        err = str(run.get("error") or f"exit code {run.get('exit_code')}").strip()
        stderr_hint, partial_reply = _format_cli_failure_details(run)
        agent_name = str(participant.get("name") or adapter_id)
        err_md = (
            f"**⚠️ {agent_name} (`{adapter_id}`"
            + (f" · `{used_model}`" if used_model else "")
            + ") gặp lỗi khi tham gia thảo luận**\n\n"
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
    visual_mode: str | None = None,
) -> dict:
    """Validate conversation & adapter/roster immediately, then run chat turn in a background thread."""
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
    is_planning = str(mode or "").strip().lower() == "planning"
    resolved_exec_mode = "planning" if is_planning else (cli_adapters.normalize_execution_mode(mode) or "auto")
    norm_plan_cfg: dict | None = None

    if is_planning:
        effective_raw_cfg = planning_config if planning_config is not None else conv.get("planning_config")
        norm_plan_cfg = normalize_planning_config(
            effective_raw_cfg,
            verified_adapters=cp.db.list_adapter_capabilities(),
            allowed_adapters=policy.get("allowed_adapters") or None,
        )
        lead_p = next((p for p in norm_plan_cfg["participants"] if p.get("is_lead")), norm_plan_cfg["participants"][0])
        resolved_adapter = str(lead_p["adapter_id"])
        resolved_model = str(lead_p.get("model") or "")
        initial_participants_status = [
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
            for p in norm_plan_cfg["participants"]
        ]
        total_rounds = int(norm_plan_cfg.get("max_rounds") or 5)
    else:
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
    job_id = f"chatjob-{secrets.token_hex(6)}"
    now_mono = time.monotonic()

    # Check conversation busy state first (409) before consuming a global ResourceGovernor slot
    with _CHAT_JOBS_LOCK:
        for existing in _CHAT_JOBS.values():
            if existing.get("conversation_id") == conversation_id and existing.get("status") in ("running", "cancelling"):
                raise RuntimeError("Cuộc hội thoại này đang có một yêu cầu đang xử lý. Hãy chờ hoặc bấm Dừng.")

    slot_lease = cp.governor.try_acquire_slot(
        "planning" if is_planning else "chat",
        job_id,
        metadata={"conversation_id": conversation_id, "project_slug": str(proj.get("slug") or "")},
    )

    try:
        with _CHAT_JOBS_LOCK:
            for existing in _CHAT_JOBS.values():
                if existing.get("conversation_id") == conversation_id and existing.get("status") in ("running", "cancelling"):
                    raise RuntimeError("Cuộc hội thoại này đang có một yêu cầu đang xử lý. Hãy chờ hoặc bấm Dừng.")
            job = {
                "job_id": job_id,
                "conversation_id": conversation_id,
                "project_slug": str(proj.get("slug") or ""),
                "project_name": str(proj.get("display_name") or proj.get("slug") or ""),
                "feature_id": str(feature_id or ""),
                "conversation_title": str(conv.get("title") or "")[:120],
                "prompt_preview": (content.strip().splitlines()[0][:140] if content.strip() else ""),
                "started_at_iso": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "status": "running",
                "mode": "planning" if is_planning else "standard",
                "execution_mode": resolved_exec_mode,
                "adapter_id": resolved_adapter,
                "model": resolved_model,
                "stage": (
                    f"Khởi tạo nhóm Planning ({len(initial_participants_status)} agents)..."
                    if is_planning
                    else "Đang tổng hợp ngữ cảnh dự án..."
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
                "planning_phase": "opening" if is_planning else "",
                "planning_round": 1 if is_planning else 0,
                "planning_total_rounds": total_rounds,
                "participants_status": initial_participants_status,
                "messages_posted": 0,
                "started_at": time.time(),
                "started_mono": now_mono,
                "finished_at": None,
                "finished_at_iso": None,
                "finished_mono": None,
                "cancel_event": cancel_ev,
                "error": "",
                "result": None,
                "_cp": cp,
                "_done_event": threading.Event(),
            }
            _CHAT_JOBS[job_id] = job
            _prune_chat_jobs_locked()
            initial_started_iso = job["started_at_iso"]
            initial_mode = job["mode"]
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

    def _on_progress(prog: dict) -> None:
        with _CHAT_JOBS_LOCK:
            j = _CHAT_JOBS.get(job_id)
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
                _push_chat_job_event_locked(j, "tool", {"tool": te, "stage": j["stage"], "steps": j["steps"]})

            td = prog.get("thought_delta")
            if isinstance(td, str) and td:
                cur_th = str(j.get("stream_thoughts") or "")
                j["stream_thoughts"] = (cur_th + td)[-16_000:]
                _push_chat_job_event_locked(j, "thought", {"delta": td, "stage": j["stage"]})

            delta = prog.get("text_delta")
            if isinstance(delta, str) and delta:
                reset_stream = bool(prog.get("replace_text")) or (bool(j.get("saw_tool_since_text")) and bool(delta.strip()))
                if reset_stream:
                    j["stream_text"] = delta
                    j["saw_tool_since_text"] = False
                else:
                    j["stream_text"] = (str(j.get("stream_text") or "") + delta)[-120_000:]
                _push_chat_job_event_locked(j, "delta", {"delta": delta, "reset": reset_stream, "stage": j["stage"]})
            elif not te and not td and prog.get("stage"):
                _push_chat_job_event_locked(j, "stage", {"stage": j["stage"], "steps": j["steps"], "preview": j["preview"]})

    def _on_planning_event(ev: dict) -> None:
        with _CHAT_JOBS_LOCK:
            j = _CHAT_JOBS.get(job_id)
            if not j or j.get("status") not in ("running", "cancelling"):
                return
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
            if ev.get("step") or ev.get("event") == "agent_done":
                j["steps"] = int(j.get("steps") or 0) + 1
            _push_chat_job_event_locked(j, "planning", {
                "phase": j["planning_phase"],
                "round": j["planning_round"],
                "total_rounds": j["planning_total_rounds"],
                "participants_status": [dict(p) for p in (j.get("participants_status") or [])],
                "messages_posted": j["messages_posted"],
                "stage": j["stage"],
                "steps": j["steps"],
            })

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
        cur_is_planning = is_planning

        try:
            while True:
                if cur_is_planning:
                    res = cp.chat.send_planning_message(
                        conversation_id=conversation_id,
                        content=cur_content,
                        planning_config=cur_plan_cfg,
                        feature_id=cur_feat,
                        agent_responder=_make_planning_agent_responder(cp=cp) if use_real_cli else None,
                        cancel_event=cancel_ev,
                        on_event=_on_planning_event,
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
                            on_progress=_on_progress,
                        ) if use_real_cli else None,
                        work_item_executor=_make_chat_work_item_executor(cp) if use_real_cli else None,
                    )

                # Atomically pop next queued follow-up OR transition to terminal state
                # within a single _CHAT_JOBS_LOCK acquisition (eliminates TOCTOU message drop).
                next_q = None
                next_content = ""
                next_mode = cur_mode
                next_adapter = cur_adapter
                next_model = cur_model
                next_is_planning = cur_is_planning
                continue_snapshot: dict | None = None
                terminal_snapshot: dict | None = None
                with _CHAT_JOBS_LOCK:
                    j = _CHAT_JOBS.get(job_id)
                    if j:
                        is_cancelled = (
                            cancel_ev.is_set()
                            or bool(res.get("cancelled"))
                            or j.get("status") == "cancelling"
                        )
                        is_failed = (not is_cancelled) and cur_is_planning and not res.get("ok", True)
                        q_list = j.get("queued_followups") or []
                        if not is_cancelled and not is_failed and q_list:
                            next_q = q_list.pop(0)
                            next_content = str(next_q.get("content") or "")
                            next_mode = str(next_q.get("mode") or cur_mode)
                            next_adapter = str(next_q.get("adapter_id") or cur_adapter)
                            next_model = str(next_q.get("model") or cur_model)
                            next_is_planning = next_mode.strip().lower() == "planning"
                            j["stream_text"] = ""
                            j["stream_thoughts"] = ""
                            j["tool_events"] = []
                            j["saw_tool_since_text"] = False
                            j["mode"] = "planning" if next_is_planning else "standard"
                            j["execution_mode"] = (
                                "planning"
                                if next_is_planning
                                else (cli_adapters.normalize_execution_mode(next_mode) or "auto")
                            )
                            j["adapter_id"] = next_adapter
                            if next_model:
                                j["model"] = next_model
                            j["prompt_preview"] = (
                                next_content.strip().splitlines()[0][:140] if next_content.strip() else ""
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
                            dropped_previews = [
                                str(item.get("content") or "").strip().splitlines()[0][:100]
                                for item in dropped_items[:5]
                                if str(item.get("content") or "").strip()
                            ]
                            j["queued_followups"] = []
                            j["dropped_queued_count"] = dropped_count
                            j["dropped_queued_previews"] = dropped_previews
                            if is_cancelled:
                                j["status"] = "cancelled"
                                j["stage"] = (
                                    f"Đã dừng (hủy {dropped_count} tin nhắn chờ trong hàng đợi)"
                                    if dropped_count > 0
                                    else "Đã dừng"
                                )
                                j["interrupted_reason"] = j.get("error") or "cancelled_by_user"
                            elif is_failed:
                                j["status"] = "failed"
                                j["error"] = str(res.get("error") or "Phiên Planning thất bại")[:300]
                                j["stage"] = "Lỗi xử lý"
                                j["interrupted_reason"] = j["error"]
                            else:
                                j["status"] = "completed"
                                j["stage"] = "Hoàn tất"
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
                    cur_profile = next_q.get("execution_profile") or cur_profile
                    cur_feat = next_q.get("feature_id") or cur_feat
                    if next_q.get("visual_mode") is not None:
                        cur_visual_mode = next_q.get("visual_mode")
                    cur_is_planning = next_is_planning
                    continue

                if terminal_snapshot is not None:
                    _persist_chat_job_update(
                        cp,
                        snapshot=terminal_snapshot,
                        only_if_active=False,
                    )
                    with _CHAT_JOBS_LOCK:
                        j_done = _CHAT_JOBS.get(job_id)
                        if j_done:
                            _push_chat_job_event_locked(j_done, "done", _serialize_chat_job(j_done))
                break
        except Exception as exc:
            err_status = "cancelled" if cancel_ev.is_set() else "failed"
            err_msg = str(exc)[:300]
            err_snapshot: dict | None = None
            with _CHAT_JOBS_LOCK:
                j = _CHAT_JOBS.get(job_id)
                if j:
                    q_list = j.get("queued_followups") or []
                    dropped_items = list(q_list)
                    dropped_count = len(dropped_items)
                    dropped_previews = [
                        str(item.get("content") or "").strip().splitlines()[0][:100]
                        for item in dropped_items[:5]
                        if str(item.get("content") or "").strip()
                    ]
                    j["queued_followups"] = []
                    j["dropped_queued_count"] = dropped_count
                    j["dropped_queued_previews"] = dropped_previews
                    j["status"] = err_status
                    j["error"] = err_msg
                    j["interrupted_reason"] = err_msg
                    j["stage"] = (
                        f"Đã dừng (hủy {dropped_count} tin nhắn chờ trong hàng đợi)"
                        if (j["status"] == "cancelled" and dropped_count > 0)
                        else "Lỗi xử lý"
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
                j_done = _CHAT_JOBS.get(job_id)
                if j_done:
                    _push_chat_job_event_locked(j_done, "done", _serialize_chat_job(j_done))
        finally:
            _release_slot_once()
            with _CHAT_JOBS_LOCK:
                j_fin = _CHAT_JOBS.get(job_id)
                done_ev = j_fin.get("_done_event") if j_fin else None
            if done_ev is not None:
                done_ev.set()
            try:
                cp.run_manager.dispatch_queued()
            except Exception:
                pass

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
            j_fail["dropped_queued_previews"] = [
                str(item.get("content") or "").strip().splitlines()[0][:100]
                for item in dropped_items[:5]
                if str(item.get("content") or "").strip()
            ]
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
        if done_ev is not None:
            done_ev.set()
        try:
            cp.run_manager.dispatch_queued()
        except Exception:
            pass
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
PORT = 3456
BIND_HOST = os.environ.get("SF_DASHBOARD_BIND", "127.0.0.1")
MAX_POST_BYTES = 256 * 1024
SESSION_COOKIE_NAME = "sf_session"
SESSION_TTL_SECONDS = 30 * 24 * 3600
_FALLBACK_SESSION_SECRET = secrets.token_hex(32)
_AUTH_RATE_LOCK = threading.Lock()
_AUTH_FAILURES: dict[str, list[float]] = {}
AUTH_MAX_FAILURES = 10
AUTH_WINDOW_SECONDS = 15 * 60

LOGIN_PAGE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Login — SoftwareFactory Dashboard</title>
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
  <form class="card" id="login-form" autocomplete="off">
    <div class="brand"><span>🏭</span><span>SoftwareFactory</span></div>
    <div class="sub">Nhập mật khẩu để truy cập Dashboard</div>
    <label for="pw">Password</label>
    <input id="pw" name="password" type="password" placeholder="••••••••" autofocus required>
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
form.addEventListener('submit',async(e)=>{
  e.preventDefault();
  err.textContent='';
  btn.disabled=true;
  try{
    const r=await fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:pw.value})});
    const d=await r.json().catch(()=>({ok:false,error:'Login failed'}));
    if(r.ok&&d.ok){window.location.href='/';return;}
    err.textContent=d.error||'Mật khẩu không đúng';
    pw.select();
  }catch(_){
    err.textContent='Không kết nối được server';
  }finally{
    btn.disabled=false;
  }
});
</script>
</body>
</html>
"""


_AUTH_CACHE_LOCK = threading.Lock()
_AUTH_CACHE: dict[str, Any] = {"mtime": -1.0, "size": -1, "password": "", "secret": ""}


def _load_auth_config() -> tuple[str, str]:
    """Return (password, session_secret). Empty password means auth is disabled.
    Cached by file mtime+size; fails closed if an existing auth file is unreadable/corrupt."""
    env_pw = os.environ.get("SF_DASHBOARD_PASSWORD", "")
    env_sec = os.environ.get("SF_DASHBOARD_SESSION_SECRET", "")
    file_pw = ""
    file_sec = ""
    if AUTH_CONFIG_PATH.is_file():
        try:
            st = AUTH_CONFIG_PATH.stat()
            with _AUTH_CACHE_LOCK:
                if _AUTH_CACHE["mtime"] == st.st_mtime and _AUTH_CACHE["size"] == st.st_size:
                    file_pw = _AUTH_CACHE["password"]
                    file_sec = _AUTH_CACHE["secret"]
                else:
                    cfg = json.loads(AUTH_CONFIG_PATH.read_text(encoding="utf-8"))
                    if not isinstance(cfg, dict):
                        raise ValueError("Invalid auth config format")
                    file_pw = str(cfg.get("password") or "")
                    file_sec = str(cfg.get("session_secret") or "")
                    _AUTH_CACHE.update({"mtime": st.st_mtime, "size": st.st_size, "password": file_pw, "secret": file_sec})
        except (OSError, json.JSONDecodeError, ValueError):
            with _AUTH_CACHE_LOCK:
                # Fail closed: retain last valid password or force unmatchable sentinel when auth file exists but is corrupt
                file_pw = _AUTH_CACHE["password"] or secrets.token_hex(32)
                file_sec = _AUTH_CACHE["secret"] or _FALLBACK_SESSION_SECRET
    password = env_pw or file_pw
    secret = env_sec or file_sec or _FALLBACK_SESSION_SECRET
    return password, secret


def _make_session_token(secret: str, ttl: int = SESSION_TTL_SECONDS) -> str:
    exp = int(time.time()) + ttl
    payload = f"sf:{exp}"
    sig = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def _verify_session_token(token: str, secret: str) -> bool:
    if not token or "." not in token:
        return False
    exp_str, sig = token.split(".", 1)
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    payload = f"sf:{exp}"
    expected = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def _check_rate_limit(client_ip: str) -> bool:
    """Return True if request is allowed, False if rate-limited."""
    now = time.time()
    with _AUTH_RATE_LOCK:
        stamps = [t for t in _AUTH_FAILURES.get(client_ip, []) if (now - t) < AUTH_WINDOW_SECONDS]
        _AUTH_FAILURES[client_ip] = stamps
        return len(stamps) < AUTH_MAX_FAILURES


def _record_auth_failure(client_ip: str) -> None:
    now = time.time()
    with _AUTH_RATE_LOCK:
        if len(_AUTH_FAILURES) > 1000:
            stale = [k for k, v in _AUTH_FAILURES.items() if not any((now - t) < AUTH_WINDOW_SECONDS for t in v)]
            for k in stale:
                _AUTH_FAILURES.pop(k, None)
        stamps = [t for t in _AUTH_FAILURES.get(client_ip, []) if (now - t) < AUTH_WINDOW_SECONDS]
        stamps.append(now)
        _AUTH_FAILURES[client_ip] = stamps


def _clear_auth_failures(client_ip: str) -> None:
    with _AUTH_RATE_LOCK:
        _AUTH_FAILURES.pop(client_ip, None)

# Concurrency guard for registry mutations / scans / enrichments
REGISTRY_LOCK = threading.Lock()
STORAGE_LOCK = threading.Lock()
FEATURES_LOCK = threading.Lock()
STORAGE_CACHE = {"data": None, "fetched_at": 0.0}
STORAGE_CACHE_TTL = 300  # seconds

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

WATCHER_STATE = {
    "running": False,
    "interval_seconds": 60,
    "last_check": None,
    "last_auto_scan": None,
    "auto_scans_count": 0,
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

_DISK_SIZE_CACHE = {}  # path -> (timestamp, size_str)

def _refresh_disk_size_bg(key: str):
    try:
        result = subprocess.run(["du", "-sh", key], capture_output=True, text=True, timeout=60)
        if result.stdout:
            _DISK_SIZE_CACHE[key] = (time.time(), result.stdout.split()[0])
    except Exception:
        pass


def disk_size(path: Path, async_if_slow: bool = False) -> str:
    key = str(path)
    now = time.time()
    cached = _DISK_SIZE_CACHE.get(key)
    if cached and (now - cached[0]) < 300:
        return cached[1]
    if async_if_slow:
        threading.Thread(target=_refresh_disk_size_bg, args=(key,), daemon=True).start()
        return cached[1] if cached else "~61G (updating)"
    try:
        result = subprocess.run(
            ["du", "-sh", key], capture_output=True, text=True, timeout=5
        )
        val = result.stdout.split()[0] if result.stdout else "?"
        _DISK_SIZE_CACHE[key] = (now, val)
        return val
    except Exception:
        threading.Thread(target=_refresh_disk_size_bg, args=(key,), daemon=True).start()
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


def parse_factory_projects_meta() -> dict:
    """Parse project category/tech/description from factory.yaml without pyyaml."""
    fy = SF_ROOT / "factory.yaml"
    meta = {}
    if not fy.exists():
        return meta
    in_projects = False
    cur = None
    for line in fy.read_text(errors="ignore").splitlines():
        if line.startswith("projects:"):
            in_projects = True
            continue
        if in_projects and line and not line.startswith(" ") and not line.startswith("#"):
            in_projects = False
            continue
        if not in_projects:
            continue
        m_proj = re.match(r"^  ([a-zA-Z0-9_-]+):\s*$", line)
        if m_proj:
            cur = m_proj.group(1)
            meta[cur] = {"tech": [], "category": "other", "description": "", "status": ""}
            continue
        if cur:
            m_cat = re.match(r"^\s+category:\s*(.+)", line)
            if m_cat:
                meta[cur]["category"] = m_cat.group(1).strip().strip('"\'')
            m_st = re.match(r"^\s+status:\s*(.+)", line)
            if m_st:
                meta[cur]["status"] = m_st.group(1).strip().strip('"\'')
            m_desc = re.match(r"^\s+description:\s*(.+)", line)
            if m_desc:
                meta[cur]["description"] = m_desc.group(1).strip().strip('"\'')
            m_tech = re.match(r"^\s+tech:\s*\[([^\]]*)\]", line)
            if m_tech:
                items = [t.strip().strip('"\'') for t in m_tech.group(1).split(",") if t.strip()]
                meta[cur]["tech"] = items
    return meta


def load_registry_data() -> dict:
    if not REGISTRY_PATH.exists():
        return {"resources": [], "trials": []}
    return json.loads(REGISTRY_PATH.read_text())


def compute_combined_score(r: dict):
    """Consistent 2-layer combined score: Auto Metrics (40%) + Experience (60%)."""
    auto_score = r.get("auto_metrics", {}).get("auto_score")
    ae_score = r.get("auto_experience", {}).get("experience_score")
    man_score = r.get("experience", {}).get("experience_score")

    if man_score is not None and ae_score is not None:
        exp_layer = round(man_score * 0.55 + ae_score * 0.45, 1)
    elif man_score is not None:
        exp_layer = man_score
    elif ae_score is not None:
        exp_layer = ae_score
    else:
        exp_layer = None

    if auto_score is not None and exp_layer is not None:
        return round(auto_score * 0.4 + exp_layer * 0.6, 1)
    if exp_layer is not None:
        return round(exp_layer, 1)
    return None


def _get_display_score(r: dict) -> float:
    cs = r.get("combined_score")
    if cs is not None:
        return float(cs)
    ae = r.get("auto_experience") or {}
    if ae.get("experience_score") is not None:
        return float(ae["experience_score"])
    am = r.get("auto_metrics") or {}
    if am.get("auto_score") is not None:
        return float(am["auto_score"])
    return 0.0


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

def _compute_projects_fingerprint() -> str:
    """Fast read-only fingerprint of project manifests & git HEADs (~20ms)."""
    sig_parts = []
    seen = set()
    for base in [SF_ROOT / "projects", SF_ROOT / "archive"]:
        if not base.exists():
            continue
        candidates = []
        for sub in base.iterdir():
            if sub.is_dir() and not sub.name.startswith("."):
                candidates.extend(sub.iterdir())
        for d in sorted(candidates):
            if not (d.is_dir() or d.is_symlink()):
                continue
            real = resolve_link(d)
            rkey = str(real)
            if rkey in seen or not real.is_dir():
                continue
            seen.add(rkey)
            for rel in (
                "package.json", "app/package.json", "requirements.txt", "pyproject.toml",
                "wrangler.toml", "turbo.json", "biome.json", ".git/HEAD", ".git/index",
                "app/.git/HEAD", ".gstack",
            ):
                p = real / rel
                try:
                    if p.exists():
                        st = p.stat()
                        sig_parts.append(f"{rkey}/{rel}:{int(st.st_mtime)}")
                except Exception:
                    pass
    return "|".join(sorted(sig_parts))


def _auto_watcher_loop():
    WATCHER_STATE["running"] = True
    last_fp = None
    while True:
        try:
            WATCHER_STATE["last_check"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            fp = _compute_projects_fingerprint()
            if last_fp is not None and fp != last_fp:
                # Project manifest or git commit changed -> auto re-scan!
                print("  🔄 [Auto-Watcher] Detected project changes, running automatic resource scan...")
                res = api_rescan(mode="full")
                if res.get("ok"):
                    WATCHER_STATE["last_auto_scan"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    WATCHER_STATE["auto_scans_count"] += 1
                    WATCHER_STATE["last_error"] = None
                else:
                    WATCHER_STATE["last_error"] = res.get("error")
            last_fp = fp
        except Exception as e:
            WATCHER_STATE["last_error"] = str(e)
        time.sleep(WATCHER_STATE["interval_seconds"])


def start_auto_watcher():
    threading.Thread(target=_refresh_disk_size_bg, args=(str(SF_ROOT),), daemon=True).start()
    t = threading.Thread(target=_auto_watcher_loop, daemon=True, name="ResourceAutoWatcher")
    t.start()


# ── API Functions ──────────────────────────────────────────

def api_projects():
    """Unified project registry enriched with live Health Score, Gates G0-G4, and detected tech."""
    report = factory_health.evaluate_factory_health(SF_ROOT, include_disk=False)
    projects = report["projects"]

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
        p["size"] = disk_size(Path(p["path"]))
        tech = list(p.get("tech", []))
        for t in proj_detected_tech.get(p["name"], []):
            if t in known_tech and t not in tech:
                tech.append(t)
        p["tech"] = tech[:12]
        # Keep response compact (detailed per-check lists live in /api/health or CLI)
        p.pop("gates", None)

    return projects


def _factory_git_summary() -> dict:
    branch = "main"
    dirty = 0
    try:
        rc, out, _ = factory_health._run_git(SF_ROOT, ["rev-parse", "--abbrev-ref", "HEAD"])
        if rc == 0 and out.strip():
            branch = out.strip()
        rc2, out2, _ = factory_health._run_git(SF_ROOT, ["status", "--porcelain"])
        if rc2 == 0:
            dirty = len([ln for ln in out2.splitlines() if ln.strip()])
    except Exception:
        pass
    return {"git_branch": branch, "git_dirty": dirty}


def api_dashboard_summary(cp: ControlPlaneRuntime | None = None) -> dict:
    """Compact high-signal operational snapshot for the unified Dashboard + Agent Chat workspace."""
    report = factory_health.evaluate_factory_health(SF_ROOT, include_disk=False)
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
            st = cp.status_summary()
            kpi = cp.kpi.compute_summary()
            open_findings = cp.gov.list_findings(status="open", limit=30)
            recent_runs_raw = cp.db.list_runs(limit=6)
            live_runs = _list_unified_active_runs(cp)
            gov = st.get("governor") or {}
            sg = st.get("sandbox_gate") or {}
            tot = kpi.get("totals") or {}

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
                "swap_used_mb": gov.get("swap_used_mb"),
                "cpu_load_1m": gov.get("cpu_load_1m"),
                "ram_pressure_level": gov.get("ram_pressure_level") or "normal",
                "admitted_concurrency": gov.get("admitted_concurrency", 2),
                "active_slots": gov.get("active_slots", len(live_runs)),
                "sandbox_verified": bool(sg.get("sandbox_verified")),
                "active_runs": len(live_runs),
                "live_runs": live_runs[:8],
                "all_runs_count": int(tot.get("all_runs_count") or 0),
                "all_runs_tokens": int(tot.get("all_runs_tokens") or 0),
                "verified_adapters": list(st.get("verified_adapters") or []),
                "chat_job_durability": _get_chat_job_durability_status(),
                "open_findings_count": len(open_findings),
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
                    for f in open_findings[:8]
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
                    for r in recent_runs_raw[:5]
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
            "status": p.get("status"),
            "category": p.get("category"),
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
            lines.append(
                f"- Control Plane: Governor {cpi.get('ram_pressure_level', 'normal')} "
                f"(slots {cpi.get('admitted_concurrency', 2)}, RAM {cpi.get('ram_available_mb', '?')} MB free) | "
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
    report.pop("projects", None)
    return report


def api_health_scan():
    """On-demand snapshot refresh into dashboard/data/projects-registry.json and health-report.json."""
    try:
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


def api_knowledge():
    kb = SF_ROOT / "knowledge-base"
    result = {"lessons": [], "patterns": [], "tech_radar": [], "postmortems": []}

    for category, folder in [
        ("lessons", "lessons-learned"),
        ("patterns", "patterns"),
        ("tech_radar", "tech-radar"),
        ("postmortems", "postmortems"),
    ]:
        folder_path = kb / folder
        if not folder_path.exists():
            continue
        for f in sorted(folder_path.glob("*.md")):
            content = f.read_text(errors="ignore")
            title = f.stem
            for line in content.splitlines():
                if line.startswith("# "):
                    title = line[2:].strip()
                    break
            result[category].append({
                "file": f.name,
                "title": title,
                "path": str(f),
                "size": len(content),
                "preview": content[:500],
            })

    return result


def api_chrome_profiles():
    profiles = []
    profiles_dir = SF_ROOT / "shared/chrome-profiles"
    if not profiles_dir.exists():
        return profiles
    for d in sorted(profiles_dir.iterdir()):
        if not d.is_dir():
            continue
        file_count = sum(len(fs) for _, _, fs in os.walk(d))
        profiles.append({
            "name": d.name,
            "size": disk_size(d),
            "files": file_count,
        })
    return profiles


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


def api_resources(params: dict = None):
    data = load_registry_data()
    all_resources = data.get("resources", [])

    significant_only = True
    sort_by = "score"
    search = ""
    rtype = verdict = tag = scored = ""

    if params:
        rtype = params.get("type", [""])[0]
        verdict = params.get("verdict", [""])[0]
        tag = params.get("tag", [""])[0]
        scored = params.get("scored", [""])[0]
        sig = params.get("significant", ["significant"])[0]
        search = params.get("q", [""])[0].lower().strip()
        sort_by = params.get("sort", ["score"])[0]
        significant_only = sig != "all"

    # Base pool matching significant toggle (used for accurate filter pill counts!)
    base_pool = [r for r in all_resources if _is_significant(r)] if significant_only else list(all_resources)

    if search:
        base_pool = [
            r for r in base_pool
            if search in r.get("name", "").lower()
            or search in r.get("id", "").lower()
            or search in r.get("description", "").lower()
            or any(search in t.lower() for t in r.get("tags", []))
            or any(search in p.lower() for p in r.get("auto_experience", {}).get("projects_list", []))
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
    if scored == "auto":
        resources = [r for r in resources if r.get("auto_metrics", {}).get("auto_score") is not None]
    elif scored == "experience":
        resources = [r for r in resources if r.get("auto_experience", {}).get("experience_score") is not None]
    elif scored == "both":
        resources = [
            r for r in resources
            if r.get("auto_metrics", {}).get("auto_score") is not None
            and r.get("auto_experience", {}).get("experience_score") is not None
        ]

    # Global stats across all resources
    has_auto = sum(1 for r in all_resources if r.get("auto_metrics", {}).get("auto_score") is not None)
    has_auto_exp = sum(1 for r in all_resources if r.get("auto_experience", {}).get("experience_score") is not None)
    has_manual_exp = sum(1 for r in all_resources if r.get("experience", {}).get("experience_score") is not None)
    significant_count = sum(1 for r in all_resources if _is_significant(r))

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
        # Default: Battle-tested (has experience/combined) first, then score, spread, stars
        resources.sort(
            key=lambda r: (
                0 if (r.get("combined_score") is not None or r.get("auto_experience", {}).get("experience_score") is not None) else 1,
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
            "significant_count": significant_count,
            "filtered": len(resources),
            "types": view_types,
            "verdicts": view_verdicts,
            "has_auto_score": has_auto,
            "has_auto_experience": has_auto_exp,
            "has_experience_score": has_manual_exp,
            "last_enriched": data.get("last_enriched"),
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
    raw_url = body.get("url", "").strip()
    if not raw_url:
        return {"ok": False, "error": "URL is required (e.g. https://github.com/owner/repo or owner/repo)"}

    meta = _normalize_resource_url(raw_url)
    url = meta["url"]
    if not url or not urlparse(url).netloc:
        return {"ok": False, "error": "Invalid URL"}

    manual_name = body.get("name", "").strip()
    name = manual_name or meta["name"]
    if not name:
        return {"ok": False, "error": "Could not infer name from URL — please fill Name in Advanced options"}

    raw_type = (body.get("type") or "auto").strip()
    type_source = "auto" if raw_type in ("", "auto") else "manual"
    rtype = "tool" if type_source == "auto" else raw_type
    auto_enrich = body.get("auto_enrich", True)

    rid = body.get("id", "").strip()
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

        source = meta["source"] if meta["source"] != "other" else body.get("source", "other")
        resource = {
            "id": rid,
            "type": rtype,
            "type_source": type_source,
            "source": source,
            "url": url,
            "name": name,
            "author": body.get("author", "").strip() or meta["author"],
            "description": body.get("description", "").strip(),
            "stars": 0,
            "language": body.get("language", ""),
            "tags": body.get("tags", []),
            "added_date": datetime.now().strftime("%Y-%m-%d"),
            "last_checked": datetime.now().strftime("%Y-%m-%d"),
            "install_method": body.get("install_method", "").strip() or meta["install_method"],
            "usage": [],
            "recommended_for": body.get("recommended_for", []),
            "verdict": "not_tested",
            "verdict_source": "auto",
            "alternatives": body.get("alternatives", []),
            "lessons": "",
            "curated": True,
            "auto_metrics": {"fetched_at": None, "data": {}, "auto_score": None, "score_breakdown": {}},
            "experience": {},
            "auto_experience": {},
            "combined_score": None,
        }
        data["resources"].append(resource)
        data["last_updated"] = datetime.now().strftime("%Y-%m-%d")
        REGISTRY_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2))

    # Immediately enrich if requested!
    if auto_enrich:
        api_enrich(resource_id=rid)
        data = load_registry_data()
        resource = next((r for r in data.get("resources", []) if r["id"] == rid), resource)

    return {"ok": True, "resource": resource}


def api_resource_rate(body: dict):
    """Update manual evidence-based experience rating (supplements auto-experience)."""
    rid = body.get("id", "").strip()
    if not rid:
        return {"ok": False, "error": "Resource id is required"}

    with REGISTRY_LOCK:
        data = load_registry_data()
        resource = next((r for r in data.get("resources", []) if r["id"] == rid), None)
        if not resource:
            return {"ok": False, "error": f"Resource '{rid}' not found"}

        exp = body.get("experience", {})
        if exp:
            resource["experience"] = {
                "setup_time_minutes": exp.get("setup_time_minutes"),
                "integration_loc": exp.get("integration_loc"),
                "bugs_hit": exp.get("bugs_hit"),
                "docs_lookup_ratio": exp.get("docs_lookup_ratio"),
                "would_use_again": exp.get("would_use_again"),
                "evidence_notes": exp.get("evidence_notes", ""),
                "evaluated_date": datetime.now().strftime("%Y-%m-%d"),
                "experience_score": None,
            }
            scores = []
            st = exp.get("setup_time_minutes")
            if st is not None:
                scores.append(10 if st <= 5 else 8 if st <= 15 else 6 if st <= 30 else 4 if st <= 60 else 2)
            loc = exp.get("integration_loc")
            if loc is not None:
                scores.append(10 if loc <= 10 else 8 if loc <= 50 else 6 if loc <= 100 else 4 if loc <= 300 else 2)
            bugs = exp.get("bugs_hit")
            if bugs is not None:
                scores.append(10 if bugs == 0 else 7 if bugs <= 2 else 4 if bugs <= 5 else 2)
            dlr = exp.get("docs_lookup_ratio")
            if dlr is not None:
                scores.append(10 if dlr <= 0.1 else 7 if dlr <= 0.3 else 5 if dlr <= 0.5 else 3)
            wua = exp.get("would_use_again")
            if wua is not None:
                scores.append(10 if wua else 2)

            if scores:
                resource["experience"]["experience_score"] = round(sum(scores) / len(scores), 1)

            resource["combined_score"] = compute_combined_score(resource)

        if "verdict" in body and body["verdict"]:
            resource["verdict"] = body["verdict"]
            resource["verdict_source"] = "manual"
        if "lessons" in body:
            resource["lessons"] = body["lessons"]
        if "usage" in body:
            resource.setdefault("usage", []).append(body["usage"])

        data["last_updated"] = datetime.now().strftime("%Y-%m-%d")
        REGISTRY_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2))
        return {"ok": True, "resource": resource}


def api_resource_trial(body: dict):
    """Record a head-to-head trial following the Trial Protocol."""
    with REGISTRY_LOCK:
        data = load_registry_data()
        trial = {
            "id": f"trial-{datetime.now().strftime('%Y%m%d-%H%M%S')}",
            "date": datetime.now().strftime("%Y-%m-%d"),
            "task": body.get("task", ""),
            "contenders": body.get("contenders", []),
            "winner_id": body.get("winner_id"),
            "notes": body.get("notes", ""),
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
        REGISTRY_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2))
        return {"ok": True, "trial": trial}


def api_resource_compare(params: dict):
    data = load_registry_data()
    ids = [i.strip() for i in params.get("ids", [""])[0].split(",") if i.strip()]
    id_order = {i: idx for idx, i in enumerate(ids)}
    resources = [r for r in data.get("resources", []) if r["id"] in id_order]
    resources.sort(key=lambda r: id_order[r["id"]])
    trials = [
        t for t in data.get("trials", [])
        if any(c.get("id") in id_order for c in t.get("contenders", []))
    ]
    return {"resources": resources, "trials": trials}


def api_rescan(mode: str = "full"):
    """Trigger scan-resources.py safely."""
    scan_script = SF_ROOT / "scripts" / "scan-resources.py"
    if not scan_script.exists():
        return {"ok": False, "error": "scan-resources.py not found"}
    if not REGISTRY_LOCK.acquire(timeout=5):
        return {"ok": False, "error": "Another scan or enrich is already running"}
    WATCHER_STATE["scanning_now"] = True
    try:
        cmd = ["python3", str(scan_script)]
        if mode == "quick":
            cmd.append("--quick")
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=180, cwd=str(SF_ROOT))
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
        REGISTRY_LOCK.release()


def api_enrich(resource_id: str = "", enrich_all: bool = False):
    """Trigger enrich-registry.py (GitHub + npm + PyPI) from Dashboard."""
    enrich_script = SF_ROOT / "scripts" / "enrich-registry.py"
    if not enrich_script.exists():
        return {"ok": False, "error": "enrich-registry.py not found"}
    if not REGISTRY_LOCK.acquire(timeout=5):
        return {"ok": False, "error": "Another scan or enrich is already running"}
    WATCHER_STATE["enriching_now"] = True
    try:
        cmd = ["python3", str(enrich_script)]
        if resource_id:
            cmd.extend(["--id", resource_id])
        elif enrich_all:
            cmd.append("--all")
        timeout = 30 if resource_id else 240
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=str(SF_ROOT))
        reg = load_registry_data()
        return {
            "ok": result.returncode == 0,
            "resource_id": resource_id or None,
            "last_enriched": reg.get("last_enriched"),
            "output": result.stdout[-600:] if result.stdout else "",
            "errors": result.stderr[-300:] if result.stderr else "",
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Enrichment timed out"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        WATCHER_STATE["enriching_now"] = False
        REGISTRY_LOCK.release()


def api_top_resources(params: dict = None):
    data = load_registry_data()
    significant = [r for r in data.get("resources", []) if _is_significant(r)]
    significant.sort(
        key=lambda r: (
            -_get_display_score(r),
            -(r.get("auto_experience", {}).get("usage_spread") or 0),
        )
    )
    limit = int(params.get("limit", ["10"])[0]) if params else 10
    return significant[:limit]


def api_read_file(path: str):
    p = Path(path)
    if not p.is_absolute():
        p = SF_ROOT / p
    if not p.exists():
        return {"ok": False, "error": "File not found"}
    try:
        resolved = p.resolve(strict=True)
        resolved.relative_to(SF_ROOT.resolve())
    except (OSError, ValueError):
        return {"ok": False, "error": "Access denied"}
    # Dashboard file previews must never expose credentials, runtime secret configs, backups, or dependencies.
    blocked_parts = {".git", "node_modules", ".pnpm", ".next", ".venv", "admin-data", "credentials", "Backups"}
    blocked_names = {"tool-connectors-config.json", "ai-cli-config.json", "ai-cli-runs.json", "dashboard-auth.json"}
    if (
        blocked_parts.intersection(resolved.parts)
        or resolved.name.startswith(".env")
        or resolved.name in blocked_names
    ):
        return {"ok": False, "error": "Access denied"}
    if resolved.suffix.lower() in {".pem", ".key", ".p8", ".p12", ".pfx", ".jks", ".enc", ".session"}:
        return {"ok": False, "error": "Access denied"}
    max_preview_bytes = 2 * 1024 * 1024
    try:
        raw = resolved.read_bytes()
        truncated = len(raw) > max_preview_bytes
        text = raw[:max_preview_bytes].decode("utf-8", errors="ignore")
        if truncated:
            text += "\n\n... [truncated at 2 MiB] ..."
        return {"ok": True, "content": text, "path": str(resolved), "truncated": truncated}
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
        res = subprocess.run(["df", "-k", mount_path], capture_output=True, text=True, timeout=5)
        lines = res.stdout.strip().splitlines()
        if len(lines) >= 2:
            parts = lines[1].split()
            total_kb = int(parts[1])
            df_used_kb = int(parts[2])
            avail_kb = int(parts[3])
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
                "device": parts[0],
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

    # Live package manager configs (checked directly via native configs, no shell dependency)
    npm_prefix, npm_p_ok, npm_p_note = run_cmd(["npm", "prefix", "-g"])
    npm_cache, npm_c_ok, npm_c_note = run_cmd(["npm", "config", "get", "cache"])
    pnpm_store, pnpm_ok, pnpm_note = run_cmd(["pnpm", "store", "path"])
    pip_cache, pip_ok, pip_note = run_cmd(["pip3", "config", "get", "global.cache-dir"])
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

    # Docker DataFolder
    docker_cfg = HOME_DIR / "Library/Group Containers/group.com.docker/settings-store.json"
    docker_val = ""
    docker_source = "Docker settings"
    docker_verified = True
    docker_note = ""
    tcc_blocked = False
    try:
        if docker_cfg.is_file():
            docker_val = json.loads(docker_cfg.read_text()).get("DataFolder", "")
        else:
            try:
                os.stat(docker_cfg)
            except PermissionError:
                tcc_blocked = True
            except FileNotFoundError:
                try:
                    os.listdir(docker_cfg.parent)
                except PermissionError:
                    tcc_blocked = True
                except OSError:
                    pass
            except OSError:
                pass
    except PermissionError:
        tcc_blocked = True
    except Exception as exc:
        docker_verified = False
        docker_note = str(exc)[:120]
    if not docker_val and tcc_blocked:
        wd_docker = WD_BLACK_ROOT / "DockerData"
        docker_verified = False
        if wd_docker.is_dir():
            docker_val = str(wd_docker)
            docker_source = "WD_BLACK/DockerData (launchd TCC — settings-store unreadable)"
            docker_note = "macOS TCC blocked reading Docker settings-store.json; WD_BLACK/DockerData directory exists"
        else:
            docker_note = "macOS TCC blocked reading Docker settings-store.json"
    add_tool("Docker DataFolder", docker_val, source=docker_source, verified=docker_verified, note=docker_note)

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


def _scan_internal_heavy(min_mb: int = 150) -> list:
    min_kb = min_mb * 1024
    notes_map = {
        "Claude": "vm_bundles (~10 GiB) + Cache — offloaded manually if desired",
        "CoreSimulator": "Xcode iOS Simulator devices (xcrun simctl erase all to trim)",
        "com.openai.codex": "Codex Sparkle updater cache (quit Codex before clearing)",
        "codex-runtimes": "Codex local runtime cache (active while Codex runs)",
        "Codex": "Codex browser/app cache",
        "com.microsoft.VSCode.ShipIt": "VS Code auto-update cache (quit VS Code to clear)",
        "com.google.antigravity": "Antigravity app cache",
        "Antigravity": "Antigravity app state",
        "Google": "Google Chrome local profile/app support",
        "homebrew": "Apple Silicon core binaries (Homebrew cache is on WD_BLACK)",
        ".codex": "Codex CLI packages & history (~/.codex/sessions already on WD_BLACK)",
        ".gemini": "Antigravity / Gemini local state & artifacts",
        ".local": "Local CLI binaries (agy)",
        ".docker": "Docker CLI plugins & config (VM disk is on WD_BLACK)",
    }

    scan_roots = [
        (HOME_DIR / "Library/Application Support", "App Data"),
        (HOME_DIR / "Library/Caches", "App Cache"),
        (HOME_DIR / "Library/Developer", "Xcode / Dev"),
        (HOME_DIR / ".cache", "CLI Cache"),
    ]
    candidates = []
    seen_paths = set()
    for root, cat in scan_roots:
        if not root.is_dir():
            continue
        for child in root.iterdir():
            if child.is_symlink():
                continue
            sp = str(child)
            if sp in seen_paths:
                continue
            seen_paths.add(sp)
            candidates.append((child, cat))

    extra_dirs = [
        (Path("/opt/homebrew"), "System Binaries"),
        (HOME_DIR / ".codex", "AI Tool"),
        (HOME_DIR / ".gemini", "AI Tool"),
        (HOME_DIR / ".local", "CLI Binaries"),
        (HOME_DIR / ".docker", "Dev Tool"),
    ]
    for path, cat in extra_dirs:
        if not path.exists() or path.is_symlink():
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
            STORAGE_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
            STORAGE_HISTORY_PATH.write_text(json.dumps(history, ensure_ascii=False, indent=2))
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
    STORAGE_EXCEPTIONS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = STORAGE_EXCEPTIONS_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(exceptions, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(STORAGE_EXCEPTIONS_PATH)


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


def _build_guard_payload() -> dict:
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
    return {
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

        guard = _build_guard_payload()
        if STORAGE_CACHE.get("data"):
            STORAGE_CACHE["data"]["guard"] = guard
            STORAGE_CACHE["data"]["scanned_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    return {"ok": True, "action": action, "id": item_id, "guard": guard}


def api_storage_summary() -> dict:
    """Fast (<150ms) storage status for Dashboard home strip, health check, and sidebar badge."""
    volumes = {
        "internal": _df_volume("/", 20),
        "wd_black": _df_volume("/Volumes/WD_BLACK", 200),
    }
    guard = _build_guard_payload()
    sys_dir = HOME_DIR / "System"
    sys_kb = _du_kb(sys_dir, timeout=4) if sys_dir.exists() else 0
    return {
        "volumes": volumes,
        "guard": guard,
        "internal_exception": {
            "path": str(sys_dir),
            "size_kb": max(0, sys_kb),
            "size_human": _fmt_kb(sys_kb),
            "reason": "macOS launchd control-plane (SystemSync)",
        },
        "scanned_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def api_storage(force_refresh: bool = False) -> dict:
    """Full storage guard & breakdown tracker with 5-minute TTL cache."""
    now = time.time()
    with STORAGE_LOCK:
        if not force_refresh and STORAGE_CACHE["data"] and (now - STORAGE_CACHE["fetched_at"]) < STORAGE_CACHE_TTL:
            cached = dict(STORAGE_CACHE["data"])
            cached["cached"] = True
            return cached

        volumes = {
            "internal": _df_volume("/", 20),
            "wd_black": _df_volume("/Volumes/WD_BLACK", 200),
        }
        guard = _build_guard_payload()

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
        STORAGE_CACHE["data"] = payload
        STORAGE_CACHE["fetched_at"] = now
        return payload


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


def _resolve_safe_project(project_name: str) -> Path | None:
    if not project_name or "/" in project_name or "\\" in project_name or ".." in project_name:
        return None
    if project_name == "factory":
        return SF_ROOT.resolve()
    proj_dir = factory_health.resolve_project_dir(SF_ROOT, project_name)
    if not proj_dir or not proj_dir.is_dir():
        return None
    try:
        proj_dir.resolve().relative_to(SF_ROOT.resolve())
    except ValueError:
        return None
    return proj_dir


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
    reviews_dir.mkdir(parents=True, exist_ok=True)
    target = reviews_dir / f"{feature_id}.review.json"
    target.write_text(json.dumps(review, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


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
    report = factory_health.evaluate_factory_health(SF_ROOT, include_disk=False)
    summaries = []
    totals = {"projects_with_features": 0, "total_features": 0, "covered": 0, "benchmarked": 0, "needs_fix": 0, "open_notes": 0}
    for p in report["projects"]:
        proj_dir = Path(p["path"])
        bundle = _load_project_feature_bundle(p["name"], proj_dir)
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


def api_project_overview(project_name: str, force: bool = False) -> dict:
    proj_dir = _resolve_safe_project(project_name)
    if not proj_dir:
        return {"ok": False, "error": f"Unknown project: {project_name}"}
    proj_meta = factory_health.evaluate_project(SF_ROOT, proj_dir, include_disk=False)
    proj_meta = dict(proj_meta)
    proj_meta["size"] = disk_size(proj_dir)
    feat_payload = _load_project_feature_bundle(project_name, proj_dir)
    return project_scanner.scan_project_overview(
        project_name=project_name,
        proj_dir=proj_dir,
        proj_meta=proj_meta,
        feat_payload=feat_payload,
        force=force,
    )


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
        node_ids = {n["id"] for n in spec.get("flow", [])}
        scenario_ids = {s["id"] for s in spec.get("scenarios", [])}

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
            gates = ar_in.get("gates") or {}
            h1 = gates.get("h1DeterministicPass")
            h2 = gates.get("h2SecurityInvariants")
            h3 = gates.get("h3SourceIntegrity")
            if status == "passed" and not (h1 is True and h2 is True and h3 is True):
                return {"ok": False, "error": "Hard gate violation: agentReview cannot pass unless H1, H2, and H3 all pass"}
            breakdown_in = ar_in.get("breakdown") or {}
            breakdown = {}
            computed_total = 0.0
            has_any_pillar = False
            for pillar, max_pts in FEATURE_PILLARS.items():
                raw = breakdown_in.get(pillar)
                val = raw.get("score") if isinstance(raw, dict) else raw
                if val is not None:
                    val = float(val)
                    if val < 0 or val > max_pts:
                        return {"ok": False, "error": f"Pillar {pillar} score out of range 0..{max_pts}"}
                    computed_total += val
                    has_any_pillar = True
                breakdown[pillar] = {"score": val, "max": max_pts}
            score = ar_in.get("score")
            if score is None and has_any_pillar:
                score = round(computed_total, 1)
            if score is not None and (float(score) < 0 or float(score) > 100):
                return {"ok": False, "error": "Score must be 0..100"}
            bench_status = str(ar_in.get("benchmarkStatus") or review["agentReview"].get("benchmarkStatus") or "none")
            if bench_status not in ("none", "aligned", "diverged", "stale"):
                return {"ok": False, "error": "Invalid benchmarkStatus"}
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
                "findings": list(ar_in.get("findings") or []),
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
            spec_path.write_text(json.dumps(spec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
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
        spec_path.write_text(json.dumps(spec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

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
    _control_plane_override: ControlPlaneRuntime | None = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(SF_ROOT / "dashboard"), **kwargs)

    def _cp(self) -> ControlPlaneRuntime:
        if self._control_plane_override is not None:
            return self._control_plane_override
        return get_control_plane()

    def _peer_ip(self) -> str:
        return self.client_address[0] if self.client_address else "unknown"

    def _is_trusted_local_proxy(self) -> bool:
        return self._peer_ip() in ("127.0.0.1", "::1")

    def _client_ip(self) -> str:
        """For logging & rate limiting ONLY — NEVER used for Authentication or Authorization."""
        if self._is_trusted_local_proxy():
            xff = self.headers.get("X-Forwarded-For")
            if xff:
                return xff.split(",")[0].strip()
            cf_ip = self.headers.get("CF-Connecting-IP")
            if cf_ip:
                return cf_ip.strip()
        return self._peer_ip()

    def _is_https_request(self) -> bool:
        return self._is_trusted_local_proxy() and (
            (self.headers.get("X-Forwarded-Proto") or "").lower() == "https"
        )

    def _allowed_origins(self) -> set[str]:
        origins = {
            f"http://127.0.0.1:{PORT}",
            f"http://localhost:{PORT}",
            f"https://127.0.0.1:{PORT}",
            f"https://localhost:{PORT}",
        }
        host_hdr = (self.headers.get("Host") or "").strip().lower()
        if host_hdr and (
            re.fullmatch(r"(?:127\.0\.0\.1|localhost)(?::\d{1,5})?", host_hdr)
            or re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+\.ts\.net(?::\d{1,5})?", host_hdr)
        ):
            origins.add(f"http://{host_hdr}")
            origins.add(f"https://{host_hdr}")
        raw_extra = os.environ.get("SF_DASHBOARD_ORIGIN", "").strip()
        for item in raw_extra.split(","):
            val = item.strip().rstrip("/")
            if val and val != "*":
                origins.add(val)
        return origins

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

    def _is_authenticated(self) -> bool:
        password, secret = _load_auth_config()
        if not password:
            return True
        cookie_hdr = self.headers.get("Cookie", "")
        if not cookie_hdr:
            return False
        cookie = SimpleCookie()
        try:
            cookie.load(cookie_hdr)
        except Exception:
            return False
        morsel = cookie.get(SESSION_COOKIE_NAME)
        if not morsel:
            return False
        return _verify_session_token(morsel.value, secret)

    def _send_html(self, html: str, status: int = 200):
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, location: str):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _extract_preview_proxy_target(self, parsed) -> tuple[int, str] | None:
        """
        Resolve (port, target_path_with_query) for:
          1. Explicit `/api/preview-proxy/<port>/<rest>` requests.
          2. Referer-aware subrequests (assets, HMR chunks, local API calls) originating
             from a proxied preview iframe (`/api/preview-proxy/<port>/...`).
        """
        path = parsed.path
        qs = f"?{parsed.query}" if parsed.query else ""
        m = re.match(r"^/api/preview-proxy/(\d+)(/.*)?$", path)
        if m:
            rest = m.group(2) or "/"
            return int(m.group(1)), rest + qs

        if (
            path == "/login"
            or path.startswith("/api/auth/")
            or path.startswith("/api/preview/")
            or path.startswith("/api/preview-proxy/")
        ):
            return None

        referer = (self.headers.get("Referer") or "").strip()
        if not referer or "/api/preview-proxy/" not in referer:
            return None
        try:
            ref_u = urlparse(referer)
        except Exception:
            return None
        ref_m = re.match(r"^/api/preview-proxy/(\d+)(?:/|$)", ref_u.path or "")
        if not ref_m:
            return None
        host_hdr = (self.headers.get("Host") or "").strip().lower()
        ref_host = (ref_u.netloc or "").strip().lower()
        if host_hdr and ref_host and ref_host != host_hdr:
            ref_origin = f"{ref_u.scheme}://{ref_host}"
            if ref_origin not in self._allowed_origins():
                return None
        return int(ref_m.group(1)), path + qs

    def _serve_preview_proxy(self, port: int, target_path_with_query: str, method: str, req_body: bytes | None = None):
        if (self.headers.get("X-SF-Preview-Proxy") or "").strip() == "1":
            self._json_response({"ok": False, "error": "Preview proxy loop detected"}, status=508)
            return
        try:
            valid_port = preview_browser.validate_local_port(port)
        except ValueError as exc:
            self._json_response({"ok": False, "error": str(exc)}, status=400)
            return
        req_hdrs = {k: v for k, v in self.headers.items()}
        status, resp_headers, resp_body = preview_browser.proxy_local_http(
            valid_port,
            method,
            target_path_with_query,
            req_hdrs,
            req_body,
            inject_inspector=(method == "GET"),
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

    def _handle_preview_proxy_verb(self, method: str):
        parsed = urlparse(self.path)
        proxy_target = self._extract_preview_proxy_target(parsed)
        if not proxy_target:
            self._json_response({"ok": False, "error": "Method not allowed"}, status=405)
            return
        if not self._is_authenticated():
            self._json_response({"ok": False, "error": "Unauthorized"}, status=401)
            return
        if method not in ("GET", "HEAD", "OPTIONS"):
            csrf_ok, csrf_err = self._validate_csrf(require_custom_header=False)
            if not csrf_ok:
                self._json_response({"ok": False, "error": csrf_err}, status=403)
                return
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            self._json_response({"ok": False, "error": "Invalid Content-Length"}, status=400)
            return
        if length < 0 or length > 16 * 1024 * 1024:
            self._json_response({"ok": False, "error": "Request body too large"}, status=413)
            return
        raw_body = self.rfile.read(length) if length > 0 else b""
        self._serve_preview_proxy(proxy_target[0], proxy_target[1], method, raw_body if length > 0 else None)

    def do_HEAD(self):
        parsed = urlparse(self.path)
        proxy_target = self._extract_preview_proxy_target(parsed)
        if proxy_target:
            if not self._is_authenticated():
                self.send_error(401, "Unauthorized")
                return
            self._serve_preview_proxy(proxy_target[0], proxy_target[1], "HEAD", None)
            return
        super().do_HEAD()

    def do_PUT(self):
        self._handle_preview_proxy_verb("PUT")

    def do_PATCH(self):
        self._handle_preview_proxy_verb("PATCH")

    def do_DELETE(self):
        self._handle_preview_proxy_verb("DELETE")

    def do_OPTIONS(self):
        self._handle_preview_proxy_verb("OPTIONS")

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

        if path == "/login":
            if self._is_authenticated():
                self._redirect("/")
            else:
                self._send_html(LOGIN_PAGE_HTML)
            return

        if path == "/api/auth/status":
            password, _ = _load_auth_config()
            self._json_response({"auth_enabled": bool(password), "authenticated": self._is_authenticated()})
            return

        if not self._is_authenticated():
            if path.startswith("/api/"):
                self._json_response({"ok": False, "error": "Unauthorized"}, status=401)
            else:
                self._redirect("/login")
            return

        proxy_target = self._extract_preview_proxy_target(parsed)
        if proxy_target:
            self._serve_preview_proxy(proxy_target[0], proxy_target[1], "GET", None)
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
                quality = int(params.get("quality", ["75"])[0] or 75)
                jpeg_bytes, meta = sess.capture_frame_jpeg(quality=quality)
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
            except Exception as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=500)
            return

        srv_mod = sys.modules[__name__]
        if projects_routes.handle_projects_get(self, path, params, srv_mod):
            pass
        elif path == "/api/ai-cli":
            refresh_models = params.get("refresh_models", ["0"])[0] in ("1", "true", "yes")
            self._json_response(cli_adapters.list_adapters(refresh_models=refresh_models))
        elif path == "/api/tools":
            self._json_response(tool_connectors.list_connectors())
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
                depth = int(params.get("depth", ["2"])[0] or 2)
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
                limit = int(params.get("limit", ["200"])[0] or 200)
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
                limit = int(params.get("limit", ["15"])[0] or 15)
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
                            problems.append({
                                "id": f.get("id") or f.get("finding_id") or "",
                                "severity": f.get("severity") or "warning",
                                "source": f.get("category") or "control-plane",
                                "message": f.get("summary") or f.get("title") or f.get("category") or "Open finding",
                                "file": f.get("file_path") or f.get("feature_id") or "",
                                "line": int(f.get("line_number") or 1),
                                "status": f.get("status") or "open",
                            })
                        runs_out = cp.db.list_runs(project_id=pref["project_id"], limit=20)
                except Exception:
                    pass
                try:
                    health_rep = factory_health.evaluate_factory_health(SF_ROOT, include_disk=False)
                    for hp in health_rep.get("projects", []):
                        if hp.get("name") == proj_slug:
                            for iss in hp.get("issues", []):
                                msg = iss.get("message") if isinstance(iss, dict) else str(iss)
                                sev = (iss.get("severity") if isinstance(iss, dict) else "warning") or "warning"
                                problems.append({
                                    "id": f"health-{len(problems)}",
                                    "severity": sev,
                                    "source": "factory-health",
                                    "message": msg,
                                    "file": "",
                                    "line": 1,
                                    "status": "open",
                                })
                            break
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
            if index_file.is_file():
                self._send_html(index_file.read_text(encoding="utf-8"))
            else:
                self.send_error(404)
        elif self._is_allowed_static_path(path):
            super().do_GET()
        else:
            self.send_error(403, "Forbidden")

    @staticmethod
    def _is_allowed_static_path(path: str) -> bool:
        """Allowlist ONLY public UI assets — never expose /data/*, *.py, /control_plane/*, or directory listings."""
        clean = unquote(path or "")
        if ".." in clean or "\\" in clean or "\x00" in clean:
            return False
        if clean in ("/index.html", "/favicon.ico"):
            return True
        if not (clean.startswith("/static/") or clean.startswith("/assets/")):
            return False
        if clean.endswith("/"):
            return False
        base = Path(SF_ROOT / "dashboard").resolve()
        target = (base / clean.lstrip("/")).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            return False
        if not target.is_file():
            return False
        return target.suffix.lower() in {
            ".js", ".mjs", ".css", ".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".woff", ".woff2", ".map",
        }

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
        ctype, _ = mimetypes.guess_type(str(target))
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        parsed = urlparse(self.path)
        proxy_target = self._extract_preview_proxy_target(parsed)
        if proxy_target:
            self._handle_preview_proxy_verb("POST")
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
            2 * 1024 * 1024
            if parsed.path.startswith("/api/workspace/") and parsed.path.endswith("/file/save")
            else (8 * 1024 * 1024 if parsed.path.endswith("/attachments") else MAX_POST_BYTES)
        )
        if length > max_bytes:
            self._json_response({"ok": False, "error": "Request body too large"}, status=413)
            return
        try:
            body = json.loads(self.rfile.read(length)) if length else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._json_response({"ok": False, "error": "Invalid JSON"}, status=400)
            return
        if parsed.path == "/api/auth/login":
            csrf_ok, csrf_err = self._validate_csrf(require_custom_header=False)
            if not csrf_ok:
                self._json_response({"ok": False, "error": csrf_err}, status=403)
                return
            password, secret = _load_auth_config()
            if not password:
                self._json_response({"ok": True, "auth_enabled": False})
                return
            ip = self._client_ip()
            if not _check_rate_limit(ip):
                self._json_response({"ok": False, "error": "Quá nhiều lần thử sai, thử lại sau 15 phút"}, status=429)
                return
            supplied = str(body.get("password") or "")
            if hmac.compare_digest(supplied, password):
                _clear_auth_failures(ip)
                token = _make_session_token(secret)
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
            cookie_val = f"{SESSION_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
            if self._is_https_request():
                cookie_val += "; Secure"
            self._json_response({"ok": True}, extra_headers={"Set-Cookie": cookie_val})
            return

        if not self._is_authenticated():
            self._json_response({"ok": False, "error": "Unauthorized"}, status=401)
            return

        csrf_ok, csrf_err = self._validate_csrf(require_custom_header=True)
        if not csrf_ok:
            self._json_response({"ok": False, "error": csrf_err}, status=403)
            return

        srv_mod = sys.modules[__name__]
        if projects_routes.handle_projects_post(self, parsed.path, body, srv_mod):
            pass
        elif parsed.path == "/api/preview/cdp/start":
            try:
                url = str(body.get("url") or "about:blank")
                width = int(body.get("width") or 1280)
                height = int(body.get("height") or 800)
                proj_slug = str(body.get("project") or "").strip()
                ext_proj_slug = str(body.get("extension_project") or proj_slug).strip()
                ext_rel = str(body.get("extension_path") or "").strip()
                persistent_profile = bool(body.get("persistent_profile", False))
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
                )
                self._json_response({"ok": True, **stat})
            except ValueError as exc:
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
                    width = int(body.get("width") or 1280)
                    height = int(body.get("height") or 800)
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
                    stat = sess.load_extension(ext_dir, ext_meta, reload_page=reload_page)
                    loaded_ext = stat.get("extension")
                if open_view and sess and loaded_ext and loaded_ext.get("id"):
                    try:
                        time.sleep(0.35)
                        stat = sess.trigger_extension_action(
                            str(loaded_ext["id"]),
                            mode="action",
                            width=int(body.get("view_width") or 380),
                            height=int(body.get("view_height") or 720),
                        )
                    except Exception:
                        pass
                self._json_response({"ok": True, "extension": loaded_ext, **stat})
            except ValueError as exc:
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
                stat = sess.trigger_extension_action(
                    str(body.get("id") or ""),
                    mode=str(body.get("mode") or "action"),
                    width=int(body.get("width") or 380),
                    height=int(body.get("height") or 720),
                )
                self._json_response({"ok": True, **stat})
            except ValueError as exc:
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
            if not ev:
                self._json_response({"ok": False, "error": "No active extension view"}, status=404)
                return
            try:
                stat = ev.set_viewport(int(body.get("width") or 380), int(body.get("height") or 720))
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
                info = sess.inspect_point(
                    float(body.get("x") or 0),
                    float(body.get("y") or 0),
                    light=bool(body.get("light", False)),
                )
                self._json_response({"ok": True, "element": info})
            except Exception as exc:
                self._json_response({"ok": False, "error": str(exc)}, status=500)
        elif parsed.path == "/api/preview/cdp/pins":
            sess = preview_browser.get_cdp_manager().get_session()
            if not sess:
                self._json_response({"ok": False, "error": "No active Chrome preview session"}, status=404)
                return
            try:
                sels = body.get("selectors") if isinstance(body.get("selectors"), list) else []
                rects = sess.query_pin_rects([str(s) for s in sels])
                self._json_response({"ok": True, "rects": rects})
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
        elif parsed.path == "/api/ai-cli/test":
            self._json_response(cli_adapters.test_environment(body))
        elif parsed.path == "/api/ai-cli/run":
            try:
                cp_for_cli = None
                try:
                    cp_for_cli = self._cp()
                    cp_for_cli.ensure_initialized()
                except Exception:
                    cp_for_cli = None
                self._json_response(_execute_tracked_cli_prompt(body, cp=cp_for_cli))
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
            elif sub == "file/delete":
                res = workspace_api.workspace_delete_entry(proj_dir, str(body.get("path") or ""))
                self._json_response(res, status=200 if res.get("ok") else 400)
            elif sub == "terminal/exec":
                res = workspace_api.workspace_terminal_exec(
                    proj_dir,
                    str(body.get("command") or ""),
                    rel_cwd=str(body.get("cwd") or ""),
                    timeout=int(body.get("timeout") or 25),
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
        body = json.dumps(data, ensure_ascii=False, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        origin = (self.headers.get("Origin") or "").strip().rstrip("/")
        if origin and origin in self._allowed_origins():
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        msg = str(args[0]) if args else ""
        if "/api/" in msg and "/api/preview/cdp/input" not in msg and "/api/preview/cdp/inspect" not in msg:
            print(f"  API: {msg}")


# ── Main ───────────────────────────────────────────────────

if __name__ == "__main__":
    start_auto_watcher()
    threading.Thread(target=lambda: api_storage(force_refresh=True), daemon=True, name="StoragePrewarm").start()
    try:
        cp_rt = get_control_plane()
        cp_init = cp_rt.ensure_initialized()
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
        print(f"   Control Plane: ready ({cp_init.get('reconciliation', {})})")
    except Exception as exc:
        print(f"   ⚠️ Control Plane init deferred: {exc}")
    print("🏭 Software Factory Dashboard v2")
    print(f"   http://{BIND_HOST}:{PORT}")
    print(f"   Root: {SF_ROOT}")
    print(f"   Auto-Watcher: active (every {WATCHER_STATE['interval_seconds']}s, read-only)")
    print("   Press Ctrl+C to stop\n")
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer((BIND_HOST, PORT), DashboardHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 Dashboard stopped")
        preview_browser.get_cdp_manager().stop_session()
        cli_adapters.shutdown_persistent_sessions()
        if _CONTROL_PLANE is not None:
            _CONTROL_PLANE.shutdown()
        server.server_close()
