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

package jwkstest

import (
	"testing"

	"xmanager_cloud/pkg/auth/jwks"
)

func TestSignerAndServer(t *testing.T) {
	signer := NewSigner(t, "kid-1")
	srv, fetched := NewServer(t, signer, "/keys", "/other")

	tok := signer.Sign(t, srv.URL, "aud-1", "alice@example.com")
	v := jwks.NewValidator(jwks.ValidatorConfig{
		JWKSURL:          srv.URL + "/keys",
		ExpectedIssuer:   srv.URL,
		AllowedAudiences: []string{"aud-1"},
	})
	claims, err := v.ValidateClaims(t.Context(), tok, "aud-1")
	if err != nil {
		t.Fatalf("ValidateClaims() error = %v", err)
	}
	verified, ok := claims.EmailVerified.(bool)
	if claims.Email != "alice@example.com" || !ok || !verified {
		t.Errorf("claims = %+v, want verified alice@example.com", claims)
	}
	if !fetched["/keys"].Load() || fetched["/other"].Load() {
		t.Errorf("fetched = {/keys:%v, /other:%v}, want {true, false}", fetched["/keys"].Load(), fetched["/other"].Load())
	}
}
