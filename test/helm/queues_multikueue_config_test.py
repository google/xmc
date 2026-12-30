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

"""Helm template tests for Kueue queue flavors and MultiKueue dispatch configuration."""

import re
import unittest

from chart_test_lib import render_template, require_helm

CPU_QUEUE_TEMPLATE = "templates/kueue-dev/cpu-queue.yaml"
GPU_QUEUE_TEMPLATE = "templates/kueue-dev/gpu-queue.yaml"
TPU_QUEUE_TEMPLATE = "templates/kueue-dev/tpu-queue.yaml"
MULTIKUEUE_TEMPLATE = "templates/kueue-dev/multikueue.yaml"

QUEUE_TEMPLATES: dict[str, str] = {
    "cpu": CPU_QUEUE_TEMPLATE,
    "gpu": GPU_QUEUE_TEMPLATE,
    "tpu": TPU_QUEUE_TEMPLATE,
}


def _split_yaml_docs(manifest: str) -> list[str]:
    """Splits a rendered multi-document YAML stream into non-empty resource documents."""
    return [chunk for chunk in re.split(r"(?m)^---\s*$", manifest) if "kind:" in chunk]


def _docs_by_kind_and_name(manifest: str) -> dict[tuple[str, str], str]:
    """Indexes rendered YAML documents by `(kind, metadata.name)`."""
    indexed: dict[tuple[str, str], str] = {}
    for doc in _split_yaml_docs(manifest):
        kind_match = re.search(r"(?m)^kind:\s*\"?([^\s\"]+)\"?", doc)
        name_match = re.search(
            r"(?m)^metadata:\s*\n(?:\s+\S+:.*\n)*?\s+name:\s*\"?([^\s\"]+)\"?", doc
        )
        if kind_match and name_match:
            indexed[(kind_match.group(1), name_match.group(1))] = doc
    return indexed


def _flavor_quota_block(flavor_name: str, resources: dict[str, str]) -> str:
    """Builds the exact rendered ClusterQueue flavor block with sorted resource-quota pairs."""
    lines = [f"    - name: {flavor_name}", "      resources:"]
    for resource_name in sorted(resources):
        lines.append(f'      - name: "{resource_name}"')
        lines.append(f'        nominalQuota: "{resources[resource_name]}"')
    return "\n".join(lines)


