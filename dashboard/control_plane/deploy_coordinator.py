"""Factory-Wide Coordinated Deploy Barrier (Zero-Interruption Rendezvous).

Before any `factory` self-upgrade or manual reload restarts the live dashboard server,
`DeployCoordinator` broadcasts a draining signal across ALL SoftwareFactory subsystems:
  - Autonomous Kaizen Director (`autonomous_director.py`)
  - Long-Horizon Mission Engine (`mission_engine.py`)
  - Daily GitHub Scout / Arena (`github_scout.py`)
  - Background Chat Jobs (`chat_jobs`)
  - CLI/Script Reload (`scripts/safe-reload-dashboard.sh`)

Every party finishes its CURRENT in-flight turn naturally and refrains from starting any NEW
turn until the coordinated deploy completes and the fresh process clears the barrier on boot.
Zero running work is interrupted mid-turn and zero tokens are wasted by mid-flight restarts!
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import hmac
import json
import os
import secrets
import stat
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from .contracts import utc_now_iso

DEFAULT_BARRIER_TTL_SECONDS = 45 * 60.0  # Safety ceiling: transitions stalled barrier to `failed` (NEVER `idle`!)
DEFAULT_BARRIER_MAX_AGE_SECONDS = 60 * 60.0  # Absolute lifetime cap for non-verifier-gated draining barriers
DEFAULT_MAX_REVERT_RETRIES = 3  # Consecutive reload failures before transitioning barrier to `failed` recovery state
DEFAULT_PARTIES: tuple[str, ...] = (
    "kaizen_director",
    "mission_engine",
    "github_scout",
    "chat_jobs",
)
DEFAULT_STORAGE_VOLUME = "/Volumes/WD_BLACK"
AUTHORIZED_COORDINATOR_OWNERS: frozenset[str] = frozenset(
    {
        "deploy_coordinator",
        "kaizen_director",
        "auto_kaizen_sync",
        "operator_sync_main",
        "operator_sync_kaizen",
    }
)


def _hash_owner_token(raw_token: str) -> str:
    return hashlib.sha256(str(raw_token).encode("utf-8")).hexdigest()


def _parse_iso_epoch(raw: Any) -> float | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _fsync_dir(dir_path: Path) -> None:
    """Fsync parent directory so atomic `os.replace` is durable across crashes."""
    dfd = -1
    try:
        dfd = os.open(str(dir_path), os.O_RDONLY)
        os.fsync(dfd)
    finally:
        if dfd >= 0:
            try:
                os.close(dfd)
            except OSError:
                pass


def _verify_barrier_file_security(bp: Path) -> None:
    """Verify existing barrier file is not a symlink, is owned by current UID, and has mode 0600 (no group/other bits)."""
    st = os.lstat(bp)
    if stat.S_ISLNK(st.st_mode):
        raise RuntimeError(f"Deploy barrier must not be a symlink: {bp}")
    if not stat.S_ISREG(st.st_mode):
        raise RuntimeError(f"Deploy barrier must be a regular file: {bp}")
    if st.st_uid != os.getuid():
        raise RuntimeError(f"Deploy barrier owner UID mismatch ({st.st_uid} != {os.getuid()}): {bp}")
    if (st.st_mode & 0o077) != 0:
        raise RuntimeError(f"Deploy barrier permissions too open (mode={oct(st.st_mode & 0o777)}, expected 0o600): {bp}")


def _normalize_barrier_path(p: Path | str) -> Path:
    """Canonicalize parent directory while preserving final leaf un-dereferenced so `os.lstat` detects symlinks."""
    raw = Path(p)
    return raw.parent.resolve() / raw.name


@contextmanager
def barrier_file_lock(barrier_path: Path | str) -> Iterator[Path]:
    """Single cross-process advisory `fcntl.flock(LOCK_EX)` mutex (`0o600` lockfile) for ALL barrier readers/writers."""
    bp = _normalize_barrier_path(barrier_path)
    bp.parent.mkdir(parents=True, exist_ok=True)
    lock_p = bp.with_name(bp.name + ".lock")
    fd = os.open(str(lock_p), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield bp
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def write_barrier_atomic_locked(barrier_path: Path, payload: dict[str, Any]) -> None:
    """Atomically write `payload` under `barrier_file_lock`: unique O_EXCL `0o600` tmp -> fchmod -> fsync -> replace -> dir fsync.

    Never persists raw `owner_token` on disk (only `owner_token_hash`), enforces `0o600`,
    verifies effective mode/owner post-replace, and never swallows `OSError`.
    """
    bp = Path(barrier_path)
    bp.parent.mkdir(parents=True, exist_ok=True)
    if "owner_token" in payload:
        raise ValueError("Refusing to persist plaintext owner_token on disk; store owner_token_hash only")
    tmp = bp.with_name(f"{bp.name}.tmp.{os.getpid()}.{secrets.token_hex(6)}")
    data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    fd = -1
    try:
        fd = os.open(
            str(tmp),
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        os.fchmod(fd, 0o600)
        os.write(fd, data)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp, bp)
        _fsync_dir(bp.parent)
        _verify_barrier_file_security(bp)
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_barrier_raw_locked(barrier_path: Path, *, strict: bool = True) -> dict[str, Any]:
    """Fail-closed barrier reader.

    Returns `{}` ONLY when `barrier_path` genuinely does not exist (ENOENT).
    For ANY existing file that is a symlink, wrong owner, permissive mode (`mode & 0o077 != 0`),
    unreadable (`PermissionError`/`OSError`), corrupt JSON, or non-dict:
      - `strict=True`: raises `RuntimeError`.
      - `strict=False`: returns fail-closed `status="failed", recovery_required=True` (NEVER idle `{}`!).
    """
    try:
        os.lstat(barrier_path)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        if strict:
            raise RuntimeError(f"Unable to stat deploy barrier at {barrier_path}: {exc}") from exc
        return {
            "status": "failed",
            "recovery_required": True,
            "last_error": f"barrier_stat_error:{exc}",
        }

    try:
        _verify_barrier_file_security(barrier_path)
        data = json.loads(barrier_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise RuntimeError(f"Deploy barrier payload is not a JSON object: {barrier_path}")
        return data
    except Exception as exc:
        if strict:
            raise RuntimeError(f"Unreadable/invalid deploy barrier at {barrier_path}: {exc}") from exc
        return {
            "status": "failed",
            "recovery_required": True,
            "last_error": f"barrier_read_error:{exc}",
        }


def acquire_cli_deploy_barrier(
    barrier_path: Path | str,
    *,
    target_sha: str,
    max_age_seconds: int = 1800,
) -> dict[str, Any]:
    """Atomically acquire a `0o600` verifier-gated CLI deploy barrier with unique `tx_id` & hashed `owner_token_hash`.

    The raw `owner_token` is returned ONLY in memory to the caller and NEVER written to disk.
    Fail-closed rules:
      - Rejects corrupt/unreadable/permissive existing barrier files.
      - Rejects existing `status == "failed"` barrier (requires explicit recovery).
      - Rejects fresh active barriers owned by foreign actors or targeting a different SHA.
      - Adopts ONLY a fresh `deploy_coordinator` handoff matching `target_sha`.
      - Rejects stale barriers owned by unknown foreign actors.
    """
    sha = str(target_sha or "").strip()
    if not sha:
        raise ValueError("target_sha must be non-empty")
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    with barrier_file_lock(barrier_path) as bp:
        cur = _read_barrier_raw_locked(bp, strict=True)
        status = str(cur.get("status") or "idle").strip().lower()
        adopted = False
        adopted_owner = ""
        inherited_tx_id = ""
        preserved_fields: dict[str, Any] = {}

        if status == "failed":
            raise RuntimeError(
                f"Previous deploy barrier is in FAILED recovery-required state at {bp} "
                f"(tx_id={cur.get('tx_id')!r}, last_error={cur.get('last_error')!r}); resolve/recover before deploying."
            )

        if status in ("draining", "deploying"):
            owner = str(cur.get("requested_by") or "").strip()
            cur_sha = str(cur.get("target_sha") or "").strip()
            ts_epoch = _parse_iso_epoch(cur.get("updated_at") or cur.get("requested_at"))
            age_s = (now_dt.timestamp() - ts_epoch) if ts_epoch is not None else None
            is_fresh = age_s is not None and -60.0 <= age_s <= float(max_age_seconds)
            if is_fresh:
                if owner in AUTHORIZED_COORDINATOR_OWNERS and cur_sha == sha and cur.get("release_mode") != "verifier_gated":
                    adopted = True
                    adopted_owner = owner
                    inherited_tx_id = str(cur.get("tx_id") or "").strip()
                    for k in ("sync_target", "approved_by", "cycle_ids", "titles", "batch_merge", "git_push", "last_deployed"):
                        if k in cur:
                            preserved_fields[k] = cur[k]
                else:
                    raise RuntimeError(
                        f"Active foreign or mismatched deploy barrier at {bp}: "
                        f"status={status!r} requested_by={owner!r} target_sha={cur_sha!r} expected_sha={sha!r}"
                    )
            else:
                # NEVER silently overwrite a stale active barrier based on age!
                # Transition it to `failed` (recovery_required=True) and reject normal acquisition.
                failed_stale = {
                    **cur,
                    "status": "failed",
                    "recovery_required": True,
                    "expired_stale_at": now_iso,
                    "last_error": f"stale_active_barrier_requires_explicit_recovery(owner={owner!r})",
                    "updated_at": now_iso,
                }
                failed_stale.pop("owner_token", None)
                write_barrier_atomic_locked(bp, failed_stale)
                raise RuntimeError(
                    f"Stale active deploy barrier at {bp} (owner={owner!r}, tx_id={cur.get('tx_id')!r}) "
                    f"marked FAILED; explicit recovery via recover_failed_deploy_barrier() is required."
                )

        tx_id = inherited_tx_id or f"dtx_{secrets.token_hex(12)}"
        owner_token = secrets.token_hex(24)
        owner_token_hash = _hash_owner_token(owner_token)
        payload = {
            "status": "deploying",
            "tx_id": tx_id,
            "owner_token_hash": owner_token_hash,
            "release_mode": "verifier_gated",
            "target_sha": sha,
            "sync_target": preserved_fields.get("sync_target") or "local",
            "requested_by": adopted_owner if adopted else "safe_reload_cli",
            "reason": "Coordinated graceful deploy via safe-reload-dashboard.sh",
            "parties_notified": list(DEFAULT_PARTIES),
            "requested_at": str(cur.get("requested_at") or now_iso) if adopted else now_iso,
            "updated_at": now_iso,
            "last_deployed": preserved_fields.get("last_deployed") or cur.get("last_deployed"),
        }
        for k in ("approved_by", "cycle_ids", "titles", "batch_merge", "git_push"):
            if k in preserved_fields:
                payload[k] = preserved_fields[k]

        write_barrier_atomic_locked(bp, payload)
        verified = _read_barrier_raw_locked(bp, strict=True)
        if (
            verified.get("status") != "deploying"
            or verified.get("tx_id") != tx_id
            or not hmac.compare_digest(str(verified.get("owner_token_hash") or ""), owner_token_hash)
            or verified.get("target_sha") != sha
            or verified.get("release_mode") != "verifier_gated"
        ):
            raise RuntimeError(f"Deploy barrier read-back verification mismatch: {verified!r}")
        return {
            "ok": True,
            "wrote_barrier": True,
            "adopted": adopted,
            "tx_id": tx_id,
            "owner_token": owner_token,
            "owner": payload["requested_by"],
        }


def recover_failed_deploy_barrier(
    barrier_path: Path | str,
    *,
    actor_id: str,
    reason: str,
    owner_liveness_confirmed_dead: bool,
) -> dict[str, Any]:
    """Explicit, audited operator recovery for a `failed` (or corrupt) deploy barrier.

    Refuses recovery unless an explicit `actor_id`, non-empty `reason`, AND
    `owner_liveness_confirmed_dead=True` are provided. Refuses to recover a fresh active
    `draining`/`deploying` barrier owned by a live deployment.
    """
    act = str(actor_id or "").strip()
    rsn = str(reason or "").strip()
    if not act:
        raise ValueError("Explicit operator actor_id is required to recover a failed deploy barrier")
    if not rsn:
        raise ValueError("Explicit recovery reason is required to recover a failed deploy barrier")
    if owner_liveness_confirmed_dead is not True:
        raise ValueError("owner_liveness_confirmed_dead=True is required before recovering a failed deploy barrier")

    now_iso = utc_now_iso()
    with barrier_file_lock(barrier_path) as bp:
        cur = _read_barrier_raw_locked(bp, strict=False)
        status = str(cur.get("status") or "idle").strip().lower()
        if status != "failed" or cur.get("recovery_required") is not True:
            raise RuntimeError(
                f"Refusing recovery of non-failed deploy barrier (status={status!r}, "
                f"recovery_required={cur.get('recovery_required')!r}, tx_id={cur.get('tx_id')!r}); "
                f"only failed barriers with recovery_required=True may be recovered."
            )
        rec = {
            "actor_id": act,
            "reason": rsn[:300],
            "recovered_tx_id": str(cur.get("tx_id") or ""),
            "previous_status": status,
            "previous_error": str(cur.get("last_error") or ""),
            "owner_liveness_confirmed_dead": True,
            "recovered_at": now_iso,
        }
        payload = {
            "status": "idle",
            "updated_at": now_iso,
            "last_recovery": rec,
            "last_deployed": cur.get("last_deployed"),
        }
        write_barrier_atomic_locked(bp, payload)
        return {"ok": True, "status": "idle", "last_recovery": rec}


def _verify_owner_token_hash(cur: dict[str, Any], owner_token: str) -> bool:
    stored_hash = str(cur.get("owner_token_hash") or "").strip()
    if not stored_hash or not str(owner_token or "").strip():
        return False
    return hmac.compare_digest(stored_hash, _hash_owner_token(owner_token))


def release_cli_deploy_barrier(
    barrier_path: Path | str,
    *,
    tx_id: str,
    owner_token: str,
    deployed_sha: str,
    live_pid: int,
    live_start_sig: str,
    replacement_validator: Callable[[int, str], bool],
    boot_id: str = "",
) -> dict[str, Any]:
    """Release a verifier-gated deploy barrier ONLY after authenticated `/api/healthz` AND mandatory final replacement identity check.

    Inside the exclusive cross-process barrier lock:
      1. Requires non-empty `tx_id`, `owner_token`, `live_start_sig`, AND callable `replacement_validator` (non-optional!).
      2. Verifies exact `tx_id` AND `sha256(owner_token) == owner_token_hash`.
      3. Verifies non-empty `deployed_sha == cur["target_sha"]` (rejects SHA mismatch & marks barrier `failed`).
      4. Re-verifies `replacement_validator(live_pid, live_start_sig)` immediately before writing `idle`;
         if the replacement died or changed identity, marks the barrier `status = "failed"` (`recovery_required = True`)
         and raises `RuntimeError`!
    """
    if not str(tx_id or "").strip() or not str(owner_token or "").strip():
        raise ValueError("tx_id and owner_token are required to release deploy barrier")
    if not callable(replacement_validator):
        raise ValueError("replacement_validator callable is mandatory to release deploy barrier")
    sig = str(live_start_sig or "").strip()
    if not sig:
        raise ValueError("live_start_sig is mandatory to release deploy barrier")
    dep_sha = str(deployed_sha or "").strip()
    now_iso = utc_now_iso()
    with barrier_file_lock(barrier_path) as bp:
        cur = _read_barrier_raw_locked(bp, strict=True)
        if str(cur.get("status") or "idle") not in ("draining", "deploying"):
            raise RuntimeError(f"Cannot release deploy barrier in status={cur.get('status')!r}")
        if str(cur.get("tx_id") or "") != tx_id or not _verify_owner_token_hash(cur, owner_token):
            raise RuntimeError("Deploy barrier release rejected: tx_id or owner_token mismatch")

        target_sha = str(cur.get("target_sha") or "").strip()
        if not dep_sha or not target_sha or dep_sha != target_sha:
            failed_payload = {
                **cur,
                "status": "failed",
                "recovery_required": True,
                "last_error": f"release_sha_mismatch(deployed={dep_sha!r}, target={target_sha!r})",
                "failed_at": now_iso,
                "updated_at": now_iso,
            }
            write_barrier_atomic_locked(bp, failed_payload)
            raise RuntimeError(
                f"Deploy barrier release rejected: deployed_sha={dep_sha!r} != target_sha={target_sha!r}"
            )

        if not replacement_validator(int(live_pid), sig):
            failed_payload = {
                **cur,
                "status": "failed",
                "recovery_required": True,
                "last_error": f"replacement_identity_lost_before_release(pid={int(live_pid)})",
                "failed_at": now_iso,
                "updated_at": now_iso,
            }
            write_barrier_atomic_locked(bp, failed_payload)
            raise RuntimeError(
                f"Deploy barrier release aborted: replacement server PID {int(live_pid)} died or changed identity before release"
            )

        req_by = str(cur.get("requested_by") or "safe_reload_cli")
        raw_target = str(cur.get("sync_target") or "").strip().lower()
        sync_target = raw_target or ("local" if req_by == "safe_reload_cli" else "kaizen")
        rec = {
            "sha": dep_sha,
            "tx_id": tx_id,
            "pid": int(live_pid),
            "start_sig": str(live_start_sig or ""),
            "boot_id": str(boot_id or ""),
            "sync_target": sync_target,
            "requested_by": req_by,
            "approved_by": str(cur.get("approved_by") or ""),
            "cycle_ids": list(cur.get("cycle_ids") or []),
            "titles": list(cur.get("titles") or []),
            "batch_merge": cur.get("batch_merge"),
            "git_push": cur.get("git_push"),
            "deployed_at": now_iso,
            "verified_healthz": True,
            "boot_cleared": True,
        }
        payload = {
            "status": "idle",
            "updated_at": now_iso,
            "last_deployed": rec,
        }
        write_barrier_atomic_locked(bp, payload)
        return dict(payload)


def abort_or_fail_cli_deploy_barrier(
    barrier_path: Path | str,
    *,
    tx_id: str,
    owner_token: str,
    stop_attempted: bool,
    old_server_still_alive: bool,
    error: str = "",
) -> dict[str, Any]:
    """Handle reload failure safely without ever clearing an active barrier after a stop/mutation.

    - Pre-stop abort (`not stop_attempted` AND `old_server_still_alive`): safely returns barrier to `idle`.
    - Any failure after stop attempt (quiescence timeout, bootstrap failure, health check failure, or dead old server):
      KEEPS barrier ACTIVE in `status = "failed"` (`recovery_required = True`) with `last_error` so all
      coordinated parties stay paused until explicit recovery succeeds.
    """
    if not str(tx_id or "").strip() or not str(owner_token or "").strip():
        raise ValueError("tx_id and owner_token are required to abort/fail deploy barrier")
    now_iso = utc_now_iso()
    err_msg = str(error or "reload_aborted")[:300]
    with barrier_file_lock(barrier_path) as bp:
        cur = _read_barrier_raw_locked(bp, strict=True)
        if str(cur.get("tx_id") or "") != tx_id or not _verify_owner_token_hash(cur, owner_token):
            raise RuntimeError("Deploy barrier abort/fail rejected: tx_id or owner_token mismatch")
        if (not stop_attempted) and old_server_still_alive:
            payload = {
                "status": "idle",
                "updated_at": now_iso,
                "last_error": err_msg,
                "last_deployed": cur.get("last_deployed"),
            }
            write_barrier_atomic_locked(bp, payload)
            return {"ok": True, "preserved_active": False, "status": "idle"}

        payload = {
            **cur,
            "status": "failed",
            "recovery_required": True,
            "last_error": err_msg,
            "failed_at": now_iso,
            "updated_at": now_iso,
        }
        write_barrier_atomic_locked(bp, payload)
        return {"ok": True, "preserved_active": True, "status": "failed"}


def resolve_deploy_barrier_path(
    *,
    env_override: str | None = None,
    storage_volume: Path | str | None = None,
) -> Path:
    """Single canonical resolver for the Factory-wide deploy barrier path.

    Shared by `DeployCoordinator`, `StorageGuardConfig`, `ControlPlaneRuntime`,
    `FactoryMetaDirector`, `ResourceIntelligence`, `dashboard_reload_guard`,
    and `safe-reload-dashboard.sh`. Always resolves to `SF_DEPLOY_BARRIER_FILE`
    when explicitly set, otherwise `<SF_STORAGE_VOLUME>/System/Temp/sf-deploy-barrier.json`.
    """
    raw_env = (
        str(env_override).strip()
        if env_override is not None
        else str(os.environ.get("SF_DEPLOY_BARRIER_FILE") or "").strip()
    )
    if raw_env:
        return _normalize_barrier_path(raw_env)
    vol = Path(
        str(storage_volume).strip()
        if storage_volume is not None and str(storage_volume).strip()
        else (os.environ.get("SF_STORAGE_VOLUME") or DEFAULT_STORAGE_VOLUME)
    )
    return _normalize_barrier_path(vol / "System" / "Temp" / "sf-deploy-barrier.json")


class DeployCoordinator:
    """Thread-safe & cross-process flock-coordinated deploy drain barrier stored on WD_BLACK."""

    def __init__(
        self,
        *,
        barrier_path: Path | None = None,
        ttl_seconds: float = DEFAULT_BARRIER_TTL_SECONDS,
        max_age_seconds: float = DEFAULT_BARRIER_MAX_AGE_SECONDS,
        max_revert_retries: int = DEFAULT_MAX_REVERT_RETRIES,
    ) -> None:
        self.barrier_path = (
            _normalize_barrier_path(barrier_path)
            if barrier_path is not None
            else resolve_deploy_barrier_path()
        )
        self.ttl_seconds = max(60.0, float(ttl_seconds))
        self.max_age_seconds = max(self.ttl_seconds, float(max_age_seconds))
        self.max_revert_retries = max(1, int(max_revert_retries))
        self._lock = threading.Lock()
        self._on_party_idle_callbacks: list[Callable[[str], None]] = []
        self._last_deployed: dict[str, Any] | None = None

    def register_idle_callback(self, cb: Callable[[str], None]) -> None:
        with self._lock:
            if cb not in self._on_party_idle_callbacks:
                self._on_party_idle_callbacks.append(cb)

    def _read_disk_locked(self, *, strict: bool = False) -> dict[str, Any]:
        """Fail-closed disk read: NEVER converts unreadable/corrupt or stale active barriers into `idle`!"""
        data = _read_barrier_raw_locked(self.barrier_path, strict=strict)
        if not data:
            return {}
        st = str(data.get("status") or "idle")
        if st in ("draining", "deploying"):
            now_epoch = time.time()
            ts = _parse_iso_epoch(data.get("updated_at") or data.get("requested_at"))
            req_ts = _parse_iso_epoch(data.get("requested_at"))
            is_vg = data.get("release_mode") == "verifier_gated"
            timestamp_malformed = (not is_vg) and (ts is None or req_ts is None)
            heartbeat_expired = ts is not None and (now_epoch - ts) > self.ttl_seconds
            abs_age_expired = (
                not is_vg
                and req_ts is not None
                and (now_epoch - req_ts) > self.max_age_seconds
            )
            if heartbeat_expired or abs_age_expired or timestamp_malformed:
                now_iso = utc_now_iso()
                if heartbeat_expired:
                    reason_code = "barrier_ttl_expired_recovery_required"
                elif abs_age_expired:
                    reason_code = "barrier_max_age_expired_recovery_required"
                else:
                    reason_code = "barrier_timestamp_malformed_recovery_required"
                failed = {
                    **data,
                    "status": "failed",
                    "recovery_required": True,
                    "expired_stale_at": now_iso,
                    "last_error": reason_code,
                    "updated_at": now_iso,
                }
                write_barrier_atomic_locked(self.barrier_path, failed)
                return failed
        return data

    def is_draining(self) -> bool:
        """Return True whenever a coordinated factory deploy is draining, executing, failed, or unreadable (fail-closed)."""
        with self._lock, barrier_file_lock(self.barrier_path):
            data = self._read_disk_locked(strict=False)
            return str(data.get("status") or "idle") in ("draining", "deploying", "failed")

    def request_deploy(
        self,
        *,
        target_sha: str,
        requested_by: str = "kaizen_director",
        cycle_id: str = "",
        title: str = "",
        reason: str = "",
        sync_target: str = "kaizen",
        merge_pending: bool = False,
        approved_by: str = "",
        project_slug: str = "factory",
    ) -> dict[str, Any]:
        """Broadcast a factory-wide deploy drain notice under the shared inter-process barrier lock."""
        norm_target = "main" if str(sync_target or "").strip().lower() == "main" else "kaizen"
        now = utc_now_iso()
        with self._lock, barrier_file_lock(self.barrier_path):
            cur = self._read_disk_locked(strict=True)
            cur_status = str(cur.get("status") or "idle")
            if cur_status == "failed":
                raise RuntimeError(
                    f"Cannot request new deploy while barrier is in FAILED recovery state "
                    f"(tx_id={cur.get('tx_id')!r}, last_error={cur.get('last_error')!r})"
                )
            if cur_status in ("draining", "deploying") and cur.get("release_mode") == "verifier_gated":
                raise RuntimeError(
                    f"Cannot overwrite active verifier-gated CLI deploy barrier (tx_id={cur.get('tx_id')!r})"
                )
            if cur_status in ("draining", "deploying"):
                cycle_ids = list(cur.get("cycle_ids") or [])
                titles = list(cur.get("titles") or [])
                if cycle_id and cycle_id not in cycle_ids:
                    cycle_ids.append(cycle_id)
                if title and title[:120] not in titles:
                    titles.append(title[:120])
                existing_target = "main" if str(cur.get("sync_target") or "").strip().lower() == "main" else "kaizen"
                merged_target = "main" if (existing_target == "main" or norm_target == "main") else "kaizen"
                payload = {
                    **cur,
                    "status": cur_status,
                    "tx_id": str(cur.get("tx_id") or f"dtx_{secrets.token_hex(12)}"),
                    "owner_token_hash": str(cur.get("owner_token_hash") or _hash_owner_token(secrets.token_hex(24))),
                    "target_sha": target_sha or cur.get("target_sha") or "",
                    "sync_target": merged_target,
                    "merge_pending": bool(cur.get("merge_pending") or merge_pending),
                    "approved_by": str(approved_by or cur.get("approved_by") or ""),
                    "project_slug": str(project_slug or cur.get("project_slug") or "factory"),
                    "reason": str(reason or cur.get("reason") or "")[:240],
                    "cycle_ids": cycle_ids,
                    "titles": titles,
                    "updated_at": now,
                }
                payload.pop("owner_token", None)
            else:
                default_reason = (
                    "Lượt nghỉ đồng bộ: gộp tổng → main, Deploy & Push origin/main"
                    if norm_target == "main"
                    else "Lượt nghỉ đồng bộ: Deploy & Push nhánh kaizen lên GitHub"
                )
                payload = {
                    "status": "draining",
                    "tx_id": f"dtx_{secrets.token_hex(12)}",
                    "owner_token_hash": _hash_owner_token(secrets.token_hex(24)),
                    "target_sha": str(target_sha or ""),
                    "requested_by": str(requested_by or "kaizen_director"),
                    "sync_target": norm_target,
                    "merge_pending": bool(merge_pending),
                    "approved_by": str(approved_by or ""),
                    "project_slug": str(project_slug or "factory"),
                    "reason": str(reason or default_reason)[:240],
                    "cycle_ids": [cycle_id] if cycle_id else [],
                    "titles": [title[:120]] if title else [],
                    "parties_notified": list(DEFAULT_PARTIES),
                    "requested_at": now,
                    "updated_at": now,
                    "last_deployed": cur.get("last_deployed") or self._last_deployed,
                }
            write_barrier_atomic_locked(self.barrier_path, payload)
            return dict(payload)

    def record_sync_progress(
        self,
        *,
        target_sha: str = "",
        batch_merge: dict[str, Any] | None = None,
        git_push: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist pre-restart batch-merge & GitHub push results onto the barrier file under shared flock."""
        now = utc_now_iso()
        with self._lock, barrier_file_lock(self.barrier_path):
            cur = self._read_disk_locked(strict=True)
            if cur.get("release_mode") == "verifier_gated":
                raise RuntimeError("Cannot mutate verifier-gated CLI deploy barrier")
            if target_sha:
                cur["target_sha"] = str(target_sha)
            if batch_merge is not None:
                cur["batch_merge"] = dict(batch_merge)
            if git_push is not None:
                cur["git_push"] = dict(git_push)
            cur["updated_at"] = now
            write_barrier_atomic_locked(self.barrier_path, cur)
            return dict(cur)

    def mark_deploying(self) -> dict[str, Any] | None:
        """Transition barrier from `draining` -> `deploying` atomically (returns None if already deploying/idle)."""
        now = utc_now_iso()
        with self._lock, barrier_file_lock(self.barrier_path):
            cur = self._read_disk_locked(strict=True)
            if str(cur.get("status") or "idle") != "draining":
                return None
            cur["status"] = "deploying"
            cur["deploy_started_at"] = now
            cur["updated_at"] = now
            write_barrier_atomic_locked(self.barrier_path, cur)
            return dict(cur)

    def revert_to_draining(self, *, error: str = "", max_retries: int | None = None) -> dict[str, Any]:
        """Revert `deploying` -> `draining` cleanly up to `max_retries`; transition to `failed` on repeated reload failure."""
        now = utc_now_iso()
        cap = self.max_revert_retries if max_retries is None else max(1, int(max_retries))
        with self._lock, barrier_file_lock(self.barrier_path):
            cur = self._read_disk_locked(strict=True)
            if cur.get("release_mode") == "verifier_gated":
                return dict(cur)
            if str(cur.get("status") or "idle") in ("draining", "deploying"):
                retries = int(cur.get("retry_count") or 0) + 1
                cur["retry_count"] = retries
                cur["updated_at"] = now
                if retries >= cap:
                    cur["status"] = "failed"
                    cur["recovery_required"] = True
                    cur["last_error"] = f"max_reload_retries_exceeded({retries}): {str(error or '')[:180]}"
                else:
                    cur["status"] = "draining"
                    cur["last_error"] = str(error or "")[:240]
                write_barrier_atomic_locked(self.barrier_path, cur)
            return dict(cur)

    def cancel_deploy(self, *, error: str = "") -> dict[str, Any]:
        """Clear an active coordinator barrier without marking a successful deploy (refuses verifier-gated CLI barriers)."""
        now = utc_now_iso()
        with self._lock, barrier_file_lock(self.barrier_path):
            cur = self._read_disk_locked(strict=True)
            if cur.get("release_mode") == "verifier_gated" and str(cur.get("status") or "") in ("draining", "deploying"):
                raise RuntimeError("Cannot cancel active verifier-gated CLI deploy barrier without owner_token")
            payload = {
                "status": "idle",
                "updated_at": now,
                "last_error": str(error or "")[:240],
                "last_deployed": cur.get("last_deployed") or self._last_deployed,
            }
            write_barrier_atomic_locked(self.barrier_path, payload)
            return dict(payload)

    def mark_deployed(
        self,
        *,
        deployed_sha: str = "",
        result: dict[str, Any] | None = None,
        batch_merge: dict[str, Any] | None = None,
        git_push: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Clear coordinator barrier after a successful deploy and record last_deployed telemetry."""
        now = utc_now_iso()
        with self._lock, barrier_file_lock(self.barrier_path):
            cur = self._read_disk_locked(strict=True)
            if cur.get("release_mode") == "verifier_gated" and str(cur.get("status") or "") in ("draining", "deploying"):
                raise RuntimeError("Cannot mark_deployed on active verifier-gated CLI barrier")
            rec = {
                "sha": deployed_sha or str(cur.get("target_sha") or ""),
                "tx_id": str(cur.get("tx_id") or ""),
                "sync_target": str(cur.get("sync_target") or "kaizen"),
                "approved_by": str(cur.get("approved_by") or ""),
                "cycle_ids": list(cur.get("cycle_ids") or []),
                "titles": list(cur.get("titles") or []),
                "batch_merge": dict(batch_merge) if batch_merge is not None else cur.get("batch_merge"),
                "git_push": dict(git_push) if git_push is not None else cur.get("git_push"),
                "deployed_at": now,
                "result": result or {"ok": True},
            }
            self._last_deployed = rec
            payload = {
                "status": "idle",
                "updated_at": now,
                "last_deployed": rec,
            }
            write_barrier_atomic_locked(self.barrier_path, payload)
            return dict(rec)

    def clear_on_boot(self, *, current_sha: str = "", expected_tx_id: str = "") -> dict[str, Any]:
        """Called by fresh server process on startup: clears ONLY a verified matching non-verifier-gated deploy."""
        cur_sha = str(current_sha or "").strip()
        exp_tx = str(expected_tx_id or os.environ.get("SF_DEPLOY_TX_ID") or "").strip()
        now_iso = utc_now_iso()
        with self._lock, barrier_file_lock(self.barrier_path):
            cur = self._read_disk_locked(strict=False)
            st = str(cur.get("status") or "idle")
            if st == "failed":
                return dict(cur)
            if st == "draining":
                updated = {
                    **cur,
                    "recovery_required": True,
                    "last_error": "unexpected_boot_during_draining",
                    "updated_at": now_iso,
                }
                write_barrier_atomic_locked(self.barrier_path, updated)
                return dict(updated)
            if st == "deploying":
                if cur.get("release_mode") == "verifier_gated":
                    updated = {
                        **cur,
                        "boot_seen_pid": os.getpid(),
                        "boot_seen_sha": cur_sha,
                        "updated_at": now_iso,
                    }
                    write_barrier_atomic_locked(self.barrier_path, updated)
                    return dict(updated)

                target_sha = str(cur.get("target_sha") or "").strip()
                bar_tx = str(cur.get("tx_id") or "").strip()
                if not target_sha or not cur_sha or cur_sha != target_sha:
                    updated = {
                        **cur,
                        "recovery_required": True,
                        "last_error": f"unexpected_boot_sha_mismatch(boot={cur_sha!r}, target={target_sha!r})",
                        "updated_at": now_iso,
                    }
                    write_barrier_atomic_locked(self.barrier_path, updated)
                    return dict(updated)
                if bar_tx and exp_tx != bar_tx:
                    updated = {
                        **cur,
                        "recovery_required": True,
                        "last_error": f"unexpected_boot_tx_mismatch(expected={bar_tx!r}, got={exp_tx!r})",
                        "updated_at": now_iso,
                    }
                    write_barrier_atomic_locked(self.barrier_path, updated)
                    return dict(updated)

                req_by = str(cur.get("requested_by") or "")
                raw_target = str(cur.get("sync_target") or "").strip().lower()
                sync_target = raw_target or ("local" if req_by == "safe_reload_cli" else "kaizen")
                rec = {
                    "sha": cur_sha,
                    "tx_id": bar_tx,
                    "sync_target": sync_target,
                    "requested_by": req_by,
                    "approved_by": str(cur.get("approved_by") or ""),
                    "cycle_ids": list(cur.get("cycle_ids") or []),
                    "titles": list(cur.get("titles") or []),
                    "batch_merge": cur.get("batch_merge"),
                    "git_push": cur.get("git_push"),
                    "deployed_at": now_iso,
                    "boot_cleared": True,
                }
                self._last_deployed = rec
                payload = {
                    "status": "idle",
                    "updated_at": now_iso,
                    "last_deployed": rec,
                }
                write_barrier_atomic_locked(self.barrier_path, payload)
                return dict(payload)
            if cur.get("last_deployed") and not self._last_deployed:
                self._last_deployed = dict(cur["last_deployed"])
            return dict(cur)

    def notify_party_idle(self, party_name: str) -> None:
        """Called when a subsystem finishes an active turn so coordinated deploy can fire immediately."""
        if not self.is_draining():
            return
        with self._lock:
            cbs = list(self._on_party_idle_callbacks)
        for cb in cbs:
            try:
                cb(party_name)
            except Exception:
                pass

    def get_status(self, *, active_counts: dict[str, int] | None = None) -> dict[str, Any]:
        with self._lock, barrier_file_lock(self.barrier_path):
            cur = self._read_disk_locked()
            last_dep = cur.get("last_deployed") or self._last_deployed
        st = str(cur.get("status") or "idle")
        active = st in ("draining", "deploying", "failed")
        counts = dict(active_counts or {})
        waiting_on = [f"{k} ({int(v)})" for k, v in counts.items() if int(v or 0) > 0]
        return {
            "active": active,
            "status": st,
            "tx_id": str(cur.get("tx_id") or "") if active else "",
            "recovery_required": bool(cur.get("recovery_required")) if active else False,
            "target_sha": str(cur.get("target_sha") or "") if active else "",
            "requested_by": str(cur.get("requested_by") or "") if active else "",
            "sync_target": str(cur.get("sync_target") or "kaizen") if active else "",
            "merge_pending": bool(cur.get("merge_pending")) if active else False,
            "approved_by": str(cur.get("approved_by") or "") if active else "",
            "project_slug": str(cur.get("project_slug") or "factory") if active else "",
            "reason": str(cur.get("reason") or "") if active else "",
            "cycle_ids": list(cur.get("cycle_ids") or []) if active else [],
            "titles": list(cur.get("titles") or []) if active else [],
            "batch_merge": cur.get("batch_merge") if active else None,
            "git_push": cur.get("git_push") if active else None,
            "parties_notified": list(cur.get("parties_notified") or DEFAULT_PARTIES) if active else [],
            "requested_at": str(cur.get("requested_at") or "") if active else "",
            "updated_at": str(cur.get("updated_at") or "") if active else "",
            "retry_count": int(cur.get("retry_count") or 0) if active else 0,
            "waiting_on": waiting_on if active else [],
            "active_counts": counts,
            "ready_to_deploy": bool(active and st == "draining" and not waiting_on),
            "last_error": str(cur.get("last_error") or ""),
            "last_deployed": dict(last_dep) if isinstance(last_dep, dict) else None,
        }
