"""Bounded API contracts derived from REA response shapes. Never replay captured data."""
from __future__ import annotations

import contextlib
import http.client
import json
import re
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

from . import mission_probes


PATH = re.compile(r"/api/(?:[a-zA-Z][a-zA-Z0-9_-]{0,39}/){0,5}[a-zA-Z][a-zA-Z0-9_-]{0,39}")
EXCLUDE = re.compile(r"auth|token|password|secret|cookie|session|invite|webhook|callback|login|logout|revoke|"
                     r"delete|purge|reset|send|publish|trigger|restart|refresh|sync|export|download|admin", re.I)
SYNTHETIC = {"since": "0", "offset": "0", "limit": "10", "page": "1", "pageSize": "10"}
SEARCH = {"q", "search", "keyword"}
ENVELOPES = ("data","items","results","rows","records")
TYPES = {"string", "integer", "number", "boolean", "null", "array", "object"}


def safe(path):
    return (isinstance(path, str) and PATH.fullmatch(path) and not EXCLUDE.search(path)
            and not re.search(r"[A-Fa-f0-9]{12}|[0-9]{6}", path))


# Only these flat, non-sensitive collection fields can be synthesized for a create probe.
COLLECTION = re.compile("/api/(catalog|items|products|tasks|notes|todos|inventory)")
ITEM_ID = re.compile(r"(?:[1-9][0-9]{0,18}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})")
TEXT = {"name", "title", "label", "description"}
NUMERIC = {"stock", "quantity", "count", "price"}
FLAGS = {"available", "active", "done", "completed"}


def _shape(shape):
    if not isinstance(shape, dict) or shape.get("root_type") not in ("array", "object"):
        return None
    kind = shape["root_type"]
    fields, counts, optional = {}, {}, []
    properties = shape.get("properties")
    for prop in (properties[:200] if isinstance(properties, list) else []):
        parts = prop.get("path") if isinstance(prop, dict) else None
        if not isinstance(parts, list) or not 1 <= len(parts) <= 6:
            continue
        key = ""
        for part in parts:
            if not isinstance(part, dict):
                break
            name = part.get("name")
            if part.get("kind") == "array-element":
                key += "[]"
            elif (part.get("kind") == "property" and isinstance(name, str)
                  and re.fullmatch("[a-zA-Z_][a-zA-Z0-9_]{0,47}", name)
                  and not EXCLUDE.search(name) and name not in ("__proto__", "prototype", "constructor")):
                key += ("." if key else "") + name
            else:
                break
        else:
            if kind == "array" and not key.startswith("[]"):
                continue
            types = prop.get("types")
            if not isinstance(types, list):
                continue
            allowed = sorted({t for t in types if isinstance(t, str) and t in TYPES})
            count = prop.get("observations")
            if type(count) is int and count > 0:
                counts[key] = count
            if not allowed or allowed == ["null"] or (key == "[]" and allowed == ["object"]):
                continue
            fields[key.removeprefix("[].")] = allowed
            if len(fields) >= 40:
                break
    for field in fields:
        key = "[]." + field if kind == "array" and field != "[]" else field
        parent = key.rpartition(".")[0]
        if not key.endswith("[]") and counts.get(key, 0) and counts[key] < counts.get(parent, 0):
            optional.append(field)
    result = dict(root=kind, fields=fields)
    if optional:
        result["optional"] = optional
    return result


def _writable(fields):
    return (isinstance(fields, dict) and bool(fields)
            and all((key in TEXT and types == ["string"]) or (key in FLAGS and types == ["boolean"])
                    or (key in NUMERIC and types in (["number"], ["integer"])) for key, types in fields.items()))


def _creatable(fields):
    return _writable(fields) and bool(set(fields) & {"name", "title", "label"})


def reviews(path, shape):
    keys = ["GET " + path] if shape.get("transport_only") or shape.get("empty_sample") else []
    return keys + [method + " " + path + ("" if method == "POST" else "/:id")
                   for method in shape.get("review_writes", [])]


