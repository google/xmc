// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package main

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"database/sql"
	"errors"
	"io"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/golang-migrate/migrate/v4"
	"github.com/google/go-cmp/cmp"
	"xmanager_cloud/internal/storage/migrations"
	postgrestest "xmanager_cloud/internal/storage/postgres/testing"
)

// newTestDatabase creates an empty database on the shared postgrestest server, dropped when the
// test completes, and returns its DSN.
func newTestDatabase(t *testing.T) string {
	t.Helper()
	_, dsn := postgrestest.NewEmptyDatabase(t.Context(), t)
	return dsn
}

// applySchema runs the full ../schema/<migrationsDir>-schema.sql on the database at dsn without
// initializing schema_migrations.
func applySchema(ctx context.Context, t *testing.T, dsn, migrationsDir string) {
	t.Helper()
	ddl, err := os.ReadFile(filepath.Join("..", "schema", migrationsDir+"-schema.sql"))
	if err != nil {
		t.Fatalf("failed to read %s schema: %v", migrationsDir, err)
	}
	db, err := sql.Open("postgres", dsn)
	if err != nil {
		t.Fatalf("sql.Open: %v", err)
	}
	defer db.Close()
	if _, err := db.ExecContext(ctx, string(ddl)); err != nil {
		t.Fatalf("failed to apply %s schema: %v", migrationsDir, err)
	}
}

func intPtr(v int) *int {
	return &v
}

func TestIsDatabaseEmpty(t *testing.T) {
	ctx := t.Context()

	dsn := newTestDatabase(t)
	db, err := sql.Open("postgres", dsn)
	if err != nil {
		t.Fatalf("sql.Open: %v", err)
	}
	t.Cleanup(func() { _ = db.Close() })

	empty, err := isDatabaseEmpty(ctx, db)
	if err != nil || !empty {
		t.Fatalf("isDatabaseEmpty(empty db) = (%v, %v), want (true, nil)", empty, err)
	}

	if _, err := db.ExecContext(ctx, "CREATE TABLE schema_migrations (version bigint not null primary key, dirty boolean not null)"); err != nil {
		t.Fatalf("failed to create schema_migrations: %v", err)
	}
	empty, err = isDatabaseEmpty(ctx, db)
	if err != nil || !empty {
		t.Fatalf("isDatabaseEmpty(only schema_migrations) = (%v, %v), want (true, nil)", empty, err)
	}

	if _, err := db.ExecContext(ctx, "CREATE TABLE experiments (experiment_id bigint primary key)"); err != nil {
		t.Fatalf("failed to create experiments table: %v", err)
	}
	empty, err = isDatabaseEmpty(ctx, db)
	if err != nil || empty {
		t.Fatalf("isDatabaseEmpty(with user table) = (%v, %v), want (false, nil)", empty, err)
	}
}

func TestIsDatabaseEmpty_CustomSearchPath(t *testing.T) {
	ctx := t.Context()

	dsn := newTestDatabase(t)
	db, err := sql.Open("postgres", dsn+"&search_path=custom_schema")
	if err != nil {
		t.Fatalf("sql.Open: %v", err)
	}
	t.Cleanup(func() { _ = db.Close() })

	if _, err := db.ExecContext(ctx, "CREATE SCHEMA custom_schema; CREATE TABLE custom_schema.experiments (experiment_id bigint primary key)"); err != nil {
		t.Fatalf("failed to create custom_schema table: %v", err)
	}
	empty, err := isDatabaseEmpty(ctx, db)
	if err != nil || empty {
		t.Fatalf("isDatabaseEmpty(custom_schema with user table) = (%v, %v), want (false, nil)", empty, err)
	}
}

