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

package multikueue_dispatcher

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/google/go-cmp/cmp"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	"k8s.io/client-go/rest"
	"sigs.k8s.io/controller-runtime/pkg/cache"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/healthz"
	"sigs.k8s.io/controller-runtime/pkg/manager"
	kueuev1beta2 "sigs.k8s.io/kueue/apis/kueue/v1beta2"
)

func defaultTestConfig(t *testing.T) Config {
	t.Helper()
	cfg, err := ParseFlags(nil)
	if err != nil {
		t.Fatalf("ParseFlags(nil) error = %v", err)
	}
	return cfg
}

func TestParseFlags(t *testing.T) {
	wantDefaults := Config{
		DispatcherName: "multikueue-dispatcher.xmc.google.com/dispatcher", AnnotationPrefix: "multikueue-dispatcher.xmc.google.com",
		OrderingMode: OrderingModePackFirst, KueueNamespace: "kueue-system",
		WarmWidenTimeout: 30 * time.Second, ColdWidenTimeout: 5 * time.Minute, WorkloadFailureTTL: 2 * time.Hour,
		WorkloadRetryDelay: 60 * time.Second, FleetCooldownTTL: 15 * time.Minute, UnscheduledThreshold: 8 * time.Minute,
		MaxCrossRegionEvictions: 9, GCSFuseCPUOverhead: "250m", GCSFuseMemoryOverhead: "256Mi", GCSFuseEphemeralStorageOverhead: "5Gi",
		LeaderElect: true, LeaderElectionID: "multikueue-dispatcher", MetricsBindAddress: "127.0.0.1:8080", HealthProbeBindAddress: ":8081",
	}
	wantOverrides := Config{
		DispatcherName: "custom.io/dispatcher", AnnotationPrefix: "custom.io",
		OrderingMode: OrderingModeTierFirst, KueueNamespace: "custom-kueue",
		WarmWidenTimeout: 45 * time.Second, ColdWidenTimeout: 7 * time.Minute,
		WorkloadFailureTTL: 3 * time.Hour, WorkloadRetryDelay: 90 * time.Second,
		FleetCooldownTTL: 20 * time.Minute, UnscheduledThreshold: 10 * time.Minute, MaxCrossRegionEvictions: 4,
		GCSFuseCPUOverhead: "500m", GCSFuseMemoryOverhead: "512Mi", GCSFuseEphemeralStorageOverhead: "10Gi",
		LeaderElect: false, LeaderElectionID: "",
		MetricsBindAddress: "127.0.0.1:9090", HealthProbeBindAddress: ":9091",
	}

	tests := []struct {
		name    string
		args    []string
		want    Config
		wantErr bool
	}{
		{name: "defaults", args: nil, want: wantDefaults},
		{
			name: "all flags overridden",
			args: []string{
				"--dispatcher-name=custom.io/dispatcher", "--annotation-prefix=custom.io",
				"--ordering-mode=tier-first", "--kueue-namespace=custom-kueue",
				"--warm-widen-timeout=45s", "--cold-widen-timeout=7m",
				"--workload-failure-ttl=3h", "--workload-retry-delay=90s",
				"--fleet-cooldown-ttl=20m", "--unscheduled-threshold=10m",
				"--max-cross-region-evictions=4", "--gcsfuse-cpu-overhead=500m",
				"--gcsfuse-memory-overhead=512Mi", "--gcsfuse-ephemeral-storage-overhead=10Gi",
				"--leader-elect=false", "--leader-election-id=",
				"--metrics-bind-address=127.0.0.1:9090", "--health-probe-bind-address=:9091",
			},
			want: wantOverrides,
		},
		{
			name: "whitespace trimmed from string flags",
			args: []string{
				"--dispatcher-name= custom.io/dispatcher ", "--annotation-prefix= custom.io ",
				"--ordering-mode= tier-first ", "--kueue-namespace= custom-kueue ",
				"--warm-widen-timeout=45s", "--cold-widen-timeout=7m",
				"--workload-failure-ttl=3h", "--workload-retry-delay=90s",
				"--fleet-cooldown-ttl=20m", "--unscheduled-threshold=10m",
				"--max-cross-region-evictions=4", "--gcsfuse-cpu-overhead= 500m ",
				"--gcsfuse-memory-overhead= 512Mi ", "--gcsfuse-ephemeral-storage-overhead= 10Gi ",
				"--leader-elect=false", "--leader-election-id=   ",
				"--metrics-bind-address= 127.0.0.1:9090 ", "--health-probe-bind-address= :9091 ",
			},
			want: wantOverrides,
		},
		{name: "unknown flag", args: []string{"--nope"}, wantErr: true},
		{name: "positional args", args: []string{"extra"}, wantErr: true},
		{name: "invalid ordering mode", args: []string{"--ordering-mode=random"}, wantErr: true},
		{name: "empty dispatcher name", args: []string{"--dispatcher-name="}, wantErr: true},
		{name: "empty kueue namespace", args: []string{"--kueue-namespace="}, wantErr: true},
		{name: "trailing slash annotation prefix", args: []string{"--annotation-prefix=x.io/"}, wantErr: true},
		{name: "trailing slash with space annotation prefix", args: []string{"--annotation-prefix=x.io/ "}, wantErr: true},
		{name: "empty leader election id when enabled", args: []string{"--leader-election-id="}, wantErr: true},
		{name: "negative max evictions", args: []string{"--max-cross-region-evictions=-1"}, wantErr: true},
		{name: "zero duration", args: []string{"--warm-widen-timeout=0s"}, wantErr: true},
		{name: "retry exceeds failure ttl", args: []string{"--workload-failure-ttl=30s", "--workload-retry-delay=60s"}, wantErr: true},
		{name: "invalid gcsfuse quantity", args: []string{"--gcsfuse-cpu-overhead=not-a-qty"}, wantErr: true},
		{name: "negative gcsfuse quantity", args: []string{"--gcsfuse-memory-overhead=-1Mi"}, wantErr: true},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got, err := ParseFlags(tt.args)
			if (err != nil) != tt.wantErr {
				t.Fatalf("ParseFlags(%v) error = %v, wantErr %v", tt.args, err, tt.wantErr)
			}
			if tt.wantErr {
				return
			}
			if diff := cmp.Diff(tt.want, got); diff != "" {
				t.Errorf("ParseFlags(%v) mismatch (-want +got):\n%s", tt.args, diff)
			}
		})
	}
}

