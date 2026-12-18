"""Factory-owned browser check. Accept only two disposable loopback ports and a random test slug."""
import re
import secrets
import sys
import tempfile
from pathlib import Path

from playwright.sync_api import sync_playwright


def check(app, origin, slug):
    with tempfile.TemporaryDirectory(dir="/Volumes/WD_BLACK/System/Chrome_Profiles") as profile, sync_playwright() as driver:
        shell = max(Path("/Volumes/WD_BLACK/System/Caches/playwright").glob(
            "chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell"))
        with driver.chromium.launch_persistent_context(profile, executable_path=shell, headless=True,
                service_workers="block", args=["--no-proxy-server","--disable-background-networking"]) as browser:
            page = browser.new_page()
            page.set_default_timeout(7000)
            visits = app + "/api/visits"
            events = []
            unexpected = []

            def route(request):
                url = request.request.url
                if url in (origin+"/no", origin+"/yes"):
                    return request.continue_()
                if url == visits:
                    events.append(request.request)
                    return request.continue_()
                if url == app+"/visits.js" and request.request.method == "GET":
                    return request.continue_()
                unexpected.append(True)
                return request.abort()

            browser.route("**/*",route)
            page.route_web_socket("**/*",lambda socket: socket.close())
            login = page.request.post(app+"/api/auth/register", data=dict(name=slug,workspaceName=slug,
                email=slug+"@example.invalid",password=secrets.token_urlsafe(18)), max_redirects=0)
            assert login.status == 201 and login.json()["workspace"]["slug"] == slug
            assert browser.cookies(app)

            def count():
                response = page.request.get(app+"/api/proxy/"+slug+"/overview?days=7", max_redirects=0)
                assert response.status == 200
                return response.json()["overview"]["kpis"]["websiteVisits"]

            page.goto(origin+"/no",wait_until="networkidle")
            assert not events and count() in (0,None)
            for _ in range(2):
                with page.expect_response(visits) as result:
                    page.goto(origin+"/yes",wait_until="networkidle")
                assert result.value.status == 201
            assert len(events) == 2 and not unexpected and count() == 1
            for event in events:
                headers = event.all_headers()
                assert not ({"cookie","referer","authorization"} & headers.keys())
                assert headers["origin"] == origin and event.method == "POST"
                assert set(event.post_data_json) == {"event_id","session_id"}
            first, second = [event.post_data_json for event in events]
            assert first["event_id"] != second["event_id"] and first["session_id"] == second["session_id"]
            invalid = page.request.post(visits, data="{}", headers={"Origin":"https://wrong.invalid"}, max_redirects=0)
            assert invalid.status == 403 and count() == 1


if __name__ == "__main__":
    app, origin, slug = sys.argv[1:]
    assert not sys.flags.optimize and app != origin
    assert all(re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}",url) for url in (app,origin))
    assert re.fullmatch(r"test[a-f0-9]{16}",slug)
    check(app,origin,slug)
