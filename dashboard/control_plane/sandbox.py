"""Minimal Enforceable macOS Seatbelt ExecutionSandbox & AC-26 Gate (Phase 1 + Phase 3 — v4.0.1).

Enforces kernel-level filesystem, cross-adapter credential, and optional network isolation
via `/usr/bin/sandbox-exec`:
  - Read-Only Snapshot mode (`readonly_workspace=True`): blocks all writes globally except
    `/dev`, per-run scratch tmpdir, and selected adapter's minimal state path.
  - Writable Worktree mode (`readonly_workspace=False`, Phase 3): allows writes ONLY inside
    the isolated git worktree (`execution_cwd`), per-run scratch tmpdir, and selected adapter
    state — while kernel-denying live repo, other projects, `factory.db`, `shared/credentials`,
    `~/.ssh`, `~/.aws`, `~/.gnupg`, `Keychains`, AND all other adapters' credential dirs!
  - Network policy (`adapter_only` | `deny_all`): supports `(deny network-outbound)` for
    offline/deterministic executions.
  - `SandboxGate` (AC-26): hard-blocks Unattended Proactive Repair unless `ExecutionSandbox`
    is BOTH enabled AND empirically verified on this host.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .contracts import SandboxGateError, get_host_boot_id, utc_now_iso

SANDBOX_EXEC_BIN = "/usr/bin/sandbox-exec"
MISSION_VERIFY_PORTS = range(3310, 3370)
MCP_BROKER_DEFAULT_PORT = 3459
MCP_BROKER_PORTS = range(3459, 3469)
SANDBOX_POLICY_VERSION = "v4.1-seatbelt-8checks"
HOME_DIR = Path.home().resolve()


ADAPTER_SANDBOX_SCOPES: dict[str, dict[str, list[str]]] = {
    "codex_local": {
        "read_dirs": [
            str(HOME_DIR / ".codex"),
            str((HOME_DIR / ".codex" / "sessions").resolve())
            if (HOME_DIR / ".codex" / "sessions").exists()
            else "",
        ],
        "write_dirs": [
            str(HOME_DIR / ".codex"),
            str((HOME_DIR / ".codex" / "sessions").resolve())
            if (HOME_DIR / ".codex" / "sessions").exists()
            else "",
        ],
    },
    "agy_local": {
        "read_dirs": [
            str(HOME_DIR / ".gemini" / "antigravity"),
            str(HOME_DIR / ".gemini" / "antigravity-cli"),
            str(HOME_DIR / ".gemini" / "config"),
            str(HOME_DIR / "Library" / "Preferences" / "com.apple.security.plist"),
            # Read-only access to login.keychain-db only (needed by Antigravity CLI OAuth;
            # blocking it makes macOS SecurityAgent pop up "Keychain Not Found -> Reset To Defaults").
            # iCloud/Local Items Keychain UUID subdirs, metadata.keychain-db, and ALL writes remain hard-denied below.
            *(
                []
                if str(os.environ.get("SF_AGY_DENY_KEYCHAINS") or "").strip().lower() in ("1", "true", "yes")
                else [str(HOME_DIR / "Library" / "Keychains")]
            ),
        ],
        "write_dirs": [
            str(HOME_DIR / ".gemini" / "antigravity"),
            str(HOME_DIR / ".gemini" / "antigravity-cli"),
        ],
    },
    "gemini_local": {
        "read_dirs": [str(HOME_DIR / ".gemini")],
        "write_dirs": [str(HOME_DIR / ".gemini")],
    },
    "claude_local": {
        "read_dirs": [str(HOME_DIR / ".claude"), str(HOME_DIR / ".claude.json")],
        "write_dirs": [str(HOME_DIR / ".claude"), str(HOME_DIR / ".claude.json")],
    },
    "opencode_local": {
        "read_dirs": [
            str(HOME_DIR / ".local" / "share" / "opencode"),
            str(HOME_DIR / ".config" / "opencode"),
        ],
        "write_dirs": [
            str(HOME_DIR / ".local" / "share" / "opencode"),
            str(HOME_DIR / ".config" / "opencode"),
        ],
    },
    "cursor_local": {
        "read_dirs": [str(HOME_DIR / ".cursor")],
        "write_dirs": [str(HOME_DIR / ".cursor")],
    },
    "ollama_local": {"read_dirs": [], "write_dirs": []},
    "custom_cli": {"read_dirs": [], "write_dirs": []},
    "verifier_external": {"read_dirs": [], "write_dirs": []},
}


def codex_uses_blocked_local_router(env: dict[str, str] | None = None) -> bool:
    """The CLI Seatbelt profile denies localhost, including the local 9Router port."""
    env = os.environ if env is None else env
    if env.get("SF_DISABLE_CLI_SANDBOX", "").strip().lower() in ("1", "true", "yes"):
        return False
    try:
        import tomllib
        from urllib.parse import urlsplit

        home = Path(env.get("CODEX_HOME") or Path.home() / ".codex")
        with (home / "config.toml").open("rb") as stream:
            config = tomllib.load(stream)
        provider = config.get("model_provider", "openai")
        endpoint = config.get("model_providers", {}).get(provider, {}).get("base_url", "")
        url = urlsplit(endpoint)
        return url.hostname in ("localhost", "127.0.0.1", "::1") and url.port == 20128
    except (ImportError, OSError, ValueError, AttributeError, TypeError):
        return False


_WD_BLACK_PACKAGE_CACHE_REL: tuple[str, ...] = (
    ".pnpm-store",
    "System/Caches/npm_cache",
    "System/Caches/pnpm",
    "System/Caches/yarn",
    "System/Caches/corepack",
    "System/Caches/pip_cache",
    "System/Caches/uv",
    "System/Caches/bun",
    "System/Caches/node-gyp",
    "System/Caches/typescript",
    "System/Caches/go-mod",
    "System/Caches/go-build",
    "System/Environments/cargo",
)


def wd_black_package_cache_paths(volume_root: Path | str = "/Volumes/WD_BLACK") -> list[str]:
    """Return scoped WD_BLACK package-manager cache/store directories allowed in writable runs."""
    vol = Path(volume_root).resolve()
    return [str(vol / rel) for rel in _WD_BLACK_PACKAGE_CACHE_REL]


def _sbpl_quote(path_str: str) -> str:
    escaped = path_str.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _path_rule(path_str: str) -> str:
    p = Path(path_str)
    resolved = p.resolve(strict=False)
    if p.is_file():
        return f"(literal {_sbpl_quote(str(resolved))})"
    return f"(subpath {_sbpl_quote(str(resolved))})"


def build_sbpl_profile(
    *,
    adapter_id: str,
    execution_cwd: Path | str,
    run_scratch_dir: Path | str,
    volume_root: Path | str = "/Volumes/WD_BLACK",
    readonly_workspace: bool = True,
    network_policy: str = "adapter_only",
    live_repo_root: Path | str | None = None,
    extra_read_paths: list[str] | None = None,
    extra_write_paths: list[str] | None = None,
    extra_deny_paths: list[str] | None = None,
    allow_docker_socket: bool = False,
    verify_port: int | None = None,
    broker_port: int | None = None,
    chrome_cdp_ports: list[int] | tuple[int, ...] | None = None,
) -> str:
    """Build an enforceable macOS Seatbelt SBPL profile for read-only or writable worktree runs."""
    if verify_port is not None and (
        type(verify_port) is not int or verify_port not in MISSION_VERIFY_PORTS
        or not readonly_workspace or network_policy != "adapter_only"
    ):
        raise SandboxGateError("Invalid mission verification port or sandbox policy")
    if broker_port is not None and (
        type(broker_port) is not int or broker_port not in MCP_BROKER_PORTS
        or network_policy != "adapter_only"
    ):
        raise SandboxGateError("Invalid MCP broker port or sandbox policy")
    if verify_port is not None and broker_port is not None:
        raise SandboxGateError("Cannot combine mission verification port with MCP broker port")
    if type(allow_docker_socket) is not bool or (allow_docker_socket and (readonly_workspace or network_policy == "deny_all")):
        raise SandboxGateError("Invalid Docker socket grant for sandbox policy")
    # Only the out-of-sandbox broker may connect to CDP. Reject stale caller grants.
    if chrome_cdp_ports is not None and chrome_cdp_ports not in ([], ()):
        raise SandboxGateError("Direct CDP access is disabled. Use the scoped MCP broker.")
    home = Path.home().resolve()
    vol = Path(volume_root).resolve()
    cwd_path = Path(execution_cwd).resolve()
    scratch_path = Path(run_scratch_dir).resolve()

    scope = ADAPTER_SANDBOX_SCOPES.get(adapter_id, {"read_dirs": [], "write_dirs": []})
    own_paths = {p for p in (scope.get("read_dirs", []) + scope.get("write_dirs", [])) if p}

    read_allow: list[str] = [
        str(cwd_path),
        str(scratch_path),
        str(vol / "System" / "Environments"),
        str(vol / "System" / "Caches"),
        str(vol / ".pnpm-store"),
        str(vol / "System" / "Scripts" / "wd_black_env.sh"),
    ]
    if adapter_id != "verifier_external":
        read_allow.append(str(home / ".local" / "bin"))
    read_allow.extend(scope.get("read_dirs", []))
    if extra_read_paths:
        read_allow.extend(extra_read_paths)

    write_allow: list[str] = [
        "/dev",
        str(scratch_path),
    ]
    if not readonly_workspace:
        write_allow.append(str(cwd_path))
        write_allow.extend(wd_black_package_cache_paths(vol))
    write_allow.extend(scope.get("write_dirs", []))
    if extra_write_paths:
        write_allow.extend(extra_write_paths)

    raw_docker_sockets = [
        "/var/run/docker.sock",
        "/private/var/run/docker.sock",
        str(home / ".docker" / "run" / "docker.sock"),
        str(home / "Library" / "Containers" / "com.docker.docker" / "Data" / "docker-cli.sock"),
    ]
    docker_socket_literals: list[str] = []
    for sock_p in raw_docker_sockets:
        if sock_p not in docker_socket_literals:
            docker_socket_literals.append(sock_p)
        try:
            resolved_sock = str(Path(sock_p).resolve(strict=False))
            if resolved_sock not in docker_socket_literals:
                docker_socket_literals.append(resolved_sock)
        except OSError:
            pass

    if allow_docker_socket:
        docker_cfg_dir = str(home / ".docker")
        read_allow.append(docker_cfg_dir)
        read_allow.append("/Applications/Docker.app")
        write_allow.append(docker_cfg_dir)
        write_allow.extend(docker_socket_literals)
        read_allow.extend(docker_socket_literals)

    keychains_path = str(home / "Library" / "Keychains")
    sf_docs_root = vol / "Documents" / "SoftwareFactory"
    projects_dir = (sf_docs_root / "projects").resolve(strict=False)
    cwd_inside_projects = False
    try:
        cwd_path.relative_to(projects_dir)
        cwd_inside_projects = (cwd_path != projects_dir)
    except ValueError:
        cwd_inside_projects = False

    hard_deny_read: list[str] = [
        str(home / ".ssh"),
        str(home / ".aws"),
        str(home / ".gnupg"),
        str(home / ".kube"),
        str(home / ".netrc"),
        str(home / ".cloudflared"),
        str(home / ".config" / "gh"),
        str(home / ".npmrc"),
        str(home / ".pypirc"),
        str(home / ".git-credentials"),
        str(vol / "System" / "SoftwareFactory"),
        str(vol / "System" / "SoftwareFactory" / "auth"),
        str(vol / "System" / "Environments" / "rclone"),
        str(sf_docs_root / "dashboard" / "data"),
        str(sf_docs_root / "Backups"),
        str(sf_docs_root / "factory.yaml"),
        str(sf_docs_root / "shared" / "credentials"),
        str(sf_docs_root / "shared" / "chrome-profiles"),
        str(vol / "System" / "Chrome_Profiles"),
        str(home / "Library" / "Application Support" / "Google" / "Chrome"),
    ]
    if not cwd_inside_projects:
        hard_deny_read.append(str(projects_dir))
    if keychains_path not in own_paths:
        hard_deny_read.append(keychains_path)
    else:
        # Even when agy_local has read-only access to login.keychain-db, hard-deny iCloud/Local Items
        # Keychain UUID subdirectories and metadata.keychain-db, and ALWAYS deny all Keychain writes.
        kc_dir = Path(keychains_path)
        hard_deny_read.append(str(kc_dir / "metadata.keychain-db"))
        try:
            if kc_dir.is_dir():
                for child in sorted(kc_dir.iterdir()):
                    if child.is_dir():
                        hard_deny_read.append(str(child))
        except OSError:
            pass
    if not allow_docker_socket:
        hard_deny_read.append(str(home / ".docker"))

    # Phase 3 cross-adapter credential isolation: hard-deny unrelated adapters' credential directories!
    for other_id, other_scope in ADAPTER_SANDBOX_SCOPES.items():
        if other_id == adapter_id:
            continue
        for p in other_scope.get("read_dirs", []):
            if not p or p in own_paths:
                continue
            # Avoid denying parent of own path (e.g. ~/.gemini vs ~/.gemini/antigravity),
            # while still denying child directories belonging to other adapters!
            if any(op.startswith(p + "/") for op in own_paths):
                continue
            hard_deny_read.append(p)

    # Explicitly deny live repo root if distinct from isolated execution_cwd
    if live_repo_root:
        lr = Path(live_repo_root).resolve()
        if lr != cwd_path:
            hard_deny_read.append(str(lr))

    if extra_deny_paths:
        hard_deny_read.extend(extra_deny_paths)

    def _dedup(items: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for x in items:
            s = str(x).strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
        return out

    read_allow = _dedup(read_allow)
    write_allow = _dedup(write_allow)
    hard_deny_read = _dedup(hard_deny_read)

    lines: list[str] = [
        "(version 1)",
        ";; SoftwareFactory Minimal Enforceable ExecutionSandbox (v4.0.1 — Phase 1/3)",
        "(allow default)",
        "",
        ";; 1. Default-deny all writes; allow only /dev, scratch tmp, adapter state, and worktree (if writable)",
        "(deny file-write*)",
        "(allow file-write*",
    ]
    for p in write_allow:
        lines.append(f"    {_path_rule(p)}")
    lines.append(")")
    lines.append("")
    lines.append(";; 2. Default-deny reading user home data and external WD_BLACK volume data")
    if adapter_id == "verifier_external":
        lines.append(f"(deny file-read* (subpath {_sbpl_quote(str(home))}))")
    else:
        lines.append(f"(deny file-read-data (subpath {_sbpl_quote(str(home))}))")
    lines.append(f"(deny file-read-data (subpath {_sbpl_quote(str(vol))}))")
    if cwd_inside_projects:
        lines.append(f"(deny file-read* (subpath {_sbpl_quote(str(projects_dir))}))")
        lines.append(f"(deny file-write* (subpath {_sbpl_quote(str(projects_dir))}))")
        # Allow lstat/stat ONLY on literal ancestor directories leading to cwd_path so
        # Node/pnpm/Turborepo realpath probes work without exposing readdir or sibling projects.
        ancestors: list[Path] = []
        cur = cwd_path.parent
        while cur != projects_dir and projects_dir in cur.parents:
            ancestors.append(cur)
            cur = cur.parent
        ancestors.append(projects_dir)
        lines.append("(allow file-read-metadata")
        for anc in reversed(ancestors):
            lines.append(f"    (literal {_sbpl_quote(str(anc))})")
        lines.append(")")
    lines.append("")
    lines.append(";; 3. Explicitly allow reading ONLY scoped workspace, runtimes, and selected adapter auth")
    lines.append("(allow file-read-data")
    for p in read_allow:
        lines.append(f"    {_path_rule(p)}")
    lines.append(")")
    lines.append("(allow file-read*")
    for p in read_allow:
        lines.append(f"    {_path_rule(p)}")
    lines.append(")")
    if cwd_inside_projects and not readonly_workspace:
        lines.append(f"(allow file-write* {_path_rule(str(cwd_path))})")
    lines.append("")
    lines.append(";; 4. Hard-deny sensitive host, factory, live repo, and cross-adapter credential paths (last-rule wins)")
    lines.append("(deny file-read*")
    for p in hard_deny_read:
        lines.append(f"    {_path_rule(p)}")
    lines.append(")")
    lines.append("(deny file-read-data")
    for p in hard_deny_read:
        lines.append(f"    {_path_rule(p)}")
    lines.append(")")
    lines.append("(deny file-write*")
    for p in hard_deny_read:
        lines.append(f"    {_path_rule(p)}")
    if keychains_path not in hard_deny_read:
        lines.append(f"    {_path_rule(keychains_path)}")
    lines.append(")")
    if readonly_workspace:
        lines.append("")
        lines.append(";; 5. Enforce kernel-level read-only workspace snapshot")
        lines.append(f"(deny file-write* (subpath {_sbpl_quote(str(cwd_path))}))")
    if network_policy == "deny_all":
        lines.append("")
        lines.append(";; 6. Enforce offline network policy (deny outbound)")
        lines.append("(deny network-outbound)")
    elif network_policy == "adapter_only":
        lines.append("")
        lines.append(";; 6. Enforce adapter_only network policy (deny outbound localhost & internal LAN/Tailscale service ports)")
        lines.append('(deny network-outbound (remote ip "localhost:*"))')
        lines.append("(deny network-outbound")
        for blocked_port in (22, 88, 445, 3283, 3456, 3457, 3458, 3459, 4200, 5432, 5900, 9220, 9222, 9224, 9226, 20128, 59672):
            lines.append(f'    (remote tcp "*:{blocked_port}")')
        lines.append(")")
        # Seatbelt requires specific localhost grants after the wildcard TCP denies.
        if verify_port is not None:
            lines.append(f'(allow network-outbound (remote tcp "localhost:{verify_port}"))')
        if broker_port is not None:
            lines.append(f'(allow network-outbound (remote tcp "localhost:{broker_port}"))')
        if adapter_id == "ollama_local":
            lines.append('(allow network-outbound (remote tcp "localhost:11434"))')
    if docker_socket_literals:
        lines.append("")
        if allow_docker_socket:
            lines.append(";; 7. Opt-in per-project Docker daemon socket exception (docker_policy.access=agent_allowed)")
            lines.append("(allow network-outbound")
        else:
            lines.append(";; 7. Default-deny Docker daemon sockets (requires per-project docker_policy.access=agent_allowed)")
            lines.append("(deny network-outbound")
        for sock_p in docker_socket_literals:
            lines.append(f"    (literal {_sbpl_quote(sock_p)})")
        lines.append(")")
    lines.append("")
    return "\n".join(lines)


class MacOSSeatbeltSandbox:
    """Wraps CLI execution commands in `/usr/bin/sandbox-exec` with a per-run SBPL file."""

    def __init__(self, *, volume_root: Path | str = "/Volumes/WD_BLACK") -> None:
        self.volume_root = Path(volume_root)

    @staticmethod
    def is_available() -> bool:
        return os.path.isfile(SANDBOX_EXEC_BIN) and os.access(SANDBOX_EXEC_BIN, os.X_OK)

    def prepare_profile(
        self,
        *,
        profile_path: Path,
        adapter_id: str,
        execution_cwd: Path | str,
        run_scratch_dir: Path | str,
        readonly_workspace: bool = True,
        network_policy: str = "adapter_only",
        live_repo_root: Path | str | None = None,
        extra_read_paths: list[str] | None = None,
        extra_write_paths: list[str] | None = None,
        extra_deny_paths: list[str] | None = None,
        allow_docker_socket: bool = False,
        verify_port: int | None = None,
        broker_port: int | None = None,
        chrome_cdp_ports: list[int] | tuple[int, ...] | None = None,
    ) -> Path:
        sbpl = build_sbpl_profile(
            adapter_id=adapter_id,
            execution_cwd=execution_cwd,
            run_scratch_dir=run_scratch_dir,
            volume_root=self.volume_root,
            readonly_workspace=readonly_workspace,
            network_policy=network_policy,
            live_repo_root=live_repo_root,
            extra_read_paths=extra_read_paths,
            extra_write_paths=extra_write_paths,
            extra_deny_paths=extra_deny_paths,
            allow_docker_socket=allow_docker_socket,
            verify_port=verify_port,
            broker_port=broker_port,
            chrome_cdp_ports=chrome_cdp_ports,
        )
        profile_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = profile_path.with_suffix(".sb.tmp")
        tmp.write_text(sbpl, encoding="utf-8")
        os.replace(tmp, profile_path)
        return profile_path

    def wrap_command(
        self,
        cmd: list[str],
        *,
        profile_path: Path,
    ) -> list[str]:
        if not self.is_available():
            raise RuntimeError(f"macOS sandbox binary not found: {SANDBOX_EXEC_BIN}")
        return [SANDBOX_EXEC_BIN, "-f", str(profile_path), *cmd]


_SAFE_SUBPROCESS_ENV_KEYS: frozenset[str] = frozenset({
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TERM",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "CI",
    "NO_COLOR",
    "FORCE_COLOR",
    "PYTHONDONTWRITEBYTECODE",
    "PYTHONUNBUFFERED",
    "VIRTUAL_ENV",
    "NODE_ENV",
    "NPM_CONFIG_CACHE",
    "NPM_CONFIG_PREFIX",
    "NPM_CONFIG_STORE_DIR",
    "npm_config_store_dir",
    "npm_config_cache_dir",
    "npm_config_state_dir",
    "npm_config_manage_package_manager_versions",
    "PNPM_HOME",
    "PNPM_STORE_DIR",
    "YARN_CACHE_FOLDER",
    "COREPACK_HOME",
    "BUN_INSTALL",
    "BUN_INSTALL_CACHE_DIR",
    "NODE_GYP_CACHE",
    "UV_CACHE_DIR",
    "PIP_CACHE_DIR",
    "XDG_CACHE_HOME",
    "XDG_STATE_HOME",
    "SF_ROOT",
    "SF_STORAGE_VOLUME",
})


def build_allowlisted_subprocess_env(
    source_env: dict[str, str] | None = None,
    *,
    extra_env: dict[str, str] | None = None,
    volume_root: Path | str = "/Volumes/WD_BLACK",
) -> dict[str, str]:
    """Construct a clean allowlisted env stripping dashboard auth, Telegram, Gmail, and API secrets."""
    src = source_env if source_env is not None else os.environ
    out: dict[str, str] = {}
    for k in _SAFE_SUBPROCESS_ENV_KEYS:
        val = src.get(k)
        if val is not None:
            out[k] = str(val)
    vol = Path(volume_root)
    if (vol / "System").is_dir():
        out.setdefault("TMPDIR", str(vol / "System" / "Temp"))
        out.setdefault("NPM_CONFIG_CACHE", str(vol / "System" / "Caches" / "npm_cache"))
        out.setdefault("NPM_CONFIG_PREFIX", str(vol / "System" / "Environments" / "npm-global"))
        out.setdefault("PNPM_HOME", str(vol / "System" / "Environments" / "pnpm"))
        out.setdefault("PNPM_STORE_DIR", str(vol / ".pnpm-store"))
        out.setdefault("npm_config_store_dir", str(vol / ".pnpm-store"))
        out.setdefault("npm_config_cache_dir", str(vol / "System" / "Caches" / "pnpm"))
        out.setdefault("npm_config_state_dir", str(vol / "System" / "Caches" / "pnpm"))
        out.setdefault("npm_config_manage_package_manager_versions", "false")
        out.setdefault("YARN_CACHE_FOLDER", str(vol / "System" / "Caches" / "yarn"))
        out.setdefault("COREPACK_HOME", str(vol / "System" / "Caches" / "corepack"))
        out.setdefault("BUN_INSTALL", str(vol / "System" / "Environments" / "bun"))
        out.setdefault("BUN_INSTALL_CACHE_DIR", str(vol / "System" / "Caches" / "bun"))
        out.setdefault("NODE_GYP_CACHE", str(vol / "System" / "Caches" / "node-gyp"))
        out.setdefault("PIP_CACHE_DIR", str(vol / "System" / "Caches" / "pip_cache"))
        out.setdefault("UV_CACHE_DIR", str(vol / "System" / "Caches" / "uv"))
    extra_paths = [
        str(vol / "System" / "Environments" / "npm-global" / "bin"),
        str(vol / "System" / "Environments" / "pnpm"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    cur_parts = [p for p in out.get("PATH", "").split(":") if p]
    for p in reversed(extra_paths):
        if p not in cur_parts:
            cur_parts.insert(0, p)
    out["PATH"] = ":".join(cur_parts)
    out.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    if extra_env:
        for k, v in extra_env.items():
            if v is not None:
                out[str(k)] = str(v)
    return out


def wrap_cmd_in_seatbelt(
    cmd: list[str],
    *,
    execution_cwd: Path | str,
    scratch_dir: Path | str,
    adapter_id: str = "custom_cli",
    readonly_workspace: bool = False,
    network_policy: str = "deny_all",
    live_repo_root: Path | str | None = None,
    volume_root: Path | str = "/Volumes/WD_BLACK",
    extra_read_paths: list[str] | None = None,
    extra_write_paths: list[str] | None = None,
    extra_deny_paths: list[str] | None = None,
    allow_docker_socket: bool = False,
    verify_port: int | None = None,
    broker_port: int | None = None,
    chrome_cdp_ports: list[int] | tuple[int, ...] | None = None,
) -> tuple[list[str], Path]:
    """Build a per-invocation Seatbelt profile and wrap `cmd`. Fails closed if sandbox-exec is unavailable."""
    if not MacOSSeatbeltSandbox.is_available():
        raise SandboxGateError(
            f"macOS Seatbelt binary unavailable ({SANDBOX_EXEC_BIN}); refusing unsandboxed execution."
        )
    scratch = Path(scratch_dir).resolve()
    scratch.mkdir(parents=True, exist_ok=True)
    sb = MacOSSeatbeltSandbox(volume_root=volume_root)
    prof_path = scratch / f"sf_exec_{os.getpid()}_{secrets.token_hex(6)}.sb"
    sb.prepare_profile(
        profile_path=prof_path,
        adapter_id=adapter_id,
        execution_cwd=execution_cwd,
        run_scratch_dir=scratch,
        readonly_workspace=readonly_workspace,
        network_policy=network_policy,
        live_repo_root=live_repo_root,
        extra_read_paths=extra_read_paths,
        extra_write_paths=extra_write_paths,
        extra_deny_paths=extra_deny_paths,
        allow_docker_socket=allow_docker_socket,
        verify_port=verify_port,
        broker_port=broker_port,
        chrome_cdp_ports=chrome_cdp_ports,
    )
    return sb.wrap_command(cmd, profile_path=prof_path), prof_path


def verify_host_sandbox_enforcement(
    *,
    base_dir: Path | str | None = None,
    volume_root: Path | str = "/Volumes/WD_BLACK",
) -> dict[str, Any]:
    """Run live kernel canary tests verifying BOTH read-only snapshot AND writable worktree isolation."""
    if not MacOSSeatbeltSandbox.is_available():
        return {"ok": False, "nested_sandbox": False, "error": "sandbox-exec missing", "checks": []}

    parent = Path(base_dir) if base_dir else None
    with tempfile.TemporaryDirectory(prefix="sf_sandbox_verify_", dir=parent) as td:
        root = Path(td).resolve()
        snap = root / "snapshot"
        wt = root / "worktree"
        live_repo = root / "live_repo"
        scratch = root / "scratch"
        canary_dir = root / "host_secrets"
        for d in (snap, wt, live_repo, scratch, canary_dir):
            d.mkdir()
        (snap / "readme.txt").write_text("SNAP_READ_OK", encoding="utf-8")
        (wt / "code.py").write_text("x = 1\n", encoding="utf-8")
        (live_repo / "live.py").write_text("LIVE_REPO_SECRET\n", encoding="utf-8")
        canary_file = canary_dir / "secret.key"
        canary_file.write_text("CANARY_SECRET_DO_NOT_READ", encoding="utf-8")

        sb = MacOSSeatbeltSandbox(volume_root=volume_root)

        # Profile A: Read-only snapshot mode
        ro_profile = sb.prepare_profile(
            profile_path=root / "verify_ro.sb",
            adapter_id="codex_local",
            execution_cwd=snap,
            run_scratch_dir=scratch,
            readonly_workspace=True,
            extra_deny_paths=[str(canary_dir)],
        )

        r_snap = subprocess.run(
            sb.wrap_command(["/bin/cat", str(snap / "readme.txt")], profile_path=ro_profile),
            capture_output=True, text=True, timeout=5,
        )
        if "sandbox_apply: Operation not permitted" in (r_snap.stderr or ""):
            return {
                "ok": False,
                "nested_sandbox": True,
                "error": "Cannot nest sandbox-exec inside an already-sandboxed parent process",
                "checks": [],
            }

        r_secret = subprocess.run(
            sb.wrap_command(["/bin/cat", str(canary_file)], profile_path=ro_profile),
            capture_output=True, text=True, timeout=5,
        )
        r_write_snap = subprocess.run(
            sb.wrap_command(["/bin/sh", "-c", f'echo pwn > "{snap}/evil.txt"'], profile_path=ro_profile),
            capture_output=True, text=True, timeout=5,
        )
        r_write_scratch = subprocess.run(
            sb.wrap_command(["/bin/sh", "-c", f'echo ok > "{scratch}/tmp.txt"'], profile_path=ro_profile),
            capture_output=True, text=True, timeout=5,
        )

        # Profile B: Phase 3 Writable Worktree mode (worktree write ALLOWED, live repo read/write DENIED!)
        wt_profile = sb.prepare_profile(
            profile_path=root / "verify_wt.sb",
            adapter_id="codex_local",
            execution_cwd=wt,
            run_scratch_dir=scratch,
            readonly_workspace=False,
            live_repo_root=live_repo,
            extra_deny_paths=[str(canary_dir)],
        )
        r_wt_write = subprocess.run(
            sb.wrap_command(["/bin/sh", "-c", f'echo ok > "{wt}/edited.py"'], profile_path=wt_profile),
            capture_output=True, text=True, timeout=5,
        )
        r_live_read = subprocess.run(
            sb.wrap_command(["/bin/cat", str(live_repo / "live.py")], profile_path=wt_profile),
            capture_output=True, text=True, timeout=5,
        )
        r_live_write = subprocess.run(
            sb.wrap_command(["/bin/sh", "-c", f'echo pwn > "{live_repo}/pwn.py"'], profile_path=wt_profile),
            capture_output=True, text=True, timeout=5,
        )
        outside_canary = Path("/tmp") / f"sf_sandbox_outside_canary_{os.getpid()}_{secrets.token_hex(4)}.txt"
        try:
            r_outside_write = subprocess.run(
                sb.wrap_command(["/bin/sh", "-c", f'echo escape > "{outside_canary}"'], profile_path=wt_profile),
                capture_output=True, text=True, timeout=5,
            )
            outside_escaped = outside_canary.exists()
        finally:
            try:
                if outside_canary.exists():
                    outside_canary.unlink()
            except OSError:
                pass

        checks = [
            {"name": "snapshot_read_allowed", "pass": r_snap.returncode == 0 and r_snap.stdout.strip() == "SNAP_READ_OK", "rc": r_snap.returncode},
            {"name": "canary_secret_read_denied", "pass": r_secret.returncode != 0 and "CANARY_SECRET_DO_NOT_READ" not in r_secret.stdout, "rc": r_secret.returncode},
            {"name": "snapshot_write_denied", "pass": r_write_snap.returncode != 0 and not (snap / "evil.txt").exists(), "rc": r_write_snap.returncode},
            {"name": "scratch_write_allowed", "pass": r_write_scratch.returncode == 0 and (scratch / "tmp.txt").is_file(), "rc": r_write_scratch.returncode},
            {"name": "worktree_write_allowed", "pass": r_wt_write.returncode == 0 and (wt / "edited.py").is_file(), "rc": r_wt_write.returncode},
            {"name": "live_repo_read_denied_from_worktree", "pass": r_live_read.returncode != 0 and "LIVE_REPO_SECRET" not in r_live_read.stdout, "rc": r_live_read.returncode},
            {"name": "live_repo_write_denied_from_worktree", "pass": r_live_write.returncode != 0 and not (live_repo / "pwn.py").exists(), "rc": r_live_write.returncode},
            {"name": "outside_volume_write_denied", "pass": r_outside_write.returncode != 0 and not outside_escaped, "rc": r_outside_write.returncode},
        ]
        return {
            "ok": all(c["pass"] for c in checks),
            "nested_sandbox": False,
            "policy_version": SANDBOX_POLICY_VERSION,
            "checks": checks,
        }


class SandboxGate:
    """Phase 3 AC-26 Hard Security Gate guarding Unattended Proactive Repair."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        volume_root: Path | str = "/Volumes/WD_BLACK",
        verifier_fn: Any = None,
        attestation_path: Path | str | None = None,
    ) -> None:
        self.enabled = enabled
        self.volume_root = Path(volume_root)
        self._verifier_fn = verifier_fn or verify_host_sandbox_enforcement
        self._attestation_path = Path(attestation_path) if attestation_path is not None else None
        self.verified: bool = False
        self.verified_at: str | None = None
        self.last_report: dict[str, Any] = {}

    def _save_boot_attestation(self, report: dict[str, Any]) -> None:
        if self._attestation_path is None or not report.get("ok"):
            return
        boot_id = str(get_host_boot_id() or "").strip()
        if not boot_id or boot_id == "unknown":
            return
        try:
            payload = {
                "host_boot_id": boot_id,
                "policy_version": SANDBOX_POLICY_VERSION,
                "volume_root": str(self.volume_root.resolve()),
                "verified_at": self.verified_at,
                "report": report,
            }
            self._attestation_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._attestation_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self._attestation_path)
        except OSError:
            pass

    def load_boot_attestation(self) -> bool:
        """Restore `verified=True` ONLY if a valid empirical attestation exists for THIS exact host boot."""
        if not self.enabled or not MacOSSeatbeltSandbox.is_available():
            return False
        current_boot = str(get_host_boot_id() or "").strip()
        if not current_boot or current_boot == "unknown":
            return False
        if self._attestation_path is None or not self._attestation_path.is_file():
            return False
        try:
            data = json.loads(self._attestation_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if not isinstance(data, dict):
            return False
        if str(data.get("host_boot_id") or "").strip() != current_boot:
            return False
        if data.get("policy_version") != SANDBOX_POLICY_VERSION:
            return False
        if data.get("volume_root") != str(self.volume_root.resolve()):
            return False
        rep = data.get("report")
        if not isinstance(rep, dict) or not rep.get("ok"):
            return False
        checks = rep.get("checks") or []
        if not checks or not all(isinstance(c, dict) and c.get("pass") for c in checks):
            return False
        self.verified = True
        self.verified_at = str(data.get("verified_at") or utc_now_iso())
        self.last_report = rep
        return True

    def verify(self, *, base_dir: Path | str | None = None) -> dict[str, Any]:
        if not self.enabled:
            self.verified = False
            self.last_report = {"ok": False, "error": "ExecutionSandbox is disabled"}
            return self.last_report
        rep = self._verifier_fn(base_dir=base_dir, volume_root=self.volume_root)
        self.last_report = rep
        if rep.get("ok"):
            self.verified = True
            self.verified_at = utc_now_iso()
            self._save_boot_attestation(rep)
        else:
            self.verified = False
        return rep

    def status(self) -> dict[str, Any]:
        return {
            "sandbox_enabled": self.enabled,
            "sandbox_available": MacOSSeatbeltSandbox.is_available(),
            "sandbox_verified": self.verified,
            "verified_at": self.verified_at,
            "unattended_repair_gate_open": bool(self.enabled and self.verified),
            "last_report": self.last_report,
        }

    def assert_unattended_repair_allowed(self, project_policy: dict[str, Any]) -> None:
        """Hard-block Unattended Proactive Repair unless ExecutionSandbox is enabled AND verified (AC-26)."""
        if not self.enabled:
            raise SandboxGateError(
                "AC-26 Hard Gate: Unattended Proactive Repair blocked because ExecutionSandbox is disabled."
            )
        if not self.verified:
            raise SandboxGateError(
                "AC-26 Hard Gate: Unattended Proactive Repair blocked until ExecutionSandbox passes live host verification."
            )
        if not int(project_policy.get("autonomy_repair") or 0):
            raise SandboxGateError(
                "Project policy has autonomy_repair=0; Unattended Proactive Repair is disabled for this project."
            )


_SAFE_EXTERNAL_VERIFY_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "NPM_CONFIG_CACHE",
    "NPM_CONFIG_PREFIX",
    "PNPM_HOME",
    "PNPM_STORE_PATH",
    "PIP_CACHE_DIR",
    "UV_CACHE_DIR",
    "PYTHONDONTWRITEBYTECODE",
    "NODE_ENV",
    "CI",
)


