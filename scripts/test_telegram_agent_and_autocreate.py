#!/usr/bin/env python3
"""Unit & integration tests for Telegram MTProto OTP/BotFather auto-creation flow
and the SoftwareFactory Telegram Agent (notifications + admin task dispatch)."""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
if str(SF_ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "dashboard"))
if str(SF_ROOT / "dashboard" / "mcp_servers") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "dashboard" / "mcp_servers"))
if str(SF_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "scripts"))

import server as dash_server  # noqa: E402
import telegram_mtproto_mcp as tg_mcp  # noqa: E402
import tool_connectors as tc  # noqa: E402
from control_plane.routines import TelegramExceptionNotifier  # noqa: E402
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402
from control_plane.storage_guard import StorageGuard, StorageGuardConfig  # noqa: E402
from control_plane.telegram_agent import SoftwareFactoryTelegramAgent, _split_telegram_chunks  # noqa: E402


class _FakeBotFatherClient:
    """Deterministic in-memory mock of Pyrogram Client talking to @BotFather."""

    def __init__(self, *, user_id: int = 5006934207, is_bot: bool = False, taken_usernames: set[str] | None = None, fail_name: bool = False) -> None:
        self.user_id = user_id
        self.is_bot = is_bot
        self.taken_usernames = {u.lower() for u in (taken_usernames or set())}
        self.fail_name = fail_name
        self.sent_log: list[tuple[str, str]] = []
        self._msg_id = 100
        self._history: list[Any] = []
        self._state = "idle"
        self.issued_token = "777123456:AAHfake_TestToken_For_SoftwareFactory_Agent_12345"

    async def get_me(self):
        return SimpleNamespace(
            id=self.user_id,
            username="paduc_admin",
            first_name="Duc",
            last_name="",
            is_bot=self.is_bot,
            phone_number="+84900000000",
        )

    async def send_message(self, chat_id: str, text: str):
        self.sent_log.append((str(chat_id), str(text)))
        self._msg_id += 1
        sent = SimpleNamespace(
            id=self._msg_id,
            text=text,
            from_user=SimpleNamespace(is_bot=False, id=self.user_id),
        )
        if str(chat_id) == "BotFather":
            self._history.insert(0, sent)
            reply_text = self._botfather_reply(text)
            self._msg_id += 1
            reply = SimpleNamespace(
                id=self._msg_id,
                text=reply_text,
                from_user=SimpleNamespace(is_bot=True, id=93372553),
            )
            self._history.insert(0, reply)
        return sent

    def _botfather_reply(self, text: str) -> str:
        t = text.strip()
        if t == "/cancel":
            prev = self._state
            self._state = "idle"
            return "The command has been cancelled." if prev != "idle" else "No active command to cancel."
        if t == "/newbot":
            self._state = "await_name"
            return "Alright, a new bot. How are we going to call it? Please choose a name for your bot."
        if self._state == "await_name":
            if self.fail_name:
                return "Sorry, that name is invalid."
            self._state = "await_username"
            return "Good. Now let's choose a username for your bot. It must end in `bot`."
        if self._state == "await_username":
            if t.lower() in self.taken_usernames:
                return "Sorry, this username is already taken. Please try something different."
            self._state = "idle"
            return (
                f"Done! Congratulations on your new bot. You will find it at t.me/{t}.\n"
                f"Use this token to access the HTTP API:\n{self.issued_token}\n"
                "Keep your token secure."
            )
        return "Unrecognized command."

    async def get_chat_history(self, chat_id: str, limit: int = 5):
        for m in self._history[:limit]:
            yield m


def _dispatch_handler(handler_cls, method: str, path: str, *, headers: dict[str, str] | None = None, body: str = "") -> tuple[int, dict[str, str], bytes]:
    raw_body = body.encode("utf-8")
    req_headers = {"Host": "127.0.0.1:3456"}
    if raw_body:
        req_headers["Content-Length"] = str(len(raw_body))
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)

    out_buf = io.BytesIO()

    class _MockHandler(handler_cls):
        def __init__(self):
            self.path = path
            self.command = method
            self.headers = req_headers
            self.rfile = io.BytesIO(raw_body)
            self.wfile = out_buf
            self._resp_status = 200
            self._resp_headers: dict[str, str] = {}
            self.client_address = ("127.0.0.1", 55555)
            self.request_version = "HTTP/1.1"
            self.server = SimpleNamespace()

        def send_response(self, code, message=None):
            self._resp_status = int(code)

        def send_header(self, keyword, value):
            self._resp_headers[keyword] = value

        def end_headers(self):
            pass

        def log_message(self, format, *args):
            pass

    h = _MockHandler()
    if method == "GET":
        h.do_GET()
    elif method == "POST":
        h.do_POST()
    return h._resp_status, h._resp_headers, out_buf.getvalue()


