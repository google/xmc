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
	"fmt"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/google/go-cmp/cmp"
	"google.golang.org/protobuf/testing/protocmp"
	structpb "google.golang.org/protobuf/types/known/structpb"
	spb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/experiment/experimenttest"
	"xmanager_cloud/internal/prototest"
	"xmanager_cloud/pkg/study"
)

// fakeTrialESS records the work unit and launch state calls of the trial loop and the experiment
// names they were sent for.
type fakeTrialESS struct {
	fakeExperimentReader
	workUnits []*spb.WorkUnit
	listErr   error
	batchErr  error
	launchErr error
	created   []*spb.WorkUnit
	launch    []spb.ExperimentStatus_LaunchState
	names     []string
}

func (f *fakeTrialESS) ListAllWorkUnits(_ context.Context, parent string) ([]*spb.WorkUnit, error) {
	f.names = append(f.names, parent)
	return f.workUnits, f.listErr
}

func (f *fakeTrialESS) BatchCreateWorkUnits(_ context.Context, parent string, wus []*spb.WorkUnit) error {
	f.names = append(f.names, parent)
	f.created = append(f.created, wus...)
	return f.batchErr
}

func (f *fakeTrialESS) UpdateExperimentLaunchState(_ context.Context, name string, state spb.ExperimentStatus_LaunchState) error {
	f.names = append(f.names, name)
	f.launch = append(f.launch, state)
	return f.launchErr
}

// completeCall is one recorded CompleteTrial call.
type completeCall struct {
	ID         string
	Infeasible bool
	Reason     string
	Metric     string
	Value      float64
}

// reportedObjective is the objective value that fakeObjectives returns by default.
const reportedObjective = 0.5

// testNow is the clock of the trial loop in tests.
var testNow = time.Date(2026, 12, 16, 12, 0, 0, 0, time.UTC)

// fakeObjectives serves objectives per work unit execution and records the executions read.
type fakeObjectives struct {
	// missing lists the work unit IDs that never reported the objective.
	missing map[int64]bool
	// reported, when set, lists the only {work unit, execution} pairs that reported the objective.
	reported map[[2]int64]bool
	err      error
	reads    []string
}

func (f *fakeObjectives) LatestObjective(_ context.Context, xid, wid, eid int64, metric string) (float64, bool, error) {
	f.reads = append(f.reads, fmt.Sprintf("%d/%d/%d/%s", xid, wid, eid, metric))
	if f.err != nil {
		return 0, false, f.err
	}
	if f.missing[wid] || (f.reported != nil && !f.reported[[2]int64{wid, eid}]) {
		return 0, false, nil
	}
	return reportedObjective, true, nil
}

// reconcileTrials runs one trial loop pass whose objectives are always reported.
func reconcileTrials(ctx context.Context, ess StudyESS, engine study.StudyEngine, xid int64, exp *spb.Experiment) (bool, error) {
	return newTestTrialLoop(ess, engine, &fakeObjectives{}).reconcile(ctx, xid, exp)
}

// newTestTrialLoop returns a trial loop at testNow.
func newTestTrialLoop(ess StudyESS, engine study.StudyEngine, objectives ObjectiveReader) trialLoop {
	return trialLoop{ess: ess, engine: engine, outcomes: trialOutcomeReader{objectives: objectives, now: func() time.Time { return testNow }}}
}

// fakeTrialEngine serves canned trials and suggestions and records calls and the study XIDs they
// were sent for.
type fakeTrialEngine struct {
	fakeStudyEngine
	trials       []study.Trial
	suggested    []study.Trial
	listErr      error
	suggestErr   error
	completeErr  error
	suggestCount []int
	completes    []completeCall
	xids         []int64
	// studyCompleteErr is returned by CompleteStudy, and studyCompletes counts its calls.
	studyCompleteErr error
	studyCompletes   int
	// engineCompleted is what IsStudyCompleted reports, and stateErr its error.
	engineCompleted bool
	stateErr        error
}

func (f *fakeTrialEngine) ListTrials(_ context.Context, xid int64) ([]study.Trial, error) {
	f.xids = append(f.xids, xid)
	return f.trials, f.listErr
}

