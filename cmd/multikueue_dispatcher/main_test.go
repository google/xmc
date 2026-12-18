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

package main

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"strings"
	"testing"

	dispatcher "xmanager_cloud/pkg/multikueue_dispatcher"

	"github.com/go-logr/logr"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/tools/events"
	"sigs.k8s.io/controller-runtime/pkg/cache"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/config"
	"sigs.k8s.io/controller-runtime/pkg/healthz"
	"sigs.k8s.io/controller-runtime/pkg/manager"
	kueuev1beta2 "sigs.k8s.io/kueue/apis/kueue/v1beta2"
)

type stubCache struct {
	cache.Cache
}

func (*stubCache) GetInformer(_ context.Context, _ client.Object, _ ...cache.InformerGetOption) (cache.Informer, error) {
	return nil, nil
}

func (*stubCache) IndexField(_ context.Context, _ client.Object, _ string, _ client.IndexerFunc) error {
	return nil
}

func (*stubCache) WaitForCacheSync(_ context.Context) bool { return true }

type stubManager struct {
	manager.Manager
	scheme   *runtime.Scheme
	client   client.Client
	cache    cache.Cache
	recorder events.EventRecorder
	startErr error
	added    int
}

func (s *stubManager) GetScheme() *runtime.Scheme                        { return s.scheme }
func (s *stubManager) GetClient() client.Client                          { return s.client }
func (s *stubManager) GetCache() cache.Cache                             { return s.cache }
func (s *stubManager) GetFieldIndexer() client.FieldIndexer              { return s.cache }
func (s *stubManager) GetLogger() logr.Logger                            { return logr.Discard() }
func (s *stubManager) GetEventRecorder(string) events.EventRecorder      { return s.recorder }
func (s *stubManager) AddHealthzCheck(_ string, _ healthz.Checker) error { return nil }
func (s *stubManager) AddReadyzCheck(_ string, _ healthz.Checker) error  { return nil }
func (s *stubManager) Start(_ context.Context) error                     { return s.startErr }
func (s *stubManager) Add(manager.Runnable) error {
	s.added++
	return nil
}
func (s *stubManager) GetControllerOptions() config.Controller {
	skip := true
	return config.Controller{SkipNameValidation: &skip}
}

func TestRunWith(t *testing.T) {
	prev := slog.Default()
	t.Cleanup(func() { slog.SetDefault(prev) })

	okConfig := func() (*rest.Config, error) { return &rest.Config{}, nil }
	errConfig := func() (*rest.Config, error) { return nil, errors.New("no kubeconfig") }

	tests := []struct {
		name      string
		args      []string
		getConfig func() (*rest.Config, error)
		mgrErr    error
		startErr  error
		closeErr  error
		wantCode  int
		wantClose bool
	}{
		{name: "help flag exits 0", args: []string{"--help"}, getConfig: errConfig, wantCode: 0},
		{name: "invalid flag exits 2", args: []string{"--ordering-mode=invalid"}, getConfig: okConfig, wantCode: 2},
		{name: "config load error exits 1", args: nil, getConfig: errConfig, wantCode: 1},
		{name: "manager init error exits 1", args: nil, getConfig: okConfig, mgrErr: errors.New("init fail"), wantCode: 1, wantClose: true},
		{name: "clean shutdown on cancel exits 0", args: []string{"--leader-elect=false"}, getConfig: okConfig, startErr: context.Canceled, wantCode: 0, wantClose: true},
		{name: "start error exits 1 and closes", args: nil, getConfig: okConfig, startErr: errors.New("boom"), closeErr: errors.New("close err"), wantCode: 1, wantClose: true},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			var logs bytes.Buffer
			closed := false
			opts := dispatcher.RuntimeOptions{
				ManagerFactory: func(_ *rest.Config, _ manager.Options) (manager.Manager, error) {
					if tt.mgrErr != nil {
						return nil, tt.mgrErr
					}
					return &stubManager{cache: &stubCache{}, startErr: tt.startErr}, nil
				},
				Cleanups: []func() error{
					func() error { closed = true; return tt.closeErr },
				},
			}
			got := runWith(tt.args, &logs, tt.getConfig, opts)
			if got != tt.wantCode {
				t.Errorf("runWith() = %d, want %d (logs=%s)", got, tt.wantCode, logs.String())
			}
			if tt.wantClose && !closed {
				t.Error("expected runtime Close() cleanup to run")
			}
		})
	}
}

func TestDefaultRuntimeOptionsWiresReconciler(t *testing.T) {
	prev := slog.Default()
	t.Cleanup(func() { slog.SetDefault(prev) })

	scheme := runtime.NewScheme()
	if err := kueuev1beta2.AddToScheme(scheme); err != nil {
		t.Fatalf("kueuev1beta2.AddToScheme() error = %v", err)
	}
	mgr := &stubManager{
		scheme:   scheme,
		client:   fake.NewClientBuilder().WithScheme(scheme).Build(),
		cache:    &stubCache{},
		recorder: events.NewFakeRecorder(4),
		startErr: context.Canceled,
	}
	var logs bytes.Buffer
	opts := defaultRuntimeOptions()
	opts.ManagerFactory = func(_ *rest.Config, _ manager.Options) (manager.Manager, error) {
		return mgr, nil
	}
	okConfig := func() (*rest.Config, error) { return &rest.Config{}, nil }
	if code := runWith([]string{"--leader-elect=false"}, &logs, okConfig, opts); code != 0 {
		t.Fatalf("runWith(defaultRuntimeOptions) = %d, want 0 (logs=%s)", code, logs.String())
	}
	if mgr.added != 1 {
		t.Errorf("expected 1 controller registered via defaultRuntimeOptions, got %d", mgr.added)
	}
	if !strings.Contains(logs.String(), "using no-op fallback") {
		t.Errorf("expected WARN fallback log from defaultRuntimeOptions, got: %s", logs.String())
	}
}
