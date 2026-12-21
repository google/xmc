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

package k8sclient

import (
	"math"
	"strings"
	"testing"

	"github.com/google/go-cmp/cmp"
	"google.golang.org/protobuf/proto"
	structpb "google.golang.org/protobuf/types/known/structpb"
	esspb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/prototest"
)

func trialWorkUnit(params map[string]*structpb.Value, jobs ...*esspb.KubernetesJob) *esspb.WorkUnit {
	var p *structpb.Struct
	if params != nil {
		p = &structpb.Struct{Fields: params}
	}
	return prototest.Modify(baseCPUWorkUnit, func(wu *esspb.WorkUnit) {
		wu.Parameters = p
		wu.Executable.GetJobset().Jobs = jobs
	})
}

func testJob(name string, argsList []string, initArgs, sidecarArgs [][]string) *esspb.KubernetesJob {
	job := &esspb.KubernetesJob{
		Name: name,
		Spec: &esspb.ExecutableSpec{
			DockerImage: "foo/bar",
			ArgsList:    argsList,
		},
	}
	for _, a := range initArgs {
		job.InitContainers = append(job.InitContainers, &esspb.ExecutableSpec{DockerImage: "init/img", ArgsList: a})
	}
	for _, a := range sidecarArgs {
		job.Sidecars = append(job.Sidecars, &esspb.ExecutableSpec{DockerImage: "sidecar/img", ArgsList: a})
	}
	return job
}

func TestResolveTrialJobContainerArgs_Success(t *testing.T) {
	tests := []struct {
		name     string
		workUnit *esspb.WorkUnit
		want     []resolvedJobContainerArgs
	}{
		{
			name:     "nil_work_unit_noop",
			workUnit: nil,
			want:     nil,
		},
		{
			name:     "nil_parameters_noop",
			workUnit: trialWorkUnit(nil, testJob("job1", []string{"--existing"}, nil, nil)),
			want:     nil,
		},
		{
			name:     "empty_parameters_noop",
			workUnit: trialWorkUnit(map[string]*structpb.Value{}, testJob("job1", []string{"--existing"}, nil, nil)),
			want:     nil,
		},
		{
			name: "append_mode_sorted_and_formatted",
			workUnit: trialWorkUnit(
				map[string]*structpb.Value{
					"z_str":      structpb.NewStringValue("adamw"),
					"a_int":      structpb.NewNumberValue(32.0),
					"b_neg_zero": structpb.NewNumberValue(math.Copysign(0, -1)),
					"c_float":    structpb.NewNumberValue(0.001),
					"d_large":    structpb.NewNumberValue(float64(int64(1) << 53)),
					"e_empty":    structpb.NewStringValue(""),
					"f_unicode":  structpb.NewStringValue("実験_α"),
				},
				testJob("job1", []string{"--existing=1"}, [][]string{{"--init-arg"}}, [][]string{{"--sidecar-arg"}}),
			),
			want: []resolvedJobContainerArgs{
				{
					primaryArgsList: []string{
						"--existing=1",
						"--a_int=32",
						"--b_neg_zero=0",
						"--c_float=0.001",
						"--d_large=9.007199254740992e+15",
						"--e_empty=",
						"--f_unicode=実験_α",
						"--z_str=adamw",
					},
				},
			},
		},
		{
			name: "append_mode_skips_nil_jobs",
			workUnit: trialWorkUnit(
				map[string]*structpb.Value{"lr": structpb.NewNumberValue(0.01)},
				nil,
				testJob("job1", []string{"--existing=1"}, nil, nil),
			),
			want: []resolvedJobContainerArgs{
				{},
				{primaryArgsList: []string{"--existing=1", "--lr=0.01"}},
			},
		},
		{
			name: "placeholder_mode_multi_job_containers_and_passthrough",
			workUnit: trialWorkUnit(
				map[string]*structpb.Value{
					"lr":  structpb.NewNumberValue(0.001),
					"bs":  structpb.NewNumberValue(64.0),
					"opt": structpb.NewStringValue("${trial.lr}"),
				},
				testJob(
					"trainer",
					[]string{
						"--lr=${trial.lr}",
						"${trial.bs}:${trial.opt}",
						"echo ${VAR} ${HOME}/runs/${trial_dir} ${trial} $PATH",
						"--fallback=${DEFAULT_LR:-${trial.lr}}",
					},
					[][]string{{"--init-bs=${trial.bs}"}},
					[][]string{{"--sidecar-opt=${trial.opt}"}},
				),
				testJob(
					"evaluator",
					[]string{"--eval-lr=${trial.lr}"},
					nil,
					nil,
				),
			),
			want: []resolvedJobContainerArgs{
				{
					primaryArgsList: []string{
						"--lr=0.001",
						"64:${trial.lr}",
						"echo ${VAR} ${HOME}/runs/${trial_dir} ${trial} $PATH",
						"--fallback=${DEFAULT_LR:-0.001}",
					},
					initArgsLists:    [][]string{{"--init-bs=64"}},
					sidecarArgsLists: [][]string{{"--sidecar-opt=${trial.lr}"}},
				},
				{
					primaryArgsList: []string{"--eval-lr=0.001"},
				},
			},
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			original := proto.Clone(tt.workUnit)
			got, err := resolveTrialJobContainerArgs(tt.workUnit)
			if err != nil {
				t.Fatalf("resolveTrialJobContainerArgs() unexpected error: %v", err)
			}
			if diff := cmp.Diff(tt.want, got, cmp.AllowUnexported(resolvedJobContainerArgs{})); diff != "" {
				t.Errorf("resolveTrialJobContainerArgs() mismatch (-want +got):\n%s", diff)
			}
			if !proto.Equal(tt.workUnit, original) {
				t.Errorf("resolveTrialJobContainerArgs() mutated input WorkUnit proto")
			}
		})
	}
}

