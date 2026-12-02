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
"""Unit tests for `xm_cloud.cli.loopback_callback`."""

from __future__ import annotations

import contextlib
import http.client
import io
import socket
import threading
import time
import unittest
import urllib.parse
from collections.abc import Callable
from typing import Any
from unittest import mock

from xm_cloud.cli import credentials, login_command, loopback_callback

_SERVER = "https://xmc.example.com"


def _build_url(server: str, state: str, challenge: str, port: int) -> str:
    return login_command.build_login_url(server, state, challenge, port=port)


def _port_of(login_url: str) -> int:
    """Returns the loopback `port` query parameter of a browser-flow login URL."""
    return int(urllib.parse.parse_qs(urllib.parse.urlsplit(login_url).query)["port"][0])


def _raw_response(port: int, target: str) -> tuple[int, str | None]:
    """Sends `GET <target>` to the loopback server verbatim.

    `http.client` sends the request target unparsed and never uses a proxy or
    follows redirects, so malformed targets reach the handler as written.

    Args:
        port: Loopback server port.
        target: Request target, e.g. `/callback?state=...`.

    Returns:
        The HTTP status code and the `Location` header (None if absent).
    """
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        # skip_host stops http.client from parsing an absolute-form target itself.
        conn.putrequest("GET", target, skip_host=True)
        conn.putheader("Host", f"127.0.0.1:{port}")
        conn.endheaders()
        response = conn.getresponse()
        return response.status, response.getheader("Location")
    finally:
        conn.close()


class _CallbackClient:
    """Plays the browser: sends loopback callbacks on a thread for `open_url`.

    A failed assertion inside a thread does not fail the test, so the thread only
    records status codes and `Location` headers (or the exception it hit), and
    `join` hands them to the test thread, which asserts on them.
    """

    def __init__(self, targets: Callable[[str], list[str]]) -> None:
        self._targets = targets  # Maps the login URL's `state` to request targets.
        self._thread: threading.Thread | None = None
        self._statuses: list[int] = []
        self._error: BaseException | None = None
        self.login_urls: list[str] = []
        self.locations: list[str | None] = []

    def open_url(self, login_url: str) -> bool:
        self.login_urls.append(login_url)
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(login_url).query)
        args = (int(qs["port"][0]), self._targets(qs["state"][0]))
        self._thread = threading.Thread(target=self._send, args=args, daemon=True)
        self._thread.start()
        return True

    def _send(self, port: int, targets: list[str]) -> None:
        try:
            for target in targets:
                status, location = _raw_response(port, target)
                self._statuses.append(status)
                self.locations.append(location)
        except BaseException as exc:  # Re-raised on the test thread by join().
            self._error = exc

    def close(self) -> None:
        """Joins the callback thread if started, without masking an active exception."""
        if self._thread is not None:
            self._thread.join(timeout=10)

    def join(self) -> list[int]:
        """Waits for the client thread, re-raises its error, and returns the statuses."""
        if self._thread is None:
            raise AssertionError("open_url was never called")
        self._thread.join(timeout=10)
        if self._thread.is_alive():
            raise AssertionError("the callback client thread did not finish")
        if self._error is not None:
            raise self._error
        return self._statuses


def _drip_client(
    port: int,
    stop: threading.Event,
    first_byte: threading.Event,
    dripped: list[int],
    errors: list[Exception],
) -> None:
    """Sends one byte every 50 ms until `stop` is set or 3 s elapses."""
    end = time.monotonic() + 3.0
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.0) as sock:
            with contextlib.suppress(OSError):
                sock.sendall(b"G")
                dripped[0] += 1
                first_byte.set()
                while not stop.wait(0.05) and time.monotonic() < end:
                    sock.sendall(b"G")
                    dripped[0] += 1
    except Exception as exc:
        errors.append(exc)
    finally:
        first_byte.set()


