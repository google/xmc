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

# pylint: disable=too-many-lines  # mixes gcloud compute JSON queries, gateway/NEG/backend resource graph discovery and orphan cleanup execution; TODO: review SRP/DRY and split by responsibility

"""Dead-cluster recovery for orphaned GKE Gateway load balancer resources."""

import argparse
import json
import os
import pathlib
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, TypeVar

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.common.tool_utils import (  # noqa: E402
    GREEN,
    NC,
    RED,
    log_error,
    parse_yaml_vars,
    run_command,
)

_T = TypeVar("_T")
_GKEGW_PREFIX = "gkegw1-"
_FIREWALL_PREFIX = "gkegw1-l7-"
_NEG_PREFIXES = ("k8s1-", "gkegw1-")


@dataclass(frozen=True)
class CleanupTarget:
    """Resolved project and environment coordinates for dead-cluster LB cleanup."""

    project_id: str
    environment: str
    deployment_name: str = ""
    cluster_name: str = ""


@dataclass(frozen=True)
class GatewayCleanupPlan:
    """Ordered set of orphaned GKE Gateway GCP resources discovered for deletion."""

    forwarding_rules: tuple[str, ...] = ()
    target_https_proxies: tuple[str, ...] = ()
    target_http_proxies: tuple[str, ...] = ()
    url_maps: tuple[str, ...] = ()
    backend_services: tuple[str, ...] = ()
    health_checks: tuple[str, ...] = ()
    zonal_negs: tuple[tuple[str, str], ...] = ()
    firewall_rules: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        """Returns True when no orphaned Gateway resources were discovered."""
        return not any(
            (
                self.forwarding_rules,
                self.target_https_proxies,
                self.target_http_proxies,
                self.url_maps,
                self.backend_services,
                self.health_checks,
                self.zonal_negs,
                self.firewall_rules,
            )
        )


def _run_gcloud(cmd: list[str], action_desc: str, *, allow_not_found: bool = False) -> str | None:
    try:
        res = run_command(cmd, capture_output=True, log_cmd=False, log_on_error=False)
    except subprocess.CalledProcessError as e:
        stderr = (e.stderr or "").strip()
        if allow_not_found and ("not_found" in stderr.lower() or "not found" in stderr.lower()):
            return None
        raise RuntimeError(f"Failed to {action_desc}: {stderr or e}") from e
    except OSError as e:
        raise RuntimeError(f"Failed to execute gcloud while trying to {action_desc}: {e}") from e
    return res.stdout.strip()


def _run_gcloud_json(cmd: list[str], action_desc: str, *, allow_not_found: bool = False) -> Any:
    output = _run_gcloud(cmd, action_desc, allow_not_found=allow_not_found)
    if output is None:
        return None
    if not output:
        return []
    try:
        return json.loads(output)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Failed to parse gcloud JSON while trying to {action_desc}: {e}") from e


def _gcloud_compute_json(
    project_id: str, args: list[str], desc: str, *, allow_not_found: bool = False
) -> Any:
    cmd = ["gcloud", "compute", *args, f"--project={project_id}", "--format=json"]
    return _run_gcloud_json(cmd, desc, allow_not_found=allow_not_found)


def _require_json_list(payload: Any, resource_desc: str) -> list[dict[str, Any]]:
    if not isinstance(payload, list):
        raise RuntimeError(f"Unexpected gcloud {resource_desc} output: expected a JSON list.")
    return [item for item in payload if isinstance(item, dict)]


def _describe_global_resource(project_id: str, collection: str, name: str) -> dict[str, Any] | None:
    payload = _gcloud_compute_json(
        project_id,
        [collection, "describe", name, "--global"],
        f"describe {collection} '{name}'",
        allow_not_found=True,
    )
    if payload is None:
        return None
    if not isinstance(payload, dict):
        raise RuntimeError(f"Unexpected gcloud {collection} output: expected a JSON object.")
    return payload


def _extract_named_ref(
    url: Any, marker: str, prefixes: tuple[str, ...] = (_GKEGW_PREFIX,)
) -> str | None:
    if not isinstance(url, str) or marker not in url:
        return None
    name = url.split(marker, 1)[1].strip("/").split("/", 1)[0]
    if not name or (prefixes and not name.startswith(prefixes)):
        return None
    return name


def _collect_nested_refs(node: Any, marker: str) -> list[str]:
    found: list[str] = []
    stack: list[Any] = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            stack.extend(reversed(list(current.values())))
        elif isinstance(current, list):
            stack.extend(reversed(current))
        elif (ref := _extract_named_ref(current, marker)) and ref not in found:
            found.append(ref)
    return found


