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

// Production targets: memory_store.go, dbstore.go, and
// source_ownership.go (UpdateObservedGeneration, PrepareDeactivation, and
// CompleteDeactivation).
//
// Test type: Hermetic cross-backend unit and emulator test suite (runs each
// scenario against both MemoryStore and dbstore.Store on the Spanner emulator).
//
// Why separate from store_test.go and source_ownership_test.go: Isolates
// cross-backend parity tests for non-intent SourceGeneration adoption resets
// and no-op UpdateObservedGeneration heartbeats (preserving UpdateTime/etag
// while refreshing SourceLastSeenTime).
package dbstore_test

import (
	"context"
	"testing"
	"time"

	"github.com/google/go-cmp/cmp"

	componentspb "xmanager_cloud/api/protos/components/v1alpha1"
	"xmanager_cloud/pkg/components/store"
	"xmanager_cloud/pkg/components/store/dbstore"
	dbstoretest "xmanager_cloud/pkg/components/store/dbstore/testing"
)

// seededHeartbeat repeats the observation of seeded, as recorded by seedOwnedComponent, so it
// changes nothing.
func seededHeartbeat(ctx context.Context, s store.Store, name string, seeded *store.ComponentRecord, src ...store.RequestSource) (*store.ComponentRecord, error) {
	return s.UpdateObservedGeneration(ctx, name, *seeded.ObservedGeneration, nil, componentspb.ComponentState_COMPONENT_STATE_ENABLED, "Ready", nil, src...)
}

// TestNonIntentAdoption_ResetsSourceGeneration_Parity checks on both stores that an adoption
// through a non-intent RPC (R2 of an unsourced record, R5 CAS of another incarnation) records
// SourceGeneration 0, so the adopter's next changed intent at a generation older than the adopting
// call's is applied instead of being rejected as STALE_GENERATION.
func TestNonIntentAdoption_ResetsSourceGeneration_Parity(t *testing.T) {
	tests := []struct {
		name    string
		legacy  bool
		src     store.RequestSource
		wantGen int64
	}{
		{name: "R2 adopts an unsourced record", legacy: true, src: ownerSource, wantGen: 5000},
		{name: "R5 CAS adopts another incarnation", src: sourceWith(func(s *store.RequestSource) {
			s.UID, s.Generation, s.ExpectedOwnerUID = "uid-b", 5, ownerSource.UID
		}), wantGen: 1},
	}
	for _, backend := range intentStoreBackends() {
		for _, tc := range tests {
			t.Run(backend.name+"/"+tc.name, func(t *testing.T) {
				ctx := context.Background()
				s := backend.newStore(t)
				const name = "non-intent-adoption"
				before := seedOwnedComponent(ctx, t, s, name, tc.legacy)

				rec, err := seededHeartbeat(ctx, s, name, before, tc.src)
				if err != nil {
					t.Fatalf("UpdateObservedGeneration(adopt) error = %v", err)
				}
				wantOwner := ownerFor(tc.src)
				wantOwner.Generation = 0
				assertOwnerOutcome(t, before, rec, tc.wantGen, wantOwner, false)

				// The adopter's next intent carries an older generation than its adopting call (the
				// non-intent RPC saw a newer CR), which a recorded src.Generation would reject.
				next := tc.src
				next.ExpectedOwnerUID = ""
				next.Generation = tc.src.Generation - 1
				rec, err = s.SetSourcedComponentIntent(ctx, name, intentSpec("v2.0.0"), nil, next)
				if err != nil {
					t.Fatalf("SetSourcedComponentIntent(adopter) error = %v", err)
				}
				if !cmp.Equal(rec.Owner, ownerFor(next)) {
					t.Errorf("owner after the adopter's intent = %+v, want %+v", rec.Owner, ownerFor(next))
				}
			})
		}
	}
}

