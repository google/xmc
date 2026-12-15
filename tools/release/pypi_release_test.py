# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Unit tests for tools.release.pypi_release."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from tools.release import pypi_release


class ValidateReleaseTagTest(unittest.TestCase):
    """Tests for release tag validation."""

    def test_accepts_canonical_semver_and_pep440_tags(self) -> None:
        valid_tags = [
            "0.9.0",
            "1.0.0",
            "1.0.0a1",
            "1.0.0b2",
            "1.0.0rc1",
            "1.2.3.post1",
            "10.20.30rc0",
        ]
        for tag in valid_tags:
            with self.subTest(tag=tag):
                self.assertEqual(pypi_release.validate_release_tag(tag), tag)

    def test_rejects_non_release_or_non_canonical_tags(self) -> None:
        invalid_tags = [
            "",
            "nightly-2026-12-01.145",
            "v1.0.0",
            "v1.0.0rc1",
            "1.0.0-rc1",
            "1.0.0.dev0",
            "1.0.0+local",
            "1.0",
            "01.0.0",
            "1.0.0rc01",
            "1.0.0.post01",
            "1.0.0\n2.0.0",
        ]
        for tag in invalid_tags:
            with self.subTest(tag=tag):
                with self.assertRaisesRegex(pypi_release.ReleaseError, "Invalid PyPI release tag"):
                    pypi_release.validate_release_tag(tag)


class PackageNameTest(unittest.TestCase):
    """Tests for PyPI distribution name validation and normalization."""

    def test_normalizes_separators_per_pep_427(self) -> None:
        self.assertEqual(pypi_release.normalize_dist_name("xmc-metrics"), "xmc_metrics")
        self.assertEqual(
            pypi_release.normalize_dist_name("XManager--Cloud.Pkg"), "xmanager_cloud_pkg"
        )

    def test_rejects_invalid_package_names(self) -> None:
        for bad in ("", "-leading", "trailing-", "../escape", "has space"):
            with self.subTest(package=bad):
                with self.assertRaisesRegex(pypi_release.ReleaseError, "Invalid PyPI package name"):
                    pypi_release.validate_package_name(bad)


