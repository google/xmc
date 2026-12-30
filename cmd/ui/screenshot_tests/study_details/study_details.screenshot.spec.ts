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

import { expect, type Page, type Route, test } from '@playwright/test';

import type { Experiment } from 'app/protos/experiment_state_server';

import {
  buildLargeStudyExperiment,
  LONG_STUDY_PARAMETER_NAME,
  MOCK_STUDY_EXPERIMENT,
  MOCK_STUDY_NOTES,
  MOCK_STUDY_PARALLEL_CHART_DATA,
  MOCK_STUDY_XID,
  TRIAL_TEMPLATE_SENTINEL,
} from '../mock_study_fixtures';
import {
  mockMethodRoute,
  setupMockRoutes,
  setupScreenshotEnvironment,
  waitForScreenshotFonts,
} from '../test_utils';

const EXPERIMENT_PAGE_SELECTOR = 'xmc-experiment-page';
const STUDY_TYPE_BADGE_SELECTOR = '[data-testid="study-type-badge"]';
const EXPERIMENT_TYPE_ROW_SELECTOR = '[data-testid="experiment-type-row"]';
const NOTES_SECTION_TITLE_SELECTOR = '[data-testid="notes-section-title"]';
const EXPERIMENT_NOTES_SELECTOR = '[data-testid="experiment-notes"]';
const STUDY_CONFIG_SUMMARY_SELECTOR = 'xmc-study-config-summary';
const STUDY_CONFIG_METRIC_SELECTOR = '[data-testid="study-config-metric"]';
const STUDY_CONFIG_GOAL_SELECTOR = '[data-testid="study-config-goal"]';
const STUDY_CONFIG_ALGORITHM_SELECTOR = '[data-testid="study-config-algorithm"]';
const STUDY_CONFIG_BUDGET_SELECTOR = '[data-testid="study-config-budget"]';
const STUDY_CONFIG_PARALLEL_SELECTOR = '[data-testid="study-config-parallelTrials"]';
const STUDY_BUDGET_SCORECARD_SELECTOR = 'xmc-study-budget-scorecard';
const STUDY_BUDGET_VALUE_SELECTOR = '[data-testid="study-budget-value"]';
const STUDY_LIFECYCLE_CHIP_SELECTOR = '[data-testid="study-lifecycle-chip"]';
const STUDY_ALGORITHM_SCORECARD_SELECTOR = 'xmc-study-algorithm-scorecard';
const STUDY_ALGORITHM_VALUE_SELECTOR = '[data-testid="study-algorithm-value"]';
const STUDY_PARALLEL_TRIALS_VALUE_SELECTOR = '[data-testid="study-parallel-trials-value"]';
const STUDY_SEARCH_SPACE_SCORECARD_SELECTOR = 'xmc-study-search-space-scorecard';
const SEARCH_SPACE_COUNT_SELECTOR = '[data-testid="search-space-count"]';
const SEARCH_SPACE_CHIP_SELECTOR = '[data-testid="search-space-chip"]';
const SEARCH_SPACE_CHIP_NAME_SELECTOR = '[data-testid="search-space-chip-name"]';
const SEARCH_SPACE_CHIP_SCALE_SELECTOR = '[data-testid="search-space-chip-scale"]';
const SEARCH_SPACE_CHIP_FIXED_SELECTOR = '[data-testid="search-space-chip-fixed"]';
const SEARCH_SPACE_TOGGLE_SELECTOR = '[data-testid="search-space-toggle"]';
const STOP_BUTTON_SELECTOR = '[data-testid="stop-experiment-button"]';
const RESTART_BUTTON_SELECTOR = '[data-testid="restart-experiment-button"]';
const DIALOG_SELECTOR = 'mat-dialog-container';
const PARALLEL_CANVAS_ELEMENT_SELECTOR = '[data-testid="parallel-coordinates-canvas"] canvas';
const TRAJECTORY_ROW_SELECTOR = '[data-testid="trajectory-row"]';
const DASHBOARD_DISABLED_NOTICE_SELECTOR = '[data-testid="study-dashboard-disabled-notice"]';
const WORK_UNITS_TABLE_SELECTOR = 'xmc-work-units-table';
const WORK_UNIT_ROW_SELECTOR = 'xmc-work-units-table table tr.mat-mdc-row';
const ARTIFACTS_PIPELINE_SELECTOR = 'xmc-artifacts-list .pipeline-container';
const STATUS_MESSAGES_LIST_SELECTOR = 'xmc-status-messages-list';

