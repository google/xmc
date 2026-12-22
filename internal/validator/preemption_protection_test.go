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
	"errors"
	"strconv"
	"strings"
	"testing"

	"google.golang.org/protobuf/proto"
	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/kubernetes/common/hibernaut"
	"xmanager_cloud/internal/prototest"
)

// jobMutation changes the job of a protectedJobSet.
type jobMutation = func(job *essmsgpb.KubernetesJob)

// gpuResources returns a resource set requesting count GPUs of gpuType.
func gpuResources(gpuType string, count int64) *essmsgpb.ResourceSet {
	return &essmsgpb.ResourceSet{Resources: &essmsgpb.ResourceSet_GpuResources{GpuResources: &essmsgpb.GpuResources{Type: gpuType, Count: count}}}
}

// cpuContainer returns a CPU-only container.
func cpuContainer() *essmsgpb.ExecutableSpec {
	return &essmsgpb.ExecutableSpec{DockerImage: "helper", Resources: &essmsgpb.ResourceSet{
		Resources: &essmsgpb.ResourceSet_CpuResources{CpuResources: &essmsgpb.CpuResources{CpuMillicores: 500, MemoryBytes: 1 << 30}},
	}}
}

// emptyDirVolume returns an emptyDir volume called name.
func emptyDirVolume(name string) *essmsgpb.Volume {
	return &essmsgpb.Volume{Name: name, Source: &essmsgpb.Volume_EmptyDir{EmptyDir: &essmsgpb.EmptyDirVolumeSource{}}}
}

// gcsVolume returns the GCS volume "bucket", read-only at the source when readOnly is true.
func gcsVolume(readOnly bool) *essmsgpb.Volume {
	return &essmsgpb.Volume{Name: "bucket", Source: &essmsgpb.Volume_Gcs{Gcs: &essmsgpb.GcsVolumeSource{Bucket: "b", ReadOnly: proto.Bool(readOnly)}}}
}

// protectedJobSet returns an eligible jobset, whose only job "trainer" runs one replica and
// requests preemption protection on one A100, with mutations applied to that job in order.
func protectedJobSet(mutations ...jobMutation) *essmsgpb.JobSetExecutable {
	job := &essmsgpb.KubernetesJob{
		Name:                 "trainer",
		Replicas:             1,
		PreemptionProtection: proto.Bool(true),
		Spec:                 &essmsgpb.ExecutableSpec{DockerImage: "trainer", Resources: gpuResources("A100", 1)},
	}
	for _, mutate := range mutations {
		mutate(job)
	}
	return &essmsgpb.JobSetExecutable{Jobs: []*essmsgpb.KubernetesJob{job}}
}

// unprotectedJobSet returns a two-job CPU jobset that does not request preemption protection,
// mutated by fn.
func unprotectedJobSet(fn func(jobSet *essmsgpb.JobSetExecutable)) *essmsgpb.JobSetExecutable {
	return prototest.Modify(&essmsgpb.JobSetExecutable{Jobs: []*essmsgpb.KubernetesJob{
		{Name: "head", Replicas: 1, Spec: cpuContainer()},
		{Name: "worker", Replicas: 4, Spec: cpuContainer()},
	}}, fn)
}

// withGPUs makes the primary container request count GPUs of gpuType.
func withGPUs(gpuType string, count int64) jobMutation {
	return func(job *essmsgpb.KubernetesJob) { job.Spec.Resources = gpuResources(gpuType, count) }
}

// withVolume declares volume v.
func withVolume(v *essmsgpb.Volume) jobMutation {
	return func(job *essmsgpb.KubernetesJob) { job.Volumes = append(job.Volumes, v) }
}

// withMount mounts the volume called name at path in the primary container.
func withMount(name, path string, readOnly bool) jobMutation {
	return func(job *essmsgpb.KubernetesJob) {
		job.Spec.VolumeMounts = append(job.Spec.VolumeMounts, &essmsgpb.VolumeMount{Name: name, MountPath: path, ReadOnly: proto.Bool(readOnly)})
	}
}