// TestUpdateObservedGeneration_UnchangedHeartbeat_Parity checks on both stores that a heartbeat
// that changes nothing keeps UpdateTime and Etag, sourced or not, while a changed observation
// advances them.
func TestUpdateObservedGeneration_UnchangedHeartbeat_Parity(t *testing.T) {
	for _, backend := range intentStoreBackends() {
		t.Run(backend.name, func(t *testing.T) {
			ctx := context.Background()
			s := backend.newStore(t)
			const name = "unchanged-heartbeat"
			before := seedOwnedComponent(ctx, t, s, name, false)

			heartbeats := []struct {
				name    string
				sources []store.RequestSource
			}{
				{name: "unsourced", sources: nil},
				{name: "sourced", sources: []store.RequestSource{ownerSource}},
			}
			for _, tt := range heartbeats {
				t.Run(tt.name, func(t *testing.T) {
					rec, err := seededHeartbeat(ctx, s, name, before, tt.sources...)
					if err != nil {
						t.Fatalf("UpdateObservedGeneration(unchanged, sources %v) error = %v", tt.sources, err)
					}
					assertOwnerOutcome(t, before, rec, 1, ownerFor(ownerSource), false)
					stored, err := s.GetComponent(ctx, name)
					if err != nil {
						t.Fatalf("GetComponent() error = %v", err)
					}
					assertOwnerOutcome(t, before, stored, 1, ownerFor(ownerSource), false)
				})
			}

			rec, err := s.UpdateObservedGeneration(ctx, name, 1, nil, componentspb.ComponentState_COMPONENT_STATE_ENABLED, "Degraded", nil, ownerSource)
			if err != nil {
				t.Fatalf("UpdateObservedGeneration(changed) error = %v", err)
			}
			if rec.UpdateTime.Equal(before.UpdateTime) || rec.Etag == before.Etag {
				t.Errorf("changed observation kept UpdateTime %v and Etag %q", rec.UpdateTime, rec.Etag)
			}
		})
	}
}

// TestSpannerStore_UpdateObservedGeneration_UnchangedHeartbeatRefreshesLastSeen checks that an
// unchanged sourced heartbeat still refreshes SourceLastSeenTime, and returns the stored value,
// while keeping UpdateTime. MemoryStore records no SourceLastSeenTime, so this runs on every
// dbstoretest.Backends() database.
func TestSpannerStore_UpdateObservedGeneration_UnchangedHeartbeatRefreshesLastSeen(t *testing.T) {
	forEachDBBackend(t, func(ctx context.Context, t *testing.T, s *dbstore.Store, db dbstoretest.Rows) {
		const name = "heartbeat-last-seen"
		seeded := seedOwnedComponent(ctx, t, s, name, false)
		lastSeenBefore, updateBefore := readSourceTimes(ctx, t, db, name)

		rec, err := seededHeartbeat(ctx, s, name, seeded, ownerSource)
		if err != nil {
			t.Fatalf("UpdateObservedGeneration(unchanged) error = %v", err)
		}

		lastSeenAfter, updateAfter := readSourceTimes(ctx, t, db, name)
		if !lastSeenAfter.After(lastSeenBefore) {
			t.Errorf("SourceLastSeenTime = %v, want after %v", lastSeenAfter, lastSeenBefore)
		}
		if !rec.SourceLastSeenTime.Equal(lastSeenAfter) {
			t.Errorf("returned SourceLastSeenTime = %v, want the stored %v", rec.SourceLastSeenTime, lastSeenAfter)
		}
		if !updateAfter.Equal(updateBefore) {
			t.Errorf("UpdateTime = %v, want unchanged %v", updateAfter, updateBefore)
		}
	})
}

// readSourceTimes returns SourceLastSeenTime and UpdateTime of the active record name.
func readSourceTimes(ctx context.Context, t *testing.T, db dbstoretest.Rows, name string) (lastSeen, update time.Time) {
	t.Helper()
	lastSeen, update, err := db.SourceTimes(ctx, name)
	if err != nil {
		t.Fatalf("query source times of %s error = %v", name, err)
	}
	return lastSeen, update
}

