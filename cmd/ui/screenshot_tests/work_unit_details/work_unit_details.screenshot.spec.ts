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

import {
  mockMethodRoute,
  setupMockRoutes,
  setupScreenshotEnvironment,
  waitForScreenshotFonts,
} from '../test_utils';

const WORK_UNIT_PAGE_SELECTOR = 'xmc-work-unit-page';
const WORK_UNIT_HEADER_SELECTOR = 'xmc-work-unit-header';
const WORK_UNIT_TITLE_SELECTOR = '.work-unit-title-container h1';
const WORK_UNIT_JOB_ROW_SELECTOR = 'xmc-work-unit-jobs-table table tr.mat-mdc-row';
const ARTIFACTS_PIPELINE_SELECTOR = 'xmc-artifacts-list .pipeline-container';
const ARTIFACT_CARD_SELECTOR = 'xmc-artifacts-list xmc-artifact-card';
const STATUS_MESSAGES_LIST_SELECTOR = 'xmc-status-messages-list';
const STATUS_TIMELINE_ITEM_SELECTOR = 'xmc-status-messages-list .timeline-item';
const DIALOG_SELECTOR = 'mat-dialog-container';
const STOP_ENDPOINT_REGEX = /\/experiments\/10293841\/workUnits\/1:stop(?:\?.*)?$/;
const RESTART_ENDPOINT_REGEX = /\/experiments\/10293841\/workUnits\/1:restart(?:\?.*)?$/;

const FIXED_SCREENSHOT_TIME = new Date('2026-06-01T10:25:00Z');

