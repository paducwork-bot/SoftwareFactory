#!/usr/bin/env python3
"""Standalone regression & fake-clock replay tests for cooldown failure precedence.

Verifies that transient `wall_cap`, `slow_wall_cap`, and `timeout` writes on the
same CooldownKey never overwrite, shorten, or artificially extend an active
`quota_exhausted` cooldown (including legacy pre-migration-025 quota rows), while
preserving all existing storage, revision, concurrency, snapshot,
fallback-exhaustion, and non-transient failure-kind contracts.
"""

from __future__ import annotations

import json
import math
import multiprocessing
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from uuid import uuid4

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from control_plane import gateway_cooldowns as cd  # noqa: E402
from control_plane import mission_engine as me  # noqa: E402
from control_plane import mission_pacing  # noqa: E402
from control_plane.contracts import utc_now_iso  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.mission_engine import MissionEngine  # noqa: E402
from control_plane.resource_governor import ResourceGovernor  # noqa: E402
from control_plane.storage_guard import wd_temp_root  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402

ADAPTER = "agy_local"
MODEL_A = "gemini-4-carbon-high"
MODEL_B = "gemini-4-neon-high"
KEY_A: cd.CooldownKey = ("model", ADAPTER, MODEL_A)
KEY_B: cd.CooldownKey = ("model", ADAPTER, MODEL_B)
QUOTA = "quota_exhausted"
AUTH_ERR = "auth_error"


def _expiry(seconds: float, *, now: datetime | None = None) -> str:
    base = now or datetime.now(timezone.utc)
    return (base + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _concurrent_writer(
    vol_path: str,
    barrier: multiprocessing.synchronize.Barrier,
    key: cd.CooldownKey,
    failure_kind: str,
    expiry: str,
    trips: int,
) -> None:
    db = ControlPlaneDB(_make_test_guard(Path(vol_path)))
    try:
        barrier.wait(timeout=20)
        with db.transaction() as conn:
            cd.write_cooldown(
                conn,
                key,
                reason=failure_kind,
                failure_kind=failure_kind,
                expires_at=expiry,
                trips=trips,
            )
    finally:
        db.close_all_connections()


def _pre_fix_write_cooldown(
    conn: sqlite3.Connection,
    key: cd.CooldownKey,
    *,
    reason: str,
    failure_kind: str,
    expires_at: str,
    trips: int = 1,
) -> cd.GatewayCooldown:
    """Exact pre-patch write_cooldown behavior used only for counterfactual replay."""
    if not conn.in_transaction:
        raise RuntimeError("Cooldown updates require a write transaction")
    if failure_kind == QUOTA:
        old = cd._get(conn, key)
        now = cd.datetime.now(timezone.utc)
        remaining = cd.iso_seconds_remaining(old.expires_at, now=now) if old else 0.0
        if old and remaining > 1 and (
            old.failure_kind == failure_kind or (not old.failure_kind and cd.is_quota_error(old.reason))
        ):
            trips = max(old.trip_count, trips)
            if remaining > cd.iso_seconds_remaining(expires_at, now=now):
                expires_at, reason = old.expires_at, old.reason
    row = cd.GatewayCooldown(reason, expires_at, cd.utc_now_iso(), max(1, trips), failure_kind, uuid4().hex)
    conn.execute(
        f"""INSERT INTO gateway_cooldowns (scope, adapter_id, model_id, {cd._COLUMNS})
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(scope, adapter_id, model_id) DO UPDATE SET
                reason=excluded.reason, expires_at=excluded.expires_at, updated_at=excluded.updated_at,
                trip_count=excluded.trip_count, failure_kind=excluded.failure_kind, revision=excluded.revision""",
        (*key, *row),
    )
    return row


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 3)


