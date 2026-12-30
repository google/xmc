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

package actuationerrors

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"syscall"
	"testing"

	"github.com/jackc/pgx/v5/pgconn"
	"google.golang.org/api/googleapi"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/util/validation/field"
	"xmanager_cloud/internal/grpcerr"
)

type mockTimeoutErr struct{ active bool }

func (m mockTimeoutErr) Error() string   { return "mock timeout" }
func (m mockTimeoutErr) Timeout() bool   { return m.active }
func (m mockTimeoutErr) Temporary() bool { return m.active }

type mockStatusCodeErr struct{ code int }

func (m mockStatusCodeErr) Error() string   { return fmt.Sprintf("status code %d", m.code) }
func (m mockStatusCodeErr) StatusCode() int { return m.code }

type mockHTTPStatusCodeErr struct{ code int }

func (m mockHTTPStatusCodeErr) Error() string       { return fmt.Sprintf("http status code %d", m.code) }
func (m mockHTTPStatusCodeErr) HTTPStatusCode() int { return m.code }

func TestIsRetryable(t *testing.T) {
	gr := schema.GroupResource{Group: "test", Resource: "test"}
	testCases := []struct {
		name string
		err  error
		want bool
	}{
		{name: "nil_error", err: nil, want: false},
		{name: "unknown_error", err: errors.New("unknown error"), want: false},

		// Context and network errors.
		{name: "context_deadline_exceeded", err: context.DeadlineExceeded, want: true},
		{name: "wrapped_context_deadline_exceeded", err: fmt.Errorf("timeout: %w", context.DeadlineExceeded), want: true},
		{name: "context_canceled_not_retryable", err: context.Canceled, want: false},
		{name: "io_eof", err: fmt.Errorf("conn closed: %w", io.EOF), want: true},
		{name: "io_unexpected_eof", err: io.ErrUnexpectedEOF, want: true},
		{name: "econnreset", err: fmt.Errorf("reset: %w", syscall.ECONNRESET), want: true},
		{name: "econnrefused", err: fmt.Errorf("refused: %w", syscall.ECONNREFUSED), want: true},
		{name: "active_timeout_interface", err: mockTimeoutErr{active: true}, want: true},
		{name: "inactive_timeout_interface", err: mockTimeoutErr{active: false}, want: false},

		// HTTP and Google API errors.
		{name: "googleapi_429", err: &googleapi.Error{Code: http.StatusTooManyRequests}, want: true},
		{name: "googleapi_500", err: &googleapi.Error{Code: http.StatusInternalServerError}, want: true},
		{name: "googleapi_502", err: &googleapi.Error{Code: http.StatusBadGateway}, want: true},
		{name: "googleapi_503", err: &googleapi.Error{Code: http.StatusServiceUnavailable}, want: true},
		{name: "googleapi_504", err: &googleapi.Error{Code: http.StatusGatewayTimeout}, want: true},
		{name: "googleapi_400", err: &googleapi.Error{Code: http.StatusBadRequest}, want: false},
		{name: "googleapi_404", err: &googleapi.Error{Code: http.StatusNotFound}, want: false},
		{name: "status_code_503", err: mockStatusCodeErr{code: http.StatusServiceUnavailable}, want: true},
		{name: "status_code_400", err: mockStatusCodeErr{code: http.StatusBadRequest}, want: false},
		{name: "http_status_code_429", err: mockHTTPStatusCodeErr{code: http.StatusTooManyRequests}, want: true},
		{name: "http_status_code_404", err: mockHTTPStatusCodeErr{code: http.StatusNotFound}, want: false},

		// Kubernetes API errors.
		{name: "k8s_timeout", err: apierrors.NewTimeoutError("timeout", 0), want: true},
		{name: "k8s_server_timeout", err: apierrors.NewServerTimeout(gr, "server timeout", 0), want: true},
		{name: "k8s_too_many_requests", err: apierrors.NewTooManyRequests("rate limit", 0), want: true},
		{name: "k8s_service_unavailable", err: apierrors.NewServiceUnavailable("unavailable"), want: true},
		{name: "k8s_internal", err: apierrors.NewInternalError(errors.New("internal")), want: true},
		{name: "k8s_conflict", err: apierrors.NewConflict(gr, "foo", errors.New("conflict")), want: true},
		{name: "k8s_wrapped_unavailable", err: fmt.Errorf("wrap: %w", apierrors.NewServiceUnavailable("down")), want: true},
		{name: "k8s_not_found", err: apierrors.NewNotFound(gr, "foo"), want: false},
		{name: "k8s_already_exists", err: apierrors.NewAlreadyExists(gr, "foo"), want: false},
		{name: "k8s_invalid", err: apierrors.NewInvalid(schema.GroupKind{}, "foo", field.ErrorList{}), want: false},
		{name: "k8s_forbidden", err: apierrors.NewForbidden(gr, "foo", errors.New("denied")), want: false},
		{name: "k8s_unauthorized", err: apierrors.NewUnauthorized("unauth"), want: false},
		{name: "k8s_bad_request", err: apierrors.NewBadRequest("bad"), want: false},
		{name: "k8s_gone", err: apierrors.NewGone("gone"), want: false},
		{name: "k8s_entity_too_large", err: apierrors.NewRequestEntityTooLargeError("too large"), want: false},
		{name: "typed_nil_k8s_status_error", err: func() error { var e *apierrors.StatusError; return e }(), want: false},

		// gRPC / Spanner status errors.
		{name: "grpc_unavailable", err: fmt.Errorf("spanner: %w", status.Error(codes.Unavailable, "unavailable")), want: true},
		{name: "grpc_deadline_exceeded", err: fmt.Errorf("spanner: %w", grpcerr.ErrDeadlineExceeded), want: true},
		{name: "grpc_aborted", err: fmt.Errorf("spanner: %w", grpcerr.ErrAborted), want: true},
		{name: "grpc_resource_exhausted", err: fmt.Errorf("spanner: %w", grpcerr.ErrResourceExhausted), want: true},
		{name: "grpc_not_found", err: fmt.Errorf("spanner: %w", grpcerr.ErrNotFound), want: false},
		{name: "grpc_invalid_argument", err: fmt.Errorf("spanner: %w", grpcerr.ErrInvalidArgument), want: false},
		{name: "grpc_failed_precondition", err: fmt.Errorf("spanner: %w", grpcerr.ErrFailedPrecondition), want: false},
		{name: "grpc_permission_denied", err: fmt.Errorf("spanner: %w", grpcerr.ErrPermissionDenied), want: false},
		{name: "grpc_internal", err: fmt.Errorf("spanner: %w", grpcerr.ErrInternal), want: false},

		// PostgreSQL pgconn errors.
		{name: "pg_connect_error", err: fmt.Errorf("pg: %w", &pgconn.ConnectError{}), want: true},
		{name: "pg_connection_exception_08006", err: fmt.Errorf("pg: %w", &pgconn.PgError{Code: "08006"}), want: true},
		{name: "pg_serialization_failure_40001", err: fmt.Errorf("pg: %w", &pgconn.PgError{Code: "40001"}), want: true},
		{name: "pg_deadlock_40P01", err: fmt.Errorf("pg: %w", &pgconn.PgError{Code: "40P01"}), want: true},
		{name: "pg_too_many_connections_53300", err: fmt.Errorf("pg: %w", &pgconn.PgError{Code: "53300"}), want: true},
		{name: "pg_admin_shutdown_57P01", err: fmt.Errorf("pg: %w", &pgconn.PgError{Code: "57P01"}), want: true},
		{name: "pg_crash_shutdown_57P02", err: fmt.Errorf("pg: %w", &pgconn.PgError{Code: "57P02"}), want: true},
		{name: "pg_cannot_connect_now_57P03", err: fmt.Errorf("pg: %w", &pgconn.PgError{Code: "57P03"}), want: true},
		{name: "pg_unique_violation_23505", err: fmt.Errorf("pg: %w", &pgconn.PgError{Code: "23505"}), want: false},
		{name: "pg_invalid_text_22P02", err: fmt.Errorf("pg: %w", &pgconn.PgError{Code: "22P02"}), want: false},
		{name: "pg_undefined_table_42P01", err: fmt.Errorf("pg: %w", &pgconn.PgError{Code: "42P01"}), want: false},

		// Sentinel create-skipped and explicit retryable wrappers.
		{name: "create_skipped_sentinel", err: ErrCreateSkipped, want: false},
		{name: "create_skipped_error", err: NewCreateSkippedError("state is STOPPED"), want: false},
		{name: "create_skipped_even_if_marked_retryable", err: MarkRetryable(NewCreateSkippedError("superseded")), want: false},
		{name: "mark_retryable_plain_error", err: MarkRetryable(errors.New("transient read failure")), want: true},
		{name: "mark_retryable_wrapped", err: fmt.Errorf("outer: %w", MarkRetryable(errors.New("read failed"))), want: true},
		{name: "mark_retryable_nil", err: MarkRetryable(nil), want: false},
	}

	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			if got := IsRetryable(tc.err); got != tc.want {
				t.Errorf("IsRetryable(%v) = %v, want %v", tc.err, got, tc.want)
			}
		})
	}
}

func TestCreateSkippedAndMarkRetryable(t *testing.T) {
	skipErr := NewCreateSkippedError("work unit %d is STOPPED", 456)
	if !errors.Is(skipErr, ErrCreateSkipped) {
		t.Errorf("errors.Is(%v, ErrCreateSkipped) = false, want true", skipErr)
	}
	if got := status.Code(skipErr); got != codes.FailedPrecondition {
		t.Errorf("status.Code(%v) = %v, want %v", skipErr, got, codes.FailedPrecondition)
	}

	baseErr := errors.New("storage read error")
	marked := MarkRetryable(baseErr)
	if !errors.Is(marked, baseErr) {
		t.Errorf("errors.Is(%v, baseErr) = false, want true", marked)
	}
	if marked.Error() != baseErr.Error() {
		t.Errorf("MarkRetryable(baseErr).Error() = %q, want %q", marked.Error(), baseErr.Error())
	}
}
