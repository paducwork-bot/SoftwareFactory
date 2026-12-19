"""Direct HTTP/REST AI Provider Engine for SoftwareFactory AI CLI Connections.

Supports zero-dependency stdlib (`urllib.request`) connections to:
  - OpenAI-compatible APIs (OpenAI, OpenRouter, DeepSeek, Groq, xAI, Mistral,
    Moonshot/Kimi, Zhipu/GLM, Qwen, Together, Perplexity, LM Studio, Ollama /v1,
    LiteLLM, NewAPI/OneAPI, custom gateways)
  - Anthropic Messages API (Claude API & Anthropic-compatible proxies)
  - Google Gemini REST API (generativelanguage.googleapis.com & compatible gateways)

Features:
  - Real-time SSE streaming with `on_progress` text_delta / thought_delta callbacks
  - Cooperative `cancel_event` cancellation
  - Non-streaming JSON fallback when upstream does not stream
  - Live `/models` catalog discovery
  - Strict URL scheme validation and secret redaction (never exposes API keys in logs)
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .execution_mode import normalize_execution_mode
from .http_agent_tools import (
    build_tool_system_instruction,
    build_tools_for_protocol,
    execute_workspace_tool,
    format_tool_progress_labels,
)

try:
    import ssrf_policy  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    from .. import ssrf_policy  # type: ignore[no-redef]

SUPPORTED_PROTOCOLS: tuple[str, ...] = ("openai", "anthropic", "gemini")
DEFAULT_ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_MAX_TOKENS = 4096
DEFAULT_TOOL_MAX_TOKENS = 8192
DEFAULT_MAX_TOOL_ROUNDS = 24

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "host.docker.internal"}


def normalize_protocol(raw: str | None) -> str:
    val = str(raw or "openai").strip().lower()
    if val in ("openai", "openai_compat", "openai-compatible", "chat_completions"):
        return "openai"
    if val in ("anthropic", "claude", "messages"):
        return "anthropic"
    if val in ("gemini", "google", "google_gemini"):
        return "gemini"
    return "openai"


_BLOCKED_METADATA_HOSTS = {"169.254.169.254", "metadata.google.internal"}
_MAX_MODELS_RESPONSE_BYTES = 2 * 1024 * 1024


def validate_base_url(raw_url: str | None) -> str:
    """Validate and normalize an HTTP(S) base URL (strips trailing slash, enforces SSRF policy)."""
    url = str(raw_url or "").strip().rstrip("/")
    if not url:
        raise ValueError("Base URL không được để trống")
    ssrf_policy.validate_outbound_url(
        url,
        allow_loopback=is_local_base_url(url),
        resolve_dns=False,
        block_reserved_ports=True,
    )
    return url


def is_local_base_url(raw_url: str | None) -> bool:
    try:
        parsed = urllib.parse.urlparse(str(raw_url or "").strip())
        host = (parsed.hostname or "").lower()
        return host in _LOCAL_HOSTS or host.endswith(".local")
    except Exception:
        return False


def _redact_text(text: str, api_key: str = "") -> str:
    out = str(text or "")
    if api_key and len(api_key) >= 6:
        out = out.replace(api_key, "[REDACTED]")
    out = re.sub(
        r"(sk-[A-Za-z0-9_\-]{12,}|AIza[0-9A-Za-z_\-]{20,}|Bearer\s+[A-Za-z0-9._\-]{16,})",
        "[REDACTED]",
        out,
        flags=re.IGNORECASE,
    )
    return out


_SSL_CTX_LOCK = threading.Lock()
_DEFAULT_SSL_CONTEXT: ssl.SSLContext | None = None
_LOCAL_HTTP_OPENER: urllib.request.OpenerDirector | None = None
_LOCAL_HTTPS_OPENER: urllib.request.OpenerDirector | None = None


def _ssl_context_for_url(url: str) -> ssl.SSLContext | None:
    global _DEFAULT_SSL_CONTEXT
    if url.lower().startswith("https://"):
        ctx = _DEFAULT_SSL_CONTEXT
        if ctx is None:
            with _SSL_CTX_LOCK:
                if _DEFAULT_SSL_CONTEXT is None:
                    _DEFAULT_SSL_CONTEXT = ssl.create_default_context()
                ctx = _DEFAULT_SSL_CONTEXT
        return ctx
    return None


def _urlopen_for_url(req: urllib.request.Request, url: str, timeout: float):
    """Open URL with SSRF DNS/IP/port validation, redirect blocking, and cached SSL context."""
    ctx = _ssl_context_for_url(url)
    allow_local = is_local_base_url(url)
    return ssrf_policy.open_safe_url(
        req,
        timeout=timeout,
        allow_loopback=allow_local,
        max_redirects=0,
        block_reserved_ports=True,
        ssl_context=ctx,
        bypass_proxy_for_loopback=allow_local,
    )


def _parse_extra_headers(raw_headers: dict[str, str] | str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(raw_headers, dict):
        for k, v in raw_headers.items():
            kk = str(k).strip()
            vv = str(v or "").strip()
            if kk and vv:
                out[kk] = vv
    elif isinstance(raw_headers, str):
        for line in raw_headers.splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            sep = ":" if ":" in s else ("=" if "=" in s else "")
            if not sep:
                continue
            k, v = s.split(sep, 1)
            kk, vv = k.strip(), v.strip()
            if kk and vv:
                out[kk] = vv
    return out


def _extract_http_error_message(exc: urllib.error.HTTPError, api_key: str = "") -> tuple[int, str, str]:
    status = int(getattr(exc, "code", 0) or 0)
    raw_body = ""
    try:
        try:
            raw_bytes = exc.read(64 * 1024)
        except TypeError:
            raw_bytes = exc.read()[: 64 * 1024]
        raw_body = raw_bytes.decode("utf-8", errors="replace")[:8000]
    except Exception:
        raw_body = str(exc)
    finally:
        try:
            exc.close()
        except Exception:
            pass
    raw_body = _redact_text(raw_body, api_key)
    msg = f"HTTP {status}"
    try:
        obj = json.loads(raw_body)
        if isinstance(obj, dict):
            err = obj.get("error")
            if isinstance(err, dict):
                detail = err.get("message") or err.get("status") or err.get("type")
                if detail:
                    msg = f"HTTP {status}: {detail}"
            elif isinstance(err, str) and err.strip():
                msg = f"HTTP {status}: {err.strip()}"
            elif isinstance(obj.get("message"), str) and obj["message"].strip():
                msg = f"HTTP {status}: {obj['message'].strip()}"
    except Exception:
        first = raw_body.strip().splitlines()[0] if raw_body.strip() else ""
        if first:
            msg = f"HTTP {status}: {first[:200]}"
    return status, msg[:280], raw_body


def _build_models_endpoint(protocol: str, base_url: str, api_key: str, extra_headers: dict[str, str]) -> tuple[str, dict[str, str]]:
    headers: dict[str, str] = {
        "Accept": "application/json",
        "User-Agent": "SoftwareFactory-Dashboard/1.0",
    }
    headers.update(extra_headers)
    if protocol == "anthropic":
        url = f"{base_url}/models"
        if api_key:
            headers.setdefault("x-api-key", api_key)
        headers.setdefault("anthropic-version", DEFAULT_ANTHROPIC_VERSION)
        return url, headers
    if protocol == "gemini":
        url = f"{base_url}/models?pageSize=100"
        if api_key:
            headers.setdefault("x-goog-api-key", api_key)
        return url, headers
    # OpenAI-compatible
    url = f"{base_url}/models"
    if api_key:
        headers.setdefault("Authorization", f"Bearer {api_key}")
    return url, headers


def discover_models(
    *,
    protocol: str,
    base_url: str,
    api_key: str = "",
    extra_headers: dict[str, str] | str | None = None,
    timeout_seconds: float = 12.0,
) -> tuple[list[dict[str, Any]], str]:
    """Query the provider's `/models` endpoint. Returns `(items, error_message)`."""
    proto = normalize_protocol(protocol)
    try:
        clean_base = validate_base_url(base_url)
    except ValueError as exc:
        return [], str(exc)

    headers_extra = _parse_extra_headers(extra_headers)
    url, headers = _build_models_endpoint(proto, clean_base, api_key, headers_extra)
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with _urlopen_for_url(req, url, timeout=max(2.0, float(timeout_seconds))) as resp:
            try:
                raw_bytes = resp.read(_MAX_MODELS_RESPONSE_BYTES)
            except TypeError:
                raw_bytes = resp.read()[:_MAX_MODELS_RESPONSE_BYTES]
            raw = raw_bytes.decode("utf-8", errors="replace")
        data = json.loads(raw)
    except urllib.error.HTTPError as exc:
        _, err_msg, _ = _extract_http_error_message(exc, api_key)
        return [], err_msg
    except Exception as exc:
        return [], _redact_text(str(exc), api_key)[:220]

    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    if proto == "gemini":
        raw_list = data.get("models") if isinstance(data, dict) else []
        for entry in (raw_list or []):
            if not isinstance(entry, dict):
                continue
            methods = entry.get("supportedGenerationMethods") or []
            if methods and "generateContent" not in methods:
                continue
            raw_name = str(entry.get("name") or "").strip()
            mid = raw_name[7:] if raw_name.startswith("models/") else raw_name
            if not mid or mid in seen:
                continue
            seen.add(mid)
            label = str(entry.get("displayName") or mid).strip()
            items.append({"id": mid, "label": label, "source": "api_live", "is_default": False})
    else:
        raw_list = (
            data.get("data")
            if isinstance(data, dict) and isinstance(data.get("data"), list)
            else (data.get("models") if isinstance(data, dict) and isinstance(data.get("models"), list) else (data if isinstance(data, list) else []))
        )
        for entry in raw_list:
            if isinstance(entry, str):
                mid = entry.strip()
                label = mid
            elif isinstance(entry, dict):
                mid = str(entry.get("id") or entry.get("slug") or entry.get("name") or "").strip()
                label = str(entry.get("display_name") or entry.get("name") or mid).strip()
            else:
                continue
            if not mid or mid in seen:
                continue
            seen.add(mid)
            items.append({"id": mid, "label": label, "source": "api_live", "is_default": False})

    # Keep list compact and deterministic
    items.sort(key=lambda x: x["id"])
    return items[:120], ""


