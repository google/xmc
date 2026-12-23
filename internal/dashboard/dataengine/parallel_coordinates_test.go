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
	"bytes"
	"context"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/ClickHouse/clickhouse-go/v2/lib/driver"
	"github.com/google/go-cmp/cmp"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/encoding/protojson"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/testing/protocmp"
	"google.golang.org/protobuf/types/known/structpb"
	"google.golang.org/protobuf/types/known/timestamppb"

	dpb "xmanager_cloud/api/protos/dashboard"
	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/experiment/experimenttest"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/prototest"
	"xmanager_cloud/pkg/metricsquery"
)

type ctxMarkerKey struct{}

// fakeStudyReader serves one experiment and pages through its work units like the experiment store:
// page tokens are the offset of the next page.
type fakeStudyReader struct {
	experiment   *essmsgpb.Experiment
	fetchErr     error
	workUnits    []*essmsgpb.WorkUnit
	listErr      error
	fetchCtx     context.Context
	listCtx      context.Context
	listedParent string
	listedOrder  string
	listCalls    int
}

func (f *fakeStudyReader) FetchExperiment(ctx context.Context, xid int64) (*essmsgpb.Experiment, error) {
	f.fetchCtx = ctx
	if f.fetchErr != nil {
		return nil, f.fetchErr
	}
	if f.experiment == nil || f.experiment.GetName() != fmt.Sprintf("experiments/%d", xid) {
		return nil, fmt.Errorf("experiment %d: %w", xid, grpcerr.ErrNotFound)
	}
	return f.experiment, nil
}

func (f *fakeStudyReader) ListWorkUnits(ctx context.Context, parent string, pageSize int32, pageToken, _, orderBy string, _ time.Duration) ([]*essmsgpb.WorkUnit, string, error) {
	f.listCtx = ctx
	f.listCalls++
	f.listedParent = parent
	f.listedOrder = orderBy
	if f.listErr != nil {
		return nil, "", f.listErr
	}
	start := 0
	if pageToken != "" {
		start, _ = strconv.Atoi(pageToken)
	}
	end := min(start+int(pageSize), len(f.workUnits))
	next := ""
	if end < len(f.workUnits) {
		next = strconv.Itoa(end)
	}
	return f.workUnits[start:end], next, nil
}

var (
	testCreateTime   = timestamppb.New(time.Date(2026, 11, 19, 10, 0, 0, 0, time.UTC))
	testCompleteTime = timestamppb.New(time.Date(2026, 11, 19, 11, 0, 0, 0, time.UTC))
)

// repeatingTokenReader is a faulty store that always hands back the same page token.
type repeatingTokenReader struct {
	fakeStudyReader
}

func (r *repeatingTokenReader) ListWorkUnits(context.Context, string, int32, string, string, string, time.Duration) ([]*essmsgpb.WorkUnit, string, error) {
	r.listCalls++
	return nil, "stuck", nil
}

func baseStudyExperiment() *essmsgpb.Experiment {
	cfg := prototest.Modify(experimenttest.StudyConfig(), func(c *essmsgpb.StudyConfig) {
		c.Parameters = c.Parameters[:1]
	})
	return &essmsgpb.Experiment{
		Name:           "experiments/1001",
		ExperimentType: essmsgpb.Experiment_STUDY,
		TypeConfig:     &essmsgpb.Experiment_StudyConfig{StudyConfig: cfg},
	}
}

func multiAxisStudyExperiment(goal essmsgpb.MetricSpec_GoalType, metricID string) *essmsgpb.Experiment {
	return &essmsgpb.Experiment{
		Name:           "experiments/1001",
		ExperimentType: essmsgpb.Experiment_STUDY,
		TypeConfig: &essmsgpb.Experiment_StudyConfig{StudyConfig: &essmsgpb.StudyConfig{
			Parameters: []*essmsgpb.ParameterSpec{
				{ParameterId: "lr", ParameterValueSpec: &essmsgpb.ParameterSpec_DoubleValueSpec{DoubleValueSpec: &essmsgpb.DoubleValueSpec{MinValue: 0, MaxValue: 1}}, ScaleType: essmsgpb.ParameterSpec_LINEAR},
				{ParameterId: "layers", ParameterValueSpec: &essmsgpb.ParameterSpec_IntegerValueSpec{IntegerValueSpec: &essmsgpb.IntegerValueSpec{MinValue: 0, MaxValue: 8}}},
				{ParameterId: "batch", ParameterValueSpec: &essmsgpb.ParameterSpec_DiscreteValueSpec{DiscreteValueSpec: &essmsgpb.DiscreteValueSpec{Values: []float64{16, 32}}}},
				{ParameterId: "opt", ParameterValueSpec: &essmsgpb.ParameterSpec_CategoricalValueSpec{CategoricalValueSpec: &essmsgpb.CategoricalValueSpec{Values: []string{"sgd", "adam", ""}}}},
			},
			Metrics: []*essmsgpb.MetricSpec{{MetricId: metricID, Goal: goal}},
		}},
	}
}

func wantStudyPlotData(minVal, maxVal float64, trajectories ...*dpb.ParallelCoordinatesData_RunTrajectory) *dpb.ChartData_PlotData {
	return &dpb.ChartData_PlotData{
		PlotId: "study",
		Type:   dpb.PlotType_PARALLEL_COORDINATES,
		Content: &dpb.ChartData_PlotData_ParallelCoordinatesData{ParallelCoordinatesData: &dpb.ParallelCoordinatesData{
			Axes: []*dpb.ParallelCoordinatesData_Axis{{
				ParameterId: "learning_rate",
				Values:      &dpb.ParallelCoordinatesData_Axis_DoubleRange_{DoubleRange: &dpb.ParallelCoordinatesData_Axis_DoubleRange{MinValue: 1e-5, MaxValue: 1e-1}},
				ScaleType:   dpb.ParallelCoordinatesData_Axis_LOG,
			}},
			Objective:    &dpb.ParallelCoordinatesData_Objective{MetricId: "accuracy", Goal: dpb.ParallelCoordinatesData_Objective_MAXIMIZE, MinValue: minVal, MaxValue: maxVal},
			Trajectories: trajectories,
		}},
	}
}

