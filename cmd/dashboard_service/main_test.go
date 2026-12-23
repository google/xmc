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
	"crypto/rand"
	"crypto/rsa"
	"encoding/base64"
	"encoding/json"
	"errors"
	"maps"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"github.com/ClickHouse/clickhouse-go/v2/lib/driver"
	"github.com/golang-jwt/jwt/v5"
	"github.com/google/go-cmp/cmp"
	"github.com/grpc-ecosystem/grpc-gateway/v2/runtime"
	"google.golang.org/grpc"
	"google.golang.org/grpc/metadata"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"

	"xmanager_cloud/cmd/dashboard_service/server"
	"xmanager_cloud/internal/auth"
	"xmanager_cloud/internal/dashboard/dataengine"
	"xmanager_cloud/pkg/auth/jwks"
	"xmanager_cloud/pkg/auth/oauth2"
	xmcbigquery "xmanager_cloud/pkg/bigquery"
	bqconfig "xmanager_cloud/pkg/bigquery/componentconfig"
	"xmanager_cloud/pkg/clickhouse"
	"xmanager_cloud/pkg/clickhouse/componentconfig"
	"xmanager_cloud/pkg/components/crreader"
	"xmanager_cloud/pkg/components/crreader/crreadertest"
)

func TestSetupHTTPHandler(t *testing.T) {
	jwtSecret := "test-secret-12345678901234567890"
	authenticator := oauth2.NewAuthenticator(&oauth2.Config{
		JWTSecret:     jwtSecret,
		AllowedEmails: []string{"user@example.com"},
	})

	validToken, err := oauth2.GenerateSessionToken("user@example.com", "User", "", time.Hour, []byte(jwtSecret))
	if err != nil {
		t.Fatalf("GenerateSessionToken failed: %v", err)
	}

	dummyGWMux := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		w.Write([]byte(`{"dashboards": []}`))
	})

	tests := []struct {
		name           string
		path           string
		method         string
		authHeader     string
		cookie         *http.Cookie
		readinessCheck func(context.Context) error
		wantStatus     int
		wantBody       string
	}{
		{
			name:       "healthz probe returns OK without auth",
			path:       "/healthz",
			method:     http.MethodGet,
			wantStatus: http.StatusOK,
			wantBody:   "OK",
		},
		{
			name:       "readyz probe returns OK without auth and nil check",
			path:       "/readyz",
			method:     http.MethodGet,
			wantStatus: http.StatusOK,
			wantBody:   "OK",
		},
		{
			name:   "readyz probe returns OK with healthy check",
			path:   "/readyz",
			method: http.MethodGet,
			readinessCheck: func(ctx context.Context) error {
				return nil
			},
			wantStatus: http.StatusOK,
			wantBody:   "OK",
		},
		{
			name:   "readyz probe returns 503 with failing check",
			path:   "/readyz",
			method: http.MethodGet,
			readinessCheck: func(ctx context.Context) error {
				return errors.New("spanner connection refused")
			},
			wantStatus: http.StatusServiceUnavailable,
			wantBody:   "spanner connection refused",
		},
		{
			name:       "root fallback probe returns OK without auth",
			path:       "/",
			method:     http.MethodGet,
			wantStatus: http.StatusOK,
			wantBody:   "Dashboard service OK",
		},
		{
			name:       "unauthenticated request to API endpoint is rejected with 401",
			path:       "/v1/dashboards",
			method:     http.MethodGet,
			wantStatus: http.StatusUnauthorized,
		},
		{
			name:       "authenticated request with Bearer token passes to gateway",
			path:       "/v1/dashboards",
			method:     http.MethodGet,
			authHeader: "Bearer " + validToken,
			wantStatus: http.StatusOK,
			wantBody:   `{"dashboards": []}`,
		},
		{
			name:       "authenticated request with session cookie passes to gateway",
			path:       "/v1/dashboards",
			method:     http.MethodGet,
			cookie:     &http.Cookie{Name: "session_token", Value: validToken},
			wantStatus: http.StatusOK,
			wantBody:   `{"dashboards": []}`,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			handler := setupHTTPHandler(authenticator, dummyGWMux, tt.readinessCheck)

			req := httptest.NewRequest(tt.method, tt.path, nil)
			if tt.authHeader != "" {
				req.Header.Set("Authorization", tt.authHeader)
			}
			if tt.cookie != nil {
				req.AddCookie(tt.cookie)
			}
			rec := httptest.NewRecorder()

			handler.ServeHTTP(rec, req)

			if rec.Code != tt.wantStatus {
				t.Errorf("GET %s status = %d, want %d", tt.path, rec.Code, tt.wantStatus)
			}
			if tt.wantBody != "" && !strings.Contains(rec.Body.String(), tt.wantBody) {
				t.Errorf("GET %s body = %q, want containing %q", tt.path, rec.Body.String(), tt.wantBody)
			}
		})
	}
}

func TestSetupHTTPHandlerSecurityHeaders(t *testing.T) {
	mockAuthenticator := oauth2.NewAuthenticator(&oauth2.Config{
		MockAuth: true,
	})
	dummyGWMux := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	})

	handler := setupHTTPHandler(mockAuthenticator, dummyGWMux, nil)
	req := httptest.NewRequest(http.MethodGet, "/healthz", nil)
	rec := httptest.NewRecorder()

	handler.ServeHTTP(rec, req)

	if rec.Header().Get("X-Content-Type-Options") != "nosniff" {
		t.Errorf("Expected X-Content-Type-Options: nosniff, got %q", rec.Header().Get("X-Content-Type-Options"))
	}
	if rec.Header().Get("X-Frame-Options") != "DENY" {
		t.Errorf("Expected X-Frame-Options: DENY, got %q", rec.Header().Get("X-Frame-Options"))
	}
}

