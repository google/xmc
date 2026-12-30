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
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools.coverage import check_coverage_delta as mod


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_repo(tmp: str) -> Path:
    repo = Path(tmp)
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    return repo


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


class LineMappingTests(unittest.TestCase):
    def test_map_unchanged_line_across_insert_delete_replace(self) -> None:
        diff = (
            "@@ -2,0 +3,2 @@\n+a\n+b\n"
            "@@ -5,2 +7,1 @@\n-old1\n-old2\n+new1\n"
            "@@ -9,1 +10,0 @@\n-gone\n"
        )
        hunks = mod.parse_u0_hunks(diff)
        self.assertEqual(mod.map_unchanged_line(1, hunks), 1)
        self.assertEqual(mod.map_unchanged_line(2, hunks), 2)
        self.assertEqual(mod.map_unchanged_line(3, hunks), 5)
        self.assertIsNone(mod.map_unchanged_line(5, hunks))
        self.assertIsNone(mod.map_unchanged_line(6, hunks))
        self.assertEqual(mod.map_unchanged_line(7, hunks), 8)
        self.assertIsNone(mod.map_unchanged_line(9, hunks))
        self.assertEqual(mod.map_unchanged_line(10, hunks), 10)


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
            repo = _init_repo(str(root / "repo"))
            (repo / "pkg").mkdir(parents=True)
            (repo / "pkg/a.go").write_text("package pkg\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "base")
            base_lcov = root / "base.lcov"
            head_lcov = root / "head.lcov"
            out = root / "delta.json"
            summary = root / "summary.md"
            base_lcov.write_text("SF:pkg/a.go\nDA:1,1\nend_of_record\n", encoding="utf-8")
            head_lcov.write_text("SF:pkg/a.go\nDA:1,0\nend_of_record\n", encoding="utf-8")
            rc = mod.main(
                [
                    "--scope",
                    "backend",
                    "--repo-root",
                    str(repo),
                    "--base-ref",
                    "HEAD",
                    "--head-ref",
                    "HEAD",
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
                    "--summary-out",
                    str(summary),
                ]
            )
            self.assertEqual(rc, 0)
            data = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(data["status"], "DECREASED")
            self.assertEqual(data["summary"]["regressed_existing_lines_count"], 1)
            self.assertIn("`pkg/a.go`", summary.read_text(encoding="utf-8"))

    def test_deleted_test_in_multi_test_package_and_sole_ui_importer(self) -> None:
        # Multi-test backend package: `a_test.go` deleted while `b_test.go` remains,
        # so `deleted_test_targets` is empty yet `a.go` disappears from `head_cov`.
        res_backend = mod.compare_coverage(
            scope="backend",
            base_cov={
                "pkg/foo/a.go": {10: 1, 11: 2, 12: 0},
                "pkg/foo/b.go": {20: 1, 21: 1},
            },
            head_cov={
                "pkg/foo/b.go": {20: 1, 21: 1},
            },
            base_sha="1111111",
            head_sha="2222222",
            deleted_test_targets=[],
        )
        self.assertEqual(res_backend["status"], "DECREASED")
        self.assertEqual(res_backend["summary"]["regressed_existing_lines_count"], 2)
        self.assertEqual(res_backend["summary"]["head_lines_hit"], 2)
        self.assertEqual(res_backend["summary"]["head_lines_found"], 5)
        self.assertEqual(res_backend["files"][0]["path"], "pkg/foo/a.go")
        self.assertEqual(res_backend["files"][0]["head_pct"], 0.0)
        self.assertEqual(res_backend["files"][0]["regressed_lines"], [10, 11])

        # UI sole-importer edge case: deleting `foo_test.ts` drops `foo.ts` from V8 LCOV.
        res_ui = mod.compare_coverage(
            scope="ui",
            base_cov={"cmd/ui/app/foo.ts": {1: 1, 2: 3}},
            head_cov={},
            base_sha="aaaaaaa",
            head_sha="bbbbbbb",
        )
        self.assertEqual(res_ui["status"], "DECREASED")
        self.assertEqual(res_ui["summary"]["regressed_existing_lines_count"], 2)
        self.assertEqual(res_ui["files"][0]["regressed_lines"], [1, 2])

    def test_cli_raises_when_git_diff_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(RuntimeError):
                mod.main(
                    [
                        "--scope",
                        "backend",
                        "--repo-root",
                        str(root),
                        "--base-ref",
                        "nonexistent-base",
                        "--head-ref",
                        "HEAD",
                    ]
                )

    def test_ignores_pure_dilution_from_new_prod_lines(self) -> None:
        base = {"pkg/foo/bar.go": dict.fromkeys(range(1, 21), 1)}
        head_lines = dict.fromkeys(range(1, 25), 1)
        head_lines[25] = 0
        res = mod.compare_coverage(
            scope="backend",
            base_cov=base,
            head_cov={"pkg/foo/bar.go": head_lines},
            base_sha="1111111",
            head_sha="2222222",
            modified_paths={"pkg/foo/bar.go"},
            hunks_by_base_path={"pkg/foo/bar.go": [(20, 0, 21, 5)]},
        )
        self.assertEqual(res["status"], "UNCHANGED")
        self.assertTrue(res["dilution_only"])
        self.assertEqual(res["summary"]["delta_pp"], -4.0)

    def test_deleted_and_renamed_prod_files(self) -> None:
        res_del = mod.compare_coverage(
            scope="backend",
            base_cov={"pkg/foo/dead.go": {1: 1, 2: 1}},
            head_cov={},
            base_sha="1111111",
            head_sha="2222222",
            deleted_paths={"pkg/foo/dead.go"},
        )
        self.assertEqual(res_del["status"], "UNCHANGED")

        res_ren = mod.compare_coverage(
            scope="backend",
            base_cov={"pkg/foo/old.go": {1: 1, 2: 1}, "pkg/foo/old_test.go": {1: 1}},
            head_cov={"pkg/foo/new.go": {1: 1, 2: 1, 3: 1}, "pkg/foo/old_test.go": {1: 0}},
            base_sha="1111111",
            head_sha="2222222",
            renames={"pkg/foo/old.go": "pkg/foo/new.go"},
            modified_paths={"pkg/foo/old.go"},
            hunks_by_base_path={"pkg/foo/old.go": [(2, 0, 3, 1)]},
        )
        self.assertEqual(res_ren["status"], "UNCHANGED")

    def test_cli_status_override_and_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "delta.json"
            summary = Path(tmp) / "summary.md"
            rc = mod.main(
                [
                    "--scope",
                    "backend",
                    "--base-sha",
                    "abcdef1234",
                    "--head-sha",
                    "9876543210",
                    "--status-override",
                    "NOT_INSTRUMENTED",
                    "--trigger-reason",
                    "non_instrumented_test_files_only",
                    "--output",
                    str(out),
                    "--summary-out",
                    str(summary),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(
                json.loads(out.read_text(encoding="utf-8"))["status"], "NOT_INSTRUMENTED"
            )
            self.assertIn("NOT_INSTRUMENTED", summary.read_text(encoding="utf-8"))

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

    def test_cli_raises_when_per_file_git_diff_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_lcov = root / "base.lcov"
            head_lcov = root / "head.lcov"
            base_lcov.write_text("SF:pkg/a.go\nDA:1,1\nend_of_record\n", encoding="utf-8")
            head_lcov.write_text("SF:pkg/a.go\nDA:1,1\nend_of_record\n", encoding="utf-8")
            responses = [
                subprocess.CompletedProcess([], 0, stdout="M\tpkg/a.go\n", stderr=""),
                subprocess.CompletedProcess([], 128, stdout="", stderr="fatal: bad object"),
            ]
            with (
                mock.patch.object(mod, "run_git", side_effect=responses),
                self.assertRaisesRegex(RuntimeError, "pkg/a.go"),
            ):
                mod.main(
                    [
                        "--scope",
                        "backend",
                        "--repo-root",
                        str(root),
                        "--base-ref",
                        "main",
                        "--head-ref",
                        "HEAD",
                        "--base-lcov",
                        str(base_lcov),
                        "--head-lcov",
                        str(head_lcov),
                    ]
                )


if __name__ == "__main__":
    unittest.main()
