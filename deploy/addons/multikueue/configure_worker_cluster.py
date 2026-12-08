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
"""Helpers for configuring the nested k3s MultiKueue worker cluster."""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

_LEADER_ELECT_KEY = "leaderElect"
_LEADER_ELECTION_HEADER_RE = re.compile(r"^leaderElection:\s*(?:#.*)?$")
_INLINE_LEADER_ELECTION_RE = re.compile(r"^leaderElection:\s*[^#\s]")
_LEADER_ELECT_LINE_RE = re.compile(
    r"^(?P<indent>\s*)leaderElect:\s*(?P<value>\S+)(?P<comment>\s*#.*)?$"
)
_TOP_LEVEL_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+:")
_FINISHED_JOBSET_CONDITIONS = frozenset({"Completed", "Failed"})


def set_deployment_recreate_strategy(
    deployment: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    """Sets `spec.strategy` to `Recreate` so single-replica rollouts never overlap.

    Args:
      deployment: Parsed Kubernetes Deployment JSON object.

    Returns:
      A tuple of `(updated_deployment, changed)`.
    """
    updated = copy.deepcopy(deployment)
    if updated.get("spec") is None:
        updated["spec"] = {}
    spec = updated["spec"]
    target_strategy = {"type": "Recreate"}
    if spec.get("strategy") == target_strategy:
        return updated, False
    spec["strategy"] = target_strategy
    return updated, True


def disable_jobset_leader_election(
    deployment: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    """Returns a JobSet Deployment with `--leader-elect=false` and `Recreate` strategy.

    Args:
      deployment: Parsed Kubernetes Deployment JSON object.

    Returns:
      A tuple of `(updated_deployment, changed)`.
    """
    updated, strategy_changed = set_deployment_recreate_strategy(deployment)
    spec = updated.get("spec") or {}
    template = spec.get("template") or {}
    template_spec = template.get("spec") or {}
    containers = template_spec.get("containers") or []
    if not containers:
        raise ValueError("Deployment has no containers in spec.template.spec.containers")

    target = next(
        (c for c in containers if isinstance(c, dict) and c.get("name") == "manager"),
        containers[0],
    )
    if not isinstance(target, dict):
        raise ValueError("Deployment container entry must be a JSON object")
    original_args = list(target.get("args") or [])
    new_args = [
        arg
        for arg in original_args
        if arg != "--leader-elect" and not arg.startswith("--leader-elect=")
    ]
    new_args.append("--leader-elect=false")

    args_changed = new_args != original_args
    if args_changed:
        target["args"] = new_args

    return updated, strategy_changed or args_changed


def _find_leader_election_section(lines: list[str]) -> int | None:
    """Returns the line index of the top-level `leaderElection:` block header."""
    for idx, line in enumerate(lines):
        stripped = line.rstrip("\r\n")
        if _INLINE_LEADER_ELECTION_RE.match(stripped):
            raise ValueError("Inline leaderElection YAML syntax is not supported")
        if _LEADER_ELECTION_HEADER_RE.match(stripped):
            return idx
    return None


def _find_leader_elect_line(lines: list[str], section_idx: int) -> int | None:
    """Returns the index of `leaderElect:` inside a top-level `leaderElection:` block."""
    for idx in range(section_idx + 1, len(lines)):
        stripped = lines[idx].strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not lines[idx][0].isspace() and _TOP_LEVEL_KEY_RE.match(stripped):
            break
        if _LEADER_ELECT_LINE_RE.match(lines[idx].rstrip("\r\n")):
            return idx
    return None


def disable_kueue_yaml_leader_election(config_yaml: str) -> tuple[str, bool]:
    """Sets `leaderElection.leaderElect: false` in Kueue's YAML config text.

    Args:
      config_yaml: Contents of `controller_manager_config.yaml`.

    Returns:
      A tuple of `(updated_yaml, changed)`.
    """
    lines = config_yaml.splitlines(keepends=True)
    section_idx = _find_leader_election_section(lines)
    if section_idx is None:
        suffix = "" if not config_yaml or config_yaml.endswith("\n") else "\n"
        return f"{config_yaml}{suffix}leaderElection:\n  {_LEADER_ELECT_KEY}: false\n", True

    key_idx = _find_leader_elect_line(lines, section_idx)
    if key_idx is not None:
        match = _LEADER_ELECT_LINE_RE.match(lines[key_idx].rstrip("\r\n"))
        assert match is not None
        if match.group("value") == "false":
            return config_yaml, False
        comment = match.group("comment") or ""
        line_end = "\n" if lines[key_idx].endswith("\n") else ""
        lines[key_idx] = f"{match.group('indent')}{_LEADER_ELECT_KEY}: false{comment}{line_end}"
        return "".join(lines), True

    newline = "\n" if not lines or lines[-1].endswith("\n") else ""
    insert_line = f"  {_LEADER_ELECT_KEY}: false\n"
    if not lines[section_idx].endswith("\n"):
        lines[section_idx] = f"{lines[section_idx]}\n"
        insert_line = f"  {_LEADER_ELECT_KEY}: false{newline}"
    lines.insert(section_idx + 1, insert_line)
    return "".join(lines), True


def disable_kueue_configmap_leader_election(
    configmap: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    """Updates `kueue-manager-config` ConfigMap to disable leader election.

    Args:
      configmap: Parsed Kubernetes ConfigMap JSON object.

    Returns:
      A tuple of `(updated_configmap, changed)`.
    """
    updated = copy.deepcopy(configmap)
    if updated.get("data") is None:
        updated["data"] = {}
    data = updated["data"]
    raw_yaml = data.get("controller_manager_config.yaml") or ""
    updated_yaml, changed = disable_kueue_yaml_leader_election(raw_yaml)
    if not changed:
        return updated, False
    data["controller_manager_config.yaml"] = updated_yaml
    return updated, True


def _patch_manifest_item(item: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    kind = item.get("kind")
    name = (item.get("metadata") or {}).get("name")
    if kind == "Deployment" and name == "jobset-controller-manager":
        return disable_jobset_leader_election(item)
    if kind == "Deployment" and name == "kueue-controller-manager":
        return set_deployment_recreate_strategy(item)
    if kind == "ConfigMap" and name == "kueue-manager-config":
        return disable_kueue_configmap_leader_election(item)
    return item, False


def patch_manifests(manifest_list: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Patches upstream JobSet and Kueue manifests prior to server-side apply.

    Args:
      manifest_list: Parsed Kubernetes `List` (or single object) JSON.

    Returns:
      A tuple of `(updated_manifest_list, changed)`.
    """
    if manifest_list.get("kind") != "List":
        return _patch_manifest_item(manifest_list)

    updated = copy.deepcopy(manifest_list)
    items = updated.get("items") or []
    any_changed = False
    new_items: list[Any] = []
    for item in items:
        if isinstance(item, dict):
            patched_item, item_changed = _patch_manifest_item(item)
            any_changed = any_changed or item_changed
            new_items.append(patched_item)
        else:
            new_items.append(item)
    updated["items"] = new_items
    return updated, any_changed


def _parse_k8s_timestamp(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def select_expired_finished_jobsets(
    jobset_list: dict[str, Any],
    *,
    max_age_days: int,
    now: datetime | None = None,
) -> list[str]:
    """Selects completed or failed JobSet names older than `max_age_days`.

    Args:
      jobset_list: Parsed Kubernetes `JobSetList` JSON object.
      max_age_days: Minimum age in days since completion/creation to prune.
      now: Reference UTC timestamp (defaults to current UTC time).

    Returns:
      Sorted list of JobSet names eligible for deletion.
    """
    reference_now = (now or datetime.now(UTC)).astimezone(UTC)
    cutoff = reference_now - timedelta(days=max_age_days)
    expired: list[str] = []

    for item in jobset_list.get("items") or []:
        if not isinstance(item, dict):
            continue
        metadata = item.get("metadata") or {}
        name = metadata.get("name")
        if not name:
            continue
        status = item.get("status") or {}
        conditions = status.get("conditions") or []
        finished_cond = next(
            (
                cond
                for cond in conditions
                if isinstance(cond, dict)
                and cond.get("type") in _FINISHED_JOBSET_CONDITIONS
                and cond.get("status") == "True"
            ),
            None,
        )
        if finished_cond is None:
            continue

        timestamp = _parse_k8s_timestamp(
            finished_cond.get("lastTransitionTime")
        ) or _parse_k8s_timestamp(metadata.get("creationTimestamp"))
        if timestamp is not None and timestamp < cutoff:
            expired.append(name)

    return sorted(expired)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser(
        "patch-jobset-deployment",
        help="Read JobSet Deployment JSON from stdin and emit updated JSON if changed.",
    )
    subparsers.add_parser(
        "patch-kueue-config",
        help="Read Kueue ConfigMap JSON from stdin and emit updated JSON if changed.",
    )
    subparsers.add_parser(
        "patch-manifests",
        help="Read Kubernetes List JSON from stdin and emit patched JSON to stdout.",
    )
    expired_parser = subparsers.add_parser(
        "expired-jobsets",
        help="Read JobSetList JSON from stdin and emit expired finished JobSet names.",
    )
    expired_parser.add_argument("--max-age-days", type=int, default=7)
    expired_parser.add_argument("--now", type=str, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for patching nested worker manifests and pruning JobSets."""
    args = _build_parser().parse_args(argv)
    payload = json.load(sys.stdin)

    if args.command == "patch-jobset-deployment":
        updated, changed = disable_jobset_leader_election(payload)
        if changed:
            json.dump(updated, sys.stdout)
            sys.stdout.write("\n")
        return 0

    if args.command == "patch-kueue-config":
        updated, changed = disable_kueue_configmap_leader_election(payload)
        if changed:
            json.dump(updated, sys.stdout)
            sys.stdout.write("\n")
        return 0

    if args.command == "patch-manifests":
        updated, _ = patch_manifests(payload)
        json.dump(updated, sys.stdout)
        sys.stdout.write("\n")
        return 0

    if args.command == "expired-jobsets":
        now = _parse_k8s_timestamp(args.now) if args.now else None
        for name in select_expired_finished_jobsets(
            payload, max_age_days=args.max_age_days, now=now
        ):
            sys.stdout.write(f"{name}\n")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
