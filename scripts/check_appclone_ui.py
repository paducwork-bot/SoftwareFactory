"""Exercise a new user's chat and SEO tasks on an isolated production build (two synthetic AI calls)."""
import argparse
import socket
import subprocess
import time
from pathlib import Path
import secrets
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_mission_tasks import exercise

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
from control_plane import mission_checks, project_ai
from control_plane.backend_sandbox import NODE, TEMP


def check(app):
    if (not app.is_relative_to(TEMP) or app.resolve() != app or (app / ".git").exists()
            or any(app.glob(".env*")) or not (app / ".next/BUILD_ID").is_file()):
        raise ValueError("Use a disposable production build on WD_BLACK without .env files")
    pages = {"/first": dict(rich=True, requests=0), "/second": dict(rich=False, requests=0)}
    with (tempfile.TemporaryDirectory(dir=TEMP) as home, mission_checks.audit_fixture(pages) as origin,
          project_ai.session("app-clone", calls=2) as (grant, ai)):
        env = dict(grant, DIGIAGENT_DB_PATH=home+"/chat.sqlite", SF_MISSION_BUILD="production",
                   SF_MISSION_ISOLATED="1", SF_MISSION_AUDIT_ORIGIN=origin, HOME=home, TMPDIR=home,
                   DIGIAGENT_DEMO_MODE="0", META_OAUTH_CLIENT_SECRET="")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        env.update(PATH=str(NODE.parent)+":/usr/bin:/bin", NEXT_TELEMETRY_DISABLED="1", NODE_ENV="production")
        proc = subprocess.Popen([str(NODE), "node_modules/next/dist/bin/next", "start", "-H", "127.0.0.1",
                                 "-p", str(port)], env=env, cwd=app, stdout=subprocess.DEVNULL)
        try:
            for _ in range(100):
                if proc.poll() is not None:
                    raise RuntimeError("Server exited")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=1):
                        break
                except OSError:
                    time.sleep(.1)
            else:
                raise RuntimeError("App did not start")
            x = secrets.randbelow(20) + 40
            prompts = [f"Reply with just the number {x} times 7.","Add 11 to that number. Reply with only the number."]
            exercise(url, prompts, [str(x*7),str(x*7+11)], [(origin+"/first",100),(origin+"/second",0)])
            assert ai.successes == 2 and all(page["requests"] == 1 for page in pages.values())
            print("PASS: new account, mobile chat, reload, two measured URLs, two provider responses.")
        finally:
            proc.terminate()
            proc.wait(10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", type=Path)
    parser.add_argument("--live-ai", required=True, action="store_true")
    check(parser.parse_args().app)
