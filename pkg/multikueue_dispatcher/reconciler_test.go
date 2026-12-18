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
	"strings"
	"testing"
	"time"

	"github.com/go-logr/logr"
	"github.com/google/go-cmp/cmp"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/events"
	"sigs.k8s.io/controller-runtime/pkg/cache"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/config"
	"sigs.k8s.io/controller-runtime/pkg/manager"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"
	kueuev1beta2 "sigs.k8s.io/kueue/apis/kueue/v1beta2"
)

type fakeSnapshotReader struct {
	snaps map[string]WorkerSnapshot
	errs  map[string]error
	calls []string
}

func (f *fakeSnapshotReader) Snapshot(_ context.Context, cluster, ns, lq, accKey string) (WorkerSnapshot, error) {
	f.calls = append(f.calls, cluster+":"+ns+"/"+lq+":"+accKey)
	if err, ok := f.errs[cluster]; ok {
		return WorkerSnapshot{}, err
	}
	return f.snaps[cluster], nil
}

type fakeNominationPatcher struct {
	err     error
	patched [][]string
}

func (f *fakeNominationPatcher) PatchNominatedClusters(_ context.Context, _ *kueuev1beta2.Workload, clusters []string) error {
	if f.err != nil {
		return f.err
	}
	f.patched = append(f.patched, append([]string(nil), clusters...))
	return nil
}

type fakeStateStore struct {
	loaded  WorkloadState
	loadErr error
	saveErr error
	saved   []WorkloadState
}

func (f *fakeStateStore) Load(*kueuev1beta2.Workload) (WorkloadState, error) {
	return f.loaded, f.loadErr
}

func (f *fakeStateStore) Save(_ context.Context, _ *kueuev1beta2.Workload, s WorkloadState) error {
	if f.saveErr != nil {
		return f.saveErr
	}
	f.saved = append(f.saved, s)
	return nil
}

type fakeLedger struct {
	reserved []string
	demands  []corev1.ResourceList
	released []types.NamespacedName
}

func (f *fakeLedger) Reserve(key types.NamespacedName, cluster string, _ map[string]corev1.ResourceList, _ string, demand corev1.ResourceList) {
	f.reserved = append(f.reserved, key.String()+"->"+cluster)
	f.demands = append(f.demands, demand)
}

func (f *fakeLedger) Release(key types.NamespacedName) { f.released = append(f.released, key) }

func (*fakeLedger) InFlightForCluster(string, types.NamespacedName) (map[string]corev1.ResourceList, map[string]corev1.ResourceList) {
	return nil, nil
}

type errClient struct {
	client.Client
	getErr  func(key client.ObjectKey, obj client.Object) error
	listErr error
}

func (e *errClient) Get(ctx context.Context, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
	if e.getErr != nil {
		if err := e.getErr(key, obj); err != nil {
			return err
		}
	}
	return e.Client.Get(ctx, key, obj, opts...)
}

func (e *errClient) List(ctx context.Context, list client.ObjectList, opts ...client.ListOption) error {
	if e.listErr != nil {
		return e.listErr
	}
	return e.Client.List(ctx, list, opts...)
}

type stubFieldIndexer struct {
	err     error
	indexed []string
}

func (f *stubFieldIndexer) IndexField(_ context.Context, _ client.Object, field string, _ client.IndexerFunc) error {
	if f.err != nil {
		return f.err
	}
	f.indexed = append(f.indexed, field)
	return nil
}

type setupStubManager struct {
	manager.Manager
	scheme   *runtime.Scheme
	client   client.Client
	cache    cache.Cache
	indexer  client.FieldIndexer
	recorder events.EventRecorder
	added    int
}

func (s *setupStubManager) GetScheme() *runtime.Scheme           { return s.scheme }
func (s *setupStubManager) GetClient() client.Client             { return s.client }
func (s *setupStubManager) GetCache() cache.Cache                { return s.cache }
func (s *setupStubManager) GetFieldIndexer() client.FieldIndexer { return s.indexer }
func (s *setupStubManager) GetLogger() logr.Logger               { return logr.Discard() }
func (s *setupStubManager) GetEventRecorder(string) events.EventRecorder {
	return s.recorder
}
func (s *setupStubManager) GetControllerOptions() config.Controller {
	skip := true
	return config.Controller{SkipNameValidation: &skip}
}
func (s *setupStubManager) Add(manager.Runnable) error {
	s.added++
	return nil
}

func testScheme(t *testing.T) *runtime.Scheme {
	t.Helper()
	s := runtime.NewScheme()
	if err := corev1.AddToScheme(s); err != nil {
		t.Fatalf("corev1.AddToScheme() error = %v", err)
	}
	if err := kueuev1beta2.AddToScheme(s); err != nil {
		t.Fatalf("kueuev1beta2.AddToScheme() error = %v", err)
	}
	return s
}