func TestRun(t *testing.T) {
	ctx := t.Context()
	schemas := []string{schemaESS, schemaXID}

	t.Run("Unsupported", func(t *testing.T) {
		for _, schema := range schemas {
			t.Run(schema, func(t *testing.T) {
				cfg := &config{
					dsn:           newTestDatabase(t),
					migrationsDir: schema,
					command:       "unknown",
				}
				if err := run(ctx, cfg); err == nil {
					t.Errorf("run(unknown) succeeded for %s, want error", schema)
				}
			})
		}
	})

	t.Run("Version", func(t *testing.T) {
		for _, schema := range schemas {
			t.Run(schema, func(t *testing.T) {
				cfg := &config{
					dsn:           newTestDatabase(t),
					migrationsDir: schema,
					command:       migrations.VersionCmd,
				}
				if err := run(ctx, cfg); err != nil {
					t.Fatalf("run(version) failed: %v", err)
				}
				verifyRunnerVersion(ctx, t, cfg, -1)
			})
		}
	})

	t.Run("Force", func(t *testing.T) {
		for _, schema := range schemas {
			t.Run(schema, func(t *testing.T) {
				runForceSubtests(ctx, t, schema)
			})
		}
	})

	t.Run("Up_MigrationsNotInitialized", func(t *testing.T) {
		for _, schema := range schemas {
			t.Run(schema, func(t *testing.T) {
				runUpUninitializedTest(ctx, t, schema)
			})
		}
	})

	t.Run("Up", func(t *testing.T) {
		for _, schema := range schemas {
			t.Run(schema, func(t *testing.T) {
				cfg := &config{
					dsn:           newTestDatabase(t),
					migrationsDir: schema,
					command:       migrations.UpCmd,
				}
				if err := run(ctx, cfg); err != nil {
					t.Fatalf("run(up) failed: %v", err)
				}
				if err := run(ctx, cfg); err != nil {
					t.Errorf("run(up) second time failed: %v", err)
				}
			})
		}
	})

	t.Run("Down", func(t *testing.T) {
		for _, schema := range schemas {
			t.Run(schema, func(t *testing.T) {
				runDownBaselineTest(ctx, t, schema)
			})
		}
	})

	t.Run("Init", func(t *testing.T) {
		for _, schema := range schemas {
			t.Run(schema, func(t *testing.T) {
				runInitTest(ctx, t, schema)
			})
		}
	})
}

func runForceSubtests(ctx context.Context, t *testing.T, schema string) {
	t.Helper()
	forceTests := []struct {
		name        string
		arg         *int
		wantErr     bool
		wantVersion int
		errContains string
	}{
		{
			name:        "valid version",
			arg:         intPtr(5),
			wantVersion: 5,
		},
		{
			name:        "reset version",
			arg:         intPtr(-1),
			wantVersion: -1,
		},
		{
			name:        "nil arg",
			arg:         nil,
			wantErr:     true,
			errContains: "missing argument for force command",
		},
	}

	dsn := newTestDatabase(t)
	for _, ft := range forceTests {
		t.Run(ft.name, func(t *testing.T) {
			cfg := &config{
				dsn:           dsn,
				migrationsDir: schema,
				command:       migrations.ForceCmd,
				arg:           ft.arg,
			}
			err := run(ctx, cfg)
			if (err != nil) != ft.wantErr {
				t.Fatalf("run(force) error = %v, wantErr %v", err, ft.wantErr)
			}
			if ft.wantErr {
				if !strings.Contains(err.Error(), ft.errContains) {
					t.Errorf("run(force) error = %v, want substring %q", err, ft.errContains)
				}
				return
			}
			verifyRunnerVersion(ctx, t, cfg, ft.wantVersion)
		})
	}
}

func verifyRunnerVersion(ctx context.Context, t *testing.T, cfg *config, wantVersion int) {
	t.Helper()
	r, err := newRunner(ctx, cfg)
	if err != nil {
		t.Fatalf("newRunner() failed: %v", err)
	}
	defer r.Close()

	v, dirty, err := r.Version()
	if wantVersion == -1 {
		if !errors.Is(err, migrate.ErrNilVersion) {
			t.Errorf("Version() error = %v, want %v", err, migrate.ErrNilVersion)
		}
		return
	}
	if err != nil {
		t.Fatalf("Version() failed: %v", err)
	}
	if int(v) != wantVersion {
		t.Errorf("Version() = %d, want %d", v, wantVersion)
	}
	if dirty {
		t.Errorf("Version() dirty = true, want false")
	}
}

