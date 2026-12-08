#!/usr/bin/env bash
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

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
MANIFESTS_DIR="${SCRIPT_DIR}/manifests"
readonly WORKER_CLUSTER_NAME="xmc-nightly-worker-1"
JOBSET_VERSION="${JOBSET_VERSION:-v0.12.0}"
KUEUE_VERSION="${KUEUE_VERSION:-v0.18.2}"
JOBSET_RETENTION_DAYS="${JOBSET_RETENTION_DAYS:-7}"
K3S_KUBECONFIG="/var/lib/rancher/k3s/k3s.yaml"
CONFIGURE_HELPER="${SCRIPT_DIR}/configure_worker_cluster.py"

worker_kubectl() {
  kubectl exec -i -n kueue-system multikueue-worker-0 -- kubectl --kubeconfig="${K3S_KUBECONFIG}" "$@"
}

echo "--> 1. Deploying in-cluster k3s MultiKueue worker StatefulSet..."
kubectl apply -f "${MANIFESTS_DIR}/multikueue-worker.yaml"
kubectl rollout status statefulset/multikueue-worker -n kueue-system --timeout=180s
echo "--> 2. Installing JobSet (${JOBSET_VERSION}) and Kueue (${KUEUE_VERSION}) on k3s worker..."
worker_kubectl apply --server-side \
  -f "https://github.com/kubernetes-sigs/jobset/releases/download/${JOBSET_VERSION}/manifests.yaml" \
  -f "https://github.com/kubernetes-sigs/kueue/releases/download/${KUEUE_VERSION}/manifests.yaml"
worker_kubectl wait --for=condition=Established --timeout=60s \
  crd/jobsets.jobset.x-k8s.io crd/clusterqueues.kueue.x-k8s.io crd/localqueues.kueue.x-k8s.io \
  crd/resourceflavors.kueue.x-k8s.io crd/workloadpriorityclasses.kueue.x-k8s.io
worker_kubectl wait --for=condition=Available deployment/jobset-controller-manager -n jobset-system --timeout=180s
worker_kubectl wait --for=condition=Available deployment/kueue-controller-manager -n kueue-system --timeout=180s
echo "--> 2b. Disabling leader election on single-replica nested controllers..."
updated_jobset_deploy="$(worker_kubectl get deployment jobset-controller-manager -n jobset-system -o json | python3 "${CONFIGURE_HELPER}" patch-jobset-deployment)"
if [[ -n "${updated_jobset_deploy}" ]]; then
  printf '%s\n' "${updated_jobset_deploy}" | worker_kubectl apply -f -
  worker_kubectl rollout status deployment/jobset-controller-manager -n jobset-system --timeout=180s
fi
updated_kueue_cm="$(worker_kubectl get configmap kueue-manager-config -n kueue-system -o json | python3 "${CONFIGURE_HELPER}" patch-kueue-config)"
if [[ -n "${updated_kueue_cm}" ]]; then
  printf '%s\n' "${updated_kueue_cm}" | worker_kubectl apply -f -
  worker_kubectl rollout restart deployment/kueue-controller-manager -n kueue-system
  worker_kubectl rollout status deployment/kueue-controller-manager -n kueue-system --timeout=180s
fi
echo "--> 3. Applying worker WorkloadPriorityClasses and queues on k3s worker..."
worker_manifests="$(kubectl create --dry-run=client -o yaml -f "${REPO_ROOT}/deploy/helm/templates/wpc" -f "${MANIFESTS_DIR}/worker-queues.yaml")"
for attempt in {1..15}; do
  printf '%s\n' "${worker_manifests}" | worker_kubectl apply -f - && break
  [[ "${attempt}" -lt 15 ]] && sleep 2 || exit 1
done
echo "--> 3b. Pruning finished JobSets older than ${JOBSET_RETENTION_DAYS} days in multikueue-cpu-queue..."
if worker_kubectl get namespace multikueue-cpu-queue &>/dev/null; then
  expired_jobsets="$(worker_kubectl get jobsets.jobset.x-k8s.io -n multikueue-cpu-queue -o json | python3 "${CONFIGURE_HELPER}" expired-jobsets --max-age-days "${JOBSET_RETENTION_DAYS}")"
  if [[ -n "${expired_jobsets}" ]]; then
    expired_jobset_names=()
    while IFS= read -r line; do
      [[ -n "${line}" ]] && expired_jobset_names+=("${line}")
    done <<< "${expired_jobsets}"
    if [[ ${#expired_jobset_names[@]} -gt 0 ]]; then
      worker_kubectl delete jobset.jobset.x-k8s.io -n multikueue-cpu-queue --ignore-not-found "${expired_jobset_names[@]}"
    fi
  fi
fi
echo "--> 4. Syncing worker kubeconfig Secret into management cluster..."
worker_kubeconfig="$(kubectl exec -n kueue-system multikueue-worker-0 -- cat "${K3S_KUBECONFIG}" | sed 's|https://127.0.0.1:6443|https://multikueue-worker.kueue-system.svc:6443|g')"
if [[ -z "${worker_kubeconfig}" ]]; then
  echo "Error: failed to read non-empty kubeconfig from multikueue-worker-0:${K3S_KUBECONFIG}" >&2
  exit 1
fi
kubectl -n kueue-system create secret generic multikueue-worker-kubeconfig --dry-run=client -o yaml \
  --from-literal="kubeconfig=${worker_kubeconfig}" | kubectl apply -f -
echo "--> 5. Applying management cluster MultiKueue CRs and waiting for Active status..."
kubectl apply -f "${MANIFESTS_DIR}/management-multikueue.yaml"
if [[ -n "${PROJECT_ID:-}" || -n "${REGION:-}" ]]; then
  kubectl label --overwrite "multikueuecluster/${WORKER_CLUSTER_NAME}" \
    ${PROJECT_ID:+"xmc.google.com/project=${PROJECT_ID}"} \
    ${REGION:+"xmc.google.com/location=${REGION}"}
fi
kubectl wait --for=condition=Active "multikueuecluster/${WORKER_CLUSTER_NAME}" admissioncheck/multikueue-admission-check --timeout=180s
echo "✅ MultiKueue worker and queues are Active and ready."
