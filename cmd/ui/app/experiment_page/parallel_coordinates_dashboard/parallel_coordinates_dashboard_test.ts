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

import { NoopAnimationsModule } from '@angular/platform-browser/animations';
import { provideRouter } from '@angular/router';
import { NEVER, of, throwError } from 'rxjs';

import { ChartData, PlotType } from 'app/service/dashboard_models';
import { DashboardService } from 'app/service/dashboard_service';
import { FeatureFlagService } from 'app/service/feature_flag_service';
import { WorkUnitsService } from 'app/service/work_units_service';
import { bootstrap, cleanState, getHarness, setupModule } from 'app/testing/test';

import { ParallelCoordinatesDashboard } from './parallel_coordinates_dashboard';
import { ParallelCoordinatesDashboardHarness } from './testing/parallel_coordinates_dashboard_harness';

const BIG_WID = '9007199254740993';

const STUDY_CHART_DATA: ChartData = {
  name: 'experiments/42/charts/study-42-parallel-coordinates',
  xid: 42,
  wid: 0,
  plotsData: [
    {
      plotId: 'parallel',
      type: PlotType.PARALLEL_COORDINATES,
      parallelCoordinatesData: {
        axes: [
          { parameterId: 'lr', scaleType: 'LINEAR', doubleRange: { minValue: 0, maxValue: 1 } },
          {
            parameterId: 'opt',
            scaleType: 'SCALE_TYPE_UNSPECIFIED',
            categoricalValues: ['', 'adam'],
          },
        ],
        objective: { metricId: 'loss', goal: 'MINIMIZE', minValue: 0, maxValue: 1 },
        trajectories: [
          {
            wid: BIG_WID,
            state: 'COMPLETED',
            createTime: '2026-01-01T00:00:00Z',
            completeTime: '2026-01-01T00:10:00Z',
            numericValues: { lr: 0 },
            categoricalValues: { opt: '' },
            objectiveValue: 0,
          },
          {
            wid: '2',
            state: 'RUNNING',
            createTime: '2026-01-01T00:11:00Z',
            numericValues: {},
            categoricalValues: {},
          },
        ],
      },
    },
  ],
};

describe('ParallelCoordinatesDashboard', () => {
  const state = cleanState(() => {
    const dashboardService = {
      getChartData: vi.fn().mockName('DashboardService.getChartData'),
    };
    const workUnitsService = {
      searchWorkUnits: vi.fn().mockName('WorkUnitsService.searchWorkUnits'),
    };
    const featureFlagService = {
      isPerformanceDashboardEnabled: true,
    };

    dashboardService.getChartData.mockReturnValue(of(STUDY_CHART_DATA));
    workUnitsService.searchWorkUnits.mockReturnValue(of({ workUnits: [] }));

    setupModule({
      imports: [ParallelCoordinatesDashboard, NoopAnimationsModule],
      providers: [
        provideRouter([]),
        { provide: DashboardService, useValue: dashboardService },
        { provide: WorkUnitsService, useValue: workUnitsService },
        { provide: FeatureFlagService, useValue: featureFlagService },
      ],
    });

    return { dashboardService, workUnitsService, featureFlagService };
  }, beforeEach);

  it('skips GetChartData and falls back to WorkUnitsTable when feature flag is disabled', async () => {
    state.featureFlagService.isPerformanceDashboardEnabled = false;
    bootstrap(ParallelCoordinatesDashboard, { xid: '42' });
    const harness = await getHarness(ParallelCoordinatesDashboardHarness);

    expect(state.dashboardService.getChartData).not.toHaveBeenCalled();
    expect(await harness.getDisabledNoticeText()).toContain('Performance dashboards are disabled');
    expect(await harness.hasWorkUnitsTableFallback()).toBe(true);
    expect(await harness.hasCanvas()).toBe(false);
  });

  it('fetches chart data in a single RPC and renders canvas and trajectories table', async () => {
    bootstrap(ParallelCoordinatesDashboard, { xid: '42' });
    const harness = await getHarness(ParallelCoordinatesDashboardHarness);

    expect(state.dashboardService.getChartData).toHaveBeenCalledWith({
      name: 'experiments/42/charts/study-42-parallel-coordinates',
    });
    expect(state.workUnitsService.searchWorkUnits).not.toHaveBeenCalled();
    expect(await harness.hasCanvas()).toBe(true);
    expect(await harness.getRows()).toHaveLength(2);

    // Row 0 preserves 0, "", lossless >53-bit wid, and objective 0
    expect(await harness.getCellText(0, 'wid')).toBe(BIG_WID);
    expect(await harness.getWidLinkHref(0)).toBe(`/experiments/42/workUnits/${BIG_WID}`);
    expect(await harness.getCellText(0, 'param_lr')).toBe('0');
    expect(await harness.getCellText(0, 'param_opt')).toBe('""');
    expect(await harness.getCellText(0, 'objective')).toBe('0');

    // Row 1 distinguishes absent values with em-dash
    expect(await harness.getCellText(1, 'param_lr')).toBe('—');
    expect(await harness.getCellText(1, 'param_opt')).toBe('—');
    expect(await harness.getCellText(1, 'objective')).toBe('—');
  });

  it('shows loading bar while GetChartData is pending', async () => {
    state.dashboardService.getChartData.mockReturnValue(NEVER);
    bootstrap(ParallelCoordinatesDashboard, { xid: '42' });
    const harness = await getHarness(ParallelCoordinatesDashboardHarness);

    expect(await harness.hasLoadingBar()).toBe(true);
  });

  it('renders provisioning notice and fallback table on 404', async () => {
    state.dashboardService.getChartData.mockReturnValue(throwError(() => ({ status: 404 })));
    bootstrap(ParallelCoordinatesDashboard, { xid: '42' });
    const harness = await getHarness(ParallelCoordinatesDashboardHarness);

    const banner = await harness.getErrorBanner();
    expect(banner).not.toBeNull();
    expect(await banner!.getMessage()).toContain('still being provisioned');
    expect(await harness.hasWorkUnitsTableFallback()).toBe(true);
  });

  it('renders error banner and recovers when Retry is clicked', async () => {
    state.dashboardService.getChartData
      .mockReturnValueOnce(throwError(() => new Error('FailedPrecondition')))
      .mockReturnValueOnce(of(STUDY_CHART_DATA));
    bootstrap(ParallelCoordinatesDashboard, { xid: '42' });
    const harness = await getHarness(ParallelCoordinatesDashboardHarness);

    const banner = await harness.getErrorBanner();
    expect(banner).not.toBeNull();
    expect(await banner!.getMessage()).toContain('FailedPrecondition');
    expect(await harness.hasWorkUnitsTableFallback()).toBe(true);

    await banner!.clickRetry();
    expect(await harness.getErrorBanner()).toBeNull();
    expect(await harness.hasCanvas()).toBe(true);
    expect(await harness.getRows()).toHaveLength(2);
  });
});