func (f *fakeTrialEngine) SuggestTrials(_ context.Context, xid int64, count int, clientID string) ([]study.Trial, error) {
	f.xids = append(f.xids, xid)
	if clientID != "study-42" {
		return nil, errors.New("unexpected client ID " + clientID)
	}
	f.suggestCount = append(f.suggestCount, count)
	return f.suggested, f.suggestErr
}

func (f *fakeTrialEngine) CompleteTrial(_ context.Context, xid int64, id string, outcome study.TrialOutcome) error {
	f.xids = append(f.xids, xid)
	f.completes = append(f.completes, completeCall{
		ID:         id,
		Infeasible: outcome.Infeasible,
		Reason:     outcome.InfeasibleReason,
		Metric:     outcome.ObjectiveMetricID,
		Value:      outcome.ObjectiveValue,
	})
	return f.completeErr
}

func (f *fakeTrialEngine) CompleteStudy(_ context.Context, xid int64) error {
	f.xids = append(f.xids, xid)
	f.studyCompletes++
	return f.studyCompleteErr
}

func (f *fakeTrialEngine) IsStudyCompleted(_ context.Context, xid int64) (bool, error) {
	f.xids = append(f.xids, xid)
	return f.engineCompleted, f.stateErr
}

// countingScheduler records delayed tick scheduling and cancellation.
type countingScheduler struct {
	adds    int
	cancels int
	// scheduled records "<delay>|<dedup key>" and payloads the payload per scheduled tick;
	// cancelled records the dedup keys of cancelled ticks.
	scheduled []string
	payloads  []string
	cancelled []string
}

func (s *countingScheduler) AddDelayedMessage(_ context.Context, data string, delay time.Duration, dedupKey string) (bool, error) {
	s.adds++
	s.scheduled = append(s.scheduled, fmt.Sprintf("%s|%s", delay, dedupKey))
	s.payloads = append(s.payloads, data)
	return true, nil
}

func (s *countingScheduler) PostponeDelayedMessage(_ context.Context, data string, delay time.Duration, dedupKey string) (bool, error) {
	s.adds++
	s.scheduled = append(s.scheduled, fmt.Sprintf("%s|%s", delay, dedupKey))
	s.payloads = append(s.payloads, data)
	return true, nil
}

func (s *countingScheduler) CancelDelayedMessage(_ context.Context, dedupKey string) (bool, error) {
	s.cancels++
	s.cancelled = append(s.cancelled, dedupKey)
	return true, nil
}

func trialParams(lr float64) *structpb.Struct {
	return &structpb.Struct{Fields: map[string]*structpb.Value{"learning_rate": structpb.NewNumberValue(lr)}}
}

// activeTrial is a trial that the engine runs: suggested and not completed.
func activeTrial(id string) study.Trial {
	return study.Trial{ID: id, Parameters: trialParams(0.1), Active: true}
}

// doneTrial is a trial whose outcome the engine recorded.
func doneTrial(id string) study.Trial {
	return study.Trial{ID: id, Parameters: trialParams(0.1), Completed: true}
}

