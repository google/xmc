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

// ListCharts returns a paginated list of Chart protos based on parent, filter, order, and cursor token.
func (r *Repository) ListCharts(ctx context.Context, parent string, pageSize int32, pageToken, filter, orderBy string, staleness time.Duration) ([]*dpb.Chart, string, error) {
	logging.Info(ctx, "List charts", "parent", parent, "pageSize", pageSize, "pageToken", pageToken, "filter", filter, "orderBy", orderBy)

	filter, err := storagedata.BuildListChartsFilter(parent, filter)
	if err != nil {
		return nil, "", err
	}

	txn := r.client.ReadOnlyTransaction().WithTimestampBound(spanner.ExactStaleness(staleness))
	defer txn.Close()

	// Paginate before hydrating so the over-fetched probe row never costs a plot lookup.
	page, nextPageToken, err := spannerdb.List(ctx, txn, "chart", pageToken, ls.ListParams{
		PageSize:            pageSize,
		Filter:              filter,
		OrderBy:             orderBy,
		QueryGen:            r.chartsQueryGen,
		DefaultSelectFields: dashboardschema.ChartsSelectFields,
		ValidOrderByFields:  dashboardschema.ChartsOrderByFields,
	}, func(row *spanner.Row) (*dpb.Chart, error) {
		return data.ChartRowToProto(row, nil)
	}, storagedata.ExtractChartCursor)
	if err != nil {
		return nil, "", err
	}
	if err := r.hydrateChartPlots(ctx, txn, page); err != nil {
		return nil, "", fmt.Errorf("failed to hydrate chart plots: %w", err)
	}
	return page, nextPageToken, nil
}
