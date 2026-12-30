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

package xid

import (
	"context"
	"fmt"
	"strconv"
	"time"

	"cloud.google.com/go/spanner"
	"google.golang.org/protobuf/proto"
	spannerdata "xmanager_cloud/internal/storage/spanner/data"
	"xmanager_cloud/internal/storage/spanner/schema/xidschema"
	"xmanager_cloud/internal/storage/spanner/spannerdb"
	"xmanager_cloud/internal/storage/spanner/utils"

	"xmanager_cloud/internal/query_generator/liststatement"

	fpb "xmanager_cloud/api/filter"
	xidpb "xmanager_cloud/api/protos/xid"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/validator"
)

// ListXidEntries returns a paginated list of XidEntry protos based on the provided filter and order.
func (r *Repository) ListXidEntries(ctx context.Context, pageSize int32, pageToken, filter, orderBy string, staleness time.Duration) ([]*xidpb.XidEntry, string, error) {
	querier := r.client.Single().WithTimestampBound(spanner.ExactStaleness(staleness))
	return spannerdb.List(ctx, querier, "Xid", pageToken, liststatement.ListParams{
		PageSize:              pageSize,
		Filter:                filter,
		OrderBy:               orderBy,
		QueryGen:              r.xidsQueryGen,
		DefaultSelectFields:   xidschema.XidsSelectFields,
		DefaultFullTextFields: xidschema.XidsFullTextFields,
		ValidOrderByFields:    xidschema.XidsOrderByFields,
	}, spannerdata.XIDRowToProto, ExtractXidEntryCursor)
}

// RewriteXidRestriction rewrites "xid = V" and "xid != V" to the bit-reversed primary key
// column so Spanner performs key lookups instead of scanning the unindexed Xid column.
// Range comparisons stay on Xid because bit reversal does not preserve ordering.
func RewriteXidRestriction(r *fpb.Restriction) (*fpb.Restriction, error) {
	if r.GetLhs().GetValue() != "xid" {
		return r, nil
	}
	v, err := strconv.ParseInt(r.GetRhs().GetValue(), 10, 64)
	if err != nil {
		return nil, fmt.Errorf("invalid integer literal for field \"xid\": %w", grpcerr.ErrInvalidArgument)
	}
	if c := r.GetComparator(); c != fpb.Restriction_EQUALS && c != fpb.Restriction_NOT_EQUALS {
		return r, nil
	}
	return fpb.Restriction_builder{
		Comparator: r.GetComparator(),
		Lhs:        fpb.Expression_builder{Value: proto.String("bit_reversed_xid")}.Build(),
		Rhs:        fpb.Expression_builder{Value: proto.String(strconv.FormatInt(spannerutils.ReverseBits(v), 10))}.Build(),
	}.Build(), nil
}

// ExtractXidEntryCursor extracts pagination cursor values from an XidEntry proto.
func ExtractXidEntryCursor(entry *xidpb.XidEntry) (map[string]any, error) {
	xid, err := validator.ValidateXIDName(entry.GetName())
	if err != nil {
		return nil, fmt.Errorf("failed to validate XID name %q: %w", entry.GetName(), err)
	}

	cursor := map[string]any{
		"xid":              xid,
		"bit_reversed_xid": spannerutils.ReverseBits(xid),
	}

	if entry.CreateTime != nil {
		cursor["created"] = entry.CreateTime.AsTime()
	}
	if entry.UpdateTime != nil {
		cursor["updated"] = entry.UpdateTime.AsTime()
	}

	return cursor, nil
}