func TestIncomingHeaderMatcher_Propagation(t *testing.T) {
	mux := runtime.NewServeMux(runtime.WithIncomingHeaderMatcher(oauth2.IncomingHeaderMatcher))

	req := httptest.NewRequest(http.MethodGet, "/v1/dashboards", nil)
	req.Header.Set("x-goog-user-email", "test-user@google.com")
	req.Header.Set("x-goog-iap-jwt-assertion", "jwt-test-assertion")
	req.Header.Set("x-custom-unmatched-header", "drop-me")

	ctx, err := runtime.AnnotateIncomingContext(context.Background(), mux, req, "TestEndpoint")
	if err != nil {
		t.Fatalf("AnnotateIncomingContext failed: %v", err)
	}

	md, ok := metadata.FromIncomingContext(ctx)
	if !ok {
		t.Fatal("Expected metadata in context, got none")
	}

	if emails := md.Get("x-goog-user-email"); len(emails) != 1 || emails[0] != "test-user@google.com" {
		t.Errorf("Expected x-goog-user-email = %q, got %v", "test-user@google.com", emails)
	}

	if jwts := md.Get("x-goog-iap-jwt-assertion"); len(jwts) != 1 || jwts[0] != "jwt-test-assertion" {
		t.Errorf("Expected x-goog-iap-jwt-assertion = %q, got %v", "jwt-test-assertion", jwts)
	}

	if dropped := md.Get("x-custom-unmatched-header"); len(dropped) > 0 {
		t.Errorf("Expected x-custom-unmatched-header to be dropped, got %v", dropped)
	}
}

// stubClickHouseConn stands in for a reachable ClickHouse; the engine is never queried through it.
type stubClickHouseConn struct{}

func (stubClickHouseConn) Query(ctx context.Context, query string, args ...any) (driver.Rows, error) {
	return nil, errors.New("Query not implemented in stub")
}

func (stubClickHouseConn) QueryRow(ctx context.Context, query string, args ...any) driver.Row {
	return nil
}

func (stubClickHouseConn) Ping(ctx context.Context) error { return nil }

// departingClickHouseConn answers until down is set, standing in for a ClickHouse that goes away
// after the engine has already been built against it.
type departingClickHouseConn struct {
	stubClickHouseConn
	down bool
}

func (c *departingClickHouseConn) Ping(ctx context.Context) error {
	if c.down {
		return errors.New("connection refused")
	}
	return nil
}

// connectorReturning builds a connector that always reports the given outcome.
func connectorReturning(conn dataengine.ClickHouseConn, err error) dataengine.Connector {
	return func(ctx context.Context) (dataengine.ClickHouseConn, error) {
		return conn, err
	}
}

func TestInitDataEngine_SkippedWhenClickHouseIsNotConfigured(t *testing.T) {
	// Most deployments run without the metrics pipeline. They must not acquire a provider, or
	// readiness would hold every one of their pods out of the service endpoints.
	t.Setenv("CLICKHOUSE_DSN", "")
	t.Setenv("CLICKHOUSE_HOST", "")
	crreadertest.IsolateInvalidKubeconfig(t)

	if provider := initDataEngine(context.Background(), &server.Config{}); provider != nil {
		t.Errorf("initDataEngine() = %v, want nil when ClickHouse is not configured", provider)
	}
}

func TestInitDataEngine_SurvivesUnreachableClickHouse(t *testing.T) {
	// Port 1 refuses the connection immediately, standing in for a ClickHouse that the deployment
	// configured but that is not up yet. Startup must continue rather than fail fatally.
	t.Setenv("CLICKHOUSE_DSN", "")
	t.Setenv("CLICKHOUSE_HOST", "127.0.0.1")
	t.Setenv("CLICKHOUSE_PORT", "1")
	crreadertest.IsolateInvalidKubeconfig(t)

	provider := initDataEngine(context.Background(), &server.Config{})

	if provider == nil {
		t.Fatal("initDataEngine() = nil, want a provider that keeps retrying")
	}
}

func TestChartDataEngine_NilProviderStaysNilInterface(t *testing.T) {
	// A nil *Provider must not become a non-nil interface holding a nil pointer: the server's
	// "data engine is not configured" guard compares against nil, and would let the request through.
	// The variable is typed explicitly so that the comparison is the one the server actually makes.
	var got server.ChartDataEngine = chartDataEngine(nil)

	if got != nil {
		t.Errorf("chartDataEngine(nil) = %v, want a nil interface", got)
	}
}

func TestChartDataEngine_WrapsProvider(t *testing.T) {
	provider := dataengine.NewDynamicProvider(buildClickHouseResolver("", &lazyComponentGetter{}))

	got := chartDataEngine(provider)

	if got != provider {
		t.Errorf("chartDataEngine(provider) = %v, want the provider itself", got)
	}
}

func TestNewReadinessCheck_OmittedWithoutDependencies(t *testing.T) {
	if check := newReadinessCheck(nil, nil); check != nil {
		t.Error("newReadinessCheck(nil, nil) returned a check, want none")
	}
}

func TestNewReadinessCheck_FailsWhileTheDataEngineIsUnavailable(t *testing.T) {
	provider := dataengine.NewProvider(connectorReturning(nil, errors.New("clickhouse is down")))

	err := newReadinessCheck(nil, provider)(context.Background())

	if err == nil {
		t.Fatal("readiness check passed with an unavailable data engine, want an error")
	}
	if !strings.Contains(err.Error(), "chart data engine is unavailable") {
		t.Errorf("readiness check reported %q, want it to name the chart data engine", err)
	}
}

func TestNewReadinessCheck_PassesOnceTheDataEngineIsBuilt(t *testing.T) {
	provider := dataengine.NewProvider(connectorReturning(stubClickHouseConn{}, nil))

	if err := newReadinessCheck(nil, provider)(context.Background()); err != nil {
		t.Errorf("readiness check with a reachable ClickHouse returned %v, want nil", err)
	}
}

func TestNewReadinessCheck_FailsWhenClickHouseStopsAnswering(t *testing.T) {
	conn := &departingClickHouseConn{}
	check := newReadinessCheck(nil, dataengine.NewProvider(connectorReturning(conn, nil)))
	if err := check(context.Background()); err != nil {
		t.Fatalf("readiness check with a reachable ClickHouse returned %v, want nil", err)
	}

	// The engine is cached by that first check and is never rebuilt, so its mere existence stays
	// true after ClickHouse goes away. Only reaching the connection can tell the difference, and
	// without that the pod keeps reporting ready while every chart request fails.
	conn.down = true

	if err := check(context.Background()); err == nil {
		t.Error("readiness check passed after ClickHouse stopped answering, want an error")
	}
}

