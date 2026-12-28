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
)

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
			origEnv := defaultExecutionEnvironment
			t.Cleanup(func() {
				defaultExecutionEnvironment = origEnv
			})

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
