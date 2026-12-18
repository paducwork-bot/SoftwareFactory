"""Scoped project chat sessions. Only the Factory process talks to the configured 9Router."""
from __future__ import annotations

import contextlib
import hmac
import http.client
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DB = Path("/Volumes/WD_BLACK/System/SoftwareFactory/factory.db")
MAX_BODY = 32768
MODEL = "factory-chat"
BRIEF = (
    "Ứng dụng cần AI thật. Backend dùng SF_AI_BASE_URL + /chat/completions, "
    "Bearer SF_AI_API_KEY và SF_AI_MODEL từ môi trường server. Gửi messages role/content dạng text, "
    "stream=false, max_tokens tối đa 1024. Không ghi khóa vào file, log, client hoặc prompt. "
    "Thiếu API thì báo chưa cấu hình. Factory kiểm thử AI qua API nghiệp vụ với dữ liệu tổng hợp. "
    "Lưu kết quả và lịch sử, không dùng câu trả lời mẫu. Không tiêu hạn mức phiên trong smoke UI.\n"
)


def backend_env():
    """Suppress inherited Factory and provider credentials before injecting a session."""
    return {k: v for k, v in os.environ.items()
            if not k.startswith(("SF_AI_", "SF_DASHBOARD_", "GIT_CONFIG_", "DOCKER_", "AWS_", "CLOUDFLARE_"))
            and k not in ("SSH_AUTH_SOCK", "GOOGLE_APPLICATION_CREDENTIALS", "DATABASE_URL", "REDIS_URL")
            and not k.upper().endswith(("_TOKEN", "_KEY", "_SECRET", "_PASSWORD", "_CREDENTIALS", "_APIKEY"))}


def provider(root=ROOT, db=DB):
    path = root / "dashboard/data/ai-cli-config.json"
    if path.resolve() != path or path.stat().st_mode & 0o077 or path.stat().st_uid != os.getuid():
        raise ValueError("unsafe_ai_config")
    with contextlib.closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        if not conn.execute("SELECT 1 FROM adapter_capabilities WHERE adapter_id='custom_api_9router' "
                            "AND verification_status='verified' AND production_enabled=1").fetchone():
            raise ValueError("ai_adapter_disabled")
    item = json.loads(path.read_text())["adapters"]["custom_api_9router"]
    model, key = item["default_model"], item["api_key"]
    if (item.get("enabled", True) is not True or item["base_url"].rstrip("/") != "http://127.0.0.1:20128/v1" or item["protocol"] != "openai"
            or not isinstance(key, str) or not key.strip() or not isinstance(model, str) or not model):
        raise ValueError("invalid_ai_config")
    return model, key


