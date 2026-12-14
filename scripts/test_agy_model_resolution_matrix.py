#!/usr/bin/env python3
"""Independent immutable regression matrix for `agy_local` model resolution,
one-shot vs persistent CLI argv generation, metadata fallback, and persistent
session pool key reuse/isolation.

Design guarantees:
- All expected outputs are hardcoded literal constants (never derived by calling
  the production resolver).
- All worker and CLI process execution is mocked in-memory (no live models, no
  subprocess spawning, no DB/config/run-log writes, no live `_AGY_POOL` mutation).
"""

from __future__ import annotations

import collections
import copy
import io
import json
import queue
import sys
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
if str(SF_ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "dashboard"))

import cli_adapters  # noqa: E402
import tool_connectors  # noqa: E402


# ── Hardcoded Independent Expectation Matrices ──────────────────────────────

EXTRA_ARGS_PARSE_MATRIX: tuple[tuple[str, list[str], list[str], str], ...] = (
    ("empty_args", [], [], ""),
    ("unrelated_flags_only", ["--verbose", "--foo=bar"], ["--verbose", "--foo=bar"], ""),
    ("space_separated_custom_model", ["--model", "custom/team-model:v1"], [], "custom/team-model:v1"),
    ("equals_custom_model", ["--model=custom/team-model:v2"], [], "custom/team-model:v2"),
    ("whitespace_padded_space_model", ["--model", "  gemini-4-neon-high  "], [], "gemini-4-neon-high"),
    ("whitespace_padded_equals_model", ["--model=  custom.org/model_1  "], [], "custom.org/model_1"),
    ("placeholder_lower_space", ["--model", "(default)", "--verbose"], ["--verbose"], ""),
    ("placeholder_upper_space", ["--model", "(DEFAULT)", "--verbose"], ["--verbose"], ""),
    ("placeholder_mixed_equals", ["--model=(DeFaUlT)", "--verbose"], ["--verbose"], ""),
    ("placeholder_padded_equals", ["--model=  (default)  "], [], ""),
    ("empty_value_space", ["--model", "", "--keep"], ["--keep"], ""),
    ("whitespace_value_space", ["--model", "   ", "--keep"], ["--keep"], ""),
    ("empty_value_equals", ["--model=", "--keep"], ["--keep"], ""),
    ("whitespace_value_equals", ["--model=   ", "--keep"], ["--keep"], ""),
    ("trailing_dangling_flag", ["--verbose", "--model"], ["--verbose"], ""),
    ("missing_value_before_long_flag", ["--model", "--output-format", "json"], ["--output-format", "json"], ""),
    ("missing_value_before_short_dash_token", ["--model", "-x", "--verbose"], ["-x", "--verbose"], ""),
    ("equals_dash_prefixed_model_preserved_for_validation", ["--model=-x", "--verbose"], ["--verbose"], "-x"),
    ("equals_double_dash_prefixed_model", ["--model=--bad", "--verbose"], ["--verbose"], "--bad"),
    ("missing_value_before_end_of_options", ["--model", "--", "--model", "after-dd"], ["--", "--model", "after-dd"], ""),
    ("repeated_flags_last_valid_wins", ["--model", "first-m", "--model=second-m"], [], "second-m"),
    ("repeated_flags_trailing_placeholder_keeps_prior", ["--model", "first-m", "--model", "(DEFAULT)"], [], "first-m"),
    ("repeated_flags_trailing_empty_keeps_prior", ["--model=first-m", "--model="], [], "first-m"),
    ("repeated_flags_trailing_dangling_keeps_prior", ["--model", "first-m", "--model", "--flag"], ["--flag"], "first-m"),
    (
        "repeated_flags_equals_dash_overrides_prior",
        ["--model", "first-m", "--model=-x"],
        [],
        "-x",
    ),
    (
        "repeated_flags_space_dash_does_not_clobber_prior",
        ["--model", "first-m", "--model", "-x"],
        ["-x"],
        "first-m",
    ),
    (
        "tokens_after_double_dash_preserved_verbatim_no_pre_model",
        ["--verbose", "--", "--model", "literal-after", "--model=also-literal", "(default)"],
        ["--verbose", "--", "--model", "literal-after", "--model=also-literal", "(default)"],
        "",
    ),
    (
        "pre_double_dash_model_stripped_post_preserved",
        ["--model", "before-dd", "--keep", "--", "--model", "after-dd", "--model=-x"],
        ["--keep", "--", "--model", "after-dd", "--model=-x"],
        "before-dd",
    ),
)


