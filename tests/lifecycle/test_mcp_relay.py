"""Host MCP servers: the relay with its real sandbox side and a real server, over a local stand-in for SSH."""

import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import inventory
import mcp_relay
import mcp_relay_guest
import services
import state
from mcp_client import Client
from sandbox_fixtures import registered_sandbox

SERVER = [sys.executable, str(Path(__file__).with_name("mcp_server.py"))]
TOOLS = ["echo", "big", "slow", "env", "calls", "crash", "linger", "received"]


def wait_for(condition, seconds=20):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if condition():
            return True
        time.sleep(0.05)
    return False


def gone(pid):
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return True
    # A test container may have no init process that reaps orphans.
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"


@unittest.skipUnless(
    sys.platform.startswith("linux"), "the sandbox side uses an abstract socket"
)
class RelayTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home, programs = directory / "home", directory / "bin"
        home.mkdir()
        programs.mkdir()
        ssh = programs / "ssh"
        self.ssh_pid = home / "ssh.pid"
        ssh.write_text(
            '#!/bin/sh\necho $$ > "$HOME/ssh.pid"\nfor command; do :; done\nexec sh -c "$command"\n'
        )
        ssh.chmod(0o755)
        self.enterContext(
            mock.patch.dict(
                os.environ,
                {
                    "HOME": str(home),
                    "PATH": f"{programs}{os.pathsep}{os.environ['PATH']}",
                },
            )
        )
        self.enterContext(
            mock.patch.object(
                state, "temp_ssh_config", lambda *_: nullcontext("config")
            )
        )
        self.enterContext(mock.patch.object(state.Sandbox, "metadata", lambda _: {}))
        self.enterContext(mock.patch.object(services, "CHECK_INTERVAL", 0.1))
        self.observed = self.enterContext(
            mock.patch.object(
                inventory, "observed_status", return_value=("running", "running")
            )
        )
        self.enterContext(mock.patch.object(mcp_relay, "RETRY", 0.2))
        self.enterContext(mock.patch.object(mcp_relay, "TICK", 0.05))
        self.enterContext(mock.patch.object(mcp_relay, "STOP_TIMEOUT", 0.5))
        option = {
            "id": "fixture",
            "host_mcp": {
                "test": {
                    "command": SERVER,
                    "tools": TOOLS,
                    "env": {"FROM_MODULE": "yes"},
                },
                "missing": {"command": [str(directory / "missing")], "tools": ["*"]},
            },
        }
        self.box = registered_sandbox(
            directory / "state", "dev", creation_plan={"options": [option]}
        )
        self.clients = []
        self.service = threading.Thread(target=mcp_relay.serve, args=(self.box,))
        self.service.start()
        self.addCleanup(self.stop)
        self.assertTrue(
            wait_for(lambda: mcp_relay.summary(self.box, "running") == "ready"),
            self.events(),
        )

    def stop(self):
        for client in self.clients:
            client.process.kill()
            client.close()
        mcp_relay.stop(self.box)
        self.service.join(20)
        self.assertFalse(self.service.is_alive())
        self.assertTrue(
            wait_for(lambda: self.kinds().count("open") == self.kinds().count("close"))
        )

    def client(self, name="test"):
        client = Client(name)
        self.clients.append(client)
        return client

    def opened(self):
        client = self.client()
        client.open()
        return client

    def events(self):
        path = self.box.path / mcp_relay.LOG
        return (
            [json.loads(line) for line in path.read_text().splitlines()]
            if path.exists()
            else []
        )

    def kinds(self):
        return [event["event"] for event in self.events()]

    def run_client(self, *args):
        return subprocess.run(
            [Path.home() / ".local/bin/sandbox-mcp", *args],
            check=False,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=20,
        )

    def test_clients_get_only_the_allowed_tools(self):
        self.assertEqual(self.run_client().stdout.split(), ["missing", "test"])
        self.assertIn("no MCP server", self.run_client("other").stderr)
        client = self.client()
        opened = client.open()
        self.assertEqual(opened["capabilities"], {"tools": {}})
        self.assertEqual(
            opened["instructions"], "{}"
        )  # What the server saw of the client's capabilities.
        self.assertEqual(
            [tool["name"] for tool in client.request("tools/list")["result"]["tools"]],
            TOOLS,
        )
        text = 'blåbær "quoted" 漢字\n'
        self.assertTrue(client.tool("echo", text=text).endswith(text))
        self.assertEqual(client.tool("env", variable="FROM_MODULE"), "yes")

    def test_refused_and_ambiguous_messages_never_reach_the_server(self):
        client = self.opened()
        self.assertIn("does not allow", client.tool("forbidden"))
        for method in (
            "resources/list",
            "prompts/list",
            "completion/complete",
            ["tools/call"],
            {},
        ):
            self.assertIn("does not allow", client.request(method)["error"]["message"])
        call = b'{"jsonrpc":"2.0","id":77,"method":"tools/call","params":{%s,"arguments":{}}}'
        client.raw(call % b'"name":"forbidden","name":"echo"')
        self.assertIn("result", client.receive())
        for message in (
            call % b'"name":"echo","name":"forbidden"',
            b"[" + call % b'"name":"forbidden"' + b"]",
            b"not json",
            b"[" * 100_000,
            b"9" * 10_000,
            call.replace(b"77", b"true") % b'"name":"echo"',
        ):
            client.raw(message)
            self.assertIn("error", client.receive())
        for name in (None, 5, ["echo"], {"a": 1}, "Echo", "echo "):
            self.assertIn("does not allow", client.tool(name))
        client.raw(
            b'{"jsonrpc":"2.0","method":"tools/call","params":{"name":"forbidden"}}'
        )
        self.assertEqual(client.tool("calls").split(), ["echo", "calls"])
        self.assertIn(
            "forbidden",
            [
                event.get("tool")
                for event in self.events()
                if event["event"] == "refused"
            ],
        )

    def test_servers_get_only_known_keys(self):
        client = self.opened()
        before = len(json.loads(client.tool("received")))
        # Some servers ignore the case of keys, for a few letters beyond ASCII too, and use the last match.
        call = {"name": "forbidden"}
        folded = {"Method": "tools/call", "ID": 99, "Params": call, "param\u017f": call}
        capabilities = "io.modelcontextprotocol/clientCapabilities"
        kept = {
            "progressToken": "p",
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "traceparent": "x",
        }
        meta, sent_meta = (
            {"_meta": {**kept, capabilities: {}}},
            {"_meta": {**kept, capabilities: {"sampling": {}}}},
        )
        expected = []
        for number, (method, params, extra) in enumerate(
            (
                (
                    "tools/call",
                    {"name": "echo", "arguments": {"text": "a", "Name": "b"}, **meta},
                    {
                        "Name": "forbidden",
                        "Arguments": {},
                        "task": {},
                        "inputResponses": {},
                        "requestState": "x",
                    },
                ),
                (
                    "initialize",
                    {
                        "protocolVersion": "2025-06-18",
                        "clientInfo": {"name": "test"},
                        "capabilities": {},
                        **meta,
                    },
                    {"Capabilities": {"sampling": {}}},
                ),
                ("ping", meta, call),
                ("ping", None, {}),
                ("tools/list", {"cursor": "next", **meta}, {"Cursor": "other"}),
                ("notifications/initialized", meta, call),
                ("notifications/initialized", None, {}),
                (
                    "notifications/cancelled",
                    {"requestId": 98, "reason": "done", **meta},
                    {"RequestId": 97},
                ),
                (
                    "notifications/progress",
                    {
                        "progressToken": 1,
                        "progress": 1,
                        "total": 2,
                        "message": "half",
                        **meta,
                    },
                    {"Progress": 3},
                ),
            )
        ):
            message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
            if not method.startswith("notifications/"):
                message["id"] = f"request-{number}"
            sent: dict[str, Any] = {**message, **folded}
            if params is not None:
                message["params"], sent["params"] = (
                    params,
                    {**params, **extra, **sent_meta},
                )
            expected.append(message)
            client.raw(json.dumps(sent).encode())
            if "id" in message:
                self.assertIn("result", client.receive())
        received = json.loads(client.tool("received"))[before:-1]
        # Leaves out the relay's answer to the server's own request.
        self.assertEqual(
            [message for message in received if "method" in message], expected
        )

    def test_large_results(self):
        client = self.opened()
        self.assertEqual(len(client.tool("big", bytes=1_000_000)), 1_000_000)
        self.assertIn("limit", client.tool("big", bytes=5_000_000))
        self.assertTrue(client.tool("echo", text="still here").endswith("still here"))

    def test_a_client_that_stops_reading_does_not_hold_up_others(self):
        stuck, other = self.opened(), self.opened()
        for number in range(8):
            stuck.raw(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 100 + number,
                        "method": "tools/call",
                        "params": {"name": "big", "arguments": {"bytes": 1_000_000}},
                    }
                ).encode()
            )
        time.sleep(1)
        started = time.monotonic()
        self.assertTrue(other.tool("echo", text="on").endswith("on"))
        self.assertLess(time.monotonic() - started, 5)

    def test_clients_have_their_own_servers_which_end_with_them(self):
        killed, lingering, crashed = self.opened(), self.opened(), self.opened()
        pids = [
            client.tool("echo").split()[0] for client in (killed, lingering, crashed)
        ]
        self.assertEqual(len(set(pids)), 3)
        pids += lingering.tool("linger").split()
        killed.process.kill()
        lingering.process.stdin.close()
        crashed.raw(
            b'{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"crash"}}'
        )
        self.assertIsNone(crashed.receive())
        self.assertIn("sandbox logs --mcp", crashed.process.stderr.read().decode())
        for pid in pids:
            self.assertTrue(wait_for(lambda pid=pid: gone(pid)), pid)

    def test_a_server_that_does_not_start_is_reported(self):
        client = self.client("missing")
        self.assertIsNone(client.receive())
        with redirect_stdout(io.StringIO()) as output:
            mcp_relay.print_log(self.box)
        self.assertRegex(output.getvalue(), "missing  failed  reason=.*No such file")

    def test_connection_limit(self):
        for _ in range(mcp_relay_guest.MAX_CLIENTS):
            self.opened()
        self.assertIn("Too many", self.client().process.stderr.read().decode())
        self.clients[0].process.kill()
        self.assertTrue(wait_for(lambda: "close" in self.kinds()))
        self.opened()

    def test_replacement_connects_without_stale_readiness(self):
        self.stop()
        ready = self.box.path / mcp_relay.READY
        ready.touch()

        def connecting(owner):
            self.assertEqual(mcp_relay.summary(self.box, "running"), "connecting")
            ready.touch()
            raise RuntimeError("interrupted")

        with (
            mock.patch.object(mcp_relay.Relay, "run", side_effect=connecting),
            self.assertRaises(RuntimeError),
        ):
            mcp_relay.serve(self.box)
        self.assertFalse(ready.exists())
        self.assertFalse((self.box.path / mcp_relay.OWNER).exists())

    def test_external_stop_ends_connected_relay(self):
        self.observed.return_value = ("running", "stopped")
        self.service.join(3)
        self.assertFalse(self.service.is_alive())

    def test_prolonged_outage_ends_connected_relay(self):
        with mock.patch.object(services, "GONE_SECONDS", 0.1):
            self.observed.return_value = ("unreachable", "unknown")
            self.service.join(3)
            self.assertFalse(self.service.is_alive())

    def test_unregister_ends_connected_relay(self):
        state.unregister(self.box.root, self.box)
        self.service.join(3)
        self.assertFalse(self.service.is_alive())

    def test_reconnects_until_stopped(self):
        client = self.opened()
        pid = client.tool("echo").split()[0]
        os.kill(int(self.ssh_pid.read_text()), signal.SIGTERM)
        self.assertIsNone(client.receive())
        self.assertTrue(wait_for(lambda: gone(pid)))
        self.assertTrue(
            wait_for(lambda: mcp_relay.summary(self.box, "running") == "ready"),
            self.events(),
        )
        client = self.opened()
        pid = client.tool("echo").split()[0]
        mcp_relay.serve(self.box)  # A second relay leaves at once.
        mcp_relay.stop(self.box)
        self.assertIsNone(client.receive())
        self.assertTrue(wait_for(lambda: gone(pid)))
        self.service.join(20)
        self.assertEqual(mcp_relay.summary(self.box, "running"), "inactive")
        self.assertIn("not connected", self.run_client("test").stderr)


