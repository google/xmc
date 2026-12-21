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
	"log/slog"
	"strings"
	"testing"

	"github.com/google/go-cmp/cmp"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"
)

func TestNewReconcilerSetup(t *testing.T) {
	cfg := defaultTestConfig(t)
	if err := NewReconcilerSetup(Collaborators{})(context.Background(), nil, cfg); err == nil {
		t.Fatal("nil mgr: want error")
	}
	badCfg := cfg
	badCfg.OrderingMode = "invalid"
	if err := NewReconcilerSetup(Collaborators{})(context.Background(), newTestManager(t), badCfg); err == nil {
		t.Fatal("invalid config: want error")
	}

	var logBuf bytes.Buffer
	setup := NewReconcilerSetup(Collaborators{Logger: slog.New(slog.NewTextHandler(&logBuf, nil))})
	// Invoke twice to verify the closed-over Collaborators struct is never mutated across calls.
	wantInformers := []string{"*v1beta2.AdmissionCheck", "*v1beta2.MultiKueueConfig", "*v1beta2.MultiKueueCluster"}
	for attempt := range 2 {
		logBuf.Reset()
		mgr := newTestManager(t)
		if err := setup(context.Background(), mgr, cfg); err != nil {
			t.Fatalf("attempt %d: setup() error = %v", attempt, err)
		}
		if len(mgr.runnables) != 1 {
			t.Errorf("attempt %d: runnables = %d, want 1", attempt, len(mgr.runnables))
		}
		if diff := cmp.Diff(wantInformers, mgr.cache.informerTypes); diff != "" {
			t.Errorf("attempt %d: informers mismatch (-want +got):\n%s", attempt, diff)
		}
		for _, name := range []string{"snapshots", "patcher", "stateStore", "ledger"} {
			if !strings.Contains(logBuf.String(), "collaborator="+name) {
				t.Errorf("attempt %d: logs missing fallback %q: %s", attempt, name, logBuf.String())
			}
		}
	}
}

func TestNoopCollaboratorsFailClosed(t *testing.T) {
	var logBuf bytes.Buffer
	fb := noopCollaborators{logger: slog.New(slog.NewTextHandler(&logBuf, nil))}
	wl := eligibleWorkload("wl-noop")
	key := types.NamespacedName{Namespace: wl.Namespace, Name: wl.Name}

	if snap, err := fb.Snapshot(context.Background(), "c1", wl.Namespace, "lq", "cpu"); err != nil || !snap.CacheStale {
		t.Fatalf("Snapshot() = (%+v, %v), want (CacheStale:true, nil)", snap, err)
	}
	if st, err := fb.Load(wl); err != nil || len(st.NominatedClusters) != 0 {
		t.Fatalf("Load() = (%+v, %v), want zero state", st, err)
	}
	if err := fb.Save(context.Background(), wl, WorkloadState{NominatedClusters: []string{"c1"}}); err == nil {
		t.Fatal("Save() = nil, want error")
	}
	if err := fb.PatchNominatedClusters(context.Background(), wl, []string{"c1"}); err == nil {
		t.Fatal("PatchNominatedClusters() = nil, want error")
	}
	fb.Reserve(key, "c1", nil)
	fb.Release(key)
	for _, want := range []string{"worker cache as stale", "refusing to persist state", "refusing to patch", "skipping reserve"} {
		if !strings.Contains(logBuf.String(), want) {
			t.Errorf("logs missing %q: %s", want, logBuf.String())
		}
	}
}

func TestPartialWiringFailsClosedWithoutPhantomEvents(t *testing.T) {
	for _, tc := range []struct {
		name      string
		nilStore  bool
		wantInErr string
	}{
		{name: "fallback stateStore", nilStore: true, wantInErr: "no-op workload state store"},
		{name: "fallback patcher", nilStore: false, wantInErr: "no-op nomination patcher"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			wl := eligibleWorkload("wl-partial")
			h := newTestHarness(t, wl, mkCheck("mk-ac", "mk-cfg"), mkConfig("mk-cfg", "c1"), mkCluster("c1", true, nil))
			fb := noopCollaborators{logger: slog.New(slog.NewTextHandler(&h.logs, nil))}
			p := h.params(t)
			if tc.nilStore {
				p.StateStore = fb
			} else {
				p.Patcher = fb
			}
			rec, err := NewReconciler(p)
			if err != nil {
				t.Fatalf("NewReconciler() error = %v", err)
			}
			if _, err = rec.Reconcile(context.Background(), reconcile.Request{NamespacedName: types.NamespacedName{Namespace: "ns", Name: wl.Name}}); err == nil || !strings.Contains(err.Error(), tc.wantInErr) {
				t.Fatalf("Reconcile() error = %v, want %q", err, tc.wantInErr)
			}
			if len(h.collab.reserved) != 0 || len(h.recorder.Events) != 0 {
				t.Errorf("unexpected side effects: reserved=%v events=%d", h.collab.reserved, len(h.recorder.Events))
			}
		})
	}
}