func healthySnap() WorkerSnapshot {
	return WorkerSnapshot{
		LocalQueue:   QueueStatus{Exists: true, StopPolicy: kueuev1beta2.None, Active: true},
		ClusterQueue: QueueStatus{Exists: true, StopPolicy: kueuev1beta2.None, Active: true},
	}
}

func baseEligibleWorkload() *kueuev1beta2.Workload {
	return &kueuev1beta2.Workload{
		ObjectMeta: metav1.ObjectMeta{Name: "wl-1", Namespace: "team-a"},
		Spec: kueuev1beta2.WorkloadSpec{
			QueueName: "lq-gpu",
			PodSets: []kueuev1beta2.PodSet{
				{
					Name:  "main",
					Count: 1,
					Template: corev1.PodTemplateSpec{
						Spec: corev1.PodSpec{
							NodeSelector: map[string]string{LabelGKEAccelerator: "nvidia-l4"},
							Containers: []corev1.Container{
								{Name: "train", Resources: corev1.ResourceRequirements{Limits: resList(map[corev1.ResourceName]string{ResourceNvidiaGPU: "1"})}},
							},
						},
					},
				},
			},
		},
		Status: kueuev1beta2.WorkloadStatus{
			Conditions: []metav1.Condition{
				{Type: kueuev1beta2.WorkloadQuotaReserved, Status: metav1.ConditionTrue},
			},
			AdmissionChecks: []kueuev1beta2.AdmissionCheckState{
				{Name: "mk-check", State: kueuev1beta2.CheckStatePending},
			},
		},
	}
}

func mkAdmissionCheck(name, cfgName string) *kueuev1beta2.AdmissionCheck {
	return &kueuev1beta2.AdmissionCheck{
		ObjectMeta: metav1.ObjectMeta{Name: name},
		Spec: kueuev1beta2.AdmissionCheckSpec{
			ControllerName: kueuev1beta2.MultiKueueControllerName,
			Parameters: &kueuev1beta2.AdmissionCheckParametersReference{
				APIGroup: kueuev1beta2.GroupVersion.Group,
				Kind:     multiKueueConfigKind,
				Name:     cfgName,
			},
		},
	}
}

func mkConfig(name string, clusters ...string) *kueuev1beta2.MultiKueueConfig {
	return &kueuev1beta2.MultiKueueConfig{
		ObjectMeta: metav1.ObjectMeta{Name: name},
		Spec:       kueuev1beta2.MultiKueueConfigSpec{Clusters: clusters},
	}
}

func mkCluster(name string, active bool, labels map[string]string) *kueuev1beta2.MultiKueueCluster {
	status := metav1.ConditionFalse
	if active {
		status = metav1.ConditionTrue
	}
	return &kueuev1beta2.MultiKueueCluster{
		ObjectMeta: metav1.ObjectMeta{Name: name, Labels: labels},
		Status: kueuev1beta2.MultiKueueClusterStatus{
			Conditions: []metav1.Condition{{Type: kueuev1beta2.MultiKueueClusterActive, Status: status}},
		},
	}
}

type testHarness struct {
	r         *Reconciler
	snapshots *fakeSnapshotReader
	patcher   *fakeNominationPatcher
	store     *fakeStateStore
	ledger    *fakeLedger
	rec       *events.FakeRecorder
	logs      *bytes.Buffer
}

func newIndexedFakeClient(t *testing.T, objs ...client.Object) client.Client {
	t.Helper()
	return fake.NewClientBuilder().
		WithScheme(testScheme(t)).
		WithIndex(&kueuev1beta2.Workload{}, WorkloadOwnerUIDIndex, ExtractWorkloadOwnerUIDs).
		WithObjects(objs...).
		Build()
}

func newTestHarness(t *testing.T, objs []client.Object, snaps map[string]WorkerSnapshot, snapErrs map[string]error) *testHarness {
	t.Helper()
	return newTestHarnessWithClient(t, newIndexedFakeClient(t, objs...), snaps, snapErrs)
}