class StampVersionFileTest(unittest.TestCase):
    """Tests for stamping _version.py."""

    def test_stamps_single_version_assignment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            version_file = Path(tmp) / "_version.py"
            version_file.write_text(
                '"""Version module."""\n\n__version__ = "1.0.0.dev0"\n',
                encoding="utf-8",
            )
            pypi_release.stamp_version_file(version_file, "1.0.0rc1")
            self.assertEqual(
                version_file.read_text(encoding="utf-8"),
                '"""Version module."""\n\n__version__ = "1.0.0rc1"\n',
            )

    def test_appends_trailing_newline_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            version_file = Path(tmp) / "_version.py"
            version_file.write_text('__version__ = "1.0.0.dev0"', encoding="utf-8")
            pypi_release.stamp_version_file(version_file, "1.0.0rc1")
            self.assertEqual(
                version_file.read_text(encoding="utf-8"),
                '__version__ = "1.0.0rc1"\n',
            )

    def test_rejects_missing_version_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.py"
            with self.assertRaisesRegex(pypi_release.ReleaseError, "Version file not found"):
                pypi_release.stamp_version_file(missing, "1.0.0rc1")

    def test_rejects_symlink_version_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "real_version.py"
            target.write_text('__version__ = "1.0.0.dev0"\n', encoding="utf-8")
            link = Path(tmp) / "_version.py"
            link.symlink_to(target)
            with self.assertRaisesRegex(pypi_release.ReleaseError, "symlink"):
                pypi_release.stamp_version_file(link, "1.0.0rc1")
            self.assertEqual(target.read_text(encoding="utf-8"), '__version__ = "1.0.0.dev0"\n')

    def test_rejects_missing_version_assignment_without_modifying_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            version_file = Path(tmp) / "_version.py"
            original = "# no version here\n"
            version_file.write_text(original, encoding="utf-8")
            with self.assertRaisesRegex(pypi_release.ReleaseError, "found 0"):
                pypi_release.stamp_version_file(version_file, "1.0.0rc1")
            self.assertEqual(version_file.read_text(encoding="utf-8"), original)

    def test_rejects_duplicate_version_assignments_without_modifying_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            version_file = Path(tmp) / "_version.py"
            original = '__version__ = "0.1.0"\n__version__ = "0.2.0"\n'
            version_file.write_text(original, encoding="utf-8")
            with self.assertRaisesRegex(pypi_release.ReleaseError, "found 2"):
                pypi_release.stamp_version_file(version_file, "1.0.0rc1")
            self.assertEqual(version_file.read_text(encoding="utf-8"), original)

    def test_wraps_non_utf8_read_error_as_release_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            version_file = Path(tmp) / "_version.py"
            version_file.write_bytes(b"\xff\xfe\x00")
            with self.assertRaisesRegex(pypi_release.ReleaseError, "Failed to read version file"):
                pypi_release.stamp_version_file(version_file, "1.0.0rc1")

    def test_preserves_blank_lines_and_following_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            version_file = Path(tmp) / "_version.py"
            version_file.write_text(
                '"""Version module."""\n\n__version__ = "1.0.0.dev0"\n\nNEXT = 1\n',
                encoding="utf-8",
            )
            pypi_release.stamp_version_file(version_file, "1.2.3")
            self.assertEqual(
                version_file.read_text(encoding="utf-8"),
                '"""Version module."""\n\n__version__ = "1.2.3"\n\nNEXT = 1\n',
            )

    def test_wraps_read_permission_error_on_version_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            version_file = Path(tmp) / "_version.py"
            with mock.patch.object(os, "open", side_effect=PermissionError("denied")):
                with self.assertRaisesRegex(
                    pypi_release.ReleaseError, "Failed to read version file.*denied"
                ):
                    pypi_release.stamp_version_file(version_file, "1.0.0rc1")

    def test_rejects_non_regular_fifo_version_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fifo = Path(tmp) / "_version.fifo"
            os.mkfifo(fifo)
            with self.assertRaisesRegex(
                pypi_release.ReleaseError, "Refusing to read non-regular file"
            ):
                pypi_release.stamp_version_file(fifo, "1.0.0rc1")

    def test_rejects_oversized_version_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            version_file = Path(tmp) / "_version.py"
            padding = "#" * (pypi_release._MAX_VERSION_FILE_BYTES + 10)
            version_file.write_text(f'{padding}\n__version__ = "1.0.0.dev0"\n', encoding="utf-8")
            with self.assertRaisesRegex(pypi_release.ReleaseError, "exceeds maximum size"):
                pypi_release.stamp_version_file(version_file, "1.0.0rc1")

    def test_wraps_write_oserror_as_release_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            version_file = Path(tmp) / "_version.py"
            version_file.write_text('__version__ = "1.0.0.dev0"\n', encoding="utf-8")
            with mock.patch.object(
                pypi_release, "_open_regular_output_file", side_effect=OSError("disk full")
            ):
                with self.assertRaisesRegex(
                    pypi_release.ReleaseError, "Failed to write version file.*disk full"
                ):
                    pypi_release.stamp_version_file(version_file, "1.0.0rc1")