def _origin(parsed):
    if parsed.scheme in ("http","https") and parsed.hostname and parsed.username is None:
        return parsed.scheme, parsed.hostname, parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)


def startup(telemetry, target):
    """Project existing web-qa metadata to transport checks, without retaining response bodies."""
    rows = telemetry.get("api_responses") if isinstance(telemetry, dict) else None
    if not isinstance(rows, list):
        return {}
    try:
        origin = _origin(urlsplit(target))
    except ValueError:
        return {}
    contracts = {}
    for row in rows[:100]:
        if (not isinstance(row, dict) or row.get("method") != "GET" or row.get("status") != 200
                or str(row.get("mime_type")).lower().split(";")[0].strip() != "application/json"):
            continue
        try:
            parsed = urlsplit(str(row.get("url") or ""))
            if not origin or _origin(parsed) != origin or not safe(parsed.path):
                continue
        except ValueError:
            continue
        query = _query(parsed)
        if "search_param" in query:
            query = {"query_omitted":True}
        contracts[parsed.path] = {"root":"json", "fields":{}, "transport_only":True, **query}
        if len(contracts) == 20:
            break
    return contracts


def _query(parsed):
    if not parsed.query:
        return {}
    try:
        params = {key for key, _ in parse_qsl(parsed.query, keep_blank_values=True, max_num_fields=20)}
    except ValueError:
        params = set()
    if (params & SEARCH and len(params & SEARCH) == 1 and params <= SYNTHETIC.keys() | SEARCH
            and COLLECTION.fullmatch(parsed.path)):
        return {"synthetic_params":sorted(params - SEARCH), "search_param":next(iter(params & SEARCH))}
    if params and params <= SYNTHETIC.keys():
        return {"synthetic_params":sorted(params)}
    return {"query_omitted":True}


def merge_startup(discovery, auth, target):
    if not isinstance(auth,dict) or not auth.get("ok") or not isinstance(auth.get("startup_apis"),dict):
        return
    try:
        origin = _origin(urlsplit(target))
        if not origin or _origin(urlsplit(auth.get("final_url") or "")) != origin:
            return
    except ValueError:
        return
    contracts = discovery.setdefault("response_contracts", {})
    for path, item in auth["startup_apis"].items():
        if len(contracts) >= 20:
            break
        if safe(path) and isinstance(item,dict) and item.get("transport_only") is True:
            contracts.setdefault(path, item)


def _collection(shape):
    if shape["root"] == "array":
        return shape["fields"]
    fields = shape["fields"]
    keys = [k for k in ENVELOPES if fields.get(k) == ["array"]]
    if len(keys) != 1:
        return {}
    key = keys[0]
    shape["collection_key"] = key
    return {k.removeprefix(key + "[]."):v for k,v in fields.items() if k.startswith(key+"[].")}


def _rows(shape, data):
    if shape.get("collection_key") and isinstance(data,dict):
        return data.get(shape["collection_key"])
    return data if isinstance(data,list) else None


