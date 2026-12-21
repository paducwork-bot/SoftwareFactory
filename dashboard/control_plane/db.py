"""SQLite WAL Control Plane persistence engine (v4.0.1).

Features:
  - Strict WD_BLACK Volume Identity Guard BEFORE opening any SQLite handle
  - PRAGMA foreign_keys = ON, journal_mode = WAL, synchronous = FULL, busy_timeout = 5000
  - Progressive idempotent schema migrations (migrations/001_phase1_foundation.sql)
  - Atomic BEGIN IMMEDIATE transactions with lock retry for multi-thread safety
  - Feature-level execution_locks (shared_read + exclusive_write + lease reclamation)
  - Safe online backups via sqlite3.Connection.backup() API
  - Manifest sync reusing scripts/factory_health.parse_factory_manifest()
"""

from __future__ import annotations

import json
import os
import queue
import re
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    _fcntl = None

from .contracts import (
    DiskHeadroomMode,
    ExecutionStatus,
    InvalidStateTransitionError,
    LockConflictError,
    LockMode,
    TERMINAL_EXECUTION_STATUSES,
    VALID_EXECUTION_TRANSITIONS,
    WorkItemStatus,
    new_id,
    utc_now_iso,
)
from .storage_guard import StorageGuard

DIRECTOR_SINGLETON_LEASE_KEY = "singleton:kaizen_director"
DIRECTOR_SLOT_LEASE_PREFIX = "kaizen_director:slot:"

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
_MIGRATION_RE = re.compile(r"^(\d+)_(.+)\.sql$")


def _add_seconds_iso(seconds: int | float) -> str:
    dt = datetime.now(timezone.utc) + timedelta(seconds=float(seconds))
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _add_seconds_from_iso(base_iso: str, seconds: int | float) -> str:
    raw = str(base_iso or "").strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except ValueError:
        dt = datetime.now(timezone.utc)
    return (dt + timedelta(seconds=float(seconds))).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _default_host_boot_id() -> str:
    try:
        from .run_shim import get_host_boot_id

        return str(get_host_boot_id() or "").strip()
    except Exception:
        return ""


class ExecutionLeaseHeartbeat:
    """Background heartbeat thread that keeps a set of SQLite execution leases alive."""

    def __init__(
        self,
        db: "ControlPlaneDB",
        *,
        keys: list[str] | tuple[str, ...],
        holder_id: str,
        ttl_seconds: int | float = 300,
        interval_seconds: float | None = None,
        host_boot_id: str | None = None,
    ) -> None:
        self.db = db
        self.keys = sorted({str(k).strip() for k in keys if str(k).strip()})
        self.holder_id = str(holder_id)
        self.ttl_seconds = max(0.2, float(ttl_seconds))
        self.interval_seconds = (
            max(0.05, float(interval_seconds))
            if interval_seconds is not None
            else max(0.1, min(60.0, self.ttl_seconds / 3.0))
        )
        self.host_boot_id = host_boot_id
        self._stop_ev = threading.Event()
        self.lost_event = threading.Event()
        self.renew_count = 0
        self.last_error = ""
        self._thread: threading.Thread | None = None

    def start(self) -> "ExecutionLeaseHeartbeat":
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop_ev.clear()

        def _beat() -> None:
            while not self._stop_ev.wait(timeout=self.interval_seconds):
                if self._stop_ev.is_set():
                    break
                try:
                    res = self.db.renew_execution_leases(
                        self.keys,
                        self.holder_id,
                        ttl_seconds=self.ttl_seconds,
                        host_boot_id=self.host_boot_id,
                    )
                    if res.get("renewed"):
                        self.renew_count += 1
                    else:
                        self.last_error = str(res.get("reason") or "lease_lost")
                        self.lost_event.set()
                        break
                except Exception as exc:
                    self.last_error = str(exc)[:200]
                    # Keep trying until TTL or stop, unless DB explicitly closed
                    if isinstance(exc, sqlite3.ProgrammingError):
                        self.lost_event.set()
                        break

        self._thread = threading.Thread(
            target=_beat,
            daemon=True,
            name=f"LeaseHB-{self.holder_id[-8:]}",
        )
        self._thread.start()
        return self

    def is_valid(self) -> bool:
        if self.lost_event.is_set():
            return False
        try:
            ok = self.db.verify_execution_leases(
                self.keys,
                self.holder_id,
                host_boot_id=self.host_boot_id,
            )
            if not ok:
                self.lost_event.set()
            return ok
        except Exception:
            return False

    def stop(self) -> None:
        self._stop_ev.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=max(0.5, min(2.0, self.interval_seconds + 0.5)))


