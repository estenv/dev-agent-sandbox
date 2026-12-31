#!/usr/bin/env python3
"""Browser hook and in-memory request channel inside the sandbox."""

import json
import select
import socket
import sys
import tempfile
import uuid
from pathlib import Path

ADDRESS = "\0openshell-dev-sb-browser-v1"
MAX_URL = 8192
MAX_FRAME = MAX_URL + 128


def encode_frame(message):
    return json.dumps(message, ensure_ascii=True).encode("ascii") + b"\n"


def send(stream, message):
    stream.write(encode_frame(message))
    stream.flush()


def receive(stream):
    frame = stream.readline(MAX_FRAME + 1)
    if not frame.endswith(b"\n") or len(frame) > MAX_FRAME:
        raise ValueError("Invalid browser request frame.")
    return json.loads(frame)


def browser_open(url):
    if not (0 < len(url) <= MAX_URL and url.isascii()):
        raise ValueError(
            "The browser URL is too long or contains unencoded characters."
        )
    request_id = uuid.uuid4().hex
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(65)
        client.connect(ADDRESS)
        try:
            client.sendall(encode_frame({"id": request_id, "url": url}))
            with client.makefile("rb") as stream:
                interrupted = not stream.peek(1)
                result = {} if interrupted else receive(stream)
        except (BrokenPipeError, ConnectionResetError):
            interrupted = True
    if interrupted:
        raise ValueError(
            "The connection to the host was interrupted. Retry sign-in in a few seconds."
        )
    if result.get("id") != request_id:
        raise ValueError("Invalid response from the browser bridge.")
    if result.get("error"):
        raise ValueError(result["error"])


def install(source):
    target = Path.home() / ".local/bin/openshell-browser"
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.is_file() or target.read_bytes() != source:
        with tempfile.TemporaryDirectory(dir=target.parent) as directory:
            entry = Path(directory) / target.name
            entry.write_bytes(source)
            entry.chmod(0o755)
            entry.replace(target)
    shim = Path.home() / ".local/share/openshell-browser/bin/xdg-open"
    shim.parent.mkdir(parents=True, exist_ok=True)
    if not shim.is_symlink() or shim.readlink() != target:
        with tempfile.TemporaryDirectory(dir=shim.parent) as directory:
            entry = Path(directory) / shim.name
            entry.symlink_to(target)
            entry.replace(shim)

    # Bundled xdg-open implementations (including the default local Azure
    # DevOps MCP server) can bypass PATH's xdg-open. Their generic headless
    # browser list tries www-browser on PATH without BROWSER being set.
    try:
        target.with_name("www-browser").symlink_to(target)
    except FileExistsError:
        pass  # Preserve a browser the sandbox user already installed here.


def callback_address(port):
    """Find a loopback address without consuming a one-shot OAuth connection."""
    port_hex = f"{port:04X}"
    # Prefer IPv4 when both families have separate listeners on the same port.
    tables = (
        (
            "/proc/net/tcp",
            {f"0100007F:{port_hex}": "127.0.0.1", f"00000000:{port_hex}": "127.0.0.1"},
        ),
        (
            "/proc/net/tcp6",
            {
                f"0000000000000000FFFF00000100007F:{port_hex}": "127.0.0.1",
                f"00000000000000000000000000000000:{port_hex}": "::1",
                f"00000000000000000000000001000000:{port_hex}": "::1",
            },
        ),
    )
    for path, addresses in tables:
        try:
            with open(path, encoding="ascii") as table:
                for fields in map(str.split, table):
                    if (
                        len(fields) >= 4
                        and fields[3] == "0A"
                        and fields[1] in addresses
                    ):
                        return addresses[fields[1]]
        except FileNotFoundError:
            continue
    return None


def serve(source):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(ADDRESS)
        listener.listen(4)
        install(source)
        # Unbuffered: select() does not see a frame that a buffer already holds.
        host_in = getattr(sys.stdin.buffer, "raw", sys.stdin.buffer)
        host_out = sys.stdout.buffer
        send(host_out, {"ready": True})
        while True:
            ready = select.select([host_in, listener], [], [])[0]
            if host_in in ready:
                return
            client, _ = listener.accept()
            with client, client.makefile("rb") as stream:
                client.settimeout(1)
                try:
                    request = receive(stream)
                    request_id = uuid.UUID(hex=request["id"]).hex
                    if request_id != request["id"] or not isinstance(
                        request["url"], str
                    ):
                        raise ValueError
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    continue
                url = request["url"]
                if not (0 < len(url) <= MAX_URL and url.isascii()):
                    continue
                frame = encode_frame({"id": request_id, "url": url})
                if len(frame) > MAX_FRAME:
                    continue
                try:
                    host_out.write(frame)
                    host_out.flush()
                    response = wait_response(host_in, host_out, client, request_id)
                except (EOFError, OSError, ValueError):
                    return
                if response.get("id") != request_id:
                    return
                try:
                    client.sendall(encode_frame(response))
                except OSError:
                    pass


def wait_response(host_in, host_out, client, request_id):
    watches = [host_in, client]
    while True:
        ready = select.select(watches, [], [], 60)[0]
        if host_in not in ready:
            if client not in watches:
                raise EOFError
            send(host_out, {"cancel": request_id})
            watches = [host_in]
            if not select.select(watches, [], [], 5)[0]:
                raise EOFError
        response = receive(host_in)
        if response.get("probe") != request_id:
            return response
        port = response.get("port")
        if client in watches:
            address = callback_address(port) if isinstance(port, int) else None
            send(host_out, {"listening": request_id, "address": address})


if __name__ == "__main__":
    try:
        if len(sys.argv) == 2:
            browser_open(sys.argv[1])
        else:
            raise ValueError("Usage: openshell-browser URL")
    except (ConnectionRefusedError, FileNotFoundError):
        sys.exit(
            "openshell-browser: browser handoff is not running or is reconnecting. "
            "Retry in 30 seconds. If it still fails, on Windows run .\\sandbox.ps1 browser enable. "
            "On WSL 2 or macOS run sandbox browser enable. "
            "For sign-in without handoff, use a device code if the tool supports it."
        )
    except OSError:
        sys.exit(
            "openshell-browser: the browser bridge timed out; on the host, check: sandbox browser status (.\\sandbox.ps1 browser status on Windows)"
        )
    except ValueError as error:
        sys.exit(f"openshell-browser: {error}")