class _FakeClock:
    """Deterministic wall + monotonic clock shared across gateway_cooldowns and mission_engine."""

    def __init__(self, start_utc: datetime | None = None) -> None:
        self.utc = start_utc or datetime(2030, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        self.mono = 1000.0

    def advance(self, seconds: float) -> None:
        self.utc += timedelta(seconds=seconds)
        self.mono += seconds

    def now_iso(self) -> str:
        return self.utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    def add_seconds_iso(self, seconds: float) -> str:
        return (self.utc + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    def make_datetime_cls(self) -> type:
        clock = self

        class _ClockDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.utc if tz is not None else clock.utc.replace(tzinfo=None)

        return _ClockDatetime


class TestGatewayCooldownFailurePrecedence(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_cd_prec_", dir=wd_temp_root())
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        self.gov = ResourceGovernor(self.db, self.guard)
        for aid in (ADAPTER, "codex_local"):
            self.db.upsert_adapter_capability(
                aid,
                cli_version="1.0.0",
                binary_path=f"/usr/local/bin/{aid}",
                supports_streaming=True,
                supports_cancellation=True,
                supports_native_resume=True,
                supports_readonly=True,
                supports_structured_out=True,
                supports_usage_metrics=True,
                verification_status="verified",
                production_enabled=True,
            )

    def tearDown(self) -> None:
        self.db.close_all_connections()
        self._tmp.cleanup()

    def _make_engine(self, *, gateway_executor=None) -> MissionEngine:
        eng = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=SF_ROOT,
            gateway_executor=gateway_executor,
            run_external_tools=False,
        )
        eng._adapter_models_override = {
            ADAPTER: [MODEL_A, MODEL_B],
            "codex_local": ["gpt-6.3-astra"],
        }
        return eng

    def _seed_mission_and_critic(self, mission_id: str) -> tuple[dict, dict]:
        ws = self.vol / "projects" / mission_id
        ws.mkdir(parents=True, exist_ok=True)
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO missions (id, playbook_key, title, target_url, resolved_url, project_slug,
                   workspace_path, status, current_phase, iteration_count, created_at, updated_at)
                   VALUES (?, 'website-reverse-engineer', ?, 'https://example.test', 'https://example.test',
                           ?, ?, 'running', 'build_loop', 1, ?, ?)""",
                (mission_id, f"Mission {mission_id}", mission_id, str(ws), now, now),
            )
            conn.execute(
                """INSERT INTO mission_agents (id, mission_id, role_key, display_name, department,
                   model_gateway, model_name, voting_weight, can_vote, status, created_at, updated_at)
                   VALUES (?, ?, 'ux_parity_critic', 'UX Parity Critic', 'verification',
                           ?, ?, 1.5, 1, 'idle', ?, ?)""",
                (f"mag_{mission_id}", mission_id, ADAPTER, MODEL_A, now, now),
            )
        mission = {
            "id": mission_id,
            "title": f"Mission {mission_id}",
            "resolved_url": "https://example.test",
            "workspace_path": str(ws),
            "project_slug": mission_id,
        }
        critic = {
            "id": f"mag_{mission_id}",
            "role_key": "ux_parity_critic",
            "display_name": "UX Parity Critic",
            "department": "verification",
            "model_gateway": ADAPTER,
            "model_name": MODEL_A,
            "system_charter": "Audit UX parity",
        }
        return mission, critic

    def test_01_active_quota_preserved_against_wall_cap_and_slow_wall_cap(self) -> None:
        far_quota = _expiry(7200)
        near_wall = _expiry(900)
        mid_slow = _expiry(1800)
        near_timeout = _expiry(90)

        with self.db.transaction() as conn:
            q_row = cd.write_cooldown(
                conn, KEY_A, reason="429 quota exceeded", failure_kind=QUOTA, expires_at=far_quota, trips=3,
            )
            w_row = cd.write_cooldown(
                conn, KEY_A, reason="wall_cap", failure_kind="wall_cap", expires_at=near_wall, trips=1,
            )
            sw_row = cd.write_cooldown(
                conn, KEY_A, reason="slow_wall_cap", failure_kind="slow_wall_cap", expires_at=mid_slow, trips=2,
            )
            to_row = cd.write_cooldown(
                conn, KEY_A, reason="timeout", failure_kind="timeout", expires_at=near_timeout, trips=1,
            )

        self.assertEqual(w_row.failure_kind, QUOTA)
        self.assertEqual(w_row.expires_at, far_quota)
        self.assertEqual(w_row.reason, "429 quota exceeded")
        self.assertEqual(w_row.trip_count, 3)
        self.assertNotEqual(w_row.revision, q_row.revision)

        self.assertEqual(sw_row.failure_kind, QUOTA)
        self.assertEqual(sw_row.expires_at, far_quota)
        self.assertEqual(sw_row.reason, "429 quota exceeded")
        self.assertEqual(sw_row.trip_count, 3)
        self.assertNotEqual(sw_row.revision, w_row.revision)

        self.assertEqual(to_row.failure_kind, QUOTA)
        self.assertEqual(to_row.expires_at, far_quota)
        self.assertEqual(to_row.reason, "429 quota exceeded")
        self.assertEqual(to_row.trip_count, 3)
        self.assertNotEqual(to_row.revision, sw_row.revision)

        # Also verify MissionEngine._record_gateway_outcome heals in-memory cache via _refresh_cooldowns
        eng = self._make_engine()
        eng._record_gateway_outcome(ADAPTER, MODEL_B, ok=False, failure_kind=QUOTA, readonly=True)
        q_persisted = cd.read_cooldowns(self.db)[KEY_B]
        eng._record_gateway_outcome(ADAPTER, MODEL_B, ok=False, failure_kind="wall_cap", readonly=True)
        eng._record_gateway_outcome(ADAPTER, MODEL_B, ok=False, failure_kind="timeout", readonly=True)
        after = cd.read_cooldowns(self.db)[KEY_B]
        self.assertEqual(after.failure_kind, QUOTA)
        self.assertEqual(after.expires_at, q_persisted.expires_at)
        qst = eng.gateway_quota_status()
        entry_b = next(c for c in qst["cooled_models"] if c["model"] == MODEL_B)
        self.assertEqual(entry_b["reason"], QUOTA)
        self.assertGreaterEqual(entry_b["retry_in_seconds"], 1700)

        # Gateway-wide quota is preserved against wall_cap/slow_wall_cap, and a single model timeout
        # preserves the model quota without touching the active gateway quota row.
        gw_key: cd.CooldownKey = ("gateway", "codex_local", "")
        codex_model_key: cd.CooldownKey = ("model", "codex_local", "gpt-6.3-astra")
        with self.db.transaction() as conn:
            gw_q = cd.write_cooldown(conn, gw_key, reason="out of credits", failure_kind=QUOTA, expires_at=far_quota, trips=3)
            gw_wall = cd.write_cooldown(conn, gw_key, reason="wall_cap", failure_kind="wall_cap", expires_at=near_wall, trips=1)
            cd.write_cooldown(conn, codex_model_key, reason="429 quota", failure_kind=QUOTA, expires_at=far_quota, trips=2)
        self.assertEqual((gw_wall.failure_kind, gw_wall.expires_at, gw_wall.reason, gw_wall.trip_count),
                         (QUOTA, far_quota, "out of credits", 3))
        self.assertNotEqual(gw_wall.revision, gw_q.revision)
        eng._record_gateway_outcome("codex_local", "gpt-6.3-astra", ok=False, failure_kind="timeout", readonly=True)
        rows_after_single_to = cd.read_cooldowns(self.db)
        self.assertEqual(
            (rows_after_single_to[codex_model_key].failure_kind, rows_after_single_to[codex_model_key].expires_at),
            (QUOTA, far_quota),
        )
        self.assertEqual(
            (rows_after_single_to[gw_key].failure_kind, rows_after_single_to[gw_key].expires_at),
            (QUOTA, far_quota),
        )

        # Longer wall_cap than active quota preserves original quota and expiry (no fake extended quota lock)
        short_quota = _expiry(120)
        long_wall = _expiry(900)
        key_c: cd.CooldownKey = ("model", ADAPTER, "gemini-4-hydrogen-high")
        with self.db.transaction() as conn:
            q_short = cd.write_cooldown(conn, key_c, reason=QUOTA, failure_kind=QUOTA, expires_at=short_quota, trips=2)
            preserved = cd.write_cooldown(conn, key_c, reason="wall_cap", failure_kind="wall_cap", expires_at=long_wall, trips=1)
        self.assertEqual((preserved.failure_kind, preserved.expires_at, preserved.reason, preserved.trip_count),
                         (QUOTA, short_quota, QUOTA, 2))
        self.assertNotEqual(preserved.revision, q_short.revision)

    def test_01b_fake_clock_transient_chain_preserves_quota_and_recovers_after_expiry(self) -> None:
        """Fake-clock regression for quota 120s -> wall_cap 900s -> wall_cap 30s -> recovery (modern & legacy)."""
        clock = _FakeClock()
        fake_dt_cls = clock.make_datetime_cls()
        with mock.patch.object(cd, "datetime", fake_dt_cls), \
                mock.patch.object(cd, "utc_now_iso", side_effect=clock.now_iso), \
                mock.patch.object(me, "utc_now_iso", side_effect=clock.now_iso), \
                mock.patch.object(me, "_add_seconds_iso", side_effect=clock.add_seconds_iso), \
                mock.patch.object(me.time, "monotonic", side_effect=lambda: clock.mono):
            eng = self._make_engine()
            for is_legacy, key, orig_reason, orig_trips in (
                (False, KEY_A, "429 quota_exhausted", 2),
                (True, KEY_B, "Resource exhausted (429)", 3),
            ):
                with self.subTest(legacy=is_legacy):
                    quota_120_exp = clock.add_seconds_iso(120.0)
                    wall_900_exp = clock.add_seconds_iso(900.0)
                    with self.db.transaction() as conn:
                        if is_legacy:
                            conn.execute(
                                """INSERT OR REPLACE INTO gateway_cooldowns
                                   (scope, adapter_id, model_id, reason, trip_count, expires_at, updated_at, failure_kind, revision)
                                   VALUES (?, ?, ?, ?, ?, ?, ?, '', 'legacy-chain-rev')""",
                                (*key, orig_reason, orig_trips, quota_120_exp, clock.now_iso()),
                            )
                            rev0 = "legacy-chain-rev"
                        else:
                            q0 = cd.write_cooldown(
                                conn, key, reason=orig_reason, failure_kind=QUOTA, expires_at=quota_120_exp, trips=orig_trips,
                            )
                            rev0 = q0.revision
                        # Step 1: longer wall_cap (900s) MUST keep original 120s quota without assigning 900s to quota
                        after_900 = cd.write_cooldown(
                            conn, key, reason="wall_cap", failure_kind="wall_cap", expires_at=wall_900_exp, trips=1,
                        )
                    self.assertEqual(
                        (after_900.failure_kind, after_900.expires_at, after_900.reason, after_900.trip_count),
                        (QUOTA, quota_120_exp, orig_reason, orig_trips),
                    )
                    self.assertNotEqual(after_900.revision, rev0)

                    # Step 2 (t+10s): shorter wall_cap (30s, expiring at t+40s < t+120s) MUST NOT shorten quota
                    clock.advance(10.0)
                    wall_30_exp = clock.add_seconds_iso(30.0)
                    with self.db.transaction() as conn:
                        after_30 = cd.write_cooldown(
                            conn, key, reason="wall_cap", failure_kind="wall_cap", expires_at=wall_30_exp, trips=1,
                        )
                    self.assertEqual(
                        (after_30.failure_kind, after_30.expires_at, after_30.reason, after_30.trip_count),
                        (QUOTA, quota_120_exp, orig_reason, orig_trips),
                    )
                    self.assertNotEqual(after_30.revision, after_900.revision)

                    # Step 3 (t+60s): past wall_cap 30s expiry, still inside 120s quota -> STILL cooled as quota
                    clock.advance(50.0)
                    row_mid = cd.read_cooldowns(self.db)[key]
                    self.assertAlmostEqual(row_mid.remaining, 60.0, delta=0.1)
                    eng._refresh_cooldowns()
                    cooled_mid = [c for c in eng.gateway_quota_status()["cooled_models"] if c["model"] == key[2]]
                    self.assertEqual(len(cooled_mid), 1)
                    self.assertEqual(cooled_mid[0]["reason"], orig_reason)

                    # Step 4 (t+125s): past original 120s quota expiry (long before 900s!) -> CLEAN RECOVERY
                    clock.advance(65.0)
                    row_exp = cd.read_cooldowns(self.db)[key]
                    self.assertLessEqual(row_exp.remaining, 0.0)
                    eng._refresh_cooldowns()
                    self.assertFalse(any(c["model"] == key[2] for c in eng.gateway_quota_status()["cooled_models"]))

                    # Step 5: subsequent transient write after quota expiry succeeds cleanly
                    post_exp = clock.add_seconds_iso(30.0)
                    with self.db.transaction() as conn:
                        after_recovery = cd.write_cooldown(
                            conn, key, reason="wall_cap", failure_kind="wall_cap", expires_at=post_exp, trips=1,
                        )
                    self.assertEqual(
                        (after_recovery.failure_kind, after_recovery.expires_at, after_recovery.trip_count),
                        ("wall_cap", post_exp, 1),
                    )

                    # Clean up key and advance past post_exp for next subTest isolation
                    with self.db.transaction() as conn:
                        cd.clear_observed(conn, key, after_recovery)
                    clock.advance(40.0)

    def test_02_expired_quota_and_unrelated_failure_kinds_keep_contract(self) -> None:
        for transient_kind in ("wall_cap", "slow_wall_cap", "timeout"):
            with self.subTest(expired_then=transient_kind):
                transient_exp = _expiry(900)
                with self.db.transaction() as conn:
                    cd.write_cooldown(conn, KEY_A, reason=QUOTA, failure_kind=QUOTA, expires_at=_expiry(-15), trips=4)
                    after_expired = cd.write_cooldown(
                        conn, KEY_A, reason=transient_kind, failure_kind=transient_kind, expires_at=transient_exp, trips=1,
                    )
                self.assertEqual(
                    (after_expired.failure_kind, after_expired.expires_at, after_expired.trip_count),
                    (transient_kind, transient_exp, 1),
                )

        # Model-scoped transient timeout (90s) MUST preserve active model quota (7200s)
        far, near = _expiry(7200), _expiry(90)
        with self.db.transaction() as conn:
            q_row = cd.write_cooldown(conn, KEY_A, reason="quota_limit", failure_kind=QUOTA, expires_at=far, trips=3)
            to_row = cd.write_cooldown(conn, KEY_A, reason="timeout", failure_kind="timeout", expires_at=near, trips=1)
        self.assertEqual(
            (to_row.failure_kind, to_row.expires_at, to_row.reason, to_row.trip_count),
            (QUOTA, far, "quota_limit", 3),
        )
        self.assertNotEqual(to_row.revision, q_row.revision)

        # Gateway-scoped non-quota failures (including gateway timeout) and model non-transient kinds
        # retain the existing P0 overwrite contract verified by test_gateway_cooldowns.py.
        gw_key: cd.CooldownKey = ("gateway", "codex_local", "")
        for other in (AUTH_ERR, "binary_unavailable", "timeout", "permission_denied"):
            with self.subTest(gateway_non_quota=other):
                with self.db.transaction() as conn:
                    cd.write_cooldown(conn, gw_key, reason=QUOTA, failure_kind=QUOTA, expires_at=far, trips=3)
                    row = cd.write_cooldown(conn, gw_key, reason=other, failure_kind=other, expires_at=near, trips=1)
                self.assertEqual((row.failure_kind, row.expires_at, row.trip_count), (other, near, 1))
        for other in (AUTH_ERR, "binary_unavailable", "permission_denied", "model_unsupported"):
            with self.subTest(model_non_transient=other):
                with self.db.transaction() as conn:
                    cd.write_cooldown(conn, KEY_A, reason=QUOTA, failure_kind=QUOTA, expires_at=far, trips=3)
                    row = cd.write_cooldown(conn, KEY_A, reason=other, failure_kind=other, expires_at=near, trips=1)
                self.assertEqual((row.failure_kind, row.expires_at, row.trip_count), (other, near, 1))

    def test_03_legacy_pre_migration_025_quota_row_without_failure_kind(self) -> None:
        far = _expiry(7200)
        near = _expiry(900)
        with self.db.transaction() as conn:
            # Legacy quota row (failure_kind='') recognized via is_quota_error(reason)
            conn.execute(
                """INSERT INTO gateway_cooldowns (scope, adapter_id, model_id, reason, trip_count, expires_at, updated_at, failure_kind, revision)
                   VALUES ('model', ?, ?, 'Resource exhausted (429)', 3, ?, ?, '', 'legacy-rev-1')""",
                (ADAPTER, MODEL_A, far, _expiry(0)),
            )
            # Legacy non-quota row (failure_kind='') NOT treated as quota
            conn.execute(
                """INSERT INTO gateway_cooldowns (scope, adapter_id, model_id, reason, trip_count, expires_at, updated_at, failure_kind, revision)
                   VALUES ('model', ?, ?, 'auth_error', 3, ?, ?, '', 'legacy-rev-2')""",
                (ADAPTER, MODEL_B, far, _expiry(0)),
            )
            kept = cd.write_cooldown(conn, KEY_A, reason="wall_cap", failure_kind="wall_cap", expires_at=near, trips=1)
            kept_timeout = cd.write_cooldown(conn, KEY_A, reason="timeout", failure_kind="timeout", expires_at=near, trips=1)
            replaced = cd.write_cooldown(conn, KEY_B, reason="wall_cap", failure_kind="wall_cap", expires_at=near, trips=1)

        self.assertEqual(kept.failure_kind, QUOTA)
        self.assertEqual(kept.expires_at, far)
        self.assertEqual(kept.reason, "Resource exhausted (429)")
        self.assertEqual(kept.trip_count, 3)

        self.assertEqual(kept_timeout.failure_kind, QUOTA)
        self.assertEqual(kept_timeout.expires_at, far)
        self.assertEqual(kept_timeout.reason, "Resource exhausted (429)")
        self.assertEqual(kept_timeout.trip_count, 3)
        self.assertNotEqual(kept_timeout.revision, kept.revision)

        self.assertEqual(replaced.failure_kind, "wall_cap")
        self.assertEqual(replaced.expires_at, near)
        self.assertEqual(replaced.trip_count, 1)

    def test_04_malformed_reset_never_shortens_active_quota_or_locks_indefinitely(self) -> None:
        far = _expiry(3600)
        for bad_expiry in ("", "not-a-timestamp", "2026-99-99T00:00:00Z", _expiry(-30)):
            with self.subTest(bad_expiry=bad_expiry):
                with self.db.transaction() as conn:
                    cd.write_cooldown(conn, KEY_A, reason="quota_reset", failure_kind=QUOTA, expires_at=far, trips=2)
                    after_q = cd.write_cooldown(
                        conn, KEY_A, reason="bad_quota", failure_kind=QUOTA, expires_at=bad_expiry, trips=1,
                    )
                    after_w = cd.write_cooldown(
                        conn, KEY_A, reason="wall_cap", failure_kind="wall_cap", expires_at=bad_expiry, trips=1,
                    )
                    after_t = cd.write_cooldown(
                        conn, KEY_A, reason="timeout", failure_kind="timeout", expires_at=bad_expiry, trips=1,
                    )
                self.assertEqual((after_q.failure_kind, after_q.expires_at, after_q.trip_count), (QUOTA, far, 2))
                self.assertEqual((after_w.failure_kind, after_w.expires_at, after_w.trip_count), (QUOTA, far, 2))
                self.assertEqual((after_t.failure_kind, after_t.expires_at, after_t.trip_count), (QUOTA, far, 2))

        # Valid non-UTC timezone-aware reset timestamp (e.g. +07:00) is honored accurately
        tz_plus7 = timezone(timedelta(hours=7))
        tz_reset = (datetime.now(timezone.utc) + timedelta(seconds=5400)).astimezone(tz_plus7).isoformat()
        with self.db.transaction() as conn:
            tz_row = cd.write_cooldown(conn, KEY_A, reason="quota_reset_tz", failure_kind=QUOTA, expires_at=tz_reset, trips=2)
            tz_kept = cd.write_cooldown(conn, KEY_A, reason="wall_cap", failure_kind="wall_cap", expires_at=_expiry(900), trips=1)
        self.assertEqual((tz_kept.failure_kind, tz_kept.expires_at, tz_kept.trip_count), (QUOTA, tz_reset, 2))
        self.assertAlmostEqual(tz_row.remaining, 5400.0, delta=5.0)

        # Malformed reset with no existing row must not create an active/infinite cooldown
        with self.db.transaction() as conn:
            bad_row = cd.write_cooldown(conn, KEY_B, reason="quota", failure_kind=QUOTA, expires_at="invalid-reset", trips=1)
        self.assertEqual(bad_row.remaining, 0.0)
        eng = self._make_engine()
        self.assertFalse(any(c["model"] == MODEL_B for c in eng.gateway_quota_status()["cooled_models"]))

    def test_05_two_independent_models_isolated(self) -> None:
        far = _expiry(3600)
        near = _expiry(900)
        with self.db.transaction() as conn:
            cd.write_cooldown(conn, KEY_A, reason=QUOTA, failure_kind=QUOTA, expires_at=far, trips=2)
            cd.write_cooldown(conn, KEY_B, reason="wall_cap", failure_kind="wall_cap", expires_at=near, trips=1)
        rows = cd.read_cooldowns(self.db)
        self.assertEqual((rows[KEY_A].failure_kind, rows[KEY_A].expires_at, rows[KEY_A].trip_count), (QUOTA, far, 2))
        self.assertEqual((rows[KEY_B].failure_kind, rows[KEY_B].expires_at, rows[KEY_B].trip_count), ("wall_cap", near, 1))

    def test_06_concurrent_two_process_quota_vs_wall_cap_converges_to_quota(self) -> None:
        ctx = multiprocessing.get_context("spawn")
        barrier = ctx.Barrier(2)
        far = _expiry(3600)
        near = _expiry(900)
        workers = [
            ctx.Process(target=_concurrent_writer, args=(str(self.vol), barrier, KEY_A, QUOTA, far, 3)),
            ctx.Process(target=_concurrent_writer, args=(str(self.vol), barrier, KEY_A, "wall_cap", near, 1)),
        ]
        try:
            for w in workers:
                w.start()
            for w in workers:
                w.join(30)
                self.assertEqual(w.exitcode, 0)
        finally:
            for w in workers:
                if w.is_alive():
                    w.terminate()
                    w.join()
        row = cd.read_cooldowns(self.db)[KEY_A]
        self.assertEqual((row.failure_kind, row.expires_at, row.trip_count), (QUOTA, far, 3))

    def test_07_stale_success_cannot_clear_preserved_quota_and_db_snapshot_error_is_safe(self) -> None:
        eng = self._make_engine()
        with self.db.transaction() as conn:
            initial = cd.write_cooldown(conn, KEY_A, reason=QUOTA, failure_kind=QUOTA, expires_at=_expiry(3600), trips=2)
        observed = eng._observe_attempt(ADAPTER, MODEL_A)
        # Concurrent wall_cap preserves quota and advances revision
        eng._record_gateway_outcome(ADAPTER, MODEL_A, ok=False, failure_kind="wall_cap", readonly=True)
        preserved = cd.read_cooldowns(self.db)[KEY_A]
        self.assertEqual(preserved.failure_kind, QUOTA)
        self.assertEqual(preserved.expires_at, initial.expires_at)
        self.assertNotEqual(preserved.revision, initial.revision)

        # Stale success carrying pre-wall_cap observation MUST NOT delete the row
        eng._record_gateway_outcome(ADAPTER, MODEL_A, ok=True, observed=observed)
        self.assertEqual(cd.read_cooldowns(self.db)[KEY_A], preserved)

        # Failed DB snapshot read raises in read_cooldowns and prevents MissionEngine from clearing unobserved cooldowns
        with mock.patch.object(self.db, "connection", side_effect=OSError("sqlite unavailable")):
            with self.assertRaises(OSError):
                cd.read_cooldowns(self.db)
            obs_failed = eng._observe_attempt(ADAPTER, MODEL_A)
            self.assertEqual(obs_failed, {})
            self.assertTrue(any(c["model"] == MODEL_A for c in eng.gateway_quota_status()["cooled_models"]))
        eng._record_gateway_outcome(ADAPTER, MODEL_A, ok=True, observed=obs_failed)
        self.assertEqual(cd.read_cooldowns(self.db)[KEY_A], preserved)

    def test_08_all_candidates_cooled_down_returns_quota_exhausted_all_cleanly(self) -> None:
        mission, critic = self._seed_mission_and_critic("mis_no_fb")
        eng = self._make_engine(gateway_executor=lambda **_kw: {"ok": True, "reply": "{}"})
        with self.db.transaction() as conn:
            cd.write_cooldown(conn, KEY_A, reason=QUOTA, failure_kind=QUOTA, expires_at=_expiry(1800), trips=1)
            cd.write_cooldown(conn, KEY_A, reason="wall_cap", failure_kind="wall_cap", expires_at=_expiry(900), trips=1)
            cd.write_cooldown(conn, KEY_B, reason="wall_cap", failure_kind="wall_cap", expires_at=_expiry(900), trips=1)
            cd.write_cooldown(conn, ("gateway", "codex_local", ""), reason=AUTH_ERR, failure_kind=AUTH_ERR, expires_at=_expiry(1800), trips=1)
        res = eng._invoke_agent_role(
            mission=mission,
            agent=critic,
            prompt="Audit UX parity",
            stage="Verify",
            readonly=True,
            requires_local_tools=True,
            max_wall_seconds=540,
            iteration_number=1,
        )
        self.assertFalse(res["ok"])
        self.assertTrue(res["quota_exhausted_all"])
        self.assertGreaterEqual(res["next_retry_in_seconds"], 800)
        self.assertFalse(mission_pacing.valid_scores(res.get("parsed")))

    def _run_counterfactual_replay(self, *, use_pre_fix: bool) -> dict[str, float | int]:
        """Run an identical sanitized fake-clock ux_parity_critic replay on fresh DB."""
        clock = _FakeClock()
        fake_dt_cls = clock.make_datetime_cls()
        with tempfile.TemporaryDirectory(prefix="sf_replay_", dir=wd_temp_root()) as td:
            vol = Path(td) / "WD_BLACK"
            vol.mkdir()
            guard = _make_test_guard(vol)
            db = ControlPlaneDB(guard)
            db.initialize()
            gov = ResourceGovernor(db, guard)
            try:
                for aid in (ADAPTER, "codex_local"):
                    db.upsert_adapter_capability(
                        aid,
                        cli_version="1.0.0",
                        binary_path=f"/usr/local/bin/{aid}",
                        supports_streaming=True,
                        supports_cancellation=True,
                        supports_native_resume=True,
                        supports_readonly=True,
                        supports_structured_out=True,
                        supports_usage_metrics=True,
                        verification_status="verified",
                        production_enabled=True,
                    )

                # Sanitized provider schedule:
                # - MODEL_A exhausts quota at t=0 until t=5400s (90m reset window).
                # - An overlapping in-flight critic hits wall_cap on MODEL_A at t=60s (writes 900s wall_cap)
                #   and again at t=2100s after a premature retry window.
                # - MODEL_B is healthy throughout missions 1 & 2 (verdict rounds), producing valid 99% verdicts.
                # - Mission 3 tests an all-candidates-exhausted window (reported separately as no_verdict_missions).
                quota_resets_at_mono = clock.mono + 5400.0
                stats = {
                    "provider_requests": 0,
                    "avoidable_retries": 0,
                    "tokens_total": 0,
                    "db_cooldown_writes": 0,
                }
                verdict_payload = json.dumps({
                    "functional_parity_pct": 99.4,
                    "ux_parity_pct": 99.2,
                    "rea_coverage_pct": 99.5,
                    "visual_parity_desktop": 99.1,
                    "visual_parity_mobile": 99.0,
                    "e2e_passed": 8,
                    "e2e_total": 8,
                    "blocking_defects": [],
                    "residual_notes": [],
                    "gaps": [],
                })

                def fake_executor(**kwargs) -> dict:
                    stats["provider_requests"] += 1
                    aid = kwargs["adapter_id"]
                    mid = kwargs["model"]
                    if aid == ADAPTER and mid == MODEL_A and clock.mono < quota_resets_at_mono:
                        stats["avoidable_retries"] += 1
                        clock.advance(4.5)
                        stats["tokens_total"] += 120
                        return {"ok": False, "reply": "", "error": "HTTP 429 resource_exhausted: quota limit reached", "usage": {"total_tokens": 120}}
                    clock.advance(35.0)
                    stats["tokens_total"] += 900
                    return {"ok": True, "reply": f"```json\n{verdict_payload}\n```", "usage": {"total_tokens": 900}}

                orig_write = _pre_fix_write_cooldown if use_pre_fix else cd.write_cooldown

                def counted_write(*args, **kwargs):
                    stats["db_cooldown_writes"] += 1
                    return orig_write(*args, **kwargs)

                with mock.patch.object(cd, "datetime", fake_dt_cls), \
                        mock.patch.object(cd, "utc_now_iso", side_effect=clock.now_iso), \
                        mock.patch.object(me, "utc_now_iso", side_effect=clock.now_iso), \
                        mock.patch.object(me, "_add_seconds_iso", side_effect=clock.add_seconds_iso), \
                        mock.patch.object(me.time, "monotonic", side_effect=lambda: clock.mono), \
                        mock.patch.object(me, "write_cooldown", side_effect=counted_write):
                    eng = MissionEngine(
                        db, guard, gov, sf_root=SF_ROOT, gateway_executor=fake_executor, run_external_tools=False,
                    )
                    eng._adapter_models_override = {ADAPTER: [MODEL_A, MODEL_B], "codex_local": ["gpt-6.3-astra"]}

                    # Seed 2 active website missions + 1 separate no-verdict exhaustion mission
                    missions: list[tuple[dict, dict]] = []
                    for mid in ("web_m1", "web_m2", "web_m3_exhausted"):
                        ws = vol / "projects" / mid
                        ws.mkdir(parents=True, exist_ok=True)
                        with db.transaction() as conn:
                            conn.execute(
                                """INSERT INTO missions (id, playbook_key, title, target_url, resolved_url, project_slug,
                                   workspace_path, status, current_phase, iteration_count, created_at, updated_at)
                                   VALUES (?, 'website-reverse-engineer', ?, 'https://example.test', 'https://example.test',
                                           ?, ?, 'running', 'build_loop', 1, ?, ?)""",
                                (mid, mid, mid, str(ws), clock.now_iso(), clock.now_iso()),
                            )
                            conn.execute(
                                """INSERT INTO mission_agents (id, mission_id, role_key, display_name, department,
                                   model_gateway, model_name, voting_weight, can_vote, status, created_at, updated_at)
                                   VALUES (?, ?, 'ux_parity_critic', 'UX Parity Critic', 'verification',
                                           ?, ?, 1.5, 1, 'idle', ?, ?)""",
                                (f"mag_{mid}", mid, ADAPTER, MODEL_A, clock.now_iso(), clock.now_iso()),
                            )
                        missions.append((
                            {"id": mid, "title": mid, "resolved_url": "https://example.test", "workspace_path": str(ws), "project_slug": mid},
                            {"id": f"mag_{mid}", "role_key": "ux_parity_critic", "display_name": "UX Parity Critic",
                             "department": "verification", "model_gateway": ADAPTER, "model_name": MODEL_A, "system_charter": "Audit"},
                        ))

                    # t=0: MODEL_A hits a 90m quota reset window (e.g. from prior turn/worker)
                    with db.transaction() as conn:
                        counted_write(conn, KEY_A, reason="429 quota_exhausted", failure_kind=QUOTA, expires_at=clock.add_seconds_iso(5400.0), trips=2)

                    # t=60: In-flight ux_parity_critic on MODEL_A hits readonly wall_cap (writes 900s wall_cap)
                    clock.advance(60.0)
                    eng._record_gateway_outcome(ADAPTER, MODEL_A, ok=False, failure_kind="wall_cap", readonly=True)

                    round_durations: list[float] = []
                    valid_verdicts = 0
                    accepted_verdicts = 0
                    candidate_exhausted_rounds = 0
                    verdict_missions_with_verdict: set[str] = set()
                    no_verdict_missions = 0

                    # 6 verification rounds across web_m1 and web_m2 spaced after the 900s wall_cap expiry
                    # (t=1020, 1260, 2100 with another overlapping wall_cap, 3060, 3300, 4200)
                    schedule = [
                        (0, 1, 960.0, False),
                        (0, 2, 240.0, True),
                        (0, 3, 960.0, False),
                        (1, 1, 240.0, True),
                        (1, 2, 960.0, False),
                        (1, 3, 240.0, False),
                    ]
                    for m_idx, iter_no, delta_s, overlapping_wall_cap in schedule:
                        clock.advance(delta_s)
                        if overlapping_wall_cap:
                            eng._record_gateway_outcome(ADAPTER, MODEL_A, ok=False, failure_kind="wall_cap", readonly=True)
                        m_obj, c_obj = missions[m_idx]
                        t0 = clock.mono
                        res = eng._invoke_agent_role(
                            mission=m_obj,
                            agent=c_obj,
                            prompt="Verify UX parity",
                            stage=f"Verify round {iter_no}",
                            readonly=True,
                            requires_local_tools=True,
                            max_wall_seconds=540,
                            iteration_number=iter_no,
                        )
                        round_durations.append(clock.mono - t0)
                        if res.get("quota_exhausted_all"):
                            candidate_exhausted_rounds += 1
                        parsed = res.get("parsed")
                        if res.get("ok") and mission_pacing.valid_scores(parsed):
                            valid_verdicts += 1
                            verdict_missions_with_verdict.add(m_obj["id"])
                            if not (parsed.get("blocking_defects") or []) and float(parsed["functional_parity_pct"]) >= 99.0 and float(parsed["ux_parity_pct"]) >= 99.0:
                                accepted_verdicts += 1

                    # Separate no-verdict mission window: cool all remaining candidates and verify clean handling
                    with db.transaction() as conn:
                        counted_write(conn, KEY_B, reason="wall_cap", failure_kind="wall_cap", expires_at=clock.add_seconds_iso(900.0), trips=1)
                        counted_write(conn, ("gateway", "codex_local", ""), reason=AUTH_ERR, failure_kind=AUTH_ERR, expires_at=clock.add_seconds_iso(1800.0), trips=1)
                    m3, c3 = missions[2]
                    res3 = eng._invoke_agent_role(
                        mission=m3,
                        agent=c3,
                        prompt="Verify UX parity",
                        stage="Verify exhausted",
                        readonly=True,
                        requires_local_tools=True,
                        max_wall_seconds=540,
                        iteration_number=1,
                    )
                    if res3.get("quota_exhausted_all"):
                        candidate_exhausted_rounds += 1
                    if not (res3.get("ok") and mission_pacing.valid_scores(res3.get("parsed"))):
                        no_verdict_missions += 1

                    with db.connection() as conn:
                        failover_events = int(
                            conn.execute("SELECT COUNT(*) FROM mission_events WHERE event_type = 'model_failover'").fetchone()[0]
                        )

                total_verdict_missions = 2
                total_rounds = len(schedule) + 1
                return {
                    "failover_events": failover_events,
                    "failovers_per_valid_verdict": round(failover_events / max(1, valid_verdicts), 4),
                    "valid_verdicts": valid_verdicts,
                    "mission_verdict_rate": round(len(verdict_missions_with_verdict) / total_verdict_missions, 4),
                    "acceptance_rate": round(accepted_verdicts / max(1, valid_verdicts), 4),
                    "completion_p50_s": _percentile(round_durations, 50),
                    "completion_p95_s": _percentile(round_durations, 95),
                    "candidate_exhausted_rate": round(candidate_exhausted_rounds / total_rounds, 4),
                    "no_verdict_missions": no_verdict_missions,
                    "avoidable_retries": stats["avoidable_retries"],
                    "provider_requests": stats["provider_requests"],
                    "tokens_total": stats["tokens_total"],
                    "db_cooldown_writes": stats["db_cooldown_writes"],
                }
            finally:
                db.close_all_connections()

    def test_09_counterfactual_fake_clock_replay_reduces_avoidable_failovers(self) -> None:
        base = self._run_counterfactual_replay(use_pre_fix=True)
        cand = self._run_counterfactual_replay(use_pre_fix=False)

        self.assertGreater(base["failover_events"], 0)
        self.assertEqual(cand["failover_events"], 0)
        self.assertLess(cand["failovers_per_valid_verdict"], base["failovers_per_valid_verdict"])
        self.assertLess(cand["avoidable_retries"], base["avoidable_retries"])
        self.assertLess(cand["provider_requests"], base["provider_requests"])
        self.assertLess(cand["tokens_total"], base["tokens_total"])
        self.assertLess(cand["db_cooldown_writes"], base["db_cooldown_writes"])
        self.assertLess(cand["completion_p95_s"], base["completion_p95_s"])
        self.assertEqual(cand["valid_verdicts"], base["valid_verdicts"])
        self.assertEqual(cand["mission_verdict_rate"], base["mission_verdict_rate"])
        self.assertEqual(cand["acceptance_rate"], base["acceptance_rate"])
        self.assertEqual(cand["candidate_exhausted_rate"], base["candidate_exhausted_rate"])
        self.assertEqual(cand["no_verdict_missions"], base["no_verdict_missions"])

        metrics = {
            "baseline.failover_events": base["failover_events"],
            "candidate.failover_events": cand["failover_events"],
            "baseline.failovers_per_valid_verdict": base["failovers_per_valid_verdict"],
            "candidate.failovers_per_valid_verdict": cand["failovers_per_valid_verdict"],
            "baseline.avoidable_retries": base["avoidable_retries"],
            "candidate.avoidable_retries": cand["avoidable_retries"],
            "baseline.provider_requests": base["provider_requests"],
            "candidate.provider_requests": cand["provider_requests"],
            "baseline.tokens_total": base["tokens_total"],
            "candidate.tokens_total": cand["tokens_total"],
            "baseline.db_cooldown_writes": base["db_cooldown_writes"],
            "candidate.db_cooldown_writes": cand["db_cooldown_writes"],
            "baseline.completion_p50_s": base["completion_p50_s"],
            "candidate.completion_p50_s": cand["completion_p50_s"],
            "baseline.completion_p95_s": base["completion_p95_s"],
            "candidate.completion_p95_s": cand["completion_p95_s"],
            "baseline.valid_verdicts": base["valid_verdicts"],
            "candidate.valid_verdicts": cand["valid_verdicts"],
            "baseline.mission_verdict_rate": base["mission_verdict_rate"],
            "candidate.mission_verdict_rate": cand["mission_verdict_rate"],
            "baseline.acceptance_rate": base["acceptance_rate"],
            "candidate.acceptance_rate": cand["acceptance_rate"],
            "baseline.candidate_exhausted_rate": base["candidate_exhausted_rate"],
            "candidate.candidate_exhausted_rate": cand["candidate_exhausted_rate"],
            "baseline.no_verdict_missions": base["no_verdict_missions"],
            "candidate.no_verdict_missions": cand["no_verdict_missions"],
            "replay.verdicts_equal": cand["valid_verdicts"] == base["valid_verdicts"],
            "replay.acceptance_equal": cand["acceptance_rate"] == base["acceptance_rate"],
            "replay.retries_reduced": cand["avoidable_retries"] < base["avoidable_retries"],
            "replay.p95_improved": cand["completion_p95_s"] < base["completion_p95_s"],
        }
        print("KAIZEN_METRICS " + json.dumps(metrics, sort_keys=True))


if __name__ == "__main__":
    unittest.main()
