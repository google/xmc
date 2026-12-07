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

package bridge

import (
	"context"
	"strings"
	"sync"
	"testing"
	"testing/fstest"

	"github.com/google/go-cmp/cmp"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/client-go/kubernetes/fake"

	"helm.sh/helm/v3/pkg/chart"
	"helm.sh/helm/v3/pkg/release"

	"xmanager_cloud/pkg/components/bridge/helm"
)

// chartRecordingRunner is a helm.HelmActionRunner that records the chart of every upgrade and reports every release
// as deployed with all of its resources present.
type chartRecordingRunner struct {
	mu     sync.Mutex
	charts []string
}

var _ helm.HelmActionRunner = (*chartRecordingRunner)(nil)

func (r *chartRecordingRunner) Upgrade(_ context.Context, releaseName, namespace string, chartObj *chart.Chart, _ map[string]any) (*release.Release, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	name := ""
	if chartObj != nil {
		name = chartObj.Name()
	}
	r.charts = append(r.charts, name)
	return &release.Release{Name: releaseName, Namespace: namespace}, nil
}

func (r *chartRecordingRunner) Uninstall(_ context.Context, releaseName, namespace string) (*release.UninstallReleaseResponse, error) {
	return &release.UninstallReleaseResponse{Release: &release.Release{Name: releaseName, Namespace: namespace}}, nil
}

func (r *chartRecordingRunner) Status(_ context.Context, releaseName, namespace string) (*release.Release, error) {
	return &release.Release{Name: releaseName, Namespace: namespace, Info: &release.Info{Status: release.StatusDeployed}}, nil
}

func (r *chartRecordingRunner) MissingResources(context.Context, *release.Release) ([]string, error) {
	return nil, nil
}

// upgradedCharts returns the charts upgraded so far and forgets them.
func (r *chartRecordingRunner) upgradedCharts() []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	got := r.charts
	r.charts = nil
	return got
}

// profileTestCharts embeds an ingestion-gateway chart named "ig-a" for stable-2026a and "ig-b" for stable-2026b.
func profileTestCharts() helm.ProfileCharts {
	chartFS := func(name string) fstest.MapFS {
		return fstest.MapFS{"components/ingestion-gateway/Chart.yaml": {Data: []byte("apiVersion: v2\nname: " + name + "\nversion: 0.1.0\n")}}
	}
	return helm.ProfileCharts{"stable-2026a": chartFS("ig-a"), "stable-2026b": chartFS("ig-b")}
}

// profiledComponent returns the ingestion-gateway Component CR at generation 1 labelled with profile, reporting Ready
// at that generation when ready is true.
func profiledComponent(profile string, ready bool) *unstructured.Unstructured {
	u := &unstructured.Unstructured{Object: map[string]any{
		"metadata": map[string]any{"name": "ingestion-gateway", "namespace": "xmc", "generation": int64(1), "labels": map[string]any{helm.ProfileLabel: profile}},
		"spec":     map[string]any{"enabled": true, "componentType": "COMPONENT_TYPE_CUSTOM_1P_COMPONENT"},
	}}
	if ready {
		u.Object["status"] = map[string]any{"observedGeneration": int64(1), "conditions": []any{
			map[string]any{"type": ConditionTypeReady, "status": ConditionStatusTrue, "observedGeneration": int64(1), "reason": ReasonComponentHealthy},
		}}
	}
	return u
}

// TestReconcile_ProfileLabelFlipReinstallsOnce checks the D3.17 contract end to end through the reconciler's
// actuated-generation gate: a label-only profile flip (generation unchanged) re-installs the 1P release exactly once
// with the new profile's chart, and a restarted bridge that finds the profile stored with the values does not
// upgrade again.
func TestReconcile_ProfileLabelFlipReinstallsOnce(t *testing.T) {
	ctx := context.Background()
	client := fake.NewClientset()
	newReconciler := func(runner *chartRecordingRunner) (*Reconciler, *helm.K8sHelmManager) {
		mgr := helm.NewK8sHelmManager(client, "xmc", "xmanager-cloud", helm.WithActionRunner(runner), helm.WithSyncExecution(true), helm.WithProfileCharts(profileTestCharts()))
		t.Cleanup(func() { mgr.Close() })
		r, err := NewReconciler(&mockCMS{}, nil, mgr)
		if err != nil {
			t.Fatalf("NewReconciler failed: %v", err)
		}
		return r, mgr
	}
	runner := &chartRecordingRunner{}
	r, _ := newReconciler(runner)
	steps := []struct {
		name    string
		profile string
		want    []string
	}{
		{name: "first actuation", profile: "stable-2026a", want: []string{"ig-a"}},
		{name: "same generation and label", profile: "stable-2026a", want: nil},
		{name: "label flip a to b", profile: "stable-2026b", want: []string{"ig-b"}},
		{name: "after the flip", profile: "stable-2026b", want: nil},
		{name: "label flip b to a", profile: "stable-2026a", want: []string{"ig-a"}},
		{name: "after the flip back", profile: "stable-2026a", want: nil},
		{name: "flip to b again", profile: "stable-2026b", want: []string{"ig-b"}},
	}
	for _, step := range steps {
		if _, err := r.Reconcile(ctx, profiledComponent(step.profile, false)); err != nil {
			t.Fatalf("%s: Reconcile failed: %v", step.name, err)
		}
		if diff := cmp.Diff(step.want, runner.upgradedCharts()); diff != "" {
			t.Errorf("%s: upgraded charts mismatch (-want +got):\n%s", step.name, diff)
		}
	}

	restartedRunner := &chartRecordingRunner{}
	restarted, _ := newReconciler(restartedRunner)
	if _, err := restarted.Reconcile(ctx, profiledComponent("stable-2026b", true)); err != nil {
		t.Fatalf("Reconcile after restart failed: %v", err)
	}
	if got := restartedRunner.upgradedCharts(); len(got) != 0 {
		t.Errorf("upgrades after a restart with the profile stored = %v, want none", got)
	}
}

