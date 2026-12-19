"""Structured CLI output & stream-JSON progress parsers (extracted from dashboard/cli_adapters.py)."""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path
from typing import Any


_PERM_DENIED_SUBSTRINGS = (
    "permission that headless mode cannot prompt",
    "headless mode cannot prompt",
    "auto-denied",
    "permission check failed",
    "user denied permission",
    "denied permission to run",
    "denied by permission policy",
    "denied by policy",
    "not allowed in read-only",
    "requires approval in non-interactive",
    "requires permission in headless",
)
_REQ_PERM_RE = re.compile(r'required\s+the\s+["\']?([a-zA-Z0-9_.:-]+)["\']?\s+permission', re.IGNORECASE)
_SAFE_CMD_TOKEN_RE = re.compile(r"^[A-Za-z0-9._/@:-]+$")


def _resolve_command_resource_id(cmd_str: str) -> str:
    """Resolve a canonical resource_id from an untruncated completed command (never raises)."""
    raw = str(cmd_str or "").strip()
    if not raw:
        return ""
    try:
        try:
            from control_plane.resource_feedback import command_id
        except ImportError:
            from ..control_plane.resource_feedback import command_id
        return str(command_id(raw) or "").strip()
    except Exception:
        return ""


def _is_permission_denial_text(text: str) -> bool:
    low = (text or "").lower()
    if not low:
        return False
    if any(tok in low for tok in _PERM_DENIED_SUBSTRINGS):
        return True
    if "permissions.allow" in low and ("denied" in low or "permission" in low):
        return True
    if "--dangerously-skip-permissions" in low and ("denied" in low or "permission" in low or "no output produced" in low):
        return True
    return False


def _extract_required_permission_names(text: str) -> list[str]:
    out: list[str] = []
    for m in _REQ_PERM_RE.finditer(text or ""):
        name = m.group(1).strip()
        if name and name not in out:
            out.append(name)
    return out


def _extract_denied_tool_from_step(su: dict[str, Any]) -> dict[str, str] | None:
    if str(su.get("step_type") or "").lower() != "tool":
        return None
    if str(su.get("state") or "").upper() != "ERROR":
        return None
    tool_info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
    raw_err = tool_info.get("error")
    err_msg = ""
    if isinstance(raw_err, dict):
        err_msg = str(raw_err.get("message") or raw_err.get("error") or "").strip()
    elif isinstance(raw_err, str):
        err_msg = raw_err.strip()
    if not _is_permission_denial_text(err_msg):
        return None
    tname = str(su.get("tool_name") or tool_info.get("name") or "").strip()
    params = tool_info.get("parameters") if isinstance(tool_info.get("parameters"), dict) else {}
    cmd = str(params.get("CommandLine") or params.get("command") or params.get("cmd") or "").strip()
    target = cmd or str(
        params.get("Path")
        or params.get("path")
        or params.get("file_path")
        or params.get("TargetFile")
        or params.get("DirectoryPath")
        or ""
    ).strip()
    first_line = err_msg.splitlines()[0].strip()[:280] if err_msg else ""
    return {
        "tool_name": tname,
        "command": cmd,
        "target": target,
        "reason": first_line,
    }


def _extract_permission_denials_from_list(raw_items: Any) -> tuple[list[str], list[str], list[dict[str, str]]]:
    """Normalize agy `denied_actions` and claude `permission_denials` arrays."""
    perms: list[str] = []
    displays: list[str] = []
    tools: list[dict[str, str]] = []
    if not isinstance(raw_items, list):
        return perms, displays, tools
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        action = str(item.get("action") or "").strip()
        disp = str(item.get("display_name") or item.get("displayName") or "").strip()
        if action and action not in perms:
            perms.append(action)
        if disp and disp not in displays:
            displays.append(disp)
        # Claude Code `permission_denials`: {tool_name, tool_input: {command/file_path/...}}
        tname = str(item.get("tool_name") or item.get("toolName") or "").strip()
        tinput = item.get("tool_input") if isinstance(item.get("tool_input"), dict) else {}
        if tname:
            if not disp and tname not in displays:
                displays.append(tname)
            cmd = str(tinput.get("command") or tinput.get("CommandLine") or tinput.get("cmd") or "").strip()
            target = cmd or str(tinput.get("file_path") or tinput.get("path") or tinput.get("Path") or "").strip()
            if cmd and "command" not in perms:
                perms.append("command")
            elif not perms:
                perms.append(tname.lower())
            tools.append({
                "tool_name": tname,
                "command": cmd,
                "target": target,
                "reason": str(item.get("reason") or "").strip()[:280],
            })
    return perms, displays, tools


