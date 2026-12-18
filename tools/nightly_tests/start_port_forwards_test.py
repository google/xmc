#!/usr/bin/env python3
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Unit tests for tools.nightly_tests.start_port_forwards."""

from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools.common.tool_utils import HandledError
from tools.nightly_tests import start_port_forwards as spf


class _FakeClock:
    """Deterministic monotonic clock advanced by simulated sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _FakePopen:
    """Controllable stand-in for `subprocess.Popen` in hermetic tunnel tests."""

    def __init__(self, pid: int, exit_after_polls: int | None = None, exit_code: int = 1) -> None:
        self.pid = pid
        self._exit_after_polls = exit_after_polls
        self._exit_code = exit_code
        self._polls = 0
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False

    def poll(self) -> int | None:
        self._polls += 1
        if (
            self.returncode is None
            and self._exit_after_polls is not None
            and self._polls >= self._exit_after_polls
        ):
            self.returncode = self._exit_code
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


class StartPortForwardsTest(unittest.TestCase):
    """Tests readiness polling, retries, pre-warm, detachment, and redaction."""

    def test_already_listening_port_is_noop_and_skips_prewarm(self) -> None:
        target = spf.CLICKHOUSE_HTTP_TARGET
        spawner = mock.MagicMock()
        prewarmer = mock.MagicMock()

        result = spf.start_port_forwards(
            [target],
            spf.PortForwardOptions(),
            spf.RuntimeHooks(port_probe=lambda _port: True, spawner=spawner, prewarmer=prewarmer),
        )

        spawner.assert_not_called()
        prewarmer.assert_not_called()
        self.assertEqual(result["prewarm"], {"status": "skipped"})
        self.assertEqual(result["tunnels"][0]["status"], "already_listening")
        self.assertEqual(result["tunnels"][0]["attempts"], 0)

    def test_slow_cold_start_after_15_seconds_succeeds_without_terminating_daemon(self) -> None:
        clock = _FakeClock()
        proc = _FakePopen(pid=4101)
        prewarmer = mock.MagicMock(return_value={"status": "ok", "elapsed_sec": 4.2})

        with tempfile.TemporaryDirectory() as tmp:
            options = spf.PortForwardOptions(
                timeout_sec=60.0,
                poll_interval_sec=0.5,
                log_dir=Path(tmp),
            )
            result = spf.start_port_forwards(
                [spf.DASHBOARD_GRPC_TARGET],
                options,
                spf.RuntimeHooks(
                    port_probe=lambda _port: clock.now >= 22.5,
                    spawner=lambda _target, _log: proc,
                    prewarmer=prewarmer,
                    clock=clock,
                    sleeper=clock.sleep,
                ),
            )

        prewarmer.assert_called_once_with(30)
        self.assertFalse(proc.terminated)
        self.assertFalse(proc.killed)
        tunnel = result["tunnels"][0]
        self.assertEqual(tunnel["status"], "started")
        self.assertEqual(tunnel["pid"], 4101)
        self.assertEqual(tunnel["attempts"], 1)
        self.assertEqual(tunnel["elapsed_sec"], 22.5)

    def test_early_child_exit_fails_fast_and_succeeds_on_second_attempt(self) -> None:
        clock = _FakeClock()
        first_proc = _FakePopen(pid=5001, exit_after_polls=3, exit_code=1)
        second_proc = _FakePopen(pid=5002)
        procs = iter([first_proc, second_proc])
        active: list[_FakePopen] = []

        def fake_spawner(_target: spf.PortForwardTarget, _log: Path) -> spf.TunnelProcess:
            proc = next(procs)
            active.append(proc)
            return proc

        def fake_probe(_port: int) -> bool:
            return len(active) == 2 and clock.now >= 2.5

        with tempfile.TemporaryDirectory() as tmp:
            options = spf.PortForwardOptions(
                timeout_sec=60.0,
                poll_interval_sec=0.5,
                max_attempts=3,
                retry_backoff_sec=1.0,
                prewarm=False,
                log_dir=Path(tmp),
            )
            tunnel = spf.establish_port_forward(
                spf.CLICKHOUSE_HTTP_TARGET,
                options,
                spf.RuntimeHooks(
                    port_probe=fake_probe,
                    spawner=fake_spawner,
                    clock=clock,
                    sleeper=clock.sleep,
                ),
            )

        self.assertEqual(tunnel["status"], "started")
        self.assertEqual(tunnel["attempts"], 2)
        self.assertEqual(tunnel["pid"], 5002)
        self.assertLess(tunnel["elapsed_sec"], 5.0)
        self.assertFalse(second_proc.terminated)

    def test_timeout_reaps_child_and_emits_redacted_diagnostics(self) -> None:
        clock = _FakeClock()
        spawned: list[_FakePopen] = []
        jwt = "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ0ZXN0In0.c2lnbmF0dXJlMTIzNDU"

        def fake_spawner(_target: spf.PortForwardTarget, log_path: Path) -> spf.TunnelProcess:
            proc = _FakePopen(pid=6000 + len(spawned))
            spawned.append(proc)
            log_path.write_text(
                "E1218 04:06:25.000000 memcache.go:265] couldn't get resource list\n"
                "Authorization: Bearer secret-oauth-value\n"
                f"gke-gcloud-auth-plugin token ya29.a0AfB_bySecretToken and {jwt}\n"
                "kubectl --token=my-raw-k8s-token port-forward\n",
                encoding="utf-8",
            )
            return proc

        with tempfile.TemporaryDirectory() as tmp:
            options = spf.PortForwardOptions(
                timeout_sec=10.0,
                poll_interval_sec=0.5,
                max_attempts=2,
                retry_backoff_sec=1.0,
                prewarm=False,
                log_dir=Path(tmp),
            )
            with self.assertRaises(HandledError) as ctx:
                spf.establish_port_forward(
                    spf.DASHBOARD_GRPC_TARGET,
                    options,
                    spf.RuntimeHooks(
                        port_probe=lambda _port: False,
                        spawner=fake_spawner,
                        clock=clock,
                        sleeper=clock.sleep,
                    ),
                )

        self.assertEqual(len(spawned), 2)
        self.assertTrue(all(p.terminated for p in spawned))
        details = ctx.exception.details
        self.assertIsNotNone(details)
        assert details is not None
        self.assertEqual(details["failure_mode"], "readiness_timeout")
        self.assertEqual(details["attempts"], 2)
        self.assertEqual(details["elapsed_sec"], 21.0)
        stderr_log = details["kubectl_stderr"]
        self.assertIn("couldn't get resource list", stderr_log)
        self.assertNotIn("secret-oauth-value", stderr_log)
        self.assertNotIn("ya29.a0AfB_bySecretToken", stderr_log)
        self.assertNotIn(jwt, stderr_log)
        self.assertNotIn("my-raw-k8s-token", stderr_log)
        self.assertIn("[REDACTED]", stderr_log)

    def test_exhausted_early_exits_report_process_exited_mode(self) -> None:
        clock = _FakeClock()

        def fake_spawner(_target: spf.PortForwardTarget, log_path: Path) -> spf.TunnelProcess:
            log_path.write_text('error: services "clickhouse" not found\n', encoding="utf-8")
            return _FakePopen(pid=7001, exit_after_polls=1, exit_code=1)

        with tempfile.TemporaryDirectory() as tmp:
            options = spf.PortForwardOptions(
                timeout_sec=30.0,
                poll_interval_sec=0.5,
                max_attempts=2,
                retry_backoff_sec=0.5,
                prewarm=False,
                log_dir=Path(tmp),
            )
            with self.assertRaises(HandledError) as ctx:
                spf.establish_port_forward(
                    spf.CLICKHOUSE_HTTP_TARGET,
                    options,
                    spf.RuntimeHooks(
                        port_probe=lambda _port: False,
                        spawner=fake_spawner,
                        clock=clock,
                        sleeper=clock.sleep,
                    ),
                )

        assert ctx.exception.details is not None
        self.assertEqual(ctx.exception.details["failure_mode"], "process_exited")
        self.assertEqual(ctx.exception.details["exit_code"], 1)
        self.assertIn('services "clickhouse" not found', ctx.exception.details["kubectl_stderr"])

    def test_spawn_port_forward_process_detaches_and_clears_runner_tracking_id(self) -> None:
        fake_proc = mock.MagicMock()
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {"RUNNER_TRACKING_ID": "runner_step_42"}, clear=False),
            mock.patch.object(spf.subprocess, "Popen", return_value=fake_proc) as popen_mock,
        ):
            log_path = Path(tmp) / "pf-8123.log"
            returned = spf.spawn_port_forward_process(spf.CLICKHOUSE_HTTP_TARGET, log_path)

        self.assertIs(returned, fake_proc)
        popen_mock.assert_called_once()
        cmd = popen_mock.call_args.args[0]
        kwargs = popen_mock.call_args.kwargs
        self.assertEqual(
            cmd,
            ["kubectl", "port-forward", "svc/clickhouse", "8123:8123", "-n", "xmc-metrics"],
        )
        self.assertEqual(kwargs["env"]["RUNNER_TRACKING_ID"], "")
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertIs(kwargs["stderr"], subprocess.STDOUT)
        self.assertTrue(kwargs["start_new_session"])
        self.assertTrue(kwargs["close_fds"])

    def test_prewarm_handles_success_nonzero_exit_and_timeout(self) -> None:
        clock = _FakeClock()
        ok_res = subprocess.CompletedProcess(args=["kubectl"], returncode=0, stdout="ok", stderr="")
        with mock.patch.object(spf.subprocess, "run", return_value=ok_res) as run_mock:
            ok_out = spf.prewarm_cluster_connection(timeout_sec=25, clock=clock)
        self.assertEqual(ok_out["status"], "ok")
        self.assertIn("--request-timeout=25s", run_mock.call_args.args[0])

        err_res = subprocess.CompletedProcess(
            args=["kubectl"], returncode=1, stdout="", stderr="Bearer secret-tok forbidden"
        )
        with mock.patch.object(spf.subprocess, "run", return_value=err_res):
            warn_out = spf.prewarm_cluster_connection(timeout_sec=25, clock=clock)
        self.assertEqual(warn_out["status"], "warning")
        self.assertEqual(warn_out["exit_code"], 1)

        with mock.patch.object(
            spf.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd=["kubectl"], timeout=30),
        ):
            timeout_out = spf.prewarm_cluster_connection(timeout_sec=25, clock=clock)
        self.assertEqual(timeout_out["status"], "warning")
        self.assertEqual(timeout_out["reason"], "TimeoutExpired")

    def test_terminate_process_escalates_to_kill_on_wait_timeout(self) -> None:
        proc = mock.MagicMock()
        proc.poll.return_value = None
        proc.wait.side_effect = [
            subprocess.TimeoutExpired(cmd="kubectl", timeout=2.0),
            0,
        ]
        spf.terminate_process(proc, grace_sec=2.0)
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()

    def test_is_local_port_open_and_cli_arg_validation(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen(1)
            port = sock.getsockname()[1]
            self.assertTrue(spf.is_local_port_open(port))
        self.assertFalse(spf.is_local_port_open(port, connect_timeout_sec=0.1))

        parser = spf.build_parser()
        with self.assertRaises(HandledError):
            spf.resolve_targets(parser.parse_args([]))

        parsed = parser.parse_args(["--dashboard-grpc", "--clickhouse-http"])
        targets = spf.resolve_targets(parsed)
        self.assertEqual([t.port for t in targets], [50051, 8123])

        with self.assertRaises(HandledError):
            spf.build_options(parser.parse_args(["--clickhouse-http", "--timeout-sec=0"]))
        with self.assertRaises(HandledError):
            spf.build_options(parser.parse_args(["--clickhouse-http", "--max-attempts=0"]))

    def test_main_invokes_cli_and_outputs_structured_json(self) -> None:
        buf = io.StringIO()
        argv = ["start_port_forwards.py", "--clickhouse-http", "--no-prewarm"]
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(sys, "stdout", buf),
            mock.patch.object(spf.socket, "create_connection", return_value=mock.MagicMock()),
            self.assertRaises(SystemExit) as exit_ctx,
        ):
            spf.main()
        self.assertEqual(exit_ctx.exception.code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["result"]["tunnels"][0]["port"], 8123)


if __name__ == "__main__":
    unittest.main()
