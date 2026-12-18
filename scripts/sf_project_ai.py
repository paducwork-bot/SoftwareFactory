"""Local, short-lived AI access for the selected project backend."""
import argparse
import contextlib
import http.client
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS = str(Path(__file__).resolve().parent)
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
sys.path.insert(0, str(ROOT / "dashboard"))
import factory_health  # noqa: E402
from control_plane import project_ai as ai


def is_allowed_project_dir(slug, path, root=ROOT):
    if not (path.is_dir() and not path.is_symlink() and path == path.resolve() and ".." not in path.parts):
        return False
    if path.is_relative_to(root / "projects"):
        return True
    ext_root = factory_health.resolve_registered_external_project(root, slug)
    return ext_root is not None and path == ext_root


def project_path(slug, db=ai.DB, root=ROOT):
    with contextlib.closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        row = conn.execute("SELECT canonical_path FROM projects_ref WHERE slug=? AND status='active'", (slug,)).fetchone()
    if row:
        path = root / row[0]
        if is_allowed_project_dir(slug, path, root):
            return path
    raise ValueError("inactive_project")


def probe(env):
    messages = [{"role": "user", "content": "Reply with only the number 33 plus 49."}]
    with contextlib.closing(http.client.HTTPConnection(env["SF_AI_BASE_URL"].split("/")[2], timeout=55)) as conn:
        conn.request("POST", "/v1/chat/completions", json.dumps(dict(model=env["SF_AI_MODEL"], messages=messages)),
                     {"Content-Type": "application/json", "Authorization": "Bearer " + env["SF_AI_API_KEY"]})
        r = conn.getresponse()
        return r.status == 200 and json.loads(r.read())["choices"][0]["message"]["content"].strip() == "82"


def main():
    parser = argparse.ArgumentParser(usage="sf ai test PROJECT | sf ai run PROJECT -- COMMAND [ARGS...]")
    parser.add_argument("mode", choices=("test", "run"))
    parser.add_argument("project")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if (args.mode == "run") != bool(args.command):
        parser.error("run requires a backend command, test takes no command")
    try:
        path = project_path(args.project)
        with ai.session(args.project, calls=1 if args.mode == "test" else 50, ttl=3600) as (env, server):
            if args.mode == "test":
                ok = probe(env)
                print(args.project, "AI PASS" if ok else "AI FAIL")
                return 0 if ok else 1
            result = subprocess.run(args.command, cwd=path, env={**ai.backend_env(), **env})
            print(args.project, "AI calls completed", server.successes)
            return result.returncode
    except (OSError, ValueError, sqlite3.Error, http.client.HTTPException):
        print("Kiểm tra dự án active, cấu hình 9Router và lệnh backend.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
