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

package server_test

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"testing"

	"github.com/google/go-cmp/cmp"
	"github.com/tink-crypto/tink-go/v2/jwt"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"
	msgpb "xmanager_cloud/api/protos/experiment"
	xidmsgpb "xmanager_cloud/api/protos/xid"
	"xmanager_cloud/cmd/experiment_state_server/config"
	"xmanager_cloud/cmd/experiment_state_server/server"
	"xmanager_cloud/internal/auth"
	"xmanager_cloud/internal/experiment"
	"xmanager_cloud/internal/experiment/experimenttest"
	"xmanager_cloud/internal/prototest"
	"xmanager_cloud/internal/security/securitytest"
	"xmanager_cloud/internal/storage"
	storagetest "xmanager_cloud/internal/storage/testing"
	tq "xmanager_cloud/internal/task_queue"
	"xmanager_cloud/internal/task_queue_redis/redisclient"
	dbstoretest "xmanager_cloud/pkg/components/store/dbstore/testing"
)

const integrationStudyControllerGSA = "study-controller@example.iam.gserviceaccount.com"

type staticAuthorizer struct {
	email string
}

func (a staticAuthorizer) AuthenticateUserFromContext(context.Context) (string, string, error) {
	return a.email, "uid", nil
}

func (a staticAuthorizer) IsUserAuthorized(context.Context, string, *xidmsgpb.XidAcls, auth.Role) (bool, error) {
	return true, nil
}

func (a staticAuthorizer) IsUserAuthorizedForChart(context.Context, string, *xidmsgpb.XidAcls) (bool, error) {
	return true, nil
}

type allowAllXidClient struct {
	xidmsgpb.XidServiceClient
}

func (allowAllXidClient) CheckUserAuthorization(context.Context, *xidmsgpb.CheckUserAuthorizationRequest, ...grpc.CallOption) (*xidmsgpb.CheckUserAuthorizationResponse, error) {
	return &xidmsgpb.CheckUserAuthorizationResponse{Authorized: proto.Bool(true)}, nil
}

func integrationExecutable() *msgpb.Executable {
	return &msgpb.Executable{
		SchedulingConstraints: &msgpb.SchedulingConstraints{QueueName: "test-queue"},
		Type: &msgpb.Executable_Jobset{
			Jobset: &msgpb.JobSetExecutable{
				Jobs: []*msgpb.KubernetesJob{{
					Name:     "test-job",
					Replicas: 1,
					Spec: &msgpb.ExecutableSpec{
						DockerImage: "test-image",
						Resources: &msgpb.ResourceSet{
							Resources: &msgpb.ResourceSet_CpuResources{
								CpuResources: &msgpb.CpuResources{
									CpuMillicores: 1000,
									MemoryBytes:   1024 * 1024 * 1024,
								},
							},
						},
					},
				}},
			},
		},
	}
}

func newIntegrationServer(t *testing.T, st storage.Storage, email string, actuator server.WorkUnitActuator) *server.Server {
	t.Helper()
	srv, err := server.New(server.Params{
		Config:                  &config.Config{DefaultExecutionEnvironment: "gke"},
		Storage:                 st,
		Authorizer:              staticAuthorizer{email: email},
		XidClient:               allowAllXidClient{},
		WorkUnitActuator:        actuator,
		StudyReconcilePublisher: redisclient.NewFakeClient(),
	})
	if err != nil {
		t.Fatalf("server.New() failed: %v", err)
	}
	return srv
}

func newRealTaskQueueClient(ctx context.Context, t *testing.T, signer func() (jwt.Signer, error), tokenErr error, fakeRedis *redisclient.FakeClient) *tq.Client {
	t.Helper()
	if signer == nil {
		signer = securitytest.MustCreateTestSigner(t)
	}
	tp := tq.TokenProviderFunc(func(context.Context, string, string) (string, error) {
		if tokenErr != nil {
			return "", tokenErr
		}
		return "integration-oidc-token", nil
	})
	c, err := tq.New(ctx, "test-project", "sa@test.iam.gserviceaccount.com", "https://actuator.local", "https://actuator.local", signer, 3600, "", tq.WithTokenProvider(tp), tq.WithRedisPublisher(fakeRedis))
	if err != nil {
		t.Fatalf("tq.New() failed: %v", err)
	}
	return c
}

