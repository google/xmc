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
	"math"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/ClickHouse/clickhouse-go/v2/lib/driver"
	"github.com/google/go-cmp/cmp"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	xmcbigquery "xmanager_cloud/pkg/bigquery"
	"xmanager_cloud/test/metrics/infra"
)

type stubBigQueryConn struct{ xmcbigquery.Conn }

func (stubBigQueryConn) TableRef() string { return "proj.ds.xmc_metrics" }

type metricInsertRow struct {
	xid, workUnitID, executionID, step int64
	jobName, replicaID, metricName     string
	value                              float64
	timestamp, createdAt               time.Time
}

func locateClickHouseSchema(t *testing.T) string {
	t.Helper()
	if srcDir := os.Getenv("TEST_SRCDIR"); srcDir != "" {
		for _, ws := range []string{os.Getenv("TEST_WORKSPACE"), "_main", "xmanager_cloud"} {
			if p := filepath.Join(srcDir, ws, "deploy", "clickhouse", "schema.sql"); ws != "" {
				if _, err := os.Stat(p); err == nil {
					return p
				}
			}
		}
	}
	p := filepath.Join("..", "..", "deploy", "clickhouse", "schema.sql")
	if _, err := os.Stat(p); err != nil {
		t.Fatalf("schema.sql not found at %s: %v", p, err)
	}
	return p
}

func insertMetricRows(ctx context.Context, t *testing.T, conn driver.Conn, rows []metricInsertRow) {
	t.Helper()
	batch, err := conn.PrepareBatch(ctx,
		"INSERT INTO xmc_metrics (xid, work_unit_id, execution_id, job_name, replica_id, metric_name, metric_value, step, timestamp, created_at)")
	if err != nil {
		t.Fatalf("PrepareBatch() error = %v", err)
	}
	for _, r := range rows {
		createdAt := r.createdAt
		if createdAt.IsZero() {
			createdAt = r.timestamp
		}
		if err := batch.Append(r.xid, r.workUnitID, r.executionID, r.jobName, r.replicaID, r.metricName, r.value, r.step, r.timestamp, createdAt); err != nil {
			t.Fatalf("batch.Append() error = %v", err)
		}
	}
	if err := batch.Send(); err != nil {
		t.Fatalf("batch.Send() error = %v", err)
	}
}

