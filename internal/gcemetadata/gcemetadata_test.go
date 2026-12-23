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

package gcemetadata

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/google/go-cmp/cmp"
	"xmanager_cloud/internal/logging"
)

func clearEnv(t *testing.T) {
	t.Helper()
	envVars := []string{
		"XMC_PROJECT_ID",
		"GCP_PROJECT_ID",
		"XMC_CLUSTER_NAME",
		"CLUSTER_NAME",
		"XMC_CLUSTER_LOCATION",
		"CLUSTER_LOCATION",
	}
	for _, k := range envVars {
		t.Setenv(k, "")
	}
}

func stubMetadataFuncs(
	t *testing.T,
	onGCE func(context.Context) bool,
	projectID func(context.Context) (string, error),
	instanceAttr func(context.Context, string) (string, error),
) {
	t.Helper()
	origOnGCE := onGCEWithContext
	origProjectID := getProjectID
	origInstanceAttr := getInstanceAttr
	t.Cleanup(func() {
		onGCEWithContext = origOnGCE
		getProjectID = origProjectID
		getInstanceAttr = origInstanceAttr
	})
	if onGCE != nil {
		onGCEWithContext = onGCE
	}
	if projectID != nil {
		getProjectID = projectID
	}
	if instanceAttr != nil {
		getInstanceAttr = instanceAttr
	}
}

