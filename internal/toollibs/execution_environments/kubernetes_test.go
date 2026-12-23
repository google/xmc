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
	"strings"
	"testing"

	"github.com/google/go-cmp/cmp"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/testing/protocmp"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	jobsetv1alpha2 "sigs.k8s.io/jobset/api/jobset/v1alpha2"
	epb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/prototest"
)

func baseK8sWorkUnit(job *epb.KubernetesJob) *epb.WorkUnit {
	return &epb.WorkUnit{
		Executable: &epb.Executable{
			Type: &epb.Executable_Jobset{
				Jobset: &epb.JobSetExecutable{
					Jobs: []*epb.KubernetesJob{job},
				},
			},
		},
	}
}

func baseK8sJobSet(jobName string, replicas int32) *jobsetv1alpha2.JobSet {
	return &jobsetv1alpha2.JobSet{
		ObjectMeta: metav1.ObjectMeta{Name: "test-jobset"},
		Spec: jobsetv1alpha2.JobSetSpec{
			ReplicatedJobs: []jobsetv1alpha2.ReplicatedJob{
				{
					Name:     jobName,
					Replicas: replicas,
					Template: batchv1.JobTemplateSpec{
						Spec: batchv1.JobSpec{
							Template: corev1.PodTemplateSpec{
								Spec: corev1.PodSpec{
									Containers: []corev1.Container{{Name: "main"}},
								},
							},
						},
					},
				},
			},
		},
	}
}

func TestKubernetesRegistrationAndMetadata(t *testing.T) {
	env, ok := Lookup(kubernetesName)
	if !ok {
		t.Fatalf("Lookup(%q) = false, want registered environment", kubernetesName)
	}
	if env.Name() != kubernetesName {
		t.Errorf("Name() = %q, want %q", env.Name(), kubernetesName)
	}
	if env.Description() != kubernetesDescription {
		t.Errorf("Description() = %q, want %q", env.Description(), kubernetesDescription)
	}
	if _, ok := Lookup("gke"); !ok {
		t.Errorf("Lookup(%q) = false, want GKE environment still registered", "gke")
	}
}

func TestKubernetesIsCompatibleWithWorkUnit(t *testing.T) {
	k8s := &Kubernetes{}
	cpuJob := &epb.KubernetesJob{
		Name: "worker",
		Spec: &epb.ExecutableSpec{
			Resources: &epb.ResourceSet{
				Resources: &epb.ResourceSet_CpuResources{
					CpuResources: &epb.CpuResources{CpuMillicores: 1000, MemoryBytes: 1 << 30},
				},
			},
		},
	}
	tpuRes := &epb.ResourceSet{
		Resources: &epb.ResourceSet_TpuResources{
			TpuResources: &epb.TpuResources{Type: "tpu-v6e-slice", Topology: "2x2"},
		},
	}

	tests := []struct {
		name           string
		workUnit       *epb.WorkUnit
		wantOK         bool
		wantReasonSubs []string
	}{
		{
			name:     "nil work unit",
			workUnit: nil,
			wantOK:   true,
		},
		{
			name:     "work unit without jobset",
			workUnit: &epb.WorkUnit{},
			wantOK:   true,
		},
		{
			name:     "CPU work unit",
			workUnit: baseK8sWorkUnit(cpuJob),
			wantOK:   true,
		},
		{
			name: "GPU work unit with non-GKE volumes",
			workUnit: baseK8sWorkUnit(&epb.KubernetesJob{
				Name: "trainer",
				Spec: &epb.ExecutableSpec{
					Resources: &epb.ResourceSet{
						Resources: &epb.ResourceSet_GpuResources{
							GpuResources: &epb.GpuResources{Type: "H100", Count: 8},
						},
					},
				},
				Volumes: []*epb.Volume{
					{
						Name:   "data-pvc",
						Source: &epb.Volume_PersistentVolumeClaim{PersistentVolumeClaim: &epb.PersistentVolumeClaimVolumeSource{ClaimName: "my-pvc"}},
					},
					{
						Name:   "scratch",
						Source: &epb.Volume_EmptyDir{EmptyDir: &epb.EmptyDirVolumeSource{}},
					},
				},
			}),
			wantOK: true,
		},
		{
			name: "rejects TPU in main container",
			workUnit: baseK8sWorkUnit(prototest.Modify(cpuJob, func(j *epb.KubernetesJob) {
				j.Spec.Resources = tpuRes
			})),
			wantOK:         false,
			wantReasonSubs: []string{"worker", "TPU", `"gke"`},
		},
		{
			name: "rejects TPU in init container",
			workUnit: baseK8sWorkUnit(prototest.Modify(cpuJob, func(j *epb.KubernetesJob) {
				j.InitContainers = []*epb.ExecutableSpec{{Resources: tpuRes}}
			})),
			wantOK:         false,
			wantReasonSubs: []string{"worker", "TPU", `"gke"`},
		},
		{
			name: "rejects TPU in sidecar",
			workUnit: baseK8sWorkUnit(prototest.Modify(cpuJob, func(j *epb.KubernetesJob) {
				j.Sidecars = []*epb.ExecutableSpec{{Resources: tpuRes}}
			})),
			wantOK:         false,
			wantReasonSubs: []string{"worker", "TPU", `"gke"`},
		},
		{
			name: "rejects GCS FUSE volume",
			workUnit: baseK8sWorkUnit(prototest.Modify(cpuJob, func(j *epb.KubernetesJob) {
				j.Volumes = []*epb.Volume{
					{Name: "my-bucket", Source: &epb.Volume_Gcs{Gcs: &epb.GcsVolumeSource{Bucket: "bucket"}}},
				}
			})),
			wantOK:         false,
			wantReasonSubs: []string{"worker", "my-bucket", "gcsfuse.csi.storage.gke.io", `"gke"`},
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			gotOK, gotReason := k8s.IsCompatibleWithWorkUnit(tt.workUnit)
			if gotOK != tt.wantOK {
				t.Fatalf("IsCompatibleWithWorkUnit() ok = %v, want %v (reason: %q)", gotOK, tt.wantOK, gotReason)
			}
			for _, sub := range tt.wantReasonSubs {
				if !strings.Contains(gotReason, sub) {
					t.Errorf("IsCompatibleWithWorkUnit() reason = %q, want substring %q", gotReason, sub)
				}
			}
		})
	}
}

