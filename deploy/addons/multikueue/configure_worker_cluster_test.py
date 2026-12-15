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
"""Unit tests for configure_worker_cluster."""

from __future__ import annotations

import io
import json
import unittest
from datetime import UTC, datetime
from unittest import mock

from deploy.addons.multikueue import configure_worker_cluster


class DisableJobsetLeaderElectionTest(unittest.TestCase):
    def test_appends_flag_to_upstream_v0_12_args_and_sets_recreate(self) -> None:
        deployment = {
            "spec": {
                "strategy": {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": "25%"}},
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "manager",
                                "args": [
                                    "--config=/controller_manager_config.yaml",
                                    "--zap-log-level=2",
                                ],
                            }
                        ]
                    }
                },
            }
        }
        updated, changed = configure_worker_cluster.disable_jobset_leader_election(deployment)
        self.assertTrue(changed)
        self.assertEqual(updated["spec"]["strategy"], {"type": "Recreate"})
        args = updated["spec"]["template"]["spec"]["containers"][0]["args"]
        self.assertEqual(
            args,
            [
                "--config=/controller_manager_config.yaml",
                "--zap-log-level=2",
                "--leader-elect=false",
            ],
        )

    def test_replaces_existing_leader_elect_flag(self) -> None:
        deployment = {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "manager",
                                "args": ["--leader-elect", "--zap-log-level=2"],
                            }
                        ]
                    }
                }
            }
        }
        updated, changed = configure_worker_cluster.disable_jobset_leader_election(deployment)
        self.assertTrue(changed)
        args = updated["spec"]["template"]["spec"]["containers"][0]["args"]
        self.assertEqual(args, ["--zap-log-level=2", "--leader-elect=false"])

    def test_idempotent_when_already_disabled_and_recreate(self) -> None:
        deployment = {
            "spec": {
                "strategy": {"type": "Recreate"},
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "manager",
                                "args": ["--zap-log-level=2", "--leader-elect=false"],
                            }
                        ]
                    }
                },
            }
        }
        _, changed = configure_worker_cluster.disable_jobset_leader_election(deployment)
        self.assertFalse(changed)

    def test_handles_null_args(self) -> None:
        deployment = {
            "spec": {"template": {"spec": {"containers": [{"name": "manager", "args": None}]}}}
        }
        updated, changed = configure_worker_cluster.disable_jobset_leader_election(deployment)
        self.assertTrue(changed)
        self.assertEqual(
            updated["spec"]["template"]["spec"]["containers"][0]["args"],
            ["--leader-elect=false"],
        )


class DisableKueueLeaderElectionTest(unittest.TestCase):
    def test_updates_leader_elect_true_to_false(self) -> None:
        cm = {
            "data": {
                "controller_manager_config.yaml": (
                    "apiVersion: config.kueue.x-k8s.io/v1beta1\n"
                    "kind: Configuration\n"
                    "leaderElection:\n"
                    "  leaderElect: true\n"
                    "  resourceName: c1f6bfd2.kueue.x-k8s.io\n"
                )
            }
        }
        updated, changed = configure_worker_cluster.disable_kueue_configmap_leader_election(cm)
        self.assertTrue(changed)
        self.assertIn("  leaderElect: false\n", updated["data"]["controller_manager_config.yaml"])
        self.assertIn(
            "  resourceName: c1f6bfd2.kueue.x-k8s.io\n",
            updated["data"]["controller_manager_config.yaml"],
        )

    def test_inserts_into_existing_leader_election_section_without_key(self) -> None:
        cm = {
            "data": {
                "controller_manager_config.yaml": (
                    "kind: Configuration\n"
                    "leaderElection:\n"
                    "  resourceName: c1f6bfd2.kueue.x-k8s.io\n"
                )
            }
        }
        updated, changed = configure_worker_cluster.disable_kueue_configmap_leader_election(cm)
        self.assertTrue(changed)
        self.assertEqual(
            updated["data"]["controller_manager_config.yaml"],
            (
                "kind: Configuration\n"
                "leaderElection:\n"
                "  leaderElect: false\n"
                "  resourceName: c1f6bfd2.kueue.x-k8s.io\n"
            ),
        )

    def test_ignores_indented_nested_leader_election_and_updates_top_level(self) -> None:
        cm = {
            "data": {
                "controller_manager_config.yaml": (
                    "foo:\n  leaderElection:\n    x: 1\nleaderElection:\n  leaderElect: true\n"
                )
            }
        }
        updated, changed = configure_worker_cluster.disable_kueue_configmap_leader_election(cm)
        self.assertTrue(changed)
        self.assertEqual(
            updated["data"]["controller_manager_config.yaml"],
            ("foo:\n  leaderElection:\n    x: 1\nleaderElection:\n  leaderElect: false\n"),
        )

    def test_rejects_inline_leader_election_yaml(self) -> None:
        cm = {"data": {"controller_manager_config.yaml": "leaderElection: {leaderElect: true}\n"}}
        with self.assertRaises(ValueError):
            configure_worker_cluster.disable_kueue_configmap_leader_election(cm)

    def test_idempotent_when_already_false(self) -> None:
        cm = {
            "data": {
                "controller_manager_config.yaml": (
                    "leaderElection:\n"
                    "  leaderElect: false\n"
                    "  resourceName: c1f6bfd2.kueue.x-k8s.io\n"
                )
            }
        }
        _, changed = configure_worker_cluster.disable_kueue_configmap_leader_election(cm)
        self.assertFalse(changed)

    def test_inserts_leader_election_section_when_missing(self) -> None:
        cm = {"data": {"controller_manager_config.yaml": "kind: Configuration\n"}}
        updated, changed = configure_worker_cluster.disable_kueue_configmap_leader_election(cm)
        self.assertTrue(changed)
        self.assertEqual(
            updated["data"]["controller_manager_config.yaml"],
            "kind: Configuration\nleaderElection:\n  leaderElect: false\n",
        )

    def test_handles_null_data(self) -> None:
        cm = {"data": None}
        updated, changed = configure_worker_cluster.disable_kueue_configmap_leader_election(cm)
        self.assertTrue(changed)
        self.assertEqual(
            updated["data"]["controller_manager_config.yaml"],
            "leaderElection:\n  leaderElect: false\n",
        )


