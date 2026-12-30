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

package operation

import (
	"context"
	"fmt"
	"time"

	lropb "cloud.google.com/go/longrunning/autogen/longrunningpb"
	"cloud.google.com/go/spanner"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/storage"
	"xmanager_cloud/internal/storage/spanner/data"
	"xmanager_cloud/internal/storage/spanner/schema/operationschema"
	"xmanager_cloud/internal/storage/spanner/utils"
	"xmanager_cloud/internal/validator"
)

const listWorkUnitOperationsSQL = `SELECT Xid, WorkUnitId, OperationId, Done, Status, Response, OperationMetadata, CreateTime, UpdateTime
FROM Operations
WHERE BitReversedXid = @bitReversedXid AND WorkUnitId = @workUnitId
ORDER BY UpdateTime DESC, CreateTime DESC, OperationId DESC`

// FetchWorkUnitOperation retrieves an operation by its unique ID.
func (r *Repository) FetchWorkUnitOperation(ctx context.Context, xid int64, wid int64, oid string) (*lropb.Operation, error) {
	ctx = logging.WithOperationName(ctx, validator.ConstructOperationName(xid, wid, oid))
	return r.FetchWorkUnitOperationTransaction(ctx, xid, wid, oid, r.client.Single())
}

// FetchWorkUnitOperationTransaction retrieves an operation in a transaction.
func (r *Repository) FetchWorkUnitOperationTransaction(ctx context.Context, xid int64, wid int64, oid string, txn spannerTransaction) (*lropb.Operation, error) {
	logging.Info(ctx, "Fetch work unit operation")

	row, err := txn.ReadRow(ctx, operationschema.OperationsTable, spanner.Key{spannerutils.ReverseBits(xid), wid, oid}, operationschema.OperationColumns)
	if err != nil {
		if status.Code(err) == codes.NotFound {
			return nil, fmt.Errorf("operation %s for XID %d, WID %d not found: %w", oid, xid, wid, grpcerr.ErrNotFound)
		}

		logging.Error(ctx, "Failed to read Operation row", "error", err)
		return nil, fmt.Errorf("failed to read Operation row: %w", err)
	}

	operation, err := spannerdata.OperationRowToProto(row)
	if err != nil {
		return nil, fmt.Errorf("failed to convert Operation row to proto: %w", err)
	}

	logging.Info(ctx, "Fetched work unit operation", "operation", operation)

	return operation, nil
}

// ListWorkUnitOperations returns all operations for (xid, wid) within the bound transaction, ordered newest-updated first.
func (r *TxRepository) ListWorkUnitOperations(ctx context.Context, xid, wid int64) ([]storage.WorkUnitOperationRecord, error) {
	if r == nil || r.tx == nil {
		return nil, fmt.Errorf("transaction must not be nil: %w", grpcerr.ErrFailedPrecondition)
	}
	stmt := spanner.Statement{
		SQL:    listWorkUnitOperationsSQL,
		Params: map[string]any{"bitReversedXid": spannerutils.ReverseBits(xid), "workUnitId": wid},
	}
	iter := r.tx.Query(ctx, stmt)
	defer iter.Stop()
	var records []storage.WorkUnitOperationRecord
	if err := iter.Do(func(row *spanner.Row) error {
		op, err := spannerdata.OperationRowToProto(row)
		if err != nil {
			return fmt.Errorf("failed to convert Operation row to proto: %w", err)
		}
		var createTime, updateTime time.Time
		if err := row.ColumnByName("CreateTime", &createTime); err != nil {
			return fmt.Errorf("failed to read CreateTime: %w", err)
		}
		if err := row.ColumnByName("UpdateTime", &updateTime); err != nil {
			return fmt.Errorf("failed to read UpdateTime: %w", err)
		}
		records = append(records, storage.WorkUnitOperationRecord{Operation: op, CreateTime: createTime.UTC(), UpdateTime: updateTime.UTC()})
		return nil
	}); err != nil {
		return nil, fmt.Errorf("failed to list work unit operations: %w", err)
	}
	return records, nil
}