const STUDY_EXPERIMENT_REGEX = new RegExp(`/experiments/${MOCK_STUDY_XID}(?:\\?.*)?$`);
const STUDY_CHART_DATA_REGEX = new RegExp(
  `/experiments/${MOCK_STUDY_XID}/charts/study-${MOCK_STUDY_XID}-parallel-coordinates:getData(?:\\?.*)?$`,
);
const STUDY_WORK_UNITS_REGEX = new RegExp(`/experiments/${MOCK_STUDY_XID}/workUnits(?:\\?.*)?$`);
const STUDY_BATCH_STOP_REGEX = new RegExp(
  `/experiments/${MOCK_STUDY_XID}/workUnits:batchStop(?:\\?.*)?$`,
);

interface StudyNavigationOptions {
  readonly experiment?: Experiment;
  readonly dashboardEnabled?: boolean;
  readonly pageHeightPx?: number;
}

async function waitForParallelCanvasSettled(page: Page) {
  await page.waitForFunction(
    (selector) => {
      const canvases = Array.from(document.querySelectorAll<HTMLCanvasElement>(selector));
      if (
        canvases.length === 0 ||
        canvases.some((canvas) => canvas.width === 0 || canvas.height === 0)
      ) {
        return false;
      }
      const snapshot = canvases.map((canvas) => canvas.toDataURL()).join('|');
      const win = window as Window & { __lastStudyChartSnapshot?: string };
      const isStable = win.__lastStudyChartSnapshot === snapshot;
      win.__lastStudyChartSnapshot = snapshot;
      return isStable;
    },
    PARALLEL_CANVAS_ELEMENT_SELECTOR,
    { polling: 300 },
  );
}

async function navigateToStudyPage(page: Page, options: StudyNavigationOptions = {}) {
  const experiment = options.experiment ?? MOCK_STUDY_EXPERIMENT;
  const dashboardEnabled = options.dashboardEnabled ?? true;
  const pageHeightPx = options.pageHeightPx ?? 1520;

  await page.setViewportSize({ width: 1600, height: pageHeightPx + 50 });
  await setupMockRoutes(page);

  if (!dashboardEnabled) {
    await page.route(/\/config\.js/, async (route: Route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/javascript',
        body: `window.XMC_API_URL = ""; window.XMC_FEATURE_FLAGS = new Proxy({}, { get: (target, prop) => (typeof prop === "symbol" || prop === "then" || prop in Object.prototype ? Reflect.get(target, prop) : prop !== "performanceDashboardEnabled") });`,
      });
    });
  }

  await mockMethodRoute(page, {
    method: 'GET',
    urlPattern: STUDY_EXPERIMENT_REGEX,
    payload: experiment,
  });

  if (dashboardEnabled) {
    await mockMethodRoute(page, {
      method: 'GET',
      urlPattern: STUDY_CHART_DATA_REGEX,
      payload: MOCK_STUDY_PARALLEL_CHART_DATA,
    });
  }

  const experimentResponsePromise = page.waitForResponse(
    (resp) =>
      STUDY_EXPERIMENT_REGEX.test(resp.url()) &&
      resp.request().resourceType() !== 'document' &&
      resp.status() === 200,
  );
  const secondaryResponsePromise = dashboardEnabled
    ? page.waitForResponse(
        (resp) => STUDY_CHART_DATA_REGEX.test(resp.url()) && resp.status() === 200,
      )
    : page.waitForResponse(
        (resp) =>
          STUDY_WORK_UNITS_REGEX.test(resp.url()) &&
          resp.request().resourceType() !== 'document' &&
          resp.status() === 200,
      );

  await page.goto(`/experiments/${MOCK_STUDY_XID}`);
  await page.waitForSelector(EXPERIMENT_PAGE_SELECTOR);
  await Promise.all([experimentResponsePromise, secondaryResponsePromise]);

  await page.locator(STUDY_TYPE_BADGE_SELECTOR).waitFor({ state: 'visible' });
  await page.locator(STUDY_CONFIG_SUMMARY_SELECTOR).waitFor({ state: 'visible' });
  await page.locator(STUDY_BUDGET_SCORECARD_SELECTOR).waitFor({ state: 'visible' });
  await page.locator(STUDY_ALGORITHM_SCORECARD_SELECTOR).waitFor({ state: 'visible' });
  await page.locator(STUDY_SEARCH_SPACE_SCORECARD_SELECTOR).waitFor({ state: 'visible' });

  await setupScreenshotEnvironment(page);
  await page.addStyleTag({
    content: `
      xmc-experiment-page {
        display: flex !important;
        flex-direction: column !important;
        box-sizing: border-box !important;
        height: ${pageHeightPx}px !important;
        min-height: ${pageHeightPx}px !important;
      }
    `,
  });

  if (dashboardEnabled) {
    await page.locator(PARALLEL_CANVAS_ELEMENT_SELECTOR).first().waitFor({ state: 'visible' });
    await page.locator(TRAJECTORY_ROW_SELECTOR).first().waitFor({ state: 'visible' });
    await waitForParallelCanvasSettled(page);
  } else {
    await page.locator(DASHBOARD_DISABLED_NOTICE_SELECTOR).waitFor({ state: 'visible' });
    await page.locator(WORK_UNIT_ROW_SELECTOR).first().waitFor({ state: 'visible' });
  }

  await waitForScreenshotFonts(page);
}

