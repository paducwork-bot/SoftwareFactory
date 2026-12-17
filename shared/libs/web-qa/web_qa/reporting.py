#!/usr/bin/env python3
"""
Black-Box Web QA Evidence Reporter (JSON + Markdown + Blueprint).
Writes exclusively to gitignored WD_BLACK assessment directories (never inside `projects/`).
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .account_vault import ensure_non_project_path, get_sf_root, redact_secrets_in_obj


def prepare_run_dir(
    site_slug: str,
    mode: str,
    *,
    out_dir: str | Path | None = None,
    sf_root: Path | None = None,
) -> tuple[str, Path, Path]:
    """Create `<SF_ROOT>/assessments/web-qa/<site_slug>/<run_id>/` and screenshots subdir."""
    root = get_sf_root(sf_root)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_id = f"{ts}_{mode}"
    if out_dir:
        base = ensure_non_project_path(out_dir, root)
        run_dir = base / run_id
    else:
        run_dir = ensure_non_project_path(root / "assessments" / "web-qa" / site_slug / run_id, root)
    shots_dir = run_dir / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    return run_id, run_dir, shots_dir


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8") + b"\n"
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}.{time.time_ns()}"
    tmp.write_bytes(payload)
    os.replace(tmp, path)


def render_markdown_report(report: dict[str, Any]) -> str:
    """Render a concise human-readable Markdown QA report from a redacted report dict."""
    verdict = str(report.get("verdict") or "UNKNOWN")
    verdict_badge = {
        "PASS": "✅ PASS",
        "WARN": "⚠️ WARN",
        "BLOCKED": "🛑 BLOCKED",
        "FAIL": "❌ FAIL",
    }.get(verdict, verdict)

    lines: list[str] = [
        f"# Black-Box Chrome Web QA Report — `{report.get('site_slug', '')}`",
        "",
        f"- **Verdict**: {verdict_badge}",
        f"- **Run ID**: `{report.get('run_id', '')}`",
        f"- **Mode**: `{report.get('mode', '')}`",
        f"- **Target URL**: `{report.get('target_url', '')}`",
        f"- **Origin**: `{report.get('origin', '')}`",
        f"- **Chrome Profile**: `{report.get('chrome_profile', '')}` (fresh_context=`{report.get('fresh_context', False)}`)",
        f"- **Black-Box Boundary**: URL-only (0 project files accessed)",
        f"- **Started**: `{report.get('started_at', '')}` | **Duration**: `{report.get('duration_seconds', 0):.2f}s`",
        "",
    ]

    summary = report.get("summary") or {}
    if summary:
        lines.extend([
            "## Summary",
            "",
            f"- **Initial Auth State**: `{summary.get('initial_auth_state', 'unknown')}`",
            f"- **Final Auth State**: `{summary.get('final_auth_state', 'unknown')}`",
            f"- **Account Used**: `{summary.get('account_email') or '(none)'}`",
            f"- **Reload Persistence**: `{summary.get('reload_persisted')}`",
            *(
                [
                    f"- **2FA (TOTP)**: `used={summary.get('totp_2fa_used', False)}`, "
                    f"`enrolled={summary.get('totp_2fa_enrolled', False)}`, "
                    f"`setup_status={summary.get('totp_setup_status', 'not_requested')}`"
                ]
                if (
                    summary.get("totp_2fa_used")
                    or summary.get("totp_2fa_enrolled")
                    or summary.get("totp_setup_status") not in (None, "", "not_requested")
                )
                else []
            ),
            f"- **Pages Explored**: `{summary.get('pages_explored', 0)}`",
            f"- **Actions Executed**: `{summary.get('actions_executed', 0)}`",
            f"- **Console Errors**: `{summary.get('console_errors', 0)}` | **JS Exceptions**: `{summary.get('page_exceptions', 0)}` | **HTTP >=400**: `{summary.get('network_errors', 0)}`",
            "",
        ])

    blockers = report.get("blockers") or []
    if blockers:
        lines.append("## Blockers / Human Gates")
        lines.append("")
        for b in blockers:
            lines.append(f"- **{b.get('code', 'blocked')}**: {b.get('message', '')}")
        lines.append("")

    steps = report.get("steps") or []
    if steps:
        lines.extend([
            "## Step Timeline",
            "",
            "| # | Phase | Action | Status | Detail |",
            "|---|---|---|---|---|",
        ])
        for idx, st in enumerate(steps, 1):
            phase = str(st.get("phase") or "")
            action = str(st.get("action") or "")
            status = str(st.get("status") or "")
            detail = str(st.get("detail") or "").replace("\n", " ").replace("|", "\\|")[:140]
            lines.append(f"| {idx} | `{phase}` | `{action}` | `{status}` | {detail} |")
        lines.append("")

    blueprint = report.get("blueprint") or {}
    if blueprint:
        lines.extend([
            "## Live URL Reconnaissance Blueprint",
            "",
            f"- **Landing Title**: {blueprint.get('landing_title') or '(untitled)'}",
            f"- **Login Entry**: `{blueprint.get('login_url') or '(inline/modal)'}` (fields: `{', '.join(blueprint.get('login_field_roles') or []) or 'none'}`)",
            f"- **Signup Entry**: `{blueprint.get('signup_url') or '(inline/modal)'}` (fields: `{', '.join(blueprint.get('signup_field_roles') or []) or 'none'}`)",
            f"- **OAuth Providers**: `{', '.join(blueprint.get('oauth_providers') or []) or 'none'}`",
            f"- **CAPTCHA Detected**: `{blueprint.get('captcha_providers') or 'none'}`",
            f"- **Discovered Nav Routes**: `{len(blueprint.get('nav_links') or [])}`",
            "",
        ])

    telemetry = report.get("telemetry") or {}
    console_errs = telemetry.get("console_errors") or []
    page_excs = telemetry.get("page_exceptions") or []
    net_errs = telemetry.get("network_errors") or []
    if console_errs or page_excs or net_errs:
        lines.append("## Runtime Errors Observed")
        lines.append("")
        for err in console_errs[:15]:
            lines.append(f"- `[console.error]` {str(err.get('text') or '')[:220]}")
        for exc in page_excs[:15]:
            lines.append(f"- `[js.exception]` {str(exc.get('text') or '')[:220]}")
        for ne in net_errs[:20]:
            lines.append(f"- `[http {ne.get('status')}]` `{ne.get('method', 'GET')}` `{ne.get('url', '')}`")
        lines.append("")

    shots = report.get("screenshots") or []
    if shots:
        lines.append("## Screenshots")
        lines.append("")
        for sh in shots:
            rel = sh.get("rel_path") or sh.get("path") or ""
            label = sh.get("label") or Path(rel).stem
            lines.append(f"- **{label}**: `{rel}`")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def save_run_artifacts(
    run_dir: Path,
    report: dict[str, Any],
    *,
    blueprint: dict[str, Any] | None = None,
    secret_values: list[str] | tuple[str, ...] = (),
) -> dict[str, str]:
    """Redact secrets and write report.json, report.md, blueprint.json, and site latest.json."""
    redacted_report = redact_secrets_in_obj(report, secret_values)
    report_json_path = run_dir / "report.json"
    report_md_path = run_dir / "report.md"
    _write_json_atomic(report_json_path, redacted_report)
    report_md_path.write_text(render_markdown_report(redacted_report), encoding="utf-8")

    paths = {
        "run_dir": str(run_dir),
        "report_json": str(report_json_path),
        "report_md": str(report_md_path),
    }

    if blueprint is not None:
        redacted_bp = redact_secrets_in_obj(blueprint, secret_values)
        bp_path = run_dir / "blueprint.json"
        _write_json_atomic(bp_path, redacted_bp)
        paths["blueprint_json"] = str(bp_path)
        # Also refresh site-level latest blueprint for quick inspection
        site_bp = run_dir.parent / "latest-blueprint.json"
        _write_json_atomic(site_bp, redacted_bp)

    latest_index = run_dir.parent / "latest-report.json"
    _write_json_atomic(latest_index, {
        "run_id": redacted_report.get("run_id"),
        "verdict": redacted_report.get("verdict"),
        "mode": redacted_report.get("mode"),
        "target_url": redacted_report.get("target_url"),
        "report_json": str(report_json_path),
        "report_md": str(report_md_path),
        "finished_at": redacted_report.get("finished_at"),
    })
    return paths
