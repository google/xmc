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

import { expect, test } from '@playwright/test';

import { MOCK_EXPERIMENT_DETAILS, MOCK_EXPERIMENT_WORK_UNITS } from '../mock_experiment_fixtures';
import {
  mockMethodRoute,
  setupMockRoutes,
  setupScreenshotEnvironment,
  waitForScreenshotFonts,
} from '../test_utils';

const EXPERIMENT_PAGE_SELECTOR = 'xmc-experiment-page';
const EXPERIMENT_TITLE_SELECTOR = '.experiment-title';
const EXPERIMENT_METADATA_SELECTOR = '.experiment-summary-metadata';
const WORK_UNIT_ROW_SELECTOR = 'xmc-work-units-table table tr.mat-mdc-row';
const WORK_UNIT_MAIN_ROW_SELECTOR = 'xmc-work-units-table table tr.mat-mdc-row:not(.detail-row)';
const ARTIFACTS_PIPELINE_SELECTOR = 'xmc-artifacts-list .pipeline-container';
const ARTIFACT_CARD_SELECTOR = 'xmc-artifacts-list xmc-artifact-card';
const STATUS_MESSAGES_LIST_SELECTOR = 'xmc-status-messages-list';
const STATUS_TIMELINE_ITEM_SELECTOR = 'xmc-status-messages-list .timeline-item';
const DIALOG_SELECTOR = 'mat-dialog-container';
const EDIT_FORM_SELECTOR = 'xmc-edit-experiment-form';
const EDIT_NAME_INPUT_SELECTOR = 'xmc-edit-experiment-form input[formcontrolname="name"]';
const EDIT_TAGS_INPUT_SELECTOR = 'xmc-edit-experiment-form input[formcontrolname="tags"]';
const EDIT_NOTES_TEXTAREA_SELECTOR = 'xmc-edit-experiment-form textarea[formcontrolname="notes"]';
const EDIT_SAVE_BUTTON_SELECTOR = 'xmc-edit-experiment-form [data-testid="save-button"]';
const WORK_UNITS_TABLE_SELECTOR = 'xmc-work-units-table';
const WORK_UNITS_SORT_ID_SELECTOR = 'xmc-work-units-table th[mat-sort-header="work_unit_id"]';
const WORK_UNITS_FILTER_BTN_SELECTOR = 'xmc-work-units-table xmc-filter-menu button';
const WORK_UNITS_PAGINATOR_SELECTOR = 'xmc-work-units-table .paginator';
const CDK_OVERLAY_BACKDROP_SELECTOR = '.cdk-overlay-backdrop';
const BATCH_STOP_REGEX = /\/experiments\/10293841\/workUnits:batchStop(?:\?.*)?$/;
const BATCH_RESTART_REGEX = /\/experiments\/10293841\/workUnits:batchRestart(?:\?.*)?$/;
const EXPERIMENT_ENDPOINT_REGEX = /\/experiments\/10293841(?:\?.*)?$/;
const WORK_UNITS_ENDPOINT_REGEX = /\/experiments\/10293841\/workUnits(?:\?.*)?$/;
const STUDY_EXPERIMENT_REGEX = /\/experiments\/20481024(?:\?.*)?$/;
const STUDY_CHART_DATA_REGEX =
  /\/experiments\/20481024\/charts\/study-20481024-parallel-coordinates:getData(?:\?.*)?$/;
const STUDY_BEST_TRIAL_OBJECTIVE_SELECTOR = '[data-testid="study-best-trial-objective"]';
const STUDY_TRAJECTORY_ROW_SELECTOR = '[data-testid="trajectory-row"]';

