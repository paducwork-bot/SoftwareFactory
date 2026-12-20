"""Backward-compatibility alias package for `blackbox_login` (`projects/automation/blackbox-login`).

Preserves `web_qa` as a real package while aliasing every submodule (`web_qa.cdp_driver`,
`web_qa.totp`, `web_qa.account_vault`, ...) directly to `blackbox_login.<submod>` in `sys.modules`
so module identity and `mock.patch` targets remain 100% identical.
"""

from __future__ import annotations

from ._bridge import CANONICAL_SUBMODULES, alias_submodule, ensure_canonical_package

_CANONICAL_PKG, _BLACKBOX_SOURCE = ensure_canonical_package()

for _submod in CANONICAL_SUBMODULES:
    alias_submodule(_submod)

__version__ = getattr(_CANONICAL_PKG, "__version__", "0.1.0")
__all__ = list(getattr(_CANONICAL_PKG, "__all__", []))

for _sym in __all__:
    globals()[_sym] = getattr(_CANONICAL_PKG, _sym)