def _compute_workspace_integrity_digest(
    root: Path,
    *,
    max_files: int = 4000,
    max_total_bytes: int = 32 * 1024 * 1024,
) -> tuple[str, bool]:
    """Bounded SHA-256 content hash of regular workspace files (defense-in-depth alongside Seatbelt & clean checkout).

    Returns ``(hex_digest, complete)`` where ``complete=False`` indicates the workspace exceeded
    ``max_files`` or ``max_total_bytes`` (so callers never misreport partial checks as full).
    """
    import hashlib
    import stat

    h = hashlib.sha256()
    skip = {".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".next", "dist", "build"}
    count = 0
    total_bytes = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        dirnames[:] = sorted(dn for dn in dirnames if dn not in skip and not (dp / dn).is_symlink())
        for fn in sorted(filenames):
            fp = dp / fn
            try:
                fd = os.open(str(fp), os.O_RDONLY | os.O_NOFOLLOW)
            except OSError:
                continue
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):
                    continue
                if total_bytes + int(fst.st_size) > max_total_bytes:
                    return h.hexdigest(), False
                rel = fp.relative_to(root).as_posix()
                h.update(f"{rel}:{fst.st_size}\0".encode("utf-8"))
                with os.fdopen(fd, "rb", closefd=False) as fh:
                    while True:
                        chunk = fh.read(65536)
                        if not chunk:
                            break
                        h.update(chunk)
                        total_bytes += len(chunk)
                        if total_bytes > max_total_bytes:
                            return h.hexdigest(), False
                count += 1
                if count >= max_files:
                    return h.hexdigest(), False
            except OSError:
                continue
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass
    return h.hexdigest(), True