def capture(normalized, target):
    """Use only first-party shapes. No captured bodies or query values are replayed."""
    if not isinstance(normalized, dict):
        return {}
    try:
        origin = _origin(urlsplit(target))
    except ValueError:
        return {}
    contracts, creates, mutations, observed = {}, {}, {}, {}
    network = normalized.get("network")
    requests = network.get("requests") if isinstance(network, dict) else []
    for request in (requests[:1000] if isinstance(requests, list) else []):
        if not isinstance(request, dict) or request.get("redirects"):
            continue
        try:
            parsed = urlsplit(str(request.get("url") or ""))
            if not origin or _origin(parsed) != origin:
                continue
        except ValueError:
            continue
        shapes = request.get("body_shapes")
        method, status = request.get("method"), request.get("status")
        base, _, record = parsed.path.rpartition("/")
        item = method in ("PATCH", "DELETE", "PUT") and COLLECTION.fullmatch(base) and ITEM_ID.fullmatch(record)
        if (item or (method == "POST" and COLLECTION.fullmatch(parsed.path))) and status in (200,201,204):
            key = base if item else parsed.path
            observed.setdefault(key, set()).add(method)
            if parsed.query:
                continue
            raw = shapes.get("request") if isinstance(shapes, dict) else None
            if method == "DELETE" and status in (200,204) and not raw:
                mutations.setdefault(key, {})["delete"] = {"status":status}
            shape = _shape(raw)
            if (shape and shape["root"] == "object" and _writable(shape["fields"])
                    and len(raw.get("properties", [])) == len(shape["fields"])):
                if method == "POST" and status in (200,201) and _creatable(shape["fields"]):
                    creates[key] = dict(fields=shape["fields"], status=status)
                if method == "PATCH" and status in (200,204):
                    mutations.setdefault(key, {})["patch"] = dict(fields=shape["fields"], status=status)
            continue
        if not safe(parsed.path) or method != "GET" or status != 200 or not isinstance(shapes, dict):
            continue
        contract = _shape(shapes.get("response"))
        if not contract:
            continue
        if contract["root"] == "array" and shapes["response"].get("properties") == []:
            contract["empty_sample"] = True
        contract.update(_query(parsed))
        if COLLECTION.fullmatch(parsed.path):
            _collection(contract)
        prior = contracts.get(parsed.path)
        if prior is None and len(contracts) >= 20:
            continue
        search = contract.get("search_param") or (prior or {}).get("search_param")
        if prior is None or (not contract.get("query_omitted"), len(contract["fields"])) > (
                not prior.get("query_omitted"), len(prior["fields"])):
            contracts[parsed.path] = contract
        if search:
            contracts[parsed.path]["search_param"] = search
        merged = set(contract.get("synthetic_params", [])) | set((prior or {}).get("synthetic_params", []))
        if merged and not contracts[parsed.path].get("query_omitted"):
            contracts[parsed.path]["synthetic_params"] = sorted(merged)
    for path, methods in observed.items():
        read = contracts.get(path)
        if not read:
            continue
        create = creates.get(path)
        if create and (read["root"] == "array" or read.get("collection_key")):
            if read.pop("empty_sample", False):
                read.update(fields=create["fields"], inferred_from_post=True)
            row_fields = _collection(read)
            if all(types == row_fields.get(k) for k, types in create["fields"].items()):
                read["create"] = create
                methods.discard("POST")
                if row_fields.get("id") in (["integer"], ["string"], ["number"]):
                    for op, spec in mutations.get(path, {}).items():
                        if all(create["fields"].get(k) == v for k,v in spec.get("fields", {}).items()):
                            read[op] = spec
                            methods.discard(op.upper())
        if methods:
            read["review_writes"] = sorted(methods)
    return contracts


def saved(workspace, target):
    path = Path(workspace) / ".mission-artifacts/rea-full-inspect.json"
    try:
        if path.resolve() != path or not path.is_file() or path.stat().st_size > 32 * 1024 * 1024:
            return {}
        return capture(json.loads(path.read_text())["records"][0]["normalized_result"], target)
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError):
        return {}


def required(mission):
    spec = (mission.get("config") or {}).get("acceptance_spec")
    if isinstance(spec, dict) and spec.get("requires_backend") is False:
        return {}
    discovery = (mission.get("summary") or {}).get("discovery")
    value = discovery.get("response_contracts") if isinstance(discovery, dict) else None
    return value if isinstance(value, dict) else {}


def obligations(contracts):
    return [dict(
        category="api_contract",
        obligation_key=f"api:GET {path}",
        title="GET " + path + " · " + json.dumps(shape, separators=(",", ":")),
        source_evidence="chrome:startup_json" if shape.get("transport_only") else "rea:body_shapes",
        status="discovered",
    ) for path, shape in contracts.items()]


