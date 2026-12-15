"""Shared contracts, enums, errors, and utilities across the 4 Control Plane layers."""

from __future__ import annotations

import re
import secrets
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Protocol


MISSION_ITERATION_BATCH = 100


class ExecutionStatus(str, Enum):
    QUEUED = "queued"
    CLAIMED = "claimed"
    STARTING = "starting"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    INTERRUPTED = "interrupted"


TERMINAL_EXECUTION_STATUSES: frozenset[str] = frozenset({
    ExecutionStatus.SUCCEEDED.value,
    ExecutionStatus.FAILED.value,
    ExecutionStatus.CANCELLED.value,
    ExecutionStatus.TIMED_OUT.value,
    ExecutionStatus.INTERRUPTED.value,
})

VALID_EXECUTION_TRANSITIONS: dict[str, frozenset[str]] = {
    ExecutionStatus.QUEUED.value: frozenset({
        ExecutionStatus.CLAIMED.value,
        ExecutionStatus.FAILED.value,
        ExecutionStatus.CANCELLED.value,
        ExecutionStatus.INTERRUPTED.value,
    }),
    ExecutionStatus.CLAIMED.value: frozenset({
        ExecutionStatus.STARTING.value,
        ExecutionStatus.FAILED.value,
        ExecutionStatus.CANCELLED.value,
        ExecutionStatus.INTERRUPTED.value,
    }),
    ExecutionStatus.STARTING.value: frozenset({
        ExecutionStatus.RUNNING.value,
        ExecutionStatus.FAILED.value,
        ExecutionStatus.CANCELLED.value,
        ExecutionStatus.INTERRUPTED.value,
    }),
    ExecutionStatus.RUNNING.value: frozenset({
        ExecutionStatus.SUCCEEDED.value,
        ExecutionStatus.FAILED.value,
        ExecutionStatus.CANCELLED.value,
        ExecutionStatus.TIMED_OUT.value,
        ExecutionStatus.INTERRUPTED.value,
    }),
}


class VerificationStatus(str, Enum):
    NOT_RUN = "not_run"
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"


class ApprovalStatus(str, Enum):
    NOT_REQUIRED = "not_required"
    PENDING = "pending"
    AUTO_APPROVED = "auto_approved"
    APPROVED = "approved"
    CHANGES_REQUESTED = "changes_requested"
    REJECTED = "rejected"
    DISCARDED = "discarded"


class IntegrationStatus(str, Enum):
    NOT_STARTED = "not_started"
    NOT_APPLICABLE = "not_applicable"
    MERGED = "merged"
    EXPORTED = "exported"
    FAILED = "failed"


class WorkItemStatus(str, Enum):
    TODO = "todo"
    IN_PROGRESS = "in_progress"
    AWAITING_APPROVAL = "awaiting_approval"
    BLOCKED = "blocked"
    DONE = "done"
    CANCELLED = "cancelled"


class ExecutionProfile(str, Enum):
    REVIEW = "review"
    FIX = "fix"
    BUILD = "build"
    INVESTIGATE = "investigate"


class LockMode(str, Enum):
    SHARED_READ = "shared_read"
    EXCLUSIVE_WRITE = "exclusive_write"


class DiskHeadroomMode(str, Enum):
    NEW_RUN = "new_run"
    FINALIZE_OR_CLEANUP = "finalize_or_cleanup"


class StorageGuardError(RuntimeError):
    """Base error raised when WD_BLACK storage invariants fail."""


class VolumeIdentityError(StorageGuardError):
    """Raised when WD_BLACK mountpoint, UUID, st_dev, or APFS casing cannot be verified."""


class DiskSpaceError(StorageGuardError):
    """Raised when WD_BLACK free space falls below the required threshold for the operation."""


class LockConflictError(RuntimeError):
    """Raised when a feature-level or work-item execution lock cannot be acquired."""


class InvalidStateTransitionError(RuntimeError):
    """Raised on an illegal run or work-item state transition."""


class ApprovalStaleError(RuntimeError):
    """Raised when worktree diff_hash changed after verification/approval (AC-22)."""


class DirtyRepoError(RuntimeError):
    """Raised when fail-safe merge detects uncommitted changes in live main repo."""


class MergeConflictError(RuntimeError):
    """Raised when git merge hits a conflict and is safely aborted."""


class SandboxGateError(PermissionError):
    """Raised when unattended proactive repair is blocked by AC-26 Sandbox Gate."""


class BudgetExceededError(RuntimeError):
    """Raised when project daily token or cost budget is exceeded."""


class CycleDetectedError(ValueError):
    """Raised when adding a work_item_dependencies edge would create a cycle."""


