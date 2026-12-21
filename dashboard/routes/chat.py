"""Chat & Conversation HTTP routes + Chat Job SSE streaming (extracted from dashboard/server.py)."""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import shutil
import socket
import time
from typing import Any
from urllib.parse import unquote

from control_plane.chat_policy import executable_plan, execution_permission
from control_plane.chat_service import normalize_chat_execution_mode
from control_plane.contracts import ConcurrencyLimitError, StorageGuardError
from control_plane.goal_chat import normalize_goal_config
from control_plane.planning_chat import normalize_planning_config


def serve_chat_job_sse(handler: Any, conversation_id: str, job_id: str, params: dict, srv: Any) -> None:
    """Real-time SSE stream of live token deltas, thoughts, tool calls & planning updates for a chat job."""
    persisted_snap: dict | None = None
    with srv._CHAT_JOBS_LOCK:
        job = srv._CHAT_JOBS.get(job_id)
        if not job or job.get("conversation_id") != conversation_id:
            job = None
            cond = None
        else:
            cond = job.get("cond")
    if job is None:
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            persisted_snap = srv._get_chat_job(conversation_id, job_id, cp=cp)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
            return
        except Exception:
            persisted_snap = None
        if persisted_snap is None:
            handler._json_response({"ok": False, "error": "Chat job not found"}, status=404)
            return

    raw_since_qs = (params.get("since", [""])[0] or "").strip()
    if raw_since_qs:
        try:
            since_val = srv._parse_int_param(raw_since_qs, 0, min_val=0, name="since")
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
            return
    else:
        since_val = 0
    raw_hdr_last = (handler.headers.get("Last-Event-ID") or "").strip()
    if raw_hdr_last:
        try:
            last_seq = max(0, int(raw_hdr_last))
        except ValueError:
            last_seq = since_val
    else:
        last_seq = since_val

    handler.close_connection = True
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache, no-store")
    handler.send_header("Connection", "keep-alive")
    handler.send_header("X-Accel-Buffering", "no")
    handler.send_header("X-Content-Type-Options", "nosniff")
    origin = (handler.headers.get("Origin") or "").strip().rstrip("/")
    if origin and origin in handler._allowed_origins():
        handler.send_header("Access-Control-Allow-Origin", origin)
        handler.send_header("Vary", "Origin")
    handler.end_headers()

    def _send_sse(ev_name: str, data_obj: dict, ev_id: int | None = None) -> bool:
        try:
            lines = []
            if ev_id is not None:
                lines.append(f"id: {ev_id}")
            lines.append(f"event: {ev_name}")
            lines.append(f"data: {json.dumps(data_obj, ensure_ascii=False, default=str)}")
            frame = ("\n".join(lines) + "\n\n").encode("utf-8")
            handler.wfile.write(frame)
            handler.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False

    if persisted_snap is not None:
        if _send_sse("snapshot", persisted_snap, ev_id=0):
            _send_sse("done", persisted_snap, ev_id=0)
        return

    def _slice_events_after(ev_list: list[dict], after_seq: int) -> list[dict]:
        if not ev_list:
            return []
        first_seq = int(ev_list[0]["seq"])
        last_ev_seq = int(ev_list[-1]["seq"])
        if after_seq >= last_ev_seq:
            return []
        if after_seq < first_seq:
            return list(ev_list)
        # Ring buffer seqs are monotonic +1; jump directly in O(1) with fallback guard
        idx = after_seq - first_seq + 1
        if 0 <= idx < len(ev_list) and int(ev_list[idx]["seq"]) > after_seq:
            while idx > 0 and int(ev_list[idx - 1]["seq"]) > after_seq:
                idx -= 1
            return ev_list[idx:]
        return [e for e in ev_list if int(e["seq"]) > after_seq]

    # Send initial snapshot unless client reconnected with a valid Last-Event-ID / ?since= still in ring buffer
    need_initial_snapshot = True
    initial_snap: dict | None = None
    initial_seq = 0
    initial_batch: list[dict] = []
    initial_terminal = False
    with srv._CHAT_JOBS_LOCK:
        j = srv._CHAT_JOBS.get(job_id) or job
        ev_list = j.get("events") or []
        cur_seq = int(j.get("event_seq") or 0)
        if last_seq > 0 and last_seq <= cur_seq and (not ev_list or int(ev_list[0]["seq"]) <= last_seq + 1):
            need_initial_snapshot = False
            initial_batch = _slice_events_after(ev_list, last_seq)
            if not initial_batch and j.get("status") not in ("running", "cancelling"):
                initial_snap = srv._serialize_chat_job(j)
                initial_seq = cur_seq
                initial_terminal = True
        else:
            initial_snap = srv._serialize_chat_job(j)
            initial_seq = cur_seq
            initial_terminal = initial_snap["status"] not in ("running", "cancelling")

    if need_initial_snapshot and initial_snap is not None:
        if not _send_sse("snapshot", initial_snap, ev_id=initial_seq):
            return
        if initial_terminal:
            _send_sse("done", initial_snap, ev_id=initial_seq)
            return
        last_seq = initial_seq
    else:
        for ev in initial_batch:
            if not _send_sse(str(ev["event"]), ev["data"], ev_id=int(ev["seq"])):
                return
            last_seq = int(ev["seq"])
            if ev["event"] == "done":
                return
        if initial_terminal and initial_snap is not None:
            _send_sse("done", initial_snap, ev_id=initial_seq)
            return
    last_ping = time.monotonic()

    while True:
        batch: list[dict] = []
        resync_snap: dict | None = None
        resync_seq: int = 0
        terminal_snap: dict | None = None
        wait_timeout = max(0.1, 15.0 - (time.monotonic() - last_ping))
        with srv._CHAT_JOBS_LOCK:
            j = srv._CHAT_JOBS.get(job_id)
            if not j:
                j = job
                terminal_snap = srv._serialize_chat_job(j)
                last_seq = max(last_seq, int(j.get("event_seq") or 0))
            else:
                ev_list = j.get("events") or []
                if ev_list and int(ev_list[0]["seq"]) > last_seq + 1:
                    resync_snap = srv._serialize_chat_job(j)
                    resync_seq = int(j.get("event_seq") or 0)
                    if resync_snap["status"] not in ("running", "cancelling"):
                        terminal_snap = resync_snap
                else:
                    batch = _slice_events_after(ev_list, last_seq)
                    if not batch:
                        if j.get("status") not in ("running", "cancelling"):
                            terminal_snap = srv._serialize_chat_job(j)
                        elif cond is not None:
                            cond.wait(timeout=wait_timeout)
                            j_after = srv._CHAT_JOBS.get(job_id)
                            if not j_after:
                                j_after = job
                                terminal_snap = srv._serialize_chat_job(j_after)
                                last_seq = max(last_seq, int(j_after.get("event_seq") or 0))
                            else:
                                ev_list = j_after.get("events") or []
                                if ev_list and int(ev_list[0]["seq"]) > last_seq + 1:
                                    resync_snap = srv._serialize_chat_job(j_after)
                                    resync_seq = int(j_after.get("event_seq") or 0)
                                    if resync_snap["status"] not in ("running", "cancelling"):
                                        terminal_snap = resync_snap
                                else:
                                    batch = _slice_events_after(ev_list, last_seq)
                                    if not batch and j_after.get("status") not in ("running", "cancelling"):
                                        terminal_snap = srv._serialize_chat_job(j_after)

        if resync_snap is not None:
            if not _send_sse("snapshot", resync_snap, ev_id=resync_seq):
                return
            last_seq = resync_seq
            if terminal_snap is not None:
                _send_sse("done", terminal_snap, ev_id=last_seq)
                return
            continue

        for ev in batch:
            if not _send_sse(str(ev["event"]), ev["data"], ev_id=int(ev["seq"])):
                return
            last_seq = int(ev["seq"])
            if ev["event"] == "done":
                return

        if terminal_snap is not None:
            _send_sse("done", terminal_snap, ev_id=last_seq)
            return

        now_m = time.monotonic()
        if (now_m - last_ping) >= 15.0:
            try:
                handler.wfile.write(b": ping\n\n")
                handler.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
            last_ping = now_m


