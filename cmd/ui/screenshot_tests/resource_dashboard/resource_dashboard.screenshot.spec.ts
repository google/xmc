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

import { expect, type Page, test } from '@playwright/test';

import { MOCK_QUEUE_JOBS_RESPONSE } from '../mock_platform_fixtures';
import {
  type CapturedRequest,
  setupMockRoutes,
  setupScreenshotEnvironment,
  waitForScreenshotFonts,
} from '../test_utils';

const DASHBOARD_SELECTOR = 'xmc-resource-dashboard';
const QUEUE_CARD_SELECTOR = 'xmc-rod-queue-card';
const PREDICTABILITY_SECTION_SELECTOR = 'xmc-rod-queue-card .predictability-section';
const PREDICTABILITY_GRID_SELECTOR = '.predictability-stats-grid';
const RESOURCE_TYPE_SELECT_SELECTOR = '[data-testid="resource-type-select"]';
const RESOURCE_TYPE_OPTION_SELECTOR = '[data-testid="resource-type-option"]';
const AMOUNT_INPUT_SELECTOR = 'input.query-amount-input';
const VELOCITY_PILL_SELECTOR = '[data-testid="velocity-pill"]';
const COPY_FLAG_BTN_SELECTOR = '.copy-flag-btn';
const EMPTY_STATE_SELECTOR = 'xmc-rod-queue-list .empty-state';
const FULL_WIDTH_TOGGLE_SELECTOR = '.full-width-toggle-btn';
const FULL_WIDTH_SPLIT_SELECTOR = '.rod-split-container.full-width';
const RESIZE_DIVIDER_SELECTOR = 'xmc-rod-resize-divider';
const AVAILABILITY_CONTENT_SELECTOR = '[data-testid="availability-content"]';
const JOBS_TABLE_SELECTOR = '[data-testid="jobs-table"]';
const JOBS_SORT_AUTHOR_SELECTOR = '[data-testid="jobs-table"] th[mat-sort-header="author"]';
const JOBS_PAGINATOR_SELECTOR = '[data-testid="jobs-paginator"]';
const JOBS_EMPTY_STATE_SELECTOR = '.jobs-empty-state';
const JOB_ROW_SELECTOR = '[data-testid="job-row"]';
const QUEUE_JOBS_ENDPOINT_REGEX = /\/clusterqueues\/[^/]+\/jobs(?:\?.*)?$/;

async function selectPrimaryResourceType(page: Page, resourceType: string) {
  await page.locator(RESOURCE_TYPE_SELECT_SELECTOR).first().click();
  await page
    .locator(RESOURCE_TYPE_OPTION_SELECTOR, { hasText: new RegExp(`^\\s*${resourceType}\\s*$`) })
    .click();
}

async function openResourceDashboard(page: Page) {
  const jobsPromise = page.waitForResponse(
    (resp) => resp.url().includes('/jobs') && resp.status() === 200,
  );
  const secondaryPromise = page.waitForResponse(
    (resp) => resp.url().includes('batchGetSecondaryData') && resp.status() === 200,
  );
  await page.goto('/resources');
  await page.waitForSelector(DASHBOARD_SELECTOR);
  await jobsPromise;
  await secondaryPromise;

  // Explicitly wait for predictability section to be rendered in DOM before screenshot
  await page.locator(PREDICTABILITY_SECTION_SELECTOR).first().waitFor({ state: 'visible' });
  await setupScreenshotEnvironment(page);
}

