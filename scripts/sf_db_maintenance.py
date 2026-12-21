#!/usr/bin/env python3
"""SoftwareFactory SQLite Maintenance, Online Backup & Atomic Rollback Utility.

Provides a clean operational & testable contract before migrations or reloads:
  - `backup`: SQLite Online Backup API (`src.backup(dst)`) + `PRAGMA integrity_check`
    + `os.fsync()` on backup file and backup directory.
  - `restore`: verifies backup integrity, removes stale `-wal`/`-shm` sidecars,
    stages a synced temp copy on the same volume, and performs atomic `os.replace()`.
  - `maintenance`: toggles `kaizen_schema_epoch.maintenance_mode` (DB-level write fence)
    and optional `strict_writer_epoch`.
  - `status`: reports current `schema_version`, `epoch`, `maintenance_mode`, and
    `integrity_check` read-only.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import socket
import sqlite3
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = Path(
    os.environ.get("SF_FACTORY_DB")
    or "/Volumes/WD_BLACK/System/SoftwareFactory/factory.db"
)
DEFAULT_BACKUP_DIR = Path(
    os.environ.get("SF_BACKUP_DIR")
    or "/Volumes/WD_BLACK/Documents/SoftwareFactory/Backups/factory-db"
)


def _fsync_dir(directory: Path) -> None:
    fd = os.open(str(directory), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _integrity_check(db_path: Path) -> tuple[bool, str]:
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True, timeout=5.0)
    try:
        row = conn.execute("PRAGMA integrity_check;").fetchone()
        msg = str(row[0] if row else "empty")
        return msg.lower() == "ok", msg
    finally:
        conn.close()


def _read_schema_info(db_path: Path) -> dict[str, Any]:
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        ver_row = conn.execute(
            "SELECT MAX(version) AS v FROM schema_migrations"
        ).fetchone()
        schema_version = int(ver_row["v"] or 0) if ver_row else 0
        epoch_info: dict[str, Any] = {"epoch": 0, "maintenance_mode": 0, "strict_writer_epoch": 0}
        has_ep = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kaizen_schema_epoch'"
        ).fetchone()
        if has_ep:
            er = conn.execute("SELECT * FROM kaizen_schema_epoch WHERE id='global'").fetchone()
            if er:
                epoch_info = dict(er)
        return {"schema_version": schema_version, **epoch_info}
    finally:
        conn.close()


def backup_database(
    db_path: Path = DEFAULT_DB_PATH,
    *,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
    label: str = "pre-migration",
) -> dict[str, Any]:
    """Create a verified, fsynced SQLite online backup of `db_path`."""
    src_path = Path(db_path).resolve()
    if not src_path.is_file():
        raise FileNotFoundError(f"Database not found: {src_path}")
    bdir = Path(backup_dir)
    bdir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safe_label = "".join(c if c.isalnum() or c in "-_" else "-" for c in (label or "backup"))[:40]
    tmp_dest = bdir / f".tmp-{safe_label}-{ts}.db"
    final_dest = bdir / f"factory-db-{safe_label}-{ts}.db"

    src_conn = sqlite3.connect(str(src_path), timeout=10.0)
    dst_conn = sqlite3.connect(str(tmp_dest), timeout=10.0)
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()

    with tmp_dest.open("rb") as fh:
        os.fsync(fh.fileno())
    ok, msg = _integrity_check(tmp_dest)
    if not ok:
        tmp_dest.unlink(missing_ok=True)
        raise RuntimeError(f"Backup failed PRAGMA integrity_check: {msg}")

    os.replace(tmp_dest, final_dest)
    _fsync_dir(bdir)
    info = _read_schema_info(final_dest)
    return {
        "ok": True,
        "backup_path": str(final_dest),
        "size_bytes": final_dest.stat().st_size,
        "integrity": msg,
        **info,
    }


_LSOF_BIN = "/usr/sbin/lsof"


def _external_open_pids(target: Path) -> list[int]:
    """Return any OTHER OS process IDs currently holding `target` open (fail-closed via `lsof`).

    Fail-closed contract:
      - `lsof` rc==1 with empty stdout & empty stderr -> verified 0 open processes (`[]`).
      - `lsof` rc==0 with empty stderr -> strictly parse integer PIDs on stdout.
      - Missing binary, OSError, timeout, permission/stderr error, unexpected rc, or malformed
        output -> raises `RuntimeError` so restore NEVER proceeds with unverified open writers.
    """
    import subprocess

    try:
        proc = subprocess.run(
            [_LSOF_BIN, "-t", "--", str(target)],
            capture_output=True,
            text=True,
            timeout=5.0,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(
            f"Refusing live restore: unable to inspect open processes via {_LSOF_BIN} ({exc}). "
            "Verify external writers are stopped before restoring."
        ) from exc

    stderr_txt = (proc.stderr or "").strip()
    stdout_txt = (proc.stdout or "").strip()
    if stderr_txt:
        raise RuntimeError(
            f"Refusing live restore: process inspection failed ({_LSOF_BIN} rc={proc.returncode}, stderr={stderr_txt[:200]})."
        )
    if proc.returncode == 1 and not stdout_txt:
        return []
    if proc.returncode != 0:
        raise RuntimeError(
            f"Refusing live restore: ambiguous process inspection output ({_LSOF_BIN} rc={proc.returncode})."
        )

    me = os.getpid()
    pids: list[int] = []
    for raw_ln in stdout_txt.splitlines():
        s = raw_ln.strip()
        if not s:
            continue
        if not s.isdigit():
            raise RuntimeError(
                f"Refusing live restore: malformed PID line from {_LSOF_BIN}: {s[:40]!r}"
            )
        pid = int(s)
        if pid != me:
            pids.append(pid)
    return sorted(set(pids))


def _check_all_db_files_no_external_pids(target: Path) -> None:
    """Fail-closed observation that no external OS process holds `target` or `-wal`/`-shm` sidecars open."""
    ext_pids: set[int] = set()
    for p in (target, Path(str(target) + "-wal"), Path(str(target) + "-shm")):
        if p.exists():
            ext_pids.update(_external_open_pids(p))
    if ext_pids:
        raise RuntimeError(
            f"Refusing live restore while external processes hold DB files open (PIDs={sorted(ext_pids)}). "
            "Stop Dashboard and workers before restoring."
        )


def _check_service_quiesced(target: Path, *, service_port: int | None = None) -> None:
    """Enforce that the Dashboard HTTP service is stopped before restoring the live production DB."""
    port = service_port
    if port is None:
        if target.resolve() != DEFAULT_DB_PATH.resolve():
            return
        port = int(os.environ.get("SF_DASHBOARD_PORT") or "3456")
    if port <= 0:
        return
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.25):
            raise RuntimeError(
                f"Refusing live restore while SoftwareFactory Dashboard is still listening on 127.0.0.1:{port}. "
                "Stop the Dashboard service first before restoring."
            )
    except OSError:
        # Connection refused -> service is stopped on loopback port
        return


def _copy_backup_fd_to_exclusive_stage(src_bak: Path, target: Path) -> Path:
    """Open `src_bak` once via `O_NOFOLLOW`, copy into a random `O_CREAT|O_EXCL|O_NOFOLLOW` stage, and fsync."""
    src_fd = os.open(str(src_bak), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    staged: Path | None = None
    try:
        fst = os.fstat(src_fd)
        if not stat.S_ISREG(fst.st_mode):
            raise RuntimeError(f"Refusing restore: backup source is not a regular file: {src_bak}")
        staged = target.parent / f".restore-{os.getpid()}-{secrets.token_hex(12)}-{target.name}"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        dst_fd = os.open(str(staged), flags, 0o600)
        try:
            while True:
                chunk = os.read(src_fd, 256 * 1024)
                if not chunk:
                    break
                view = memoryview(chunk)
                written = 0
                while written < len(view):
                    n = os.write(dst_fd, view[written:])
                    if n <= 0:
                        raise OSError("short write while staging database restore")
                    written += n
            os.fsync(dst_fd)
        except Exception:
            try:
                os.close(dst_fd)
            except OSError:
                pass
            staged.unlink(missing_ok=True)
            raise
        else:
            os.close(dst_fd)
        return staged
    finally:
        try:
            os.close(src_fd)
        except OSError:
            pass


def restore_database(
    backup_path: Path,
    *,
    db_path: Path = DEFAULT_DB_PATH,
    require_maintenance: bool = True,
    service_port: int | None = None,
) -> dict[str, Any]:
    """Atomically restore a verified backup over `db_path` under mandatory quiescence & rollback protocol.

    Operational contract (enforced in strict order):
      1. Acquire exclusive `fcntl.flock(LOCK_EX | LOCK_NB)` on `<db_path>.maint.lock` FIRST
         (shared `LOCK_SH` with `ControlPlaneDB` and `set_maintenance_flags()`).
      2. Enforce service quiescence (Dashboard loopback listener stopped for live DB / explicit `service_port`),
         `kaizen_schema_epoch.maintenance_mode == 1`, fail-closed `lsof` inspection across `db_path` + `-wal`/`-shm`,
         and `BEGIN EXCLUSIVE` + `PRAGMA wal_checkpoint(TRUNCATE)` on `target`.
      3. Open `backup_path` by `O_NOFOLLOW` descriptor, copy bytes into a random `O_CREAT|O_EXCL|O_NOFOLLOW`
         staged file (`0o600`), `os.fsync()`, and run `PRAGMA integrity_check` on the STAGED file itself
         (eliminating source-replacement and staging-path TOCTOU).
      4. Re-check external open PIDs, preserve a hardlink rollback handle to the prior live inode,
         clear `-wal`/`-shm`, swap via `os.replace(staged, target)`, and fsync parent dir.
      5. Run post-swap `PRAGMA integrity_check`; if it fails, immediately restore the prior live inode
         via `os.replace(prior_link, target)` before raising.

    Note: External uncooperative OS processes outside the service-stop + `.maint.lock` protocol cannot
    be kernel-excluded by `lsof` alone; operators MUST stop all SoftwareFactory services prior to restore.
    """
    import fcntl

    src_bak = Path(backup_path).resolve()
    target = Path(db_path).resolve()
    if not src_bak.is_file():
        raise FileNotFoundError(f"Backup file not found: {src_bak}")

    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(target.name + ".maint.lock")
    staged: Path | None = None
    prior_link: Path | None = None
    prior_recovery_link: Path | None = None
    preserve_recovery_link = False

    with lock_path.open("a+b") as lock_fh:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                f"Refusing restore: active DB transaction or maintenance lock held on {target}"
            ) from exc

        try:
            # 1. Enforced service-stop & live DB quiescence checks (BEFORE staging or touching files)
            _check_service_quiesced(target, service_port=service_port)
            if target.is_file():
                _check_all_db_files_no_external_pids(target)
                if require_maintenance:
                    info_live = _read_schema_info(target)
                    if info_live.get("maintenance_mode") != 1:
                        raise RuntimeError(
                            "Refusing live restore while maintenance_mode != 1. "
                            "Enable maintenance mode (`sf_db_maintenance.py maintenance --on`) and stop services first."
                        )
                probe = sqlite3.connect(str(target), timeout=0.5, isolation_level=None)
                try:
                    probe.execute("BEGIN EXCLUSIVE;")
                    probe.execute("ROLLBACK;")
                    probe.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                except sqlite3.OperationalError as exc:
                    raise RuntimeError(
                        f"Refusing restore: database still has active connections/transactions ({exc})"
                    ) from exc
                finally:
                    probe.close()

            # 2. Descriptor-based copy into random O_CREAT|O_EXCL|O_NOFOLLOW staged file + verify STAGED file!
            staged = _copy_backup_fd_to_exclusive_stage(src_bak, target)
            ok_stage, msg_stage = _integrity_check(staged)
            if not ok_stage:
                raise RuntimeError(f"Refusing to restore corrupt staged backup ({msg_stage}): {src_bak}")

            # 3. Second fail-closed external-process check & service check immediately before swap
            _check_service_quiesced(target, service_port=service_port)
            if target.is_file():
                _check_all_db_files_no_external_pids(target)
                tok = secrets.token_hex(12)
                prior_link = target.parent / f".prior-{os.getpid()}-{tok}-{target.name}"
                prior_recovery_link = target.parent / f".recovery-{os.getpid()}-{tok}-{target.name}"
                os.link(target, prior_link)
                os.link(target, prior_recovery_link)

            # 4. Remove stale WAL/SHM sidecars, swap atomically, fsync, and verify inside ONE rollback handler
            for suffix in ("-wal", "-shm"):
                sidecar = Path(str(target) + suffix)
                sidecar.unlink(missing_ok=True)

            os.replace(staged, target)
            staged = None

            # 5. Post-swap fsync + verification with fail-safe prior-inode rollback
            try:
                _fsync_dir(target.parent)
                ok_after, msg_after = _integrity_check(target)
                if not ok_after:
                    raise RuntimeError(f"Restored database failed integrity_check: {msg_after}")
                info = _read_schema_info(target)
            except Exception as post_exc:
                if prior_link is None or not prior_link.exists():
                    raise RuntimeError(
                        f"CRITICAL: Post-swap restore verification failed with no prior inode available: {post_exc}"
                    ) from post_exc
                try:
                    # Remove any replacement -wal/-shm sidecars BEFORE restoring the prior inode
                    for suffix in ("-wal", "-shm"):
                        Path(str(target) + suffix).unlink(missing_ok=True)
                    os.replace(prior_link, target)
                    prior_link = None
                    _fsync_dir(target.parent)
                    rb_ok, rb_msg = _integrity_check(target)
                    if not rb_ok:
                        raise RuntimeError(f"rolled-back prior inode failed integrity_check: {rb_msg}")
                except Exception as rb_err:
                    # NEVER delete `prior_recovery_link` if ANY rollback step (replace, fsync, or integrity_check) fails!
                    recovery_handle = (
                        prior_recovery_link
                        if (prior_recovery_link is not None and prior_recovery_link.exists())
                        else prior_link
                    )
                    if recovery_handle is not None and recovery_handle.exists():
                        preserve_recovery_link = True
                        raise RuntimeError(
                            f"CRITICAL: Post-swap restore failed ({post_exc}) AND rollback verification/durability failed ({rb_err}); "
                            f"prior database inode preserved at {recovery_handle} for manual recovery"
                        ) from post_exc
                    raise
                raise RuntimeError(
                    f"Post-swap restore verification failed (rolled back prior inode, integrity={rb_msg}): {post_exc}"
                ) from post_exc

            return {
                "ok": True,
                "restored_from": str(src_bak),
                "db_path": str(target),
                "integrity": msg_after,
                **info,
            }
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)
            if prior_link is not None and not preserve_recovery_link:
                prior_link.unlink(missing_ok=True)
            if prior_recovery_link is not None and not preserve_recovery_link:
                prior_recovery_link.unlink(missing_ok=True)
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def set_maintenance_flags(
    db_path: Path = DEFAULT_DB_PATH,
    *,
    maintenance_mode: int | None = None,
    strict_writer_epoch: int | None = None,
) -> dict[str, Any]:
    """Toggle DB-level maintenance fence or strict writer epoch enforcement under shared `.maint.lock`."""
    import fcntl

    target = Path(db_path).resolve()
    lock_path = target.with_name(target.name + ".maint.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_SH)
        try:
            conn = sqlite3.connect(str(target), timeout=10.0)
            try:
                conn.execute("BEGIN IMMEDIATE;")
                has_ep = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kaizen_schema_epoch'"
                ).fetchone()
                if not has_ep:
                    conn.execute("ROLLBACK;")
                    return {"ok": False, "error": "kaizen_schema_epoch table not present (run migration 037 first)"}
                sets: list[str] = []
                vals: list[Any] = []
                if maintenance_mode is not None:
                    sets.append("maintenance_mode = ?")
                    vals.append(1 if int(maintenance_mode) else 0)
                if strict_writer_epoch is not None:
                    sets.append("strict_writer_epoch = ?")
                    vals.append(1 if int(strict_writer_epoch) else 0)
                if sets:
                    sets.append("updated_at = ?")
                    vals.append(datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
                    conn.execute(f"UPDATE kaizen_schema_epoch SET {', '.join(sets)} WHERE id = 'global'", vals)
                conn.execute("COMMIT;")
            finally:
                conn.close()
            return {"ok": True, **_read_schema_info(target)}
        finally:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SoftwareFactory SQLite Maintenance & Rollback Utility")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH), help="Path to factory.db")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Read-only schema, epoch, and integrity status")
    p_bak = sub.add_parser("backup", help="Create verified online backup")
    p_bak.add_argument("--backup-dir", default=str(DEFAULT_BACKUP_DIR))
    p_bak.add_argument("--label", default="pre-migration")

    p_res = sub.add_parser("restore", help="Atomically restore verified backup (clears WAL/SHM)")
    p_res.add_argument("backup_path")

    p_m = sub.add_parser("maintenance", help="Toggle DB maintenance_mode / strict_writer_epoch")
    p_m.add_argument("--on", action="store_true")
    p_m.add_argument("--off", action="store_true")
    p_m.add_argument("--strict-epoch", choices=("0", "1"), default=None)

    args = parser.parse_args(argv)
    db_p = Path(args.db)
    if args.cmd == "status":
        ok, msg = _integrity_check(db_p)
        info = _read_schema_info(db_p)
        print(json.dumps({"ok": ok, "integrity": msg, **info}, indent=2))
        return 0 if ok else 1
    if args.cmd == "backup":
        print(json.dumps(backup_database(db_p, backup_dir=Path(args.backup_dir), label=args.label), indent=2))
        return 0
    if args.cmd == "restore":
        print(json.dumps(restore_database(Path(args.backup_path), db_path=db_p), indent=2))
        return 0
    if args.cmd == "maintenance":
        mm = 1 if args.on else (0 if args.off else None)
        se = int(args.strict_epoch) if args.strict_epoch is not None else None
        res = set_maintenance_flags(db_p, maintenance_mode=mm, strict_writer_epoch=se)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
