// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package validator

import (
	"fmt"
	"path"
	"slices"
	"strings"

	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/kubernetes/common/hibernaut"
	"xmanager_cloud/internal/kubernetes/common/jobsetutil"
)

const (
	// maxProtectedGPUs is the most whole NVIDIA GPUs a pod may request under preemption protection.
	maxProtectedGPUs = 8
	// devShmVolumeName is the scratch volume that XMC mounts at devShmMountPath in every container.
	devShmVolumeName = "dev-shm-scratch"
	devShmMountPath  = "/dev/shm"
)

var (
	// preAmpereGPUTypes are the GpuResources.type values below NVIDIA compute capability 8.0, which
	// the checkpoint engine cannot restore.
	preAmpereGPUTypes = map[string]bool{"P4": true, "T4": true, "P100": true, "V100": true}
	// reservedVolumeNames and reservedVolumeNamePrefixes name the volumes that the checkpoint engine
	// injects into a protected pod.
	reservedVolumeNames = map[string]bool{
		"hibernaut-tmp":         true,
		"hibernaut-criu-work":   true,
		"snapshot-control":      true,
		"snapshot-cuda":         true,
		"hibernaut-cuinterpose": true,
		"spot-bin":              true,
	}
	reservedVolumeNamePrefixes = []string{"hibernaut-tmp-", "hibernaut-criu-work-"}
	// forbiddenMountPaths are rejected as they are and forbiddenMountTrees with every path beneath
	// them: the checkpoint engine owns them or cannot checkpoint a volume mounted there.
	forbiddenMountPaths = map[string]bool{"/": true, "/var": true, "/etc": true}
	forbiddenMountTrees = []string{"/tmp", "/var/criu-work", "/snapshot-control", "/spot-bin"}
	// reservedHostPorts are bound by the checkpoint agent on every node.
	reservedHostPorts = map[int32]bool{18443: true, 2113: true}
)

// ValidatePreemptionProtection checks jobSet against the static eligibility rules of cluster-side
// preemption protection. It returns an error wrapping grpcerr.ErrFailedPrecondition when a job
// requests protection while flagEnabled is false, and one wrapping grpcerr.ErrInvalidArgument when
// the spec is not eligible or opts in by label instead of through preemption_protection.
func ValidatePreemptionProtection(jobSet *essmsgpb.JobSetExecutable, flagEnabled bool) error {
	requested := slices.ContainsFunc(jobSet.GetJobs(), (*essmsgpb.KubernetesJob).GetPreemptionProtection)
	if requested && !flagEnabled {
		return fmt.Errorf("preemption_protection is disabled on this cluster; ask your cluster administrator to enable it: %w", grpcerr.ErrFailedPrecondition)
	}
	if !flagEnabled {
		return nil
	}
	if !requested {
		return validateNoRawProtectionLabel(jobSet)
	}
	if n := len(jobSet.GetJobs()); n != 1 {
		return ineligiblef("the work unit must have exactly one job, got %d", n)
	}
	return validateProtectedJob(jobSet.GetJobs()[0])
}

// ineligiblef returns the InvalidArgument error for a spec that cannot use preemption protection.
func ineligiblef(format string, args ...any) error {
	return fmt.Errorf("preemption_protection cannot be enabled: %s: %w", fmt.Sprintf(format, args...), grpcerr.ErrInvalidArgument)
}

// validateNoRawProtectionLabel rejects a jobset that opts in to the checkpoint engine by label
// instead of through preemption_protection, which would skip the eligibility rules.
func validateNoRawProtectionLabel(jobSet *essmsgpb.JobSetExecutable) error {
	_, labelled := jobSet.GetLabels()[hibernaut.LabelEnabled]
	for _, job := range jobSet.GetJobs() {
		if _, ok := job.GetLabels()[hibernaut.LabelEnabled]; ok {
			labelled = true
		}
	}
	if !labelled {
		return nil
	}
	return fmt.Errorf("do not set label %q directly; set preemption_protection=true on the job instead: %w", hibernaut.LabelEnabled, grpcerr.ErrInvalidArgument)
}

// validateProtectedJob checks the only job of a jobset that requests preemption protection.
func validateProtectedJob(job *essmsgpb.KubernetesJob) error {
	name := job.GetName()
	if job.GetReplicas() > 1 {
		return ineligiblef("job %q must run a single replica, got %d", name, job.GetReplicas())
	}
	if job.GetHostNetwork() {
		return ineligiblef("job %q uses host_network", name)
	}
	if policy := job.GetRestartPolicy(); policy != "" && policy != "Never" {
		return ineligiblef("job %q sets restart_policy %q; use \"Never\" or leave it unset", name, policy)
	}
	if err := validateProtectedVolumes(job.GetVolumes()); err != nil {
		return err
	}
	containers := podContainers(job)
	if err := validateProtectedGPUs(containers); err != nil {
		return err
	}
	writableGCS := writableGCSVolumes(job.GetVolumes())
	for _, c := range containers {
		if err := validateProtectedContainer(c, writableGCS); err != nil {
			return err
		}
	}
	return nil
}

// podContainer is a container of a job's pod under the name the Actuator gives it.
type podContainer struct {
	name string
	spec *essmsgpb.ExecutableSpec
}

