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
	"fmt"
	"maps"
	"math"
	"slices"
	"strconv"
	"strings"

	structpb "google.golang.org/protobuf/types/known/structpb"
	esspb "xmanager_cloud/api/protos/experiment"
)

const trialPlaceholderPrefix = "${trial."

type resolvedJobContainerArgs struct {
	primaryArgsList  []string
	initArgsLists    [][]string
	sidecarArgsLists [][]string
}

func resolveTrialJobContainerArgs(workUnit *esspb.WorkUnit) ([]resolvedJobContainerArgs, error) {
	fields := workUnit.GetParameters().GetFields()
	if len(fields) == 0 {
		return nil, nil
	}
	formattedParams, err := formatTrialParameters(fields)
	if err != nil {
		return nil, err
	}
	jobs := workUnit.GetExecutable().GetJobset().GetJobs()
	if hasTrialPlaceholder(jobs) {
		return substituteJobSetTrialPlaceholders(jobs, formattedParams)
	}
	return appendSingleJobTrialParams(jobs, formattedParams)
}

func formatTrialParameters(fields map[string]*structpb.Value) (map[string]string, error) {
	formatted := make(map[string]string, len(fields))
	for _, id := range slices.Sorted(maps.Keys(fields)) {
		val, err := formatTrialParameterValue(id, fields[id])
		if err != nil {
			return nil, err
		}
		formatted[id] = val
	}
	return formatted, nil
}

func formatTrialParameterValue(id string, val *structpb.Value) (string, error) {
	if val == nil {
		return "", fmt.Errorf("trial parameter %q has nil value", id)
	}
	switch v := val.GetKind().(type) {
	case *structpb.Value_NumberValue:
		return formatTrialNumber(id, v.NumberValue)
	case *structpb.Value_StringValue:
		return v.StringValue, nil
	default:
		return "", fmt.Errorf("trial parameter %q has unsupported value type %T", id, val.GetKind())
	}
}

func formatTrialNumber(id string, v float64) (string, error) {
	if math.IsNaN(v) || math.IsInf(v, 0) {
		return "", fmt.Errorf("trial parameter %q must be a finite number, got %v", id, v)
	}
	if v == 0 {
		v = 0
	}
	if math.Trunc(v) == v && math.Abs(v) < float64(int64(1)<<53) {
		return strconv.FormatInt(int64(v), 10), nil
	}
	return strconv.FormatFloat(v, 'g', -1, 64), nil
}

func hasTrialPlaceholder(jobs []*esspb.KubernetesJob) bool {
	for _, job := range jobs {
		if job == nil {
			continue
		}
		if specHasTrialPlaceholder(job.GetSpec()) ||
			specsHaveTrialPlaceholder(job.GetInitContainers()) ||
			specsHaveTrialPlaceholder(job.GetSidecars()) {
			return true
		}
	}
	return false
}

func specsHaveTrialPlaceholder(specs []*esspb.ExecutableSpec) bool {
	for _, spec := range specs {
		if specHasTrialPlaceholder(spec) {
			return true
		}
	}
	return false
}

func specHasTrialPlaceholder(spec *esspb.ExecutableSpec) bool {
	for _, arg := range spec.GetArgsList() {
		if strings.Contains(arg, trialPlaceholderPrefix) {
			return true
		}
	}
	return false
}