def compare(shape, value):
    kinds = {str:"string", float:"number", int:"integer", bool:"boolean", list:"array", dict:"object", type(None):"null"}
    if shape.get("transport_only"):
        if not isinstance(value, (list,dict)) or not value:
            return "empty_result"
        if isinstance(value,dict) and (value.get("error") or value.get("success") is False):
            return "error_response"
        return "pass"
    if kinds.get(type(value)) != shape["root"]:
        return "wrong_root"
    rows = value[:30] if isinstance(value, list) else [value]
    fields = shape["fields"]
    if shape.get("empty_sample"):
        return "pass" if isinstance(value, list) else "wrong_root"
    if not fields:
        return "insufficient_shape"
    if not rows:
        return "empty_result"
    empty_collection = shape.get("collection_key") if shape.get("create") and _rows(shape,value) == [] else None
    for name, allowed in fields.items():
        if empty_collection and name.startswith(empty_collection + "[]"):
            continue
        current = rows
        prefix = ""
        for step in ([] if name == "[]" else re.findall(r"[a-zA-Z_][a-zA-Z0-9_]*|\[\]", name)):
            child = []
            for parent in current:
                if parent is None and "null" in fields.get(prefix, []):
                    continue
                if step == "[]":
                    if not isinstance(parent, list):
                        return "type_" + name
                    child.extend(parent[:30])
                elif isinstance(parent, dict) and step in parent:
                    child.append(parent[step])
                elif (prefix + "." + step).lstrip(".") not in shape.get("optional", []):
                    return "missing_" + name
                if len(child) > 4096:
                    return "sample_too_large"
            current = child
            prefix += ("." if prefix and step != "[]" else "") + step
        if not current and name not in shape.get("optional", []):
            return "missing_" + name
        for item in current:
            kind = kinds.get(type(item))
            if kind not in allowed and not (kind == "integer" and "number" in allowed):
                return "type_" + name
    return "pass"


def _request(port, path, payload=None, expected=200, *, session=None, method=None):
    headers = {"Accept":"application/json", "Cache-Control":"no-store"}
    if session:
        headers["Cookie"] = session.cookie
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=3)) as client:
        if payload is None:
            client.request(method or "GET", path, headers=headers)
        else:
            headers["Content-Type"] = "application/json"
            client.request(method or "POST", path, json.dumps(payload), headers)
        response = client.getresponse()
        if response.status in (401, 403):
            return "needs_test_session", None
        if response.status != expected:
            return "http_" + str(response.status), None
        if method or payload is not None:
            return "pass", None
        if response.headers.get_content_type() != "application/json":
            return "expected_json", None
        raw = response.read(2_097_153)
        return ("too_large", None) if len(raw) > 2_097_152 else ("pass", json.loads(raw))


def _paging(port, path, shape, params, data, session):
    rows = _rows(shape,data)
    sizes = params.keys() & {"limit","pageSize"}
    if not sizes or not isinstance(rows,list) or len(rows) < 2:
        return "pass"
    smaller = {**params, **dict.fromkeys(sizes, "1")}
    for index in range(2 if params.keys() & {"page","offset"} else 1):
        query = dict(smaller)
        if index:
            if "offset" in query:
                query["offset"] = "1"
            else:
                query["page"] = "2"
        status, page = _request(port, path+"?"+urlencode(query), session=session)
        sample = _rows(shape,page)
        if status != "pass" or not isinstance(sample,list) or len(sample) != 1 or compare(shape,page) != "pass":
            return "page_size_ignored"
        if isinstance(rows[index], dict) and "id" in rows[index] and (
                not isinstance(sample[0],dict) or sample[0].get("id") != rows[index]["id"]):
            return "page_position_ignored"
    return "pass"


def _search_reads(port, path, shape, params, data, session):
    # Query only the disposable app. Never replay a target value or use a captured query.
    key = shape["search_param"]
    rows = _rows(shape,data)
    if key not in SEARCH or not COLLECTION.fullmatch(path) or not isinstance(rows,list):
        return "needs_query_context"
    for field in ("name","title","label"):
        values = [row.get(field) for row in rows[:30] if isinstance(row,dict)]
        if len(values) < 2 or any(not isinstance(v,str) or not re.fullmatch(r"[a-zA-Z0-9 -]{2,50}",v) for v in values):
            continue
        value = max(values, key=len)
        if all(value.casefold() in v.casefold() for v in values):
            continue
        for term in (value, "sf"+secrets.token_hex(12)):
            route = path + "?" + urlencode({**params, key:term})
            status, result = _request(port,route,session=session)
            sample = _rows(shape,result)
            if status != "pass" or not isinstance(sample,list):
                return "search_read_failed"
            if term == value:
                if (not sample or len(sample) >= len(rows) or compare(shape,result) != "pass"
                        or not any(isinstance(row,dict) and row.get(field) == term for row in sample)):
                    return "search_filter_ignored"
            elif sample:
                return "search_filter_ignored"
        return "pass"
    return "needs_search_samples"


