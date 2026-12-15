#!/usr/bin/env python3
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

"""Parses a Buildx Bake metadata file from disk into validated published image records."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import plan_build

_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}\Z")
_CLEAN_TOKEN_RE = re.compile(r"^[^\s\x00-\x1f\x7f]+\Z")


def _validate_repos(raw_repos: Any) -> dict[str, str]:
    """Validates the target-to-repository mapping produced by ``plan_build.py``."""
    if not isinstance(raw_repos, Mapping) or not raw_repos:
        raise ValueError("--image-repos-json must be a non-empty JSON object.")
    repos: dict[str, str] = {}
    for target, repo in raw_repos.items():
        if not isinstance(target, str) or not _CLEAN_TOKEN_RE.match(target):
            raise ValueError(f"Invalid target key '{target}' in --image-repos-json.")
        if not isinstance(repo, str) or not _CLEAN_TOKEN_RE.match(repo):
            raise ValueError(f"Invalid repository '{repo}' for target '{target}'.")
        repos[target] = repo
    return repos


def collect_published_images(
    metadata: Mapping[str, Any],
    expected_repos: Mapping[str, str],
    primary_tag: str,
) -> list[dict[str, str]]:
    """Extracts and validates published digest records for every expected target."""
    if not isinstance(metadata, Mapping):
        raise ValueError("Bake metadata payload must be a JSON object.")
    repos = _validate_repos(expected_repos)
    if not _CLEAN_TOKEN_RE.match(primary_tag):
        raise ValueError(
            "--primary-tag must be a non-empty token without whitespace/control chars."
        )
    records: list[dict[str, str]] = []
    for name in sorted(repos):
        entry = metadata.get(name)
        if not isinstance(entry, Mapping):
            raise ValueError(f"Missing Bake metadata object for expected target '{name}'.")
        digest = entry.get("containerimage.digest")
        if not isinstance(digest, str) or not _DIGEST_RE.match(digest):
            raise ValueError(
                f"Target '{name}' containerimage.digest must match sha256:<64 hex>, got {digest!r}."
            )
        records.append({"name": name, "image": repos[name], "tag": primary_tag, "digest": digest})
    return records


def format_step_summary(records: Sequence[Mapping[str, str]]) -> str:
    """Renders a GitHub Actions step summary Markdown table of immutable image references."""
    lines = [
        "## Published GHCR CI Runner Images",
        "| Image | Immutable Reference |",
        "| :--- | :--- |",
        *(
            f"| `{item['name']}` | `{item['image']}:{item['tag']}@{item['digest']}` |"
            for item in records
        ),
    ]
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint that reads Bake push metadata from disk and writes workflow outputs."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--metadata-file",
        type=Path,
        required=True,
        help="Path to the JSON file written by `docker buildx bake --metadata-file`.",
    )
    parser.add_argument("--primary-tag", required=True, help="Primary tag (e.g. sha-<12>).")
    parser.add_argument(
        "--image-repos-json",
        required=True,
        help="JSON object mapping target names to repository prefixes from plan_build.py.",
    )
    parser.add_argument("--github-output", type=Path, default=None, help="GITHUB_OUTPUT file path.")
    parser.add_argument(
        "--step-summary", type=Path, default=None, help="GITHUB_STEP_SUMMARY file path."
    )
    args = parser.parse_args(argv)
    try:
        metadata = json.loads(args.metadata_file.read_text(encoding="utf-8"))
        expected_repos = json.loads(args.image_repos_json)
        records = collect_published_images(metadata, expected_repos, args.primary_tag)
        pushed_json = json.dumps(records, separators=(",", ":"))
        plan_build.write_github_output({"pushed_images": pushed_json}, args.github_output)
        if args.step_summary is not None:
            with args.step_summary.open("a", encoding="utf-8") as handle:
                handle.write(format_step_summary(records))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"COLLECT DIGESTS ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
