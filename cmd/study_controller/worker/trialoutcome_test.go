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
	"time"

	"github.com/google/go-cmp/cmp"
	"google.golang.org/protobuf/testing/protocmp"
	timestamppb "google.golang.org/protobuf/types/known/timestamppb"
	spb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/pkg/study"
)

// completedAt returns a COMPLETED trial work unit whose execution completed age before testNow.
func completedAt(id string, age time.Duration) *spb.WorkUnit {
	wu := trialWorkUnit(id, wuCompleted)
	wu.CurrentWorkUnitExecution.CompleteTime = timestamppb.New(testNow.Add(-age))
	return wu
}

func TestTrialOutcomeReader(t *testing.T) {
	errRead := errors.New("clickhouse down")
	tests := []struct {
		name       string
		wu         *spb.WorkUnit
		objectives *fakeObjectives
		want       study.TrialOutcome
		wantKnown  bool
		wantErr    error
		wantReads  []string
	}{
		{
			name:       "completed work unit reports its objective",
			wu:         completedAt("3", time.Second),
			objectives: &fakeObjectives{},
			want:       study.TrialOutcome{ObjectiveMetricID: "reward", ObjectiveValue: reportedObjective},
			wantKnown:  true,
			wantReads:  []string{"42/3/1/reward"},
		},
		{
			name:       "objective not ingested within the grace period is pending",
			wu:         completedAt("3", objectiveReportGrace-time.Second),
			objectives: &fakeObjectives{missing: map[int64]bool{3: true}},
			wantReads:  []string{"42/3/1/reward"},
		},
		{
			name:       "objective missing after the grace period is infeasible",
			wu:         completedAt("3", objectiveReportGrace),
			objectives: &fakeObjectives{missing: map[int64]bool{3: true}},
			want:       study.TrialOutcome{Infeasible: true, InfeasibleReason: `objective metric "reward" was not reported`, ObjectiveMetricID: "reward"},
			wantKnown:  true,
			wantReads:  []string{"42/3/1/reward"},
		},
		{
			name:       "objective missing without a completion time is infeasible",
			wu:         trialWorkUnit("3", wuCompleted),
			objectives: &fakeObjectives{missing: map[int64]bool{3: true}},
			want:       study.TrialOutcome{Infeasible: true, InfeasibleReason: `objective metric "reward" was not reported`, ObjectiveMetricID: "reward"},
			wantKnown:  true,
			wantReads:  []string{"42/3/1/reward"},
		},
		{
			name:       "failed work unit is infeasible without reading",
			wu:         trialWorkUnit("3", wuFailed),
			objectives: &fakeObjectives{},
			want:       study.TrialOutcome{Infeasible: true, InfeasibleReason: "trial work unit ended FAILED", ObjectiveMetricID: "reward"},
			wantKnown:  true,
		},
		{
			name:       "read error",
			wu:         completedAt("3", time.Second),
			objectives: &fakeObjectives{err: errRead},
			wantErr:    errRead,
			wantReads:  []string{"42/3/1/reward"},
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			r := trialOutcomeReader{objectives: tt.objectives, now: func() time.Time { return testNow }}
			got, known, err := r.outcome(context.Background(), tt.wu, "reward")
			if !errors.Is(err, tt.wantErr) {
				t.Fatalf("outcome() error = %v, want %v", err, tt.wantErr)
			}
			if known != tt.wantKnown {
				t.Errorf("outcome() known = %v, want %v", known, tt.wantKnown)
			}
			if diff := cmp.Diff(tt.want, got); diff != "" {
				t.Errorf("outcome() mismatch (-want +got):\n%s", diff)
			}
			if diff := cmp.Diff(tt.wantReads, tt.objectives.reads); diff != "" {
				t.Errorf("objective reads mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

func TestTrialOutcomeReader_RejectsBadExecutionName(t *testing.T) {
	wu := trialWorkUnit("3", wuCompleted)
	wu.CurrentWorkUnitExecution.Name = "not-an-execution"
	objectives := &fakeObjectives{}
	r := trialOutcomeReader{objectives: objectives, now: func() time.Time { return testNow }}
	if _, _, err := r.outcome(context.Background(), wu, "reward"); err == nil {
		t.Error("outcome() with a bad execution name error = nil, want error")
	}
	if len(objectives.reads) != 0 {
		t.Errorf("objective reads = %v, want none", objectives.reads)
	}
}

func TestTrialOutcomeReader_IgnoresObjectiveOfEarlierExecution(t *testing.T) {
	// Execution 1 reported the objective, then the work unit restarted as execution 2, which did not.
	objectives := &fakeObjectives{reported: map[[2]int64]bool{{3, 1}: true}}
	r := trialOutcomeReader{objectives: objectives, now: func() time.Time { return testNow }}
	restarted := func(age time.Duration) *spb.WorkUnit {
		wu := completedAt("3", age)
		wu.CurrentWorkUnitExecution.Name = "experiments/42/workUnits/3/executions/2"
		return wu
	}

	if _, known, err := r.outcome(context.Background(), restarted(time.Second), "reward"); err != nil || known {
		t.Errorf("outcome() within the grace period = (known %v, %v), want pending", known, err)
	}
	got, known, err := r.outcome(context.Background(), restarted(objectiveReportGrace), "reward")
	if err != nil || !known || !got.Infeasible {
		t.Errorf("outcome() after the grace period = (%+v, known %v, %v), want infeasible", got, known, err)
	}
	if diff := cmp.Diff([]string{"42/3/2/reward", "42/3/2/reward"}, objectives.reads); diff != "" {
		t.Errorf("objective reads mismatch (-want +got):\n%s", diff)
	}
}

func TestTrialLoop_PendingObjectiveHoldsStudyCompletion(t *testing.T) {
	ess := &fakeTrialESS{workUnits: []*spb.WorkUnit{
		completedAt("1", time.Hour), completedAt("2", time.Hour), completedAt("3", time.Hour), completedAt("4", time.Second),
	}}
	engine := &fakeTrialEngine{trials: []study.Trial{doneTrial("1"), doneTrial("2"), doneTrial("3"), activeTrial("4")}}
	objectives := &fakeObjectives{missing: map[int64]bool{4: true}}
	done, err := newTestTrialLoop(ess, engine, objectives).reconcile(context.Background(), 42, trialStudy(func(*spb.Experiment) {}))
	if err != nil {
		t.Fatalf("reconcile() error = %v", err)
	}
	if done || engine.studyCompletes != 0 || len(ess.launch) != 0 || len(engine.completes) != 0 {
		t.Errorf("reconcile() completed = %v, CompleteStudy calls = %d, launch updates = %v, trial completions = %v; want nothing while trial 4 awaits its objective",
			done, engine.studyCompletes, ess.launch, engine.completes)
	}
}

func TestTrialLoop_PendingObjectiveKeepsItsSuggestionSlot(t *testing.T) {
	ess := &fakeTrialESS{workUnits: []*spb.WorkUnit{completedAt("1", time.Second)}}
	engine := &fakeTrialEngine{trials: []study.Trial{activeTrial("1")}, suggested: []study.Trial{activeTrial("1"), activeTrial("2"), activeTrial("3")}}
	objectives := &fakeObjectives{missing: map[int64]bool{1: true}}
	if _, err := newTestTrialLoop(ess, engine, objectives).reconcile(context.Background(), 42, trialStudy(func(*spb.Experiment) {})); err != nil {
		t.Fatalf("reconcile() error = %v", err)
	}
	// Trial 1 is still ACTIVE in the engine, so it takes one suggestion on top of the 2 free slots.
	if diff := cmp.Diff([]int{3}, engine.suggestCount); diff != "" {
		t.Errorf("SuggestTrials counts mismatch (-want +got):\n%s", diff)
	}
	if diff := cmp.Diff([]*spb.WorkUnit{wantWorkUnit("2"), wantWorkUnit("3")}, ess.created, protocmp.Transform()); diff != "" {
		t.Errorf("created work units mismatch (-want +got):\n%s", diff)
	}
	if diff := cmp.Diff([]string{"42/1/1/accuracy"}, objectives.reads); diff != "" {
		t.Errorf("objective reads mismatch (-want +got):\n%s", diff)
	}
	if len(engine.completes) != 0 || engine.studyCompletes != 0 {
		t.Errorf("trial completions = %v, CompleteStudy calls = %d, want none while trial 1 is pending", engine.completes, engine.studyCompletes)
	}
	assertForwardedIDs(t, ess, engine)
}

func TestTrialLoop_EngineStudyCompletionFailureKeepsStudyLaunching(t *testing.T) {
	errBoom := errors.New("vizier down")
	ess := &fakeTrialESS{workUnits: []*spb.WorkUnit{completedAt("1", time.Hour), completedAt("2", time.Hour), completedAt("3", time.Hour), completedAt("4", time.Hour)}}
	engine := &fakeTrialEngine{
		trials:           []study.Trial{doneTrial("1"), doneTrial("2"), doneTrial("3"), doneTrial("4")},
		studyCompleteErr: errBoom,
	}
	_, err := newTestTrialLoop(ess, engine, &fakeObjectives{}).reconcile(context.Background(), 42, trialStudy(func(*spb.Experiment) {}))
	if !errors.Is(err, errBoom) {
		t.Fatalf("reconcile() error = %v, want %v", err, errBoom)
	}
	if len(ess.launch) != 0 || engine.studyCompletes != 1 {
		t.Errorf("launch state updates = %v, CompleteStudy calls = %d; want no update after the one failed engine completion", ess.launch, engine.studyCompletes)
	}
}

func TestTrialLoop_ObjectiveReadErrorStopsTheTick(t *testing.T) {
	errRead := errors.New("clickhouse down")
	ess := &fakeTrialESS{workUnits: []*spb.WorkUnit{completedAt("1", time.Second), completedAt("2", time.Hour), completedAt("3", time.Hour), completedAt("4", time.Hour)}}
	engine := &fakeTrialEngine{
		trials:    []study.Trial{activeTrial("1"), doneTrial("2"), doneTrial("3"), doneTrial("4")},
		suggested: []study.Trial{activeTrial("5")},
	}
	_, err := newTestTrialLoop(ess, engine, &fakeObjectives{err: errRead}).reconcile(context.Background(), 42, trialStudy(func(*spb.Experiment) {}))
	if !errors.Is(err, errRead) {
		t.Fatalf("reconcile() error = %v, want %v", err, errRead)
	}
	if len(engine.completes) != 0 || len(engine.suggestCount) != 0 || engine.studyCompletes != 0 || len(ess.created) != 0 || len(ess.launch) != 0 {
		t.Errorf("after the read error: completes=%v suggests=%v study completes=%d created=%d launch=%v; want no further calls",
			engine.completes, engine.suggestCount, engine.studyCompletes, len(ess.created), ess.launch)
	}
}

func TestTrialLoop_CompletedEngineStudyFinishesESSStudy(t *testing.T) {
	// A previous tick completed the engine study and then crashed before completing the ESS study.
	ess := &fakeTrialESS{workUnits: []*spb.WorkUnit{completedAt("1", time.Hour), completedAt("2", time.Hour), completedAt("3", time.Hour), completedAt("4", time.Hour)}}
	engine := &fakeTrialEngine{
		trials:          []study.Trial{doneTrial("1"), doneTrial("2"), doneTrial("3"), doneTrial("4")},
		engineCompleted: true,
	}
	done, err := newTestTrialLoop(ess, engine, &fakeObjectives{}).reconcile(context.Background(), 42, trialStudy(func(*spb.Experiment) {}))
	if err != nil || !done {
		t.Fatalf("reconcile() = (%v, %v), want (true, nil)", done, err)
	}
	if len(engine.suggestCount) != 0 || len(ess.created) != 0 {
		t.Errorf("SuggestTrials counts = %v, created = %d; want none on a completed engine study", engine.suggestCount, len(ess.created))
	}
	if diff := cmp.Diff([]spb.ExperimentStatus_LaunchState{spb.ExperimentStatus_COMPLETED}, ess.launch); diff != "" {
		t.Errorf("launch state updates mismatch (-want +got):\n%s", diff)
	}
	if engine.studyCompletes != 1 {
		t.Errorf("CompleteStudy calls = %d, want 1 (idempotent)", engine.studyCompletes)
	}
}

func TestTrialLoop_CompletedEngineStudyStopsBeforeBudgetUsed(t *testing.T) {
	// The engine study is completed even though budget remains: never ask it for trials again.
	ess := &fakeTrialESS{workUnits: []*spb.WorkUnit{completedAt("1", time.Hour)}}
	engine := &fakeTrialEngine{trials: []study.Trial{doneTrial("1")}, engineCompleted: true, suggested: []study.Trial{activeTrial("2")}}
	if _, err := newTestTrialLoop(ess, engine, &fakeObjectives{}).reconcile(context.Background(), 42, trialStudy(func(*spb.Experiment) {})); err != nil {
		t.Fatalf("reconcile() error = %v", err)
	}
	if len(engine.suggestCount) != 0 {
		t.Errorf("SuggestTrials counts = %v, want none", engine.suggestCount)
	}
}

func TestTrialLoop_EngineStateErrorStopsTheTick(t *testing.T) {
	errState := errors.New("vizier down")
	ess := &fakeTrialESS{}
	engine := &fakeTrialEngine{stateErr: errState, suggested: []study.Trial{activeTrial("1")}}
	if _, err := newTestTrialLoop(ess, engine, &fakeObjectives{}).reconcile(context.Background(), 42, trialStudy(func(*spb.Experiment) {})); !errors.Is(err, errState) {
		t.Fatalf("reconcile() error = %v, want %v", err, errState)
	}
	if len(engine.suggestCount) != 0 || len(ess.created) != 0 {
		t.Errorf("SuggestTrials counts = %v, created = %d, want none", engine.suggestCount, len(ess.created))
	}
}
