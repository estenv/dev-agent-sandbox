"""A sandbox agent's use of sandbox-mcp, for the relay tests. As a program it prints one tool's reply:
mcp_client.py SERVER TOOL [JSON_ARGUMENTS] [--hold]. --hold then waits until the connection ends."""

import json
import subprocess
import sys
from pathlib import Path


class Client:
    def __init__(self, name):
        self.process = subprocess.Popen(
            [Path.home() / ".local/bin/sandbox-mcp", name],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.count = 0

    def raw(self, data):
        assert self.process.stdin is not None
        self.process.stdin.write(data + b"\n")
        self.process.stdin.flush()

    def receive(self):
        assert self.process.stdout is not None
        line = self.process.stdout.readline()
        return json.loads(line) if line else None

    def request(self, method, params=None):
        self.count += 1
        self.raw(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": self.count,
                    "method": method,
                    "params": params or {},
                }
            ).encode()
        )
        reply = self.receive()
        if not reply:
            assert self.process.stderr is not None
            raise SystemExit(self.process.stderr.read().decode())
        assert reply["id"] == self.count, reply
        return reply

    def open(self):
        result = self.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {"sampling": {}},
                "clientInfo": {"name": "test", "version": "0"},
            },
        )["result"]
        self.raw(b'{"jsonrpc":"2.0","method":"notifications/initialized"}')
        return result

    def tool(self, name, **arguments):
        reply = self.request("tools/call", {"name": name, "arguments": arguments})
        return (
            reply["result"]["content"][0]["text"]
            if "result" in reply
            else reply["error"]["message"]
        )

    def close(self):
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            assert stream is not None
            stream.close()
        self.process.wait(timeout=20)


if __name__ == "__main__":
    hold = "--hold" in sys.argv
    server, tool, *arguments = [
        argument for argument in sys.argv[1:] if argument != "--hold"
    ]
    client = Client(server)
    client.open()
    print(
        client.tool(tool, **json.loads(arguments[0] if arguments else "{}")), flush=True
    )
    if hold:
        print("ended" if client.receive() is None else "unexpected message", flush=True)
    else:
        client.close()
