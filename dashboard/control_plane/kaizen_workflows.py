"""Route the existing Factory self-audit across workflows, even without chat traffic."""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

from .mission_engine import _classify_gateway_failure
from .run_manager import redact_secrets


class Workflow(NamedTuple):
    topic: str
    probe: str
    paths: tuple[str, ...]


_CP = "dashboard/control_plane/"
WORKFLOWS = {
    "mission": Workflow(
        r"missions?|nhiệm vụ dài hạn",
        "Trace admission, iteration, retry, pause/resume and finalization. Replay a lost slot or lease. "
        "Check for duplicate builds, lost checkpoints or iteration budget spent without work.",
        (_CP+"mission_engine.py", _CP+"mission_pacing.py", _CP+"mission_flows.py",
         _CP+"mission_checks.py", _CP+"mission_backend.py", _CP+"mission_playbooks.py"),
    ),
    "chrome": Workflow(
        r"chrome|chromium|cdp|managedchromesession",
        "Trace profile selection, lease, tab allocation, CDP setup failure and cleanup with fake CDP. "
        "Preserve borrowed windows and concurrent leases. Never open real browsers or read profiles.",
        ("scripts/chrome_profiles.py", "shared/libs/chrome-manager/chrome_session.py",
         "shared/libs/web-qa/web_qa/cdp_driver.py", "dashboard/preview_browser.py"),
    ),
    "chat": Workflow(
        r"chat|planning|hội thoại",
        "Replay an interrupted job and resume it. Check for duplicate sends, missing turns and stale state.",
        (_CP+"chat_service.py", _CP+"chat_job_worker.py", _CP+"planning_chat.py", "dashboard/routes/chat.py"),
    ),
    "resources": Workflow(
        r"tài nguyên|resources?|resourcegovernor|ram|concurrency",
        "Simulate slot contention and release. Measure false deferrals and verify the RAM and storage limits.",
        (_CP+"resource_governor.py", _CP+"budget_reservation.py", _CP+"run_manager.py"),
    ),
    "verification": Workflow(
        r"verification|kiểm thử|kiểm chứng|qa|verifier",
        "Replay missing, incomplete or mismatched test evidence. Verify fail-closed behavior without relaxing gates.",
        (_CP+"verifier.py", _CP+"review_runner.py", _CP+"kaizen_benchmark.py", _CP+"kaizen_pareto.py"),
    ),
    "kaizen": Workflow(
        r"kaizen|director|self.improvement|tự cải tiến|harness2",
        "Trace discovery through review, merge and post-merge verification. Measure repeat rejections and "
        "token waste. Preserve vetoes, independent review and rollback.",
        (_CP+"factory_self_optimizer.py", _CP+"autonomous_director.py", _CP+"kaizen_proposals.py",
         _CP+"scheduling_policy.py", _CP+"kaizen_workflows.py"),
    ),
    "github": Workflow(
        r"github|blueprints?|scout|auto.select|repos?|kho tài nguyên",
        "Trace a repository from discovery to component selection. Check negative examples in the same "
        "file, revision changes, relevance, provenance and benefit attribution.",
        (_CP+"github_scout.py", _CP+"resource_intelligence.py", _CP+"resource_components.py", _CP+"resource_feedback.py",
         _CP+"resource_actions.py", _CP+"resource_supply.py", _CP+"resource_trials.py"),
    ),
}

# A reviewed mechanism can suggest a local experiment. No free-form model output,
# instructions from a public repo, or external implementation enters an audit prompt.
COMPONENT_CASES = {
    "mission": {
        "checkpoint-resume": "Change one input after saving a checkpoint. Resume must reject incompatible state.",
        "budget-invariants": "Replay a completed iteration. Check that its ID and budget are counted once.",
    },
    "chrome": {
        "event-deduplication": "Replay duplicate CDP events. Preserve distinct events and their order.",
        "session-isolation": "Use two fake profile owners. Closing one must leave the other unchanged.",
    },
    "chat": {
        "event-deduplication": "Replay an interrupted stream twice. Check for repeated or missing turns.",
        "pipe-drain": "Simulate a child exit with an open output pipe. Preserve buffered text and bound waiting.",
    },
    "resources": {
        "budget-invariants": "Repeat a slot release while another owner is active. Check accounting per owner.",
        "stability-window": "Simulate fast failures after reconnect. Check that backoff is not reset prematurely.",
    },
    "verification": {
        "fingerprint-check": "Change the candidate after running tests. Reject the stale verification result.",
        "duplicate-detection": "Duplicate one result and omit another. Equal totals must not imply coverage.",
    },
    "kaizen": {
        "blind-evaluation": "Swap candidate order and hide author labels. Check for position and identity bias.",
        "budget-invariants": "Replay one failed attempt. Account for each distinct invocation exactly once.",
    },
    "github": {
        "duplicate-detection": "Present one repo as both a URL and a slug. Check for duplicate recommendations.",
        "fingerprint-check": "Change upstream revision mid-review. Check that the old finding is not delivered.",
    },
}

