"""Strict WD_BLACK Volume Identity Guard & 2-Tier Disk Headroom Enforcement (v4.0.1).

Invariants:
  1. Volume Identity (`assert_volume_identity`) is HARD FAIL-CLOSED for ALL operations:
     verifies real mountpoint (`ismount`), distinct `st_dev` vs `/`, Case-sensitive APFS,
     Volume UUID matching expected/sentinel UUID, symlink-resolved path containment on
     the exact volume `st_dev`, and write permission. NEVER falls back to internal SSD.
  2. Disk Headroom (`assert_disk_headroom`) uses 2 tiers:
     - `new_run`: requires >= 10 GiB free (warn < 200 GiB).
     - `finalize_or_cleanup`: requires >= 256 MiB free so running jobs can write exit.json,
       finalize terminal DB state, and perform worktree/log cleanup safely.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .contracts import (
    DiskHeadroomMode,
    DiskSpaceError,
    VolumeIdentity,
    VolumeIdentityError,
    utc_now_iso,
)

DEFAULT_VOLUME_ROOT = "/Volumes/WD_BLACK"
DEFAULT_EXPECTED_VOLUME_UUID = "6730DFC0-C7D4-46BD-96EF-C8E90C5E86A6"
NEW_RUN_MIN_FREE_BYTES = 10 * (1024 ** 3)          # 10 GiB hard block for new runs
WARN_MIN_FREE_BYTES = 200 * (1024 ** 3)            # 200 GiB alert threshold (AGENTS.md)
FINALIZE_MIN_FREE_BYTES = 256 * (1024 ** 2)        # 256 MiB minimal reserve for finalize/cleanup


def wd_temp_root() -> Path:
    """Inherit a sandbox's private scratch directory only within WD_BLACK Temp."""
    root = Path(DEFAULT_VOLUME_ROOT) / "System" / "Temp"
    candidate = Path(os.environ.get("TMPDIR") or root).resolve()
    return candidate if candidate.is_relative_to(root) and candidate.is_dir() else root


@dataclass
class StorageGuardConfig:
    volume_root: Path = field(
        default_factory=lambda: Path(os.environ.get("SF_STORAGE_VOLUME", DEFAULT_VOLUME_ROOT))
    )
    expected_volume_uuid: str = field(
        default_factory=lambda: os.environ.get(
            "SF_EXPECTED_VOLUME_UUID", DEFAULT_EXPECTED_VOLUME_UUID
        ).strip()
    )
    state_dir: Path | None = None
    runs_log_dir: Path | None = None
    review_snapshots_dir: Path | None = None
    worktrees_dir: Path | None = None
    require_case_sensitive_apfs: bool = True
    require_distinct_st_dev: bool = True
    new_run_min_free_bytes: int = NEW_RUN_MIN_FREE_BYTES
    warn_min_free_bytes: int = WARN_MIN_FREE_BYTES
    finalize_min_free_bytes: int = FINALIZE_MIN_FREE_BYTES

    def __post_init__(self) -> None:
        self.volume_root = Path(self.volume_root)
        sys_root = self.volume_root / "System"
        if self.state_dir is None:
            env_state = os.environ.get("SF_STATE_DIR", "").strip()
            self.state_dir = Path(env_state) if env_state else (sys_root / "SoftwareFactory")
        else:
            self.state_dir = Path(self.state_dir)
        if self.runs_log_dir is None:
            self.runs_log_dir = sys_root / "Logs" / "sf-runs"
        else:
            self.runs_log_dir = Path(self.runs_log_dir)
        if self.review_snapshots_dir is None:
            self.review_snapshots_dir = sys_root / "Temp" / "sf-review-snapshots"
        else:
            self.review_snapshots_dir = Path(self.review_snapshots_dir)
        if self.worktrees_dir is None:
            self.worktrees_dir = sys_root / "Temp" / "sf-worktrees"
        else:
            self.worktrees_dir = Path(self.worktrees_dir)

    @property
    def db_path(self) -> Path:
        env_db = (os.environ.get("SF_DB_PATH") or os.environ.get("SF_FACTORY_DB") or "").strip()
        if env_db:
            return Path(env_db)
        return self.state_dir / "factory.db"

    @property
    def backups_dir(self) -> Path:
        return self.state_dir / "backups"

    @property
    def checkpoints_dir(self) -> Path:
        return self.state_dir / "kaizen-checkpoints"

    @property
    def sentinel_path(self) -> Path:
        return self.state_dir / ".volume-identity.json"

    @property
    def deploy_barrier_path(self) -> Path:
        """Canonical deploy barrier path matching `resolve_deploy_barrier_path()` in production,
        while allowing isolated unit tests with custom temp `worktrees_dir` to stay sandboxed."""
        from .deploy_coordinator import resolve_deploy_barrier_path

        if str(os.environ.get("SF_DEPLOY_BARRIER_FILE") or "").strip():
            return resolve_deploy_barrier_path()
        default_wt = (self.volume_root / "System" / "Temp" / "sf-worktrees").resolve()
        if self.worktrees_dir is not None and Path(self.worktrees_dir).resolve() != default_wt:
            return (Path(self.worktrees_dir).resolve().parent / "sf-deploy-barrier.json").resolve()
        return resolve_deploy_barrier_path(storage_volume=self.volume_root)


