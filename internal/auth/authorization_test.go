// Copyright 2025 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//	http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.
package auth

import (
	"context"
	"fmt"
	"net/http"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	xpb "xmanager_cloud/api/protos/xid"
)

func TestIsAuthorized_RoleHierarchy(t *testing.T) {
	a := &Authorizer{}
	ctx := context.Background()

	xidAcls := &xpb.XidAcls{
		Owners:  []*xpb.XidAcls_Role{{Principal: &xpb.XidAcls_Role_User{User: "owner@example.com"}}},
		Writers: []*xpb.XidAcls_Role{{Principal: &xpb.XidAcls_Role_User{User: "writer@example.com"}}},
		Readers: []*xpb.XidAcls_Role{{Principal: &xpb.XidAcls_Role_User{User: "reader@example.com"}}},
	}

	testCases := []struct {
		name           string
		user           string
		role           Role
		wantAuthorized bool
	}{
		{"Owner as Owner", "owner@example.com", Owner, true},
		{"Writer as Owner", "writer@example.com", Owner, false},
		{"Reader as Owner", "reader@example.com", Owner, false},
		{"Owner as Writer", "owner@example.com", Writer, true},
		{"Writer as Writer", "writer@example.com", Writer, true},
		{"Reader as Writer", "reader@example.com", Writer, false},
		{"Owner as Reader", "owner@example.com", Reader, true},
		{"Writer as Reader", "writer@example.com", Reader, true},
		{"Reader as Reader", "reader@example.com", Reader, true},
		{"Other as Reader", "other@example.com", Reader, false},
		{"Other as Owner", "other@example.com", Owner, false},
	}

	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			got, err := a.IsUserAuthorized(ctx, tc.user, xidAcls, tc.role)
			if err != nil {
				t.Fatalf("Unexpected error: %v", err)
			}
			if got != tc.wantAuthorized {
				t.Errorf("IsUserAuthorized(%s, xidAcls, %v) = %v; want %v", tc.user, tc.role, got, tc.wantAuthorized)
			}
		})
	}
}

func TestIsUserAuthorizedForChart(t *testing.T) {
	a := &Authorizer{}
	ctx := context.Background()

	xidAcls := &xpb.XidAcls{
		Owners:  []*xpb.XidAcls_Role{{Principal: &xpb.XidAcls_Role_User{User: "owner@example.com"}}},
		Writers: []*xpb.XidAcls_Role{{Principal: &xpb.XidAcls_Role_User{User: "writer@example.com"}}},
		Readers: []*xpb.XidAcls_Role{{Principal: &xpb.XidAcls_Role_User{User: "reader@example.com"}}},
	}

	testCases := []struct {
		name           string
		user           string
		wantAuthorized bool
		wantErr        bool
	}{
		{"Owner is authorized", "owner@example.com", true, false},
		{"Writer is authorized", "writer@example.com", true, false},
		{"Reader is authorized", "reader@example.com", true, false},
		{"Other is not authorized", "other@example.com", false, false},
		{"Invalid email returns error", "invalid-email", false, true},
	}

	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			got, err := a.IsUserAuthorizedForChart(ctx, tc.user, xidAcls)
			if (err != nil) != tc.wantErr {
				t.Fatalf("IsUserAuthorizedForChart() error = %v, wantErr %v", err, tc.wantErr)
			}
			if got != tc.wantAuthorized {
				t.Errorf("IsUserAuthorizedForChart(%s, xidAcls) = %v; want %v", tc.user, got, tc.wantAuthorized)
			}
		})
	}
}

