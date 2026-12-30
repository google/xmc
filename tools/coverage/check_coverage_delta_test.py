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
            "@@ -2,0 +3,2 @@\n"  # insert 2 lines after line 2
            "+a\n+b\n"
            "@@ -5,2 +7,1 @@\n"  # replace lines 5-6 with 1 line
            "-old1\n-old2\n+new1\n"
            "@@ -9,1 +10,0 @@\n"  # delete line 9
            "-gone\n"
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
        base = {"pkg/foo/bar.go": {1: 1, 2: 2, 3: 1, 4: 0}}
        head = {"pkg/foo/bar.go": {1: 1, 2: 0, 3: 1, 4: 0}}
        res = mod.compare_coverage(
            scope="backend",
            base_cov=base,
            head_cov=head,
            base_sha="1111111",
            head_sha="2222222",
        )
        self.assertEqual(res["status"], "DECREASED")
        self.assertFalse(res["dilution_only"])
        self.assertEqual(res["summary"]["regressed_existing_lines_count"], 1)
        self.assertEqual(res["files"][0]["regressed_lines"], [2])

    def test_ignores_pure_dilution_from_new_prod_lines(self) -> None:
        base = {"pkg/foo/bar.go": dict.fromkeys(range(1, 21), 1)}  # 20/20 = 100%
        # 5 new lines added after line 20: 4 hit, 1 missed -> 24/25 = 96% (dilution only)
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
        self.assertEqual(res["summary"]["regressed_existing_lines_count"], 0)
        self.assertEqual(res["summary"]["delta_pp"], -4.0)

    def test_deleted_prod_file_is_not_counted_as_regression(self) -> None:
        res = mod.compare_coverage(
            scope="backend",
            base_cov={"pkg/foo/dead.go": {1: 1, 2: 1}},
            head_cov={},
            base_sha="1111111",
            head_sha="2222222",
            deleted_paths={"pkg/foo/dead.go"},
        )
        self.assertEqual(res["status"], "UNCHANGED")
        self.assertEqual(res["summary"]["regressed_existing_lines_count"], 0)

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

    def test_renamed_prod_file_tracks_coverage_and_ignores_test_files(self) -> None:
        res = mod.compare_coverage(
            scope="backend",
            base_cov={
                "pkg/foo/old.go": {1: 1, 2: 1},
                "pkg/foo/old_test.go": {1: 1},
            },
            head_cov={
                "pkg/foo/new.go": {1: 1, 2: 1, 3: 1},
                "pkg/foo/old_test.go": {1: 0},
            },
            base_sha="1111111",
            head_sha="2222222",
            renames={"pkg/foo/old.go": "pkg/foo/new.go"},
            modified_paths={"pkg/foo/old.go"},
            hunks_by_base_path={"pkg/foo/old.go": [(2, 0, 3, 1)]},
        )
        self.assertEqual(res["status"], "UNCHANGED")
        self.assertEqual(res["summary"]["regressed_existing_lines_count"], 0)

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


