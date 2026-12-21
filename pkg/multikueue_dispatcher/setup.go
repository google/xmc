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
	"log/slog"
	"strings"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/manager"
	kueuev1beta2 "sigs.k8s.io/kueue/apis/kueue/v1beta2"
)

// NewReconcilerSetup returns a Tier 2 RuntimeOptions.Setup hook wiring Reconciler and SetupWithManager.
func NewReconcilerSetup(c Collaborators) func(ctx context.Context, mgr manager.Manager, cfg Config) error {
	return func(ctx context.Context, mgr manager.Manager, cfg Config) error {
		if mgr == nil {
			return errors.New("controller manager must not be nil")
		}
		collab := c
		collab.Logger = cmp.Or(collab.Logger, slog.Default())
		fb := noopCollaborators{logger: collab.Logger}
		defaultCollaborator(&collab.Snapshots, WorkerSnapshotReader(fb), collab.Logger, "snapshots")
		defaultCollaborator(&collab.Patcher, NominationPatcher(fb), collab.Logger, "patcher")
		defaultCollaborator(&collab.StateStore, WorkloadStateStore(fb), collab.Logger, "stateStore")
		defaultCollaborator(&collab.Ledger, ReservationLedger(fb), collab.Logger, "ledger")
		rec, err := NewReconciler(ReconcilerParams{Config: cfg, Client: mgr.GetClient(), Collaborators: collab, Recorder: mgr.GetEventRecorder(strings.TrimSpace(cfg.DispatcherName))})
		if err != nil {
			return err
		}
		return rec.SetupWithManager(ctx, mgr)
	}
}

func defaultCollaborator[T any](dst *T, fb T, logger *slog.Logger, name string) {
	if any(*dst) == nil {
		logger.Warn("reconciler collaborator not configured; using fallback", "collaborator", name)
		*dst = fb
	}
}

type noopCollaborators struct{ logger *slog.Logger }

func (n noopCollaborators) Snapshot(_ context.Context, cluster, _, _, _ string) (WorkerSnapshot, error) {
	n.logger.Warn("fallback worker snapshot reader invoked; treating worker cache as stale", "cluster", cluster)
	return WorkerSnapshot{CacheStale: true}, nil
}

func (n noopCollaborators) PatchNominatedClusters(_ context.Context, _ *kueuev1beta2.Workload, clusters []string) error {
	n.logger.Warn("fallback nomination patcher invoked; refusing to patch", "clusters", clusters)
	return errors.New("no-op nomination patcher cannot patch workload nominations")
}

func (noopCollaborators) Load(*kueuev1beta2.Workload) (WorkloadState, error) {
	return WorkloadState{}, nil
}

func (n noopCollaborators) Save(_ context.Context, _ *kueuev1beta2.Workload, _ WorkloadState) error {
	n.logger.Warn("fallback workload state store invoked; refusing to persist state")
	return errors.New("no-op workload state store cannot persist workload state")
}

func (n noopCollaborators) Reserve(key types.NamespacedName, cluster string, _ corev1.ResourceList) {
	n.logger.Warn("fallback reservation ledger invoked; skipping reserve", "workload", key, "cluster", cluster)
}

func (noopCollaborators) Release(types.NamespacedName) {}
