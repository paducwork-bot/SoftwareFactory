"""Turn observed product routes into bounded public searches and named acceptance work."""
from __future__ import annotations

import contextlib
import json
import re
import secrets
import sqlite3
import time
from pathlib import Path

# Only these public query terms and repository IDs may be derived from captured pages.
FLOWS = {
    "ai_turn": ("chat-completions", "openai/openai-node",
                "Chat AI hai lượt liên quan, lưu và đọc lại hội thoại, báo lỗi khi thiếu nhà cung cấp."),
    "site_audit": ("lighthouse", "GoogleChrome/lighthouse",
                   "Đo hai trang thử khác nhau, lưu nguồn từng chỉ số, URL .invalid không được có điểm."),
    "tracking": ("web-analytics", "umami-software/umami",
                 "Thu hoặc đồng bộ sự kiện, đọc lại theo đúng kỳ và tenant, gửi lặp không tăng số đếm."),
    "social_oauth": ("oauth4webapi", "panva/oauth4webapi",
                     "OAuth và quyền tài khoản/Page, xác minh callback, đồng bộ sau cấp quyền, hủy hoặc sai state không được connected."),
    "automation_effect": ("job-queue", "taskforcesh/bullmq",
                          "Worker chạy đúng tác vụ, đọc lại thay đổi bền vững, chạy lặp không tạo hai kết quả."),
}
PRIORITY = ("ai_turn", "site_audit", "tracking", "automation_effect", "social_oauth")
ADAPTERS = {
    "ai_turn": "Backend chat/completions, lịch sử theo workspace, kiểm tra lỗi và hạn mức.",
    "site_audit": "Đọc HTML từ nguồn được phép, lưu chỉ số có nguồn. Lighthouse cần trình duyệt cô lập.",
    "tracking": "API nhận sự kiện, khóa chống trùng theo tenant, thống kê theo kỳ.",
    "automation_effect": "Tách thực thi tác vụ khỏi lịch, khóa chống lặp, đọc lại kết quả bền vững.",
    "social_oauth": "PKCE, state dùng một lần, xác minh quyền và ID Trang trước khi kết nối.",
}
MODULES = {"vercel/ms": "duration", "lukeed/ms": "duration"}
DURATION = "api:schedule_duration"
DURATION_TITLE = "Chuyển khoảng thời gian cấu hình lịch chạy sang mili giây, gồm phút, giờ và ngày."


def integration_type(term, text):
    """Classify public metadata only. No approval to install or execute a dependency."""
    patterns = {
        "chat-completions": (r"ai[- ]sdk|openai.{0,28}(?:library|client)|client library for openai", "sdk"),
        "lighthouse": (r"lighthouse-ci|run(?:ning)? (?:google )?lighthouse|web performance testing", "service"),
        "web-analytics": (r"(?:website|web)[ -]analytics", "service"),
        "job-queue": (r"(?:job|task)[ -]queue", "service"),
        "oauth4webapi": (r"oauth.{0,20}(?:library|sdk|client)", "sdk"),
    }
    if term in patterns and re.search(patterns[term][0], text, re.I):
        return patterns[term][1]
    return ""


