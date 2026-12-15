"""Run JSON-only function contracts against one untrusted JS/TS module at a time."""

from __future__ import annotations

import json
import re
from pathlib import Path
import subprocess
import tempfile
import time
from typing import Any

NODE = Path("/Volumes/WD_BLACK/System/Environments/node24/bin/node")
SEATBELT = Path("/usr/bin/sandbox-exec")
TEMP = Path("/Volumes/WD_BLACK/System/Temp")

# The candidate never receives the expected outputs. Compare outside the process.
_RUNNER = """
import {readFileSync} from 'node:fs';
const {file, symbol, inputs, http} = JSON.parse(readFileSync(0, 'utf8'));
const mod = await import('./' + file);
const fn = mod[symbol] ?? mod.default?.[symbol];
if (typeof fn !== 'function') process.exit(2);
const results = [];
for (const args of inputs) {
  if (!http) {
    results.push(await fn(...args));
    continue;
  }
  const {method, path, body} = args[0];
  const request = new Request('https://mission.invalid' + path, {
    method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
  });
  const response = await fn(request);
  if (!(response instanceof Response)) process.exit(3);
  const text = await response.text();
  results.push({status: response.status, body: text ? JSON.parse(text) : null});
}
process.stdout.write(JSON.stringify(results));
"""


def run_contract(source: bytes, suffix: str, symbol: str, cases: list[dict[str, Any]],
                 dependencies: dict[str, bytes] | None = None, *, http: bool = False) -> dict[str, Any]:
    """No candidate commands, install, network, credentials, writes, or unsandboxed fallback."""
    if not (SEATBELT.is_file() and NODE.is_file() and TEMP.is_dir()):
        return {"passed": False, "reason": "sandbox_unavailable"}
    if (suffix not in (".js", ".ts", ".mjs", ".cjs", ".mts", ".cts")
            or not re.fullmatch(r"[A-Za-z_$][\w$]{0,80}", symbol)
            or not isinstance(cases, list) or not 2 <= len(cases) <= 6
            or not all(isinstance(c, dict) and isinstance(c.get("args"), list) and "expected" in c for c in cases)):
        return {"passed": False, "reason": "invalid_contract"}
    inputs = [c["args"] for c in cases]
    expected = [c["expected"] for c in cases]
    if http:
        for args, result in zip(inputs, expected):
            if (len(args) != 1 or not isinstance(args[0], dict)
                    or not re.fullmatch(r"/[A-Za-z0-9_./?=&%-]{0,250}", str(args[0].get("path", "")))
                    or args[0].get("method") not in ("GET", "POST", "PUT", "PATCH", "DELETE")
                    or not isinstance(result, dict) or set(result) != {"status", "body"}
                    or type(result["status"]) is not int or not 200 <= result["status"] <= 499):
                return {"passed": False, "reason": "invalid_http_contract"}
        if not any(200 <= r["status"] < 300 for r in expected):
            return {"passed": False, "reason": "missing_success_case"}
    if (len(json.dumps(cases)) > 8192 or len({json.dumps(v, sort_keys=True) for v in inputs}) < 2
            or len({json.dumps(v, sort_keys=True) for v in expected}) < 2):
        return {"passed": False, "reason": "weak_contract"}

    with tempfile.TemporaryDirectory(dir=TEMP, prefix="sf-backend-") as tmp:
        for name, content in (dependencies or {}).items():
            if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,100}\.[cm]?[jt]s", name):
                return {"passed": False, "reason": "invalid_dependency"}
            (Path(tmp) / name).write_bytes(content)
        file = "index" + suffix
        (Path(tmp) / file).write_bytes(source)
        profile = f'''(version 1)
(deny default)
(allow sysctl-read file-read-metadata)
(allow process-exec (literal "{NODE}"))
(allow file-read* file-map-executable (literal "{NODE}") (literal "/")
 (subpath "/usr/lib") (subpath "/System") (literal "/dev/urandom") (literal "/dev/null") (subpath "{tmp}"))'''
        args = [str(SEATBELT), "-p", profile, str(NODE), "--permission", f"--allow-fs-read={tmp}",
                "--max-old-space-size=64", "--input-type=module", "-e", _RUNNER]
        start = time.monotonic()
        try:
            # A file-backed stdout with a child file size limit avoids unbounded pipe buffering.
            with tempfile.TemporaryFile(dir=TEMP) as output:
                result = subprocess.run(
                    ["/bin/sh", "-c", 'ulimit -f 64 && ulimit -t 3 && exec "$@"', "trial", *args],
                    cwd=tmp, env={"HOME": tmp, "TMPDIR": tmp, "LC_ALL": "C"},
                    input=json.dumps({"file": file, "symbol": symbol, "inputs": inputs, "http": http}).encode(),
                    stdout=output, stderr=subprocess.DEVNULL, timeout=5,
                )
                output.seek(0)
                observed = json.loads(output.read(32769)) if result.returncode == 0 else None
            passed = (json.dumps(observed, sort_keys=True, allow_nan=False)
                      == json.dumps(expected, sort_keys=True, allow_nan=False))
        except (ValueError, OSError, subprocess.SubprocessError, RecursionError):
            passed = False
        return {"passed": passed, "reason": "passed" if passed else "contract_failed",
                "cases": len(cases), "elapsed_ms": round((time.monotonic() - start) * 1000)}
