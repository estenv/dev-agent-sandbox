"""Shared host state, registry, atomic file writes, and SSH config helpers."""

import base64
import errno
import hashlib
import json
import os
import re
import shlex
import socket
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, suppress
from functools import cached_property
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
# Users choose names of up to 19 characters; an upgrade keeps the old sandbox as NAME-previous.
PREVIOUS = "-previous"
NAME_LIMIT = 19
NAME = re.compile(
    r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
)  # Length is checked against the limits above.
SANDBOX_ID = re.compile(r"[a-f0-9]{16}")
WORKLOAD_ID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
PROJECT = re.compile(r"openshell-dev-sb-[a-f0-9]{16}")
WORKLOAD_IMAGE_TAG = re.compile(
    r"openshell-dev-sb-workload:openshell-dev-sb-[a-f0-9]{16}"
)
PROJECT_LABEL = "openshell-dev-sb.project"
SERVICE_LABEL = "openshell-dev-sb.service"
WORKLOAD_LABEL = "openshell.ai/sandbox-id"
SANDBOX_NAME_LABEL = "openshell.ai/sandbox-name"
WORKSPACE_LABEL = "openshell.ai/sandbox-workspace"
REGISTRATION = "sandbox.json"
DEFAULT_NAME = "dev"
UNSET = (
    "OPENSHELL_GATEWAY",
    "OPENSHELL_GATEWAY_ENDPOINT",
    "OPENSHELL_GATEWAY_INSECURE",
)


def client_settings(state_dir):
    return {
        "OPENSHELL_WORKSPACE": "default",
        "XDG_CONFIG_HOME": str(state_dir / "client"),
        "OPENSHELL_LOCAL_TLS_DIR": str(state_dir / "tls"),
    }


def cli_env(sandbox):
    # Podman must keep the host XDG_CONFIG_HOME to find named remote connections.
    return {k: v for k, v in os.environ.items() if k not in UNSET} | client_settings(
        sandbox.path
    )


def windows_launcher():
    """windows_guest sets argv[0] to the PowerShell launcher."""
    return os.environ.get("DEV_SB_WINDOWS") == "1" or sys.argv[0].endswith(
        "sandbox.ps1"
    )


def launcher():
    """Command prefix for user-facing hints; the ./sandbox shim reports how it was invoked."""
    if windows_launcher():
        return ".\\sandbox.ps1"
    return os.environ.get("DEV_SB_LAUNCHER") or "python3 scripts/sandbox.py"


def run(*args, capture=False, check=True, **kwargs):
    return subprocess.run(
        args, check=check, text=True, encoding="utf-8", capture_output=capture, **kwargs
    )


def default_state_root():
    return (
        Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        / "openshell-dev-sb"
    ).resolve()


def state_root():
    return Path(os.environ.get("DEV_SB_STATE") or default_state_root()).resolve()


@contextmanager
def locked_state(state, *, create=True):
    import fcntl

    if create:
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / ".sandbox-command.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextmanager
def reserve_host_services(*, skip_busy=False):
    # Hold the reservation until Podman records the port on the gateway service.
    busy = "Another creation is preparing local services. Try again when it finishes."
    if not sys.platform.startswith("linux"):
        # No abstract sockets: lock a file in the per-user temporary directory.
        import fcntl

        with open(
            Path(tempfile.gettempdir())
            / "openshell-dev-sb-local-service-allocation.lock",
            "a",
        ) as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                if skip_busy:
                    yield False
                    return
                raise ValueError(busy) from error
            yield True
        return
    # The abstract socket is host-wide across users.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as lock:
        try:
            lock.bind("\0openshell-dev-sb-local-service-allocation")
        except OSError as error:
            if error.errno != errno.EADDRINUSE:
                raise
            if skip_busy:
                yield False
                return
            raise ValueError(busy) from error
        yield True


def validate_name(name, limit=NAME_LIMIT):
    if len(name) > limit or not NAME.fullmatch(name):
        raise ValueError(
            f"Use 1 to {limit} lowercase letters, digits, or hyphens, beginning and ending with a letter or digit."
        )
    return name


def require_regular_state_path(path):
    if (
        path.parent.is_symlink()
        or path.is_symlink()
        or (path / REGISTRATION).is_symlink()
    ):
        raise ValueError(
            f"Cannot verify sandbox registration through a symlink: {path}."
        )


