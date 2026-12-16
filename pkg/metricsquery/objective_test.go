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

	"github.com/google/go-cmp/cmp"

	"xmanager_cloud/pkg/metricsquery/metricsquerytest"
)

func TestQueryLatestObjectiveSQL(t *testing.T) {
	const wantSQL = "SELECT sum(value) AS total, count() AS replicas FROM ( " +
		"SELECT argMax(metric_value, timestamp) AS value FROM tbl " +
		"WHERE xid = ? AND work_unit_id = ? AND metric_name = ? " +
		"AND (execution_id, step) IN ( SELECT execution_id, step FROM tbl " +
		"WHERE xid = ? AND work_unit_id = ? AND metric_name = ? " +
		"ORDER BY execution_id DESC, step DESC LIMIT 1 ) " +
		"GROUP BY job_name, replica_id );"
	q, rec := newRecordingQuerier(t, dialectClickHouse, "tbl", queryRecorder{rows: &metricsquerytest.Rows{}})
	if _, _, err := q.QueryLatestObjective(context.Background(), 42, 3, "reward"); err != nil {
		t.Fatalf("QueryLatestObjective() error: %v", err)
	}
	if got := normalizeSQL(rec.query); got != wantSQL {
		t.Errorf("QueryLatestObjective() SQL =\n%s\nwant\n%s", got, wantSQL)
	}
	wantArgs := []any{int64(42), int64(3), "reward", int64(42), int64(3), "reward"}
	if diff := cmp.Diff(wantArgs, rec.args); diff != "" {
		t.Errorf("QueryLatestObjective() args mismatch (-want +got):\n%s", diff)
	}
}

func TestQueryLatestObjectiveRows(t *testing.T) {
	queryErr := errors.New("connection refused")
	iterErr := errors.New("stream reset")
	tests := []struct {
		name      string
		rec       queryRecorder
		want      float64
		wantFound bool
		wantErr   error
	}{
		{
			name:      "averages replicas",
			rec:       queryRecorder{rows: &metricsquerytest.Rows{Data: [][]any{{1.5, uint64(2)}}}},
			want:      0.75,
			wantFound: true,
		},
		{
			name:      "single replica",
			rec:       queryRecorder{rows: &metricsquerytest.Rows{Data: [][]any{{-0.25, uint64(1)}}}},
			want:      -0.25,
			wantFound: true,
		},
		{name: "metric never reported", rec: queryRecorder{rows: &metricsquerytest.Rows{Data: [][]any{{0.0, uint64(0)}}}}},
		{name: "no row", rec: queryRecorder{rows: &metricsquerytest.Rows{}}},
		{name: "query error", rec: queryRecorder{err: queryErr}, wantErr: queryErr},
		{name: "rows iteration error", rec: queryRecorder{rows: &metricsquerytest.Rows{IterErr: iterErr}}, wantErr: iterErr},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			q, _ := newRecordingQuerier(t, dialectClickHouse, "tbl", tt.rec)
			got, found, err := q.QueryLatestObjective(context.Background(), 42, 3, "reward")
			if !errors.Is(err, tt.wantErr) {
				t.Fatalf("QueryLatestObjective() error = %v, want %v", err, tt.wantErr)
			}
			if got != tt.want || found != tt.wantFound {
				t.Errorf("QueryLatestObjective() = (%v, %v), want (%v, %v)", got, found, tt.want, tt.wantFound)
			}
			if tt.rec.rows != nil && !tt.rec.rows.Closed() {
				t.Error("QueryLatestObjective() left rows open")
			}
		})
	}
}

func TestQueryLatestObjectiveScanError(t *testing.T) {
	rows := &metricsquerytest.Rows{Data: [][]any{{"not-a-float", uint64(1)}}}
	q, _ := newRecordingQuerier(t, dialectClickHouse, "tbl", queryRecorder{rows: rows})
	if _, _, err := q.QueryLatestObjective(context.Background(), 1, 1, "reward"); err == nil || !strings.Contains(err.Error(), "failed to scan latest objective row") {
		t.Errorf("QueryLatestObjective() error = %v, want scan error", err)
	}
}

func TestQueryLatestObjectiveRejectsBigQuery(t *testing.T) {
	q, rec := newRecordingQuerier(t, dialectBigQuery, "tbl", queryRecorder{rows: &metricsquerytest.Rows{}})
	if _, _, err := q.QueryLatestObjective(context.Background(), 1, 1, "reward"); !errors.Is(err, ErrUnsupportedBackend) {
		t.Errorf("QueryLatestObjective() on BigQuery error = %v, want ErrUnsupportedBackend", err)
	}
	if rec.query != "" {
		t.Errorf("QueryLatestObjective() on BigQuery sent query %q, want none", rec.query)
	}
}