func TestInitXidClient(t *testing.T) {
	client, conn, err := initXidClient("localhost:8082")
	if err != nil {
		t.Fatalf("initXidClient failed: %v", err)
	}
	if client == nil {
		t.Fatal("expected non-nil XidServiceClient")
	}
	if conn != nil {
		_ = conn.Close()
	}
}

func TestGracefulShutdown_Signal(t *testing.T) {
	httpServer := &http.Server{
		Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.WriteHeader(http.StatusOK)
		}),
	}
	grpcServer := grpc.NewServer()

	quit := make(chan os.Signal, 1)
	errChan := make(chan error, 2)

	// Send signal immediately to trigger shutdown
	quit <- syscall.SIGTERM

	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()

	done := make(chan struct{})
	go func() {
		gracefulShutdown(ctx, httpServer, grpcServer, quit, errChan)
		close(done)
	}()

	select {
	case <-done:
		// Succeeded cleanly
	case <-time.After(3 * time.Second):
		t.Fatal("gracefulShutdown timed out on signal")
	}
}

func TestGracefulShutdown_ServerError(t *testing.T) {
	httpServer := &http.Server{
		Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.WriteHeader(http.StatusOK)
		}),
	}
	grpcServer := grpc.NewServer()

	quit := make(chan os.Signal, 1)
	errChan := make(chan error, 2)

	// Send error to trigger shutdown
	errChan <- errors.New("simulated fatal server error")

	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()

	done := make(chan struct{})
	go func() {
		gracefulShutdown(ctx, httpServer, grpcServer, quit, errChan)
		close(done)
	}()

	select {
	case <-done:
		// Succeeded cleanly
	case <-time.After(3 * time.Second):
		t.Fatal("gracefulShutdown timed out on error")
	}
}

type fakeReadinessChecker struct {
	err error
}

func (f fakeReadinessChecker) CheckReady(ctx context.Context) error {
	return f.err
}

func TestNewReadinessCheck_DatabaseCheck(t *testing.T) {
	ctx := context.Background()
	if err := newReadinessCheck(fakeReadinessChecker{}, nil)(ctx); err != nil {
		t.Errorf("newReadinessCheck(healthyDB, nil) = %v, want nil", err)
	}
	if err := newReadinessCheck(fakeReadinessChecker{err: errors.New("db down")}, nil)(ctx); err == nil {
		t.Fatal("newReadinessCheck(unhealthyDB, nil) = nil, want error")
	}
}

func TestResolveClickHouseWithSource(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 500*time.Millisecond)
	defer cancel()

	t.Run("surfaces component resolution error", func(t *testing.T) {
		resolve := resolveClickHouseWithSource(componentconfig.Source{
			Enabled: true,
			Getter:  &crreadertest.FakeGetter{Err: errors.New("rbac forbidden")},
		})
		if _, _, err := resolve(ctx); err == nil || !strings.Contains(err.Error(), "rbac forbidden") {
			t.Errorf("resolve() error = %v, want rbac forbidden", err)
		}
	})
}

func TestBuildClickHouseResolver_InvalidKubeconfigSurfacesErrorOnResolve(t *testing.T) {
	crreadertest.IsolateInvalidKubeconfig(t)

	resolve := buildClickHouseResolver("xmc", &lazyComponentGetter{})
	if _, _, err := resolve(context.Background()); err == nil {
		t.Errorf("resolve() with invalid kubeconfig succeeded, want error")
	}
}

func TestBuildClickHouseResolver_UsesCustomGetter(t *testing.T) {
	crreadertest.IsolateInvalidKubeconfig(t)

	pwFile := t.TempDir() + "/ch-pw"
	if err := os.WriteFile(pwFile, []byte("secret-pw\n"), 0600); err != nil {
		t.Fatalf("failed to write password file: %v", err)
	}
	t.Setenv("CLICKHOUSE_PASSWORD_FILE", pwFile)
	cr := &unstructured.Unstructured{
		Object: map[string]any{
			"spec": map[string]any{
				"enabled":    true,
				"parameters": map[string]any{"host": "127.0.0.1", "nativePort": "9000"},
			},
			"status": map[string]any{"state": "COMPONENT_STATE_ENABLED"},
		},
	}
	customGetter := &crreadertest.FakeGetter{Component: cr}

	resolve := buildClickHouseResolver("xmc", &lazyComponentGetter{getter: customGetter})
	fp, connect, err := resolve(context.Background())
	if err != nil {
		t.Fatalf("resolve() with customGetter error: %v", err)
	}
	if fp == "" || connect == nil {
		t.Errorf("resolve() returned fp=%q, connect=%v; want non-empty fp and non-nil connect", fp, connect)
	}

	// When CLICKHOUSE_PASSWORD_FILE is unset, lazySecretReader attempts K8s Secret initialization and surfaces kubeconfig error.
	t.Setenv("CLICKHOUSE_PASSWORD_FILE", "")
	if _, _, err := resolve(context.Background()); err == nil {
		t.Errorf("resolve() without password file and invalid kubeconfig succeeded, want secret reader init error")
	}

	// Verify lazySecretReader delegates when reader is pre-populated.
	lazy := &lazySecretReader{
		reader: &crreadertest.FakeSecretReader{
			Secrets: map[string]map[string]string{"xmc/ch": {"pw": "val"}},
		},
	}
	if got, err := lazy.GetSecretValue(context.Background(), "xmc", "ch", "pw"); err != nil || got != "val" {
		t.Errorf("lazy.GetSecretValue() = (%q, %v), want (\"val\", nil)", got, err)
	}
}

