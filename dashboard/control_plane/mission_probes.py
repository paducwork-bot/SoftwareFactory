"""Factory-owned workspace-v1 tests. Only synthetic records on an isolated loopback app."""
from __future__ import annotations

import contextlib
import datetime
import http.client
import json
import re
import secrets
import time

from . import mission_flows


class Failure(Exception):
    """Only fixed diagnostic codes, never include payloads or credentials."""


def require(condition, code):
    if not condition:
        raise Failure(code)


def identifier(value):
    require(isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value), "invalid_id")
    return value


class Client:
    def __init__(self, url, deadline):
        match = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})", url)
        require(match and 0 < int(match[1]) < 65536, "invalid_origin")
        self.port = int(match[1])
        self.deadline = deadline
        self.prefix = "/api/auth/"
        self.cookie = ""
        name = "test" + secrets.token_hex(8)
        self.email = name + "@example.invalid"
        self.password = secrets.token_urlsafe(20)
        result = self.api("register", dict(email=self.email, name=name,
                          workspaceName=name, password=self.password), expect=(201,))
        self.prefix = "/api/proxy/" + identifier(result["workspace"]["slug"]) + "/"
        require(self.cookie, "no_session")

    def api(self, path, data=None, *, method=None, expect=(200,), key=None, other=None):
        remaining = self.deadline - time.monotonic()
        require(remaining > 0, "probe_deadline")
        headers = {"Content-Type": "application/json", "Cookie": (other or self).cookie}
        if key:
            headers["Idempotency-Key"] = key
        body = None if data is None else json.dumps(data)
        verb = method or ("GET" if data is None else "POST")
        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=min(53, remaining))) as conn:
            conn.request(verb, self.prefix + path, body, headers)
            resp = conn.getresponse()
            step = re.sub(r"[^a-zA-Z?_-]{1,}|[a-zA-Z_-]{15,}", "_", path.split("/")[0])[:28]
            require(resp.status in expect, f"{verb}_{step}_http_{resp.status}")
            if path in ("register","login") and resp.status < 400:
                cookie = resp.getheader("Set-Cookie") or ""
                self.cookie = cookie.split(";")[0]
                self.http_only = any(part.strip().lower() == "httponly" for part in cookie.split(";")[1:])
            if resp.status >= 400:
                return {}
            raw = resp.read(1_048_577)
            require(len(raw) <= 1_048_576, "response_too_large")
            value = json.loads(raw)
            require(isinstance(value, dict), "invalid_response")
            return value


IDENTITY_BRIEF = """
Kiểm tra phiên workspace-v1 trên DB tạm. Đăng ký missionSmoke trong project-os/verification/feature-index.json
với script UI Python nhận cổng, sqliteEnv dạng APP_DB_PATH và flowReadback có "identity":"users.email".
POST /api/auth/register {email,name,password,workspaceName} trả 201, workspace.slug và cookie HttpOnly.
GET /api/auth/me trả authenticated, user.email, workspaces[{slug}]. POST /api/auth/logout thu hồi phiên.
POST /api/auth/login {email,password} trả 401 hoặc 403 khi sai, 200 và cookie HttpOnly mới khi đúng.
Không gửi email thật hoặc mở quyền truy cập ẩn danh.
"""


def identity(url, root, db_path):
    """Exercise registration, per-account data, revocation and login with two throwaway accounts."""
    try:
        deadline = time.monotonic() + 20
        first, second = Client(url,deadline), Client(url,deadline)
        require(first.prefix != second.prefix and first.cookie != second.cookie, "shared_session")
        slugs = [c.prefix.split("/")[-2] for c in (first,second)]

        def check(client, index):
            require(client.http_only, "missing_httponly")
            data = client.api("me")
            require(data["authenticated"] is True and data["user"]["email"] == client.email, "wrong_user")
            allowed = {row["slug"] for row in data["workspaces"]}
            require(slugs[index] in allowed and slugs[1-index] not in allowed, "wrong_workspace")
            require(not any(k in data["user"] for k in ("password", "password_hash", "token")), "unsafe_profile")

        first.prefix = second.prefix = "/api/auth/"
        check(first,0)
        check(second,1)
        previous = first.cookie
        first.api("logout", {})
        # The client keeps the old cookie to verify server-side revocation.
        expired = first.api("me", expect=(200,401,403))
        require(not expired or (expired.get("authenticated") is False and not expired.get("user")
                               and not expired.get("workspaces")), "session_still_active")
        check(second,1)
        first.cookie = ""
        first.api("login", dict(email=first.email,password=secrets.token_urlsafe(20)), expect=(401,403))
        first.api("login", dict(email=first.email,password=first.password))
        require(first.cookie and first.cookie != previous, "session_not_rotated")
        check(first,0)
        for client in (first,second):
            require(mission_flows.readback(root, db_path, {"identity":client.email})["identity"], "user_not_persisted")
        return "pass"
    except (Failure, OSError, http.client.HTTPException, KeyError, ValueError, TypeError, IndexError,
            AttributeError, RecursionError, OverflowError) as exc:
        return str(exc) if isinstance(exc, Failure) else type(exc).__name__


