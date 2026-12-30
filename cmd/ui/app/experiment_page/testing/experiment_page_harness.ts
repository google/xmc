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
import { ComponentHarness } from '@angular/cdk/testing';
import { MatButtonHarness } from '@angular/material/button/testing';
import { MatTabGroupHarness } from '@angular/material/tabs/testing';

import { LoadingBarHarness } from 'app/common/components/loading_bar/testing/loading_bar_harness';
import { ParallelCoordinatesDashboardHarness } from 'app/experiment_page/parallel_coordinates_dashboard/testing/parallel_coordinates_dashboard_harness';
import { WorkUnitsTableHarness } from 'app/experiment_page/work_units_table/testing/work_units_table_harness';

import { StudyAlgorithmScorecardHarness } from '../study_scorecards/testing/study_algorithm_scorecard_harness';
import { StudyBestTrialScorecardHarness } from '../study_scorecards/testing/study_best_trial_scorecard_harness';
import { StudyBudgetScorecardHarness } from '../study_scorecards/testing/study_budget_scorecard_harness';
import { StudyConfigSummaryHarness } from '../study_scorecards/testing/study_config_summary_harness';
import { StudySearchSpaceScorecardHarness } from '../study_scorecards/testing/study_search_space_scorecard_harness';

/** Harness for interacting with <xmc-experiment-page> in tests. */
export class ExperimentPageHarness extends ComponentHarness {
  static hostSelector = 'xmc-experiment-page, [data-component-selector="xmc-experiment-page"]';

  private readonly _loadingBar = this.locatorForOptional(LoadingBarHarness);
  private readonly _title = this.locatorForOptional('.experiment-title');
  private readonly _studyBadge = this.locatorForOptional('[data-testid="study-type-badge"]');
  private readonly _experimentTypeValue = this.locatorForOptional(
    '[data-testid="experiment-type-row"] dd',
  );
  private readonly _notesSectionTitle = this.locatorForOptional(
    '[data-testid="notes-section-title"]',
  );
  private readonly _notes = this.locatorForOptional('[data-testid="experiment-notes"]');
  private readonly _studyConfigSummary = this.locatorForOptional(StudyConfigSummaryHarness);
  private readonly _urlsWidget = this.locatorForOptional('xmc-urls-widget');
  private readonly _urlLinks = this.locatorForAll('xmc-urls-widget a');
  private readonly _stopButton = this.locatorForOptional(
    MatButtonHarness.with({ selector: '[data-testid="stop-experiment-button"]' }),
  );
  private readonly _restartButton = this.locatorForOptional(
    MatButtonHarness.with({ text: /Restart Experiment/ }),
  );
  private readonly _editButton = this.locatorForOptional(
    MatButtonHarness.with({ text: /Edit Experiment/ }),
  );
  private readonly _tabGroup = this.locatorFor(MatTabGroupHarness);
  private readonly _studyBudgetScorecard = this.locatorForOptional(StudyBudgetScorecardHarness);
  private readonly _studyAlgorithmScorecard = this.locatorForOptional(
    StudyAlgorithmScorecardHarness,
  );
  private readonly _studySearchSpaceScorecard = this.locatorForOptional(
    StudySearchSpaceScorecardHarness,
  );
  private readonly _studyBestTrialScorecard = this.locatorForOptional(
    StudyBestTrialScorecardHarness,
  );
  private readonly _parallelDashboard = this.locatorForOptional(
    ParallelCoordinatesDashboardHarness,
  );
  private readonly _workUnitsTable = this.locatorForOptional(WorkUnitsTableHarness);

  async hasLoadingBar(): Promise<boolean> {
    return !!(await this._loadingBar());
  }

  async isLoading(): Promise<boolean> {
    const loadingBar = await this._loadingBar();
    if (!loadingBar) return false;
    return !(await loadingBar.isRefreshing());
  }

  async isRefreshing(): Promise<boolean> {
    const loadingBar = await this._loadingBar();
    if (!loadingBar) return false;
    return loadingBar.isRefreshing();
  }

  async hasTitle(): Promise<boolean> {
    return !!(await this._title());
  }

  async getTitleText(): Promise<string | null> {
    return (await this._title())?.text() ?? null;
  }

  async hasStudyBadge(): Promise<boolean> {
    return !!(await this._studyBadge());
  }

  async getStudyBadgeText(): Promise<string | null> {
    return (await this._studyBadge())?.text() ?? null;
  }

  async hasExperimentTypeRow(): Promise<boolean> {
    return !!(await this._experimentTypeValue());
  }

