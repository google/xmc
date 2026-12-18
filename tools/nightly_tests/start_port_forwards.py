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

"""Starts and health-checks detached `kubectl port-forward` tunnels for nightly E2E."""

from __future__ import annotations

import argparse
import os
import re
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn, Protocol

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.common.tool_utils import HandledError, run_tool  # noqa: E402

_MAX_LOG_BYTES, _MAX_LOG_LINES = 4096, 40
_JWT_RE = r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(authorization\s*[:=]\s*)(?:bearer\s+)?\S+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer [REDACTED]"),
    (re.compile(r"\bya29\.[A-Za-z0-9._-]+"), "[REDACTED_GCP_TOKEN]"),
    (re.compile(_JWT_RE), "[REDACTED_JWT]"),
    (re.compile(r"(?i)(--token(?:=|\s+))\S+"), r"\1[REDACTED]"),
)


class TunnelProcess(Protocol):
    """Minimal child-process interface satisfied by `subprocess.Popen` and test doubles."""

    pid: int

    def poll(self) -> int | None: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    def wait(self, timeout: float | None = None) -> int: ...


@dataclass(frozen=True)
class PortForwardTarget:
    """Kubernetes Service port-forward specification."""

    label: str
    namespace: str
    service: str
    port: int

    def summary(
        self, status: str, attempts: int, elapsed_sec: float, pid: int | None = None
    ) -> dict[str, Any]:
        """Formats a structured result record for this port-forward target."""
        res: dict[str, Any] = {
            "label": self.label,
            "service": self.service,
            "namespace": self.namespace,
            "port": self.port,
            "status": status,
            "attempts": attempts,
            "elapsed_sec": elapsed_sec,
        }
        return {**res, "pid": pid} if pid is not None else res


DASHBOARD_GRPC_TARGET = PortForwardTarget(
    "Dashboard Service gRPC", "xmc", "dashboard-service", 50051
)
CLICKHOUSE_HTTP_TARGET = PortForwardTarget("ClickHouse HTTP", "xmc-metrics", "clickhouse", 8123)


@dataclass(frozen=True)
class PortForwardOptions:
    """Readiness, retry, and pre-warm parameters for port-forward startup."""

    timeout_sec: float = 60.0
    poll_interval_sec: float = 0.5
    max_attempts: int = 3
    retry_backoff_sec: float = 1.0
    prewarm: bool = True
    prewarm_timeout_sec: int = 30
    log_dir: Path = Path("/tmp")


@dataclass(frozen=True)
class AttemptOutcome:
    """Outcome of a single `kubectl port-forward` readiness attempt."""

    ready: bool
    elapsed_sec: float
    failure_mode: str = ""
    exit_code: int | None = None


def _log_stderr(message: str) -> None:
    """Writes a live diagnostic line to stderr without polluting JSON stdout."""
    print(message, file=sys.stderr, flush=True)


def redact_secret_tokens(text: str) -> str:
    """Scrubs bearer tokens, GCP OAuth tokens, and JWTs from local `kubectl` log text."""
    for pattern, replacement in _REDACTION_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def read_sanitized_kubectl_log(log_path: Path) -> str:
    """Reads a bounded, secret-redacted trailing excerpt from `/tmp/pf-<port>.log`."""
    try:
        raw_bytes = log_path.read_bytes() if log_path.is_file() else b""
    except OSError:
        return ""
    tail = raw_bytes[-_MAX_LOG_BYTES:].decode("utf-8", errors="replace").strip()
    return redact_secret_tokens("\n".join(tail.splitlines()[-_MAX_LOG_LINES:])) if tail else ""


def is_local_port_open(port: int, connect_timeout_sec: float = 1.0) -> bool:
    """Returns True when `127.0.0.1:<port>` accepts a TCP connection."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=connect_timeout_sec):
            return True
    except OSError:
        return False


def prewarm_cluster_connection(
    timeout_sec: int = 30, clock: Callable[[], float] = time.monotonic
) -> dict[str, Any]:
    """Warms `kubectl` and `gke-gcloud-auth-plugin` credentials once via `/readyz`."""
    start = clock()
    cmd = ["kubectl", "get", "--raw", "/readyz", f"--request-timeout={timeout_sec}s"]
    _log_stderr("Pre-warming kubectl cluster authentication (/readyz)...")
    try:
        res = subprocess.run(
            cmd,
            check=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_sec + 5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        elapsed = round(clock() - start, 3)
        _log_stderr(
            f"Warning: kubectl pre-warm failed ({elapsed:.2f}s): {redact_secret_tokens(str(exc))}"
        )
        return {"status": "warning", "elapsed_sec": elapsed, "reason": type(exc).__name__}
    elapsed = round(clock() - start, 3)
    if res.returncode != 0:
        err = redact_secret_tokens((res.stderr or "").strip()[:300])
        _log_stderr(f"Warning: kubectl pre-warm rc={res.returncode} ({elapsed:.2f}s): {err}")
        return {"status": "warning", "elapsed_sec": elapsed, "exit_code": res.returncode}
    _log_stderr(f"kubectl pre-warm succeeded in {elapsed:.2f}s.")
    return {"status": "ok", "elapsed_sec": elapsed}


def spawn_port_forward_process(
    target: PortForwardTarget, log_path: Path
) -> subprocess.Popen[bytes]:
    """Spawns a detached `kubectl port-forward` daemon (`RUNNER_TRACKING_ID=""`, `setsid`)."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "kubectl",
        "port-forward",
        f"svc/{target.service}",
        f"{target.port}:{target.port}",
        "-n",
        target.namespace,
    ]
    with log_path.open("wb") as log_file:
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            env={**os.environ, "RUNNER_TRACKING_ID": ""},
            start_new_session=True,
            close_fds=True,
        )


