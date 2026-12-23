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

package experiment

import (
	"bytes"
	"context"
	"log/slog"
	"strings"
	"testing"

	"github.com/google/go-cmp/cmp"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/testing/protocmp"
	componentspb "xmanager_cloud/api/protos/components/v1alpha1"
	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/experiment/experimenttest"
	"xmanager_cloud/pkg/components/store"
)

// hpoRecord returns an hpo record with params as its parameters.
func hpoRecord(params map[string]string) *store.ComponentRecord {
	return &store.ComponentRecord{Name: hpoComponentName, Spec: &componentspb.ComponentSpec{Parameters: params}}
}

func captureLogs(t *testing.T) *bytes.Buffer {
	t.Helper()
	var buf bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&buf, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(prev) })
	return &buf
}

func TestPositiveInt32Parameter(t *testing.T) {
	params := []struct {
		name         string
		paramName    string
		defaultLimit int32
	}{
		{name: "maxTrialBudget", paramName: maxTrialBudgetParameter, defaultLimit: defaultMaxTrialBudget},
		{name: "maxParallelTrials", paramName: maxParallelTrialsParameter, defaultLimit: defaultMaxParallelTrials},
	}

	for _, p := range params {
		t.Run(p.name, func(t *testing.T) {
			param := func(val string) map[string]string {
				return map[string]string{p.paramName: val}
			}
			tests := []struct {
				name     string
				rec      *store.ComponentRecord
				want     int32
				wantWarn bool
			}{
				{name: "parameter", rec: hpoRecord(param("250")), want: 250},
				{name: "explicit plus sign", rec: hpoRecord(param("+250")), want: 250},
				{name: "int32 maximum", rec: hpoRecord(param("2147483647")), want: 2147483647},
				{name: "no hpo record", rec: nil, want: p.defaultLimit, wantWarn: true},
				{name: "no spec", rec: &store.ComponentRecord{Name: hpoComponentName}, want: p.defaultLimit, wantWarn: true},
				{name: "missing parameter", rec: hpoRecord(nil), want: p.defaultLimit, wantWarn: true},
				{name: "empty", rec: hpoRecord(param("")), want: p.defaultLimit, wantWarn: true},
				{name: "malformed", rec: hpoRecord(param("abc")), want: p.defaultLimit, wantWarn: true},
				{name: "decimal", rec: hpoRecord(param("250.5")), want: p.defaultLimit, wantWarn: true},
				{name: "exponent", rec: hpoRecord(param("1e+06")), want: p.defaultLimit, wantWarn: true},
				{name: "surrounding whitespace", rec: hpoRecord(param(" 250 ")), want: p.defaultLimit, wantWarn: true},
				{name: "multibyte digits", rec: hpoRecord(param("２５０")), want: p.defaultLimit, wantWarn: true},
				{name: "zero", rec: hpoRecord(param("0")), want: p.defaultLimit, wantWarn: true},
				{name: "negative", rec: hpoRecord(param("-5")), want: p.defaultLimit, wantWarn: true},
				{name: "int32 overflow", rec: hpoRecord(param("2147483648")), want: p.defaultLimit, wantWarn: true},
				{name: "int64 overflow", rec: hpoRecord(param("99999999999999999999")), want: p.defaultLimit, wantWarn: true},
				{name: "long control characters", rec: hpoRecord(param(strings.Repeat("\n\x00", 100))), want: p.defaultLimit, wantWarn: true},
			}
			for _, tc := range tests {
				t.Run(tc.name, func(t *testing.T) {
					logs := captureLogs(t)
					if got := positiveInt32Parameter(context.Background(), tc.rec, p.paramName, p.defaultLimit); got != tc.want {
						t.Errorf("positiveInt32Parameter() = %d, want %d", got, tc.want)
					}
					gotWarn := strings.Contains(logs.String(), "level=WARN") && strings.Contains(logs.String(), "parameter="+p.paramName)
					if gotWarn != tc.wantWarn {
						t.Errorf("WARN log emitted = %v, want %v (logs: %s)", gotWarn, tc.wantWarn, logs.String())
					}
				})
			}
		})
	}
}

func TestTruncateForLog(t *testing.T) {
	long := strings.Repeat("a", maxLoggedParameterLen+10)
	// "é" is two bytes; the cut at maxLoggedParameterLen falls inside the last full one.
	multibyte := strings.Repeat("a", maxLoggedParameterLen-1) + "éé"
	tests := []struct {
		name  string
		value string
		want  string
	}{
		{name: "short", value: "250", want: `"250"`},
		{name: "control characters are escaped", value: "a\nb", want: `"a\nb"`},
		{name: "long value is cut", value: long, want: `"` + long[:maxLoggedParameterLen] + `"`},
		{name: "cut keeps whole runes", value: multibyte, want: `"` + strings.Repeat("a", maxLoggedParameterLen-1) + `"`},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if got := truncateForLog(tc.value); got != tc.want {
				t.Errorf("truncateForLog(%q) = %s, want %s", tc.value, got, tc.want)
			}
		})
	}
}

