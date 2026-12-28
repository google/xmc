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
	"os"
	"testing"

	"xmanager_cloud/internal/kubernetes/common/constants"
)

func TestResolveComponentsNamespace(t *testing.T) {
	tests := []struct {
		name       string
		configured string
		envUpper   string
		want       string
	}{
		{
			name:       "explicit configured value takes precedence",
			configured: "custom-xmc-ns",
			envUpper:   "ignored-ns",
			want:       "custom-xmc-ns",
		},
		{
			name:       "trims whitespace on configured value",
			configured: "  ml-platform  ",
			want:       "ml-platform",
		},
		{
			name:     "falls back to COMPONENTS_NAMESPACE env var",
			envUpper: "env-xmc-ns",
			want:     "env-xmc-ns",
		},
		{
			name:       "whitespace configured value falls back to COMPONENTS_NAMESPACE",
			configured: "   ",
			envUpper:   "env-xmc-ns",
			want:       "env-xmc-ns",
		},
		{
			name: "defaults to xmc when unset",
			want: constants.DefaultComponentsNamespace,
		},
		{
			name:       "defaults to xmc when all inputs are whitespace",
			configured: "  ",
			envUpper:   "  ",
			want:       constants.DefaultComponentsNamespace,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			t.Setenv("COMPONENTS_NAMESPACE", tt.envUpper)
			if got := resolveComponentsNamespace(tt.configured); got != tt.want {
				t.Errorf("resolveComponentsNamespace(%q) = %q, want %q", tt.configured, got, tt.want)
			}
		})
	}
}

func TestLoad_ComponentsNamespace(t *testing.T) {
	origPort := port
	origSA := xmanagerServiceAccount
	origRedis := redisAddr
	origAudience := audience
	origComponentsNS := componentsNamespace
	t.Cleanup(func() {
		port = origPort
		xmanagerServiceAccount = origSA
		redisAddr = origRedis
		audience = origAudience
		componentsNamespace = origComponentsNS
	})

	t.Setenv("port", "8080")
	t.Setenv("xmanager_service_account", "actuator@test-proj.iam.gserviceaccount.com")
	t.Setenv("redis_addr", "redis:6379")
	t.Setenv("audience", "https://actuator.example.com/actuate")
	t.Setenv("components_namespace", "custom-release-ns")
	t.Setenv("COMPONENTS_NAMESPACE", "")

	registerConfigs()
	cfg := Load()
	if got := cfg.RuntimeConfig.ComponentsNamespace; got != "custom-release-ns" {
		t.Errorf("Load().RuntimeConfig.ComponentsNamespace = %q, want %q", got, "custom-release-ns")
	}
}

func TestLoad_DefaultExecutionEnvironment(t *testing.T) {
	tests := []struct {
		name   string
		setEnv bool
		envVal string
		want   string
	}{
		{
			name:   "defaults to gke when unset",
			setEnv: false,
			want:   "gke",
		},
		{
			name:   "loads kubernetes from env",
			setEnv: true,
			envVal: "kubernetes",
			want:   "kubernetes",
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			origPort := port
			origSA := xmanagerServiceAccount
			origRedis := redisAddr
			origAudience := audience
			origEnv := defaultExecutionEnvironment
			t.Cleanup(func() {
				port = origPort
				xmanagerServiceAccount = origSA
				redisAddr = origRedis
				audience = origAudience
				defaultExecutionEnvironment = origEnv
			})

			t.Setenv("port", "8080")
			t.Setenv("xmanager_service_account", "actuator@test-proj.iam.gserviceaccount.com")
			t.Setenv("redis_addr", "redis:6379")
			t.Setenv("audience", "https://actuator.example.com/actuate")
			t.Setenv("default_execution_environment", "")
			if !tt.setEnv {
				if err := os.Unsetenv("default_execution_environment"); err != nil {
					t.Fatalf("os.Unsetenv failed: %v", err)
				}
			} else {
				t.Setenv("default_execution_environment", tt.envVal)
			}

			registerConfigs()
			cfg := Load()
			if got := cfg.RuntimeConfig.DefaultExecutionEnvironment; got != tt.want {
				t.Errorf("Load().RuntimeConfig.DefaultExecutionEnvironment = %q, want %q", got, tt.want)
			}
		})
	}
}