func runUpUninitializedTest(ctx context.Context, t *testing.T, schema string) {
	t.Helper()
	dsn := newTestDatabase(t)
	applySchema(ctx, t, dsn, schema)

	cfg := &config{
		dsn:           dsn,
		migrationsDir: schema,
		command:       migrations.UpCmd,
	}
	verifyRunnerVersion(ctx, t, cfg, -1)

	err := run(ctx, cfg)
	if err == nil || !strings.Contains(err.Error(), "schema migrations table is not yet initialized") {
		t.Fatalf("run(up) on non-empty uninitialized DB = %v, want uninitialized error", err)
	}
	verifyRunnerVersion(ctx, t, cfg, -1)
}

func runDownBaselineTest(ctx context.Context, t *testing.T, schema string) {
	t.Helper()
	dsn := newTestDatabase(t)
	cfg := &config{
		dsn:           dsn,
		migrationsDir: schema,
		command:       migrations.UpCmd,
	}
	if err := run(ctx, cfg); err != nil {
		t.Fatalf("run(up) failed: %v", err)
	}

	r, err := newRunner(ctx, cfg)
	if err != nil {
		t.Fatalf("newRunner() failed: %v", err)
	}
	defer r.Close()
	r.Stdin = strings.NewReader("y\n")
	var stdout bytes.Buffer
	r.Stdout = &stdout

	vBefore, _, err := r.Version()
	if err != nil {
		t.Fatalf("Version() before down failed: %v", err)
	}
	if err := r.ExecCommand(ctx, migrations.DownCmd, intPtr(1)); err != nil {
		t.Fatalf("ExecCommand(down, 1) failed: %v", err)
	}

	vAfter, _, err := r.Version()
	if err != nil && !errors.Is(err, migrate.ErrNilVersion) {
		t.Fatalf("Version() after down failed: %v", err)
	}
	if errors.Is(err, migrate.ErrNilVersion) {
		assertDatabaseEmptyState(ctx, t, dsn, true)
	} else {
		if vAfter >= vBefore {
			t.Errorf("%s: Version() after down = %d, want < %d", schema, vAfter, vBefore)
		}
		assertDatabaseEmptyState(ctx, t, dsn, false)
	}
}

func assertDatabaseEmptyState(ctx context.Context, t *testing.T, dsn string, wantEmpty bool) {
	t.Helper()
	db, err := sql.Open("postgres", dsn)
	if err != nil {
		t.Fatalf("sql.Open: %v", err)
	}
	defer db.Close()

	empty, err := isDatabaseEmpty(ctx, db)
	if err != nil {
		t.Fatalf("isDatabaseEmpty failed: %v", err)
	}
	if empty != wantEmpty {
		t.Errorf("isDatabaseEmpty() = %v, want %v", empty, wantEmpty)
	}
}

func runInitTest(ctx context.Context, t *testing.T, schema string) {
	t.Helper()
	cfg := &config{
		dsn:           newTestDatabase(t),
		migrationsDir: schema,
		command:       migrations.InitCmd,
	}
	if err := run(ctx, cfg); err != nil {
		t.Fatalf("run(init) failed: %v", err)
	}

	r, err := newRunner(ctx, cfg)
	if err != nil {
		t.Fatalf("newRunner() failed: %v", err)
	}
	defer r.Close()

	versionAfterInit, dirty, err := r.Version()
	if err != nil {
		t.Fatalf("Version() after init failed: %v", err)
	}
	if dirty {
		t.Errorf("Version() dirty = true, want false")
	}

	// Init sets the version to the latest migration, so up is a no-op.
	cfg.command = migrations.UpCmd
	if err := run(ctx, cfg); err != nil {
		t.Fatalf("run(up) after init failed: %v", err)
	}
	versionAfterUp, dirtyAfterUp, err := r.Version()
	if err != nil {
		t.Fatalf("Version() after up failed: %v", err)
	}
	if versionAfterUp != versionAfterInit {
		t.Errorf("Version() after up = %d, want %d", versionAfterUp, versionAfterInit)
	}
	if dirtyAfterUp {
		t.Errorf("Version() dirty after up = true, want false")
	}
}

func TestRun_Validation(t *testing.T) {
	ctx := t.Context()
	baseCfg := config{
		dsn:           "postgres://postgres:postgres@localhost:5432/postgres?sslmode=disable",
		migrationsDir: schemaESS,
		command:       migrations.UpCmd,
	}

	tests := []struct {
		name    string
		mutator func(*config)
	}{
		{"missing migrations_dir", func(c *config) { c.migrationsDir = "" }},
		{"unknown migrations_dir", func(c *config) { c.migrationsDir = "invalid" }},
		{"missing command", func(c *config) { c.command = "" }},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			cfg := baseCfg
			tc.mutator(&cfg)
			if err := run(ctx, &cfg); err == nil {
				t.Errorf("run() with %s: expected error, got nil", tc.name)
			}
		})
	}
}

