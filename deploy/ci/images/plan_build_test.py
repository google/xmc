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

"""Unit tests for deploy.ci.images.plan_build."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import plan_build


def _bake_print(registry: str = "ghcr.io/google/xmc") -> dict[str, Any]:
    """Constructs a minimal ``docker buildx bake --print default`` payload."""
    targets = ("ci-base", "ci-lint", "ci-playwright", "ci-cloud", "ci-e2e")
    return {"target": {t: {"tags": [f"{registry}/{t}:local"]} for t in targets}}


class PlanBuildTest(unittest.TestCase):
    """Tests push gating, tag generation, deduplication, registry derivation, and CLI I/O."""

    def test_parse_bake_targets_derives_custom_registry_and_rejects_malformed(self) -> None:
        repos = plan_build.parse_bake_targets(_bake_print("ghcr.io/fork-org/xmc"))
        self.assertEqual(repos["ci-base"], "ghcr.io/fork-org/xmc/ci-base")
        self.assertEqual(repos["ci-e2e"], "ghcr.io/fork-org/xmc/ci-e2e")

        bad_payloads: tuple[dict[str, Any], ...] = (
            {},
            {"target": {}},
            {"target": {"ci-base": {"tags": ["no-tag-colon"]}}},
            {"target": {"ci-base": {"tags": ["localhost:5000/xmc/ci-base"]}}},
        )
        for bad in bad_payloads:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                plan_build.parse_bake_targets(bad)

    def test_resolve_targets_defaults_deduplicates_and_rejects_unknown(self) -> None:
        allowed = ["ci-base", "ci-lint", "ci-e2e"]
        self.assertEqual(plan_build.resolve_targets("", allowed), ("default", allowed))
        self.assertEqual(plan_build.resolve_targets("default", allowed), ("default", allowed))
        self.assertEqual(plan_build.resolve_targets("all", allowed), ("default", allowed))
        self.assertEqual(
            plan_build.resolve_targets(" ci-lint , ci-base, ci-lint , ", allowed),
            ("ci-lint,ci-base", ["ci-lint", "ci-base"]),
        )
        with self.assertRaisesRegex(ValueError, "Unknown target 'ci-bogus'"):
            plan_build.resolve_targets("ci-base,ci-bogus", allowed)
        with self.assertRaisesRegex(ValueError, "No valid targets"):
            plan_build.resolve_targets(" , , ", allowed)

    def test_compute_plan_covers_main_push_pr_and_non_main_dispatch(self) -> None:
        sha = "abcdef1234567890"
        plan_main = plan_build.compute_plan(
            event_name="push",
            git_ref="refs/heads/main",
            git_sha=sha,
            run_number="42",
            pr_number="",
            raw_images="default",
            bake_print=_bake_print("ghcr.io/custom/xmc"),
            utc_day="20261211",
        )
        self.assertEqual(plan_main["should_push"], "true")
        self.assertEqual(plan_main["local_tag"], "sha-abcdef123456")
        self.assertEqual(plan_main["publish_tags"], "sha-abcdef123456,20261211-42,main")
        self.assertEqual(plan_main["bake_targets"], "default")
        self.assertIn(
            "ci-base=ghcr.io/custom/xmc/ci-base:sha-abcdef123456", plan_main["image_refs"]
        )
        self.assertEqual(
            json.loads(plan_main["image_repos_json"])["ci-lint"], "ghcr.io/custom/xmc/ci-lint"
        )

        plan_pr = plan_build.compute_plan(
            event_name="pull_request",
            git_ref="refs/heads/main",
            git_sha=sha,
            run_number="42",
            pr_number="1787",
            raw_images="ci-base,ci-base",
            bake_print=_bake_print(),
            utc_day="20261211",
        )
        self.assertEqual(plan_pr["should_push"], "false")
        self.assertEqual(plan_pr["local_tag"], "pr-1787")
        self.assertEqual(plan_pr["publish_tags"], "pr-1787")
        self.assertEqual(plan_pr["bake_targets"], "ci-base")
        self.assertEqual(plan_pr["target_list"], "ci-base")

        plan_dev = plan_build.compute_plan(
            event_name="workflow_dispatch",
            git_ref="refs/heads/feat/test",
            git_sha=sha,
            run_number="42",
            pr_number="",
            raw_images="ci-lint",
            bake_print=_bake_print(),
            utc_day="20261211",
        )
        self.assertEqual(plan_dev["should_push"], "false")
        self.assertEqual(plan_dev["local_tag"], "dev-abcdef123456")
        self.assertEqual(plan_dev["publish_tags"], "dev-abcdef123456")

    def test_write_github_output_rejects_newlines(self) -> None:
        with self.assertRaisesRegex(ValueError, "newline"):
            plan_build.write_github_output({"bad": "a\nb"}, None)

    def test_main_reads_stdin_writes_github_output_and_handles_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "gh_output.txt"
            payload = json.dumps(_bake_print())
            with mock.patch("sys.stdin", io.StringIO(payload)):
                rc = plan_build.main(
                    [
                        "--event",
                        "schedule",
                        "--ref",
                        "refs/heads/main",
                        "--sha",
                        "1234567890abcdef",
                        "--run-number",
                        "99",
                        "--images",
                        "ci-base,ci-lint",
                        "--bake-print",
                        "-",
                        "--github-output",
                        str(out_file),
                        "--utc-day",
                        "20261211",
                    ]
                )
            self.assertEqual(rc, 0)
            written = dict(
                line.split("=", 1) for line in out_file.read_text(encoding="utf-8").splitlines()
            )
            self.assertEqual(written["should_push"], "true")
            self.assertEqual(written["publish_tags"], "sha-1234567890ab,20261211-99,main")
            self.assertEqual(written["target_list"], "ci-base ci-lint")

        err = io.StringIO()
        with (
            mock.patch("sys.stdin", io.StringIO(json.dumps(_bake_print()))),
            mock.patch("sys.stderr", err),
        ):
            rc = plan_build.main(
                [
                    "--event",
                    "pull_request",
                    "--ref",
                    "refs/pull/1/merge",
                    "--sha",
                    "short",
                    "--bake-print",
                    "-",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertIn("PLAN BUILD ERROR", err.getvalue())


if __name__ == "__main__":
    unittest.main()
