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

package linter_test

import (
	"path/filepath"
	"strings"
	"testing"

	"github.com/google/go-cmp/cmp"
	"gopkg.in/yaml.v3"
)

const (
	hpoDeploymentFile     = "hpo/templates/deployment.yaml"
	hpoServiceAccountFile = "hpo/templates/serviceaccount.yaml"
	hpoRBACFile           = "hpo/templates/rbac.yaml"
	hpoComponentFile      = "hpo/templates/component.yaml"
	// testRedisAddr, testESSAddr, and testESSAudience are the bridge-injected hpoDeployment values.
	testRedisAddr   = "redis-service.xmc.svc.cluster.local:6379"
	testESSAddr     = "grpc-service:50051"
	testESSAudience = "test-ess-audience.apps.googleusercontent.com"
)

// studyControllerWorkload is the subset of the rendered xmc-study-controller Deployment that the
// hpo chart contract pins.
type studyControllerWorkload struct {
	Kind     string `yaml:"kind"`
	Metadata struct {
		Name string `yaml:"name"`
	} `yaml:"metadata"`
	Spec struct {
		Replicas int `yaml:"replicas"`
		Template struct {
			Metadata struct {
				Labels map[string]string `yaml:"labels"`
			} `yaml:"metadata"`
			Spec struct {
				ServiceAccountName            string `yaml:"serviceAccountName"`
				TerminationGracePeriodSeconds int    `yaml:"terminationGracePeriodSeconds"`
				Containers                    []struct {
					Image           string   `yaml:"image"`
					ImagePullPolicy string   `yaml:"imagePullPolicy"`
					Args            []string `yaml:"args"`
					Env             []struct {
						Name      string `yaml:"name"`
						Value     string `yaml:"value"`
						ValueFrom struct {
							SecretKeyRef struct {
								Name string `yaml:"name"`
								Key  string `yaml:"key"`
							} `yaml:"secretKeyRef"`
						} `yaml:"valueFrom"`
					} `yaml:"env"`
				} `yaml:"containers"`
			} `yaml:"spec"`
		} `yaml:"template"`
	} `yaml:"spec"`
}

type studyControllerSummary struct {
	Kind, Name, ServiceAccount, Image, ImagePullPolicy string
	Replicas                                           int
	TerminationGracePeriodSeconds                      int
	PodLabels                                          map[string]string
	Args                                               []string
	// Env maps every container environment variable to its value, or to
	// "secretKeyRef:<secret>/<key>" when it is read from a Secret.
	Env map[string]string
}

func hpoChartDir(t *testing.T) string {
	t.Helper()
	return resolveRepoPath(t, filepath.Join("deploy", "profiles", "stable-2026b", "components", "hpo"))
}

// withBridgeValues returns a copy of values with the required bridge-injected hpoDeployment keys
// (redisAddr, essAddr, essAudience) populated, preserving any caller overrides.
func withBridgeValues(values map[string]any) map[string]any {
	out := make(map[string]any, len(values)+1)
	for k, v := range values {
		out[k] = v
	}
	hpo := map[string]any{
		"redisAddr":   testRedisAddr,
		"essAddr":     testESSAddr,
		"essAudience": testESSAudience,
	}
	if existing, ok := values["hpoDeployment"].(map[string]any); ok {
		for k, v := range existing {
			hpo[k] = v
		}
	}
	out["hpoDeployment"] = hpo
	return out
}

func summarizeStudyController(t *testing.T, manifest string) studyControllerSummary {
	t.Helper()
	var w studyControllerWorkload
	if err := yaml.Unmarshal([]byte(manifest), &w); err != nil {
		t.Fatalf("failed to unmarshal rendered Deployment: %v", err)
	}
	got := studyControllerSummary{
		Kind: w.Kind, Name: w.Metadata.Name, ServiceAccount: w.Spec.Template.Spec.ServiceAccountName,
		Replicas: w.Spec.Replicas, PodLabels: w.Spec.Template.Metadata.Labels,
		TerminationGracePeriodSeconds: w.Spec.Template.Spec.TerminationGracePeriodSeconds,
	}
	if len(w.Spec.Template.Spec.Containers) != 1 {
		return got
	}
	c := w.Spec.Template.Spec.Containers[0]
	got.Image, got.ImagePullPolicy, got.Args = c.Image, c.ImagePullPolicy, c.Args
	for _, e := range c.Env {
		if got.Env == nil {
			got.Env = map[string]string{}
		}
		got.Env[e.Name] = e.Value
		if ref := e.ValueFrom.SecretKeyRef; ref.Name != "" {
			got.Env[e.Name] = "secretKeyRef:" + ref.Name + "/" + ref.Key
		}
	}
	return got
}

