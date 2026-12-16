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

Every request goes through an opener that refuses redirects and non-HTTP(S) URLs and reads at most
MAX_RESPONSE_BYTES, and failures are printed without URLs, headers or tokens.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from typing import IO, Any, NoReturn

# The metric that the study optimizes.
REWARD_METRIC = "reward"
# The number of steps over which the trainer reports its reward; the last step holds the final value.
TRAINER_STEPS = 3
# The largest response body read from any service; larger bodies fail the step.
MAX_RESPONSE_BYTES = 1 << 20

_METADATA_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
)
_GCS_UPLOAD_URL = (
    "https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o?uploadType=media&name={name}"
)
_GCS_DOWNLOAD_URL = "https://storage.googleapis.com/storage/v1/b/{bucket}/o/{name}?alt=media"
_TIMEOUT_SECONDS = 30
# Cloud Storage bucket names: 3 to 63 lowercase letters, digits, dots, dashes and underscores,
# starting and ending with a letter or digit.
_BUCKET_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]")
# Characters allowed in an access token sent as an HTTP header value.
_TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]+")

# Opener sends a request and returns the response body.
Opener = Callable[[urllib.request.Request], bytes]


class ChainStepError(RuntimeError):
    """A failure whose message is safe to print: it holds no URL, header or token."""


class CheckpointError(ChainStepError):
    """Raised when the checkpoint is missing or does not match its hash."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Turns every redirect into a ChainStepError instead of following it."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> NoReturn:
        del req, fp, msg, headers, newurl
        raise ChainStepError(f"refusing to follow an HTTP {code} redirect")


_OPENER = urllib.request.build_opener(_NoRedirect)


def check_http_url(url: str) -> str:
    """Returns url, raising ChainStepError unless it is an http or https URL with a host."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ChainStepError("only http and https URLs with a host are allowed")
    return url


def check_bucket(bucket: str) -> str:
    """Returns bucket, raising ChainStepError unless it is a valid Cloud Storage bucket name."""
    if not _BUCKET_NAME.fullmatch(bucket or ""):
        raise ChainStepError("CHECKPOINT_BUCKET is not a valid Cloud Storage bucket name")
    return bucket


def urlopen_body(request: urllib.request.Request) -> bytes:
    """Sends request without following redirects and returns at most MAX_RESPONSE_BYTES of body."""
    check_http_url(request.full_url)
    with _OPENER.open(request, timeout=_TIMEOUT_SECONDS) as response:
        return read_capped(response)


def read_capped(response: Any) -> bytes:
    """Reads a response body, raising ChainStepError when it exceeds MAX_RESPONSE_BYTES."""
    body = response.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        raise ChainStepError(f"response body exceeds {MAX_RESPONSE_BYTES} bytes")
    return body


def parse_flags(args: Sequence[str]) -> dict[str, str]:
    """Parses `--name=value` arguments into a dict, ignoring anything else."""
    flags: dict[str, str] = {}
    for arg in args:
        if arg.startswith("--") and "=" in arg:
            name, value = arg[2:].split("=", 1)
            flags[name] = value
    return flags


def finite_flag(flags: Mapping[str, str], name: str) -> float:
    """Returns flag name as a finite float."""
    try:
        value = float(flags[name])
    except (KeyError, ValueError) as err:
        raise ChainStepError(f"flag --{name} is missing or not a number") from err
    if not math.isfinite(value):
        raise ChainStepError(f"flag --{name} must be finite")
    return value


def compute_reward(lr: float, temperature: float, max_len: float) -> float:
    """Returns a deterministic reward peaking at lr=1e-4 and temperature=0.8."""
    if lr <= 0:
        raise ChainStepError("learning rate must be positive")
    reward = 1.0 - (math.log10(lr) + 4.0) ** 2 / 4.0 - (temperature - 0.8) ** 2 + max_len / 4096.0
    if not math.isfinite(reward):
        raise ChainStepError("reward is not finite")
    return reward


def trial_identity(env: Mapping[str, str]) -> dict[str, int]:
    """Returns the experiment, work unit and execution IDs that XMC injects into every container."""
    try:
        return {
            "xid": int(env["XMC_EXPERIMENT_ID"]),
            "work_unit_id": int(env["XMC_WORK_UNIT_ID"]),
            "execution_id": int(env["XMC_EXECUTION_ID"]),
        }
    except (KeyError, ValueError) as err:
        raise ChainStepError(
            "XMC_EXPERIMENT_ID, XMC_WORK_UNIT_ID and XMC_EXECUTION_ID must be integers"
        ) from err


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
    return hashlib.sha256(
        json.dumps(content, sort_keys=True, allow_nan=False).encode("utf-8")
    ).hexdigest()


def verify_checkpoint(raw: bytes, identity: Mapping[str, int]) -> dict[str, Any]:
    """Parses a checkpoint and checks its types, its hash, and that it belongs to this execution."""
    try:
        checkpoint = json.loads(raw)
    except ValueError as err:
        raise CheckpointError("checkpoint is not valid JSON") from err
    if not isinstance(checkpoint, dict):
        raise CheckpointError("checkpoint is not a JSON object")
    content, digest = checkpoint.get("content"), checkpoint.get("sha256")
    if not isinstance(content, dict) or not isinstance(digest, str):
        raise CheckpointError("checkpoint must hold a content object and a sha256 string")
    if content_hash(content) != digest:
        raise CheckpointError("checkpoint hash does not match its content")
    if content.get("trial") != dict(identity):
        raise CheckpointError("checkpoint belongs to another trial execution")
    return checkpoint


