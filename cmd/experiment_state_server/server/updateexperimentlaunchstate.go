// Copyright 2025 Google LLC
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
	xidmsgpb "xmanager_cloud/api/protos/xid"
	"xmanager_cloud/internal/experiment"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/validator"
	"xmanager_cloud/internal/workunit"
)

// UpdateExperimentLaunchState updates the launch state of an experiment. This should be called by
// the client when it's done with an experiment launch.
func (h *ExperimentHandler) UpdateExperimentLaunchState(ctx context.Context, req *msgpb.UpdateExperimentLaunchStateRequest) (*msgpb.Experiment, error) {
	ctx = logging.InjectOperation(ctx, "")
	logging.Info(ctx, "Update experiment launch state", "request", req)

	// 1. Authenticate the user.
	logging.Debug(ctx, "Extracting user identity from context")
	email, _, err := h.auth.AuthenticateUserFromContext(ctx)
	if err != nil {
		return nil, err
	}

	// 2. Validate the request payload.
	name := req.GetName()
	xid, err := validator.ValidateExperimentName(name)
	if err != nil {
		logging.Warn(ctx, "UpdateExperimentLaunchState validation failed", "name", name, "error", err)
		return nil, fmt.Errorf("UpdateExperimentLaunchState validation failed: %w (%v)", grpcerr.ErrInvalidArgument, err)
	}
	ctx = logging.WithExperimentName(ctx, name)
	if req.GetLaunchState() != msgpb.ExperimentStatus_COMPLETED && req.GetLaunchState() != msgpb.ExperimentStatus_FAILED {
		logging.Warn(ctx, "Invalid launch state", "launch_state", req.GetLaunchState())
		return nil, fmt.Errorf("invalid launch state: %v, must be COMPLETED or FAILED: %w", req.GetLaunchState(), grpcerr.ErrInvalidArgument)
	}

	// 3. Check if the caller is the study controller principal before XID WRITER authorization so
	// least-privilege restrictions (COMPLETED only, STUDY experiments only) apply even if the
	// study controller also holds XID WRITER ACLs.
	isCtrl, ctrlErr := workunit.IsStudyController(ctx, h.storage.Components(), email)
	if ctrlErr != nil {
		logging.Error(ctx, "Failed to check study controller identity", "error", ctrlErr)
		return nil, fmt.Errorf("failed to check study controller identity: %w (%v)", grpcerr.ErrInternal, ctrlErr)
	}
	if isCtrl {
		return h.updateExperimentLaunchStateForStudyController(ctx, name, xid, req.GetLaunchState())
	}

	// Regular caller: authorize via XID WRITER.
	isAuthorized, err := h.checkUserAuthorization(ctx, validator.ConstructXIDName(xid), email, xidmsgpb.XidAcls_WRITER.Enum())
	if err != nil {
		return nil, err
	}
	if !isAuthorized {
		logging.Warn(ctx, "User not authorized to update experiment", "error", err)
		return nil, fmt.Errorf("user not authorized to update experiment %s: %w", name, grpcerr.ErrPermissionDenied)
	}

	// 4. Update the experiment status in the storage layer.
	logging.Debug(ctx, "Updating experiment launch state in storage")
	exp, err := experiment.UpdateExperimentLaunchState(ctx, h.storage, xid, req.GetLaunchState())
	if err != nil {
		return nil, mapUpdateExperimentLaunchStateError(ctx, name, err)
	}

	// 5. Retrieve the XID entry from the XID service. This is required to populate the ACLs in the
	// response.
	xidEntry, err := h.getXid(ctx, validator.ConstructXIDName(xid))
	if err != nil {
		if status.Code(err) == codes.PermissionDenied {
			logging.Warn(ctx, "User not authorized to update experiment launch state", "xid", xid, "error", err)
			return nil, fmt.Errorf("user not authorized to update experiment launch state for XID %d: %w (%v)", xid, grpcerr.ErrPermissionDenied, err)
		}

		logging.Error(ctx, "XID lookup failed", "error", err)
		return nil, fmt.Errorf("XID lookup failed for XID %d: %w (%v)", xid, grpcerr.ErrInternal, err)
	}

	exp.Acls = xidEntry.GetAcls()

	// 6. Return the successful response.
	logging.Info(ctx, "Updated experiment launch state", "experiment", exp)
	return exp, nil
}

func (h *ExperimentHandler) updateExperimentLaunchStateForStudyController(ctx context.Context, name string, xid int64, launchState msgpb.ExperimentStatus_LaunchState) (*msgpb.Experiment, error) {
	if launchState != msgpb.ExperimentStatus_COMPLETED {
		logging.Warn(ctx, "Study controller denied setting non-COMPLETED launch state", "launch_state", launchState)
		return nil, fmt.Errorf("study controller is only authorized to set launch state to COMPLETED: %w", grpcerr.ErrPermissionDenied)
	}
	logging.Debug(ctx, "Updating study experiment launch state in storage for study controller")
	exp, err := experiment.UpdateExperimentLaunchStateForStudyController(ctx, h.storage, xid, launchState)
	if err != nil {
		return nil, mapUpdateExperimentLaunchStateError(ctx, name, err)
	}
	exp.Acls = nil
	logging.Info(ctx, "Updated study experiment launch state for study controller", "experiment", exp)
	return exp, nil
}

func mapUpdateExperimentLaunchStateError(ctx context.Context, name string, err error) error {
	if status.Code(err) == codes.NotFound {
		logging.Warn(ctx, "Experiment not found in storage")
		return fmt.Errorf("experiment with ID %s not found: %w (%v)", name, grpcerr.ErrNotFound, err)
	}
	if errors.Is(err, experiment.ErrStudyControllerNonStudyExperiment) {
		logging.Warn(ctx, "Study controller denied launch state update on non-STUDY experiment", "error", err)
		return fmt.Errorf("study controller denied update for %s: %w", name, err)
	}
	if errors.Is(err, experiment.ErrStudyLaunchCompletionForbidden) || errors.Is(err, experiment.ErrStudyAlreadyFailed) {
		logging.Warn(ctx, "UpdateExperimentLaunchState precondition failed on study experiment", "error", err)
		return fmt.Errorf("cannot update launch state for %s: %w", name, err)
	}
	logging.Error(ctx, "Failed to update experiment launch state in storage", "error", err)
	return fmt.Errorf("failed to update experiment launch state for %s in storage: %w (%v)", name, grpcerr.ErrInternal, err)
}
