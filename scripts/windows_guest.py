"""Stage the Linux CLI on the sandbox machine and translate Windows file paths."""

import fcntl
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from contextlib import ExitStack, contextmanager, redirect_stdout
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory

STAGED_DIRS = (
    "scripts",
    "images",
    "deploy/podman",
    "policy",
    "company",
    "local/options",
)
SHA256_DIR = re.compile(r"[0-9a-f]{64}")
# Not the folder of launchers that used a Podman machine: each removes configs that it does not own.
WINDOWS_SSH_DIR = "openshell-sandbox"
# Points at the latest staged snapshot. Windows SSH configs run commands through it,
# so pulling a new checkout updates them after the next launcher command.
CURRENT = "current"
WINDOWS_SSH_LOCK = ".windows-ssh.lock"


def launcher_root():
    return Path.home() / ".local/share/openshell-dev-sb/launcher"


def normalize_crlf(content):
    """Normalize CRLF to LF for UTF-8 text files while leaving binary files untouched."""
    if b"\r\n" not in content or b"\x00" in content:
        return content
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        return content
    return content.replace(b"\r\n", b"\n")


@contextmanager
def lock_directory(path, mode):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, mode)
        yield
    finally:
        os.close(descriptor)


def publish_current(deployment):
    """Atomically point launcher/current at deployment. Callers hold the deployments lock."""
    link = deployment.parent / CURRENT
    if link.is_symlink() and os.readlink(link) == deployment.name:
        return
    temporary = deployment.parent / f".{CURRENT}-{os.getpid()}"
    temporary.unlink(missing_ok=True)
    temporary.symlink_to(deployment.name)
    os.replace(temporary, link)


