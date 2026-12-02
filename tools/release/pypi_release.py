#!/usr/bin/env python3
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

"""Pure-stdlib release helper for .github/workflows/release-pypi.yml.

Validates PEP 440 SemVer release tags, stamps package _version.py modules,
verifies built wheel/sdist filenames against the expected version, and writes
explicit version-pinned OSS Exit Gate manifest.json files.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import re
import stat
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import IO

_NUM_SEGMENT = r"(?:0|[1-9][0-9]*)"
_RELEASE_TAG_RE = re.compile(
    rf"^{_NUM_SEGMENT}\.{_NUM_SEGMENT}\.{_NUM_SEGMENT}"
    rf"(?:(?:a|b|rc){_NUM_SEGMENT}|\.post{_NUM_SEGMENT})?$"
)
_PACKAGE_NAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")
_VERSION_LINE_RE = re.compile(r'^__version__[ \t]*=[ \t]*["\'][^"\']*["\'][ \t]*$', re.MULTILINE)
_GITHUB_OUTPUT_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_MAX_VERSION_FILE_BYTES = 64 * 1024


class ReleaseError(ValueError):
    """Raised when release tag, version file, or distribution validation fails."""


def validate_release_tag(tag: str) -> str:
    """Validate that a git tag is a canonical PEP 440 release version.

    Rejects nightly tags, leading 'v' prefixes, dev/local versions, leading-zero
    numeric segments, and non-canonical pre-release separators (e.g. '1.0.0-rc1').

    Args:
        tag: Git tag name (for example '1.0.0', '1.0.0rc1', or '1.2.0.post1').

    Returns:
        The validated version string.

    Raises:
        ReleaseError: If tag does not match the canonical release version format.
    """
    if not _RELEASE_TAG_RE.fullmatch(tag):
        raise ReleaseError(
            f"Invalid PyPI release tag {tag!r}: expected canonical PEP 440 "
            "SemVer such as '1.0.0', '1.0.0rc1', or '1.2.0.post1' "
            "(no leading 'v', no hyphenated pre-releases, no nightly tags)."
        )
    return tag


def validate_package_name(package: str) -> str:
    """Validate a PyPI distribution name.

    Args:
        package: PyPI distribution name (for example 'xmc-metrics').

    Returns:
        The validated distribution name.

    Raises:
        ReleaseError: If package is empty or contains invalid characters.
    """
    if not _PACKAGE_NAME_RE.fullmatch(package):
        raise ReleaseError(
            f"Invalid PyPI package name {package!r}: expected ASCII letters, "
            "digits, '.', '_', or '-' starting and ending with an alphanumeric."
        )
    return package


def normalize_dist_name(package: str) -> str:
    """Normalize a PyPI package name for PEP 427 / PEP 625 filenames.

    Args:
        package: Validated PyPI distribution name.

    Returns:
        Lowercase distribution filename prefix with runs of '-', '_', '.'
        replaced by a single underscore.

    Raises:
        ReleaseError: If package is empty or contains invalid characters.
    """
    validate_package_name(package)
    return re.sub(r"[-_.]+", "_", package).lower()


def _read_regular_file(path: Path, max_bytes: int) -> str:
    """Read a regular UTF-8 file up to max_bytes without following symlinks or blocking."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"Refusing to read non-regular file: {path}")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > max_bytes:
        raise ReleaseError(f"Version file {path} exceeds maximum size of {max_bytes} bytes.")
    return raw.decode("utf-8")


def stamp_version_file(version_file: Path, version: str) -> None:
    """Stamp __version__ in a Python version module in place.

    Args:
        version_file: Path to the _version.py file to update.
        version: Canonical PEP 440 release version string.

    Raises:
        ReleaseError: If version is invalid, version_file does not exist,
            is a symlink or non-regular file, exceeds size limits, cannot be
            read or written as UTF-8, or does not contain exactly one
            __version__ assignment line.
    """
    validated = validate_release_tag(version)
    try:
        original = _read_regular_file(version_file, _MAX_VERSION_FILE_BYTES)
    except FileNotFoundError as exc:
        raise ReleaseError(f"Version file not found: {version_file}") from exc
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        if isinstance(exc, OSError) and exc.errno == errno.ELOOP:
            raise ReleaseError(f"Refusing to read symlink version file: {version_file}") from exc
        raise ReleaseError(f"Failed to read version file {version_file}: {exc}") from exc

    updated, count = _VERSION_LINE_RE.subn(f'__version__ = "{validated}"', original)
    if count != 1:
        raise ReleaseError(
            f"Expected exactly 1 __version__ assignment in {version_file}, found {count}."
        )
    if not updated.endswith("\n"):
        updated += "\n"
    try:
        with _open_regular_output_file(version_file, append=False) as handle:
            handle.write(updated)
    except (OSError, ValueError) as exc:
        raise ReleaseError(f"Failed to write version file {version_file}: {exc}") from exc


