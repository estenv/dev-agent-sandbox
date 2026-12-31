"""Desktop acceptance checks for changes to browser sign-in.

Use a Windows desktop for both sandbox.ps1 and a non-default WSL 2 distro,
and an Apple Silicon Mac for macOS. Remote Podman alone cannot test approval
or browser delivery. On native Linux, check startup without desktop tools.

With two real sandboxes and a synthetic sign-in page, check that only the
requesting sandbox receives a unique callback. Try localhost, 127.0.0.1 and
a URL without a callback. Request from an IDE or SSH after closing the
original terminal. Repeat after restart and upgrade, and after resetting
the running non-default sandbox's keyring. Check that diagnostics
never reveal sensitive URL parameters.

Denial, timeout and an occupied callback port must leave the browser closed.
Check listener cleanup on expiry, disable, stop, broker failure and failed
browser launch.
"""

import io
import json
import os
import runpy
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
import uuid
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

if sys.platform == "win32":
    raise unittest.SkipTest("browser_bridge runs inside the Linux Podman machine")

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import browser_bridge
import browser_hook
import inventory
import sandbox as sb
import state
from browser_bridge import (
    ACTIVE,
    HOOK_PATH,
    READY,
    BrowserSession,
    RequestError,
    approval_prompt,
    browser_target,
    stop_sandbox_bridge,
)
from browser_hook import MAX_FRAME, MAX_URL, callback_address, install
from sandbox_fixtures import registered_sandbox

ORIGIN = "https://login.example.test"
AUTHORIZE = ORIGIN + "/tenant/oauth2/v2.0/authorize"


def authorization_url(redirect_uri):
    return (
        AUTHORIZE
        + "?"
        + urlencode({"redirect_uri": redirect_uri, "state": "synthetic-state"})
    )


def shown_url(prompt):
    """The URL as a reader reassembles it from the prompt's indented, display-only line breaks."""
    lines = prompt.split("\n")
    start = lines.index("Full address:") + 1
    end = lines.index("", start) if "" in lines[start:] else len(lines)
    return "".join(line.strip() for line in lines[start:end])


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class BrowserHookTests(unittest.TestCase):
    def test_unavailable_handoff_keeps_sign_in_url_out_of_diagnostics(self):
        url = authorization_url("http://localhost:4141/callback")
        with (
            patch.object(sys, "argv", [browser_hook.__file__, url]),
            patch.object(socket.socket, "connect", side_effect=ConnectionRefusedError),
            patch.object(sys, "stdout", new_callable=io.StringIO) as out,
            patch.object(sys, "stderr", new_callable=io.StringIO) as err,
            self.assertRaises(SystemExit) as exit_error,
        ):
            runpy.run_path(browser_hook.__file__, run_name="__main__")
        message = str(exit_error.exception)
        self.assertIn("browser enable", message)
        self.assertNotIn("synthetic-state", out.getvalue() + err.getvalue() + message)

    def test_installs_headless_browser_fallback_and_preserves_existing_browser(self):
        with (
            TemporaryDirectory() as directory,
            patch.object(Path, "home", return_value=Path(directory)),
        ):
            install(b"original hook")
            hook = Path(directory) / ".local/bin/openshell-browser"
            fallback = hook.with_name("www-browser")
            self.assertEqual(fallback.readlink(), hook)
            install(b"updated hook")
            self.assertEqual(fallback.read_bytes(), b"updated hook")
            fallback.unlink()
            fallback.write_text("user browser", encoding="utf-8")
            install(b"updated hook")
            self.assertEqual(fallback.read_text(encoding="utf-8"), "user browser")

    def test_browser_environment_points_at_installed_hook(self):
        with (
            TemporaryDirectory() as directory,
            patch.object(Path, "home", return_value=Path(directory)),
        ):
            install(b"hook")
            self.assertTrue(
                (Path(directory) / Path(HOOK_PATH).relative_to("/sandbox")).is_file()
            )

    def test_send_receive_framing_and_oversized_rejection(self):
        buf = io.BytesIO()
        browser_hook.send(buf, {"id": "abc", "url": ORIGIN})
        buf.seek(0)
        self.assertEqual(browser_hook.receive(buf), {"id": "abc", "url": ORIGIN})

        for bad in (b"", b'{"incomplete": true}', b"a" * (MAX_FRAME + 2) + b"\n"):
            with (
                self.subTest(bad=bad[:20]),
                self.assertRaisesRegex(ValueError, "Invalid browser request frame"),
            ):
                browser_hook.receive(io.BytesIO(bad))

    def test_browser_open_rejects_empty_non_ascii_and_oversized_urls(self):
        for bad in ("", ORIGIN + "/\u00e9", ORIGIN + "/" + "a" * MAX_URL):
            with (
                self.subTest(bad=bad[:32]),
                patch.object(
                    browser_hook.socket,
                    "socket",
                    side_effect=AssertionError("must not connect"),
                ),
                self.assertRaisesRegex(ValueError, "too long or contains unencoded"),
            ):
                browser_hook.browser_open(bad)

    def test_serve_forwards_requests_and_cancels_on_client_disconnect(self):
        with TemporaryDirectory() as directory:
            sock_path = str(Path(directory) / "browser.sock")
            host_in_r, host_in_w = os.pipe()
            host_out_r, host_out_w = os.pipe()
            fake_in = SimpleNamespace(buffer=os.fdopen(host_in_r, "rb"))
            fake_out = SimpleNamespace(buffer=os.fdopen(host_out_w, "wb", buffering=0))
            host_writer = os.fdopen(host_in_w, "wb", buffering=0)
            host_reader = os.fdopen(host_out_r, "rb", buffering=0)

            errors = []

            def run_server():
                with (
                    patch.object(browser_hook, "install"),
                    patch.object(browser_hook.sys, "stdin", fake_in),
                    patch.object(browser_hook.sys, "stdout", fake_out),
                ):
                    try:
                        browser_hook.serve(b"hook")
                    except Exception as error:  # noqa: BLE001
                        errors.append(error)

            thread = threading.Thread(target=run_server, daemon=True)
            with patch.object(browser_hook, "ADDRESS", sock_path):
                thread.start()
                try:
                    self.assertEqual(browser_hook.receive(host_reader), {"ready": True})

                    for url in ("", "é" * 2000, "x" * (MAX_URL + 1)):
                        with socket.socket(socket.AF_UNIX) as client:
                            client.settimeout(2)
                            client.connect(sock_path)
                            raw = json.dumps(
                                {"id": uuid.uuid4().hex, "url": url}, ensure_ascii=False
                            )
                            client.sendall(raw.encode() + b"\n")
                            self.assertEqual(client.recv(1), b"")

                    # Normal request/response round-trip through browser_open.
                    req_id_seen = []

                    def reply_ok():
                        request = browser_hook.receive(host_reader)
                        req_id_seen.append(request["id"])
                        browser_hook.send(host_writer, {"id": request["id"]})

                    def round_trip():
                        responder = threading.Thread(target=reply_ok, daemon=True)
                        responder.start()
                        browser_hook.browser_open(ORIGIN)
                        responder.join(timeout=5)
                        self.assertFalse(responder.is_alive())

                    round_trip()

                    # Client disconnect before host responds emits a cancel frame.
                    cancel_id = uuid.uuid4().hex
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                        client.connect(sock_path)
                        with client.makefile("rwb") as stream:
                            browser_hook.send(stream, {"id": cancel_id, "url": ORIGIN})
                            forwarded = browser_hook.receive(host_reader)
                            self.assertEqual(
                                forwarded, {"id": cancel_id, "url": ORIGIN}
                            )
                    cancelled = browser_hook.receive(host_reader)
                    self.assertEqual(cancelled, {"cancel": cancel_id})
                    browser_hook.send(
                        host_writer, {"id": cancel_id, "error": "cancelled"}
                    )
                    round_trip()
                    self.assertEqual(len(req_id_seen), 2)

                    # After a stall, a probe and the failure of its request can arrive together.
                    def reply_late():
                        request = browser_hook.receive(host_reader)["id"]
                        host_writer.write(
                            browser_hook.encode_frame({"probe": request, "port": 1})
                            + browser_hook.encode_frame(
                                {"id": request, "error": "too late"}
                            )
                        )

                    responder = threading.Thread(target=reply_late, daemon=True)
                    responder.start()
                    started = time.monotonic()
                    with self.assertRaisesRegex(ValueError, "too late"):
                        browser_hook.browser_open(ORIGIN)
                    self.assertLess(time.monotonic() - started, 10)
                    self.assertIn("listening", browser_hook.receive(host_reader))

                    # A tool that waits while the host goes away learns why.
                    def disconnect():
                        browser_hook.receive(host_reader)
                        host_writer.close()

                    responder = threading.Thread(target=disconnect, daemon=True)
                    responder.start()
                    with self.assertRaisesRegex(ValueError, "interrupted"):
                        browser_hook.browser_open(ORIGIN)
                    responder.join(timeout=5)
                finally:
                    host_writer.close()
                    thread.join(timeout=5)
                    host_reader.close()
                    fake_in.buffer.close()
                    fake_out.buffer.close()
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])


