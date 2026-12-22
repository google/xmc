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
		"SELECT work_unit_id, metric_name, step, avg(metric_value) AS step_value, max(timestamp) AS step_timestamp " +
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
