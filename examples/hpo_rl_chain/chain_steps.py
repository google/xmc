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

"""The three steps of an HPO RL chain trial, using only the Python standard library.

The launcher passes this file's source to `python3 -c` on a public `python` image, so it must stay
a single self-contained module. Usage: `python3 -c "<source>" <sft|trainer|rollout> [--flag=value]`.

- `sft` writes a per-trial "checkpoint" JSON to Cloud Storage.
- `trainer` reads the checkpoint, computes a deterministic reward from its trial parameters, and
  reports it as the `reward` metric to the XMC ingestion gateway.
- `rollout` reads the checkpoint.

Each work unit execution gets its own checkpoint object, keyed by the experiment, work unit and
execution IDs that XMC injects. A missing or corrupt checkpoint fails the job.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from typing import Any

# The metric that the study optimizes.
REWARD_METRIC = "reward"
# The number of steps over which the trainer reports its reward; the last step holds the final value.
TRAINER_STEPS = 3

_METADATA_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
)
_GCS_UPLOAD_URL = (
    "https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o?uploadType=media&name={name}"
)
_GCS_DOWNLOAD_URL = "https://storage.googleapis.com/storage/v1/b/{bucket}/o/{name}?alt=media"
_TIMEOUT_SECONDS = 30

# Opener sends a request and returns the response body.
Opener = Callable[[urllib.request.Request], bytes]


class CheckpointError(RuntimeError):
    """Raised when the checkpoint is missing or does not match its hash."""


def urlopen_body(request: urllib.request.Request) -> bytes:
    """Sends request and returns the response body."""
    with urllib.request.urlopen(request, timeout=_TIMEOUT_SECONDS) as response:
        return response.read()


def parse_flags(args: Sequence[str]) -> dict[str, str]:
    """Parses `--name=value` arguments into a dict, ignoring anything else."""
    flags: dict[str, str] = {}
    for arg in args:
        if arg.startswith("--") and "=" in arg:
            name, value = arg[2:].split("=", 1)
            flags[name] = value
    return flags


def compute_reward(lr: float, temperature: float, max_len: float) -> float:
    """Returns a deterministic reward peaking at lr=1e-4 and temperature=0.8."""
    return 1.0 - (math.log10(lr) + 4.0) ** 2 / 4.0 - (temperature - 0.8) ** 2 + max_len / 4096.0


def trial_identity(env: Mapping[str, str]) -> dict[str, int]:
    """Returns the experiment, work unit and execution IDs that XMC injects into every container."""
    try:
        return {
            "xid": int(env["XMC_EXPERIMENT_ID"]),
            "work_unit_id": int(env["XMC_WORK_UNIT_ID"]),
            "execution_id": int(env["XMC_EXECUTION_ID"]),
        }
    except (KeyError, ValueError) as err:
        raise RuntimeError(f"missing or invalid XMC identity environment variable: {err}") from err


def checkpoint_object(identity: Mapping[str, int]) -> str:
    """Returns the Cloud Storage object name of the checkpoint of one trial execution."""
    return (
        f"hpo-rl-chain/{identity['xid']}/{identity['work_unit_id']}/"
        f"{identity['execution_id']}/checkpoint.json"
    )


def build_checkpoint(identity: Mapping[str, int], flags: Mapping[str, str]) -> dict[str, Any]:
    """Returns the checkpoint that sft writes, with a SHA-256 of its content."""
    content = {"producer": "sft", "trial": dict(identity), "sft_flags": dict(flags)}
    return {"content": content, "sha256": content_hash(content)}


def content_hash(content: Mapping[str, Any]) -> str:
    """Returns the SHA-256 of the canonical JSON encoding of content."""
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode("utf-8")).hexdigest()


def verify_checkpoint(raw: bytes, identity: Mapping[str, int]) -> dict[str, Any]:
    """Parses a checkpoint and checks its hash and that it belongs to this trial execution."""
    try:
        checkpoint = json.loads(raw)
        content, digest = checkpoint["content"], checkpoint["sha256"]
    except (ValueError, KeyError, TypeError) as err:
        raise CheckpointError(f"checkpoint is not valid: {err}") from err
    if content_hash(content) != digest:
        raise CheckpointError("checkpoint hash does not match its content")
    if content.get("trial") != dict(identity):
        raise CheckpointError(f"checkpoint belongs to {content.get('trial')}, not {dict(identity)}")
    return checkpoint


def access_token(opener: Opener) -> str:
    """Returns an OAuth access token from the GKE metadata server (Workload Identity)."""
    request = urllib.request.Request(_METADATA_TOKEN_URL, headers={"Metadata-Flavor": "Google"})
    return json.loads(opener(request))["access_token"]


def write_object(bucket: str, name: str, data: bytes, token: str, opener: Opener) -> None:
    """Uploads data to gs://bucket/name."""
    url = _GCS_UPLOAD_URL.format(bucket=bucket, name=urllib.parse.quote(name, safe=""))
    request = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    opener(request)