func TestClampStudyLimits(t *testing.T) {
	const (
		budgetWarning   = "max_trial_budget 10 exceeds the hpo component limit; clamped to 5"
		parallelWarning = "max_parallel_trials 8 exceeds the hpo component limit; clamped to 3"
	)
	defaultRecs := []*store.ComponentRecord{
		{Name: "vizier"},
		hpoRecord(map[string]string{maxTrialBudgetParameter: "5", maxParallelTrialsParameter: "3"}),
	}
	study := func(budget, parallel int32, status *essmsgpb.ExperimentStatus) *essmsgpb.Experiment {
		cfg := experimenttest.StudyConfig()
		cfg.MaxTrialBudget = budget
		cfg.MaxParallelTrials = parallel
		return &essmsgpb.Experiment{
			ExperimentType: essmsgpb.Experiment_STUDY,
			TypeConfig:     &essmsgpb.Experiment_StudyConfig{StudyConfig: cfg},
			Status:         status,
		}
	}
	withMessage := func(severity essmsgpb.StructuredMessage_Severity, text string) *essmsgpb.ExperimentStatus {
		return &essmsgpb.ExperimentStatus{StructuredStatusMessage: &essmsgpb.StructuredMessage{Severity: severity, UserFacingText: text}}
	}
	tests := []struct {
		name         string
		recs         []*store.ComponentRecord
		exp          *essmsgpb.Experiment
		wantBudget   int32
		wantParallel int32
		wantMsg      *essmsgpb.StructuredMessage
	}{
		{
			name: "budget above limit is clamped with a warning",
			recs: defaultRecs, exp: study(10, 2, &essmsgpb.ExperimentStatus{}),
			wantBudget: 5, wantParallel: 2,
			wantMsg: &essmsgpb.StructuredMessage{Severity: essmsgpb.StructuredMessage_WARNING, Source: essmsgpb.StructuredMessage_XMANAGER_BACKEND, UserFacingText: budgetWarning},
		},
		{
			name: "parallel trials above limit is clamped with a warning",
			recs: defaultRecs, exp: study(4, 8, &essmsgpb.ExperimentStatus{}),
			wantBudget: 4, wantParallel: 3,
			wantMsg: &essmsgpb.StructuredMessage{Severity: essmsgpb.StructuredMessage_WARNING, Source: essmsgpb.StructuredMessage_XMANAGER_BACKEND, UserFacingText: parallelWarning},
		},
		{
			name: "both above limit are clamped with joined warnings",
			recs: defaultRecs, exp: study(10, 8, &essmsgpb.ExperimentStatus{}),
			wantBudget: 5, wantParallel: 3,
			wantMsg: &essmsgpb.StructuredMessage{Severity: essmsgpb.StructuredMessage_WARNING, Source: essmsgpb.StructuredMessage_XMANAGER_BACKEND, UserFacingText: budgetWarning + "; " + parallelWarning},
		},
		{
			name: "nil status gets both warnings",
			recs: defaultRecs, exp: study(10, 8, nil),
			wantBudget: 5, wantParallel: 3,
			wantMsg: &essmsgpb.StructuredMessage{Severity: essmsgpb.StructuredMessage_WARNING, Source: essmsgpb.StructuredMessage_XMANAGER_BACKEND, UserFacingText: budgetWarning + "; " + parallelWarning},
		},
		{
			name: "at limits is unchanged",
			recs: defaultRecs, exp: study(5, 3, &essmsgpb.ExperimentStatus{}),
			wantBudget: 5, wantParallel: 3,
		},
		{
			name: "below limits is unchanged",
			recs: defaultRecs, exp: study(4, 2, &essmsgpb.ExperimentStatus{}),
			wantBudget: 4, wantParallel: 2,
		},
		{
			name:       "parallel trials exceeding budget remains accepted without cross-clamping",
			recs:       []*store.ComponentRecord{hpoRecord(map[string]string{maxTrialBudgetParameter: "10", maxParallelTrialsParameter: "20"})},
			exp:        study(4, 15, &essmsgpb.ExperimentStatus{}),
			wantBudget: 4, wantParallel: 15,
		},
		{
			name:       "missing maxParallelTrials falls back to 100",
			recs:       []*store.ComponentRecord{hpoRecord(map[string]string{maxTrialBudgetParameter: "1000"})},
			exp:        study(500, 150, &essmsgpb.ExperimentStatus{}),
			wantBudget: 500, wantParallel: 100,
			wantMsg: &essmsgpb.StructuredMessage{Severity: essmsgpb.StructuredMessage_WARNING, Source: essmsgpb.StructuredMessage_XMANAGER_BACKEND, UserFacingText: "max_parallel_trials 150 exceeds the hpo component limit; clamped to 100"},
		},
		{
			name: "info message is upgraded and merged",
			recs: defaultRecs, exp: study(10, 8, withMessage(essmsgpb.StructuredMessage_INFO, "queued")),
			wantBudget: 5, wantParallel: 3,
			wantMsg: &essmsgpb.StructuredMessage{Severity: essmsgpb.StructuredMessage_WARNING, UserFacingText: "queued; " + budgetWarning + "; " + parallelWarning},
		},
		{
			name: "error message is kept",
			recs: defaultRecs, exp: study(10, 8, withMessage(essmsgpb.StructuredMessage_ERROR, "failed")),
			wantBudget: 5, wantParallel: 3,
			wantMsg: &essmsgpb.StructuredMessage{Severity: essmsgpb.StructuredMessage_ERROR, UserFacingText: "failed"},
		},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			clampStudyLimits(context.Background(), tc.exp, tc.recs)

			if got := tc.exp.GetStudyConfig().GetMaxTrialBudget(); got != tc.wantBudget {
				t.Errorf("max_trial_budget = %d, want %d", got, tc.wantBudget)
			}
			if got := tc.exp.GetStudyConfig().GetMaxParallelTrials(); got != tc.wantParallel {
				t.Errorf("max_parallel_trials = %d, want %d", got, tc.wantParallel)
			}
			if diff := cmp.Diff(tc.wantMsg, tc.exp.GetStatus().GetStructuredStatusMessage(), protocmp.Transform(), protocmp.IgnoreFields(&essmsgpb.StructuredMessage{}, "create_time")); diff != "" {
				t.Errorf("status message diff (-want +got):\n%s", diff)
			}
		})
	}
}