func TestKubernetesInjectOnJobSetCreation(t *testing.T) {
	k8s := &Kubernetes{}
	ctx := context.Background()

	t.Run("CPU job with init container and PVC volume", func(t *testing.T) {
		wu := baseK8sWorkUnit(&epb.KubernetesJob{
			Name: "cpu-job",
			Spec: &epb.ExecutableSpec{
				Resources: &epb.ResourceSet{
					Resources: &epb.ResourceSet_CpuResources{
						CpuResources: &epb.CpuResources{
							CpuMillicores:      2000,
							LimitCpuMillicores: 4000,
							MemoryBytes:        8 << 30,
						},
					},
					EphemeralStorageBytes: 10 << 30,
				},
			},
			InitContainers: []*epb.ExecutableSpec{
				{
					Resources: &epb.ResourceSet{
						Resources: &epb.ResourceSet_CpuResources{
							CpuResources: &epb.CpuResources{CpuMillicores: 500, MemoryBytes: 1 << 30},
						},
					},
				},
			},
			Volumes: []*epb.Volume{
				{Name: "data", Source: &epb.Volume_PersistentVolumeClaim{PersistentVolumeClaim: &epb.PersistentVolumeClaimVolumeSource{ClaimName: "pvc-1"}}},
			},
		})
		js := baseK8sJobSet("cpu-job", 1)
		js.Spec.ReplicatedJobs[0].Template.Spec.Template.Spec.InitContainers = []corev1.Container{{Name: "init"}}

		got, err := k8s.InjectOnJobSetCreation(ctx, wu, js)
		if err != nil {
			t.Fatalf("InjectOnJobSetCreation() unexpected error: %v", err)
		}

		want := js.DeepCopy()
		want.Spec.ReplicatedJobs[0].Template.Spec.Template.Spec.Containers[0].Resources = corev1.ResourceRequirements{
			Requests: corev1.ResourceList{
				corev1.ResourceCPU:              resource.MustParse("2000m"),
				corev1.ResourceMemory:           resource.MustParse("8589934592"),
				corev1.ResourceEphemeralStorage: resource.MustParse("10737418240"),
			},
			Limits: corev1.ResourceList{
				corev1.ResourceCPU:              resource.MustParse("4000m"),
				corev1.ResourceMemory:           resource.MustParse("8589934592"),
				corev1.ResourceEphemeralStorage: resource.MustParse("10737418240"),
			},
		}
		want.Spec.ReplicatedJobs[0].Template.Spec.Template.Spec.InitContainers[0].Resources = corev1.ResourceRequirements{
			Requests: corev1.ResourceList{
				corev1.ResourceCPU:    resource.MustParse("500m"),
				corev1.ResourceMemory: resource.MustParse("1073741824"),
			},
			Limits: corev1.ResourceList{
				corev1.ResourceMemory: resource.MustParse("1073741824"),
			},
		}

		if diff := cmp.Diff(want, got); diff != "" {
			t.Errorf("InjectOnJobSetCreation() mismatch (-want +got):\n%s", diff)
		}
	})

	t.Run("single-node GPU job injects nvidia.com/gpu without GKE nodeSelector", func(t *testing.T) {
		wu := baseK8sWorkUnit(&epb.KubernetesJob{
			Name: "gpu-job",
			Spec: &epb.ExecutableSpec{
				Resources: &epb.ResourceSet{
					Resources: &epb.ResourceSet_GpuResources{
						GpuResources: &epb.GpuResources{Type: "H100", Count: 2},
					},
				},
			},
		})
		js := baseK8sJobSet("gpu-job", 1)

		got, err := k8s.InjectOnJobSetCreation(ctx, wu, js)
		if err != nil {
			t.Fatalf("InjectOnJobSetCreation() unexpected error: %v", err)
		}

		want := js.DeepCopy()
		want.Spec.ReplicatedJobs[0].Replicas = 1
		want.Spec.ReplicatedJobs[0].Template.Spec.Parallelism = ptr.To[int32](1)
		want.Spec.ReplicatedJobs[0].Template.Spec.Completions = ptr.To[int32](1)
		want.Spec.ReplicatedJobs[0].Template.Spec.CompletionMode = ptr.To(batchv1.IndexedCompletion)
		want.Spec.ReplicatedJobs[0].Template.Spec.Template.Spec.Containers[0].Resources = corev1.ResourceRequirements{
			Requests: corev1.ResourceList{
				corev1.ResourceCPU:    resource.MustParse("2000m"),
				corev1.ResourceMemory: resource.MustParse("8589934592"),
			},
			Limits: corev1.ResourceList{
				nvidiaGPUKey: resource.MustParse("2"),
			},
		}

		if diff := cmp.Diff(want, got); diff != "" {
			t.Errorf("InjectOnJobSetCreation() mismatch (-want +got):\n%s", diff)
		}
	})

	t.Run("multi-node GPU job configures indexed completion and network without GKE nodeSelector", func(t *testing.T) {
		wu := baseK8sWorkUnit(&epb.KubernetesJob{
			Name: "trainer",
			Spec: &epb.ExecutableSpec{
				Resources: &epb.ResourceSet{
					Resources: &epb.ResourceSet_GpuResources{
						GpuResources: &epb.GpuResources{Type: "H100", Count: 8},
					},
				},
			},
		})
		js := baseK8sJobSet("trainer", 4)
		js.Spec.Coordinator = &jobsetv1alpha2.Coordinator{
			ReplicatedJob: "trainer",
			JobIndex:      2,
			PodIndex:      0,
		}

		got, err := k8s.InjectOnJobSetCreation(ctx, wu, js)
		if err != nil {
			t.Fatalf("InjectOnJobSetCreation() unexpected error: %v", err)
		}

		want := js.DeepCopy()
		want.Spec.Network = &jobsetv1alpha2.Network{
			EnableDNSHostnames:       proto.Bool(true),
			Subdomain:                "test-jobset",
			PublishNotReadyAddresses: proto.Bool(true),
		}
		want.Spec.Coordinator = &jobsetv1alpha2.Coordinator{
			ReplicatedJob: "trainer",
			JobIndex:      0,
			PodIndex:      2,
		}
		want.Spec.ReplicatedJobs[0].Replicas = 1
		want.Spec.ReplicatedJobs[0].Template.Spec.Parallelism = ptr.To[int32](4)
		want.Spec.ReplicatedJobs[0].Template.Spec.Completions = ptr.To[int32](4)
		want.Spec.ReplicatedJobs[0].Template.Spec.CompletionMode = ptr.To(batchv1.IndexedCompletion)
		want.Spec.ReplicatedJobs[0].Template.Spec.Template.Spec.Containers[0].Resources = corev1.ResourceRequirements{
			Requests: corev1.ResourceList{
				corev1.ResourceCPU:    resource.MustParse("8000m"),
				corev1.ResourceMemory: resource.MustParse("34359738368"),
			},
			Limits: corev1.ResourceList{
				nvidiaGPUKey: resource.MustParse("8"),
			},
		}

		if diff := cmp.Diff(want, got); diff != "" {
			t.Errorf("InjectOnJobSetCreation() mismatch (-want +got):\n%s", diff)
		}
		if _, hasGKE := got.Spec.ReplicatedJobs[0].Template.Spec.Template.Spec.NodeSelector[nvidiaNodeSelectorKey]; hasGKE {
			t.Errorf("unexpected GKE nodeSelector %q injected on kubernetes environment", nvidiaNodeSelectorKey)
		}
	})

	t.Run("errors on incompatible or malformed inputs", func(t *testing.T) {
		tests := []struct {
			name       string
			workUnit   *epb.WorkUnit
			jobSet     *jobsetv1alpha2.JobSet
			wantErrSub string
		}{
			{
				name:       "missing jobset in work unit",
				workUnit:   &epb.WorkUnit{},
				jobSet:     baseK8sJobSet("job1", 1),
				wantErrSub: "work unit does not contain a jobset",
			},
			{
				name: "direct TPU injection rejected",
				workUnit: baseK8sWorkUnit(&epb.KubernetesJob{
					Name: "tpu-job",
					Spec: &epb.ExecutableSpec{
						Resources: &epb.ResourceSet{
							Resources: &epb.ResourceSet_TpuResources{
								TpuResources: &epb.TpuResources{Type: "tpu-v6e-slice", Topology: "2x2"},
							},
						},
					},
				}),
				jobSet:     baseK8sJobSet("tpu-job", 1),
				wantErrSub: `require the "gke" execution environment`,
			},
			{
				name: "direct GCS volume injection rejected",
				workUnit: baseK8sWorkUnit(&epb.KubernetesJob{
					Name: "gcs-job",
					Spec: &epb.ExecutableSpec{
						Resources: &epb.ResourceSet{
							Resources: &epb.ResourceSet_CpuResources{
								CpuResources: &epb.CpuResources{CpuMillicores: 1000, MemoryBytes: 1 << 30},
							},
						},
					},
					Volumes: []*epb.Volume{
						{Name: "gcs-vol", Source: &epb.Volume_Gcs{Gcs: &epb.GcsVolumeSource{Bucket: "b"}}},
					},
				}),
				jobSet:     baseK8sJobSet("gcs-job", 1),
				wantErrSub: "gcsfuse.csi.storage.gke.io",
			},
			{
				name: "job not found in jobset",
				workUnit: baseK8sWorkUnit(&epb.KubernetesJob{
					Name: "missing-job",
					Spec: &epb.ExecutableSpec{
						Resources: &epb.ResourceSet{
							Resources: &epb.ResourceSet_CpuResources{
								CpuResources: &epb.CpuResources{CpuMillicores: 1000, MemoryBytes: 1 << 30},
							},
						},
					},
				}),
				jobSet:     baseK8sJobSet("other-job", 1),
				wantErrSub: "not found in jobset",
			},
		}

		for _, tt := range tests {
			t.Run(tt.name, func(t *testing.T) {
				_, err := k8s.InjectOnJobSetCreation(ctx, tt.workUnit, tt.jobSet)
				if err == nil {
					t.Fatalf("InjectOnJobSetCreation() expected error containing %q, got nil", tt.wantErrSub)
				}
				if !strings.Contains(err.Error(), tt.wantErrSub) {
					t.Errorf("InjectOnJobSetCreation() error = %q, want substring %q", err.Error(), tt.wantErrSub)
				}
			})
		}
	})
}

