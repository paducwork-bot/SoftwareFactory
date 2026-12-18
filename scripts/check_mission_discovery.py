"""Opt-in live REA scan of a fresh synthetic catalog and independent JSON contract regression."""
from __future__ import annotations

import argparse
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from unittest.mock import patch
from pathlib import Path
import secrets
import subprocess
import tempfile
import threading
import time
import sys
import urllib.request
from urllib.parse import urlsplit, parse_qs

from sf_mission_replay import ROOT, ReplayScout, Snapshot, StorageGuard, project_ai
from control_plane import mission_schema as schema, mission_playbooks as books, mission_engine as engine
from control_plane.backend_sandbox import TEMP


class Catalog(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/api/catalog" or not self.server.writes:
            self.send_error(404)
            return
        row = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.rows[:] = [row, *self.server.rows[:5]]
        self.send_response(201)
        self.send_header("Content-Type","application/json")
        self.end_headers()
        self.wfile.write(json.dumps(row).encode())

    def do_GET(self):
        if self.path == "/":
            mime, body = "text/html", b'<html><title>Catalog</title><script src="/catalog.js"></script></html>'
        elif self.path == "/catalog.js":
            mime = "application/javascript"
            if self.server.writes:
                body = b"""setInterval(async () => {
                    await fetch("/api/catalog", {method:"POST", headers:{"Content-Type":"application/json"},
                        body:JSON.stringify({name:"Paper",stock:5,available:true})})
                    const rows=await (await fetch("/api/catalog?limit=7")).json()
                    document.body.textContent = rows[0].name
                },400)"""
                if self.server.search:
                    body = body.replace(b"?limit=7",b"?limit=7&page=1&q=Paper")
            else:
                body = b'fetch("/api/initial?limit=3");setInterval(()=>fetch("/api/catalog?limit=7").then(r=>r.json()),400)'
        elif self.path.startswith(("/api/catalog","/api/initial")):
            rows = self.server.rows
            if self.server.search:
                params = parse_qs(urlsplit(self.path).query)
                query = params.get("q",[""])[0]
                size = int(params.get("limit",["10"])[0])
                start = (int(params.get("page",["1"])[0])-1)*size
                rows = [r for r in rows if query in r["name"]][start:start+size]
            mime, body = "application/json", json.dumps(rows).encode()
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


@contextlib.contextmanager
def serve(rows, *, writes=False, search=False):
    with ThreadingHTTPServer(("127.0.0.1", 0), Catalog) as site:
        site.rows = rows
        site.writes = writes
        site.search = search
        thread = threading.Thread(target=site.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{site.server_port}"
        finally:
            site.shutdown()
            thread.join()


@contextlib.contextmanager
def browser(home, *, writes=False, search=False):
    chrome = max(Path("/Volumes/WD_BLACK/System/Caches/playwright").glob(
        "chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell"))
    profiles = Path("/Volumes/WD_BLACK/System/Chrome_Profiles")
    with (tempfile.TemporaryDirectory(dir=profiles) as profile,
          serve([{"name":"Example", "stock":secrets.randbelow(50)+1, "available":True}], writes=writes, search=search) as target):
        chrome_proc = subprocess.Popen([str(chrome), "--headless", "--no-proxy-server", "--disable-background-networking",
            "--disable-component-update", "--disable-sync", "--no-first-run","--no-default-browser-check",
            "--user-data-dir="+profile, "--remote-debugging-port=0", target + "/"],
            env=dict(PATH="/usr/bin:/bin", HOME=str(home), TMPDIR=str(home)), stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        try:
            portfile = Path(profile)/"DevToolsActivePort"
            for _ in range(150):
                if portfile.is_file() and portfile.stat().st_size:
                    break
                if chrome_proc.poll() is not None:
                    raise RuntimeError("Chrome exited")
                time.sleep(.1)
            port = int(portfile.read_text().splitlines()[0])
            time.sleep(1)
            yield target, port
        finally:
            chrome_proc.terminate()
            chrome_proc.wait(12)


def scan(home):
    blocks = ReplayScout(Snapshot(), StorageGuard(), sf_root=ROOT).safety_blocks()
    with browser(home) as (target, port):
        # Reload only the disposable local fixture. The production path consumes existing Chrome telemetry.
        sys.path.insert(0, str(ROOT/"shared/libs/web-qa"))
        from web_qa.cdp_driver import CDPSession, TelemetryRecorder
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list",timeout=3) as tabs:
            tab = next(t for t in json.load(tabs) if t["url"] == target+"/")
        recorder = TelemetryRecorder()
        with contextlib.closing(CDPSession(tab["webSocketDebuggerUrl"],on_event=recorder.on_cdp_event)) as session:
            session.call("Page.enable")
            session.call("Network.enable")
            session.call("Page.reload")
            for _ in range(50):
                if any("/api/initial?" in r["url"] for r in recorder.export()["api_responses"]):
                    break
                time.sleep(.1)
            startup = schema.startup(recorder.export(),target)
            assert startup["/api/initial"]["transport_only"] is True
        result = books.run_rea_discovery_step(resolved_url=target+"/", artifacts_dir=home/"capture",
                                               chrome_debug_port=port, blocked=blocks)
        print(result["notes"], flush=True)
        contracts = result.get("response_contracts", {})
        print("Observed", contracts, flush=True)
        assert set(contracts["/api/catalog"]["fields"]) == {"name","stock","available"}
        cached = books.run_rea_discovery_step(resolved_url=target+"/", artifacts_dir=home/"capture",
                                               chrome_debug_port=port, blocked=blocks)
        assert contracts == cached.get("response_contracts")
        combined = dict(result, response_contracts=dict(contracts))
        schema.merge_startup(combined,dict(ok=True,final_url=target,startup_apis=startup),target)
        assert "/api/initial" not in contracts
        assert combined["response_contracts"]["/api/catalog"] == contracts["/api/catalog"]
        assert schema.verify(target, {"/api/initial":combined["response_contracts"]["/api/initial"]}) == {
            "/api/initial":"pass"}
        print("PASS: initial GET captured before REA, metadata only.",flush=True)
        return contracts


def verify_build(contracts, mapping, data):
    """Create a new Next.js server from a fixed template. No external package installs or model code."""
    modules = ROOT / "projects/products/app-clone/node_modules"
    if modules.resolve() != modules or not (modules / "next").is_dir():
        raise ValueError("Expected installed Next.js on WD_BLACK")
    with tempfile.TemporaryDirectory(dir=TEMP) as tmp, patch.dict(os.environ, HOME=tmp):
        root = Path(tmp)
        subprocess.run(["cp", "-cR", str(modules), str(root)], check=True)
        folder = root / "app/api/catalog"
        folder.mkdir(parents=True)
        (root/"package.json").write_text(json.dumps(dict(name="catalog",private=True,scripts={"build":"next build"})))
        (root/"app/layout.jsx").write_text("export default function Layout({children}) { return <html><body>{children}</body></html> }")
        (root/"app/page.jsx").write_text("export default function Page() { return <main>Catalog</main> }")
        code = """import {DatabaseSync} from 'node:sqlite'
export const dynamic = "force-dynamic"
export async function GET(request) {
    const limit = Math.min(20, Math.max(1, Number(request.nextUrl.searchParams.get("limit") || 10)))
    const db = new DatabaseSync(process.env.CATALOG_DB_PATH)
    try {
        db.exec("CREATE TABLE IF NOT EXISTS items (label TEXT PRIMARY KEY, quantity INTEGER, active INTEGER)")
        const insert = db.prepare("INSERT OR IGNORE INTO items VALUES (?, ?, ?)")
        for (const row of DATA) insert.run(row.label, row.quantity, Number(row.active))
        const rows = db.prepare("SELECT * FROM items ORDER BY quantity LIMIT ?").all(limit)
        return Response.json(rows.map(row => Object.fromEntries(Object.entries(MAPPING).map(
            ([name,key]) => [name, key === "active" ? !!row[key] : row[key]]))))
    } finally {
        db.close()
    }
}
"""
        (folder/"route.js").write_text(code.replace("DATA",json.dumps(data)).replace("MAPPING",json.dumps(mapping)))
        evidence = engine._collect_workspace_evidence(root, run_prod_build=True, run_typecheck=False,
                                                      sqlite_env="CATALOG_DB_PATH")
        if evidence["build_status"] != "pass":
            raise RuntimeError(evidence["build_tail"])
        server, url = engine._start_ephemeral_verify_server(root, demo_db=dict(
            CATALOG_DB_PATH=str(root/"app.sqlite"), SF_MISSION_BUILD="production", SF_MISSION_ISOLATED="1"))
        try:
            assert url and schema.verify(url, contracts)["/api/catalog"] == "pass"
            import http.client
            with contextlib.closing(http.client.HTTPConnection("127.0.0.1", int(url.rsplit(":",1)[1]), timeout=5)) as client:
                client.request("GET", "/api/catalog?limit=2")
                assert json.loads(client.getresponse().read()) == [
                    dict(name=row["label"], stock=row["quantity"], available=row["active"]) for row in data[:2]]
        finally:
            engine._stop_ephemeral_verify_server(server)


def run(live):
    with tempfile.TemporaryDirectory(dir=TEMP) as tmp:
        contracts = scan(Path(tmp))
    with serve({"results":[]}) as local:
        assert schema.verify(local, contracts)["/api/catalog"] == "wrong_root"
    with serve([{"name":"Item", "stock":"4", "available":True}]) as local:
        assert schema.verify(local, contracts)["/api/catalog"] == "type_stock"
    if live:
        # Only synthetic schema tokens and field labels, never raw capture content.
        prompt = ("Create a field mapping to project an inventory row to this API contract. "
                  "Source fields are label (text), quantity (integer), active (boolean). "
                  "Respond with JSON only mapping each target name to a source field name. "
                  + json.dumps(contracts["/api/catalog"]))
        answer = project_ai.complete([{"role":"user","content":prompt}], 256)
        mapping = json.loads(answer.strip().removeprefix('```json').removesuffix('```').strip())
        assert set(mapping) == {"name","stock","available"} and set(mapping.values()) == {"label","quantity","active"}
    else:
        mapping = {"name":"label", "stock":"quantity", "available":"active"}
    data = [{"label":secrets.token_hex(8), "quantity":n, "active":bool(n)} for n in (0, 2, 37)]
    verify_build(contracts, mapping, data)
    print("PASS: live REA, wrong root rejected, wrong field type rejected, new Next.js build and SQLite readback.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-ai", action="store_true", help="Use one synthetic AI mapping request")
    run(parser.parse_args().live_ai)
