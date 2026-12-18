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

// Package multikueue_dispatcher implements the standalone, Kueue-native External MultiKueue
// Dispatcher configuration, CLI flag parser, and Tier 2 runtime composition root.
package multikueue_dispatcher

import (
	"cmp"
	"context"
	"errors"
	"flag"
	"fmt"
	"log/slog"
	"maps"
	"net/http"
	"slices"
	"strings"
	"sync"
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/client-go/rest"
	"sigs.k8s.io/controller-runtime/pkg/cache"
	"sigs.k8s.io/controller-runtime/pkg/healthz"
	"sigs.k8s.io/controller-runtime/pkg/manager"
	metricsserver "sigs.k8s.io/controller-runtime/pkg/metrics/server"
	kueuev1beta2 "sigs.k8s.io/kueue/apis/kueue/v1beta2"
)

// OrderingMode selects the primary sorting criterion among healthy candidate clusters.
type OrderingMode string

const (
	// OrderingModePackFirst ranks warm partial/idle node fits ahead of cluster priority.
	OrderingModePackFirst OrderingMode = "pack-first"
	// OrderingModeTierFirst ranks cluster priority ahead of placement fit level.
	OrderingModeTierFirst OrderingMode = "tier-first"
)

// Config holds all CLI flags and validated settings for the external MultiKueue dispatcher.
type Config struct {
	// DispatcherName is the external MultiKueue dispatcher name configured in Kueue.
	DispatcherName string
	// AnnotationPrefix is the prefix for dispatcher annotations and cluster labels (no trailing slash).
	AnnotationPrefix string
	// OrderingMode selects healthy cluster ranking order ("pack-first" or "tier-first").
	OrderingMode OrderingMode
	// KueueNamespace is the namespace holding Kueue secrets and the leader election Lease.
	KueueNamespace string
	// WarmWidenTimeout bounds how long a warm placement waits before widening nominations.
	WarmWidenTimeout time.Duration
	// ColdWidenTimeout bounds how long a cold scale-up placement waits before widening nominations.
	ColdWidenTimeout time.Duration
	// WorkloadFailureTTL is how long a failed cluster remains demoted for a workload.
	WorkloadFailureTTL time.Duration
	// WorkloadRetryDelay is the minimum backoff before retrying a failed cluster for a workload.
	WorkloadRetryDelay time.Duration
	// FleetCooldownTTL is how long a cluster stays on fleet-wide stockout cooldown for cold placements.
	FleetCooldownTTL time.Duration
	// UnscheduledThreshold is how long a pod may stay Unschedulable before triggering stockout recovery.
	UnscheduledThreshold time.Duration
	// MaxCrossRegionEvictions caps cross-region evictions per workload.
	MaxCrossRegionEvictions int
	// GCSFuseCPUOverhead is the per-pod CPU overhead added for pending pods with GKE GCS FUSE enabled.
	GCSFuseCPUOverhead string
	// GCSFuseMemoryOverhead is the per-pod memory overhead added for pending pods with GKE GCS FUSE enabled.
	GCSFuseMemoryOverhead string
	// GCSFuseEphemeralStorageOverhead is the per-pod ephemeral-storage overhead for GKE GCS FUSE pods.
	GCSFuseEphemeralStorageOverhead string
	// LeaderElect enables Kubernetes Lease leader election.
	LeaderElect bool
	// LeaderElectionID is the Kubernetes Lease name when LeaderElect is true.
	LeaderElectionID string
	// MetricsBindAddress is the listen address for Prometheus metrics; "0" disables metrics.
	MetricsBindAddress string
	// HealthProbeBindAddress is the listen address for /healthz and /readyz endpoints.
	HealthProbeBindAddress string
}