func trialWorkUnit(id string, state spb.WorkUnitStatus_WorkUnitState) *spb.WorkUnit {
	name := "experiments/42/workUnits/" + id
	return &spb.WorkUnit{
		Name:    name,
		TrialId: id,
		CurrentWorkUnitExecution: &spb.WorkUnitExecution{
			Name:   name + "/executions/1",
			Status: &spb.WorkUnitStatus{State: state},
		},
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

// manyTrials returns n active trials with IDs 1..n and the work units launched for them.
func manyTrials(n int) ([]study.Trial, []*spb.WorkUnit) {
	trials := make([]study.Trial, n)
	wus := make([]*spb.WorkUnit, n)
	for i := range n {
		id := strconv.Itoa(i + 1)
		trials[i] = activeTrial(id)
		wus[i] = wantWorkUnit(id)
	}
	return trials, wus
}

const (
	wuRunning   = spb.WorkUnitStatus_RUNNING
	wuCompleted = spb.WorkUnitStatus_COMPLETED
	wuFailed    = spb.WorkUnitStatus_FAILED
	wuStopped   = spb.WorkUnitStatus_STOPPED
)

// trialLoopCase is one scenario of reconcileTrials.
type trialLoopCase struct {
	name             string
	exp              *spb.Experiment
	workUnits        []*spb.WorkUnit
	trials           []study.Trial
	suggested        []study.Trial
	wantSuggestCount []int
	wantCompletes    []completeCall
	wantCreated      []*spb.WorkUnit
	wantLaunch       []spb.ExperimentStatus_LaunchState
	wantDone         bool
}

func trialLoopCases() []trialLoopCase {
	noChange := func(*spb.Experiment) {}
	fourDone := []*spb.WorkUnit{trialWorkUnit("1", wuCompleted), trialWorkUnit("2", wuCompleted), trialWorkUnit("3", wuCompleted), trialWorkUnit("4", wuCompleted)}
	cappedTrials, cappedWUs := manyTrials(600)
	return []trialLoopCase{
		{
			name: "study without template is only registered",
			exp:  trialStudy(func(e *spb.Experiment) { e.GetStudyConfig().TrialTemplate = nil }),
		},
		{
			name:             "first tick fills parallelism",
			exp:              trialStudy(noChange),
			suggested:        []study.Trial{activeTrial("1"), activeTrial("2")},
			wantSuggestCount: []int{2},
			wantCreated:      []*spb.WorkUnit{wantWorkUnit("1"), wantWorkUnit("2")},
		},
		{
			name:      "full parallelism waits",
			exp:       trialStudy(noChange),
			workUnits: []*spb.WorkUnit{trialWorkUnit("1", wuRunning), trialWorkUnit("2", wuRunning)},
			trials:    []study.Trial{activeTrial("1"), activeTrial("2")},
		},
		{
			name:             "completed trial frees a slot and skips trials with work units",
			exp:              trialStudy(noChange),
			workUnits:        []*spb.WorkUnit{trialWorkUnit("1", wuCompleted), trialWorkUnit("2", wuRunning)},
			trials:           []study.Trial{activeTrial("1"), activeTrial("2")},
			suggested:        []study.Trial{activeTrial("2"), activeTrial("3")},
			wantSuggestCount: []int{2},
			wantCompletes:    []completeCall{{ID: "1", Metric: "accuracy", Value: reportedObjective}},
			wantCreated:      []*spb.WorkUnit{wantWorkUnit("3")},
		},
		{
			name:             "failed and stopped work units are infeasible",
			exp:              trialStudy(noChange),
			workUnits:        []*spb.WorkUnit{trialWorkUnit("1", wuFailed), trialWorkUnit("2", wuStopped)},
			trials:           []study.Trial{activeTrial("1"), activeTrial("2")},
			suggested:        []study.Trial{activeTrial("3"), activeTrial("4")},
			wantSuggestCount: []int{2},
			wantCompletes:    []completeCall{{ID: "1", Infeasible: true, Reason: "trial work unit ended FAILED", Metric: "accuracy"}, {ID: "2", Infeasible: true, Reason: "trial work unit ended STOPPED", Metric: "accuracy"}},
			wantCreated:      []*spb.WorkUnit{wantWorkUnit("3"), wantWorkUnit("4")},
		},
		{
			name:             "already completed trials are not completed again",
			exp:              trialStudy(noChange),
			workUnits:        []*spb.WorkUnit{trialWorkUnit("1", wuCompleted)},
			trials:           []study.Trial{doneTrial("1")},
			suggested:        []study.Trial{activeTrial("2")},
			wantSuggestCount: []int{2},
			wantCreated:      []*spb.WorkUnit{wantWorkUnit("2")},
		},
		{
			name:             "orphan trial without work unit fills the free slot",
			exp:              trialStudy(noChange),
			workUnits:        []*spb.WorkUnit{trialWorkUnit("1", wuRunning)},
			trials:           []study.Trial{activeTrial("1"), activeTrial("2")},
			suggested:        []study.Trial{activeTrial("1"), activeTrial("2")},
			wantSuggestCount: []int{2},
			wantCreated:      []*spb.WorkUnit{wantWorkUnit("2")},
		},
		{
			// Requesting only the running trials plus the free slots lets Vizier return the
			// orphans and suggest no new trial.
			name:             "orphans at least the free slots mint no new trial",
			exp:              trialStudy(noChange),
			workUnits:        []*spb.WorkUnit{trialWorkUnit("1", wuRunning)},
			trials:           []study.Trial{activeTrial("1"), activeTrial("2"), activeTrial("3")},
			suggested:        []study.Trial{activeTrial("1"), activeTrial("2")},
			wantSuggestCount: []int{2},
			wantCreated:      []*spb.WorkUnit{wantWorkUnit("2")},
		},
		{
			name:             "remaining budget caps new trials",
			exp:              trialStudy(noChange),
			workUnits:        []*spb.WorkUnit{trialWorkUnit("1", wuCompleted), trialWorkUnit("2", wuCompleted), trialWorkUnit("3", wuRunning)},
			trials:           []study.Trial{doneTrial("1"), doneTrial("2"), activeTrial("3")},
			suggested:        []study.Trial{activeTrial("3"), activeTrial("4")},
			wantSuggestCount: []int{2},
			wantCreated:      []*spb.WorkUnit{wantWorkUnit("4")},
		},
		{
			name: "launches per tick are capped at the batch limit",
			exp: trialStudy(func(e *spb.Experiment) {
				e.GetStudyConfig().MaxTrialBudget = 1000
				e.GetStudyConfig().MaxParallelTrials = 1000
			}),
			suggested:        cappedTrials,
			wantSuggestCount: []int{maxTrialLaunchesPerTick},
			wantCreated:      cappedWUs[:maxTrialLaunchesPerTick],
		},
		{
			name:      "budget used with running trial waits",
			exp:       trialStudy(noChange),
			workUnits: []*spb.WorkUnit{trialWorkUnit("1", wuCompleted), trialWorkUnit("2", wuCompleted), trialWorkUnit("3", wuCompleted), trialWorkUnit("4", wuRunning)},
			trials:    []study.Trial{doneTrial("1"), doneTrial("2"), doneTrial("3"), activeTrial("4")},
		},
		{
			name:          "budget used and all terminal completes the study",
			exp:           trialStudy(noChange),
			workUnits:     fourDone,
			trials:        []study.Trial{doneTrial("1"), doneTrial("2"), doneTrial("3"), activeTrial("4")},
			wantCompletes: []completeCall{{ID: "4", Metric: "accuracy", Value: reportedObjective}},
			wantLaunch:    []spb.ExperimentStatus_LaunchState{spb.ExperimentStatus_COMPLETED},
			wantDone:      true,
		},
		{
			name:      "completed launch state is not updated again",
			exp:       trialStudy(func(e *spb.Experiment) { e.Status.LaunchState = spb.ExperimentStatus_COMPLETED }),
			workUnits: fourDone,
			trials:    []study.Trial{doneTrial("1"), doneTrial("2"), doneTrial("3"), doneTrial("4")},
		},
		{
			name:          "study that is no longer launching completes trials but launches none",
			exp:           trialStudy(func(e *spb.Experiment) { e.Status.LaunchState = spb.ExperimentStatus_COMPLETED }),
			workUnits:     []*spb.WorkUnit{trialWorkUnit("1", wuCompleted)},
			trials:        []study.Trial{activeTrial("1")},
			suggested:     []study.Trial{activeTrial("2")},
			wantCompletes: []completeCall{{ID: "1", Metric: "accuracy", Value: reportedObjective}},
		},
		{
			name:             "exhausted search space completes the study",
			exp:              trialStudy(noChange),
			workUnits:        []*spb.WorkUnit{trialWorkUnit("1", wuCompleted)},
			trials:           []study.Trial{doneTrial("1")},
			wantSuggestCount: []int{2},
			wantLaunch:       []spb.ExperimentStatus_LaunchState{spb.ExperimentStatus_COMPLETED},
			wantDone:         true,
		},
		{
			name:             "no new suggestion while trials run waits",
			exp:              trialStudy(noChange),
			workUnits:        []*spb.WorkUnit{trialWorkUnit("1", wuRunning)},
			trials:           []study.Trial{activeTrial("1")},
			suggested:        []study.Trial{activeTrial("1")},
			wantSuggestCount: []int{2},
		},
	}
}

func TestReconcileTrials(t *testing.T) {
	for _, tt := range trialLoopCases() {
		t.Run(tt.name, func(t *testing.T) {
			ess := &fakeTrialESS{workUnits: tt.workUnits}
			engine := &fakeTrialEngine{trials: tt.trials, suggested: tt.suggested}
			done, err := reconcileTrials(context.Background(), ess, engine, 42, tt.exp)
			if err != nil {
				t.Fatalf("reconcileTrials() error = %v", err)
			}
			if done != tt.wantDone {
				t.Errorf("reconcileTrials() completed = %v, want %v", done, tt.wantDone)
			}
			if wantStudyCompletes := map[bool]int{true: 1}[tt.wantDone]; engine.studyCompletes != wantStudyCompletes {
				t.Errorf("CompleteStudy calls = %d, want %d", engine.studyCompletes, wantStudyCompletes)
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
			assertForwardedIDs(t, ess, engine)
		})
	}
}

// assertForwardedIDs requires every ESS call to name experiments/42 and every engine call xid 42.
func assertForwardedIDs(t *testing.T, ess *fakeTrialESS, engine *fakeTrialEngine) {
	t.Helper()
	for _, name := range ess.names {
		if name != "experiments/42" {
			t.Errorf("ESS call for %q, want experiments/42", name)
		}
	}
	for _, xid := range engine.xids {
		if xid != 42 {
			t.Errorf("engine call for xid %d, want 42", xid)
		}
	}
}

func TestReconcileTrials_PropagatesErrors(t *testing.T) {
	errBoom := errors.New("boom")
	fourDone := []*spb.WorkUnit{trialWorkUnit("1", wuCompleted), trialWorkUnit("2", wuCompleted), trialWorkUnit("3", wuCompleted), trialWorkUnit("4", wuCompleted)}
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
			engine: &fakeTrialEngine{trials: []study.Trial{activeTrial("1")}, completeErr: errBoom},
		},
		{name: "suggest trials", ess: &fakeTrialESS{}, engine: &fakeTrialEngine{suggestErr: errBoom}},
		{
			name:   "batch create",
			ess:    &fakeTrialESS{batchErr: errBoom},
			engine: &fakeTrialEngine{suggested: []study.Trial{activeTrial("1")}},
		},
		{
			name:   "complete study",
			ess:    &fakeTrialESS{workUnits: fourDone, launchErr: errBoom},
			engine: &fakeTrialEngine{trials: []study.Trial{doneTrial("1"), doneTrial("2"), doneTrial("3"), doneTrial("4")}},
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			_, err := reconcileTrials(context.Background(), tt.ess, tt.engine, 42, trialStudy(func(*spb.Experiment) {}))
			if !errors.Is(err, errBoom) {
				t.Errorf("reconcileTrials() error = %v, want %v", err, errBoom)
			}
		})
	}
}

