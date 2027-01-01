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

package artifact

import (
	"context"
	"fmt"
	"time"

	"cloud.google.com/go/spanner"
	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/logging"
	ls "xmanager_cloud/internal/query_generator/liststatement"
	"xmanager_cloud/internal/storage/spanner/data"
	"xmanager_cloud/internal/storage/spanner/schema/artifactschema"
	"xmanager_cloud/internal/storage/spanner/spannerdb"
	"xmanager_cloud/internal/storage/spanner/utils"
	"xmanager_cloud/internal/validator"
)

// ListArtifacts returns a paginated list of Artifact protos based on the provided filter and order.
func (r *Repository) ListArtifacts(ctx context.Context, parent string, pageSize int32, pageToken, filter, orderBy string, staleness time.Duration) ([]*essmsgpb.Artifact, string, error) {
	logging.Info(ctx, "List artifacts", "pageSize", pageSize, "pageToken", pageToken, "filter", filter, "orderBy", orderBy, "staleness", staleness)

	baseFilter, ctx, err := buildParentFilter(ctx, parent)
	if err != nil {
		return nil, "", err
	}

	querier := r.client.Single().WithTimestampBound(spanner.ExactStaleness(staleness))
	artifacts, nextPageToken, err := spannerdb.List(ctx, querier, "Artifact", pageToken, ls.ListParams{
		PageSize:              pageSize,
		Filter:                filter,
		BaseFilter:            baseFilter,
		OrderBy:               orderBy,
		QueryGen:              r.artifactsQueryGen,
		DefaultSelectFields:   artifactschema.ArtifactsSelectFields,
		DefaultFullTextFields: artifactschema.ArtifactsFullTextFields,
		ValidOrderByFields:    artifactschema.ArtifactsOrderByFields,
	}, spannerdata.ArtifactRowToProto, ExtractArtifactCursor)
	if err != nil {
		return nil, "", err
	}

	logging.Info(ctx, "Listed artifacts", "count", len(artifacts), "nextPageToken", nextPageToken)
	return artifacts, nextPageToken, nil
}

// ExtractArtifactCursor extracts pagination cursor values from an Artifact proto.
func ExtractArtifactCursor(artifact *essmsgpb.Artifact) (map[string]any, error) {
	aid, err := validator.ValidateArtifactName(artifact.GetName())
	if err != nil {
		return nil, fmt.Errorf("failed to validate artifact name %q: %w", artifact.GetName(), err)
	}

	xid, wid, err := validator.ValidateArtifactParent(artifact.GetParent())
	if err != nil {
		return nil, fmt.Errorf("failed to validate artifact parent %q: %w", artifact.GetParent(), err)
	}

	cursor := map[string]any{
		"xid":              xid,
		"bit_reversed_xid": spannerutils.ReverseBits(xid),
		"work_unit_id":     nil,
		"artifact_id":      aid,
	}
	if wid != 0 {
		cursor["work_unit_id"] = wid
	}

	if artifact.CreateTime != nil {
		cursor["created"] = artifact.CreateTime.AsTime()
	}
	if artifact.UpdateTime != nil {
		cursor["updated"] = artifact.UpdateTime.AsTime()
	}
	var displayName string
	if artifact.GetUrl() != nil {
		displayName = artifact.GetUrl().GetDisplayName()
	}
	cursor["display_name"] = displayName

	var priority int64
	if artifact.GetPriority() != 0 {
		priority = int64(artifact.GetPriority())
	} else if artifact.GetUrl() != nil {
		priority = int64(artifact.GetUrl().GetPriority())
	}
	cursor["priority"] = priority

	return cursor, nil
}

// buildParentFilter returns only the trusted parent scope, to be passed
// as ListParams.BaseFilter; it no longer splices the user filter.
func buildParentFilter(ctx context.Context, parent string) (string, context.Context, error) {
	if parent == "" {
		return "", ctx, nil
	}
	xid, wid, err := validator.ValidateArtifactParent(parent)
	if err != nil {
		return "", ctx, fmt.Errorf("failed to validate artifact parent name: %w", err)
	}
	ctx = logging.WithArtifactParent(ctx, parent)

	bitReversedXid := spannerutils.ReverseBits(xid)
	parentFilter := fmt.Sprintf("bit_reversed_xid = %d", bitReversedXid)
	if wid != 0 {
		parentFilter = fmt.Sprintf("%s AND work_unit_id = %d", parentFilter, wid)
	}
	return parentFilter, ctx, nil
}
