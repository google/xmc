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

package k8sclient

import (
	"context"
	"errors"
	"fmt"
	"testing"

	"google.golang.org/protobuf/proto"
	timestamppb "google.golang.org/protobuf/types/known/timestamppb"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	dynamicfake "k8s.io/client-go/dynamic/fake"
	clientgotesting "k8s.io/client-go/testing"
	esspb "xmanager_cloud/api/protos/experiment"
	actuatortaskpb "xmanager_cloud/api/protos/task_queue"
	"xmanager_cloud/cmd/actuator/actuationerrors"
	"xmanager_cloud/internal/storage"
	"xmanager_cloud/internal/storage/postgres"
	postgrestest "xmanager_cloud/internal/storage/postgres/testing"
	"xmanager_cloud/internal/validator"
)

const (
	pgTestXID, pgTestWID, pgTestEID = 123, 456, 1
	pgTestTarget                    = "experiments/123/workUnits/456/executions/1"
	pgTestNamespace                 = "test-queue"
)

type pgGuardFixture struct {
	ctx           context.Context
	client        *Client
	dynamicClient *dynamicfake.FakeDynamicClient
	storage       *postgres.Storage
	opName        string
}

func setupPostgresGuardClient(t *testing.T, state esspb.WorkUnitStatus_WorkUnitState, execName string) pgGuardFixture {
	t.Helper()
	ctx, client, dynamicClient := setupTestClient(true, &alwaysPassingPreconditionsValidator{})
	_, essPool := postgrestest.Setup(ctx, t)
	st, err := postgres.NewStorage(essPool)
	if err != nil {
		t.Fatalf("postgres.NewStorage failed: %v", err)
	}
	client.storage = st

	err = st.RunInTransaction(ctx, func(ctx context.Context, tx *storage.Transaction) error {
		if err := tx.Experiments.InsertExperiment(ctx, &esspb.Experiment{
			Name: fmt.Sprintf("experiments/%d", pgTestXID), Status: &esspb.ExperimentStatus{},
		}); err != nil {
			return err
		}
		return tx.WorkUnits.InsertWorkUnit(ctx, &esspb.WorkUnit{
			Name: fmt.Sprintf("experiments/%d/workUnits/%d", pgTestXID, pgTestWID),
			CurrentWorkUnitExecution: &esspb.WorkUnitExecution{
				Name: execName, Status: &esspb.WorkUnitStatus{State: state}, Metadata: &esspb.WorkUnitExecutionMetadata{},
			},
			Executable: &esspb.Executable{SchedulingConstraints: &esspb.SchedulingConstraints{QueueName: pgTestNamespace}},
		})
	})
	if err != nil {
		t.Fatalf("seed postgres work unit failed: %v", err)
	}
	lro, err := st.AddWorkUnitOperation(ctx, pgTestXID, pgTestWID, &esspb.OperationMetadata{})
	if err != nil {
		t.Fatalf("AddWorkUnitOperation failed: %v", err)
	}
	return pgGuardFixture{ctx: ctx, client: client, dynamicClient: dynamicClient, storage: st, opName: lro.GetName()}
}

func pgCreatePayload(target, opName string) *actuatortaskpb.ActuatorPayload {
	cpu := &esspb.ResourceSet{Resources: &esspb.ResourceSet_CpuResources{CpuResources: &esspb.CpuResources{CpuMillicores: 100, MemoryBytes: 1024}}}
	return &actuatortaskpb.ActuatorPayload{
		Target:     proto.String(target),
		CreateTime: timestamppb.New(testTime),
		Metadata:   &actuatortaskpb.Metadata{OperationName: proto.String(opName)},
		Action:     &actuatortaskpb.Action{Action: &actuatortaskpb.Action_Create{Create: &actuatortaskpb.CreateAction{}}},
		WorkUnit: &esspb.WorkUnit{
			Name: "work-unit-1",
			Executable: &esspb.Executable{
				SchedulingConstraints: &esspb.SchedulingConstraints{QueueName: pgTestNamespace},
				Type: &esspb.Executable_Jobset{Jobset: &esspb.JobSetExecutable{
					Jobs: []*esspb.KubernetesJob{{Name: "job1", Replicas: 1, Spec: &esspb.ExecutableSpec{DockerImage: "foo/bar", Resources: cpu}}},
				}},
			},
		},
	}
}

