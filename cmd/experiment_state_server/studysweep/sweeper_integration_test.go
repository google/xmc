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

package studysweep

import (
	"context"
	"fmt"
	"os"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus/testutil"
	"github.com/redis/go-redis/v9"
	"github.com/testcontainers/testcontainers-go"
	"github.com/testcontainers/testcontainers-go/wait"
	"xmanager_cloud/internal/kubernetes/common/constants"
	"xmanager_cloud/internal/task_queue_redis/redisclient"
)

const (
	redisTestAddrEnv = "REDIS_TEST_ADDR"
	redisImage       = "redis:6-alpine"
	redisPort        = "6379/tcp"
)

var sharedRedisAddr = sync.OnceValues(startRedisServer)

func startRedisServer() (string, error) {
	if addr := strings.TrimSpace(os.Getenv(redisTestAddrEnv)); addr != "" {
		return addr, nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()
	c, err := testcontainers.GenericContainer(ctx, testcontainers.GenericContainerRequest{
		ContainerRequest: testcontainers.ContainerRequest{
			Image:        redisImage,
			ExposedPorts: []string{redisPort},
			WaitingFor:   wait.ForLog("Ready to accept connections"),
		},
		Started: true,
	})
	if err != nil {
		return "", err
	}
	host, err := c.Host(ctx)
	if err != nil {
		return "", err
	}
	port, err := c.MappedPort(ctx, redisPort)
	if err != nil {
		return "", err
	}
	return fmt.Sprintf("%s:%s", host, port.Port()), nil
}

func setupRealRedis(t *testing.T) (*redis.Client, string) {
	t.Helper()
	addr, err := sharedRedisAddr()
	if err != nil {
		t.Fatalf("failed to start real-Redis container: %v", err)
	}
	client := redis.NewClient(&redis.Options{Addr: addr})
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := client.FlushAll(ctx).Err(); err != nil {
		_ = client.Close()
		t.Fatalf("FlushAll() failed: %v", err)
	}
	t.Cleanup(func() {
		_ = client.Close()
	})
	return client, addr
}

func newIntegrationSweeper(t *testing.T, client *redis.Client, store StaleStudyStore, stream string) *Sweeper {
	t.Helper()
	enq := redisclient.NewDelayedPublisherWithClient(client, stream)
	cfg, err := normalizeParams(Params{
		Store:    store,
		Enqueuer: enq,
	})
	if err != nil {
		t.Fatalf("normalizeParams() failed: %v", err)
	}
	return &Sweeper{cfg: cfg}
}

type staticStore struct {
	xids []int64
}

func (s *staticStore) ListStaleStudies(_ context.Context, _ time.Time, _ int, _ string) ([]int64, string, error) {
	return s.xids, "", nil
}

func pollRedis(ctx context.Context, t *testing.T, desc string, fn func(context.Context) (bool, error)) {
	t.Helper()
	waitCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	for {
		done, err := fn(waitCtx)
		if err != nil {
			t.Fatalf("%s failed: %v", desc, err)
		}
		if done {
			return
		}
		select {
		case <-waitCtx.Done():
			t.Fatalf("timed out waiting for %s", desc)
		case <-time.After(10 * time.Millisecond):
		}
	}
}

func waitForKeyAbsent(ctx context.Context, t *testing.T, client *redis.Client, key string) {
	t.Helper()
	pollRedis(ctx, t, "expiry of "+key, func(c context.Context) (bool, error) {
		n, err := client.Exists(c, key).Result()
		return n == 0, err
	})
}

func waitForStreamLen(ctx context.Context, t *testing.T, client *redis.Client, stream string, want int64) {
	t.Helper()
	pollRedis(ctx, t, fmt.Sprintf("stream %s len >= %d", stream, want), func(c context.Context) (bool, error) {
		got, err := client.XLen(c, stream).Result()
		return got >= want, err
	})
}

func startTestPromoter(ctx context.Context, t *testing.T, client *redis.Client, stream string, waitingTTL time.Duration) {
	t.Helper()
	p := redisclient.NewDelayedPromoter(client, stream, redisclient.DelayedPromoterConfig{
		PollInterval: 20 * time.Millisecond,
		WaitingTTL:   waitingTTL,
	})
	p.Start(ctx)
	t.Cleanup(func() {
		p.Stop()
		p.Wait()
	})
}

func seedPromotedTicks(ctx context.Context, t *testing.T, client *redis.Client, stream string, xids ...int64) *redisclient.DelayedPublisherClient {
	t.Helper()
	pub := redisclient.NewDelayedPublisherWithClient(client, stream)
	for _, xid := range xids {
		payload := fmt.Sprintf(`{"experiment":"experiments/%d"}`, xid)
		if ok, err := pub.AddDelayedMessage(ctx, payload, 0, strconv.FormatInt(xid, 10)); err != nil || !ok {
			t.Fatalf("AddDelayedMessage(%d) = (%v, %v), want (true, nil)", xid, ok, err)
		}
	}
	waitForStreamLen(ctx, t, client, stream, int64(len(xids)))
	return pub
}

func assertStudyOutcomeDelta(t *testing.T, outcome string, before, want float64) {
	t.Helper()
	if got := testutil.ToFloat64(studiesTotal.WithLabelValues(outcome)) - before; got != want {
		t.Errorf("studies_total{%s} delta = %v, want %v", outcome, got, want)
	}
}

func TestSweeper_RealRedis_LockSkipsAndRecoversAfterExpiry(t *testing.T) {
	client, _ := setupRealRedis(t)
	ctx := context.Background()
	stream := constants.RedisStudyReconcileStream
	const xid = int64(701)

	lockKey := constants.StudyReconcileLockKeyPrefix + strconv.FormatInt(xid, 10)
	if err := client.Set(ctx, lockKey, "worker-token", 30*time.Second).Err(); err != nil {
		t.Fatalf("SET lock key failed: %v", err)
	}

	store := &staticStore{xids: []int64{xid}}
	s := newIntegrationSweeper(t, client, store, stream)

	// While lock is held (simulating an in-flight reconcile), sweeper skips without enqueueing.
	beforeLocked := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeLocked))
	beforeEnq := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeEnqueued))
	if err := s.sweepOnce(ctx); err != nil {
		t.Fatalf("sweepOnce(locked) failed: %v", err)
	}
	assertStudyOutcomeDelta(t, outcomeLocked, beforeLocked, 1)
	zsetKey := "delayed:" + stream + ":zset"
	if card, err := client.ZCard(ctx, zsetKey).Result(); err != nil || card != 0 {
		t.Fatalf("ZCard while locked = (%d, %v), want (0, nil)", card, err)
	}

	// Simulate pod crash: shorten lock TTL and wait for it to expire, then sweep recovers.
	if err := client.PExpire(ctx, lockKey, 150*time.Millisecond).Err(); err != nil {
		t.Fatalf("PExpire(lock) failed: %v", err)
	}
	waitForKeyAbsent(ctx, t, client, lockKey)

	if err := s.sweepOnce(ctx); err != nil {
		t.Fatalf("sweepOnce(after expiry) failed: %v", err)
	}
	assertStudyOutcomeDelta(t, outcomeEnqueued, beforeEnq, 1)
	if card, err := client.ZCard(ctx, zsetKey).Result(); err != nil || card != 1 {
		t.Fatalf("ZCard after expiry = (%d, %v), want (1, nil)", card, err)
	}
}

