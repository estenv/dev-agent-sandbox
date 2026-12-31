import errno
import io
import json
import os
import signal
import socket
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import macos_browser

URL = "https://login.example.test/authorize?state=secret-state"
PROMPT = (
    "Open https://login.example.test in your browser for sandbox 'dev'?\n\nFull address:\n"
    + URL
)


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class FakeChild:
    pid = 4242

    def __init__(self, exits=False):
        self.code = 1 if exits else None
        self.killed = False

    def poll(self):
        return self.code

    def kill(self):
        self.killed = True
        self.code = -9

    def wait(self):
        return self.code


class HelperTest(unittest.TestCase):
    def setUp(self):
        for sig in (signal.SIGTERM, signal.SIGHUP):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))

    def run_raw(
        self,
        payload,
        *,
        approve=b"Allow\n",
        approve_code=0,
        open_code=0,
        listening_addrs=None,
        child_exits=False,
        close_stdin=True,
        ssh="/usr/bin/ssh",
        approve_error=None,
        broker_gone=False,
    ):
        calls, children, open_fds, prompts = [], [], set(), []

        def close_write():
            if write in open_fds:
                open_fds.discard(write)
                os.close(write)

        def run(argv, **kwargs):
            calls.append(argv)
            if argv == ["osascript", "-l", "JavaScript", "-e", macos_browser.APPROVE]:
                prompts.append(kwargs["input"].decode())
                if approve_error:
                    raise approve_error
                if broker_gone:
                    close_write()
                return subprocess.CompletedProcess(argv, approve_code, approve, b"")
            if argv == ["osascript", "-l", "JavaScript", "-e", macos_browser.OPEN]:
                self.assertEqual(kwargs["input"], URL.encode())
                if close_stdin:
                    close_write()
                return subprocess.CompletedProcess(argv, open_code, None, None)
            lines = [b"p4242"] + [
                f"n{addr}".encode() for addr in (listening_addrs or ())
            ]
            out = b"\n".join(lines) + b"\n" if listening_addrs else b""
            return subprocess.CompletedProcess(argv, 0, out, b"")

        def popen(argv, **kwargs):
            calls.append(argv)
            children.append(FakeChild(child_exits))
            return children[-1]

        read, write = os.pipe()
        open_fds.add(write)
        if payload:
            os.write(write, payload)
        else:
            close_write()
        now = 0.0
        poll = macos_browser.select.select

        def advance(seconds):
            nonlocal now
            now += seconds

        def wait(readers, writers, errors, timeout):
            result = poll(readers, writers, errors, 0)
            if not result[0]:
                advance(timeout)
            return result

        out = io.StringIO()
        with (
            patch.object(macos_browser.subprocess, "run", run),
            patch.object(macos_browser.subprocess, "Popen", popen),
            patch.object(
                macos_browser.shutil,
                "which",
                lambda name: ssh if name == "ssh" else None,
            ),
            patch.object(macos_browser, "READY_SECONDS", 0.3),
            patch.object(macos_browser.time, "monotonic", lambda: now),
            patch.object(macos_browser.select, "select", wait),
            patch.object(macos_browser.time, "sleep", advance),
            patch.object(macos_browser.sys, "stdout", out),
        ):
            macos_browser.main(read)
        os.close(read)
        close_write()
        for argv in calls:
            self.assertFalse(any("secret-state" in arg for arg in argv))
        statuses = [json.loads(line)["status"] for line in out.getvalue().splitlines()]
        self.prompts = prompts
        return statuses, calls, children

    def run_helper(
        self,
        port=None,
        *,
        localhost=False,
        callback_ipv6=False,
        listening=True,
        listening_addrs=None,
        lease=1,
        **kwargs,
    ):
        request = {
            "prompt": PROMPT,
            "url": URL,
            "port": port,
            "localhost": localhost,
            "lease_seconds": lease,
            "callback_ipv6": callback_ipv6,
            "ssh_args": ["-F", "/state/ssh_config", "openshell-dev"] if port else [],
        }
        if listening_addrs is None and listening and port:
            listening_addrs = [f"127.0.0.1:{port}"]
            if localhost:
                listening_addrs.append(f"[::1]:{port}")
        return self.run_raw(
            json.dumps(request).encode() + b"\n",
            listening_addrs=listening_addrs,
            **kwargs,
        )

    def test_allowed_without_port_skips_ssh(self):
        statuses, calls, children = self.run_helper()
        self.assertEqual(statuses, ["opened"])
        # The dialog shows the broker's prompt, full URL included, read from stdin.
        self.assertEqual(self.prompts, [PROMPT])
        self.assertEqual(children, [])
        self.assertFalse(any(argv[0] == "/usr/bin/ssh" for argv in calls))

    def test_denied_timeout_and_osascript_failure(self):
        for kwargs in (
            {"approve": b"Deny\n"},
            {"approve": b"Unexpected\n"},
            {"approve": b""},
            {"approve": b"", "approve_code": 1},
            {"approve_error": subprocess.TimeoutExpired("osascript", 45)},
            {"approve_error": FileNotFoundError()},
        ):
            with self.subTest(kwargs=kwargs):
                statuses, calls, children = self.run_helper(port=free_port(), **kwargs)
                self.assertEqual(statuses, ["denied"])
                self.assertEqual((len(calls), children), (1, []))

    def test_invalid_requests_fail_before_prompt_or_ssh(self):
        base = {
            "prompt": PROMPT,
            "url": URL,
            "port": None,
            "localhost": False,
            "lease_seconds": 60,
            "callback_ipv6": False,
            "ssh_args": [],
        }
        bad_payloads = [
            b"",
            b"not-json\n",
            b"x" * (macos_browser.MAX_REQUEST + 1) + b"\n",
            json.dumps({**base, "prompt": ""}).encode() + b"\n",
            json.dumps({**base, "prompt": None}).encode() + b"\n",
            json.dumps({**base, "prompt": "Open\u202e"}).encode() + b"\n",
            json.dumps({**base, "prompt": "Open\r\x1b[2J"}).encode() + b"\n",
            json.dumps(
                {**base, "prompt": "x" * (macos_browser.MAX_PROMPT + 1)}
            ).encode()
            + b"\n",
            json.dumps({**base, "port": 0}).encode() + b"\n",
            json.dumps({**base, "port": 65536}).encode() + b"\n",
            json.dumps({**base, "lease_seconds": "60"}).encode() + b"\n",
            json.dumps({**base, "port": 8080, "ssh_args": [123]}).encode() + b"\n",
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload[:40]):
                statuses, calls, children = self.run_raw(payload)
                self.assertEqual(statuses, ["failed"])
                self.assertEqual((calls, children), ([], []))

    def test_invalid_forward_arguments_fail_before_approval(self):
        base = {
            "prompt": PROMPT,
            "url": URL,
            "port": 8080,
            "lease_seconds": 60,
            "localhost": False,
            "callback_ipv6": False,
        }
        for args in (
            None,
            [],
            "abc",
            ["-F", "config"],
            ["-i", "config", "alias"],
            ["-F", "", "alias"],
            ["-F", "config", "bad\n"],
            ["-F", 1, "alias"],
            ["-F", "config", "alias", "extra"],
        ):
            with self.subTest(args=args):
                request = base if args is None else {**base, "ssh_args": args}
                self.assertEqual(
                    self.run_raw(json.dumps(request).encode() + b"\n"),
                    (["failed"], [], []),
                )

    def test_broker_gone_before_forward_opens_nothing(self):
        for port in (None, free_port()):
            statuses, calls, children = self.run_helper(port=port, broker_gone=True)
            self.assertEqual((statuses, children, len(calls)), (["failed"], [], 1))

    def test_missing_ssh(self):
        statuses, _, children = self.run_helper(port=free_port(), ssh=None)
        self.assertEqual((statuses, children), (["no-ssh"], []))

    def test_not_ready_when_ssh_exits_or_never_listens(self):
        port = free_port()
        for kwargs in (
            {"child_exits": True},
            {"listening": False},
            {
                "localhost": True,
                "listening_addrs": [f"127.0.0.1:{port}"],
            },  # Missing ::1 listener
        ):
            with self.subTest(kwargs=kwargs):
                statuses, calls, children = self.run_helper(port=port, **kwargs)
                self.assertEqual(statuses, ["not-ready"])
                self.assertNotIn(
                    ["osascript", "-l", "JavaScript", "-e", macos_browser.OPEN], calls
                )
                self.assertIsNotNone(children[0].poll())

    def test_browser_failure_releases_forward(self):
        statuses, _, children = self.run_helper(port=free_port(), open_code=1)
        self.assertEqual(statuses, ["failed"])
        self.assertTrue(children[0].killed)

    def test_localhost_without_ipv6(self):
        port = free_port()
        for code in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
            with (
                self.subTest(code=code),
                patch.object(socket, "socket", side_effect=OSError(code, "no IPv6")),
            ):
                statuses, calls, _ = self.run_helper(
                    port=port, localhost=True, listening_addrs=[f"127.0.0.1:{port}"]
                )
                self.assertEqual(statuses, ["opened"])
                command = next(argv for argv in calls if argv[0] == "/usr/bin/ssh")
                self.assertEqual(command.count("-L"), 1)
                self.assertIn(f"127.0.0.1:{port}:127.0.0.1:{port}", command)

    def test_forward_binds_loopback_families_and_targets_callback_family(self):
        port = free_port()
        for localhost, callback_ipv6, expected_forwards in (
            (False, False, [f"127.0.0.1:{port}:127.0.0.1:{port}"]),
            (
                True,
                False,
                [
                    f"127.0.0.1:{port}:127.0.0.1:{port}",
                    f"[::1]:{port}:127.0.0.1:{port}",
                ],
            ),
            (
                True,
                True,
                [f"127.0.0.1:{port}:[::1]:{port}", f"[::1]:{port}:[::1]:{port}"],
            ),
            (False, True, [f"127.0.0.1:{port}:[::1]:{port}"]),
        ):
            with self.subTest(localhost=localhost, callback_ipv6=callback_ipv6):
                statuses, calls, children = self.run_helper(
                    port=port, localhost=localhost, callback_ipv6=callback_ipv6
                )
                self.assertEqual(statuses, ["opened"])
                ssh_cmd = next(argv for argv in calls if argv[0] == "/usr/bin/ssh")
                forwards = [
                    ssh_cmd[i + 1] for i, arg in enumerate(ssh_cmd) if arg == "-L"
                ]
                self.assertEqual(forwards, expected_forwards)
                self.assertEqual(
                    ssh_cmd[-3:], ["-F", "/state/ssh_config", "openshell-dev"]
                )
                self.assertTrue(children[0].killed)

    def test_lease_expiry_kills_ssh(self):
        statuses, _, children = self.run_helper(
            port=free_port(), lease=1, close_stdin=False
        )
        self.assertEqual(statuses, ["opened"])
        self.assertTrue(children[0].killed)


if __name__ == "__main__":
    unittest.main()
