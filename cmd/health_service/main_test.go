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

package main

import (
	"os"
	"path/filepath"
	"testing"

	"google.golang.org/grpc/metadata"

	"xmanager_cloud/internal/auth"
	"xmanager_cloud/pkg/auth/jwks/jwkstest"
	"xmanager_cloud/pkg/auth/oauth2"
)

func TestInitAuthorizer_SecretlessAndJWKS(t *testing.T) {
	dummyADC := filepath.Join(t.TempDir(), "dummy-credentials.json")
	if err := os.WriteFile(dummyADC, []byte(`{"type": "service_account", "project_id": "dummy"}`), 0o600); err != nil {
		t.Fatalf("failed to write dummy ADC file: %v", err)
	}
	t.Setenv("GOOGLE_APPLICATION_CREDENTIALS", dummyADC)

	t.Run("fails in prod auth mode without valid ADC", func(t *testing.T) {
		_, err := initAuthorizer(t.Context(), &Config{IAPIssuer: auth.DefaultIAPIssuer}, oauth2.Config{
			ClientID: "prod-client",
		}, auth.AdmitAll())
		if err == nil {
			t.Fatal("initAuthorizer() expected error in prod auth mode without valid ADC, got nil")
		}
	})

	t.Run("succeeds in non-prod auth mode without valid ADC", func(t *testing.T) {
		authorizer, err := initAuthorizer(t.Context(), &Config{IAPIssuer: auth.DefaultIAPIssuer}, oauth2.Config{
			MockAuth: true,
		}, auth.AdmitAll())
		if err != nil {
			t.Fatalf("initAuthorizer() unexpected error in non-prod mode: %v", err)
		}
		if authorizer == nil {
			t.Fatal("initAuthorizer() returned nil authorizer")
		}
	})

	signer := jwkstest.NewSigner(t, "test-kid")

	t.Run("wires custom IAPIssuer and JWKS validator", func(t *testing.T) {
		srv, fetched := jwkstest.NewServer(t, signer, "/keys", "/custom-jwks")
		issuer := srv.URL
		const clientID = "dex-client-id"
		for _, tc := range []struct {
			name      string
			jwksURL   string
			wantPath  string
			otherPath string
		}{
			{name: "explicit JWKSURL overrides OIDCIssuerURL", jwksURL: issuer + "/custom-jwks", wantPath: "/custom-jwks", otherPath: "/keys"},
			{name: "OIDCIssuerURL fallback", jwksURL: "", wantPath: "/keys", otherPath: "/custom-jwks"},
		} {
			t.Run(tc.name, func(t *testing.T) {
				fetched["/keys"].Store(false)
				fetched["/custom-jwks"].Store(false)
				authorizer, err := initAuthorizer(t.Context(), &Config{
					IAPIssuer: issuer,
					JWKSURL:   tc.jwksURL,
				}, oauth2.Config{
					ClientID:      clientID,
					OIDCIssuerURL: issuer + "/",
				}, auth.AdmitAll())
				if err != nil {
					t.Fatalf("initAuthorizer() unexpected error: %v", err)
				}
				ctx := metadata.NewIncomingContext(t.Context(), metadata.Pairs("authorization", "Bearer "+signer.Sign(t, issuer, clientID, "dex-user@example.com")))
				email, _, err := authorizer.AuthenticateUserFromContext(ctx)
				if err != nil {
					t.Fatalf("AuthenticateUserFromContext() error = %v, want nil", err)
				}
				if email != "dex-user@example.com" {
					t.Errorf("AuthenticateUserFromContext() email = %q, want %q", email, "dex-user@example.com")
				}
				if !fetched[tc.wantPath].Load() {
					t.Errorf("expected JWKS fetch at %s", tc.wantPath)
				}
				if fetched[tc.otherPath].Load() {
					t.Errorf("unexpected JWKS fetch at %s", tc.otherPath)
				}
			})
		}
	})

	t.Run("skips JWKS validator when no allowed audiences are configured", func(t *testing.T) {
		srv, fetched := jwkstest.NewServer(t, signer, "/keys")
		authorizer, err := initAuthorizer(t.Context(), &Config{
			IAPIssuer: srv.URL,
			JWKSURL:   srv.URL + "/keys",
		}, oauth2.Config{
			MockAuth:      true,
			OIDCIssuerURL: srv.URL,
		}, auth.AdmitAll())
		if err != nil {
			t.Fatalf("initAuthorizer() unexpected error: %v", err)
		}
		ctx := metadata.NewIncomingContext(t.Context(), metadata.Pairs("authorization", "Bearer "+signer.Sign(t, srv.URL, "some-client", "dex-user@example.com")))
		if _, _, err := authorizer.AuthenticateUserFromContext(ctx); err == nil {
			t.Fatal("AuthenticateUserFromContext() expected error with no JWKS validator, got nil")
		}
		if fetched["/keys"].Load() {
			t.Error("unexpected JWKS fetch when no allowed audiences are configured")
		}
	})
}