func TestReconcileTrials_RejectsConfigWithoutMetric(t *testing.T) {
	exp := trialStudy(func(e *spb.Experiment) { e.GetStudyConfig().Metrics = nil })
	ess := &fakeTrialESS{workUnits: []*spb.WorkUnit{trialWorkUnit("1", wuCompleted)}}
	engine := &fakeTrialEngine{trials: []study.Trial{activeTrial("1")}}
	if _, err := reconcileTrials(context.Background(), ess, engine, 42, exp); err == nil {
		t.Error("reconcileTrials() without metrics error = nil, want error")
	}
	if len(engine.completes) != 0 {
		t.Errorf("CompleteTrial calls = %v, want none", engine.completes)
	}
}

func TestESSReconciler_LaunchesTrialsAfterCreateStudy(t *testing.T) {
	ess := &fakeTrialESS{fakeExperimentReader: fakeExperimentReader{exp: trialStudy(func(*spb.Experiment) {})}}
	engine := &fakeTrialEngine{suggested: []study.Trial{activeTrial("1")}}
	sched := &countingScheduler{}
	reconcile, err := NewESSReconciler(ess, &fakeObjectives{}, engine, sched)
	if err != nil {
		t.Fatalf("NewESSReconciler() error = %v", err)
	}
	delay, err := reconcile(context.Background(), 42)
	if err != nil {
		t.Fatalf("reconcile() error = %v", err)
	}
	if delay != defaultReconcileTickDelay {
		t.Errorf("reconcile() delay = %v, want %v", delay, defaultReconcileTickDelay)
	}
	if diff := cmp.Diff([]*spb.WorkUnit{wantWorkUnit("1")}, ess.created, protocmp.Transform()); diff != "" {
		t.Errorf("created work units mismatch (-want +got):\n%s", diff)
	}
	if engine.calls != 1 || engine.xid != 42 || sched.cancels != 0 {
		t.Errorf("CreateStudy calls = %d for xid %d, tick cancels = %d, want 1 call for xid 42 and no cancel", engine.calls, engine.xid, sched.cancels)
	}
	assertForwardedIDs(t, ess, engine)
}

