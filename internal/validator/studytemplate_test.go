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

	fieldmaskpb "google.golang.org/protobuf/types/known/fieldmaskpb"
	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/prototest"
)

func baselineContainerSpec(args ...string) *essmsgpb.ExecutableSpec {
	return &essmsgpb.ExecutableSpec{
		DockerImage: "gcr.io/example/worker:v1",
		ArgsList:    args,
		Resources: &essmsgpb.ResourceSet{
			Resources: &essmsgpb.ResourceSet_CpuResources{
				CpuResources: &essmsgpb.CpuResources{
					CpuMillicores: 500,
					MemoryBytes:   1 << 29,
				},
			},
		},
	}
}

func baselineTrialJob(name string, args ...string) *essmsgpb.KubernetesJob {
	return &essmsgpb.KubernetesJob{
		Name:     name,
		Replicas: 1,
		Spec:     baselineContainerSpec(args...),
	}
}

// allStudyParamArgs returns args_list flags covering all four baseline StudyConfig() parameters.
func allStudyParamArgs() []string {
	return []string{
		"--lr=${trial.learning_rate}",
		"batch_size=${trial.batch_size}",
		"--opt=${trial.optimizer}",
		"--dropout=${trial.dropout}",
	}
}

func TestValidateCreateExperimentRequest_StudyTrialTemplate(t *testing.T) {
	tests := []struct {
		name          string
		mutate        func(cfg *essmsgpb.StudyConfig)
		wantErr       error
		wantMsgPrefix string
	}{
		{
			name:   "single_job_append_no_placeholders",
			mutate: nil,
		},
		{
			name: "single_job_append_empty_args_list_unspecified_priority",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				cfg.TrialTemplate.Priority = essmsgpb.Priority_PRIORITY_UNSPECIFIED
				cfg.TrialTemplate.Executable.GetJobset().Jobs[0].Spec.ArgsList = nil
			},
		},
		{
			name: "priority_high_accepted",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				cfg.TrialTemplate.Priority = essmsgpb.Priority_HIGH
			},
		},
		{
			name: "nil_trial_template",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				cfg.TrialTemplate = nil
			},
			wantErr:       grpcerr.ErrInvalidArgument,
			wantMsgPrefix: "experiment.study_config.trial_template cannot be nil",
		},
		{
			name: "nil_executable",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				cfg.TrialTemplate.Executable = nil
			},
			wantErr:       grpcerr.ErrInvalidArgument,
			wantMsgPrefix: "experiment.study_config.trial_template.executable cannot be nil",
		},
		{
			name: "nil_scheduling_constraints_uses_study_prefix",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				cfg.TrialTemplate.Executable.SchedulingConstraints = nil
			},
			wantErr:       grpcerr.ErrInvalidArgument,
			wantMsgPrefix: "experiment.study_config.trial_template.executable.scheduling_constraints cannot be nil",
		},
		{
			name: "nil_jobset_uses_study_prefix",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				cfg.TrialTemplate.Executable.Type = nil
			},
			wantErr:       grpcerr.ErrInvalidArgument,
			wantMsgPrefix: "experiment.study_config.trial_template.executable.jobset cannot be nil",
		},
		{
			name: "invalid_job_replicas_uses_study_prefix",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				cfg.TrialTemplate.Executable.GetJobset().Jobs[0].Replicas = 0
			},
			wantErr:       grpcerr.ErrInvalidArgument,
			wantMsgPrefix: "experiment.study_config.trial_template.executable.jobset.jobs.replicas",
		},
		{
			name: "invalid_queue_name_uses_study_prefix",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				cfg.TrialTemplate.Executable.SchedulingConstraints.QueueName = ""
			},
			wantErr:       grpcerr.ErrInvalidArgument,
			wantMsgPrefix: "experiment.study_config.trial_template.executable.scheduling_constraints.queue_name",
		},
		{
			name: "unknown_priority_rejected",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				cfg.TrialTemplate.Priority = essmsgpb.Priority(-1)
			},
			wantErr:       grpcerr.ErrInvalidArgument,
			wantMsgPrefix: "experiment.study_config.trial_template.priority",
		},
		{
			name: "single_job_with_placeholders_covering_all_params",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				cfg.TrialTemplate.Executable.GetJobset().Jobs[0].Spec.ArgsList = allStudyParamArgs()
			},
		},
		{
			name: "multi_job_with_shared_param_sidecar_and_init_container",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				trainer := baselineTrialJob("trainer", "--train_lr=${trial.learning_rate}", "batch_size=${trial.batch_size}")
				trainer.InitContainers = []*essmsgpb.ExecutableSpec{
					baselineContainerSpec("--warmup_opt=${trial.optimizer}"),
				}
				evaluator := baselineTrialJob("evaluator", "--eval_learning_rate=${trial.learning_rate}")
				evaluator.Sidecars = []*essmsgpb.ExecutableSpec{
					baselineContainerSpec("dropout=${trial.dropout}"),
				}
				cfg.TrialTemplate.Executable.GetJobset().Jobs = []*essmsgpb.KubernetesJob{trainer, evaluator}
			},
		},
		{
			name: "multi_job_without_placeholders_rejected",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				cfg.TrialTemplate.Executable.GetJobset().Jobs = []*essmsgpb.KubernetesJob{
					baselineTrialJob("trainer", "--epochs=5"),
					baselineTrialJob("evaluator", "--eval=true"),
				}
			},
			wantErr:       grpcerr.ErrInvalidArgument,
			wantMsgPrefix: "experiment.study_config.trial_template.executable.jobset.jobs with multiple jobs",
		},
		{
			name: "unknown_trial_parameter_rejected",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				args := append(allStudyParamArgs(), "--extra=${trial.foo}")
				cfg.TrialTemplate.Executable.GetJobset().Jobs[0].Spec.ArgsList = args
			},
			wantErr: grpcerr.ErrInvalidArgument,
		},
		{
			name: "empty_trial_placeholder_rejected",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				args := append(allStudyParamArgs(), "${trial.}")
				cfg.TrialTemplate.Executable.GetJobset().Jobs[0].Spec.ArgsList = args
			},
			wantErr: grpcerr.ErrInvalidArgument,
		},
		{
			name: "unclosed_trial_placeholder_rejected",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				args := append(allStudyParamArgs(), "--lr=${trial.learning_rate")
				cfg.TrialTemplate.Executable.GetJobset().Jobs[0].Spec.ArgsList = args
			},
			wantErr: grpcerr.ErrInvalidArgument,
		},
		{
			name: "bare_unclosed_trial_prefix_rejected",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				cfg.TrialTemplate.Executable.GetJobset().Jobs[0].Spec.ArgsList = []string{"${trial."}
			},
			wantErr: grpcerr.ErrInvalidArgument,
		},
		{
			name: "unreferenced_study_parameter_when_placeholders_used",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				// Omit ${trial.dropout}.
				cfg.TrialTemplate.Executable.GetJobset().Jobs[0].Spec.ArgsList = []string{
					"--lr=${trial.learning_rate}",
					"--bs=${trial.batch_size}",
					"--opt=${trial.optimizer}",
				}
			},
			wantErr:       grpcerr.ErrInvalidArgument,
			wantMsgPrefix: "experiment.study_config.parameters[3]",
		},
		{
			name: "reserved_input_placeholder_in_args_list_rejected",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				cfg.TrialTemplate.Executable.GetJobset().Jobs[0].Spec.ArgsList = []string{"--ckpt=${input.ckpt}"}
			},
			wantErr: grpcerr.ErrInvalidArgument,
		},
		{
			name: "shell_variables_and_empty_or_multibyte_args_pass_through",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				job := cfg.TrialTemplate.Executable.GetJobset().Jobs[0]
				job.Spec.Command = []string{"/bin/sh", "-c"}
				job.Spec.ArgsList = []string{
					"",
					"echo ${VAR} ${HOME}/runs/${trial_dir} ${trial} $PATH --label=実験_${trial.learning_rate}_α",
					"${trial.batch_size}:${trial.optimizer}:${trial.dropout}",
					"--fallback=${DEFAULT_LR:-${trial.learning_rate}}",
				}
				job.Spec.Env = []*essmsgpb.EnvVar{
					{Name: "POD_IP", Source: &essmsgpb.EnvVar_ValueFrom{ValueFrom: &essmsgpb.EnvVarSource{Reference: &essmsgpb.EnvVarSource_FieldRef{FieldRef: &essmsgpb.FieldRef{FieldPath: "status.podIP"}}}}},
					{Name: "SHELL_EXPR", Source: &essmsgpb.EnvVar_Value{Value: "${HOME}/out"}},
				}
			},
		},
		{
			name: "multibyte_inside_trial_placeholder_rejected",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				args := append(allStudyParamArgs(), "${trial.学習率}")
				cfg.TrialTemplate.Executable.GetJobset().Jobs[0].Spec.ArgsList = args
			},
			wantErr: grpcerr.ErrInvalidArgument,
		},
		{
			name: "nested_shell_inside_trial_placeholder_rejected",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				args := append(allStudyParamArgs(), "${trial.${VAR}}")
				cfg.TrialTemplate.Executable.GetJobset().Jobs[0].Spec.ArgsList = args
			},
			wantErr: grpcerr.ErrInvalidArgument,
		},
		{
			name: "nested_trial_inside_trial_placeholder_rejected",
			mutate: func(cfg *essmsgpb.StudyConfig) {
				args := append(allStudyParamArgs(), "${trial.${trial.learning_rate}}")
				cfg.TrialTemplate.Executable.GetJobset().Jobs[0].Spec.ArgsList = args
			},
			wantErr: grpcerr.ErrInvalidArgument,
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			req := studyConfigCase(tc.mutate)
			err := ValidateCreateExperimentRequest(req)
			if !errors.Is(err, tc.wantErr) {
				t.Fatalf("ValidateCreateExperimentRequest() error = %v, want %v", err, tc.wantErr)
			}
			if tc.wantMsgPrefix != "" && (err == nil || !strings.HasPrefix(err.Error(), tc.wantMsgPrefix)) {
				t.Errorf("ValidateCreateExperimentRequest() error = %q, want prefix %q", err, tc.wantMsgPrefix)
			}
		})
	}
}

