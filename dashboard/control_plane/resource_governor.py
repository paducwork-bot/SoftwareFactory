"""Dynamic Host Resource Governor & Daily Telemetry Rollup (AC-04 — v4.1.0).

Probes real macOS host telemetry using zero-dependency stdlib tools:
  - Available RAM (vm_stat) & memory pressure
  - Swap used (sysctl vm.swapusage)
  - 1-minute CPU load (os.getloadavg)
  - Heavy concurrent workloads (Chrome automation, Playwright, Docker, FFmpeg)
  - WD_BLACK & internal SSD free disk space (via StorageGuard / disk_usage)

Computes dynamic admission control based on physical available RAM (> 4 GB = uncapped):
  - Physical available RAM > 4 GB (4096 MB) with healthy WD_BLACK disk (>= 10 GB):
    `normal` — ALL tasks (interactive chat, planning, missions, background workers, Kaizen) run uncapped.
    macOS inactive swap and background Chrome automation are tracked as telemetry only and do NOT throttle.
  - Physical available RAM <= 4 GB (4096 MB) or WD_BLACK disk < 10 GB:
    `critical` — 0 new slots admitted across all tiers until headroom recovers.
  - RAM telemetry unavailable: conservative `warn` (background capped at 1).
Explicit `GovernorThresholds` overrides remain supported and backward-compatible.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator

from .contracts import ConcurrencyLimitError, utc_now_iso
from .db import ControlPlaneDB
from .storage_guard import StorageGuard


UNLIMITED_SLOT_BATCH = 64
DEFAULT_BACKGROUND_NORMAL_MAX_RUNS: int | None = None
DEFAULT_BACKGROUND_WARN_MAX_RUNS: int | None = None
DEFAULT_BACKGROUND_CRITICAL_MAX_RUNS = 0
DEFAULT_BACKGROUND_UNKNOWN_RAM_MAX_RUNS = 1

INTERACTIVE_SLOT_KINDS: frozenset[str] = frozenset({"chat", "chat_sync", "planning"})
PLANNING_EXTRA_SLOT_KINDS: frozenset[str] = frozenset({"planning_turn"})
BACKGROUND_SLOT_KINDS: frozenset[str] = frozenset({"cp_run", "cli_run", "cli_adapter", "worker", "kaizen"})


def classify_slot_kind(kind: str) -> str:
    """Classify a slot kind into 'interactive', 'planning_turn', or 'background'."""
    clean = str(kind or "worker").strip().lower() or "worker"
    if clean in INTERACTIVE_SLOT_KINDS:
        return "interactive"
    if clean in PLANNING_EXTRA_SLOT_KINDS:
        return "planning_turn"
    return "background"


@dataclass
class GovernorThresholds:
    # Optional explicit global cap across ALL kinds (None = use tiered defaults per kind).
    # Explicit integers supplied by callers/tests remain respected as hard global caps.
    normal_max_runs: int | None = None
    warn_max_runs: int | None = None
    critical_max_runs: int = 0
    # Tiered background quotas (None = inherit explicit global cap if set, otherwise uncapped when RAM > 4 GB).
    background_normal_max_runs: int | None = None
    background_warn_max_runs: int | None = None
    background_critical_max_runs: int | None = None
    background_unknown_ram_max_runs: int = DEFAULT_BACKGROUND_UNKNOWN_RAM_MAX_RUNS
    # Host telemetry thresholds: physical RAM > 4 GB (4096 MB) runs ALL tasks uncapped;
    # <= 4 GB physical RAM or < 10 GB WD_BLACK disk blocks new tasks (`critical`).
    # macOS inactive swap & background Chrome are tracked as telemetry only unless explicitly overridden.
    warn_available_ram_mb: int = 4096
    critical_available_ram_mb: int = 4096
    warn_swap_mb: int | None = None
    critical_swap_mb: int | None = None
    warn_cpu_load_1m: float | None = None
    critical_cpu_load_1m: float | None = None
    warn_disk_free_gb: float = 200.0
    critical_disk_free_gb: float = 10.0
    warn_internal_ssd_free_gb: float = 20.0
    throttle_on_heavy_workloads: bool = False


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


_HOST_PROBE_LOCK = threading.Lock()
_HOST_PROBE_CACHE: dict[int, tuple[float, dict[str, Any]]] = {}
_HOST_PROBE_TTL_SECONDS = 3.0


def default_host_probe(storage_guard: StorageGuard) -> dict[str, Any]:
    now = time.monotonic()
    gkey = id(storage_guard)
    with _HOST_PROBE_LOCK:
        hit = _HOST_PROBE_CACHE.get(gkey)
        if hit and (now - hit[0]) < _HOST_PROBE_TTL_SECONDS:
            return dict(hit[1])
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
    internal_ssd_free_gb: float | None = None
    try:
        internal_ssd_free_gb = round(shutil.disk_usage("/").free / (1024 ** 3), 2)
    except OSError:
        internal_ssd_free_gb = None

    res = {
        "ram_available_mb": avail_mb,
        "swap_used_mb": swap_mb,
        "cpu_load_1m": cpu_1m,
        "wd_black_free_gb": disk_free_gb,
        "internal_ssd_free_gb": internal_ssd_free_gb,
        "heavy_workloads": heavy,
    }
    with _HOST_PROBE_LOCK:
        _HOST_PROBE_CACHE[gkey] = (time.monotonic(), res)
        if len(_HOST_PROBE_CACHE) > 16:
            _HOST_PROBE_CACHE.clear()
    return dict(res)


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

    def _count_slot_tiers_locked(
        self,
        *,
        ext_ids: set[str] | None = None,
        ext_extra_count: int = 0,
    ) -> dict[str, int]:
        leased_owners = {str(v.get("owner_id") or k) for k, v in self._active_leases.items()}
        interactive = 0
        planning_turn = 0
        background = 0
        for info in self._active_leases.values():
            cls = classify_slot_kind(str(info.get("kind") or "worker"))
            if cls == "interactive":
                interactive += 1
            elif cls == "planning_turn":
                planning_turn += 1
            else:
                background += 1
        unleased_ext = 0
        if ext_ids:
            for eid in ext_ids:
                if eid not in leased_owners and f"cp_run:{eid}" not in self._active_leases:
                    unleased_ext += 1
        ext_bg = unleased_ext + max(0, ext_extra_count)
        background += ext_bg
        total = interactive + planning_turn + background
        return {
            "total": total,
            "interactive": interactive,
            "planning_turn": planning_turn,
            "background": background,
        }

    def _count_active_locked(self, *, ext_ids: set[str] | None = None, ext_extra_count: int = 0) -> int:
        return self._count_slot_tiers_locked(ext_ids=ext_ids, ext_extra_count=ext_extra_count)["total"]

    def active_slot_counts(self) -> dict[str, int]:
        ext_ids, ext_extra = self._external_active_ids_unlocked()
        with self._slot_lock:
            return self._count_slot_tiers_locked(ext_ids=ext_ids, ext_extra_count=ext_extra)

    def active_slot_count(self) -> int:
        return self.active_slot_counts()["total"]

    def active_background_slot_count(self) -> int:
        return self.active_slot_counts()["background"]

    def list_active_slots(self) -> list[dict[str, Any]]:
        now_m = time.monotonic()
        with self._slot_lock:
            out: list[dict[str, Any]] = []
            for lid, info in self._active_leases.items():
                out.append({
                    "lease_id": lid,
                    "kind": info["kind"],
                    "tier": classify_slot_kind(info["kind"]),
                    "owner_id": info["owner_id"],
                    "acquired_at": info["acquired_at"],
                    "elapsed_ms": max(0, int((now_m - info["acquired_mono"]) * 1000)),
                })
            return out

    def _resolve_background_cap(self, level: str, *, ram_unavailable: bool) -> int | None:
        t = self.thresholds
        if level == "critical":
            if t.background_critical_max_runs is not None:
                return max(0, int(t.background_critical_max_runs))
            return max(0, int(t.critical_max_runs))
        if level == "warn":
            base: int | None
            if t.background_warn_max_runs is not None:
                base = max(0, int(t.background_warn_max_runs))
            elif t.warn_max_runs is not None:
                base = max(0, int(t.warn_max_runs))
            else:
                base = DEFAULT_BACKGROUND_WARN_MAX_RUNS
            if ram_unavailable:
                unk_cap = max(0, int(t.background_unknown_ram_max_runs))
                return unk_cap if base is None else min(base, unk_cap)
            return base
        if t.background_normal_max_runs is not None:
            return max(0, int(t.background_normal_max_runs))
        if t.normal_max_runs is not None:
            return max(0, int(t.normal_max_runs))
        return DEFAULT_BACKGROUND_NORMAL_MAX_RUNS

    def _evaluate_kind_quota(
        self,
        kind: str,
        gov: dict[str, Any],
        counts: dict[str, int],
    ) -> tuple[bool, int | None, int | None, int]:
        """Return `(allowed, free_slots_or_none_if_unlimited, effective_admitted, effective_active)` for `kind`."""
        cls = classify_slot_kind(kind)
        level = str(gov.get("ram_pressure_level") or "normal")
        raw_global = gov.get("admitted_concurrency")
        global_cap: int | None = None if raw_global is None else max(0, int(raw_global))
        raw_bg = gov.get("admitted_background_concurrency")
        bg_cap: int | None = None if raw_bg is None else max(0, int(raw_bg))
        total_active = int(counts.get("total", 0))
        bg_active = int(counts.get("background", 0))

        if level == "critical" or (global_cap is not None and global_cap <= 0):
            return False, 0, 0, total_active

        if cls == "interactive":
            if global_cap is not None:
                free = max(0, global_cap - total_active)
                return free > 0, free, global_cap, total_active
            return True, None, None, int(counts.get("interactive", 0))

        if cls == "planning_turn":
            if level != "normal" and not gov.get("planning_extra_allowed", True):
                return False, 0, 0, int(counts.get("planning_turn", 0))
            if global_cap is not None:
                free = max(0, global_cap - total_active)
                return free > 0, free, global_cap, total_active
            return True, None, None, int(counts.get("planning_turn", 0))

        # Background tier (cp_run, cli_run, cli_adapter, worker, kaizen, ...)
        if bg_cap is None:
            if global_cap is not None:
                global_free = max(0, global_cap - total_active)
                return global_free > 0, global_free, global_cap, total_active
            return True, None, None, bg_active
        if bg_cap <= 0:
            return False, 0, 0, bg_active
        bg_free = max(0, bg_cap - bg_active)
        if global_cap is not None:
            global_free = max(0, global_cap - total_active)
            if global_free < bg_free:
                return global_free > 0, global_free, min(bg_cap, global_cap), total_active
            return bg_free > 0, bg_free, min(bg_cap, global_cap), bg_active
        return bg_free > 0, bg_free, bg_cap, bg_active

    def _build_limit_error(
        self,
        gov: dict[str, Any],
        *,
        cur_active: int,
        kind: str,
        admitted_slots: int | None = None,
    ) -> ConcurrencyLimitError:
        if admitted_slots is not None:
            admitted_int = max(0, int(admitted_slots))
        else:
            raw_admitted = gov.get("admitted_concurrency")
            admitted_int = 0 if raw_admitted is None else max(0, int(raw_admitted))
        level = str(gov.get("ram_pressure_level") or "normal")
        reasons = list(gov.get("reasons") or [])
        ram_mb = gov.get("ram_available_mb")
        reason_hint = f" ({'; '.join(reasons)})" if reasons else ""
        tier = classify_slot_kind(kind)
        if admitted_int <= 0:
            if ram_mb is not None and ram_mb <= self.thresholds.critical_available_ram_mb:
                min_gb = self.thresholds.critical_available_ram_mb / 1024.0
                cur_gb = ram_mb / 1024.0
                msg = (
                    f"RAM vật lý còn {cur_gb:.1f} GB (≤ ngưỡng {min_gb:.1f} GB) — "
                    "tạm dừng mở thêm tác vụ mới. Các phiên đang chạy vẫn tiếp tục."
                )
            elif tier == "planning_turn" and level == "warn":
                msg = f"Mức tải {level}: tạm tắt slot planning song song bổ sung, chuyển về chạy tuần tự{reason_hint}."
            else:
                msg = f"Hệ thống đang chịu tải cao ({level}, tạm dừng mở thêm tác vụ mới){reason_hint}. Vui lòng thử lại sau."
        else:
            slot_scope = "slots nền" if tier == "background" else "slots"
            msg = (
                f"Đã đạt giới hạn chạy đồng thời ({cur_active}/{admitted_int} {slot_scope} đang bận, mức {level})"
                f"{reason_hint}. Vui lòng chờ tác vụ khác hoàn tất."
            )
        return ConcurrencyLimitError(
            msg,
            admitted_slots=admitted_int,
            active_slots=cur_active,
            pressure_level=level,
            reasons=reasons,
            kind=kind,
        )

    def assert_admission_available(self, kind: str = "worker", *, persist: bool = False) -> dict[str, Any]:
        """Pre-flight admission check (raises ConcurrencyLimitError without reserving a lease)."""
        clean_kind = str(kind or "worker").strip() or "worker"
        counts = self.active_slot_counts()
        gov = self.evaluate(active_agent_runs=counts["total"], persist=persist)
        allowed, _free, eff_admitted, eff_active = self._evaluate_kind_quota(clean_kind, gov, counts)
        if not allowed:
            raise self._build_limit_error(
                gov,
                cur_active=eff_active,
                kind=clean_kind,
                admitted_slots=0 if eff_admitted is None else eff_admitted,
            )
        return gov

    def available_slots(self, kind: str | None = None, *, persist: bool = False) -> tuple[int, dict[str, Any]]:
        """Return `(free_slots, governor_evaluation)` for `kind` (or legacy global view when `kind is None`)."""
        counts = self.active_slot_counts()
        gov = self.evaluate(active_agent_runs=counts["total"], persist=persist)
        if kind is None:
            admitted = gov["admitted_concurrency"]
            if admitted is None:
                return UNLIMITED_SLOT_BATCH, gov
            return max(0, int(admitted) - counts["total"]), gov
        clean_kind = str(kind).strip() or "worker"
        _allowed, free, _eff_admitted, _eff_active = self._evaluate_kind_quota(clean_kind, gov, counts)
        if free is None:
            return UNLIMITED_SLOT_BATCH, gov
        return max(0, int(free)), gov

    def try_acquire_slot(
        self,
        kind: str,
        owner_id: str = "",
        *,
        persist: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Atomically acquire 1 execution lease with tiered quota enforcement by `kind`."""
        clean_kind = str(kind or "worker").strip() or "worker"
        clean_owner = str(owner_id or "").strip() or f"anon-{secrets.token_hex(4)}"
        lease_id = f"{clean_kind}:{clean_owner}"

        # Probe host outside _slot_lock (and query external SQLite active IDs outside lock)
        ext_ids, ext_extra = self._external_active_ids_unlocked()
        with self._slot_lock:
            pre_counts = self._count_slot_tiers_locked(ext_ids=ext_ids, ext_extra_count=ext_extra)
        gov = self.evaluate(active_agent_runs=pre_counts["total"], persist=persist)

        # Re-read external IDs once before atomic check-and-insert under _slot_lock
        ext_ids2, ext_extra2 = self._external_active_ids_unlocked()
        with self._slot_lock:
            if lease_id in self._active_leases:
                cur_counts = self._count_slot_tiers_locked(ext_ids=ext_ids2, ext_extra_count=ext_extra2)
                _allowed_re, _free_re, eff_admitted_re, eff_active_re = self._evaluate_kind_quota(
                    clean_kind, gov, cur_counts
                )
                if gov.get("ram_pressure_level") == "critical" or (
                    eff_admitted_re is not None and int(eff_admitted_re) <= 0
                ):
                    raise self._build_limit_error(
                        gov,
                        cur_active=eff_active_re,
                        kind=clean_kind,
                        admitted_slots=0 if eff_admitted_re is None else eff_admitted_re,
                    )
                return {
                    "lease_id": lease_id,
                    "kind": clean_kind,
                    "tier": classify_slot_kind(clean_kind),
                    "owner_id": clean_owner,
                    "admitted_slots": eff_admitted_re,
                    "unlimited": eff_admitted_re is None,
                    "active_slots": cur_counts["total"],
                    "active_background_slots": cur_counts["background"],
                    "governor": gov,
                }
            # Exclude this owner's own SQLite row if RunManager is acquiring for a run already being claimed
            ext_filtered = {x for x in ext_ids2 if x != clean_owner}
            cur_counts = self._count_slot_tiers_locked(ext_ids=ext_filtered, ext_extra_count=ext_extra2)
            allowed, _free, eff_admitted, eff_active = self._evaluate_kind_quota(
                clean_kind, gov, cur_counts
            )
            if not allowed:
                raise self._build_limit_error(
                    gov,
                    cur_active=eff_active,
                    kind=clean_kind,
                    admitted_slots=0 if eff_admitted is None else eff_admitted,
                )
            self._active_leases[lease_id] = {
                "lease_id": lease_id,
                "kind": clean_kind,
                "owner_id": clean_owner,
                "acquired_at": utc_now_iso(),
                "acquired_mono": time.monotonic(),
                "metadata": dict(metadata or {}),
            }
            new_total = cur_counts["total"] + 1
            new_bg = cur_counts["background"] + (1 if classify_slot_kind(clean_kind) == "background" else 0)
            return {
                "lease_id": lease_id,
                "kind": clean_kind,
                "tier": classify_slot_kind(clean_kind),
                "owner_id": clean_owner,
                "admitted_slots": eff_admitted,
                "unlimited": eff_admitted is None,
                "active_slots": new_total,
                "active_background_slots": new_bg,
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
        internal_ssd_gb = sample.get("internal_ssd_free_gb")
        heavy = list(sample.get("heavy_workloads") or [])

        level = "normal"
        reasons: list[str] = []

        # 1) Critical checks ALWAYS take highest precedence (physical RAM <= 4 GB or disk < 10 GB)
        if disk_gb is not None and disk_gb < t.critical_disk_free_gb:
            level = "critical"
            reasons.append(f"WD_BLACK free {disk_gb:.1f}GB < {t.critical_disk_free_gb}GB")
        if ram_mb is not None and ram_mb <= t.critical_available_ram_mb:
            level = "critical"
            reasons.append(f"Available RAM {ram_mb}MB <= {t.critical_available_ram_mb}MB")
        if t.critical_swap_mb is not None and swap_mb is not None and swap_mb >= t.critical_swap_mb:
            level = "critical"
            reasons.append(f"Swap {swap_mb}MB >= {t.critical_swap_mb}MB")
        if t.critical_cpu_load_1m is not None and cpu_1m is not None and cpu_1m >= t.critical_cpu_load_1m:
            level = "critical"
            reasons.append(f"CPU load {cpu_1m} >= {t.critical_cpu_load_1m}")

        # 2) Non-critical warn checks (missing RAM telemetry, optional custom thresholds, disk warnings)
        ram_unavailable = ram_mb is None
        if level != "critical":
            if ram_unavailable:
                level = "warn"
                reasons.append("Available RAM telemetry unavailable (conservative warn)")
            elif ram_mb < t.warn_available_ram_mb:
                level = "warn"
                reasons.append(f"Available RAM {ram_mb}MB < {t.warn_available_ram_mb}MB")
            if disk_gb is not None and disk_gb < t.warn_disk_free_gb:
                level = "warn"
                reasons.append(f"WD_BLACK free {disk_gb:.1f}GB < {t.warn_disk_free_gb:.1f}GB")
            if internal_ssd_gb is not None and internal_ssd_gb < t.warn_internal_ssd_free_gb:
                level = "warn"
                reasons.append(f"Internal SSD free {internal_ssd_gb:.1f}GB < {t.warn_internal_ssd_free_gb:.1f}GB")
            if t.warn_swap_mb is not None and swap_mb is not None and swap_mb >= t.warn_swap_mb:
                level = "warn"
                reasons.append(f"Swap {swap_mb}MB >= {t.warn_swap_mb}MB")
            if t.warn_cpu_load_1m is not None and cpu_1m is not None and cpu_1m >= t.warn_cpu_load_1m:
                level = "warn"
                reasons.append(f"CPU load {cpu_1m} >= {t.warn_cpu_load_1m}")
            if t.throttle_on_heavy_workloads and heavy:
                level = "warn"
                reasons.append(f"Heavy workloads active: {', '.join(heavy)}")

        admitted: int | None = (
            max(0, int(t.critical_max_runs))
            if level == "critical"
            else t.warn_max_runs
            if level == "warn"
            else t.normal_max_runs
        )
        unlimited = (admitted is None) and (level != "critical")
        admitted_bg = self._resolve_background_cap(level, ram_unavailable=ram_unavailable)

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
                    admitted_concurrency=-1 if admitted is None else int(admitted),
                )
            except Exception:
                pass

        tier_counts = self.active_slot_counts()
        active_slots = max(int(active_agent_runs), tier_counts["total"])
        active_bg_slots = tier_counts["background"]
        if admitted_bg is None:
            avail_bg_slots: int | None = (
                None if admitted is None else max(0, int(admitted) - active_slots)
            )
            bg_allowed = (level != "critical") and (admitted is None or int(admitted) > active_slots)
        else:
            avail_bg_int = max(0, int(admitted_bg) - active_bg_slots)
            if admitted is not None:
                avail_bg_int = min(avail_bg_int, max(0, int(admitted) - active_slots))
            avail_bg_slots = avail_bg_int
            bg_allowed = avail_bg_int > 0
        planning_extra_allowed = (
            level != "critical"
            and (level == "normal" or (admitted_bg is None and not ram_unavailable))
            and (admitted is None or int(admitted) > active_slots)
        )

        return {
            "ram_available_mb": ram_mb,
            "ram_telemetry_available": not ram_unavailable,
            "warn_available_ram_mb": int(t.warn_available_ram_mb),
            "min_available_ram_mb": int(t.critical_available_ram_mb),
            "ram_pressure_level": level,
            "swap_used_mb": swap_mb,
            "cpu_load_1m": cpu_1m,
            "wd_black_free_gb": disk_gb,
            "warn_disk_free_gb": float(t.warn_disk_free_gb),
            "critical_disk_free_gb": float(t.critical_disk_free_gb),
            "internal_ssd_free_gb": internal_ssd_gb,
            "active_agent_runs": active_agent_runs,
            "active_slots": active_slots,
            "active_interactive_slots": tier_counts["interactive"],
            "active_planning_extra_slots": tier_counts["planning_turn"],
            "active_background_slots": active_bg_slots,
            "active_slot_leases": self.list_active_slots(),
            "heavy_workloads": heavy,
            "admitted_concurrency": admitted,
            "admitted_background_concurrency": admitted_bg,
            "available_background_slots": avail_bg_slots,
            "unlimited_concurrency": unlimited,
            "admission_allowed": unlimited or (admitted is not None and int(admitted) > 0 and active_slots < int(admitted)),
            "background_admission_allowed": bg_allowed,
            "planning_extra_allowed": planning_extra_allowed,
            "reasons": reasons,
        }