test.describe('Experiment Details Page - Screenshot Tests', () => {
  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 1600, height: 1200 });
    await setupMockRoutes(page);

    const expResponsePromise = page.waitForResponse(
      (resp) =>
        /\/experiments\/10293841(?:\?.*)?$/.test(resp.url()) &&
        resp.request().resourceType() !== 'document' &&
        resp.status() === 200,
    );
    const workUnitsResponsePromise = page.waitForResponse(
      (resp) =>
        /\/experiments\/10293841\/workUnits(?:\?.*)?$/.test(resp.url()) &&
        resp.request().resourceType() !== 'document' &&
        resp.status() === 200,
    );

    await page.goto('/experiments/10293841');
    await page.waitForSelector(EXPERIMENT_PAGE_SELECTOR);
    await expResponsePromise;
    await workUnitsResponsePromise;

    // Ensure metadata card and work units table rows render
    await page.locator(EXPERIMENT_METADATA_SELECTOR).waitFor({ state: 'visible' });
    await page.locator(WORK_UNIT_ROW_SELECTOR).first().waitFor({
      state: 'visible',
    });

    await setupScreenshotEnvironment(page);

    // Ensure fixed container height for deterministic cross-environment visual bounding box capture
    await page.addStyleTag({
      content: `
        xmc-experiment-page {
          display: flex !important;
          flex-direction: column !important;
          box-sizing: border-box !important;
          height: 1150px !important;
          min-height: 1150px !important;
          overflow: hidden !important;
        }
      `,
    });
  });

  test('should match baseline screenshot for the Experiment Details page (Work Units tab)', async ({
    page,
  }) => {
    const expPage = page.locator(EXPERIMENT_PAGE_SELECTOR);
    await expect(expPage).toBeVisible();

    const headerTitle = page.locator(EXPERIMENT_TITLE_SELECTOR);
    await expect(headerTitle).toHaveText('Gemini 1.5 Pro Fine-Tuning - Run 42');

    const workUnitRows = page.locator(WORK_UNIT_MAIN_ROW_SELECTOR);
    await expect(workUnitRows).toHaveCount(4);

    await expect(expPage).toHaveScreenshot('experiment-details-page.png');
  });

  test('should match baseline screenshot for the Artifacts tab', async ({ page }) => {
    const expPage = page.locator(EXPERIMENT_PAGE_SELECTOR);
    await expect(expPage).toBeVisible();

    // Switch to Artifacts tab
    const artifactsTab = page.getByRole('tab', { name: 'Artifacts' });
    await artifactsTab.click();

    await page.locator(ARTIFACTS_PIPELINE_SELECTOR).waitFor({ state: 'visible' });
    await page.locator(ARTIFACT_CARD_SELECTOR).first().waitFor({ state: 'visible' });

    await expect(expPage).toHaveScreenshot('experiment-details-artifacts-tab.png');
  });

  test('should match baseline screenshot for the Status History tab', async ({ page }) => {
    const expPage = page.locator(EXPERIMENT_PAGE_SELECTOR);
    await expect(expPage).toBeVisible();

    const statusHistoryTab = page.getByRole('tab', { name: 'Status History' });
    await statusHistoryTab.click();

    await page.locator(STATUS_MESSAGES_LIST_SELECTOR).waitFor({ state: 'visible' });
    const timelineItems = page.locator(STATUS_TIMELINE_ITEM_SELECTOR);
    await timelineItems.first().waitFor({ state: 'visible' });
    await expect(timelineItems).toHaveCount(4);
    await waitForScreenshotFonts(page);

    await expect(expPage).toHaveScreenshot('experiment-details-status-history-tab.png');
  });

  test('should send POST :batchStop and :batchRestart when confirmed and nothing when cancelled', async ({
    page,
  }) => {
    const batchStopRequests = await mockMethodRoute(page, {
      method: 'POST',
      urlPattern: BATCH_STOP_REGEX,
      payload: { name: 'operations/batch-stop-10293841' },
    });
    const batchRestartRequests = await mockMethodRoute(page, {
      method: 'POST',
      urlPattern: BATCH_RESTART_REGEX,
      payload: { name: 'operations/batch-restart-10293841' },
    });

    const dialog = page.locator(DIALOG_SELECTOR);

    // Cancel Stop Experiment
    await page.getByRole('button', { name: 'Stop Experiment' }).click();
    await expect(dialog).toBeVisible();
    await dialog.getByRole('button', { name: 'Cancel' }).click();
    await expect(dialog).toBeHidden();
    expect(batchStopRequests).toHaveLength(0);

    // Confirm Stop Experiment
    const stopPromise = page.waitForResponse(
      (resp) => BATCH_STOP_REGEX.test(resp.url()) && resp.request().method() === 'POST',
    );
    await page.getByRole('button', { name: 'Stop Experiment' }).click();
    await expect(dialog).toBeVisible();
    await dialog.getByRole('button', { name: 'Confirm' }).click();
    await stopPromise;
    expect(batchStopRequests).toHaveLength(1);
    expect(batchStopRequests[0].method).toBe('POST');

    // Cancel Restart Experiment
    await page.getByRole('button', { name: 'Restart Experiment' }).click();
    await expect(dialog).toBeVisible();
    await dialog.getByRole('button', { name: 'Cancel' }).click();
    await expect(dialog).toBeHidden();
    expect(batchRestartRequests).toHaveLength(0);

    // Confirm Restart Experiment
    const restartPromise = page.waitForResponse(
      (resp) => BATCH_RESTART_REGEX.test(resp.url()) && resp.request().method() === 'POST',
    );
    await page.getByRole('button', { name: 'Restart Experiment' }).click();
    await expect(dialog).toBeVisible();
    await dialog.getByRole('button', { name: 'Confirm' }).click();
    await restartPromise;
    expect(batchRestartRequests).toHaveLength(1);
    expect(batchRestartRequests[0].method).toBe('POST');
  });

  test('should send PATCH /experiments/:xid with updateMask and body when Edit Experiment is saved', async ({
    page,
  }) => {
    interface PatchExperimentBody {
      title?: string;
      notes?: string;
      tags?: string[];
      priority?: string;
    }

    const patchRequests = await mockMethodRoute<PatchExperimentBody>(page, {
      method: 'PATCH',
      urlPattern: EXPERIMENT_ENDPOINT_REGEX,
      payload: {
        ...MOCK_EXPERIMENT_DETAILS,
        title: 'Updated Experiment Title',
        notes: 'Updated notes content',
        tags: ['alpha', 'beta'],
        priority: 'NORMAL',
      },
    });

    await page.getByRole('button', { name: 'Edit Experiment' }).click();
    await page.locator(EDIT_FORM_SELECTOR).waitFor({ state: 'visible' });
    await page.locator(EDIT_NAME_INPUT_SELECTOR).waitFor({ state: 'visible' });

    await page.locator(EDIT_NAME_INPUT_SELECTOR).fill('Updated Experiment Title');
    await page
      .locator(EDIT_FORM_SELECTOR)
      .getByRole('radio', { name: 'Medium', exact: true })
      .click();
    await page.locator(EDIT_TAGS_INPUT_SELECTOR).fill('alpha, beta');
    await page.locator(EDIT_NOTES_TEXTAREA_SELECTOR).fill('Updated notes content');

    const patchResponsePromise = page.waitForResponse(
      (resp) => EXPERIMENT_ENDPOINT_REGEX.test(resp.url()) && resp.request().method() === 'PATCH',
    );
    await page.locator(EDIT_SAVE_BUTTON_SELECTOR).click();
    await patchResponsePromise;

    expect(patchRequests).toHaveLength(1);
    expect(patchRequests[0].method).toBe('PATCH');
    expect(patchRequests[0].searchParams['updateMask']).toBe('title,notes,tags,priority');
    expect(patchRequests[0].body).toMatchObject({
      title: 'Updated Experiment Title',
      notes: 'Updated notes content',
      tags: ['alpha', 'beta'],
      priority: 'NORMAL',
    });
  });

  test('should support sorting, filtering, and pagination on Work Units table', async ({
    page,
  }) => {
    const workUnitRequests = await mockMethodRoute(page, {
      method: 'GET',
      urlPattern: WORK_UNITS_ENDPOINT_REGEX,
      payload: {
        ...MOCK_EXPERIMENT_WORK_UNITS,
        nextPageToken: 'wu_page_2',
      },
    });

    const table = page.locator(WORK_UNITS_TABLE_SELECTOR);
    await expect(table).toBeVisible();

    // 1. Sort by Work Unit ID
    const sortResponsePromise = page.waitForResponse(
      (resp) => WORK_UNITS_ENDPOINT_REGEX.test(resp.url()) && resp.url().includes('orderBy='),
    );
    await page.locator(WORK_UNITS_SORT_ID_SELECTOR).click();
    await sortResponsePromise;
    expect(workUnitRequests.at(-1)?.searchParams['orderBy']).toContain('work_unit_id');

    // 2. Filter by status (Running)
    await page.locator(WORK_UNITS_FILTER_BTN_SELECTOR).click();
    await page.getByRole('checkbox', { name: 'Running' }).click();
    const filterResponsePromise = page.waitForResponse(
      (resp) => WORK_UNITS_ENDPOINT_REGEX.test(resp.url()) && resp.url().includes('filter='),
    );
    await page.locator(CDK_OVERLAY_BACKDROP_SELECTOR).click();
    await filterResponsePromise;
    expect(workUnitRequests.at(-1)?.searchParams['filter']).toContain('RUNNING');

    // 3. Pagination (next page)
    const paginator = page.locator(WORK_UNITS_PAGINATOR_SELECTOR);
    const nextButton = paginator.locator('button').last();
    await expect(nextButton).toBeEnabled();
    const pageResponsePromise = page.waitForResponse(
      (resp) =>
        WORK_UNITS_ENDPOINT_REGEX.test(resp.url()) && resp.url().includes('pageToken=wu_page_2'),
    );
    await nextButton.click();
    await pageResponsePromise;
    expect(workUnitRequests.at(-1)?.searchParams['pageToken']).toBe('wu_page_2');
    await expect(paginator).toContainText('Page 2');
  });
});

