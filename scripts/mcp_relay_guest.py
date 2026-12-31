#!/usr/bin/env python3
"""Sandbox side of mcp_relay.py, which sends it over SSH. Nothing here enforces anything.

listen() accepts local clients on an abstract socket and multiplexes them over the SSH session.
Installed as sandbox-mcp, this file is a stdio MCP server that agents can start: "sandbox-mcp NAME"
connects to one of the host's servers, "sandbox-mcp" lists them.
"""

import json
import os
import queue
import socket
import sys
import tempfile
import threading
from pathlib import Path

ADDRESS = "\0openshell-dev-sb-mcp-v1"
MAX_MESSAGE = 4 * 1024 * 1024
MAX_FRAME = MAX_MESSAGE + 1024
MAX_CLIENTS = 16
MAX_UNREAD = (
    64  # Messages waiting for a client that stopped reading, before it is disconnected.
)


def encode(message):
    return (
        json.dumps(message, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        + b"\n"
    )


def read_line(stream, limit=MAX_FRAME):
    """One line without its newline, or None at the end of the stream."""
    line = stream.readline(limit + 1)
    if not line:
        return None
    if not line.endswith(b"\n"):
        if len(line) > limit:
            raise ValueError(f"A message is over {limit} bytes.")
        return None  # Cut off mid-message.
    return line.rstrip(b"\r\n")


def install(source):
    target = Path.home() / ".local/bin/sandbox-mcp"
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.is_file() or target.read_bytes() != source:
        with tempfile.TemporaryDirectory(dir=target.parent) as directory:
            entry = Path(directory) / target.name
            entry.write_bytes(source)
            entry.chmod(0o755)
            entry.replace(target)


class Listener:
    def __init__(self, servers):
        self.servers = servers
        self.clients = {}
        self.lock = threading.Lock()
        self.output_lock = threading.Lock()

    def send(self, frame):
        with self.output_lock:
            sys.stdout.buffer.write(encode(frame))
            sys.stdout.buffer.flush()

    def drop(self, number):
        with self.lock:
            client = self.clients.pop(number, None)
        if client:
            self.send({"c": number, "close": True})
            try:
                client[0].shutdown(socket.SHUT_RDWR)
                client[1].put_nowait(None)  # Ends deliver().
            except (OSError, queue.Full):
                pass

    def deliver(self, number, connection, unread):
        """In its own thread, so a client that stops reading doesn't hold up the others."""
        while (message := unread.get()) is not None:
            try:
                connection.sendall(message)
            except OSError:
                return self.drop(number)
        self.drop(number)

    def client(self, number, connection):
        with connection, connection.makefile("rb") as stream:
            try:
                connection.settimeout(10)
                name = json.loads(read_line(stream, 1024) or b"null")
                if name is None:
                    connection.sendall(encode({"servers": self.servers}))
                    return
                if name not in self.servers:
                    connection.sendall(
                        encode(
                            {"error": f"The host offers no MCP server named {name!r}."}
                        )
                    )
                    return
                with self.lock:
                    if len(self.clients) >= MAX_CLIENTS:
                        connection.sendall(
                            encode(
                                {"error": "Too many MCP connections from this sandbox."}
                            )
                        )
                        return
                    unread = queue.Queue(MAX_UNREAD)
                    self.clients[number] = connection, unread
                connection.settimeout(None)
                connection.sendall(encode({"ok": True}))
                threading.Thread(
                    target=self.deliver, args=(number, connection, unread), daemon=True
                ).start()
                self.send({"c": number, "open": name})
                while (line := read_line(stream, MAX_MESSAGE)) is not None:
                    if line:
                        self.send(
                            {"c": number, "m": line.decode("utf-8", errors="replace")}
                        )
            except (OSError, ValueError, TypeError) as error:
                print(f"sandbox-mcp: {error}", file=sys.stderr)
            finally:
                self.drop(number)

    def accept(self, listener):
        number = 0
        while True:
            connection, _ = listener.accept()
            number += 1
            threading.Thread(
                target=self.client, args=(number, connection), daemon=True
            ).start()

    def run(self, listener):
        threading.Thread(target=self.accept, args=(listener,), daemon=True).start()
        # Ends with the SSH session, which closes every client and frees the address.
        while (line := read_line(sys.stdin.buffer)) is not None:
            frame = json.loads(line)
            number = frame["c"]
            with self.lock:
                client = self.clients.get(number)
            if client:
                try:
                    client[1].put_nowait(
                        None if "close" in frame else frame["m"].encode() + b"\n"
                    )
                except queue.Full:
                    self.drop(number)


def listen(source, servers):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(ADDRESS)
        listener.listen(MAX_CLIENTS)
        install(source)
        relay = Listener(servers)
        relay.send({"ready": True})
        relay.run(listener)
    os._exit(0)


def connect(name):
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.connect(ADDRESS)
    except OSError:
        sys.exit(
            "sandbox-mcp: not connected to the host. Run `sandbox status` on the host to check."
        )
    client.sendall(encode(name))
    stream = client.makefile("rb")
    reply = json.loads(
        read_line(stream) or b'{"error": "The relay closed the connection."}'
    )
    if "error" in reply:
        sys.exit(f"sandbox-mcp: {reply['error']}")
    if name is None:
        print("\n".join(reply["servers"]))
        return

    def upload():
        # Unbuffered reads: a buffered reader would hold back short messages.
        while data := os.read(0, 65536):
            client.sendall(data)
        client.shutdown(socket.SHUT_WR)

    uploading = threading.Thread(target=upload, daemon=True)
    uploading.start()
    while data := stream.read1(65536):
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    if uploading.is_alive():
        print(
            f"sandbox-mcp: the connection to {name} ended. `sandbox logs --mcp` on the host shows why.",
            file=sys.stderr,
            flush=True,
        )
    os._exit(
        0
    )  # The agent may still hold stdin open, so do not wait for the upload thread.


if __name__ == "__main__":
    if len(sys.argv) > 2 or sys.argv[1:2] in (["-h"], ["--help"]):
        sys.exit("Usage: sandbox-mcp [NAME]")
    connect(sys.argv[1] if len(sys.argv) == 2 else None)
