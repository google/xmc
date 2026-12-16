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
	"strings"
	"sync"
	"testing"

	"github.com/google/go-cmp/cmp"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"xmanager_cloud/pkg/clickhouse/componentconfig"
	"xmanager_cloud/pkg/components/crreader/crreadertest"
)

// fakeQuerier answers QueryLatestObjective and records calls. It fails reads after Close.
type fakeQuerier struct {
	mu     sync.Mutex
	value  float64
	found  bool
	err    error
	calls  []string
	closed bool
	// block, when set, makes reads wait until it is closed.
	block chan struct{}
}

func (q *fakeQuerier) QueryLatestObjective(ctx context.Context, xid, wid, eid int64, metric string) (float64, bool, error) {
	if q.block != nil {
		<-q.block
	}
	q.mu.Lock()
	defer q.mu.Unlock()
	if q.closed {
		return 0, false, errors.New("query on a closed connection")
	}
	q.calls = append(q.calls, fmt.Sprintf("%d/%d/%d/%s", xid, wid, eid, metric))
	if err := ctx.Err(); err != nil {
		return 0, false, err
	}
	return q.value, q.found, q.err
}

func (q *fakeQuerier) Close() error {
	q.mu.Lock()
	defer q.mu.Unlock()
	q.closed = true
	return nil
}

func (q *fakeQuerier) isClosed() bool {
	q.mu.Lock()
	defer q.mu.Unlock()
	return q.closed
}

// readerWith returns a reader whose connector hands out queriers in order, records whether each
// connect context had a deadline, and counts connections.
func readerWith(queriers []*fakeQuerier, connectErr error) (*ClickHouseReader, *int, *[]bool) {
	connects := 0
	var deadlines []bool
	var mu sync.Mutex
	return newReader(func(ctx context.Context) (querier, error) {
		mu.Lock()
		defer mu.Unlock()
		connects++
		_, ok := ctx.Deadline()
		deadlines = append(deadlines, ok && ctx.Err() == nil)
		if connectErr != nil {
			return nil, connectErr
		}
		return queriers[connects-1], nil
	}), &connects, &deadlines
}

func TestClickHouseReader_ConnectsOnceOnBoundedDetachedContextAndReads(t *testing.T) {
	q := &fakeQuerier{value: 0.75, found: true}
	r, connects, deadlines := readerWith([]*fakeQuerier{q}, nil)
	// The caller's context is cancelled right after the call; the shared connection must not be.
	ctx, cancel := context.WithCancel(context.Background())
	got, found, err := r.LatestObjective(ctx, 42, 3, 2, "reward")
	cancel()
	if err != nil || !found || got != 0.75 {
		t.Fatalf("LatestObjective() = (%v, %v, %v), want (0.75, true, nil)", got, found, err)
	}
	if _, _, err := r.LatestObjective(context.Background(), 42, 3, 2, "reward"); err != nil {
		t.Fatalf("second LatestObjective() error = %v", err)
	}
	if *connects != 1 || q.isClosed() {
		t.Errorf("connections = %d, closed = %v; want 1 open connection", *connects, q.isClosed())
	}
	if diff := cmp.Diff([]bool{true}, *deadlines); diff != "" {
		t.Errorf("connect context had a live deadline mismatch (-want +got):\n%s", diff)
	}
	if diff := cmp.Diff([]string{"42/3/2/reward", "42/3/2/reward"}, q.calls); diff != "" {
		t.Errorf("queries mismatch (-want +got):\n%s", diff)
	}
}

func TestClickHouseReader_ReconnectsAfterQueryError(t *testing.T) {
	errQuery := errors.New("connection reset")
	first := &fakeQuerier{err: errQuery}
	second := &fakeQuerier{}
	r, connects, _ := readerWith([]*fakeQuerier{first, second}, nil)
	if _, _, err := r.LatestObjective(context.Background(), 42, 3, 1, "reward"); !errors.Is(err, errQuery) {
		t.Fatalf("first LatestObjective() error = %v, want %v", err, errQuery)
	}
	if !first.isClosed() {
		t.Error("failed querier was not closed")
	}
	if _, found, err := r.LatestObjective(context.Background(), 42, 3, 1, "reward"); err != nil || found {
		t.Fatalf("second LatestObjective() = (found %v, %v), want (false, nil)", found, err)
	}
	if *connects != 2 {
		t.Errorf("connections = %d, want 2", *connects)
	}
}

