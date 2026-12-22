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
	"cmp"
	"context"
	"errors"
	"fmt"
	"time"

	"cloud.google.com/go/longrunning/autogen/longrunningpb"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"
	spb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/pkg/study"
	"xmanager_cloud/pkg/study/vizierpb"
)

const (
	vizierOwnerParent         = "owners/xmc"
	defaultSuggestPollInitial = 50 * time.Millisecond
	defaultSuggestPollMax     = 2 * time.Second
)

// Engine implements study.StudyEngine against an OSS or BYO Vizier gRPC server.
type Engine struct {
	client             vizierpb.VizierServiceClient
	suggestPollInitial time.Duration
	suggestPollMax     time.Duration
}

var _ study.StudyEngine = (*Engine)(nil)

// NewEngine constructs a Vizier StudyEngine backed by c.
func NewEngine(c *Client) (*Engine, error) {
	if c == nil || c.conn == nil {
		return nil, errors.New("vizier client is not initialized")
	}
	return &Engine{
		client:             vizierpb.NewVizierServiceClient(c.conn),
		suggestPollInitial: defaultSuggestPollInitial,
		suggestPollMax:     defaultSuggestPollMax,
	}, nil
}

// CreateStudy idempotently registers the study for xid in Vizier under owners/xmc/studies/study-<xid>.
// It calls CreateStudy directly with an empty Study.Name because OSS Vizier 0.1.24 treats name as
// OUTPUT_ONLY, raises codes.Unknown on GetStudy for missing studies, and deduplicates CreateStudy
// by display_name. If a BYO Vizier server returns AlreadyExists, it falls back to GetStudy.
func (e *Engine) CreateStudy(ctx context.Context, xid int64, cfg *spb.StudyConfig) (string, error) {
	if e == nil || e.client == nil {
		return "", errors.New("vizier engine is not initialized")
	}
	if xid <= 0 {
		return "", fmt.Errorf("%w: xid must be positive", study.ErrInvalidStudyConfig)
	}
	spec, err := ToStudySpec(cfg)
	if err != nil {
		return "", err
	}
	displayName := fmt.Sprintf("study-%d", xid)
	studyName := fmt.Sprintf("%s/studies/%s", vizierOwnerParent, displayName)
	created, err := e.client.CreateStudy(ctx, &vizierpb.CreateStudyRequest{
		Parent: vizierOwnerParent,
		Study:  &vizierpb.Study{DisplayName: displayName, StudySpec: spec},
	}, grpc.WaitForReady(true))
	if err == nil {
		return cmp.Or(created.GetName(), studyName), nil
	}
	if status.Code(err) == codes.AlreadyExists {
		got, getErr := e.client.GetStudy(ctx, &vizierpb.GetStudyRequest{Name: studyName}, grpc.WaitForReady(true))
		if getErr != nil {
			return "", fmt.Errorf("vizier get existing study (code=%s): %w", status.Code(getErr), getErr)
		}
		return cmp.Or(got.GetName(), studyName), nil
	}
	if status.Code(err) == codes.InvalidArgument {
		return "", fmt.Errorf("%w: vizier rejected study spec", study.ErrInvalidStudyConfig)
	}
	return "", fmt.Errorf("vizier create study (code=%s): %w", status.Code(err), err)
}

// SuggestTrials requests up to count trial suggestions for studyName, polling the Vizier LRO
// until completion using bounded exponential backoff.
func (e *Engine) SuggestTrials(ctx context.Context, studyName string, count int32, clientID string) ([]study.TrialSuggestion, error) {
	if e == nil || e.client == nil {
		return nil, errors.New("vizier engine is not initialized")
	}
	if studyName == "" {
		return nil, errors.New("vizier study name must not be empty")
	}
	if count <= 0 {
		return nil, errors.New("vizier suggestion count must be positive")
	}
	if clientID == "" {
		return nil, errors.New("vizier client id must not be empty")
	}
	op, err := e.client.SuggestTrials(ctx, &vizierpb.SuggestTrialsRequest{
		Parent:          studyName,
		SuggestionCount: count,
		ClientId:        clientID,
	}, grpc.WaitForReady(true))
	if err != nil {
		return nil, fmt.Errorf("vizier suggest trials (code=%s): %w", status.Code(err), err)
	}
	op, err = e.pollSuggestOperation(ctx, op)
	if err != nil {
		return nil, err
	}
	return decodeSuggestOperation(op)
}

func (e *Engine) pollSuggestOperation(ctx context.Context, op *longrunningpb.Operation) (*longrunningpb.Operation, error) {
	delay, maxDelay := e.pollBounds()
	for !op.GetDone() {
		opName := op.GetName()
		if opName == "" {
			return nil, errors.New("vizier suggest trials returned incomplete operation without name")
		}
		if err := waitPollDelay(ctx, delay); err != nil {
			return nil, err
		}
		delay = min(delay*2, maxDelay)
		var err error
		op, err = e.client.GetOperation(ctx, &longrunningpb.GetOperationRequest{Name: opName}, grpc.WaitForReady(true))
		if err != nil {
			return nil, fmt.Errorf("vizier get suggest operation %s (code=%s): %w", opName, status.Code(err), err)
		}
	}
	return op, nil
}

func (e *Engine) pollBounds() (time.Duration, time.Duration) {
	initial := cmp.Or(e.suggestPollInitial, defaultSuggestPollInitial)
	maxDelay := cmp.Or(e.suggestPollMax, defaultSuggestPollMax)
	if maxDelay < initial {
		maxDelay = initial
	}
	return initial, maxDelay
}

func waitPollDelay(ctx context.Context, delay time.Duration) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	timer := time.NewTimer(delay)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-timer.C:
		return ctx.Err()
	}
}

func decodeSuggestOperation(op *longrunningpb.Operation) ([]study.TrialSuggestion, error) {
	if opErr := op.GetError(); opErr != nil {
		code := codes.Code(opErr.GetCode())
		if code == codes.OK {
			code = codes.Internal
		}
		return nil, status.Errorf(code, "vizier suggest trials operation %s failed: %s", op.GetName(), opErr.GetMessage())
	}
	rawResp := op.GetResponse()
	if rawResp == nil {
		return nil, fmt.Errorf("vizier suggest trials operation %s returned nil response", op.GetName())
	}
	var resp vizierpb.SuggestTrialsResponse
	if rawResp.GetTypeUrl() == "" {
		// OSS Vizier 0.1.24 sets response.value directly without Any.Pack(), leaving type_url empty.
		if err := proto.Unmarshal(rawResp.GetValue(), &resp); err != nil {
			return nil, fmt.Errorf("unmarshal raw vizier suggest trials response: %w", err)
		}
	} else if err := rawResp.UnmarshalTo(&resp); err != nil {
		return nil, fmt.Errorf("unpack vizier suggest trials response: %w", err)
	}
	return ToTrialSuggestions(resp.GetTrials())
}
