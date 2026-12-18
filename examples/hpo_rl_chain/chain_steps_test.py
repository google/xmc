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

import http.server
import io
import json
import math
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from email.message import Message

import chain_steps

_TOKEN = "secret-token-123"
_ENV = {
    "XMC_EXPERIMENT_ID": "42",
    "XMC_WORK_UNIT_ID": "3",
    "XMC_EXECUTION_ID": "1",
    "XMC_JOB_NAME": "trainer",
    "CHECKPOINT_BUCKET": "ckpt-bucket",
    "XMC_GATEWAY_URL": "http://gateway:8080/api/v1/metrics",
}
_OBJECT = "hpo-rl-chain/42/3/1/checkpoint.json"
_TRAINER = ["trainer", "--learning_rate=0.0001", "--temperature=0.8", "--max_response_length=2048"]


def http_error(request: urllib.request.Request, code: int) -> urllib.error.HTTPError:
    """Returns the HTTPError that a server answering request with code raises."""
    return urllib.error.HTTPError(request.full_url, code, "error", Message(), None)


def body(request: urllib.request.Request) -> bytes:
    """Returns the bytes body of request."""
    if not isinstance(request.data, bytes):
        raise AssertionError(f"request to {request.full_url} has no bytes body")
    return request.data


class FakeCloud:
    """Serves the metadata server, Cloud Storage and the ingestion gateway from memory.

    It checks each request the way the real service would and records it.
    """

    def __init__(self, token_response: bytes | None = None, gateway_status: int = 200) -> None:
        self.objects: dict[str, bytes] = {}
        self.metrics: list[dict] = []
        self.requests: list[urllib.request.Request] = []
        self.token_response = token_response or json.dumps({"access_token": _TOKEN}).encode()
        self.gateway_status = gateway_status

    def open(self, request: urllib.request.Request) -> bytes:
        """Answers request like the real service at its URL."""
        self.requests.append(request)
        url = urllib.parse.urlparse(request.full_url)
        if url.hostname == "metadata.google.internal":
            assert request.get_header("Metadata-flavor") == "Google", (
                "missing Metadata-Flavor header"
            )
            return self.token_response
        if url.hostname == "storage.googleapis.com":
            assert request.get_header("Authorization") == f"Bearer {_TOKEN}", "missing bearer token"
            return self._storage(request, url)
        if url.hostname == "gateway":
            assert (url.path, request.get_method()) == ("/api/v1/metrics", "POST"), (
                "unexpected gateway call"
            )
            assert request.get_header("Content-type") == "application/json", (
                "gateway body is not JSON"
            )
            if self.gateway_status != 200:
                raise http_error(request, self.gateway_status)
            self.metrics.extend(json.loads(body(request)))
            return b"{}"
        raise AssertionError(f"unexpected request to {request.full_url}")

    def _storage(self, request: urllib.request.Request, url: urllib.parse.ParseResult) -> bytes:
        query = urllib.parse.parse_qs(url.query)
        if url.path == "/upload/storage/v1/b/ckpt-bucket/o":
            assert query["uploadType"] == ["media"], "upload is not uploadType=media"
            assert request.get_method() == "POST", "upload is not a POST"
            self.objects[query["name"][0]] = body(request)
            return b"{}"
        prefix = "/storage/v1/b/ckpt-bucket/o/"
        assert url.path.startswith(prefix), "unexpected storage path"
        assert query["alt"] == ["media"], "download is not alt=media"
        name = urllib.parse.unquote(url.path[len(prefix) :])
        if name not in self.objects:
            raise http_error(request, 404)
        return self.objects[name]


def run(
    argv: list[str], cloud: FakeCloud, env: dict[str, str] | None = None
) -> tuple[int, str, str]:
    """Runs chain_steps.main and returns its exit code, stdout and stderr."""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = chain_steps.main(argv, _ENV if env is None else env, cloud.open)
    return code, out.getvalue(), err.getvalue()


def env_with(**changes: str | None) -> dict[str, str]:
    """Returns _ENV with changes applied; None removes a variable."""
    env = dict(_ENV)
    for key, value in changes.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


