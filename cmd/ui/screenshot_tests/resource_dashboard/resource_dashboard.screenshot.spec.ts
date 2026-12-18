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

import { setupMockRoutes, setupScreenshotEnvironment } from '../test_utils';

test.describe('Resource Dashboard (ROD) Container - Screenshot Tests', () => {
  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 2400, height: 1200 });
    await setupMockRoutes(page);

    const jobsPromise = page.waitForResponse(
      (resp) => resp.url().includes('/jobs') && resp.status() === 200,
    );
    const secondaryPromise = page.waitForResponse(
      (resp) => resp.url().includes('batchGetSecondaryData') && resp.status() === 200,
    );
    await page.goto('/resources');
    await page.waitForSelector('xmc-resource-dashboard');
    await jobsPromise;
    await secondaryPromise;

    // Explicitly wait for predictability section to be rendered in DOM before screenshot
    await page
      .locator('xmc-rod-queue-card .predictability-section')
      .first()
      .waitFor({ state: 'visible' });
    await setupScreenshotEnvironment(page);
  });

  test('should match baseline screenshot for initial layout and cluster queues', async ({
    page,
  }) => {
    const dashboard = page.locator('xmc-resource-dashboard');
    await expect(dashboard).toBeVisible();
    await expect(dashboard.getByLabel('Author', { exact: true })).toBeVisible();
    await expect(dashboard.getByLabel('Status', { exact: true })).toBeVisible();
    await expect(dashboard.getByRole('button', { name: 'Clear filters' })).toBeDisabled();
    await expect(dashboard).toHaveScreenshot('resource-dashboard-initial.png');
  });

  test('should match baseline screenshot after selecting a cluster queue', async ({ page }) => {
    const dashboard = page.locator('xmc-resource-dashboard');

    const queueItem = dashboard.locator('xmc-rod-queue-card', {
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

    const dashboard = page.locator('xmc-resource-dashboard');
    await dashboard.locator('.full-width-toggle-btn').click();
    await expect(dashboard.locator('.rod-split-container.full-width')).toBeVisible();
    await expect(dashboard.locator('xmc-rod-resize-divider')).toHaveCount(0);
    await expect(dashboard).toHaveScreenshot('resource-dashboard-full-width.png');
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
    await page.waitForSelector('xmc-resource-dashboard');
    await page.getByRole('tab', { name: /Resource availability/i }).click();
    await page.locator('[data-testid="availability-content"]').waitFor({ state: 'visible' });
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

    const dashboard = page.locator('xmc-resource-dashboard');
    await expect(dashboard).toHaveScreenshot('resource-dashboard-availability.png');
  });
});
