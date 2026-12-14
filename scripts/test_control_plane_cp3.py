#!/usr/bin/env python3
"""Checkpoint 3 Unit Tests — Capability Verification Scoring, Selection & History (AC-18)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

SF_ROOT = Path(__file__).resolve().parent.parent
if str(SF_ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "dashboard"))
if str(SF_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "scripts"))

from control_plane.capabilities import compute_capability_score, select_adapter  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402


class TestCapabilitiesAndSelection(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_cp3_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close_all_connections()
        self._tmp.cleanup()

    def test_ac18_scoring_priority_and_mandatory_gates(self) -> None:
        # Missing readonly_enforcement -> mandatory_passed MUST be False even if streaming/usage/resume pass
        rep_fail = {
            "checks": {
                "execution_stable": {"pass": True},
                "cancellation": {"pass": True},
                "readonly_enforcement": {"pass": False},
                "streaming_structured": {"pass": True},
                "usage_metrics": {"pass": True},
                "native_resume": {"pass": True},
            }
        }
        mand, _ = compute_capability_score(rep_fail)
        self.assertFalse(mand)

        # Full pass with resume outranks pass without resume
        rep_a = {
            "checks": {
                "execution_stable": {"pass": True},
                "cancellation": {"pass": True},
                "readonly_enforcement": {"pass": True},
                "streaming_structured": {"pass": True},
                "usage_metrics": {"pass": True},
                "native_resume": False and {},
            }
        }
        rep_a["checks"]["native_resume"] = {"pass": False}
        rep_b = {
            "checks": {
                "execution_stable": {"pass": True},
                "cancellation": {"pass": True},
                "readonly_enforcement": {"pass": True},
                "streaming_structured": {"pass": True},
                "usage_metrics": {"pass": True},
                "native_resume": {"pass": True},
            }
        }
        mand_a, sc_a = compute_capability_score(rep_a)
        mand_b, sc_b = compute_capability_score(rep_b)
        self.assertTrue(mand_a and mand_b)
        self.assertGreater(sc_b, sc_a)

    def test_ac18_selection_rejects_unverified_and_preserves_version_history(self) -> None:
        self.db.upsert_adapter_capability(
            "codex_local",
            cli_version="0.1.0",
            binary_path="/opt/homebrew/bin/codex",
            supports_readonly=True,
            supports_structured_out=True,
            verification_status="unverified",
            production_enabled=True,  # DB MUST coerce to 0 when unverified!
        )
        with self.assertRaises(ValueError):
            select_adapter(self.db, user_override="codex_local")

        # Verify v0.1.0, then upgrade to v0.2.0 -> history MUST keep both!
        self.db.upsert_adapter_capability(
            "codex_local",
            cli_version="0.1.0",
            binary_path="/opt/homebrew/bin/codex",
            supports_streaming=True,
            supports_cancellation=True,
            supports_readonly=True,
            supports_structured_out=True,
            supports_usage_metrics=True,
            verification_status="verified",
            production_enabled=True,
            record_history=True,
        )
        self.db.upsert_adapter_capability(
            "codex_local",
            cli_version="0.2.0",
            binary_path="/opt/homebrew/bin/codex",
            supports_streaming=True,
            supports_cancellation=True,
            supports_readonly=True,
            supports_structured_out=True,
            supports_usage_metrics=True,
            verification_status="verified",
            production_enabled=True,
            record_history=True,
        )
        hist = self.db.list_adapter_capability_history("codex_local")
        self.assertEqual(len(hist), 2)
        self.assertEqual({h["cli_version"] for h in hist}, {"0.1.0", "0.2.0"})

        self.db.upsert_adapter_capability(
            "agy_local",
            cli_version="1.0.0",
            binary_path="/Users/sever/.gemini/antigravity/bin/agy",
            supports_streaming=True,
            supports_cancellation=True,
            supports_native_resume=True,
            supports_readonly=True,
            supports_structured_out=True,
            supports_usage_metrics=True,
            verification_status="verified",
            production_enabled=True,
            record_history=True,
        )

        # System selection prefers higher verified capability score (agy_local with resume)
        sys_pick = select_adapter(self.db)
        self.assertEqual(sys_pick["adapter_id"], "agy_local")

        # Project default honored
        proj_pick = select_adapter(self.db, project_default="codex_local")
        self.assertEqual(proj_pick["adapter_id"], "codex_local")

        # User override honored
        ovr_pick = select_adapter(self.db, project_default="codex_local", user_override="agy_local")
        self.assertEqual(ovr_pick["adapter_id"], "agy_local")


if __name__ == "__main__":
    unittest.main()
