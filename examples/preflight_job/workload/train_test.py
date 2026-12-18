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
"""Unit tests for examples/preflight_job/workload/train.py."""

from __future__ import annotations

import argparse
import importlib.util
import os
import pathlib
import signal
import subprocess
import sys
import threading
import unittest
from unittest import mock

from workload import train


def _has_jax() -> bool:
    """Returns whether the optional jax package is importable in this venv."""
    return importlib.util.find_spec("jax") is not None


def _make_args(**overrides: object) -> argparse.Namespace:
    """Builds a parsed workload Namespace with sensible test defaults."""
    defaults: dict[str, object] = {
        "steps": 3,
        "shard_batch": False,
        "expect_platform": "",
        "simulate_failure": False,
        "simulate_hang_seconds": 0.0,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _make_fake_jax(
    *,
    backend: str = "cpu",
    device_count: int = 2,
    call_order: list[str] | None = None,
) -> mock.MagicMock:
    """Constructs a stdlib-only MagicMock substitute for the jax module."""
    fake_jax = mock.MagicMock()
    fake_jax.__version__ = "0.12.1"
    devices = [mock.MagicMock(name=f"device_{i}") for i in range(device_count)]

    def _record(name: str, value: object) -> object:
        if call_order is not None:
            call_order.append(name)
        return value

    fake_jax.distributed.initialize.side_effect = lambda: _record("distributed.initialize", None)
    fake_jax.default_backend.side_effect = lambda: _record("default_backend", backend)
    fake_jax.devices.side_effect = lambda: _record("devices", devices)
    fake_jax.jit.side_effect = lambda fn: fn

    def _value_and_grad(loss_fn):
        def _wrapped(params):
            return loss_fn(params), params

        return _wrapped

    fake_jax.value_and_grad.side_effect = _value_and_grad
    fake_jax.numpy.mean.return_value = 0.25
    fake_jax.block_until_ready.side_effect = lambda value: value
    fake_jax.device_put.side_effect = lambda arr, _sharding: arr
    return fake_jax


class WorkloadRuntimeTest(unittest.TestCase):
    """Tests workload step capping, SIGTERM handling, platform checks, and sharding."""

    def test_resolve_effective_steps_uncapped(self) -> None:
        self.assertEqual(train.resolve_effective_steps(5, {}), 5)

    def test_resolve_effective_steps_capped(self) -> None:
        self.assertEqual(
            train.resolve_effective_steps(5, {"XMC_PREFLIGHT_MAX_STEPS": "2"}),
            2,
        )
        self.assertEqual(
            train.resolve_effective_steps(5, {"XMC_PREFLIGHT_MAX_STEPS": "10"}),
            5,
        )

    def test_resolve_effective_steps_rejects_invalid_values(self) -> None:
        for invalid in ("", "0", "-3", "abc"):
            with self.subTest(raw=invalid):
                with self.assertRaises(ValueError):
                    train.resolve_effective_steps(5, {"XMC_PREFLIGHT_MAX_STEPS": invalid})
        with self.assertRaises(ValueError):
            train.resolve_effective_steps(0, {})

    def test_sigterm_handler_exits_143(self) -> None:
        previous = signal.getsignal(signal.SIGTERM)
        try:
            train.register_sigterm_handler()
            handler = signal.getsignal(signal.SIGTERM)
            if not callable(handler):
                self.fail(f"Expected callable SIGTERM handler, got {handler!r}")
            with self.assertLogs(train._LOGGER, level="WARNING") as logs:
                with self.assertRaises(SystemExit) as ctx:
                    handler(signal.SIGTERM, None)
            self.assertEqual(ctx.exception.code, 143)
            self.assertTrue(any("143" in line for line in logs.output))
        finally:
            signal.signal(signal.SIGTERM, previous)

    def test_sigterm_interrupts_simulated_hang_with_143(self) -> None:
        previous = signal.getsignal(signal.SIGTERM)
        timer = threading.Timer(0.05, os.kill, args=(os.getpid(), signal.SIGTERM))
        try:
            train.register_sigterm_handler()
            fake_jax = _make_fake_jax(backend="cpu")
            args = _make_args(simulate_hang_seconds=5.0)
            timer.start()
            with self.assertRaises(SystemExit) as ctx:
                train.run_workload(fake_jax, args, env={})
            self.assertEqual(ctx.exception.code, 143)
        finally:
            timer.cancel()
            signal.signal(signal.SIGTERM, previous)

    def test_expect_platform_match_succeeds(self) -> None:
        fake_jax = _make_fake_jax(backend="tpu")
        args = _make_args(steps=1, expect_platform="tpu")
        train.run_workload(fake_jax, args, env={})
        fake_jax.devices.assert_called_once()

    def test_expect_platform_mismatch_fails_before_devices(self) -> None:
        fake_jax = _make_fake_jax(backend="cpu")
        args = _make_args(steps=1, expect_platform="tpu")
        with self.assertRaisesRegex(RuntimeError, "Expected JAX platform 'tpu', got 'cpu'"):
            train.run_workload(fake_jax, args, env={})
        fake_jax.devices.assert_not_called()

    def test_distributed_init_gating_matrix(self) -> None:
        cases = [
            ("no_env", {}, False),
            ("single_host_tpu", {"TPU_WORKER_HOSTNAMES": "host0"}, False),
            ("multi_host_tpu", {"TPU_WORKER_HOSTNAMES": "host0,host1"}, True),
            ("multislice_megascale", {"MEGASCALE_COORDINATOR_ADDRESS": "10.0.0.1:8476"}, True),
            (
                "explicit_tpu_multi_host",
                {"JAX_PLATFORMS": "tpu,cpu", "TPU_WORKER_HOSTNAMES": "host0,host1"},
                True,
            ),
            (
                "cpu_platform_blocks_init",
                {"JAX_PLATFORMS": "cpu", "TPU_WORKER_HOSTNAMES": "host0,host1"},
                False,
            ),
            (
                "proxy_platform_blocks_init",
                {"JAX_PLATFORMS": "proxy", "MEGASCALE_COORDINATOR_ADDRESS": "10.0.0.1:8476"},
                False,
            ),
        ]
        for label, env, expected in cases:
            with self.subTest(case=label):
                self.assertEqual(train.should_initialize_distributed(env), expected)

    def test_distributed_init_runs_before_default_backend_and_devices(self) -> None:
        call_order: list[str] = []
        fake_jax = _make_fake_jax(backend="tpu", call_order=call_order)
        args = _make_args(steps=1, expect_platform="tpu")
        train.run_workload(fake_jax, args, env={"TPU_WORKER_HOSTNAMES": "host0,host1"})
        self.assertEqual(call_order, ["distributed.initialize", "default_backend", "devices"])

    def test_distributed_init_skipped_on_single_host(self) -> None:
        call_order: list[str] = []
        fake_jax = _make_fake_jax(backend="cpu", call_order=call_order)
        train.run_workload(fake_jax, _make_args(steps=1), env={})
        self.assertEqual(call_order, ["default_backend", "devices"])
        fake_jax.distributed.initialize.assert_not_called()

    def test_shard_batch_builds_mesh_and_shards_inputs(self) -> None:
        fake_jax = _make_fake_jax(backend="cpu", device_count=4)
        args = _make_args(steps=2, shard_batch=True)
        with self.assertLogs(train._LOGGER, level="INFO") as logs:
            train.run_workload(fake_jax, args, env={})
        fake_jax.sharding.Mesh.assert_called_once()
        mesh_devices, mesh_axes = fake_jax.sharding.Mesh.call_args.args
        self.assertEqual(len(mesh_devices), 4)
        self.assertEqual(mesh_axes, ("data",))
        fake_jax.sharding.PartitionSpec.assert_called_once_with("data")
        fake_jax.sharding.NamedSharding.assert_called_once_with(
            fake_jax.sharding.Mesh.return_value,
            fake_jax.sharding.PartitionSpec.return_value,
        )
        self.assertEqual(fake_jax.device_put.call_count, 2)
        self.assertTrue(any("Sharded batch across mesh=" in line for line in logs.output))

    def test_unsharded_training_logs_steps_and_respects_cap(self) -> None:
        fake_jax = _make_fake_jax(backend="cpu", device_count=1)
        args = _make_args(steps=5, shard_batch=False)
        with self.assertLogs(train._LOGGER, level="INFO") as logs:
            train.run_workload(fake_jax, args, env={"XMC_PREFLIGHT_MAX_STEPS": "2"})
        step_lines = [line for line in logs.output if "step=" in line and "loss=" in line]
        self.assertEqual(len(step_lines), 2)
        self.assertIn("step=1/2", step_lines[0])
        self.assertIn("step=2/2", step_lines[1])
        self.assertIn("step_time_s=", step_lines[1])
        self.assertEqual(fake_jax.block_until_ready.call_count, 2)
        fake_jax.sharding.Mesh.assert_not_called()

    def test_step_timing_blocks_until_ready_before_elapsed_time(self) -> None:
        events: list[str] = []
        fake_jax = _make_fake_jax(backend="cpu", device_count=1)

        def _fake_block(value: object) -> object:
            events.append("block_until_ready")
            return value

        def _fake_monotonic() -> float:
            events.append("monotonic")
            return float(len(events))

        fake_jax.block_until_ready.side_effect = _fake_block
        with mock.patch.object(train.time, "monotonic", side_effect=_fake_monotonic):
            train.run_workload(fake_jax, _make_args(steps=1), env={})
        self.assertEqual(events, ["monotonic", "block_until_ready", "monotonic"])

    def test_simulate_failure_raises_runtime_error(self) -> None:
        fake_jax = _make_fake_jax(backend="cpu")
        with self.assertRaisesRegex(RuntimeError, "Simulated workload failure"):
            train.run_workload(fake_jax, _make_args(simulate_failure=True), env={})

    def test_main_registers_sigterm_and_runs_workload(self) -> None:
        fake_jax = _make_fake_jax(backend="cpu")
        with (
            mock.patch.object(train, "register_sigterm_handler") as mock_register,
            mock.patch.object(train.importlib, "import_module", return_value=fake_jax) as mock_imp,
        ):
            train.main(["--steps", "1", "--expect-platform", "cpu"])
        mock_register.assert_called_once()
        mock_imp.assert_called_once_with("jax")
        fake_jax.devices.assert_called_once()

    @unittest.skipUnless(_has_jax(), "jax is not installed in this Python environment")
    def test_real_jax_multidevice_cpu_sharding(self) -> None:
        train_path = pathlib.Path(train.__file__).resolve()
        env = dict(os.environ)
        env["XLA_FLAGS"] = "--xla_force_host_platform_device_count=4"
        env["JAX_PLATFORMS"] = "cpu"
        result = subprocess.run(
            [
                sys.executable,
                str(train_path),
                "--steps=2",
                "--shard-batch",
                "--expect-platform=cpu",
            ],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        combined = result.stdout + result.stderr
        self.assertIn("Discovered 4 JAX device(s)", combined)
        self.assertIn("Mesh('data': 4", combined)
        self.assertIn("step=2/2", combined)


if __name__ == "__main__":
    unittest.main()
