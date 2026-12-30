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

import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { firstValueFrom } from 'rxjs';

import { DEFAULT_XMC_THEME_CONFIG } from 'app/common/components/dashboard/echarts_theme';
import { buildParallelTooltipOption } from 'app/common/components/dashboard/parallel_coordinates_interaction';
import { cleanState, get, setupModule } from 'app/testing/test';

import { XMC_API_DOMAIN } from './constants';
import { ChartData, PlotType, RunTrajectory } from './dashboard_models';
import { DashboardService } from './dashboard_service';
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
          trial_id: 'trial-99',
          state: 10,
          create_time: '2026-01-01T00:00:00Z',
          complete_time: '2026-01-01T00:05:00Z',
          numeric_values: { steps: 0 },
          categorical_values: { opt: '' },
          objective_value: 0,
        },
        {
          wid: '2',
          trial_id: '',
          state: 'RUNNING',
        },
      ],
    });

    expect(normalized?.axes[0].categoricalValues).toEqual(['', 'adam']);
    expect(normalized?.axes[1].scaleType).toBe('REVERSE_LOG');
    expect(normalized?.axes[1].integerRange).toEqual({ minValue: '1', maxValue: bigMax });
    expect(normalized?.objective?.goal).toBe('MINIMIZE');
    expect(normalized?.trajectories[0].wid).toBe(bigWid);
    expect(normalized?.trajectories[0].trialId).toBe('trial-99');
    expect(normalized?.trajectories[0].state).toBe('COMPLETED');
    expect(normalized?.trajectories[0].categoricalValues['opt']).toBe('');
    expect(normalized?.trajectories[0].numericValues['steps']).toBe(0);
    expect(normalized?.trajectories[0].objectiveValue).toBe(0);
    expect(normalized?.trajectories[1].trialId).toBeUndefined();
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

  it('preserves non-empty opaque trialId/trial_id strings verbatim without trimming or synthesis', () => {
    const normalized = normalizeParallelCoordinatesData({
      trajectories: [
        { wid: '1', trialId: '  opaque/trial:013  ' },
        { wid: '2', trial_id: '0' },
        { wid: '3', trialId: 'camel-wins', trial_id: 'snake-ignored' },
        { wid: '4', trialId: null, trial_id: 'snake-fallback' },
        { wid: '5', trialId: '   ' },
      ],
    });

    expect(normalized?.trajectories.map((t) => t.trialId)).toEqual([
      '  opaque/trial:013  ',
      '0',
      'camel-wins',
      'snake-fallback',
      '   ',
    ]);
  });

  it('leaves trialId undefined when absent, empty string, null, or non-string', () => {
    const normalized = normalizeParallelCoordinatesData({
      trajectories: [
        { wid: '1' },
        { wid: '2', trialId: '' },
        { wid: '3', trial_id: '' },
        { wid: '4', trialId: null },
        { wid: '5', trialId: 123 },
        { wid: '6', trial_id: 0 },
        { wid: '7', trialId: true },
        { wid: '8', trial_id: { id: 'nested' } },
        { wid: '9', trialId: ['trial-1'] },
        { wid: '10', trialId: '', trial_id: 'shadowed-snake' },
      ],
    });

    expect(normalized?.trajectories).toHaveLength(10);
    for (const trajectory of normalized?.trajectories ?? []) {
      expect(trajectory.trialId).toBeUndefined();
      expect('trialId' in trajectory).toBe(false);
    }
  });

  it('preserves distinct trajectories with duplicate trialId, duplicate parameters, >53-bit wids, and missing objectiveValue', () => {
    const xid = '9007199254740995';
    const widA = '9007199254740993';
    const widB = '9007199254740994';
    const sharedTrialId = 'shared-trial-42';

    const normalized = normalizeParallelCoordinatesData({
      axes: [
        { parameterId: 'lr', doubleRange: { minValue: 0.001, maxValue: 0.1 } },
        { parameterId: 'opt', categoricalValues: { values: ['adam', 'sgd'] } },
      ],
      trajectories: [
        {
          wid: widA,
          trialId: sharedTrialId,
          state: 'COMPLETED',
          numericValues: { lr: 0.01 },
          categoricalValues: { opt: 'adam' },
        },
        {
          wid: widB,
          trial_id: sharedTrialId,
          state: 'RUNNING',
          numeric_values: { lr: 0.01 },
          categorical_values: { opt: 'adam' },
        },
      ],
    });

    expect(normalized?.trajectories).toHaveLength(2);
    const byKey = new Map(
      (normalized?.trajectories ?? []).map((t) => [`${xid}:${t.wid}`, t] as const),
    );
    expect(byKey.size).toBe(2);
    expect(byKey.get(`${xid}:${widA}`)).toEqual({
      wid: widA,
      trialId: sharedTrialId,
      state: 'COMPLETED',
      numericValues: { lr: 0.01 },
      categoricalValues: { opt: 'adam' },
    });
    expect(byKey.get(`${xid}:${widB}`)).toEqual({
      wid: widB,
      trialId: sharedTrialId,
      state: 'RUNNING',
      numericValues: { lr: 0.01 },
      categoricalValues: { opt: 'adam' },
    });
    expect(byKey.get(`${xid}:${widA}`)?.objectiveValue).toBeUndefined();
    expect(byKey.get(`${xid}:${widB}`)?.objectiveValue).toBeUndefined();
  });

  it('enforces readonly trialId on RunTrajectory at compile time', () => {
    type IsReadonlyProperty<T, K extends keyof T> =
      (<G>() => G extends { [P in K]: T[P] } ? 1 : 2) extends <G>() => G extends {
        -readonly [P in K]: T[P];
      }
        ? 1
        : 2
        ? false
        : true;

    const normalized = normalizeParallelCoordinatesData({
      trajectories: [{ wid: '1', trialId: 'trial-1' }],
    });
    const trajectory: RunTrajectory | undefined = normalized?.trajectories[0];
    expect(trajectory?.trialId).toBe('trial-1');

    const trialIdIsReadonly: IsReadonlyProperty<RunTrajectory, 'trialId'> = true;
    expect(trialIdIsReadonly).toBe(true);
  });

  describe('DashboardService.getChartData to tooltip integration', () => {
    const state = cleanState(() => {
      setupModule({
        providers: [provideHttpClient(), provideHttpClientTesting(), DashboardService],
      });
      return {
        service: get(DashboardService) as DashboardService,
        httpMock: get(HttpTestingController) as HttpTestingController,
      };
    }, beforeEach);

    afterEach(() => {
      state.httpMock.verify();
    });

    it('flows raw GetChartData payloads through normalization into ECharts tooltip rendering safely', async () => {
      const chartName = buildStudyChartName('42');
      const widA = '9007199254740993';
      const widB = '9007199254740994';
      const responsePromise = firstValueFrom<ChartData>(
        state.service.getChartData({ name: chartName }),
      );

      const req = state.httpMock.expectOne(`${XMC_API_DOMAIN}/${chartName}:getData`);
      expect(req.request.method).toBe('GET');
      req.flush({
        name: chartName,
        xid: '42',
        wid: '0',
        plots_data: [
          {
            plot_id: 'parallel',
            type: PlotType.PARALLEL_COORDINATES,
            content: {
              parallel_coordinates_data: {
                axes: [
                  { parameter_id: 'lr', double_range: { min_value: 0.001, max_value: 0.1 } },
                  { parameter_id: 'opt', categorical_values: { values: ['adam', 'sgd'] } },
                ],
                trajectories: [
                  {
                    wid: widA,
                    trial_id: '  <trial>&013  ',
                    state: 'COMPLETED',
                    numeric_values: { lr: 0.01 },
                    categorical_values: { opt: 'adam' },
                  },
                  {
                    wid: widB,
                    trialId: '  <trial>&013  ',
                    state: 'RUNNING',
                    numericValues: { lr: 0.01 },
                    categoricalValues: { opt: 'adam' },
                  },
                  { wid: '10', trial_id: 12345, state: 'RUNNING' },
                  { wid: '11', trialId: { id: 'nested' }, state: 'FAILED' },
                  { wid: '12', trial_id: '', state: 'STOPPED' },
                  { wid: '13', state: 'INITIALIZING' },
                ],
              },
            },
          },
        ],
      });

      const chartData = await responsePromise;
      const parallelData = chartData.plotsData?.[0]?.parallelCoordinatesData;
      expect(parallelData).toBeDefined();
      expect(parallelData?.trajectories).toHaveLength(6);

      const tooltip = buildParallelTooltipOption(parallelData!, DEFAULT_XMC_THEME_CONFIG) as {
        formatter: (params: unknown) => string;
      };

      // Both >53-bit wids sharing an opaque trialId resolve independently and escape HTML verbatim.
      const tooltipA = tooltip.formatter({ componentType: 'series', name: widA });
      const tooltipB = tooltip.formatter({ componentType: 'series', name: widB });
      expect(tooltipA).toContain(`WID ${widA}`);
      expect(tooltipB).toContain(`WID ${widB}`);
      expect(tooltipA).toContain('Trial ID:   &lt;trial&gt;&amp;013  ');
      expect(tooltipB).toContain('Trial ID:   &lt;trial&gt;&amp;013  ');
      expect(tooltipA).not.toContain('<trial>');

      // Non-string, empty, and absent trialIds must not throw in escapeHtml and must omit Trial ID.
      for (const wid of ['10', '11', '12', '13']) {
        const html = tooltip.formatter({ componentType: 'series', name: wid });
        expect(html).toContain(`WID ${wid}`);
        expect(html).not.toContain('Trial ID:');
      }
    });
  });
});