class PatchManifestsTest(unittest.TestCase):
    def test_patches_jobset_kueue_deployments_and_configmap_in_list(self) -> None:
        manifest_list = {
            "apiVersion": "v1",
            "kind": "List",
            "items": [
                {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "kueue-system"}},
                {
                    "apiVersion": "apps/v1",
                    "kind": "Deployment",
                    "metadata": {"name": "jobset-controller-manager"},
                    "spec": {
                        "template": {
                            "spec": {
                                "containers": [{"name": "manager", "args": ["--zap-log-level=2"]}]
                            }
                        }
                    },
                },
                {
                    "apiVersion": "apps/v1",
                    "kind": "Deployment",
                    "metadata": {"name": "kueue-controller-manager"},
                    "spec": {},
                },
                {
                    "apiVersion": "v1",
                    "kind": "ConfigMap",
                    "metadata": {"name": "kueue-manager-config"},
                    "data": {
                        "controller_manager_config.yaml": "leaderElection:\n  leaderElect: true\n"
                    },
                },
            ],
        }
        updated, changed = configure_worker_cluster.patch_manifests(manifest_list)
        self.assertTrue(changed)
        self.assertEqual(updated["items"][1]["spec"]["strategy"], {"type": "Recreate"})
        self.assertEqual(
            updated["items"][1]["spec"]["template"]["spec"]["containers"][0]["args"],
            ["--zap-log-level=2", "--leader-elect=false"],
        )
        self.assertEqual(updated["items"][2]["spec"]["strategy"], {"type": "Recreate"})
        self.assertIn(
            "leaderElect: false", updated["items"][3]["data"]["controller_manager_config.yaml"]
        )


class SelectExpiredFinishedJobsetsTest(unittest.TestCase):
    def test_selects_only_expired_completed_or_failed_jobsets(self) -> None:
        now = datetime(2026, 12, 7, 15, 0, 0, tzinfo=UTC)
        jobsets = {
            "items": [
                {
                    "metadata": {
                        "name": "old-completed",
                        "creationTimestamp": "2026-11-20T00:00:00Z",
                    },
                    "status": {
                        "conditions": [
                            {
                                "type": "Completed",
                                "status": "True",
                                "lastTransitionTime": "2026-11-25T00:00:00Z",
                            }
                        ]
                    },
                },
                {
                    "metadata": {"name": "old-failed", "creationTimestamp": "2026-11-20T00:00:00Z"},
                    "status": {
                        "conditions": [
                            {
                                "type": "Failed",
                                "status": "True",
                                "lastTransitionTime": "2026-11-29T00:00:00Z",
                            }
                        ]
                    },
                },
                {
                    "metadata": {
                        "name": "recent-completed",
                        "creationTimestamp": "2026-12-05T00:00:00Z",
                    },
                    "status": {
                        "conditions": [
                            {
                                "type": "Completed",
                                "status": "True",
                                "lastTransitionTime": "2026-12-05T00:05:00Z",
                            }
                        ]
                    },
                },
                {
                    "metadata": {
                        "name": "old-still-running",
                        "creationTimestamp": "2026-11-01T00:00:00Z",
                    },
                    "status": {
                        "conditions": [
                            {
                                "type": "Completed",
                                "status": "False",
                                "lastTransitionTime": "2026-11-01T00:00:00Z",
                            }
                        ]
                    },
                },
            ]
        }
        expired = configure_worker_cluster.select_expired_finished_jobsets(
            jobsets, max_age_days=7, now=now
        )
        self.assertEqual(expired, ["old-completed", "old-failed"])

    def test_handles_null_fields_and_non_string_timestamps(self) -> None:
        now = datetime(2026, 12, 7, 15, 0, 0, tzinfo=UTC)
        jobsets = {
            "items": [
                None,
                {"metadata": None, "status": None},
                {
                    "metadata": {"name": "bad-ts", "creationTimestamp": 12345},
                    "status": {
                        "conditions": [
                            {
                                "type": "Completed",
                                "status": "True",
                                "lastTransitionTime": 99999,
                            }
                        ]
                    },
                },
            ]
        }
        self.assertEqual(
            configure_worker_cluster.select_expired_finished_jobsets(
                jobsets, max_age_days=7, now=now
            ),
            [],
        )


