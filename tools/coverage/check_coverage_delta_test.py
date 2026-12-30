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
"""Unit tests for `tools.coverage.check_coverage_delta`."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tools.coverage import check_coverage_delta as mod


class ParseLcovTests(unittest.TestCase):
    def test_merges_duplicate_records_and_normalizes_ui_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "cmd/ui/app").mkdir(parents=True)
            (root / "cmd/ui/app/foo.ts").write_text("export const x = 1;\n", encoding="utf-8")
            lcov = (
                "SF:app/foo.ts\n"
                "DA:1,0\n"
                "DA:2,2,deadbeef\n"
                "end_of_record\n"
                "SF:cmd/ui/app/foo.ts\n"
                "DA:1,3\n"
                "DA:2,0\n"
                "DA:bad,1\n"
                "end_of_record\n"
            )
            parsed = mod.parse_lcov(lcov, src_roots=(".", "cmd/ui"), repo_root=root)
            self.assertEqual(parsed, {"cmd/ui/app/foo.ts": {1: 3, 2: 2}})


class CompareCoverageTests(unittest.TestCase):
    def test_detects_regressed_existing_lines_without_prod_edit(self) -> None:
        res = mod.compare_coverage(
            scope="backend",
            base_cov={"pkg/foo/bar.go": {1: 1, 2: 2, 3: 1, 4: 0}},
            head_cov={"pkg/foo/bar.go": {1: 1, 2: 0, 3: 1, 4: 0}},
            base_sha="1111111",
            head_sha="2222222",
        )
        self.assertEqual(res["status"], "DECREASED")
        self.assertFalse(res["dilution_only"])
        self.assertEqual(res["summary"]["regressed_existing_lines_count"], 1)
        self.assertEqual(res["files"][0]["regressed_lines"], [2])

    def test_deleted_last_test_target_marks_package_lines_regressed(self) -> None:
        res = mod.compare_coverage(
            scope="backend",
            base_cov={"pkg/foo/bar.go": {10: 1, 11: 3, 12: 0}},
            head_cov={},
            base_sha="1111111",
            head_sha="2222222",
            deleted_test_targets=["//pkg/foo:all"],
        )
        self.assertEqual(res["status"], "DECREASED")
        self.assertEqual(res["summary"]["regressed_existing_lines_count"], 2)
        self.assertEqual(res["files"][0]["regressed_lines"], [10, 11])
        self.assertEqual(res["deleted_test_targets"], ["//pkg/foo:all"])

    def test_reports_increased_when_more_lines_covered(self) -> None:
        res = mod.compare_coverage(
            scope="ui",
            base_cov={"cmd/ui/app/a.ts": {1: 1, 2: 0}},
            head_cov={"cmd/ui/app/a.ts": {1: 1, 2: 1}},
            base_sha="aaaaaaa",
            head_sha="bbbbbbb",
        )
        self.assertEqual(res["status"], "INCREASED")
        self.assertEqual(res["summary"]["delta_pp"], 50.0)

    def test_cli_compare_writes_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_lcov = root / "base.lcov"
            head_lcov = root / "head.lcov"
            out = root / "delta.json"
            base_lcov.write_text("SF:pkg/a.go\nDA:1,1\nend_of_record\n", encoding="utf-8")
            head_lcov.write_text("SF:pkg/a.go\nDA:1,0\nend_of_record\n", encoding="utf-8")
            rc = mod.main(
                [
                    "--scope",
                    "backend",
                    "--repo-root",
                    str(root),
                    "--base-lcov",
                    str(base_lcov),
                    "--head-lcov",
                    str(head_lcov),
                    "--base-sha",
                    "1111111",
                    "--head-sha",
                    "2222222",
                    "--output",
                    str(out),
                ]
            )
            self.assertEqual(rc, 0)
            data = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(data["status"], "DECREASED")
            self.assertEqual(data["summary"]["regressed_existing_lines_count"], 1)

    def test_cli_errors_on_missing_lcov_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "missing.lcov"
            existing = root / "ok.lcov"
            existing.write_text("", encoding="utf-8")
            self.assertEqual(
                mod.main(["--scope", "backend", "--base-lcov", str(missing)]),
                1,
            )
            self.assertEqual(
                mod.main(
                    [
                        "--scope",
                        "backend",
                        "--base-lcov",
                        str(existing),
                        "--head-lcov",
                        str(missing),
                    ]
                ),
                1,
            )


if __name__ == "__main__":
    unittest.main()
