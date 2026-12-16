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
"""Hermetic unit tests for MultiKueue worker topology bootstrap manifests."""

from __future__ import annotations

import os
import re
import unittest
from pathlib import Path

_TOPOLOGY_REL_DIR = Path("deploy/addons/multikueue/manifests/worker-topology")
_EXPECTED_QUEUES: tuple[tuple[str, str, str, bool], ...] = (
    ("cpu-queue", "cpu-cluster-queue", "cpu-flavor", True),
    ("gpu-queue", "gpu-cluster-queue", "gpu-flavor", True),
    ("tpu-queue", "tpu-cluster-queue", "tpu-flavor", False),
)


def _resolve_topology_dir() -> Path:
    """Resolves the worker-topology manifests directory across Bazel and local runs."""
    candidates: list[Path] = []
    if workspace := os.environ.get("BUILD_WORKSPACE_DIRECTORY"):
        candidates.append(Path(workspace) / _TOPOLOGY_REL_DIR)
    if test_srcdir := os.environ.get("TEST_SRCDIR"):
        workspace_name = os.environ.get("TEST_WORKSPACE", "_main")
        candidates.append(Path(test_srcdir) / workspace_name / _TOPOLOGY_REL_DIR)
    candidates.append(Path(__file__).resolve().parent / "manifests" / "worker-topology")

    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    raise FileNotFoundError(f"Could not locate {_TOPOLOGY_REL_DIR} in {candidates}")


def _split_yaml_documents(content: str) -> list[str]:
    """Splits a multi-document YAML string into non-empty resource blocks."""
    docs = re.split(r"(?m)^---\s*$", content)
    return [
        doc
        for doc in docs
        if any(line.strip() and not line.strip().startswith("#") for line in doc.splitlines())
    ]


def _extract_scalar(doc: str, pattern: str) -> str | None:
    """Extracts a single captured regex group from a YAML document block."""
    match = re.search(pattern, doc, re.MULTILINE)
    return match.group(1).strip().strip("\"'") if match else None


class WorkerTopologyManifestsTest(unittest.TestCase):
    """Verifies worker-topology bootstrap manifests mirror XMC target queues."""

    def setUp(self) -> None:
        super().setUp()
        self.topology_dir = _resolve_topology_dir()

    def test_kustomization_lists_all_queue_manifests(self) -> None:
        kustomization = (self.topology_dir / "kustomization.yaml").read_text(encoding="utf-8")
        self.assertIn("apiVersion: kustomize.config.k8s.io/v1beta1", kustomization)
        self.assertIn("kind: Kustomization", kustomization)
        resources = re.findall(r"(?m)^\s*-\s+([^\s#]+)\s*$", kustomization)
        self.assertEqual(
            resources,
            ["cpu-queue.yaml", "gpu-queue.yaml", "tpu-queue.yaml"],
        )

    def test_queue_manifests_define_mirrored_topology(self) -> None:
        for queue_name, cluster_queue_name, flavor_name, has_limit_range in _EXPECTED_QUEUES:
            with self.subTest(queue=queue_name):
                manifest_path = self.topology_dir / f"{queue_name}.yaml"
                content = manifest_path.read_text(encoding="utf-8")
                docs = _split_yaml_documents(content)

                by_kind: dict[str, str] = {}
                for doc in docs:
                    kind = _extract_scalar(doc, r"^kind:\s*(\S+)")
                    self.assertIsNotNone(kind, f"Missing kind in {manifest_path}")
                    assert kind is not None
                    self.assertNotIn(kind, by_kind, f"Duplicate {kind} in {manifest_path}")
                    by_kind[kind] = doc

                expected_kinds = {"ResourceFlavor", "ClusterQueue", "Namespace", "LocalQueue"}
                if has_limit_range:
                    expected_kinds.add("LimitRange")
                self.assertEqual(set(by_kind), expected_kinds)

                rf_doc = by_kind["ResourceFlavor"]
                self.assertEqual(
                    _extract_scalar(rf_doc, r"^apiVersion:\s*(\S+)"), "kueue.x-k8s.io/v1beta2"
                )
                self.assertEqual(
                    _extract_scalar(rf_doc, r"^metadata:\n\s+name:\s*(\S+)"), flavor_name
                )

                cq_doc = by_kind["ClusterQueue"]
                self.assertEqual(
                    _extract_scalar(cq_doc, r"^apiVersion:\s*(\S+)"), "kueue.x-k8s.io/v1beta2"
                )
                self.assertEqual(
                    _extract_scalar(cq_doc, r"^metadata:\n\s+name:\s*(\S+)"), cluster_queue_name
                )
                self.assertNotIn("admissionChecksStrategy", cq_doc)
                self.assertIn("preemption:", cq_doc)
                self.assertIn("withinClusterQueue: Never", cq_doc)

                ns_doc = by_kind["Namespace"]
                self.assertEqual(_extract_scalar(ns_doc, r"^apiVersion:\s*(\S+)"), "v1")
                self.assertEqual(
                    _extract_scalar(ns_doc, r"^metadata:\n\s+name:\s*(\S+)"), queue_name
                )

                lq_doc = by_kind["LocalQueue"]
                self.assertEqual(
                    _extract_scalar(lq_doc, r"^apiVersion:\s*(\S+)"), "kueue.x-k8s.io/v1beta2"
                )
                self.assertEqual(_extract_scalar(lq_doc, r"^\s+namespace:\s*(\S+)"), queue_name)
                self.assertEqual(_extract_scalar(lq_doc, r"^\s+name:\s*(\S+)"), queue_name)
                self.assertEqual(
                    _extract_scalar(lq_doc, r"^\s+clusterQueue:\s*(\S+)"), cluster_queue_name
                )

                if has_limit_range:
                    lr_doc = by_kind["LimitRange"]
                    self.assertEqual(_extract_scalar(lr_doc, r"^apiVersion:\s*(\S+)"), "v1")
                    self.assertEqual(_extract_scalar(lr_doc, r"^\s+namespace:\s*(\S+)"), queue_name)
                    self.assertEqual(
                        _extract_scalar(lr_doc, r"^\s+name:\s*(\S+)"), f"{queue_name}-defaults"
                    )

    def test_tpu_flavor_includes_tpu_toleration(self) -> None:
        tpu_content = (self.topology_dir / "tpu-queue.yaml").read_text(encoding="utf-8")
        self.assertIn('key: "google.com/tpu"', tpu_content)
        self.assertIn('operator: "Equal"', tpu_content)
        self.assertIn('value: "present"', tpu_content)
        self.assertIn('effect: "NoSchedule"', tpu_content)


if __name__ == "__main__":
    unittest.main()