func TestCreateWorkUnit_PostgresParity(t *testing.T) {
	skipCases := []struct {
		name     string
		state    esspb.WorkUnitStatus_WorkUnitState
		execName string
		target   string
	}{
		{name: "STOPPING", state: esspb.WorkUnitStatus_STOPPING, execName: pgTestTarget, target: pgTestTarget},
		{name: "STOPPED", state: esspb.WorkUnitStatus_STOPPED, execName: pgTestTarget, target: pgTestTarget},
		{name: "COMPLETED", state: esspb.WorkUnitStatus_COMPLETED, execName: pgTestTarget, target: pgTestTarget},
		{name: "FAILED", state: esspb.WorkUnitStatus_FAILED, execName: pgTestTarget, target: pgTestTarget},
		{name: "execution_mismatch", state: esspb.WorkUnitStatus_INITIALIZING, execName: "experiments/123/workUnits/456/executions/2", target: pgTestTarget},
		{name: "missing_work_unit", state: esspb.WorkUnitStatus_INITIALIZING, execName: pgTestTarget, target: "experiments/123/workUnits/999/executions/1"},
	}
	for _, tc := range skipCases {
		t.Run("skip_"+tc.name, func(t *testing.T) {
			f := setupPostgresGuardClient(t, tc.state, tc.execName)
			if err := f.client.CreateWorkUnit(f.ctx, pgCreatePayload(tc.target, f.opName)); !errors.Is(err, actuationerrors.ErrCreateSkipped) {
				t.Fatalf("CreateWorkUnit() = %v, want ErrCreateSkipped", err)
			}
			list, err := f.dynamicClient.Resource(JobSetGVR).Namespace(pgTestNamespace).List(f.ctx, metav1.ListOptions{})
			if err != nil || len(list.Items) != 0 {
				t.Errorf("JobSet count = %d (err=%v), want 0", len(list.Items), err)
			}
			xid, wid, oid, _ := validator.ValidateOperationName(f.opName)
			op, err := f.storage.FetchWorkUnitOperation(f.ctx, xid, wid, oid)
			if err != nil || !op.GetDone() || op.GetError() == nil {
				t.Errorf("Operation = (done=%v, err=%v, fetchErr=%v), want done=true with error", op.GetDone(), op.GetError(), err)
			}
		})
	}

	t.Run("post_create_stop_deletes_by_uid", func(t *testing.T) {
		f := setupPostgresGuardClient(t, esspb.WorkUnitStatus_INITIALIZING, pgTestTarget)
		const wantUID types.UID = "pg-race-uid-7"
		f.dynamicClient.PrependReactor("create", "jobsets", func(action clientgotesting.Action) (bool, runtime.Object, error) {
			action.(clientgotesting.CreateAction).GetObject().(*unstructured.Unstructured).SetUID(wantUID)
			if err := f.storage.RunInTransaction(f.ctx, func(ctx context.Context, tx *storage.Transaction) error {
				return tx.WorkUnits.UpdateCurrentWorkUnitExecution(ctx, pgTestXID, pgTestWID, pgTestEID, &esspb.WorkUnitExecution{
					Name: pgTestTarget, Status: &esspb.WorkUnitStatus{State: esspb.WorkUnitStatus_STOPPED}, Metadata: &esspb.WorkUnitExecutionMetadata{},
				})
			}); err != nil {
				t.Fatalf("UpdateCurrentWorkUnitExecution failed: %v", err)
			}
			return false, nil, nil
		})
		var gotDeleteUID types.UID
		f.dynamicClient.PrependReactor("delete", "jobsets", func(action clientgotesting.Action) (bool, runtime.Object, error) {
			if opts := action.(clientgotesting.DeleteAction).GetDeleteOptions(); opts.Preconditions != nil && opts.Preconditions.UID != nil {
				gotDeleteUID = *opts.Preconditions.UID
			}
			return false, nil, nil
		})
		if err := f.client.CreateWorkUnit(f.ctx, pgCreatePayload(pgTestTarget, f.opName)); !errors.Is(err, actuationerrors.ErrCreateSkipped) {
			t.Fatalf("CreateWorkUnit() = %v, want ErrCreateSkipped", err)
		}
		if gotDeleteUID != wantUID {
			t.Errorf("delete Preconditions.UID = %q, want %q", gotDeleteUID, wantUID)
		}
		list, err := f.dynamicClient.Resource(JobSetGVR).Namespace(pgTestNamespace).List(f.ctx, metav1.ListOptions{})
		if err != nil || len(list.Items) != 0 {
			t.Errorf("JobSet count = %d (err=%v), want 0", len(list.Items), err)
		}
	})

	t.Run("duplicate_create_succeeds", func(t *testing.T) {
		f := setupPostgresGuardClient(t, esspb.WorkUnitStatus_INITIALIZING, pgTestTarget)
		payload := pgCreatePayload(pgTestTarget, f.opName)
		if err := f.client.CreateWorkUnit(f.ctx, payload); err != nil {
			t.Fatalf("first CreateWorkUnit() failed: %v", err)
		}
		if err := f.client.CreateWorkUnit(f.ctx, payload); err != nil {
			t.Fatalf("duplicate CreateWorkUnit() failed: %v", err)
		}
		list, err := f.dynamicClient.Resource(JobSetGVR).Namespace(pgTestNamespace).List(f.ctx, metav1.ListOptions{})
		if err != nil || len(list.Items) != 1 {
			t.Errorf("JobSet count = %d (err=%v), want 1", len(list.Items), err)
		}
	})
}
