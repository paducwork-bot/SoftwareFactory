"""Read-only queue ordering and per-pass ownership. Caller owns transaction and gates."""
import json
import os

from .factory_self_optimizer import FACTORY_SELF_OPT_CATEGORIES


def mode(slug):
    value = os.getenv("SF_BUG_FIRST", "active").lower()
    if value == "canary":
        return "active" if slug in os.getenv("SF_BUG_FIRST_PROJECTS", "factory").split(",") else "shadow"
    return value if value in ("active", "shadow") else "disabled"


# Running rows point at the current claim. Ignore that claim, even before its
# cycle exists. Older imports sometimes lack finished_at on terminal rows.
PREVIOUS = """(SELECT c.status FROM kaizen_cycles c
 WHERE c.opportunity_id=o.id AND c.status!='running'
 AND (o.status!='running' OR c.id IS NOT o.last_cycle_id)
 ORDER BY COALESCE(NULLIF(c.finished_at,''),c.created_at) DESC,c.rowid DESC LIMIT 1)"""
_CATEGORIES = ",".join(repr(c) for c in sorted(FACTORY_SELF_OPT_CATEGORIES))
PRIORITY = f"""CASE
 WHEN o.category='baseline_health_fix' THEN 0
 WHEN o.category='verified_bug' AND EXISTS (
   SELECT 1 FROM director_remediations r JOIN findings f ON f.id=r.finding_id
   JOIN projects_ref p ON p.project_id=f.project_id
   WHERE r.opportunity_id=o.id AND r.state='verified' AND p.slug=o.project_slug
     AND p.status='active' AND f.status IN ('open','linked')
     AND f.evidence_json=r.evidence_json AND f.severity='critical') THEN 0
 WHEN o.category='verified_bug' THEN 1
 WHEN o.category IN ({_CATEGORIES}) OR
    (o.category='critic_suggestion' AND o.title LIKE '%[Meta-Kaizen]%') THEN 2
 ELSE 3 END"""
ELIGIBLE = """(o.category!='verified_bug' OR EXISTS (
 SELECT 1 FROM director_remediations r JOIN findings f ON f.id=r.finding_id
 JOIN projects_ref p ON p.project_id=f.project_id
 WHERE r.opportunity_id=o.id AND r.state='verified' AND p.slug=o.project_slug
   AND p.status='active' AND f.status IN ('open','linked')
   AND f.evidence_json=r.evidence_json AND f.work_item_id IS NULL))"""
ORDER = """next_batch, priority_tier, severity_rank, retry_rank, {evidence},
 o.roi_score DESC, o.attempt_count, o.created_at, o.id"""
FIELDS = f"""{PRIORITY} AS priority_tier,
 CASE WHEN o.category='verified_bug' THEN
 (SELECT CASE f.severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END
 FROM director_remediations r JOIN findings f ON f.id=r.finding_id WHERE r.opportunity_id=o.id)
 ELSE 4 END AS severity_rank,
 CASE {PREVIOUS} WHEN 'deferred' THEN 0 WHEN 'failed' THEN 1 ELSE 2 END AS retry_rank"""


def choose(candidates, limit, running, exported, dirty, normalize, conflict, blocked=None, current_running=False):
    """Never propagate reservations through other reservations or indefinite locks."""
    owned, reserved, chosen = set(running), set(), []
    reason = "no_eligible_opportunity"
    phase = None
    for row in candidates:
        # Spill only if every earlier candidate was externally blocked. Such
        # locks may require human action. This does not move the batch cutoff.
        if row["next_batch"] and (current_running or phase == 0):
            break
        try:
            raw = json.loads(row["target_paths_json"])
            paths = normalize(raw) if isinstance(raw, list) else []
            if row["collision_guard"]:
                guard = json.loads(row["collision_guard"])
                if paths and isinstance(guard, dict):
                    paths.extend(normalize(guard.get("touched_paths")))
        except (TypeError, ValueError):
            paths = []
        def overlaps(locks):
            return locks and (not paths or conflict(paths, locks))
        if overlaps(exported):
            why = "target_paths_overlap_exported"
        elif overlaps(dirty):
            why = "target_paths_dirty_in_live_repo"
        elif overlaps(owned):
            phase = row["next_batch"]
            why = "target_paths_overlap_running"
            if row["priority_tier"] <= 1 and paths:
                reserved.update(paths)
        elif overlaps(reserved):
            why = "target_paths_reserved"
        else:
            phase = row["next_batch"]
            chosen.append(row)
            if len(chosen) >= limit or not paths:
                break
            owned.update(paths)
            continue
        if blocked is not None and len(blocked) < 30:
            blocked[row["id"]] = why
        if reason == "no_eligible_opportunity" or why == "target_paths_overlap_running":
            reason = why
    return chosen, "" if chosen else reason