func TestParseConfig(t *testing.T) {
	const envDSN = "postgres://env-user@env-host:5433/env-db"
	const flagDSN = "postgres://flag-user@flag-host/flag-db"
	t.Setenv("POSTGRES_DSN", envDSN)

	tests := []struct {
		name    string
		args    []string
		want    *config
		wantErr bool
	}{
		{
			name: "normalizes names and falls back to POSTGRES_DSN",
			args: []string{"--migrations_dir=ESS", "--command=UP", "2"},
			want: &config{dsn: envDSN, migrationsDir: schemaESS, command: migrations.UpCmd, arg: intPtr(2)},
		},
		{
			name: "flag overrides POSTGRES_DSN and parses connect_timeout",
			args: []string{"--postgres_dsn=" + flagDSN, "--migrations_dir=xid", "--command=version", "--connect_timeout=90s"},
			want: &config{dsn: flagDSN, migrationsDir: schemaXID, command: migrations.VersionCmd, connectTimeout: 90 * time.Second},
		},
		{
			name: "create takes a migration name",
			args: []string{"--migrations_dir=ess", "--command=create", "add_index"},
			want: &config{dsn: envDSN, migrationsDir: schemaESS, command: migrations.CreateCmd, migrationName: "add_index"},
		},
		{name: "non-integer argument", args: []string{"--command=up", "not_an_int"}, wantErr: true},
		{name: "too many arguments", args: []string{"--command=up", "1", "2"}, wantErr: true},
		{name: "unknown flag", args: []string{"--unknown_flag"}, wantErr: true},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got, err := parseConfig(tc.args)
			if (err != nil) != tc.wantErr {
				t.Fatalf("parseConfig(%q) error = %v, wantErr %v", tc.args, err, tc.wantErr)
			}
			if diff := cmp.Diff(tc.want, got, cmp.AllowUnexported(config{})); diff != "" {
				t.Errorf("parseConfig(%q) mismatch (-want +got):\n%s", tc.args, diff)
			}
		})
	}
}

func setPostgresDBConfigEnv(t *testing.T) {
	t.Helper()
	t.Setenv("DB_BACKEND", "postgres")
	t.Setenv("POSTGRES_HOST", "db.example.internal")
	t.Setenv("POSTGRES_PORT", "5432")
	t.Setenv("POSTGRES_USER", "xmc")
	t.Setenv("POSTGRES_PASSWORD", "secret")
	t.Setenv("POSTGRES_ESS_DATABASE", "xmc_ess")
	t.Setenv("POSTGRES_XID_DATABASE", "xmc_xid")
	t.Setenv("POSTGRES_SSLMODE", "disable")
}