func TestValidateCreateExperimentRequest_StudyTrialTemplateForbiddenLocations(t *testing.T) {
	for _, token := range []struct {
		label string
		val   string
	}{
		{label: "trial", val: "${trial.learning_rate}"},
		{label: "input", val: "${input.ckpt}"},
	} {
		cases := []struct {
			name  string
			apply func(spec *essmsgpb.ExecutableSpec)
		}{
			{
				name:  "docker_image_" + token.label,
				apply: func(s *essmsgpb.ExecutableSpec) { s.DockerImage = "gcr.io/example/img:" + token.val },
			},
			{
				name:  "command_" + token.label,
				apply: func(s *essmsgpb.ExecutableSpec) { s.Command = []string{"python", token.val} },
			},
			{
				name:  "deprecated_args_key_" + token.label,
				apply: func(s *essmsgpb.ExecutableSpec) { s.Args = map[string]string{token.val: "1"} },
			},
			{
				name:  "deprecated_args_value_" + token.label,
				apply: func(s *essmsgpb.ExecutableSpec) { s.Args = map[string]string{"lr": token.val} },
			},
			{
				name:  "deprecated_env_vars_key_" + token.label,
				apply: func(s *essmsgpb.ExecutableSpec) { s.EnvVars = map[string]string{token.val: "1"} },
			},
			{
				name:  "deprecated_env_vars_value_" + token.label,
				apply: func(s *essmsgpb.ExecutableSpec) { s.EnvVars = map[string]string{"LR": token.val} },
			},
			{
				name: "structured_env_name_" + token.label,
				apply: func(s *essmsgpb.ExecutableSpec) {
					s.Env = []*essmsgpb.EnvVar{{Name: token.val, Source: &essmsgpb.EnvVar_Value{Value: "1"}}}
				},
			},
			{
				name: "structured_env_literal_value_" + token.label,
				apply: func(s *essmsgpb.ExecutableSpec) {
					s.Env = []*essmsgpb.EnvVar{{Name: "LR", Source: &essmsgpb.EnvVar_Value{Value: token.val}}}
				},
			},
		}

		for _, c := range cases {
			for _, containerKind := range []string{"spec", "sidecar", "init_container"} {
				t.Run(containerKind+"_"+c.name, func(t *testing.T) {
					req := studyConfigCase(func(cfg *essmsgpb.StudyConfig) {
						job := cfg.TrialTemplate.Executable.GetJobset().Jobs[0]
						job.Spec.ArgsList = allStudyParamArgs()
						switch containerKind {
						case "spec":
							c.apply(job.Spec)
						case "sidecar":
							sc := baselineContainerSpec()
							c.apply(sc)
							job.Sidecars = []*essmsgpb.ExecutableSpec{sc}
						case "init_container":
							ic := baselineContainerSpec()
							c.apply(ic)
							job.InitContainers = []*essmsgpb.ExecutableSpec{ic}
						}
					})
					if err := ValidateCreateExperimentRequest(req); !errors.Is(err, grpcerr.ErrInvalidArgument) {
						t.Errorf("ValidateCreateExperimentRequest() = %v, want %v", err, grpcerr.ErrInvalidArgument)
					}
				})
			}
		}
	}
}