def atomic_write(path, content, *, mode=None, fsync=False, staging_dir=None):
    path = Path(path)
    parent = Path(staging_dir) if staging_dir is not None else path.parent
    with tempfile.TemporaryDirectory(dir=parent) as directory:
        staged = Path(directory) / path.name
        if isinstance(content, bytes):
            with staged.open("xb") as file:
                file.write(content)
                if fsync:
                    file.flush()
                    os.fsync(file.fileno())
        else:
            with staged.open("x", encoding="utf-8") as file:
                file.write(content)
                if fsync:
                    file.flush()
                    os.fsync(file.fileno())
        if mode is not None:
            staged.chmod(mode)
        staged.replace(path)
        if fsync:
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)


def write_json(path, data):
    # Keep interrupted writes out of a fresh sandbox's otherwise empty state directory.
    staging_dir = path.parent.parent if path.name == REGISTRATION else path.parent
    atomic_write(
        path,
        json.dumps(data, indent=2) + "\n",
        mode=0o600,
        fsync=True,
        staging_dir=staging_dir,
    )


# OpenShell keeps these phases after the workload or its main process ends, until the next start or stop.
ENDED_PHASES = ("Error", "Completed")
ENDED_GRACE = 20


class Sandbox:
    """A registered sandbox. Its ID keys host state, Podman resources, and the gateway workload;
    its name is only a user-facing label in the registration record."""

    def __init__(self, root, identity, name=None):
        if not SANDBOX_ID.fullmatch(identity):
            raise ValueError(f"Invalid sandbox ID {identity!r}.")
        self.root = root
        self.id = identity
        self.name = (
            name or identity
        )  # The ID stands in until a valid registration is loaded.
        self.path = root / "sandboxes" / identity
        self.project = f"openshell-dev-sb-{identity}"
        self.manifest = self.path / REGISTRATION
        self.record = None
        self.side = None

    def load(self):
        require_regular_state_path(self.path)
        try:
            record = json.loads(self.manifest.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeError) as error:
            raise ValueError(
                f"Invalid sandbox registration at {self.manifest}."
            ) from error
        workload_id = record.get("workload_id") if isinstance(record, dict) else None
        if (
            not isinstance(record, dict)
            or type(record.get("slot")) is not int
            or not 0 <= record["slot"] < 16000
            or record.get("removal_phase")
            not in (None, "runtime", "finalizing", "deleting_workspace", "retained")
            or record.get("port") != 24000 + record["slot"]
            or (
                workload_id not in (None, "")
                and (
                    not isinstance(workload_id, str)
                    or not WORKLOAD_ID.fullmatch(workload_id)
                )
            )
        ):
            raise ValueError(f"Invalid sandbox registration at {self.manifest}.")
        self.record = record
        return self

    def save(self, **fields):
        record = {**(self.record or {}), **fields}
        write_json(self.manifest, record)
        self.record = record

    @property
    def is_retained(self):
        return (self.record or {}).get("removal_phase") == "retained"

    @property
    def removal_in_progress(self):
        return (self.record or {}).get("removal_phase") in (
            "runtime",
            "finalizing",
            "deleting_workspace",
        )

    @property
    def runtime_removed(self):
        return (self.record or {}).get("removal_phase") in (
            "finalizing",
            "deleting_workspace",
            "retained",
        )

    @property
    def stop_confirmed(self):
        """A confirmed OpenShell stop may leave workload containers with a nonzero exit code."""
        return bool((self.record or {}).get("stopped"))

    @property
    def ssh_autostart(self):
        """Whether SSH connections start the sandbox. On unless the user turned it off."""
        return (self.record or {}).get("ssh_autostart", True)

    @property
    def workload_id(self):
        return (self.record or {}).get("workload_id")

    @cached_property
    def gateway(self):
        import gateway as gateway_ops

        return gateway_ops.Gateway(self)

    def cli(self, *args, env=None, **kwargs):
        return run(
            self.path / "openshell",
            "-g",
            self.project,
            *args,
            env={**cli_env(self), **(env or {})},
            **kwargs,
        )

    def metadata(self):
        result = self.cli(
            "sandbox", "get", "-o", "json", "--", self.id, capture=True, timeout=8
        )
        metadata = json.loads(result.stdout)
        identity = metadata["id"]
        if not WORKLOAD_ID.fullmatch(identity) or (
            self.workload_id and identity != self.workload_id
        ):
            raise ValueError(
                f"Gateway returned a different workload identity for {self.name}."
            )
        return metadata

    def wait_for_phase(self, *phases, timeout=45):
        until = time.monotonic() + timeout
        ended = None
        while True:
            metadata = self.metadata()
            phase = metadata["phase"]
            if phase in phases:
                return metadata
            now = time.monotonic()
            # Only a new start leaves these phases, except that a restarted gateway recovers some errors itself.
            if phase not in ENDED_PHASES:
                ended = None
            elif ended is None:
                ended = now
            if now >= until or (ended is not None and now - ended >= ENDED_GRACE):
                reason = next(
                    (
                        f" ({item['message']})"
                        for item in metadata.get("conditions") or []
                        if item.get("type") == "Ready" and item.get("message")
                    ),
                    "",
                )
                raise ValueError(
                    f"{self.name} is {phase}{reason}. Expected {' or '.join(phases)}."
                )
            time.sleep(0.5)

    def workload_state(self):
        if not self.workload_id:
            return None
        import inventory

        containers = inventory.podman_containers(
            "label=openshell.managed=true",
            "label=openshell.ai/isolation-role=sandbox",
            f"label={WORKLOAD_LABEL}={self.workload_id}",
        )
        if len(containers) > 1:
            raise ValueError(
                f"Podman returned multiple workload containers for {self.name}."
            )
        return containers[0]["State"] if containers else None


