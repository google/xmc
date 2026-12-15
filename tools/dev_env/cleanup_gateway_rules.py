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

"""Cleans up orphaned GKE Gateway global forwarding rules (gkegw1-*).

This script identifies and deletes stale global forwarding rules created by the GKE
Gateway controller. When a cluster is destroyed abruptly (e.g., via Terraform/gcluster destroy
without first deleting the Gateway resource), these rules are left behind and block
cluster redeployment from binding to static IPs.
"""

import argparse
import json
import pathlib
import subprocess
import sys

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.common.tool_utils import GREEN, NC, RED, log_error, run_command  # noqa: E402
from tools.dev_env import config  # noqa: E402


def _run_gcloud(cmd: list[str], action_desc: str) -> str:
    """Runs a gcloud command via tool_utils.run_command and returns stripped stdout."""
    try:
        res = run_command(cmd, capture_output=True, log_cmd=False, log_on_error=False)
    except subprocess.CalledProcessError as e:
        detail = (e.stderr or "").strip() or str(e)
        raise RuntimeError(f"Failed to {action_desc}: {detail}") from e
    except OSError as e:
        raise RuntimeError(f"Failed to execute gcloud while trying to {action_desc}: {e}") from e
    return res.stdout.strip()


def get_static_ip(project_id: str, environment: str) -> str | None:
    """Retrieves the static IP address for the given environment, or None if not found."""
    ip_name = f"xmc-gateway-static-ip-{environment}"
    cmd = [
        "gcloud",
        "compute",
        "addresses",
        "describe",
        ip_name,
        "--global",
        f"--project={project_id}",
        "--format=value(address)",
    ]
    try:
        res = run_command(cmd, capture_output=True, log_cmd=False, log_on_error=False)
    except subprocess.CalledProcessError as e:
        stderr = (e.stderr or "").strip()
        if "NOT_FOUND" in stderr or "not found" in stderr.lower():
            return None
        raise RuntimeError(f"Failed to describe static IP '{ip_name}': {stderr or e}") from e
    except OSError as e:
        raise RuntimeError(
            f"Failed to execute gcloud to describe static IP '{ip_name}': {e}"
        ) from e
    ip_address = res.stdout.strip()
    return ip_address or None


def find_forwarding_rules(project_id: str, ip_address: str) -> list[str]:
    """Finds global forwarding rules (gkegw1-*) binding to the specified IP address."""
    cmd = [
        "gcloud",
        "compute",
        "forwarding-rules",
        "list",
        "--global",
        f"--project={project_id}",
        f"--filter=IPAddress={ip_address}",
        "--format=json",
    ]
    output = _run_gcloud(cmd, f"list forwarding rules for IP {ip_address}")
    if not output:
        return []
    try:
        rules = json.loads(output)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Failed to parse gcloud forwarding-rules JSON: {e}") from e
    if not isinstance(rules, list):
        raise RuntimeError("Unexpected gcloud forwarding-rules output: expected a JSON list.")
    return [
        name
        for r in rules
        if isinstance(r, dict)
        and isinstance((name := r.get("name")), str)
        and name.startswith("gkegw1-")
    ]


def delete_forwarding_rule(project_id: str, rule_name: str, dry_run: bool = False) -> bool:
    """Deletes a specific global forwarding rule, returning True on success."""
    if dry_run:
        print(f"[{GREEN}Dry-Run{NC}] Would delete global forwarding rule: {rule_name}")
        return True
    print(f"Deleting global forwarding rule: {rule_name}...")
    cmd = [
        "gcloud",
        "compute",
        "forwarding-rules",
        "delete",
        rule_name,
        "--global",
        f"--project={project_id}",
        "--quiet",
    ]
    try:
        _run_gcloud(cmd, f"delete forwarding rule {rule_name}")
    except RuntimeError as e:
        log_error(str(e))
        return False
    print(f"{GREEN}Successfully deleted forwarding rule: {rule_name}{NC}")
    return True


def cleanup_gateway_forwarding_rules(
    project_id: str,
    environment: str,
    *,
    dry_run: bool = False,
) -> None:
    """Finds and deletes orphaned gkegw1-* global forwarding rules for an environment."""
    ip_name = f"xmc-gateway-static-ip-{environment}"
    print(f"Looking for static IP '{ip_name}' in project '{project_id}'...")
    ip_address = get_static_ip(project_id, environment)
    if not ip_address:
        print(f"{RED}No static IP found for environment '{environment}'. Exiting.{NC}")
        return

    print(f"{GREEN}Found static IP for '{environment}': {ip_address}{NC}")
    print(f"Searching for orphaned forwarding rules binding to {ip_address}...")
    rules = find_forwarding_rules(project_id, ip_address)
    if not rules:
        print(f"{GREEN}No orphaned 'gkegw1-*' forwarding rules found binding to {ip_address}.{NC}")
        return

    print(f"{RED}Found {len(rules)} orphaned forwarding rule(s) blocking the IP.{NC}")
    failed = [
        rule for rule in rules if not delete_forwarding_rule(project_id, rule, dry_run=dry_run)
    ]
    if failed:
        raise RuntimeError(
            f"Failed to delete {len(failed)} forwarding rule(s): {', '.join(failed)}"
        )


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for cleaning up orphaned GKE Gateway forwarding rules."""
    if argv is None:
        argv = sys.argv[1:]

    parser = argparse.ArgumentParser(description="Cleanup orphaned GKE Gateway forwarding rules.")
    parser.add_argument("-c", "--config", help="Path to deployment YAML config.")
    parser.add_argument("-p", "--project-id", help="Google Cloud project ID override.")
    parser.add_argument("-e", "--environment", help="Target environment override.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print rules to be deleted without actually deleting them.",
    )

    args = parser.parse_args(argv)
    cfg = config.load_config(args)
    cleanup_gateway_forwarding_rules(
        cfg.project_id,
        cfg.environment,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    try:
        main()
    except (ValueError, FileNotFoundError, RuntimeError) as e:
        log_error(str(e))
        sys.exit(1)
