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
	"os"
	"path/filepath"
	"testing"
	"time"

	"google.golang.org/api/option"
	"google.golang.org/grpc/metadata"

	"xmanager_cloud/pkg/auth/jwks/jwkstest"
)

func TestNewAuthorizer(t *testing.T) {
	baseParams := func() AuthorizerParams {
		return AuthorizerParams{
			CacheTTL:      10 * time.Minute,
			CacheErrorTTL: time.Minute,
			IAPAudiences:  []string{"aud1", "aud2"},
			IAPIssuer:     "https://issuer.com",
			Admission:     AdmitAll(),
		}
	}
	tests := []struct {
		name    string
		mutate  func(*AuthorizerParams)
		wantErr bool
	}{
		{name: "valid parameters"},
		{name: "empty IAP issuer", mutate: func(p *AuthorizerParams) { p.IAPIssuer = "" }, wantErr: true},
		{name: "empty IAP audience", mutate: func(p *AuthorizerParams) { p.IAPAudiences = []string{"aud1", ""} }, wantErr: true},
		{name: "missing admission", mutate: func(p *AuthorizerParams) { p.Admission = nil }, wantErr: true},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			p := baseParams()
			if tt.mutate != nil {
				tt.mutate(&p)
			}
			got, err := NewAuthorizer(p)
			if (err != nil) != tt.wantErr {
				t.Fatalf("NewAuthorizer() error = %v, wantErr %v", err, tt.wantErr)
			}
			if !tt.wantErr && got.admission == nil {
				t.Error("NewAuthorizer() did not install the admission checker")
			}
		})
	}
}

func TestNewCloudIdentityService(t *testing.T) {
	dummyADC := filepath.Join(t.TempDir(), "dummy-credentials.json")
	if err := os.WriteFile(dummyADC, []byte(`{"type": "service_account", "project_id": "dummy"}`), 0o600); err != nil {
		t.Fatalf("failed to write dummy ADC file: %v", err)
	}

	tests := []struct {
		name     string
		optional bool
		wantErr  bool
	}{
		{
			name:     "fails when optional is false and credentials are invalid",
			optional: false,
			wantErr:  true,
		},
		{
			name:     "returns nil without error when optional is true and credentials are invalid",
			optional: true,
			wantErr:  false,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			svc, err := NewCloudIdentityService(t.Context(), tt.optional, option.WithCredentialsFile(dummyADC))
			if (err != nil) != tt.wantErr {
				t.Fatalf("NewCloudIdentityService() error = %v, wantErr %v", err, tt.wantErr)
			}
			if svc != nil {
				t.Errorf("NewCloudIdentityService() = %v, want nil", svc)
			}
		})
	}
}

func TestAuthorizer_ConfigureJWKSValidator(t *testing.T) {
	signer := jwkstest.NewSigner(t, "test-kid")
	srv, fetched := jwkstest.NewServer(t, signer, "/keys")

	tests := []struct {
		name      string
		jwksURL   string
		audiences []string
		wantSet   bool
		wantFetch bool
		wantErr   bool
	}{
		{name: "empty jwksURL leaves validator unset", jwksURL: "", audiences: []string{"aud-1"}, wantErr: true},
		{name: "empty audiences skips validator and avoids JWKS fetch", jwksURL: srv.URL + "/keys", audiences: nil, wantErr: true},
		{name: "valid jwksURL and audiences validates signed JWT", jwksURL: srv.URL + "/keys", audiences: []string{"aud-1"}, wantSet: true, wantFetch: true},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			fetched["/keys"].Store(false)
			a, err := NewAuthorizer(AuthorizerParams{
				CacheTTL:      time.Minute,
				CacheErrorTTL: time.Minute,
				IAPAudiences:  tt.audiences,
				IAPIssuer:     srv.URL,
				Admission:     AdmitAll(),
			})
			if err != nil {
				t.Fatalf("NewAuthorizer() error = %v", err)
			}
			a.ConfigureJWKSValidator(t.Context(), tt.jwksURL, srv.URL, tt.audiences)
			if (a.jwksValidator != nil) != tt.wantSet {
				t.Fatalf("jwksValidator set = %v, want %v", a.jwksValidator != nil, tt.wantSet)
			}
			ctx := metadata.NewIncomingContext(t.Context(), metadata.Pairs("authorization", "Bearer "+signer.Sign(t, srv.URL, "aud-1", "user@example.com")))
			_, _, err = a.AuthenticateUserFromContext(ctx)
			if (err != nil) != tt.wantErr {
				t.Fatalf("AuthenticateUserFromContext() error = %v, wantErr %v", err, tt.wantErr)
			}
			if fetched["/keys"].Load() != tt.wantFetch {
				t.Errorf("JWKS endpoint fetched = %v, want %v", fetched["/keys"].Load(), tt.wantFetch)
			}
		})
	}
}