func TestClickHouseReader_KeepsConnectionOnCallerContextError(t *testing.T) {
	q := &fakeQuerier{found: true}
	r, connects, _ := readerWith([]*fakeQuerier{q}, nil)
	ctx, cancel := context.WithCancel(context.Background())
	if _, _, err := r.LatestObjective(context.Background(), 42, 3, 1, "reward"); err != nil {
		t.Fatalf("LatestObjective() error = %v", err)
	}
	cancel()
	if _, _, err := r.LatestObjective(ctx, 42, 3, 1, "reward"); !errors.Is(err, context.Canceled) {
		t.Fatalf("LatestObjective(cancelled) error = %v, want context.Canceled", err)
	}
	if q.isClosed() || *connects != 1 {
		t.Errorf("closed = %v, connections = %d; want the shared connection kept", q.isClosed(), *connects)
	}
}

func TestClickHouseReader_RetiredQuerierClosesAfterLastRead(t *testing.T) {
	errQuery := errors.New("connection reset")
	stale := &fakeQuerier{found: true, block: make(chan struct{})}
	r, _, _ := readerWith([]*fakeQuerier{stale}, nil)
	slowDone := make(chan error, 1)
	go func() {
		_, _, err := r.LatestObjective(context.Background(), 42, 3, 1, "reward")
		slowDone <- err
	}()
	// Wait until the slow read holds the querier, then fail a second read on the same querier.
	for {
		r.mu.Lock()
		users := 0
		if r.current != nil {
			users = r.current.users
		}
		r.mu.Unlock()
		if users == 1 {
			break
		}
	}
	sq, err := r.acquire(context.Background())
	if err != nil {
		t.Fatalf("acquire() error = %v", err)
	}
	stale.err = errQuery
	r.release(sq, true)
	if stale.isClosed() {
		t.Fatal("querier was closed while a read still used it")
	}
	close(stale.block)
	if err := <-slowDone; !errors.Is(err, errQuery) {
		t.Fatalf("slow read error = %v, want %v from the stale querier", err, errQuery)
	}
	if !stale.isClosed() {
		t.Error("retired querier was not closed after its last read")
	}
}

func TestClickHouseReader_ConcurrentReads(t *testing.T) {
	q := &fakeQuerier{value: 1, found: true}
	r, connects, _ := readerWith([]*fakeQuerier{q}, nil)
	var wg sync.WaitGroup
	for i := range 16 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if _, _, err := r.LatestObjective(context.Background(), 42, int64(i), 1, "reward"); err != nil {
				t.Errorf("LatestObjective() error = %v", err)
			}
		}()
	}
	wg.Wait()
	if *connects != 1 {
		t.Errorf("connections = %d, want 1", *connects)
	}
}

func TestClickHouseReader_Close(t *testing.T) {
	q := &fakeQuerier{found: true}
	r, _, _ := readerWith([]*fakeQuerier{q}, nil)
	if _, _, err := r.LatestObjective(context.Background(), 42, 3, 1, "reward"); err != nil {
		t.Fatalf("LatestObjective() error = %v", err)
	}
	if err := r.Close(); err != nil {
		t.Fatalf("Close() error = %v", err)
	}
	if !q.isClosed() {
		t.Error("Close() left the connection open")
	}
	if _, _, err := r.LatestObjective(context.Background(), 42, 3, 1, "reward"); err == nil {
		t.Error("LatestObjective() after Close() error = nil, want error")
	}
	if err := newReader(nil).Close(); err != nil {
		t.Errorf("Close() without a connection error = %v", err)
	}
}

func TestClickHouseReader_ConnectError(t *testing.T) {
	errConnect := errors.New("dial refused")
	r, _, _ := readerWith(nil, errConnect)
	if _, _, err := r.LatestObjective(context.Background(), 42, 3, 1, "reward"); !errors.Is(err, errConnect) {
		t.Errorf("LatestObjective() error = %v, want %v", err, errConnect)
	}
}

