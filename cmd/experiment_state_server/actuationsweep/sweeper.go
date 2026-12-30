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

// Package actuationsweep periodically scans ESS storage for INITIALIZING work units whose current
// execution is older than a cutoff and replays missing CREATE actuation tasks. Every ESS replica
// runs a sweeper; transactional claims on WorkUnits and Operations serialize replicas without
// leader election.
package actuationsweep

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promauto"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	essmsgpb "xmanager_cloud/api/protos/experiment"
	actuatortaskpb "xmanager_cloud/api/protos/task_queue"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/kubernetes/common/constants"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/storage"
	tq "xmanager_cloud/internal/task_queue"
	"xmanager_cloud/internal/validator"
)

const (
	// DefaultInterval is how often each ESS replica starts an actuation sweep.
	DefaultInterval = time.Minute
	// DefaultCutoff is the minimum age of an INITIALIZING execution before it is eligible for replay,
	// longer than normal queue recovery (2-minute processing timeout and 5-minute reclaim).
	DefaultCutoff = 10 * time.Minute
	// DefaultInitialBackoff is the minimum backoff window between replay attempts for one work unit.
	DefaultInitialBackoff = 5 * time.Minute
	// DefaultMaxBackoff caps the per-work-unit stateless exponential backoff window.
	DefaultMaxBackoff = time.Hour
	// DefaultPageSize is the number of stale INITIALIZING work units fetched per storage page.
	DefaultPageSize = 100
	// DefaultMaxBacklogThreshold pauses a sweep when the actuator queue backlog reaches this limit.
	DefaultMaxBacklogThreshold = 500
	defaultBatchTimeout        = 30 * time.Second
	defaultMaxBatchesPerSweep  = 100

	outcomeReplayed = "replayed"
	outcomeSkipped  = "skipped"
	outcomeError    = "error"
)

var workUnitsTotal = promauto.NewCounterVec(prometheus.CounterOpts{
	Name: "xmc_ess_actuation_sweep_work_units_total",
	Help: "Total stale INITIALIZING work units processed by the ESS actuation sweeper, by outcome.",
}, []string{"outcome"})

func init() {
	for _, o := range []string{outcomeReplayed, outcomeSkipped, outcomeError} {
		workUnitsTotal.WithLabelValues(o)
	}
}

// Store is the storage subset required by the actuation sweeper.
type Store interface {
	storage.TransactionRunner
	PauseState() storage.PauseStateRepository
	FetchExperiment(ctx context.Context, xid int64) (*essmsgpb.Experiment, error)
	ListStaleInitializingWorkUnits(ctx context.Context, cutoff time.Time, pageSize int, pageToken string) ([]storage.StaleInitializingWorkUnit, string, error)
}

// TaskQueue is the task queue subset required to inspect backlog and enqueue replayed CREATE tasks.
type TaskQueue interface {
	EnqueueWorkUnitTask(ctx context.Context, target string, workUnit *essmsgpb.WorkUnit, action *actuatortaskpb.Action, operationName string) error
	CalculateBacklogLength(ctx context.Context, group string, maxThreshold int) (int64, error)
}

// Params configures an actuation Sweeper. Zero-valued options use package defaults.
type Params struct {
	Store               Store
	TaskQueue           TaskQueue
	Interval            time.Duration
	Cutoff              time.Duration
	InitialBackoff      time.Duration
	MaxBackoff          time.Duration
	PageSize            int
	BatchTimeout        time.Duration
	MaxBatchesPerSweep  int
	MaxBacklogThreshold int
	Now                 func() time.Time
}

// Sweeper replays missing work unit CREATE tasks in the background until Close is called.
type Sweeper struct {
	cfg    Params
	cancel context.CancelFunc
	done   chan struct{}
}

// Start validates p, applies defaults, and starts a background Sweeper.
func Start(ctx context.Context, p Params) (*Sweeper, error) {
	cfg, err := normalizeParams(p)
	if err != nil {
		return nil, err
	}
	runCtx, cancel := context.WithCancel(ctx)
	s := &Sweeper{cfg: cfg, cancel: cancel, done: make(chan struct{})}
	go func() {
		defer cancel()
		defer close(s.done)
		s.run(runCtx)
	}()
	return s, nil
}

