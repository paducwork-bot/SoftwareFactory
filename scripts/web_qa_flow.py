#!/usr/bin/env python3
"""
SoftwareFactory Black-Box Chrome Web QA Flow CLI (`sf webqa`)
=============================================================
Thin compatibility wrapper delegating to the standalone `blackbox_login` project
(`projects/automation/blackbox-login`). Preserves module-level `SF_ROOT` (including
runtime `mock.patch.object(web_qa_flow, "SF_ROOT", ...)` in existing tests) and
all `sf webqa` CLI flags and exit codes.
"""

from __future__ import annotations

import sys
from pathlib import Path

SF_ROOT = Path(__file__).resolve().parent.parent

for _p in (
    str(SF_ROOT / "projects" / "automation" / "blackbox-login" / "src"),
    str(SF_ROOT / "shared" / "libs" / "web-qa"),
    str(SF_ROOT / "scripts"),
):
    if Path(_p).is_dir() and _p not in sys.path:
        sys.path.insert(0, _p)

from blackbox_login.cli import (  # noqa: E402
    _parse_viewport,
    _print_human_summary,
    build_parser as _build_blackbox_parser,
    main as _blackbox_main,
)


def build_parser():
    return _build_blackbox_parser(prog="web_qa_flow.py")


def main(argv: list[str] | None = None) -> int:
    return _blackbox_main(argv, default_sf_root=SF_ROOT, prog="web_qa_flow.py")


if __name__ == "__main__":
    raise SystemExit(main())