class LoopbackCallbackTest(unittest.TestCase):
    """Unit tests for `xm_cloud.cli.loopback_callback`."""

    def test_await_loopback_code_flushes_url_before_waiting(self) -> None:
        out = mock.Mock(wraps=io.StringIO(), encoding="utf-8")
        flushed_before_wait: list[bool] = []

        def serve(*args: object) -> None:
            del args
            flushed_before_wait.append(out.flush.called)

        with mock.patch.object(loopback_callback, "_serve_until_callback", side_effect=serve):
            loopback_callback.await_loopback_code(
                _SERVER,
                "c",
                lambda _: True,
                out,
                timeout=0.05,
                build_url=_build_url,
                validate_code=login_command._is_opaque_token,
            )

        self.assertIn("Opening browser to sign in", out.write.call_args.args[0])
        self.assertEqual(flushed_before_wait, [True])

    def test_loopback_server_does_not_print_tracebacks_for_failed_requests(self) -> None:
        handler = loopback_callback._callback_handler(
            _SERVER, "s", loopback_callback._CallbackResult(), login_command._is_opaque_token
        )
        stderr = io.StringIO()
        with (
            loopback_callback._LoopbackServer(("127.0.0.1", 0), handler) as httpd,
            contextlib.redirect_stderr(stderr),
        ):
            try:
                raise ConnectionResetError("browser reset the connection")
            except ConnectionResetError:
                httpd.handle_error(None, ("127.0.0.1", 1))

        self.assertEqual(stderr.getvalue(), "")

    def test_stalled_loopback_client_cannot_outlast_the_timeout(self) -> None:
        # A client that connects and never sends a request must not hold the login
        # for the 10-second per-connection socket timeout once `--timeout` runs out.

        def open_url(login_url: str) -> bool:
            sock = socket.create_connection(("127.0.0.1", _port_of(login_url)))
            self.addCleanup(sock.close)
            return True

        start = time.monotonic()
        with self.assertRaisesRegex(credentials.AuthError, "Timed out"):
            loopback_callback.await_loopback_code(
                _SERVER,
                "c",
                open_url,
                io.StringIO(),
                timeout=0.5,
                build_url=_build_url,
                validate_code=login_command._is_opaque_token,
            )

        self.assertLess(time.monotonic() - start, 3.0)

    def test_dripping_loopback_client_cannot_outlast_the_timeout(self) -> None:
        stop, first_byte, dripped = threading.Event(), threading.Event(), [0]
        threads: list[threading.Thread] = []
        errors: list[Exception] = []

        def open_url(login_url: str) -> bool:
            args = (_port_of(login_url), stop, first_byte, dripped, errors)
            thread = threading.Thread(target=_drip_client, args=args, daemon=True)
            threads.append(thread)
            thread.start()
            first_byte.wait(timeout=2.0)
            return True

        start = time.monotonic()
        try:
            with self.assertRaisesRegex(credentials.AuthError, "Timed out"):
                loopback_callback.await_loopback_code(
                    _SERVER,
                    "c",
                    open_url,
                    io.StringIO(),
                    timeout=0.5,
                    build_url=_build_url,
                    validate_code=login_command._is_opaque_token,
                )
        finally:
            elapsed = time.monotonic() - start
            stop.set()
            for thread in threads:
                thread.join(timeout=2.0)

        self.assertEqual((len(threads), threads[0].is_alive(), errors), (1, False, []))
        self.assertGreater(dripped[0], 0)
        self.assertLess(elapsed, 3.0)

    def test_idle_preconnect_does_not_delay_the_callback(self) -> None:
        # Browsers open speculative connections that send nothing; the real
        # callback on a second connection must be answered right away.
        client = _CallbackClient(lambda state: [f"/callback?state={state}&code=c-1"])

        def open_url(login_url: str) -> bool:
            idle = socket.create_connection(("127.0.0.1", _port_of(login_url)))
            self.addCleanup(idle.close)
            return client.open_url(login_url)

        start = time.monotonic()
        try:
            code = loopback_callback.await_loopback_code(
                _SERVER,
                "challenge",
                open_url,
                io.StringIO(),
                timeout=8.0,
                build_url=_build_url,
                validate_code=login_command._is_opaque_token,
            )
        finally:
            client.close()
        statuses = client.join()

        self.assertEqual((code, statuses), ("c-1", [302]))
        self.assertLess(time.monotonic() - start, 3.0)

    def test_loopback_server_listens_only_on_127_0_0_1(self) -> None:
        servers: list[loopback_callback._LoopbackServer] = []
        real_server = loopback_callback._LoopbackServer

        def make_server(*args: Any) -> loopback_callback._LoopbackServer:
            servers.append(real_server(*args))
            return servers[-1]

        with (
            mock.patch.object(loopback_callback, "_LoopbackServer", side_effect=make_server),
            mock.patch.object(loopback_callback, "_serve_until_callback"),
        ):
            loopback_callback.await_loopback_code(
                _SERVER,
                "c",
                lambda _: True,
                io.StringIO(),
                1.0,
                build_url=_build_url,
                validate_code=login_command._is_opaque_token,
            )

        (httpd,) = servers
        self.assertEqual(httpd.server_address[0], "127.0.0.1")

    def test_await_loopback_code_rejects_forged_callbacks_and_returns_the_code(self) -> None:
        def targets(state: str) -> list[str]:
            return [
                "/callback?state=wrong&code=bad",
                "/callback?state=%C3%BC&code=bad",  # Non-ASCII state.
                f"/other?state={state}&code=bad",
                "http://[bad/callback",  # urlsplit raises ValueError.
                f"/callback?state={state}&code=good-code",
            ]

        client = _CallbackClient(targets)

        try:
            code = loopback_callback.await_loopback_code(
                _SERVER,
                "challenge-xyz",
                client.open_url,
                io.StringIO(),
                timeout=5.0,
                build_url=_build_url,
                validate_code=login_command._is_opaque_token,
            )
        finally:
            client.close()
        statuses = client.join()  # Surfaces a client failure instead of a timeout.

        self.assertEqual(statuses, [400, 400, 400, 400, 302])
        self.assertEqual(client.locations, [None, None, None, None, f"{_SERVER}/api/cli/success"])
        self.assertEqual(code, "good-code")

    def test_callback_result_keeps_the_first_recorded_outcome(self) -> None:
        code_first = loopback_callback._CallbackResult()
        code_first.record(code="first")
        code_first.record(error="later")
        self.assertEqual((code_first.code, code_first.error), ("first", None))

        err_first = loopback_callback._CallbackResult()
        err_first.record(error="denied")
        err_first.record(code="late-code")
        self.assertEqual((err_first.code, err_first.error), (None, "denied"))

    def test_await_loopback_code_reports_callback_errors(self) -> None:
        cases = [
            ("&error=denied", 302, f"{_SERVER}/api/cli/success?error=denied", "failed: denied"),
            ("", 400, None, "Callback did not include an authorization code"),
            # Like a pasted code, a callback code must be printable ASCII without spaces.
            ("&code=a%20b%0D%0AX%1B%5B2J", 400, None, "invalid authorization code"),
            ("&code=c%C3%B6de", 400, None, "invalid authorization code"),
        ]
        for query, status, location, message in cases:

            def targets(state: str, query: str = query) -> list[str]:
                return [f"/callback?state={state}{query}"]

            client = _CallbackClient(targets)
            with self.subTest(query=query):
                try:
                    with self.assertRaisesRegex(credentials.AuthError, message):
                        loopback_callback.await_loopback_code(
                            _SERVER,
                            "challenge-xyz",
                            client.open_url,
                            io.StringIO(),
                            timeout=5.0,
                            build_url=_build_url,
                            validate_code=login_command._is_opaque_token,
                        )
                finally:
                    client.close()
                statuses = client.join()
                self.assertEqual((statuses, client.locations), ([status], [location]))

    def test_await_loopback_code_redirects_to_an_internationalized_host(self) -> None:
        # Header values must be Latin-1 and terminal output must survive strict ASCII streams.
        server = "https://\u4f8b\u3048.jp"
        raw_out = io.BytesIO()
        out = io.TextIOWrapper(raw_out, encoding="ascii", errors="strict")
        client = _CallbackClient(lambda state: [f"/callback?state={state}&code=c-1"])
        try:
            code = loopback_callback.await_loopback_code(
                server,
                "challenge-xyz",
                client.open_url,
                out,
                timeout=5.0,
                build_url=_build_url,
                validate_code=login_command._is_opaque_token,
            )
        finally:
            client.close()
        statuses = client.join()
        out.flush()

        self.assertEqual((code, statuses), ("c-1", [302]))
        self.assertEqual(client.locations, ["https://%E4%BE%8B%E3%81%88.jp/api/cli/success"])
        self.assertIn(b"Opening browser to sign in to", raw_out.getvalue())

    def test_await_loopback_code_times_out(self) -> None:
        with self.assertRaisesRegex(credentials.AuthError, "Timed out"):
            loopback_callback.await_loopback_code(
                _SERVER,
                "challenge",
                lambda _: True,
                io.StringIO(),
                timeout=0.05,
                build_url=_build_url,
                validate_code=login_command._is_opaque_token,
            )

    def test_await_loopback_code_falls_back_when_the_browser_cannot_open(self) -> None:
        def broken_browser(_: str) -> bool:
            raise RuntimeError("no browser")

        for name, open_url in (("raises", broken_browser), ("returns False", lambda _: False)):
            out = io.StringIO()
            with self.subTest(open_url=name):
                code = loopback_callback.await_loopback_code(
                    _SERVER,
                    "challenge",
                    open_url,
                    out,
                    timeout=5.0,
                    build_url=_build_url,
                    validate_code=login_command._is_opaque_token,
                )
                self.assertIsNone(code)
                self.assertEqual(
                    out.getvalue(), "Could not launch browser; falling back to manual login.\n"
                )

    def test_await_loopback_code_reports_a_loopback_bind_failure(self) -> None:
        out, open_url = io.StringIO(), mock.Mock(return_value=True)
        with mock.patch.object(
            loopback_callback, "_LoopbackServer", side_effect=OSError("no IPv4 loopback")
        ):
            code = loopback_callback.await_loopback_code(
                _SERVER,
                "challenge",
                open_url,
                out,
                5.0,
                build_url=_build_url,
                validate_code=login_command._is_opaque_token,
            )

        self.assertIsNone(code)
        self.assertEqual(
            out.getvalue(),
            "Cannot start the local callback server (no IPv4 loopback);"
            " falling back to manual login.\n",
        )
        open_url.assert_not_called()

    def test_loopback_handler_socket_timeout_defaults_to_ten_seconds(self) -> None:
        handler = loopback_callback._callback_handler(
            _SERVER, "s", loopback_callback._CallbackResult(), login_command._is_opaque_token
        )

        self.assertEqual(handler.timeout, 10.0)


if __name__ == "__main__":
    unittest.main()
