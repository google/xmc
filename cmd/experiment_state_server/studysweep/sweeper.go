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

// Package studysweep periodically scans ESS storage for stale STUDY experiments (ACTIVE or
// awaiting study finalization) and re-enqueues deduplicated recovery ticks onto the Study
// Controller's delayed reconcile queue. Every ESS replica runs a sweeper; Redis first-wins
// deduplication and per-study lock checks coordinate replicas without leader election.
package studysweep

import (
	"context"
	"fmt"
	"strconv"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promauto"
	"github.com/redis/go-redis/v9"
	"google.golang.org/protobuf/encoding/protojson"
	"google.golang.org/protobuf/proto"
	taskpb "xmanager_cloud/api/protos/task_queue"
	"xmanager_cloud/internal/kubernetes/common/constants"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/task_queue_redis/redisclient"
	"xmanager_cloud/internal/validator"
)

const (
	// DefaultInterval is how often each ESS replica sweeps for stale studies.
	DefaultInterval = 15 * time.Second
	// DefaultStaleThreshold is the minimum age of COALESCE(LastReconcileTime, CreateTime)
	// strictly exceeded before a study is considered stale.
	DefaultStaleThreshold = 2 * time.Minute
	// DefaultPageSize is the number of stale study XIDs fetched per storage page.
	DefaultPageSize = 100
	// defaultBatchTimeout bounds one storage page fetch and its Redis enqueue operations.
	defaultBatchTimeout = 30 * time.Second
	// defaultMaxBatchesPerSweep bounds one sweep so a large backlog drains over multiple intervals.
	defaultMaxBatchesPerSweep = 100

	sweepStatusOK    = "ok"
	sweepStatusError = "error"

	outcomeEnqueued     = "enqueued"
	outcomeDeduplicated = "deduplicated"
	outcomeWaiting      = "waiting"
	outcomeLocked       = "locked"
	outcomeError        = "error"
)

var (
	sweepsTotal = promauto.NewCounterVec(prometheus.CounterOpts{
		Name: "xmc_ess_study_liveness_sweeps_total",
		Help: "Total number of study liveness sweep cycles executed by ESS, partitioned by status.",
	}, []string{"status"})

	studiesTotal = promauto.NewCounterVec(prometheus.CounterOpts{
		Name: "xmc_ess_study_liveness_studies_total",
		Help: "Total number of stale studies processed by the ESS study liveness sweeper, partitioned by outcome.",
	}, []string{"outcome"})
)

func init() {
	for _, s := range []string{sweepStatusOK, sweepStatusError} {
		sweepsTotal.WithLabelValues(s)
	}
	for _, o := range []string{outcomeEnqueued, outcomeDeduplicated, outcomeWaiting, outcomeLocked, outcomeError} {
		studiesTotal.WithLabelValues(o)
	}
}

// StaleStudyStore lists stale STUDY experiment XIDs in paginated batches.
type StaleStudyStore interface {
	ListStaleStudies(ctx context.Context, cutoff time.Time, pageSize int, pageToken string) ([]int64, string, error)
}

// DelayedEnqueuer atomically schedules a delayed reconcile tick on Redis only when the study is
// not locked, not already delayed, and not already waiting in the stream.
type DelayedEnqueuer interface {
	AddDelayedMessageIfIdle(ctx context.Context, data string, delay time.Duration, dedupKey, lockKey string) (redisclient.DelayedEnqueueStatus, error)
}

func isNilScripter(client redisclient.Client) bool {
	if client == nil {
		return true
	}
	if c, ok := client.(*redis.Client); ok && c == nil {
		return true
	}
	_, ok := client.(redis.Scripter)
	return !ok
}

// Params configures a study liveness Sweeper.
type Params struct {
	Store              StaleStudyStore
	Enqueuer           DelayedEnqueuer
	Interval           time.Duration
	StaleThreshold     time.Duration
	PageSize           int
	BatchTimeout       time.Duration
	MaxBatchesPerSweep int
	Now                func() time.Time
}

// Sweeper periodically detects stale studies and enqueues recovery ticks until Close is called.
type Sweeper struct {
	cfg    Params
	cancel context.CancelFunc
	done   chan struct{}
}

// StartFromRedisPublisher starts a Sweeper reusing publisher's underlying Redis client.
// When publisher is nil, it returns (nil, nil) as a no-op.
func StartFromRedisPublisher(ctx context.Context, store StaleStudyStore, publisher *redisclient.PublisherClient) (*Sweeper, error) {
	if publisher == nil {
		return nil, nil
	}
	if isNilScripter(publisher.Client) {
		return nil, fmt.Errorf("study reconcile publisher client does not implement redis.Scripter")
	}
	delayed := redisclient.NewDelayedPublisherWithClient(publisher.Client, constants.RedisStudyReconcileStream)
	return Start(ctx, Params{
		Store:    store,
		Enqueuer: delayed,
	})
}

