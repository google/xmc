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
	"errors"
	"fmt"
	"strconv"

	"golang.org/x/sync/errgroup"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/timestamppb"

	dpb "xmanager_cloud/api/protos/dashboard"
	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/validator"
	"xmanager_cloud/pkg/metricsquery"
)

// WorkUnitReader verifies work units exist for unsaved multi-work-unit plot queries.
type WorkUnitReader interface {
	FetchWorkUnit(ctx context.Context, xid, wid int64) (*essmsgpb.WorkUnit, error)
}

const defaultTargetPoints = 1000

// calculateBucketSize determines the step bucket width for dynamic downsampling.
func calculateBucketSize(ranges []*dpb.DataSpec_DataRange, targetPoints int32) int64 {
	if targetPoints <= 0 {
		targetPoints = defaultTargetPoints
	}
	for _, r := range ranges {
		if r == nil {
			continue
		}
		startStep := int64(0)
		isValidStart := false
		if r.GetStart() == nil {
			isValidStart = true
		} else if s, ok := r.GetStart().(*dpb.DataSpec_DataRange_StartStep); ok {
			startStep = s.StartStep
			isValidStart = true
		}
		if e, ok := r.GetEnd().(*dpb.DataSpec_DataRange_EndStep); ok {
			if isValidStart && e.EndStep > startStep {
				span := e.EndStep - startStep
				bucket := span / int64(targetPoints)
				if bucket > 1 {
					return bucket
				}
			}
		}
	}
	return 1
}

// fetchSeriesData queries and aggregates time-series points for scatter plots.
func (e *DataEngine) fetchSeriesData(ctx context.Context, xid int64, wid int64, plot *dpb.PlotSpec, widthPixels int32) ([]*dpb.ChartData_PlotData, error) {
	if plot == nil || plot.GetData() == nil {
		return nil, fmt.Errorf("plot or data spec cannot be nil")
	}

	bucketSize := calculateBucketSize(plot.GetData().GetRanges(), widthPixels)
	points, err := e.querier.QuerySeries(ctx, metricFilter(xid, wid, plot.GetData()), bucketSize)
	if err != nil {
		return nil, err
	}
	if bucketSize > 1 {
		points = collapseSeriesBuckets(points)
	}
	return scatterPlots(plot.GetPlotId(), points), nil
}

// collapseSeriesBuckets merges adjacent bucketed points sharing (metric, work unit, step) across
// executions, jobs, and replicas into one work-unit-level bucket point.
func collapseSeriesBuckets(points []metricsquery.MetricPoint) []metricsquery.MetricPoint {
	if len(points) == 0 {
		return nil
	}
	collapsed := make([]metricsquery.MetricPoint, 0, len(points))
	start := 0
	for i := 1; i <= len(points); i++ {
		if i < len(points) && sameSeriesStep(points[start], points[i]) {
			continue
		}
		collapsed = append(collapsed, mergeBucketPoints(points[start:i]))
		start = i
	}
	return collapsed
}

func sameSeriesStep(a, b metricsquery.MetricPoint) bool {
	return a.XID == b.XID && a.MetricName == b.MetricName && a.WorkUnitID == b.WorkUnitID && a.Step == b.Step
}

func mergeBucketPoints(bucket []metricsquery.MetricPoint) metricsquery.MetricPoint {
	merged := metricsquery.MetricPoint{
		XID:        bucket[0].XID,
		WorkUnitID: bucket[0].WorkUnitID,
		MetricName: bucket[0].MetricName,
		Step:       bucket[0].Step,
		Timestamp:  bucket[0].Timestamp,
		Avg:        bucket[0].Avg,
		Min:        bucket[0].Min,
		Max:        bucket[0].Max,
		Count:      max(bucket[0].Count, 1),
	}
	if len(bucket) == 1 {
		return merged
	}
	weightedSum := merged.Avg * float64(merged.Count)
	for _, p := range bucket[1:] {
		weight := max(p.Count, 1)
		weightedSum += p.Avg * float64(weight)
		merged.Count += weight
		merged.Min = min(merged.Min, p.Min)
		merged.Max = max(merged.Max, p.Max)
		if p.Timestamp.After(merged.Timestamp) {
			merged.Timestamp = p.Timestamp
		}
	}
	merged.Avg = weightedSum / float64(merged.Count)
	return merged
}

// scatterPlots groups ordered points into one scatter series per (metric, work unit), keeping the
// order in which each series first appears.
func scatterPlots(plotID string, points []metricsquery.MetricPoint) []*dpb.ChartData_PlotData {
	type seriesKey struct {
		metricName string
		workUnitID int64
	}
	seriesMap := make(map[seriesKey]*dpb.ChartData_SeriesData)
	var plotsData []*dpb.ChartData_PlotData
	for _, p := range points {
		key := seriesKey{metricName: p.MetricName, workUnitID: p.WorkUnitID}
		sd, exists := seriesMap[key]
		if !exists {
			sd = &dpb.ChartData_SeriesData{
				MetricName: p.MetricName,
				WorkUnitId: strconv.FormatInt(p.WorkUnitID, 10),
				Xid:        p.XID,
				Points:     make([]*dpb.ChartData_SeriesPoint, 0),
			}
			seriesMap[key] = sd
			plotsData = append(plotsData, &dpb.ChartData_PlotData{
				PlotId:  plotID,
				Type:    dpb.PlotType_SCATTER,
				Content: &dpb.ChartData_PlotData_ScatterSeries{ScatterSeries: sd},
			})
		}
		sd.Points = append(sd.Points, &dpb.ChartData_SeriesPoint{
			Step:      p.Step,
			Timestamp: timestamppb.New(p.Timestamp),
			AvgValue:  p.Avg,
			MinValue:  p.Min,
			MaxValue:  p.Max,
		})
	}
	return plotsData
}

