#!/usr/bin/env python3
"""SoftwareFactory — Canonical Chrome DevTools MCP Launcher.

Resolves the target Chrome profile's canonical CDP port from `factory.yaml`
and the canonical `chrome-devtools-mcp` binary strictly under
`/Volumes/WD_BLACK/System/Environments`, validates live ownership/state at
launch (rejecting port mismatches, foreign listeners, unverified launches,
and out-of-volume paths), and execs `chrome-devtools-mcp` with zero stdout
contamination.

Trust model note:
  - Standalone IDE MCP hosts (Antigravity/Codex/Claude) spawn stdio servers
    once at boot before Chrome is opened; therefore `stopped` / `cdp_not_ready`
    profiles are permitted to exec `chrome-devtools-mcp` (lazy-connect after
    `sf chrome open <profile> --wait-ready`).
  - Because `chrome-devtools-mcp` connects directly over loopback `127.0.0.1`,
    post-exec loopback listener changes are an accepted single-user local host
    residual risk; Dashboard chat sessions enforce per-session isolation via
    `LocalMcpBroker` (`dashboard/control_plane/mcp_broker.py`).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

SF_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import chrome_profiles as cp  # noqa: E402

_BLOCKING_OWNERS = frozenset({
    "foreign_listener",
    "managed_port_mismatch",
    "unverified_launch",
    "multiple_processes",
})


def build_launcher_command(
    sf_root: Path,
    profile_name: str,
    *,
    volume_root: Path | None = None,
) -> tuple[Path, list[str], dict[str, str], dict[str, object]]:
    """Validate WD_BLACK volume containment, binary, profile metadata, and live ownership."""
    vol = Path(volume_root) if volume_root is not None else Path("/Volumes/WD_BLACK")
    if volume_root is None and str(vol) != "/Volumes/WD_BLACK":
        raise RuntimeError(f"Non-canonical WD_BLACK volume rejected: {vol}")
    if not vol.is_dir():
        raise RuntimeError(f"WD_BLACK storage volume is not mounted ({vol}).")
    vol_real = vol.resolve(strict=True)

    # Enforce that sf_root itself resides physically inside the canonical WD_BLACK volume
    if not sf_root.is_dir():
        raise RuntimeError(f"SoftwareFactory root not found: {sf_root}")
    sf_real = sf_root.resolve(strict=True)
    try:
        sf_real.relative_to(vol_real)
    except ValueError as exc:
        raise RuntimeError(f"SoftwareFactory root escapes WD_BLACK volume: {sf_real}") from exc

    binary = cp.resolve_chrome_devtools_mcp_binary(volume_root=volume_root)

    manifest = cp.parse_chrome_profiles_manifest(sf_real)
    clean_name = (profile_name or "").strip()
    meta = manifest["profiles"].get(clean_name)
    if not isinstance(meta, dict):
        raise RuntimeError(f"Chrome profile {clean_name!r} is not registered in factory.yaml.")
    if meta.get("keychain_mode") != cp.DEFAULT_KEYCHAIN_MODE:
        raise RuntimeError(f"Chrome profile {clean_name!r} must use mock keychain.")
    if meta.get("profile_directory") != cp.DEFAULT_PROFILE_DIRECTORY:
        raise RuntimeError(f"Chrome profile {clean_name!r} must use Default profile directory.")
    port = meta.get("debug_port")
    if not isinstance(port, int) or not (1 <= port <= 65535):
        raise RuntimeError(f"Chrome profile {clean_name!r} has invalid debug_port in factory.yaml.")

    # Verify canonical managed root and profile directory reside physically inside WD_BLACK (never Zone 1)
    managed_root = cp.profiles_root(sf_real)
    managed_root_real = managed_root.resolve(strict=False)
    try:
        managed_root_real.relative_to(vol_real)
    except ValueError as exc:
        raise RuntimeError(f"Managed Chrome profiles root escapes WD_BLACK volume: {managed_root_real}") from exc

    pdir = cp.resolve_profile_dir(sf_real, clean_name)
    pdir_real = pdir.resolve(strict=False)
    try:
        pdir_real.relative_to(managed_root_real)
        pdir_real.relative_to(vol_real)
    except ValueError as exc:
        raise RuntimeError(f"Chrome profile {clean_name!r} escapes managed WD_BLACK root: {pdir_real}") from exc

    state = cp.get_profile_cdp_state(sf_real, clean_name, manifest=manifest, timeout=0.6)
    owner = str(state.get("owner_classification") or "")
    if owner in _BLOCKING_OWNERS:
        if owner == "managed_port_mismatch":
            raise RuntimeError(
                f"Chrome profile '{clean_name}' is running on mismatched CDP port "
                f":{state.get('live_debug_port')} (configured :{port}, pid={state.get('listener_pid')}). "
                "Refusing to attach to mismatched port."
            )
        if owner == "foreign_listener":
            raise RuntimeError(
                f"Configured CDP port :{port} for profile '{clean_name}' is occupied by an unverified/foreign process."
            )
        if owner == "unverified_launch":
            issues = ", ".join(state.get("launch_issues") or []) or "invalid_flags"
            raise RuntimeError(
                f"Chrome profile '{clean_name}' is running with unverified flags ({issues}). Refusing to attach."
            )
        raise RuntimeError(
            f"Multiple Chrome processes detected for profile '{clean_name}' (pids={state.get('pids')}). Refusing to attach."
        )

    argv = [
        str(binary),
        "--browserUrl",
        f"http://127.0.0.1:{port}",
        "--no-usage-statistics",
    ]
    sys_dir = vol_real / "System"
    npm_global = sys_dir / "Environments" / "npm-global"
    caches = sys_dir / "Caches"
    temp_dir = sys_dir / "Temp"
    env = dict(os.environ)
    env.update({
        "PATH": f"{npm_global / 'bin'}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        "NPM_CONFIG_PREFIX": str(npm_global),
        "NPM_CONFIG_CACHE": str(caches / "npm_cache"),
        "PUPPETEER_CACHE_DIR": str(caches / "puppeteer"),
        "PUPPETEER_SKIP_DOWNLOAD": "true",
        "XDG_CACHE_HOME": str(caches),
        "TMPDIR": str(temp_dir),
    })
    return binary, argv, env, state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Canonical launcher for SoftwareFactory Chrome DevTools MCP")
    parser.add_argument("--profile", required=True, help="Registered Chrome profile name in factory.yaml (e.g. web-qa)")
    parser.add_argument("--check-only", action="store_true", help="Validate without execing chrome-devtools-mcp")
    args = parser.parse_args(argv)

    try:
        binary, cmd_argv, env, state = build_launcher_command(SF_ROOT, args.profile)
    except Exception as exc:
        sys.stderr.write(f"sf_chrome_mcp_launcher: {exc}\n")
        return 1

    if args.check_only:
        sys.stderr.write(
            f"sf_chrome_mcp_launcher: OK profile={args.profile} port={state['configured_debug_port']} "
            f"owner={state['owner_classification']} ready_now={bool(state.get('cdp_ready_on_configured_port'))} "
            f"bin={binary}\n"
        )
        return 0

    os.execve(str(binary), cmd_argv, env)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
