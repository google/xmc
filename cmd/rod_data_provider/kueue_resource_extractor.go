// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//	http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package main

import (
	"strings"

	"k8s.io/apimachinery/pkg/api/resource"
	kueuev1beta1 "sigs.k8s.io/kueue/apis/kueue/v1beta1"
	"xmanager_cloud/internal/common/resourceaccumulator"
)

const (
	// acceleratorTypeAnnotation names the accelerator model of a ResourceFlavor that cannot carry it
	// in spec.nodeLabels. GKE 1.37+ rejects Pods that combine cloud.google.com/compute-class with
	// cloud.google.com/gke-accelerator, and Kueue adds a flavor's nodeLabels to the Pods it admits,
	// so a ComputeClass-backed flavor has to leave the accelerator label out. An annotation is
	// metadata only: Kueue never copies it to Pods.
	acceleratorTypeAnnotation = "xmc.google.com/accelerator-type"
	// computeClassLabelKey is the node label that selects a GKE ComputeClass.
	computeClassLabelKey = "cloud.google.com/compute-class"
)

var acceleratorLabelKeys = []string{
	"cloud.google.com/gke-accelerator",
	"cloud.google.com/gke-gpu-type",
	"cloud.google.com/gke-tpu-accelerator",
	"kueue.x-k8s.io/gpack-gpu",
	"gpu.nvidia.com/class",
}

// computeClassAccelerators maps the suffix of a ComputeClass name to the canonical GKE GPU
// accelerator name of the nodes that class provisions. The first matching suffix wins, so a suffix
// that ends with another entry's suffix (for example "-super-h100" and "-h100") must be listed
// before that entry.
var computeClassAccelerators = []struct{ suffix, accelerator string }{
	{"-l4", "nvidia-l4"},
	{"-h100-mega", "nvidia-h100-mega-80gb"},
	{"-h100", "nvidia-h100-80gb"},
	{"-h200", "nvidia-h200-141gb"},
	{"-b200", "nvidia-b200"},
	{"-a100-80gb", "nvidia-a100-80gb"},
	{"-a100", "nvidia-tesla-a100"},
	{"-rtx-pro-6000", "nvidia-rtx-pro-6000"},
}

// resolveResourceType resolves generic resource names like "nvidia.com/gpu" to compound accelerator names
// (e.g. "nvidia.com/gpu: nvidia-tesla-h100") using the accelerator the ResourceFlavor declares, or
// the flavor name when it names a specific accelerator.
// Non-accelerator resources (like "cpu" or "memory") remain unchanged.
func resolveResourceType(resourceName, flavorName string, rfMap map[string]*kueuev1beta1.ResourceFlavor) string {
	if !resourceaccumulator.IsAcceleratorResource(resourceName) {
		return resourceName
	}
	if acc := flavorAccelerator(rfMap[flavorName]); acc != "" {
		return resourceaccumulator.FormatCompoundAccelerator(resourceName, acc)
	}
	if resourceaccumulator.IsSpecificAcceleratorName(flavorName) {
		return resourceaccumulator.FormatCompoundAccelerator(resourceName, flavorName)
	}
	return resourceName
}

// flavorAccelerator returns the accelerator model a ResourceFlavor declares, or "" when it declares
// none. An accelerator node label wins because it is what Pods are scheduled by; the
// acceleratorTypeAnnotation and then the ComputeClass name cover flavors that cannot carry one.
func flavorAccelerator(rf *kueuev1beta1.ResourceFlavor) string {
	if rf == nil {
		return ""
	}
	for _, labelKey := range acceleratorLabelKeys {
		if acc := rf.Spec.NodeLabels[labelKey]; acc != "" {
			return acc
		}
	}
	if acc := strings.TrimSpace(rf.Annotations[acceleratorTypeAnnotation]); acc != "" {
		return acc
	}
	return computeClassAccelerator(rf.Spec.NodeLabels[computeClassLabelKey])
}

// computeClassAccelerator infers the GKE GPU accelerator name from a ComputeClass name, or returns
// "" when the name has none of the known suffixes.
func computeClassAccelerator(computeClass string) string {
	for _, known := range computeClassAccelerators {
		if strings.HasSuffix(computeClass, known.suffix) {
			return known.accelerator
		}
	}
	return ""
}

// extractTotalResourceUsageByResourceType calculates total used capacity per resource type across all flavors in ClusterQueueStatus.
// Kueue tracks admitted quota in FlavorsReservation (with fallback to FlavorsUsage for older Kueue versions).
// Specific accelerator types (e.g. "nvidia-tesla-h100") are resolved using the provided ResourceFlavor map.
func extractTotalResourceUsageByResourceType(status kueuev1beta1.ClusterQueueStatus, rfMap map[string]*kueuev1beta1.ResourceFlavor) map[string]float64 {
	totalUsageByResourceType := make(map[string]float64)

	flavorSource := status.FlavorsReservation
	if len(flavorSource) == 0 {
		flavorSource = status.FlavorsUsage
	}

	for _, flavorStatus := range flavorSource {
		flavorName := string(flavorStatus.Name)
		for _, resourceUsage := range flavorStatus.Resources {
			rawResourceType := string(resourceUsage.Name)
			resolvedType := resolveResourceType(rawResourceType, flavorName, rfMap)
			usedQty := parseK8sResourceQuantity(rawResourceType, resourceUsage.Total)
			totalUsageByResourceType[resolvedType] += usedQty
		}
	}

	return totalUsageByResourceType
}

// parseK8sResourceQuantity normalizes a resource.Quantity into a float64 value.
// Memory and storage quantities are normalized to GiB, while CPU, GPU, and count quantities are normalized to Cores/Units.
func parseK8sResourceQuantity(resourceType string, q resource.Quantity) float64 {
	return resourceaccumulator.NormalizeUnits(resourceType, q.AsApproximateFloat64())
}
