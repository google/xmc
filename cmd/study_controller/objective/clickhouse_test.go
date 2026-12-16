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

package objective

import (
	"context"
	"errors"
	"fmt"
	"testing"

	"github.com/google/go-cmp/cmp"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"xmanager_cloud/pkg/clickhouse/componentconfig"
	"xmanager_cloud/pkg/components/crreader/crreadertest"
)

// fakeQuerier answers QueryLatestObjective and records calls.
type fakeQuerier struct {
	value  float64
	found  bool
	err    error
	calls  []string
	closed bool
}

func (q *fakeQuerier) QueryLatestObjective(_ context.Context, xid, wid int64, metric string) (float64, bool, error) {
	q.calls = append(q.calls, fmt.Sprintf("%d/%d/%s", xid, wid, metric))
	return q.value, q.found, q.err
}

func (q *fakeQuerier) Close() error {
	q.closed = true
	return nil
}

// readerWith returns a reader whose connector hands out queriers in order and counts connections.
func readerWith(queriers []*fakeQuerier, connectErr error) (*ClickHouseReader, *int) {
	connects := 0
	return &ClickHouseReader{connect: func(context.Context) (querier, error) {
		connects++
		if connectErr != nil {
			return nil, connectErr
		}
		return queriers[connects-1], nil
	}}, &connects
}

func TestClickHouseReader_ConnectsOnceAndReads(t *testing.T) {
	q := &fakeQuerier{value: 0.75, found: true}
	r, connects := readerWith([]*fakeQuerier{q}, nil)
	for range 2 {
		got, found, err := r.LatestObjective(context.Background(), 42, 3, "reward")
		if err != nil || !found || got != 0.75 {
			t.Fatalf("LatestObjective() = (%v, %v, %v), want (0.75, true, nil)", got, found, err)
		}
	}
	if *connects != 1 {
		t.Errorf("connections = %d, want 1", *connects)
	}
	if diff := cmp.Diff([]string{"42/3/reward", "42/3/reward"}, q.calls); diff != "" {
		t.Errorf("queries mismatch (-want +got):\n%s", diff)
	}
}

func TestClickHouseReader_ReconnectsAfterQueryError(t *testing.T) {
	errQuery := errors.New("connection reset")
	first := &fakeQuerier{err: errQuery}
	second := &fakeQuerier{found: false}
	r, connects := readerWith([]*fakeQuerier{first, second}, nil)
	if _, _, err := r.LatestObjective(context.Background(), 42, 3, "reward"); !errors.Is(err, errQuery) {
		t.Fatalf("first LatestObjective() error = %v, want %v", err, errQuery)
	}
	if !first.closed {
		t.Error("failed querier was not closed")
	}
	_, found, err := r.LatestObjective(context.Background(), 42, 3, "reward")
	if err != nil || found {
		t.Fatalf("second LatestObjective() = (found %v, %v), want (false, nil)", found, err)
	}
	if *connects != 2 {
		t.Errorf("connections = %d, want 2", *connects)
	}
}

func TestClickHouseReader_ConnectError(t *testing.T) {
	errConnect := errors.New("dial refused")
	r, _ := readerWith(nil, errConnect)
	if _, _, err := r.LatestObjective(context.Background(), 42, 3, "reward"); !errors.Is(err, errConnect) {
		t.Errorf("LatestObjective() error = %v, want %v", err, errConnect)
	}
}

func TestNewClickHouseReader_WithoutComponentOrStaticConfig(t *testing.T) {
	t.Setenv("CLICKHOUSE_DSN", "")
	t.Setenv("CLICKHOUSE_HOST", "")
	r := NewClickHouseReader("xmc", &crreadertest.FakeGetter{}, &crreadertest.FakeSecretReader{})
	if _, _, err := r.LatestObjective(context.Background(), 42, 3, "reward"); !errors.Is(err, componentconfig.ErrNotConfigured) {
		t.Errorf("LatestObjective() error = %v, want %v", err, componentconfig.ErrNotConfigured)
	}
}

func TestOptionalSecretReader(t *testing.T) {
	notFound := apierrors.NewNotFound(schema.GroupResource{Resource: "secrets"}, "clickhouse-secret")
	errDenied := errors.New("forbidden")
	tests := []struct {
		name    string
		secrets *crreadertest.FakeSecretReader
		want    string
		wantErr error
	}{
		{
			name:    "returns the value",
			secrets: &crreadertest.FakeSecretReader{Secrets: map[string]map[string]string{"xmc/clickhouse-secret": {"clickhouse-password": "pw"}}},
			want:    "pw",
		},
		{name: "missing secret is empty", secrets: &crreadertest.FakeSecretReader{Err: fmt.Errorf("get: %w", notFound)}},
		{name: "other errors propagate", secrets: &crreadertest.FakeSecretReader{Err: errDenied}, wantErr: errDenied},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got, err := optionalSecretReader{tt.secrets}.GetSecretValue(context.Background(), "xmc", "clickhouse-secret", "clickhouse-password")
			if !errors.Is(err, tt.wantErr) {
				t.Fatalf("GetSecretValue() error = %v, want %v", err, tt.wantErr)
			}
			if got != tt.want {
				t.Errorf("GetSecretValue() = %q, want %q", got, tt.want)
			}
		})
	}
	if _, err := (optionalSecretReader{}).GetSecretValue(context.Background(), "xmc", "s", "k"); err == nil {
		t.Error("GetSecretValue() without a reader error = nil, want error")
	}
}
