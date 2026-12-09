// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// Package dashboard contains the concrete PostgreSQL repository implementation for dashboards and charts.
package dashboard

import (
	"context"
	"fmt"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	fmpb "google.golang.org/protobuf/types/known/fieldmaskpb"
	timestamppb "google.golang.org/protobuf/types/known/timestamppb"
	dpb "xmanager_cloud/api/protos/dashboard"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/query_generator/liststatement"
	"xmanager_cloud/internal/query_generator/querytools"
	"xmanager_cloud/internal/safesql"
	"xmanager_cloud/internal/storage"
	storagedata "xmanager_cloud/internal/storage/data"
	postgresdata "xmanager_cloud/internal/storage/postgres/data"
	"xmanager_cloud/internal/storage/postgres/pgdb"
	"xmanager_cloud/internal/storage/postgres/schema/dashboardschema"
	"xmanager_cloud/internal/validator"
)

const (
	dashboardEntityName = "dashboard"
	chartEntityName     = "chart"
)

var (
	_ storage.DashboardStore = (*Repository)(nil)

	insertDashboardSQL             = safesql.New("INSERT INTO Dashboards (DashboardId, Title, Description, Owner, ChartLayout, CreatedAt, UpdatedAt) VALUES (@dashboardid, @title, @description, @owner, @chartlayout, @createdat, @updatedat) ON CONFLICT (DashboardId) DO UPDATE SET Title = EXCLUDED.Title, Description = EXCLUDED.Description, Owner = EXCLUDED.Owner, ChartLayout = EXCLUDED.ChartLayout, CreatedAt = EXCLUDED.CreatedAt, UpdatedAt = EXCLUDED.UpdatedAt")
	insertDashboardChartSQL        = safesql.New("INSERT INTO DashboardCharts (DashboardId, DashboardChartId, ChartId, GridPosition, CreatedAt) VALUES (@dashboardid, @dashboardchartid, @chartid, @gridposition, @createdat) ON CONFLICT (DashboardId, DashboardChartId) DO UPDATE SET ChartId = EXCLUDED.ChartId, GridPosition = EXCLUDED.GridPosition, CreatedAt = EXCLUDED.CreatedAt")
	selectDashboardSQL             = safesql.New("SELECT d.DashboardId, d.Title, d.Description, d.Owner, d.ChartLayout, d.CreatedAt, d.UpdatedAt, ARRAY(SELECT dc.ChartId FROM DashboardCharts dc WHERE dc.DashboardId = d.DashboardId ORDER BY dc.DashboardChartId ASC) AS chartids FROM Dashboards d WHERE d.DashboardId = $1")
	lockDashboardSQL               = safesql.New("SELECT d.DashboardId, d.Title, d.Description, d.Owner, d.ChartLayout, d.CreatedAt, d.UpdatedAt FROM Dashboards d WHERE d.DashboardId = $1 FOR NO KEY UPDATE")
	selectDashboardChartIDsSQL     = safesql.New("SELECT dc.ChartId FROM DashboardCharts dc WHERE dc.DashboardId = $1 ORDER BY dc.DashboardChartId ASC")
	updateDashboardSQL             = safesql.New("UPDATE Dashboards SET Title = @title, Description = @description, ChartLayout = @chartlayout, UpdatedAt = @updatedat WHERE DashboardId = @dashboardid")
	deleteDashboardChartsByDashSQL = safesql.New("DELETE FROM DashboardCharts WHERE DashboardId = $1")
	deleteDashboardSQL             = safesql.New("DELETE FROM Dashboards WHERE DashboardId = $1")

	// insertChartSQL is a strict insert: a duplicate ChartId fails with a unique violation, which
	// TranslateError maps to ErrAlreadyExists, instead of overwriting the existing chart.
	insertChartSQL                  = safesql.New("INSERT INTO Charts (ChartId, Title, Description, Xid, Wid, PlotLayout, Owner, CreatedAt, UpdatedAt) VALUES (@chartid, @title, @description, @xid, @wid, @plotlayout, @owner, @createdat, @updatedat)")
	insertChartPlotSQL              = safesql.New("INSERT INTO ChartPlots (ChartId, PlotId, Title, PlotType, PlotSpec) VALUES (@chartid, @plotid, @title, @plottype, @plotspec) ON CONFLICT (ChartId, PlotId) DO UPDATE SET Title = EXCLUDED.Title, PlotType = EXCLUDED.PlotType, PlotSpec = EXCLUDED.PlotSpec")
	selectChartSQL                  = safesql.New("SELECT c.ChartId, c.Title, c.Description, c.Xid, c.Wid, c.PlotLayout, c.Owner, c.CreatedAt, c.UpdatedAt, ARRAY(SELECT cp.PlotSpec FROM ChartPlots cp WHERE cp.ChartId = c.ChartId ORDER BY cp.PlotId ASC) AS plotspecs FROM Charts c WHERE c.ChartId = $1")
	lockChartForNoKeyUpdateSQL      = safesql.New("SELECT c.ChartId, c.Title, c.Description, c.Xid, c.Wid, c.PlotLayout, c.Owner, c.CreatedAt, c.UpdatedAt FROM Charts c WHERE c.ChartId = $1 FOR NO KEY UPDATE")
	selectChartPlotSpecsSQL         = safesql.New("SELECT cp.PlotSpec FROM ChartPlots cp WHERE cp.ChartId = $1 ORDER BY cp.PlotId ASC")
	updateChartSQL                  = safesql.New("UPDATE Charts SET Title = @title, Description = @description, Wid = @wid, PlotLayout = @plotlayout, UpdatedAt = @updatedat WHERE ChartId = @chartid")
	deleteChartPlotsSQL             = safesql.New("DELETE FROM ChartPlots WHERE ChartId = $1")
	lockChartForUpdateSQL           = safesql.New("SELECT ChartId FROM Charts WHERE ChartId = $1 FOR UPDATE")
	deleteArtifactChartsByChartSQL  = safesql.New("DELETE FROM ArtifactCharts WHERE ChartId = $1")
	deleteDashboardChartsByChartSQL = safesql.New("DELETE FROM DashboardCharts WHERE ChartId = $1")
	deleteChartSQL                  = safesql.New("DELETE FROM Charts WHERE ChartId = $1")
)

