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
	"context"
	"errors"
	"testing"

	"github.com/google/go-cmp/cmp"
	"google.golang.org/protobuf/testing/protocmp"
	structpb "google.golang.org/protobuf/types/known/structpb"
	spb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/experiment/experimenttest"
	"xmanager_cloud/internal/prototest"
	"xmanager_cloud/internal/task_queue_redis/redisclient"
	"xmanager_cloud/pkg/study"
)

// fakeTrialESS records the work unit and launch state calls of the trial loop.
type fakeTrialESS struct {
	fakeExperimentReader
	workUnits []*spb.WorkUnit
	listErr   error
	batchErr  error
	created   []*spb.WorkUnit
	launch    []spb.ExperimentStatus_LaunchState
}

func (f *fakeTrialESS) ListAllWorkUnits(context.Context, string) ([]*spb.WorkUnit, error) {
	return f.workUnits, f.listErr
}

func (f *fakeTrialESS) BatchCreateWorkUnits(_ context.Context, _ string, wus []*spb.WorkUnit) error {
	f.created = append(f.created, wus...)
	return f.batchErr
}

func (f *fakeTrialESS) UpdateExperimentLaunchState(_ context.Context, _ string, state spb.ExperimentStatus_LaunchState) error {
	f.launch = append(f.launch, state)
	return nil
}

// completeCall is one recorded CompleteTrial call.
type completeCall struct {
	ID         string
	Infeasible bool
	Metric     string
}

// fakeTrialEngine serves canned trials and suggestions and records calls.
type fakeTrialEngine struct {
	fakeStudyEngine
	trials       []study.Trial
	suggested    []study.Trial
	listErr      error
	suggestErr   error
	completeErr  error
	suggestCount []int
	completes    []completeCall
}

func (f *fakeTrialEngine) ListTrials(context.Context, int64) ([]study.Trial, error) {
	return f.trials, f.listErr
}

func (f *fakeTrialEngine) SuggestTrials(_ context.Context, _ int64, count int, clientID string) ([]study.Trial, error) {
	if clientID != "study-42" {
		return nil, errors.New("unexpected client ID " + clientID)
	}
	f.suggestCount = append(f.suggestCount, count)
	return f.suggested, f.suggestErr
}

func (f *fakeTrialEngine) CompleteTrial(_ context.Context, _ int64, id string, infeasible bool, metric string) error {
	f.completes = append(f.completes, completeCall{ID: id, Infeasible: infeasible, Metric: metric})
	return f.completeErr
}

func trialParams(lr float64) *structpb.Struct {
	return &structpb.Struct{Fields: map[string]*structpb.Value{"learning_rate": structpb.NewNumberValue(lr)}}
}

func trial(id string, completed bool) study.Trial {
	return study.Trial{ID: id, Parameters: trialParams(0.1), Completed: completed}
}

func trialWorkUnit(id string, state spb.WorkUnitStatus_WorkUnitState) *spb.WorkUnit {
	return &spb.WorkUnit{
		TrialId:                  id,
		CurrentWorkUnitExecution: &spb.WorkUnitExecution{Status: &spb.WorkUnitStatus{State: state}},
	}
}

func wantWorkUnit(id string) *spb.WorkUnit {
	return &spb.WorkUnit{
		WorkUnitType: spb.WorkUnit_STANDARD,
		Executable:   experimenttest.TrialTemplate(),
		TrialId:      id,
		Parameters:   trialParams(0.1),
	}
}

// trialStudy returns an active LAUNCHING study 42 with a trial template, budget 4 and parallelism 2.
func trialStudy(fn func(*spb.Experiment)) *spb.Experiment {
	cfg := experimenttest.StudyConfig()
	cfg.TrialTemplate = experimenttest.TrialTemplate()
	cfg.MaxTrialBudget = 4
	cfg.MaxParallelTrials = 2
	return prototest.Modify(&spb.Experiment{
		Name:           "experiments/42",
		ExperimentType: spb.Experiment_STUDY,
		Status:         &spb.ExperimentStatus{ActiveState: spb.ExperimentStatus_ACTIVE, LaunchState: spb.ExperimentStatus_LAUNCHING},
		TypeConfig:     &spb.Experiment_StudyConfig{StudyConfig: cfg},
	}, fn)
}

const (
	wuRunning   = spb.WorkUnitStatus_RUNNING
	wuCompleted = spb.WorkUnitStatus_COMPLETED
	wuFailed    = spb.WorkUnitStatus_FAILED
	wuStopped   = spb.WorkUnitStatus_STOPPED
)

