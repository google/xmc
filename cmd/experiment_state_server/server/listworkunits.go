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
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	apipb "xmanager_cloud/api/protos/experiment"
	xidmsgpb "xmanager_cloud/api/protos/xid"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/validator"
	"xmanager_cloud/internal/workunit"
)

const (
	// defaultWorkUnitPageSize is the number of results returned if the client
	// does not specify a page_size.
	defaultWorkUnitPageSize = 10
	workUnitSearchStaleness = 15 * time.Second
)

func (h *WorkUnitHandler) ListWorkUnits(ctx context.Context, req *apipb.ListWorkUnitsRequest) (*apipb.ListWorkUnitsResponse, error) {
	ctx = logging.InjectOperation(ctx, "")
	logging.Info(ctx, "Fetch work units", "request", req)
	resp, err := h.listWorkUnitsWithStaleness(ctx, req, 0*time.Second, true)
	logging.Info(ctx, "Fetched work units", "response", resp)
	return resp, err
}

func (h *WorkUnitHandler) SearchWorkUnits(ctx context.Context, req *apipb.ListWorkUnitsRequest) (*apipb.ListWorkUnitsResponse, error) {
	ctx = logging.InjectOperation(ctx, "")
	logging.Info(ctx, "Search work units", "request", req)
	resp, err := h.listWorkUnitsWithStaleness(ctx, req, workUnitSearchStaleness, false)
	logging.Info(ctx, "Searched work units", "response", resp)
	return resp, err
}

func (h *WorkUnitHandler) listWorkUnitsWithStaleness(ctx context.Context, req *apipb.ListWorkUnitsRequest, staleness time.Duration, allowStudyController bool) (*apipb.ListWorkUnitsResponse, error) {
	// 1. Authenticate the user.
	email, _, err := h.auth.AuthenticateUserFromContext(ctx)
	if err != nil {
		return nil, err
	}

	// 2. Validate the request payload.
	if req.GetPageSize() == 0 {
		logging.Warn(ctx, "Page size not specified, using default", "page_size", defaultWorkUnitPageSize)
		req.PageSize = defaultWorkUnitPageSize
	}
	if err := validator.ValidateAIPCompliantList(req.GetPageSize(), req.GetFilter(), req.GetOrderBy(), req.GetPageToken()); err != nil {
		logging.Warn(ctx, "Invalid ListWorkUnitsRequest", "error", err)
		return nil, fmt.Errorf("invalid ListWorkUnitsRequest: %w", grpcerr.ErrInvalidArgument)
	}

	// 2.1. Get the XID from the request.
	xid, err := validator.ValidateExperimentName(req.GetParent())
	if err != nil {
		logging.Warn(ctx, "Invalid parent name", "error", err)
		return nil, fmt.Errorf("invalid parent name: %w", grpcerr.ErrInvalidArgument)
	}
	ctx = logging.WithExperimentName(ctx, req.GetParent())

	// 3. Authorize the caller to get the work units for this experiment.
	if err := h.authorizeListWorkUnits(ctx, xid, email, allowStudyController); err != nil {
		return nil, err
	}

	// 3. Get the list of WorkUnits from the storage layer.
	workUnits, nextPageToken, err := h.storage.ListWorkUnits(ctx, req.GetParent(), req.GetPageSize(), req.GetPageToken(), req.GetFilter(), req.GetOrderBy(), staleness)
	if err != nil {
		statusErr, ok := status.FromError(err)
		if !ok {
			logging.Error(ctx, "Storage layer returned a non-gRPC error for listing WorkUnits", "error", err)
			return nil, fmt.Errorf("an internal error occurred while retrieving the WorkUnits: %w", grpcerr.ErrInternal)
		}

		if statusErr.Code() == codes.InvalidArgument {
			logging.Error(ctx, "Storage layer returned an invalid argument error for listing WorkUnits", "error", err)
			return nil, fmt.Errorf("invalid ListWorkUnitsRequest %v: %w", err, grpcerr.ErrInvalidArgument)
		}

		logging.Error(ctx, "Storage layer returned a gRPC error for listing WorkUnits", "error", err)
		return nil, fmt.Errorf("an internal error occurred while retrieving the WorkUnits: %w", grpcerr.ErrInternal)
	}

	// 4. Return the successful response.
	return &apipb.ListWorkUnitsResponse{
		WorkUnits:     workUnits,
		NextPageToken: nextPageToken,
	}, nil
}

func (h *WorkUnitHandler) authorizeListWorkUnits(ctx context.Context, xid int64, email string, allowStudyController bool) error {
	authorized, err := h.checkUserAuthorization(ctx, validator.ConstructXIDName(xid), email, xidmsgpb.XidAcls_READER.Enum())
	if err == nil && authorized {
		return nil
	}
	if !allowStudyController || status.Code(err) == codes.NotFound || errors.Is(err, grpcerr.ErrNotFound) {
		if err != nil {
			return err
		}
		logging.Warn(ctx, "User not authorized to list work units", "user", email, "xid", xid)
		return fmt.Errorf("user %s is not authorized to list work units for XID %d: %w", email, xid, grpcerr.ErrPermissionDenied)
	}

	isCtrl, ctrlErr := workunit.IsStudyController(ctx, h.storage.Components(), email)
	if ctrlErr != nil {
		logging.Error(ctx, "Failed to check study controller identity", "error", ctrlErr)
		return fmt.Errorf("failed to check study controller identity: %w (%v)", grpcerr.ErrInternal, ctrlErr)
	}
	if !isCtrl {
		if err != nil {
			return err
		}
		logging.Warn(ctx, "User not authorized to list work units", "user", email, "xid", xid)
		return fmt.Errorf("user %s is not authorized to list work units for XID %d: %w", email, xid, grpcerr.ErrPermissionDenied)
	}

	return h.authorizeStudyControllerListWorkUnits(ctx, xid)
}

func (h *WorkUnitHandler) authorizeStudyControllerListWorkUnits(ctx context.Context, xid int64) error {
	exp, err := h.storage.FetchExperiment(ctx, xid)
	if status.Code(err) == codes.NotFound || errors.Is(err, grpcerr.ErrNotFound) || (err == nil && exp == nil) {
		logging.Warn(ctx, "Experiment not found in storage", "xid", xid)
		return fmt.Errorf("experiment %d not found: %w", xid, grpcerr.ErrNotFound)
	}
	if err != nil {
		logging.Error(ctx, "Failed to retrieve experiment from storage", "xid", xid, "error", err)
		return fmt.Errorf("failed to retrieve experiment %d from storage: %w (%v)", xid, grpcerr.ErrInternal, err)
	}
	if exp.GetExperimentType() != apipb.Experiment_STUDY {
		logging.Warn(ctx, "Study controller denied access to list work units of non-STUDY experiment", "experiment_type", exp.GetExperimentType())
		return fmt.Errorf("study controller is only authorized to list work units of STUDY experiments: %w", grpcerr.ErrPermissionDenied)
	}
	return nil
}
