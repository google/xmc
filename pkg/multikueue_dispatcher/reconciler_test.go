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
	"fmt"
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

type recordingCache struct {
	cache.Cache
	informerTypes    []string
	blockUntilSynced []*bool
	informerErr      error
}

func (c *recordingCache) GetInformer(_ context.Context, obj client.Object, opts ...cache.InformerGetOption) (cache.Informer, error) {
	o := &cache.InformerGetOptions{}
	for _, opt := range opts {
		opt(o)
	}
	c.informerTypes = append(c.informerTypes, fmt.Sprintf("%T", obj))
	c.blockUntilSynced = append(c.blockUntilSynced, o.BlockUntilSynced)
	return nil, c.informerErr
}

type reconcilerTestManager struct {
	manager.Manager
	scheme    *runtime.Scheme
	cl        client.Client
	cache     *recordingCache
	recorder  events.EventRecorder
	runnables []manager.Runnable
}

func testScheme(t *testing.T) *runtime.Scheme {
	t.Helper()
	s := runtime.NewScheme()
	if err := errors.Join(corev1.AddToScheme(s), kueuev1beta2.AddToScheme(s)); err != nil {
		t.Fatalf("add to scheme: %v", err)
	}
	return s
}

func newTestManager(t *testing.T) *reconcilerTestManager {
	t.Helper()
	s := testScheme(t)
	return &reconcilerTestManager{scheme: s, cl: fake.NewClientBuilder().WithScheme(s).Build(), cache: &recordingCache{}, recorder: events.NewFakeRecorder(8)}
}

func (m *reconcilerTestManager) GetScheme() *runtime.Scheme                     { return m.scheme }
func (m *reconcilerTestManager) GetClient() client.Client                       { return m.cl }
func (m *reconcilerTestManager) GetEventRecorder(_ string) events.EventRecorder { return m.recorder }
func (m *reconcilerTestManager) GetLogger() logr.Logger                         { return logr.Discard() }
func (m *reconcilerTestManager) Add(r manager.Runnable) error {
	m.runnables = append(m.runnables, r)
	return nil
}
func (m *reconcilerTestManager) GetCache() cache.Cache {
	if m.cache == nil {
		return nil
	}
	return m.cache
}
func (m *reconcilerTestManager) GetControllerOptions() config.Controller {
	skip := true
	return config.Controller{SkipNameValidation: &skip}
}

type fakeCollaborators struct {
	byCluster map[string]WorkerSnapshot
	snapErrs  map[string]error
	snapCalls []string
	accKeys   []string
	patches   [][]string
	saved     []WorkloadState
	reserved  []string
	demands   []corev1.ResourceList
	released  []types.NamespacedName
	trace     []string
	loadErr   error
	saveErr   error
	patchErr  error
}

func (f *fakeCollaborators) Snapshot(_ context.Context, cluster, _, _, accKey string) (WorkerSnapshot, error) {
	f.snapCalls, f.accKeys = append(f.snapCalls, cluster), append(f.accKeys, accKey)
	if err := f.snapErrs[cluster]; err != nil {
		return WorkerSnapshot{}, err
	}
	return f.byCluster[cluster], nil
}

func (f *fakeCollaborators) PatchNominatedClusters(_ context.Context, _ *kueuev1beta2.Workload, clusters []string) error {
	f.trace = append(f.trace, "patch")
	if f.patchErr != nil {
		return f.patchErr
	}
	f.patches = append(f.patches, append([]string(nil), clusters...))
	return nil
}

func (f *fakeCollaborators) Load(*kueuev1beta2.Workload) (WorkloadState, error) {
	return WorkloadState{}, f.loadErr
}

func (f *fakeCollaborators) Save(_ context.Context, _ *kueuev1beta2.Workload, st WorkloadState) error {
	f.trace = append(f.trace, "save")
	if f.saveErr != nil {
		return f.saveErr
	}
	f.saved = append(f.saved, st)
	return nil
}

func (f *fakeCollaborators) Reserve(key types.NamespacedName, cluster string, demand corev1.ResourceList) {
	f.reserved, f.demands = append(f.reserved, fmt.Sprintf("%s->%s", key, cluster)), append(f.demands, demand)
}

func (f *fakeCollaborators) Release(key types.NamespacedName) { f.released = append(f.released, key) }

type errClient struct {
	client.Client
	failKey types.NamespacedName
	err     error
}

func (e *errClient) Get(ctx context.Context, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
	if key == e.failKey {
		return e.err
	}
	return e.Client.Get(ctx, key, obj, opts...)
}