func testWorkUnit(wid int64, state essmsgpb.WorkUnitStatus_WorkUnitState, complete *timestamppb.Timestamp) *essmsgpb.WorkUnit {
	return &essmsgpb.WorkUnit{
		Name:       fmt.Sprintf("experiments/1001/workUnits/%d", wid),
		CreateTime: testCreateTime,
		CurrentWorkUnitExecution: &essmsgpb.WorkUnitExecution{
			Status:       &essmsgpb.WorkUnitStatus{State: state},
			CompleteTime: complete,
		},
	}
}

func testWorkUnitWithParams(wid int64, state essmsgpb.WorkUnitStatus_WorkUnitState, complete *timestamppb.Timestamp, fields map[string]*structpb.Value) *essmsgpb.WorkUnit {
	wu := testWorkUnit(wid, state, complete)
	wu.Parameters = &structpb.Struct{Fields: fields}
	return wu
}

func testTrajectory(wid int64, state dpb.ParallelCoordinatesData_RunTrajectory_WorkUnitState, complete *timestamppb.Timestamp) *dpb.ParallelCoordinatesData_RunTrajectory {
	return &dpb.ParallelCoordinatesData_RunTrajectory{Wid: wid, State: state, CreateTime: testCreateTime, CompleteTime: complete}
}

func testTrajectoryWithValues(wid int64, state dpb.ParallelCoordinatesData_RunTrajectory_WorkUnitState, complete *timestamppb.Timestamp, num map[string]float64, cat map[string]string, obj *float64) *dpb.ParallelCoordinatesData_RunTrajectory {
	t := testTrajectory(wid, state, complete)
	t.NumericValues, t.CategoricalValues, t.ObjectiveValue = num, cat, obj
	return t
}

func withWorkUnitTrialID(wu *essmsgpb.WorkUnit, trialID string) *essmsgpb.WorkUnit {
	return prototest.Modify(wu, func(w *essmsgpb.WorkUnit) { w.TrialId = trialID })
}

func withTrajectoryTrialID(traj *dpb.ParallelCoordinatesData_RunTrajectory, trialID string) *dpb.ParallelCoordinatesData_RunTrajectory {
	return prototest.Modify(traj, func(tr *dpb.ParallelCoordinatesData_RunTrajectory) { tr.TrialId = trialID })
}

type objectiveQueryRecorder struct {
	conn  *mockClickHouseConn
	calls int
	query string
	args  []any
}

func newObjectiveQueryRecorder(rows [][]any, err error) *objectiveQueryRecorder {
	rec := &objectiveQueryRecorder{}
	rec.conn = &mockClickHouseConn{
		queryFn: func(_ context.Context, query string, args ...any) (driver.Rows, error) {
			rec.calls++
			rec.query, rec.args = query, args
			if err != nil {
				return nil, err
			}
			return &mockRows{Data: rows}, nil
		},
	}
	return rec
}

func newTestStudyEngine(t *testing.T, reader StudyReader, conn ClickHouseConn) *DataEngine {
	t.Helper()
	q, err := metricsquery.NewClickHouse(conn)
	if err != nil {
		t.Fatalf("metricsquery.NewClickHouse() error = %v", err)
	}
	return &DataEngine{querier: q, studies: reader}
}

var parallelCoordinatesPlot = &dpb.PlotSpec{PlotId: "study", Type: dpb.PlotType_PARALLEL_COORDINATES}

func TestFetchParallelCoordinatesData(t *testing.T) {
	reader := &fakeStudyReader{
		experiment: baseStudyExperiment(),
		workUnits: []*essmsgpb.WorkUnit{
			withWorkUnitTrialID(testWorkUnitWithParams(1, essmsgpb.WorkUnitStatus_COMPLETED, testCompleteTime, map[string]*structpb.Value{"learning_rate": structpb.NewNumberValue(0.01)}), "1"),
			withWorkUnitTrialID(testWorkUnitWithParams(2, essmsgpb.WorkUnitStatus_RUNNING, nil, map[string]*structpb.Value{"learning_rate": structpb.NewNumberValue(0.001)}), "trial_abc-9"),
		},
	}
	rec := newObjectiveQueryRecorder([][]any{
		{int64(1), 0.92, int64(50), testCompleteTime.AsTime()},
		{int64(2), 0.75, int64(10), testCreateTime.AsTime()},
	}, nil)
	engine := newTestStudyEngine(t, reader, rec.conn)
	ctx := context.WithValue(context.Background(), ctxMarkerKey{}, "req-1")

	got, err := engine.fetchParallelCoordinatesData(ctx, 1001, parallelCoordinatesPlot)
	if err != nil {
		t.Fatalf("fetchParallelCoordinatesData() error = %v", err)
	}
	want := []*dpb.ChartData_PlotData{wantStudyPlotData(0.75, 0.92,
		withTrajectoryTrialID(testTrajectoryWithValues(1, dpb.ParallelCoordinatesData_RunTrajectory_COMPLETED, testCompleteTime, map[string]float64{"learning_rate": 0.01}, nil, proto.Float64(0.92)), "1"),
		withTrajectoryTrialID(testTrajectoryWithValues(2, dpb.ParallelCoordinatesData_RunTrajectory_RUNNING, nil, map[string]float64{"learning_rate": 0.001}, nil, proto.Float64(0.75)), "trial_abc-9"),
	)}
	if diff := cmp.Diff(want, got, protocmp.Transform()); diff != "" {
		t.Errorf("fetchParallelCoordinatesData() mismatch (-want +got):\n%s", diff)
	}
	if rec.calls != 1 || !strings.Contains(rec.query, "step_value DESC") {
		t.Errorf("objective query calls=%d query=%q, want 1 DESC query", rec.calls, rec.query)
	}
	if diff := cmp.Diff([]any{int64(1001), "accuracy"}, rec.args); diff != "" {
		t.Errorf("objective query args mismatch (-want +got):\n%s", diff)
	}
	if reader.listedParent != "experiments/1001" || reader.listedOrder != "work_unit_id" {
		t.Errorf("ListWorkUnits = (%q, %q), want (experiments/1001, work_unit_id)", reader.listedParent, reader.listedOrder)
	}
	if reader.fetchCtx.Value(ctxMarkerKey{}) != "req-1" || reader.listCtx.Value(ctxMarkerKey{}) != "req-1" {
		t.Errorf("ctx propagation = (%v, %v), want req-1", reader.fetchCtx.Value(ctxMarkerKey{}), reader.listCtx.Value(ctxMarkerKey{}))
	}
}