func childStateCountMap(exp *msgpb.Experiment) map[msgpb.WorkUnitStatus_WorkUnitState]int64 {
	got := make(map[msgpb.WorkUnitStatus_WorkUnitState]int64)
	for _, sc := range exp.GetStatus().GetChildStateCounts() {
		got[sc.GetState()] = sc.GetCount()
	}
	return got
}

func assertStoredExecution(ctx context.Context, t *testing.T, st storage.Storage, xid, wid int64, wantState msgpb.WorkUnitStatus_WorkUnitState, wantComplete bool, wantRestartHint bool) {
	t.Helper()
	wu, err := st.FetchWorkUnit(ctx, xid, wid)
	if err != nil {
		t.Fatalf("FetchWorkUnit(%d, %d) failed: %v", xid, wid, err)
	}
	exec := wu.GetCurrentWorkUnitExecution()
	if got := exec.GetStatus().GetState(); got != wantState {
		t.Errorf("work unit %d state = %v, want %v", wid, got, wantState)
	}
	if got := exec.GetCompleteTime() != nil; got != wantComplete {
		t.Errorf("work unit %d complete_time set = %t, want %t", wid, got, wantComplete)
	}
	msg := exec.GetStatus().GetSystemMessage()
	if msg.GetSeverity() != msgpb.StructuredMessage_FATAL {
		t.Errorf("work unit %d system_message severity = %v, want FATAL", wid, msg.GetSeverity())
	}
	hasRestart := strings.Contains(strings.ToLower(msg.GetUserFacingText()), "restart")
	if hasRestart != wantRestartHint {
		t.Errorf("work unit %d system_message %q restart hint = %t, want %t", wid, msg.GetUserFacingText(), hasRestart, wantRestartHint)
	}
}

func TestCreateWorkUnit_SchedulingFailure_OnEveryBackend(t *testing.T) {
	const xid = int64(101)
	for _, backend := range dbstoretest.Backends() {
		t.Run(backend.Name, func(t *testing.T) {
			ctx := t.Context()
			st, _ := backend.Open(ctx, t)
			exp := &msgpb.Experiment{
				Name: fmt.Sprintf("experiments/%d", xid), Title: "standard", Creator: "alice@example.com",
				Tags: []string{}, Urls: []*msgpb.Url{}, Resources: []*msgpb.ResourceSet{},
				Status: &msgpb.ExperimentStatus{ActiveState: msgpb.ExperimentStatus_ACTIVE, LaunchState: msgpb.ExperimentStatus_LAUNCHING},
			}
			if _, err := experiment.CreateExperiment(ctx, st, exp); err != nil {
				t.Fatalf("CreateExperiment() failed: %v", err)
			}

			failingSigner := func() (jwt.Signer, error) { return nil, errors.New("no signing key") }
			redisErrClient := redisclient.NewFakeClient()
			redisErrClient.AddMessageError = errors.New("redis write timeout")

			steps := []struct {
				name         string
				wid          int64
				actuator     server.WorkUnitActuator
				wantState    msgpb.WorkUnitStatus_WorkUnitState
				wantComplete bool
				wantCounts   map[msgpb.WorkUnitStatus_WorkUnitState]int64
			}{
				{
					name:         "signing failure transitions to FAILED",
					wid:          1,
					actuator:     newRealTaskQueueClient(ctx, t, failingSigner, nil, redisclient.NewFakeClient()),
					wantState:    msgpb.WorkUnitStatus_FAILED,
					wantComplete: true,
					wantCounts:   map[msgpb.WorkUnitStatus_WorkUnitState]int64{msgpb.WorkUnitStatus_FAILED: 1},
				},
				{
					name:         "token failure transitions to FAILED",
					wid:          2,
					actuator:     newRealTaskQueueClient(ctx, t, nil, errors.New("iam unavailable"), redisclient.NewFakeClient()),
					wantState:    msgpb.WorkUnitStatus_FAILED,
					wantComplete: true,
					wantCounts:   map[msgpb.WorkUnitStatus_WorkUnitState]int64{msgpb.WorkUnitStatus_FAILED: 2},
				},
				{
					name:         "no redis client transitions to FAILED",
					wid:          3,
					actuator:     &tq.Client{},
					wantState:    msgpb.WorkUnitStatus_FAILED,
					wantComplete: true,
					wantCounts:   map[msgpb.WorkUnitStatus_WorkUnitState]int64{msgpb.WorkUnitStatus_FAILED: 3},
				},
				{
					name:         "ambiguous redis write keeps INITIALIZING",
					wid:          4,
					actuator:     newRealTaskQueueClient(ctx, t, nil, nil, redisErrClient),
					wantState:    msgpb.WorkUnitStatus_INITIALIZING,
					wantComplete: false,
					wantCounts: map[msgpb.WorkUnitStatus_WorkUnitState]int64{
						msgpb.WorkUnitStatus_FAILED:       3,
						msgpb.WorkUnitStatus_INITIALIZING: 1,
					},
				},
			}

			for _, step := range steps {
				t.Run(step.name, func(t *testing.T) {
					srv := newIntegrationServer(t, st, "alice@example.com", step.actuator)
					_, err := srv.CreateWorkUnit(ctx, &msgpb.CreateWorkUnitRequest{
						Parent:     fmt.Sprintf("experiments/%d", xid),
						WorkUnitId: step.wid,
						WorkUnit:   &msgpb.WorkUnit{WorkUnitType: msgpb.WorkUnit_STANDARD, Executable: integrationExecutable()},
					})
					if status.Code(err) != codes.Internal {
						t.Fatalf("CreateWorkUnit() = %v, want Internal", err)
					}
					assertStoredExecution(ctx, t, st, xid, step.wid, step.wantState, step.wantComplete, true)
					gotExp, err := st.FetchExperiment(ctx, xid)
					if err != nil {
						t.Fatalf("FetchExperiment() failed: %v", err)
					}
					if diff := cmp.Diff(step.wantCounts, childStateCountMap(gotExp)); diff != "" {
						t.Errorf("experiment child_state_counts mismatch (-want +got):\n%s", diff)
					}
				})
			}
		})
	}
}