def handle_chat_get(handler: Any, path: str, params: dict, srv: Any) -> bool:
    """Handle GET /api/conversations and GET /api/conversations/*."""
    if path == "/api/conversations":
        try:
            limit = srv._parse_int_param(
                params.get("limit", ["200"])[0],
                200,
                min_val=1,
                max_val=500,
                name="limit",
            )
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
            return True
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            st = params.get("status", ["active"])[0].strip() or "active"
            q = params.get("q", [""])[0].strip()
            convs = cp.chat.list_all_conversations(status=st, limit=limit, query=q)
            active_jobs_by_conv = {
                str(j["conversation_id"]): {
                    "job_id": j["job_id"],
                    "status": j["status"],
                    "mode": j.get("mode") or "standard",
                    "stage": j.get("stage") or "",
                    "detached": bool(j.get("detached", False)),
                }
                for j in srv._list_active_chat_jobs(summary_only=True)
                if j.get("conversation_id")
            }
            handler._json_response({
                "ok": True,
                "conversations": convs,
                "active_jobs_by_conv": active_jobs_by_conv,
                "host": socket.gethostname(),
                "volume": os.environ.get("SF_STORAGE_VOLUME", "/Volumes/WD_BLACK"),
            })
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    if path.startswith("/api/conversations/"):
        rest = path[len("/api/conversations/"):].strip("/")
        parts = [unquote(p) for p in rest.split("/") if p]
        if len(parts) == 1:
            try:
                cp = handler._cp()
                cp.ensure_initialized()
                det = cp.chat.get_conversation_detail(parts[0])
                if not det:
                    handler._json_response({"ok": False, "error": "Conversation not found"}, status=404)
                else:
                    interrupted_rows = cp.db.list_chat_jobs(conversation_id=parts[0], status="interrupted", limit=1)
                    last_interrupted = srv._serialize_persisted_chat_job(interrupted_rows[0]) if interrupted_rows else None
                    handler._json_response({
                        "ok": True,
                        **det,
                        "active_job": srv._get_active_chat_job_for_conv(parts[0]),
                        "last_interrupted_job": last_interrupted,
                    })
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
        elif len(parts) == 3 and parts[1] == "jobs":
            cp_for_lookup = None
            try:
                cp_for_lookup = handler._cp()
                cp_for_lookup.ensure_initialized()
            except StorageGuardError as exc:
                ram_job = srv._get_chat_job(parts[0], parts[2], cp=None)
                if ram_job:
                    handler._json_response({"ok": True, "job": ram_job})
                    return True
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
                return True
            except Exception:
                cp_for_lookup = None
            job = srv._get_chat_job(parts[0], parts[2], cp=cp_for_lookup)
            if not job:
                handler._json_response({"ok": False, "error": "Chat job not found"}, status=404)
            else:
                handler._json_response({"ok": True, "job": job})
        elif len(parts) == 4 and parts[1] == "jobs" and parts[3] == "stream":
            handler._serve_chat_job_sse(parts[0], parts[2], params)
        else:
            handler._json_response({"ok": False, "error": "Not found"}, status=404)
        return True

    return False


