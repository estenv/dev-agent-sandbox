"""macOS browser sign-in helper, launched by browser_bridge.py with one JSON request on stdin.

Prints JSON status lines: opened, denied, no-ssh, not-ready or failed. After "opened"
with a callback port it holds the SSH forward until stdin closes or the lease expires.
"""

import errno
import json
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import time

# Fixed programs: request data only reaches them on stdin, never as program text or argv.
APPROVE = """ObjC.import('Foundation');
const data = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile;
const text = $.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding).js;
const app = Application.currentApplication();
app.includeStandardAdditions = true;
app.activate();
let answer = 'Deny';
try {
    const reply = app.displayDialog(text, {withTitle: 'OpenShell browser sign-in', buttons: ['Deny', 'Allow'],
        defaultButton: 'Deny', cancelButton: 'Deny', givingUpAfter: 35, withIcon: 'caution'});
    if (!reply.gaveUp) answer = reply.buttonReturned;
} catch (error) {}
answer;"""
OPEN = """ObjC.import('AppKit');
const data = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile;
const url = $.NSURL.URLWithString($.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding));
if (url.isNil() || !$.NSWorkspace.sharedWorkspace.openURL(url)) throw new Error('open failed');"""
MAX_REQUEST = 16384
MAX_PROMPT = 4096
READY_SECONDS = 10


class Status(Exception):
    pass


def emit(status):
    sys.stdout.write(json.dumps({"status": status}) + "\n")
    sys.stdout.flush()


def printable(value, limit):
    return isinstance(value, str) and 0 < len(value) <= limit and value.isprintable()


def prompt_text(value):
    # The broker escapes the prompt to printable ASCII lines; accept nothing else.
    return (
        isinstance(value, str)
        and 0 < len(value) <= MAX_PROMPT
        and all(" " <= c <= "~" or c == "\n" for c in value)
    )


def read_request(fd):
    line = b""
    while not line.endswith(b"\n"):
        chunk = os.read(fd, 1)
        if not chunk or len(line) >= MAX_REQUEST:
            raise Status("failed")
        line += chunk
    request = json.loads(line)
    port = request.get("port")
    args = request.get("ssh_args")
    if (
        not prompt_text(request.get("prompt"))
        or not printable(request.get("url"), MAX_REQUEST)
        or not (port is None or (type(port) is int and 0 < port < 65536))
        or type(request.get("lease_seconds")) is not int
        or (
            port
            and not (
                isinstance(args, list)
                and len(args) == 3
                and args[0] == "-F"
                and all(printable(arg, MAX_REQUEST) for arg in args[1:])
            )
        )
    ):
        raise Status("failed")
    return request


def approved(request):
    # stdin keeps the URL in the prompt out of process listings.
    try:
        result = subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", APPROVE],
            check=False,
            input=request["prompt"].encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=45,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and result.stdout.strip() == b"Allow"


def require_broker(fd):
    # The broker closes stdin when it goes away; don't forward or open for nobody.
    if select.select([fd], [], [], 0)[0] and not os.read(fd, 1):
        raise Status("failed")


def listening(pid, port):
    # Ask lsof instead of connecting: a probe connection would consume a one-shot callback.
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    try:
        out = subprocess.run(
            [lsof, "-nP", "-a", "-p", str(pid), f"-iTCP:{port}", "-sTCP:LISTEN", "-Fn"],
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
        ).stdout.decode()
    except (OSError, subprocess.TimeoutExpired):
        return set()
    return {
        line[1:].rsplit(":", 1)[0].strip("[]")
        for line in out.splitlines()
        if line.startswith("n")
    }


def loopback_addresses(localhost):
    addresses = ["127.0.0.1"]
    if localhost:
        try:
            with socket.socket(socket.AF_INET6) as probe:
                probe.bind(("::1", 0))
        except OSError as error:
            if error.errno not in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
                raise
        else:
            addresses.append("::1")
    return addresses


def start_forward(request, addresses):
    port = request["port"]
    ssh = shutil.which("ssh")
    if not ssh:
        raise Status("no-ssh")
    target = "[::1]" if request["callback_ipv6"] else "127.0.0.1"
    command = [ssh, "-N", "-o", "ExitOnForwardFailure=yes", "-o", "BatchMode=yes"]
    for address in addresses:
        bind = f"[{address}]" if ":" in address else address
        command += ["-L", f"{bind}:{port}:{target}:{port}"]
    # Same process group, no new session: the helper kills it on every exit path.
    child = subprocess.Popen(
        command + request["ssh_args"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return child


def wait_ready(child, request, addresses):
    until = time.monotonic() + READY_SECONDS
    while time.monotonic() < until and child.poll() is None:
        if listening(child.pid, request["port"]) >= set(addresses):
            return
        time.sleep(0.1)
    raise Status("not-ready")


def open_url(url):
    try:
        result = subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", OPEN],
            check=False,
            input=url.encode(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise Status("failed") from None
    if result.returncode != 0:
        raise Status("failed")


def hold(fd, child, deadline):
    while child.poll() is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or select.select([fd], [], [], min(remaining, 0.5))[0]:
            return  # Lease over, or EOF/any data from the broker.


def stop(child):
    if child and child.poll() is None:
        child.kill()
        child.wait()


def on_signal(signum, frame):
    raise SystemExit(1)


def main(fd=0):
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGHUP, on_signal)
    child = None
    try:
        request = read_request(fd)
        if not approved(request):
            raise Status("denied")
        require_broker(fd)
        if request["port"]:
            addresses = loopback_addresses(request["localhost"])
            child = start_forward(request, addresses)
            deadline = time.monotonic() + request["lease_seconds"]
            wait_ready(child, request, addresses)
        require_broker(fd)
        open_url(request["url"])
        emit("opened")
        if child:
            hold(fd, child, deadline)
    except Status as status:
        emit(str(status))
    except Exception:  # noqa: BLE001
        # Never print exceptions: they could carry the URL.
        try:
            emit("failed")
        except OSError:
            pass
    finally:
        stop(child)


if __name__ == "__main__":
    main()
