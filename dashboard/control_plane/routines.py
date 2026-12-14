"""Phase 4 Routines (Prefect Bridge), Telegram Exception Notifier & Continuous Learning (v4.0.1).

Components:
  - `TelegramExceptionNotifier`: Host-layer-only exception alerts (NEVER exposed in agent
    env allowlist!). Filters strictly to human-actionable exceptions (`work_item_blocked`,
    `awaiting_approval`, `budget_exceeded`, `disk_low`, `sandbox_violation`) and redacts
    any accidental secrets before sending.
  - `RoutineRunner`: Resource-aware maintenance runner callable from HTTP (`POST /api/routines/trigger`)
    or Prefect flows (`python3 -m control_plane.routines`). Defers automatically under host RAM
    pressure or concurrent Chrome/Docker/FFmpeg workloads.
  - `LearningSignalExtractor`: Proposal-only Continuous Engineering Improvement digest mined
    from `override_agent_review` human overrides in `reviews/*.review.json` and recurring
    execution failure fingerprints in `factory.db`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any, Callable

from .contracts import LockConflictError, SandboxGateError, utc_now_iso
from .db import ControlPlaneDB
from .governance_store import GovernanceStore
from .proactive_observer import ProactiveObserver
from .resource_governor import ResourceGovernor
from .retention import RetentionManager
from .run_manager import redact_secrets
from .sandbox import SandboxGate

HUMAN_EXCEPTION_CATEGORIES: frozenset[str] = frozenset({
    "work_item_blocked",
    "awaiting_approval",
    "budget_exceeded",
    "disk_low",
    "sandbox_violation",
})


class TelegramExceptionNotifier:
    """Host-layer opt-in Telegram notifier strictly for Human Exceptions (Principle #5)."""

    def __init__(
        self,
        *,
        bot_token: str | None = None,
        chat_id: str | None = None,
        http_post: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        cooldown_seconds: float = 1800.0,
        config_resolver: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self._explicit = (bot_token is not None) or (chat_id is not None)
        self._bot_token = (bot_token if bot_token is not None else os.environ.get("SF_TELEGRAM_BOT_TOKEN", "")).strip()
        self._chat_id = (chat_id if chat_id is not None else os.environ.get("SF_TELEGRAM_CHAT_ID", "")).strip()
        self._config_resolver = config_resolver
        self._http_post = http_post or self._default_post
        self._cooldown_seconds = float(cooldown_seconds)
        self._sent_lock = threading.Lock()
        self._last_sent: dict[tuple[str, str, str], float] = {}

    def _resolve_credentials(self) -> tuple[str, str]:
        if self._explicit:
            return self._bot_token, self._chat_id
        env_tok = os.environ.get("SF_TELEGRAM_BOT_TOKEN", "").strip() or self._bot_token
        env_chat = os.environ.get("SF_TELEGRAM_CHAT_ID", "").strip() or self._chat_id
        if env_tok and env_chat:
            return env_tok, env_chat
        resolver = self._config_resolver
        if resolver is None:
            try:
                import tool_connectors  # noqa: E402
                resolver = tool_connectors.resolve_factory_telegram_agent_config
            except Exception:
                return env_tok, env_chat
        try:
            cfg = resolver() or {}
            if cfg.get("configured") and cfg.get("enabled") and cfg.get("allow_write", True):
                tok = str(cfg.get("bot_token") or "").strip()
                cid = str(cfg.get("chat_id") or ((cfg.get("admin_ids") or [""])[0])).strip()
                if tok and cid:
                    return tok, cid
        except Exception:
            pass
        return env_tok, env_chat

    @property
    def configured(self) -> bool:
        tok, cid = self._resolve_credentials()
        return bool(tok and cid)

    @staticmethod
    def _default_post(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def notify_exception(
        self,
        *,
        category: str,
        project_slug: str,
        title: str,
        details: str,
        feature_id: str | None = None,
        run_id: str | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send a redacted Telegram alert ONLY for recognized Human Exception categories."""
        if category not in HUMAN_EXCEPTION_CATEGORIES:
            return {"sent": False, "skipped": True, "reason": f"non_exception_category:{category}"}

        safe_title = redact_secrets(title)
        safe_details = redact_secrets(details)[:1200]
        header = f"⚠️ SoftwareFactory Exception [{category}]"
        meta = f"Project: {project_slug}" + (f" · Feature: {feature_id}" if feature_id else "")
        if run_id:
            meta += f" · Run: {run_id}"
        message_text = f"{header}\n{meta}\n{safe_title}\n\n{safe_details}".strip()

        tok, cid = self._resolve_credentials()
        if not (tok and cid):
            return {
                "sent": False,
                "skipped": True,
                "reason": "telegram_not_configured",
                "formatted_message": message_text,
            }

        # Deduplicate repeated identical alerts (e.g. disk_low every maintenance cycle) within cooldown window
        cd_key = (category, project_slug, str(feature_id or run_id or ""))
        now_m = time.monotonic()
        if self._cooldown_seconds > 0:
            with self._sent_lock:
                prev_ts = self._last_sent.get(cd_key)
                if prev_ts is not None and (now_m - prev_ts) < self._cooldown_seconds:
                    return {
                        "sent": False,
                        "skipped": True,
                        "reason": "cooldown_active",
                        "formatted_message": message_text,
                    }

        url = f"https://api.telegram.org/bot{tok}/sendMessage"
        payload: dict[str, Any] = {
            "chat_id": cid,
            "text": message_text,
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            resp = self._http_post(url, payload)
            with self._sent_lock:
                self._last_sent[cd_key] = now_m
                if len(self._last_sent) > 512:
                    cutoff = now_m - max(60.0, self._cooldown_seconds)
                    stale = [k for k, ts in self._last_sent.items() if ts < cutoff]
                    for k in stale:
                        self._last_sent.pop(k, None)
                    while len(self._last_sent) > 512:
                        self._last_sent.pop(next(iter(self._last_sent)), None)
            return {"sent": True, "formatted_message": message_text, "response": resp}
        except Exception as exc:
            return {"sent": False, "error": redact_secrets(str(exc)), "formatted_message": message_text}


class RoutineRunner:
    """Resource-aware scheduled maintenance runner (callable via HTTP or Prefect flow)."""

    def __init__(
        self,
        db: ControlPlaneDB,
        gov_store: GovernanceStore,
        governor: ResourceGovernor,
        observer: ProactiveObserver,
        retention: RetentionManager,
        sandbox_gate: SandboxGate,
        notifier: TelegramExceptionNotifier | None = None,
        fix_runner: Any = None,
        active_runs_provider: Callable[[], int] | None = None,
    ) -> None:
        self.db = db
        self.gov = gov_store
        self.governor = governor
        self.observer = observer
        self.retention = retention
        self.sandbox_gate = sandbox_gate
        self.notifier = notifier or TelegramExceptionNotifier()
        self.fix_runner = fix_runner
        self._active_runs_provider = active_runs_provider

    def run_maintenance_cycle(
        self,
        *,
        project_slug: str | None = None,
        include_retention: bool = True,
        attempt_proactive_repair: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        """Execute one resource-aware maintenance cycle across active projects."""
        active_cnt = int(self._active_runs_provider()) if self._active_runs_provider else 0
        gov_eval = self.governor.evaluate(active_agent_runs=active_cnt, persist=True)
        pressure = gov_eval.get("ram_pressure_level", "normal")
        heavy = gov_eval.get("heavy_workloads") or []

        if not force and pressure != "normal":
            return {
                "ok": True,
                "deferred": True,
                "reason": f"Resource-aware deferral (pressure={pressure}, heavy={heavy})",
                "governor": gov_eval,
                "projects": [],
            }

        with self.db.connection() as conn:
            if project_slug:
                targets = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM projects_ref WHERE slug = ?", (project_slug,)
                    ).fetchall()
                ]
            else:
                targets = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM projects_ref WHERE status = 'active' AND slug != 'factory' ORDER BY slug ASC"
                    ).fetchall()
                ]

        project_reports: list[dict[str, Any]] = []
        manifest_projects = self.observer.manifest_projects() if len(targets) > 1 else None
        for proj in targets:
            slug = proj["slug"]
            pid = proj["project_id"]
            try:
                obs_res = self.observer.observe_project(
                    slug, trigger_source="schedule", manifest_projects=manifest_projects
                )
            except FileNotFoundError:
                # A missing checkout must not abort maintenance for the other projects.
                # Keep explicit requests and errors inside an existing checkout visible.
                if project_slug or Path(proj["canonical_path"]).is_dir():
                    raise
                project_reports.append({
                    "project_slug": slug,
                    "project_id": pid,
                    "observe": {"ok": False, "skipped": True, "reason": "project_directory_missing"},
                    "proactive_repair_gate": "skipped",
                    "dispatched_repairs": [],
                })
                continue

            repair_gate_status = "not_requested"
            dispatched_repairs: list[str] = []
            if attempt_proactive_repair:
                policy = self.gov.get_or_create_project_policy(pid)
                try:
                    self.sandbox_gate.assert_unattended_repair_allowed(policy)
                    repair_gate_status = "sandbox_gate_open"
                    # Wire real bounded proactive repair for open feature-scoped findings when FixRunner is mounted
                    if self.fix_runner is not None:
                        open_findings = self.gov.list_findings(project_id=pid, status="open", limit=10)
                        for fnd in open_findings:
                            fid = str(fnd.get("feature_id") or "").strip()
                            if not fid or fnd.get("work_item_id"):
                                continue
                            if fnd.get("category") not in ("review_needs_fix", "review_blocked"):
                                continue
                            try:
                                run = self.fix_runner.start_feature_fix(
                                    project_slug=slug,
                                    feature_id=fid,
                                    instructions=(
                                        f"Proactive scheduled repair for finding {fnd['id']} ({fnd['category']}): "
                                        f"{json.dumps(fnd.get('evidence') or {}, ensure_ascii=False)[:800]}"
                                    ),
                                    origin_surface="schedule",
                                    finding_id=fnd["id"],
                                )
                                dispatched_repairs.append(run["id"])
                                break  # Cap to 1 unattended repair per project per cycle
                            except (LockConflictError, ValueError) as repair_exc:
                                repair_gate_status = f"repair_skipped: {str(repair_exc)[:140]}"
                                continue
                            except Exception as repair_exc:
                                repair_gate_status = f"repair_skipped: {str(repair_exc)[:140]}"
                                break
                except SandboxGateError as exc:
                    repair_gate_status = f"blocked_ac26: {exc}"

            project_reports.append({
                "project_slug": slug,
                "project_id": pid,
                "observe": obs_res,
                "proactive_repair_gate": repair_gate_status,
                "dispatched_repairs": dispatched_repairs,
            })

        retention_report = None
        if include_retention:
            retention_report = self.retention.run_retention(dry_run=False)

        # Disk low exception notification hook (if WD_BLACK free < 200GB)
        disk_gb = gov_eval.get("wd_black_free_gb")
        if disk_gb is not None and disk_gb < 200.0:
            self.notifier.notify_exception(
                category="disk_low",
                project_slug=project_slug or "factory",
                title=f"WD_BLACK free space low: {disk_gb:.1f} GB",
                details="Free space crossed the 200GB alert threshold defined in GEMINI.md.",
            )

        return {
            "ok": True,
            "deferred": False,
            "executed_at": utc_now_iso(),
            "governor": gov_eval,
            "projects": project_reports,
            "retention": retention_report,
        }


class LearningSignalExtractor:
    """Proposal-only Continuous Engineering Improvement extractor from reviews & failures."""

    def __init__(self, db: ControlPlaneDB, sf_root: Path) -> None:
        self.db = db
        self.sf_root = sf_root

    def build_digest(self, *, project_slug: str | None = None) -> dict[str, Any]:
        """Mine `override_agent_review` entries and recurring failure fingerprints (read-only)."""
        overrides: list[dict[str, Any]] = []
        with self.db.connection() as conn:
            if project_slug:
                projs = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM projects_ref WHERE slug = ?", (project_slug,)
                    ).fetchall()
                ]
            else:
                projs = [
                    dict(r)
                    for r in conn.execute("SELECT * FROM projects_ref WHERE status != 'archived'").fetchall()
                ]

        for proj in projs:
            pdir = Path(proj["canonical_path"])
            rev_dir = pdir / "project-os" / "verification" / "reviews"
            if not rev_dir.is_dir():
                continue
            for rev_file in sorted(rev_dir.glob("*.review.json")):
                try:
                    data = json.loads(rev_file.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                fid = data.get("featureId") or rev_file.stem.replace(".review", "")
                for h in data.get("history") or []:
                    if h.get("action") in ("override_agent_review", "human_override"):
                        overrides.append({
                            "project_slug": proj["slug"],
                            "feature_id": fid,
                            "timestamp": h.get("timestamp", ""),
                            "summary": str(h.get("summary") or "")[:300],
                        })

        # Recurring failure fingerprints from SQLite runs table
        with self.db.connection() as conn:
            q = """
                SELECT p.slug AS project_slug, r.feature_id, r.error_family, r.error_fingerprint,
                       COUNT(*) AS occurrences, MAX(r.created_at) AS last_seen
                  FROM runs r
                  JOIN projects_ref p ON p.project_id = r.project_id
                 WHERE r.error_fingerprint IS NOT NULL AND r.error_fingerprint != ''
            """
            params: list[Any] = []
            if project_slug:
                q += " AND p.slug = ?"
                params.append(project_slug)
            q += " GROUP BY p.slug, r.feature_id, r.error_family, r.error_fingerprint ORDER BY occurrences DESC LIMIT 20"
            recurring = [dict(r) for r in conn.execute(q, params).fetchall()]

        # Proposal-only recommendations for knowledge-base/ and review rubrics
        recommendations: list[dict[str, Any]] = []
        if overrides:
            by_feat = Counter((o["project_slug"], o["feature_id"]) for o in overrides)
            for (pslug, fid), cnt in by_feat.most_common(5):
                recommendations.append({
                    "kind": "review_rubric_calibration",
                    "proposal_only": True,
                    "project_slug": pslug,
                    "feature_id": fid,
                    "evidence_count": cnt,
                    "suggestion": (
                        f"Human overrode agent review {cnt}x on {pslug}/{fid}; review false-positive patterns "
                        "and refine project-os context card or review rubric."
                    ),
                })
        for rec in recurring:
            if int(rec["occurrences"]) >= 2:
                recommendations.append({
                    "kind": "recurring_failure_runbook",
                    "proposal_only": True,
                    "project_slug": rec["project_slug"],
                    "feature_id": rec["feature_id"],
                    "evidence_count": int(rec["occurrences"]),
                    "error_family": rec["error_family"],
                    "suggestion": (
                        f"Recurring failure ({rec['error_family']}, fp={rec['error_fingerprint']}, ×{rec['occurrences']}) "
                        f"on {rec['project_slug']}/{rec['feature_id'] or 'project'}; capture root cause in knowledge-base/."
                    ),
                })

        return {
            "ok": True,
            "proposal_only": True,
            "generated_at": utc_now_iso(),
            "review_overrides_count": len(overrides),
            "review_overrides": overrides[:30],
            "recurring_failures": recurring,
            "recommendations": recommendations,
        }


def _cli_main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for Prefect flows / cron: `python3 -m control_plane.routines --once`."""
    parser = argparse.ArgumentParser(description="SoftwareFactory Control Plane Maintenance Routine Runner")
    parser.add_argument("--once", action="store_true", help="Run a single maintenance cycle and print JSON")
    parser.add_argument("--project", default="", help="Optional single project slug")
    parser.add_argument("--no-retention", action="store_true", help="Skip retention cleanup")
    parser.add_argument("--repair", action="store_true", help="Attempt AC-26 gated proactive repair")
    parser.add_argument("--force", action="store_true", help="Bypass resource-aware deferral")
    args = parser.parse_args(argv)

    sf_root = Path(os.environ.get("SF_ROOT") or Path(__file__).resolve().parent.parent.parent)
    from .runtime import ControlPlaneRuntime

    rt = ControlPlaneRuntime(sf_root=sf_root)
    try:
        rt.ensure_initialized()
        report = rt.routines.run_maintenance_cycle(
            project_slug=args.project.strip() or None,
            include_retention=not args.no_retention,
            attempt_proactive_repair=bool(args.repair),
            force=bool(args.force),
        )
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        return 0 if report.get("ok") else 1
    finally:
        rt.shutdown()


if __name__ == "__main__":
    sys.exit(_cli_main())