def _default_diskutil_probe(volume_root: Path) -> dict[str, Any]:
    """Query macOS diskutil info for volume UUID, filesystem personality, and mount state."""
    try:
        res = subprocess.run(
            ["diskutil", "info", str(volume_root)],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception as exc:
        raise VolumeIdentityError(f"Failed to query diskutil info for {volume_root}: {exc}") from exc

    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()[:240]
        raise VolumeIdentityError(
            f"diskutil info failed for {volume_root} (exit={res.returncode}): {err}"
        )

    parsed: dict[str, str] = {}
    for line in res.stdout.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            parsed[k.strip()] = v.strip()

    return {
        "volume_name": parsed.get("Volume Name", ""),
        "volume_uuid": parsed.get("Volume UUID", ""),
        "filesystem_personality": parsed.get("File System Personality", ""),
        "mount_point": parsed.get("Mount Point", ""),
        "mounted": parsed.get("Mounted", "").lower() == "yes",
        "read_only": parsed.get("Read-Only Volume", "").lower() == "yes",
    }


def _nearest_existing_ancestor(path: Path) -> Path:
    cur = path
    while not cur.exists():
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return cur


class StorageGuard:
    """Enforces WD_BLACK volume identity, containment, writability, and 2-tier disk headroom."""

    def __init__(
        self,
        config: StorageGuardConfig | None = None,
        *,
        diskutil_probe: Callable[[Path], dict[str, Any]] | None = None,
        ismount_fn: Callable[[Path], bool] | None = None,
        stat_fn: Callable[[Path], Any] | None = None,
        disk_usage_fn: Callable[[Path], Any] | None = None,
        access_fn: Callable[[Path, int], bool] | None = None,
    ) -> None:
        self.config = config or StorageGuardConfig()
        self._diskutil_probe = diskutil_probe or _default_diskutil_probe
        self._ismount = ismount_fn or os.path.ismount
        self._stat = stat_fn or os.stat
        self._disk_usage = disk_usage_fn or shutil.disk_usage
        self._access = access_fn or os.access
        self._lock = threading.Lock()
        self._diskinfo_probe_lock = threading.Lock()
        self._cached_dev: int | None = None
        self._cached_diskinfo: dict[str, Any] | None = None
        self._cached_diskinfo_ts: float = 0.0
        self._diskinfo_ttl_seconds: float = 60.0
        self._sentinel_mtime_ns: int = -1
        self._sentinel_uuid_cache: str = ""
        self._use_identity_cache: bool = (
            diskutil_probe is None
            and ismount_fn is None
            and stat_fn is None
            and disk_usage_fn is None
            and access_fn is None
        )
        self._identity_cache: dict[tuple[str, bool], tuple[float, VolumeIdentity]] = {}
        self._identity_ttl_seconds: float = 15.0

    def _get_diskinfo(self, vol_dev: int) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if (
                self._cached_dev == vol_dev
                and self._cached_diskinfo is not None
                and (not self._use_identity_cache or (now - self._cached_diskinfo_ts) < self._diskinfo_ttl_seconds)
            ):
                return self._cached_diskinfo
        # Single-flight lock prevents thundering herd of concurrent `diskutil info` subprocesses
        with self._diskinfo_probe_lock:
            now2 = time.monotonic()
            with self._lock:
                if (
                    self._cached_dev == vol_dev
                    and self._cached_diskinfo is not None
                    and (not self._use_identity_cache or (now2 - self._cached_diskinfo_ts) < self._diskinfo_ttl_seconds)
                ):
                    return self._cached_diskinfo
            info = self._diskutil_probe(self.config.volume_root)
            with self._lock:
                self._cached_dev = vol_dev
                self._cached_diskinfo = info
                self._cached_diskinfo_ts = time.monotonic()
            return info

    def invalidate_cache(self) -> None:
        with self._lock:
            self._cached_dev = None
            self._cached_diskinfo = None
            self._cached_diskinfo_ts = 0.0
            self._sentinel_mtime_ns = -1
            self._sentinel_uuid_cache = ""
            self._identity_cache.clear()

    def _read_sentinel_uuid(self) -> str:
        sentinel = self.config.sentinel_path
        try:
            st = sentinel.stat()
        except OSError:
            return ""
        with self._lock:
            if self._sentinel_mtime_ns == st.st_mtime_ns and self._sentinel_uuid_cache:
                return self._sentinel_uuid_cache
        try:
            data = json.loads(sentinel.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                uid = str(data.get("volume_uuid") or "").strip()
                with self._lock:
                    self._sentinel_mtime_ns = st.st_mtime_ns
                    self._sentinel_uuid_cache = uid
                return uid
        except (OSError, json.JSONDecodeError) as exc:
            raise VolumeIdentityError(
                f"Corrupted volume identity sentinel at {sentinel}: {exc}"
            ) from exc
        return ""

    def assert_volume_identity(
        self,
        target_path: Path | str | None = None,
        *,
        require_writable: bool = True,
    ) -> VolumeIdentity:
        """Fail-closed verification of WD_BLACK volume mount, UUID, APFS casing, and containment."""
        vol = self.config.volume_root
        cache_key = (str(target_path) if target_path is not None else "", bool(require_writable))
        if self._use_identity_cache:
            now_m = time.monotonic()
            with self._lock:
                hit = self._identity_cache.get(cache_key)
                if hit and (now_m - hit[0]) < self._identity_ttl_seconds:
                    return hit[1]
        if not vol.exists() or not vol.is_dir():
            raise VolumeIdentityError(
                f"Storage volume {vol} is not mounted or missing (fail-closed; no fallback allowed)."
            )

        if not self._ismount(vol):
            raise VolumeIdentityError(
                f"Path {vol} is NOT an active mountpoint (possible stale directory on internal SSD)."
            )

        try:
            vol_st = self._stat(vol)
            root_st = self._stat(Path("/"))
        except OSError as exc:
            raise VolumeIdentityError(f"Failed to stat {vol}: {exc}") from exc

        if self.config.require_distinct_st_dev and vol_st.st_dev == root_st.st_dev:
            raise VolumeIdentityError(
                f"Volume {vol} shares st_dev={vol_st.st_dev} with root filesystem '/'. Refusing to write."
            )

        diskinfo = self._get_diskinfo(vol_st.st_dev)
        if not diskinfo.get("mounted", False):
            raise VolumeIdentityError(f"Volume {vol} reports Mounted=No.")
        if diskinfo.get("read_only", False) and require_writable:
            raise VolumeIdentityError(f"Volume {vol} is mounted read-only.")

        fs_pers = str(diskinfo.get("filesystem_personality") or "")
        if self.config.require_case_sensitive_apfs:
            low = fs_pers.lower()
            if "apfs" not in low or "case-sensitive" not in low:
                raise VolumeIdentityError(
                    f"Volume {vol} filesystem must be Case-sensitive APFS, got: {fs_pers!r}"
                )

        actual_uuid = str(diskinfo.get("volume_uuid") or "").strip()
        if not actual_uuid:
            raise VolumeIdentityError(f"Volume {vol} returned empty Volume UUID.")

        sentinel_uuid = self._read_sentinel_uuid()
        expected_uuid = sentinel_uuid or self.config.expected_volume_uuid
        if expected_uuid and actual_uuid.upper() != expected_uuid.upper():
            raise VolumeIdentityError(
                f"Volume UUID mismatch at {vol}: expected {expected_uuid}, got {actual_uuid}."
            )

        # Verify target path containment & device match after resolving symlinks
        check_target = Path(target_path) if target_path is not None else (vol / "System")
        vol_resolved = vol.resolve()

        # Always validate full target path containment via strict=False (blocks non-existent '..' and dangling symlinks)
        target_resolved = check_target.resolve(strict=False)
        try:
            target_resolved.relative_to(vol_resolved)
        except ValueError as exc:
            raise VolumeIdentityError(
                f"Target path {check_target} resolves to {target_resolved} outside {vol_resolved}."
            ) from exc

        # Resolve the nearest existing ancestor to detect symlinks escaping WD_BLACK & verify st_dev/writability
        ancestor = _nearest_existing_ancestor(target_resolved)
        ancestor_resolved = ancestor.resolve()
        try:
            ancestor_resolved.relative_to(vol_resolved)
        except ValueError as exc:
            raise VolumeIdentityError(
                f"Target path {check_target} (resolved ancestor: {ancestor_resolved}) escapes {vol_resolved}."
            ) from exc

        try:
            anc_st = self._stat(ancestor_resolved)
        except OSError as exc:
            raise VolumeIdentityError(f"Cannot stat ancestor {ancestor_resolved}: {exc}") from exc

        if anc_st.st_dev != vol_st.st_dev:
            raise VolumeIdentityError(
                f"Target {check_target} ancestor st_dev={anc_st.st_dev} does not match volume st_dev={vol_st.st_dev}."
            )

        if require_writable and not self._access(ancestor_resolved, os.W_OK):
            raise VolumeIdentityError(f"Target directory {ancestor_resolved} is not writable.")

        try:
            usage = self._disk_usage(vol_resolved)
        except OSError as exc:
            raise VolumeIdentityError(f"Cannot read disk usage for {vol_resolved}: {exc}") from exc

        ident = VolumeIdentity(
            volume_root=str(vol_resolved),
            volume_name=str(diskinfo.get("volume_name") or vol.name),
            volume_uuid=actual_uuid,
            filesystem_personality=fs_pers,
            st_dev=vol_st.st_dev,
            total_bytes=int(usage.total),
            free_bytes=int(usage.free),
        )
        if self._use_identity_cache:
            with self._lock:
                if len(self._identity_cache) >= 512:
                    self._identity_cache.pop(next(iter(self._identity_cache)), None)
                self._identity_cache[cache_key] = (time.monotonic(), ident)
        return ident

    def assert_disk_headroom(
        self,
        mode: DiskHeadroomMode = DiskHeadroomMode.NEW_RUN,
        *,
        target_path: Path | str | None = None,
    ) -> dict[str, Any]:
        """Enforce volume identity + 2-tier free space policy."""
        ident = self.assert_volume_identity(target_path=target_path, require_writable=True)

        if mode == DiskHeadroomMode.NEW_RUN:
            min_bytes = self.config.new_run_min_free_bytes
        elif mode == DiskHeadroomMode.FINALIZE_OR_CLEANUP:
            min_bytes = self.config.finalize_min_free_bytes
        else:
            raise ValueError(f"Unknown DiskHeadroomMode: {mode!r}")

        if ident.free_bytes < min_bytes:
            raise DiskSpaceError(
                f"Insufficient free space on {ident.volume_root} for {mode.value}: "
                f"{ident.free_gib:.2f} GiB free < {min_bytes / (1024 ** 3):.2f} GiB required."
            )

        warning = ident.free_bytes < self.config.warn_min_free_bytes
        return {
            "ok": True,
            "mode": mode.value,
            "volume": ident,
            "warning": warning,
            "warning_message": (
                f"Low disk warning: {ident.free_gib:.1f} GiB free (< {self.config.warn_min_free_bytes / (1024 ** 3):.0f} GiB)"
                if warning
                else ""
            ),
        }

    def ensure_runtime_dirs(self) -> VolumeIdentity:
        """Verify volume identity & headroom, then initialize canonical WD_BLACK directories and sentinel."""
        ident = self.assert_volume_identity(self.config.state_dir, require_writable=True)
        for d in (
            self.config.state_dir,
            self.config.backups_dir,
            self.config.runs_log_dir,
            self.config.review_snapshots_dir,
            self.config.worktrees_dir,
        ):
            self.assert_volume_identity(d, require_writable=True)
            d.mkdir(parents=True, exist_ok=True)

        sentinel = self.config.sentinel_path
        if not sentinel.exists():
            payload = {
                "volume_uuid": ident.volume_uuid,
                "volume_name": ident.volume_name,
                "filesystem_personality": ident.filesystem_personality,
                "volume_root": ident.volume_root,
                "created_at": utc_now_iso(),
            }
            tmp = sentinel.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, sentinel)

        return ident
