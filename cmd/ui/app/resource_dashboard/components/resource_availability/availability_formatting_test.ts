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
  aggregateAcceleratorCards,
  buildHeadroomDisplay,
  formatAcceleratorDisplay,
} from './availability_formatting';

describe('availability_formatting', () => {
  describe('formatAcceleratorDisplay', () => {
    it('formats compound GPU and TPU resource types into natural vendor/model titles', () => {
      expect(formatAcceleratorDisplay('nvidia.com/gpu: nvidia-tesla-h100')).toEqual({
        title: 'NVIDIA Tesla H100',
        subtitle: 'nvidia.com/gpu: nvidia-tesla-h100',
        rawModel: 'nvidia-tesla-h100',
        unitPlural: 'GPUs',
      });
      expect(formatAcceleratorDisplay('nvidia.com/gpu: nvidia-a100-80gb')).toEqual({
        title: 'NVIDIA A100 80GB',
        subtitle: 'nvidia.com/gpu: nvidia-a100-80gb',
        rawModel: 'nvidia-a100-80gb',
        unitPlural: 'GPUs',
      });
      expect(formatAcceleratorDisplay('nvidia.com/gpu: nvidia-l4').title).toBe('NVIDIA L4');
      expect(formatAcceleratorDisplay('nvidia.com/gpu: nvidia-v100').title).toBe('NVIDIA V100');
      expect(formatAcceleratorDisplay('google.com/tpu: tpu-v5p').title).toBe('TPU v5p');
      expect(formatAcceleratorDisplay('google.com/tpu: tpu7x').title).toBe('TPU 7X');
    });

    it('derives vendor/kind structurally from Kubernetes resource domains and bare keys', () => {
      expect(formatAcceleratorDisplay('nvidia.com/gpu: h100-80gb').title).toBe('NVIDIA H100 80GB');
      expect(formatAcceleratorDisplay('gpu.nvidia.com/gpu: h100').title).toBe('NVIDIA H100');
      expect(formatAcceleratorDisplay('amd.com/gpu: mi300x').title).toBe('AMD MI300X');
      expect(formatAcceleratorDisplay('intel.com/gpu: max-1550').title).toBe('INTEL MAX 1550');
      expect(formatAcceleratorDisplay('habana.ai/gaudi: gaudi2').title).toBe('HABANA GAUDI2');
      expect(formatAcceleratorDisplay('habana.ai/gaudi').title).toBe('HABANA Gaudi');
      expect(formatAcceleratorDisplay('google.com/tpu: v5p-8').title).toBe('TPU v5p 8');
      expect(formatAcceleratorDisplay('gpu: h100').title).toBe('GPU H100');
      expect(formatAcceleratorDisplay('gpu-h100').title).toBe('GPU H100');
      expect(formatAcceleratorDisplay('nvidia-h100').title).toBe('Nvidia H100');
      expect(formatAcceleratorDisplay('nvidia.com/gpu')).toEqual({
        title: 'NVIDIA GPU',
        subtitle: 'nvidia.com/gpu',
        rawModel: 'nvidia.com/gpu',
        unitPlural: 'GPUs',
      });
      expect(formatAcceleratorDisplay('google.com/tpu').title).toBe('TPU');
    });

    it('handles custom accelerators, empty/whitespace inputs, and fallback branches', () => {
      expect(formatAcceleratorDisplay('custom-accel')).toEqual({
        title: 'Custom Accel',
        subtitle: 'custom-accel',
        rawModel: 'custom-accel',
        unitPlural: '',
      });
      expect(formatAcceleratorDisplay('')).toEqual({
        title: '',
        subtitle: '',
        rawModel: '',
        unitPlural: '',
      });
      expect(formatAcceleratorDisplay('   ')).toEqual({
        title: '',
        subtitle: '',
        rawModel: '',
        unitPlural: '',
      });
      expect(formatAcceleratorDisplay('TPU')).toEqual({
        title: 'TPU',
        subtitle: '',
        rawModel: 'TPU',
        unitPlural: 'TPUs',
      });
      expect(formatAcceleratorDisplay('GPU')).toEqual({
        title: 'GPU',
        subtitle: '',
        rawModel: 'GPU',
        unitPlural: 'GPUs',
      });
      expect(formatAcceleratorDisplay('X100')).toEqual({
        title: 'X100',
        subtitle: '',
        rawModel: 'X100',
        unitPlural: '',
      });
      expect(formatAcceleratorDisplay('amd.com/gpu: ').title).toBe('GPU');
      expect(formatAcceleratorDisplay('habana.ai/gaudi: ').title).toBe('HABANA');
      expect(formatAcceleratorDisplay('k8s.io/gpu').title).toBe('GPU');
      expect(formatAcceleratorDisplay('x-k8s.io/tpu').title).toBe('TPU');
      expect(formatAcceleratorDisplay('localhost/gpu').title).toBe('GPU');
      expect(formatAcceleratorDisplay('/gpu').title).toBe('GPU');
    });
  });

  describe('buildHeadroomDisplay', () => {
    it('marks squeezed queues with amber warning and no plus sign even when headroom is 0', () => {
      const partialSqueeze = buildHeadroomDisplay(
        { freeCapacity: 18, freeCapacityWithBorrowing: 10 },
        'GPUs',
      );
      expect(partialSqueeze.headroomLabel).toBe('10 GPUs');
      expect(partialSqueeze.headroomClass).toBe('headroom-squeezed');
      expect(partialSqueeze.headroomIcon).toBe('warning');
      expect(partialSqueeze.headroomTooltip).toContain('Shared cohort pool depleted');

      const fullSqueeze = buildHeadroomDisplay(
        { freeCapacity: 8, freeCapacityWithBorrowing: 0 },
        'GPUs',
      );
      expect(fullSqueeze.headroomLabel).toBe('0');
      expect(fullSqueeze.headroomClass).toBe('headroom-squeezed');
      expect(fullSqueeze.headroomIcon).toBe('warning');
      expect(fullSqueeze.headroomTooltip).toContain('Shared cohort pool depleted');
    });

    it('renders total headroom with borrowable subtext and tooltips across borrowing, balanced, custom-unit, and saturated rows', () => {
      const borrowingOnly = buildHeadroomDisplay(
        { freeCapacity: 0, freeCapacityWithBorrowing: 8 },
        'GPUs',
      );
      expect(borrowingOnly.headroomLabel).toBe('8 GPUs');
      expect(borrowingOnly.headroomSubtext).toBe('(borrowable)');
      expect(borrowingOnly.headroomClass).toBe('headroom-borrowing-only');
      expect(borrowingOnly.headroomIcon).toBe('');
      expect(borrowingOnly.headroomTooltip).toContain('Can borrow up to +8');

      const borrowingWithFree = buildHeadroomDisplay(
        { freeCapacity: 32, freeCapacityWithBorrowing: 48 },
        'GPUs',
      );
      expect(borrowingWithFree.headroomLabel).toBe('48 GPUs');
      expect(borrowingWithFree.headroomSubtext).toBe('(incl. 16 borrowable)');
      expect(borrowingWithFree.headroomClass).toBe('headroom-positive');
      expect(borrowingWithFree.headroomIcon).toBe('');
      expect(borrowingWithFree.headroomTooltip).toContain('Can borrow up to +16');

      const unitless = buildHeadroomDisplay({ freeCapacity: 6, freeCapacityWithBorrowing: 10 }, '');
      expect(unitless.headroomLabel).toBe('10');
      expect(unitless.headroomSubtext).toBe('(incl. 4 borrowable)');
      expect(unitless.headroomTooltip).toContain('Can borrow up to +4');

      const balanced = buildHeadroomDisplay(
        { freeCapacity: 10, freeCapacityWithBorrowing: 10 },
        'TPUs',
      );
      expect(balanced.headroomLabel).toBe('10 TPUs');
      expect(balanced.headroomSubtext).toBe('');
      expect(balanced.headroomClass).toBe('headroom-positive');
      expect(balanced.headroomIcon).toBe('');
      expect(balanced.headroomTooltip).toBe('');

      const empty = buildHeadroomDisplay({ freeCapacity: 0, freeCapacityWithBorrowing: 0 }, 'GPUs');
      expect(empty.headroomLabel).toBe('0');
      expect(empty.headroomSubtext).toBe('');
      expect(empty.headroomClass).toBe('headroom-empty');
      expect(empty.headroomIcon).toBe('');
      expect(empty.headroomTooltip).toBe('');
    });
  });

  describe('aggregateAcceleratorCards', () => {
    it('disambiguates colliding display titles by rawModel then full resourceType and tracks squeezed rollups', () => {
      const cards = aggregateAcceleratorCards([
        {
          resourceType: 'google.com/tpu: tpu-v5p',
          displayTitle: 'TPU v5p',
          allocated: 14,
          freeCapacity: 18,
          totalCapacity: 32,
          headroomClass: 'headroom-squeezed',
        },
        {
          resourceType: 'nvidia.com/gpu: nvidia-h100',
          displayTitle: 'NVIDIA H100',
          allocated: 8,
          freeCapacity: 8,
          totalCapacity: 16,
          headroomClass: 'headroom-positive',
        },
        {
          resourceType: 'nvidia.com/gpu: nvidia-h100',
          displayTitle: 'NVIDIA H100',
          allocated: 12,
          freeCapacity: 4,
          totalCapacity: 16,
          headroomClass: 'headroom-squeezed',
        },
        {
          resourceType: 'nvidia-h100',
          displayTitle: 'NVIDIA H100',
          allocated: 4,
          freeCapacity: 4,
          totalCapacity: 8,
          headroomClass: 'headroom-positive',
        },
      ]);
      // Card 0: nvidia.com/gpu: nvidia-h100 (total 32, ties TPU v5p, sorts first alphabetically;
      // collides on rawModel with 'nvidia-h100' -> full resourceType; 1 healthy + 1 squeezed -> stays green).
      expect(cards[0].cardHeader).toBe('nvidia.com/gpu: nvidia-h100');
      expect(cards[0].freeCapacity).toBe(12);
      expect(cards[0].allFreeSqueezed).toBe(false);
      expect(cards[0].squeezedLabel).toBe('1/2 squeezed');
      expect(cards[0].cardAccentClass).toBe('kpi-card-available');
      expect(cards[0].freeBadgeClass).toBe('');

      // Card 1: TPU v5p (total 32; all free queues squeezed -> amber card + amber badge + 'Cohort squeezed').
      expect(cards[1].cardHeader).toBe('TPU v5p');
      expect(cards[1].freeCapacity).toBe(18);
      expect(cards[1].allFreeSqueezed).toBe(true);
      expect(cards[1].squeezedLabel).toBe('Cohort squeezed');
      expect(cards[1].cardAccentClass).toBe('kpi-card-squeezed');
      expect(cards[1].freeBadgeClass).toBe('kpi-free-badge-squeezed');
      expect(cards[1].freeTooltip).toContain('cohort demand limits immediate headroom');

      // Card 2: bare nvidia-h100 (disambiguated to full resourceType).
      expect(cards[2].cardHeader).toBe('nvidia-h100');
      expect(cards[2].squeezedLabel).toBe('');
    });
  });
});