def _extract_zonal_neg_ref(url: Any) -> tuple[str, str] | None:
    if not isinstance(url, str) or "/zones/" not in url or "/networkEndpointGroups/" not in url:
        return None
    zone, _, rest = url.split("/zones/", 1)[1].partition("/networkEndpointGroups/")
    neg_name = rest.strip("/").split("/", 1)[0]
    if not zone or not neg_name.startswith(_NEG_PREFIXES):
        return None
    return (zone, neg_name)


def _extract_gateway_hashes(names: list[str]) -> set[str]:
    return {
        parts[1]
        for name in names
        if len(parts := name.split("-")) >= 3
        and parts[0] == "gkegw1"
        and parts[1] not in ("", "l7")
    }


def _dedupe(items: list[_T]) -> list[_T]:
    return list(dict.fromkeys(items))


def _matches_target_cluster(
    name: str, environment: str, deployment_name: str, cluster_name: str
) -> bool:
    if cluster_name:
        return name == cluster_name
    if deployment_name:
        return name == f"xmc-{deployment_name}-{environment}"
    return name == f"xmc-{environment}" or (
        name.startswith("xmc-") and name.endswith(f"-{environment}")
    )


def _cluster_network_name(cluster: dict[str, Any]) -> str:
    net_cfg = cluster.get("networkConfig")
    if isinstance(net_cfg, dict) and (
        extracted := _extract_named_ref(net_cfg.get("network"), "/networks/", prefixes=())
    ):
        return extracted
    raw = cluster.get("network")
    if isinstance(raw, str):
        if "/networks/" in raw:
            return _extract_named_ref(raw, "/networks/", prefixes=()) or ""
        return raw.strip()
    return ""


def verify_cluster_absent(
    project_id: str,
    environment: str,
    *,
    deployment_name: str = "",
    cluster_name: str = "",
) -> set[str]:
    """Fails closed if the target GKE cluster exists; returns networks of other live clusters."""
    cmd = ["gcloud", "container", "clusters", "list", f"--project={project_id}", "--format=json"]
    clusters = _require_json_list(
        _run_gcloud_json(cmd, f"list GKE clusters in project '{project_id}'"), "clusters"
    )
    live_networks: set[str] = set()
    for cluster in clusters:
        name = cluster.get("name")
        if isinstance(name, str) and _matches_target_cluster(
            name, environment, deployment_name, cluster_name
        ):
            loc, status = cluster.get("location", "unknown"), cluster.get("status", "UNKNOWN")
            raise RuntimeError(
                f"Refusing dead-cluster gateway cleanup while GKE cluster '{name}' "
                f"(location={loc}, status={status}) still exists in project '{project_id}'. "
                "Delete 'gateway/xmc-gateway' via kubectl before tearing down the cluster, "
                "or wait for GKE cluster deletion to finish first."
            )
        if net := _cluster_network_name(cluster):
            live_networks.add(net)
    return live_networks


def get_static_ip(project_id: str, environment: str) -> str | None:
    """Retrieves the global static IP address for the environment, or None if absent."""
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
    return _run_gcloud(cmd, f"describe static IP '{ip_name}'", allow_not_found=True) or None


def _discover_forwarding_rules(
    project_id: str, ip_address: str | None
) -> tuple[list[str], list[str], list[str]]:
    if not ip_address:
        return ([], [], [])
    payload = _gcloud_compute_json(
        project_id,
        ["forwarding-rules", "list", "--global", f"--filter=IPAddress={ip_address}"],
        f"list forwarding rules for IP {ip_address}",
    )
    rule_names: list[str] = []
    https_refs: list[str] = []
    http_refs: list[str] = []
    for rule in _require_json_list(payload, "forwarding-rules"):
        name = rule.get("name")
        if not isinstance(name, str) or not name.startswith(_GKEGW_PREFIX):
            continue
        rule_names.append(name)
        if ref := _extract_named_ref(rule.get("target"), "/targetHttpsProxies/"):
            https_refs.append(ref)
        if ref := _extract_named_ref(rule.get("target"), "/targetHttpProxies/"):
            http_refs.append(ref)
    return (_dedupe(rule_names), _dedupe(https_refs), _dedupe(http_refs))


