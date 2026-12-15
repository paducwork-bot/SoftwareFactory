"""Mission service tests. SF_TEST_MISSION_DOCKER=1 exercises real isolated Node and Postgres."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_mission_backend import Scout, ROOT
from control_plane import backend_docker as docker, backend_service as service, mission_backend as backend
from control_plane.docker_manager import DockerEngineManager

ORDERS = ROOT / "scripts/fixtures/mission-orders"
REPO = "org/orders"
KEY = "api:orders_inventory"
ORDER = {"sku": "SKU_1", "qty": 3}
CASES = [
    {"method": "POST", "path": "/orders", "body": ORDER, "expected": {"status": 201, "body": ORDER}},
    {"method": "GET", "path": "/orders", "expected": {"status": 200, "body": [ORDER]}},
    {"method": "POST", "path": "/orders", "body": {}, "expected": {"status": 422, "body": {"error": "invalid"}}},
]


class TestDockerService(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=backend.TEMP)
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        self.mission = {"workspace_path": tmp.name, "config": {}, "resolved_url": "https://shop.example.org",
                        "summary": {"discovery": {"discovered_routes": ["/api/orders?user=secret", "/login"]}},
                        "preflight": {"archetype": "ecommerce_marketplace"}}
        self.scout = Scout()
        self.scout.names = [REPO]
        self.scout.contents = {"LICENSE": "MIT License", "README.md": "Synthetic order API",
                               "tests/api.test.js": "", **{f.name: f.read_text() for f in ORDERS.iterdir() if f.is_file()}}
        self.spec = {"kind": "docker", "repo": REPO, "target_path": "/api/orders", "obligation": KEY, "cases": CASES}
        self.events = []

    def plan(self, runner):
        def propose(catalog, required):
            api = catalog[REPO]["docker_service"]
            self.assertEqual(api["routes"], ["GET /orders", "POST /orders"])
            self.assertEqual(api["tables"], ["orders"])
            self.assertTrue(api["postgres"])
            return [self.spec]
        return backend.plan(self.mission, [{"category": "api_contract", "title": "Orders", "obligation_key": KEY}],
                            self.scout, propose, lambda: False, lambda event, msg: self.events.append(event),
                            service_runner=runner)

    def test_api_validation_and_sensitive_query_removal(self):
        self.assertEqual(service.reference_paths(self.mission), ["/api/orders"])
        self.spec["target_path"] = "/api/invoices"
        runner = Mock()
        self.assertEqual(self.plan(runner)["candidates"][0]["reason"], "unmatched_reference_api")
        runner.assert_not_called()
        for path in ("https://shop.example.org", "//host", "/../foo"):
            spec = {**self.spec, "cases": [{**CASES[0], "path": path}, CASES[1]]}
            with self.assertRaises(ValueError):
                service.validate_contract(spec, {KEY})
        with self.assertRaises(ValueError):
            service.validate_contract({**self.spec, "cases": [CASES[1], CASES[1]]}, {KEY})

    def test_comparison_accepts_extra_keys_but_requires_status_type_and_all_records(self):
        self.assertTrue(service.matches({"id": 1, **ORDER}, ORDER))
        self.assertFalse(service.matches({"qty": True}, {"qty": 1}))
        self.assertFalse(service.matches({"status": 200}, {"status": 201}))
        self.assertFalse(service.matches([ORDER], [ORDER, ORDER]))
        self.assertFalse(service.matches({"sku": "missing"}, ORDER))

    def test_disable_and_policy_failure_do_not_select(self):
        runner = Mock(side_effect=ValueError("docker_permission_denied"))
        self.assertEqual(self.plan(runner)["candidates"][0]["service_reason"], "docker_permission_denied")
        self.mission["config"] = {"repository_discovery": {"docker_trials": False}}
        self.assertEqual(self.plan(runner)["decision"], "custom")
        runner.assert_called_once()

    def test_lockfile_rejects_external_registry_and_missing_integrity(self):
        for field, value in [("resolved", "https://other.invalid/file.tgz"), ("integrity", "not a digest")]:
            lock = json.loads(self.scout.contents["package-lock.json"])
            lock["packages"]["node_modules/pg"][field] = value
            self.scout.contents["package-lock.json"] = json.dumps(lock)
            runner = Mock()
            self.assertEqual(self.plan(runner)["candidates"][0]["reason"], "untrusted_npm_lock")
            runner.assert_not_called()
        self.scout.contents.pop("package-lock.json")
        self.assertEqual(self.plan(runner)["candidates"][0]["reason"], "service_needs_npm_lock")

    def test_manager_releases_lease_when_docker_rejects(self):
        manager = Mock()
        manager.ensure_running_for_project.return_value = {"ok": False, "code": "docker_permission_denied"}
        with patch.object(docker.Trial, "execute") as execute:
            with self.assertRaisesRegex(ValueError, "docker_permission_denied"):
                docker.run_service({}, [], lambda: False, manager, "demo", {"access": "disabled"})
            execute.assert_not_called()
            manager.release_lease.assert_called_once()

    def test_service_separate_from_modules_hashes_and_server_adapter(self):
        self.scout.contents["src/limits.js"] = "module.exports = 3"
        result = self.plan(lambda svc, cases: {"passed": True, "kind": "docker", "elapsed_ms": 1500,
                                               "columns": ["orders.sku"], "cases": 3, "routes": ["GET /orders 200"]})
        self.assertIn("backend_docker_trial", self.events)
        item = result["selected"][0]
        self.assertEqual(item["decision"], "service")
        self.assertNotIn("secret", json.dumps(result))
        self.assertEqual(item["benchmarks"][0]["target_path"], "/api/orders")
        self.assertFalse((self.ws / "services").exists())
        self.assertEqual(backend.provision(self.ws, result), [])
        dest = self.ws / "services" / item["folder"]
        self.assertTrue((dest / "src/limits.js").exists())
        self.assertTrue(backend.verify_integration(self.ws, result))
        (self.ws / "src").mkdir()
        client = self.ws / "src" / "orders.ts"
        code = "export const orders=()=>fetch(process.env." + item["service"]["env"] + " + '/orders')"
        client.write_text("'use client'; " + code)
        self.assertTrue(backend.verify_integration(self.ws, result))
        client.write_text(code)
        self.assertEqual(backend.verify_integration(self.ws, result), [])
        (dest / "src/limits.js").write_text("tampered")
        self.assertTrue(backend.verify_integration(self.ws, result))
        self.assertFalse(item["integrated"])

    @unittest.skipUnless(os.getenv("SF_TEST_MISSION_DOCKER") == "1", "requires local Docker on WD_BLACK")
    def test_real_docker_postgres_success_mismatch_and_cancel(self):
        manager = DockerEngineManager(sf_root=self.ws)
        policy = {"access": "verify_only", "auto_start": False}
        def run(svc, cases):
            return docker.run_service(svc, cases, lambda: False, manager, "orders", policy)

        result = self.plan(run)
        self.assertTrue(result["selected"], result["candidates"])
        trial = result["selected"][0]["benchmarks"][0]
        self.assertEqual(trial["columns"], ["orders.id", "orders.sku", "orders.qty"])
        self.assertEqual(trial["field_map"], {"qty": "orders.qty", "sku": "orders.sku"})
        self.assertEqual(trial["routes"], ["POST /orders 201", "GET /orders 200", "POST /orders 422"])
        self.spec["cases"] = [CASES[0], {**CASES[1], "expected": {"status": 200, "body": []}}]
        failed = self.plan(run)
        self.assertEqual(failed["decision"], "custom")
        self.assertEqual(failed["candidates"][0]["reason"], "service_contract_mismatch")
        original = docker.Trial.database
        cancelled = False
        def after_db(trial):
            nonlocal cancelled
            ret = original(trial)
            cancelled = True
            return ret
        with patch.object(docker.Trial, "database", after_db):
            with self.assertRaises(InterruptedError):
                docker.run_service({"entry": "server.js", "postgres": True,
                                    "files": {"server.js": b"", "package.json": b"{}"}}, [],
                                   lambda: cancelled, manager, "orders", policy)
        self.assertEqual(manager.active_leases(), [])
        self.assertEqual(subprocess.check_output(["docker", "--context", "desktop-linux", "ps", "-aq",
                                                 "--filter", "label=sf.mission.trial"]), b"")

    @unittest.skipUnless(os.getenv("SF_TEST_MISSION_DOCKER") == "1", "requires local Docker on WD_BLACK")
    def test_engine_approves_before_service_is_provisioned(self):
        from control_plane.db import ControlPlaneDB
        from control_plane.mission_engine import MissionEngine
        from control_plane.resource_governor import ResourceGovernor
        from test_control_plane_cp1 import _make_test_guard
        from test_mission_control import _seed_verified_gateways
        guard = _make_test_guard(self.ws / "state")
        db = ControlPlaneDB(guard)
        db.initialize()
        self.addCleanup(db.close_all_connections)
        _seed_verified_gateways(db, ["codex_local", "agy_local"])
        manager = DockerEngineManager(sf_root=self.ws)
        votes = []
        def gateway(**kwargs):
            prompt = kwargs["prompt"]
            if "biểu quyết" in prompt:
                votes.append(("POST /orders 201" in prompt, (Path(kwargs["cwd"]) / "services").exists()))
                reply = {"vote": "approve", "confidence_pct": 99, "rationale": "Reviewed"}
            elif '"contracts"' in prompt:
                reply = {"contracts": [{**self.spec, "obligation": "api:orders_inventory"}]}
            elif "custom_roles" in prompt:
                reply = {"backend_terms": ["shopping-cart"]}
            else:
                reply = {"architecture_summary": "Order service"}
            return {"ok": True, "reply": json.dumps(reply), "usage": {"total_tokens": 10}}
        engine = MissionEngine(db, guard, ResourceGovernor(db, guard), sf_root=self.ws, gateway_executor=gateway,
                               run_external_tools=False, scout=self.scout, docker_manager=manager,
                               http_probe=lambda url: {"ok": True, "final_url": url, "status_code": 200,
                                                       "html": "<html>add to cart checkout</html>"})
        mid = engine.create_mission(target_url="https://shop.example.org", auto_start=False)["mission"]["id"]
        for stage in ("discovery_rea", "org_bootstrap"):
            self.assertEqual(engine.execute_cycle(mid, force_resource=True)["phase"], stage)
        engine._run_external_tools = True
        spec = engine.execute_cycle(mid, force_resource=True)
        self.assertTrue(spec["consensus"]["passed"])
        self.assertTrue(votes and all(evidence and not provisioned for evidence, provisioned in votes))
        m = spec["detail"]["mission"]
        item = m["summary"]["backend_reuse"]["selected"][0]
        self.assertTrue((Path(m["workspace_path"]) / "services" / item["folder"] / "server.js").is_file())
        self.assertEqual(item["benchmarks"][0]["field_map"], {"qty": "orders.qty", "sku": "orders.sku"})
        self.assertEqual(manager.active_leases(), [])