// TestReconcile_PassesProfileLabelToHelm checks that the Component's raw xmc.dev/profile label reaches the Helm
// manager, which resolves missing and unknown labels.
func TestReconcile_PassesProfileLabelToHelm(t *testing.T) {
	tests := []struct {
		name   string
		labels map[string]any
		want   string
	}{
		{name: "profile label", labels: map[string]any{helm.ProfileLabel: "stable-2026b"}, want: "stable-2026b"},
		{name: "missing label", labels: nil, want: ""},
		{name: "unknown profile label", labels: map[string]any{helm.ProfileLabel: "stable-2099z"}, want: "stable-2099z"},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			helmMgr := &mockHelm{}
			r, err := NewReconciler(&mockCMS{}, nil, helmMgr)
			if err != nil {
				t.Fatalf("NewReconciler failed: %v", err)
			}
			metadata := map[string]any{"name": "ingestion-gateway", "namespace": "xmc", "generation": int64(1)}
			if tc.labels != nil {
				metadata["labels"] = tc.labels
			}
			u := &unstructured.Unstructured{Object: map[string]any{
				"metadata": metadata,
				"spec":     map[string]any{"enabled": true, "componentType": "COMPONENT_TYPE_CUSTOM_1P_COMPONENT"},
			}}
			if _, err := r.Reconcile(context.Background(), u); err != nil {
				t.Fatalf("Reconcile failed: %v", err)
			}
			if got := helmMgr.lastOpts.Profile; got != tc.want {
				t.Errorf("HelmComponentOptions.Profile = %q, want %q", got, tc.want)
			}
		})
	}
}