// ParseFlags parses CLI arguments with production defaults into a validated Config.
func ParseFlags(args []string) (Config, error) {
	var cfg Config
	var mode string
	fs := flag.NewFlagSet("multikueue-dispatcher", flag.ContinueOnError)
	fs.StringVar(&cfg.DispatcherName, "dispatcher-name", "multikueue-dispatcher.xmc.google.com/dispatcher", "External MultiKueue dispatcher name.")
	fs.StringVar(&cfg.AnnotationPrefix, "annotation-prefix", "multikueue-dispatcher.xmc.google.com", "Annotation and label prefix.")
	fs.StringVar(&mode, "ordering-mode", string(OrderingModePackFirst), "Cluster ordering mode (pack-first or tier-first).")
	fs.StringVar(&cfg.KueueNamespace, "kueue-namespace", "kueue-system", "Namespace holding Kueue secrets and leader Lease.")
	fs.DurationVar(&cfg.WarmWidenTimeout, "warm-widen-timeout", 30*time.Second, "Warm placement widening timeout.")
	fs.DurationVar(&cfg.ColdWidenTimeout, "cold-widen-timeout", 5*time.Minute, "Cold placement widening timeout.")
	fs.DurationVar(&cfg.WorkloadFailureTTL, "workload-failure-ttl", 2*time.Hour, "Per-workload cluster failure TTL.")
	fs.DurationVar(&cfg.WorkloadRetryDelay, "workload-retry-delay", 60*time.Second, "Per-workload retry delay after failure.")
	fs.DurationVar(&cfg.FleetCooldownTTL, "fleet-cooldown-ttl", 15*time.Minute, "Fleet-wide stockout cooldown TTL.")
	fs.DurationVar(&cfg.UnscheduledThreshold, "unscheduled-threshold", 8*time.Minute, "Unscheduled pod stockout threshold.")
	fs.IntVar(&cfg.MaxCrossRegionEvictions, "max-cross-region-evictions", 9, "Maximum cross-region evictions per workload.")
	fs.StringVar(&cfg.GCSFuseCPUOverhead, "gcsfuse-cpu-overhead", "250m", "Per-pod GCS FUSE CPU overhead.")
	fs.StringVar(&cfg.GCSFuseMemoryOverhead, "gcsfuse-memory-overhead", "256Mi", "Per-pod GCS FUSE memory overhead.")
	fs.StringVar(&cfg.GCSFuseEphemeralStorageOverhead, "gcsfuse-ephemeral-storage-overhead", "5Gi", "Per-pod GCS FUSE ephemeral-storage overhead.")
	fs.BoolVar(&cfg.LeaderElect, "leader-elect", true, "Enable Kubernetes Lease leader election.")
	fs.StringVar(&cfg.LeaderElectionID, "leader-election-id", "multikueue-dispatcher", "Leader election Lease name.")
	fs.StringVar(&cfg.MetricsBindAddress, "metrics-bind-address", "127.0.0.1:8080", "Prometheus metrics bind address (\"0\" disables metrics).")
	fs.StringVar(&cfg.HealthProbeBindAddress, "health-probe-bind-address", ":8081", "Health probe bind address.")
	if err := fs.Parse(args); err != nil {
		return Config{}, err
	}
	if fs.NArg() > 0 {
		return Config{}, fmt.Errorf("unexpected positional arguments: %v", fs.Args())
	}
	for _, p := range [...]*string{
		&cfg.DispatcherName,
		&cfg.AnnotationPrefix,
		&cfg.KueueNamespace,
		&cfg.LeaderElectionID,
		&cfg.MetricsBindAddress,
		&cfg.HealthProbeBindAddress,
		&cfg.GCSFuseCPUOverhead,
		&cfg.GCSFuseMemoryOverhead,
		&cfg.GCSFuseEphemeralStorageOverhead,
		&mode,
	} {
		*p = strings.TrimSpace(*p)
	}
	cfg.OrderingMode = OrderingMode(mode)
	return cfg, cfg.Validate()
}

