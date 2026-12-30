// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package workunit

import (
	"context"
	"fmt"
	"time"

	"cloud.google.com/go/spanner"

	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/storage"
	storagedata "xmanager_cloud/internal/storage/data"
	"xmanager_cloud/internal/storage/offsetpagetoken"
	spannerdata "xmanager_cloud/internal/storage/spanner/data"
	"xmanager_cloud/internal/storage/spanner/schema/workunitschema"
	"xmanager_cloud/internal/storage/spanner/utils"
	"xmanager_cloud/internal/validator"
)

type workUnitPK struct {
	BitReversedXid  int64
	WorkUnitId      int64
	Creator         string
	ExperimentTitle string
}

func fetchActiveWorkUnitPKs(ctx context.Context, txn *spanner.ReadOnlyTransaction, stmt spanner.Statement) ([]workUnitPK, error) {
	iter := txn.Query(ctx, stmt)
	defer iter.Stop()

	var orderedPKs []workUnitPK
	if err := iter.Do(func(row *spanner.Row) error {
		if err := ctx.Err(); err != nil {
			return err
		}
		var bitReversedXid, workUnitId int64
		var creator, experimentTitle string
		if err := row.ColumnByName("BitReversedXid", &bitReversedXid); err != nil {
			return fmt.Errorf("failed to read column BitReversedXid: %w", err)
		}
		if err := row.ColumnByName("WorkUnitId", &workUnitId); err != nil {
			return fmt.Errorf("failed to read column WorkUnitId: %w", err)
		}
		if err := row.ColumnByName("Creator", &creator); err != nil {
			return fmt.Errorf("failed to read column Creator: %w", err)
		}
		if err := row.ColumnByName("ExperimentTitle", &experimentTitle); err != nil {
			return fmt.Errorf("failed to read column ExperimentTitle: %w", err)
		}
		pk := workUnitPK{
			BitReversedXid:  bitReversedXid,
			WorkUnitId:      workUnitId,
			Creator:         creator,
			ExperimentTitle: experimentTitle,
		}
		orderedPKs = append(orderedPKs, pk)
		return nil
	}); err != nil {
		return nil, fmt.Errorf("failed to query active work unit primary keys: %w", err)
	}

	return orderedPKs, nil
}

func batchReadWorkUnits(ctx context.Context, txn *spanner.ReadOnlyTransaction, keySetList []spanner.KeySet, orderedPKs []workUnitPK) ([]storage.ActiveWorkUnit, error) {
	type workUnitKey struct {
		bitReversedXid int64
		workUnitId     int64
	}
	workUnitMap := make(map[workUnitKey]*essmsgpb.WorkUnit)
	for _, keySet := range keySetList {
		iter := txn.Read(ctx, workunitschema.WorkUnitTableName, keySet, workunitschema.WorkUnitColumns)
		err := iter.Do(func(row *spanner.Row) error {
			if err := ctx.Err(); err != nil {
				return err
			}
			wu, err := spannerdata.WorkUnitRowToProto(row)
			if err != nil {
				return fmt.Errorf("failed to convert WorkUnit row to proto: %w", err)
			}
			xid, wid, err := validator.ValidateWorkUnitName(wu.GetName())
			if err != nil {
				return fmt.Errorf("failed to validate WorkUnit name %q: %w", wu.GetName(), err)
			}
			key := workUnitKey{
				bitReversedXid: spannerutils.ReverseBits(xid),
				workUnitId:     wid,
			}
			workUnitMap[key] = wu
			return nil
		})
		iter.Stop()
		if err != nil {
			return nil, fmt.Errorf("failed to batch read WorkUnit rows: %w", err)
		}
	}

	workUnits := make([]storage.ActiveWorkUnit, 0, len(orderedPKs))
	for _, pk := range orderedPKs {
		key := workUnitKey{
			bitReversedXid: pk.BitReversedXid,
			workUnitId:     pk.WorkUnitId,
		}
		wu, ok := workUnitMap[key]
		if !ok {
			return nil, fmt.Errorf("work unit with PK (BitReversedXid: %d, WorkUnitId: %d) missing from batch read result", pk.BitReversedXid, pk.WorkUnitId)
		}
		workUnits = append(workUnits, storage.ActiveWorkUnit{
			WorkUnit:        wu,
			Author:          pk.Creator,
			ExperimentTitle: pk.ExperimentTitle,
		})
	}

	return workUnits, nil
}

