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
"""Unit tests for `xm_cloud.cli.restart_command`."""

from __future__ import annotations

import io
import types
import unittest
from typing import Any
from unittest import mock

from xm_cloud.cli import restart_command


class _FakeRpcError(Exception):
    def __init__(self, code_name: str, details: str) -> None:
        super().__init__(details)
        self._code = types.SimpleNamespace(name=code_name)
        self._details = details

    def code(self) -> object:
        return self._code

    def details(self) -> str:
        return self._details


def _fake_pb2() -> Any:
    return types.SimpleNamespace(
        BatchRestartWorkUnitsRequest=lambda **kwargs: types.SimpleNamespace(**kwargs)
    )


class RestartCommandTest(unittest.TestCase):
    """Unit tests for `xmc restart`."""

    def _run(self, argv: list[str], api: Any) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        code = restart_command.run_restart(
            argv, out=out, err=err, api_factory=lambda: api, pb2_factory=_fake_pb2
        )
        return code, out.getvalue(), err.getvalue()

    def test_restarts_experiment_and_forwards_timeout(self) -> None:
        api = mock.Mock()
        code, out, err = self._run(["456", "--timeout", "20"], api)
        self.assertEqual((code, out, err), (0, "Restarting experiment 456.\n", ""))
        api.batch_restart_work_units.assert_called_once_with(
            types.SimpleNamespace(parent="experiments/456"), timeout=20.0
        )

    def test_help_and_usage_errors_do_not_call_api(self) -> None:
        api = mock.Mock()
        code, out, err = self._run(["--help"], api)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("usage: xmc restart", out)

        for argv in ([], ["1", "2"], ["0"], ["../1"], ["abc"], ["456", "--timeout", "inf"]):
            with self.subTest(argv=argv):
                code, out, err = self._run(argv, api)
                self.assertEqual((code, out), (2, ""))
                self.assertTrue(err)
        api.batch_restart_work_units.assert_not_called()

    def test_handles_rpc_errors(self) -> None:
        api = mock.Mock()
        api.batch_restart_work_units.side_effect = _FakeRpcError("FAILED_PRECONDITION", "running")
        code, out, err = self._run(["456"], api)
        self.assertEqual(
            (code, out, err),
            (
                1,
                "Restarting experiment 456.\n",
                "xmc restart: error: FAILED_PRECONDITION: running\n",
            ),
        )


if __name__ == "__main__":
    unittest.main()
