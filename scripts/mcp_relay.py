"""Let agents in a sandbox use MCP servers that run on the host, with the host's own sign-ins.

Modules name the servers and their allowed tools (`host_mcp`). A detached relay on the host connects
to the sandbox over SSH, starts a server for each client there and passes on only what the module
allows. mcp_relay_guest.py is the sandbox side. Everything it sends is untrusted.
"""

import base64
import json
import os
import queue
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from contextlib import suppress
from pathlib import Path

import mcp_relay_guest as guest
import services
import state

OWNER = (
    "mcp-relay-active"  # Present while a relay should run. Removing it stops the relay.
)
READY = "mcp-relay-ready"
LOCK = services.RELAY_LOCK
LOG = "mcp-relay.jsonl"
MAX_LOG = 5 * 1024 * 1024  # One older file is kept.
LOGGED_TEXT = 2000
MAX_PENDING = 64
TICK = 1
RETRY = 10
STOP_TIMEOUT = 5  # For each of: end of input, SIGTERM, SIGKILL.
WINDOWS_JOB = Path(__file__).with_name("windows_mcp_server.ps1")

# Everything else is refused: resources, prompts, completion and any later addition. Client messages
# keep only these params and _meta. Tasks and input responses need features that the relay refuses.
REQUESTS = {
    "initialize": {"protocolVersion", "clientInfo"},
    "ping": set(),
    "tools/list": {"cursor"},
    "tools/call": {"name", "arguments"},
}
CLIENT_NOTIFICATIONS = {
    "notifications/initialized": set(),
    "notifications/cancelled": {"requestId", "reason"},
    "notifications/progress": {"progressToken", "progress", "total", "message"},
}
CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"  # In _meta of every request since MCP 2026-07-28.
SERVER_NOTIFICATIONS = {
    "notifications/progress",
    "notifications/cancelled",
    "notifications/tools/list_changed",
}


def servers(sandbox):
    """The servers in the sandbox's saved plan. Module edits reach it only through an upgrade."""
    plan = sandbox.record.get("creation_plan") or {}
    return {
        name: server
        for option in plan.get("options", [])
        for name, server in (option.get("host_mcp") or {}).items()
    }


# Log


