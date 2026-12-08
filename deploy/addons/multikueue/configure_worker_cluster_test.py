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

import unittest
from datetime import UTC, datetime

from deploy.addons.multikueue import configure_worker_cluster


class DisableJobsetLeaderElectionTest(unittest.TestCase):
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

    def test_idempotent_when_already_disabled(self) -> None:
        deployment = {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "manager",
                                "args": ["--zap-log-level=2", "--leader-elect=false"],
                            }
                        ]
                    }
                }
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


if __name__ == "__main__":
    unittest.main()