// Repository manages persistence for dashboard and chart entities in PostgreSQL.
type Repository struct {
	pool               *pgxpool.Pool
	db                 pgdb.DBTX
	dashboardsQueryGen querytools.QueryGenerator
	chartsQueryGen     querytools.QueryGenerator
}

// NewRepository creates a new PostgreSQL Dashboard repository instance bound to pool.
func NewRepository(pool *pgxpool.Pool) *Repository {
	dashGen, err := querytools.NewQueryGenerator(dashboardschema.DashboardTables, nil, nil, nil, querytools.DeduplicateSelects(true))
	if err != nil {
		logging.Error(context.Background(), "Failed to initialize dashboard QueryGenerator", "error", err)
	}
	chartGen, err := querytools.NewQueryGenerator(dashboardschema.ChartTables, nil, nil, nil, querytools.DeduplicateSelects(true))
	if err != nil {
		logging.Error(context.Background(), "Failed to initialize chart QueryGenerator", "error", err)
	}
	return &Repository{pool: pool, db: pgdb.FromPool(pool), dashboardsQueryGen: dashGen, chartsQueryGen: chartGen}
}

// CreateDashboard creates a new dashboard and its associated charts in a single transaction.
func (r *Repository) CreateDashboard(ctx context.Context, dashboard *dpb.Dashboard, charts []*dpb.Chart) error {
	now := time.Now().UTC().Truncate(time.Microsecond)
	dashRow, dashChartRows, err := postgresdata.DashboardProtoToRow(dashboard, now)
	if err != nil {
		return err
	}
	preparedCharts := make([]preparedChart, 0, len(charts))
	for _, chart := range charts {
		chartRow, plotRows, err := postgresdata.ChartProtoToRow(chart, now)
		if err != nil {
			return err
		}
		preparedCharts = append(preparedCharts, preparedChart{row: chartRow, plotRows: plotRows})
	}
	return pgdb.RunInTx(ctx, r.pool, func(ctx context.Context, tx pgx.Tx) error {
		batch := &pgx.Batch{}
		for _, c := range preparedCharts {
			queueChartInsert(batch, c.row, c.plotRows)
		}
		chartStmts := batch.Len()
		queueDashboardInsert(batch, dashRow, dashChartRows)
		return execBatch(ctx, tx, batch, func(i int) string {
			if i < chartStmts {
				return chartEntityName
			}
			return dashboardEntityName
		})
	})
}

