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

	"github.com/ClickHouse/clickhouse-go/v2"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	xmcclickhouse "xmanager_cloud/pkg/clickhouse"
	"xmanager_cloud/pkg/clickhouse/componentconfig"
	"xmanager_cloud/pkg/components/crreader"
	"xmanager_cloud/pkg/metricsquery"
)

// querier reads the latest objective of a work unit.
type querier interface {
	QueryLatestObjective(ctx context.Context, xid, workUnitID int64, metric string) (float64, bool, error)
}

// connector opens a querier on the metrics store.
type connector func(ctx context.Context) (querier, error)

// ClickHouseReader reads trial objectives from ClickHouse. It connects on first use and again after
// a failed query, so a ClickHouse that starts after the study controller is picked up. It is safe
// for concurrent use.
type ClickHouseReader struct {
	connect connector

	mu sync.Mutex
	q  querier
}

// NewClickHouseReader returns a reader that resolves the ClickHouse connection from the clickhouse
// Component CR in namespace through getter, and its password from the component's Secret through
// secrets. A missing Secret means an empty password, which is how the default ClickHouse install
// runs.
func NewClickHouseReader(namespace string, getter crreader.Getter, secrets crreader.SecretReader) *ClickHouseReader {
	src := componentconfig.Source{Enabled: true, Namespace: namespace, Getter: getter, Secrets: optionalSecretReader{secrets}}
	return &ClickHouseReader{connect: func(ctx context.Context) (querier, error) {
		opts, err := componentconfig.ResolveOptions(ctx, src)
		if err != nil {
			return nil, fmt.Errorf("resolve clickhouse options: %w", err)
		}
		return dial(ctx, opts)
	}}
}

// dial connects to ClickHouse with opts and wraps the connection in a metrics querier.
func dial(ctx context.Context, opts *clickhouse.Options) (querier, error) {
	conn, err := xmcclickhouse.ConnectWithOptions(ctx, opts)
	if err != nil {
		return nil, err
	}
	return metricsquery.NewClickHouse(conn)
}

// LatestObjective returns the value of metric that work unit workUnitID of experiment xid reported
// last, averaged across its replicas, and false when it never reported the metric.
func (r *ClickHouseReader) LatestObjective(ctx context.Context, xid, workUnitID int64, metric string) (float64, bool, error) {
	q, err := r.querier(ctx)
	if err != nil {
		return 0, false, err
	}
	value, found, err := q.QueryLatestObjective(ctx, xid, workUnitID, metric)
	if err != nil {
		r.reset(q)
		return 0, false, fmt.Errorf("query objective: %w", err)
	}
	return value, found, nil
}

// querier returns the cached querier, connecting first if there is none.
func (r *ClickHouseReader) querier(ctx context.Context) (querier, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.q != nil {
		return r.q, nil
	}
	q, err := r.connect(ctx)
	if err != nil {
		return nil, fmt.Errorf("connect to the metrics store: %w", err)
	}
	r.q = q
	return q, nil
}

// reset drops the cached querier q so the next read reconnects.
func (r *ClickHouseReader) reset(q querier) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.q != q {
		return
	}
	if c, ok := q.(interface{ Close() error }); ok {
		_ = c.Close()
	}
	r.q = nil
}

// optionalSecretReader reads a Secret value, treating a missing Secret as an empty value.
type optionalSecretReader struct{ secrets crreader.SecretReader }

// GetSecretValue returns the value of key in Secret namespace/name, or "" when the Secret does not
// exist.
func (s optionalSecretReader) GetSecretValue(ctx context.Context, namespace, name, key string) (string, error) {
	if s.secrets == nil {
		return "", errors.New("secret reader is not configured")
	}
	value, err := s.secrets.GetSecretValue(ctx, namespace, name, key)
	if apierrors.IsNotFound(err) {
		return "", nil
	}
	return value, err
}