def verify_dist_dir(dist_dir: Path, package: str, version: str) -> tuple[Path, Path]:
    """Verify that dist_dir contains only the expected wheel and sdist.

    Args:
        dist_dir: Directory containing built distribution artifacts.
        package: Expected PyPI distribution name (for example 'xmc-metrics').
        version: Expected canonical PEP 440 version string.

    Returns:
        A (wheel_path, sdist_path) tuple pointing to the verified artifacts.

    Raises:
        ReleaseError: If package or version is invalid, dist_dir is missing or
            unreadable, contains unexpected files or subdirectories, or does
            not contain exactly one matching wheel and one matching sdist.
    """
    validated_version = validate_release_tag(version)
    dist_prefix = normalize_dist_name(package)
    try:
        is_symlink = dist_dir.is_symlink()
        is_dir = dist_dir.is_dir()
    except OSError as exc:
        raise ReleaseError(f"Failed to stat distribution directory {dist_dir}: {exc}") from exc
    if is_symlink or not is_dir:
        raise ReleaseError(f"Distribution directory not found or is a symlink: {dist_dir}")

    try:
        entries = sorted(dist_dir.iterdir())
    except OSError as exc:
        raise ReleaseError(f"Failed to list distribution directory {dist_dir}: {exc}") from exc

    try:
        non_files = [entry.name for entry in entries if entry.is_symlink() or not entry.is_file()]
    except OSError as exc:
        raise ReleaseError(
            f"Failed to stat entries in distribution directory {dist_dir}: {exc}"
        ) from exc
    if non_files:
        raise ReleaseError(f"Unexpected non-file entries in {dist_dir}: {non_files}")

    wheel_re = re.compile(
        rf"^{re.escape(dist_prefix)}-{re.escape(validated_version)}"
        r"(?:-[0-9][A-Za-z0-9_]*)?(?:-[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*){3}\.whl$"
    )
    sdist_name = f"{dist_prefix}-{validated_version}.tar.gz"

    wheels = [entry for entry in entries if wheel_re.fullmatch(entry.name)]
    sdists = [entry for entry in entries if entry.name == sdist_name]
    matched = set(wheels) | set(sdists)
    unexpected = [entry.name for entry in entries if entry not in matched]

    if len(wheels) != 1 or len(sdists) != 1 or unexpected:
        raise ReleaseError(
            f"Distribution mismatch in {dist_dir} for {package}=={validated_version}: "
            f"wheels={[p.name for p in wheels]}, sdists={[p.name for p in sdists]}, "
            f"unexpected={unexpected}."
        )
    return wheels[0], sdists[0]


def build_exit_gate_manifest(packages: Sequence[str], version: str) -> dict[str, object]:
    """Build an explicit version-pinned OSS Exit Gate manifest payload.

    Args:
        packages: One or more PyPI distribution names to publish.
        version: Canonical PEP 440 release version string.

    Returns:
        Manifest dictionary with publish_all=False and one publishing group.

    Raises:
        ReleaseError: If version is invalid, packages is empty, or any package
            name is invalid or duplicated.
    """
    validated_version = validate_release_tag(version)
    if not packages:
        raise ReleaseError("At least one package is required for the Exit Gate manifest.")

    seen: set[str] = set()
    entries: list[dict[str, str]] = []
    for pkg in packages:
        norm = normalize_dist_name(pkg)
        if norm in seen:
            raise ReleaseError(f"Duplicate package in manifest: {pkg!r}")
        seen.add(norm)
        entries.append({"name": pkg, "version": validated_version})

    return {
        "publish_all": False,
        "publishing_groups": [{"packages": entries}],
    }