func TestResolveTrialJobContainerArgs_Errors(t *testing.T) {
	validParams := map[string]*structpb.Value{"lr": structpb.NewNumberValue(0.01)}

	tests := []struct {
		name        string
		workUnit    *esspb.WorkUnit
		wantErrSubs string
	}{
		{
			name:        "nil_value_entry",
			workUnit:    trialWorkUnit(map[string]*structpb.Value{"lr": nil}, testJob("job1", nil, nil, nil)),
			wantErrSubs: "nil value",
		},
		{
			name:        "nan_number_value",
			workUnit:    trialWorkUnit(map[string]*structpb.Value{"lr": structpb.NewNumberValue(math.NaN())}, testJob("job1", nil, nil, nil)),
			wantErrSubs: "finite number",
		},
		{
			name:        "pos_inf_number_value",
			workUnit:    trialWorkUnit(map[string]*structpb.Value{"lr": structpb.NewNumberValue(math.Inf(1))}, testJob("job1", nil, nil, nil)),
			wantErrSubs: "finite number",
		},
		{
			name:        "neg_inf_number_value",
			workUnit:    trialWorkUnit(map[string]*structpb.Value{"lr": structpb.NewNumberValue(math.Inf(-1))}, testJob("job1", nil, nil, nil)),
			wantErrSubs: "finite number",
		},
		{
			name:        "bool_value",
			workUnit:    trialWorkUnit(map[string]*structpb.Value{"flag": structpb.NewBoolValue(true)}, testJob("job1", nil, nil, nil)),
			wantErrSubs: "unsupported value type",
		},
		{
			name:        "null_value",
			workUnit:    trialWorkUnit(map[string]*structpb.Value{"flag": structpb.NewNullValue()}, testJob("job1", nil, nil, nil)),
			wantErrSubs: "unsupported value type",
		},
		{
			name:        "struct_value",
			workUnit:    trialWorkUnit(map[string]*structpb.Value{"obj": structpb.NewStructValue(&structpb.Struct{})}, testJob("job1", nil, nil, nil)),
			wantErrSubs: "unsupported value type",
		},
		{
			name:        "list_value",
			workUnit:    trialWorkUnit(map[string]*structpb.Value{"arr": structpb.NewListValue(&structpb.ListValue{})}, testJob("job1", nil, nil, nil)),
			wantErrSubs: "unsupported value type",
		},
		{
			name:        "unset_value_kind",
			workUnit:    trialWorkUnit(map[string]*structpb.Value{"empty": {}}, testJob("job1", nil, nil, nil)),
			wantErrSubs: "unsupported value type",
		},
		{
			name:        "no_jobs_with_parameters",
			workUnit:    trialWorkUnit(validParams),
			wantErrSubs: "at least one non-nil job",
		},
		{
			name:        "multi_job_without_placeholders",
			workUnit:    trialWorkUnit(validParams, testJob("j1", []string{"--a"}, nil, nil), testJob("j2", []string{"--b"}, nil, nil)),
			wantErrSubs: "multi-job jobset",
		},
		{
			name:        "nil_single_job_append_mode",
			workUnit:    trialWorkUnit(validParams, nil),
			wantErrSubs: "at least one non-nil job",
		},
		{
			name:        "nil_primary_spec_append_mode",
			workUnit:    trialWorkUnit(validParams, &esspb.KubernetesJob{Name: "job1"}),
			wantErrSubs: "non-nil primary container spec",
		},
		{
			name:        "unknown_placeholder_in_primary",
			workUnit:    trialWorkUnit(validParams, testJob("job1", []string{"--foo=${trial.foo}"}, nil, nil)),
			wantErrSubs: `unknown trial parameter "foo"`,
		},
		{
			name:        "unknown_placeholder_in_init_container",
			workUnit:    trialWorkUnit(validParams, testJob("job1", nil, [][]string{{"${trial.missing}"}}, nil)),
			wantErrSubs: `unknown trial parameter "missing"`,
		},
		{
			name:        "unknown_placeholder_in_sidecar",
			workUnit:    trialWorkUnit(validParams, testJob("job1", nil, nil, [][]string{{"${trial.missing}"}})),
			wantErrSubs: `unknown trial parameter "missing"`,
		},
		{
			name:        "empty_placeholder",
			workUnit:    trialWorkUnit(validParams, testJob("job1", []string{"${trial.}"}, nil, nil)),
			wantErrSubs: "empty ${trial.}",
		},
		{
			name:        "unclosed_placeholder",
			workUnit:    trialWorkUnit(validParams, testJob("job1", []string{"--lr=${trial.lr"}, nil, nil)),
			wantErrSubs: "unclosed ${trial.",
		},
		{
			name:        "trailing_unclosed_placeholder",
			workUnit:    trialWorkUnit(validParams, testJob("job1", []string{"${trial."}, nil, nil)),
			wantErrSubs: "unclosed ${trial.",
		},
		{
			name:        "nested_shell_inside_placeholder",
			workUnit:    trialWorkUnit(validParams, testJob("job1", []string{"${trial.${VAR}}"}, nil, nil)),
			wantErrSubs: "nested ${",
		},
		{
			name:        "nested_trial_inside_placeholder",
			workUnit:    trialWorkUnit(validParams, testJob("job1", []string{"${trial.${trial.lr}}"}, nil, nil)),
			wantErrSubs: "nested ${",
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			_, err := resolveTrialJobContainerArgs(tt.workUnit)
			if err == nil {
				t.Fatalf("resolveTrialJobContainerArgs() succeeded, want error containing %q", tt.wantErrSubs)
			}
			if !strings.Contains(err.Error(), tt.wantErrSubs) {
				t.Errorf("resolveTrialJobContainerArgs() error = %q, want substring %q", err.Error(), tt.wantErrSubs)
			}
		})
	}
}
