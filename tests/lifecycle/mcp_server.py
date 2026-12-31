"""A minimal stdio MCP server for the relay tests. Its replies show which process ran what."""

import json
import os
import subprocess
import sys
import time

TOOLS = (
    "echo",
    "big",
    "slow",
    "env",
    "calls",
    "crash",
    "linger",
    "received",
    "forbidden",
)
calls, children, received = [], [], []


def call(name, arguments):
    calls.append(name)
    if name == "big":
        return "x" * arguments["bytes"]
    if name == "slow":
        time.sleep(arguments["seconds"])
    if name == "env":
        return os.environ.get(arguments["variable"], "")
    if name == "calls":
        return " ".join(calls)
    if name == "received":
        return json.dumps(received)
    if name == "crash":
        os._exit(3)
    if name == "linger":
        children.append(
            subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        )
        return f"{os.getpid()} {children[-1].pid}"
    return f"{os.getpid()} {arguments.get('text', '')}"


def send(**message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


print("a startup banner", flush=True)
print("started", file=sys.stderr, flush=True)
for line in sys.stdin:
    message = json.loads(line)
    received.append(message)
    method, identity, params = (
        message.get("method"),
        message.get("id"),
        message.get("params") or {},
    )
    if method == "initialize":
        send(id="from-server", method="sampling/createMessage", params={})
        send(
            id=identity,
            result={
                "protocolVersion": params["protocolVersion"],
                "serverInfo": {"name": "test", "version": "1"},
                "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                "instructions": json.dumps(params["capabilities"]),
            },
        )
    elif method == "tools/list":
        send(
            id=identity,
            result={
                "tools": [
                    {"name": name, "inputSchema": {"type": "object"}} for name in TOOLS
                ]
            },
        )
    elif method == "tools/call":
        send(
            id=identity,
            result={
                "content": [
                    {
                        "type": "text",
                        "text": call(params["name"], params.get("arguments") or {}),
                    }
                ]
            },
        )
    elif method and identity is not None:
        send(id=identity, result={})

for child in children:  # A server that does not exit when its input ends.
    child.wait()
