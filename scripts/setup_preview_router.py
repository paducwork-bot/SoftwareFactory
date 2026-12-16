#!/usr/bin/env python3
"""Idempotent one-time setup for the SoftwareFactory Wildcard Preview Router.

Default run:
  1. Verifies `/Volumes/WD_BLACK/System` is mounted (never falls back to internal SSD).
  2. Initializes `/Volumes/WD_BLACK/System/SoftwareFactory/preview-routes.json` (mode 0600) if missing.
  3. Writes & starts `~/Library/LaunchAgents/com.softwarefactory.preview-router.plist`
     listening strictly on `127.0.0.1:3458` (tiny launchd stdio logs under `~/Library/Logs/softwarefactory/`
     because macOS launchd cannot open stdout/stderr paths directly on `/Volumes/WD_BLACK`).
  4. Probes `http://127.0.0.1:3458/__sf_preview_router_health`.

Optional flags:
  --status             Read-only diagnostic of router, routes file, and cloudflared wildcard rule.
  --apply-cloudflared  Back up `~/.cloudflared/config.yml`, add/sync `"*.mexxai.com" -> 127.0.0.1:3458`,
                       validate with `cloudflared`, and reload `com.cloudflare.cloudflared.mexxai`.
  --apply-dns          Run `cloudflared tunnel route dns <tunnel-id> *.mexxai.com` (prints manual CNAME on failure).
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

SF_ROOT = Path(os.environ.get("SF_ROOT") or Path(__file__).resolve().parent.parent).resolve()
DASHBOARD_DIR = SF_ROOT / "dashboard"
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))

from preview_router_store import (  # noqa: E402
    DEFAULT_PREVIEW_ROUTES_FILE,
    get_preview_domain,
    get_preview_router_port,
    get_preview_routes_file,
    load_preview_routes,
    probe_preview_router,
)

ROUTER_LABEL = "com.softwarefactory.preview-router"
CF_LABEL = "com.cloudflare.cloudflared.mexxai"


def _ensure_wd_black_mounted() -> None:
    if not Path("/Volumes/WD_BLACK/System").is_dir():
        print("❌ /Volumes/WD_BLACK/System is not mounted — stopping to protect internal SSD.", file=sys.stderr)
        raise SystemExit(1)


def _extract_tunnel_id(raw_yml: str) -> str:
    m = re.search(r"^\s*tunnel:\s*['\"]?([a-zA-Z0-9-]+)['\"]?\s*(?:#.*)?$", raw_yml or "", re.M)
    return m.group(1).strip() if m else ""


def _parse_wildcard_status(cf_cfg: Path, domain: str, router_port: int) -> tuple[bool, str, str]:
    if not cf_cfg.is_file():
        return False, "", f"missing ({cf_cfg})"
    try:
        raw = cf_cfg.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return False, "", f"unreadable ({exc})"
    from control_plane.mission_engine import MissionEngine

    ports = MissionEngine._parse_cloudflared_ingress_ports(raw)
    tid = _extract_tunnel_id(raw)
    wc_key = f"*.{domain}"
    mapped = ports.get(wc_key)
    if mapped == router_port:
        return True, tid, f"configured ({wc_key} -> http://127.0.0.1:{router_port})"
    if mapped:
        return False, tid, f"mismatch ({wc_key} -> port {mapped}, expected {router_port})"
    return False, tid, f"missing wildcard rule ({wc_key})"


def _init_routes_file(routes_path: Path, domain: str) -> None:
    parent_existed = routes_path.parent.exists()
    routes_path.parent.mkdir(parents=True, exist_ok=True)
    if not parent_existed:
        os.chmod(routes_path.parent, 0o700)
    if not routes_path.is_file():
        payload = {
            "version": 1,
            "domain": domain,
            "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "routes": {},
        }
        tmp = routes_path.with_suffix(".json.tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, indent=2) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, routes_path)
        print(f"✅ Initialized {routes_path} (mode 0600)")
    else:
        os.chmod(routes_path, 0o600)
        print(f"✓ Routes file ready: {routes_path}")


def _install_launch_agent(routes_path: Path, domain: str, router_port: int, cf_cfg: Path) -> None:
    router_script = DASHBOARD_DIR / "preview_router.mjs"
    if not router_script.is_file():
        print(f"❌ Missing router script: {router_script}", file=sys.stderr)
        raise SystemExit(1)

    node_bin = shutil.which("node") or "/opt/homebrew/bin/node"
    if not Path(node_bin).is_file():
        print(f"❌ Node.js binary not found: {node_bin}", file=sys.stderr)
        raise SystemExit(1)

    # Match com.softwarefactory.dashboard.plist: macOS launchd rejects StandardOutPath on /Volumes/WD_BLACK.
    log_dir = Path.home() / "Library" / "Logs" / "softwarefactory"
    log_dir.mkdir(parents=True, exist_ok=True)

    boot_wait = Path.home() / "System" / "Scripts" / "boot_wait_exec.sh"
    base_cmd = [node_bin, str(router_script)]
    prog_args = (
        [str(boot_wait), "--min-uptime", "10", "--wait-wd-black", "--chdir", str(SF_ROOT), "--", *base_cmd]
        if boot_wait.is_file()
        else base_cmd
    )

    plist_obj = {
        "Label": ROUTER_LABEL,
        "ProgramArguments": prog_args,
        "WorkingDirectory": str(Path.home()) if boot_wait.is_file() else str(SF_ROOT),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 5,
        "StandardOutPath": str(log_dir / "sf-preview-router.out.log"),
        "StandardErrorPath": str(log_dir / "sf-preview-router.err.log"),
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "TMPDIR": "/Volumes/WD_BLACK/System/Temp",
            "SF_PREVIEW_ROUTER_BIND": "127.0.0.1",
            "SF_PREVIEW_ROUTER_PORT": str(router_port),
            "SF_PREVIEW_PORT": str(os.environ.get("SF_PREVIEW_PORT") or "3457"),
            "SF_PREVIEW_ROUTER_DOMAIN": domain,
            "SF_PREVIEW_ROUTES_FILE": str(routes_path),
            "SF_CLOUDFLARED_CONFIG": str(cf_cfg),
        },
    }

    plist_path = Path.home() / "Library" / "LaunchAgents" / f"{ROUTER_LABEL}.plist"
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist_path.write_bytes(plistlib.dumps(plist_obj))
    print(f"✅ Wrote LaunchAgent: {plist_path}")

    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{ROUTER_LABEL}"], capture_output=True, timeout=10)
    for _ in range(12):
        chk = subprocess.run(["launchctl", "print", f"gui/{uid}/{ROUTER_LABEL}"], capture_output=True, timeout=5)
        if chk.returncode != 0:
            break
        time.sleep(0.5)

    bs = None
    for _ in range(4):
        bs = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)], capture_output=True, text=True, timeout=15)
        if bs.returncode == 0:
            break
        chk = subprocess.run(["launchctl", "print", f"gui/{uid}/{ROUTER_LABEL}"], capture_output=True, timeout=5)
        if chk.returncode == 0:
            bs = chk
            break
        time.sleep(1.0)
    if bs is None or bs.returncode != 0:
        err = ((getattr(bs, "stderr", "") or "") + " " + (getattr(bs, "stdout", "") or "")).strip()
        print(f"❌ launchctl bootstrap failed: {err}", file=sys.stderr)
        raise SystemExit(1)

    subprocess.run(["launchctl", "kickstart", "-k", f"gui/{uid}/{ROUTER_LABEL}"], capture_output=True, timeout=10)

    for _ in range(15):
        ok, msg = probe_preview_router(router_port, timeout_seconds=1.5)
        if ok:
            print(f"✅ Preview Router healthy on http://127.0.0.1:{router_port} ({msg})")
            return
        time.sleep(0.5)

    ok, msg = probe_preview_router(router_port, timeout_seconds=1.5)
    print(f"❌ Preview Router did not become healthy on 127.0.0.1:{router_port} ({msg})", file=sys.stderr)
    print(f"   Check logs: {log_dir / 'sf-preview-router.err.log'}", file=sys.stderr)
    raise SystemExit(1)


def _apply_cloudflared(cf_cfg: Path, domain: str, router_port: int) -> str:
    if not cf_cfg.is_file():
        print(f"❌ cloudflared config not found: {cf_cfg}", file=sys.stderr)
        raise SystemExit(1)
    cf_bin = shutil.which("cloudflared") or "/opt/homebrew/bin/cloudflared"
    if not Path(cf_bin).is_file():
        print(f"❌ cloudflared binary not found: {cf_bin}", file=sys.stderr)
        raise SystemExit(1)

    from control_plane.mission_engine import MissionEngine

    raw_yml = cf_cfg.read_text(encoding="utf-8")
    tid = _extract_tunnel_id(raw_yml)
    wc_host = f"*.{domain}"
    updated_yml, action = MissionEngine._upsert_cloudflared_ingress(raw_yml, wc_host, router_port)
    if action == "unchanged":
        print(f"✓ cloudflared ingress already maps {wc_host} -> http://127.0.0.1:{router_port}")
        return tid

    bak = cf_cfg.with_name(f"config.yml.bak-{datetime.now().strftime('%Y%m%d%H%M%S')}")
    bak.write_text(raw_yml, encoding="utf-8")
    os.chmod(bak, 0o600)
    cf_cfg.write_text(updated_yml, encoding="utf-8")

    val = subprocess.run(
        [cf_bin, "tunnel", "--config", str(cf_cfg), "ingress", "validate"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if val.returncode != 0:
        cf_cfg.write_text(raw_yml, encoding="utf-8")
        print(f"❌ cloudflared ingress validate failed (restored {bak}): {(val.stderr or val.stdout).strip()}", file=sys.stderr)
        raise SystemExit(1)

    print(f"✅ Updated {cf_cfg} ({action}: {wc_host} -> http://127.0.0.1:{router_port}; backup: {bak.name})")

    uid = os.getuid()
    ks = subprocess.run(["launchctl", "kickstart", "-k", f"gui/{uid}/{CF_LABEL}"], capture_output=True, text=True, timeout=15)
    if ks.returncode == 0:
        print(f"✅ Reloaded LaunchAgent {CF_LABEL}")
    else:
        print(f"⚠️ Could not kickstart {CF_LABEL} (exit {ks.returncode}): {(ks.stderr or ks.stdout).strip()}")
        print(f"   Reload manually if your tunnel uses a different LaunchAgent label.")
    return tid


def _apply_dns(tunnel_id: str, domain: str) -> None:
    if not tunnel_id:
        print(f"⚠️ Could not determine tunnel ID; add DNS CNAME `*` -> `<TUNNEL-ID>.cfargotunnel.com` (Proxied) manually.")
        return
    cf_bin = shutil.which("cloudflared") or "/opt/homebrew/bin/cloudflared"
    res = subprocess.run(
        [cf_bin, "tunnel", "route", "dns", tunnel_id, f"*.{domain}"],
        capture_output=True,
        text=True,
        timeout=25,
    )
    combined = ((res.stdout or "") + " " + (res.stderr or "")).strip()
    if res.returncode == 0:
        print(f"✅ DNS wildcard route created: *.{domain} -> {tunnel_id}.cfargotunnel.com")
    elif "already exists" in combined.lower():
        print(f"✓ DNS record for *.{domain} already exists ({combined[:180]})")
    else:
        print(f"⚠️ `cloudflared tunnel route dns` returned exit {res.returncode}: {combined[:240]}")
        print(f"   Add this record manually in Cloudflare Dashboard -> DNS -> Records ({domain}):")
        print(f"   Type: CNAME | Name: * | Target: {tunnel_id}.cfargotunnel.com | Proxy: Proxied (orange cloud)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Set up SoftwareFactory Wildcard Preview Router.")
    parser.add_argument("--status", action="store_true", help="Print current status without modifying anything.")
    parser.add_argument("--apply-cloudflared", action="store_true", help="Add/sync wildcard ingress rule in ~/.cloudflared/config.yml.")
    parser.add_argument("--apply-dns", action="store_true", help="Create wildcard CNAME via cloudflared tunnel route dns.")
    parser.add_argument("--cloudflared-config", default="", help="Override path to cloudflared config.yml.")
    args = parser.parse_args()

    domain = get_preview_domain()
    router_port = get_preview_router_port()
    routes_path = get_preview_routes_file(DEFAULT_PREVIEW_ROUTES_FILE)
    cf_cfg = Path(args.cloudflared_config).expanduser() if args.cloudflared_config else (Path.home() / ".cloudflared" / "config.yml")

    if args.status:
        ok, msg = probe_preview_router(router_port)
        routes = load_preview_routes(routes_path, domain=domain)
        wc_ok, tid, wc_msg = _parse_wildcard_status(cf_cfg, domain, router_port)
        print(f"Router (127.0.0.1:{router_port}): {'OK' if ok else 'DOWN'} — {msg}")
        print(f"Routes file ({routes_path}): {'exists' if routes_path.is_file() else 'missing'} — {len(routes)} active route(s)")
        print(f"cloudflared wildcard (*.{domain}): {'OK' if wc_ok else 'MISSING/MISMATCH'} — {wc_msg}")
        if tid:
            print(f"Tunnel ID: {tid} (expected DNS CNAME: * -> {tid}.cfargotunnel.com, Proxied)")
        return 0

    _ensure_wd_black_mounted()
    _init_routes_file(routes_path, domain)
    _install_launch_agent(routes_path, domain, router_port, cf_cfg)

    tid = ""
    if args.apply_cloudflared:
        tid = _apply_cloudflared(cf_cfg, domain, router_port)
    else:
        wc_ok, tid, wc_msg = _parse_wildcard_status(cf_cfg, domain, router_port)
        if wc_ok:
            print(f"✓ cloudflared wildcard: {wc_msg}")
        else:
            print(f"ℹ️ cloudflared wildcard not applied yet ({wc_msg}).")
            print("   Run with `--apply-cloudflared` or add manually before `service: http_status:404`:")
            print(f'     - hostname: "*.{domain}"\n       service: http://127.0.0.1:{router_port}')

    if args.apply_dns:
        if not tid and cf_cfg.is_file():
            tid = _extract_tunnel_id(cf_cfg.read_text(encoding="utf-8", errors="replace"))
        _apply_dns(tid, domain)
    elif tid:
        print(f"ℹ️ Ensure Cloudflare DNS has CNAME `*` -> `{tid}.cfargotunnel.com` (Proxied) for *.{domain}.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
