#!/usr/bin/env python3
"""Comprehensive regression tests for unified Codex CLI -> API CLI (9Router) fallback & Astra 6.3 lock.

Verifies every execution surface:
  1. Shared `cli_adapters` Codex -> API fallback engine & Astra 6.3 model resolver
  2. `server.py` Agent Chat Q&A, Planning Group Chat, AI CLI Playground & shared SQLite cooldowns
  3. `mission_playbooks` Astra 6.3 enforcement & 9Router-only Major Critic promotion
  4. `mission_engine` direct `codex_local/gpt-6.3-astra` -> `custom_api_9router/cx/gpt-6.3-astra`
     failover (no 6.2/6.1 downgrades) & `normalize_legacy_codex_agents()`
  5. `autonomous_director` shared SQLite `gateway_cooldowns`, contradiction-retry failover & binary-missing failover
  6. `factory_self_optimizer` Self-Audit failover across auth/permission/unsupported/binary errors & DB cooldown fast-skip
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import cli_adapters  # noqa: E402
import server as sf_server  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from control_plane.autonomous_director import FactoryMetaDirector  # noqa: E402
from control_plane.contracts import utc_now_iso  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.factory_self_optimizer import run_factory_multi_agent_self_audit  # noqa: E402
from control_plane.gateway_cooldowns import read_gateway_cooldown  # noqa: E402
from control_plane.governance_store import GovernanceStore  # noqa: E402
from control_plane.mission_engine import MissionEngine  # noqa: E402
from control_plane.mission_playbooks import (  # noqa: E402
    choose_diverse_model_for_role,
    design_kaizen_org_chart,
    resolve_asymmetric_gateway_roles,
)
from control_plane.resource_governor import ResourceGovernor  # noqa: E402
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402
from control_plane.worktree_manager import WorktreeManager  # noqa: E402


def _make_sandbox_tmp(prefix: str) -> tempfile.TemporaryDirectory:
    sandbox_root = SF_ROOT / "sandbox"
    sandbox_root.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(prefix=prefix, dir=str(sandbox_root))


def _seed_gateways(db: ControlPlaneDB, *aids: str) -> None:
    for aid in aids:
        is_api = aid.startswith("custom_api_") or aid.endswith("_api")
        db.upsert_adapter_capability(
            aid,
            cli_version="http-openai" if is_api else "1.0.0",
            binary_path="http://127.0.0.1:20128/v1" if is_api else f"/usr/local/bin/{aid}",
            supports_streaming=True,
            supports_cancellation=True,
            supports_native_resume=not is_api,
            supports_readonly=not is_api,
            supports_structured_out=True,
            supports_usage_metrics=True,
            verification_status="verified",
            production_enabled=True,
            verification_report={"ok": True},
        )


def _fake_9router_cfg(default_model: str = "cx/gpt-6.3-astra") -> dict:
    return {
        "adapters": {
            "codex_local": {
                "default_model": "gpt-6.3-astra",
                "models_cache": {
                    "cli_default_model": "gpt-6.3-astra",
                    "items": [
                        {"id": "gpt-6.3-astra", "source": "cli_live", "is_default": True},
                        {"id": "gpt-6.2-astra", "source": "cli_live", "is_default": False},
                        {"id": "gpt-6.2-sol", "source": "cli_live", "is_default": False},
                    ],
                },
            },
            "custom_api_9router": {
                "default_model": default_model,
                "protocol": "openai",
                "base_url": "http://127.0.0.1:20128/v1",
                "api_key": "sk-test",
                "last_test": {"status": "pass"},
                "models_cache": {
                    "cli_default_model": default_model,
                    "items": [
                        {"id": "cx/codex-auto-review", "source": "api_live", "is_default": False},
                        {"id": "cx/gpt-6.2-astra", "source": "api_live", "is_default": False},
                        {"id": "cx/gpt-6.3-astra", "source": "api_live", "is_default": True},
                        {"id": "cx/gpt-6.3-astra[1m]", "source": "api_live", "is_default": False},
                    ],
                },
            },
        },
        "custom_adapters": [
            {
                "id": "custom_api_9router",
                "kind": "api",
                "custom": True,
                "protocol": "openai",
                "base_url": "http://127.0.0.1:20128/v1",
                "label": "9Router (GPT 6.3 Astra)",
                "default_model": "cx/gpt-6.3-astra",
                "suggested_models": ["cx/gpt-6.3-astra"],
            }
        ],
    }


class TestCodexApiFallbackAndAstra63(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = _make_sandbox_tmp("sf_codex_astra63_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        self.gov = ResourceGovernor(
            self.db,
            self.guard,
            host_probe=lambda: {
                "ram_total_mb": 24576,
                "ram_available_mb": 16384,
                "ram_used_pct": 33.3,
                "ram_pressure_level": "normal",
                "cpu_load_1m": 1.0,
                "cpu_cores": 10,
                "disk_free_gb": 1200.0,
            },
        )
        self.wt = WorktreeManager(self.guard)

    def tearDown(self) -> None:
        self.db.close_all_connections()
        self._tmp.cleanup()

    def test_01_cli_adapters_unified_fallback_and_astra63_resolution(self) -> None:
        stale_cfg = _fake_9router_cfg(default_model="cx/gpt-6.1-sol")
        # Even if default_model was stale, models_cache has cx/gpt-6.3-astra -> always resolves Astra 6.3!
        self.assertEqual(cli_adapters.resolve_astra_model_for_adapter("codex_local", cfg=stale_cfg), "gpt-6.3-astra")
        self.assertEqual(cli_adapters.resolve_astra_model_for_adapter("custom_api_9router", cfg=stale_cfg), "cx/gpt-6.3-astra")
        self.assertTrue(cli_adapters.is_codex_proxy_api_adapter("custom_api_9router", cfg=stale_cfg))

        # AC-18 verified filter respected
        cands_verified = cli_adapters.find_codex_api_fallback_adapters(
            verified_adapter_ids=["agy_local", "codex_local", "custom_api_9router"],
            cfg=stale_cfg,
        )
        self.assertEqual(cands_verified, [("custom_api_9router", "cx/gpt-6.3-astra")])
        self.assertEqual(
            cli_adapters.find_codex_api_fallback_adapters(
                verified_adapter_ids=["agy_local", "codex_local"],
                cfg=stale_cfg,
            ),
            [],
        )

        # Fallback triggers on quota / auth / unsupported / permission / binary_unavailable
        for err_msg in (
            "Error: Operation not permitted (os error 1)",
            "Your workspace is out of credits.",
            "HTTP 401 unauthorized: expired token",
            "The 'cx/gpt-6.1-sol' model is not supported when using Codex",
            "CLI binary không tìm thấy trên máy (codex).",
        ):
            calls: list[tuple[str, str]] = []

            def _fake_exec(req: dict, **kw) -> dict:
                calls.append((req["adapter_id"], req.get("model", "")))
                if req["adapter_id"] == "codex_local":
                    return {"ok": False, "adapter_id": "codex_local", "model": req.get("model", ""), "error": err_msg}
                return {"ok": True, "adapter_id": req["adapter_id"], "model": req.get("model", ""), "reply": "OK from 9Router"}

            with mock.patch.object(cli_adapters, "_load_config", return_value=stale_cfg), \
                 mock.patch.object(cli_adapters, "execute_prompt", side_effect=_fake_exec):
                res = cli_adapters.execute_prompt_with_codex_api_fallback(
                    {"adapter_id": "codex_local", "prompt": "Review this", "model": ""},
                    verified_adapter_ids=["agy_local", "codex_local", "custom_api_9router"],
                    allow_api_fallback=True,
                )
            self.assertTrue(res["ok"], f"Expected fallback success for {err_msg!r}, got {res}")
            self.assertEqual(calls, [("codex_local", "gpt-6.3-astra"), ("custom_api_9router", "cx/gpt-6.3-astra")])
            self.assertEqual(res["adapter_id"], "custom_api_9router")
            self.assertEqual(res["model"], "cx/gpt-6.3-astra")
            self.assertEqual(res["failover_from"], "codex_local/gpt-6.3-astra")

        # A tool's failure after CLI output must not replay a partially executed turn.
        self.assertEqual(cli_adapters.classify_codex_fallback_error({
            "error": "Error: Operation not permitted (os error 1)", "raw_stdout": "started",
        }), (False, "other"))
        # Probe mode & allow_api_fallback=False NEVER fall back
        probe_calls: list[str] = []
        with mock.patch.object(cli_adapters, "_load_config", return_value=stale_cfg), \
             mock.patch.object(
                 cli_adapters,
                 "execute_prompt",
                 side_effect=lambda req, **kw: (probe_calls.append(req["adapter_id"]) or {"ok": False, "adapter_id": req["adapter_id"], "error": "Your workspace is out of credits."}),
             ):
            r_probe = cli_adapters.execute_prompt_with_codex_api_fallback(
                {"adapter_id": "codex_local", "prompt": "PING", "_probe_mode": True},
                verified_adapter_ids=["codex_local", "custom_api_9router"],
                allow_api_fallback=True,
            )
            r_write = cli_adapters.execute_prompt_with_codex_api_fallback(
                {"adapter_id": "codex_local", "prompt": "Edit file"},
                verified_adapter_ids=["codex_local", "custom_api_9router"],
                allow_api_fallback=False,
            )
        self.assertFalse(r_probe["ok"])
        self.assertFalse(r_write["ok"])
        self.assertEqual(probe_calls, ["codex_local", "codex_local"])

    def test_local_router_does_not_spawn_blocked_codex(self) -> None:
        (self.vol / "config.toml").write_text(
            'model_provider="9router"\n[model_providers.9router]\nbase_url="http://localhost:20128/v1"\n'
        )
        with (mock.patch.dict(os.environ, {"CODEX_HOME": str(self.vol), "SF_DISABLE_CLI_SANDBOX": "0"}),
              mock.patch.object(cli_adapters, "_load_config", return_value=_fake_9router_cfg()),
              mock.patch.object(cli_adapters, "_resolve_binary", return_value="/bin/echo"),
              mock.patch.object(cli_adapters, "_append_run"),
              mock.patch.object(cli_adapters, "execute_http_prompt", return_value={"ok": True, "reply": "ok"}) as http):
            for req in ({}, {"readonly": True, "execution_mode": "review"}):
                run = cli_adapters.execute_prompt_with_codex_api_fallback(
                    dict(adapter_id="codex_local", prompt="hello", **req),
                    verified_adapter_ids=["codex_local", "custom_api_9router"],
                )
                self.assertEqual(run["adapter_id"], "custom_api_9router")
                self.assertEqual(run["failover_kind"], "permission_denied")
            self.assertEqual(http.call_count, 2)

    def test_02_server_chat_planning_and_playground_codex_to_api_fallback(self) -> None:
        cp = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=self.guard, db=self.db, use_sandbox=False)
        cp.ensure_initialized()
        _seed_gateways(self.db, "agy_local", "codex_local", "custom_api_9router")
        cfg = _fake_9router_cfg()

        try:
            # 1) Chat Q&A (review mode & pure QA auto mode) falls back codex_local -> custom_api_9router/cx/gpt-6.3-astra
            calls: list[tuple[str, str]] = []

            def _fake_exec(req: dict, **kw) -> dict:
                calls.append((req["adapter_id"], req.get("model", "")))
                if req["adapter_id"] == "codex_local":
                    return {"ok": False, "adapter_id": "codex_local", "model": req.get("model", ""), "error": "Your workspace is out of credits."}
                return {
                    "ok": True,
                    "adapter_id": req["adapter_id"],
                    "model": req.get("model", ""),
                    "reply": "Phân tích xong qua 9Router Astra 6.3 [VERDICT: AGREE]",
                    "usage": {"total_tokens": 120},
                }

            chat_resp_fn = sf_server._make_chat_qa_responder(cp=cp)
            plan_resp_fn = sf_server._make_planning_agent_responder(cp=cp)

            with mock.patch.object(cli_adapters, "_load_config", return_value=cfg), \
                 mock.patch.object(cli_adapters, "execute_prompt", side_effect=_fake_exec):
                res_chat = chat_resp_fn({
                    "adapter_id": "codex_local",
                    "model": "",
                    "project": {"slug": "factory", "canonical_path": str(SF_ROOT)},
                    "content": "Giải thích kiến trúc fallback hiện tại",
                    "execution_mode": "review",
                    "compiled_context": {"prompt_context": "ctx"},
                })
                self.assertEqual(res_chat["model"], "cx/gpt-6.3-astra")
                self.assertEqual((res_chat.get("metadata") or {}).get("failover_from"), "codex_local/gpt-6.3-astra")
                self.assertEqual(calls, [("codex_local", "gpt-6.3-astra"), ("custom_api_9router", "cx/gpt-6.3-astra")])

                # Cooldown persisted in shared SQLite gateway_cooldowns -> Planning Group Chat skips dead codex_local!
                calls.clear()
                res_plan = plan_resp_fn({
                    "adapter_id": "codex_local",
                    "model": "",
                    "participant": {"id": "agent_2", "name": "Critic", "adapter_id": "codex_local", "model": ""},
                    "project": {"slug": "factory", "canonical_path": str(SF_ROOT)},
                    "prompt": "Phản biện phương án này",
                    "phase": "debate",
                    "readonly": True,
                })
                self.assertTrue(res_plan["ok"])
                self.assertEqual(res_plan["model"], "cx/gpt-6.3-astra")
                self.assertEqual((res_plan.get("metadata") or {}).get("failover_from"), "codex_local/gpt-6.3-astra")
                self.assertEqual(calls, [("custom_api_9router", "cx/gpt-6.3-astra")])

                # Write-intent chat turn in auto/turbo mode now falls back to agentic HTTP API WITH workspace tools & write mode preserved
                sf_server._cp_set_gateway_cooldown(cp, "codex_local", clear=True)
                calls.clear()
                captured_reqs: list[dict] = []

                def _fake_exec_capture(req: dict, **kw) -> dict:
                    captured_reqs.append(dict(req))
                    return _fake_exec(req, **kw)

                with mock.patch.object(cli_adapters, "execute_prompt", side_effect=_fake_exec_capture):
                    res_write = chat_resp_fn({
                        "adapter_id": "codex_local",
                        "model": "gpt-6.3-astra",
                        "project": {"slug": "factory", "canonical_path": str(SF_ROOT)},
                        "content": "Fix bug in dashboard/server.py and commit",
                        "execution_mode": "auto",
                        "compiled_context": {"prompt_context": "ctx"},
                    })
                self.assertEqual(res_write["model"], "cx/gpt-6.3-astra")
                self.assertEqual((res_write.get("metadata") or {}).get("failover_from"), "codex_local/gpt-6.3-astra")
                self.assertEqual(calls, [("codex_local", "gpt-6.3-astra"), ("custom_api_9router", "cx/gpt-6.3-astra")])
                self.assertTrue(captured_reqs[1].get("enable_tools"))
                self.assertFalse(captured_reqs[1].get("readonly"))
                self.assertEqual(captured_reqs[1].get("execution_mode"), "auto")

                # AI CLI Playground (/api/ai-cli/run) falls back cleanly to custom_api_9router/cx/gpt-6.3-astra
                sf_server._cp_set_gateway_cooldown(cp, "codex_local", clear=True)
                calls.clear()
                res_play = sf_server._execute_tracked_cli_prompt(
                    {"adapter_id": "codex_local", "prompt": "Hello playground", "model": ""},
                    cp=cp,
                )
                self.assertTrue(res_play["ok"])
                self.assertEqual(res_play["adapter_id"], "custom_api_9router")
                self.assertEqual(res_play["model"], "cx/gpt-6.3-astra")
                self.assertEqual(calls, [("codex_local", "gpt-6.3-astra"), ("custom_api_9router", "cx/gpt-6.3-astra")])
        finally:
            cp.shutdown()

    def test_skipped_codex_does_not_renew_cooldown(self) -> None:
        cp = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=self.guard, db=self.db, use_sandbox=False)
        try:
            cp.ensure_initialized()
            _seed_gateways(self.db, "codex_local", "custom_api_9router")
            body = {"adapter_id": "codex_local", "prompt": "Review", "readonly": True}
            project = {"slug": "factory", "canonical_path": str(SF_ROOT)}
            chat = sf_server._make_chat_qa_responder(cp=cp)
            plan = sf_server._make_planning_agent_responder(cp=cp)

            def current():
                with self.db.connection() as conn:
                    row = conn.execute(
                        "SELECT * FROM gateway_cooldowns WHERE scope='gateway' AND adapter_id='codex_local' AND model_id=''"
                    ).fetchone()
                    return dict(row) if row else None

            def success(req, **kwargs):
                return {"ok": True, "adapter_id": req["adapter_id"], "model": req.get("model"), "reply": "OK"}

            sf_server._cp_set_gateway_cooldown(cp, "codex_local", ttl_seconds=60)
            with self.db.transaction() as conn:
                conn.execute("UPDATE gateway_cooldowns SET trip_count=3 WHERE adapter_id='codex_local'")
            original = current()
            with mock.patch.object(cli_adapters, "_load_config", return_value=_fake_9router_cfg()), \
                 mock.patch.object(cli_adapters, "execute_prompt", side_effect=success) as execute:
                for name, call in (
                    ("chat", lambda: chat({**body, "project": project, "content": "Review", "execution_mode": "review"})),
                    ("planning", lambda: plan({**body, "project": project, "participant": {"id": "critic"}, "phase": "debate"})),
                    ("playground", lambda: sf_server._execute_tracked_cli_prompt(body, cp=cp)),
                ):
                    with self.subTest(name=name):
                        execute.reset_mock()
                        call()
                        execute.assert_called_once()
                        self.assertEqual(execute.call_args.args[0]["adapter_id"], "custom_api_9router")
                        self.assertEqual(current(), original)

                # A skip request without a fallback still runs the primary and clears on success.
                with mock.patch.object(cli_adapters, "find_codex_api_fallback_adapters", return_value=[]):
                    sf_server._execute_tracked_cli_prompt(body, cp=cp)
                self.assertEqual(execute.call_args.args[0]["adapter_id"], "codex_local")
                self.assertIsNone(current())

                with self.db.transaction() as conn:
                    conn.execute(
                        """INSERT INTO gateway_cooldowns (scope, adapter_id, reason, trip_count, expires_at, updated_at)
                           VALUES ('gateway','codex_local','quota',3,?,?)""",
                        ("2000-01-01T00:00:00Z", utc_now_iso()),
                    )
                sf_server._execute_tracked_cli_prompt(body, cp=cp)
                self.assertEqual(execute.call_args.args[0]["adapter_id"], "codex_local")
                self.assertIsNone(current())
        finally:
            cp.shutdown()

    def test_03_mission_playbooks_and_engine_strict_astra63_no_downgrade(self) -> None:
        cfg = _fake_9router_cfg(default_model="cx/gpt-6.1-sol")
        with mock.patch.object(cli_adapters, "_load_config", return_value=cfg):
            # 1) Playbook model picker ALWAYS resolves Astra 6.3 even when default_model was stale
            self.assertEqual(choose_diverse_model_for_role("custom_api_9router", "ux_parity_critic", "verification"), "cx/gpt-6.3-astra")
            self.assertEqual(choose_diverse_model_for_role("codex_local", "ux_parity_critic", "verification"), "gpt-6.3-astra")

            # 2) When ONLY agy_local + custom_api_9router are verified (no codex_local), Astra Major Critic still spawns on 9Router!
            routing = resolve_asymmetric_gateway_roles([
                {"adapter_id": "agy_local", "production_enabled": 1},
                {"adapter_id": "custom_api_9router", "production_enabled": 1},
            ])
            self.assertTrue(routing["has_astra_major_critic"])
            self.assertEqual(routing["major_critic_gateway"], "custom_api_9router")
            self.assertEqual(routing["major_critic_model"], "cx/gpt-6.3-astra")

            org = design_kaizen_org_chart(
                axis="energy",
                verified_gateways=[
                    {"adapter_id": "agy_local", "production_enabled": 1},
                    {"adapter_id": "custom_api_9router", "production_enabled": 1},
                ],
                project_slug="factory",
                is_major=True,
            )
            astra = next((a for a in org if a["role_key"] == "astra_adversarial_analyst"), None)
            self.assertIsNotNone(astra)
            assert astra is not None
            self.assertEqual(astra["model_gateway"], "custom_api_9router")
            self.assertEqual(astra["model_name"], "cx/gpt-6.3-astra")

        # 3) MissionEngine fallback chain jumps IMMEDIATELY from codex_local/gpt-6.3-astra -> custom_api_9router/cx/gpt-6.3-astra
        #    (ZERO downgrades to gpt-6.2-astra / gpt-6.2-sol / cx/gpt-6.2-astra!)
        _seed_gateways(self.db, "agy_local", "codex_local", "custom_api_9router")
        engine = MissionEngine(self.db, self.guard, self.gov, sf_root=SF_ROOT, run_external_tools=False)
        engine._adapter_models_override = {
            "agy_local": ["gemini-4-neon-high", "gemini-4-carbon-high"],
            "codex_local": ["gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-sol"],
            "custom_api_9router": ["cx/gpt-6.3-astra", "cx/gpt-6.2-astra", "cx/gpt-6.1-sol", "cx/gpt-6-luna"],
        }
        chain, _ = engine._build_gateway_fallback_chain(
            "codex_local", "gpt-6.3-astra", role_key="ux_parity_critic", department="verification", readonly=True
        )
        self.assertEqual(chain[0], ("codex_local", "gpt-6.3-astra"))
        self.assertEqual(chain[1], ("custom_api_9router", "cx/gpt-6.3-astra"))
        self.assertFalse(any(m in ("gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-sol", "cx/gpt-6.2-astra", "cx/gpt-6.1-sol", "cx/gpt-6-luna") for _, m in chain), chain)

        # 4) normalize_legacy_codex_agents upgrades BOTH non-Astra-6.3 codex_local AND 9router rows
        engine._adapter_models_override = None
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO missions (id, playbook_key, title, target_url, resolved_url, project_slug, workspace_path,
                   status, current_phase, iteration_count, created_at, updated_at)
                   VALUES ('mis_norm_1', 'website-reverse-engineer', 'Norm', 'https://a.test', 'https://a.test',
                           'norm', ?, 'running', 'build_loop', 0, ?, ?)""",
                (str(self.vol), now, now),
            )
            conn.execute(
                """INSERT INTO mission_agents (id, mission_id, role_key, display_name, department, model_gateway, model_name,
                   voting_weight, can_vote, status, created_at, updated_at)
                   VALUES ('mag_c1', 'mis_norm_1', 'ux_parity_critic', 'Critic', 'verification', 'codex_local', 'gpt-6.2-sol', 1.5, 1, 'idle', ?, ?)""",
                (now, now),
            )
            conn.execute(
                """INSERT INTO mission_agents (id, mission_id, role_key, display_name, department, model_gateway, model_name,
                   voting_weight, can_vote, status, created_at, updated_at)
                   VALUES ('mag_r1', 'mis_norm_1', 'qa_e2e_engineer', 'QA', 'verification', 'custom_api_9router', 'cx/gpt-6.2-astra', 1.5, 1, 'idle', ?, ?)""",
                (now, now),
            )
        with mock.patch.object(cli_adapters, "_load_config", return_value=cfg):
            upgraded = engine.normalize_legacy_codex_agents()
        self.assertEqual(upgraded, 2)
        with self.db.connection() as conn:
            rows = {r["id"]: r["model_name"] for r in conn.execute("SELECT id, model_name FROM mission_agents WHERE mission_id = 'mis_norm_1'").fetchall()}
        self.assertEqual(rows["mag_c1"], "gpt-6.3-astra")
        self.assertEqual(rows["mag_r1"], "cx/gpt-6.3-astra")

    def test_shared_gateway_cooldown_time_and_scope(self) -> None:
        director = FactoryMetaDirector(self.db, self.guard, self.gov, self.wt, sf_root=SF_ROOT)
        aid = "codex_local"
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO gateway_cooldowns (scope, adapter_id, model_id, expires_at, updated_at)
                   VALUES ('model', ?, 'one', '2099-01-01T00:00:00Z', 'then')""", (aid,),
            )
        self.assertIsNone(read_gateway_cooldown(self.db, aid))
        cp = mock.Mock(spec=ControlPlaneRuntime, db=self.db)
        with mock.patch("control_plane.gateway_cooldowns.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2030, 1, 1, tzinfo=timezone.utc)
            for expiry, seconds in (
                ("2030-01-01T00:00:02Z", 2),
                ("2030-01-01T07:00:02+07:00", 2),
                ("2030-01-01T00:00:01.5", 1.5),
                ("2030-01-01T00:00:01Z", None),
                ("2029-12-31T23:59:59Z", None),
                ("invalid", None),
                ("", None),
            ):
                with self.subTest(expiry=expiry):
                    with self.db.transaction() as conn:
                        conn.execute(
                            """INSERT OR REPLACE INTO gateway_cooldowns (scope, adapter_id, expires_at, updated_at)
                               VALUES ('gateway', ?, ?, 'then')""", (aid, expiry),
                        )
                    cooldown = read_gateway_cooldown(self.db, aid)
                    self.assertEqual(cooldown.remaining if cooldown else None, seconds)
                    reason = sf_server._cp_get_gateway_cooldown_reason(cp, aid)
                    self.assertEqual(reason, "gateway_cooldown" if seconds else "")
                    result = director._read_db_gateway_cooldown(aid)
                    if seconds:
                        self.assertEqual(result["reason"], "quota/credit cooldown")
                        self.assertEqual(result["detected_at"], "then")
                        self.assertEqual(result["cooldown_until_iso"], expiry)
                    else:
                        self.assertIsNone(result)
        with mock.patch.object(self.db, "connection", side_effect=OSError("unavailable")):
            self.assertIsNone(read_gateway_cooldown(self.db, aid))
        self.assertIsNone(read_gateway_cooldown(None, aid))

    def test_04_director_shared_db_cooldown_contradiction_retry_and_self_audit(self) -> None:
        _seed_gateways(self.db, "agy_local", "codex_local", "custom_api_9router")
        director = FactoryMetaDirector(self.db, self.guard, self.gov, self.wt, sf_root=SF_ROOT)

        # 1) Shared SQLite gateway_cooldowns written externally (e.g. MissionEngine or Chat) is honored by Director!
        future_iso = (datetime.now(timezone.utc) + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO gateway_cooldowns (scope, adapter_id, model_id, reason, trip_count, expires_at, updated_at)
                   VALUES ('gateway', 'codex_local', '', 'workspace out of credits', 1, ?, ?)""",
                (future_iso, utc_now_iso()),
            )
        cd = director._is_critic_gateway_cooled_down("codex_local")
        self.assertIsNotNone(cd)
        assert cd is not None
        self.assertTrue(cd.get("from_shared_db"))

        # Clear cooldown, then test contradiction_retry failover from codex_local -> custom_api_9router/cx/gpt-6.3-astra
        director._critic_gateway_cooldown.clear()
        director._persist_db_gateway_cooldown("codex_local", clear=True)
        retry_calls: list[tuple[str, str, bool]] = []

        def _contradiction_then_quota(*, critic_agent: dict, contradiction_retry: bool = False, **kw) -> dict:
            gw = critic_agent["model_gateway"]
            mdl = critic_agent["model_name"]
            retry_calls.append((gw, mdl, bool(contradiction_retry)))
            if not contradiction_retry:
                # Contradictory approve (has required_fixes) triggers contradiction_retry!
                return {
                    "ok": True,
                    "gateway": gw,
                    "model": mdl,
                    "tokens_used": 100,
                    "parsed": {"vote": "approve", "confidence": 0.9, "rationale": "ok", "required_fixes": ["P1 bug in app.py"]},
                }
            if gw == "codex_local":
                return {"ok": False, "gateway": gw, "model": mdl, "tokens_used": 0, "parsed": {}, "error": "Your workspace is out of credits."}
            return {
                "ok": True,
                "gateway": gw,
                "model": mdl,
                "tokens_used": 120,
                "parsed": {"vote": "approve", "confidence": 0.95, "rationale": "Confirmed clean via 9Router Astra 6.3", "required_fixes": []},
            }

        cv = director._default_council_vote(
            spawned_agents=[
                {"role_key": "architect_hardener", "display_name": "Builder", "department": "engineering", "model_gateway": "agy_local", "model_name": "gemini-4-neon-high", "voting_weight": 0.0, "can_vote": False},
                {"role_key": "astra_adversarial_analyst", "display_name": "Astra", "department": "advisory", "model_gateway": "codex_local", "model_name": "gpt-6.3-astra", "voting_weight": 2.0, "can_vote": True, "mandatory_for_major": True},
            ],
            immutable_guard={"ok": True, "touched_paths": ["src/app.py"]},
            pareto_verdict={"accepted": True, "verdict": "reliability_verified", "target_gain_pct": 5.0},
            diff_manifest={"files_changed_count": 1, "lines_changed_count": 4, "changed_files": [{"path": "src/app.py"}], "unified_diff": "diff --git a/src/app.py b/src/app.py\n+x\n"},
            worktree_path=SF_ROOT,
            opportunity={"project_slug": "factory", "axis": "energy", "title": "Test retry failover", "category": "factory_reliability_fix"},
            critic_invoke_fn=_contradiction_then_quota,
            decision_impact={"is_major": True, "reasons": ["test"]},
        )
        self.assertTrue(cv["passed"], cv)
        self.assertEqual(
            retry_calls,
            [
                ("codex_local", "gpt-6.3-astra", False),
                ("codex_local", "gpt-6.3-astra", True),
                ("custom_api_9router", "cx/gpt-6.3-astra", True),
            ],
        )

        # Director recorded codex_local cooldown into shared SQLite gateway_cooldowns
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT reason FROM gateway_cooldowns WHERE scope = 'gateway' AND adapter_id = 'codex_local'"
            ).fetchone()
        self.assertIsNotNone(row)

        # 2) Self-Audit fails over on auth_error / binary_unavailable (not only quota_exhausted!)
        for sa_err in ("HTTP 401 unauthorized: expired token", "CLI binary không tìm thấy trên máy (codex)."):
            sa_calls: list[tuple[str, str]] = []

            def _sa_inv(**kw) -> dict:
                sa_calls.append((kw["gateway"], kw["model"]))
                if kw["gateway"] == "codex_local":
                    return {"ok": False, "parsed": {}, "tokens_used": 0, "raw": "", "error": sa_err}
                return {
                    "ok": True,
                    "tokens_used": 200,
                    "raw": "",
                    "error": "",
                    "parsed": {
                        "summary": "Audit via 9Router Astra 6.3",
                        "proposals": [{
                            "axis": "energy",
                            "category": "factory_reliability_fix",
                            "priority": "P0",
                            "title": "Keep Astra 6.3 fallback healthy",
                            "description": "Verified fallback.",
                            "target_paths": ["dashboard/cli_adapters.py"],
                            "expected_gain_pct": 15,
                        }],
                    },
                }

            sa_res = run_factory_multi_agent_self_audit(
                SF_ROOT,
                {"sources": {}, "signal_counts": {}},
                verified_gateways=[
                    {"adapter_id": "agy_local", "production_enabled": 1},
                    {"adapter_id": "codex_local", "production_enabled": 1},
                    {"adapter_id": "custom_api_9router", "production_enabled": 1},
                ],
                invoke_fn=_sa_inv,
                write_log=False,
                db=self.db,
            )
            self.assertTrue(sa_res["ok"], sa_res)
            self.assertEqual(sa_calls[0], ("codex_local", "gpt-6.3-astra"))
            self.assertEqual(sa_calls[1], ("custom_api_9router", "cx/gpt-6.3-astra"))


if __name__ == "__main__":
    unittest.main()
