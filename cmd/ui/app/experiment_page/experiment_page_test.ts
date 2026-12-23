// Copyright 2025 Google LLC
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
import { getHarness } from '@angular/cdk/testing/catalyst/async';
import { NoopAnimationsModule } from '@angular/platform-browser/animations';
import { ActivatedRoute, convertToParamMap, ParamMap, provideRouter } from '@angular/router';
import { BehaviorSubject, NEVER, of, throwError } from 'rxjs';

import { AutoReloadService } from 'app/common/components/autoreloader/autoreloader_service';
import { ConfirmDialogService } from 'app/common/components/confirmation_dialog/confirmation_dialog_service';
import { Experiment } from 'app/protos/experiment_state_server';
import { ArtifactService } from 'app/service/artifact_service';
import { AUTO_REFRESH_INTERVAL_MS, DEFAULT_REFRESH_INTERVAL_MS } from 'app/service/constants';
import { ExperimentService } from 'app/service/experiment_service';
import { SnackbarService } from 'app/service/snackbar_service';
import { StatusMessageService } from 'app/service/status_message_service';
import { WorkUnitsService } from 'app/service/work_units_service';
import { SidePanelService } from 'app/side_panel/side_panel_service';
import { bootstrap, cleanState, setupModule } from 'app/testing/test';

import { ExperimentPage } from './experiment_page';
import { ExperimentPageHarness } from './testing/experiment_page_harness';

