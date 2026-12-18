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

import contextlib
import io
import json
import os
import signal
import socket
import stat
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
        spawner = mock.MagicMock()
        prewarmer = mock.MagicMock()

        result = spf.start_port_forwards(
            [spf.CLICKHOUSE_HTTP_TARGET],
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

    def test_timeout_reaps_child_preserves_prior_attempt_logs_and_redacts_secrets(self) -> None:
        clock = _FakeClock()
        spawned: list[_FakePopen] = []
        jwt = "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ0ZXN0In0.c2lnbmF0dXJlMTIzNDU"

        def fake_spawner(_target: spf.PortForwardTarget, log_path: Path) -> spf.TunnelProcess:
            proc = _FakePopen(pid=6000 + len(spawned))
            spawned.append(proc)
            # Simulate attempt 1 writing secret-bearing stderr and attempt 2 timing out silently.
            if len(spawned) == 1:
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(
                        "E1218 04:06:25.000000 memcache.go:265] couldn't get resource list\n"
                        "Authorization: Bearer secret-oauth-value\n"
                        f"gke-gcloud-auth-plugin token ya29.a0AfB_bySecretToken and {jwt}\n"
                        "kubectl --token=my-raw-k8s-token port-forward\n"
                    )
            return proc

        stderr_buf = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            options = spf.PortForwardOptions(
                timeout_sec=10.0,
                poll_interval_sec=0.5,
                max_attempts=2,
                retry_backoff_sec=1.0,
                prewarm=False,
                log_dir=Path(tmp),
            )
            with (
                contextlib.redirect_stderr(stderr_buf),
                self.assertRaises(HandledError) as ctx,
            ):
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
            log_mode = stat.S_IMODE((Path(tmp) / "pf-50051.log").stat().st_mode)

        self.assertEqual(log_mode, 0o600)
        self.assertEqual(len(spawned), 2)
        self.assertTrue(all(p.terminated for p in spawned))
        self.assertNotIn("::error::", stderr_buf.getvalue())
        details = ctx.exception.details
        self.assertIsNotNone(details)
        assert details is not None
        self.assertEqual(details["failure_mode"], "readiness_timeout")
        self.assertEqual(details["attempts"], 2)
        self.assertEqual(details["elapsed_sec"], 21.0)
        stderr_log = details["kubectl_stderr"]
        self.assertIn("--- attempt 1/2 ---", stderr_log)
        self.assertIn("--- attempt 2/2 ---", stderr_log)
        self.assertIn("couldn't get resource list", stderr_log)
        self.assertNotIn("secret-oauth-value", stderr_log)
        self.assertNotIn("ya29.a0AfB_bySecretToken", stderr_log)
        self.assertNotIn(jwt, stderr_log)
        self.assertNotIn("my-raw-k8s-token", stderr_log)
        self.assertIn("[REDACTED]", stderr_log)

    def test_exhausted_early_exits_report_process_exited_mode(self) -> None:
        clock = _FakeClock()

        def fake_spawner(_target: spf.PortForwardTarget, log_path: Path) -> spf.TunnelProcess:
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write('error: services "clickhouse" not found\n')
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

    def test_spawn_port_forward_process_detaches_uses_remote_port_and_0600_no_follow(self) -> None:
        target = spf.PortForwardTarget("Custom", "xmc", "dashboard-service", 15051, 50051)
        fake_proc = mock.MagicMock()
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {"RUNNER_TRACKING_ID": "runner_step_42"}, clear=False),
            mock.patch.object(spf.subprocess, "Popen", return_value=fake_proc) as popen_mock,
        ):
            log_path = Path(tmp) / "pf-15051.log"
            returned = spf.spawn_port_forward_process(target, log_path)
            log_mode = stat.S_IMODE(log_path.stat().st_mode)

            symlink_path = Path(tmp) / "pf-symlink.log"
            symlink_path.symlink_to(log_path)
            with self.assertRaises(OSError):
                spf._open_secure_log(symlink_path)

        self.assertEqual(log_mode, 0o600)
        self.assertIs(returned, fake_proc)
        popen_mock.assert_called_once()
        cmd = popen_mock.call_args.args[0]
        kwargs = popen_mock.call_args.kwargs
        self.assertEqual(
            cmd,
            ["kubectl", "port-forward", "svc/dashboard-service", "15051:50051", "-n", "xmc"],
        )
        self.assertEqual(kwargs["env"]["RUNNER_TRACKING_ID"], "")
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertIs(kwargs["stderr"], subprocess.STDOUT)
        self.assertTrue(kwargs["start_new_session"])
        self.assertTrue(kwargs["close_fds"])

    def test_prewarm_handles_success_nonzero_exit_redacting_long_jwt_and_timeout(self) -> None:
        clock = _FakeClock()
        ok_res = subprocess.CompletedProcess(args=["kubectl"], returncode=0, stdout="ok", stderr="")
        with mock.patch.object(spf.subprocess, "run", return_value=ok_res) as run_mock:
            ok_out = spf.prewarm_cluster_connection(timeout_sec=25, clock=clock)
        self.assertEqual(ok_out["status"], "ok")
        self.assertIn("--request-timeout=25s", run_mock.call_args.args[0])

        long_jwt = "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9." + ("a" * 280) + "." + ("b" * 40)
        err_res = subprocess.CompletedProcess(
            args=["kubectl"],
            returncode=1,
            stdout="",
            stderr=f"Bearer secret-tok forbidden {long_jwt}",
        )
        stderr_buf = io.StringIO()
        with (
            contextlib.redirect_stderr(stderr_buf),
            mock.patch.object(spf.subprocess, "run", return_value=err_res),
        ):
            warn_out = spf.prewarm_cluster_connection(timeout_sec=25, clock=clock)
        self.assertEqual(warn_out["status"], "warning")
        self.assertEqual(warn_out["exit_code"], 1)
        captured = stderr_buf.getvalue()
        self.assertNotIn("secret-tok", captured)
        self.assertNotIn(long_jwt[:40], captured)
        self.assertIn("Bearer [REDACTED]", captured)

        with mock.patch.object(
            spf.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd=["kubectl"], timeout=30),
        ):
            timeout_out = spf.prewarm_cluster_connection(timeout_sec=25, clock=clock)
        self.assertEqual(timeout_out["status"], "warning")
        self.assertEqual(timeout_out["reason"], "TimeoutExpired")

    def test_terminate_process_uses_killpg_for_popen_and_escalates_on_timeout(self) -> None:
        proc = mock.MagicMock(spec=subprocess.Popen)
        proc.pid = 9999
        proc.poll.return_value = None
        proc.wait.side_effect = [
            subprocess.TimeoutExpired(cmd="kubectl", timeout=2.0),
            0,
        ]
        with mock.patch.object(spf.os, "killpg") as killpg_mock:
            spf.terminate_process(proc, grace_sec=2.0)
        killpg_mock.assert_has_calls(
            [mock.call(9999, signal.SIGTERM), mock.call(9999, signal.SIGKILL)]
        )

    def test_target_parsing_and_cli_validation(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen(1)
            port = sock.getsockname()[1]
            self.assertTrue(spf.is_local_port_open(port))
        self.assertFalse(spf.is_local_port_open(port, connect_timeout_sec=0.1))

        t1 = spf.parse_target_spec("xmc/dashboard-service:50051")
        self.assertEqual(
            (t1.label, t1.namespace, t1.service, t1.port, t1.target_remote_port),
            ("xmc/dashboard-service:50051", "xmc", "dashboard-service", 50051, 50051),
        )
        t2 = spf.parse_target_spec("Dash=custom-ns/dashboard-service:15051:50051")
        self.assertEqual(
            (t2.label, t2.namespace, t2.service, t2.port, t2.target_remote_port),
            ("Dash", "custom-ns", "dashboard-service", 15051, 50051),
        )
        for bad_spec in (
            "invalid",
            "ns/:80",
            "/svc:80",
            "ns/svc:abc",
            "ns/svc:0",
            "ns/svc:70000",
            "ns/svc:1:2:3",
        ):
            with self.subTest(bad_spec=bad_spec), self.assertRaises(HandledError):
                spf.parse_target_spec(bad_spec)

        parser = spf.build_parser()
        with self.assertRaises(HandledError):
            spf.resolve_targets(parser.parse_args([]))

        parsed = parser.parse_args(
            ["--target", "xmc/dashboard-service:50051", "--dashboard-grpc", "--clickhouse-http"]
        )
        targets = spf.resolve_targets(parsed)
        self.assertEqual([t.port for t in targets], [50051, 8123])

        for bad_flags in (
            ["--clickhouse-http", "--timeout-sec=0"],
            ["--clickhouse-http", "--timeout-sec=nan"],
            ["--clickhouse-http", "--timeout-sec=inf"],
            ["--clickhouse-http", "--poll-interval-sec=nan"],
            ["--clickhouse-http", "--retry-backoff-sec=inf"],
            ["--clickhouse-http", "--retry-backoff-sec=-1"],
        ):
            with self.subTest(bad_flags=bad_flags), self.assertRaises(HandledError):
                spf.build_options(parser.parse_args(bad_flags))

        for bad_int_flag in ("--max-attempts=0", "--prewarm-timeout-sec=0"):
            with self.subTest(bad_int_flag=bad_int_flag), self.assertRaises(SystemExit):
                parser.parse_args(["--clickhouse-http", bad_int_flag])

    def test_main_invokes_cli_and_outputs_structured_json(self) -> None:
        buf = io.StringIO()
        argv = ["start_port_forwards.py", "--target", "xmc-metrics/clickhouse:8123", "--no-prewarm"]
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
