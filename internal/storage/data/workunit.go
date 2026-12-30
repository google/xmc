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
package data

import (
	"encoding/base64"
	"encoding/json"
	"fmt"
	"time"

	"google.golang.org/protobuf/proto"
	fieldmaskpb "google.golang.org/protobuf/types/known/fieldmaskpb"
	pb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/validator"
)

// MergeWorkUnits merges an updated WorkUnit proto message into a current WorkUnit proto
// message based on an update mask.
func MergeWorkUnits(current, updated *pb.WorkUnit, updateMask *fieldmaskpb.FieldMask) (*pb.WorkUnit, error) {
	if current == nil {
		return nil, fmt.Errorf("current work unit is nil: %w", grpcerr.ErrInvalidArgument)
	}
	if updated == nil {
		return nil, fmt.Errorf("updated work unit is nil: %w", grpcerr.ErrInvalidArgument)
	}

	if len(updateMask.Paths) == 0 {
		return nil, fmt.Errorf("update mask is empty: %w", grpcerr.ErrInvalidArgument)
	}

	merged := proto.Clone(current).(*pb.WorkUnit)
	for _, path := range updateMask.GetPaths() {
		switch path {
		case "priority":
			merged.Priority = updated.Priority
		case "urls":
			if updated.Urls == nil {
				return nil, fmt.Errorf("urls field cannot be nil: %w", grpcerr.ErrInvalidArgument)
			}
			merged.Urls = updated.Urls
		case "tags":
			if updated.Tags == nil {
				return nil, fmt.Errorf("tags field cannot be nil: %w", grpcerr.ErrInvalidArgument)
			}
			merged.Tags = updated.Tags
		case "notes":
			merged.Notes = updated.Notes
		default:
			return nil, fmt.Errorf("field %q is not updateable: %w", path, grpcerr.ErrInvalidArgument)
		}
	}
	return validator.FillWorkUnitNullValues(merged), nil
}

// WorkUnitsExperimentID returns the XID of the experiment that all wus belong to, derived from the
// name of each work unit. It returns grpcerr.ErrInvalidArgument when a name does not parse or the
// work units belong to more than one experiment.
func WorkUnitsExperimentID(wus []*pb.WorkUnit) (int64, error) {
	var xid int64
	for i, wu := range wus {
		wuXID, _, err := validator.ValidateWorkUnitName(wu.GetName())
		if err != nil {
			return 0, fmt.Errorf("work unit %d has an invalid name %q: %v: %w", i, wu.GetName(), err, grpcerr.ErrInvalidArgument)
		}
		if i > 0 && wuXID != xid {
			return 0, fmt.Errorf("work units must belong to one experiment, got %d and %d: %w", xid, wuXID, grpcerr.ErrInvalidArgument)
		}
		xid = wuXID
	}
	return xid, nil
}

// StaleWorkUnitCursor is the keyset cursor for WorkUnitsByQueueAndPosition pagination.
type StaleWorkUnitCursor struct {
	QueueName       string    `json:"q"`
	PositionInQueue int64     `json:"p"`
	CreateTime      time.Time `json:"c"`
	WorkUnitID      int64     `json:"w"`
	XID             int64     `json:"x"`
}

// EncodeStaleWorkUnitCursor encodes c as an opaque URL-safe base64 page token.
func EncodeStaleWorkUnitCursor(c StaleWorkUnitCursor) string {
	c.CreateTime = c.CreateTime.UTC()
	b, _ := json.Marshal(c)
	return base64.RawURLEncoding.EncodeToString(b)
}

// DecodeStaleWorkUnitCursor decodes an opaque stale work unit page token.
func DecodeStaleWorkUnitCursor(token string) (StaleWorkUnitCursor, error) {
	raw, err := base64.RawURLEncoding.DecodeString(token)
	if err != nil {
		return StaleWorkUnitCursor{}, fmt.Errorf("decode stale work unit cursor: %w", err)
	}
	var c StaleWorkUnitCursor
	if err := json.Unmarshal(raw, &c); err != nil || c.CreateTime.IsZero() || c.XID <= 0 || c.WorkUnitID <= 0 {
		return StaleWorkUnitCursor{}, fmt.Errorf("invalid stale work unit cursor")
	}
	c.CreateTime = c.CreateTime.UTC()
	return c, nil
}