func TestValidateCreateExperimentRequest_StudyTrialTemplateCategoricalCharset(t *testing.T) {
	tests := []struct {
		name    string
		values  []string
		wantErr error
	}{
		{
			name:   "all_safe_charset_symbols_accepted",
			values: []string{"adam_W-1.0", "gs://bucket/path:v2+fp16=true", "RMSProp09"},
		},
		{name: "whitespace_space_rejected", values: []string{"adam w"}, wantErr: grpcerr.ErrInvalidArgument},
		{name: "whitespace_tab_rejected", values: []string{"adam\tw"}, wantErr: grpcerr.ErrInvalidArgument},
		{name: "whitespace_newline_rejected", values: []string{"adam\nw"}, wantErr: grpcerr.ErrInvalidArgument},
		{name: "single_quote_rejected", values: []string{"adam'1"}, wantErr: grpcerr.ErrInvalidArgument},
		{name: "double_quote_rejected", values: []string{`adam"1`}, wantErr: grpcerr.ErrInvalidArgument},
		{name: "semicolon_rejected", values: []string{"adam;id"}, wantErr: grpcerr.ErrInvalidArgument},
		{name: "dollar_rejected", values: []string{"$HOME"}, wantErr: grpcerr.ErrInvalidArgument},
		{name: "backtick_rejected", values: []string{"`id`"}, wantErr: grpcerr.ErrInvalidArgument},
		{name: "open_paren_rejected", values: []string{"adam("}, wantErr: grpcerr.ErrInvalidArgument},
		{name: "close_paren_rejected", values: []string{"adam)"}, wantErr: grpcerr.ErrInvalidArgument},
		{name: "pipe_rejected", values: []string{"adam|sgd"}, wantErr: grpcerr.ErrInvalidArgument},
		{name: "ampersand_rejected", values: []string{"adam&sgd"}, wantErr: grpcerr.ErrInvalidArgument},
		{name: "non_ascii_accented_rejected", values: []string{"café"}, wantErr: grpcerr.ErrInvalidArgument},
		{name: "non_ascii_cjk_rejected", values: []string{"日本語"}, wantErr: grpcerr.ErrInvalidArgument},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			req := prototest.Modify(
				parameterCase(categoricalParam(essmsgpb.ParameterSpec_SCALE_TYPE_UNSPECIFIED, tc.values...)),
				func(r *essmsgpb.CreateExperimentRequest) {
					r.Experiment.GetStudyConfig().TrialTemplate.Executable.GetJobset().Jobs[0].Spec.ArgsList = []string{"--x=${trial.x}"}
				},
			)
			if err := ValidateCreateExperimentRequest(req); !errors.Is(err, tc.wantErr) {
				t.Errorf("ValidateCreateExperimentRequest(%v) = %v, want %v", tc.values, err, tc.wantErr)
			}
		})
	}
}

func TestValidateUpdateExperimentRequest_StudyTrialTemplateImmutable(t *testing.T) {
	for _, maskPath := range []string{
		"study_config.trial_template",
		"study_config.trial_template.priority",
		"study_config.trial_template.executable",
	} {
		t.Run(maskPath, func(t *testing.T) {
			req := &essmsgpb.UpdateExperimentRequest{
				Experiment: &essmsgpb.Experiment{Name: "experiments/1"},
				UpdateMask: &fieldmaskpb.FieldMask{Paths: []string{maskPath}},
			}
			if err := ValidateUpdateExperimentRequest(req); !errors.Is(err, grpcerr.ErrInvalidArgument) {
				t.Errorf("ValidateUpdateExperimentRequest(%q) = %v, want %v", maskPath, err, grpcerr.ErrInvalidArgument)
			}
		})
	}
}