  async getExperimentTypeText(): Promise<string | null> {
    return (await this._experimentTypeValue())?.text() ?? null;
  }

  async getNotesSectionTitle(): Promise<string | null> {
    return (await this._notesSectionTitle())?.text() ?? null;
  }

  async getNotesText(): Promise<string | null> {
    return (await this._notes())?.text() ?? null;
  }

  async hasStudyConfigSummary(): Promise<boolean> {
    return !!(await this._studyConfigSummary());
  }

  async getStudyConfigSummary(): Promise<StudyConfigSummaryHarness> {
    const summary = await this._studyConfigSummary();
    if (!summary) {
      throw new Error('StudyConfigSummary not found.');
    }
    return summary;
  }

  async hasUrlsWidget(): Promise<boolean> {
    return !!(await this._urlsWidget());
  }

  async getUrlLinkHrefs(): Promise<string[]> {
    const links = await this._urlLinks();
    const hrefs = await Promise.all(links.map((link) => link.getAttribute('href')));
    return hrefs.filter((href): href is string => href !== null);
  }

  async hasStopButton(): Promise<boolean> {
    return !!(await this._stopButton());
  }

  async getStopButtonText(): Promise<string | null> {
    return (await this._stopButton())?.getText() ?? null;
  }

  async clickStopExperiment(): Promise<void> {
    const button = await this._stopButton();
    if (!button) {
      throw new Error('Stop button not found.');
    }
    await button.click();
  }

  async hasRestartButton(): Promise<boolean> {
    return !!(await this._restartButton());
  }

  async clickRestartExperiment(): Promise<void> {
    const button = await this._restartButton();
    if (!button) {
      throw new Error('Restart Experiment button not found.');
    }
    await button.click();
  }

  async hasEditButton(): Promise<boolean> {
    return !!(await this._editButton());
  }

  async clickEditExperiment(): Promise<void> {
    const button = await this._editButton();
    if (!button) {
      throw new Error('Edit Experiment button not found.');
    }
    await button.click();
  }

  async getTabLabels(): Promise<string[]> {
    const tabGroup = await this._tabGroup();
    const tabs = await tabGroup.getTabs();
    return Promise.all(tabs.map((tab) => tab.getLabel()));
  }
  getSelectedTabLabel = async (): Promise<string> =>
    (await (await this._tabGroup()).getSelectedTab()).getLabel();
  selectTab = async (label: string): Promise<void> => (await this._tabGroup()).selectTab({ label });

  async hasStatusHistoryTab(): Promise<boolean> {
    const tabGroup = await this._tabGroup();
    const tabs = await tabGroup.getTabs({ label: 'Status History' });
    return tabs.length > 0;
  }

  async hasStudyBudgetScorecard(): Promise<boolean> {
    return !!(await this._studyBudgetScorecard());
  }

  async getStudyBudgetScorecard(): Promise<StudyBudgetScorecardHarness> {
    const card = await this._studyBudgetScorecard();
    if (!card) {
      throw new Error('StudyBudgetScorecard not found.');
    }
    return card;
  }

  async hasStudyAlgorithmScorecard(): Promise<boolean> {
    return !!(await this._studyAlgorithmScorecard());
  }

  async getStudyAlgorithmScorecard(): Promise<StudyAlgorithmScorecardHarness> {
    const card = await this._studyAlgorithmScorecard();
    if (!card) {
      throw new Error('StudyAlgorithmScorecard not found.');
    }
    return card;
  }

  async hasStudySearchSpaceScorecard(): Promise<boolean> {
    return !!(await this._studySearchSpaceScorecard());
  }

  async getStudySearchSpaceScorecard(): Promise<StudySearchSpaceScorecardHarness> {
    const card = await this._studySearchSpaceScorecard();
    if (!card) {
      throw new Error('StudySearchSpaceScorecard not found.');
    }
    return card;
  }

  async hasStudyBestTrialScorecard(): Promise<boolean> {
    return !!(await this._studyBestTrialScorecard());
  }

  async getStudyBestTrialScorecard(): Promise<StudyBestTrialScorecardHarness> {
    const card = await this._studyBestTrialScorecard();
    if (!card) {
      throw new Error('StudyBestTrialScorecard not found.');
    }
    return card;
  }

  async hasParallelCoordinatesDashboard(): Promise<boolean> {
    return !!(await this._parallelDashboard());
  }

  async hasWorkUnitsTable(): Promise<boolean> {
    return !!(await this._workUnitsTable());
  }
}
