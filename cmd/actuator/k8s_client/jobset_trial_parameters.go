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

package k8sclient

import (
	"fmt"
	"maps"
	"slices"

	structpb "google.golang.org/protobuf/types/known/structpb"
	corev1 "k8s.io/api/core/v1"
	jobsetv1alpha2 "sigs.k8s.io/jobset/api/jobset/v1alpha2"

	esspb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/studytrial/placeholder"
)

// renderTrialParameters passes the parameters of a study trial work unit to its containers. The
// stored work unit keeps the trial template, so this runs on every JobSet build. When any
// container argument has a placeholder, every `${trial.<id>}` in every container's arguments is
// substituted. Otherwise a single-job JobSet gets `--<id>=<value>` appended to its primary
// container for every parameter, sorted by ID. A multi-job JobSet without placeholders is
// rejected at study creation, so it is an error here. Work units without parameters are unchanged.
func renderTrialParameters(workUnit *esspb.WorkUnit, replicatedJobs []jobsetv1alpha2.ReplicatedJob) error {
	params := workUnit.GetParameters()
	if params == nil {
		return nil
	}
	if replicatedJobsHavePlaceholders(replicatedJobs) {
		return substituteTrialParameters(replicatedJobs, params)
	}
	if len(replicatedJobs) != 1 {
		return fmt.Errorf("trial work unit with %d jobs has no ${trial.<id>} placeholders to place its parameters", len(replicatedJobs))
	}
	return appendTrialFlags(&replicatedJobs[0].Template.Spec.Template.Spec.Containers[0], params.GetFields())
}

// replicatedJobsHavePlaceholders reports whether any container argument has a placeholder.
func replicatedJobsHavePlaceholders(replicatedJobs []jobsetv1alpha2.ReplicatedJob) bool {
	for i := range replicatedJobs {
		for _, c := range podContainers(&replicatedJobs[i]) {
			if slices.ContainsFunc(c.Args, placeholder.Contains) {
				return true
			}
		}
	}
	return false
}

// substituteTrialParameters replaces the placeholders in the arguments of every container in place.
func substituteTrialParameters(replicatedJobs []jobsetv1alpha2.ReplicatedJob, params *structpb.Struct) error {
	for i := range replicatedJobs {
		for _, c := range podContainers(&replicatedJobs[i]) {
			for j, arg := range c.Args {
				rendered, err := placeholder.Substitute(arg, params)
				if err != nil {
					return fmt.Errorf("container %q argument %d: %w", c.Name, j, err)
				}
				c.Args[j] = rendered
			}
		}
	}
	return nil
}

// appendTrialFlags appends `--<id>=<value>` to the arguments of c for every parameter, sorted by ID.
func appendTrialFlags(c *corev1.Container, fields map[string]*structpb.Value) error {
	for _, id := range slices.Sorted(maps.Keys(fields)) {
		value, err := placeholder.FormatValue(fields[id])
		if err != nil {
			return fmt.Errorf("trial parameter %q: %w", id, err)
		}
		c.Args = append(c.Args, fmt.Sprintf("--%s=%s", id, value))
	}
	return nil
}

// podContainers returns pointers to the init and regular containers of the pod template of rj, so
// callers can edit them in place.
func podContainers(rj *jobsetv1alpha2.ReplicatedJob) []*corev1.Container {
	spec := &rj.Template.Spec.Template.Spec
	containers := make([]*corev1.Container, 0, len(spec.InitContainers)+len(spec.Containers))
	for i := range spec.InitContainers {
		containers = append(containers, &spec.InitContainers[i])
	}
	for i := range spec.Containers {
		containers = append(containers, &spec.Containers[i])
	}
	return containers
}
