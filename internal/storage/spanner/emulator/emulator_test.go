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
package emulator

import (
	"context"
	"errors"
	"fmt"
	"net"
	"os"
	"runtime"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	"google.golang.org/api/iterator"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

func tableExists(ctx context.Context, t *testing.T, client *spanner.Client, tableName string) bool {
	t.Helper()
	stmt := spanner.NewStatement("SELECT table_name FROM information_schema.tables WHERE table_catalog = '' and table_schema = '' AND table_name = @tableName")
	stmt.Params["tableName"] = tableName
	iter := client.Single().Query(ctx, stmt)
	defer iter.Stop()
	_, err := iter.Next()
	if err == iterator.Done {
		return false
	}
	if err != nil {
		t.Fatalf("Failed to query INFORMATION_SCHEMA.TABLES for table %s: %v", tableName, err)
	}
	return true
}

func TestEmulatorSetup(t *testing.T) {
	ctx := context.Background()
	xidClient, essClient := Setup(ctx, t)

	// Check XID tables
	xidTables := []string{"Xids"}
	for _, table := range xidTables {
		if !tableExists(ctx, t, xidClient, table) {
			t.Errorf("XID table %s does not exist after setup", table)
		}
	}

	// Check ESS tables
	essTables := []string{"Experiments", "WorkUnits", "Operations", "WorkUnitExecutions"}
	for _, table := range essTables {
		if !tableExists(ctx, t, essClient, table) {
			t.Errorf("ESS table %s does not exist after setup", table)
		}
	}
}

func TestCreateInstance_Concurrent(t *testing.T) {
	ctx := context.Background()
	addr := os.Getenv("SPANNER_EMULATOR_HOST")
	if addr == "" {
		addr = "localhost:9010"
	}
	emu := &Emulator{addr: addr}

	// Run createInstance concurrently in multiple goroutines
	const numGoroutines = 5
	errChan := make(chan error, numGoroutines)
	for i := 0; i < numGoroutines; i++ {
		go func() {
			errChan <- createInstance(ctx, emu)
		}()
	}

	for i := 0; i < numGoroutines; i++ {
		err := <-errChan
		if err != nil {
			t.Errorf("Concurrent createInstance failed: %v", err)
		}
	}
}

type recordingTB struct {
	testing.TB
	fatalMsg string
	failed   bool
}

func (r *recordingTB) Helper() {}

func (r *recordingTB) Fatalf(format string, args ...any) {
	r.failed = true
	r.fatalMsg = fmt.Sprintf(format, args...)
	runtime.Goexit()
}

func closedLocalPort(t *testing.T) string {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("net.Listen failed: %v", err)
	}
	addr := ln.Addr().String()
	if err := ln.Close(); err != nil {
		t.Fatalf("ln.Close failed: %v", err)
	}
	return addr
}

