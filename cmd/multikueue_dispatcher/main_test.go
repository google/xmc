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
	"testing"

	dispatcher "xmanager_cloud/pkg/multikueue_dispatcher"

	"k8s.io/client-go/rest"
	"sigs.k8s.io/controller-runtime/pkg/cache"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/healthz"
	"sigs.k8s.io/controller-runtime/pkg/manager"
)

type stubCache struct {
	cache.Cache
}

func (*stubCache) GetInformer(_ context.Context, _ client.Object, _ ...cache.InformerGetOption) (cache.Informer, error) {
	return nil, nil
}

func (*stubCache) WaitForCacheSync(_ context.Context) bool { return true }

type stubManager struct {
	manager.Manager
	cache    cache.Cache
	startErr error
}

func (s *stubManager) GetCache() cache.Cache                             { return s.cache }
func (s *stubManager) AddHealthzCheck(_ string, _ healthz.Checker) error { return nil }
func (s *stubManager) AddReadyzCheck(_ string, _ healthz.Checker) error  { return nil }
func (s *stubManager) Start(_ context.Context) error                     { return s.startErr }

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
