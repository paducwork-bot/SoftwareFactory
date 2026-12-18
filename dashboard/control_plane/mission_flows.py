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
    "chatbot_reply": ("chat-completions", "openai/openai-node",
                      "Bot tự trả lời hai lượt theo ngữ cảnh, lưu lịch sử, không tự trả lời khi tắt."),
    "crm_lead": ("crm", "HubSpot/hubspot-api-nodejs",
                 "Đồng bộ liên hệ từ hội thoại, không tạo trùng, đổi giai đoạn và đọc lại."),
    "content_schedule": ("calendar", "fullcalendar/fullcalendar",
                         "Tạo bản nháp, lên lịch, hủy lịch, kiểm tra trạng thái đã lưu và quyền truy cập."),
    "content_plan": ("validation", "colinhacks/zod",
                     "AI lập kế hoạch và viết bản nháp theo đầu mục. Đọc lại cả hai, không đăng thật."),
    "brand_profile": ("validation", "colinhacks/zod",
                      "Cập nhật hồ sơ thương hiệu, giữ các trường khác và từ chối ghi chéo workspace."),
    "library_item": ("validation", "colinhacks/zod",
                     "Thêm, sửa, tìm và sử dụng lại tài liệu. Từ chối bản ghi thiếu nội dung."),
    "media_asset": ("validation", "colinhacks/zod",
                    "Lưu và đọc lại tệp ảnh thử nghiệm cùng metadata trong đúng workspace."),
}
AI_FLOWS = {"ai_turn", "chatbot_reply", "content_plan"}
PRIORITY = ("ai_turn", "site_audit", "tracking", "automation_effect", "chatbot_reply",
            "crm_lead", "content_schedule", "content_plan", "brand_profile", "library_item", "media_asset", "social_oauth")