// Validate checks that all Config fields satisfy operational invariants.
func (c Config) Validate() error {
	prefix := strings.TrimSpace(c.AnnotationPrefix)
	if strings.TrimSpace(c.DispatcherName) == "" || strings.TrimSpace(c.KueueNamespace) == "" || prefix == "" || strings.HasSuffix(prefix, "/") {
		return errors.New("dispatcher-name, kueue-namespace, and non-slash-terminated annotation-prefix are required")
	}
	if c.OrderingMode != OrderingModePackFirst && c.OrderingMode != OrderingModeTierFirst {
		return fmt.Errorf("ordering-mode must be %q or %q, got %q", OrderingModePackFirst, OrderingModeTierFirst, c.OrderingMode)
	}
	if (c.LeaderElect && strings.TrimSpace(c.LeaderElectionID) == "") || c.MaxCrossRegionEvictions < 0 {
		return errors.New("leader-election-id is required when leader-elect is true and max-cross-region-evictions must be non-negative")
	}
	if err := c.validateBindAddresses(); err != nil {
		return err
	}
	if min(c.WarmWidenTimeout, c.ColdWidenTimeout, c.WorkloadFailureTTL, c.WorkloadRetryDelay, c.FleetCooldownTTL, c.UnscheduledThreshold) <= 0 || c.WorkloadRetryDelay > c.WorkloadFailureTTL {
		return errors.New("all durations must be positive and workload-retry-delay must not exceed workload-failure-ttl")
	}
	_, err := c.GCSFuseOverhead()
	return err
}

func (c Config) validateBindAddresses() error {
	if strings.TrimSpace(c.MetricsBindAddress) == "" {
		return errors.New(`metrics-bind-address must be set (use "0" to disable metrics)`)
	}
	healthAddr := strings.TrimSpace(c.HealthProbeBindAddress)
	if healthAddr == "" || healthAddr == "0" {
		return fmt.Errorf(`health-probe-bind-address must be a listen address ("" and "0" disable probes), got %q`, c.HealthProbeBindAddress)
	}
	return nil
}

// GCSFuseOverhead parses configured per-pod GCS FUSE sidecar overhead quantities.
func (c Config) GCSFuseOverhead() (corev1.ResourceList, error) {
	out := make(corev1.ResourceList, 3)
	raws := [3]string{
		c.GCSFuseCPUOverhead,
		c.GCSFuseMemoryOverhead,
		c.GCSFuseEphemeralStorageOverhead,
	}
	for i, res := range [3]corev1.ResourceName{
		corev1.ResourceCPU,
		corev1.ResourceMemory,
		corev1.ResourceEphemeralStorage,
	} {
		q, err := resource.ParseQuantity(raws[i])
		if err != nil {
			return nil, fmt.Errorf("parse gcsfuse %s overhead %q: %w", res, raws[i], err)
		}
		if q.Sign() < 0 {
			return nil, fmt.Errorf("gcsfuse %s overhead must be non-negative", res)
		}
		out[res] = q
	}
	return out, nil
}

// RuntimeOptions configures optional collaborators and test seams for NewRuntime.
type RuntimeOptions struct {
	Logger         *slog.Logger
	ManagerFactory func(restCfg *rest.Config, opts manager.Options) (manager.Manager, error)
	Setup          func(ctx context.Context, mgr manager.Manager, cfg Config) error
	Cleanups       []func() error
}

// Runtime is the Tier 2 composition root owning the Manager, health probes, and teardown cleanups.
type Runtime struct {
	mgr       manager.Manager
	checkers  map[string]healthz.Checker
	cleanups  []func() error
	closeOnce sync.Once
	closeErr  error
}