@dataclass(frozen=True)
class RuntimeHooks:
    """Injectable OS/network boundaries for deterministic unit testing."""

    port_probe: Callable[[int], bool] = is_local_port_open
    spawner: Callable[[PortForwardTarget, Path], TunnelProcess] = spawn_port_forward_process
    prewarmer: Callable[[int], dict[str, Any]] = prewarm_cluster_connection
    clock: Callable[[], float] = time.monotonic
    sleeper: Callable[[float], None] = time.sleep


DEFAULT_HOOKS = RuntimeHooks()


def terminate_process(proc: TunnelProcess, grace_sec: float = 2.0) -> None:
    """Terminates and reaps a failed or timed-out `kubectl` child process."""
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=grace_sec)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=grace_sec)
        except (OSError, subprocess.TimeoutExpired):
            return
    except OSError:
        return


def await_tunnel_attempt(
    proc: TunnelProcess,
    target: PortForwardTarget,
    options: PortForwardOptions,
    hooks: RuntimeHooks = DEFAULT_HOOKS,
) -> AttemptOutcome:
    """Polls `127.0.0.1:<port>` and `proc.poll()` for one tunnel startup attempt."""
    start = hooks.clock()
    while True:
        if (rc := proc.poll()) is not None:
            return AttemptOutcome(False, round(hooks.clock() - start, 3), "process_exited", rc)
        if hooks.port_probe(target.port) and proc.poll() is None:
            return AttemptOutcome(True, round(hooks.clock() - start, 3))
        elapsed = hooks.clock() - start
        if elapsed >= options.timeout_sec:
            terminate_process(proc)
            return AttemptOutcome(
                False, round(hooks.clock() - start, 3), "readiness_timeout", proc.poll()
            )
        hooks.sleeper(min(options.poll_interval_sec, max(0.0, options.timeout_sec - elapsed)))


def _raise_port_forward_failure(
    target: PortForwardTarget,
    options: PortForwardOptions,
    outcome: AttemptOutcome,
    elapsed: float,
    log_path: Path,
) -> NoReturn:
    """Emits secret-safe diagnostics and raises `HandledError` after retries exhaust."""
    stderr_log = read_sanitized_kubectl_log(log_path)
    desc = (
        f"kubectl exited early with code {outcome.exit_code}"
        if outcome.failure_mode == "process_exited"
        else f"timed out after {options.timeout_sec:.1f}s while kubectl was still starting"
    )
    msg = (
        f"{target.label} port-forward (svc/{target.service} in '{target.namespace}' "
        f"-> 127.0.0.1:{target.port}) failed after {options.max_attempts} attempt(s) "
        f"({elapsed:.2f}s total; {desc})."
    )
    _log_stderr(f"::error::{msg}")
    if stderr_log:
        _log_stderr(f"kubectl diagnostic excerpt ({log_path}):\n{stderr_log}")
    raise HandledError(
        msg,
        f"Verify GKE credentials and that svc/{target.service} in '{target.namespace}' has ready endpoints.",
        details={
            **target.summary("failed", options.max_attempts, elapsed),
            "failure_mode": outcome.failure_mode,
            "exit_code": outcome.exit_code,
            "log_path": str(log_path),
            "kubectl_stderr": stderr_log,
        },
    )


