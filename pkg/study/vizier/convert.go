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
	"fmt"
	"math"
	"slices"
	"strings"

	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/structpb"
	spb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/pkg/study"
	"xmanager_cloud/pkg/study/vizierpb"
)

func invalidParamErr(idx int, msg string) error {
	return fmt.Errorf("%w: parameter[%d] %s", study.ErrInvalidStudyConfig, idx, msg)
}

// ToStudySpec converts an XMC StudyConfig to an OSS Vizier StudySpec without mutating cfg.
// All validation errors wrap study.ErrInvalidStudyConfig and omit user-supplied payload strings.
func ToStudySpec(cfg *spb.StudyConfig) (*vizierpb.StudySpec, error) {
	if cfg == nil || cfg.GetAlgorithm() == "" || len(cfg.GetParameters()) == 0 {
		return nil, fmt.Errorf("%w: study config requires non-empty algorithm and parameters", study.ErrInvalidStudyConfig)
	}
	metrics, err := convertMetrics(cfg.GetMetrics())
	if err != nil {
		return nil, err
	}
	seenParams := make(map[string]struct{}, len(cfg.GetParameters()))
	params := make([]*vizierpb.StudySpec_ParameterSpec, 0, len(cfg.GetParameters()))
	for i, p := range cfg.GetParameters() {
		converted, err := convertParameter(i, p, seenParams)
		if err != nil {
			return nil, err
		}
		params = append(params, converted)
	}
	return &vizierpb.StudySpec{Parameters: params, Metrics: metrics, Algorithm: cfg.GetAlgorithm()}, nil
}

func convertMetrics(metrics []*spb.MetricSpec) ([]*vizierpb.StudySpec_MetricSpec, error) {
	if len(metrics) != 1 || metrics[0] == nil || metrics[0].GetMetricId() == "" {
		return nil, fmt.Errorf("%w: expected 1 metric with non-empty metric_id", study.ErrInvalidStudyConfig)
	}
	var goal vizierpb.StudySpec_MetricSpec_GoalType
	switch metrics[0].GetGoal() {
	case spb.MetricSpec_MAXIMIZE:
		goal = vizierpb.StudySpec_MetricSpec_MAXIMIZE
	case spb.MetricSpec_MINIMIZE:
		goal = vizierpb.StudySpec_MetricSpec_MINIMIZE
	default:
		return nil, fmt.Errorf("%w: metric[0] unsupported goal %d", study.ErrInvalidStudyConfig, int32(metrics[0].GetGoal()))
	}
	return []*vizierpb.StudySpec_MetricSpec{{MetricId: metrics[0].GetMetricId(), Goal: goal}}, nil
}

func convertParameter(idx int, p *spb.ParameterSpec, seen map[string]struct{}) (*vizierpb.StudySpec_ParameterSpec, error) {
	if p == nil || p.GetParameterId() == "" {
		return nil, invalidParamErr(idx, "must have a non-empty parameter_id")
	}
	if _, dup := seen[p.GetParameterId()]; dup {
		return nil, invalidParamErr(idx, "duplicate parameter_id")
	}
	seen[p.GetParameterId()] = struct{}{}
	scale, err := convertScaleType(idx, p.GetScaleType())
	if err != nil {
		return nil, err
	}
	out := &vizierpb.StudySpec_ParameterSpec{ParameterId: p.GetParameterId(), ScaleType: scale}
	isLog := scale == vizierpb.StudySpec_ParameterSpec_UNIT_LOG_SCALE || scale == vizierpb.StudySpec_ParameterSpec_UNIT_REVERSE_LOG_SCALE
	switch v := p.GetParameterValueSpec().(type) {
	case *spb.ParameterSpec_DoubleValueSpec:
		out.ParameterValueSpec, err = convertDoubleSpec(idx, v.DoubleValueSpec, isLog)
	case *spb.ParameterSpec_IntegerValueSpec:
		out.ParameterValueSpec, err = convertIntegerSpec(idx, v.IntegerValueSpec, isLog)
	case *spb.ParameterSpec_CategoricalValueSpec:
		out.ParameterValueSpec, err = convertCategoricalSpec(idx, v.CategoricalValueSpec, scale)
	case *spb.ParameterSpec_DiscreteValueSpec:
		out.ParameterValueSpec, err = convertDiscreteSpec(idx, v.DiscreteValueSpec, isLog)
	default:
		return nil, invalidParamErr(idx, "missing parameter_value_spec")
	}
	if err != nil {
		return nil, err
	}
	return out, nil
}