class DetectTriggerTests(unittest.TestCase):
    def test_deleted_and_added_and_non_instrumented_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(tmp)
            (repo / "pkg/foo").mkdir(parents=True)
            (repo / "pkg/foo/BUILD.bazel").write_text("# build\n", encoding="utf-8")
            (repo / "pkg/foo/bar.go").write_text("package foo\n", encoding="utf-8")
            (repo / "pkg/foo/bar_test.go").write_text("package foo\n", encoding="utf-8")
            (repo / "test/e2e").mkdir(parents=True)
            (repo / "test/e2e/test_smoke.py").write_text("def test_ok(): pass\n", encoding="utf-8")
            (repo / "cmd/ui/app").mkdir(parents=True)
            (repo / "cmd/ui/app/a_test.ts").write_text("it('x', () => {});\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "base")

            # Add-only test PR does not trigger base coverage run.
            _git(repo, "checkout", "-b", "add-only")
            (repo / "pkg/foo/extra_test.go").write_text("package foo\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "add test")
            trig_add = mod.detect_trigger(
                base_ref="main", head_ref="HEAD", scope="backend", repo_root=repo
            )
            self.assertFalse(trig_add["should_run"])
            self.assertEqual(trig_add["reason"], "added_test_files_only")

            # Deleting an instrumented test file triggers backend delta with its package.
            _git(repo, "checkout", "-b", "del-test", "main")
            (repo / "pkg/foo/bar_test.go").unlink()
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "delete test")
            trig_del = mod.detect_trigger(
                base_ref="main", head_ref="HEAD", scope="backend", repo_root=repo
            )
            self.assertTrue(trig_del["should_run"])
            self.assertEqual(trig_del["deleted_test_files"], ["pkg/foo/bar_test.go"])
            self.assertEqual(trig_del["affected_packages"], ["//pkg/foo:all"])

            # Modifying non-instrumented test/e2e/ does not trigger backend delta.
            _git(repo, "checkout", "-b", "e2e-only", "main")
            (repo / "test/e2e/test_smoke.py").write_text(
                "def test_ok(): assert True\n", encoding="utf-8"
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "edit e2e")
            trig_e2e = mod.detect_trigger(
                base_ref="main", head_ref="HEAD", scope="backend", repo_root=repo
            )
            self.assertFalse(trig_e2e["should_run"])
            self.assertEqual(trig_e2e["non_instrumented_test_files"], ["test/e2e/test_smoke.py"])

            # Modifying cmd/ui/app/a_test.ts triggers ui scope.
            _git(repo, "checkout", "-b", "ui-edit", "main")
            (repo / "cmd/ui/app/a_test.ts").write_text("it('y', () => {});\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "edit ui test")
            trig_ui = mod.detect_trigger(
                base_ref="main", head_ref="HEAD", scope="ui", repo_root=repo
            )
            self.assertTrue(trig_ui["should_run"])
            self.assertEqual(trig_ui["modified_test_files"], ["cmd/ui/app/a_test.ts"])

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
            data = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(data["status"], "NOT_INSTRUMENTED")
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

    def test_cli_check_trigger_writes_github_output_and_packages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _init_repo(str(root / "repo"))
            (repo / "pkg/foo").mkdir(parents=True)
            (repo / "pkg/foo/BUILD.bazel").write_text("# build\n", encoding="utf-8")
            (repo / "pkg/foo/a_test.go").write_text("package foo\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "base")
            (repo / "pkg/foo/a_test.go").write_text("package foo\n// changed\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "edit test")

            gh_out = root / "gh.env"
            pkg_out = root / "pkgs.txt"
            rc = mod.main(
                [
                    "--scope",
                    "backend",
                    "--repo-root",
                    str(repo),
                    "--base-ref",
                    "HEAD~1",
                    "--head-ref",
                    "HEAD",
                    "--check-trigger",
                    "--github-output",
                    str(gh_out),
                    "--packages-out",
                    str(pkg_out),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertIn("should_run=true\n", gh_out.read_text(encoding="utf-8"))
            self.assertEqual(pkg_out.read_text(encoding="utf-8").strip(), "//pkg/foo:all")

    def test_detect_trigger_renames_and_copies(self) -> None:
        cases: list[tuple[str, bool, list[str], list[str], list[str]]] = [
            ("R100\tpkg/foo/a_test.go\tpkg/foo/a.go\n", True, [], ["pkg/foo/a_test.go"], []),
            ("R100\tpkg/foo/a.go\tpkg/foo/a_test.go\n", False, [], [], ["pkg/foo/a_test.go"]),
            (
                "R090\tpkg/foo/a_test.go\tpkg/foo/b_test.go\n",
                True,
                [],
                ["pkg/foo/a_test.go"],
                ["pkg/foo/b_test.go"],
            ),
            ("C100\tpkg/foo/a_test.go\tpkg/foo/b_test.go\n", False, [], [], ["pkg/foo/b_test.go"]),
            ("C100\tpkg/foo/a_test.go\tpkg/foo/b.go\n", False, [], [], []),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg/foo").mkdir(parents=True)
            (root / "pkg/foo/BUILD.bazel").write_text("# build\n", encoding="utf-8")
            for diff_line, should_run, modified, deleted, added in cases:
                with self.subTest(diff_line=diff_line.strip()):

                    def fake_git(
                        args: list[str], *, cwd: Path, line: str = diff_line
                    ) -> subprocess.CompletedProcess[str]:
                        del cwd
                        if args and args[0] == "diff":
                            return subprocess.CompletedProcess(args, 0, stdout=line, stderr="")
                        rc = 0 if args[-1].endswith("pkg/foo/BUILD.bazel") else 1
                        return subprocess.CompletedProcess(args, rc, stdout="", stderr="")

                    with mock.patch.object(mod, "run_git", side_effect=fake_git):
                        res = mod.detect_trigger(
                            base_ref="main", head_ref="HEAD", scope="backend", repo_root=root
                        )
                    self.assertEqual(res["should_run"], should_run)
                    self.assertEqual(res["modified_test_files"], modified)
                    self.assertEqual(res["deleted_test_files"], deleted)
                    self.assertEqual(res["added_test_files"], added)

    def test_resolve_affected_packages_caches_directories_per_call(self) -> None:
        calls: list[str] = []

        def fake_git(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
            del cwd
            target = args[-1]
            calls.append(target)
            rc = 0 if target == "main:pkg/a/BUILD.bazel" else 1
            return subprocess.CompletedProcess(args, rc, stdout="", stderr="")

        paths = [
            ("pkg/a/b/x.go", True),
            ("pkg/a/b/y.go", True),
            ("pkg/a/c/z.go", True),
        ]
        with mock.patch.object(mod, "run_git", side_effect=fake_git):
            first = mod._resolve_affected_packages(paths, base_ref="main", repo_root=Path("/repo"))
            first_count = len(calls)
            second = mod._resolve_affected_packages(paths, base_ref="main", repo_root=Path("/repo"))
        self.assertEqual(first, ["//pkg/a:all"])
        self.assertEqual(second, ["//pkg/a:all"])
        # pkg/a/b (2), pkg/a (1), pkg/a/c (2) = 5 lookups per call; no global stale cache.
        self.assertEqual(first_count, 5)
        self.assertEqual(len(calls), 10)


if __name__ == "__main__":
    unittest.main()
