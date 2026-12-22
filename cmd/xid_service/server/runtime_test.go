// Copyright 2025 Google LLC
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

package server

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"testing"

	"xmanager_cloud/cmd/xid_service/config"
	authz "xmanager_cloud/internal/auth"
	"xmanager_cloud/internal/storage/dbconfig"
	dbfactory "xmanager_cloud/internal/storage/factory"
	oauth "xmanager_cloud/pkg/auth/oauth2"
)

func TestRuntimeServer_Close(t *testing.T) {
	t.Parallel()

	t.Run("nil cleanup returns nil", func(t *testing.T) {
		t.Parallel()
		rs := &RuntimeServer{}
		if err := rs.Close(); err != nil {
			t.Errorf("Close() = %v, want nil", err)
		}
	})

	t.Run("nil RuntimeServer returns nil", func(t *testing.T) {
		t.Parallel()
		var rs *RuntimeServer
		if err := rs.Close(); err != nil {
			t.Errorf("Close() = %v, want nil", err)
		}
	})

	t.Run("cleanup called and returns error", func(t *testing.T) {
		t.Parallel()
		expectedErr := errors.New("cleanup error")
		rs := &RuntimeServer{
			cleanup: func() error {
				return expectedErr
			},
		}
		if err := rs.Close(); !errors.Is(err, expectedErr) {
			t.Errorf("Close() = %v, want %v", err, expectedErr)
		}
	})

	t.Run("idempotent close", func(t *testing.T) {
		t.Parallel()
		var callCount int
		expectedErr := errors.New("idempotent cleanup error")
		rs := &RuntimeServer{
			cleanup: func() error {
				callCount++
				return expectedErr
			},
		}
		if err := rs.Close(); !errors.Is(err, expectedErr) {
			t.Errorf("first Close() = %v, want %v", err, expectedErr)
		}
		if err := rs.Close(); !errors.Is(err, expectedErr) {
			t.Errorf("second Close() = %v, want %v", err, expectedErr)
		}
		if callCount != 1 {
			t.Errorf("cleanup callCount = %d, want 1", callCount)
		}
	})

	t.Run("concurrent close", func(t *testing.T) {
		t.Parallel()
		var callCount int
		expectedErr := errors.New("concurrent cleanup error")
		rs := &RuntimeServer{
			cleanup: func() error {
				callCount++
				return expectedErr
			},
		}
		const goroutines = 10
		errChan := make(chan error, goroutines)
		for i := 0; i < goroutines; i++ {
			go func() {
				errChan <- rs.Close()
			}()
		}
		for i := 0; i < goroutines; i++ {
			if err := <-errChan; !errors.Is(err, expectedErr) {
				t.Errorf("concurrent Close() = %v, want %v", err, expectedErr)
			}
		}
		if callCount != 1 {
			t.Errorf("cleanup callCount = %d, want 1", callCount)
		}
	})

	t.Run("multiple cleanup errors joined", func(t *testing.T) {
		t.Parallel()
		err1 := errors.New("cleanup error 1")
		err2 := errors.New("cleanup error 2")
		cleanups := []func() error{
			func() error { return err1 },
			func() error { return err2 },
		}
		cleanup := func() error {
			var errs []error
			for i := len(cleanups) - 1; i >= 0; i-- {
				if err := cleanups[i](); err != nil {
					errs = append(errs, err)
				}
			}
			return errors.Join(errs...)
		}
		rs := &RuntimeServer{cleanup: cleanup}
		err := rs.Close()
		if !errors.Is(err, err1) || !errors.Is(err, err2) {
			t.Errorf("Close() = %v, want joined error containing %v and %v", err, err1, err2)
		}
	})
}

