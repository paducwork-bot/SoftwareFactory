#!/usr/bin/env python3
"""
Software Factory — Google Workspace OAuth2 Local MCP Server
===========================================================
Zero-external-dependency stdio JSON-RPC 2.0 MCP server (Python stdlib only)
covering Google Drive, Docs, Sheets, Slides, and Calendar using the SAME shared
Google OAuth2 App & per-account refresh_token vault managed by `gmail_mcp.py`
in `dashboard/data/tool-connectors-config.json` (chmod 0600 on WD_BLACK).

Security:
  - Reads OAuth credentials & tokens strictly from SoftwareFactory's chmod-600
    vault via `gmail_mcp` helpers (never duplicates secrets into agent configs).
  - Automatic access_token refresh with flock-protected 0600 persistence.
  - Never exposes access_token, refresh_token, or client_secret in outputs/logs.
  - All mutating tools (`WRITE_TOOL_NAMES`) require `GOOGLE_ALLOW_WORKSPACE_WRITE=true`
    on the target profile AND the matching non-readonly OAuth scope.
  - Strict ID/path-segment sanitization and URL-encoding on every Google API call.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import signal
import sys
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import gmail_mcp as _gm  # noqa: E402

DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
DOCS_API_BASE = "https://docs.googleapis.com/v1"
SHEETS_API_BASE = "https://sheets.googleapis.com/v4"
SLIDES_API_BASE = "https://slides.googleapis.com/v1"
CALENDAR_API_BASE = "https://www.googleapis.com/calendar/v3"

MAX_RESPONSE_BYTES = 10 * 1024 * 1024  # 10 MB cap for exports/downloads
DEFAULT_MAX_CHARS = 40_000
HARD_MAX_CHARS = 100_000

WRITE_TOOL_NAMES: frozenset[str] = frozenset({
    "gws_drive_mkdir",
    "gws_drive_rename_or_move",
    "gws_drive_trash",
    "gws_docs_create",
    "gws_docs_append_text",
    "gws_docs_replace_text",
    "gws_sheets_create",
    "gws_sheets_update_values",
    "gws_sheets_append_values",
    "gws_slides_create",
    "gws_slides_replace_text",
    "gws_calendar_create_event",
    "gws_calendar_delete_event",
})

_ID_FORBIDDEN_RE = re.compile(r"[\x00-\x1f\x7f/\\?#\s]")
_CALENDAR_ID_FORBIDDEN_RE = re.compile(r"[\x00-\x1f\x7f/\\?#]")


def _clean_id(raw: Any, label: str = "id") -> str:
    val = str(raw or "").strip()
    if not val or val in (".", "..") or _ID_FORBIDDEN_RE.search(val):
        raise ValueError(f"Tham số `{label}` không hợp lệ.")
    return val


def _clean_calendar_id(raw: Any) -> str:
    val = str(raw or "primary").strip() or "primary"
    if val in (".", "..") or _CALENDAR_ID_FORBIDDEN_RE.search(val):
        raise ValueError("Tham số `calendar_id` không hợp lệ.")
    return val


def _escape_drive_q_literal(text: str) -> str:
    return text.replace("\\", "\\\\").replace("'", "\\'")


def _clamp_chars(val: Any) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        return DEFAULT_MAX_CHARS
    return max(200, min(HARD_MAX_CHARS, n))


def _clamp_results(val: Any, default: int = 20, max_val: int = 100) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        return default
    return max(1, min(max_val, n))


def summarize_workspace_scopes(scopes_raw: str) -> dict[str, str]:
    """Return access level ('write' | 'readonly' | 'none') per Google service from a scope string."""
    tokens = {s.strip() for s in str(scopes_raw or "").split() if s.strip()}

    def _lvl(write_set: set[str], read_set: set[str]) -> str:
        if tokens & write_set:
            return "write"
        if tokens & read_set:
            return "readonly"
        return "none"

    return {
        "gmail": _lvl(
            {
                "https://www.googleapis.com/auth/gmail.modify",
                "https://www.googleapis.com/auth/gmail.send",
                "https://www.googleapis.com/auth/gmail.compose",
                "https://mail.google.com/",
            },
            {"https://www.googleapis.com/auth/gmail.readonly"},
        ),
        "drive": _lvl(
            {"https://www.googleapis.com/auth/drive", "https://www.googleapis.com/auth/drive.file"},
            {"https://www.googleapis.com/auth/drive.readonly", "https://www.googleapis.com/auth/drive.metadata.readonly"},
        ),
        "docs": _lvl(
            {"https://www.googleapis.com/auth/documents"},
            {"https://www.googleapis.com/auth/documents.readonly"},
        ),
        "sheets": _lvl(
            {"https://www.googleapis.com/auth/spreadsheets"},
            {"https://www.googleapis.com/auth/spreadsheets.readonly"},
        ),
        "slides": _lvl(
            {"https://www.googleapis.com/auth/presentations"},
            {"https://www.googleapis.com/auth/presentations.readonly"},
        ),
        "calendar": _lvl(
            {"https://www.googleapis.com/auth/calendar", "https://www.googleapis.com/auth/calendar.events"},
            {"https://www.googleapis.com/auth/calendar.readonly", "https://www.googleapis.com/auth/calendar.events.readonly"},
        ),
    }


def has_any_workspace_scope(scopes_raw: str) -> bool:
    caps = summarize_workspace_scopes(scopes_raw)
    return any(caps[k] != "none" for k in ("drive", "docs", "sheets", "slides", "calendar"))


def _resolve_workspace_context(account: str = "") -> dict[str, Any]:
    """Resolve a Google OAuth account via `gmail_mcp` and attach Workspace write-gate metadata."""
    ctx = _gm._resolve_account_context(account)
    allow_write = False
    pid = str(ctx.get("profile_id") or "").strip()
    if pid:
        _, profiles, _ = _gm._get_gmail_connector_cfg()
        prof = next((p for p in profiles if str(p.get("id") or "") == pid), None)
        if isinstance(prof, dict):
            pe = prof.get("env_overrides") if isinstance(prof.get("env_overrides"), dict) else {}
            if "GOOGLE_ALLOW_WORKSPACE_WRITE" in pe:
                allow_write = _gm._truthy(pe.get("GOOGLE_ALLOW_WORKSPACE_WRITE"))
            else:
                allow_write = False
    else:
        allow_write = _gm._truthy(os.environ.get("GOOGLE_ALLOW_WORKSPACE_WRITE"))
    caps = summarize_workspace_scopes(str(ctx.get("scopes") or ""))
    ctx["allow_workspace_write"] = allow_write
    ctx["capabilities"] = caps
    return ctx


def _require_scope(ctx: dict[str, Any], service: str, *, write: bool = False) -> None:
    if write and not bool(ctx.get("allow_workspace_write")):
        em = ctx.get("email") or ctx.get("profile_id") or "default"
        raise PermissionError(
            f"Tài khoản `{em}` đang khóa quyền ghi Google Workspace (`GOOGLE_ALLOW_WORKSPACE_WRITE=false`). "
            "Hãy bật quyền ghi trong Dashboard → Tools & MCP → Gmail / Google Workspace."
        )
    caps = ctx.get("capabilities") or summarize_workspace_scopes(str(ctx.get("scopes") or ""))
    lvl = caps.get(service, "none")
    if write and lvl != "write":
        raise PermissionError(
            f"Tài khoản `{ctx.get('email') or ctx.get('profile_id')}` thiếu quyền ghi `{service}` (hiện có: `{lvl}`). "
            "Hãy bấm '↻ OAuth lại' với mức `workspace_full` (Full Google) trong Dashboard → Tools & MCP."
        )
    if not write and lvl == "none":
        raise PermissionError(
            f"Tài khoản `{ctx.get('email') or ctx.get('profile_id')}` chưa được cấp scope `{service}`. "
            "Hãy bấm '↻ OAuth lại' với mức `workspace_full` hoặc `workspace_readonly` trong Dashboard → Tools & MCP."
        )


def _google_api_call(
    ctx: dict[str, Any],
    method: str,
    url: str,
    *,
    query: dict[str, Any] | list[tuple[str, str]] | None = None,
    json_body: dict[str, Any] | None = None,
    expect_text: bool = False,
    timeout: float = 25.0,
) -> Any:
    full_url = url
    if query:
        qs = urllib.parse.urlencode(query, doseq=True)
        full_url = f"{url}?{qs}"

    for attempt in range(2):
        token = _gm._ensure_access_token(ctx, force_refresh=(attempt == 1))
        secrets_to_hide = [token, str(ctx.get("refresh_token") or ""), str(ctx.get("client_secret") or "")]
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "*/*" if expect_text else "application/json",
            "User-Agent": "SoftwareFactory-Workspace-MCP/1.0",
        }
        data: bytes | None = None
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"

        req = urllib.request.Request(full_url, data=data, headers=headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_bytes = resp.read(MAX_RESPONSE_BYTES + 1)
                truncated_bytes = len(raw_bytes) > MAX_RESPONSE_BYTES
                if truncated_bytes:
                    raw_bytes = raw_bytes[:MAX_RESPONSE_BYTES]
                raw_text = raw_bytes.decode("utf-8", errors="replace")
                if expect_text:
                    return raw_text, truncated_bytes
                return json.loads(raw_text) if raw_text.strip() else {}
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and attempt == 0 and ctx.get("refresh_token"):
                continue
            raw_err = exc.read(16_384).decode("utf-8", errors="replace") if exc.fp else str(exc)
            err_msg = raw_err
            try:
                ej = json.loads(raw_err)
                err_obj = ej.get("error") if isinstance(ej, dict) else None
                if isinstance(err_obj, dict):
                    err_msg = str(err_obj.get("message") or raw_err)
                elif isinstance(err_obj, str):
                    err_msg = str(ej.get("error_description") or err_obj)
            except Exception:
                pass
            raise RuntimeError(
                f"Google API error (HTTP {exc.code}): {_gm._redact_secret(err_msg[:600], secrets_to_hide)}"
            ) from None
        except Exception as exc:
            raise RuntimeError(
                f"Google API request failed: {_gm._redact_secret(str(exc)[:400], secrets_to_hide)}"
            ) from None
    raise RuntimeError("Google API authentication retry exhausted.")


# ── Account & Identity Tools ─────────────────────────────────────────────

def _tool_list_accounts(_args: dict[str, Any]) -> dict[str, Any]:
    _, profiles, default_id = _gm._get_gmail_connector_cfg()
    items: list[dict[str, Any]] = []
    for p in profiles:
        pe = p.get("env_overrides") if isinstance(p.get("env_overrides"), dict) else {}
        scopes = str(pe.get("GMAIL_SCOPES") or "").strip()
        acct_type = str(p.get("account_type") or "gmail_oauth")
        has_refresh = bool(str(pe.get("GMAIL_REFRESH_TOKEN") or "").strip() not in ("", _gm.MASK_SENTINEL))
        has_access = bool(str(pe.get("GMAIL_ACCESS_TOKEN") or "").strip() not in ("", _gm.MASK_SENTINEL))
        caps = summarize_workspace_scopes(scopes)
        ws_ready = (has_refresh or has_access) and has_any_workspace_scope(scopes)
        items.append({
            "profile_id": str(p.get("id") or ""),
            "label": str(p.get("label") or p.get("id") or ""),
            "email": str(p.get("identity") or pe.get("GMAIL_EMAIL") or ""),
            "enabled": bool(p.get("enabled", True)),
            "is_default": str(p.get("id") or "") == default_id,
            "auth_source": "antigravity_plugin" if (acct_type == "agy_plugin" and not has_refresh and not has_access) else "local_oauth",
            "has_refresh_token": has_refresh,
            "workspace_ready": ws_ready,
            "allow_workspace_write": _gm._truthy(pe.get("GOOGLE_ALLOW_WORKSPACE_WRITE")),
            "capabilities": caps,
        })
    return {"ok": True, "count": len(items), "accounts": items}


def _tool_whoami(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    caps = ctx["capabilities"]
    user_info: dict[str, Any] = {}
    storage_quota: dict[str, Any] = {}
    verified_via = "userinfo"

    if caps.get("drive") != "none":
        about = _google_api_call(
            ctx,
            "GET",
            f"{DRIVE_API_BASE}/about",
            query={"fields": "user(displayName,emailAddress),storageQuota(limit,usage,usageInDrive)"},
            timeout=15.0,
        )
        user_info = about.get("user") if isinstance(about.get("user"), dict) else {}
        storage_quota = about.get("storageQuota") if isinstance(about.get("storageQuota"), dict) else {}
        verified_via = "drive.about"
    else:
        ui = _google_api_call(ctx, "GET", _gm.GOOGLE_USERINFO_URL, timeout=15.0)
        if isinstance(ui, dict):
            user_info = {"emailAddress": ui.get("email") or "", "displayName": ui.get("name") or ""}

    return {
        "ok": True,
        "profile_id": ctx.get("profile_id") or "",
        "email": str(user_info.get("emailAddress") or ctx.get("email") or ""),
        "display_name": str(user_info.get("displayName") or ""),
        "verified_via": verified_via,
        "has_refresh_token": bool(ctx.get("refresh_token")),
        "allow_workspace_write": bool(ctx.get("allow_workspace_write")),
        "workspace_ready": has_any_workspace_scope(str(ctx.get("scopes") or "")),
        "capabilities": caps,
        "storage_quota": storage_quota,
    }


# ── Google Drive Tools ───────────────────────────────────────────────────

def _tool_drive_list(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "drive", write=False)
    clauses: list[str] = []
    if not bool(args.get("include_trashed", False)):
        clauses.append("trashed = false")
    folder_id = str(args.get("folder_id") or "").strip()
    if folder_id:
        fid = _clean_id(folder_id, "folder_id")
        clauses.append(f"'{_escape_drive_q_literal(fid)}' in parents")
    name_contains = str(args.get("name_contains") or "").strip()
    if name_contains:
        clauses.append(f"name contains '{_escape_drive_q_literal(name_contains)}'")
    raw_q = str(args.get("query") or "").strip()
    if raw_q:
        clauses.append(f"({raw_q})")
    page_size = _clamp_results(args.get("max_results"), default=20, max_val=100)
    data = _google_api_call(
        ctx,
        "GET",
        f"{DRIVE_API_BASE}/files",
        query={
            "q": " and ".join(clauses),
            "pageSize": str(page_size),
            "orderBy": str(args.get("order_by") or "modifiedTime desc"),
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "fields": "nextPageToken,files(id,name,mimeType,size,modifiedTime,webViewLink,parents,trashed)",
        },
    )
    files = data.get("files") if isinstance(data, dict) else []
    return {
        "ok": True,
        "account": ctx.get("email") or ctx.get("profile_id"),
        "count": len(files or []),
        "files": files or [],
        "next_page_token": str(data.get("nextPageToken") or "") if isinstance(data, dict) else "",
    }


def _tool_drive_get_metadata(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "drive", write=False)
    fid = _clean_id(args.get("file_id"), "file_id")
    data = _google_api_call(
        ctx,
        "GET",
        f"{DRIVE_API_BASE}/files/{urllib.parse.quote(fid, safe='')}",
        query={
            "supportsAllDrives": "true",
            "fields": "id,name,mimeType,size,createdTime,modifiedTime,webViewLink,parents,trashed,owners(displayName,emailAddress),capabilities(canEdit,canComment,canShare)",
        },
    )
    return {"ok": True, "file": data}


def _tool_drive_export_text(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "drive", write=False)
    fid = _clean_id(args.get("file_id"), "file_id")
    max_chars = _clamp_chars(args.get("max_chars"))
    meta = _google_api_call(
        ctx,
        "GET",
        f"{DRIVE_API_BASE}/files/{urllib.parse.quote(fid, safe='')}",
        query={"supportsAllDrives": "true", "fields": "id,name,mimeType,size"},
    )
    mime = str(meta.get("mimeType") or "")
    target_mime = str(args.get("mime_type") or "").strip()
    if mime.startswith("application/vnd.google-apps."):
        if not target_mime:
            target_mime = "text/csv" if mime.endswith(".spreadsheet") else "text/plain"
        text, trunc_b = _google_api_call(
            ctx,
            "GET",
            f"{DRIVE_API_BASE}/files/{urllib.parse.quote(fid, safe='')}/export",
            query={"mimeType": target_mime},
            expect_text=True,
        )
    else:
        text, trunc_b = _google_api_call(
            ctx,
            "GET",
            f"{DRIVE_API_BASE}/files/{urllib.parse.quote(fid, safe='')}",
            query={"alt": "media", "supportsAllDrives": "true"},
            expect_text=True,
        )
        target_mime = mime or "text/plain"
    truncated = bool(trunc_b or len(text) > max_chars)
    return {
        "ok": True,
        "file_id": fid,
        "name": str(meta.get("name") or ""),
        "source_mime_type": mime,
        "exported_mime_type": target_mime,
        "truncated": truncated,
        "content": text[:max_chars],
    }


def _tool_drive_mkdir(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "drive", write=True)
    name = str(args.get("name") or "").strip()
    if not name:
        raise ValueError("Tham số `name` không được để trống.")
    body: dict[str, Any] = {"name": name, "mimeType": "application/vnd.google-apps.folder"}
    parent_id = str(args.get("parent_id") or "").strip()
    if parent_id:
        body["parents"] = [_clean_id(parent_id, "parent_id")]
    data = _google_api_call(
        ctx,
        "POST",
        f"{DRIVE_API_BASE}/files",
        query={"supportsAllDrives": "true", "fields": "id,name,mimeType,webViewLink,parents"},
        json_body=body,
    )
    return {"ok": True, "folder": data}


def _tool_drive_rename_or_move(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "drive", write=True)
    fid = _clean_id(args.get("file_id"), "file_id")
    body: dict[str, Any] = {}
    new_name = str(args.get("new_name") or "").strip()
    if new_name:
        body["name"] = new_name
    query: dict[str, Any] = {
        "supportsAllDrives": "true",
        "fields": "id,name,mimeType,webViewLink,parents",
    }
    add_p = str(args.get("add_parent_id") or "").strip()
    rem_p = str(args.get("remove_parent_id") or "").strip()
    if add_p:
        query["addParents"] = _clean_id(add_p, "add_parent_id")
    if rem_p:
        query["removeParents"] = _clean_id(rem_p, "remove_parent_id")
    if not body and not add_p and not rem_p:
        raise ValueError("Cần truyền ít nhất `new_name`, `add_parent_id`, hoặc `remove_parent_id`.")
    data = _google_api_call(
        ctx,
        "PATCH",
        f"{DRIVE_API_BASE}/files/{urllib.parse.quote(fid, safe='')}",
        query=query,
        json_body=body,
    )
    return {"ok": True, "file": data}


def _tool_drive_trash(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "drive", write=True)
    fid = _clean_id(args.get("file_id"), "file_id")
    trashed = bool(args.get("trashed", True))
    data = _google_api_call(
        ctx,
        "PATCH",
        f"{DRIVE_API_BASE}/files/{urllib.parse.quote(fid, safe='')}",
        query={"supportsAllDrives": "true", "fields": "id,name,trashed"},
        json_body={"trashed": trashed},
    )
    return {"ok": True, "file": data}


# ── Google Docs Tools ────────────────────────────────────────────────────

def _extract_docs_text(doc: dict[str, Any]) -> tuple[str, int]:
    body = doc.get("body") if isinstance(doc.get("body"), dict) else {}
    content = body.get("content") if isinstance(body.get("content"), list) else []
    chunks: list[str] = []
    end_idx = 1

    def _walk_elements(elements: list[Any]) -> None:
        for el in elements:
            if not isinstance(el, dict):
                continue
            if "paragraph" in el and isinstance(el["paragraph"], dict):
                for pe in el["paragraph"].get("elements") or []:
                    tr = pe.get("textRun") if isinstance(pe, dict) else None
                    if isinstance(tr, dict) and tr.get("content"):
                        chunks.append(str(tr["content"]))
            elif "table" in el and isinstance(el["table"], dict):
                for row in el["table"].get("tableRows") or []:
                    if isinstance(row, dict):
                        for cell in row.get("tableCells") or []:
                            if isinstance(cell, dict):
                                _walk_elements(cell.get("content") or [])
                        chunks.append("\n")

    _walk_elements(content)
    for el in content:
        if isinstance(el, dict) and isinstance(el.get("endIndex"), int):
            end_idx = max(end_idx, int(el["endIndex"]))
    return "".join(chunks), max(1, end_idx - 1)


def _tool_docs_get(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "docs", write=False)
    did = _clean_id(args.get("document_id"), "document_id")
    max_chars = _clamp_chars(args.get("max_chars"))
    doc = _google_api_call(ctx, "GET", f"{DOCS_API_BASE}/documents/{urllib.parse.quote(did, safe='')}")
    text, end_index = _extract_docs_text(doc if isinstance(doc, dict) else {})
    return {
        "ok": True,
        "document_id": did,
        "title": str(doc.get("title") or "") if isinstance(doc, dict) else "",
        "revision_id": str(doc.get("revisionId") or "") if isinstance(doc, dict) else "",
        "end_index": end_index,
        "truncated": len(text) > max_chars,
        "text": text[:max_chars],
    }


def _tool_docs_create(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "docs", write=True)
    title = str(args.get("title") or "").strip() or "Untitled Document"
    doc = _google_api_call(ctx, "POST", f"{DOCS_API_BASE}/documents", json_body={"title": title})
    did = str(doc.get("documentId") or "")
    initial_text = str(args.get("initial_text") or "")
    if did and initial_text:
        _google_api_call(
            ctx,
            "POST",
            f"{DOCS_API_BASE}/documents/{urllib.parse.quote(did, safe='')}:batchUpdate",
            json_body={"requests": [{"insertText": {"location": {"index": 1}, "text": initial_text}}]},
        )
    folder_id = str(args.get("folder_id") or "").strip()
    if did and folder_id and (ctx.get("capabilities") or {}).get("drive") == "write":
        fid = _clean_id(folder_id, "folder_id")
        meta = _google_api_call(
            ctx,
            "GET",
            f"{DRIVE_API_BASE}/files/{urllib.parse.quote(did, safe='')}",
            query={"supportsAllDrives": "true", "fields": "parents"},
        )
        prev_parents = ",".join(meta.get("parents") or []) if isinstance(meta, dict) else ""
        q = {"addParents": fid, "supportsAllDrives": "true"}
        if prev_parents:
            q["removeParents"] = prev_parents
        _google_api_call(ctx, "PATCH", f"{DRIVE_API_BASE}/files/{urllib.parse.quote(did, safe='')}", query=q, json_body={})
    return {
        "ok": True,
        "document_id": did,
        "title": str(doc.get("title") or title),
        "url": f"https://docs.google.com/document/d/{did}/edit" if did else "",
    }


def _tool_docs_append_text(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "docs", write=True)
    did = _clean_id(args.get("document_id"), "document_id")
    text = str(args.get("text") or "")
    if not text:
        raise ValueError("Tham số `text` không được để trống.")
    doc = _google_api_call(ctx, "GET", f"{DOCS_API_BASE}/documents/{urllib.parse.quote(did, safe='')}")
    _, insert_idx = _extract_docs_text(doc if isinstance(doc, dict) else {})
    _google_api_call(
        ctx,
        "POST",
        f"{DOCS_API_BASE}/documents/{urllib.parse.quote(did, safe='')}:batchUpdate",
        json_body={"requests": [{"insertText": {"location": {"index": insert_idx}, "text": text}}]},
    )
    return {"ok": True, "document_id": did, "inserted_at_index": insert_idx, "chars_appended": len(text)}


def _tool_docs_replace_text(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "docs", write=True)
    did = _clean_id(args.get("document_id"), "document_id")
    find_text = str(args.get("find_text") or "")
    if not find_text:
        raise ValueError("Tham số `find_text` không được để trống.")
    replace_text = str(args.get("replace_text") or "")
    resp = _google_api_call(
        ctx,
        "POST",
        f"{DOCS_API_BASE}/documents/{urllib.parse.quote(did, safe='')}:batchUpdate",
        json_body={
            "requests": [{
                "replaceAllText": {
                    "containsText": {"text": find_text, "matchCase": bool(args.get("match_case", True))},
                    "replaceText": replace_text,
                }
            }]
        },
    )
    replies = resp.get("replies") if isinstance(resp, dict) else []
    changed = 0
    if replies and isinstance(replies[0], dict):
        changed = int(((replies[0].get("replaceAllText") or {}).get("occurrencesChanged")) or 0)
    return {"ok": True, "document_id": did, "occurrences_changed": changed}


# ── Google Sheets Tools ──────────────────────────────────────────────────

def _tool_sheets_get_metadata(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "sheets", write=False)
    sid = _clean_id(args.get("spreadsheet_id"), "spreadsheet_id")
    data = _google_api_call(
        ctx,
        "GET",
        f"{SHEETS_API_BASE}/spreadsheets/{urllib.parse.quote(sid, safe='')}",
        query={"fields": "spreadsheetId,spreadsheetUrl,properties(title,locale,timeZone),sheets.properties(sheetId,title,index,gridProperties)"},
    )
    return {"ok": True, "spreadsheet": data}


def _tool_sheets_read_values(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "sheets", write=False)
    sid = _clean_id(args.get("spreadsheet_id"), "spreadsheet_id")
    rng = str(args.get("range") or "").strip()
    if not rng or "\x00" in rng:
        raise ValueError("Tham số `range` không được để trống (vd: `Sheet1!A1:D20`).")
    data = _google_api_call(
        ctx,
        "GET",
        f"{SHEETS_API_BASE}/spreadsheets/{urllib.parse.quote(sid, safe='')}/values/{urllib.parse.quote(rng, safe='')}",
    )
    values = data.get("values") if isinstance(data, dict) else []
    return {
        "ok": True,
        "spreadsheet_id": sid,
        "range": str(data.get("range") or rng) if isinstance(data, dict) else rng,
        "row_count": len(values or []),
        "values": values or [],
    }


def _tool_sheets_create(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "sheets", write=True)
    title = str(args.get("title") or "").strip() or "Untitled Spreadsheet"
    body: dict[str, Any] = {"properties": {"title": title}}
    raw_titles = args.get("sheet_titles")
    if isinstance(raw_titles, list) and raw_titles:
        body["sheets"] = [{"properties": {"title": str(t).strip()[:100]}} for t in raw_titles[:20] if str(t).strip()]
    data = _google_api_call(ctx, "POST", f"{SHEETS_API_BASE}/spreadsheets", json_body=body)
    sid = str(data.get("spreadsheetId") or "")
    return {
        "ok": True,
        "spreadsheet_id": sid,
        "title": title,
        "url": str(data.get("spreadsheetUrl") or (f"https://docs.google.com/spreadsheets/d/{sid}/edit" if sid else "")),
    }


def _validate_sheet_values(raw: Any) -> list[list[Any]]:
    if not isinstance(raw, list) or not all(isinstance(r, list) for r in raw):
        raise ValueError("Tham số `values` phải là mảng 2 chiều (list of rows).")
    return raw


def _tool_sheets_update_values(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "sheets", write=True)
    sid = _clean_id(args.get("spreadsheet_id"), "spreadsheet_id")
    rng = str(args.get("range") or "").strip()
    if not rng or "\x00" in rng:
        raise ValueError("Tham số `range` không được để trống.")
    values = _validate_sheet_values(args.get("values"))
    vio = str(args.get("value_input_option") or "USER_ENTERED").strip().upper()
    if vio not in ("USER_ENTERED", "RAW"):
        vio = "USER_ENTERED"
    data = _google_api_call(
        ctx,
        "PUT",
        f"{SHEETS_API_BASE}/spreadsheets/{urllib.parse.quote(sid, safe='')}/values/{urllib.parse.quote(rng, safe='')}",
        query={"valueInputOption": vio},
        json_body={"range": rng, "values": values},
    )
    return {
        "ok": True,
        "spreadsheet_id": sid,
        "updated_range": str(data.get("updatedRange") or rng),
        "updated_rows": int(data.get("updatedRows") or 0),
        "updated_cells": int(data.get("updatedCells") or 0),
    }


def _tool_sheets_append_values(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "sheets", write=True)
    sid = _clean_id(args.get("spreadsheet_id"), "spreadsheet_id")
    rng = str(args.get("range") or "").strip()
    if not rng or "\x00" in rng:
        raise ValueError("Tham số `range` không được để trống.")
    values = _validate_sheet_values(args.get("values"))
    vio = str(args.get("value_input_option") or "USER_ENTERED").strip().upper()
    if vio not in ("USER_ENTERED", "RAW"):
        vio = "USER_ENTERED"
    data = _google_api_call(
        ctx,
        "POST",
        f"{SHEETS_API_BASE}/spreadsheets/{urllib.parse.quote(sid, safe='')}/values/{urllib.parse.quote(rng, safe='')}:append",
        query={"valueInputOption": vio, "insertDataOption": "INSERT_ROWS"},
        json_body={"values": values},
    )
    upd = data.get("updates") if isinstance(data.get("updates"), dict) else {}
    return {
        "ok": True,
        "spreadsheet_id": sid,
        "updated_range": str(upd.get("updatedRange") or rng),
        "updated_rows": int(upd.get("updatedRows") or 0),
        "updated_cells": int(upd.get("updatedCells") or 0),
    }


# ── Google Slides Tools ──────────────────────────────────────────────────

def _extract_slide_text(slide: dict[str, Any]) -> str:
    parts: list[str] = []
    for pe in slide.get("pageElements") or []:
        if not isinstance(pe, dict):
            continue
        shape = pe.get("shape") if isinstance(pe.get("shape"), dict) else None
        if shape and isinstance(shape.get("text"), dict):
            for te in shape["text"].get("textElements") or []:
                tr = te.get("textRun") if isinstance(te, dict) else None
                if isinstance(tr, dict) and tr.get("content"):
                    parts.append(str(tr["content"]))
    return "".join(parts).strip()


def _tool_slides_get(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "slides", write=False)
    pid = _clean_id(args.get("presentation_id"), "presentation_id")
    data = _google_api_call(ctx, "GET", f"{SLIDES_API_BASE}/presentations/{urllib.parse.quote(pid, safe='')}")
    slides_raw = data.get("slides") if isinstance(data, dict) else []
    slides_out = [
        {"index": idx + 1, "object_id": str(s.get("objectId") or ""), "text": _extract_slide_text(s)}
        for idx, s in enumerate(slides_raw or [])
        if isinstance(s, dict)
    ]
    return {
        "ok": True,
        "presentation_id": pid,
        "title": str(data.get("title") or "") if isinstance(data, dict) else "",
        "slide_count": len(slides_out),
        "slides": slides_out,
    }


def _tool_slides_create(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "slides", write=True)
    title = str(args.get("title") or "").strip() or "Untitled Presentation"
    data = _google_api_call(ctx, "POST", f"{SLIDES_API_BASE}/presentations", json_body={"title": title})
    pid = str(data.get("presentationId") or "")
    return {
        "ok": True,
        "presentation_id": pid,
        "title": str(data.get("title") or title),
        "url": f"https://docs.google.com/presentation/d/{pid}/edit" if pid else "",
    }


def _tool_slides_replace_text(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "slides", write=True)
    pid = _clean_id(args.get("presentation_id"), "presentation_id")
    find_text = str(args.get("find_text") or "")
    if not find_text:
        raise ValueError("Tham số `find_text` không được để trống.")
    resp = _google_api_call(
        ctx,
        "POST",
        f"{SLIDES_API_BASE}/presentations/{urllib.parse.quote(pid, safe='')}:batchUpdate",
        json_body={
            "requests": [{
                "replaceAllText": {
                    "containsText": {"text": find_text, "matchCase": bool(args.get("match_case", True))},
                    "replaceText": str(args.get("replace_text") or ""),
                }
            }]
        },
    )
    replies = resp.get("replies") if isinstance(resp, dict) else []
    changed = 0
    if replies and isinstance(replies[0], dict):
        changed = int(((replies[0].get("replaceAllText") or {}).get("occurrencesChanged")) or 0)
    return {"ok": True, "presentation_id": pid, "occurrences_changed": changed}


# ── Google Calendar Tools ────────────────────────────────────────────────

def _tool_calendar_list(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "calendar", write=False)
    data = _google_api_call(
        ctx,
        "GET",
        f"{CALENDAR_API_BASE}/users/me/calendarList",
        query={"fields": "items(id,summary,primary,accessRole,timeZone)"},
    )
    items = data.get("items") if isinstance(data, dict) else []
    return {"ok": True, "count": len(items or []), "calendars": items or []}


def _tool_calendar_list_events(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "calendar", write=False)
    cal_id = _clean_calendar_id(args.get("calendar_id"))
    q: dict[str, Any] = {
        "maxResults": str(_clamp_results(args.get("max_results"), default=20, max_val=100)),
        "singleEvents": "true",
        "orderBy": "startTime",
    }
    if str(args.get("time_min") or "").strip():
        q["timeMin"] = str(args["time_min"]).strip()
    if str(args.get("time_max") or "").strip():
        q["timeMax"] = str(args["time_max"]).strip()
    if str(args.get("query") or "").strip():
        q["q"] = str(args["query"]).strip()
    data = _google_api_call(
        ctx,
        "GET",
        f"{CALENDAR_API_BASE}/calendars/{urllib.parse.quote(cal_id, safe='')}/events",
        query=q,
    )
    raw_items = data.get("items") if isinstance(data, dict) else []
    events = [
        {
            "id": str(ev.get("id") or ""),
            "summary": str(ev.get("summary") or ""),
            "status": str(ev.get("status") or ""),
            "start": ev.get("start") or {},
            "end": ev.get("end") or {},
            "location": str(ev.get("location") or ""),
            "html_link": str(ev.get("htmlLink") or ""),
        }
        for ev in (raw_items or [])
        if isinstance(ev, dict)
    ]
    return {"ok": True, "calendar_id": cal_id, "count": len(events), "events": events}


def _normalize_event_time(raw: Any, tz: str = "") -> dict[str, str]:
    s = str(raw or "").strip()
    if not s:
        raise ValueError("Thiếu `start` hoặc `end` (ISO 8601 datetime hoặc YYYY-MM-DD).")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return {"date": s}
    out: dict[str, str] = {"dateTime": s}
    if tz:
        out["timeZone"] = tz
    return out


def _tool_calendar_create_event(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "calendar", write=True)
    cal_id = _clean_calendar_id(args.get("calendar_id"))
    summary = str(args.get("summary") or "").strip()
    if not summary:
        raise ValueError("Tham số `summary` không được để trống.")
    tz = str(args.get("time_zone") or "").strip()
    body: dict[str, Any] = {
        "summary": summary,
        "start": _normalize_event_time(args.get("start"), tz),
        "end": _normalize_event_time(args.get("end"), tz),
    }
    if str(args.get("description") or "").strip():
        body["description"] = str(args["description"]).strip()
    if str(args.get("location") or "").strip():
        body["location"] = str(args["location"]).strip()
    raw_att = args.get("attendees")
    if isinstance(raw_att, list) and raw_att:
        body["attendees"] = [{"email": str(a).strip()} for a in raw_att[:50] if "@" in str(a)]
    data = _google_api_call(
        ctx,
        "POST",
        f"{CALENDAR_API_BASE}/calendars/{urllib.parse.quote(cal_id, safe='')}/events",
        json_body=body,
    )
    return {
        "ok": True,
        "event_id": str(data.get("id") or ""),
        "summary": str(data.get("summary") or summary),
        "html_link": str(data.get("htmlLink") or ""),
        "start": data.get("start") or {},
        "end": data.get("end") or {},
    }


def _tool_calendar_delete_event(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_workspace_context(str(args.get("account") or ""))
    _require_scope(ctx, "calendar", write=True)
    cal_id = _clean_calendar_id(args.get("calendar_id"))
    ev_id = _clean_id(args.get("event_id"), "event_id")
    _google_api_call(
        ctx,
        "DELETE",
        f"{CALENDAR_API_BASE}/calendars/{urllib.parse.quote(cal_id, safe='')}/events/{urllib.parse.quote(ev_id, safe='')}",
    )
    return {"ok": True, "calendar_id": cal_id, "event_id": ev_id, "deleted": True}


# ── Tool Registry ────────────────────────────────────────────────────────

_ACCOUNT_PROP = {
    "type": "string",
    "description": "Optional Google account profile ID, email, or label (defaults to default local OAuth profile).",
}

TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "gws_list_accounts",
        "description": "List Google OAuth accounts in SoftwareFactory vault with Drive/Docs/Sheets/Slides/Calendar scope readiness (no secrets).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "gws_whoami",
        "description": "Verify live Google Workspace OAuth access, email identity, granted scopes, and Drive storage quota.",
        "inputSchema": {"type": "object", "properties": {"account": _ACCOUNT_PROP}},
    },
    {
        "name": "gws_drive_list",
        "description": "List or search files/folders in Google Drive (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "folder_id": {"type": "string"},
                "name_contains": {"type": "string"},
                "query": {"type": "string", "description": "Optional Drive v3 query clause."},
                "max_results": {"type": "integer", "default": 20},
                "include_trashed": {"type": "boolean", "default": False},
                "order_by": {"type": "string", "default": "modifiedTime desc"},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gws_drive_get_metadata",
        "description": "Get metadata and edit/share capabilities for a Google Drive file.",
        "inputSchema": {
            "type": "object",
            "required": ["file_id"],
            "properties": {"file_id": {"type": "string"}, "account": _ACCOUNT_PROP},
        },
    },
    {
        "name": "gws_drive_export_text",
        "description": "Export a Google Doc/Sheet/Slide or download a text file from Google Drive as UTF-8 text (bounded).",
        "inputSchema": {
            "type": "object",
            "required": ["file_id"],
            "properties": {
                "file_id": {"type": "string"},
                "mime_type": {"type": "string", "description": "e.g. text/plain, text/markdown, text/csv"},
                "max_chars": {"type": "integer", "default": 40000},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gws_drive_mkdir",
        "description": "Create a folder in Google Drive. Requires GOOGLE_ALLOW_WORKSPACE_WRITE=true.",
        "inputSchema": {
            "type": "object",
            "required": ["name"],
            "properties": {
                "name": {"type": "string"},
                "parent_id": {"type": "string"},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gws_drive_rename_or_move",
        "description": "Rename a Drive file/folder or update its parent folder. Requires GOOGLE_ALLOW_WORKSPACE_WRITE=true.",
        "inputSchema": {
            "type": "object",
            "required": ["file_id"],
            "properties": {
                "file_id": {"type": "string"},
                "new_name": {"type": "string"},
                "add_parent_id": {"type": "string"},
                "remove_parent_id": {"type": "string"},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gws_drive_trash",
        "description": "Move a Drive file to Trash (or restore with trashed=false). Requires GOOGLE_ALLOW_WORKSPACE_WRITE=true.",
        "inputSchema": {
            "type": "object",
            "required": ["file_id"],
            "properties": {
                "file_id": {"type": "string"},
                "trashed": {"type": "boolean", "default": True},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gws_docs_get",
        "description": "Read a Google Doc title and extracted plain text.",
        "inputSchema": {
            "type": "object",
            "required": ["document_id"],
            "properties": {
                "document_id": {"type": "string"},
                "max_chars": {"type": "integer", "default": 40000},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gws_docs_create",
        "description": "Create a new Google Doc with optional initial text and parent folder. Requires GOOGLE_ALLOW_WORKSPACE_WRITE=true.",
        "inputSchema": {
            "type": "object",
            "required": ["title"],
            "properties": {
                "title": {"type": "string"},
                "initial_text": {"type": "string"},
                "folder_id": {"type": "string"},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gws_docs_append_text",
        "description": "Append plain text to the end of a Google Doc. Requires GOOGLE_ALLOW_WORKSPACE_WRITE=true.",
        "inputSchema": {
            "type": "object",
            "required": ["document_id", "text"],
            "properties": {
                "document_id": {"type": "string"},
                "text": {"type": "string"},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gws_docs_replace_text",
        "description": "Replace all occurrences of text in a Google Doc. Requires GOOGLE_ALLOW_WORKSPACE_WRITE=true.",
        "inputSchema": {
            "type": "object",
            "required": ["document_id", "find_text", "replace_text"],
            "properties": {
                "document_id": {"type": "string"},
                "find_text": {"type": "string"},
                "replace_text": {"type": "string"},
                "match_case": {"type": "boolean", "default": True},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gws_sheets_get_metadata",
        "description": "Get Google Spreadsheet title, URL, and sheet tab list.",
        "inputSchema": {
            "type": "object",
            "required": ["spreadsheet_id"],
            "properties": {"spreadsheet_id": {"type": "string"}, "account": _ACCOUNT_PROP},
        },
    },
    {
        "name": "gws_sheets_read_values",
        "description": "Read a cell range (A1 notation) from a Google Sheet.",
        "inputSchema": {
            "type": "object",
            "required": ["spreadsheet_id", "range"],
            "properties": {
                "spreadsheet_id": {"type": "string"},
                "range": {"type": "string", "description": "e.g. Sheet1!A1:E50"},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gws_sheets_create",
        "description": "Create a new Google Spreadsheet with optional tab names. Requires GOOGLE_ALLOW_WORKSPACE_WRITE=true.",
        "inputSchema": {
            "type": "object",
            "required": ["title"],
            "properties": {
                "title": {"type": "string"},
                "sheet_titles": {"type": "array", "items": {"type": "string"}},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gws_sheets_update_values",
        "description": "Update cells in a Google Sheet range. Requires GOOGLE_ALLOW_WORKSPACE_WRITE=true.",
        "inputSchema": {
            "type": "object",
            "required": ["spreadsheet_id", "range", "values"],
            "properties": {
                "spreadsheet_id": {"type": "string"},
                "range": {"type": "string"},
                "values": {"type": "array", "items": {"type": "array"}},
                "value_input_option": {"type": "string", "enum": ["USER_ENTERED", "RAW"], "default": "USER_ENTERED"},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gws_sheets_append_values",
        "description": "Append rows to a Google Sheet range. Requires GOOGLE_ALLOW_WORKSPACE_WRITE=true.",
        "inputSchema": {
            "type": "object",
            "required": ["spreadsheet_id", "range", "values"],
            "properties": {
                "spreadsheet_id": {"type": "string"},
                "range": {"type": "string"},
                "values": {"type": "array", "items": {"type": "array"}},
                "value_input_option": {"type": "string", "enum": ["USER_ENTERED", "RAW"], "default": "USER_ENTERED"},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gws_slides_get",
        "description": "Read a Google Slides presentation title and extracted text per slide.",
        "inputSchema": {
            "type": "object",
            "required": ["presentation_id"],
            "properties": {"presentation_id": {"type": "string"}, "account": _ACCOUNT_PROP},
        },
    },
    {
        "name": "gws_slides_create",
        "description": "Create a new Google Slides presentation. Requires GOOGLE_ALLOW_WORKSPACE_WRITE=true.",
        "inputSchema": {
            "type": "object",
            "required": ["title"],
            "properties": {"title": {"type": "string"}, "account": _ACCOUNT_PROP},
        },
    },
    {
        "name": "gws_slides_replace_text",
        "description": "Replace all occurrences of text across a Google Slides presentation. Requires GOOGLE_ALLOW_WORKSPACE_WRITE=true.",
        "inputSchema": {
            "type": "object",
            "required": ["presentation_id", "find_text", "replace_text"],
            "properties": {
                "presentation_id": {"type": "string"},
                "find_text": {"type": "string"},
                "replace_text": {"type": "string"},
                "match_case": {"type": "boolean", "default": True},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gws_calendar_list",
        "description": "List Google Calendars accessible to the account.",
        "inputSchema": {"type": "object", "properties": {"account": _ACCOUNT_PROP}},
    },
    {
        "name": "gws_calendar_list_events",
        "description": "List events from a Google Calendar.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "calendar_id": {"type": "string", "default": "primary"},
                "time_min": {"type": "string", "description": "RFC3339 timestamp"},
                "time_max": {"type": "string", "description": "RFC3339 timestamp"},
                "query": {"type": "string"},
                "max_results": {"type": "integer", "default": 20},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gws_calendar_create_event",
        "description": "Create a Google Calendar event. Requires GOOGLE_ALLOW_WORKSPACE_WRITE=true.",
        "inputSchema": {
            "type": "object",
            "required": ["summary", "start", "end"],
            "properties": {
                "calendar_id": {"type": "string", "default": "primary"},
                "summary": {"type": "string"},
                "start": {"type": "string", "description": "ISO 8601 datetime or YYYY-MM-DD"},
                "end": {"type": "string", "description": "ISO 8601 datetime or YYYY-MM-DD"},
                "description": {"type": "string"},
                "location": {"type": "string"},
                "time_zone": {"type": "string"},
                "attendees": {"type": "array", "items": {"type": "string"}},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gws_calendar_delete_event",
        "description": "Delete a Google Calendar event. Requires GOOGLE_ALLOW_WORKSPACE_WRITE=true.",
        "inputSchema": {
            "type": "object",
            "required": ["event_id"],
            "properties": {
                "calendar_id": {"type": "string", "default": "primary"},
                "event_id": {"type": "string"},
                "account": _ACCOUNT_PROP,
            },
        },
    },
]

TOOL_HANDLERS = {
    "gws_list_accounts": _tool_list_accounts,
    "gws_whoami": _tool_whoami,
    "gws_drive_list": _tool_drive_list,
    "gws_drive_get_metadata": _tool_drive_get_metadata,
    "gws_drive_export_text": _tool_drive_export_text,
    "gws_drive_mkdir": _tool_drive_mkdir,
    "gws_drive_rename_or_move": _tool_drive_rename_or_move,
    "gws_drive_trash": _tool_drive_trash,
    "gws_docs_get": _tool_docs_get,
    "gws_docs_create": _tool_docs_create,
    "gws_docs_append_text": _tool_docs_append_text,
    "gws_docs_replace_text": _tool_docs_replace_text,
    "gws_sheets_get_metadata": _tool_sheets_get_metadata,
    "gws_sheets_read_values": _tool_sheets_read_values,
    "gws_sheets_create": _tool_sheets_create,
    "gws_sheets_update_values": _tool_sheets_update_values,
    "gws_sheets_append_values": _tool_sheets_append_values,
    "gws_slides_get": _tool_slides_get,
    "gws_slides_create": _tool_slides_create,
    "gws_slides_replace_text": _tool_slides_replace_text,
    "gws_calendar_list": _tool_calendar_list,
    "gws_calendar_list_events": _tool_calendar_list_events,
    "gws_calendar_create_event": _tool_calendar_create_event,
    "gws_calendar_delete_event": _tool_calendar_delete_event,
}


# ── JSON-RPC 2.0 Stdio Server Loop ───────────────────────────────────────

def _handle_request(req: dict[str, Any]) -> dict[str, Any] | None:
    req_id = req.get("id")
    method = str(req.get("method") or "")
    params = req.get("params") if isinstance(req.get("params"), dict) else {}

    if method == "notifications/initialized" or req_id is None:
        return None
    if method == "initialize":
        proto = str(params.get("protocolVersion") or "2024-11-05")
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "software-factory-google-workspace-mcp", "version": "1.0.0"},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_SPEC}}
    if method == "tools/call":
        tname = str(params.get("name") or "")
        targs = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        handler = TOOL_HANDLERS.get(tname)
        if not handler:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {tname}"}}
        try:
            res = handler(targs)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                    "isError": not bool(res.get("ok", True)),
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": _gm._redact_secret(str(exc))}, ensure_ascii=False)}],
                    "isError": True,
                },
            }
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def _serve_stdio() -> None:
    def _on_sig(*_a: Any) -> None:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        os._exit(0)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _on_sig)
        except Exception:
            pass

    while True:
        raw_line = sys.stdin.readline()
        if not raw_line:
            break
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(req, dict):
            continue
        resp = _handle_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--whoami":
        acct = sys.argv[2] if len(sys.argv) >= 3 else ""
        try:
            print(json.dumps(_tool_whoami({"account": acct}), ensure_ascii=False))
            sys.exit(0)
        except Exception as exc:
            print(json.dumps({"ok": False, "error": _gm._redact_secret(str(exc))}, ensure_ascii=False))
            sys.exit(1)
    elif len(sys.argv) >= 2 and sys.argv[1] == "--list-accounts":
        try:
            print(json.dumps(_tool_list_accounts({}), ensure_ascii=False))
            sys.exit(0)
        except Exception as exc:
            print(json.dumps({"ok": False, "error": _gm._redact_secret(str(exc))}, ensure_ascii=False))
            sys.exit(1)
    else:
        _serve_stdio()
