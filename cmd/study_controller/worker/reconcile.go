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
	"strconv"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/encoding/protojson"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/structpb"
	spb "xmanager_cloud/api/protos/experiment"
	taskpb "xmanager_cloud/api/protos/task_queue"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/storage/state"
	"xmanager_cloud/internal/validator"
	"xmanager_cloud/pkg/study"
)

const (
	defaultReconcileTickDelay  = 10 * time.Second
	fallbackReconcileTickDelay = 30 * time.Second
	scheduleTimeout            = 2 * time.Second
	maxBatchCreateWorkUnits    = 500
)

// ExperimentReader fetches experiments, lists or creates work units, and updates study lifecycle
// state in the Experiment State Server.
type ExperimentReader interface {
	GetExperiment(ctx context.Context, name string) (*spb.Experiment, error)
	ListWorkUnits(ctx context.Context, experimentName string) ([]*spb.WorkUnit, error)
	BatchCreateWorkUnits(ctx context.Context, req *spb.BatchCreateWorkUnitsRequest) (*spb.BatchCreateWorkUnitsResponse, error)
	UpdateExperimentLaunchState(ctx context.Context, name string, launchState spb.ExperimentStatus_LaunchState) (*spb.Experiment, error)
	CompleteStudyFinalization(ctx context.Context, name string) (*spb.Experiment, error)
}

// StudyReconcileScheduler schedules, postpones, and cancels delayed study reconcile ticks.
type StudyReconcileScheduler interface {
	AddDelayedMessage(ctx context.Context, data string, delay time.Duration, dedupKey string) (scheduled bool, err error)
	PostponeDelayedMessage(ctx context.Context, data string, minDelay time.Duration, dedupKey string) (scheduled bool, err error)
	CancelDelayedMessage(ctx context.Context, dedupKey string) (cancelled bool, err error)
}

type studyReconciler struct {
	reader    ExperimentReader
	engine    study.StudyEngine
	scheduler StudyReconcileScheduler
}

// NewESSReconciler returns a ReconcileFunc that re-reads each ticked experiment from ESS using
// reader, gates reconciliation on experiment_type == STUDY and active or pending-finalization
// state, schedules the next periodic reconcile tick, registers studies in engine, reports newly
// terminal trial work units, dispatches suggested trials up to effective budget, closes launching
// on budget or search-space exhaustion, and durably finalizes inactive studies.
func NewESSReconciler(reader ExperimentReader, engine study.StudyEngine, scheduler StudyReconcileScheduler) (ReconcileFunc, error) {
	if reader == nil {
		return nil, errors.New("experiment reader must not be nil")
	}
	if engine == nil {
		return nil, errors.New("study engine must not be nil")
	}
	if scheduler == nil {
		return nil, errors.New("study reconcile scheduler must not be nil")
	}
	r := &studyReconciler{reader: reader, engine: engine, scheduler: scheduler}
	return r.reconcile, nil
}

func (r *studyReconciler) reconcile(ctx context.Context, xid int64) (time.Duration, error) {
	name := validator.ConstructExperimentName(xid)
	exp, err := r.reader.GetExperiment(ctx, name)
	if s, ok := status.FromError(err); ok && s.Code() == codes.NotFound {
		logging.Info(ctx, "Skipping study reconcile tick: experiment not found")
		return 0, nil
	}
	if err != nil {
		return fallbackReconcileTickDelay, fmt.Errorf("get experiment %s: %w", name, err)
	}
	if exp == nil {
		return fallbackReconcileTickDelay, fmt.Errorf("get experiment %s: received nil experiment", name)
	}
	if exp.GetExperimentType() != spb.Experiment_STUDY {
		logging.Info(ctx, "Skipping study reconcile tick: experiment is not a STUDY",
			"experiment_type", exp.GetExperimentType().String())
		return 0, nil
	}
	st := exp.GetStatus()
	isActive := st.GetActiveState() == spb.ExperimentStatus_ACTIVE
	if !isActive && !st.GetStudyFinalizationPending() {
		logging.Info(ctx, "Skipping study reconcile tick: study is not active",
			"active_state", st.GetActiveState().String(),
			"launch_state", st.GetLaunchState().String())
		return 0, nil
	}
	if err := scheduleReconcileTick(ctx, r.scheduler, name, xid, defaultReconcileTickDelay); err != nil {
		return defaultReconcileTickDelay, err
	}
	studyName, err := r.engine.CreateStudy(ctx, xid, exp.GetStudyConfig())
	if err != nil {
		return defaultReconcileTickDelay, err
	}
	if !isActive {
		logging.Info(ctx, "Finalizing inactive study in Vizier",
			"vizier_study", studyName,
			"active_state", st.GetActiveState().String(),
			"launch_state", st.GetLaunchState().String())
		return r.finalize(ctx, name, studyName, xid, exp.GetStudyConfig())
	}
	logging.Info(ctx, "Registered active study in Vizier",
		"vizier_study", studyName,
		"launch_state", st.GetLaunchState().String(),
		"max_trial_budget", exp.GetStudyConfig().GetMaxTrialBudget())
	return r.reconcileActive(ctx, name, studyName, xid, st.GetLaunchState(), exp.GetStudyConfig())
}