test.describe('Resource Dashboard (ROD) Container - Screenshot Tests', () => {
  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 2400, height: 1200 });
    await setupMockRoutes(page);
    await openResourceDashboard(page);
  });

  test('should match baseline screenshot for initial layout and cluster queues', async ({
    page,
  }) => {
    const dashboard = page.locator(DASHBOARD_SELECTOR);
    await expect(dashboard).toBeVisible();
    await expect(dashboard.getByLabel('Author', { exact: true })).toBeVisible();
    await expect(dashboard.getByLabel('Status', { exact: true })).toBeVisible();
    await expect(dashboard.getByRole('button', { name: 'Clear filters' })).toBeDisabled();
    await expect(dashboard).toHaveScreenshot('resource-dashboard-initial.png');
  });

  test('should match baseline screenshot after selecting a cluster queue', async ({ page }) => {
    const dashboard = page.locator(DASHBOARD_SELECTOR);

    const queueItem = dashboard.locator(QUEUE_CARD_SELECTOR, {
      hasText: 'cpu-cluster-queue',
    });

    const jobsResponsePromise = page.waitForResponse(
      (resp) => resp.url().includes('/jobs') && resp.status() === 200,
    );
    await queueItem.click();
    await jobsResponsePromise;

    await expect(dashboard).toHaveScreenshot('resource-dashboard-queue-selected.png');
  });

  test('should match baseline screenshot in full-width jobs mode', async ({ page }) => {
    await page.setViewportSize({ width: 2400, height: 1420 });
    // Ensure fixed container height for deterministic cross-environment visual bounding box capture
    await page.addStyleTag({
      content: `
        xmc-resource-dashboard {
          display: block !important;
          box-sizing: border-box !important;
          height: 1280px !important;
          min-height: 1280px !important;
          overflow: hidden !important;
        }
      `,
    });

    const dashboard = page.locator(DASHBOARD_SELECTOR);
    await dashboard.locator(FULL_WIDTH_TOGGLE_SELECTOR).click();
    await expect(dashboard.locator(FULL_WIDTH_SPLIT_SELECTOR)).toBeVisible();
    await expect(dashboard.locator(RESIZE_DIVIDER_SELECTOR)).toHaveCount(0);
    await expect(dashboard).toHaveScreenshot('resource-dashboard-full-width.png');
  });

  test('should render predictability stats grid when filtering by resource type and amount', async ({
    page,
  }) => {
    const dashboard = page.locator(DASHBOARD_SELECTOR);
    await selectPrimaryResourceType(page, 'nvidia.com/gpu');
    await dashboard.locator(AMOUNT_INPUT_SELECTOR).first().fill('8');

    await expect(dashboard.locator(QUEUE_CARD_SELECTOR)).toHaveCount(1);
    const statsGrid = dashboard.locator(PREDICTABILITY_GRID_SELECTOR);
    await expect(statsGrid).toBeVisible();
    await expect(statsGrid).toContainText('12.5 jobs/hr');
    await expect(statsGrid).toContainText('~100 nvidia.com/gpu/hr');
    await waitForScreenshotFonts(page);

    await expect(dashboard).toHaveScreenshot('resource-dashboard-smart-finder-filtered.png');
  });

  test('should update predictability metrics across 1h, 24h, and 7d velocity timeframe pills', async ({
    page,
  }) => {
    const dashboard = page.locator(DASHBOARD_SELECTOR);
    const pills = dashboard.locator(VELOCITY_PILL_SELECTOR);
    await expect(pills).toHaveText(['1h', '24h', '7d']);

    await selectPrimaryResourceType(page, 'nvidia.com/gpu');
    const statsGrid = dashboard.locator(PREDICTABILITY_GRID_SELECTOR);
    await expect(statsGrid).toContainText('12.5 jobs/hr');

    const dayResponsePromise = page.waitForResponse(
      (resp) => resp.url().includes('batchGetSecondaryData') && resp.status() === 200,
    );
    await pills.filter({ hasText: '24h' }).click();
    await dayResponsePromise;
    await expect(pills.filter({ hasText: '24h' })).toHaveAttribute('aria-pressed', 'true');
    await expect(statsGrid).toContainText('8.4 jobs/hr');
    await expect(statsGrid).toContainText('~67.2 nvidia.com/gpu/hr');

    const weekResponsePromise = page.waitForResponse(
      (resp) => resp.url().includes('batchGetSecondaryData') && resp.status() === 200,
    );
    await pills.filter({ hasText: '7d' }).click();
    await weekResponsePromise;
    await expect(pills.filter({ hasText: '7d' })).toHaveAttribute('aria-pressed', 'true');
    await expect(statsGrid).toContainText('6.1 jobs/hr');
    await expect(statsGrid).toContainText('~48.8 nvidia.com/gpu/hr');

    await page.mouse.move(0, 0);
    await waitForScreenshotFonts(page);
    await expect(dashboard).toHaveScreenshot('resource-dashboard-velocity-7d.png');
  });

  test('should render empty state when requested resource amount exceeds free queue capacity', async ({
    page,
  }) => {
    const dashboard = page.locator(DASHBOARD_SELECTOR);
    await selectPrimaryResourceType(page, 'nvidia.com/gpu');
    await dashboard.locator(AMOUNT_INPUT_SELECTOR).first().fill('999');

    const emptyState = dashboard.locator(EMPTY_STATE_SELECTOR);
    await expect(emptyState).toBeVisible();
    await expect(emptyState).toHaveText('No matching cluster queues found.');
    await waitForScreenshotFonts(page);

    await expect(dashboard).toHaveScreenshot('resource-dashboard-empty-state.png');
  });
});