class VerifyDistDirTest(unittest.TestCase):
    """Tests for built distribution verification."""

    def test_accepts_exact_wheel_and_sdist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist_dir = Path(tmp)
            wheel = dist_dir / "xmc_metrics-1.0.0rc1-py3-none-any.whl"
            sdist = dist_dir / "xmc_metrics-1.0.0rc1.tar.gz"
            wheel.write_bytes(b"wheel")
            sdist.write_bytes(b"sdist")

            got_wheel, got_sdist = pypi_release.verify_dist_dir(dist_dir, "xmc-metrics", "1.0.0rc1")
            self.assertEqual(got_wheel, wheel)
            self.assertEqual(got_sdist, sdist)

    def test_rejects_missing_dist_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = Path(tmp) / "does_not_exist"
            with self.assertRaisesRegex(
                pypi_release.ReleaseError, "Distribution directory not found"
            ):
                pypi_release.verify_dist_dir(missing_dir, "xmc-metrics", "1.0.0rc1")

    def test_rejects_symlinked_dist_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real_dir = Path(tmp) / "real_dist"
            real_dir.mkdir()
            (real_dir / "xmc_metrics-1.0.0rc1-py3-none-any.whl").write_bytes(b"w")
            (real_dir / "xmc_metrics-1.0.0rc1.tar.gz").write_bytes(b"s")
            link_dir = Path(tmp) / "link_dist"
            link_dir.symlink_to(real_dir)
            with self.assertRaisesRegex(pypi_release.ReleaseError, "symlink"):
                pypi_release.verify_dist_dir(link_dir, "xmc-metrics", "1.0.0rc1")

    def test_wraps_unreadable_dist_dir_oserror(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist_dir = Path(tmp)
            with mock.patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
                with self.assertRaisesRegex(
                    pypi_release.ReleaseError, "Failed to list distribution directory.*denied"
                ):
                    pypi_release.verify_dist_dir(dist_dir, "xmc-metrics", "1.0.0rc1")

    def test_wraps_dist_dir_stat_oserror(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist_dir = Path(tmp)
            with mock.patch.object(Path, "is_dir", side_effect=PermissionError("denied")):
                with self.assertRaisesRegex(
                    pypi_release.ReleaseError, "Failed to stat distribution directory.*denied"
                ):
                    pypi_release.verify_dist_dir(dist_dir, "xmc-metrics", "1.0.0rc1")

    def test_wraps_dist_entry_stat_oserror(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist_dir = Path(tmp)
            (dist_dir / "xmc_metrics-1.0.0rc1-py3-none-any.whl").write_bytes(b"w")
            with mock.patch.object(Path, "is_file", side_effect=PermissionError("denied")):
                with self.assertRaisesRegex(
                    pypi_release.ReleaseError,
                    "Failed to stat entries in distribution directory.*denied",
                ):
                    pypi_release.verify_dist_dir(dist_dir, "xmc-metrics", "1.0.0rc1")

    def test_rejects_non_file_entry_even_when_valid_artifacts_exist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist_dir = Path(tmp)
            (dist_dir / "xmc_metrics-1.0.0rc1-py3-none-any.whl").write_bytes(b"w")
            (dist_dir / "xmc_metrics-1.0.0rc1.tar.gz").write_bytes(b"s")
            (dist_dir / "subdir").mkdir()
            with self.assertRaisesRegex(
                pypi_release.ReleaseError, r"Unexpected non-file entries.*\['subdir'\]"
            ):
                pypi_release.verify_dist_dir(dist_dir, "xmc-metrics", "1.0.0rc1")

    def test_rejects_version_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist_dir = Path(tmp)
            (dist_dir / "xmc_metrics-1.0.0.dev0-py3-none-any.whl").write_bytes(b"w")
            (dist_dir / "xmc_metrics-1.0.0.dev0.tar.gz").write_bytes(b"s")
            with self.assertRaisesRegex(pypi_release.ReleaseError, "Distribution mismatch"):
                pypi_release.verify_dist_dir(dist_dir, "xmc-metrics", "1.0.0rc1")

    def test_rejects_unexpected_extra_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist_dir = Path(tmp)
            (dist_dir / "xmc_metrics-1.0.0rc1-py3-none-any.whl").write_bytes(b"w")
            (dist_dir / "xmc_metrics-1.0.0rc1.tar.gz").write_bytes(b"s")
            (dist_dir / "unexpected.txt").write_text("stray", encoding="utf-8")
            with self.assertRaisesRegex(
                pypi_release.ReleaseError, r"unexpected=\['unexpected\.txt'\]"
            ):
                pypi_release.verify_dist_dir(dist_dir, "xmc-metrics", "1.0.0rc1")

    def test_rejects_missing_sdist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist_dir = Path(tmp)
            (dist_dir / "xmc_metrics-1.0.0rc1-py3-none-any.whl").write_bytes(b"w")
            with self.assertRaisesRegex(pypi_release.ReleaseError, r"sdists=\[\]"):
                pypi_release.verify_dist_dir(dist_dir, "xmc-metrics", "1.0.0rc1")

    def test_rejects_missing_wheel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist_dir = Path(tmp)
            (dist_dir / "xmc_metrics-1.0.0rc1.tar.gz").write_bytes(b"s")
            with self.assertRaisesRegex(pypi_release.ReleaseError, r"wheels=\[\]"):
                pypi_release.verify_dist_dir(dist_dir, "xmc-metrics", "1.0.0rc1")

    def test_accepts_wheel_with_optional_pep_427_build_tag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist_dir = Path(tmp)
            wheel = dist_dir / "xmc_metrics-1.0.0rc1-1-py3-none-any.whl"
            sdist = dist_dir / "xmc_metrics-1.0.0rc1.tar.gz"
            wheel.write_bytes(b"wheel")
            sdist.write_bytes(b"sdist")

            got_wheel, got_sdist = pypi_release.verify_dist_dir(dist_dir, "xmc-metrics", "1.0.0rc1")
            self.assertEqual(got_wheel, wheel)
            self.assertEqual(got_sdist, sdist)

    def test_rejects_symlink_in_dist_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "outside.whl"
            outside.write_bytes(b"outside")
            dist_dir = Path(tmp) / "dist"
            dist_dir.mkdir()
            (dist_dir / "xmc_metrics-1.0.0rc1-py3-none-any.whl").symlink_to(outside)
            (dist_dir / "xmc_metrics-1.0.0rc1.tar.gz").write_bytes(b"s")
            with self.assertRaisesRegex(pypi_release.ReleaseError, "Unexpected non-file entries"):
                pypi_release.verify_dist_dir(dist_dir, "xmc-metrics", "1.0.0rc1")

    def test_accepts_wheel_with_compressed_pep_427_tags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist_dir = Path(tmp)
            wheel = (
                dist_dir
                / "xmc_metrics-1.0.0rc1-py2.py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl"
            )
            sdist = dist_dir / "xmc_metrics-1.0.0rc1.tar.gz"
            wheel.write_bytes(b"wheel")
            sdist.write_bytes(b"sdist")

            got_wheel, got_sdist = pypi_release.verify_dist_dir(dist_dir, "xmc-metrics", "1.0.0rc1")
            self.assertEqual(got_wheel, wheel)
            self.assertEqual(got_sdist, sdist)

    def test_rejects_malformed_wheel_tag_component_counts(self) -> None:
        malformed_wheels = [
            "xmc_metrics-1.0.0rc1-py3.whl",
            "xmc_metrics-1.0.0rc1-py3-none.whl",
            "xmc_metrics-1.0.0rc1-1-py3-none-any-extra.whl",
            "xmc_metrics-1.0.0rc1-notdigit-py3-none-any.whl",
            "xmc_metrics-1.0.0rc1-py3-none-any;id.whl",
            "xmc_metrics-1.0.0rc1-py3-none-any .whl",
            "xmc_metrics-1.0.0rc1-py3-none-any\nfoo.whl",
            "xmc_metrics-1.0.0rc1-.-..-....whl",
        ]
        for wheel_name in malformed_wheels:
            with self.subTest(wheel=wheel_name):
                with tempfile.TemporaryDirectory() as tmp:
                    dist_dir = Path(tmp)
                    (dist_dir / wheel_name).write_bytes(b"w")
                    (dist_dir / "xmc_metrics-1.0.0rc1.tar.gz").write_bytes(b"s")
                    with self.assertRaisesRegex(pypi_release.ReleaseError, r"wheels=\[\]"):
                        pypi_release.verify_dist_dir(dist_dir, "xmc-metrics", "1.0.0rc1")

    def test_rejects_multiple_matching_wheels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist_dir = Path(tmp)
            (dist_dir / "xmc_metrics-1.0.0rc1-py3-none-any.whl").write_bytes(b"w1")
            (dist_dir / "xmc_metrics-1.0.0rc1-cp313-cp313-linux_x86_64.whl").write_bytes(b"w2")
            (dist_dir / "xmc_metrics-1.0.0rc1.tar.gz").write_bytes(b"s")
            with self.assertRaisesRegex(pypi_release.ReleaseError, "Distribution mismatch"):
                pypi_release.verify_dist_dir(dist_dir, "xmc-metrics", "1.0.0rc1")


class ExitGateManifestTest(unittest.TestCase):
    """Tests for OSS Exit Gate manifest generation."""

    def test_writes_explicit_version_pinned_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest_path = Path(tmp) / "nested" / "manifest.json"
            pypi_release.write_exit_gate_manifest(manifest_path, ["xmc-metrics"], "1.0.0rc1")
            parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(
                parsed,
                {
                    "publish_all": False,
                    "publishing_groups": [
                        {
                            "packages": [
                                {"name": "xmc-metrics", "version": "1.0.0rc1"},
                            ]
                        }
                    ],
                },
            )

    def test_builds_manifest_preserving_multiple_package_order(self) -> None:
        payload = pypi_release.build_exit_gate_manifest(["xmc-metrics", "xmanager-cloud"], "1.2.0")
        self.assertEqual(
            payload,
            {
                "publish_all": False,
                "publishing_groups": [
                    {
                        "packages": [
                            {"name": "xmc-metrics", "version": "1.2.0"},
                            {"name": "xmanager-cloud", "version": "1.2.0"},
                        ]
                    }
                ],
            },
        )

    def test_rejects_empty_packages(self) -> None:
        with self.assertRaisesRegex(pypi_release.ReleaseError, "At least one package is required"):
            pypi_release.build_exit_gate_manifest([], "1.0.0rc1")

    def test_rejects_normalized_duplicate_packages(self) -> None:
        with self.assertRaisesRegex(pypi_release.ReleaseError, "Duplicate package in manifest"):
            pypi_release.build_exit_gate_manifest(["xmc-metrics", "xmc_metrics"], "1.0.0rc1")

    def test_wraps_manifest_write_oserror_as_release_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_dir = Path(tmp) / "already_a_dir"
            target_dir.mkdir()
            with self.assertRaisesRegex(
                pypi_release.ReleaseError, "Failed to write Exit Gate manifest"
            ):
                pypi_release.write_exit_gate_manifest(target_dir, ["xmc-metrics"], "1.0.0rc1")

    def test_wraps_manifest_nul_byte_path_as_release_error(self) -> None:
        with self.assertRaisesRegex(
            pypi_release.ReleaseError, "Failed to write Exit Gate manifest"
        ):
            pypi_release.write_exit_gate_manifest(Path("bad\x00path"), ["xmc-metrics"], "1.0.0rc1")

    def test_rejects_symlink_manifest_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            victim = Path(tmp) / "victim.txt"
            victim.write_text("original", encoding="utf-8")
            link = Path(tmp) / "manifest.json"
            link.symlink_to(victim)
            with self.assertRaisesRegex(
                pypi_release.ReleaseError, "Failed to write Exit Gate manifest"
            ):
                pypi_release.write_exit_gate_manifest(link, ["xmc-metrics"], "1.0.0rc1")
            self.assertEqual(victim.read_text(encoding="utf-8"), "original")

    def test_rejects_non_regular_fifo_manifest_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fifo = Path(tmp) / "manifest.fifo"
            os.mkfifo(fifo)
            reader_fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
            try:
                with self.assertRaisesRegex(
                    pypi_release.ReleaseError, "Refusing to write non-regular file"
                ):
                    pypi_release.write_exit_gate_manifest(fifo, ["xmc-metrics"], "1.0.0rc1")
                self.assertEqual(os.read(reader_fd, 64), b"")
            finally:
                os.close(reader_fd)


class GithubOutputTest(unittest.TestCase):
    """Tests for GitHub Actions output file writing."""

    def test_appends_preserving_existing_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gh_output = Path(tmp) / "github_output.txt"
            gh_output.write_text("existing=1\n", encoding="utf-8")
            pypi_release._write_github_output(gh_output, "version", "1.0.0rc1")
            self.assertEqual(
                gh_output.read_text(encoding="utf-8"),
                "existing=1\nversion=1.0.0rc1\n",
            )

    def test_rejects_multiline_value(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gh_output = Path(tmp) / "github_output.txt"
            with self.assertRaisesRegex(
                pypi_release.ReleaseError, "Refusing to write multiline GitHub output"
            ):
                pypi_release._write_github_output(gh_output, "version", "1.0.0\ninjected=true")

    def test_rejects_invalid_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gh_output = Path(tmp) / "github_output.txt"
            for bad_key in ("", "a=b", "a\nb", "a\rb", "version<<EOF", "ver\x00sion", "1bad"):
                with self.subTest(key=bad_key):
                    with self.assertRaisesRegex(
                        pypi_release.ReleaseError, "Invalid GitHub output key"
                    ):
                        pypi_release._write_github_output(gh_output, bad_key, "1.0.0rc1")

    def test_rejects_symlink_github_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            victim = Path(tmp) / "victim.txt"
            victim.write_text("original\n", encoding="utf-8")
            link = Path(tmp) / "github_output.txt"
            link.symlink_to(victim)
            with self.assertRaisesRegex(pypi_release.ReleaseError, "Failed to write GitHub output"):
                pypi_release._write_github_output(link, "version", "1.0.0rc1")
            self.assertEqual(victim.read_text(encoding="utf-8"), "original\n")

    def test_rejects_non_regular_fifo_github_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fifo = Path(tmp) / "github_output.fifo"
            os.mkfifo(fifo)
            reader_fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
            try:
                with self.assertRaisesRegex(
                    pypi_release.ReleaseError, "Refusing to write non-regular file"
                ):
                    pypi_release._write_github_output(fifo, "version", "1.0.0rc1")
                self.assertEqual(os.read(reader_fd, 64), b"")
            finally:
                os.close(reader_fd)

    def test_wraps_nul_byte_path_as_release_error(self) -> None:
        with self.assertRaisesRegex(pypi_release.ReleaseError, "Failed to write GitHub output"):
            pypi_release._write_github_output(Path("bad\x00path"), "version", "1.0.0rc1")

    def test_wraps_missing_parent_oserror(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gh_output = Path(tmp) / "no_such_dir" / "github_output.txt"
            with self.assertRaisesRegex(pypi_release.ReleaseError, "Failed to write GitHub output"):
                pypi_release._write_github_output(gh_output, "version", "1.0.0rc1")


class CliMainTest(unittest.TestCase):
    """Tests for CLI subcommands and exit codes."""

    def test_validate_tag_prints_version_without_github_output(self) -> None:
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = pypi_release.main(["validate-tag", "--tag", "1.0.0rc1"])
        self.assertEqual(rc, 0)
        self.assertEqual(stdout.getvalue().strip(), "1.0.0rc1")

    def test_validate_tag_writes_github_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gh_output = Path(tmp) / "github_output.txt"
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                rc = pypi_release.main(
                    ["validate-tag", "--tag", "1.0.0rc1", "--github-output", str(gh_output)]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(stdout.getvalue().strip(), "1.0.0rc1")
            self.assertEqual(gh_output.read_text(encoding="utf-8"), "version=1.0.0rc1\n")

    def test_validate_tag_rejects_empty_github_output_path(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            rc = pypi_release.main(["validate-tag", "--tag", "1.0.0rc1", "--github-output", ""])
        self.assertEqual(rc, 1)
        self.assertIn("GitHub output path must not be empty", stderr.getvalue())

    def test_validate_tag_invalid_returns_nonzero_and_prints_error(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            rc = pypi_release.main(["validate-tag", "--tag", "nightly-2026-12-01.145"])
        self.assertEqual(rc, 1)
        self.assertIn("Invalid PyPI release tag", stderr.getvalue())

    def test_stamp_version_subcommand_updates_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            version_file = Path(tmp) / "_version.py"
            version_file.write_text('__version__ = "1.0.0.dev0"\n', encoding="utf-8")
            rc = pypi_release.main(
                ["stamp-version", "--version", "1.2.1", "--version-file", str(version_file)]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(version_file.read_text(encoding="utf-8"), '__version__ = "1.2.1"\n')

    def test_verify_dist_subcommand_prints_verified_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist_dir = Path(tmp)
            (dist_dir / "xmc_metrics-1.2.1-py3-none-any.whl").write_bytes(b"w")
            (dist_dir / "xmc_metrics-1.2.1.tar.gz").write_bytes(b"s")
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                rc = pypi_release.main(
                    [
                        "verify-dist",
                        "--dist-dir",
                        str(dist_dir),
                        "--package",
                        "xmc-metrics",
                        "--version",
                        "1.2.1",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertIn("xmc_metrics-1.2.1-py3-none-any.whl", stdout.getvalue())
            self.assertIn("xmc_metrics-1.2.1.tar.gz", stdout.getvalue())

    def test_write_manifest_subcommand_supports_repeatable_package_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest_file = Path(tmp) / "manifest.json"
            rc = pypi_release.main(
                [
                    "write-manifest",
                    "--output",
                    str(manifest_file),
                    "--version",
                    "1.2.1",
                    "--package",
                    "xmc-metrics",
                    "--package",
                    "xmanager-cloud",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(
                json.loads(manifest_file.read_text(encoding="utf-8")),
                {
                    "publish_all": False,
                    "publishing_groups": [
                        {
                            "packages": [
                                {"name": "xmc-metrics", "version": "1.2.1"},
                                {"name": "xmanager-cloud", "version": "1.2.1"},
                            ]
                        }
                    ],
                },
            )


if __name__ == "__main__":
    unittest.main()
