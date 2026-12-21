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

import { Component, signal } from '@angular/core';
import { NoopAnimationsModule } from '@angular/platform-browser/animations';
import { of, Subject, throwError } from 'rxjs';

import { ListClusterQueuesResponse, QueueOverview, QueueResourceCapacity } from 'app/protos/rod';
import { AUTO_REFRESH_INTERVAL_MS } from 'app/service/constants';
import { ResourceService } from 'app/service/resource_service';
import {
  bootstrap,
  cleanState,
  flush,
  getEls,
  getHarness,
  setupModule,
  useAutoTick,
} from 'app/testing/test';

import { AvailabilityQueueSelection, ResourceAvailabilityComponent } from './resource_availability';
import { ResourceAvailabilityHarness } from './resource_availability_harness';

const BASE_CAPACITY: QueueResourceCapacity = {
  resourceType: 'nvidia.com/gpu: nvidia-tesla-h100',
  totalCapacity: 16,
  freeCapacity: 8,
  freeCapacityWithBorrowing: 24,
};

function cap(
  resourceType: string,
  totalCapacity?: number,
  freeCapacity?: number,
  freeCapacityWithBorrowing?: number,
): QueueResourceCapacity {
  return { resourceType, totalCapacity, freeCapacity, freeCapacityWithBorrowing };
}

function createQueue(
  queueName = 'h100-queue',
  capacities: QueueResourceCapacity[] = [BASE_CAPACITY],
): QueueOverview {
  return {
    queueName,
    queueCapacity: capacities,
  };
}

async function getRowMatrix(harness: ResourceAvailabilityHarness): Promise<string[][]> {
  const rows = await harness.getTableRows();
  return Promise.all(rows.map((row) => row.getCellTexts()));
}

@Component({
  standalone: true,
  imports: [ResourceAvailabilityComponent],
  template: `
    @if (show()) {
      <xmc-rod-resource-availability (selectQueue)="selectedQueue.set($event)" />
    }
  `,
})
class TestHostComponent {
  readonly show = signal(true);
  readonly selectedQueue = signal<AvailabilityQueueSelection | null>(null);
}

