#!/usr/bin/env python3
"""Standalone regression tests for ProactiveObserver review occurrence dedup and incomplete scan safety.

Covers:
  - 100 repeated scans of an unchanged review keep occurrence_count == 1 while updating last_seen_at
  - Deterministic, versioned content_signature ignores JSON key order and volatile metadata
  - Meaningful evidence changes increment occurrence_count by 1; list order is preserved
  - Legacy callers without content_signature and non-review categories preserve increment behavior
  - One-time backfill of unsigned legacy review rows, idempotency key guard, linked status, severity
  - Clean review auto-resolve, recurrence after resolve, status transition, Phase 1 placeholder skip
  - Multi-source review group (A + B) transient read/decode/schema error does NOT emit partial signature,
    does NOT inflate occurrence_count, does NOT auto-resolve, and does NOT refresh last_seen_at
  - Directory listing errors (PermissionError / OSError / broken symlink) are NOT swallowed by glob,
    log diagnostic warnings, defer review reconciliation while reconciling other categories, and recover
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from control_plane import governance_store as gov_mod  # noqa: E402
from control_plane import proactive_observer as obs_mod  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.governance_store import GovernanceStore  # noqa: E402
from control_plane.proactive_observer import (  # noqa: E402
    ProactiveObserver,
    build_review_content_signature,
)


def _init_project(project_dir: Path) -> None:
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "project-os" / "verification" / "features").mkdir(parents=True)
    (project_dir / "project-os" / "verification" / "reviews").mkdir(parents=True)
    (project_dir / "project-os" / "current-state.md").write_text("# Current State\nOK\n", encoding="utf-8")
    (project_dir / "project-os" / "architecture.md").write_text("# Architecture\nOK\n", encoding="utf-8")


class _MonotonicIsoClock:
    def __init__(self, start_sec: int = 1) -> None:
        self._tick = start_sec

    def __call__(self) -> str:
        t = self._tick
        self._tick += 1
        mins, secs = divmod(t, 60)
        hrs, mins = divmod(mins, 60)
        return f"2026-12-15T{hrs:02d}:{mins:02d}:{secs:02d}Z"


class TestObserverReviewOccurrence(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_obs_rev_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        self.gov = GovernanceStore(self.db)
        self.proj_dir = self.vol / "projects" / "products" / "alpha"
        _init_project(self.proj_dir)
        self.reviews_dir = self.proj_dir / "project-os" / "verification" / "reviews"

        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                VALUES ('proj_alpha', 'alpha', 'alpha', ?, 'active', '2026-12-01T00:00:00Z')
                """,
                (str(self.proj_dir),),
            )
        self.obs = ProactiveObserver(self.db, self.gov, sf_root=SF_ROOT)

    def tearDown(self) -> None:
        # Ensure any chmod-restricted directories are restored before cleanup
        if self.reviews_dir.exists() and not self.reviews_dir.is_symlink():
            try:
                os.chmod(self.reviews_dir, 0o755)
            except OSError:
                pass
        self.db.close_all_connections()
        self._tmp.cleanup()

    def _write_review(self, filename: str, payload: dict) -> Path:
        path = self.reviews_dir / filename
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def _get_review_findings(self, status: str | None = "open") -> list[dict]:
        rows = self.gov.list_findings(project_id="proj_alpha", status=status, limit=100)
        return [r for r in rows if r["category"] in ("review_blocked", "review_needs_fix")]

    def _observe(self) -> dict:
        return self.obs.observe_project("alpha", trigger_source="schedule", manifest_projects={})

    def test_100_repeated_scans_and_evidence_changes(self) -> None:
        clock = _MonotonicIsoClock()
        review_payload = {
            "featureId": "feat.a",
            "agentReview": {
                "status": "needs_fix",
                "score": 62,
                "summary": "Initial failure summary",
                "timestamp": "2026-12-15T00:00:01Z",
                "gates": {
                    "h1DeterministicPass": False,
                    "h2SecurityInvariants": True,
                    "h3SourceIntegrity": True,
                    "updatedAt": "2026-12-15T00:00:01Z",
                },
                "findings": [
                    {"id": "F1", "severity": "high", "message": "add() subtracts", "runId": "r1"},
                    {"id": "F2", "severity": "medium", "message": "missing edge test", "run_id": "r1"},
                ],
            },
        }
        self._write_review("feat.a.review.json", review_payload)

        with mock.patch.object(gov_mod, "utc_now_iso", side_effect=clock):
            t0 = time.perf_counter()
            first_seen = None
            last_seen = None
            for idx in range(100):
                res = self._observe()
                self.assertTrue(res["ok"])
                rows = self._get_review_findings("open")
                self.assertEqual(len(rows), 1)
                if idx == 0:
                    first_seen = rows[0]["last_seen_at"]
                last_seen = rows[0]["last_seen_at"]
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

            rows = self._get_review_findings("open")
            self.assertEqual(len(rows), 1)
            fnd = rows[0]
            self.assertEqual(fnd["occurrence_count"], 1)
            self.assertGreater(last_seen, first_seen)
            ev = fnd["evidence"]
            self.assertRegex(ev["content_signature"], r"^v1:[0-9a-f]{64}$")
            self.assertNotIn("gates", ev)
            self.assertNotIn("findings", ev)

            # Reordering JSON keys + changing volatile metadata & dynamic summary must NOT increment
            reordered = {
                "agentReview": {
                    "findings": [
                        {"runId": "r999", "message": "add() subtracts", "severity": "high", "id": "F1"},
                        {"run_id": "r999", "message": "missing edge test", "id": "F2", "severity": "medium"},
                    ],
                    "gates": {
                        "updatedAt": "2026-12-15T23:59:59Z",
                        "h3SourceIntegrity": True,
                        "h2SecurityInvariants": True,
                        "h1DeterministicPass": False,
                    },
                    "summary": "Dynamic regenerated summary #2",
                    "timestamp": "2026-12-15T23:59:59Z",
                    "score": 65,
                    "status": "needs_fix",
                },
                "featureId": "feat.a",
            }
            self._write_review("feat.a.review.json", reordered)
            self._observe()
            fnd_reordered = self._get_review_findings("open")[0]
            self.assertEqual(fnd_reordered["occurrence_count"], 1)
            self.assertEqual(fnd_reordered["evidence"]["summary"], "Dynamic regenerated summary #2")
            self.assertGreater(fnd_reordered["last_seen_at"], last_seen)

            # Meaningful evidence change (new finding) increments exactly once
            changed = json.loads(json.dumps(review_payload))
            changed["agentReview"]["findings"].append({"id": "F3", "severity": "low", "message": "lint"})
            self._write_review("feat.a.review.json", changed)
            self._observe()
            fnd_changed = self._get_review_findings("open")[0]
            self.assertEqual(fnd_changed["occurrence_count"], 2)

            # Re-scanning the changed payload keeps count at 2
            self._observe()
            self.assertEqual(self._get_review_findings("open")[0]["occurrence_count"], 2)

            # Reordering findings list is preserved (not blindly treated as unordered) -> increments to 3
            reordered_list = json.loads(json.dumps(changed))
            reordered_list["agentReview"]["findings"].reverse()
            self._write_review("feat.a.review.json", reordered_list)
            self._observe()
            self.assertEqual(self._get_review_findings("open")[0]["occurrence_count"], 3)

        metrics = {
            "scans_100_occurrence_count": fnd["occurrence_count"],
            "scans_100_elapsed_ms": elapsed_ms,
            "key_reorder_stable": fnd_reordered["occurrence_count"] == 1,
            "evidence_change_incremented": fnd_changed["occurrence_count"] == 2,
        }
        print(f"KAIZEN_METRICS {json.dumps(metrics, sort_keys=True)}")

    def test_legacy_callers_backfill_idempotency_and_concurrency(self) -> None:
        # 1) Legacy caller without content_signature still increments on every active conflict
        fp_legacy = "fp_legacy_review_caller"
        for expected in (1, 2, 3):
            res = self.gov.upsert_finding(
                project_id="proj_alpha",
                feature_id="feat.legacy",
                trigger_source="schedule",
                category="review_needs_fix",
                severity="medium",
                evidence={"summary": f"scan {expected}"},
                fingerprint=fp_legacy,
            )
            self.assertEqual(res["finding"]["occurrence_count"], expected)

        # 2) One-time backfill of unsigned legacy row with valid content_signature keeps count == 3
        sig1 = build_review_content_signature("needs_fix", {"h1DeterministicPass": False}, [{"id": "A"}])
        sig2 = build_review_content_signature("needs_fix", {"h1DeterministicPass": False}, [{"id": "B"}])
        r_backfill = self.gov.upsert_finding(
            project_id="proj_alpha",
            feature_id="feat.legacy",
            trigger_source="schedule",
            category="review_needs_fix",
            severity="medium",
            evidence={"summary": "backfill", "content_signature": sig1},
            fingerprint=fp_legacy,
        )
        self.assertEqual(r_backfill["finding"]["occurrence_count"], 3)
        # Repeat same signature -> stays 3
        r_same = self.gov.upsert_finding(
            project_id="proj_alpha",
            feature_id="feat.legacy",
            trigger_source="schedule",
            category="review_needs_fix",
            severity="medium",
            evidence={"summary": "repeat", "content_signature": sig1},
            fingerprint=fp_legacy,
        )
        self.assertEqual(r_same["finding"]["occurrence_count"], 3)
        # Changed signature -> increments to 4
        r_diff = self.gov.upsert_finding(
            project_id="proj_alpha",
            feature_id="feat.legacy",
            trigger_source="schedule",
            category="review_needs_fix",
            severity="medium",
            evidence={"summary": "changed", "content_signature": sig2},
            fingerprint=fp_legacy,
        )
        self.assertEqual(r_diff["finding"]["occurrence_count"], 4)

        # 3) Non-review category always increments even if content_signature is present
        for expected in (1, 2):
            res_nr = self.gov.upsert_finding(
                project_id="proj_alpha",
                feature_id=None,
                trigger_source="schedule",
                category="doc_stale",
                severity="low",
                evidence={"path": "x", "content_signature": sig1},
                fingerprint="fp_non_review",
            )
            self.assertEqual(res_nr["finding"]["occurrence_count"], expected)

        # 4) trigger_idempotency_key guard still short-circuits
        r_i1 = self.gov.upsert_finding(
            project_id="proj_alpha",
            feature_id="feat.idem",
            trigger_source="event",
            category="review_blocked",
            severity="high",
            evidence={"content_signature": sig1},
            fingerprint="fp_idem_review",
            trigger_idempotency_key="evt:1",
        )
        r_i2 = self.gov.upsert_finding(
            project_id="proj_alpha",
            feature_id="feat.idem",
            trigger_source="event",
            category="review_blocked",
            severity="high",
            evidence={"content_signature": sig2},
            fingerprint="fp_idem_review",
            trigger_idempotency_key="evt:1",
        )
        self.assertTrue(r_i1["created"])
        self.assertTrue(r_i2["deduplicated"])
        self.assertEqual(r_i2["dedup_reason"], "idempotency_key")
        self.assertEqual(r_i2["finding"]["occurrence_count"], 1)

        # 5) Concurrent upserts with identical valid signature -> 1 row, occurrence_count == 1
        barrier = threading.Barrier(10)
        errors: list[Exception] = []

        def worker() -> None:
            try:
                barrier.wait(timeout=5)
                self.gov.upsert_finding(
                    project_id="proj_alpha",
                    feature_id="feat.conc",
                    trigger_source="schedule",
                    category="review_needs_fix",
                    severity="medium",
                    evidence={"content_signature": sig1},
                    fingerprint="fp_conc_signed",
                )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(errors, [])
        conc_rows = [
            f for f in self.gov.list_findings(project_id="proj_alpha", status="open", limit=100)
            if f["fingerprint"] == "fp_conc_signed"
        ]
        self.assertEqual(len(conc_rows), 1)
        self.assertEqual(conc_rows[0]["occurrence_count"], 1)

    def test_lifecycle_linked_severity_recurrence_transition_and_placeholder(self) -> None:
        # Phase 1 clean placeholder creates NO finding
        self._write_review(
            "feat.p1.review.json",
            {
                "featureId": "feat.p1",
                "agentReview": {
                    "status": "needs_fix",
                    "gates": {
                        "h1DeterministicPass": None,
                        "h2SecurityInvariants": True,
                        "h3SourceIntegrity": True,
                    },
                    "findings": [],
                },
            },
        )
        self._observe()
        self.assertEqual(self._get_review_findings("open"), [])

        # Blocked review creates review_blocked (severity=high)
        blocked_payload = {
            "featureId": "feat.life",
            "agentReview": {
                "status": "blocked",
                "gates": {"h1DeterministicPass": False},
                "findings": [{"id": "B1"}],
            },
        }
        self._write_review("feat.life.review.json", blocked_payload)
        self._observe()
        f_blocked = self._get_review_findings("open")[0]
        self.assertEqual(f_blocked["category"], "review_blocked")
        self.assertEqual(f_blocked["severity"], "high")
        self.assertEqual(f_blocked["occurrence_count"], 1)

        # Link finding to a work item and escalate severity to critical -> re-scan preserves link & severity
        wi = self.db.create_work_item(
            project_id="proj_alpha",
            feature_id="feat.life",
            execution_profile="fix",
            title="Fix life",
        )
        with self.db.transaction() as conn:
            conn.execute("UPDATE findings SET severity = 'critical' WHERE id = ?", (f_blocked["id"],))
        self.gov.link_finding_to_work_item(f_blocked["id"], wi["id"])
        self._observe()
        linked_rows = self._get_review_findings("linked")
        self.assertEqual(len(linked_rows), 1)
        self.assertEqual(linked_rows[0]["id"], f_blocked["id"])
        self.assertEqual(linked_rows[0]["work_item_id"], wi["id"])
        self.assertEqual(linked_rows[0]["severity"], "critical")
        self.assertEqual(linked_rows[0]["occurrence_count"], 1)

        # Resolve linked finding manually, then re-observe same content -> brand-new active row
        self.gov.resolve_finding(f_blocked["id"], status="resolved")
        self._observe()
        reopened = self._get_review_findings("open")
        self.assertEqual(len(reopened), 1)
        self.assertNotEqual(reopened[0]["id"], f_blocked["id"])
        self.assertEqual(reopened[0]["occurrence_count"], 1)

        # Transition blocked -> needs_fix resolves review_blocked and creates review_needs_fix
        self._write_review(
            "feat.life.review.json",
            {
                "featureId": "feat.life",
                "agentReview": {
                    "status": "needs_fix",
                    "gates": {"h1DeterministicPass": False},
                    "findings": [{"id": "N1"}],
                },
            },
        )
        self._observe()
        open_after_trans = self._get_review_findings("open")
        self.assertEqual(len(open_after_trans), 1)
        self.assertEqual(open_after_trans[0]["category"], "review_needs_fix")
        self.assertEqual(open_after_trans[0]["occurrence_count"], 1)

        # Clean review resolves open review finding
        self._write_review(
            "feat.life.review.json",
            {
                "featureId": "feat.life",
                "agentReview": {"status": "approved", "gates": {"h1DeterministicPass": True}, "findings": []},
            },
        )
        self._observe()
        self.assertEqual(self._get_review_findings("open"), [])

    def test_multisource_group_transient_read_error_preserves_signature_count_and_last_seen(self) -> None:
        clock = _MonotonicIsoClock()
        payload_a = {
            "featureId": "feat.multi",
            "agentReview": {
                "status": "needs_fix",
                "score": 70,
                "summary": "Source A",
                "gates": {"h1DeterministicPass": False},
                "findings": [{"id": "A1"}],
            },
        }
        payload_b = {
            "featureId": "feat.multi",
            "agentReview": {
                "status": "needs_fix",
                "score": 55,
                "summary": "Source B",
                "gates": {"h1DeterministicPass": False},
                "findings": [{"id": "B1"}],
            },
        }
        self._write_review("feat.multi.review.json", payload_a)
        file_b = self._write_review("feat.multi.aux.review.json", payload_b)
        # Create a non-review doc_stale finding by removing architecture.md temporarily
        arch_doc = self.proj_dir / "project-os" / "architecture.md"
        arch_content = arch_doc.read_text(encoding="utf-8")
        arch_doc.unlink()

        with mock.patch.object(gov_mod, "utc_now_iso", side_effect=clock):
            # 1) Full scan A + B
            self._observe()
            rev_rows = self._get_review_findings("open")
            self.assertEqual(len(rev_rows), 1)
            f1 = rev_rows[0]
            self.assertEqual(f1["occurrence_count"], 1)
            sig_ab = f1["evidence"]["content_signature"]
            last_seen_t1 = f1["last_seen_at"]
            self.assertEqual(f1["evidence"]["findings_count"], 2)

            doc_open = [
                f for f in self.gov.list_findings(project_id="proj_alpha", status="open", limit=100)
                if f["category"] == "doc_stale"
            ]
            self.assertEqual(len(doc_open), 1)

            # 2) Corrupt B (invalid JSON) AND fix architecture.md so doc_stale must still auto-resolve
            file_b.write_text("{corrupt-json", encoding="utf-8")
            arch_doc.write_text(arch_content, encoding="utf-8")
            with self.assertLogs(obs_mod.logger, level="WARNING") as cm:
                res_degraded = self._observe()
            self.assertTrue(any("feat.multi.aux.review.json" in line for line in cm.output))
            self.assertIn(doc_open[0]["id"], res_degraded["resolved_finding_ids"])

            rev_after_corrupt = self._get_review_findings("open")
            self.assertEqual(len(rev_after_corrupt), 1)
            f2 = rev_after_corrupt[0]
            self.assertEqual(f2["id"], f1["id"])
            self.assertEqual(f2["occurrence_count"], 1)
            self.assertEqual(f2["evidence"]["content_signature"], sig_ab)
            self.assertEqual(f2["last_seen_at"], last_seen_t1)

            # 2b) Decode error (invalid UTF-8 bytes) on B also defers group without inflating count or last_seen_at
            file_b.write_bytes(b"\xff\xfe\xfd")
            with self.assertLogs(obs_mod.logger, level="WARNING") as cm_decode:
                self._observe()
            self.assertTrue(any("UnicodeDecodeError" in line for line in cm_decode.output))
            f2b = self._get_review_findings("open")[0]
            self.assertEqual(f2b["occurrence_count"], 1)
            self.assertEqual(f2b["evidence"]["content_signature"], sig_ab)
            self.assertEqual(f2b["last_seen_at"], last_seen_t1)

            # 2c) Unreadable file (chmod 0o000) on B also defers group without inflating count or last_seen_at
            if os.geteuid() != 0:
                self._write_review("feat.multi.aux.review.json", payload_b)
                os.chmod(file_b, 0o000)
                try:
                    with self.assertLogs(obs_mod.logger, level="WARNING") as cm_fperm:
                        self._observe()
                finally:
                    os.chmod(file_b, 0o644)
                self.assertTrue(any("PermissionError" in line for line in cm_fperm.output))
                f2c = self._get_review_findings("open")[0]
                self.assertEqual(f2c["occurrence_count"], 1)
                self.assertEqual(f2c["evidence"]["content_signature"], sig_ab)
                self.assertEqual(f2c["last_seen_at"], last_seen_t1)

            # 3) Recover B with original content -> count MUST stay 1, last_seen_at MUST advance
            self._write_review("feat.multi.aux.review.json", payload_b)
            self._observe()
            f3 = self._get_review_findings("open")[0]
            self.assertEqual(f3["id"], f1["id"])
            self.assertEqual(f3["occurrence_count"], 1)
            self.assertEqual(f3["evidence"]["content_signature"], sig_ab)
            self.assertGreater(f3["last_seen_at"], last_seen_t1)

            # 4) Scoped schema corruption in B (valid featureId + status, invalid findings type)
            #    while another independent feature feat.other is valid and still reconciles!
            last_seen_t3 = f3["last_seen_at"]
            self._write_review(
                "feat.other.review.json",
                {
                    "featureId": "feat.other",
                    "agentReview": {
                        "status": "blocked",
                        "gates": {"h1DeterministicPass": False},
                        "findings": [{"id": "O1"}],
                    },
                },
            )
            self._write_review(
                "feat.multi.aux.review.json",
                {
                    "featureId": "feat.multi",
                    "agentReview": {"status": "needs_fix", "gates": {}, "findings": "NOT_A_LIST"},
                },
            )
            with self.assertLogs(obs_mod.logger, level="WARNING") as cm_scoped:
                self._observe()
            self.assertTrue(any("agentReview.findings" in line for line in cm_scoped.output))

            by_feat = {r["feature_id"]: r for r in self._get_review_findings("open")}
            self.assertIn("feat.multi", by_feat)
            self.assertIn("feat.other", by_feat)
            self.assertEqual(by_feat["feat.multi"]["occurrence_count"], 1)
            self.assertEqual(by_feat["feat.multi"]["evidence"]["content_signature"], sig_ab)
            self.assertEqual(by_feat["feat.multi"]["last_seen_at"], last_seen_t3)
            self.assertEqual(by_feat["feat.other"]["occurrence_count"], 1)

            # 5) Full scan recovers and clean reviews auto-resolve normally
            self._write_review("feat.multi.aux.review.json", payload_b)
            self._observe()
            by_feat_rec = {r["feature_id"]: r for r in self._get_review_findings("open")}
            self.assertEqual(by_feat_rec["feat.multi"]["occurrence_count"], 1)
            self.assertGreater(by_feat_rec["feat.multi"]["last_seen_at"], last_seen_t3)

            for fname, fid in (
                ("feat.multi.review.json", "feat.multi"),
                ("feat.multi.aux.review.json", "feat.multi"),
                ("feat.other.review.json", "feat.other"),
            ):
                self._write_review(fname, {"featureId": fid, "agentReview": {"status": "approved", "findings": []}})
            self._observe()
            self.assertEqual(self._get_review_findings("open"), [])

    def test_corrupt_review_with_mismatched_filename_stem_does_not_auto_resolve(self) -> None:
        clock = _MonotonicIsoClock()
        rev_path = self._write_review(
            "unrelated_filename.review.json",
            {
                "featureId": "feat.real_id",
                "agentReview": {
                    "status": "blocked",
                    "gates": {"h1DeterministicPass": False},
                    "findings": [{"id": "X1"}],
                },
            },
        )
        with mock.patch.object(gov_mod, "utc_now_iso", side_effect=clock):
            self._observe()
            f1 = self._get_review_findings("open")[0]
            self.assertEqual(f1["feature_id"], "feat.real_id")
            t1 = f1["last_seen_at"]

            # Corrupt JSON so featureId cannot be extracted
            rev_path.write_text("not valid json {{{", encoding="utf-8")
            with self.assertLogs(obs_mod.logger, level="WARNING") as cm:
                self._observe()
            self.assertTrue(any("unrelated_filename.review.json" in line for line in cm.output))

            f2 = self._get_review_findings("open")[0]
            self.assertEqual(f2["id"], f1["id"])
            self.assertEqual(f2["occurrence_count"], 1)
            self.assertEqual(f2["last_seen_at"], t1)

    def test_directory_listing_errors_vs_missing_dir_and_recovery(self) -> None:
        clock = _MonotonicIsoClock()
        self._write_review(
            "feat.dir.review.json",
            {
                "featureId": "feat.dir",
                "agentReview": {
                    "status": "needs_fix",
                    "gates": {"h1DeterministicPass": False},
                    "findings": [{"id": "D1"}],
                },
            },
        )
        arch_doc = self.proj_dir / "project-os" / "architecture.md"
        arch_content = arch_doc.read_text(encoding="utf-8")
        arch_doc.unlink()

        with mock.patch.object(gov_mod, "utc_now_iso", side_effect=clock):
            self._observe()
            f1 = self._get_review_findings("open")[0]
            t1 = f1["last_seen_at"]
            sig1 = f1["evidence"]["content_signature"]
            doc_open = [
                f for f in self.gov.list_findings(project_id="proj_alpha", status="open", limit=100)
                if f["category"] == "doc_stale"
            ]
            self.assertEqual(len(doc_open), 1)

            # A) Real chmod 0o000 on reviews_dir (glob() used to swallow PermissionError!)
            if os.geteuid() != 0:
                arch_doc.write_text(arch_content, encoding="utf-8")
                os.chmod(self.reviews_dir, 0o000)
                try:
                    with self.assertLogs(obs_mod.logger, level="WARNING") as cm_perm:
                        res_perm = self._observe()
                finally:
                    os.chmod(self.reviews_dir, 0o755)
                self.assertTrue(any("PermissionError" in line for line in cm_perm.output))
                self.assertIn(doc_open[0]["id"], res_perm["resolved_finding_ids"])
                f_after_perm = self._get_review_findings("open")[0]
                self.assertEqual(f_after_perm["id"], f1["id"])
                self.assertEqual(f_after_perm["occurrence_count"], 1)
                self.assertEqual(f_after_perm["evidence"]["content_signature"], sig1)
                self.assertEqual(f_after_perm["last_seen_at"], t1)

            # B) Explicit OSError(EIO) on reviews_dir.iterdir()
            orig_iterdir = Path.iterdir

            def _failing_iterdir(path_self: Path):
                if path_self == self.reviews_dir:
                    raise OSError(errno.EIO, "Simulated I/O error", str(path_self))
                return orig_iterdir(path_self)

            with mock.patch.object(Path, "iterdir", autospec=True, side_effect=_failing_iterdir):
                with self.assertLogs(obs_mod.logger, level="WARNING") as cm_io:
                    self._observe()
            self.assertTrue(any("OSError" in line for line in cm_io.output))
            f_after_io = self._get_review_findings("open")[0]
            self.assertEqual(f_after_io["id"], f1["id"])
            self.assertEqual(f_after_io["occurrence_count"], 1)
            self.assertEqual(f_after_io["last_seen_at"], t1)

            # C) Next healthy scan recovers normally without inflating occurrence_count
            self._observe()
            f_recovered = self._get_review_findings("open")[0]
            self.assertEqual(f_recovered["id"], f1["id"])
            self.assertEqual(f_recovered["occurrence_count"], 1)
            self.assertGreater(f_recovered["last_seen_at"], t1)
            t_rec = f_recovered["last_seen_at"]

            # D) Broken symlink for reviews_dir -> treated as incomplete (protected from auto-resolve)
            shutil.rmtree(self.reviews_dir)
            os.symlink(self.vol / "nonexistent_target", self.reviews_dir)
            try:
                with self.assertLogs(obs_mod.logger, level="WARNING") as cm_sym:
                    self._observe()
                self.assertTrue(any("symlink" in line.lower() for line in cm_sym.output))
                f_sym = self._get_review_findings("open")[0]
                self.assertEqual(f_sym["id"], f1["id"])
                self.assertEqual(f_sym["occurrence_count"], 1)
                self.assertEqual(f_sym["last_seen_at"], t_rec)
            finally:
                self.reviews_dir.unlink()

            # E) Genuinely missing reviews_dir -> clean scan, auto-resolves open review finding
            res_missing = self._observe()
            self.assertIn(f1["id"], res_missing["resolved_finding_ids"])
            self.assertEqual(self._get_review_findings("open"), [])


if __name__ == "__main__":
    unittest.main()