func TestNewClickHouseReader_WithoutComponentOrStaticConfig(t *testing.T) {
	t.Setenv("CLICKHOUSE_DSN", "")
	t.Setenv("CLICKHOUSE_HOST", "")
	r := NewClickHouseReader("xmc", &crreadertest.FakeGetter{}, &crreadertest.FakeSecretReader{})
	if _, _, err := r.LatestObjective(context.Background(), 42, 3, 1, "reward"); !errors.Is(err, componentconfig.ErrNotConfigured) {
		t.Errorf("LatestObjective() error = %v, want %v", err, componentconfig.ErrNotConfigured)
	}
}

// clickHouseCR returns a clickhouse Component that points at addr and uses Secret secretName.
func clickHouseCR(addr, secretName string) *unstructured.Unstructured {
	return &unstructured.Unstructured{Object: map[string]any{
		"apiVersion": "xmc.dev/v1alpha1",
		"kind":       "Component",
		"metadata":   map[string]any{"name": "clickhouse", "namespace": "xmc"},
		"spec": map[string]any{
			"enabled":    true,
			"parameters": map[string]any{"clusterEndpoints": addr, "secretName": secretName},
		},
		"status": map[string]any{"state": "COMPONENT_STATE_ENABLED"},
	}}
}

func TestNewClickHouseReader_DialsTheComponentEndpoint(t *testing.T) {
	t.Setenv("CLICKHOUSE_PASSWORD_FILE", "")
	tests := []struct {
		name       string
		secretName string
		wantErr    string
	}{
		// The default Secret is missing, so the password is empty and the dial itself fails.
		{name: "missing default secret dials without a password", secretName: "clickhouse-secret", wantErr: "dial clickhouse"},
		// A custom Secret must exist: resolution fails before any dial.
		{name: "missing custom secret fails", secretName: "custom-secret", wantErr: "resolve clickhouse options"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			// Port 1 refuses connections, so the dial fails fast without a ClickHouse.
			getter := &crreadertest.FakeGetter{Component: clickHouseCR("127.0.0.1:1", tt.secretName)}
			r := NewClickHouseReader("xmc", getter, &crreadertest.FakeSecretReader{})
			_, _, err := r.LatestObjective(context.Background(), 42, 3, 1, "reward")
			if err == nil || !strings.Contains(err.Error(), tt.wantErr) {
				t.Errorf("LatestObjective() error = %v, want it to contain %q", err, tt.wantErr)
			}
		})
	}
}

func TestOptionalSecretReader(t *testing.T) {
	notFound := apierrors.NewNotFound(schema.GroupResource{Resource: "secrets"}, "clickhouse-secret")
	errDenied := errors.New("forbidden")
	tests := []struct {
		name       string
		secretName string
		secrets    *crreadertest.FakeSecretReader
		want       string
		wantErr    error
	}{
		{
			name:       "returns the value",
			secretName: "clickhouse-secret",
			secrets:    &crreadertest.FakeSecretReader{Secrets: map[string]map[string]string{"xmc/clickhouse-secret": {"clickhouse-password": "pw"}}},
			want:       "pw",
		},
		{name: "missing default secret is empty", secretName: "clickhouse-secret", secrets: &crreadertest.FakeSecretReader{Err: fmt.Errorf("get: %w", notFound)}},
		{name: "missing custom secret is an error", secretName: "custom-secret", secrets: &crreadertest.FakeSecretReader{}, wantErr: errNotFound},
		{name: "other errors propagate", secretName: "clickhouse-secret", secrets: &crreadertest.FakeSecretReader{Err: errDenied}, wantErr: errDenied},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got, err := optionalSecretReader{tt.secrets}.GetSecretValue(context.Background(), "xmc", tt.secretName, "clickhouse-password")
			if tt.wantErr == errNotFound {
				if !apierrors.IsNotFound(err) {
					t.Fatalf("GetSecretValue() error = %v, want NotFound", err)
				}
				return
			}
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

// errNotFound marks a test case that expects a Kubernetes NotFound error.
var errNotFound = errors.New("not found")
