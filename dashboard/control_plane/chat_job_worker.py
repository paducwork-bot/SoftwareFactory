#!/usr/bin/env python3
"""Detached Persistent Chat Job Worker (`chat_job_worker.py`) — Phase 11.

Launched detached (`start_new_session=True`) by `dashboard/server.py` for real CLI
Agent Chat & Multi-Agent Planning jobs so in-flight executions survive dashboard
`server.py` restarts and reattach seamlessly without losing replies or replaying
side effects.

IPC files (all stored inside verified `WD_BLACK/System/Temp/sf-chat-jobs/<job_id>/`):
  - `spec.json`        : immutable job specification written by server before spawn
  - `meta.json`        : atomic worker identity (`worker_pid`, `worker_start_sig`, `host_boot_id`)
  - `queue.lock`       : OS advisory lock (`fcntl.flock`) serializing cross-process follow-up
                         enqueue, cancel, turn dequeue, and monotonic `state_rev`
  - `queue_state.json` : atomic JSON `{accepting, cancelling, queued, state_rev}`
  - `cancel.flag`      : marker written on explicit user cancel
  - `events.ndjson`    : append-only live progress/planning/turn/done events tailed by server SSE
  - `exit.json`        : atomic terminal summary written only upon clean worker completion/cancel/error
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def atomic_write_json(path: Path, payload: dict[str, Any], *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}.{threading.get_ident()}")
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str) + "\n"
    tmp.write_text(data, encoding="utf-8")
    if mode is not None:
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
    os.replace(tmp, path)


@contextmanager
def _queue_file_lock(work_dir: Path) -> Iterator[None]:
    work_dir.mkdir(parents=True, exist_ok=True)
    lock_path = work_dir / "queue.lock"
    fh = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def _read_queue_state_unlocked(work_dir: Path) -> dict[str, Any]:
    path = work_dir / "queue_state.json"
    if not path.is_file():
        return {"accepting": True, "cancelling": False, "queued": [], "state_rev": 0}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                "accepting": bool(raw.get("accepting", True)),
                "cancelling": bool(raw.get("cancelling", False)),
                "queued": list(raw.get("queued") or []),
                "state_rev": int(raw.get("state_rev") or 0),
            }
    except Exception:
        pass
    return {"accepting": True, "cancelling": False, "queued": [], "state_rev": 0}


def init_queue_state(work_dir: Path, *, initial_rev: int = 0) -> dict[str, Any]:
    with _queue_file_lock(work_dir):
        state = {
            "accepting": True,
            "cancelling": False,
            "queued": [],
            "state_rev": max(0, int(initial_rev)),
        }
        atomic_write_json(work_dir / "queue_state.json", state)
        return state


def read_queue_state(work_dir: Path) -> dict[str, Any]:
    with _queue_file_lock(work_dir):
        return _read_queue_state_unlocked(work_dir)


def enqueue_followup_locked(
    work_dir: Path,
    payload: dict[str, Any],
    *,
    max_queue: int = 5,
) -> dict[str, Any] | None:
    """Atomically enqueue a follow-up message on a detached chat worker.

    Raises `RuntimeError` if cancelling or full; returns `None` if worker already closed queue.
    """
    with _queue_file_lock(work_dir):
        st = _read_queue_state_unlocked(work_dir)
        if st["cancelling"] or (work_dir / "cancel.flag").exists():
            raise RuntimeError("Yêu cầu hiện tại đang được dừng; không thể xếp thêm tin nhắn vào hàng đợi.")
        if not st["accepting"]:
            return None
        queued: list[dict[str, Any]] = st["queued"]
        if len(queued) >= max_queue:
            raise RuntimeError(f"Hàng đợi tin nhắn tiếp theo đã đầy (tối đa {max_queue}).")
        queued.append(dict(payload))
        st["state_rev"] = int(st.get("state_rev") or 0) + 1
        atomic_write_json(work_dir / "queue_state.json", st)
        return {
            "queued_count": len(queued),
            "state_rev": st["state_rev"],
            "queued": list(queued),
        }


def request_cancel_locked(work_dir: Path) -> dict[str, Any] | None:
    """Atomically mark a detached chat worker as cancelling and write `cancel.flag`."""
    with _queue_file_lock(work_dir):
        st = _read_queue_state_unlocked(work_dir)
        if not st["accepting"]:
            return None
        if not st["cancelling"]:
            st["cancelling"] = True
            st["state_rev"] = int(st.get("state_rev") or 0) + 1
            atomic_write_json(work_dir / "queue_state.json", st)
        try:
            (work_dir / "cancel.flag").write_text(_utc_now_iso() + "\n", encoding="utf-8")
        except OSError:
            pass
        return {
            "cancelling": True,
            "queued_count": len(st["queued"]),
            "state_rev": st["state_rev"],
        }


def pop_followup_or_finalize_locked(
    work_dir: Path,
    *,
    is_cancelled: bool,
    is_failed: bool,
) -> dict[str, Any]:
    """Atomically pop the next queued follow-up OR close the queue for terminalization."""
    with _queue_file_lock(work_dir):
        st = _read_queue_state_unlocked(work_dir)
        eff_cancelled = bool(is_cancelled or st["cancelling"] or (work_dir / "cancel.flag").exists())
        queued: list[dict[str, Any]] = st["queued"]
        if not eff_cancelled and not is_failed and queued:
            next_item = queued.pop(0)
            st["state_rev"] = int(st.get("state_rev") or 0) + 1
            atomic_write_json(work_dir / "queue_state.json", st)
            return {
                "action": "continue",
                "next_item": next_item,
                "queued_remaining": len(queued),
                "state_rev": st["state_rev"],
            }
        dropped = list(queued)
        st["queued"] = []
        st["accepting"] = False
        st["state_rev"] = int(st.get("state_rev") or 0) + 1
        atomic_write_json(work_dir / "queue_state.json", st)
        return {
            "action": "finish",
            "is_cancelled": eff_cancelled,
            "dropped": dropped,
            "state_rev": st["state_rev"],
        }


def _append_event(events_path: Path, lock: threading.Lock, event_type: str, payload: dict[str, Any]) -> None:
    line = json.dumps(
        {"ts": time.time(), "type": event_type, "data": payload},
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    ) + "\n"
    with lock:
        with open(events_path, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()


def _build_storage_guard_from_spec(spec: dict[str, Any]):
    from control_plane.storage_guard import StorageGuard, StorageGuardConfig

    vol_root = Path(str(spec.get("volume_root") or os.environ.get("SF_STORAGE_VOLUME", "/Volumes/WD_BLACK")))
    cfg = StorageGuardConfig(
        volume_root=vol_root,
        expected_volume_uuid=str(spec.get("expected_volume_uuid") or ""),
        state_dir=Path(str(spec["state_dir"])) if spec.get("state_dir") else None,
        runs_log_dir=Path(str(spec["runs_log_dir"])) if spec.get("runs_log_dir") else None,
        review_snapshots_dir=Path(str(spec["review_snapshots_dir"])) if spec.get("review_snapshots_dir") else None,
        worktrees_dir=Path(str(spec["worktrees_dir"])) if spec.get("worktrees_dir") else None,
    )
    if (
        bool(spec.get("test_relaxed_guard"))
        and os.environ.get("SF_CHAT_WORKER_ALLOW_TEST_MODE") == "1"
    ):
        vol_resolved = vol_root.resolve()

        class _TestStat:
            def __init__(self, st_dev: int) -> None:
                self.st_dev = st_dev

        def _fake_diskutil(_p: Path) -> dict[str, Any]:
            return {
                "volume_name": "WD_BLACK",
                "volume_uuid": cfg.expected_volume_uuid or "TEST-UUID-1111",
                "filesystem_personality": "Case-sensitive APFS",
                "mount_point": str(vol_resolved),
                "mounted": True,
                "read_only": False,
            }

        def _fake_ismount(p: Path) -> bool:
            return Path(p).resolve() == vol_resolved

        def _fake_stat(p: Path) -> _TestStat:
            pr = Path(p).resolve()
            if pr == Path("/"):
                return _TestStat(111111)
            try:
                pr.relative_to(vol_resolved)
                return _TestStat(999999)
            except ValueError:
                return _TestStat(111111)

        def _fake_disk_usage(_p: Path):
            class _DU:
                total = 2 * (1024 ** 4)
                used = 500 * (1024 ** 3)
                free = 500 * (1024 ** 3)

            return _DU()

        return StorageGuard(
            cfg,
            diskutil_probe=_fake_diskutil,
            ismount_fn=_fake_ismount,
            stat_fn=_fake_stat,
            disk_usage_fn=_fake_disk_usage,
            access_fn=lambda _p, _m: True,
        )
    return StorageGuard(cfg)


def _make_test_mode_responder(
    *,
    work_dir: Path,
    cancel_event: threading.Event,
    on_progress,
    spec: dict[str, Any],
):
    """Deterministic test responder activated ONLY when SF_CHAT_WORKER_ALLOW_TEST_MODE=1."""
    test_cfg = spec.get("test_responder_cfg") or {}
    delay_s = float(test_cfg.get("delay_seconds", 0.4))
    wait_file_name = str(test_cfg.get("wait_for_file") or "").strip()

    def _respond(handoff_ctx: dict[str, Any]) -> dict[str, Any]:
        content = str(handoff_ctx.get("content") or "").strip()
        if on_progress is not None:
            on_progress({"stage": f"Test worker processing: {content[:40]}", "step": True})
            on_progress({"tool_event": {"id": "t1", "label": "Inspect workspace", "state": "running"}})
            on_progress({"text_delta": f"Working on: {content}\n"})
        deadline = time.monotonic() + max(0.05, delay_s)
        wait_file = (work_dir / wait_file_name) if wait_file_name else None
        # Only block on wait_file for the first turn unless configured otherwise
        if wait_file is not None and not wait_file.exists():
            hard_deadline = time.monotonic() + float(test_cfg.get("wait_timeout_seconds", 15.0))
            while not wait_file.exists() and time.monotonic() < hard_deadline:
                if cancel_event.is_set():
                    break
                time.sleep(0.03)
        else:
            while time.monotonic() < deadline:
                if cancel_event.is_set():
                    break
                time.sleep(0.02)
        if cancel_event.is_set():
            return {
                "reply": "⏹️ Đã dừng xử lý theo yêu cầu.",
                "native_session_id": "",
                "model": "test-model",
                "cancelled": True,
                "reset_session": False,
            }
        if on_progress is not None:
            on_progress({"tool_event": {"id": "t1", "label": "Inspect workspace", "state": "completed"}})
            on_progress({"text_delta": f"Completed: {content}"})
        return {
            "reply": f"Detached worker reply for: {content}",
            "native_session_id": "",
            "model": "test-model",
            "reset_session": False,
        }

    return _respond


def _start_chat_broker():
    """A detached process cannot use the dashboard's in-memory token registry."""
    from control_plane import mcp_broker

    for port in mcp_broker.MCP_BROKER_PORTS:
        if port == mcp_broker.MCP_BROKER_DEFAULT_PORT:
            continue
        try:
            return mcp_broker.start_broker(port)
        except OSError:
            continue
    return None


