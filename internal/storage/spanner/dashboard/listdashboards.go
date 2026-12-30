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

package dashboard

import (
	"context"
	"fmt"
	"time"

	"cloud.google.com/go/spanner"

	dpb "xmanager_cloud/api/protos/dashboard"
	"xmanager_cloud/internal/logging"
	ls "xmanager_cloud/internal/query_generator/liststatement"
	storagedata "xmanager_cloud/internal/storage/data"
	"xmanager_cloud/internal/storage/spanner/dashboard/data"
	"xmanager_cloud/internal/storage/spanner/schema/dashboardschema"
	"xmanager_cloud/internal/storage/spanner/spannerdb"
)

// hydrateChartIDs fills in the chart IDs of the given dashboards from their DashboardCharts rows
// and returns them.
//
// The Dashboards row carries no chart references, so a listing that skips this step reports every
// dashboard as empty. The whole page is read in one pass over the child table rather than one read
// per dashboard, which keeps the cost of a listing independent of the page size.
func hydrateChartIDs(ctx context.Context, txn *spanner.ReadOnlyTransaction, dashboards []*dpb.Dashboard) ([]*dpb.Dashboard, error) {
	byID, dashIDs, err := storagedata.IndexDashboardsByID(dashboards)
	if err != nil {
		return nil, err
	}
	if len(dashIDs) == 0 {
		return dashboards, nil
	}

	keys := make([]spanner.KeySet, 0, len(dashIDs))
	for _, dashID := range dashIDs {
		keys = append(keys, spanner.Key{dashID}.AsPrefix())
	}

	iter := txn.Read(ctx, dashboardschema.DashboardChartsTableName, spanner.KeySets(keys...), []string{"DashboardId", "ChartId"})
	defer iter.Stop()

	linked := make(map[string][]string, len(byID))
	if err := iter.Do(func(row *spanner.Row) error {
		var dashID, chartID string
		if err := row.Columns(&dashID, &chartID); err != nil {
			return fmt.Errorf("failed to decode dashboard chart link: %w", err)
		}
		linked[dashID] = append(linked[dashID], chartID)
		return nil
	}); err != nil {
		return nil, err
	}

	storagedata.AssignDashboardChartIDs(byID, linked)
	return dashboards, nil
}

// ListDashboards returns a paginated list of Dashboard protos matching the given filter and ordering.
func (r *Repository) ListDashboards(ctx context.Context, pageSize int32, pageToken, filter, orderBy string, staleness time.Duration) ([]*dpb.Dashboard, string, error) {
	logging.Info(ctx, "List dashboards", "pageSize", pageSize, "pageToken", pageToken, "filter", filter, "orderBy", orderBy, "staleness", staleness)

	// 1. Open a multi-use transaction because the chart links live in a second table and have to be
	// read at the same snapshot as the dashboards themselves.
	txn := r.client.ReadOnlyTransaction()
	if staleness > 0 {
		txn = txn.WithTimestampBound(spanner.ExactStaleness(staleness))
	}
	defer txn.Close()

	// 2. Execute the paginated list query on Spanner.
	dashboards, nextPageToken, err := spannerdb.List(ctx, txn, "Dashboard", pageToken, ls.ListParams{
		PageSize:              pageSize,
		Filter:                filter,
		OrderBy:               orderBy,
		QueryGen:              r.dashboardsQueryGen,
		DefaultSelectFields:   dashboardschema.DashboardsSelectFields,
		DefaultFullTextFields: nil,
		ValidOrderByFields:    dashboardschema.DashboardsOrderByFields,
	}, func(row *spanner.Row) (*dpb.Dashboard, error) {
		return data.DashboardRowToProto(row, nil)
	}, storagedata.ExtractDashboardCursor)
	if err != nil {
		return nil, "", err
	}

	// 3. Resolve the chart links, after pagination so that the trimmed overflow row is not read.
	dashboards, err = hydrateChartIDs(ctx, txn, dashboards)
	if err != nil {
		logging.Error(ctx, "Failed to read dashboard chart links", "error", err)
		return nil, "", fmt.Errorf("failed to read dashboard chart links: %w", err)
	}

	logging.Info(ctx, "Listed dashboards", "count", len(dashboards), "nextPageToken", nextPageToken)
	return dashboards, nextPageToken, nil
}