func TestGCSFuseOverhead(t *testing.T) {
	cfg := defaultTestConfig(t)
	got, err := cfg.GCSFuseOverhead()
	if err != nil {
		t.Fatalf("GCSFuseOverhead() error = %v", err)
	}
	want := corev1.ResourceList{
		corev1.ResourceCPU:              resource.MustParse("250m"),
		corev1.ResourceMemory:           resource.MustParse("256Mi"),
		corev1.ResourceEphemeralStorage: resource.MustParse("5Gi"),
	}
	for res, wantQ := range want {
		gotQ := got[res]
		if gotQ.Cmp(wantQ) != 0 {
			t.Errorf("overhead[%s] = %s, want %s", res, gotQ.String(), wantQ.String())
		}
	}
}

type fakeCache struct {
	cache.Cache
	synced      bool
	informerErr error
	gotWorkload bool
}

func (f *fakeCache) GetInformer(_ context.Context, obj client.Object, _ ...cache.InformerGetOption) (cache.Informer, error) {
	if _, ok := obj.(*kueuev1beta2.Workload); ok {
		f.gotWorkload = true
	}
	return nil, f.informerErr
}

func (f *fakeCache) WaitForCacheSync(_ context.Context) bool { return f.synced }

type fakeManager struct {
	manager.Manager
	cache                   cache.Cache
	healthzErr, readyzErr   error
	startErr                error
	started                 bool
	healthzName, readyzName string
}

