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
	"cmp"
	"context"
	"errors"
	"fmt"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	msgpb "xmanager_cloud/api/protos/experiment"
	xidmsgpb "xmanager_cloud/api/protos/xid"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/validator"
	"xmanager_cloud/internal/workunit"
)

// authorizeUserOrStudyController authorizes email on experiment xid and reports whether it was
// admitted as the study controller. It returns (false, nil) when email holds role on xid in the XID
// service. Otherwise, when email is the study controller and xid is a STUDY experiment, it returns
// (true, nil). The XID service is checked first so normal callers incur zero component-catalog
// lookups. Every other caller gets denied, or the XID service error.
func (b *baseHandler) authorizeUserOrStudyController(ctx context.Context, xid int64, email string, role xidmsgpb.XidAcls_RoleType, denied error) (bool, error) {
	authorized, xidErr := b.checkUserAuthorization(ctx, validator.ConstructXIDName(xid), email, role.Enum())
	if xidErr == nil && authorized {
		return false, nil
	}
	if status.Code(xidErr) == codes.NotFound {
		return false, xidErr
	}
	isCtrl, err := workunit.IsStudyController(ctx, b.storage.Components(), email)
	if err != nil {
		logging.Error(ctx, "Failed to check study controller identity", "error", err)
		return false, fmt.Errorf("failed to check study controller identity: %w (%v)", grpcerr.ErrInternal, err)
	}
	if !isCtrl {
		return false, cmp.Or(xidErr, denied)
	}
	return true, b.requireStudyExperiment(ctx, xid)
}

// rejectUserStudyCompletion returns FAILED_PRECONDITION when experiment xid is a STUDY: only the
// study controller completes a study, once its trial budget is used.
func (b *baseHandler) rejectUserStudyCompletion(ctx context.Context, xid int64) error {
	expType, err := b.fetchExperimentType(ctx, xid)
	if err != nil {
		return err
	}
	if expType != msgpb.Experiment_STUDY {
		return nil
	}
	logging.Warn(ctx, "Rejected user completion of a STUDY experiment")
	return fmt.Errorf("a STUDY experiment is completed by the study controller, not by users: %w", grpcerr.ErrFailedPrecondition)
}

// requireStudyExperiment returns nil when experiment xid is a STUDY, and PermissionDenied for other
// experiment types, because the study controller may only act on studies.
func (b *baseHandler) requireStudyExperiment(ctx context.Context, xid int64) error {
	expType, err := b.fetchExperimentType(ctx, xid)
	if err != nil {
		return err
	}
	if expType != msgpb.Experiment_STUDY {
		logging.Warn(ctx, "Study controller denied access to non-STUDY experiment", "experiment_type", expType)
		return fmt.Errorf("study controller is only authorized on STUDY experiments: %w", grpcerr.ErrPermissionDenied)
	}
	return nil
}

// fetchExperimentType reads the type of experiment xid from storage, mapping a missing experiment
// to NOT_FOUND and other storage errors to INTERNAL.
func (b *baseHandler) fetchExperimentType(ctx context.Context, xid int64) (msgpb.Experiment_ExperimentType, error) {
	exp, err := b.storage.FetchExperiment(ctx, xid)
	if status.Code(err) == codes.NotFound || errors.Is(err, grpcerr.ErrNotFound) {
		return 0, fmt.Errorf("experiment %d not found: %w (%v)", xid, grpcerr.ErrNotFound, err)
	}
	if err != nil {
		return 0, fmt.Errorf("failed to fetch experiment %d: %w (%v)", xid, grpcerr.ErrInternal, err)
	}
	return exp.GetExperimentType(), nil
}
