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

"""Unit tests for deploy.ci.images.prune_ghcr_digests."""

from __future__ import annotations

import argparse
import base64
import datetime
import io
import json
import subprocess
import tempfile
import unittest
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

import prune_ghcr_digests


def _ver(
    ver_id: int, digest: str, created_at: str, tags: list[str] | None = None
) -> dict[str, Any]:
    """Constructs a GHCR package version API record."""
    return {
        "id": ver_id,
        "name": digest,
        "created_at": created_at,
        "metadata": {"container": {"tags": tags or []}},
    }


def _failing_runner(stderr: str) -> Callable[..., subprocess.CompletedProcess[str]]:
    """Returns a subprocess runner stub exiting 1 with the given stderr message."""

    def _run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, "", stderr)

    return _run


class PruneGhcrDigestsTest(unittest.TestCase):
    """Tests pagination, OCI child/referrer protection, schema checks, and error handling."""

    def test_parse_pinned_digests_validates_schema(self) -> None:
        digest = "sha256:" + "a" * 64
        self.assertEqual(
            prune_ghcr_digests.parse_pinned_digests({"images": {"ci-base": {"digest": digest}}}),
            {digest},
        )
        self.assertEqual(prune_ghcr_digests.parse_pinned_digests({"images": {}}), set())
        self.assertEqual(prune_ghcr_digests.parse_pinned_digests({}), set())
        for bad_images in (["bad"], [], "", False):
            with self.subTest(images=bad_images), self.assertRaisesRegex(ValueError, "JSON object"):
                prune_ghcr_digests.parse_pinned_digests({"images": bad_images})
        with self.assertRaisesRegex(ValueError, "images\\['ci-base'\\]"):
            prune_ghcr_digests.parse_pinned_digests({"images": {"ci-base": "scalar"}})
        for bad_digest in ("md5:123", "sha256:", "sha256:abc", "sha256:" + "a" * 64 + "\n"):
            with self.subTest(digest=bad_digest), self.assertRaisesRegex(ValueError, "sha256:"):
                prune_ghcr_digests.parse_pinned_digests(
                    {"images": {"ci-base": {"digest": bad_digest}}}
                )

    def test_list_package_versions_flattens_slurped_pages_and_handles_errors(self) -> None:
        slurped = json.dumps(
            [
                [_ver(1, "sha256:1", "2026-01-01T00:00:00Z")],
                [_ver(2, "sha256:2", "2026-02-01T00:00:00Z")],
            ]
        )

        def _ok_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            self.assertIn("--slurp", cmd)
            self.assertEqual(kwargs.get("timeout"), prune_ghcr_digests._CMD_TIMEOUT)
            return subprocess.CompletedProcess(cmd, 0, slurped, "")

        versions = prune_ghcr_digests.list_package_versions(
            "google", "xmc/ci-base", runner=_ok_runner
        )
        self.assertIsNotNone(versions)
        self.assertEqual([v["id"] for v in versions or []], [1, 2])
        self.assertIsNone(
            prune_ghcr_digests.list_package_versions(
                "google", "xmc/ci-base", runner=_failing_runner("gh: HTTP 404")
            )
        )
        with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
            prune_ghcr_digests.list_package_versions(
                "google", "xmc/ci-base", runner=_failing_runner("gh: HTTP 403")
            )

        def _timeout_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(cmd, 60)

        with self.assertRaisesRegex(RuntimeError, "timed out"):
            prune_ghcr_digests.list_package_versions(
                "google", "xmc/ci-base", runner=_timeout_runner
            )

    def test_fetch_ghcr_bearer_token_sends_basic_auth_and_rejects_empty_token(self) -> None:
        seen_reqs: list[tuple[urllib.request.Request, int | None]] = []

        def _ok_opener(req: urllib.request.Request, timeout: int | None = None) -> Any:
            seen_reqs.append((req, timeout))
            return io.BytesIO(json.dumps({"token": "bearer-xyz"}).encode("utf-8"))

        token = prune_ghcr_digests.fetch_ghcr_bearer_token(
            "google/xmc/ci-base", "secret-tok", opener=_ok_opener
        )
        self.assertEqual(token, "bearer-xyz")
        req, timeout = seen_reqs[0]
        self.assertEqual(timeout, prune_ghcr_digests._HTTP_TIMEOUT)
        expected_creds = base64.b64encode(b"x-access-token:secret-tok").decode("ascii")
        self.assertEqual(req.get_header("Authorization"), f"Basic {expected_creds}")

        def _empty_opener(_req: urllib.request.Request, timeout: int | None = None) -> Any:
            return io.BytesIO(json.dumps({"token": ""}).encode("utf-8"))

        with self.assertRaisesRegex(RuntimeError, "no token"):
            prune_ghcr_digests.fetch_ghcr_bearer_token(
                "google/xmc/ci-base", "", opener=_empty_opener
            )

    def test_resolve_referenced_digests_supports_multihop_bfs_and_null_manifests(self) -> None:
        responses: dict[str, dict[str, Any]] = {
            "https://ghcr.io/v2/google/xmc/ci-base/manifests/sha256:idx": {
                "manifests": [{"digest": "sha256:amd64"}, {"digest": "sha256:buildx-att"}]
            },
            "https://ghcr.io/v2/google/xmc/ci-base/referrers/sha256:idx": {"manifests": None},
            "https://ghcr.io/v2/google/xmc/ci-base/manifests/sha256:amd64": {"layers": []},
            "https://ghcr.io/v2/google/xmc/ci-base/referrers/sha256:amd64": {
                "manifests": [{"digest": "sha256:sigstore-ref"}]
            },
            "https://ghcr.io/v2/google/xmc/ci-base/manifests/sha256:buildx-att": {"layers": []},
            "https://ghcr.io/v2/google/xmc/ci-base/manifests/sha256:sigstore-ref": {"layers": []},
        }

        def _fake_opener(req: urllib.request.Request, timeout: int | None = None) -> Any:
            self.assertEqual(timeout, prune_ghcr_digests._HTTP_TIMEOUT)
            if req.full_url in responses:
                return io.BytesIO(json.dumps(responses[req.full_url]).encode("utf-8"))
            if "/referrers/" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)  # type: ignore[arg-type]
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        protected = prune_ghcr_digests.resolve_referenced_digests(
            "google/xmc/ci-base", {"sha256:idx"}, "tok", opener=_fake_opener
        )
        self.assertEqual(
            protected, {"sha256:idx", "sha256:amd64", "sha256:buildx-att", "sha256:sigstore-ref"}
        )

    def test_resolve_referenced_digests_skips_further_referrers_calls_after_404(self) -> None:
        referrer_calls: list[str] = []
        manifests: dict[str, dict[str, Any]] = {
            "https://ghcr.io/v2/google/xmc/ci-base/manifests/sha256:idx": {
                "manifests": [{"digest": "sha256:child1"}, {"digest": "sha256:child2"}]
            },
            "https://ghcr.io/v2/google/xmc/ci-base/manifests/sha256:child1": {"layers": []},
            "https://ghcr.io/v2/google/xmc/ci-base/manifests/sha256:child2": {"layers": []},
        }

        def _opener(req: urllib.request.Request, timeout: int | None = None) -> Any:
            if "/referrers/" in req.full_url:
                referrer_calls.append(req.full_url)
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)  # type: ignore[arg-type]
            return io.BytesIO(json.dumps(manifests[req.full_url]).encode("utf-8"))

        protected = prune_ghcr_digests.resolve_referenced_digests(
            "google/xmc/ci-base", {"sha256:idx"}, "tok", opener=_opener
        )
        self.assertEqual(protected, {"sha256:idx", "sha256:child1", "sha256:child2"})
        self.assertEqual(len(referrer_calls), 1)

    def test_resolve_referenced_digests_fails_closed_on_registry_error(self) -> None:
        def _err_opener(req: urllib.request.Request, timeout: int | None = None) -> Any:
            raise urllib.error.HTTPError(req.full_url, 503, "Unavailable", {}, None)  # type: ignore[arg-type]

        with self.assertRaisesRegex(RuntimeError, "503"):
            prune_ghcr_digests.resolve_referenced_digests(
                "google/xmc/ci-base", {"sha256:idx"}, "tok", opener=_err_opener
            )

    def test_select_stale_versions_fails_closed_on_null_metadata_and_filters_pinned(self) -> None:
        cutoff = datetime.datetime(2026, 11, 1, tzinfo=datetime.UTC)
        versions = [
            _ver(10, "sha256:newest1", "2026-11-20T00:00:00Z"),
            _ver(9, "sha256:newest2", "2026-11-19T00:00:00Z"),
            _ver(8, "sha256:tagged-old", "2026-09-01T00:00:00Z", tags=["main"]),
            _ver(7, "sha256:child-of-tagged", "2026-09-01T00:00:00Z"),
            _ver(6, "sha256:pinned-old", "2026-09-01T00:00:00Z"),
            _ver(5, "sha256:recent-untagged", "2026-11-10T00:00:00Z"),
            {
                "id": 4,
                "name": "sha256:null-meta-protected",
                "created_at": "2026-08-01T00:00:00Z",
                "metadata": None,
            },
            {
                "id": 3,
                "name": "sha256:null-container-protected",
                "created_at": "2026-07-01T00:00:00Z",
                "metadata": {"container": None},
            },
            _ver(2, "sha256:stale-untagged", "2026-06-01T00:00:00Z", tags=[]),
        ]

        def _resolver(roots: set[str]) -> set[str]:
            self.assertIn("sha256:tagged-old", roots)
            self.assertIn("sha256:pinned-old", roots)
            self.assertIn("sha256:null-meta-protected", roots)
            self.assertNotIn("sha256:pinned-other-pkg", roots)
            return roots | {"sha256:child-of-tagged"}

        stale = prune_ghcr_digests.select_stale_versions(
            versions,
            cutoff=cutoff,
            pinned_digests={"sha256:pinned-old", "sha256:pinned-other-pkg"},
            referenced_resolver=_resolver,
            keep_newest=2,
        )
        self.assertEqual([v["id"] for v in stale], [2])

    def test_select_stale_versions_skips_resolver_when_no_candidates(self) -> None:
        cutoff = datetime.datetime(2026, 11, 1, tzinfo=datetime.UTC)
        versions = [
            _ver(2, "sha256:tagged", "2026-08-01T00:00:00Z", tags=["main"]),
            _ver(1, "sha256:recent", "2026-11-10T00:00:00Z"),
        ]
        resolver = mock.Mock(side_effect=AssertionError("resolver should not run"))
        stale = prune_ghcr_digests.select_stale_versions(
            versions,
            cutoff=cutoff,
            pinned_digests=set(),
            referenced_resolver=resolver,
            keep_newest=1,
        )
        self.assertEqual(stale, [])
        resolver.assert_not_called()

    def test_delete_package_version_checks_argv_and_error_handling(self) -> None:
        recorded: list[list[str]] = []

        def _ok_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            recorded.append(cmd)
            self.assertEqual(kwargs.get("timeout"), prune_ghcr_digests._CMD_TIMEOUT)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        self.assertTrue(
            prune_ghcr_digests.delete_package_version(
                "google", "xmc/ci-base", 42, runner=_ok_runner
            )
        )
        self.assertEqual(
            recorded,
            [
                [
                    "gh",
                    "api",
                    "-X",
                    "DELETE",
                    "/orgs/google/packages/container/xmc%2Fci-base/versions/42",
                ]
            ],
        )
        self.assertFalse(
            prune_ghcr_digests.delete_package_version(
                "google", "xmc/ci-base", 42, runner=_failing_runner("HTTP 404")
            )
        )
        with self.assertRaisesRegex(RuntimeError, "HTTP 500"):
            prune_ghcr_digests.delete_package_version(
                "google", "xmc/ci-base", 42, runner=_failing_runner("HTTP 500")
            )

    def test_prune_package_handles_not_found_empty_dry_run_delete_and_404(self) -> None:
        cutoff = datetime.datetime(2026, 11, 1, tzinfo=datetime.UTC)
        base_args = argparse.Namespace(org="google", repo="xmc", keep_newest=1, dry_run=True)

        buf = io.StringIO()
        with (
            mock.patch.object(prune_ghcr_digests, "list_package_versions", return_value=None),
            mock.patch.object(prune_ghcr_digests, "fetch_ghcr_bearer_token") as mock_tok,
            mock.patch("sys.stdout", buf),
        ):
            prune_ghcr_digests._prune_package(base_args, "ci-base", set(), cutoff)
            mock_tok.assert_not_called()
        self.assertIn("::warning::", buf.getvalue())

        versions = [
            _ver(2, "sha256:new", "2026-11-20T00:00:00Z"),
            _ver(1, "sha256:old", "2026-08-01T00:00:00Z"),
        ]
        for dry_run, delete_result, expected_log in (
            (True, True, "[dry-run] Would prune stale version"),
            (False, True, "Deleted stale version"),
            (False, False, "Skipped already-absent version"),
        ):
            args = argparse.Namespace(org="google", repo="xmc", keep_newest=1, dry_run=dry_run)
            out = io.StringIO()
            with (
                self.subTest(dry_run=dry_run, delete_result=delete_result),
                mock.patch.object(
                    prune_ghcr_digests, "list_package_versions", return_value=versions
                ),
                mock.patch.object(prune_ghcr_digests, "fetch_ghcr_bearer_token", return_value="bt"),
                mock.patch.object(
                    prune_ghcr_digests, "resolve_referenced_digests", return_value=set()
                ),
                mock.patch.object(
                    prune_ghcr_digests, "delete_package_version", return_value=delete_result
                ) as mock_del,
                mock.patch("sys.stdout", out),
            ):
                prune_ghcr_digests._prune_package(args, "ci-base", set(), cutoff)
                self.assertIn(expected_log, out.getvalue())
                self.assertIn("Summary for xmc/ci-base:", out.getvalue())
                if dry_run:
                    mock_del.assert_not_called()
                else:
                    mock_del.assert_called_once_with("google", "xmc/ci-base", 1)

    def test_main_exit_codes_and_negative_flag_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            versions_file = Path(tmp) / "versions.json"
            versions_file.write_text(json.dumps({"images": {}}), encoding="utf-8")
            with mock.patch.object(prune_ghcr_digests, "_prune_package") as mock_prune:
                rc = prune_ghcr_digests.main(
                    ["--versions", str(versions_file), "--dry-run", "ci-base"]
                )
            self.assertEqual(rc, 0)
            mock_prune.assert_called_once()

            for bad_flag in ("--keep-newest=-1", "--retention-days=-5"):
                err = io.StringIO()
                with self.subTest(flag=bad_flag), mock.patch("sys.stderr", err):
                    rc = prune_ghcr_digests.main(
                        ["--versions", str(versions_file), bad_flag, "ci-base"]
                    )
                self.assertEqual(rc, 1)
                self.assertIn("non-negative", err.getvalue())


if __name__ == "__main__":
    unittest.main()
