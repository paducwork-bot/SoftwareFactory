"""Mission dispatch must reject an invalid CLI workspace before allocating a round."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
for folder in ("dashboard", "scripts"):
    if str(ROOT / folder) not in sys.path:
        sys.path.insert(0, str(ROOT / folder))

from control_plane.contracts import utc_now_iso
from control_plane.db import ControlPlaneDB
from control_plane.mission_engine import MissionEngine
from control_plane.resource_governor import ResourceGovernor
from test_control_plane_cp1 import _make_test_guard


class MissionWorkspaceTest(unittest.TestCase):
    def test_invalid_workspace_pauses_before_dispatch_and_supports_resume(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(dir="/Volumes/WD_BLACK/System/Temp"))
        guard = _make_test_guard(Path(tmp) / "state")
        db = ControlPlaneDB(guard)
        db.initialize()
        self.addCleanup(db.close_all_connections)
        engine = MissionEngine(db, guard, ResourceGovernor(db, guard), sf_root=ROOT)
        now = utc_now_iso()
        with db.transaction() as conn:
            conn.execute(
                """INSERT INTO missions (id, title, project_slug, status, current_phase,
                       iteration_count, created_at, updated_at)
                   VALUES ('trial', 'Trial', 'trial', 'running', 'build_loop', 7, ?, ?)""",
                (now, now),
            )
        with patch.object(engine, "_step_org_bootstrap", return_value={"ok": True}) as build:
            for phase, path in (
                ("build_loop", tmp),
                ("verify_compare", str(ROOT / "missing-mission-workspace")),
                ("build_loop", ""),
            ):
                with self.subTest(phase=phase, path=path):
                    engine._update_mission("trial", workspace_path=path, current_phase=phase)
                    result = engine.execute_cycle("trial", force_resource=True)
                    self.assertEqual(result.get("reason"), "invalid_workspace")
                    detail = engine.get_mission_detail("trial")
                    self.assertEqual(detail["mission"]["status"], "paused")
                    self.assertEqual(detail["mission"]["iteration_count"], 7)
                    self.assertEqual(detail["iterations"], [])
                    self.assertTrue(detail["mission"]["last_error"])
                    build.assert_not_called()
                    engine.resume_mission("trial", auto_step=False)
            engine._update_mission("trial", workspace_path=str(ROOT))
            self.assertTrue(engine.execute_cycle("trial", force_resource=True)["ok"])
            build.assert_called_once()
        with db.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM factory_execution_leases").fetchone()[0], 0)