func TestResolveDSN(t *testing.T) {
	t.Run("explicit dsn overrides dbconfig", func(t *testing.T) {
		t.Setenv("DB_BACKEND", "spanner")
		got, err := resolveDSN(&config{dsn: " postgres://explicit/db ", migrationsDir: schemaESS})
		if err != nil || got != "postgres://explicit/db" {
			t.Fatalf("resolveDSN() = (%q, %v), want (%q, nil)", got, err, "postgres://explicit/db")
		}
	})

	t.Run("dbconfig fallback for ess and xid", func(t *testing.T) {
		setPostgresDBConfigEnv(t)
		essDSN, err := resolveDSN(&config{migrationsDir: schemaESS})
		if err != nil || essDSN != "postgres://xmc:secret@db.example.internal:5432/xmc_ess?sslmode=disable" {
			t.Fatalf("resolveDSN(ess) = (%q, %v)", essDSN, err)
		}
		xidDSN, err := resolveDSN(&config{migrationsDir: schemaXID})
		if err != nil || xidDSN != "postgres://xmc:secret@db.example.internal:5432/xmc_xid?sslmode=disable" {
			t.Fatalf("resolveDSN(xid) = (%q, %v)", xidDSN, err)
		}
	})

	t.Run("rejects spanner or unset DB_BACKEND", func(t *testing.T) {
		t.Setenv("DB_BACKEND", "")
		if _, err := resolveDSN(&config{migrationsDir: schemaESS}); err == nil || !strings.Contains(err.Error(), "DB_BACKEND") {
			t.Fatalf("resolveDSN(unset DB_BACKEND) error = %v, want DB_BACKEND error", err)
		}
		t.Setenv("DB_BACKEND", "spanner")
		if _, err := resolveDSN(&config{migrationsDir: schemaXID}); err == nil || !strings.Contains(err.Error(), "DB_BACKEND") {
			t.Fatalf("resolveDSN(spanner DB_BACKEND) error = %v, want DB_BACKEND error", err)
		}
	})

	t.Run("propagates dbconfig load and missing field errors", func(t *testing.T) {
		t.Setenv("DB_BACKEND", "invalid")
		if _, err := resolveDSN(&config{migrationsDir: schemaESS}); err == nil {
			t.Fatal("resolveDSN(invalid DB_BACKEND) succeeded, want error")
		}
		t.Setenv("DB_BACKEND", "postgres")
		t.Setenv("POSTGRES_HOST", "")
		if _, err := resolveDSN(&config{migrationsDir: schemaESS}); err == nil || !strings.Contains(err.Error(), "POSTGRES_HOST") {
			t.Fatalf("resolveDSN(missing POSTGRES_HOST) error = %v, want POSTGRES_HOST error", err)
		}
	})
}

func TestPingWithRetry(t *testing.T) {
	ctx := t.Context()
	boom := errors.New("connection refused")

	t.Run("zero timeout fails immediately without retry", func(t *testing.T) {
		calls := 0
		err := pingWithRetry(ctx, func(context.Context) error {
			calls++
			return boom
		}, 0)
		if !errors.Is(err, boom) || calls != 1 {
			t.Fatalf("pingWithRetry(timeout=0) = %v (calls=%d), want %v (calls=1)", err, calls, boom)
		}
	})

	t.Run("retries transient error with capped exponential backoff until success", func(t *testing.T) {
		calls := 0
		var gotBackoffs []time.Duration
		err := pingWithRetryBackoff(
			ctx,
			func(context.Context) error {
				calls++
				if calls < 5 {
					return boom
				}
				return nil
			},
			time.Minute,
			500*time.Millisecond,
			2*time.Second,
			func(_ context.Context, d time.Duration) error {
				gotBackoffs = append(gotBackoffs, d)
				return nil
			},
		)
		if err != nil || calls != 5 {
			t.Fatalf("pingWithRetryBackoff(transient) = %v (calls=%d), want nil (calls=5)", err, calls)
		}
		wantBackoffs := []time.Duration{
			500 * time.Millisecond,
			1 * time.Second,
			2 * time.Second,
			2 * time.Second,
		}
		if diff := cmp.Diff(wantBackoffs, gotBackoffs); diff != "" {
			t.Fatalf("backoff durations mismatch (-want +got):\n%s", diff)
		}
	})

	t.Run("stops and returns last error when timeout expires", func(t *testing.T) {
		calls := 0
		err := pingWithRetryBackoff(
			ctx,
			func(context.Context) error {
				calls++
				return boom
			},
			time.Minute,
			500*time.Millisecond,
			5*time.Second,
			func(context.Context, time.Duration) error {
				return context.DeadlineExceeded
			},
		)
		if !errors.Is(err, boom) || calls != 1 {
			t.Fatalf("pingWithRetryBackoff(expired) = %v (calls=%d), want %v (calls=1)", err, calls, boom)
		}
	})

	t.Run("stops and returns last error when parent context is canceled", func(t *testing.T) {
		cancelCtx, cancel := context.WithCancel(ctx)
		defer cancel()

		calls := 0
		err := pingWithRetry(cancelCtx, func(context.Context) error {
			calls++
			cancel()
			return boom
		}, time.Minute)
		if !errors.Is(err, boom) || calls != 1 {
			t.Fatalf("pingWithRetry(canceled) = %v (calls=%d), want %v (calls=1)", err, calls, boom)
		}
	})
}