class MainCliTest(unittest.TestCase):
    def test_patch_manifests_decodes_multi_document_json_stream(self) -> None:
        docs = [
            {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "jobset-system"}},
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": "jobset-controller-manager"},
                "spec": {
                    "template": {
                        "spec": {"containers": [{"name": "manager", "args": ["--zap-log-level=2"]}]}
                    }
                },
            },
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": "kueue-manager-config"},
                "data": {
                    "controller_manager_config.yaml": "leaderElection:\n  leaderElect: true\n"
                },
            },
        ]
        stream = "\n".join(json.dumps(doc, indent=4) for doc in docs) + "\n"
        stdout = io.StringIO()
        with (
            mock.patch("sys.stdin", io.StringIO(stream)),
            mock.patch("sys.stdout", stdout),
        ):
            rc = configure_worker_cluster.main(["patch-manifests"])
        self.assertEqual(rc, 0)
        parsed = json.loads(stdout.getvalue())
        self.assertEqual(parsed["kind"], "List")
        self.assertEqual(
            [item["kind"] for item in parsed["items"]], ["Namespace", "Deployment", "ConfigMap"]
        )
        self.assertEqual(parsed["items"][1]["spec"]["strategy"], {"type": "Recreate"})
        self.assertEqual(
            parsed["items"][1]["spec"]["template"]["spec"]["containers"][0]["args"],
            ["--zap-log-level=2", "--leader-elect=false"],
        )
        self.assertIn(
            "leaderElect: false", parsed["items"][2]["data"]["controller_manager_config.yaml"]
        )

    def test_patch_manifests_flattens_list_in_stream(self) -> None:
        stream = "\n".join(
            [
                json.dumps(
                    {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "a"}}, indent=4
                ),
                json.dumps(
                    {
                        "apiVersion": "v1",
                        "kind": "List",
                        "items": [
                            {
                                "apiVersion": "apps/v1",
                                "kind": "Deployment",
                                "metadata": {"name": "kueue-controller-manager"},
                                "spec": {},
                            }
                        ],
                    },
                    indent=4,
                ),
            ]
        )
        stdout = io.StringIO()
        with (
            mock.patch("sys.stdin", io.StringIO(stream)),
            mock.patch("sys.stdout", stdout),
        ):
            rc = configure_worker_cluster.main(["patch-manifests"])
        self.assertEqual(rc, 0)
        parsed = json.loads(stdout.getvalue())
        self.assertEqual(len(parsed["items"]), 2)
        self.assertEqual(parsed["items"][1]["spec"]["strategy"], {"type": "Recreate"})

    def test_expired_jobsets_emits_one_name_per_line(self) -> None:
        jobsets = {
            "items": [
                {
                    "metadata": {"name": "js-b"},
                    "status": {
                        "conditions": [
                            {
                                "type": "Completed",
                                "status": "True",
                                "lastTransitionTime": "2026-11-01T00:00:00Z",
                            }
                        ]
                    },
                },
                {
                    "metadata": {"name": "js-a"},
                    "status": {
                        "conditions": [
                            {
                                "type": "Failed",
                                "status": "True",
                                "lastTransitionTime": "2026-11-02T00:00:00Z",
                            }
                        ]
                    },
                },
            ]
        }
        stdout = io.StringIO()
        with (
            mock.patch("sys.stdin", io.StringIO(json.dumps(jobsets))),
            mock.patch("sys.stdout", stdout),
        ):
            rc = configure_worker_cluster.main(
                ["expired-jobsets", "--max-age-days", "7", "--now", "2026-12-07T15:00:00Z"]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(stdout.getvalue(), "js-a\njs-b\n")


if __name__ == "__main__":
    unittest.main()