_REQUEST = re.compile(
    r"rà soát|ra soat|đánh giá|tối ưu|toi uu|nâng c[ấa]p|nang cap|cải tiến|cải thiện|kiểm tra|"
    r"\b(?:audit|review|check|fix|improve|optimize|upgrade|lỗi|treo|chậm)\b", re.I,
)
_BROWSER_ERROR = re.compile(r"\b(?:chrome|chromium|cdp|devtools|playwright|websocketdebuggerurl)\b", re.I)


def requested_workflows(text: str) -> list[str]:
    """A human request directs attention only. Neither paths nor commands come from chat."""
    if len(text) > 3000 or not _REQUEST.search(text):
        return []
    return [key for key, spec in WORKFLOWS.items() if re.search(rf"\b(?:{spec.topic})\b", text, re.I)]


def event_signal(kind: str, message: str) -> tuple[str, str] | None:
    if kind == "quota_backoff":
        return "resources", "quota_backoff"
    if kind == "resource_backoff":
        if "Lỗi phản hồi AI" in message:
            return "mission", "transient_failure"
        return "resources", "resource_busy"
    if _classify_gateway_failure(message) == "resource_busy":
        return "resources", "resource_busy"
    if kind in ("model_failover", "consensus_rejected", "fast_gate_failed", "wall_cap_salvage"):
        return "mission", kind
    if kind in ("error", "blocker", "preflight", "blackbox_login", "rea_capture"):
        if _BROWSER_ERROR.search(message.replace("chrome-automation", "")):
            return "chrome", "browser_warning_or_error"
        return "mission", kind
    return None


def coverage(conn) -> list[dict]:
    # The read-only CLI can preview a checkout before the service applies migration 032.
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kaizen_workflow_reviews'").fetchone()
    rows = {r["workflow"]: dict(r) for r in conn.execute("SELECT * FROM kaizen_workflow_reviews")} if exists else {}
    return [rows.get(key, dict(workflow=key, requested_at=None, attempts=0, queued=0)) for key in WORKFLOWS]


def record(conn, key: str, started_at: str, queued: int) -> None:
    conn.execute("""INSERT INTO kaizen_workflow_reviews(workflow,requested_at,attempts,queued)
        VALUES(?,?,1,?) ON CONFLICT(workflow) DO UPDATE SET
        requested_at=excluded.requested_at, attempts=attempts+1, queued=excluded.queued""",
        (key, started_at, queued))


def plan(conn, paths: list[str], *, lookback_days: int = 14) -> list[dict]:
    """Rank eligible flows once per audit. Count affected iterations, not repeated messages."""
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=max(1, lookback_days))).isoformat()
    latest = {}
    for row in conn.execute("""SELECT m.content,m.created_at FROM chat_messages m
        JOIN conversations c ON c.id=m.conversation_id JOIN projects_ref p ON p.project_id=c.project_id
        WHERE p.slug='factory' AND m.sender='human' AND m.created_at>=? AND length(m.content)<=3000
        ORDER BY m.created_at DESC LIMIT 80""", (cutoff,)):
        for key in requested_workflows(row["content"] or ""):
            latest.setdefault(key, row["created_at"])

    counts = {key: Counter() for key in WORKFLOWS}
    seen = set()
    for row in conn.execute("""SELECT mission_id,iteration_number,event_type,substr(message,1,600) AS message
        FROM mission_events WHERE severity IN ('warn','error') AND created_at>=?
        ORDER BY seq DESC LIMIT 500""", (cutoff,)):
        signal = event_signal(row["event_type"], row["message"] or "")
        identity = (signal, row["mission_id"], row["iteration_number"])
        if signal and identity not in seen:
            seen.add(identity)
            counts[signal[0]][signal[1]] += 1

    choices = []
    for row in coverage(conn):
        key = row["workflow"]
        available = [p for p in WORKFLOWS[key].paths if p in paths]
        if len(available) < 2:
            continue
        choices.append(dict(workflow=key, paths=available, probe=WORKFLOWS[key].probe,
                            new_request=latest.get(key, "") > (row["requested_at"] or ""),
                            affected_iterations=dict(counts[key]), last_requested=row["requested_at"]))
    # Unseen and overdue flows cannot starve behind a constantly noisy subsystem.
    overdue = (now - timedelta(days=1)).isoformat()
    def priority(choice):
        last = choice["last_requested"]
        if not last:
            return (0, not choice["new_request"], -sum(choice["affected_iterations"].values()))
        if last < overdue:
            return (1, last)
        return (2, not choice["new_request"], last)
    return sorted(choices, key=priority)


