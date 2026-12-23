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

import { MOCK_EXPERIMENTS_LIST } from '../mock_experiment_fixtures';
import { mockMethodRoute, setupMockRoutes, setupScreenshotEnvironment } from '../test_utils';

const SEARCH_INPUT_SELECTOR = '[data-testid="search-input-field"]';
const XID_SORT_HEADER_SELECTOR = 'xmc-experiments-table th[mat-sort-header="xid"]';
const NEXT_PAGE_BTN_SELECTOR = '[data-test-id="next-page-button"]';
const PREV_PAGE_BTN_SELECTOR = '[data-test-id="previous-page-button"]';
const PAGINATOR_SELECTOR = 'xmc-experiments-list-page .paginator';
const EXPERIMENTS_ENDPOINT_REGEX = /\/experiments(?:\?.*)?$/;

test.describe('Experiments List Page - Screenshot Tests', () => {
  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 1600, height: 950 });
    await setupMockRoutes(page);

    const experimentsResponsePromise = page.waitForResponse(
      (resp) =>
        /\/experiments(?:\?.*)?$/.test(resp.url()) &&
        resp.request().resourceType() !== 'document' &&
        resp.status() === 200,
    );

    await page.goto('/experiments');
    await page.waitForSelector('xmc-experiments-list-page');
    await experimentsResponsePromise;

    // Ensure table rows and status badges are rendered
    await page.locator('xmc-experiments-table table tr.mat-mdc-row').first().waitFor({
      state: 'visible',
    });

    await setupScreenshotEnvironment(page);

    // Ensure fixed container height for deterministic cross-environment visual bounding box capture
    await page.addStyleTag({
      content: `
        xmc-experiments-list-page {
          display: flex !important;
          flex-direction: column !important;
          box-sizing: border-box !important;
          height: 900px !important;
          min-height: 900px !important;
          overflow: hidden !important;
        }
      `,
    });
  });

  test('should match baseline screenshot for the entire Experiments List page', async ({
    page,
  }) => {
    const listPage = page.locator('xmc-experiments-list-page');
    await expect(listPage).toBeVisible();

    const tableRows = page.locator('xmc-experiments-table table tr.mat-mdc-row:not(.detail-row)');
    await expect(tableRows).toHaveCount(4);

    await expect(listPage).toHaveScreenshot('experiments-list-page.png');
  });

  test('search syntax help has an opaque surface over experiment rows', async ({ page }) => {
    await page.getByRole('button', { name: 'Information on the search syntax' }).click();
    const menu = page.locator('.search-syntax-menu');
    await expect(menu).toBeVisible();
    await expect(menu).toContainText('Search Syntax');
    const background = await menu.evaluate((element) => getComputedStyle(element).backgroundColor);
    expect(background).toMatch(/^rgba?\(\d+,\s*\d+,\s*\d+(?:,\s*1)?\)$/);
  });

  test('should support sorting, filtering, and pagination on Experiments table', async ({
    page,
  }) => {
    const experimentsRequests = await mockMethodRoute(page, {
      method: 'GET',
      urlPattern: EXPERIMENTS_ENDPOINT_REGEX,
      payload: MOCK_EXPERIMENTS_LIST,
    });

    // 1. Sort by XID
    const sortPromise = page.waitForResponse(
      (resp) => EXPERIMENTS_ENDPOINT_REGEX.test(resp.url()) && resp.url().includes('orderBy='),
    );
    await page.locator(XID_SORT_HEADER_SELECTOR).click();
    await sortPromise;
    expect(experimentsRequests.at(-1)?.searchParams['orderBy']).toContain('xid');

    // 2. Filter via global search bar
    const searchInput = page.locator(SEARCH_INPUT_SELECTOR);
    await searchInput.fill('tag:gemini');
    const filterPromise = page.waitForResponse(
      (resp) => EXPERIMENTS_ENDPOINT_REGEX.test(resp.url()) && resp.url().includes('filter='),
    );
    await searchInput.press('Enter');
    await filterPromise;
    expect(experimentsRequests.at(-1)?.searchParams['filter']).toBe('tag:gemini');

    // 3. Pagination (next and previous page)
    const paginator = page.locator(PAGINATOR_SELECTOR);
    const nextButton = page.locator(NEXT_PAGE_BTN_SELECTOR);
    await expect(nextButton).toBeEnabled();
    const nextPagePromise = page.waitForResponse(
      (resp) =>
        EXPERIMENTS_ENDPOINT_REGEX.test(resp.url()) &&
        resp.url().includes('pageToken=page_token_2'),
    );
    await nextButton.click();
    await nextPagePromise;
    expect(experimentsRequests.at(-1)?.searchParams['pageToken']).toBe('page_token_2');
    await expect(paginator).toContainText('Page 2');

    const prevButton = page.locator(PREV_PAGE_BTN_SELECTOR);
    await expect(prevButton).toBeEnabled();
    const prevPagePromise = page.waitForResponse((resp) =>
      EXPERIMENTS_ENDPOINT_REGEX.test(resp.url()),
    );
    await prevButton.click();
    await prevPagePromise;
    await expect(paginator).toContainText('Page 1');
  });
});
