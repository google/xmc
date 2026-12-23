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

package redisclient

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

func TestDelayedPromoter_ClientGuards(t *testing.T) {
	ctx := context.Background()
	scripterClient, err := NewClient(Config{Addr: "127.0.0.1:0"})
	if err != nil {
		t.Fatalf("NewClient() error = %v", err)
	}
	defer scripterClient.Close()

	var typedNil *redis.Client
	guardTests := []struct {
		name    string
		client  Client
		stream  string
		wantErr string
	}{
		{name: "nil client", client: nil, stream: "test-stream", wantErr: "redis client is nil"},
		{name: "typed nil client", client: typedNil, stream: "test-stream", wantErr: "redis client is nil"},
		{name: "empty stream", client: scripterClient, stream: "", wantErr: "stream name must not be empty"},
		{name: "non-scripter client", client: &fakeRedisClient{}, stream: "test-stream", wantErr: "does not implement redis.Scripter"},
	}
	for _, tc := range guardTests {
		t.Run(tc.name, func(t *testing.T) {
			p := NewDelayedPromoter(tc.client, tc.stream, DelayedPromoterConfig{})
			if _, err := p.promoteOnce(ctx); err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("promoteOnce() error = %v, want substring %q", err, tc.wantErr)
			}
		})
	}
}

func TestDelayedPromoter_StopWait(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	p := NewDelayedPromoter(nil, "test-stream", DelayedPromoterConfig{PollInterval: 5 * time.Millisecond})

	p.Start(ctx)
	// Calling Start twice is a no-op.
	p.Start(ctx)
	time.Sleep(15 * time.Millisecond)
	p.Stop()
	cancel()
	p.Wait()
}
