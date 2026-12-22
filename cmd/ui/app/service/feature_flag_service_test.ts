// Copyright 2025 Google LLC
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
import { cleanState, get, setupModule } from '../testing/test';
import { FeatureFlagService } from './feature_flag_service';
import { FeatureFlags } from './service_types';

/**
 * Sets up the test. If featureFlags is not provided, it will be set to
 * undefined.
 */
function setup(featureFlags?: FeatureFlags) {
  return cleanState(() => {
    window.XMC_FEATURE_FLAGS = featureFlags;
    setupModule({
      providers: [FeatureFlagService],
    });
    return {
      service: get(FeatureFlagService),
    };
  }, beforeEach);
}

describe('FeatureFlagService', () => {
  describe('when XMC_FEATURE_FLAGS is undefined', () => {
    const state = setup();

    it('isAdminPanelEnabled should be false', () => {
      expect(state.service.isAdminPanelEnabled).toBe(false);
    });

    it('isResourceDashboardEnabled should be false', () => {
      expect(state.service.isResourceDashboardEnabled).toBe(false);
    });

    it('isNonProdAuth should be false', () => {
      expect(state.service.isNonProdAuth).toBe(false);
    });

    it('isPerformanceDashboardEnabled should be false', () => {
      expect(state.service.isPerformanceDashboardEnabled).toBe(false);
    });

    it('isPauseSchedulingEnabled should be false', () => {
      expect(state.service.isPauseSchedulingEnabled).toBe(false);
    });
  });

  describe('when XMC_FEATURE_FLAGS is defined', () => {
    describe('when adminPanelEnabled is true', () => {
      const state = setup({ adminPanelEnabled: true });

      it('isAdminPanelEnabled should be true if adminPanelEnabled is true', () => {
        expect(state.service.isAdminPanelEnabled).toBe(true);
        expect(state.service.isFeatureEnabled('adminPanelEnabled')).toBe(true);
      });
    });

    describe('when adminPanelEnabled is false', () => {
      const state = setup({ adminPanelEnabled: false });

      it('isAdminPanelEnabled should be false if adminPanelEnabled is false', () => {
        expect(state.service.isAdminPanelEnabled).toBe(false);
        expect(state.service.isFeatureEnabled('adminPanelEnabled')).toBe(false);
      });
    });

    describe('when resourceDashboardEnabled is true', () => {
      const state = setup({ resourceDashboardEnabled: true });

      it('isResourceDashboardEnabled should be true if resourceDashboardEnabled is true', () => {
        expect(state.service.isResourceDashboardEnabled).toBe(true);
        expect(state.service.isFeatureEnabled('resourceDashboardEnabled')).toBe(true);
      });
    });

    describe('when resourceDashboardEnabled is false', () => {
      const state = setup({ resourceDashboardEnabled: false });

      it('isResourceDashboardEnabled should be false if resourceDashboardEnabled is false', () => {
        expect(state.service.isResourceDashboardEnabled).toBe(false);
        expect(state.service.isFeatureEnabled('resourceDashboardEnabled')).toBe(false);
      });
    });

    describe('when isNonProdAuth is true', () => {
      const state = setup({ isNonProdAuth: true });

      it('isNonProdAuth should be true if isNonProdAuth is true', () => {
        expect(state.service.isNonProdAuth).toBe(true);
        expect(state.service.isFeatureEnabled('isNonProdAuth')).toBe(true);
      });
    });

    describe('when isNonProdAuth is false', () => {
      const state = setup({ isNonProdAuth: false });

      it('isNonProdAuth should be false if isNonProdAuth is false', () => {
        expect(state.service.isNonProdAuth).toBe(false);
        expect(state.service.isFeatureEnabled('isNonProdAuth')).toBe(false);
      });
    });

    describe('when performanceDashboardEnabled is true', () => {
      const state = setup({ performanceDashboardEnabled: true });

      it('isPerformanceDashboardEnabled should be true if performanceDashboardEnabled is true', () => {
        expect(state.service.isPerformanceDashboardEnabled).toBe(true);
        expect(state.service.isFeatureEnabled('performanceDashboardEnabled')).toBe(true);
      });
    });

    describe('when performanceDashboardEnabled is false', () => {
      const state = setup({ performanceDashboardEnabled: false });

      it('isPerformanceDashboardEnabled should be false if performanceDashboardEnabled is false', () => {
        expect(state.service.isPerformanceDashboardEnabled).toBe(false);
        expect(state.service.isFeatureEnabled('performanceDashboardEnabled')).toBe(false);
      });
    });

    describe('when pauseSchedulingEnabled is true', () => {
      const state = setup({ pauseSchedulingEnabled: true });

      it('isPauseSchedulingEnabled should be true if pauseSchedulingEnabled is true', () => {
        expect(state.service.isPauseSchedulingEnabled).toBe(true);
        expect(state.service.isFeatureEnabled('pauseSchedulingEnabled')).toBe(true);
      });
    });

    describe('when pauseSchedulingEnabled is false', () => {
      const state = setup({ pauseSchedulingEnabled: false });

      it('isPauseSchedulingEnabled should be false if pauseSchedulingEnabled is false', () => {
        expect(state.service.isPauseSchedulingEnabled).toBe(false);
        expect(state.service.isFeatureEnabled('pauseSchedulingEnabled')).toBe(false);
      });
    });

    describe('when rodResourceAvailabilityScreen is true', () => {
      const state = setup({ rodResourceAvailabilityScreen: true });

      it('isRodResourceAvailabilityScreenEnabled should be true if rodResourceAvailabilityScreen is true', () => {
        expect(state.service.isRodResourceAvailabilityScreenEnabled).toBe(true);
        expect(state.service.isFeatureEnabled('rodResourceAvailabilityScreen')).toBe(true);
      });
    });

    describe('when rodResourceAvailabilityScreen is false', () => {
      const state = setup({ rodResourceAvailabilityScreen: false });

      it('isRodResourceAvailabilityScreenEnabled should be false if rodResourceAvailabilityScreen is false', () => {
        expect(state.service.isRodResourceAvailabilityScreenEnabled).toBe(false);
        expect(state.service.isFeatureEnabled('rodResourceAvailabilityScreen')).toBe(false);
      });
    });

    describe('when rodResourceAvailabilityScreen is omitted', () => {
      const state = setup({});

      it('isRodResourceAvailabilityScreenEnabled should be false when omitted', () => {
        expect(state.service.isRodResourceAvailabilityScreenEnabled).toBe(false);
        expect(state.service.isFeatureEnabled('rodResourceAvailabilityScreen')).toBe(false);
      });
    });
  });
});
