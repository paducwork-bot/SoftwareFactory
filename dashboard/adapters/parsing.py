"""Structured CLI output & stream-JSON progress parsers (extracted from dashboard/cli_adapters.py)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


def _extract_text_from_obj(obj: dict[str, Any]) -> str:
    for key in ("response", "result", "text", "output", "content", "message"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict):
            nested = _extract_text_from_obj(val)
            if nested:
                return nested
        if isinstance(val, list):
            parts = []
            for item in val:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
            if parts:
                return "\n".join(parts).strip()
    return ""


def _extract_usage_from_obj(obj: dict[str, Any]) -> dict[str, Any]:
    usage: dict[str, Any] = {}
    src = obj.get("usage") or obj.get("stats") or {}
    if isinstance(src, dict):
        # Gemini CLI stats shape: {models: {...}} or flat tokens
        in_tok = src.get("input_tokens") or src.get("inputTokens") or src.get("prompt_tokens")
        out_tok = src.get("output_tokens") or src.get("outputTokens") or src.get("completion_tokens")
        tot_tok = src.get("total_tokens") or src.get("totalTokens")
        think_tok = src.get("thinking_tokens") or src.get("thinkingTokens")
        cache_tok = src.get("cache_read_tokens") or src.get("cacheReadTokens")
        if in_tok is not None:
            usage["input_tokens"] = in_tok
        if out_tok is not None:
            usage["output_tokens"] = out_tok
        if tot_tok is not None:
            usage["total_tokens"] = tot_tok
        if think_tok is not None:
            usage["thinking_tokens"] = think_tok
        if cache_tok is not None:
            usage["cache_read_tokens"] = cache_tok
        if isinstance(src.get("models"), dict) and not usage:
            total_in = 0
            total_out = 0
            for mdata in src["models"].values():
                if isinstance(mdata, dict):
                    toks = mdata.get("tokens") or {}
                    total_in += int(toks.get("prompt", 0) or toks.get("input", 0) or 0)
                    total_out += int(toks.get("candidates", 0) or toks.get("output", 0) or 0)
            if total_in or total_out:
                usage["input_tokens"] = total_in
                usage["output_tokens"] = total_out
                usage["total_tokens"] = total_in + total_out

    cost = obj.get("total_cost_usd") or obj.get("cost_usd") or (src.get("cost_usd") if isinstance(src, dict) else None)
    if cost is not None:
        usage["cost_usd"] = round(float(cost), 6)
    return usage


def parse_cli_output(adapter_id: str, stdout: str, stderr: str) -> dict[str, Any]:
    """
    Paperclip-style uniform parser for JSON, NDJSON (stream-json), and plain text outputs.
    Returns: {reply, session_id, usage, model_used, parsed_format}
    """
    raw = (stdout or "").strip()
    result: dict[str, Any] = {
        "reply": "",
        "session_id": "",
        "usage": {},
        "model_used": "",
        "parsed_format": "text",
    }
    if not raw:
        return result

    # 1) Try whole-payload JSON (claude/gemini/agy --output-format json)
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            result["parsed_format"] = "json"
            result["reply"] = _extract_text_from_obj(obj)
            result["session_id"] = str(
                obj.get("session_id")
                or obj.get("sessionId")
                or obj.get("conversation_id")
                or obj.get("conversationId")
                or obj.get("thread_id")
                or ""
            )
            result["model_used"] = str(obj.get("model") or obj.get("model_name") or "")
            result["usage"] = _extract_usage_from_obj(obj)
            if result["reply"]:
                return result
    except Exception:
        pass

    # 2) Try NDJSON / stream-json (codex exec --json, agy --output-format stream-json, stream-json events)
    chunks: list[str] = []
    saw_tool_since_msg = False
    saw_protocol_event = False
    parsed_lines = 0
    authoritative_usage: dict[str, Any] = {}
    fallback_usage: dict[str, Any] = {}
    stream_error = ""
    for line in raw.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        parsed_lines += 1

        sid = (
            ev.get("session_id")
            or ev.get("sessionId")
            or ev.get("conversation_id")
            or ev.get("conversationId")
            or ev.get("thread_id")
        )
        if sid and not result["session_id"]:
            result["session_id"] = str(sid)
        if ev.get("model") and not result["model_used"]:
            result["model_used"] = str(ev["model"])

        # Antigravity CLI `agy --output-format stream-json` schema:
        ev_event = str(ev.get("event") or "").lower()
        if ev_event == "init":
            saw_protocol_event = True
            init_obj = ev.get("init") if isinstance(ev.get("init"), dict) else {}
            if init_obj.get("model") and not result["model_used"]:
                result["model_used"] = str(init_obj["model"])
            continue
        if ev_event == "step_update" and isinstance(ev.get("step_update"), dict):
            saw_protocol_event = True
            su = ev["step_update"]
            su_sid = su.get("conversation_id") or su.get("conversationId")
            if su_sid and not result["session_id"]:
                result["session_id"] = str(su_sid)
            st_type = str(su.get("step_type") or "").lower()
            if st_type == "tool":
                saw_tool_since_msg = True
            elif st_type == "agent_response":
                delta = su.get("text_delta")
                if isinstance(delta, str) and delta:
                    if saw_tool_since_msg and delta.strip():
                        chunks = [delta]
                        saw_tool_since_msg = False
                    else:
                        chunks.append(delta)
            su_u = _extract_usage_from_obj(su)
            if su_u:
                fallback_usage.update(su_u)
            continue
        if ev_event == "result":
            saw_protocol_event = True
            res_obj = ev.get("result") if isinstance(ev.get("result"), dict) else ev
            res_sid = res_obj.get("conversation_id") or res_obj.get("conversationId") or res_obj.get("session_id")
            if res_sid and not result["session_id"]:
                result["session_id"] = str(res_sid)
            if res_obj.get("model") and not result["model_used"]:
                result["model_used"] = str(res_obj["model"])
            res_u = _extract_usage_from_obj(res_obj)
            if res_u:
                authoritative_usage = res_u
            if str(res_obj.get("status") or "").upper() == "ERROR" and res_obj.get("error"):
                stream_error = str(res_obj["error"]).strip()
            txt = _extract_text_from_obj(res_obj)
            if txt:
                chunks = [txt]
                saw_tool_since_msg = False
            continue

        u = _extract_usage_from_obj(ev)
        if u:
            result["usage"].update(u)

        ev_type = str(ev.get("type") or "").lower()
        if ev_type:
            saw_protocol_event = True
        if ev_type == "message" and ev.get("role") == "assistant" and ev.get("content"):
            txt = str(ev["content"])
            if saw_tool_since_msg and txt.strip():
                chunks = [txt]
                saw_tool_since_msg = False
            else:
                chunks.append(txt)
        elif ev_type in ("result", "final", "turn.completed"):
            txt = _extract_text_from_obj(ev)
            if txt:
                chunks = [txt]
                saw_tool_since_msg = False
        elif ev_type == "item.completed" and isinstance(ev.get("item"), dict):
            item = ev["item"]
            item_type = str(item.get("type") or "").lower()
            if item_type in ("agent_message", "message") and item.get("text"):
                txt = str(item["text"]).strip()
                if txt:
                    if saw_tool_since_msg:
                        chunks = [txt]
                        saw_tool_since_msg = False
                    else:
                        chunks.append(txt)
            elif item_type in ("command_execution", "file_change", "mcp_tool_call", "function_call", "tool_call", "tool_use"):
                saw_tool_since_msg = True
        elif ev_type == "text" and ev.get("part", {}).get("text"):
            chunks.append(str(ev["part"]["text"]))
        elif not ev_type and isinstance(ev.get("response"), str) and ev["response"].strip():
            chunks = [ev["response"].strip()]
            saw_tool_since_msg = False

    if parsed_lines > 0:
        result["parsed_format"] = "stream-json"
        if authoritative_usage:
            result["usage"].update(authoritative_usage)
        elif fallback_usage and not result["usage"]:
            result["usage"].update(fallback_usage)
        if stream_error:
            result["error"] = stream_error
        if chunks:
            sep = "\n\n" if adapter_id == "codex_local" else ""
            result["reply"] = sep.join(chunks).strip()
            return result
        if saw_protocol_event:
            return result

    # 3) Fallback: plain text (strip ANSI escape codes)
    clean_text = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", raw).strip()
    result["reply"] = clean_text
    return result


def _is_startup_stderr_noise(line: str) -> bool:
    low = line.strip().lower()
    if not low:
        return True
    if low == "reading additional input from stdin...":
        return True
    if "rmcp::transport::worker" in low and "authrequired" in low:
        return True
    return False


def _format_timeout_error(
    timeout_reason: str,
    idle_timeout: float,
    max_wall: float | None,
    elapsed_seconds: float,
) -> str:
    if timeout_reason == "wall" and max_wall is not None:
        return f"CLI timed out after {int(round(max_wall))}s (max runtime limit)"
    if timeout_reason == "idle" and (max_wall is None or max_wall > idle_timeout):
        return f"CLI timed out after {int(round(idle_timeout))}s without output (total {int(round(elapsed_seconds))}s)"
    return f"CLI timed out after {int(round(idle_timeout))}s"


def _format_agy_tool_progress(su: dict[str, Any]) -> dict[str, Any]:
    tool_info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
    tname = str(su.get("tool_name") or tool_info.get("name") or "").strip()
    params = tool_info.get("parameters") if isinstance(tool_info.get("parameters"), dict) else {}
    state = str(su.get("state") or "").upper()
    is_active = state != "DONE"
    step_idx = su.get("step_index")

    if tname in ("read_file", "view_file", "list_dir"):
        raw_path = str(
            params.get("Path")
            or params.get("path")
            or params.get("AbsolutePath")
            or params.get("DirectoryPath")
            or ""
        ).strip().strip('"')
        short_name = Path(raw_path).name if raw_path else ""
        verb = "Đang đọc" if is_active else "Đã đọc"
        label = f"{verb}: {short_name[:60]}" if short_name else f"{verb} tệp..."
        return {
            "stage": label,
            "step": is_active,
            "tool_event": {
                "id": f"step-{step_idx}" if step_idx is not None else tname,
                "name": tname,
                "state": "running" if is_active else "done",
                "label": label,
                "detail": raw_path[-120:] if raw_path else "",
            },
        }

    if tname == "run_command":
        cmd_str = str(params.get("CommandLine") or params.get("command") or "").strip().strip('"')
        short_cmd = cmd_str.replace("\n", " ").strip()[:65]
        verb = "Đang chạy lệnh" if is_active else "Vừa chạy xong"
        label = f"{verb}: {short_cmd}" if short_cmd else verb
        return {
            "stage": label,
            "step": is_active,
            "tool_event": {
                "id": f"step-{step_idx}" if step_idx is not None else tname,
                "name": tname,
                "state": "running" if is_active else "done",
                "label": label,
                "detail": short_cmd,
            },
        }

    if tname in ("grep_search", "find_by_name"):
        q = str(
            params.get("Query")
            or params.get("Pattern")
            or params.get("query")
            or params.get("pattern")
            or ""
        ).strip().strip('"')[:55]
        verb = "Đang tìm kiếm" if is_active else "Đã tìm xong"
        label = f"{verb}: {q}" if q else verb
        return {
            "stage": label,
            "step": is_active,
            "tool_event": {
                "id": f"step-{step_idx}" if step_idx is not None else tname,
                "name": tname,
                "state": "running" if is_active else "done",
                "label": label,
                "detail": q,
            },
        }

    verb = "Đang dùng tool" if is_active else "Đã xong tool"
    label = f"{verb}: {tname}" if tname else f"{verb}..."
    return {
        "stage": label,
        "step": is_active,
        "tool_event": {
            "id": f"step-{step_idx}" if step_idx is not None else (tname or "tool"),
            "name": tname or "tool",
            "state": "running" if is_active else "done",
            "label": label,
            "detail": "",
        },
    }


def _extract_progress_event(adapter_id: str, raw_line: str) -> dict[str, Any] | None:
    line = (raw_line or "").strip()
    if not line or not line.startswith("{"):
        return None
    try:
        ev = json.loads(line)
    except Exception:
        return None
    if not isinstance(ev, dict):
        return None

    ev_event = str(ev.get("event") or "").lower()
    if ev_event == "init":
        init_obj = ev.get("init") if isinstance(ev.get("init"), dict) else {}
        mdl = str(init_obj.get("model") or "").strip()
        stage = f"Đã kết nối ({mdl}) · Đang phân tích..." if mdl else "Đã kết nối · Đang phân tích..."
        return {"stage": stage, "step": False, "model": mdl}
    if ev_event == "step_update" and isinstance(ev.get("step_update"), dict):
        su = ev["step_update"]
        st_type = str(su.get("step_type") or "").lower()
        st_state = str(su.get("state") or "").upper()
        if st_type == "user_input":
            return {"stage": "Đang suy luận...", "step": False}
        if st_type in ("thought", "thinking", "reasoning"):
            td = str(su.get("text_delta") or su.get("thought_delta") or su.get("thinking_delta") or su.get("text") or "")
            out_t: dict[str, Any] = {"stage": "Đang suy luận...", "step": False}
            if td:
                out_t["thought_delta"] = td
            return out_t
        if st_type == "tool":
            return _format_agy_tool_progress(su)
        if st_type == "agent_response":
            td = su.get("thought_delta") or su.get("thinking_delta")
            delta = su.get("text_delta")
            if isinstance(delta, str) and delta:
                out_r: dict[str, Any] = {
                    "stage": "Đang viết phản hồi...",
                    "step": False,
                    "text_delta": delta,
                    "step_index": su.get("step_index"),
                }
                if isinstance(td, str) and td:
                    out_r["thought_delta"] = td
                return out_r
            if isinstance(td, str) and td:
                return {"stage": "Đang suy luận...", "step": False, "thought_delta": td}
            if st_state == "DONE":
                return {"stage": "Đang suy luận bước tiếp theo...", "step": False}
        return None
    if ev_event == "result":
        return {"stage": "Đang hoàn tất câu trả lời...", "step": False}

    ev_type = str(ev.get("type") or "").lower()
    if ev_type in ("item.started", "item.completed") and isinstance(ev.get("item"), dict):
        item = ev["item"]
        itype = str(item.get("type") or "").lower()
        if itype == "command_execution":
            cmd_str = str(item.get("command") or "").strip()
            m = re.match(r'^/bin/(?:z?sh|bash)\s+-lc\s+"(.*)"$', cmd_str, re.S)
            short_cmd = (m.group(1) if m else cmd_str).replace("\n", " ").strip()[:80]
            verb = "Đang chạy lệnh" if ev_type == "item.started" else "Vừa chạy xong"
            label = f"{verb}: {short_cmd}" if short_cmd else verb
            return {
                "stage": label,
                "step": ev_type == "item.started",
                "tool_event": {
                    "id": str(item.get("id") or short_cmd[:32] or "cmd"),
                    "name": "command_execution",
                    "state": "running" if ev_type == "item.started" else "done",
                    "label": label,
                    "detail": short_cmd,
                },
            }
        if itype == "file_change":
            changes = item.get("changes") if isinstance(item.get("changes"), list) else []
            names = [Path(str(c.get("path") or "")).name for c in changes if isinstance(c, dict) and c.get("path")]
            names = [n for n in names if n]
            summary = ", ".join(names[:3]) + (f" (+{len(names) - 3})" if len(names) > 3 else "")
            verb = "Đang sửa tệp" if ev_type == "item.started" else "Đã sửa tệp"
            label = f"{verb}: {summary}" if summary else f"{verb}..."
            detail = ", ".join(
                str(c.get("path") or "")[-100:] for c in changes[:3] if isinstance(c, dict) and c.get("path")
            )
            return {
                "stage": label,
                "step": ev_type == "item.started",
                "tool_event": {
                    "id": str(item.get("id") or summary[:32] or "file_change"),
                    "name": "file_change",
                    "state": "running" if ev_type == "item.started" else "done",
                    "label": label,
                    "detail": detail,
                },
            }
        if itype == "reasoning":
            raw_txt = str(item.get("text") or "").strip()
            lines = raw_txt.replace("*", "").strip().splitlines()
            label = lines[0][:70] if lines else "Đang suy luận..."
            out_r2: dict[str, Any] = {"stage": f"Suy luận: {label}", "step": False}
            if raw_txt:
                out_r2["thought_delta"] = raw_txt + "\n"
            return out_r2
        if itype in ("agent_message", "message") and item.get("text"):
            full_msg = str(item["text"]).strip()
            preview = full_msg.replace("\n", " ")[:160]
            return {
                "stage": "Đang tổng hợp phản hồi...",
                "preview": preview,
                "text_delta": full_msg,
                "replace_text": True,
                "step": False,
            }
    elif ev_type == "content_block_delta" and isinstance(ev.get("delta"), dict):
        d = ev["delta"]
        if d.get("type") == "text_delta" and d.get("text"):
            return {"stage": "Đang viết phản hồi...", "step": False, "text_delta": str(d["text"])}
        if d.get("type") == "thinking_delta" and d.get("thinking"):
            return {"stage": "Đang suy luận...", "step": False, "thought_delta": str(d["thinking"])}
    elif ev_type in ("tool_use", "tool_call"):
        name = str(ev.get("name") or ev.get("tool") or "").strip()
        label = f"Đang dùng tool: {name}" if name else "Đang dùng tool..."
        return {
            "stage": label,
            "step": True,
            "tool_event": {
                "id": str(ev.get("id") or name or "tool"),
                "name": name or "tool",
                "state": "running",
                "label": label,
                "detail": "",
            },
        }
    elif ev_type in ("turn.completed", "result", "final"):
        return {"stage": "Đang hoàn tất câu trả lời...", "step": False}
    return None
