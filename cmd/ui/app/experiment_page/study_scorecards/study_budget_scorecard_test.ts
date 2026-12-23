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

import { Experiment } from 'app/protos/experiment_state_server';
import { bootstrap, cleanState, getHarness, setupModule } from 'app/testing/test';

import { StudyBudgetScorecard } from './study_budget_scorecard';
import { StudyBudgetScorecardHarness } from './testing/study_budget_scorecard_harness';

describe('StudyBudgetScorecard', () => {
  cleanState(() => {
    setupModule({
      imports: [StudyBudgetScorecard, NoopAnimationsModule],
    });
    return {};
  }, beforeEach);

  it('renders counts, progress bar, lifecycle, and neutral Stopped without pruned claims', async () => {
    const experiment: Experiment = {
      experimentType: 'STUDY',
      studyConfig: { maxTrialBudget: 10 },
      status: {
        launchState: 'COMPLETED',
        activeState: 'ACTIVE',
        childStateCounts: [
          { state: 'COMPLETED', count: '4' },
          { state: 'RUNNING', count: '2' },
          { state: 'FAILED', count: '1' },
          { state: 'STOPPED', count: '3' },
        ],
      },
    };
    bootstrap(StudyBudgetScorecard, { experiment });
    const harness = await getHarness(StudyBudgetScorecardHarness);

    expect(await harness.getTitle()).toBe('Trial Budget & Pruning');
    expect(await harness.getLifecycleLabel()).toBe('Draining (budget reached)');
    expect(await harness.getBudgetRatioText()).toBe('10 / 10');
    expect(await harness.hasProgressBar()).toBe(true);
    expect(await harness.getProgressValue()).toBe(100);
    expect(await harness.getBucketCounts()).toEqual({
      Completed: '4',
      Active: '2',
      Failed: '1',
      Stopped: '3',
    });
    const note = await harness.getAttributionNote();
    expect(note).toContain('Early-stop attribution is unavailable');
    expect(note).not.toMatch(/\b0 pruned\b/i);
  });

  it('preserves real 0 counts and hides Other when 0n', async () => {
    const experiment: Experiment = {
      experimentType: 'STUDY',
      studyConfig: { maxTrialBudget: 5 },
      status: { launchState: 'LAUNCHING', activeState: 'ACTIVE' },
    };
    bootstrap(StudyBudgetScorecard, { experiment });
    const harness = await getHarness(StudyBudgetScorecardHarness);

    expect(await harness.getLifecycleLabel()).toBe('Launching');
    expect(await harness.getBudgetRatioText()).toBe('0 / 5');
    expect(await harness.getProgressValue()).toBe(0);
    expect(await harness.getBucketCounts()).toEqual({
      Completed: '0',
      Active: '0',
      Failed: '0',
      Stopped: '0',
    });
  });

  it('renders Unknown and omits progress bar when status and budget are unavailable', async () => {
    bootstrap(StudyBudgetScorecard, { experiment: { experimentType: 'STUDY' } });
    const harness = await getHarness(StudyBudgetScorecardHarness);

    expect(await harness.getLifecycleLabel()).toBe('Unknown');
    expect(await harness.getBudgetRatioText()).toBe('Unknown');
    expect(await harness.hasProgressBar()).toBe(false);
    expect(await harness.getBucketCounts()).toEqual({
      Completed: 'Unknown',
      Active: 'Unknown',
      Failed: 'Unknown',
      Stopped: 'Unknown',
      Other: 'Unknown',
    });
  });

  it('renders Other bucket when unknown future states are present', async () => {
    const experiment: Experiment = {
      experimentType: 'STUDY',
      studyConfig: { maxTrialBudget: 10 },
      status: {
        launchState: 'COMPLETED',
        activeState: 'INACTIVE',
        studyFinalizationPending: true,
        childStateCounts: [
          { state: 'COMPLETED', count: '2' },
          { state: 'FUTURE_STATE', count: '1' },
        ],
      },
    };
    bootstrap(StudyBudgetScorecard, { experiment });
    const harness = await getHarness(StudyBudgetScorecardHarness);

    expect(await harness.getLifecycleLabel()).toBe('Finalizing');
    expect(await harness.getBudgetRatioText()).toBe('3 / 10');
    expect(await harness.getProgressValue()).toBe(30);
    expect(await harness.getBucketCounts()).toEqual({
      Completed: '2',
      Active: '0',
      Failed: '0',
      Stopped: '0',
      Other: '1',
    });
  });
});
