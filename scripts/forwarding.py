"""Manage host-side loopback forwarding processes."""

import errno
import json
import os
import signal
import socket
import subprocess
import time
from pathlib import Path

import creation_options
import state


def _bind_probe(probe, port):
    # Like the forward's own listener, ignore connections still closing after a restart.
    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    probe.bind(("127.0.0.1", port))


def allocate_loopback_port(preferred):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            _bind_probe(probe, preferred)
            return preferred
        except OSError as error:
            if error.errno != errno.EADDRINUSE:
                raise
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def forward_args(sandbox, local_port, remote_port):
    return [
        str(sandbox.path / "openshell"),
        "-g",
        sandbox.project,
        "forward",
        "service",
        "--target-port",
        str(remote_port),
        "--local",
        f"127.0.0.1:{local_port}",
        sandbox.id,
    ]


def forward_is_active(sandbox, entry):
    pid = entry.get("pid")
    if type(pid) is not int or pid <= 0:
        return False
    # A stale PID can belong to another process. Match the argv tail used to launch
    # the forward (argv[0] may differ if the CLI re-execs) before reporting or signalling it.
    tail = forward_args(sandbox, entry.get("local_port"), entry.get("remote_port"))[1:]
    if Path("/proc/self").exists():
        try:
            argv = Path(f"/proc/{pid}/cmdline").read_bytes().rstrip(b"\0").split(b"\0")
        except OSError:
            return False
        return argv[-len(tail) :] == [os.fsencode(arg) for arg in tail]
    # No procfs (macOS): ps joins argv with spaces, and none of the tail's arguments contain one.
    result = subprocess.run(
        ["ps", "-ww", "-o", "command=", "-p", str(pid)],
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )
    return result.returncode == 0 and result.stdout.rstrip("\n").endswith(
        " " + " ".join(tail)
    )


def load_forwards(sandbox, *, read_only=False):
    path = sandbox.path / "forwards.json"
    if not path.is_file():
        return []
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(entries, list):
        return []
    alive = [
        entry
        for entry in entries
        if isinstance(entry, dict) and forward_is_active(sandbox, entry)
    ]
    if not read_only and len(alive) != len(entries):
        save_forwards(sandbox, alive)
    return alive


def save_forwards(sandbox, entries):
    path = sandbox.path / "forwards.json"
    if not entries:
        path.unlink(missing_ok=True)
        return
    state.atomic_write(path, json.dumps(entries, indent=2) + "\n", mode=0o600)


