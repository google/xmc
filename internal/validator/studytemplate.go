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
	"slices"

	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/studytrial/placeholder"
)

// templateContainer is one container spec of a trial template with its location for messages.
type templateContainer struct {
	path string
	spec *essmsgpb.ExecutableSpec
}

// validateTrialTemplate validates the optional trial_template of cfg: a valid JobSet executable
// whose `${trial.<id>}` placeholders, allowed only in args_list, reference study parameters. When
// any placeholder is used, every parameter must be referenced; a multi-job template must use
// placeholders because parameters are appended as flags only to a single job.
func validateTrialTemplate(cfg *essmsgpb.StudyConfig) error {
	tmpl := cfg.GetTrialTemplate()
	if tmpl == nil {
		return nil
	}
	if err := validateJobSetExecutable(tmpl); err != nil {
		return fmt.Errorf("trial_template: %w", err)
	}
	referenced, err := trialTemplateReferences(templateContainers(tmpl.GetJobset()))
	if err != nil {
		return fmt.Errorf("trial_template.%w", err)
	}
	return validateTrialTemplateCoverage(cfg, referenced)
}

// validateTrialTemplateCoverage checks the referenced parameter IDs against the study parameters.
func validateTrialTemplateCoverage(cfg *essmsgpb.StudyConfig, referenced map[string]bool) error {
	params := make(map[string]bool, len(cfg.GetParameters()))
	for _, p := range cfg.GetParameters() {
		params[p.GetParameterId()] = true
	}
	for _, id := range slices.Sorted(maps.Keys(referenced)) {
		if !params[id] {
			return fmt.Errorf("trial_template references unknown study parameter ${trial.%s}: %w", id, grpcerr.ErrInvalidArgument)
		}
	}
	if len(referenced) == 0 {
		if len(cfg.GetTrialTemplate().GetJobset().GetJobs()) > 1 {
			return fmt.Errorf("trial_template with more than one job must place every study parameter with ${trial.<parameter_id>} placeholders in args_list: %w", grpcerr.ErrInvalidArgument)
		}
		return nil
	}
	for _, p := range cfg.GetParameters() {
		if !referenced[p.GetParameterId()] {
			return fmt.Errorf("trial_template uses placeholders but never references study parameter %q: %w", p.GetParameterId(), grpcerr.ErrInvalidArgument)
		}
	}
	return nil
}

// templateContainers lists the primary, init and sidecar container specs of every job.
func templateContainers(jobset *essmsgpb.JobSetExecutable) []templateContainer {
	var containers []templateContainer
	for i, job := range jobset.GetJobs() {
		prefix := fmt.Sprintf("jobset.jobs[%d]", i)
		containers = append(containers, templateContainer{path: prefix + ".spec", spec: job.GetSpec()})
		for j, spec := range job.GetInitContainers() {
			containers = append(containers, templateContainer{path: fmt.Sprintf("%s.init_containers[%d]", prefix, j), spec: spec})
		}
		for j, spec := range job.GetSidecars() {
			containers = append(containers, templateContainer{path: fmt.Sprintf("%s.sidecars[%d]", prefix, j), spec: spec})
		}
	}
	return containers
}

// trialTemplateReferences returns the trial parameter IDs referenced in the args_list of
// containers. It rejects malformed and `${input.*}` placeholders, and placeholders outside
// args_list.
func trialTemplateReferences(containers []templateContainer) (map[string]bool, error) {
	referenced := make(map[string]bool)
	for _, c := range containers {
		if field, ok := placeholderOutsideArgsList(c.spec); ok {
			return nil, fmt.Errorf("%s.%s cannot contain ${trial.*} or ${input.*} placeholders, use args_list: %w", c.path, field, grpcerr.ErrInvalidArgument)
		}
		for i, arg := range c.spec.GetArgsList() {
			if err := collectArgReferences(arg, referenced); err != nil {
				return nil, fmt.Errorf("%s.args_list[%d]: %v: %w", c.path, i, err, grpcerr.ErrInvalidArgument)
			}
		}
	}
	return referenced, nil
}

// collectArgReferences adds the trial parameter IDs that arg references to referenced.
func collectArgReferences(arg string, referenced map[string]bool) error {
	refs, err := placeholder.References(arg)
	if err != nil {
		return err
	}
	for _, ref := range refs {
		if ref.Namespace != placeholder.Trial {
			return fmt.Errorf("placeholder ${%s.%s} is reserved and not supported yet", ref.Namespace, ref.Name)
		}
		referenced[ref.Name] = true
	}
	return nil
}

// placeholderOutsideArgsList returns the name of the first spec field other than args_list that
// contains a placeholder, and whether there is one.
func placeholderOutsideArgsList(spec *essmsgpb.ExecutableSpec) (string, bool) {
	if placeholder.Contains(spec.GetDockerImage()) {
		return "docker_image", true
	}
	if slices.ContainsFunc(spec.GetCommand(), placeholder.Contains) {
		return "command", true
	}
	if slices.ContainsFunc(spec.GetEnv(), envVarContainsPlaceholder) {
		return "env", true
	}
	if mapContainsPlaceholder(spec.GetArgs()) {
		return "args", true
	}
	if mapContainsPlaceholder(spec.GetEnvVars()) {
		return "env_vars", true
	}
	return "", false
}

// envVarContainsPlaceholder reports whether the name or literal value of env has a placeholder.
func envVarContainsPlaceholder(env *essmsgpb.EnvVar) bool {
	return placeholder.Contains(env.GetName()) || placeholder.Contains(env.GetValue())
}

// mapContainsPlaceholder reports whether a key or value of m has a placeholder.
func mapContainsPlaceholder(m map[string]string) bool {
	for k, v := range m {
		if placeholder.Contains(k) || placeholder.Contains(v) {
			return true
		}
	}
	return false
}