ADAPTERS = {
    "ai_turn": "Backend chat/completions, lịch sử theo workspace, kiểm tra lỗi và hạn mức.",
    "site_audit": "Đọc HTML từ nguồn được phép, lưu chỉ số có nguồn. Lighthouse cần trình duyệt cô lập.",
    "tracking": "API nhận sự kiện, khóa chống trùng theo tenant, thống kê theo kỳ.",
    "automation_effect": "Tách thực thi tác vụ khỏi lịch, khóa chống lặp, đọc lại kết quả bền vững.",
    "brand_profile": "Bản ghi thương hiệu phải gắn workspace, chỉ cho phép thành viên có quyền sửa.",
    "library_item": "Lưu tài liệu và số lượt sử dụng theo workspace.",
    "media_asset": "Xác thực metadata và lưu dữ liệu ảnh đúng workspace.",
    "content_plan": "Kiểm tra cấu trúc JSON từ AI trước khi lưu kế hoạch và bản nháp.",
    "chatbot_reply": "Tách lịch sử từng hội thoại, lọc thông tin liên hệ trước khi gọi AI.",
    "crm_lead": "Đồng bộ từ chatbot theo workspace và conversation_id, chống trùng.",
    "content_schedule": "Bản nháp và lịch lưu bền vững, không báo đã đăng khi chưa có xác nhận.",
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


def requires_identity(mission):
    """Use the session protocol for authenticated workspace products, never a login keyword alone."""
    cfg = mission.get("config") or {}
    spec = cfg.get("acceptance_spec") or {}
    if cfg.get("skip_url_crawl") or (isinstance(spec,dict) and spec.get("requires_backend") is False):
        return False
    pf = mission.get("preflight") or {}
    auth = (mission.get("summary") or {}).get("blackbox_auth") or pf.get("blackbox_login")
    return bool(keys(mission) and isinstance(auth,dict) and auth.get("authenticated") is True)


def waiting(mission, checks, outstanding):
    """Do not keep paying for iterations when only provider consent or quota remains."""
    if requires_identity(mission) and checks.get("identity") != "pass":
        return []
    if checks.get("integration_errors") or checks.get("other_defects") or checks.get("smoke") != "pass":
        return []
    probes = checks.get("probes") or {}
    active = keys(mission)
    pending = [key for key in active if (checks.get("flow_passed") or {}).get(key) is not True]
    labels = {"needs_auth": "cấp quyền nhà cung cấp", "needs_ai": "cấp phiên AI",
              "needs_ai_budget": "tăng hạn mức phiên AI"}
    if any(probes.get(key) not in labels for key in pending):
        return []
    if any(o["obligation_key"] not in {"api:" + k for k in pending} for o in outstanding):
        return []
    return [key + " (" + labels[probes[key]] + ")" for key in pending]


def focus(mission, iterations):
    """Newest first. Only count proof from the latest round and actual attempts at this flow."""
    active = keys(mission)
    if not active:
        return {}
    recent = [(it.get("artifacts") or {}).get("checks") or {} for it in iterations[:24]]
    latest = recent[0] if recent else {}
    pending = [k for k in PRIORITY if k in active and (latest.get("flow_passed") or {}).get(k) is not True]
    probes = latest.get("probes") or {}
    pending = [k for k in pending if probes.get(k) not in ("needs_auth", "needs_ai_budget", "needs_ai")]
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
    refs = [r for r in choices if r.get("decision") == "reference" and key in (r.get("reference_flows") or [r.get("reference_for")])]
    ref = next((r for r in refs if bool(r.get("alternative")) == (n >= 2)), None)
    hint = ADAPTERS[key]
    if probes.get(key) and probes[key] != "pass":
        hint += f" Phép thử Factory thất bại ở bước {probes[key]}."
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
    if isinstance(spec, dict):
        requested = spec.get("required_interactions") or []
    else:
        requested = []
    if artifacts and paths:
        folder = artifacts / "exported-scripts"
        if folder.is_dir() and folder.resolve() == folder.absolute():
            try:
                budget = 24 * 1024 * 1024
                for path in sorted(folder.iterdir())[:100]:
                    if path.is_symlink() or not path.is_file() or path.stat().st_size > min(2_000_000, budget):
                        continue
                    data = path.read_bytes().lower()
                    budget -= len(data)
                    hints.update(x for x in (b"website_audit", b"site_audit", b"seo_audit", b"schedule", b"auto_reply", b"social_post", b"content_plan") if x in data)
            except OSError:
                pass
    browser_tracking = bool(paths & {"/visits.js","/api/visits"}) or (
        isinstance(requested,list) and "browser_tracking" in requested)
    signals = {
        "ai_turn": found(r"/api/(?:.*/)?(?:chat/completions|ai/chat|assistant/messages)$")
                   or (found(r"/chatbots?$") and found(r"/runs/[^/]+/events$")),
        "site_audit": found(r"/(?:website[-_]audit|site[-_]audit|seo[-_]audit|overview/audit)$")
                      or (found(r"/site-connections$") and bool(hints & {b"website_audit", b"site_audit", b"seo_audit"})),
        "tracking": browser_tracking or found(r"/api/(?:.*/)?(?:analytics/(?:connections|events)|tracking/events|ga4/reports)$"),
        "social_oauth": found(r"/(?:social|facebook|meta)/oauth/(?:start|callback)$"),
        "brand_profile": found(r"/brands/[^/]+/dna(?:/goals)?$"),
        "library_item": found(r"/library$") and found(r"/brands/[^/]+/dna$"),
        "media_asset": found(r"/media$") and found(r"/brands/[^/]+/dna$"),
        "content_plan": found(r"/plans/[^/]+/items/[^/]+/write$") or (found(r"/plans$") and b"content_plan" in hints),
        "chatbot_reply": found(r"/chatbots?/conversations$") or (found(r"/chatbots?$") and b"auto_reply" in hints),
        "crm_lead": found(r"/crm(?:/leads)?$") and found(r"/chatbots?(?:/conversations)?$"),
        "content_schedule": found(r"/social-posts/[^/]+/schedule$") or (
            found(r"/calendar$") and found(r"/content$") and b"social_post" in hints),
        "automation_effect": found(r"/automations?(?:/[^/]+/run|/schedules?)?$"),
    }
    result = [key for key in FLOWS if signals[key] or (isinstance(requested, list) and key in requested)]
    if "ai_turn" in result and ((found(r"^/[^/]+/tasks$") and found(r"/runs/[^/]+/events$"))
                                or (isinstance(requested,list) and "browser_tasks" in requested)):
        result.append("browser_tasks")
    if browser_tracking:
        result.append("browser_tracking")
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


CONTRACTS = {
    "duration": "POST automations với trigger_type:schedule và config.interval như 2h, trả config.interval_minutes và next_run_at ISO, từ chối khoảng âm.",
    "brand_profile": "GET brands trả brands[{id}], PATCH và GET brands/:id/dna {dna:{mission,usp}}.",
    "library_item": "POST library {title,content} trả item.id, PATCH library/:id, POST :id/use, GET library?q= trả items có usage_count.",
    "media_asset": "POST media {title,asset_type,mime_type,data_url} trả asset.id, GET media?q= trả assets.",
    "content_plan": "POST plans {title,goal,generateItems:true} dùng AI JSON {items:[{title,pillar,brief}]} trả plan.id và items. POST plans/:id/items/:item/write dùng AI JSON {title,content} trả post. GET plans/:id trả plan.items có social_post_id.",
    "ai_turn": "POST tasks {mode,prompt} trả run.id, POST tasks/:id/messages {message}, GET tasks/:id trả events[{event_type:assistant.reply,message}].",
    "chatbot_reply": "PATCH chatbots/config {status,auto_reply_enabled}, POST chatbots/conversations {visitor_name,initial_message,auto_bot_reply} trả conversation.id, POST :id/messages {sender_type,body}, :id/bot-reply, GET :id trả messages[{sender_type:bot,body}].",
    "site_audit": "POST overview/audit {target_url} đo HTML tại SF_MISSION_AUDIT_ORIGIN, trả audit{id,target_url,website_score,seo_score}, GET đọc lại.",
    "browser_tasks": "Kiểm tra chat trên /{slug}/tasks ở 390×844 với data-testid tasks-prompt-input, "
                     "tasks-launch-btn, task-followup-input, task-followup-send và task-events-list. "
                     "Hai lượt AI và lịch sử sau reload. Nếu có site_audit, hỗ trợ lệnh Chấm điểm SEO theo URL "
                     "và hiển thị URL: Điểm tổng thể N/100 trên hội thoại.",
    "browser_tracking": "Thẻ /visits.js chỉ gửi POST /api/visits khi data-consent=granted, chỉ event_id và session_id, "
                        "không cookie hay referrer. Server ánh xạ origin sang slug bằng JSON DIGIAGENT_TRACKING_SITES. "
                        "Trả 201 cho sự kiện mới và 403 cho origin lạ.",
    "tracking": "POST analytics/events {event_id,session_id,campaign} trả 201/200 khi lặp. GET overview?days=7 trả overview.kpis.websiteVisits theo phiên.",
    "crm_lead": "POST chatbots/conversations có visitor_contact, POST crm/leads/sync-chatbots, GET crm/leads trả leads[{id,conversation_id,email,stage}], PATCH crm/leads/:id.",
    "content_schedule": "POST social-posts {title,content,status}, POST :id/schedule {scheduled_at}, :id/unschedule, GET social-posts trả posts.",
    "automation_effect": "POST automations {name,action_type:seo_audit,config:{target_url}} trả automation.id, POST :id/run với Idempotency-Key trả run{id,status:completed},audit_id.",
    "social_oauth": "POST oauth/callback từ chối sai state, POST oauth/start {provider:facebook} trả mode:external_oauth hoặc 503 khi chưa cấu hình.",
}


def brief(flows):
    if not flows:
        return ""
    lines = [f"{k} — {v[2]}" for k, v in FLOWS.items() if k in flows]
    return ("\nKiểm thử API nghiệp vụ bắt buộc trong mỗi vòng, dữ liệu tổng hợp trên DB tạm. "
            "Không dùng số liệu mẫu, không gửi tin hay đăng bài thật. Thiếu quyền phải báo rõ và yêu cầu cấp quyền. "
            'Đăng ký "missionSmoke":{"script":"verify.py","sqliteEnv":"APP_DB_PATH","flowReadback":{}} '
            "trong project-os/verification/feature-index.json. Script Python cùng thư mục nhận cổng qua sys.argv[1]. "
            "Backend dùng đường dẫn DB từ biến môi trường trên. "
            "Trong missionSmoke thêm flowReadback ánh xạ mã luồng tới chuỗi bảng.cột của dữ liệu nghiệp vụ SQLite "
            '(ví dụ {"ai_turn":"messages.content"}). Smoke kiểm tra UI. Factory tự kiểm tra HTTP trên DB tạm. '
            "Chuẩn workspace-v1: POST /api/auth/register {name,email,password,workspaceName} trả 201, cookie và workspace.slug. "
            "Đường dẫn tương đối dưới /api/proxy/{slug}/, chặn truy cập chéo. "
            "Tuân thủ hợp đồng API sau, tích hợp qua backend thật, không tạo handler dành riêng cho test. "
            + " ".join(CONTRACTS[k] for k in flows if k in CONTRACTS) + " "
            "Critic ghi interaction_results theo từng mã bên dưới, chỉ xác nhận passed sau khi kiểm tra thực thi.\n"
            + "\n".join(lines) + "\n")


def challenges(flows):
    # Markers must not resemble phone numbers and trigger application contact redaction.
    letters = str.maketrans("0123456789", "ghijklmnop")
    return {key: "sf" + secrets.token_hex(12).translate(letters) for key in flows if key in FLOWS}


def readback(root, db_path, markers, *, record=None):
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
                if record is not None:
                    ident, expected = record
                    columns = {row[0] for row in db.execute("SELECT name FROM pragma_table_info(?)", (table,))}
                    fields = list(expected or {})
                    if "id" not in columns or not all(k in columns and re.fullmatch("[a-zA-Z_][a-zA-Z0-9_]*", k)
                                                      for k in fields):
                        continue
                    selected = ",".join(f'"{k}"' for k in fields) or '"id"'
                    rows = db.execute(f'SELECT {selected} FROM main."{table}" WHERE "id"=? LIMIT 2', (ident,)).fetchall()
                    observed[key] = (rows == [] if expected is None else
                                     len(rows) == 1 and rows[0] == tuple(expected[k] for k in fields))
                    continue
                observed[key] = db.execute(
                    f'SELECT 1 FROM main."{table}" WHERE instr(substr("{column}",1,65536),?)>0 LIMIT 1', (marker,)
                ).fetchone() is not None
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RecursionError, OverflowError):
        return dict.fromkeys(markers, False)
    return observed


def missing(mission, checks, interaction_results):
    checks = checks if isinstance(checks, dict) else {}
    measured = checks.get("backend_flows")
    measured = measured if isinstance(measured, dict) else {}
    probes = checks.get("probes")
    probes = probes if isinstance(probes, dict) else {}
    return tuple(key for key in keys(mission)
                 if probes.get(key) != "pass" or checks.get("smoke") != "pass" or measured.get(key) is not True
                 or (interaction_results.get(key) is not True
                     and str(interaction_results.get(key)).strip().lower() not in ("pass", "passed", "ok"))
                 or (key == "ai_turn" and "browser_tasks" in (mission.get("summary") or {}).get("backend_flows", [])
                     and checks.get("browser_tasks") != "pass")
                 or (key == "tracking" and "browser_tracking" in (mission.get("summary") or {}).get("backend_flows", [])
                     and checks.get("browser_tracking") != "pass")
                 or (key in AI_FLOWS and (type(checks.get("ai_calls")) is not int or checks["ai_calls"] < 2)))