// QueryChartData evaluates an unsaved SCATTER plot across the requested work units of one
// experiment and returns one SeriesData entry per work unit in request order.
func (e *DataEngine) QueryChartData(ctx context.Context, req *dpb.QueryChartDataRequest) (*dpb.ChartData, error) {
	if e.activeQuerier() == nil {
		return nil, status.Error(codes.FailedPrecondition, "data engine is not initialized")
	}
	if e.workUnits == nil {
		return nil, status.Error(codes.FailedPrecondition, "work unit reader is not configured")
	}
	parsed, err := validator.ValidateQueryChartDataRequest(req)
	if err != nil {
		return nil, status.Errorf(codes.InvalidArgument, "invalid query chart data request: %v", err)
	}
	if err := e.verifyWorkUnitsExist(ctx, parsed); err != nil {
		return nil, err
	}
	seriesByWID, err := e.activeQuerier().QueryWorkUnitStepSeries(ctx, parsed.XID, parsed.MetricName, parsed.WIDs)
	if err != nil {
		return nil, SanitizeQueryError(ctx, err, "failed to query chart data")
	}
	return buildWorkUnitChartData(parsed, req.GetPlot().GetPlotId(), seriesByWID), nil
}

func (e *DataEngine) verifyWorkUnitsExist(ctx context.Context, parsed validator.ParsedQueryChartData) error {
	errs := make([]error, len(parsed.WIDs))
	g, groupCtx := errgroup.WithContext(ctx)
	g.SetLimit(maxConcurrentPlots)
	for i, wid := range parsed.WIDs {
		name := parsed.WorkUnitNames[i]
		g.Go(func() error {
			if _, err := e.workUnits.FetchWorkUnit(groupCtx, parsed.XID, wid); err != nil {
				if status.Code(err) == codes.NotFound || errors.Is(err, grpcerr.ErrNotFound) {
					errs[i] = status.Errorf(codes.NotFound, "work unit %q not found", name)
					return nil
				}
				errs[i] = SanitizeQueryError(groupCtx, err, "failed to verify work unit")
			}
			return nil
		})
	}
	_ = g.Wait()
	for _, err := range errs {
		if err != nil {
			return err
		}
	}
	return nil
}

func buildWorkUnitChartData(parsed validator.ParsedQueryChartData, plotID string, seriesByWID map[int64]metricsquery.WorkUnitStepSeries) *dpb.ChartData {
	plotsData := make([]*dpb.ChartData_PlotData, 0, len(parsed.WIDs))
	for _, wid := range parsed.WIDs {
		s := seriesByWID[wid]
		points := make([]*dpb.ChartData_SeriesPoint, 0, len(s.Points))
		for _, p := range s.Points {
			points = append(points, &dpb.ChartData_SeriesPoint{
				Step: p.Step, Timestamp: timestamppb.New(p.Timestamp),
				AvgValue: p.Value, MinValue: p.Min, MaxValue: p.Max,
			})
		}
		plotsData = append(plotsData, &dpb.ChartData_PlotData{
			PlotId: plotID, Type: dpb.PlotType_SCATTER,
			Content: &dpb.ChartData_PlotData_ScatterSeries{ScatterSeries: &dpb.ChartData_SeriesData{
				MetricName: parsed.MetricName, WorkUnitId: strconv.FormatInt(wid, 10),
				Xid: parsed.XID, Points: points, Downsampled: s.Downsampled, MixedExecutions: s.MixedExecutions,
			}},
		})
	}
	return &dpb.ChartData{Xid: parsed.XID, Wid: 0, PlotsData: plotsData}
}

// SanitizeQueryError logs raw backend failures and converts err into a safe gRPC status error.
// Safe domain errors keep their message; all other errors return msg with their gRPC or context
// status code preserved so SQL, table names, and host addresses are never exposed.
func SanitizeQueryError(ctx context.Context, err error, msg string) error {
	if errors.Is(err, context.DeadlineExceeded) {
		logging.Error(ctx, msg, "error", err)
		return status.Error(codes.DeadlineExceeded, msg)
	}
	if errors.Is(err, context.Canceled) {
		logging.Error(ctx, msg, "error", err)
		return status.Error(codes.Canceled, msg)
	}
	if st, ok := status.FromError(err); ok && st.Code() != codes.Unknown {
		switch st.Code() {
		case codes.NotFound, codes.InvalidArgument, codes.Unimplemented, codes.FailedPrecondition:
			return status.Error(st.Code(), st.Message())
		default:
			logging.Error(ctx, msg, "code", st.Code().String(), "error", err)
			return status.Error(st.Code(), msg)
		}
	}
	logging.Error(ctx, msg, "error", err)
	return status.Error(codes.Internal, msg)
}
