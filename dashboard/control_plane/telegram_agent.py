"""SoftwareFactory Telegram Agent — Notifications & Admin Task Dispatch (Zero-Dep Stdlib).

Connects a dedicated SoftwareFactory Telegram Bot directly to the local Control Plane:
  - Strict Admin-Only Security: accepts commands & callbacks ONLY from whitelisted admin
    Telegram User IDs in private DM chats (never groups/channels).
  - Proactive Notifications: receives Control Plane exceptions, approval requests (with
    inline Approve/Reject buttons), and task completion summaries.
  - Interactive Task Assignment: /status, /projects, /health, /runs, /findings, /approvals,
    /approve, /reject, /maintain, /review, /fix, /task, /use, /newchat, /cancel, plus plain
    text task messages routed into persistent Control Plane conversations.
  - WD_BLACK State Persistence: stores polling offset & active project context atomically
    under `/Volumes/WD_BLACK/System/SoftwareFactory/telegram-agent-state.json` (chmod 600).
"""

from __future__ import annotations

import hmac
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

_MODULE_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SF_ROOT = Path(os.environ.get("SF_ROOT") or _MODULE_REPO_ROOT)
if str(_MODULE_REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_MODULE_REPO_ROOT / "scripts"))
if str(_MODULE_REPO_ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(_MODULE_REPO_ROOT / "dashboard"))

import factory_health  # noqa: E402

from .contracts import ApprovalStaleError, DirtyRepoError, MergeConflictError, StorageGuardError  # noqa: E402
from .run_manager import redact_secrets  # noqa: E402

_BOT_TOKEN_RE = re.compile(r"\b\d{6,15}:[A-Za-z0-9_-]{30,80}\b")
_MAX_TG_CHUNK = 3850


def _sanitize_text(text: str, token: str = "") -> str:
    out = redact_secrets(str(text or ""))
    if token:
        out = out.replace(token, "[REDACTED_TOKEN]")
    out = _BOT_TOKEN_RE.sub("[REDACTED_TOKEN]", out)
    out = re.sub(r"/bot[^/\s]+/", "/bot[REDACTED_TOKEN]/", out)
    return out


def _split_telegram_chunks(text: str, max_len: int = _MAX_TG_CHUNK) -> list[str]:
    clean = str(text or "").strip()
    if not clean:
        return []
    if len(clean) <= max_len:
        return [clean]
    chunks: list[str] = []
    remaining = clean
    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n\n", 0, max_len)
        if split_at < max_len // 2:
            split_at = remaining.rfind("\n", 0, max_len)
        if split_at < max_len // 2:
            split_at = remaining.rfind(" ", 0, max_len)
        if split_at < 1:
            split_at = max_len
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    return chunks


def _default_bot_api_call(
    token: str,
    method: str,
    params: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = json.dumps(params, ensure_ascii=False).encode("utf-8") if params else None
    headers = {"Content-Type": "application/json"} if params else {}
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if params else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read(262144).decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(8192).decode("utf-8", errors="replace")
            code = exc.code
        finally:
            try:
                exc.close()
            except Exception:
                pass
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict) and parsed.get("description"):
                parsed["description"] = _sanitize_text(str(parsed["description"]), token)
            return parsed
        except Exception:
            return {"ok": False, "error_code": code, "description": _sanitize_text(body or str(exc), token)}
    except Exception as exc:
        return {"ok": False, "description": _sanitize_text(str(exc), token)}


def _default_config_provider() -> dict[str, Any]:
    try:
        import tool_connectors  # noqa: E402
        return tool_connectors.resolve_factory_telegram_agent_config()
    except Exception:
        return {
            "configured": False,
            "source": "error",
            "profile_id": "",
            "label": "SoftwareFactory Agent",
            "username": "",
            "bot_token": "",
            "chat_id": "",
            "admin_ids": [],
            "allow_write": False,
            "enabled": False,
        }