def _discover_https_proxies(
    project_id: str, environment: str, https_refs: list[str]
) -> tuple[list[str], list[str]]:
    cert_suffix = f"/certificateMaps/xmc-cert-map-{environment}"
    payload = _gcloud_compute_json(
        project_id, ["target-https-proxies", "list", "--global"], "list global target HTTPS proxies"
    )
    names: list[str] = []
    url_maps: list[str] = []
    for proxy in _require_json_list(payload, "target-https-proxies"):
        name, cert = proxy.get("name"), proxy.get("certificateMap")
        matches_cert = isinstance(cert, str) and cert.rstrip("/").endswith(cert_suffix)
        if (
            isinstance(name, str)
            and name.startswith(_GKEGW_PREFIX)
            and (name in https_refs or matches_cert)
        ):
            names.append(name)
            if um := _extract_named_ref(proxy.get("urlMap"), "/urlMaps/"):
                url_maps.append(um)
    return (_dedupe(names), _dedupe(url_maps))


def _discover_http_proxies(project_id: str, http_refs: list[str]) -> tuple[list[str], list[str]]:
    names: list[str] = []
    url_maps: list[str] = []
    for http_name in http_refs:
        obj = _describe_global_resource(project_id, "target-http-proxies", http_name)
        if obj is not None:
            names.append(http_name)
            if um := _extract_named_ref(obj.get("urlMap"), "/urlMaps/"):
                url_maps.append(um)
    return (_dedupe(names), _dedupe(url_maps))


def _discover_url_maps_and_backends(
    project_id: str, url_map_refs: list[str]
) -> tuple[list[str], list[str]]:
    url_maps: list[str] = []
    backends: list[str] = []
    for um_name in url_map_refs:
        if (obj := _describe_global_resource(project_id, "url-maps", um_name)) is not None:
            url_maps.append(um_name)
            backends.extend(_collect_nested_refs(obj, "/global/backendServices/"))
    return (_dedupe(url_maps), _dedupe(backends))


def _discover_backends_and_dependents(
    project_id: str, backend_refs: list[str]
) -> tuple[list[str], list[str], list[tuple[str, str]]]:
    backends: list[str] = []
    health_checks: list[str] = []
    negs: list[tuple[str, str]] = []
    for bs_name in backend_refs:
        if (obj := _describe_global_resource(project_id, "backend-services", bs_name)) is None:
            continue
        backends.append(bs_name)
        health_checks.extend(
            hc
            for hc_url in (obj.get("healthChecks") or [])
            if (hc := _extract_named_ref(hc_url, "/global/healthChecks/"))
        )
        negs.extend(
            neg
            for backend in (obj.get("backends") or [])
            if isinstance(backend, dict) and (neg := _extract_zonal_neg_ref(backend.get("group")))
        )
    return (_dedupe(backends), _dedupe(health_checks), _dedupe(negs))


def _resolve_network_from_neg(project_id: str, neg: tuple[str, str]) -> str:
    zone, neg_name = neg
    payload = _gcloud_compute_json(
        project_id,
        ["network-endpoint-groups", "describe", neg_name, f"--zone={zone}"],
        f"describe NEG '{neg_name}'",
        allow_not_found=True,
    )
    if payload is None:
        return ""
    if not isinstance(payload, dict):
        raise RuntimeError(
            "Unexpected gcloud network-endpoint-group output: expected a JSON object."
        )
    return _extract_named_ref(payload.get("network"), "/networks/", prefixes=()) or ""