// Close stops the Sweeper, canceling any in-flight batch, and waits for it to exit.
func (s *Sweeper) Close() error {
	if s == nil {
		return nil
	}
	s.cancel()
	<-s.done
	return nil
}

func normalizeParams(p Params) (Params, error) {
	if p.Store == nil {
		return Params{}, fmt.Errorf("actuation sweep store cannot be nil")
	}
	if p.TaskQueue == nil {
		return Params{}, fmt.Errorf("actuation sweep task queue cannot be nil")
	}
	applyParamDefaults(&p)
	if p.Interval <= 0 || p.Cutoff <= 0 || p.InitialBackoff <= 0 || p.MaxBackoff < p.InitialBackoff || p.BatchTimeout <= 0 {
		return Params{}, fmt.Errorf("actuation sweep durations must be positive with max backoff >= initial backoff")
	}
	if p.PageSize <= 0 || p.MaxBatchesPerSweep <= 0 || p.MaxBacklogThreshold <= 0 {
		return Params{}, fmt.Errorf("actuation sweep page size, batch limit, and backlog threshold must be positive")
	}
	return p, nil
}

func applyParamDefaults(p *Params) {
	if p.Interval == 0 {
		p.Interval = DefaultInterval
	}
	if p.Cutoff == 0 {
		p.Cutoff = DefaultCutoff
	}
	if p.InitialBackoff == 0 {
		p.InitialBackoff = DefaultInitialBackoff
	}
	if p.MaxBackoff == 0 {
		p.MaxBackoff = DefaultMaxBackoff
	}
	if p.PageSize == 0 {
		p.PageSize = DefaultPageSize
	}
	if p.BatchTimeout == 0 {
		p.BatchTimeout = defaultBatchTimeout
	}
	if p.MaxBatchesPerSweep == 0 {
		p.MaxBatchesPerSweep = defaultMaxBatchesPerSweep
	}
	if p.MaxBacklogThreshold == 0 {
		p.MaxBacklogThreshold = DefaultMaxBacklogThreshold
	}
	if p.Now == nil {
		p.Now = time.Now
	}
}