// withSidecar adds sidecar to the job.
func withSidecar(sidecar *essmsgpb.ExecutableSpec) jobMutation {
	return func(job *essmsgpb.KubernetesJob) { job.Sidecars = append(job.Sidecars, sidecar) }
}

// withInitContainer adds initContainer to the job.
func withInitContainer(initContainer *essmsgpb.ExecutableSpec) jobMutation {
	return func(job *essmsgpb.KubernetesJob) { job.InitContainers = append(job.InitContainers, initContainer) }
}

// checkIneligible fails t unless jobSet is rejected as InvalidArgument with a message that
// contains wantMsg while the feature flag is enabled.
func checkIneligible(t *testing.T, jobSet *essmsgpb.JobSetExecutable, wantMsg string) {
	t.Helper()
	err := ValidatePreemptionProtection(jobSet, true)
	if !errors.Is(err, grpcerr.ErrInvalidArgument) {
		t.Fatalf("ValidatePreemptionProtection() = %v, want InvalidArgument", err)
	}
	if !strings.Contains(err.Error(), wantMsg) {
		t.Errorf("ValidatePreemptionProtection() = %q, want it to contain %q", err, wantMsg)
	}
}

func TestValidatePreemptionProtection_Eligible(t *testing.T) {
	gpuContainer := &essmsgpb.ExecutableSpec{DockerImage: "helper", Resources: gpuResources("A100", 1)}
	tests := []struct {
		name   string
		jobSet *essmsgpb.JobSetExecutable
	}{
		{name: "one GPU", jobSet: protectedJobSet()},
		{name: "eight GPUs", jobSet: protectedJobSet(withGPUs("H100", 8))},
		{name: "eight GPUs across containers", jobSet: protectedJobSet(withGPUs("A100", 6), withSidecar(gpuContainer), withInitContainer(gpuContainer))},
		{name: "L4", jobSet: protectedJobSet(withGPUs("L4_24TH", 1))},
		{name: "A100 80GB", jobSet: protectedJobSet(withGPUs("A100_80GIB", 2))},
		{name: "H100 Mega", jobSet: protectedJobSet(withGPUs("H100_MEGA", 8))},
		{name: "H200", jobSet: protectedJobSet(withGPUs("H200", 8))},
		{name: "B200", jobSet: protectedJobSet(withGPUs("B200", 8))},
		{name: "RTX PRO 6000", jobSet: protectedJobSet(withGPUs("B40_48TH", 4))},
		{name: "replicas unset", jobSet: protectedJobSet(func(job *essmsgpb.KubernetesJob) { job.Replicas = 0 })},
		{name: "restart policy Never", jobSet: protectedJobSet(func(job *essmsgpb.KubernetesJob) { job.RestartPolicy = proto.String("Never") })},
		{name: "host network declined", jobSet: protectedJobSet(func(job *essmsgpb.KubernetesJob) { job.HostNetwork = proto.Bool(false) })},
		{name: "CPU-only sidecar and init container", jobSet: protectedJobSet(withSidecar(cpuContainer()), withInitContainer(cpuContainer()))},
		{name: "unreserved host port", jobSet: protectedJobSet(func(job *essmsgpb.KubernetesJob) {
			job.Spec.Ports = []*essmsgpb.ContainerPort{{ContainerPort: 8080, HostPort: 8080}}
		})},
		{name: "emptyDir volume", jobSet: protectedJobSet(withVolume(emptyDirVolume("cache")), withMount("cache", "/cache", false))},
		{name: "PVC and NFS volumes", jobSet: protectedJobSet(
			withVolume(&essmsgpb.Volume{Name: "disk", Source: &essmsgpb.Volume_PersistentVolumeClaim{PersistentVolumeClaim: &essmsgpb.PersistentVolumeClaimVolumeSource{ClaimName: "disk"}}}),
			withVolume(&essmsgpb.Volume{Name: "share", Source: &essmsgpb.Volume_Nfs{Nfs: &essmsgpb.NfsVolumeSource{Server: "filer", Path: "/export"}}}),
			withMount("disk", "/disk", false), withMount("share", "/share", false),
		)},
		{name: "GCS volume read-only at the source", jobSet: protectedJobSet(withVolume(gcsVolume(true)), withMount("bucket", "/data", false))},
		{name: "GCS volume read-only at the mount", jobSet: protectedJobSet(withVolume(gcsVolume(false)), withMount("bucket", "/data", true))},
		{name: "writable GCS volume that no container mounts", jobSet: protectedJobSet(withVolume(gcsVolume(false)))},
		{name: "default scratch volumes at other paths", jobSet: protectedJobSet(withMount("ram-scratch", "/ram", false), withMount("disk-scratch", "/scratch", false))},
		{name: "raw label alongside the request", jobSet: protectedJobSet(func(job *essmsgpb.KubernetesJob) {
			job.Labels = map[string]string{hibernaut.LabelEnabled: "true"}
		})},
		{name: "nothing requested and no raw label", jobSet: unprotectedJobSet(func(jobSet *essmsgpb.JobSetExecutable) {
			jobSet.Labels = map[string]string{"team": "research"}
			jobSet.Jobs[0].Labels = map[string]string{"role": "head"}
		})},
		{name: "no jobset, as in an experiment without a trial template"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if err := ValidatePreemptionProtection(tt.jobSet, true); err != nil {
				t.Errorf("ValidatePreemptionProtection() = %v, want nil", err)
			}
		})
	}
}

