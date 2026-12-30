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

package spannerdb

import (
	"errors"
	"fmt"
	"strings"
	"testing"

	"cloud.google.com/go/spanner"
	"github.com/google/go-cmp/cmp"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"xmanager_cloud/api/filter/go/filtervisitor"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/query_generator/liststatement"
	"xmanager_cloud/internal/query_generator/querytools"
	"xmanager_cloud/internal/safesql"
)

func newTestListParams(t *testing.T) liststatement.ListParams {
	t.Helper()
	idField := querytools.TableField("id")
	nameField := querytools.TableField("name")
	tables := []querytools.TableView{{
		Name:       "Items",
		NameClause: safesql.New("Items i"),
		Cost:       10,
		Fields: map[querytools.TableField]querytools.Member{
			idField:   {Name: idField, QueryLiteral: safesql.New("i.Id"), Type: filtervisitor.Integer, Selectable: true, Indexed: true},
			nameField: {Name: nameField, QueryLiteral: safesql.New("i.Name"), Type: filtervisitor.String, Selectable: true},
		},
		OrderedIndicesWithSortDirection: []querytools.UserOrderedIndex{{TableField: idField, SortOrder: querytools.Asc}},
	}}
	qgen, err := querytools.NewQueryGenerator(tables, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewQueryGenerator() failed: %v", err)
	}
	return liststatement.ListParams{
		PageSize:            10,
		QueryGen:            qgen,
		DefaultSelectFields: []querytools.TableField{idField, nameField},
		ValidOrderByFields:  []querytools.UserOrderedIndex{{TableField: idField}, {TableField: nameField}},
	}
}

func newTestRow(t *testing.T, id int64, name string) *spanner.Row {
	t.Helper()
	row, err := spanner.NewRow([]string{"Id", "Name"}, []any{id, name})
	if err != nil {
		t.Fatalf("spanner.NewRow() failed: %v", err)
	}
	return row
}

type fakeRowIterator struct {
	rows []*spanner.Row
	err  error
}

func (f *fakeRowIterator) Do(fn func(*spanner.Row) error) error {
	for _, row := range f.rows {
		if err := fn(row); err != nil {
			return err
		}
	}
	return f.err
}

func TestList_ValidationAndQueryErrors(t *testing.T) {
	ctx := t.Context()
	identity := func(*spanner.Row) (int64, error) { return 0, nil }
	cursor := func(id int64) (map[string]any, error) { return map[string]any{"id": id}, nil }
	emptyQGen, err := querytools.NewQueryGenerator(nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("NewQueryGenerator(nil) failed: %v", err)
	}

	tests := []struct {
		name          string
		pageToken     string
		mutate        func(*liststatement.ListParams)
		rowToProto    func(*spanner.Row) (int64, error)
		extractCursor func(int64) (map[string]any, error)
		wantCode      codes.Code
	}{
		{name: "nil rowToProto", rowToProto: nil, extractCursor: cursor, wantCode: codes.FailedPrecondition},
		{name: "nil extractCursor", rowToProto: identity, extractCursor: nil, wantCode: codes.FailedPrecondition},
		{name: "nil QueryGen", rowToProto: identity, extractCursor: cursor, mutate: func(p *liststatement.ListParams) { p.QueryGen = nil }, wantCode: codes.FailedPrecondition},
		{name: "empty QueryGen tables", rowToProto: identity, extractCursor: cursor, mutate: func(p *liststatement.ListParams) { p.QueryGen = emptyQGen }, wantCode: codes.FailedPrecondition},
		{name: "zero page size", rowToProto: identity, extractCursor: cursor, mutate: func(p *liststatement.ListParams) { p.PageSize = 0 }, wantCode: codes.InvalidArgument},
		{name: "negative page size", rowToProto: identity, extractCursor: cursor, mutate: func(p *liststatement.ListParams) { p.PageSize = -5 }, wantCode: codes.InvalidArgument},
		{name: "invalid filter syntax", rowToProto: identity, extractCursor: cursor, mutate: func(p *liststatement.ListParams) { p.Filter = "id = = 1" }, wantCode: codes.InvalidArgument},
		{name: "unclosed quote in filter", rowToProto: identity, extractCursor: cursor, mutate: func(p *liststatement.ListParams) { p.Filter = `name = "unclosed` }, wantCode: codes.InvalidArgument},
		{name: "invalid page token", rowToProto: identity, extractCursor: cursor, pageToken: "not-valid-base64!!!", wantCode: codes.InvalidArgument},
		{name: "invalid orderBy field", rowToProto: identity, extractCursor: cursor, mutate: func(p *liststatement.ListParams) { p.OrderBy = "unknown_field" }, wantCode: codes.InvalidArgument},
		{name: "nil RowQuerier", rowToProto: identity, extractCursor: cursor, wantCode: codes.FailedPrecondition},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			params := newTestListParams(t)
			if tc.mutate != nil {
				tc.mutate(&params)
			}
			_, _, err := List(ctx, nil, "item", tc.pageToken, params, tc.rowToProto, tc.extractCursor)
			if got := status.Code(err); got != tc.wantCode {
				t.Errorf("status.Code(err) = %v, want %v (err: %v)", got, tc.wantCode, err)
			}
		})
	}
}

