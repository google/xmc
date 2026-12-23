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

package worker

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/google/go-cmp/cmp"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/encoding/protojson"
	"google.golang.org/protobuf/testing/protocmp"
	"google.golang.org/protobuf/types/known/structpb"
	spb "xmanager_cloud/api/protos/experiment"
	taskpb "xmanager_cloud/api/protos/task_queue"
	"xmanager_cloud/internal/experiment/experimenttest"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/redislock"
	"xmanager_cloud/internal/task_queue_redis/redisclient"
	"xmanager_cloud/pkg/study"
)

type hookLease struct{ onRelease func() }

func (l *hookLease) Release(context.Context) error { l.onRelease(); return nil }

type recordingScheduler struct {
	inner StudyReconcileScheduler
	onAdd func()
}

func (s *recordingScheduler) AddDelayedMessage(ctx context.Context, data string, delay time.Duration, dedupKey string) (bool, error) {
	s.onAdd()
	return s.inner.AddDelayedMessage(ctx, data, delay, dedupKey)
}

func (s *recordingScheduler) PostponeDelayedMessage(ctx context.Context, data string, minDelay time.Duration, dedupKey string) (bool, error) {
	s.onAdd()
	return s.inner.PostponeDelayedMessage(ctx, data, minDelay, dedupKey)
}

func (s *recordingScheduler) CancelDelayedMessage(ctx context.Context, dedupKey string) (bool, error) {
	return s.inner.CancelDelayedMessage(ctx, dedupKey)
}

type fakeExperimentReader struct {
	exp       *spb.Experiment
	err       error
	gotName   string
	workUnits []*spb.WorkUnit
	listErr   error
	listCalls int
	batchReqs []*spb.BatchCreateWorkUnitsRequest
	batchErr  error
	batchFn   func(context.Context, *spb.BatchCreateWorkUnitsRequest) (*spb.BatchCreateWorkUnitsResponse, error)
}

func (f *fakeExperimentReader) GetExperiment(_ context.Context, name string) (*spb.Experiment, error) {
	f.gotName = name
	if f.err != nil {
		return nil, f.err
	}
	return f.exp, nil
}

func (f *fakeExperimentReader) ListWorkUnits(_ context.Context, _ string) ([]*spb.WorkUnit, error) {
	f.listCalls++
	if f.listErr != nil {
		return nil, f.listErr
	}
	return f.workUnits, nil
}

func (f *fakeExperimentReader) BatchCreateWorkUnits(ctx context.Context, req *spb.BatchCreateWorkUnitsRequest) (*spb.BatchCreateWorkUnitsResponse, error) {
	f.batchReqs = append(f.batchReqs, req)
	if f.batchFn != nil {
		return f.batchFn(ctx, req)
	}
	if f.batchErr != nil {
		return nil, f.batchErr
	}
	return &spb.BatchCreateWorkUnitsResponse{}, nil
}

type fakeStudyEngine struct {
	calls             int
	xid               int64
	cfg               *spb.StudyConfig
	err               error
	onCreate          func()
	suggestCalls      []suggestCall
	suggestions       []study.TrialSuggestion
	suggestErr        error
	suggestFn         func(context.Context, string, int32, string) ([]study.TrialSuggestion, error)
	listTerminalCalls []string
	terminalTrialIDs  map[string]bool
	listTerminalErr   error
	completeCalls     []study.CompleteTrialParams
	completeErr       error
	completeFn        func(context.Context, study.CompleteTrialParams) error
	rpcOrder          []string
}

type suggestCall struct {
	studyName string
	count     int32
	clientID  string
}

func (f *fakeStudyEngine) CreateStudy(_ context.Context, xid int64, cfg *spb.StudyConfig) (string, error) {
	if f.onCreate != nil {
		f.onCreate()
	}
	f.calls++
	f.xid = xid
	f.cfg = cfg
	if f.err != nil {
		return "", f.err
	}
	return fmt.Sprintf("owners/xmc/studies/study-%d", xid), nil
}

func (f *fakeStudyEngine) SuggestTrials(ctx context.Context, studyName string, count int32, clientID string) ([]study.TrialSuggestion, error) {
	f.rpcOrder = append(f.rpcOrder, "suggest")
	f.suggestCalls = append(f.suggestCalls, suggestCall{studyName: studyName, count: count, clientID: clientID})
	if f.suggestFn != nil {
		return f.suggestFn(ctx, studyName, count, clientID)
	}
	if f.suggestErr != nil {
		return nil, f.suggestErr
	}
	return f.suggestions, nil
}

func (f *fakeStudyEngine) ListTerminalTrialIDs(_ context.Context, studyName string) (map[string]bool, error) {
	f.rpcOrder = append(f.rpcOrder, "list")
	f.listTerminalCalls = append(f.listTerminalCalls, studyName)
	if f.listTerminalErr != nil {
		return nil, f.listTerminalErr
	}
	if f.terminalTrialIDs == nil {
		return nil, nil
	}
	cloned := make(map[string]bool, len(f.terminalTrialIDs))
	for k, v := range f.terminalTrialIDs {
		cloned[k] = v
	}
	return cloned, nil
}

func (f *fakeStudyEngine) CompleteTrial(ctx context.Context, params study.CompleteTrialParams) error {
	f.rpcOrder = append(f.rpcOrder, "complete:"+params.TrialID)
	f.completeCalls = append(f.completeCalls, params)
	if f.completeFn != nil {
		return f.completeFn(ctx, params)
	}
	return f.completeErr
}

func TestNewESSReconciler_RejectsNilDependencies(t *testing.T) {
	t.Parallel()
	sched := redisclient.NewFakeClient()
	if _, err := NewESSReconciler(nil, &fakeStudyEngine{}, sched); err == nil {
		t.Fatal("NewESSReconciler(nil, engine, sched) error = nil, want error")
	}
	if _, err := NewESSReconciler(&fakeExperimentReader{}, nil, sched); err == nil {
		t.Fatal("NewESSReconciler(reader, nil, sched) error = nil, want error")
	}
	if _, err := NewESSReconciler(&fakeExperimentReader{}, &fakeStudyEngine{}, nil); err == nil {
		t.Fatal("NewESSReconciler(reader, engine, nil) error = nil, want error")
	}
}

