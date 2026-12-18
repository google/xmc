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
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/events"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/manager"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"
	kueuev1beta2 "sigs.k8s.io/kueue/apis/kueue/v1beta2"
)

const (
	// EventReasonClusterNominated is the Normal Event reason emitted after nominating clusters.
	EventReasonClusterNominated = "ClusterNominated"
	// EventActionNominate is the Normal Event action emitted after nominating clusters.
	EventActionNominate = "Nominate"
	// WorkloadOwnerUIDIndex is the controller-runtime cache field index mapping Workloads by OwnerReference UID.
	WorkloadOwnerUIDIndex = ".metadata.ownerReferences.uid"

	annotationWorkloadSliceReplacementFor = "kueue.x-k8s.io/workload-slice-replacement-for"
	annotationComponentWorkloadIndex      = "kueue.x-k8s.io/component-workload-index"
	multiKueueConfigKind                  = "MultiKueueConfig"
)

// QueueStatus captures existence, stopPolicy, and Active state of a worker LocalQueue or ClusterQueue.
type QueueStatus struct {
	Exists     bool
	StopPolicy kueuev1beta2.StopPolicy
	Active     bool
}

// WorkerSnapshot holds read-only worker cluster state queried during workload dispatch.
type WorkerSnapshot struct {
	CacheStale   bool
	LocalQueue   QueueStatus
	ClusterQueue QueueStatus
}

// WorkloadState holds persisted dispatcher state for a Workload.
type WorkloadState struct {
	NominatedClusters []string  `json:"nominatedClusters,omitempty"`
	NominatedAt       time.Time `json:"nominatedAt,omitzero"`
}

// CandidateCluster represents an eligible MultiKueueCluster and its worker snapshot.
type CandidateCluster struct {
	Name      string
	Priority  int
	Snapshot  WorkerSnapshot
	QueueHeld bool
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
	Reserve(key types.NamespacedName, cluster string, placedNodes map[string]corev1.ResourceList, bestFlavor string, demand corev1.ResourceList)
	Release(key types.NamespacedName)
	InFlightForCluster(cluster string, excludeKey types.NamespacedName) (nodeInFlight, flavorInFlight map[string]corev1.ResourceList)
}

// Collaborators bundles optional overrides for Reconciler's narrow interfaces; nil fields use slog.Warn no-op fallbacks.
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

// Reconciler evaluates Kueue Workloads against the 7 eligibility guards and nominates worker clusters.
type Reconciler struct {
	p               ReconcilerParams
	gcsFuseOverhead corev1.ResourceList
}

var _ reconcile.Reconciler = (*Reconciler)(nil)

// NewReconciler validates dependencies and constructs a Tier 1 Workload Reconciler.
func NewReconciler(p ReconcilerParams) (*Reconciler, error) {
	if err := p.Config.Validate(); err != nil {
		return nil, fmt.Errorf("invalid config: %w", err)
	}
	if p.Client == nil || p.Snapshots == nil || p.Patcher == nil || p.StateStore == nil || p.Ledger == nil || p.Recorder == nil {
		return nil, errors.New("client, snapshots, patcher, stateStore, ledger, and recorder are required")
	}
	overhead, err := p.Config.GCSFuseOverhead()
	if err != nil {
		return nil, err
	}
	p.Config.AnnotationPrefix = strings.TrimSpace(p.Config.AnnotationPrefix)
	p.Config.DispatcherName = strings.TrimSpace(p.Config.DispatcherName)
	p.Logger = cmp.Or(p.Logger, slog.Default())
	if p.Now == nil {
		p.Now = time.Now
	}
	return &Reconciler{
		p:               p,
		gcsFuseOverhead: overhead,
	}, nil
}

// ExtractWorkloadOwnerUIDs indexes a Workload by its non-empty OwnerReference UIDs.
func ExtractWorkloadOwnerUIDs(obj client.Object) []string {
	wl, ok := obj.(*kueuev1beta2.Workload)
	if !ok || len(wl.OwnerReferences) == 0 {
		return nil
	}
	uids := make([]string, 0, len(wl.OwnerReferences))
	for _, ref := range wl.OwnerReferences {
		if ref.UID != "" {
			uids = append(uids, string(ref.UID))
		}
	}
	return uids
}