type testHarness struct {
	cfg      Config
	cl       client.Client
	collab   *fakeCollaborators
	recorder *events.FakeRecorder
	logs     bytes.Buffer
	now      time.Time
}

func newTestHarness(t *testing.T, objs ...client.Object) *testHarness {
	t.Helper()
	return &testHarness{
		cfg:      defaultTestConfig(t),
		cl:       fake.NewClientBuilder().WithScheme(testScheme(t)).WithObjects(objs...).Build(),
		collab:   &fakeCollaborators{byCluster: map[string]WorkerSnapshot{}, snapErrs: map[string]error{}},
		recorder: events.NewFakeRecorder(8),
		now:      time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC),
	}
}

func (h *testHarness) params(t *testing.T) ReconcilerParams {
	t.Helper()
	return ReconcilerParams{
		Config: h.cfg, Client: h.cl, Recorder: h.recorder, Now: func() time.Time { return h.now },
		Collaborators: Collaborators{Snapshots: h.collab, Patcher: h.collab, StateStore: h.collab, Ledger: h.collab, Logger: slog.New(slog.NewTextHandler(&h.logs, nil))},
	}
}

func (h *testHarness) reconciler(t *testing.T) *Reconciler {
	t.Helper()
	rec, err := NewReconciler(h.params(t))
	if err != nil {
		t.Fatalf("NewReconciler() error = %v", err)
	}
	return rec
}

func eligibleWorkload(name string) *kueuev1beta2.Workload {
	return &kueuev1beta2.Workload{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "ns"},
		Spec:       kueuev1beta2.WorkloadSpec{QueueName: "lq"},
		Status: kueuev1beta2.WorkloadStatus{
			Conditions:      []metav1.Condition{{Type: kueuev1beta2.WorkloadQuotaReserved, Status: metav1.ConditionTrue}},
			AdmissionChecks: []kueuev1beta2.AdmissionCheckState{{Name: "mk-ac", State: kueuev1beta2.CheckStatePending}},
		},
	}
}

func mkCheck(name, cfgName string) *kueuev1beta2.AdmissionCheck {
	ac := &kueuev1beta2.AdmissionCheck{ObjectMeta: metav1.ObjectMeta{Name: name}, Spec: kueuev1beta2.AdmissionCheckSpec{ControllerName: kueuev1beta2.MultiKueueControllerName}}
	if cfgName != "" {
		ac.Spec.Parameters = &kueuev1beta2.AdmissionCheckParametersReference{APIGroup: kueuev1beta2.GroupVersion.Group, Kind: multiKueueConfigKind, Name: cfgName}
	}
	return ac
}

func mkConfig(name string, clusters ...string) *kueuev1beta2.MultiKueueConfig {
	return &kueuev1beta2.MultiKueueConfig{ObjectMeta: metav1.ObjectMeta{Name: name}, Spec: kueuev1beta2.MultiKueueConfigSpec{Clusters: clusters}}
}

func mkCluster(name string, active bool, labels map[string]string) *kueuev1beta2.MultiKueueCluster {
	st := metav1.ConditionFalse
	if active {
		st = metav1.ConditionTrue
	}
	return &kueuev1beta2.MultiKueueCluster{
		ObjectMeta: metav1.ObjectMeta{Name: name, Labels: labels},
		Status:     kueuev1beta2.MultiKueueClusterStatus{Conditions: []metav1.Condition{{Type: kueuev1beta2.MultiKueueClusterActive, Status: st}}},
	}
}

func TestNewReconcilerValidation(t *testing.T) {
	h := newTestHarness(t)
	valid := h.params(t)
	valid.Logger, valid.Now = nil, nil
	valid.Config.AnnotationPrefix = " " + valid.Config.AnnotationPrefix + " "
	valid.Config.DispatcherName = " " + valid.Config.DispatcherName + " "
	rec, err := NewReconciler(valid)
	if err != nil {
		t.Fatalf("NewReconciler(valid) error = %v", err)
	}
	if rec.p.Logger == nil || rec.p.Now == nil || strings.Contains(rec.p.Config.AnnotationPrefix, " ") || strings.Contains(rec.p.Config.DispatcherName, " ") {
		t.Fatalf("defaults/trim not applied: %+v", rec.p)
	}
	for _, tc := range []struct {
		name   string
		mutate func(*ReconcilerParams)
	}{
		{"invalid config", func(p *ReconcilerParams) { p.Config.OrderingMode = "bad" }},
		{"nil client", func(p *ReconcilerParams) { p.Client = nil }},
		{"nil snapshots", func(p *ReconcilerParams) { p.Snapshots = nil }},
		{"nil patcher", func(p *ReconcilerParams) { p.Patcher = nil }},
		{"nil stateStore", func(p *ReconcilerParams) { p.StateStore = nil }},
		{"nil ledger", func(p *ReconcilerParams) { p.Ledger = nil }},
		{"nil recorder", func(p *ReconcilerParams) { p.Recorder = nil }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := h.params(t)
			tc.mutate(&p)
			if _, err := NewReconciler(p); err == nil {
				t.Fatal("NewReconciler() = nil, want error")
			}
		})
	}
}