class ChainStepsTest(unittest.TestCase):
    """Tests for the sft, trainer and rollout steps."""

    def test_compute_reward_peaks_at_the_optimum(self) -> None:
        self.assertAlmostEqual(chain_steps.compute_reward(1e-4, 0.8, 0), 1.0)
        self.assertAlmostEqual(chain_steps.compute_reward(1e-4, 0.8, 2048), 1.5)
        self.assertAlmostEqual(
            chain_steps.compute_reward(1e-3, 1.2, 1024), 1.0 - 0.25 - 0.16 + 0.25
        )
        with self.assertRaises(chain_steps.ChainStepError):
            chain_steps.compute_reward(0, 0.8, 512)

    def test_parse_flags(self) -> None:
        self.assertEqual(
            chain_steps.parse_flags(["--a=1", "--b=x=y", "positional", "--novalue"]),
            {"a": "1", "b": "x=y"},
        )

    def test_chain_hands_off_the_checkpoint_and_reports_the_reward(self) -> None:
        cloud = FakeCloud()
        self.assertEqual(run(["sft", "--max_len=1024"], cloud)[0], 0)
        self.assertIn(_OBJECT, cloud.objects)
        code, out, _ = run(_TRAINER, cloud)
        self.assertEqual(code, 0)
        self.assertIn("reported reward=1.500000", out)
        code, out, _ = run(["rollout", "--max_model_len=2048", "--temperature=0.8"], cloud)
        self.assertEqual(code, 0)
        self.assertIn(f"rollout read gs://ckpt-bucket/{_OBJECT}", out)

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

    def test_missing_checkpoint_fails_trainer_and_rollout(self) -> None:
        cloud = FakeCloud()
        code, _, err = run(_TRAINER, cloud)
        self.assertEqual(code, 1)
        self.assertIn(f"CheckpointError: checkpoint {_OBJECT} does not exist", err)
        self.assertEqual(run(["rollout"], cloud)[0], 1)
        self.assertEqual(cloud.metrics, [])

    def test_tampered_checkpoint_fails(self) -> None:
        cloud = FakeCloud()
        self.assertEqual(run(["sft"], cloud)[0], 0)
        checkpoint = json.loads(cloud.objects[_OBJECT])
        checkpoint["content"]["producer"] = "someone-else"
        cloud.objects[_OBJECT] = json.dumps(checkpoint).encode()
        code, _, err = run(["rollout"], cloud)
        self.assertEqual(code, 1)
        self.assertIn("checkpoint hash does not match its content", err)

    def test_checkpoint_of_another_execution_fails(self) -> None:
        identity = {"xid": 42, "work_unit_id": 3, "execution_id": 1}
        raw = json.dumps(chain_steps.build_checkpoint({**identity, "execution_id": 2}, {})).encode()
        with self.assertRaisesRegex(chain_steps.CheckpointError, "another trial execution"):
            chain_steps.verify_checkpoint(raw, identity)

    def test_malformed_checkpoint_fails(self) -> None:
        identity = {"xid": 42, "work_unit_id": 3, "execution_id": 1}
        for raw in (
            b"not json",
            b"[]",
            b'{"content": [], "sha256": "x"}',
            b'{"content": {}, "sha256": 1}',
        ):
            with self.subTest(raw=raw), self.assertRaises(chain_steps.CheckpointError):
                chain_steps.verify_checkpoint(raw, identity)

    def test_storage_errors_other_than_missing_propagate(self) -> None:
        def forbidden(request: urllib.request.Request) -> bytes:
            raise http_error(request, 403)

        with self.assertRaises(urllib.error.HTTPError):
            chain_steps.read_object("ckpt-bucket", "o", _TOKEN, forbidden)

    def test_failures_never_print_the_token_or_urls(self) -> None:
        cloud = FakeCloud(gateway_status=500)
        self.assertEqual(run(["sft"], cloud)[0], 0)
        code, _, err = run(_TRAINER, cloud)
        self.assertEqual(code, 1)
        self.assertIn("trainer failed: HTTPError: status 500", err)
        self.assertNotIn(_TOKEN, err)
        self.assertNotIn("http", err.replace("HTTPError", ""))

    def test_invalid_token_response_fails(self) -> None:
        for response in (
            b"[]",
            b"not json",
            b'{"access_token": ""}',
            b'{"access_token": "a\\r\\nX-Evil: 1"}',
        ):
            with self.subTest(response=response):
                code, _, err = run(["sft"], FakeCloud(token_response=response))
                self.assertEqual(code, 1)
                self.assertIn("ChainStepError: metadata server returned an invalid", err)

    def test_non_finite_or_missing_flags_fail(self) -> None:
        cloud = FakeCloud()
        self.assertEqual(run(["sft"], cloud)[0], 0)
        for args, message in (
            (
                [
                    "trainer",
                    "--learning_rate=nan",
                    "--temperature=0.8",
                    "--max_response_length=512",
                ],
                "--learning_rate must be finite",
            ),
            (
                [
                    "trainer",
                    "--learning_rate=1e-4",
                    "--temperature=inf",
                    "--max_response_length=512",
                ],
                "--temperature must be finite",
            ),
            (
                ["trainer", "--learning_rate=1e-4", "--temperature=0.8"],
                "--max_response_length is missing",
            ),
        ):
            with self.subTest(args=args):
                code, _, err = run(args, cloud)
                self.assertEqual(code, 1)
                self.assertIn(message, err)
        self.assertEqual(cloud.metrics, [])

    def test_invalid_bucket_is_rejected(self) -> None:
        for bucket in (
            "bad/bucket",
            "a",
            "Upper",
            "bucket?x",
            "bucket#x",
            "bucket name",
            "b\nx",
            "",
        ):
            with self.subTest(bucket=bucket):
                cloud = FakeCloud()
                code, _, err = run(["sft"], cloud, env_with(CHECKPOINT_BUCKET=bucket))
                self.assertEqual(code, 1)
                self.assertTrue(
                    "not a valid Cloud Storage bucket name" in err or "is not set" in err, err
                )
                self.assertEqual(cloud.requests, [])

    def test_non_http_gateway_url_is_rejected(self) -> None:
        cloud = FakeCloud()
        self.assertEqual(run(["sft"], cloud)[0], 0)
        code, _, err = run(_TRAINER, cloud, env_with(XMC_GATEWAY_URL="file:///etc/passwd"))
        self.assertEqual(code, 1)
        self.assertIn("only http and https URLs", err)
        self.assertEqual(cloud.metrics, [])

    def test_missing_identity_or_config_fails(self) -> None:
        cloud = FakeCloud()
        code, _, err = run(["sft"], cloud, env_with(XMC_WORK_UNIT_ID=None))
        self.assertEqual(code, 1)
        self.assertIn("must be integers", err)
        code, _, err = run(["sft"], cloud, env_with(CHECKPOINT_BUCKET=None))
        self.assertEqual(code, 1)
        self.assertIn("CHECKPOINT_BUCKET is not set", err)

    def test_usage_errors(self) -> None:
        self.assertEqual(run([], FakeCloud())[0], 2)
        code, _, err = run(["evaluate"], FakeCloud())
        self.assertEqual(code, 2)
        self.assertIn("unknown step 'evaluate'", err)

    def test_reward_rows_ramp_to_the_reward(self) -> None:
        rows = chain_steps.reward_rows(
            {"xid": 1, "work_unit_id": 2, "execution_id": 3}, "trainer", 0.9, 1000
        )
        self.assertEqual([r["step"] for r in rows], [1, 2, 3])
        self.assertTrue(math.isclose(rows[-1]["metricValue"], 0.9))
        self.assertEqual([r["timestamp"] for r in rows], [1001, 1002, 1003])