func TestCollectRows(t *testing.T) {
	ctx := t.Context()
	decodeName := func(r *spanner.Row) (string, error) {
		var id int64
		var name string
		if err := r.Columns(&id, &name); err != nil {
			return "", err
		}
		return fmt.Sprintf("%d:%s", id, name), nil
	}

	tests := []struct {
		name        string
		iter        *fakeRowIterator
		entity      string
		rowToProto  func(*spanner.Row) (string, error)
		want        []string
		wantErrIs   error
		wantErrPart string
	}{
		{
			name: "decodes multiple rows",
			iter: &fakeRowIterator{rows: []*spanner.Row{
				newTestRow(t, 1, "alpha"),
				newTestRow(t, 2, "beta"),
			}},
			entity:     "Item",
			rowToProto: decodeName,
			want:       []string{"1:alpha", "2:beta"},
		},
		{
			name:       "empty result set",
			iter:       &fakeRowIterator{},
			entity:     "Item",
			rowToProto: decodeName,
			want:       nil,
		},
		{
			name: "row conversion error",
			iter: &fakeRowIterator{rows: []*spanner.Row{
				newTestRow(t, 1, "ok"),
				newTestRow(t, 2, "boom"),
			}},
			entity: "Artifact",
			rowToProto: func(r *spanner.Row) (string, error) {
				var id int64
				var name string
				if err := r.Columns(&id, &name); err != nil {
					return "", err
				}
				if name == "boom" {
					return "", grpcerr.ErrInternal
				}
				return name, nil
			},
			wantErrIs:   grpcerr.ErrInternal,
			wantErrPart: "failed to read Artifact rows",
		},
		{
			name:        "iterator error with blank entity defaults to entity",
			iter:        &fakeRowIterator{err: grpcerr.ErrUnavailable},
			entity:      "   ",
			rowToProto:  decodeName,
			wantErrIs:   grpcerr.ErrUnavailable,
			wantErrPart: "failed to read entity rows",
		},
		{
			name:        "nil rowToProto callback",
			iter:        &fakeRowIterator{},
			entity:      "Item",
			rowToProto:  nil,
			wantErrIs:   grpcerr.ErrFailedPrecondition,
			wantErrPart: "rowToProto callback must not be nil",
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got, err := collectRows(ctx, tc.iter, tc.entity, tc.rowToProto)
			if tc.wantErrIs != nil {
				if !errors.Is(err, tc.wantErrIs) {
					t.Fatalf("collectRows() error = %v, want %v", err, tc.wantErrIs)
				}
				if tc.wantErrPart != "" && !strings.Contains(err.Error(), tc.wantErrPart) {
					t.Errorf("collectRows() error = %q, want substring %q", err.Error(), tc.wantErrPart)
				}
				return
			}
			if err != nil {
				t.Fatalf("collectRows() unexpected error: %v", err)
			}
			if diff := cmp.Diff(tc.want, got); diff != "" {
				t.Errorf("collectRows() mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

func TestCollectRows_PaginationAndCursorError(t *testing.T) {
	ctx := t.Context()
	iter := &fakeRowIterator{rows: []*spanner.Row{
		newTestRow(t, 1, "first"),
		newTestRow(t, 2, "second"),
		newTestRow(t, 3, "overflow"),
	}}
	decodeID := func(r *spanner.Row) (int64, error) {
		var id int64
		if err := r.Column(0, &id); err != nil {
			return 0, err
		}
		return id, nil
	}

	items, err := collectRows(ctx, iter, "Item", decodeID)
	if err != nil {
		t.Fatalf("collectRows() unexpected error: %v", err)
	}

	page, nextToken, err := liststatement.ApplyPagination(items, 2, func(id int64) (map[string]any, error) {
		return map[string]any{"id": id}, nil
	})
	if err != nil {
		t.Fatalf("ApplyPagination() unexpected error: %v", err)
	}
	if diff := cmp.Diff([]int64{1, 2}, page); diff != "" {
		t.Errorf("ApplyPagination() page mismatch (-want +got):\n%s", diff)
	}
	if nextToken == "" {
		t.Fatal("ApplyPagination() nextPageToken = empty, want non-empty token")
	}

	params := newTestListParams(t)
	if err := params.DecodePageToken(nextToken); err != nil {
		t.Fatalf("DecodePageToken(%q) unexpected error: %v", nextToken, err)
	}

	_, _, err = liststatement.ApplyPagination(items, 2, func(int64) (map[string]any, error) {
		return nil, grpcerr.ErrInvalidArgument
	})
	if !errors.Is(err, grpcerr.ErrInvalidArgument) {
		t.Errorf("ApplyPagination(cursor error) = %v, want %v", err, grpcerr.ErrInvalidArgument)
	}
}
