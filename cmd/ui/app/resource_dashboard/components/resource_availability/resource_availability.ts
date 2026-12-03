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

import {
  ChangeDetectionStrategy,
  Component,
  computed,
  DestroyRef,
  inject,
  linkedSignal,
  OnInit,
  signal,
} from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { MatButtonModule } from '@angular/material/button';
import { MatIconModule } from '@angular/material/icon';

import { QueueOverview, QueueResourceCapacity } from 'app/protos/rod';
import { ResourceService } from 'app/service/resource_service';

/** Flattened accelerator quota & availability row for a single (Accelerator Type, Queue) pair. */
export interface AcceleratorQuotaRow {
  resourceType: string;
  queueName: string;
  allocated: number;
  freeCapacity: number;
  totalCapacity: number;
  freeCapacityWithBorrowing: number;
}

/** Aggregated Kueue quota & availability metrics for a single accelerator type. */
export interface AcceleratorCardSummary {
  resourceType: string;
  allocated: number;
  freeCapacity: number;
  totalCapacity: number;
  queueCount: number;
}

const NON_ACCELERATOR_RESOURCES = new Set(['cpu', 'memory']);

const COMPACT_NUMBER_FORMATTER = new Intl.NumberFormat('en-US', {
  notation: 'compact',
  maximumFractionDigits: 1,
});

function isAcceleratorResource(resourceType: string | undefined): resourceType is string {
  const normalized = resourceType?.trim();
  return Boolean(normalized) && !NON_ACCELERATOR_RESOURCES.has(normalized!.toLowerCase());
}

function toQuotaRow(queueName: string, cap: QueueResourceCapacity): AcceleratorQuotaRow {
  const totalCapacity = cap.totalCapacity ?? 0;
  const freeCapacity = cap.freeCapacity ?? 0;
  return {
    resourceType: cap.resourceType!.trim(),
    queueName,
    allocated: Math.max(0, totalCapacity - freeCapacity),
    freeCapacity,
    totalCapacity,
    freeCapacityWithBorrowing: cap.freeCapacityWithBorrowing ?? freeCapacity,
  };
}

function createEmptyCard(resourceType: string): AcceleratorCardSummary {
  return {
    resourceType,
    allocated: 0,
    freeCapacity: 0,
    totalCapacity: 0,
    queueCount: 0,
  };
}

function addRowToCard(card: AcceleratorCardSummary, row: AcceleratorQuotaRow): void {
  card.allocated += row.allocated;
  card.freeCapacity += row.freeCapacity;
  card.totalCapacity += row.totalCapacity;
  card.queueCount += 1;
}

/**
 * Displays Kueue ClusterQueue accelerator quota and availability grouped by
 * accelerator type and queue.
 */
@Component({
  selector: 'xmc-rod-resource-availability',
  standalone: true,
  imports: [MatButtonModule, MatIconModule],
  templateUrl: './resource_availability.ng.html',
  styleUrl: './resource_availability.scss',
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class ResourceAvailabilityComponent implements OnInit {
  private readonly resourceService = inject(ResourceService);
  private readonly destroyRef = inject(DestroyRef);

  protected readonly loading = signal(true);
  protected readonly queues = signal<QueueOverview[]>([]);

  protected readonly rows = computed<AcceleratorQuotaRow[]>(() => {
    const items: AcceleratorQuotaRow[] = [];
    for (const queue of this.queues()) {
      const queueName = queue.queueName?.trim() || '—';
      for (const cap of queue.queueCapacity ?? []) {
        if (isAcceleratorResource(cap.resourceType)) {
          items.push(toQuotaRow(queueName, cap));
        }
      }
    }
    return items.sort(
      (a, b) =>
        a.resourceType.localeCompare(b.resourceType) || a.queueName.localeCompare(b.queueName),
    );
  });

  protected readonly acceleratorCards = computed<AcceleratorCardSummary[]>(() => {
    const byType = new Map<string, AcceleratorCardSummary>();
    for (const row of this.rows()) {
      const card = byType.get(row.resourceType) ?? createEmptyCard(row.resourceType);
      byType.set(row.resourceType, card);
      addRowToCard(card, row);
    }
    return Array.from(byType.values()).sort((a, b) => a.resourceType.localeCompare(b.resourceType));
  });

  protected readonly selectedAccelerator = linkedSignal<AcceleratorCardSummary[], string | null>({
    source: this.acceleratorCards,
    computation: (cards, previous) => {
      const current = previous?.value ?? null;
      return current !== null && cards.some((card) => card.resourceType === current)
        ? current
        : null;
    },
  });

  protected readonly visibleRows = computed<AcceleratorQuotaRow[]>(() => {
    const selected = this.selectedAccelerator();
    const allRows = this.rows();
    return selected === null ? allRows : allRows.filter((row) => row.resourceType === selected);
  });

  ngOnInit(): void {
    this.loadAvailability();
  }

  /** Formats large quota counts compactly (e.g. 100000000 -> "100M") for KPI cards. */
  protected formatCompact(value: number): string {
    return COMPACT_NUMBER_FORMATTER.format(value);
  }

  /** Toggles table filtering for the given accelerator resource type. */
  protected toggleAcceleratorFilter(resourceType: string): void {
    this.selectedAccelerator.update((current) => (current === resourceType ? null : resourceType));
  }

  /** Fetches cluster queue capacities from the backend. */
  protected loadAvailability(): void {
    this.loading.set(true);
    this.resourceService
      .getClusterQueues()
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe((res) => {
        this.queues.set(res.queues ?? []);
        this.loading.set(false);
      });
  }
}
