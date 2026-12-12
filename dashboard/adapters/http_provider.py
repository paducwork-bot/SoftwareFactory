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
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

SUPPORTED_PROTOCOLS: tuple[str, ...] = ("openai", "anthropic", "gemini")
DEFAULT_ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_MAX_TOKENS = 4096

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
    """Validate and normalize an HTTP(S) base URL (strips trailing slash)."""
    url = str(raw_url or "").strip().rstrip("/")
    if not url:
        raise ValueError("Base URL không được để trống")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Base URL chỉ hỗ trợ giao thức http:// hoặc https://")
    if not parsed.netloc:
        raise ValueError("Base URL thiếu hostname hợp lệ")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("Base URL thiếu hostname hợp lệ")
    if host in _BLOCKED_METADATA_HOSTS:
        raise ValueError(f"Base URL không được trỏ tới cloud metadata host ({host})")
    try:
        ip_obj = ipaddress.ip_address(host)
        mapped = getattr(ip_obj, "ipv4_mapped", None)
        if ip_obj.is_link_local or (mapped is not None and mapped.is_link_local):
            raise ValueError(f"Base URL không được trỏ tới địa chỉ link-local/metadata ({host})")
    except ValueError as exc:
        if "link-local" in str(exc) or "metadata" in str(exc):
            raise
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
    """Open URL with cached SSL context, bypassing system HTTP proxies for local loopback endpoints."""
    global _LOCAL_HTTP_OPENER, _LOCAL_HTTPS_OPENER
    ctx = _ssl_context_for_url(url)
    if is_local_base_url(url):
        if ctx is not None:
            opener = _LOCAL_HTTPS_OPENER
            if opener is None:
                with _SSL_CTX_LOCK:
                    if _LOCAL_HTTPS_OPENER is None:
                        _LOCAL_HTTPS_OPENER = urllib.request.build_opener(
                            urllib.request.ProxyHandler({}),
                            urllib.request.HTTPSHandler(context=ctx),
                        )
                    opener = _LOCAL_HTTPS_OPENER
            return opener.open(req, timeout=timeout)
        opener = _LOCAL_HTTP_OPENER
        if opener is None:
            with _SSL_CTX_LOCK:
                if _LOCAL_HTTP_OPENER is None:
                    _LOCAL_HTTP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                opener = _LOCAL_HTTP_OPENER
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout, context=ctx)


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
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": int(max_tokens or DEFAULT_MAX_TOKENS),
            "messages": [{"role": "user", "content": prompt}],
            "stream": bool(stream),
        }
        if system_prompt:
            payload["system"] = system_prompt
        if temperature is not None:
            payload["temperature"] = float(temperature)
        return url, headers, payload

    if protocol == "gemini":
        clean_model = model[7:] if model.startswith("models/") else model
        enc_model = urllib.parse.quote(clean_model, safe=".-_:")
        action = "streamGenerateContent?alt=sse" if stream else "generateContent"
        url = f"{base_url}/models/{enc_model}:{action}"
        if api_key:
            headers.setdefault("x-goog-api-key", api_key)
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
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
        return url, headers, payload

    # OpenAI-compatible
    url = f"{base_url}/chat/completions"
    if api_key:
        headers.setdefault("Authorization", f"Bearer {api_key}")
    messages: list[dict[str, str]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})
    payload = {
        "model": model,
        "messages": messages,
        "stream": bool(stream),
    }
    if temperature is not None:
        payload["temperature"] = float(temperature)
    if max_tokens is not None and int(max_tokens) > 0:
        payload["max_tokens"] = int(max_tokens)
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
            if u.get("cache_read_input_tokens") is not None:
                usage["cached_input_tokens"] = int(u["cache_read_input_tokens"])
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
        ptd = u.get("prompt_tokens_details")
        if isinstance(ptd, dict) and ptd.get("cached_tokens") is not None:
            usage["cached_input_tokens"] = int(ptd["cached_tokens"])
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
) -> dict[str, Any]:
    """Execute a chat completion request against an HTTP AI provider.

    Returns a normalized result dict ready for `cli_adapters.execute_prompt()`.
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
    )
    cmd_preview = _redact_text(f"POST {url} (model={chosen_model})", api_key)
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")

    _emit_progress(on_progress, {"stage": f"Đang kết nối tới {chosen_model}...", "step": False})

    reply_chunks: list[str] = []
    raw_chunks: list[str] = []
    raw_len = 0
    raw_cap = 20_000
    usage: dict[str, Any] = {}
    model_used = chosen_model
    cancelled = False
    timed_out = False
    error_msg = ""
    http_status = 0

    try:
        with _urlopen_for_url(
            req,
            url,
            timeout=max(5.0, float(timeout_seconds)),
        ) as resp:
            http_status = int(getattr(resp, "status", 200) or 200)
            ctype = str(resp.headers.get("Content-Type") or "").lower()

            if (not stream) or ("text/event-stream" not in ctype and "application/json" in ctype):
                body_text = resp.read().decode("utf-8", errors="replace")
                raw_chunks.append(_redact_text(body_text[:raw_cap], api_key))
                try:
                    parsed_obj = json.loads(body_text)
                    rep, m_used, u, perr = _parse_non_stream_json(proto, parsed_obj)
                    if rep:
                        reply_chunks.append(rep)
                        _emit_progress(on_progress, {"stage": "Đang nhận phản hồi...", "text_delta": rep})
                    if m_used:
                        model_used = m_used
                    if u:
                        usage.update(u)
                    if perr:
                        error_msg = perr
                except json.JSONDecodeError:
                    reply_chunks.append(body_text.strip())
            else:
                # Stream SSE line-by-line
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
                    if stripped.startswith("data:"):
                        data_str = stripped[5:].strip()
                    else:
                        data_str = stripped
                    if not data_str or data_str == "[DONE]":
                        continue
                    try:
                        ev = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(ev, dict):
                        continue

                    if proto == "openai":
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
                        for ch in (ev.get("choices") or []):
                            if not isinstance(ch, dict):
                                continue
                            delta = ch.get("delta") or {}
                            if isinstance(delta, dict):
                                reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                                if isinstance(reasoning, str) and reasoning:
                                    _emit_progress(on_progress, {"stage": "Đang suy luận...", "thought_delta": reasoning})
                                content = delta.get("content")
                                if isinstance(content, str) and content:
                                    reply_chunks.append(content)
                                    _emit_progress(on_progress, {"stage": "Đang tạo phản hồi...", "text_delta": content})

                    elif proto == "anthropic":
                        ev_type = str(ev.get("type") or "")
                        if ev_type == "message_start":
                            msg_obj = ev.get("message") or {}
                            if isinstance(msg_obj, dict):
                                if msg_obj.get("model"):
                                    model_used = str(msg_obj["model"])
                                u = msg_obj.get("usage") or {}
                                if isinstance(u, dict) and u.get("input_tokens") is not None:
                                    usage["input_tokens"] = int(u["input_tokens"])
                        elif ev_type == "content_block_delta":
                            delta = ev.get("delta") or {}
                            if isinstance(delta, dict):
                                dtype = str(delta.get("type") or "")
                                if dtype == "text_delta" and isinstance(delta.get("text"), str):
                                    txt = delta["text"]
                                    reply_chunks.append(txt)
                                    _emit_progress(on_progress, {"stage": "Đang tạo phản hồi...", "text_delta": txt})
                                elif dtype == "thinking_delta" and isinstance(delta.get("thinking"), str):
                                    _emit_progress(on_progress, {"stage": "Đang suy luận...", "thought_delta": delta["thinking"]})
                        elif ev_type == "message_delta":
                            u = ev.get("usage") or {}
                            if isinstance(u, dict) and u.get("output_tokens") is not None:
                                usage["output_tokens"] = int(u["output_tokens"])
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
                                if not isinstance(p, dict) or not isinstance(p.get("text"), str):
                                    continue
                                if p.get("thought"):
                                    _emit_progress(on_progress, {"stage": "Đang suy luận...", "thought_delta": p["text"]})
                                else:
                                    reply_chunks.append(p["text"])
                                    _emit_progress(on_progress, {"stage": "Đang tạo phản hồi...", "text_delta": p["text"]})
                        u = ev.get("usageMetadata")
                        if isinstance(u, dict):
                            if u.get("promptTokenCount") is not None:
                                usage["input_tokens"] = int(u["promptTokenCount"])
                            if u.get("candidatesTokenCount") is not None:
                                usage["output_tokens"] = int(u["candidatesTokenCount"])

    except urllib.error.HTTPError as exc:
        http_status, error_msg, raw_err = _extract_http_error_message(exc, api_key)
        raw_chunks.append(raw_err)
    except TimeoutError:
        timed_out = True
        error_msg = f"Hết thời gian chờ phản hồi API ({int(timeout_seconds)}s)"
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
            timed_out = True
            error_msg = f"Hết thời gian chờ kết nối API ({int(timeout_seconds)}s)"
        else:
            error_msg = f"Không thể kết nối API: {_redact_text(str(reason), api_key)[:220]}"
    except Exception as exc:
        error_msg = f"Lỗi gọi API: {_redact_text(str(exc), api_key)[:220]}"

    duration_ms = int((time.monotonic() - started) * 1000)
    if cancelled:
        error_msg = "Đã dừng theo yêu cầu người dùng"

    reply_text = "".join(reply_chunks).strip()
    ok = (not cancelled) and (not timed_out) and (not error_msg) and (http_status in (0, 200) or bool(reply_text))
    if ok and not reply_text and http_status == 200:
        # Empty response still counts if HTTP 200, unless we got nothing
        pass

    return {
        "ok": ok,
        "exit_code": 0 if ok else (-15 if (cancelled or timed_out) else (http_status or 1)),
        "timed_out": timed_out,
        "cancelled": cancelled,
        "duration_ms": duration_ms,
        "model": model_used or chosen_model,
        "reply": reply_text,
        "session_id": "",
        "usage": usage,
        "parsed_format": f"http-{proto}",
        "command_preview": cmd_preview,
        "error": error_msg,
        "raw_stdout": "".join(raw_chunks)[:raw_cap],
        "raw_stderr": error_msg if not ok else "",
    }
