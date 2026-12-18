// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package multikueue_dispatcher

import (
	"maps"
	"strings"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	kueuev1beta2 "sigs.k8s.io/kueue/apis/kueue/v1beta2"
)

const (
	// ResourceNvidiaGPU is the Kubernetes extended resource name for NVIDIA GPUs.
	ResourceNvidiaGPU corev1.ResourceName = "nvidia.com/gpu"
	// ResourceGoogleTPU is the Kubernetes extended resource name for Cloud TPUs.
	ResourceGoogleTPU corev1.ResourceName = "google.com/tpu"
	// LabelGKEAccelerator selects or labels a GKE GPU accelerator model.
	LabelGKEAccelerator = "cloud.google.com/gke-accelerator"
	// LabelGKETPUAccelerator selects or labels a GKE TPU accelerator model.
	LabelGKETPUAccelerator = "cloud.google.com/gke-tpu-accelerator"
	// LabelGKETPUPrefix identifies any GKE TPU nodeSelector key.
	LabelGKETPUPrefix = "cloud.google.com/gke-tpu-"
	// AnnotationGCSFuseVolumes enables GKE GCS FUSE sidecar injection when set to "true".
	AnnotationGCSFuseVolumes = "gke-gcsfuse/volumes"
)

// WorkloadKind classifies placement fidelity for a Kueue Workload.
type WorkloadKind string

const (
	// WorkloadKindCPU identifies CPU-only workloads without topology constraints.
	WorkloadKindCPU WorkloadKind = "cpu"
	// WorkloadKindGPU identifies GPU workloads eligible for node-level bin-packing.
	WorkloadKindGPU WorkloadKind = "gpu"
	// WorkloadKindLevel3Only identifies TPU or topology-constrained workloads restricted to quota-level scoring.
	WorkloadKindLevel3Only WorkloadKind = "level3-only"
)

// PodSetDemand holds extracted per-pod and aggregate demand for a single PodSet.
type PodSetDemand struct {
	Name           kueuev1beta2.PodSetReference
	Count          int32
	PerPod         corev1.ResourceList
	Total          corev1.ResourceList
	AcceleratorKey string
	NodeSelector   map[string]string
}

// WorkloadDemand summarizes extracted demand, accelerator key, and kind for a Workload.
type WorkloadDemand struct {
	PodSets        []PodSetDemand
	Total          corev1.ResourceList
	AcceleratorKey string
	Kind           WorkloadKind
}

// ExtractPodTemplateDemand computes per-pod demand for a pending manager Workload pod template,
// applying UseLimitsAsMissingRequests, KEP-753 native sidecars, PodSpec.Overhead, and configured
// GCS FUSE overhead when annotation gke-gcsfuse/volumes == "true".
func ExtractPodTemplateDemand(tmpl corev1.PodTemplateSpec, gcsFuseOverhead corev1.ResourceList) corev1.ResourceList {
	demand := extractPodSpecDemand(&tmpl.Spec)
	if tmpl.Annotations[AnnotationGCSFuseVolumes] == "true" {
		addResources(demand, gcsFuseOverhead)
	}
	return demand
}

// ExtractRunningPodUsage computes resource usage for a worker cluster Pod without adding
// GCS FUSE annotation overhead, since running worker pods already carry any injected sidecar.
func ExtractRunningPodUsage(pod *corev1.Pod) corev1.ResourceList {
	if pod == nil {
		return corev1.ResourceList{}
	}
	return extractPodSpecDemand(&pod.Spec)
}

// ClassifyWorkload classifies wl into WorkloadKindLevel3Only, WorkloadKindGPU, or WorkloadKindCPU.
func ClassifyWorkload(wl *kueuev1beta2.Workload) WorkloadKind {
	return ExtractWorkloadDemand(wl, nil).Kind
}

// ExtractWorkloadDemand extracts per-PodSet and aggregate demand, primary accelerator key, and WorkloadKind.
func ExtractWorkloadDemand(wl *kueuev1beta2.Workload, gcsFuseOverhead corev1.ResourceList) WorkloadDemand {
	out := WorkloadDemand{
		Total:          corev1.ResourceList{},
		AcceleratorKey: "cpu",
		Kind:           WorkloadKindCPU,
	}
	if wl == nil {
		return out
	}
	out.PodSets = make([]PodSetDemand, 0, len(wl.Spec.PodSets))
	for i := range wl.Spec.PodSets {
		ps := &wl.Spec.PodSets[i]
		perPod := ExtractPodTemplateDemand(ps.Template, gcsFuseOverhead)
		total := scaleResources(perPod, ps.Count)
		accKey := ExtractAcceleratorKey(ps.Template.Spec.NodeSelector, perPod)
		out.PodSets = append(out.PodSets, PodSetDemand{
			Name:           ps.Name,
			Count:          ps.Count,
			PerPod:         perPod,
			Total:          total,
			AcceleratorKey: accKey,
			NodeSelector:   maps.Clone(ps.Template.Spec.NodeSelector),
		})
		addResources(out.Total, total)
		if out.AcceleratorKey == "cpu" && accKey != "cpu" {
			out.AcceleratorKey = accKey
		}
		out.Kind = mergeWorkloadKind(out.Kind, classifyPodSet(ps, perPod))
	}
	return out
}