test.describe('Study Experiment Details Page - Screenshot Tests', () => {
  test('should render STUDY (HPO) badge, summary with preserved notes, and all three scorecards', async ({
    page,
  }) => {
    await navigateToStudyPage(page);

    const expPage = page.locator(EXPERIMENT_PAGE_SELECTOR);
    await expect(expPage).toBeVisible();
    await expect(page.locator(STUDY_TYPE_BADGE_SELECTOR)).toHaveText('STUDY (HPO)');
    await expect(page.locator(EXPERIMENT_TYPE_ROW_SELECTOR)).toContainText('STUDY (HPO)');
    await expect(page.locator(NOTES_SECTION_TITLE_SELECTOR)).toHaveText(
      'Study Configuration & Notes',
    );
    await expect(page.locator(EXPERIMENT_NOTES_SELECTOR)).toHaveText(MOCK_STUDY_NOTES);

    await expect(page.locator(STUDY_CONFIG_METRIC_SELECTOR)).toContainText('val/accuracy');
    await expect(page.locator(STUDY_CONFIG_GOAL_SELECTOR)).toContainText('Maximize');
    await expect(page.locator(STUDY_CONFIG_ALGORITHM_SELECTOR)).toContainText(
      'Quasi-Random Search',
    );
    await expect(page.locator(STUDY_CONFIG_BUDGET_SELECTOR)).toContainText('20');
    await expect(page.locator(STUDY_CONFIG_PARALLEL_SELECTOR)).toContainText('4');

    await expect(page.locator(STUDY_BUDGET_VALUE_SELECTOR)).toContainText('10 / 20');
    await expect(page.locator(STUDY_LIFECYCLE_CHIP_SELECTOR)).toHaveText('Launching');
    await expect(page.locator(STUDY_ALGORITHM_VALUE_SELECTOR)).toHaveText('Quasi-Random Search');
    await expect(page.locator(STUDY_PARALLEL_TRIALS_VALUE_SELECTOR)).toHaveText('4');

    const searchSpaceCard = page.locator(STUDY_SEARCH_SPACE_SCORECARD_SELECTOR);
    await expect(searchSpaceCard.locator(SEARCH_SPACE_COUNT_SELECTOR)).toHaveText('6 parameters');
    await expect(searchSpaceCard.locator(SEARCH_SPACE_TOGGLE_SELECTOR)).toHaveCount(0);

    const chips = searchSpaceCard.locator(SEARCH_SPACE_CHIP_SELECTOR);
    await expect(chips).toHaveCount(6);
    await expect(searchSpaceCard.locator(SEARCH_SPACE_CHIP_NAME_SELECTOR)).toHaveText([
      'learning_rate',
      'warmup_steps',
      'momentum',
      'fixed_seed',
      'optimizer',
      LONG_STUDY_PARAMETER_NAME,
    ]);
    await expect(searchSpaceCard.locator(SEARCH_SPACE_CHIP_SCALE_SELECTOR)).toHaveText([
      'Log',
      'Linear',
      'Reverse log',
      'Unspecified',
      'Not applicable',
      'Linear',
    ]);
    await expect(chips.nth(0)).toHaveAttribute(
      'aria-label',
      'learning_rate | Double · Log | Domain: [0.0001, 0.1]',
    );
    await expect(chips.nth(1)).toHaveAttribute(
      'aria-label',
      'warmup_steps | Integer · Linear | Domain: [0, 1000]',
    );
    await expect(chips.nth(2)).toHaveAttribute(
      'aria-label',
      'momentum | Double · Reverse log | Domain: [0.5, 0.99]',
    );
    await expect(chips.nth(3)).toHaveAttribute(
      'aria-label',
      'fixed_seed | Integer · Unspecified | Domain: [42, 42] | Fixed',
    );
    await expect(chips.nth(3).locator(SEARCH_SPACE_CHIP_FIXED_SELECTOR)).toHaveText('Fixed');
    await expect(chips.nth(4)).toHaveAttribute(
      'aria-label',
      'optimizer | Categorical · Not applicable | Domain: adamw, sgd, rmsprop',
    );
    await expect(chips.nth(5)).toHaveAttribute(
      'aria-label',
      `${LONG_STUDY_PARAMETER_NAME} | Discrete · Linear | Domain: 0, 16, 32, 64`,
    );

    await expect(expPage).toHaveScreenshot('study-details-page.png');
  });

  test('should collapse a 100-parameter study, expand with keyboard, and keep the last parameter reachable', async ({
    page,
  }) => {
    await navigateToStudyPage(page, { experiment: buildLargeStudyExperiment(100) });

    const expPage = page.locator(EXPERIMENT_PAGE_SELECTOR);
    const searchSpaceCard = page.locator(STUDY_SEARCH_SPACE_SCORECARD_SELECTOR);
    const chips = searchSpaceCard.locator(SEARCH_SPACE_CHIP_SELECTOR);
    const toggleButton = searchSpaceCard.locator(SEARCH_SPACE_TOGGLE_SELECTOR);

    await expect(searchSpaceCard.locator(SEARCH_SPACE_COUNT_SELECTOR)).toHaveText('100 parameters');
    await expect(chips).toHaveCount(6);
    await expect(toggleButton).toHaveAttribute('aria-expanded', 'false');
    await expect(toggleButton).toHaveText('Show all 100 parameters (94 more)');

    await expect(expPage).toHaveScreenshot('study-details-100-params-collapsed.png');

    await toggleButton.focus();
    await expect(toggleButton).toBeFocused();
    await page.keyboard.press('Enter');

    await expect(toggleButton).toHaveAttribute('aria-expanded', 'true');
    await expect(toggleButton).toHaveText('Show fewer parameters');
    await expect(chips).toHaveCount(100);

    const lastChip = chips.nth(99);
    await lastChip.scrollIntoViewIfNeeded();
    await expect(lastChip).toBeVisible();
    await lastChip.focus();
    await expect(lastChip).toBeFocused();
    await expect(lastChip.locator(SEARCH_SPACE_CHIP_NAME_SELECTOR)).toHaveText('param_100');
    await expect(lastChip).toHaveAttribute(
      'aria-label',
      'param_100 | Integer · Linear | Domain: [0, 1000]',
    );
  });

  test('should keep study identity, summary, notes, and scorecards rendered when dashboards are disabled', async ({
    page,
  }) => {
    await navigateToStudyPage(page, { dashboardEnabled: false, pageHeightPx: 1340 });

    const expPage = page.locator(EXPERIMENT_PAGE_SELECTOR);
    await expect(page.locator(STUDY_TYPE_BADGE_SELECTOR)).toHaveText('STUDY (HPO)');
    await expect(page.locator(EXPERIMENT_TYPE_ROW_SELECTOR)).toContainText('STUDY (HPO)');
    await expect(page.locator(STUDY_CONFIG_SUMMARY_SELECTOR)).toBeVisible();
    await expect(page.locator(EXPERIMENT_NOTES_SELECTOR)).toHaveText(MOCK_STUDY_NOTES);
    await expect(page.locator(STUDY_BUDGET_SCORECARD_SELECTOR)).toBeVisible();
    await expect(page.locator(STUDY_ALGORITHM_SCORECARD_SELECTOR)).toBeVisible();
    await expect(page.locator(STUDY_SEARCH_SPACE_SCORECARD_SELECTOR)).toBeVisible();

    await expect(page.locator(DASHBOARD_DISABLED_NOTICE_SELECTOR)).toContainText(
      'Performance dashboards are disabled. Showing the standard work units table.',
    );
    await expect(page.locator(WORK_UNITS_TABLE_SELECTOR)).toBeVisible();
    await expect(page.locator(PARALLEL_CANVAS_ELEMENT_SELECTOR)).toHaveCount(0);

    await expect(expPage).toHaveScreenshot('study-details-dashboard-disabled.png');
  });

  test('should show Stop current trials with study dialog text and hide Restart Experiment', async ({
    page,
  }) => {
    await navigateToStudyPage(page);

    const batchStopRequests = await mockMethodRoute(page, {
      method: 'POST',
      urlPattern: STUDY_BATCH_STOP_REGEX,
      payload: { name: `operations/batch-stop-${MOCK_STUDY_XID}` },
    });

    const stopButton = page.locator(STOP_BUTTON_SELECTOR);
    await expect(stopButton).toBeVisible();
    await expect(stopButton).toContainText('Stop current trials');
    await expect(page.locator(RESTART_BUTTON_SELECTOR)).toHaveCount(0);

    const dialog = page.locator(DIALOG_SELECTOR);
    await stopButton.click();
    await expect(dialog).toBeVisible();
    await expect(dialog).toContainText('Stop Current Trials');
    await expect(dialog).toContainText(
      'This stops the current trials, does not cancel the study, and the study may launch more trials until its budget is used. Continue?',
    );

    await dialog.getByRole('button', { name: 'Cancel' }).click();
    await expect(dialog).toBeHidden();
    expect(batchStopRequests).toHaveLength(0);

    const stopResponsePromise = page.waitForResponse(
      (resp) => STUDY_BATCH_STOP_REGEX.test(resp.url()) && resp.request().method() === 'POST',
    );
    await stopButton.click();
    await expect(dialog).toBeVisible();
    await dialog.getByRole('button', { name: 'Confirm' }).click();
    await stopResponsePromise;

    expect(batchStopRequests).toHaveLength(1);
    expect(batchStopRequests[0].method).toBe('POST');
  });

  test('should never render trialTemplate sentinel values anywhere on the study page', async ({
    page,
  }) => {
    await navigateToStudyPage(page);

    const expPage = page.locator(EXPERIMENT_PAGE_SELECTOR);
    expect(await expPage.innerText()).not.toContain(TRIAL_TEMPLATE_SENTINEL);
    expect(await expPage.innerHTML()).not.toContain(TRIAL_TEMPLATE_SENTINEL);

    await page.getByRole('tab', { name: 'Artifacts' }).click();
    await page.locator(ARTIFACTS_PIPELINE_SELECTOR).waitFor({ state: 'visible' });
    expect(await expPage.innerHTML()).not.toContain(TRIAL_TEMPLATE_SENTINEL);

    await page.getByRole('tab', { name: 'Status History' }).click();
    await page.locator(STATUS_MESSAGES_LIST_SELECTOR).waitFor({ state: 'visible' });
    expect(await expPage.innerHTML()).not.toContain(TRIAL_TEMPLATE_SENTINEL);
  });
});