def _suggest_settings_allow_rule(permissions: list[str], blocked_tools: list[dict[str, str]]) -> str:
    for item in blocked_tools:
        cmd = str(item.get("command") or "").strip()
        if not cmd:
            continue
        first_line = cmd.splitlines()[0].strip()
        # Strip chained shell segments for a safe prefix rule suggestion
        for sep in ("&&", "||", ";", "|"):
            if sep in first_line:
                first_line = first_line.split(sep, 1)[0].strip()
        try:
            tokens = shlex.split(first_line)
        except ValueError:
            tokens = first_line.split()
        # Drop leading VAR=value env prefixes
        while tokens and "=" in tokens[0] and not tokens[0].startswith("-"):
            tokens.pop(0)
        if not tokens:
            continue
        exe = tokens[0]
        if not _SAFE_CMD_TOKEN_RE.match(exe):
            continue
        rule_tokens = [exe]
        if len(tokens) > 1 and not tokens[1].startswith("-") and _SAFE_CMD_TOKEN_RE.match(tokens[1]):
            rule_tokens.append(tokens[1])
        return f"command({' '.join(rule_tokens)})"
    if "command" in permissions:
        return "command(<lệnh>)"
    if permissions:
        return f"{permissions[0]}(<target>)"
    return ""


def _build_permission_denial_payload(
    *,
    permissions: list[str],
    display_names: list[str],
    blocked_tools: list[dict[str, str]],
    raw_message: str = "",
) -> dict[str, Any]:
    dedup_perms: list[str] = []
    for p in permissions:
        ps = str(p or "").strip()
        if ps and ps not in dedup_perms:
            dedup_perms.append(ps)
    dedup_displays: list[str] = []
    for d in display_names:
        ds = str(d or "").strip()
        if ds and ds not in dedup_displays:
            dedup_displays.append(ds)
    dedup_tools: list[dict[str, str]] = []
    seen_tool_keys: set[tuple[str, str]] = set()
    for t in blocked_tools:
        if not isinstance(t, dict):
            continue
        key = (str(t.get("tool_name") or ""), str(t.get("target") or t.get("command") or ""))
        if key in seen_tool_keys:
            continue
        seen_tool_keys.add(key)
        dedup_tools.append({
            "tool_name": str(t.get("tool_name") or ""),
            "command": str(t.get("command") or ""),
            "target": str(t.get("target") or ""),
            "reason": str(t.get("reason") or ""),
        })
    if not dedup_perms and any(t.get("command") for t in dedup_tools):
        dedup_perms.append("command")
    return {
        "permissions": dedup_perms,
        "display_names": dedup_displays,
        "blocked_tools": dedup_tools,
        "settings_hint": _suggest_settings_allow_rule(dedup_perms, dedup_tools),
        "raw_message": str(raw_message or "").strip()[:800],
    }