// ExtractAcceleratorKey derives a symmetric accelerator key from nodeSelector/labels and resources.
func ExtractAcceleratorKey(nodeSelector map[string]string, demand corev1.ResourceList) string {
	if v := strings.TrimSpace(nodeSelector[LabelGKEAccelerator]); v != "" {
		return v
	}
	if v := strings.TrimSpace(nodeSelector[LabelGKETPUAccelerator]); v != "" {
		return v
	}
	if hasPositiveResource(demand, ResourceGoogleTPU) {
		return string(ResourceGoogleTPU)
	}
	if hasPositiveResource(demand, ResourceNvidiaGPU) {
		return string(ResourceNvidiaGPU)
	}
	return "cpu"
}

func extractPodSpecDemand(spec *corev1.PodSpec) corev1.ResourceList {
	sidecars := corev1.ResourceList{}
	initPeak := corev1.ResourceList{}
	for i := range spec.InitContainers {
		c := &spec.InitContainers[i]
		req := containerEffectiveRequests(c.Resources)
		if c.RestartPolicy != nil && *c.RestartPolicy == corev1.ContainerRestartPolicyAlways {
			addResources(sidecars, req)
			continue
		}
		step := corev1.ResourceList{}
		addResources(step, sidecars)
		addResources(step, req)
		maxResources(initPeak, step)
	}
	steady := corev1.ResourceList{}
	addResources(steady, sidecars)
	for i := range spec.Containers {
		addResources(steady, containerEffectiveRequests(spec.Containers[i].Resources))
	}
	maxResources(steady, initPeak)
	addResources(steady, spec.Overhead)
	return steady
}

func containerEffectiveRequests(res corev1.ResourceRequirements) corev1.ResourceList {
	out := make(corev1.ResourceList, len(res.Requests)+len(res.Limits))
	for k, q := range res.Limits {
		out[k] = q.DeepCopy()
	}
	for k, q := range res.Requests {
		out[k] = q.DeepCopy()
	}
	return out
}

func classifyPodSet(ps *kueuev1beta2.PodSet, perPod corev1.ResourceList) WorkloadKind {
	if ps.TopologyRequest != nil ||
		hasPositiveResource(perPod, ResourceGoogleTPU) ||
		hasTPUNodeSelector(ps.Template.Spec.NodeSelector) {
		return WorkloadKindLevel3Only
	}
	if hasPositiveResource(perPod, ResourceNvidiaGPU) {
		return WorkloadKindGPU
	}
	return WorkloadKindCPU
}

func mergeWorkloadKind(current, next WorkloadKind) WorkloadKind {
	if current == WorkloadKindLevel3Only || next == WorkloadKindLevel3Only {
		return WorkloadKindLevel3Only
	}
	if current == WorkloadKindGPU || next == WorkloadKindGPU {
		return WorkloadKindGPU
	}
	return WorkloadKindCPU
}

func hasPositiveResource(res corev1.ResourceList, name corev1.ResourceName) bool {
	q, ok := res[name]
	return ok && q.Sign() > 0
}

func hasTPUNodeSelector(selector map[string]string) bool {
	for k := range selector {
		if strings.HasPrefix(k, LabelGKETPUPrefix) {
			return true
		}
	}
	return false
}

func addResources(dst, src corev1.ResourceList) {
	for k, q := range src {
		if cur, ok := dst[k]; ok {
			sum := cur.DeepCopy()
			sum.Add(q)
			dst[k] = sum
			continue
		}
		dst[k] = q.DeepCopy()
	}
}

func maxResources(dst, src corev1.ResourceList) {
	for k, q := range src {
		if cur, ok := dst[k]; !ok || q.Cmp(cur) > 0 {
			dst[k] = q.DeepCopy()
		}
	}
}

func scaleResources(perPod corev1.ResourceList, count int32) corev1.ResourceList {
	out := make(corev1.ResourceList, len(perPod))
	if count <= 0 {
		return out
	}
	for k, q := range perPod {
		total := resource.Quantity{Format: q.Format}
		chunk := q.DeepCopy()
		for n := count; n > 0; n >>= 1 {
			if n&1 == 1 {
				total.Add(chunk)
			}
			if n > 1 {
				chunk.Add(chunk)
			}
		}
		out[k] = total
	}
	return out
}