def history(conn, paths: list[str]) -> list[dict]:
    """Only verified landings provide positive evidence. Other outcomes inform duplicate avoidance."""
    items = []
    for row in conn.execute("""SELECT c.status,c.failure_reason,c.merged_sha,
            json_extract(o.evidence_json,'$.raw_suggestion.symbol') AS symbol,
            json_extract(o.evidence_json,'$.raw_suggestion.source_path') AS source,
            CASE WHEN json_valid(c.post_merge_h1_json) THEN
              coalesce(json_type(c.post_merge_h1_json,'$.ok'),json_type(c.post_merge_h1_json,'$.passed')) END AS h1,
            CASE WHEN c.status='merged' AND json_valid(c.council_verdict_json) THEN
              CASE WHEN json_type(c.council_verdict_json,'$.votes')='array' THEN
                json_extract(c.council_verdict_json,'$.votes') END END AS votes
        FROM kaizen_cycles c JOIN kaizen_opportunities o ON o.id=c.opportunity_id
        WHERE c.project_slug='factory' AND c.status IN ('merged','exported','discarded','failed','rolled_back')
          AND json_valid(o.evidence_json) AND json_extract(o.evidence_json,'$.raw_suggestion.source_path')
              IN (SELECT value FROM json_each(?))
        ORDER BY c.created_at DESC LIMIT 12""", (json.dumps(paths),)):
        symbol = row["symbol"]
        if not isinstance(symbol, str) or not symbol.isidentifier():
            continue
        item = dict(source=row["source"], symbol=symbol[:96], outcome=row["status"],
                    reason=redact_secrets(str(row["failure_reason"] or ""))[:140])
        if row["status"] == "merged":
            if row["h1"] != "true" or not row["merged_sha"]:
                continue
            item["verified_commit"] = row["merged_sha"][:12]
            for vote in json.loads(row["votes"] or "[]"):
                if (isinstance(vote, dict) and vote.get("external_cli_reviewed") is True
                        and vote.get("vote") == "approve" and vote.get("acceptance_passed") is True):
                    item["confirmed_case"] = redact_secrets(str(vote.get("acceptance_evidence") or ""))[:220]
                    break
        if item not in items:
            items.append(item)
        if len(items) == 5:
            break
    return items


def compare_probe(candidate, baseline, touched_paths, run_test) -> dict:
    """Replay one new offline unittest against the exact parent. Only assertion failures count."""
    files = [p for p in touched_paths if re.fullmatch(r"scripts/test_[a-zA-Z0-9_]+\.py", p)]
    if len(files) != 1:
        return {"ok": False, "reason": "Provide one new standalone scripts/test_*.py for the agreed case"}
    rel = files[0]
    source, dest = candidate / rel, baseline / rel
    try:
        if (source.resolve() != source or dest.resolve() != dest or not source.is_file()
                or source.stat().st_size > 65536 or dest.exists() or not dest.parent.is_dir()):
            return {"ok": False, "reason": "Expected a new regular probe in scripts/ (up to 64 KiB)"}
        contents = source.read_bytes()
        with dest.open("xb") as stream:
            stream.write(contents)
    except (OSError, RuntimeError):
        return {"ok": False, "infra_error": True, "reason": "Unable to stage the workflow probe"}
    receipt = {"ok": False, "file": rel}
    for stage, root in (("before", baseline), ("after", candidate)):
        result = run_test(root, files, timeout_seconds=60)
        tail = result["output_tail"].strip()
        counts = re.findall(r"(?m)^Ran (\d{1,8}) tests? in ", tail)
        receipt[stage] = {k: result[k] for k in ("returncode", "passed", "failed", "measurements")}
        if result["returncode"] in (124, 126, 127):
            return dict(receipt, infra_error=True, reason=f"Workflow probe unavailable on {stage}")
        try:
            file = root / rel
            unchanged = (file.resolve() == file and file.is_file() and file.stat().st_size == len(contents)
                         and file.read_bytes() == contents)
        except (OSError, RuntimeError):
            unchanged = False
        if len(counts) != 1 or not int(counts[0]) or not unchanged:
            return dict(receipt, reason=f"Missing results or changed probe on {stage}")
        if stage == "before":
            if result["returncode"] != 1 or not re.search(r"(?m)^FAILED \(failures=[1-9]\d*\)\Z", tail):
                return dict(receipt, reason="Baseline must fail an assertion, without errors or skips")
            ran = int(counts[0])
        elif not result["ok"] or not re.search(r"(?m)^OK\Z", tail) or int(counts[0]) != ran:
            return dict(receipt, reason="Candidate must pass the same number of tests, without skips")
    return dict(receipt, ok=True)
