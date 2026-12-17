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

package store

import (
	"testing"
	"time"

	"github.com/google/go-cmp/cmp"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/testing/protocmp"
	"google.golang.org/protobuf/types/known/timestamppb"

	componentspb "xmanager_cloud/api/protos/components/v1alpha1"
)

func TestToProtoComponent(t *testing.T) {
	now := time.Date(2026, 8, 21, 12, 0, 0, 0, time.UTC)
	deleteTime := now.Add(1 * time.Hour)
	observedGen := int64(3)

	tests := []struct {
		name   string
		record *ComponentRecord
		want   *componentspb.Component
	}{
		{
			name:   "NilRecord",
			record: nil,
			want:   nil,
		},
		{
			name: "FullyPopulatedRecordWithExistingStatus",
			record: &ComponentRecord{
				ComponentID: 10,
				Name:        "comp-a",
				Spec: &componentspb.ComponentSpec{
					Type:    componentspb.ComponentType_COMPONENT_TYPE_CUSTOM_1P_COMPONENT,
					Version: "v1.2.3",
				},
				Status: &componentspb.ComponentAccessStatus{
					State:              componentspb.ComponentState_COMPONENT_STATE_ENABLED,
					ObservedGeneration: 3,
					HealthMessage:      "Healthy",
					Ready:              true,
				},
				State:              componentspb.ComponentState_COMPONENT_STATE_ENABLED,
				Generation:         3,
				ObservedGeneration: &observedGen,
				CreateTime:         now,
				UpdateTime:         now,
				DeleteTime:         &deleteTime,
				Labels:             map[string]string{"env": "prod"},
				Etag:               "etag-123",
			},
			want: &componentspb.Component{
				Name:        "components/comp-a",
				ComponentId: 10,
				Spec: &componentspb.ComponentSpec{
					Type:    componentspb.ComponentType_COMPONENT_TYPE_CUSTOM_1P_COMPONENT,
					Version: "v1.2.3",
				},
				Status: &componentspb.ComponentAccessStatus{
					State:              componentspb.ComponentState_COMPONENT_STATE_ENABLED,
					ObservedGeneration: 3,
					HealthMessage:      "Healthy",
					Ready:              true,
				},
				CreateTime: timestamppb.New(now),
				UpdateTime: timestamppb.New(now),
				DeleteTime: timestamppb.New(deleteTime),
				Labels:     map[string]string{"env": "prod"},
				Etag:       "etag-123",
			},
		},
		{
			name: "StatusNilWithTopLevelStateAndObservedGen",
			record: &ComponentRecord{
				Name:               "comp-b",
				State:              componentspb.ComponentState_COMPONENT_STATE_PENDING_RECONCILIATION,
				Generation:         1,
				ObservedGeneration: &observedGen,
				CreateTime:         now,
				UpdateTime:         now,
			},
			want: &componentspb.Component{
				Name: "components/comp-b",
				Status: &componentspb.ComponentAccessStatus{
					State:              componentspb.ComponentState_COMPONENT_STATE_PENDING_RECONCILIATION,
					ObservedGeneration: 3,
				},
				CreateTime: timestamppb.New(now),
				UpdateTime: timestamppb.New(now),
			},
		},
		{
			name: "StatusNilWithOnlyTopLevelState",
			record: &ComponentRecord{
				Name:  "comp-c",
				State: componentspb.ComponentState_COMPONENT_STATE_DISABLING,
			},
			want: &componentspb.Component{
				Name: "components/comp-c",
				Status: &componentspb.ComponentAccessStatus{
					State: componentspb.ComponentState_COMPONENT_STATE_DISABLING,
				},
			},
		},
		{
			name: "StatusNilAndStateUnspecifiedAndObservedGenNil",
			record: &ComponentRecord{
				Name:  "comp-d",
				State: componentspb.ComponentState_COMPONENT_STATE_UNSPECIFIED,
			},
			want: &componentspb.Component{
				Name:   "components/comp-d",
				Status: nil,
			},
		},
		{
			name: "StatusPopulatedWithUnspecifiedStateAndZeroObservedGenMergedFromRecord",
			record: &ComponentRecord{
				Name: "comp-e",
				Status: &componentspb.ComponentAccessStatus{
					HealthMessage: "Reconciling",
				},
				State:              componentspb.ComponentState_COMPONENT_STATE_ENABLED,
				ObservedGeneration: &observedGen,
			},
			want: &componentspb.Component{
				Name: "components/comp-e",
				Status: &componentspb.ComponentAccessStatus{
					State:              componentspb.ComponentState_COMPONENT_STATE_ENABLED,
					ObservedGeneration: 3,
					HealthMessage:      "Reconciling",
				},
			},
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got := ToProtoComponent(tc.record)
			if diff := cmp.Diff(tc.want, got, protocmp.Transform()); diff != "" {
				t.Errorf("ToProtoComponent() mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

func TestToProtoComponent_Immutability(t *testing.T) {
	spec := &componentspb.ComponentSpec{
		Version: "v1.0.0",
	}
	status := &componentspb.ComponentAccessStatus{
		HealthMessage: "OK",
	}
	labels := map[string]string{"k": "v"}
	rec := &ComponentRecord{
		Name:   "comp-immutability",
		Spec:   spec,
		Status: status,
		Labels: labels,
	}

	protoComp := ToProtoComponent(rec)
	if protoComp == nil {
		t.Fatal("ToProtoComponent returned nil")
	}

	// Mutate proto copy
	protoComp.GetSpec().Version = "v2.0.0"
	protoComp.GetStatus().HealthMessage = "MUTATED"
	protoComp.GetLabels()["k"] = "mutated"

	// Assert original record was unmodified
	if rec.Spec.GetVersion() != "v1.0.0" {
		t.Errorf("Original spec modified: got %q, want 'v1.0.0'", rec.Spec.GetVersion())
	}
	if rec.Status.GetHealthMessage() != "OK" {
		t.Errorf("Original status modified: got %q, want 'OK'", rec.Status.GetHealthMessage())
	}
	if rec.Labels["k"] != "v" {
		t.Errorf("Original labels modified: got %q, want 'v'", rec.Labels["k"])
	}
}

func TestApplyObservation_ReadyResolution(t *testing.T) {
	obsGen1 := int64(1)
	enabledRecord := func(ready bool) *ComponentRecord {
		return &ComponentRecord{
			Name:               "comp",
			State:              componentspb.ComponentState_COMPONENT_STATE_ENABLED,
			ObservedGeneration: &obsGen1,
			Status: &componentspb.ComponentAccessStatus{
				ObservedGeneration: 1,
				State:              componentspb.ComponentState_COMPONENT_STATE_ENABLED,
				HealthMessage:      "Ready=True",
				Ready:              ready,
			},
		}
	}
	wantObs := func(gen int64, st componentspb.ComponentState, msg string, ready bool) *componentspb.ComponentAccessStatus {
		return &componentspb.ComponentAccessStatus{ObservedGeneration: gen, State: st, HealthMessage: msg, Ready: ready}
	}
	const (
		enabled = componentspb.ComponentState_COMPONENT_STATE_ENABLED
		pending = componentspb.ComponentState_COMPONENT_STATE_PENDING_RECONCILIATION
		unspec  = componentspb.ComponentState_COMPONENT_STATE_UNSPECIFIED
	)

	tests := []struct {
		name        string
		rec         *ComponentRecord
		observedGen int64
		access      *componentspb.ComponentAccessStatus
		state       componentspb.ComponentState
		statusMsg   string
		ready       *bool
		wantChanged bool
		wantStatus  *componentspb.ComponentAccessStatus
	}{
		{
			name: "explicit ready true marks enabled component ready",
			rec:  &ComponentRecord{Name: "clickhouse", State: pending}, observedGen: 1, state: enabled, statusMsg: "Ready=True", ready: proto.Bool(true),
			wantChanged: true, wantStatus: wantObs(1, enabled, "Ready=True", true),
		},
		{
			name: "explicit ready true heals existing unready enabled record",
			rec:  enabledRecord(false), observedGen: 1, state: enabled, statusMsg: "Ready=True", ready: proto.Bool(true),
			wantChanged: true, wantStatus: wantObs(1, enabled, "Ready=True", true),
		},
		{
			name: "explicit ready false clears stale ready even with Ready=True message",
			rec:  enabledRecord(true), observedGen: 1, state: enabled, statusMsg: "Ready=True", ready: proto.Bool(false),
			wantChanged: true, wantStatus: wantObs(1, enabled, "Ready=True", false),
		},
		{
			name: "identical ready heartbeat reports unchanged",
			rec:  enabledRecord(true), observedGen: 1, state: enabled, statusMsg: "Ready=True", ready: proto.Bool(true),
			wantChanged: false, wantStatus: wantObs(1, enabled, "Ready=True", true),
		},
		{
			name: "omitted ready with nil access clears stale ready even with Ready=True message",
			rec:  enabledRecord(true), observedGen: 1, state: enabled, statusMsg: "Ready=True",
			wantChanged: true, wantStatus: wantObs(1, enabled, "Ready=True", false),
		},
		{
			name: "omitted ready with nil access resolves to false",
			rec:  &ComponentRecord{Name: "gw", State: enabled}, observedGen: 1, state: enabled, statusMsg: "Ready=True",
			wantChanged: true, wantStatus: wantObs(1, enabled, "Ready=True", false),
		},
		{
			name: "access status preserves coordinates and ready when explicit ready omitted",
			rec:  &ComponentRecord{Name: "direct", State: pending}, observedGen: 2, state: enabled, statusMsg: "Healthy",
			access:      &componentspb.ComponentAccessStatus{Ready: true, Coordinates: &componentspb.ResolvedComponentCoordinates{ServiceName: "svc", Port: 8080}},
			wantChanged: true,
			wantStatus: &componentspb.ComponentAccessStatus{
				ObservedGeneration: 2, State: enabled, HealthMessage: "Healthy", Ready: true,
				Coordinates: &componentspb.ResolvedComponentCoordinates{ServiceName: "svc", Port: 8080},
			},
		},
		{
			name: "explicit ready true overrides access.Ready false",
			rec:  &ComponentRecord{Name: "override-t", State: pending}, observedGen: 1, state: enabled, statusMsg: "OK",
			access: &componentspb.ComponentAccessStatus{Ready: false}, ready: proto.Bool(true),
			wantChanged: true, wantStatus: wantObs(1, enabled, "OK", true),
		},
		{
			name: "explicit ready false overrides access.Ready true",
			rec:  &ComponentRecord{Name: "override-f", State: pending}, observedGen: 1, state: enabled, statusMsg: "OK",
			access: &componentspb.ComponentAccessStatus{Ready: true}, ready: proto.Bool(false),
			wantChanged: true, wantStatus: wantObs(1, enabled, "OK", false),
		},
		{
			name: "non-enabled state clears access.Ready true",
			rec:  &ComponentRecord{Name: "pending-access", State: enabled}, observedGen: 2, state: pending, statusMsg: "Reconciling",
			access:      &componentspb.ComponentAccessStatus{Ready: true},
			wantChanged: true, wantStatus: wantObs(2, pending, "Reconciling", false),
		},
		{
			name: "non-enabled state clears ready even when explicit ready is true",
			rec:  enabledRecord(true), observedGen: 2, state: pending, statusMsg: "Ready=True", ready: proto.Bool(true),
			wantChanged: true, wantStatus: wantObs(2, pending, "Ready=True", false),
		},
		{
			name: "unspecified state preserves ENABLED and honors explicit ready true",
			rec:  enabledRecord(false), observedGen: 1, state: unspec, ready: proto.Bool(true),
			wantChanged: true, wantStatus: wantObs(1, enabled, "Ready=True", true),
		},
		{
			name: "unspecified state preserves ENABLED and clears ready when omitted",
			rec:  enabledRecord(true), observedGen: 1, state: unspec,
			wantChanged: true, wantStatus: wantObs(1, enabled, "Ready=True", false),
		},
		{
			name: "unspecified state preserves non-ENABLED and forces ready false",
			rec:  &ComponentRecord{Name: "still-pending", State: pending}, observedGen: 1, state: unspec, statusMsg: "Ready=True", ready: proto.Bool(true),
			wantChanged: true, wantStatus: wantObs(1, unspec, "Ready=True", false),
		},
		{
			name: "all-zero observation keeps nil status",
			rec:  &ComponentRecord{Name: "empty", State: unspec}, observedGen: 0, state: unspec,
			wantChanged: true, wantStatus: nil,
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if got := ApplyObservation(tc.rec, tc.observedGen, tc.access, tc.state, tc.statusMsg, tc.ready); got != tc.wantChanged {
				t.Errorf("ApplyObservation() changed = %v, want %v", got, tc.wantChanged)
			}
			if diff := cmp.Diff(tc.wantStatus, tc.rec.Status, protocmp.Transform()); diff != "" {
				t.Errorf("rec.Status mismatch (-want +got):\n%s", diff)
			}
		})
	}
}
