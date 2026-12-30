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
import { NEVER, of, throwError } from 'rxjs';

import { Experiment } from 'app/protos/experiment_state_server';
import {
  MOCK_EXPERIMENT,
  setupExperimentPageTestState,
} from 'app/testing/experiment_page_test_fixture';
import { bootstrap } from 'app/testing/test';

import { ExperimentPage } from './experiment_page';
import { ExperimentPageHarness } from './testing/experiment_page_harness';

describe('ExperimentPage Component', () => {
  const state = setupExperimentPageTestState();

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
    it('does not render study scorecards for STANDARD experiments', async () => {
      state.experimentService.getExperiment.mockReturnValue(
        of({
          ...MOCK_EXPERIMENT,
          experimentType: 'STANDARD',
          studyConfig: { algorithm: 'RANDOM_SEARCH', maxParallelTrials: 4 },
        }),
      );
      bootstrap(ExperimentPage);
      const harness = await getHarness(ExperimentPageHarness);

      expect(await harness.hasStudyBudgetScorecard()).toBe(false);
      expect(await harness.hasStudyAlgorithmScorecard()).toBe(false);
      expect(await harness.hasStudySearchSpaceScorecard()).toBe(false);
    });

    it('renders StudyBudgetScorecard, StudyAlgorithmScorecard, and StudySearchSpaceScorecard for STUDY experiments', async () => {
      state.experimentService.getExperiment.mockReturnValue(
        of({
          ...MOCK_EXPERIMENT,
          experimentType: 'STUDY',
          studyConfig: {
            maxTrialBudget: 10,
            algorithm: 'QUASI_RANDOM_SEARCH',
            maxParallelTrials: 4,
            parameters: [
              {
                parameterId: 'learning_rate',
                scaleType: 'LOG',
                doubleValueSpec: { minValue: 0.0001, maxValue: 0.1 },
              },
            ],
          },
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

      expect(await harness.hasStudyAlgorithmScorecard()).toBe(true);
      const algorithmCard = await harness.getStudyAlgorithmScorecard();
      expect(await algorithmCard.getAlgorithm()).toBe('Quasi-Random Search');
      expect(await algorithmCard.getParallelTrialsValue()).toBe('4');

      expect(await harness.hasStudySearchSpaceScorecard()).toBe(true);
      const searchSpaceCard = await harness.getStudySearchSpaceScorecard();
      expect(await searchSpaceCard.getParameterCountText()).toBe('1 parameter');
      expect(await searchSpaceCard.getChipNames()).toEqual(['learning_rate']);
    });

    it('renders StudyAlgorithmScorecard and StudySearchSpaceScorecard when performance dashboards are disabled', async () => {
      state.featureFlagService.isPerformanceDashboardEnabled = false;
      state.experimentService.getExperiment.mockReturnValue(
        of({
          ...MOCK_EXPERIMENT,
          experimentType: 'STUDY',
          studyConfig: {
            maxTrialBudget: 20,
            algorithm: 'GRID_SEARCH',
            maxParallelTrials: 2,
            parameters: [
              {
                parameterId: 'optimizer',
                scaleType: 'SCALE_TYPE_UNSPECIFIED',
                categoricalValueSpec: { values: ['adam', 'sgd'] },
              },
            ],
          },
        }),
      );
      bootstrap(ExperimentPage);
      const harness = await getHarness(ExperimentPageHarness);

      expect(await harness.hasStudyBudgetScorecard()).toBe(true);
      expect(await harness.hasStudyAlgorithmScorecard()).toBe(true);
      expect(await harness.hasStudySearchSpaceScorecard()).toBe(true);
      const algorithmCard = await harness.getStudyAlgorithmScorecard();
      expect(await algorithmCard.getAlgorithm()).toBe('Grid Search');
      expect(await algorithmCard.getParallelTrialsValue()).toBe('2');
      const searchSpaceCard = await harness.getStudySearchSpaceScorecard();
      expect(await searchSpaceCard.getChipNames()).toEqual(['optimizer']);
      expect(state.dashboardService.getChartData).not.toHaveBeenCalled();
    });

    it('updates StudyAlgorithmScorecard and StudySearchSpaceScorecard after a refresh', async () => {
      const initialStudy: Experiment = {
        ...MOCK_EXPERIMENT,
        experimentType: 'STUDY',
        studyConfig: {
          algorithm: 'RANDOM_SEARCH',
          maxParallelTrials: 2,
          parameters: [
            {
              parameterId: 'lr',
              scaleType: 'LOG',
              doubleValueSpec: { minValue: 0.001, maxValue: 0.1 },
            },
          ],
        },
      };
      const refreshedStudy: Experiment = {
        ...initialStudy,
        studyConfig: {
          algorithm: 'GRID_SEARCH',
          maxParallelTrials: 8,
          parameters: [
            {
              parameterId: 'batch_size',
              scaleType: 'LINEAR',
              integerValueSpec: { minValue: '16', maxValue: '128' },
            },
            {
              parameterId: 'dropout',
              scaleType: 'SCALE_TYPE_UNSPECIFIED',
              doubleValueSpec: { minValue: 0.1, maxValue: 0.5 },
            },
          ],
        },
      };
      state.experimentService.getExperiment
        .mockReturnValueOnce(of(initialStudy))
        .mockReturnValueOnce(of(refreshedStudy));

      const comp = bootstrap(ExperimentPage);
      const harness = await getHarness(ExperimentPageHarness);
      const algorithmCard = await harness.getStudyAlgorithmScorecard();
      const searchSpaceCard = await harness.getStudySearchSpaceScorecard();
      expect(await algorithmCard.getAlgorithm()).toBe('Random Search');
      expect(await algorithmCard.getParallelTrialsValue()).toBe('2');
      expect(await searchSpaceCard.getChipNames()).toEqual(['lr']);

      comp.refresh();
      expect(await algorithmCard.getAlgorithm()).toBe('Grid Search');
      expect(await algorithmCard.getParallelTrialsValue()).toBe('8');
      expect(await searchSpaceCard.getParameterCountText()).toBe('2 parameters');
      expect(await searchSpaceCard.getChipNames()).toEqual(['batch_size', 'dropout']);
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

  it('should render WorkUnitsTable for STANDARD experiments', async () => {
    bootstrap(ExperimentPage);
    const harness = await getHarness(ExperimentPageHarness);
    expect(await harness.hasWorkUnitsTable()).toBe(true);
    expect(await harness.hasParallelCoordinatesDashboard()).toBe(false);
    expect(await harness.hasStudyBestTrialScorecard()).toBe(false);
  });

  it('should render ParallelCoordinatesDashboard and StudyBestTrialScorecard for STUDY experiments', async () => {
    state.experimentService.getExperiment.mockReturnValue(
      of({ ...MOCK_EXPERIMENT, experimentType: 'STUDY' }),
    );
    const parallelCoordinatesData = {
      axes: [],
      objective: { metricId: 'val_loss', goal: 'MINIMIZE' as const, minValue: 0.1, maxValue: 0.9 },
      trajectories: [
        {
          wid: '4',
          state: 'COMPLETED' as const,
          objectiveValue: 0.12,
          numericValues: {},
          categoricalValues: {},
        },
      ],
    };
    state.dashboardService.getChartData.mockReturnValue(
      of({ plotsData: [{ type: 'PARALLEL_COORDINATES', parallelCoordinatesData }] }),
    );
    const comp = bootstrap(ExperimentPage);
    const harness = await getHarness(ExperimentPageHarness);
    expect(await harness.hasParallelCoordinatesDashboard()).toBe(true);
    expect(await harness.hasWorkUnitsTable()).toBe(false);
    const bestCard = await harness.getStudyBestTrialScorecard();
    expect([await bestCard.getObjective(), await bestCard.getWidText()]).toEqual(['0.12', 'WID 4']);

    comp.refresh();
    expect(state.dashboardService.getChartData).toHaveBeenCalledTimes(2);
  });

  describe('Study identity, configuration, and actions', () => {
    const STUDY_EXPERIMENT: Experiment = {
      ...MOCK_EXPERIMENT,
      experimentType: 'STUDY',
      notes: 'Baseline learning rate sweep',
      studyConfig: {
        metrics: [{ metricId: 'val_loss', goal: 'MINIMIZE' }],
        algorithm: 'RANDOM_SEARCH',
        maxTrialBudget: 25,
        maxParallelTrials: 5,
      },
    };

    it('shows STUDY badge, Experiment type row, Study Configuration & Notes, and preserves notes and tabs', async () => {
      state.experimentService.getExperiment.mockReturnValue(of(STUDY_EXPERIMENT));
      bootstrap(ExperimentPage);
      const harness = await getHarness(ExperimentPageHarness);

      expect(await harness.hasStudyBadge()).toBe(true);
      expect(await harness.getStudyBadgeText()).toBe('STUDY (HPO)');
      expect(await harness.hasExperimentTypeRow()).toBe(true);
      expect(await harness.getExperimentTypeText()).toBe('STUDY (HPO)');
      expect(await harness.getNotesSectionTitle()).toBe('Study Configuration & Notes');
      expect(await harness.getNotesText()).toBe('Baseline learning rate sweep');
      expect(await harness.hasStudyConfigSummary()).toBe(true);
      expect(await harness.hasEditButton()).toBe(true);
      expect(await harness.getTabLabels()).toEqual(['Work Units', 'Artifacts', 'Status History']);

      const summary = await harness.getStudyConfigSummary();
      expect(await summary.getRowValue('metric')).toBe('val_loss');
      expect(await summary.getRowValue('goal')).toBe('Minimize');
      expect(await summary.getRowValue('algorithm')).toBe('Random Search');
      expect(await summary.getRowValue('budget')).toBe('25');
      expect(await summary.getRowValue('parallelTrials')).toBe('5');
    });

    it('keeps STANDARD experiment with study-like title, tags, and studyConfig unchanged', async () => {
      state.experimentService.getExperiment.mockReturnValue(
        of({
          ...MOCK_EXPERIMENT,
          experimentType: 'STANDARD',
          title: 'HPO STUDY sweep',
          tags: ['STUDY', 'hpo'],
          notes: 'Standard notes',
          studyConfig: STUDY_EXPERIMENT.studyConfig,
        }),
      );
      bootstrap(ExperimentPage);
      const harness = await getHarness(ExperimentPageHarness);

      expect(await harness.hasStudyBadge()).toBe(false);
      expect(await harness.hasExperimentTypeRow()).toBe(false);
      expect(await harness.getNotesSectionTitle()).toBe('Notes');
      expect(await harness.getNotesText()).toBe('Standard notes');
      expect(await harness.hasStudyConfigSummary()).toBe(false);
      expect(await harness.getStopButtonText()).toContain('Stop Experiment');
      expect(await harness.hasRestartButton()).toBe(true);
      expect(await harness.getTabLabels()).toEqual(['Work Units', 'Artifacts', 'Status History']);
    });

    it('keeps EXPERIMENT_TYPE_UNSPECIFIED experiments unchanged', async () => {
      state.experimentService.getExperiment.mockReturnValue(
        of({ ...MOCK_EXPERIMENT, experimentType: 'EXPERIMENT_TYPE_UNSPECIFIED' }),
      );
      bootstrap(ExperimentPage);
      const harness = await getHarness(ExperimentPageHarness);

      expect(await harness.hasStudyBadge()).toBe(false);
      expect(await harness.hasExperimentTypeRow()).toBe(false);
      expect(await harness.getNotesSectionTitle()).toBe('Notes');
      expect(await harness.hasStudyConfigSummary()).toBe(false);
      expect(await harness.hasRestartButton()).toBe(true);
    });

    it('relabels Stop to Stop current trials with honest dialog and snackbar and hides Restart on STUDY', async () => {
      state.experimentService.getExperiment.mockReturnValue(of(STUDY_EXPERIMENT));
      state.confirmDialogService.open.mockReturnValue(of(true));
      state.workUnitsService.batchStopWorkUnits.mockReturnValue(of({}));
      bootstrap(ExperimentPage);
      const harness = await getHarness(ExperimentPageHarness);

      expect(await harness.hasRestartButton()).toBe(false);
      const stopLabel = await harness.getStopButtonText();
      expect(stopLabel).toContain('Stop current trials');
      expect(stopLabel).not.toContain('Stop Experiment');

      await harness.clickStopExperiment();

      expect(state.confirmDialogService.open).toHaveBeenCalledWith({
        title: 'Stop Current Trials',
        message: expect.stringMatching(/current trials.*not cancel the study.*budget/i),
      });
      expect(state.workUnitsService.batchStopWorkUnits).toHaveBeenCalledWith('123');
      expect(state.snackbarService.open).toHaveBeenCalledWith('Stopping current trials.');
    });

    it('shows matching snackbar error when Stop current trials fails on STUDY', async () => {
      state.experimentService.getExperiment.mockReturnValue(of(STUDY_EXPERIMENT));
      state.confirmDialogService.open.mockReturnValue(of(true));
      state.workUnitsService.batchStopWorkUnits.mockReturnValue(throwError(() => 'rpc error'));
      bootstrap(ExperimentPage);
      const harness = await getHarness(ExperimentPageHarness);

      await harness.clickStopExperiment();

      expect(state.snackbarService.open).toHaveBeenCalledWith(
        'Failed to stop current trials, error: rpc error',
      );
    });

    it('hides Stop button for inactive STUDY experiments', async () => {
      state.experimentService.getExperiment.mockReturnValue(
        of({
          ...STUDY_EXPERIMENT,
          status: { ...STUDY_EXPERIMENT.status, activeState: 'INACTIVE' },
        }),
      );
      bootstrap(ExperimentPage);
      const harness = await getHarness(ExperimentPageHarness);

      expect(await harness.hasStopButton()).toBe(false);
      expect(await harness.hasRestartButton()).toBe(false);
    });
  });
});
