// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

import {
  buildStudyChartName,
  normalizeParallelCoordinatesData,
} from './parallel_coordinates_normalizer';

describe('parallel_coordinates_normalizer', () => {
  it('buildStudyChartName returns deterministic experiment-level chart resource name', () => {
    expect(buildStudyChartName('42')).toBe('experiments/42/charts/study-42-parallel-coordinates');
  });

  it('returns undefined when raw input is undefined', () => {
    expect(normalizeParallelCoordinatesData(undefined)).toBeUndefined();
  });

  it('defaults EmitUnpopulated omitted zero bounds, enums, and empty maps', () => {
    const normalized = normalizeParallelCoordinatesData({
      axes: [
        { parameterId: 'lr', doubleRange: { maxValue: 0.1 } },
        { parameterId: 'layers', integerRange: { maxValue: '8' } },
      ],
      objective: { metricId: 'loss', maxValue: 1.5 },
      trajectories: [{ wid: '0' }],
    });

    expect(normalized?.axes[0]).toEqual({
      parameterId: 'lr',
      scaleType: 'SCALE_TYPE_UNSPECIFIED',
      doubleRange: { minValue: 0, maxValue: 0.1 },
    });
    expect(normalized?.axes[1]).toEqual({
      parameterId: 'layers',
      scaleType: 'SCALE_TYPE_UNSPECIFIED',
      integerRange: { minValue: '0', maxValue: '8' },
    });
    expect(normalized?.objective).toEqual({
      metricId: 'loss',
      goal: 'GOAL_TYPE_UNSPECIFIED',
      minValue: 0,
      maxValue: 1.5,
    });
    expect(normalized?.trajectories[0]).toEqual({
      wid: '0',
      state: 'WORK_UNIT_STATE_UNSPECIFIED',
      numericValues: {},
      categoricalValues: {},
    });
  });

  it('preserves 0.0 vs unset objectiveValue, empty-string categoricals, and lossless >53-bit int64 strings', () => {
    const bigWid = '9007199254740993';
    const bigMax = '9007199254740999';
    const normalized = normalizeParallelCoordinatesData({
      axes: [
        {
          parameter_id: 'opt',
          categorical_values: { values: ['', 'adam'] },
        },
        {
          parameter_id: 'steps',
          integer_range: { min_value: '1', max_value: bigMax },
          scale_type: 3,
        },
      ],
      objective: { metric_id: 'err', goal: 2, min_value: 0, max_value: 2 },
      trajectories: [
        {
          wid: bigWid,
          state: 10,
          create_time: '2026-01-01T00:00:00Z',
          complete_time: '2026-01-01T00:05:00Z',
          numeric_values: { steps: 0 },
          categorical_values: { opt: '' },
          objective_value: 0,
        },
        {
          wid: '2',
          state: 'RUNNING',
        },
      ],
    });

    expect(normalized?.axes[0].categoricalValues).toEqual(['', 'adam']);
    expect(normalized?.axes[1].scaleType).toBe('REVERSE_LOG');
    expect(normalized?.axes[1].integerRange).toEqual({ minValue: '1', maxValue: bigMax });
    expect(normalized?.objective?.goal).toBe('MINIMIZE');
    expect(normalized?.trajectories[0].wid).toBe(bigWid);
    expect(normalized?.trajectories[0].state).toBe('COMPLETED');
    expect(normalized?.trajectories[0].categoricalValues['opt']).toBe('');
    expect(normalized?.trajectories[0].numericValues['steps']).toBe(0);
    expect(normalized?.trajectories[0].objectiveValue).toBe(0);
    expect(normalized?.trajectories[1].objectiveValue).toBeUndefined();
  });

  it('falls back on unrecognized string or numeric enum values', () => {
    const normalized = normalizeParallelCoordinatesData({
      axes: [{ parameterId: 'lr', scaleType: 'UNKNOWN_SCALE' }],
      objective: { metricId: 'loss', goal: 'UNKNOWN_GOAL' },
      trajectories: [{ wid: '1', state: 'UNKNOWN_STATE' }],
    });

    expect(normalized?.axes[0].scaleType).toBe('SCALE_TYPE_UNSPECIFIED');
    expect(normalized?.objective?.goal).toBe('GOAL_TYPE_UNSPECIFIED');
    expect(normalized?.trajectories[0].state).toBe('WORK_UNIT_STATE_UNSPECIFIED');
  });
});