func appendSingleJobTrialParams(jobs []*esspb.KubernetesJob, formattedParams map[string]string) ([]resolvedJobContainerArgs, error) {
	var nonNilJob *esspb.KubernetesJob
	nonNilIdx := -1
	nonNilCount := 0
	for i, job := range jobs {
		if job == nil {
			continue
		}
		nonNilCount++
		if nonNilCount > 1 {
			return nil, fmt.Errorf("multi-job jobset (%d jobs) requires explicit ${trial.<parameter_id>} placeholders in args_list", len(jobs))
		}
		nonNilJob = job
		nonNilIdx = i
	}
	if nonNilJob == nil {
		return nil, fmt.Errorf("trial parameters require at least one non-nil job in jobset")
	}
	if nonNilJob.GetSpec() == nil {
		return nil, fmt.Errorf("trial parameter injection requires a non-nil primary container spec")
	}
	existing := nonNilJob.GetSpec().GetArgsList()
	argsList := make([]string, 0, len(existing)+len(formattedParams))
	argsList = append(argsList, existing...)
	for _, id := range slices.Sorted(maps.Keys(formattedParams)) {
		argsList = append(argsList, fmt.Sprintf("--%s=%s", id, formattedParams[id]))
	}
	resolved := make([]resolvedJobContainerArgs, len(jobs))
	resolved[nonNilIdx] = resolvedJobContainerArgs{primaryArgsList: argsList}
	return resolved, nil
}

func substituteJobSetTrialPlaceholders(jobs []*esspb.KubernetesJob, formattedParams map[string]string) ([]resolvedJobContainerArgs, error) {
	resolved := make([]resolvedJobContainerArgs, len(jobs))
	for i, job := range jobs {
		if job == nil {
			continue
		}
		if spec := job.GetSpec(); spec != nil {
			primaryArgs, err := substituteArgsList(spec.GetArgsList(), formattedParams)
			if err != nil {
				return nil, err
			}
			resolved[i].primaryArgsList = primaryArgs
		}
		initArgs, err := substituteContainerSliceArgs(job.GetInitContainers(), formattedParams)
		if err != nil {
			return nil, err
		}
		resolved[i].initArgsLists = initArgs
		sidecarArgs, err := substituteContainerSliceArgs(job.GetSidecars(), formattedParams)
		if err != nil {
			return nil, err
		}
		resolved[i].sidecarArgsLists = sidecarArgs
	}
	return resolved, nil
}

func substituteContainerSliceArgs(specs []*esspb.ExecutableSpec, formattedParams map[string]string) ([][]string, error) {
	if len(specs) == 0 {
		return nil, nil
	}
	out := make([][]string, len(specs))
	for i, spec := range specs {
		args, err := substituteArgsList(spec.GetArgsList(), formattedParams)
		if err != nil {
			return nil, err
		}
		out[i] = args
	}
	return out, nil
}

func substituteArgsList(argsList []string, formattedParams map[string]string) ([]string, error) {
	if len(argsList) == 0 {
		return nil, nil
	}
	out := make([]string, len(argsList))
	for i, arg := range argsList {
		substituted, err := substituteArgPlaceholders(arg, formattedParams)
		if err != nil {
			return nil, err
		}
		out[i] = substituted
	}
	return out, nil
}

func substituteArgPlaceholders(arg string, formattedParams map[string]string) (string, error) {
	if !strings.Contains(arg, trialPlaceholderPrefix) {
		return arg, nil
	}
	var b strings.Builder
	for rest := arg; ; {
		idx := strings.Index(rest, trialPlaceholderPrefix)
		if idx < 0 {
			b.WriteString(rest)
			return b.String(), nil
		}
		b.WriteString(rest[:idx])
		after := rest[idx+len(trialPlaceholderPrefix):]
		end := strings.IndexByte(after, '}')
		if end < 0 {
			return "", fmt.Errorf("unclosed ${trial. placeholder in %q", arg)
		}
		paramID := after[:end]
		if paramID == "" {
			return "", fmt.Errorf("empty ${trial.} placeholder in %q", arg)
		}
		if strings.Contains(paramID, "${") {
			return "", fmt.Errorf("nested ${ inside trial placeholder in %q", arg)
		}
		val, ok := formattedParams[paramID]
		if !ok {
			return "", fmt.Errorf("unknown trial parameter %q in placeholder", paramID)
		}
		b.WriteString(val)
		rest = after[end+1:]
	}
}