PRECEDENCE_MATRIX: tuple[tuple[str, str | None, dict[str, Any] | None, str | None, str, list[str]], ...] = (
    (
        "all_four_levels_request_wins",
        "req/custom:1",
        {"extra_args": "--model extra/m --verbose", "default_model": "cfg/m"},
        "spec/m",
        "req/custom:1",
        ["--verbose"],
    ),
    (
        "request_empty_falls_back_to_extra_args",
        "",
        {"extra_args": "--model=extra/custom:2 --keep", "default_model": "cfg/m"},
        "spec/m",
        "extra/custom:2",
        ["--keep"],
    ),
    (
        "request_placeholder_mixed_case_falls_back_to_extra_args",
        "  (DeFaUlT)  ",
        {"extra_args": "--model extra/m --model custom/final:3", "default_model": "cfg/m"},
        "spec/m",
        "custom/final:3",
        [],
    ),
    (
        "request_and_extra_placeholders_fall_back_to_adapter_default",
        "(default)",
        {"extra_args": "--model (DEFAULT) --model= --flag", "default_model": "cfg/team-model"},
        "spec/m",
        "cfg/team-model",
        ["--flag"],
    ),
    (
        "space_dash_in_extra_args_falls_back_to_adapter_default_and_preserves_flag",
        "",
        {"extra_args": "--model -x --keep", "default_model": "cfg/safe-model"},
        "spec/m",
        "cfg/safe-model",
        ["-x", "--keep"],
    ),
    (
        "equals_dash_in_extra_args_wins_over_adapter_default_for_downstream_rejection",
        "",
        {"extra_args": "--model=-x --keep", "default_model": "cfg/safe-model"},
        "spec/m",
        "-x",
        ["--keep"],
    ),
    (
        "valid_request_overrides_equals_dash_in_extra_args",
        "req/valid-model",
        {"extra_args": "--model=-x --keep", "default_model": "cfg/safe-model"},
        "spec/m",
        "req/valid-model",
        ["--keep"],
    ),
    (
        "dash_request_preserved_for_downstream_rejection",
        "-bad-request",
        {"extra_args": "--model extra/m", "default_model": "cfg/m"},
        "spec/m",
        "-bad-request",
        [],
    ),
    (
        "top_three_placeholders_fall_back_to_spec_default",
        "(DEFAULT)",
        {"extra_args": "--model (default)", "default_model": "  (Default)  "},
        "spec/default-model",
        "spec/default-model",
        [],
    ),
    (
        "all_levels_empty_or_placeholder_yields_empty",
        "(default)",
        {"extra_args": "--model (DEFAULT) -- --model after-dd", "default_model": "   "},
        "(DeFaUlT)",
        "",
        ["--", "--model", "after-dd"],
    ),
    (
        "none_adapter_cfg_uses_spec_default",
        None,
        None,
        "spec/only-model",
        "spec/only-model",
        [],
    ),
    (
        "post_double_dash_model_ignored_falls_back_to_adapter_default",
        "",
        {"extra_args": "--foo -- --model not-a-flag", "default_model": "cfg/real-model"},
        "spec/m",
        "cfg/real-model",
        ["--foo", "--", "--model", "not-a-flag"],
    ),
)


# ── Pure In-Memory Mocks (Zero Subprocesses / Zero Live Pool / Zero Disk) ───


class _FakeStdin:
    def __init__(self, on_write: Any) -> None:
        self._on_write = on_write
        self.closed = False
        self.frames: list[str] = []

    def write(self, data: str) -> int:
        self.frames.append(data)
        self._on_write(data)
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class _FakeWarmProc:
    def __init__(self, pid: int, on_write: Any) -> None:
        self.pid = pid
        self.stdin = _FakeStdin(on_write)
        self.stdout = object()
        self._returncode: int | None = None

    def poll(self) -> int | None:
        return self._returncode

    def terminate(self) -> None:
        self._returncode = 0