// TestHPOChart_BridgeReleaseRendersWorkload renders the hpo chart as the xmc-cmp-hpo release that
// xmc-bridge installs: it must render the xmc-study-controller Deployment, ServiceAccount, Role, and
// RoleBinding, and not the Component CR.
func TestHPOChart_BridgeReleaseRendersWorkload(t *testing.T) {
	t.Parallel()
	rendered, err := renderChartWithValues(hpoChartDir(t), "xmc-cmp-hpo", map[string]any{
		"hpoDeployment": map[string]any{
			"enabled":     true,
			"image":       "registry.example.com/xmc/study-controller-dev:v7",
			"redisAddr":   testRedisAddr,
			"essAddr":     testESSAddr,
			"essAudience": testESSAudience,
		},
	})
	if err != nil {
		t.Fatalf("renderChartWithValues(xmc-cmp-hpo) failed: %v", err)
	}

	want := studyControllerSummary{
		Kind: "Deployment", Name: "xmc-study-controller", ServiceAccount: "xmc-study-controller",
		Image: "registry.example.com/xmc/study-controller-dev:v7", ImagePullPolicy: "Always", Replicas: 1,
		PodLabels: map[string]string{
			"app":                          "xmc-study-controller",
			"app.kubernetes.io/name":       "xmc-study-controller",
			"xmc.google.com/vizier-client": "true",
		},
		Args: []string{"-port=8080", "-redis_addr=" + testRedisAddr, "-ess_addr=" + testESSAddr, "-ess_audience=" + testESSAudience, "-components_namespace=xmc"},
		Env:  map[string]string{"REDIS_PASSWORD": "secretKeyRef:redis-secret/redis-password"},
	}
	if diff := cmp.Diff(want, summarizeStudyController(t, rendered[hpoDeploymentFile])); diff != "" {
		t.Errorf("xmc-study-controller Deployment mismatch (-want +got):\n%s", diff)
	}
	if strings.Contains(rendered[hpoDeploymentFile], "automountServiceAccountToken: false") {
		t.Errorf("expected Deployment to mount service account token for Component CR reads, got:\n%s", rendered[hpoDeploymentFile])
	}
	sa := rendered[hpoServiceAccountFile]
	if !strings.Contains(sa, "kind: ServiceAccount") || !strings.Contains(sa, "name: xmc-study-controller") {
		t.Errorf("expected ServiceAccount xmc-study-controller for xmc-cmp-hpo, got:\n%s", sa)
	}
	if strings.Contains(sa, "iam.gke.io/gcp-service-account") {
		t.Errorf("expected a plain ServiceAccount without a Workload Identity annotation, got:\n%s", sa)
	}
	rbac := rendered[hpoRBACFile]
	for _, wantSub := range []string{"kind: Role", "name: xmc-study-controller-components-reader", `resourceNames: ["vizier"]`, "kind: RoleBinding", "name: xmc-study-controller-components-reader-binding"} {
		if !strings.Contains(rbac, wantSub) {
			t.Errorf("expected %q in rendered rbac.yaml, got:\n%s", wantSub, rbac)
		}
	}
	if strings.Contains(rendered[hpoComponentFile], "kind:") {
		t.Errorf("expected component.yaml to be suppressed for xmc-cmp-hpo, got:\n%s", rendered[hpoComponentFile])
	}
	for _, f := range []string{hpoDeploymentFile, hpoServiceAccountFile, hpoRBACFile} {
		assertWellFormedManifests(t, rendered[f])
	}
	for _, tc := range []struct {
		relNS, wantArg, wantRB string
		vals                   map[string]any
	}{{"xmc", "-components_namespace=xmc-custom", `namespace: "xmc"`, map[string]any{"namespace": "xmc-custom"}}, {"default", "-components_namespace=xmc", `namespace: "default"`, nil}} {
		out, err := renderChartWithNamespace(hpoChartDir(t), "xmc-cmp-hpo", tc.relNS, withBridgeValues(tc.vals))
		if err != nil {
			t.Fatalf("renderChartWithNamespace(%s) failed: %v", tc.relNS, err)
		}
		if !strings.Contains(out[hpoDeploymentFile], tc.wantArg) || !strings.Contains(out[hpoRBACFile], tc.wantRB) || strings.Count(out[hpoRBACFile], "namespace:") != 1 {
			t.Errorf("relNS=%s: want %q in Deployment and only subject %q in RBAC", tc.relNS, tc.wantArg, tc.wantRB)
		}
	}
}