func startPostgresTLSStub(t *testing.T, cert tls.Certificate) (string, int, *atomic.Int32) {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("net.Listen: %v", err)
	}
	var handshakes atomic.Int32
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		for {
			conn, acceptErr := ln.Accept()
			if acceptErr != nil {
				return
			}
			wg.Add(1)
			go func(c net.Conn) {
				defer wg.Done()
				defer c.Close()
				_ = c.SetDeadline(time.Now().Add(5 * time.Second))
				var sslReq [8]byte
				if _, err := io.ReadFull(c, sslReq[:]); err != nil {
					return
				}
				if _, err := c.Write([]byte{'S'}); err != nil {
					return
				}
				tlsConn := tls.Server(c, &tls.Config{Certificates: []tls.Certificate{cert}})
				if err := tlsConn.Handshake(); err == nil {
					handshakes.Add(1)
				}
				_ = tlsConn.Close()
			}(conn)
		}
	}()
	t.Cleanup(func() {
		_ = ln.Close()
		wg.Wait()
	})
	host, portStr, err := net.SplitHostPort(ln.Addr().String())
	if err != nil {
		t.Fatalf("net.SplitHostPort: %v", err)
	}
	port, err := strconv.Atoi(portStr)
	if err != nil {
		t.Fatalf("strconv.Atoi: %v", err)
	}
	return host, port, &handshakes
}

// connectWithRootCert sets POSTGRES_* (sslmode=verify-full) and PGSSLROOTCERT=caPath,
// then opens a runner through the same resolveDSN -> dbconfig.Load -> sql.Open -> pingWithRetry
// path used by the migrations Job (connectTimeout 0 -> single ping).
func connectWithRootCert(t *testing.T, host string, port int, caPath string) error {
	t.Helper()
	setPostgresDBConfigEnv(t)
	t.Setenv("POSTGRES_HOST", host)
	t.Setenv("POSTGRES_PORT", strconv.Itoa(port))
	t.Setenv("POSTGRES_SSLMODE", "verify-full")
	t.Setenv("PGSSLROOTCERT", caPath)

	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	r, err := newRunner(ctx, &config{migrationsDir: schemaESS})
	if r != nil {
		r.Close()
	}
	return err
}

func TestLibPQ_PGSSLROOTCERT(t *testing.T) {
	bundle := postgrestest.WriteTLSBundle(t, "test-pg-ca", "127.0.0.1")
	untrusted := postgrestest.WriteTLSBundle(t, "untrusted-pg-ca", "127.0.0.1")
	host, port, handshakes := startPostgresTLSStub(t, bundle.ServerCert)

	tests := []struct {
		name   string
		caPath string
		check  func(t *testing.T, err error)
	}{
		{
			name:   "matching CA verifies server certificate",
			caPath: bundle.CAPath,
			check: func(t *testing.T, err error) {
				var unknownAuth x509.UnknownAuthorityError
				if errors.As(err, &unknownAuth) {
					t.Fatalf("newRunner failed TLS verification despite matching PGSSLROOTCERT: %v", err)
				}
				if handshakes.Load() == 0 {
					t.Fatalf("expected completed TLS handshake against stub server, got 0 (err=%v)", err)
				}
			},
		},
		{
			name:   "untrusted CA rejects server certificate",
			caPath: untrusted.CAPath,
			check: func(t *testing.T, err error) {
				var unknownAuth x509.UnknownAuthorityError
				if !errors.As(err, &unknownAuth) {
					t.Fatalf("newRunner error = %v, want x509.UnknownAuthorityError", err)
				}
				if got := handshakes.Load(); got != 0 {
					t.Fatalf("expected 0 completed TLS handshakes with untrusted CA, got %d", got)
				}
			},
		},
		{
			name:   "missing CA file fails",
			caPath: filepath.Join(t.TempDir(), "missing.crt"),
			check: func(t *testing.T, err error) {
				if !errors.Is(err, os.ErrNotExist) {
					t.Fatalf("newRunner error = %v, want os.ErrNotExist", err)
				}
				if got := handshakes.Load(); got != 0 {
					t.Fatalf("expected 0 completed TLS handshakes with missing CA file, got %d", got)
				}
			},
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			handshakes.Store(0)
			tt.check(t, connectWithRootCert(t, host, port, tt.caPath))
		})
	}
}