func (r *studyReconciler) reconcileActive(
	ctx context.Context,
	name, studyName string,
	xid int64,
	launchState spb.ExperimentStatus_LaunchState,
	cfg *spb.StudyConfig,
) (time.Duration, error) {
	workUnits, err := r.reader.ListWorkUnits(ctx, name)
	if err != nil {
		return defaultReconcileTickDelay, err
	}
	if err := reportTerminalTrials(ctx, r.engine, studyName, cfg, workUnits); err != nil {
		return defaultReconcileTickDelay, err
	}
	if launchState != spb.ExperimentStatus_LAUNCHING {
		return defaultReconcileTickDelay, nil
	}
	return r.dispatchTrials(ctx, name, studyName, xid, cfg, workUnits)
}

func (r *studyReconciler) dispatchTrials(
	ctx context.Context,
	name, studyName string,
	xid int64,
	cfg *spb.StudyConfig,
	workUnits []*spb.WorkUnit,
) (time.Duration, error) {
	totalTrials, activeTrials, existingTrialIDs := summarizeWorkUnits(workUnits)
	effectiveBudget := effectiveTrialBudget(cfg)
	if totalTrials >= effectiveBudget {
		return r.closeLaunch(ctx, name, studyName, xid, cfg)
	}
	count := min(int(cfg.GetMaxParallelTrials())-activeTrials, effectiveBudget-totalTrials, maxBatchCreateWorkUnits)
	if count <= 0 {
		return defaultReconcileTickDelay, nil
	}
	clientID := fmt.Sprintf("study-%d-trial-%d", xid, totalTrials)
	suggestions, err := r.engine.SuggestTrials(ctx, studyName, int32(count), clientID)
	if err != nil {
		return defaultReconcileTickDelay, err
	}
	if len(suggestions) == 0 {
		return r.closeLaunch(ctx, name, studyName, xid, cfg)
	}
	reqs := buildBatchWorkUnitRequests(name, cfg.GetTrialTemplate(), suggestions, existingTrialIDs)
	if len(reqs) == 0 {
		return defaultReconcileTickDelay, nil
	}
	if _, err := r.reader.BatchCreateWorkUnits(ctx, &spb.BatchCreateWorkUnitsRequest{
		Parent:   name,
		Requests: reqs,
	}); err != nil {
		return defaultReconcileTickDelay, err
	}
	if totalTrials+len(reqs) >= effectiveBudget {
		return r.closeLaunch(ctx, name, studyName, xid, cfg)
	}
	return defaultReconcileTickDelay, nil
}

func (r *studyReconciler) closeLaunch(
	ctx context.Context,
	name, studyName string,
	xid int64,
	cfg *spb.StudyConfig,
) (time.Duration, error) {
	updatedExp, err := r.reader.UpdateExperimentLaunchState(ctx, name, spb.ExperimentStatus_COMPLETED)
	if err != nil {
		return defaultReconcileTickDelay, fmt.Errorf("update experiment launch state %s: %w", name, err)
	}
	if updatedExp == nil {
		return defaultReconcileTickDelay, fmt.Errorf("update experiment launch state %s: received nil experiment", name)
	}
	if updatedExp.GetStatus().GetActiveState() != spb.ExperimentStatus_ACTIVE {
		return r.finalize(ctx, name, studyName, xid, cfg)
	}
	return defaultReconcileTickDelay, nil
}

