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

// Package placeholder parses and substitutes the study trial placeholders of a trial template:
// `${trial.<parameter_id>}` references a trial parameter and `${input.<name>}` is reserved for
// future inputs. Any other `${...}` text is not a placeholder and passes through unchanged, so
// shell and config interpolation syntax keeps working.
package placeholder

import (
	"errors"
	"fmt"
	"math"
	"regexp"
	"strconv"
	"strings"

	structpb "google.golang.org/protobuf/types/known/structpb"
)

// Namespace is the namespace of a placeholder, the text between `${` and the first dot.
type Namespace string

const (
	// Trial references a parameter of the trial, as `${trial.<parameter_id>}`.
	Trial Namespace = "trial"
	// Input is reserved for future inputs, as `${input.<name>}`.
	Input Namespace = "input"
)

// ErrMalformed reports a placeholder that is unterminated or has an invalid name.
var ErrMalformed = errors.New("malformed placeholder")

// nameRegex matches placeholder names. It is the study parameter ID charset.
var nameRegex = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_.-]*$`)

// namespaces lists the placeholder namespaces in matching order.
var namespaces = []Namespace{Trial, Input}

// Reference is a placeholder found in a string.
type Reference struct {
	// Namespace is the placeholder namespace.
	Namespace Namespace
	// Name is the text after the namespace dot, for example a parameter ID.
	Name string
}

// token is a parsed placeholder with its byte span in the source string.
type token struct {
	ref        Reference
	start, end int
}

// Contains reports whether s contains the opening text of a placeholder (`${trial.` or
// `${input.`), even a malformed one. Use it to reject placeholders where they are not allowed.
func Contains(s string) bool {
	for _, ns := range namespaces {
		if strings.Contains(s, opening(ns)) {
			return true
		}
	}
	return false
}

// References returns the placeholders of s in order of appearance. It fails with ErrMalformed
// when a placeholder is unterminated or has an invalid name.
func References(s string) ([]Reference, error) {
	tokens, err := parse(s)
	if err != nil {
		return nil, err
	}
	refs := make([]Reference, 0, len(tokens))
	for _, t := range tokens {
		refs = append(refs, t.ref)
	}
	return refs, nil
}

// Substitute replaces every `${trial.<id>}` placeholder of s with the formatted value of
// parameter id in params. It fails on malformed placeholders, unknown parameters, `${input.*}`
// placeholders, and values that FormatValue rejects.
func Substitute(s string, params *structpb.Struct) (string, error) {
	tokens, err := parse(s)
	if err != nil || len(tokens) == 0 {
		return s, err
	}
	var b strings.Builder
	last := 0
	for _, t := range tokens {
		value, err := lookup(t.ref, params)
		if err != nil {
			return "", err
		}
		b.WriteString(s[last:t.start])
		b.WriteString(value)
		last = t.end
	}
	b.WriteString(s[last:])
	return b.String(), nil
}

// FormatValue renders a trial parameter value as argument text. Integral numbers have no
// fractional part or exponent (32, 1000000), other numbers use the shortest exact representation,
// strings are verbatim and booleans are true or false.
func FormatValue(v *structpb.Value) (string, error) {
	switch k := v.GetKind().(type) {
	case *structpb.Value_NumberValue:
		return formatNumber(k.NumberValue), nil
	case *structpb.Value_StringValue:
		return k.StringValue, nil
	case *structpb.Value_BoolValue:
		return strconv.FormatBool(k.BoolValue), nil
	default:
		return "", fmt.Errorf("unsupported parameter value kind %T", v.GetKind())
	}
}

// formatNumber renders integral values that fit in an int64 as integers, and others with 'g'.
func formatNumber(n float64) string {
	if n == math.Trunc(n) && math.Abs(n) < math.MaxInt64 {
		return strconv.FormatInt(int64(n), 10)
	}
	return strconv.FormatFloat(n, 'g', -1, 64)
}

// lookup returns the formatted value that ref stands for.
func lookup(ref Reference, params *structpb.Struct) (string, error) {
	if ref.Namespace != Trial {
		return "", fmt.Errorf("placeholder ${%s.%s} is reserved and not supported yet", ref.Namespace, ref.Name)
	}
	value, ok := params.GetFields()[ref.Name]
	if !ok {
		return "", fmt.Errorf("placeholder ${trial.%s} references an unknown trial parameter", ref.Name)
	}
	formatted, err := FormatValue(value)
	if err != nil {
		return "", fmt.Errorf("placeholder ${trial.%s}: %w", ref.Name, err)
	}
	return formatted, nil
}

// parse returns the placeholder tokens of s in order.
func parse(s string) ([]token, error) {
	var tokens []token
	for pos := 0; pos < len(s); {
		i := strings.Index(s[pos:], "${")
		if i < 0 {
			break
		}
		start := pos + i
		t, ok, err := parseAt(s, start)
		if err != nil {
			return nil, err
		}
		if !ok {
			pos = start + len("${")
			continue
		}
		tokens = append(tokens, t)
		pos = t.end
	}
	return tokens, nil
}

// parseAt parses the placeholder that starts at s[start:], which begins with `${`. It reports
// false when the text is not a placeholder because its namespace is unknown.
func parseAt(s string, start int) (token, bool, error) {
	for _, ns := range namespaces {
		if !strings.HasPrefix(s[start:], opening(ns)) {
			continue
		}
		nameStart := start + len(opening(ns))
		closing := strings.IndexByte(s[nameStart:], '}')
		if closing < 0 {
			return token{}, false, fmt.Errorf("%w: unterminated %q", ErrMalformed, s[start:])
		}
		name := s[nameStart : nameStart+closing]
		if !nameRegex.MatchString(name) {
			return token{}, false, fmt.Errorf("%w: invalid name %q in %q, names must match %s", ErrMalformed, name, s, nameRegex)
		}
		return token{ref: Reference{Namespace: ns, Name: name}, start: start, end: nameStart + closing + 1}, true, nil
	}
	return token{}, false, nil
}

// opening returns the text that opens a placeholder of namespace ns.
func opening(ns Namespace) string {
	return "${" + string(ns) + "."
}