def extract_permission_denial_info(run: dict[str, Any]) -> dict[str, Any] | None:
    """Detect headless/tool permission-denied failures from a CLI run record (structured or raw)."""
    if not isinstance(run, dict) or run.get("ok") or run.get("timed_out") or run.get("cancelled"):
        return None

    existing = run.get("permission_denied")
    perms: list[str] = []
    displays: list[str] = []
    blocked_tools: list[dict[str, str]] = []
    raw_message = ""
    found = False

    if isinstance(existing, dict) and existing:
        found = True
        perms.extend(str(p) for p in (existing.get("permissions") or []) if p)
        displays.extend(str(d) for d in (existing.get("display_names") or []) if d)
        blocked_tools.extend(t for t in (existing.get("blocked_tools") or []) if isinstance(t, dict))
        raw_message = str(existing.get("raw_message") or "").strip()

    err_text = str(run.get("error") or "").strip()
    stderr_text = str(run.get("raw_stderr") or "").strip()
    stdout_text = str(run.get("raw_stdout") or "").strip()

    for line in reversed(stderr_text.splitlines()):
        if _is_permission_denial_text(line):
            found = True
            if not raw_message or len(line.strip()) > len(raw_message):
                raw_message = line.strip()
            perms.extend(_extract_required_permission_names(line))
            break

    if _is_permission_denial_text(err_text):
        found = True
        if not raw_message or len(err_text) > len(raw_message):
            raw_message = err_text
        perms.extend(_extract_required_permission_names(err_text))

    # Inspect raw_stdout stream-json / json if we haven't already extracted blocked tool details
    if stdout_text and (not blocked_tools or not found):
        for line in stdout_text.splitlines():
            s = line.strip()
            if not s or not s.startswith("{"):
                continue
            try:
                ev = json.loads(s)
            except Exception:
                continue
            if not isinstance(ev, dict):
                continue
            ev_event = str(ev.get("event") or "").lower()
            if ev_event == "step_update" and isinstance(ev.get("step_update"), dict):
                dt = _extract_denied_tool_from_step(ev["step_update"])
                if dt:
                    found = True
                    blocked_tools.append(dt)
            elif ev_event == "result":
                res_obj = ev.get("result") if isinstance(ev.get("result"), dict) else ev
                p1, d1, t1 = _extract_permission_denials_from_list(
                    res_obj.get("denied_actions") or res_obj.get("permission_denials")
                )
                if p1 or d1 or t1:
                    found = True
                    perms.extend(p1)
                    displays.extend(d1)
                    blocked_tools.extend(t1)
            else:
                p2, d2, t2 = _extract_permission_denials_from_list(
                    ev.get("denied_actions") or ev.get("permission_denials")
                )
                if p2 or d2 or t2:
                    found = True
                    perms.extend(p2)
                    displays.extend(d2)
                    blocked_tools.extend(t2)

    if not found:
        return None
    return _build_permission_denial_payload(
        permissions=perms,
        display_names=displays,
        blocked_tools=blocked_tools,
        raw_message=raw_message or err_text,
    )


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