class Workspace:
    def __init__(self, url, origin, pages, ai, duration=False):
        self.duration = duration
        deadline = time.monotonic() + 240
        self.client, self.other = Client(url, deadline), Client(url, deadline)
        require(self.client.prefix != self.other.prefix, "shared_workspace")
        self.api = self.client.api
        self.origin, self.pages, self.ai = origin, pages, ai

    def isolated(self, path):
        self.api(path, other=self.other, expect=(401, 403, 404))

    def tracking(self, marker):
        def count(client):
            return client.api("overview?days=7")["overview"]["kpis"]["websiteVisits"]
        self.isolated("overview")
        require(count(self.client) in (None, 0), "seeded_visits")
        event = dict(event_id=marker, session_id=marker, campaign=marker)
        for status in (201, 200):
            self.api("analytics/events", event, expect=(status,))
        self.api("analytics/events", dict(event, event_id=marker+"x"), expect=(201,))
        require(count(self.client) == 1, "duplicate_visit")
        self.api("analytics/events", dict(event, event_id=marker+"y", session_id=marker+"2"), expect=(201,))
        require(count(self.client) == 2 and count(self.other) in (None, 0), "wrong_tenant_or_session_count")

    def page(self, marker, rich):
        path = "/" + marker
        self.pages[path] = dict(rich=rich, requests=0)
        return self.origin + path, self.pages[path]

    def site_audit(self, marker):
        self.isolated("overview/audit")
        self.api("overview/audit", {"target_url": "https://unreachable.invalid"}, expect=(400,403,422))
        scores = {}
        first = bool(secrets.randbits(1))
        for rich in (first, not first):
            target, page = self.page(marker if rich else secrets.token_hex(13), rich)
            audit = self.api("overview/audit", {"target_url": target}, expect=(201,))["audit"]
            require(page["requests"] > 0 and audit["target_url"] == target, "html_not_measured")
            saved = self.api("overview/audit")["audit"]
            require(saved["id"] == identifier(audit["id"]) and saved["target_url"] == target, "wrong_audit")
            for field in ("website_score", "seo_score"):
                score = saved[field]
                require(type(score) in (int, float) and 0 <= score <= 100 and score == audit[field], "invalid_score")
            scores[rich] = saved
        require(all(scores[True][field] > scores[False][field] for field in ("website_score", "seo_score")),
                "score_ignores_html")

    def automation_effect(self, marker):
        self.isolated("automations")
        target, page = self.page(marker, True)
        body = dict(name="Test SEO", action_type="seo_audit", trigger_type="schedule", config=dict(target_url=target))
        if self.duration:
            self.api("automations", dict(body, config=dict(target_url=target, interval="-1h")), expect=(400,422))
            interval, minutes = secrets.choice([("19m",19), ("2h",120), ("3d",4320)])
            body["config"]["interval"] = interval
        before = time.time()
        job = self.api("automations", body, expect=(201,))["automation"]
        if self.duration:
            due = datetime.datetime.fromisoformat(job["next_run_at"].replace("Z", "+00:00"))
            require(job["config"]["interval_minutes"] == minutes and due.tzinfo is not None and
                    before - 2 <= due.timestamp() - minutes * 60 <= time.time() + 2, "schedule_interval")
        path = "automations/" + identifier(job["id"]) + "/run"
        one, two = [self.api(path, {}, key=marker) for _ in range(2)]
        audit = self.api("overview/audit")["audit"]
        require(one["run"]["status"] == two["run"]["status"] == "completed"
                and identifier(one["run"]["id"]) == two["run"]["id"]
                and identifier(one["audit_id"]) == two["audit_id"] == audit["id"]
                and audit["target_url"] == target and page["requests"] == 1, "duplicate_or_missing_effect")

    def dialog(self, marker, bot):
        x, y = 21 + secrets.randbelow(60), 11 + secrets.randbelow(30)
        prompts = [f"Reference {marker}. Reply with only the number {x} times 7.",
                   f"Add {y} to that number. Only the number."]
        expected = [str(x*7), str(x*7+y)]
        matched = []
        def observe(messages, answer):
            i = len(matched)
            if i >= 2:
                return
            history = [(m["role"], m["content"].strip()) for m in messages]
            turns = [("user", prompts[0])]
            if i:
                turns += [("assistant", expected[0]), ("user", prompts[1])]
            if history[-len(turns):] == turns and answer.strip() == expected[i]:
                matched.append(True)
        require(self.ai is not None, "needs_ai")
        with self.ai.lock:
            self.ai.observe = observe
        try:
            if not bot and getattr(self,"browser_turn",None):
                result = self.browser_turn(prompts, expected)
                require(result == "pass", result)
                require(len(matched) == 2, "provider_turns_unverified")
                return
            if bot:
                self.api("chatbots/config", {"status":"active","auto_reply_enabled":True}, method="PATCH")
                body = dict(visitor_name="Visitor", initial_message=prompts[0], auto_bot_reply=True)
                result = self.api("chatbots/conversations", body, expect=(201,))
                require(not result.get("reply_error"), "bot_provider_error")
                path = "chatbots/conversations/" + identifier(result["conversation"]["id"])
                self.api(path+"/messages", dict(sender_type="visitor", body=prompts[1]), expect=(201,))
                self.api(path+"/bot-reply", {}, expect=(201,))
                replies = [m["body"] for m in self.api(path)["messages"] if m["sender_type"] == "bot"]
                self.api("chatbots/config", {"status":"paused"}, method="PATCH")
                disabled = self.api("chatbots/conversations", body, expect=(201,))
                require(not any(m["sender_type"] == "bot" for m in disabled["messages"]), "bot_ignores_pause")
            else:
                result = self.api("tasks", dict(mode="fast", prompt=prompts[0]), expect=(201,))
                path = "tasks/" + identifier(result["run"]["id"])
                self.api(path+"/messages", dict(message=prompts[1]), expect=(201,))
                replies = [e["message"] for e in self.api(path)["events"] if e["event_type"] == "assistant.reply"]
            self.isolated(path)
            require(replies == expected, "incorrect_answer_or_history")
            require(len(matched) == 2, "provider_turns_unverified")
        finally:
            with self.ai.lock:
                self.ai.observe = None

    def ai_turn(self, marker):
        self.dialog(marker, False)

    def chatbot_reply(self, marker):
        self.dialog(marker, True)

    def crm_lead(self, marker):
        self.isolated("crm/leads")
        email = marker + "@example.invalid"
        intake = dict(visitor_name=marker, visitor_contact=email, initial_message="Test", auto_bot_reply=False)
        conv = self.api("chatbots/conversations", intake, expect=(201,))["conversation"]
        for _ in range(2):
            self.api("crm/leads/sync-chatbots", {})
        def lead():
            rows = [r for r in self.api("crm/leads")["leads"] if r["conversation_id"] == conv["id"]]
            require(len(rows) == 1 and rows[0]["email"] == email, "missing_or_duplicate_lead")
            return rows[0]
        path = "crm/leads/" + identifier(lead()["id"])
        self.api(path, {"stage":"qualified"}, method="PATCH")
        require(lead()["stage"] == "qualified", "lead_not_updated")

    def content_schedule(self, marker):
        self.isolated("social-posts")
        body = dict(title=marker, content="Synthetic draft", status="draft")
        post = self.api("social-posts", body, expect=(201,))["post"]
        path = "social-posts/" + identifier(post["id"])
        slot = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=7)
        when = slot.isoformat(timespec="milliseconds").replace("+00:00","Z")
        for action, status, date in [("schedule","scheduled",when), ("unschedule","draft",None)]:
            self.api(path+"/"+action, dict(scheduled_at=date))
            rows = [r for r in self.api("social-posts")["posts"] if r["id"] == post["id"]]
            require(len(rows) == 1 and rows[0]["status"] == status and rows[0]["scheduled_at"] == date,
                    "wrong_schedule")

    def brand_profile(self, marker):
        brand = self.api("brands")["brands"][0]
        path = "brands/" + identifier(brand["id"]) + "/dna"
        self.isolated(path)
        self.api(path, {"dna":{"mission":"unexpected"}}, method="PATCH", other=self.other, expect=(401,403,404))
        self.api(path, {"dna":{"mission":marker}}, method="PATCH")
        self.api(path, {"dna":{"usp":["Synthetic"]}}, method="PATCH")
        saved = self.api(path)["dna"]
        require(saved["mission"] == marker and saved["usp"] == ["Synthetic"], "lost_brand_fields")

    def library_item(self, marker):
        self.isolated("library")
        self.api("library", {"title":"missing content"}, expect=(400,422))
        doc = self.api("library", dict(title=marker, content="first"), expect=(201,))["item"]
        path = "library/" + identifier(doc["id"])
        self.api(path, dict(content="edited"), method="PATCH")
        self.api(path+"/use", {})
        saved = self.api("library?q="+marker)["items"]
        require(len(saved) == 1 and saved[0]["content"] == "edited" and saved[0]["usage_count"] == 1,
                "lost_document")

    def media_asset(self, marker):
        self.isolated("media")
        image = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        body = dict(title=marker, asset_type="image", mime_type="image/png", data_url=image, width=1, height=1)
        asset = self.api("media", body, expect=(201,))["asset"]
        rows = self.api("media?q="+marker)["assets"]
        require(len(rows) == 1 and rows[0]["id"] == identifier(asset["id"])
                and rows[0]["data_url"] == image and rows[0]["mime_type"] == "image/png", "lost_image")

    def content_plan(self, marker):
        self.isolated("plans")
        replies = []
        expected_topic = marker
        def observe(messages, answer):
            try:
                data = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", answer.strip(), flags=re.I))
                if (isinstance(data, dict) and len(replies) < 2 and messages
                        and messages[-1]["role"] == "user" and expected_topic in messages[-1]["content"]):
                    replies.append(data)
            except (ValueError, RecursionError):
                pass
        with self.ai.lock:
            self.ai.observe = observe
        try:
            plan = self.api("plans", dict(title="Cà phê " + marker, goal="Giới thiệu cà phê rang mộc",
                            generateItems=True, channels=["website"]), expect=(201,))["plan"]
            path = "plans/" + identifier(plan["id"])
            self.isolated(path)
            items = self.api(path)["plan"]["items"]
            require(len(replies) == 1 and len(items) >= 2 and len(items) == len(replies[0]["items"])
                    and {r["title"].strip() for r in replies[0]["items"]} == {i["title"] for i in items},
                    "plan_not_generated")
            item = secrets.choice(items)
            expected_topic = item["title"]
            post = self.api(path + "/items/" + identifier(item["id"]) + "/write", {}, expect=(201,))["post"]
            require(len(replies) == 2 and post["content"] == replies[1]["content"].strip()
                    and post["status"] in ("draft", "pending_review"), "draft_not_generated")
            require(any(r["id"] == item["id"] and r["social_post_id"] == identifier(post["id"])
                        for r in self.api(path)["plan"]["items"]), "draft_not_linked")
            require(any(r["id"] == post["id"] and r["content"] == post["content"]
                        for r in self.api("social-posts")["posts"]), "draft_not_saved")
        finally:
            with self.ai.lock:
                self.ai.observe = None

    def social_oauth(self, marker):
        self.api("oauth/callback", dict(provider="facebook", code="invalid", state=marker), expect=(400,403,409,422,503))
        start = self.api("oauth/start", dict(provider="facebook"), expect=(200,503))
        require(not start or (start.get("mode") == "external_oauth" and not start.get("account")), "fake_oauth")
        raise Failure("needs_auth")


def run(url, origin, pages, ai, markers, *, duration=False, browser_turn=None):
    """One failure cannot suppress the remaining tests. Fail closed on malformed responses."""
    results = {}
    workspace = None
    for key, marker in markers.items():
        if key not in mission_flows.FLOWS:
            results[key] = "unsupported_contract"
            continue
        try:
            if workspace is None:
                workspace = Workspace(url, origin, pages, ai, duration)
                workspace.browser_turn = browser_turn
            if key in mission_flows.AI_FLOWS:
                require(ai is not None, "needs_ai")
                require(ai.remaining >= 2, "needs_ai_budget")
            getattr(workspace, key)(marker)
            results[key] = "pass"
        except (Failure, OSError, http.client.HTTPException, KeyError, ValueError, TypeError, IndexError,
                AttributeError, RecursionError, OverflowError) as exc:
            reason = str(exc) if isinstance(exc, Failure) else type(exc).__name__
            if workspace is None:
                return dict.fromkeys(markers, "register_" + reason)
            results[key] = reason
    return results
