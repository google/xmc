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

import { ChangeDetectionStrategy, Component, input } from '@angular/core';
import { MatIconModule } from '@angular/material/icon';
import { MatTooltipModule } from '@angular/material/tooltip';

import { HeadroomDisplay } from '../availability_formatting';

/** Renders a color-coded cohort headroom cell with optional borrowable subtext and warning icon. */
@Component({
  selector: 'xmc-rod-availability-headroom-cell',
  standalone: true,
  imports: [MatIconModule, MatTooltipModule],
  templateUrl: './availability_headroom_cell.ng.html',
  styleUrl: './availability_headroom_cell.scss',
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class AvailabilityHeadroomCellComponent {
  readonly headroom = input.required<HeadroomDisplay>();
}