func TestValidatePreemptionProtection_Ineligible(t *testing.T) {
	const rawLabelMsg = `do not set label "hibernaut.gke.io/enabled" directly; set preemption_protection=true on the job instead`
	tpuContainer := &essmsgpb.ExecutableSpec{DockerImage: "helper", Resources: &essmsgpb.ResourceSet{
		Resources: &essmsgpb.ResourceSet_TpuResources{TpuResources: &essmsgpb.TpuResources{Type: "tpu-v5-lite-podslice", Topology: "2x2"}},
	}}
	gpuContainer := func(gpuType string, count int64) *essmsgpb.ExecutableSpec {
		return &essmsgpb.ExecutableSpec{DockerImage: "helper", Resources: gpuResources(gpuType, count)}
	}
	privileged := &essmsgpb.ExecutableSpec{DockerImage: "helper", Resources: cpuContainer().GetResources(), Privileged: proto.Bool(true)}
	withHostPort := func(port int32) *essmsgpb.ExecutableSpec {
		return &essmsgpb.ExecutableSpec{DockerImage: "helper", Resources: cpuContainer().GetResources(), Ports: []*essmsgpb.ContainerPort{{ContainerPort: 80, HostPort: port}}}
	}
	tests := []struct {
		name    string
		jobSet  *essmsgpb.JobSetExecutable
		wantMsg string
	}{
		{name: "raw label on a job", jobSet: unprotectedJobSet(func(jobSet *essmsgpb.JobSetExecutable) {
			jobSet.Jobs[1].Labels = map[string]string{hibernaut.LabelEnabled: "true"}
		}), wantMsg: rawLabelMsg},
		{name: "raw label on the jobset", jobSet: unprotectedJobSet(func(jobSet *essmsgpb.JobSetExecutable) {
			jobSet.Labels = map[string]string{hibernaut.LabelEnabled: "true"}
		}), wantMsg: rawLabelMsg},
		{name: "raw label set to false", jobSet: unprotectedJobSet(func(jobSet *essmsgpb.JobSetExecutable) {
			jobSet.Jobs[0].Labels = map[string]string{hibernaut.LabelEnabled: "false"}
		}), wantMsg: rawLabelMsg},
		{name: "two jobs", jobSet: prototest.Modify(protectedJobSet(), func(jobSet *essmsgpb.JobSetExecutable) {
			jobSet.Jobs = append(jobSet.Jobs, &essmsgpb.KubernetesJob{Name: "worker", Replicas: 1, Spec: cpuContainer()})
		}), wantMsg: "the work unit must have exactly one job, got 2"},
		{name: "two replicas", jobSet: protectedJobSet(func(job *essmsgpb.KubernetesJob) { job.Replicas = 2 }), wantMsg: `job "trainer" must run a single replica, got 2`},
		{name: "CPU-only", jobSet: protectedJobSet(func(job *essmsgpb.KubernetesJob) { job.Spec = cpuContainer() }), wantMsg: `primary container "trainer" must request at least 1 NVIDIA GPU`},
		{name: "GPU only on a sidecar", jobSet: protectedJobSet(func(job *essmsgpb.KubernetesJob) { job.Spec = cpuContainer() }, withSidecar(gpuContainer("A100", 1))), wantMsg: `primary container "trainer" must request at least 1 NVIDIA GPU`},
		{name: "TPU", jobSet: protectedJobSet(func(job *essmsgpb.KubernetesJob) { job.Spec = tpuContainer }), wantMsg: `container "trainer" requests TPUs`},
		{name: "TPU init container", jobSet: protectedJobSet(withInitContainer(tpuContainer)), wantMsg: `container "trainer-init-0" requests TPUs`},
		{name: "nine GPUs", jobSet: protectedJobSet(withGPUs("H100", 9)), wantMsg: "the pod requests 9 NVIDIA GPUs; at most 8 are supported"},
		{name: "nine GPUs across containers", jobSet: protectedJobSet(withGPUs("H100", 8), withSidecar(gpuContainer("H100", 1))), wantMsg: "the pod requests 9 NVIDIA GPUs"},
		{name: "P4", jobSet: protectedJobSet(withGPUs("P4", 1)), wantMsg: `GPU type "P4"; NVIDIA compute capability 8.0 or later is required`},
		{name: "T4", jobSet: protectedJobSet(withGPUs("T4", 1)), wantMsg: `GPU type "T4"`},
		{name: "P100", jobSet: protectedJobSet(withGPUs("P100", 1)), wantMsg: `GPU type "P100"`},
		{name: "V100", jobSet: protectedJobSet(withGPUs("V100", 1)), wantMsg: `GPU type "V100"`},
		{name: "lower-case T4", jobSet: protectedJobSet(withGPUs("t4", 1)), wantMsg: `GPU type "t4"`},
		{name: "pre-Ampere sidecar", jobSet: protectedJobSet(withSidecar(gpuContainer("T4", 1))), wantMsg: `container "trainer-sidecar-0" requests GPU type "T4"`},
		{name: "host network", jobSet: protectedJobSet(func(job *essmsgpb.KubernetesJob) { job.HostNetwork = proto.Bool(true) }), wantMsg: `job "trainer" uses host_network`},
		{name: "privileged primary container", jobSet: protectedJobSet(func(job *essmsgpb.KubernetesJob) { job.Spec.Privileged = proto.Bool(true) }), wantMsg: `container "trainer" is privileged`},
		{name: "privileged sidecar", jobSet: protectedJobSet(withSidecar(privileged)), wantMsg: `container "trainer-sidecar-0" is privileged`},
		{name: "privileged init container", jobSet: protectedJobSet(withInitContainer(privileged)), wantMsg: `container "trainer-init-0" is privileged`},
		{name: "hostPath volume", jobSet: protectedJobSet(withVolume(&essmsgpb.Volume{Name: "host", Source: &essmsgpb.Volume_HostPath{HostPath: &essmsgpb.HostPathVolumeSource{Path: "/mnt/data"}}})), wantMsg: `volume "host" is a host_path volume`},
		{name: "dev-shm-scratch volume", jobSet: protectedJobSet(withVolume(emptyDirVolume("dev-shm-scratch"))), wantMsg: `volume "dev-shm-scratch" replaces the memory-backed /dev/shm`},
		{name: "dev-shm-scratch mounted elsewhere", jobSet: protectedJobSet(withMount("dev-shm-scratch", "/shm", false)), wantMsg: `mounts volume "dev-shm-scratch" at "/shm"; XMC manages a memory-backed /dev/shm automatically`},
		{name: "reserved host port 18443", jobSet: protectedJobSet(func(job *essmsgpb.KubernetesJob) {
			job.Spec.Ports = []*essmsgpb.ContainerPort{{ContainerPort: 8080}, {ContainerPort: 18443, HostPort: 18443}}
		}), wantMsg: `container "trainer" binds reserved host port 18443`},
		{name: "reserved host port 2113 on a sidecar", jobSet: protectedJobSet(withSidecar(withHostPort(2113))), wantMsg: `container "trainer-sidecar-0" binds reserved host port 2113`},
		{name: "restart policy OnFailure", jobSet: protectedJobSet(func(job *essmsgpb.KubernetesJob) { job.RestartPolicy = proto.String("OnFailure") }), wantMsg: `job "trainer" sets restart_policy "OnFailure"; use "Never" or leave it unset`},
		{name: "restart policy Always", jobSet: protectedJobSet(func(job *essmsgpb.KubernetesJob) { job.RestartPolicy = proto.String("Always") }), wantMsg: `restart_policy "Always"`},
		{name: "writable GCS mount", jobSet: protectedJobSet(withVolume(gcsVolume(false)), withMount("bucket", "/data", false)), wantMsg: `container "trainer" mounts GCS volume "bucket" read-write`},
		{name: "writable GCS mount beside a read-only one", jobSet: protectedJobSet(withVolume(gcsVolume(false)), withMount("bucket", "/data", true),
			withSidecar(&essmsgpb.ExecutableSpec{DockerImage: "helper", Resources: cpuContainer().GetResources(), VolumeMounts: []*essmsgpb.VolumeMount{{Name: "bucket", MountPath: "/out"}}}),
		), wantMsg: `container "trainer-sidecar-0" mounts GCS volume "bucket" read-write`},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			checkIneligible(t, tt.jobSet, tt.wantMsg)
		})
	}
}

