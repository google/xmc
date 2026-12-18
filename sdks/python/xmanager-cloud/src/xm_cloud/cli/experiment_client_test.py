# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Unit tests for `xm_cloud.cli.experiment_client`."""

from __future__ import annotations

import argparse
import io
import sys
import types
import unittest
from typing import Any
from unittest import mock

from xm_cloud.cli import experiment_client


class _FakeRpcError(Exception):
    def __init__(self, code_name: str, details: str = "") -> None:
        super().__init__(details)
        self._code = types.SimpleNamespace(name=code_name)
        self._details = details

    def code(self) -> object:
        return self._code

    def details(self) -> str:
        return self._details


class _BareRpcError(Exception):
    """Simulates a bare `grpc.RpcError()` without `.code()` / `.details()`."""


class _FakeFutureTimeoutError(Exception):
    """Simulates `grpc.FutureTimeoutError` raised during channel readiness."""


def _fake_pb2() -> Any:
    return types.SimpleNamespace(
        BatchStopWorkUnitsRequest=lambda **kwargs: types.SimpleNamespace(**kwargs)
    )


class ExperimentClientTest(unittest.TestCase):
    """Tests validation, error formatting, and action dispatch in `experiment_client`."""

    def test_validate_experiment_id_accepts_canonical_positive_int64(self) -> None:
        for valid in ("1", "42", str((1 << 63) - 1)):
            with self.subTest(valid=valid):
                self.assertEqual(experiment_client.validate_experiment_id(valid), valid)

    def test_validate_experiment_id_rejects_invalid_values(self) -> None:
        invalid = (
            "",
            "0",
            "01",
            "-1",
            " 42",
            "42 ",
            "42/workUnits/1",
            "../1",
            "abc",
            "\u0661\u0662",
            str(1 << 63),
            "9" * 10_000,
        )
        for bad in invalid:
            with self.subTest(bad=bad[:20]):
                with self.assertRaises(argparse.ArgumentTypeError):
                    experiment_client.validate_experiment_id(bad)

    def test_validate_timeout_accepts_bounded_positive_floats(self) -> None:
        for raw, expected in (("0.5", 0.5), ("30", 30.0), ("86400", 86400.0)):
            with self.subTest(raw=raw):
                self.assertEqual(experiment_client.validate_timeout(raw), expected)

    def test_validate_timeout_rejects_non_positive_non_finite_and_oversized(self) -> None:
        for bad in ("0", "-1", "nan", "inf", "-inf", "abc", "86400.1", "1e308"):
            with self.subTest(bad=bad):
                with self.assertRaises(argparse.ArgumentTypeError):
                    experiment_client.validate_timeout(bad)

    def test_format_cli_error_handles_rpc_details_and_empty_details(self) -> None:
        rpc_err = _FakeRpcError("PERMISSION_DENIED", "bad\x1b[31m\ntoken")
        self.assertTrue(experiment_client.is_grpc_error(rpc_err))
        self.assertEqual(
            experiment_client.format_cli_error(rpc_err),
            "PERMISSION_DENIED: bad\\x1b[31m\\ntoken",
        )
        self.assertEqual(
            experiment_client.format_cli_error(_FakeRpcError("DEADLINE_EXCEEDED", "")),
            "DEADLINE_EXCEEDED",
        )

    def test_format_cli_error_handles_bare_rpc_error_and_generic_errors(self) -> None:
        fake_grpc = types.SimpleNamespace(
            RpcError=_BareRpcError,
            FutureTimeoutError=_FakeFutureTimeoutError,
        )
        with mock.patch.dict(sys.modules, {"grpc": fake_grpc}):
            self.assertTrue(experiment_client.is_grpc_error(_BareRpcError()))
            self.assertTrue(experiment_client.is_grpc_error(_FakeFutureTimeoutError("timed out")))
        self.assertEqual(experiment_client.format_cli_error(_BareRpcError()), "_BareRpcError")
        self.assertEqual(
            experiment_client.format_cli_error(RuntimeError("boom\r\nline2")),
            "boom\\r\\nline2",
        )
        self.assertEqual(experiment_client.format_cli_error(ValueError()), "ValueError")

    def test_format_cli_error_falls_back_when_code_or_details_raises(self) -> None:
        class _BrokenCodeError(Exception):
            def code(self, required_arg: str) -> object:
                return required_arg

            def details(self) -> str:
                return "unused"

        class _BrokenDetailsError(Exception):
            def code(self) -> object:
                return types.SimpleNamespace(name="INTERNAL")

            def details(self) -> str:
                raise RuntimeError("broken details")

        self.assertEqual(
            experiment_client.format_cli_error(_BrokenCodeError("fallback\nmsg")),
            "fallback\\nmsg",
        )
        self.assertEqual(
            experiment_client.format_cli_error(_BrokenDetailsError()),
            "_BrokenDetailsError",
        )

    def test_run_batch_work_unit_action_flushes_progress_and_catches_expected_errors(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        api = mock.Mock()
        with mock.patch.object(out, "flush", wraps=out.flush) as flush_spy:
            code = experiment_client.run_batch_work_unit_action(
                prog="xmc stop",
                description="Stop.",
                verb_present="Stopping",
                rpc_method_name="batch_stop_work_units",
                request_type_name="BatchStopWorkUnitsRequest",
                argv=["42"],
                out=out,
                err=err,
                api_factory=lambda: api,
                pb2_factory=_fake_pb2,
            )
        self.assertEqual(
            (code, out.getvalue(), err.getvalue()), (0, "Stopping experiment 42.\n", "")
        )
        flush_spy.assert_called_once()
        api.batch_stop_work_units.assert_called_once_with(
            types.SimpleNamespace(parent="experiments/42"), timeout=None
        )

        fake_grpc = types.SimpleNamespace(
            RpcError=_BareRpcError,
            FutureTimeoutError=_FakeFutureTimeoutError,
        )
        caught_cases: tuple[tuple[str, BaseException, str], ...] = (
            ("rpc", _FakeRpcError("NOT_FOUND", "missing"), "NOT_FOUND: missing"),
            ("bare_rpc", _BareRpcError(), "_BareRpcError"),
            ("future_timeout", _FakeFutureTimeoutError("connect timeout"), "connect timeout"),
            ("import_error", ImportError("missing grpc"), "missing grpc"),
            ("value_error", ValueError("bad endpoint"), "bad endpoint"),
            ("runtime_error", RuntimeError("not logged in"), "not logged in"),
            ("os_error", OSError("disk error"), "disk error"),
        )
        with mock.patch.dict(sys.modules, {"grpc": fake_grpc}):
            for label, exc, expected_msg in caught_cases:
                with self.subTest(case=label):
                    out_i, err_i = io.StringIO(), io.StringIO()
                    bad_api = mock.Mock()
                    bad_api.batch_stop_work_units.side_effect = exc
                    rc = experiment_client.run_batch_work_unit_action(
                        prog="xmc stop",
                        description="Stop.",
                        verb_present="Stopping",
                        rpc_method_name="batch_stop_work_units",
                        request_type_name="BatchStopWorkUnitsRequest",
                        argv=["42"],
                        out=out_i,
                        err=err_i,
                        api_factory=mock.Mock(return_value=bad_api),
                        pb2_factory=_fake_pb2,
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(err_i.getvalue(), f"xmc stop: error: {expected_msg}\n")

    def test_run_batch_work_unit_action_reraises_unexpected_bugs(self) -> None:
        bad_api = mock.Mock()
        bad_api.batch_stop_work_units.side_effect = KeyError("unexpected")
        with self.assertRaises(KeyError):
            experiment_client.run_batch_work_unit_action(
                prog="xmc stop",
                description="Stop.",
                verb_present="Stopping",
                rpc_method_name="batch_stop_work_units",
                request_type_name="BatchStopWorkUnitsRequest",
                argv=["42"],
                out=io.StringIO(),
                err=io.StringIO(),
                api_factory=lambda: bad_api,
                pb2_factory=_fake_pb2,
            )

    def test_lazy_loaders_resolve_experiment_state_api_and_pb2(self) -> None:
        sentinel_api = object()
        fake_api_mod = types.SimpleNamespace(get_experiment_state_api=lambda: sentinel_api)
        fake_pb2_mod = types.SimpleNamespace(BatchStopWorkUnitsRequest=object())
        fake_modules = {
            "xmanager_cloud": types.ModuleType("xmanager_cloud"),
            "xmanager_cloud.experiment_state_server": types.ModuleType(
                "xmanager_cloud.experiment_state_server"
            ),
            "xmanager_cloud.experiment_state_server.experiment_state_api": fake_api_mod,
            "xmanager_cloud.experiment_state_server.proto": types.ModuleType(
                "xmanager_cloud.experiment_state_server.proto"
            ),
            "xmanager_cloud.experiment_state_server.proto.api_pb2": fake_pb2_mod,
        }
        with mock.patch.dict(sys.modules, fake_modules):
            self.assertIs(experiment_client.load_experiment_state_api(), sentinel_api)
            self.assertIs(experiment_client.load_experiment_api_pb2(), fake_pb2_mod)


if __name__ == "__main__":
    unittest.main()
