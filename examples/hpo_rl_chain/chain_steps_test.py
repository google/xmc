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

"""Unit tests for the HPO RL chain trial steps."""

from __future__ import annotations

import io
import json
import math
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from email.message import Message

import chain_steps

_ENV = {
    "XMC_EXPERIMENT_ID": "42",
    "XMC_WORK_UNIT_ID": "3",
    "XMC_EXECUTION_ID": "1",
    "XMC_JOB_NAME": "trainer",
    "CHECKPOINT_BUCKET": "ckpt-bucket",
    "XMC_GATEWAY_URL": "http://gateway:8080/api/v1/metrics",
}
_OBJECT = "hpo-rl-chain/42/3/1/checkpoint.json"


def http_error(request: urllib.request.Request, code: int) -> urllib.error.HTTPError:
    """Returns the HTTPError that a server answering request with code raises."""
    return urllib.error.HTTPError(request.full_url, code, "error", Message(), None)


def body(request: urllib.request.Request) -> bytes:
    """Returns the bytes body of request."""
    if not isinstance(request.data, bytes):
        raise AssertionError(f"request to {request.full_url} has no bytes body")
    return request.data


class FakeCloud:
    """Serves the metadata server, Cloud Storage and the ingestion gateway from memory."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.metrics: list[dict] = []
        self.requests: list[urllib.request.Request] = []

    def open(self, request: urllib.request.Request) -> bytes:
        """Answers request like the real service at its URL."""
        self.requests.append(request)
        url = urllib.parse.urlparse(request.full_url)
        if url.hostname == "metadata.google.internal":
            return json.dumps({"access_token": "tok"}).encode()
        if url.path.startswith("/upload/storage/v1/b/"):
            name = urllib.parse.parse_qs(url.query)["name"][0]
            self.objects[name] = body(request)
            return b"{}"
        if url.path.startswith("/storage/v1/b/"):
            name = urllib.parse.unquote(url.path.split("/o/", 1)[1])
            if name not in self.objects:
                raise http_error(request, 404)
            return self.objects[name]
        if url.hostname == "gateway":
            self.metrics.extend(json.loads(body(request)))
            return b"{}"
        raise AssertionError(f"unexpected request to {request.full_url}")


def run(argv: list[str], cloud: FakeCloud, env: dict[str, str] = _ENV) -> int:
    """Runs chain_steps.main with captured output."""
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        return chain_steps.main(argv, env, cloud.open)


class ChainStepsTest(unittest.TestCase):
    """Tests for the sft, trainer and rollout steps."""

    def test_compute_reward_peaks_at_the_optimum(self) -> None:
        self.assertAlmostEqual(chain_steps.compute_reward(1e-4, 0.8, 0), 1.0)
        self.assertAlmostEqual(chain_steps.compute_reward(1e-4, 0.8, 2048), 1.5)
        self.assertAlmostEqual(
            chain_steps.compute_reward(1e-3, 1.2, 1024), 1.0 - 0.25 - 0.16 + 0.25
        )

    def test_parse_flags(self) -> None:
        self.assertEqual(
            chain_steps.parse_flags(["--a=1", "--b=x=y", "positional", "--novalue"]),
            {"a": "1", "b": "x=y"},
        )

    def test_chain_hands_off_the_checkpoint_and_reports_the_reward(self) -> None:
        cloud = FakeCloud()
        self.assertEqual(run(["sft", "--max_len=1024"], cloud), 0)
        self.assertIn(_OBJECT, cloud.objects)
        trainer_args = [
            "trainer",
            "--learning_rate=0.0001",
            "--temperature=0.8",
            "--max_response_length=2048",
        ]
        self.assertEqual(run(trainer_args, cloud), 0)
        self.assertEqual(run(["rollout", "--max_model_len=2048", "--temperature=0.8"], cloud), 0)

        self.assertEqual(len(cloud.metrics), chain_steps.TRAINER_STEPS)
        last = cloud.metrics[-1]
        self.assertEqual(
            {
                k: last[k]
                for k in ("xid", "workUnitId", "executionId", "jobName", "metricName", "step")
            },
            {
                "xid": 42,
                "workUnitId": 3,
                "executionId": 1,
                "jobName": "trainer",
                "metricName": "reward",
                "step": 3,
            },
        )
        self.assertAlmostEqual(last["metricValue"], 1.5)
        auth = [
            r.get_header("Authorization")
            for r in cloud.requests
            if r.host == "storage.googleapis.com"
        ]
        self.assertEqual(auth, ["Bearer tok"] * 3)

    def test_missing_checkpoint_fails_trainer_and_rollout(self) -> None:
        cloud = FakeCloud()
        self.assertEqual(
            run(
                [
                    "trainer",
                    "--learning_rate=0.0001",
                    "--temperature=0.8",
                    "--max_response_length=512",
                ],
                cloud,
            ),
            1,
        )
        self.assertEqual(run(["rollout"], cloud), 1)
        self.assertEqual(cloud.metrics, [])

    def test_tampered_checkpoint_fails(self) -> None:
        cloud = FakeCloud()
        self.assertEqual(run(["sft"], cloud), 0)
        checkpoint = json.loads(cloud.objects[_OBJECT])
        checkpoint["content"]["producer"] = "someone-else"
        cloud.objects[_OBJECT] = json.dumps(checkpoint).encode()
        self.assertEqual(run(["rollout"], cloud), 1)

    def test_checkpoint_of_another_execution_fails(self) -> None:
        identity = {"xid": 42, "work_unit_id": 3, "execution_id": 1}
        raw = json.dumps(chain_steps.build_checkpoint({**identity, "execution_id": 2}, {})).encode()
        with self.assertRaises(chain_steps.CheckpointError):
            chain_steps.verify_checkpoint(raw, identity)
        with self.assertRaises(chain_steps.CheckpointError):
            chain_steps.verify_checkpoint(b"not json", identity)

    def test_storage_errors_other_than_missing_propagate(self) -> None:
        def forbidden(request: urllib.request.Request) -> bytes:
            raise http_error(request, 403)

        with self.assertRaises(urllib.error.HTTPError):
            chain_steps.read_object("b", "o", "tok", forbidden)

    def test_missing_identity_or_config_fails(self) -> None:
        cloud = FakeCloud()
        self.assertEqual(
            run(["sft"], cloud, {k: v for k, v in _ENV.items() if k != "XMC_WORK_UNIT_ID"}), 1
        )
        self.assertEqual(
            run(["sft"], cloud, {k: v for k, v in _ENV.items() if k != "CHECKPOINT_BUCKET"}), 1
        )

    def test_usage_errors(self) -> None:
        self.assertEqual(run([], FakeCloud()), 2)
        self.assertEqual(run(["evaluate"], FakeCloud()), 2)

    def test_reward_rows_ramp_to_the_reward(self) -> None:
        rows = chain_steps.reward_rows(
            {"xid": 1, "work_unit_id": 2, "execution_id": 3}, "trainer", 0.9, 1000
        )
        self.assertEqual([r["step"] for r in rows], [1, 2, 3])
        self.assertTrue(math.isclose(rows[-1]["metricValue"], 0.9))
        self.assertEqual([r["timestamp"] for r in rows], [1001, 1002, 1003])


if __name__ == "__main__":
    unittest.main()