// TestUpdateObservedGeneration_ReadyTransitionsAndLifecycleClearing_Parity verifies across both
// MemoryStore and dbstore.Store that Status.Ready tracks explicit observations (and defaults to
// false when ready and access are omitted), preserves heartbeat idempotency, and is cleared on
// non-enabled transitions (intent update, cascaded deactivation, completion, and soft-deletion).
func TestUpdateObservedGeneration_ReadyTransitionsAndLifecycleClearing_Parity(t *testing.T) {
	for _, backend := range intentStoreBackends() {
		t.Run(backend.name, func(t *testing.T) {
			ctx := context.Background()
			s := backend.newStore(t)
			const name, depName = "ready-parity-comp", "ready-parity-dep"
			readyTrue, readyFalse := true, false

			mustObserve := func(comp string, gen int64, msg string, ready *bool, wantReady bool) *store.ComponentRecord {
				t.Helper()
				rec, err := s.UpdateObservedGeneration(ctx, comp, gen, nil, componentspb.ComponentState_COMPONENT_STATE_ENABLED, msg, ready)
				if err != nil {
					t.Fatalf("UpdateObservedGeneration(%s, ready=%v) error = %v", comp, ready, err)
				}
				if rec.Status.GetReady() != wantReady {
					t.Fatalf("UpdateObservedGeneration(%s, ready=%v) ready = %v, want %v", comp, ready, rec.Status.GetReady(), wantReady)
				}
				return rec
			}
			mustGetNotReady := func(comp, step string) {
				t.Helper()
				rec, err := s.GetComponent(ctx, comp)
				if err != nil {
					t.Fatalf("GetComponent(%s) after %s error = %v", comp, step, err)
				}
				if rec.Status.GetReady() {
					t.Errorf("%s after %s: ready = true, want false", comp, step)
				}
			}

			rootCreated, err := s.SetComponentIntent(ctx, name, intentSpec("v1.0.0"), nil, 1)
			if err != nil {
				t.Fatalf("SetComponentIntent(v1) error = %v", err)
			}

			// Explicit ready=true -> false -> true -> omitted ready (resolves false) -> explicit ready=true.
			mustObserve(name, 1, "Ready=True", &readyTrue, true)
			mustObserve(name, 1, "Ready=False", &readyFalse, false)
			mustObserve(name, 1, "Ready=True", &readyTrue, true)
			mustObserve(name, 1, "Ready=True", nil, false)
			readyRec := mustObserve(name, 1, "Ready=True", &readyTrue, true)

			// Identical heartbeat keeps UpdateTime and Etag.
			hb := mustObserve(name, 1, "Ready=True", &readyTrue, true)
			if !hb.UpdateTime.Equal(readyRec.UpdateTime) || hb.Etag != readyRec.Etag {
				t.Errorf("identical heartbeat changed record: got (UpdateTime=%v Etag=%q), want (%v %q)", hb.UpdateTime, hb.Etag, readyRec.UpdateTime, readyRec.Etag)
			}

			// Changed intent clears Ready.
			pending, err := s.SetComponentIntent(ctx, name, intentSpec("v2.0.0"), nil, 2)
			if err != nil {
				t.Fatalf("SetComponentIntent(v2) error = %v", err)
			}
			if pending.State != componentspb.ComponentState_COMPONENT_STATE_PENDING_RECONCILIATION || pending.Status.GetReady() {
				t.Errorf("after changed intent: state=%v ready=%v, want PENDING_RECONCILIATION and false", pending.State, pending.Status.GetReady())
			}

			// Re-mark root ready and add a ready dependent; cascade PrepareDeactivation clears Ready on both.
			mustObserve(name, 2, "Ready=True", &readyTrue, true)
			depSpec := intentSpec("v1.0.0")
			depSpec.Dependencies = []string{name}
			depCreated, err := s.SetComponentIntent(ctx, depName, depSpec, nil, 1)
			if err != nil {
				t.Fatalf("SetComponentIntent(%s) error = %v", depName, err)
			}
			mustObserve(depName, 1, "Ready=True", &readyTrue, true)

			if _, err := s.PrepareDeactivation(ctx, name, true); err != nil {
				t.Fatalf("PrepareDeactivation(cascade=true) error = %v", err)
			}
			mustGetNotReady(name, "PrepareDeactivation")
			mustGetNotReady(depName, "cascaded PrepareDeactivation")

			if err := s.CompleteDeactivation(ctx, depName, false); err != nil {
				t.Fatalf("CompleteDeactivation(%s) error = %v", depName, err)
			}
			mustGetNotReady(depName, "CompleteDeactivation")
			if err := s.CompleteDeactivation(ctx, name, false); err != nil {
				t.Fatalf("CompleteDeactivation(%s) error = %v", name, err)
			}
			mustGetNotReady(name, "CompleteDeactivation")

			// Re-mark both ready, then cascading ExecuteDeletion persists Status.Ready == false on DB backends.
			mustObserve(name, 2, "Ready=True", &readyTrue, true)
			mustObserve(depName, 1, "Ready=True", &readyTrue, true)
			if err := s.ExecuteDeletion(ctx, name, componentspb.DeletionPolicy_DELETION_POLICY_DELETE, true); err != nil {
				t.Fatalf("ExecuteDeletion() error = %v", err)
			}
			if rows, ok := s.(dbstoretest.Rows); ok {
				for _, id := range []int64{rootCreated.ComponentID, depCreated.ComponentID} {
					st, err := rows.StatusByID(ctx, id)
					if err != nil {
						t.Fatalf("StatusByID(%d) error = %v", id, err)
					}
					if st.GetState() != componentspb.ComponentState_COMPONENT_STATE_DELETED || st.GetReady() {
						t.Errorf("soft-deleted component %d status = (state=%v, ready=%v), want (DELETED, false)", id, st.GetState(), st.GetReady())
					}
				}
			}
		})
	}
}
