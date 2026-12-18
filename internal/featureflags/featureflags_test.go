// Copyright 2026 Google LLC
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

package featureflags

import (
	"os"
	"testing"
)

func TestLoad_Default(t *testing.T) {
	os.Unsetenv(PauseSchedulingFlagName)

	flags := Load()
	if !flags.PauseSchedulingEnabled {
		t.Errorf("Load() PauseSchedulingEnabled = false; want true")
	}
}

func TestLoad_EnvTrue(t *testing.T) {
	t.Setenv(PauseSchedulingFlagName, "true")

	flags := Load()
	if !flags.PauseSchedulingEnabled {
		t.Errorf("Load() PauseSchedulingEnabled = false; want true")
	}
}

func TestLoad_EnvFalse(t *testing.T) {
	t.Setenv(PauseSchedulingFlagName, "false")

	flags := Load()
	if flags.PauseSchedulingEnabled {
		t.Errorf("Load() PauseSchedulingEnabled = true; want false")
	}
}

func TestLoad_PreemptionProtection(t *testing.T) {
	tests := []struct {
		name  string
		value string
		want  bool
	}{
		{name: "unset or empty defaults to disabled", value: "", want: false},
		{name: "true enables", value: "true", want: true},
		{name: "false disables", value: "false", want: false},
		{name: "unparsable value falls back to disabled", value: "maybe", want: false},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			t.Setenv(PreemptionProtectionFlagName, tt.value)

			if got := Load().PreemptionProtectionEnabled; got != tt.want {
				t.Errorf("Load() PreemptionProtectionEnabled = %v with %s=%q; want %v", got, PreemptionProtectionFlagName, tt.value, tt.want)
			}
		})
	}
}