def read_object(bucket: str, name: str, token: str, opener: Opener) -> bytes:
    """Downloads gs://bucket/name, raising CheckpointError when it does not exist."""
    url = _GCS_DOWNLOAD_URL.format(bucket=bucket, name=urllib.parse.quote(name, safe=""))
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        return opener(request)
    except urllib.error.HTTPError as err:
        if err.code == 404:
            raise CheckpointError(f"checkpoint gs://{bucket}/{name} does not exist") from err
        raise


def reward_rows(
    identity: Mapping[str, int], job_name: str, reward: float, now_us: int
) -> list[dict[str, Any]]:
    """Returns the metric rows that ramp up to reward over TRAINER_STEPS steps."""
    return [
        {
            "xid": identity["xid"],
            "workUnitId": identity["work_unit_id"],
            "executionId": identity["execution_id"],
            "jobName": job_name,
            "replicaId": "0",
            "metricName": REWARD_METRIC,
            "metricValue": reward * step / TRAINER_STEPS,
            "step": step,
            "timestamp": now_us + step,
        }
        for step in range(1, TRAINER_STEPS + 1)
    ]


def report_metrics(gateway_url: str, rows: list[dict[str, Any]], opener: Opener) -> None:
    """Posts metric rows to the XMC ingestion gateway."""
    request = urllib.request.Request(
        gateway_url,
        data=json.dumps(rows).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    opener(request)


def run_sft(flags: Mapping[str, str], env: Mapping[str, str], opener: Opener) -> None:
    """Writes the checkpoint of this trial execution."""
    identity = trial_identity(env)
    checkpoint = build_checkpoint(identity, flags)
    name = checkpoint_object(identity)
    write_object(
        env["CHECKPOINT_BUCKET"],
        name,
        json.dumps(checkpoint).encode("utf-8"),
        access_token(opener),
        opener,
    )
    print(f"sft wrote gs://{env['CHECKPOINT_BUCKET']}/{name} sha256={checkpoint['sha256']}")


def load_checkpoint(step: str, env: Mapping[str, str], opener: Opener) -> dict[str, Any]:
    """Reads and verifies the checkpoint of this trial execution, logging its content."""
    identity = trial_identity(env)
    name = checkpoint_object(identity)
    raw = read_object(env["CHECKPOINT_BUCKET"], name, access_token(opener), opener)
    checkpoint = verify_checkpoint(raw, identity)
    print(
        f"{step} read gs://{env['CHECKPOINT_BUCKET']}/{name} sha256={checkpoint['sha256']} content={checkpoint['content']}"
    )
    return checkpoint


def run_trainer(
    flags: Mapping[str, str], env: Mapping[str, str], opener: Opener, now_us: int
) -> float:
    """Reads the checkpoint, then computes and reports the reward of the trial parameters."""
    load_checkpoint("trainer", env, opener)
    reward = compute_reward(
        float(flags["learning_rate"]),
        float(flags["temperature"]),
        float(flags["max_response_length"]),
    )
    rows = reward_rows(trial_identity(env), env.get("XMC_JOB_NAME", "trainer"), reward, now_us)
    report_metrics(env["XMC_GATEWAY_URL"], rows, opener)
    print(f"trainer flags={dict(flags)} reported {REWARD_METRIC}={reward:.6f}")
    return reward


def run_rollout(flags: Mapping[str, str], env: Mapping[str, str], opener: Opener) -> None:
    """Reads the checkpoint and logs the rollout flags."""
    load_checkpoint("rollout", env, opener)
    print(f"rollout flags={dict(flags)}")


def main(argv: Sequence[str], env: Mapping[str, str], opener: Opener = urlopen_body) -> int:
    """Runs the step named by argv[0] and returns the process exit code."""
    if not argv:
        print("usage: <sft|trainer|rollout> [--flag=value ...]", file=sys.stderr)
        return 2
    step, flags = argv[0], parse_flags(argv[1:])
    try:
        if step == "sft":
            run_sft(flags, env, opener)
        elif step == "trainer":
            run_trainer(flags, env, opener, time.time_ns() // 1000)
        elif step == "rollout":
            run_rollout(flags, env, opener)
        else:
            print(f"unknown step {step!r}", file=sys.stderr)
            return 2
    except (CheckpointError, RuntimeError, KeyError, ValueError, urllib.error.URLError) as err:
        print(f"{step} failed: {err!r}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    # Under `python3 -c`, sys.argv[0] is "-c" and the step name follows.
    sys.exit(main(sys.argv[1:], os.environ))
