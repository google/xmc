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
	exp     *spb.Experiment
	err     error
	gotName string
}

func (f *fakeExperimentReader) GetExperiment(_ context.Context, name string) (*spb.Experiment, error) {
	f.gotName = name
	if f.err != nil {
		return nil, f.err
	}
	return f.exp, nil
}

func (f *fakeExperimentReader) ListAllWorkUnits(context.Context, string) ([]*spb.WorkUnit, error) {
	return nil, nil
}

func (f *fakeExperimentReader) BatchCreateWorkUnits(context.Context, string, []*spb.WorkUnit) error {
	return nil
}

func (f *fakeExperimentReader) UpdateExperimentLaunchState(context.Context, string, spb.ExperimentStatus_LaunchState) error {
	return nil
}

type fakeStudyEngine struct {
	calls    int
	xid      int64
	cfg      *spb.StudyConfig
	err      error
	onCreate func()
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

func (f *fakeStudyEngine) ListTrials(context.Context, int64) ([]study.Trial, error) { return nil, nil }

func (f *fakeStudyEngine) CompleteStudy(context.Context, int64) error { return nil }

func (f *fakeStudyEngine) IsStudyCompleted(context.Context, int64) (bool, error) { return false, nil }

// noObjectives is an ObjectiveReader for studies whose trials never complete.
type noObjectives struct{}

func (noObjectives) LatestObjective(context.Context, int64, int64, int64, string) (float64, bool, error) {
	return 0, false, nil
}

func (f *fakeStudyEngine) SuggestTrials(context.Context, int64, int, string) ([]study.Trial, error) {
	return nil, nil
}

func (f *fakeStudyEngine) CompleteTrial(context.Context, int64, string, study.TrialOutcome) error {
	return nil
}

func TestNewESSReconciler_RejectsNilDependencies(t *testing.T) {
	t.Parallel()
	sched := redisclient.NewFakeClient()
	if _, err := NewESSReconciler(nil, noObjectives{}, &fakeStudyEngine{}, sched); err == nil {
		t.Fatal("NewESSReconciler(nil, objectives, engine, sched) error = nil, want error")
	}
	if _, err := NewESSReconciler(&fakeExperimentReader{}, nil, &fakeStudyEngine{}, sched); err == nil {
		t.Fatal("NewESSReconciler(reader, nil, engine, sched) error = nil, want error")
	}
	if _, err := NewESSReconciler(&fakeExperimentReader{}, noObjectives{}, nil, sched); err == nil {
		t.Fatal("NewESSReconciler(reader, objectives, nil, sched) error = nil, want error")
	}
	if _, err := NewESSReconciler(&fakeExperimentReader{}, noObjectives{}, &fakeStudyEngine{}, nil); err == nil {
		t.Fatal("NewESSReconciler(reader, objectives, engine, nil) error = nil, want error")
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
			reconcile, err := NewESSReconciler(reader, noObjectives{}, engine, sched)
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
		reconcile, err := NewESSReconciler(reader, noObjectives{}, &fakeStudyEngine{}, sched)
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
				reconcile, err := NewESSReconciler(reader, noObjectives{}, &fakeStudyEngine{}, recSched)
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
				reconcile, err := NewESSReconciler(reader, noObjectives{}, &fakeStudyEngine{}, sched)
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
		reconcile, err := NewESSReconciler(reader, noObjectives{}, engine, sched)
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
			reconcile, err := NewESSReconciler(reader, noObjectives{}, engine, recSched)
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
				reconcile, err := NewESSReconciler(reader, noObjectives{}, engine, sched)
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
		reconcile, err := NewESSReconciler(reader, noObjectives{}, engine, sched)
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
		reconcile, err := NewESSReconciler(reader, noObjectives{}, engine, sched)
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
