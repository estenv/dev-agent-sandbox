"""Host-side GNOME Keyring helpers for stock-derived sandboxes."""

import os
import re
import secrets
import stat
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

import state

KEYRING_SERVICE = "/usr/local/libexec/openshell-dev-sb-keyring"
KEYRING_BUS = "unix:path=/tmp/openshell-dev-sb-keyring/bus"
KEYRING_KEY = "keyring-key"
KEYRING_RESET = "keyring-reset"


def enabled(sandbox):
    """Return True when the sandbox uses the stock base image with built-in keyring."""
    record = sandbox.record or {}
    plan = record.get("creation_plan") or {}
    return not plan.get("custom_image")


def write_key(path, content=None):
    # The first line identifies the collection; only the second is secret.
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="ascii", dir=path.parent
    ) as staged:
        staged.write(content or f"{secrets.token_hex(16)}\n{secrets.token_hex(32)}\n")
        staged.flush()
        os.fsync(staged.fileno())
        # Linking publishes the complete file and refuses to replace an existing key.
        os.link(staged.name, path)


def copy_keys(source, destination):
    """Give an upgraded sandbox the previous sandbox's valid unlock key and any scheduled reset,
    so the keyring store copied with its workspace stays usable."""
    for name in (KEYRING_KEY, KEYRING_RESET):
        try:
            identity, secret = read_key(source / name)
        except FileNotFoundError:
            continue
        write_key(destination / name, f"{identity}\n{secret}\n")


IDENTITY_MEMBER = ".local/share/openshell-dev-sb/keyring/identity"


def archive_identity(archive):
    """Return the keyring identity recorded in a workspace archive, or None."""
    try:
        with tarfile.open(archive, "r|gz") as tar:
            for member in tar:
                if member.name.removeprefix("./") != IDENTITY_MEMBER:
                    continue
                if not member.isreg() or member.size > 33:
                    return None
                extracted = tar.extractfile(member)
                if extracted is None:
                    return None
                data = extracted.read(34)
                match = re.fullmatch(rb"([0-9a-f]{32})\n?", data)
                return match[1].decode("ascii") if match else None
    except (OSError, EOFError, tarfile.TarError):
        pass
    return None


def find_key(root, identity, exclude=None):
    """Return the content of a valid host unlock key for identity, or None."""
    if identity is None:
        return None
    for path in sorted((Path(root) / "sandboxes").glob(f"*/{KEYRING_KEY}")):
        if path.parent == exclude or path.parent.is_symlink():
            continue
        try:
            found, secret = read_key(path)
        except (OSError, ValueError):
            continue
        if found == identity:
            return f"{identity}\n{secret}\n"
    return None


def read_key(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as key:
        info = os.fstat(key.fileno())
        if info.st_uid != os.getuid() or info.st_mode != (stat.S_IFREG | 0o600):
            raise ValueError("Invalid unlock key file permissions.")
        data = key.read(99)
    match = re.fullmatch(rb"([0-9a-f]{32})\n([0-9a-f]{64})\n", data)
    if match is None:
        raise ValueError("Invalid unlock key file.")
    return match[1].decode("ascii"), match[2].decode("ascii")


def _ssh(sandbox, metadata, *args, secret=""):
    with state.temp_ssh_config(sandbox, metadata) as config:
        result = state.run(
            "ssh",
            "-F",
            config,
            "-T",
            state.ssh_alias(sandbox),
            KEYRING_SERVICE,
            *args,
            input=secret,
            capture=True,
            check=False,
            timeout=35,
        )
    status = result.stdout.strip()
    return (
        status
        if result.returncode == 0 and status in {"ready", "locked", "inactive"}
        else "unavailable"
    )


def start(sandbox, metadata):
    if not enabled(sandbox):
        return
    staged = sandbox.path / KEYRING_RESET
    key = sandbox.path / KEYRING_KEY
    reset = os.path.lexists(staged)
    try:
        identity, secret = read_key(staged if reset else key)
    except (OSError, ValueError):
        print(
            f"{sandbox.name}: keyring=locked (launcher unlock key is missing or invalid).",
            file=sys.stderr,
        )
        return "locked"
    try:
        status = _ssh(
            sandbox, metadata, "start", identity, str(int(reset)), secret=secret
        )
        if reset and status == "ready":
            staged.replace(key)
    except (OSError, ValueError, subprocess.SubprocessError):
        status = "unavailable"
    print(
        f"{sandbox.name}: keyring={status}",
        file=sys.stdout if status == "ready" else sys.stderr,
    )
    return status


def local_status(sandbox, workload):
    """Inspect local keyring state without opening an SSH connection."""
    if not enabled(sandbox):
        return "disabled"
    if sandbox.runtime_removed:
        return "retained"
    if os.path.lexists(sandbox.path / KEYRING_RESET):
        return "reset-pending"
    key_path = sandbox.path / KEYRING_KEY
    if not os.path.lexists(key_path):
        return "not-initialized"
    try:
        read_key(key_path)
    except (OSError, ValueError):
        return "locked"
    if workload == "stopped":
        return "stopped"
    if workload == "running":
        return "enabled"
    return "unavailable"


def live_status(sandbox, workload):
    """Probe the running sandbox's D-Bus Secret Service over SSH."""
    status = local_status(sandbox, workload)
    if status == "not-initialized" and workload == "running":
        return "locked"  # start initializes the key, so a running sandbox without one cannot unlock
    if status != "enabled":
        return status
    try:
        return _ssh(sandbox, sandbox.metadata(), "status")
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unavailable"


def reset(sandbox, confirm):
    """Stage a new unlock key; the next start archives the old store and creates an empty one."""
    if not enabled(sandbox) or sandbox.runtime_removed:
        raise ValueError(
            "Reset requires a registered sandbox created with GNOME Keyring."
        )
    if not confirm:
        raise ValueError(
            "Reset replaces the store with an empty one, restarting a running sandbox. "
            "Use --confirm to keep the old store only as an archive."
        )
    staged = sandbox.path / KEYRING_RESET
    if os.path.lexists(staged):
        try:
            read_key(staged)
        except (OSError, ValueError):
            staged.unlink()
    if not os.path.lexists(staged):
        write_key(staged)