test.describe('Resource Dashboard Copy Flag - Screenshot Tests', () => {
  test('should transition copy flag button from Copy flag to Copied on click', async ({ page }) => {
    // Suppress the 2000ms reset timer before Zone.js boots without pausing requestAnimationFrame
    await page.addInitScript(() => {
      const originalSetTimeout = window.setTimeout.bind(window);
      window.setTimeout = ((handler: TimerHandler, timeout?: number, ...args: unknown[]) => {
        if (typeof timeout === 'number' && timeout >= 2000) {
          return 0;
        }
        return originalSetTimeout(handler, timeout, ...args);
      }) as typeof window.setTimeout;
    });

    await page.setViewportSize({ width: 2400, height: 1200 });
    await setupMockRoutes(page);
    await openResourceDashboard(page);

    const dashboard = page.locator(DASHBOARD_SELECTOR);
    const firstCopyBtn = dashboard.locator(COPY_FLAG_BTN_SELECTOR).first();
    await expect(firstCopyBtn).toContainText('Copy flag');

    const submitQueuePromise = page.waitForResponse(
      (resp) =>
        /\/clusterqueues\/[^/]+\/submitqueue(?:\?.*)?$/.test(resp.url()) && resp.status() === 200,
    );
    await firstCopyBtn.click();
    await submitQueuePromise;
    await page.mouse.move(0, 0);

    await expect(firstCopyBtn).toContainText('Copied');
    await waitForScreenshotFonts(page);
    await expect(dashboard).toHaveScreenshot('resource-dashboard-copy-flag-copied.png');
    await expect(firstCopyBtn).toContainText('Copied');
  });
});

test.describe('Resource Availability Tab - Screenshot Tests', () => {
  test.use({ timezoneId: 'UTC' });

  test('should match baseline screenshot for resource availability inventory', async ({ page }) => {
    await page.clock.setFixedTime('2026-03-01T12:00:00Z');
    await page.setViewportSize({ width: 1680, height: 960 });
    await setupMockRoutes(page);
    await page.route(/\/clusterqueues(?:\?.*)?$/, async (route) => {
      if (route.request().resourceType() === 'document') {
        await route.fallback();
        return;
      }
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          queues: [
            {
              queueName: 'gpu-cluster-queue',
              queueCapacity: [
                {
                  resourceType: 'nvidia.com/gpu: nvidia-h100',
                  totalCapacity: 16,
                  freeCapacity: 0,
                  freeCapacityWithBorrowing: 8,
                },
                {
                  resourceType: 'nvidia.com/gpu: nvidia-l4',
                  totalCapacity: 16,
                  freeCapacity: 10,
                  freeCapacityWithBorrowing: 18,
                },
              ],
            },
            {
              queueName: 'shared-research-queue',
              queueCapacity: [
                {
                  resourceType: 'nvidia.com/gpu: nvidia-h100',
                  totalCapacity: 64,
                  freeCapacity: 32,
                  freeCapacityWithBorrowing: 48,
                },
                {
                  resourceType: 'nvidia.com/gpu: nvidia-a100-80gb',
                  totalCapacity: 64,
                  freeCapacity: 0,
                  freeCapacityWithBorrowing: 0,
                },
              ],
            },
            {
              queueName: 'tpu-training-queue',
              queueCapacity: [
                {
                  resourceType: 'google.com/tpu: tpu-v5p',
                  totalCapacity: 32,
                  freeCapacity: 18,
                  freeCapacityWithBorrowing: 10,
                },
              ],
            },
          ],
        }),
      });
    });

    await page.goto('/resources');
    await page.waitForSelector(DASHBOARD_SELECTOR);
    await page.getByRole('tab', { name: /Resource availability/i }).click();
    await page.locator(AVAILABILITY_CONTENT_SELECTOR).waitFor({ state: 'visible' });
    await setupScreenshotEnvironment(page);
    await page.addStyleTag({
      content: `
        xmc-resource-dashboard {
          display: block !important;
          box-sizing: border-box !important;
          height: 640px !important;
          min-height: 640px !important;
          overflow: hidden !important;
        }
      `,
    });

    const dashboard = page.locator(DASHBOARD_SELECTOR);
    await expect(dashboard).toHaveScreenshot('resource-dashboard-availability.png');
  });
});