func TestIsAuthorized_PrincipalTypes(t *testing.T) {
	a := &Authorizer{}
	ctx := context.Background()

	xidAclsNoAllUsers := &xpb.XidAcls{
		Readers: []*xpb.XidAcls_Role{
			{Principal: &xpb.XidAcls_Role_User{User: "user@example.com"}},
			{Principal: &xpb.XidAcls_Role_Domain{Domain: "example.com"}},
			{Principal: &xpb.XidAcls_Role_ServiceAccount{ServiceAccount: "sa@project.iam.gserviceaccount.com"}},
		},
	}
	xidAclsAllUsers := &xpb.XidAcls{
		Readers: []*xpb.XidAcls_Role{
			{Principal: &xpb.XidAcls_Role_AllAuthenticatedUsers{AllAuthenticatedUsers: true}},
		},
	}

	testCases := []struct {
		name string
		user string
		acls *xpb.XidAcls
		want bool
	}{
		{"Direct User Match", "user@example.com", xidAclsNoAllUsers, true},
		{"Service Account Match", "sa@project.iam.gserviceaccount.com", xidAclsNoAllUsers, true},
		{"Domain Match", "test@example.com", xidAclsNoAllUsers, true},
		{"Domain Match (user with @)", "user@example.com", xidAclsNoAllUsers, true},
		{"All Users Match", "random-user@other-domain.com", xidAclsAllUsers, true},
	}

	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			got, err := a.IsUserAuthorized(ctx, tc.user, tc.acls, Reader)
			if err != nil {
				t.Fatalf("Unexpected error: %v", err)
			}
			if got != tc.want {
				t.Errorf("IsUserAuthorized(%s, xidAcls, %v) = %v; want %v", tc.user, Reader, got, tc.want)
			}
		})
	}

	t.Run("No Match", func(t *testing.T) {
		user := "no-match@another.com"
		got, err := a.IsUserAuthorized(ctx, user, xidAclsNoAllUsers, Reader)
		if err != nil {
			t.Fatalf("Unexpected error: %v", err)
		}
		if got {
			t.Errorf("IsUserAuthorized(%s, xidAclsNoAllUsers, %v) = %v; want %v", user, Reader, got, false)
		}
	})
}

func TestIsAuthorized_CaseInsensitivePrincipals(t *testing.T) {
	a := &Authorizer{}
	ctx := context.Background()

	testCases := []struct {
		name      string
		user      string
		principal *xpb.XidAcls_Role
		want      bool
	}{
		{"mixed-case user ACL, lowercase caller", "first.last@example.com", userRole("First.Last@Example.com"), true},
		{"lowercase user ACL, mixed-case caller", "First.Last@Example.com", userRole("first.last@example.com"), true},
		{"user ACL with whitespace", "user@example.com", userRole(" user@example.com "), true},
		{"mixed-case service account ACL", "sa@project.iam.gserviceaccount.com", saRole("SA@Project.iam.gserviceaccount.com"), true},
		{"mixed-case domain ACL", "user@example.com", domainRole("Example.COM"), true},
		{"mixed-case caller domain", "user@EXAMPLE.com", domainRole("example.com"), true},
		{"domain ACL with whitespace", "user@example.com", domainRole(" example.com "), true},
		{"different user", "other@example.com", userRole("User@Example.com"), false},
		{"different domain", "user@other.com", domainRole("Example.com"), false},
		{"subdomain is not domain", "user@sub.example.com", domainRole("example.com"), false},
		{"kelvin sign ACL does not match k", "kate@corp.com", userRole("\u212Aate@corp.com"), false},
	}

	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			acls := &xpb.XidAcls{Readers: []*xpb.XidAcls_Role{tc.principal}}
			got, err := a.IsUserAuthorized(ctx, tc.user, acls, Reader)
			if err != nil {
				t.Fatalf("IsUserAuthorized(%q) returned unexpected error: %v", tc.user, err)
			}
			if got != tc.want {
				t.Errorf("IsUserAuthorized(%q, %v, Reader) = %v, want %v", tc.user, tc.principal, got, tc.want)
			}
		})
	}
}

func TestIsUserInGroup_CaseInsensitiveCacheKey(t *testing.T) {
	server, responses := NewTestServer()
	defer server.Close()

	a := NewTestAuthorizer(t, 10*time.Minute, 1*time.Minute, server)
	ctx := context.Background()

	responses.lookup["group@example.com"] = "groups/123"
	responses.membership["groups/123:member@example.com"] = true

	if _, err := a.isUserInGroup(ctx, "member@example.com", "group@example.com"); err != nil {
		t.Fatalf("isUserInGroup() returned unexpected error: %v", err)
	}
	atomic.StoreInt64(&responses.apiCalls, 0)

	isMember, err := a.isUserInGroup(ctx, "Member@Example.com", "Group@Example.com")
	if err != nil {
		t.Fatalf("isUserInGroup() returned unexpected error: %v", err)
	}
	if !isMember {
		t.Errorf("isUserInGroup(mixed case) = false, want true from cache")
	}
	if calls := atomic.LoadInt64(&responses.apiCalls); calls != 0 {
		t.Errorf("isUserInGroup(mixed case) made %d API calls, want 0 (cache hit)", calls)
	}
}