// SetupWithManager registers the owner-UID cache index and Workload reconciler with mgr.
func (r *Reconciler) SetupWithManager(ctx context.Context, mgr manager.Manager) error {
	if mgr == nil || mgr.GetFieldIndexer() == nil {
		return errors.New("controller manager and field indexer must not be nil")
	}
	if err := mgr.GetFieldIndexer().IndexField(ctx, &kueuev1beta2.Workload{}, WorkloadOwnerUIDIndex, ExtractWorkloadOwnerUIDs); err != nil {
		return fmt.Errorf("register workload owner UID index: %w", err)
	}
	return builder.ControllerManagedBy(mgr).
		Named("multikueue-dispatcher").
		For(&kueuev1beta2.Workload{}).
		Complete(r)
}

// Reconcile enforces the 7 eligibility guards, preserves existing nominations, and nominates a cluster.
func (r *Reconciler) Reconcile(ctx context.Context, req reconcile.Request) (reconcile.Result, error) {
	var wl kueuev1beta2.Workload
	if err := r.p.Client.Get(ctx, req.NamespacedName, &wl); err != nil {
		if apierrors.IsNotFound(err) {
			r.p.Ledger.Release(req.NamespacedName)
			return reconcile.Result{}, nil
		}
		return reconcile.Result{}, fmt.Errorf("get workload %s: %w", req.NamespacedName, err)
	}
	if !isWorkloadActive(&wl) ||
		!meta.IsStatusConditionTrue(wl.Status.Conditions, kueuev1beta2.WorkloadQuotaReserved) ||
		meta.IsStatusConditionTrue(wl.Status.Conditions, kueuev1beta2.WorkloadEvicted) {
		r.p.Ledger.Release(req.NamespacedName)
		return reconcile.Result{}, nil
	}
	if len(wl.Status.NominatedClusterNames) > 0 {
		return reconcile.Result{}, nil
	}
	mkAC, eligible, err := r.resolveMultiKueueCheck(ctx, &wl)
	if err != nil || !eligible {
		return reconcile.Result{}, err
	}
	if skip, err := r.shouldSkipSliceOrSecondary(ctx, &wl); err != nil || skip {
		return reconcile.Result{}, err
	}
	demand := ExtractWorkloadDemand(&wl, r.gcsFuseOverhead)
	candidates, err := r.resolveCandidates(ctx, &wl, mkAC, demand.AcceleratorKey)
	if err != nil {
		return reconcile.Result{}, err
	}
	selected, found := selectCandidateCluster(candidates)
	if !found {
		return reconcile.Result{}, nil
	}
	return reconcile.Result{}, r.nominate(ctx, req.NamespacedName, &wl, selected, demand)
}

func hasAssignedCluster(wl *kueuev1beta2.Workload) bool {
	return wl.Status.ClusterName != nil && *wl.Status.ClusterName != ""
}

func isWorkloadActive(wl *kueuev1beta2.Workload) bool {
	return wl.DeletionTimestamp.IsZero() &&
		(wl.Spec.Active == nil || *wl.Spec.Active) &&
		!meta.IsStatusConditionTrue(wl.Status.Conditions, kueuev1beta2.WorkloadFinished) &&
		!hasAssignedCluster(wl)
}

func (r *Reconciler) resolveMultiKueueCheck(ctx context.Context, wl *kueuev1beta2.Workload) (*kueuev1beta2.AdmissionCheck, bool, error) {
	var mkAC *kueuev1beta2.AdmissionCheck
	for _, acs := range wl.Status.AdmissionChecks {
		var ac kueuev1beta2.AdmissionCheck
		if err := r.p.Client.Get(ctx, types.NamespacedName{Name: string(acs.Name)}, &ac); err != nil {
			if apierrors.IsNotFound(err) {
				return nil, false, nil
			}
			return nil, false, fmt.Errorf("get admission check %s: %w", acs.Name, err)
		}
		if ac.Spec.ControllerName == kueuev1beta2.MultiKueueControllerName {
			if mkAC != nil || acs.State != kueuev1beta2.CheckStatePending {
				return nil, false, nil
			}
			mkAC = &ac
			continue
		}
		if acs.State != kueuev1beta2.CheckStateReady {
			return nil, false, nil
		}
	}
	return mkAC, mkAC != nil, nil
}

func (r *Reconciler) shouldSkipSliceOrSecondary(ctx context.Context, wl *kueuev1beta2.Workload) (bool, error) {
	if _, ok := wl.Annotations[annotationWorkloadSliceReplacementFor]; ok {
		return true, nil
	}
	if idx, err := strconv.Atoi(strings.TrimSpace(wl.Annotations[annotationComponentWorkloadIndex])); err == nil && idx > 0 {
		return true, nil
	}
	for _, ref := range wl.OwnerReferences {
		if ref.UID == "" {
			continue
		}
		var list kueuev1beta2.WorkloadList
		err := r.p.Client.List(
			ctx,
			&list,
			client.InNamespace(wl.Namespace),
			client.MatchingFields{WorkloadOwnerUIDIndex: string(ref.UID)},
		)
		if err != nil {
			return false, fmt.Errorf("list sibling workloads in %s: %w", wl.Namespace, err)
		}
		for i := range list.Items {
			if other := &list.Items[i]; other.Name != wl.Name && hasAssignedCluster(other) {
				return true, nil
			}
		}
	}
	return false, nil
}

