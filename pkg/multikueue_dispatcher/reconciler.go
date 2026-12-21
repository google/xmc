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
	"cmp"
	"context"
	"errors"
	"fmt"
	"log/slog"
	"strconv"
	"strings"
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/events"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/cache"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller"
	"sigs.k8s.io/controller-runtime/pkg/manager"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"
	kueuev1beta2 "sigs.k8s.io/kueue/apis/kueue/v1beta2"
)

// Event metadata and Kueue kind constants used by the base reconciler.
const (
	EventReasonClusterNominated = "ClusterNominated"
	EventActionNominate         = "Nominate"
	multiKueueConfigKind        = "MultiKueueConfig"
)

// WorkerSnapshot holds read-only worker cluster state queried during workload dispatch.
type WorkerSnapshot struct{ CacheStale bool }

// WorkloadState holds persisted dispatcher state for a Workload.
type WorkloadState struct {
	NominatedClusters []string  `json:"nominatedClusters,omitempty"`
	NominatedAt       time.Time `json:"nominatedAt,omitzero"`
}

// CandidateCluster represents an eligible MultiKueueCluster and its worker snapshot.
type CandidateCluster struct {
	Name     string
	Priority int
	Snapshot WorkerSnapshot
}

// WorkerSnapshotReader returns a point-in-time read-only snapshot for a worker cluster and queue.
type WorkerSnapshotReader interface {
	Snapshot(ctx context.Context, cluster, namespace, localQueue, acceleratorKey string) (WorkerSnapshot, error)
}

// NominationPatcher patches Workload.Status.NominatedClusterNames.
type NominationPatcher interface {
	PatchNominatedClusters(ctx context.Context, wl *kueuev1beta2.Workload, clusters []string) error
}

// WorkloadStateStore loads and saves per-Workload dispatcher state.
type WorkloadStateStore interface {
	Load(wl *kueuev1beta2.Workload) (WorkloadState, error)
	Save(ctx context.Context, wl *kueuev1beta2.Workload, state WorkloadState) error
}

// ReservationLedger tracks in-flight resource reservations across reconciles.
type ReservationLedger interface {
	Reserve(key types.NamespacedName, cluster string, demand corev1.ResourceList)
	Release(key types.NamespacedName)
}

// Collaborators bundles optional overrides for Reconciler's narrow interfaces; nil fields use fail-closed slog.Warn fallbacks.
type Collaborators struct {
	Snapshots  WorkerSnapshotReader
	Patcher    NominationPatcher
	StateStore WorkloadStateStore
	Ledger     ReservationLedger
	Logger     *slog.Logger
}

// ReconcilerParams configures the Tier 1 domain Reconciler constructor.
type ReconcilerParams struct {
	Config Config
	Client client.Client
	Collaborators
	Recorder events.EventRecorder
	Now      func() time.Time
}

// Reconciler evaluates Kueue Workloads against core eligibility guards and nominates worker clusters.
type Reconciler struct{ p ReconcilerParams }

var _ reconcile.Reconciler = (*Reconciler)(nil)

// NewReconciler validates dependencies and constructs a Tier 1 Workload Reconciler.
func NewReconciler(p ReconcilerParams) (*Reconciler, error) {
	if err := p.Config.Validate(); err != nil {
		return nil, fmt.Errorf("invalid config: %w", err)
	}
	if p.Client == nil || p.Snapshots == nil || p.Patcher == nil || p.StateStore == nil || p.Ledger == nil || p.Recorder == nil {
		return nil, errors.New("client, snapshots, patcher, stateStore, ledger, and recorder are required")
	}
	p.Config.AnnotationPrefix, p.Config.DispatcherName = strings.TrimSpace(p.Config.AnnotationPrefix), strings.TrimSpace(p.Config.DispatcherName)
	p.Logger = cmp.Or(p.Logger, slog.Default())
	if p.Now == nil {
		p.Now = time.Now
	}
	return &Reconciler{p: p}, nil
}