def _bool_option(body: dict, key: str, default: bool) -> bool:
    value = body.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{key} phải là true hoặc false.")
    return value


def _verify_conversation_project(
    cp: Any,
    conversation_id: str,
    expected_project_slug: Any,
) -> tuple[dict[str, Any] | None, int, dict[str, Any] | None]:
    """Resolve canonical conversation detail and verify optional expected_project_slug assertion."""
    det = cp.chat.get_conversation_detail(conversation_id)
    if not det:
        return None, 404, {"ok": False, "error": "Conversation not found"}
    if expected_project_slug is not None:
        if not isinstance(expected_project_slug, str):
            return None, 400, {"ok": False, "error": "expected_project_slug phải là chuỗi."}
        expected = expected_project_slug.strip()
        if expected:
            conv = det.get("conversation") or {}
            actual = str(conv.get("project_slug") or "").strip()
            if not actual and conv.get("project_id"):
                proj = cp.db.get_project_by_id(conv["project_id"])
                if proj:
                    actual = str(proj.get("slug") or "").strip()
            if actual != expected:
                return (
                    None,
                    409,
                    {
                        "ok": False,
                        "code": "project_mismatch",
                        "actual_project_slug": actual,
                        "expected_project_slug": expected,
                        "error": (
                            f"Cuộc hội thoại thuộc project '{actual or 'unknown'}', "
                            f"không khớp ngữ cảnh '{expected}'."
                        ),
                    },
                )
    return det, 200, None