class TestTelegramAutoCreateAndAgent(unittest.TestCase):
    def setUp(self) -> None:
        wd_tmp = Path("/Volumes/WD_BLACK/System/Temp")
        base_tmp = wd_tmp if wd_tmp.is_dir() else None
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="sf-tg-agent-test-", dir=str(base_tmp) if base_tmp else None))
        self.cfg_path = self.tmp_dir / "tool-connectors-config.json"
        self.state_dir = self.tmp_dir / "cp-state"
        self.state_dir.mkdir(parents=True, exist_ok=True)

        self._orig_tc_cfg = tc.CONFIG_PATH
        self._orig_mcp_cfg = tg_mcp.CONFIG_PATH
        tc.CONFIG_PATH = self.cfg_path
        tg_mcp.CONFIG_PATH = self.cfg_path
        tc.invalidate_connectors_cache()

        # Seed existing feedcontrolbot bot & bot_mtproto profiles (mirroring real workspace state)
        tc.save_connector_profile({
            "connector_id": "telegram_bot",
            "profile_id": "feedcontrolbot",
            "label": "FeedControlBot",
            "account_type": "bot",
            "identity": "@Controllfeed_bot",
            "scope": "projects",
            "projects": ["feedcontrolbot"],
            "env_overrides": {
                "TELEGRAM_BOT_TOKEN": "8837426041:AAFexisting_feed_token_never_hijack_12345",
                "TELEGRAM_CHAT_ID": "-1003650753444",
                "TELEGRAM_ALLOW_WRITE": "false",
            },
        })
        tc.save_connector_profile({
            "connector_id": "telegram_mtproto",
            "profile_id": "feedcontrolbot-mtproto",
            "label": "FeedControlBot (MTProto)",
            "account_type": "bot_mtproto",
            "identity": "@Controllfeed_bot",
            "scope": "global",
            "env_overrides": {
                "TELEGRAM_API_ID": "39258125",
                "TELEGRAM_API_HASH": "test_api_hash_value_12345",
                "TELEGRAM_SESSION_FILE": "/tmp/fake_bot.session",
                "TELEGRAM_ALLOW_WRITE": "false",
            },
        })

    def tearDown(self) -> None:
        tc.CONFIG_PATH = self._orig_tc_cfg
        tg_mcp.CONFIG_PATH = self._orig_mcp_cfg
        tc.invalidate_connectors_cache()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_01_otp_create_new_user_preserves_existing_bot_profile(self) -> None:
        """Creating a new User Account via OTP must borrow API_ID/HASH without clobbering feedcontrolbot-mtproto."""
        def _fake_helper(mode: str, payload: dict, timeout: float = 25.0) -> dict:
            if mode == "start":
                return {"ok": True, "phone_code_hash": "hash_abc_123", "code_type": "APP"}
            return {
                "ok": True,
                "session_string": "1BQANOTE_FAKE_USER_SESSION_STRING",
                "user": {"id": 5006934207, "username": "paduc_admin", "first_name": "Duc", "last_name": "", "is_bot": False},
            }

        with mock.patch.object(tc, "_run_tg_auth_helper", side_effect=_fake_helper):
            s1 = tc.start_telegram_mtproto_auth({
                "phone_number": "+84901234567",
                "profile_id": "__new_user__",
                "create_new": True,
                "label": "Telegram Admin User",
                "allow_write": True,
            })
            self.assertTrue(s1["ok"], s1)
            self.assertNotEqual(s1["profile_id"], "feedcontrolbot-mtproto")

            s2 = tc.verify_telegram_mtproto_auth({
                "auth_flow_id": s1["auth_flow_id"],
                "code": "12345",
                "allow_write": True,
            })
            self.assertTrue(s2["ok"], s2)
            self.assertEqual(s2["admin_user_id"], "5006934207")
            self.assertTrue(s2["allow_write"])

        raw_cfg = tc._load_config()
        profs = raw_cfg["connectors"]["telegram_mtproto"]["profiles"]
        ids = {p["id"]: p for p in profs}
        # Existing bot profile must be preserved untouched!
        self.assertIn("feedcontrolbot-mtproto", ids)
        self.assertEqual(ids["feedcontrolbot-mtproto"]["account_type"], "bot_mtproto")
        # New user profile must exist with session_string, no stale session_file, and write enabled
        user_p = ids[s2["profile_id"]]
        self.assertEqual(user_p["account_type"], "user")
        self.assertEqual(user_p["env_overrides"]["TELEGRAM_USER_ID"], "5006934207")
        self.assertEqual(user_p["env_overrides"]["TELEGRAM_ALLOW_WRITE"], "true")
        self.assertNotIn("TELEGRAM_SESSION_FILE", user_p["env_overrides"])

        # Preflight must now report ready_for_botfather=True
        pf = tc.get_telegram_auto_create_preflight()
        self.assertTrue(pf["ready_for_botfather"], pf)

    def test_02_botfather_autocreate_username_fallback_and_bootstrap(self) -> None:
        """Auto-creation retries taken usernames cleanly, runs Bot API setup, sends /start DM, and redacts token."""
        tc.save_connector_profile({
            "connector_id": "telegram_mtproto",
            "profile_id": "admin-user",
            "label": "Admin User",
            "account_type": "user",
            "identity": "@paduc_admin",
            "admin_user_id": "5006934207",
            "set_default": True,
            "env_overrides": {
                "TELEGRAM_API_ID": "39258125",
                "TELEGRAM_API_HASH": "test_api_hash_value_12345",
                "TELEGRAM_SESSION_STRING": "1BQ_FAKE_USER_SESSION",
                "TELEGRAM_USER_ID": "5006934207",
                "TELEGRAM_ALLOW_WRITE": "true",
            },
        })

        fake_client = _FakeBotFatherClient(taken_usernames={"sf_factory_agent_bot"})
        bot_api_calls: list[tuple[str, dict | None]] = []

        def _fake_bot_api(token: str, method: str, params=None, timeout=10.0) -> dict:
            bot_api_calls.append((method, params))
            if method == "getMe":
                return {"ok": True, "result": {"id": 900112233, "username": "paduc_sf_agent_bot", "is_bot": True, "first_name": "SoftwareFactory Agent"}}
            return {"ok": True, "result": True}

        async def _fake_with_pyro(env_map, coro_fn, *, allow_retry=True):
            return await coro_fn(fake_client)

        with mock.patch.object(tg_mcp, "_with_pyrogram", side_effect=_fake_with_pyro), \
             mock.patch.object(tg_mcp, "_bot_api_call", side_effect=_fake_bot_api):
            res = asyncio.run(tg_mcp._tool_create_bot_via_botfather({
                "name": "SoftwareFactory Agent",
                "username": "sf_factory_agent_bot",
                "fallback_usernames": ["paduc_sf_agent_bot"],
                "role": "factory_agent",
                "bot_profile_id": "softwarefactory_agent",
                "description": tc.FACTORY_AGENT_DEFAULT_DESCRIPTION,
                "short_description": tc.FACTORY_AGENT_DEFAULT_ABOUT,
                "commands": tc.FACTORY_AGENT_DEFAULT_COMMANDS,
                "allow_write": True,
                "start_bot_dm": True,
            }))

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["bot_username"], "@paduc_sf_agent_bot")
        self.assertEqual(res["admin_user_id"], "5006934207")
        self.assertTrue(res["dm_bootstrapped"])
        self.assertEqual(res["attempted_usernames"], ["sf_factory_agent_bot", "paduc_sf_agent_bot"])
        # Raw token must NEVER appear in tool output
        self.assertNotIn(fake_client.issued_token, json.dumps(res))
        # /cancel preceded /newbot, and /start was sent to new bot
        self.assertEqual(fake_client.sent_log[0], ("BotFather", "/cancel"))
        self.assertEqual(fake_client.sent_log[1], ("BotFather", "/newbot"))
        self.assertIn(("paduc_sf_agent_bot", "/start"), fake_client.sent_log)
        # Bot API setup calls succeeded
        called_methods = [m for m, _ in bot_api_calls]
        self.assertIn("getMe", called_methods)
        self.assertIn("setMyDescription", called_methods)
        self.assertIn("setMyShortDescription", called_methods)
        self.assertIn("setMyCommands", called_methods)

        # Factory agent config resolver must pick the new dedicated bot (NOT feedcontrolbot)
        fcfg = tc.resolve_factory_telegram_agent_config()
        self.assertTrue(fcfg["configured"])
        self.assertEqual(fcfg["profile_id"], "softwarefactory_agent")
        self.assertEqual(fcfg["username"], "@paduc_sf_agent_bot")
        self.assertIn("5006934207", fcfg["admin_ids"])

    def test_03_botfather_error_cleans_up_dialog_with_cancel(self) -> None:
        """If @BotFather rejects a bot name mid-dialog, /cancel must be sent so BotFather isn't left stuck."""
        tc.save_connector_profile({
            "connector_id": "telegram_mtproto",
            "profile_id": "admin-user",
            "label": "Admin User",
            "account_type": "user",
            "set_default": True,
            "env_overrides": {
                "TELEGRAM_API_ID": "39258125",
                "TELEGRAM_API_HASH": "test_api_hash_value_12345",
                "TELEGRAM_SESSION_STRING": "1BQ_FAKE_USER_SESSION",
                "TELEGRAM_ALLOW_WRITE": "true",
            },
        })
        fake_client = _FakeBotFatherClient(fail_name=True)

        async def _fake_with_pyro(env_map, coro_fn, *, allow_retry=True):
            return await coro_fn(fake_client)

        with mock.patch.object(tg_mcp, "_with_pyrogram", side_effect=_fake_with_pyro):
            res = asyncio.run(tg_mcp._tool_create_bot_via_botfather({
                "name": "Invalid Name",
                "username": "sf_test_err_bot",
            }))

        self.assertFalse(res["ok"])
        self.assertEqual(fake_client.sent_log[-1], ("BotFather", "/cancel"))
        self.assertEqual(fake_client._state, "idle")

    def test_04_register_by_token_and_dynamic_exception_notifier(self) -> None:
        """Registering via BotFather token wires factory_agent profile and enables TelegramExceptionNotifier dynamically."""
        # Before registering, factory agent config must NOT hijack feedcontrolbot!
        before = tc.resolve_factory_telegram_agent_config()
        self.assertFalse(before["configured"])

        token = "999888777:AAHtest_factory_agent_token_1234567890"
        with mock.patch.object(
            tc,
            "_probe_telegram_bot_token",
            return_value=("pass", "Bot OK", "", {"identity": "@sf_agent_test_bot", "bot_id": 999888777}),
        ), mock.patch("urllib.request.urlopen") as m_open:
            cm = mock.MagicMock()
            cm.__enter__.return_value.read.return_value = b'{"ok": true, "result": true}'
            m_open.return_value = cm
            reg = tc.register_factory_telegram_bot_by_token({
                "bot_token": token,
                "admin_chat_id": "5006934207",
            })

        self.assertTrue(reg["ok"], reg)
        self.assertEqual(reg["bot_username"], "@sf_agent_test_bot")
        self.assertEqual(reg["admin_ids"], ["5006934207"])

        # Dynamic TelegramExceptionNotifier resolves token/chat_id automatically without env vars!
        posted: list[tuple[str, dict]] = []
        with mock.patch.dict(os.environ, {"SF_TELEGRAM_BOT_TOKEN": "", "SF_TELEGRAM_CHAT_ID": ""}, clear=False):
            notifier = TelegramExceptionNotifier(
                http_post=lambda url, payload: (posted.append((url, payload)), {"ok": True})[1],
                cooldown_seconds=0,
            )
            self.assertTrue(notifier.configured)
            r = notifier.notify_exception(
                category="awaiting_approval",
                project_slug="feedcontrolbot",
                feature_id="runner.warehouse",
                run_id="run_test_1",
                title="Verified fix awaiting approval",
                details="diff_hash=abcdef",
                reply_markup={"inline_keyboard": [[{"text": "Approve", "callback_data": "cb:approve:run_test_1"}]]},
            )
            self.assertTrue(r["sent"], r)
            self.assertEqual(len(posted), 1)
            self.assertIn(token, posted[0][0])
            self.assertEqual(posted[0][1]["chat_id"], "5006934207")
            self.assertIn("reply_markup", posted[0][1])

            # Explicit empty credentials still stay unconfigured (backward compatibility!)
            off_notifier = TelegramExceptionNotifier(bot_token="", chat_id="")
            self.assertFalse(off_notifier.configured)

    def test_05_telegram_agent_admin_guard_commands_and_task_dispatch(self) -> None:
        """SoftwareFactoryTelegramAgent enforces strict admin-only private DM, runs Control Plane commands & dispatches tasks."""
        guard = StorageGuard(
            StorageGuardConfig(
                state_dir=self.state_dir,
                runs_log_dir=self.tmp_dir / "logs",
                review_snapshots_dir=self.tmp_dir / "snaps",
                worktrees_dir=self.tmp_dir / "wt",
            )
        )
        cp = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=guard, use_sandbox=False)
        cp.ensure_initialized()

        sent_calls: list[tuple[str, dict | None]] = []
        dispatched_tasks: list[dict] = []

        def _fake_http(token: str, method: str, params=None, timeout=15.0) -> dict:
            sent_calls.append((method, params))
            return {"ok": True, "result": {"message_id": len(sent_calls)}}

        def _fake_dispatcher(*, conversation_id: str, content: str, project_slug: str, on_complete=None) -> dict:
            dispatched_tasks.append({"conversation_id": conversation_id, "content": content, "project_slug": project_slug})
            if on_complete:
                on_complete({
                    "job_id": "chatjob-test123",
                    "status": "completed",
                    "result": {"agent_message": {"content": f"Đã xử lý xong nhiệm vụ cho {project_slug}: {content}"}},
                })
            return {"job_id": "chatjob-test123", "adapter_id": "agy_local", "status": "running"}

        test_cfg = {
            "configured": True,
            "enabled": True,
            "source": "test",
            "profile_id": "softwarefactory_agent",
            "label": "SoftwareFactory Agent",
            "username": "@sf_agent_test_bot",
            "bot_token": "999111222:AAHsecret_bot_token_never_echo_1234567890",
            "chat_id": "5006934207",
            "admin_ids": ["5006934207"],
            "allow_write": True,
        }

        try:
            agent = SoftwareFactoryTelegramAgent(
                cp,
                sf_root=SF_ROOT,
                config_provider=lambda: test_cfg,
                http_call=_fake_http,
                chat_dispatcher=_fake_dispatcher,
                state_path=self.state_dir / "telegram-agent-state.json",
            )

            # 1) Unauthorized user must be silently ignored
            r_unauth = agent.handle_update({
                "update_id": 1,
                "message": {"chat": {"id": 111222333, "type": "private"}, "from": {"id": 111222333}, "text": "/status"},
            })
            self.assertTrue(r_unauth.get("ignored"))
            self.assertEqual(len(sent_calls), 0)

            # 2) Group chat (even from admin!) must be ignored
            r_group = agent.handle_update({
                "update_id": 2,
                "message": {"chat": {"id": -100123456, "type": "supergroup"}, "from": {"id": 5006934207}, "text": "/status"},
            })
            self.assertTrue(r_group.get("ignored"))
            self.assertEqual(len(sent_calls), 0)

            # 3) Authorized admin /start & /status & /projects & /use
            r_start = agent.handle_update({
                "update_id": 3,
                "message": {"chat": {"id": 5006934207, "type": "private"}, "from": {"id": 5006934207}, "text": "/start"},
            })
            self.assertTrue(r_start["ok"])
            self.assertIn("5006934207", sent_calls[-1][1]["text"])

            r_status = agent.handle_update({
                "update_id": 4,
                "message": {"chat": {"id": 5006934207, "type": "private"}, "from": {"id": 5006934207}, "text": "/status"},
            })
            self.assertTrue(r_status["ok"], r_status)
            self.assertIn("WD_BLACK free", sent_calls[-1][1]["text"])

            for idx, cmd_txt in enumerate(("/projects", "/health", "/runs", "/findings", "/approvals"), start=10):
                rc = agent.handle_update({
                    "update_id": idx,
                    "message": {"chat": {"id": 5006934207, "type": "private"}, "from": {"id": 5006934207}, "text": cmd_txt},
                })
                self.assertTrue(rc["ok"], f"{cmd_txt} failed: {rc}")

            r_use = agent.handle_update({
                "update_id": 5,
                "message": {"chat": {"id": 5006934207, "type": "private"}, "from": {"id": 5006934207}, "text": "/use feedcontrolbot"},
            })
            self.assertTrue(r_use["ok"])
            self.assertEqual(agent._get_active_project("5006934207"), "feedcontrolbot")

            # 4) Plain text task assignment routes to active project, creates persistent conversation, and returns result
            r_task = agent.handle_update({
                "update_id": 6,
                "message": {
                    "chat": {"id": 5006934207, "type": "private"},
                    "from": {"id": 5006934207},
                    "text": "Kiểm tra tình trạng crawler hôm nay",
                },
            })
            self.assertTrue(r_task["ok"], r_task)
            self.assertEqual(len(dispatched_tasks), 1)
            self.assertEqual(dispatched_tasks[0]["project_slug"], "feedcontrolbot")
            all_sent_text = "\n".join(str((p or {}).get("text") or "") for m, p in sent_calls if m == "sendMessage")
            self.assertIn("Đã xử lý xong nhiệm vụ cho feedcontrolbot", all_sent_text)
            self.assertNotIn(test_cfg["bot_token"], all_sent_text)

            # 5) Callback query switches project via inline button
            r_cb = agent.handle_update({
                "update_id": 7,
                "callback_query": {
                    "id": "cbq_1",
                    "from": {"id": 5006934207},
                    "message": {"chat": {"id": 5006934207, "type": "private"}},
                    "data": "cb:use:factory",
                },
            })
            self.assertTrue(r_cb["ok"])
            self.assertEqual(agent._get_active_project("5006934207"), "factory")

            # 6) Long message chunking + secret redaction
            long_msg = ("Line of detailed status report with secret 999111222:AAHsecret_bot_token_never_echo_1234567890\n" * 160)
            before_cnt = len(sent_calls)
            agent.send_notification(long_msg)
            recent_texts = [str((p or {}).get("text") or "") for m, p in sent_calls[before_cnt:] if m == "sendMessage"]
            self.assertGreater(len(recent_texts), 1)
            for txt in recent_texts:
                self.assertLessEqual(len(txt), 3850)
                self.assertNotIn("AAHsecret_bot_token_never_echo", txt)
                self.assertIn("[REDACTED_TOKEN]", txt)
        finally:
            cp.shutdown()

    def test_06_dashboard_http_routes_for_telegram_agent(self) -> None:
        """Verify GET /api/telegram-agent/status and POST /api/tools/telegram/bot/create preflight guard."""
        csrf = {"X-SF-Requested-With": "SoftwareFactory"}
        with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")), \
             mock.patch.dict(os.environ, {"SF_TELEGRAM_ADMIN_IDS": "5006934207"}, clear=False):
            st1, _, raw1 = _dispatch_handler(dash_server.DashboardHandler, "GET", "/api/telegram-agent/status")
            self.assertEqual(st1, 200)
            d1 = json.loads(raw1.decode("utf-8"))
            self.assertTrue(d1["ok"])
            self.assertIn("preflight", d1)
            self.assertFalse(d1["preflight"]["ready_for_botfather"])
            self.assertTrue(d1["preflight"]["has_only_bot_session"])
            self.assertIn("5006934207", d1["preflight"]["detected_admin_ids"])

            # Attempting bot create with only a bot MTProto session must fail cleanly with actionable blocker
            st2, _, raw2 = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                "/api/tools/telegram/bot/create",
                headers=csrf,
                body=json.dumps({"bootstrap_factory_agent": True}),
            )
            self.assertEqual(st2, 400)
            d2 = json.loads(raw2.decode("utf-8"))
            self.assertFalse(d2["ok"])
            self.assertIn("Bot session", d2["error"])

    def test_importing_telegram_helpers_does_not_allocate_event_loops(self) -> None:
        import runpy

        for name in ("telegram_mtproto_mcp.py", "telegram_auth_helper.py"):
            with self.subTest(name=name), mock.patch.object(asyncio, "get_event_loop", side_effect=RuntimeError), \
                    mock.patch.object(asyncio, "new_event_loop") as new_loop, mock.patch.object(asyncio, "set_event_loop"):
                runpy.run_path(str(SF_ROOT / "dashboard" / "mcp_servers" / name))
                new_loop.assert_not_called()

    def test_07_auth_helper_commits_migrated_dc_storage_before_disconnect(self) -> None:
        """Regression: telegram_auth_helper._do_start MUST call storage.save() before disconnect()
        so DC migration (e.g. DC2 -> DC5 for +84) is persisted instead of rolling back and causing PhoneCodeExpired."""
        import telegram_auth_helper as auth_helper

        events: list[str] = []

        class _FakeStorage:
            async def save(self):
                events.append("storage.save")

            async def dc_id(self):
                return 5

        class _FakeClient:
            def __init__(self, **_kwargs):
                self.storage = _FakeStorage()

            async def connect(self):
                events.append("connect")

            async def send_code(self, phone: str):
                events.append(f"send_code:{phone}")
                return SimpleNamespace(phone_code_hash="hash_dc5_ok", type=SimpleNamespace(name="APP"))

            async def disconnect(self):
                events.append("disconnect")

        fake_pyro = SimpleNamespace(Client=_FakeClient)
        with mock.patch.dict(sys.modules, {"pyrogram": fake_pyro}):
            res = asyncio.run(auth_helper._do_start({
                "api_id": 39258125,
                "api_hash": "hash123",
                "phone_number": "+84901234567",
                "workdir": str(self.tmp_dir / "auth_dc5"),
            }))

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["dc_id"], 5)
        self.assertEqual(events, ["connect", "send_code:+84901234567", "storage.save", "disconnect"])

    def test_08_auth_helper_verify_reuses_dc5_auth_key_without_load_session_wipe(self) -> None:
        """Regression: _do_verify must use _connect_existing_auth_session so Pyrogram's
        Client.load_session() cannot wipe dc_id/auth_key when user_id is still None."""
        import telegram_auth_helper as auth_helper

        saved_key = b"K" * 256
        started_sessions: list[tuple[int, bytes, bool]] = []

        class _FakeSession:
            def __init__(self, client, dc_id, auth_key, test_mode):
                self.dc_id = dc_id
                self.auth_key = auth_key
                self.test_mode = test_mode

            async def start(self):
                started_sessions.append((self.dc_id, self.auth_key, self.test_mode))

            async def stop(self):
                pass

        class _FakeStorage:
            def __init__(self):
                self._dc = 5
                self._key = saved_key
                self._api = 39258125
                self._test = False

            async def open(self):
                pass

            async def dc_id(self):
                return self._dc

            async def auth_key(self):
                return self._key

            async def test_mode(self):
                return self._test

            async def api_id(self, val=None):
                if val is not None:
                    self._api = val
                return self._api

            async def save(self):
                pass

        class _FakeClient:
            def __init__(self, **_kwargs):
                self.storage = _FakeStorage()
                self.is_connected = False
                self.session = None

            async def connect(self):
                raise AssertionError("Must NOT call client.connect() in _do_verify (load_session wipes auth_key!)")

            async def sign_in(self, phone, phone_code_hash, code):
                self.signed_in = (phone, phone_code_hash, code)

            async def get_me(self):
                return SimpleNamespace(id=5006934207, username="paduc", first_name="Duc", last_name="", is_bot=False)

            async def export_session_string(self):
                return "1BQ_VALID_EXPORTED_SESSION"

            async def disconnect(self):
                self.is_connected = False

        class _DummyErr(Exception):
            pass

        fake_pyro = SimpleNamespace(Client=_FakeClient)
        fake_errors = SimpleNamespace(
            SessionPasswordNeeded=_DummyErr,
            PasswordHashInvalid=_DummyErr,
            PhoneCodeInvalid=_DummyErr,
            PhoneCodeExpired=_DummyErr,
        )
        fake_session_mod = SimpleNamespace(Session=_FakeSession)

        with mock.patch.dict(
            sys.modules,
            {"pyrogram": fake_pyro, "pyrogram.errors": fake_errors, "pyrogram.session": fake_session_mod},
        ):
            res = asyncio.run(auth_helper._do_verify({
                "api_id": 39258125,
                "api_hash": "hash123",
                "phone_number": "+84901234567",
                "phone_code_hash": "hash_dc5_ok",
                "code": "12345",
                "workdir": str(self.tmp_dir / "auth_dc5"),
            }))

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["session_string"], "1BQ_VALID_EXPORTED_SESSION")
        self.assertEqual(started_sessions, [(5, saved_key, False)])


if __name__ == "__main__":
    unittest.main()