func TestFetchParallelCoordinatesDataNoWorkUnitsSkipsMetricsQuery(t *testing.T) {
	rec := newObjectiveQueryRecorder(nil, errors.New("must not query metrics"))
	engine := newTestStudyEngine(t, &fakeStudyReader{experiment: baseStudyExperiment()}, rec.conn)

	got, err := engine.fetchParallelCoordinatesData(context.Background(), 1001, parallelCoordinatesPlot)
	if err != nil {
		t.Fatalf("fetchParallelCoordinatesData() error = %v", err)
	}
	if diff := cmp.Diff([]*dpb.ChartData_PlotData{wantStudyPlotData(0, 1)}, got, protocmp.Transform()); diff != "" {
		t.Errorf("fetchParallelCoordinatesData() mismatch (-want +got):\n%s", diff)
	}
	if rec.calls != 0 {
		t.Errorf("metrics query calls = %d, want 0", rec.calls)
	}
}

func TestFetchParallelCoordinatesDataParametersObjectivesAndBounds(t *testing.T) {
	ts := testCreateTime.AsTime()
	tests := []struct {
		name             string
		experiment       *essmsgpb.Experiment
		workUnits        []*essmsgpb.WorkUnit
		metricRows       [][]any
		wantDir          string
		wantMin, wantMax float64
		wantTrajs        []*dpb.ParallelCoordinatesData_RunTrajectory
		wantNoQuery      bool
	}{
		{
			name:       "minimize with all axis kinds, real zeros, empty string, wrong kind, and non-finite ignored",
			experiment: multiAxisStudyExperiment(essmsgpb.MetricSpec_MINIMIZE, "val_loss"),
			workUnits: []*essmsgpb.WorkUnit{
				testWorkUnitWithParams(1, essmsgpb.WorkUnitStatus_COMPLETED, testCompleteTime, map[string]*structpb.Value{
					"lr": structpb.NewNumberValue(0.0), "layers": structpb.NewNumberValue(0.0),
					"batch": structpb.NewNumberValue(32), "opt": structpb.NewStringValue(""), "extra": structpb.NewNumberValue(99),
				}),
				testWorkUnitWithParams(2, essmsgpb.WorkUnitStatus_RUNNING, nil, map[string]*structpb.Value{
					"lr": structpb.NewNumberValue(math.NaN()), "layers": structpb.NewNumberValue(math.Inf(1)),
					"batch": structpb.NewStringValue("wrong-kind"), "opt": structpb.NewNumberValue(123),
				}),
				testWorkUnit(3, essmsgpb.WorkUnitStatus_SCHEDULING, nil),
			},
			metricRows: [][]any{{int64(1), 0.0, int64(10), ts}, {int64(2), 0.45, int64(5), ts}, {int64(3), math.NaN(), int64(1), ts}},
			wantDir:    "step_value ASC", wantMin: 0.0, wantMax: 0.45,
			wantTrajs: []*dpb.ParallelCoordinatesData_RunTrajectory{
				testTrajectoryWithValues(1, dpb.ParallelCoordinatesData_RunTrajectory_COMPLETED, testCompleteTime, map[string]float64{"lr": 0.0, "layers": 0.0, "batch": 32}, map[string]string{"opt": ""}, proto.Float64(0.0)),
				testTrajectoryWithValues(2, dpb.ParallelCoordinatesData_RunTrajectory_RUNNING, nil, nil, nil, proto.Float64(0.45)),
				testTrajectory(3, dpb.ParallelCoordinatesData_RunTrajectory_SCHEDULING, nil),
			},
		},
		{
			name:       "constant objective [v, v] with RUNNING trial",
			experiment: baseStudyExperiment(),
			workUnits:  []*essmsgpb.WorkUnit{testWorkUnit(1, essmsgpb.WorkUnitStatus_RUNNING, nil), testWorkUnit(2, essmsgpb.WorkUnitStatus_COMPLETED, testCompleteTime)},
			metricRows: [][]any{{int64(1), 0.5, int64(5), ts}, {int64(2), 0.5, int64(10), ts}},
			wantDir:    "step_value DESC", wantMin: 0.5, wantMax: 0.5,
			wantTrajs: []*dpb.ParallelCoordinatesData_RunTrajectory{
				testTrajectoryWithValues(1, dpb.ParallelCoordinatesData_RunTrajectory_RUNNING, nil, nil, nil, proto.Float64(0.5)),
				testTrajectoryWithValues(2, dpb.ParallelCoordinatesData_RunTrajectory_COMPLETED, testCompleteTime, nil, nil, proto.Float64(0.5)),
			},
		},
		{
			name:       "real zero constant objective [0, 0] distinct from empty [0, 1]",
			experiment: baseStudyExperiment(),
			workUnits:  []*essmsgpb.WorkUnit{testWorkUnit(1, essmsgpb.WorkUnitStatus_RUNNING, nil)},
			metricRows: [][]any{{int64(1), 0.0, int64(1), ts}},
			wantDir:    "step_value DESC", wantMin: 0.0, wantMax: 0.0,
			wantTrajs: []*dpb.ParallelCoordinatesData_RunTrajectory{testTrajectoryWithValues(1, dpb.ParallelCoordinatesData_RunTrajectory_RUNNING, nil, nil, nil, proto.Float64(0.0))},
		},
		{
			name:       "empty objectives fallback [0, 1] and retain unmeasured trial",
			experiment: baseStudyExperiment(),
			workUnits:  []*essmsgpb.WorkUnit{testWorkUnit(1, essmsgpb.WorkUnitStatus_RUNNING, nil)},
			wantDir:    "step_value DESC", wantMin: 0.0, wantMax: 1.0,
			wantTrajs: []*dpb.ParallelCoordinatesData_RunTrajectory{testTrajectory(1, dpb.ParallelCoordinatesData_RunTrajectory_RUNNING, nil)},
		},
		{
			name:        "study without objective skips metrics query",
			experiment:  prototest.Modify(baseStudyExperiment(), func(e *essmsgpb.Experiment) { e.GetStudyConfig().Metrics = nil }),
			workUnits:   []*essmsgpb.WorkUnit{testWorkUnit(1, essmsgpb.WorkUnitStatus_RUNNING, nil)},
			wantNoQuery: true,
			wantTrajs:   []*dpb.ParallelCoordinatesData_RunTrajectory{testTrajectory(1, dpb.ParallelCoordinatesData_RunTrajectory_RUNNING, nil)},
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			rec := newObjectiveQueryRecorder(tt.metricRows, nil)
			engine := newTestStudyEngine(t, &fakeStudyReader{experiment: tt.experiment, workUnits: tt.workUnits}, rec.conn)
			got, err := engine.fetchParallelCoordinatesData(context.Background(), 1001, parallelCoordinatesPlot)
			if err != nil {
				t.Fatalf("fetchParallelCoordinatesData() error = %v", err)
			}
			pc := got[0].GetParallelCoordinatesData()
			if diff := cmp.Diff(tt.wantTrajs, pc.GetTrajectories(), protocmp.Transform()); diff != "" {
				t.Errorf("trajectories mismatch (-want +got):\n%s", diff)
			}
			if tt.wantNoQuery {
				if rec.calls != 0 || pc.GetObjective() != nil {
					t.Errorf("want no query and nil objective, got calls=%d objective=%v", rec.calls, pc.GetObjective())
				}
				return
			}
			if rec.calls != 1 || !strings.Contains(rec.query, tt.wantDir) {
				t.Errorf("calls=%d query=%q, want 1 query containing %q", rec.calls, rec.query, tt.wantDir)
			}
			if pc.GetObjective().GetMinValue() != tt.wantMin || pc.GetObjective().GetMaxValue() != tt.wantMax {
				t.Errorf("bounds = [%v, %v], want [%v, %v]", pc.GetObjective().GetMinValue(), pc.GetObjective().GetMaxValue(), tt.wantMin, tt.wantMax)
			}
		})
	}
}