func TestIsUserInGroup_MixedCaseCacheMissQueriesCanonicalEmails(t *testing.T) {
	server, responses := NewTestServer()
	defer server.Close()

	a := NewTestAuthorizer(t, 10*time.Minute, 1*time.Minute, server)
	ctx := context.Background()

	// The mock server matches lookups and memberships exactly, so a hit proves that the API was
	// queried with canonical (lowercase) principals.
	responses.lookup["group@example.com"] = "groups/123"
	responses.membership["groups/123:member@example.com"] = true

	isMember, err := a.isUserInGroup(ctx, "Member@Example.com", "Group@Example.com")
	if err != nil {
		t.Fatalf("isUserInGroup() returned unexpected error: %v", err)
	}
	if !isMember {
		t.Errorf("isUserInGroup(mixed case, cache miss) = false, want true")
	}
}

func TestIsUserInGroup_CachingAndAPI(t *testing.T) {
	server, responses := NewTestServer()
	defer server.Close()

	a := NewTestAuthorizer(t, 10*time.Minute, 1*time.Minute, server)
	ctx := context.Background()

	userEmail := "member@example.com"
	groupEmail := "group@example.com"
	groupName := "groups/12345"
	membershipKey := groupName + ":" + userEmail

	responses.lookup[groupEmail] = groupName
	responses.membership[membershipKey] = true

	userEmail2 := "not-member@example.com"
	membershipKey2 := groupName + ":" + userEmail2
	responses.membership[membershipKey2] = false

	t.Run("Cache Miss", func(t *testing.T) {
		atomic.StoreInt64(&responses.apiCalls, 0)

		isMember, err := a.isUserInGroup(ctx, userEmail, groupEmail)
		if err != nil {
			t.Fatalf("Unexpected error: %v", err)
		}
		if !isMember {
			t.Errorf("isUserInGroup(%s, %s) = %v, want %v", userEmail, groupEmail, isMember, true)
		}
		if calls := atomic.LoadInt64(&responses.apiCalls); calls != 2 {
			t.Errorf("Expected 2 API calls for cache miss, got %d", calls)
		}
	})

	t.Run("Cache Hit", func(t *testing.T) {
		atomic.StoreInt64(&responses.apiCalls, 0)

		isMember, err := a.isUserInGroup(ctx, userEmail, groupEmail)
		if err != nil {
			t.Fatalf("Unexpected error: %v", err)
		}
		if !isMember {
			t.Errorf("isUserInGroup(%s, %s) = %v, want %v", userEmail, groupEmail, isMember, true)
		}
		if calls := atomic.LoadInt64(&responses.apiCalls); calls != 0 {
			t.Errorf("Expected 0 API calls for cache hit, got %d", calls)
		}
	})

	t.Run("Cache Key Uniqueness (User)", func(t *testing.T) {
		atomic.StoreInt64(&responses.apiCalls, 0)

		isMember, err := a.isUserInGroup(ctx, userEmail2, groupEmail)
		if err != nil {
			t.Fatalf("Unexpected error: %v", err)
		}
		if isMember {
			t.Errorf("isUserInGroup(%s, %s) = %v, want %v", userEmail2, groupEmail, isMember, false)
		}
		if calls := atomic.LoadInt64(&responses.apiCalls); calls != 2 {
			t.Errorf("Expected 2 API calls for new user, got %d", calls)
		}
		_, _ = a.isUserInGroup(ctx, userEmail2, groupEmail)
		if calls := atomic.LoadInt64(&responses.apiCalls); calls != 2 {
			t.Errorf("Expected 0 new API calls for subsequent hit, got %d", atomic.LoadInt64(&responses.apiCalls)-2)
		}
	})

	t.Run("Cache Expiration", func(t *testing.T) {
		shortTTLAuthorizer := NewTestAuthorizer(t, 20*time.Millisecond, 2*time.Millisecond, server)
		atomic.StoreInt64(&responses.apiCalls, 0)

		_, err := shortTTLAuthorizer.isUserInGroup(ctx, userEmail, groupEmail)
		if err != nil {
			t.Fatal(err)
		}
		if calls := atomic.LoadInt64(&responses.apiCalls); calls != 2 {
			t.Errorf("Expected 2 API calls for first miss, got %d", calls)
		}

		_, err = shortTTLAuthorizer.isUserInGroup(ctx, userEmail, groupEmail)
		if err != nil {
			t.Fatal(err)
		}
		if calls := atomic.LoadInt64(&responses.apiCalls); calls != 2 {
			t.Errorf("Expected 0 new API calls for cache hit, got %d", atomic.LoadInt64(&responses.apiCalls)-2)
		}

		time.Sleep(30 * time.Millisecond)

		_, err = shortTTLAuthorizer.isUserInGroup(ctx, userEmail, groupEmail)
		if err != nil {
			t.Fatal(err)
		}
		if calls := atomic.LoadInt64(&responses.apiCalls); calls != 4 {
			t.Errorf("Expected 2 new API calls after expiration, got %d total", calls)
		}
	})
}