func TestValidatePreemptionProtection_ReservedVolumeNames(t *testing.T) {
	reserved := []string{"hibernaut-tmp", "hibernaut-tmp-1", "hibernaut-criu-work", "hibernaut-criu-work-2", "snapshot-control", "snapshot-cuda", "hibernaut-cuinterpose", "spot-bin"}
	for _, name := range reserved {
		t.Run(name, func(t *testing.T) {
			checkIneligible(t, protectedJobSet(withVolume(emptyDirVolume(name))), "volume name "+strconv.Quote(name)+" is reserved")
		})
	}
	for _, name := range []string{"hibernaut", "snapshot", "spot-bin-cache", "tmp"} {
		t.Run("allows "+name, func(t *testing.T) {
			if err := ValidatePreemptionProtection(protectedJobSet(withVolume(emptyDirVolume(name))), true); err != nil {
				t.Errorf("ValidatePreemptionProtection() = %v, want nil", err)
			}
		})
	}
}

func TestValidatePreemptionProtection_MountPaths(t *testing.T) {
	tests := []struct {
		path    string
		wantMsg string
	}{
		{path: "/data"},
		{path: "/etc/localtime"},
		{path: "/etc/ssl/certs"},
		{path: "/etc/pki"},
		{path: "/etc/hosts"},
		{path: "/etc/resolv.conf"},
		{path: "/etc/ld.so"},
		{path: "/var/lib/data"},
		{path: "/tmpfs"},
		{path: "/spot-binaries"},
		{path: "/dev/shm-cache"},
		{path: "/", wantMsg: "which is reserved"},
		{path: "/tmp", wantMsg: "which is reserved"},
		{path: "/tmp/", wantMsg: "which is reserved"},
		{path: "/tmp/cache", wantMsg: "which is reserved"},
		{path: " /tmp ", wantMsg: "which is reserved"},
		{path: "/data/../tmp", wantMsg: "which is reserved"},
		{path: "/var", wantMsg: "which is reserved"},
		{path: "//var", wantMsg: "which is reserved"},
		{path: "/var/criu-work", wantMsg: "which is reserved"},
		{path: "/var/criu-work/images", wantMsg: "which is reserved"},
		{path: "/etc", wantMsg: "which is reserved"},
		{path: "/etc/", wantMsg: "which is reserved"},
		{path: "/etc/ld.so.preload", wantMsg: "which is reserved"},
		{path: "/etc/ld.so.cache", wantMsg: "which is reserved"},
		{path: "/etc/ld.so.conf.d/extra.conf", wantMsg: "which is reserved"},
		{path: "/snapshot-control", wantMsg: "which is reserved"},
		{path: "/snapshot-control/state", wantMsg: "which is reserved"},
		{path: "/spot-bin", wantMsg: "which is reserved"},
		{path: "/spot-bin/agent", wantMsg: "which is reserved"},
		{path: "/dev/shm", wantMsg: "XMC manages a memory-backed /dev/shm automatically"},
		{path: "/dev/shm/", wantMsg: "XMC manages a memory-backed /dev/shm automatically"},
	}
	for _, tt := range tests {
		t.Run(strconv.Quote(tt.path), func(t *testing.T) {
			jobSet := protectedJobSet(withVolume(emptyDirVolume("data")), withMount("data", tt.path, false))
			if tt.wantMsg != "" {
				checkIneligible(t, jobSet, `container "trainer" mounts volume "data" at `+strconv.Quote(tt.path))
				checkIneligible(t, jobSet, tt.wantMsg)
				return
			}
			if err := ValidatePreemptionProtection(jobSet, true); err != nil {
				t.Errorf("ValidatePreemptionProtection() = %v, want nil", err)
			}
		})
	}
}