func (s *Sweeper) run(ctx context.Context) {
	ticker := time.NewTicker(s.cfg.Interval)
	defer ticker.Stop()
	for {
		if err := s.sweepOnce(ctx); err != nil && ctx.Err() == nil {
			logging.Warn(ctx, "Actuation sweep failed", "error", err)
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

func (s *Sweeper) sweepOnce(ctx context.Context) error {
	var pageToken string
	for batch := range s.cfg.MaxBatchesPerSweep {
		nextToken, stop, err := s.sweepBatch(ctx, pageToken)
		if err != nil {
			return err
		}
		if stop || nextToken == "" {
			return nil
		}
		pageToken = nextToken
		if batch == s.cfg.MaxBatchesPerSweep-1 {
			logging.Info(ctx, "Actuation sweep reached batch limit; remaining work units wait for next sweep", "batches", s.cfg.MaxBatchesPerSweep)
		}
	}
	return nil
}

func (s *Sweeper) sweepBatch(ctx context.Context, pageToken string) (string, bool, error) {
	batchCtx, cancel := context.WithTimeout(ctx, s.cfg.BatchTimeout)
	defer cancel()

	skip, err := s.shouldSkipSweep(batchCtx)
	if err != nil || skip {
		return "", true, err
	}
	cutoff := s.cfg.Now().UTC().Add(-s.cfg.Cutoff)
	candidates, nextToken, err := s.cfg.Store.ListStaleInitializingWorkUnits(batchCtx, cutoff, s.cfg.PageSize, pageToken)
	if err != nil {
		return "", false, fmt.Errorf("failed to list stale initializing work units: %w", err)
	}
	expCache := make(map[int64]*essmsgpb.Experiment)
	for _, c := range candidates {
		if batchCtx.Err() != nil {
			return "", false, batchCtx.Err()
		}
		s.handleCandidate(batchCtx, c, cutoff, expCache)
	}
	return nextToken, false, nil
}

func (s *Sweeper) shouldSkipSweep(ctx context.Context) (bool, error) {
	if ps := s.cfg.Store.PauseState(); ps != nil {
		pauseState, err := ps.Get(ctx)
		if err != nil {
			return false, fmt.Errorf("failed to read pause scheduling state: %w", err)
		}
		if pauseState != nil && pauseState.SchedulingPaused {
			logging.Debug(ctx, "Skipping actuation sweep while scheduling is paused")
			return true, nil
		}
	}
	backlog, err := s.cfg.TaskQueue.CalculateBacklogLength(ctx, constants.RedisGroup, s.cfg.MaxBacklogThreshold)
	if err != nil {
		return false, fmt.Errorf("failed to check task queue backlog: %w", err)
	}
	if backlog >= int64(s.cfg.MaxBacklogThreshold) {
		logging.Info(ctx, "Deferring actuation sweep while task queue backlog is high", "backlog", backlog, "threshold", s.cfg.MaxBacklogThreshold)
		return true, nil
	}
	return false, nil
}

type claimResult struct {
	workUnit      *essmsgpb.WorkUnit
	operationName string
	author        string
	claimed       bool
}

func (s *Sweeper) handleCandidate(ctx context.Context, c storage.StaleInitializingWorkUnit, cutoff time.Time, expCache map[int64]*essmsgpb.Experiment) {
	ctx = logging.WithWorkUnitName(ctx, validator.ConstructWorkUnitName(c.XID, c.WID))
	exp, ok, err := s.fetchExperimentCached(ctx, c.XID, expCache)
	if err != nil {
		workUnitsTotal.WithLabelValues(outcomeError).Inc()
		logging.Warn(ctx, "Failed to fetch experiment during actuation sweep", "error", err)
		return
	}
	if !ok {
		workUnitsTotal.WithLabelValues(outcomeSkipped).Inc()
		return
	}
	claim, err := s.claimCandidate(ctx, c, cutoff, exp.GetCreator())
	if err != nil {
		workUnitsTotal.WithLabelValues(outcomeError).Inc()
		logging.Warn(ctx, "Failed to claim stale work unit during actuation sweep", "error", err)
		return
	}
	if !claim.claimed {
		workUnitsTotal.WithLabelValues(outcomeSkipped).Inc()
		return
	}
	target := claim.workUnit.GetCurrentWorkUnitExecution().GetName()
	if err := s.cfg.TaskQueue.EnqueueWorkUnitTask(ctx, target, claim.workUnit, tq.CreateAction(exp.GetPriority(), claim.author), claim.operationName); err != nil {
		workUnitsTotal.WithLabelValues(outcomeError).Inc()
		logging.Warn(ctx, "Failed to enqueue replayed CREATE task", "operation", claim.operationName, "error", err)
		return
	}
	workUnitsTotal.WithLabelValues(outcomeReplayed).Inc()
	logging.Info(ctx, "Replayed missing CREATE task for stale work unit", "operation", claim.operationName, "author", claim.author)
}

func (s *Sweeper) fetchExperimentCached(ctx context.Context, xid int64, cache map[int64]*essmsgpb.Experiment) (*essmsgpb.Experiment, bool, error) {
	if exp, ok := cache[xid]; ok {
		return exp, exp != nil, nil
	}
	exp, err := s.cfg.Store.FetchExperiment(ctx, xid)
	if isNotFound(err) {
		cache[xid] = nil
		return nil, false, nil
	}
	if err != nil {
		return nil, false, err
	}
	cache[xid] = exp
	return exp, exp != nil, nil
}

func (s *Sweeper) claimCandidate(ctx context.Context, c storage.StaleInitializingWorkUnit, cutoff time.Time, fallbackAuthor string) (claimResult, error) {
	var res claimResult
	err := s.cfg.Store.RunInTransaction(ctx, func(txCtx context.Context, tx *storage.Transaction) error {
		res = claimResult{}
		wu, err := tx.WorkUnits.FetchWorkUnit(txCtx, c.XID, c.WID)
		if isNotFound(err) {
			return nil
		}
		if err != nil {
			return fmt.Errorf("failed to fetch work unit: %w", err)
		}
		execCreateTime, eligible := isEligibleWorkUnit(wu, c.ExecutionID, cutoff)
		if !eligible {
			return nil
		}
		ops, err := tx.Operations.ListWorkUnitOperations(txCtx, c.XID, c.WID)
		if err != nil {
			return fmt.Errorf("failed to list work unit operations: %w", err)
		}
		now := s.cfg.Now().UTC()
		latest, author := selectLatestCreateOp(ops, fallbackAuthor)
		if latest != nil && now.Sub(latest.UpdateTime) < backoffWindow(execCreateTime, latest.UpdateTime, s.cfg.InitialBackoff, s.cfg.MaxBackoff) {
			return nil
		}
		opName, err := touchOrInsertCreateOp(txCtx, tx.Operations, c.XID, c.WID, wu.GetName(), author, latest, now)
		if err != nil {
			return err
		}
		res = claimResult{workUnit: wu, operationName: opName, author: author, claimed: true}
		return nil
	})
	return res, err
}

func isEligibleWorkUnit(wu *essmsgpb.WorkUnit, wantEID int64, cutoff time.Time) (time.Time, bool) {
	exec := wu.GetCurrentWorkUnitExecution()
	if exec == nil || exec.GetStatus().GetState() != essmsgpb.WorkUnitStatus_INITIALIZING {
		return time.Time{}, false
	}
	_, _, eid, err := validator.ValidateWorkUnitExecutionName(exec.GetName())
	if err != nil || eid != wantEID || exec.GetCreateTime() == nil {
		return time.Time{}, false
	}
	createTime := exec.GetCreateTime().AsTime().UTC()
	return createTime, createTime.Before(cutoff)
}

func selectLatestCreateOp(ops []storage.WorkUnitOperationRecord, fallbackAuthor string) (*storage.WorkUnitOperationRecord, string) {
	var latest *storage.WorkUnitOperationRecord
	author := ""
	for i := range ops {
		meta := &essmsgpb.OperationMetadata{}
		if ops[i].Operation.GetMetadata() == nil || ops[i].Operation.GetMetadata().UnmarshalTo(meta) != nil {
			continue
		}
		if meta.GetActionType() != essmsgpb.OperationMetadata_CREATE {
			continue
		}
		if latest == nil || ops[i].UpdateTime.After(latest.UpdateTime) {
			latest = &ops[i]
			if meta.GetOriginalRequester() != "" {
				author = meta.GetOriginalRequester()
			}
		} else if author == "" && meta.GetOriginalRequester() != "" {
			author = meta.GetOriginalRequester()
		}
	}
	if author == "" {
		author = fallbackAuthor
	}
	return latest, author
}

func touchOrInsertCreateOp(ctx context.Context, ops storage.OperationTxRepository, xid, wid int64, wuName, author string, latest *storage.WorkUnitOperationRecord, now time.Time) (string, error) {
	if latest != nil && !latest.Operation.GetDone() {
		_, _, oid, err := validator.ValidateOperationName(latest.Operation.GetName())
		if err != nil {
			return "", fmt.Errorf("invalid operation name %q: %w", latest.Operation.GetName(), err)
		}
		if err := ops.TouchWorkUnitOperation(ctx, xid, wid, oid, now); err != nil {
			return "", fmt.Errorf("failed to touch create operation: %w", err)
		}
		return latest.Operation.GetName(), nil
	}
	op, err := ops.AddWorkUnitOperation(ctx, xid, wid, &essmsgpb.OperationMetadata{
		Target:            wuName,
		ActionType:        essmsgpb.OperationMetadata_CREATE,
		OriginalRequester: author,
	})
	if err != nil {
		return "", fmt.Errorf("failed to insert create operation: %w", err)
	}
	return op.GetName(), nil
}

// backoffWindow computes stateless exponential backoff clamped to [initialBackoff, maxBackoff].
func backoffWindow(execCreateTime, lastTouch time.Time, initialBackoff, maxBackoff time.Duration) time.Duration {
	elapsed := lastTouch.Sub(execCreateTime)
	if elapsed < initialBackoff {
		return initialBackoff
	}
	if elapsed > maxBackoff {
		return maxBackoff
	}
	return elapsed
}

func isNotFound(err error) bool {
	return errors.Is(err, grpcerr.ErrNotFound) || status.Code(err) == codes.NotFound
}
