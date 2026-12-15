"""Shared cooldown regressions with isolated SQLite databases and fake providers."""

import multiprocessing
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import test_codex_api_fallback_astra63 as fixtures
from control_plane import gateway_cooldowns as cd

GW = "codex_local"
KEY = ("gateway", GW, "")
QUOTA = "quota_exhausted"


def _expiry(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


def _writer(root, barrier, expiry, trips):
    db = fixtures.ControlPlaneDB(fixtures._make_test_guard(root))
    try:
        barrier.wait(timeout=20)
        with db.transaction() as conn:
            cd.write_cooldown(conn, KEY, reason=QUOTA, failure_kind=QUOTA, expires_at=expiry, trips=trips)
    finally:
        db.close_all_connections()


class TestSharedCooldowns(unittest.TestCase):
    def setUp(self):
        f = self.fixture = fixtures.TestCodexApiFallbackAndAstra63()
        f.setUp()
        self.addCleanup(f.tearDown)
        self.db = f.db
        self.cp = SimpleNamespace(db=f.db, governor=f.gov)
        self.director = fixtures.FactoryMetaDirector(f.db, f.guard, f.gov, f.wt, sf_root=fixtures.SF_ROOT)
        self.m = self.mission()

    def mission(self):
        f = self.fixture
        return fixtures.MissionEngine(f.db, f.guard, f.gov, sf_root=fixtures.SF_ROOT, run_external_tools=False)

    def write(self, expiry, trips=1, kind=QUOTA):
        with self.db.transaction() as conn:
            return cd.write_cooldown(conn, KEY, reason=kind, failure_kind=kind, expires_at=expiry, trips=trips)

    def test_shared_backoff_restart_and_both_cache_directions(self):
        for _ in range(3):
            self.m._record_gateway_outcome(GW, "a", ok=False, failure_kind=QUOTA)
        initial = cd.observe_gateway(self.db, GW)
        self.assertAlmostEqual(initial.remaining, 7200, delta=5)
        d = self.director
        d._record_critic_gateway_cooldown(GW, "quota", cooldown_seconds=1800)
        fixtures.sf_server._cp_set_gateway_cooldown(self.cp, GW, ttl_seconds=60)
        row = cd.observe_gateway(self.db, GW)
        self.assertEqual((row.expires_at, row.trip_count), (initial.expires_at, 3))
        restarted = self.mission()
        self.assertEqual(restarted._gw_trip_count[GW], 3)
        self.assertAlmostEqual(restarted._gw_cooldown_until[GW] - time.monotonic(), 7200, delta=5)
        self.assertTrue(d._is_critic_gateway_cooled_down(GW))
        restarted._record_gateway_outcome(GW, "a", ok=True)
        self.assertIsNone(d._is_critic_gateway_cooled_down(GW))
        self.assertTrue(self.m.gateway_quota_status()["healthy"])
        d._record_critic_gateway_cooldown(GW, "new")
        self.m._adapter_models_override = {GW: ["a"]}
        with patch.object(self.m, "_list_verified_gateways", return_value=[{"adapter_id": GW}]):
            self.assertEqual(self.m._build_gateway_fallback_chain(GW)[0], [])
            fixtures.sf_server._cp_set_gateway_cooldown(self.cp, GW, clear=True)
            self.assertTrue(self.m._build_gateway_fallback_chain(GW)[0])

    def test_both_write_orders_and_different_failure_kinds(self):
        far, near = _expiry(7200), _expiry(90)
        for first, second in [((far, 1), (near, 3)), ((near, 3), (far, 1))]:
            self.write(*first)
            row = self.write(*second)
            self.assertEqual((row.expires_at, row.trip_count), (far, 3))
            self.assertTrue(cd.clear_gateway(self.db, GW, row))
        for other in ("auth_error", "binary_unavailable", "timeout", "permission_denied"):
            self.write(far, 3)
            row = self.write(near, 1, other)
            self.assertEqual((row.expires_at, row.trip_count, row.failure_kind), (near, 1, other))
            self.write(far, 4, other)
            self.assertEqual(self.write(near).trip_count, 1)
            self.assertEqual(cd.observe_gateway(self.db, GW).expires_at, near)
        self.write(_expiry(-60), 9, "timeout")
        self.write(_expiry(-10), 8)
        self.assertEqual(self.write(near).trip_count, 1)

    def test_two_process_writers_keep_maxima_from_different_rows(self):
        ctx = multiprocessing.get_context("spawn")
        barrier = ctx.Barrier(2)
        far = _expiry(7200)
        workers = [ctx.Process(target=_writer, args=(self.fixture.vol, barrier, expiry, n))
                   for expiry, n in ((far, 1), (_expiry(60), 4))]
        try:
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(30)
                self.assertEqual(worker.exitcode, 0)
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.terminate()
                    worker.join()
        row = cd.observe_gateway(self.db, GW)
        self.assertEqual((row.expires_at, row.trip_count), (far, 4))

    def test_late_success_same_timestamp_and_expiry_other_model_survives(self):
        for model in ("a", "b"):
            self.m._record_gateway_outcome(GW, model, ok=False, failure_kind="timeout")
        expiry = _expiry(3600)
        with patch.object(cd, "utc_now_iso", return_value=_expiry(0)):
            first = self.write(expiry)
            observed = self.m._observe_attempt(GW, "a")
            second = self.write(expiry)
        self.assertNotEqual(first.revision, second.revision)
        self.assertEqual(first[:-1], second[:-1])
        self.m._record_gateway_outcome(GW, "a", ok=True, observed=observed)
        rows = cd.read_cooldowns(self.db)
        self.assertEqual(rows[KEY], second)
        self.assertNotIn(("model", GW, "a"), rows)
        self.assertEqual(rows["model", GW, "b"].failure_kind, "timeout")

    def test_mission_success_after_concurrent_first_failure(self):
        def execute(**kwargs):
            self.write(_expiry(900))
            return dict(ok=True, reply="done")

        with patch.object(self.m, "_gateway_executor", execute), patch.object(self.m, "_set_agent_status"):
            result = self.m._invoke_agent_role(
                mission=dict(id="m", title="m", resolved_url="", workspace_path=str(self.fixture.vol)),
                agent=dict(id="a", role_key="builder", model_gateway=GW, model_name="a"),
                prompt="check", stage="check",
            )
        self.assertTrue(result["ok"])
        self.assertTrue(self.m.gateway_quota_status()["cooled_gateways"])

    def test_local_only_newer_failure_survives_late_success(self):
        for kind in ("permission_denied", "wall_cap"):
            observed = self.m._observe_attempt(GW, kind)
            self.m._record_gateway_outcome(GW, kind, ok=False, failure_kind=kind)
            self.m._record_gateway_outcome(GW, kind, ok=True, observed=observed)
        self.assertEqual({v["reason"] for v in self.m.gateway_quota_status()["cooled_models"]},
                         {"permission_denied", "wall_cap"})

    def test_external_clear_keeps_local_permission_wait(self):
        self.m._record_gateway_outcome(GW, "a", ok=False, failure_kind="timeout")
        self.m._record_gateway_outcome(GW, "a", ok=False, failure_kind="permission_denied")
        self.mission()._record_gateway_outcome(GW, "a", ok=True)
        models = self.m.gateway_quota_status()["cooled_models"]
        self.assertEqual([row["reason"] for row in models], ["permission_denied"])

    def test_local_codex_route_uses_verified_api_without_shared_cooldown(self):
        import os
        from pathlib import Path
        import tempfile
        with tempfile.TemporaryDirectory(dir="/Volumes/WD_BLACK/System/Temp") as td, \
                patch.dict(os.environ, {"CODEX_HOME": td, "SF_DISABLE_CLI_SANDBOX": "0"}), \
                patch.object(self.director, "_get_codex_quota_snapshot", return_value={}), \
                patch.object(self.director, "_resolve_fallback_critic_targets", return_value=[("custom_api_9router", "cx/gpt-6.3-astra")]), \
                patch.object(self.director, "_invoke_pre_execution_astra_critic", return_value=dict(ok=True, parsed={"decision": "proceed"})) as invoke:
            config = Path(td) / "config.toml"
            config.write_text('model_provider="9router"\n[model_providers.9router]\nbase_url="http://localhost:20128/v1"\n')
            result = self.director._invoke_critic_with_quota_failover(
                invoker=invoke, critic_agent=dict(model_gateway=GW), invoke_kwargs={},
            )
            self.assertEqual(result["attempted_gateways"], ["custom_api_9router"])
            self.assertIsNone(cd.observe_gateway(self.db, GW))
            config.write_text('model_provider="openai"\n[model_providers.9router]\nbase_url="http://localhost:20128/v1"\n')
            self.assertIsNone(self.director._is_critic_gateway_cooled_down(GW, use_live_quota_probe=True))

    def test_director_rechecks_first_fallback_before_invoking_it(self):
        self.write(_expiry(900))
        self.director._record_critic_gateway_cooldown("busy", "quota")
        with patch.object(self.director, "_resolve_fallback_critic_targets", return_value=[("busy", "a"), ("free", "b")]):
            result = self.director._invoke_critic_with_quota_failover(
                invoker=lambda **kwargs: dict(ok=True, parsed={"approved": True}),
                critic_agent=dict(model_gateway=GW), invoke_kwargs={},
            )
        self.assertEqual(result["attempted_gateways"], ["free"])

    def test_playground_probe_success_cannot_remove_another_requests_failure(self):
        initial = self.write(_expiry(3600))

        def execute(*args, **kwargs):
            self.assertFalse(kwargs["skip_codex_cli"])
            self.write(initial.expires_at)
            return dict(ok=True, adapter_id=GW, reply="ok")

        with patch.object(fixtures.cli_adapters, "execute_prompt_with_codex_api_fallback", execute):
            fixtures.sf_server._execute_tracked_cli_prompt(dict(adapter_id=GW, _probe_mode=True), cp=self.cp)
        self.assertNotEqual(cd.observe_gateway(self.db, GW).revision, initial.revision)

    def test_director_success_does_not_delete_concurrent_failure(self):
        def invoke(**kwargs):
            self.write(_expiry(900))
            return dict(ok=True, parsed={"approved": True})

        with patch.object(self.director, "_resolve_fallback_critic_targets", return_value=[]):
            result = self.director._invoke_critic_with_quota_failover(
                invoker=invoke, critic_agent=dict(model_gateway=GW), invoke_kwargs={},
            )
        self.assertTrue(result["ok"])
        self.assertTrue(self.director._is_critic_gateway_cooled_down(GW))

    def test_live_quota_reset_grace_and_private_cache_fields(self):
        reset = time.time() + 120
        snapshot = dict(exhausted=True, primary_resets_at=reset, primary_resets_at_iso=_expiry(120))
        with patch.object(self.director, "_get_codex_quota_snapshot", return_value=snapshot):
            self.director._record_critic_gateway_cooldown(GW, "quota", use_live_quota_probe=True)
        entry = self.director._is_critic_gateway_cooled_down(GW)
        self.assertFalse(any(k.startswith("_") for k in entry))
        row = cd.observe_gateway(self.db, GW)
        self.assertEqual(entry["cooldown_until_iso"], row.expires_at)
        self.assertAlmostEqual(datetime.fromisoformat(row.expires_at.replace("Z", "+00:00")).timestamp(), reset + 15, places=4)

    def test_storage_outage_preserves_local_and_shared_protection(self):
        with patch.object(self.db, "transaction", side_effect=OSError("offline")):
            self.m._record_gateway_outcome(GW, "a", ok=False, failure_kind=QUOTA)
            self.director._record_critic_gateway_cooldown(GW, "offline")
        self.assertTrue(self.m.gateway_quota_status()["cooled_gateways"])
        self.assertTrue(self.director._is_critic_gateway_cooled_down(GW))
        row = self.write(_expiry(7200), 3)
        self.assertEqual(self.director._is_critic_gateway_cooled_down(GW)["cooldown_until_iso"], row.expires_at)
        self.m.gateway_quota_status()
        with patch.object(self.db, "connection", side_effect=OSError("offline")):
            observed = self.m._observe_attempt(GW, "a")
            self.assertTrue(self.m.gateway_quota_status()["cooled_gateways"])
            self.assertTrue(self.director._is_critic_gateway_cooled_down(GW))
        self.m._record_gateway_outcome(GW, "a", ok=True, observed=observed)
        self.assertEqual(cd.observe_gateway(self.db, GW), row)

    def test_migrate_existing_data_once_and_recognize_legacy_quota(self):
        db = fixtures.ControlPlaneDB(self.fixture.guard, db_path=self.fixture.guard.config.state_dir / "legacy.db")
        self.addCleanup(db.close_all_connections)
        db.initialize(max_version=24)
        far = _expiry(7200)
        with db.transaction() as conn:
            for aid, reason in ((GW, "Out of credits"), ("other", "auth_error")):
                conn.execute("""INSERT INTO gateway_cooldowns (scope, adapter_id, reason, trip_count, expires_at, updated_at)
                                VALUES ('gateway', ?, ?, 3, ?, ?)""", (aid, reason, far, _expiry(0)))
        self.assertEqual(db.migrate(max_version=25), [25])
        self.assertEqual(db.migrate(max_version=25), [])
        self.assertEqual(len({r.revision for r in cd.read_cooldowns(db).values() if r.revision}), 2)
        for aid, expected in ((GW, 3), ("other", 1)):
            row = cd.save_gateway(db, aid, reason=QUOTA, failure_kind=QUOTA, expires_at=_expiry(90))
            self.assertEqual(row.trip_count, expected)
            self.assertEqual(row.expires_at == far, aid == GW)


if __name__ == "__main__":
    unittest.main()