func (r *studyReconciler) finalize(
	ctx context.Context,
	name, studyName string,
	xid int64,
	cfg *spb.StudyConfig,
) (time.Duration, error) {
	workUnits, err := r.reader.ListWorkUnits(ctx, name)
	if err != nil {
		return defaultReconcileTickDelay, err
	}
	if err := reportTerminalTrials(ctx, r.engine, studyName, cfg, workUnits); err != nil {
		return defaultReconcileTickDelay, err
	}
	if _, err := r.reader.CompleteStudyFinalization(ctx, name); err != nil {
		return defaultReconcileTickDelay, fmt.Errorf("complete study finalization %s: %w", name, err)
	}
	cancelReconcileTick(ctx, r.scheduler, xid)
	return 0, nil
}

func effectiveTrialBudget(cfg *spb.StudyConfig) int {
	budget := int(cfg.GetMaxTrialBudget())
	if budget <= 0 || cfg.GetAlgorithm() != "GRID_SEARCH" {
		return max(budget, 0)
	}
	params := cfg.GetParameters()
	if len(params) == 0 {
		return budget
	}
	limit := uint64(budget)
	gridSize := uint64(1)
	for _, p := range params {
		card, finite := finiteParamCardinality(p, limit)
		if !finite || card >= limit || gridSize > limit/card {
			return budget
		}
		gridSize *= card
		if gridSize >= limit {
			return budget
		}
	}
	return int(gridSize)
}

func finiteParamCardinality(p *spb.ParameterSpec, limit uint64) (uint64, bool) {
	if p == nil {
		return 0, false
	}
	switch v := p.GetParameterValueSpec().(type) {
	case *spb.ParameterSpec_CategoricalValueSpec:
		n := uint64(len(v.CategoricalValueSpec.GetValues()))
		return n, n > 0
	case *spb.ParameterSpec_DiscreteValueSpec:
		n := uint64(len(v.DiscreteValueSpec.GetValues()))
		return n, n > 0
	case *spb.ParameterSpec_IntegerValueSpec:
		spec := v.IntegerValueSpec
		if spec == nil || spec.GetMinValue() > spec.GetMaxValue() {
			return 0, false
		}
		diff := uint64(spec.GetMaxValue()) - uint64(spec.GetMinValue())
		if diff >= limit {
			return limit, true
		}
		return diff + 1, true
	default:
		return 0, false
	}
}

func reportTerminalTrials(ctx context.Context, engine study.StudyEngine, studyName string, cfg *spb.StudyConfig, workUnits []*spb.WorkUnit) error {
	terminalInVizier, err := engine.ListTerminalTrialIDs(ctx, studyName)
	if err != nil {
		return err
	}
	if terminalInVizier == nil {
		terminalInVizier = make(map[string]bool)
	}
	metricID := primaryMetricID(cfg)
	var errs []error
	for _, wu := range workUnits {
		params, ok := terminalTrialCompletion(studyName, metricID, wu, terminalInVizier)
		if !ok {
			continue
		}
		if err := engine.CompleteTrial(ctx, params); err != nil {
			errs = append(errs, fmt.Errorf("complete trial %s: %w", params.TrialID, err))
			if ctx.Err() != nil {
				break
			}
			continue
		}
		terminalInVizier[params.TrialID] = true
	}
	return errors.Join(errs...)
}

func terminalTrialCompletion(
	studyName, metricID string,
	wu *spb.WorkUnit,
	terminalInVizier map[string]bool,
) (study.CompleteTrialParams, bool) {
	if wu == nil {
		return study.CompleteTrialParams{}, false
	}
	trialID := wu.GetTrialId()
	if trialID == "" || terminalInVizier[trialID] {
		return study.CompleteTrialParams{}, false
	}
	switch wu.GetCurrentWorkUnitExecution().GetStatus().GetState() {
	case spb.WorkUnitStatus_COMPLETED:
		return study.CompleteTrialParams{
			StudyName: studyName,
			TrialID:   trialID,
			MetricID:  metricID,
		}, true
	case spb.WorkUnitStatus_FAILED:
		return study.CompleteTrialParams{
			StudyName:        studyName,
			TrialID:          trialID,
			Infeasible:       true,
			InfeasibleReason: "work unit failed",
		}, true
	case spb.WorkUnitStatus_STOPPED:
		return study.CompleteTrialParams{
			StudyName:        studyName,
			TrialID:          trialID,
			Infeasible:       true,
			InfeasibleReason: "work unit stopped",
		}, true
	default:
		return study.CompleteTrialParams{}, false
	}
}

