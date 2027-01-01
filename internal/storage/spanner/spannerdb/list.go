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

// Package spannerdb provides shared Cloud Spanner query runners for spanner storage repositories.
package spannerdb

import (
	"context"
	"fmt"
	"strings"

	"cloud.google.com/go/spanner"

	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/logging"
	spannerdialect "xmanager_cloud/internal/query_generator/dialect/spanner"
	"xmanager_cloud/internal/query_generator/liststatement"
	"xmanager_cloud/internal/query_generator/normalizer"
)

// RowQuerier is the narrow Spanner read interface satisfied by *spanner.ReadOnlyTransaction
// for both single-use reads (client.Single()) and caller-owned multi-use read-only transactions.
type RowQuerier interface {
	Query(ctx context.Context, stmt spanner.Statement) *spanner.RowIterator
}

var _ RowQuerier = (*spanner.ReadOnlyTransaction)(nil)

type rowIterator interface {
	Do(f func(*spanner.Row) error) error
}

// List normalizes params.Filter, builds and executes a paginated Cloud Spanner SELECT statement,
// converts each returned *spanner.Row into Proto via rowToProto, and encodes the next page token
// via extractCursor.
func List[Proto any](
	ctx context.Context,
	querier RowQuerier,
	entity, pageToken string,
	params liststatement.ListParams,
	rowToProto func(*spanner.Row) (Proto, error),
	extractCursor func(Proto) (map[string]any, error),
) ([]Proto, string, error) {
	if rowToProto == nil {
		return nil, "", fmt.Errorf("rowToProto callback must not be nil: %w", grpcerr.ErrFailedPrecondition)
	}
	if extractCursor == nil {
		return nil, "", fmt.Errorf("extractCursor callback must not be nil: %w", grpcerr.ErrFailedPrecondition)
	}
	stmt, err := buildListStatement(ctx, pageToken, params)
	if err != nil {
		return nil, "", err
	}
	if querier == nil {
		return nil, "", fmt.Errorf("spanner row querier must not be nil: %w", grpcerr.ErrFailedPrecondition)
	}
	logging.Debug(ctx, "Generated list statement", "stmt", stmt.Spanner())

	iter := querier.Query(ctx, *stmt.Spanner())
	defer iter.Stop()

	items, err := collectRows(ctx, iter, entity, rowToProto)
	if err != nil {
		return nil, "", err
	}
	return liststatement.ApplyPagination(items, params.PageSize, extractCursor)
}

func buildListStatement(ctx context.Context, pageToken string, params liststatement.ListParams) (*spannerdialect.Statement, error) {
	if params.QueryGen == nil || len(params.QueryGen.Tables()) == 0 {
		return nil, fmt.Errorf("query generator or tables must not be empty: %w", grpcerr.ErrFailedPrecondition)
	}
	if params.PageSize <= 0 {
		return nil, fmt.Errorf("page size must be greater than zero: %w", grpcerr.ErrInvalidArgument)
	}
	normalizedFilter, err := normalizer.Normalize(params.Filter, params.QueryGen.Tables()[0])
	if err != nil {
		return nil, fmt.Errorf("failed to normalize filter: %w", err)
	}
	// Normalize only the user filter; the trusted base (parent) scope
	// is combined afterwards as a separate expression.
	params.Filter = params.CombinedFilter(normalizedFilter)
	if err := params.DecodePageToken(pageToken); err != nil {
		return nil, err
	}
	stmt := spannerdialect.NewStatement(nil)
	if err := liststatement.ListStatement(ctx, stmt, params); err != nil {
		return nil, fmt.Errorf("failed to generate list statement: %w", err)
	}
	return stmt, nil
}

func collectRows[Proto any](
	ctx context.Context,
	iter rowIterator,
	entity string,
	rowToProto func(*spanner.Row) (Proto, error),
) ([]Proto, error) {
	if rowToProto == nil {
		return nil, fmt.Errorf("rowToProto callback must not be nil: %w", grpcerr.ErrFailedPrecondition)
	}
	entityName := normalizeEntity(entity)
	var items []Proto
	if err := iter.Do(func(row *spanner.Row) error {
		item, err := rowToProto(row)
		if err != nil {
			return err
		}
		items = append(items, item)
		return nil
	}); err != nil {
		logging.Error(ctx, "Failed to read rows", "entity", entityName, "error", err)
		return nil, fmt.Errorf("failed to read %s rows: %w", entityName, err)
	}
	return items, nil
}

func normalizeEntity(entity string) string {
	trimmed := strings.TrimSpace(entity)
	if trimmed == "" {
		return "entity"
	}
	return trimmed
}