def _create(port, path, route, shape, readback, sessions, initial, inspect_row, params):
    create = shape["create"]
    fields = create["fields"]
    if (not readback or not _creatable(fields) or not isinstance(initial, list)
            or not COLLECTION.fullmatch(path)):
        return "needs_isolated_readback"
    def sample():
        marker = "sf" + secrets.token_hex(12)
        return marker, {key: marker if key in TEXT else bool(secrets.randbits(1)) if key in FLAGS
                        else secrets.randbelow(95)+1 for key in fields}

    sentinel = None
    search = shape.get("search_param")
    if search and search not in SEARCH:
        return "needs_query_context"
    mutating = shape.get("patch") or shape.get("delete")
    if mutating or search or (len(initial) == 0 and params.keys() & {"limit","pageSize"}):
        if mutating and not inspect_row:
            return "needs_isolated_readback"
        saved_marker, sentinel = sample()
        result, _ = _request(port, path, sentinel, create["status"], session=sessions[0])
        if result != "pass" or not readback(path, saved_marker):
            return "control_row_failed"
    marker, payload = sample()
    result, _ = _request(port, path, payload, create["status"], session=sessions[0])
    if result != "pass":
        return "create_" + result
    result, data = _request(port, route, session=sessions[0])
    if result == "pass":
        result = compare(shape, data)
    if result != "pass":
        return "readback_" + result
    paged = _paging(port,path,shape,params,data,sessions[0])
    if paged != "pass":
        return paged
    data = _rows(shape,data)
    if not isinstance(data,list):
        return "readback_wrong_root"
    matched = [row for row in data if isinstance(row, dict) and all(
        row.get(k) == v and type(row.get(k)) is type(v) for k,v in payload.items())]
    if len(matched) != 1:
        return "create_not_visible"
    if sessions[1]:
        other, rows = _request(port, route, session=sessions[1])
        if other != "pass" or not isinstance(_rows(shape,rows), list) or marker in json.dumps(rows):
            return "tenant_isolation_unverified"
    if not readback(path, marker):
        return "create_not_persisted"
    if search:
        for token in (marker, saved_marker):
            uri = path + "?" + urlencode({**params,search:token})
            status, matches = _request(port, uri, session=sessions[0])
            subset = _rows(shape,matches)
            if (status != "pass" or not isinstance(subset,list) or len(subset) != 1
                    or compare(shape,matches) != "pass" or token not in json.dumps(subset)):
                return "search_filter_ignored"
    if not mutating:
        return "pass"
    # Only an ID belonging to the freshly generated marker in the disposable DB can be used.
    record = matched[0].get("id")
    if (not inspect_row or type(record) not in (str,int) or not ITEM_ID.fullmatch(str(record))
            or any(isinstance(r, dict) and str(r.get("id")) == str(record) for r in initial)
            or not inspect_row(path, record, payload)):
        return "unsafe_item_reference"
    controls = [row.get("id") for row in data if isinstance(row,dict) and
                all(row.get(k) == v for k,v in sentinel.items())]
    if (len(controls) != 1 or type(controls[0]) not in (int,str) or str(controls[0]) == str(record)
            or not inspect_row(path, controls[0], sentinel)):
        return "control_row_failed"
    item = path + "/" + str(record)
    for op in ("patch", "delete"):
        spec = shape.get(op)
        if not spec:
            continue
        body = None
        if op == "patch":
            updated = spec["fields"]
            if not _writable(updated) or not updated.keys() <= fields.keys():
                return "unsafe_item_fields"
            body = {k: "sf" + secrets.token_hex(12) if k in TEXT else
                    not payload[k] if k in FLAGS else payload[k]+1 for k in updated}
            payload.update(body)
        result, _ = _request(port, item, body, spec["status"], session=sessions[0], method=op.upper())
        if result != "pass":
            return op + "_" + result
        status, response = _request(port, route, session=sessions[0])
        rows = _rows(shape,response)
        if status != "pass" or not isinstance(rows, list) or (rows and compare(shape,response) != "pass"):
            return op + "_readback_failed"
        current = [r for r in rows if isinstance(r,dict) and str(r.get("id")) == str(record)]
        if op == "patch":
            if len(current) != 1 or not all(current[0].get(k) == v for k,v in payload.items()):
                return "patch_not_visible"
        elif current or marker in json.dumps(rows):
            return "delete_not_visible"
        if not any(isinstance(r,dict) and r.get("id") == controls[0] and all(
                r.get(k) == v for k,v in sentinel.items()) for r in rows) or not inspect_row(path, controls[0], sentinel):
            return op + "_affected_other_rows"
        if not inspect_row(path, record, payload if op == "patch" else None):
            return op + "_not_persisted"
    return "pass"