func TestGet_FromEnvironment(t *testing.T) {
	tests := []struct {
		name   string
		envMap map[string]string
		want   Metadata
	}{
		{
			name: "all_primary_xmc_env_vars",
			envMap: map[string]string{
				"XMC_PROJECT_ID":       "my-xmc-proj",
				"XMC_CLUSTER_NAME":     "my-xmc-cluster",
				"XMC_CLUSTER_LOCATION": "us-central1-c",
			},
			want: Metadata{
				ProjectID:   "my-xmc-proj",
				Location:    "us-central1-c",
				ClusterName: "my-xmc-cluster",
			},
		},
		{
			name: "all_fallback_gcp_env_vars",
			envMap: map[string]string{
				"GCP_PROJECT_ID":   "my-gcp-proj",
				"CLUSTER_NAME":     "my-gcp-cluster",
				"CLUSTER_LOCATION": "europe-west4-a",
			},
			want: Metadata{
				ProjectID:   "my-gcp-proj",
				Location:    "europe-west4-a",
				ClusterName: "my-gcp-cluster",
			},
		},
		{
			name: "mixed_primary_and_fallback_env_vars",
			envMap: map[string]string{
				"XMC_PROJECT_ID":   "my-xmc-proj",
				"CLUSTER_NAME":     "fallback-cluster",
				"CLUSTER_LOCATION": "us-east1-d",
			},
			want: Metadata{
				ProjectID:   "my-xmc-proj",
				Location:    "us-east1-d",
				ClusterName: "fallback-cluster",
			},
		},
		{
			name: "primary_takes_precedence_over_fallback",
			envMap: map[string]string{
				"XMC_PROJECT_ID":       "primary-proj",
				"GCP_PROJECT_ID":       "fallback-proj",
				"XMC_CLUSTER_NAME":     "primary-cluster",
				"CLUSTER_NAME":         "fallback-cluster",
				"XMC_CLUSTER_LOCATION": "primary-loc",
				"CLUSTER_LOCATION":     "fallback-loc",
			},
			want: Metadata{
				ProjectID:   "primary-proj",
				Location:    "primary-loc",
				ClusterName: "primary-cluster",
			},
		},
		{
			name: "whitespace_trimmed_and_whitespace_primary_uses_fallback",
			envMap: map[string]string{
				"XMC_PROJECT_ID":       "   ",
				"GCP_PROJECT_ID":       "  fallback-proj  ",
				"XMC_CLUSTER_NAME":     "\tprimary-cluster\n",
				"CLUSTER_NAME":         "fallback-cluster",
				"XMC_CLUSTER_LOCATION": " ",
				"CLUSTER_LOCATION":     "  fallback-loc ",
			},
			want: Metadata{
				ProjectID:   "fallback-proj",
				Location:    "fallback-loc",
				ClusterName: "primary-cluster",
			},
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			clearEnv(t)
			for k, v := range tc.envMap {
				t.Setenv(k, v)
			}
			stubMetadataFuncs(
				t,
				func(context.Context) bool {
					t.Fatal("onGCEWithContext should not be called when all env vars are set")
					return false
				},
				func(context.Context) (string, error) {
					t.Fatal("getProjectID should not be called when all env vars are set")
					return "", nil
				},
				func(context.Context, string) (string, error) {
					t.Fatal("getInstanceAttr should not be called when all env vars are set")
					return "", nil
				},
			)

			got, err := Get(context.Background())
			if err != nil {
				t.Fatalf("Get() unexpected error = %v", err)
			}
			if diff := cmp.Diff(tc.want, got); diff != "" {
				t.Errorf("Get() mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

func TestGet_OffGCE(t *testing.T) {
	tests := []struct {
		name   string
		envMap map[string]string
		want   Metadata
	}{
		{
			name:   "all_env_vars_missing_returns_empty_metadata",
			envMap: map[string]string{},
			want:   Metadata{},
		},
		{
			name: "cluster_name_and_location_without_project_id",
			envMap: map[string]string{
				"XMC_CLUSTER_NAME":     "onprem-cluster",
				"XMC_CLUSTER_LOCATION": "dc-east-1",
			},
			want: Metadata{
				ClusterName: "onprem-cluster",
				Location:    "dc-east-1",
			},
		},
		{
			name: "only_cluster_name_set",
			envMap: map[string]string{
				"XMC_CLUSTER_NAME": "kind-dev",
			},
			want: Metadata{
				ClusterName: "kind-dev",
			},
		},
		{
			name: "all_whitespace_env_vars_do_not_bypass_probe",
			envMap: map[string]string{
				"XMC_PROJECT_ID":       "   ",
				"XMC_CLUSTER_NAME":     "\t",
				"XMC_CLUSTER_LOCATION": "\n ",
			},
			want: Metadata{},
		},
	}

	if probeTimeout <= 5*time.Second {
		t.Fatalf("probeTimeout = %v, want > 5s to cover metadata SDK tryHarder window", probeTimeout)
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			clearEnv(t)
			for k, v := range tc.envMap {
				t.Setenv(k, v)
			}

			var probeHadDeadline bool
			stubMetadataFuncs(
				t,
				func(ctx context.Context) bool {
					_, probeHadDeadline = ctx.Deadline()
					return false
				},
				func(context.Context) (string, error) {
					t.Fatal("getProjectID should not be called when off GCE")
					return "", nil
				},
				func(context.Context, string) (string, error) {
					t.Fatal("getInstanceAttr should not be called when off GCE")
					return "", nil
				},
			)

			var logBuf bytes.Buffer
			ctx := logging.WithLogger(context.Background(), slog.New(slog.NewTextHandler(&logBuf, &slog.HandlerOptions{Level: slog.LevelWarn})))

			got, err := Get(ctx)
			if err != nil {
				t.Fatalf("Get() off GCE unexpected error = %v", err)
			}
			if !probeHadDeadline {
				t.Error("onGCEWithContext did not receive a bounded context deadline")
			}
			if diff := cmp.Diff(tc.want, got); diff != "" {
				t.Errorf("Get() mismatch (-want +got):\n%s", diff)
			}
			logOut := logBuf.String()
			if !strings.Contains(logOut, "Not running on GCE") || !strings.Contains(logOut, "XMC_CLUSTER_NAME") {
				t.Errorf("expected off-GCE warning mentioning XMC_CLUSTER_NAME, got %q", logOut)
			}
		})
	}
}

func TestGet_OnGCE_FetchesMissingFields(t *testing.T) {
	tests := []struct {
		name      string
		envMap    map[string]string
		want      Metadata
		wantCalls []string
	}{
		{
			name:   "all_missing_fetches_all_three",
			envMap: map[string]string{},
			want: Metadata{
				ProjectID:   "gce-proj",
				ClusterName: "gke-cluster",
				Location:    "us-central1",
			},
			wantCalls: []string{"project-id", "cluster-name", "cluster-location"},
		},
		{
			name: "fetches_only_missing_project_id",
			envMap: map[string]string{
				"XMC_CLUSTER_NAME":     "env-cluster",
				"XMC_CLUSTER_LOCATION": "env-loc",
			},
			want: Metadata{
				ProjectID:   "gce-proj",
				ClusterName: "env-cluster",
				Location:    "env-loc",
			},
			wantCalls: []string{"project-id"},
		},
		{
			name: "fetches_only_missing_cluster_and_location",
			envMap: map[string]string{
				"XMC_PROJECT_ID": "env-proj",
			},
			want: Metadata{
				ProjectID:   "env-proj",
				ClusterName: "gke-cluster",
				Location:    "us-central1",
			},
			wantCalls: []string{"cluster-name", "cluster-location"},
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			clearEnv(t)
			for k, v := range tc.envMap {
				t.Setenv(k, v)
			}

			var calls []string
			stubMetadataFuncs(
				t,
				func(context.Context) bool { return true },
				func(ctx context.Context) (string, error) {
					if _, ok := ctx.Deadline(); !ok {
						t.Error("getProjectID did not receive a bounded context deadline")
					}
					calls = append(calls, "project-id")
					return "gce-proj", nil
				},
				func(ctx context.Context, attr string) (string, error) {
					if _, ok := ctx.Deadline(); !ok {
						t.Errorf("getInstanceAttr(%q) did not receive a bounded context deadline", attr)
					}
					calls = append(calls, attr)
					switch attr {
					case "cluster-name":
						return "gke-cluster", nil
					case "cluster-location":
						return "us-central1", nil
					default:
						return "", errors.New("unexpected attribute")
					}
				},
			)

			got, err := Get(context.Background())
			if err != nil {
				t.Fatalf("Get() unexpected error = %v", err)
			}
			if diff := cmp.Diff(tc.want, got); diff != "" {
				t.Errorf("Get() mismatch (-want +got):\n%s", diff)
			}
			if diff := cmp.Diff(tc.wantCalls, calls); diff != "" {
				t.Errorf("metadata calls mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

func TestGet_OnGCE_FailsFastOnErrorAndTimeout(t *testing.T) {
	tests := []struct {
		name             string
		envMap           map[string]string
		projectErr       error
		attrErrs         map[string]error
		wantErrSubstring string
	}{
		{
			name:             "project_id_error",
			envMap:           map[string]string{},
			projectErr:       errors.New("metadata unreachable"),
			wantErrSubstring: "failed to get Project ID from metadata",
		},
		{
			name: "cluster_name_error",
			envMap: map[string]string{
				"XMC_PROJECT_ID":       "my-proj",
				"XMC_CLUSTER_LOCATION": "us-central1-a",
			},
			attrErrs:         map[string]error{"cluster-name": errors.New("404 not found")},
			wantErrSubstring: "failed to get cluster-name from metadata",
		},
		{
			name: "cluster_location_error",
			envMap: map[string]string{
				"XMC_PROJECT_ID":   "my-proj",
				"XMC_CLUSTER_NAME": "my-cluster",
			},
			attrErrs:         map[string]error{"cluster-location": errors.New("503 unavailable")},
			wantErrSubstring: "failed to get cluster-location from metadata",
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			clearEnv(t)
			for k, v := range tc.envMap {
				t.Setenv(k, v)
			}
			stubMetadataFuncs(
				t,
				func(context.Context) bool { return true },
				func(context.Context) (string, error) {
					if tc.projectErr != nil {
						return "", tc.projectErr
					}
					return "gce-proj", nil
				},
				func(_ context.Context, attr string) (string, error) {
					if err := tc.attrErrs[attr]; err != nil {
						return "", err
					}
					return "val-" + attr, nil
				},
			)

			_, err := Get(context.Background())
			if err == nil {
				t.Fatalf("Get() expected error containing %q, got nil", tc.wantErrSubstring)
			}
			if !strings.Contains(err.Error(), tc.wantErrSubstring) {
				t.Errorf("Get() error = %v, want substring %q", err, tc.wantErrSubstring)
			}
		})
	}

	t.Run("fetch_timeout_fails_fast", func(t *testing.T) {
		clearEnv(t)
		origFetchTimeout := fetchTimeout
		fetchTimeout = 20 * time.Millisecond
		t.Cleanup(func() { fetchTimeout = origFetchTimeout })

		stubMetadataFuncs(
			t,
			func(context.Context) bool { return true },
			func(ctx context.Context) (string, error) {
				<-ctx.Done()
				return "", ctx.Err()
			},
			nil,
		)

		_, err := Get(context.Background())
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("Get() error = %v, want context.DeadlineExceeded", err)
		}
	})
}

func TestGet_CancelledContext(t *testing.T) {
	t.Run("cancelled_before_probe", func(t *testing.T) {
		clearEnv(t)
		stubMetadataFuncs(
			t,
			func(context.Context) bool {
				t.Fatal("onGCEWithContext should not be called for an already-cancelled context")
				return false
			},
			nil,
			nil,
		)

		ctx, cancel := context.WithCancel(context.Background())
		cancel()

		_, err := Get(ctx)
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("Get() with cancelled context error = %v, want context.Canceled", err)
		}
	})

	t.Run("cancelled_during_probe", func(t *testing.T) {
		clearEnv(t)
		ctx, cancel := context.WithCancel(context.Background())
		stubMetadataFuncs(
			t,
			func(context.Context) bool {
				cancel()
				return false
			},
			nil,
			nil,
		)

		_, err := Get(ctx)
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("Get() cancelled during probe error = %v, want context.Canceled", err)
		}
	})
}