// GetDashboard retrieves a dashboard by its unique ID along with its layout and child chart IDs.
func (r *Repository) GetDashboard(ctx context.Context, dashboardID string) (*dpb.Dashboard, error) {
	if dashboardID == "" {
		return nil, fmt.Errorf("dashboardId must not be empty: %w", grpcerr.ErrInvalidArgument)
	}
	row, err := pgdb.QueryRow[postgresdata.DashboardRow](ctx, r.db, selectDashboardSQL.String(), dashboardEntityName, dashboardID)
	if err != nil {
		return nil, err
	}
	return postgresdata.DashboardRowToProto(row)
}

// ListDashboards retrieves a paginated and filtered list of dashboards.
func (r *Repository) ListDashboards(ctx context.Context, pageSize int32, pageToken, filter, orderBy string, _ time.Duration) ([]*dpb.Dashboard, string, error) {
	if pageSize <= 0 {
		return nil, "", fmt.Errorf("page_size must be positive: %w", grpcerr.ErrInvalidArgument)
	}
	return pgdb.List(ctx, r.db, dashboardEntityName, pageToken, liststatement.ListParams{
		PageSize:            pageSize,
		Filter:              filter,
		OrderBy:             orderBy,
		QueryGen:            r.dashboardsQueryGen,
		DefaultSelectFields: dashboardschema.DashboardsSelectFields,
		ValidOrderByFields:  dashboardschema.DashboardsOrderByFields,
	}, postgresdata.DashboardRowToProto, storagedata.ExtractDashboardCursor)
}

// UpdateDashboard updates a dashboard with the given update mask.
func (r *Repository) UpdateDashboard(ctx context.Context, dashboard *dpb.Dashboard, updateMask *fmpb.FieldMask) (*dpb.Dashboard, error) {
	if dashboard == nil || dashboard.GetName() == "" {
		return nil, fmt.Errorf("dashboard and name must not be empty: %w", grpcerr.ErrInvalidArgument)
	}
	dashID, err := validator.ValidateDashboardName(dashboard.GetName())
	if err != nil {
		return nil, fmt.Errorf("invalid dashboard name: %w", err)
	}
	var updatedDashboard *dpb.Dashboard
	err = pgdb.RunInTx(ctx, r.pool, func(ctx context.Context, tx pgx.Tx) error {
		updatedDashboard = nil
		existing, prevUpdatedAt, err := lockAndFetchDashboard(ctx, tx, dashID)
		if err != nil {
			return err
		}
		plan, err := storagedata.PrepareDashboardUpdate(existing, dashboard, updateMask)
		if err != nil {
			return err
		}
		updatedDashboard = plan.Merged
		if !plan.Changed {
			return nil
		}
		now := monotonicUpdateTime(prevUpdatedAt)
		updatedDashboard.UpdateTime = timestamppb.New(now)
		return applyDashboardUpdate(ctx, tx, updatedDashboard, plan.UpdateChartIDs, now)
	})
	return updatedDashboard, err
}

// DeleteDashboard deletes a dashboard by its unique ID.
func (r *Repository) DeleteDashboard(ctx context.Context, dashboardID string) error {
	if dashboardID == "" {
		return fmt.Errorf("dashboardId must not be empty: %w", grpcerr.ErrInvalidArgument)
	}
	if r.db == nil {
		return pgdb.WrapStatusError("postgres database handle must not be nil", grpcerr.ErrFailedPrecondition, nil)
	}
	tag, err := r.db.Exec(ctx, deleteDashboardSQL.String(), dashboardID)
	if err != nil {
		return pgdb.TranslateError(err, dashboardEntityName)
	}
	if tag.RowsAffected() == 0 {
		return pgdb.TranslateError(pgx.ErrNoRows, dashboardEntityName)
	}
	return nil
}

// CreateChart creates a new chart and its plot specifications in a single transaction. It never
// overwrites an existing chart: a duplicate chart ID returns ErrAlreadyExists and writes nothing.
func (r *Repository) CreateChart(ctx context.Context, chart *dpb.Chart) error {
	now := time.Now().UTC().Truncate(time.Microsecond)
	row, plotRows, err := postgresdata.ChartProtoToRow(chart, now)
	if err != nil {
		return err
	}
	return pgdb.RunInTx(ctx, r.pool, func(ctx context.Context, tx pgx.Tx) error {
		batch := &pgx.Batch{}
		queueChartInsert(batch, row, plotRows)
		return execEntityBatch(ctx, tx, batch, chartEntityName)
	})
}