func TestIsUserInGroup_Concurrency(t *testing.T) {
	server, responses := NewTestServer()
	defer server.Close()

	a := NewTestAuthorizer(t, 10*time.Minute, 1*time.Minute, server)
	ctx := context.Background()

	user := "user@example.com"
	group := "group@example.com"
	responses.lookup[group] = "groups/123"
	responses.membership["groups/123:"+user] = true

	atomic.StoreInt64(&responses.apiCalls, 0)

	numGoroutines := 100
	var wg sync.WaitGroup
	wg.Add(numGoroutines)

	startGate := make(chan struct{})

	for i := 0; i < numGoroutines; i++ {
		go func() {
			defer wg.Done()
			<-startGate
			isMember, err := a.isUserInGroup(ctx, user, group)
			if err != nil {
				t.Errorf("Goroutine failed: %v", err)
			}
			if !isMember {
				t.Errorf("isUserInGroup(%s, %s) = %v, want %v", user, group, isMember, true)
			}
		}()
	}

	close(startGate)
	wg.Wait()

	if calls := atomic.LoadInt64(&responses.apiCalls); calls != 2 {
		t.Errorf("Expected exactly 2 API calls (one miss) for %d concurrent requests, got %d", numGoroutines, calls)
	}
}

func TestIsUserInGroup_APIErrors(t *testing.T) {
	server, responses := NewTestServer()
	defer server.Close()

	a := NewTestAuthorizer(t, 10*time.Minute, 1*time.Minute, server)
	ctx := context.Background()

	t.Run("Lookup Fails", func(t *testing.T) {
		userEmail := "user@example.com"
		groupEmail := "unknown-group@example.com"
		cacheKey := userEmail + ":" + groupEmail

		atomic.StoreInt64(&responses.apiCalls, 0)

		// First call: API error occurs
		isMember, err := a.isUserInGroup(ctx, userEmail, groupEmail)
		if err == nil {
			t.Error("Expected an error for unknown group, got nil")
		}
		if isMember {
			t.Errorf("isUserInGroup(%s, %s) = %v, want %v on error", userEmail, groupEmail, isMember, false)
		}
		if calls := atomic.LoadInt64(&responses.apiCalls); calls != 1 {
			t.Errorf("Expected 1 API call for Lookup failure, got %d", calls)
		}

		// Check if error is cached
		entry, found := a.groupCache[cacheKey]
		if !found {
			t.Fatal("Error result should have been cached, but wasn't")
		}
		if entry.err == nil {
			t.Error("Cached entry did not store the error")
		}

		// Second call: Should hit cache
		atomic.StoreInt64(&responses.apiCalls, 0)
		isMember, err = a.isUserInGroup(ctx, userEmail, groupEmail)
		if err == nil {
			t.Error("Expected a cached error, got nil")
		}
		if isMember {
			t.Errorf("isUserInGroup(%s, %s) = %v, want %v on cached error", userEmail, groupEmail, isMember, false)
		}
		if calls := atomic.LoadInt64(&responses.apiCalls); calls != 0 {
			t.Errorf("Expected 0 API calls for cached error, got %d", calls)
		}
	})

	t.Run("CheckMembership Fails", func(t *testing.T) {
		groupEmail := "failing-group@example.com"
		groupName := "groups/fail"
		userEmail := "user@example.com"
		cacheKey := userEmail + ":" + groupEmail

		responses.lookup[groupEmail] = groupName
		path := fmt.Sprintf("/v1beta1/%s/memberships:checkTransitiveMembership", groupName)
		responses.httpErr[path] = http.StatusInternalServerError
		defer delete(responses.httpErr, path)

		atomic.StoreInt64(&responses.apiCalls, 0)

		// First call: API error occurs
		isMember, err := a.isUserInGroup(ctx, userEmail, groupEmail)
		if err == nil {
			t.Error("Expected an error for CheckMembership failure, got nil")
		}
		if isMember {
			t.Errorf("isUserInGroup(%s, %s) = %v, want %v on error", userEmail, groupEmail, isMember, false)
		}
		if calls := atomic.LoadInt64(&responses.apiCalls); calls != 2 {
			t.Errorf("Expected 2 API calls (Lookup + CheckMembership), got %d", calls)
		}

		// Check if error is cached
		entry, found := a.groupCache[cacheKey]
		if !found {
			t.Fatal("Error result should have been cached, but wasn't")
		}
		if entry.err == nil {
			t.Error("Cached entry did not store the error")
		}

		// Second call: Should hit cache
		atomic.StoreInt64(&responses.apiCalls, 0)
		isMember, err = a.isUserInGroup(ctx, userEmail, groupEmail)
		if err == nil {
			t.Error("Expected a cached error, got nil")
		}
		if isMember {
			t.Errorf("isUserInGroup(%s, %s) = %v, want %v on cached error", userEmail, groupEmail, isMember, false)
		}
		if calls := atomic.LoadInt64(&responses.apiCalls); calls != 0 {
			t.Errorf("Expected 0 API calls for cached error, got %d", calls)
		}
	})
}