test.describe('Study Experiment Details Page - Screenshot Tests', () => {
  test('should match baseline screenshot for STUDY experiment with Best Observed Trial scorecard', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1600, height: 1200 });
    await setupMockRoutes(page);
    await mockMethodRoute(page, {
      method: 'GET',
      urlPattern: STUDY_EXPERIMENT_REGEX,
      payload: {
        ...MOCK_EXPERIMENT_DETAILS,
        name: 'experiments/20481024',
        title: 'HPO Learning Rate & Optimizer Sweep',
        creator: 'researcher@example.com',
        experimentType: 'STUDY',
        status: {
          activeState: 'ACTIVE',
          launchState: 'LAUNCHING',
          childStateCounts: [
            { state: 'COMPLETED', count: '6' },
            { state: 'RUNNING', count: '2' },
          ],
        },
        studyConfig: {
          algorithm: 'QUASI_RANDOM_SEARCH',
          maxTrialBudget: 20,
          maxParallelTrials: 4,
          metrics: [{ metricId: 'val_loss', goal: 'MINIMIZE' }],
          parameters: [
            {
              parameterId: 'lr',
              doubleValueSpec: { minValue: 0.0001, maxValue: 0.1 },
              scaleType: 'UNIT_LOG_SCALE',
            },
            { parameterId: 'optimizer', categoricalValueSpec: { values: ['adam', 'sgd'] } },
          ],
        },
      },
    });
    const parallelCoordinatesData = {
      axes: [
        { parameterId: 'lr', scaleType: 'LOG', doubleRange: { minValue: 0.0001, maxValue: 0.1 } },
        {
          parameterId: 'optimizer',
          scaleType: 'SCALE_TYPE_UNSPECIFIED',
          categoricalValues: { values: ['adam', 'sgd'] },
        },
      ],
      objective: { metricId: 'val_loss', goal: 'MINIMIZE', minValue: 0.12, maxValue: 0.45 },
      trajectories: [
        {
          wid: '101',
          trialId: 'trial-1',
          state: 'COMPLETED',
          objectiveValue: 0.12,
          numericValues: { lr: 0.001 },
          categoricalValues: { optimizer: 'adam' },
        },
        {
          wid: '102',
          trialId: 'trial-2',
          state: 'COMPLETED',
          objectiveValue: 0.34,
          numericValues: { lr: 0.01 },
          categoricalValues: { optimizer: 'sgd' },
        },
      ],
    };
    await mockMethodRoute(page, {
      method: 'GET',
      urlPattern: STUDY_CHART_DATA_REGEX,
      payload: { plotsData: [{ type: 'PARALLEL_COORDINATES', parallelCoordinatesData }] },
    });

    await page.goto('/experiments/20481024');
    await page.locator(STUDY_BEST_TRIAL_OBJECTIVE_SELECTOR).waitFor({ state: 'visible' });
    await page.locator(STUDY_TRAJECTORY_ROW_SELECTOR).first().waitFor({ state: 'visible' });
    await setupScreenshotEnvironment(page);

    await expect(page.locator(STUDY_BEST_TRIAL_OBJECTIVE_SELECTOR)).toHaveText('0.12');
    await expect(page.locator(EXPERIMENT_PAGE_SELECTOR)).toHaveScreenshot(
      'study-experiment-details-page.png',
    );
  });
});
