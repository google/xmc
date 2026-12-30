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
	q, rec := newRecordingQuerier(t, dialectClickHouse, "custom_metrics", queryRecorder{rows: &metricsquerytest.Rows{}})
	if _, err := q.QueryWorkUnitStepSeries(context.Background(), 1001, "val/loss", []int64{5, 2, 9}); err != nil {
		t.Fatalf("QueryWorkUnitStepSeries() error = %v", err)
	}
	for _, want := range []string{
		"FROM custom_metrics",
		"WHERE xid = ? AND work_unit_id IN (?, ?, ?) AND metric_name = ?",
		"max(execution_id) OVER (PARTITION BY work_unit_id, metric_name, step)",
		"isFinite(metric_value)",
		"min(step_execution_id) OVER (PARTITION BY work_unit_id) != max(step_execution_id) OVER (PARTITION BY work_unit_id)",
		"step_rank = step_count - 1",
		"greatest(toInt128(step_count) - 1, toInt128(1))",
		"ORDER BY work_unit_id ASC, bucket_step ASC",
	} {
		if !strings.Contains(rec.query, want) {
			t.Errorf("QueryWorkUnitStepSeries() SQL missing %q:\n%s", want, rec.query)
		}
	}
	if diff := cmp.Diff([]any{int64(1001), int64(5), int64(2), int64(9), "val/loss"}, rec.args); diff != "" {
		t.Errorf("QueryWorkUnitStepSeries() args mismatch (-want +got):\n%s", diff)
	}
}

func TestQueryWorkUnitStepSeriesResults(t *testing.T) {
	ts := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	queryErr := errors.New("clickhouse tcp read failed")
	iterErr := errors.New("clickhouse stream truncated")

	tests := []struct {
		name    string
		wids    []int64
		rec     queryRecorder
		want    map[int64]WorkUnitStepSeries
		wantErr error
	}{
		{
			name: "multiple work units including empty series",
			wids: []int64{3, 1, 2},
			rec: queryRecorder{rows: &metricsquerytest.Rows{Data: [][]any{
				{int64(1), int64(0), 0.4, 0.2, 0.6, ts, true, false},
				{int64(2), int64(5), 0.75, 0.75, 0.75, ts.Add(time.Minute), false, true},
			}}},
			want: map[int64]WorkUnitStepSeries{
				1: {WorkUnitID: 1, Downsampled: true, Points: []WorkUnitStepPoint{{Step: 0, Value: 0.4, Min: 0.2, Max: 0.6, Timestamp: ts}}},
				2: {WorkUnitID: 2, MixedExecutions: true, Points: []WorkUnitStepPoint{{Step: 5, Value: 0.75, Min: 0.75, Max: 0.75, Timestamp: ts.Add(time.Minute)}}},
				3: {WorkUnitID: 3},
			},
		},
		{
			name: "all requested work units empty",
			wids: []int64{2, 1},
			rec:  queryRecorder{rows: &metricsquerytest.Rows{}},
			want: map[int64]WorkUnitStepSeries{1: {WorkUnitID: 1}, 2: {WorkUnitID: 2}},
		},
		{name: "driver error is not Unimplemented", wids: []int64{2, 1}, rec: queryRecorder{err: queryErr}, wantErr: queryErr},
		{name: "rows iteration error", wids: []int64{2, 1}, rec: queryRecorder{rows: &metricsquerytest.Rows{IterErr: iterErr}}, wantErr: iterErr},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			q, _ := newRecordingQuerier(t, dialectClickHouse, "tbl", tt.rec)
			got, err := q.QueryWorkUnitStepSeries(context.Background(), 1001, "acc", tt.wids)
			if !errors.Is(err, tt.wantErr) {
				t.Fatalf("QueryWorkUnitStepSeries() error = %v, want %v", err, tt.wantErr)
			}
			if err != nil && status.Code(err) == codes.Unimplemented {
				t.Errorf("QueryWorkUnitStepSeries() code = Unimplemented, want non-Unimplemented error")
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
		name       string
		dialect    dialect
		metricName string
		wids       []int64
		wantCode   codes.Code
		wantSubstr string
	}{
		{name: "empty metric name", dialect: dialectClickHouse, metricName: "", wids: []int64{1}, wantCode: codes.Unknown, wantSubstr: "metric name must not be empty"},
		{name: "empty wids", dialect: dialectClickHouse, metricName: "loss", wids: nil, wantCode: codes.Unknown, wantSubstr: "work unit IDs must not be empty"},
		{name: "non-positive wid", dialect: dialectClickHouse, metricName: "loss", wids: []int64{2, 0}, wantCode: codes.Unknown, wantSubstr: "work unit IDs must be positive"},
		{name: "bigquery returns Unimplemented", dialect: dialectBigQuery, metricName: "loss", wids: []int64{2, 1}, wantCode: codes.Unimplemented, wantSubstr: "not supported on BigQuery"},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			q, rec := newRecordingQuerier(t, tt.dialect, "tbl", queryRecorder{rows: &metricsquerytest.Rows{}})
			_, err := q.QueryWorkUnitStepSeries(context.Background(), 1001, tt.metricName, tt.wids)
			if err == nil || status.Code(err) != tt.wantCode || !strings.Contains(err.Error(), tt.wantSubstr) {
				t.Fatalf("QueryWorkUnitStepSeries() error = %v (code %v), want code %v containing %q", err, status.Code(err), tt.wantCode, tt.wantSubstr)
			}
			if rec.query != "" {
				t.Errorf("QueryWorkUnitStepSeries() executed query %q, want none", rec.query)
			}
		})
	}
}

func TestQueryWorkUnitStepSeriesScanError(t *testing.T) {
	rows := &metricsquerytest.Rows{Data: [][]any{{int64(1), int64(5), "not-a-float", 0.0, 0.0, time.Time{}, false, false}}}
	q, _ := newRecordingQuerier(t, dialectClickHouse, "tbl", queryRecorder{rows: rows})
	if _, err := q.QueryWorkUnitStepSeries(context.Background(), 1, "loss", []int64{1}); err == nil || !strings.Contains(err.Error(), "failed to scan step series by work unit row") {
		t.Errorf("QueryWorkUnitStepSeries() error = %v, want scan error", err)
	}
	if !rows.Closed() {
		t.Error("QueryWorkUnitStepSeries() left rows open after scan error")
	}
}