var scaleTypeMap = map[spb.ParameterSpec_ScaleType]vizierpb.StudySpec_ParameterSpec_ScaleType{
	spb.ParameterSpec_SCALE_TYPE_UNSPECIFIED: vizierpb.StudySpec_ParameterSpec_SCALE_TYPE_UNSPECIFIED,
	spb.ParameterSpec_LINEAR:                 vizierpb.StudySpec_ParameterSpec_UNIT_LINEAR_SCALE,
	spb.ParameterSpec_LOG:                    vizierpb.StudySpec_ParameterSpec_UNIT_LOG_SCALE,
	spb.ParameterSpec_REVERSE_LOG:            vizierpb.StudySpec_ParameterSpec_UNIT_REVERSE_LOG_SCALE,
}

func convertScaleType(idx int, s spb.ParameterSpec_ScaleType) (vizierpb.StudySpec_ParameterSpec_ScaleType, error) {
	if mapped, ok := scaleTypeMap[s]; ok {
		return mapped, nil
	}
	return 0, fmt.Errorf("%w: parameter[%d] unsupported scale_type %d", study.ErrInvalidStudyConfig, idx, int32(s))
}

func convertDoubleSpec(idx int, s *spb.DoubleValueSpec, isLog bool) (*vizierpb.StudySpec_ParameterSpec_DoubleValueSpec_, error) {
	if s == nil || !isFinite(s.GetMinValue()) || !isFinite(s.GetMaxValue()) || s.GetMinValue() > s.GetMaxValue() || (isLog && s.GetMinValue() <= 0) {
		return nil, invalidParamErr(idx, "invalid double bounds")
	}
	return &vizierpb.StudySpec_ParameterSpec_DoubleValueSpec_{DoubleValueSpec: &vizierpb.StudySpec_ParameterSpec_DoubleValueSpec{MinValue: s.GetMinValue(), MaxValue: s.GetMaxValue()}}, nil
}

func convertIntegerSpec(idx int, s *spb.IntegerValueSpec, isLog bool) (*vizierpb.StudySpec_ParameterSpec_IntegerValueSpec_, error) {
	if s == nil || s.GetMinValue() > s.GetMaxValue() || (isLog && s.GetMinValue() <= 0) {
		return nil, invalidParamErr(idx, "invalid integer bounds")
	}
	return &vizierpb.StudySpec_ParameterSpec_IntegerValueSpec_{IntegerValueSpec: &vizierpb.StudySpec_ParameterSpec_IntegerValueSpec{MinValue: s.GetMinValue(), MaxValue: s.GetMaxValue()}}, nil
}

func convertCategoricalSpec(idx int, s *spb.CategoricalValueSpec, scale vizierpb.StudySpec_ParameterSpec_ScaleType) (*vizierpb.StudySpec_ParameterSpec_CategoricalValueSpec_, error) {
	if s == nil || len(s.GetValues()) == 0 || scale != vizierpb.StudySpec_ParameterSpec_SCALE_TYPE_UNSPECIFIED {
		return nil, invalidParamErr(idx, "invalid categorical spec or scale_type")
	}
	seen := make(map[string]struct{}, len(s.GetValues()))
	for _, v := range s.GetValues() {
		if _, dup := seen[v]; v == "" || dup {
			return nil, invalidParamErr(idx, "categorical values must be non-empty and unique")
		}
		seen[v] = struct{}{}
	}
	return &vizierpb.StudySpec_ParameterSpec_CategoricalValueSpec_{CategoricalValueSpec: &vizierpb.StudySpec_ParameterSpec_CategoricalValueSpec{Values: slices.Clone(s.GetValues())}}, nil
}

