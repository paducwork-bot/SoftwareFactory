# SoftwareFactory Black-Box Chrome Web QA Bridge (`shared/libs/web-qa`)

> **Canonical Project:** [`projects/automation/blackbox-login`](../../projects/automation/blackbox-login) (`blackbox_login` package, pure Python 3.11+ stdlib).

This directory provides a **zero-duplication `sys.modules` compatibility alias bridge** so existing SoftwareFactory consumers (`sf webqa` via `scripts/web_qa_flow.py`, Long-Horizon Mission Control via `dashboard/control_plane/mission_blackbox_auth.py`, `scripts/test_web_qa_flow.py`, `scripts/test_mission_control.py`, and `scripts/safe-reload-dashboard.sh`) continue importing `web_qa` with identical module objects and `mock.patch` semantics.

## Resolution & Bootstrap Contract

`web_qa/_bridge.py` resolves `blackbox_login` in strict fail-closed order:
1. Local checkout `<SF_ROOT>/projects/automation/blackbox-login/src` (single source of truth in the SoftwareFactory workspace; fails closed if a stale `blackbox_login` or `blackbox_login.*` submodule was preloaded from another path).
2. Installed `blackbox_login` package in the active Python environment (e.g., on a fresh clone of SoftwareFactory after `pip install -e <path-to-blackbox-login>`).
3. Actionable `ModuleNotFoundError` if neither is available (`mission_blackbox_auth.inspect_blackbox_login_readiness()` reports `installed: False, source: "missing", error_kind: "missing_package"`).

## Quick Programmatic Usage

```python
import sys
sys.path.insert(0, "/Volumes/WD_BLACK/Documents/SoftwareFactory/projects/automation/blackbox-login/src")

from blackbox_login import BlackBoxWebQAFlow, FlowConfig

flow = BlackBoxWebQAFlow(
    FlowConfig(
        target_url="https://trade.mexxai.com/",
        mode="ensure_auth",
        keep_open=True,
    )
)
report = flow.execute()
print(report["verdict"], report["artifacts"]["report_md"])
```

See [projects/automation/blackbox-login/README.md](../../projects/automation/blackbox-login/README.md) and [standards/blackbox-web-qa-flow.md](../../../standards/blackbox-web-qa-flow.md) for full CLI and operational documentation.