class _FakeWarmAgyWorker:
    """In-memory replacement for `cli_adapters._WarmAgyWorker`."""

    def __init__(
        self,
        key: tuple[str, str, str, str],
        cmd: list[str],
        cwd: str,
        env: dict[str, str],
        *,
        worker_id: int,
        init_model: str | None = None,
        session_id_out: str = "warm-sess-1",
    ) -> None:
        self.worker_id = worker_id
        self.key = key
        self.cmd = list(cmd)
        self.cwd = cwd
        self.env = dict(env)
        self.lock = threading.Lock()
        self._stderr_lock = threading.Lock()
        self.last_used = time.monotonic()
        self.session_id = ""
        self.stderr_buf: collections.deque[tuple[int, str]] = collections.deque(maxlen=400)
        self.stderr_seq = 0
        self.stderr_last_activity = 0.0
        self.stdout_queue: queue.Queue[str | None] = queue.Queue()
        self.turns = 0
        self.closed = False
        self._init_model = init_model
        self._session_id_out = session_id_out
        self.proc = _FakeWarmProc(pid=90_000 + worker_id, on_write=self._handle_turn_frame)

    def _handle_turn_frame(self, frame: str) -> None:
        self.turns += 1
        payload = json.loads(frame.strip())
        prompt_text = str((payload.get("message") or {}).get("content") or "")
        if self._init_model is not None:
            self.stdout_queue.put(
                json.dumps({
                    "event": "init",
                    "conversation_id": self._session_id_out,
                    "init": {"model": self._init_model},
                })
                + "\n"
            )
        self.stdout_queue.put(
            json.dumps({
                "event": "result",
                "result": {
                    "conversation_id": self._session_id_out,
                    "status": "SUCCESS",
                    "response": f"worker={self.worker_id} turn={self.turns} echo={prompt_text}",
                    "usage": {"input_tokens": 12, "output_tokens": 4, "total_tokens": 16},
                },
            })
            + "\n"
        )

    def is_alive(self) -> bool:
        return (not self.closed) and self.proc.poll() is None

    def close(self) -> None:
        self.closed = True
        self.proc.terminate()
        self.proc.stdin.close()


class _FakeOneShotPopen:
    """In-memory replacement for `subprocess.Popen` in one-shot `execute_prompt` tests."""

    def __init__(self, stdout_text: str, stderr_text: str = "", returncode: int = 0) -> None:
        self.pid = 99_999
        self.stdout = io.StringIO(stdout_text)
        self.stderr = io.StringIO(stderr_text)
        self._returncode = returncode

    def poll(self) -> int | None:
        return self._returncode


def _extract_pre_dd_model_flags(argv: list[str]) -> tuple[list[str], list[str]]:
    """Return `(pre_double_dash_model_values, post_double_dash_tokens)` independently of production code."""
    pre_models: list[str] = []
    post_dd: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            post_dd = argv[i:]
            break
        if tok == "--model":
            if i + 1 < len(argv):
                pre_models.append(argv[i + 1])
                i += 2
            else:
                pre_models.append("<DANGLING>")
                i += 1
            continue
        if tok.startswith("--model="):
            pre_models.append(tok.split("=", 1)[1])
        i += 1
    return pre_models, post_dd


# ── Test Suites ─────────────────────────────────────────────────────────────


class TestAgyExtraArgsParserMatrix(unittest.TestCase):
    def test_parse_agy_extra_args_matrix_and_input_immutability(self) -> None:
        for case_name, raw_args, expected_cleaned, expected_model in EXTRA_ARGS_PARSE_MATRIX:
            with self.subTest(case=case_name):
                input_copy = list(raw_args)
                cleaned, extra_model = cli_adapters._parse_agy_extra_args(input_copy)
                self.assertEqual(cleaned, expected_cleaned)
                self.assertEqual(extra_model, expected_model)
                # Input list must never be mutated
                self.assertEqual(input_copy, raw_args)