func TestClampStudyLimits_SkipsNonStudies(t *testing.T) {
	recs := []*store.ComponentRecord{hpoRecord(map[string]string{maxTrialBudgetParameter: "5", maxParallelTrialsParameter: "1"})}
	tests := []struct {
		name string
		exp  *essmsgpb.Experiment
	}{
		{name: "standard with a study config", exp: &essmsgpb.Experiment{
			ExperimentType: essmsgpb.Experiment_STANDARD, TypeConfig: &essmsgpb.Experiment_StudyConfig{StudyConfig: experimenttest.StudyConfig()}, Status: &essmsgpb.ExperimentStatus{}}},
		{name: "study without a study config", exp: &essmsgpb.Experiment{ExperimentType: essmsgpb.Experiment_STUDY, Status: &essmsgpb.ExperimentStatus{}}},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			want := proto.Clone(tc.exp)

			clampStudyLimits(context.Background(), tc.exp, recs)

			if diff := cmp.Diff(want, tc.exp, protocmp.Transform()); diff != "" {
				t.Errorf("clampStudyLimits() changed the experiment (-want +got):\n%s", diff)
			}
		})
	}
}

func TestLogStudyLimitClamps(t *testing.T) {
	tests := []struct {
		name         string
		requested    *essmsgpb.StudyConfig
		created      *essmsgpb.StudyConfig
		wantBudget   bool
		wantParallel bool
	}{
		{
			name: "nil study configs",
		},
		{
			name:      "no clamps",
			requested: &essmsgpb.StudyConfig{MaxTrialBudget: 10, MaxParallelTrials: 5},
			created:   &essmsgpb.StudyConfig{MaxTrialBudget: 10, MaxParallelTrials: 5},
		},
		{
			name:       "budget clamped",
			requested:  &essmsgpb.StudyConfig{MaxTrialBudget: 10, MaxParallelTrials: 5},
			created:    &essmsgpb.StudyConfig{MaxTrialBudget: 5, MaxParallelTrials: 5},
			wantBudget: true,
		},
		{
			name:         "parallel trials clamped",
			requested:    &essmsgpb.StudyConfig{MaxTrialBudget: 10, MaxParallelTrials: 8},
			created:      &essmsgpb.StudyConfig{MaxTrialBudget: 10, MaxParallelTrials: 3},
			wantParallel: true,
		},
		{
			name:         "both clamped",
			requested:    &essmsgpb.StudyConfig{MaxTrialBudget: 10, MaxParallelTrials: 8},
			created:      &essmsgpb.StudyConfig{MaxTrialBudget: 5, MaxParallelTrials: 3},
			wantBudget:   true,
			wantParallel: true,
		},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			logs := captureLogs(t)
			logStudyLimitClamps(context.Background(), tc.requested, tc.created)
			out := logs.String()
			if got := strings.Contains(out, "Clamped study trial budget"); got != tc.wantBudget {
				t.Errorf("budget clamp log = %v, want %v (logs: %s)", got, tc.wantBudget, out)
			}
			if got := strings.Contains(out, "Clamped study parallel trials"); got != tc.wantParallel {
				t.Errorf("parallel clamp log = %v, want %v (logs: %s)", got, tc.wantParallel, out)
			}
		})
	}
}