def _wait_for_listener(proc, local_port, timeout=10):
    """Wait for the local socket without connecting to the forwarded service."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        code = proc.poll()
        if code is not None:
            raise ValueError(
                f"Port forward exited during startup (exit {code}). Check sandbox status and retry."
            )
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                _bind_probe(probe, local_port)
            except OSError as error:
                if error.errno != errno.EADDRINUSE:
                    raise
                # The port was free at allocation. Give a competing bind time to
                # make the child report failure before treating this as ready.
                time.sleep(0.05)
                code = proc.poll()
                if code is not None:
                    raise ValueError(
                        f"Port forward exited during startup (exit {code}). Check sandbox status and retry."
                    )
                return
        time.sleep(0.05)
    raise ValueError(
        f"Port forward did not open 127.0.0.1:{local_port} within {timeout} seconds. "
        "Check sandbox status and retry."
    )


def start_forward(sandbox, remote_port, preferred_local=None, source="manual"):
    entries = load_forwards(sandbox)
    for entry in entries:
        if entry.get("remote_port") == remote_port and (
            preferred_local is None
            or entry.get("local_port") == preferred_local
            or (
                entry.get("source") == source
                and entry.get("preferred_local") == preferred_local
            )
        ):
            return entry
    local_port = allocate_loopback_port(preferred_local or remote_port)
    proc = subprocess.Popen(
        forward_args(sandbox, local_port, remote_port),
        env=state.cli_env(sandbox),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        _wait_for_listener(proc, local_port)
        entry = {
            "remote_port": remote_port,
            "local_port": local_port,
            "preferred_local": preferred_local,
            "pid": proc.pid,
            "source": source,
        }
        entries.append(entry)
        save_forwards(sandbox, entries)
        return entry
    except BaseException as error:
        state.terminate_process(proc)
        if isinstance(error, ValueError):
            raise ValueError(
                f"{error} Inspect the gateway logs for {sandbox.name} "
                f"and check whether local port {local_port} is available."
            ) from error
        raise


def stop_forwards(sandbox, port=None, *, declared_remote=None):
    entries = load_forwards(sandbox)
    if not entries:
        return []
    kept, stopped = [], []
    for entry in entries:
        if declared_remote is not None:
            match = (
                entry["source"] == "declared"
                and entry["remote_port"] in declared_remote
            )
        else:
            match = port is None or port in (entry["local_port"], entry["remote_port"])
        if not match:
            kept.append(entry)
            continue
        pid = entry.get("pid")
        if forward_is_active(sandbox, entry):
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        stopped.append(entry)
    deadline = time.monotonic() + 2
    pending = stopped
    while pending:
        pending = [entry for entry in pending if forward_is_active(sandbox, entry)]
        if not pending or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    for entry in pending:
        if forward_is_active(sandbox, entry):
            try:
                os.kill(entry["pid"], signal.SIGKILL)
            except ProcessLookupError:
                pass
    deadline = time.monotonic() + 0.5
    while pending and time.monotonic() < deadline:
        time.sleep(0.05)
        pending = [entry for entry in pending if forward_is_active(sandbox, entry)]
    save_forwards(sandbox, kept + pending)
    return [entry for entry in stopped if entry not in pending]


def format_forwards(entries):
    return ", ".join(
        f"http://127.0.0.1:{e['local_port']}->{e['remote_port']}" for e in entries
    )


def parse_port_spec(spec):
    text = str(spec).strip()
    if ":" in text:
        parts = text.split(":")
        if len(parts) != 2 or not all(p.isdecimal() for p in parts):
            raise ValueError(
                f"Invalid port specification {spec!r}. Use PORT or LOCAL_PORT:REMOTE_PORT."
            )
        local_port, remote_port = int(parts[0]), int(parts[1])
    else:
        if not text.isdecimal():
            raise ValueError(
                f"Invalid port specification {spec!r}. Use PORT or LOCAL_PORT:REMOTE_PORT."
            )
        local_port = remote_port = int(text)
    if not (1 <= local_port <= 65535 and 1 <= remote_port <= 65535):
        raise ValueError(f"Port numbers must be between 1 and 65535: {spec!r}.")
    return local_port, remote_port


def normalize_forward_specs(specs, existing=()):
    ports = {entry["remote"]: entry["local"] for entry in existing}
    explicit = {}
    for local, remote in map(parse_port_spec, specs):
        if explicit.setdefault(remote, local) != local:
            raise ValueError(
                f"Conflicting --forward mappings for remote port {remote}."
            )
    ports.update(explicit)
    return [{"local": local, "remote": remote} for remote, local in ports.items()]


def declared_forward_specs(sandbox, plan=None):
    if plan is None:
        plan = sandbox.record.get("creation_plan") or {}
    ports = {
        port: port for port in creation_options.forward_ports(plan.get("options", []))
    }
    ports.update(
        (item["remote"], item["local"])
        for item in sandbox.record.get("forward_ports", [])
    )
    return [(local, remote) for remote, local in ports.items()]


def start_declared_forwards(sandbox):
    started = []
    for local_port, remote_port in declared_forward_specs(sandbox):
        entry = start_forward(
            sandbox, remote_port, preferred_local=local_port, source="declared"
        )
        started.append(entry)
    return started


def forward_command(sandbox, args):
    if args.list:
        entries = load_forwards(sandbox)
        if not entries:
            print(f"No active port forwards for {sandbox.name}.")
            return
        for entry in entries:
            print(
                f"http://127.0.0.1:{entry['local_port']} -> {sandbox.name}:{entry['remote_port']} (pid {entry['pid']})"
            )
        return
    if args.stop_all:
        stopped = stop_forwards(sandbox)
        print(f"Stopped {len(stopped)} port forward(s) for {sandbox.name}.")
        return
    if args.stop is not None:
        _, target_port = parse_port_spec(args.stop)
        stopped = stop_forwards(sandbox, port=target_port)
        if not stopped:
            raise ValueError(
                f"No active port forward matching port {target_port} for {sandbox.name}."
            )
        print(f"Stopped {len(stopped)} port forward(s) for {sandbox.name}.")
        return
    if not args.port:
        raise ValueError(
            "Specify a port (PORT or LOCAL:REMOTE), --list, --stop PORT, or --stop-all."
        )
    local_port, remote_port = parse_port_spec(args.port)
    sandbox.metadata()
    entry = start_forward(
        sandbox, remote_port, preferred_local=local_port, source="manual"
    )
    print(
        f"Forwarding http://127.0.0.1:{entry['local_port']} -> {sandbox.name}:{entry['remote_port']}"
    )