class TestAgyPrecedenceAndImmutabilityMatrix(unittest.TestCase):
    def test_precedence_matrix_strict_and_non_strict_and_immutability(self) -> None:
        for (
            case_name,
            request_model,
            adapter_cfg,
            spec_default_model,
            expected_model,
            expected_extra,
        ) in PRECEDENCE_MATRIX:
            with self.subTest(case=case_name):
                cfg_snapshot = copy.deepcopy(adapter_cfg)
                cfg_for_call = copy.deepcopy(adapter_cfg)

                m_strict, extra_strict = cli_adapters._resolve_agy_model_and_extra_args(
                    request_model,
                    cfg_for_call,
                    spec_default_model,
                    strict_extra_args=True,
                )
                self.assertEqual(m_strict, expected_model)
                self.assertEqual(extra_strict, expected_extra)
                self.assertEqual(cfg_for_call, cfg_snapshot)

                m_loose, extra_loose = cli_adapters._resolve_agy_model_and_extra_args(
                    request_model,
                    cfg_for_call,
                    spec_default_model,
                    strict_extra_args=False,
                )
                self.assertEqual(m_loose, expected_model)
                self.assertEqual(extra_loose, expected_extra)
                self.assertEqual(cfg_for_call, cfg_snapshot)

                exec_model = cli_adapters._resolve_agy_execution_model(
                    request_model,
                    cfg_for_call,
                    spec_default_model,
                )
                self.assertEqual(exec_model, expected_model)
                self.assertEqual(cfg_for_call, cfg_snapshot)

    def test_malformed_extra_args_strict_vs_non_strict_fallback(self) -> None:
        malformed_cfg = {
            "extra_args": '--model "unterminated-quote',
            "default_model": "cfg/fallback-model",
        }
        snapshot = copy.deepcopy(malformed_cfg)

        with self.assertRaisesRegex(ValueError, "Invalid extra_args syntax"):
            cli_adapters._resolve_agy_model_and_extra_args(
                "",
                malformed_cfg,
                "spec/default",
                strict_extra_args=True,
            )

        # Non-strict mode gracefully drops unparseable extra_args and falls back
        m_loose, extra_loose = cli_adapters._resolve_agy_model_and_extra_args(
            "",
            malformed_cfg,
            "spec/default",
            strict_extra_args=False,
        )
        self.assertEqual(m_loose, "cfg/fallback-model")
        self.assertEqual(extra_loose, [])

        m_exec = cli_adapters._resolve_agy_execution_model("", malformed_cfg, "spec/default")
        self.assertEqual(m_exec, "cfg/fallback-model")
        self.assertEqual(malformed_cfg, snapshot)