def complete(messages, limit, *, usage=None):
    model, key = provider()
    body = json.dumps(dict(model=model, messages=messages, stream=False, max_tokens=limit))
    # Fixed loopback endpoint, no environment proxy or redirects. Never relay upstream errors.
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", 20128, timeout=45)) as client:
        client.request("POST", "/v1/chat/completions", body,
                       {"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        resp = client.getresponse()
        if resp.status != 200:
            raise ValueError("provider_unavailable")
        data = json.loads(resp.read(1024 * 1024))
    if usage is not None:
        raw = data.get("usage") or {}
        count = raw.get("total_tokens") if isinstance(raw, dict) else None
        usage.append(count if type(count) is int and count > 0 else None)
    choice = data["choices"][0]
    answer = choice["message"]["content"]
    if not isinstance(answer, str) or not answer.strip() or key in answer or choice.get("finish_reason") == "length":
        raise ValueError("invalid_answer")
    return answer


def validate(data):
    if not isinstance(data, dict) or set(data) - {"model", "messages", "max_tokens", "stream"}:
        raise ValueError
    messages, limit = data.get("messages"), data.get("max_tokens", 512)
    if (data.get("model") != MODEL or data.get("stream", False) is not False
            or type(limit) is not int or not 1 <= limit <= 1024
            or not isinstance(messages, list) or not 1 <= len(messages) <= 32):
        raise ValueError
    for m in messages:
        if (not isinstance(m, dict) or set(m) != {"role", "content"}
                or m["role"] not in ("system", "user", "assistant")
                or not isinstance(m["content"], str) or not m["content"].strip()):
            raise ValueError
    return messages, limit


class ChatHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def log_message(self, *args):
        pass

    def reply(self, status, data):
        raw = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        srv = self.server
        if self.path != "/v1/chat/completions" or self.headers.get("Host") != srv.host or "Origin" in self.headers:
            return self.reply(403, {"error": "local_backend_only"})
        auth = self.headers.get_all("Authorization", [])
        if len(auth) != 1 or not hmac.compare_digest(auth[0].encode(), srv.bearer):
            return self.reply(401, {"error": "unauthorized"})
        lengths = self.headers.get_all("Content-Length", [])
        if (len(lengths) != 1 or not re.fullmatch("[0-9]{1,5}", lengths[0])
                or not 0 < int(lengths[0]) <= MAX_BODY or "Transfer-Encoding" in self.headers
                or self.headers.get_content_type() != "application/json"):
            return self.reply(400, {"error": "invalid_body"})
        try:
            messages, limit = validate(json.loads(self.rfile.read(int(lengths[0]))))
        except (ValueError, RecursionError, TimeoutError):
            return self.reply(400, {"error": "invalid_chat"})
        with srv.lock:
            if srv.revoked or time.monotonic() >= srv.expires:
                return self.reply(401, {"error": "expired"})
            if not srv.remaining or srv.busy:
                return self.reply(429, {"error": "session_limit"})
            srv.remaining -= 1
            srv.busy = True
        try:
            answer = complete(messages, limit, usage=srv.token_counts)
        except Exception:
            return self.reply(502, {"error": "ai_unavailable"})
        finally:
            with srv.lock:
                srv.busy = False
        with srv.lock:
            if srv.revoked or time.monotonic() >= srv.expires:
                return self.reply(401, {"error": "expired"})
            srv.successes += 1
            if srv.observe is not None:
                srv.observe(messages, answer)
        return self.reply(200, {"object": "chat.completion", "model": MODEL,
                                "id": "chatcmpl-" + secrets.token_hex(12), "created": int(time.time()),
                                "choices": [{"index": 0, "finish_reason": "stop",
                                             "message": {"role": "assistant", "content": answer}}]})


@contextlib.contextmanager
def session(project, calls=4, ttl=900):
    """One process-scoped grant. No durable credential or input/output logging."""
    try:
        provider()
    except (KeyError, TypeError, ValueError, AttributeError, sqlite3.Error, OSError):
        raise ValueError("AI Factory chưa sẵn sàng") from None
    if not project or not 1 <= calls <= 100 or not 1 <= ttl <= 86400:
        raise ValueError("invalid_session")
    token = secrets.token_urlsafe(32)
    with ThreadingHTTPServer(("127.0.0.1", 0), ChatHandler) as srv:
        srv.host = "127.0.0.1:" + str(srv.server_port)
        srv.bearer = ("Bearer " + token).encode()
        srv.remaining, srv.successes = calls, 0
        srv.token_counts = []
        srv.observe = None
        srv.busy = srv.revoked = False
        srv.expires = time.monotonic() + ttl
        srv.lock = threading.Lock()
        thread = threading.Thread(target=srv.serve_forever, args=(0.1,), daemon=True)
        thread.start()
        try:
            yield ({"SF_AI_BASE_URL": "http://" + srv.host + "/v1", "SF_AI_API_KEY": token,
                    "SF_AI_MODEL": MODEL}, srv)
        finally:
            with srv.lock:
                srv.revoked = True
            srv.shutdown()
            thread.join()
