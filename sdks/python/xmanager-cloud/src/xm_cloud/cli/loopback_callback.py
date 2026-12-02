# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Loopback HTTP callback server for browser-based `xmc login`."""

from __future__ import annotations

import http.server
import secrets
import threading
import urllib.parse
from collections.abc import Callable, Mapping
from typing import Any, TextIO

from xm_cloud.cli import credentials, terminal_text

# Bounds how long one loopback connection's handler thread waits on a silent
# client; the overall wait is bounded separately by `--timeout`.
_CALLBACK_SOCKET_TIMEOUT_SECONDS = 10.0
_FALLBACK = "falling back to manual login.\n"
# Characters left unescaped in a redirect `Location`: URL delimiters and `%`.
_LOCATION_SAFE_CHARS = ":/?#[]@!$&'()*+,;=%~"


def _callback_query(target: str, state: str) -> dict[str, list[str]] | None:
    """Parses a loopback request target if it is `/callback` with the expected `state`.

    Args:
        target: The HTTP request target, e.g. `/callback?state=...&code=...`.
        state: The CSRF state sent in the login URL.

    Returns:
        The parsed query, or None if the target is malformed, is not `/callback`,
        or carries a different `state`.
    """
    try:
        split = urllib.parse.urlsplit(target)
    except ValueError:  # e.g. "Invalid IPv6 URL" for an absolute-form target.
        return None
    qs = urllib.parse.parse_qs(split.query)
    # Compare bytes: compare_digest rejects non-ASCII str input with TypeError.
    received = qs.get("state", [""])[0].encode("utf-8")
    if split.path != "/callback" or not secrets.compare_digest(received, state.encode("ascii")):
        return None
    return qs


class _CallbackResult:
    """The outcome of the first valid loopback callback, shared across threads.

    Attributes:
        code: The authorization code, if the callback carried a valid one.
        error: The reported or detected error, if any.
        done: Set once `code` or `error` is recorded.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.code: str | None = None
        self.error: str | None = None
        self.done = threading.Event()

    def record(self, *, code: str | None = None, error: str | None = None) -> None:
        """Records `code` or `error` unless an earlier callback already did.

        Args:
            code: The authorization code.
            error: The error to report instead.
        """
        with self._lock:
            if not self.done.is_set():
                self.code, self.error = code, error
                self.done.set()


def _callback_handler(
    server: str,
    state: str,
    result: _CallbackResult,
    validate_code: Callable[[str], bool],
) -> type[http.server.BaseHTTPRequestHandler]:
    """Returns a handler class that records the OAuth redirect on `/callback` into `result`.

    Args:
        server: Deployment origin; the browser is redirected to its success page.
        state: The CSRF state sent in the login URL.
        result: Receives `code` or `error` from the first valid callback.
        validate_code: Predicate checking whether a callback code is valid.

    Returns:
        A `BaseHTTPRequestHandler` subclass for the loopback server.
    """

    class _Handler(http.server.BaseHTTPRequestHandler):
        """Handles loopback OAuth redirect callbacks on `/callback`."""

        timeout = _CALLBACK_SOCKET_TIMEOUT_SECONDS

        def do_GET(self) -> None:
            """Validates CSRF `state`, answers, and then records the code or error."""
            qs = _callback_query(self.path, state)
            outcome = {} if qs is None else _callback_outcome(qs, validate_code)
            if "code" in outcome:
                _start_redirect(self, f"{server}/api/cli/success")
            elif "denied" in outcome:
                q = urllib.parse.urlencode({"error": outcome["denied"]})
                _start_redirect(self, f"{server}/api/cli/success?{q}")
            else:
                self.send_response(400)
            self.end_headers()
            if outcome:
                result.record(
                    code=outcome.get("code"), error=outcome.get("denied") or outcome.get("error")
                )

        def log_message(self, fmt: str, *args: Any) -> None:
            del fmt, args

    return _Handler


def _callback_outcome(
    qs: Mapping[str, list[str]], validate_code: Callable[[str], bool]
) -> dict[str, str]:
    """Classifies the query of a `/callback` request that carried the right `state`.

    Args:
        qs: The parsed callback query.
        validate_code: Predicate checking whether a callback code is valid.

    Returns:
        `{"denied": <error>}` if the server reported an error, `{"code": <code>}`
        for a valid code, or `{"error": <message>}` for a missing or invalid code.
    """
    if denied := qs.get("error", [""])[0]:
        return {"denied": denied}
    code = qs.get("code", [""])[0]
    if not code:
        return {"error": "Callback did not include an authorization code"}
    if not validate_code(code):
        return {"error": "Callback carried an invalid authorization code"}
    return {"code": code}


def _start_redirect(handler: http.server.BaseHTTPRequestHandler, location: str) -> None:
    """Starts a 302 response to `location`.

    Header values must be Latin-1, so non-ASCII characters (an internationalized
    deployment host) are percent-encoded; browsers decode them back.

    Args:
        handler: The request handler answering the callback.
        location: The absolute redirect URL.
    """
    handler.send_response(302)
    handler.send_header("Location", urllib.parse.quote(location, safe=_LOCATION_SAFE_CHARS))


class _LoopbackServer(http.server.ThreadingHTTPServer):
    """Loopback callback server: a daemon thread per connection, and no tracebacks.

    A thread per connection keeps an idle client (such as a browser's speculative
    preconnect) or a slow one from delaying the browser's real callback.
    """

    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Ignores a failed request, such as a browser that resets the connection.

        `HTTPServer` would print a traceback to stderr. The login keeps waiting for
        a valid callback until `--timeout`.

        Args:
            request: The failed request's socket.
            client_address: The client address.
        """
        del request, client_address


