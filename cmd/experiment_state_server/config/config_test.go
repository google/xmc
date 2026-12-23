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

package config

import (
	"os"
	"strings"
	"testing"
)

func TestConfig_RegisterConfigs(t *testing.T) {
	tests := []struct {
		name               string
		env                map[string]string
		wantProjectID      string
		wantQuotaProjectID string
		wantExecutionEnv   string
	}{
		{
			name:               "defaults when env vars are unset",
			env:                nil,
			wantProjectID:      "",
			wantQuotaProjectID: "",
			wantExecutionEnv:   "gke",
		},
		{
			name: "loads explicit environment overrides",
			env: map[string]string{
				"ess_gcp_project_id":                "custom-proj",
				"ess_quota_project_id":              "custom-quota-proj",
				"ess_default_execution_environment": "kubernetes",
			},
			wantProjectID:      "custom-proj",
			wantQuotaProjectID: "custom-quota-proj",
			wantExecutionEnv:   "kubernetes",
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			for _, k := range []string{"ess_gcp_project_id", "ess_quota_project_id", "ess_default_execution_environment"} {
				t.Setenv(k, "")
				if err := os.Unsetenv(k); err != nil {
					t.Fatalf("os.Unsetenv(%q) failed: %v", k, err)
				}
			}
			for k, v := range tc.env {
				t.Setenv(k, v)
			}

			var c Config
			c.registerConfigs()

			if c.ProjectID != tc.wantProjectID {
				t.Errorf("c.ProjectID = %q, want %q", c.ProjectID, tc.wantProjectID)
			}
			if c.QuotaProjectID != tc.wantQuotaProjectID {
				t.Errorf("c.QuotaProjectID = %q, want %q", c.QuotaProjectID, tc.wantQuotaProjectID)
			}
			if c.DefaultExecutionEnvironment != tc.wantExecutionEnv {
				t.Errorf("c.DefaultExecutionEnvironment = %q, want %q", c.DefaultExecutionEnvironment, tc.wantExecutionEnv)
			}
		})
	}
}

func TestValidate(t *testing.T) {
	tests := []struct {
		name       string
		cfg        Config
		wantErrMsg string
	}{
		{
			name: "valid_with_project_id_and_redis_addr",
			cfg: Config{
				ProjectID: "my-gcp-project",
				RedisAddr: "redis:6379",
			},
		},
		{
			name: "valid_with_empty_project_id",
			cfg: Config{
				ProjectID: "",
				RedisAddr: "redis:6379",
			},
		},
		{
			name: "missing_redis_addr_returns_error",
			cfg: Config{
				ProjectID: "my-gcp-project",
				RedisAddr: "",
			},
			wantErrMsg: "-redis_addr must be provided",
		},
		{
			name:       "empty_project_id_and_missing_redis_addr_returns_redis_error",
			cfg:        Config{},
			wantErrMsg: "-redis_addr must be provided",
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			origCfg := cfg
			t.Cleanup(func() { cfg = origCfg })
			cfg = tc.cfg

			err := validate()
			if tc.wantErrMsg == "" {
				if err != nil {
					t.Fatalf("validate() unexpected error: %v", err)
				}
				return
			}
			if err == nil {
				t.Fatalf("validate() expected error containing %q, got nil", tc.wantErrMsg)
			}
			if !strings.Contains(err.Error(), tc.wantErrMsg) {
				t.Errorf("validate() error = %q, want substring %q", err.Error(), tc.wantErrMsg)
			}
		})
	}
}