describe('ResourceAvailabilityComponent', () => {
  useAutoTick();

  const state = cleanState(() => {
    const resourceService = {
      getClusterQueues: vi.fn().mockName('ResourceService.getClusterQueues'),
    };
    resourceService.getClusterQueues.mockReturnValue(of({ queues: [] }));

    setupModule({
      imports: [TestHostComponent, NoopAnimationsModule],
      providers: [
        { provide: ResourceService, useValue: resourceService },
        { provide: AUTO_REFRESH_INTERVAL_MS, useValue: 30000 },
      ],
    });

    return { resourceService };
  }, beforeEach);

  it('should show loading state while fetching cluster queues', async () => {
    const response$ = new Subject<ListClusterQueuesResponse>();
    state.resourceService.getClusterQueues.mockReturnValue(response$.asObservable());

    bootstrap(TestHostComponent);
    await flush();

    const harness = await getHarness(ResourceAvailabilityHarness);
    expect(await harness.isLoading()).toBe(true);
    expect(await harness.isRefreshDisabled()).toBe(true);

    response$.next({ queues: [] });
    response$.complete();
    await flush();

    expect(await harness.isLoading()).toBe(false);
    expect(await harness.isEmpty()).toBe(true);
  });

  it('should display empty state when no queues or only cpu/memory resources are returned', async () => {
    state.resourceService.getClusterQueues.mockReturnValue(
      of({
        queues: [
          createQueue('cpu-only-queue', [
            { resourceType: 'cpu', totalCapacity: 512, freeCapacity: 256 },
            { resourceType: 'memory', totalCapacity: 1024, freeCapacity: 512 },
            { resourceType: 'ephemeral-storage', totalCapacity: 2048, freeCapacity: 1024 },
            { resourceType: 'hugepages-2Mi', totalCapacity: 4096, freeCapacity: 4096 },
            { resourceType: '  ' },
          ]),
        ],
      }),
    );

    bootstrap(TestHostComponent);
    await flush();

    const harness = await getHarness(ResourceAvailabilityHarness);
    expect(await harness.isLoading()).toBe(false);
    expect(await harness.isEmpty()).toBe(true);
    expect(await harness.hasContent()).toBe(false);
  });

  it('should render per-accelerator summary cards and accelerator quota table filtered to accelerators and sorted by resourceType then queueName', async () => {
    state.resourceService.getClusterQueues.mockReturnValue(
      of({
        queues: [
          createQueue('zeta-h100-queue', [
            cap('cpu', 128, 64),
            cap(BASE_CAPACITY.resourceType!, 32, 8, 40),
          ]),
          createQueue('alpha-h100-queue', [cap(BASE_CAPACITY.resourceType!, 16, 10, 16)]),
          createQueue('a100-queue', [
            cap('nvidia.com/gpu: nvidia-tesla-a100', 8, 2, 12),
            cap('memory', 2048, 1024),
          ]),
        ],
      }),
    );

    bootstrap(TestHostComponent);
    await flush();

    const harness = await getHarness(ResourceAvailabilityHarness);
    expect(await harness.hasContent()).toBe(true);
    expect(await harness.isEmpty()).toBe(false);

    const cards = await harness.getAcceleratorCards();
    expect(cards.length).toBe(2);

    // Card 0: H100 (sorted available-first, then totalCapacity desc)
    expect(await cards[0].getTitle()).toBe('NVIDIA Tesla H100');
    expect(await cards[0].hasAvailableAccent()).toBe(true);
    expect(await cards[0].getQueuesText()).toBe('2 queues');
    expect(await cards[0].getAllocatedText()).toBe('30 Allocated');
    expect(await cards[0].getFreeText()).toBe('18 Free');
    expect(await cards[0].getTotalText()).toBe('/ 48 Nominal');

    // Card 1: A100
    expect(await cards[1].getTitle()).toBe('NVIDIA Tesla A100');
    expect(await cards[1].hasAvailableAccent()).toBe(true);
    expect(await cards[1].getQueuesText()).toBe('1 queue');
    expect(await cards[1].getAllocatedText()).toBe('6 Allocated');
    expect(await cards[1].getFreeText()).toBe('2 Free');
    expect(await cards[1].getTotalText()).toBe('/ 8 Nominal');

    expect(state.resourceService.getClusterQueues).toHaveBeenCalledWith(true);

    const rows = await harness.getTableRows();
    expect(rows.length).toBe(3);

    expect(await rows[0].getCellTexts()).toEqual([
      'NVIDIA Tesla A100nvidia.com/gpu: nvidia-tesla-a100',
      'a100-queue',
      '6 allocated',
      '2',
      '8',
      '12 GPUs(incl. 10 borrowable)',
      'View jobs & users →',
    ]);
    expect(await rows[1].getCellTexts()).toEqual([
      'NVIDIA Tesla H100nvidia.com/gpu: nvidia-tesla-h100',
      'alpha-h100-queue',
      '6 allocated',
      '10',
      '16',
      '16 GPUs(incl. 6 borrowable)',
      'View jobs & users →',
    ]);
    expect(await rows[2].getCellTexts()).toEqual([
      'NVIDIA Tesla H100nvidia.com/gpu: nvidia-tesla-h100',
      'zeta-h100-queue',
      '24 allocated',
      '8',
      '32',
      '40 GPUs(incl. 32 borrowable)',
      'View jobs & users →',
    ]);
  });

  it('should clamp negative allocated values to 0 and apply proto3 fallbacks for omitted fields', async () => {
    state.resourceService.getClusterQueues.mockReturnValue(
      of({
        queues: [
          {
            queueCapacity: [cap('nvidia-tesla-h100', 8, 12), cap('tpu-v5p')],
          },
        ],
      }),
    );

    bootstrap(TestHostComponent);
    await flush();

    const harness = await getHarness(ResourceAvailabilityHarness);
    const cards = await harness.getAcceleratorCards();
    expect(cards.length).toBe(2);

    expect(await cards[0].getTitle()).toBe('Nvidia Tesla H100');
    expect(await cards[0].getQueuesText()).toBe('1 queue');
    expect(await cards[0].getAllocatedText()).toBe('0 Allocated');
    expect(await cards[0].getFreeText()).toBe('12 Free');
    expect(await cards[0].getTotalText()).toBe('/ 8 Nominal');

    expect(await cards[1].getTitle()).toBe('TPU v5p');
    expect(await cards[1].getQueuesText()).toBe('1 queue');
    expect(await cards[1].getAllocatedText()).toBe('0 Allocated');
    expect(await cards[1].getFreeText()).toBe('0 Free');
    expect(await cards[1].getTotalText()).toBe('/ 0 Nominal');

    const rows = await harness.getTableRows();
    expect(rows.length).toBe(2);

    expect(await rows[0].getCellTexts()).toEqual([
      'Nvidia Tesla H100nvidia-tesla-h100',
      '—',
      '0 allocated',
      '12',
      '8',
      '12 GPUs',
      '',
    ]);
    expect(await rows[1].getCellTexts()).toEqual([
      'TPU v5ptpu-v5p',
      '—',
      '0 allocated',
      '0',
      '0',
      '0',
      '',
    ]);
    expect(await rows[0].getAllocatedBarWidth()).toBe('0%');
    expect(await rows[1].getAllocatedBarWidth()).toBe('0%');
  });

  it('should format large quota values compactly in KPI cards and table cells with exact hover titles', async () => {
    state.resourceService.getClusterQueues.mockReturnValue(
      of({
        queues: [
          createQueue('large-quota-queue', [
            {
              resourceType: 'nvidia.com/gpu: nvidia-h100-80gb',
              totalCapacity: 100000000,
              freeCapacity: 25000000,
              freeCapacityWithBorrowing: 120000000,
            },
          ]),
        ],
      }),
    );

    bootstrap(TestHostComponent);
    await flush();

    const harness = await getHarness(ResourceAvailabilityHarness);
    const cards = await harness.getAcceleratorCards();
    expect(cards.length).toBe(1);
    expect(await cards[0].getAllocatedText()).toBe('75M Allocated');
    expect(await cards[0].getFreeText()).toBe('25M Free');
    expect(await cards[0].getTotalText()).toBe('/ 100M Nominal');
    expect(await cards[0].getQueuesText()).toBe('1 queue');

    const rows = await harness.getTableRows();
    expect(rows.length).toBe(1);
    expect(await rows[0].getCellTexts()).toEqual([
      'NVIDIA H100 80GBnvidia.com/gpu: nvidia-h100-80gb',
      'large-quota-queue',
      '75M allocated',
      '25M',
      '100M',
      '120M GPUs(incl. 95M borrowable)',
      'View jobs & users →',
    ]);
    expect(await rows[0].getAllocatedBarWidth()).toBe('75%');
    expect(await rows[0].getCellTitles()).toEqual([
      null,
      null,
      '75,000,000',
      '25,000,000',
      '100,000,000',
      null,
      null,
    ]);
  });

  it('should sort by text and numeric columns with direction toggling and deterministic tie-breaking', async () => {
    state.resourceService.getClusterQueues.mockReturnValue(
      of({
        queues: [
          createQueue('b-queue', [cap('tpu-v5p', 16, 8, 16)]),
          createQueue('a-queue', [cap('tpu-v5p', 16, 8, 8)]),
          createQueue('c-queue', [cap('a100', 32, 4, 32)]),
        ],
      }),
    );

    bootstrap(TestHostComponent);
    await flush();

    const harness = await getHarness(ResourceAvailabilityHarness);
    expect(await harness.getHeaderAriaSorts()).toEqual([
      'ascending',
      ...Array(5).fill('none'),
      null,
    ]);

    // Click numeric column: defaults to descending; ties break by resourceType then queueName.
    await harness.clickSortColumn('freeCapacity');
    await flush();
    expect(await harness.getHeaderAriaSorts()).toEqual([
      'none',
      'none',
      'none',
      'descending',
      'none',
      'none',
      null,
    ]);
    expect((await getRowMatrix(harness)).map((r) => r[1])).toEqual([
      'a-queue',
      'b-queue',
      'c-queue',
    ]);

    // Click same numeric column again: toggles to ascending.
    await harness.clickSortColumn('freeCapacity');
    await flush();
    expect((await harness.getHeaderAriaSorts())[3]).toBe('ascending');
    expect((await getRowMatrix(harness)).map((r) => r[1])).toEqual([
      'c-queue',
      'a-queue',
      'b-queue',
    ]);

    // Click text column: defaults to ascending, then toggles to descending.
    await harness.clickSortColumn('queueName');
    await flush();
    expect((await harness.getHeaderAriaSorts())[1]).toBe('ascending');
    expect((await getRowMatrix(harness)).map((r) => r[1])).toEqual([
      'a-queue',
      'b-queue',
      'c-queue',
    ]);

    await harness.clickSortColumn('queueName');
    await flush();
    expect((await harness.getHeaderAriaSorts())[1]).toBe('descending');
    expect((await getRowMatrix(harness)).map((r) => r[1])).toEqual([
      'c-queue',
      'b-queue',
      'a-queue',
    ]);
  });

  it('should filter by text query and allow resetting empty filter matches', async () => {
    state.resourceService.getClusterQueues.mockReturnValue(
      of({
        queues: [
          createQueue('busy-h100-queue', [cap('nvidia-h100', 16, 0, 0)]),
          createQueue('borrowable-h100-queue', [cap('nvidia-h100', 16, 0, 4)]),
          createQueue('free-tpu-queue', [cap('tpu-v5p', 8, 4, 4)]),
        ],
      }),
    );

    bootstrap(TestHostComponent);
    await flush();

    const harness = await getHarness(ResourceAvailabilityHarness);
    expect((await harness.getTableRows()).length).toBe(3);

    // Case-insensitive filter on accelerator type, formatted displayTitle, or queue name.
    await harness.setFilterQuery('TPU');
    await flush();
    expect((await getRowMatrix(harness)).map((r) => r[1])).toEqual(['free-tpu-queue']);

    // Query with space matches only formatted displayTitle ('Nvidia H100'), not raw key or queue name.
    await harness.setFilterQuery('Nvidia H100');
    await flush();
    expect((await getRowMatrix(harness)).map((r) => r[1])).toEqual([
      'borrowable-h100-queue',
      'busy-h100-queue',
    ]);

    // Query with zero matches shows no-matches state while preserving KPI cards.
    await harness.setFilterQuery('nonexistent-accelerator');
    await flush();
    expect(await harness.hasNoMatches()).toBe(true);
    expect((await harness.getTableRows()).length).toBe(0);
    expect((await harness.getAcceleratorCards()).length).toBe(2);

    // Combined KPI card + text query intersection and full reset via Reset filters.
    await harness.setFilterQuery('');
    await flush();
    const cards = await harness.getAcceleratorCards();
    // Card 0 is TPU v5p (available-first); Card 1 is GPU H100 (100% full).
    expect(await cards[0].hasAvailableAccent()).toBe(true);
    expect(await cards[1].hasAvailableAccent()).toBe(false);
    expect(await cards[1].getTotalText()).toBe('/ 32 Nominal (100% full)');
    await cards[1].click();
    await flush();
    expect(await cards[1].isSelected()).toBe(true);
    expect(await harness.hasClearFilterButton()).toBe(true);
    expect((await harness.getTableRows()).length).toBe(2);

    await harness.setFilterQuery('borrowable');
    await flush();
    expect((await getRowMatrix(harness)).map((r) => r[1])).toEqual(['borrowable-h100-queue']);

    // Non-matching query while KPI card is selected shows no-matches; Reset filters clears both.
    await harness.setFilterQuery('tpu');
    await flush();
    expect(await harness.hasNoMatches()).toBe(true);
    expect((await harness.getTableRows()).length).toBe(0);

    await harness.clickResetFilters();
    await flush();
    expect(await harness.hasNoMatches()).toBe(false);
    expect(await harness.hasClearFilterButton()).toBe(false);
    expect(await cards[1].isSelected()).toBe(false);
    expect((await harness.getTableRows()).length).toBe(3);
  });

  it('should keep reload stream alive after error and cancel prior in-flight request via switchMap', async () => {
    const first$ = new Subject<ListClusterQueuesResponse>();
    const second$ = new Subject<ListClusterQueuesResponse>();
    const third$ = new Subject<ListClusterQueuesResponse>();
    state.resourceService.getClusterQueues
      .mockReturnValueOnce(first$.asObservable())
      .mockReturnValueOnce(second$.asObservable())
      .mockReturnValueOnce(third$.asObservable());

    bootstrap(TestHostComponent);
    await flush();
    expect(first$.observed).toBe(true);

    // Error on first request must not terminate the outer reload stream.
    first$.error(new Error('first failed'));
    await flush();
    const harness = await getHarness(ResourceAvailabilityHarness);
    expect(await harness.getErrorText()).toContain('Failed to load resource availability.');

    // Clicking Retry subscribes to second$; emitting an error then retrying again subscribes to third$.
    await harness.clickRetry();
    await flush();
    expect(second$.observed).toBe(true);

    // Emit on second$ without completing (simulating an open/streaming observable), then click Refresh.
    second$.next({ queues: [createQueue('stale-queue')] });
    await flush();
    expect(second$.observed).toBe(true);

    await harness.clickRefresh();
    await flush();
    // switchMap must unsubscribe second$ when third$ starts.
    expect(second$.observed).toBe(false);
    expect(third$.observed).toBe(true);

    third$.next({ queues: [createQueue('fresh-queue')] });
    third$.complete();
    await flush();
    expect((await getRowMatrix(harness))[0][1]).toBe('fresh-queue');
  });

  it('should display last-updated timestamp after load and inline error banner with retry on failure', async () => {
    state.resourceService.getClusterQueues.mockReturnValue(
      throwError(() => new Error('network down')),
    );

    bootstrap(TestHostComponent);
    await flush();

    const harness = await getHarness(ResourceAvailabilityHarness);
    expect(await harness.getErrorText()).toContain('Failed to load resource availability.');
    expect(await harness.getLastUpdatedText()).toBeNull();
    expect(await harness.isEmpty()).toBe(false);

    // Retry succeeds and populates timestamp + rows.
    state.resourceService.getClusterQueues.mockReturnValue(of({ queues: [createQueue()] }));
    await harness.clickRetry();
    await flush();

    expect(await harness.getErrorText()).toBeNull();
    expect(await harness.getLastUpdatedText()).toMatch(/^Updated \d{2}:\d{2}:\d{2}$/);
    expect((await harness.getTableRows()).length).toBe(1);

    // Subsequent refresh error shows banner while preserving already-loaded rows.
    state.resourceService.getClusterQueues.mockReturnValue(
      throwError(() => new Error('transient timeout')),
    );
    await harness.clickRefresh();
    await flush();

    expect(await harness.getErrorText()).toContain('Failed to load resource availability.');
    expect((await harness.getTableRows()).length).toBe(1);
  });

  it('should refresh availability when refresh button is clicked', async () => {
    state.resourceService.getClusterQueues.mockReturnValue(of({ queues: [createQueue()] }));

    bootstrap(TestHostComponent);
    await flush();

    const harness = await getHarness(ResourceAvailabilityHarness);
    expect(await harness.isRefreshDisabled()).toBe(false);
    expect((await harness.getTableRows()).length).toBe(1);

    state.resourceService.getClusterQueues.mockReturnValue(
      of({ queues: [createQueue('h100-queue-1'), createQueue('h100-queue-2')] }),
    );

    await harness.clickRefresh();
    await flush();

    expect(state.resourceService.getClusterQueues).toHaveBeenCalledTimes(2);
    expect((await harness.getTableRows()).length).toBe(2);
  });

  it('should unsubscribe in-flight request when component is destroyed', async () => {
    const response$ = new Subject<ListClusterQueuesResponse>();
    state.resourceService.getClusterQueues.mockReturnValue(response$.asObservable());

    const host = bootstrap(TestHostComponent) as TestHostComponent;
    await flush();

    expect(response$.observed).toBe(true);

    host.show.set(false);
    await flush();

    expect(response$.observed).toBe(false);
  });

  it('should filter table rows when a KPI card is clicked, switch filters across cards, and clear via toggle or clear button', async () => {
    state.resourceService.getClusterQueues.mockReturnValue(
      of({
        queues: [
          createQueue('a100-queue', [cap('nvidia.com/gpu: nvidia-tesla-a100', 8, 2, 12)]),
          createQueue('alpha-h100-queue', [BASE_CAPACITY]),
          createQueue('zeta-h100-queue', [BASE_CAPACITY]),
        ],
      }),
    );

    bootstrap(TestHostComponent);
    await flush();

    const harness = await getHarness(ResourceAvailabilityHarness);
    const cards = await harness.getAcceleratorCards();
    expect(cards.length).toBe(2);
    expect(await cards[0].isSelected()).toBe(false);
    expect(await cards[1].isSelected()).toBe(false);
    expect(await harness.hasClearFilterButton()).toBe(false);
    expect((await harness.getTableRows()).length).toBe(3);

    // Filter by card 1 (a100; card 0 is h100 due to higher totalCapacity)
    await cards[1].click();
    await flush();

    expect(await cards[1].isSelected()).toBe(true);
    expect(await cards[0].isSelected()).toBe(false);
    expect(await harness.hasClearFilterButton()).toBe(true);
    const a100Rows = await harness.getTableRows();
    expect(a100Rows.length).toBe(1);
    expect((await a100Rows[0].getCellTexts())[1]).toBe('a100-queue');

    // Switch directly to card 0 (h100)
    await cards[0].click();
    await flush();

    expect(await cards[1].isSelected()).toBe(false);
    expect(await cards[0].isSelected()).toBe(true);
    expect(await harness.hasClearFilterButton()).toBe(true);
    const h100Rows = await harness.getTableRows();
    expect(h100Rows.length).toBe(2);
    expect((await h100Rows[0].getCellTexts())[1]).toBe('alpha-h100-queue');
    expect((await h100Rows[1].getCellTexts())[1]).toBe('zeta-h100-queue');

    // Clicking the active card again restores all rows
    await cards[0].click();
    await flush();

    expect(await cards[0].isSelected()).toBe(false);
    expect(await harness.hasClearFilterButton()).toBe(false);
    expect((await harness.getTableRows()).length).toBe(3);

    // Selecting again and clearing via the clear-filter button restores all rows
    await cards[1].click();
    await flush();
    expect((await harness.getTableRows()).length).toBe(1);

    await harness.clickClearFilter();
    await flush();

    expect(await cards[1].isSelected()).toBe(false);
    expect(await harness.hasClearFilterButton()).toBe(false);
    expect((await harness.getTableRows()).length).toBe(3);
  });

  it('should reset accelerator filter on refresh when the selected accelerator disappears and emit selectQueue', async () => {
    state.resourceService.getClusterQueues.mockReturnValue(
      of({
        queues: [
          createQueue('a100-queue', [cap('nvidia.com/gpu: nvidia-tesla-a100', 8, 2)]),
          createQueue('h100-queue', [BASE_CAPACITY]),
        ],
      }),
    );

    const host = bootstrap(TestHostComponent) as TestHostComponent;
    await flush();

    const harness = await getHarness(ResourceAvailabilityHarness);
    const cards = await harness.getAcceleratorCards();
    await cards[1].click();
    await flush();
    expect(await cards[1].isSelected()).toBe(true);
    expect((await harness.getTableRows()).length).toBe(1);

    await (await harness.getTableRows())[0].clickViewJobs();
    await flush();
    expect(host.selectedQueue()).toEqual({
      queueName: 'a100-queue',
      resourceType: 'nvidia.com/gpu: nvidia-tesla-a100',
    });

    state.resourceService.getClusterQueues.mockReturnValue(
      of({ queues: [createQueue('h100-queue', [BASE_CAPACITY])] }),
    );

    await harness.clickRefresh();
    await flush();

    expect(await harness.hasClearFilterButton()).toBe(false);
    const refreshedCards = await harness.getAcceleratorCards();
    expect(refreshedCards.length).toBe(1);
    expect(await refreshedCards[0].isSelected()).toBe(false);
    const refreshedRows = await harness.getTableRows();
    expect(refreshedRows.length).toBe(1);
    expect((await refreshedRows[0].getCellTexts())[1]).toBe('h100-queue');
  });

  it('should sort Accelerator column by visible displayTitle instead of raw resourceType', async () => {
    state.resourceService.getClusterQueues.mockReturnValue(
      of({
        queues: [
          createQueue('tpu-q', [cap('google.com/tpu: tpu-v5p', 32, 18, 10)]),
          createQueue('h100-q', [cap('nvidia.com/gpu: nvidia-h100', 16, 0, 8)]),
          createQueue('over-q', [cap('nvidia.com/gpu: nvidia-l4', 8, -4, 0)]),
        ],
      }),
    );
    bootstrap(TestHostComponent);
    await flush();
    const harness = await getHarness(ResourceAvailabilityHarness);
    expect((await getRowMatrix(harness)).map((r) => r[1])).toEqual(['h100-q', 'over-q', 'tpu-q']);
    const rows = await harness.getTableRows();
    expect(await rows[1].getAllocatedBarWidth()).toBe('100%');

    expect(getEls('.tip-trigger-btn').map((el) => el.getAttribute('aria-label'))).toEqual([
      'About Free Nominal Quota',
      'About Total Nominal Quota',
      'About Headroom w/ Cohort Borrowing',
    ]);
    const trEls = getEls('tr[data-testid="availability-row"]');
    expect(trEls[0].querySelector('.free-cell-empty')).not.toBeNull();
    expect(trEls[2].querySelector('.free-cell-available')).not.toBeNull();
    expect(trEls[0].querySelector('.headroom-borrowing-only')).not.toBeNull();
    expect(trEls[0].querySelector('.headroom-cell')?.getAttribute('tabindex')).toBe('0');
    expect(trEls[0].querySelector('xmc-rod-availability-headroom-cell mat-icon')).toBeNull();
    expect(trEls[1].querySelector('.headroom-empty')).not.toBeNull();
    expect(trEls[1].querySelector('.headroom-cell')?.getAttribute('tabindex')).toBeNull();
    expect(trEls[2].querySelector('.headroom-squeezed')).not.toBeNull();
    expect(trEls[2].querySelector('.headroom-cell')?.getAttribute('tabindex')).toBe('0');
    expect(
      trEls[2].querySelector('xmc-rod-availability-headroom-cell mat-icon')?.textContent?.trim(),
    ).toBe('warning');
  });

  it('should auto-refresh on interval and stop refreshing after destroy', async () => {
    state.resourceService.getClusterQueues.mockReturnValue(of({ queues: [createQueue()] }));
    const host = bootstrap(TestHostComponent) as TestHostComponent;
    await flush();
    expect(state.resourceService.getClusterQueues).toHaveBeenCalledTimes(1);

    vi.advanceTimersByTime(30000);
    await flush();
    expect(state.resourceService.getClusterQueues).toHaveBeenCalledTimes(2);

    host.show.set(false);
    await flush();
    vi.advanceTimersByTime(30000);
    expect(state.resourceService.getClusterQueues).toHaveBeenCalledTimes(2);
  });
});