func TestClickHouseProviderRebuildsWhenComponentCRChanges(t *testing.T) {
	t.Setenv("CLICKHOUSE_PASSWORD_FILE", "")
	cr := &unstructured.Unstructured{
		Object: map[string]any{
			"apiVersion": "xmc.dev/v1alpha1",
			"kind":       "Component",
			"metadata":   map[string]any{"name": "clickhouse", "namespace": "xmc"},
			"spec": map[string]any{
				"enabled": true,
				"parameters": map[string]any{
					"defaultDatabase":   "analytics",
					"user":              "reader",
					"secretName":        "ch-secret",
					"secretPasswordKey": "clickhouse-password",
				},
			},
			"status": map[string]any{
				"state": "COMPONENT_STATE_ENABLED",
				"access": map[string]any{
					"envVars": map[string]any{
						"HOST": "ch-v1.xmc.svc.cluster.local",
						"PORT": "9000",
					},
				},
			},
		},
	}
	getter := &crreadertest.FakeGetter{Component: cr}
	secrets := &crreadertest.FakeSecretReader{
		Secrets: map[string]map[string]string{
			"xmc/ch-secret": {"clickhouse-password": "pw-1"},
		},
	}

	var dialedAddrs [][]string
	resolve := resolveClickHouseWithDialer(
		componentconfig.Source{Enabled: true, Namespace: "xmc", Getter: getter, Secrets: secrets},
		func(ctx context.Context, opts *clickhouse.Options) (dataengine.ClickHouseConn, error) {
			dialedAddrs = append(dialedAddrs, opts.Addr)
			return stubClickHouseConn{}, nil
		},
	)
	provider := dataengine.NewDynamicProvider(resolve, dataengine.WithRetryInterval(0))

	if err := provider.Ping(context.Background()); err != nil {
		t.Fatalf("initial Ping() error: %v", err)
	}
	if err := provider.Ping(context.Background()); err != nil {
		t.Fatalf("second Ping() with unchanged CR error: %v", err)
	}
	if diff := cmp.Diff([][]string{{"ch-v1.xmc.svc.cluster.local:9000"}}, dialedAddrs); diff != "" {
		t.Fatalf("dialedAddrs after unchanged Ping mismatch (-want +got):\n%s", diff)
	}

	if err := unstructured.SetNestedField(cr.Object, "ch-v2.xmc.svc.cluster.local", "status", "access", "envVars", "HOST"); err != nil {
		t.Fatalf("SetNestedField failed: %v", err)
	}
	if err := provider.Ping(context.Background()); err != nil {
		t.Fatalf("Ping() after CR update error: %v", err)
	}
	wantAddrs := [][]string{
		{"ch-v1.xmc.svc.cluster.local:9000"},
		{"ch-v2.xmc.svc.cluster.local:9000"},
	}
	if diff := cmp.Diff(wantAddrs, dialedAddrs); diff != "" {
		t.Errorf("dialedAddrs after CR update mismatch (-want +got):\n%s", diff)
	}
}

func TestIsClickHouseExpected(t *testing.T) {
	ctx := context.Background()

	t.Run("returns true when static environment is configured", func(t *testing.T) {
		t.Setenv("CLICKHOUSE_HOST", "127.0.0.1")
		if !isClickHouseExpected(ctx, "xmc", &lazyComponentGetter{}) {
			t.Errorf("isClickHouseExpected() = false, want true")
		}
	})

	t.Run("returns false when static env unset and kubeconfig unavailable", func(t *testing.T) {
		t.Setenv("CLICKHOUSE_HOST", "")
		t.Setenv("CLICKHOUSE_DSN", "")
		crreadertest.IsolateInvalidKubeconfig(t)
		if isClickHouseExpected(ctx, "xmc", &lazyComponentGetter{}) {
			t.Errorf("isClickHouseExpected() = true, want false")
		}
	})

	t.Run("returns false when CR is NotFound", func(t *testing.T) {
		t.Setenv("CLICKHOUSE_HOST", "")
		t.Setenv("CLICKHOUSE_DSN", "")
		getter := &crreadertest.FakeGetter{Err: apierrors.NewNotFound(schema.GroupResource{Group: "xmc.dev", Resource: "components"}, "clickhouse")}
		if isClickHouseExpected(ctx, "xmc", &lazyComponentGetter{getter: getter}) {
			t.Errorf("isClickHouseExpected() = true, want false")
		}
	})

	t.Run("returns false when CR is disabled", func(t *testing.T) {
		t.Setenv("CLICKHOUSE_HOST", "")
		t.Setenv("CLICKHOUSE_DSN", "")
		u := &unstructured.Unstructured{
			Object: map[string]any{
				"spec":   map[string]any{"enabled": false},
				"status": map[string]any{"state": "COMPONENT_STATE_DISABLED"},
			},
		}
		getter := &crreadertest.FakeGetter{Component: u}
		if isClickHouseExpected(ctx, "xmc", &lazyComponentGetter{getter: getter}) {
			t.Errorf("isClickHouseExpected() = true, want false")
		}
	})

	t.Run("returns true when CR is present and enabled", func(t *testing.T) {
		t.Setenv("CLICKHOUSE_HOST", "")
		t.Setenv("CLICKHOUSE_DSN", "")
		u := &unstructured.Unstructured{
			Object: map[string]any{
				"spec":   map[string]any{"enabled": true},
				"status": map[string]any{"state": "COMPONENT_STATE_ENABLED"},
			},
		}
		getter := &crreadertest.FakeGetter{Component: u}
		if !isClickHouseExpected(ctx, "xmc", &lazyComponentGetter{getter: getter}) {
			t.Errorf("isClickHouseExpected() = false, want true")
		}
	})
}

type countingComponentGetter struct {
	mu    sync.Mutex
	inner crreader.Getter
	calls map[string]int
}

func (c *countingComponentGetter) GetComponent(ctx context.Context, namespace, name string) (*unstructured.Unstructured, error) {
	c.mu.Lock()
	if c.calls == nil {
		c.calls = make(map[string]int)
	}
	c.calls[name]++
	c.mu.Unlock()
	return c.inner.GetComponent(ctx, namespace, name)
}

func (c *countingComponentGetter) Calls() map[string]int {
	c.mu.Lock()
	defer c.mu.Unlock()
	return maps.Clone(c.calls)
}

func TestInitDataEngineWithGetter_UnconfiguredReturnsNil(t *testing.T) {
	ctx := context.Background()
	t.Setenv("CLICKHOUSE_HOST", "")
	t.Setenv("CLICKHOUSE_DSN", "")
	t.Setenv("BIGQUERY_DATASET", "")
	t.Setenv("METRICS_STORE", "")
	serverCfg := &server.Config{
		ComponentsNamespace: "xmc",
	}
	getter := &countingComponentGetter{
		inner: &crreadertest.FakeGetter{Err: apierrors.NewNotFound(schema.GroupResource{Group: "xmc.dev", Resource: "components"}, "clickhouse")},
	}

	provider := initDataEngineWithGetter(ctx, serverCfg, getter)
	if provider != nil {
		t.Errorf("initDataEngineWithGetter() = %v, want nil", provider)
	}
	if diff := cmp.Diff(map[string]int{"clickhouse": 1, "bigquery": 1}, getter.Calls()); diff != "" {
		t.Errorf("startup GetComponent calls mismatch (-want +got):\n%s", diff)
	}
}

