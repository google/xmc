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

// DefaultMaxStepSeriesPoints is the per-work-unit point cap enforced in SQL by
// QueryWorkUnitStepSeries before downsampling deduplicated steps into buckets.
const DefaultMaxStepSeriesPoints = 1000

// WorkUnitMetricValue is one selected per-step aggregated metric value for a work unit.
type WorkUnitMetricValue struct {
	WorkUnitID int64
	Value      float64
	Step       int64
	Timestamp  time.Time
}

// WorkUnitStepPoint is one deduplicated (or bucket-aggregated) metric point for a work unit.
// When the parent series is not downsampled, Value, Min, and Max are equal. When downsampled,
// Step is the first step in the bucket, Value is the average across steps in the bucket, and
// Timestamp is the latest timestamp in the bucket.
type WorkUnitStepPoint struct {
	Step      int64
	Value     float64
	Min       float64
	Max       float64
	Timestamp time.Time
}

// WorkUnitStepSeries is the step-ordered deduplicated metric series for one work unit.
type WorkUnitStepSeries struct {
	WorkUnitID      int64
	Points          []WorkUnitStepPoint
	Downsampled     bool
	MixedExecutions bool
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
			max(timestamp) AS step_timestamp,
			max(execution_id) AS step_execution_id
		FROM latest_exec
		WHERE execution_id = max_execution_id AND isFinite(metric_value)
		GROUP BY work_unit_id, metric_name, step
		HAVING isFinite(step_value)
	)`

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

// clickHouseLatestByWorkUnitSQL selects each work unit's highest step from step_metrics, breaking
// ties deterministically by latest timestamp. Placeholder: dedupedStepMetricsCTE.
const clickHouseLatestByWorkUnitSQL = `%s
	SELECT work_unit_id, step_value, step, step_timestamp
	FROM step_metrics
	ORDER BY work_unit_id ASC, step DESC, step_timestamp DESC
	LIMIT 1 BY work_unit_id;
`

// clickHouseStepSeriesByWorkUnitSQL returns each work unit's deduplicated step series ordered by
// ascending step. MixedExecutions is computed across deduplicated steps before downsampling. When
// a work unit has more deduplicated steps than the cap, contiguous sorted steps are aggregated into
// cap rank-based buckets with average, minimum, and maximum values; Step carries the bucket's first
// observed step so large, sparse, and negative Int64 steps never overflow.
// Placeholders: dedupedStepMetricsCTE, maxPoints (three times).
const clickHouseStepSeriesByWorkUnitSQL = `%s,
	ranked_steps AS (
		SELECT
			work_unit_id,
			step,
			step_value,
			step_timestamp,
			row_number() OVER (PARTITION BY work_unit_id ORDER BY step ASC) - 1 AS step_rank,
			count() OVER (PARTITION BY work_unit_id) AS step_count,
			min(step_execution_id) OVER (PARTITION BY work_unit_id) != max(step_execution_id) OVER (PARTITION BY work_unit_id) AS mixed_executions
		FROM step_metrics
	)
	SELECT
		work_unit_id,
		min(step) AS bucket_step,
		avg(step_value) AS avg_val,
		min(step_value) AS min_val,
		max(step_value) AS max_val,
		max(step_timestamp) AS max_ts,
		toBool(any(step_count > %d)) AS downsampled,
		toBool(any(mixed_executions)) AS mixed_executions
	FROM ranked_steps
	GROUP BY
		work_unit_id,
		if(step_count > %d, intDiv(toInt128(step_rank) * toInt128(%d), toInt128(step_count)), toInt128(step_rank))
	ORDER BY work_unit_id ASC, bucket_step ASC;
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

