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

package crreadertest

import (
	"context"
	"errors"
	"testing"

	"github.com/google/go-cmp/cmp"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"xmanager_cloud/pkg/components/crreader"
)

func baselineTestComponent() *unstructured.Unstructured {
	return &unstructured.Unstructured{
		Object: map[string]any{
			"apiVersion": "xmc.dev/v1alpha1",
			"kind":       "Component",
			"metadata": map[string]any{
				"name":      "clickhouse",
				"namespace": "xmc",
			},
			"spec": map[string]any{
				"enabled": true,
			},
		},
	}
}

func TestFakeGetter(t *testing.T) {
	t.Parallel()
	ctx := context.Background()

	var nilFake *FakeGetter
	if _, err := nilFake.GetComponent(ctx, "xmc", "clickhouse"); !apierrors.IsNotFound(err) {
		t.Errorf("nilFake.GetComponent() err = %v, want NotFound", err)
	}

	errFake := &FakeGetter{Err: errors.New("boom")}
	if _, err := errFake.GetComponent(ctx, "xmc", "clickhouse"); err == nil {
		t.Errorf("errFake.GetComponent() succeeded, want error")
	}

	compA := baselineTestComponent()
	compB := &unstructured.Unstructured{
		Object: map[string]any{
			"metadata": map[string]any{"name": "redpanda", "namespace": "custom"},
		},
	}
	mapFake := &FakeGetter{
		Component: compA,
		Components: map[string]*unstructured.Unstructured{
			"custom/redpanda": compB,
			"by-name-only":    compB,
		},
	}

	gotNS, err := mapFake.GetComponent(ctx, "custom", "redpanda")
	if err != nil {
		t.Fatalf("GetComponent(custom/redpanda) error: %v", err)
	}
	if diff := cmp.Diff(compB.Object, gotNS.Object); diff != "" {
		t.Errorf("GetComponent(custom/redpanda) mismatch (-want +got):\n%s", diff)
	}

	gotByName, err := mapFake.GetComponent(ctx, "other", "by-name-only")
	if err != nil {
		t.Fatalf("GetComponent(by-name-only) error: %v", err)
	}
	if diff := cmp.Diff(compB.Object, gotByName.Object); diff != "" {
		t.Errorf("GetComponent(by-name-only) mismatch (-want +got):\n%s", diff)
	}

	gotFallback, err := mapFake.GetComponent(ctx, "xmc", "clickhouse")
	if err != nil {
		t.Fatalf("GetComponent(fallback) error: %v", err)
	}
	if diff := cmp.Diff(compA.Object, gotFallback.Object); diff != "" {
		t.Errorf("GetComponent(fallback) mismatch (-want +got):\n%s", diff)
	}
	gotFallback.Object["mutated"] = true
	if _, ok := compA.Object["mutated"]; ok {
		t.Errorf("GetComponent did not DeepCopy returned Unstructured")
	}

	emptyFake := &FakeGetter{}
	if _, err := emptyFake.GetComponent(ctx, "xmc", "missing"); !apierrors.IsNotFound(err) {
		t.Errorf("emptyFake.GetComponent() err = %v, want NotFound", err)
	}
}

func TestFakeSecretReader(t *testing.T) {
	t.Parallel()
	ctx := context.Background()

	var nilFake *FakeSecretReader
	if _, err := nilFake.GetSecretValue(ctx, "xmc", "clickhouse-secret", "clickhouse-password"); err == nil {
		t.Errorf("nilFake.GetSecretValue() succeeded, want error")
	}

	errFake := &FakeSecretReader{Err: errors.New("boom")}
	if _, err := errFake.GetSecretValue(ctx, "xmc", "clickhouse-secret", "clickhouse-password"); err == nil {
		t.Errorf("errFake.GetSecretValue() succeeded, want error")
	}

	fake := &FakeSecretReader{
		Secrets: map[string]map[string]string{
			"xmc/clickhouse-secret": {"clickhouse-password": " pw \r\n"},
			"by-name-only":          {"password": "plain"},
		},
	}

	got, err := fake.GetSecretValue(ctx, "xmc", "clickhouse-secret", "clickhouse-password")
	if err != nil {
		t.Fatalf("GetSecretValue(xmc/clickhouse-secret) error: %v", err)
	}
	if got != " pw " {
		t.Errorf("GetSecretValue() = %q, want %q", got, " pw ")
	}

	gotByName, err := fake.GetSecretValue(ctx, "other", "by-name-only", "password")
	if err != nil {
		t.Fatalf("GetSecretValue(by-name-only) error: %v", err)
	}
	if gotByName != "plain" {
		t.Errorf("GetSecretValue(by-name-only) = %q, want %q", gotByName, "plain")
	}

	if _, err := fake.GetSecretValue(ctx, "xmc", "clickhouse-secret", "missing-key"); err == nil {
		t.Errorf("GetSecretValue(missing-key) succeeded, want error")
	}
	if _, err := fake.GetSecretValue(ctx, "xmc", "missing-secret", "clickhouse-password"); !apierrors.IsNotFound(err) {
		t.Errorf("GetSecretValue(missing-secret) error = %v, want NotFound", err)
	}
	if _, err := (&FakeSecretReader{}).GetSecretValue(ctx, "xmc", "s", "k"); err == nil {
		t.Errorf("empty FakeSecretReader.GetSecretValue() succeeded, want error")
	}
}

func TestIsolateInvalidKubeconfig(t *testing.T) {
	IsolateInvalidKubeconfig(t)

	if _, err := crreader.NewK8sGetter(); err == nil {
		t.Error("NewK8sGetter() with isolated invalid kubeconfig succeeded, want error")
	}
	if _, err := crreader.NewK8sSecretReader(); err == nil {
		t.Error("NewK8sSecretReader() with isolated invalid kubeconfig succeeded, want error")
	}
}
