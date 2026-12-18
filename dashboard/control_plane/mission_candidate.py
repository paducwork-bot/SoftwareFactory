"""Build a disposable API from bounded observations when no repository matches."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile

from . import mission_schema as schema


def eligible(mission):
    """Don't infer identity or authorization behavior from a single-tenant collection."""
    summary = mission["summary"]
    auth = summary.get("blackbox_auth") or (mission.get("preflight") or {}).get("blackbox_login") or {}
    if not isinstance(auth, dict) or auth.get("authenticated"):
        return
    for path, shape in schema.required(mission).items():
        create = shape.get("create") or {}
        fields = create.get("fields")
        if (schema.COLLECTION.fullmatch(path) and shape.get("root") == "array"
                and schema._creatable(fields) and fields == shape.get("fields")
                and create.get("status") in (200, 201) and not shape.get("query_omitted")
                and not shape.get("review_writes") and shape.get("search_param") in (None,*schema.SEARCH)
                and set(shape.get("synthetic_params", [])) <= {"limit","pageSize","offset","page"}):
            return path, shape


def _cases(path, shape):
    fields = shape["create"]["fields"]
    def sample(flag):
        return {k: "sf" + secrets.token_hex(10) if k in schema.TEXT else flag if k in schema.FLAGS
                else secrets.randbelow(500) + 1 for k in fields}

    def read(rows, query=""):
        return dict(method="GET", path=path+query, expected=dict(status=200, body=rows))

    first, second = sample(False), sample(True)
    cases = [read([])]
    for row in (first, second):
        cases.append(dict(method="POST", path=path, body=row, expected=dict(status=shape["create"]["status"])))
    cases.append(dict(method="POST", path=path, body={}, expected=dict(status=422)))
    cases.append(read([second, first]))
    params = shape.get("synthetic_params", [])
    for key in params:
        if key in ("limit","pageSize"):
            cases.append(read([second], "?"+key+"=1"))
            if "page" in params:
                cases.append(read([first], "?"+key+"=1&page=2"))
            elif "offset" in params:
                cases.append(read([first], "?"+key+"=1&offset=1"))
    if shape.get("search_param"):
        key = next(k for k in fields if k in ("name","title","label"))
        for row in (first,second):
            cases.append(read([row], "?"+shape["search_param"]+"="+row[key]))
    return [*cases, read([second, first])]


def _save(workspace, source):
    digest = hashlib.sha256(source).hexdigest()
    folder = Path(workspace) / ".mission-artifacts"
    if folder.resolve() != folder.absolute():
        raise ValueError("invalid_artifact_path")
    folder.mkdir(exist_ok=True)
    target = folder / ("candidate-" + digest + ".py.txt")
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmp:
        tmp.write(source)
    try:
        os.replace(tmp.name, target)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return dict(sha256=digest, artifact=str(target.relative_to(workspace)))


def build(workspace, contract, generate, run, cancelled):
    """No model-controlled Docker options, commands, paths, SQL probes or expected values."""
    path, shape = contract
    report = dict(path=path, passed=False, attempts=[])
    prompt = (
        "FACTORY_COLLECTION_TRIAL. Return JSON with one key source containing complete Python main.py. "
        "No tools, shell, files, credentials, or external network. Implement a disposable FastAPI app named app, "
        "using psycopg v3 with os.environ['DATABASE_URL'] only, parameterized queries and public.records "
        "(id BIGSERIAL PRIMARY KEY, payload JSONB NOT NULL). CREATE TABLE IF NOT EXISTS, never clear or seed it. "
        "Use psycopg.types.json.Jsonb with a dict of validated fields. POST: require all observed fields, "
        "use the observed success status and JSON response. GET: array of those exact objects newest first, "
        "empty array initially. Follow synthetic_params for optional positive page size, default 10. "
        "For page or offset in synthetic_params implement 1-based page or zero-based offset. "
        "If search_param is set, filter by this query key on any text field. "
        "Factory test requirements beyond observation: reject {} with 422, data must persist after API restart. "
        "Tests in order: empty GET, two distinct POSTs, invalid POST, full GET, each observed page size set "
        "to 1 and page two if available, then individual searches if set, then independent DB check and recheck GET after restart. This is not production auth. "
        "Observed contract: " + json.dumps({path:shape})
    )
    for _ in range(2):
        if cancelled():
            raise InterruptedError("cancelled")
        answer = generate(prompt)
        if cancelled():
            raise InterruptedError("cancelled")
        if answer is None:
            break
        try:
            if not isinstance(answer, str) or not 20 <= len(answer) <= 16000:
                raise ValueError("invalid_source")
            source = answer.encode()
            trial = run(dict(runtime="fastapi", entry="main.py", files={"main.py":source},
                             postgres=True, collection_trial=True, budget=85), _cases(path, shape))
            if trial.get("passed") is not True or not {"records.id", "records.payload"} <= set(trial["columns"]):
                raise ValueError("collection_schema_mismatch")
            if cancelled():
                raise InterruptedError("cancelled")
            report.update(_save(workspace, source), passed=True, cases=trial["cases"], elapsed_ms=trial["elapsed_ms"])
            report["attempts"].append("pass")
            break
        except InterruptedError:
            raise
        except (OSError, ValueError, subprocess.SubprocessError, TypeError, KeyError, RecursionError) as exc:
            reason = str(exc) if re.fullmatch("[a-z0-9_]{1,60}", str(exc)) else type(exc).__name__
            report["attempts"].append(reason)
            if not re.fullmatch("invalid_source|service_unreachable|collection_(schema_mismatch|readback_failed)"
                                "|(probe|recheck)_case_[1-9][0-9]?_(body|status)", reason):
                break
            # A fresh generation sees the failing check, never arbitrary candidate output or DB contents.
            prompt += "\nPrevious failure: " + reason + ". Correct the implementation. Cases are numbered from 1."
    return report