func TestFetchParallelCoordinatesDataBigQueryGracefulDegradation(t *testing.T) {
	reader := &fakeStudyReader{
		experiment: baseStudyExperiment(),
		workUnits: []*essmsgpb.WorkUnit{
			withWorkUnitTrialID(testWorkUnitWithParams(1, essmsgpb.WorkUnitStatus_RUNNING, nil, map[string]*structpb.Value{"learning_rate": structpb.NewNumberValue(0.01)}), "trial_bq-1"),
			testWorkUnitWithParams(2, essmsgpb.WorkUnitStatus_SCHEDULING, nil, map[string]*structpb.Value{"learning_rate": structpb.NewNumberValue(0.02)}),
		},
	}
	engine, err := NewBigQuery(&stubBigQueryConn{})
	if err != nil {
		t.Fatalf("NewBigQuery() error = %v", err)
	}
	engine = engine.withStudyReader(reader)

	var logBuf bytes.Buffer
	ctx := logging.WithLogger(context.Background(), slog.New(slog.NewTextHandler(&logBuf, nil)))
	got, err := engine.fetchParallelCoordinatesData(ctx, 1001, parallelCoordinatesPlot)
	if err != nil {
		t.Fatalf("fetchParallelCoordinatesData() on BigQuery error = %v, want graceful degradation", err)
	}
	want := []*dpb.ChartData_PlotData{wantStudyPlotData(0, 1,
		withTrajectoryTrialID(testTrajectoryWithValues(1, dpb.ParallelCoordinatesData_RunTrajectory_RUNNING, nil, map[string]float64{"learning_rate": 0.01}, nil, nil), "trial_bq-1"),
		testTrajectoryWithValues(2, dpb.ParallelCoordinatesData_RunTrajectory_SCHEDULING, nil, map[string]float64{"learning_rate": 0.02}, nil, nil),
	)}
	if diff := cmp.Diff(want, got, protocmp.Transform()); diff != "" {
		t.Errorf("BigQuery fallback mismatch (-want +got):\n%s", diff)
	}
	if !strings.Contains(logBuf.String(), "level=WARN") || !strings.Contains(logBuf.String(), "Objective aggregation is not supported") {
		t.Errorf("BigQuery fallback log = %q, want WARN about unsupported objective aggregation", logBuf.String())
	}
}