func (f *fakeManager) GetCache() cache.Cache { return f.cache }
func (f *fakeManager) AddHealthzCheck(name string, _ healthz.Checker) error {
	f.healthzName = name
	return f.healthzErr
}
func (f *fakeManager) AddReadyzCheck(name string, _ healthz.Checker) error {
	f.readyzName = name
	return f.readyzErr
}
func (f *fakeManager) Start(_ context.Context) error {
	f.started = true
	return f.startErr
}

func TestNewRuntimeLifecycleAndRollbacks(t *testing.T) {
	t.Run("validation errors", func(t *testing.T) {
		if _, err := NewRuntime(context.Background(), nil, defaultTestConfig(t), RuntimeOptions{}); err == nil {
			t.Fatal("NewRuntime(nil restCfg) = nil, want error")
		}
		bad := defaultTestConfig(t)
		bad.OrderingMode = "bad"
		if _, err := NewRuntime(context.Background(), &rest.Config{}, bad, RuntimeOptions{}); err == nil {
			t.Fatal("NewRuntime(bad cfg) = nil, want error")
		}
		whitespacePrefix := defaultTestConfig(t)
		whitespacePrefix.AnnotationPrefix = "x.io/ "
		if err := whitespacePrefix.Validate(); err == nil {
			t.Fatal("Validate(untrimmed trailing slash prefix) = nil, want error")
		}
	})

	t.Run("happy path probes setup and idempotent LIFO close", func(t *testing.T) {
		fc := &fakeCache{synced: false}
		fm := &fakeManager{cache: fc}
		var order []string
		var logBuf bytes.Buffer
		setupCalled := false
		rt, err := NewRuntime(context.Background(), &rest.Config{}, defaultTestConfig(t), RuntimeOptions{
			Logger: slog.New(slog.NewTextHandler(&logBuf, nil)),
			ManagerFactory: func(_ *rest.Config, opts manager.Options) (manager.Manager, error) {
				if !opts.Scheme.Recognizes(kueuev1beta2.GroupVersion.WithKind("Workload")) {
					return nil, errors.New("kueue Workload not registered in scheme")
				}
				if !opts.LeaderElection || opts.LeaderElectionID != "multikueue-dispatcher" || opts.LeaderElectionNamespace != "kueue-system" || !opts.LeaderElectionReleaseOnCancel {
					return nil, errors.New("unexpected leader election manager options")
				}
				if opts.Metrics.BindAddress != "127.0.0.1:8080" || opts.HealthProbeBindAddress != ":8081" {
					return nil, errors.New("unexpected metrics or health probe bind address")
				}
				return fm, nil
			},
			Setup: func(_ context.Context, _ manager.Manager, cfg Config) error {
				setupCalled = cfg.DispatcherName != ""
				return nil
			},
			Cleanups: []func() error{
				func() error { order = append(order, "first"); return errors.New("c1") },
				func() error { order = append(order, "second"); return nil },
			},
		})
		if err != nil {
			t.Fatalf("NewRuntime() error = %v", err)
		}
		if !fc.gotWorkload || !setupCalled || fm.healthzName != "ping" || fm.readyzName != "cache-sync" {
			t.Fatalf("unexpected wiring state: gotWorkload=%v setupCalled=%v healthz=%q readyz=%q", fc.gotWorkload, setupCalled, fm.healthzName, fm.readyzName)
		}
		checkers := rt.HealthCheckers()
		req := httptest.NewRequest(http.MethodGet, "/readyz", nil)
		if err := checkers["healthz"](req); err != nil {
			t.Errorf("healthz check error = %v", err)
		}
		if err := checkers["readyz"](req); err == nil {
			t.Error("readyz passed before cache sync, want error")
		}
		fc.synced = true
		if err := checkers["readyz"](req); err != nil {
			t.Errorf("readyz after sync error = %v", err)
		}
		delete(checkers, "healthz")
		if _, ok := rt.HealthCheckers()["healthz"]; !ok {
			t.Error("HealthCheckers() did not return a defensive copy")
		}
		if err := rt.Start(context.Background()); err != nil || !fm.started {
			t.Errorf("Start() err=%v started=%v", err, fm.started)
		}
		if err := rt.Close(); err == nil {
			t.Error("Close() = nil, want joined cleanup error")
		}
		_ = rt.Close()
		if diff := cmp.Diff([]string{"second", "first"}, order); diff != "" {
			t.Errorf("Close() cleanup order mismatch (-want +got):\n%s", diff)
		}
	})

	t.Run("standalone warning when no setup hooks", func(t *testing.T) {
		var logBuf bytes.Buffer
		_, err := NewRuntime(context.Background(), &rest.Config{}, defaultTestConfig(t), RuntimeOptions{
			Logger:         slog.New(slog.NewTextHandler(&logBuf, nil)),
			ManagerFactory: func(_ *rest.Config, _ manager.Options) (manager.Manager, error) { return &fakeManager{}, nil },
		})
		if err != nil {
			t.Fatalf("NewRuntime() error = %v", err)
		}
		if !strings.Contains(logBuf.String(), "WARN") {
			t.Errorf("expected WARN fallback log, got: %s", logBuf.String())
		}
	})

	t.Run("startup failures trigger LIFO rollback", func(t *testing.T) {
		cases := []struct {
			name string
			opts func(rec *[]string) RuntimeOptions
		}{
			{
				name: "manager factory error",
				opts: func(rec *[]string) RuntimeOptions {
					return RuntimeOptions{
						ManagerFactory: func(_ *rest.Config, _ manager.Options) (manager.Manager, error) { return nil, errors.New("boom") },
						Cleanups:       []func() error{func() error { *rec = append(*rec, "a"); return nil }, func() error { *rec = append(*rec, "b"); return nil }},
					}
				},
			},
			{
				name: "informer error",
				opts: func(rec *[]string) RuntimeOptions {
					return RuntimeOptions{
						ManagerFactory: func(_ *rest.Config, _ manager.Options) (manager.Manager, error) {
							return &fakeManager{cache: &fakeCache{informerErr: errors.New("informer")}}, nil
						},
						Cleanups: []func() error{func() error { *rec = append(*rec, "a"); return nil }},
					}
				},
			},
			{
				name: "healthz error",
				opts: func(rec *[]string) RuntimeOptions {
					return RuntimeOptions{
						ManagerFactory: func(_ *rest.Config, _ manager.Options) (manager.Manager, error) {
							return &fakeManager{healthzErr: errors.New("hz")}, nil
						},
						Cleanups: []func() error{func() error { *rec = append(*rec, "a"); return nil }},
					}
				},
			},
			{
				name: "setup hook error",
				opts: func(rec *[]string) RuntimeOptions {
					return RuntimeOptions{
						ManagerFactory: func(_ *rest.Config, _ manager.Options) (manager.Manager, error) { return &fakeManager{}, nil },
						Setup:          func(_ context.Context, _ manager.Manager, _ Config) error { return errors.New("setup") },
						Cleanups:       []func() error{func() error { *rec = append(*rec, "a"); return nil }},
					}
				},
			},
		}
		for _, tc := range cases {
			t.Run(tc.name, func(t *testing.T) {
				var rolledBack []string
				if _, err := NewRuntime(context.Background(), &rest.Config{}, defaultTestConfig(t), tc.opts(&rolledBack)); err == nil {
					t.Fatal("NewRuntime() = nil error, want error")
				}
				if len(rolledBack) == 0 {
					t.Fatal("expected LIFO rollback cleanups to run on startup error")
				}
			})
		}
	})
}
