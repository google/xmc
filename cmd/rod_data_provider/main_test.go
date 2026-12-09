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

package main

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	ctrl "sigs.k8s.io/controller-runtime"
	crcache "sigs.k8s.io/controller-runtime/pkg/cache"
	"xmanager_cloud/cmd/rod_data_provider/cache"
	commonhealth "xmanager_cloud/internal/common/health"
)

type fakeReadinessChecker struct {
	err    error
	called bool
	gotCtx context.Context
}

func (f *fakeReadinessChecker) CheckReady(ctx context.Context) error {
	f.called = true
	f.gotCtx = ctx
	return f.err
}

type fakeKueueCache struct {
	crcache.Cache
	synced bool
	gotCtx context.Context
}

func (f *fakeKueueCache) WaitForCacheSync(ctx context.Context) bool {
	f.gotCtx = ctx
	return f.synced
}

type fakeManager struct {
	ctrl.Manager
	cache crcache.Cache
}

func (f *fakeManager) GetCache() crcache.Cache {
	return f.cache
}

func TestInitStorage_EmptyDBName(t *testing.T) {
	ctx := context.Background()

	storage, err := initStorage(ctx)
	if err == nil {
		t.Fatal("initStorage with empty database config succeeded, want error")
	}
	if storage != nil {
		t.Errorf("initStorage with empty database config returned non-nil storage: %v", storage)
	}
}

func TestSetupKueueReconcilers_NilCache(t *testing.T) {
	err := SetupKueueReconcilers(nil, nil, nil)
	if err == nil {
		t.Error("SetupKueueReconcilers(nil) expected error, got nil")
	}
}

func TestBuildHTTPServerProbes(t *testing.T) {
	t.Setenv("JWT_SECRET", "test-secret-at-least-32-bytes-long!")

	sensitiveErr := errors.New("connection refused to secret-db-host:5432")

	tests := []struct {
		name           string
		path           string
		cacheSynced    *bool
		dbErr          error
		nilDB          bool
		wantStatus     int
		wantBody       string
		wantDBCalled   bool
		wantNoLeakText string
	}{
		{
			name:         "readyz returns 200 when DB is ready and mgr is nil",
			path:         "/readyz",
			wantStatus:   http.StatusOK,
			wantBody:     "OK",
			wantDBCalled: true,
		},
		{
			name:           "readyz returns 503 without leaking error when DB is unready",
			path:           "/readyz",
			dbErr:          sensitiveErr,
			wantStatus:     http.StatusServiceUnavailable,
			wantBody:       "Database not ready",
			wantDBCalled:   true,
			wantNoLeakText: "secret-db-host",
		},
		{
			name:       "readyz returns 200 when dbHealth is nil",
			path:       "/readyz",
			nilDB:      true,
			wantStatus: http.StatusOK,
			wantBody:   "OK",
		},
		{
			name:         "readyz returns 503 when Kueue cache sync is pending",
			path:         "/readyz",
			cacheSynced:  boolPtr(false),
			wantStatus:   http.StatusServiceUnavailable,
			wantBody:     "Kueue cache sync pending",
			wantDBCalled: false,
		},
		{
			name:         "readyz returns 200 when Kueue cache is synced and DB is ready",
			path:         "/readyz",
			cacheSynced:  boolPtr(true),
			wantStatus:   http.StatusOK,
			wantBody:     "OK",
			wantDBCalled: true,
		},
		{
			name:           "readyz returns 503 when Kueue cache is synced and DB is unready",
			path:           "/readyz",
			cacheSynced:    boolPtr(true),
			dbErr:          sensitiveErr,
			wantStatus:     http.StatusServiceUnavailable,
			wantBody:       "Database not ready",
			wantDBCalled:   true,
			wantNoLeakText: "secret-db-host",
		},
		{
			name:         "healthz remains 200 even when DB and Kueue cache are unready",
			path:         "/healthz",
			cacheSynced:  boolPtr(false),
			dbErr:        sensitiveErr,
			wantStatus:   http.StatusOK,
			wantBody:     "OK",
			wantDBCalled: false,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			ctx := context.Background()
			cfg := &Config{Port: "0", GRPCPort: "50051", ProjectID: "test-project"}
			kueueCache := cache.NewKueueCache()

			var mgr ctrl.Manager
			var fc *fakeKueueCache
			if tt.cacheSynced != nil {
				fc = &fakeKueueCache{synced: *tt.cacheSynced}
				mgr = &fakeManager{cache: fc}
			}

			var dbHealth commonhealth.ReadinessChecker
			var fakeDB *fakeReadinessChecker
			if !tt.nilDB {
				fakeDB = &fakeReadinessChecker{err: tt.dbErr}
				dbHealth = fakeDB
			}

			srv, err := buildHTTPServer(ctx, cfg, kueueCache, mgr, dbHealth)
			if err != nil {
				t.Fatalf("buildHTTPServer failed: %v", err)
			}
			if srv == nil {
				t.Fatal("buildHTTPServer returned nil server")
			}

			before := time.Now()
			req := httptest.NewRequest(http.MethodGet, tt.path, nil)
			rec := httptest.NewRecorder()
			srv.Handler.ServeHTTP(rec, req)

			if rec.Code != tt.wantStatus {
				t.Errorf("%s status = %d, want %d", tt.path, rec.Code, tt.wantStatus)
			}
			if gotBody := rec.Body.String(); gotBody != tt.wantBody {
				t.Errorf("%s body = %q, want %q", tt.path, gotBody, tt.wantBody)
			}
			if tt.wantNoLeakText != "" && strings.Contains(rec.Body.String(), tt.wantNoLeakText) {
				t.Errorf("%s body %q leaked sensitive detail %q", tt.path, rec.Body.String(), tt.wantNoLeakText)
			}
			if fakeDB != nil {
				if fakeDB.called != tt.wantDBCalled {
					t.Errorf("dbHealth.CheckReady called = %v, want %v", fakeDB.called, tt.wantDBCalled)
				}
				if fakeDB.called {
					deadline, ok := fakeDB.gotCtx.Deadline()
					if !ok {
						t.Error("dbHealth.CheckReady context has no deadline, want readinessTimeout bound")
					} else if remaining := deadline.Sub(before); remaining <= 0 || remaining > readinessTimeout+time.Second {
						t.Errorf("dbHealth.CheckReady deadline offset = %v, want within (0, %v]", remaining, readinessTimeout)
					}
				}
			}
			if fc != nil && tt.path == "/readyz" {
				deadline, ok := fc.gotCtx.Deadline()
				if !ok {
					t.Error("WaitForCacheSync context has no deadline, want readinessTimeout bound")
				} else if remaining := deadline.Sub(before); remaining <= 0 || remaining > readinessTimeout+time.Second {
					t.Errorf("WaitForCacheSync deadline offset = %v, want within (0, %v]", remaining, readinessTimeout)
				}
			}
		})
	}
}

func boolPtr(b bool) *bool {
	return &b
}