func TestInitDataEngineWithGetter_AutoDetectBigQueryComponentCR(t *testing.T) {
	ctx := context.Background()
	t.Setenv("CLICKHOUSE_HOST", "")
	t.Setenv("CLICKHOUSE_DSN", "")
	t.Setenv("BIGQUERY_DATASET", "")
	t.Setenv("BIGQUERY_PROJECT_ID", "")
	t.Setenv("GOOGLE_CLOUD_PROJECT", "")
	t.Setenv("METRICS_STORE", "")
	serverCfg := &server.Config{
		ComponentsNamespace: "xmc",
	}
	bqCR := &unstructured.Unstructured{
		Object: map[string]any{
			"spec":   map[string]any{"enabled": true},
			"status": map[string]any{"state": "COMPONENT_STATE_ENABLED"},
		},
	}
	getter := &countingComponentGetter{
		inner: &crreadertest.FakeGetter{Components: map[string]*unstructured.Unstructured{"bigquery": bqCR}},
	}

	provider := initDataEngineWithGetter(ctx, serverCfg, getter)
	if provider == nil {
		t.Fatal("initDataEngineWithGetter() = nil, want non-nil BigQuery provider")
	}
	defer provider.Close()
	if diff := cmp.Diff(map[string]int{"clickhouse": 1, "bigquery": 2}, getter.Calls()); diff != "" {
		t.Errorf("startup GetComponent calls mismatch (-want +got):\n%s", diff)
	}
}

func TestInitDataEngine_ForwardsProviderOptionsAcrossBranches(t *testing.T) {
	ctx := context.Background()
	t.Setenv("CLICKHOUSE_DSN", "")
	t.Setenv("CLICKHOUSE_HOST", "127.0.0.1")
	t.Setenv("CLICKHOUSE_PORT", "1")
	crreadertest.IsolateInvalidKubeconfig(t)
	var directOpt *dataengine.Provider
	direct := initDataEngine(ctx, &server.Config{}, func(p *dataengine.Provider) { directOpt = p })
	if direct == nil || directOpt != direct {
		t.Fatalf("initDataEngine() = %p (opt target %p), want same non-nil provider", direct, directOpt)
	}
	_ = direct.Close()

	enabledCR := &unstructured.Unstructured{Object: map[string]any{
		"spec":   map[string]any{"enabled": true},
		"status": map[string]any{"state": "COMPONENT_STATE_ENABLED"},
	}}
	for _, tc := range []struct {
		name, store, target string
	}{
		{"clickhouse", "", "clickhouse"},
		{"explicit bigquery", "bigquery", "bigquery"},
		{"auto-detect bigquery", "", "bigquery"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("CLICKHOUSE_HOST", "")
			t.Setenv("BIGQUERY_DATASET", "")
			t.Setenv("BIGQUERY_PROJECT_ID", "")
			t.Setenv("GOOGLE_CLOUD_PROJECT", "")
			t.Setenv("METRICS_STORE", "")
			getter := &countingComponentGetter{
				inner: &crreadertest.FakeGetter{Components: map[string]*unstructured.Unstructured{tc.target: enabledCR}},
			}
			var gotTarget *dataengine.Provider
			provider := initDataEngineWithGetter(ctx, &server.Config{ComponentsNamespace: "xmc", MetricsStore: tc.store}, getter,
				dataengine.WithRetryInterval(0), func(p *dataengine.Provider) { gotTarget = p })
			if provider == nil || gotTarget != provider {
				t.Fatalf("initDataEngineWithGetter() = %p (opt target %p), want same non-nil provider", provider, gotTarget)
			}
			defer provider.Close()
			before := getter.Calls()[tc.target]
			_, _ = provider.Engine(ctx)
			if after := getter.Calls()[tc.target]; after <= before {
				t.Errorf("Engine() GetComponent(%q) calls = %d after %d, want retry via forwarded WithRetryInterval(0)", tc.target, after, before)
			}
		})
	}
}

type stubBigQueryConn struct{ tableRef string }

func (s stubBigQueryConn) Query(context.Context, string, ...any) (xmcbigquery.Rows, error) {
	return nil, errors.New("not implemented")
}
func (s stubBigQueryConn) Ping(context.Context) error { return nil }
func (s stubBigQueryConn) TableRef() string           { return s.tableRef }
func (s stubBigQueryConn) Close() error               { return nil }

