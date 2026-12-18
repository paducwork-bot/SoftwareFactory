"""Bounded, model-free diagnostics for website improvement rounds."""
from __future__ import annotations

import contextlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading
import json
import re
import socket
import subprocess
from pathlib import Path

from .kaizen_benchmark import run_3d_benchmark


def probe_loopback() -> None:
    """Check both listen and connect permissions in the engine's own process."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        with socket.create_connection(listener.getsockname(), timeout=2):
            pass


def code_size(root: Path) -> dict:
    """Reuse the static Kaizen scan. Never run checks or write indexes here."""
    try:
        stats = run_3d_benchmark(root, run_checks=False)["metrics"]
        return {key: stats[key] for key in ("effective_loc", "duplicate_lines_est", "dependency_count",
                                            "dev_dependency_count", "test_files_count")}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def growth(before: dict, after: dict) -> dict:
    if not before or before.keys() != after.keys():
        return {}
    delta = {key: after[key] - before[key] for key in before}
    delta["review"] = (delta["duplicate_lines_est"] > 0 or delta["effective_loc"] >= 200
                       or delta["dependency_count"] > 0 or delta["dev_dependency_count"] > 0)
    return delta


def affected_tests(root: Path, base: str) -> list[str]:
    """Narrow only known Node suites and leaf UI edits. Empty means full npm test."""
    if not isinstance(base, str) or not re.fullmatch(r"[0-9a-f]{7,64}", base):
        return []
    try:
        scripts = json.loads((root / "package.json").read_text()).get("scripts") or {}
        if (scripts.get("test") != "node --import tsx --test tests/*.test.ts"
                or scripts.get("pretest") or scripts.get("posttest")):
            return []

        def git(*args):
            data = subprocess.check_output(["git", *args], cwd=root, timeout=5,
                                           text=True, stderr=subprocess.DEVNULL)
            return set(filter(None, data.split("\0")))

        if len(base) < 40:
            # Milestone commits use abbreviated IDs. Require one unambiguous commit.
            base = subprocess.check_output(["git", "rev-parse", "--verify", base + "^{commit}"],
                                           cwd=root, text=True, timeout=5, stderr=subprocess.DEVNULL).strip()
        paths = git("diff", "--no-renames", "--name-only", "-z", base, "--")
        paths |= git("ls-files", "--others", "--exclude-standard", "-z")
        if not paths or len(paths) > 12:
            return []
        tests = {p.relative_to(root).as_posix(): p for p in (root / "tests").glob("*.test.ts")}
        if not tests or any(p.is_symlink() or not p.resolve().is_relative_to(root.resolve()) for p in tests.values()):
            return []
        selected = paths & tests.keys()
        components = paths - selected
        if any(not re.fullmatch(r"src/components/[\w/-]+\.tsx", p) or not (root / p).is_file()
               or (root / p).resolve() != root / p for p in components):
            return []
        if components:
            # Include tests reading TSX as text as well as imports through parent components.
            refs = {name: p.read_text() for name, p in tests.items()}
            if any(not any(Path(p).stem in text for text in refs.values()) for p in components):
                return []
            sources = {}
            for path in (root / "src").rglob("*"):
                if path.is_symlink():
                    return []
                if path.suffix in {".ts", ".tsx", ".js", ".jsx"}:
                    sources[path.relative_to(root).as_posix()] = path.read_text()
            # Follow literal imports, not comments or common words like "page".
            seen = set()
            while components:
                path = components.pop()
                if path in seen:
                    continue
                seen.add(path)
                name = Path(path).stem
                if name == "index":
                    return []
                key = path.removeprefix("src/").rsplit(".", 1)[0] if name in {"page", "layout"} else name
                selected.update(p for p, text in refs.items() if key in text)
                module = re.compile("/" + re.escape(name) + r"""(?:\.[jt]sx?)?['"]""")
                components.update(p for p, text in sources.items() if p not in seen and module.search(text))
        return sorted(selected) if len(selected) < len(tests) else []
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return []


def registered_smoke(root: Path) -> tuple[Path, str] | None:
    folder = root / "project-os" / "verification"
    index = folder / "feature-index.json"
    if not index.is_file():
        return None
    if index.resolve() != index or index.stat().st_size > 1_000_000:
        raise ValueError("Invalid verification index")
    data = json.loads(index.read_text())
    item = data.get("missionSmoke") if isinstance(data, dict) else None
    if item is None:
        return None
    if not isinstance(item, dict):
        raise ValueError("Invalid missionSmoke definition")
    script, variable = str(item.get("script", "")), str(item.get("sqliteEnv", ""))
    if not re.fullmatch(r"[\w-]+\.py", script) or not re.fullmatch(r"[A-Z][A-Z0-9_]*_DB_PATH", variable):
        raise ValueError("Invalid missionSmoke script or database variable")
    path = folder / script
    if not path.is_file() or path.is_symlink():
        raise ValueError("Missing missionSmoke script")
    return path, variable


class AuditSite(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        html = "<html><body>Minimal</body></html>"
        known = getattr(self.server, "pages", {}).get(self.path)
        if known is not None:
            known["requests"] += 1
        if (known and known["rich"]) or self.path.startswith("/complete/"):
            html = ('<html lang="vi"><head><title>Factory test</title><meta name="description" content="Example page">'
                    '<meta name="viewport" content="width=device-width"><link rel="canonical" href="/test">'
                    '<script type="application/ld+json">{"@type":"Article"}</script></head>'
                    '<body><main><h1>Example</h1><article>Verified</article></main></body></html>')
        if known and self.path in ("/no","/yes") and re.fullmatch(
                r"http://127\.0\.0\.1:[1-9][0-9]{0,4}", known.get("tracking_app","")):
            consent = "granted" if self.path == "/yes" else "denied"
            html = f'<script src="{known["tracking_app"]}/visits.js" data-consent="{consent}"></script>'
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(html.encode())


@contextlib.contextmanager
def audit_fixture(pages=None):
    """Only synthetic HTML served on a fresh random local port, never the captured site."""
    with HTTPServer(("127.0.0.1", 0), AuditSite) as site:
        site.pages = {} if pages is None else pages
        thread = threading.Thread(target=site.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{site.server_port}"
        finally:
            site.shutdown()
            thread.join()


def tasks_browser(url, prompts, expected, origin, pages):
    """Use the normal product UI and account API. Only synthetic values cross stdin."""
    import os
    import secrets
    python = "/Volumes/WD_BLACK/System/Environments/factory_env/bin/python"
    script = Path(__file__).resolve().parents[2] / "scripts/check_mission_tasks.py"
    env = {k:os.environ[k] for k in ("PATH","TMPDIR","LANG") if k in os.environ}
    audits = []
    if origin:
        for rich in (True,False):
            path = "/" + secrets.token_hex(13)
            pages[path] = dict(rich=rich,requests=0)
            audits.append((origin+path,100 if rich else 0))
    data = dict(url=url,prompts=prompts,expected=expected,audits=audits)
    try:
        result = subprocess.run([python,"-IB",str(script)], env=env, timeout=145,
                                input=json.dumps(data).encode(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode:
            return "tasks_browser_failed"
        if any(pages[target[len(origin):]]["requests"] != 1 for target, _ in audits):
            return "tasks_audit_not_measured"
        return "pass"
    except (OSError, subprocess.TimeoutExpired):
        return "tasks_browser_unavailable"


def tracking_browser(url, origin, slug):
    """Only pass synthetic origins. Never forward the AI grant, operator session or DB location."""
    import os
    python = "/Volumes/WD_BLACK/System/Environments/factory_env/bin/python"
    script = Path(__file__).resolve().parents[2] / "scripts/check_mission_tracking.py"
    env = {k:os.environ[k] for k in ("PATH","TMPDIR","LANG") if k in os.environ}
    try:
        result = subprocess.run([python,"-IB",str(script),url,origin,slug], env=env, timeout=45,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return "pass" if result.returncode == 0 else "tracking_browser_failed"
    except (OSError, subprocess.TimeoutExpired):
        return "tracking_browser_unavailable"


def smoke_test(script: Path, url: str) -> str:
    """Pass only the local port and runtime paths."""
    import os
    python = "/Volumes/WD_BLACK/System/Environments/factory_env/bin/python"
    env = {k: os.environ[k] for k in ("PATH", "TMPDIR", "PLAYWRIGHT_BROWSERS_PATH", "LANG") if k in os.environ}
    if not env.get("PLAYWRIGHT_BROWSERS_PATH", "").strip():
        env["PLAYWRIGHT_BROWSERS_PATH"] = "/Volumes/WD_BLACK/System/Caches/playwright"
    result = subprocess.run([python, "-I", "-B", str(script), url.rsplit(":", 1)[-1]],
                            cwd=script.parent, env=env, text=True, capture_output=True, timeout=75)
    if result.returncode == 0:
        return ""
    error = result.stderr.strip()
    markers = ("EPERM", "Operation not permitted", "Executable doesn't exist",
               "ModuleNotFoundError", "BrowserType.launch:")
    if any(marker in error for marker in markers):
        first = next((line.strip() for line in error.splitlines() if any(m in line for m in markers)), "")
        raise OSError(f"Browser runtime unavailable ({first[:140]})" if first else "Browser runtime unavailable")
    return f"{script.name} failed ({result.returncode}): {error[-320:]}"