class Log:
    """One JSON line per event. Arguments can hold sensitive data, so only the host user can read it."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()

    def write(self, **event):
        line = json.dumps({"time": time.strftime("%Y-%m-%d %H:%M:%S"), **event}) + "\n"
        with self.lock, suppress(OSError):  # Such as after the sandbox was removed.
            with suppress(FileNotFoundError):
                if self.path.stat().st_size > MAX_LOG:
                    self.path.replace(self.path.with_suffix(".old.jsonl"))
            with os.fdopen(
                os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a"
            ) as file:
                file.write(line)


def print_log(sandbox):
    path = sandbox.path / LOG
    lines = []
    for file in (path.with_suffix(".old.jsonl"), path):
        with suppress(FileNotFoundError):
            lines += file.read_text(encoding="utf-8").splitlines()
    if not lines:
        print(f"No MCP server on this host has been used from {sandbox.name}.")
    for line in lines:
        with suppress(ValueError):  # Cut off by a full disk or a crash.
            event = json.loads(line)
            fields = [str(event.pop(key, "")) for key in ("time", "server", "event")]
            # JSON escapes control characters, which the sandbox or a server could aim at this terminal.
            print(
                "  ".join(
                    [
                        *filter(None, fields),
                        *(f"{key}={json.dumps(value)}" for key, value in event.items()),
                    ]
                )
            )


# Servers


def server_command(server):
    """The command to run beside the launcher, or on Windows itself for sandbox.ps1."""
    if not state.windows_launcher():
        return server["command"], {**os.environ, **server.get("env", {})}
    environment = services.windows_env()
    script = subprocess.run(
        ["wslpath", "-w", str(WINDOWS_JOB)],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout.strip()
    request = json.dumps(
        {
            "command": subprocess.list2cmdline(server["command"]),
            "env": server.get("env", {}),
        }
    )
    return [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        script,
        base64.b64encode(request.encode()).decode(),
    ], environment


def rebuilt(message, fields):
    """The message with only known keys. A server that ignores case would also read others, such as `Name`."""
    result = {
        key: message[key] for key in ("jsonrpc", "id", "method") if key in message
    }
    if isinstance(params := message.get("params"), dict):
        result["params"] = params = {
            key: value
            for key, value in params.items()
            if key in fields or key == "_meta"
        }
        # No sampling, elicitation or roots: they would let a server act through the agent.
        if message["method"] == "initialize":
            params["capabilities"] = {}
        if isinstance(meta := params.get("_meta"), dict) and CAPABILITIES in meta:
            params["_meta"] = {**meta, CAPABILITIES: {}}
    return result


def error(identity, text, code=-32601):
    return {"jsonrpc": "2.0", "id": identity, "error": {"code": code, "message": text}}


class Connection:
    """One client in the sandbox and the server process started for it."""

    def __init__(self, relay, number, name):
        self.relay, self.number, self.name = relay, number, name
        self.server = relay.servers[name]
        self.pending = {}
        self.lock = threading.Lock()
        self.input = queue.Queue(maxsize=MAX_PENDING * 2)
        self.closed = threading.Event()
        command, environment = server_command(self.server)
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=Path.home(),
            env=environment,
            start_new_session=True,
        )
        self.log("open")

    def start(self):
        """Call once the relay knows this connection, because an early exit removes it again."""
        for target in (self.write_server, self.read_server, self.read_errors):
            threading.Thread(target=target, daemon=True).start()

    def log(self, event, **fields):
        self.relay.log.write(
            server=self.name, event=event, connection=self.number, **fields
        )

    def allowed(self, tool):
        return isinstance(tool, str) and (
            tool in self.server["tools"] or self.server["tools"] == ["*"]
        )

    def reply(self, message):
        text = guest.encode(message)
        if len(text) > guest.MAX_MESSAGE:
            text = guest.encode(
                error(
                    message.get("id"),
                    f"The result is over the limit of {guest.MAX_MESSAGE} bytes.",
                    -32000,
                )
            )
        self.relay.send({"c": self.number, "m": text.decode().rstrip("\n")})

    def forward(self, message):
        """Servers get a message built from what the relay checked, never the client's own bytes or
        unknown keys, so the two can't read an ambiguous message differently."""
        try:
            self.input.put_nowait(guest.encode(message))
        except queue.Full:
            self.close("the server stopped reading")

    def from_client(self, text):
        try:
            message = json.loads(text)
        except (ValueError, RecursionError):
            return self.reply(error(None, "Parse error", -32700))
        if not isinstance(message, dict):
            return self.reply(
                error(None, "Send one JSON-RPC message at a time.", -32600)
            )
        method, identity = message.get("method"), message.get("id")
        if method is None:
            return  # Answers a server request, and none are passed on.
        if "id" not in message:
            if isinstance(method, str) and method in CLIENT_NOTIFICATIONS:
                self.forward(rebuilt(message, CLIENT_NOTIFICATIONS[method]))
            return
        if isinstance(identity, bool) or not isinstance(identity, (str, int)):
            return self.reply(error(None, "Invalid request ID", -32600))
        if not isinstance(method, str) or method not in REQUESTS:
            self.log("refused", method=str(method)[:200])
            return self.reply(
                error(
                    identity, f"The host does not allow the method {str(method)[:200]}."
                )
            )
        message = rebuilt(message, REQUESTS[method])
        params = message.get("params", {})
        call = None
        if method == "tools/call":
            call = {
                "tool": str(params.get("name"))[:200],
                "arguments": json.dumps(params.get("arguments"))[:LOGGED_TEXT],
            }
            if not self.allowed(params.get("name")):
                self.log("refused", **call)
                return self.reply(
                    error(
                        identity,
                        f"The host does not allow the tool {call['tool']}.",
                        -32602,
                    )
                )
        key = json.dumps(identity)
        with self.lock:
            refused = key in self.pending or len(self.pending) >= MAX_PENDING
            if not refused:
                self.pending[key] = method, call, time.monotonic()
        if refused:
            return self.reply(
                error(
                    identity, "Duplicate request ID or too many open requests.", -32600
                )
            )
        if call:
            self.log("call", **call)
        self.forward(message)

    def from_server(self, message):
        if not isinstance(message, dict):
            return
        if "method" in message:
            if "id" in message:
                self.forward(error(message["id"], "Not supported by the relay."))
            elif (
                isinstance(message["method"], str)
                and message["method"] in SERVER_NOTIFICATIONS
            ):
                self.reply(message)
            return
        with self.lock:
            request = self.pending.pop(json.dumps(message.get("id")), None)
        if request is None:
            return
        method, call, started = request
        result = message.get("result")
        if call:
            failed = "error" in message or (
                isinstance(result, dict) and bool(result.get("isError"))
            )
            self.log(
                "result",
                tool=call["tool"],
                failed=failed,
                seconds=round(time.monotonic() - started, 3),
            )
        elif isinstance(result, dict) and method == "initialize":
            offered = result.get("capabilities")
            kept = (
                {"tools": offered["tools"]}
                if isinstance(offered, dict) and "tools" in offered
                else {}
            )
            message["result"] = {**result, "capabilities": kept}
        elif isinstance(result, dict) and method == "tools/list":
            tools = result.get("tools")
            message["result"] = {
                **result,
                "tools": [
                    tool
                    for tool in tools
                    if isinstance(tool, dict) and self.allowed(tool.get("name"))
                ]
                if isinstance(tools, list)
                else [],
            }
        self.reply(message)

    def write_server(self):
        stdin = self.process.stdin
        assert stdin is not None
        try:
            while (data := self.input.get()) is not None:
                stdin.write(data)
                stdin.flush()
        except (OSError, ValueError):
            pass
        finally:
            with suppress(OSError):
                stdin.close()  # The normal way to end a stdio server.

    def read_server(self):
        stdout = self.process.stdout
        assert stdout is not None
        reason = "the server exited"
        try:
            while (line := guest.read_line(stdout, guest.MAX_MESSAGE * 2)) is not None:
                try:
                    message = json.loads(line)
                except (ValueError, RecursionError):
                    continue  # Stray output, such as a startup banner.
                self.from_server(message)
        except (OSError, ValueError, RecursionError) as problem:
            reason = str(problem)
        self.close(reason)
        stdout.close()

    def read_errors(self):
        stderr = self.process.stderr
        assert stderr is not None
        with suppress(OSError, ValueError), stderr:
            while line := stderr.readline(LOGGED_TEXT):
                if text := line.decode("utf-8", errors="replace").strip():
                    self.log("stderr", text=text)

    def close(self, reason):
        with self.lock:
            if self.closed.is_set():
                return
            self.closed.set()
        self.relay.forget(self.number)
        # Not a daemon thread: the relay process stays until its servers have ended.
        threading.Thread(target=self.stop_server, args=(reason,)).start()

    def stop_server(self, reason):
        with suppress(queue.Full):
            self.input.put(None, timeout=1)
        for number in (None, signal.SIGTERM, signal.SIGKILL):
            if number:
                self.signal(number)
            with suppress(subprocess.TimeoutExpired):
                self.process.wait(timeout=STOP_TIMEOUT)
                break
        self.signal(signal.SIGKILL)  # What the server started and left behind.
        self.log("close", reason=reason, exit=self.process.returncode)

    def signal(self, number):
        with suppress(
            ProcessLookupError, PermissionError
        ):  # macOS refuses when only zombies are left.
            os.killpg(self.process.pid, number)