class TestAgyCommandArgvParityAndStrictness(unittest.TestCase):
    def setUp(self) -> None:
        self.pool = cli_adapters.PersistentAgySessionPool(max_workers=4, idle_ttl=60.0)

    def tearDown(self) -> None:
        self.pool.shutdown()

    def test_oneshot_and_persistent_argv_matrix_and_cfg_immutability(self) -> None:
        cases: tuple[tuple[str, str, dict[str, Any], list[str], list[str], list[str]], ...] = (
            (
                "placeholder_everywhere_emits_no_model_flag",
                "(DEFAULT)",
                {"extra_args": "--model (default) --verbose", "default_model": "  (DeFaUlT)  "},
                [],
                ["--verbose"],
                [],
            ),
            (
                "request_custom_model_dedupes_extra_args_model",
                "custom/org-model:v3",
                {"extra_args": "--model old-a --model=old-b --verbose", "default_model": "cfg/m"},
                ["custom/org-model:v3"],
                ["--verbose"],
                [],
            ),
            (
                "extra_args_model_emitted_once_when_request_placeholder",
                "(default)",
                {"extra_args": "--model first --model=custom/extra:v1 --keep", "default_model": "cfg/m"},
                ["custom/extra:v1"],
                ["--keep"],
                [],
            ),
            (
                "space_dash_extra_args_preserves_flag_and_uses_adapter_default",
                "",
                {"extra_args": "--model -x --keep", "default_model": "custom/safe-m"},
                ["custom/safe-m"],
                ["-x", "--keep"],
                [],
            ),
            (
                "double_dash_boundary_preserved_verbatim_in_both_modes",
                "custom/pre-dd",
                {
                    "extra_args": "--model ignored-pre --keep -- --model literal-post --model=-x (default)",
                    "default_model": "cfg/m",
                },
                ["custom/pre-dd"],
                ["--keep"],
                ["--", "--model", "literal-post", "--model=-x", "(default)"],
            ),
            (
                "double_dash_only_no_resolved_model_never_consumes_post_dd",
                "(default)",
                {"extra_args": "-- --model post-only", "default_model": ""},
                [],
                [],
                ["--", "--model", "post-only"],
            ),
        )

        for case_name, req_model, raw_cfg, expected_pre_models, expected_extra_subset, expected_post_dd in cases:
            with self.subTest(case=case_name):
                cfg_copy = copy.deepcopy(raw_cfg)
                cfg_snap = copy.deepcopy(raw_cfg)

                oneshot = cli_adapters.build_command(
                    "agy_local",
                    "/mock/bin/agy",
                    "hello",
                    model=req_model,
                    adapter_cfg=cfg_copy,
                    execution_mode="auto",
                )
                persistent = self.pool.build_persistent_cmd(
                    "/mock/bin/agy",
                    model=req_model,
                    adapter_cfg=cfg_copy,
                    execution_mode="auto",
                )

                self.assertEqual(cfg_copy, cfg_snap)

                for label, argv in (("oneshot", oneshot), ("persistent", persistent)):
                    pre_models, post_dd = _extract_pre_dd_model_flags(argv)
                    self.assertEqual(pre_models, expected_pre_models, f"{label} pre-dd models mismatch: {argv}")
                    self.assertEqual(post_dd, expected_post_dd, f"{label} post-dd tokens mismatch: {argv}")
                    pre_slice = argv[: argv.index("--")] if "--" in argv else argv
                    for tok in expected_extra_subset:
                        self.assertIn(tok, pre_slice, f"{label} missing expected extra token {tok!r}: {argv}")
                    self.assertNotIn("(default)", pre_slice, f"{label} leaked '(default)' before '--': {argv}")
                    self.assertNotIn("(DEFAULT)", pre_slice, f"{label} leaked '(DEFAULT)' before '--': {argv}")

    def test_dash_prefixed_resolved_models_rejected_in_both_builders(self) -> None:
        invalid_cases: tuple[tuple[str, str, dict[str, Any]], ...] = (
            ("request_single_dash", "-x", {}),
            ("request_double_dash", "--inject", {"default_model": "safe/m"}),
            ("extra_args_equals_dash", "", {"extra_args": "--model=-x", "default_model": "safe/m"}),
            ("adapter_default_dash", "(default)", {"default_model": "-cfg-bad"}),
        )
        for case_name, req_model, cfg in invalid_cases:
            with self.subTest(case=case_name):
                cfg_snap = copy.deepcopy(cfg)
                with self.assertRaisesRegex(ValueError, "must not start with '-'"):
                    cli_adapters.build_command(
                        "agy_local",
                        "/mock/bin/agy",
                        "ping",
                        model=req_model,
                        adapter_cfg=cfg,
                    )
                with self.assertRaisesRegex(ValueError, "must not start with '-'"):
                    self.pool.build_persistent_cmd(
                        "/mock/bin/agy",
                        model=req_model,
                        adapter_cfg=cfg,
                    )
                self.assertEqual(cfg, cfg_snap)

    def test_malformed_extra_args_strictness_divergence_preserved(self) -> None:
        """`build_command` enforces strict_extra_args=True while `build_persistent_cmd`
        intentionally uses strict_extra_args=False for resilient fallback."""
        bad_cfg = {"extra_args": '--model "unclosed', "default_model": "cfg/fallback-m"}
        snap = copy.deepcopy(bad_cfg)

        with self.assertRaisesRegex(ValueError, "Invalid extra_args syntax"):
            cli_adapters.build_command(
                "agy_local",
                "/mock/bin/agy",
                "ping",
                model="",
                adapter_cfg=bad_cfg,
                execution_mode="auto",
            )

        persistent = self.pool.build_persistent_cmd(
            "/mock/bin/agy",
            model="",
            adapter_cfg=bad_cfg,
            execution_mode="auto",
        )
        pre_models, _ = _extract_pre_dd_model_flags(persistent)
        self.assertEqual(pre_models, ["cfg/fallback-m"])
        self.assertEqual(bad_cfg, snap)


