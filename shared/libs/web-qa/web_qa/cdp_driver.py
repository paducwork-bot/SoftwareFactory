"""Compatibility alias for `blackbox_login.cdp_driver` (canonical project: projects/automation/blackbox-login)."""

from __future__ import annotations

import sys

from ._bridge import alias_submodule

sys.modules[__name__] = alias_submodule('cdp_driver')