def _build_chat_request(
    *,
    protocol: str,
    base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    system_prompt: str = "",
    temperature: float | None = None,
    max_tokens: int | None = None,
    extra_headers: dict[str, str] | None = None,
    stream: bool = True,
    messages_override: list[dict[str, Any]] | None = None,
    tools: list[dict[str, Any]] | None = None,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json" if stream else "application/json",
        "User-Agent": "SoftwareFactory-Dashboard/1.0",
    }
    if extra_headers:
        headers.update(extra_headers)

    if protocol == "anthropic":
        url = f"{base_url}/messages"
        if api_key:
            headers.setdefault("x-api-key", api_key)
        headers.setdefault("anthropic-version", DEFAULT_ANTHROPIC_VERSION)
        default_ant_max = DEFAULT_TOOL_MAX_TOKENS if tools else DEFAULT_MAX_TOKENS
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": int(max_tokens or default_ant_max),
            "messages": list(messages_override) if messages_override is not None else [{"role": "user", "content": prompt}],
            "stream": bool(stream),
        }
        if system_prompt:
            payload["system"] = system_prompt
        if temperature is not None:
            payload["temperature"] = float(temperature)
        if tools:
            payload["tools"] = tools
        return url, headers, payload

    if protocol == "gemini":
        clean_model = model[7:] if model.startswith("models/") else model
        enc_model = urllib.parse.quote(clean_model, safe=".-_:")
        action = "streamGenerateContent?alt=sse" if stream else "generateContent"
        url = f"{base_url}/models/{enc_model}:{action}"
        if api_key:
            headers.setdefault("x-goog-api-key", api_key)
        payload = {
            "contents": (
                list(messages_override)
                if messages_override is not None
                else [{"role": "user", "parts": [{"text": prompt}]}]
            ),
        }
        if system_prompt:
            payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}
        gen_cfg: dict[str, Any] = {}
        if temperature is not None:
            gen_cfg["temperature"] = float(temperature)
        if max_tokens is not None and int(max_tokens) > 0:
            gen_cfg["maxOutputTokens"] = int(max_tokens)
        if gen_cfg:
            payload["generationConfig"] = gen_cfg
        if tools:
            payload["tools"] = tools
        return url, headers, payload

    # OpenAI-compatible
    url = f"{base_url}/chat/completions"
    if api_key:
        headers.setdefault("Authorization", f"Bearer {api_key}")
    if messages_override is not None:
        messages = list(messages_override)
    else:
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": bool(stream),
    }
    if stream:
        payload["stream_options"] = {"include_usage": True}
    if temperature is not None:
        payload["temperature"] = float(temperature)
    if max_tokens is not None and int(max_tokens) > 0:
        payload["max_tokens"] = int(max_tokens)
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    return url, headers, payload


