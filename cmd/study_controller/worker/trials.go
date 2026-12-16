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
	"slices"

	"google.golang.org/protobuf/proto"
	spb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/storage/state"
	"xmanager_cloud/pkg/study"
)

// maxTrialLaunchesPerTick caps the work units created per reconcile at the BatchCreateWorkUnits
// request limit of ESS.
const maxTrialLaunchesPerTick = 500

// StudyESS is the part of the Experiment State Server that the study controller uses.
type StudyESS interface {
	ExperimentReader
	// ListAllWorkUnits returns every work unit of the named experiment.
	ListAllWorkUnits(ctx context.Context, parent string) ([]*spb.WorkUnit, error)
	// BatchCreateWorkUnits atomically creates workUnits in the named experiment.
	BatchCreateWorkUnits(ctx context.Context, parent string, workUnits []*spb.WorkUnit) error
	// UpdateExperimentLaunchState sets the launch state of the named experiment.
	UpdateExperimentLaunchState(ctx context.Context, name string, state spb.ExperimentStatus_LaunchState) error
}

// trialLoop advances the trials of studies that have a trial_template.
type trialLoop struct {
	ess      StudyESS
	engine   study.StudyEngine
	outcomes trialOutcomeReader
}

// trialSnapshot summarizes the trial work units of a study at the start of a reconcile.
type trialSnapshot struct {
	created  int
	running  int
	withUnit map[string]bool
}

// trialCompletion is the result of completing the engine trials of terminal work units.
type trialCompletion struct {
	// completed holds the IDs of the trials that the engine has an outcome for.
	completed map[string]bool
	// pending counts terminal work units whose outcome is not known yet.
	pending int
}

// reconcile advances the trials of the active study exp, identified by xid, and reports whether it
// completed the study. It keeps no state between ticks: work units in ESS, trials in the engine
// and reported metrics are the source of truth, so a repeated or interrupted reconcile converges.
// It completes the engine trials of terminal work units and, while the study is LAUNCHING,
// launches suggested trials as parallelism and budget allow and completes the study once the
// budget is used and every trial has an outcome. Studies without a trial_template are only
// registered.
func (l trialLoop) reconcile(ctx context.Context, xid int64, exp *spb.Experiment) (bool, error) {
	cfg := exp.GetStudyConfig()
	if cfg.GetTrialTemplate() == nil {
		return false, nil
	}
	workUnits, err := l.ess.ListAllWorkUnits(ctx, exp.GetName())
	if err != nil {
		return false, err
	}
	trials, err := l.engine.ListTrials(ctx, xid)
	if err != nil {
		return false, err
	}
	done, err := l.completeFinishedTrials(ctx, xid, cfg, workUnits, trials)
	if err != nil {
		return false, err
	}
	if exp.GetStatus().GetLaunchState() != spb.ExperimentStatus_LAUNCHING {
		return false, nil
	}
	engineDone, err := l.engine.IsStudyCompleted(ctx, xid)
	if err != nil {
		return false, err
	}
	if engineDone {
		// A previous reconcile completed the engine study but not the ESS study (e.g. it crashed
		// or ESS failed in between). The engine study is immutable, so finish the ESS side only.
		return true, l.completeStudy(ctx, xid, exp)
	}
	snap := snapshotTrials(workUnits)
	if snap.created >= int(cfg.GetMaxTrialBudget()) {
		return l.completeStudyWhenSettled(ctx, xid, exp, snap, done)
	}
	return l.launchTrials(ctx, xid, exp, snap, done, activeTrialsWithUnit(trials, snap, done))
}

// launchTrials creates work units for new trials, up to the free parallelism, the remaining budget
// and maxTrialLaunchesPerTick, and reports whether it completed the study instead. SuggestTrials
// returns the client's active trials first, so it asks for the active trials that have a work unit
// plus the free slots: active trials without a work unit (suggested before a crash but never
// launched) fill the free slots before the engine suggests new ones.
func (l trialLoop) launchTrials(ctx context.Context, xid int64, exp *spb.Experiment, snap trialSnapshot, done trialCompletion, activeWithUnit int) (bool, error) {
	cfg := exp.GetStudyConfig()
	free := min(int(cfg.GetMaxParallelTrials())-snap.running, int(cfg.GetMaxTrialBudget())-snap.created, maxTrialLaunchesPerTick)
	if free <= 0 {
		return false, nil
	}
	suggested, err := l.engine.SuggestTrials(ctx, xid, activeWithUnit+free, trialClientID(xid))
	if err != nil {
		return false, err
	}
	workUnits := newTrialWorkUnits(cfg.GetTrialTemplate(), suggested, snap.withUnit, free)
	if len(workUnits) == 0 {
		// The search space is exhausted (e.g. a finished grid) before the budget is used.
		return l.completeStudyWhenSettled(ctx, xid, exp, snap, done)
	}
	if err := l.ess.BatchCreateWorkUnits(ctx, exp.GetName(), workUnits); err != nil {
		return false, err
	}
	logging.Info(ctx, "Launched study trials", "count", len(workUnits), "created", snap.created+len(workUnits), "max_trial_budget", cfg.GetMaxTrialBudget())
	return false, nil
}