// FetchActiveWorkUnitsByQueues queries Spanner for active and pending work units assigned to the given queues.
func (r *Repository) FetchActiveWorkUnitsByQueues(ctx context.Context, queueNames []string, pageSize int32, pageToken string, query storage.ActiveWorkUnitQuery) (*storage.ActiveWorkUnitsResult, error) {
	var res *storage.ActiveWorkUnitsResult
	err := r.WithReadOnlyWorkUnitSnapshot(ctx, func(txCtx context.Context, repo storage.WorkUnitSnapshotRepository) error {
		var innerErr error
		res, innerErr = repo.FetchActiveWorkUnitsByQueues(txCtx, queueNames, pageSize, pageToken, query)
		return innerErr
	})
	return res, err
}

func fetchActiveWorkUnitsInTxn(ctx context.Context, txn *spanner.ReadOnlyTransaction, queueNames []string, pageSize int32, pageToken string, query storage.ActiveWorkUnitQuery) (*storage.ActiveWorkUnitsResult, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if len(queueNames) == 0 {
		return &storage.ActiveWorkUnitsResult{WorkUnits: []storage.ActiveWorkUnit{}}, nil
	}
	pageSizeVal := offsetpagetoken.ClampPageSize(pageSize)
	offset, err := offsetpagetoken.Decode(pageToken)
	if err != nil {
		return nil, fmt.Errorf("failed to decode page token: %w", err)
	}

	countStmt, fetchStmt := activeWorkUnitStatements(queueNames, int64(pageSizeVal)+1, offset, query)

	// Query 1: Count total active work units across matching queues
	totalQueueSize, err := countActiveWorkUnits(ctx, txn, countStmt)
	if err != nil {
		logging.Error(ctx, "failed to count active work units", "error", err)
		return nil, err
	}
	// Fetch pageSize + 1 items to determine if nextPageToken is needed
	orderedPKs, err := fetchActiveWorkUnitPKs(ctx, txn, fetchStmt)
	if err != nil {
		logging.Error(ctx, "failed to fetch active work unit primary keys", "error", err)
		return nil, err
	}
	return readActiveWorkUnitsPage(ctx, txn, orderedPKs, pageSizeVal, offset, totalQueueSize)
}

func readActiveWorkUnitsPage(ctx context.Context, txn *spanner.ReadOnlyTransaction, orderedPKs []workUnitPK, pageSizeVal int32, offset, totalQueueSize int64) (*storage.ActiveWorkUnitsResult, error) {
	if len(orderedPKs) == 0 {
		return &storage.ActiveWorkUnitsResult{
			WorkUnits:      []storage.ActiveWorkUnit{},
			TotalQueueSize: totalQueueSize,
		}, nil
	}
	nextPageToken := ""
	if int64(len(orderedPKs)) > int64(pageSizeVal) {
		orderedPKs = orderedPKs[:pageSizeVal]
		nextPageToken = offsetpagetoken.Encode(offset + int64(pageSizeVal))
	}
	keys := make([]spanner.KeySet, len(orderedPKs))
	for i, pk := range orderedPKs {
		keys[i] = spanner.Key{pk.BitReversedXid, pk.WorkUnitId}
	}
	workUnits, err := batchReadWorkUnits(ctx, txn, []spanner.KeySet{spanner.KeySets(keys...)}, orderedPKs)
	if err != nil {
		logging.Error(ctx, "failed to batch read work units", "error", err)
		return nil, err
	}
	return &storage.ActiveWorkUnitsResult{
		WorkUnits:      workUnits,
		NextPageToken:  nextPageToken,
		TotalQueueSize: totalQueueSize,
	}, nil
}

func countActiveWorkUnits(ctx context.Context, txn *spanner.ReadOnlyTransaction, countStmt spanner.Statement) (int64, error) {
	var totalQueueSize int64
	iterCount := txn.Query(ctx, countStmt)
	defer iterCount.Stop()
	if err := iterCount.Do(func(row *spanner.Row) error {
		return row.Column(0, &totalQueueSize)
	}); err != nil {
		return 0, fmt.Errorf("failed to count active work units: %w", err)
	}
	return totalQueueSize, nil
}