func TestSetupWithManager(t *testing.T) {
	rec := newTestHarness(t).reconciler(t)
	if err := (*Reconciler)(nil).SetupWithManager(context.Background(), newTestManager(t)); err == nil {
		t.Fatal("nil receiver: want error")
	}
	if err := rec.SetupWithManager(context.Background(), nil); err == nil {
		t.Fatal("nil manager: want error")
	}
	if err := rec.SetupWithManager(context.Background(), &reconcilerTestManager{}); err == nil {
		t.Fatal("nil cache: want error")
	}
	errMgr := newTestManager(t)
	errMgr.cache.informerErr = errors.New("rbac denied")
	if err := rec.SetupWithManager(context.Background(), errMgr); err == nil {
		t.Fatal("informer error: want error")
	}
	mgr := newTestManager(t)
	if err := rec.SetupWithManager(context.Background(), mgr); err != nil {
		t.Fatalf("SetupWithManager() error = %v", err)
	}
	if len(mgr.runnables) != 1 {
		t.Errorf("runnables = %d, want 1", len(mgr.runnables))
	}
	wantInformers := []string{"*v1beta2.AdmissionCheck", "*v1beta2.MultiKueueConfig", "*v1beta2.MultiKueueCluster"}
	if diff := cmp.Diff(wantInformers, mgr.cache.informerTypes); diff != "" {
		t.Errorf("informers mismatch (-want +got):\n%s", diff)
	}
	for i, b := range mgr.cache.blockUntilSynced {
		if b == nil || *b {
			t.Errorf("informer[%d] BlockUntilSynced = %v, want false", i, b)
		}
	}
}

