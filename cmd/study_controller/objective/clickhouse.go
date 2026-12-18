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

// Package objective reads the objective metrics that study trials report, from the ClickHouse
// metrics store that the clickhouse Component describes.
package objective

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"time"

	"github.com/ClickHouse/clickhouse-go/v2"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	xmcclickhouse "xmanager_cloud/pkg/clickhouse"
	"xmanager_cloud/pkg/clickhouse/componentconfig"
	"xmanager_cloud/pkg/components/crreader"
	"xmanager_cloud/pkg/metricsquery"
)

const (
	// connectTimeout bounds resolving and dialing ClickHouse. The connection is shared by every
	// reconcile, so it is not tied to the context of the reconcile that opens it.
	connectTimeout = 10 * time.Second
	// defaultSecretName is the Secret that the default clickhouse Component install uses. Only a
	// missing Secret of this name means "no password".
	defaultSecretName = "clickhouse-secret"
)

// querier reads the latest objective of a work unit execution.
type querier interface {
	QueryLatestObjective(ctx context.Context, xid, workUnitID, executionID int64, metric string) (float64, bool, error)
	Close() error
}

// connector opens a querier on the metrics store.
type connector func(ctx context.Context) (querier, error)

// sharedQuerier is a querier with the number of reads using it. A retired querier is closed once
// its last read ends, so a read never runs on a closed connection.
type sharedQuerier struct {
	q       querier
	users   int
	retired bool
}

// ClickHouseReader reads trial objectives from ClickHouse. It connects on first use and again after
// a failed query, so a ClickHouse that starts after the study controller is picked up. It is safe
// for concurrent use.
type ClickHouseReader struct {
	connect connector

	mu      sync.Mutex
	current *sharedQuerier
	closed  bool
}

// NewClickHouseReader returns a reader that resolves the ClickHouse connection from the clickhouse
// Component CR in namespace through getter, and its password from the component's Secret through
// secrets. A missing default clickhouse-secret Secret means an empty password, which is how the
// default ClickHouse install runs; any other Secret must exist.
func NewClickHouseReader(namespace string, getter crreader.Getter, secrets crreader.SecretReader) *ClickHouseReader {
	src := componentconfig.Source{Enabled: true, Namespace: namespace, Getter: getter, Secrets: optionalSecretReader{secrets}}
	return newReader(func(ctx context.Context) (querier, error) {
		opts, err := componentconfig.ResolveOptions(ctx, src)
		if err != nil {
			return nil, fmt.Errorf("resolve clickhouse options: %w", err)
		}
		return dial(ctx, opts)
	})
}

// newReader returns a reader that opens its queriers with connect.
func newReader(connect connector) *ClickHouseReader {
	return &ClickHouseReader{connect: connect}
}

// dial connects to ClickHouse with opts and wraps the connection in a metrics querier.
func dial(ctx context.Context, opts *clickhouse.Options) (querier, error) {
	conn, err := xmcclickhouse.ConnectWithOptions(ctx, opts)
	if err != nil {
		return nil, fmt.Errorf("dial clickhouse: %w", err)
	}
	return metricsquery.NewClickHouse(conn)
}

// LatestObjective returns the value of metric that execution executionID of work unit workUnitID
// of experiment xid reported last, averaged across its replicas, and false when it never reported
// the metric.
func (r *ClickHouseReader) LatestObjective(ctx context.Context, xid, workUnitID, executionID int64, metric string) (float64, bool, error) {
	sq, err := r.acquire(ctx)
	if err != nil {
		return 0, false, err
	}
	value, found, err := sq.q.QueryLatestObjective(ctx, xid, workUnitID, executionID, metric)
	r.release(sq, err != nil && ctx.Err() == nil)
	if err != nil {
		return 0, false, fmt.Errorf("query objective: %w", err)
	}
	return value, found, nil
}

// Close closes the current connection once its reads end. Later reads fail.
func (r *ClickHouseReader) Close() error {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.closed = true
	if r.current != nil {
		r.retireLocked(r.current)
	}
	return nil
}

// acquire returns the current querier, connecting first if there is none, and counts the caller
// as one of its users. The connection is opened on a context detached from ctx and bounded by
// connectTimeout, because it outlives the caller.
func (r *ClickHouseReader) acquire(ctx context.Context) (*sharedQuerier, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.closed {
		return nil, errors.New("objective reader is closed")
	}
	if r.current == nil {
		connectCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), connectTimeout)
		q, err := r.connect(connectCtx)
		cancel()
		if err != nil {
			return nil, fmt.Errorf("connect to the metrics store: %w", err)
		}
		r.current = &sharedQuerier{q: q}
	}
	r.current.users++
	return r.current, nil
}

// release ends a read on sq. When the read failed for a reason other than the caller's context,
// sq is retired so the next read reconnects.
func (r *ClickHouseReader) release(sq *sharedQuerier, failed bool) {
	r.mu.Lock()
	defer r.mu.Unlock()
	sq.users--
	if failed && r.current == sq {
		r.retireLocked(sq)
		return
	}
	if sq.retired && sq.users == 0 {
		_ = sq.q.Close()
	}
}

// retireLocked stops handing out sq and closes it when no read uses it. r.mu must be held.
func (r *ClickHouseReader) retireLocked(sq *sharedQuerier) {
	if r.current == sq {
		r.current = nil
	}
	sq.retired = true
	if sq.users == 0 {
		_ = sq.q.Close()
	}
}

// optionalSecretReader reads a Secret value, treating a missing default ClickHouse Secret as an
// empty value.
type optionalSecretReader struct{ secrets crreader.SecretReader }

// GetSecretValue returns the value of key in Secret namespace/name, or "" when name is the default
// clickhouse-secret and it does not exist. A missing Secret with another name is an error, because
// the component then expects a password.
func (s optionalSecretReader) GetSecretValue(ctx context.Context, namespace, name, key string) (string, error) {
	if s.secrets == nil {
		return "", errors.New("secret reader is not configured")
	}
	value, err := s.secrets.GetSecretValue(ctx, namespace, name, key)
	if apierrors.IsNotFound(err) && name == defaultSecretName {
		return "", nil
	}
	return value, err
}