class _RedirectHandler(http.server.BaseHTTPRequestHandler):
    """Redirects every request to the cloud metadata server."""

    def do_GET(self) -> None:
        self.send_response(302)
        self.send_header("Location", "http://metadata.google.internal/computeMetadata/v1/")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - signature of the base class.
        del format, args


class UrlopenBodyTest(unittest.TestCase):
    """Tests for the hardened opener used in the trial pods."""

    def test_redirects_are_not_followed(self) -> None:
        server = http.server.HTTPServer(("127.0.0.1", 0), _RedirectHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/token"
            with self.assertRaisesRegex(
                chain_steps.ChainStepError, "refusing to follow an HTTP 302 redirect"
            ):
                chain_steps.urlopen_body(urllib.request.Request(url))
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_non_http_urls_are_rejected(self) -> None:
        for url in ("file:///etc/passwd", "ftp://example.com/x", "http:///no-host"):
            with self.subTest(url=url), self.assertRaises(chain_steps.ChainStepError):
                chain_steps.urlopen_body(urllib.request.Request(url))

    def test_oversized_bodies_fail(self) -> None:
        with self.assertRaisesRegex(chain_steps.ChainStepError, "exceeds"):
            chain_steps.read_capped(io.BytesIO(b"x" * (chain_steps.MAX_RESPONSE_BYTES + 1)))
        self.assertEqual(
            len(chain_steps.read_capped(io.BytesIO(b"x" * chain_steps.MAX_RESPONSE_BYTES))),
            chain_steps.MAX_RESPONSE_BYTES,
        )


if __name__ == "__main__":
    unittest.main()