class ConcurrencyLimitError(RuntimeError):
    """Raised when ResourceGovernor has no available execution slots (backpressure 429/503)."""

    def __init__(
        self,
        message: str,
        *,
        admitted_slots: int = 0,
        active_slots: int = 0,
        pressure_level: str = "normal",
        reasons: list[str] | None = None,
        retry_after_seconds: int | None = None,
        kind: str = "",
    ) -> None:
        super().__init__(message)
        self.admitted_slots = max(0, int(admitted_slots))
        self.active_slots = max(0, int(active_slots))
        self.pressure_level = str(pressure_level or "normal")
        self.reasons = list(reasons or [])
        self.kind = str(kind or "")
        self.http_status = 503 if (self.pressure_level == "critical" or self.admitted_slots <= 0) else 429
        self.retry_after_seconds = (
            int(retry_after_seconds)
            if retry_after_seconds is not None
            else (15 if self.http_status == 503 else 5)
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": False,
            "error": str(self),
            "backpressure": True,
            "kind": self.kind,
            "admitted_slots": self.admitted_slots,
            "active_slots": self.active_slots,
            "pressure_level": self.pressure_level,
            "reasons": list(self.reasons),
            "retry_after_seconds": self.retry_after_seconds,
        }


@dataclass(frozen=True)
class VolumeIdentity:
    volume_root: str
    volume_name: str
    volume_uuid: str
    filesystem_personality: str
    st_dev: int
    total_bytes: int
    free_bytes: int

    @property
    def free_gb(self) -> float:
        return round(self.free_bytes / 1_000_000_000, 2)

    @property
    def free_gib(self) -> float:
        return round(self.free_bytes / (1024 ** 3), 2)


_CURSOR_RE = re.compile(r"^db:(\d+)\|out:(\d+)\|err:(\d+)$")


@dataclass(frozen=True)
class CompositeCursor:
    """Composite SSE Last-Event-ID across SQLite run_events, stdout.log, and stderr.log."""

    db: int = 0
    out: int = 0
    err: int = 0

    def format(self) -> str:
        return f"db:{self.db}|out:{self.out}|err:{self.err}"

    def to_dict(self) -> dict[str, int]:
        return {"db": self.db, "out": self.out, "err": self.err}

    @classmethod
    def parse(cls, raw: str | None) -> "CompositeCursor":
        if not raw:
            return cls(0, 0, 0)
        m = _CURSOR_RE.match(raw.strip())
        if not m:
            raise ValueError(f"Invalid composite SSE cursor: {raw!r}")
        return cls(db=int(m.group(1)), out=int(m.group(2)), err=int(m.group(3)))


class ExecutionSandbox(Protocol):
    """Interface boundary for Phase 1 minimal filesystem sandbox & Phase 3+ full sandbox."""

    def wrap_command(
        self,
        cmd: list[str],
        *,
        profile_path: Any,
    ) -> list[str]: ...


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def new_id(prefix: str) -> str:
    return f"{prefix}_{int(time.time() * 1000)}_{secrets.token_hex(4)}"


SYNTHETIC_SESSION_PREFIXES: tuple[str, ...] = ("sess_", "plan_")


def is_real_cli_session_id(session_id: str | None) -> bool:
    """Return True iff `session_id` looks like a real external CLI session ID
    (non-empty and not a SoftwareFactory synthetic placeholder like `sess_*` or `plan_*`)."""
    sid = str(session_id or "").strip()
    return bool(sid) and not sid.startswith(SYNTHETIC_SESSION_PREFIXES)


_BOOT_ID_CACHE: str | None = None


def get_host_boot_id() -> str:
    """Return stable host boot timestamp (seconds since epoch) via macOS KERN_BOOTTIME."""
    global _BOOT_ID_CACHE
    if _BOOT_ID_CACHE is not None:
        return _BOOT_ID_CACHE
    try:
        import ctypes
        import struct

        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        mib = (ctypes.c_int * 2)(1, 21)  # CTL_KERN=1, KERN_BOOTTIME=21
        buf = ctypes.create_string_buffer(16)
        size = ctypes.c_size_t(16)
        if libc.sysctl(mib, 2, buf, ctypes.byref(size), None, 0) == 0 and size.value >= 8:
            sec = struct.unpack("<q", buf.raw[:8])[0]
            _BOOT_ID_CACHE = str(sec)
            return _BOOT_ID_CACHE
    except Exception:
        pass
    try:
        res = subprocess.run(
            ["sysctl", "-n", "kern.boottime"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        m = re.search(r"sec\s*=\s*(\d+)", res.stdout or "")
        if m:
            _BOOT_ID_CACHE = m.group(1)
            return _BOOT_ID_CACHE
    except Exception:
        pass
    return "unknown"