def establish_port_forward(
    target: PortForwardTarget, options: PortForwardOptions, hooks: RuntimeHooks = DEFAULT_HOOKS
) -> dict[str, Any]:
    """Starts and verifies a detached `kubectl port-forward` with retries."""
    if hooks.port_probe(target.port):
        _log_stderr(f"{target.label} already listening on 127.0.0.1:{target.port}; skipping spawn.")
        return target.summary("already_listening", attempts=0, elapsed_sec=0.0)
    log_path = options.log_dir / f"pf-{target.port}.log"
    start = hooks.clock()
    outcome = AttemptOutcome(False, 0.0, "readiness_timeout")
    for attempt in range(1, options.max_attempts + 1):
        _log_stderr(
            f"Starting {target.label} on 127.0.0.1:{target.port} ({attempt}/{options.max_attempts})..."
        )
        proc = hooks.spawner(target, log_path)
        outcome = await_tunnel_attempt(proc, target, options, hooks)
        if outcome.ready:
            elapsed = round(hooks.clock() - start, 3)
            _log_stderr(
                f"{target.label} ready on 127.0.0.1:{target.port} (pid={proc.pid}, {elapsed:.2f}s)."
            )
            return target.summary("started", attempt, elapsed, pid=proc.pid)
        _log_stderr(
            f"Attempt {attempt}/{options.max_attempts} failed ({outcome.failure_mode}, rc={outcome.exit_code})."
        )
        if attempt < options.max_attempts and options.retry_backoff_sec > 0:
            hooks.sleeper(options.retry_backoff_sec)
    _raise_port_forward_failure(target, options, outcome, round(hooks.clock() - start, 3), log_path)


def resolve_targets(args: argparse.Namespace) -> list[PortForwardTarget]:
    """Builds the ordered list of port-forward targets from parsed CLI flags."""
    pairs = (
        (args.dashboard_grpc, DASHBOARD_GRPC_TARGET),
        (args.clickhouse_http, CLICKHOUSE_HTTP_TARGET),
    )
    if targets := [target for enabled, target in pairs if enabled]:
        return targets
    raise HandledError(
        "No port-forward targets requested.", "Pass --dashboard-grpc and/or --clickhouse-http."
    )


def build_options(args: argparse.Namespace) -> PortForwardOptions:
    """Validates numeric CLI flags and constructs `PortForwardOptions`."""
    if (
        args.timeout_sec <= 0
        or args.poll_interval_sec <= 0
        or args.max_attempts < 1
        or args.retry_backoff_sec < 0
        or args.prewarm_timeout_sec < 1
    ):
        raise HandledError(
            "Invalid timeout, retry, or pre-warm parameters.",
            "Pass positive timeout/poll, --max-attempts >= 1, --retry-backoff-sec >= 0, --prewarm-timeout-sec >= 1.",
        )
    return PortForwardOptions(
        args.timeout_sec,
        args.poll_interval_sec,
        args.max_attempts,
        args.retry_backoff_sec,
        not args.no_prewarm,
        args.prewarm_timeout_sec,
        Path(args.log_dir),
    )


def start_port_forwards(
    targets: Sequence[PortForwardTarget],
    options: PortForwardOptions,
    hooks: RuntimeHooks = DEFAULT_HOOKS,
) -> dict[str, Any]:
    """Pre-warms cluster auth when needed and starts all requested tunnels."""
    needs_spawn = any(not hooks.port_probe(t.port) for t in targets)
    prewarm = (
        hooks.prewarmer(options.prewarm_timeout_sec)
        if options.prewarm and needs_spawn
        else {"status": "skipped"}
    )
    return {
        "prewarm": prewarm,
        "tunnels": [establish_port_forward(t, options, hooks) for t in targets],
    }


def build_parser() -> argparse.ArgumentParser:
    """Builds the CLI argument parser for `start_port_forwards.py`."""
    parser = argparse.ArgumentParser(
        description="Start detached kubectl port-forwards for nightly E2E."
    )
    parser.add_argument(
        "--dashboard-grpc", action="store_true", help="Forward Dashboard Service gRPC (50051)."
    )
    parser.add_argument(
        "--clickhouse-http", action="store_true", help="Forward ClickHouse HTTP (8123)."
    )
    parser.add_argument("--timeout-sec", type=float, default=60.0)
    parser.add_argument("--poll-interval-sec", type=float, default=0.5)
    parser.add_argument("--max-attempts", type=int, default=3)
    parser.add_argument("--retry-backoff-sec", type=float, default=1.0)
    parser.add_argument("--prewarm-timeout-sec", type=int, default=30)
    parser.add_argument(
        "--no-prewarm", action="store_true", help="Skip one-shot kubectl /readyz pre-warm."
    )
    parser.add_argument("--log-dir", default="/tmp", help="Directory for pf-<port>.log files.")
    return parser


def main() -> None:
    """Entrypoint running `start_port_forwards` without unnecessary venv bootstrap."""
    os.environ.setdefault("XMC_BYPASS_VENV", "1")
    run_tool(
        build_parser(),
        lambda args: start_port_forwards(resolve_targets(args), build_options(args)),
    )


if __name__ == "__main__":
    main()
