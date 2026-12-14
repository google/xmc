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

"""Computes CI runner image build targets, tags, push gating, and Bake-derived image refs."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def parse_bake_targets(bake_print: Mapping[str, Any]) -> dict[str, str]:
    """Maps each Bake target name to its repository prefix derived from ``target[].tags[0]``."""
    targets = bake_print.get("target")
    if not isinstance(targets, Mapping) or not targets:
        raise ValueError("Bake print JSON must contain a non-empty 'target' object.")
    repos: dict[str, str] = {}
    for name, spec in targets.items():
        tags = spec.get("tags") if isinstance(spec, Mapping) else None
        if not isinstance(tags, list) or not tags or not isinstance(tags[0], str):
            raise ValueError(f"Bake target '{name}' must define at least one string tag.")
        repo, sep, tag = tags[0].rpartition(":")
        if not sep or not repo or not tag or "/" in tag:
            raise ValueError(f"Bake target '{name}' tag '{tags[0]}' must have '<repo>:<tag>'.")
        repos[str(name)] = repo
    return repos


def resolve_targets(raw_images: str, allowed_targets: Sequence[str]) -> tuple[str, list[str]]:
    """Validates and deduplicates comma-separated targets against Bake's allowed targets."""
    cleaned = raw_images.strip()
    if not cleaned or cleaned in {"default", "all"}:
        return "default", list(allowed_targets)
    allowed_set = set(allowed_targets)
    validated: list[str] = []
    for raw in cleaned.split(","):
        target = raw.strip()
        if not target:
            continue
        if target not in allowed_set:
            raise ValueError(f"Unknown target '{target}'. Allowed: {' '.join(allowed_targets)}")
        if target not in validated:
            validated.append(target)
    if not validated:
        raise ValueError("No valid targets specified in inputs.images.")
    return ",".join(validated), validated


def compute_plan(
    *,
    event_name: str,
    git_ref: str,
    git_sha: str,
    run_number: str,
    pr_number: str,
    raw_images: str,
    bake_print: Mapping[str, Any],
    utc_day: str | None = None,
) -> dict[str, str]:
    """Computes workflow outputs for ``ci-images.yml`` from trigger metadata and Bake print."""
    sha = git_sha.strip()
    if len(sha) < 12 or any(ch.isspace() for ch in sha):
        raise ValueError("--sha must be a non-whitespace commit SHA of at least 12 characters.")
    short_sha = sha[:12]
    day = (utc_day or datetime.now(UTC).strftime("%Y%m%d")).strip()
    is_verify_dispatch = (
        event_name == "workflow_dispatch"
        and git_ref == "refs/heads/chore/verify-ci-images-metadata-file"
    )
    should_push = (
        event_name != "pull_request" and git_ref == "refs/heads/main"
    ) or is_verify_dispatch
    if is_verify_dispatch:
        # DO NOT MERGE: throwaway verification tag only; never touches :main or date tags.
        local_tag = f"test-{short_sha}"
        publish_tags = local_tag
    elif should_push:
        run_num = run_number.strip()
        if not run_num:
            raise ValueError("--run-number is required for publishing runs.")
        local_tag = f"sha-{short_sha}"
        publish_tags = f"{local_tag},{day}-{run_num},main"
    elif event_name == "pull_request" and pr_number.strip():
        local_tag = f"pr-{pr_number.strip()}"
        publish_tags = local_tag
    else:
        local_tag = f"dev-{short_sha}"
        publish_tags = local_tag

    repo_map = parse_bake_targets(bake_print)
    bake_targets, targets = resolve_targets(raw_images, list(repo_map))
    return {
        "should_push": "true" if should_push else "false",
        "utc_day": day,
        "local_tag": local_tag,
        "publish_tags": publish_tags,
        "bake_targets": bake_targets,
        "target_list": " ".join(targets),
        "image_refs": " ".join(f"{t}={repo_map[t]}:{local_tag}" for t in targets),
        "image_repos_json": json.dumps({t: repo_map[t] for t in targets}, separators=(",", ":")),
    }


def write_github_output(outputs: Mapping[str, str], output_path: Path | None) -> None:
    """Writes single-line ``key=value`` pairs to ``GITHUB_OUTPUT`` or stdout."""
    lines: list[str] = []
    for key, value in outputs.items():
        if "\n" in value or "\r" in value:
            raise ValueError(f"Output '{key}' contains a newline.")
        lines.append(f"{key}={value}\n")
    rendered = "".join(lines)
    if output_path is None:
        sys.stdout.write(rendered)
        return
    with output_path.open("a", encoding="utf-8") as handle:
        handle.write(rendered)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint that resolves CI image build targets, tags, and image refs."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", required=True, help="GitHub Actions event name.")
    parser.add_argument("--ref", required=True, help="Git ref (e.g. refs/heads/main).")
    parser.add_argument("--sha", required=True, help="Full or >=12-char commit SHA.")
    parser.add_argument("--run-number", default="", help="GitHub Actions run number.")
    parser.add_argument("--pr-number", default="", help="Pull request number, if applicable.")
    parser.add_argument("--images", default="default", help="Comma-separated targets or 'default'.")
    parser.add_argument("--bake-print", required=True, help="Bake --print JSON path or '-' stdin.")
    parser.add_argument("--github-output", type=Path, default=None, help="GITHUB_OUTPUT file path.")
    parser.add_argument("--utc-day", default=None, help="Optional YYYYMMDD UTC date override.")
    args = parser.parse_args(argv)
    try:
        raw = (
            sys.stdin.read()
            if args.bake_print == "-"
            else Path(args.bake_print).read_text(encoding="utf-8")
        )
        bake_print = json.loads(raw)
        if not isinstance(bake_print, Mapping):
            raise ValueError("Bake print payload must be a JSON object.")
        outputs = compute_plan(
            event_name=args.event,
            git_ref=args.ref,
            git_sha=args.sha,
            run_number=args.run_number,
            pr_number=args.pr_number,
            raw_images=args.images,
            bake_print=bake_print,
            utc_day=args.utc_day,
        )
        write_github_output(outputs, args.github_output)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"PLAN BUILD ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