func TestFetchParallelCoordinatesDataMultiPageSingleObjectiveQuery(t *testing.T) {
	const total = workUnitPageSize + 2
	trialIDForWID := func(wid int64) string { return fmt.Sprintf("opaque-trial-%d", total-wid+100) }
	reader := &fakeStudyReader{experiment: baseStudyExperiment()}
	for wid := int64(1); wid <= total; wid++ {
		reader.workUnits = append(reader.workUnits, withWorkUnitTrialID(testWorkUnitWithParams(wid, essmsgpb.WorkUnitStatus_RUNNING, nil, map[string]*structpb.Value{
			"learning_rate": structpb.NewNumberValue(float64(wid) * 1e-4),
		}), trialIDForWID(wid)))
	}
	rec := newObjectiveQueryRecorder([][]any{
		{int64(1), 0.25, int64(1), testCreateTime.AsTime()},
		{int64(total), 0.95, int64(10), testCreateTime.AsTime()},
	}, nil)
	got, err := newTestStudyEngine(t, reader, rec.conn).fetchParallelCoordinatesData(context.Background(), 1001, parallelCoordinatesPlot)
	if err != nil {
		t.Fatalf("fetchParallelCoordinatesData() error = %v", err)
	}
	pc := got[0].GetParallelCoordinatesData()
	if len(pc.GetTrajectories()) != total || reader.listCalls != 2 || rec.calls != 1 {
		t.Fatalf("trajectories=%d listCalls=%d queryCalls=%d, want %d, 2, 1", len(pc.GetTrajectories()), reader.listCalls, rec.calls, total)
	}
	for i, traj := range pc.GetTrajectories() {
		wantWID := int64(i + 1)
		if traj.GetWid() != wantWID || traj.GetTrialId() != trialIDForWID(wantWID) {
			t.Fatalf("trajectory[%d] = (wid=%d, trial_id=%q), want (wid=%d, trial_id=%q)",
				i, traj.GetWid(), traj.GetTrialId(), wantWID, trialIDForWID(wantWID))
		}
	}
	if pc.GetObjective().GetMinValue() != 0.25 || pc.GetObjective().GetMaxValue() != 0.95 ||
		pc.GetTrajectories()[total-1].GetObjectiveValue() != 0.95 || pc.GetTrajectories()[1].ObjectiveValue != nil {
		t.Errorf("unexpected multi-page objective join or bounds: obj=%v wid2=%v widLast=%v",
			pc.GetObjective(), pc.GetTrajectories()[1].ObjectiveValue, pc.GetTrajectories()[total-1].ObjectiveValue)
	}
}

func TestListRunTrajectoriesFollowsEveryPage(t *testing.T) {
	for _, count := range []int{workUnitPageSize - 1, workUnitPageSize, workUnitPageSize + 1, 2*workUnitPageSize + 3} {
		t.Run(strconv.Itoa(count), func(t *testing.T) {
			trialIDForWID := func(wid int64) string {
				if wid == int64(workUnitPageSize) {
					return ""
				}
				return fmt.Sprintf("trial_page_%d", int64(count)-wid+1)
			}
			reader := &fakeStudyReader{}
			for wid := int64(1); wid <= int64(count); wid++ {
				reader.workUnits = append(reader.workUnits, withWorkUnitTrialID(testWorkUnit(wid, essmsgpb.WorkUnitStatus_SCHEDULING, nil), trialIDForWID(wid)))
			}

			got, err := listRunTrajectories(context.Background(), reader, 1001, nil)
			if err != nil {
				t.Fatalf("listRunTrajectories() error = %v", err)
			}
			if len(got) != count {
				t.Fatalf("listRunTrajectories() returned %d trajectories, want %d", len(got), count)
			}
			for i, trajectory := range got {
				wantWID := int64(i + 1)
				if trajectory.GetWid() != wantWID || trajectory.GetTrialId() != trialIDForWID(wantWID) {
					t.Fatalf("trajectory %d = (wid=%d, trial_id=%q), want (wid=%d, trial_id=%q)",
						i, trajectory.GetWid(), trajectory.GetTrialId(), wantWID, trialIDForWID(wantWID))
				}
			}
			if wantCalls := (count + workUnitPageSize - 1) / workUnitPageSize; reader.listCalls != wantCalls {
				t.Errorf("ListWorkUnits called %d times, want %d", reader.listCalls, wantCalls)
			}
		})
	}
}