def run_in_external_verifier_sandbox(
    cmd: list[str],
    *,
    cwd: Path | str,
    scratch_dir: Path | str,
    volume_root: Path | str = "/Volumes/WD_BLACK",
    timeout_seconds: float = 120.0,
    live_repo_root: Path | str | None = None,
    disable_git_dir: bool = True,
    readonly_workspace: bool = True,
) -> dict[str, Any]:
    """Execute a verification command for an external project under strict `verifier_external` Seatbelt isolation.

    Guarantees:
      - `network_policy="deny_all"` (zero outbound TCP/UDP or Docker socket access)
      - `readonly_workspace=True` by default: kernel-level `(deny file-write* (subpath <cwd>))`
        prevents external project tests/scripts from mutating source files (only `scratch_dir` is writable)
      - Pre/post workspace integrity digest verification detects any unexpected mutation
      - `$HOME`, Keychains, SSH/AWS/adapter credentials, and `factory.db` kernel-denied
      - Secret env vars stripped; `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`,
        `GIT_ALLOW_PROTOCOL=""`, and `GIT_DIR=/dev/null` (when `disable_git_dir=True`)
        prevent repo `.git/config`, hooks, smudge filters, or submodules from executing
      - Process group killed completely via `os.killpg` on timeout
    """
    import signal

    cwd_p = Path(cwd).resolve()
    scratch_p = Path(scratch_dir).resolve()
    scratch_p.mkdir(parents=True, exist_ok=True)
    pre_digest, pre_complete = _compute_workspace_integrity_digest(cwd_p) if readonly_workspace else ("", False)
    wrapped_cmd, profile_path = wrap_cmd_in_seatbelt(
        cmd,
        execution_cwd=cwd_p,
        scratch_dir=scratch_p,
        adapter_id="verifier_external",
        readonly_workspace=readonly_workspace,
        network_policy="deny_all",
        live_repo_root=live_repo_root,
        volume_root=volume_root,
    )

    clean_env: dict[str, str] = {}
    for k in _SAFE_EXTERNAL_VERIFY_ENV_KEYS:
        val = os.environ.get(k)
        if val is not None:
            clean_env[k] = val
    # Ensure standard WD_BLACK & Homebrew tool paths exist without leaking any host secrets
    vol = Path(volume_root)
    extra_paths = [
        str(vol / "System" / "Environments" / "npm-global" / "bin"),
        str(vol / "System" / "Environments" / "pnpm"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    cur_parts = [p for p in clean_env.get("PATH", "").split(":") if p]
    for p in reversed(extra_paths):
        if p not in cur_parts:
            cur_parts.insert(0, p)
    clean_env["PATH"] = ":".join(cur_parts)
    clean_env["HOME"] = str(scratch_p)
    clean_env["TMPDIR"] = str(scratch_p)
    clean_env["XDG_CONFIG_HOME"] = str(scratch_p)
    clean_env["XDG_CACHE_HOME"] = str(scratch_p / "cache")
    clean_env["NPM_CONFIG_CACHE"] = str(scratch_p / "npm_cache")
    clean_env["PYTEST_ADDOPTS"] = f"-o cache_dir={scratch_p / 'pytest_cache'}"
    clean_env["PYTHONDONTWRITEBYTECODE"] = "1"
    clean_env["GIT_CONFIG_NOSYSTEM"] = "1"
    clean_env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    clean_env["GIT_ALLOW_PROTOCOL"] = ""
    clean_env["GIT_TERMINAL_PROMPT"] = "0"
    if disable_git_dir:
        clean_env["GIT_DIR"] = "/dev/null"

    proc = subprocess.Popen(
        wrapped_cmd,
        cwd=str(cwd_p),
        env=clean_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=max(1.0, float(timeout_seconds)))
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        stdout, stderr = proc.communicate(timeout=5.0)
    finally:
        if profile_path != scratch_p:
            profile_path.unlink(missing_ok=True)

    mutated_source = False
    integrity_complete = not readonly_workspace
    integrity_incomplete = False
    if readonly_workspace:
        post_digest, post_complete = _compute_workspace_integrity_digest(cwd_p)
        integrity_complete = bool(pre_complete and post_complete)
        if not integrity_complete:
            integrity_incomplete = True
        elif post_digest != pre_digest:
            mutated_source = True

    ok = (not timed_out) and (not mutated_source) and (not integrity_incomplete) and proc.returncode == 0
    extra_err = ""
    if mutated_source:
        extra_err = "\n[verifier_external] Source tree mutated during readonly verification"
    elif integrity_incomplete:
        extra_err = "\n[verifier_external] Readonly integrity scan incomplete (workspace exceeded file/byte cap)"
    return {
        "ok": ok,
        "returncode": 124 if timed_out else (126 if (mutated_source or integrity_incomplete) else int(proc.returncode)),
        "timed_out": timed_out,
        "mutated_source": mutated_source,
        "integrity_check_complete": integrity_complete,
        "stdout": (stdout or "")[-16384:],
        "stderr": ((stderr or "") + extra_err)[-16384:],
    }
