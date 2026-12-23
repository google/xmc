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

package server

import (
	"context"
	"errors"
	"fmt"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	msgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/experiment"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/validator"
	"xmanager_cloud/internal/workunit"
)

// CompleteStudyFinalization clears study_finalization_pending for a STUDY experiment on behalf of
// the study controller after all trials have finished (INACTIVE) and launch has COMPLETED.
func (h *ExperimentHandler) CompleteStudyFinalization(ctx context.Context, req *msgpb.CompleteStudyFinalizationRequest) (*msgpb.Experiment, error) {
	ctx = logging.InjectOperation(ctx, "")
	logging.Info(ctx, "Complete study finalization", "request", req)

	email, _, err := h.auth.AuthenticateUserFromContext(ctx)
	if err != nil {
		return nil, err
	}

	name := req.GetName()
	xid, err := validator.ValidateExperimentName(name)
	if err != nil {
		logging.Warn(ctx, "CompleteStudyFinalization validation failed", "name", name, "error", err)
		return nil, fmt.Errorf("CompleteStudyFinalization validation failed: %w (%v)", grpcerr.ErrInvalidArgument, err)
	}
	ctx = logging.WithExperimentName(ctx, name)

	if err := workunit.AuthorizeStudyController(ctx, h.storage.Components(), email); err != nil {
		logging.Warn(ctx, "CompleteStudyFinalization authorization failed", "user", email, "error", err)
		return nil, mapCompleteStudyFinalizationAuthError(err)
	}

	exp, err := experiment.CompleteStudyFinalization(ctx, h.storage, xid)
	if err != nil {
		return nil, mapCompleteStudyFinalizationError(ctx, name, err)
	}
	exp.Acls = nil

	logging.Info(ctx, "Completed study finalization", "experiment", exp)
	return exp, nil
}

func mapCompleteStudyFinalizationAuthError(err error) error {
	if errors.Is(err, workunit.ErrNotStudyController) {
		return fmt.Errorf("only the study controller may call CompleteStudyFinalization: %w", grpcerr.ErrPermissionDenied)
	}
	return fmt.Errorf("failed to authorize study controller: %w (%v)", grpcerr.ErrInternal, err)
}

func mapCompleteStudyFinalizationError(ctx context.Context, name string, err error) error {
	if status.Code(err) == codes.NotFound {
		logging.Warn(ctx, "Experiment not found in storage")
		return fmt.Errorf("experiment with ID %s not found: %w (%v)", name, grpcerr.ErrNotFound, err)
	}
	if errors.Is(err, experiment.ErrCompleteFinalizationNonStudy) {
		logging.Warn(ctx, "CompleteStudyFinalization denied on non-STUDY experiment", "error", err)
		return fmt.Errorf("CompleteStudyFinalization denied for %s: %w", name, err)
	}
	if errors.Is(err, experiment.ErrCompleteFinalizationPrecondition) {
		logging.Warn(ctx, "CompleteStudyFinalization precondition failed", "error", err)
		return fmt.Errorf("cannot complete study finalization for %s: %w", name, err)
	}
	logging.Error(ctx, "Failed to complete study finalization in storage", "error", err)
	return fmt.Errorf("failed to complete study finalization for %s in storage: %w (%v)", name, grpcerr.ErrInternal, err)
}