func TestNewRuntimeServer_Validation(t *testing.T) {
	t.Parallel()

	t.Run("nil config", func(t *testing.T) {
		t.Parallel()
		rs, err := NewRuntimeServer(context.Background(), nil, dbconfig.Config{}, nil)
		if rs != nil || err == nil {
			t.Errorf("NewRuntimeServer(nil, nil) = (%v, %v), want (nil, error)", rs, err)
		}
	})

	t.Run("nil oauth config", func(t *testing.T) {
		t.Parallel()
		rs, err := NewRuntimeServer(context.Background(), &config.Config{}, dbconfig.Config{}, nil)
		if rs != nil || err == nil {
			t.Errorf("NewRuntimeServer(cfg, nil) = (%v, %v), want (nil, error)", rs, err)
		}
	})

	t.Run("invalid spanner database name returns error", func(t *testing.T) {
		t.Parallel()
		cfg := &config.Config{
			QuotaProjectID: "test-proj",
		}
		dbCfg := dbconfig.Config{
			Backend: dbconfig.BackendSpanner,
			Spanner: dbconfig.Spanner{XidDatabase: "invalid-database-name", QuotaProjectID: "test-proj"},
		}
		oauthCfg := &oauth.Config{
			ClientID:  "test-client-id",
			JWTSecret: "test-secret",
		}
		rs, err := NewRuntimeServer(context.Background(), cfg, dbCfg, oauthCfg)
		if rs != nil || err == nil {
			t.Errorf("NewRuntimeServer(invalidDbName) = (%v, %v), want (nil, error)", rs, err)
		}
	})

	t.Run("unset xid database returns error", func(t *testing.T) {
		t.Parallel()
		dbCfg := dbconfig.Config{Backend: dbconfig.BackendSpanner}
		oauthCfg := &oauth.Config{
			ClientID:  "test-client-id",
			JWTSecret: "test-secret",
		}
		rs, err := NewRuntimeServer(context.Background(), &config.Config{}, dbCfg, oauthCfg)
		if rs != nil || err == nil {
			t.Errorf("NewRuntimeServer(unsetXidDatabase) = (%v, %v), want (nil, error)", rs, err)
		}
	})
}

func TestRuntimeServer_HealthCheckers(t *testing.T) {
	t.Parallel()

	t.Run("nil RuntimeServer returns nil checkers", func(t *testing.T) {
		t.Parallel()
		var rs *RuntimeServer
		db := rs.HealthCheckers()
		if db != nil {
			t.Errorf("HealthCheckers() on nil RuntimeServer = %v, want nil", db)
		}
	})

	t.Run("nil store returns nil checkers", func(t *testing.T) {
		t.Parallel()
		rs := &RuntimeServer{}
		db := rs.HealthCheckers()
		if db != nil {
			t.Errorf("HealthCheckers() on RuntimeServer with nil store = %v, want nil", db)
		}
	})

	t.Run("non-nil storage returns checkers", func(t *testing.T) {
		t.Parallel()
		rs := &RuntimeServer{
			dbHealth: &dbfactory.Storage{},
		}
		db := rs.HealthCheckers()
		if db == nil {
			t.Error("HealthCheckers() on RuntimeServer with non-nil store returned nil, want non-nil")
		}
	})
}

func TestInitAuth_Secretless(t *testing.T) {
	dummyADC := filepath.Join(t.TempDir(), "dummy-credentials.json")
	if err := os.WriteFile(dummyADC, []byte(`{"type": "service_account", "project_id": "dummy"}`), 0o600); err != nil {
		t.Fatalf("failed to write dummy ADC file: %v", err)
	}
	t.Setenv("GOOGLE_APPLICATION_CREDENTIALS", dummyADC)

	cfg := &config.Config{
		IAPIssuer:    authz.DefaultIAPIssuer,
		HTTPAudience: "http-aud",
		GRPCAudience: "grpc-aud",
	}

	t.Run("fails in prod auth mode without valid ADC", func(t *testing.T) {
		_, err := initAuth(t.Context(), cfg, &oauth.Config{ClientID: "prod-client"}, authz.AdmitAll())
		if err == nil {
			t.Fatal("initAuth() expected error in prod auth mode without valid ADC, got nil")
		}
	})

	t.Run("succeeds in non-prod auth mode without valid ADC", func(t *testing.T) {
		authorizer, err := initAuth(t.Context(), cfg, &oauth.Config{MockAuth: true}, authz.AdmitAll())
		if err != nil {
			t.Fatalf("initAuth() unexpected error in non-prod mode: %v", err)
		}
		if authorizer == nil {
			t.Fatal("initAuth() returned nil authorizer")
		}
	})
}