// GetChart retrieves a chart by its unique ID along with its plot specifications.
func (r *Repository) GetChart(ctx context.Context, chartID string) (*dpb.Chart, error) {
	if chartID == "" {
		return nil, fmt.Errorf("chartId must not be empty: %w", grpcerr.ErrInvalidArgument)
	}
	row, err := pgdb.QueryRow[postgresdata.ChartRow](ctx, r.db, selectChartSQL.String(), chartEntityName, chartID)
	if err != nil {
		return nil, err
	}
	return postgresdata.ChartRowToProto(row)
}

// ListCharts retrieves a paginated and filtered list of charts.
func (r *Repository) ListCharts(ctx context.Context, parent string, pageSize int32, pageToken, filter, orderBy string, _ time.Duration) ([]*dpb.Chart, string, error) {
	if pageSize <= 0 {
		return nil, "", fmt.Errorf("page_size must be positive: %w", grpcerr.ErrInvalidArgument)
	}
	combinedFilter, err := storagedata.BuildListChartsFilter(parent, filter)
	if err != nil {
		return nil, "", err
	}
	return pgdb.List(ctx, r.db, chartEntityName, pageToken, liststatement.ListParams{
		PageSize:            pageSize,
		Filter:              combinedFilter,
		OrderBy:             orderBy,
		QueryGen:            r.chartsQueryGen,
		DefaultSelectFields: dashboardschema.ChartsSelectFields,
		ValidOrderByFields:  dashboardschema.ChartsOrderByFields,
	}, postgresdata.ChartRowToProto, storagedata.ExtractChartCursor)
}

// UpdateChart updates a chart with the given update mask.
func (r *Repository) UpdateChart(ctx context.Context, chart *dpb.Chart, updateMask *fmpb.FieldMask) (*dpb.Chart, error) {
	if chart == nil || chart.GetName() == "" {
		return nil, fmt.Errorf("chart and name must not be empty: %w", grpcerr.ErrInvalidArgument)
	}
	_, _, chartID, err := validator.ValidateChartName(chart.GetName())
	if err != nil {
		return nil, fmt.Errorf("invalid chart name %q: %w", chart.GetName(), err)
	}
	var updatedChart *dpb.Chart
	err = pgdb.RunInTx(ctx, r.pool, func(ctx context.Context, tx pgx.Tx) error {
		updatedChart = nil
		existing, prevUpdatedAt, err := lockAndFetchChart(ctx, tx, chartID)
		if err != nil {
			return err
		}
		merged, err := storagedata.MergeCharts(existing, chart, updateMask)
		if err != nil {
			return err
		}
		now := monotonicUpdateTime(prevUpdatedAt)
		merged.UpdateTime = timestamppb.New(now)
		if err := applyChartUpdate(ctx, tx, merged, now); err != nil {
			return err
		}
		updatedChart = merged
		return nil
	})
	return updatedChart, err
}

// DeleteChart deletes a chart and its referencing ArtifactCharts and DashboardCharts rows.
func (r *Repository) DeleteChart(ctx context.Context, chartID string) error {
	if chartID == "" {
		return fmt.Errorf("chartId must not be empty: %w", grpcerr.ErrInvalidArgument)
	}
	return pgdb.RunInTx(ctx, r.pool, func(ctx context.Context, tx pgx.Tx) error {
		if _, err := pgdb.QueryRow[postgresdata.ChartRow](ctx, tx, lockChartForUpdateSQL.String(), chartEntityName, chartID); err != nil {
			return err
		}
		batch := &pgx.Batch{}
		for _, sql := range []safesql.TrustedSQLString{deleteArtifactChartsByChartSQL, deleteDashboardChartsByChartSQL, deleteChartSQL} {
			batch.Queue(sql.String(), chartID)
		}
		return execEntityBatch(ctx, tx, batch, chartEntityName)
	})
}

type preparedChart struct {
	row      postgresdata.ChartRow
	plotRows []postgresdata.ChartPlotRow
}

func queueDashboardInsert(batch *pgx.Batch, row postgresdata.DashboardRow, chartRows []postgresdata.DashboardChartRow) {
	batch.Queue(insertDashboardSQL.String(), row.GetInsertArgs())
	queueChildRows(batch, insertDashboardChartSQL, chartRows)
}

func queueChartInsert(batch *pgx.Batch, row postgresdata.ChartRow, plotRows []postgresdata.ChartPlotRow) {
	batch.Queue(insertChartSQL.String(), row.GetInsertArgs())
	queueChildRows(batch, insertChartPlotSQL, plotRows)
}

