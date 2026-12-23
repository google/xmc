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

package dataengine

import (
	"context"
	"fmt"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	dpb "xmanager_cloud/api/protos/dashboard"
	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/validator"
	"xmanager_cloud/pkg/metricsquery"
)

// workUnitPageSize is the page size used to read every work unit of a study.
const workUnitPageSize = 500

// workUnitOrderBy lists work units in ascending work unit ID order on both storage backends, so
// trajectories come back in trial order without relying on a backend's default ordering.
const workUnitOrderBy = "work_unit_id"

// StudyReader reads the study experiments and work units that PARALLEL_COORDINATES plots are drawn
// from. It is the subset of the experiment store (storage.Storage) that the engine needs.
type StudyReader interface {
	FetchExperiment(ctx context.Context, xid int64) (*essmsgpb.Experiment, error)
	ListWorkUnits(ctx context.Context, parent string, pageSize int32, pageToken, filter, orderBy string, staleness time.Duration) ([]*essmsgpb.WorkUnit, string, error)
}

// fetchParallelCoordinatesData builds a PARALLEL_COORDINATES plot of a study: one axis per
// parameter of its study configuration, its objective metric with observed bounds, and one
// trajectory per work unit with its trial ID, populated parameters, and goal-best objective value.
func (e *DataEngine) fetchParallelCoordinatesData(ctx context.Context, xid int64, plot *dpb.PlotSpec) ([]*dpb.ChartData_PlotData, error) {
	if e.studies == nil {
		return nil, fmt.Errorf("the study reader is not configured: %w", grpcerr.ErrFailedPrecondition)
	}
	config, err := fetchStudyConfig(ctx, e.studies, xid)
	if err != nil {
		return nil, err
	}
	trajectories, err := listRunTrajectories(ctx, e.studies, xid, config.GetParameters())
	if err != nil {
		return nil, err
	}
	objective := objectiveFromStudyConfig(config)
	if err := e.populateObjectives(ctx, xid, objective, trajectories); err != nil {
		return nil, err
	}
	return []*dpb.ChartData_PlotData{{
		PlotId: plot.GetPlotId(),
		Type:   dpb.PlotType_PARALLEL_COORDINATES,
		Content: &dpb.ChartData_PlotData_ParallelCoordinatesData{ParallelCoordinatesData: &dpb.ParallelCoordinatesData{
			Axes:         axesFromStudyConfig(config),
			Objective:    objective,
			Trajectories: trajectories,
		}},
	}}, nil
}

// fetchStudyConfig reads the study configuration of a STUDY experiment.
func fetchStudyConfig(ctx context.Context, studies StudyReader, xid int64) (*essmsgpb.StudyConfig, error) {
	experiment, err := studies.FetchExperiment(ctx, xid)
	if err != nil {
		return nil, fmt.Errorf("failed to read experiment %d: %w", xid, err)
	}
	if experiment.GetExperimentType() != essmsgpb.Experiment_STUDY || experiment.GetStudyConfig() == nil {
		return nil, fmt.Errorf("experiment %d is not a study with a study configuration: %w", xid, grpcerr.ErrFailedPrecondition)
	}
	return experiment.GetStudyConfig(), nil
}

// listRunTrajectories reads every work unit of the experiment, following the page tokens to the
// end, and returns their trajectories in the store's order (ascending work unit ID). The result is
// not capped: a study's work unit count is bounded by its max_trial_budget, which ESS clamps to the
// hpo component's maxTrialBudget.
func listRunTrajectories(ctx context.Context, studies StudyReader, xid int64, params []*essmsgpb.ParameterSpec) ([]*dpb.ParallelCoordinatesData_RunTrajectory, error) {
	parent := validator.ConstructExperimentName(xid)
	trajectories := []*dpb.ParallelCoordinatesData_RunTrajectory{}
	pageToken := ""
	for {
		workUnits, nextPageToken, err := studies.ListWorkUnits(ctx, parent, workUnitPageSize, pageToken, "", workUnitOrderBy, 0)
		if err != nil {
			return nil, fmt.Errorf("failed to list the work units of experiment %d: %w", xid, err)
		}
		if trajectories, err = appendRunTrajectories(trajectories, workUnits, params); err != nil {
			return nil, err
		}
		if nextPageToken == "" {
			return trajectories, nil
		}
		// A store that hands back the token it was given would make this loop spin forever.
		if nextPageToken == pageToken {
			return nil, fmt.Errorf("listing the work units of experiment %d returned the same page token twice: %w", xid, grpcerr.ErrInternal)
		}
		pageToken = nextPageToken
	}
}

// appendRunTrajectories appends the trajectories of a page of work units.
func appendRunTrajectories(trajectories []*dpb.ParallelCoordinatesData_RunTrajectory, workUnits []*essmsgpb.WorkUnit, params []*essmsgpb.ParameterSpec) ([]*dpb.ParallelCoordinatesData_RunTrajectory, error) {
	for _, workUnit := range workUnits {
		trajectory, err := runTrajectory(workUnit, params)
		if err != nil {
			return nil, err
		}
		trajectories = append(trajectories, trajectory)
	}
	return trajectories, nil
}