func TestBigQueryMetricsStoreSelectionAndBuilder(t *testing.T) {
	ctx := context.Background()
	for _, tc := range []struct {
		name, cfgVal, envVal, want string
		wantErr                    bool
	}{
		{"empty auto-detect", "", "", "", false},
		{"cfg clickhouse", "ClickHouse", "", "clickhouse", false},
		{"env bigquery fallback", "", "  BIGQUERY ", "bigquery", false},
		{"cfg overrides env", "bigquery", "clickhouse", "bigquery", false},
		{"invalid store", "postgres", "", "", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("METRICS_STORE", tc.envVal)
			got, err := resolveMetricsStore(&server.Config{MetricsStore: tc.cfgVal})
			if (err != nil) != tc.wantErr || got != tc.want {
				t.Errorf("resolveMetricsStore() = (%q, %v), want (%q, wantErr=%v)", got, err, tc.want, tc.wantErr)
			}
		})
	}

	t.Setenv("BIGQUERY_PROJECT_ID", "")
	t.Setenv("GOOGLE_CLOUD_PROJECT", "")
	t.Setenv("BIGQUERY_DATASET", "xmc_metrics")
	t.Setenv("BIGQUERY_TABLE", "xmc_metrics")
	staticSrc := bqconfig.Source{Enabled: false}
	if _, _, err := resolveBigQueryWithDialer(staticSrc, func(context.Context, *xmcbigquery.Options) (xmcbigquery.Conn, error) {
		return stubBigQueryConn{}, nil
	})(ctx); err == nil {
		t.Error("resolveBigQueryWithDialer() without project ID succeeded, want error")
	}
	staticWithProj := bqconfig.Source{Enabled: false, FallbackProjectID: "proj-1"}
	_, buildFail, err := resolveBigQueryWithDialer(staticWithProj, func(context.Context, *xmcbigquery.Options) (xmcbigquery.Conn, error) {
		return nil, errors.New("dial failed")
	})(ctx)
	if err != nil {
		t.Fatalf("resolveBigQueryWithDialer() error: %v", err)
	}
	if _, err := buildFail(ctx); err == nil {
		t.Error("buildFail() with failing dialer succeeded, want error")
	}
	_, buildOK, err := resolveBigQueryWithDialer(staticWithProj, func(_ context.Context, opts *xmcbigquery.Options) (xmcbigquery.Conn, error) {
		ref, _ := opts.TableRef()
		return stubBigQueryConn{tableRef: ref}, nil
	})(ctx)
	if err != nil {
		t.Fatalf("resolveBigQueryWithDialer() unexpected error: %v", err)
	}
	engine, err := buildOK(ctx)
	if err != nil {
		t.Fatalf("buildOK() unexpected error: %v", err)
	}
	_ = engine.Close()

	t.Setenv("CLICKHOUSE_HOST", "")
	t.Setenv("CLICKHOUSE_DSN", "")
	crreadertest.IsolateInvalidKubeconfig(t)
	if p := initDataEngineWithGetter(ctx, &server.Config{MetricsStore: "invalid"}, nil); p != nil {
		t.Errorf("initDataEngineWithGetter(invalid) = %v, want nil", p)
	}
	// Auto-detects BigQuery when ClickHouse is unconfigured and BIGQUERY_DATASET is set (project missing triggers non-fatal warm warning).
	if p := initDataEngineWithGetter(ctx, &server.Config{MetricsStore: ""}, nil); p == nil {
		t.Error("initDataEngineWithGetter(auto-detect BIGQUERY_DATASET) = nil, want non-nil provider")
	}
	if p := initDataEngineWithGetter(ctx, &server.Config{MetricsStore: "bigquery"}, nil); p == nil {
		t.Error("initDataEngineWithGetter(explicit bigquery) = nil, want non-nil provider")
	}
}

func TestBigQueryProviderRebuildsWhenComponentCRChanges(t *testing.T) {
	ctx := context.Background()
	t.Setenv("CLICKHOUSE_HOST", "")
	t.Setenv("CLICKHOUSE_DSN", "")
	t.Setenv("BIGQUERY_DATASET", "")
	t.Setenv("BIGQUERY_PROJECT_ID", "")
	t.Setenv("GOOGLE_CLOUD_PROJECT", "")
	crreadertest.IsolateInvalidKubeconfig(t)

	if _, _, err := buildBigQueryResolver("xmc", "proj-1", &lazyComponentGetter{})(ctx); err == nil {
		t.Error("buildBigQueryResolver() with invalid kubeconfig succeeded, want error")
	}
	if isBigQueryExpected(ctx, "xmc", &lazyComponentGetter{}) {
		t.Error("isBigQueryExpected() with invalid kubeconfig = true, want false")
	}

	cr := &unstructured.Unstructured{
		Object: map[string]any{
			"apiVersion": "xmc.dev/v1alpha1",
			"kind":       "Component",
			"metadata":   map[string]any{"name": "bigquery", "namespace": "xmc"},
			"spec":       map[string]any{"enabled": true, "parameters": map[string]any{"dataset": "ds_v1"}},
			"status": map[string]any{
				"state":  "COMPONENT_STATE_ENABLED",
				"access": map[string]any{"envVars": map[string]any{"PROJECT_ID": "proj-1", "DATASET": "ds_v1", "TABLE": "xmc_metrics"}},
			},
		},
	}
	getter := &crreadertest.FakeGetter{Components: map[string]*unstructured.Unstructured{"bigquery": cr}}
	lazyGetter := &lazyComponentGetter{getter: getter}
	if !isBigQueryExpected(ctx, "xmc", lazyGetter) {
		t.Error("isBigQueryExpected() with enabled Component/bigquery = false, want true")
	}
	if fp, build, err := buildBigQueryResolver("xmc", "proj-1", lazyGetter)(ctx); err != nil || fp == "" || build == nil {
		t.Fatalf("buildBigQueryResolver() = (%q, %v, %v), want non-empty fp and builder", fp, build, err)
	}

	var dialedRefs []string
	resolve := resolveBigQueryWithDialer(
		bqconfig.Source{Enabled: true, Namespace: "xmc", FallbackProjectID: "proj-1", Getter: getter},
		func(_ context.Context, opts *xmcbigquery.Options) (xmcbigquery.Conn, error) {
			ref, _ := opts.TableRef()
			dialedRefs = append(dialedRefs, ref)
			return stubBigQueryConn{tableRef: ref}, nil
		},
	)
	provider := dataengine.NewDynamicEngineProvider(resolve, dataengine.WithRetryInterval(0))
	defer provider.Close()

	if err := provider.Ping(ctx); err != nil {
		t.Fatalf("initial Ping() error: %v", err)
	}
	if err := provider.Ping(ctx); err != nil {
		t.Fatalf("unchanged Ping() error: %v", err)
	}
	_ = unstructured.SetNestedField(cr.Object, "ds_v2", "status", "access", "envVars", "DATASET")
	if err := provider.Ping(ctx); err != nil {
		t.Fatalf("Ping() after CR update error: %v", err)
	}
	wantRefs := []string{"`proj-1.ds_v1.xmc_metrics`", "`proj-1.ds_v2.xmc_metrics`"}
	if diff := cmp.Diff(wantRefs, dialedRefs); diff != "" {
		t.Errorf("dialedRefs mismatch (-want +got):\n%s", diff)
	}
}

