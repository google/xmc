// Copyright 2026 Google LLC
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

package placeholder

import (
	"errors"
	"math"
	"testing"

	"github.com/google/go-cmp/cmp"
	structpb "google.golang.org/protobuf/types/known/structpb"
)

func TestContains(t *testing.T) {
	tests := []struct {
		name string
		in   string
		want bool
	}{
		{name: "empty", in: "", want: false},
		{name: "plain", in: "--lr=0.1", want: false},
		{name: "shell variable", in: "${HOME}/data", want: false},
		{name: "namespace without dot", in: "${trial}", want: false},
		{name: "trial", in: "--lr=${trial.lr}", want: true},
		{name: "malformed trial", in: "--lr=${trial.lr", want: true},
		{name: "input", in: "${input.data}", want: true},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := Contains(tt.in); got != tt.want {
				t.Errorf("Contains(%q) = %v, want %v", tt.in, got, tt.want)
			}
		})
	}
}

func TestReferences(t *testing.T) {
	tests := []struct {
		name    string
		in      string
		want    []Reference
		wantErr bool
	}{
		{name: "empty", in: "", want: []Reference{}},
		{name: "no placeholders", in: "--lr=0.1 ${HOME} $trial.lr", want: []Reference{}},
		{name: "single", in: "--lr=${trial.lr}", want: []Reference{{Trial, "lr"}}},
		{
			name: "multiple and id charset",
			in:   "${trial.a}-${trial._b.c-d}${input.data}",
			want: []Reference{{Trial, "a"}, {Trial, "_b.c-d"}, {Input, "data"}},
		},
		{name: "unknown namespace passes through", in: "${env.X}${trial.x}", want: []Reference{{Trial, "x"}}},
		{name: "placeholder inside outer braces", in: "${${trial.lr}}", want: []Reference{{Trial, "lr"}}},
		{name: "multibyte around placeholder", in: "日本${trial.lr}語", want: []Reference{{Trial, "lr"}}},
		{name: "empty name", in: "${trial.}", wantErr: true},
		{name: "unterminated", in: "--lr=${trial.lr", wantErr: true},
		{name: "nested braces", in: "${trial.${x}}", wantErr: true},
		{name: "name starts with digit", in: "${trial.1lr}", wantErr: true},
		{name: "multibyte name", in: "${trial.lé}", wantErr: true},
		{name: "space in name", in: "${trial.l r}", wantErr: true},
		{name: "empty input name", in: "${input.}", wantErr: true},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got, err := References(tt.in)
			if tt.wantErr {
				if !errors.Is(err, ErrMalformed) {
					t.Fatalf("References(%q) error = %v, want ErrMalformed", tt.in, err)
				}
				return
			}
			if err != nil {
				t.Fatalf("References(%q) unexpected error: %v", tt.in, err)
			}
			if diff := cmp.Diff(tt.want, got); diff != "" {
				t.Errorf("References(%q) mismatch (-want +got):\n%s", tt.in, diff)
			}
		})
	}
}

func TestFormatValue(t *testing.T) {
	tests := []struct {
		name    string
		in      *structpb.Value
		want    string
		wantErr bool
	}{
		{name: "integral double", in: structpb.NewNumberValue(32), want: "32"},
		{name: "large integral double", in: structpb.NewNumberValue(1e6), want: "1000000"},
		{name: "negative integral", in: structpb.NewNumberValue(-4), want: "-4"},
		{name: "zero", in: structpb.NewNumberValue(0), want: "0"},
		{name: "fraction", in: structpb.NewNumberValue(0.25), want: "0.25"},
		{name: "small fraction", in: structpb.NewNumberValue(1e-5), want: "1e-05"},
		{name: "beyond int64", in: structpb.NewNumberValue(1e20), want: "1e+20"},
		{name: "infinity", in: structpb.NewNumberValue(math.Inf(1)), want: "+Inf"},
		{name: "string verbatim", in: structpb.NewStringValue("adam w/ 日本"), want: "adam w/ 日本"},
		{name: "bool", in: structpb.NewBoolValue(true), want: "true"},
		{name: "null", in: structpb.NewNullValue(), wantErr: true},
		{name: "nil", in: nil, wantErr: true},
		{name: "list", in: structpb.NewListValue(&structpb.ListValue{}), wantErr: true},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got, err := FormatValue(tt.in)
			if (err != nil) != tt.wantErr {
				t.Fatalf("FormatValue() error = %v, wantErr %v", err, tt.wantErr)
			}
			if got != tt.want {
				t.Errorf("FormatValue() = %q, want %q", got, tt.want)
			}
		})
	}
}

func TestSubstitute(t *testing.T) {
	params, err := structpb.NewStruct(map[string]any{"lr": 0.001, "max_len": 1024.0, "opt": "adam", "flag": false})
	if err != nil {
		t.Fatalf("structpb.NewStruct() failed: %v", err)
	}
	tests := []struct {
		name    string
		in      string
		want    string
		wantErr bool
	}{
		{name: "empty", in: "", want: ""},
		{name: "no placeholders", in: "--x=${HOME}", want: "--x=${HOME}"},
		{name: "number", in: "--learning_rate=${trial.lr}", want: "--learning_rate=0.001"},
		{name: "integral", in: "--max_len=${trial.max_len}", want: "--max_len=1024"},
		{
			name: "multiple with pass-through",
			in:   "${trial.opt}:${trial.flag}:${env.X}:${trial.max_len}",
			want: "adam:false:${env.X}:1024",
		},
		{name: "multibyte", in: "日本${trial.opt}語", want: "日本adam語"},
		{name: "unknown parameter", in: "${trial.missing}", wantErr: true},
		{name: "input reserved", in: "${input.data}", wantErr: true},
		{name: "malformed", in: "${trial.lr", wantErr: true},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got, err := Substitute(tt.in, params)
			if (err != nil) != tt.wantErr {
				t.Fatalf("Substitute(%q) error = %v, wantErr %v", tt.in, err, tt.wantErr)
			}
			if got != tt.want && !tt.wantErr {
				t.Errorf("Substitute(%q) = %q, want %q", tt.in, got, tt.want)
			}
		})
	}
}

func TestSubstituteUnsupportedValue(t *testing.T) {
	params := &structpb.Struct{Fields: map[string]*structpb.Value{"x": structpb.NewNullValue()}}
	if _, err := Substitute("${trial.x}", params); err == nil {
		t.Error("Substitute() with a null value succeeded, want error")
	}
}
