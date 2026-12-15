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

"""Standard-library semantic version parsing for XMC developer tools."""

import re

_FULL_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")
_PARTIAL_SEMVER_RE = re.compile(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?")


def _invalid_semver(raw: object, default: tuple[int, int, int] | None) -> tuple[int, int, int]:
    """Returns default or raises ValueError when raw cannot be parsed as a semantic version."""
    if default is not None:
        return default
    raise ValueError(f"Could not parse semantic version from '{raw}'.")


def parse_semver(
    raw: object,
    *,
    allow_partial: bool = False,
    default: tuple[int, int, int] | None = (0, 0, 0),
) -> tuple[int, int, int]:
    """Parses a semantic version string into a (major, minor, patch) integer tuple.

    Supports whitespace-padded strings, git ref prefixes (e.g. 'refs/tags/v1.2.3'),
    leading 'v', and pre-release/build suffixes (e.g. '-rc1', '+build2').

    Args:
        raw: Version string to parse.
        allow_partial: If True, accepts 1- or 2-part versions (e.g. '3', 'v3.14')
            and zero-pads missing minor/patch components.
        default: Fallback tuple returned when parsing fails. If None, raises
            ValueError instead.

    Returns:
        Tuple of (major, minor, patch) integers.

    Raises:
        ValueError: If raw cannot be parsed and default is None.
    """
    if not raw or not isinstance(raw, str):
        return _invalid_semver(raw, default)
    clean = raw.strip().split("/")[-1].removeprefix("v")
    if allow_partial:
        clean = clean.split("+", 1)[0].split("-", 1)[0]
        match = _PARTIAL_SEMVER_RE.match(clean)
    else:
        match = _FULL_SEMVER_RE.match(clean)
    if not match:
        return _invalid_semver(raw, default)
    major, minor, patch = match.groups(default="0")
    return int(major), int(minor), int(patch)
