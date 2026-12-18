"""Mission contracts for Kaizen's offline verifier. The full suites also require HTTP and Seatbelt."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_mission_backend as backend_tests
import test_mission_flows as flow_tests
from control_plane.storage_guard import wd_temp_root


class OfflineSuite(unittest.TestSuite):
    def run(self, result, debug=False):
        with patch.object(backend_tests.backend, "TEMP", wd_temp_root()):
            return super().run(result, debug)


def load_tests(loader, standard_tests, pattern):
    cases = (
        (backend_tests.TestBackend, (
            "small_disabled_or_static_no_io", "invalid_config_and_budgets", "unsafe_metadata_and_injection",
            "target_origin_and_changed_license_rejected", "cancellation_and_network_failure",
        )),
        (flow_tests.TestFlows, (
            "backend_priority_pivot_and_bounded_attempts", "generic_response_shapes_are_private_bounded_and_enforced",
            "startup_requires_matching_origin_and_independent_interaction", "signals_and_privacy",
            "no_github_setting", "only_transient_discovery_is_retryable", "references_cannot_be_executed",
            "workspace_chat_needs_browser_and_provider_history", "deferred_access_waits_only_after_actionable_work",
        )),
    )
    return OfflineSuite(cls("test_" + name) for cls, names in cases for name in names)