func TestIsPrincipalInList_GroupErrorResiliency(t *testing.T) {
	server, responses := NewTestServer()
	defer server.Close()

	a := NewTestAuthorizer(t, 10*time.Minute, 1*time.Minute, server)
	ctx := context.Background()

	failingGroup := "failing-group@example.com"
	goodUser := "good-user@example.com"

	responses.lookup[failingGroup] = "groups/fail"
	path := "/v1beta1/groups/fail/memberships:checkTransitiveMembership"
	responses.httpErr[path] = http.StatusBadGateway

	xidAcls := &xpb.XidAcls{
		Readers: []*xpb.XidAcls_Role{
			{Principal: &xpb.XidAcls_Role_Group{Group: failingGroup}},
			{Principal: &xpb.XidAcls_Role_User{User: goodUser}},
		},
	}

	authorized, err := a.IsUserAuthorized(ctx, goodUser, xidAcls, Reader)
	if err != nil {
		t.Fatalf("IsAuthorized returned an error: %v", err)
	}
	if !authorized {
		t.Errorf("IsUserAuthorized(%s, xidAcls, %v) = %v, want %v", goodUser, Reader, authorized, true)
	}
}

func TestIsUserAuthorized_NilIDService(t *testing.T) {
	a, err := NewAuthorizer(AuthorizerParams{
		IDService:     nil,
		CacheTTL:      10 * time.Minute,
		CacheErrorTTL: time.Minute,
		IAPIssuer:     DefaultIAPIssuer,
		Admission:     AdmitAll(),
	})
	if err != nil {
		t.Fatalf("NewAuthorizer() failed: %v", err)
	}

	xidAcls := &xpb.XidAcls{
		Readers: []*xpb.XidAcls_Role{
			{Principal: &xpb.XidAcls_Role_Group{Group: "group@example.com"}},
			{Principal: &xpb.XidAcls_Role_User{User: "direct@example.com"}},
		},
	}

	gotGroup, err := a.IsUserAuthorized(t.Context(), "other@example.com", xidAcls, Reader)
	if err != nil {
		t.Fatalf("IsUserAuthorized() error = %v, want nil", err)
	}
	if gotGroup {
		t.Error("IsUserAuthorized() = true for group ACL when IDService is nil, want false")
	}

	gotDirect, err := a.IsUserAuthorized(t.Context(), "direct@example.com", xidAcls, Reader)
	if err != nil {
		t.Fatalf("IsUserAuthorized() error = %v, want nil", err)
	}
	if !gotDirect {
		t.Error("IsUserAuthorized() = false for direct user ACL when IDService is nil, want true")
	}

	isMember, err := a.isUserInGroup(t.Context(), "other@example.com", "group@example.com")
	if err != nil {
		t.Fatalf("isUserInGroup() error = %v, want nil", err)
	}
	if isMember {
		t.Error("isUserInGroup() = true when IDService is nil, want false")
	}
}