// TestReconcile_EmbeddedChartDigestChangeReinstallsOnce verifies that changing embedded chart content at the same
// CR generation triggers exactly one Helm upgrade, while a missing stored digest records the current digest without
// triggering an upgrade unless the profile also drifted.
func TestReconcile_EmbeddedChartDigestChangeReinstallsOnce(t *testing.T) {
	ctx := context.Background()
	chartsWithTemplate := func(name, templateBody string) helm.ProfileCharts {
		return helm.ProfileCharts{
			"stable-2026a": fstest.MapFS{
				"components/ingestion-gateway/Chart.yaml":            {Data: []byte("apiVersion: v2\nname: " + name + "\nversion: 0.1.0\n")},
				"components/ingestion-gateway/templates/deploy.yaml": {Data: []byte(templateBody)},
			},
			"stable-2026b": fstest.MapFS{
				"components/ingestion-gateway/Chart.yaml":            {Data: []byte("apiVersion: v2\nname: ig-b\nversion: 0.1.0\n")},
				"components/ingestion-gateway/templates/deploy.yaml": {Data: []byte("args: [--b]\n")},
			},
		}
	}
	newReconciler := func(client *fake.Clientset, runner *chartRecordingRunner, charts helm.ProfileCharts) *Reconciler {
		mgr := helm.NewK8sHelmManager(client, "xmc", "xmanager-cloud", helm.WithActionRunner(runner), helm.WithSyncExecution(true), helm.WithProfileCharts(charts))
		t.Cleanup(func() { mgr.Close() })
		r, err := NewReconciler(&mockCMS{}, nil, mgr)
		if err != nil {
			t.Fatalf("NewReconciler failed: %v", err)
		}
		return r
	}

	// 1. First actuation + steady-state same digest -> 1 upgrade, then 0.
	client := fake.NewClientset()
	runner1 := &chartRecordingRunner{}
	r1 := newReconciler(client, runner1, chartsWithTemplate("ig-v1", "args: [--old]\n"))
	if _, err := r1.Reconcile(ctx, profiledComponent("stable-2026a", false)); err != nil {
		t.Fatalf("initial Reconcile failed: %v", err)
	}
	if diff := cmp.Diff([]string{"ig-v1"}, runner1.upgradedCharts()); diff != "" {
		t.Errorf("initial upgraded charts mismatch (-want +got):\n%s", diff)
	}
	if _, err := r1.Reconcile(ctx, profiledComponent("stable-2026a", true)); err != nil {
		t.Fatalf("steady-state Reconcile failed: %v", err)
	}
	if got := runner1.upgradedCharts(); len(got) != 0 {
		t.Errorf("steady-state upgraded charts = %v, want none", got)
	}

	// 2. Restart with same embedded chart -> 0 upgrades; restart with changed template byte -> 1 upgrade, then 0.
	runnerSame := &chartRecordingRunner{}
	rSame := newReconciler(client, runnerSame, chartsWithTemplate("ig-v1", "args: [--old]\n"))
	if _, err := rSame.Reconcile(ctx, profiledComponent("stable-2026a", true)); err != nil {
		t.Fatalf("restart same-chart Reconcile failed: %v", err)
	}
	if got := runnerSame.upgradedCharts(); len(got) != 0 {
		t.Errorf("restart same-chart upgrades = %v, want none", got)
	}

	runnerV2 := &chartRecordingRunner{}
	rV2 := newReconciler(client, runnerV2, chartsWithTemplate("ig-v2", "args: [--new]\n"))
	if _, err := rV2.Reconcile(ctx, profiledComponent("stable-2026a", true)); err != nil {
		t.Fatalf("new-digest Reconcile failed: %v", err)
	}
	if diff := cmp.Diff([]string{"ig-v2"}, runnerV2.upgradedCharts()); diff != "" {
		t.Errorf("new-digest upgraded charts mismatch (-want +got):\n%s", diff)
	}
	if _, err := rV2.Reconcile(ctx, profiledComponent("stable-2026a", true)); err != nil {
		t.Fatalf("post-upgrade Reconcile failed: %v", err)
	}
	if got := runnerV2.upgradedCharts(); len(got) != 0 {
		t.Errorf("post-upgrade Reconcile = %v, want none", got)
	}

	// 3. Missing stored digest (pre-feature ConfigMap) -> no upgrade, current digest recorded; if profile also drifted -> upgrades once.
	legacyClient := fake.NewClientset(&corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: helm.ComponentValuesConfigMapName, Namespace: "xmc"},
		Data:       map[string]string{"ingestion-gateway.json": `{"ingestionGatewayDeployment":{"enabled":true},"xmc.dev/profile":"stable-2026a"}`},
	})
	runnerLegacy := &chartRecordingRunner{}
	rLegacy := newReconciler(legacyClient, runnerLegacy, chartsWithTemplate("ig-v1", "args: [--old]\n"))
	if _, err := rLegacy.Reconcile(ctx, profiledComponent("stable-2026a", true)); err != nil {
		t.Fatalf("legacy Reconcile failed: %v", err)
	}
	if got := runnerLegacy.upgradedCharts(); len(got) != 0 {
		t.Errorf("legacy missing-digest upgrades = %v, want none", got)
	}
	cm, err := legacyClient.CoreV1().ConfigMaps("xmc").Get(ctx, helm.ComponentValuesConfigMapName, metav1.GetOptions{})
	if err != nil {
		t.Fatalf("Get ConfigMap failed: %v", err)
	}
	if !strings.Contains(cm.Data["ingestion-gateway.json"], "xmc.dev/chart-digest") {
		t.Errorf("legacy ConfigMap entry missing backfilled xmc.dev/chart-digest: %s", cm.Data["ingestion-gateway.json"])
	}

	legacyDriftClient := fake.NewClientset(&corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: helm.ComponentValuesConfigMapName, Namespace: "xmc"},
		Data:       map[string]string{"ingestion-gateway.json": `{"ingestionGatewayDeployment":{"enabled":true},"xmc.dev/profile":"stable-2026a"}`},
	})
	runnerLegacyDrift := &chartRecordingRunner{}
	rLegacyDrift := newReconciler(legacyDriftClient, runnerLegacyDrift, chartsWithTemplate("ig-v1", "args: [--old]\n"))
	if _, err := rLegacyDrift.Reconcile(ctx, profiledComponent("stable-2026b", true)); err != nil {
		t.Fatalf("legacy profile-drift Reconcile failed: %v", err)
	}
	if diff := cmp.Diff([]string{"ig-b"}, runnerLegacyDrift.upgradedCharts()); diff != "" {
		t.Errorf("legacy profile-drift upgraded charts mismatch (-want +got):\n%s", diff)
	}
}
