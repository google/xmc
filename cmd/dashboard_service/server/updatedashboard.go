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

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/fieldmaskpb"

	dpb "xmanager_cloud/api/protos/dashboard"
	"xmanager_cloud/internal/auth"
	"xmanager_cloud/internal/validator"
)

// UpdateDashboard handles updating an existing dashboard with authorization and field mask validation.
func (s *Server) UpdateDashboard(ctx context.Context, req *dpb.UpdateDashboardRequest) (*dpb.Dashboard, error) {
	user, _, err := s.auth.AuthenticateUserFromContext(ctx)
	if err != nil {
		return nil, status.Errorf(codes.Unauthenticated, "failed to authenticate user: %v", err)
	}

	if err := validator.ValidateUpdateDashboardRequest(req); err != nil {
		return nil, status.Errorf(codes.InvalidArgument, "invalid update dashboard request: %v", err)
	}

	dashID, err := validator.ValidateDashboardName(req.GetDashboard().GetName())
	if err != nil {
		return nil, status.Errorf(codes.InvalidArgument, "invalid dashboard name: %v", err)
	}

	if s.repo == nil {
		return nil, status.Error(codes.FailedPrecondition, "server repository not initialized")
	}

	existing, err := s.repo.GetDashboard(ctx, dashID)
	if err != nil {
		if isNotFoundError(err) {
			return nil, status.Errorf(codes.NotFound, "dashboard %q not found", req.GetDashboard().GetName())
		}
		return nil, status.Errorf(codes.Internal, "failed to get dashboard: %v", err)
	}

	authorized, err := s.checkDashboardAuthorization(ctx, user, existing, auth.Writer)
	if err != nil {
		return nil, status.Errorf(codes.Internal, "failed to check dashboard authorization: %v", err)
	}
	if !authorized {
		return nil, status.Errorf(codes.PermissionDenied, "user %q is not authorized to update dashboard %q", user, req.GetDashboard().GetName())
	}

	if updatesChartIDs(req.GetUpdateMask()) {
		if err := s.authorizeChartReferences(ctx, user, newChartReferences(existing.GetChartIds(), req.GetDashboard().GetChartIds())); err != nil {
			return nil, err
		}
	}

	// Prevent unauthorized ownership modification
	req.GetDashboard().Owner = existing.GetOwner()

	updated, err := s.repo.UpdateDashboard(ctx, req.GetDashboard(), req.GetUpdateMask())
	if err != nil {
		if isNotFoundError(err) {
			return nil, status.Errorf(codes.NotFound, "dashboard %q not found", req.GetDashboard().GetName())
		}
		return nil, status.Errorf(codes.Internal, "failed to update dashboard: %v", err)
	}

	return updated, nil
}

// updatesChartIDs reports whether the update mask modifies chart_ids.
// An empty or nil mask performs a full update covering all mutable fields including chart_ids.
func updatesChartIDs(mask *fieldmaskpb.FieldMask) bool {
	if len(mask.GetPaths()) == 0 {
		return true
	}
	for _, path := range mask.GetPaths() {
		if path == "chart_ids" || path == "chartIds" {
			return true
		}
	}
	return false
}

// newChartReferences returns chart IDs in requestedIDs that are not already linked in existingIDs.
// Authorizing only newly added references preserves a co-writer's ability to reorder or remove charts
// or update other fields in a full update without being blocked by an existing chart from an
// unreadable experiment, while preventing unauthorized linking or existence probing of new chart IDs.
func newChartReferences(existingIDs, requestedIDs []string) []string {
	if len(requestedIDs) == 0 {
		return nil
	}
	existingSet := make(map[string]struct{}, len(existingIDs))
	for _, id := range existingIDs {
		existingSet[id] = struct{}{}
	}
	var added []string
	for _, id := range requestedIDs {
		if _, ok := existingSet[id]; !ok {
			added = append(added, id)
		}
	}
	return added
}