func primaryMetricID(cfg *spb.StudyConfig) string {
	if metrics := cfg.GetMetrics(); len(metrics) > 0 {
		return metrics[0].GetMetricId()
	}
	return ""
}

func summarizeWorkUnits(workUnits []*spb.WorkUnit) (totalTrials, activeTrials int, existing map[string]struct{}) {
	existing = make(map[string]struct{}, len(workUnits))
	for _, wu := range workUnits {
		if wu == nil {
			continue
		}
		totalTrials++
		if id := wu.GetTrialId(); id != "" {
			existing[id] = struct{}{}
		}
		if !slices.Contains(state.WorkUnitTerminalStates, wu.GetCurrentWorkUnitExecution().GetStatus().GetState()) {
			activeTrials++
		}
	}
	return totalTrials, activeTrials, existing
}

func buildBatchWorkUnitRequests(
	experimentName string,
	tmpl *spb.TrialTemplate,
	suggestions []study.TrialSuggestion,
	existingTrialIDs map[string]struct{},
) []*spb.CreateWorkUnitRequest {
	seen := make(map[string]struct{}, len(suggestions))
	reqs := make([]*spb.CreateWorkUnitRequest, 0, len(suggestions))
	for _, s := range suggestions {
		if s.TrialID == "" {
			continue
		}
		if _, exists := existingTrialIDs[s.TrialID]; exists {
			continue
		}
		if _, dup := seen[s.TrialID]; dup {
			continue
		}
		seen[s.TrialID] = struct{}{}
		var exec *spb.Executable
		if tmpl.GetExecutable() != nil {
			exec = proto.Clone(tmpl.GetExecutable()).(*spb.Executable)
		}
		var params *structpb.Struct
		if s.Parameters != nil {
			params = proto.Clone(s.Parameters).(*structpb.Struct)
		}
		reqs = append(reqs, &spb.CreateWorkUnitRequest{
			Parent: experimentName,
			WorkUnit: &spb.WorkUnit{
				WorkUnitType: spb.WorkUnit_STANDARD,
				Executable:   exec,
				Priority:     tmpl.GetPriority(),
				Parameters:   params,
				TrialId:      s.TrialID,
			},
		})
	}
	return reqs
}

func cancelReconcileTick(ctx context.Context, scheduler StudyReconcileScheduler, xid int64) {
	cancelCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), scheduleTimeout)
	defer cancel()
	if _, err := scheduler.CancelDelayedMessage(cancelCtx, strconv.FormatInt(xid, 10)); err != nil {
		// Log only the Redis cancellation error; never log study config or payload contents.
		logging.Warn(ctx, "Failed to cancel pending study reconcile tick", "error", err)
	}
}

func scheduleReconcileTick(ctx context.Context, scheduler StudyReconcileScheduler, name string, xid int64, delay time.Duration) error {
	return scheduleReconcileTickWith(ctx, scheduler.AddDelayedMessage, name, xid, delay)
}

func scheduleReconcileTickWith(
	ctx context.Context,
	scheduleFn func(context.Context, string, time.Duration, string) (bool, error),
	name string,
	xid int64,
	delay time.Duration,
) error {
	payload, err := protojson.Marshal(&taskpb.StudyReconcilePayload{Experiment: proto.String(name)})
	if err != nil {
		return fmt.Errorf("encode study reconcile payload: %w", err)
	}
	schedCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), scheduleTimeout)
	defer cancel()
	if _, err := scheduleFn(schedCtx, string(payload), delay, strconv.FormatInt(xid, 10)); err != nil {
		return fmt.Errorf("schedule study reconcile tick: %w", err)
	}
	return nil
}