def prune_stale_deployments(deployment, state_root):
    """Best-effort removal of unreferenced launcher snapshots."""
    try:
        active = {deployment.name}
        link = deployment.parent / CURRENT
        if link.is_symlink():
            active.add(os.readlink(link))
        with ExitStack() as locked:
            candidates = []
            for entry in deployment.parent.iterdir():
                if (
                    entry.is_symlink()
                    or not entry.is_dir()
                    or entry.name in active
                    or not SHA256_DIR.fullmatch(entry.name)
                ):
                    continue
                try:
                    locked.enter_context(
                        lock_directory(entry, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    )
                except BlockingIOError:
                    continue
                candidates.append(entry)
            if not candidates:
                return
            referenced = [
                config.read_text(encoding="utf-8", errors="ignore")
                for config in state_root.glob("sandboxes/*/ssh_config")
                if config.is_file()
            ]
            for entry in candidates:
                if not any(entry.name in text for text in referenced):
                    shutil.rmtree(entry, ignore_errors=True)
    except OSError:
        pass


@contextmanager
def staged_launcher(source, *, prune=True, reuse=False):
    deployments = launcher_root()
    deployments.mkdir(mode=0o700, parents=True, exist_ok=True)
    with ExitStack() as lease:
        # Serialize staging, publishing and pruning. Keep the snapshot locked until the
        # command exits so builds and detached browser workers keep their files.
        with lock_directory(deployments, fcntl.LOCK_EX):
            current = deployments / CURRENT
            deployment = (
                current.resolve()
                if reuse and current.is_dir()
                else stage(source, deployments)
            )
            lease.enter_context(lock_directory(deployment, fcntl.LOCK_SH))
            publish_current(deployment)
            sys.path.insert(0, str(deployment / "scripts"))
            import sandbox
            import state

            if prune:
                prune_stale_deployments(deployment, state.state_root())
        yield sandbox


def stage(source, deployments):
    files = {}
    for directory in STAGED_DIRS:
        root = source / directory
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(source)
            if not path.is_file() or "__pycache__" in relative.parts:
                continue
            content = normalize_crlf(path.read_bytes())
            files[relative] = (content, path.stat().st_mode & 0o555)

    manifest = {
        path.as_posix(): [hashlib.sha256(data).hexdigest(), permissions]
        for path, (data, permissions) in files.items()
    }
    revision = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    # Keep the snapshot path stable for generated SSH commands and active builds.
    deployment = deployments / revision
    if not deployment.is_dir():
        with TemporaryDirectory(dir=deployments) as temporary:
            snapshot = Path(temporary) / "source"
            for relative, (data, permissions) in files.items():
                destination = snapshot / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(data)
                destination.chmod(0o600 | permissions)
            snapshot.chmod(0o700)
            snapshot.rename(deployment)
    return deployment


def windows_path(value, cwd):
    if not value:
        raise ValueError("Path must not be empty.")
    if value.startswith("/") and not value.startswith("//"):
        return Path(value)
    path = PureWindowsPath(value)
    if path.drive and not path.is_absolute():
        raise ValueError(f"Use a full Windows path instead of {value!r}.")
    windows = str(cwd / path)
    # wslpath may require the last path component to exist. Walk back for outputs.
    remainder = []
    while True:
        result = subprocess.run(
            ["wslpath", "-u", windows], check=False, capture_output=True, text=True
        )
        if result.returncode == 0:
            return Path(result.stdout.rstrip("\n")).joinpath(*reversed(remainder))
        parent = PureWindowsPath(windows).parent
        if str(parent) == windows:
            raise ValueError(
                f"Cannot access Windows path {value!r} from the sandbox machine."
            )
        remainder.append(PureWindowsPath(windows).name)
        windows = str(parent)


def main():
    os.environ.pop("CONTAINER_CONNECTION", None)
    os.environ.pop("CONTAINER_HOST", None)
    request = json.loads(os.environ.pop("OPEN_SHELL_DEV_SB_WINDOWS_REQUEST"))
    os.environ["DEV_SB_WINDOWS"] = (
        "1"  # Marks the Windows launcher for this process and its children.
    )
    os.umask(0o077)
    reuse = request["args"][:1] == ["_browser-service"] and not request.get(
        "stage", True
    )
    with staged_launcher(
        Path(__file__).resolve().parents[1],
        prune=not request.get("read_only"),
        reuse=reuse,
    ) as sandbox:
        dispatch(sandbox, request)


def dispatch(sandbox, request):
    import browser_bridge
    import host_login
    import state

    arguments = request["args"]
    if arguments in (["setup", "-h"], ["setup", "--help"]):
        print("Usage: .\\sandbox.ps1 " + sandbox.COMMANDS["usage"]["setup"])
        return
    if arguments == ["setup"]:
        sandbox.check_prerequisites()
        print("Sandbox machine is ready. Run .\\sandbox.ps1 create from PowerShell.")
        return
    if arguments[:1] == ["_browser-service"]:
        browser_bridge.run_service(arguments[1:], request["browser_helper"])
        return
    cwd = PureWindowsPath(request["cwd"])
    if request.get("host_clis") and not request.get("read_only"):
        host_login.record_windows_clis(state.state_root(), request["host_clis"])
    ssh_dir = windows_path(request["ssh_dir"], cwd)
    ssh_config = arguments[:1] == ["ssh-config"] and not {"-h", "--help"}.intersection(
        arguments
    )
    if ssh_config and "--install" in arguments:
        if len(arguments) != 2:
            raise ValueError("ssh-config --install covers every sandbox; omit NAME.")
        (ssh_dir / WINDOWS_SSH_DIR).mkdir(mode=0o700, parents=True, exist_ok=True)
        sync_windows_ssh(state.state_root(), ssh_dir, request)
        state.add_ssh_include(
            ssh_dir, {f"{WINDOWS_SSH_DIR}/*.conf"}, f"{WINDOWS_SSH_DIR}/*.conf"
        )
        return
    sys.argv[0] = ".\\sandbox.ps1"
    browser_bridge.windows_targets.clear()
    resumed = None
    try:
        if ssh_config:
            with redirect_stdout(io.StringIO()) as output:
                sandbox.cli(arguments, host_path=lambda value: windows_path(value, cwd))
            alias = re.search(
                r"^Host ([A-Za-z0-9._-]+)$", output.getvalue(), re.MULTILINE
            )
            (ssh_dir / WINDOWS_SSH_DIR).mkdir(mode=0o700, parents=True, exist_ok=True)
            configs = sync_windows_ssh(state.state_root(), ssh_dir, request)
            if not alias or f"{alias[1]}.conf" not in configs:
                raise ValueError("Could not verify the Windows SSH configuration.")
            print(configs[f"{alias[1]}.conf"], end="")
            return
        result = sandbox.cli(
            arguments,
            host_path=lambda value: windows_path(value, cwd),
            sync_host_ssh=lambda root: sync_windows_ssh(root, ssh_dir, request),
        )
        if arguments[:1] == ["_resume"]:
            resumed = result
    finally:
        if resumed is not None or browser_bridge.windows_targets:
            handoff = {"browser_ids": sorted(browser_bridge.windows_targets)}
            if resumed is not None:
                handoff["resolved_name"] = resumed.name
            response = windows_path(request["response"], cwd)
            response.write_text(json.dumps(handoff), encoding="ascii")
        if (
            not ssh_config
            and not request.get("read_only")
            and arguments[:1] != ["remove"]
        ):
            try:
                sync_windows_ssh(state.state_root(), ssh_dir, request)
            except (OSError, ValueError) as error:
                print(
                    f"sandbox: could not refresh Windows SSH configs: {error}",
                    file=sys.stderr,
                )


def windows_ssh_config(text, distribution, user, wsl_exe, pin_file):
    """Use a static host key pin and run the proxy from launcher/current in the sandbox machine."""
    executable = PureWindowsPath(wsl_exe)
    if (
        not executable.is_absolute()
        or any(char in wsl_exe for char in '"\r\n')
        or "${" in wsl_exe
    ):
        raise ValueError(
            "The Windows WSL executable must be an absolute path without quotes or environment references."
        )
    prefix = f'"{executable.as_posix().replace("%", "%%")}" -d {distribution} -u {user} --cd / --exec '
    # state.REPO resolves symlinks, so match both spellings of the launcher directory.
    roots = {re.escape(str(launcher_root())), re.escape(str(launcher_root().resolve()))}
    snapshot = re.compile("(?:" + "|".join(sorted(roots)) + r")/[0-9a-f]{64}(?=/)")
    current = str(launcher_root() / CURRENT)
    lines = []
    for line in text.splitlines():
        keyword, _, value = line.strip().partition(" ")
        if keyword == "UserKnownHostsFile":
            lines.append(f"    UserKnownHostsFile ~/.ssh/{WINDOWS_SSH_DIR}/{pin_file}")
            line = "    UpdateHostKeys no"
        elif keyword == "GlobalKnownHostsFile":
            line = "    GlobalKnownHostsFile none"
        elif keyword == "KnownHostsCommand":
            # Win32 OpenSSH can lose redirected stdin when it runs this command.
            line = "    KnownHostsCommand none"
        elif keyword == "ProxyCommand":
            # The Linux entry is shell-quoted; Windows takes double-quoted arguments.
            argv = [
                "/bin/sandbox-host-run",
                "/usr/bin/env",
                "DEV_SB_WINDOWS=1",
                *(
                    snapshot.sub(lambda _: current, arg)
                    for arg in shlex.split(value.replace("%%", "%"))
                ),
            ]
            if any('"' in arg or "\\" in arg for arg in argv):
                raise ValueError(
                    "SSH proxy arguments must not contain double quotes or backslashes."
                )
            quoted = " ".join(
                f'"{arg}"' if re.search(r"\s", arg) else arg for arg in argv
            )
            line = f"    {keyword} {prefix}{quoted.replace('%', '%%')}"
        lines.append(line)
    return "\n".join(lines) + "\n"


def sync_windows_ssh(state_root, ssh_dir, request):
    """Mirror each sandbox's SSH config and host key pin for Windows OpenSSH."""
    target = ssh_dir / WINDOWS_SSH_DIR
    try:
        mode = target.stat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(mode):
        raise ValueError(f"Expected a Windows SSH directory at {target}.")
    distribution, user, wsl_exe = (
        request["distribution"],
        request["guest_user"],
        request["wsl_exe"],
    )
    if not all(
        re.fullmatch(r"[A-Za-z0-9_.-]+", value) for value in (distribution, user)
    ):
        raise ValueError("Unexpected WSL distro or user name.")
    import state

    # Concurrent launcher commands share the single Windows state root.
    state_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state_root / WINDOWS_SSH_LOCK).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return write_windows_ssh(state, state_root, target, distribution, user, wsl_exe)


