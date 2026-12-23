// Copyright 2025 Google LLC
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
	"bytes"
	"context"
	"log/slog"
	"os"
	"strings"
	"testing"
	"time"

	"xmanager_cloud/cmd/reconciler/hypercomputeclient"
	"xmanager_cloud/internal/logging"
)

// TestNewMLRunCreatorReturnsNilInterfaceOnError guards against the typed-nil
// interface pitfall: when client construction fails, newMLRunCreator must yield
// a genuine nil MLRunCreator interface. Otherwise a non-nil interface wrapping a
// nil *ControlPlaneClient would defeat the reconciler's nil check and panic on
// CreateMLRun.
func TestNewMLRunCreatorReturnsNilInterfaceOnError(t *testing.T) {
	tests := []struct {
		name        string
		environment string
	}{
		{name: "invalid environment", environment: "not-a-real-env"},
		{name: "empty environment", environment: ""},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			// An invalid environment makes NewControlPlaneClient fail before it
			// needs ambient credentials, exercising the failure path hermetically.
			got := newMLRunCreator(context.Background(), "test-project", tc.environment, "us-central1", "")
			if got != nil {
				t.Errorf("newMLRunCreator() = %v, want nil interface on init failure", got)
			}
		})
	}
}

func TestNewMLRunCreatorDisabledOffGCP(t *testing.T) {
	tests := []struct {
		name        string
		projectID   string
		environment string
	}{
		{name: "empty_project_id", projectID: "", environment: "prod"},
		{name: "placeholder_project_id", projectID: "YOUR_GCP_PROJECT_ID", environment: "prod"},
		{name: "empty_environment", projectID: "real-project", environment: ""},
		{name: "disabled_environment_lowercase", projectID: "real-project", environment: "disabled"},
		{name: "disabled_environment_uppercase", projectID: "real-project", environment: "DISABLED"},
		{name: "whitespace_only_project_id", projectID: "   ", environment: "prod"},
		{name: "whitespace_padded_placeholder_project_id", projectID: "  YOUR_GCP_PROJECT_ID  ", environment: "prod"},
		{name: "whitespace_padded_disabled_environment", projectID: "real-project", environment: "  disabled  "},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			var logBuf bytes.Buffer
			ctx := logging.WithLogger(context.Background(), slog.New(slog.NewTextHandler(&logBuf, &slog.HandlerOptions{Level: slog.LevelInfo})))

			got := newMLRunCreator(ctx, tc.projectID, tc.environment, "us-central1", "mlrun-sa@example.iam.gserviceaccount.com")
			if got != nil {
				t.Fatalf("newMLRunCreator() = %v, want nil interface when disabled", got)
			}
			logOut := logBuf.String()
			if !strings.Contains(logOut, "level=INFO") || !strings.Contains(logOut, "MLRun client disabled") {
				t.Errorf("expected INFO log for disabled MLRun client, got %q", logOut)
			}
			if strings.Contains(logOut, "level=ERROR") {
				t.Errorf("expected no ERROR logs when MLRun client is disabled, got %q", logOut)
			}
		})
	}
}

func TestNewMLRunCreatorTrimsArguments(t *testing.T) {
	orig := newControlPlaneClient
	t.Cleanup(func() { newControlPlaneClient = orig })

	var gotProject, gotEnv, gotLocation string
	var gotOptsLen int
	wantClient := &hypercomputeclient.ControlPlaneClient{}
	newControlPlaneClient = func(_ context.Context, projectID, environment, location string, opts ...hypercomputeclient.Option) (*hypercomputeclient.ControlPlaneClient, error) {
		gotProject = projectID
		gotEnv = environment
		gotLocation = location
		gotOptsLen = len(opts)
		return wantClient, nil
	}

	got := newMLRunCreator(context.Background(), "  my-proj  ", "  prod  ", "  us-central1  ", "   ")
	if got != wantClient {
		t.Fatalf("newMLRunCreator() = %v, want %v", got, wantClient)
	}
	if gotProject != "my-proj" || gotEnv != "prod" || gotLocation != "us-central1" || gotOptsLen != 0 {
		t.Errorf("newControlPlaneClient called with (%q, %q, %q, opts=%d), want (%q, %q, %q, opts=0)",
			gotProject, gotEnv, gotLocation, gotOptsLen, "my-proj", "prod", "us-central1")
	}
}

func TestLoadConfig(t *testing.T) {
	t.Setenv("quota_project_id", "")
	if err := os.Unsetenv("quota_project_id"); err != nil {
		t.Fatalf("os.Unsetenv(quota_project_id) failed: %v", err)
	}
	t.Cleanup(registerConfigs)
	registerConfigs()

	cfg := Load()
	if cfg.QuotaProjectID != "" {
		t.Errorf("Load().QuotaProjectID = %q, want empty string", cfg.QuotaProjectID)
	}
	if cfg.MetricsPort != 8082 {
		t.Errorf("Load().MetricsPort = %d, want 8082", cfg.MetricsPort)
	}
	if cfg.ReconciliationTimeout != 2*time.Minute {
		t.Errorf("Load().ReconciliationTimeout = %v, want %v", cfg.ReconciliationTimeout, 2*time.Minute)
	}
}