func TestKubernetesInjectOnExperimentAndWorkUnitCreation(t *testing.T) {
	k8s := &Kubernetes{}
	ctx := context.Background()

	origExp := &epb.Experiment{
		Urls: []*epb.Url{{Url: "https://example.com/exp", DisplayName: "Custom"}},
	}
	wantExp := proto.Clone(origExp).(*epb.Experiment)
	gotExp, err := k8s.InjectOnExperimentCreation(ctx, nil, origExp)
	if err != nil {
		t.Fatalf("InjectOnExperimentCreation() unexpected error: %v", err)
	}
	if diff := cmp.Diff(wantExp, gotExp, protocmp.Transform()); diff != "" {
		t.Errorf("InjectOnExperimentCreation() mismatch (-want +got):\n%s", diff)
	}

	origWU := &epb.WorkUnit{
		Urls: []*epb.Url{{Url: "https://example.com/wu", DisplayName: "Custom WU"}},
	}
	wantWU := proto.Clone(origWU).(*epb.WorkUnit)
	gotWU, err := k8s.InjectOnWorkUnitCreation(ctx, nil, origWU)
	if err != nil {
		t.Fatalf("InjectOnWorkUnitCreation() unexpected error: %v", err)
	}
	if diff := cmp.Diff(wantWU, gotWU, protocmp.Transform()); diff != "" {
		t.Errorf("InjectOnWorkUnitCreation() mismatch (-want +got):\n%s", diff)
	}
}
