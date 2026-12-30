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

package experiment

import (
	"context"
	"fmt"
	"time"

	"cloud.google.com/go/spanner"
	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/logging"
	ls "xmanager_cloud/internal/query_generator/liststatement"
	"xmanager_cloud/internal/storage/spanner/data"
	"xmanager_cloud/internal/storage/spanner/schema/experimentschema"
	"xmanager_cloud/internal/storage/spanner/spannerdb"
	"xmanager_cloud/internal/storage/spanner/utils"
	"xmanager_cloud/internal/validator"
)

// ListExperiments returns a paginated list of Experiment protos based on the provided filter and order.
func (r *Repository) ListExperiments(ctx context.Context, pageSize int32, pageToken, filter, orderBy string, staleness time.Duration) ([]*essmsgpb.Experiment, string, error) {
	logging.Info(ctx, "List experiments", "pageSize", pageSize, "pageToken", pageToken, "filter", filter, "orderBy", orderBy, "staleness", staleness)

	querier := r.client.Single().WithTimestampBound(spanner.ExactStaleness(staleness))
	experiments, nextPageToken, err := spannerdb.List(ctx, querier, "Experiment", pageToken, ls.ListParams{
		PageSize:              pageSize,
		Filter:                filter,
		OrderBy:               orderBy,
		QueryGen:              r.experimentsQueryGen,
		DefaultSelectFields:   experimentschema.ExperimentsSelectFields,
		DefaultFullTextFields: experimentschema.ExperimentsFullTextFields,
		ValidOrderByFields:    experimentschema.ExperimentsOrderByFields,
	}, spannerdata.ExperimentRowToProto, ExtractExperimentCursor)
	if err != nil {
		return nil, "", err
	}

	logging.Info(ctx, "Listed experiments", "count", len(experiments), "nextPageToken", nextPageToken)
	return experiments, nextPageToken, nil
}

// ExtractExperimentCursor extracts pagination cursor values from an Experiment proto.
func ExtractExperimentCursor(exp *essmsgpb.Experiment) (map[string]any, error) {
	xid, err := validator.ValidateExperimentName(exp.GetName())
	if err != nil {
		return nil, fmt.Errorf("failed to validate experiment name %q: %w", exp.GetName(), err)
	}

	cursor := map[string]any{
		"xid":              xid,
		"bit_reversed_xid": spannerutils.ReverseBits(xid),
		"completed":        nil,
	}

	if exp.CreateTime != nil {
		cursor["created"] = exp.CreateTime.AsTime()
	}
	if exp.UpdateTime != nil {
		cursor["updated"] = exp.UpdateTime.AsTime()
	}
	if exp.CompleteTime != nil {
		cursor["completed"] = exp.CompleteTime.AsTime()
	}

	return cursor, nil
}