func TestESSReconciler_GateMatrix(t *testing.T) {
	activeStudy := &spb.Experiment{
		Name:           "experiments/42",
		ExperimentType: spb.Experiment_STUDY,
		Status: &spb.ExperimentStatus{
			ActiveState: spb.ExperimentStatus_ACTIVE,
			LaunchState: spb.ExperimentStatus_LAUNCHING,
		},
		TypeConfig: &spb.Experiment_StudyConfig{
			StudyConfig: experimenttest.StudyConfig(),
		},
	}

	tests := []struct {
		name              string
		exp               *spb.Experiment
		err               error
		engineErr         error
		scheduleErr       error
		cancelErr         error
		preScheduled      bool
		wantSuccess       bool
		wantRetry         bool
		wantErrCode       codes.Code
		wantErrIs         []error
		wantEngineCalls   int
		wantScheduleCalls int
		wantCancelCalls   int
		wantDelay         time.Duration
		wantLogs          []string
		wantNoSecret      string
	}{
		{
			name:              "active STUDY schedules then registers in Vizier and ACKs",
			exp:               activeStudy,
			wantSuccess:       true,
			wantEngineCalls:   1,
			wantScheduleCalls: 2,
			wantDelay:         10 * time.Second,
			wantLogs:          []string{"Registered active study in Vizier", "vizier_study=owners/xmc/studies/study-42", "launch_state=LAUNCHING", "max_trial_budget=10"},
		},
		{
			name:              "active STUDY continues when scheduled=false (already pending)",
			exp:               activeStudy,
			preScheduled:      true,
			wantSuccess:       true,
			wantEngineCalls:   1,
			wantScheduleCalls: 2,
			wantDelay:         10 * time.Second,
		},
		{
			name:              "schedule error retries without calling CreateStudy",
			exp:               activeStudy,
			scheduleErr:       errors.New("redis unavailable"),
			wantRetry:         true,
			wantEngineCalls:   0,
			wantScheduleCalls: 2,
			wantDelay:         10 * time.Second,
		},
		{
			name:              "active STUDY transient engine error retries",
			exp:               activeStudy,
			engineErr:         status.Error(codes.Unavailable, "vizier down"),
			wantRetry:         true,
			wantErrCode:       codes.Unavailable,
			wantEngineCalls:   1,
			wantScheduleCalls: 2,
			wantDelay:         10 * time.Second,
		},
		{
			name:              "active STUDY invalid config cancels pending tick and dead-letters once",
			exp:               activeStudy,
			engineErr:         fmt.Errorf("%w: bad param", study.ErrInvalidStudyConfig),
			wantErrIs:         []error{study.ErrInvalidStudyConfig},
			wantEngineCalls:   1,
			wantScheduleCalls: 1,
			wantCancelCalls:   1,
			wantLogs:          []string{"Dropping invalid study config tick"},
		},
		{
			name:              "active STUDY invalid config with cancel error returns original error and logs no secret",
			exp:               activeStudy,
			engineErr:         fmt.Errorf("%w: SECRET_STUDY_CONFIG", study.ErrInvalidStudyConfig),
			cancelErr:         errors.New("redis cancel failed"),
			wantErrIs:         []error{study.ErrInvalidStudyConfig},
			wantEngineCalls:   1,
			wantScheduleCalls: 1,
			wantCancelCalls:   1,
			wantLogs:          []string{"Failed to cancel pending study reconcile tick", "Dropping invalid study config tick"},
			wantNoSecret:      "SECRET_STUDY_CONFIG",
		},
		{
			name:        "STANDARD active experiment is skipped and ACKed",
			exp:         &spb.Experiment{Name: "experiments/42", ExperimentType: spb.Experiment_STANDARD, Status: &spb.ExperimentStatus{ActiveState: spb.ExperimentStatus_ACTIVE}},
			wantSuccess: true,
			wantLogs:    []string{"Skipping study reconcile tick: experiment is not a STUDY", "experiment_type=STANDARD"},
		},
		{
			name:        "UNSPECIFIED experiment type is skipped and ACKed",
			exp:         &spb.Experiment{Name: "experiments/42", Status: &spb.ExperimentStatus{ActiveState: spb.ExperimentStatus_ACTIVE}},
			wantSuccess: true,
			wantLogs:    []string{"Skipping study reconcile tick: experiment is not a STUDY", "experiment_type=EXPERIMENT_TYPE_UNSPECIFIED"},
		},
		{
			name:        "inactive STUDY is skipped and ACKed",
			exp:         &spb.Experiment{Name: "experiments/42", ExperimentType: spb.Experiment_STUDY, Status: &spb.ExperimentStatus{ActiveState: spb.ExperimentStatus_INACTIVE, LaunchState: spb.ExperimentStatus_COMPLETED}},
			wantSuccess: true,
			wantLogs:    []string{"Skipping study reconcile tick: study is not active", "active_state=INACTIVE", "launch_state=COMPLETED"},
		},
		{
			name:        "STUDY with unspecified active state is skipped and ACKed",
			exp:         &spb.Experiment{Name: "experiments/42", ExperimentType: spb.Experiment_STUDY, Status: &spb.ExperimentStatus{ActiveState: spb.ExperimentStatus_ACTIVE_STATE_UNSPECIFIED}},
			wantSuccess: true,
			wantLogs:    []string{"Skipping study reconcile tick: study is not active", "active_state=ACTIVE_STATE_UNSPECIFIED"},
		},
		{
			name:        "STUDY with nil status is skipped and ACKed",
			exp:         &spb.Experiment{Name: "experiments/42", ExperimentType: spb.Experiment_STUDY},
			wantSuccess: true,
			wantLogs:    []string{"Skipping study reconcile tick: study is not active", "active_state=ACTIVE_STATE_UNSPECIFIED"},
		},
		{name: "NotFound is skipped and ACKed without scheduling", err: status.Error(codes.NotFound, "not found"), wantSuccess: true, wantLogs: []string{"Skipping study reconcile tick: experiment not found"}},
		{name: "wrapped NotFound is skipped and ACKed without scheduling", err: fmt.Errorf("wrap: %w", status.Error(codes.NotFound, "not found")), wantSuccess: true, wantLogs: []string{"Skipping study reconcile tick: experiment not found"}},
		{name: "nil experiment schedules 30s fallback tick and retries", exp: nil, wantRetry: true, wantScheduleCalls: 1, wantDelay: 30 * time.Second},
		{
			name:              "Unavailable schedules 30s fallback tick and retries",
			err:               status.Error(codes.Unavailable, "ess restarting"),
			wantRetry:         true,
			wantErrCode:       codes.Unavailable,
			wantScheduleCalls: 1,
			wantDelay:         30 * time.Second,
		},
		{
			name:              "Internal schedules 30s fallback tick and retries",
			err:               status.Error(codes.Internal, "db error"),
			wantRetry:         true,
			wantErrCode:       codes.Internal,
			wantScheduleCalls: 1,
			wantDelay:         30 * time.Second,
		},
		{
			name:              "PermissionDenied schedules 30s fallback tick and retries",
			err:               status.Error(codes.PermissionDenied, "not authorized"),
			wantRetry:         true,
			wantErrCode:       codes.PermissionDenied,
			wantScheduleCalls: 1,
			wantDelay:         30 * time.Second,
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			reader := &fakeExperimentReader{exp: tc.exp, err: tc.err}
			sched := redisclient.NewFakeClient()
			sched.AddDelayedMessageError = tc.scheduleErr
			sched.CancelDelayedMessageError = tc.cancelErr
			if tc.preScheduled {
				sched.DelayedMessages["42"] = redisclient.FakeDelayedMessage{Data: `{"experiment":"experiments/42"}`, Delay: 10 * time.Second, DedupKey: "42"}
			}
			var scheduledBeforeCreate bool
			engine := &fakeStudyEngine{
				err: tc.engineErr,
				onCreate: func() {
					scheduledBeforeCreate = sched.AddDelayedMessageCalls > 0
				},
			}
			reconcile, err := NewESSReconciler(reader, engine, sched)
			if err != nil {
				t.Fatalf("NewESSReconciler() error = %v", err)
			}
			h, err := NewHandler(HandlerParams{
				Locker:    &fakeLocker{lease: &fakeLease{}},
				Reconcile: reconcile,
				Scheduler: sched,
			})
			if err != nil {
				t.Fatalf("NewHandler() error = %v", err)
			}

			var logs bytes.Buffer
			res := h.HandleTask(newLogContext(&logs), "worker-1", `{"experiment":"experiments/42"}`)

			if reader.gotName != "experiments/42" {
				t.Errorf("GetExperiment name = %q, want %q", reader.gotName, "experiments/42")
			}
			if sched.AddDelayedMessageCalls != tc.wantScheduleCalls {
				t.Errorf("AddDelayedMessageCalls = %d, want %d", sched.AddDelayedMessageCalls, tc.wantScheduleCalls)
			}
			if sched.CancelDelayedMessageCalls != tc.wantCancelCalls {
				t.Errorf("CancelDelayedMessageCalls = %d, want %d", sched.CancelDelayedMessageCalls, tc.wantCancelCalls)
			}
			if tc.wantCancelCalls > 0 && tc.cancelErr == nil {
				if _, exists := sched.DelayedMessages["42"]; exists {
					t.Errorf("DelayedMessages[42] still exists after cancel, want removed")
				}
			}
			if tc.wantScheduleCalls > 0 && tc.scheduleErr == nil && tc.wantCancelCalls == 0 {
				stored, ok := sched.DelayedMessages["42"]
				if !ok || stored.DedupKey != "42" || stored.Delay != tc.wantDelay {
					t.Errorf("DelayedMessages[42] = (%+v, ok=%v), want DedupKey=42 Delay=%v", stored, ok, tc.wantDelay)
				}
				var gotPayload taskpb.StudyReconcilePayload
				if err := protojson.Unmarshal([]byte(stored.Data), &gotPayload); err != nil {
					t.Errorf("unmarshal scheduled payload %q: %v", stored.Data, err)
				} else if gotPayload.GetExperiment() != "experiments/42" {
					t.Errorf("scheduled payload experiment = %q, want %q", gotPayload.GetExperiment(), "experiments/42")
				}
			}
			if engine.calls != tc.wantEngineCalls {
				t.Errorf("CreateStudy calls = %d, want %d", engine.calls, tc.wantEngineCalls)
			}
			if tc.wantEngineCalls > 0 {
				if !scheduledBeforeCreate {
					t.Errorf("AddDelayedMessage was not called before CreateStudy")
				}
				if engine.xid != 42 {
					t.Errorf("CreateStudy xid = %d, want 42", engine.xid)
				}
				if diff := cmp.Diff(tc.exp.GetStudyConfig(), engine.cfg, protocmp.Transform()); diff != "" {
					t.Errorf("CreateStudy cfg mismatch (-want +got):\n%s", diff)
				}
			}
			if res.ShouldBeRetried != tc.wantRetry || res.WasRunSuccessful != tc.wantSuccess {
				t.Errorf("HandleTask() = %+v, want retry=%v success=%v", res, tc.wantRetry, tc.wantSuccess)
			}
			if tc.wantErrCode != codes.OK && status.Code(res.Error) != tc.wantErrCode {
				t.Errorf("HandleTask() error code = %v, want %v (err=%v)", status.Code(res.Error), tc.wantErrCode, res.Error)
			}
			for _, wantErr := range tc.wantErrIs {
				if !errors.Is(res.Error, wantErr) {
					t.Errorf("HandleTask() error = %v, want errors.Is(%v)", res.Error, wantErr)
				}
			}
			for _, wantLog := range tc.wantLogs {
				if !strings.Contains(logs.String(), wantLog) {
					t.Errorf("logs = %q, want %q", logs.String(), wantLog)
				}
			}
			if tc.wantNoSecret != "" && strings.Contains(logs.String(), tc.wantNoSecret) {
				t.Errorf("logs leaked secret %q: %s", tc.wantNoSecret, logs.String())
			}
		})
	}

	t.Run("ESS error with fallback schedule error joins both errors and retries", func(t *testing.T) {
		essErr := status.Error(codes.Unavailable, "ess down")
		schedErr := errors.New("redis down")
		reader := &fakeExperimentReader{err: essErr}
		sched := redisclient.NewFakeClient()
		sched.AddDelayedMessageError = schedErr
		reconcile, err := NewESSReconciler(reader, &fakeStudyEngine{}, sched)
		if err != nil {
			t.Fatalf("NewESSReconciler() error = %v", err)
		}
		h, _ := NewHandler(HandlerParams{Locker: &fakeLocker{lease: &fakeLease{}}, Reconcile: reconcile, Scheduler: sched})
		res := h.HandleTask(context.Background(), "worker-1", `{"experiment":"experiments/42"}`)
		if !res.ShouldBeRetried {
			t.Fatalf("HandleTask() = %+v, want retry", res)
		}
		if !errors.Is(res.Error, essErr) || !errors.Is(res.Error, schedErr) {
			t.Fatalf("HandleTask() error = %v, want both %v and %v", res.Error, essErr, schedErr)
		}
	})

	t.Run("ESS error and nil experiment schedule 30s fallback after Release", func(t *testing.T) {
		for _, tc := range []struct {
			name string
			exp  *spb.Experiment
			err  error
		}{
			{name: "Unavailable", err: status.Error(codes.Unavailable, "ess down")},
			{name: "nil experiment", exp: nil},
		} {
			t.Run(tc.name, func(t *testing.T) {
				reader := &fakeExperimentReader{exp: tc.exp, err: tc.err}
				sched := redisclient.NewFakeClient()
				var events []string
				recSched := &recordingScheduler{inner: sched, onAdd: func() { events = append(events, "schedule") }}
				lease := &hookLease{onRelease: func() { events = append(events, "release") }}
				reconcile, err := NewESSReconciler(reader, &fakeStudyEngine{}, recSched)
				if err != nil {
					t.Fatalf("NewESSReconciler() error = %v", err)
				}
				h, _ := NewHandler(HandlerParams{Locker: &fakeLocker{lease: lease}, Reconcile: reconcile, Scheduler: recSched})
				expiredCtx, cancel := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
				defer cancel()
				res := h.HandleTask(expiredCtx, "worker-1", `{"experiment":"experiments/42"}`)
				if !res.ShouldBeRetried {
					t.Fatalf("HandleTask() = %+v, want retry", res)
				}
				if diff := cmp.Diff([]string{"release", "schedule"}, events); diff != "" {
					t.Fatalf("event order mismatch (-want +got):\n%s", diff)
				}
				if sched.DelayedMessages["42"].Delay != 30*time.Second {
					t.Fatalf("fallback delay = %v, want 30s", sched.DelayedMessages["42"].Delay)
				}
			})
		}
	})

	t.Run("release failure postpones pending tick past leaseTTL and ErrLeaseLost keeps normal delay", func(t *testing.T) {
		for _, tc := range []struct {
			name       string
			exp        *spb.Experiment
			essErr     error
			prePending bool
			releaseErr error
			wantDelay  time.Duration
			wantOK     bool
		}{
			{name: "release ok keeps 10s", exp: activeStudy, releaseErr: nil, wantDelay: 10 * time.Second, wantOK: true},
			{name: "ErrLeaseLost keeps 10s", exp: activeStudy, releaseErr: redislock.ErrLeaseLost, wantDelay: 10 * time.Second, wantOK: true},
			{name: "active STUDY with pending 10s tick plus transport error postpones to 75s", exp: activeStudy, releaseErr: errors.New("redis connection reset"), wantDelay: defaultLeaseTTL + 5*time.Second, wantOK: true},
			{name: "ESS error with pending 10s tick plus transport error postpones to 75s", essErr: status.Error(codes.Unavailable, "ess down"), prePending: true, releaseErr: errors.New("redis connection reset"), wantDelay: defaultLeaseTTL + 5*time.Second},
		} {
			t.Run(tc.name, func(t *testing.T) {
				reader := &fakeExperimentReader{exp: tc.exp, err: tc.essErr}
				sched := redisclient.NewFakeClient()
				if tc.prePending {
					sched.DelayedMessages["42"] = redisclient.FakeDelayedMessage{Data: `{"experiment":"experiments/42"}`, Delay: 10 * time.Second, DedupKey: "42"}
				}
				reconcile, err := NewESSReconciler(reader, &fakeStudyEngine{}, sched)
				if err != nil {
					t.Fatalf("NewESSReconciler() error = %v", err)
				}
				lease := &fakeLease{releaseFn: func(context.Context) error { return tc.releaseErr }}
				h, _ := NewHandler(HandlerParams{Locker: &fakeLocker{lease: lease}, Reconcile: reconcile, Scheduler: sched})
				res := h.HandleTask(context.Background(), "worker-1", `{"experiment":"experiments/42"}`)
				if res.WasRunSuccessful != tc.wantOK {
					t.Fatalf("HandleTask() = %+v, want WasRunSuccessful=%v", res, tc.wantOK)
				}
				if got := sched.DelayedMessages["42"].Delay; got != tc.wantDelay {
					t.Fatalf("stored DelayedMessages[42].Delay = %v, want %v", got, tc.wantDelay)
				}
			})
		}
	})

	t.Run("pre-arm fails and release fails postpones to >= leaseTTL", func(t *testing.T) {
		reader := &fakeExperimentReader{exp: activeStudy}
		sched := redisclient.NewFakeClient()
		sched.AddDelayedMessageError = errors.New("transient pre-arm error")
		engine := &fakeStudyEngine{}
		reconcile, err := NewESSReconciler(reader, engine, sched)
		if err != nil {
			t.Fatalf("NewESSReconciler() error = %v", err)
		}
		lease := &fakeLease{releaseFn: func(context.Context) error {
			sched.AddDelayedMessageError = nil
			return errors.New("redis connection reset")
		}}
		h, _ := NewHandler(HandlerParams{Locker: &fakeLocker{lease: lease}, Reconcile: reconcile, Scheduler: sched})
		res := h.HandleTask(context.Background(), "worker-1", `{"experiment":"experiments/42"}`)
		if !res.ShouldBeRetried || engine.calls != 0 {
			t.Fatalf("HandleTask() = %+v (engineCalls=%d), want retry without CreateStudy", res, engine.calls)
		}
		if got := sched.DelayedMessages["42"].Delay; got < defaultLeaseTTL || got != defaultLeaseTTL+5*time.Second {
			t.Fatalf("stored DelayedMessages[42].Delay = %v, want %v (>= %v)", got, defaultLeaseTTL+5*time.Second, defaultLeaseTTL)
		}
	})

	t.Run("post-release re-arm runs after lease Release and survives contended race", func(t *testing.T) {
		for _, createErr := range []error{nil, status.Error(codes.Unavailable, "vizier down")} {
			reader := &fakeExperimentReader{exp: activeStudy}
			sched := redisclient.NewFakeClient()
			var released bool
			var events []string
			recSched := &recordingScheduler{
				inner: sched,
				onAdd: func() {
					if released {
						events = append(events, "rearm")
					} else {
						events = append(events, "pre-arm")
					}
				},
			}
			lease := &hookLease{onRelease: func() {
				released = true
				events = append(events, "release")
			}}
			var contendedRes redisclient.TaskResult
			engine := &fakeStudyEngine{
				err: createErr,
				onCreate: func() {
					events = append(events, "create")
					// Simulate promoter firing while lease is held, then another replica hitting contended.
					delete(sched.DelayedMessages, "42")
					contendedH, _ := NewHandler(HandlerParams{
						Locker:    &fakeLocker{err: redislock.ErrNotAcquired},
						Scheduler: recSched,
					})
					contendedRes = contendedH.HandleTask(context.Background(), "worker-2", `{"experiment":"experiments/42"}`)
				},
			}
			reconcile, err := NewESSReconciler(reader, engine, recSched)
			if err != nil {
				t.Fatalf("NewESSReconciler() error = %v", err)
			}
			h, _ := NewHandler(HandlerParams{Locker: &fakeLocker{lease: lease}, Reconcile: reconcile, Scheduler: recSched})
			res := h.HandleTask(context.Background(), "worker-1", `{"experiment":"experiments/42"}`)
			if createErr == nil && (!res.WasRunSuccessful || res.ShouldBeRetried) {
				t.Fatalf("HandleTask() = %+v, want success", res)
			}
			if createErr != nil && !errors.Is(res.Error, createErr) {
				t.Fatalf("HandleTask() error = %v, want %v", res.Error, createErr)
			}
			if !contendedRes.WasRunSuccessful || contendedRes.ShouldBeRetried {
				t.Fatalf("contended HandleTask() = %+v, want ACKed without retry", contendedRes)
			}
			if diff := cmp.Diff([]string{"pre-arm", "create", "release", "rearm"}, events); diff != "" {
				t.Fatalf("event order mismatch (-want +got):\n%s", diff)
			}
			if len(sched.DelayedMessages) != 1 || sched.DelayedMessages["42"].DedupKey != "42" {
				t.Fatalf("DelayedMessages = %+v, want single pending tick for 42", sched.DelayedMessages)
			}
		}
	})

	t.Run("re-arm failure after CreateStudy", func(t *testing.T) {
		rearmErr := errors.New("redis re-arm failed")
		transientErr := status.Error(codes.Unavailable, "vizier down")
		tests := []struct {
			name      string
			createErr error
			wantRetry bool
			wantErrIs []error
		}{
			{name: "CreateStudy succeeds and re-arm fails retries", createErr: nil, wantRetry: true, wantErrIs: []error{rearmErr}},
			{name: "CreateStudy transient error and re-arm fails joins both", createErr: transientErr, wantRetry: true, wantErrIs: []error{transientErr, rearmErr}},
		}
		for _, tc := range tests {
			t.Run(tc.name, func(t *testing.T) {
				reader := &fakeExperimentReader{exp: activeStudy}
				sched := redisclient.NewFakeClient()
				engine := &fakeStudyEngine{
					err:      tc.createErr,
					onCreate: func() { sched.AddDelayedMessageError = rearmErr },
				}
				reconcile, err := NewESSReconciler(reader, engine, sched)
				if err != nil {
					t.Fatalf("NewESSReconciler() error = %v", err)
				}
				h, _ := NewHandler(HandlerParams{Locker: &fakeLocker{lease: &fakeLease{}}, Reconcile: reconcile, Scheduler: sched})
				res := h.HandleTask(context.Background(), "worker-1", `{"experiment":"experiments/42"}`)
				if res.ShouldBeRetried != tc.wantRetry || res.WasRunSuccessful {
					t.Fatalf("HandleTask() = %+v, want retry=%v success=false", res, tc.wantRetry)
				}
				for _, wantErr := range tc.wantErrIs {
					if !errors.Is(res.Error, wantErr) {
						t.Fatalf("HandleTask() error = %v, want errors.Is(%v)", res.Error, wantErr)
					}
				}
			})
		}
	})

	t.Run("cancelled parent ctx on ErrInvalidStudyConfig preserves delayed tick and retries", func(t *testing.T) {
		parentCtx, cancel := context.WithCancel(context.Background())
		reader := &fakeExperimentReader{exp: activeStudy}
		sched := redisclient.NewFakeClient()
		engine := &fakeStudyEngine{
			err:      fmt.Errorf("%w: SECRET_PAYLOAD", study.ErrInvalidStudyConfig),
			onCreate: cancel,
		}
		reconcile, err := NewESSReconciler(reader, engine, sched)
		if err != nil {
			t.Fatalf("NewESSReconciler() error = %v", err)
		}
		h, _ := NewHandler(HandlerParams{Locker: &fakeLocker{lease: &fakeLease{}}, Reconcile: reconcile, Scheduler: sched})
		var logs bytes.Buffer
		res := h.HandleTask(logging.WithLogger(parentCtx, slog.New(slog.NewTextHandler(&logs, nil))), "worker-1", `{"experiment":"experiments/42"}`)
		if !res.ShouldBeRetried || res.WasRunSuccessful || !errors.Is(res.Error, study.ErrInvalidStudyConfig) {
			t.Fatalf("HandleTask() = %+v, want retry=true with ErrInvalidStudyConfig", res)
		}
		if sched.CancelDelayedMessageCalls != 0 {
			t.Errorf("CancelDelayedMessageCalls = %d, want 0", sched.CancelDelayedMessageCalls)
		}
		if stored, ok := sched.DelayedMessages["42"]; !ok || stored.Delay != 10*time.Second {
			t.Errorf("DelayedMessages[42] = (%+v, ok=%v), want pending 10s tick", stored, ok)
		}
		if strings.Contains(logs.String(), "SECRET_PAYLOAD") {
			t.Errorf("logs leaked secret payload: %s", logs.String())
		}
	})

	t.Run("repeated ticks for active STUDY succeed idempotently", func(t *testing.T) {
		reader := &fakeExperimentReader{exp: activeStudy}
		engine := &fakeStudyEngine{}
		sched := redisclient.NewFakeClient()
		reconcile, err := NewESSReconciler(reader, engine, sched)
		if err != nil {
			t.Fatalf("NewESSReconciler() error = %v", err)
		}
		h, _ := NewHandler(HandlerParams{Locker: &fakeLocker{lease: &fakeLease{}}, Reconcile: reconcile, Scheduler: sched})
		for i := range 2 {
			res := h.HandleTask(context.Background(), "worker-1", `{"experiment":"experiments/42"}`)
			if !res.WasRunSuccessful || res.ShouldBeRetried {
				t.Fatalf("tick %d HandleTask() = %+v, want success", i+1, res)
			}
		}
		if engine.calls != 2 {
			t.Errorf("CreateStudy calls = %d, want 2", engine.calls)
		}
	})
}