func TestSweeper_RealRedis_PreservesPostponedRetry(t *testing.T) {
	client, _ := setupRealRedis(t)
	ctx := context.Background()
	stream := constants.RedisStudyReconcileStream
	const xid = int64(702)
	dedupKey := strconv.FormatInt(xid, 10)

	// Study controller postponed retry to 75s on lease-release failure.
	delayed := redisclient.NewDelayedPublisherWithClient(client, stream)
	ok, err := delayed.PostponeDelayedMessage(ctx, `{"experiment":"experiments/702"}`, 75*time.Second, dedupKey)
	if err != nil || !ok {
		t.Fatalf("PostponeDelayedMessage() = (%v, %v), want (true, nil)", ok, err)
	}
	zsetKey := "delayed:" + stream + ":zset"
	origScore, err := client.ZScore(ctx, zsetKey, dedupKey).Result()
	if err != nil {
		t.Fatalf("ZScore() before sweep failed: %v", err)
	}

	store := &staticStore{xids: []int64{xid}}
	s := newIntegrationSweeper(t, client, store, stream)

	beforeDedup := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeDeduplicated))
	if err := s.sweepOnce(ctx); err != nil {
		t.Fatalf("sweepOnce() failed: %v", err)
	}
	assertStudyOutcomeDelta(t, outcomeDeduplicated, beforeDedup, 1)
	afterScore, err := client.ZScore(ctx, zsetKey, dedupKey).Result()
	if err != nil {
		t.Fatalf("ZScore() after sweep failed: %v", err)
	}
	if afterScore != origScore {
		t.Errorf("postponed retry ZSET score changed: got %v, want %v", afterScore, origScore)
	}
}