// podContainers returns the primary container of job followed by its sidecars and init containers.
func podContainers(job *essmsgpb.KubernetesJob) []podContainer {
	containers := []podContainer{{name: jobsetutil.PrimaryContainerName(job), spec: job.GetSpec()}}
	for i, sidecar := range job.GetSidecars() {
		containers = append(containers, podContainer{name: jobsetutil.SidecarContainerName(job, sidecar, i), spec: sidecar})
	}
	for i, initContainer := range job.GetInitContainers() {
		containers = append(containers, podContainer{name: jobsetutil.InitContainerName(job, initContainer, i), spec: initContainer})
	}
	return containers
}

// validateProtectedGPUs requires at most maxProtectedGPUs whole NVIDIA GPUs of compute capability
// 8.0 or later across containers, at least one of them on the primary container, which is the one
// the checkpoint engine inspects, and no TPUs.
func validateProtectedGPUs(containers []podContainer) error {
	var total int64
	for _, c := range containers {
		resources := c.spec.GetResources()
		if resources.GetTpuResources() != nil {
			return ineligiblef("container %q requests TPUs; only NVIDIA GPUs are supported", c.name)
		}
		gpu := resources.GetGpuResources()
		if preAmpereGPUTypes[strings.ToUpper(gpu.GetType())] {
			return ineligiblef("container %q requests GPU type %q; NVIDIA compute capability 8.0 or later is required", c.name, gpu.GetType())
		}
		total += gpu.GetCount()
	}
	primary := containers[0]
	if primary.spec.GetResources().GetGpuResources().GetCount() < 1 {
		return ineligiblef("primary container %q must request at least 1 NVIDIA GPU", primary.name)
	}
	if total > maxProtectedGPUs {
		return ineligiblef("the pod requests %d NVIDIA GPUs; at most %d are supported", total, maxProtectedGPUs)
	}
	return nil
}

// validateProtectedVolumes rejects hostPath volumes and the volume names that the checkpoint
// engine or XMC's own /dev/shm reserve.
func validateProtectedVolumes(volumes []*essmsgpb.Volume) error {
	for _, v := range volumes {
		name := v.GetName()
		switch {
		case v.GetHostPath() != nil:
			return ineligiblef("volume %q is a host_path volume", name)
		case isReservedVolumeName(name):
			return ineligiblef("volume name %q is reserved", name)
		case name == devShmVolumeName:
			return ineligiblef("volume %q replaces the memory-backed /dev/shm that XMC manages automatically", name)
		}
	}
	return nil
}

// isReservedVolumeName reports whether name is one the checkpoint engine gives its own volumes.
func isReservedVolumeName(name string) bool {
	if reservedVolumeNames[name] {
		return true
	}
	return slices.ContainsFunc(reservedVolumeNamePrefixes, func(prefix string) bool {
		return strings.HasPrefix(name, prefix)
	})
}

// writableGCSVolumes returns the names of the GCS volumes that are not read-only at the source.
func writableGCSVolumes(volumes []*essmsgpb.Volume) map[string]bool {
	writable := make(map[string]bool)
	for _, v := range volumes {
		if gcs := v.GetGcs(); gcs != nil && !gcs.GetReadOnly() {
			writable[v.GetName()] = true
		}
	}
	return writable
}

// validateProtectedContainer checks the security context, host ports and volume mounts of c.
// writableGCS names the GCS volumes that a mount has to make read-only itself.
func validateProtectedContainer(c podContainer, writableGCS map[string]bool) error {
	if c.spec.GetPrivileged() {
		return ineligiblef("container %q is privileged", c.name)
	}
	for _, port := range c.spec.GetPorts() {
		if reservedHostPorts[port.GetHostPort()] {
			return ineligiblef("container %q binds reserved host port %d", c.name, port.GetHostPort())
		}
	}
	for _, mount := range c.spec.GetVolumeMounts() {
		if err := validateProtectedMount(c.name, mount, writableGCS); err != nil {
			return err
		}
	}
	return nil
}

// validateProtectedMount checks one volume mount of the container named container.
func validateProtectedMount(container string, mount *essmsgpb.VolumeMount, writableGCS map[string]bool) error {
	volume := mount.GetName()
	mountPath := path.Clean("/" + strings.TrimSpace(mount.GetMountPath()))
	switch {
	case isForbiddenMountPath(mountPath):
		return ineligiblef("container %q mounts volume %q at %q, which is reserved", container, volume, mount.GetMountPath())
	case volume == devShmVolumeName || mountPath == devShmMountPath:
		return ineligiblef("container %q mounts volume %q at %q; XMC manages a memory-backed /dev/shm automatically", container, volume, mount.GetMountPath())
	case writableGCS[volume] && !mount.GetReadOnly():
		return ineligiblef("container %q mounts GCS volume %q read-write; set read_only on the volume or on the mount", container, volume)
	}
	return nil
}

// isForbiddenMountPath reports whether mountPath, a cleaned absolute path, is one the checkpoint
// engine owns or cannot checkpoint a volume at.
func isForbiddenMountPath(mountPath string) bool {
	if forbiddenMountPaths[mountPath] || strings.HasPrefix(mountPath, "/etc/ld.so.") {
		return true
	}
	return slices.ContainsFunc(forbiddenMountTrees, func(tree string) bool {
		return mountPath == tree || strings.HasPrefix(mountPath, tree+"/")
	})
}
