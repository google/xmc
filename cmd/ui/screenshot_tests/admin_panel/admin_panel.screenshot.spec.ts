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

import { MOCK_HEALTHY_STATUS, MOCK_MULTI_GROUP_CONFIGS } from '../mock_platform_fixtures';
import { setupMockRoutes, setupScreenshotEnvironment, waitForScreenshotFonts } from '../test_utils';

const ADMIN_PANEL_SELECTOR = 'xmc-admin-panel';
const ADMIN_PAGE_TITLE_SELECTOR = '[data-testid="admin-page-title"]';
const ADMIN_FOOTER_SELECTOR = '.admin-panel-footer';
const CONFIG_ROW_SELECTOR = 'xmc-config-entries-card .config-row';
const GROUP_HEADER_ROW_SELECTOR = 'xmc-config-entries-card .group-header-row';
const FILTER_INPUT_SELECTOR = 'xmc-config-entries-card input.filter-input';
const NO_RESULTS_CELL_SELECTOR = 'xmc-config-entries-card .no-results-cell';
const REFRESH_BUTTON_SELECTOR = '.refresh-button';
const OVERALL_HEALTH_BADGE_SELECTOR = '[data-testid="health-overall-badge"]';
const ERROR_BANNER_SELECTOR = 'xmc-error-banner';
const CONFIG_CARD_ERROR_BANNER_SELECTOR = 'xmc-config-entries-card xmc-error-banner';
const HEALTH_STATUS_FORCE_REFRESH_PATTERN = /\/health\/status\?(?:.*&)?force_refresh=true(?:&.*)?$/;

const FIXED_ADMIN_PANEL_STYLES = `
  xmc-admin-panel {
    display: block !important;
    box-sizing: border-box !important;
    height: 1300px !important;
    min-height: 1300px !important;
    overflow: hidden !important;
  }
`;

async function openAdminPanel(page: Page, heightPx = 1300) {
  await page.goto('/admin');
  await page.waitForSelector(ADMIN_PANEL_SELECTOR);
  await setupScreenshotEnvironment(page);
  await page.addStyleTag({
    content: FIXED_ADMIN_PANEL_STYLES.replace(/1300px/g, `${heightPx}px`),
  });
}

async function assertAdminPanelNotOverflowing(page: Page) {
  await expect(page.locator(ADMIN_PAGE_TITLE_SELECTOR)).toBeVisible();
  await expect(page.locator(ADMIN_FOOTER_SELECTOR)).toBeVisible();
  const isUnclipped = await page
    .locator(ADMIN_PANEL_SELECTOR)
    .evaluate((el) => el.scrollTop === 0 && el.scrollHeight <= el.clientHeight);
  expect(isUnclipped).toBe(true);
}

test.describe('Admin Panel Page - Screenshot Tests', () => {
  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 1600, height: 1350 });
    await setupMockRoutes(page);
    await openAdminPanel(page, 1300);
  });

  test('should match baseline screenshot for the entire Admin Panel page', async ({ page }) => {
    const adminPanel = page.locator(ADMIN_PANEL_SELECTOR);
    await expect(adminPanel).toBeVisible();

    const footer = page.locator(ADMIN_FOOTER_SELECTOR);
    await expect(footer).toContainText('Build Version: v1.5.1-build.42');

    // Wait for asynchronous config entries card and its table rows to render fully
    const configRow = page.locator(CONFIG_ROW_SELECTOR).first();
    await expect(configRow).toBeVisible();

    // Take screenshot of the entire admin panel page
    await expect(adminPanel).toHaveScreenshot('admin-panel-page.png');
  });
});

