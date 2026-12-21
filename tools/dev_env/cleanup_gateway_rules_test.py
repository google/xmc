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

"""Unit tests for cleanup_gateway_rules.py."""

import argparse
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from tools.dev_env import cleanup_gateway_rules
from tools.dev_env.cleanup_gateway_rules import CleanupTarget, GatewayCleanupPlan


def _proc(stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr=stderr)


def _json_proc(payload: Any) -> subprocess.CompletedProcess[str]:
    return _proc(stdout=json.dumps(payload))


def _not_found_err(cmd_name: str = "gcloud") -> subprocess.CalledProcessError:
    return subprocess.CalledProcessError(
        returncode=1, cmd=[cmd_name], stderr="ERROR: Could not fetch resource: NOT_FOUND"
    )


class VerifyClusterAbsentTest(unittest.TestCase):
    """Tests for the live-cluster safety guard."""

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_allows_cleanup_and_returns_live_networks(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _json_proc(
            [
                {
                    "name": "xmc-other-staging",
                    "location": "us-central1",
                    "status": "RUNNING",
                    "network": "xmc-shared-net",
                },
                {
                    "name": "unrelated-dev",
                    "location": "us-central1",
                    "status": "RUNNING",
                    "networkConfig": {"network": "projects/p/global/networks/vpc-2"},
                },
            ]
        )
        live_nets = cleanup_gateway_rules.verify_cluster_absent(
            "my-proj", "dev", deployment_name="my-deploy"
        )
        self.assertEqual(live_nets, {"xmc-shared-net", "vpc-2"})

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_blocks_when_deployment_cluster_exists(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _json_proc(
            [{"name": "xmc-my-deploy-dev", "location": "us-central1", "status": "RUNNING"}]
        )
        with self.assertRaisesRegex(RuntimeError, "xmc-my-deploy-dev.*RUNNING"):
            cleanup_gateway_rules.verify_cluster_absent(
                "my-proj", "dev", deployment_name="my-deploy"
            )

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_blocks_when_explicit_or_env_suffix_cluster_exists(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _json_proc(
            [{"name": "custom-cluster", "location": "europe-west1", "status": "STOPPING"}]
        )
        with self.assertRaisesRegex(RuntimeError, "custom-cluster.*STOPPING"):
            cleanup_gateway_rules.verify_cluster_absent(
                "my-proj", "dev", cluster_name="custom-cluster"
            )

        mock_run.return_value = _json_proc(
            [{"name": "xmc-team-a-dev", "location": "us-east1", "status": "RUNNING"}]
        )
        with self.assertRaisesRegex(RuntimeError, "xmc-team-a-dev"):
            cleanup_gateway_rules.verify_cluster_absent("my-proj", "dev")

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_fails_closed_on_gcloud_or_json_error(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = subprocess.CalledProcessError(
            returncode=1, cmd=["gcloud"], stderr="PERMISSION_DENIED"
        )
        with self.assertRaisesRegex(RuntimeError, "PERMISSION_DENIED"):
            cleanup_gateway_rules.verify_cluster_absent("my-proj", "dev")

        mock_run.side_effect = None
        mock_run.return_value = _proc(stdout="{bad-json")
        with self.assertRaisesRegex(RuntimeError, "Failed to parse gcloud JSON"):
            cleanup_gateway_rules.verify_cluster_absent("my-proj", "dev")


class DiscoverOrphanedGatewayPlanTest(unittest.TestCase):
    """Tests for reference-walked GCP Load Balancer discovery."""

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_get_static_ip_variants(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _proc(stdout="34.120.1.2\n")
        self.assertEqual(cleanup_gateway_rules.get_static_ip("my-proj", "dev"), "34.120.1.2")

        mock_run.side_effect = _not_found_err()
        self.assertIsNone(cleanup_gateway_rules.get_static_ip("my-proj", "dev"))

        mock_run.side_effect = FileNotFoundError("no gcloud")
        with self.assertRaisesRegex(RuntimeError, "Failed to execute gcloud"):
            cleanup_gateway_rules.get_static_ip("my-proj", "dev")

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_full_reference_walk_discovers_chain_and_ignores_other_envs(
        self, mock_run: MagicMock
    ) -> None:
        responses: list[tuple[str, subprocess.CompletedProcess[str]]] = [
            ("addresses describe xmc-gateway-static-ip-dev", _proc("34.120.1.2\n")),
            (
                "forwarding-rules list",
                _json_proc(
                    [
                        {
                            "name": "gkegw1-h123-xmc-gw-https",
                            "target": "https://compute.googleapis.com/compute/v1/projects/p/global/targetHttpsProxies/gkegw1-h123-https-proxy",
                        },
                        {
                            "name": "gkegw1-h123-xmc-gw-http",
                            "target": "https://compute.googleapis.com/compute/v1/projects/p/global/targetHttpProxies/gkegw1-h123-http-proxy",
                        },
                        {"name": "unrelated-rule", "target": "..."},
                    ]
                ),
            ),
            (
                "target-https-proxies list",
                _json_proc(
                    [
                        {
                            "name": "gkegw1-h123-https-proxy",
                            "certificateMap": "//certificatemanager.googleapis.com/projects/p/locations/global/certificateMaps/xmc-cert-map-dev",
                            "urlMap": "https://compute.googleapis.com/compute/v1/projects/p/global/urlMaps/gkegw1-h123-urlmap",
                        },
                        {
                            "name": "gkegw1-other-https-proxy",
                            "certificateMap": "//certificatemanager.googleapis.com/projects/p/locations/global/certificateMaps/xmc-cert-map-staging",
                            "urlMap": "https://compute.googleapis.com/compute/v1/projects/p/global/urlMaps/gkegw1-other-urlmap",
                        },
                    ]
                ),
            ),
            (
                "target-http-proxies describe gkegw1-h123-http-proxy",
                _json_proc(
                    {
                        "name": "gkegw1-h123-http-proxy",
                        "urlMap": "https://compute.googleapis.com/compute/v1/projects/p/global/urlMaps/gkegw1-h123-redirect-um",
                    }
                ),
            ),
            (
                "url-maps describe gkegw1-h123-urlmap",
                _json_proc(
                    {
                        "defaultService": "https://compute.googleapis.com/compute/v1/projects/p/global/backendServices/gkegw1-h123-bs-default",
                        "pathMatchers": [
                            {
                                "routeRules": [
                                    {
                                        "routeAction": {
                                            "weightedBackendServices": [
                                                {
                                                    "backendService": "https://compute.googleapis.com/compute/v1/projects/p/global/backendServices/gkegw1-h123-bs-api"
                                                },
                                                {
                                                    "backendService": "https://compute.googleapis.com/compute/v1/projects/p/global/backendServices/custom-non-gke-bs"
                                                },
                                            ]
                                        }
                                    }
                                ]
                            }
                        ],
                    }
                ),
            ),
            (
                "url-maps describe gkegw1-h123-redirect-um",
                _json_proc({"name": "gkegw1-h123-redirect-um"}),
            ),
            (
                "backend-services describe gkegw1-h123-bs-default",
                _json_proc(
                    {
                        "healthChecks": [
                            "https://compute.googleapis.com/compute/v1/projects/p/global/healthChecks/gkegw1-h123-hc-1"
                        ],
                        "backends": [
                            {
                                "group": "https://compute.googleapis.com/compute/v1/projects/p/zones/us-central1-a/networkEndpointGroups/k8s1-uid-xmc-ui-80-abc"
                            }
                        ],
                    }
                ),
            ),
            (
                "backend-services describe gkegw1-h123-bs-api",
                _json_proc(
                    {
                        "healthChecks": [
                            "https://compute.googleapis.com/compute/v1/projects/p/global/healthChecks/gkegw1-h123-hc-2"
                        ],
                        "backends": [
                            {
                                "group": "https://compute.googleapis.com/compute/v1/projects/p/zones/us-central1-b/networkEndpointGroups/k8s1-uid-xmc-api-8080-def"
                            }
                        ],
                    }
                ),
            ),
            (
                "network-endpoint-groups describe k8s1-uid-xmc-ui-80-abc",
                _json_proc(
                    {
                        "network": "https://compute.googleapis.com/compute/v1/projects/p/global/networks/xmc-my-dep-net"
                    }
                ),
            ),
            (
                "network-endpoint-groups list",
                _json_proc(
                    [
                        {
                            "name": "k8s1-uid-xmc-grpc-50051-ghi",
                            "zone": "https://compute.googleapis.com/compute/v1/projects/p/zones/us-central1-a",
                            "network": "https://compute.googleapis.com/compute/v1/projects/p/global/networks/xmc-my-dep-net",
                        },
                        {
                            "name": "k8s1-other-env-neg",
                            "zone": "us-central1-a",
                            "network": "https://compute.googleapis.com/compute/v1/projects/p/global/networks/xmc-other-net",
                        },
                    ]
                ),
            ),
            (
                "firewall-rules list",
                _json_proc(
                    [
                        {
                            "name": "gkegw1-l7-h123-all",
                            "network": "https://compute.googleapis.com/compute/v1/projects/p/global/networks/xmc-my-dep-net",
                        },
                        {
                            "name": "gkegw1-l7-other-all",
                            "network": "https://compute.googleapis.com/compute/v1/projects/p/global/networks/xmc-other-net",
                        },
                    ]
                ),
            ),
        ]

        def fake_gcloud(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            joined = " ".join(cmd)
            for pattern, resp in responses:
                if pattern in joined:
                    return resp
            raise AssertionError(f"Unexpected command: {joined}")

        mock_run.side_effect = fake_gcloud
        plan = cleanup_gateway_rules.discover_orphaned_gateway_plan("p", "dev")
        self.assertFalse(plan.is_empty)
        self.assertEqual(
            plan.forwarding_rules, ("gkegw1-h123-xmc-gw-https", "gkegw1-h123-xmc-gw-http")
        )
        self.assertEqual(plan.target_https_proxies, ("gkegw1-h123-https-proxy",))
        self.assertEqual(plan.target_http_proxies, ("gkegw1-h123-http-proxy",))
        self.assertEqual(plan.url_maps, ("gkegw1-h123-urlmap", "gkegw1-h123-redirect-um"))
        self.assertEqual(plan.backend_services, ("gkegw1-h123-bs-default", "gkegw1-h123-bs-api"))
        self.assertEqual(plan.health_checks, ("gkegw1-h123-hc-1", "gkegw1-h123-hc-2"))
        self.assertEqual(
            plan.zonal_negs,
            (
                ("us-central1-a", "k8s1-uid-xmc-ui-80-abc"),
                ("us-central1-b", "k8s1-uid-xmc-api-8080-def"),
                ("us-central1-a", "k8s1-uid-xmc-grpc-50051-ghi"),
            ),
        )
        self.assertEqual(plan.firewall_rules, ("gkegw1-l7-h123-all",))

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_recovers_via_cert_map_when_forwarding_rule_and_ip_already_deleted(
        self, mock_run: MagicMock
    ) -> None:
        def fake_gcloud(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            joined = " ".join(cmd)
            if "addresses describe" in joined or "url-maps describe" in joined:
                raise _not_found_err()
            if "target-https-proxies list" in joined:
                return _json_proc(
                    [
                        {
                            "name": "gkegw1-h999-https",
                            "certificateMap": "//certificatemanager.googleapis.com/projects/p/locations/global/certificateMaps/xmc-cert-map-dev",
                            "urlMap": "https://compute.googleapis.com/compute/v1/projects/p/global/urlMaps/gkegw1-h999-um",
                        }
                    ]
                )
            if "firewall-rules list" in joined:
                return _json_proc(
                    [{"name": "gkegw1-l7-h999", "network": ".../networks/unknown-net"}]
                )
            raise AssertionError(f"Unexpected command: {joined}")

        mock_run.side_effect = fake_gcloud
        plan = cleanup_gateway_rules.discover_orphaned_gateway_plan("p", "dev")
        self.assertEqual(plan.forwarding_rules, ())
        self.assertEqual(plan.target_https_proxies, ("gkegw1-h999-https",))
        self.assertEqual(plan.url_maps, ())
        self.assertEqual(plan.firewall_rules, ("gkegw1-l7-h999",))

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_returns_empty_plan_when_nothing_orphaned(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _proc("")
        plan = cleanup_gateway_rules.discover_orphaned_gateway_plan("p", "dev")
        self.assertTrue(plan.is_empty)

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_shared_vpc_skips_network_wide_neg_and_firewall_sweep(
        self, mock_run: MagicMock
    ) -> None:
        responses: list[tuple[str, subprocess.CompletedProcess[str]]] = [
            ("addresses describe", _proc("34.120.1.2\n")),
            (
                "forwarding-rules list",
                _json_proc(
                    [
                        {
                            "name": "gkegw1-h123-https",
                            "target": "https://compute.googleapis.com/compute/v1/projects/p/global/targetHttpsProxies/gkegw1-h123-proxy",
                        }
                    ]
                ),
            ),
            (
                "target-https-proxies list",
                _json_proc(
                    [
                        {
                            "name": "gkegw1-h123-proxy",
                            "urlMap": "https://compute.googleapis.com/compute/v1/projects/p/global/urlMaps/gkegw1-h123-um",
                        }
                    ]
                ),
            ),
            (
                "url-maps describe gkegw1-h123-um",
                _json_proc(
                    {
                        "defaultService": "https://compute.googleapis.com/compute/v1/projects/p/global/backendServices/gkegw1-h123-bs"
                    }
                ),
            ),
            (
                "backend-services describe gkegw1-h123-bs",
                _json_proc(
                    {
                        "backends": [
                            {
                                "group": "https://compute.googleapis.com/compute/v1/projects/p/zones/us-central1-a/networkEndpointGroups/k8s1-dead-neg"
                            }
                        ]
                    }
                ),
            ),
            (
                "network-endpoint-groups describe k8s1-dead-neg",
                _json_proc(
                    {
                        "network": "https://compute.googleapis.com/compute/v1/projects/p/global/networks/shared-vpc"
                    }
                ),
            ),
            (
                "firewall-rules list",
                _json_proc(
                    [
                        {
                            "name": "gkegw1-l7-h123-all",
                            "network": "https://compute.googleapis.com/compute/v1/projects/p/global/networks/shared-vpc",
                        },
                        {
                            "name": "gkegw1-l7-sibling-live",
                            "network": "https://compute.googleapis.com/compute/v1/projects/p/global/networks/shared-vpc",
                        },
                    ]
                ),
            ),
        ]

        def fake_gcloud(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            joined = " ".join(cmd)
            if "network-endpoint-groups list" in joined:
                raise AssertionError("Should not sweep all NEGs on a shared VPC")
            for pattern, resp in responses:
                if pattern in joined:
                    return resp
            raise AssertionError(f"Unexpected command: {joined}")

        mock_run.side_effect = fake_gcloud
        plan = cleanup_gateway_rules.discover_orphaned_gateway_plan(
            "p", "dev", live_cluster_networks={"shared-vpc"}
        )
        self.assertEqual(plan.zonal_negs, (("us-central1-a", "k8s1-dead-neg"),))
        self.assertEqual(plan.firewall_rules, ("gkegw1-l7-h123-all",))

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_invalid_json_shapes_raise_runtime_error(self, mock_run: MagicMock) -> None:
        mock_run.return_value = _json_proc({"not": "a-list"})
        with self.assertRaisesRegex(RuntimeError, "expected a JSON list"):
            cleanup_gateway_rules._discover_forwarding_rules("p", "34.1.2.3")

        mock_run.return_value = _json_proc(["not-a-dict"])
        with self.assertRaisesRegex(RuntimeError, "expected a JSON object"):
            cleanup_gateway_rules._describe_global_resource("p", "url-maps", "gkegw1-um")

        mock_run.return_value = _json_proc(["not-a-dict"])
        with self.assertRaisesRegex(RuntimeError, "expected a JSON object"):
            cleanup_gateway_rules._resolve_network_from_neg("p", ("us-central1-a", "k8s1-neg"))


class ExecuteAndOrchestrateCleanupTest(unittest.TestCase):
    """Tests for top-down ordered deletion, dry-run, error propagation, and CLI resolution."""

    def _sample_plan(self) -> GatewayCleanupPlan:
        return GatewayCleanupPlan(
            forwarding_rules=("gkegw1-fr",),
            target_https_proxies=("gkegw1-https",),
            target_http_proxies=("gkegw1-http",),
            url_maps=("gkegw1-um",),
            backend_services=("gkegw1-bs",),
            health_checks=("gkegw1-hc",),
            zonal_negs=(("us-central1-a", "k8s1-neg"),),
            firewall_rules=("gkegw1-l7-fw",),
        )

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_execute_cleanup_plan_deletes_in_strict_dependency_order(
        self, mock_run: MagicMock
    ) -> None:
        mock_run.return_value = _proc()
        cleanup_gateway_rules.execute_cleanup_plan("my-proj", self._sample_plan(), dry_run=False)
        issued = [" ".join(call.args[0][2:5]) for call in mock_run.call_args_list]
        self.assertEqual(
            issued,
            [
                "forwarding-rules delete gkegw1-fr",
                "target-https-proxies delete gkegw1-https",
                "target-http-proxies delete gkegw1-http",
                "url-maps delete gkegw1-um",
                "backend-services delete gkegw1-bs",
                "health-checks delete gkegw1-hc",
                "network-endpoint-groups delete k8s1-neg",
                "firewall-rules delete gkegw1-l7-fw",
            ],
        )

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_execute_cleanup_plan_dry_run_makes_no_gcloud_calls(self, mock_run: MagicMock) -> None:
        cleanup_gateway_rules.execute_cleanup_plan("my-proj", self._sample_plan(), dry_run=True)
        mock_run.assert_not_called()

    @patch("tools.dev_env.cleanup_gateway_rules.log_error")
    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_execute_cleanup_plan_continues_on_error_and_raises_summary(
        self, mock_run: MagicMock, mock_log_error: MagicMock
    ) -> None:
        mock_run.side_effect = [
            subprocess.CalledProcessError(returncode=1, cmd=["gcloud"], stderr="resourceInUse"),
            _not_found_err(),
        ]
        plan = GatewayCleanupPlan(
            forwarding_rules=("gkegw1-fr",),
            firewall_rules=("gkegw1-l7-fw",),
        )
        with self.assertRaisesRegex(RuntimeError, "gkegw1-fr"):
            cleanup_gateway_rules.execute_cleanup_plan("my-proj", plan, dry_run=False)
        self.assertEqual(mock_run.call_count, 2)
        mock_log_error.assert_called_once()

    @patch("tools.dev_env.cleanup_gateway_rules.execute_cleanup_plan")
    @patch("tools.dev_env.cleanup_gateway_rules.discover_orphaned_gateway_plan")
    @patch("tools.dev_env.cleanup_gateway_rules.verify_cluster_absent", return_value={"live-net"})
    def test_orchestrator_runs_guard_before_discovery_and_execution(
        self,
        mock_guard: MagicMock,
        mock_discover: MagicMock,
        mock_execute: MagicMock,
    ) -> None:
        mock_discover.return_value = GatewayCleanupPlan()
        cleanup_gateway_rules.cleanup_gateway_forwarding_rules(
            "my-proj", "dev", dry_run=True, deployment_name="dep1", cluster_name="cl1"
        )
        mock_guard.assert_called_once_with(
            "my-proj", "dev", deployment_name="dep1", cluster_name="cl1"
        )
        mock_discover.assert_called_once_with(
            "my-proj", "dev", deployment_name="dep1", live_cluster_networks={"live-net"}
        )
        mock_execute.assert_not_called()

        plan = self._sample_plan()
        mock_discover.return_value = plan
        cleanup_gateway_rules.cleanup_gateway_forwarding_rules(
            "my-proj", "dev", dry_run=True, deployment_name="dep1"
        )
        mock_execute.assert_called_once_with("my-proj", plan, dry_run=True)

    def test_resolve_cleanup_target_reads_explicit_yaml_and_cli_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "deploy.yaml"
            cfg_file.write_text(
                "vars:\n  project_id: yaml-proj\n  environment: yaml-env\n  deployment_name: yaml-dep\n",
                encoding="utf-8",
            )
            args = argparse.Namespace(
                config=str(cfg_file),
                project_id=None,
                environment=None,
                deployment_name=None,
                cluster_name=None,
            )
            with patch.dict(os.environ, {}, clear=True):
                target = cleanup_gateway_rules.resolve_cleanup_target(args)
            self.assertEqual(
                target,
                CleanupTarget(
                    project_id="yaml-proj",
                    environment="yaml-env",
                    deployment_name="yaml-dep",
                    cluster_name="",
                ),
            )

    def test_resolve_cleanup_target_omits_local_auto_discovery_and_fails_closed(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            # Explicit -p/-e/--deployment-name must NOT pick up deploy/local/xmanager-cloud-local.yaml.
            args = argparse.Namespace(
                config=None,
                project_id="prod-proj",
                environment="staging",
                deployment_name="my-dep",
                cluster_name=None,
            )
            target = cleanup_gateway_rules.resolve_cleanup_target(args)
            self.assertEqual(
                target,
                CleanupTarget(
                    project_id="prod-proj",
                    environment="staging",
                    deployment_name="my-dep",
                    cluster_name="",
                ),
            )

            # Missing environment must fail closed instead of defaulting to 'dev'.
            with self.assertRaisesRegex(ValueError, "Missing required 'environment'"):
                cleanup_gateway_rules.resolve_cleanup_target(
                    argparse.Namespace(
                        config=None,
                        project_id="prod-proj",
                        environment=None,
                        deployment_name=None,
                        cluster_name=None,
                    )
                )

            # Missing project_id must fail closed.
            with self.assertRaisesRegex(ValueError, "Missing required 'project_id'"):
                cleanup_gateway_rules.resolve_cleanup_target(
                    argparse.Namespace(
                        config=None,
                        project_id=None,
                        environment="staging",
                        deployment_name=None,
                        cluster_name=None,
                    )
                )

            # Missing explicit -c config file must fail closed.
            with self.assertRaisesRegex(FileNotFoundError, "Configuration file not found"):
                cleanup_gateway_rules.resolve_cleanup_target(
                    argparse.Namespace(
                        config="/nonexistent/path/deploy.yaml",
                        project_id="prod-proj",
                        environment="staging",
                        deployment_name=None,
                        cluster_name=None,
                    )
                )

    @patch("tools.dev_env.cleanup_gateway_rules.cleanup_gateway_forwarding_rules")
    def test_main_passes_resolved_target_fields(self, mock_cleanup: MagicMock) -> None:
        with patch.dict(os.environ, {}, clear=True):
            cleanup_gateway_rules.main(
                [
                    "-p",
                    "p1",
                    "-e",
                    "staging",
                    "--deployment-name",
                    "dep-x",
                    "--cluster-name",
                    "gke-x",
                    "--dry-run",
                ]
            )
        mock_cleanup.assert_called_once_with(
            "p1",
            "staging",
            dry_run=True,
            deployment_name="dep-x",
            cluster_name="gke-x",
        )


if __name__ == "__main__":
    unittest.main()
