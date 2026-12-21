"""Reconcile observations with remediation ownership. No worker or policy changes."""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime
from pathlib import Path

from .contracts import new_id, utc_now_iso
from .proactive_observer import build_review_content_signature

REVIEW = ("review_needs_fix", "review_blocked")
ADVISORY = "resource_security_advisory"


def key(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def safe_path(root, name):
    path = (root / name).resolve()
    if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size > 8_000_000:
        raise ValueError("missing or unsafe evidence")
    return path


def review_scope(root, feature, ev):
    """An unchanged review of old code cannot authorize an unattended fix."""
    if not re.fullmatch(r"[\w.-]+", feature) or ".." in feature:
        return [], "pending_verification"
    doc = safe_path(root, f"project-os/verification/reviews/{feature}.review.json")
    ar = json.loads(doc.read_text())["agentReview"]
    issues = ar["findings"]
    signature = build_review_content_signature(ar["status"], ar.get("gates"), issues)
    if ar["status"] not in ("blocked", "needs_fix") or signature != ev.get("content_signature"):
        return [], "stale"
    stamp = datetime.fromisoformat(ar["lastRunAt"].replace("Z", "+00:00"))
    paths = sorted({str(x["path"]) for x in issues})
    if not paths or any(Path(p).is_absolute() or ".." in Path(p).parts for p in paths):
        return [], "pending_verification"
    if not stamp.tzinfo or stamp.timestamp() > datetime.now().timestamp():
        return [], "pending_verification"
    if any(safe_path(root, path).stat().st_mtime > stamp.timestamp() for path in paths):
        return paths, "stale"
    gates = ar.get("gates") or {}
    if not any(gates.get(k) is False for k in ("h1DeterministicPass", "h2SecurityInvariants", "h3SourceIntegrity")):
        return paths, "pending_verification"
    return paths, "verified"


def dependency_scopes(root, ev):
    """Verify exact npm lock versions. Unknown formats stay pending for review."""
    rid = ev.get("resource_id")
    name = "next" if rid == "nextjs" else rid
    if not name or not re.fullmatch(r"(?:@[\w.-]+/)?[\w.-]+", name):
        return []
    results = []
    locks = (base / filename for base in (root, root / "app")
             for filename in ("package-lock.json", "pnpm-lock.yaml"))
    for lock in locks:
        if not lock.is_file():
            continue
        text = safe_path(root, str(lock)).read_text()
        if lock.name == "package-lock.json":
            versions = [v["version"] for k, v in json.loads(text)["packages"].items()
                        if k == "node_modules/" + name or k.endswith("/node_modules/" + name)]
        else:
            # Retain prerelease and unrecognized versions so they prevent automatic closure.
            text = text.split("\nsnapshots:", 1)[0]
            versions = re.findall(r"""(?m)^  ['"]?""" + re.escape(name) + r"""@([^'"\s:]+)['"]?:[ \t]*$""", text)
        advisories = ev.get("advisories") or []
        state = "pending_verification"
        if (versions and advisories and len(advisories) == ev.get("unique_advisory_count")
                and all(a.get("vulnerable_version_range") for a in advisories)):
            try:
                from resource_drift import version_in_range
            except ModuleNotFoundError:
                from scripts.resource_drift import version_in_range
            if all(re.fullmatch(r"\d+\.\d+\.\d+", v) for v in versions):
                if any(version_in_range(v, a["vulnerable_version_range"]) for v in versions for a in advisories):
                    state = "verified"
                elif all(a.get("first_patched_version") and
                         re.fullmatch(r"\d+\.\d+\.\d+", a["first_patched_version"]) and
                         v.split(".")[0] == a["first_patched_version"].split(".")[0] and
                         tuple(map(int, v.split("."))) >= tuple(map(int, a["first_patched_version"].split(".")))
                         for v in versions for a in advisories):
                    state = "pending_recheck"
        results.append((lock.relative_to(root).as_posix(), state))
    return results


def inspect_finding(row):
    cat, feature = row["category"], row["feature_id"] or ""
    fallback = [(feature or ".", "pending_verification")]
    try:
        ev = json.loads(row["evidence_json"])
        if not row["canonical_path"] or not Path(row["canonical_path"]).is_absolute():
            raise ValueError("Missing project root")
        root = Path(row["canonical_path"]).resolve(strict=True)
        if cat in REVIEW and re.fullmatch(r"[\w.-]+",feature) and ".." not in feature:
            paths, state = review_scope(root, feature, ev)
            return key(cat, feature, ev.get("content_signature") or row["fingerprint"]), [
                (p, state) for p in paths or [feature]]
        if cat == ADVISORY:
            ids = sorted(a.get("ghsa_id") or a.get("cve_id") or "" for a in ev.get("advisories", []))
            return key(cat, ev.get("resource_id"), ids or row["fingerprint"]), dependency_scopes(root, ev) or fallback
    except (AttributeError, KeyError, TypeError, ValueError, OSError, OverflowError, RecursionError):
        pass
    return key(cat, row["project_id"], row["fingerprint"]), fallback


def post_merge_evidence(db, wi):
    """Read live files outside the write transaction. Recheck ownership at commit."""
    with db.connection() as conn:
        row = conn.execute("""
            SELECT f.*, p.canonical_path FROM findings f JOIN projects_ref p USING(project_id)
            WHERE f.id=? AND f.project_id=? AND f.work_item_id=? AND f.status='linked'
        """, (wi["finding_id"], wi["project_id"], wi["id"])).fetchone()
        if not row:
            return None
        if row["category"] != ADVISORY:
            return row["evidence_json"], row["category"] not in REVIEW
        saved = conn.execute("""
            SELECT target_path, state, evidence_json FROM director_remediations WHERE finding_id=?
        """, (row["id"],)).fetchall()
    _, scopes = inspect_finding(row)
    patched = (
        bool(saved)
        and all(r["state"] in ("verified", "pending_recheck")
                and r["evidence_json"] == row["evidence_json"] for r in saved)
        and {r["target_path"] for r in saved} == {path for path, _ in scopes}
        and all(state == "pending_recheck" for _, state in scopes)
    )
    return row["evidence_json"], patched


def finish_repair(conn, wi, proof, now):
    """A fresh observer scan must clear review findings. H1 alone cannot do so."""
    if proof is None:
        return
    evidence, passed = proof
    params = (wi["finding_id"], wi["project_id"], wi["id"])
    if passed:
        result = conn.execute("""
            UPDATE findings SET status='resolved', resolved_at=?
            WHERE id=? AND project_id=? AND work_item_id=? AND status='linked'
              AND evidence_json=? AND NOT EXISTS (
                SELECT 1 FROM director_remediations r WHERE r.finding_id=findings.id
                AND (r.evidence_json!=findings.evidence_json OR r.state NOT IN ('verified','pending_recheck'))
              )
        """, (now, *params, evidence))
        if result.rowcount:
            conn.execute("UPDATE director_remediations SET state='resolved',updated_at=? WHERE finding_id=?",
                         (now, wi["finding_id"]))
            return
    # Release the completed work item for the next scan without losing its finding_id.
    conn.execute("""UPDATE findings SET status='open',work_item_id=NULL
        WHERE id=? AND project_id=? AND work_item_id=? AND status='linked'""", params)


def sync(db, project_id=None):
    if os.getenv("SF_FINDING_BRIDGE", "1") == "0":
        return None
    with db.connection() as conn:
        rows = conn.execute("""SELECT f.*,p.slug,p.canonical_path FROM findings f
          JOIN projects_ref p USING(project_id) WHERE p.status='active' AND f.status='open' AND f.work_item_id IS NULL
          AND (? IS NULL OR f.project_id=?) ORDER BY f.id""", (project_id, project_id)).fetchall()
    # Freeze linked evidence until the post-merge check. Inspect open findings outside the transaction.
    checked = [(f, *inspect_finding(f)) for f in rows]
    verified = {}
    now = utc_now_iso()
    with db.transaction() as conn:
        conn.execute("""UPDATE director_remediations SET state='resolved',updated_at=?
            WHERE state!='resolved' AND finding_id IN (SELECT id FROM findings WHERE status='resolved')""", (now,))
        for f, cause, scopes in checked:
            if not conn.execute("""SELECT 1 FROM findings WHERE id=? AND evidence_json=?
                AND status IN ('open','linked') AND work_item_id IS ?""",
                (f["id"], f["evidence_json"], f["work_item_id"])).fetchone():
                continue
            paths = [p for p, _ in scopes]
            current = [key(cause, f["project_id"], f["fingerprint"], p) for p in paths]
            conn.execute("""UPDATE director_remediations SET state='stale',updated_at=?
                WHERE finding_id=? AND state NOT IN ('stale','resolved')
                AND remediation_key NOT IN (SELECT value FROM json_each(?))""", (now, f["id"], json.dumps(current)))
            for rk, (path, state) in zip(current, scopes):
                conn.execute("""INSERT INTO director_remediations
                    (remediation_key,cause_group_key,finding_id,target_path,evidence_json,state,verified_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(remediation_key) DO UPDATE SET
                    recurrence_count=recurrence_count+(finding_id!=excluded.finding_id AND state='resolved'),
                    opportunity_id=CASE WHEN finding_id=excluded.finding_id AND evidence_json=excluded.evidence_json
                                        THEN opportunity_id END,
                    finding_id=excluded.finding_id,evidence_json=excluded.evidence_json,
                    state=excluded.state,verified_at=excluded.verified_at,updated_at=excluded.updated_at
                    WHERE state!=excluded.state OR finding_id!=excluded.finding_id OR evidence_json!=excluded.evidence_json""",
                    (rk, cause, f["id"], path, f["evidence_json"], state, now if state=="verified" else None, now))
            if f["work_item_id"] or not all(s=="verified" for _,s in scopes):
                continue
            verified[f["id"]] = paths
            # Product projects run via RoutineRunner + FixRunner, never as Factory paths.
            if f["slug"] != "factory" or not paths:
                continue
            fp = key(f["id"], current, f["evidence_json"])
            has_gov = any(
                r[1] == "writer_epoch"
                for r in conn.execute("PRAGMA table_info(kaizen_opportunities)").fetchall()
            )
            if has_gov:
                conn.execute("""INSERT INTO kaizen_opportunities
                    (id,project_slug,axis,playbook_key,category,title,description,target_paths_json,
                     evidence_json,fingerprint,created_at,updated_at,root_cause_key,
                     governance_tier,approval_state,classifier_version,writer_epoch)
                    VALUES(?,'factory','energy','energy-architecture-hardener','verified_bug',?,?,?,?,?,?,?,?,'auto','not_required','gov-v1',37)
                    ON CONFLICT(project_slug,fingerprint) DO NOTHING""",
                    (new_id("kopp"), "Fix " + f["category"], "Reproduce and verify finding " + f["id"],
                     json.dumps(paths), f["evidence_json"], fp, now, now, cause))
            else:
                conn.execute("""INSERT INTO kaizen_opportunities
                    (id,project_slug,axis,playbook_key,category,title,description,target_paths_json,
                     evidence_json,fingerprint,created_at,updated_at,root_cause_key)
                    VALUES(?,'factory','energy','energy-architecture-hardener','verified_bug',?,?,?,?,?,?,?,?)
                    ON CONFLICT(project_slug,fingerprint) DO NOTHING""",
                    (new_id("kopp"), "Fix " + f["category"], "Reproduce and verify finding " + f["id"],
                     json.dumps(paths), f["evidence_json"], fp, now, now, cause))
            conn.execute("""UPDATE director_remediations SET opportunity_id=(
                SELECT id FROM kaizen_opportunities WHERE project_slug='factory' AND fingerprint=?)
                WHERE remediation_key=? AND opportunity_id IS NULL""", (fp,current[0]))
    return verified