func convertDiscreteSpec(idx int, s *spb.DiscreteValueSpec, isLog bool) (*vizierpb.StudySpec_ParameterSpec_DiscreteValueSpec_, error) {
	if s == nil || len(s.GetValues()) == 0 {
		return nil, invalidParamErr(idx, "discrete values must not be empty")
	}
	for _, v := range s.GetValues() {
		if !isFinite(v) {
			return nil, invalidParamErr(idx, "discrete values must be finite")
		}
	}
	sorted := slices.Clone(s.GetValues())
	slices.Sort(sorted)
	for i := 1; i < len(sorted); i++ {
		if sorted[i] == sorted[i-1] {
			return nil, invalidParamErr(idx, "discrete values must be unique")
		}
	}
	if isLog && sorted[0] <= 0 {
		return nil, invalidParamErr(idx, "log-scaled discrete values must be positive")
	}
	return &vizierpb.StudySpec_ParameterSpec_DiscreteValueSpec_{DiscreteValueSpec: &vizierpb.StudySpec_ParameterSpec_DiscreteValueSpec{Values: sorted}}, nil
}

func isFinite(v float64) bool { return !math.IsNaN(v) && !math.IsInf(v, 0) }

// ToTrialSuggestions converts Vizier Trial protos into validated, deep-cloned TrialSuggestions.
func ToTrialSuggestions(trials []*vizierpb.Trial) ([]study.TrialSuggestion, error) {
	if len(trials) == 0 {
		return nil, nil
	}
	seenTrials := make(map[string]struct{}, len(trials))
	out := make([]study.TrialSuggestion, 0, len(trials))
	for i, t := range trials {
		trialID, err := extractTrialID(i, t, seenTrials)
		if err != nil {
			return nil, err
		}
		params, err := convertTrialParameters(i, t.GetParameters())
		if err != nil {
			return nil, err
		}
		out = append(out, study.TrialSuggestion{
			TrialID:    trialID,
			Parameters: params,
		})
	}
	return out, nil
}

func extractTrialID(idx int, t *vizierpb.Trial, seen map[string]struct{}) (string, error) {
	if t == nil {
		return "", fmt.Errorf("trial[%d] must not be nil", idx)
	}
	id, ok := parseTrialID(t)
	if !ok {
		return "", fmt.Errorf("trial[%d] missing valid trial id", idx)
	}
	if _, dup := seen[id]; dup {
		return "", fmt.Errorf("trial[%d] duplicate trial id %q", idx, id)
	}
	seen[id] = struct{}{}
	return id, nil
}

func parseTrialID(t *vizierpb.Trial) (string, bool) {
	if t == nil {
		return "", false
	}
	id := t.GetId()
	if id == "" {
		const marker = "/trials/"
		name := t.GetName()
		if pos := strings.LastIndex(name, marker); pos >= 0 {
			id = name[pos+len(marker):]
		}
	}
	if id == "" || strings.Contains(id, "/") {
		return "", false
	}
	return id, true
}

func convertTrialParameters(trialIdx int, params []*vizierpb.Trial_Parameter) (*structpb.Struct, error) {
	fields := make(map[string]*structpb.Value, len(params))
	for i, p := range params {
		if p == nil || p.GetParameterId() == "" {
			return nil, fmt.Errorf("trial[%d] parameter[%d] must have a non-empty parameter_id", trialIdx, i)
		}
		pid := p.GetParameterId()
		if _, dup := fields[pid]; dup {
			return nil, fmt.Errorf("trial[%d] parameter[%d] duplicate parameter_id %q", trialIdx, i, pid)
		}
		val := p.GetValue()
		if val == nil {
			return nil, fmt.Errorf("trial[%d] parameter[%d] (%q) missing value", trialIdx, i, pid)
		}
		switch k := val.GetKind().(type) {
		case *structpb.Value_NumberValue:
			if !isFinite(k.NumberValue) {
				return nil, fmt.Errorf("trial[%d] parameter[%d] (%q) has non-finite number value", trialIdx, i, pid)
			}
		case *structpb.Value_StringValue:
		default:
			return nil, fmt.Errorf("trial[%d] parameter[%d] (%q) has unsupported value kind %T", trialIdx, i, pid, k)
		}
		fields[pid] = proto.Clone(val).(*structpb.Value)
	}
	return &structpb.Struct{Fields: fields}, nil
}