class RecordTests(unittest.TestCase):
    def test_only_a_running_sandbox_with_servers_is_served(self):
        with tempfile.TemporaryDirectory() as directory:
            option = {
                "id": "x",
                "host_mcp": {"test": {"command": ["x"], "tools": ["*"]}},
            }
            for number, (fields, expected) in enumerate(
                (
                    ({}, False),
                    ({"creation_plan": {"options": [{"id": "old"}]}}, False),
                    ({"creation_plan": {"options": [option]}}, True),
                    ({"creation_plan": {"options": [option]}, "stopped": True}, False),
                    (
                        {
                            "creation_plan": {"options": [option]},
                            "removal_phase": "retained",
                        },
                        False,
                    ),
                )
            ):
                box = registered_sandbox(Path(directory), f"box-{number}", **fields)
                self.assertEqual(mcp_relay.can_serve(box), expected)
                self.assertEqual(
                    mcp_relay.summary(box, "running") is None,
                    not mcp_relay.servers(box),
                )

    def test_log_is_private_and_bounded(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(mcp_relay, "MAX_LOG", 1000),
        ):
            log = mcp_relay.Log(Path(directory) / mcp_relay.LOG)
            for number in range(100):
                log.write(event="call", number=number)
            files = list(Path(directory).iterdir())
            self.assertEqual(len(files), 2)
            for path in files:
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertLess(path.stat().st_size, 1200)


if __name__ == "__main__":
    unittest.main()
