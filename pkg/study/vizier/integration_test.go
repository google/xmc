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

package vizier

import (
	"context"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/google/go-cmp/cmp"
	"github.com/testcontainers/testcontainers-go"
	"github.com/testcontainers/testcontainers-go/wait"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/testing/protocmp"
	spb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/experiment/experimenttest"
	"xmanager_cloud/internal/prototest"
	"xmanager_cloud/pkg/study"
	"xmanager_cloud/pkg/study/vizierpb"
)

const (
	vizierTestAddrEnv = "VIZIER_TEST_ADDR"
	vizierFixturePort = "7077/tcp"
)

var vizierFixtureFiles = []string{
	"Dockerfile",
	"requirements.txt",
	"server_env.py",
	"supported_algorithms.py",
	"vizier_server.py",
}

func locateVizierFixtureDir(t *testing.T) string {
	t.Helper()
	if srcDir := os.Getenv("TEST_SRCDIR"); srcDir != "" {
		for _, ws := range []string{os.Getenv("TEST_WORKSPACE"), "_main", "xmanager_cloud"} {
			if ws == "" {
				continue
			}
			candidate := filepath.Join(srcDir, ws, "test", "e2e", "testdata", "vizier")
			if _, err := os.Stat(filepath.Join(candidate, "Dockerfile")); err == nil {
				return candidate
			}
		}
	}
	fallback := filepath.Join("..", "..", "..", "test", "e2e", "testdata", "vizier")
	if _, err := os.Stat(filepath.Join(fallback, "Dockerfile")); err != nil {
		t.Fatalf("vizier fixture directory not found at %s: %v", fallback, err)
	}
	return fallback
}

func stageVizierBuildContext(t *testing.T) string {
	t.Helper()
	srcDir := locateVizierFixtureDir(t)
	buildDir := t.TempDir()
	for _, name := range vizierFixtureFiles {
		raw, err := os.ReadFile(filepath.Join(srcDir, name))
		if err != nil {
			t.Fatalf("read fixture file %s: %v", name, err)
		}
		dst := filepath.Join(buildDir, name)
		if err := os.WriteFile(dst, raw, 0o644); err != nil {
			t.Fatalf("stage fixture file %s: %v", name, err)
		}
		if err := os.Chmod(dst, 0o644); err != nil {
			t.Fatalf("chmod fixture file %s: %v", name, err)
		}
	}
	return buildDir
}

func startVizierContainer(t *testing.T) string {
	t.Helper()
	buildDir := stageVizierBuildContext(t)
	startCtx, cancel := context.WithTimeout(context.Background(), 8*time.Minute)
	defer cancel()
	c, err := testcontainers.GenericContainer(startCtx, testcontainers.GenericContainerRequest{
		ContainerRequest: testcontainers.ContainerRequest{
			FromDockerfile: testcontainers.FromDockerfile{
				Context:    buildDir,
				Dockerfile: "Dockerfile",
				Repo:       "xmc-vizier-test",
				Tag:        "0.1.24",
				KeepImage:  true,
			},
			ExposedPorts: []string{vizierFixturePort},
			WaitingFor: wait.ForAll(
				wait.ForLog("Vizier fixture listening on"),
				wait.ForListeningPort(vizierFixturePort),
			).WithDeadline(2 * time.Minute),
		},
		Started: true,
	})
	if c != nil {
		t.Cleanup(func() {
			_ = testcontainers.TerminateContainer(c)
		})
	}
	if err != nil {
		t.Fatalf("start OSS Vizier 0.1.24 container: %v", err)
	}
	host, err := c.Host(startCtx)
	if err != nil {
		t.Fatalf("resolve OSS Vizier host: %v", err)
	}
	port, err := c.MappedPort(startCtx, vizierFixturePort)
	if err != nil {
		t.Fatalf("resolve OSS Vizier port: %v", err)
	}
	return net.JoinHostPort(host, port.Port())
}

func startRealOSSVizier(t *testing.T) *Engine {
	t.Helper()
	addr := strings.TrimSpace(os.Getenv(vizierTestAddrEnv))
	if addr == "" {
		addr = startVizierContainer(t)
	}

	client, err := Dial(addr)
	if err != nil {
		t.Fatalf("Dial(%q) error = %v", addr, err)
	}
	t.Cleanup(func() { _ = client.Close() })

	pingCtx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	if err := client.Ping(pingCtx); err != nil {
		t.Fatalf("Ping(%q) error = %v", addr, err)
	}
	engine, err := NewEngine(client)
	if err != nil {
		t.Fatalf("NewEngine() error = %v", err)
	}
	return engine
}

