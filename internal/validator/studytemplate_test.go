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

package validator

import (
	"errors"
	"strings"
	"testing"

	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/experiment/experimenttest"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/prototest"
)

// templateCase builds a STUDY CreateExperimentRequest whose study uses the valid two-job trial
// template mutated by fn.
func templateCase(fn func(tmpl *essmsgpb.Executable)) *essmsgpb.CreateExperimentRequest {
	return studyConfigCase(func(cfg *essmsgpb.StudyConfig) {
		cfg.TrialTemplate = prototest.Modify(experimenttest.TrialTemplate(), fn)
	})
}

// trainerSpec returns the spec of the first job of tmpl.
func trainerSpec(tmpl *essmsgpb.Executable) *essmsgpb.ExecutableSpec {
	return tmpl.GetJobset().GetJobs()[0].GetSpec()
}

// singleJob drops every job of tmpl but the first and its placeholders.
func singleJob(tmpl *essmsgpb.Executable) {
	jobset := tmpl.GetJobset()
	jobset.Jobs = jobset.Jobs[:1]
	jobset.Jobs[0].Spec.ArgsList = []string{"--fixed=1"}
}

func TestValidateTrialTemplate(t *testing.T) {
	tests := []struct {
		name        string
		req         *essmsgpb.CreateExperimentRequest
		wantErr     bool
		wantMessage string
	}{
		{name: "no template", req: studyConfigCase(func(*essmsgpb.StudyConfig) {})},
		{name: "valid multi-job template", req: templateCase(func(*essmsgpb.Executable) {})},
		{name: "single job without placeholders", req: templateCase(singleJob)},
		{
			name: "placeholder with other interpolation and multibyte text",
			req: templateCase(func(tmpl *essmsgpb.Executable) {
				spec := trainerSpec(tmpl)
				spec.ArgsList = append(spec.ArgsList, "${HOME}/日本/${env.X}", "$${trial.batch_size}")
			}),
		},
		{
			name: "placeholders in sidecar and init container",
			req: templateCase(func(tmpl *essmsgpb.Executable) {
				job := tmpl.GetJobset().GetJobs()[0]
				job.Sidecars = []*essmsgpb.ExecutableSpec{withArgsList(job.GetSpec(), "--lr=${trial.learning_rate}")}
				job.InitContainers = []*essmsgpb.ExecutableSpec{withArgsList(job.GetSpec(), "--bs=${trial.batch_size}")}
			}),
		},
		{
			name: "invalid executable",
			req: templateCase(func(tmpl *essmsgpb.Executable) {
				tmpl.SchedulingConstraints.QueueName = ""
			}),
			wantErr:     true,
			wantMessage: "trial_template: work_unit.executable.scheduling_constraints.queue_name",
		},
		{
			name: "unknown parameter",
			req: templateCase(func(tmpl *essmsgpb.Executable) {
				spec := trainerSpec(tmpl)
				spec.ArgsList = append(spec.ArgsList, "--x=${trial.missing}")
			}),
			wantErr:     true,
			wantMessage: "unknown study parameter ${trial.missing}",
		},
		{
			name: "input placeholder reserved",
			req: templateCase(func(tmpl *essmsgpb.Executable) {
				spec := trainerSpec(tmpl)
				spec.ArgsList = append(spec.ArgsList, "--data=${input.data}")
			}),
			wantErr:     true,
			wantMessage: "reserved and not supported yet",
		},
		{
			name: "parameter not referenced",
			req: templateCase(func(tmpl *essmsgpb.Executable) {
				tmpl.GetJobset().GetJobs()[1].Spec.ArgsList = []string{"--optimizer=${trial.optimizer}"}
			}),
			wantErr:     true,
			wantMessage: `never references study parameter "dropout"`,
		},
		{
			name: "multi-job without placeholders",
			req: templateCase(func(tmpl *essmsgpb.Executable) {
				for _, job := range tmpl.GetJobset().GetJobs() {
					job.Spec.ArgsList = nil
				}
			}),
			wantErr:     true,
			wantMessage: "more than one job",
		},
		{name: "empty name", req: argCase("${trial.}"), wantErr: true, wantMessage: "malformed placeholder"},
		{name: "unterminated", req: argCase("--lr=${trial.lr"), wantErr: true, wantMessage: "unterminated"},
		{name: "nested braces", req: argCase("${trial.${trial.dropout}}"), wantErr: true, wantMessage: "invalid name"},
		{name: "multibyte name", req: argCase("${trial.drop日}"), wantErr: true, wantMessage: "invalid name"},
		{name: "in command", req: fieldCase(func(s *essmsgpb.ExecutableSpec) { s.Command = []string{"run", "${trial.dropout}"} }), wantErr: true, wantMessage: ".command cannot contain"},
		{name: "in docker image", req: fieldCase(func(s *essmsgpb.ExecutableSpec) { s.DockerImage = "img:${trial.dropout}" }), wantErr: true, wantMessage: ".docker_image cannot contain"},
		{
			name: "in env value",
			req: fieldCase(func(s *essmsgpb.ExecutableSpec) {
				s.Env = []*essmsgpb.EnvVar{{Name: "LR", Source: &essmsgpb.EnvVar_Value{Value: "${trial.learning_rate}"}}}
			}),
			wantErr:     true,
			wantMessage: ".env cannot contain",
		},
		{name: "in deprecated args map", req: fieldCase(func(s *essmsgpb.ExecutableSpec) { s.Args = map[string]string{"lr": "${trial.learning_rate}"} }), wantErr: true, wantMessage: ".args cannot contain"},
		{name: "in deprecated env map", req: fieldCase(func(s *essmsgpb.ExecutableSpec) { s.EnvVars = map[string]string{"${input.x}": "1"} }), wantErr: true, wantMessage: ".env_vars cannot contain"},
		{
			name:        "in env var name",
			req:         fieldCase(func(s *essmsgpb.ExecutableSpec) { s.Env = []*essmsgpb.EnvVar{{Name: "LR_${trial.learning_rate}"}} }),
			wantErr:     true,
			wantMessage: ".env cannot contain",
		},
		{
			// batch_size is referenced only by an init container and dropout only by a sidecar, so
			// the template is valid only if both are scanned.
			name: "parameters referenced only by init container and sidecar",
			req: templateCase(func(tmpl *essmsgpb.Executable) {
				jobs := tmpl.GetJobset().GetJobs()
				jobs[0].Spec.ArgsList = []string{"--learning_rate=${trial.learning_rate}"}
				jobs[0].InitContainers = []*essmsgpb.ExecutableSpec{withArgsList(jobs[0].GetSpec(), "--batch_size=${trial.batch_size}")}
				jobs[1].Spec.ArgsList = []string{"--optimizer=${trial.optimizer}"}
				jobs[1].Sidecars = []*essmsgpb.ExecutableSpec{withArgsList(jobs[1].GetSpec(), "--dropout=${trial.dropout}")}
			}),
		},
		{
			name: "unknown parameter in sidecar",
			req: templateCase(func(tmpl *essmsgpb.Executable) {
				job := tmpl.GetJobset().GetJobs()[1]
				job.Sidecars = []*essmsgpb.ExecutableSpec{withArgsList(job.GetSpec(), "--x=${trial.missing}")}
			}),
			wantErr:     true,
			wantMessage: "unknown study parameter ${trial.missing}",
		},
		{
			name: "malformed placeholder in init container",
			req: templateCase(func(tmpl *essmsgpb.Executable) {
				job := tmpl.GetJobset().GetJobs()[0]
				job.InitContainers = []*essmsgpb.ExecutableSpec{withArgsList(job.GetSpec(), "--x=${trial.lr")}
			}),
			wantErr:     true,
			wantMessage: "jobset.jobs[0].init_containers[0].args_list[0]",
		},
		{
			name: "placeholder in sidecar command",
			req: templateCase(func(tmpl *essmsgpb.Executable) {
				job := tmpl.GetJobset().GetJobs()[1]
				sidecar := withArgsList(job.GetSpec())
				sidecar.Command = []string{"run", "${trial.dropout}"}
				job.Sidecars = []*essmsgpb.ExecutableSpec{sidecar}
			}),
			wantErr:     true,
			wantMessage: "jobset.jobs[1].sidecars[0].command cannot contain",
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			err := ValidateCreateExperimentRequest(tt.req)
			if !tt.wantErr {
				if err != nil {
					t.Fatalf("ValidateCreateExperimentRequest() unexpected error: %v", err)
				}
				return
			}
			if !errors.Is(err, grpcerr.ErrInvalidArgument) {
				t.Fatalf("ValidateCreateExperimentRequest() error = %v, want InvalidArgument", err)
			}
			if !strings.Contains(err.Error(), tt.wantMessage) {
				t.Errorf("ValidateCreateExperimentRequest() error = %q, want it to contain %q", err, tt.wantMessage)
			}
		})
	}
}

// withArgsList returns a copy of spec with argsList.
func withArgsList(spec *essmsgpb.ExecutableSpec, argsList ...string) *essmsgpb.ExecutableSpec {
	return prototest.Modify(spec, func(s *essmsgpb.ExecutableSpec) { s.ArgsList = argsList })
}

// argCase appends arg to the args_list of the first job of the valid trial template.
func argCase(arg string) *essmsgpb.CreateExperimentRequest {
	return templateCase(func(tmpl *essmsgpb.Executable) {
		spec := trainerSpec(tmpl)
		spec.ArgsList = append(spec.ArgsList, arg)
	})
}

// fieldCase mutates the spec of the second job of the valid trial template with fn.
func fieldCase(fn func(spec *essmsgpb.ExecutableSpec)) *essmsgpb.CreateExperimentRequest {
	return templateCase(func(tmpl *essmsgpb.Executable) {
		fn(tmpl.GetJobset().GetJobs()[1].GetSpec())
	})
}
