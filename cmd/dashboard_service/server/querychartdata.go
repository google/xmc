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

	dpb "xmanager_cloud/api/protos/dashboard"
	"xmanager_cloud/internal/dashboard/dataengine"
	"xmanager_cloud/internal/validator"
)

// QueryChartData evaluates an unsaved plot specification across work units of one experiment.
// Validation, authentication, dependency checks, and experiment READER authorization all run
// before touching storage or metrics so unauthorized callers cannot probe resource existence.
func (s *Server) QueryChartData(ctx context.Context, req *dpb.QueryChartDataRequest) (*dpb.ChartData, error) {
	parsed, err := validator.ValidateQueryChartDataRequest(req)
	if err != nil {
		return nil, status.Errorf(codes.InvalidArgument, "invalid query chart data request: %v", err)
	}
	user, _, err := s.auth.AuthenticateUserFromContext(ctx)
	if err != nil {
		return nil, status.Errorf(codes.Unauthenticated, "failed to authenticate user: %v", err)
	}
	if s.dataEngine == nil {
		return nil, status.Error(codes.FailedPrecondition, "data engine is not configured")
	}
	if s.xidClient == nil {
		return nil, status.Error(codes.FailedPrecondition, "xid client is not configured")
	}
	if err := s.authorizeExperimentRead(ctx, user, parsed.XID); err != nil {
		return nil, err
	}
	data, err := s.dataEngine.QueryChartData(ctx, req)
	if err != nil {
		return nil, dataengine.SanitizeQueryError(ctx, err, "failed to query chart data")
	}
	return data, nil
}