def access_token(opener: Opener) -> str:
    """Returns an OAuth access token from the GKE metadata server (Workload Identity)."""
    request = urllib.request.Request(_METADATA_TOKEN_URL, headers={"Metadata-Flavor": "Google"})
    try:
        token = json.loads(opener(request)).get("access_token")
    except (ValueError, AttributeError) as err:
        raise ChainStepError("metadata server returned an invalid token response") from err
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        raise ChainStepError("metadata server returned an invalid access token")
    return token


def _gcs_url(template: str, bucket: str, name: str) -> str:
    """Formats a Cloud Storage JSON API URL with the bucket and object name percent-encoded."""
    return template.format(
        bucket=urllib.parse.quote(check_bucket(bucket), safe=""),
        name=urllib.parse.quote(name, safe=""),
    )


def write_object(bucket: str, name: str, data: bytes, token: str, opener: Opener) -> None:
    """Uploads data to gs://bucket/name."""
    request = urllib.request.Request(
        _gcs_url(_GCS_UPLOAD_URL, bucket, name),
        data=data,
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    opener(request)


def read_object(bucket: str, name: str, token: str, opener: Opener) -> bytes:
    """Downloads gs://bucket/name, raising CheckpointError when it does not exist."""
    request = urllib.request.Request(
        _gcs_url(_GCS_DOWNLOAD_URL, bucket, name), headers={"Authorization": f"Bearer {token}"}
    )
    try:
        return opener(request)
    except urllib.error.HTTPError as err:
        if err.code == 404:
            raise CheckpointError(f"checkpoint {name} does not exist") from err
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
        check_http_url(gateway_url),
        data=json.dumps(rows, allow_nan=False).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    opener(request)


def _require_env(env: Mapping[str, str], name: str) -> str:
    """Returns environment variable name, raising ChainStepError when it is unset."""
    value = env.get(name, "")
    if not value:
        raise ChainStepError(f"{name} is not set")
    return value


def run_sft(flags: Mapping[str, str], env: Mapping[str, str], opener: Opener) -> None:
    """Writes the checkpoint of this trial execution."""
    identity = trial_identity(env)
    bucket = check_bucket(_require_env(env, "CHECKPOINT_BUCKET"))
    checkpoint = build_checkpoint(identity, flags)
    name = checkpoint_object(identity)
    data = json.dumps(checkpoint, allow_nan=False).encode("utf-8")
    write_object(bucket, name, data, access_token(opener), opener)
    print(f"sft wrote gs://{bucket}/{name} sha256={checkpoint['sha256']}")


def load_checkpoint(step: str, env: Mapping[str, str], opener: Opener) -> dict[str, Any]:
    """Reads and verifies the checkpoint of this trial execution, logging its content."""
    identity = trial_identity(env)
    bucket = check_bucket(_require_env(env, "CHECKPOINT_BUCKET"))
    name = checkpoint_object(identity)
    checkpoint = verify_checkpoint(
        read_object(bucket, name, access_token(opener), opener), identity
    )
    print(
        f"{step} read gs://{bucket}/{name} sha256={checkpoint['sha256']} content={checkpoint['content']}"
    )
    return checkpoint


def run_trainer(
    flags: Mapping[str, str], env: Mapping[str, str], opener: Opener, now_us: int
) -> float:
    """Reads the checkpoint, then computes and reports the reward of the trial parameters."""
    gateway_url = check_http_url(_require_env(env, "XMC_GATEWAY_URL"))
    load_checkpoint("trainer", env, opener)
    reward = compute_reward(
        finite_flag(flags, "learning_rate"),
        finite_flag(flags, "temperature"),
        finite_flag(flags, "max_response_length"),
    )
    rows = reward_rows(trial_identity(env), env.get("XMC_JOB_NAME", "trainer"), reward, now_us)
    report_metrics(gateway_url, rows, opener)
    print(f"trainer flags={dict(flags)} reported {REWARD_METRIC}={reward:.6f}")
    return reward


def run_rollout(flags: Mapping[str, str], env: Mapping[str, str], opener: Opener) -> None:
    """Reads the checkpoint and logs the rollout flags."""
    load_checkpoint("rollout", env, opener)
    print(f"rollout flags={dict(flags)}")


def describe_error(err: BaseException) -> str:
    """Returns a description of err that holds no URL, header or token."""
    if isinstance(err, ChainStepError):
        return f"{type(err).__name__}: {err}"
    if isinstance(err, urllib.error.HTTPError):
        return f"HTTPError: status {err.code}"
    return type(err).__name__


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
    except (
        ChainStepError,
        http.client.HTTPException,
        OSError,
        OverflowError,
        TypeError,
        ValueError,
    ) as err:
        # urllib.error.URLError and TimeoutError are OSErrors.
        print(f"{step} failed: {describe_error(err)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    # Under `python3 -c`, sys.argv[0] is "-c" and the step name follows.
    sys.exit(main(sys.argv[1:], os.environ))
