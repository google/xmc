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

const NON_ACCELERATOR_RESOURCES = new Set(['cpu', 'memory']);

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

  ngOnInit(): void {
    this.loadAvailability();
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