def run_worker(spec_path: Path) -> int:
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    job_id = str(spec["job_id"])
    conversation_id = str(spec["conversation_id"])
    work_dir = Path(str(spec["work_dir"]))
    sf_root = Path(str(spec.get("sf_root") or Path(__file__).resolve().parent.parent.parent))

    for p in (str(sf_root / "scripts"), str(sf_root / "dashboard")):
        if p not in sys.path:
            sys.path.insert(0, p)

    import cli_adapters  # noqa: E402
    import server as dash_server  # noqa: E402
    from control_plane.chat_policy import completed_turn_stage, dropped_message_previews  # noqa: E402
    from control_plane.goal_chat import normalize_goal_config  # noqa: E402
    from control_plane.run_manager import redact_secrets  # noqa: E402
    from control_plane.run_shim import get_host_boot_id, get_process_start_sig  # noqa: E402
    from control_plane.runtime import ControlPlaneRuntime  # noqa: E402

    events_path = work_dir / "events.ndjson"
    meta_path = work_dir / "meta.json"
    exit_path = work_dir / "exit.json"
    cancel_flag_path = work_dir / "cancel.flag"

    cancel_ev = threading.Event()
    stop_watcher = threading.Event()
    event_lock = threading.Lock()

    def _on_signal(_signum: int, _frame: Any) -> None:
        cancel_ev.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    def _watch_cancel_flag() -> None:
        while not stop_watcher.wait(timeout=0.1):
            if cancel_flag_path.exists():
                cancel_ev.set()
                break

    watcher_t = threading.Thread(target=_watch_cancel_flag, daemon=True, name="ChatCancelFlagWatch")
    watcher_t.start()

    worker_pid = os.getpid()
    worker_start_sig = get_process_start_sig(worker_pid)
    host_boot_id = get_host_boot_id()
    started_mono = time.monotonic()

    cur_mode_raw = str(spec.get("mode") or "auto").strip().lower()
    mode_kind_init = str(
        spec.get("mode_kind")
        or ("planning" if cur_mode_raw == "planning" else ("goal" if cur_mode_raw == "goal" else "standard"))
    )
    goal_cfg_init = spec.get("goal_config") if isinstance(spec.get("goal_config"), dict) else {}
    meta_payload = {
        "job_id": job_id,
        "conversation_id": conversation_id,
        "worker_pid": worker_pid,
        "worker_pgid": os.getpgrp(),
        "worker_start_sig": worker_start_sig,
        "host_boot_id": host_boot_id,
        "mode": mode_kind_init,
        "execution_mode": str(spec.get("resolved_exec_mode") or "auto"),
        "adapter_id": str(spec.get("resolved_adapter") or ""),
        "model": str(spec.get("resolved_model") or ""),
        "project_slug": str(spec.get("project_slug") or ""),
        "project_name": str(spec.get("project_name") or ""),
        "feature_id": str(spec.get("feature_id") or ""),
        "conversation_title": str(spec.get("conversation_title") or ""),
        "prompt_preview": str(spec.get("prompt_preview") or ""),
        "started_at_iso": str(spec.get("started_at_iso") or _utc_now_iso()),
        "started_at": float(spec.get("started_at") or time.time()),
        "initial_participants_status": list(spec.get("initial_participants_status") or []),
        "total_rounds": int(spec.get("total_rounds") or 0),
        "goal_max_iterations": int(goal_cfg_init.get("max_iterations") or 0) if mode_kind_init == "goal" else 0,
        "goal_text": str(spec.get("prompt_preview") or "") if mode_kind_init == "goal" else "",
    }
    atomic_write_json(meta_path, meta_payload)

    if cancel_flag_path.exists():
        cancel_ev.set()

    guard = _build_storage_guard_from_spec(spec)
    cp = ControlPlaneRuntime(
        sf_root=sf_root,
        storage_guard=guard,
        use_sandbox=bool(spec.get("use_sandbox", True)),
    )
    cp.compiler.status_provider = lambda slug: dash_server.build_live_status_context_markdown(
        cp=cp, project_slug=slug
    )
    cp.ensure_initialized(reconcile=False)

    # Record verified worker PID/sig/boot_id in SQLite immediately
    try:
        cp.db.update_chat_job(
            job_id,
            worker_pid=worker_pid,
            worker_start_sig=worker_start_sig,
            host_boot_id=host_boot_id,
            work_dir=str(work_dir),
            only_if_active=True,
            full_snapshot=False,
        )
    except Exception:
        pass

    cur_content = str(spec.get("content") or "")
    cur_mode = str(spec.get("mode") or "auto")
    cur_adapter = str(spec.get("resolved_adapter") or "")
    cur_model = str(spec.get("model") or "")
    cur_profile = spec.get("execution_profile")
    cur_feat = spec.get("feature_id")
    cur_visual_mode = spec.get("visual_mode")
    cur_plan_cfg = spec.get("planning_config") if isinstance(spec.get("planning_config"), dict) else None
    cur_goal_cfg = spec.get("goal_config") if isinstance(spec.get("goal_config"), dict) else None
    cur_is_planning = cur_mode.strip().lower() == "planning"
    cur_is_goal = cur_mode.strip().lower() == "goal"
    use_real_cli = bool(spec.get("use_real_cli", True))
    use_test_responder = (
        bool(spec.get("test_responder_cfg"))
        and os.environ.get("SF_CHAT_WORKER_ALLOW_TEST_MODE") == "1"
    )

    def _on_progress(prog: dict[str, Any]) -> None:
        if isinstance(prog, dict):
            _append_event(events_path, event_lock, "progress", prog)

    def _on_planning_event(ev: dict[str, Any]) -> None:
        if isinstance(ev, dict):
            _append_event(events_path, event_lock, "planning", ev)

    def _on_goal_event(ev: dict[str, Any]) -> None:
        if isinstance(ev, dict):
            _append_event(events_path, event_lock, "goal", ev)

    det = cp.chat.get_conversation_detail(conversation_id)
    conv = det["conversation"] if det else {}
    proj = cp.db.get_project_by_id(conv["project_id"]) if conv.get("project_id") else None
    policy = cp.gov.get_or_create_project_policy(proj["project_id"]) if proj else {}

    final_exit: dict[str, Any] | None = None
    chat_broker = None
    try:
        if use_real_cli and not use_test_responder:
            chat_broker = _start_chat_broker()
            if chat_broker is None:
                _on_progress({"stage": "MCP Factory đang hết cổng khả dụng. Tiếp tục bằng công cụ của model."})
        while True:
            if cancel_ev.is_set():
                res: dict[str, Any] = {"ok": False, "cancelled": True}
            elif cur_is_planning:
                plan_responder = (
                    dash_server._make_planning_agent_responder(cp=cp)
                    if (use_real_cli and not use_test_responder)
                    else None
                )
                res = cp.chat.send_planning_message(
                    conversation_id=conversation_id,
                    content=cur_content,
                    planning_config=cur_plan_cfg,
                    feature_id=cur_feat,
                    agent_responder=plan_responder,
                    cancel_event=cancel_ev,
                    on_event=_on_planning_event,
                )
            elif cur_is_goal:
                if use_test_responder:
                    qa_resp = _make_test_mode_responder(
                        work_dir=work_dir,
                        cancel_event=cancel_ev,
                        on_progress=_on_progress,
                        spec=spec,
                    )
                elif use_real_cli:
                    qa_resp = dash_server._make_chat_qa_responder(
                        cp=cp,
                        cancel_event=cancel_ev,
                        on_progress=_on_progress,
                    )
                else:
                    qa_resp = None
                goal_perm = str((cur_goal_cfg or {}).get("permission_mode") or "auto")
                res = cp.chat.send_goal_message(
                    conversation_id=conversation_id,
                    content=cur_content,
                    adapter_override=cur_adapter,
                    model=cur_model,
                    permission_mode=goal_perm,
                    goal_config=cur_goal_cfg,
                    feature_id=cur_feat,
                    visual_mode=cur_visual_mode,
                    qa_responder=qa_resp,
                    cancel_event=cancel_ev,
                    on_progress=_on_progress,
                    on_goal_event=_on_goal_event,
                )
            else:
                if use_test_responder:
                    qa_resp = _make_test_mode_responder(
                        work_dir=work_dir,
                        cancel_event=cancel_ev,
                        on_progress=_on_progress,
                        spec=spec,
                    )
                    wi_exec = None
                elif use_real_cli:
                    qa_resp = dash_server._make_chat_qa_responder(
                        cp=cp,
                        cancel_event=cancel_ev,
                        on_progress=_on_progress,
                    )
                    wi_exec = dash_server._make_chat_work_item_executor(cp)
                else:
                    qa_resp = None
                    wi_exec = None
                res = cp.chat.send_message(
                    conversation_id=conversation_id,
                    content=cur_content,
                    mode=cur_mode,
                    adapter_override=cur_adapter,
                    model=cur_model,
                    execution_profile=cur_profile,
                    feature_id=cur_feat,
                    visual_mode=cur_visual_mode,
                    qa_responder=qa_resp,
                    work_item_executor=wi_exec,
                    cancel_event=cancel_ev,
                )

            turn_cancelled = bool(cancel_ev.is_set() or res.get("cancelled"))
            turn_failed = (not turn_cancelled) and not res.get("ok", True)
            decision = pop_followup_or_finalize_locked(
                work_dir,
                is_cancelled=turn_cancelled,
                is_failed=turn_failed,
            )

            if decision["action"] == "continue":
                next_q = decision["next_item"]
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
                next_exec_mode = (
                    "planning"
                    if next_is_planning
                    else (
                        str((next_goal_cfg or {}).get("permission_mode") or "auto")
                        if next_is_goal
                        else ("review" if next_mode.strip().lower() in ("plan_single", "plan-single") else (cli_adapters.normalize_execution_mode(next_mode) or "auto"))
                    )
                )
                next_plan_cfg = cur_plan_cfg
                next_participants_status: list[dict[str, Any]] = []
                next_total_rounds = 0
                if next_is_planning:
                    raw_cfg = next_q.get("planning_config")
                    latest_det = cp.chat.get_conversation_detail(conversation_id)
                    saved_cfg = (latest_det or {}).get("conversation", {}).get("planning_config")
                    next_plan_cfg = dash_server._resolve_planning_config_for_request(
                        cp,
                        raw_cfg if isinstance(raw_cfg, dict) else None,
                        allowed_adapters=policy.get("allowed_adapters") or None,
                        user_goal=next_content,
                        conv_plan_cfg=saved_cfg if isinstance(saved_cfg, dict) else None,
                    )
                    lead_p = next(
                        (p for p in next_plan_cfg["participants"] if p.get("is_lead")),
                        next_plan_cfg["participants"][0],
                    )
                    next_adapter = str(lead_p["adapter_id"])
                    next_model = str(lead_p.get("model") or "")
                    next_exec_pid = (
                        str((next_plan_cfg.get("executor") or {}).get("participant_id") or "")
                        if next_plan_cfg.get("auto_execute")
                        else ""
                    )
                    next_participants_status = [
                        {
                            "id": p["id"],
                            "name": p["name"],
                            "role": p["role"],
                            "adapter_id": p["adapter_id"],
                            "model": p["model"],
                            "is_lead": bool(p.get("is_lead")),
                            "is_executor": bool(next_exec_pid and next_exec_pid == p["id"]),
                            "status": "queued",
                            "verdict": "",
                            "stage": "Chờ lượt",
                            "duration_ms": 0,
                        }
                        for p in next_plan_cfg["participants"]
                    ]
                    next_total_rounds = int(next_plan_cfg.get("max_rounds") or 5)
                else:
                    next_plan_cfg = None

                next_feat = (
                    str(next_q.get("feature_id") or "")
                    if mode_switched
                    else (next_q.get("feature_id") or cur_feat)
                )
                next_prompt_preview = redact_secrets(next_content.strip().splitlines()[0])[:140] if next_content.strip() else ""
                stage_msg = "Đang xử lý tin nhắn tiếp theo trong hàng đợi..."
                next_mode_kind = "planning" if next_is_planning else ("goal" if next_is_goal else "standard")
                try:
                    cp.db.update_chat_job(
                        job_id,
                        status="running",
                        mode=next_mode_kind,
                        queued_count=int(decision["queued_remaining"]),
                        finished_at=None,
                        interrupted_reason="",
                        state_rev=int(decision["state_rev"]),
                        only_if_active=True,
                        full_snapshot=True,
                    )
                except Exception:
                    pass
                _append_event(
                    events_path,
                    event_lock,
                    "turn_complete",
                    {
                        "result_ok": bool(res.get("ok", True)),
                        "queued_remaining": int(decision["queued_remaining"]),
                        "stage": stage_msg,
                        "mode": next_mode_kind,
                        "execution_mode": next_exec_mode,
                        "adapter_id": next_adapter,
                        "model": next_model,
                        "feature_id": str(next_feat or ""),
                        "prompt_preview": next_prompt_preview,
                        "state_rev": int(decision["state_rev"]),
                        "participants_status": next_participants_status,
                        "planning_total_rounds": next_total_rounds,
                        "goal_max_iterations": int((next_goal_cfg or {}).get("max_iterations") or 5) if next_is_goal else 0,
                        "goal_text": next_prompt_preview if next_is_goal else "",
                    },
                )
                cur_content = next_content
                cur_mode = next_mode
                cur_adapter = next_adapter
                cur_model = next_model
                cur_profile = next_q.get("execution_profile") if mode_switched else (next_q.get("execution_profile") or cur_profile)
                cur_feat = next_feat or None
                if next_q.get("visual_mode") is not None:
                    cur_visual_mode = next_q.get("visual_mode")
                cur_plan_cfg = next_plan_cfg
                cur_goal_cfg = next_goal_cfg if next_is_goal else None
                cur_is_planning = next_is_planning
                cur_is_goal = next_is_goal
                continue

            # Terminal transition
            dropped_items = decision["dropped"]
            dropped_count = len(dropped_items)
            dropped_previews = dropped_message_previews(dropped_items)
            eff_cancelled = bool(decision["is_cancelled"])
            if eff_cancelled:
                fin_status = "cancelled"
                fin_stage = (
                    f"Đã dừng (hủy {dropped_count} tin nhắn chờ trong hàng đợi)"
                    if dropped_count > 0
                    else "Đã dừng"
                )
                fin_err = ""
                fin_reason = "cancelled_by_user"
            elif turn_failed:
                fin_status = "failed"
                fin_err = str(res.get("error") or ("Phiên Planning thất bại" if cur_is_planning else "Phiên chat thất bại"))[:300]
                fin_stage = "Lỗi xử lý"
                fin_reason = fin_err
            else:
                fin_status = "completed"
                fin_err = ""
                fin_stage = completed_turn_stage(res)
                fin_reason = ""

            fin_iso = _utc_now_iso()
            fin_model = str(res.get("model") or cur_model or "")
            fin_mode = "planning" if cur_is_planning else ("goal" if cur_is_goal else "standard")
            fin_rev = int(decision["state_rev"])
            try:
                cp.db.update_chat_job(
                    job_id,
                    status=fin_status,
                    mode=fin_mode,
                    queued_count=0,
                    finished_at=fin_iso,
                    interrupted_reason=fin_reason,
                    state_rev=fin_rev,
                    only_if_active=False,
                    full_snapshot=True,
                )
            except Exception:
                pass
            final_exit = {
                "job_id": job_id,
                "conversation_id": conversation_id,
                "status": fin_status,
                "mode": fin_mode,
                "adapter_id": cur_adapter,
                "model": fin_model,
                "stage": fin_stage,
                "error": fin_err,
                "interrupted_reason": fin_reason,
                "dropped_queued_count": dropped_count,
                "dropped_queued_previews": dropped_previews,
                "state_rev": fin_rev,
                "finished_at_iso": fin_iso,
                "duration_ms": int((time.monotonic() - started_mono) * 1000),
                "result_ok": bool(res.get("ok", not eff_cancelled and not turn_failed)),
                "cancelled": eff_cancelled,
            }
            for key in ("goal_outcome", "achieved", "goal_assessment", "iterations_used", "verified_ok", "outcome", "dry_run"):
                if key in res:
                    final_exit[key] = res[key]
            atomic_write_json(exit_path, final_exit)
            _append_event(events_path, event_lock, "done", final_exit)
            return 0
    except Exception as exc:
        err_msg = str(exc)[:300]
        decision = pop_followup_or_finalize_locked(
            work_dir,
            is_cancelled=cancel_ev.is_set(),
            is_failed=True,
        )
        dropped_items = decision["dropped"]
        dropped_count = len(dropped_items)
        dropped_previews = dropped_message_previews(dropped_items)
        eff_cancelled = bool(decision["is_cancelled"])
        fin_status = "cancelled" if eff_cancelled else "failed"
        fin_stage = (
            f"Đã dừng (hủy {dropped_count} tin nhắn chờ trong hàng đợi)"
            if (fin_status == "cancelled" and dropped_count > 0)
            else ("Đã dừng" if fin_status == "cancelled" else "Lỗi xử lý")
        )
        fin_iso = _utc_now_iso()
        fin_rev = int(decision["state_rev"])
        fin_mode = "planning" if cur_is_planning else ("goal" if cur_is_goal else "standard")
        fin_reason = "cancelled_by_user" if eff_cancelled else err_msg
        try:
            cp.db.update_chat_job(
                job_id,
                status=fin_status,
                mode=fin_mode,
                queued_count=0,
                finished_at=fin_iso,
                interrupted_reason=fin_reason,
                state_rev=fin_rev,
                only_if_active=False,
                full_snapshot=True,
            )
        except Exception:
            pass
        final_exit = {
            "job_id": job_id,
            "conversation_id": conversation_id,
            "status": fin_status,
            "mode": fin_mode,
            "adapter_id": cur_adapter,
            "model": cur_model,
            "stage": fin_stage,
            "error": "" if eff_cancelled else err_msg,
            "interrupted_reason": fin_reason,
            "dropped_queued_count": dropped_count,
            "dropped_queued_previews": dropped_previews,
            "state_rev": fin_rev,
            "finished_at_iso": fin_iso,
            "duration_ms": int((time.monotonic() - started_mono) * 1000),
            "result_ok": False,
            "cancelled": eff_cancelled,
        }
        atomic_write_json(exit_path, final_exit)
        _append_event(events_path, event_lock, "done", final_exit)
        return 1
    finally:
        stop_watcher.set()
        try:
            cli_adapters.shutdown_persistent_sessions()
        except Exception:
            pass
        if chat_broker is not None:
            from control_plane import mcp_broker
            mcp_broker.stop_broker()
        try:
            cp.db.close_all_connections()
        except Exception:
            pass


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        sys.stderr.write("Usage: chat_job_worker.py <spec.json>\n")
        return 2
    return run_worker(Path(argv[1]))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