func makeWorkUnitsWithStates(states ...spb.WorkUnitStatus_WorkUnitState) []*spb.WorkUnit {
	wus := make([]*spb.WorkUnit, 0, len(states))
	for i, st := range states {
		wus = append(wus, &spb.WorkUnit{
			TrialId:                  fmt.Sprintf("existing-%d", i+1),
			CurrentWorkUnitExecution: &spb.WorkUnitExecution{Status: &spb.WorkUnitStatus{State: st}},
		})
	}
	return wus
}

func TestESSReconciler_TrialDispatch(t *testing.T) {
	t.Parallel()

	tmpl := &spb.TrialTemplate{
		Priority:   7,
		Executable: &spb.Executable{Type: &spb.Executable_Jobset{Jobset: &spb.JobSetExecutable{}}},
	}
	makeActiveStudy := func(maxParallel, maxBudget int32) *spb.Experiment {
		cfg := experimenttest.StudyConfig()
		cfg.MaxParallelTrials = maxParallel
		cfg.MaxTrialBudget = maxBudget
		cfg.TrialTemplate = tmpl
		return &spb.Experiment{
			Name:           "experiments/42",
			ExperimentType: spb.Experiment_STUDY,
			Status:         &spb.ExperimentStatus{ActiveState: spb.ExperimentStatus_ACTIVE},
			TypeConfig:     &spb.Experiment_StudyConfig{StudyConfig: cfg},
		}
	}

	t.Run("slot math, terminal states, and 500 batch cap", func(t *testing.T) {
		t.Parallel()
		tests := []struct {
			name       string
			exp        *spb.Experiment
			workUnits  []*spb.WorkUnit
			wantCount  int32
			wantClient string
		}{
			{name: "parallelism cap minus active excludes terminal states", exp: makeActiveStudy(3, 10), workUnits: append(makeWorkUnitsWithStates(spb.WorkUnitStatus_RUNNING, spb.WorkUnitStatus_COMPLETED, spb.WorkUnitStatus_FAILED, spb.WorkUnitStatus_STOPPED), nil), wantCount: 2, wantClient: "study-42-trial-4"},
			{name: "budget cap smaller than parallelism cap", exp: makeActiveStudy(5, 6), workUnits: makeWorkUnitsWithStates(spb.WorkUnitStatus_COMPLETED, spb.WorkUnitStatus_COMPLETED, spb.WorkUnitStatus_COMPLETED, spb.WorkUnitStatus_RUNNING), wantCount: 2, wantClient: "study-42-trial-4"},
			{name: "500 batch cap clamps large budget and parallelism", exp: makeActiveStudy(1000, 1000), wantCount: 500, wantClient: "study-42-trial-0"},
			{name: "no-op when active equals max parallel", exp: makeActiveStudy(2, 10), workUnits: makeWorkUnitsWithStates(spb.WorkUnitStatus_SCHEDULING, spb.WorkUnitStatus_RUNNING)},
			{name: "no-op when total equals max trial budget", exp: makeActiveStudy(5, 3), workUnits: makeWorkUnitsWithStates(spb.WorkUnitStatus_COMPLETED, spb.WorkUnitStatus_FAILED, spb.WorkUnitStatus_STOPPED)},
		}

		for _, tc := range tests {
			t.Run(tc.name, func(t *testing.T) {
				t.Parallel()
				reader := &fakeExperimentReader{exp: tc.exp, workUnits: tc.workUnits}
				engine := &fakeStudyEngine{}
				reconcile, err := NewESSReconciler(reader, engine, redisclient.NewFakeClient())
				if err != nil {
					t.Fatalf("NewESSReconciler() = %v", err)
				}
				delay, err := reconcile(context.Background(), 42)
				if err != nil || delay != defaultReconcileTickDelay {
					t.Fatalf("reconcile() = (%v, %v), want (%v, nil)", delay, err, defaultReconcileTickDelay)
				}
				if tc.wantCount == 0 {
					if len(engine.suggestCalls) != 0 || len(reader.batchReqs) != 0 {
						t.Fatalf("expected no-op, got suggest=%v batch=%v", engine.suggestCalls, reader.batchReqs)
					}
					return
				}
				if len(engine.suggestCalls) != 1 || engine.suggestCalls[0].count != tc.wantCount || engine.suggestCalls[0].clientID != tc.wantClient {
					t.Fatalf("suggestCalls = %+v, want count=%d clientID=%q", engine.suggestCalls, tc.wantCount, tc.wantClient)
				}
			})
		}
	})

	t.Run("defensive dedup, cloned template fields, and unset work_unit_id", func(t *testing.T) {
		t.Parallel()
		reader := &fakeExperimentReader{
			exp:       makeActiveStudy(5, 10),
			workUnits: []*spb.WorkUnit{{TrialId: "t-1"}},
		}
		srcParams := &structpb.Struct{Fields: map[string]*structpb.Value{"lr": structpb.NewNumberValue(0.01)}}
		engine := &fakeStudyEngine{
			suggestions: []study.TrialSuggestion{
				{TrialID: "t-1", Parameters: srcParams},
				{TrialID: "t-2", Parameters: srcParams},
				{TrialID: "t-2", Parameters: srcParams},
			},
		}
		reconcile, err := NewESSReconciler(reader, engine, redisclient.NewFakeClient())
		if err != nil {
			t.Fatalf("NewESSReconciler() = %v", err)
		}
		if _, err := reconcile(context.Background(), 42); err != nil {
			t.Fatalf("reconcile() = %v", err)
		}
		if len(reader.batchReqs) != 1 || len(reader.batchReqs[0].GetRequests()) != 1 {
			t.Fatalf("batchReqs = %+v, want 1 batch with 1 deduped request", reader.batchReqs)
		}
		req := reader.batchReqs[0].GetRequests()[0]
		wu := req.GetWorkUnit()
		if req.GetParent() != "experiments/42" || req.GetWorkUnitId() != 0 || wu.GetTrialId() != "t-2" ||
			wu.GetWorkUnitType() != spb.WorkUnit_STANDARD || wu.GetPriority() != 7 {
			t.Fatalf("unexpected CreateWorkUnitRequest: %+v", req)
		}
		if diff := cmp.Diff(tmpl.GetExecutable(), wu.GetExecutable(), protocmp.Transform()); diff != "" {
			t.Fatalf("Executable mismatch (-want +got):\n%s", diff)
		}
		if diff := cmp.Diff(srcParams, wu.GetParameters(), protocmp.Transform()); diff != "" {
			t.Fatalf("Parameters mismatch (-want +got):\n%s", diff)
		}
		if wu.GetExecutable() == tmpl.GetExecutable() || wu.GetParameters() == srcParams {
			t.Fatal("Executable and Parameters must be deep-cloned")
		}

		// All-existing suggestions -> no BatchCreateWorkUnits call.
		reader.batchReqs = nil
		engine.suggestions = []study.TrialSuggestion{{TrialID: "t-1", Parameters: srcParams}}
		if _, err := reconcile(context.Background(), 42); err != nil {
			t.Fatalf("reconcile(all existing) = %v", err)
		}
		if len(reader.batchReqs) != 0 {
			t.Fatalf("batchReqs = %d, want 0 when all suggestions exist", len(reader.batchReqs))
		}
	})

	t.Run("deterministic client_id across crash retry before BatchCreateWorkUnits", func(t *testing.T) {
		t.Parallel()
		reader := &fakeExperimentReader{exp: makeActiveStudy(2, 10)}
		reader.batchErr = status.Error(codes.Unavailable, "ess transient")
		engine := &fakeStudyEngine{
			suggestions: []study.TrialSuggestion{{TrialID: "t-1", Parameters: &structpb.Struct{}}},
		}
		reconcile, _ := NewESSReconciler(reader, engine, redisclient.NewFakeClient())

		if delay, err := reconcile(context.Background(), 42); err == nil || delay != defaultReconcileTickDelay {
			t.Fatalf("first reconcile() = (%v, %v), want (%v, err)", delay, err, defaultReconcileTickDelay)
		}
		reader.batchErr = nil
		if delay, err := reconcile(context.Background(), 42); err != nil || delay != defaultReconcileTickDelay {
			t.Fatalf("second reconcile() = (%v, %v), want (%v, nil)", delay, err, defaultReconcileTickDelay)
		}
		if len(engine.suggestCalls) != 2 || engine.suggestCalls[0].clientID != "study-42-trial-0" || engine.suggestCalls[1].clientID != "study-42-trial-0" {
			t.Fatalf("suggestCalls = %+v, want identical client_id study-42-trial-0 on retry", engine.suggestCalls)
		}
	})

	t.Run("ListWorkUnits, ListTerminalTrialIDs, CompleteTrial, and SuggestTrials errors are retryable", func(t *testing.T) {
		t.Parallel()
		terminalWUs := makeWorkUnitsWithStates(spb.WorkUnitStatus_COMPLETED, spb.WorkUnitStatus_FAILED)
		for _, tc := range []struct {
			name            string
			workUnits       []*spb.WorkUnit
			listErr         error
			listTerminalErr error
			completeFn      func(context.Context, study.CompleteTrialParams) error
			suggestErr      error
			wantCompletes   int
		}{
			{name: "ListWorkUnits error", listErr: status.Error(codes.Unavailable, "ess down")},
			{name: "ListTerminalTrialIDs error", workUnits: terminalWUs, listTerminalErr: status.Error(codes.Unavailable, "vizier list down")},
			{
				name:          "CompleteTrial partial error still completes remaining terminal trials",
				workUnits:     terminalWUs,
				wantCompletes: 2,
				completeFn: func(_ context.Context, p study.CompleteTrialParams) error {
					if p.TrialID == "existing-1" {
						return status.Error(codes.DeadlineExceeded, "vizier complete timeout")
					}
					return nil
				},
			},
			{name: "SuggestTrials error", suggestErr: status.Error(codes.DeadlineExceeded, "vizier timeout")},
		} {
			reader := &fakeExperimentReader{exp: makeActiveStudy(2, 10), workUnits: tc.workUnits, listErr: tc.listErr}
			engine := &fakeStudyEngine{
				listTerminalErr: tc.listTerminalErr,
				completeFn:      tc.completeFn,
				suggestErr:      tc.suggestErr,
			}
			reconcile, _ := NewESSReconciler(reader, engine, redisclient.NewFakeClient())
			delay, err := reconcile(context.Background(), 42)
			if err == nil || delay != defaultReconcileTickDelay || errors.Is(err, study.ErrInvalidStudyConfig) {
				t.Fatalf("%s: reconcile() = (%v, %v), want retryable non-ErrInvalidStudyConfig", tc.name, delay, err)
			}
			if len(engine.completeCalls) != tc.wantCompletes {
				t.Fatalf("%s: completeCalls = %d, want %d", tc.name, len(engine.completeCalls), tc.wantCompletes)
			}
			if (tc.listTerminalErr != nil || tc.completeFn != nil) && len(engine.suggestCalls) != 0 {
				t.Fatalf("%s: suggestCalls = %d, want 0 when terminal reporting fails", tc.name, len(engine.suggestCalls))
			}
		}
	})

	t.Run("reports newly terminal trials before SuggestTrials and skips non-terminal or already-reported WUs", func(t *testing.T) {
		t.Parallel()
		const studyName = "owners/xmc/studies/study-42"
		wuWithState := func(trialID string, st spb.WorkUnitStatus_WorkUnitState) *spb.WorkUnit {
			return &spb.WorkUnit{
				TrialId:                  trialID,
				CurrentWorkUnitExecution: &spb.WorkUnitExecution{Status: &spb.WorkUnitStatus{State: st}},
			}
		}
		reader := &fakeExperimentReader{
			exp: makeActiveStudy(6, 20),
			workUnits: []*spb.WorkUnit{
				nil,
				wuWithState("", spb.WorkUnitStatus_COMPLETED),
				wuWithState("t-unspec", spb.WorkUnitStatus_WORK_UNIT_STATE_UNSPECIFIED),
				wuWithState("t-sched", spb.WorkUnitStatus_SCHEDULING),
				wuWithState("t-run", spb.WorkUnitStatus_RUNNING),
				wuWithState("t-stopping", spb.WorkUnitStatus_STOPPING),
				wuWithState("t-already", spb.WorkUnitStatus_COMPLETED),
				wuWithState("t-comp", spb.WorkUnitStatus_COMPLETED),
				wuWithState("t-comp", spb.WorkUnitStatus_COMPLETED),
				wuWithState("t-fail", spb.WorkUnitStatus_FAILED),
				wuWithState("t-stop", spb.WorkUnitStatus_STOPPED),
			},
		}
		engine := &fakeStudyEngine{
			terminalTrialIDs: map[string]bool{"t-already": true},
		}
		reconcile, err := NewESSReconciler(reader, engine, redisclient.NewFakeClient())
		if err != nil {
			t.Fatalf("NewESSReconciler() = %v", err)
		}
		if delay, err := reconcile(context.Background(), 42); err != nil || delay != defaultReconcileTickDelay {
			t.Fatalf("reconcile() = (%v, %v), want (%v, nil)", delay, err, defaultReconcileTickDelay)
		}
		wantCompletes := []study.CompleteTrialParams{
			{StudyName: studyName, TrialID: "t-comp", MetricID: "accuracy"},
			{StudyName: studyName, TrialID: "t-fail", Infeasible: true, InfeasibleReason: "work unit failed"},
			{StudyName: studyName, TrialID: "t-stop", Infeasible: true, InfeasibleReason: "work unit stopped"},
		}
		if diff := cmp.Diff(wantCompletes, engine.completeCalls); diff != "" {
			t.Fatalf("completeCalls mismatch (-want +got):\n%s", diff)
		}
		wantOrder := []string{"list", "complete:t-comp", "complete:t-fail", "complete:t-stop", "suggest"}
		if diff := cmp.Diff(wantOrder, engine.rpcOrder); diff != "" {
			t.Fatalf("rpcOrder mismatch (-want +got):\n%s", diff)
		}
	})

	t.Run("reports terminal trials even when budget is exhausted and handles empty metrics slice", func(t *testing.T) {
		t.Parallel()
		exp := makeActiveStudy(2, 2)
		exp.GetStudyConfig().Metrics = nil
		reader := &fakeExperimentReader{
			exp:       exp,
			workUnits: makeWorkUnitsWithStates(spb.WorkUnitStatus_COMPLETED, spb.WorkUnitStatus_FAILED),
		}
		engine := &fakeStudyEngine{}
		reconcile, err := NewESSReconciler(reader, engine, redisclient.NewFakeClient())
		if err != nil {
			t.Fatalf("NewESSReconciler() = %v", err)
		}
		if _, err := reconcile(context.Background(), 42); err != nil {
			t.Fatalf("reconcile() = %v", err)
		}
		wantOrder := []string{"list", "complete:existing-1", "complete:existing-2"}
		if diff := cmp.Diff(wantOrder, engine.rpcOrder); diff != "" {
			t.Fatalf("rpcOrder at budget cap mismatch (-want +got):\n%s", diff)
		}
		if engine.completeCalls[0].MetricID != "" {
			t.Fatalf("MetricID with empty cfg.Metrics = %q, want empty", engine.completeCalls[0].MetricID)
		}
	})
}
