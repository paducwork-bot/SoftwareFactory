"""Local regressions. No real credentials or internet required."""
import http.client
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sf_project_ai as cli
import sf_resources as audit
from control_plane import backend_docker, mission_playbooks, project_ai as ai

CHAT = {"model": ai.MODEL, "messages": [{"role": "user", "content": "hello"}]}


def post(env, data=CHAT, **headers):
    client = http.client.HTTPConnection(env["SF_AI_BASE_URL"].split("/")[2], timeout=3)
    try:
        client.request("POST", "/v1/chat/completions", json.dumps(data),
                       {"Content-Type": "application/json", "Authorization": "Bearer " + env["SF_AI_API_KEY"], **headers})
        resp = client.getresponse()
        return resp.status, resp.read().decode()
    finally:
        client.close()


class SessionTests(unittest.TestCase):
    def setUp(self):
        provider = patch.object(ai, "provider", return_value=("model", "upstream-test-value"))
        provider.start()
        self.addCleanup(provider.stop)
        complete = patch.object(ai, "complete", return_value="response")
        self.complete = complete.start()
        self.addCleanup(complete.stop)

    def test_grant_and_revocation(self):
        with ai.session("one", calls=1) as (env, server), ai.session("two") as (other, _):
            self.assertNotIn("upstream-test-value", str(env))
            self.assertEqual(post(env, Authorization="Bearer " + other["SF_AI_API_KEY"])[0], 401)
            self.assertEqual(post(env, Origin="http://localhost")[0], 403)
            self.assertEqual(post(env, Host="untrusted.invalid")[0], 403)
            self.assertEqual(post(env)[0], 200)
            self.assertEqual(post(env)[0], 429)
            self.assertEqual(server.successes, 1)
            self.complete.assert_called_once()
        with self.assertRaises(OSError):
            post(env)

    def test_expiry_and_busy(self):
        with ai.session("one") as (env, server):
            server.busy = True
            self.assertEqual(post(env)[0], 429)
            server.busy = False
            server.expires = 0
            self.assertEqual(post(env)[0], 401)
            self.complete.assert_not_called()

    def test_invalid_inputs(self):
        with ai.session("one") as (env, _):
            for extra in [{"stream": True}, {"tools": []}, {"model": "other"}, {"max_tokens": True},
                          {"max_tokens": 2048}, {"messages": []}, {"messages": CHAT["messages"] * 33},
                          {"messages": [{"role": "user", "content": "x" * 33000}]}]:
                self.assertEqual(post(env, {**CHAT, **extra})[0], 400)
            self.complete.assert_not_called()

    def test_upstream_errors_are_private(self):
        self.complete.side_effect = ValueError("upstream-test-value")
        with ai.session("one", calls=1) as (env, server):
            status, text = post(env)
            self.assertEqual(status, 502)
            self.assertNotIn("upstream-test-value", text)
            self.assertEqual(server.successes, 0)
            self.assertEqual(post(env)[0], 429)

    def test_missing_provider(self):
        ai.provider.side_effect = ValueError("disabled")
        with self.assertRaisesRegex(ValueError, "chưa sẵn sàng"):
            with ai.session("one"):
                self.fail("session issued")


class ResourceTests(unittest.TestCase):
    def test_direct_license_inventory_never_executes_packages(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "package.json").write_text(json.dumps({"dependencies": {"a": "*", "b": "*", "c": "*"}}))
            for name, license_id in [("a", "MIT"), ("b", "AGPL-3.0-or-later")]:
                folder = root / "node_modules" / name
                folder.mkdir(parents=True)
                (folder / "package.json").write_text(json.dumps({"version": "1.0.0", "license": license_id}))
            deps = audit.direct_dependencies(root)
            self.assertEqual([r["review"] for r in deps], ["verify_notices", "manual_review", "manual_review"])
            self.assertEqual(deps[-1]["license"], "unknown")

    def test_project_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db = root / "test.db"
            (root / "projects/app").mkdir(parents=True)
            (root / "projects/link").symlink_to(root)
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE projects_ref (slug, canonical_path, status)")
            con.executemany("INSERT INTO projects_ref VALUES(?,?,?)",
                            [("ok", "projects/app", "active"), ("paused", "projects/app", "paused"),
                             ("bad", "projects/link", "active"), ("outside", ".", "active")])
            con.commit()
            con.close()
            self.assertEqual(cli.project_path("ok", db, root), root / "projects/app")
            for name in ("paused", "bad", "outside", "absent"):
                with self.assertRaises(ValueError):
                    cli.project_path(name, db, root)

    def test_ai_config_permissions_and_disabled_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db = root / "test.db"
            path = root / "dashboard/data/ai-cli-config.json"
            path.parent.mkdir(parents=True)
            item = dict(default_model="demo", protocol="openai", api_key="synthetic", base_url="http://127.0.0.1:20128/v1")
            path.write_text(json.dumps({"adapters": {"custom_api_9router": item}}))
            path.chmod(0o600)
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE adapter_capabilities (adapter_id, verification_status, production_enabled)")
            con.execute("INSERT INTO adapter_capabilities VALUES ('custom_api_9router','verified',0)")
            con.commit()
            with self.assertRaisesRegex(ValueError, "disabled"):
                ai.provider(root, db)
            con.execute("UPDATE adapter_capabilities SET production_enabled=1")
            con.commit()
            con.close()
            self.assertEqual(ai.provider(root, db)[0], "demo")
            path.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "unsafe"):
                ai.provider(root, db)

    def test_child_env(self):
        with patch.dict(os.environ, {k: "test" for k in ("SF_AI_API_KEY", "OPENAI_API_KEY", "GH_TOKEN",
                            "SF_DASHBOARD_PASSWORD", "SSH_AUTH_SOCK", "DOCKER_HOST", "PATH")}, clear=True):
            self.assertEqual(ai.backend_env(), {"PATH": "test"})

    def test_gate_requires_measurement_even_with_critic_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            for count in (None, "1", True, 0, -1, 1):
                result = mission_playbooks.evaluate_website_acceptance_gates(
                    mission={"config": {"project_ai": True}}, workspace_path=Path(tmp),
                    critic_eval={"e2e_passed": 1, "e2e_total": 1, "ai_calls": 8, "overall_parity_pct": 100},
                    ws_evidence={"checks": {"ai_calls": count}}, consensus_passed=True,
                    run_external_tools=False)["acceptance"]
                if type(count) is int and count == 1:
                    self.assertEqual(result["gates"]["G5_interaction"]["status"], "passed")
                else:
                    self.assertIn("G5_interaction", result["failed_gates"])
                    self.assertFalse(result["completed_100"])

    def test_no_license_overrides_block(self):
        item = dict(id="test", name="Supabase", type="tool", verdict="effective",
                    auto_metrics={"data": {"license": "MIT"}})
        self.assertEqual(audit.classify(item, {"supabase"}, set())["redistribution"], "blocked")
        self.assertEqual(audit.classify(item, set(), set())["redistribution"], "verify_revision_and_notices")

    def test_docker_probe_respects_denial(self):
        manager = Mock()
        manager.ensure_running_for_project.return_value = dict(ok=False, code="docker_permission_denied")
        with self.assertRaisesRegex(ValueError, "docker_permission_denied"):
            backend_docker.probe_project(manager, "app", {"access": "disabled"}, lambda: False)
        self.assertEqual(manager.ensure_running_for_project.call_args.kwargs["scope"], "verify")
        manager.release_lease.assert_called_once()


if __name__ == "__main__":
    unittest.main()
