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

import { TestBed } from '@angular/core/testing';
import { ActivatedRouteSnapshot, Router, RouterStateSnapshot, UrlTree } from '@angular/router';
import { Observable, of } from 'rxjs';

import { guestGuard } from './guest.guard';
import { AuthService, UserResponse } from './service/auth.service';
import { cleanState, setupModule } from './testing/test';

function setup() {
  return cleanState(() => {
    const authServiceSpy = {
      getUser: vi.fn().mockName('AuthService.getUser'),
    };
    const routerSpy = {
      parseUrl: vi.fn().mockName('Router.parseUrl'),
    };

    setupModule({
      providers: [
        { provide: AuthService, useValue: authServiceSpy },
        { provide: Router, useValue: routerSpy },
      ],
    });
    return {
      authServiceSpy,
      routerSpy,
    };
  }, beforeEach);
}

describe('guestGuard', () => {
  const state = setup();

  it('should redirect to /experiments if user is logged in', async () => {
    const mockUser: UserResponse = {
      email: 'user@example.com',
      name: 'Test User',
      pictureUrl: 'pic.jpg',
      sessionExpiresAt: 12345,
      allowedDomains: ['example.com'],
    };
    state.authServiceSpy.getUser.mockReturnValue(of(mockUser));
    const mockUrlTree = {} as UrlTree;
    state.routerSpy.parseUrl.mockReturnValue(mockUrlTree);

    const result = TestBed.runInInjectionContext(() =>
      guestGuard({} as ActivatedRouteSnapshot, {} as RouterStateSnapshot),
    );

    (result as Observable<boolean | UrlTree>).subscribe((res: boolean | UrlTree) => {
      expect(res).toBe(mockUrlTree);
      expect(state.routerSpy.parseUrl).toHaveBeenCalledWith('/experiments');
    });
  });

  it('should return true if user is not logged in', async () => {
    state.authServiceSpy.getUser.mockReturnValue(of(null));

    const result = TestBed.runInInjectionContext(() =>
      guestGuard({} as ActivatedRouteSnapshot, {} as RouterStateSnapshot),
    );

    (result as Observable<boolean | UrlTree>).subscribe((res: boolean | UrlTree) => {
      expect(res).toBe(true);
      expect(state.routerSpy.parseUrl).not.toHaveBeenCalled();
    });
  });
});