test.describe('Queue Jobs Table Controls - Screenshot Tests', () => {
  test('should support sorting, pagination, and filtering including empty state on Queue Jobs table', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 2400, height: 1200 });
    await setupMockRoutes(page);

    const jobRequests: CapturedRequest[] = [];
    await page.route(QUEUE_JOBS_ENDPOINT_REGEX, async (route) => {
      const request = route.request();
      if (request.resourceType() === 'document' || request.method() !== 'GET') {
        await route.fallback();
        return;
      }
      const parsedUrl = new URL(request.url());
      const searchParams: Record<string, string> = {};
      parsedUrl.searchParams.forEach((value, key) => {
        searchParams[key] = value;
      });
      jobRequests.push({
        method: request.method(),
        url: request.url(),
        searchParams,
        body: null,
      });

      const filterParam = searchParams['filter'] ?? '';
      const isEmptyFilter = filterParam.includes('nonexistent@google.com');
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(
          isEmptyFilter
            ? { jobs: [], totalQueueSize: 0, userAllocations: [] }
            : { ...MOCK_QUEUE_JOBS_RESPONSE, totalQueueSize: 25, nextPageToken: 'jobs_page_2' },
        ),
      });
    });

    await openResourceDashboard(page);
    const dashboard = page.locator(DASHBOARD_SELECTOR);
    await expect(dashboard.locator(JOBS_TABLE_SELECTOR)).toBeVisible();

    // 1. Sort by Author
    const sortPromise = page.waitForResponse(
      (resp) => QUEUE_JOBS_ENDPOINT_REGEX.test(resp.url()) && resp.url().includes('orderBy='),
    );
    await dashboard.locator(JOBS_SORT_AUTHOR_SELECTOR).click();
    await sortPromise;
    expect(jobRequests.at(-1)?.searchParams['orderBy']).toContain('author');

    // 2. Paginate to next page
    const paginator = dashboard.locator(JOBS_PAGINATOR_SELECTOR);
    await expect(paginator).toBeVisible();
    const nextPageBtn = paginator.getByRole('button', { name: 'Next page' });
    await expect(nextPageBtn).toBeEnabled();
    const pagePromise = page.waitForResponse(
      (resp) =>
        QUEUE_JOBS_ENDPOINT_REGEX.test(resp.url()) && resp.url().includes('pageToken=jobs_page_2'),
    );
    await nextPageBtn.click();
    await pagePromise;
    expect(jobRequests.at(-1)?.searchParams['pageToken']).toBe('jobs_page_2');

    // 3. Filter by Author with no matching jobs -> .jobs-empty-state
    const authorInput = dashboard.getByLabel('Author', { exact: true });
    await authorInput.fill('nonexistent@google.com');
    const emptyFilterPromise = page.waitForResponse(
      (resp) => QUEUE_JOBS_ENDPOINT_REGEX.test(resp.url()) && resp.url().includes('filter='),
    );
    await authorInput.press('Enter');
    await emptyFilterPromise;
    await expect(dashboard.locator(JOBS_EMPTY_STATE_SELECTOR)).toBeVisible();

    // 4. Clear filters restores rows
    const clearPromise = page.waitForResponse((resp) => QUEUE_JOBS_ENDPOINT_REGEX.test(resp.url()));
    await dashboard.getByRole('button', { name: 'Clear filters' }).click();
    await clearPromise;
    await expect(dashboard.locator(JOBS_EMPTY_STATE_SELECTOR)).toBeHidden();
    await expect(dashboard.locator(JOB_ROW_SELECTOR).first()).toBeVisible();
  });
});