// completeFinishedTrials records the outcome of every terminal trial work unit whose engine trial
// is not completed yet; see trialOutcomeReader.outcome.
func (l trialLoop) completeFinishedTrials(ctx context.Context, xid int64, cfg *spb.StudyConfig, workUnits []*spb.WorkUnit, trials []study.Trial) (trialCompletion, error) {
	if len(cfg.GetMetrics()) == 0 {
		return trialCompletion{}, errors.New("study config has no objective metric")
	}
	metric := cfg.GetMetrics()[0].GetMetricId()
	done := trialCompletion{completed: make(map[string]bool, len(trials))}
	for _, t := range trials {
		done.completed[t.ID] = t.Completed
	}
	for _, wu := range workUnits {
		id := wu.GetTrialId()
		if done.completed[id] || !slices.Contains(state.WorkUnitTerminalStates, workUnitState(wu)) {
			continue
		}
		outcome, known, err := l.outcomes.outcome(ctx, wu, metric)
		if err != nil {
			return trialCompletion{}, err
		}
		if !known {
			done.pending++
			continue
		}
		if err := l.engine.CompleteTrial(ctx, xid, id, outcome); err != nil {
			return trialCompletion{}, err
		}
		done.completed[id] = true
	}
	return done, nil
}

// completeStudyWhenSettled completes the study once no trial work unit runs and every trial has an
// outcome, and reports whether it did.
func (l trialLoop) completeStudyWhenSettled(ctx context.Context, xid int64, exp *spb.Experiment, snap trialSnapshot, done trialCompletion) (bool, error) {
	if snap.running > 0 || done.pending > 0 {
		return false, nil
	}
	return true, l.completeStudy(ctx, xid, exp)
}

// completeStudy marks the study completed in the engine, then sets the launch state of the
// LAUNCHING study to COMPLETED, which ends it in ESS once all of its work units are terminal. The
// engine goes first so that a failure is retried on the next tick while the study is still active.
func (l trialLoop) completeStudy(ctx context.Context, xid int64, exp *spb.Experiment) error {
	if err := l.engine.CompleteStudy(ctx, xid); err != nil {
		return err
	}
	if err := l.ess.UpdateExperimentLaunchState(ctx, exp.GetName(), spb.ExperimentStatus_COMPLETED); err != nil {
		return err
	}
	logging.Info(ctx, "Completed study")
	return nil
}

// snapshotTrials counts the created and running trial work units and records their trial IDs.
func snapshotTrials(workUnits []*spb.WorkUnit) trialSnapshot {
	snap := trialSnapshot{created: len(workUnits), withUnit: make(map[string]bool, len(workUnits))}
	for _, wu := range workUnits {
		snap.withUnit[wu.GetTrialId()] = true
		if !slices.Contains(state.WorkUnitTerminalStates, workUnitState(wu)) {
			snap.running++
		}
	}
	return snap
}

// activeTrialsWithUnit counts the engine trials in the ACTIVE state that have a work unit and no
// outcome: their work unit runs, or it ended and its objective is still pending. SuggestTrials
// returns them again before any other trial.
func activeTrialsWithUnit(trials []study.Trial, snap trialSnapshot, done trialCompletion) int {
	count := 0
	for _, t := range trials {
		if t.Active && snap.withUnit[t.ID] && !done.completed[t.ID] {
			count++
		}
	}
	return count
}

// newTrialWorkUnits builds up to limit work units from the suggested trials that have no work unit
// yet. Each runs a copy of tmpl with the trial ID and parameters; the actuator substitutes the
// parameters when it builds the JobSet.
func newTrialWorkUnits(tmpl *spb.Executable, suggested []study.Trial, withUnit map[string]bool, limit int) []*spb.WorkUnit {
	var workUnits []*spb.WorkUnit
	for _, t := range suggested {
		if len(workUnits) == limit {
			break
		}
		if withUnit[t.ID] {
			continue
		}
		workUnits = append(workUnits, &spb.WorkUnit{
			WorkUnitType: spb.WorkUnit_STANDARD,
			Executable:   proto.Clone(tmpl).(*spb.Executable),
			TrialId:      t.ID,
			Parameters:   t.Parameters,
		})
	}
	return workUnits
}

// workUnitState returns the state of the current execution of wu.
func workUnitState(wu *spb.WorkUnit) spb.WorkUnitStatus_WorkUnitState {
	return wu.GetCurrentWorkUnitExecution().GetStatus().GetState()
}

// trialClientID is the engine client ID of the study controller for study xid.
func trialClientID(xid int64) string {
	return fmt.Sprintf("study-%d", xid)
}