test.describe('Admin Panel Page - Interactive and Error States', () => {
  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 1600, height: 1640 });
    await setupMockRoutes(page);
  });

  test('should collapse and expand configuration groups via group header rows', async ({
    page,
  }) => {
    await page.route(/\/health\/configs(?:\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(MOCK_MULTI_GROUP_CONFIGS),
      });
    });

    await openAdminPanel(page, 1540);
    const adminPanel = page.locator(ADMIN_PANEL_SELECTOR);
    const groupHeaders = page.locator(GROUP_HEADER_ROW_SELECTOR);
    const configRows = page.locator(CONFIG_ROW_SELECTOR);

    await expect(groupHeaders).toHaveCount(2);
    await expect(configRows).toHaveCount(4);
    await assertAdminPanelNotOverflowing(page);

    // Collapse the first configuration group
    await groupHeaders.first().click();
    await expect(groupHeaders.first()).toHaveAttribute('aria-expanded', 'false');
    await expect(configRows).toHaveCount(2);
    await assertAdminPanelNotOverflowing(page);
    await waitForScreenshotFonts(page);
    await expect(adminPanel).toHaveScreenshot('admin-panel-config-group-collapsed.png');

    // Re-expand the first configuration group
    await groupHeaders.first().click();
    await expect(groupHeaders.first()).toHaveAttribute('aria-expanded', 'true');
    await expect(configRows).toHaveCount(4);
    await assertAdminPanelNotOverflowing(page);
  });

  test('should filter configuration entries and render empty state when no entries match', async ({
    page,
  }) => {
    await page.route(/\/health\/configs(?:\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(MOCK_MULTI_GROUP_CONFIGS),
      });
    });

    await openAdminPanel(page, 1540);
    const adminPanel = page.locator(ADMIN_PANEL_SELECTOR);
    const filterInput = page.locator(FILTER_INPUT_SELECTOR);
    const configRows = page.locator(CONFIG_ROW_SELECTOR);

    await expect(configRows).toHaveCount(4);
    await filterInput.fill('Queue');
    await expect(configRows).toHaveCount(2);
    await assertAdminPanelNotOverflowing(page);
    await waitForScreenshotFonts(page);
    await expect(adminPanel).toHaveScreenshot('admin-panel-config-filtered.png');

    await filterInput.fill('nonexistent_config_key');
    await expect(configRows).toHaveCount(0);
    const noResultsCell = page.locator(NO_RESULTS_CELL_SELECTOR);
    await expect(noResultsCell).toBeVisible();
    await expect(noResultsCell).toHaveText('No entries match the filter');
    await assertAdminPanelNotOverflowing(page);
    await waitForScreenshotFonts(page);
    await expect(adminPanel).toHaveScreenshot('admin-panel-config-no-results.png');
  });

  test('should reload health status when clicking refresh button', async ({ page }) => {
    await page.route(HEALTH_STATUS_FORCE_REFRESH_PATTERN, async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(MOCK_HEALTHY_STATUS),
      });
    });

    await openAdminPanel(page, 1300);
    const adminPanel = page.locator(ADMIN_PANEL_SELECTOR);
    const overallBadge = page.locator(OVERALL_HEALTH_BADGE_SELECTOR);
    await expect(overallBadge).toContainText('DEGRADED');
    await expect(page.locator(CONFIG_ROW_SELECTOR).first()).toBeVisible();

    const refreshResponsePromise = page.waitForResponse(
      (resp) => HEALTH_STATUS_FORCE_REFRESH_PATTERN.test(resp.url()) && resp.status() === 200,
    );
    await page.locator(REFRESH_BUTTON_SELECTOR).click();
    await refreshResponsePromise;
    await page.mouse.move(0, 0);

    await expect(overallBadge).toContainText('HEALTHY');
    await waitForScreenshotFonts(page);
    await expect(adminPanel).toHaveScreenshot('admin-panel-refreshed-healthy.png');
  });

  test('should render top-level error banner when /health/status fails with 500', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1600, height: 600 });
    await page.route(/\/health\/status(?:\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 500,
        contentType: 'application/json',
        body: JSON.stringify({ message: 'Internal Server Error' }),
      });
    });

    await openAdminPanel(page, 360);
    const adminPanel = page.locator(ADMIN_PANEL_SELECTOR);
    const errorBanner = adminPanel.locator(ERROR_BANNER_SELECTOR);
    await expect(errorBanner).toBeVisible();
    await expect(errorBanner).toContainText('Failed to load admin panel. Please try again later.');
    await waitForScreenshotFonts(page);

    await expect(adminPanel).toHaveScreenshot('admin-panel-status-error.png');
  });

  test('should render config card error banner when /health/configs fails with 500', async ({
    page,
  }) => {
    await page.route(/\/health\/configs(?:\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 500,
        contentType: 'application/json',
        body: JSON.stringify({ message: 'Internal Server Error' }),
      });
    });

    await openAdminPanel(page, 1300);
    const adminPanel = page.locator(ADMIN_PANEL_SELECTOR);
    const configErrorBanner = page.locator(CONFIG_CARD_ERROR_BANNER_SELECTOR);
    await expect(configErrorBanner).toBeVisible();
    await expect(configErrorBanner).toContainText('Failed to load configuration entries.');
    await waitForScreenshotFonts(page);

    await expect(adminPanel).toHaveScreenshot('admin-panel-configs-error.png');
  });
});
