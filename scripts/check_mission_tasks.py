"""Trusted workspace-v1 chat check using two controlled prompts and a fresh browser account."""
import json
from pathlib import Path
import re
import secrets
import sys
import tempfile

from playwright.sync_api import sync_playwright, expect


def exercise(url, prompts, expected, audits):
    if sys.flags.optimize or not re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}",url):
        raise ValueError("Local server required")
    with tempfile.TemporaryDirectory(dir="/Volumes/WD_BLACK/System/Chrome_Profiles") as profile, sync_playwright() as driver:
        shells = Path("/Volumes/WD_BLACK/System/Caches/playwright").glob(
            "chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell")
        browser = driver.chromium.launch_persistent_context(profile, headless=True, executable_path=max(shells),
            base_url=url, viewport={"width":390, "height":844}, locale="vi-VN")
        page = browser.new_page()
        browser.route("**/*", lambda r: r.continue_() if r.request.url.startswith(url + "/") else r.abort())
        page.route_web_socket("**/*",lambda socket:socket.close())
        errors = []
        page.on("pageerror", lambda _: errors.append("pageerror"))
        user = "user" + secrets.token_hex(5)
        res = page.request.post("/api/auth/register", data=dict(name=user, workspaceName=user,
            email=user+"@example.invalid", password=secrets.token_urlsafe(18)), max_redirects=0)
        assert res.status == 201
        slug = res.json()["workspace"]["slug"]
        assert re.fullmatch(r"[a-zA-Z0-9_-]{1,128}",slug)
        page.goto(f"/{slug}/tasks")
        page.set_default_timeout(10000)
        def send(text, first=False):
            field, button = ("tasks-prompt-input","tasks-launch-btn") if first else (
                "task-followup-input","task-followup-send")
            page.get_by_test_id(field).fill(text)
            with page.expect_response(lambda r: r.request.method == "POST" and
                    r.url.startswith(url + f"/api/proxy/{slug}/tasks"), timeout=55000) as response:
                page.get_by_test_id(button).click()
            assert response.value.status == 201
            return response.value.json()
        events = page.get_by_test_id("task-events-list")
        run = send(prompts[0], first=True)["run"]["id"]
        assert re.fullmatch(r"[a-zA-Z0-9_-]{1,128}",run)
        expect(events.get_by_text(expected[0], exact=True)).to_be_visible(timeout=10000)
        send(prompts[1])
        expect(events.get_by_text(expected[1], exact=True)).to_be_visible()
        page.reload()
        for value in expected:
            expect(events.get_by_text(value, exact=True)).to_be_visible()
        path = f"/api/proxy/{slug}/tasks/{run}"
        response = page.request.get(path, max_redirects=0)
        assert response.status == 200
        assert [e["message"] for e in response.json()["events"] if e["event_type"] == "assistant.reply"] == expected
        other = "test" + secrets.token_hex(6)
        second = driver.request.new_context(base_url=url)
        try:
            registered = second.post("/api/auth/register", data=dict(name=other,workspaceName=other,
                email=other+"@example.invalid",password=secrets.token_urlsafe(18)),max_redirects=0)
            assert registered.status == 201 and registered.json()["workspace"]["slug"] != slug
            assert second.get(path,max_redirects=0).status in (401,403,404)
        finally:
            second.dispose()
        for target, score in audits:
            send("Chấm điểm SEO " + target)
            expect(events).to_contain_text(f"{target}: Điểm tổng thể {score}/100")
        assert not errors
        browser.close()


if __name__ == "__main__":
    exercise(**json.load(sys.stdin))