func (r *Reconciler) resolveCandidates(ctx context.Context, wl *kueuev1beta2.Workload, mkAC *kueuev1beta2.AdmissionCheck, accKey string) ([]CandidateCluster, error) {
	p := mkAC.Spec.Parameters
	if p == nil || p.APIGroup != kueuev1beta2.GroupVersion.Group || p.Kind != multiKueueConfigKind || p.Name == "" {
		return nil, nil
	}
	var mkCfg kueuev1beta2.MultiKueueConfig
	if err := r.p.Client.Get(ctx, types.NamespacedName{Name: p.Name}, &mkCfg); err != nil {
		if apierrors.IsNotFound(err) {
			return nil, nil
		}
		return nil, fmt.Errorf("get multikueue config %s: %w", p.Name, err)
	}
	seen := make(map[string]struct{}, len(mkCfg.Spec.Clusters))
	out := make([]CandidateCluster, 0, len(mkCfg.Spec.Clusters))
	for _, name := range mkCfg.Spec.Clusters {
		if _, dup := seen[name]; dup {
			continue
		}
		seen[name] = struct{}{}
		cand, ok, err := r.evaluateCluster(ctx, wl, name, accKey)
		if err != nil {
			return nil, err
		}
		if ok {
			out = append(out, cand)
		}
	}
	return out, nil
}

func (r *Reconciler) evaluateCluster(ctx context.Context, wl *kueuev1beta2.Workload, name, accKey string) (CandidateCluster, bool, error) {
	var mkc kueuev1beta2.MultiKueueCluster
	if err := r.p.Client.Get(ctx, types.NamespacedName{Name: name}, &mkc); err != nil {
		if apierrors.IsNotFound(err) {
			return CandidateCluster{}, false, nil
		}
		return CandidateCluster{}, false, fmt.Errorf("get multikueue cluster %s: %w", name, err)
	}
	if !meta.IsStatusConditionTrue(mkc.Status.Conditions, kueuev1beta2.MultiKueueClusterActive) ||
		mkc.Labels[r.p.Config.AnnotationPrefix+"/cordon"] == "true" {
		return CandidateCluster{}, false, nil
	}
	snap, err := r.p.Snapshots.Snapshot(ctx, name, wl.Namespace, string(wl.Spec.QueueName), accKey)
	if err != nil {
		r.p.Logger.Warn("worker snapshot failed; treating worker cache as stale", "cluster", name, "error", err)
		snap = WorkerSnapshot{CacheStale: true}
	}
	cand := CandidateCluster{
		Name:     name,
		Priority: parseClusterPriority(r.p.Logger, name, r.p.Config.AnnotationPrefix+"/priority", mkc.Labels),
		Snapshot: snap,
	}
	if snap.CacheStale {
		return cand, true, nil
	}
	lqOK, lqHeld := evaluateQueueStatus(snap.LocalQueue)
	cqOK, cqHeld := evaluateQueueStatus(snap.ClusterQueue)
	if !lqOK || !cqOK {
		return CandidateCluster{}, false, nil
	}
	cand.QueueHeld = lqHeld || cqHeld
	return cand, true, nil
}

func parseClusterPriority(logger *slog.Logger, cluster, key string, labels map[string]string) int {
	raw := strings.TrimSpace(labels[key])
	if raw == "" {
		return 0
	}
	v, err := strconv.Atoi(raw)
	if err != nil {
		logger.Warn("invalid cluster priority label; defaulting to 0", "cluster", cluster, "label", key, "value", raw)
		return 0
	}
	return v
}

func evaluateQueueStatus(q QueueStatus) (eligible, held bool) {
	if !q.Exists {
		return false, false
	}
	switch cmp.Or(q.StopPolicy, kueuev1beta2.None) {
	case kueuev1beta2.HoldAndDrain:
		return false, false
	case kueuev1beta2.Hold:
		return true, true
	case kueuev1beta2.None:
		return q.Active, false
	default:
		return false, false
	}
}