func TestQueryBestByWorkUnitClickHouseIntegration(t *testing.T) {
	if testing.Short() {
		t.Skip("skipping ClickHouse integration test in short mode")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Minute)
	defer cancel()

	chNode, err := infra.StartClickHouse(ctx, nil)
	if err != nil {
		t.Fatalf("StartClickHouse() error = %v", err)
	}
	t.Cleanup(func() {
		cleanupCtx, cleanupCancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cleanupCancel()
		_ = chNode.Conn.Close()
		_ = chNode.Container.Terminate(cleanupCtx)
	})
	if err := infra.ExecuteSQLScript(ctx, chNode.Conn, locateClickHouseSchema(t), "localhost:9092"); err != nil {
		t.Fatalf("ExecuteSQLScript() error = %v", err)
	}

	baseTS := time.Date(2026, 6, 15, 12, 0, 0, 0, time.UTC)
	ts := func(sec int) time.Time { return baseTS.Add(time.Duration(sec) * time.Second) }
	row := func(xid, wid, exec int64, job, rep, metric string, val float64, step int64, sec int) metricInsertRow {
		return metricInsertRow{xid: xid, workUnitID: wid, executionID: exec, jobName: job, replicaID: rep, metricName: metric, value: val, step: step, timestamp: ts(sec)}
	}
	rowFull := func(xid, wid, exec int64, job, rep, metric string, val float64, step int64, sec, createdSec int) metricInsertRow {
		return metricInsertRow{xid, wid, exec, step, job, rep, metric, val, ts(sec), ts(createdSec)}
	}

	insertMetricRows(ctx, t, chNode.Conn, []metricInsertRow{
		// WU 1: conflicting executions across replicas (replica 1 stale exec=1 must not mix with exec=2).
		row(1, 1, 1, "worker", "0", "acc", 0.99, 10, 1),
		row(1, 1, 1, "worker", "1", "acc", 0.95, 10, 2),
		row(1, 1, 2, "worker", "0", "acc", 0.40, 10, 10),
		// WU 2: multi-replica + multi-job avg at step 5 -> 0.40 (max ts=22); step 10 -> 0.80.
		row(1, 2, 1, "worker", "0", "acc", 0.20, 5, 20),
		row(1, 2, 1, "worker", "1", "acc", 0.40, 5, 22),
		row(1, 2, 1, "eval", "0", "acc", 0.60, 5, 21),
		row(1, 2, 1, "worker", "0", "acc", 0.80, 10, 30),
		// WU 3: real zero (0.0) preserved vs missing.
		row(1, 3, 1, "worker", "0", "acc", 0.0, 1, 40),
		// WU 4: tie on equal value across steps -> highest step wins.
		row(1, 4, 1, "worker", "0", "acc", 0.50, 10, 55),
		row(1, 4, 1, "worker", "0", "acc", 0.50, 20, 50),
		// WU 5: exec=2 NaN masks stale exec=1 0.99; +Inf ignored; finite replica avg kept (0.60).
		row(1, 5, 1, "worker", "0", "acc", 0.99, 1, 60),
		row(1, 5, 2, "worker", "0", "acc", math.NaN(), 1, 61),
		row(1, 5, 1, "worker", "0", "acc", math.Inf(1), 2, 62),
		row(1, 5, 1, "worker", "0", "acc", math.NaN(), 3, 63),
		row(1, 5, 1, "worker", "1", "acc", 0.60, 3, 64),
		// WU 6: only non-finite values -> omitted.
		row(1, 6, 1, "worker", "0", "acc", math.NaN(), 1, 70),
		row(1, 6, 1, "worker", "0", "acc", math.Inf(-1), 2, 71),
		// Different metric on xid=1 and different study xid=2 -> isolated.
		row(1, 1, 3, "worker", "0", "loss", 0.01, 10, 80),
		row(2, 1, 1, "worker", "0", "acc", 0.99, 1, 90),
		// xid=3: latest step differs from maximize-best (step 5=0.95, step 10=0.35 averaged across replicas),
		// plus conflicting executions at highest step (exec=1 0.90 ignored when exec=2 logs 0.25) and real 0.0.
		row(3, 1, 1, "worker", "0", "acc", 0.95, 5, 100),
		row(3, 1, 1, "worker", "0", "acc", 0.20, 10, 105),
		row(3, 1, 1, "worker", "1", "acc", 0.50, 10, 106),
		row(3, 2, 1, "worker", "0", "acc", 0.90, 20, 110),
		row(3, 2, 2, "worker", "0", "acc", 0.25, 20, 111),
		row(3, 3, 1, "worker", "0", "acc", 0.0, 7, 115),
		// xid=3 WU 4: latest step has only NaN (exec=2 masks exec=1) -> falls back to previous finite step 4.
		row(3, 4, 1, "worker", "0", "acc", 0.65, 4, 120),
		row(3, 4, 1, "worker", "0", "acc", 0.99, 8, 121),
		row(3, 4, 2, "worker", "0", "acc", math.NaN(), 8, 122),
		// xid=4: explicit 10-column schema (incl. distinct created_at) and different replica_ids at identical highest timestamp.
		rowFull(4, 1, 1, "worker", "0", "acc", 0.95, 5, 125, 126),
		rowFull(4, 1, 1, "worker", "0", "acc", 0.10, 10, 130, 131),
		rowFull(4, 1, 1, "worker", "1", "acc", 0.40, 10, 130, 132),
		rowFull(4, 1, 1, "eval", "2", "acc", 0.70, 10, 130, 133),
		rowFull(4, 2, 1, "worker", "0", "acc", 0.20, 10, 140, 141),
		rowFull(4, 2, 1, "worker", "1", "acc", 0.50, 10, 145, 146),
		rowFull(4, 2, 1, "worker", "2", "acc", 0.80, 10, 145, 147),
	})

	q, err := NewClickHouse(chNode.Conn)
	if err != nil {
		t.Fatalf("NewClickHouse() error = %v", err)
	}
	tests := []struct {
		name, metric string
		xid          int64
		goal         Goal
		want         []WorkUnitMetricValue
	}{
		{
			name: "xid 1 maximize", xid: 1, metric: "acc", goal: GoalMaximize,
			want: []WorkUnitMetricValue{
				{WorkUnitID: 1, Value: 0.40, Step: 10, Timestamp: ts(10)},
				{WorkUnitID: 2, Value: 0.80, Step: 10, Timestamp: ts(30)},
				{WorkUnitID: 3, Value: 0.0, Step: 1, Timestamp: ts(40)},
				{WorkUnitID: 4, Value: 0.50, Step: 20, Timestamp: ts(50)},
				{WorkUnitID: 5, Value: 0.60, Step: 3, Timestamp: ts(64)},
			},
		},
		{
			name: "xid 1 minimize", xid: 1, metric: "acc", goal: GoalMinimize,
			want: []WorkUnitMetricValue{
				{WorkUnitID: 1, Value: 0.40, Step: 10, Timestamp: ts(10)},
				{WorkUnitID: 2, Value: 0.40, Step: 5, Timestamp: ts(22)},
				{WorkUnitID: 3, Value: 0.0, Step: 1, Timestamp: ts(40)},
				{WorkUnitID: 4, Value: 0.50, Step: 20, Timestamp: ts(50)},
				{WorkUnitID: 5, Value: 0.60, Step: 3, Timestamp: ts(64)},
			},
		},
		{
			name: "xid 2 isolated", xid: 2, metric: "acc", goal: GoalMaximize,
			want: []WorkUnitMetricValue{{WorkUnitID: 1, Value: 0.99, Step: 1, Timestamp: ts(90)}},
		},
	}
	floatOpt := cmp.Comparer(func(a, b float64) bool { return math.Abs(a-b) < 1e-9 })
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got, err := q.QueryBestByWorkUnit(ctx, tt.xid, tt.metric, tt.goal)
			if err != nil {
				t.Fatalf("QueryBestByWorkUnit() error = %v", err)
			}
			if diff := cmp.Diff(tt.want, got, floatOpt); diff != "" {
				t.Errorf("QueryBestByWorkUnit() mismatch (-want +got):\n%s", diff)
			}
		})
	}

	for _, tt := range []struct {
		name, metric string
		xid          int64
		want         []WorkUnitMetricValue
	}{
		{"latest xid 1 dedup avg zero and NaN masking", "acc", 1, []WorkUnitMetricValue{{1, 0.40, 10, ts(10)}, {2, 0.80, 10, ts(30)}, {3, 0.0, 1, ts(40)}, {4, 0.50, 20, ts(50)}, {5, 0.60, 3, ts(64)}}},
		{"latest xid 3 highest step differs from best", "acc", 3, []WorkUnitMetricValue{{1, 0.35, 10, ts(106)}, {2, 0.25, 20, ts(111)}, {3, 0.0, 7, ts(115)}, {4, 0.65, 4, ts(120)}}},
		{"latest xid 4 full 10-col schema and different replica_ids at highest timestamp", "acc", 4, []WorkUnitMetricValue{{1, 0.40, 10, ts(130)}, {2, 0.50, 10, ts(145)}}},
		{"latest xid 2 isolated", "acc", 2, []WorkUnitMetricValue{{1, 0.99, 1, ts(90)}}},
	} {
		t.Run(tt.name, func(t *testing.T) {
			got, err := q.QueryLatestByWorkUnit(ctx, tt.xid, tt.metric)
			if err != nil {
				t.Fatalf("QueryLatestByWorkUnit() error = %v", err)
			}
			if diff := cmp.Diff(tt.want, got, floatOpt); diff != "" {
				t.Errorf("QueryLatestByWorkUnit() mismatch (-want +got):\n%s", diff)
			}
		})
	}

	verifyStepSeriesIntegration(ctx, t, chNode.Conn, q, baseTS, floatOpt)
}

