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

import { Component } from '@angular/core';
import { NoopAnimationsModule } from '@angular/platform-browser/animations';
import { ActivatedRoute, provideRouter } from '@angular/router';
import { of } from 'rxjs';

import { ListClusterQueuesResponse, QueueOverview } from 'app/protos/rod';
import { AUTO_REFRESH_INTERVAL_MS } from 'app/service/constants';
import { FeatureFlagService } from 'app/service/feature_flag_service';
import { ResourceService } from 'app/service/resource_service';
import {
  bootstrap,
  cleanState,
  flush,
  getHarness,
  setupModule,
  setupObservableMatchers,
  useAutoTick,
} from 'app/testing/test';

import {
  JOBS_FULL_WIDTH_STORAGE_KEY,
  readJobsFullWidthPreference,
  writeJobsFullWidthPreference,
} from './jobs_layout_preference';
import { ResourceDashboard } from './resource_dashboard';
import { ResourceDashboardHarness } from './resource_dashboard_harness';

@Component({
  standalone: true,
  imports: [ResourceDashboard],
  template: `<xmc-resource-dashboard />`,
})
class TestHostComponent {}

describe('ResourceDashboard Container', () => {
  beforeAll(setupObservableMatchers);
  useAutoTick();

  const mockGpuQueue: QueueOverview = {
    queueName: 'gpu-cluster-queue',
    queueCapacity: [
      {
        resourceType: 'nvidia.com/gpu',
        totalCapacity: 64,
        freeCapacity: 56,
      },
    ],
  };

  const mockCpuQueue: QueueOverview = {
    queueName: 'cpu-cluster-queue',
    queueCapacity: [
      {
        resourceType: 'cpu',
        totalCapacity: 512,
        freeCapacity: 448,
      },
    ],
  };

  const state = cleanState(() => {
    window.localStorage.removeItem(JOBS_FULL_WIDTH_STORAGE_KEY);
    const resourceService = {
      getClusterQueues: vi.fn().mockName('ResourceService.getClusterQueues'),
      getQueueJobs: vi.fn().mockName('ResourceService.getQueueJobs'),
      getQueueSecondaryData: vi.fn().mockName('ResourceService.getQueueSecondaryData'),
    };
    resourceService.getClusterQueues.mockReturnValue(
      of({ queues: [mockGpuQueue, mockCpuQueue] } as ListClusterQueuesResponse),
    );
    resourceService.getQueueJobs.mockReturnValue(of({ jobs: [], totalQueueSize: 0 }));
    resourceService.getQueueSecondaryData.mockReturnValue(of({ queuePredictability: {} }));

    let rodResourceAvailabilityScreenEnabled = false;
    const featureFlagService = {
      get isRodResourceAvailabilityScreenEnabled(): boolean {
        return rodResourceAvailabilityScreenEnabled;
      },
    } as FeatureFlagService;

    setupModule({
      imports: [TestHostComponent, NoopAnimationsModule],
      providers: [
        provideRouter([]),
        { provide: FeatureFlagService, useValue: featureFlagService },
        { provide: ResourceService, useValue: resourceService },
        { provide: AUTO_REFRESH_INTERVAL_MS, useValue: 30000 },
        {
          provide: ActivatedRoute,
          useValue: {
            queryParams: of({ queue: 'gpu-cluster-queue' }),
            data: of({}),
          },
        },
      ],
    });
    return {
      resourceService,
      setRodResourceAvailabilityScreenEnabled: (enabled: boolean) => {
        rodResourceAvailabilityScreenEnabled = enabled;
      },
    };
  }, beforeEach);

  afterEach(() => {
    window.localStorage.removeItem(JOBS_FULL_WIDTH_STORAGE_KEY);
  });

  it('should render subnav tabs, smart resource finder, resolved cluster queues, and queue jobs table', async () => {
    bootstrap(TestHostComponent);
    await flush();

    const dashboard = await getHarness(ResourceDashboardHarness);
    const finderHarness = (await dashboard.getSmartResourceFinder())!;
    await finderHarness.setAmountValue('50');
    await flush();

    const queueListHarness = (await dashboard.getQueueList())!;
    expect(await queueListHarness.getQueueCardCount()).toBe(2);
    expect(await (await queueListHarness.getQueueCard(0)).getQueueName()).toBe('gpu-cluster-queue');

    expect(await finderHarness.getResourceTypeSelectCount()).toBe(1);
    expect(await dashboard.getQueueJobsTable()).not.toBeNull();
  });

  it('should populate picker dropdown with correct available resource types sorted alphabetically', async () => {
    bootstrap(TestHostComponent);
    await flush();

    const dashboard = await getHarness(ResourceDashboardHarness);
    const finderHarness = (await dashboard.getSmartResourceFinder())!;
    const options = await finderHarness.getResourceTypeOptions();
    expect(options).toEqual(['-', 'cpu', 'nvidia.com/gpu']);
  });

  it('should filter queue list by resource type selection in the picker', async () => {
    bootstrap(TestHostComponent);
    await flush();

    const dashboard = await getHarness(ResourceDashboardHarness);
    const queueListHarness = (await dashboard.getQueueList())!;
    const finderHarness = (await dashboard.getSmartResourceFinder())!;

    await finderHarness.setAmountValue('50');
    await flush();
    expect(await queueListHarness.getQueueCardCount()).toBe(2);

    await finderHarness.selectResourceType(0, 'cpu');
    await flush();

    expect(await queueListHarness.getQueueCardCount()).toBe(1);
    expect(await (await queueListHarness.getQueueCard(0)).getQueueName()).toBe('cpu-cluster-queue');
  });

  it('should filter queue list by amount requirement in the picker', async () => {
    bootstrap(TestHostComponent);
    await flush();

    const dashboard = await getHarness(ResourceDashboardHarness);
    const queueListHarness = (await dashboard.getQueueList())!;
    const finderHarness = (await dashboard.getSmartResourceFinder())!;

    await finderHarness.setAmountValue('50');
    await flush();
    expect(await queueListHarness.getQueueCardCount()).toBe(2);

    await finderHarness.setAmountValue('100');
    await flush();

    expect(await queueListHarness.getQueueCardCount()).toBe(1);
    expect(await (await queueListHarness.getQueueCard(0)).getQueueName()).toBe('cpu-cluster-queue');
  });

  it('should filter queue list by both resource type and amount requirements', async () => {
    bootstrap(TestHostComponent);
    await flush();

    const dashboard = await getHarness(ResourceDashboardHarness);
    const queueListHarness = (await dashboard.getQueueList())!;
    const finderHarness = (await dashboard.getSmartResourceFinder())!;

    await finderHarness.setAmountValue('32');
    await finderHarness.selectResourceType(0, 'nvidia.com/gpu');
    await flush();

    expect(await queueListHarness.getQueueCardCount()).toBe(1);
    expect(await (await queueListHarness.getQueueCard(0)).getQueueName()).toBe('gpu-cluster-queue');

    await finderHarness.setAmountValue('100');
    await flush();

    expect(await queueListHarness.getQueueCardCount()).toBe(0);
    expect(await queueListHarness.isEmpty()).toBe(true);
  });

  it('should hide Resource availability tab when rod_resource_availability_screen is disabled', async () => {
    bootstrap(TestHostComponent);
    await flush();

    const dashboard = await getHarness(ResourceDashboardHarness);
    const tabsHarness = await dashboard.getSubnavTabs();
    expect(await tabsHarness.getTabTexts()).toEqual(['Smart resource finder']);
    expect(await dashboard.getResourceAvailability()).toBeNull();
  });

  it('should switch tabs to Resource availability and render the resource availability view without queue list', async () => {
    state.setRodResourceAvailabilityScreenEnabled(true);
    bootstrap(TestHostComponent);
    await flush();

    const dashboard = await getHarness(ResourceDashboardHarness);
    const queueListHarness = (await dashboard.getQueueList())!;
    expect(await queueListHarness.getQueueCardCount()).toBe(2);

    const tabsHarness = await dashboard.getSubnavTabs();
    expect(await tabsHarness.isTabActive(0)).toBe(true);
    expect(await tabsHarness.isTabActive(1)).toBe(false);

    await tabsHarness.clickTab(1);
    await flush();

    expect(await tabsHarness.isTabActive(0)).toBe(false);
    expect(await tabsHarness.isTabActive(1)).toBe(true);
    expect(await dashboard.getQueueList()).toBeNull();
    expect(await dashboard.getQueueJobsTable()).toBeNull();
    const availability = await dashboard.getResourceAvailability();
    expect(availability).not.toBeNull();
    expect(await availability!.hasContent()).toBe(true);
    expect((await availability!.getTableRows()).length).toBe(1);

    await tabsHarness.clickTab(0);
    await flush();

    expect(await tabsHarness.isTabActive(0)).toBe(true);
    expect(await tabsHarness.isTabActive(1)).toBe(false);
    const restoredQueueList = (await dashboard.getQueueList())!;
    expect(await restoredQueueList.getQueueCardCount()).toBe(2);
    expect(await dashboard.getQueueJobsTable()).not.toBeNull();
  });

  it('should update the per-user allocation bar when the dominant resource changes in the picker', async () => {
    state.resourceService.getQueueJobs.mockReturnValue(
      of({
        jobs: [],
        totalQueueSize: 0,
        userAllocations: [
          {
            user: 'alice@example.com',
            resourceType: 'nvidia.com/gpu: nvidia-tesla-a100',
            runningUnits: 8,
          },
          { user: 'bob@example.com', resourceType: 'cpu', runningUnits: 4, pendingUnits: 2 },
        ],
      }),
    );
    bootstrap(TestHostComponent);
    await flush();

    const dashboard = await getHarness(ResourceDashboardHarness);
    const bar = (await (await dashboard.getQueueJobsTable())!.getUserAllocationBar())!;
    expect(await bar.getHintText()).toContain('Pick a resource in "I need"');

    const finderHarness = (await dashboard.getSmartResourceFinder())!;
    await finderHarness.setAmountValue('1');
    await finderHarness.selectResourceType(0, 'nvidia.com/gpu');
    await flush();
    expect(await bar.getChipTexts()).toEqual(['alice@example.com 8 running GPUs']);

    await finderHarness.selectResourceType(0, 'cpu');
    await flush();
    expect(await bar.getChipTexts()).toEqual(['bob@example.com 4 running + 2 pending cores']);
  });

  it('should select queue when a queue card is clicked', async () => {
    bootstrap(TestHostComponent);
    await flush();

    const dashboard = await getHarness(ResourceDashboardHarness);
    const queueListHarness = (await dashboard.getQueueList())!;
    const card1 = await queueListHarness.getQueueCard(1);

    expect(await card1.isSelected()).toBe(false);
    await card1.click();
    await flush();

    expect(await card1.isSelected()).toBe(true);
  });

  it('should synthesize generic parent in dropdown and match specific compound queue when selected', async () => {
    const mockA100Queue: QueueOverview = {
      queueName: 'a100-gpu-queue',
      queueCapacity: [
        {
          resourceType: 'nvidia.com/gpu: nvidia-tesla-a100',
          totalCapacity: 64,
          freeCapacity: 56,
        },
      ],
    };
    state.resourceService.getClusterQueues.mockReturnValue(
      of({ queues: [mockA100Queue, mockCpuQueue] } as ListClusterQueuesResponse),
    );

    bootstrap(TestHostComponent);
    await flush();

    const dashboard = await getHarness(ResourceDashboardHarness);
    const finderHarness = (await dashboard.getSmartResourceFinder())!;
    const options = await finderHarness.getResourceTypeOptions();
    expect(options).toEqual(['-', 'cpu', 'nvidia.com/gpu', 'nvidia.com/gpu: nvidia-tesla-a100']);

    await finderHarness.setAmountValue('32');
    await finderHarness.selectResourceType(0, 'nvidia.com/gpu');
    await flush();

    const queueListHarness = (await dashboard.getQueueList())!;
    expect(await queueListHarness.getQueueCardCount()).toBe(1);
    expect(await (await queueListHarness.getQueueCard(0)).getQueueName()).toBe('a100-gpu-queue');
  });

  it('should bind the resize divider split ratio to both pane widths', async () => {
    bootstrap(TestHostComponent);
    await flush();

    const dashboard = await getHarness(ResourceDashboardHarness);
    expect(await dashboard.getLeftPaneStyle()).toContain('50%');
    expect(await dashboard.getRightPaneStyle()).toContain('50%');

    const { left } = (await dashboard.getSplitContainerDimensions())!;
    const divider = (await dashboard.getResizeDivider())!;
    await divider.startDrag();
    // Dragging to the container edges clamps the split, which keeps the assertion layout-independent.
    await divider.moveDragTo(left);
    await divider.endDrag();
    expect(await dashboard.getLeftPaneStyle()).toContain('20%');
    expect(await dashboard.getRightPaneStyle()).toContain('80%');

    await divider.doubleClick();
    expect(await dashboard.getLeftPaneStyle()).toContain('50%');
    expect(await dashboard.getRightPaneStyle()).toContain('50%');
  });

  it('should toggle full-width mode via projected header action, stack panes vertically at 100% width, and persist preference to localStorage', async () => {
    bootstrap(TestHostComponent);
    await flush();

    const dashboard = await getHarness(ResourceDashboardHarness);
    expect(await dashboard.isSplitContainerFullWidth()).toBe(false);
    expect(readJobsFullWidthPreference()).toBe(false);

    const { left } = (await dashboard.getSplitContainerDimensions())!;
    const divider = (await dashboard.getResizeDivider())!;
    await divider.startDrag();
    await divider.moveDragTo(left);
    await divider.endDrag();
    expect(await dashboard.getLeftPaneStyle()).toContain('20%');
    expect(await dashboard.getRightPaneStyle()).toContain('80%');

    const jobsTable = (await dashboard.getQueueJobsTable())!;
    expect(await jobsTable.getHeaderActionTexts()).toEqual(['fullscreen View in full width']);

    const toggleBtn = (await dashboard.getFullWidthToggleBtn())!;
    expect(toggleBtn).not.toBeNull();
    expect(await toggleBtn.getText()).toContain('View in full width');
    expect(await dashboard.getFullWidthToggleIconName()).toBe('fullscreen');
    expect(await dashboard.isFullWidthToggleActive()).toBe(false);

    await toggleBtn.click();
    await flush();

    expect(await dashboard.isSplitContainerFullWidth()).toBe(true);
    expect(readJobsFullWidthPreference()).toBe(true);
    expect(await toggleBtn.getText()).toContain('Exit full width');
    expect(await dashboard.getFullWidthToggleIconName()).toBe('fullscreen_exit');
    expect(await dashboard.isFullWidthToggleActive()).toBe(true);
    expect(await dashboard.getQueueList()).not.toBeNull();
    expect(await dashboard.getQueueJobsTable()).not.toBeNull();

    expect(await dashboard.getResizeDivider()).toBeNull();
    expect(await dashboard.getLeftPaneStyle()).not.toContain('%');
    expect(await dashboard.getRightPaneStyle()).not.toContain('%');

    const fullWidthDims = await dashboard.getSplitLayoutDimensions();
    expect(fullWidthDims.container).not.toBeNull();
    expect(fullWidthDims.mainContent).not.toBeNull();
    expect(fullWidthDims.jobsPane).not.toBeNull();
    expect(fullWidthDims.mainContent!.width).toBeCloseTo(fullWidthDims.container!.width, 0);
    expect(fullWidthDims.jobsPane!.width).toBeCloseTo(fullWidthDims.container!.width, 0);
    expect(fullWidthDims.mainContent!.top).toBeGreaterThanOrEqual(
      fullWidthDims.jobsPane!.top + fullWidthDims.jobsPane!.height,
    );

    await toggleBtn.click();
    await flush();

    expect(await dashboard.isSplitContainerFullWidth()).toBe(false);
    expect(readJobsFullWidthPreference()).toBe(false);
    expect(await toggleBtn.getText()).toContain('View in full width');
    expect(await dashboard.getFullWidthToggleIconName()).toBe('fullscreen');
    expect(await dashboard.isFullWidthToggleActive()).toBe(false);
    expect(await dashboard.getResizeDivider()).not.toBeNull();
    expect(await dashboard.getLeftPaneStyle()).toContain('20%');
    expect(await dashboard.getRightPaneStyle()).toContain('80%');
  });

  it('should initialize in full-width mode when xmc-jobs-full-width=true is persisted in localStorage', async () => {
    writeJobsFullWidthPreference(true);

    bootstrap(TestHostComponent);
    await flush();

    const dashboard = await getHarness(ResourceDashboardHarness);
    expect(await dashboard.isSplitContainerFullWidth()).toBe(true);

    const toggleBtn = (await dashboard.getFullWidthToggleBtn())!;
    expect(await toggleBtn.getText()).toContain('Exit full width');
    expect(await dashboard.getFullWidthToggleIconName()).toBe('fullscreen_exit');
    expect(await dashboard.isFullWidthToggleActive()).toBe(true);
  });

  it('should preserve full-width mode across Smart Resource Finder searches and tab switches', async () => {
    state.setRodResourceAvailabilityScreenEnabled(true);
    bootstrap(TestHostComponent);
    await flush();

    const dashboard = await getHarness(ResourceDashboardHarness);
    const toggleBtn = (await dashboard.getFullWidthToggleBtn())!;

    await toggleBtn.click();
    await flush();
    expect(await dashboard.isSplitContainerFullWidth()).toBe(true);

    const finderHarness = (await dashboard.getSmartResourceFinder())!;
    await finderHarness.setAmountValue('100');
    await flush();
    expect(await dashboard.isSplitContainerFullWidth()).toBe(true);
    expect(readJobsFullWidthPreference()).toBe(true);

    const tabsHarness = await dashboard.getSubnavTabs();
    await tabsHarness.clickTab(1);
    await flush();
    await tabsHarness.clickTab(0);
    await flush();

    expect(await dashboard.isSplitContainerFullWidth()).toBe(true);
    expect(readJobsFullWidthPreference()).toBe(true);
  });

  it('should pre-select accelerator, show user allocations, and keep saturated queue visible from Resource Availability', async () => {
    const saturatedH100Queue: QueueOverview = {
      queueName: 'h100-training-queue',
      queueCapacity: [
        {
          resourceType: 'nvidia.com/gpu: nvidia-h100',
          totalCapacity: 32,
          freeCapacity: 0,
          freeCapacityWithBorrowing: 0,
        },
      ],
    };
    state.resourceService.getClusterQueues.mockReturnValue(
      of({ queues: [mockGpuQueue, mockCpuQueue, saturatedH100Queue] } as ListClusterQueuesResponse),
    );
    state.resourceService.getQueueJobs.mockReturnValue(
      of({
        jobs: [],
        totalQueueSize: 0,
        userAllocations: [
          {
            user: 'alice@example.com',
            resourceType: 'nvidia.com/gpu: nvidia-h100',
            runningUnits: 32,
          },
        ],
      }),
    );
    state.setRodResourceAvailabilityScreenEnabled(true);
    bootstrap(TestHostComponent);
    await flush();

    const dashboard = await getHarness(ResourceDashboardHarness);
    // Apply a Smart Resource Finder filter that hides h100-training-queue.
    const finderHarness = (await dashboard.getSmartResourceFinder())!;
    await finderHarness.setAmountValue('100');
    await finderHarness.selectResourceType(0, 'cpu');
    await flush();
    expect(await (await dashboard.getQueueList())!.getQueueCardCount()).toBe(1);

    const tabsHarness = await dashboard.getSubnavTabs();
    await tabsHarness.clickTab(1);
    await flush();

    const availability = (await dashboard.getResourceAvailability())!;
    const rows = await availability.getTableRows();
    // Row 0 is nvidia.com/gpu (gpu-cluster-queue), Row 1 is nvidia.com/gpu: nvidia-h100 (h100-training-queue).
    await rows[1].clickViewJobs();
    await flush();

    expect(await tabsHarness.isTabActive(0)).toBe(true);
    const restoredFinder = (await dashboard.getSmartResourceFinder())!;
    expect(await restoredFinder.getResourceTypeSelectValue(0)).toBe('nvidia.com/gpu: nvidia-h100');

    // Saturated queue remains visible and selected despite default amount=1.
    const restoredQueueList = (await dashboard.getQueueList())!;
    expect(await restoredQueueList.getQueueCardCount()).toBe(1);
    const targetCard = await restoredQueueList.getQueueCard(0);
    expect(await targetCard.getQueueName()).toBe('h100-training-queue');
    expect(await targetCard.isSelected()).toBe(true);

    // User allocation bar immediately shows users for the clicked accelerator.
    const bar = (await (await dashboard.getQueueJobsTable())!.getUserAllocationBar())!;
    expect(await bar.getChipTexts()).toEqual(['alice@example.com 32 running GPUs']);

    // Clicking the already-active tab is a no-op and keeps the saturated queue pinned.
    await tabsHarness.clickTab(0);
    await flush();
    expect(await restoredQueueList.getQueueCardCount()).toBe(1);

    // Editing the finder unpins the saturated queue so normal amount filtering resumes.
    await restoredFinder.setAmountValue('2');
    await flush();
    expect(await restoredQueueList.getQueueCardCount()).toBe(0);

    // Switching tabs manually clears the pre-selected accelerator.
    await tabsHarness.clickTab(1);
    await flush();
    await tabsHarness.clickTab(0);
    await flush();
    expect(await (await dashboard.getSmartResourceFinder())!.getResourceTypeSelectValue(0)).toBe(
      '',
    );
  });
});
