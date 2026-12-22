# MultiKueue Worker Cluster Bootstrap

This directory contains manifests and helpers for bootstrapping MultiKueue worker clusters for XManager on Cloud (XMC).

## Mirrored Worker Queue Topology (`manifests/worker-topology/`)

When XMC dispatches a `JobSet` via MultiKueue, Kueue mirrors the workload into the **same namespace** (`cpu-queue`, `gpu-queue`, or `tpu-queue`) and targets the **same `LocalQueue` name** on the worker cluster. Those namespaces, `LocalQueue`s, backing `ClusterQueue`s, `ResourceFlavor`s, and `WorkloadPriorityClass`es must exist on each worker cluster before workloads are dispatched.

### Prerequisites on the Worker Cluster

- Kueue (`v0.18.2` / `kueue.x-k8s.io/v1beta2`) installed and running.
- JobSet (`v0.12.0` / `jobset.x-k8s.io`) installed and running.

### Bootstrap Commands

Apply the full mirrored topology (`cpu-queue`, `gpu-queue`, and `tpu-queue`) and XMC's `WorkloadPriorityClass`es to your worker cluster context:

```bash
kubectl apply -k deploy/addons/multikueue/manifests/worker-topology
kubectl apply -f deploy/helm/templates/wpc
```

Or apply only the queues supported by a specialized worker cluster (for example, CPU-only):

```bash
kubectl apply -f deploy/addons/multikueue/manifests/worker-topology/cpu-queue.yaml
kubectl apply -f deploy/helm/templates/wpc
```

> [!NOTE]
> The worker `ClusterQueue`s in `manifests/worker-topology/` omit `admissionChecksStrategy` so workloads are admitted and executed locally on the worker cluster, and use default oversized `nominalQuota` values (`100000000` / `100000000Gi`). Adjust `nominalQuota`, `nodeLabels`, or `LimitRange` bounds as needed for your cluster capacity.

## Nightly In-Cluster k3s Worker (`setup_multikueue.sh`)

[`setup_multikueue.sh`](setup_multikueue.sh), [`manifests/multikueue-worker.yaml`](manifests/multikueue-worker.yaml), [`manifests/management-multikueue.yaml`](manifests/management-multikueue.yaml), and [`manifests/worker-queues.yaml`](manifests/worker-queues.yaml) are used by CI/nightly verification to stand up an in-cluster k3s MultiKueue worker using the test-specific `multikueue-cpu-queue` namespace.