def _open_regular_output_file(path: Path, *, append: bool) -> IO[str]:
    """Open a regular file for writing without following symlinks or blocking on FIFOs."""
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags, 0o644)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"Refusing to write non-regular file: {path}")
        return os.fdopen(fd, "a" if append else "w", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise


def write_exit_gate_manifest(output_path: Path, packages: Sequence[str], version: str) -> None:
    """Write an explicit version-pinned OSS Exit Gate manifest.json file.

    Args:
        output_path: Destination path for manifest.json.
        packages: One or more PyPI distribution names to publish.
        version: Canonical PEP 440 release version string.

    Raises:
        ReleaseError: If manifest inputs are invalid or output_path cannot be
            created or written.
    """
    payload = build_exit_gate_manifest(packages=packages, version=version)
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with _open_regular_output_file(output_path, append=False) as handle:
            handle.write(json.dumps(payload, indent=2) + "\n")
    except (OSError, ValueError) as exc:
        raise ReleaseError(f"Failed to write Exit Gate manifest {output_path}: {exc}") from exc


def _write_github_output(github_output: Path, key: str, value: str) -> None:
    """Append a single-line key=value output for GitHub Actions.

    Raises:
        ReleaseError: If key or value is invalid or github_output cannot be
            opened or written.
    """
    if not _GITHUB_OUTPUT_KEY_RE.fullmatch(key):
        raise ReleaseError(f"Invalid GitHub output key {key!r}.")
    if "\n" in value or "\r" in value:
        raise ReleaseError(f"Refusing to write multiline GitHub output for {key!r}.")
    try:
        with _open_regular_output_file(github_output, append=True) as handle:
            handle.write(f"{key}={value}\n")
    except (OSError, ValueError) as exc:
        raise ReleaseError(f"Failed to write GitHub output {github_output}: {exc}") from exc


def _cmd_validate_tag(args: argparse.Namespace) -> int:
    """Handle the validate-tag subcommand."""
    version = validate_release_tag(args.tag)
    if args.github_output is not None:
        if not args.github_output:
            raise ReleaseError("GitHub output path must not be empty.")
        _write_github_output(Path(args.github_output), "version", version)
    print(version)
    return 0


def _cmd_stamp_version(args: argparse.Namespace) -> int:
    """Handle the stamp-version subcommand."""
    stamp_version_file(Path(args.version_file), args.version)
    return 0


def _cmd_verify_dist(args: argparse.Namespace) -> int:
    """Handle the verify-dist subcommand."""
    wheel, sdist = verify_dist_dir(Path(args.dist_dir), args.package, args.version)
    print(f"Verified wheel={wheel.name} sdist={sdist.name}")
    return 0


def _cmd_write_manifest(args: argparse.Namespace) -> int:
    """Handle the write-manifest subcommand."""
    write_exit_gate_manifest(Path(args.output), args.package, args.version)
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for PyPI release operations.

    Returns:
        Configured ArgumentParser with validate-tag, stamp-version,
        verify-dist, and write-manifest subcommands.
    """
    parser = argparse.ArgumentParser(
        description="PyPI release helper for OSS Exit Gate workflows.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate_p = subparsers.add_parser("validate-tag", help="Validate a release tag.")
    validate_p.add_argument("--tag", required=True, help="Git tag name (e.g. 1.0.0rc1).")
    validate_p.add_argument(
        "--github-output",
        default=None,
        help="Optional GITHUB_OUTPUT file path to append version=<tag>.",
    )
    validate_p.set_defaults(func=_cmd_validate_tag)

    stamp_p = subparsers.add_parser("stamp-version", help="Stamp __version__ in _version.py.")
    stamp_p.add_argument("--version", required=True, help="Canonical PEP 440 release version.")
    stamp_p.add_argument("--version-file", required=True, help="Path to _version.py.")
    stamp_p.set_defaults(func=_cmd_stamp_version)

    verify_p = subparsers.add_parser("verify-dist", help="Verify built wheel and sdist.")
    verify_p.add_argument("--dist-dir", required=True, help="Directory with dist artifacts.")
    verify_p.add_argument("--package", required=True, help="PyPI distribution name.")
    verify_p.add_argument("--version", required=True, help="Expected release version.")
    verify_p.set_defaults(func=_cmd_verify_dist)

    manifest_p = subparsers.add_parser("write-manifest", help="Write Exit Gate manifest.json.")
    manifest_p.add_argument("--output", required=True, help="Destination manifest.json path.")
    manifest_p.add_argument("--version", required=True, help="Expected release version.")
    manifest_p.add_argument(
        "--package",
        action="append",
        required=True,
        help="PyPI distribution name (repeatable).",
    )
    manifest_p.set_defaults(func=_cmd_write_manifest)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the PyPI release CLI entrypoint.

    Args:
        argv: Optional command-line arguments (defaults to sys.argv[1:]).

    Returns:
        Process exit code (0 on success, 1 on ReleaseError).
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ReleaseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
