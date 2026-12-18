"""Factory-owned Docker trials. Candidate Dockerfiles, shell commands and Compose are never executed."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import threading
import time

from .backend_sandbox import TEMP
from .backend_adapter import adapter, migration
from .backend_service import locked_install, matches, ENTRY, RUNTIME_ENTRY
from .docker_manager import find_docker_binary

NODE = "sha256:ccfb08666dca69f0e7cb68ee294ffc12dee4905af97aef992ad94b5e3f7101e5"
POSTGRES = "sha256:dc17045ccfd343b49600570ea734b9c4991cf1c3f3302e67df51e3b402dd55c4"
REDIS = "sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe"
PYTHON = "sha256:fd303eb5f2fc94a7fcda94d2412dd96b3c8dc1913b8b13c5a764d863bd82d8c9"
GO = "sha256:1ae0735f00daffa3aaf1363a5184c0d2dc55c78e3db4ec70241cdac97bf84b59"
JAVA = "sha256:c07bb82e004a166b5d3d63b84ad70e2e822f228505e2e0c0b8dfdc2890d22f13"
RAW = Path("/Volumes/WD_BLACK/DockerData/Docker.raw")
_SLOT = threading.Lock()

# The probe is a separate, trusted process. Only synthetic requests enter its stdin.
_PROBE = """
const net = require('node:net'), fs = require('node:fs');
const {cases, adapter, browser} = JSON.parse(fs.readFileSync(0, 'utf8'));
const attempt = () => new Promise(resolve => {
  const s = net.connect(8080, '127.0.0.1');
  s.on('connect', () => {s.destroy(); resolve(true)});
  s.on('error', () => resolve(false));
});
(async () => {
  const {callBackend} = await import('data:text/javascript;base64,'+Buffer.from(adapter).toString('base64'));
  for (let i=0; i<350 && !(await attempt()); i++) await new Promise(r=>setTimeout(r,100));
  const out=[];
  if (browser) {
    const {chromium} = require('/opt/bench/lib/python3.11/site-packages/playwright/driver/package');
    const client = await chromium.launch({timeout:8000, executablePath:'/usr/bin/chromium', headless:true});
    try {
      const page = await client.newPage();
      page.setDefaultTimeout(5000);
      // The browser only receives inert JSON. Never load a page or script from a candidate.
      await page.route('**/*', async route => {
        const url = new URL(route.request().url());
        if (url.href === 'http://mission.invalid/') return route.fulfill({contentType:'text/html',
          body:'<button>Run</button><output></output><script>document.querySelector("button").onclick=async()=>{document.querySelector("output").textContent=await (await fetch("/api",{method:"POST"})).text()}</script>'});
        if (url.href !== 'http://mission.invalid/api' || route.request().method() !== 'POST') return route.abort();
        const {method,path,body} = cases[out.length];
        try { await route.fulfill({json: await callBackend(method,path,body)}); }
        catch { await route.abort(); }
      });
      await page.goto('http://mission.invalid/');
      for (const item of cases) {
        await page.evaluate(()=>document.querySelector('output').textContent='');
        await page.click('button');
        await page.waitForFunction(()=>document.querySelector('output').textContent.length>0);
        out.push(JSON.parse(await page.textContent('output')));
      }
    } finally { await client.close(); }
  } else {
    for(const {method,path,body} of cases) out.push(await callBackend(method,path,body));
  }
  process.stdout.write(JSON.stringify(out));
})().catch(()=>process.exit(2));
"""


def runtime_command(runtime, entry):
    if runtime == "node" and ENTRY.fullmatch(entry):
        return NODE, ["node", "--max-old-space-size=256", "./" + entry], {}
    if not RUNTIME_ENTRY.fullmatch(entry):
        raise ValueError("invalid_service_entry")
    if runtime == "fastapi" and entry.endswith(".py"):
        return PYTHON, ["python", "-B", "-m", "uvicorn", entry[:-3].replace("/", ".") + ":app",
                        "--host", "127.0.0.1", "--port", "8080"], {}
    if runtime == "django" and entry == "manage.py":
        return PYTHON, ["python", "-B", "manage.py", "runserver", "127.0.0.1:8080", "--noreload"], {}
    if runtime == "go" and entry.endswith(".go"):
        return GO, ["go", "run", "./" + entry], {"GOTOOLCHAIN": "local", "GOPROXY": "off",
                "GOCACHE": "/tmp/cache", "GOPATH": "/tmp/go", "GOMAXPROCS": "2", "CGO_ENABLED": "0"}
    if runtime == "java" and entry.endswith(".java"):
        return JAVA, ["java", "-Xmx256m", "./" + entry], {}
    raise ValueError("invalid_service_runtime")


class Trial:
    def __init__(self, cancelled):
        self.cli = [find_docker_binary() or "docker", "--context", "desktop-linux"]
        self.env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR", "LANG")}
        self.cancelled = cancelled
        self.prefix = "sf-mission-" + secrets.token_hex(8)
        self.names = []
        self.services = {}
        self.compose = ["compose", "--env-file", "/dev/null", "-p", self.prefix, "-f", "-"]
        self.deadline = time.monotonic() + 100

    def check(self):
        if self.cancelled():
            raise InterruptedError("cancelled")
        if time.monotonic() >= self.deadline:
            raise TimeoutError("service_timeout")

    def command(self, *args, stdin=b"", timeout=12, reason="docker_error"):
        self.check()
        with tempfile.TemporaryFile(dir=TEMP) as out:
            proc = subprocess.Popen([*self.cli, *args], env=self.env, stdin=subprocess.PIPE,
                                    stdout=out, stderr=subprocess.DEVNULL)
            end = time.monotonic() + timeout
            try:
                while True:
                    try:
                        proc.communicate(stdin, timeout=0.4)
                        break
                    except subprocess.TimeoutExpired:
                        stdin = None
                        self.check()
                        if time.monotonic() >= end:
                            raise TimeoutError(reason)
                if proc.returncode:
                    raise ValueError(reason)
                out.seek(0)
                return out.read(262144)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    def preflight(self, postgres):
        self.check()
        if not TEMP.is_dir() or not RAW.is_file() or RAW.resolve() != RAW:
            raise ValueError("docker_storage_unverified")
        endpoint = self.command("context", "inspect", "desktop-linux", "--format", "{{.Endpoints.docker.Host}}")
        if endpoint.strip() != f"unix://{Path.home()}/.docker/run/docker.sock".encode():
            raise ValueError("docker_context_not_local")
        self.command("image", "inspect", "--format", "{{.Id}}", NODE, *([POSTGRES] if postgres else []),
                     reason="docker_image_unavailable", timeout=25)
        # Docker Desktop's Resource Saver may close Docker.raw while the CLI still answers.
        # Wake it with a read-only query and verify the active disk before creating containers.
        self.command("system", "df", "--format", "{{.Type}}", timeout=25, reason="docker_not_ready")
        for _ in range(8):
            self.check()
            opened = subprocess.run(["/usr/sbin/lsof", "-t", str(RAW)], timeout=5, capture_output=True)
            if opened.returncode == 0 and opened.stdout.strip():
                return
            time.sleep(0.4)
        raise ValueError("docker_storage_unverified")

    def container(self, role, *, network="none", memory=384):
        name = self.prefix + "-" + role
        self.names.append(name)
        return ["run", "--pull=never", "--name", name, "--rm", "--label", "sf.mission.trial=" + self.prefix,
                "--network", network, "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--cpus", "1", "--memory", f"{memory}m", "--memory-swap", f"{memory}m", "--pids-limit", "192" if role in ("probe", "recheck") else "96",
                "--ulimit", "nofile=512:512", "--log-driver", "none",
                "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=32m"]

    def start(self, role, image, *, network="none", user="1000:1000", memory=384, **settings):
        # No project .env, host ports, upstream Compose, build directives or dynamic image tags.
        name = self.prefix + "-" + role
        self.names.append(name)
        self.services[role] = {
            "image": image, "container_name": name, "network_mode": network,
            "labels": {"sf.mission.trial": self.prefix}, "user": user, "read_only": True,
            "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"], "pids_limit": 96,
            "mem_limit": f"{memory}m", "memswap_limit": f"{memory}m", "cpus": 1,
            "ulimits": {"nofile": 512}, "logging": {"driver": "none"},
            "tmpfs": ["/tmp:rw,nosuid,nodev,noexec,size=32m"], **settings,
        }
        self.command(*self.compose, "up", "-d", "--no-build", "--pull", "never", "--no-deps", role,
                     stdin=json.dumps({"services": self.services}).encode(), reason=role + "_start_failed", timeout=20)
        return name

    def cleanup(self):
        if not self.names:
            return
        if self.services:
            try:
                subprocess.run([*self.cli, *self.compose, "down", "-t", "1", "--volumes"],
                               input=json.dumps({"services": self.services}).encode(), env=self.env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
            except subprocess.TimeoutExpired:
                pass  # Still attempt removal and verify by the per-trial label below.
        # Remove only the names reserved for this invocation, including anonymous volumes.
        for _ in range(2):
            subprocess.run([*self.cli, "rm", "-fv", *reversed(self.names)], env=self.env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            remaining = subprocess.run([*self.cli, "ps", "-aq", "--filter", "label=sf.mission.trial=" + self.prefix],
                                       env=self.env, timeout=8, capture_output=True)
            if remaining.returncode == 0 and not remaining.stdout.strip():
                return
        raise ValueError("docker_cleanup_failed")

    def database(self):
        password = secrets.token_hex(16)
        db = self.start("db", POSTGRES, user="70:70",
                        tmpfs=["/var/lib/postgresql/data:rw,uid=70,gid=70,noexec,nosuid,size=192m",
                               "/var/run/postgresql:rw,uid=70,gid=70,size=8m", "/tmp:rw,nosuid,noexec,size=32m"],
                        environment={"POSTGRES_PASSWORD": secrets.token_hex(24)},
                        command=["postgres", "-c", "listen_addresses=127.0.0.1", "-c", "shared_buffers=16MB",
                                 "-c", "max_connections=20"])
        for _ in range(24):
            try:
                self.command("exec", db, "pg_isready", "-U", "postgres", "-h", "127.0.0.1")
                break
            except ValueError:
                time.sleep(0.25)
        else:
            raise ValueError("postgres_not_ready")
        self.command("exec", db, "psql", "-U", "postgres", "-v", "ON_ERROR_STOP=1",
                     "-c", f"CREATE ROLE mission LOGIN PASSWORD '{password}'",
                     "-c", "CREATE DATABASE mission OWNER mission", reason="postgres_setup_failed")
        return db, password

    def install(self, directory, metadata):
        if not metadata:
            return
        # Only the regenerated npm manifest and lock are present here. No .npmrc or upstream code.
        for name, data in metadata.items():
            (directory / name).write_text(json.dumps(data))
        cache = "/Volumes/WD_BLACK/System/Caches/npm_cache"
        self.command(*self.container("packages", network="bridge", memory=768), "--user", "1000:1000",
                     "--mount", f"type=bind,src={directory},dst=/work", "-w", "/work",
                     "--tmpfs", cache + ":rw,noexec,nodev,nosuid,size=192m,uid=1000,gid=1000",
                     "--entrypoint", "npm", NODE, "ci", "--omit=dev", "--ignore-scripts", "--no-audit",
                     "--no-fund", "--no-bin-links", "--fetch-retries=1", "--cache=" + cache,
                     "--registry=https://registry.npmjs.org", reason="service_dependency_failed", timeout=55)

    def check_schema(self, db, proposed):
        def query(sql):
            return self.command("exec", db, "psql", "-X", "-v", "ON_ERROR_STOP=1", "-U", "mission",
                                "-d", "mission", "-Atc", sql, reason="schema_check_failed").decode().splitlines()

        def schema():
            rows = query("SELECT c.table_name||'.'||c.column_name,c.udt_name FROM information_schema.columns c "
                         "JOIN information_schema.tables t USING(table_schema,table_name,table_catalog) "
                         "WHERE c.table_schema='public' AND t.table_type='BASE TABLE' "
                         "ORDER BY c.table_name,c.ordinal_position LIMIT 81")
            if not rows or len(rows)>80 or not all(re.fullmatch(r"[a-zA-Z_]\w{0,62}\.[a-zA-Z_]\w{0,62}\|\w+", r) for r in rows):
                raise ValueError("postgres_schema_unsupported")
            return dict(row.split("|") for row in rows)

        before = schema()
        relations = query("SELECT k.table_name||'.'||k.column_name||'='||u.table_name||'.'||u.column_name "
                          "FROM information_schema.referential_constraints r JOIN information_schema.key_column_usage k "
                          "USING(constraint_schema,constraint_name) JOIN information_schema.key_column_usage u "
                          "ON r.unique_constraint_schema=u.constraint_schema AND r.unique_constraint_name=u.constraint_name "
                          "AND k.position_in_unique_constraint=u.ordinal_position WHERE k.table_schema='public' LIMIT 40")
        scripts = migration(proposed, before)
        expected = {k: {"integer":"int4","bigint":"int8","boolean":"bool"}.get(v,v) for k,v in proposed.items()}
        if any(before[k]!=v for k,v in expected.items() if k in before):
            raise ValueError("schema_type_conflict")
        if scripts:
            # Identifiers are restricted by migration(). Keep only row digests inside this process.
            tables = sorted({k.split(".")[0] for k in proposed})
            checksum = " UNION ALL ".join(
                f"""SELECT '{name}',count(*),md5(string_agg(md5(to_jsonb(t)::text),'' ORDER BY md5(to_jsonb(t)::text)))
                    FROM public."{name}" t""" for name in tables)
            data = query(checksum + " ORDER BY 1")
            for stage in ("up.sql", "down.sql"):
                self.command("exec", "-i", db, "psql", "-X", "-v", "ON_ERROR_STOP=1", "-U", "mission", "-d", "mission",
                             stdin=scripts[stage].encode(), reason="migration_failed")
                if schema() != (before | expected if stage == "up.sql" else before):
                    raise ValueError("migration_verification_failed")
            if data != query(checksum + " ORDER BY 1"):
                raise ValueError("rollback_data_mismatch")
        return list(before), [r for r in relations if all(k in before for k in r.split("="))], bool(scripts)

    def execute(self, directory, service, cases):
        self.preflight(service["postgres"])
        entry, files = service["entry"], service["files"]
        runtime = service.get("runtime", "node")
        image, command, env = runtime_command(runtime, entry)
        if entry not in files:
            raise ValueError("invalid_service_entry")
        self.command("image", "inspect", "--format", "{{.Id}}", image, *([REDIS] if service.get("redis") else []),
                     reason="docker_image_unavailable")
        if runtime == "node":
            self.install(directory, locked_install(files))
        for path, content in files.items():
            dest = directory / path
            if (Path(path).is_absolute() or dest.resolve() != dest.absolute() or not dest.is_relative_to(directory)
                    or ".." in dest.parts or "node_modules" in dest.parts):
                raise ValueError("invalid_service_path")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
        env.update(PORT="8080", HOST="127.0.0.1", NODE_ENV="test")
        db = anchor = None
        if service["postgres"]:
            db, password = self.database()
            anchor = db
            env.update(DATABASE_URL=f"postgres://mission:{password}@127.0.0.1:5432/mission",
                       PGHOST="127.0.0.1", PGPORT="5432", PGDATABASE="mission", PGUSER="mission", PGPASSWORD=password)
        if service.get("redis"):
            redis = self.start("redis", REDIS, network="container:" + db if db else "none", user="999:999",
                               memory=128, tmpfs=["/data:rw,uid=999,gid=999,noexec,nosuid,size=16m"],
                               command=["redis-server", "--bind", "127.0.0.1", "--save", "", "--appendonly", "no",
                                        "--maxmemory", "32mb"])
            for _ in range(12):
                try:
                    if self.command("exec", redis, "redis-cli", "ping").strip() == b"PONG":
                        break
                except ValueError:
                    pass
                time.sleep(0.2)
            else:
                raise ValueError("redis_not_ready")
            anchor = db or redis
            env.update(REDIS_URL="redis://127.0.0.1:6379/0", REDIS_HOST="127.0.0.1", REDIS_PORT="6379")
        tmp = "rw,nosuid,nodev," + ("exec,size=512m" if runtime == "go" else "noexec,size=32m")
        api = self.start("api", image, network="container:" + anchor if anchor else "none",
                         memory=1024 if runtime == "go" else 512, environment=env, working_dir="/work",
                         volumes=[{"type":"bind","source":str(directory),"target":"/work","read_only":True}],
                         tmpfs=["/tmp:" + tmp], entrypoint=command, command=[])
        variable = service.get("env", "SF_BACKEND_0000000000_URL")
        js, public = adapter(variable, cases, service.get("target_path", ""), service.get("fields"))
        browser = service.get("browser", False)
        def probe(role, batch):
            inputs = [{k: v for k, v in c.items() if k != "expected"} for c in batch]
            response = self.command(*self.container(role, network="container:" + (anchor or api),
                                                    memory=512 if browser else 192),
                                    "-i", "--user", "1000:1000", "-e", variable + "=http://127.0.0.1:8080",
                                    "--entrypoint", "node", NODE, "-e", _PROBE,
                                    stdin=json.dumps({"cases":inputs, "adapter": js, "browser":browser}).encode(),
                                    timeout=50, reason="service_unreachable")
            actual = json.loads(response)
            if not isinstance(actual, list) or len(actual) != len(batch):
                raise ValueError("service_contract_mismatch")
            for index, (result, case) in enumerate(zip(actual, batch), 1):
                if not matches(result, case["expected"]):
                    if service.get("collection_trial"):
                        status = result.get("status") if isinstance(result, dict) else None
                        reason = "body" if status == case["expected"]["status"] else "status"
                        raise ValueError(f"{role}_case_{index}_{reason}")
                    raise ValueError("service_contract_mismatch")

        if service.get("collection_trial"):
            # Only the Factory collection generator sets this flag. The final read must survive a cold API process.
            if not db or len(public) < 3 or public[-1]["method"] != "GET":
                raise ValueError("invalid_collection_trial")
            probe("probe", public[:-1])
            self.command("stop", "-t", "2", api, reason="service_stop_failed")
            saved = self.command("exec", db, "psql", "-X", "-U", "mission", "-d", "mission", "-Atc",
                                 "SELECT json_agg(payload ORDER BY id DESC) FROM "
                                 "(SELECT id,payload FROM public.records ORDER BY id DESC LIMIT 3) r",
                                 reason="collection_schema_mismatch")
            if not matches(json.loads(saved), public[-1]["expected"]["body"]):
                raise ValueError("collection_readback_failed")
            self.command("start", api, reason="service_start_failed")
            probe("recheck", public[-1:])
        else:
            probe("probe", public)
        columns, relations, rollback = [], [], False
        if db:
            columns, relations, rollback = self.check_schema(db, service.get("schema", {}))
        elif service.get("schema"):
            raise ValueError("invalid_schema")
        # Sampling Docker stats adds a polling interval. Only ranking needs the sample.
        stats = b""
        if not service.get("adapter"):
            stats = self.command("stats", "--no-stream", "--format", "{{.MemUsage}}",
                                 *(s["container_name"] for s in self.services.values()), timeout=12)
        return {"passed": True, "kind": "docker", "cases": len(cases), "columns": columns,
                "services": list(self.services), "memory_samples": stats.decode().splitlines(),
                "adapter_verified": True, "browser_verified": browser, "rollback_verified": rollback, "relations": relations,
                "routes": [f"{c['method']} {c['path']} {c['expected']['status']}" for c in cases]}


def run_service(service, cases, cancelled, manager=None, slug="", policy=None):
    trial = Trial(cancelled)
    trial.deadline = min(trial.deadline, time.monotonic() + service.get("budget", 100))
    if not _SLOT.acquire(blocking=False):
        raise ValueError("docker_busy")
    started = time.monotonic()
    try:
        if manager:
            ready = manager.ensure_running_for_project(slug, policy, scope="verify",
                        reason="mission_backend_contract", lease_id=trial.prefix)
            if not ready["ok"]:
                raise ValueError(ready.get("code") or "docker_unavailable")
        with tempfile.TemporaryDirectory(dir=TEMP, prefix="sf-backend-docker-") as tmp:
            try:
                report = trial.execute(Path(tmp), service, cases)
                report["elapsed_ms"] = round((time.monotonic() - started) * 1000)
                return report
            finally:
                trial.cleanup()
    except subprocess.SubprocessError as exc:
        raise ValueError("docker_command_failed") from exc
    finally:
        _SLOT.release()
        if manager:
            manager.release_lease(trial.prefix)


def probe_project(manager, slug, policy, cancelled):
    """Offline verification of the managed Docker path, including persistent readback."""
    source = b"""import os, psycopg
from fastapi import FastAPI
app = FastAPI()
@app.post('/probe', status_code=201)
def write():
    with psycopg.connect(os.environ['DATABASE_URL']) as db:
        db.execute('CREATE TABLE probe (value integer)')
        db.execute('INSERT INTO probe VALUES (73)')
    return {'written': True}
@app.get('/probe')
def read():
    with psycopg.connect(os.environ['DATABASE_URL']) as db:
        return {'value': db.execute('SELECT value FROM probe').fetchone()[0]}
"""
    if manager is None:
        raise ValueError("docker_manager_unavailable")
    return run_service(
        {"runtime": "fastapi", "entry": "main.py", "files": {"main.py": source}, "postgres": True},
        [{"method": "POST", "path": "/probe", "body": {}, "expected": {"status": 201, "body": {"written": True}}},
         {"method": "GET", "path": "/probe", "expected": {"status": 200, "body": {"value": 73}}}],
        cancelled, manager, slug, policy,
    )