def _discover_network_negs(
    project_id: str, network_name: str, initial_negs: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    if not network_name:
        return _dedupe(initial_negs)
    payload = _gcloud_compute_json(
        project_id, ["network-endpoint-groups", "list"], f"list NEGs in project '{project_id}'"
    )
    all_negs = list(initial_negs)
    for item in _require_json_list(payload, "network-endpoint-groups"):
        name, zone_raw = item.get("name"), item.get("zone")
        net_ref = _extract_named_ref(item.get("network"), "/networks/", prefixes=())
        zone = zone_raw.rstrip("/").rsplit("/", 1)[-1] if isinstance(zone_raw, str) else ""
        if (
            net_ref == network_name
            and zone
            and isinstance(name, str)
            and name.startswith(_NEG_PREFIXES)
        ):
            all_negs.append((zone, name))
    return _dedupe(all_negs)


def _discover_gateway_firewalls(
    project_id: str, network_name: str, gw_hashes: set[str]
) -> list[str]:
    if not network_name and not gw_hashes:
        return []
    payload = _gcloud_compute_json(
        project_id, ["firewall-rules", "list"], f"list firewall rules in project '{project_id}'"
    )
    firewalls: list[str] = []
    for fw in _require_json_list(payload, "firewall-rules"):
        fw_name = fw.get("name")
        if not isinstance(fw_name, str) or not fw_name.startswith(_FIREWALL_PREFIX):
            continue
        fw_net = _extract_named_ref(fw.get("network"), "/networks/", prefixes=())
        matches_hash = any(
            fw_name == f"{_FIREWALL_PREFIX}{h}" or fw_name.startswith(f"{_FIREWALL_PREFIX}{h}-")
            for h in gw_hashes
        )
        if (network_name and fw_net == network_name) or matches_hash:
            firewalls.append(fw_name)
    return _dedupe(firewalls)


def discover_orphaned_gateway_plan(
    project_id: str,
    environment: str,
    *,
    deployment_name: str = "",
    live_cluster_networks: set[str] | None = None,
) -> GatewayCleanupPlan:
    """Walks GCP Load Balancer references to build an ordered cleanup plan."""
    ip_address = get_static_ip(project_id, environment)
    fwd_rules, https_refs, http_refs = _discover_forwarding_rules(project_id, ip_address)
    https_proxies, https_ums = _discover_https_proxies(project_id, environment, https_refs)
    http_proxies, http_ums = _discover_http_proxies(project_id, http_refs)
    url_maps, backend_refs = _discover_url_maps_and_backends(
        project_id, _dedupe([*https_ums, *http_ums])
    )
    backends, health_checks, negs = _discover_backends_and_dependents(project_id, backend_refs)
    gw_hashes = _extract_gateway_hashes(
        [*fwd_rules, *https_proxies, *http_proxies, *url_maps, *backends, *health_checks]
    )
    resolved_net = (
        f"xmc-{deployment_name}-net"
        if deployment_name
        else (_resolve_network_from_neg(project_id, negs[0]) if negs else "")
    )
    is_shared_vpc = bool(
        resolved_net and live_cluster_networks and resolved_net in live_cluster_networks
    )
    if is_shared_vpc:
        print(
            f"Skipping VPC-wide NEG/firewall sweep on shared network '{resolved_net}' "
            "(used by other live GKE cluster(s))."
        )
        final_negs = _dedupe(negs)
        final_firewalls = _discover_gateway_firewalls(project_id, "", gw_hashes)
    else:
        final_negs = _discover_network_negs(project_id, resolved_net, negs)
        final_firewalls = _discover_gateway_firewalls(project_id, resolved_net, gw_hashes)
    return GatewayCleanupPlan(
        forwarding_rules=tuple(fwd_rules),
        target_https_proxies=tuple(https_proxies),
        target_http_proxies=tuple(http_proxies),
        url_maps=tuple(url_maps),
        backend_services=tuple(backends),
        health_checks=tuple(health_checks),
        zonal_negs=tuple(final_negs),
        firewall_rules=tuple(final_firewalls),
    )


def _delete_compute_resource(
    project_id: str, compute_args: list[str], label: str, *, dry_run: bool = False
) -> bool:
    if dry_run:
        print(f"[{GREEN}Dry-Run{NC}] Would delete {label}")
        return True
    print(f"Deleting {label}...")
    cmd = ["gcloud", "compute", *compute_args, f"--project={project_id}", "--quiet"]
    try:
        _run_gcloud(cmd, f"delete {label}", allow_not_found=True)
    except RuntimeError as e:
        log_error(str(e))
        return False
    print(f"{GREEN}Successfully deleted {label}{NC}")
    return True


def execute_cleanup_plan(
    project_id: str, plan: GatewayCleanupPlan, *, dry_run: bool = False
) -> None:
    """Deletes discovered orphaned Gateway resources in top-down dependency order."""
    global_collections = (
        ("forwarding-rules", "global forwarding rule", plan.forwarding_rules),
        ("target-https-proxies", "target HTTPS proxy", plan.target_https_proxies),
        ("target-http-proxies", "target HTTP proxy", plan.target_http_proxies),
        ("url-maps", "URL map", plan.url_maps),
        ("backend-services", "backend service", plan.backend_services),
        ("health-checks", "health check", plan.health_checks),
    )
    steps: list[tuple[list[str], str]] = [
        *(
            ([col, "delete", name, "--global"], f"{kind} '{name}'")
            for col, kind, names in global_collections
            for name in names
        ),
        *(
            (["network-endpoint-groups", "delete", n, f"--zone={z}"], f"zonal NEG '{n}' ({z})")
            for z, n in plan.zonal_negs
        ),
        *((["firewall-rules", "delete", f], f"firewall rule '{f}'") for f in plan.firewall_rules),
    ]
    failed = [
        label
        for args, label in steps
        if not _delete_compute_resource(project_id, args, label, dry_run=dry_run)
    ]
    if failed:
        raise RuntimeError(
            f"Failed to delete {len(failed)} orphaned gateway resource(s): {', '.join(failed)}"
        )


def cleanup_gateway_forwarding_rules(
    project_id: str,
    environment: str,
    *,
    dry_run: bool = False,
    deployment_name: str = "",
    cluster_name: str = "",
) -> None:
    """Verifies cluster absence and cleans up the orphaned GKE Gateway LB stack."""
    live_networks = verify_cluster_absent(
        project_id, environment, deployment_name=deployment_name, cluster_name=cluster_name
    )
    print(f"Inspecting orphaned Gateway LB resources for '{environment}' in '{project_id}'...")
    plan = discover_orphaned_gateway_plan(
        project_id,
        environment,
        deployment_name=deployment_name,
        live_cluster_networks=live_networks,
    )
    if plan.is_empty:
        print(f"{GREEN}No orphaned GKE Gateway LB resources found for '{environment}'.{NC}")
        return
    print(f"{RED}Found orphaned GKE Gateway load balancer resources to clean up.{NC}")
    execute_cleanup_plan(project_id, plan, dry_run=dry_run)


def _first_non_empty(*values: Any) -> str:
    for val in values:
        if val is not None and (text := str(val).strip()):
            return text
    return ""


def resolve_cleanup_target(args: argparse.Namespace) -> CleanupTarget:
    """Resolves project, environment, deployment_name, and cluster_name failing closed."""
    raw_config = getattr(args, "config", None)
    yaml_vars: dict[str, Any] = {}
    if raw_config:
        config_path = pathlib.Path(raw_config)
        if not config_path.is_file():
            raise FileNotFoundError(f"Configuration file not found: '{config_path}'")
        yaml_vars = parse_yaml_vars(config_path)

    project_id = _first_non_empty(
        getattr(args, "project_id", None),
        os.environ.get("PROJECT_ID"),
        os.environ.get("GCP_PROJECT_ID"),
        yaml_vars.get("project_id"),
    )
    if not project_id:
        raise ValueError(
            "Missing required 'project_id'. Specify it via -p/--project-id, "
            "PROJECT_ID/GCP_PROJECT_ID, or -c/--config."
        )
    environment = _first_non_empty(
        getattr(args, "environment", None),
        os.environ.get("XMANAGER_ENV"),
        yaml_vars.get("environment"),
    )
    if not environment:
        raise ValueError(
            "Missing required 'environment'. Specify it via -e/--environment, "
            "XMANAGER_ENV, or -c/--config."
        )
    deployment_name = _first_non_empty(
        getattr(args, "deployment_name", None),
        os.environ.get("XMC_DEPLOYMENT_NAME"),
        os.environ.get("DEPLOYMENT_NAME"),
        yaml_vars.get("deployment_name"),
    )
    cluster_name = _first_non_empty(
        getattr(args, "cluster_name", None),
        os.environ.get("CLUSTER_NAME"),
        yaml_vars.get("cluster_name"),
    )
    return CleanupTarget(
        project_id=project_id,
        environment=environment,
        deployment_name=deployment_name,
        cluster_name=cluster_name,
    )


def add_cleanup_gateway_arguments(parser: argparse.ArgumentParser) -> None:
    """Registers CLI arguments shared by standalone execution and dev_env subcommand."""
    parser.add_argument("-c", "--config", help="Path to deployment YAML config.")
    parser.add_argument("-p", "--project-id", help="Google Cloud project ID override.")
    parser.add_argument("-e", "--environment", help="Target environment override.")
    parser.add_argument("--deployment-name", help="Deployment name override.")
    parser.add_argument("--cluster-name", help="Explicit GKE cluster name override.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview orphaned LB resources in deletion order without deleting them.",
    )


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for dead-cluster GKE Gateway load balancer cleanup."""
    parser = argparse.ArgumentParser(
        description="Dead-cluster recovery for orphaned GKE Gateway load balancer resources."
    )
    add_cleanup_gateway_arguments(parser)
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    target = resolve_cleanup_target(args)
    cleanup_gateway_forwarding_rules(
        target.project_id,
        target.environment,
        dry_run=args.dry_run,
        deployment_name=target.deployment_name,
        cluster_name=target.cluster_name,
    )


if __name__ == "__main__":
    try:
        main()
    except (ValueError, FileNotFoundError, RuntimeError) as e:
        log_error(str(e))
        sys.exit(1)