def verify(url, contracts, *, readback=None, inspect_row=None):
    match = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})", url)
    results = dict.fromkeys(contracts, "not_checked")
    if not match or not 0 < int(match[1]) <= 65535:
        return results
    port = int(match[1])
    accounts = None
    for path, shape in list(contracts.items())[:20]:
        if not safe(path):
            continue
        try:
            if shape.get("query_omitted"):
                results[path] = "needs_query_context"
                continue
            params = {k:SYNTHETIC[k] for k in shape.get("synthetic_params") or []}
            route = path + ("?" + urlencode(params) if params else "")
            sessions = (None,None)
            result, data = _request(port, route)
            # Only the trusted caller inside _checked_verify_server supplies a readback callback.
            if result == "needs_test_session" and readback:
                if accounts is None:
                    accounts = ()
                    try:
                        deadline = time.monotonic() + 12
                        pair = tuple(mission_probes.Client(url, deadline) for _ in range(2))
                        if pair[0].prefix != pair[1].prefix and pair[0].cookie != pair[1].cookie:
                            accounts = pair
                    except (mission_probes.Failure, OSError, http.client.HTTPException, ValueError,
                            KeyError, TypeError, AttributeError, RecursionError):
                        pass
                if accounts:
                    sessions = accounts
                    result, data = _request(port, route, session=sessions[0])
            if result == "pass" and not (data == [] and shape.get("create") and shape["root"] == "array"):
                result = compare(shape, data)
            if result == "pass":
                result = _paging(port,path,shape,params,data,sessions[0])
            if result == "pass" and shape.get("create"):
                result = _create(port, path, route, shape, readback, sessions, _rows(shape,data), inspect_row, params)
            elif result == "pass" and shape.get("search_param"):
                result = _search_reads(port,path,shape,params,data,sessions[0])
            results[path] = result
        except (ValueError, OSError, TypeError, KeyError, AttributeError, RecursionError, http.client.HTTPException) as exc:
            results[path] = type(exc).__name__
    return results


def focus(mission, iterations):
    """Rotate through failed contracts before retrying. Never recommend removing access checks."""
    history = [(item.get("artifacts") or {}).get("checks") or {} for item in iterations[:100]]
    latest = history[0] if history else {}
    pending = missing(mission, latest)
    if not pending:
        return None
    attempts = {}
    for path in pending:
        attempts[path] = 0
        for check in history:
            if (check.get("response_contracts") or {}).get(path) == "pass":
                break
            if check.get("schema_focus") == path and path in (check.get("response_contracts") or {}):
                attempts[path] += 1
    path = min(pending, key=attempts.get)
    return path, attempts[path], (latest.get("response_contracts") or {}).get(path, "no_probe")


def missing(mission, checks):
    results = checks.get("response_contracts") if isinstance(checks, dict) else None
    return [path for path in required(mission) if not isinstance(results, dict) or results.get(path) != "pass"]
