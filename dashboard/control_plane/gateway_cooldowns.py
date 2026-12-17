"""Shared SQLite cooldown state. A successful call can clear only the revision it observed."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from typing import NamedTuple
from uuid import uuid4

from .contracts import utc_now_iso
from .db import ControlPlaneDB

_QUOTA_ERROR_TOKENS = (
    "quota",
    "rate limit",
    "rate_limit",
    "too many requests",
    "insufficient_quota",
    "resource_exhausted",
    "usage limit",
    "limit reached",
    "exhausted",
    "credit",
    "billing",
    "overloaded",
    "capacity",
    "service unavailable",
)
_QUOTA_STATUS_RE = re.compile(r"(?:http|status|error|code|failed)[^\n]{0,20}\b(?:429|503|529)\b|\b429\s+too\s+many", re.I)


def is_quota_error(message: str) -> bool:
    low = message.lower()
    return any(t in low for t in _QUOTA_ERROR_TOKENS) or bool(_QUOTA_STATUS_RE.search(low))


def iso_seconds_remaining(expires_at: str | None, *, now: datetime | None = None) -> float:
    raw = str(expires_at or "").strip()
    if not raw:
        return 0.0
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (dt - (now or datetime.now(timezone.utc))).total_seconds()
    except ValueError:
        return 0.0


class GatewayCooldown(NamedTuple):
    reason: str
    expires_at: str
    updated_at: str
    trip_count: int
    failure_kind: str
    revision: str

    @property
    def remaining(self) -> float:
        return iso_seconds_remaining(self.expires_at)


CooldownKey = tuple[str, str, str]  # scope, adapter, model
_COLUMNS = "reason, expires_at, updated_at, trip_count, failure_kind, revision"
_QUOTA_FAILURE_KIND = "quota_exhausted"
_WALL_CAP_FAILURE_KINDS = frozenset({"wall_cap", "slow_wall_cap"})
_MODEL_TRANSIENT_FAILURE_KINDS = _WALL_CAP_FAILURE_KINDS | frozenset({"timeout"})


def _is_quota_row(row: GatewayCooldown | None) -> bool:
    """Recognize active quota rows, including legacy rows written before migration 025."""
    if row is None:
        return False
    return row.failure_kind == _QUOTA_FAILURE_KIND or (not row.failure_kind and is_quota_error(row.reason))


def _get(conn: sqlite3.Connection, key: CooldownKey) -> GatewayCooldown | None:
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM gateway_cooldowns WHERE scope=? AND adapter_id=? AND model_id=?", key,
    ).fetchone()
    return GatewayCooldown(*row) if row else None


def observe_gateway(db: ControlPlaneDB | None, adapter_id: str) -> GatewayCooldown | None:
    """Read even an expired revision so a successful retry can retire it."""
    if db is None or not adapter_id:
        return None
    with db.connection() as conn:
        return _get(conn, ("gateway", adapter_id, ""))


def read_gateway_cooldown(
    db: ControlPlaneDB | None, adapter_id: str, *, include_expired: bool = False,
) -> GatewayCooldown | None:
    try:
        row = observe_gateway(db, str(adapter_id or "").strip())
        return row if row and (include_expired or row.remaining > 1.0) else None
    except Exception:
        return None


def read_cooldowns(db: ControlPlaneDB) -> dict[CooldownKey, GatewayCooldown]:
    """One snapshot per routing decision. Never interpret a failed read as an empty table."""
    with db.connection() as conn:
        rows = conn.execute(f"SELECT scope, adapter_id, model_id, {_COLUMNS} FROM gateway_cooldowns").fetchall()
    return {tuple(row[:3]): GatewayCooldown(*row[3:]) for row in rows}


def write_cooldown(
    conn: sqlite3.Connection, key: CooldownKey, *, reason: str, failure_kind: str,
    expires_at: str, trips: int = 1,
) -> GatewayCooldown:
    """Read and merge inside the caller's BEGIN IMMEDIATE transaction.

    Precedence within the single-row-per-key schema: an active `quota_exhausted`
    row (including legacy pre-migration-025 rows) is preserved intact against
    transient execution failures (`wall_cap`, `slow_wall_cap`, and model-scoped
    `timeout`), keeping its original quota expiry and trip count so transient
    bursts neither shorten the quota window nor fabricate an extended quota lock,
    while preserving the gateway-scope contract for non-quota gateway failures.
    """
    if not conn.in_transaction:
        raise RuntimeError("Cooldown updates require a write transaction")
    is_transient_preserve = (
        failure_kind in _WALL_CAP_FAILURE_KINDS
        or (key[0] == "model" and failure_kind in _MODEL_TRANSIENT_FAILURE_KINDS)
    )
    if failure_kind == _QUOTA_FAILURE_KIND or is_transient_preserve:
        old = _get(conn, key)
        # Rows written before migration 025 only have a human-readable reason.
        now = datetime.now(timezone.utc)
        remaining = iso_seconds_remaining(old.expires_at, now=now) if old else 0.0
        if old and remaining > 1 and _is_quota_row(old):
            if failure_kind == _QUOTA_FAILURE_KIND:
                trips = max(old.trip_count, trips)
                if remaining > iso_seconds_remaining(expires_at, now=now):
                    expires_at, reason = old.expires_at, old.reason
            else:
                failure_kind = _QUOTA_FAILURE_KIND
                expires_at, reason = old.expires_at, old.reason
                trips = old.trip_count
    row = GatewayCooldown(reason, expires_at, utc_now_iso(), max(1, trips), failure_kind, uuid4().hex)
    conn.execute(
        f"""INSERT INTO gateway_cooldowns (scope, adapter_id, model_id, {_COLUMNS})
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(scope, adapter_id, model_id) DO UPDATE SET
                reason=excluded.reason, expires_at=excluded.expires_at, updated_at=excluded.updated_at,
                trip_count=excluded.trip_count, failure_kind=excluded.failure_kind, revision=excluded.revision""",
        (*key, *row),
    )
    return row


def clear_observed(conn: sqlite3.Connection, key: CooldownKey, observed: GatewayCooldown) -> bool:
    cursor = conn.execute(
        """DELETE FROM gateway_cooldowns WHERE scope=? AND adapter_id=? AND model_id=?
           AND revision=? AND updated_at=? AND expires_at=?""",
        (*key, observed.revision, observed.updated_at, observed.expires_at),
    )
    return cursor.rowcount == 1


def save_gateway(
    db: ControlPlaneDB | None, adapter_id: str, *, reason: str, failure_kind: str, expires_at: str,
) -> GatewayCooldown | None:
    if db is None or not adapter_id:
        return None
    try:
        with db.transaction() as conn:
            return write_cooldown(
                conn, ("gateway", adapter_id, ""), reason=reason[:120], failure_kind=failure_kind, expires_at=expires_at,
            )
    except Exception:
        return None


def clear_gateway(db: ControlPlaneDB | None, adapter_id: str, observed: GatewayCooldown | None) -> bool:
    if db is None or observed is None:
        return False
    try:
        with db.transaction() as conn:
            return clear_observed(conn, ("gateway", adapter_id, ""), observed)
    except Exception:
        return False
