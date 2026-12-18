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
	"testing"

	"github.com/google/go-cmp/cmp"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	kueuev1beta2 "sigs.k8s.io/kueue/apis/kueue/v1beta2"
)

func resList(pairs map[corev1.ResourceName]string) corev1.ResourceList {
	out := make(corev1.ResourceList, len(pairs))
	for k, v := range pairs {
		out[k] = resource.MustParse(v)
	}
	return out
}

func makeContainer(name string, req, lim map[corev1.ResourceName]string, sidecar bool) corev1.Container {
	c := corev1.Container{
		Name: name,
		Resources: corev1.ResourceRequirements{
			Requests: resList(req),
			Limits:   resList(lim),
		},
	}
	if sidecar {
		always := corev1.ContainerRestartPolicyAlways
		c.RestartPolicy = &always
	}
	return c
}

func quantityCmpOpt() cmp.Option {
	return cmp.Comparer(func(a, b resource.Quantity) bool { return a.Cmp(b) == 0 })
}

func TestExtractPodTemplateDemand(t *testing.T) {
	gcsOverhead, err := defaultTestConfig(t).GCSFuseOverhead()
	if err != nil {
		t.Fatalf("GCSFuseOverhead() error = %v", err)
	}

	tests := []struct {
		name     string
		tmpl     corev1.PodTemplateSpec
		overhead corev1.ResourceList
		want     corev1.ResourceList
	}{
		{
			name: "use limits as missing requests including GPU in limits only and explicit zero request",
			tmpl: corev1.PodTemplateSpec{
				Spec: corev1.PodSpec{
					Containers: []corev1.Container{
						makeContainer("trainer",
							map[corev1.ResourceName]string{corev1.ResourceCPU: "500m", corev1.ResourceEphemeralStorage: "0"},
							map[corev1.ResourceName]string{corev1.ResourceCPU: "2", corev1.ResourceMemory: "4Gi", corev1.ResourceEphemeralStorage: "10Gi", ResourceNvidiaGPU: "1"},
							false,
						),
					},
				},
			},
			overhead: gcsOverhead,
			want: resList(map[corev1.ResourceName]string{
				corev1.ResourceCPU: "500m", corev1.ResourceMemory: "4Gi",
				corev1.ResourceEphemeralStorage: "0", ResourceNvidiaGPU: "1",
			}),
		},
		{
			name: "KEP-753 native sidecars with standard init peak and PodSpec overhead",
			tmpl: corev1.PodTemplateSpec{
				Spec: corev1.PodSpec{
					InitContainers: []corev1.Container{
						makeContainer("sidecar-early", map[corev1.ResourceName]string{corev1.ResourceCPU: "1", corev1.ResourceMemory: "1Gi"}, nil, true),
						makeContainer("init-heavy-cpu", nil, map[corev1.ResourceName]string{corev1.ResourceCPU: "5", corev1.ResourceMemory: "512Mi"}, false),
						makeContainer("sidecar-late", map[corev1.ResourceName]string{corev1.ResourceCPU: "2", corev1.ResourceMemory: "2Gi"}, nil, true),
						makeContainer("init-small", map[corev1.ResourceName]string{corev1.ResourceCPU: "1", corev1.ResourceMemory: "1Gi"}, nil, false),
					},
					Containers: []corev1.Container{
						makeContainer("main", map[corev1.ResourceName]string{corev1.ResourceCPU: "2", corev1.ResourceMemory: "4Gi"}, nil, false),
					},
					Overhead: resList(map[corev1.ResourceName]string{corev1.ResourceCPU: "100m", corev1.ResourceMemory: "256Mi"}),
				},
			},
			// steady: (1+2+2)=5c, (1+2+4)=7Gi; init-heavy+early=6c, 1.5Gi; init-small+both=4c, 4Gi; +overhead=6100m, 7424Mi
			want: resList(map[corev1.ResourceName]string{corev1.ResourceCPU: "6100m", corev1.ResourceMemory: "7424Mi"}),
		},
		{
			name: "GCS FUSE annotation true adds configured overhead",
			tmpl: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Annotations: map[string]string{AnnotationGCSFuseVolumes: "true"}},
				Spec: corev1.PodSpec{
					Containers: []corev1.Container{
						makeContainer("main", map[corev1.ResourceName]string{corev1.ResourceCPU: "1", corev1.ResourceMemory: "1Gi"}, nil, false),
					},
				},
			},
			overhead: gcsOverhead,
			want: resList(map[corev1.ResourceName]string{
				corev1.ResourceCPU: "1250m", corev1.ResourceMemory: "1280Mi", corev1.ResourceEphemeralStorage: "5Gi",
			}),
		},
		{
			name: "GCS FUSE annotation false does not add overhead",
			tmpl: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Annotations: map[string]string{AnnotationGCSFuseVolumes: "false"}},
				Spec: corev1.PodSpec{
					Containers: []corev1.Container{
						makeContainer("main", map[corev1.ResourceName]string{corev1.ResourceCPU: "1"}, nil, false),
					},
				},
			},
			overhead: gcsOverhead,
			want:     resList(map[corev1.ResourceName]string{corev1.ResourceCPU: "1"}),
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := ExtractPodTemplateDemand(tt.tmpl, tt.overhead)
			if diff := cmp.Diff(tt.want, got, quantityCmpOpt()); diff != "" {
				t.Errorf("ExtractPodTemplateDemand() mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

func TestExtractRunningPodUsage(t *testing.T) {
	tests := []struct {
		name string
		pod  *corev1.Pod
		want corev1.ResourceList
	}{
		{name: "nil pod returns empty list", pod: nil, want: corev1.ResourceList{}},
		{
			name: "never adds GCS FUSE annotation overhead even when annotation is true",
			pod: &corev1.Pod{
				ObjectMeta: metav1.ObjectMeta{Annotations: map[string]string{AnnotationGCSFuseVolumes: "true"}},
				Spec: corev1.PodSpec{
					InitContainers: []corev1.Container{
						makeContainer("gke-gcsfuse-sidecar", map[corev1.ResourceName]string{corev1.ResourceCPU: "250m", corev1.ResourceMemory: "256Mi"}, nil, true),
					},
					Containers: []corev1.Container{
						makeContainer("worker", nil, map[corev1.ResourceName]string{corev1.ResourceCPU: "2", ResourceNvidiaGPU: "1"}, false),
					},
					Overhead: resList(map[corev1.ResourceName]string{corev1.ResourceCPU: "50m"}),
				},
			},
			want: resList(map[corev1.ResourceName]string{corev1.ResourceCPU: "2300m", corev1.ResourceMemory: "256Mi", ResourceNvidiaGPU: "1"}),
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := ExtractRunningPodUsage(tt.pod)
			if diff := cmp.Diff(tt.want, got, quantityCmpOpt()); diff != "" {
				t.Errorf("ExtractRunningPodUsage() mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

func TestExtractAcceleratorKey(t *testing.T) {
	tests := []struct {
		name     string
		selector map[string]string
		demand   corev1.ResourceList
		want     string
	}{
		{
			name:     "gke-accelerator selector has highest priority",
			selector: map[string]string{LabelGKEAccelerator: "nvidia-l4", LabelGKETPUAccelerator: "tpu-v5-lite-podslice"},
			demand:   resList(map[corev1.ResourceName]string{ResourceGoogleTPU: "4", ResourceNvidiaGPU: "1"}),
			want:     "nvidia-l4",
		},
		{
			name:     "gke-tpu-accelerator selector used when GPU selector blank",
			selector: map[string]string{LabelGKEAccelerator: "   ", LabelGKETPUAccelerator: "tpu-v5-lite-podslice"},
			demand:   resList(map[corev1.ResourceName]string{ResourceNvidiaGPU: "1"}),
			want:     "tpu-v5-lite-podslice",
		},
		{
			name:   "google.com/tpu resource fallback precedes nvidia.com/gpu",
			demand: resList(map[corev1.ResourceName]string{ResourceGoogleTPU: "4", ResourceNvidiaGPU: "1"}),
			want:   "google.com/tpu",
		},
		{
			name:   "nvidia.com/gpu resource fallback",
			demand: resList(map[corev1.ResourceName]string{ResourceNvidiaGPU: "8"}),
			want:   "nvidia.com/gpu",
		},
		{
			name:   "zero GPU and TPU quantities fall back to cpu",
			demand: resList(map[corev1.ResourceName]string{ResourceNvidiaGPU: "0", ResourceGoogleTPU: "0", corev1.ResourceCPU: "4"}),
			want:   "cpu",
		},
		{name: "empty selector and demand fall back to cpu", want: "cpu"},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := ExtractAcceleratorKey(tt.selector, tt.demand); got != tt.want {
				t.Errorf("ExtractAcceleratorKey() = %q, want %q", got, tt.want)
			}
		})
	}
}

func TestClassifyWorkload(t *testing.T) {
	wlWith := func(selector map[string]string, limits map[corev1.ResourceName]string, topo *kueuev1beta2.PodSetTopologyRequest) *kueuev1beta2.Workload {
		return &kueuev1beta2.Workload{
			Spec: kueuev1beta2.WorkloadSpec{
				PodSets: []kueuev1beta2.PodSet{{
					Name:  "main",
					Count: 1,
					Template: corev1.PodTemplateSpec{
						Spec: corev1.PodSpec{
							NodeSelector: selector,
							Containers:   []corev1.Container{makeContainer("c", nil, limits, false)},
						},
					},
					TopologyRequest: topo,
				}},
			},
		}
	}

	tests := []struct {
		name string
		wl   *kueuev1beta2.Workload
		want WorkloadKind
	}{
		{name: "nil workload defaults to CPU", wl: nil, want: WorkloadKindCPU},
		{name: "CPU-only workload", wl: wlWith(nil, map[corev1.ResourceName]string{corev1.ResourceCPU: "4"}, nil), want: WorkloadKindCPU},
		{name: "GPU workload declared via limits", wl: wlWith(nil, map[corev1.ResourceName]string{ResourceNvidiaGPU: "1"}, nil), want: WorkloadKindGPU},
		{name: "TPU request classifies as Level3Only", wl: wlWith(nil, map[corev1.ResourceName]string{ResourceGoogleTPU: "4"}, nil), want: WorkloadKindLevel3Only},
		{name: "any gke-tpu-* nodeSelector classifies as Level3Only", wl: wlWith(map[string]string{"cloud.google.com/gke-tpu-topology": "2x2"}, nil, nil), want: WorkloadKindLevel3Only},
		{name: "TopologyRequest overrides GPU into Level3Only", wl: wlWith(nil, map[corev1.ResourceName]string{ResourceNvidiaGPU: "8"}, &kueuev1beta2.PodSetTopologyRequest{}), want: WorkloadKindLevel3Only},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := ClassifyWorkload(tt.wl); got != tt.want {
				t.Errorf("ClassifyWorkload() = %q, want %q", got, tt.want)
			}
		})
	}
}

func TestExtractWorkloadDemand(t *testing.T) {
	gcsOverhead, err := defaultTestConfig(t).GCSFuseOverhead()
	if err != nil {
		t.Fatalf("GCSFuseOverhead() error = %v", err)
	}

	t.Run("nil workload", func(t *testing.T) {
		got := ExtractWorkloadDemand(nil, gcsOverhead)
		want := WorkloadDemand{Total: corev1.ResourceList{}, AcceleratorKey: "cpu", Kind: WorkloadKindCPU}
		if diff := cmp.Diff(want, got, quantityCmpOpt()); diff != "" {
			t.Errorf("ExtractWorkloadDemand(nil) mismatch (-want +got):\n%s", diff)
		}
	})

	t.Run("multi-podset aggregation, scaling, GCS FUSE overhead, and defensive selector clone", func(t *testing.T) {
		workerSelector := map[string]string{LabelGKEAccelerator: "nvidia-l4"}
		wl := &kueuev1beta2.Workload{
			Spec: kueuev1beta2.WorkloadSpec{
				PodSets: []kueuev1beta2.PodSet{
					{
						Name:  "coordinator",
						Count: 1,
						Template: corev1.PodTemplateSpec{
							Spec: corev1.PodSpec{Containers: []corev1.Container{makeContainer("coord", map[corev1.ResourceName]string{corev1.ResourceCPU: "1"}, nil, false)}},
						},
					},
					{
						Name:  "workers",
						Count: 3,
						Template: corev1.PodTemplateSpec{
							ObjectMeta: metav1.ObjectMeta{Annotations: map[string]string{AnnotationGCSFuseVolumes: "true"}},
							Spec: corev1.PodSpec{
								NodeSelector: workerSelector,
								Containers: []corev1.Container{
									makeContainer("trainer", map[corev1.ResourceName]string{corev1.ResourceCPU: "2", corev1.ResourceMemory: "1Gi"}, map[corev1.ResourceName]string{ResourceNvidiaGPU: "2"}, false),
								},
							},
						},
					},
					{
						Name:  "scaled-to-zero",
						Count: 0,
						Template: corev1.PodTemplateSpec{
							Spec: corev1.PodSpec{Containers: []corev1.Container{makeContainer("unused", map[corev1.ResourceName]string{corev1.ResourceCPU: "99"}, nil, false)}},
						},
					},
				},
			},
		}

		got := ExtractWorkloadDemand(wl, gcsOverhead)
		workerSelector[LabelGKEAccelerator] = "mutated"

		want := WorkloadDemand{
			PodSets: []PodSetDemand{
				{
					Name: "coordinator", Count: 1, AcceleratorKey: "cpu",
					PerPod: resList(map[corev1.ResourceName]string{corev1.ResourceCPU: "1"}),
					Total:  resList(map[corev1.ResourceName]string{corev1.ResourceCPU: "1"}),
				},
				{
					Name: "workers", Count: 3, AcceleratorKey: "nvidia-l4",
					PerPod:       resList(map[corev1.ResourceName]string{corev1.ResourceCPU: "2250m", corev1.ResourceMemory: "1280Mi", corev1.ResourceEphemeralStorage: "5Gi", ResourceNvidiaGPU: "2"}),
					Total:        resList(map[corev1.ResourceName]string{corev1.ResourceCPU: "6750m", corev1.ResourceMemory: "3840Mi", corev1.ResourceEphemeralStorage: "15Gi", ResourceNvidiaGPU: "6"}),
					NodeSelector: map[string]string{LabelGKEAccelerator: "nvidia-l4"},
				},
				{
					Name: "scaled-to-zero", Count: 0, AcceleratorKey: "cpu",
					PerPod: resList(map[corev1.ResourceName]string{corev1.ResourceCPU: "99"}),
					Total:  corev1.ResourceList{},
				},
			},
			Total:          resList(map[corev1.ResourceName]string{corev1.ResourceCPU: "7750m", corev1.ResourceMemory: "3840Mi", corev1.ResourceEphemeralStorage: "15Gi", ResourceNvidiaGPU: "6"}),
			AcceleratorKey: "nvidia-l4",
			Kind:           WorkloadKindGPU,
		}
		if diff := cmp.Diff(want, got, quantityCmpOpt()); diff != "" {
			t.Errorf("ExtractWorkloadDemand() mismatch (-want +got):\n%s", diff)
		}
	})
}