func TestSweeper_RealRedis_ConcurrentReplicasDeduplicate(t *testing.T) {
	client, _ := setupRealRedis(t)
	ctx := context.Background()
	stream := constants.RedisStudyReconcileStream
	const xid = int64(703)

	s1 := newIntegrationSweeper(t, client, &staticStore{xids: []int64{xid}}, stream)
	s2 := newIntegrationSweeper(t, client, &staticStore{xids: []int64{xid}}, stream)

	beforeEnq := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeEnqueued))
	beforeDedup := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeDeduplicated))

	var wg sync.WaitGroup
	errs := make(chan error, 2)
	for _, s := range []*Sweeper{s1, s2} {
		wg.Add(1)
		go func(sw *Sweeper) {
			defer wg.Done()
			errs <- sw.sweepOnce(ctx)
		}(s)
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		if err != nil {
			t.Fatalf("concurrent sweepOnce() failed: %v", err)
		}
	}

	assertStudyOutcomeDelta(t, outcomeEnqueued, beforeEnq, 1)
	assertStudyOutcomeDelta(t, outcomeDeduplicated, beforeDedup, 1)
}

func TestSweeper_RealRedis_NoTerminalReschedule(t *testing.T) {
	client, _ := setupRealRedis(t)
	ctx := context.Background()
	stream := constants.RedisStudyReconcileStream

	// Storage returns no stale studies (e.g., INACTIVE + study_finalization_pending = false excluded).
	s := newIntegrationSweeper(t, client, &staticStore{}, stream)
	if err := s.sweepOnce(ctx); err != nil {
		t.Fatalf("sweepOnce() failed: %v", err)
	}
	zsetKey := "delayed:" + stream + ":zset"
	if card, err := client.ZCard(ctx, zsetKey).Result(); err != nil || card != 0 {
		t.Fatalf("ZCard with no stale studies = (%d, %v), want (0, nil)", card, err)
	}
}

func TestSweeper_RealRedis_BacklogWithThreeConcurrentSweepersDoesNotGrow(t *testing.T) {
	client, _ := setupRealRedis(t)
	ctx := context.Background()
	stream := constants.RedisStudyReconcileStream
	xids := []int64{801, 802, 803, 804, 805}

	startTestPromoter(ctx, t, client, stream, 30*time.Second)
	seedPromotedTicks(ctx, t, client, stream, xids...)

	sweepers := []*Sweeper{
		newIntegrationSweeper(t, client, &staticStore{xids: xids}, stream),
		newIntegrationSweeper(t, client, &staticStore{xids: xids}, stream),
		newIntegrationSweeper(t, client, &staticStore{xids: xids}, stream),
	}
	beforeEnq := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeEnqueued))
	beforeWaiting := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeWaiting))

	// Run 5 rounds of 3 concurrent sweepers while all 5 studies appear stale and wait in the stream.
	for range 5 {
		var wg sync.WaitGroup
		for _, sw := range sweepers {
			wg.Add(1)
			go func(s *Sweeper) {
				defer wg.Done()
				if err := s.sweepOnce(ctx); err != nil {
					t.Errorf("concurrent sweepOnce() failed: %v", err)
				}
			}(sw)
		}
		wg.Wait()
	}

	assertStudyOutcomeDelta(t, outcomeEnqueued, beforeEnq, 0)
	assertStudyOutcomeDelta(t, outcomeWaiting, beforeWaiting, float64(5*len(sweepers)*len(xids)))

	entries, err := client.XRange(ctx, stream, "-", "+").Result()
	if err != nil || len(entries) != len(xids) {
		t.Fatalf("XRange() len = (%d, %v), want (%d, nil)", len(entries), err, len(xids))
	}
	seen := make(map[string]int, len(xids))
	for _, entry := range entries {
		data, _ := entry.Values["data"].(string)
		if seen[data]++; seen[data] > 1 {
			t.Errorf("duplicate waiting tick in stream for payload %s (count=%d)", data, seen[data])
		}
	}
}

