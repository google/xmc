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
import { ActivatedRouteSnapshot, Router, RouterStateSnapshot } from '@angular/router';
import { Observable, of, throwError } from 'rxjs';

import { authGuard } from './auth.guard';
import { AuthService, UserResponse } from './service/auth.service';
import { cleanState, setupModule } from './testing/test';

function setup() {
  return cleanState(() => {
    const authServiceSpy = {
      getUser: vi.fn().mockName('AuthService.getUser'),
    };
    const routerSpy = {
      navigate: vi.fn().mockName('Router.navigate'),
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

describe('authGuard', () => {
  const state = setup();

  it('should return true if user is logged in', async () => {
    const mockUser: UserResponse = {
      email: 'user@example.com',
      name: 'Test User',
      pictureUrl: 'pic.jpg',
      sessionExpiresAt: 12345,
      allowedDomains: ['example.com'],
    };
    state.authServiceSpy.getUser.mockReturnValue(of(mockUser));

    const result = TestBed.runInInjectionContext(() =>
      authGuard({} as ActivatedRouteSnapshot, {} as RouterStateSnapshot),
    );

    (result as Observable<boolean>).subscribe((res: boolean) => {
      expect(res).toBe(true);
      expect(state.routerSpy.navigate).not.toHaveBeenCalled();
    });
  });

  it('should redirect to / and return false if user is not logged in', async () => {
    state.authServiceSpy.getUser.mockReturnValue(of(null));

    const result = TestBed.runInInjectionContext(() =>
      authGuard({} as ActivatedRouteSnapshot, {} as RouterStateSnapshot),
    );

    (result as Observable<boolean>).subscribe((res: boolean) => {
      expect(res).toBe(false);
      expect(state.routerSpy.navigate).toHaveBeenCalledWith(['/']);
    });
  });

  it('should redirect to / and return false if auth service throws an error', async () => {
    state.authServiceSpy.getUser.mockReturnValue(throwError(() => new Error('Auth error')));

    const result = TestBed.runInInjectionContext(() =>
      authGuard({} as ActivatedRouteSnapshot, {} as RouterStateSnapshot),
    );

    (result as Observable<boolean>).subscribe((res: boolean) => {
      expect(res).toBe(false);
      expect(state.routerSpy.navigate).toHaveBeenCalledWith(['/']);
    });
  });
});