def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class SoftwareFactoryTelegramAgent:
    """Host-layer Telegram Agent bridging Admin DM <-> SoftwareFactory Control Plane."""

    def __init__(
        self,
        cp: Any,
        *,
        sf_root: Path = SF_ROOT,
        config_provider: Callable[[], dict[str, Any]] | None = None,
        http_call: Callable[[str, str, dict[str, Any] | None, float], dict[str, Any]] | None = None,
        chat_dispatcher: Callable[..., dict[str, Any]] | None = None,
        active_runs_provider: Callable[[str], list[dict[str, Any]]] | None = None,
        cancel_run_handler: Callable[[str], dict[str, Any] | None] | None = None,
        state_path: Path | None = None,
        poll_timeout: int = 25,
    ) -> None:
        self.cp = cp
        self.sf_root = Path(sf_root)
        self._config_provider = config_provider or _default_config_provider
        self._http_call = http_call or _default_bot_api_call
        self._chat_dispatcher = chat_dispatcher
        self._active_runs_provider = active_runs_provider
        self._cancel_run_handler = cancel_run_handler
        self._state_path = state_path or (cp.guard.config.state_dir / "telegram-agent-state.json")
        self._poll_timeout = max(1, min(50, int(poll_timeout)))

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._running = False
        self._started_at: str | None = None
        self._last_poll_at: str | None = None
        self._last_error: str = ""
        self._updates_processed: int = 0
        self._notifications_sent: int = 0
        self._bot_username: str = ""
        self._bot_id: int | None = None
        self._state: dict[str, Any] = {
            "last_update_id": 0,
            "active_projects": {},
            "conversations": {},
            "pending_approvals_meta": {},
        }
        self._load_state()

    # ── State Persistence (WD_BLACK, chmod 600) ──────────────────────────

    def _load_state(self) -> None:
        try:
            if self._state_path.is_file():
                data = json.loads(self._state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._state["last_update_id"] = int(data.get("last_update_id") or 0)
                    if isinstance(data.get("active_projects"), dict):
                        self._state["active_projects"] = dict(data["active_projects"])
                    if isinstance(data.get("conversations"), dict):
                        self._state["conversations"] = dict(data["conversations"])
        except Exception:
            pass

    def _save_state(self) -> None:
        try:
            self.cp.guard.assert_volume_identity(self._state_path.parent, require_writable=True)
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(f".json.tmp.{os.getpid()}.{threading.get_ident()}")
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(self._state, ensure_ascii=False, indent=2) + "\n")
            except Exception:
                tmp.unlink(missing_ok=True)
                raise
            os.replace(tmp, self._state_path)
            try:
                os.chmod(self._state_path, 0o600)
            except OSError:
                pass
        except Exception:
            pass

    # ── Config & Security Helpers ────────────────────────────────────────

    def _get_config(self) -> dict[str, Any]:
        cfg = self._config_provider() or {}
        return dict(cfg)

    def _is_admin_private(self, cfg: dict[str, Any], chat_id: Any, chat_type: str, user_id: Any) -> bool:
        if str(chat_type or "").lower() != "private":
            return False
        uid_s = str(user_id or "").strip()
        cid_s = str(chat_id or "").strip()
        if not uid_s or uid_s != cid_s:
            return False
        admins = [str(x).strip() for x in (cfg.get("admin_ids") or []) if str(x).strip()]
        if not admins:
            def_cid = str(cfg.get("chat_id") or "").strip()
            if def_cid and not def_cid.startswith("-"):
                admins = [def_cid]
        return uid_s in admins

    def _get_active_project(self, admin_id: str) -> str:
        with self._lock:
            return str(self._state["active_projects"].get(admin_id) or "factory")

    def _set_active_project(self, admin_id: str, project_slug: str) -> None:
        with self._lock:
            self._state["active_projects"][admin_id] = project_slug
            self._save_state()

    def _get_or_create_conversation(self, admin_id: str, project_slug: str, *, force_new: bool = False) -> str:
        key = f"{admin_id}:{project_slug}"
        self.cp.ensure_initialized()
        if not force_new:
            with self._lock:
                existing_id = str(self._state["conversations"].get(key) or "").strip()
            if existing_id:
                det = self.cp.chat.get_conversation_detail(existing_id)
                if det and (det.get("conversation") or {}).get("status") == "active":
                    return existing_id

        proj = self.cp.db.get_project_by_slug(project_slug)
        if not proj:
            raise ValueError(f"Unknown project: {project_slug}")
        created = self.cp.chat.create_conversation(
            project_id=str(proj["project_id"]),
            title=f"Telegram Agent · {project_slug}",
            session_mode="standard",
        )
        conv_id = str(created["id"])
        with self._lock:
            self._state["conversations"][key] = conv_id
            self._save_state()
        return conv_id

    # ── Bot API Outbound Helpers ─────────────────────────────────────────

    def _send_text(
        self,
        token: str,
        chat_id: str | int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        safe = _sanitize_text(text, token)
        chunks = _split_telegram_chunks(safe)
        if not chunks:
            return {"ok": False, "error": "empty message"}
        last_res: dict[str, Any] = {"ok": False}
        for idx, chunk in enumerate(chunks):
            payload: dict[str, Any] = {
                "chat_id": str(chat_id),
                "text": chunk,
                "disable_web_page_preview": True,
            }
            if reply_markup and idx == len(chunks) - 1:
                payload["reply_markup"] = reply_markup
            last_res = self._http_call(token, "sendMessage", payload, 12.0)
        return last_res

    def _send_typing(self, token: str, chat_id: str | int) -> None:
        try:
            self._http_call(token, "sendChatAction", {"chat_id": str(chat_id), "action": "typing"}, 5.0)
        except Exception:
            pass

    def _answer_callback(self, token: str, callback_id: str, text: str = "") -> None:
        try:
            payload: dict[str, Any] = {"callback_query_id": callback_id}
            if text:
                payload["text"] = _sanitize_text(text, token)[:180]
            self._http_call(token, "answerCallbackQuery", payload, 6.0)
        except Exception:
            pass

    def send_notification(
        self,
        text: str,
        *,
        chat_id: str | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send an outbound notification to the configured SoftwareFactory admin."""
        cfg = self._get_config()
        token = str(cfg.get("bot_token") or "").strip()
        target = str(chat_id or cfg.get("chat_id") or ((cfg.get("admin_ids") or [""])[0])).strip()
        if not token or not target:
            return {"ok": False, "error": "SoftwareFactory Telegram Agent chưa được cấu hình bot token hoặc admin chat_id."}
        if not cfg.get("allow_write", True):
            return {"ok": False, "error": "TELEGRAM_ALLOW_WRITE đang TẮT trên SoftwareFactory Agent profile."}
        res = self._send_text(token, target, text, reply_markup=reply_markup)
        if res.get("ok"):
            with self._lock:
                self._notifications_sent += 1
        return {
            "ok": bool(res.get("ok")),
            "chat_id": target,
            "message_id": (res.get("result") or {}).get("message_id") if isinstance(res.get("result"), dict) else None,
            "error": "" if res.get("ok") else str(res.get("description") or res.get("error") or "send failed"),
        }

    # ── Lifecycle (Start / Stop / Reload / Status) ───────────────────────

    def status(self) -> dict[str, Any]:
        cfg = self._get_config()
        with self._lock:
            running = bool(self._running and self._thread is not None and self._thread.is_alive())
            return {
                "ok": True,
                "running": running,
                "configured": bool(cfg.get("configured")),
                "enabled": bool(cfg.get("enabled")),
                "source": str(cfg.get("source") or "unconfigured"),
                "profile_id": str(cfg.get("profile_id") or ""),
                "label": str(cfg.get("label") or "SoftwareFactory Agent"),
                "bot_username": self._bot_username or str(cfg.get("username") or ""),
                "bot_id": self._bot_id,
                "admin_ids": list(cfg.get("admin_ids") or []),
                "default_chat_id": str(cfg.get("chat_id") or ""),
                "allow_write": bool(cfg.get("allow_write", False)),
                "started_at": self._started_at,
                "last_poll_at": self._last_poll_at,
                "last_error": self._last_error,
                "updates_processed": self._updates_processed,
                "notifications_sent": self._notifications_sent,
                "active_projects": dict(self._state.get("active_projects") or {}),
            }

    def start(self, *, announce: bool = False) -> dict[str, Any]:
        with self._lock:
            if self._running and self._thread is not None and self._thread.is_alive():
                return {"ok": True, "already_running": True, "status": self.status()}
            cfg = self._get_config()
            if not cfg.get("configured") or not cfg.get("enabled"):
                return {
                    "ok": False,
                    "error": "Chưa có SoftwareFactory Agent bot nào được cấu hình & bật. Hãy tạo bot qua @BotFather hoặc nhập token trước.",
                    "status": self.status(),
                }
            self._stop_event.clear()
            self._running = True
            self._started_at = _utc_iso()
            self._last_error = ""
            t = threading.Thread(
                target=self._poll_loop,
                kwargs={"announce": announce},
                daemon=True,
                name="SFTelegramAgent",
            )
            self._thread = t
            t.start()
        return {"ok": True, "started": True, "status": self.status()}

    def stop(self, timeout: float = 3.0) -> dict[str, Any]:
        with self._lock:
            self._stop_event.set()
            t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=max(0.5, float(timeout)))
        with self._lock:
            self._running = False
            self._thread = None
        return {"ok": True, "stopped": True, "status": self.status()}

    def reload(self, *, announce: bool = False) -> dict[str, Any]:
        self.stop(timeout=2.0)
        cfg = self._get_config()
        if cfg.get("configured") and cfg.get("enabled"):
            return self.start(announce=announce)
        return {"ok": True, "running": False, "status": self.status()}

    def _poll_loop(self, *, announce: bool = False) -> None:
        backoff = 2.0
        bootstrapped_token = ""
        try:
            while not self._stop_event.is_set():
                cfg = self._get_config()
                token = str(cfg.get("bot_token") or "").strip()
                if not cfg.get("configured") or not cfg.get("enabled") or not token:
                    with self._lock:
                        self._last_error = "Bot configuration disabled or removed"
                    if self._stop_event.wait(timeout=5.0):
                        break
                    continue

                if token != bootstrapped_token:
                    me_res = self._http_call(token, "getMe", None, 10.0)
                    if not me_res.get("ok"):
                        with self._lock:
                            self._last_error = str(me_res.get("description") or "getMe failed")
                        if self._stop_event.wait(timeout=backoff):
                            break
                        backoff = min(30.0, backoff * 1.8)
                        continue
                    me = me_res.get("result") or {}
                    with self._lock:
                        self._bot_username = f"@{me['username']}" if me.get("username") else str(cfg.get("username") or "")
                        self._bot_id = me.get("id")
                        self._last_error = ""
                    # Clear any conflicting webhook on this dedicated Factory Agent bot so long-polling works cleanly
                    wh_res = self._http_call(token, "getWebhookInfo", None, 8.0)
                    if wh_res.get("ok") and (wh_res.get("result") or {}).get("url"):
                        self._http_call(token, "deleteWebhook", {"drop_pending_updates": False}, 8.0)
                    bootstrapped_token = token
                    backoff = 2.0
                    if announce:
                        admins = cfg.get("admin_ids") or []
                        target = str(cfg.get("chat_id") or (admins[0] if admins else "")).strip()
                        if target:
                            self.send_notification(
                                f"🏭 SoftwareFactory Agent ({self._bot_username or 'bot'}) đã online!\n"
                                f"• Admin ID: {', '.join(admins) or target}\n"
                                "• Gửi /status để xem trạng thái hệ thống hoặc nhắn trực tiếp để giao nhiệm vụ.",
                                chat_id=target,
                                reply_markup=self._main_menu_keyboard(),
                            )

                with self._lock:
                    offset = int(self._state.get("last_update_id") or 0) + 1
                res = self._http_call(
                    token,
                    "getUpdates",
                    {
                        "offset": offset,
                        "timeout": self._poll_timeout,
                        "allowed_updates": ["message", "callback_query"],
                    },
                    float(self._poll_timeout + 10),
                )
                with self._lock:
                    self._last_poll_at = _utc_iso()

                if not res.get("ok"):
                    err = str(res.get("description") or "getUpdates error")
                    with self._lock:
                        self._last_error = err[:300]
                    if self._stop_event.wait(timeout=backoff):
                        break
                    backoff = min(30.0, backoff * 1.8)
                    continue

                backoff = 2.0
                with self._lock:
                    self._last_error = ""
                updates = res.get("result") or []
                max_uid = 0
                for upd in updates:
                    if not isinstance(upd, dict):
                        continue
                    uid = int(upd.get("update_id") or 0)
                    if uid > max_uid:
                        max_uid = uid
                    try:
                        self.handle_update(upd, cfg=cfg)
                    except Exception as exc:
                        with self._lock:
                            self._last_error = _sanitize_text(str(exc), token)[:300]
                if max_uid:
                    with self._lock:
                        if max_uid > int(self._state.get("last_update_id") or 0):
                            self._state["last_update_id"] = max_uid
                            self._save_state()
        finally:
            with self._lock:
                self._running = False

    # ── Update Router (Testable Directly Without Polling) ────────────────

    def handle_update(self, update: dict[str, Any], *, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        """Process a single Telegram Update dict synchronously (with heavy tasks dispatched in background)."""
        eff_cfg = cfg if cfg is not None else self._get_config()
        token = str(eff_cfg.get("bot_token") or "").strip()
        if not token:
            return {"ok": False, "ignored": True, "reason": "no_token"}

        if isinstance(update.get("callback_query"), dict):
            return self._handle_callback_query(update["callback_query"], eff_cfg, token)

        msg = update.get("message")
        if not isinstance(msg, dict):
            return {"ok": True, "ignored": True, "reason": "non_message_update"}

        chat = msg.get("chat") or {}
        sender = msg.get("from") or {}
        chat_id = chat.get("id")
        chat_type = str(chat.get("type") or "")
        user_id = sender.get("id")

        if not self._is_admin_private(eff_cfg, chat_id, chat_type, user_id):
            return {"ok": True, "ignored": True, "reason": "unauthorized_or_non_private"}

        text = str(msg.get("text") or msg.get("caption") or "").strip()
        if not text:
            return {"ok": True, "ignored": True, "reason": "empty_text"}

        with self._lock:
            self._updates_processed += 1

        admin_id = str(user_id)
        return self._dispatch_command_or_task(token, admin_id, text)

    def _main_menu_keyboard(self) -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [
                    {"text": "📊 Status", "callback_data": "cb:status"},
                    {"text": "📁 Projects", "callback_data": "cb:projects"},
                    {"text": "🩺 Health", "callback_data": "cb:health"},
                ],
                [
                    {"text": "⚙️ Runs", "callback_data": "cb:runs"},
                    {"text": "🔍 Findings", "callback_data": "cb:findings"},
                    {"text": "✅ Approvals", "callback_data": "cb:approvals"},
                ],
            ]
        }

    def _handle_callback_query(self, cb: dict[str, Any], cfg: dict[str, Any], token: str) -> dict[str, Any]:
        cb_id = str(cb.get("id") or "")
        sender = cb.get("from") or {}
        msg = cb.get("message") or {}
        chat = msg.get("chat") or {}
        if not self._is_admin_private(cfg, chat.get("id"), str(chat.get("type") or ""), sender.get("id")):
            if cb_id:
                self._answer_callback(token, cb_id, "Không có quyền thao tác.")
            return {"ok": True, "ignored": True, "reason": "unauthorized_callback"}

        with self._lock:
            self._updates_processed += 1

        admin_id = str(sender.get("id"))
        data = str(cb.get("data") or "").strip()
        if cb_id:
            self._answer_callback(token, cb_id)

        if data == "cb:status":
            return self._dispatch_command_or_task(token, admin_id, "/status")
        if data == "cb:projects":
            return self._dispatch_command_or_task(token, admin_id, "/projects")
        if data == "cb:health":
            return self._dispatch_command_or_task(token, admin_id, "/health")
        if data == "cb:runs":
            return self._dispatch_command_or_task(token, admin_id, "/runs")
        if data == "cb:findings":
            return self._dispatch_command_or_task(token, admin_id, "/findings")
        if data == "cb:approvals":
            return self._dispatch_command_or_task(token, admin_id, "/approvals")
        if data.startswith("cb:use:"):
            slug = data[len("cb:use:"):].strip()
            return self._dispatch_command_or_task(token, admin_id, f"/use {slug}")
        if data.startswith("cb:kaizen_sync_main:"):
            from .kaizen_governance import actor_from_verified_telegram
            slug = data[len("cb:kaizen_sync_main:"):].strip() or "factory"
            try:
                tg_actor = actor_from_verified_telegram(admin_id, cfg=cfg)
                res = self.cp.kaizen.request_sync_merge_deploy(
                    slug,
                    sync_target="main",
                    actor_ctx=tg_actor,
                )
                if res.get("queued"):
                    waiting = ", ".join(res.get("waiting_on") or [])
                    msg = (
                        f"🚦 Đã mở lượt nghỉ đồng bộ `{slug}` → `main`."
                        + (f"\nĐang chờ chốt lượt: {waiting}" if waiting else "")
                        + "\nSau khi xong sẽ tự động Merge tổng, Deploy & Push `origin/main`."
                    )
                elif res.get("ok"):
                    bm = res.get("batch_merge") or {}
                    gp = res.get("git_push") or {}
                    merged_cnt = int(bm.get("merged_count") or 0)
                    sha = str(bm.get("merged_sha") or gp.get("sha") or "")[:10]
                    msg = f"✅ Đã đồng bộ `{slug}` → `main` (`{sha}`): gộp {merged_cnt} nhánh"
                    if gp.get("main_pushed"):
                        msg += f", đã push `origin/main` & `{gp.get('kaizen_remote') or 'origin/kaizen/live'}`"
                    elif gp.get("kaizen_pushed"):
                        msg += f", đã push `{gp.get('kaizen_remote') or 'origin/kaizen/live'}`"
                    if slug == "factory":
                        msg += ", đang reload Deploy live."
                else:
                    msg = f"⚠️ Chưa thể đồng bộ `{slug}` → `main`: {res.get('error') or 'unknown'}"
            except Exception as exc:
                msg = f"❌ Lỗi đồng bộ Kaizen `{slug}`: {str(exc)[:240]}"
            self._send_text(token, admin_id, msg)
            return {"ok": True, "handled": True, "callback_data": data}
        if data.startswith("cb:kaizen_approve:"):
            from .kaizen_governance import actor_from_verified_telegram
            cid = data[len("cb:kaizen_approve:"):].strip()
            try:
                tg_actor = actor_from_verified_telegram(admin_id, cfg=cfg)
                res = self.cp.kaizen.approve_merge_cycle(cid, actor_ctx=tg_actor)
                if res.get("merged"):
                    sha = str((res.get("cycle") or {}).get("merged_sha") or "")[:10]
                    msg = f"✅ Đã duyệt & merge Kaizen `{cid}` vào `main` (`{sha}`)."
                    if res.get("main_pushed"):
                        msg += " Đã push `origin/main`."
                    if res.get("needs_server_reload"):
                        msg += "\n🔄 SoftwareFactory `main` đã cập nhật — sẵn sàng reload khi không có task chạy."
                elif res.get("rolled_back"):
                    msg = f"↩️ Merge `{cid}` thất bại Post-Merge H1 và đã tự động rollback an toàn."
                else:
                    msg = f"⚠️ Không thể merge `{cid}`: {res.get('error') or 'unknown'}"
            except Exception as exc:
                msg = f"❌ Lỗi duyệt Kaizen `{cid}`: {str(exc)[:240]}"
            self._send_text(token, admin_id, msg)
            return {"ok": True, "handled": True, "callback_data": data}
        if data.startswith("cb:kaizen_reject:"):
            from .kaizen_governance import actor_from_verified_telegram
            cid = data[len("cb:kaizen_reject:"):].strip()
            try:
                tg_actor = actor_from_verified_telegram(admin_id, cfg=cfg)
                self.cp.kaizen.reject_merge_cycle(cid, actor_ctx=tg_actor, reason="Rejected via Telegram button")
                msg = f"✕ Đã từ chối nhánh Kaizen `{cid}` (giữ nguyên `main`)."
            except Exception as exc:
                msg = f"❌ Lỗi từ chối Kaizen `{cid}`: {str(exc)[:240]}"
            self._send_text(token, admin_id, msg)
            return {"ok": True, "handled": True, "callback_data": data}
        if data.startswith("cb:approve:"):
            payload_rest = data[len("cb:approve:"):].strip()
            if ":" in payload_rest:
                rid, h8 = payload_rest.rsplit(":", 1)
                return self._dispatch_command_or_task(token, admin_id, f"/approve {rid.strip()} {h8.strip()}")
            return self._dispatch_command_or_task(token, admin_id, f"/approve {payload_rest}")
        if data.startswith("cb:reject:"):
            rid = data[len("cb:reject:"):].strip()
            return self._dispatch_command_or_task(token, admin_id, f"/reject {rid} Rejected via Telegram button")
        return {"ok": True, "handled": False, "callback_data": data}

    # ── Command Implementations ──────────────────────────────────────────

    def _dispatch_command_or_task(self, token: str, admin_id: str, text: str) -> dict[str, Any]:
        if text.startswith("/"):
            head, _, rest = text.partition(" ")
            cmd = head.split("@", 1)[0].lower()
            arg_str = rest.strip()
        else:
            cmd = "/task"
            arg_str = text

        if cmd in ("/start", "/help", "/menu"):
            active_proj = self._get_active_project(admin_id)
            reply = (
                "🏭 SoftwareFactory Agent — Trợ lý điều hành & giao nhiệm vụ\n\n"
                f"• Admin xác thực: {admin_id}\n"
                f"• Project đang chọn: {active_proj}\n\n"
                "Lệnh nhanh:\n"
                "• /status — Tình trạng Control Plane, RAM, WD_BLACK & active runs\n"
                "• /projects — Danh sách dự án & chuyển đổi nhanh\n"
                "• /health [project] — Kiểm tra health & quality gates G0-G4\n"
                "• /runs [project] — Các job/run đang chạy & gần đây\n"
                "• /findings [project] — Findings đang mở\n"
                "• /approvals — Các bản sửa đang chờ duyệt (Approve/Reject)\n"
                "• /maintain [project] — Chạy observe & maintenance ngay\n"
                "• /review <project> <feature_id> [note] — Chạy Agent Review\n"
                "• /fix <project> <feature_id> <mô tả> — Giao Agent Fix trong worktree\n"
                "• /use <project> — Đổi project mặc định\n"
                "• /newchat — Tạo cuộc hội thoại mới cho project hiện tại\n"
                "• /cancel <id> — Huỷ job/run đang chạy\n\n"
                "💬 Giao nhiệm vụ trực tiếp:\n"
                "Chỉ cần nhắn bình thường (hoặc `/task @<project> <nội dung>`) — Agent sẽ tiếp nhận vào SoftwareFactory Control Plane và báo kết quả lại ngay tại đây."
            )
            self._send_text(token, admin_id, reply, reply_markup=self._main_menu_keyboard())
            return {"ok": True, "command": cmd}

        if cmd == "/status":
            return self._cmd_status(token, admin_id)
        if cmd == "/projects":
            return self._cmd_projects(token, admin_id)
        if cmd == "/use":
            return self._cmd_use(token, admin_id, arg_str)
        if cmd == "/health":
            return self._cmd_health(token, admin_id, arg_str)
        if cmd == "/runs":
            return self._cmd_runs(token, admin_id, arg_str)
        if cmd == "/findings":
            return self._cmd_findings(token, admin_id, arg_str)
        if cmd == "/approvals":
            return self._cmd_approvals(token, admin_id)
        if cmd == "/approve":
            return self._cmd_decide_approval(token, admin_id, arg_str, approve=True)
        if cmd == "/reject":
            return self._cmd_decide_approval(token, admin_id, arg_str, approve=False)
        if cmd == "/maintain":
            return self._cmd_maintain(token, admin_id, arg_str)
        if cmd == "/review":
            return self._cmd_review(token, admin_id, arg_str)
        if cmd == "/fix":
            return self._cmd_fix(token, admin_id, arg_str)
        if cmd == "/cancel":
            return self._cmd_cancel(token, admin_id, arg_str)
        if cmd == "/newchat":
            proj = arg_str or self._get_active_project(admin_id)
            cid = self._get_or_create_conversation(admin_id, proj, force_new=True)
            self._send_text(token, admin_id, f"✨ Đã tạo phiên chat mới cho `{proj}` (id: {cid}). Nhắn nhiệm vụ tiếp theo bất cứ lúc nào!")
            return {"ok": True, "command": cmd, "conversation_id": cid}
        if cmd == "/task":
            return self._cmd_task(token, admin_id, arg_str)

        self._send_text(token, admin_id, f"❓ Không nhận ra lệnh `{cmd}`. Gửi /help để xem danh sách lệnh hỗ trợ.", reply_markup=self._main_menu_keyboard())
        return {"ok": True, "command": cmd, "unknown": True}

    def _list_projects(self) -> list[dict[str, Any]]:
        self.cp.ensure_initialized()
        with self.cp.db.connection() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM projects_ref ORDER BY slug ASC").fetchall()]

    def _cmd_status(self, token: str, admin_id: str) -> dict[str, Any]:
        try:
            try:
                st = self.cp.status_summary(include_toolchain=False)
            except TypeError:
                st = self.cp.status_summary()
            vol = st.get("volume") or {}
            gov = st.get("governor") or {}
            sb = st.get("sandbox_gate") or {}
            live_runs = self._active_runs_provider("") if self._active_runs_provider else []
            active_cnt = len(live_runs) if self._active_runs_provider else int(st.get("active_runs") or 0)
            open_findings = len(self.cp.gov.list_findings(status="open", limit=100))
            pending_approvals = len(self.cp.db.list_runs(execution_status="awaiting_approval", limit=50))
            projs = self._list_projects()
            active_projs = [p["slug"] for p in projs if p.get("status") == "active" and p.get("slug") != "factory"]
            adapters = st.get("verified_adapters") or []

            sb_ok = bool(sb.get("sandbox_verified") or sb.get("verified"))
            max_conc = gov.get("admitted_concurrency")
            conc_str = "RAM-gated" if (max_conc is None and gov.get("unlimited_concurrency")) else str(max_conc if max_conc is not None else "?")

            lines = [
                "📊 SoftwareFactory Control Plane — Status",
                "",
                f"• WD_BLACK free: {vol.get('free_gib', '?')} GiB ({vol.get('filesystem', 'APFS')})",
                f"• RAM available: {gov.get('ram_available_mb', '?')} MB · Pressure: {gov.get('ram_pressure_level', '?')}",
                f"• Active runs / jobs: {active_cnt} (limit: {conc_str})",
                f"• Sandbox Gate: {'✓ Verified' if sb_ok else '⚠ Unverified'}",
                f"• Verified AI CLI: {', '.join(adapters) if adapters else '(chưa verify)'}",
                f"• Projects active ({len(active_projs)}): {', '.join(active_projs[:8]) or 'none'}",
                f"• Open findings: {open_findings} · Awaiting approval: {pending_approvals}",
                f"• Active chat project: {self._get_active_project(admin_id)}",
            ]
            heavy = gov.get("heavy_workloads") or []
            if heavy:
                lines.append(f"• Heavy workloads detected: {', '.join(str(x) for x in heavy)}")
            self._send_text(token, admin_id, "\n".join(lines), reply_markup=self._main_menu_keyboard())
            return {"ok": True, "command": "/status"}
        except Exception as exc:
            self._send_text(token, admin_id, f"❌ Không lấy được trạng thái Control Plane: {exc}")
            return {"ok": False, "command": "/status", "error": str(exc)}

    @staticmethod
    def _project_category(proj: dict[str, Any]) -> str:
        cat = str(proj.get("category") or "").strip()
        if cat:
            return cat
        if proj.get("slug") == "factory":
            return "root"
        cpath = str(proj.get("canonical_path") or "")
        parts = Path(cpath).parts
        if "projects" in parts:
            idx = parts.index("projects")
            if idx + 1 < len(parts):
                return parts[idx + 1]
        return ""

    def _cmd_projects(self, token: str, admin_id: str) -> dict[str, Any]:
        projs = self._list_projects()
        cur = self._get_active_project(admin_id)
        active = [p for p in projs if p.get("status") == "active"]
        paused = [p for p in projs if p.get("status") == "paused"]

        lines = [f"📁 SoftwareFactory Projects (đang chọn: {cur})", "", "🟢 Active:"]
        for p in active:
            mark = " ← đang chọn" if p["slug"] == cur else ""
            cat = self._project_category(p)
            cat_str = f" ({cat})" if cat else ""
            lines.append(f"  • {p['slug']}{cat_str}{mark}")
        if paused:
            lines.append("")
            lines.append("⏸ Paused:")
            for p in paused[:12]:
                mark = " ← đang chọn" if p["slug"] == cur else ""
                cat = self._project_category(p)
                cat_str = f" ({cat})" if cat else ""
                lines.append(f"  • {p['slug']}{cat_str}{mark}")
        lines.append("\nBấm nút bên dưới hoặc gửi `/use <slug>` để chọn project làm việc mặc định.")

        buttons: list[list[dict[str, str]]] = []
        row: list[dict[str, str]] = []
        for p in active[:8]:
            slug = p["slug"]
            lbl = ("✓ " if slug == cur else "") + slug
            row.append({"text": lbl, "callback_data": f"cb:use:{slug}"})
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)
        self._send_text(token, admin_id, "\n".join(lines), reply_markup={"inline_keyboard": buttons} if buttons else None)
        return {"ok": True, "command": "/projects"}

    def _cmd_use(self, token: str, admin_id: str, arg_str: str) -> dict[str, Any]:
        slug = arg_str.strip().lstrip("@")
        if not slug:
            self._send_text(token, admin_id, f"Project mặc định hiện tại: {self._get_active_project(admin_id)}\nDùng `/use <project_slug>` để chuyển.")
            return {"ok": True, "command": "/use"}
        self.cp.ensure_initialized()
        proj = self.cp.db.get_project_by_slug(slug)
        if not proj:
            self._send_text(token, admin_id, f"❌ Không tìm thấy project `{slug}`. Gửi /projects để xem danh sách.")
            return {"ok": False, "command": "/use", "error": "unknown_project"}
        self._set_active_project(admin_id, slug)
        cat = self._project_category(proj)
        meta_bits = [x for x in (cat, str(proj.get("status") or "")) if x]
        self._send_text(
            token,
            admin_id,
            f"✅ Đã chuyển project mặc định sang `{slug}`" + (f" ({' · '.join(meta_bits)})" if meta_bits else "") + ".\n"
            "Mọi tin nhắn tiếp theo sẽ được gửi cho Agent của project này.",
        )
        return {"ok": True, "command": "/use", "project": slug}

    def _cmd_health(self, token: str, admin_id: str, arg_str: str) -> dict[str, Any]:
        target_slug = arg_str.strip().lstrip("@")
        self._send_typing(token, admin_id)
        try:
            manifest = factory_health.parse_factory_manifest(self.sf_root)
            mprojs = manifest.get("projects") or {}
            if target_slug and target_slug != "factory":
                self.cp.ensure_initialized()
                proj = self.cp.db.get_project_by_slug(target_slug)
                if not proj:
                    self._send_text(token, admin_id, f"❌ Không tìm thấy project `{target_slug}`.")
                    return {"ok": False, "command": "/health"}
                rep = factory_health.evaluate_project(
                    self.sf_root,
                    Path(proj["canonical_path"]),
                    manifest_projects=mprojs,
                    status_override=str(proj.get("status") or ""),
                    include_disk=False,
                )
                gates = rep.get("gates") or {}
                gate_str = " ".join(f"{g}:{'✅' if (info or {}).get('ok') else '⚠️'}" for g, info in gates.items())
                issues = rep.get("issues") or []
                lines = [
                    f"🩺 Health: {target_slug}",
                    f"• Score: {rep.get('health_score', '?')}/100 ({rep.get('health_status', '?')})",
                    f"• Gates: {gate_str}",
                    f"• Issues ({len(issues)}):",
                ]
                for iss in issues[:8]:
                    lines.append(f"  - [{iss.get('severity', 'info')}] {iss.get('msg', '')}")
                if not issues:
                    lines.append("  - Không có vấn đề nào.")
                self._send_text(token, admin_id, "\n".join(lines))
                return {"ok": True, "command": "/health", "project": target_slug}

            # Factory-wide summary across active projects
            active = [p for p in self._list_projects() if p.get("status") == "active" and p.get("slug") != "factory"]
            lines = ["🩺 SoftwareFactory Health Summary (Active Projects)", ""]
            for p in active[:10]:
                pdir = Path(p["canonical_path"])
                if not pdir.is_dir():
                    lines.append(f"• {p['slug']}: ❌ directory missing")
                    continue
                rep = factory_health.evaluate_project(
                    self.sf_root,
                    pdir,
                    manifest_projects=mprojs,
                    status_override="active",
                    include_disk=False,
                )
                gates = rep.get("gates") or {}
                g_ok = sum(1 for info in gates.values() if isinstance(info, dict) and info.get("ok"))
                lines.append(
                    f"• {p['slug']}: {rep.get('health_score', '?')}/100 ({rep.get('health_status', '?')}) "
                    f"· Gates {g_ok}/{len(gates)} · {len(rep.get('issues') or [])} issues"
                )
            lines.append("\nDùng `/health <project>` để xem chi tiết từng dự án.")
            self._send_text(token, admin_id, "\n".join(lines))
            return {"ok": True, "command": "/health"}
        except Exception as exc:
            self._send_text(token, admin_id, f"❌ Lỗi kiểm tra health: {exc}")
            return {"ok": False, "command": "/health", "error": str(exc)}

    def _cmd_runs(self, token: str, admin_id: str, arg_str: str) -> dict[str, Any]:
        self.cp.ensure_initialized()
        slug = arg_str.strip().lstrip("@")
        proj_id = None
        if slug:
            p = self.cp.db.get_project_by_slug(slug)
            proj_id = p["project_id"] if p else "__none__"
        live = self._active_runs_provider(slug) if self._active_runs_provider else []
        recent = self.cp.db.list_runs(project_id=proj_id, limit=8)

        lines = [f"⚙️ Runs & Jobs{f' ({slug})' if slug else ''}", ""]
        if live:
            lines.append(f"🔄 Đang chạy ({len(live)}):")
            for r in live[:6]:
                rid = r.get("id") or r.get("job_id") or ""
                lines.append(f"  • [{r.get('source', 'run')}] {rid} · {r.get('project_slug', '')} · {r.get('status', '')}")
            lines.append("")
        lines.append(f"🕘 Gần đây ({len(recent)}):")
        for r in recent:
            lines.append(
                f"  • {r['id']} · {r.get('execution_profile', '')} · {r.get('execution_status', '')}"
                + (f" · feat={r['feature_id']}" if r.get("feature_id") else "")
            )
        if not recent and not live:
            lines.append("  (Chưa có run nào)")
        self._send_text(token, admin_id, "\n".join(lines))
        return {"ok": True, "command": "/runs"}

    def _cmd_findings(self, token: str, admin_id: str, arg_str: str) -> dict[str, Any]:
        self.cp.ensure_initialized()
        slug = arg_str.strip().lstrip("@")
        proj_id = None
        if slug:
            p = self.cp.db.get_project_by_slug(slug)
            proj_id = p["project_id"] if p else "__none__"
        items = self.cp.gov.list_findings(project_id=proj_id, status="open", limit=12)
        if not items:
            self._send_text(token, admin_id, f"✅ Không có open finding nào{f' cho `{slug}`' if slug else ''}.")
            return {"ok": True, "command": "/findings", "count": 0}
        lines = [f"🔍 Open Findings ({len(items)}){f' · {slug}' if slug else ''}", ""]
        for f in items:
            sev = str(f.get("severity") or "info").upper()
            feat = f" · {f['feature_id']}" if f.get("feature_id") else ""
            lines.append(f"• [{sev}] {f.get('category', '')}{feat} (id: {f['id']})")
        self._send_text(token, admin_id, "\n".join(lines))
        return {"ok": True, "command": "/findings", "count": len(items)}

    def _cmd_approvals(self, token: str, admin_id: str) -> dict[str, Any]:
        self.cp.ensure_initialized()
        pending = self.cp.db.list_runs(execution_status="awaiting_approval", limit=10)
        if not pending:
            self._send_text(token, admin_id, "✅ Hiện không có bản sửa nào đang chờ duyệt (`awaiting_approval`).")
            return {"ok": True, "command": "/approvals", "count": 0}

        lines = [f"📝 Bản sửa đang chờ duyệt ({len(pending)}):", ""]
        buttons: list[list[dict[str, str]]] = []
        for r in pending[:5]:
            rid = str(r["id"])
            proj = self.cp.db.get_project_by_id(r["project_id"])
            pslug = proj["slug"] if proj else r["project_id"]
            feat = r.get("feature_id") or "-"
            hash8 = ""
            try:
                d_info = self.cp.approval.get_run_diff(rid)
                hash8 = str((d_info or {}).get("diff_hash") or "").strip()[:8]
            except Exception:
                hash8 = ""
            hash_hint = f" · hash: `{hash8}`\n  Duyệt: `/approve {rid} {hash8}`" if hash8 else ""
            lines.append(f"• {rid}\n  Project: {pslug} · Feature: {feat}{hash_hint}")
            short = rid[-12:]
            approve_cb = f"cb:approve:{rid}:{hash8}" if hash8 else f"cb:approve:{rid}"
            buttons.append([
                {"text": f"✅ Approve {short}" + (f" ({hash8})" if hash8 else ""), "callback_data": approve_cb},
                {"text": f"❌ Reject {short}", "callback_data": f"cb:reject:{rid}"},
            ])
        self._send_text(token, admin_id, "\n".join(lines), reply_markup={"inline_keyboard": buttons})
        return {"ok": True, "command": "/approvals", "count": len(pending)}

    def _cmd_decide_approval(self, token: str, admin_id: str, arg_str: str, *, approve: bool) -> dict[str, Any]:
        parts = arg_str.split()
        run_id = parts[0].strip() if parts else ""
        if not run_id:
            syntax = "`/approve <run_id> <hash8> [lý do]`" if approve else "`/reject <run_id> [lý do]`"
            self._send_text(token, admin_id, f"Cú pháp: {syntax}")
            return {"ok": False, "command": "/approve" if approve else "/reject"}
        supplied_hash = ""
        if approve:
            supplied_hash = parts[1].strip().lower() if len(parts) > 1 else ""
            reason = " ".join(parts[2:]).strip() if len(parts) > 2 else "Approved via Telegram Admin"
            if not supplied_hash or not re.fullmatch(r"[0-9a-f]{8,64}", supplied_hash):
                self._send_text(
                    token,
                    admin_id,
                    f"⚠️ Để chống duyệt nhầm diff cũ, bắt buộc xác nhận kèm mã hash hiện hành:\n"
                    f"`/approve {run_id} <hash8>`\n"
                    f"Gõ `/approvals` để xem `<hash8>` mới nhất.",
                )
                return {"ok": False, "command": "/approve", "error": "missing_or_invalid_hash8"}
        else:
            reason = " ".join(parts[1:]).strip() if len(parts) > 1 else "Rejected via Telegram Admin"
        self.cp.ensure_initialized()
        try:
            expected_hash = None
            if approve:
                diff_info = self.cp.approval.get_run_diff(run_id)
                actual_hash = str((diff_info or {}).get("diff_hash") or "").strip().lower()
                if not actual_hash:
                    self._send_text(token, admin_id, f"❌ Không lấy được diff_hash hiện hành cho `{run_id}`.")
                    return {"ok": False, "command": "/approve", "error": "missing_diff_hash"}
                actual_prefix = actual_hash[: len(supplied_hash)]
                if not hmac.compare_digest(supplied_hash, actual_prefix):
                    self._send_text(
                        token,
                        admin_id,
                        f"⚠️ Từ chối duyệt `{run_id}`: mã hash `{supplied_hash}` KHÔNG KHỚP với diff hiện tại (`{actual_hash[:8]}`).\n"
                        f"Bản diff đã thay đổi sau thông báo trước — hãy kiểm tra lại rồi dùng `/approve {run_id} {actual_hash[:8]}`.",
                    )
                    return {"ok": False, "command": "/approve", "error": "diff_hash_mismatch"}
                expected_hash = actual_hash
            res = self.cp.approval.decide_approval(
                run_id=run_id,
                action="approve_merge" if approve else "reject",
                actor=f"telegram_admin:{admin_id}",
                expected_diff_hash=expected_hash,
                reason=reason,
                post_merge_test_command=None,
            )
            icon = "✅" if approve else "🚫"
            self._send_text(
                token,
                admin_id,
                f"{icon} Đã {'duyệt & merge' if approve else 'từ chối'} run `{run_id}`.\n"
                f"Trạng thái mới: {res.get('execution_status') or res.get('status') or 'updated'}",
            )
            return {"ok": True, "command": "/approve" if approve else "/reject", "run_id": run_id}
        except (ApprovalStaleError, DirtyRepoError, MergeConflictError, ValueError, FileNotFoundError, StorageGuardError) as exc:
            self._send_text(token, admin_id, f"❌ Không thể xử lý approval cho `{run_id}`: {exc}")
            return {"ok": False, "error": str(exc)}

    def _cmd_maintain(self, token: str, admin_id: str, arg_str: str) -> dict[str, Any]:
        slug = arg_str.strip().lstrip("@") or None
        self._send_text(token, admin_id, f"⏳ Đang chạy chu kỳ observe & maintenance{f' cho `{slug}`' if slug else ' toàn factory'}...")

        def _worker() -> None:
            try:
                self.cp.ensure_initialized()
                rep = self.cp.routines.run_maintenance_cycle(
                    project_slug=slug,
                    include_retention=True,
                    attempt_proactive_repair=False,
                    force=False,
                )
                if rep.get("deferred"):
                    self._send_text(token, admin_id, f"⏸ Maintenance tạm hoãn do tài nguyên: {rep.get('reason', '')}")
                    return
                projs = rep.get("projects") or []
                lines = [f"✅ Hoàn tất maintenance ({len(projs)} project):"]
                for pr in projs[:10]:
                    obs = pr.get("observe") or {}
                    lines.append(
                        f"• {pr.get('project_slug')}: score={obs.get('health_score', '?')} · "
                        f"new findings={obs.get('findings_created', 0)} · dedup={obs.get('findings_deduplicated', 0)}"
                    )
                self._send_text(token, admin_id, "\n".join(lines))
            except Exception as exc:
                self._send_text(token, admin_id, f"❌ Lỗi chạy maintenance: {exc}")

        threading.Thread(target=_worker, daemon=True, name="SFTelegramMaintain").start()
        return {"ok": True, "command": "/maintain", "async": True}

    def _cmd_review(self, token: str, admin_id: str, arg_str: str) -> dict[str, Any]:
        parts = arg_str.split(None, 2)
        if len(parts) < 2:
            self._send_text(token, admin_id, "Cú pháp: `/review <project> <feature_id> [hướng dẫn thêm]`")
            return {"ok": False, "command": "/review"}
        slug, feat_id = parts[0].lstrip("@"), parts[1]
        instructions = parts[2] if len(parts) > 2 else ""
        try:
            res = self.cp.start_feature_review(
                slug,
                feat_id,
                {"custom_instructions": instructions, "origin_surface": "telegram"},
            )
            self._send_text(
                token,
                admin_id,
                f"🔍 Đã giao Agent Review:\n• Project: {slug}\n• Feature: {feat_id}\n• Run ID: {res['run_id']}\n"
                "Agent sẽ báo kết quả khi hoàn tất.",
            )
            return {"ok": True, "command": "/review", "run_id": res["run_id"]}
        except Exception as exc:
            self._send_text(token, admin_id, f"❌ Không thể khởi chạy review: {exc}")
            return {"ok": False, "command": "/review", "error": str(exc)}

    def _cmd_fix(self, token: str, admin_id: str, arg_str: str) -> dict[str, Any]:
        parts = arg_str.split(None, 2)
        if len(parts) < 3:
            self._send_text(token, admin_id, "Cú pháp: `/fix <project> <feature_id> <mô tả yêu cầu sửa>`")
            return {"ok": False, "command": "/fix"}
        slug, feat_id, instructions = parts[0].lstrip("@"), parts[1], parts[2]
        try:
            res = self.cp.start_feature_fix(
                slug,
                feat_id,
                {"instructions": instructions, "origin_surface": "telegram"},
            )
            self._send_text(
                token,
                admin_id,
                f"🛠 Đã giao Agent Fix (isolated worktree):\n• Project: {slug}\n• Feature: {feat_id}\n• Run ID: {res['run_id']}\n"
                "Sẽ tự động báo kèm nút Approve/Reject khi verify xong.",
            )
            return {"ok": True, "command": "/fix", "run_id": res["run_id"]}
        except Exception as exc:
            self._send_text(token, admin_id, f"❌ Không thể khởi chạy fix: {exc}")
            return {"ok": False, "command": "/fix", "error": str(exc)}

    def _cmd_cancel(self, token: str, admin_id: str, arg_str: str) -> dict[str, Any]:
        target_id = arg_str.strip()
        if not target_id:
            self._send_text(token, admin_id, "Cú pháp: `/cancel <run_id_hoặc_job_id>`")
            return {"ok": False, "command": "/cancel"}
        try:
            if self._cancel_run_handler is not None:
                res = self._cancel_run_handler(target_id)
                if res:
                    self._send_text(token, admin_id, f"🛑 Đã gửi lệnh huỷ `{target_id}` ({res.get('source', 'run')}).")
                    return {"ok": True, "command": "/cancel", "id": target_id}
            self.cp.ensure_initialized()
            self.cp.run_manager.cancel_run(target_id)
            self._send_text(token, admin_id, f"🛑 Đã huỷ run `{target_id}`.")
            return {"ok": True, "command": "/cancel", "id": target_id}
        except Exception as exc:
            self._send_text(token, admin_id, f"❌ Không tìm thấy hoặc không huỷ được `{target_id}`: {exc}")
            return {"ok": False, "command": "/cancel", "error": str(exc)}

    def _cmd_task(self, token: str, admin_id: str, raw_prompt: str) -> dict[str, Any]:
        prompt = raw_prompt.strip()
        if not prompt:
            self._send_text(
                token,
                admin_id,
                "💬 Nhập nội dung nhiệm vụ, ví dụ:\n`/task Kiểm tra tình trạng các dự án đang active`\nhoặc:\n`/task @feedcontrolbot Tóm tắt trạng thái crawl gần nhất`",
            )
            return {"ok": False, "command": "/task"}

        target_proj = self._get_active_project(admin_id)
        # Optional inline @project_slug prefix
        m_proj = re.match(r"^@([a-zA-Z0-9_-]+)\s+(.+)$", prompt, flags=re.DOTALL)
        if m_proj:
            cand_slug = m_proj.group(1)
            self.cp.ensure_initialized()
            if self.cp.db.get_project_by_slug(cand_slug):
                target_proj = cand_slug
                prompt = m_proj.group(2).strip()

        try:
            conv_id = self._get_or_create_conversation(admin_id, target_proj)
        except Exception as exc:
            self._send_text(token, admin_id, f"❌ Không thể mở phiên hội thoại cho `{target_proj}`: {exc}")
            return {"ok": False, "command": "/task", "error": str(exc)}

        self._send_typing(token, admin_id)

        if self._chat_dispatcher is not None:
            try:
                def _on_done(job_result: dict[str, Any]) -> None:
                    status = str(job_result.get("status") or "")
                    if status == "completed":
                        res_obj = job_result.get("result") or {}
                        agent_msg = res_obj.get("agent_message") or {}
                        reply_txt = str(agent_msg.get("content") or job_result.get("stream_text") or "").strip()
                        if not reply_txt:
                            reply_txt = "✅ Nhiệm vụ đã hoàn tất (xem chi tiết trên SoftwareFactory Dashboard)."
                        header = f"🤖 [{target_proj}] Kết quả nhiệm vụ:"
                        self._send_text(token, admin_id, f"{header}\n\n{reply_txt}")
                    elif status == "cancelled":
                        self._send_text(token, admin_id, f"🛑 Nhiệm vụ `{job_result.get('job_id', '')}` trên `{target_proj}` đã được huỷ.")
                    else:
                        err = str(job_result.get("error") or "Unknown error")
                        self._send_text(token, admin_id, f"❌ Nhiệm vụ trên `{target_proj}` gặp lỗi:\n{err}")

                job = self._chat_dispatcher(
                    conversation_id=conv_id,
                    content=prompt,
                    project_slug=target_proj,
                    on_complete=_on_done,
                )
                jid = str(job.get("job_id") or "")
                adapter = str(job.get("adapter_id") or "auto")
                self._send_text(
                    token,
                    admin_id,
                    f"⏳ Đã tiếp nhận nhiệm vụ cho `{target_proj}`\n"
                    f"• Job ID: {jid}\n"
                    f"• Adapter: {adapter}\n"
                    "Agent đang xử lý và sẽ gửi kết quả lại ngay khi xong.",
                )
                return {"ok": True, "command": "/task", "project": target_proj, "conversation_id": conv_id, "job_id": jid}
            except Exception as exc:
                self._send_text(token, admin_id, f"❌ Không thể giao nhiệm vụ: {exc}")
                return {"ok": False, "command": "/task", "error": str(exc)}

        # Fallback: direct Control Plane chat_service execution (used in standalone/unit tests)
        try:
            res = self.cp.chat.send_message(conversation_id=conv_id, content=prompt, mode="auto")
            agent_msg = (res.get("agent_message") or {}).get("content") or "Đã tiếp nhận nhiệm vụ."
            self._send_text(token, admin_id, f"🤖 [{target_proj}]\n\n{agent_msg}")
            return {"ok": True, "command": "/task", "project": target_proj, "conversation_id": conv_id}
        except Exception as exc:
            self._send_text(token, admin_id, f"❌ Lỗi xử lý nhiệm vụ: {exc}")
            return {"ok": False, "command": "/task", "error": str(exc)}


def _cli_main() -> int:
    """Standalone runner: `python3 -m control_plane.telegram_agent`."""
    from .runtime import ControlPlaneRuntime

    rt = ControlPlaneRuntime(sf_root=SF_ROOT)
    rt.ensure_initialized()
    agent = SoftwareFactoryTelegramAgent(rt, sf_root=SF_ROOT)
    st = agent.status()
    if not st.get("configured"):
        print(json.dumps({"ok": False, "error": "SoftwareFactory Telegram Agent chưa được cấu hình.", "status": st}, ensure_ascii=False, indent=2))
        return 1
    print(f"🤖 Starting SoftwareFactory Telegram Agent ({st.get('bot_username') or st.get('profile_id')})...")
    agent.start(announce=True)
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        print("\n👋 Stopping SoftwareFactory Telegram Agent...")
    finally:
        agent.stop()
        rt.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(_cli_main())