// NewRuntime wires the scheme, Manager, health probes, and setup hook with LIFO rollback on error.
func NewRuntime(ctx context.Context, restCfg *rest.Config, cfg Config, opts RuntimeOptions) (_ *Runtime, retErr error) {
	rt := &Runtime{cleanups: slices.Clone(opts.Cleanups)}
	defer func() {
		if retErr != nil {
			_ = rt.Close()
		}
	}()
	if restCfg == nil {
		return nil, errors.New("rest config must not be nil")
	}
	if err := cfg.Validate(); err != nil {
		return nil, fmt.Errorf("invalid config: %w", err)
	}
	scheme := runtime.NewScheme()
	if err := errors.Join(corev1.AddToScheme(scheme), kueuev1beta2.AddToScheme(scheme)); err != nil {
		return nil, fmt.Errorf("register runtime scheme: %w", err)
	}
	if opts.ManagerFactory == nil {
		opts.ManagerFactory = manager.New
	}
	graceful := 25 * time.Second
	mgr, err := opts.ManagerFactory(restCfg, manager.Options{
		Scheme:                        scheme,
		Metrics:                       metricsserver.Options{BindAddress: strings.TrimSpace(cfg.MetricsBindAddress)},
		HealthProbeBindAddress:        strings.TrimSpace(cfg.HealthProbeBindAddress),
		LeaderElection:                cfg.LeaderElect,
		LeaderElectionID:              strings.TrimSpace(cfg.LeaderElectionID),
		LeaderElectionNamespace:       strings.TrimSpace(cfg.KueueNamespace),
		LeaderElectionReleaseOnCancel: true,
		GracefulShutdownTimeout:       &graceful,
	})
	if err != nil {
		return nil, fmt.Errorf("create controller manager: %w", err)
	}
	if rt.checkers, err = registerHealthChecks(ctx, mgr); err != nil {
		return nil, err
	}
	if opts.Setup == nil {
		cmp.Or(opts.Logger, slog.Default()).Warn("no controller setup hook registered; running standalone dispatcher runtime")
	} else if err := opts.Setup(ctx, mgr, cfg); err != nil {
		return nil, fmt.Errorf("run runtime setup hook: %w", err)
	}
	rt.mgr = mgr
	return rt, nil
}

// Start runs the underlying controller-runtime Manager until ctx is canceled.
func (r *Runtime) Start(ctx context.Context) error { return r.mgr.Start(ctx) }

// HealthCheckers returns a defensive copy of registered liveness and readiness checkers.
func (r *Runtime) HealthCheckers() map[string]healthz.Checker { return maps.Clone(r.checkers) }

// Close executes registered teardown callbacks once in LIFO order.
func (r *Runtime) Close() error {
	r.closeOnce.Do(func() {
		var errs []error
		for _, fn := range slices.Backward(r.cleanups) {
			if fn != nil {
				errs = append(errs, fn())
			}
		}
		r.closeErr = errors.Join(errs...)
	})
	return r.closeErr
}

func registerHealthChecks(ctx context.Context, mgr manager.Manager) (map[string]healthz.Checker, error) {
	if mgr == nil || mgr.GetCache() == nil {
		return nil, errors.New("controller manager and informer cache must not be nil")
	}
	c := mgr.GetCache()
	if _, err := c.GetInformer(ctx, &kueuev1beta2.Workload{}, cache.BlockUntilSynced(false)); err != nil {
		return nil, fmt.Errorf("register workload informer: %w", err)
	}
	ready := func(req *http.Request) error {
		waitCtx, cancel := context.WithTimeout(req.Context(), time.Second)
		defer cancel()
		if !c.WaitForCacheSync(waitCtx) {
			return errors.New("dispatcher informer cache has not synced")
		}
		return nil
	}
	if err := errors.Join(
		mgr.AddHealthzCheck("ping", healthz.Ping),
		mgr.AddReadyzCheck("cache-sync", ready),
	); err != nil {
		return nil, fmt.Errorf("register health checks: %w", err)
	}
	return map[string]healthz.Checker{"healthz": healthz.Ping, "readyz": ready}, nil
}
