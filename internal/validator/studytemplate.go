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
	"fmt"
	"maps"
	"regexp"
	"slices"
	"strings"

	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/grpcerr"
)

const (
	studyTrialTemplatePrefix     = "experiment.study_config.trial_template"
	studyTrialExecutablePrefix   = studyTrialTemplatePrefix + ".executable"
	trialPlaceholderPrefix       = "${trial."
	reservedInputPlaceholderPref = "${input."
)

// safeTrialCategoricalValueRegex restricts categorical parameter values substituted into
// ${trial.<parameter_id>} placeholders to shell-safe ASCII characters.
var safeTrialCategoricalValueRegex = regexp.MustCompile(`^[A-Za-z0-9_.:/=+-]+$`)

// validateStudyTrialTemplate validates StudyConfig.trial_template, including its JobSet executable,
// optional priority, and ${trial.<parameter_id>} placeholder merge rules.
func validateStudyTrialTemplate(cfg *essmsgpb.StudyConfig) error {
	tmpl := cfg.GetTrialTemplate()
	if tmpl == nil {
		return fmt.Errorf("%s cannot be nil: %w", studyTrialTemplatePrefix, grpcerr.ErrInvalidArgument)
	}
	if err := validateJobSetExecutable(tmpl.GetExecutable(), studyTrialExecutablePrefix); err != nil {
		return err
	}
	if priority := tmpl.GetPriority(); !isKnownEnumValue(priority) {
		return fmt.Errorf("%s.priority %d is not a known priority: %w", studyTrialTemplatePrefix, priority, grpcerr.ErrInvalidArgument)
	}
	return validateStudyTrialPlaceholders(cfg.GetParameters(), tmpl.GetExecutable().GetJobset().GetJobs())
}

// validateStudyTrialPlaceholders enforces the two study parameter-delivery modes across all jobs:
// single-job append (no placeholders) or explicit ${trial.<parameter_id>} substitution in args_list.
func validateStudyTrialPlaceholders(params []*essmsgpb.ParameterSpec, jobs []*essmsgpb.KubernetesJob) error {
	declared := make(map[string]*essmsgpb.ParameterSpec, len(params))
	for _, p := range params {
		declared[p.GetParameterId()] = p
	}
	referenced := make(map[string]bool, len(params))
	for i, job := range jobs {
		jobPrefix := fmt.Sprintf("%s.jobset.jobs[%d]", studyTrialExecutablePrefix, i)
		if err := scanJobPlaceholders(job, jobPrefix, declared, referenced); err != nil {
			return err
		}
	}
	if len(referenced) == 0 {
		if len(jobs) > 1 {
			return fmt.Errorf("%s.jobset.jobs with multiple jobs (%d) must reference study parameters via ${trial.<parameter_id>} placeholders in args_list: %w", studyTrialExecutablePrefix, len(jobs), grpcerr.ErrInvalidArgument)
		}
		return nil
	}
	return validateReferencedStudyParameters(params, referenced)
}

func scanJobPlaceholders(job *essmsgpb.KubernetesJob, jobPrefix string, declared map[string]*essmsgpb.ParameterSpec, referenced map[string]bool) error {
	if err := scanContainerPlaceholders(job.GetSpec(), jobPrefix+".spec", declared, referenced); err != nil {
		return err
	}
	for i, sidecar := range job.GetSidecars() {
		if err := scanContainerPlaceholders(sidecar, fmt.Sprintf("%s.sidecars[%d]", jobPrefix, i), declared, referenced); err != nil {
			return err
		}
	}
	for i, initC := range job.GetInitContainers() {
		if err := scanContainerPlaceholders(initC, fmt.Sprintf("%s.init_containers[%d]", jobPrefix, i), declared, referenced); err != nil {
			return err
		}
	}
	return nil
}

func scanContainerPlaceholders(spec *essmsgpb.ExecutableSpec, specPrefix string, declared map[string]*essmsgpb.ParameterSpec, referenced map[string]bool) error {
	if err := validateNoForbiddenPlaceholders(spec, specPrefix); err != nil {
		return err
	}
	for i, arg := range spec.GetArgsList() {
		if err := scanArgPlaceholders(arg, fmt.Sprintf("%s.args_list[%d]", specPrefix, i), declared, referenced); err != nil {
			return err
		}
	}
	return nil
}

