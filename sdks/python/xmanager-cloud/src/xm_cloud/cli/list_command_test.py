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
"""Unit tests for `xm_cloud.cli.list_command`."""

from __future__ import annotations

import datetime
import io
import sys
import types
import unittest
from typing import Any
from unittest import mock

from xm_cloud.cli import list_command


def _fake_pb2() -> Any:
    return types.SimpleNamespace(
        ListExperimentsRequest=lambda **kwargs: types.SimpleNamespace(**kwargs)
    )


def _fake_experiment(
    *,
    name: str = "experiments/42",
    title: str = "Train Model",
    creator: str = "alice@example.com",
    seconds: int = 1767225600,  # 2026-01-01 00:00:00 UTC
    active_state: int = 1,
    child_state_counts: tuple[tuple[int, int], ...] = ((11, 2), (4, 3)),
) -> Any:
    return types.SimpleNamespace(
        name=name,
        title=title,
        creator=creator,
        create_time=types.SimpleNamespace(seconds=seconds, nanos=0),
        status=types.SimpleNamespace(
            active_state=active_state,
            child_state_counts=[
                types.SimpleNamespace(state=s, count=c) for s, c in child_state_counts
            ],
        ),
    )


class ListCommandTest(unittest.TestCase):
    """Unit tests for `xmc list`."""

    def _run(
        self,
        argv: list[str],
        api: Any,
        status_pb2: Any = None,
    ) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        code = list_command.run_list(
            argv,
            out=out,
            err=err,
            api_factory=lambda: api,
            pb2_factory=_fake_pb2,
            status_pb2_factory=lambda: status_pb2,
        )
        return code, out.getvalue(), err.getvalue()

    def test_help_exits_zero_without_calling_api(self) -> None:
        api = mock.Mock()
        code, out, err = self._run(["--help"], api)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("usage: xmc list", out)
        api.search_experiments.assert_not_called()
        api.list_experiments.assert_not_called()

    def test_empty_result_prints_no_experiments_found(self) -> None:
        api = mock.Mock()
        api.search_experiments.return_value = types.SimpleNamespace(
            experiments=[], next_page_token=""
        )
        code, out, err = self._run([], api)
        self.assertEqual((code, out, err), (0, "No experiments found.\n", ""))
        api.search_experiments.assert_called_once_with(
            types.SimpleNamespace(page_size=100), timeout=None
        )

    def test_paginates_and_formats_exact_sanitized_table(self) -> None:
        api = mock.Mock()
        api.search_experiments.side_effect = [
            types.SimpleNamespace(
                experiments=[
                    _fake_experiment(
                        name="experiments/101",
                        title="Safe\x1b[31m\nSpoof",
                        creator="alice@example.com",
                        active_state=1,
                        child_state_counts=((11, 2), (11, 1), (4, 5)),
                    )
                ],
                next_page_token="tok-2",
            ),
            types.SimpleNamespace(
                experiments=[
                    _fake_experiment(
                        name="custom/raw",
                        title="Second",
                        creator="bob@example.com",
                        seconds=0,
                        active_state=99,
                        child_state_counts=(),
                    )
                ],
                next_page_token="",
            ),
        ]
        code, out, err = self._run(
            ["--filter-query", 'title="Safe"', "--page-size", "25", "--timeout", "12.5"],
            api,
        )
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertEqual(len(lines), 4)
        self.assertEqual(
            lines,
            [
                "XID         Title                Author             Creation Time            Status       Failed Work Units",
                "----------  -------------------  -----------------  -----------------------  -----------  -----------------",
                "101         Safe\\x1b[31m\\nSpoof  alice@example.com  2026-01-01 00:00:00 UTC  ACTIVE       3",
                "custom/raw  Second               bob@example.com                             UNKNOWN(99)  0",
            ],
        )
        self.assertEqual(
            api.search_experiments.call_args_list,
            [
                mock.call(
                    types.SimpleNamespace(filter='title="Safe"', page_size=25),
                    timeout=12.5,
                ),
                mock.call(
                    types.SimpleNamespace(filter='title="Safe"', page_size=25, page_token="tok-2"),
                    timeout=12.5,
                ),
            ],
        )

    def test_strongly_consistent_routes_to_list_experiments(self) -> None:
        api = mock.Mock()
        api.list_experiments.return_value = types.SimpleNamespace(
            experiments=[_fake_experiment()], next_page_token=""
        )
        code, out, err = self._run(["--strongly_consistent", "--filter_query", "x=1"], api)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(len(out.splitlines()), 3)
        self.assertIn("42", out.splitlines()[2])
        api.list_experiments.assert_called_once_with(
            types.SimpleNamespace(filter="x=1", page_size=100), timeout=None
        )
        api.search_experiments.assert_not_called()

    def test_handles_missing_status_and_extreme_timestamps_through_run_list(self) -> None:
        def _active_state_name(value: int) -> str:
            if value == 0:
                return "ACTIVE_STATE_UNSPECIFIED"
            if value == 2:
                return "INACTIVE"
            raise ValueError(f"unknown state {value}")

        api = mock.Mock()
        api.search_experiments.return_value = types.SimpleNamespace(
            experiments=[
                types.SimpleNamespace(
                    name="experiments/7",
                    title="NoStatus",
                    creator="u@example.com",
                    create_time=types.SimpleNamespace(seconds=10**18, nanos=0),
                    status=None,
                ),
                types.SimpleNamespace(
                    name="experiments/8",
                    title="NaiveDateTime",
                    creator="u@example.com",
                    create_time=datetime.datetime(2026, 6, 15, 12, 30, 0),
                    status=types.SimpleNamespace(active_state=2, child_state_counts=[]),
                ),
                types.SimpleNamespace(
                    name="experiments/9",
                    title="NoneTimeAndUnknownState",
                    creator="u@example.com",
                    create_time=None,
                    status=types.SimpleNamespace(active_state=77, child_state_counts=[]),
                ),
                types.SimpleNamespace(
                    name="experiments/10",
                    title="OverflowDateTime",
                    creator="u@example.com",
                    create_time=datetime.datetime(
                        9999,
                        12,
                        31,
                        23,
                        0,
                        0,
                        tzinfo=datetime.timezone(datetime.timedelta(hours=-5)),
                    ),
                    status=types.SimpleNamespace(
                        active_state=0,
                        child_state_counts=[
                            types.SimpleNamespace(state=11),
                            types.SimpleNamespace(count=5),
                        ],
                    ),
                ),
            ],
            next_page_token="",
        )
        fake_status_pb2 = types.SimpleNamespace(
            ExperimentStatus=types.SimpleNamespace(
                ActiveState=types.SimpleNamespace(Name=_active_state_name)
            ),
            WorkUnitStatus=types.SimpleNamespace(WorkUnitState=types.SimpleNamespace(FAILED=11)),
        )
        code, out, err = self._run([], api, status_pb2=fake_status_pb2)
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertEqual(len(lines), 6)
        self.assertIn("ACTIVE_STATE_UNSPECIFIED", lines[2])
        self.assertIn("2026-06-15 12:30:00 UTC", lines[3])
        self.assertIn("INACTIVE", lines[3])
        self.assertIn("UNKNOWN(77)", lines[4])
        self.assertIn("OverflowDateTime", lines[5])

    def test_format_table_handles_empty_sequence(self) -> None:
        table = list_command._format_table([], None)
        lines = table.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("XID", lines[0])
        self.assertTrue(all(ch in "- " for ch in lines[1]))

    def test_rejects_invalid_flags_and_surrogates(self) -> None:
        api = mock.Mock()
        cases: tuple[tuple[list[str], str], ...] = (
            (["--page-size", "0"], "--page-size"),
            (["--page-size", "abc"], "--page-size"),
            (["--page-size", str(1 << 31)], "--page-size"),
            (["--timeout", "0"], "--timeout"),
            (["--timeout", "nan"], "--timeout"),
            (["--filter-query", "\ud800"], "UTF-8"),
            (["--unknown-flag"], "unrecognized arguments"),
        )
        for argv, expected_err in cases:
            with self.subTest(argv=argv):
                code, out, err = self._run(argv, api)
                self.assertEqual((code, out), (2, ""))
                self.assertIn(expected_err, err)
        api.search_experiments.assert_not_called()
        api.list_experiments.assert_not_called()

    def test_detects_repeated_page_token(self) -> None:
        api = mock.Mock()
        api.search_experiments.side_effect = [
            types.SimpleNamespace(experiments=[], next_page_token="loop"),
            types.SimpleNamespace(experiments=[], next_page_token="loop"),
        ]
        code, out, err = self._run([], api)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("repeated next_page_token", err)

    def test_enforces_max_list_pages_limit(self) -> None:
        counter = iter(range(10))
        api = mock.Mock()
        api.search_experiments.side_effect = lambda req, timeout=None: types.SimpleNamespace(
            experiments=[], next_page_token=f"t{next(counter)}"
        )
        with mock.patch.object(list_command, "_MAX_LIST_PAGES", 2):
            code, out, err = self._run([], api)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("2-page safety limit", err)

    def test_catches_expected_errors_and_reraises_unexpected_bugs(self) -> None:
        class _FakeRpcError(Exception):
            def code(self) -> Any:
                return types.SimpleNamespace(name="UNAUTHENTICATED")

            def details(self) -> str:
                return "login\nrequired"

        for exc, expected in (
            (ImportError("missing proto"), "missing proto"),
            (ValueError("bad endpoint"), "bad endpoint"),
            (RuntimeError("auth failed"), "auth failed"),
            (OSError("io fail"), "io fail"),
        ):
            with self.subTest(exc=type(exc).__name__):
                api = mock.Mock()
                api.search_experiments.side_effect = exc
                code, out, err = self._run([], api)
                self.assertEqual((code, out), (1, ""))
                self.assertEqual(err, f"xmc list: error: {expected}\n")

        rpc_api = mock.Mock()
        rpc_api.search_experiments.side_effect = _FakeRpcError()
        fake_grpc = types.SimpleNamespace(RpcError=_FakeRpcError, FutureTimeoutError=TimeoutError)
        with mock.patch.dict(sys.modules, {"grpc": fake_grpc}):
            code, out, err = self._run([], rpc_api)
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err, "xmc list: error: UNAUTHENTICATED: login\\nrequired\n")

        bug_api = mock.Mock()
        bug_api.search_experiments.side_effect = KeyError("bug")
        with self.assertRaises(KeyError):
            self._run([], bug_api)

    def test_load_status_pb2_returns_module_when_installed_or_none(self) -> None:
        sentinel = types.SimpleNamespace(name="status_pb2")
        fake_modules = {
            "xmanager_cloud": types.ModuleType("xmanager_cloud"),
            "xmanager_cloud.experiment_state_server": types.ModuleType(
                "xmanager_cloud.experiment_state_server"
            ),
            "xmanager_cloud.experiment_state_server.proto": types.ModuleType(
                "xmanager_cloud.experiment_state_server.proto"
            ),
            "xmanager_cloud.experiment_state_server.proto.status_pb2": sentinel,
        }
        with mock.patch.dict(sys.modules, fake_modules):
            self.assertIs(list_command._load_status_pb2(), sentinel)
        with mock.patch.dict(
            sys.modules,
            {
                "xmanager_cloud.experiment_state_server.proto": types.ModuleType(
                    "xmanager_cloud.experiment_state_server.proto"
                ),
                "xmanager_cloud.experiment_state_server.proto.status_pb2": None,
            },
        ):
            self.assertIsNone(list_command._load_status_pb2())


if __name__ == "__main__":
    unittest.main()
