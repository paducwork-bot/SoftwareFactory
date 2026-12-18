"""Late workers must preserve completed iterations and other Chrome sessions' tabs."""
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / p) for p in ("scripts", "shared/libs/chrome-manager")]
import chrome_session
import test_factory_b_fixes as fixtures


class MissionBackoffTests(unittest.TestCase):
    def setUp(self):
        f = self.f = fixtures.TestB1MissionConsensusBackoff()
        f.setUp()
        self.addCleanup(f.tearDown)
        self.m = f._seed_mission_with_agent("m", status="running", phase="build_loop")

    def defer(self):
        return self.f.engine._defer_for_resource_busy(
            mission_id="m", mission=self.m, agent_role="builder", err_msg="slot busy",
            iteration_id="i", iteration_number=1, phase_to_keep="build_loop",
            rollback_iteration=True, prev_iteration_count=0)

    def test_stale_result_cannot_delete_verified_work(self):
        self.f._insert_iteration("i", "m", 1, status="approved", completed_at=fixtures.utc_now_iso())
        self.f.engine._update_mission("m", status="completed", current_phase="release_ready")
        self.assertFalse(self.defer()["iteration_rolled_back"])
        self.assertEqual(self.f._get_iter("i")["status"], "approved")
        mission = self.f.engine.get_mission_detail("m")["mission"]
        self.assertEqual((mission["status"], mission["iteration_count"]), ("completed", 1))

    def test_stale_result_cannot_delete_another_checkpoint(self):
        self.f._insert_iteration("i", "m", 1, status="verifying")
        self.assertFalse(self.defer()["iteration_rolled_back"])
        self.assertEqual(self.f._get_iter("i")["status"], "verifying")
        self.assertIsNone(self.f.engine.get_mission_detail("m")["mission"]["next_eligible_at"])

    def test_rollback_is_atomic_with_backoff(self):
        self.f._insert_iteration("i", "m", 1, status="running")
        with patch.object(self.f.engine, "_update_mission_on_conn", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.defer()
        self.assertEqual(self.f._get_iter("i")["status"], "running")
        self.assertTrue(self.defer()["iteration_rolled_back"])
        mission = self.f.engine.get_mission_detail("m")["mission"]
        self.assertEqual(mission["iteration_count"], 0)
        self.assertTrue(mission["next_eligible_at"])


class ChromeOwnershipTests(unittest.TestCase):
    def test_close_only_live_session_owned_temporary_tabs(self):
        session = object.__new__(chrome_session.ManagedChromeSession)
        session._open_tabs = ["mine"]
        session.ws_url = "ws://fixture"
        session.primary_target_id = "borrowed"
        session._lease_registered = True
        with patch.object(chrome_session.cp, "cdp_call", return_value={"success": True}) as rpc:
            self.assertFalse(session.close_tab("another-worker"))
            self.assertFalse(session.close_tab("borrowed"))
            self.assertTrue(session.close_tab("mine"))
            self.assertFalse(session.close_tab("mine"))
            session._open_tabs = ["old"]
            session._lease_registered = False
            self.assertFalse(session.close_tab("old"))
            rpc.assert_called_once_with("ws://fixture", "Target.closeTarget", {"targetId": "mine"})

    def test_cleanup_error_does_not_replace_original_error(self):
        session = object.__new__(chrome_session.ManagedChromeSession)
        session.open_tab = Mock(return_value="mine")
        session.close_tab = Mock(side_effect=RuntimeError("close failed"))
        with self.assertRaisesRegex(ValueError, "original") as caught:
            with session.temp_tab():
                raise ValueError("original")
        self.assertIn("close failed", str(caught.exception.__notes__))
        with self.assertRaisesRegex(RuntimeError, "close failed"):
            with session.temp_tab():
                pass
