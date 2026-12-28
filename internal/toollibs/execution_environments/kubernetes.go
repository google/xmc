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
package executionenvironments

import (
	"context"
	"errors"
	"fmt"
	"slices"

	jobsetv1alpha2 "sigs.k8s.io/jobset/api/jobset/v1alpha2"
	epb "xmanager_cloud/api/protos/experiment"
)

const (
	kubernetesName        = "kubernetes"
	kubernetesDescription = "Cloud-agnostic Kubernetes execution environment for CPU and GPU workloads without GKE-specific node selectors, GCS FUSE annotations, or GCP Console links."
)

// Kubernetes is a cloud-agnostic execution environment for standard Kubernetes clusters
// (such as AWS EKS, Azure AKS, or vanilla Kubernetes) using Kueue ResourceFlavors for GPU placement.
type Kubernetes struct{}

// Name returns the name of the execution environment.
func (k *Kubernetes) Name() string {
	return kubernetesName
}

// Description returns a description of the execution environment.
func (k *Kubernetes) Description() string {
	return kubernetesDescription
}

// IsCompatibleWithWorkUnit verifies that the work unit does not request GKE-only features
// such as TPU resources or GCS FUSE volumes (gcsfuse.csi.storage.gke.io).
func (k *Kubernetes) IsCompatibleWithWorkUnit(workUnit *epb.WorkUnit) (bool, string) {
	if workUnit == nil || workUnit.GetExecutable().GetJobset() == nil {
		return true, ""
	}
	for _, job := range workUnit.GetExecutable().GetJobset().GetJobs() {
		if jobUsesTPU(job) {
			return false, fmt.Sprintf("job %q requests TPU resources, which require the %q execution environment", job.GetName(), "gke")
		}
		if gcsVol := findGCSVolume(job); gcsVol != nil {
			return false, fmt.Sprintf("job %q requests GCS FUSE volume %q (gcsfuse.csi.storage.gke.io), which requires the %q execution environment", job.GetName(), gcsVol.GetName(), "gke")
		}
	}
	return true, ""
}

// InjectOnJobSetCreation annotates CPU and GPU resource requirements and multi-node JobSet
// networking without injecting GKE-specific node selectors or GCS FUSE annotations.
func (k *Kubernetes) InjectOnJobSetCreation(_ context.Context, workUnit *epb.WorkUnit, jobSet *jobsetv1alpha2.JobSet) (*jobsetv1alpha2.JobSet, error) {
	if ok, reason := k.IsCompatibleWithWorkUnit(workUnit); !ok {
		return nil, errors.New(reason)
	}
	return injectJobSet(workUnit, jobSet, injectKubernetesJob)
}

// InjectOnExperimentCreation returns the experiment unchanged without GCP Console URLs.
func (k *Kubernetes) InjectOnExperimentCreation(_ context.Context, _ epb.ExperimentStateServiceServer, experiment *epb.Experiment) (*epb.Experiment, error) {
	return experiment, nil
}

// InjectOnWorkUnitCreation returns the work unit unchanged without GCP Console URLs.
func (k *Kubernetes) InjectOnWorkUnitCreation(_ context.Context, _ epb.ExperimentStateServiceServer, workUnit *epb.WorkUnit) (*epb.WorkUnit, error) {
	return workUnit, nil
}

func injectKubernetesJob(jobSet *jobsetv1alpha2.JobSet, replicatedJob *jobsetv1alpha2.ReplicatedJob, job *epb.KubernetesJob) error {
	if job.GetSpec().GetResources().GetGpuResources() != nil {
		configureGPUReplicatedJob(jobSet, replicatedJob)
	}
	return nil
}

func jobUsesTPU(job *epb.KubernetesJob) bool {
	if job.GetSpec().GetResources().GetTpuResources() != nil {
		return true
	}
	hasTPU := func(spec *epb.ExecutableSpec) bool {
		return spec.GetResources().GetTpuResources() != nil
	}
	return slices.ContainsFunc(job.GetInitContainers(), hasTPU) ||
		slices.ContainsFunc(job.GetSidecars(), hasTPU)
}

func findGCSVolume(job *epb.KubernetesJob) *epb.Volume {
	for _, v := range job.GetVolumes() {
		if v.GetGcs() != nil {
			return v
		}
	}
	return nil
}

func init() {
	Register(&Kubernetes{})
}
