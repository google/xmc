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

package metricsquery

import (
	"context"
	"fmt"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

// Goal specifies whether higher or lower values of a metric are better.
type Goal int

const (
	// GoalUnspecified is the zero value and is rejected by goal-aware queries.
	GoalUnspecified Goal = iota
	// GoalMaximize selects the highest observed step value.
	GoalMaximize
	// GoalMinimize selects the lowest observed step value.
	GoalMinimize
)

// WorkUnitMetricValue is one selected per-step aggregated metric value for a work unit.
type WorkUnitMetricValue struct {
	WorkUnitID int64
	Value      float64
	Step       int64
	Timestamp  time.Time
}

// dedupedStepMetricsSQL defines the ClickHouse CTEs that retain only the latest execution_id across
// all jobs and replicas for each (work_unit_id, metric_name, step) and average finite metric values
// across jobs and replicas. Filtering isFinite after computing max(execution_id) prevents stale
// earlier executions from leaking when the latest execution reported NaN or Inf.
// Placeholders: table, WHERE clause.
const dedupedStepMetricsSQL = `
	WITH latest_exec AS (
		SELECT
			work_unit_id,
			metric_name,
			step,
			execution_id,
			metric_value,
			timestamp,
			max(execution_id) OVER (PARTITION BY work_unit_id, metric_name, step) AS max_execution_id
		FROM %s
		WHERE %s
	),
	step_metrics AS (
		SELECT
			work_unit_id,
			metric_name,
			step,
			avg(metric_value) AS step_value,
			max(timestamp) AS step_timestamp
		FROM latest_exec
		WHERE execution_id = max_execution_id AND isFinite(metric_value)
		GROUP BY work_unit_id, metric_name, step
		HAVING isFinite(step_value)
	)
`

// clickHouseBestByWorkUnitSQL selects each work unit's goal-best step from step_metrics, breaking
// ties deterministically by highest step and then latest timestamp.
// Placeholders: dedupedStepMetricsCTE, sort direction (DESC or ASC).
const clickHouseBestByWorkUnitSQL = `%s
	SELECT
		work_unit_id,
		step_value,
		step,
		step_timestamp
	FROM step_metrics
	ORDER BY work_unit_id ASC, step_value %s, step DESC, step_timestamp DESC
	LIMIT 1 BY work_unit_id;
`

// QueryBestByWorkUnit returns the goal-best per-step aggregated value of metricName for each work
// unit of experiment xid, ordered by ascending work unit ID. Each step is deduplicated to the
// maximum execution_id across all jobs and replicas and then averaged across jobs and replicas,
// ignoring non-finite values. Ties on equal value break by highest step, then latest timestamp.
func (q *Querier) QueryBestByWorkUnit(ctx context.Context, xid int64, metricName string, goal Goal) ([]WorkUnitMetricValue, error) {
	if metricName == "" {
		return nil, fmt.Errorf("metric name must not be empty")
	}
	orderDir, err := bestValueOrderDirection(goal)
	if err != nil {
		return nil, err
	}
	if q.backend.dialect() == dialectBigQuery {
		return nil, status.Errorf(codes.Unimplemented, "best metric query by work unit is not supported on BigQuery")
	}

	pred := buildWhereClause(MetricFilter{XID: xid, MetricNames: []string{metricName}})
	query := fmt.Sprintf(clickHouseBestByWorkUnitSQL, dedupedStepMetricsCTE(q.table, pred.whereClause), orderDir)
	return queryAll(ctx, q.backend, "best metric by work unit", query, pred.args, scanWorkUnitMetricValue)
}

// dedupedStepMetricsCTE formats the shared ClickHouse per-step dedup and average CTE for table and
// whereClause.
func dedupedStepMetricsCTE(table, whereClause string) string {
	return fmt.Sprintf(dedupedStepMetricsSQL, table, whereClause)
}

func bestValueOrderDirection(goal Goal) (string, error) {
	switch goal {
	case GoalMaximize:
		return "DESC", nil
	case GoalMinimize:
		return "ASC", nil
	default:
		return "", fmt.Errorf("unsupported metric goal: %d", goal)
	}
}

func scanWorkUnitMetricValue(r rows) (WorkUnitMetricValue, error) {
	var v WorkUnitMetricValue
	err := r.Scan(&v.WorkUnitID, &v.Value, &v.Step, &v.Timestamp)
	return v, err
}