func TestReconcileTrials(t *testing.T) {
	noChange := func(*spb.Experiment) {}
	tests := []struct {
		name             string
		exp              *spb.Experiment
		workUnits        []*spb.WorkUnit
		trials           []study.Trial
		suggested        []study.Trial
		wantSuggestCount []int
		wantCompletes    []completeCall
		wantCreated      []*spb.WorkUnit
		wantLaunch       []spb.ExperimentStatus_LaunchState
	}{
		{
			name: "study without template is only registered",
			exp:  trialStudy(func(e *spb.Experiment) { e.GetStudyConfig().TrialTemplate = nil }),
		},
		{
			name:             "first tick fills parallelism",
			exp:              trialStudy(noChange),
			suggested:        []study.Trial{trial("1", false), trial("2", false)},
			wantSuggestCount: []int{2},
			wantCreated:      []*spb.WorkUnit{wantWorkUnit("1"), wantWorkUnit("2")},
		},
		{
			name:      "full parallelism waits",
			exp:       trialStudy(noChange),
			workUnits: []*spb.WorkUnit{trialWorkUnit("1", wuRunning), trialWorkUnit("2", wuRunning)},
			trials:    []study.Trial{trial("1", false), trial("2", false)},
		},
		{
			name:             "completed trial frees a slot and skips trials with work units",
			exp:              trialStudy(noChange),
			workUnits:        []*spb.WorkUnit{trialWorkUnit("1", wuCompleted), trialWorkUnit("2", wuRunning)},
			trials:           []study.Trial{trial("1", false), trial("2", false)},
			suggested:        []study.Trial{trial("2", false), trial("3", false)},
			wantSuggestCount: []int{2},
			wantCompletes:    []completeCall{{ID: "1", Metric: "accuracy"}},
			wantCreated:      []*spb.WorkUnit{wantWorkUnit("3")},
		},
		{
			name:             "failed and stopped work units are infeasible",
			exp:              trialStudy(noChange),
			workUnits:        []*spb.WorkUnit{trialWorkUnit("1", wuFailed), trialWorkUnit("2", wuStopped)},
			trials:           []study.Trial{trial("1", false), trial("2", false)},
			suggested:        []study.Trial{trial("3", false), trial("4", false)},
			wantSuggestCount: []int{2},
			wantCompletes:    []completeCall{{ID: "1", Infeasible: true, Metric: "accuracy"}, {ID: "2", Infeasible: true, Metric: "accuracy"}},
			wantCreated:      []*spb.WorkUnit{wantWorkUnit("3"), wantWorkUnit("4")},
		},
		{
			name:             "already completed trials are not completed again",
			exp:              trialStudy(noChange),
			workUnits:        []*spb.WorkUnit{trialWorkUnit("1", wuCompleted)},
			trials:           []study.Trial{trial("1", true)},
			suggested:        []study.Trial{trial("2", false)},
			wantSuggestCount: []int{2},
			wantCreated:      []*spb.WorkUnit{wantWorkUnit("2")},
		},
		{
			name:             "orphan trial without work unit is launched",
			exp:              trialStudy(noChange),
			workUnits:        []*spb.WorkUnit{trialWorkUnit("1", wuRunning)},
			trials:           []study.Trial{trial("1", false), trial("2", false)},
			suggested:        []study.Trial{trial("1", false), trial("2", false), trial("3", false)},
			wantSuggestCount: []int{3},
			wantCreated:      []*spb.WorkUnit{wantWorkUnit("2")},
		},
		{
			name:             "remaining budget caps new trials",
			exp:              trialStudy(noChange),
			workUnits:        []*spb.WorkUnit{trialWorkUnit("1", wuCompleted), trialWorkUnit("2", wuCompleted), trialWorkUnit("3", wuRunning)},
			trials:           []study.Trial{trial("1", true), trial("2", true), trial("3", false)},
			suggested:        []study.Trial{trial("3", false), trial("4", false)},
			wantSuggestCount: []int{2},
			wantCreated:      []*spb.WorkUnit{wantWorkUnit("4")},
		},
		{
			name:      "budget used with running trial waits",
			exp:       trialStudy(noChange),
			workUnits: []*spb.WorkUnit{trialWorkUnit("1", wuCompleted), trialWorkUnit("2", wuCompleted), trialWorkUnit("3", wuCompleted), trialWorkUnit("4", wuRunning)},
			trials:    []study.Trial{trial("1", true), trial("2", true), trial("3", true), trial("4", false)},
		},
		{
			name:          "budget used and all terminal completes the study",
			exp:           trialStudy(noChange),
			workUnits:     []*spb.WorkUnit{trialWorkUnit("1", wuCompleted), trialWorkUnit("2", wuCompleted), trialWorkUnit("3", wuCompleted), trialWorkUnit("4", wuCompleted)},
			trials:        []study.Trial{trial("1", true), trial("2", true), trial("3", true), trial("4", false)},
			wantCompletes: []completeCall{{ID: "4", Metric: "accuracy"}},
			wantLaunch:    []spb.ExperimentStatus_LaunchState{spb.ExperimentStatus_COMPLETED},
		},
		{
			name: "completed launch state is not updated again",
			exp: trialStudy(func(e *spb.Experiment) {
				e.Status.LaunchState = spb.ExperimentStatus_COMPLETED
			}),
			workUnits: []*spb.WorkUnit{trialWorkUnit("1", wuCompleted), trialWorkUnit("2", wuCompleted), trialWorkUnit("3", wuCompleted), trialWorkUnit("4", wuCompleted)},
			trials:    []study.Trial{trial("1", true), trial("2", true), trial("3", true), trial("4", true)},
		},
		{
			name:             "exhausted search space completes the study",
			exp:              trialStudy(noChange),
			workUnits:        []*spb.WorkUnit{trialWorkUnit("1", wuCompleted)},
			trials:           []study.Trial{trial("1", true)},
			wantSuggestCount: []int{2},
			wantLaunch:       []spb.ExperimentStatus_LaunchState{spb.ExperimentStatus_COMPLETED},
		},
		{
			name:             "no new suggestion while trials run waits",
			exp:              trialStudy(noChange),
			workUnits:        []*spb.WorkUnit{trialWorkUnit("1", wuRunning)},
			trials:           []study.Trial{trial("1", false)},
			suggested:        []study.Trial{trial("1", false)},
			wantSuggestCount: []int{2},
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			ess := &fakeTrialESS{workUnits: tt.workUnits}
			engine := &fakeTrialEngine{trials: tt.trials, suggested: tt.suggested}
			if err := reconcileTrials(context.Background(), ess, engine, 42, tt.exp); err != nil {
				t.Fatalf("reconcileTrials() error = %v", err)
			}
			if diff := cmp.Diff(tt.wantSuggestCount, engine.suggestCount); diff != "" {
				t.Errorf("SuggestTrials counts mismatch (-want +got):\n%s", diff)
			}
			if diff := cmp.Diff(tt.wantCompletes, engine.completes); diff != "" {
				t.Errorf("CompleteTrial calls mismatch (-want +got):\n%s", diff)
			}
			if diff := cmp.Diff(tt.wantCreated, ess.created, protocmp.Transform()); diff != "" {
				t.Errorf("created work units mismatch (-want +got):\n%s", diff)
			}
			if diff := cmp.Diff(tt.wantLaunch, ess.launch); diff != "" {
				t.Errorf("launch state updates mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

func TestReconcileTrials_PropagatesErrors(t *testing.T) {
	errBoom := errors.New("boom")
	tests := []struct {
		name   string
		ess    *fakeTrialESS
		engine *fakeTrialEngine
	}{
		{name: "list work units", ess: &fakeTrialESS{listErr: errBoom}, engine: &fakeTrialEngine{}},
		{name: "list trials", ess: &fakeTrialESS{}, engine: &fakeTrialEngine{listErr: errBoom}},
		{
			name:   "complete trial",
			ess:    &fakeTrialESS{workUnits: []*spb.WorkUnit{trialWorkUnit("1", wuCompleted)}},
			engine: &fakeTrialEngine{trials: []study.Trial{trial("1", false)}, completeErr: errBoom},
		},
		{name: "suggest trials", ess: &fakeTrialESS{}, engine: &fakeTrialEngine{suggestErr: errBoom}},
		{
			name:   "batch create",
			ess:    &fakeTrialESS{batchErr: errBoom},
			engine: &fakeTrialEngine{suggested: []study.Trial{trial("1", false)}},
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			err := reconcileTrials(context.Background(), tt.ess, tt.engine, 42, trialStudy(func(*spb.Experiment) {}))
			if !errors.Is(err, errBoom) {
				t.Errorf("reconcileTrials() error = %v, want %v", err, errBoom)
			}
		})
	}
}

func TestESSReconciler_ReconcilesTrialsAfterCreateStudy(t *testing.T) {
	ess := &fakeTrialESS{fakeExperimentReader: fakeExperimentReader{exp: trialStudy(func(*spb.Experiment) {})}}
	engine := &fakeTrialEngine{suggested: []study.Trial{trial("1", false)}}
	reconcile, err := NewESSReconciler(ess, engine, redisclient.NewFakeClient())
	if err != nil {
		t.Fatalf("NewESSReconciler() error = %v", err)
	}
	if _, err := reconcile(context.Background(), 42); err != nil {
		t.Fatalf("reconcile() error = %v", err)
	}
	if engine.calls != 1 || len(ess.created) != 1 {
		t.Errorf("CreateStudy calls = %d, created work units = %d, want 1 and 1", engine.calls, len(ess.created))
	}

	engine.suggestErr = errors.New("vizier down")
	if _, err := reconcile(context.Background(), 42); err == nil {
		t.Error("reconcile() with a failing SuggestTrials error = nil, want error")
	}
}