func lockAndFetchDashboard(ctx context.Context, tx pgx.Tx, dashID string) (*dpb.Dashboard, time.Time, error) {
	row, dcRows, err := lockParentAndQueryChildren[postgresdata.DashboardRow, postgresdata.DashboardChartRow](
		ctx, tx, dashboardEntityName, dashID, lockDashboardSQL, selectDashboardChartIDsSQL,
	)
	if err != nil {
		return nil, time.Time{}, err
	}
	for _, dc := range dcRows {
		row.ChartIDs = append(row.ChartIDs, dc.ChartID)
	}
	dash, err := postgresdata.DashboardRowToProto(row)
	return dash, row.UpdatedAt, err
}

func applyDashboardUpdate(ctx context.Context, tx pgx.Tx, merged *dpb.Dashboard, updateChartIDs bool, now time.Time) error {
	row, chartRows, err := postgresdata.DashboardProtoToRow(merged, now)
	if err != nil {
		return err
	}
	batch := &pgx.Batch{}
	batch.Queue(updateDashboardSQL.String(), row.GetUpdateArgs())
	if updateChartIDs {
		batch.Queue(deleteDashboardChartsByDashSQL.String(), row.DashboardID)
		queueChildRows(batch, insertDashboardChartSQL, chartRows)
	}
	return execEntityBatch(ctx, tx, batch, dashboardEntityName)
}

func lockAndFetchChart(ctx context.Context, tx pgx.Tx, chartID string) (*dpb.Chart, time.Time, error) {
	row, plotRows, err := lockParentAndQueryChildren[postgresdata.ChartRow, postgresdata.ChartPlotRow](
		ctx, tx, chartEntityName, chartID, lockChartForNoKeyUpdateSQL, selectChartPlotSpecsSQL,
	)
	if err != nil {
		return nil, time.Time{}, err
	}
	for _, p := range plotRows {
		row.PlotSpecs = append(row.PlotSpecs, p.PlotSpec)
	}
	chart, err := postgresdata.ChartRowToProto(row)
	return chart, row.UpdatedAt, err
}

func applyChartUpdate(ctx context.Context, tx pgx.Tx, merged *dpb.Chart, now time.Time) error {
	row, plotRows, err := postgresdata.ChartProtoToRow(merged, now)
	if err != nil {
		return err
	}
	batch := &pgx.Batch{}
	batch.Queue(updateChartSQL.String(), row.GetUpdateArgs())
	batch.Queue(deleteChartPlotsSQL.String(), row.ChartID)
	queueChildRows(batch, insertChartPlotSQL, plotRows)
	return execEntityBatch(ctx, tx, batch, chartEntityName)
}

func queueChildRows[Row interface{ GetInsertArgs() pgx.StrictNamedArgs }](batch *pgx.Batch, sql safesql.TrustedSQLString, rows []Row) {
	for _, r := range rows {
		batch.Queue(sql.String(), r.GetInsertArgs())
	}
}

func execEntityBatch(ctx context.Context, tx pgx.Tx, batch *pgx.Batch, entity string) error {
	return execBatch(ctx, tx, batch, func(int) string { return entity })
}

func execBatch(ctx context.Context, tx pgx.Tx, batch *pgx.Batch, entityFor func(int) string) error {
	n := batch.Len()
	if n == 0 {
		return nil
	}
	br := tx.SendBatch(ctx, batch)
	defer func() { _ = br.Close() }()
	for i := range n {
		if _, err := br.Exec(); err != nil {
			return pgdb.TranslateError(err, entityFor(i))
		}
	}
	if err := br.Close(); err != nil {
		return pgdb.TranslateError(err, entityFor(n-1))
	}
	return nil
}

func lockParentAndQueryChildren[Parent, Child any](ctx context.Context, tx pgx.Tx, entity, id string, lockSQL, childSQL safesql.TrustedSQLString) (Parent, []Child, error) {
	var zero Parent
	parent, err := pgdb.QueryRow[Parent](ctx, tx, lockSQL.String(), entity, id)
	if err != nil {
		return zero, nil, err
	}
	children, err := pgdb.QueryRows[Child](ctx, tx, childSQL.String(), entity, id)
	return parent, children, err
}

func monotonicUpdateTime(prevUpdatedAt time.Time) time.Time {
	now := time.Now().UTC().Truncate(time.Microsecond)
	if !now.After(prevUpdatedAt) {
		return prevUpdatedAt.Add(time.Microsecond)
	}
	return now
}