const (
	staleInitBaseSQL = `SELECT Xid, WorkUnitId, ExecutionId, ExecutionCreateTime, QueueName, PositionInQueue, CreateTime
FROM WorkUnits@{FORCE_INDEX=WorkUnitsByQueueAndPosition}
WHERE IsPendingOrRunningJob IS NOT NULL
  AND SortPhase = 1
  AND ExecutionState = @initializingState
  AND ExecutionCreateTime < @cutoff`
	staleInitOrderSQL     = "\nORDER BY QueueName ASC, SortPhase DESC, PositionInQueue ASC, CreateTime ASC, WorkUnitId ASC, Xid ASC\nLIMIT @limit"
	staleInitFirstPageSQL = staleInitBaseSQL + staleInitOrderSQL
	staleInitNextPageSQL  = staleInitBaseSQL + `
  AND QueueName >= @cursorQueueName
  AND (QueueName > @cursorQueueName
    OR PositionInQueue > @cursorPositionInQueue
    OR (PositionInQueue = @cursorPositionInQueue AND CreateTime > @cursorCreateTime)
    OR (PositionInQueue = @cursorPositionInQueue AND CreateTime = @cursorCreateTime AND WorkUnitId > @cursorWorkUnitId)
    OR (PositionInQueue = @cursorPositionInQueue AND CreateTime = @cursorCreateTime AND WorkUnitId = @cursorWorkUnitId AND Xid > @cursorXid))` + staleInitOrderSQL
)

type staleInitializingRow struct {
	wu     storage.StaleInitializingWorkUnit
	cursor storagedata.StaleWorkUnitCursor
}

// ListStaleInitializingWorkUnits returns up to pageSize INITIALIZING work units whose current
// execution was created strictly before cutoff, scanning only active rows via WorkUnitsByQueueAndPosition.
func (r *Repository) ListStaleInitializingWorkUnits(ctx context.Context, cutoff time.Time, pageSize int, pageToken string) ([]storage.StaleInitializingWorkUnit, string, error) {
	if r == nil || r.client == nil {
		return nil, "", fmt.Errorf("spanner client must not be nil: %w", grpcerr.ErrFailedPrecondition)
	}
	if cutoff.IsZero() || pageSize <= 0 {
		return nil, "", fmt.Errorf("cutoff must be non-zero and pageSize positive: %w", grpcerr.ErrInvalidArgument)
	}
	stmt, err := buildStaleInitializingStatement(cutoff.UTC(), pageSize, pageToken)
	if err != nil {
		return nil, "", err
	}
	rows, err := queryStaleInitializingRows(ctx, r.client, stmt)
	if err != nil {
		return nil, "", err
	}
	var nextToken string
	if len(rows) > pageSize {
		rows = rows[:pageSize]
		nextToken = storagedata.EncodeStaleWorkUnitCursor(rows[pageSize-1].cursor)
	}
	out := make([]storage.StaleInitializingWorkUnit, len(rows))
	for i, row := range rows {
		out[i] = row.wu
	}
	return out, nextToken, nil
}

func buildStaleInitializingStatement(cutoff time.Time, pageSize int, pageToken string) (spanner.Statement, error) {
	params := map[string]any{
		"initializingState": essmsgpb.WorkUnitStatus_INITIALIZING.String(),
		"cutoff":            cutoff,
		"limit":             int64(pageSize) + 1,
	}
	if pageToken == "" {
		return spanner.Statement{SQL: staleInitFirstPageSQL, Params: params}, nil
	}
	c, err := storagedata.DecodeStaleWorkUnitCursor(pageToken)
	if err != nil {
		return spanner.Statement{}, fmt.Errorf("%w: %v", storage.ErrInvalidPageToken, err)
	}
	params["cursorQueueName"], params["cursorPositionInQueue"], params["cursorCreateTime"] = c.QueueName, c.PositionInQueue, c.CreateTime
	params["cursorWorkUnitId"], params["cursorXid"] = c.WorkUnitID, c.XID
	return spanner.Statement{SQL: staleInitNextPageSQL, Params: params}, nil
}

func queryStaleInitializingRows(ctx context.Context, client *spanner.Client, stmt spanner.Statement) ([]staleInitializingRow, error) {
	iter := client.Single().Query(ctx, stmt)
	defer iter.Stop()
	var rows []staleInitializingRow
	if err := iter.Do(func(row *spanner.Row) error {
		var r staleInitializingRow
		if err := row.Columns(&r.wu.XID, &r.wu.WID, &r.wu.ExecutionID, &r.wu.ExecutionCreateTime, &r.cursor.QueueName, &r.cursor.PositionInQueue, &r.cursor.CreateTime); err != nil {
			return fmt.Errorf("failed to scan stale initializing work unit row: %w", err)
		}
		r.cursor.WorkUnitID, r.cursor.XID = r.wu.WID, r.wu.XID
		rows = append(rows, r)
		return nil
	}); err != nil {
		return nil, fmt.Errorf("failed to query stale initializing work units: %w", err)
	}
	return rows, nil
}