// selectCandidateCluster is a temporary stepping-stone selector replaced by PR 1c's 4-level scorer.
// Lower Priority is better (0 = primary, 1+ = spillover), tie-breaking on ascending cluster Name.
func selectCandidateCluster(candidates []CandidateCluster) (CandidateCluster, bool) {
	var best CandidateCluster
	found := false
	for _, c := range candidates {
		if c.QueueHeld || c.Snapshot.CacheStale {
			continue
		}
		if !found || c.Priority < best.Priority || (c.Priority == best.Priority && c.Name < best.Name) {
			best = c
			found = true
		}
	}
	return best, found
}

func (r *Reconciler) nominate(ctx context.Context, key types.NamespacedName, wl *kueuev1beta2.Workload, selected CandidateCluster, demand WorkloadDemand) error {
	state, err := r.p.StateStore.Load(wl)
	if err != nil {
		return fmt.Errorf("load workload state for %s: %w", key, err)
	}
	nominated := []string{selected.Name}
	state.NominatedClusters = nominated
	state.NominatedAt = r.p.Now()
	if err := r.p.StateStore.Save(ctx, wl, state); err != nil {
		return fmt.Errorf("save workload state for %s: %w", key, err)
	}
	if err := r.p.Patcher.PatchNominatedClusters(ctx, wl, nominated); err != nil {
		return fmt.Errorf("patch nominated clusters for %s: %w", key, err)
	}
	r.p.Ledger.Reserve(key, selected.Name, nil, "", demand.Total)
	r.p.Recorder.Eventf(
		wl,
		nil,
		corev1.EventTypeNormal,
		EventReasonClusterNominated,
		EventActionNominate,
		"Nominated cluster %s (kind=%s accelerator=%s)",
		selected.Name,
		demand.Kind,
		demand.AcceleratorKey,
	)
	return nil
}

// NewReconcilerSetup returns a RuntimeOptions.Setup hook wiring Reconciler and SetupWithManager.
func NewReconcilerSetup(c Collaborators) func(ctx context.Context, mgr manager.Manager, cfg Config) error {
	return func(ctx context.Context, mgr manager.Manager, cfg Config) error {
		if mgr == nil {
			return errors.New("controller manager must not be nil")
		}
		c.Logger = cmp.Or(c.Logger, slog.Default())
		fb := noopCollaborators{logger: c.Logger}
		warn := func(name string) {
			c.Logger.Warn("reconciler collaborator not configured; using no-op fallback", "collaborator", name)
		}
		if c.Snapshots == nil {
			warn("snapshots")
			c.Snapshots = fb
		}
		if c.Patcher == nil {
			warn("patcher")
			c.Patcher = fb
		}
		if c.StateStore == nil {
			warn("stateStore")
			c.StateStore = fb
		}
		if c.Ledger == nil {
			warn("ledger")
			c.Ledger = fb
		}
		rec, err := NewReconciler(ReconcilerParams{
			Config:        cfg,
			Client:        mgr.GetClient(),
			Collaborators: c,
			Recorder:      mgr.GetEventRecorder(strings.TrimSpace(cfg.DispatcherName)),
		})
		if err != nil {
			return err
		}
		return rec.SetupWithManager(ctx, mgr)
	}
}

type noopCollaborators struct {
	logger *slog.Logger
}

func (n noopCollaborators) Snapshot(_ context.Context, cluster, _, _, _ string) (WorkerSnapshot, error) {
	n.logger.Warn("no-op worker snapshot reader invoked; treating worker cache as stale", "cluster", cluster)
	return WorkerSnapshot{CacheStale: true}, nil
}

func (n noopCollaborators) PatchNominatedClusters(_ context.Context, _ *kueuev1beta2.Workload, clusters []string) error {
	n.logger.Warn("no-op nomination patcher invoked; skipping patch", "clusters", clusters)
	return nil
}

func (noopCollaborators) Load(*kueuev1beta2.Workload) (WorkloadState, error) {
	return WorkloadState{}, nil
}

func (n noopCollaborators) Save(_ context.Context, _ *kueuev1beta2.Workload, _ WorkloadState) error {
	n.logger.Warn("no-op workload state store invoked; skipping save")
	return nil
}

func (n noopCollaborators) Reserve(key types.NamespacedName, cluster string, _ map[string]corev1.ResourceList, _ string, _ corev1.ResourceList) {
	n.logger.Warn("no-op reservation ledger invoked; skipping reserve", "workload", key, "cluster", cluster)
}

func (noopCollaborators) Release(types.NamespacedName) {}

func (noopCollaborators) InFlightForCluster(string, types.NamespacedName) (map[string]corev1.ResourceList, map[string]corev1.ResourceList) {
	return nil, nil
}