class BrowserTargetTests(unittest.TestCase):
    def test_https_without_callback_does_not_forward(self):
        for url, origin in (
            (AUTHORIZE + "?state=synthetic-state", ORIGIN),
            ("https://login.example.test:443/", ORIGIN + ":443"),
        ):
            with self.subTest(url=url):
                self.assertEqual(browser_target(url), (origin, None, False))

    def test_percent_encoded_redirect_selects_exact_port(self):
        for redirect, port, localhost in (
            ("http://localhost:45678", 45678, True),
            ("http://localhost:45679/", 45679, True),
            ("http://127.0.0.1:45680/callback?value=a%20b", 45680, False),
        ):
            with self.subTest(redirect=redirect):
                self.assertEqual(
                    browser_target(authorization_url(redirect)),
                    (ORIGIN, port, localhost),
                )

    def test_direct_http_loopback_selects_exact_port(self):
        for host, port, localhost in (
            ("localhost", 1, True),
            ("127.0.0.1", 65535, False),
        ):
            with self.subTest(host=host):
                origin = f"http://{host}:{port}"
                self.assertEqual(
                    browser_target(origin + "/?welcome=true"), (origin, port, localhost)
                )

    def test_direct_and_nested_targets_must_agree_on_port(self):
        origin = "http://127.0.0.1:45678"
        query = urlencode({"redirect_uri": "http://localhost:45678/callback"})
        self.assertEqual(browser_target(origin + "/?" + query), (origin, 45678, True))
        with self.assertRaises(ValueError):
            browser_target("http://127.0.0.1:45679/?" + query)

    def test_rejects_unsafe_or_ambiguous_browser_targets(self):
        for url in (
            None,
            "",
            "file:///tmp/example",
            "javascript:alert(1)",
            "//login.example.test/",
            "http://login.example.test:45678/",
            "http://localhost/",
            "http://localhost:0/",
            "http://localhost:65536/",
            "http://127.1:45678/",
            "http://[::1]:45678/",
            "https://localhost/",
            "https://alias.localhost/",
            "https://127.0.0.1/",
            "https://login.example.test:444/",
            "https://login.example.test:/",
            "https://login.example.test@elsewhere.example.test/",
            "https://login.example.test\\@elsewhere.example.test/",
            "https://login.example.test./",
            "https://%6cogin.example.test/",
            AUTHORIZE + "?query=%GG",
            AUTHORIZE + "\n",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                browser_target(url)

    def test_rejects_unsupported_or_double_encoded_callbacks(self):
        for redirect in (
            "",
            "https://localhost:45678/",
            "http://localhost/",
            "http://localhost:0/",
            "http://[::1]:45678/",
            "http://localhost.example.test:45678/",
            "http://localhost:45678@elsewhere.example.test/",
            "http://localhost:45678/#fragment",
            "http%3A%2F%2Flocalhost%3A45678",
        ):
            with self.subTest(redirect=redirect), self.assertRaises(ValueError):
                browser_target(authorization_url(redirect))

    def test_rejects_duplicate_redirect_keys_even_when_encoded_or_case_varied(self):
        valid_url = authorization_url("http://localhost:45678")
        for key in ("redirect_uri", "REDIRECT_URI", "%72edirect_uri"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                browser_target(
                    valid_url + "&" + key + "=http%3A%2F%2Flocalhost%3A45678"
                )

    def test_bounds_url_length_and_query_field_count(self):
        prefix = AUTHORIZE + "?state="
        max_length = prefix + "a" * (MAX_URL - len(prefix))
        self.assertEqual(browser_target(max_length), (ORIGIN, None, False))
        with self.assertRaises(ValueError):
            browser_target(max_length + "a")

        fields = [f"key{index}=value" for index in range(64)]
        self.assertEqual(
            browser_target(AUTHORIZE + "?" + "&".join(fields)), (ORIGIN, None, False)
        )
        with self.assertRaises(ValueError):
            browser_target(AUTHORIZE + "?" + "&".join(fields + ["excess=value"]))

    def test_rejection_does_not_echo_query_or_callback(self):
        url = authorization_url(
            "http://offbox.example.test:45678/synthetic-private-callback"
        )
        with self.assertRaises(ValueError) as error:
            browser_target(url)
        self.assertNotIn("synthetic-state", str(error.exception))
        self.assertNotIn("synthetic-private-callback", str(error.exception))


class ApprovalPromptTests(unittest.TestCase):
    def test_origin_first_then_full_url_and_callback(self):
        port = free_port()
        url = (
            authorization_url(f"http://localhost:{port}/callback")
            + "&scope=openid%20profile&"
            + urlencode({"code_challenge": "A" * 86, "code_challenge_method": "S256"})
        )
        prompt = approval_prompt("dev", url, port, "your Windows browser")
        lines = prompt.split("\n")
        self.assertEqual(
            lines[0], f"Open {ORIGIN} in your Windows browser for sandbox 'dev'?"
        )
        self.assertEqual(shown_url(prompt), url)
        self.assertTrue(
            lines[lines.index("Full address:") + 1].startswith(ORIGIN + "/")
        )
        self.assertEqual(
            lines[-1],
            f"Allow its sign-in callback on loopback port {port} for three minutes.",
        )
        self.assertTrue(
            all(len(line) <= browser_bridge.PROMPT_WIDTH for line in lines[1:-1])
        )
        self.assertTrue(all(" " <= c <= "~" for c in prompt.replace("\n", "")))

    def test_shown_origin_is_the_host_that_opens(self):
        for url, origin in (
            (
                "https://LOGIN.Example.TEST/path?next=https://other.example.test/",
                ORIGIN,
            ),
            ("https://login.example.test:443/@other.example.test", ORIGIN + ":443"),
            (
                "https://login.example.test/?redirect=//other.example.test#@other.example.test",
                ORIGIN,
            ),
        ):
            with self.subTest(url=url):
                prompt = approval_prompt("dev", url, None, "your browser")
                self.assertTrue(prompt.startswith(f"Open {origin} in your browser"))
                self.assertEqual(shown_url(prompt), url)
                self.assertNotIn("loopback port", prompt)

    def test_hostile_urls_are_refused_before_display(self):
        for url in (
            ORIGIN + "/\u202egnp.exe",
            ORIGIN + "/\u200b",
            ORIGIN + "/a\nb",
            ORIGIN + "/a\rOpen https://other.example.test",
            ORIGIN + "/\x1b[2J",
            ORIGIN + "/a b",
            ORIGIN + '/"+[Console]::Beep()+"',
            ORIGIN + "/`$(calc)",
            ORIGIN + "/\\..\\other",
            "https://other.example.test@login.example.test/",
            "https://login.example.test%2F@other.example.test/",
            "https://xn--lgin-6qa.example.test\u2024/",
            "https://" + "a" * 250 + ".example.test/",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                approval_prompt("dev", url, None, "your browser")

    def test_display_escapes_invisible_and_reordering_characters(self):
        hostile = "dev\u202e\u2066\u200b\x00\x1b\n\r\t\u00a0\u0430"
        prompt = approval_prompt(hostile, ORIGIN + "/", None, "your browser")
        self.assertTrue(all(" " <= c <= "~" for c in prompt.replace("\n", "")))
        self.assertIn(
            "sandbox 'dev\\u202e\\u2066\\u200b\\u0000\\u001b\\u000a\\u000d\\u0009\\u00a0\\u0430'?",
            prompt,
        )
        self.assertEqual(prompt.count("\n"), 3)

    def test_long_url_keeps_origin_and_marks_hidden_tail(self):
        url = AUTHORIZE + "?" + "&".join(f"p{index}={'v' * 190}" for index in range(40))
        self.assertLessEqual(len(url), MAX_URL)
        prompt = approval_prompt("dev", url, None, "your browser")
        lines = prompt.split("\n")
        self.assertTrue(lines[0].startswith(f"Open {ORIGIN} "))
        self.assertLessEqual(len(lines), browser_bridge.PROMPT_URL_LINES + 3)
        shown = lines[3:-1]
        hidden = len(url) - len("".join(line.strip() for line in shown))
        self.assertEqual(lines[-1], f"  ... {hidden} more characters not shown")
        self.assertTrue(url.startswith("".join(line.strip() for line in shown)))
        self.assertLessEqual(
            len(prompt), 4096
        )  # The desktop helpers refuse longer prompts.


@unittest.skipUnless(
    sys.platform.startswith("linux"), "the hook reads /proc inside the sandbox"
)
class CallbackListeningTests(unittest.TestCase):
    def test_detects_ipv4_loopback_listener(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen(1)
            self.assertEqual(callback_address(sock.getsockname()[1]), "127.0.0.1")

    def test_detects_ipv6_loopback_listener(self):
        try:
            sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        except OSError:
            self.skipTest("IPv6 not available")
        with sock:
            try:
                sock.bind(("::1", 0))
            except OSError:
                self.skipTest("IPv6 loopback not available")
            sock.listen(1)
            port = sock.getsockname()[1]
            self.assertEqual(callback_address(port), "::1")
        self.assertIsNone(callback_address(port))


class FakeHelperProcess:
    def __init__(self, status_line):
        r_fd, w_fd = os.pipe()
        if status_line:
            os.write(w_fd, status_line)
        os.close(w_fd)
        self.stdout = os.fdopen(r_fd, "rb", buffering=0)
        self.stdin = io.BytesIO()
        self.released = False
        self._exited = False

    def poll(self):
        return 0 if self._exited else None

    def wait(self, timeout=None):
        self._exited = True
        self.released = True
        return 0

    def terminate(self):
        self._exited = True

    def kill(self):
        self._exited = True


class FakeSSH:
    def __init__(self, frames=()):
        r_fd, w_fd = os.pipe()
        for frame in frames:
            os.write(w_fd, frame)
        self._w_fd = w_fd
        self.stdout = os.fdopen(r_fd, "rb", buffering=0)
        self.address = "::1"
        self._responses = io.BytesIO()
        self.stdin = self

    def write(self, data):
        result = self._responses.write(data)
        if self._w_fd is not None:
            message = json.loads(data)
            if "probe" in message:
                reply = (
                    json.dumps(
                        {"listening": message["probe"], "address": self.address}
                    ).encode()
                    + b"\n"
                )
                os.write(self._w_fd, reply)
            elif "id" in message:
                os.close(self._w_fd)
                self._w_fd = None
        return result

    def flush(self):
        pass

    def getvalue(self):
        return self._responses.getvalue()

    def close(self):
        if self._w_fd is not None:
            os.close(self._w_fd)
            self._w_fd = None
        self.stdout.close()

    def poll(self):
        return None


class BrowserSessionTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))

    def _make_session(self, ssh_frames=(), *, desktop=None, fields=None):
        sandbox = SimpleNamespace(name="dev-sb", path=self.directory)
        (sandbox.path / ACTIVE).touch()
        ssh = FakeSSH(ssh_frames)
        self.addCleanup(ssh.close)
        if desktop is None:
            desktop = browser_bridge.WindowsDesktop(
                browser_bridge.MANAGED_DISTRO, "windows_browser.ps1"
            )
            fields = {"distro": desktop.distro}
        frames = browser_bridge.FrameReader(ssh.stdout)
        return BrowserSession(
            sandbox, ssh, frames, desktop, fields or {}, browser_bridge.RequestLimits()
        ), ssh

    def _run_request(self, req_id, url, status="opened", *, prefix=(), **options):
        frame = json.dumps({"id": req_id, "url": url}).encode() + b"\n"
        session, ssh = self._make_session([*prefix, frame], **options)
        proc = FakeHelperProcess(json.dumps({"status": status}).encode() + b"\n")
        with (
            patch.object(type(session.desktop), "launch", return_value=proc) as launch,
            self.assertRaises(EOFError),
        ):
            session.run()
        launch.assert_called_once()
        self.assertTrue(proc.released)
        responses = [json.loads(line) for line in ssh.stdin.getvalue().splitlines()]
        return session, launch.call_args.args[0], responses

    def test_callback_cancelled(self):
        session, _ = self._make_session([b'{"cancel":"abc"}\n'])
        with self.assertRaisesRegex(RequestError, "cancelled"):
            session.wait_callback(8080, "abc")

    def test_callback_retries_missing_listener(self):
        session, ssh = self._make_session()
        ssh.address = None
        with patch.object(
            browser_bridge.time,
            "sleep",
            side_effect=lambda _: setattr(ssh, "address", "127.0.0.1"),
        ):
            self.assertEqual(session.wait_callback(8080, "abc"), "127.0.0.1")
        self.assertEqual(len(ssh.getvalue().splitlines()), 2)

    def test_unrelated_replies_do_not_extend_the_callback_wait(self):
        session, _ = self._make_session()
        with (
            patch.object(
                session.frames, "read", return_value=b'{"listening": "other"}'
            ),
            patch.object(browser_bridge, "PROBE_SECONDS", 0.2),
        ):
            session.check_request = lambda _: None
            with self.assertRaisesRegex(RequestError, "did not answer"):
                session.wait_callback(8080, "abc")

    def test_single_helper_invocation_for_forward_open_and_release(self):
        req_id = uuid.uuid4().hex
        port = free_port()
        url = authorization_url(f"http://localhost:{port}/callback")
        _, payload, responses = self._run_request(req_id, url)
        self.assertEqual(payload["port"], port)
        self.assertTrue(payload["localhost"])
        self.assertTrue(payload["callback_ipv6"])
        self.assertEqual(payload["url"], url)
        self.assertEqual(
            payload["prompt"],
            approval_prompt("dev-sb", url, port, "your Windows browser"),
        )
        self.assertTrue(
            payload["prompt"].startswith(
                f"Open {ORIGIN} in your Windows browser for sandbox 'dev-sb'?"
            )
        )
        self.assertEqual(shown_url(payload["prompt"]), url)
        self.assertEqual(responses[-1], {"id": req_id})

    def test_single_helper_invocation_denied_and_no_port(self):
        req_denied = uuid.uuid4().hex
        req_noport = uuid.uuid4().hex
        url = AUTHORIZE + "?state=synthetic-state"
        _, _, responses = self._run_request(req_denied, url, "denied")
        self.assertEqual(responses[0]["id"], req_denied)
        self.assertIn("did not approve", responses[0]["error"])

        session, data, responses = self._run_request(req_noport, url)
        self.assertIsNone(data["port"])
        self.assertEqual(session.forwards, {})
        self.assertEqual(responses[0], {"id": req_noport})

    def test_helper_error_statuses_and_eof_release_helper(self):
        url = AUTHORIZE + "?state=synthetic-state"
        cases = [
            (b'{"status": "busy"}\n', "occupied on Windows"),
            (b'{"status": "no-ssh"}\n', "Windows OpenSSH Client"),
            (b'{"status": "not-ready"}\n', "callback forward did not start"),
            (b'{"status": "unknown"}\n', "Windows browser helper failed"),
            (b"", "stopped before reporting success"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                session, _ = self._make_session()
                proc = FakeHelperProcess(raw)
                with (
                    patch.object(
                        browser_bridge.WindowsDesktop, "launch", return_value=proc
                    ),
                    self.assertRaisesRegex(RequestError, expected),
                ):
                    session.handle_request(uuid.uuid4().hex, url)
                self.assertTrue(proc.released)

    def test_rate_limit_duplicate_id_and_max_forwards(self):
        url = AUTHORIZE + "?state=synthetic-state"
        session, _ = self._make_session()
        now = 100.0
        first_id = uuid.uuid4().hex

        with (
            patch.object(browser_bridge.time, "monotonic", side_effect=lambda: now),
            patch.object(
                browser_bridge.WindowsDesktop,
                "launch",
                side_effect=lambda *a: FakeHelperProcess(b'{"status": "opened"}\n'),
            ),
        ):
            session.handle_request(first_id, url)

            # Immediate second request hits the 3-second rate limit.
            now = 101.0
            with self.assertRaisesRegex(RequestError, "rate limited"):
                session.handle_request(uuid.uuid4().hex, url)

            # Replaying the same request_id is rejected even after the rate-limit window.
            now = 105.0
            with self.assertRaisesRegex(RequestError, "already used"):
                session.handle_request(first_id, url)

            # Filling MAX_FORWARDS blocks another callback forward until one expires.
            ports = [free_port() for _ in range(browser_bridge.MAX_FORWARDS + 1)]
            for port in ports[: browser_bridge.MAX_FORWARDS]:
                now += 4.0
                session.handle_request(
                    uuid.uuid4().hex, authorization_url(f"http://127.0.0.1:{port}/cb")
                )
            self.assertEqual(len(session.forwards), browser_bridge.MAX_FORWARDS)
            now += 4.0
            with self.assertRaisesRegex(RequestError, "active browser callback"):
                session.handle_request(
                    uuid.uuid4().hex,
                    authorization_url(f"http://127.0.0.1:{ports[-1]}/cb"),
                )
            for process, _ in session.forwards.values():
                browser_bridge.release_helper(process)

    def test_malformed_json_frame_does_not_crash_session(self):
        req_id = uuid.uuid4().hex
        url = AUTHORIZE + "?state=synthetic-state"
        _, _, responses = self._run_request(
            req_id, url, prefix=[b"{not-valid-json\n", b'"just-a-string"\n']
        )
        self.assertEqual(responses, [{"id": req_id}])

    def test_stop_sandbox_bridge_cleans_state_files(self):
        (self.directory / ACTIVE).touch()
        (self.directory / READY).touch()
        self.assertTrue(stop_sandbox_bridge(self.directory))
        self.assertFalse((self.directory / ACTIVE).exists())
        self.assertFalse((self.directory / READY).exists())

    def test_stop_waits_for_service_lock(self):
        with browser_bridge.service_lock(self.directory) as acquired:
            self.assertTrue(acquired)
            self.assertFalse(stop_sandbox_bridge(self.directory, wait_seconds=0.001))
        self.assertTrue(stop_sandbox_bridge(self.directory, wait_seconds=1))

    def test_macos_payload_has_no_windows_fields(self):
        req_id = uuid.uuid4().hex
        port = free_port()
        url = authorization_url(f"http://127.0.0.1:{port}/callback")
        _, data, responses = self._run_request(
            req_id,
            url,
            "denied",
            desktop=browser_bridge.MacDesktop(),
            fields={"ssh_args": ["-F", "c", "a"]},
        )
        self.assertIn("macOS did not approve", responses[-1]["error"])
        self.assertEqual(
            set(data),
            {
                "prompt",
                "url",
                "port",
                "localhost",
                "lease_seconds",
                "callback_ipv6",
                "ssh_args",
            },
        )
        self.assertTrue(
            data["prompt"].startswith(
                f"Open {ORIGIN} in your browser for sandbox 'dev-sb'?"
            )
        )

    def test_occupied_callback_port_is_refused_before_approval(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen(1)
            port = busy.getsockname()[1]
            session, _ = self._make_session(desktop=browser_bridge.MacDesktop())
            with (
                patch.object(browser_bridge.MacDesktop, "launch") as launch,
                self.assertRaisesRegex(RequestError, "on this Mac"),
            ):
                session.handle_request(
                    uuid.uuid4().hex, authorization_url(f"http://127.0.0.1:{port}/")
                )
            launch.assert_not_called()


class BrowserCommandTests(unittest.TestCase):
    def test_browser_enable_disable_and_status_lock_behavior(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            sandbox = SimpleNamespace(name="dev", path=path, record={"stopped": True})
            sandbox.load = lambda: sandbox
            with (
                patch.object(state, "select_sandbox", return_value=sandbox) as select,
                patch.object(browser_bridge, "desktop", return_value=object()),
                patch.object(os, "umask"),
                patch("sys.stdout", new_callable=io.StringIO) as out,
            ):
                sb.main(["browser", "status"])
                self.assertIn("dev: Browser handoff disabled.", out.getvalue())
                self.assertFalse((path / browser_bridge.SERVICE_LOCK).exists())

                sb.main(["browser", "enable", "--name", "dev"])
                self.assertEqual(select.call_args.args[1], "dev")
                self.assertTrue((path / browser_bridge.ENABLED).exists())

                sb.main(["browser", "disable"])
                self.assertIsNone(select.call_args.args[1])
                self.assertFalse((path / browser_bridge.ENABLED).exists())


class DesktopSelectionTests(unittest.TestCase):
    def select(self, platform="linux", env=None, windows=False, interop=()):
        with (
            patch.object(browser_bridge.sys, "platform", platform),
            patch.dict(os.environ, env or {}, clear=True),
            patch.object(state, "windows_launcher", return_value=windows),
            patch.object(browser_bridge.glob, "glob", return_value=list(interop)),
        ):
            return browser_bridge.desktop()

    def test_selects_desktop_from_launcher_state(self):
        managed = self.select(windows=True)
        self.assertIsInstance(managed, browser_bridge.WindowsDesktop)
        self.assertEqual(managed.distro, browser_bridge.MANAGED_DISTRO)
        helper = "C:\\x\\windows_browser.ps1"
        self.assertEqual(browser_bridge.desktop(helper).helper, helper)
        direct = self.select(
            env={"WSL_DISTRO_NAME": "My Ubuntu"},
            interop=["/proc/sys/fs/binfmt_misc/WSLInterop"],
        )
        self.assertEqual(
            (type(direct), direct.distro, direct.helper),
            (browser_bridge.WindowsDesktop, "My Ubuntu", None),
        )
        self.assertIsInstance(self.select("darwin"), browser_bridge.MacDesktop)
        self.assertIsNone(self.select())
        self.assertIsNone(
            self.select(env={"WSL_DISTRO_NAME": "Ubuntu"})
        )  # WSL without interop

    def test_validates_distro_names(self):
        for distro in ("Ubuntu-24.04", "my distro", "a_b.c"):
            self.assertEqual(browser_bridge.WindowsDesktop(distro).distro, distro)
        for distro in ("", "a" * 65, 'x"y', "x%y", "x&y", "x\ny", None):
            with self.subTest(distro=distro), self.assertRaises(ValueError):
                browser_bridge.WindowsDesktop(distro)

    def test_windows_forward_fields_reject_command_line_grammar(self):
        sandbox = SimpleNamespace(name="dev")
        with TemporaryDirectory() as directory:
            key = Path(directory) / "host_key"
            key.write_text("ssh-ed25519 " + "A" * 68, encoding="ascii")
            config = Path(directory) / "ssh_config"
            desktop = browser_bridge.WindowsDesktop("My Ubuntu")
            proxy = ["/state dir/openshell", "-g", "p"]
            with patch.object(state, "ssh_proxy_args", return_value=proxy):
                fields = desktop.forward_fields(sandbox, key, config)
            self.assertEqual((fields["distro"], fields["proxy"]), ("My Ubuntu", proxy))
            for bad in ('/state"dir', "/state%dir", "/state&dir"):
                with (
                    self.subTest(bad=bad),
                    patch.object(state, "ssh_proxy_args", return_value=[bad]),
                    self.assertRaises(ValueError),
                ):
                    desktop.forward_fields(sandbox, key, config)

    def test_macos_forward_fields_use_pinned_ssh_config(self):
        with patch.object(state, "ssh_alias", return_value="openshell-dev-abc"):
            fields = browser_bridge.MacDesktop().forward_fields(
                None, Path("/k"), Path("/tmp/x/ssh_config")
            )
        self.assertEqual(
            fields, {"ssh_args": ["-F", "/tmp/x/ssh_config", "openshell-dev-abc"]}
        )


class InteropTests(unittest.TestCase):
    def test_falls_back_to_a_live_interop_socket(self):
        with TemporaryDirectory() as directory:
            live = os.path.join(directory, "2_interop")
            server = socket.socket(socket.AF_UNIX)
            self.addCleanup(server.close)
            server.bind(live)
            server.listen(1)
            stale = os.path.join(directory, "1_interop")
            with (
                patch.dict(
                    os.environ, {"WSL_INTEROP": os.path.join(directory, "gone")}
                ),
                patch.object(browser_bridge.glob, "glob", return_value=[stale, live]),
            ):
                self.assertEqual(browser_bridge.interop_env()["WSL_INTEROP"], live)

    def test_missing_interop_is_reported_by_status(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(browser_bridge.glob, "glob", return_value=[]),
            self.assertRaises(browser_bridge.DesktopUnavailable) as error,
        ):
            browser_bridge.interop_env()
        with TemporaryDirectory() as directory:
            path = Path(directory)
            sandbox = SimpleNamespace(
                name="dev", path=path, record={}, load=lambda: None
            )
            (path / browser_bridge.ENABLED).touch()
            browser_bridge.set_unavailable(sandbox, str(error.exception))
            with (
                patch.object(state, "locked_state"),
                patch("sys.stdout", new_callable=io.StringIO) as out,
            ):
                browser_bridge.command(sandbox, "status")
            self.assertIn(
                "dev: Browser handoff enabled, unavailable: WSL interoperability",
                out.getvalue(),
            )
            (path / browser_bridge.READY).touch()
            with (
                patch.object(state, "locked_state"),
                patch.object(
                    browser_bridge, "service_lock", return_value=nullcontext(False)
                ),
                patch("sys.stdout", new_callable=io.StringIO) as out,
            ):
                (path / browser_bridge.ACTIVE).touch()
                browser_bridge.command(sandbox, "status")
                browser_bridge.command(sandbox, "disable")
            # A running service whose desktop became unreachable still reports why.
            self.assertIn(
                "dev: Browser handoff enabled, unavailable: WSL interoperability",
                out.getvalue(),
            )
            for marker in (ACTIVE, READY, browser_bridge.UNAVAILABLE):
                self.assertFalse((path / marker).exists())

    def test_windows_worker_replaces_detached_worker(self):
        path = Path(self.enterContext(TemporaryDirectory()))
        sandbox = SimpleNamespace(path=path, record={}, load=lambda: None)
        (path / browser_bridge.ENABLED).touch()
        detached = browser_bridge.WindowsDesktop(browser_bridge.MANAGED_DISTRO)
        windows = browser_bridge.WindowsDesktop(
            browser_bridge.MANAGED_DISTRO, "helper.ps1"
        )
        started = threading.Event()
        owners = []

        def session(sandbox, desktop, limits):
            owners.append(desktop)
            if desktop is detached:
                started.set()
                for _ in range(300):
                    if not (path / ACTIVE).exists():
                        return
                    time.sleep(0.01)
            stop_sandbox_bridge(path)

        with (
            patch.object(browser_bridge.WindowsDesktop, "check"),
            patch.object(browser_bridge, "start_session", session),
        ):
            worker = threading.Thread(
                target=browser_bridge.serve, args=(sandbox, detached)
            )
            worker.start()
            self.assertTrue(started.wait(2))
            browser_bridge.serve(sandbox, windows)
            worker.join(4)
            self.assertFalse(worker.is_alive())
        self.assertEqual(owners, [detached, windows])

    def test_deleted_sandbox_stays_deleted(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "removed"
        self.assertTrue(browser_bridge.serve_once(SimpleNamespace(path=path), None))
        self.assertFalse(path.exists())

    def test_failed_sessions_record_the_reason_and_back_off(self):
        box = registered_sandbox(Path(self.enterContext(TemporaryDirectory())), "dev")
        (box.path / browser_bridge.ENABLED).touch()
        failures = [
            ValueError("needs Python 3"),
            subprocess.SubprocessError("gateway down"),
        ]
        attempts = []

        def fail(*_):
            attempts.append(time.monotonic())
            raise failures[len(attempts) % 2]

        with (
            patch.object(browser_bridge, "start_session", side_effect=fail),
            patch.object(browser_bridge, "RETRY", 0.05),
            patch.object(
                inventory,
                "observed_status",
                side_effect=lambda _: (
                    "running",
                    "running" if len(attempts) < 5 else "stopped",
                ),
            ),
        ):
            browser_bridge.serve_once(box, SimpleNamespace(check=lambda: None))
        self.assertEqual(
            (box.path / browser_bridge.UNAVAILABLE).read_text(),
            "SubprocessError: gateway down",
        )
        self.assertEqual(len(attempts), 5)
        self.assertGreaterEqual(attempts[-1] - attempts[0], 0.05 + 0.1 + 0.2 + 0.4)


def wait_for(condition, seconds=10):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if condition():
            return True
        time.sleep(0.02)
    return False


# Added to the hook that the broker sends: a private address, a PID to end the session, and one slow probe reply.
GUEST = """
ADDRESS = {address!r}
Path.home().joinpath("pid.new").write_text(str(__import__("os").getpid()))
Path.home().joinpath("pid.new").replace(Path.home() / "pid")
if (Path.home() / "early").exists():
    send = lambda stream, message, real=send: (
        stream.write(encode_frame(message) + (Path.home() / "early").read_bytes()), stream.flush())
def callback_address(port, real=callback_address):
    delay = Path.home() / "delay"
    if delay.exists():
        seconds = float(delay.read_text())
        delay.unlink()
        __import__("time").sleep(seconds)
    return real(port)
"""


class FakeDesktop:
    label = "macOS"
    browser = "your browser"
    where = "on this Mac"
    no_ssh = ""
    helper: str

    def __init__(self):
        self.helpers = []

    def check(self):
        pass

    def probe_addresses(self, localhost):
        return []

    def forward_fields(self, *_):
        return {}

    def launch(self, data):
        program = 'import sys; sys.stdin.readline(); print(\'{"status": "opened"}\', flush=True); sys.stdin.read()'
        self.helpers.append(browser_bridge.popen([sys.executable, "-c", program], data))
        return self.helpers[-1]


@unittest.skipUnless(
    sys.platform.startswith("linux"), "the hook uses an abstract socket"
)
class BrokerTests(unittest.TestCase):
    """The broker with its real sandbox side, over a local stand-in for SSH."""

    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.home, programs = directory / "home", directory / "bin"
        self.home.mkdir()
        programs.mkdir()
        ssh = programs / "ssh"
        ssh.write_text('#!/bin/sh\nfor command; do :; done\nexec sh -c "$command"\n')
        ssh.chmod(0o755)
        address = f"\0{directory}"
        hook = browser_bridge.HOOK_SOURCE + GUEST.format(address=address).encode()
        self.status = ("running", "running")
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "HOME": str(self.home),
                    "PATH": f"{programs}{os.pathsep}{os.environ['PATH']}",
                },
            )
        )
        for target, name, value in (
            (browser_bridge, "HOOK_SOURCE", hook),
            (browser_hook, "ADDRESS", address),
            (state, "ssh_config", lambda *_, **__: ""),
            (state.Sandbox, "metadata", lambda _: {}),
            (inventory, "observed_status", lambda _: self.status),
            (browser_bridge, "RETRY", 0.1),
            (browser_bridge, "REQUEST_INTERVAL", 0),
        ):
            self.enterContext(patch.object(target, name, value))
        self.box = registered_sandbox(directory / "state", "dev")
        (self.box.path / browser_bridge.ENABLED).touch()
        self.desktop = FakeDesktop()
        listener = self.enterContext(socket.create_server(("127.0.0.1", 0)))
        self.port = listener.getsockname()[1]
        self.worker = threading.Thread(
            target=browser_bridge.serve, args=(self.box, self.desktop)
        )
        self.worker.start()
        self.addCleanup(self.worker.join, 10)
        self.addCleanup(stop_sandbox_bridge, self.box.path)
        self.assertTrue(wait_for(self.ready))

    def ready(self):
        return (self.box.path / READY).exists()

    def browser_open(self):
        browser_hook.browser_open(authorization_url(f"http://127.0.0.1:{self.port}/"))

    def pid(self):
        return int((self.home / "pid").read_text())

    def drop_session(self):
        os.kill(self.pid(), signal.SIGKILL)

    def assert_leaves(self):
        self.worker.join(3)
        self.assertFalse(self.worker.is_alive())
        self.assertTrue(stop_sandbox_bridge(self.box.path, wait_seconds=0.1))

    def test_slow_probe_reply_succeeds(self):
        (self.home / "delay").write_text("0.7")
        self.browser_open()
        self.assertEqual(len(self.desktop.helpers), 1)

    def test_late_probe_reply_fails_only_its_own_request(self):
        pid = self.pid()
        (self.home / "delay").write_text("1.5")
        with (
            patch.object(browser_bridge, "PROBE_SECONDS", 0.3),
            self.assertRaisesRegex(ValueError, "did not answer"),
        ):
            self.browser_open()
        self.assertEqual(self.desktop.helpers, [])
        self.browser_open()
        self.assertEqual(len(self.desktop.helpers), 1)
        self.assertEqual(self.pid(), pid)

    def test_dropped_session_releases_callbacks_and_reconnects(self):
        self.browser_open()
        pid = self.pid()
        self.drop_session()
        self.assertTrue(wait_for(lambda: self.desktop.helpers[0].poll() is not None))
        self.assertTrue(wait_for(lambda: self.pid() != pid and self.ready()))
        self.browser_open()  # The same port is free again.
        self.assertEqual(len(self.desktop.helpers), 2)

    def test_rate_limit_holds_across_sessions(self):
        with patch.object(browser_bridge, "REQUEST_INTERVAL", 60):
            self.browser_open()
            pid = self.pid()
            self.drop_session()
            self.assertTrue(wait_for(lambda: self.pid() != pid and self.ready()))
            with self.assertRaisesRegex(ValueError, "rate limited"):
                self.browser_open()

    def test_request_that_arrives_with_the_ready_message_is_served(self):
        frame = browser_hook.encode_frame({"id": uuid.uuid4().hex, "url": ORIGIN + "/"})
        (self.home / "early").write_bytes(frame)
        self.drop_session()
        self.assertTrue(wait_for(lambda: self.desktop.helpers))

    def test_stop_ends_a_hanging_status_query(self):
        release, asked = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def hang(_):
            asked.set()
            release.wait(20)
            return self.status

        with patch.object(inventory, "observed_status", hang):
            self.drop_session()
            self.assertTrue(asked.wait(5))
            stop_sandbox_bridge(self.box.path)
            self.assert_leaves()

    def test_stop_ends_a_session_that_reads_no_replies(self):
        # Requests without a pause, as from a hostile sandbox. Each gets a reply that nothing reads.
        frame = browser_hook.encode_frame({"id": "a" * 32, "url": "x"})
        (self.home / "early").write_bytes(frame)
        hostile = (
            browser_bridge.HOOK_SOURCE
            + b"""
def serve(source):
    send(sys.stdout.buffer, {"ready": True})
    while True:
        sys.stdout.buffer.write((Path.home() / "early").read_bytes() * 100)
"""
        )
        self.enterContext(patch.object(browser_bridge, "HOOK_SOURCE", hostile))
        self.drop_session()
        self.assertTrue(wait_for(lambda: not self.ready()))
        self.assertTrue(wait_for(self.ready))
        time.sleep(1)
        stop_sandbox_bridge(self.box.path)
        self.assert_leaves()

    def test_status_is_not_ready_while_a_killed_broker_is_replaced(self):
        stop_sandbox_bridge(self.box.path, wait_seconds=5)
        self.worker.join(5)
        (self.box.path / READY).touch()
        seen = []

        def session(*_):
            seen.append(self.ready())
            stop_sandbox_bridge(self.box.path)

        with patch.object(browser_bridge, "start_session", session):
            browser_bridge.serve(self.box, self.desktop)
        self.assertEqual(seen, [False])

    def test_stop_ends_a_session(self):
        self.browser_open()
        self.assertTrue(stop_sandbox_bridge(self.box.path, wait_seconds=3))
        self.assert_leaves()
        self.assertIsNotNone(self.desktop.helpers[0].poll())

    def test_stop_ends_a_stalled_request(self):
        (self.home / "delay").write_text("30")
        errors = []

        def request():
            try:
                self.browser_open()
            except (OSError, ValueError) as error:
                errors.append(error)

        tool = threading.Thread(target=request)
        with patch.object(browser_bridge, "PROBE_SECONDS", 30):
            tool.start()
            self.assertTrue(wait_for(lambda: not (self.home / "delay").exists()))
            stop_sandbox_bridge(self.box.path)
            self.assert_leaves()
        tool.join(5)
        self.assertEqual(len(errors), 1)

    def test_disable_ends_the_retry_delay(self):
        self.status = ("unreachable", "unknown")
        with patch.object(browser_bridge, "RETRY", 60):
            self.drop_session()
            self.assertTrue(wait_for(lambda: not self.ready()))
            time.sleep(0.4)
            self.assertTrue(self.worker.is_alive())
            with patch("sys.stdout", new_callable=io.StringIO):
                browser_bridge.command(self.box, "disable")
            self.assert_leaves()

    def test_windows_helper_takes_over_during_the_retry_delay(self):
        self.status = ("unreachable", "unknown")
        with patch.object(browser_bridge, "RETRY", 60):
            self.drop_session()
            self.assertTrue(wait_for(lambda: not self.ready()))
            time.sleep(0.4)
            detached, windows = self.worker, FakeDesktop()
            windows.helper = "windows_browser.ps1"
            self.worker = threading.Thread(
                target=browser_bridge.serve, args=(self.box, windows)
            )
            self.addCleanup(self.worker.join, 10)
            self.addCleanup(stop_sandbox_bridge, self.box.path)
            self.worker.start()
            detached.join(3)
            self.assertFalse(detached.is_alive())
            self.assertTrue(wait_for(self.ready))
            self.browser_open()
        self.assertEqual((len(self.desktop.helpers), len(windows.helpers)), (0, 1))

    def test_leaves_a_sandbox_that_is_gone(self):
        for case in ("stopped elsewhere", "unreachable", "stopped", "unregistered"):
            with (
                self.subTest(case=case),
                patch.object(browser_bridge, "GONE_SECONDS", 0.2),
            ):
                if not self.worker.is_alive():
                    self.status = ("running", "running")
                    self.worker = threading.Thread(
                        target=browser_bridge.serve, args=(self.box, self.desktop)
                    )
                    self.worker.start()
                    self.assertTrue(wait_for(self.ready))
                if case == "stopped elsewhere":
                    self.status = ("running", "stopped")
                elif case == "unreachable":
                    self.status = ("unreachable", "unknown")
                elif case == "stopped":
                    self.box.save(stopped=True)
                else:
                    state.unregister(self.box.root, self.box)
                self.drop_session()
                self.assert_leaves()
                self.box.save(stopped=False)


if __name__ == "__main__":
    unittest.main()