class QueuesMultikueueConfigTest(unittest.TestCase):
    """Covers CPU, GPU, and TPU queue flavor mirroring and MultiKueue rendering."""

    @classmethod
    def setUpClass(cls) -> None:
        require_helm()

    def test_default_queues_and_no_multikueue_resources(self) -> None:
        """Default values render CPU, GPU, and TPU queues with no MultiKueue dispatch."""
        for queue_name, template in QUEUE_TEMPLATES.items():
            with self.subTest(queue=queue_name):
                docs = _docs_by_kind_and_name(render_template(template, {}))
                self.assertIn(("ResourceFlavor", f"{queue_name}-flavor"), docs)
                self.assertIn(("ClusterQueue", f"{queue_name}-cluster-queue"), docs)
                self.assertIn(("Namespace", f"{queue_name}-queue"), docs)
                self.assertIn(("LocalQueue", f"{queue_name}-queue"), docs)
                if queue_name in ("cpu", "gpu"):
                    self.assertIn(("LimitRange", f"{queue_name}-queue-defaults"), docs)
                else:
                    self.assertNotIn(("LimitRange", f"{queue_name}-queue-defaults"), docs)
                cq = docs[("ClusterQueue", f"{queue_name}-cluster-queue")]
                self.assertIn("withinClusterQueue: Never", cq)
                self.assertNotIn("admissionChecksStrategy:", cq)

        tpu_docs = _docs_by_kind_and_name(render_template(TPU_QUEUE_TEMPLATE, {}))
        tpu_rf = tpu_docs[("ResourceFlavor", "tpu-flavor")]
        self.assertIn("nodeLabels: {}", tpu_rf)
        self.assertIn("key: google.com/tpu", tpu_rf)
        self.assertIn("effect: NoSchedule", tpu_rf)

        multikueue_manifest = render_template(MULTIKUEUE_TEMPLATE, {})
        self.assertEqual(_split_yaml_docs(multikueue_manifest), [])

    def test_tpu_disabled_omits_tpu_queue_and_tpu_multikueue(self) -> None:
        """Setting queues.tpu.enabled=false omits TPU queue and TPU MultiKueue only."""
        shared_worker = {
            "name": "worker-shared",
            "project": "proj-a",
            "location": "us-central1",
            "cluster_name": "gke-shared",
            "credentials_secret": "worker-shared-kubeconfig",
        }
        tpu_only_worker = {
            "name": "worker-tpu-only",
            "project": "proj-b",
            "location": "us-west4",
            "cluster_name": "gke-tpu",
            "credentials_secret": "worker-tpu-kubeconfig",
        }
        tpu_manifest = render_template(TPU_QUEUE_TEMPLATE, {"queues.tpu.enabled": "false"})
        self.assertEqual(_split_yaml_docs(tpu_manifest), [])

        # Setting enabled=false on gpu must NOT suppress multikueue-gpu because gpu-queue.yaml
        # always renders gpu-cluster-queue referencing multikueue-gpu.
        mk_manifest = render_template(
            MULTIKUEUE_TEMPLATE,
            {"queues.tpu.enabled": "false", "queues.gpu.enabled": "false"},
            json_values={
                "queues.gpu.multikueue.clusters": [shared_worker],
                "queues.tpu.multikueue.clusters": [shared_worker, tpu_only_worker],
            },
        )
        mk_docs = _docs_by_kind_and_name(mk_manifest)
        self.assertIn(("MultiKueueCluster", "worker-shared"), mk_docs)
        self.assertIn(("MultiKueueConfig", "gpu-workers"), mk_docs)
        self.assertIn(("AdmissionCheck", "multikueue-gpu"), mk_docs)
        self.assertNotIn(("MultiKueueCluster", "worker-tpu-only"), mk_docs)
        self.assertNotIn(("MultiKueueConfig", "tpu-workers"), mk_docs)
        self.assertNotIn(("AdmissionCheck", "multikueue-tpu"), mk_docs)

    def test_mirrored_tpu_flavors_labels_tolerations_and_preemption(self) -> None:
        """Custom TPU flavors mirror accelerator/topology labels, quotas, and tolerations."""
        v6e_resources = {"google.com/tpu": "32", "cpu": "1000", "memory": "4000Gi"}
        v5p_resources = {"google.com/tpu": "16", "cpu": "500", "memory": "2000Gi"}
        v5e_resources = {"google.com/tpu": "8", "cpu": "250", "memory": "1000Gi"}
        flavors = [
            {
                "name": "tpu-v6e-2x4",
                "nodeLabels": {
                    "cloud.google.com/gke-tpu-accelerator": "tpu-v6e-slice",
                    "cloud.google.com/gke-tpu-topology": "2x4",
                },
                "resources": v6e_resources,
            },
            {
                "name": "tpu-v5p-custom-toleration",
                "nodeLabels": {
                    "cloud.google.com/gke-tpu-accelerator": "tpu-v5p-slice",
                    "cloud.google.com/gke-tpu-topology": "2x2x2",
                },
                "tolerations": [
                    {
                        "key": "dedicated",
                        "operator": "Equal",
                        "value": "tpu-pool",
                        "effect": "NoSchedule",
                    }
                ],
                "resources": v5p_resources,
            },
            {
                "name": "tpu-no-tolerations",
                "nodeLabels": {"cloud.google.com/gke-tpu-accelerator": "tpu-v5-lite-podslice"},
                "tolerations": [],
                "resources": v5e_resources,
            },
        ]
        manifest = render_template(
            TPU_QUEUE_TEMPLATE,
            {"queues.tpu.preemption.withinClusterQueue": "LowerPriority"},
            json_values={"queues.tpu.flavors": flavors},
        )
        docs = _docs_by_kind_and_name(manifest)

        # Flavor omitting tolerations inherits the standard GKE TPU toleration.
        v6e_rf = docs[("ResourceFlavor", "tpu-v6e-2x4")]
        self.assertIn("cloud.google.com/gke-tpu-accelerator: tpu-v6e-slice", v6e_rf)
        self.assertIn("cloud.google.com/gke-tpu-topology: 2x4", v6e_rf)
        self.assertIn('key: "google.com/tpu"', v6e_rf)
        self.assertIn('effect: "NoSchedule"', v6e_rf)

        # Flavor specifying explicit tolerations overrides the default.
        v5p_rf = docs[("ResourceFlavor", "tpu-v5p-custom-toleration")]
        self.assertIn("cloud.google.com/gke-tpu-accelerator: tpu-v5p-slice", v5p_rf)
        self.assertIn("cloud.google.com/gke-tpu-topology: 2x2x2", v5p_rf)
        self.assertIn("key: dedicated", v5p_rf)
        self.assertNotIn("google.com/tpu", v5p_rf)

        # Flavor specifying empty tolerations omits the tolerations block.
        no_tol_rf = docs[("ResourceFlavor", "tpu-no-tolerations")]
        self.assertNotIn("tolerations:", no_tol_rf)

        cq = docs[("ClusterQueue", "tpu-cluster-queue")]
        self.assertIn("withinClusterQueue: LowerPriority", cq)
        self.assertIn('coveredResources: ["cpu","google.com/tpu","memory"]', cq)
        self.assertIn(_flavor_quota_block("tpu-v6e-2x4", v6e_resources), cq)
        self.assertIn(_flavor_quota_block("tpu-v5p-custom-toleration", v5p_resources), cq)
        self.assertIn(_flavor_quota_block("tpu-no-tolerations", v5e_resources), cq)
        self.assertNotIn(("LimitRange", "tpu-queue-defaults"), docs)

    def test_mirrored_cpu_and_gpu_flavors_with_labels_and_quotas(self) -> None:
        """Mirrored CPU and GPU ResourceFlavors render nodeLabels and paired resource quotas."""
        gpu_resources = {"nvidia.com/gpu": "64", "cpu": "1024", "memory": "8192Gi"}
        gpu_flavors = [
            {
                "name": "h100-80gb",
                "nodeLabels": {"cloud.google.com/gke-accelerator": "nvidia-h100-80gb"},
                "resources": gpu_resources,
            }
        ]
        cpu_resources = {"cpu": "256", "memory": "1024Gi"}
        cpu_flavors = [
            {
                "name": "c3-standard",
                "nodeLabels": {"cloud.google.com/machine-family": "c3"},
                "resources": cpu_resources,
            }
        ]
        gpu_docs = _docs_by_kind_and_name(
            render_template(GPU_QUEUE_TEMPLATE, {}, json_values={"queues.gpu.flavors": gpu_flavors})
        )
        gpu_rf = gpu_docs[("ResourceFlavor", "h100-80gb")]
        self.assertIn("cloud.google.com/gke-accelerator: nvidia-h100-80gb", gpu_rf)
        self.assertIn(
            _flavor_quota_block("h100-80gb", gpu_resources),
            gpu_docs[("ClusterQueue", "gpu-cluster-queue")],
        )

        cpu_docs = _docs_by_kind_and_name(
            render_template(CPU_QUEUE_TEMPLATE, {}, json_values={"queues.cpu.flavors": cpu_flavors})
        )
        cpu_rf = cpu_docs[("ResourceFlavor", "c3-standard")]
        self.assertIn("cloud.google.com/machine-family: c3", cpu_rf)
        self.assertIn(
            _flavor_quota_block("c3-standard", cpu_resources),
            cpu_docs[("ClusterQueue", "cpu-cluster-queue")],
        )

    def test_null_optional_subtrees_render_without_nil_pointer_errors(self) -> None:
        """Omitting optional preemption/multikueue blocks via null renders safely with defaults."""
        tpu_manifest = render_template(
            TPU_QUEUE_TEMPLATE,
            {},
            json_values={
                "queues.tpu.preemption": None,
                "queues.tpu.multikueue": None,
            },
        )
        tpu_docs = _docs_by_kind_and_name(tpu_manifest)
        cq = tpu_docs[("ClusterQueue", "tpu-cluster-queue")]
        self.assertIn("withinClusterQueue: Never", cq)
        self.assertNotIn("admissionChecksStrategy:", cq)

        mk_manifest = render_template(
            MULTIKUEUE_TEMPLATE,
            {},
            json_values={"queues.tpu.multikueue": None},
        )
        self.assertEqual(_split_yaml_docs(mk_manifest), [])

    def test_multikueue_dispatch_and_cluster_deduplication_across_all_queues(self) -> None:
        """MultiKueue renders per-queue checks across cpu/gpu/tpu and deduplicates workers."""
        worker_a = {
            "name": "worker-a",
            "project": "proj-a",
            "location": "us-central1",
            "cluster_name": "gke-worker-a",
            "credentials_secret": "worker-a-kubeconfig",
        }
        worker_tpu = {
            "name": "worker-tpu",
            "project": "proj-b",
            "location": "us-east5",
            "cluster_name": "gke-worker-tpu",
            "credentials_secret": "worker-tpu-kubeconfig",
        }
        json_values = {
            "queues.cpu.multikueue.clusters": [worker_a],
            "queues.gpu.multikueue.clusters": [worker_a],
            "queues.tpu.multikueue.clusters": [worker_a, worker_tpu],
        }

        for queue_name, template in QUEUE_TEMPLATES.items():
            with self.subTest(queue=queue_name):
                docs = _docs_by_kind_and_name(
                    render_template(template, {}, json_values=json_values)
                )
                cq = docs[("ClusterQueue", f"{queue_name}-cluster-queue")]
                self.assertIn(f"- name: multikueue-{queue_name}", cq)

        mk_manifest = render_template(MULTIKUEUE_TEMPLATE, {}, json_values=json_values)
        mk_docs = _docs_by_kind_and_name(mk_manifest)

        # worker-a is referenced by all three queues, yet rendered exactly once.
        worker_a_occurrences = re.findall(r"(?m)^  name:\s*worker-a$", mk_manifest)
        self.assertEqual(len(worker_a_occurrences), 1)
        self.assertIn(("MultiKueueCluster", "worker-a"), mk_docs)
        self.assertIn(("MultiKueueCluster", "worker-tpu"), mk_docs)
        tpu_cluster = mk_docs[("MultiKueueCluster", "worker-tpu")]
        self.assertIn('xmc.google.com/project: "proj-b"', tpu_cluster)
        self.assertIn('xmc.google.com/location: "us-east5"', tpu_cluster)
        self.assertIn('xmc.google.com/cluster-name: "gke-worker-tpu"', tpu_cluster)
        self.assertIn('location: "worker-tpu-kubeconfig"', tpu_cluster)

        for queue_name in ("cpu", "gpu", "tpu"):
            with self.subTest(multikueue_queue=queue_name):
                self.assertIn(("MultiKueueConfig", f"{queue_name}-workers"), mk_docs)
                ac = mk_docs[("AdmissionCheck", f"multikueue-{queue_name}")]
                self.assertIn(f"name: {queue_name}-workers", ac)

        tpu_config = mk_docs[("MultiKueueConfig", "tpu-workers")]
        self.assertIn('- "worker-a"', tpu_config)
        self.assertIn('- "worker-tpu"', tpu_config)

    def test_rejects_empty_or_mismatched_flavor_resources(self) -> None:
        """Every queue template fails when a flavor omits resources or mismatches covered keys."""
        for queue_name, template in QUEUE_TEMPLATES.items():
            with self.subTest(case="empty_resources", queue=queue_name):
                with self.assertRaises(RuntimeError) as raised:
                    render_template(
                        template,
                        {},
                        json_values={f"queues.{queue_name}.flavors": [{"name": "empty-flavor"}]},
                    )
                self.assertIn("declares no resources", str(raised.exception))

            with self.subTest(case="mismatched_resources", queue=queue_name):
                with self.assertRaises(RuntimeError) as raised:
                    render_template(
                        template,
                        {},
                        json_values={
                            f"queues.{queue_name}.flavors": [
                                {"name": "flavor-a", "resources": {"cpu": "10", "memory": "20Gi"}},
                                {"name": "flavor-b", "resources": {"cpu": "10"}},
                            ]
                        },
                    )
                self.assertIn("but the queue covers", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