func newTestHarnessWithClient(t *testing.T, cl client.Client, snaps map[string]WorkerSnapshot, snapErrs map[string]error) *testHarness {
	t.Helper()
	var logs bytes.Buffer
	h := &testHarness{
		snapshots: &fakeSnapshotReader{snaps: snaps, errs: snapErrs},
		patcher:   &fakeNominationPatcher{},
		store:     &fakeStateStore{},
		ledger:    &fakeLedger{},
		rec:       events.NewFakeRecorder(8),
		logs:      &logs,
	}
	h.rec.Verbose = true
	fixedNow := time.Date(2026, 12, 18, 17, 30, 0, 0, time.UTC)
	r, err := NewReconciler(ReconcilerParams{
		Config: defaultTestConfig(t),
		Client: cl,
		Collaborators: Collaborators{
			Snapshots:  h.snapshots,
			Patcher:    h.patcher,
			StateStore: h.store,
			Ledger:     h.ledger,
			Logger:     slog.New(slog.NewTextHandler(&logs, nil)),
		},
		Recorder: h.rec,
		Now:      func() time.Time { return fixedNow },
	})
	if err != nil {
		t.Fatalf("NewReconciler() error = %v", err)
	}
	h.r = r
	return h
}

func TestNewReconciler(t *testing.T) {
	cfg := defaultTestConfig(t)
	cl := fake.NewClientBuilder().WithScheme(testScheme(t)).Build()
	fb := noopCollaborators{logger: slog.Default()}
	valid := ReconcilerParams{
		Config:        cfg,
		Client:        cl,
		Collaborators: Collaborators{Snapshots: fb, Patcher: fb, StateStore: fb, Ledger: fb},
		Recorder:      events.NewFakeRecorder(1),
	}

	tests := []struct {
		name    string
		mutate  func(*ReconcilerParams)
		wantErr bool
	}{
		{name: "valid defaults logger and now", mutate: func(*ReconcilerParams) {}},
		{name: "invalid config", mutate: func(p *ReconcilerParams) { p.Config.OrderingMode = "bad" }, wantErr: true},
		{name: "nil client", mutate: func(p *ReconcilerParams) { p.Client = nil }, wantErr: true},
		{name: "nil snapshots", mutate: func(p *ReconcilerParams) { p.Snapshots = nil }, wantErr: true},
		{name: "nil patcher", mutate: func(p *ReconcilerParams) { p.Patcher = nil }, wantErr: true},
		{name: "nil stateStore", mutate: func(p *ReconcilerParams) { p.StateStore = nil }, wantErr: true},
		{name: "nil ledger", mutate: func(p *ReconcilerParams) { p.Ledger = nil }, wantErr: true},
		{name: "nil recorder", mutate: func(p *ReconcilerParams) { p.Recorder = nil }, wantErr: true},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			p := valid
			tt.mutate(&p)
			r, err := NewReconciler(p)
			if (err != nil) != tt.wantErr {
				t.Fatalf("NewReconciler() err = %v, wantErr %v", err, tt.wantErr)
			}
			if !tt.wantErr && (r.p.Logger == nil || r.p.Now == nil) {
				t.Error("expected default Logger and Now to be populated")
			}
		})
	}
}

