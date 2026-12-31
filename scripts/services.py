"""Lifecycle of detached launcher workers."""

import fcntl
import glob
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager

import state

BROWSER_LOCK = ".browser-service.lock"
LOGIN_LOCK = ".host-login.lock"
RELAY_LOCK = ".mcp-relay.lock"
LOCKS = {BROWSER_LOCK, LOGIN_LOCK, RELAY_LOCK}
GONE_SECONDS = 30
CHECK_INTERVAL = 10


def stop_all(sandbox, wait_seconds=0):
    import browser_bridge
    import host_login
    import mcp_relay

    browser_bridge.windows_targets.discard(sandbox.id)
    browser_bridge.stop_sandbox_bridge(sandbox.path, wait_seconds=wait_seconds)
    host_login.stop(sandbox)
    mcp_relay.stop(sandbox)


@contextmanager
def lock(path, *, create=True):
    """Yield whether the worker lock was free, without waiting for another worker."""
    if not create and not path.exists():
        yield True
        return
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def spawn(sandbox, command):
    return subprocess.Popen(
        [
            sys.executable,
            "-B",
            str(state.REPO / "scripts/sandbox.py"),
            command,
            sandbox.id,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        start_new_session=True,
        env={**os.environ, "DEV_SB_STATE": str(sandbox.root)},
    )


def run_service(identity, serve):
    sandbox = next(
        (item for item in state.registered(state.state_root()) if item.id == identity),
        None,
    )
    if sandbox is None:
        raise ValueError("The sandbox is no longer registered.")
    # Windows launcher snapshot pruning skips leased snapshots.
    lease = os.open(state.REPO, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lease, fcntl.LOCK_SH)
        serve(sandbox)
    finally:
        os.close(lease)


def interop_env():
    """A detached worker can outlive the terminal whose WSL_INTEROP socket it inherited."""
    for path in [
        os.environ.get("WSL_INTEROP"),
        *sorted(glob.glob("/run/WSL/*_interop")),
    ]:
        if path:
            with socket.socket(socket.AF_UNIX) as probe:
                try:
                    probe.connect(path)
                except OSError:
                    continue
                return {**os.environ, "WSL_INTEROP": path}
    return None


def windows_env():
    """Let WSL discover its own socket if none of the known paths worked."""
    return interop_env() or {
        key: value for key, value in os.environ.items() if key != "WSL_INTEROP"
    }


class Availability:
    """Allow a restart, but release the snapshot if the workload stays unreachable."""

    def __init__(self, sandbox, *, require_gateway=False):
        self.require_gateway = require_gateway
        self.sandbox = sandbox
        self.deadline = None
        self.running = False
        self.next_check = 0

    def keep_alive(self):
        import inventory

        sandbox = self.sandbox
        try:
            if sandbox.id not in state.read_registry(sandbox.root)["names"].values():
                return False
            if time.monotonic() < self.next_check:
                return True
            sandbox.load()
            if sandbox.record.get("stopped") or sandbox.record.get("removal_phase"):
                return False
            gateway, workload = inventory.observed_status(sandbox)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            gateway, workload = "unreachable", "unknown"
        now = time.monotonic()
        self.next_check = now + CHECK_INTERVAL
        self.running = gateway == workload == "running"
        if workload in ("stopped", "missing", "identity mismatch"):
            return False
        # A live or restarting workload can still need credential revocation.
        if self.running or (
            not self.require_gateway
            and workload in ("running", "starting", "restarting")
        ):
            self.deadline = None
        elif self.deadline is None:
            self.deadline = now + GONE_SECONDS
        return self.deadline is None or now < self.deadline
