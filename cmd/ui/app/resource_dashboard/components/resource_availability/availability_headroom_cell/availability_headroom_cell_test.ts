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

import { bootstrap, flush, getEl, setupModule } from 'app/testing/test';

import { HeadroomDisplay } from '../availability_formatting';
import { AvailabilityHeadroomCellComponent } from './availability_headroom_cell';

@Component({
  standalone: true,
  imports: [AvailabilityHeadroomCellComponent],
  template: `<xmc-rod-availability-headroom-cell [headroom]="headroom()" />`,
})
class TestHostComponent {
  readonly headroom = signal<HeadroomDisplay>({
    headroomLabel: '0',
    headroomSubtext: '',
    headroomClass: 'headroom-empty',
    headroomIcon: '',
    headroomTooltip: '',
  });
}

describe('AvailabilityHeadroomCellComponent', () => {
  beforeEach(() => {
    setupModule({
      imports: [TestHostComponent, NoopAnimationsModule],
    });
  });

  it('omits subtext, icon, and tabindex for empty headroom without tooltips', async () => {
    bootstrap(TestHostComponent);
    await flush();

    const cell = getEl('.headroom-cell');
    expect(cell.getAttribute('tabindex')).toBeNull();
    expect(cell.querySelector('.headroom-empty')?.textContent?.trim()).toBe('0');
    expect(cell.querySelector('.headroom-subtext')).toBeNull();
    expect(cell.querySelector('mat-icon')).toBeNull();
  });

  it('renders warning icon and tabindex=0 for squeezed headroom', async () => {
    const host = bootstrap(TestHostComponent) as TestHostComponent;
    host.headroom.set({
      headroomLabel: '10 GPUs',
      headroomSubtext: '',
      headroomClass: 'headroom-squeezed',
      headroomIcon: 'warning',
      headroomTooltip: 'Shared cohort pool depleted',
    });
    await flush();

    const cell = getEl('.headroom-cell');
    expect(cell.getAttribute('tabindex')).toBe('0');
    expect(cell.querySelector('.headroom-squeezed')?.textContent?.trim()).toBe('10 GPUs');
    expect(cell.querySelector('.headroom-subtext')).toBeNull();
    expect(cell.querySelector('mat-icon')?.textContent?.trim()).toBe('warning');
  });

  it('renders subtext without instantiating mat-icon for borrowing-only headroom', async () => {
    const host = bootstrap(TestHostComponent) as TestHostComponent;
    host.headroom.set({
      headroomLabel: '8 GPUs',
      headroomSubtext: '(borrowable)',
      headroomClass: 'headroom-borrowing-only',
      headroomIcon: '',
      headroomTooltip: 'Can borrow up to +8 beyond nominal quota from cohort.',
    });
    await flush();

    const cell = getEl('.headroom-cell');
    expect(cell.getAttribute('tabindex')).toBe('0');
    expect(cell.querySelector('.headroom-borrowing-only')?.textContent?.trim()).toBe('8 GPUs');
    expect(cell.querySelector('.headroom-subtext')?.textContent?.trim()).toBe('(borrowable)');
    expect(cell.querySelector('mat-icon')).toBeNull();
  });
});