def _first_not_none(d: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


def _safe_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _extract_usage_from_obj(obj: dict[str, Any]) -> dict[str, Any]:
    usage: dict[str, Any] = {}
    raw_usage = obj.get("usage")
    raw_stats = obj.get("stats")
    src: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else (raw_stats if isinstance(raw_stats, dict) else {})
    if src:
        # Gemini CLI stats shape: {models: {...}} or flat tokens
        in_tok = _safe_int(_first_not_none(src, "input_tokens", "inputTokens", "prompt_tokens"))
        out_tok = _safe_int(_first_not_none(src, "output_tokens", "outputTokens", "completion_tokens"))
        tot_tok = _safe_int(_first_not_none(src, "total_tokens", "totalTokens"))
        think_tok = _safe_int(
            _first_not_none(src, "thinking_tokens", "thinkingTokens", "reasoning_output_tokens", "reasoning_tokens")
        )
        cache_tok = _safe_int(
            _first_not_none(
                src,
                "cache_read_tokens",
                "cacheReadTokens",
                "cached_input_tokens",
                "cache_read_input_tokens",
                "prompt_cache_hit_tokens",
            )
        )
        if cache_tok is None and isinstance(src.get("prompt_tokens_details"), dict):
            cache_tok = _safe_int(src["prompt_tokens_details"].get("cached_tokens"))
        cache_create_tok = _safe_int(
            _first_not_none(src, "cache_creation_input_tokens", "cache_write_tokens", "cacheCreationInputTokens")
        )
        if in_tok is not None:
            usage["input_tokens"] = in_tok
        if out_tok is not None:
            usage["output_tokens"] = out_tok
        if tot_tok is not None:
            usage["total_tokens"] = tot_tok
        elif in_tok is not None or out_tok is not None:
            usage["total_tokens"] = (in_tok or 0) + (out_tok or 0)
        if think_tok is not None:
            usage["thinking_tokens"] = think_tok
        if cache_tok is not None:
            usage["cache_read_tokens"] = cache_tok
            usage["cached_input_tokens"] = cache_tok
        if cache_create_tok is not None:
            usage["cache_creation_input_tokens"] = cache_create_tok
        if "cache_read_input_tokens" in src or "cache_creation_input_tokens" in src:
            usage["usage_semantics"] = "anthropic"
        elif in_tok is not None or cache_tok is not None:
            usage["usage_semantics"] = "inclusive"
        if isinstance(src.get("models"), dict) and not usage:
            total_in = 0
            total_out = 0
            total_cached = 0
            total_thoughts = 0
            saw_any = False
            for mdata in src["models"].values():
                if isinstance(mdata, dict):
                    toks = mdata.get("tokens")
                    if isinstance(toks, dict):
                        pi = _safe_int(_first_not_none(toks, "prompt", "input"))
                        po = _safe_int(_first_not_none(toks, "candidates", "output"))
                        pc = _safe_int(_first_not_none(toks, "cached", "cache_read_tokens", "cached_input_tokens"))
                        pt = _safe_int(_first_not_none(toks, "thoughts", "thinking"))
                        if pi is not None:
                            total_in += pi
                            saw_any = True
                        if po is not None:
                            total_out += po
                            saw_any = True
                        if pc is not None:
                            total_cached += pc
                            saw_any = True
                        if pt is not None:
                            total_thoughts += pt
                            saw_any = True
            if saw_any:
                usage["input_tokens"] = total_in
                usage["output_tokens"] = total_out
                usage["total_tokens"] = total_in + total_out
                if total_cached > 0:
                    usage["cache_read_tokens"] = total_cached
                    usage["cached_input_tokens"] = total_cached
                if total_thoughts > 0:
                    usage["thinking_tokens"] = total_thoughts
                usage["usage_semantics"] = "inclusive"

    cost = _first_not_none(obj, "total_cost_usd", "cost_usd")
    if cost is None and src:
        cost = _first_not_none(src, "total_cost_usd", "cost_usd")
    if cost is not None and not isinstance(cost, bool):
        try:
            usage["cost_usd"] = round(float(cost), 6)
        except (TypeError, ValueError):
            pass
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
        if stderr:
            for raw_err_line in reversed(stderr.strip().splitlines()):
                low_err = raw_err_line.strip().lower()
                if _is_permission_denial_text(raw_err_line) or any(
                    tok in low_err
                    for tok in (
                        "quota", "rate limit", "rate_limit", "429", "resource_exhausted",
                        "insufficient_quota", "usage limit", "limit reached", "overloaded",
                        "capacity", "unauthorized", "401", "403", "no output produced", "auto-denied",
                    )
                ):
                    result["error"] = raw_err_line.strip()[:800]
                    if _is_permission_denial_text(raw_err_line):
                        result["permission_denied"] = _build_permission_denial_payload(
                            permissions=_extract_required_permission_names(raw_err_line),
                            display_names=[],
                            blocked_tools=[],
                            raw_message=raw_err_line.strip(),
                        )
                    break
        return result

    # 1) Try whole-payload JSON (claude/gemini/agy --output-format json)
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict) and not (
            adapter_id == "agy_local" and obj.get("event") == "result"
        ):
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
            is_err = bool(obj.get("is_error")) or str(obj.get("status") or "").upper() == "ERROR"
            raw_err = obj.get("error")
            err_str = ""
            if isinstance(raw_err, dict):
                err_str = str(raw_err.get("message") or raw_err.get("error") or raw_err.get("type") or raw_err).strip()
            elif isinstance(raw_err, str) and raw_err.strip():
                err_str = raw_err.strip()
            elif is_err:
                err_str = result["reply"] or "CLI returned an error response"
            if err_str or is_err:
                result["error"] = err_str or "CLI returned an error response"
                if is_err and result["reply"] == result["error"]:
                    result["reply"] = ""
                return result
            if result["reply"]:
                return result
            # Whole-payload JSON returned no reply but reported denied_actions / permission_denials
            jp, jd, jt = _extract_permission_denials_from_list(
                obj.get("denied_actions") or obj.get("permission_denials")
            )
            if jp or jd or jt:
                raw_perm_line = ""
                if stderr:
                    for raw_err_line in reversed(stderr.strip().splitlines()):
                        if _is_permission_denial_text(raw_err_line):
                            raw_perm_line = raw_err_line.strip()[:800]
                            jp.extend(_extract_required_permission_names(raw_perm_line))
                            break
                perm_payload = _build_permission_denial_payload(
                    permissions=jp,
                    display_names=jd,
                    blocked_tools=jt,
                    raw_message=raw_perm_line,
                )
                result["permission_denied"] = perm_payload
                perm_label = ", ".join(perm_payload["permissions"]) or "tool"
                result["error"] = raw_perm_line or (
                    f'Permission denied in headless mode: required "{perm_label}" permission (auto-denied).'
                )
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
    denied_perms: list[str] = []
    denied_displays: list[str] = []
    denied_tools: list[dict[str, str]] = []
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
            init_sid = (
                init_obj.get("conversation_id")
                or init_obj.get("conversationId")
                or init_obj.get("session_id")
                or init_obj.get("sessionId")
            )
            if init_sid and not result["session_id"]:
                result["session_id"] = str(init_sid)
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
                dt = _extract_denied_tool_from_step(su)
                if dt:
                    denied_tools.append(dt)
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
            rp, rd, rt = _extract_permission_denials_from_list(
                res_obj.get("denied_actions") or res_obj.get("permission_denials")
            )
            if rp or rd or rt:
                denied_perms.extend(rp)
                denied_displays.extend(rd)
                denied_tools.extend(rt)
            txt = _extract_text_from_obj(res_obj)
            if txt:
                chunks = [txt]
                saw_tool_since_msg = False
            continue

        ev_type = str(ev.get("type") or "").lower()
        u = _extract_usage_from_obj(ev)
        if u:
            if ev_type == "turn.completed" and result["usage"]:
                # Multi-turn Codex streams emit per-turn usage; accumulate rather than overwrite.
                for num_k in (
                    "input_tokens",
                    "output_tokens",
                    "total_tokens",
                    "cache_read_tokens",
                    "cached_input_tokens",
                    "cache_creation_input_tokens",
                    "thinking_tokens",
                ):
                    if num_k in u and isinstance(u[num_k], int):
                        result["usage"][num_k] = int(result["usage"].get(num_k) or 0) + int(u[num_k])
                if "cost_usd" in u and isinstance(u["cost_usd"], (int, float)):
                    result["usage"]["cost_usd"] = round(
                        float(result["usage"].get("cost_usd") or 0.0) + float(u["cost_usd"]), 6
                    )
                if u.get("usage_semantics"):
                    result["usage"]["usage_semantics"] = u["usage_semantics"]
            else:
                result["usage"].update(u)

        if ev_type:
            saw_protocol_event = True
        if ev_type == "message" and ev.get("role") == "assistant" and ev.get("content"):
            raw_content = ev.get("content")
            txt = raw_content if isinstance(raw_content, str) else _extract_text_from_obj(ev)
            if txt:
                if saw_tool_since_msg and txt.strip():
                    chunks = [txt]
                    saw_tool_since_msg = False
                else:
                    chunks.append(txt)
        elif ev_type in ("result", "final", "turn.completed"):
            if adapter_id == "codex_local" and ev_type == "turn.completed":
                # A reconnect notice is not a failure if the turn later completed.
                stream_error = ""
            ep, ed, et = _extract_permission_denials_from_list(
                ev.get("denied_actions") or ev.get("permission_denials")
            )
            if ep or ed or et:
                denied_perms.extend(ep)
                denied_displays.extend(ed)
                denied_tools.extend(et)
            txt = _extract_text_from_obj(ev)
            if txt:
                chunks = [txt]
                saw_tool_since_msg = False
        elif ev_type == "error":
            raw_err_obj = ev.get("error")
            if isinstance(raw_err_obj, dict):
                err_m = str(raw_err_obj.get("message") or ev.get("message") or "").strip()
            else:
                err_m = str(ev.get("message") or raw_err_obj or "").strip()
            if err_m:
                stream_error = err_m
        elif ev_type == "turn.failed":
            raw_err_obj = ev.get("error")
            if isinstance(raw_err_obj, dict):
                err_m = str(raw_err_obj.get("message") or ev.get("message") or "").strip()
            else:
                err_m = str(raw_err_obj or ev.get("message") or "").strip()
            if err_m:
                stream_error = err_m
        elif ev_type == "item.completed" and isinstance(ev.get("item"), dict):
            item = ev["item"]
            item_type = str(item.get("type") or "").lower()
            if item_type in ("agent_message", "message") and item.get("text"):
                txt = str(item["text"]).strip()
                if txt:
                    if saw_tool_since_msg or item.get("phase") == "final_answer":
                        chunks = [txt]
                        saw_tool_since_msg = False
                    else:
                        chunks.append(txt)
            elif item_type in ("command_execution", "file_change", "mcp_tool_call", "function_call", "tool_call", "tool_use"):
                saw_tool_since_msg = True
        elif ev_type == "text" and isinstance(ev.get("part"), dict) and ev["part"].get("text"):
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
            if not result.get("error") and stderr:
                for raw_err_line in reversed(stderr.strip().splitlines()):
                    low_err = raw_err_line.strip().lower()
                    if any(
                        tok in low_err
                        for tok in (
                            "no output produced", "auto-denied", "quota", "rate limit",
                            "rate_limit", "429", "resource_exhausted", "insufficient_quota",
                            "usage limit", "limit reached", "overloaded", "capacity",
                        )
                    ):
                        result["error"] = raw_err_line.strip()[:800]
                        break
            has_perm_denial = bool(denied_perms or denied_displays or denied_tools) or _is_permission_denial_text(
                result.get("error") or ""
            )
            if has_perm_denial:
                raw_perm_msg = str(result.get("error") or "").strip()
                if raw_perm_msg:
                    denied_perms.extend(_extract_required_permission_names(raw_perm_msg))
                perm_payload = _build_permission_denial_payload(
                    permissions=denied_perms,
                    display_names=denied_displays,
                    blocked_tools=denied_tools,
                    raw_message=raw_perm_msg,
                )
                result["permission_denied"] = perm_payload
                if not result.get("error"):
                    perm_label = ", ".join(perm_payload["permissions"]) or "tool"
                    result["error"] = (
                        f'Permission denied in headless mode: required "{perm_label}" permission (auto-denied).'
                    )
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
    is_error = state == "ERROR"
    is_active = state not in ("DONE", "ERROR")
    step_idx = su.get("step_index")
    raw_tool_err = tool_info.get("error")
    tool_err_msg = (
        str(raw_tool_err.get("message") or raw_tool_err.get("error") or "").strip()
        if isinstance(raw_tool_err, dict)
        else str(raw_tool_err or "").strip()
    )
    is_perm_err = is_error and _is_permission_denial_text(tool_err_msg)

    if tname in ("read_file", "view_file", "list_dir"):
        raw_path = str(
            params.get("Path")
            or params.get("path")
            or params.get("AbsolutePath")
            or params.get("DirectoryPath")
            or ""
        ).strip().strip('"')
        short_name = Path(raw_path).name if raw_path else ""
        if is_error:
            verb = "Bị chặn quyền đọc" if is_perm_err else "Không đọc được"
        else:
            verb = "Đang đọc" if is_active else "Đã đọc"
        label = f"{verb}: {short_name[:60]}" if short_name else f"{verb} tệp..."
        return {
            "stage": label,
            "step": is_active,
            "tool_event": {
                "id": f"step-{step_idx}" if step_idx is not None else tname,
                "name": tname,
                "state": "error" if is_error else ("running" if is_active else "done"),
                "label": label,
                "detail": raw_path[-120:] if raw_path else "",
            },
        }

    if tname == "run_command":
        cmd_str = str(params.get("CommandLine") or params.get("command") or "").strip().strip('"')
        short_cmd = cmd_str.replace("\n", " ").strip()[:65]
        if is_perm_err:
            verb = "Bị chặn quyền chạy lệnh"
            ev_state = "error"
        elif is_error:
            verb = "Lỗi chạy lệnh"
            ev_state = "error"
        elif is_active:
            verb = "Đang chạy lệnh"
            ev_state = "running"
        else:
            verb = "Vừa chạy xong"
            ev_state = "done"
        label = f"{verb}: {short_cmd}" if short_cmd else verb
        te_run: dict[str, Any] = {
            "id": f"step-{step_idx}" if step_idx is not None else tname,
            "name": tname,
            "state": ev_state,
            "label": label,
            "detail": short_cmd,
        }
        if ev_state == "done" and cmd_str:
            rid = _resolve_command_resource_id(cmd_str)
            if rid:
                te_run["resource_id"] = rid
        return {
            "stage": label,
            "step": is_active,
            "tool_event": te_run,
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

    if tname.endswith("sf_resource_run") and state=="DONE" and not raw_tool_err:
        op = params.get("operation")
        if op in ("events","har","pixels","latency","contract","duplicates","browser"):
            return {"stage":"Resource · "+op,"step":False,"tool_event":{
                "id":f"step-{step_idx}", "name":"sf_resource_run", "state":"done",
                "resource_id":"softwarefactory/action-"+op,"detail":op,"label":"Resource · "+op}}
    if is_perm_err:
        verb = "Bị chặn quyền tool"
        ev_state = "error"
    elif is_error:
        verb = "Lỗi tool"
        ev_state = "error"
    elif is_active:
        verb = "Đang dùng tool"
        ev_state = "running"
    else:
        verb = "Đã xong tool"
        ev_state = "done"
    label = f"{verb}: {tname}" if tname else f"{verb}..."
    return {
        "stage": label,
        "step": is_active,
        "tool_event": {
            "id": f"step-{step_idx}" if step_idx is not None else (tname or "tool"),
            "name": tname or "tool",
            "state": ev_state,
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
        if itype == "mcp_tool_call":
            running = ev_type == "item.started"
            name = str(item.get("tool") or "MCP")[:80]
            failed = bool(item.get("error")) or item.get("status") == "failed"
            state = "running" if running else ("error" if failed else "done")
            label = f"MCP · {name}"
            extra = {}
            if name=="sf_resource_run" and state=="done":
                args = item.get("arguments")
                result = item.get("result")
                if isinstance(args,dict) and isinstance(result,dict) and not result.get("isError"):
                    op = args.get("operation")
                    if op in ("events","har","pixels","latency","contract","duplicates","browser"):
                        extra["resource_id"] = "softwarefactory/action-"+op
            return {
                "stage": label, "step": running,
                "tool_event": {
                    "id": str(item.get("id") or name), "name": name, "state": state,
                    "label": label, "detail": str(item.get("server") or "")[:80], **extra,
                },
            }
        if itype == "command_execution":
            cmd_str = str(item.get("command") or "").strip()
            m = re.match(r'^/bin/(?:z?sh|bash)\s+-lc\s+([\'"])(.*)\1$', cmd_str, re.S)
            unwrapped = (m.group(2) if m else cmd_str).strip()
            short_cmd = unwrapped.replace("\n", " ").strip()[:80]
            exit_code = item.get("exit_code")
            item_status = str(item.get("status") or "").strip().lower()
            if ev_type == "item.started":
                ev_state = "running"
                verb = "Đang chạy lệnh"
            elif item_status in ("failed", "error") or (exit_code is not None and exit_code != 0):
                ev_state = "error"
                verb = "Lỗi chạy lệnh"
            else:
                ev_state = "done"
                verb = "Vừa chạy xong"
            label = f"{verb}: {short_cmd}" if short_cmd else verb
            te_cmd: dict[str, Any] = {
                "id": str(item.get("id") or short_cmd[:32] or "cmd"),
                "name": "command_execution",
                "state": ev_state,
                "label": label,
                "detail": short_cmd,
            }
            if ev_state == "done" and unwrapped:
                rid = _resolve_command_resource_id(unwrapped)
                if rid:
                    te_cmd["resource_id"] = rid
            return {
                "stage": label,
                "step": ev_type == "item.started",
                "tool_event": te_cmd,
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