const MOCK_EXPERIMENT: Experiment = {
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

describe('ExperimentPage Component', () => {
  const state = cleanState(() => {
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

    const paramMap = new BehaviorSubject<ParamMap>(convertToParamMap({ xid: '123' }));
    const mockActivatedRoute = {
      paramMap: paramMap.asObservable(),
    };

    setupModule({
      imports: [
        ExperimentPage,
        NoopAnimationsModule, // This makes test faster and more stable.
      ],
      providers: [
        provideRouter([]),
        {
          provide: AUTO_REFRESH_INTERVAL_MS,
          useValue: DEFAULT_REFRESH_INTERVAL_MS,
        },
        { provide: ExperimentService, useValue: experimentService },
        { provide: WorkUnitsService, useValue: workUnitsService },
        { provide: SnackbarService, useValue: snackbarService },
        { provide: ConfirmDialogService, useValue: confirmDialogService },
        { provide: SidePanelService, useValue: sidePanelService },
        { provide: ActivatedRoute, useValue: mockActivatedRoute },
        { provide: ArtifactService, useValue: artifactService },
        { provide: StatusMessageService, useValue: statusMessageService },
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
      artifactService,
    };
  }, beforeEach);

  it('should be created', () => {
    const comp = bootstrap(ExperimentPage);

    expect(comp).toBeTruthy();
    expect(state.experimentService.getExperiment).toHaveBeenCalledWith('123');
  });

  it('should stop experiment when confirmed', async () => {
    state.confirmDialogService.open.mockReturnValue(of(true));
    state.workUnitsService.batchStopWorkUnits.mockReturnValue(of({}));
    bootstrap(ExperimentPage);

    const harness = await getHarness(ExperimentPageHarness);
    await harness.clickStopExperiment();

    expect(state.confirmDialogService.open).toHaveBeenCalled();
    expect(state.workUnitsService.batchStopWorkUnits).toHaveBeenCalledWith('123');
    expect(state.snackbarService.open).toHaveBeenCalledWith('Stopping experiment.');
  });

  it('should restart experiment when confirmed', async () => {
    state.confirmDialogService.open.mockReturnValue(of(true));
    state.workUnitsService.batchRestartWorkUnits.mockReturnValue(of({}));
    bootstrap(ExperimentPage);

    const harness = await getHarness(ExperimentPageHarness);
    await harness.clickRestartExperiment();

    expect(state.confirmDialogService.open).toHaveBeenCalled();
    expect(state.workUnitsService.batchRestartWorkUnits).toHaveBeenCalledWith('123');
    expect(state.snackbarService.open).toHaveBeenCalledWith('Restarting experiment.');
  });

  it('should open side panel for editing experiment', async () => {
    bootstrap(ExperimentPage);

    const harness = await getHarness(ExperimentPageHarness);
    await harness.clickEditExperiment();

    expect(state.sidePanelService.openSidePanel).toHaveBeenCalled();
  });

  describe('Loading states', () => {
    it('should show loading bar', async () => {
      state.experimentService.getExperiment.mockReturnValue(NEVER);
      bootstrap(ExperimentPage);
      const harness = await getHarness(ExperimentPageHarness);

      expect(await harness.isLoading()).toBe(true);
      expect(await harness.hasTitle()).toBe(false);
    });

    it('should show refreshing', async () => {
      state.experimentService.getExperiment
        .mockReturnValueOnce(of(MOCK_EXPERIMENT))
        .mockReturnValueOnce(NEVER);
      const comp = bootstrap(ExperimentPage);
      comp.refresh();
      const harness = await getHarness(ExperimentPageHarness);

      expect(await harness.isRefreshing()).toBe(true);
      expect(await harness.hasTitle()).toBe(true);
    });

    it('should hide loading bar when not fetching', async () => {
      state.experimentService.getExperiment.mockReturnValue(of(MOCK_EXPERIMENT));
      bootstrap(ExperimentPage);
      const harness = await getHarness(ExperimentPageHarness);

      expect(await harness.hasLoadingBar()).toBe(false);
      expect(await harness.hasTitle()).toBe(true);
    });
  });

  it('should show Status History tab', async () => {
    bootstrap(ExperimentPage);
    const harness = await getHarness(ExperimentPageHarness);

    expect(await harness.hasStatusHistoryTab()).toBe(true);
  });

  describe('Study scorecards and refresh recovery', () => {
    it('does not render StudyBudgetScorecard for STANDARD experiments', async () => {
      state.experimentService.getExperiment.mockReturnValue(
        of({ ...MOCK_EXPERIMENT, experimentType: 'STANDARD' }),
      );
      bootstrap(ExperimentPage);
      const harness = await getHarness(ExperimentPageHarness);

      expect(await harness.hasStudyBudgetScorecard()).toBe(false);
    });

    it('renders StudyBudgetScorecard for STUDY experiments', async () => {
      state.experimentService.getExperiment.mockReturnValue(
        of({
          ...MOCK_EXPERIMENT,
          experimentType: 'STUDY',
          studyConfig: { maxTrialBudget: 10 },
          status: {
            activeState: 'ACTIVE',
            launchState: 'LAUNCHING',
            childStateCounts: [{ state: 'COMPLETED', count: '4' }],
          },
        }),
      );
      bootstrap(ExperimentPage);
      const harness = await getHarness(ExperimentPageHarness);

      expect(await harness.hasStudyBudgetScorecard()).toBe(true);
      const scorecard = await harness.getStudyBudgetScorecard();
      expect(await scorecard.getBudgetValue()).toBe('4 / 10');
      expect(await scorecard.getLifecycleLabel()).toBe('Launching');
    });

    it('recovers on subsequent refresh after a failed getExperiment refresh', async () => {
      const initialStudy: Experiment = {
        ...MOCK_EXPERIMENT,
        experimentType: 'STUDY',
        studyConfig: { maxTrialBudget: 10 },
        status: {
          activeState: 'ACTIVE',
          launchState: 'LAUNCHING',
          childStateCounts: [{ state: 'COMPLETED', count: '2' }],
        },
      };
      const updatedStudy: Experiment = {
        ...initialStudy,
        status: {
          activeState: 'INACTIVE',
          launchState: 'COMPLETED',
          childStateCounts: [{ state: 'COMPLETED', count: '10' }],
        },
      };

      state.experimentService.getExperiment
        .mockReturnValueOnce(of(initialStudy))
        .mockReturnValueOnce(throwError(() => new Error('transient error')))
        .mockReturnValueOnce(of(updatedStudy));

      const comp = bootstrap(ExperimentPage);
      const harness = await getHarness(ExperimentPageHarness);
      expect(await (await harness.getStudyBudgetScorecard()).getBudgetValue()).toBe('2 / 10');

      comp.refresh();
      expect(state.snackbarService.open).toHaveBeenCalledWith(
        'Failed to fetch experiment: transient error',
      );
      expect(await (await harness.getStudyBudgetScorecard()).getBudgetValue()).toBe('2 / 10');

      comp.refresh();
      const scorecard = await harness.getStudyBudgetScorecard();
      expect(await scorecard.getBudgetValue()).toBe('10 / 10');
      expect(await scorecard.getLifecycleLabel()).toBe('Completed');
    });
  });
});
