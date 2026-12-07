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

package linter

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"xmanager_cloud/pkg/components/bridge/healthprobe"
)

func TestOperatorlessEndpointKeysMatchBridgeProber(t *testing.T) {
	t.Parallel()

	for _, key := range operatorlessEndpointParameterKeys {
		params := map[string]string{key: "service.xmc.svc.cluster.local:8080"}
		if !has3PEndpointParameters(params) {
			t.Errorf("has3PEndpointParameters(%q) = false, want true", key)
		}
		if got := healthprobe.ResolveProbeEndpoint(params); got == "" {
			t.Errorf("healthprobe.ResolveProbeEndpoint(%q) = empty, want non-empty", key)
		}
	}

	for _, key := range []string{"secretName", "secretPasswordKey", "trackingUri", "url", "address"} {
		params := map[string]string{key: "http://service.xmc.svc.cluster.local:8080"}
		wantLinter := has3PEndpointParameters(params)
		gotBridge := healthprobe.ResolveProbeEndpoint(params) != ""
		if wantLinter || gotBridge {
			t.Errorf("non-canonical key %q: has3PEndpointParameters=%v, ResolveProbeEndpoint!=empty=%v; want both false", key, wantLinter, gotBridge)
		}
	}

	for _, profile := range []string{"stable-2026a", "stable-2026b"} {
		t.Run(profile, func(t *testing.T) {
			t.Parallel()
			assertProfile3PEndpointParity(t, profile)
		})
	}
}

func assertProfile3PEndpointParity(t *testing.T, profile string) {
	t.Helper()
	componentsDir := ResolveRepoPathForTest(t, filepath.Join("deploy", "profiles", profile, "components"))
	entries, err := os.ReadDir(componentsDir)
	if err != nil {
		t.Fatalf("ReadDir(%s) error: %v", componentsDir, err)
	}
	checked := 0
	for _, entry := range entries {
		if !entry.IsDir() {
			continue
		}
		chartDir := filepath.Join(componentsDir, entry.Name())
		res := NewValidationResult()
		_, comps, err := NewLinter(&RulesConfig{}).collectManifests(chartDir, res)
		if err != nil {
			t.Fatalf("collectManifests(%s) error: %v", chartDir, err)
		}
		if len(res.Errors) > 0 {
			t.Fatalf("collectManifests(%s) reported errors: %+v", chartDir, res.Errors)
		}
		for _, comp := range comps {
			if !is3PWrapper(comp.Spec.ComponentType) || comp.Spec.WrapperRef != nil {
				continue
			}
			checked++
			for k, v := range comp.Spec.Parameters {
				val := v
				if strings.TrimSpace(val) == "" {
					val = "placeholder.xmc.svc.cluster.local:8080"
				}
				single := map[string]string{k: val}
				linterAccepts := has3PEndpointParameters(single)
				bridgeAccepts := healthprobe.ResolveProbeEndpoint(single) != ""
				if linterAccepts != bridgeAccepts {
					t.Errorf("profile %s component %q parameter %q drifted: linter has3PEndpointParameters=%v, bridge ResolveProbeEndpoint!=empty=%v",
						profile, comp.Metadata.Name, k, linterAccepts, bridgeAccepts)
				}
			}
		}
	}
	if checked == 0 {
		t.Fatalf("profile %s checked 0 operator-less 3P wrapper components", profile)
	}
}

// ResolveRepoPathForTest locates a repository-relative path across Bazel runfiles and local `go test` runs.
func ResolveRepoPathForTest(t *testing.T, relPath string) string {
	t.Helper()
	if srcdir := os.Getenv("TEST_SRCDIR"); srcdir != "" {
		var runfileCandidates []string
		if ws := os.Getenv("TEST_WORKSPACE"); ws != "" {
			runfileCandidates = append(runfileCandidates, filepath.Join(srcdir, ws, relPath))
		}
		runfileCandidates = append(runfileCandidates,
			filepath.Join(srcdir, "_main", relPath),
			filepath.Join(srcdir, "xmanager_cloud", relPath),
		)
		for _, candidate := range runfileCandidates {
			if _, err := os.Stat(candidate); err == nil {
				return candidate
			}
		}
	}
	dir, err := os.Getwd()
	if err != nil {
		t.Fatalf("os.Getwd() error: %v", err)
	}
	for {
		candidate := filepath.Join(dir, relPath)
		if _, err := os.Stat(candidate); err == nil {
			return candidate
		}
		parent := filepath.Dir(dir)
		if parent == dir {
			t.Fatalf("could not locate %q from %s", relPath, dir)
		}
		dir = parent
	}
}
