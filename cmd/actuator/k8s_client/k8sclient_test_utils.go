// Copyright 2025 Google LLC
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
	"context"
	"errors"
	"testing"
	"time"

	"k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	dynamicfake "k8s.io/client-go/dynamic/fake"
	kubernetesfake "k8s.io/client-go/kubernetes/fake"
	esspb "xmanager_cloud/api/protos/experiment"
	preconditionsvalidator "xmanager_cloud/cmd/actuator/k8s_client/preconditions_validator"
	"xmanager_cloud/internal/storage"
)

var testTime = time.Date(2025, time.November, 26, 9, 32, 58, 0, time.UTC)

type alwaysPassingPreconditionsValidator struct{}

func (m *alwaysPassingPreconditionsValidator) IsActuationRequestValid(ctx context.Context, target string, operationTime time.Time, jobSetUnstructured *unstructured.Unstructured) (bool, error) {
	return true, nil
}
func (m *alwaysPassingPreconditionsValidator) IsExecutionIDAligned(ctx context.Context, target string, jobSetUnstructured *unstructured.Unstructured) (bool, error) {
	return true, nil
}
func (m *alwaysPassingPreconditionsValidator) ValidateJobSetManifest(jobSetUnstructured *unstructured.Unstructured) error {
	return nil
}

type alwaysFailingPreconditionsValidator struct{}

func (m *alwaysFailingPreconditionsValidator) IsActuationRequestValid(ctx context.Context, target string, operationTime time.Time, jobSetUnstructured *unstructured.Unstructured) (bool, error) {
	return false, nil
}
func (m *alwaysFailingPreconditionsValidator) IsExecutionIDAligned(ctx context.Context, target string, jobSetUnstructured *unstructured.Unstructured) (bool, error) {
	return false, nil
}
func (m *alwaysFailingPreconditionsValidator) ValidateJobSetManifest(jobSetUnstructured *unstructured.Unstructured) error {
	return errors.New("precondition failed")
}

func setupTestClient(createNewNamespaces bool, validator preconditionsvalidator.Validator) (context.Context, *Client, *dynamicfake.FakeDynamicClient) {
	ctx := context.Background()
	scheme := runtime.NewScheme()
	dynamicClient := dynamicfake.NewSimpleDynamicClientWithCustomListKinds(scheme, map[schema.GroupVersionResource]string{
		JobSetGVR:        "JobSetList",
		KueueWorkloadGVR: "WorkloadList",
	})
	client := &Client{
		clientset:     kubernetesfake.NewSimpleClientset(),
		dynamicClient: dynamicClient,
		storage: &storage.MockStorage{
			WorkUnitExecution: &esspb.WorkUnitExecution{
				Name:   "experiments/123/workUnits/456/executions/1",
				Status: &esspb.WorkUnitStatus{State: esspb.WorkUnitStatus_INITIALIZING},
			},
		},
		RuntimeConfig:          ActuatorRuntimeConfig{CreateNewNamespaces: createNewNamespaces, DefaultExecutionEnvironment: "gke"},
		preconditionsValidator: validator,
	}
	return ctx, client, dynamicClient
}

func createTestJobSet(ctx context.Context, t *testing.T, client *Client, namespace, target string, labels map[string]string) {
	t.Helper()
	workUnit := &esspb.WorkUnit{
		Name: "work-unit-1",
		Executable: &esspb.Executable{
			SchedulingConstraints: &esspb.SchedulingConstraints{
				QueueName: namespace,
			},
			Type: &esspb.Executable_Jobset{
				Jobset: &esspb.JobSetExecutable{
					Jobs: []*esspb.KubernetesJob{
						{
							Name: "job1",
							Spec: &esspb.ExecutableSpec{
								Resources: &esspb.ResourceSet{
									Resources: &esspb.ResourceSet_CpuResources{
										CpuResources: &esspb.CpuResources{
											CpuMillicores: 100,
											MemoryBytes:   1024,
										},
									},
								},
								DockerImage: "foo/bar",
							},
							Replicas: 1,
						},
					},
				},
			},
		},
	}
	jobSet, err := client.constructJobSet(ctx, workUnit, target, "test-author", namespace, testTime, Priorities{})
	if err != nil {
		t.Fatalf("constructJobSet failed: %v", err)
	}
	if len(labels) > 0 {
		if jobSet.Labels == nil {
			jobSet.Labels = make(map[string]string)
		}
		for k, v := range labels {
			jobSet.Labels[k] = v
		}
	}
	jobSet.ObjectMeta.UID = "test-uid"
	jobSetUnstructured, err := jobSetToUnstructured(jobSet)
	if err != nil {
		t.Fatalf("jobSetToUnstructured failed: %v", err)
	}
	_, err = client.dynamicClient.Resource(JobSetGVR).Namespace(namespace).Create(ctx, jobSetUnstructured, v1.CreateOptions{})
	if err != nil {
		t.Fatalf("Creating jobset failed: %v", err)
	}
}
