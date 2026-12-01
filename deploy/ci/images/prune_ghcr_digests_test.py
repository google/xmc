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

import datetime
import io
import json
import subprocess
import unittest
import urllib.error
import urllib.request
from typing import Any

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


class PruneGhcrDigestsTest(unittest.TestCase):
    """Tests pagination, OCI child/referrer protection, schema checks, and error handling."""

    def test_parse_pinned_digests_validates_schema(self) -> None:
        digest = "sha256:" + "a" * 64
        self.assertEqual(
            prune_ghcr_digests.parse_pinned_digests({"images": {"ci-base": {"digest": digest}}}),
            {digest},
        )
        self.assertEqual(prune_ghcr_digests.parse_pinned_digests({"images": {}}), set())
        with self.assertRaisesRegex(ValueError, "JSON object"):
            prune_ghcr_digests.parse_pinned_digests({"images": ["bad"]})
        with self.assertRaisesRegex(ValueError, "images\\['ci-base'\\]"):
            prune_ghcr_digests.parse_pinned_digests({"images": {"ci-base": "scalar"}})
        with self.assertRaisesRegex(ValueError, "sha256:"):
            prune_ghcr_digests.parse_pinned_digests({"images": {"ci-base": {"digest": "md5:123"}}})

    def test_list_package_versions_flattens_slurped_pages_and_handles_errors(self) -> None:
        slurped = json.dumps(
            [
                [_ver(1, "sha256:1", "2026-01-01T00:00:00Z")],
                [_ver(2, "sha256:2", "2026-02-01T00:00:00Z")],
            ]
        )

        def _ok_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            self.assertIn("--slurp", cmd)
            return subprocess.CompletedProcess(cmd, 0, slurped, "")

        versions = prune_ghcr_digests.list_package_versions(
            "google", "xmc/ci-base", runner=_ok_runner
        )
        self.assertEqual([v["id"] for v in versions], [1, 2])

        not_found = lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1, "", "gh: HTTP 404")  # noqa: E731
        self.assertEqual(
            prune_ghcr_digests.list_package_versions("google", "xmc/ci-base", runner=not_found), []
        )

        forbidden = lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1, "", "gh: HTTP 403")  # noqa: E731
        with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
            prune_ghcr_digests.list_package_versions("google", "xmc/ci-base", runner=forbidden)

    def test_resolve_referenced_digests_protects_child_manifests_and_referrers(self) -> None:
        responses: dict[str, dict[str, Any]] = {
            "https://ghcr.io/v2/google/xmc/ci-base/manifests/sha256:idx": {
                "manifests": [{"digest": "sha256:amd64"}, {"digest": "sha256:buildx-att"}]
            },
            "https://ghcr.io/v2/google/xmc/ci-base/referrers/sha256:idx": {
                "manifests": [{"digest": "sha256:sigstore-ref"}]
            },
            "https://ghcr.io/v2/google/xmc/ci-base/manifests/sha256:amd64": {"layers": []},
            "https://ghcr.io/v2/google/xmc/ci-base/manifests/sha256:buildx-att": {"layers": []},
            "https://ghcr.io/v2/google/xmc/ci-base/manifests/sha256:sigstore-ref": {"layers": []},
        }

        def _fake_opener(req: urllib.request.Request) -> Any:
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

    def test_resolve_referenced_digests_fails_closed_on_registry_error(self) -> None:
        def _err_opener(req: urllib.request.Request) -> Any:
            raise urllib.error.HTTPError(req.full_url, 503, "Unavailable", {}, None)  # type: ignore[arg-type]

        with self.assertRaisesRegex(RuntimeError, "503"):
            prune_ghcr_digests.resolve_referenced_digests(
                "google/xmc/ci-base", {"sha256:idx"}, "tok", opener=_err_opener
            )

    def test_select_stale_versions_preserves_newest_tagged_pinned_and_referenced(self) -> None:
        cutoff = datetime.datetime(2026, 11, 1, tzinfo=datetime.UTC)
        versions = [
            _ver(10, "sha256:newest1", "2026-11-20T00:00:00Z"),
            _ver(9, "sha256:newest2", "2026-11-19T00:00:00Z"),
            _ver(8, "sha256:tagged-old", "2026-09-01T00:00:00Z", tags=["main"]),
            _ver(7, "sha256:child-of-tagged", "2026-09-01T00:00:00Z"),
            _ver(6, "sha256:pinned-old", "2026-09-01T00:00:00Z"),
            _ver(5, "sha256:recent-untagged", "2026-11-10T00:00:00Z"),
            _ver(4, "sha256:stale-orphan", "2026-08-01T00:00:00Z"),
        ]

        def _resolver(roots: set[str]) -> set[str]:
            self.assertIn("sha256:tagged-old", roots)
            self.assertIn("sha256:pinned-old", roots)
            return roots | {"sha256:child-of-tagged"}

        stale = prune_ghcr_digests.select_stale_versions(
            versions,
            cutoff=cutoff,
            pinned_digests={"sha256:pinned-old"},
            referenced_resolver=_resolver,
            keep_newest=2,
        )
        self.assertEqual([v["id"] for v in stale], [4])

    def test_delete_package_version_tolerates_404_and_raises_on_500(self) -> None:
        not_found = lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1, "", "HTTP 404")  # noqa: E731
        prune_ghcr_digests.delete_package_version("google", "xmc/ci-base", 42, runner=not_found)

        server_err = lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1, "", "HTTP 500")  # noqa: E731
        with self.assertRaisesRegex(RuntimeError, "HTTP 500"):
            prune_ghcr_digests.delete_package_version(
                "google", "xmc/ci-base", 42, runner=server_err
            )


if __name__ == "__main__":
    unittest.main()