func validateNoForbiddenPlaceholders(spec *essmsgpb.ExecutableSpec, specPrefix string) error {
	if err := rejectDisallowedPlaceholder(spec.GetDockerImage(), specPrefix+".docker_image"); err != nil {
		return err
	}
	for i, cmd := range spec.GetCommand() {
		if err := rejectDisallowedPlaceholder(cmd, fmt.Sprintf("%s.command[%d]", specPrefix, i)); err != nil {
			return err
		}
	}
	if err := validateMapNoPlaceholders(spec.GetArgs(), specPrefix+".args"); err != nil {
		return err
	}
	if err := validateMapNoPlaceholders(spec.GetEnvVars(), specPrefix+".env_vars"); err != nil {
		return err
	}
	return validateEnvListNoPlaceholders(spec.GetEnv(), specPrefix+".env")
}

func validateMapNoPlaceholders(m map[string]string, field string) error {
	for _, k := range slices.Sorted(maps.Keys(m)) {
		if err := rejectDisallowedPlaceholder(k, fmt.Sprintf("%s key %q", field, k)); err != nil {
			return err
		}
		if err := rejectDisallowedPlaceholder(m[k], fmt.Sprintf("%s[%q]", field, k)); err != nil {
			return err
		}
	}
	return nil
}

func validateEnvListNoPlaceholders(envs []*essmsgpb.EnvVar, field string) error {
	for i, ev := range envs {
		if err := rejectDisallowedPlaceholder(ev.GetName(), fmt.Sprintf("%s[%d].name", field, i)); err != nil {
			return err
		}
		if err := rejectDisallowedPlaceholder(ev.GetValue(), fmt.Sprintf("%s[%d].value", field, i)); err != nil {
			return err
		}
	}
	return nil
}

func rejectDisallowedPlaceholder(val, field string) error {
	if strings.Contains(val, reservedInputPlaceholderPref) {
		return fmt.Errorf("%s cannot contain reserved ${input.*} placeholder: %w", field, grpcerr.ErrInvalidArgument)
	}
	if strings.Contains(val, trialPlaceholderPrefix) {
		return fmt.Errorf("%s cannot contain ${trial.*} placeholder (allowed only in args_list): %w", field, grpcerr.ErrInvalidArgument)
	}
	return nil
}

func scanArgPlaceholders(arg, field string, declared map[string]*essmsgpb.ParameterSpec, referenced map[string]bool) error {
	if strings.Contains(arg, reservedInputPlaceholderPref) {
		return fmt.Errorf("%s cannot contain reserved ${input.*} placeholder: %w", field, grpcerr.ErrInvalidArgument)
	}
	rest := arg
	for {
		idx := strings.Index(rest, trialPlaceholderPrefix)
		if idx < 0 {
			return nil
		}
		after := rest[idx+len(trialPlaceholderPrefix):]
		end := strings.IndexByte(after, '}')
		if end < 0 {
			return fmt.Errorf("%s contains unclosed ${trial. placeholder: %w", field, grpcerr.ErrInvalidArgument)
		}
		paramID := after[:end]
		if paramID == "" {
			return fmt.Errorf("%s contains empty ${trial.} placeholder: %w", field, grpcerr.ErrInvalidArgument)
		}
		if _, ok := declared[paramID]; !ok {
			return fmt.Errorf("%s references undeclared study parameter %q: %w", field, paramID, grpcerr.ErrInvalidArgument)
		}
		referenced[paramID] = true
		rest = after[end+1:]
	}
}

func validateReferencedStudyParameters(params []*essmsgpb.ParameterSpec, referenced map[string]bool) error {
	for i, p := range params {
		id := p.GetParameterId()
		if !referenced[id] {
			return fmt.Errorf("experiment.study_config.parameters[%d] (%q) is not referenced by any ${trial.%s} placeholder in trial_template: %w", i, id, id, grpcerr.ErrInvalidArgument)
		}
		cat := p.GetCategoricalValueSpec()
		if cat == nil {
			continue
		}
		for j, val := range cat.GetValues() {
			if !safeTrialCategoricalValueRegex.MatchString(val) {
				return fmt.Errorf("experiment.study_config.parameters[%d].categorical_value_spec.values[%d] %q must match %s when referenced by ${trial.%s}: %w", i, j, val, safeTrialCategoricalValueRegex.String(), id, grpcerr.ErrInvalidArgument)
			}
		}
	}
	return nil
}
