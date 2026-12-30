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

package workunit

import (
	"context"
	"fmt"
	"time"

	"cloud.google.com/go/spanner"
	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/logging"
	ls "xmanager_cloud/internal/query_generator/liststatement"
	"xmanager_cloud/internal/storage/spanner/data"
	"xmanager_cloud/internal/storage/spanner/schema/workunitschema"
	"xmanager_cloud/internal/storage/spanner/spannerdb"
	"xmanager_cloud/internal/storage/spanner/utils"
	"xmanager_cloud/internal/validator"
)

// ListWorkUnits returns a paginated list of WorkUnit protos based on the provided filter and order.
func (r *Repository) ListWorkUnits(ctx context.Context, parent string, pageSize int32, pageToken, filter, orderBy string, staleness time.Duration) ([]*essmsgpb.WorkUnit, string, error) {
	ctx = logging.WithExperimentName(ctx, parent)
	logging.Info(ctx, "Fetch work units", "parent", parent, "pageSize", pageSize, "pageToken", pageToken, "filter", filter, "orderBy", orderBy, "staleness", staleness)

	// 1. Ensure the results are filtered to a single XID.
	xid, err := validator.ValidateExperimentName(parent)
	if err != nil {
		return nil, "", fmt.Errorf("failed to validate experiment name: %w", err)
	}
	bitReversedXid := spannerutils.ReverseBits(xid)
	if filter == "" {
		filter = fmt.Sprintf("bit_reversed_xid = %d", bitReversedXid)
	} else {
		filter = fmt.Sprintf("bit_reversed_xid = %d AND (%s)", bitReversedXid, filter)
	}

	querier := r.client.Single().WithTimestampBound(spanner.ExactStaleness(staleness))
	workUnits, nextPageToken, err := spannerdb.List(ctx, querier, "WorkUnit", pageToken, ls.ListParams{
		PageSize:              pageSize,
		Filter:                filter,
		OrderBy:               orderBy,
		QueryGen:              r.workUnitsQueryGen,
		DefaultSelectFields:   workunitschema.WorkUnitSelectFields,
		DefaultFullTextFields: workunitschema.WorkUnitFullTextFields,
		ValidOrderByFields:    workunitschema.WorkUnitOrderByFields,
	}, spannerdata.WorkUnitRowToProto, ExtractWorkUnitCursor)
	if err != nil {
		return nil, "", err
	}

	logging.Info(ctx, "Fetched work units", "count", len(workUnits), "nextPageToken", nextPageToken)
	return workUnits, nextPageToken, nil
}

// ExtractWorkUnitCursor extracts pagination cursor values from a WorkUnit proto.
func ExtractWorkUnitCursor(wu *essmsgpb.WorkUnit) (map[string]any, error) {
	xid, wid, err := validator.ValidateWorkUnitName(wu.GetName())
	if err != nil {
		return nil, fmt.Errorf("failed to validate work unit name %q: %w", wu.GetName(), err)
	}

	execution := wu.GetCurrentWorkUnitExecution()
	cursor := map[string]any{
		"xid":              xid,
		"bit_reversed_xid": spannerutils.ReverseBits(xid),
		"work_unit_id":     wid,
		"state":            execution.GetStatus().GetState().String(),
		// Nil until the execution completes; matches the NULL column for cursor comparisons.
		"execution_completed": nil,
	}

	if wu.CreateTime != nil {
		cursor["created"] = wu.CreateTime.AsTime()
	}
	if wu.UpdateTime != nil {
		cursor["updated"] = wu.UpdateTime.AsTime()
	}
	if completeTime := execution.GetCompleteTime(); completeTime != nil {
		cursor["execution_completed"] = completeTime.AsTime()
	}

	return cursor, nil
}
