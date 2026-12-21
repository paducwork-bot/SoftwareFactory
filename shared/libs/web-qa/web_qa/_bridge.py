"""Backward-compatibility `sys.modules` alias bridge to canonical `blackbox_login`.

Resolution precedence (fail-closed against mixed-version preloads):
  1. Local SoftwareFactory project checkout `<SF_ROOT>/projects/automation/blackbox-login/src`
  2. Installed `blackbox_login` package in the active Python environment
  3. Actionable `ModuleNotFoundError` if neither exists
"""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path
from types import ModuleType

CANONICAL_SUBMODULES: tuple[str, ...] = (
    "runtime",
    "chrome_backend",
    "account_vault",
    "dom_inspector",
    "cdp_driver",
    "totp",
    "mail_verifier",
    "google_oauth",
    "microsoft_auth",
    "onboarding_handler",
    "reporting",
    "blackbox_engine",
    "cli",
)


def resolve_local_project_src() -> Path | None:
    """Return `<SF_ROOT>/projects/automation/blackbox-login/src` if present on disk."""
    candidates: list[Path] = []
    env_sf = os.environ.get("SF_ROOT", "").strip()
    if env_sf:
        candidates.append(Path(env_sf).expanduser().resolve())
    # shared/libs/web-qa/web_qa/_bridge.py -> parents[4] is SoftwareFactory root
    candidates.append(Path(__file__).resolve().parents[4])

    for root in candidates:
        src = (root / "projects" / "automation" / "blackbox-login" / "src").resolve()
        if (src / "blackbox_login" / "__init__.py").is_file():
            return src
    return None


def _module_is_inside(mod: ModuleType, expected_src: Path) -> bool:
    mod_file = getattr(mod, "__file__", None)
    if not mod_file:
        return False
    try:
        Path(mod_file).resolve().relative_to(expected_src.resolve())
        return True
    except ValueError:
        return False


def _assert_no_mixed_preload(local_src: Path | None) -> None:
    """Fail closed if top-level `blackbox_login` OR any `blackbox_login.*` submodule was preloaded outside `local_src`."""
    if local_src is None:
        return
    for mod_name, mod in list(sys.modules.items()):
        if mod_name == "blackbox_login" or mod_name.startswith("blackbox_login."):
            if mod is None or not _module_is_inside(mod, local_src):
                raise RuntimeError(
                    f"Mixed-version blackbox_login preload detected for '{mod_name}': "
                    f"loaded from {getattr(mod, '__file__', '<unknown>')}, "
                    f"expected canonical local checkout under {local_src}. "
                    "Remove stale installed copies or ensure local checkout is on sys.path before importing."
                )


def ensure_canonical_package() -> tuple[ModuleType, str]:
    """Load canonical `blackbox_login` with strict local-first precedence and mixed-version guard."""
    local_src = resolve_local_project_src()
    _assert_no_mixed_preload(local_src)
    loaded = sys.modules.get("blackbox_login")

    if loaded is not None:
        return loaded, ("local_project" if local_src is not None else "installed_package")

    if local_src is not None:
        src_str = str(local_src)
        if src_str in sys.path:
            sys.path.remove(src_str)
        sys.path.insert(0, src_str)

    try:
        pkg = importlib.import_module("blackbox_login")
    except ModuleNotFoundError as exc:
        if exc.name == "blackbox_login":
            raise ModuleNotFoundError(
                "Canonical package 'blackbox_login' is not available. "
                "Clone/restore 'projects/automation/blackbox-login' inside SoftwareFactory or install it "
                "via `pip install -e <path-to-blackbox-login>` (see shared/libs/web-qa/README.md)."
            ) from exc
        raise

    _assert_no_mixed_preload(local_src)
    return pkg, ("local_project" if local_src is not None else "installed_package")


def alias_submodule(submod_name: str) -> ModuleType:
    """Import `blackbox_login.<submod_name>` and bind `web_qa.<submod_name>` to the exact same module object."""
    ensure_canonical_package()
    local_src = resolve_local_project_src()
    _assert_no_mixed_preload(local_src)
    target = importlib.import_module(f"blackbox_login.{submod_name}")
    if local_src is not None and not _module_is_inside(target, local_src):
        raise RuntimeError(
            f"Shadowed submodule import detected for 'blackbox_login.{submod_name}': "
            f"loaded from {getattr(target, '__file__', '<unknown>')}, expected under {local_src}."
        )
    sys.modules[f"web_qa.{submod_name}"] = target
    parent = sys.modules.get("web_qa")
    if parent is not None:
        setattr(parent, submod_name, target)
    return target