// SetupWithManager pre-registers secondary informers and wires the Workload reconciler with mgr.
func (r *Reconciler) SetupWithManager(ctx context.Context, mgr manager.Manager) error {
	if r == nil || mgr == nil || mgr.GetCache() == nil {
		return errors.New("reconciler, controller manager, and informer cache must not be nil")
	}
	for _, obj := range []client.Object{&kueuev1beta2.AdmissionCheck{}, &kueuev1beta2.MultiKueueConfig{}, &kueuev1beta2.MultiKueueCluster{}} {
		if _, err := mgr.GetCache().GetInformer(ctx, obj, cache.BlockUntilSynced(false)); err != nil {
			return fmt.Errorf("register informer for %T: %w", obj, err)
		}
	}
	return builder.ControllerManagedBy(mgr).Named("multikueue-dispatcher").For(&kueuev1beta2.Workload{}).WithOptions(controller.Options{MaxConcurrentReconciles: 1}).Complete(r)
}

// Reconcile enforces core eligibility guards, preserves existing nominations, and nominates a cluster.
func (r *Reconciler) Reconcile(ctx context.Context, req reconcile.Request) (reconcile.Result, error) {
	var wl kueuev1beta2.Workload
	if err := r.p.Client.Get(ctx, req.NamespacedName, &wl); err != nil {
		if client.IgnoreNotFound(err) == nil {
			r.p.Ledger.Release(req.NamespacedName)
			return reconcile.Result{}, nil
		}
		return reconcile.Result{}, fmt.Errorf("get workload %s: %w", req.NamespacedName, err)
	}
	if shouldRelease(&wl) {
		r.p.Ledger.Release(req.NamespacedName)
		return reconcile.Result{}, nil
	}
	if len(wl.Status.NominatedClusterNames) > 0 {
		return reconcile.Result{}, nil
	}
	mkAC, err := r.resolveMultiKueueCheck(ctx, &wl)
	if err != nil || mkAC == nil {
		return reconcile.Result{}, err
	}
	logger := r.p.Logger.With("workload", req.NamespacedName.String(), "reconcileID", string(controller.ReconcileIDFromContext(ctx)))
	candidates, err := r.resolveCandidates(ctx, logger, &wl, mkAC)
	if err != nil {
		return reconcile.Result{}, err
	}
	selected, found := selectCandidateCluster(candidates)
	if !found {
		return reconcile.Result{RequeueAfter: r.p.Config.WorkloadRetryDelay}, nil
	}
	return reconcile.Result{}, r.nominate(ctx, req.NamespacedName, &wl, selected)
}

func shouldRelease(wl *kueuev1beta2.Workload) bool {
	return !wl.DeletionTimestamp.IsZero() || (wl.Spec.Active != nil && !*wl.Spec.Active) ||
		(wl.Status.ClusterName != nil && *wl.Status.ClusterName != "") ||
		meta.IsStatusConditionTrue(wl.Status.Conditions, kueuev1beta2.WorkloadFinished) ||
		!meta.IsStatusConditionTrue(wl.Status.Conditions, kueuev1beta2.WorkloadQuotaReserved) ||
		meta.IsStatusConditionTrue(wl.Status.Conditions, kueuev1beta2.WorkloadEvicted)
}

func (r *Reconciler) resolveMultiKueueCheck(ctx context.Context, wl *kueuev1beta2.Workload) (*kueuev1beta2.AdmissionCheck, error) {
	var mkAC *kueuev1beta2.AdmissionCheck
	for _, acs := range wl.Status.AdmissionChecks {
		var ac kueuev1beta2.AdmissionCheck
		if err := r.p.Client.Get(ctx, types.NamespacedName{Name: string(acs.Name)}, &ac); err != nil {
			return nil, client.IgnoreNotFound(fmt.Errorf("get admission check %s: %w", acs.Name, err))
		}
		if ac.Spec.ControllerName == kueuev1beta2.MultiKueueControllerName {
			if mkAC != nil || acs.State != kueuev1beta2.CheckStatePending {
				return nil, nil
			}
			mkAC = &ac
			continue
		}
		if acs.State != kueuev1beta2.CheckStateReady {
			return nil, nil
		}
	}
	return mkAC, nil
}