func TestESSReconciler_ReturnsTrialLoopErrors(t *testing.T) {
	errBoom := errors.New("vizier down")
	ess := &fakeTrialESS{fakeExperimentReader: fakeExperimentReader{exp: trialStudy(func(*spb.Experiment) {})}}
	engine := &fakeTrialEngine{suggestErr: errBoom}
	reconcile, err := NewESSReconciler(ess, &fakeObjectives{}, engine, &countingScheduler{})
	if err != nil {
		t.Fatalf("NewESSReconciler() error = %v", err)
	}
	delay, err := reconcile(context.Background(), 42)
	if !errors.Is(err, errBoom) {
		t.Errorf("reconcile() error = %v, want %v", err, errBoom)
	}
	if delay != defaultReconcileTickDelay {
		t.Errorf("reconcile() delay = %v, want %v", delay, defaultReconcileTickDelay)
	}
}

func TestESSReconciler_CompletedStudyCancelsTick(t *testing.T) {
	ess := &fakeTrialESS{
		fakeExperimentReader: fakeExperimentReader{exp: trialStudy(func(*spb.Experiment) {})},
		workUnits:            []*spb.WorkUnit{trialWorkUnit("1", wuCompleted), trialWorkUnit("2", wuCompleted), trialWorkUnit("3", wuCompleted), trialWorkUnit("4", wuCompleted)},
	}
	engine := &fakeTrialEngine{trials: []study.Trial{doneTrial("1"), doneTrial("2"), doneTrial("3"), doneTrial("4")}}
	sched := &countingScheduler{}
	reconcile, err := NewESSReconciler(ess, &fakeObjectives{}, engine, sched)
	if err != nil {
		t.Fatalf("NewESSReconciler() error = %v", err)
	}
	delay, err := reconcile(context.Background(), 42)
	if err != nil {
		t.Fatalf("reconcile() error = %v", err)
	}
	if delay != 0 {
		t.Errorf("reconcile() delay = %v, want 0", delay)
	}
	if sched.adds != 1 || sched.cancels != 1 {
		t.Errorf("tick adds = %d, cancels = %d, want 1 and 1", sched.adds, sched.cancels)
	}
	if diff := cmp.Diff([]string{"10s|42"}, sched.scheduled); diff != "" {
		t.Errorf("scheduled ticks mismatch (-want +got):\n%s", diff)
	}
	if len(sched.payloads) != 1 || !strings.Contains(sched.payloads[0], `"experiments/42"`) {
		t.Errorf("tick payloads = %v, want one naming experiments/42", sched.payloads)
	}
	if diff := cmp.Diff([]string{"42"}, sched.cancelled); diff != "" {
		t.Errorf("cancelled ticks mismatch (-want +got):\n%s", diff)
	}
	if diff := cmp.Diff([]spb.ExperimentStatus_LaunchState{spb.ExperimentStatus_COMPLETED}, ess.launch); diff != "" {
		t.Errorf("launch state updates mismatch (-want +got):\n%s", diff)
	}
}