func TestStart_Reachability(t *testing.T) {
	t.Run("reachable_custom_host", func(t *testing.T) {
		ln, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatalf("net.Listen failed: %v", err)
		}
		t.Cleanup(func() { _ = ln.Close() })

		addr := ln.Addr().String()
		t.Setenv("SPANNER_EMULATOR_HOST", addr)

		emu, err := Start(context.Background(), Options{})
		if err != nil {
			t.Fatalf("Start() unexpected error: %v", err)
		}
		if emu.addr != addr {
			t.Errorf("Start() addr = %q, want %q", emu.addr, addr)
		}
	})

	t.Run("unreachable_closed_port", func(t *testing.T) {
		addr := closedLocalPort(t)
		t.Setenv("SPANNER_EMULATOR_HOST", addr)

		start := time.Now()
		emu, err := Start(context.Background(), Options{})
		elapsed := time.Since(start)

		if err == nil {
			t.Fatalf("Start() expected error for closed port %s, got emu=%+v", addr, emu)
		}
		if elapsed >= 3*time.Second {
			t.Errorf("Start() took %v, want < 3s", elapsed)
		}
		for _, want := range []string{
			addr,
			"gcr.io/cloud-spanner-emulator/emulator:1.5.56",
			"SPANNER_EMULATOR_HOST",
		} {
			if !strings.Contains(err.Error(), want) {
				t.Errorf("Start() error %q missing %q", err.Error(), want)
			}
		}
	})

	t.Run("canceled_context", func(t *testing.T) {
		addr := closedLocalPort(t)
		t.Setenv("SPANNER_EMULATOR_HOST", addr)

		ctx, cancel := context.WithCancel(context.Background())
		cancel()

		start := time.Now()
		_, err := Start(ctx, Options{})
		elapsed := time.Since(start)

		if !errors.Is(err, context.Canceled) {
			t.Errorf("Start() error = %v, want errors.Is(err, context.Canceled)", err)
		}
		if elapsed >= 3*time.Second {
			t.Errorf("Start() took %v, want < 3s", elapsed)
		}
	})

	t.Run("unset_env_default_host", func(t *testing.T) {
		t.Setenv("SPANNER_EMULATOR_HOST", "")

		start := time.Now()
		emu, err := Start(context.Background(), Options{})
		elapsed := time.Since(start)

		if elapsed >= 3*time.Second {
			t.Errorf("Start() took %v, want < 3s", elapsed)
		}
		if err != nil {
			if got := os.Getenv("SPANNER_EMULATOR_HOST"); got != "" {
				t.Errorf("Start() mutated SPANNER_EMULATOR_HOST to %q on error", got)
			}
			if !strings.Contains(err.Error(), defaultEmulatorHost) {
				t.Errorf("Start() error %q missing %q", err.Error(), defaultEmulatorHost)
			}
			return
		}
		if emu.addr != defaultEmulatorHost {
			t.Errorf("Start() addr = %q, want %q", emu.addr, defaultEmulatorHost)
		}
		if got := os.Getenv("SPANNER_EMULATOR_HOST"); got != defaultEmulatorHost {
			t.Errorf("SPANNER_EMULATOR_HOST = %q, want %q", got, defaultEmulatorHost)
		}
	})
}

func TestSetup_UnreachableFailsFast(t *testing.T) {
	addr := closedLocalPort(t)
	t.Setenv("SPANNER_EMULATOR_HOST", addr)

	rec := &recordingTB{TB: t}
	done := make(chan struct{})
	start := time.Now()
	go func() {
		defer close(done)
		setup(context.Background(), rec, true)
	}()
	<-done
	elapsed := time.Since(start)

	if !rec.failed {
		t.Fatalf("setup() did not call Fatalf for unreachable host %s", addr)
	}
	if elapsed >= 3*time.Second {
		t.Errorf("setup() took %v, want < 3s", elapsed)
	}
	for _, want := range []string{"failed to start spanner emulator", addr} {
		if !strings.Contains(rec.fatalMsg, want) {
			t.Errorf("setup() fatal message %q missing %q", rec.fatalMsg, want)
		}
	}
}

func TestCreateInstance_StalledEndpointTimeout(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("net.Listen failed: %v", err)
	}
	t.Cleanup(func() { _ = ln.Close() })

	// Accept connections and hold them open without speaking HTTP/2 to simulate a stalled endpoint.
	accepted := make(chan net.Conn, 8)
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			accepted <- conn
		}
	}()
	t.Cleanup(func() {
		_ = ln.Close()
		close(accepted)
		for c := range accepted {
			_ = c.Close()
		}
	})

	origTimeout := instanceSetupTimeout
	instanceSetupTimeout = 250 * time.Millisecond
	t.Cleanup(func() { instanceSetupTimeout = origTimeout })

	start := time.Now()
	err = createInstance(context.Background(), &Emulator{addr: ln.Addr().String()})
	elapsed := time.Since(start)

	if err == nil {
		t.Fatal("createInstance() expected deadline error on stalled endpoint, got nil")
	}
	if !errors.Is(err, context.DeadlineExceeded) && status.Code(err) != codes.DeadlineExceeded {
		t.Errorf("createInstance() error = %v, want DeadlineExceeded", err)
	}
	if elapsed >= 3*time.Second {
		t.Errorf("createInstance() took %v, want < 3s", elapsed)
	}
}