def focus(mission, iterations):
    """Newest first. Only count proof from the latest round and actual attempts at this flow."""
    active = keys(mission)
    if not active:
        return {}
    recent = [(it.get("artifacts") or {}).get("checks") or {} for it in iterations[:24]]
    latest = recent[0] if recent else {}
    pending = [k for k in PRIORITY if k in active and (latest.get("flow_passed") or {}).get(k) is not True]
    if not pending:
        return {}
    attempts = dict.fromkeys(pending, 0)
    for key in pending:
        for check in recent:
            if (check.get("flow_passed") or {}).get(key) is True:
                break
            if check.get("flow_focus") == key and key in (check.get("flow_passed") or {}):
                attempts[key] += 1
    # After two trials, try another unblocked flow first, then reconsider the adapter.
    key = min(pending, key=lambda k: attempts[k] // 2)
    n = attempts[key]
    strategy = "implement" if n < 2 else "alternate" if n < 4 else "blocked"
    choices = ((mission.get("summary") or {}).get("backend_reuse") or {}).get("candidates", [])
    refs = [r for r in choices if r.get("decision") == "reference" and r.get("reference_for") == key]
    ref = next((r for r in refs if bool(r.get("alternative")) == (n >= 2)), None)
    hint = ADAPTERS[key]
    if n >= 2:
        hint += " Đổi cách tích hợp, kiểm tra hợp đồng HTTP độc lập. Không lặp lại bản sửa cũ."
    if ref:
        hint += f" Chỉ đối chiếu {ref['repo']}@{ref['sha'][:12]}, không cài đặt."
    return dict(key=key, strategy=strategy, attempts=n, hint=hint)


def detect(routes, config, artifacts: Path | None = None):
    """Strong path signals only. Never transmit route names, scripts, credentials or tenant data."""
    spec = config.get("acceptance_spec")
    if isinstance(spec, dict) and spec.get("requires_backend") is False:
        return []
    paths = {p.partition("?")[0].partition("#")[0].lower().rstrip("/") for p in routes
             if isinstance(p, str) and p.startswith("/") and len(p) <= 512}
    def found(pattern):
        return any(re.search(pattern, p) for p in paths)
    hints = set()
    if artifacts and found(r"/site-connections$|/automations?$"):
        folder = artifacts / "exported-scripts"
        if folder.is_dir() and folder.resolve() == folder.absolute():
            try:
                budget = 24 * 1024 * 1024
                for path in sorted(folder.iterdir())[:100]:
                    if path.is_symlink() or not path.is_file() or path.stat().st_size > min(2_000_000, budget):
                        continue
                    data = path.read_bytes().lower()
                    budget -= len(data)
                    hints.update(x for x in (b"website_audit", b"site_audit", b"seo_audit", b"schedule") if x in data)
            except OSError:
                pass
    signals = {
        "ai_turn": config.get("project_ai") is True or found(r"/api/(?:.*/)?(?:chat/completions|ai/chat|assistant/messages)$")
                   or (found(r"/chatbots?$") and found(r"/runs/[^/]+/events$")),
        "site_audit": found(r"/(?:website[-_]audit|site[-_]audit|seo[-_]audit|overview/audit)$")
                      or (found(r"/site-connections$") and bool(hints & {b"website_audit", b"site_audit", b"seo_audit"})),
        "tracking": found(r"/api/(?:.*/)?(?:analytics/(?:connections|events)|tracking/events|ga4/reports)$"),
        "social_oauth": found(r"/(?:social|facebook|meta)/oauth/(?:start|callback)$"),
        "automation_effect": found(r"/automations?(?:/[^/]+/run|/schedules?)?$"),
    }
    result = [key for key in FLOWS if signals[key]]
    if signals["automation_effect"] and (b"schedule" in hints or found(r"/automations?/schedules?$")):
        result.append("duration")
    return result


def keys(mission):
    raw = (mission.get("summary") or {}).get("backend_flows") or []
    return [k for k in FLOWS if k in raw]


def obligations(flows):
    rows = [("api:" + k, desc) for k, (_, _, desc) in FLOWS.items() if k in flows]
    if "duration" in flows and "automation_effect" in flows:
        rows.append((DURATION, DURATION_TITLE))
    return [dict(category="api_contract", obligation_key=k, title=desc, status="discovered",
                 source_evidence="rea:backend_flows") for k, desc in rows]


def brief(flows):
    if not flows:
        return ""
    lines = [f"{k} — {v[2]}" for k, v in FLOWS.items() if k in flows]
    return ("\nKiểm thử API nghiệp vụ bắt buộc trong mỗi vòng, dữ liệu tổng hợp trên DB tạm. "
            "Không dùng số liệu mẫu, không gửi tin hay đăng bài thật. Thiếu quyền phải báo rõ và yêu cầu cấp quyền. "
            "Đăng ký missionSmoke trong project-os/verification/feature-index.json. "
            "Trong missionSmoke thêm flowReadback ánh xạ mã luồng tới chuỗi bảng.cột của dữ liệu nghiệp vụ SQLite "
            '(ví dụ {"ai_turn":"messages.content"}). Smoke đọc JSON từ biến SF_MISSION_CHALLENGES. '
            "Dùng marker riêng từng luồng trong dữ liệu tổng hợp qua API thật (nội dung chat, tên chiến dịch, URL, "
            "nhãn kết nối, kết quả worker). Không ghi thẳng vào DB hoặc log thay kết quả. "
            "Kiểm tra ca thành công, ca lỗi và đọc lại từng kết quả. "
            "Critic ghi interaction_results theo từng mã bên dưới, chỉ xác nhận passed sau khi kiểm tra thực thi.\n"
            + "\n".join(lines) + "\n")


def challenges(flows):
    return {key: "sf" + secrets.token_hex(12) for key in flows if key in FLOWS}


def readback(root, db_path, markers):
    """Only inspect the fresh smoke DB. Never store SQL, record values or session markers."""
    observed = dict.fromkeys(markers, False)
    index = root / "project-os/verification/feature-index.json"
    try:
        if (not db_path.is_file() or db_path.resolve() != db_path or db_path.stat().st_nlink != 1
                or index.resolve() != index or index.stat().st_size > 1_000_000):
            return observed
        mapping = json.loads(index.read_text())["missionSmoke"]["flowReadback"]
        if not isinstance(mapping, dict):
            return observed
        with contextlib.closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            deadline = time.monotonic() + 2
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            for key, marker in markers.items():
                field = mapping.get(key)
                if not isinstance(field, str) or not re.fullmatch(r"[a-zA-Z_]\w{0,62}\.[a-zA-Z_]\w{0,62}", field, re.ASCII):
                    continue
                table, column = field.split(".")
                if table.lower().startswith("sqlite_") or not db.execute(
                        "SELECT 1 FROM pragma_table_list WHERE schema='main' AND name=? AND type='table'", (table,)
                ).fetchone():
                    continue
                if not db.execute("SELECT 1 FROM pragma_table_info(?) WHERE name=?", (table, column)).fetchone():
                    continue
                # Names are restricted and checked against real tables, never views or virtual tables.
                observed[key] = db.execute(
                    f'SELECT 1 FROM main."{table}" WHERE instr(substr("{column}",1,65536),?)>0 LIMIT 1', (marker,)
                ).fetchone() is not None
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RecursionError):
        return dict.fromkeys(markers, False)
    return observed


def missing(mission, checks, interaction_results):
    checks = checks if isinstance(checks, dict) else {}
    measured = checks.get("backend_flows")
    measured = measured if isinstance(measured, dict) else {}
    return tuple(key for key in keys(mission)
                 if checks.get("smoke") != "pass" or measured.get(key) is not True
                 or (interaction_results.get(key) is not True
                     and str(interaction_results.get(key)).strip().lower() not in ("pass", "passed", "ok"))
                 or (key == "ai_turn" and (type(checks.get("ai_calls")) is not int or checks["ai_calls"] < 2)))