class Relay:
    def __init__(self, sandbox):
        self.sandbox, self.servers = sandbox, servers(sandbox)
        self.log = Log(sandbox.path / LOG)
        self.connections = {}
        self.lock = threading.Lock()
        self.send_lock = threading.Lock()
        self.ssh = None
        self.finished = threading.Event()

    def send(self, frame):
        # A closed connection also ends serve().
        if self.ssh is None or self.ssh.stdin is None:
            return
        with suppress(OSError, ValueError), self.send_lock:
            self.ssh.stdin.write(guest.encode(frame))
            self.ssh.stdin.flush()

    def forget(self, number):
        with self.lock:
            known = self.connections.pop(number, None)
        if known:
            self.send({"c": number, "close": True})

    def receive(self, frame):
        """Handle one frame from the sandbox."""
        if not isinstance(frame, dict) or type(number := frame.get("c")) is not int:
            return
        with self.lock:
            connection, count = self.connections.get(number), len(self.connections)
        if "open" in frame:
            name = frame["open"]
            if connection or not isinstance(name, str) or name not in self.servers:
                return
            if count >= guest.MAX_CLIENTS:
                return self.send({"c": number, "close": True})
            try:
                connection = Connection(self, number, name)
            except (OSError, subprocess.SubprocessError) as problem:
                self.log.write(server=name, event="failed", reason=str(problem))
                return self.send({"c": number, "close": True})
            with self.lock:
                self.connections[number] = connection
            connection.start()
        elif connection and "close" in frame:
            connection.close("the client disconnected")
        elif connection and isinstance(frame.get("m"), str):
            try:
                connection.from_client(frame["m"])
            except (ValueError, RecursionError) as problem:
                connection.close(str(problem))

    def serve(self):
        """Relay over one SSH connection until it ends."""
        source = Path(guest.__file__).read_bytes()
        program = (
            f"__name__ = 'mcp_relay_guest'\nsource = {source!r}\nexec(compile(source, __name__, 'exec'))\n"
            f"listen(source, {sorted(self.servers)!r})"
        )
        ready = self.sandbox.path / READY
        with state.temp_ssh_config(self.sandbox, self.sandbox.metadata()) as config:
            ssh = subprocess.Popen(
                [
                    "ssh",
                    "-F",
                    config,
                    "-T",
                    state.ssh_alias(self.sandbox),
                    "exec python3 -u -c " + shlex.quote(program),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            self.ssh = ssh
            assert (
                ssh.stdin is not None
                and ssh.stdout is not None
                and ssh.stderr is not None
            )
            ssh_stderr = ssh.stderr
            # Drain it, and keep the end for the log.
            errors = deque(maxlen=3)
            drain = threading.Thread(
                target=lambda: errors.extend(
                    iter(lambda: ssh_stderr.readline(LOGGED_TEXT), b"")
                ),
                daemon=True,
            )
            drain.start()
            try:
                if self.finished.is_set():
                    return
                if guest.read_line(ssh.stdout) != b'{"ready":true}':
                    drain.join(2)
                    detail = b" ".join(errors).decode("utf-8", errors="replace").strip()
                    raise ValueError(
                        f"The sandbox side did not start: {detail or 'no reason given'}"[
                            -LOGGED_TEXT:
                        ]
                    )
                ready.touch()
                while (line := guest.read_line(ssh.stdout)) is not None:
                    with suppress(ValueError, RecursionError):
                        self.receive(json.loads(line))
            finally:
                ready.unlink(missing_ok=True)
                ssh.terminate()
                with self.lock:
                    connections = list(self.connections.values())
                for connection in connections:
                    connection.close("the relay disconnected")
                ssh.wait()
                drain.join(2)
                with self.send_lock:
                    for stream in (ssh.stdin, ssh.stdout, ssh.stderr):
                        if stream is not None:
                            with suppress(OSError):
                                stream.close()

    def run(self, owner):
        """Reconnect after sleep or a lost connection, but never start the sandbox."""
        availability = services.Availability(self.sandbox, require_gateway=True)
        if not availability.keep_alive():
            return
        watcher = threading.Thread(
            target=self.watch, args=(owner, availability), daemon=True
        )
        watcher.start()
        try:
            while owner.exists() and not self.finished.is_set():
                try:
                    if availability.running:
                        self.serve()
                except (
                    OSError,
                    ValueError,
                    KeyError,
                    subprocess.SubprocessError,
                ) as problem:
                    self.log.write(
                        event="disconnected", reason=str(problem)[-LOGGED_TEXT:]
                    )
                self.finished.wait(RETRY)
        finally:
            self.finished.set()
            watcher.join()

    def watch(self, owner, availability):
        """End even a silent SSH connection when the sandbox goes away."""
        while not self.finished.wait(TICK):
            if not owner.exists() or not availability.keep_alive():
                self.finished.set()
                if self.ssh:
                    self.ssh.terminate()
                return


# Lifecycle


def relay_lock(sandbox, *, create=True):
    return services.lock(sandbox.path / LOCK, create=create)


def stop(sandbox):
    """End the relay and its servers. It notices within TICK."""
    (sandbox.path / OWNER).unlink(missing_ok=True)


def can_serve(sandbox):
    return bool(servers(sandbox)) and not any(
        sandbox.record.get(flag) for flag in ("stopped", "removal_phase")
    )


def resume(sandbox):
    """Make sure a relay runs. A second one exits at once. Call after releasing the state lock."""
    if not can_serve(sandbox.load()):
        return
    with suppress(FileNotFoundError), relay_lock(sandbox, create=False) as free:
        if not free and (sandbox.path / OWNER).exists():
            return
    try:
        services.spawn(sandbox, "_mcp-relay")
    except OSError as problem:
        print(
            f"The relay for host MCP servers did not start: {problem}", file=sys.stderr
        )


def run_service(identity):
    with suppress(FileNotFoundError):
        services.run_service(identity, serve)


def serve(sandbox):
    owner = sandbox.path / OWNER
    while True:
        with relay_lock(sandbox) as acquired:
            if acquired:
                ready = sandbox.path / READY
                try:
                    ready.unlink(missing_ok=True)
                    # The state lock excludes a stop between the check and the marker.
                    with state.locked_state(sandbox.path, create=False):
                        if not can_serve(sandbox.load()):
                            return
                        owner.touch()
                    Relay(sandbox).run(owner)
                finally:
                    ready.unlink(missing_ok=True)
                    owner.unlink(missing_ok=True)
                return
        if owner.exists():
            return  # Another relay is at work.
        time.sleep(0.2)  # The last one is leaving.


def summary(sandbox, workload):
    """One word for `sandbox status`, or None without host servers."""
    if not servers(sandbox):
        return None
    if workload != "running":
        return "stopped"
    with suppress(FileNotFoundError), relay_lock(sandbox, create=False) as free:
        if not free:
            return "ready" if (sandbox.path / READY).exists() else "connecting"
    return "inactive"