// QueryLatestByWorkUnit returns the highest-step per-step aggregated value of metricName for each
// work unit of experiment xid, ordered by ascending work unit ID. Each step is deduplicated to the
// maximum execution_id across all jobs and replicas and then averaged across jobs and replicas,
// ignoring non-finite values. Ties on equal step break by latest timestamp.
func (q *Querier) QueryLatestByWorkUnit(ctx context.Context, xid int64, metricName string) ([]WorkUnitMetricValue, error) {
	if metricName == "" {
		return nil, fmt.Errorf("metric name must not be empty")
	}
	if q.backend.dialect() == dialectBigQuery {
		return nil, status.Errorf(codes.Unimplemented, "latest metric query by work unit is not supported on BigQuery")
	}

	pred := buildWhereClause(MetricFilter{XID: xid, MetricNames: []string{metricName}})
	query := fmt.Sprintf(clickHouseLatestByWorkUnitSQL, dedupedStepMetricsCTE(q.table, pred.whereClause))
	return queryAll(ctx, q.backend, "latest metric by work unit", query, pred.args, scanWorkUnitMetricValue)
}

// QueryWorkUnitStepSeries returns the deduplicated, step-ordered metric series for wid and
// baselineWID within experiment xid. Each requested work unit is always present in the returned
// map (with empty Points when it has no finite samples). Each step keeps only the highest
// execution_id across all jobs and replicas and averages finite values across them. Series
// exceeding DefaultMaxStepSeriesPoints are downsampled in SQL into contiguous step buckets with
// average, minimum, and maximum values; MixedExecutions is computed before downsampling.
func (q *Querier) QueryWorkUnitStepSeries(ctx context.Context, xid int64, metricName string, wid, baselineWID int64) (map[int64]WorkUnitStepSeries, error) {
	if metricName == "" {
		return nil, fmt.Errorf("metric name must not be empty")
	}
	if wid <= 0 || baselineWID <= 0 {
		return nil, fmt.Errorf("work unit IDs must be positive")
	}
	if q.backend.dialect() == dialectBigQuery {
		return nil, status.Errorf(codes.Unimplemented, "step series query by work unit is not supported on BigQuery")
	}

	pred := buildWhereClause(MetricFilter{
		XID:         xid,
		WorkUnitIDs: []int64{wid, baselineWID},
		MetricNames: []string{metricName},
	})
	query := fmt.Sprintf(
		clickHouseStepSeriesByWorkUnitSQL,
		dedupedStepMetricsCTE(q.table, pred.whereClause),
		DefaultMaxStepSeriesPoints,
		DefaultMaxStepSeriesPoints,
		DefaultMaxStepSeriesPoints,
	)
	scanned, err := queryAll(ctx, q.backend, "step series by work unit", query, pred.args, scanWorkUnitStepSeriesRow)
	if err != nil {
		return nil, err
	}
	return assembleWorkUnitStepSeries(wid, baselineWID, scanned), nil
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

type workUnitStepSeriesRow struct {
	workUnitID      int64
	point           WorkUnitStepPoint
	downsampled     bool
	mixedExecutions bool
}

func scanWorkUnitStepSeriesRow(r rows) (workUnitStepSeriesRow, error) {
	var row workUnitStepSeriesRow
	err := r.Scan(
		&row.workUnitID,
		&row.point.Step,
		&row.point.Value,
		&row.point.Min,
		&row.point.Max,
		&row.point.Timestamp,
		&row.downsampled,
		&row.mixedExecutions,
	)
	return row, err
}

func assembleWorkUnitStepSeries(wid, baselineWID int64, scanned []workUnitStepSeriesRow) map[int64]WorkUnitStepSeries {
	out := map[int64]WorkUnitStepSeries{
		wid:         {WorkUnitID: wid},
		baselineWID: {WorkUnitID: baselineWID},
	}
	for _, row := range scanned {
		s := out[row.workUnitID]
		s.WorkUnitID = row.workUnitID
		s.Downsampled = row.downsampled
		s.MixedExecutions = row.mixedExecutions
		s.Points = append(s.Points, row.point)
		out[row.workUnitID] = s
	}
	return out
}
