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
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/google/go-cmp/cmp"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"xmanager_cloud/pkg/metricsquery/metricsquerytest"
)

func TestQueryBestByWorkUnitSQL(t *testing.T) {
	const wantTemplate = "WITH latest_exec AS ( " +
		"SELECT work_unit_id, metric_name, step, execution_id, metric_value, timestamp, " +
		"max(execution_id) OVER (PARTITION BY work_unit_id, metric_name, step) AS max_execution_id " +
		"FROM tbl WHERE xid = ? AND metric_name = ? ), " +
		"step_metrics AS ( " +
		"SELECT work_unit_id, metric_name, step, avg(metric_value) AS step_value, max(timestamp) AS step_timestamp, max(execution_id) AS step_execution_id " +
		"FROM latest_exec WHERE execution_id = max_execution_id AND isFinite(metric_value) " +
		"GROUP BY work_unit_id, metric_name, step HAVING isFinite(step_value) ) " +
		"SELECT work_unit_id, step_value, step, step_timestamp " +
		"FROM step_metrics ORDER BY work_unit_id ASC, step_value %DIR%, step DESC, step_timestamp DESC LIMIT 1 BY work_unit_id;"

	tests := []struct {
		name, wantDir string
		goal          Goal
	}{
		{name: "maximize", goal: GoalMaximize, wantDir: "DESC"},
		{name: "minimize", goal: GoalMinimize, wantDir: "ASC"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			q, rec := newRecordingQuerier(t, dialectClickHouse, "tbl", queryRecorder{rows: &metricsquerytest.Rows{}})
			if _, err := q.QueryBestByWorkUnit(context.Background(), 1001, "accuracy", tt.goal); err != nil {
				t.Fatalf("QueryBestByWorkUnit() error: %v", err)
			}
			if got, want := normalizeSQL(rec.query), strings.ReplaceAll(wantTemplate, "%DIR%", tt.wantDir); got != want {
				t.Errorf("QueryBestByWorkUnit() SQL =\n%s\nwant\n%s", got, want)
			}
			if diff := cmp.Diff([]any{int64(1001), "accuracy"}, rec.args); diff != "" {
				t.Errorf("QueryBestByWorkUnit() args mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

func TestQueryBestByWorkUnitRows(t *testing.T) {
	ts := time.Date(2026, 8, 11, 10, 0, 0, 0, time.UTC)
	queryErr, iterErr := errors.New("connection refused"), errors.New("stream reset")
	tests := []struct {
		name    string
		rec     queryRecorder
		want    []WorkUnitMetricValue
		wantErr error
	}{
		{
			name: "maps rows including real zero",
			rec: queryRecorder{rows: &metricsquerytest.Rows{Data: [][]any{
				{int64(1), 0.0, int64(10), ts},
				{int64(3), 0.92, int64(50), ts.Add(time.Minute)},
			}}},
			want: []WorkUnitMetricValue{
				{WorkUnitID: 1, Value: 0.0, Step: 10, Timestamp: ts},
				{WorkUnitID: 3, Value: 0.92, Step: 50, Timestamp: ts.Add(time.Minute)},
			},
		},
		{name: "empty result", rec: queryRecorder{rows: &metricsquerytest.Rows{}}},
		{name: "driver error is not Unimplemented", rec: queryRecorder{err: queryErr}, wantErr: queryErr},
		{name: "rows iteration error", rec: queryRecorder{rows: &metricsquerytest.Rows{IterErr: iterErr}}, wantErr: iterErr},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			q, _ := newRecordingQuerier(t, dialectClickHouse, "tbl", tt.rec)
			got, err := q.QueryBestByWorkUnit(context.Background(), 1001, "accuracy", GoalMaximize)
			if !errors.Is(err, tt.wantErr) {
				t.Fatalf("QueryBestByWorkUnit() error = %v, want %v", err, tt.wantErr)
			}
			if err != nil && status.Code(err) == codes.Unimplemented {
				t.Errorf("QueryBestByWorkUnit() code = Unimplemented, want non-Unimplemented driver error")
			}
			if diff := cmp.Diff(tt.want, got); diff != "" {
				t.Errorf("QueryBestByWorkUnit() mismatch (-want +got):\n%s", diff)
			}
			if tt.rec.rows != nil && !tt.rec.rows.Closed() {
				t.Error("QueryBestByWorkUnit() left rows open")
			}
		})
	}
}

func TestQueryBestByWorkUnitValidationAndDialect(t *testing.T) {
	tests := []struct {
		name, metricName, wantSubstr string
		dialect                      dialect
		goal                         Goal
		wantCode                     codes.Code
	}{
		{name: "empty metric", dialect: dialectClickHouse, metricName: "", goal: GoalMaximize, wantCode: codes.Unknown, wantSubstr: "metric name must not be empty"},
		{name: "unspecified goal", dialect: dialectClickHouse, metricName: "acc", goal: GoalUnspecified, wantCode: codes.Unknown, wantSubstr: "unsupported metric goal"},
		{name: "unknown goal", dialect: dialectClickHouse, metricName: "acc", goal: Goal(99), wantCode: codes.Unknown, wantSubstr: "unsupported metric goal"},
		{name: "bigquery Unimplemented", dialect: dialectBigQuery, metricName: "acc", goal: GoalMaximize, wantCode: codes.Unimplemented, wantSubstr: "not supported on BigQuery"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			q, rec := newRecordingQuerier(t, tt.dialect, "tbl", queryRecorder{rows: &metricsquerytest.Rows{}})
			_, err := q.QueryBestByWorkUnit(context.Background(), 1001, tt.metricName, tt.goal)
			if err == nil || status.Code(err) != tt.wantCode || !strings.Contains(err.Error(), tt.wantSubstr) {
				t.Fatalf("QueryBestByWorkUnit() error = %v (code %v), want code %v containing %q", err, status.Code(err), tt.wantCode, tt.wantSubstr)
			}
			if rec.query != "" {
				t.Errorf("QueryBestByWorkUnit() executed query %q, want none", rec.query)
			}
		})
	}
}

func TestQueryBestByWorkUnitScanError(t *testing.T) {
	rows := &metricsquerytest.Rows{Data: [][]any{{int64(1), "not-a-float", int64(5), time.Time{}}}}
	q, _ := newRecordingQuerier(t, dialectClickHouse, "tbl", queryRecorder{rows: rows})
	if _, err := q.QueryBestByWorkUnit(context.Background(), 1, "loss", GoalMinimize); err == nil || !strings.Contains(err.Error(), "failed to scan best metric by work unit row") {
		t.Errorf("QueryBestByWorkUnit() error = %v, want scan error", err)
	}
	if !rows.Closed() {
		t.Error("QueryBestByWorkUnit() left rows open after scan error")
	}
}

func TestQueryLatestByWorkUnit(t *testing.T) {
	const wantSQL = "WITH latest_exec AS ( SELECT work_unit_id, metric_name, step, execution_id, metric_value, timestamp, max(execution_id) OVER (PARTITION BY work_unit_id, metric_name, step) AS max_execution_id FROM tbl WHERE xid = ? AND metric_name = ? ), step_metrics AS ( SELECT work_unit_id, metric_name, step, avg(metric_value) AS step_value, max(timestamp) AS step_timestamp, max(execution_id) AS step_execution_id FROM latest_exec WHERE execution_id = max_execution_id AND isFinite(metric_value) GROUP BY work_unit_id, metric_name, step HAVING isFinite(step_value) ) SELECT work_unit_id, step_value, step, step_timestamp FROM step_metrics ORDER BY work_unit_id ASC, step DESC, step_timestamp DESC LIMIT 1 BY work_unit_id;"
	ts := time.Date(2026, 8, 11, 10, 0, 0, 0, time.UTC)
	queryErr, iterErr := errors.New("connection refused"), errors.New("stream reset")
	rows := &metricsquerytest.Rows{Data: [][]any{{int64(1), 0.0, int64(10), ts}, {int64(3), 0.42, int64(50), ts.Add(time.Minute)}}}
	q, rec := newRecordingQuerier(t, dialectClickHouse, "tbl", queryRecorder{rows: rows})
	got, err := q.QueryLatestByWorkUnit(context.Background(), 1001, "loss")
	if err != nil || normalizeSQL(rec.query) != wantSQL || cmp.Diff([]any{int64(1001), "loss"}, rec.args) != "" || !rows.Closed() {
		t.Fatalf("QueryLatestByWorkUnit() err=%v sql=%s args=%v closed=%v", err, normalizeSQL(rec.query), rec.args, rows.Closed())
	}
	if diff := cmp.Diff([]WorkUnitMetricValue{{1, 0.0, 10, ts}, {3, 0.42, 50, ts.Add(time.Minute)}}, got); diff != "" {
		t.Errorf("QueryLatestByWorkUnit() mismatch (-want +got):\n%s", diff)
	}

	for _, tt := range []struct {
		name, metric, wantSub string
		dialect               dialect
		rec                   queryRecorder
		wantCode              codes.Code
		wantErr               error
		wantNoQuery           bool
	}{
		{"empty metric", "", "metric name must not be empty", dialectClickHouse, queryRecorder{}, codes.Unknown, nil, true},
		{"bigquery Unimplemented", "loss", "not supported on BigQuery", dialectBigQuery, queryRecorder{}, codes.Unimplemented, nil, true},
		{"driver error", "loss", "", dialectClickHouse, queryRecorder{err: queryErr}, codes.Unknown, queryErr, false},
		{"rows iteration error", "loss", "", dialectClickHouse, queryRecorder{rows: &metricsquerytest.Rows{IterErr: iterErr}}, codes.Unknown, iterErr, false},
		{"scan error", "loss", "failed to scan latest metric by work unit row", dialectClickHouse, queryRecorder{rows: &metricsquerytest.Rows{Data: [][]any{{int64(1), "bad", int64(5), ts}}}}, codes.Unknown, nil, false},
	} {
		t.Run(tt.name, func(t *testing.T) {
			q, rec := newRecordingQuerier(t, tt.dialect, "tbl", tt.rec)
			_, err := q.QueryLatestByWorkUnit(context.Background(), 1001, tt.metric)
			if err == nil || status.Code(err) != tt.wantCode || (tt.wantSub != "" && !strings.Contains(err.Error(), tt.wantSub)) || (tt.wantErr != nil && !errors.Is(err, tt.wantErr)) {
				t.Fatalf("error = %v (code %v), want code %v err=%v sub=%q", err, status.Code(err), tt.wantCode, tt.wantErr, tt.wantSub)
			}
			if tt.wantNoQuery && rec.query != "" {
				t.Errorf("executed query %q, want none", rec.query)
			}
		})
	}
}

func TestQueryWorkUnitStepSeriesSQL(t *testing.T) {
	const wantTemplate = "WITH latest_exec AS ( " +
		"SELECT work_unit_id, metric_name, step, execution_id, metric_value, timestamp, " +
		"max(execution_id) OVER (PARTITION BY work_unit_id, metric_name, step) AS max_execution_id " +
		"FROM tbl WHERE %WHERE% ), " +
		"step_metrics AS ( " +
		"SELECT work_unit_id, metric_name, step, avg(metric_value) AS step_value, max(timestamp) AS step_timestamp, max(execution_id) AS step_execution_id " +
		"FROM latest_exec WHERE execution_id = max_execution_id AND isFinite(metric_value) " +
		"GROUP BY work_unit_id, metric_name, step HAVING isFinite(step_value) ), " +
		"ranked_steps AS ( " +
		"SELECT work_unit_id, step, step_value, step_timestamp, " +
		"row_number() OVER (PARTITION BY work_unit_id ORDER BY step ASC) - 1 AS step_rank, " +
		"count() OVER (PARTITION BY work_unit_id) AS step_count, " +
		"min(step_execution_id) OVER (PARTITION BY work_unit_id) != max(step_execution_id) OVER (PARTITION BY work_unit_id) AS mixed_executions " +
		"FROM step_metrics ) " +
		"SELECT work_unit_id, min(step) AS bucket_step, avg(step_value) AS avg_val, min(step_value) AS min_val, max(step_value) AS max_val, max(step_timestamp) AS max_ts, " +
		"toBool(any(step_count > 1000)) AS downsampled, toBool(any(mixed_executions)) AS mixed_executions " +
		"FROM ranked_steps GROUP BY work_unit_id, if(step_count > 1000, intDiv(toInt128(step_rank) * toInt128(1000), toInt128(step_count)), toInt128(step_rank)) " +
		"ORDER BY work_unit_id ASC, bucket_step ASC;"

	tests := []struct {
		name        string
		wid         int64
		baselineWID int64
		wantWhere   string
		wantArgs    []any
	}{
		{
			name:        "two distinct work units",
			wid:         12,
			baselineWID: 4,
			wantWhere:   "xid = ? AND work_unit_id IN (?, ?) AND metric_name = ?",
			wantArgs:    []any{int64(1001), int64(12), int64(4), "loss"},
		},
		{
			name:        "identical work units collapse to equality",
			wid:         12,
			baselineWID: 12,
			wantWhere:   "xid = ? AND work_unit_id = ? AND metric_name = ?",
			wantArgs:    []any{int64(1001), int64(12), "loss"},
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			q, rec := newRecordingQuerier(t, dialectClickHouse, "tbl", queryRecorder{rows: &metricsquerytest.Rows{}})
			if _, err := q.QueryWorkUnitStepSeries(context.Background(), 1001, "loss", tt.wid, tt.baselineWID); err != nil {
				t.Fatalf("QueryWorkUnitStepSeries() error: %v", err)
			}
			wantSQL := strings.ReplaceAll(wantTemplate, "%WHERE%", tt.wantWhere)
			if got := normalizeSQL(rec.query); got != wantSQL {
				t.Errorf("QueryWorkUnitStepSeries() SQL =\n%s\nwant\n%s", got, wantSQL)
			}
			if diff := cmp.Diff(tt.wantArgs, rec.args); diff != "" {
				t.Errorf("QueryWorkUnitStepSeries() args mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

func TestQueryWorkUnitStepSeriesRows(t *testing.T) {
	ts := time.Date(2026, 8, 11, 10, 0, 0, 0, time.UTC)
	queryErr, iterErr := errors.New("connection refused"), errors.New("stream reset")
	tests := []struct {
		name        string
		wid         int64
		baselineWID int64
		rec         queryRecorder
		want        map[int64]WorkUnitStepSeries
		wantErr     error
	}{
		{
			name:        "both trials populated including real zero and flags",
			wid:         2,
			baselineWID: 1,
			rec: queryRecorder{rows: &metricsquerytest.Rows{Data: [][]any{
				{int64(1), int64(0), 0.0, 0.0, 0.0, ts, false, false},
				{int64(1), int64(10), 0.5, 0.5, 0.5, ts.Add(time.Minute), false, false},
				{int64(2), int64(0), 0.4, 0.2, 0.6, ts.Add(2 * time.Minute), true, true},
			}}},
			want: map[int64]WorkUnitStepSeries{
				1: {
					WorkUnitID: 1,
					Points: []WorkUnitStepPoint{
						{Step: 0, Value: 0.0, Min: 0.0, Max: 0.0, Timestamp: ts},
						{Step: 10, Value: 0.5, Min: 0.5, Max: 0.5, Timestamp: ts.Add(time.Minute)},
					},
				},
				2: {
					WorkUnitID:      2,
					Downsampled:     true,
					MixedExecutions: true,
					Points: []WorkUnitStepPoint{
						{Step: 0, Value: 0.4, Min: 0.2, Max: 0.6, Timestamp: ts.Add(2 * time.Minute)},
					},
				},
			},
		},
		{
			name:        "one trial has no samples",
			wid:         2,
			baselineWID: 1,
			rec: queryRecorder{rows: &metricsquerytest.Rows{Data: [][]any{
				{int64(2), int64(5), 0.75, 0.75, 0.75, ts, false, true},
			}}},
			want: map[int64]WorkUnitStepSeries{
				1: {WorkUnitID: 1},
				2: {
					WorkUnitID:      2,
					MixedExecutions: true,
					Points: []WorkUnitStepPoint{
						{Step: 5, Value: 0.75, Min: 0.75, Max: 0.75, Timestamp: ts},
					},
				},
			},
		},
		{
			name:        "both trials have no samples",
			wid:         2,
			baselineWID: 1,
			rec:         queryRecorder{rows: &metricsquerytest.Rows{}},
			want: map[int64]WorkUnitStepSeries{
				1: {WorkUnitID: 1},
				2: {WorkUnitID: 2},
			},
		},
		{
			name:        "identical wid and baseline with no samples",
			wid:         7,
			baselineWID: 7,
			rec:         queryRecorder{rows: &metricsquerytest.Rows{}},
			want: map[int64]WorkUnitStepSeries{
				7: {WorkUnitID: 7},
			},
		},
		{name: "driver error is not Unimplemented", wid: 2, baselineWID: 1, rec: queryRecorder{err: queryErr}, wantErr: queryErr},
		{name: "rows iteration error", wid: 2, baselineWID: 1, rec: queryRecorder{rows: &metricsquerytest.Rows{IterErr: iterErr}}, wantErr: iterErr},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			q, _ := newRecordingQuerier(t, dialectClickHouse, "tbl", tt.rec)
			got, err := q.QueryWorkUnitStepSeries(context.Background(), 1001, "acc", tt.wid, tt.baselineWID)
			if !errors.Is(err, tt.wantErr) {
				t.Fatalf("QueryWorkUnitStepSeries() error = %v, want %v", err, tt.wantErr)
			}
			if err != nil && status.Code(err) == codes.Unimplemented {
				t.Errorf("QueryWorkUnitStepSeries() code = Unimplemented, want non-Unimplemented driver error")
			}
			if diff := cmp.Diff(tt.want, got); diff != "" {
				t.Errorf("QueryWorkUnitStepSeries() mismatch (-want +got):\n%s", diff)
			}
			if tt.rec.rows != nil && !tt.rec.rows.Closed() {
				t.Error("QueryWorkUnitStepSeries() left rows open")
			}
		})
	}
}

func TestQueryWorkUnitStepSeriesValidationAndDialect(t *testing.T) {
	tests := []struct {
		name        string
		dialect     dialect
		metricName  string
		wid         int64
		baselineWID int64
		wantCode    codes.Code
		wantSubstr  string
	}{
		{
			name:        "empty metric name",
			dialect:     dialectClickHouse,
			metricName:  "",
			wid:         2,
			baselineWID: 1,
			wantCode:    codes.Unknown,
			wantSubstr:  "metric name must not be empty",
		},
		{
			name:        "zero wid",
			dialect:     dialectClickHouse,
			metricName:  "loss",
			wid:         0,
			baselineWID: 1,
			wantCode:    codes.Unknown,
			wantSubstr:  "work unit IDs must be positive",
		},
		{
			name:        "negative baseline wid",
			dialect:     dialectClickHouse,
			metricName:  "loss",
			wid:         2,
			baselineWID: -1,
			wantCode:    codes.Unknown,
			wantSubstr:  "work unit IDs must be positive",
		},
		{
			name:        "bigquery returns Unimplemented",
			dialect:     dialectBigQuery,
			metricName:  "loss",
			wid:         2,
			baselineWID: 1,
			wantCode:    codes.Unimplemented,
			wantSubstr:  "not supported on BigQuery",
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			q, rec := newRecordingQuerier(t, tt.dialect, "tbl", queryRecorder{rows: &metricsquerytest.Rows{}})
			_, err := q.QueryWorkUnitStepSeries(context.Background(), 1001, tt.metricName, tt.wid, tt.baselineWID)
			if err == nil || status.Code(err) != tt.wantCode || !strings.Contains(err.Error(), tt.wantSubstr) {
				t.Fatalf("QueryWorkUnitStepSeries() error = %v (code %v), want code %v containing %q", err, status.Code(err), tt.wantCode, tt.wantSubstr)
			}
			if rec.query != "" {
				t.Errorf("QueryWorkUnitStepSeries() executed query %q, want none", rec.query)
			}
			for _, forbidden := range []string{"SELECT", "WITH", "tbl"} {
				if strings.Contains(err.Error(), forbidden) {
					t.Errorf("QueryWorkUnitStepSeries() error %q unexpectedly contains %q", err.Error(), forbidden)
				}
			}
		})
	}
}

func TestQueryWorkUnitStepSeriesScanError(t *testing.T) {
	rows := &metricsquerytest.Rows{Data: [][]any{{int64(1), int64(5), "not-a-float", 0.0, 0.0, time.Time{}, false, false}}}
	q, _ := newRecordingQuerier(t, dialectClickHouse, "tbl", queryRecorder{rows: rows})
	if _, err := q.QueryWorkUnitStepSeries(context.Background(), 1, "loss", 2, 1); err == nil || !strings.Contains(err.Error(), "failed to scan step series by work unit row") {
		t.Errorf("QueryWorkUnitStepSeries() error = %v, want scan error", err)
	}
	if !rows.Closed() {
		t.Error("QueryWorkUnitStepSeries() left rows open after scan error")
	}
}