def read_registry(root):
    """Names, default and upgrade pairs are published in one atomic replacement."""
    path = root / "registry.json"
    if path.is_symlink():
        raise ValueError(f"Refusing registry symlink: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"names": {}, "default": None, "upgrades": {}}
    try:
        names, pairs = data["names"], data["upgrades"]
        ids = {identity: name for name, identity in names.items()}
        for name, identity in names.items():
            validate_name(name, NAME_LIMIT + len(PREVIOUS))
            if not SANDBOX_ID.fullmatch(identity):
                raise ValueError
        if len(ids) != len(names) or (
            data["default"] is not None and data["default"] not in ids
        ):
            raise ValueError
        if set(pairs).intersection(pairs.values()) or any(
            ids[old] != ids[new] + PREVIOUS for new, old in pairs.items()
        ):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise ValueError(f"Invalid sandbox registry at {path}.") from error
    return data


def write_registry(root, data):
    write_json(root / "registry.json", data)


def registered(root, registry=None):
    if registry is None:
        registry = read_registry(root)
    sandboxes = []
    for name, identity in sorted(registry["names"].items()):
        sandbox = Sandbox(root, identity, name)
        pairs = registry["upgrades"]
        sandbox.side = (
            "pending"
            if identity in pairs
            else "previous"
            if identity in pairs.values()
            else None
        )
        with suppress(OSError, ValueError):
            sandbox.load()
        sandboxes.append(sandbox)
    return sandboxes


def find(root, name):
    return next((sandbox for sandbox in registered(root) if sandbox.name == name), None)


def is_registered(root, name):
    return name in read_registry(root)["names"]


def check_owner(registry, sandbox):
    if registry["names"].get(sandbox.name) != sandbox.id:
        raise ValueError(
            f"The registration of {sandbox.name} changed. Retry the command."
        )


def record_attempt(root, sandbox=None, previous=None, *, restart=False):
    """The host reservation protects the single in-flight creation, including crash recovery."""
    with locked_state(root):
        registry = read_registry(root)
        if sandbox is None:
            if "attempt" not in registry:
                return
            registry.pop("attempt")
        else:
            attempt = {"id": sandbox.id, "name": sandbox.name}
            if previous:
                check_owner(registry, previous)
                attempt.update(previous=previous.id, restart=restart)
            registry["attempt"] = attempt
        write_registry(root, registry)


def defer_attempt(root):
    """Keep an attempt whose cleanup failed for the next creation; its original was already handled."""
    with locked_state(root):
        registry = read_registry(root)
        registry["attempt"].update(cleanup_failed=True, restart=False)
        write_registry(root, registry)


def unregister(root, sandbox):
    with locked_state(root):
        registry = read_registry(root)
        if sandbox.id in registry["names"].values():
            check_owner(registry, sandbox)
            del registry["names"][sandbox.name]
            if registry["default"] == sandbox.id:
                registry["default"] = None
            write_registry(root, registry)


def complete_upgrade(root, previous, new, *, revert):
    discard, keep = (new, previous) if revert else (previous, new)
    with locked_state(root):
        registry = read_registry(root)
        if registry["upgrades"].pop(new.id, None) != previous.id:
            raise ValueError(f"The upgrade of {new.name} changed.")
        del registry["names"][previous.name]
        registry["names"][new.name] = keep.id
        if revert or registry["default"] == discard.id:
            registry["default"] = keep.id
        write_registry(root, registry)


def remember(root, sandbox):
    with locked_state(root):
        registry = read_registry(root)
        check_owner(registry, sandbox)
        registry["default"] = sandbox.id
        write_registry(root, registry)


def publish(root, sandbox, previous=None):
    with locked_state(root):
        registry = read_registry(root)
        names, pairs = registry["names"], registry["upgrades"]
        if sandbox.id in names.values():
            raise ValueError(f"Sandbox ID {sandbox.id} already registered.")
        name = sandbox.name
        if previous:
            check_owner(registry, previous)
            if (
                previous.name != name
                or name + PREVIOUS in names
                or previous.id in pairs
                or previous.id in pairs.values()
            ):
                raise ValueError(f"Cannot replace {name}: upgrade conflict.")
            names[name + PREVIOUS] = previous.id
            pairs[sandbox.id] = previous.id
        elif name in names:
            raise ValueError(
                f"Sandbox {name!r} is already registered. Choose another name."
            )
        names[name] = sandbox.id
        registry["default"] = sandbox.id
        write_registry(root, registry)


def select_sandbox(root, name, *, note=True):
    """Explicit NAME, else the only registered sandbox, else the remembered default.

    Ignore previous versions for implicit selection unless explicitly chosen with use."""
    registry = read_registry(root)
    sandboxes = registered(root, registry)
    if name is not None:
        sandbox = next((item for item in sandboxes if item.name == name), None)
        if sandbox:
            return sandbox.load()
        raise ValueError(
            f"No sandbox named {name!r} is registered. Run {launcher()} status --details to find unregistered resources."
        )
    current = registry["default"]
    sandboxes = [
        item for item in sandboxes if item.side != "previous" or item.id == current
    ] or sandboxes
    if len(sandboxes) == 1:
        return sandboxes[0].load()
    if not sandboxes:
        raise ValueError(
            f"No sandboxes are registered. Run {launcher()} create to make one."
        )
    for sandbox in sandboxes:
        if sandbox.id == current:
            sandbox.load()
            if note:
                print(
                    f"Using default sandbox {sandbox.name} (change with {launcher()} use NAME).",
                    file=sys.stderr,
                )
            return sandbox
    raise ValueError(
        f"No default sandbox is set. Run {launcher()} use NAME or name one of: "
        + ", ".join(item.name for item in sandboxes)
    )


def default_new_name(root):
    """First free name in dev, dev-2, dev-3, ..."""
    taken = {sandbox.name for sandbox in registered(root)}
    candidates = (
        DEFAULT_NAME if index == 1 else f"{DEFAULT_NAME}-{index}"
        for index in range(1, 1000)
    )
    return next(name for name in candidates if name not in taken)


def ssh_alias(sandbox):
    """Stable for a name in a state directory, so it survives upgrade and revert; a non-default
    DEV_SB_STATE adds its hash to keep separate registries apart."""
    root = sandbox.root
    if root == default_state_root():
        return f"openshell-{sandbox.name}"
    return (
        f"openshell-{sandbox.name}-{hashlib.sha256(os.fsencode(root)).hexdigest()[:10]}"
    )


def ssh_proxy_args(sandbox):
    # The CLI refuses SSH it cannot verify; with a pin file it checks the gateway-published host key.
    return [
        "/usr/bin/env",
        *(arg for key in UNSET for arg in ("-u", key)),
        *(f"{key}={value}" for key, value in client_settings(sandbox.path).items()),
        str(sandbox.path / "openshell"),
        "-g",
        sandbox.project,
        "ssh-proxy",
        f"--gateway-name={sandbox.project}",
        f"--name={sandbox.id}",
        f"--known-hosts={sandbox.path / 'ssh_known_hosts'}",
    ]


def ssh_entry(sandbox, metadata, *, start=False):
    """start: the published config for users, whose ProxyCommand starts a stopped sandbox.
    Launcher-internal connections run while the launcher holds the state lock and connect directly."""
    if metadata["phase"] != "Ready":
        raise ValueError(f"Start {sandbox.name} before generating its SSH config.")
    fingerprint = metadata.get("host_key_fingerprint", "")
    if not isinstance(fingerprint, str) or not re.fullmatch(
        r"SHA256:[A-Za-z0-9+/]{43}", fingerprint
    ):
        raise ValueError(
            "The authenticated gateway did not report a valid SSH fingerprint."
        )

    # OpenSSH applies ConnectTimeout to the banner exchange through a ProxyCommand, so with
    # start it must cover a cold start, including booting a Podman machine on macOS.
    timeout = 300 if start else 10
    proxy_args = (
        [
            sys.executable,
            str(REPO / "scripts/sandbox.py"),
            "_ssh-proxy",
            sandbox.id,
            str(sandbox.root),
            sandbox.name,
        ]
        if start
        else ssh_proxy_args(sandbox)
    )
    return {
        "alias": ssh_alias(sandbox),
        "host_key_alias": f"sandbox-{metadata['id']}",
        "fingerprint": fingerprint,
        "timeout": timeout,
        "proxy_args": proxy_args,
    }


def ssh_config(sandbox, metadata, *, host_key_output=None, start=False):
    entry = ssh_entry(sandbox, metadata, start=start)
    # OpenSSH expands percent tokens in both commands. ProxyCommand then goes
    # through a shell, while KnownHostsCommand uses OpenSSH's argument parser.
    python = sys.executable
    script = str(REPO / "scripts/sandbox.py")
    verify_args = [python, script]
    if host_key_output is not None:
        verify_args.append(str(host_key_output))
    if any(
        "\n" in value or "\r" in value for value in (*verify_args, str(sandbox.path))
    ):
        raise ValueError("SSH config paths must fit on one line.")
    if any("${" in value for value in verify_args):
        raise ValueError(
            "OpenSSH expands environment references in KnownHostsCommand. Use paths without '${'."
        )
    proxy = shlex.join(entry["proxy_args"]).replace("%", "%%")
    verify_command = " ".join(
        '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'
        for value in verify_args[:2]
    )
    verify = f"{verify_command} _ssh-host-key {entry['fingerprint']} %I %H %f %t %K"
    if host_key_output is not None:
        output = (
            verify_args[2].replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
        )
        verify += f' "{output}"'
    return f"""Host {entry["alias"]}
    HostName openshell-sandbox
    User sandbox
    BatchMode yes
    ConnectTimeout {entry["timeout"]}
    ServerAliveInterval 15
    PubkeyAuthentication no
    IdentityAgent none
    IdentityFile none
    ForwardAgent no
    ForwardX11 no
    ControlMaster no
    ControlPath none
    StrictHostKeyChecking yes
    HostKeyAlias {entry["host_key_alias"]}
    UserKnownHostsFile /dev/null
    GlobalKnownHostsFile /dev/null
    KnownHostsCommand {verify}
    ProxyCommand {proxy}
"""


def save_ssh_config(sandbox, metadata):
    config = ssh_config(sandbox, metadata, start=True)
    if windows_launcher():
        ensure_ssh_pin(sandbox, metadata)
    config_path = sandbox.path / "ssh_config"
    atomic_write(config_path, config, mode=0o600)
    return config_path


def ssh_pinned_key(sandbox, fingerprint):
    """Read the public key cached by the OpenShell proxy, checking the gateway's pin."""
    try:
        lines = (
            (sandbox.path / "ssh_known_hosts").read_text(encoding="ascii").splitlines()
        )
    except (FileNotFoundError, UnicodeDecodeError):
        return None
    for line in lines:
        fields = line.split()
        if len(fields) != 3 or fields[0] != f"openshell-{sandbox.id}.default":
            continue
        _, key_type, key = fields
        if not re.fullmatch(r"[A-Za-z0-9@._+-]+", key_type):
            continue
        try:
            blob = base64.b64decode(key, validate=True)
        except ValueError:
            continue
        digest = (
            base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")
        )
        if fingerprint == f"SHA256:{digest}":
            return f"{key_type} {key}"
    return None


def ensure_ssh_pin(sandbox, metadata):
    fingerprint = metadata["host_key_fingerprint"]
    if ssh_pinned_key(sandbox, fingerprint) is not None:
        return
    # The Linux client can use KnownHostsCommand. A verified connection through
    # the proxy also caches the full public key for the Windows client to use.
    with temp_ssh_config(sandbox, metadata) as config:
        run("ssh", "-F", config, "-nT", ssh_alias(sandbox), "true", timeout=20)
    if ssh_pinned_key(sandbox, fingerprint) is None:
        raise ValueError(
            f"OpenShell did not cache the verified SSH host key for {sandbox.name}."
        )


def prepare_ssh_config(sandbox, metadata):
    config_path = save_ssh_config(sandbox, metadata)
    print(f"SSH host {ssh_alias(sandbox)} is available in {config_path}.")


def ssh_host_key(expected, reason, host, fingerprint, key_type, key, output=None):
    # OpenSSH asks once for algorithm ordering and again with the offered key.
    if reason == "HOSTNAME" and fingerprint == expected:
        if output is not None:
            Path(output).write_text(f"{key_type} {key}\n", encoding="ascii")
        print(host, key_type, key)


def terminate_process(proc, timeout=2):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def get_policy(sandbox, *, full=False):
    mode = "--full" if full else "--base"
    response = sandbox.cli(
        "policy", "get", mode, "--output", "json", "--", sandbox.id, capture=True
    )
    data = json.loads(response.stdout)
    if not isinstance(data, dict) or not isinstance(data.get("policy"), dict):
        raise ValueError(f"The gateway did not return a policy for {sandbox.name}.")
    return data["policy"]


@contextmanager
def staged_policy(sandbox, policy):
    with tempfile.TemporaryDirectory(dir=sandbox.path) as directory:
        path = Path(directory) / "policy.json"
        path.write_text(json.dumps(policy, indent=2) + "\n", encoding="utf-8")
        sandbox.cli("policy", "lint", path)
        yield path


@contextmanager
def temp_ssh_config(sandbox, metadata, *, host_key_output=None):
    with tempfile.TemporaryDirectory() as directory:
        config = Path(directory) / "ssh_config"
        config.write_text(
            ssh_config(sandbox, metadata, host_key_output=host_key_output),
            encoding="utf-8",
        )
        yield config


def open_shell(sandbox, metadata):
    with temp_ssh_config(sandbox, metadata) as config:
        run("ssh", "-F", config, "-t", ssh_alias(sandbox))


def install_ssh_include(root):
    """Prepend the shared Include to ~/.ssh/config once, before any Host/Match blocks."""
    home = Path.home()
    pattern = root / "sandboxes/*/ssh_config"
    paths = {str(pattern)}
    if pattern.is_relative_to(home):
        paths.add("~/" + str(pattern.relative_to(home)))
    return add_ssh_include(home / ".ssh", paths, min(paths, key=len))


def add_ssh_include(ssh_dir, paths, shown):
    """Prepend `Include shown` to ssh_dir/config unless an Include of any of paths is present."""
    line = f'Include "{shown}"' if re.search(r"\s", shown) else f"Include {shown}"
    ssh_dir.mkdir(mode=0o700, exist_ok=True)
    config = ssh_dir / "config"
    try:
        text = config.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    for existing in text.splitlines():
        keyword, _, value = existing.strip().partition(" ")
        if keyword.lower() == "include" and value.strip().strip('"') in paths:
            print(f"{config} already includes the sandbox SSH configs.")
            return config
    target = config.resolve() if config.exists() else config
    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else 0o600
    atomic_write(target, f"{line}\n" + (f"\n{text}" if text else ""), mode=mode)
    print(f"Added to the top of {config}: {line}")
    return config