func TestReconcile_EligibilityGuards(t *testing.T) {
	prefix := defaultTestConfig(t).AnnotationPrefix
	falseVal := false
	assigned := "us-east1"
	now := metav1.Now()
	req := reconcile.Request{NamespacedName: types.NamespacedName{Namespace: "team-a", Name: "wl-1"}}

	baseObjs := func(wl *kueuev1beta2.Workload, extra ...client.Object) []client.Object {
		objs := []client.Object{
			mkAdmissionCheck("mk-check", "mk-cfg"),
			mkConfig("mk-cfg", "us-east1"),
			mkCluster("us-east1", true, nil),
		}
		if wl != nil {
			objs = append(objs, wl)
		}
		return append(objs, extra...)
	}
	wlObjs := func(mutate func(*kueuev1beta2.Workload), extra ...client.Object) []client.Object {
		wl := baseEligibleWorkload()
		if mutate != nil {
			mutate(wl)
		}
		return baseObjs(wl, extra...)
	}
	otherCheck := &kueuev1beta2.AdmissionCheck{
		ObjectMeta: metav1.ObjectMeta{Name: "other-check"},
		Spec:       kueuev1beta2.AdmissionCheckSpec{ControllerName: "custom.io/check"},
	}
	siblingWith := func(cluster *string) *kueuev1beta2.Workload {
		return &kueuev1beta2.Workload{
			ObjectMeta: metav1.ObjectMeta{
				Name:            "wl-0",
				Namespace:       "team-a",
				OwnerReferences: []metav1.OwnerReference{{UID: "owner-uid-1"}},
			},
			Status: kueuev1beta2.WorkloadStatus{ClusterName: cluster},
		}
	}
	healthy := map[string]WorkerSnapshot{"us-east1": healthySnap()}

	tests := []struct {
		name        string
		objs        []client.Object
		snaps       map[string]WorkerSnapshot
		wantPatch   [][]string
		wantRelease []types.NamespacedName
	}{
		{name: "workload not found releases ledger", objs: baseObjs(nil), snaps: healthy, wantRelease: []types.NamespacedName{req.NamespacedName}},
		{name: "guard 1: deleting workload releases ledger", objs: wlObjs(func(wl *kueuev1beta2.Workload) {
			wl.DeletionTimestamp = &now
			wl.Finalizers = []string{"kueue.x-k8s.io/resource-in-use"}
		}), snaps: healthy, wantRelease: []types.NamespacedName{req.NamespacedName}},
		{name: "guard 1: spec.active false releases ledger", objs: wlObjs(func(wl *kueuev1beta2.Workload) { wl.Spec.Active = &falseVal }), snaps: healthy, wantRelease: []types.NamespacedName{req.NamespacedName}},
		{name: "guard 1: Finished=True releases ledger", objs: wlObjs(func(wl *kueuev1beta2.Workload) {
			wl.Status.Conditions = append(wl.Status.Conditions, metav1.Condition{Type: kueuev1beta2.WorkloadFinished, Status: metav1.ConditionTrue})
		}), snaps: healthy, wantRelease: []types.NamespacedName{req.NamespacedName}},
		{name: "guard 1: status.clusterName set releases ledger", objs: wlObjs(func(wl *kueuev1beta2.Workload) { wl.Status.ClusterName = &assigned }), snaps: healthy, wantRelease: []types.NamespacedName{req.NamespacedName}},
		{name: "guard 2: QuotaReserved missing releases ledger", objs: wlObjs(func(wl *kueuev1beta2.Workload) { wl.Status.Conditions = nil }), snaps: healthy, wantRelease: []types.NamespacedName{req.NamespacedName}},
		{name: "guard 3: Evicted=True releases ledger", objs: wlObjs(func(wl *kueuev1beta2.Workload) {
			wl.Status.Conditions = append(wl.Status.Conditions, metav1.Condition{Type: kueuev1beta2.WorkloadEvicted, Status: metav1.ConditionTrue})
		}), snaps: healthy, wantRelease: []types.NamespacedName{req.NamespacedName}},
		{name: "existing nominatedClusterNames preserved as idempotent no-op", objs: wlObjs(func(wl *kueuev1beta2.Workload) { wl.Status.NominatedClusterNames = []string{"us-west1"} }), snaps: healthy},
		{name: "guard 4: MultiKueue check Ready skips", objs: wlObjs(func(wl *kueuev1beta2.Workload) { wl.Status.AdmissionChecks[0].State = kueuev1beta2.CheckStateReady }), snaps: healthy},
		{name: "guard 4: other AdmissionCheck Pending skips", objs: wlObjs(func(wl *kueuev1beta2.Workload) {
			wl.Status.AdmissionChecks = append(wl.Status.AdmissionChecks, kueuev1beta2.AdmissionCheckState{Name: "other-check", State: kueuev1beta2.CheckStatePending})
		}, otherCheck), snaps: healthy},
		{name: "guard 4: other AdmissionCheck Ready allows nomination", objs: wlObjs(func(wl *kueuev1beta2.Workload) {
			wl.Status.AdmissionChecks = append(wl.Status.AdmissionChecks, kueuev1beta2.AdmissionCheckState{Name: "other-check", State: kueuev1beta2.CheckStateReady})
		}, otherCheck), snaps: healthy, wantPatch: [][]string{{"us-east1"}}},
		{name: "guard 4: missing AdmissionCheck skips cleanly", objs: []client.Object{baseEligibleWorkload()}},
		{name: "guard 5: elastic slice replacement annotation skips", objs: wlObjs(func(wl *kueuev1beta2.Workload) {
			wl.Annotations = map[string]string{annotationWorkloadSliceReplacementFor: "team-a/old-slice"}
		}), snaps: healthy},
		{name: "guard 5: component-workload-index > 0 skips", objs: wlObjs(func(wl *kueuev1beta2.Workload) {
			wl.Annotations = map[string]string{annotationComponentWorkloadIndex: "2"}
		}), snaps: healthy},
		{name: "guard 5: component-workload-index 0 is eligible", objs: wlObjs(func(wl *kueuev1beta2.Workload) {
			wl.Annotations = map[string]string{annotationComponentWorkloadIndex: "0"}
		}), snaps: healthy, wantPatch: [][]string{{"us-east1"}}},
		{name: "guard 5: sibling sharing OwnerReference UID with clusterName skips", objs: wlObjs(func(wl *kueuev1beta2.Workload) {
			wl.OwnerReferences = []metav1.OwnerReference{{UID: "owner-uid-1"}}
		}, siblingWith(&assigned)), snaps: healthy},
		{name: "guard 5: unassigned sibling sharing OwnerReference UID is eligible", objs: wlObjs(func(wl *kueuev1beta2.Workload) {
			wl.OwnerReferences = []metav1.OwnerReference{{UID: ""}, {UID: "owner-uid-1"}}
		}, siblingWith(nil)), snaps: healthy, wantPatch: [][]string{{"us-east1"}}},
		{name: "guard 5: assigned workload with different OwnerReference UID does not block", objs: wlObjs(func(wl *kueuev1beta2.Workload) {
			wl.OwnerReferences = []metav1.OwnerReference{{UID: "owner-uid-1"}}
		}, &kueuev1beta2.Workload{
			ObjectMeta: metav1.ObjectMeta{
				Name:            "unrelated-wl",
				Namespace:       "team-a",
				OwnerReferences: []metav1.OwnerReference{{UID: "other-owner-uid"}},
			},
			Status: kueuev1beta2.WorkloadStatus{ClusterName: &assigned},
		}), snaps: healthy, wantPatch: [][]string{{"us-east1"}}},
		{
			name: "guard 6: inactive, cordoned, and missing clusters excluded",
			objs: []client.Object{
				baseEligibleWorkload(), mkAdmissionCheck("mk-check", "mk-cfg"),
				mkConfig("mk-cfg", "missing", "inactive", "cordoned"),
				mkCluster("inactive", false, nil),
				mkCluster("cordoned", true, map[string]string{prefix + "/cordon": "true"}),
			},
			snaps: map[string]WorkerSnapshot{"cordoned": healthySnap()},
		},
		{
			name: "guard 6: AdmissionCheck without parameters skips cleanly",
			objs: []client.Object{
				baseEligibleWorkload(),
				&kueuev1beta2.AdmissionCheck{
					ObjectMeta: metav1.ObjectMeta{Name: "mk-check"},
					Spec:       kueuev1beta2.AdmissionCheckSpec{ControllerName: kueuev1beta2.MultiKueueControllerName},
				},
			},
		},
		{
			name: "guard 6: missing MultiKueueConfig skips cleanly",
			objs: []client.Object{baseEligibleWorkload(), mkAdmissionCheck("mk-check", "missing-cfg")},
		},
		{
			name:  "guard 7: missing LocalQueue excludes worker",
			objs:  wlObjs(nil),
			snaps: map[string]WorkerSnapshot{"us-east1": {ClusterQueue: QueueStatus{Exists: true, StopPolicy: kueuev1beta2.None, Active: true}}},
		},
		{
			name: "guard 7: HoldAndDrain excludes worker even if Active is true",
			objs: wlObjs(nil),
			snaps: map[string]WorkerSnapshot{"us-east1": {
				LocalQueue:   QueueStatus{Exists: true, StopPolicy: kueuev1beta2.HoldAndDrain, Active: true},
				ClusterQueue: QueueStatus{Exists: true, StopPolicy: kueuev1beta2.None, Active: true},
			}},
		},
		{
			name: "guard 7: StopPolicy Hold with Active=False marks QueueHeld (not selected by stepping stone)",
			objs: wlObjs(nil),
			snaps: map[string]WorkerSnapshot{"us-east1": {
				LocalQueue:   QueueStatus{Exists: true, StopPolicy: kueuev1beta2.Hold, Active: false},
				ClusterQueue: QueueStatus{Exists: true, StopPolicy: kueuev1beta2.None, Active: true},
			}},
		},
		{
			name: "guard 7: StopPolicy None with Active=False excludes worker",
			objs: wlObjs(nil),
			snaps: map[string]WorkerSnapshot{"us-east1": {
				LocalQueue:   QueueStatus{Exists: true, StopPolicy: kueuev1beta2.None, Active: true},
				ClusterQueue: QueueStatus{Exists: true, StopPolicy: kueuev1beta2.None, Active: false},
			}},
		},
		{name: "guard 7: CacheStale skips queue check and is not nominated by stepping stone", objs: wlObjs(nil), snaps: map[string]WorkerSnapshot{"us-east1": {CacheStale: true}}},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			h := newTestHarness(t, tt.objs, tt.snaps, nil)
			if _, err := h.r.Reconcile(context.Background(), req); err != nil {
				t.Fatalf("Reconcile() error = %v", err)
			}
			if diff := cmp.Diff(tt.wantPatch, h.patcher.patched); diff != "" {
				t.Errorf("patched clusters mismatch (-want +got):\n%s", diff)
			}
			if diff := cmp.Diff(tt.wantRelease, h.ledger.released); diff != "" {
				t.Errorf("released ledger keys mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

func TestGuard7_StopPolicyBeforeActiveAndUnknownPolicy(t *testing.T) {
	// Directly verify resolveCandidates preserves Hold (Active=False) as QueueHeld=true,
	// preserves CacheStale=true (unknown, never zero), and excludes HoldAndDrain/None+Inactive/unknown.
	wl := baseEligibleWorkload()
	ac := mkAdmissionCheck("mk-check", "mk-cfg")
	objs := []client.Object{
		wl, ac,
		mkConfig("mk-cfg", "held-cq", "stale", "drained", "inactive-none", "unknown-pol"),
		mkCluster("held-cq", true, nil),
		mkCluster("stale", true, nil),
		mkCluster("drained", true, nil),
		mkCluster("inactive-none", true, nil),
		mkCluster("unknown-pol", true, nil),
	}
	snaps := map[string]WorkerSnapshot{
		"held-cq": {
			LocalQueue:   QueueStatus{Exists: true, Active: true},
			ClusterQueue: QueueStatus{Exists: true, StopPolicy: kueuev1beta2.Hold, Active: false},
		},
		"stale": {CacheStale: true},
		"drained": {
			LocalQueue:   QueueStatus{Exists: true, StopPolicy: kueuev1beta2.None, Active: true},
			ClusterQueue: QueueStatus{Exists: true, StopPolicy: kueuev1beta2.HoldAndDrain, Active: false},
		},
		"inactive-none": {
			LocalQueue:   QueueStatus{Exists: true, StopPolicy: kueuev1beta2.None, Active: false},
			ClusterQueue: QueueStatus{Exists: true, StopPolicy: kueuev1beta2.None, Active: true},
		},
		"unknown-pol": {
			LocalQueue:   QueueStatus{Exists: true, StopPolicy: kueuev1beta2.StopPolicy("FuturePolicy"), Active: true},
			ClusterQueue: QueueStatus{Exists: true, StopPolicy: kueuev1beta2.None, Active: true},
		},
	}

	h := newTestHarness(t, objs, snaps, nil)
	got, err := h.r.resolveCandidates(context.Background(), wl, ac, "nvidia-l4")
	if err != nil {
		t.Fatalf("resolveCandidates() error = %v", err)
	}
	want := []CandidateCluster{
		{Name: "held-cq", Priority: 0, Snapshot: snaps["held-cq"], QueueHeld: true},
		{Name: "stale", Priority: 0, Snapshot: snaps["stale"], QueueHeld: false},
	}
	if diff := cmp.Diff(want, got); diff != "" {
		t.Errorf("resolveCandidates() mismatch (-want +got):\n%s", diff)
	}
}

func TestReconcile_SteppingStonePriorityMinimizationAndSideEffects(t *testing.T) {
	prefix := defaultTestConfig(t).AnnotationPrefix
	wl := baseEligibleWorkload()
	wl.Spec.PodSets[0].Template.Annotations = map[string]string{AnnotationGCSFuseVolumes: "true"}

	objs := []client.Object{
		wl,
		mkAdmissionCheck("mk-check", "mk-cfg"),
		mkConfig("mk-cfg", "held-p0", "err-p0", "us-west1", "us-east1", "asia-northeast1", "us-east1"),
		mkCluster("held-p0", true, map[string]string{prefix + "/priority": "-1"}),
		mkCluster("err-p0", true, map[string]string{prefix + "/priority": "-1"}),
		mkCluster("us-west1", true, map[string]string{prefix + "/priority": "2"}),
		mkCluster("us-east1", true, map[string]string{prefix + "/priority": "invalid"}), // defaults to 0
		mkCluster("asia-northeast1", true, map[string]string{prefix + "/priority": "0"}),
	}
	snaps := map[string]WorkerSnapshot{
		"held-p0": {
			LocalQueue:   QueueStatus{Exists: true, StopPolicy: kueuev1beta2.Hold, Active: false},
			ClusterQueue: QueueStatus{Exists: true, StopPolicy: kueuev1beta2.None, Active: true},
		},
		"us-west1":        healthySnap(),
		"us-east1":        healthySnap(),
		"asia-northeast1": healthySnap(),
	}
	snapErrs := map[string]error{"err-p0": errors.New("worker unreachable")}

	h := newTestHarness(t, objs, snaps, snapErrs)
	req := reconcile.Request{NamespacedName: types.NamespacedName{Namespace: "team-a", Name: "wl-1"}}
	if _, err := h.r.Reconcile(context.Background(), req); err != nil {
		t.Fatalf("Reconcile() error = %v", err)
	}

	// Priority 0 beats priority 2; among priority 0 healthy clusters ("us-east1", "asia-northeast1"),
	// ascending cluster name selects "asia-northeast1".
	if diff := cmp.Diff([][]string{{"asia-northeast1"}}, h.patcher.patched); diff != "" {
		t.Errorf("patched mismatch (-want +got):\n%s", diff)
	}
	if diff := cmp.Diff([]string{"team-a/wl-1->asia-northeast1"}, h.ledger.reserved); diff != "" {
		t.Errorf("ledger.reserved mismatch (-want +got):\n%s", diff)
	}
	wantDemand := resList(map[corev1.ResourceName]string{
		corev1.ResourceCPU:              "250m",
		corev1.ResourceMemory:           "256Mi",
		corev1.ResourceEphemeralStorage: "5Gi",
		ResourceNvidiaGPU:               "1",
	})
	if diff := cmp.Diff([]corev1.ResourceList{wantDemand}, h.ledger.demands, quantityCmpOpt()); diff != "" {
		t.Errorf("ledger.demands mismatch (-want +got):\n%s", diff)
	}
	wantSaved := []WorkloadState{{
		NominatedClusters: []string{"asia-northeast1"},
		NominatedAt:       time.Date(2026, 12, 18, 17, 30, 0, 0, time.UTC),
	}}
	if diff := cmp.Diff(wantSaved, h.store.saved); diff != "" {
		t.Errorf("stateStore.saved mismatch (-want +got):\n%s", diff)
	}
	if len(h.snapshots.calls) != 5 {
		t.Errorf("expected 5 deduplicated Snapshot calls, got %d (%v)", len(h.snapshots.calls), h.snapshots.calls)
	}
	select {
	case ev := <-h.rec.Events:
		if !strings.Contains(ev, "Normal ClusterNominated Nominate Nominated cluster asia-northeast1 (kind=gpu accelerator=nvidia-l4)") {
			t.Errorf("unexpected Event: %q", ev)
		}
	default:
		t.Error("expected Normal ClusterNominated Event to be emitted")
	}
	if !strings.Contains(h.logs.String(), "invalid cluster priority label") || !strings.Contains(h.logs.String(), "worker snapshot failed") {
		t.Errorf("expected WARN logs for invalid priority and snapshot error, got: %s", h.logs.String())
	}
}

func TestReconcile_ErrorPropagation(t *testing.T) {
	req := reconcile.Request{NamespacedName: types.NamespacedName{Namespace: "team-a", Name: "wl-1"}}
	boom := errors.New("boom")

	t.Run("client get and list errors propagate", func(t *testing.T) {
		wl := baseEligibleWorkload()
		wl.OwnerReferences = []metav1.OwnerReference{{UID: "uid-1"}}
		base := newIndexedFakeClient(t,
			wl, mkAdmissionCheck("mk-check", "mk-cfg"), mkConfig("mk-cfg", "c1"), mkCluster("c1", true, nil),
		)

		cases := []struct {
			name string
			cl   client.Client
		}{
			{name: "workload get", cl: &errClient{Client: base, getErr: func(_ client.ObjectKey, o client.Object) error {
				if _, ok := o.(*kueuev1beta2.Workload); ok {
					return boom
				}
				return nil
			}}},
			{name: "admission check get", cl: &errClient{Client: base, getErr: func(_ client.ObjectKey, o client.Object) error {
				if _, ok := o.(*kueuev1beta2.AdmissionCheck); ok {
					return boom
				}
				return nil
			}}},
			{name: "sibling list", cl: &errClient{Client: base, listErr: boom}},
			{name: "multikueue config get", cl: &errClient{Client: base, getErr: func(_ client.ObjectKey, o client.Object) error {
				if _, ok := o.(*kueuev1beta2.MultiKueueConfig); ok {
					return boom
				}
				return nil
			}}},
			{name: "multikueue cluster get", cl: &errClient{Client: base, getErr: func(_ client.ObjectKey, o client.Object) error {
				if _, ok := o.(*kueuev1beta2.MultiKueueCluster); ok {
					return boom
				}
				return nil
			}}},
		}
		for _, tc := range cases {
			t.Run(tc.name, func(t *testing.T) {
				h := newTestHarnessWithClient(t, tc.cl, map[string]WorkerSnapshot{"c1": healthySnap()}, nil)
				if _, err := h.r.Reconcile(context.Background(), req); !errors.Is(err, boom) {
					t.Errorf("Reconcile() err = %v, want errors.Is(boom)", err)
				}
			})
		}
	})

	t.Run("collaborator load, patch, and save errors propagate without partial event emission", func(t *testing.T) {
		objs := []client.Object{
			baseEligibleWorkload(), mkAdmissionCheck("mk-check", "mk-cfg"),
			mkConfig("mk-cfg", "c1"), mkCluster("c1", true, nil),
		}
		for _, mode := range []string{"load", "patch", "save"} {
			t.Run(mode, func(t *testing.T) {
				h := newTestHarness(t, objs, map[string]WorkerSnapshot{"c1": healthySnap()}, nil)
				switch mode {
				case "load":
					h.store.loadErr = boom
				case "patch":
					h.patcher.err = boom
				case "save":
					h.store.saveErr = boom
				}
				if _, err := h.r.Reconcile(context.Background(), req); !errors.Is(err, boom) {
					t.Fatalf("Reconcile() err = %v, want boom", err)
				}
				if mode != "patch" && len(h.patcher.patched) != 0 {
					t.Errorf("expected no nomination patch on %s error, got %v", mode, h.patcher.patched)
				}
				if len(h.ledger.reserved) != 0 {
					t.Errorf("expected no reservation on %s error, got %v", mode, h.ledger.reserved)
				}
				if len(h.rec.Events) != 0 {
					t.Errorf("expected no event on %s error", mode)
				}
			})
		}
	})
}

func TestSetupWithManagerAndReconcilerSetup(t *testing.T) {
	cfg := defaultTestConfig(t)
	cl := fake.NewClientBuilder().WithScheme(testScheme(t)).Build()
	rec := events.NewFakeRecorder(4)

	ctx := context.Background()
	var r *Reconciler
	if err := r.SetupWithManager(ctx, nil); err == nil {
		t.Error("SetupWithManager(nil) expected error")
	}
	if err := r.SetupWithManager(ctx, &setupStubManager{}); err == nil {
		t.Error("SetupWithManager with nil field indexer expected error")
	}
	if err := r.SetupWithManager(ctx, &setupStubManager{indexer: &stubFieldIndexer{err: errors.New("index fail")}}); err == nil {
		t.Error("SetupWithManager with failing field indexer expected error")
	}
	if err := NewReconcilerSetup(Collaborators{})(ctx, nil, cfg); err == nil {
		t.Error("NewReconcilerSetup with nil manager expected error")
	}
	if got := ExtractWorkloadOwnerUIDs(&corev1.Pod{}); got != nil {
		t.Errorf("ExtractWorkloadOwnerUIDs(non-workload) = %v, want nil", got)
	}

	var logs bytes.Buffer
	logger := slog.New(slog.NewTextHandler(&logs, nil))
	indexer := &stubFieldIndexer{}
	mgr := &setupStubManager{
		scheme:   testScheme(t),
		client:   cl,
		cache:    &fakeCache{},
		indexer:  indexer,
		recorder: rec,
	}
	if err := NewReconcilerSetup(Collaborators{Logger: logger})(ctx, mgr, cfg); err != nil {
		t.Fatalf("NewReconcilerSetup() error = %v", err)
	}
	if diff := cmp.Diff([]string{WorkloadOwnerUIDIndex}, indexer.indexed); diff != "" {
		t.Errorf("registered field indexes mismatch (-want +got):\n%s", diff)
	}
	badCfg := cfg
	badCfg.OrderingMode = "invalid"
	if err := NewReconcilerSetup(Collaborators{Logger: logger})(ctx, mgr, badCfg); err == nil {
		t.Error("NewReconcilerSetup with invalid config expected error")
	}
	if mgr.added != 1 {
		t.Errorf("expected 1 controller runnable added to manager, got %d", mgr.added)
	}
	for _, name := range []string{"snapshots", "patcher", "stateStore", "ledger"} {
		if !strings.Contains(logs.String(), name) {
			t.Errorf("expected fallback WARN log mentioning %q, got: %s", name, logs.String())
		}
	}

	// Exercise noopCollaborators methods directly to confirm safe stale/no-op behavior.
	fb := noopCollaborators{logger: logger}
	snap, err := fb.Snapshot(context.Background(), "c1", "ns", "lq", "cpu")
	if err != nil || !snap.CacheStale {
		t.Errorf("noop Snapshot() = (%+v, %v), want CacheStale=true, nil", snap, err)
	}
	if err := fb.PatchNominatedClusters(context.Background(), baseEligibleWorkload(), []string{"c1"}); err != nil {
		t.Errorf("noop PatchNominatedClusters() error = %v", err)
	}
	if state, err := fb.Load(baseEligibleWorkload()); err != nil || len(state.NominatedClusters) != 0 {
		t.Errorf("noop Load() = (%+v, %v), want zero state", state, err)
	}
	if err := fb.Save(context.Background(), baseEligibleWorkload(), WorkloadState{}); err != nil {
		t.Errorf("noop Save() error = %v", err)
	}
	fb.Reserve(types.NamespacedName{Namespace: "ns", Name: "wl"}, "c1", nil, "", nil)
	fb.Release(types.NamespacedName{Namespace: "ns", Name: "wl"})
	if nf, ff := fb.InFlightForCluster("c1", types.NamespacedName{}); nf != nil || ff != nil {
		t.Errorf("noop InFlightForCluster() = (%v, %v), want nil, nil", nf, ff)
	}
}