// Start validates p, applies defaults to zero-valued options, and starts a background Sweeper.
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
// It is safe to call on a nil Sweeper or more than once.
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
		return Params{}, fmt.Errorf("stale study store cannot be nil")
	}
	if p.Enqueuer == nil {
		return Params{}, fmt.Errorf("delayed enqueuer cannot be nil")
	}
	if p.Interval == 0 {
		p.Interval = DefaultInterval
	}
	if p.StaleThreshold == 0 {
		p.StaleThreshold = DefaultStaleThreshold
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
	if p.Now == nil {
		p.Now = time.Now
	}
	if p.Interval < 0 || p.StaleThreshold < 0 || p.BatchTimeout < 0 {
		return Params{}, fmt.Errorf("sweep durations must be positive")
	}
	if p.PageSize < 0 || p.MaxBatchesPerSweep < 0 {
		return Params{}, fmt.Errorf("sweep page size and batch limit must be positive")
	}
	return p, nil
}

func (s *Sweeper) run(ctx context.Context) {
	ticker := time.NewTicker(s.cfg.Interval)
	defer ticker.Stop()
	for {
		if err := s.sweepOnce(ctx); err != nil && ctx.Err() == nil {
			logging.Warn(ctx, "Study liveness sweep failed", "error", err)
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

func (s *Sweeper) sweepOnce(ctx context.Context) error {
	cutoff := s.cfg.Now().UTC().Add(-s.cfg.StaleThreshold)
	var pageToken string
	for batch := range s.cfg.MaxBatchesPerSweep {
		nextToken, err := s.sweepBatch(ctx, cutoff, pageToken)
		if err != nil {
			sweepsTotal.WithLabelValues(sweepStatusError).Inc()
			return err
		}
		if nextToken == "" {
			sweepsTotal.WithLabelValues(sweepStatusOK).Inc()
			return nil
		}
		pageToken = nextToken
		if batch == s.cfg.MaxBatchesPerSweep-1 {
			logging.Info(ctx, "Study liveness sweep reached batch limit; remaining studies wait for next sweep", "batches", s.cfg.MaxBatchesPerSweep)
		}
	}
	sweepsTotal.WithLabelValues(sweepStatusOK).Inc()
	return nil
}

func (s *Sweeper) sweepBatch(ctx context.Context, cutoff time.Time, pageToken string) (string, error) {
	batchCtx, cancel := context.WithTimeout(ctx, s.cfg.BatchTimeout)
	defer cancel()

	xids, nextToken, err := s.cfg.Store.ListStaleStudies(batchCtx, cutoff, s.cfg.PageSize, pageToken)
	if err != nil {
		return "", fmt.Errorf("failed to list stale studies: %w", err)
	}
	for _, xid := range xids {
		if batchCtx.Err() != nil {
			return "", batchCtx.Err()
		}
		s.handleStaleStudy(batchCtx, xid)
	}
	return nextToken, nil
}

func (s *Sweeper) handleStaleStudy(ctx context.Context, xid int64) {
	name := validator.ConstructExperimentName(xid)
	ctx = logging.WithExperimentName(ctx, name)

	payload, err := protojson.Marshal(&taskpb.StudyReconcilePayload{Experiment: proto.String(name)})
	if err != nil {
		studiesTotal.WithLabelValues(outcomeError).Inc()
		logging.Warn(ctx, "Failed to marshal study reconcile payload during liveness sweep", "error", err)
		return
	}

	dedupKey := strconv.FormatInt(xid, 10)
	lockKey := constants.StudyReconcileLockKeyPrefix + dedupKey
	status, err := s.cfg.Enqueuer.AddDelayedMessageIfIdle(ctx, string(payload), 0, dedupKey, lockKey)
	if err != nil {
		studiesTotal.WithLabelValues(outcomeError).Inc()
		logging.Warn(ctx, "Failed to enqueue stale study reconcile tick", "error", err)
		return
	}
	switch status {
	case redisclient.DelayedEnqueueLocked:
		studiesTotal.WithLabelValues(outcomeLocked).Inc()
	case redisclient.DelayedEnqueueAlreadyDelayed:
		studiesTotal.WithLabelValues(outcomeDeduplicated).Inc()
	case redisclient.DelayedEnqueueAlreadyWaiting:
		studiesTotal.WithLabelValues(outcomeWaiting).Inc()
	case redisclient.DelayedEnqueueEnqueued:
		studiesTotal.WithLabelValues(outcomeEnqueued).Inc()
		logging.Info(ctx, "Enqueued recovery reconcile tick for stale study")
	default:
		studiesTotal.WithLabelValues(outcomeError).Inc()
		logging.Warn(ctx, "Unexpected study liveness enqueue status", "status", string(status))
	}
}