func (r *Reconciler) resolveCandidates(ctx context.Context, logger *slog.Logger, wl *kueuev1beta2.Workload, mkAC *kueuev1beta2.AdmissionCheck) ([]CandidateCluster, error) {
	p := mkAC.Spec.Parameters
	if p == nil || p.APIGroup != kueuev1beta2.GroupVersion.Group || p.Kind != multiKueueConfigKind || p.Name == "" {
		return nil, nil
	}
	var mkCfg kueuev1beta2.MultiKueueConfig
	if err := r.p.Client.Get(ctx, types.NamespacedName{Name: p.Name}, &mkCfg); err != nil {
		return nil, client.IgnoreNotFound(fmt.Errorf("get multikueue config %s: %w", p.Name, err))
	}
	seen := make(map[string]bool, len(mkCfg.Spec.Clusters))
	out := make([]CandidateCluster, 0, len(mkCfg.Spec.Clusters))
	for _, name := range mkCfg.Spec.Clusters {
		if seen[name] {
			continue
		}
		seen[name] = true
		cand, ok, err := r.evaluateCluster(ctx, logger, wl, name)
		if err != nil {
			return nil, err
		}
		if ok {
			out = append(out, cand)
		}
	}
	return out, nil
}

func (r *Reconciler) evaluateCluster(ctx context.Context, logger *slog.Logger, wl *kueuev1beta2.Workload, name string) (CandidateCluster, bool, error) {
	var mkc kueuev1beta2.MultiKueueCluster
	if err := r.p.Client.Get(ctx, types.NamespacedName{Name: name}, &mkc); err != nil {
		return CandidateCluster{}, false, client.IgnoreNotFound(fmt.Errorf("get multikueue cluster %s: %w", name, err))
	}
	if !meta.IsStatusConditionTrue(mkc.Status.Conditions, kueuev1beta2.MultiKueueClusterActive) ||
		mkc.Labels[r.p.Config.AnnotationPrefix+"/cordon"] == "true" {
		return CandidateCluster{}, false, nil
	}
	// PR 1b-3 wires ExtractWorkloadDemand's AcceleratorKey here.
	snap, err := r.p.Snapshots.Snapshot(ctx, name, wl.Namespace, string(wl.Spec.QueueName), "cpu")
	if err != nil {
		logger.Warn("worker snapshot failed; treating worker cache as stale", "cluster", name, "error", err)
		snap = WorkerSnapshot{CacheStale: true}
	}
	return CandidateCluster{Name: name, Priority: parseClusterPriority(logger, name, r.p.Config.AnnotationPrefix+"/priority", mkc.Labels), Snapshot: snap}, true, nil
}

func parseClusterPriority(logger *slog.Logger, cluster, key string, labels map[string]string) int {
	raw := strings.TrimSpace(labels[key])
	if raw == "" {
		return 0
	}
	if v, err := strconv.Atoi(raw); err == nil && v >= 0 {
		return v
	}
	logger.Warn("invalid cluster priority label; defaulting to 0", "cluster", cluster, "label", key, "value", raw)
	return 0
}

// selectCandidateCluster is a temporary stepping-stone selector replaced by PR 1c's 4-level scorer.
// Lower Priority is better (0 = primary, 1+ = spillover), tie-breaking on ascending cluster Name.
func selectCandidateCluster(candidates []CandidateCluster) (CandidateCluster, bool) {
	var best CandidateCluster
	found := false
	for _, c := range candidates {
		if !c.Snapshot.CacheStale && (!found || c.Priority < best.Priority || (c.Priority == best.Priority && c.Name < best.Name)) {
			best, found = c, true
		}
	}
	return best, found
}

func (r *Reconciler) nominate(ctx context.Context, key types.NamespacedName, wl *kueuev1beta2.Workload, selected CandidateCluster) error {
	state, err := r.p.StateStore.Load(wl)
	if err != nil {
		return fmt.Errorf("load workload state for %s: %w", key, err)
	}
	nominated := []string{selected.Name}
	state.NominatedClusters, state.NominatedAt = nominated, r.p.Now()
	if err := r.p.StateStore.Save(ctx, wl, state); err != nil {
		return fmt.Errorf("save workload state for %s: %w", key, err)
	}
	if err := r.p.Patcher.PatchNominatedClusters(ctx, wl, nominated); err != nil {
		return fmt.Errorf("patch nominated clusters for %s: %w", key, err)
	}
	// PR 1b-3 wires ExtractWorkloadDemand's Total resource list here.
	r.p.Ledger.Reserve(key, selected.Name, nil)
	r.p.Recorder.Eventf(wl, nil, corev1.EventTypeNormal, EventReasonClusterNominated, EventActionNominate, "Nominated cluster %s", selected.Name)
	return nil
}