func batchTrialRequests(xid int64, trialIDs ...string) *msgpb.BatchCreateWorkUnitsRequest {
	reqs := make([]*msgpb.CreateWorkUnitRequest, len(trialIDs))
	for i, tid := range trialIDs {
		reqs[i] = &msgpb.CreateWorkUnitRequest{
			WorkUnit: &msgpb.WorkUnit{
				WorkUnitType: msgpb.WorkUnit_STANDARD,
				Executable:   integrationExecutable(),
				Parameters:   experimenttest.TrialParameters(),
				TrialId:      tid,
			},
		}
	}
	return &msgpb.BatchCreateWorkUnitsRequest{
		Parent:   fmt.Sprintf("experiments/%d", xid),
		Requests: reqs,
	}
}

func TestBatchCreateWorkUnits_SchedulingFailure_OnEveryBackend(t *testing.T) {
	const xid = int64(202)
	for _, backend := range dbstoretest.Backends() {
		t.Run(backend.Name, func(t *testing.T) {
			ctx := t.Context()
			st, _ := backend.Open(ctx, t)
			hpo := experimenttest.HPOCatalog(map[string]string{"studyControllerServiceAccount": integrationStudyControllerGSA})["hpo"]
			hpo.Dependencies = nil
			hpo.Spec.Dependencies = nil
			if err := storagetest.SeedComponentCatalog(ctx, st, hpo); err != nil {
				t.Fatalf("SeedComponentCatalog(hpo) failed: %v", err)
			}
			study := &msgpb.Experiment{
				Name: fmt.Sprintf("experiments/%d", xid), Title: "study", Creator: "alice@example.com",
				Tags: []string{}, Urls: []*msgpb.Url{}, Resources: []*msgpb.ResourceSet{},
				Status:         &msgpb.ExperimentStatus{ActiveState: msgpb.ExperimentStatus_ACTIVE, LaunchState: msgpb.ExperimentStatus_LAUNCHING},
				ExperimentType: msgpb.Experiment_STUDY,
				TypeConfig: &msgpb.Experiment_StudyConfig{StudyConfig: prototest.Modify(experimenttest.StudyConfig(), func(cfg *msgpb.StudyConfig) {
					cfg.MaxTrialBudget = 6
					cfg.MaxParallelTrials = 2
				})},
			}
			if _, err := experiment.CreateExperiment(ctx, st, study); err != nil {
				t.Fatalf("CreateExperiment(STUDY) failed: %v", err)
			}

			// 1. Definite signing failure on a full parallel batch (2 of 2) moves both trials to FAILED
			//    without a restart hint and frees both max_parallel_trials slots.
			failingSigner := func() (jwt.Signer, error) { return nil, errors.New("no signing key") }
			srv := newIntegrationServer(t, st, integrationStudyControllerGSA, newRealTaskQueueClient(ctx, t, failingSigner, nil, redisclient.NewFakeClient()))
			if _, err := srv.BatchCreateWorkUnits(ctx, batchTrialRequests(xid, "t1", "t2")); status.Code(err) != codes.Internal {
				t.Fatalf("BatchCreateWorkUnits(definite failure) = %v, want Internal", err)
			}
			assertStoredExecution(ctx, t, st, xid, 1, msgpb.WorkUnitStatus_FAILED, true, false)
			assertStoredExecution(ctx, t, st, xid, 2, msgpb.WorkUnitStatus_FAILED, true, false)
			gotExp, err := st.FetchExperiment(ctx, xid)
			if err != nil {
				t.Fatalf("FetchExperiment() failed: %v", err)
			}
			wantAfterDefinite := map[msgpb.WorkUnitStatus_WorkUnitState]int64{msgpb.WorkUnitStatus_FAILED: 2}
			if diff := cmp.Diff(wantAfterDefinite, childStateCountMap(gotExp)); diff != "" {
				t.Errorf("child_state_counts after definite failure mismatch (-want +got):\n%s", diff)
			}

			// 2. Submitting another batch of 2 succeeds in passing max_parallel_trials (proving slots
			//    were freed). Trial 3 fails signing definitely; trial 4 fails Redis write ambiguously.
			realSigner := securitytest.MustCreateTestSigner(t)
			signCalls := 0
			mixedSigner := func() (jwt.Signer, error) {
				signCalls++
				if signCalls == 1 {
					return nil, errors.New("signing key unavailable")
				}
				return realSigner()
			}
			mixedRedis := redisclient.NewFakeClient()
			mixedRedis.AddMessagesErrors = []error{errors.New("redis pipeline timeout")}
			mixedSrv := newIntegrationServer(t, st, integrationStudyControllerGSA, newRealTaskQueueClient(ctx, t, mixedSigner, nil, mixedRedis))
			if _, err := mixedSrv.BatchCreateWorkUnits(ctx, batchTrialRequests(xid, "t3", "t4")); status.Code(err) != codes.Internal {
				t.Fatalf("BatchCreateWorkUnits(mixed failure) = %v, want Internal", err)
			}
			assertStoredExecution(ctx, t, st, xid, 3, msgpb.WorkUnitStatus_FAILED, true, false)
			assertStoredExecution(ctx, t, st, xid, 4, msgpb.WorkUnitStatus_INITIALIZING, false, false)

			gotExp, err = st.FetchExperiment(ctx, xid)
			if err != nil {
				t.Fatalf("FetchExperiment() failed: %v", err)
			}
			wantAfterMixed := map[msgpb.WorkUnitStatus_WorkUnitState]int64{
				msgpb.WorkUnitStatus_FAILED:       3,
				msgpb.WorkUnitStatus_INITIALIZING: 1,
			}
			if diff := cmp.Diff(wantAfterMixed, childStateCountMap(gotExp)); diff != "" {
				t.Errorf("child_state_counts after mixed failure mismatch (-want +got):\n%s", diff)
			}

			// 3. The ambiguous trial (4) still occupies 1 of 2 parallel slots, so a batch of 2 is
			//    rejected with ResourceExhausted while a batch of 1 succeeds.
			healthySrv := newIntegrationServer(t, st, integrationStudyControllerGSA, newRealTaskQueueClient(ctx, t, nil, nil, redisclient.NewFakeClient()))
			if _, err := healthySrv.BatchCreateWorkUnits(ctx, batchTrialRequests(xid, "t5", "t6")); status.Code(err) != codes.ResourceExhausted {
				t.Errorf("BatchCreateWorkUnits(2 trials with 1 ambiguous active) = %v, want ResourceExhausted", err)
			}
			if _, err := healthySrv.BatchCreateWorkUnits(ctx, batchTrialRequests(xid, "t5")); err != nil {
				t.Fatalf("BatchCreateWorkUnits(1 trial in remaining parallel slot) failed: %v", err)
			}
			gotExp, err = st.FetchExperiment(ctx, xid)
			if err != nil {
				t.Fatalf("FetchExperiment() failed: %v", err)
			}
			wantAfterFill := map[msgpb.WorkUnitStatus_WorkUnitState]int64{
				msgpb.WorkUnitStatus_FAILED:       3,
				msgpb.WorkUnitStatus_INITIALIZING: 2,
			}
			if diff := cmp.Diff(wantAfterFill, childStateCountMap(gotExp)); diff != "" {
				t.Errorf("child_state_counts after filling remaining slot mismatch (-want +got):\n%s", diff)
			}
		})
	}
}