// runTrajectory describes one work unit: its ID, its opaque optimizer trial ID, the state of its
// current execution, its creation and completion times, and its declared numeric and categorical
// parameter values.
func runTrajectory(workUnit *essmsgpb.WorkUnit, params []*essmsgpb.ParameterSpec) (*dpb.ParallelCoordinatesData_RunTrajectory, error) {
	_, wid, err := validator.ValidateWorkUnitName(workUnit.GetName())
	if err != nil {
		// A malformed name read back from storage is a server fault, not a caller error.
		return nil, fmt.Errorf("stored work unit %q has an invalid name (%v): %w", workUnit.GetName(), err, grpcerr.ErrInternal)
	}
	execution := workUnit.GetCurrentWorkUnitExecution()
	numeric, categorical := trajectoryParameters(workUnit, params)
	return &dpb.ParallelCoordinatesData_RunTrajectory{
		Wid:               wid,
		State:             dpb.ParallelCoordinatesData_RunTrajectory_WorkUnitState(execution.GetStatus().GetState()),
		CreateTime:        workUnit.GetCreateTime(),
		CompleteTime:      execution.GetCompleteTime(),
		NumericValues:     numeric,
		CategoricalValues: categorical,
		TrialId:           workUnit.GetTrialId(),
	}, nil
}

// populateObjectives queries goal-best objective values once per study, joins finite results onto
// trajectories by work unit ID, and populates observed objective bounds. If the configured metrics
// store returns codes.Unimplemented (e.g., BigQuery), it logs a warning and leaves objective values
// unset with default [0, 1] bounds.
func (e *DataEngine) populateObjectives(ctx context.Context, xid int64, objective *dpb.ParallelCoordinatesData_Objective, trajectories []*dpb.ParallelCoordinatesData_RunTrajectory) error {
	if objective == nil {
		return nil
	}
	if len(trajectories) == 0 {
		applyObjectiveBounds(objective, trajectories)
		return nil
	}
	querier := e.activeQuerier()
	if querier == nil {
		return fmt.Errorf("the metrics querier is not configured: %w", grpcerr.ErrFailedPrecondition)
	}
	goal, err := metricsQueryGoal(objective.GetGoal())
	if err != nil {
		return err
	}
	values, err := querier.QueryBestByWorkUnit(ctx, xid, objective.GetMetricId(), goal)
	if err != nil {
		if status.Code(err) == codes.Unimplemented {
			logging.Warn(ctx, "Objective aggregation is not supported by the configured metrics store; omitting objective values",
				"xid", xid, "metric_id", objective.GetMetricId(), "error", err)
			applyObjectiveBounds(objective, trajectories)
			return nil
		}
		return fmt.Errorf("failed to query objective %q for experiment %d: %w", objective.GetMetricId(), xid, err)
	}
	joinObjectiveValues(trajectories, values)
	applyObjectiveBounds(objective, trajectories)
	return nil
}

func metricsQueryGoal(goal dpb.ParallelCoordinatesData_Objective_GoalType) (metricsquery.Goal, error) {
	switch goal {
	case dpb.ParallelCoordinatesData_Objective_MAXIMIZE:
		return metricsquery.GoalMaximize, nil
	case dpb.ParallelCoordinatesData_Objective_MINIMIZE:
		return metricsquery.GoalMinimize, nil
	default:
		return metricsquery.GoalUnspecified, fmt.Errorf("unsupported objective goal %v: %w", goal, grpcerr.ErrFailedPrecondition)
	}
}

func joinObjectiveValues(trajectories []*dpb.ParallelCoordinatesData_RunTrajectory, values []metricsquery.WorkUnitMetricValue) {
	byWID := make(map[int64]float64, len(values))
	for _, v := range values {
		if isFinite(v.Value) {
			byWID[v.WorkUnitID] = v.Value
		}
	}
	for _, t := range trajectories {
		if val, ok := byWID[t.GetWid()]; ok {
			v := val
			t.ObjectiveValue = &v
		}
	}
}

// applyObjectiveBounds computes Objective.MinValue and Objective.MaxValue across all present,
// finite objective values regardless of work unit state, falling back to [0, 1] when none exist.
func applyObjectiveBounds(objective *dpb.ParallelCoordinatesData_Objective, trajectories []*dpb.ParallelCoordinatesData_RunTrajectory) {
	found := false
	var minVal, maxVal float64
	for _, t := range trajectories {
		if t.ObjectiveValue == nil || !isFinite(*t.ObjectiveValue) {
			continue
		}
		v := *t.ObjectiveValue
		if !found {
			minVal, maxVal, found = v, v, true
			continue
		}
		minVal = min(minVal, v)
		maxVal = max(maxVal, v)
	}
	if !found {
		objective.MinValue = 0
		objective.MaxValue = 1
		return
	}
	objective.MinValue = minVal
	objective.MaxValue = maxVal
}
