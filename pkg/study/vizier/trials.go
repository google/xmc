// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//	http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package vizier

import (
	"context"
	"errors"
	"fmt"

	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"
	structpb "google.golang.org/protobuf/types/known/structpb"
	"xmanager_cloud/pkg/study"
	"xmanager_cloud/pkg/study/vizierpb"
)

// studyResourceName returns the Vizier study resource name of the study for xid.
func studyResourceName(xid int64) string {
	return fmt.Sprintf("%s/studies/study-%d", vizierOwnerParent, xid)
}

// ListTrials returns every trial of the study for xid, following all pages.
func (e *Engine) ListTrials(ctx context.Context, xid int64) ([]study.Trial, error) {
	if e == nil || e.client == nil {
		return nil, errors.New("vizier engine is not initialized")
	}
	var trials []study.Trial
	req := &vizierpb.ListTrialsRequest{Parent: studyResourceName(xid)}
	for {
		resp, err := e.client.ListTrials(ctx, req, grpc.WaitForReady(true))
		if err != nil {
			return nil, fmt.Errorf("vizier list trials (code=%s): %w", status.Code(err), err)
		}
		trials = append(trials, fromVizierTrials(resp.GetTrials())...)
		if resp.GetNextPageToken() == "" {
			return trials, nil
		}
		req.PageToken = resp.GetNextPageToken()
	}
}

// SuggestTrials asks Vizier for count trials for clientID. OSS Vizier runs the suggestion
// synchronously and returns a done operation whose response holds the serialized
// SuggestTrialsResponse without a type URL, so the bytes are decoded directly and the operation
// is never polled.
func (e *Engine) SuggestTrials(ctx context.Context, xid int64, count int, clientID string) ([]study.Trial, error) {
	if e == nil || e.client == nil {
		return nil, errors.New("vizier engine is not initialized")
	}
	if count <= 0 {
		return nil, nil
	}
	op, err := e.client.SuggestTrials(ctx, &vizierpb.SuggestTrialsRequest{
		Parent:          studyResourceName(xid),
		SuggestionCount: int32(count),
		ClientId:        clientID,
	}, grpc.WaitForReady(true))
	if err != nil {
		return nil, fmt.Errorf("vizier suggest trials (code=%s): %w", status.Code(err), err)
	}
	if opErr := op.GetError(); opErr != nil {
		return nil, fmt.Errorf("vizier suggest trials operation failed (code=%d): %s", opErr.GetCode(), opErr.GetMessage())
	}
	if !op.GetDone() {
		return nil, fmt.Errorf("vizier suggest trials operation %q is not done", op.GetName())
	}
	resp := &vizierpb.SuggestTrialsResponse{}
	if err := proto.Unmarshal(op.GetResponse().GetValue(), resp); err != nil {
		return nil, fmt.Errorf("decode vizier suggest trials response: %w", err)
	}
	return fromVizierTrials(resp.GetTrials()), nil
}

// CompleteTrial completes trial trialID of the study for xid with outcome: an infeasible trial with
// its reason, otherwise a final measurement of the objective metric. A trial that is already
// completed is reported as success.
func (e *Engine) CompleteTrial(ctx context.Context, xid int64, trialID string, outcome study.TrialOutcome) error {
	if e == nil || e.client == nil {
		return errors.New("vizier engine is not initialized")
	}
	req := &vizierpb.CompleteTrialRequest{Name: fmt.Sprintf("%s/trials/%s", studyResourceName(xid), trialID)}
	if outcome.Infeasible {
		req.TrialInfeasible = true
		req.InfeasibleReason = outcome.InfeasibleReason
	} else {
		req.FinalMeasurement = &vizierpb.Measurement{
			Metrics: []*vizierpb.Measurement_Metric{{MetricId: outcome.ObjectiveMetricID, Value: outcome.ObjectiveValue}},
		}
	}
	_, err := e.client.CompleteTrial(ctx, req, grpc.WaitForReady(true))
	switch status.Code(err) {
	case codes.OK, codes.FailedPrecondition, codes.AlreadyExists:
		return nil
	default:
		return fmt.Errorf("vizier complete trial %s (code=%s): %w", trialID, status.Code(err), err)
	}
}

// CompleteStudy sets the Vizier study for xid to COMPLETED, after which it is immutable. Setting it
// again is harmless.
func (e *Engine) CompleteStudy(ctx context.Context, xid int64) error {
	if e == nil || e.client == nil {
		return errors.New("vizier engine is not initialized")
	}
	_, err := e.client.SetStudyState(ctx, &vizierpb.SetStudyStateRequest{
		Parent: studyResourceName(xid),
		State:  vizierpb.Study_COMPLETED,
	}, grpc.WaitForReady(true))
	if err != nil {
		return fmt.Errorf("vizier set study state COMPLETED (code=%s): %w", status.Code(err), err)
	}
	return nil
}

// IsStudyCompleted reports whether the Vizier study for xid is COMPLETED. A completed study is
// immutable, so SuggestTrials would fail on it.
func (e *Engine) IsStudyCompleted(ctx context.Context, xid int64) (bool, error) {
	if e == nil || e.client == nil {
		return false, errors.New("vizier engine is not initialized")
	}
	s, err := e.client.GetStudy(ctx, &vizierpb.GetStudyRequest{Name: studyResourceName(xid)}, grpc.WaitForReady(true))
	if err != nil {
		return false, fmt.Errorf("vizier get study (code=%s): %w", status.Code(err), err)
	}
	return s.GetState() == vizierpb.Study_COMPLETED, nil
}

// fromVizierTrials converts Vizier trials to engine trials.
func fromVizierTrials(trials []*vizierpb.Trial) []study.Trial {
	out := make([]study.Trial, 0, len(trials))
	for _, t := range trials {
		out = append(out, fromVizierTrial(t))
	}
	return out
}

// fromVizierTrial converts a Vizier trial. Its parameter values are google.protobuf.Value numbers
// or strings, the same representation as work unit parameters.
func fromVizierTrial(t *vizierpb.Trial) study.Trial {
	params := &structpb.Struct{Fields: make(map[string]*structpb.Value, len(t.GetParameters()))}
	for _, p := range t.GetParameters() {
		params.Fields[p.GetParameterId()] = proto.Clone(p.GetValue()).(*structpb.Value)
	}
	state := t.GetState()
	return study.Trial{
		ID:         t.GetId(),
		Parameters: params,
		Completed:  state == vizierpb.Trial_SUCCEEDED || state == vizierpb.Trial_INFEASIBLE,
		Active:     state == vizierpb.Trial_ACTIVE,
	}
}
