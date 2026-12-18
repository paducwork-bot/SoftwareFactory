"""Classify active leases for a dashboard-only restart. Never mutate leases or signal workers."""
from datetime import datetime
import os
from pathlib import Path
import re
import subprocess

from control_plane.run_shim import get_host_boot_id, get_process_start_sig


def independent_review(row, dashboard_pids, root):
    """Only the detached local review CLI can continue across a Dashboard restart."""
    key, kind, owner, acquired = row
    if kind != "resource_review" or not re.fullmatch(r"resource-review:[\w.-]+/[\w.-]+", key):
        return False
    boot, _, raw = (owner or "").partition("|pid=")
    if not boot or not raw.isdecimal() or boot != get_host_boot_id():
        return False
    try:
        pid = int(raw)
        if pid <= 1 or pid in dashboard_pids:
            return False
        sig = get_process_start_sig(pid)
        if float(sig.split("|")[0]) > datetime.fromisoformat(acquired).timestamp():
            return False
        proc = subprocess.check_output(
            ["/bin/ps", "-ww", "-p", raw, "-o", "uid=,ppid=,command="], text=True, timeout=2
        ).split()
        if len(proc) < 5 or proc[:2] != [str(os.getuid()), "1"]:
            return False
        if not re.fullmatch(r"python(?:3(?:\.\d+)?)?", Path(proc[2]).name, re.I):
            return False
        args = proc[3:]
        while args and args[0] in ("-B", "-u"):
            args.pop(0)
        if len(args) < 2 or args[1] != "backfill":
            return False
        cwd = subprocess.check_output(
            ["/usr/sbin/lsof", "-a", "-p", raw, "-d", "cwd", "-Fn"], text=True, timeout=2
        ).splitlines()
        root = Path(root).resolve()
        return (f"n{root}" in cwd and (root / args[0]).resolve() == root / "scripts/sf_resource_reviews.py"
                and get_process_start_sig(pid) == sig)
    except (OSError, ValueError, TypeError, OverflowError, subprocess.SubprocessError):
        return False


def blocking_leases(conn, dashboard_pids, root):
    rows = conn.execute("""SELECT lease_key,workload_kind,host_boot_id,acquired_at
        FROM factory_execution_leases WHERE julianday(expires_at)>julianday('now')""")
    return sum(not independent_review(row, dashboard_pids, root) for row in rows)