func TestReconcileGuards(t *testing.T) {
	cfg := defaultTestConfig(t)
	requeue := reconcile.Result{RequeueAfter: cfg.WorkloadRetryDelay}
	fBool, now, cluster := false, metav1.Now(), "worker-1"
	otherAC := &kueuev1beta2.AdmissionCheck{ObjectMeta: metav1.ObjectMeta{Name: "other"}, Spec: kueuev1beta2.AdmissionCheckSpec{ControllerName: "example.io/other"}}

	tests := []struct {
		name        string
		noWL        bool
		mutateWL    func(*kueuev1beta2.Workload)
		extra       []client.Object
		stale       bool
		wantRes     reconcile.Result
		wantRelease bool
		wantPatch   [][]string
	}{
		{name: "not found releases ledger", noWL: true, wantRelease: true},
		{name: "deleting releases ledger", mutateWL: func(w *kueuev1beta2.Workload) { w.DeletionTimestamp, w.Finalizers = &now, []string{"x"} }, wantRelease: true},
		{name: "inactive releases ledger", mutateWL: func(w *kueuev1beta2.Workload) { w.Spec.Active = &fBool }, wantRelease: true},
		{name: "finished releases ledger", mutateWL: func(w *kueuev1beta2.Workload) {
			w.Status.Conditions = append(w.Status.Conditions, metav1.Condition{Type: kueuev1beta2.WorkloadFinished, Status: metav1.ConditionTrue})
		}, wantRelease: true},
		{name: "admitted releases ledger", mutateWL: func(w *kueuev1beta2.Workload) { w.Status.ClusterName = &cluster }, wantRelease: true},
		{name: "missing quota reserved releases ledger", mutateWL: func(w *kueuev1beta2.Workload) { w.Status.Conditions = nil }, wantRelease: true},
		{name: "evicted releases ledger", mutateWL: func(w *kueuev1beta2.Workload) {
			w.Status.Conditions = append(w.Status.Conditions, metav1.Condition{Type: kueuev1beta2.WorkloadEvicted, Status: metav1.ConditionTrue})
		}, wantRelease: true},
		{name: "existing nomination is idempotent no-op", mutateWL: func(w *kueuev1beta2.Workload) { w.Status.NominatedClusterNames = []string{"c1"} }},
		{name: "guard 4 skips ready multikueue check", mutateWL: func(w *kueuev1beta2.Workload) { w.Status.AdmissionChecks[0].State = kueuev1beta2.CheckStateReady }, extra: []client.Object{mkCheck("mk-ac", "mk-cfg")}},
		{name: "guard 4 skips missing admission check"},
		{name: "guard 4 skips pending non-multikueue check", mutateWL: func(w *kueuev1beta2.Workload) {
			w.Status.AdmissionChecks = append(w.Status.AdmissionChecks, kueuev1beta2.AdmissionCheckState{Name: "other", State: kueuev1beta2.CheckStatePending})
		}, extra: []client.Object{mkCheck("mk-ac", "mk-cfg"), otherAC}},
		{name: "guard 4 skips duplicate multikueue check", mutateWL: func(w *kueuev1beta2.Workload) {
			w.Status.AdmissionChecks = append(w.Status.AdmissionChecks, kueuev1beta2.AdmissionCheckState{Name: "mk-ac-2", State: kueuev1beta2.CheckStatePending})
		}, extra: []client.Object{mkCheck("mk-ac", "mk-cfg"), mkCheck("mk-ac-2", "mk-cfg")}},
		{name: "guard 4 proceeds when non-multikueue check ready", mutateWL: func(w *kueuev1beta2.Workload) {
			w.Status.AdmissionChecks = append(w.Status.AdmissionChecks, kueuev1beta2.AdmissionCheckState{Name: "other", State: kueuev1beta2.CheckStateReady})
		}, extra: []client.Object{mkCheck("mk-ac", "mk-cfg"), otherAC, mkConfig("mk-cfg", "c1"), mkCluster("c1", true, nil)}, wantPatch: [][]string{{"c1"}}},
		{name: "guard 6 requeues when check parameters missing", extra: []client.Object{mkCheck("mk-ac", "")}, wantRes: requeue},
		{name: "guard 6 requeues when config missing", extra: []client.Object{mkCheck("mk-ac", "missing-cfg")}, wantRes: requeue},
		{name: "guard 6 requeues when all clusters inactive cordoned or missing", extra: []client.Object{mkCheck("mk-ac", "mk-cfg"), mkConfig("mk-cfg", "inact", "cord", "miss"), mkCluster("inact", false, nil), mkCluster("cord", true, map[string]string{cfg.AnnotationPrefix + "/cordon": "true"})}, wantRes: requeue},
		{name: "stale worker cache requeues with WorkloadRetryDelay", extra: []client.Object{mkCheck("mk-ac", "mk-cfg"), mkConfig("mk-cfg", "c1"), mkCluster("c1", true, nil)}, stale: true, wantRes: requeue},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			objs := append([]client.Object(nil), tc.extra...)
			if !tc.noWL {
				w := eligibleWorkload("wl")
				if tc.mutateWL != nil {
					tc.mutateWL(w)
				}
				objs = append(objs, w)
			}
			h := newTestHarness(t, objs...)
			if tc.stale {
				h.collab.byCluster["c1"] = WorkerSnapshot{CacheStale: true}
			}
			res, err := h.reconciler(t).Reconcile(context.Background(), reconcile.Request{NamespacedName: types.NamespacedName{Namespace: "ns", Name: "wl"}})
			if err != nil {
				t.Fatalf("Reconcile() error = %v", err)
			}
			if diff := cmp.Diff(tc.wantRes, res); diff != "" {
				t.Errorf("Result mismatch (-want +got):\n%s", diff)
			}
			if got := len(h.collab.released) > 0; got != tc.wantRelease {
				t.Errorf("released = %v, want %v", got, tc.wantRelease)
			}
			if diff := cmp.Diff(tc.wantPatch, h.collab.patches); diff != "" {
				t.Errorf("patches mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

func TestReconcileSelectionPriorityAndSideEffects(t *testing.T) {
	prioKey := defaultTestConfig(t).AnnotationPrefix + "/priority"
	h := newTestHarness(t,
		eligibleWorkload("wl"), mkCheck("mk-ac", "mk-cfg"),
		mkConfig("mk-cfg", "us-west1", "us-east1", "us-east1", "asia-northeast1", "broken"),
		mkCluster("us-west1", true, map[string]string{prioKey: "2"}),
		mkCluster("us-east1", true, map[string]string{prioKey: "0"}),
		mkCluster("asia-northeast1", true, map[string]string{prioKey: "0"}),
		mkCluster("broken", true, map[string]string{prioKey: "not-a-number"}),
	)
	h.collab.snapErrs["broken"] = errors.New("worker timeout")

	res, err := h.reconciler(t).Reconcile(context.Background(), reconcile.Request{NamespacedName: types.NamespacedName{Namespace: "ns", Name: "wl"}})
	if err != nil {
		t.Fatalf("Reconcile() error = %v", err)
	}
	if diff := cmp.Diff(reconcile.Result{}, res); diff != "" {
		t.Errorf("Result mismatch (-want +got):\n%s", diff)
	}
	if diff := cmp.Diff([]string{"us-west1", "us-east1", "asia-northeast1", "broken"}, h.collab.snapCalls); diff != "" {
		t.Errorf("snapshot calls mismatch (-want +got):\n%s", diff)
	}
	if diff := cmp.Diff([]string{"cpu", "cpu", "cpu", "cpu"}, h.collab.accKeys); diff != "" {
		t.Errorf("accelerator keys mismatch (-want +got):\n%s", diff)
	}
	if diff := cmp.Diff([]string{"save", "patch"}, h.collab.trace); diff != "" {
		t.Errorf("side-effect order mismatch (-want +got):\n%s", diff)
	}
	if diff := cmp.Diff([][]string{{"asia-northeast1"}}, h.collab.patches); diff != "" {
		t.Errorf("patched clusters mismatch (-want +got):\n%s", diff)
	}
	if diff := cmp.Diff([]WorkloadState{{NominatedClusters: []string{"asia-northeast1"}, NominatedAt: h.now}}, h.collab.saved); diff != "" {
		t.Errorf("saved state mismatch (-want +got):\n%s", diff)
	}
	if diff := cmp.Diff([]string{"ns/wl->asia-northeast1"}, h.collab.reserved); diff != "" || len(h.collab.demands) != 1 || h.collab.demands[0] != nil {
		t.Errorf("ledger mismatch: reserved=%v demands=%v", h.collab.reserved, h.collab.demands)
	}
	select {
	case ev := <-h.recorder.Events:
		if !strings.Contains(ev, EventReasonClusterNominated) || !strings.Contains(ev, "asia-northeast1") {
			t.Errorf("unexpected event: %q", ev)
		}
	default:
		t.Fatal("expected ClusterNominated event")
	}
	for _, want := range []string{"workload=ns/wl", "reconcileID=", "worker snapshot failed", "invalid cluster priority label"} {
		if !strings.Contains(h.logs.String(), want) {
			t.Errorf("logs missing %q: %s", want, h.logs.String())
		}
	}

	var prioLogs bytes.Buffer
	if got := parseClusterPriority(slog.New(slog.NewTextHandler(&prioLogs, nil)), "c-neg", prioKey, map[string]string{prioKey: "-1"}); got != 0 || !strings.Contains(prioLogs.String(), "value=-1") {
		t.Errorf("parseClusterPriority(-1) = %d, logs=%s; want 0 + WARN", got, prioLogs.String())
	}
}

func TestReconcileErrors(t *testing.T) {
	for _, tc := range []struct {
		name                       string
		failKey                    types.NamespacedName
		loadErr, saveErr, patchErr bool
	}{
		{name: "workload get", failKey: types.NamespacedName{Namespace: "ns", Name: "wl"}},
		{name: "admission check get", failKey: types.NamespacedName{Name: "mk-ac"}},
		{name: "multikueue config get", failKey: types.NamespacedName{Name: "mk-cfg"}},
		{name: "multikueue cluster get", failKey: types.NamespacedName{Name: "c1"}},
		{name: "state load", loadErr: true},
		{name: "state save", saveErr: true},
		{name: "patch", patchErr: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h := newTestHarness(t, eligibleWorkload("wl"), mkCheck("mk-ac", "mk-cfg"), mkConfig("mk-cfg", "c1"), mkCluster("c1", true, nil))
			if tc.failKey.Name != "" {
				h.cl = &errClient{Client: h.cl, failKey: tc.failKey, err: errors.New("apiserver")}
			}
			if tc.loadErr {
				h.collab.loadErr = errors.New("load")
			}
			if tc.saveErr {
				h.collab.saveErr = errors.New("save")
			}
			if tc.patchErr {
				h.collab.patchErr = errors.New("patch")
			}
			if _, err := h.reconciler(t).Reconcile(context.Background(), reconcile.Request{NamespacedName: types.NamespacedName{Namespace: "ns", Name: "wl"}}); err == nil {
				t.Fatal("Reconcile() = nil, want error")
			}
			if len(h.collab.released) != 0 || len(h.collab.reserved) != 0 || len(h.collab.patches) != 0 || len(h.recorder.Events) != 0 {
				t.Errorf("unexpected side effects: released=%v reserved=%v patches=%v events=%d", h.collab.released, h.collab.reserved, h.collab.patches, len(h.recorder.Events))
			}
		})
	}
}
