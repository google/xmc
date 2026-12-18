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

// Package crreadertest provides concurrency-safe in-memory test doubles for pkg/components/crreader.
package crreadertest

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"xmanager_cloud/pkg/components/crreader"
)

// FakeGetter is a concurrency-safe in-memory test double for crreader.Getter.
type FakeGetter struct {
	mu         sync.RWMutex
	Component  *unstructured.Unstructured
	Components map[string]*unstructured.Unstructured
	Err        error
}

var _ crreader.Getter = (*FakeGetter)(nil)

// GetComponent returns the configured error, the keyed Component from Components ("namespace/name" or "name"),
// the fallback single Component field, or a Kubernetes NotFound error if no component matches.
func (f *FakeGetter) GetComponent(_ context.Context, namespace, name string) (*unstructured.Unstructured, error) {
	if f == nil {
		return nil, apierrors.NewNotFound(crreader.ComponentGVR().GroupResource(), name)
	}
	f.mu.RLock()
	defer f.mu.RUnlock()

	if f.Err != nil {
		return nil, f.Err
	}
	if f.Components != nil {
		if comp, ok := f.Components[namespace+"/"+name]; ok && comp != nil {
			return comp.DeepCopy(), nil
		}
		if comp, ok := f.Components[name]; ok && comp != nil {
			return comp.DeepCopy(), nil
		}
	}
	if f.Component != nil {
		return f.Component.DeepCopy(), nil
	}
	return nil, apierrors.NewNotFound(crreader.ComponentGVR().GroupResource(), name)
}

// FakeSecretReader is a concurrency-safe in-memory test double for crreader.SecretReader.
type FakeSecretReader struct {
	mu      sync.RWMutex
	Secrets map[string]map[string]string
	Err     error
}

var _ crreader.SecretReader = (*FakeSecretReader)(nil)

// GetSecretValue returns the configured error or looks up key in Secrets["namespace/name"] or
// Secrets["name"]. A missing Secret is a Kubernetes NotFound error, as from the API server.
func (f *FakeSecretReader) GetSecretValue(_ context.Context, namespace, name, key string) (string, error) {
	if f == nil {
		return "", fmt.Errorf("secret reader is nil")
	}
	f.mu.RLock()
	defer f.mu.RUnlock()

	if f.Err != nil {
		return "", f.Err
	}
	data := f.lookupSecret(namespace, name)
	if data == nil {
		return "", apierrors.NewNotFound(schema.GroupResource{Resource: "secrets"}, name)
	}
	val, ok := data[key]
	if !ok {
		return "", fmt.Errorf("secret %s/%s missing key %q", namespace, name, key)
	}
	return strings.TrimRight(val, "\r\n"), nil
}

func (f *FakeSecretReader) lookupSecret(namespace, name string) map[string]string {
	if f.Secrets == nil {
		return nil
	}
	if data, ok := f.Secrets[namespace+"/"+name]; ok {
		return data
	}
	return f.Secrets[name]
}

// IsolateInvalidKubeconfig clears in-cluster discovery env vars and points KUBECONFIG at an
// unparseable temporary file so crreader.NewK8sGetter and NewK8sSecretReader deterministically fail.
func IsolateInvalidKubeconfig(tb testing.TB) {
	tb.Helper()
	tb.Setenv("KUBERNETES_SERVICE_HOST", "")
	tb.Setenv("KUBERNETES_SERVICE_PORT", "")
	badKubeconfig := filepath.Join(tb.TempDir(), "bad-kubeconfig")
	if err := os.WriteFile(badKubeconfig, []byte(":::invalid:::"), 0600); err != nil {
		tb.Fatalf("failed to write invalid kubeconfig: %v", err)
	}
	tb.Setenv("KUBECONFIG", badKubeconfig)
}
