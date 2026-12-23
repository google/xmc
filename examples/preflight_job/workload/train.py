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
"""Sample JAX training workload for pre-flight validation and production runs."""

from __future__ import annotations

import argparse
import importlib
import logging
import os
import signal
import sys
import time
from collections.abc import Mapping, Sequence
from types import FrameType
from typing import Any, NoReturn

_LOGGER = logging.getLogger(__name__)
_SIGTERM_EXIT_CODE = 143
_MAX_STEPS_ENV = "XMC_PREFLIGHT_MAX_STEPS"
_BATCH_ROWS_PER_DEVICE = 8
_FEATURE_DIM = 4


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parses CLI flags for the pre-flight JAX workload."""
    parser = argparse.ArgumentParser(description="Pre-flight sample JAX training workload.")
    parser.add_argument("--steps", type=int, default=5, help="Number of training steps.")
    parser.add_argument("--shard-batch", action="store_true", help="Shard batch on 1D 'data' mesh.")
    parser.add_argument("--expect-platform", default="", help="Required jax.default_backend().")
    parser.add_argument("--simulate-failure", action="store_true", help="Raise RuntimeError.")
    parser.add_argument("--simulate-hang-seconds", type=float, default=0.0, help="Sleep duration.")
    return parser.parse_args(argv)


def resolve_effective_steps(requested_steps: int, env: Mapping[str, str]) -> int:
    """Returns requested steps capped by XMC_PREFLIGHT_MAX_STEPS when set."""
    if requested_steps <= 0:
        raise ValueError(f"--steps must be a positive integer, got {requested_steps}")
    if _MAX_STEPS_ENV not in env:
        return requested_steps
    raw_cap = env[_MAX_STEPS_ENV]
    try:
        cap = int(raw_cap)
    except ValueError:
        cap = 0
    if cap <= 0:
        raise ValueError(f"{_MAX_STEPS_ENV} must be a positive integer, got {raw_cap!r}")
    return min(requested_steps, cap)


def should_initialize_distributed(env: Mapping[str, str]) -> bool:
    """Returns whether multi-host JAX distributed initialization should run."""
    platforms = [p.strip().lower() for p in env.get("JAX_PLATFORMS", "").split(",") if p.strip()]
    if platforms and platforms[0] in {"cpu", "proxy"}:
        return False
    if env.get("MEGASCALE_COORDINATOR_ADDRESS", "").strip():
        return True
    hosts = [h.strip() for h in env.get("TPU_WORKER_HOSTNAMES", "").split(",") if h.strip()]
    return len(hosts) > 1


def register_sigterm_handler() -> None:
    """Registers a SIGTERM handler that logs receipt and exits with code 143."""

    def _handle_sigterm(signum: int, _frame: FrameType | None) -> NoReturn:
        _LOGGER.warning("Received signal %d; exiting with code %d.", signum, _SIGTERM_EXIT_CODE)
        sys.exit(_SIGTERM_EXIT_CODE)

    signal.signal(signal.SIGTERM, _handle_sigterm)


def _build_batch(jax_mod: Any, devices: Sequence[Any], shard_batch: bool) -> tuple[Any, Any]:
    """Builds a synthetic regression batch and optionally shards it across devices."""
    jnp = jax_mod.numpy
    batch_size = max(1, len(devices)) * _BATCH_ROWS_PER_DEVICE
    features = jax_mod.random.normal(jax_mod.random.key(0), (batch_size, _FEATURE_DIM))
    targets = features @ jnp.ones((_FEATURE_DIM, 1))
    if not shard_batch:
        return features, targets
    mesh = jax_mod.sharding.Mesh(list(devices), ("data",))
    sharding = jax_mod.sharding.NamedSharding(mesh, jax_mod.sharding.PartitionSpec("data"))
    features = jax_mod.device_put(features, sharding)
    targets = jax_mod.device_put(targets, sharding)
    _LOGGER.info("Sharded batch across mesh=%s input_sharding=%s", mesh, features.sharding)
    return features, targets


def _run_training_loop(jax_mod: Any, features: Any, targets: Any, steps: int) -> None:
    """Runs a minimal JIT-compiled SGD loop and logs per-step loss and latency."""
    jnp = jax_mod.numpy
    weights = jnp.zeros((_FEATURE_DIM, 1))

    def _step(params: Any, x: Any, y: Any) -> tuple[Any, Any]:
        def _loss_fn(w: Any) -> Any:
            residual = x @ w - y
            return jnp.mean(residual * residual)

        loss, grads = jax_mod.value_and_grad(_loss_fn)(params)
        return params - 0.1 * grads, loss

    jitted_step = jax_mod.jit(_step)
    for step in range(1, steps + 1):
        start = time.monotonic()
        weights, loss = jitted_step(weights, features, targets)
        loss_value = float(jax_mod.block_until_ready(loss))
        dt = time.monotonic() - start
        _LOGGER.info("step=%d/%d loss=%.6f step_time_s=%.4f", step, steps, loss_value, dt)


def run_workload(
    jax_mod: Any, args: argparse.Namespace, env: Mapping[str, str] | None = None
) -> None:
    """Executes runtime checks, optional sharding, and the JAX training loop."""
    runtime_env = os.environ if env is None else env
    effective_steps = resolve_effective_steps(args.steps, runtime_env)
    py_ver = sys.version.split()[0]
    _LOGGER.info("Python=%s jax=%s steps=%d", py_ver, jax_mod.__version__, effective_steps)
    if should_initialize_distributed(runtime_env):
        _LOGGER.info("Initializing JAX distributed runtime for multi-host execution.")
        jax_mod.distributed.initialize()
    backend = str(jax_mod.default_backend())
    _LOGGER.info("JAX default backend=%s", backend)
    expected = args.expect_platform.strip().lower()
    if expected and backend.lower() != expected:
        raise RuntimeError(f"Expected JAX platform {expected!r}, got {backend!r}")
    devices = list(jax_mod.devices())
    _LOGGER.info("Discovered %d JAX device(s): %s", len(devices), devices)
    if args.simulate_hang_seconds > 0:
        _LOGGER.info("Simulating hang for %.2fs.", args.simulate_hang_seconds)
        time.sleep(args.simulate_hang_seconds)
    if args.simulate_failure:
        raise RuntimeError("Simulated workload failure requested via --simulate-failure.")
    features, targets = _build_batch(jax_mod, devices, args.shard_batch)
    _run_training_loop(jax_mod, features, targets, effective_steps)


def main(argv: Sequence[str] | None = None) -> None:
    """Configures logging, registers SIGTERM handling, and runs the workload."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    register_sigterm_handler()
    run_workload(importlib.import_module("jax"), parse_args(argv))


if __name__ == "__main__":
    main()