// TestHPOChart_ImageResolution covers the xmc-study-controller image precedence: the bridge-resolved
// hpoDeployment.image, then the default repository with global.imageTag, imageTag or latest.
func TestHPOChart_ImageResolution(t *testing.T) {
	t.Parallel()
	tests := []struct {
		name   string
		values map[string]any
		want   string
	}{
		{
			name:   "tagged bridge image is used verbatim",
			values: map[string]any{"global": map[string]any{"imageTag": "v1"}, "hpoDeployment": map[string]any{"image": "r.example.com/sc:v9"}},
			want:   "r.example.com/sc:v9",
		},
		{
			name:   "digest bridge image is used verbatim",
			values: map[string]any{"global": map[string]any{"imageTag": "v1"}, "hpoDeployment": map[string]any{"image": "r.example.com/sc@sha256:abc"}},
			want:   "r.example.com/sc@sha256:abc",
		},
		{
			name:   "untagged bridge image gets global imageTag",
			values: map[string]any{"global": map[string]any{"imageTag": "v1"}, "hpoDeployment": map[string]any{"image": "r.example.com:5000/sc"}},
			want:   "r.example.com:5000/sc:v1",
		},
		{
			name:   "default repository with imageTag",
			values: map[string]any{"imageTag": "v2"},
			want:   "us-docker.pkg.dev/xmc-prod/xmc/study-controller:v2",
		},
		{
			name:   "global imageTag wins over imageTag",
			values: map[string]any{"global": map[string]any{"imageTag": "v3"}, "imageTag": "v2"},
			want:   "us-docker.pkg.dev/xmc-prod/xmc/study-controller:v3",
		},
		{
			name: "default repository with latest",
			want: "us-docker.pkg.dev/xmc-prod/xmc/study-controller:latest",
		},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			rendered, err := renderChartWithValues(hpoChartDir(t), "xmc-cmp-hpo", withBridgeValues(tc.values))
			if err != nil {
				t.Fatalf("renderChartWithValues(xmc-cmp-hpo) failed: %v", err)
			}
			if got := summarizeStudyController(t, rendered[hpoDeploymentFile]).Image; got != tc.want {
				t.Errorf("xmc-study-controller image = %q, want %q", got, tc.want)
			}
		})
	}
}

// TestHPOChart_TerminationGracePeriod checks that the grace period xmc-bridge derives from the
// Component drain timeout reaches the pod, and is omitted when unset.
func TestHPOChart_TerminationGracePeriod(t *testing.T) {
	t.Parallel()
	tests := []struct {
		name   string
		values map[string]any
		want   int
	}{
		{name: "bridge grace period is rendered", values: map[string]any{"hpoDeployment": map[string]any{"terminationGracePeriodSeconds": 35}}, want: 35},
		{name: "unset grace period is omitted", values: map[string]any{"hpoDeployment": map[string]any{"enabled": true}}, want: 0},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			rendered, err := renderChartWithValues(hpoChartDir(t), "xmc-cmp-hpo", withBridgeValues(tc.values))
			if err != nil {
				t.Fatalf("renderChartWithValues(xmc-cmp-hpo) failed: %v", err)
			}
			dep := rendered[hpoDeploymentFile]
			if got := summarizeStudyController(t, dep).TerminationGracePeriodSeconds; got != tc.want {
				t.Errorf("terminationGracePeriodSeconds = %d, want %d", got, tc.want)
			}
			if tc.want == 0 && strings.Contains(dep, "terminationGracePeriodSeconds") {
				t.Errorf("expected terminationGracePeriodSeconds to be omitted, got:\n%s", dep)
			}
			assertWellFormedManifests(t, dep)
		})
	}
}

