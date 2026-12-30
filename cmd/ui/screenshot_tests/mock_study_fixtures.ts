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

import type { ChartData } from 'app/protos/dashboard_service';
import type { Experiment, StudyParameterSpec } from 'app/protos/experiment_state_server';

export const MOCK_STUDY_XID = '20481920';

export const TRIAL_TEMPLATE_SENTINEL = 'TRIAL_TEMPLATE_SENTINEL_DO_NOT_RENDER_84729';

export const LONG_STUDY_PARAMETER_NAME =
  'decoder_cross_attention_layer_norm_epsilon_scaling_factor_schedule_checkpoint_warmup_window_stride_multiplier_boundary_value_001';

export const MOCK_STUDY_NOTES =
  'Preserved researcher notes:\nCompare log-scale learning rate against AdamW and SGD schedules.';

/**
 * Six-parameter search space exercising all four parameter kinds, every ScaleType,
 * a fixed parameter (equal int64 bounds), zero bounds, int64 decimal string bounds,
 * and a 128-character parameter name — strictly one set oneof member per ParameterSpec
 * matching grpc-gateway EmitUnpopulated: true JSON serialization.
 */
const DEFAULT_STUDY_PARAMETERS: StudyParameterSpec[] = [
  {
    parameterId: 'learning_rate',
    scaleType: 'LOG',
    doubleValueSpec: { minValue: 0.0001, maxValue: 0.1 },
  },
  {
    parameterId: 'warmup_steps',
    scaleType: 'LINEAR',
    integerValueSpec: { minValue: '0', maxValue: '1000' },
  },
  {
    parameterId: 'momentum',
    scaleType: 'REVERSE_LOG',
    doubleValueSpec: { minValue: 0.5, maxValue: 0.99 },
  },
  {
    parameterId: 'fixed_seed',
    scaleType: 'SCALE_TYPE_UNSPECIFIED',
    integerValueSpec: { minValue: '42', maxValue: '42' },
  },
  {
    parameterId: 'optimizer',
    scaleType: 'SCALE_TYPE_UNSPECIFIED',
    categoricalValueSpec: { values: ['adamw', 'sgd', 'rmsprop'] },
  },
  {
    parameterId: LONG_STUDY_PARAMETER_NAME,
    scaleType: 'LINEAR',
    discreteValueSpec: { values: [0, 16, 32, 64] },
  },
];

/**
 * STUDY experiment fixture serialized with grpc-gateway EmitUnpopulated: true semantics
 * (emitted zero values, enum names, decimal-string int64 fields, single active oneof member).
 */
export const MOCK_STUDY_EXPERIMENT: Experiment = {
  name: `experiments/${MOCK_STUDY_XID}`,
  title: 'ResNet-50 Hyperparameter Optimization Study',
  creator: 'researcher@example.com',
  priority: 'HIGH',
  createTime: '2026-06-01T10:00:00Z',
  completeTime: '',
  tags: ['hpo', 'resnet50', 'vision'],
  notes: MOCK_STUDY_NOTES,
  experimentType: 'STUDY',
  status: {
    activeState: 'ACTIVE',
    launchState: 'LAUNCHING',
    studyFinalizationPending: false,
    childStateCounts: [
      { state: 'COMPLETED', count: '6' },
      { state: 'RUNNING', count: '2' },
      { state: 'FAILED', count: '1' },
      { state: 'STOPPED', count: '1' },
    ],
    structuredStatusMessage: {
      userFacingText: '',
      severity: 'SEVERITY_UNSPECIFIED',
      source: 'SOURCE_UNSPECIFIED',
      createTime: '',
    },
  },
  urls: [],
  resources: [],
  studyConfig: {
    algorithm: 'QUASI_RANDOM_SEARCH',
    maxTrialBudget: 20,
    maxParallelTrials: 4,
    metrics: [{ metricId: 'val/accuracy', goal: 'MAXIMIZE' }],
    parameters: DEFAULT_STUDY_PARAMETERS,
    trialTemplate: {
      priority: 'HIGH',
      executable: {
        jobSpec: {
          args: [`--internal-token=${TRIAL_TEMPLATE_SENTINEL}`],
          envVars: { INTERNAL_SENTINEL: TRIAL_TEMPLATE_SENTINEL },
        },
      },
    },
  },
};

