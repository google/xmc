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
import unittest

from xm_cloud.cli import experiment_client


class _FakeRpcError(Exception):
    def __init__(self, code_name: str, details: str) -> None:
        super().__init__(details)
        self._code = type("Code", (), {"name": code_name})()
        self._details = details

    def code(self) -> object:
        return self._code

    def details(self) -> str:
        return self._details


class ExperimentClientTest(unittest.TestCase):
    """Tests validation and error formatting in `experiment_client`."""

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
            "\u0661\u0662",  # Arabic-Indic digits
            str(1 << 63),
            "9" * 10_000,
        )
        for bad in invalid:
            with self.subTest(bad=bad[:20]):
                with self.assertRaises(argparse.ArgumentTypeError):
                    experiment_client.validate_experiment_id(bad)

    def test_validate_timeout_accepts_positive_floats_and_rejects_invalid(self) -> None:
        self.assertEqual(experiment_client.validate_timeout("0.5"), 0.5)
        self.assertEqual(experiment_client.validate_timeout("30"), 30.0)
        for bad in ("0", "-1", "nan", "inf", "-inf", "abc"):
            with self.subTest(bad=bad):
                with self.assertRaises(argparse.ArgumentTypeError):
                    experiment_client.validate_timeout(bad)

    def test_format_cli_error_handles_rpc_and_generic_errors_and_escapes_controls(self) -> None:
        rpc_err = _FakeRpcError("PERMISSION_DENIED", "bad\x1b[31mtoken")
        self.assertTrue(experiment_client.is_grpc_rpc_error(rpc_err))
        self.assertEqual(
            experiment_client.format_cli_error(rpc_err),
            "PERMISSION_DENIED: bad\\x1b[31mtoken",
        )
        self.assertEqual(
            experiment_client.format_cli_error(RuntimeError("boom\r\n")),
            "boom\\r\n",
        )
        self.assertEqual(experiment_client.format_cli_error(ValueError()), "ValueError")


if __name__ == "__main__":
    unittest.main()