test.describe('WorkUnit Details Page - Screenshot Tests', () => {
  test.beforeEach(async ({ page }) => {
    await page.clock.setFixedTime(FIXED_SCREENSHOT_TIME);
    await page.setViewportSize({ width: 1600, height: 1200 });
    await setupMockRoutes(page);

    const expResponsePromise = page.waitForResponse(
      (resp) =>
        /\/experiments\/10293841(?:\?.*)?$/.test(resp.url()) &&
        resp.request().resourceType() !== 'document' &&
        resp.status() === 200,
    );
    const workUnitResponsePromise = page.waitForResponse(
      (resp) =>
        /\/workUnits\/1(?:\?.*)?$/.test(resp.url()) &&
        resp.request().resourceType() !== 'document' &&
        resp.status() === 200,
    );

    await page.goto('/experiments/10293841/workUnits/1');
    await page.waitForSelector(WORK_UNIT_PAGE_SELECTOR);
    await expResponsePromise;
    await workUnitResponsePromise;

    // Wait for header and jobs table to render
    await page.locator(WORK_UNIT_HEADER_SELECTOR).waitFor({ state: 'visible' });
    await page.locator(WORK_UNIT_JOB_ROW_SELECTOR).first().waitFor({
      state: 'visible',
    });

    await setupScreenshotEnvironment(page);

    // Ensure fixed container height for deterministic cross-environment visual bounding box capture
    await page.addStyleTag({
      content: `
        xmc-work-unit-page {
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

  test('should match baseline screenshot for the WorkUnit Details page (Jobs tab)', async ({
    page,
  }) => {
    const wuPage = page.locator(WORK_UNIT_PAGE_SELECTOR);
    await expect(wuPage).toBeVisible();

    const title = page.locator(WORK_UNIT_TITLE_SELECTOR);
    await expect(title).toHaveText('Work Unit 1');

    const jobRows = page.locator(WORK_UNIT_JOB_ROW_SELECTOR);
    await expect(jobRows).toHaveCount(2);

    await expect(wuPage).toHaveScreenshot('work-unit-details-page.png');
  });

  test('should match baseline screenshot for the WorkUnit Artifacts tab', async ({ page }) => {
    const wuPage = page.locator(WORK_UNIT_PAGE_SELECTOR);
    await expect(wuPage).toBeVisible();

    // Switch to Artifacts tab
    const artifactsTab = page.getByRole('tab', { name: 'Artifacts' });
    await artifactsTab.click();

    await page.locator(ARTIFACTS_PIPELINE_SELECTOR).waitFor({ state: 'visible' });
    await page.locator(ARTIFACT_CARD_SELECTOR).first().waitFor({ state: 'visible' });

    await expect(wuPage).toHaveScreenshot('work-unit-details-artifacts-tab.png');
  });

  test('should match baseline screenshot for the WorkUnit Status History tab', async ({ page }) => {
    const wuPage = page.locator(WORK_UNIT_PAGE_SELECTOR);
    await expect(wuPage).toBeVisible();

    const statusHistoryTab = page.getByRole('tab', { name: 'Status History' });
    await statusHistoryTab.click();

    await page.locator(STATUS_MESSAGES_LIST_SELECTOR).waitFor({ state: 'visible' });
    const timelineItems = page.locator(STATUS_TIMELINE_ITEM_SELECTOR);
    await timelineItems.first().waitFor({ state: 'visible' });
    await expect(timelineItems).toHaveCount(3);
    await waitForScreenshotFonts(page);

    await expect(wuPage).toHaveScreenshot('work-unit-details-status-history-tab.png');
  });

  test('should send POST :stop when Stop is confirmed and nothing when cancelled', async ({
    page,
  }) => {
    const stopRequests = await mockMethodRoute(page, {
      method: 'POST',
      urlPattern: STOP_ENDPOINT_REGEX,
      payload: { name: 'operations/stop-wu-1' },
    });

    const header = page.locator(WORK_UNIT_HEADER_SELECTOR);
    await header.getByRole('button', { name: 'Stop' }).click();

    const dialog = page.locator(DIALOG_SELECTOR);
    await expect(dialog).toBeVisible();
    await dialog.getByRole('button', { name: 'Cancel' }).click();
    await expect(dialog).toBeHidden();
    expect(stopRequests).toHaveLength(0);

    const stopResponsePromise = page.waitForResponse(
      (resp) => STOP_ENDPOINT_REGEX.test(resp.url()) && resp.request().method() === 'POST',
    );
    await header.getByRole('button', { name: 'Stop' }).click();
    await expect(dialog).toBeVisible();
    await dialog.getByRole('button', { name: 'Confirm' }).click();
    await stopResponsePromise;

    expect(stopRequests).toHaveLength(1);
    expect(stopRequests[0].method).toBe('POST');
    expect(stopRequests[0].url).toMatch(STOP_ENDPOINT_REGEX);
  });

  test('should send POST :restart when Restart is confirmed and nothing when cancelled', async ({
    page,
  }) => {
    const restartRequests = await mockMethodRoute(page, {
      method: 'POST',
      urlPattern: RESTART_ENDPOINT_REGEX,
      payload: { name: 'operations/restart-wu-1' },
    });

    const header = page.locator(WORK_UNIT_HEADER_SELECTOR);
    await header.getByRole('button', { name: 'Restart' }).click();

    const dialog = page.locator(DIALOG_SELECTOR);
    await expect(dialog).toBeVisible();
    await dialog.getByRole('button', { name: 'Cancel' }).click();
    await expect(dialog).toBeHidden();
    expect(restartRequests).toHaveLength(0);

    const restartResponsePromise = page.waitForResponse(
      (resp) => RESTART_ENDPOINT_REGEX.test(resp.url()) && resp.request().method() === 'POST',
    );
    await header.getByRole('button', { name: 'Restart' }).click();
    await expect(dialog).toBeVisible();
    await dialog.getByRole('button', { name: 'Confirm' }).click();
    await restartResponsePromise;

    expect(restartRequests).toHaveLength(1);
    expect(restartRequests[0].method).toBe('POST');
    expect(restartRequests[0].url).toMatch(RESTART_ENDPOINT_REGEX);
  });
});