func verifyStepSeriesIntegration(ctx context.Context, t *testing.T, conn driver.Conn, q *Querier, baseTS time.Time, floatOpt cmp.Option) {
	t.Helper()
	ts := func(sec int) time.Time { return baseTS.Add(time.Duration(sec) * time.Second) }
	row := func(xid, wid, exec int64, job, rep, metric string, val float64, step int64, sec int) metricInsertRow {
		return metricInsertRow{xid: xid, workUnitID: wid, executionID: exec, jobName: job, replicaID: rep, metricName: metric, value: val, step: step, timestamp: ts(sec)}
	}

	insertMetricRows(ctx, t, conn, []metricInsertRow{
		row(10, 1, 1, "worker", "0", "acc", 0.90, 1, 5),
		row(10, 1, 2, "worker", "0", "acc", 0.20, 1, 10),
		row(10, 1, 2, "eval", "1", "acc", 0.60, 1, 12),
		row(10, 1, 1, "worker", "0", "acc", 0.80, 2, 15),
		row(10, 1, 2, "worker", "0", "acc", math.NaN(), 2, 16),
		row(10, 1, 2, "worker", "0", "acc", 0.0, 3, 20),
		row(10, 1, 3, "worker", "0", "acc", math.Inf(1), 4, 21),
		row(10, 1, 3, "worker", "1", "acc", math.Inf(-1), 4, 22),
		row(10, 2, 1, "worker", "0", "acc", 0.10, 5, 30),
		row(10, 2, 2, "worker", "0", "acc", 0.30, 10, 40),
		row(10, 2, 2, "worker", "1", "acc", 0.50, 10, 42),
		row(10, 2, 1, "worker", "0", "acc", 0.0, 2, 25),
		row(10, 3, 1, "worker", "0", "acc", 0.77, 1, 45),
		row(10, 4, 1, "worker", "0", "acc", 0.99, 1, 50),
		row(10, 1, 2, "worker", "0", "loss", 9.99, 1, 51),
		row(99, 1, 1, "worker", "0", "acc", 0.88, 1, 52),
	})

	t.Run("step series multi-WID dedup replica avg zero non-finite single-step and empty", func(t *testing.T) {
		got, err := q.QueryWorkUnitStepSeries(ctx, 10, "acc", []int64{1, 2, 3, 999})
		if err != nil {
			t.Fatalf("QueryWorkUnitStepSeries() error = %v", err)
		}
		want := map[int64]WorkUnitStepSeries{
			1: {WorkUnitID: 1, Points: []WorkUnitStepPoint{
				{Step: 1, Value: 0.40, Min: 0.40, Max: 0.40, Timestamp: ts(12)},
				{Step: 3, Value: 0.0, Min: 0.0, Max: 0.0, Timestamp: ts(20)},
			}},
			2: {WorkUnitID: 2, MixedExecutions: true, Points: []WorkUnitStepPoint{
				{Step: 2, Value: 0.0, Min: 0.0, Max: 0.0, Timestamp: ts(25)},
				{Step: 5, Value: 0.10, Min: 0.10, Max: 0.10, Timestamp: ts(30)},
				{Step: 10, Value: 0.40, Min: 0.40, Max: 0.40, Timestamp: ts(42)},
			}},
			3:   {WorkUnitID: 3, Points: []WorkUnitStepPoint{{Step: 1, Value: 0.77, Min: 0.77, Max: 0.77, Timestamp: ts(45)}}},
			999: {WorkUnitID: 999},
		}
		if diff := cmp.Diff(want, got, floatOpt); diff != "" {
			t.Errorf("QueryWorkUnitStepSeries() mismatch (-want +got):\n%s", diff)
		}
	})

	capRows := make([]metricInsertRow, 0, 2001)
	for i := range DefaultMaxStepSeriesPoints {
		capRows = append(capRows, row(11, 1, 1, "worker", "0", "acc", float64(i)*0.5, int64(i), i))
	}
	for i := range DefaultMaxStepSeriesPoints + 1 {
		execID, val := int64(1), float64(i)
		switch i {
		case 0:
			val = 10.0
		case 1:
			execID, val = 2, 30.0
		case DefaultMaxStepSeriesPoints:
			val = 9999.25
		}
		capRows = append(capRows, row(11, 2, execID, "worker", "0", "acc", val, int64(i), i))
	}
	insertMetricRows(ctx, t, conn, capRows)

	t.Run("step series cap boundaries exact vs one over cap preserves last step", func(t *testing.T) {
		got, err := q.QueryWorkUnitStepSeries(ctx, 11, "acc", []int64{1, 2})
		if err != nil {
			t.Fatalf("QueryWorkUnitStepSeries() error = %v", err)
		}
		exact := got[1]
		if exact.Downsampled || exact.MixedExecutions || len(exact.Points) != DefaultMaxStepSeriesPoints {
			t.Fatalf("WU 1 exact cap: downsampled=%v mixed=%v len=%d", exact.Downsampled, exact.MixedExecutions, len(exact.Points))
		}
		if last := exact.Points[len(exact.Points)-1]; last.Step != int64(DefaultMaxStepSeriesPoints-1) || math.Abs(last.Value-float64(DefaultMaxStepSeriesPoints-1)*0.5) > 1e-9 {
			t.Errorf("WU 1 last point = %+v", last)
		}

		over := got[2]
		if !over.Downsampled || !over.MixedExecutions || len(over.Points) != DefaultMaxStepSeriesPoints {
			t.Fatalf("WU 2 one over cap: downsampled=%v mixed=%v len=%d", over.Downsampled, over.MixedExecutions, len(over.Points))
		}
		wantFirst := WorkUnitStepPoint{Step: 0, Value: 20.0, Min: 10.0, Max: 30.0, Timestamp: ts(1)}
		if diff := cmp.Diff(wantFirst, over.Points[0], floatOpt); diff != "" {
			t.Errorf("WU 2 bucket[0] mismatch (-want +got):\n%s", diff)
		}
		wantLast := WorkUnitStepPoint{Step: int64(DefaultMaxStepSeriesPoints), Value: 9999.25, Min: 9999.25, Max: 9999.25, Timestamp: ts(DefaultMaxStepSeriesPoints)}
		if diff := cmp.Diff(wantLast, over.Points[len(over.Points)-1], floatOpt); diff != "" {
			t.Errorf("WU 2 last point mismatch (-want +got):\n%s", diff)
		}
	})

	extremeRows := make([]metricInsertRow, 0, 1203)
	for i := range 400 {
		extremeRows = append(extremeRows, row(12, 1, 1, "worker", "0", "acc", float64(i), math.MinInt64+int64(i)*1_000_000, i))
	}
	for i := range 400 {
		extremeRows = append(extremeRows, row(12, 1, 1, "worker", "0", "acc", float64(400+i), int64(-200+i), 400+i))
	}
	for i := range 400 {
		val := float64(800 + i)
		if i == 399 {
			val = 4242.5
		}
		extremeRows = append(extremeRows, row(12, 1, 1, "worker", "0", "acc", val, math.MaxInt64-int64(399-i)*1_000_000_000_000, 800+i))
	}
	extremeRows = append(extremeRows,
		row(12, 2, 1, "worker", "0", "acc", -1.5, math.MinInt64, 1),
		row(12, 2, 1, "worker", "0", "acc", 0.0, -42, 2),
		row(12, 2, 1, "worker", "0", "acc", 2.5, math.MaxInt64, 3),
	)
	insertMetricRows(ctx, t, conn, extremeRows)

	t.Run("step series sparse extreme steps preserve real last step and value", func(t *testing.T) {
		got, err := q.QueryWorkUnitStepSeries(ctx, 12, "acc", []int64{1, 2})
		if err != nil {
			t.Fatalf("QueryWorkUnitStepSeries() error = %v", err)
		}
		large := got[1]
		if !large.Downsampled || large.MixedExecutions || len(large.Points) != DefaultMaxStepSeriesPoints {
			t.Fatalf("WU 1 extreme: downsampled=%v mixed=%v len=%d", large.Downsampled, large.MixedExecutions, len(large.Points))
		}
		if large.Points[0].Step != math.MinInt64 || large.Points[0].Min != 0.0 {
			t.Errorf("WU 1 first bucket = %+v, want Step=MinInt64 Min=0.0", large.Points[0])
		}
		wantLast := WorkUnitStepPoint{Step: math.MaxInt64, Value: 4242.5, Min: 4242.5, Max: 4242.5, Timestamp: ts(1199)}
		if diff := cmp.Diff(wantLast, large.Points[len(large.Points)-1], floatOpt); diff != "" {
			t.Errorf("WU 1 last point mismatch (-want +got):\n%s", diff)
		}
		for i, p := range large.Points {
			if i > 0 && p.Step <= large.Points[i-1].Step {
				t.Fatalf("WU 1 steps not strictly ascending at %d: %d <= %d", i, p.Step, large.Points[i-1].Step)
			}
			if math.IsNaN(p.Value) || math.IsInf(p.Value, 0) || p.Min > p.Value+1e-9 || p.Value > p.Max+1e-9 {
				t.Fatalf("WU 1 invalid bucket stats at %d: %+v", i, p)
			}
		}
		wantSmall := WorkUnitStepSeries{
			WorkUnitID: 2,
			Points: []WorkUnitStepPoint{
				{Step: math.MinInt64, Value: -1.5, Min: -1.5, Max: -1.5, Timestamp: ts(1)},
				{Step: -42, Value: 0.0, Min: 0.0, Max: 0.0, Timestamp: ts(2)},
				{Step: math.MaxInt64, Value: 2.5, Min: 2.5, Max: 2.5, Timestamp: ts(3)},
			},
		}
		if diff := cmp.Diff(wantSmall, got[2], floatOpt); diff != "" {
			t.Errorf("WU 2 small extreme steps mismatch (-want +got):\n%s", diff)
		}
	})

	t.Run("step series bigquery returns Unimplemented", func(t *testing.T) {
		bq, err := NewBigQuery(stubBigQueryConn{})
		if err != nil {
			t.Fatalf("NewBigQuery() error = %v", err)
		}
		if _, err := bq.QueryWorkUnitStepSeries(ctx, 10, "acc", []int64{1, 2}); status.Code(err) != codes.Unimplemented {
			t.Fatalf("BigQuery QueryWorkUnitStepSeries() error = %v (code %v), want Unimplemented", err, status.Code(err))
		}
	})
}