func TestResolvers_FallBackToStaticEnvWhenKubeconfigUnavailable(t *testing.T) {
	ctx := context.Background()
	crreadertest.IsolateInvalidKubeconfig(t)

	t.Run("clickhouse static fallback", func(t *testing.T) {
		t.Setenv("CLICKHOUSE_HOST", "127.0.0.1")
		t.Setenv("CLICKHOUSE_PORT", "9000")
		fp, connect, err := buildClickHouseResolver("xmc", &lazyComponentGetter{})(ctx)
		if err != nil || fp == "" || connect == nil {
			t.Fatalf("buildClickHouseResolver() = (%q, %v, %v), want static fallback", fp, connect, err)
		}
	})

	t.Run("bigquery static fallback", func(t *testing.T) {
		t.Setenv("BIGQUERY_DATASET", "xmc_metrics")
		t.Setenv("BIGQUERY_TABLE", "xmc_metrics")
		fp, build, err := buildBigQueryResolver("xmc", "proj-1", &lazyComponentGetter{})(ctx)
		if err != nil || fp == "" || build == nil {
			t.Fatalf("buildBigQueryResolver() = (%q, %v, %v), want static fallback", fp, build, err)
		}
	})

	t.Run("Forbidden fails closed both without and with static env", func(t *testing.T) {
		forbiddenGetter := &crreadertest.FakeGetter{
			Err: apierrors.NewForbidden(schema.GroupResource{Group: "xmc.dev", Resource: "components"}, "clickhouse", errors.New("denied")),
		}
		lazyForbidden := &lazyComponentGetter{getter: forbiddenGetter}
		if !isComponentExpected(ctx, "xmc", "clickhouse", lazyForbidden) {
			t.Error("isComponentExpected() on Forbidden = false, want true")
		}

		// Without static env: RBAC Forbidden holds readiness closed rather than permanently returning nil provider.
		t.Setenv("CLICKHOUSE_HOST", "")
		t.Setenv("CLICKHOUSE_DSN", "")
		t.Setenv("BIGQUERY_DATASET", "")
		t.Setenv("METRICS_STORE", "")
		noStaticProvider := initDataEngineWithGetter(ctx, &server.Config{ComponentsNamespace: "xmc", ProjectID: "proj-1"}, forbiddenGetter)
		if noStaticProvider == nil {
			t.Fatal("initDataEngineWithGetter(Forbidden, no static env) = nil, want fail-closed provider")
		}
		defer noStaticProvider.Close()
		if err := newReadinessCheck(nil, noStaticProvider)(ctx); err == nil || !apierrors.IsForbidden(err) || !strings.Contains(err.Error(), "denied") {
			t.Errorf("newReadinessCheck(Forbidden, no static env) = %v, want Forbidden error", err)
		}

		// With static ClickHouse env: Forbidden surfaces RBAC error rather than silently using stale static options.
		t.Setenv("CLICKHOUSE_HOST", "127.0.0.1")
		t.Setenv("CLICKHOUSE_PORT", "9000")
		if _, _, err := buildClickHouseResolver("xmc", lazyForbidden)(ctx); err == nil || !apierrors.IsForbidden(err) || !strings.Contains(err.Error(), "denied") {
			t.Errorf("buildClickHouseResolver(Forbidden, static env) err = %v, want Forbidden error", err)
		}
		staticCHProvider := initDataEngineWithGetter(ctx, &server.Config{ComponentsNamespace: "xmc"}, forbiddenGetter)
		if staticCHProvider == nil {
			t.Fatal("initDataEngineWithGetter(Forbidden, static ClickHouse env) = nil, want provider")
		}
		defer staticCHProvider.Close()
		if err := newReadinessCheck(nil, staticCHProvider)(ctx); err == nil || !apierrors.IsForbidden(err) || !strings.Contains(err.Error(), "denied") {
			t.Errorf("newReadinessCheck(Forbidden, static ClickHouse env) = %v, want Forbidden error", err)
		}

		// With static BigQuery env: Forbidden surfaces RBAC error rather than silently using stale static options.
		t.Setenv("CLICKHOUSE_HOST", "")
		t.Setenv("BIGQUERY_DATASET", "xmc_metrics")
		t.Setenv("METRICS_STORE", "bigquery")
		if _, _, err := buildBigQueryResolver("xmc", "proj-1", lazyForbidden)(ctx); err == nil || !apierrors.IsForbidden(err) || !strings.Contains(err.Error(), "denied") {
			t.Errorf("buildBigQueryResolver(Forbidden, static env) err = %v, want Forbidden error", err)
		}
		staticBQProvider := initDataEngineWithGetter(ctx, &server.Config{ComponentsNamespace: "xmc", ProjectID: "proj-1", MetricsStore: "bigquery"}, forbiddenGetter)
		if staticBQProvider == nil {
			t.Fatal("initDataEngineWithGetter(Forbidden, static BigQuery env) = nil, want provider")
		}
		defer staticBQProvider.Close()
		if err := newReadinessCheck(nil, staticBQProvider)(ctx); err == nil || !apierrors.IsForbidden(err) || !strings.Contains(err.Error(), "denied") {
			t.Errorf("newReadinessCheck(Forbidden, static BigQuery env) = %v, want Forbidden error", err)
		}
	})

	t.Run("nil lazyComponentGetter guards do not panic", func(t *testing.T) {
		t.Setenv("CLICKHOUSE_HOST", "")
		t.Setenv("CLICKHOUSE_DSN", "")
		t.Setenv("BIGQUERY_DATASET", "")
		if isComponentExpected(ctx, "xmc", "clickhouse", nil) {
			t.Error("isComponentExpected(nil) = true, want false")
		}
		if _, _, err := buildClickHouseResolver("xmc", nil)(ctx); err == nil {
			t.Error("buildClickHouseResolver(nil) without static env succeeded, want error")
		}
		if _, _, err := buildBigQueryResolver("xmc", "proj-1", nil)(ctx); err == nil {
			t.Error("buildBigQueryResolver(nil) without static env succeeded, want error")
		}
		t.Setenv("CLICKHOUSE_HOST", "127.0.0.1")
		if _, connect, err := buildClickHouseResolver("xmc", nil)(ctx); err != nil || connect == nil {
			t.Errorf("buildClickHouseResolver(nil) static fallback = (%v, %v), want non-nil connector", connect, err)
		}
		t.Setenv("BIGQUERY_DATASET", "xmc_metrics")
		if _, build, err := buildBigQueryResolver("xmc", "proj-1", nil)(ctx); err != nil || build == nil {
			t.Errorf("buildBigQueryResolver(nil) static fallback = (%v, %v), want non-nil builder", build, err)
		}
	})

	t.Run("explicit clickhouse store disabled returns nil without probing bigquery", func(t *testing.T) {
		t.Setenv("CLICKHOUSE_HOST", "")
		t.Setenv("CLICKHOUSE_DSN", "")
		t.Setenv("BIGQUERY_DATASET", "")
		t.Setenv("METRICS_STORE", "clickhouse")
		chNotFound := &countingComponentGetter{
			inner: &crreadertest.FakeGetter{Err: apierrors.NewNotFound(schema.GroupResource{Group: "xmc.dev", Resource: "components"}, "clickhouse")},
		}
		if provider := initDataEngineWithGetter(ctx, &server.Config{ComponentsNamespace: "xmc", MetricsStore: "clickhouse"}, chNotFound); provider != nil {
			provider.Close()
			t.Fatalf("initDataEngineWithGetter(clickhouse unconfigured) = %v, want nil", provider)
		}
		if diff := cmp.Diff(map[string]int{"clickhouse": 1}, chNotFound.Calls()); diff != "" {
			t.Errorf("startup GetComponent calls mismatch (-want +got):\n%s", diff)
		}
	})
}