func TestValidatePreemptionProtection_FlagDisabled(t *testing.T) {
	const disabledMsg = "preemption_protection is disabled on this cluster; ask your cluster administrator to enable it"
	tests := []struct {
		name    string
		jobSet  *essmsgpb.JobSetExecutable
		wantErr error
	}{
		{name: "protection requested", jobSet: protectedJobSet(), wantErr: grpcerr.ErrFailedPrecondition},
		{name: "protection requested by one of several jobs", jobSet: unprotectedJobSet(func(jobSet *essmsgpb.JobSetExecutable) {
			jobSet.Jobs[1].PreemptionProtection = proto.Bool(true)
		}), wantErr: grpcerr.ErrFailedPrecondition},
		{name: "protection declined", jobSet: protectedJobSet(func(job *essmsgpb.KubernetesJob) { job.PreemptionProtection = proto.Bool(false) })},
		{name: "raw label without a request", jobSet: unprotectedJobSet(func(jobSet *essmsgpb.JobSetExecutable) {
			jobSet.Labels = map[string]string{hibernaut.LabelEnabled: "true"}
			jobSet.Jobs[0].Labels = map[string]string{hibernaut.LabelEnabled: "true"}
		})},
		{name: "nothing requested", jobSet: unprotectedJobSet(nil)},
		{name: "nil jobset"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			err := ValidatePreemptionProtection(tt.jobSet, false)
			if !errors.Is(err, tt.wantErr) {
				t.Fatalf("ValidatePreemptionProtection() = %v, want %v", err, tt.wantErr)
			}
			if tt.wantErr != nil && !strings.Contains(err.Error(), disabledMsg) {
				t.Errorf("ValidatePreemptionProtection() = %q, want it to contain %q", err, disabledMsg)
			}
		})
	}
}

func TestValidatePreemptionProtection_NilElements(t *testing.T) {
	// Generated getters are nil-receiver safe, so nil elements read as empty messages.
	jobSet := protectedJobSet(func(job *essmsgpb.KubernetesJob) {
		job.Volumes = []*essmsgpb.Volume{nil}
		job.Sidecars = []*essmsgpb.ExecutableSpec{nil}
		job.InitContainers = []*essmsgpb.ExecutableSpec{nil}
		job.Spec.Ports = []*essmsgpb.ContainerPort{nil}
	})
	if err := ValidatePreemptionProtection(jobSet, true); err != nil {
		t.Errorf("ValidatePreemptionProtection() with nil elements = %v, want nil", err)
	}
	checkIneligible(t, protectedJobSet(func(job *essmsgpb.KubernetesJob) {
		job.Spec.VolumeMounts = []*essmsgpb.VolumeMount{nil}
	}), "which is reserved")
}