// TestHPOChart_BridgeReleaseRequiresBridgeConfig checks that the xmc-cmp-hpo release fails to
// render when xmc-bridge omits any required connection value (redisAddr, essAddr, or essAudience).
func TestHPOChart_BridgeReleaseRequiresBridgeConfig(t *testing.T) {
	t.Parallel()
	tests := []struct {
		name    string
		values  map[string]any
		wantErr string
	}{
		{name: "no hpoDeployment values", values: nil, wantErr: "hpoDeployment.redisAddr is required"},
		{name: "hpoDeployment without redisAddr", values: map[string]any{"hpoDeployment": map[string]any{"enabled": true}}, wantErr: "hpoDeployment.redisAddr is required"},
		{name: "empty redisAddr", values: map[string]any{"hpoDeployment": map[string]any{"enabled": true, "redisAddr": ""}}, wantErr: "hpoDeployment.redisAddr is required"},
		{name: "hpoDeployment without essAddr", values: map[string]any{"hpoDeployment": map[string]any{"enabled": true, "redisAddr": testRedisAddr}}, wantErr: "hpoDeployment.essAddr is required"},
		{name: "empty essAddr", values: map[string]any{"hpoDeployment": map[string]any{"enabled": true, "redisAddr": testRedisAddr, "essAddr": ""}}, wantErr: "hpoDeployment.essAddr is required"},
		{name: "hpoDeployment without essAudience", values: map[string]any{"hpoDeployment": map[string]any{"enabled": true, "redisAddr": testRedisAddr, "essAddr": testESSAddr}}, wantErr: "hpoDeployment.essAudience is required"},
		{name: "empty essAudience", values: map[string]any{"hpoDeployment": map[string]any{"enabled": true, "redisAddr": testRedisAddr, "essAddr": testESSAddr, "essAudience": ""}}, wantErr: "hpoDeployment.essAudience is required"},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			_, err := renderChartWithValues(hpoChartDir(t), "xmc-cmp-hpo", tc.values)
			if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Errorf("renderChartWithValues(xmc-cmp-hpo) error = %v, want one containing %q", err, tc.wantErr)
			}
		})
	}
}

// TestHPOChart_NonProdOIDCEnv checks that non-prod OIDC environment variables are rendered only
// when hpoDeployment.isNonProdAuth is true, without mounting jwt-secret, and fail fast if required
// OIDC values are missing.
func TestHPOChart_NonProdOIDCEnv(t *testing.T) {
	t.Parallel()

	rendered, err := renderChartWithValues(hpoChartDir(t), "xmc-cmp-hpo", withBridgeValues(map[string]any{
		"hpoDeployment": map[string]any{
			"enabled":       true,
			"isNonProdAuth": true,
			"oidcTokenUrl":  "http://dex.dex.svc.cluster.local:5556/dex/token",
			"oidcClientId":  "xmc-client",
		},
	}))
	if err != nil {
		t.Fatalf("renderChartWithValues(xmc-cmp-hpo) failed: %v", err)
	}
	wantEnv := map[string]string{
		"REDIS_PASSWORD":   "secretKeyRef:redis-secret/redis-password",
		"IS_NON_PROD_AUTH": "true",
		"TOKEN_URL":        "http://dex.dex.svc.cluster.local:5556/dex/token",
		"CLIENT_ID":        "xmc-client",
		"CLIENT_SECRET":    "secretKeyRef:backend-oauth-secrets/client-secret",
		"OIDC_USERNAME":    "secretKeyRef:study-controller-oidc/username",
		"OIDC_PASSWORD":    "secretKeyRef:study-controller-oidc/password",
	}
	if diff := cmp.Diff(wantEnv, summarizeStudyController(t, rendered[hpoDeploymentFile]).Env); diff != "" {
		t.Errorf("xmc-study-controller Env mismatch (-want +got):\n%s", diff)
	}
	if strings.Contains(rendered[hpoDeploymentFile], "jwt-secret") {
		t.Errorf("xmc-study-controller Deployment must not mount jwt-secret, got:\n%s", rendered[hpoDeploymentFile])
	}
	assertWellFormedManifests(t, rendered[hpoDeploymentFile])

	for _, tc := range []struct {
		name    string
		values  map[string]any
		wantErr string
	}{
		{
			name:    "missing oidcTokenUrl",
			values:  withBridgeValues(map[string]any{"hpoDeployment": map[string]any{"enabled": true, "isNonProdAuth": true, "oidcClientId": "xmc-client"}}),
			wantErr: "hpoDeployment.oidcTokenUrl is required",
		},
		{
			name:    "missing oidcClientId",
			values:  withBridgeValues(map[string]any{"hpoDeployment": map[string]any{"enabled": true, "isNonProdAuth": true, "oidcTokenUrl": "http://dex/token"}}),
			wantErr: "hpoDeployment.oidcClientId is required",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			if _, err := renderChartWithValues(hpoChartDir(t), "xmc-cmp-hpo", tc.values); err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Errorf("renderChartWithValues() error = %v, want one containing %q", err, tc.wantErr)
			}
		})
	}
}