def _parse_non_stream_json(protocol: str, obj: Any) -> tuple[str, str, dict[str, Any], str]:
    """Return `(reply_text, model_used, usage, error)` from a single JSON response."""
    if not isinstance(obj, dict):
        return str(obj or ""), "", {}, ""

    if isinstance(obj.get("error"), dict):
        err_msg = str(obj["error"].get("message") or obj["error"])
        return "", "", {}, err_msg
    if isinstance(obj.get("error"), str) and obj["error"].strip():
        return "", "", {}, obj["error"].strip()

    usage: dict[str, Any] = {}
    model_used = str(obj.get("model") or obj.get("modelVersion") or "").strip()

    if protocol == "anthropic":
        parts: list[str] = []
        for blk in (obj.get("content") or []):
            if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                parts.append(blk["text"])
        u = obj.get("usage")
        if isinstance(u, dict):
            if u.get("input_tokens") is not None:
                usage["input_tokens"] = int(u["input_tokens"])
            if u.get("output_tokens") is not None:
                usage["output_tokens"] = int(u["output_tokens"])
            has_cache = False
            if u.get("cache_read_input_tokens") is not None:
                usage["cached_input_tokens"] = int(u["cache_read_input_tokens"])
                usage["cache_read_tokens"] = int(u["cache_read_input_tokens"])
                has_cache = True
            if u.get("cache_creation_input_tokens") is not None:
                usage["cache_creation_input_tokens"] = int(u["cache_creation_input_tokens"])
                has_cache = True
            if has_cache:
                usage["usage_semantics"] = "anthropic"
                usage["total_tokens"] = (
                    int(usage.get("input_tokens") or 0)
                    + int(usage.get("output_tokens") or 0)
                    + int(usage.get("cached_input_tokens") or 0)
                    + int(usage.get("cache_creation_input_tokens") or 0)
                )
        return "".join(parts), model_used, usage, ""

    if protocol == "gemini":
        parts = []
        for cand in (obj.get("candidates") or []):
            if not isinstance(cand, dict):
                continue
            content = cand.get("content") or {}
            for p in (content.get("parts") or []):
                if isinstance(p, dict) and isinstance(p.get("text"), str) and not p.get("thought"):
                    parts.append(p["text"])
            if parts:
                break
        u = obj.get("usageMetadata")
        if isinstance(u, dict):
            if u.get("promptTokenCount") is not None:
                usage["input_tokens"] = int(u["promptTokenCount"])
            if u.get("candidatesTokenCount") is not None:
                usage["output_tokens"] = int(u["candidatesTokenCount"])
            if u.get("cachedContentTokenCount") is not None:
                usage["cached_input_tokens"] = int(u["cachedContentTokenCount"])
                usage["cache_read_tokens"] = int(u["cachedContentTokenCount"])
                usage["usage_semantics"] = "inclusive"
            if u.get("thoughtsTokenCount") is not None:
                usage["thinking_tokens"] = int(u["thoughtsTokenCount"])
            if u.get("totalTokenCount") is not None:
                usage["total_tokens"] = int(u["totalTokenCount"])
        return "".join(parts), model_used, usage, ""

    # OpenAI-compatible
    choices = obj.get("choices") or []
    reply = ""
    if choices and isinstance(choices[0], dict):
        msg = choices[0].get("message") or {}
        if isinstance(msg, dict):
            content = msg.get("content")
            if isinstance(content, str):
                reply = content
            elif isinstance(content, list):
                reply = "".join(
                    str(c.get("text") or "") for c in content if isinstance(c, dict)
                )
        elif isinstance(choices[0].get("text"), str):
            reply = choices[0]["text"]
    u = obj.get("usage")
    if isinstance(u, dict):
        inp = u.get("prompt_tokens") if u.get("prompt_tokens") is not None else u.get("input_tokens")
        out = u.get("completion_tokens") if u.get("completion_tokens") is not None else u.get("output_tokens")
        if inp is not None:
            usage["input_tokens"] = int(inp)
        if out is not None:
            usage["output_tokens"] = int(out)
        if u.get("total_tokens") is not None:
            usage["total_tokens"] = int(u["total_tokens"])
        elif inp is not None or out is not None:
            usage["total_tokens"] = int(inp or 0) + int(out or 0)
        ptd = u.get("prompt_tokens_details")
        cached = None
        if isinstance(ptd, dict) and ptd.get("cached_tokens") is not None:
            cached = int(ptd["cached_tokens"])
        elif u.get("cached_input_tokens") is not None:
            cached = int(u["cached_input_tokens"])
        elif u.get("prompt_cache_hit_tokens") is not None:
            cached = int(u["prompt_cache_hit_tokens"])
        if cached is not None:
            usage["cached_input_tokens"] = cached
            usage["cache_read_tokens"] = cached
            usage["usage_semantics"] = "inclusive"
        ctd = u.get("completion_tokens_details")
        if isinstance(ctd, dict) and ctd.get("reasoning_tokens") is not None:
            usage["thinking_tokens"] = int(ctd["reasoning_tokens"])
    return reply, model_used, usage, ""


def _emit_progress(
    on_progress: Callable[[dict[str, Any]], None] | None,
    payload: dict[str, Any],
) -> None:
    if on_progress is None:
        return
    try:
        on_progress(payload)
    except Exception:
        pass


def _merge_usage(acc: dict[str, Any], delta: dict[str, Any]) -> None:
    """Accumulate normalized token usage metrics across multi-round tool calls."""
    if not isinstance(delta, dict) or not delta:
        return
    for key in (
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cached_input_tokens",
        "cache_read_tokens",
        "cache_creation_input_tokens",
        "thinking_tokens",
    ):
        val = delta.get(key)
        if val is not None:
            try:
                acc[key] = int(acc.get(key) or 0) + int(val)
            except (TypeError, ValueError):
                pass
    if delta.get("usage_semantics"):
        acc["usage_semantics"] = str(delta["usage_semantics"])


def _is_tools_unsupported_error(http_status: int, error_msg: str) -> bool:
    if http_status not in (400, 404, 422, 501):
        return False
    low = (error_msg or "").lower()
    has_tool_word = any(k in low for k in ("tool", "function", "tool_choice", "functiondeclarations", "function_call"))
    has_unsup_word = any(k in low for k in ("not support", "unsupported", "unknown field", "invalid", "unrecognized", "does not support", "cannot use"))
    return has_tool_word and has_unsup_word


