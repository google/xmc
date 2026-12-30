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
import { provideRouter } from '@angular/router';

import { ParallelCoordinatesData } from 'app/service/dashboard_models';
import { bootstrap, cleanState, setupModule } from 'app/testing/test';

import { StudyBestTrialScorecard } from './study_best_trial_scorecard';
import { StudyBestTrialScorecardHarness } from './testing/study_best_trial_scorecard_harness';

const SAMPLE_DATA: ParallelCoordinatesData = {
  axes: [
    { parameterId: 'lr', scaleType: 'LOG', doubleRange: { minValue: 0.0001, maxValue: 0.1 } },
    {
      parameterId: 'optimizer',
      scaleType: 'SCALE_TYPE_UNSPECIFIED',
      categoricalValues: ['', 'adam'],
    },
    { parameterId: 'dropout', scaleType: 'LINEAR', doubleRange: { minValue: 0, maxValue: 0.5 } },
  ],
  objective: { metricId: 'val_loss', goal: 'MINIMIZE', minValue: 0, maxValue: 1 },
  trajectories: [
    {
      wid: '9007199254740993',
      state: 'COMPLETED',
      objectiveValue: 0,
      numericValues: { lr: 0.01, dropout: 0.2 },
      categoricalValues: { optimizer: 'adam' },
    },
    {
      wid: '9007199254740992',
      trialId: 'trial-7',
      state: 'COMPLETED',
      objectiveValue: 0,
      numericValues: { lr: 0.001, dropout: 0 },
      categoricalValues: { optimizer: '' },
    },
  ],
};

@Component({
  selector: 'xmc-test-study-best-trial-host',
  standalone: true,
  imports: [StudyBestTrialScorecard],
  template: `<xmc-study-best-trial-scorecard
    [xid]="xid()"
    [parallelData]="parallelData()"
    [loading]="loading()"
    [unavailableReason]="unavailableReason()"
  />`,
  changeDetection: ChangeDetectionStrategy.OnPush,
})
class TestStudyBestTrialHost {
  readonly xid = signal('123');
  readonly parallelData = signal<ParallelCoordinatesData | null | undefined>(SAMPLE_DATA);
  readonly loading = signal(false);
  readonly unavailableReason = signal<string | null>(null);
}

describe('StudyBestTrialScorecard', () => {
  cleanState(() => {
    setupModule({ imports: [TestStudyBestTrialHost], providers: [provideRouter([])] });
    return {};
  }, beforeEach);

  it('renders best observed trial with lossless wid link, trialId, tie note, and ordered params', async () => {
    bootstrap(TestStudyBestTrialHost);
    const h = await getHarness(StudyBestTrialScorecardHarness);
    expect([
      await h.getTitle(),
      await h.getGoal(),
      await h.getObjective(),
      await h.getMetric(),
      await h.getWidText(),
      await h.getWidHref(),
      await h.getTrialId(),
      await h.getTieNote(),
      await h.getNonCompletedLabel(),
    ]).toEqual([
      'Best Observed Trial',
      'Minimize',
      '0',
      'val_loss',
      'WID 9007199254740992',
      '/experiments/123/workUnits/9007199254740992',
      'Trial trial-7',
      '2 tied (lowest WID)',
      null,
    ]);
    expect(await h.getParameters()).toEqual(['lr0.001', 'optimizer""', 'dropout0']);
  });

  it('flags non-completed winners and handles empty, loading, unavailable, and unsupported-goal states', async () => {
    const host = bootstrap(TestStudyBestTrialHost);
    const h = await getHarness(StudyBestTrialScorecardHarness);
    const maxObj = { metricId: 'acc', goal: 'MAXIMIZE' as const, minValue: 0, maxValue: 1 };
    const single = (wid: string, state: 'RUNNING' | 'INITIALIZING'): ParallelCoordinatesData => ({
      axes: [],
      objective: maxObj,
      trajectories: [
        { wid, state, objectiveValue: 0.91, numericValues: {}, categoricalValues: {} },
      ],
    });

    host.parallelData.set(single('5', 'RUNNING'));
    expect([
      await h.getGoal(),
      await h.getNonCompletedLabel(),
      await h.getTrialId(),
      await h.getTieNote(),
    ]).toEqual(['Maximize', 'Running (non-completed)', null, null]);
    host.parallelData.set(single('6', 'INITIALIZING'));
    expect(await h.getNonCompletedLabel()).toBe('INITIALIZING (non-completed)');

    host.parallelData.set({ ...SAMPLE_DATA, trajectories: [] });
    expect(await h.getEmptyMessage()).toBe('No measured trials yet.');
    host.parallelData.set({ ...SAMPLE_DATA, objective: undefined });
    expect(await h.getEmptyMessage()).toBe('Objective goal is not specified.');
    host.parallelData.set(undefined);
    host.loading.set(true);
    expect(await h.getEmptyMessage()).toBe('Loading best observed trial…');
    host.loading.set(false);
    host.unavailableReason.set('Performance dashboards are disabled.');
    expect(await h.getEmptyMessage()).toBe('Performance dashboards are disabled.');
  });
});