def write_windows_ssh(state, state_root, target, distribution, user, wsl_exe):
    configs, pins = {}, {}
    for item in state.registered(state_root):
        config = item.path / "ssh_config"
        if not item.record or not config.is_file():
            continue
        text = config.read_text(encoding="utf-8")
        alias = text.split("\n", 1)[0].removeprefix("Host ").strip()
        if alias != state.ssh_alias(item) or not re.fullmatch(
            r"[A-Za-z0-9._-]+", alias
        ):
            continue
        host_alias = re.search(r"(?m)^    HostKeyAlias ([A-Za-z0-9._-]+)$", text)
        fingerprint = re.search(
            r" _ssh-host-key (SHA256:[A-Za-z0-9+/]{43}) %I %H %f %t %K$",
            text,
            re.MULTILINE,
        )
        key = state.ssh_pinned_key(item, fingerprint[1]) if fingerprint else None
        if host_alias is None or key is None:
            print(
                f"sandbox: no verified SSH host key for {item.name}; "
                f"run .\\sandbox.ps1 ssh-config {item.name} to refresh it.",
                file=sys.stderr,
            )
            continue
        pin = f"{host_alias[1]} {key}\n"
        pin_file = f"{hashlib.sha256(pin.encode('ascii')).hexdigest()}.known_hosts"
        pins[pin_file] = pin
        configs[f"{alias}.conf"] = windows_ssh_config(
            text, distribution, user, wsl_exe, pin_file
        )

    # Publish a new pin before any config references it, and retire stale pins
    # after their configs. Replacing a sandbox never pairs its config with the old key.
    files = pins | configs
    for name, text in files.items():
        path = target / name
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            # Windows OpenSSH may read the file at any time: never expose a partial config.
            temporary = target / f".{name}.{os.getpid()}.tmp"
            try:
                temporary.write_text(text, encoding="utf-8")
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
    entries = list(target.iterdir())
    managed = [path for path in entries if path.name.endswith(".conf")]
    managed.extend(
        path
        for path in entries
        if path.suffix == ".known_hosts" and SHA256_DIR.fullmatch(path.stem)
    )
    for path in managed:
        if path.name not in files:
            path.unlink(missing_ok=True)
    return configs


if __name__ == "__main__":
    try:
        main()
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"sandbox: {error}")
