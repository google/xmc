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

import { getHarness } from '@angular/cdk/testing/catalyst/async';
import { ChangeDetectionStrategy, Component, signal } from '@angular/core';

import { Experiment } from 'app/protos/experiment_state_server';
import { bootstrap, cleanState, setupModule } from 'app/testing/test';

import { StudyBudgetScorecard } from './study_budget_scorecard';
import { StudyBudgetScorecardHarness } from './testing/study_budget_scorecard_harness';

@Component({
  selector: 'xmc-test-study-budget-host',
  standalone: true,
  imports: [StudyBudgetScorecard],
  template: `<xmc-study-budget-scorecard [experiment]="experiment()" />`,
  changeDetection: ChangeDetectionStrategy.OnPush,
})
class TestStudyBudgetHost {
  readonly experiment = signal<Experiment>({
    experimentType: 'STUDY',
    studyConfig: { maxTrialBudget: 10 },
    status: {
      activeState: 'ACTIVE',
      launchState: 'LAUNCHING',
      childStateCounts: [
        { state: 'COMPLETED', count: '3' },
        { state: 'RUNNING', count: '2' },
        { state: 'FAILED', count: '1' },
        { state: 'STOPPED', count: '1' },
      ],
    },
  });
}

describe('StudyBudgetScorecard', () => {
  cleanState(() => {
    setupModule({
      imports: [TestStudyBudgetHost],
    });
    return {};
  }, beforeEach);

  it('renders budget progress, lifecycle, and neutral state buckets without pruned counts', async () => {
    bootstrap(TestStudyBudgetHost);
    const harness = await getHarness(StudyBudgetScorecardHarness);

    expect(await harness.getTitle()).toBe('Trial Budget & Pruning');
    expect(await harness.getLifecycleLabel()).toBe('Launching');
    expect(await harness.getBudgetValue()).toBe('7 / 10');
    expect(await harness.getProgressPercentText()).toBe('70%');
    expect(await harness.getProgressBarValue()).toBe(70);
    expect(await harness.getBucketValue('completed')).toBe('3');
    expect(await harness.getBucketValue('active')).toBe('2');
    expect(await harness.getBucketValue('failed')).toBe('1');
    expect(await harness.getBucketValue('stopped')).toBe('1');
    expect(await harness.hasBucket('other')).toBe(false);
    expect(await harness.getAttributionNote()).not.toContain('0 pruned');
  });

  it('preserves real zero counts when study has started with no trials yet', async () => {
    const host = bootstrap(TestStudyBudgetHost);
    host.experiment.set({
      experimentType: 'STUDY',
      studyConfig: { maxTrialBudget: 10 },
      status: {
        activeState: 'ACTIVE',
        launchState: 'LAUNCHING',
      },
    });

    const harness = await getHarness(StudyBudgetScorecardHarness);
    expect(await harness.getBudgetValue()).toBe('0 / 10');
    expect(await harness.getProgressPercentText()).toBe('0%');
    expect(await harness.getProgressBarValue()).toBe(0);
    expect(await harness.getBucketValue('completed')).toBe('0');
    expect(await harness.getBucketValue('stopped')).toBe('0');
    expect(await harness.hasBucket('other')).toBe(false);
  });

  it('shows Unknown and hides progress bar when status or budget is unavailable', async () => {
    const host = bootstrap(TestStudyBudgetHost);
    host.experiment.set({
      experimentType: 'STUDY',
      status: {},
    });

    const harness = await getHarness(StudyBudgetScorecardHarness);
    expect(await harness.getLifecycleLabel()).toBe('Unknown');
    expect(await harness.getBudgetValue()).toBe('Unknown');
    expect(await harness.getProgressPercentText()).toBeNull();
    expect(await harness.getProgressBarValue()).toBeNull();
    expect(await harness.getBucketValue('completed')).toBe('Unknown');
    expect(await harness.getBucketValue('other')).toBe('Unknown');
  });

  it('shows Other bucket when unspecified or unknown work unit states are present', async () => {
    const host = bootstrap(TestStudyBudgetHost);
    host.experiment.set({
      experimentType: 'STUDY',
      studyConfig: { maxTrialBudget: 5 },
      status: {
        activeState: 'INACTIVE',
        launchState: 'COMPLETED',
        studyFinalizationPending: true,
        childStateCounts: [{ state: 'FUTURE_STATE', count: '2' }],
      },
    });

    const harness = await getHarness(StudyBudgetScorecardHarness);
    expect(await harness.getLifecycleLabel()).toBe('Finalizing study');
    expect(await harness.getBucketValue('other')).toBe('2');
  });
});
