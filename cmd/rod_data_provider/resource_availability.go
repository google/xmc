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
	"cmp"
	"context"
	"maps"
	"slices"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	corev1 "k8s.io/api/core/v1"
	rodpb "xmanager_cloud/api/protos/rod"
	"xmanager_cloud/cmd/rod_data_provider/reconciler"
	"xmanager_cloud/internal/kubernetes/common/constants"
)

const gpuResourceName = corev1.ResourceName(constants.NvidiaGPUResourceName)

type availabilityKey struct {
	acceleratorType string
	zone            string
	reservation     string
}

// GetResourceAvailability aggregates physical GPU availability from the cache.
func (s *server) GetResourceAvailability(ctx context.Context, req *rodpb.GetResourceAvailabilityRequest) (*rodpb.GetResourceAvailabilityResponse, error) {
	if err := ctx.Err(); err != nil {
		return nil, status.FromContextError(err).Err()
	}
	if req == nil {
		return nil, status.Error(codes.InvalidArgument, "request cannot be nil")
	}
	if s.physCache == nil || s.physCache.Nodes == nil || s.physCache.Pods == nil {
		return nil, status.Error(codes.Unavailable, "physical inventory cache is uninitialized")
	}

	nodes := s.physCache.Nodes.List()
	pods := s.physCache.Pods.List()

	agg := make(map[availabilityKey]*rodpb.AcceleratorSummary)
	nodeSummary := make(map[string]*rodpb.AcceleratorSummary, len(nodes))
	processNodes(nodes, agg, nodeSummary)
	processPods(pods, nodeSummary)

	summaries := slices.SortedFunc(maps.Values(agg), func(a, b *rodpb.AcceleratorSummary) int {
		return cmp.Or(
			cmp.Compare(a.AcceleratorType, b.AcceleratorType),
			cmp.Compare(a.Zone, b.Zone),
			cmp.Compare(a.Reservation, b.Reservation),
		)
	})
	return &rodpb.GetResourceAvailabilityResponse{Summaries: summaries}, nil
}

func nodeAvailabilityKey(node *corev1.Node) availabilityKey {
	accelType := node.Labels["cloud.google.com/gke-accelerator"]
	if accelType == "" {
		accelType = "unknown"
	}
	return availabilityKey{
		acceleratorType: accelType,
		zone:            node.Labels["topology.kubernetes.io/zone"],
		reservation:     node.Labels["cloud.google.com/reservation-name"],
	}
}

func isNodeActive(node *corev1.Node) bool {
	if node.Spec.Unschedulable {
		return false
	}
	for _, cond := range node.Status.Conditions {
		if cond.Type == corev1.NodeReady && cond.Status == corev1.ConditionTrue {
			return true
		}
	}
	return false
}

// processNodes groups GPU nodes into summaries and records each node's summary by node name.
func processNodes(nodes []*corev1.Node, agg map[availabilityKey]*rodpb.AcceleratorSummary, nodeSummary map[string]*rodpb.AcceleratorSummary) {
	for _, node := range nodes {
		qty := node.Status.Capacity[gpuResourceName]
		if qty.Sign() <= 0 {
			continue
		}
		gpuCount := int32(qty.Value())

		key := nodeAvailabilityKey(node)
		summary, exists := agg[key]
		if !exists {
			summary = &rodpb.AcceleratorSummary{
				AcceleratorType: key.acceleratorType,
				Zone:            key.zone,
				Reservation:     key.reservation,
			}
			agg[key] = summary
		}
		nodeSummary[node.Name] = summary

		summary.TotalNodes++
		summary.TotalAccelerators += gpuCount
		if isNodeActive(node) {
			summary.ActiveNodes++
			summary.ActiveAccelerators += gpuCount
		}
	}
}

// processPods adds each cached pod's GPU request to the summary of the node it runs on.
func processPods(pods []*corev1.Pod, nodeSummary map[string]*rodpb.AcceleratorSummary) {
	for _, pod := range pods {
		if summary, ok := nodeSummary[pod.Spec.NodeName]; ok {
			summary.AllocatedAccelerators += int32(reconciler.PodRequestedGPUs(pod))
		}
	}
}