def handle_chat_post(handler: Any, path: str, body: dict, srv: Any) -> bool:
    """Handle POST /api/conversations/*."""
    if not path.startswith("/api/conversations/"):
        return False

    rest = path[len("/api/conversations/"):].strip("/")
    parts = [unquote(p) for p in rest.split("/") if p]

    if len(parts) == 2 and parts[1] == "messages":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            _, verify_status, verify_err = _verify_conversation_project(
                cp, parts[0], body.get("expected_project_slug")
            )
            if verify_err is not None:
                handler._json_response(verify_err, status=verify_status)
                return True
            use_real_cli = _bool_option(body, "live_cli", True)
            if not isinstance(body.get("content"), str) or not body["content"].strip():
                raise ValueError("Tin nhắn không được để trống.")
            req_mode = str(body.get("mode", "auto")).strip().lower()
            mode = normalize_chat_execution_mode(req_mode)
            req_plan_cfg = body.get("planning_config") if mode == "planning" else None
            req_goal_cfg = body.get("goal_config") if mode == "goal" else None
            if req_goal_cfg is not None:
                if not isinstance(req_goal_cfg, dict):
                    raise ValueError("goal_config phải là một object.")
                req_goal_cfg = normalize_goal_config(req_goal_cfg)
            if req_plan_cfg is not None:
                if not isinstance(req_plan_cfg, dict):
                    raise ValueError("planning_config phải là một object.")
                if "execute_plan_message_id" in req_plan_cfg:
                    raise ValueError("Dùng execute-plan để triển khai kế hoạch đã duyệt.")
                _bool_option(req_plan_cfg, "auto_execute", False)
                execution_permission(req_plan_cfg.get("executor_permission_mode", "auto"))
            req_visual_mode = body.get("visual_mode")
            if _bool_option(body, "async", False):
                if _bool_option(body, "queue_if_busy", False):
                    queued_job = srv._queue_followup_on_active_job(parts[0], {
                        "content": str(body.get("content") or ""),
                        "mode": req_mode,
                        "live_cli": use_real_cli,
                        "adapter_id": str(body.get("adapter_id") or ""),
                        "model": str(body.get("model") or ""),
                        "execution_profile": body.get("execution_profile"),
                        "feature_id": body.get("feature_id"),
                        "visual_mode": req_visual_mode,
                        "planning_config": req_plan_cfg,
                        "goal_config": req_goal_cfg,
                    })
                    if queued_job is not None:
                        handler._json_response({"ok": True, "async": True, "queued": True, "job": queued_job}, status=202)
                        return True
                job = srv._start_async_chat_job(
                    cp,
                    conversation_id=parts[0],
                    content=str(body.get("content") or ""),
                    mode=req_mode,
                    adapter_override=str(body.get("adapter_id") or ""),
                    model=str(body.get("model") or ""),
                    execution_profile=body.get("execution_profile"),
                    feature_id=body.get("feature_id"),
                    use_real_cli=use_real_cli,
                    planning_config=req_plan_cfg,
                    goal_config=req_goal_cfg,
                    visual_mode=req_visual_mode,
                )
                handler._json_response({"ok": True, "async": True, "job": job}, status=202)
            else:
                if srv._get_active_chat_job_for_conv(parts[0]) is not None:
                    handler._json_response(
                        {
                            "ok": False,
                            "error": "Cuộc hội thoại này đang có một yêu cầu đang xử lý. Hãy chờ hoặc bấm Dừng.",
                        },
                        status=409,
                    )
                    return True
                try:
                    with srv._sync_chat_turn(parts[0]), cp.governor.slot_context(
                        "chat_sync",
                        f"sync-{secrets.token_hex(4)}",
                        metadata={"conversation_id": parts[0]},
                    ):
                        res = cp.chat.send_message(
                            conversation_id=parts[0],
                            content=str(body.get("content") or ""),
                            mode=req_mode,
                            adapter_override=str(body.get("adapter_id") or ""),
                            model=str(body.get("model") or ""),
                            execution_profile=body.get("execution_profile"),
                            feature_id=body.get("feature_id"),
                            visual_mode=req_visual_mode,
                            qa_responder=srv._make_chat_qa_responder(cp=cp) if use_real_cli else None,
                            work_item_executor=srv._make_chat_work_item_executor(cp) if use_real_cli else None,
                            planning_config=req_plan_cfg,
                            planning_responder=srv._make_planning_agent_responder(cp=cp) if use_real_cli else None,
                            goal_config=req_goal_cfg,
                        )
                finally:
                    try:
                        cp.run_manager.dispatch_queued()
                    except Exception:
                        pass
                handler._json_response(res)
        except ConcurrencyLimitError as exc:
            handler._json_response(
                exc.to_dict(),
                status=exc.http_status,
                extra_headers={"Retry-After": str(exc.retry_after_seconds)},
            )
        except (ValueError, TypeError) as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except RuntimeError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=409)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    if len(parts) == 2 and parts[1] == "compact":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            det = cp.chat.get_conversation_detail(parts[0])
            if not det:
                handler._json_response({"ok": False, "error": "Conversation not found"}, status=404)
                return True
            if srv._get_active_chat_job_for_conv(parts[0]) is not None:
                handler._json_response(
                    {
                        "ok": False,
                        "error": "Cuộc hội thoại đang có tác vụ đang chạy; hãy chờ hoặc dừng trước khi nén ngữ cảnh.",
                    },
                    status=409,
                )
                return True
            srv.cli_adapters._AGY_POOL.close_conversation(parts[0])
            agy_sess = next((s for s in det.get("adapter_sessions") or [] if s.get("adapter_id") == "agy_local"), None)
            agy_sid = str((agy_sess or {}).get("native_session_id") or "").strip()
            compact_cli = (
                srv.cli_adapters.compact_agy_conversation(agy_sid)
                if agy_sid and srv.is_real_cli_session_id(agy_sid)
                else {"ok": True, "output": "Local history compacted"}
            )
            msgs = det.get("messages") or []
            digest_lines = [
                f"- **{m['sender']}**: {str(m.get('content') or '').strip().splitlines()[0][:140]}"
                for m in msgs[-10:]
                if str(m.get("content") or "").strip()
            ]
            summary_msg = cp.chat.append_message(
                conversation_id=parts[0],
                sender="system",
                content=(
                    f"🗜️ **Đã nén ngữ cảnh phiên ({len(msgs)} tin nhắn)**\n\n"
                    + ("\n".join(digest_lines) if digest_lines else "*(Chưa có lịch sử)*")
                ),
            )
            handler._json_response({"ok": True, "cli_compact": compact_cli, "summary_message": summary_msg})
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        return True

    if len(parts) == 2 and parts[1] == "attachments":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            det, verify_status, verify_err = _verify_conversation_project(
                cp, parts[0], body.get("expected_project_slug")
            )
            if verify_err is not None:
                handler._json_response(verify_err, status=verify_status)
                return True
            filename = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(body.get("filename") or "attachment.png")).lstrip(".")[:80]
            if not filename:
                filename = "attachment.png"
            ext = os.path.splitext(filename)[1].lower()
            _ALLOWED_UPLOAD_EXTS = {
                ".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf",
                ".txt", ".md", ".json", ".csv", ".log",
            }
            if ext not in _ALLOWED_UPLOAD_EXTS:
                handler._json_response(
                    {
                        "ok": False,
                        "error": f"Disallowed attachment file type '{ext or '(none)'}'. Allowed: {', '.join(sorted(_ALLOWED_UPLOAD_EXTS))}",
                    },
                    status=415,
                )
                return True
            raw_b64 = str(body.get("data_base64") or "").strip()
            if "," in raw_b64 and raw_b64.startswith("data:"):
                raw_b64 = raw_b64.split(",", 1)[1]
            raw_bytes = base64.b64decode(raw_b64, validate=True)
            if not raw_bytes:
                handler._json_response({"ok": False, "error": "Attachment is empty"}, status=400)
                return True
            if len(raw_bytes) > 6 * 1024 * 1024:
                handler._json_response({"ok": False, "error": "Attachment exceeds 6 MiB limit"}, status=413)
                return True
            # Verify magic bytes for binary formats & reject NUL bytes in text uploads (P1.5 Medium #16)
            if ext == ".png" and not raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
                handler._json_response({"ok": False, "error": "Invalid PNG signature"}, status=415)
                return True
            if ext in (".jpg", ".jpeg") and not raw_bytes.startswith(b"\xff\xd8\xff"):
                handler._json_response({"ok": False, "error": "Invalid JPEG signature"}, status=415)
                return True
            if ext == ".gif" and not (raw_bytes.startswith(b"GIF87a") or raw_bytes.startswith(b"GIF89a")):
                handler._json_response({"ok": False, "error": "Invalid GIF signature"}, status=415)
                return True
            if ext == ".webp" and not (len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP"):
                handler._json_response({"ok": False, "error": "Invalid WEBP signature"}, status=415)
                return True
            if ext == ".pdf" and not raw_bytes.startswith(b"%PDF-"):
                handler._json_response({"ok": False, "error": "Invalid PDF signature"}, status=415)
                return True
            if ext in (".txt", ".md", ".json", ".csv", ".log") and b"\x00" in raw_bytes:
                handler._json_response({"ok": False, "error": "Binary NUL bytes not allowed in text attachment"}, status=415)
                return True
            att_root = (cp.guard.config.review_snapshots_dir / "chat-attachments").resolve()
            att_dir = (att_root / parts[0]).resolve()
            try:
                att_dir.relative_to(att_root)
            except ValueError:
                handler._json_response({"ok": False, "error": "Invalid conversation path"}, status=400)
                return True
            if att_dir == att_root:
                handler._json_response({"ok": False, "error": "Invalid conversation path"}, status=400)
                return True
            cp.guard.assert_volume_identity(att_root, require_writable=True)
            att_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            dest = att_dir / f"{int(time.time() * 1000)}_{secrets.token_hex(4)}_{filename}"
            dest.write_bytes(raw_bytes)
            try:
                os.chmod(dest, 0o600)
            except OSError:
                pass
            handler._json_response(
                {
                    "ok": True,
                    "path": str(dest),
                    "filename": filename,
                    "stored_name": dest.name,
                    "size_bytes": len(raw_bytes),
                },
                status=201,
            )
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        return True

    if len(parts) == 3 and parts[1] == "attachments" and parts[2] == "cleanup":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            det, verify_status, verify_err = _verify_conversation_project(
                cp, parts[0], body.get("expected_project_slug")
            )
            if verify_err is not None:
                if verify_status == 404:
                    handler._json_response({"ok": True, "deleted": [], "skipped_committed": []})
                else:
                    handler._json_response(verify_err, status=verify_status)
                return True
            raw_names = body.get("filenames")
            if not isinstance(raw_names, list):
                handler._json_response({"ok": False, "error": "filenames phải là mảng chuỗi."}, status=400)
                return True
            att_root = (cp.guard.config.review_snapshots_dir / "chat-attachments").resolve()
            att_dir = (att_root / parts[0]).resolve()
            try:
                att_dir.relative_to(att_root)
                is_safe_dir = att_dir != att_root
            except ValueError:
                is_safe_dir = False
            if not is_safe_dir:
                handler._json_response({"ok": False, "error": "Invalid conversation path"}, status=400)
                return True
            committed_contents = "\n".join(str(m.get("content") or "") for m in (det.get("messages") or []))
            deleted_names: list[str] = []
            skipped_committed: list[str] = []
            for entry in raw_names[:20]:
                if not isinstance(entry, str):
                    continue
                name = entry.strip()
                if not name or "/" in name or "\\" in name or ".." in name or name in (".", ".."):
                    continue
                if f"/{name}]" in committed_contents or f"/{name}" in committed_contents:
                    skipped_committed.append(name)
                    continue
                target = (att_dir / name).resolve()
                try:
                    target.relative_to(att_dir)
                except ValueError:
                    continue
                if target.is_file():
                    try:
                        target.unlink(missing_ok=True)
                        deleted_names.append(name)
                    except OSError:
                        pass
            if att_dir.exists() and att_dir.is_dir():
                try:
                    if not any(att_dir.iterdir()):
                        att_dir.rmdir()
                except OSError:
                    pass
            handler._json_response(
                {"ok": True, "deleted": deleted_names, "skipped_committed": skipped_committed},
                status=200,
            )
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        return True

    if len(parts) == 2 and parts[1] == "execute-plan":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            det = cp.chat.get_conversation_detail(parts[0])
            if not det:
                handler._json_response({"ok": False, "error": "Conversation not found"}, status=404)
                return True
            conv = det["conversation"]
            msgs = det.get("messages") or []
            req_mid = str(body.get("plan_message_id") or "").strip()
            plan_msg = None
            plan_idx = -1
            for idx in range(len(msgs) - 1, -1, -1):
                m = msgs[idx]
                if not executable_plan(m):
                    continue
                if req_mid and str(m.get("id") or "") != req_mid:
                    continue
                plan_msg = m
                plan_idx = idx
                break
            if plan_msg is None or not str(plan_msg.get("content") or "").strip():
                handler._json_response(
                    {"ok": False, "error": "Không tìm thấy kế hoạch đã chốt để triển khai."},
                    status=404,
                )
                return True
            plan_md = plan_msg.get("metadata") if isinstance(plan_msg.get("metadata"), dict) else {}
            plan_turn_id = str(plan_md.get("planning_turn_id") or "").strip()
            orig_goal = ""
            if plan_turn_id:
                for m in msgs[:plan_idx]:
                    md = m.get("metadata") if isinstance(m.get("metadata"), dict) else {}
                    if m.get("sender") == "human" and str(md.get("planning_turn_id") or "").strip() == plan_turn_id:
                        orig_goal = str(m.get("content") or "").strip()
            if not orig_goal:
                for m in reversed(msgs[:plan_idx]):
                    if m.get("sender") == "human" and str(m.get("content") or "").strip():
                        orig_goal = str(m.get("content") or "").strip()
                        break
            if not orig_goal:
                orig_goal = str(conv.get("title") or "Triển khai kế hoạch đã duyệt")

            perm_mode = execution_permission(body.get("permission_mode", "auto"))
            base_cfg = conv.get("planning_config") if isinstance(conv.get("planning_config"), dict) else {}
            exec_cfg = {
                **base_cfg,
                "auto_execute": True,
                "executor_permission_mode": perm_mode,
                "execute_plan_message_id": str(plan_msg["id"]),
            }
            use_real_cli = _bool_option(body, "live_cli", True)
            if _bool_option(body, "async", True):
                job = srv._start_async_chat_job(
                    cp,
                    conversation_id=parts[0],
                    content=orig_goal,
                    mode="planning",
                    adapter_override="",
                    model="",
                    execution_profile=None,
                    feature_id=conv.get("feature_id"),
                    use_real_cli=use_real_cli,
                    planning_config=exec_cfg,
                )
                handler._json_response({"ok": True, "async": True, "job": job}, status=202)
            else:
                if srv._get_active_chat_job_for_conv(parts[0]) is not None:
                    handler._json_response(
                        {"ok": False, "error": "Cuộc hội thoại này đang có một yêu cầu đang xử lý. Hãy chờ hoặc bấm Dừng."},
                        status=409,
                    )
                    return True
                with srv._sync_chat_turn(parts[0]), cp.governor.slot_context(
                    "chat_sync",
                    f"sync-{secrets.token_hex(4)}",
                    metadata={"conversation_id": parts[0]},
                ):
                    res = cp.chat.send_message(
                        conversation_id=parts[0],
                        content=orig_goal,
                        mode="planning",
                        feature_id=conv.get("feature_id"),
                        planning_config=exec_cfg,
                        planning_responder=srv._make_planning_agent_responder(cp=cp) if use_real_cli else None,
                    )
                handler._json_response(res)
        except ConcurrencyLimitError as exc:
            handler._json_response(
                exc.to_dict(),
                status=exc.http_status,
                extra_headers={"Retry-After": str(exc.retry_after_seconds)},
            )
        except (ValueError, TypeError) as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except RuntimeError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=409)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    if len(parts) == 2 and parts[1] == "planning-config":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            det = cp.chat.get_conversation_detail(parts[0])
            if not det:
                handler._json_response({"ok": False, "error": "Conversation not found"}, status=404)
                return True
            conv = det["conversation"]
            proj = cp.db.get_project_by_id(conv["project_id"])
            policy = cp.gov.get_or_create_project_policy(proj["project_id"]) if proj else {}
            raw_cfg = body.get("planning_config")
            norm_cfg = None
            if isinstance(raw_cfg, dict) and raw_cfg.get("participants"):
                norm_cfg = normalize_planning_config(
                    raw_cfg,
                    verified_adapters=cp.db.list_adapter_capabilities(),
                    allowed_adapters=policy.get("allowed_adapters") or None,
                )
            updated = cp.chat.update_conversation_planning_config(
                parts[0],
                session_mode=body.get("session_mode"),
                planning_config=norm_cfg if norm_cfg is not None else (raw_cfg if isinstance(raw_cfg, dict) else None),
            )
            handler._json_response({"ok": True, "conversation": updated})
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    if len(parts) == 4 and parts[1] == "jobs" and parts[3] == "cancel":
        job = srv._cancel_chat_job(parts[0], parts[2])
        if not job:
            handler._json_response({"ok": False, "error": "Chat job not found"}, status=404)
        else:
            handler._json_response({"ok": True, "job": job})
        return True

    if len(parts) == 2 and parts[1] == "rename":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            updated = cp.chat.rename_conversation(parts[0], str(body.get("title") or ""))
            if not updated:
                handler._json_response({"ok": False, "error": "Conversation not found"}, status=404)
            else:
                handler._json_response({"ok": True, "conversation": updated})
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    if len(parts) == 2 and parts[1] == "archive":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            archived = cp.chat.archive_conversation(parts[0])
            if not archived:
                handler._json_response({"ok": False, "error": "Conversation not found"}, status=404)
            else:
                handler._json_response({"ok": True, "conversation": archived})
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    if len(parts) == 2 and parts[1] == "discard-empty":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            if body.get("expected_project_slug") is not None:
                _, verify_status, verify_err = _verify_conversation_project(
                    cp, parts[0], body.get("expected_project_slug")
                )
                if verify_err is not None:
                    if verify_status == 404:
                        handler._json_response({"ok": True, "deleted": False})
                    else:
                        handler._json_response(verify_err, status=verify_status)
                    return True
            if srv._get_active_chat_job_for_conv(parts[0]) is not None:
                handler._json_response({"ok": True, "deleted": False})
                return True
            deleted = cp.chat.delete_empty_conversation(parts[0])
            if deleted:
                att_root = (cp.guard.config.review_snapshots_dir / "chat-attachments").resolve()
                att_dir = (att_root / parts[0]).resolve()
                try:
                    att_dir.relative_to(att_root)
                    is_safe_child = att_dir != att_root
                except ValueError:
                    is_safe_child = False
                if is_safe_child and att_dir.exists() and att_dir.is_dir():
                    try:
                        shutil.rmtree(att_dir, ignore_errors=True)
                    except Exception:
                        pass
            handler._json_response({"ok": True, "deleted": bool(deleted)})
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    handler._json_response({"ok": False, "error": "Not found"}, status=404)
    return True