def _extract_non_stream_tools(
    protocol: str,
    obj: Any,
    *,
    round_idx: int,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Extract normalized `tool_calls` and protocol-native `assistant_turn` from a non-stream JSON response."""
    if not isinstance(obj, dict):
        return [], None

    tool_calls: list[dict[str, Any]] = []
    if protocol == "anthropic":
        raw_blocks = obj.get("content") or []
        assistant_blocks: list[dict[str, Any]] = []
        for idx, blk in enumerate(raw_blocks):
            if not isinstance(blk, dict):
                continue
            btype = str(blk.get("type") or "")
            if btype == "text" and isinstance(blk.get("text"), str):
                assistant_blocks.append({"type": "text", "text": blk["text"]})
            elif btype == "tool_use":
                tid = str(blk.get("id") or f"toolu_{round_idx}_{idx}")
                tname = str(blk.get("name") or "").strip()
                tinput = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                assistant_blocks.append({"type": "tool_use", "id": tid, "name": tname, "input": tinput})
                if tname:
                    tool_calls.append({"id": tid, "name": tname, "arguments": tinput})
        turn = {"role": "assistant", "content": assistant_blocks} if assistant_blocks else None
        return tool_calls, turn

    if protocol == "gemini":
        model_parts: list[dict[str, Any]] = []
        for cand in (obj.get("candidates") or []):
            if not isinstance(cand, dict):
                continue
            parts = ((cand.get("content") or {}).get("parts")) or []
            for p in parts:
                if not isinstance(p, dict):
                    continue
                if isinstance(p.get("functionCall"), dict):
                    fc = p["functionCall"]
                    tname = str(fc.get("name") or "").strip()
                    targs = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                    model_parts.append(dict(p))
                    if tname:
                        tool_calls.append({"id": f"gem_{round_idx}_{len(tool_calls)}", "name": tname, "arguments": targs})
                elif isinstance(p.get("text"), str):
                    if p.get("thought"):
                        if p.get("thoughtSignature"):
                            model_parts.append(dict(p))
                    else:
                        model_parts.append(dict(p))
            if model_parts:
                break
        turn = {"role": "model", "parts": model_parts} if model_parts else None
        return tool_calls, turn

    # OpenAI-compatible
    choices = obj.get("choices") or []
    if choices and isinstance(choices[0], dict):
        msg = choices[0].get("message") or {}
        if isinstance(msg, dict):
            raw_tcs = msg.get("tool_calls") or []
            oai_tcs: list[dict[str, Any]] = []
            for idx, tc in enumerate(raw_tcs):
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                tname = str(fn.get("name") or tc.get("name") or "").strip()
                targs = fn.get("arguments")
                if targs is None:
                    targs = "{}"
                elif not isinstance(targs, str):
                    targs = json.dumps(targs, ensure_ascii=False)
                tid = str(tc.get("id") or f"call_{round_idx}_{idx}")
                if tname:
                    oai_tcs.append({
                        "id": tid,
                        "type": "function",
                        "function": {"name": tname, "arguments": targs},
                    })
                    tool_calls.append({"id": tid, "name": tname, "arguments": targs})
            content = msg.get("content")
            turn_oai: dict[str, Any] = {"role": "assistant", "content": content if content is not None else None}
            if oai_tcs:
                turn_oai["tool_calls"] = oai_tcs
            return tool_calls, turn_oai
    return [], None


def _execute_single_http_round(
    *,
    proto: str,
    clean_base: str,
    api_key: str,
    chosen_model: str,
    prompt: str,
    system_prompt: str,
    temperature: float | None,
    max_tokens: int | None,
    headers_extra: dict[str, str],
    stream: bool,
    messages_override: list[dict[str, Any]] | None,
    tools: list[dict[str, Any]] | None,
    socket_timeout: float,
    round_idx: int,
    cancel_event: threading.Event | None,
    on_progress: Callable[[dict[str, Any]], None] | None,
    raw_cap: int = 20_000,
) -> dict[str, Any]:
    """Execute one HTTP request round (streaming or non-streaming) and collect text + tool calls."""
    url, headers, payload = _build_chat_request(
        protocol=proto,
        base_url=clean_base,
        api_key=api_key,
        model=chosen_model,
        prompt=prompt,
        system_prompt=system_prompt,
        temperature=temperature,
        max_tokens=max_tokens,
        extra_headers=headers_extra,
        stream=stream,
        messages_override=messages_override,
        tools=tools,
    )
    cmd_preview = _redact_text(f"POST {url} (model={chosen_model})", api_key)
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")

    reply_chunks: list[str] = []
    raw_chunks: list[str] = []
    raw_len = 0
    usage: dict[str, Any] = {}
    model_used = chosen_model
    cancelled = False
    timed_out = False
    error_msg = ""
    http_status = 0
    tool_calls: list[dict[str, Any]] = []
    assistant_turn: dict[str, Any] | None = None

    # Streaming accumulators for tool calls
    oai_tc_by_index: dict[int, dict[str, Any]] = {}
    ant_blocks_by_index: dict[int, dict[str, Any]] = {}
    gem_model_parts: list[dict[str, Any]] = []

    try:
        with _urlopen_for_url(
            req,
            url,
            timeout=max(5.0, float(socket_timeout)),
        ) as resp:
            http_status = int(getattr(resp, "status", 200) or 200)
            ctype = str(resp.headers.get("Content-Type") or "").lower()

            if (not stream) or ("text/event-stream" not in ctype and "application/json" in ctype):
                body_text = resp.read().decode("utf-8", errors="replace")
                raw_chunks.append(_redact_text(body_text[:raw_cap], api_key))
                try:
                    parsed_obj = json.loads(body_text)
                    rep, m_used, u, perr = _parse_non_stream_json(proto, parsed_obj)
                    tcs, aturn = _extract_non_stream_tools(proto, parsed_obj, round_idx=round_idx)
                    if rep:
                        reply_chunks.append(rep)
                        if not tcs:
                            _emit_progress(on_progress, {"stage": "Đang nhận phản hồi...", "text_delta": rep})
                    if tcs:
                        tool_calls.extend(tcs)
                    if aturn is not None:
                        assistant_turn = aturn
                    if m_used:
                        model_used = m_used
                    if u:
                        usage.update(u)
                    if perr:
                        error_msg = perr
                except json.JSONDecodeError:
                    reply_chunks.append(body_text.strip())
            else:
                for raw_line in resp:
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled = True
                        break
                    line = raw_line.decode("utf-8", errors="replace")
                    if raw_len < raw_cap:
                        safe_line = _redact_text(line, api_key)
                        raw_chunks.append(safe_line)
                        raw_len += len(safe_line)

                    stripped = line.strip()
                    if not stripped or stripped.startswith(":") or stripped.startswith("event:"):
                        continue
                    data_str = stripped[5:].strip() if stripped.startswith("data:") else stripped
                    if not data_str or data_str == "[DONE]":
                        continue
                    try:
                        ev = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(ev, dict):
                        continue

                    if proto == "openai":
                        if isinstance(ev.get("error"), dict):
                            err_o = ev["error"]
                            error_msg = str(err_o.get("message") or err_o)[:260]
                            continue
                        if isinstance(ev.get("error"), str) and ev["error"].strip():
                            error_msg = ev["error"].strip()[:260]
                            continue
                        if ev.get("model"):
                            model_used = str(ev["model"])
                        u = ev.get("usage")
                        if isinstance(u, dict):
                            inp = u.get("prompt_tokens") if u.get("prompt_tokens") is not None else u.get("input_tokens")
                            out = u.get("completion_tokens") if u.get("completion_tokens") is not None else u.get("output_tokens")
                            if inp is not None:
                                usage["input_tokens"] = int(inp)
                            if out is not None:
                                usage["output_tokens"] = int(out)
                            if u.get("total_tokens") is not None:
                                usage["total_tokens"] = int(u["total_tokens"])
                            elif inp is not None or out is not None:
                                usage["total_tokens"] = int(inp or 0) + int(out or 0)
                            ptd = u.get("prompt_tokens_details")
                            cached = None
                            if isinstance(ptd, dict) and ptd.get("cached_tokens") is not None:
                                cached = int(ptd["cached_tokens"])
                            elif u.get("cached_input_tokens") is not None:
                                cached = int(u["cached_input_tokens"])
                            elif u.get("prompt_cache_hit_tokens") is not None:
                                cached = int(u["prompt_cache_hit_tokens"])
                            if cached is not None:
                                usage["cached_input_tokens"] = cached
                                usage["cache_read_tokens"] = cached
                                usage["usage_semantics"] = "inclusive"
                            ctd = u.get("completion_tokens_details")
                            if isinstance(ctd, dict) and ctd.get("reasoning_tokens") is not None:
                                usage["thinking_tokens"] = int(ctd["reasoning_tokens"])
                        for ch in (ev.get("choices") or []):
                            if not isinstance(ch, dict):
                                continue
                            delta = ch.get("delta") or {}
                            if not isinstance(delta, dict):
                                continue
                            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                            if isinstance(reasoning, str) and reasoning:
                                _emit_progress(on_progress, {"stage": "Đang suy luận...", "thought_delta": reasoning})
                            content = delta.get("content")
                            if isinstance(content, str) and content:
                                reply_chunks.append(content)
                                _emit_progress(on_progress, {"stage": "Đang tạo phản hồi...", "text_delta": content})
                            tc_deltas = delta.get("tool_calls")
                            if isinstance(tc_deltas, list):
                                for tc_d in tc_deltas:
                                    if not isinstance(tc_d, dict):
                                        continue
                                    if tc_d.get("index") is not None:
                                        tc_idx = int(tc_d["index"])
                                    elif tc_d.get("id"):
                                        tc_id_s = str(tc_d["id"])
                                        existing_idx = next(
                                            (k for k, v in oai_tc_by_index.items() if v.get("id") == tc_id_s),
                                            None,
                                        )
                                        tc_idx = existing_idx if existing_idx is not None else len(oai_tc_by_index)
                                    else:
                                        tc_idx = max(oai_tc_by_index) if oai_tc_by_index else 0
                                    slot = oai_tc_by_index.setdefault(
                                        tc_idx,
                                        {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                                    )
                                    if tc_d.get("id"):
                                        slot["id"] = str(tc_d["id"])
                                    fn_d = tc_d.get("function")
                                    if isinstance(fn_d, dict):
                                        if fn_d.get("name"):
                                            fname_part = str(fn_d["name"])
                                            if not slot["function"]["name"]:
                                                slot["function"]["name"] = fname_part
                                            elif fname_part != slot["function"]["name"]:
                                                slot["function"]["name"] += fname_part
                                        if fn_d.get("arguments") is not None:
                                            slot["function"]["arguments"] += str(fn_d["arguments"])

                    elif proto == "anthropic":
                        ev_type = str(ev.get("type") or "")
                        if ev_type == "message_start":
                            msg_obj = ev.get("message") or {}
                            if isinstance(msg_obj, dict):
                                if msg_obj.get("model"):
                                    model_used = str(msg_obj["model"])
                                u = msg_obj.get("usage") or {}
                                if isinstance(u, dict):
                                    if u.get("input_tokens") is not None:
                                        usage["input_tokens"] = int(u["input_tokens"])
                                    if u.get("cache_read_input_tokens") is not None:
                                        usage["cached_input_tokens"] = int(u["cache_read_input_tokens"])
                                        usage["cache_read_tokens"] = int(u["cache_read_input_tokens"])
                                        usage["usage_semantics"] = "anthropic"
                                    if u.get("cache_creation_input_tokens") is not None:
                                        usage["cache_creation_input_tokens"] = int(u["cache_creation_input_tokens"])
                                        usage["usage_semantics"] = "anthropic"
                        elif ev_type == "content_block_start":
                            b_idx = int(ev.get("index", len(ant_blocks_by_index)))
                            cb = ev.get("content_block") or {}
                            if isinstance(cb, dict):
                                cb_type = str(cb.get("type") or "")
                                if cb_type == "tool_use":
                                    ant_blocks_by_index[b_idx] = {
                                        "type": "tool_use",
                                        "id": str(cb.get("id") or f"toolu_{round_idx}_{b_idx}"),
                                        "name": str(cb.get("name") or "").strip(),
                                        "input": cb.get("input") if isinstance(cb.get("input"), dict) else {},
                                        "_raw_json": "",
                                    }
                                elif cb_type == "text":
                                    init_txt = str(cb.get("text") or "")
                                    ant_blocks_by_index[b_idx] = {"type": "text", "text": init_txt}
                                    if init_txt:
                                        reply_chunks.append(init_txt)
                                        _emit_progress(on_progress, {"stage": "Đang tạo phản hồi...", "text_delta": init_txt})
                        elif ev_type == "content_block_delta":
                            b_idx = int(ev.get("index", 0))
                            delta = ev.get("delta") or {}
                            if isinstance(delta, dict):
                                dtype = str(delta.get("type") or "")
                                if dtype == "text_delta" and isinstance(delta.get("text"), str):
                                    txt = delta["text"]
                                    reply_chunks.append(txt)
                                    slot = ant_blocks_by_index.setdefault(b_idx, {"type": "text", "text": ""})
                                    if slot.get("type") == "text":
                                        slot["text"] = str(slot.get("text") or "") + txt
                                    _emit_progress(on_progress, {"stage": "Đang tạo phản hồi...", "text_delta": txt})
                                elif dtype == "thinking_delta" and isinstance(delta.get("thinking"), str):
                                    _emit_progress(on_progress, {"stage": "Đang suy luận...", "thought_delta": delta["thinking"]})
                                elif dtype == "input_json_delta" and isinstance(delta.get("partial_json"), str):
                                    slot = ant_blocks_by_index.get(b_idx)
                                    if isinstance(slot, dict) and slot.get("type") == "tool_use":
                                        slot["_raw_json"] = str(slot.get("_raw_json") or "") + delta["partial_json"]
                        elif ev_type == "message_delta":
                            u = ev.get("usage") or {}
                            if isinstance(u, dict):
                                if u.get("input_tokens") is not None:
                                    usage["input_tokens"] = int(u["input_tokens"])
                                if u.get("output_tokens") is not None:
                                    usage["output_tokens"] = int(u["output_tokens"])
                                if u.get("cache_read_input_tokens") is not None:
                                    usage["cached_input_tokens"] = int(u["cache_read_input_tokens"])
                                    usage["cache_read_tokens"] = int(u["cache_read_input_tokens"])
                                    usage["usage_semantics"] = "anthropic"
                                if u.get("cache_creation_input_tokens") is not None:
                                    usage["cache_creation_input_tokens"] = int(u["cache_creation_input_tokens"])
                                    usage["usage_semantics"] = "anthropic"
                                if usage.get("usage_semantics") == "anthropic":
                                    usage["total_tokens"] = (
                                        int(usage.get("input_tokens") or 0)
                                        + int(usage.get("output_tokens") or 0)
                                        + int(usage.get("cached_input_tokens") or 0)
                                        + int(usage.get("cache_creation_input_tokens") or 0)
                                    )
                        elif ev_type == "error":
                            err = ev.get("error") or {}
                            error_msg = str(err.get("message") if isinstance(err, dict) else err)[:260]

                    elif proto == "gemini":
                        if ev.get("modelVersion"):
                            model_used = str(ev["modelVersion"])
                        for cand in (ev.get("candidates") or []):
                            if not isinstance(cand, dict):
                                continue
                            parts = ((cand.get("content") or {}).get("parts")) or []
                            for p in parts:
                                if not isinstance(p, dict):
                                    continue
                                if isinstance(p.get("functionCall"), dict):
                                    fc = p["functionCall"]
                                    tname = str(fc.get("name") or "").strip()
                                    targs = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                                    gem_model_parts.append(dict(p))
                                    if tname:
                                        tool_calls.append({
                                            "id": f"gem_{round_idx}_{len(tool_calls)}",
                                            "name": tname,
                                            "arguments": targs,
                                        })
                                elif isinstance(p.get("text"), str):
                                    if p.get("thought"):
                                        _emit_progress(on_progress, {"stage": "Đang suy luận...", "thought_delta": p["text"]})
                                        if p.get("thoughtSignature"):
                                            gem_model_parts.append(dict(p))
                                    else:
                                        reply_chunks.append(p["text"])
                                        gem_model_parts.append(dict(p))
                                        _emit_progress(on_progress, {"stage": "Đang tạo phản hồi...", "text_delta": p["text"]})
                        u = ev.get("usageMetadata")
                        if isinstance(u, dict):
                            if u.get("promptTokenCount") is not None:
                                usage["input_tokens"] = int(u["promptTokenCount"])
                            if u.get("candidatesTokenCount") is not None:
                                usage["output_tokens"] = int(u["candidatesTokenCount"])
                            if u.get("cachedContentTokenCount") is not None:
                                usage["cached_input_tokens"] = int(u["cachedContentTokenCount"])
                                usage["cache_read_tokens"] = int(u["cachedContentTokenCount"])
                                usage["usage_semantics"] = "inclusive"
                            if u.get("thoughtsTokenCount") is not None:
                                usage["thinking_tokens"] = int(u["thoughtsTokenCount"])
                            if u.get("totalTokenCount") is not None:
                                usage["total_tokens"] = int(u["totalTokenCount"])

                # Finalize streamed tool calls + assistant turn
                if proto == "openai" and oai_tc_by_index:
                    oai_tcs: list[dict[str, Any]] = []
                    for pos, tc_idx in enumerate(sorted(oai_tc_by_index)):
                        slot = oai_tc_by_index[tc_idx]
                        tname = str(slot["function"]["name"] or "").strip()
                        if not tname:
                            continue
                        tid = str(slot.get("id") or f"call_{round_idx}_{pos}")
                        raw_args = str(slot["function"]["arguments"] or "") or "{}"
                        oai_tcs.append({
                            "id": tid,
                            "type": "function",
                            "function": {"name": tname, "arguments": raw_args},
                        })
                        tool_calls.append({"id": tid, "name": tname, "arguments": raw_args})
                    if oai_tcs:
                        txt_joined = "".join(reply_chunks)
                        assistant_turn = {
                            "role": "assistant",
                            "content": txt_joined if txt_joined else None,
                            "tool_calls": oai_tcs,
                        }
                elif proto == "anthropic" and ant_blocks_by_index:
                    clean_blocks: list[dict[str, Any]] = []
                    for b_idx in sorted(ant_blocks_by_index):
                        blk = ant_blocks_by_index[b_idx]
                        if blk.get("type") == "text" and blk.get("text"):
                            clean_blocks.append({"type": "text", "text": str(blk["text"])})
                        elif blk.get("type") == "tool_use" and blk.get("name"):
                            raw_j = str(blk.get("_raw_json") or "").strip()
                            parsed_in: Any = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                            tool_arg_val: Any = parsed_in
                            if raw_j:
                                try:
                                    loaded = json.loads(raw_j)
                                    if isinstance(loaded, dict):
                                        parsed_in = loaded
                                        tool_arg_val = loaded
                                    else:
                                        tool_arg_val = raw_j
                                except json.JSONDecodeError:
                                    tool_arg_val = raw_j
                            clean_blocks.append({
                                "type": "tool_use",
                                "id": str(blk["id"]),
                                "name": str(blk["name"]),
                                "input": parsed_in if isinstance(parsed_in, dict) else {},
                            })
                            tool_calls.append({
                                "id": str(blk["id"]),
                                "name": str(blk["name"]),
                                "arguments": tool_arg_val,
                            })
                    if clean_blocks:
                        assistant_turn = {"role": "assistant", "content": clean_blocks}
                elif proto == "gemini" and gem_model_parts:
                    assistant_turn = {"role": "model", "parts": gem_model_parts}

    except urllib.error.HTTPError as exc:
        http_status, error_msg, raw_err = _extract_http_error_message(exc, api_key)
        raw_chunks.append(raw_err)
    except TimeoutError:
        timed_out = True
        error_msg = f"Hết thời gian chờ phản hồi API ({int(socket_timeout)}s)"
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
            timed_out = True
            error_msg = f"Hết thời gian chờ kết nối API ({int(socket_timeout)}s)"
        else:
            error_msg = f"Không thể kết nối API: {_redact_text(str(reason), api_key)[:220]}"
    except Exception as exc:
        error_msg = f"Lỗi gọi API: {_redact_text(str(exc), api_key)[:220]}"

    return {
        "http_status": http_status,
        "reply_text": "".join(reply_chunks).strip(),
        "model_used": model_used,
        "usage": usage,
        "error_msg": error_msg,
        "cancelled": cancelled,
        "timed_out": timed_out,
        "raw_text": "".join(raw_chunks)[:raw_cap],
        "cmd_preview": cmd_preview,
        "tool_calls": tool_calls,
        "assistant_turn": assistant_turn,
    }


def execute_http_prompt(
    *,
    protocol: str,
    base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    system_prompt: str = "",
    temperature: float | None = None,
    max_tokens: int | None = None,
    extra_headers: dict[str, str] | str | None = None,
    timeout_seconds: float = 90.0,
    stream: bool = True,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cwd: str | Path | None = None,
    enable_tools: bool = False,
    readonly: bool = False,
    execution_mode: str = "auto",
    max_tool_rounds: int | None = None,
    tool_env: dict[str, str] | None = None,
    broker_url: str = "",
    broker_token: str = "",
    allow_docker_socket: bool = False,
    allow_chrome_mcp: bool = False,
) -> dict[str, Any]:
    """Execute a chat completion request (or full multi-turn agentic tool loop) against an HTTP AI provider.

    When `enable_tools=True` and `cwd` is a valid workspace directory, advertises local workspace
    tools (read-only in `review`/readonly mode; read + edit + write + run_command in `auto`/`turbo`)
    using the native tool-calling protocol of OpenAI, Anthropic, or Gemini, executes tool calls
    locally with strict workspace isolation & live `on_progress` events, and returns the final reply.
    """
    proto = normalize_protocol(protocol)
    started = time.monotonic()

    try:
        clean_base = validate_base_url(base_url)
    except ValueError as exc:
        return {
            "ok": False,
            "exit_code": 1,
            "timed_out": False,
            "cancelled": False,
            "duration_ms": 0,
            "model": model or "",
            "reply": "",
            "usage": {},
            "parsed_format": f"http-{proto}",
            "command_preview": f"POST {base_url}",
            "error": str(exc),
            "raw_stdout": "",
            "raw_stderr": str(exc),
        }

    chosen_model = str(model or "").strip()
    if not chosen_model:
        return {
            "ok": False,
            "exit_code": 1,
            "timed_out": False,
            "cancelled": False,
            "duration_ms": 0,
            "model": "",
            "reply": "",
            "usage": {},
            "parsed_format": f"http-{proto}",
            "command_preview": f"POST {clean_base}",
            "error": "Chưa chọn Model. Hãy điền Default Model trong tab Connection & Auth hoặc chọn Model ở Playground.",
            "raw_stdout": "",
            "raw_stderr": "Missing model",
        }

    if not api_key and not is_local_base_url(clean_base):
        return {
            "ok": False,
            "exit_code": 1,
            "timed_out": False,
            "cancelled": False,
            "duration_ms": 0,
            "model": chosen_model,
            "reply": "",
            "usage": {},
            "parsed_format": f"http-{proto}",
            "command_preview": f"POST {clean_base}",
            "error": "Chưa gắn API Key. Mở tab Connection & Auth để dán API Key cho kết nối này.",
            "raw_stdout": "",
            "raw_stderr": "Missing API key",
        }

    if cancel_event is not None and cancel_event.is_set():
        return {
            "ok": False,
            "exit_code": -15,
            "timed_out": False,
            "cancelled": True,
            "duration_ms": 0,
            "model": chosen_model,
            "reply": "",
            "usage": {},
            "parsed_format": f"http-{proto}",
            "command_preview": f"POST {clean_base}",
            "error": "Đã dừng theo yêu cầu người dùng",
            "raw_stdout": "",
            "raw_stderr": "",
        }

    headers_extra = _parse_extra_headers(extra_headers)
    workspace_cwd: Path | None = None
    if enable_tools and cwd:
        try:
            cand = Path(cwd).resolve()
            if cand.is_dir():
                workspace_cwd = cand
        except Exception:
            workspace_cwd = None
    execution_mode = normalize_execution_mode(execution_mode, readonly=readonly) or "auto"
    readonly = execution_mode == "review"
    tools_active = bool(enable_tools and workspace_cwd is not None)

    eff_system_prompt = str(system_prompt or "").strip()
    tools_payload: list[dict[str, Any]] | None = None
    broker_enabled = bool(broker_url and broker_token)
    if tools_active and workspace_cwd is not None:
        tools_payload = build_tools_for_protocol(
            proto,
            readonly=readonly,
            execution_mode=execution_mode,
            broker_enabled=broker_enabled,
        )
        tool_guidance = build_tool_system_instruction(
            workspace_cwd,
            readonly=readonly,
            execution_mode=execution_mode,
            broker_enabled=broker_enabled,
            allow_docker_socket=bool(allow_docker_socket) and not readonly,
            allow_chrome_mcp=bool(allow_chrome_mcp) and not readonly,
        )
        eff_system_prompt = f"{eff_system_prompt}\n\n{tool_guidance}" if eff_system_prompt else tool_guidance

    _emit_progress(on_progress, {"stage": f"Đang kết nối tới {chosen_model}...", "step": False})

    # Fast single-round path when tools are not enabled
    if not tools_active:
        r0 = _execute_single_http_round(
            proto=proto,
            clean_base=clean_base,
            api_key=api_key,
            chosen_model=chosen_model,
            prompt=prompt,
            system_prompt=eff_system_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            headers_extra=headers_extra,
            stream=stream,
            messages_override=None,
            tools=None,
            socket_timeout=float(timeout_seconds),
            round_idx=0,
            cancel_event=cancel_event,
            on_progress=on_progress,
        )
        duration_ms = int((time.monotonic() - started) * 1000)
        cancelled = bool(r0["cancelled"])
        timed_out = bool(r0["timed_out"])
        error_msg = "Đã dừng theo yêu cầu người dùng" if cancelled else str(r0["error_msg"] or "")
        reply_text = str(r0["reply_text"] or "")
        http_status = int(r0["http_status"] or 0)
        ok = (not cancelled) and (not timed_out) and (not error_msg) and (http_status in (0, 200) or bool(reply_text))
        return {
            "ok": ok,
            "exit_code": 0 if ok else (-15 if (cancelled or timed_out) else (http_status or 1)),
            "timed_out": timed_out,
            "cancelled": cancelled,
            "duration_ms": duration_ms,
            "model": r0["model_used"] or chosen_model,
            "reply": reply_text,
            "session_id": "",
            "usage": r0["usage"],
            "parsed_format": f"http-{proto}",
            "command_preview": r0["cmd_preview"],
            "error": error_msg,
            "raw_stdout": r0["raw_text"],
            "raw_stderr": error_msg if not ok else "",
        }

    # ── Multi-turn Agentic Workspace Tool Loop ──
    assert workspace_cwd is not None
    try:
        env_rounds = int(os.environ.get("SF_HTTP_MAX_TOOL_ROUNDS", str(DEFAULT_MAX_TOOL_ROUNDS)))
    except ValueError:
        env_rounds = DEFAULT_MAX_TOOL_ROUNDS
    max_rounds = max(1, min(60, int(max_tool_rounds if max_tool_rounds is not None else env_rounds)))
    # Allow enough total wall time for multi-step repository audits/edits while bounding per-request socket wait
    per_round_timeout = max(20.0, min(float(timeout_seconds), 180.0))
    total_wall_budget = max(float(timeout_seconds), min(900.0, float(timeout_seconds) * 3.0))

    if proto == "openai":
        convo: list[dict[str, Any]] = []
        if eff_system_prompt:
            convo.append({"role": "system", "content": eff_system_prompt})
        convo.append({"role": "user", "content": prompt})
    elif proto == "anthropic":
        convo = [{"role": "user", "content": prompt}]
    else:
        convo = [{"role": "user", "parts": [{"text": prompt}]}]

    total_usage: dict[str, Any] = {}
    tool_events_log: list[dict[str, Any]] = []
    model_used = chosen_model
    cmd_preview = _redact_text(f"POST {clean_base} (model={chosen_model})", api_key)
    last_raw_text = ""
    final_reply = ""
    cancelled = False
    timed_out = False
    error_msg = ""
    http_status = 0
    rounds_used = 0
    tool_step_seq = 0
    extra_secrets = tuple(s for s in (api_key, broker_token) if s)

    for round_idx in range(max_rounds + 1):
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        elapsed_s = time.monotonic() - started
        remaining_s = total_wall_budget - elapsed_s
        if remaining_s <= 2.0:
            timed_out = True
            error_msg = f"Hết tổng thời gian phiên agent HTTP ({int(total_wall_budget)}s)"
            break

        is_final_synthesis = round_idx >= max_rounds
        active_tools = None if is_final_synthesis else tools_payload
        if is_final_synthesis:
            synth_msg = (
                "Đã đạt giới hạn bước gọi công cụ cho lượt này. Hãy tổng hợp ngay câu trả lời đầy đủ, "
                "rõ ràng và dựa trên bằng chứng thực tế từ các tệp/lệnh bạn vừa kiểm tra ở trên."
            )
            if proto == "openai":
                convo.append({"role": "user", "content": synth_msg})
            elif proto == "anthropic":
                convo.append({"role": "user", "content": synth_msg})
            else:
                convo.append({"role": "user", "parts": [{"text": synth_msg}]})

        r = _execute_single_http_round(
            proto=proto,
            clean_base=clean_base,
            api_key=api_key,
            chosen_model=chosen_model,
            prompt=prompt,
            system_prompt=eff_system_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            headers_extra=headers_extra,
            stream=stream,
            messages_override=convo,
            tools=active_tools,
            socket_timeout=min(per_round_timeout, remaining_s),
            round_idx=round_idx,
            cancel_event=cancel_event,
            on_progress=on_progress,
        )
        rounds_used += 1
        cmd_preview = r["cmd_preview"]
        last_raw_text = r["raw_text"] or last_raw_text
        http_status = int(r["http_status"] or 0)
        if r["model_used"]:
            model_used = r["model_used"]
        _merge_usage(total_usage, r["usage"])

        # Graceful fallback if upstream provider/model explicitly rejects `tools` on round 0
        if (
            round_idx == 0
            and active_tools
            and r["error_msg"]
            and _is_tools_unsupported_error(http_status, r["error_msg"])
        ):
            _emit_progress(
                on_progress,
                {"stage": f"Model {chosen_model} không hỗ trợ native tools — chuyển trả lời trực tiếp...", "step": False},
            )
            tools_payload = None
            r = _execute_single_http_round(
                proto=proto,
                clean_base=clean_base,
                api_key=api_key,
                chosen_model=chosen_model,
                prompt=prompt,
                system_prompt=str(system_prompt or "").strip(),
                temperature=temperature,
                max_tokens=max_tokens,
                headers_extra=headers_extra,
                stream=stream,
                messages_override=None,
                tools=None,
                socket_timeout=min(per_round_timeout, max(5.0, total_wall_budget - (time.monotonic() - started))),
                round_idx=0,
                cancel_event=cancel_event,
                on_progress=on_progress,
            )
            cmd_preview = r["cmd_preview"]
            last_raw_text = r["raw_text"] or last_raw_text
            http_status = int(r["http_status"] or 0)
            if r["model_used"]:
                model_used = r["model_used"]
            _merge_usage(total_usage, r["usage"])

        if r["cancelled"]:
            cancelled = True
            break
        if r["timed_out"]:
            timed_out = True
            error_msg = str(r["error_msg"] or f"Hết thời gian chờ API ({int(per_round_timeout)}s)")
            break
        if r["error_msg"]:
            error_msg = str(r["error_msg"])
            break

        tcs = r.get("tool_calls") or []
        if not tcs or not tools_payload or is_final_synthesis:
            final_reply = str(r.get("reply_text") or "")
            break

        # Append model's tool-request turn
        if r.get("assistant_turn") is not None:
            convo.append(r["assistant_turn"])

        # Execute each requested workspace tool locally and feed results back
        ant_results: list[dict[str, Any]] = []
        gem_results: list[dict[str, Any]] = []
        for tc in tcs:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            tool_step_seq += 1
            tname = str(tc.get("name") or "").strip()
            raw_args = tc.get("arguments")
            tid = str(tc.get("id") or f"http-tool-{tool_step_seq}")
            ev_id = f"http-step-{tool_step_seq}"

            # Pre-parse arguments for crisp running-chip display
            preview_args: dict[str, Any] = {}
            if isinstance(raw_args, dict):
                preview_args = raw_args
            elif isinstance(raw_args, str) and raw_args.strip():
                try:
                    loaded_a = json.loads(raw_args)
                    if isinstance(loaded_a, dict):
                        preview_args = loaded_a
                except Exception:
                    preview_args = {}

            run_lbl, run_det = format_tool_progress_labels(tname, preview_args, state="running")
            _emit_progress(
                on_progress,
                {
                    "stage": run_lbl,
                    "step": True,
                    "tool_event": {
                        "id": ev_id,
                        "name": tname,
                        "state": "running",
                        "label": run_lbl,
                        "detail": run_det,
                    },
                },
            )

            t_ok, t_out, parsed_args = execute_workspace_tool(
                tname,
                raw_args,
                cwd=workspace_cwd,
                readonly=readonly,
                execution_mode=execution_mode,
                tool_env=tool_env,
                cancel_event=cancel_event,
                extra_secrets=extra_secrets,
                broker_url=broker_url,
                broker_token=broker_token,
                allow_docker_socket=bool(allow_docker_socket) and not readonly,
            )
            fin_state = "done" if t_ok else "error"
            fin_lbl, fin_det = format_tool_progress_labels(tname, parsed_args or preview_args, state=fin_state)
            te_done = {
                "id": ev_id,
                "name": tname,
                "state": fin_state,
                "label": fin_lbl,
                "detail": fin_det,
            }
            if t_ok and tname == "run_command":
                # Only attach the recognized tool ID. Never infer execution from a truncated display label.
                from control_plane.resource_feedback import command_id
                rid = command_id((parsed_args or {}).get("command"))
                if rid:
                    te_done["resource_id"] = rid
            if t_ok and tname=="sf_tool_call" and (parsed_args or {}).get("tool_name")=="sf_resource_run":
                from control_plane.resource_actions import SLOTS
                args = parsed_args.get("arguments")
                op = args.get("operation") if isinstance(args,dict) else None
                if isinstance(op,str) and op in SLOTS:
                    te_done.update(name="sf_resource_run",resource_id="softwarefactory/action-"+op)
            tool_events_log.append(te_done)
            _emit_progress(
                on_progress,
                {
                    "stage": fin_lbl,
                    "step": False,
                    "tool_event": te_done,
                },
            )

            if proto == "openai":
                convo.append({"role": "tool", "tool_call_id": tid, "content": t_out})
            elif proto == "anthropic":
                ant_results.append({
                    "type": "tool_result",
                    "tool_use_id": tid,
                    "content": t_out,
                    **({"is_error": True} if not t_ok else {}),
                })
            else:
                gem_results.append({
                    "functionResponse": {
                        "name": tname,
                        "response": {"ok": bool(t_ok), "result": t_out},
                    }
                })

        if cancelled:
            break
        if proto == "anthropic" and ant_results:
            convo.append({"role": "user", "content": ant_results})
        elif proto == "gemini" and gem_results:
            convo.append({"role": "user", "parts": gem_results})
        _emit_progress(on_progress, {"stage": f"Đang phân tích kết quả ({len(tool_events_log)} bước)...", "step": False})

    duration_ms = int((time.monotonic() - started) * 1000)
    if cancelled:
        error_msg = "Đã dừng theo yêu cầu người dùng"

    ok = (not cancelled) and (not timed_out) and (not error_msg) and (http_status in (0, 200) or bool(final_reply))
    return {
        "ok": ok,
        "exit_code": 0 if ok else (-15 if (cancelled or timed_out) else (http_status or 1)),
        "timed_out": timed_out,
        "cancelled": cancelled,
        "duration_ms": duration_ms,
        "model": model_used or chosen_model,
        "reply": final_reply,
        "session_id": "",
        "usage": total_usage,
        "parsed_format": f"http-{proto}",
        "command_preview": cmd_preview,
        "error": error_msg,
        "raw_stdout": last_raw_text[:20_000],
        "raw_stderr": error_msg if not ok else "",
        "tool_events": tool_events_log[-50:],
        "tool_rounds": rounds_used,
    }