func TestFetchParallelCoordinatesDataTrialIDProjection(t *testing.T) {
	ts := testCreateTime.AsTime()
	maxLenTrialID := strings.Repeat("t", 128)
	lrParams := func(v float64) map[string]*structpb.Value {
		return map[string]*structpb.Value{"learning_rate": structpb.NewNumberValue(v)}
	}
	tests := []struct {
		name       string
		workUnits  []*essmsgpb.WorkUnit
		metricRows [][]any
		wantTrajs  []*dpb.ParallelCoordinatesData_RunTrajectory
	}{
		{
			name: "opaque numeric, alphanumeric, and 128-byte trial IDs preserved verbatim",
			workUnits: []*essmsgpb.WorkUnit{
				withWorkUnitTrialID(testWorkUnitWithParams(1, essmsgpb.WorkUnitStatus_COMPLETED, testCompleteTime, lrParams(0.01)), "1"),
				withWorkUnitTrialID(testWorkUnitWithParams(2, essmsgpb.WorkUnitStatus_RUNNING, nil, lrParams(0.02)), "trial_abc-9"),
				withWorkUnitTrialID(testWorkUnitWithParams(3, essmsgpb.WorkUnitStatus_SCHEDULING, nil, lrParams(0.03)), maxLenTrialID),
			},
			metricRows: [][]any{{int64(1), 0.91, int64(10), ts}},
			wantTrajs: []*dpb.ParallelCoordinatesData_RunTrajectory{
				withTrajectoryTrialID(testTrajectoryWithValues(1, dpb.ParallelCoordinatesData_RunTrajectory_COMPLETED, testCompleteTime, map[string]float64{"learning_rate": 0.01}, nil, proto.Float64(0.91)), "1"),
				withTrajectoryTrialID(testTrajectoryWithValues(2, dpb.ParallelCoordinatesData_RunTrajectory_RUNNING, nil, map[string]float64{"learning_rate": 0.02}, nil, nil), "trial_abc-9"),
				withTrajectoryTrialID(testTrajectoryWithValues(3, dpb.ParallelCoordinatesData_RunTrajectory_SCHEDULING, nil, map[string]float64{"learning_rate": 0.03}, nil, nil), maxLenTrialID),
			},
		},
		{
			name: "duplicate parameter combinations keep distinct wids and trial IDs",
			workUnits: []*essmsgpb.WorkUnit{
				withWorkUnitTrialID(testWorkUnitWithParams(10, essmsgpb.WorkUnitStatus_COMPLETED, testCompleteTime, lrParams(0.005)), "trial-alpha"),
				withWorkUnitTrialID(testWorkUnitWithParams(20, essmsgpb.WorkUnitStatus_COMPLETED, testCompleteTime, lrParams(0.005)), "trial-beta"),
			},
			metricRows: [][]any{{int64(10), 0.81, int64(5), ts}, {int64(20), 0.85, int64(5), ts}},
			wantTrajs: []*dpb.ParallelCoordinatesData_RunTrajectory{
				withTrajectoryTrialID(testTrajectoryWithValues(10, dpb.ParallelCoordinatesData_RunTrajectory_COMPLETED, testCompleteTime, map[string]float64{"learning_rate": 0.005}, nil, proto.Float64(0.81)), "trial-alpha"),
				withTrajectoryTrialID(testTrajectoryWithValues(20, dpb.ParallelCoordinatesData_RunTrajectory_COMPLETED, testCompleteTime, map[string]float64{"learning_rate": 0.005}, nil, proto.Float64(0.85)), "trial-beta"),
			},
		},
		{
			name: "identical trial ID across distinct wids is neither deduplicated nor re-keyed",
			workUnits: []*essmsgpb.WorkUnit{
				withWorkUnitTrialID(testWorkUnitWithParams(1, essmsgpb.WorkUnitStatus_COMPLETED, testCompleteTime, lrParams(0.01)), "dup-trial-7"),
				withWorkUnitTrialID(testWorkUnitWithParams(2, essmsgpb.WorkUnitStatus_RUNNING, nil, lrParams(0.02)), "dup-trial-7"),
			},
			metricRows: [][]any{{int64(1), 0.70, int64(5), ts}, {int64(2), 0.90, int64(8), ts}},
			wantTrajs: []*dpb.ParallelCoordinatesData_RunTrajectory{
				withTrajectoryTrialID(testTrajectoryWithValues(1, dpb.ParallelCoordinatesData_RunTrajectory_COMPLETED, testCompleteTime, map[string]float64{"learning_rate": 0.01}, nil, proto.Float64(0.70)), "dup-trial-7"),
				withTrajectoryTrialID(testTrajectoryWithValues(2, dpb.ParallelCoordinatesData_RunTrajectory_RUNNING, nil, map[string]float64{"learning_rate": 0.02}, nil, proto.Float64(0.90)), "dup-trial-7"),
			},
		},
		{
			name: "missing or empty trial ID yields empty string without synthesis",
			workUnits: []*essmsgpb.WorkUnit{
				testWorkUnitWithParams(1, essmsgpb.WorkUnitStatus_RUNNING, nil, lrParams(0.01)),
				withWorkUnitTrialID(testWorkUnitWithParams(2, essmsgpb.WorkUnitStatus_RUNNING, nil, lrParams(0.02)), "trial-2"),
				withWorkUnitTrialID(testWorkUnit(3, essmsgpb.WorkUnitStatus_SCHEDULING, nil), ""),
			},
			wantTrajs: []*dpb.ParallelCoordinatesData_RunTrajectory{
				testTrajectoryWithValues(1, dpb.ParallelCoordinatesData_RunTrajectory_RUNNING, nil, map[string]float64{"learning_rate": 0.01}, nil, nil),
				withTrajectoryTrialID(testTrajectoryWithValues(2, dpb.ParallelCoordinatesData_RunTrajectory_RUNNING, nil, map[string]float64{"learning_rate": 0.02}, nil, nil), "trial-2"),
				testTrajectory(3, dpb.ParallelCoordinatesData_RunTrajectory_SCHEDULING, nil),
			},
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			rec := newObjectiveQueryRecorder(tt.metricRows, nil)
			engine := newTestStudyEngine(t, &fakeStudyReader{experiment: baseStudyExperiment(), workUnits: tt.workUnits}, rec.conn)
			got, err := engine.fetchParallelCoordinatesData(context.Background(), 1001, parallelCoordinatesPlot)
			if err != nil {
				t.Fatalf("fetchParallelCoordinatesData() error = %v", err)
			}
			if diff := cmp.Diff(tt.wantTrajs, got[0].GetParallelCoordinatesData().GetTrajectories(), protocmp.Transform()); diff != "" {
				t.Errorf("trajectories mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

func TestRunTrajectoryProtoJSONWireCompatibility(t *testing.T) {
	marshalOpts := protojson.MarshalOptions{EmitUnpopulated: false}
	tests := []struct {
		name            string
		traj            *dpb.ParallelCoordinatesData_RunTrajectory
		wantContains    string
		wantNotContains string
		preChangeJSON   string
	}{
		{
			name:            "empty trial_id omitted under EmitUnpopulated false and absent field unmarshals to empty",
			traj:            testTrajectoryWithValues(1, dpb.ParallelCoordinatesData_RunTrajectory_RUNNING, nil, map[string]float64{"learning_rate": 0.01}, nil, proto.Float64(0.92)),
			wantNotContains: `"trialId"`,
			preChangeJSON:   `{"wid":"1","state":"RUNNING","createTime":"2026-11-19T10:00:00Z","numericValues":{"learning_rate":0.01},"objectiveValue":0.92}`,
		},
		{
			name:         "populated trial_id emitted as trialId and round-trips",
			traj:         withTrajectoryTrialID(testTrajectoryWithValues(2, dpb.ParallelCoordinatesData_RunTrajectory_COMPLETED, testCompleteTime, map[string]float64{"learning_rate": 0.001}, nil, proto.Float64(0.95)), "trial_abc-9"),
			wantContains: `"trialId":"trial_abc-9"`,
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			raw, err := marshalOpts.Marshal(tt.traj)
			if err != nil {
				t.Fatalf("Marshal() error = %v", err)
			}
			compact := strings.ReplaceAll(string(raw), " ", "")
			if tt.wantContains != "" && !strings.Contains(compact, tt.wantContains) {
				t.Errorf("Marshal() = %s, want substring %s", raw, tt.wantContains)
			}
			if tt.wantNotContains != "" && strings.Contains(compact, tt.wantNotContains) {
				t.Errorf("Marshal() = %s, want %s omitted", raw, tt.wantNotContains)
			}
			var roundTripped dpb.ParallelCoordinatesData_RunTrajectory
			if err := protojson.Unmarshal(raw, &roundTripped); err != nil {
				t.Fatalf("Unmarshal(marshaled) error = %v", err)
			}
			if diff := cmp.Diff(tt.traj, &roundTripped, protocmp.Transform()); diff != "" {
				t.Errorf("round-trip mismatch (-want +got):\n%s", diff)
			}
			if tt.preChangeJSON == "" {
				return
			}
			var fromPreChange dpb.ParallelCoordinatesData_RunTrajectory
			if err := protojson.Unmarshal([]byte(tt.preChangeJSON), &fromPreChange); err != nil {
				t.Fatalf("Unmarshal(preChangeJSON) error = %v", err)
			}
			if diff := cmp.Diff(tt.traj, &fromPreChange, protocmp.Transform()); diff != "" {
				t.Errorf("pre-change JSON unmarshal mismatch (-want +got):\n%s", diff)
			}
			if fromPreChange.GetTrialId() != "" {
				t.Errorf("fromPreChange.GetTrialId() = %q, want empty", fromPreChange.GetTrialId())
			}
		})
	}
}

func TestFetchParallelCoordinatesDataErrors(t *testing.T) {
	standard := prototest.Modify(baseStudyExperiment(), func(e *essmsgpb.Experiment) {
		e.ExperimentType, e.TypeConfig = essmsgpb.Experiment_STANDARD, nil
	})
	studyWithoutConfig := prototest.Modify(baseStudyExperiment(), func(e *essmsgpb.Experiment) { e.TypeConfig = nil })
	unspecifiedGoal := prototest.Modify(baseStudyExperiment(), func(e *essmsgpb.Experiment) {
		e.GetStudyConfig().Metrics[0].Goal = essmsgpb.MetricSpec_GOAL_TYPE_UNSPECIFIED
	})
	emptyConn := newObjectiveQueryRecorder(nil, nil).conn
	failingConn := newObjectiveQueryRecorder(nil, errors.New("clickhouse timeout")).conn
	runningWU := []*essmsgpb.WorkUnit{testWorkUnit(1, essmsgpb.WorkUnitStatus_RUNNING, nil)}

	tests := []struct {
		name     string
		engine   *DataEngine
		wantCode codes.Code
	}{
		{name: "no study reader", engine: newTestStudyEngine(t, nil, emptyConn), wantCode: codes.FailedPrecondition},
		{name: "standard experiment", engine: newTestStudyEngine(t, &fakeStudyReader{experiment: standard}, emptyConn), wantCode: codes.FailedPrecondition},
		{name: "study without study config", engine: newTestStudyEngine(t, &fakeStudyReader{experiment: studyWithoutConfig}, emptyConn), wantCode: codes.FailedPrecondition},
		{name: "experiment not found", engine: newTestStudyEngine(t, &fakeStudyReader{}, emptyConn), wantCode: codes.NotFound},
		{name: "experiment read fails", engine: newTestStudyEngine(t, &fakeStudyReader{fetchErr: errors.New("spanner unavailable")}, emptyConn), wantCode: codes.Unknown},
		{name: "work unit list fails", engine: newTestStudyEngine(t, &fakeStudyReader{experiment: baseStudyExperiment(), listErr: grpcerr.ErrUnavailable}, emptyConn), wantCode: codes.Unavailable},
		{name: "invalid work unit name", engine: newTestStudyEngine(t, &fakeStudyReader{experiment: baseStudyExperiment(), workUnits: []*essmsgpb.WorkUnit{{Name: "experiments/1001/workUnits/0"}}}, emptyConn), wantCode: codes.Internal},
		{name: "repeated page token", engine: newTestStudyEngine(t, &repeatingTokenReader{fakeStudyReader: fakeStudyReader{experiment: baseStudyExperiment()}}, emptyConn), wantCode: codes.Internal},
		{name: "nil querier with trajectories", engine: &DataEngine{studies: &fakeStudyReader{experiment: baseStudyExperiment(), workUnits: runningWU}}, wantCode: codes.FailedPrecondition},
		{name: "unspecified objective goal", engine: newTestStudyEngine(t, &fakeStudyReader{experiment: unspecifiedGoal, workUnits: runningWU}, emptyConn), wantCode: codes.FailedPrecondition},
		{name: "ordinary metrics query error propagated", engine: newTestStudyEngine(t, &fakeStudyReader{experiment: baseStudyExperiment(), workUnits: runningWU}, failingConn), wantCode: codes.Unknown},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			_, err := tc.engine.fetchParallelCoordinatesData(context.Background(), 1001, parallelCoordinatesPlot)
			if err == nil {
				t.Fatal("fetchParallelCoordinatesData() error = nil, want an error")
			}
			if got := status.Code(err); got != tc.wantCode {
				t.Errorf("fetchParallelCoordinatesData() code = %v, want %v (err: %v)", got, tc.wantCode, err)
			}
		})
	}
}

func TestRunTrajectoryWithoutExecution(t *testing.T) {
	got, err := runTrajectory(&essmsgpb.WorkUnit{Name: "experiments/1001/workUnits/3", CreateTime: testCreateTime}, nil)
	if err != nil {
		t.Fatalf("runTrajectory() error = %v", err)
	}
	want := testTrajectory(3, dpb.ParallelCoordinatesData_RunTrajectory_WORK_UNIT_STATE_UNSPECIFIED, nil)
	if diff := cmp.Diff(want, got, protocmp.Transform()); diff != "" {
		t.Errorf("runTrajectory() mismatch (-want +got):\n%s", diff)
	}
}

func TestProviderFetchChartDataServesParallelCoordinates(t *testing.T) {
	reader := &fakeStudyReader{
		experiment: baseStudyExperiment(),
		workUnits:  []*essmsgpb.WorkUnit{withWorkUnitTrialID(testWorkUnit(1, essmsgpb.WorkUnitStatus_RUNNING, nil), "trial-provider-1")},
	}
	fp := "fp-v1"
	connectWithMetrics := func() (ClickHouseConn, error) {
		return newObjectiveQueryRecorder([][]any{{int64(1), 0.88, int64(5), testCreateTime.AsTime()}}, nil).conn, nil
	}
	connector := &countingConnector{results: []func() (ClickHouseConn, error){connectWithMetrics, connectWithMetrics}}
	provider := NewDynamicProvider(func(context.Context) (string, Connector, error) {
		return fp, connector.connect, nil
	}, WithStudyReader(reader), WithRetryInterval(0), WithCloseGracePeriod(0))
	t.Cleanup(func() { _ = provider.Close() })
	chart := &dpb.Chart{Name: "experiments/1001/charts/study", Xid: 1001, Plots: []*dpb.PlotSpec{parallelCoordinatesPlot}}
	want := &dpb.ChartData{
		Name: "experiments/1001/charts/study",
		Xid:  1001,
		PlotsData: []*dpb.ChartData_PlotData{wantStudyPlotData(0.88, 0.88,
			withTrajectoryTrialID(testTrajectoryWithValues(1, dpb.ParallelCoordinatesData_RunTrajectory_RUNNING, nil, nil, nil, proto.Float64(0.88)), "trial-provider-1"),
		)},
	}

	firstEngine, err := provider.Engine(context.Background())
	if err != nil {
		t.Fatalf("Engine() initial error = %v", err)
	}
	data, err := provider.FetchChartData(context.Background(), chart, nil)
	if err != nil {
		t.Fatalf("FetchChartData() error = %v", err)
	}
	if diff := cmp.Diff(want, data, protocmp.Transform()); diff != "" {
		t.Errorf("FetchChartData() mismatch (-want +got):\n%s", diff)
	}

	// Trigger a dynamic fingerprint rebuild and verify both Engine() and FetchChartData() keep StudyReader.
	fp = "fp-v2"
	if err := provider.Ping(context.Background()); err != nil {
		t.Fatalf("Ping() rebuild error = %v", err)
	}
	rebuiltEngine, err := provider.Engine(context.Background())
	if err != nil {
		t.Fatalf("Engine() rebuilt error = %v", err)
	}
	if rebuiltEngine == firstEngine {
		t.Fatal("Engine() after fingerprint change returned initial pointer, want rebuilt engine")
	}
	rebuiltData, err := rebuiltEngine.FetchChartData(context.Background(), chart, nil)
	if err != nil {
		t.Fatalf("rebuilt Engine().FetchChartData() error = %v", err)
	}
	if diff := cmp.Diff(want, rebuiltData, protocmp.Transform()); diff != "" {
		t.Errorf("rebuilt Engine().FetchChartData() mismatch (-want +got):\n%s", diff)
	}
}

func TestProviderFetchChartDataWrapsParallelCoordinatesErrors(t *testing.T) {
	provider := NewProvider((&countingConnector{results: []func() (ClickHouseConn, error){succeeds}}).connect, WithStudyReader(&fakeStudyReader{}))
	chart := &dpb.Chart{Name: "experiments/1001/charts/study", Xid: 1001, Plots: []*dpb.PlotSpec{parallelCoordinatesPlot}}

	_, err := provider.FetchChartData(context.Background(), chart, nil)
	if status.Code(err) != codes.NotFound {
		t.Errorf("FetchChartData() code = %v, want %v (err: %v)", status.Code(err), codes.NotFound, err)
	}
	if !strings.Contains(err.Error(), `failed to fetch parallel coordinates for plot "study"`) {
		t.Errorf("FetchChartData() err = %q, want outer plot wrapper context", err)
	}
}

func TestWithStudyReaderOnNilEngine(t *testing.T) {
	var engine *DataEngine
	if got := engine.withStudyReader(&fakeStudyReader{}); got != nil {
		t.Errorf("withStudyReader() on a nil engine = %v, want nil", got)
	}
	nonNil := &DataEngine{}
	if got := nonNil.withStudyReader(nil); got != nonNil {
		t.Errorf("withStudyReader(nil) = %p, want original pointer %p", got, nonNil)
	}
}