func TestInitAuthorizer_SecretlessAndJWKS(t *testing.T) {
	dummyADC := filepath.Join(t.TempDir(), "dummy-credentials.json")
	if err := os.WriteFile(dummyADC, []byte(`{"type": "service_account", "project_id": "dummy"}`), 0o600); err != nil {
		t.Fatalf("failed to write dummy ADC file: %v", err)
	}
	t.Setenv("GOOGLE_APPLICATION_CREDENTIALS", dummyADC)

	t.Run("fails in prod auth mode without valid ADC", func(t *testing.T) {
		_, err := initAuthorizer(t.Context(), &server.Config{IAPIssuer: auth.DefaultIAPIssuer}, &oauth2.Config{
			ClientID: "prod-client",
		}, auth.AdmitAll())
		if err == nil {
			t.Fatal("initAuthorizer() expected error in prod auth mode without valid ADC, got nil")
		}
	})

	t.Run("succeeds in non-prod auth mode without valid ADC", func(t *testing.T) {
		authorizer, err := initAuthorizer(t.Context(), &server.Config{IAPIssuer: auth.DefaultIAPIssuer}, &oauth2.Config{
			MockAuth: true,
		}, auth.AdmitAll())
		if err != nil {
			t.Fatalf("initAuthorizer() unexpected error in non-prod mode: %v", err)
		}
		if authorizer == nil {
			t.Fatal("initAuthorizer() returned nil authorizer")
		}
	})

	privKey, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatalf("rsa.GenerateKey() failed: %v", err)
	}
	const kid = "test-kid"
	jwk := jwks.JWK{
		Kty: "RSA",
		Alg: "RS256",
		Use: "sig",
		Kid: kid,
		N:   base64.RawURLEncoding.EncodeToString(privKey.PublicKey.N.Bytes()),
		E:   base64.RawURLEncoding.EncodeToString([]byte{1, 0, 1}),
	}
	signToken := func(t *testing.T, issuer, aud string) string {
		t.Helper()
		tok := jwt.NewWithClaims(jwt.SigningMethodRS256, &jwks.Claims{
			Email:         "dex-user@example.com",
			EmailVerified: true,
			RegisteredClaims: jwt.RegisteredClaims{
				Issuer:    issuer,
				Audience:  jwt.ClaimStrings{aud},
				Subject:   "dex-sub",
				ExpiresAt: jwt.NewNumericDate(time.Now().Add(time.Hour)),
				IssuedAt:  jwt.NewNumericDate(time.Now().Add(-time.Minute)),
			},
		})
		tok.Header["kid"] = kid
		signed, err := tok.SignedString(privKey)
		if err != nil {
			t.Fatalf("SignedString() failed: %v", err)
		}
		return signed
	}

	t.Run("wires custom IAPIssuer and JWKS validator", func(t *testing.T) {
		mux := http.NewServeMux()
		mux.HandleFunc("/keys", func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(jwks.JWKS{Keys: []jwks.JWK{jwk}})
		})
		srv := httptest.NewServer(mux)
		defer srv.Close()

		issuer := srv.URL
		const clientID = "dex-client-id"
		for _, tc := range []struct {
			name    string
			jwksURL string
		}{
			{name: "explicit JWKSURL", jwksURL: issuer + "/keys"},
			{name: "OIDCIssuerURL fallback", jwksURL: ""},
		} {
			t.Run(tc.name, func(t *testing.T) {
				authorizer, err := initAuthorizer(t.Context(), &server.Config{
					IAPIssuer: issuer,
					JWKSURL:   tc.jwksURL,
				}, &oauth2.Config{
					ClientID:      clientID,
					OIDCIssuerURL: issuer + "/",
				}, auth.AdmitAll())
				if err != nil {
					t.Fatalf("initAuthorizer() unexpected error: %v", err)
				}
				ctx := metadata.NewIncomingContext(t.Context(), metadata.Pairs("authorization", "Bearer "+signToken(t, issuer, clientID)))
				email, _, err := authorizer.AuthenticateUserFromContext(ctx)
				if err != nil {
					t.Fatalf("AuthenticateUserFromContext() error = %v, want nil", err)
				}
				if email != "dex-user@example.com" {
					t.Errorf("AuthenticateUserFromContext() email = %q, want %q", email, "dex-user@example.com")
				}
			})
		}
	})

	t.Run("skips JWKS validator when no allowed audiences are configured", func(t *testing.T) {
		var fetched atomic.Bool
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			fetched.Store(true)
			w.WriteHeader(http.StatusInternalServerError)
		}))
		defer srv.Close()

		authorizer, err := initAuthorizer(t.Context(), &server.Config{
			IAPIssuer: srv.URL,
			JWKSURL:   srv.URL + "/keys",
		}, &oauth2.Config{
			MockAuth:      true,
			OIDCIssuerURL: srv.URL,
		}, auth.AdmitAll())
		if err != nil {
			t.Fatalf("initAuthorizer() unexpected error: %v", err)
		}
		ctx := metadata.NewIncomingContext(t.Context(), metadata.Pairs("authorization", "Bearer "+signToken(t, srv.URL, "some-client")))
		if _, _, err := authorizer.AuthenticateUserFromContext(ctx); err == nil {
			t.Fatal("AuthenticateUserFromContext() expected error with no JWKS validator, got nil")
		}
		if fetched.Load() {
			t.Error("unexpected JWKS fetch when no allowed audiences are configured")
		}
	})
}