/**
 * Builds a STUDY experiment with the given number of unique parameters (default 100),
 * keeping the six canonical parameters first and appending deterministic parameters
 * up to `param_100` (with double zero bounds and int64 decimal string bounds).
 */
export function buildLargeStudyExperiment(parameterCount = 100): Experiment {
  const extraCount = Math.max(0, parameterCount - DEFAULT_STUDY_PARAMETERS.length);
  const extraParameters: StudyParameterSpec[] = Array.from({ length: extraCount }, (_, index) => {
    const num = DEFAULT_STUDY_PARAMETERS.length + index + 1;
    const id = `param_${String(num).padStart(3, '0')}`;
    if (index % 2 === 0) {
      return {
        parameterId: id,
        scaleType: 'LINEAR',
        doubleValueSpec: { minValue: 0, maxValue: num },
      };
    }
    return {
      parameterId: id,
      scaleType: 'LINEAR',
      integerValueSpec: { minValue: '0', maxValue: String(num * 10) },
    };
  });

  return {
    ...MOCK_STUDY_EXPERIMENT,
    title: `Large Search Space Study (${parameterCount} parameters)`,
    studyConfig: {
      ...MOCK_STUDY_EXPERIMENT.studyConfig,
      parameters: [...DEFAULT_STUDY_PARAMETERS, ...extraParameters],
    },
  };
}

/**
 * Minimal EmitUnpopulated: true parallel coordinates chart payload so dashboard-enabled
 * STUDY screenshots render cleanly without duplicating parallel-coordinates interaction tests.
 */
export const MOCK_STUDY_PARALLEL_CHART_DATA: ChartData = {
  name: `experiments/${MOCK_STUDY_XID}/charts/study-${MOCK_STUDY_XID}-parallel-coordinates`,
  xid: Number(MOCK_STUDY_XID),
  wid: 0,
  plotsData: [
    {
      plotId: 'study-parallel-coordinates',
      type: 'PARALLEL_COORDINATES',
      parallelCoordinatesData: {
        axes: [
          {
            parameterId: 'learning_rate',
            scaleType: 'LOG',
            doubleRange: { minValue: 0.0001, maxValue: 0.1 },
          },
          {
            parameterId: 'warmup_steps',
            scaleType: 'LINEAR',
            integerRange: { minValue: '0', maxValue: '1000' },
          },
          {
            parameterId: 'optimizer',
            scaleType: 'SCALE_TYPE_UNSPECIFIED',
            categoricalValues: { values: ['adamw', 'sgd', 'rmsprop'] },
          },
        ],
        objective: {
          metricId: 'val/accuracy',
          goal: 'MAXIMIZE',
          minValue: 0.72,
          maxValue: 0.94,
        },
        trajectories: [
          {
            wid: '1',
            trialId: '1',
            state: 'COMPLETED',
            createTime: '2026-06-01T10:01:00Z',
            completeTime: '2026-06-01T10:12:00Z',
            numericValues: { learning_rate: 0.003, warmup_steps: 250 },
            categoricalValues: { optimizer: 'adamw' },
            objectiveValue: 0.94,
          },
          {
            wid: '2',
            trialId: '2',
            state: 'COMPLETED',
            createTime: '2026-06-01T10:02:00Z',
            completeTime: '2026-06-01T10:15:00Z',
            numericValues: { learning_rate: 0.02, warmup_steps: 0 },
            categoricalValues: { optimizer: 'sgd' },
            objectiveValue: 0.86,
          },
          {
            wid: '3',
            trialId: '3',
            state: 'RUNNING',
            createTime: '2026-06-01T10:16:00Z',
            completeTime: '',
            numericValues: { learning_rate: 0.001, warmup_steps: 500 },
            categoricalValues: { optimizer: 'rmsprop' },
          },
        ],
      },
    },
  ],
};
