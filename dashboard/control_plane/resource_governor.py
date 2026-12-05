"""Dynamic Host Resource Governor & Daily Telemetry Rollup (AC-04 — v4.0.1).

Probes real macOS host telemetry using zero-dependency stdlib tools:
  - Available RAM (vm_stat) & memory pressure
  - Swap used (sysctl vm.swapusage)
  - 1-minute CPU load (os.getloadavg)
  - Heavy concurrent workloads (Chrome automation, Playwright, Docker, FFmpeg)
  - WD_BLACK free disk space (via StorageGuard)

Computes dynamic concurrency (`normal=2`, `warn=1`, `critical=0` by default;
configurable via thresholds) and persists snapshots + daily aggregates in SQLite.
"""

from __future__ import annotations

import os
import re
import secrets
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator

from .contracts import ConcurrencyLimitError, utc_now_iso
from .db import ControlPlaneDB
from .storage_guard import StorageGuard


@dataclass
class GovernorThresholds:
    normal_max_runs: int = 2
    warn_max_runs: int = 1
    critical_max_runs: int = 0
    warn_available_ram_mb: int = 4096
    critical_available_ram_mb: int = 1536
    warn_swap_mb: int = 4096
    critical_swap_mb: int = 8192
    warn_cpu_load_1m: float = 8.0
    critical_cpu_load_1m: float = 14.0
    critical_disk_free_gb: float = 10.0


def _probe_macos_memory() -> tuple[int | None, int | None]:
    """Return (available_ram_mb, swap_used_mb) on macOS."""
    avail_mb: int | None = None
    swap_mb: int | None = None
    try:
        res = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=2)
        text = res.stdout or ""
        m_ps = re.search(r"page size of (\d+) bytes", text)
        page_size = int(m_ps.group(1)) if m_ps else 16384
        counts: dict[str, int] = {}
        for line in text.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                digits = re.sub(r"[^\d]", "", v)
                if digits:
                    counts[k.strip().lower()] = int(digits)
        free_pages = (
            counts.get("pages free", 0)
            + counts.get("pages inactive", 0)
            + counts.get("pages speculative", 0)
        )
        if free_pages > 0:
            avail_mb = int((free_pages * page_size) / (1024 * 1024))
    except Exception:
        pass

    try:
        res2 = subprocess.run(
            ["sysctl", "-n", "vm.swapusage"], capture_output=True, text=True, timeout=2
        )
        m_used = re.search(r"used\s*=\s*([0-9.]+)([MG])", res2.stdout or "")
        if m_used:
            val = float(m_used.group(1))
            unit = m_used.group(2)
            swap_mb = int(val * 1024) if unit == "G" else int(val)
    except Exception:
        pass

    return avail_mb, swap_mb


def _probe_heavy_workloads() -> list[str]:
    """Detect concurrent heavy workloads that compete for the 24GB unified RAM ceiling."""
    found: set[str] = set()
    try:
        res = subprocess.run(["ps", "-axo", "args="], capture_output=True, text=True, timeout=2)
        for line in (res.stdout or "").splitlines():
            low = line.lower()
            if "chrome-profiles" in low or "--remote-debugging-port" in low:
                found.add("chrome-automation")
            if "playwright" in low and ("chromium" in low or "webkit" in low or "firefox" in low):
                found.add("playwright")
            if "docker build" in low or "buildkitd" in low:
                found.add("docker-build")
            if re.search(r"(?:^|/|\s)ffmpeg(?:\s|$)", low):
                found.add("ffmpeg")
    except Exception:
        pass
    return sorted(found)


def default_host_probe(storage_guard: StorageGuard) -> dict[str, Any]:
    avail_mb, swap_mb = _probe_macos_memory()
    try:
        cpu_1m = round(os.getloadavg()[0], 2)
    except OSError:
        cpu_1m = None
    heavy = _probe_heavy_workloads()
    disk_free_gb: float | None = None
    try:
        ident = storage_guard.assert_volume_identity(require_writable=False)
        disk_free_gb = ident.free_gb
    except Exception:
        disk_free_gb = 0.0

    return {
        "ram_available_mb": avail_mb,
        "swap_used_mb": swap_mb,
        "cpu_load_1m": cpu_1m,
        "wd_black_free_gb": disk_free_gb,
        "heavy_workloads": heavy,
    }


