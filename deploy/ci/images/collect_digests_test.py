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

"""Unit tests for deploy.ci.images.collect_digests."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import collect_digests


def _digest(ch: str) -> str:
    return f"sha256:{ch * 64}"


class CollectDigestsTest(unittest.TestCase):
    """Tests Buildx metadata-file parsing, validation, summary rendering, and CLI I/O."""

    def test_collect_published_images_sorts_deterministically_and_ignores_extra_keys(self) -> None:
        metadata: dict[str, Any] = {
            "ci-lint": {"containerimage.digest": _digest("b"), "buildx.build.provenance": {}},
            "ci-base": {"containerimage.digest": _digest("a")},
            "extra.buildx.key": "ignored",
        }
        repos = {
            "ci-lint": "ghcr.io/google/xmc/ci-lint",
            "ci-base": "ghcr.io/google/xmc/ci-base",
        }
        records = collect_digests.collect_published_images(metadata, repos, "sha-abcdef123456")
        self.assertEqual(
            records,
            [
                {
                    "name": "ci-base",
                    "image": "ghcr.io/google/xmc/ci-base",
                    "tag": "sha-abcdef123456",
                    "digest": _digest("a"),
                },
                {
                    "name": "ci-lint",
                    "image": "ghcr.io/google/xmc/ci-lint",
                    "tag": "sha-abcdef123456",
                    "digest": _digest("b"),
                },
            ],
        )

    def test_collect_published_images_rejects_missing_target_and_malformed_inputs(self) -> None:
        repos = {"ci-base": "ghcr.io/google/xmc/ci-base"}
        bad_meta: Any = []
        with self.assertRaisesRegex(ValueError, "must be a JSON object"):
            collect_digests.collect_published_images(bad_meta, repos, "sha-abcdef123456")

        with self.assertRaisesRegex(ValueError, "Missing Bake metadata"):
            collect_digests.collect_published_images({}, repos, "sha-abcdef123456")

        for bad_digest in (None, "", "sha256:abc", _digest("a") + "\n", "md5:" + "a" * 64):
            with self.subTest(digest=bad_digest), self.assertRaisesRegex(ValueError, "sha256:"):
                collect_digests.collect_published_images(
                    {"ci-base": {"containerimage.digest": bad_digest}}, repos, "sha-abcdef123456"
                )

        bad_repos_cases: tuple[Any, ...] = (
            {},
            {"ci-base": 123},
            {"ci base": "ghcr.io/google/xmc/ci-base"},
            {"ci-base": "ghcr.io/google/xmc/ci base"},
            {123: "ghcr.io/google/xmc/ci-base"},
        )
        for bad_repos in bad_repos_cases:
            with self.subTest(repos=bad_repos), self.assertRaises(ValueError):
                collect_digests.collect_published_images(
                    {"ci-base": {"containerimage.digest": _digest("a")}},
                    bad_repos,
                    "sha-abcdef123456",
                )

        for bad_tag in ("", "sha bad", "sha-123\n"):
            with self.subTest(tag=bad_tag), self.assertRaisesRegex(ValueError, "--primary-tag"):
                collect_digests.collect_published_images(
                    {"ci-base": {"containerimage.digest": _digest("a")}}, repos, bad_tag
                )

    def test_format_step_summary_renders_markdown_table(self) -> None:
        summary = collect_digests.format_step_summary(
            [
                {
                    "name": "ci-base",
                    "image": "ghcr.io/google/xmc/ci-base",
                    "tag": "sha-1234567890ab",
                    "digest": _digest("c"),
                }
            ]
        )
        expected = (
            "## Published GHCR CI Runner Images\n"
            "| Image | Immutable Reference |\n"
            "| :--- | :--- |\n"
            f"| `ci-base` | `ghcr.io/google/xmc/ci-base:sha-1234567890ab@{_digest('c')}` |\n"
        )
        self.assertEqual(summary, expected)

    def test_main_handles_large_metadata_file_and_writes_outputs(self) -> None:
        # Simulate >200 KB Buildx provenance metadata (exceeds Linux 128 KB MAX_ARG_STRLEN).
        large_provenance = {"predicate": {"commit_blob": "x" * 250_000}}
        metadata = {
            "ci-base": {
                "buildx.build.provenance": large_provenance,
                "containerimage.digest": _digest("1"),
            },
            "ci-e2e": {
                "buildx.build.provenance": large_provenance,
                "containerimage.digest": _digest("2"),
            },
        }
        repos = {"ci-base": "ghcr.io/google/xmc/ci-base", "ci-e2e": "ghcr.io/google/xmc/ci-e2e"}
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            meta_file = tmp_dir / "push-metadata.json"
            out_file = tmp_dir / "github_output.txt"
            sum_file = tmp_dir / "step_summary.md"
            meta_file.write_text(json.dumps(metadata), encoding="utf-8")

            rc = collect_digests.main(
                [
                    "--metadata-file",
                    str(meta_file),
                    "--primary-tag",
                    "sha-7dc381f416ef",
                    "--image-repos-json",
                    json.dumps(repos),
                    "--github-output",
                    str(out_file),
                    "--step-summary",
                    str(sum_file),
                ]
            )
            self.assertEqual(rc, 0)
            output_lines = out_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(output_lines), 1)
            key, raw_val = output_lines[0].split("=", 1)
            self.assertEqual(key, "pushed_images")
            parsed = json.loads(raw_val)
            self.assertEqual([item["name"] for item in parsed], ["ci-base", "ci-e2e"])
            self.assertEqual(parsed[0]["digest"], _digest("1"))
            self.assertIn(
                "ghcr.io/google/xmc/ci-e2e:sha-7dc381f416ef@", sum_file.read_text("utf-8")
            )

    def test_main_prints_to_stdout_when_no_github_output_and_errors_on_missing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            meta_file = Path(tmp) / "meta.json"
            meta_file.write_text(
                json.dumps({"ci-base": {"containerimage.digest": _digest("9")}}), encoding="utf-8"
            )
            out = io.StringIO()
            with mock.patch("sys.stdout", out):
                rc = collect_digests.main(
                    [
                        "--metadata-file",
                        str(meta_file),
                        "--primary-tag",
                        "sha-abcdef123456",
                        "--image-repos-json",
                        json.dumps({"ci-base": "ghcr.io/google/xmc/ci-base"}),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertTrue(out.getvalue().startswith("pushed_images=["))

            err = io.StringIO()
            with mock.patch("sys.stderr", err):
                rc_err = collect_digests.main(
                    [
                        "--metadata-file",
                        str(Path(tmp) / "missing.json"),
                        "--primary-tag",
                        "sha-abcdef123456",
                        "--image-repos-json",
                        json.dumps({"ci-base": "ghcr.io/google/xmc/ci-base"}),
                    ]
                )
            self.assertEqual(rc_err, 1)
            self.assertIn("COLLECT DIGESTS ERROR:", err.getvalue())

            out_file = Path(tmp) / "unwritten_output.txt"
            sum_file = Path(tmp) / "unwritten_summary.md"
            err_bad_json = io.StringIO()
            with mock.patch("sys.stderr", err_bad_json):
                rc_bad_json = collect_digests.main(
                    [
                        "--metadata-file",
                        str(meta_file),
                        "--primary-tag",
                        "sha-abcdef123456",
                        "--image-repos-json",
                        "{bad",
                        "--github-output",
                        str(out_file),
                        "--step-summary",
                        str(sum_file),
                    ]
                )
            self.assertEqual(rc_bad_json, 1)
            self.assertIn("COLLECT DIGESTS ERROR:", err_bad_json.getvalue())
            self.assertFalse(out_file.exists())
            self.assertFalse(sum_file.exists())


if __name__ == "__main__":
    unittest.main()
