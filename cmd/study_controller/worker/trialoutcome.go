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
	"fmt"
	"time"

	spb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/validator"
	"xmanager_cloud/pkg/study"
)

// objectiveReportGrace is how long after a trial work unit completes the controller waits for its
// objective metric to reach the metrics store, which ingests asynchronously, before it records the
// trial as infeasible.
const objectiveReportGrace = 2 * time.Minute

// ObjectiveReader reads the objective that a trial work unit reported to the metrics store.
type ObjectiveReader interface {
	// LatestObjective returns the value of metric that execution executionID of work unit workUnitID
	// of experiment xid reported last, and false when it never reported the metric.
	LatestObjective(ctx context.Context, xid, workUnitID, executionID int64, metric string) (float64, bool, error)
}

// trialOutcomeReader decides the engine outcome of terminal trial work units.
type trialOutcomeReader struct {
	objectives ObjectiveReader
	now        func() time.Time
}

// outcome returns the outcome of the terminal work unit wu for the study objective metric, and
// false while the outcome is not known yet: the work unit COMPLETED less than objectiveReportGrace
// ago and its objective has not been ingested. A COMPLETED work unit reports its latest objective;
// a COMPLETED work unit without an objective after the grace period, and FAILED or STOPPED work
// units, are infeasible.
func (r trialOutcomeReader) outcome(ctx context.Context, wu *spb.WorkUnit, metric string) (study.TrialOutcome, bool, error) {
	state := workUnitState(wu)
	if state != spb.WorkUnitStatus_COMPLETED {
		return infeasibleOutcome(metric, "trial work unit ended %s", state), true, nil
	}
	execution := wu.GetCurrentWorkUnitExecution()
	xid, wid, eid, err := validator.ValidateWorkUnitExecutionName(execution.GetName())
	if err != nil {
		return study.TrialOutcome{}, false, fmt.Errorf("trial work unit execution name %q: %w", execution.GetName(), err)
	}
	// Only the current execution counts: a restarted work unit must not report the objective of an
	// earlier execution.
	value, found, err := r.objectives.LatestObjective(ctx, xid, wid, eid, metric)
	if err != nil {
		return study.TrialOutcome{}, false, fmt.Errorf("read objective of %s: %w", execution.GetName(), err)
	}
	if found {
		return study.TrialOutcome{ObjectiveMetricID: metric, ObjectiveValue: value}, true, nil
	}
	completed := execution.GetCompleteTime()
	if completed != nil && r.now().Sub(completed.AsTime()) < objectiveReportGrace {
		return study.TrialOutcome{}, false, nil
	}
	return infeasibleOutcome(metric, "objective metric %q was not reported", metric), true, nil
}

// infeasibleOutcome returns an infeasible outcome with a formatted reason.
func infeasibleOutcome(metric, format string, args ...any) study.TrialOutcome {
	return study.TrialOutcome{Infeasible: true, InfeasibleReason: fmt.Sprintf(format, args...), ObjectiveMetricID: metric}
}