func TestOSSVizier0124Integration(t *testing.T) {
	if testing.Short() {
		t.Skip("skipping OSS Vizier 0.1.24 Docker integration test in short mode")
	}
	engine := startRealOSSVizier(t)

	t.Run("lifecycle CreateStudy, SuggestTrials, ListTerminalTrialIDs, CompleteTrial, and duplicate idempotency", func(t *testing.T) {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
		defer cancel()

		cfg := experimenttest.StudyConfig()
		studyName, err := engine.CreateStudy(ctx, 101, cfg)
		if err != nil {
			t.Fatalf("CreateStudy(101) error = %v", err)
		}
		dupStudyName, err := engine.CreateStudy(ctx, 101, cfg)
		if err != nil || dupStudyName != studyName {
			t.Fatalf("duplicate CreateStudy(101) = (%q, %v), want (%q, nil)", dupStudyName, err, studyName)
		}

		suggestions, err := engine.SuggestTrials(ctx, studyName, 3, "study-101-trial-0")
		if err != nil || len(suggestions) != 3 {
			t.Fatalf("SuggestTrials() = (%d suggestions, %v), want 3", len(suggestions), err)
		}
		t0, t1, t2 := suggestions[0].TrialID, suggestions[1].TrialID, suggestions[2].TrialID

		initialTerminal, err := engine.ListTerminalTrialIDs(ctx, studyName)
		if err != nil || len(initialTerminal) != 0 {
			t.Fatalf("initial ListTerminalTrialIDs() = (%v, %v), want empty map", initialTerminal, err)
		}

		// 1. Feasible completion with synthetic M1 zero FinalMeasurement.
		feasibleParams := study.CompleteTrialParams{StudyName: studyName, TrialID: t0, MetricID: "accuracy"}
		if err := engine.CompleteTrial(ctx, feasibleParams); err != nil {
			t.Fatalf("CompleteTrial(feasible %s) error = %v", t0, err)
		}
		gotT0, err := engine.client.GetTrial(ctx, &vizierpb.GetTrialRequest{Name: studyName + "/trials/" + t0})
		if err != nil {
			t.Fatalf("GetTrial(%s) error = %v", t0, err)
		}
		wantMeasurement := &vizierpb.Measurement{
			StepCount: 1,
			Metrics:   []*vizierpb.Measurement_Metric{{MetricId: "accuracy", Value: 0.0}},
		}
		if gotT0.GetState() != vizierpb.Trial_SUCCEEDED {
			t.Fatalf("trial %s state = %s, want SUCCEEDED", t0, gotT0.GetState())
		}
		if diff := cmp.Diff(wantMeasurement, gotT0.GetFinalMeasurement(), protocmp.Transform()); diff != "" {
			t.Fatalf("trial %s FinalMeasurement mismatch (-want +got):\n%s", t0, diff)
		}

		// 2. Infeasible completion with reason and no FinalMeasurement.
		infeasibleParams := study.CompleteTrialParams{
			StudyName:        studyName,
			TrialID:          t1,
			Infeasible:       true,
			InfeasibleReason: "work unit failed",
		}
		if err := engine.CompleteTrial(ctx, infeasibleParams); err != nil {
			t.Fatalf("CompleteTrial(infeasible %s) error = %v", t1, err)
		}
		gotT1, err := engine.client.GetTrial(ctx, &vizierpb.GetTrialRequest{Name: studyName + "/trials/" + t1})
		if err != nil {
			t.Fatalf("GetTrial(%s) error = %v", t1, err)
		}
		if gotT1.GetState() != vizierpb.Trial_INFEASIBLE || gotT1.GetInfeasibleReason() != "work unit failed" {
			t.Fatalf("trial %s = (state=%s, reason=%q), want (INFEASIBLE, %q)", t1, gotT1.GetState(), gotT1.GetInfeasibleReason(), "work unit failed")
		}

		// 3. ListTerminalTrialIDs returns SUCCEEDED and INFEASIBLE trials while omitting ACTIVE t2.
		terminalAfterTwo, err := engine.ListTerminalTrialIDs(ctx, studyName)
		if err != nil {
			t.Fatalf("ListTerminalTrialIDs() error = %v", err)
		}
		if diff := cmp.Diff(map[string]bool{t0: true, t1: true}, terminalAfterTwo); diff != "" {
			t.Fatalf("ListTerminalTrialIDs() mismatch (-want +got):\n%s", diff)
		}

		// 4. Duplicate CompleteTrial triggers real server FAILED_PRECONDITION and succeeds idempotently via GetTrial.
		_, rawDupErr := engine.client.CompleteTrial(ctx, &vizierpb.CompleteTrialRequest{
			Name:             studyName + "/trials/" + t1,
			TrialInfeasible:  true,
			InfeasibleReason: "work unit failed",
		})
		if status.Code(rawDupErr) != codes.FailedPrecondition {
			t.Fatalf("raw duplicate CompleteTrial() code = %s (%v), want FailedPrecondition", status.Code(rawDupErr), rawDupErr)
		}
		if err := engine.CompleteTrial(ctx, feasibleParams); err != nil {
			t.Fatalf("idempotent duplicate CompleteTrial(feasible %s) error = %v", t0, err)
		}
		if err := engine.CompleteTrial(ctx, infeasibleParams); err != nil {
			t.Fatalf("idempotent duplicate CompleteTrial(infeasible %s) error = %v", t1, err)
		}

		// 5. Real google-vizier==0.1.24 rejects feasible CompleteTrial when final_measurement is omitted.
		if _, err := engine.client.CompleteTrial(ctx, &vizierpb.CompleteTrialRequest{
			Name: studyName + "/trials/" + t2,
		}); err == nil {
			t.Fatalf("raw CompleteTrial(%s without FinalMeasurement) = nil, want server rejection", t2)
		}
		if err := engine.CompleteTrial(ctx, study.CompleteTrialParams{StudyName: studyName, TrialID: t2, MetricID: "accuracy"}); err != nil {
			t.Fatalf("CompleteTrial(%s with synthetic measurement) error = %v", t2, err)
		}
	})

	t.Run("finite GRID_SEARCH smaller than budget partial final batch vs uncapped wrap-around", func(t *testing.T) {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
		defer cancel()

		// 2x2 finite grid (cardinality = 4) with max_trial_budget = 10 and max_parallel_trials = 3.
		gridCfg := prototest.Modify(experimenttest.StudyConfig(), func(c *spb.StudyConfig) {
			c.Algorithm = "GRID_SEARCH"
			c.MaxTrialBudget = 10
			c.MaxParallelTrials = 3
			c.Parameters = []*spb.ParameterSpec{
				{
					ParameterId:        "optimizer",
					ParameterValueSpec: &spb.ParameterSpec_CategoricalValueSpec{CategoricalValueSpec: &spb.CategoricalValueSpec{Values: []string{"adam", "sgd"}}},
				},
				{
					ParameterId:        "dropout",
					ParameterValueSpec: &spb.ParameterSpec_DiscreteValueSpec{DiscreteValueSpec: &spb.DiscreteValueSpec{Values: []float64{0.1, 0.5}}},
				},
			}
		})
		const gridCardinality = 4

		// Bounded to grid cardinality (Decision B1a): batch of 3 + partial final batch of 1 -> exact 4 unique points.
		boundedStudy, err := engine.CreateStudy(ctx, 201, gridCfg)
		if err != nil {
			t.Fatalf("CreateStudy(201) error = %v", err)
		}
		seenPoints := make(map[string]bool, gridCardinality)
		dispatched := 0
		for dispatched < gridCardinality {
			batchSize := min(int(gridCfg.GetMaxParallelTrials()), gridCardinality-dispatched)
			clientID := fmt.Sprintf("study-201-trial-%d", dispatched)
			batch, suggestErr := engine.SuggestTrials(ctx, boundedStudy, int32(batchSize), clientID)
			if suggestErr != nil || len(batch) != batchSize {
				t.Fatalf("SuggestTrials(count=%d) = (%d, %v), want %d", batchSize, len(batch), suggestErr, batchSize)
			}
			for _, s := range batch {
				fields := s.Parameters.GetFields()
				key := fmt.Sprintf("%s|%.1f", fields["optimizer"].GetStringValue(), fields["dropout"].GetNumberValue())
				seenPoints[key] = true
				if err := engine.CompleteTrial(ctx, study.CompleteTrialParams{
					StudyName: boundedStudy,
					TrialID:   s.TrialID,
					MetricID:  "accuracy",
				}); err != nil {
					t.Fatalf("CompleteTrial(%s) error = %v", s.TrialID, err)
				}
			}
			dispatched += len(batch)
		}
		wantPoints := map[string]bool{
			"adam|0.1": true,
			"adam|0.5": true,
			"sgd|0.1":  true,
			"sgd|0.5":  true,
		}
		if diff := cmp.Diff(wantPoints, seenPoints); diff != "" {
			t.Fatalf("bounded GRID_SEARCH points mismatch (-want +got):\n%s", diff)
		}
		terminal, err := engine.ListTerminalTrialIDs(ctx, boundedStudy)
		if err != nil || len(terminal) != gridCardinality {
			t.Fatalf("bounded GRID_SEARCH terminal trials = (%d, %v), want %d", len(terminal), err, gridCardinality)
		}

		// Uncapped request exceeding grid cardinality confirms real google-vizier==0.1.24 wrap-around.
		uncappedStudy, err := engine.CreateStudy(ctx, 202, gridCfg)
		if err != nil {
			t.Fatalf("CreateStudy(202) error = %v", err)
		}
		uncapped, err := engine.SuggestTrials(ctx, uncappedStudy, 6, "study-202-trial-0")
		if err != nil || len(uncapped) != 6 {
			t.Fatalf("uncapped SuggestTrials(6) = (%d, %v), want 6", len(uncapped), err)
		}
		if diff := cmp.Diff(uncapped[0].Parameters, uncapped[4].Parameters, protocmp.Transform()); diff != "" {
			t.Fatalf("expected GRID_SEARCH index 4 to wrap around to index 0 (-want +got):\n%s", diff)
		}
		if diff := cmp.Diff(uncapped[1].Parameters, uncapped[5].Parameters, protocmp.Transform()); diff != "" {
			t.Fatalf("expected GRID_SEARCH index 5 to wrap around to index 1 (-want +got):\n%s", diff)
		}
	})
}
