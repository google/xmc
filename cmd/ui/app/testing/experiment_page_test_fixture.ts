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

import { NoopAnimationsModule } from '@angular/platform-browser/animations';
import { ActivatedRoute, convertToParamMap, ParamMap, provideRouter } from '@angular/router';
import { BehaviorSubject, NEVER, of } from 'rxjs';

import { AutoReloadService } from 'app/common/components/autoreloader/autoreloader_service';
import { ConfirmDialogService } from 'app/common/components/confirmation_dialog/confirmation_dialog_service';
import { ExperimentPage } from 'app/experiment_page/experiment_page';
import { Experiment } from 'app/protos/experiment_state_server';
import { ArtifactService } from 'app/service/artifact_service';
import { AUTO_REFRESH_INTERVAL_MS, DEFAULT_REFRESH_INTERVAL_MS } from 'app/service/constants';
import { PlotType } from 'app/service/dashboard_models';
import { DashboardService } from 'app/service/dashboard_service';
import { ExperimentService } from 'app/service/experiment_service';
import { FeatureFlagService } from 'app/service/feature_flag_service';
import { SnackbarService } from 'app/service/snackbar_service';
import { StatusMessageService } from 'app/service/status_message_service';
import { WorkUnitsService } from 'app/service/work_units_service';
import { SidePanelService } from 'app/side_panel/side_panel_service';
import { cleanState, setupModule } from 'app/testing/test';

export const MOCK_EXPERIMENT: Experiment = {
  name: 'experiments/123',
  title: 'Test Experiment',
  creator: 'test-user',
  createTime: '2023-10-27T10:00:00Z',
  status: {
    activeState: 'ACTIVE',
    childStateCounts: [
      { state: 'RUNNING', count: '1' },
      { state: 'COMPLETED', count: '1' },
    ],
  },
};

/** Sets up shared ExperimentPage TestBed providers and fresh per-test mocks via cleanState. */
export function setupExperimentPageTestState() {
  return cleanState(() => {
    const experimentService = {
      getExperiment: vi.fn().mockName('ExperimentService.getExperiment'),
    };
    const workUnitsService = {
      batchStopWorkUnits: vi.fn().mockName('WorkUnitsService.batchStopWorkUnits'),
      batchRestartWorkUnits: vi.fn().mockName('WorkUnitsService.batchRestartWorkUnits'),
      searchWorkUnits: vi.fn().mockName('WorkUnitsService.searchWorkUnits'),
    };
    const snackbarService = {
      open: vi.fn().mockName('SnackbarService.open'),
    };
    const confirmDialogService = {
      open: vi.fn().mockName('ConfirmDialogService.open'),
    };
    const sidePanelService = {
      openSidePanel: vi.fn().mockName('SidePanelService.openSidePanel'),
    };
    const artifactService = {
      listArtifacts: vi.fn().mockName('ArtifactService.listArtifacts'),
    };
    const statusMessageService = {
      listStatusMessages: vi.fn().mockName('StatusMessageService.listStatusMessages'),
    };
    const dashboardService = {
      getChartData: vi.fn().mockName('DashboardService.getChartData'),
    };
    const featureFlagService = {
      isPerformanceDashboardEnabled: true,
    };
    const autoReloadServiceMock = {
      createReloader: () => ({
        reloader$: NEVER,
        start: () => {},
        stop: () => {},
      }),
    };

    experimentService.getExperiment.mockReturnValue(of(MOCK_EXPERIMENT));
    workUnitsService.searchWorkUnits.mockReturnValue(of({ workUnits: [] }));
    artifactService.listArtifacts.mockReturnValue(of({ artifacts: [] }));
    statusMessageService.listStatusMessages.mockReturnValue(of({ statusMessages: [] }));
    const emptyParallelPlot = {
      plotId: 'parallel',
      type: PlotType.PARALLEL_COORDINATES,
      parallelCoordinatesData: { axes: [], trajectories: [] },
    };
    dashboardService.getChartData.mockReturnValue(of({ plotsData: [emptyParallelPlot] }));

    const paramMap = new BehaviorSubject<ParamMap>(convertToParamMap({ xid: '123' }));
    const queryParamMap = new BehaviorSubject<ParamMap>(convertToParamMap({}));
    const mockActivatedRoute = {
      paramMap: paramMap.asObservable(),
      queryParamMap: queryParamMap.asObservable(),
      snapshot: {
        get queryParamMap() {
          return queryParamMap.value;
        },
      },
    };

    setupModule({
      imports: [
        ExperimentPage,
        NoopAnimationsModule, // This makes test faster and more stable.
      ],
      providers: [
        provideRouter([]),
        { provide: AUTO_REFRESH_INTERVAL_MS, useValue: DEFAULT_REFRESH_INTERVAL_MS },
        { provide: ExperimentService, useValue: experimentService },
        { provide: WorkUnitsService, useValue: workUnitsService },
        { provide: SnackbarService, useValue: snackbarService },
        { provide: ConfirmDialogService, useValue: confirmDialogService },
        { provide: SidePanelService, useValue: sidePanelService },
        { provide: ActivatedRoute, useValue: mockActivatedRoute },
        { provide: ArtifactService, useValue: artifactService },
        { provide: StatusMessageService, useValue: statusMessageService },
        { provide: DashboardService, useValue: dashboardService },
        { provide: FeatureFlagService, useValue: featureFlagService },
        { provide: AutoReloadService, useValue: autoReloadServiceMock },
      ],
    });

    return {
      experimentService,
      workUnitsService,
      snackbarService,
      confirmDialogService,
      sidePanelService,
      mockActivatedRoute,
      paramMap,
      queryParamMap,
      artifactService,
      dashboardService,
      featureFlagService,
    };
  }, beforeEach);
}