func TestSweeper_RealRedis_WaitingMarkerExpiryAndWorkerCrash(t *testing.T) {
	t.Run("waiting_marker_expiry_recovers", func(t *testing.T) {
		client, _ := setupRealRedis(t)
		ctx, stream, xid := context.Background(), constants.RedisStudyReconcileStream, int64(810)
		startTestPromoter(ctx, t, client, stream, 250*time.Millisecond)
		seedPromotedTicks(ctx, t, client, stream, xid)

		s := newIntegrationSweeper(t, client, &staticStore{xids: []int64{xid}}, stream)
		beforeWaiting := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeWaiting))
		beforeEnq := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeEnqueued))
		if err := s.sweepOnce(ctx); err != nil {
			t.Fatalf("sweepOnce(before expiry) failed: %v", err)
		}
		assertStudyOutcomeDelta(t, outcomeWaiting, beforeWaiting, 1)

		waitForKeyAbsent(ctx, t, client, "delayed:"+stream+":waiting:810")
		if err := s.sweepOnce(ctx); err != nil {
			t.Fatalf("sweepOnce(after expiry) failed: %v", err)
		}
		assertStudyOutcomeDelta(t, outcomeEnqueued, beforeEnq, 1)
	})

	t.Run("worker_crash_after_taking_tick_recovers_on_lock_expiry", func(t *testing.T) {
		client, _ := setupRealRedis(t)
		ctx, stream, xid := context.Background(), constants.RedisStudyReconcileStream, int64(820)
		lockKey := constants.StudyReconcileLockKeyPrefix + "820"

		// Long WaitingTTL (10m) proves recovery happens via ClearWaiting + lock expiry.
		startTestPromoter(ctx, t, client, stream, 10*time.Minute)
		pub := seedPromotedTicks(ctx, t, client, stream, xid)
		if err := client.Set(ctx, lockKey, "crashed-worker", 200*time.Millisecond).Err(); err != nil {
			t.Fatalf("SET lockKey failed: %v", err)
		}
		if err := pub.ClearWaiting(ctx, "820"); err != nil {
			t.Fatalf("ClearWaiting() failed: %v", err)
		}

		s := newIntegrationSweeper(t, client, &staticStore{xids: []int64{xid}}, stream)
		beforeLocked := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeLocked))
		beforeEnq := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeEnqueued))
		if err := s.sweepOnce(ctx); err != nil {
			t.Fatalf("sweepOnce(locked) failed: %v", err)
		}
		assertStudyOutcomeDelta(t, outcomeLocked, beforeLocked, 1)

		waitForKeyAbsent(ctx, t, client, lockKey)
		if err := s.sweepOnce(ctx); err != nil {
			t.Fatalf("sweepOnce(after lock expiry) failed: %v", err)
		}
		assertStudyOutcomeDelta(t, outcomeEnqueued, beforeEnq, 1)
	})

	t.Run("old_controller_without_waiting_marker", func(t *testing.T) {
		client, _ := setupRealRedis(t)
		ctx, stream, xid := context.Background(), constants.RedisStudyReconcileStream, int64(830)
		lockKey := constants.StudyReconcileLockKeyPrefix + "830"

		s := newIntegrationSweeper(t, client, &staticStore{xids: []int64{xid}}, stream)
		beforeLocked := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeLocked))
		beforeEnq := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeEnqueued))
		beforeDedup := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeDeduplicated))

		if err := client.Set(ctx, lockKey, "old-worker", 30*time.Second).Err(); err != nil {
			t.Fatalf("SET lockKey failed: %v", err)
		}
		if err := s.sweepOnce(ctx); err != nil {
			t.Fatalf("sweepOnce(locked) failed: %v", err)
		}
		assertStudyOutcomeDelta(t, outcomeLocked, beforeLocked, 1)

		_ = client.Del(ctx, lockKey).Err()
		if err := s.sweepOnce(ctx); err != nil {
			t.Fatalf("sweepOnce(idle) failed: %v", err)
		}
		if err := s.sweepOnce(ctx); err != nil {
			t.Fatalf("sweepOnce(dedup) failed: %v", err)
		}
		assertStudyOutcomeDelta(t, outcomeEnqueued, beforeEnq, 1)
		assertStudyOutcomeDelta(t, outcomeDeduplicated, beforeDedup, 1)
	})
}