class ControlPlaneDB:
    """Thread-safe SQLite WAL store for SoftwareFactory Execution Control Plane."""

    def __init__(
        self,
        storage_guard: StorageGuard | None = None,
        *,
        db_path: Path | str | None = None,
        migrations_dir: Path | None = None,
    ) -> None:
        self.guard = storage_guard or StorageGuard()
        self.db_path = Path(db_path) if db_path is not None else self.guard.config.db_path
        self.migrations_dir = migrations_dir or MIGRATIONS_DIR
        self._init_lock = threading.Lock()
        self._migrated = False
        self._local = threading.local()
        self._pool_lock = threading.Lock()
        self._closed = False
        self._pool_maxsize = 16
        self._idle_pool: queue.LifoQueue[tuple[sqlite3.Connection, str]] = queue.LifoQueue(
            maxsize=self._pool_maxsize
        )
        self._pooled_conns: set[sqlite3.Connection] = set()
        self._conn_locks: dict[int, threading.RLock] = {}
        self._conn_txn_depth: dict[int, int] = {}
        self._conn_inodes: dict[int, tuple[int, int]] = {}
        self._wal_configured_path: str | None = None
        self._work_items_cols_cache: set[str] | None = None
        self._chat_jobs_cols_cache: set[str] | None = None

    def _is_file_backed(self) -> bool:
        s = str(self.db_path)
        return bool(s) and s != ":memory:" and not s.startswith("file:")

    def _current_db_inode(self) -> tuple[int, int] | None:
        if not self._is_file_backed():
            return None
        try:
            st = os.stat(self.db_path)
            return (int(st.st_dev), int(st.st_ino))
        except OSError:
            return None

    @contextmanager
    def _maint_shared_lock(self) -> Iterator[None]:
        """Coordinate shared `LOCK_SH` on `<db_path>.maint.lock` with `sf_db_maintenance.restore_database()`.

        Nested checkouts on the same thread reuse the outer lock without re-acquiring,
        preventing deadlock while ensuring `restore_database()` (`LOCK_EX`) cannot swap the
        DB file mid-transaction or mid-query.
        """
        if _fcntl is None or not self._is_file_backed():
            yield
            return
        cur_depth = int(getattr(self._local, "maint_lock_depth", 0))
        if cur_depth > 0:
            self._local.maint_lock_depth = cur_depth + 1
            try:
                yield
            finally:
                self._local.maint_lock_depth = max(0, int(getattr(self._local, "maint_lock_depth", 1)) - 1)
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        target = self.db_path.resolve()
        lock_path = target.with_name(target.name + ".maint.lock")
        with lock_path.open("a+b") as lock_fh:
            _fcntl.flock(lock_fh.fileno(), _fcntl.LOCK_SH)
            self._local.maint_lock_depth = 1
            try:
                yield
            finally:
                self._local.maint_lock_depth = 0
                try:
                    _fcntl.flock(lock_fh.fileno(), _fcntl.LOCK_UN)
                except OSError:
                    pass

    def _get_conn_lock(self, conn: sqlite3.Connection) -> threading.RLock:
        cid = id(conn)
        with self._pool_lock:
            lk = self._conn_locks.get(cid)
            if lk is None:
                lk = threading.RLock()
                self._conn_locks[cid] = lk
            return lk

    def _close_single_conn(self, conn: sqlite3.Connection) -> None:
        with self._pool_lock:
            self._pooled_conns.discard(conn)
            lk = self._conn_locks.pop(id(conn), None)
            self._conn_txn_depth.pop(id(conn), None)
            self._conn_inodes.pop(id(conn), None)
        try:
            if lk is not None:
                with lk:
                    conn.close()
            else:
                conn.close()
        except sqlite3.Error:
            pass

    def _checkout_conn(self) -> sqlite3.Connection:
        """Checkout a SQLite WAL connection from the bounded pool (re-entrant per thread, inode-aware)."""
        target_str = str(self.db_path)
        cur_inode = self._current_db_inode()
        with self._pool_lock:
            if self._closed:
                raise sqlite3.ProgrammingError("Database is closed")

        active_conn: sqlite3.Connection | None = getattr(self._local, "active_conn", None)
        active_path: str | None = getattr(self._local, "active_path", None)
        if active_conn is not None and active_path == target_str:
            with self._pool_lock:
                still_tracked = (not self._closed) and (active_conn in self._pooled_conns)
                active_ino = self._conn_inodes.get(id(active_conn))
            inode_changed = bool(cur_inode is not None and active_ino is not None and active_ino != cur_inode)
            if still_tracked and not inode_changed:
                self._local.checkout_depth = int(getattr(self._local, "checkout_depth", 0)) + 1
                return active_conn
            # Stale reference (closed concurrently or underlying DB file replaced on disk)
            self._local.active_conn = None
            self._local.active_path = None
            self._local.checkout_depth = 0
            if inode_changed:
                self._close_single_conn(active_conn)
                self._wal_configured_path = None
            with self._pool_lock:
                if self._closed:
                    raise sqlite3.ProgrammingError("Database is closed")

        conn: sqlite3.Connection | None = None
        while True:
            try:
                cand, cand_path = self._idle_pool.get_nowait()
            except queue.Empty:
                break
            if cand_path != target_str:
                self._close_single_conn(cand)
                continue
            with self._pool_lock:
                cand_ino = self._conn_inodes.get(id(cand))
                inode_stale = bool(cur_inode is not None and cand_ino is not None and cand_ino != cur_inode)
                if self._closed or cand not in self._pooled_conns or inode_stale:
                    cand_ok = False
                    if inode_stale:
                        self._wal_configured_path = None
                else:
                    cand_ok = True
            if not cand_ok:
                self._close_single_conn(cand)
                with self._pool_lock:
                    if self._closed:
                        raise sqlite3.ProgrammingError("Database is closed")
                continue
            conn = cand
            break

        if conn is None:
            with self._pool_lock:
                if self._closed:
                    raise sqlite3.ProgrammingError("Database is closed")
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                target_str,
                timeout=10.0,
                isolation_level=None,  # Explicit BEGIN IMMEDIATE transactions
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            if self._wal_configured_path != target_str:
                conn.execute("PRAGMA journal_mode = WAL;")
                self._wal_configured_path = target_str
            conn.execute("PRAGMA synchronous = FULL;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            conn.execute("PRAGMA temp_store = MEMORY;")
            conn.execute("PRAGMA cache_size = -64000;")
            conn.execute("PRAGMA mmap_size = 268435456;")
            conn.execute("PRAGMA journal_size_limit = 67108864;")
            opened_inode = self._current_db_inode()
            with self._pool_lock:
                if self._closed:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
                    raise sqlite3.ProgrammingError("Database is closed")
                self._pooled_conns.add(conn)
                self._conn_locks[id(conn)] = threading.RLock()
                self._conn_txn_depth[id(conn)] = 0
                if opened_inode is not None:
                    self._conn_inodes[id(conn)] = opened_inode

        self._local.active_conn = conn
        self._local.active_path = target_str
        self._local.checkout_depth = 1
        return conn

    def _checkin_conn(self, conn: sqlite3.Connection, *, discard: bool = False) -> None:
        depth = max(0, int(getattr(self._local, "checkout_depth", 1)) - 1)
        self._local.checkout_depth = depth
        if depth > 0:
            if discard:
                self._local.discard_on_release = True
            return

        should_close = discard or bool(getattr(self._local, "discard_on_release", False))
        self._local.active_conn = None
        self._local.active_path = None
        self._local.discard_on_release = False

        if not should_close:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
            except sqlite3.Error:
                should_close = True

        if not should_close:
            with self._pool_lock:
                if self._closed or conn not in self._pooled_conns:
                    should_close = True
                else:
                    self._conn_txn_depth[id(conn)] = 0
                    try:
                        self._idle_pool.put_nowait((conn, str(self.db_path)))
                    except queue.Full:
                        should_close = True

        if should_close:
            self._close_single_conn(conn)

    def _discard_local_conn(self) -> None:
        conn: sqlite3.Connection | None = getattr(self._local, "active_conn", None)
        self._local.active_conn = None
        self._local.active_path = None
        self._local.checkout_depth = 0
        self._local.discard_on_release = False
        if conn is not None:
            self._close_single_conn(conn)

    def close_all_connections(self) -> None:
        with self._pool_lock:
            self._closed = True
            while True:
                try:
                    self._idle_pool.get_nowait()
                except queue.Empty:
                    break
            conns = [(c, self._conn_locks.pop(id(c), None)) for c in list(self._pooled_conns)]
            self._pooled_conns.clear()
            self._conn_txn_depth.clear()
            self._conn_inodes.clear()
        for c, lk in conns:
            try:
                if lk is not None:
                    with lk:
                        c.close()
                else:
                    c.close()
            except sqlite3.Error:
                pass
        self._local.active_conn = None
        self._local.active_path = None
        self._local.checkout_depth = 0
        self._local.discard_on_release = False

    def _connect(self, *, check_headroom: DiskHeadroomMode | None = None) -> sqlite3.Connection:
        with self._pool_lock:
            if self._closed:
                raise sqlite3.ProgrammingError("Database is closed")
        if check_headroom is not None:
            # assert_disk_headroom already verifies volume identity once (avoids double check!)
            self.guard.assert_disk_headroom(check_headroom, target_path=self.db_path)
        else:
            self.guard.assert_volume_identity(self.db_path, require_writable=False)
        return self._checkout_conn()

    @contextmanager
    def connection(
        self,
        *,
        check_headroom: DiskHeadroomMode | None = None,
    ) -> Iterator[sqlite3.Connection]:
        with self._maint_shared_lock():
            conn = self._connect(check_headroom=check_headroom)
            lk = self._get_conn_lock(conn)
            discard = False
            try:
                with lk:
                    yield conn
            except sqlite3.ProgrammingError:
                discard = True
                raise
            finally:
                self._checkin_conn(conn, discard=discard)

    @contextmanager
    def transaction(
        self,
        *,
        check_headroom: DiskHeadroomMode | None = DiskHeadroomMode.FINALIZE_OR_CLEANUP,
        max_busy_retries: int = 8,
    ) -> Iterator[sqlite3.Connection]:
        """Execute an atomic BEGIN IMMEDIATE transaction with SAVEPOINT nesting and bounded SQLITE_BUSY retry."""
        with self._maint_shared_lock():
            conn = self._connect(check_headroom=check_headroom)
            lk = self._get_conn_lock(conn)
            cid = id(conn)
            discard = False
            try:
                with lk:
                    with self._pool_lock:
                        depth = self._conn_txn_depth.get(cid, 0)
                    if depth > 0 or conn.in_transaction:
                        sp_name = f"sf_sp_{depth + 1}"
                        conn.execute(f"SAVEPOINT {sp_name};")
                        with self._pool_lock:
                            self._conn_txn_depth[cid] = depth + 1
                        try:
                            yield conn
                            conn.execute(f"RELEASE SAVEPOINT {sp_name};")
                        except Exception:
                            try:
                                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name};")
                                conn.execute(f"RELEASE SAVEPOINT {sp_name};")
                            except sqlite3.Error:
                                discard = True
                            raise
                        finally:
                            with self._pool_lock:
                                if cid in self._conn_txn_depth:
                                    self._conn_txn_depth[cid] = max(0, self._conn_txn_depth[cid] - 1)
                    else:
                        attempt = 0
                        while True:
                            try:
                                conn.execute("BEGIN IMMEDIATE;")
                                break
                            except sqlite3.OperationalError as exc:
                                msg = str(exc).lower()
                                if "locked" in msg or "busy" in msg:
                                    attempt += 1
                                    if attempt > max_busy_retries:
                                        raise
                                    time.sleep(0.02 * attempt)
                                else:
                                    raise
                        with self._pool_lock:
                            self._conn_txn_depth[cid] = 1
                        try:
                            yield conn
                            conn.execute("COMMIT;")
                        except Exception:
                            try:
                                conn.execute("ROLLBACK;")
                            except sqlite3.Error:
                                discard = True
                            raise
                        finally:
                            with self._pool_lock:
                                if cid in self._conn_txn_depth:
                                    self._conn_txn_depth[cid] = 0
            except sqlite3.ProgrammingError:
                discard = True
                raise
            finally:
                self._checkin_conn(conn, discard=discard)

    def get_schema_version(self) -> int:
        """Return highest applied schema migration version."""
        try:
            with self.connection() as conn:
                row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
                return int(row["v"] or 0) if row else 0
        except sqlite3.Error:
            return 0

    def assert_schema_epoch_compatible(self, max_supported_epoch: int = 38) -> int:
        """Refuse to boot older code against a database migrated to a newer schema epoch."""
        with self.connection() as conn:
            has_ep = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kaizen_schema_epoch'"
            ).fetchone()
            if not has_ep:
                return 0
            row = conn.execute("SELECT epoch FROM kaizen_schema_epoch WHERE id = 'global'").fetchone()
            db_epoch = int(row["epoch"] or 0) if row else 0
            if db_epoch > max_supported_epoch:
                raise RuntimeError(
                    f"Database schema epoch {db_epoch} exceeds supported app epoch {max_supported_epoch}; refusing boot"
                )
            return db_epoch

    def initialize(self, *, max_version: int | None = None) -> list[int]:
        """Verify WD_BLACK volume, create canonical dirs & sentinel, and apply pending migrations."""
        with self._init_lock:
            with self._pool_lock:
                self._closed = False
            self.guard.ensure_runtime_dirs()
            applied = self.migrate(max_version=max_version)
            if max_version is None:
                self.assert_schema_epoch_compatible()
            self._migrated = True
            return applied

    def migrate(self, *, max_version: int | None = None) -> list[int]:
        """Apply numbered SQL migrations idempotently in ascending order."""
        files: list[tuple[int, str, Path]] = []
        if self.migrations_dir.is_dir():
            for p in sorted(self.migrations_dir.glob("*.sql")):
                m = _MIGRATION_RE.match(p.name)
                if m:
                    ver = int(m.group(1))
                    if max_version is not None and ver > max_version:
                        continue
                    files.append((ver, m.group(2), p))
        files.sort(key=lambda t: t[0])

        newly_applied: list[int] = []
        with self.connection(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as raw_conn:
            with self.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version    INTEGER PRIMARY KEY,
                        name       TEXT NOT NULL,
                        applied_at TEXT NOT NULL
                    );
                    """
                )
                existing = {
                    row["version"]
                    for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
                }
            pending = [(ver, name, sql_path) for ver, name, sql_path in files if ver not in existing]
            for ver, name, sql_path in pending:
                sql_text = sql_path.read_text(encoding="utf-8")
                fk_off = "-- sf:foreign_keys_off" in sql_text[:512]
                if fk_off:
                    raw_conn.execute("PRAGMA foreign_keys = OFF;")
                try:
                    with self.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                        already = conn.execute(
                            "SELECT 1 FROM schema_migrations WHERE version = ?", (ver,)
                        ).fetchone()
                        if already:
                            continue
                        # Execute statements individually so we stay inside the BEGIN IMMEDIATE txn
                        # (sqlite3.executescript implicitly commits before running).
                        for stmt in _split_sql_statements(sql_text):
                            try:
                                conn.execute(stmt)
                            except sqlite3.OperationalError as exc:
                                # Idempotent guard if a column already exists in a migrated DB
                                if "duplicate column name" in str(exc).lower() and stmt.lstrip().upper().startswith("ALTER TABLE"):
                                    continue
                                raise
                        if fk_off:
                            fk_violations = conn.execute("PRAGMA foreign_key_check;").fetchall()
                            if fk_violations:
                                raise sqlite3.IntegrityError(
                                    f"Foreign key check failed during migration {ver}_{name}: {fk_violations[:5]}"
                                )
                        conn.execute(
                            "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                            (ver, name, utc_now_iso()),
                        )
                        newly_applied.append(ver)
                finally:
                    if fk_off:
                        raw_conn.execute("PRAGMA foreign_keys = ON;")
        self._work_items_cols_cache = None
        self._chat_jobs_cols_cache = None
        return newly_applied

    def _get_work_items_columns(self, conn: sqlite3.Connection) -> set[str]:
        cols = self._work_items_cols_cache
        if cols is None:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(work_items)").fetchall()}
            self._work_items_cols_cache = cols
        return cols

    def _get_chat_jobs_columns(self, conn: sqlite3.Connection) -> set[str]:
        cols = self._chat_jobs_cols_cache
        if cols is None:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(chat_jobs)").fetchall()}
            self._chat_jobs_cols_cache = cols
        return cols

    def checkpoint(self, mode: str = "PASSIVE") -> tuple[int, int, int]:
        mode_clean = mode.upper()
        if mode_clean not in ("PASSIVE", "FULL", "RESTART", "TRUNCATE"):
            raise ValueError(f"Unsupported WAL checkpoint mode: {mode}")
        with self.connection(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            row = conn.execute(f"PRAGMA wal_checkpoint({mode_clean});").fetchone()
            return (int(row[0]), int(row[1]), int(row[2])) if row else (0, 0, 0)

    def backup_to(self, dest_path: Path | str) -> Path:
        """Create a consistent online backup using SQLite Backup API (atomic rename)."""
        dest = Path(dest_path)
        self.guard.assert_volume_identity(dest, require_writable=True)
        self.guard.assert_disk_headroom(DiskHeadroomMode.FINALIZE_OR_CLEANUP, target_path=dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_dest = dest.with_suffix(dest.suffix + f".tmp.{os.getpid()}.{int(time.time() * 1000)}")

        try:
            with self.connection() as src_conn:
                dst_conn = sqlite3.connect(str(tmp_dest), timeout=10.0)
                try:
                    src_conn.backup(dst_conn, pages=64, sleep=0.01)
                    dst_conn.commit()
                finally:
                    dst_conn.close()
            os.replace(tmp_dest, dest)
        except Exception:
            try:
                tmp_dest.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return dest

    # ── Projects Reference Sync (Reuses scripts/factory_health.py) ───────────

    def sync_projects_from_manifest(self, sf_root: Path) -> list[dict[str, Any]]:
        """Sync stable projects_ref rows from factory.yaml without duplicating Feature Map."""
        scripts_dir = str(sf_root / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import factory_health  # type: ignore

        manifest = factory_health.parse_factory_manifest(sf_root)
        projects = manifest.get("projects") or {}
        now = utc_now_iso()
        # Resolve filesystem paths before taking the SQLite writer lock.
        desired = {"factory": ("SoftwareFactory", str(sf_root.resolve()), "active")}
        for slug, meta in sorted(projects.items()):
            if slug == "factory":
                continue
            rel_path = str(meta.get("path") or "").strip()
            canonical_path = str((sf_root / rel_path).resolve()) if rel_path else ""
            display_name = str(meta.get("display_name") or slug).strip() or slug
            desired[slug] = (display_name, canonical_path, str(meta.get("status") or "paused").strip())

        with self.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            existing = {row["slug"]: row for row in conn.execute("SELECT * FROM projects_ref")}
            for slug, (name, path, status) in desired.items():
                row = existing.get(slug)
                archived_at = ((row["archived_at"] if row else None) or now) if status == "archived" else None
                values = (name, path, status, archived_at)
                if row is None:
                    safe_slug = re.sub(r"[^a-zA-Z0-9]+", "_", slug).strip("_").lower()
                    conn.execute(
                        """INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, archived_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (f"proj_{safe_slug}", slug, *values, now),
                    )
                elif values != (row["display_name"], row["canonical_path"], row["status"], row["archived_at"]):
                    conn.execute(
                        """UPDATE projects_ref SET display_name = ?, canonical_path = ?, status = ?,
                                  archived_at = ?, updated_at = ? WHERE slug = ?""",
                        (*values, now, slug),
                    )
            # Keep audit references and original archival dates on repeated syncs.
            for slug in existing.keys() - desired.keys():
                row = existing[slug]
                if row["status"] != "archived" or not row["archived_at"]:
                    conn.execute(
                        """UPDATE projects_ref SET status = 'archived',
                                  archived_at = COALESCE(archived_at, ?), updated_at = ? WHERE slug = ?""",
                        (now, now, slug),
                    )
            # Suppress lingering open unlinked findings for inactive projects while preserving history
            has_findings = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'findings'"
            ).fetchone()
            if has_findings:
                conn.execute(
                    """
                    UPDATE findings
                       SET status = 'dismissed', resolved_at = COALESCE(resolved_at, ?)
                     WHERE status = 'open'
                       AND work_item_id IS NULL
                       AND project_id IN (
                           SELECT project_id FROM projects_ref WHERE status != 'active'
                       )
                    """,
                    (now,),
                )
            return [dict(r) for r in conn.execute("SELECT * FROM projects_ref ORDER BY slug")]

    def get_project_by_slug(self, slug: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM projects_ref WHERE slug = ?", (slug,)).fetchone()
            return dict(row) if row else None

    def get_project_by_id(self, project_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM projects_ref WHERE project_id = ?", (project_id,)
            ).fetchone()
            return dict(row) if row else None

    # ── Adapter Capabilities & History ───────────────────────────────────────

    def upsert_adapter_capability(
        self,
        adapter_id: str,
        *,
        cli_version: str = "",
        binary_path: str = "",
        supports_streaming: bool = False,
        supports_cancellation: bool = False,
        supports_native_resume: bool = False,
        supports_readonly: bool = False,
        supports_structured_out: bool = False,
        supports_usage_metrics: bool = False,
        verification_status: str = "unverified",
        production_enabled: bool = False,
        verification_report: dict[str, Any] | None = None,
        config: dict[str, Any] | None = None,
        record_history: bool = False,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        verified_at = now if verification_status in ("verified", "failed") else None
        report_json = json.dumps(verification_report or {}, ensure_ascii=False)
        config_json = json.dumps(config or {}, ensure_ascii=False)
        caps_obj = {
            "supports_streaming": bool(supports_streaming),
            "supports_cancellation": bool(supports_cancellation),
            "supports_native_resume": bool(supports_native_resume),
            "supports_readonly": bool(supports_readonly),
            "supports_structured_out": bool(supports_structured_out),
            "supports_usage_metrics": bool(supports_usage_metrics),
        }

        with self.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            conn.execute(
                """
                INSERT INTO adapter_capabilities(
                    adapter_id, cli_version, binary_path,
                    supports_streaming, supports_cancellation, supports_native_resume,
                    supports_readonly, supports_structured_out, supports_usage_metrics,
                    verification_status, production_enabled, verified_at,
                    verification_report_json, config_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(adapter_id) DO UPDATE SET
                    cli_version = excluded.cli_version,
                    binary_path = excluded.binary_path,
                    supports_streaming = excluded.supports_streaming,
                    supports_cancellation = excluded.supports_cancellation,
                    supports_native_resume = excluded.supports_native_resume,
                    supports_readonly = excluded.supports_readonly,
                    supports_structured_out = excluded.supports_structured_out,
                    supports_usage_metrics = excluded.supports_usage_metrics,
                    verification_status = excluded.verification_status,
                    production_enabled = excluded.production_enabled,
                    verified_at = COALESCE(excluded.verified_at, adapter_capabilities.verified_at),
                    verification_report_json = excluded.verification_report_json,
                    config_json = CASE WHEN excluded.config_json != '{}' THEN excluded.config_json ELSE adapter_capabilities.config_json END,
                    updated_at = excluded.updated_at
                """,
                (
                    adapter_id,
                    cli_version,
                    binary_path,
                    int(supports_streaming),
                    int(supports_cancellation),
                    int(supports_native_resume),
                    int(supports_readonly),
                    int(supports_structured_out),
                    int(supports_usage_metrics),
                    verification_status,
                    int(production_enabled and verification_status == "verified"),
                    verified_at,
                    report_json,
                    config_json,
                    now,
                ),
            )
            if record_history and verification_status in ("verified", "failed"):
                conn.execute(
                    """
                    INSERT INTO adapter_capability_history(
                        id, adapter_id, cli_version, binary_path,
                        capabilities_json, verification_status, report_json, verified_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_id("caphist"),
                        adapter_id,
                        cli_version or "unknown",
                        binary_path,
                        json.dumps(caps_obj, ensure_ascii=False),
                        verification_status,
                        report_json,
                        now,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM adapter_capabilities WHERE adapter_id = ?", (adapter_id,)
            ).fetchone()
            return dict(row)

    def list_adapter_capabilities(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM adapter_capabilities ORDER BY production_enabled DESC, adapter_id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def list_adapter_capability_history_batch(
        self, adapter_ids: list[str], limit_per_adapter: int = 5
    ) -> dict[str, list[dict[str, Any]]]:
        """Fetch recent capability history for all adapters in a single SQL query (eliminates N+1)."""
        if not adapter_ids:
            return {}
        lim = max(1, min(100, int(limit_per_adapter)))
        placeholders = ",".join("?" for _ in adapter_ids)
        with self.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM (
                    SELECT h.*,
                           ROW_NUMBER() OVER (PARTITION BY h.adapter_id ORDER BY h.verified_at DESC) AS _rn
                      FROM adapter_capability_history h
                     WHERE h.adapter_id IN ({placeholders})
                )
                 WHERE _rn <= ?
                 ORDER BY adapter_id ASC, verified_at DESC
                """,
                (*adapter_ids, lim),
            ).fetchall()
        grouped: dict[str, list[dict[str, Any]]] = {aid: [] for aid in adapter_ids}
        for r in rows:
            d = dict(r)
            d.pop("_rn", None)
            grouped.setdefault(d["adapter_id"], []).append(d)
        return grouped

    def list_adapter_capability_history(self, adapter_id: str, limit: int = 20) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM adapter_capability_history
                 WHERE adapter_id = ?
                 ORDER BY verified_at DESC
                 LIMIT ?
                """,
                (adapter_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    # ── Work Items & Runs ────────────────────────────────────────────────────

    def create_work_item(
        self,
        *,
        project_id: str,
        feature_id: str | None,
        execution_profile: str,
        title: str,
        origin_surface: str = "feature",
        risk_level: str = "medium",
        max_attempts: int = 3,
        delivery_id: str | None = None,
        finding_id: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        wid = new_id("wi")
        integration_status = (
            "not_applicable" if execution_profile in ("review", "investigate") else "not_started"
        )
        with self.transaction(check_headroom=DiskHeadroomMode.NEW_RUN) as conn:
            cols = [
                "id", "project_id", "feature_id", "execution_profile", "origin_surface",
                "title", "status", "integration_status", "risk_level",
                "max_attempts", "attempt_count", "human_interventions_count",
                "created_at", "updated_at",
            ]
            vals: list[Any] = [
                wid, project_id, feature_id, execution_profile, origin_surface,
                title, "todo", integration_status, risk_level,
                max_attempts, 0, 0,
                now, now,
            ]
            if delivery_id is not None or finding_id is not None or conversation_id is not None:
                existing_cols = self._get_work_items_columns(conn)
                if delivery_id is not None and "delivery_id" in existing_cols:
                    cols.append("delivery_id")
                    vals.append(delivery_id)
                if finding_id is not None and "finding_id" in existing_cols:
                    cols.append("finding_id")
                    vals.append(finding_id)
                if conversation_id is not None and "conversation_id" in existing_cols:
                    cols.append("conversation_id")
                    vals.append(conversation_id)
            placeholders = ", ".join("?" for _ in cols)
            conn.execute(
                f"INSERT INTO work_items({', '.join(cols)}) VALUES ({placeholders})",
                vals,
            )
            row = conn.execute("SELECT * FROM work_items WHERE id = ?", (wid,)).fetchone()
            return dict(row)

    def create_run(
        self,
        *,
        work_item_id: str,
        project_id: str,
        feature_id: str | None,
        execution_profile: str,
        adapter_id: str,
        repo_root: str,
        execution_cwd: str,
        log_dir: str,
        model: str = "",
        base_git_commit: str = "",
        timeout_seconds: int = 180,
        resumed_from_run_id: str | None = None,
        worktree_path: str | None = None,
        worktree_branch: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        rid = new_id("run")
        with self.transaction(check_headroom=DiskHeadroomMode.NEW_RUN) as conn:
            wi = conn.execute(
                "SELECT id, attempt_count, active_run_id FROM work_items WHERE id = ?",
                (work_item_id,),
            ).fetchone()
            if not wi:
                raise ValueError(f"Unknown work_item_id: {work_item_id}")
            if wi["active_run_id"]:
                active = conn.execute(
                    "SELECT execution_status FROM runs WHERE id = ?", (wi["active_run_id"],)
                ).fetchone()
                if active and active["execution_status"] not in TERMINAL_EXECUTION_STATUSES:
                    raise LockConflictError(
                        f"Work item {work_item_id} already has active run {wi['active_run_id']}"
                    )
            attempt_num = int(wi["attempt_count"]) + 1
            conn.execute(
                """
                INSERT INTO runs(
                    id, work_item_id, project_id, feature_id, execution_profile,
                    attempt_number, adapter_id, model, resumed_from_run_id,
                    execution_status, verification_status, approval_status,
                    repo_root, execution_cwd, base_git_commit,
                    worktree_path, worktree_branch, log_dir, timeout_seconds,
                    created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    'queued', 'not_run', 'not_required',
                    ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?
                )
                """,
                (
                    rid,
                    work_item_id,
                    project_id,
                    feature_id,
                    execution_profile,
                    attempt_num,
                    adapter_id,
                    model,
                    resumed_from_run_id,
                    repo_root,
                    execution_cwd,
                    base_git_commit,
                    worktree_path,
                    worktree_branch,
                    log_dir,
                    timeout_seconds,
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                UPDATE work_items
                   SET active_run_id = ?, attempt_count = ?, status = 'in_progress', updated_at = ?
                 WHERE id = ?
                """,
                (rid, attempt_num, now, work_item_id),
            )
            self._append_event_in_txn(
                conn,
                rid,
                "lifecycle",
                {"status": "queued", "work_item_id": work_item_id, "attempt": attempt_num},
            )
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (rid,)).fetchone()
            return dict(row)

    def transition_run_execution(
        self,
        run_id: str,
        new_status: str,
        *,
        fields: dict[str, Any] | None = None,
        event_payload: dict[str, Any] | None = None,
        release_locks_on_terminal: bool = True,
    ) -> dict[str, Any]:
        """Atomically transition runs.execution_status respecting VALID_EXECUTION_TRANSITIONS."""
        now = utc_now_iso()
        extra = dict(fields or {})
        extra["updated_at"] = now
        if new_status == ExecutionStatus.RUNNING.value:
            extra.setdefault("started_at", now)
        if new_status in TERMINAL_EXECUTION_STATUSES:
            extra.setdefault("finished_at", now)

        with self.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            row = conn.execute(
                "SELECT execution_status, work_item_id FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            if not row:
                raise ValueError(f"Run not found: {run_id}")
            cur = row["execution_status"]
            allowed = VALID_EXECUTION_TRANSITIONS.get(cur, frozenset())
            if new_status not in allowed:
                raise InvalidStateTransitionError(
                    f"Illegal run transition for {run_id}: {cur} -> {new_status}"
                )

            cols = ["execution_status = ?"]
            vals: list[Any] = [new_status]
            for k, v in extra.items():
                if not re.match(r"^[a-z_]+$", k):
                    raise ValueError(f"Invalid column name: {k}")
                cols.append(f"{k} = ?")
                vals.append(v)
            vals.extend([run_id, cur])

            res = conn.execute(
                f"UPDATE runs SET {', '.join(cols)} WHERE id = ? AND execution_status = ?",
                vals,
            )
            if res.rowcount != 1:
                raise InvalidStateTransitionError(
                    f"Concurrent state transition race on run {run_id} from {cur}"
                )

            payload = {"from": cur, "to": new_status}
            if event_payload:
                payload.update(event_payload)
            self._append_event_in_txn(conn, run_id, "lifecycle", payload)

            if new_status in TERMINAL_EXECUTION_STATUSES and release_locks_on_terminal:
                conn.execute(
                    "UPDATE execution_locks SET released_at = ? WHERE owner_run_id = ? AND released_at IS NULL",
                    (now, run_id),
                )
                conn.execute(
                    "UPDATE work_items SET active_run_id = NULL, updated_at = ? WHERE id = ? AND active_run_id = ?",
                    (now, row["work_item_id"], run_id),
                )
                # Ownership-checked cleanup of any cross-component leases held by this run
                try:
                    conn.execute(
                        "DELETE FROM factory_execution_leases WHERE holder_id IN (?, ?)",
                        (run_id, f"cp_run:{run_id}"),
                    )
                except sqlite3.OperationalError:
                    pass

            updated = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            return dict(updated)

    def _append_event_in_txn(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> int:
        row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM run_events WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        next_seq = int(row["max_seq"]) + 1
        cur = conn.execute(
            """
            INSERT INTO run_events(run_id, seq, event_type, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (run_id, next_seq, event_type, json.dumps(payload, ensure_ascii=False), utc_now_iso()),
        )
        return int(cur.lastrowid)

    def append_run_event(self, run_id: str, event_type: str, payload: dict[str, Any]) -> int:
        with self.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            return self._append_event_in_txn(conn, run_id, event_type, payload)

    def list_run_events_after(self, run_id: str, after_id: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT id, run_id, seq, event_type, payload_json, created_at
                  FROM run_events
                 WHERE run_id = ? AND id > ?
                 ORDER BY id ASC
                 LIMIT ?
                """,
                (run_id, after_id, limit),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                try:
                    d["payload"] = json.loads(d["payload_json"])
                except json.JSONDecodeError:
                    d["payload"] = {}
                out.append(d)
            return out

    # ── Feature-Level Execution Locks (P0 #2 + Condition #4) ─────────────────

    def acquire_execution_lock(
        self,
        *,
        project_id: str,
        feature_id: str | None,
        lock_mode: LockMode | str,
        owner_run_id: str,
        lease_seconds: int = 90,
        owner_is_alive: Callable[[str], bool] | None = None,
    ) -> dict[str, Any]:
        """Atomically acquire a shared_read or exclusive_write lock on (project_id, feature_id).

        Stale expired locks are reclaimed ONLY when owner_is_alive(owner_run_id) is False
        (or when the owning run is already in a terminal execution_status).
        """
        mode_val = lock_mode.value if isinstance(lock_mode, LockMode) else str(lock_mode)
        if mode_val not in (LockMode.SHARED_READ.value, LockMode.EXCLUSIVE_WRITE.value):
            raise ValueError(f"Invalid lock_mode: {lock_mode!r}")

        feat_key = feature_id or "__project__"
        now = utc_now_iso()
        lease_until = _add_seconds_iso(lease_seconds)
        lock_id = new_id("lock")

        with self.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            # 1) Inspect active locks for (project_id, feat_key) plus project-wide/feature overlap
            if feat_key == "__project__":
                active_rows = conn.execute(
                    """
                    SELECT l.id, l.feature_id, l.lock_mode, l.owner_run_id, l.lease_until,
                           r.execution_status, r.supervisor_pid, r.supervisor_start_sig,
                           r.host_boot_id, r.started_at
                      FROM execution_locks l
                      JOIN runs r ON r.id = l.owner_run_id
                     WHERE l.project_id = ? AND l.released_at IS NULL
                    """,
                    (project_id,),
                ).fetchall()
            else:
                active_rows = conn.execute(
                    """
                    SELECT l.id, l.feature_id, l.lock_mode, l.owner_run_id, l.lease_until,
                           r.execution_status, r.supervisor_pid, r.supervisor_start_sig,
                           r.host_boot_id, r.started_at
                      FROM execution_locks l
                      JOIN runs r ON r.id = l.owner_run_id
                     WHERE l.project_id = ? AND l.feature_id IN (?, '__project__') AND l.released_at IS NULL
                    """,
                    (project_id, feat_key),
                ).fetchall()

            still_active: list[dict[str, Any]] = []
            for r in active_rows:
                expired = str(r["lease_until"]) < now
                terminal = r["execution_status"] in TERMINAL_EXECUTION_STATUSES
                can_reclaim = False
                if terminal:
                    can_reclaim = True
                elif expired:
                    # Never steal an expired lease from a live supervisor!
                    if owner_is_alive is not None:
                        can_reclaim = not bool(owner_is_alive(r["owner_run_id"]))
                    else:
                        can_reclaim = False
                if can_reclaim:
                    conn.execute(
                        "UPDATE execution_locks SET released_at = ? WHERE id = ?",
                        (now, r["id"]),
                    )
                else:
                    still_active.append(dict(r))

            # 2) Enforce shared_read vs exclusive_write compatibility matrix
            if mode_val == LockMode.EXCLUSIVE_WRITE.value:
                if still_active:
                    holders = ", ".join(
                        f"{x['owner_run_id']}({x['lock_mode']})" for x in still_active
                    )
                    raise LockConflictError(
                        f"Cannot acquire exclusive_write on ({project_id}, {feat_key}); held by: {holders}"
                    )
            else:  # shared_read
                excl = [x for x in still_active if x["lock_mode"] == LockMode.EXCLUSIVE_WRITE.value]
                if excl:
                    raise LockConflictError(
                        f"Cannot acquire shared_read on ({project_id}, {feat_key}); exclusive_write held by {excl[0]['owner_run_id']}"
                    )

            # 3) Insert lock row (uq_exec_locks_exclusive guards exclusive_write at DB constraint level too)
            try:
                conn.execute(
                    """
                    INSERT INTO execution_locks(
                        id, project_id, feature_id, lock_mode, owner_run_id,
                        acquired_at, lease_until, released_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (lock_id, project_id, feat_key, mode_val, owner_run_id, now, lease_until),
                )
            except sqlite3.IntegrityError as exc:
                raise LockConflictError(
                    f"Exclusive lock constraint conflict on ({project_id}, {feat_key})"
                ) from exc

            row = conn.execute("SELECT * FROM execution_locks WHERE id = ?", (lock_id,)).fetchone()
            return dict(row)

    def renew_execution_lock(self, lock_id: str, owner_run_id: str, lease_seconds: int = 90) -> bool:
        new_lease = _add_seconds_iso(lease_seconds)
        with self.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            res = conn.execute(
                """
                UPDATE execution_locks
                   SET lease_until = ?
                 WHERE id = ? AND owner_run_id = ? AND released_at IS NULL
                """,
                (new_lease, lock_id, owner_run_id),
            )
            return res.rowcount == 1

    def release_execution_lock(
        self,
        *,
        lock_id: str | None = None,
        owner_run_id: str | None = None,
    ) -> int:
        if not lock_id and not owner_run_id:
            raise ValueError("Specify lock_id or owner_run_id")
        now = utc_now_iso()
        with self.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            if lock_id and owner_run_id:
                res = conn.execute(
                    "UPDATE execution_locks SET released_at = ? WHERE id = ? AND owner_run_id = ? AND released_at IS NULL",
                    (now, lock_id, owner_run_id),
                )
            elif lock_id:
                res = conn.execute(
                    "UPDATE execution_locks SET released_at = ? WHERE id = ? AND released_at IS NULL",
                    (now, lock_id),
                )
            else:
                res = conn.execute(
                    "UPDATE execution_locks SET released_at = ? WHERE owner_run_id = ? AND released_at IS NULL",
                    (now, owner_run_id),
                )
            return int(res.rowcount)

    def list_active_locks(
        self,
        *,
        project_id: str | None = None,
        feature_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["released_at IS NULL"]
        params: list[Any] = []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if feature_id:
            clauses.append("feature_id = ?")
            params.append(feature_id)
        with self.connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM execution_locks WHERE {' AND '.join(clauses)} ORDER BY acquired_at ASC",
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    # ── Phase 12: Unified Cross-Component Atomic Execution Leases ────────────

    def acquire_execution_leases(
        self,
        keys: list[str] | tuple[str, ...] | set[str],
        holder_id: str,
        workload_kind: str,
        project_slug: str = "",
        ttl_seconds: int | float = 300,
        *,
        host_boot_id: str | None = None,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        """Atomically acquire ALL requested lease keys in a single BEGIN IMMEDIATE transaction.

        - Reclaims leases whose TTL has expired (`expires_at <= now`) or whose `host_boot_id`
          belongs to a previous host boot session.
        - Re-entrant for the same `holder_id` (refreshes TTL without self-deadlock).
        - All-or-nothing: if ANY requested key is held by another live holder, leaves DB
          completely unmodified and returns `{"acquired": False, "reason": "lease_busy", ...}`.
        - Never silences SQLite errors (callers must fail-closed on DB errors).
        """
        norm_keys = sorted({str(k).strip() for k in keys if str(k).strip()})
        if not norm_keys:
            return {"acquired": False, "reason": "no_keys", "keys": [], "conflicts": []}
        holder = str(holder_id or "").strip()
        if not holder:
            raise ValueError("holder_id is required")
        ttl = max(0.05, float(ttl_seconds))
        now = str(now_iso or utc_now_iso())
        if host_boot_id is None:
            boot_base = str(_default_host_boot_id()).strip()
            boot_id = f"{boot_base}|pid={os.getpid()}" if boot_base else f"pid={os.getpid()}"
        else:
            boot_id = str(host_boot_id).strip()
        cur_boot_base = boot_id.split("|pid=", 1)[0].strip()
        expires_at = _add_seconds_from_iso(now, ttl)
        # Director slots may share a project with other slots. An exclusive
        # project lease (Mission) and the Director singleton (observe/tick)
        # must conflict in BOTH acquisition orders, under the same write lock.
        check_keys = list(norm_keys)
        if any(k.startswith(DIRECTOR_SLOT_LEASE_PREFIX) for k in norm_keys):
            check_keys.extend([DIRECTOR_SINGLETON_LEASE_KEY, f"project:{project_slug}"])
        predicates = [f"lease_key IN ({', '.join('?' for _ in check_keys)})"]
        projects = [k.removeprefix("project:") for k in norm_keys if k.startswith("project:")]
        if DIRECTOR_SINGLETON_LEASE_KEY in norm_keys:
            predicates.append("lease_key GLOB ?")
            check_keys.append(DIRECTOR_SLOT_LEASE_PREFIX + "*")
        elif projects:
            predicates.append(f"(lease_key GLOB ? AND project_slug IN ({', '.join('?' for _ in projects)}))")
            check_keys.extend([DIRECTOR_SLOT_LEASE_PREFIX + "*", *projects])

        def _is_dead_owner_pid(raw_boot: str) -> bool:
            if "|pid=" not in raw_boot:
                return False
            try:
                owner_pid = int(raw_boot.rsplit("|pid=", 1)[1].strip())
                if owner_pid <= 0 or owner_pid == os.getpid():
                    return False
                os.kill(owner_pid, 0)
                return False
            except ProcessLookupError:
                return True
            except Exception:
                return False

        with self.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            existing_rows = conn.execute(
                f"""
                SELECT lease_key, holder_id, workload_kind, project_slug, host_boot_id,
                       acquired_at, heartbeat_at, expires_at
                  FROM factory_execution_leases
                 WHERE {" OR ".join(predicates)}
                """,
                check_keys,
            ).fetchall()
            existing_by_key = {str(r["lease_key"]): dict(r) for r in existing_rows}

            conflicts: list[dict[str, Any]] = []
            reclaimed: list[dict[str, Any]] = []

            for k, row in existing_by_key.items():
                if row["holder_id"] == holder:
                    continue
                row_expires = str(row.get("expires_at") or "")
                row_boot = str(row.get("host_boot_id") or "").strip()
                row_boot_base = row_boot.split("|pid=", 1)[0].strip()
                is_expired = (not row_expires) or (row_expires <= now)
                is_stale_boot = bool(cur_boot_base and row_boot_base and row_boot_base != cur_boot_base)
                is_dead_pid = (not is_stale_boot) and _is_dead_owner_pid(row_boot)
                if is_expired or is_stale_boot or is_dead_pid:
                    reclaimed.append({
                        "lease_key": k,
                        "previous_holder": row["holder_id"],
                        "reason": "stale_boot" if is_stale_boot else ("dead_owner_pid" if is_dead_pid else "ttl_expired"),
                    })
                else:
                    conflicts.append({
                        "lease_key": k,
                        "holder_id": row["holder_id"],
                        "workload_kind": row["workload_kind"],
                        "project_slug": row["project_slug"],
                        "expires_at": row_expires,
                    })

            if conflicts:
                return {
                    "acquired": False,
                    "reason": "lease_busy",
                    "holder_id": holder,
                    "keys": norm_keys,
                    "conflicts": conflicts,
                }

            for k in norm_keys:
                prev = existing_by_key.get(k)
                acquired_at = prev["acquired_at"] if (prev and prev["holder_id"] == holder) else now
                conn.execute(
                    """
                    INSERT OR REPLACE INTO factory_execution_leases(
                        lease_key, holder_id, workload_kind, project_slug, host_boot_id,
                        acquired_at, heartbeat_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        k,
                        holder,
                        str(workload_kind or "unknown"),
                        str(project_slug or ""),
                        boot_id,
                        acquired_at,
                        now,
                        expires_at,
                    ),
                )

            return {
                "acquired": True,
                "reason": "acquired",
                "holder_id": holder,
                "workload_kind": str(workload_kind or "unknown"),
                "project_slug": str(project_slug or ""),
                "keys": norm_keys,
                "host_boot_id": boot_id,
                "acquired_at": now,
                "expires_at": expires_at,
                "reclaimed": reclaimed,
                "conflicts": [],
            }

    def renew_execution_leases(
        self,
        keys: list[str] | tuple[str, ...] | set[str],
        holder_id: str,
        ttl_seconds: int | float = 300,
        *,
        host_boot_id: str | None = None,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        """Extend heartbeat & TTL for all keys if and only if ALL are still owned by holder_id."""
        norm_keys = sorted({str(k).strip() for k in keys if str(k).strip()})
        holder = str(holder_id or "").strip()
        if not norm_keys or not holder:
            return {"renewed": False, "reason": "invalid_args", "keys": norm_keys}
        ttl = max(0.05, float(ttl_seconds))
        now = str(now_iso or utc_now_iso())
        boot_id = str(_default_host_boot_id() if host_boot_id is None else host_boot_id).strip()
        expires_at = _add_seconds_from_iso(now, ttl)
        placeholders = ", ".join("?" for _ in norm_keys)

        with self.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            rows = conn.execute(
                f"""
                SELECT lease_key, holder_id, host_boot_id, expires_at
                  FROM factory_execution_leases
                 WHERE lease_key IN ({placeholders})
                """,
                norm_keys,
            ).fetchall()
            by_key = {str(r["lease_key"]): dict(r) for r in rows}
            lost: list[str] = []
            for k in norm_keys:
                r = by_key.get(k)
                if not r or r["holder_id"] != holder:
                    lost.append(k)
                    continue
                row_boot = str(r.get("host_boot_id") or "").strip().split("|pid=", 1)[0].strip()
                cur_boot_base = boot_id.split("|pid=", 1)[0].strip()
                if cur_boot_base and row_boot and row_boot != cur_boot_base:
                    lost.append(k)
                    continue
                if str(r.get("expires_at") or "") <= now:
                    lost.append(k)
                    continue
            if lost:
                return {
                    "renewed": False,
                    "reason": "lease_lost",
                    "holder_id": holder,
                    "keys": norm_keys,
                    "lost_keys": lost,
                }
            for k in norm_keys:
                conn.execute(
                    """
                    UPDATE factory_execution_leases
                       SET heartbeat_at = ?, expires_at = ?
                     WHERE lease_key = ? AND holder_id = ?
                    """,
                    (now, expires_at, k, holder),
                )
            return {
                "renewed": True,
                "holder_id": holder,
                "keys": norm_keys,
                "heartbeat_at": now,
                "expires_at": expires_at,
            }

    def _verify_execution_leases_on_conn(
        self,
        conn: sqlite3.Connection,
        norm_keys: list[str],
        holder: str,
        *,
        host_boot_id: str | None = None,
        now_iso: str | None = None,
        expected_acquired_at: dict[str, str] | None = None,
        out_acquired_at: dict[str, str] | None = None,
    ) -> bool:
        """Verify all normalized lease keys on an existing SQLite connection."""
        now = str(now_iso or utc_now_iso())
        boot_id = str(_default_host_boot_id() if host_boot_id is None else host_boot_id).strip()
        cur_boot_base = boot_id.split("|pid=", 1)[0].strip()
        placeholders = ", ".join("?" for _ in norm_keys)
        rows = conn.execute(
            f"""
            SELECT lease_key, holder_id, host_boot_id, acquired_at, expires_at
              FROM factory_execution_leases
             WHERE lease_key IN ({placeholders})
            """,
            norm_keys,
        ).fetchall()
        if len(rows) != len(norm_keys):
            return False
        acquired_map: dict[str, str] = {}
        for r in rows:
            key = str(r["lease_key"])
            if str(r["holder_id"]) != holder:
                return False
            if str(r["expires_at"] or "") <= now:
                return False
            row_boot = str(r["host_boot_id"] or "").strip().split("|pid=", 1)[0].strip()
            if cur_boot_base and row_boot and row_boot != cur_boot_base:
                return False
            acq = str(r["acquired_at"] or "")
            if expected_acquired_at is not None and expected_acquired_at.get(key) != acq:
                return False
            acquired_map[key] = acq
        if out_acquired_at is not None:
            out_acquired_at.clear()
            out_acquired_at.update(acquired_map)
        return True

    def verify_execution_leases(
        self,
        keys: list[str] | tuple[str, ...] | set[str],
        holder_id: str,
        *,
        host_boot_id: str | None = None,
        now_iso: str | None = None,
        conn: sqlite3.Connection | None = None,
        expected_acquired_at: dict[str, str] | None = None,
        out_acquired_at: dict[str, str] | None = None,
    ) -> bool:
        """Return True iff every key is currently held by holder_id with an unexpired, same-boot lease.

        When `conn` is provided, executes directly on that connection without opening a new
        connection or nested transaction, allowing atomic checks inside BEGIN IMMEDIATE blocks.
        """
        norm_keys = sorted({str(k).strip() for k in keys if str(k).strip()})
        holder = str(holder_id or "").strip()
        if not norm_keys or not holder:
            return False
        if conn is not None:
            return self._verify_execution_leases_on_conn(
                conn,
                norm_keys,
                holder,
                host_boot_id=host_boot_id,
                now_iso=now_iso,
                expected_acquired_at=expected_acquired_at,
                out_acquired_at=out_acquired_at,
            )
        with self.connection() as read_conn:
            return self._verify_execution_leases_on_conn(
                read_conn,
                norm_keys,
                holder,
                host_boot_id=host_boot_id,
                now_iso=now_iso,
                expected_acquired_at=expected_acquired_at,
                out_acquired_at=out_acquired_at,
            )

    def release_execution_leases(
        self,
        keys: list[str] | tuple[str, ...] | set[str],
        holder_id: str,
    ) -> int:
        """Release ONLY the specified lease keys that are still owned by holder_id."""
        norm_keys = sorted({str(k).strip() for k in keys if str(k).strip()})
        holder = str(holder_id or "").strip()
        if not norm_keys or not holder:
            return 0
        placeholders = ", ".join("?" for _ in norm_keys)
        with self.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            res = conn.execute(
                f"""
                DELETE FROM factory_execution_leases
                 WHERE lease_key IN ({placeholders}) AND holder_id = ?
                """,
                [*norm_keys, holder],
            )
            return int(res.rowcount)

    def list_execution_leases(
        self,
        *,
        include_expired: bool = False,
        now_iso: str | None = None,
        host_boot_id: str | None = None,
    ) -> list[dict[str, Any]]:
        now = str(now_iso or utc_now_iso())
        boot_id = str(_default_host_boot_id() if host_boot_id is None else host_boot_id).strip()
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM factory_execution_leases ORDER BY lease_key ASC"
            ).fetchall()
        cur_boot_base = boot_id.split("|pid=", 1)[0].strip()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            expired = (not d.get("expires_at")) or (str(d["expires_at"]) <= now)
            row_boot_raw = str(d.get("host_boot_id") or "").strip()
            row_boot_base = row_boot_raw.split("|pid=", 1)[0].strip()
            stale_boot = bool(cur_boot_base and row_boot_base and row_boot_base != cur_boot_base)
            dead_pid = False
            if not stale_boot and "|pid=" in row_boot_raw:
                try:
                    opid = int(row_boot_raw.rsplit("|pid=", 1)[1].strip())
                    if opid > 0 and opid != os.getpid():
                        os.kill(opid, 0)
                except ProcessLookupError:
                    dead_pid = True
                except Exception:
                    pass
            d["expired"] = expired or stale_boot or dead_pid
            if include_expired or not d["expired"]:
                out.append(d)
        return out

    # ── Replay Snapshots, Verification & Resource Telemetry ──────────────────

    def save_replay_snapshot(
        self,
        *,
        run_id: str,
        rendered_prompt_redacted: str,
        prompt_sha256: str,
        injected_context_refs: list[dict[str, Any]],
        command_preview_redacted: str,
        adapter_capabilities: dict[str, Any],
        standards_hash: str = "",
        context_compiler_version: str = "v1-basic",
        project_os_digest: str = "",
        policy_snapshot: dict[str, Any] | None = None,
        pre_snapshot_digest: str = "",
        prompt_ttl_days: int = 30,
    ) -> None:
        now = utc_now_iso()
        expires = _add_seconds_iso(prompt_ttl_days * 86400)
        capped_prompt = rendered_prompt_redacted[: 256 * 1024]
        with self.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            conn.execute(
                """
                INSERT INTO run_replay_snapshots(
                    run_id, rendered_prompt_redacted, prompt_sha256, prompt_expires_at,
                    injected_context_refs, command_preview_redacted, adapter_capabilities_json,
                    standards_hash, context_compiler_version, project_os_digest,
                    policy_snapshot_json, pre_snapshot_digest, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    pre_snapshot_digest = excluded.pre_snapshot_digest
                """,
                (
                    run_id,
                    capped_prompt,
                    prompt_sha256,
                    expires,
                    json.dumps(injected_context_refs, ensure_ascii=False),
                    command_preview_redacted,
                    json.dumps(adapter_capabilities, ensure_ascii=False),
                    standards_hash,
                    context_compiler_version,
                    project_os_digest,
                    json.dumps(policy_snapshot or {}, ensure_ascii=False),
                    pre_snapshot_digest,
                    now,
                ),
            )

    def update_replay_outcome(
        self,
        run_id: str,
        *,
        changed_files: list[dict[str, Any]] | None = None,
        parsed_output: dict[str, Any] | None = None,
    ) -> None:
        with self.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            if changed_files is not None and parsed_output is not None:
                conn.execute(
                    "UPDATE run_replay_snapshots SET changed_files_json = ?, parsed_output_json = ? WHERE run_id = ?",
                    (
                        json.dumps(changed_files, ensure_ascii=False),
                        json.dumps(parsed_output, ensure_ascii=False),
                        run_id,
                    ),
                )
            elif changed_files is not None:
                conn.execute(
                    "UPDATE run_replay_snapshots SET changed_files_json = ? WHERE run_id = ?",
                    (json.dumps(changed_files, ensure_ascii=False), run_id),
                )
            elif parsed_output is not None:
                conn.execute(
                    "UPDATE run_replay_snapshots SET parsed_output_json = ? WHERE run_id = ?",
                    (json.dumps(parsed_output, ensure_ascii=False), run_id),
                )

    def record_verification_result(
        self,
        *,
        run_id: str,
        h1_deterministic: bool | None,
        h2_security: bool | None,
        h3_source_integrity: bool | None,
        score: float | None,
        pillars: dict[str, Any],
        violations: list[dict[str, Any]],
        summary: str,
        findings: list[dict[str, Any]],
        verification_status: str,
        work_item_status: str | None = None,
        diff_hash: str | None = None,
        test_command: str = "",
        test_exit_code: int | None = None,
    ) -> dict[str, Any]:
        vid = new_id("verif")
        now = utc_now_iso()
        with self.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            run_row = conn.execute(
                "SELECT work_item_id FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            if not run_row:
                raise ValueError(f"Run not found: {run_id}")

            conn.execute(
                """
                INSERT INTO verification_results(
                    id, run_id, h1_deterministic, h2_security, h3_source_integrity,
                    score, pillars_json, violations_json, diff_hash,
                    test_command, test_exit_code, summary, findings_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    vid,
                    run_id,
                    None if h1_deterministic is None else int(h1_deterministic),
                    None if h2_security is None else int(h2_security),
                    None if h3_source_integrity is None else int(h3_source_integrity),
                    score,
                    json.dumps(pillars, ensure_ascii=False),
                    json.dumps(violations, ensure_ascii=False),
                    diff_hash,
                    test_command,
                    test_exit_code,
                    summary,
                    json.dumps(findings, ensure_ascii=False),
                    now,
                ),
            )
            conn.execute(
                "UPDATE runs SET verification_status = ?, updated_at = ? WHERE id = ?",
                (verification_status, now, run_id),
            )
            if work_item_status:
                completed_at = now if work_item_status == "done" else None
                conn.execute(
                    """
                    UPDATE work_items
                       SET status = ?,
                           completed_at = COALESCE(?, completed_at),
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (work_item_status, completed_at, now, run_row["work_item_id"]),
                )
            self._append_event_in_txn(
                conn,
                run_id,
                "verification",
                {
                    "verification_id": vid,
                    "status": verification_status,
                    "score": score,
                    "h1": h1_deterministic,
                    "h2": h2_security,
                    "h3": h3_source_integrity,
                    "violations_count": len(violations),
                },
            )
            row = conn.execute("SELECT * FROM verification_results WHERE id = ?", (vid,)).fetchone()
            return dict(row)

    def record_resource_snapshot(
        self,
        *,
        ram_available_mb: int | None,
        ram_pressure_level: str,
        swap_used_mb: int | None,
        cpu_load_1m: float | None,
        wd_black_free_gb: float | None,
        active_agent_runs: int,
        heavy_workloads: list[str],
        admitted_concurrency: int,
    ) -> int:
        now = utc_now_iso()
        day_utc = now[:10]
        with self.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            cur = conn.execute(
                """
                INSERT INTO resource_snapshots(
                    captured_at, ram_available_mb, ram_pressure_level,
                    swap_used_mb, cpu_load_1m, wd_black_free_gb,
                    active_agent_runs, heavy_workloads_json, admitted_concurrency
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    ram_available_mb,
                    ram_pressure_level,
                    swap_used_mb,
                    cpu_load_1m,
                    wd_black_free_gb,
                    active_agent_runs,
                    json.dumps(heavy_workloads, ensure_ascii=False),
                    admitted_concurrency,
                ),
            )
            # O(1) incremental daily rollup into resource_daily_aggregates (avoids full-day scan under write lock)
            self._rollup_day_in_txn(
                conn,
                day_utc,
                now,
                ram_available_mb=ram_available_mb,
                ram_pressure_level=ram_pressure_level,
                swap_used_mb=swap_used_mb,
                cpu_load_1m=cpu_load_1m,
                wd_black_free_gb=wd_black_free_gb,
                active_agent_runs=active_agent_runs,
            )
            return int(cur.lastrowid)

    def _rollup_day_in_txn(
        self,
        conn: sqlite3.Connection,
        day_utc: str,
        now: str,
        *,
        ram_available_mb: int | None = None,
        ram_pressure_level: str = "normal",
        swap_used_mb: int | None = None,
        cpu_load_1m: float | None = None,
        wd_black_free_gb: float | None = None,
        active_agent_runs: int = 0,
    ) -> None:
        existing = conn.execute(
            "SELECT * FROM resource_daily_aggregates WHERE day_utc = ?",
            (day_utc,),
        ).fetchone()
        warn_inc = 1 if ram_pressure_level == "warn" else 0
        crit_inc = 1 if ram_pressure_level == "critical" else 0
        if not existing:
            conn.execute(
                """
                INSERT INTO resource_daily_aggregates(
                    day_utc, samples_count, ram_available_min_mb, ram_available_avg_mb,
                    swap_peak_mb, cpu_load_peak, wd_black_free_min_gb,
                    peak_concurrent_runs, warn_samples, critical_samples, updated_at
                ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    day_utc,
                    ram_available_mb,
                    ram_available_mb,
                    swap_used_mb,
                    cpu_load_1m,
                    wd_black_free_gb,
                    int(active_agent_runs or 0),
                    warn_inc,
                    crit_inc,
                    now,
                ),
            )
            return

        prev_cnt = int(existing["samples_count"] or 0)
        new_cnt = prev_cnt + 1
        prev_ram_min = existing["ram_available_min_mb"]
        if ram_available_mb is None:
            new_ram_min = prev_ram_min
            new_ram_avg = existing["ram_available_avg_mb"]
        else:
            new_ram_min = ram_available_mb if prev_ram_min is None else min(int(prev_ram_min), int(ram_available_mb))
            prev_ram_avg = existing["ram_available_avg_mb"]
            if prev_ram_avg is None or prev_cnt <= 0:
                new_ram_avg = int(ram_available_mb)
            else:
                new_ram_avg = int(round(((int(prev_ram_avg) * prev_cnt) + int(ram_available_mb)) / new_cnt))
        prev_swap = existing["swap_peak_mb"]
        new_swap = (
            prev_swap
            if swap_used_mb is None
            else (int(swap_used_mb) if prev_swap is None else max(int(prev_swap), int(swap_used_mb)))
        )
        prev_cpu = existing["cpu_load_peak"]
        new_cpu = (
            prev_cpu
            if cpu_load_1m is None
            else (float(cpu_load_1m) if prev_cpu is None else max(float(prev_cpu), float(cpu_load_1m)))
        )
        prev_disk = existing["wd_black_free_min_gb"]
        new_disk = (
            prev_disk
            if wd_black_free_gb is None
            else (float(wd_black_free_gb) if prev_disk is None else min(float(prev_disk), float(wd_black_free_gb)))
        )
        new_conc_peak = max(int(existing["peak_concurrent_runs"] or 0), int(active_agent_runs or 0))
        new_warn = int(existing["warn_samples"] or 0) + warn_inc
        new_crit = int(existing["critical_samples"] or 0) + crit_inc

        conn.execute(
            """
            UPDATE resource_daily_aggregates
               SET samples_count = ?,
                   ram_available_min_mb = ?,
                   ram_available_avg_mb = ?,
                   swap_peak_mb = ?,
                   cpu_load_peak = ?,
                   wd_black_free_min_gb = ?,
                   peak_concurrent_runs = ?,
                   warn_samples = ?,
                   critical_samples = ?,
                   updated_at = ?
             WHERE day_utc = ?
            """,
            (
                new_cnt,
                new_ram_min,
                new_ram_avg,
                new_swap,
                new_cpu,
                new_disk,
                new_conc_peak,
                new_warn,
                new_crit,
                now,
                day_utc,
            ),
        )

    # ── Queries ──────────────────────────────────────────────────────────────

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            return dict(row) if row else None

    def get_run_detail(self, run_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            run = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if not run:
                return None
            wi = conn.execute(
                "SELECT * FROM work_items WHERE id = ?", (run["work_item_id"],)
            ).fetchone()
            replay = conn.execute(
                "SELECT * FROM run_replay_snapshots WHERE run_id = ?", (run_id,)
            ).fetchone()
            verifs = conn.execute(
                "SELECT * FROM verification_results WHERE run_id = ? ORDER BY created_at DESC",
                (run_id,),
            ).fetchall()
            events = conn.execute(
                "SELECT * FROM run_events WHERE run_id = ? ORDER BY id ASC", (run_id,)
            ).fetchall()
            locks = conn.execute(
                "SELECT * FROM execution_locks WHERE owner_run_id = ? ORDER BY acquired_at DESC",
                (run_id,),
            ).fetchall()
            return {
                "run": dict(run),
                "work_item": dict(wi) if wi else None,
                "replay": dict(replay) if replay else None,
                "verifications": [dict(v) for v in verifs],
                "events": [dict(e) for e in events],
                "locks": [dict(l) for l in locks],
            }

    def save_run_verify_cfg(self, run_id: str, cfg: dict[str, Any]) -> None:
        """Persist JSON-serializable verification config on `runs` so it survives server restarts."""
        serializable = {
            k: v
            for k, v in cfg.items()
            if not callable(v)
        }
        now = utc_now_iso()
        with self.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            conn.execute(
                "UPDATE runs SET verify_cfg_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(serializable, ensure_ascii=False), now, run_id),
            )

    def get_run_verify_cfg(self, run_id: str) -> dict[str, Any]:
        with self.connection() as conn:
            row = conn.execute("SELECT verify_cfg_json FROM runs WHERE id = ?", (run_id,)).fetchone()
            if not row or not row["verify_cfg_json"]:
                return {}
            try:
                parsed = json.loads(row["verify_cfg_json"])
                return parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                return {}

    def record_conversational_run(
        self,
        *,
        project_id: str,
        feature_id: str | None,
        conversation_id: str | None,
        adapter_id: str,
        model: str,
        run_kind: str,
        title: str,
        repo_root: str,
        execution_cwd: str,
        ok: bool,
        cancelled: bool = False,
        timed_out: bool = False,
        duration_ms: int | None = None,
        usage: dict[str, Any] | None = None,
        session_id: str = "",
        error_message: str = "",
        context_tokens_est: int | None = None,
    ) -> dict[str, Any] | None:
        """Record a Chat Q&A or Planning CLI turn into `runs` so KPIEngine and daily token budgets see real spend."""
        now = utc_now_iso()
        u = usage or {}
        in_tok = u.get("input_tokens")
        out_tok = u.get("output_tokens")
        tot_tok = u.get("total_tokens")
        if tot_tok is None and (in_tok is not None or out_tok is not None):
            tot_tok = int(in_tok or 0) + int(out_tok or 0)
        cache_tok = u.get("cache_read_tokens") if u.get("cache_read_tokens") is not None else u.get("cached_input_tokens")
        think_tok = u.get("thinking_tokens")
        cost_usd = u.get("cost_usd")
        exec_status = (
            ExecutionStatus.CANCELLED.value
            if cancelled
            else ExecutionStatus.TIMED_OUT.value
            if timed_out
            else ExecutionStatus.SUCCEEDED.value
            if ok
            else ExecutionStatus.FAILED.value
        )
        wi_status = WorkItemStatus.DONE.value if ok else (WorkItemStatus.CANCELLED.value if cancelled else WorkItemStatus.BLOCKED.value)
        wi_id = new_id("wi")
        rid = new_id("run")
        try:
            with self.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                # Ensure adapter_id exists in adapter_capabilities (FK guard)
                has_adp = conn.execute(
                    "SELECT 1 FROM adapter_capabilities WHERE adapter_id = ?", (adapter_id,)
                ).fetchone()
                if not has_adp:
                    return None
                conn.execute(
                    """
                    INSERT INTO work_items(
                        id, project_id, feature_id, execution_profile, title,
                        origin_surface, status, integration_status, risk_level,
                        max_attempts, attempt_count, conversation_id,
                        created_at, updated_at, completed_at
                    ) VALUES (?, ?, ?, 'investigate', ?, 'chat', ?, 'not_applicable', 'low', 1, 1, ?, ?, ?, ?)
                    """,
                    (
                        wi_id,
                        project_id,
                        feature_id,
                        (title or f"{run_kind} turn")[:120],
                        wi_status,
                        conversation_id,
                        now,
                        now,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO runs(
                        id, work_item_id, project_id, feature_id, execution_profile,
                        attempt_number, adapter_id, model, adapter_session_id,
                        execution_status, verification_status, approval_status,
                        repo_root, execution_cwd, base_git_commit, log_dir,
                        timeout_seconds, error_message,
                        context_tokens_est, input_tokens, output_tokens, total_tokens,
                        cached_input_tokens, thinking_tokens, cost_usd, duration_ms,
                        run_kind, created_at, started_at, finished_at, updated_at
                    ) VALUES (
                        ?, ?, ?, ?, 'investigate',
                        1, ?, ?, ?,
                        ?, 'skipped', 'not_required',
                        ?, ?, '', '',
                        0, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?, ?, ?
                    )
                    """,
                    (
                        rid,
                        wi_id,
                        project_id,
                        feature_id,
                        adapter_id,
                        model[:120],
                        session_id[:120],
                        exec_status,
                        repo_root,
                        execution_cwd,
                        error_message[:300],
                        context_tokens_est,
                        int(in_tok) if in_tok is not None else None,
                        int(out_tok) if out_tok is not None else None,
                        int(tot_tok) if tot_tok is not None else None,
                        int(cache_tok) if cache_tok is not None else None,
                        int(think_tok) if think_tok is not None else None,
                        float(cost_usd) if cost_usd is not None else None,
                        int(duration_ms) if duration_ms is not None else None,
                        run_kind,
                        now,
                        now,
                        now,
                        now,
                    ),
                )
                return {"run_id": rid, "work_item_id": wi_id}
        except Exception:
            return None

    def list_runs(
        self,
        *,
        project_id: str | None = None,
        feature_id: str | None = None,
        execution_status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if project_id:
            clauses.append("r.project_id = ?")
            params.append(project_id)
        if feature_id:
            clauses.append("r.feature_id = ?")
            params.append(feature_id)
        if execution_status:
            clauses.append("r.execution_status = ?")
            params.append(execution_status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(200, int(limit))))
        with self.connection() as conn:
            has_conv_id = "conversation_id" in self._get_work_items_columns(conn)
            conv_col_sql = "w.conversation_id AS conversation_id" if has_conv_id else "NULL AS conversation_id"
            rows = conn.execute(
                f"""
                SELECT r.*,
                       p.slug AS project_slug,
                       p.display_name AS project_name,
                       w.title AS work_item_title,
                       w.status AS work_item_status,
                       w.integration_status AS work_item_integration_status,
                       {conv_col_sql},
                       lv.score AS verification_score,
                       lv.h1_deterministic AS h1_deterministic,
                       lv.h2_security AS h2_security,
                       lv.h3_source_integrity AS h3_source_integrity
                  FROM runs r
                  JOIN projects_ref p ON p.project_id = r.project_id
                  JOIN work_items w ON w.id = r.work_item_id
                  -- idx_verif_run supplies the latest row without ranking the full history.
                  LEFT JOIN verification_results lv ON lv.rowid = (
                      SELECT v.rowid FROM verification_results v
                       WHERE v.run_id = r.id
                       ORDER BY v.created_at DESC, v.rowid ASC LIMIT 1
                  )
                  {where}
                 ORDER BY r.created_at DESC
                 LIMIT ?
                """,
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def count_run_activity(self) -> tuple[int, int]:
        """Return active and queued counts directly from the execution status index."""
        with self.connection() as conn:
            row = conn.execute(
                """SELECT COUNT(*) FILTER (WHERE execution_status != 'queued'),
                          COUNT(*) FILTER (WHERE execution_status = 'queued')
                     FROM runs WHERE execution_status IN ('claimed', 'starting', 'running', 'queued')"""
            ).fetchone()
        return row[0], row[1]

    def list_active_runs(
        self,
        *,
        project_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List all non-terminal Control Plane runs (queued/claimed/starting/running) with project & work-item context."""
        clauses: list[str] = ["r.execution_status IN ('queued', 'claimed', 'starting', 'running')"]
        params: list[Any] = []
        if project_id:
            clauses.append("r.project_id = ?")
            params.append(project_id)
        params.append(max(1, min(200, int(limit))))
        where = f"WHERE {' AND '.join(clauses)}"
        with self.connection() as conn:
            has_conv_id = "conversation_id" in self._get_work_items_columns(conn)
            conv_col_sql = "w.conversation_id AS conversation_id" if has_conv_id else "NULL AS conversation_id"
            rows = conn.execute(
                f"""
                SELECT r.*,
                       p.slug AS project_slug,
                       p.display_name AS project_name,
                       w.title AS work_item_title,
                       w.status AS work_item_status,
                       w.integration_status AS work_item_integration_status,
                       {conv_col_sql}
                  FROM runs r
                  JOIN projects_ref p ON p.project_id = r.project_id
                  JOIN work_items w ON w.id = r.work_item_id
                  {where}
                 ORDER BY r.created_at DESC
                 LIMIT ?
                """,
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    # ── Minimal Chat Job Lifecycle Durability (Phase 7) ──────────────────────

    def create_chat_job(
        self,
        *,
        job_id: str,
        conversation_id: str,
        status: str = "running",
        mode: str = "standard",
        started_at: str | None = None,
        queued_count: int = 0,
        interrupted_reason: str = "",
        state_rev: int = 0,
        worker_pid: int | None = None,
        worker_start_sig: str = "",
        host_boot_id: str = "",
        work_dir: str = "",
    ) -> dict[str, Any]:
        """Persist minimal chat job lifecycle metadata (never SSE stream chunks)."""
        now = utc_now_iso()
        started = started_at or now
        rev_int = max(0, int(state_rev))
        with self.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            cj_cols = self._get_chat_jobs_columns(conn)
            has_worker_cols = "work_dir" in cj_cols
            if has_worker_cols:
                conn.execute(
                    """
                    INSERT INTO chat_jobs(
                        job_id, conversation_id, status, mode,
                        started_at, finished_at, queued_count, interrupted_reason, state_rev,
                        worker_pid, worker_start_sig, host_boot_id, work_dir, updated_at
                    ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(job_id) DO UPDATE SET
                        status = excluded.status,
                        mode = excluded.mode,
                        queued_count = excluded.queued_count,
                        interrupted_reason = excluded.interrupted_reason,
                        state_rev = excluded.state_rev,
                        worker_pid = COALESCE(excluded.worker_pid, chat_jobs.worker_pid),
                        worker_start_sig = CASE WHEN excluded.worker_start_sig != '' THEN excluded.worker_start_sig ELSE chat_jobs.worker_start_sig END,
                        host_boot_id = CASE WHEN excluded.host_boot_id != '' THEN excluded.host_boot_id ELSE chat_jobs.host_boot_id END,
                        work_dir = CASE WHEN excluded.work_dir != '' THEN excluded.work_dir ELSE chat_jobs.work_dir END,
                        updated_at = excluded.updated_at
                    WHERE excluded.state_rev > chat_jobs.state_rev
                    """,
                    (
                        job_id,
                        conversation_id,
                        status,
                        mode or "standard",
                        started,
                        max(0, int(queued_count)),
                        (interrupted_reason or "")[:300],
                        rev_int,
                        int(worker_pid) if worker_pid is not None else None,
                        (worker_start_sig or "")[:300],
                        (host_boot_id or "")[:64],
                        (work_dir or "")[:500],
                        now,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO chat_jobs(
                        job_id, conversation_id, status, mode,
                        started_at, finished_at, queued_count, interrupted_reason, state_rev, updated_at
                    ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
                    ON CONFLICT(job_id) DO UPDATE SET
                        status = excluded.status,
                        mode = excluded.mode,
                        queued_count = excluded.queued_count,
                        interrupted_reason = excluded.interrupted_reason,
                        state_rev = excluded.state_rev,
                        updated_at = excluded.updated_at
                    WHERE excluded.state_rev > chat_jobs.state_rev
                    """,
                    (
                        job_id,
                        conversation_id,
                        status,
                        mode or "standard",
                        started,
                        max(0, int(queued_count)),
                        (interrupted_reason or "")[:300],
                        rev_int,
                        now,
                    ),
                )
            row = conn.execute("SELECT * FROM chat_jobs WHERE job_id = ?", (job_id,)).fetchone()
            return dict(row) if row else {
                "job_id": job_id,
                "conversation_id": conversation_id,
                "status": status,
                "mode": mode or "standard",
                "started_at": started,
                "finished_at": None,
                "queued_count": max(0, int(queued_count)),
                "interrupted_reason": (interrupted_reason or "")[:300],
                "state_rev": rev_int,
                "worker_pid": int(worker_pid) if worker_pid is not None else None,
                "worker_start_sig": (worker_start_sig or "")[:300],
                "host_boot_id": (host_boot_id or "")[:64],
                "work_dir": (work_dir or "")[:500],
                "updated_at": now,
            }

    def update_chat_job(
        self,
        job_id: str,
        *,
        status: str | None = None,
        mode: str | None = None,
        queued_count: int | None = None,
        finished_at: str | None = None,
        interrupted_reason: str | None = None,
        state_rev: int | None = None,
        worker_pid: int | None = None,
        worker_start_sig: str | None = None,
        host_boot_id: str | None = None,
        work_dir: str | None = None,
        only_if_active: bool = False,
        full_snapshot: bool = False,
    ) -> dict[str, Any] | None:
        """Update persisted chat job lifecycle fields without touching SSE payloads.

        When `full_snapshot=True`, atomically writes all 6 lifecycle columns
        (`status`, `mode`, `queued_count`, `finished_at`, `interrupted_reason`,
        `state_rev`) guarded by `state_rev < ?` (and `status IN ('running', 'cancelling')`
        when `only_if_active=True`) to prevent stale out-of-order writes and lost partial updates.
        """
        now = utc_now_iso()
        with self.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            cj_cols = self._get_chat_jobs_columns(conn)
            has_worker_cols = "work_dir" in cj_cols
            if full_snapshot:
                if status is None or state_rev is None:
                    raise ValueError("full_snapshot update_chat_job requires status and state_rev")
                rev_int = int(state_rev)
                sets = [
                    "status = ?",
                    "mode = ?",
                    "queued_count = ?",
                    "finished_at = ?",
                    "interrupted_reason = ?",
                    "state_rev = ?",
                    "updated_at = ?",
                ]
                params: list[Any] = [
                    status,
                    mode or "standard",
                    max(0, int(queued_count or 0)),
                    finished_at,
                    str(interrupted_reason or "")[:300],
                    rev_int,
                    now,
                ]
                if has_worker_cols:
                    if worker_pid is not None:
                        sets.append("worker_pid = ?")
                        params.append(int(worker_pid))
                    if worker_start_sig is not None:
                        sets.append("worker_start_sig = ?")
                        params.append(str(worker_start_sig)[:300])
                    if host_boot_id is not None:
                        sets.append("host_boot_id = ?")
                        params.append(str(host_boot_id)[:64])
                    if work_dir is not None:
                        sets.append("work_dir = ?")
                        params.append(str(work_dir)[:500])
                params.extend([job_id, rev_int])
                where_clause = (
                    "job_id = ? AND state_rev < ? AND status IN ('running', 'cancelling')"
                    if only_if_active
                    else "job_id = ? AND state_rev < ?"
                )
                sql = f"UPDATE chat_jobs SET {', '.join(sets)} WHERE {where_clause}"
            else:
                sets = ["updated_at = ?"]
                params = [now]
                if status is not None:
                    sets.append("status = ?")
                    params.append(status)
                if mode is not None:
                    sets.append("mode = ?")
                    params.append(mode)
                if queued_count is not None:
                    sets.append("queued_count = ?")
                    params.append(max(0, int(queued_count)))
                if finished_at is not None:
                    sets.append("finished_at = ?")
                    params.append(finished_at)
                if interrupted_reason is not None:
                    sets.append("interrupted_reason = ?")
                    params.append(str(interrupted_reason)[:300])
                if state_rev is not None:
                    sets.append("state_rev = ?")
                    params.append(int(state_rev))
                if has_worker_cols:
                    if worker_pid is not None:
                        sets.append("worker_pid = ?")
                        params.append(int(worker_pid))
                    if worker_start_sig is not None:
                        sets.append("worker_start_sig = ?")
                        params.append(str(worker_start_sig)[:300])
                    if host_boot_id is not None:
                        sets.append("host_boot_id = ?")
                        params.append(str(host_boot_id)[:64])
                    if work_dir is not None:
                        sets.append("work_dir = ?")
                        params.append(str(work_dir)[:500])
                params.append(job_id)
                where_parts = ["job_id = ?"]
                if state_rev is not None:
                    where_parts.append("state_rev < ?")
                    params.append(int(state_rev))
                if only_if_active:
                    where_parts.append("status IN ('running', 'cancelling')")
                sql = f"UPDATE chat_jobs SET {', '.join(sets)} WHERE {' AND '.join(where_parts)}"
            conn.execute(sql, params)
            row = conn.execute("SELECT * FROM chat_jobs WHERE job_id = ?", (job_id,)).fetchone()
            return dict(row) if row else None

    def get_chat_job(self, job_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM chat_jobs WHERE job_id = ?", (job_id,)).fetchone()
            return dict(row) if row else None

    def list_chat_jobs(
        self,
        *,
        conversation_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if conversation_id:
            clauses.append("conversation_id = ?")
            params.append(conversation_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(200, int(limit))))
        with self.connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM chat_jobs {where} ORDER BY started_at DESC LIMIT ?",
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def reconcile_interrupted_chat_jobs(
        self,
        *,
        reason: str = "Server restarted while chat job was in flight; not replayed automatically to avoid duplicate side effects.",
        skip_job_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Mark all non-skipped in-flight (`running`/`cancelling`) chat jobs as `interrupted` on startup.

        Safety contract: NEVER replays chat jobs or CLI commands; surfaces clear status so the
        user decides whether to resend. Live detached chat workers in `skip_job_ids` are preserved
        so the dashboard server can reattach to them seamlessly.
        """
        now = utc_now_iso()
        skip = set(skip_job_ids or ())
        reconciled: list[dict[str, Any]] = []
        with self.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            stale = conn.execute(
                "SELECT * FROM chat_jobs WHERE status IN ('running', 'cancelling') ORDER BY started_at ASC"
            ).fetchall()
            for row in stale:
                rec = dict(row)
                if rec["job_id"] in skip:
                    continue
                q_cnt = int(rec.get("queued_count") or 0)
                eff_reason = reason
                if q_cnt > 0:
                    eff_reason = f"{reason} ({q_cnt} queued follow-up message(s) were not executed.)"
                conn.execute(
                    """
                    UPDATE chat_jobs
                       SET status = 'interrupted',
                           finished_at = COALESCE(finished_at, ?),
                           interrupted_reason = ?,
                           state_rev = state_rev + 1,
                           updated_at = ?
                     WHERE job_id = ?
                    """,
                    (now, eff_reason[:300], now, rec["job_id"]),
                )
                updated = conn.execute(
                    "SELECT * FROM chat_jobs WHERE job_id = ?", (rec["job_id"],)
                ).fetchone()
                if updated:
                    reconciled.append(dict(updated))
        return reconciled


def _split_sql_statements(sql_text: str) -> list[str]:
    """Split SQL text into complete executable statements using sqlite3.complete_statement."""
    stmts: list[str] = []
    buf: list[str] = []
    for line in sql_text.splitlines():
        stripped = line.strip()
        if not buf and (not stripped or stripped.startswith("--")):
            continue
        buf.append(line)
        candidate = "\n".join(buf).strip()
        if candidate and sqlite3.complete_statement(candidate):
            stmts.append(candidate)
            buf = []
    tail = "\n".join(buf).strip()
    if tail:
        non_comment = [ln for ln in tail.splitlines() if ln.strip() and not ln.strip().startswith("--")]
        if non_comment:
            stmts.append(tail)
    return stmts