def await_loopback_code(
    server: str,
    challenge: str,
    open_url: Callable[[str], bool],
    out: TextIO,
    timeout: float,
    *,
    build_url: Callable[[str, str, str, int], str],
    validate_code: Callable[[str], bool],
) -> str | None:
    """Runs the loopback callback listener and waits for the browser redirect.

    Args:
        server: Deployment origin.
        challenge: S256 PKCE code challenge.
        open_url: Opens the sign-in URL in a browser; returns False on failure.
        out: Stream for the sign-in URL or the fallback notice.
        timeout: Wall-clock seconds to wait for the callback.
        build_url: Builds the `/api/cli/login` URL from `(server, state, challenge, port)`.
        validate_code: Predicate checking whether a callback code is valid.

    Returns:
        The authorization code, or None (after writing why to `out`) if the
        loopback server cannot start or the browser cannot be opened.

    Raises:
        credentials.AuthError: On timeout, or if the callback reports an error or
            carries an invalid code.
    """
    state, result = secrets.token_urlsafe(24), _CallbackResult()
    try:
        httpd = _LoopbackServer(
            ("127.0.0.1", 0), _callback_handler(server, state, result, validate_code)
        )
    except OSError as exc:  # No IPv4 loopback (e.g. a sandbox).
        terminal_text.write(out, f"Cannot start the local callback server ({exc}); {_FALLBACK}")
        return None
    with httpd:
        url = build_url(server, state, challenge, httpd.server_address[1])
        if not _open_browser(open_url, url):
            out.write(f"Could not launch browser; {_FALLBACK}")
            return None
        terminal_text.write(out, f"Opening browser to sign in to {server}:\n  {url}\n")
        out.flush()  # Show the URL before blocking, even when `out` is buffered.
        _serve_until_callback(httpd, result, timeout)
    if result.error is not None:
        raise credentials.AuthError(f"Authentication failed: {result.error}.")
    return result.code


def _open_browser(open_url: Callable[[str], bool], url: str) -> bool:
    """Returns whether `open_url(url)` reported success.

    Args:
        open_url: Opens a URL in a browser.
        url: The sign-in URL.

    Returns:
        False if `open_url` returns a falsy value or raises any exception.
    """
    try:
        return bool(open_url(url))
    except Exception:  # Any browser launch failure falls back to manual login.
        return False


def _serve_until_callback(httpd: _LoopbackServer, result: _CallbackResult, timeout: float) -> None:
    """Serves loopback requests until a callback is recorded or `timeout` passes.

    The server runs on a background thread and hands each connection to its own
    daemon thread, so the wall-clock `timeout` holds however slowly clients send.

    Args:
        httpd: The loopback server.
        result: Recorded by the handler from the first valid callback.
        timeout: Wall-clock seconds to wait.

    Raises:
        credentials.AuthError: If `timeout` passes first.
    """
    serving = threading.Thread(target=httpd.serve_forever, args=(0.05,), daemon=True)
    serving.start()
    try:
        if not result.done.wait(timeout):
            raise credentials.AuthError("Timed out waiting for browser authentication.")
    finally:
        httpd.shutdown()
        serving.join()