class ResourceGovernor:
    """Computes dynamic concurrency admission & records telemetry snapshots/daily aggregates."""

    def __init__(
        self,
        db: ControlPlaneDB,
        storage_guard: StorageGuard,
        *,
        thresholds: GovernorThresholds | None = None,
        host_probe: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.db = db
        self.guard = storage_guard
        self.thresholds = thresholds or GovernorThresholds()
        self._probe = host_probe or (lambda: default_host_probe(self.guard))
        self._slot_lock = threading.Lock()
        self._active_leases: dict[str, dict[str, Any]] = {}
        self._external_active_provider: Callable[[], set[str] | list[str] | int] | None = None

    def set_external_active_provider(
        self,
        provider: Callable[[], set[str] | list[str] | int] | None,
    ) -> None:
        """Register a provider returning active external run IDs (e.g. SQLite runs) for unified counting."""
        with self._slot_lock:
            self._external_active_provider = provider

    def _external_active_ids_unlocked(self) -> tuple[set[str], int]:
        provider = self._external_active_provider
        if provider is None:
            return set(), 0
        try:
            raw = provider()
            if isinstance(raw, int):
                return set(), max(0, raw)
            if isinstance(raw, (set, list, tuple)):
                return {str(x) for x in raw if x}, 0
        except Exception:
            pass
        return set(), 0

    def _count_active_locked(self, *, ext_ids: set[str] | None = None, ext_extra_count: int = 0) -> int:
        leased_owners = {str(v.get("owner_id") or k) for k, v in self._active_leases.items()}
        unleased_ext = 0
        if ext_ids:
            for eid in ext_ids:
                if eid not in leased_owners and f"cp_run:{eid}" not in self._active_leases:
                    unleased_ext += 1
        return len(self._active_leases) + unleased_ext + max(0, ext_extra_count)

    def active_slot_count(self) -> int:
        ext_ids, ext_extra = self._external_active_ids_unlocked()
        with self._slot_lock:
            return self._count_active_locked(ext_ids=ext_ids, ext_extra_count=ext_extra)

    def list_active_slots(self) -> list[dict[str, Any]]:
        now_m = time.monotonic()
        with self._slot_lock:
            out: list[dict[str, Any]] = []
            for lid, info in self._active_leases.items():
                out.append({
                    "lease_id": lid,
                    "kind": info["kind"],
                    "owner_id": info["owner_id"],
                    "acquired_at": info["acquired_at"],
                    "elapsed_ms": max(0, int((now_m - info["acquired_mono"]) * 1000)),
                })
            return out

    def available_slots(self, *, persist: bool = False) -> tuple[int, dict[str, Any]]:
        """Return `(free_slots, governor_evaluation)` considering ALL leased & active runs."""
        cur_active = self.active_slot_count()
        gov = self.evaluate(active_agent_runs=cur_active, persist=persist)
        admitted = int(gov["admitted_concurrency"])
        return max(0, admitted - cur_active), gov

    def try_acquire_slot(
        self,
        kind: str,
        owner_id: str = "",
        *,
        persist: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Atomically acquire 1 execution slot across chat, planning, CLI, and Control Plane runs."""
        clean_kind = str(kind or "worker").strip() or "worker"
        clean_owner = str(owner_id or "").strip() or f"anon-{secrets.token_hex(4)}"
        lease_id = f"{clean_kind}:{clean_owner}"

        # Probe host outside _slot_lock (and query external SQLite active IDs outside lock)
        ext_ids, ext_extra = self._external_active_ids_unlocked()
        with self._slot_lock:
            pre_active = self._count_active_locked(ext_ids=ext_ids, ext_extra_count=ext_extra)
        gov = self.evaluate(active_agent_runs=pre_active, persist=persist)
        admitted = int(gov["admitted_concurrency"])
        level = str(gov.get("ram_pressure_level") or "normal")
        reasons = list(gov.get("reasons") or [])

        # Re-read external IDs once before atomic check-and-insert under _slot_lock
        ext_ids2, ext_extra2 = self._external_active_ids_unlocked()
        with self._slot_lock:
            if lease_id in self._active_leases:
                cur_active = self._count_active_locked(ext_ids=ext_ids2, ext_extra_count=ext_extra2)
                return {
                    "lease_id": lease_id,
                    "kind": clean_kind,
                    "owner_id": clean_owner,
                    "admitted_slots": admitted,
                    "active_slots": cur_active,
                    "governor": gov,
                }
            # Exclude this owner's own SQLite row if RunManager is acquiring for a run already being claimed
            ext_filtered = {x for x in ext_ids2 if x != clean_owner}
            cur_active = self._count_active_locked(ext_ids=ext_filtered, ext_extra_count=ext_extra2)
            if cur_active >= admitted:
                reason_hint = f" ({'; '.join(reasons)})" if reasons else ""
                msg = (
                    f"Hệ thống đang chịu tải cao ({level}, 0/{admitted} slot khả dụng){reason_hint}. Vui lòng thử lại sau."
                    if admitted <= 0
                    else f"Đã đạt giới hạn chạy đồng thời ({cur_active}/{admitted} slots đang bận, mức {level}){reason_hint}. Vui lòng chờ tác vụ khác hoàn tất."
                )
                raise ConcurrencyLimitError(
                    msg,
                    admitted_slots=admitted,
                    active_slots=cur_active,
                    pressure_level=level,
                    reasons=reasons,
                    kind=clean_kind,
                )
            self._active_leases[lease_id] = {
                "lease_id": lease_id,
                "kind": clean_kind,
                "owner_id": clean_owner,
                "acquired_at": utc_now_iso(),
                "acquired_mono": time.monotonic(),
                "metadata": dict(metadata or {}),
            }
            new_active = cur_active + 1
            return {
                "lease_id": lease_id,
                "kind": clean_kind,
                "owner_id": clean_owner,
                "admitted_slots": admitted,
                "active_slots": new_active,
                "governor": gov,
            }

    def release_slot(self, lease_id: str) -> bool:
        with self._slot_lock:
            return self._active_leases.pop(lease_id, None) is not None

    @contextmanager
    def slot_context(
        self,
        kind: str,
        owner_id: str = "",
        *,
        persist: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        lease = self.try_acquire_slot(kind, owner_id, persist=persist, metadata=metadata)
        try:
            yield lease
        finally:
            self.release_slot(lease["lease_id"])

    def evaluate(self, *, active_agent_runs: int = 0, persist: bool = True) -> dict[str, Any]:
        sample = self._probe()
        t = self.thresholds

        ram_mb = sample.get("ram_available_mb")
        swap_mb = sample.get("swap_used_mb")
        cpu_1m = sample.get("cpu_load_1m")
        disk_gb = sample.get("wd_black_free_gb")
        heavy = list(sample.get("heavy_workloads") or [])

        level = "normal"
        reasons: list[str] = []

        if disk_gb is not None and disk_gb < t.critical_disk_free_gb:
            level = "critical"
            reasons.append(f"WD_BLACK free {disk_gb:.1f}GB < {t.critical_disk_free_gb}GB")
        if ram_mb is not None and ram_mb < t.critical_available_ram_mb:
            level = "critical"
            reasons.append(f"Available RAM {ram_mb}MB < {t.critical_available_ram_mb}MB")
        if swap_mb is not None and swap_mb >= t.critical_swap_mb:
            level = "critical"
            reasons.append(f"Swap {swap_mb}MB >= {t.critical_swap_mb}MB")
        if cpu_1m is not None and cpu_1m >= t.critical_cpu_load_1m:
            level = "critical"
            reasons.append(f"CPU load {cpu_1m} >= {t.critical_cpu_load_1m}")

        if level != "critical":
            if ram_mb is not None and ram_mb < t.warn_available_ram_mb:
                level = "warn"
                reasons.append(f"Available RAM {ram_mb}MB < {t.warn_available_ram_mb}MB")
            if swap_mb is not None and swap_mb >= t.warn_swap_mb:
                level = "warn"
                reasons.append(f"Swap {swap_mb}MB >= {t.warn_swap_mb}MB")
            if cpu_1m is not None and cpu_1m >= t.warn_cpu_load_1m:
                level = "warn"
                reasons.append(f"CPU load {cpu_1m} >= {t.warn_cpu_load_1m}")
            if heavy:
                level = "warn"
                reasons.append(f"Heavy workloads active: {', '.join(heavy)}")

        admitted = (
            t.critical_max_runs
            if level == "critical"
            else t.warn_max_runs
            if level == "warn"
            else t.normal_max_runs
        )

        if persist:
            try:
                self.db.record_resource_snapshot(
                    ram_available_mb=ram_mb,
                    ram_pressure_level=level,
                    swap_used_mb=swap_mb,
                    cpu_load_1m=cpu_1m,
                    wd_black_free_gb=disk_gb,
                    active_agent_runs=active_agent_runs,
                    heavy_workloads=heavy,
                    admitted_concurrency=admitted,
                )
            except Exception:
                pass

        active_slots = max(int(active_agent_runs), self.active_slot_count())
        return {
            "ram_available_mb": ram_mb,
            "ram_pressure_level": level,
            "swap_used_mb": swap_mb,
            "cpu_load_1m": cpu_1m,
            "wd_black_free_gb": disk_gb,
            "active_agent_runs": active_agent_runs,
            "active_slots": active_slots,
            "active_slot_leases": self.list_active_slots(),
            "heavy_workloads": heavy,
            "admitted_concurrency": admitted,
            "reasons": reasons,
        }