// TestHPOChart_ProfileReleaseRendersOnlyComponent renders the hpo chart outside an xmc-cmp-*
// release: only the Component CR is rendered, with spec.imageTag from imageTag. It needs no
// hpoDeployment.redisAddr.
func TestHPOChart_ProfileReleaseRendersOnlyComponent(t *testing.T) {
	t.Parallel()
	rendered, err := renderChartWithValues(hpoChartDir(t), "hpo", map[string]any{"enabled": true, "imageTag": "v4"})
	if err != nil {
		t.Fatalf("renderChartWithValues(hpo) failed: %v", err)
	}
	for _, f := range []string{hpoDeploymentFile, hpoServiceAccountFile, hpoRBACFile} {
		if strings.Contains(rendered[f], "kind:") {
			t.Errorf("expected %s to render nothing outside xmc-cmp-* releases, got:\n%s", f, rendered[f])
		}
	}
	comp := rendered[hpoComponentFile]
	if !strings.Contains(comp, "kind: Component") || !strings.Contains(comp, `imageTag: "v4"`) {
		t.Errorf("expected Component CR with imageTag v4, got:\n%s", comp)
	}
}

// TestHPOChart_ComponentLimitParameters checks that spec.parameters.maxTrialBudget defaults to
// "1000", spec.parameters.maxParallelTrials defaults to "100", and overrides render as strings
// which the Experiment State Server parses.
func TestHPOChart_ComponentLimitParameters(t *testing.T) {
	t.Parallel()
	tests := []struct {
		name   string
		values map[string]any
		want   map[string]any
	}{
		{name: "default", values: map[string]any{"enabled": true}, want: map[string]any{"maxTrialBudget": "1000", "maxParallelTrials": "100"}},
		{name: "empty parameters", values: map[string]any{"parameters": map[string]any{}}, want: map[string]any{"maxTrialBudget": "1000", "maxParallelTrials": "100"}},
		{name: "string maxTrialBudget override", values: map[string]any{"parameters": map[string]any{"maxTrialBudget": "250"}}, want: map[string]any{"maxTrialBudget": "250", "maxParallelTrials": "100"}},
		{name: "integer maxTrialBudget override", values: map[string]any{"parameters": map[string]any{"maxTrialBudget": 5000}}, want: map[string]any{"maxTrialBudget": "5000", "maxParallelTrials": "100"}},
		// Helm parses YAML integers as float64, which toString would render as "1e+06".
		{name: "large float maxTrialBudget override", values: map[string]any{"parameters": map[string]any{"maxTrialBudget": float64(1000000)}}, want: map[string]any{"maxTrialBudget": "1000000", "maxParallelTrials": "100"}},
		{name: "string maxParallelTrials override", values: map[string]any{"parameters": map[string]any{"maxParallelTrials": "25"}}, want: map[string]any{"maxTrialBudget": "1000", "maxParallelTrials": "25"}},
		{name: "integer maxParallelTrials override", values: map[string]any{"parameters": map[string]any{"maxParallelTrials": 250}}, want: map[string]any{"maxTrialBudget": "1000", "maxParallelTrials": "250"}},
		{name: "large float maxParallelTrials override", values: map[string]any{"parameters": map[string]any{"maxParallelTrials": float64(1000000)}}, want: map[string]any{"maxTrialBudget": "1000", "maxParallelTrials": "1000000"}},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			rendered, err := renderChartWithValues(hpoChartDir(t), "hpo", tc.values)
			if err != nil {
				t.Fatalf("renderChartWithValues(hpo) failed: %v", err)
			}
			var comp struct {
				Spec struct {
					Parameters map[string]any `yaml:"parameters"`
				} `yaml:"spec"`
			}
			if err := yaml.Unmarshal([]byte(rendered[hpoComponentFile]), &comp); err != nil {
				t.Fatalf("failed to unmarshal rendered Component: %v", err)
			}
			if diff := cmp.Diff(tc.want, comp.Spec.Parameters); diff != "" {
				t.Errorf("spec.parameters mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

// TestHPOChart_StudyControllerServiceAccount checks that parameters.studyControllerServiceAccount
// reaches the Component CR, and that the hpoDeployment value xmc-bridge passes to the xmc-cmp-hpo
// release becomes the Workload Identity annotation of the ServiceAccount. Both are omitted when empty.
func TestHPOChart_StudyControllerServiceAccount(t *testing.T) {
	t.Parallel()
	const gsa = "xmc-study-controller@my-project.iam.gserviceaccount.com"
	const annotation = `iam.gke.io/gcp-service-account: "` + gsa + `"`
	tests := []struct {
		name    string
		release string
		values  map[string]any
		file    string
		want    string
		wantOut bool
	}{
		{name: "component parameter", release: "hpo", values: map[string]any{"parameters": map[string]any{"studyControllerServiceAccount": gsa}}, file: hpoComponentFile, want: `studyControllerServiceAccount: "` + gsa + `"`, wantOut: true},
		{name: "empty component parameter omitted", release: "hpo", values: map[string]any{"parameters": map[string]any{"studyControllerServiceAccount": ""}}, file: hpoComponentFile, want: "studyControllerServiceAccount", wantOut: false},
		{name: "workload identity annotation", release: "xmc-cmp-hpo", values: withBridgeValues(map[string]any{"hpoDeployment": map[string]any{"studyControllerServiceAccount": gsa}}), file: hpoServiceAccountFile, want: annotation, wantOut: true},
		{name: "empty bridge value omits annotation", release: "xmc-cmp-hpo", values: withBridgeValues(map[string]any{"hpoDeployment": map[string]any{"studyControllerServiceAccount": ""}}), file: hpoServiceAccountFile, want: "iam.gke.io/gcp-service-account", wantOut: false},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			rendered, err := renderChartWithValues(hpoChartDir(t), tc.release, tc.values)
			if err != nil {
				t.Fatalf("renderChartWithValues(%s) failed: %v", tc.release, err)
			}
			if got := strings.Contains(rendered[tc.file], tc.want); got != tc.wantOut {
				t.Errorf("%s contains %q = %v, want %v:\n%s", tc.file, tc.want, got, tc.wantOut, rendered[tc.file])
			}
			assertWellFormedManifests(t, rendered[tc.file])
		})
	}
}

// TestHPOChart_ImagePullPolicy checks that xmc-study-controller defaults imagePullPolicy to Always
// and honors bridge-injected hpoDeployment.imagePullPolicy overrides.
func TestHPOChart_ImagePullPolicy(t *testing.T) {
	t.Parallel()
	tests := []struct {
		name   string
		values map[string]any
		want   string
	}{
		{name: "default", values: withBridgeValues(nil), want: "Always"},
		{name: "empty falls back to Always", values: withBridgeValues(map[string]any{"hpoDeployment": map[string]any{"imagePullPolicy": ""}}), want: "Always"},
		{name: "IfNotPresent", values: withBridgeValues(map[string]any{"hpoDeployment": map[string]any{"imagePullPolicy": "IfNotPresent"}}), want: "IfNotPresent"},
		{name: "Never", values: withBridgeValues(map[string]any{"hpoDeployment": map[string]any{"imagePullPolicy": "Never"}}), want: "Never"},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			rendered, err := renderChartWithValues(hpoChartDir(t), "xmc-cmp-hpo", tc.values)
			if err != nil {
				t.Fatalf("renderChartWithValues(xmc-cmp-hpo) failed: %v", err)
			}
			if got := summarizeStudyController(t, rendered[hpoDeploymentFile]).ImagePullPolicy; got != tc.want {
				t.Errorf("imagePullPolicy = %q, want %q", got, tc.want)
			}
		})
	}
}