class TestAgyMetadataFallbackAndPersistentPoolKeys(unittest.TestCase):
    def _make_worker_factory(
        self,
        spawned: list[_FakeWarmAgyWorker],
        *,
        init_model_by_turn: list[str | None] | None = None,
    ) -> Any:
        def _factory(
            key: tuple[str, str, str, str],
            cmd: list[str],
            cwd: str,
            env: dict[str, str],
        ) -> _FakeWarmAgyWorker:
            idx = len(spawned)
            init_m = None
            if init_model_by_turn is not None and idx < len(init_model_by_turn):
                init_m = init_model_by_turn[idx]
            w = _FakeWarmAgyWorker(
                key,
                cmd,
                cwd,
                env,
                worker_id=idx + 1,
                init_model=init_m,
                session_id_out=f"warm-sess-{idx + 1}",
            )
            spawned.append(w)
            return w

        return _factory

    def test_persistent_pool_reuses_worker_for_equivalent_inputs_and_isolates_distinct_keys(self) -> None:
        live_keys_before = list(cli_adapters._AGY_POOL._workers.keys())
        pool = cli_adapters.PersistentAgySessionPool(max_workers=16, idle_ttl=60.0)
        spawned: list[_FakeWarmAgyWorker] = []

        try:
            with (
                mock.patch.object(cli_adapters, "_WarmAgyWorker", side_effect=self._make_worker_factory(spawned)),
                mock.patch.object(pool, "_ensure_reaper_started"),
            ):
                # 1) Four equivalent ways of resolving "custom/team-model:v1" in ("conv-eq", "/repo/a", ..., "auto")
                eq_specs: tuple[tuple[str, dict[str, Any], str, bool], ...] = (
                    ("", {"default_model": "custom/team-model:v1"}, "", False),
                    ("custom/team-model:v1", {"default_model": "(default)"}, "auto", False),
                    ("(DEFAULT)", {"extra_args": "--model=custom/team-model:v1"}, "auto", False),
                    (
                        "  custom/team-model:v1  ",
                        {"extra_args": "--model old-a --model custom/team-model:v1"},
                        "auto",
                        False,
                    ),
                )
                for idx, (req_model, cfg, mode, ro) in enumerate(eq_specs, start=1):
                    cfg_snap = copy.deepcopy(cfg)
                    res = pool.execute_turn(
                        conv_key="conv-eq",
                        binary_path="/mock/bin/agy",
                        prompt=f"eq-{idx}",
                        cwd="/repo/a",
                        env={},
                        model=req_model,
                        execution_mode=mode,
                        readonly=ro,
                        timeout_seconds=10,
                        adapter_cfg=cfg,
                    )
                    self.assertIsNotNone(res)
                    assert res is not None
                    self.assertTrue(res["ok"])
                    self.assertEqual(res["model"], "custom/team-model:v1")
                    self.assertIn(f"worker=1 turn={idx}", res["reply"])
                    self.assertEqual(cfg, cfg_snap)

                self.assertEqual(len(spawned), 1, "Equivalent inputs must reuse a single warm worker")
                self.assertEqual(spawned[0].key, ("conv-eq", "/repo/a", "custom/team-model:v1", "auto"))
                self.assertEqual(_extract_pre_dd_model_flags(spawned[0].cmd)[0], ["custom/team-model:v1"])

                # 2) Equivalent empty / (default) placeholder inputs reuse a single ""-model worker
                for idx, (req_model, cfg) in enumerate(
                    (
                        ("", {}),
                        ("(default)", {"default_model": "(DEFAULT)"}),
                        ("   ", {"extra_args": "--model (DeFaUlT) --model="}),
                    ),
                    start=1,
                ):
                    res_def = pool.execute_turn(
                        conv_key="conv-def",
                        binary_path="/mock/bin/agy",
                        prompt=f"def-{idx}",
                        cwd="/repo/a",
                        env={},
                        model=req_model,
                        execution_mode="auto",
                        timeout_seconds=10,
                        adapter_cfg=cfg,
                    )
                    self.assertIsNotNone(res_def)
                    assert res_def is not None
                    self.assertTrue(res_def["ok"])
                    # Display placeholder preserved in metadata, never in argv
                    self.assertEqual(res_def["model"], "(default)")
                    self.assertIn(f"worker=2 turn={idx}", res_def["reply"])

                self.assertEqual(len(spawned), 2)
                self.assertEqual(spawned[1].key, ("conv-def", "/repo/a", "", "auto"))
                self.assertEqual(_extract_pre_dd_model_flags(spawned[1].cmd)[0], [])
                self.assertNotIn("(default)", spawned[1].cmd)

                # 3) Isolation across each key dimension: model, cwd, conv_key, eff_mode
                isolation_turns: tuple[tuple[str, str, str, str, bool, tuple[str, str, str, str]], ...] = (
                    ("conv-eq", "/repo/a", "custom/other-model", "auto", False, ("conv-eq", "/repo/a", "custom/other-model", "auto")),
                    ("conv-eq", "/repo/b", "custom/team-model:v1", "auto", False, ("conv-eq", "/repo/b", "custom/team-model:v1", "auto")),
                    ("conv-other", "/repo/a", "custom/team-model:v1", "auto", False, ("conv-other", "/repo/a", "custom/team-model:v1", "auto")),
                    ("conv-eq", "/repo/a", "custom/team-model:v1", "review", False, ("conv-eq", "/repo/a", "custom/team-model:v1", "review")),
                    ("conv-eq", "/repo/a", "custom/team-model:v1", "turbo", False, ("conv-eq", "/repo/a", "custom/team-model:v1", "turbo")),
                )
                for ck, cwd, mdl, emode, ro, expected_key in isolation_turns:
                    before_count = len(spawned)
                    r = pool.execute_turn(
                        conv_key=ck,
                        binary_path="/mock/bin/agy",
                        prompt="iso",
                        cwd=cwd,
                        env={},
                        model=mdl,
                        execution_mode=emode,
                        readonly=ro,
                        timeout_seconds=10,
                    )
                    self.assertIsNotNone(r)
                    assert r is not None
                    self.assertTrue(r["ok"])
                    self.assertEqual(len(spawned), before_count + 1, f"Expected isolated worker for key {expected_key}")
                    self.assertEqual(spawned[-1].key, expected_key)

                # readonly=True maps to eff_mode="review" and reuses the existing "review" worker
                count_before_ro = len(spawned)
                r_ro = pool.execute_turn(
                    conv_key="conv-eq",
                    binary_path="/mock/bin/agy",
                    prompt="ro-reuse",
                    cwd="/repo/a",
                    env={},
                    model="custom/team-model:v1",
                    execution_mode="turbo",
                    readonly=True,
                    timeout_seconds=10,
                )
                self.assertIsNotNone(r_ro)
                assert r_ro is not None
                self.assertEqual(len(spawned), count_before_ro, "readonly=True must reuse review-mode worker")
                self.assertIn("worker=6 turn=2", r_ro["reply"])
        finally:
            pool.shutdown()

        # Live module singleton pool was never touched
        self.assertEqual(list(cli_adapters._AGY_POOL._workers.keys()), live_keys_before)

    def test_persistent_pool_dash_prefixed_models_and_metadata_fallback(self) -> None:
        pool = cli_adapters.PersistentAgySessionPool(max_workers=8, idle_ttl=60.0)
        spawned: list[_FakeWarmAgyWorker] = []

        try:
            with (
                mock.patch.object(
                    cli_adapters,
                    "_WarmAgyWorker",
                    side_effect=self._make_worker_factory(
                        spawned,
                        init_model_by_turn=["server/reported-model", None, None],
                    ),
                ),
                mock.patch.object(pool, "_ensure_reaper_started"),
            ):
                # Dash-prefixed request or --model=-x returns None (fallback to one-shot) and spawns ZERO workers
                self.assertIsNone(
                    pool.execute_turn(
                        conv_key="conv-bad",
                        binary_path="/mock/bin/agy",
                        prompt="hi",
                        cwd="/repo/a",
                        env={},
                        model="-bad",
                        timeout_seconds=10,
                    )
                )
                self.assertIsNone(
                    pool.execute_turn(
                        conv_key="conv-bad2",
                        binary_path="/mock/bin/agy",
                        prompt="hi",
                        cwd="/repo/a",
                        env={},
                        model="",
                        adapter_cfg={"extra_args": "--model=-bad", "default_model": "safe/m"},
                        timeout_seconds=10,
                    )
                )
                self.assertEqual(len(spawned), 0)

                # Contrast: `--model -x` preserves `-x` and falls back to default_model; init model_used wins in metadata
                r_reported = pool.execute_turn(
                    conv_key="conv-meta-1",
                    binary_path="/mock/bin/agy",
                    prompt="hi",
                    cwd="/repo/a",
                    env={},
                    model="",
                    adapter_cfg={"extra_args": "--model -x", "default_model": "cfg/safe-m"},
                    timeout_seconds=10,
                )
                self.assertIsNotNone(r_reported)
                assert r_reported is not None
                self.assertEqual(r_reported["model"], "server/reported-model")
                self.assertEqual(spawned[0].key, ("conv-meta-1", "/repo/a", "cfg/safe-m", "auto"))
                self.assertEqual(_extract_pre_dd_model_flags(spawned[0].cmd)[0], ["cfg/safe-m"])
                self.assertIn("-x", spawned[0].cmd)

                # When stream-json omits init model_used, metadata falls back to resolved_model
                r_resolved = pool.execute_turn(
                    conv_key="conv-meta-2",
                    binary_path="/mock/bin/agy",
                    prompt="hi",
                    cwd="/repo/a",
                    env={},
                    model="(default)",
                    adapter_cfg={"extra_args": "--model=custom/fallback:1"},
                    timeout_seconds=10,
                )
                self.assertIsNotNone(r_resolved)
                assert r_resolved is not None
                self.assertEqual(r_resolved["model"], "custom/fallback:1")

                # When both init model_used and resolved_model are empty, metadata falls back to "(default)"
                r_placeholder = pool.execute_turn(
                    conv_key="conv-meta-3",
                    binary_path="/mock/bin/agy",
                    prompt="hi",
                    cwd="/repo/a",
                    env={},
                    model="(DEFAULT)",
                    adapter_cfg={"default_model": "(default)"},
                    timeout_seconds=10,
                )
                self.assertIsNotNone(r_placeholder)
                assert r_placeholder is not None
                self.assertEqual(r_placeholder["model"], "(default)")
        finally:
            pool.shutdown()

    def test_oneshot_execute_prompt_metadata_fallback_and_dash_rejection(self) -> None:
        cases: tuple[tuple[str, str, dict[str, Any], str | None, bool, str, list[str]], ...] = (
            (
                "init_reported_model_wins_metadata",
                "custom/requested:1",
                {"extra_args": "--model old-m --verbose"},
                "runtime/reported-model",
                True,
                "runtime/reported-model",
                ["custom/requested:1"],
            ),
            (
                "no_init_falls_back_to_resolved_extra_model",
                "(default)",
                {"extra_args": "--model=custom/from-extra:2 -- --model post-dd"},
                None,
                True,
                "custom/from-extra:2",
                ["custom/from-extra:2"],
            ),
            (
                "no_init_and_placeholders_preserve_default_display_sentinel",
                "(DEFAULT)",
                {"extra_args": "--model (default)", "default_model": "  (default)  "},
                None,
                True,
                "(default)",
                [],
            ),
            (
                "dash_prefixed_request_rejected_without_spawning",
                "-bad-model",
                {"default_model": "safe/m"},
                None,
                False,
                "",
                [],
            ),
            (
                "dash_prefixed_equals_extra_arg_rejected_without_spawning",
                "",
                {"extra_args": "--model=-bad", "default_model": "safe/m"},
                None,
                False,
                "",
                [],
            ),
        )

        for case_name, req_model, acfg, init_model, expect_ok, expect_meta_model, expect_argv_models in cases:
            with self.subTest(case=case_name):
                captured_cmds: list[list[str]] = []
                cfg_payload = {"default_adapter": "agy_local", "adapters": {"agy_local": copy.deepcopy(acfg)}}
                cfg_snap = copy.deepcopy(cfg_payload)

                lines: list[str] = []
                if init_model is not None:
                    lines.append(
                        json.dumps({
                            "event": "init",
                            "conversation_id": "oneshot-conv-1",
                            "init": {"model": init_model},
                        })
                    )
                lines.append(
                    json.dumps({
                        "event": "result",
                        "result": {
                            "conversation_id": "oneshot-conv-1",
                            "status": "SUCCESS",
                            "response": "OK",
                            "usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
                        },
                    })
                )
                stdout_payload = "\n".join(lines) + "\n"

                def _fake_popen(cmd: list[str], **_kwargs: Any) -> _FakeOneShotPopen:
                    captured_cmds.append(list(cmd))
                    return _FakeOneShotPopen(stdout_payload)

                with (
                    mock.patch.object(cli_adapters, "_load_config", return_value=cfg_payload),
                    mock.patch.object(cli_adapters, "_resolve_binary", return_value="/mock/bin/agy"),
                    mock.patch.object(cli_adapters, "_append_run") as spy_append,
                    mock.patch.object(tool_connectors, "get_enabled_tool_env", return_value={}),
                    mock.patch.object(cli_adapters.subprocess, "Popen", side_effect=_fake_popen),
                    mock.patch.object(cli_adapters._AGY_POOL, "execute_turn") as spy_pool,
                ):
                    res = cli_adapters.execute_prompt({
                        "adapter_id": "agy_local",
                        "prompt": "hello",
                        "cwd": str(SF_ROOT),
                        "model": req_model,
                        "execution_mode": "auto",
                    })

                self.assertEqual(cfg_payload, cfg_snap)
                spy_pool.assert_not_called()

                if expect_ok:
                    self.assertTrue(res["ok"], res)
                    self.assertEqual(res["model"], expect_meta_model)
                    self.assertEqual(len(captured_cmds), 1)
                    pre_models, _ = _extract_pre_dd_model_flags(captured_cmds[0])
                    self.assertEqual(pre_models, expect_argv_models)
                    spy_append.assert_called_once()
                else:
                    self.assertFalse(res["ok"])
                    self.assertIn("must not start with '-'", res.get("error", ""))
                    self.assertEqual(captured_cmds, [])
                    spy_append.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
