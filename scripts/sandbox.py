#!/usr/bin/env python3
"""Create and use a local Linux development sandbox."""

import argparse
import datetime
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

if sys.version_info < (3, 11):  # noqa: UP036
    sys.exit(
        f"sandbox: Python 3.11 or later is required (found {sys.version.split()[0]})."
    )


import browser_bridge
import creation_menu
import creation_options
import forwarding
import gateway as gateway_ops
import host_login
import inventory
import keyring
import limits
import mcp_relay
import openshell_cli
import services as workers
import state
import upgrade as upgrade_ops
from gateway import BASE_IMAGE
from state import record_attempt

SEED_FILES_SCRIPT = (state.REPO / "scripts/seed_files.py").read_text(encoding="utf-8")
# Command groups for help and the read-only commands, shared with sandbox.ps1.
COMMANDS = json.loads(
    (state.REPO / "scripts/commands.json").read_text(encoding="utf-8")
)
WORKLOAD_PATH = "/sandbox/.local/bin:/sandbox/.cargo/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/sandbox/go/bin:/sandbox/.bun/bin:/sandbox/.dotnet/tools"

PODMAN_SOCKET = None  # Set by require_local_podman(); the gateway mounts it.
PODMAN_REMOTE = False  # Set by require_local_podman(): Podman runs in a machine.
MACHINE = "openshell-dev-sb"  # The dedicated Podman machine on macOS.
if sys.platform == "darwin":
    os.environ["CONTAINER_CONNECTION"] = MACHINE
    os.environ["CONTAINERS_MACHINE_PROVIDER"] = "libkrun"


def read_only(argv):
    """Select commands that never create or start a Podman machine, including disk cleanup."""
    if any(arg in ("-h", "--help") for arg in argv):
        return True
    # A sandbox name can itself be an operation, e.g. keyring --name status reset.
    words = iter(argv[1:])
    rest = []
    for word in words:
        if word == "--name":
            next(words, None)
        elif word != "--" and not word.startswith("--name="):
            rest.append(word)
    return any(
        argv[:1] == [rule["command"]]
        and all(word in rest for word in rule.get("all", []))
        and (not rule.get("empty") or not rest)
        and (not rule.get("any") or any(word in rest for word in rule["any"]))
        and ("operations" not in rule or (rest and rest[0] in rule["operations"]))
        for rule in COMMANDS["read_only"]
    )


def machine_memory_mib():
    """Half of physical memory, never below Podman's 2048 MiB default."""
    return max(2048, os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // 2**21)


def _inspect_machine(*, required=False):
    inspected = state.run(
        "podman",
        "machine",
        "inspect",
        MACHINE,
        capture=True,
        check=required,
        timeout=30,
    )
    if inspected.returncode != 0:
        return None
    try:
        machine = json.loads(inspected.stdout)[0]
    except (ValueError, IndexError, KeyError, TypeError):
        raise ValueError(
            f"Could not read podman machine inspect {MACHINE} output; check it, then retry."
        ) from None
    if not isinstance(machine, dict):
        raise ValueError(
            f"Could not read podman machine inspect {MACHINE} output; check it, then retry."
        )
    return machine


def require_machine_client():
    """Refuse a Podman client without the machine flags used below; let Podman itself judge unreadable output."""
    # Unlike `podman version`, `podman --version` never contacts the machine.
    output = state.run(
        "podman", "--version", capture=True, check=False, timeout=30
    ).stdout
    old = re.search(r"(?m)^podman\S* version v?([0-5]\.\S+)", output)
    if old:
        raise ValueError(
            f"Creating or starting the {MACHINE} Podman machine requires Podman 6 or later, "
            f"but Podman {old[1]} is installed. Update Podman, then retry."
        )


def require_machine(*, start):
    """Create and start the dedicated machine when start is set; otherwise only require it running."""
    machine = _inspect_machine()
    if start and (
        machine is None or machine.get("State") not in ("running", "starting")
    ):
        require_machine_client()
    if machine is None:
        if not start:
            raise ValueError(
                f"The {MACHINE} Podman machine does not exist yet. Run {state.launcher()} create first."
            )
        print(
            f"Creating the {MACHINE} Podman machine; the first run downloads its image.",
            flush=True,
        )
        state.run(
            "podman",
            "machine",
            "init",
            "--provider",
            "libkrun",
            "--rootful=false",
            "--update-connection=false",
            "--memory",
            str(machine_memory_mib()),
            MACHINE,
        )
        machine = _inspect_machine(required=True)
    if machine.get("Rootful") or machine.get("SSHConfig", {}).get("RemoteUsername") in (
        None,
        "",
        "root",
    ):
        raise ValueError(
            f"The {MACHINE} Podman machine must be rootless with a non-root user."
        )
    if machine.get("State") == "starting" and start:
        for _ in range(45):
            time.sleep(2)
            machine = _inspect_machine(required=True)
            if machine.get("State") != "starting":
                break
        if machine.get("State") != "running":
            raise ValueError(
                f"The {MACHINE} Podman machine did not finish starting. "
                f"Check podman machine inspect {MACHINE}, then retry."
            )
    if machine.get("State") == "running":
        return
    if not start:
        raise ValueError(
            f"The {MACHINE} Podman machine is stopped, so its sandboxes are stopped. "
            f"Run {state.launcher()} start to start them."
        )
    machines = json.loads(
        state.run(
            "podman", "machine", "list", "--format", "json", capture=True, timeout=30
        ).stdout
    )
    other = next(
        (
            entry["Name"]
            for entry in machines
            if (entry.get("Running") or entry.get("Starting"))
            and entry.get("Name") != MACHINE
        ),
        None,
    )
    if other:
        raise ValueError(
            f"Podman on macOS runs one machine at a time; {other} is running. "
            f"Stop it with podman machine stop {other}, then retry."
        )
    state.run(
        "podman", "machine", "start", "--no-info", "--update-connection=false", MACHINE
    )


def disk_usage(*, cleanup):
    windows = state.windows_launcher()
    macos = sys.platform == "darwin"
    if macos:
        require_machine(start=False)
    podman = ["podman"]
    rootless, remote, graph_root = (
        state.run(
            *podman,
            "info",
            "--format",
            "{{.Host.Security.Rootless}}\t{{.Host.ServiceIsRemote}}\t{{.Store.GraphRoot}}",
            capture=True,
            timeout=15,
        )
        .stdout.strip()
        .split("\t", 2)
    )
    if rootless != "true":
        raise ValueError("The sandbox requires rootless Podman.")
    if windows or macos:
        print(f"{'WSL distro' if windows else 'Podman machine'}: {MACHINE}", flush=True)
    else:
        print("Podman store (includes resources from other projects):", flush=True)
    print(
        "Podman's reclaimable estimate includes resources outside the scope of --cleanup.",
        flush=True,
    )

    def report():
        state.run(*podman, "system", "df", timeout=120)
        if remote == "false":
            total, used, free = shutil.disk_usage(graph_root)
        elif macos:
            output = state.run(
                "podman",
                "machine",
                "ssh",
                MACHINE,
                f"df -kP -- {shlex.quote(graph_root)}",
                capture=True,
                timeout=30,
            ).stdout
            blocks = output.splitlines()[-1].split()[1:4]
            total, used, free = (int(value) * 1024 for value in blocks)
        else:
            return
        print(
            f"Podman filesystem: {used / 2**30:.1f} GiB used, {free / 2**30:.1f} GiB available "
            f"({total / 2**30:.1f} GiB total)",
            flush=True,
        )

    report()
    if cleanup:
        filters = (
            [] if windows or macos else ["--filter", f"label={gateway_ops.BUILD_LABEL}"]
        )
        with state.reserve_host_services():
            scope = "this machine" if windows or macos else "sandbox-labeled builds"
            print(f"\nRemoving dangling images from {scope}...", flush=True)
            state.run(*podman, "image", "prune", "--force", *filters, timeout=300)
        print("\nAfter cleanup:", flush=True)
        report()


def require_local_podman(*, require_socket=True, start_machine=False):
    global PODMAN_SOCKET, PODMAN_REMOTE
    if not shutil.which("podman"):
        raise ValueError("Install podman before using the sandbox.")
    if sys.platform == "darwin":
        require_machine(start=start_machine)
    info = state.run(
        "podman",
        "info",
        "--format",
        "{{.Host.Security.Rootless}}\t{{.Host.ServiceIsRemote}}\t{{.Host.RemoteSocket.Path}}",
        capture=True,
        timeout=10,
    ).stdout.strip()
    rootless, remote, socket_path = (info.split("\t", 2) + ["", ""])[:3]
    if rootless.strip().lower() != "true":
        raise ValueError("The sandbox requires rootless Podman.")
    if not require_socket:
        return
    socket_path = socket_path.strip().removeprefix("unix://")
    PODMAN_REMOTE = remote.strip().lower() == "true"
    if PODMAN_REMOTE:
        # A Podman machine: the socket lives in the VM, where the gateway container mounts it.
        if not socket_path:
            raise ValueError("The Podman machine did not report its socket path.")
        PODMAN_SOCKET = socket_path
        return socket_path
    if not socket_path:
        raise ValueError(
            "Podman did not report a remote socket path. Enable it with: systemctl --user enable --now podman.socket"
        )
    sock = Path(socket_path)
    if not sock.is_socket() or not os.access(sock, os.R_OK):
        raise ValueError(
            f"Rootless Podman socket is missing or unreadable at {socket_path}. "
            "Enable it with: systemctl --user enable --now podman.socket"
        )
    PODMAN_SOCKET = socket_path
    return socket_path


def check_prerequisites():
    for command in ("podman", "ssh"):
        if not shutil.which(command):
            raise ValueError(f"Install {command} before creating a sandbox.")
    require_local_podman(start_machine=True)


def load_registration(sandbox):
    try:
        return sandbox.load()
    except (OSError, ValueError):
        print(
            f"{sandbox.name}  registration=incomplete (run {state.launcher()} status --details)"
        )
        return None


def stop_machine(root):
    """Stop the dedicated macOS Podman machine once no sandbox in it is running; never another machine."""
    if sys.platform != "darwin" or state.windows_launcher():
        raise ValueError("stop --machine is for macOS only.")
    machine = _inspect_machine()
    if not machine or machine.get("State") != "running":
        print(f"The {MACHINE} Podman machine is not running.")
        return
    require_local_podman(require_socket=False)
    running = []
    for sandbox in state.registered(root):
        if load_registration(sandbox) and inventory.observed_status(sandbox)[1] not in {
            "stopped",
            "missing",
        }:
            running.append(sandbox.name)
    if running:
        raise ValueError(f"Stop the running sandboxes first: {', '.join(running)}.")
    for label in ("openshell-dev-sb.project", "openshell.ai/isolation-role=sandbox"):
        if state.run(
            "podman", "ps", "-q", "--filter", f"label={label}", capture=True
        ).stdout.strip():
            raise ValueError(
                "Stop all managed containers in the machine first, including those in other state directories."
            )
    state.run("podman", "machine", "stop", MACHINE)


def refresh_browser_hook(sandbox):
    # BROWSER always points at the hook, which explains how to enable handoff when it is off.
    source = (state.REPO / "scripts/browser_hook.py").read_text(encoding="utf-8")
    hook_hash = hashlib.sha256(source.encode()).hexdigest()[:12]
    if sandbox.record.get("browser_hook_installed") != hook_hash:
        program = f"__name__ = 'browser_hook'\nexec(compile({source!r}, 'browser_hook', 'exec'))\ninstall({source.encode()!r})"
        result = sandbox.cli(
            "sandbox",
            "exec",
            "-n",
            sandbox.id,
            "--timeout",
            "30",
            "--no-tty",
            "--no-login-shell",
            "--",
            "python3",
            "-c",
            program,
            capture=True,
            timeout=45,
            check=False,
        )
        if result.returncode == 0:
            sandbox.save(browser_hook_installed=hook_hash)
        elif not sandbox.record["creation_plan"].get("custom_image"):
            result.check_returncode()


def finish_creation_installs(sandbox, plan):
    prefix = ()
    if plan.get("custom_image"):
        # Derived stock images still carry the installers; other custom images need not provide them.
        prefix = ("/bin/sh", "-ec", 'if [ -x "$1" ]; then exec "$1"; fi', "sh")
    else:
        print(f"Provisioning .NET in {sandbox.name}.", flush=True)
    sandbox.cli(
        "sandbox",
        "exec",
        "-n",
        sandbox.id,
        "--timeout",
        "120",
        "--no-tty",
        "--no-login-shell",
        "--",
        *prefix,
        "/usr/local/libexec/openshell-dev-sb/install-dotnet",
        timeout=135,
    )
    print(f"Installing uv in {sandbox.name}.", flush=True)
    sandbox.cli(
        "sandbox",
        "exec",
        "-n",
        sandbox.id,
        "--timeout",
        "60",
        "--no-tty",
        "--no-login-shell",
        "--",
        *prefix,
        "/usr/local/libexec/openshell-dev-sb/install-uv",
        timeout=75,
    )
    # Upstream installers add themselves to PATH only through startup files that already exist.
    sandbox.cli(
        "sandbox",
        "exec",
        "-n",
        sandbox.id,
        "--timeout",
        "30",
        "--no-tty",
        "--no-login-shell",
        "--",
        "/bin/sh",
        "-ec",
        "for name in .bashrc .profile; do "
        'if [ -f "/etc/skel/$name" ] && [ ! -e "$HOME/$name" ] && [ ! -L "$HOME/$name" ]; then '
        'cp "/etc/skel/$name" "$HOME/$name"; fi; done',
        timeout=45,
    )
    refresh_browser_hook(sandbox)
    for step in plan["options"]:
        if "install" in step:
            spec = step["install"]
            print(f"Installing {step['id']} in {sandbox.name}.", flush=True)
            timeout = spec["timeout"]
            sandbox.cli(
                "sandbox",
                "exec",
                "-n",
                sandbox.id,
                "--timeout",
                str(timeout),
                "--no-tty",
                "--no-login-shell",
                "--",
                "/bin/sh",
                "-eu",
                "-c",
                spec["command"],
                timeout=timeout + 15,
            )
        if "seed_files" in step:
            print(f"Seeding {step['id']} defaults in {sandbox.name}.", flush=True)
            timeout = 30
            sandbox.cli(
                "sandbox",
                "exec",
                "-n",
                sandbox.id,
                "--timeout",
                str(timeout),
                "--no-tty",
                "--no-login-shell",
                "--",
                "python3",
                "-c",
                SEED_FILES_SCRIPT,
                json.dumps(step["seed_files"]),
                timeout=timeout + 15,
            )


def create(args, root):
    """Create a new running sandbox, optionally populating it from an archive first."""
    scripted = bool(args.options) or args.no_defaults
    if not scripted and not creation_menu.interactive():
        raise ValueError(
            "The creation checklist requires an interactive terminal. "
            "Use --options to create without it."
        )
    try:
        name = args.name
        if name is None:
            default = state.default_new_name(root)
            name = (
                default
                if scripted
                else input(f"Sandbox name [{default}]: ").strip() or default
            )
        state.validate_name(name)
        if state.find(root, name):
            raise ValueError(
                f"Sandbox {name!r} is already registered. Choose another name."
            )
        sandbox = state.Sandbox(root, secrets.token_hex(8), name)
        restore_key = None
        if args.action == "restore":
            # Same-host restores reuse the original sandbox's retained unlock key.
            restore_key = keyring.find_key(
                root, keyring.archive_identity(args.archive), sandbox.path
            )
        model = creation_menu.selection_model(
            args, creation_options.discover(args.option_dir), args.image
        )
        check_prerequisites()
        if args.image:
            inventory.image_id(args.image)
        choices = creation_menu.review_selection(
            sandbox, model, BASE_IMAGE, "Create", scripted
        )
        resources = None if choices is None else limits.choose(args, {})
    except EOFError:
        choices = None
    if choices is None:
        print("Creation cancelled.")
        return

    forwards = forwarding.normalize_forward_specs(args.forward)
    with staging(root, sandbox):
        workload = provision(
            sandbox,
            choices,
            args.image,
            forwards,
            browser=browser_bridge.handoff_supported(),
            restore_key=restore_key,
            resources=resources,
        )
        if args.action == "restore":
            stop(sandbox)
            print(f"Restoring {args.archive} into {name}.", flush=True)
            workspace_archive(sandbox, "restore", Path(args.archive))
            workload = start_workload(sandbox)
        complete_setup(root, sandbox, workload, choices)
    host_login.connect(sandbox)
    print(f"\n{name} is running. Open its shell with {state.launcher()} shell {name}.")
    resume_services(sandbox)


def discard_attempt(target):
    if target.manifest.is_file():
        with state.locked_state(target.path):
            target.load()
            print(
                f"Discarding unpublished attempt {target.id} for {target.name}.",
                file=sys.stderr,
            )
            inventory.remove(target, True, stop=stop)
    elif target.path.exists():
        # No resources are acquired until the first manifest is durable.
        (target.path / ".sandbox-command.lock").unlink(missing_ok=True)
        target.path.rmdir()


def restart_original(root, original, target_id):
    state.require_regular_state_path(original.path)
    with state.locked_state(original.path):
        state.check_owner(state.read_registry(root), original)
        try:
            start(original.load())
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            message = (
                f"Could not restart {original.name}: {error}. "
                f"Retry {state.launcher()} start {original.name}."
            )
            if target_id is None or original.id == target_id:
                raise ValueError(message) from error
            print(f"sandbox: {message}", file=sys.stderr)
            return
    resume_services(original)


def recover_attempt(root, *, allow_restart=True, target_id=None, required=True):
    """Reclaim only the unpublished ID. The registry switch may already have succeeded.

    A failed cleanup raises only when required, for commands that create a sandbox. Other commands
    warn and continue, without repeating a cleanup that already failed."""
    registry = state.read_registry(root)
    attempt = registry.get("attempt")
    if not attempt:
        return
    target = state.Sandbox(root, attempt["id"], state.validate_name(attempt["name"]))
    state.require_regular_state_path(target.path)
    if target.id in registry["names"].values():
        state.check_owner(registry, target)
        with state.locked_state(target.path):
            target.load()
            if previous := attempt.get("previous"):
                if registry["upgrades"].get(target.id) != previous:
                    raise ValueError(
                        f"Cannot verify previous sandbox for {target.name}."
                    )
                old = state.Sandbox(root, previous)
                state.require_regular_state_path(old.path)
                (old.path / "ssh_config").unlink(missing_ok=True)
            record_attempt(root)
        print(
            f"{target.name} was published before the previous command exited. "
            f"Run {state.launcher()} start {target.name} if its host services need refreshing.",
            file=sys.stderr,
        )
        return
    failure = (
        "an earlier cleanup failed"
        if attempt.get("cleanup_failed") and not required
        else None
    )
    if failure is None:
        try:
            discard_attempt(target)
            record_attempt(root)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            failure = error
            with suppress(OSError):  # A full disk must not block the original.
                state.defer_attempt(root)
    if failure and not required:
        print(
            f"sandbox: Could not remove unfinished sandbox {target.id}: {failure}. "
            "The next create, restore or upgrade retries it.",
            file=sys.stderr,
        )
    if attempt.get("restart") and (allow_restart or attempt["previous"] != target_id):
        restart_original(
            root, state.Sandbox(root, attempt["previous"], target.name), target_id
        )
    if isinstance(failure, BaseException) and required:
        raise failure


@contextmanager
def staging(root, sandbox):
    """One private ID until publish. Leave evidence for the next writer on abrupt exit."""
    with state.reserve_host_services():
        recover_attempt(root)
        state.require_regular_state_path(sandbox.path)
        tag = inventory.workload_image_ref(sandbox)
        if tag in inventory.workload_image_tags(tag):
            raise ValueError(
                f"Image tag {tag} already exists. Retry with a fresh sandbox ID."
            )
        sandbox.path.mkdir(mode=0o700, parents=True)
        record_attempt(root, sandbox)
        try:
            with state.locked_state(sandbox.path):
                yield
        except BaseException:
            try:
                registry = state.read_registry(root)
                if sandbox.id in registry["names"].values():
                    selected = (
                        " and is the default"
                        if registry["default"] == sandbox.id
                        else ""
                    )
                    print(
                        f"{sandbox.name} was published{selected}, but host setup failed. "
                        f"Fix the reported error, then run {state.launcher()} start {sandbox.name} to retry.",
                        file=sys.stderr,
                    )
                    if sandbox.id in registry["upgrades"]:
                        print(
                            f"The upgrade is pending. The original workspace is retained as "
                            f"{sandbox.name}{state.PREVIOUS}; use {state.launcher()} upgrade revert --name {sandbox.name} "
                            f"to return to it, or finalize the upgrade after trying the replacement.",
                            file=sys.stderr,
                        )
                else:
                    recover_attempt(root)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(
                    f"Cleanup pending for {sandbox.path}: {error}. Retry after correcting the problem.",
                    file=sys.stderr,
                )
            raise


def complete_setup(root, sandbox, workload, plan, previous=None):
    start_keyring(sandbox, workload, required=True)
    finish_creation_installs(sandbox, plan)
    workload = sandbox.wait_for_phase("Ready")
    state.ssh_config(
        sandbox, workload
    )  # Validate the authenticated fingerprint before committing.
    if state.windows_launcher():
        state.ensure_ssh_pin(sandbox, workload)
    state.publish(root, sandbox, previous)
    if previous:
        (previous.path / "ssh_config").unlink(missing_ok=True)
    record_attempt(root)
    refresh_host(sandbox, workload)


def provision(
    sandbox,
    plan,
    custom_image,
    forwards,
    *,
    browser,
    previous=None,
    restore_key=None,
    rebuild=None,
    resources=None,
):
    """Prepare a fresh workload without writing into its workspace or exposing an alias."""
    root = sandbox.root
    image = custom_image or BASE_IMAGE
    sandbox.save(
        creation_requested=False,
        creation_plan=creation_options.snapshot(plan),
        forward_ports=forwards,
        serving=upgrade_ops.retained_servers(previous, plan) if previous else [],
        ssh_autostart=previous.ssh_autostart if previous else True,
        **inventory.allocate_services(),
    )
    if browser:
        (sandbox.path / browser_bridge.ENABLED).touch()
    openshell_cli.install(root, sandbox.path / "openshell")
    if not custom_image:
        # build refreshes Ubuntu packages without cached layers; prepare reuses a current image.
        gateway_ops.prepare_image(
            rebuild=previous is not None if rebuild is None else rebuild
        )
    # OpenShell supplies its own process environment for exec and SSH.
    environment = {"PATH": WORKLOAD_PATH}
    if not custom_image:
        environment.update(
            DO_NOT_TRACK="1", GH_NO_UPDATE_NOTIFIER="1", GH_TELEMETRY="false"
        )
    if keyring.enabled(sandbox):
        environment["DBUS_SESSION_BUS_ADDRESS"] = keyring.KEYRING_BUS
    environment["BROWSER"] = browser_bridge.HOOK_PATH
    selected_image = inventory.image_id(image)
    pinned_image = inventory.workload_image_ref(sandbox)
    state.run("podman", "image", "tag", selected_image, pinned_image, timeout=12)
    for option in plan["options"]:
        if "image_layer" in option:
            layer = option["image_layer"]
            state.run(
                "podman",
                "build",
                "--label",
                gateway_ops.BUILD_LABEL,
                "--build-arg",
                f"WORKLOAD_IMAGE={pinned_image}",
                "--tag",
                pinned_image,
                layer["context"],
            )
            selected_image = inventory.image_id(pinned_image)
        environment.update(option.get("env", {}))
    options = []
    for key, value in environment.items():
        options.extend(("--env", f"{key}={value}"))
    if resources:
        options.extend(
            (
                "--cpu",
                str(resources["cpus"]),
                "--memory",
                f"{resources['memory_gib']}Gi",
            )
        )
        sandbox.save(resources=resources)
    sandbox.save(image_id=selected_image, image_ref=pinned_image)
    with state.staged_policy(sandbox, plan["policy"]) as policy_path:
        sandbox.gateway.create(PODMAN_SOCKET)
        if previous:
            keyring.copy_keys(previous.path, sandbox.path)
        if (
            keyring.enabled(sandbox)
            and (not previous or not keyring.enabled(previous))
            and not (sandbox.path / keyring.KEYRING_KEY).exists()
        ):
            keyring.write_key(sandbox.path / keyring.KEYRING_KEY, restore_key)
        sandbox.save(creation_requested=True)
        try:
            sandbox.cli(
                "sandbox",
                "create",
                "--name",
                sandbox.id,
                "--detach",
                "--timeout",
                "120",
                "--no-create-retry",
                "--no-auto-providers",
                "--approval-mode",
                "manual",
                "--policy",
                policy_path,
                "--from",
                selected_image,
                *options,
                "--",
                "/bin/sleep",
                "infinity",
                timeout=150,
            )
        except subprocess.CalledProcessError:
            explain_missing_landlock(sandbox)
            raise
    workload = sandbox.wait_for_phase("Ready")
    del sandbox.record["creation_requested"]
    sandbox.save(workload_id=workload["id"], stopped=False)
    return workload


def explain_missing_landlock(sandbox):
    """Explain a workload that exited because the kernel running the containers lacks Landlock.

    OpenShell reports only "Container exited" to the CLI; its reason is in the workload log,
    which is discarded with the unpublished attempt.
    """
    try:
        containers = state.run(
            "podman",
            "ps",
            "-aq",
            "--filter",
            "label=openshell.ai/isolation-role=sandbox",
            "--filter",
            f"label=openshell.ai/sandbox-name={sandbox.id}",
            capture=True,
            timeout=8,
        ).stdout.split()
        logs = [
            state.run(
                "podman", "logs", container, capture=True, check=False, timeout=15
            )
            for container in containers
        ]
    except (OSError, ValueError, subprocess.SubprocessError):
        return
    output = "\n".join(log.stdout + log.stderr for log in logs)
    report = output[output.rfind("Error:") :] if "Error:" in output else ""
    if "Landlock" not in report:
        return
    # Flatten OpenShell's last error report, "Error: × CONTEXT ╰─▶ CAUSE", into "CONTEXT: CAUSE".
    words = [word for word in report.split() if word not in {"Error:", "×", "│"}]
    reason = " ".join(words).replace(" ╰─▶", ":")
    if PODMAN_REMOTE:
        machine = os.environ.get("CONTAINER_CONNECTION") or "Podman"
        where, fix = (
            f"the {machine} machine",
            (
                f"Update Podman and the {machine} machine kernel first. "
                "Removing and recreating the machine permanently deletes all workspaces in it unless backed up first."
            ),
        )
    elif state.windows_launcher():
        where, fix = (
            "the WSL 2 kernel",
            "Run wsl --update and then wsl --shutdown from PowerShell, then retry.",
        )
    else:
        where, fix = (
            "this Linux kernel",
            "Use Linux 6.2 or later with landlock in its lsm= boot parameter, then reboot.",
        )
    raise ValueError(
        f"{sandbox.name} could not start because Landlock is unavailable in {where}, and sandboxes "
        f"require it. OpenShell reported: {reason}. {fix}"
    )


# A gateway restarted after a host reboot reports the workload as Provisioning until its
# supervisor reconnects, which takes about a minute.
RECONNECT_TIMEOUT = 180


def reconnecting(sandbox, phase):
    if phase == "Provisioning":
        print(
            f"Waiting for {sandbox.name} to reconnect to its gateway. After a reboot this takes about a minute.",
            flush=True,
        )


def restart_workload(sandbox, metadata):
    """Start a stopped or ended workload. A gateway that just started may already be recovering an ended one."""
    failure = ValueError(
        f"OpenShell reports {sandbox.name} as {metadata['phase']} and could not start it. "
        f"Run {state.launcher()} stop {sandbox.name}, then {state.launcher()} start {sandbox.name}."
    )
    provisioning = metadata.get("provisioning") or {}
    timed_out = bool(provisioning.get("timeout_time"))
    if timed_out and not provisioning.get("cleanup_completed_time"):
        raise ValueError(
            f"OpenShell is still cleaning up after {sandbox.name} took too long to start. "
            f"Retry {state.launcher()} start {sandbox.name} in a minute."
        )
    containers = inventory.workload_containers(sandbox)
    ended = metadata["phase"] in state.ENDED_PHASES
    if ended and any(item["State"]["Running"] for item in containers):
        # Starting would end these processes, which may still be useful, so leave that to the user.
        try:
            sandbox.wait_for_phase("Provisioning", "Ready", timeout=state.ENDED_GRACE)
        except ValueError:
            raise failure from None
        return
    # OpenShell recreates only the containers that it removed after a provisioning timeout. Without
    # others, a start would leave the sandbox in a phase that accepts neither start nor stop.
    if not timed_out and not inventory.has_workload(containers):
        raise ValueError(inventory.missing_workload(sandbox))
    sandbox.save(stopped=False)
    try:
        if metadata["phase"] == "Error" and not timed_out:
            # OpenShell starts a sandbox after some errors only once it is stopped.
            sandbox.cli("sandbox", "stop", "--", sandbox.id, timeout=55)
        sandbox.cli("sandbox", "start", "--", sandbox.id, timeout=55)
    except subprocess.CalledProcessError:
        if not ended:
            raise
        if sandbox.metadata()["phase"] not in {"Provisioning", "Ready"}:
            raise failure from None


def start_workload(sandbox):
    if sandbox.is_retained:
        alternatives = [
            box.name
            for box in state.registered(sandbox.root)
            if box.record and box.workload_id and not box.record.get("removal_phase")
        ]
        hint = (
            f"Available sandboxes: {', '.join(alternatives)}. Change the default with {state.launcher()} use NAME."
            if alternatives
            else f"Run {state.launcher()} create to make a new sandbox."
        )
        raise ValueError(
            f"{sandbox.name} was removed. Its workspace is retained for backup. {hint}"
        )
    if sandbox.removal_in_progress:
        raise ValueError(inventory.removal_retry(sandbox))
    if not sandbox.workload_id:
        raise ValueError(f"Missing workload identity for {sandbox.name}.")
    restarted = sandbox.gateway.start()
    metadata = sandbox.metadata()
    phase = metadata["phase"]
    deadline = time.monotonic() + RECONNECT_TIMEOUT
    # A restarted gateway can briefly serve the pre-reboot Ready record before
    # its supervisor reconnects. Confirm that record before restoring services.
    while restarted and phase == "Ready":
        try:
            sandbox.cli(
                "sandbox",
                "exec",
                "-n",
                sandbox.id,
                "--timeout",
                "5",
                "--no-tty",
                "--no-login-shell",
                "--",
                "/bin/true",
                capture=True,
                timeout=10,
            )
            break
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.5)
            metadata = sandbox.metadata()
            phase = metadata["phase"]
    if phase == "Stopped" or phase in state.ENDED_PHASES:
        restart_workload(sandbox, metadata)
    reconnecting(sandbox, phase)
    workload = sandbox.wait_for_phase("Ready", timeout=deadline - time.monotonic())
    sandbox.save(stopped=False)
    return workload


def start_keyring(sandbox, workload, *, required=False):
    status = keyring.start(sandbox, workload)
    if status == "locked":
        print(
            f"The keyring cannot be unlocked (for example, restored without its key). To replace it with an "
            f"empty store, run {state.launcher()} keyring reset --name {sandbox.name} --confirm",
            file=sys.stderr,
        )
    elif required and status in {"unavailable", "inactive"}:
        raise ValueError(f"Keyring setup failed for {sandbox.name}.")


def refresh_host(sandbox, workload):
    state.prepare_ssh_config(sandbox, workload)
    forwarding.start_declared_forwards(sandbox)
    resume_servers(sandbox)


def resume(sandbox):
    """Start a sandbox that is not running, for commands that work inside it. Hold its state lock."""
    if not sandbox.record.get("starting") and inventory.observed_status(sandbox) == (
        "running",
        "running",
    ):
        return False
    print(f"Starting {sandbox.name}.", flush=True)
    start(sandbox)
    return True


def start(sandbox):
    host_login.stop(sandbox)  # The one that follows retries failed services at once.
    # Left set when this process is killed, so the next command finishes the start. The gateway
    # restarts the workload by itself, so a running sandbox may still lack forwards and servers.
    sandbox.save(starting=True)
    try:
        workload = start_workload(sandbox)
        start_keyring(sandbox, workload)
        refresh_browser_hook(sandbox)
        refresh_host(sandbox, workload)
    except Exception:  # Reported to the user, so do not repeat it on every command.
        del sandbox.record["starting"]
        sandbox.save()
        raise
    del sandbox.record["starting"]
    sandbox.save()
    print(f"{sandbox.name} is running.")


def wait_for_exit(sandbox, timeout=10):
    """Podman can report a container as stopping for a moment after OpenShell stopped it."""
    until = time.monotonic() + timeout
    while True:
        try:
            return inventory.require_stopped_resources(
                sandbox, inventory.workload_containers(sandbox)
            )
        except ValueError:
            if time.monotonic() >= until:
                raise
        time.sleep(0.5)


def stop(sandbox):
    if sandbox.removal_in_progress:
        raise ValueError(inventory.removal_retry(sandbox))
    workers.stop_all(sandbox)
    if sandbox.is_retained:
        print(f"{sandbox.name} is removed; its workspace is retained.")
        return
    forwarding.stop_forwards(sandbox)
    gateway, workload = inventory.observed_status(sandbox)
    if workload != "stopped" or not sandbox.record.get("stopped"):
        if gateway != "running":
            sandbox.gateway.start()
        # A restarted gateway can answer requests before it has reconciled the
        # existing workload. OpenShell refuses stop while it is Provisioning.
        deadline = time.monotonic() + RECONNECT_TIMEOUT
        phase = sandbox.metadata()["phase"]
        reconnecting(sandbox, phase)
        while phase == "Provisioning" and time.monotonic() < deadline:
            time.sleep(0.5)
            phase = sandbox.metadata()["phase"]
        if phase == "Provisioning":
            raise ValueError(
                f"{sandbox.name} is still provisioning. Retry stop after the gateway reconciles it."
            )
        containers = inventory.workload_containers(sandbox)
        confirmed = inventory.has_workload(containers) or phase in {
            "Stopped",
            "Completed",
        }
        if not confirmed:
            # Without the workload OpenShell stops only the supervisor and reports an error, which must not block removal.
            if containers:
                sandbox.cli(
                    "sandbox", "stop", "--", sandbox.id, timeout=55, check=False
                )
        else:
            if phase != "Stopped":
                try:
                    sandbox.cli("sandbox", "stop", "--", sandbox.id, timeout=55)
                except subprocess.CalledProcessError:
                    # Once a process has run out of memory, OpenShell can report the exit as an error
                    # while its stop completes, which aborts that stop.
                    if (
                        phase in state.ENDED_PHASES
                        or sandbox.metadata()["phase"] not in state.ENDED_PHASES
                    ):
                        raise
                    print(
                        f"{sandbox.name} ended while it was stopping. Stopping it again."
                    )
                    sandbox.cli("sandbox", "stop", "--", sandbox.id, timeout=55)
            # A successful stop can keep the result of a main process that had already ended.
            sandbox.wait_for_phase("Stopped", *state.ENDED_PHASES)
        wait_for_exit(sandbox)
        sandbox.save(stopped=confirmed)
    sandbox.gateway.stop()
    print(f"{sandbox.name} is stopped.")


def policy_command(sandbox, args):
    if args.operation == "lint":
        sandbox.cli("policy", "lint", args.file.resolve(strict=True))
        return
    sandbox.metadata()
    if args.operation == "get":
        policy = state.get_policy(sandbox, full=not args.base)
        print(json.dumps(policy, indent=2, sort_keys=True))
    elif args.operation == "list":
        sandbox.cli(
            "policy", "list", "--page-size", str(args.page_size), "--", sandbox.id
        )
    else:
        if args.operation == "set":
            sandbox.cli(
                "policy",
                "set",
                "--policy",
                args.file.resolve(strict=True),
                "--wait",
                "--",
                sandbox.id,
            )
        else:
            sandbox.cli(
                "policy",
                "update",
                "--remove-rule",
                args.remove_rule,
                "--wait",
                "--",
                sandbox.id,
            )
        host_login.policy_changed(sandbox)
        print(
            f"Note: this change applies only to {sandbox.name}'s gateway, and {state.launcher()} upgrade --name {sandbox.name} resets it. "
            f"To keep it, add it to a module and run {state.launcher()} upgrade policy --name {sandbox.name} (see policy/README.md)."
        )


SERVE_SCRIPT = r"""set -eu
action=$1 id=$2
shift 2
dir="$HOME/.local/state/dev-sb/serve" pidfile="$HOME/.local/state/dev-sb/serve/$id.pid" log="$HOME/.local/state/dev-sb/serve/$id.log"
ready='[a-z0-9]+://[^ ]*pair|listening on'
# The pidfile stores "PID STARTTIME"; comparing /proc start time rejects a reused PID.
starttime() { sed 's/.*) //' "/proc/$1/stat" 2>/dev/null | cut -d' ' -f20; }
running() { [ -s "$pidfile" ] && read -r pid start <"$pidfile" && [ -n "$start" ] && [ "$(starttime "$pid")" = "$start" ]; }
case $action in
start|start-pairing)
    if [ "$action" = start-pairing ]; then ready='[a-z0-9]+://[^ ]*pair'; fi
    if running; then
        echo "$id is already running (pid $pid)."
    else
        mkdir -p "$dir"
        cd /sandbox
        setsid "$@" </dev/null >"$log" 2>&1 &
        echo "$! $(starttime $!)" >"$pidfile"
        echo "Started $id (pid $!). Log: $log"
        # Wait up to 20 seconds for the server to print its pairing details or listening address.
        i=0
        while [ $i -lt 20 ] && running && ! grep -Eqi "$ready" "$log"; do sleep 1; i=$((i + 1)); done
        running || { cat "$log" >&2; echo "$id exited during startup." >&2; exit 1; }
    fi
    grep -Ei "$ready" "$log" || tail -n 20 "$log" ;;
stop)
    if running; then
        kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid"
        i=0
        while [ $i -lt 10 ] && kill -0 "$pid" 2>/dev/null; do sleep 1; i=$((i + 1)); done
        kill -KILL -- "-$pid" 2>/dev/null || true
        echo "Stopped $id."
    else
        echo "$id is not running."
    fi
    rm -f "$pidfile" ;;
status) if running; then echo "running (pid $pid)"; else echo stopped; fi ;;
logs) cat "$log" 2>/dev/null || echo "No log for $id yet." ;;
esac
"""


def servable(sandbox):
    return {
        option["id"]: option["serve"]
        for option in (sandbox.record.get("creation_plan") or {}).get("options", [])
        if "serve" in option
    }


def serve_remote(sandbox, action, program, *argv, capture=False):
    return sandbox.cli(
        "sandbox",
        "exec",
        "-n",
        sandbox.id,
        "--timeout",
        "60",
        "--no-tty",
        "--no-login-shell",
        "--",
        "/bin/sh",
        "-c",
        SERVE_SCRIPT,
        "sh",
        action,
        program,
        *argv,
        capture=capture,
    )


def start_server(sandbox, program, serve):
    preferred = next(
        (
            local
            for local, remote in forwarding.declared_forward_specs(sandbox)
            if remote == serve["port"]
        ),
        serve["port"],
    )
    entry = forwarding.start_forward(
        sandbox, serve["port"], preferred_local=preferred, source="declared"
    )
    argv = [
        arg.replace("{local_port}", str(entry["local_port"]))
        for arg in serve["command"]
    ]
    action = "start-pairing" if serve.get("wait_for_pairing") else "start"
    serve_remote(sandbox, action, program, *argv)
    return entry


def resume_servers(sandbox):
    """Restart the servers the user left running; `serve --stop` forgets one."""
    servers = servable(sandbox)
    for program in sandbox.record.get("serving", []):
        if program not in servers:
            continue
        try:
            start_server(sandbox, program, servers[program])
        except (OSError, ValueError, subprocess.SubprocessError):
            print(
                f"Could not resume {program}. Retry with "
                f"{state.launcher()} serve --name {sandbox.name} {program}.",
                file=sys.stderr,
            )


def require_running(sandbox):
    if sandbox.removal_in_progress:
        raise ValueError(inventory.removal_retry(sandbox))
    if sandbox.is_retained:
        raise ValueError(f"{sandbox.name} is removed. Only its workspace is retained.")
    if sandbox.stop_confirmed or inventory.observed_status(sandbox)[1] == "stopped":
        raise ValueError(
            f"{sandbox.name} is stopped. Run {state.launcher()} start {sandbox.name} first."
        )


def serve_command(sandbox, args):
    if not args.program and (args.stop or args.restart or args.logs):
        raise ValueError(
            f"Specify a program name, e.g. {state.launcher()} serve PROGRAM --stop."
        )
    servers = servable(sandbox)
    if not args.program:
        if not servers:
            print(f"{sandbox.name} has no servable programs.")
        running = inventory.observed_status(sandbox)[1] == "running"
        for program, serve in servers.items():
            status = (
                serve_remote(sandbox, "status", program, capture=True).stdout.strip()
                if running
                else "stopped"
            )
            print(f"{program}  port={serve['port']}  {status}")
        return
    if args.program not in servers:
        known = ", ".join(servers) or "none"
        raise ValueError(
            f"{sandbox.name} has no servable program {args.program!r} (available: {known})."
        )
    serving = sandbox.record.get("serving", [])
    if args.stop:
        sandbox.save(
            serving=[program for program in serving if program != args.program]
        )
        if inventory.observed_status(sandbox)[1] == "running":
            serve_remote(sandbox, "stop", args.program)
        else:
            print(f"{args.program} is not running.")
        return
    if args.logs:
        require_running(sandbox)
        serve_remote(sandbox, "logs", args.program)
        return
    if args.restart:
        serve_remote(sandbox, "stop", args.program)
    entry = start_server(sandbox, args.program, servers[args.program])
    if args.program not in serving:
        sandbox.save(serving=[*serving, args.program])
    print(
        f"{args.program} is reachable at http://127.0.0.1:{entry['local_port']} on the host "
        f"and http://127.0.0.1:{servers[args.program]['port']} inside {sandbox.name}. "
        f"It restarts with {sandbox.name} until you run {state.launcher()} serve --name {sandbox.name} --stop {args.program}."
    )


def clear_backup(sandbox):
    sandbox.record.pop("backup", None)
    sandbox.save()


def recover_backups(root, *, start_machine=False, targets=None, allow_restart=True):
    for box in state.registered(root) if targets is None else targets:
        if not (box.record or {}).get("backup"):
            continue
        require_local_podman(start_machine=start_machine)
        with state.locked_state(box.path):
            state.check_owner(state.read_registry(root), box)
            pending = box.load().record.get("backup")
            if not pending:  # An active backup completed while we waited.
                continue
            path = Path(pending["path"])
            try:
                info = path.lstat()
            except FileNotFoundError:
                pass
            else:
                if (
                    path.name.startswith(".sandbox-backup-")
                    and [info.st_dev, info.st_ino] == pending["identity"]
                ):
                    path.unlink()
                else:
                    print(
                        f"Leaving unverified backup file untouched: {path}",
                        file=sys.stderr,
                    )
            if allow_restart and pending["restart"]:
                start(box)
            clear_backup(box)
        if allow_restart and pending["restart"]:
            resume_services(box)


def archive_command(sandbox, args, after=None):
    """Link the verified archive into place only after restoring the source's running state."""
    if sandbox.removal_in_progress:
        raise ValueError(inventory.removal_retry(sandbox))
    path = Path(args.archive)
    if os.path.lexists(path):
        raise ValueError(f"Archive already exists: {path}")
    with (
        ExitStack() as cleanup,
        tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=".sandbox-backup-"
        ) as stream,
    ):
        workload_state = inventory.observed_status(sandbox)[1]
        failed = workload_state in {"error", "completed"}
        if not failed and workload_state not in {"running", "stopped", "unknown"}:
            raise ValueError(
                f"{sandbox.name} is {workload_state}. Run {state.launcher()} start {sandbox.name}, then retry."
            )
        running = workload_state == "running"
        info = os.fstat(stream.fileno())
        sandbox.save(
            backup={
                "path": str(Path(stream.name).absolute()),
                "identity": [info.st_dev, info.st_ino],
                "restart": running,
            }
        )
        cleanup.callback(clear_backup, sandbox)
        try:
            if running:
                print(f"Stopping {sandbox.name} for backup.")
            if failed:
                print(
                    f"{sandbox.name} had already ended ({workload_state}), so it stays stopped after the backup."
                )
            if workload_state != "unknown":
                stop(sandbox)
            # Otherwise the containers exited without a recorded stop, as after a reboot. The transfer
            # verifies that they are stopped, so a gateway that cannot start does not block the backup.
            workspace_archive(sandbox, "backup", stream)
            stream.flush()
            os.fsync(stream.fileno())
        finally:
            if running:
                try:
                    start(sandbox)
                    if after is not None:
                        after.callback(resume_services, sandbox)
                except BaseException:
                    print(
                        f"Backup not published. Restart of {sandbox.name} failed. "
                        f"Retry with {state.launcher()} start {sandbox.name}.",
                        file=sys.stderr,
                    )
                    raise
        os.link(stream.name, path)
    print(f"Backed up {sandbox.name} to {path}.")
    return running


def backup_runner(sandbox, image):
    """Read the workspace with its own image, or with the current base if Podman pruned that image."""
    import workspace_archive as transfer

    try:
        return image, transfer.runner(image)
    except subprocess.CalledProcessError:
        custom = (sandbox.record.get("creation_plan") or {}).get("custom_image")
        if (
            custom
            or state.run(
                "podman", "image", "exists", image, check=False, timeout=8
            ).returncode
            != 1
        ):
            raise
    # Stock images and the modules built on them share one sandbox user.
    print(
        f"The image of {sandbox.name} is missing. Reading its workspace with the current base image.",
        flush=True,
    )
    gateway_ops.prepare_image()
    image = inventory.image_id(BASE_IMAGE)
    return image, transfer.runner(image)


def workspace_archive(sandbox, action, archive):
    import workspace_archive as transfer

    image = sandbox.record.get("image_id")
    if action == "backup":
        image, command = backup_runner(sandbox, image)
        transfer.backup(command, image, inventory.idle_workspace(sandbox), archive)
    elif action == "restore":
        command = transfer.runner(image)
        with archive.open("rb", buffering=0) as stream:
            transfer.verify_stream(stream)
            transfer.write(
                command, image, inventory.idle_workspace(sandbox), stream=stream
            )
    else:
        raise ValueError(f"Invalid archive operation: {action}")
    inventory.idle_workspace(sandbox)


def default_archive(name, host_path=Path, now=None):
    """NAME-YYYYMMDD-HHMM.tar.gz in the caller's current directory."""
    stamp = (now or datetime.datetime.now()).strftime("%Y%m%d-%H%M")
    return Path(host_path(f"{name}-{stamp}.tar.gz")).absolute()


def needs_upload_staging(source):
    if state.windows_launcher():
        return True
    info = source.stat()
    if source.is_file() and info.st_size and not info.st_blocks:
        return True
    if sys.platform == "linux":
        device = f"{os.major(info.st_dev)}:{os.minor(info.st_dev)}"
        try:
            with open(
                "/proc/self/mountinfo", encoding="utf-8", errors="replace"
            ) as mounts:
                return any(
                    line.split()[2] == device
                    and line.split(" - ", 1)[1].split()[0] in {"9p", "drvfs"}
                    for line in mounts
                )
        except OSError:
            return False
    return False


def upload(sandbox, source, destination=None):
    """Copy a host file or directory as-is through OpenShell's authenticated upload."""
    source = source.resolve(strict=True)
    if not source.name:
        raise ValueError(
            "Upload a specific file or directory, not the filesystem root."
        )
    # OpenShell places a directory inside DEST (like `cp -r SRC DEST/`); a file is written to DEST.
    if source.is_dir():
        destination = destination or "/sandbox"
        kind, target = "directory", f"{destination.rstrip('/')}/{source.name}"
    else:
        destination = target = destination or f"/sandbox/{source.name}"
        kind = "file"
    print(f"Uploading {kind} {source} to {sandbox.name}:{target}")
    if not needs_upload_staging(source):
        sandbox.cli(
            "sandbox",
            "upload",
            "--no-git-ignore",
            "--",
            sandbox.id,
            source,
            destination,
        )
        return

    # Windows-mounted files can report zero allocated blocks despite having data.
    # OpenShell's tar builder treats those as entirely sparse; stage on the
    # machine's native filesystem so it reads the bytes instead.
    # Keep the basename and nested symlinks, and never expose the copy to other users.
    staging_parent = Path.home().resolve()
    if source.is_dir() and staging_parent.is_relative_to(source):
        # Do not place a staging tree inside the directory being copied.
        staging_parent = Path("/tmp")
    with tempfile.TemporaryDirectory(
        prefix=".openshell-upload-", dir=staging_parent
    ) as directory:
        staged = Path(directory) / source.name
        try:
            if source.is_dir():
                shutil.copytree(source, staged, symlinks=True)
            else:
                shutil.copy2(source, staged)
            sandbox.cli(
                "sandbox",
                "upload",
                "--no-git-ignore",
                "--",
                sandbox.id,
                staged,
                destination,
            )
        finally:
            # copytree preserves directory modes. Unlinking children requires parent write access.
            for parent, directories, _ in os.walk(directory):
                for name in directories:
                    child = Path(parent) / name
                    if not child.is_symlink():
                        child.chmod(0o700)


def resume_services(sandbox, *, detach=False):
    """Start the background services of a running sandbox. Call after releasing its state lock."""
    resume_browser(sandbox, detach=detach)
    resume_host_access(sandbox)


def resume_host_access(sandbox):
    """The services that give the sandbox something of the host's. They need no desktop session."""
    host_login.resume(sandbox)
    mcp_relay.resume(sandbox)


def resume_browser(sandbox, *, detach=False):
    """Request a Windows-owned session or launch directly on WSL 2 and macOS."""
    if browser_bridge.desktop() is None or not browser_bridge.can_serve(sandbox.load()):
        return
    if state.windows_launcher() and not detach:
        browser_bridge.windows_targets.add(sandbox.id)
        return
    if browser_bridge.is_served(sandbox):
        return
    hint = f"Browser handoff did not start; check {state.launcher()} browser status --name {sandbox.name}."
    try:
        process = workers.spawn(sandbox, "_browser-service")
    except OSError:
        print(hint, file=sys.stderr)
        return
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        if process.poll() not in (None, 0):
            print(hint, file=sys.stderr)
            return
        if process.returncode == 0 or any(
            (sandbox.path / marker).exists()
            for marker in (browser_bridge.READY, browser_bridge.ACTIVE)
        ):
            return
        time.sleep(0.1)


def print_denials(log):
    # OCSF policy lines: "[time] [sandbox] [OCSF ] [ocsf] NET:OPEN [MED] DENIED /usr/bin/curl(568) -> example.com:443 ..."
    for line in log.splitlines():
        match = re.match(
            r"\[[^\]]*\] \[sandbox\] \[OCSF *\] \[ocsf\] (\S+) \[\w+\] DENIED (.*)",
            line,
        )
        if match:
            print(f"{match[1]}  {match[2]}")


class CommandParser(argparse.ArgumentParser):
    def __init__(self, **kwargs):
        super().__init__(allow_abbrev=False, **kwargs)


def parser(host_path=Path):
    command = CommandParser(
        prog=state.launcher(),
        usage="%(prog)s COMMAND [arguments]",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="\n".join(
            f"{group:<14}{'  '.join(names)}" for group, names in COMMANDS["groups"]
        )
        + """

Omit the name to use the default sandbox. To choose another, use shell NAME
or --name NAME for commands with other operands, such as upload and upgrade.
Run %(prog)s COMMAND --help for details.""",
    )
    commands = command.add_subparsers(
        dest="action", required=True, help=argparse.SUPPRESS
    )

    def named(cmd, *, inherit=False):
        cmd.add_argument(
            "--name",
            default=argparse.SUPPRESS if inherit else None,
            help="Sandbox name",
        )
        return cmd

    def module_arguments(cmd, *, upgrading=False, policy_only=False):
        if not policy_only:
            cmd.add_argument("--image", help=argparse.SUPPRESS)
            cmd.add_argument(
                "--cpus", type=int, metavar="N", help="CPU limit of the sandbox"
            )
            cmd.add_argument(
                "--memory",
                type=int,
                metavar="GIB",
                help="Memory limit of the sandbox in GiB",
            )
        cmd.add_argument(
            "--option-dir",
            default=[],
            action="append",
            type=host_path,
            help="Load options from a trusted host directory (repeatable)",
        )
        base = "the current selection" if upgrading else "the defaults"
        cmd.add_argument(
            "--options",
            action="append",
            default=[],
            metavar="ID[,ID...]",
            help=f"Skip the checklist and add these options to {base} (repeatable)",
        )
        cmd.add_argument("--no-defaults", action="store_true", help=argparse.SUPPRESS)
        if upgrading:
            cmd.add_argument(
                "--discard-policy-changes",
                action="store_true",
                help="Proceed even if direct gateway policy changes will be lost",
            )

    new = commands.add_parser(
        "create", help="Choose options and create a running sandbox"
    )
    new.add_argument("name", nargs="?")
    upgrading = named(
        commands.add_parser(
            "upgrade",
            usage="%(prog)s [revert | finalize | policy] [options]",
            description="Rebuild the sandbox and keep its workspace, or choose an operation below.",
        )
    )
    upgrading.add_argument("--no-rebuild", action="store_true", help=argparse.SUPPRESS)
    for cmd in (new, upgrading):
        module_arguments(cmd, upgrading=cmd is upgrading)
        cmd.add_argument(
            "--forward",
            action="append",
            default=[],
            help="Forward a loopback port (PORT or LOCAL:REMOTE, repeatable)",
        )
    upgrades = upgrading.add_subparsers(dest="operation")
    for operation, description in (
        ("revert", "Restore the previous sandbox and delete the replacement"),
        ("finalize", "Keep the replacement and delete the previous sandbox"),
        ("policy", "Refresh policy without rebuilding the sandbox"),
    ):
        cmd = named(upgrades.add_parser(operation, help=description))
        cmd.add_argument(
            "--dry-run",
            action="store_true",
            help=f"Preview {operation} without applying changes",
        )
        if operation == "policy":
            module_arguments(cmd, upgrading=True, policy_only=True)

    for action, help_text in (
        ("status", "Show sandboxes with their gateway, workload, and keyring states"),
        ("start", "Start a registered sandbox and its gateway"),
        ("stop", "Stop a sandbox and its gateway, preserving state"),
        ("shell", "Open the sandbox's authenticated shell"),
        (
            "use",
            "Set the default sandbox for commands without NAME (omit NAME to show it)",
        ),
    ):
        subcommand = commands.add_parser(action, help=help_text)
        subcommand.add_argument("name", nargs="?")
        if action == "status":
            subcommand.add_argument(
                "--details",
                action="store_true",
                help="Inventory every sandbox's lifecycle state and Podman resources, "
                "including resources without a registration",
            )
        if action == "stop":
            subcommand.add_argument(
                "--machine",
                action="store_true",
                help=f"macOS: stop the {MACHINE} Podman machine (no sandbox may be running)",
            )
    browser = named(
        commands.add_parser(
            "browser",
            help="Enable, disable, or check browser sign-in handoff to the desktop",
        )
    )
    browser.add_argument("operation", choices=("enable", "disable", "status"))
    autostart = named(
        commands.add_parser(
            "autostart",
            help="Choose whether SSH connections and editors start a stopped sandbox",
        )
    )
    autostart.add_argument("operation", choices=("enable", "disable", "status"))
    ssh = commands.add_parser(
        "ssh-config", help="Generate the shared host OpenSSH configuration"
    )
    ssh.add_argument("name", nargs="?")
    ssh.add_argument(
        "--install",
        action="store_true",
        help="Add the Include line for all sandboxes to the top of ~/.ssh/config",
    )

    removal = commands.add_parser(
        "remove", help="Remove a sandbox, retaining its workspace by default"
    )
    removal.add_argument("name", nargs="?")
    removal.add_argument(
        "--delete-workspace",
        action="store_true",
        help="Also permanently delete the workspace",
    )
    removal.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview removal without changing sandbox state",
    )

    disk = commands.add_parser("disk", help="Show Podman disk usage across sandboxes")
    disk.add_argument(
        "--cleanup",
        action="store_true",
        help="Remove dangling images and report usage afterward",
    )

    keyring_cmd = named(
        commands.add_parser("keyring", help="Show keyring status or reset the store")
    )
    keyring_commands = keyring_cmd.add_subparsers(dest="operation", required=True)
    status = keyring_commands.add_parser(
        "status", help="Check whether the default collection is unlocked"
    )
    named(status, inherit=True)
    reset = keyring_commands.add_parser(
        "reset",
        help="Archive the old store and create an empty one, restarting a running sandbox",
    )
    named(reset, inherit=True)
    reset.add_argument(
        "--confirm",
        action="store_true",
        help="Confirm the old credentials will no longer be usable",
    )

    logs = commands.add_parser("logs", help="Read sandbox or gateway logs")
    logs.add_argument("name", nargs="?")
    logs_source = logs.add_mutually_exclusive_group()
    logs_source.add_argument(
        "--gateway", action="store_true", help="Read logs from the host-side services"
    )
    logs_source.add_argument(
        "--denied", action="store_true", help="Print only requests the policy denied"
    )
    logs_source.add_argument(
        "--mcp",
        action="store_true",
        help="Print the sandbox's use of MCP servers on this host",
    )
    upload_cmd = named(
        commands.add_parser(
            "upload", help="Copy a trusted-host file or directory into the sandbox"
        )
    )
    upload_cmd.add_argument(
        "source", type=host_path, help="File or directory (copied as-is)"
    )
    upload_cmd.add_argument(
        "destination",
        nargs="?",
        help="Sandbox file path, or the parent directory for a directory (default: /sandbox)",
    )
    backup = named(
        commands.add_parser(
            "backup",
            help="Archive the /sandbox workspace (stops and restarts a running sandbox)",
        )
    )
    backup.add_argument(
        "archive",
        nargs="?",
        type=host_path,
        help="Archive path (default: ./NAME-YYYYMMDD-HHMM.tar.gz)",
    )
    backup.set_defaults(host_path=host_path)
    restore = named(
        commands.add_parser("restore", help="Restore an archive into a new sandbox")
    )
    restore.add_argument("archive", type=host_path)
    module_arguments(restore)
    restore.set_defaults(forward=[])

    policy = named(
        commands.add_parser(
            "policy", help="Advanced trusted-host OpenShell policy commands"
        )
    )
    operations = policy.add_subparsers(dest="operation", required=True)
    get = operations.add_parser(
        "get", help="Retrieve the current policy from the gateway"
    )
    get.add_argument("--base", action="store_true")
    for operation in ("lint", "set"):
        named(operations.add_parser(operation), inherit=True).add_argument(
            "file", type=host_path
        )
    revisions = operations.add_parser("list", help="List policy revisions")
    revisions.add_argument("--page-size", type=int, default=5)
    update = operations.add_parser("update", help="Remove an existing network rule")
    update.add_argument("--remove-rule", required=True)
    for cmd in (get, revisions, update):
        named(cmd, inherit=True)

    serve = named(
        commands.add_parser(
            "serve",
            help="Start, stop, or list background servers from installed options",
        )
    )
    serve.add_argument(
        "program", nargs="?", help="Option ID to serve (omit to list servable programs)"
    )
    serve_action = serve.add_mutually_exclusive_group()
    serve_action.add_argument("--stop", action="store_true", help="Stop the server")
    serve_action.add_argument(
        "--restart", action="store_true", help="Stop the server, then start it again"
    )
    serve_action.add_argument(
        "--logs", action="store_true", help="Print the server log"
    )

    forward = named(
        commands.add_parser(
            "forward", help="Manage loopback port forwards to a running sandbox"
        )
    )
    forward.add_argument(
        "port", nargs="?", help="Port to forward (PORT or LOCAL:REMOTE)"
    )
    forward.add_argument(
        "--list", action="store_true", help="List active port forwards"
    )
    forward.add_argument(
        "--stop",
        metavar="PORT",
        help="Stop an active port forward by local or remote port",
    )
    forward.add_argument(
        "--stop-all", action="store_true", help="Stop all active port forwards"
    )
    return command


def main(argv=None, host_path=Path, *, connect=True, sync_host_ssh=None):
    """connect=False stops `shell` after starting the sandbox: sandbox.ps1 starts browser
    sign-in services between that step and the interactive shell."""
    argv = sys.argv[1:] if argv is None else argv
    command = parser(host_path)
    args = command.parse_args(argv)
    # argparse would silently accept rebuild flags before a destructive operation.
    if args.action == "upgrade" and args.operation and argv[1] != args.operation:
        command.error(f"Place options after 'upgrade {args.operation}'.")
    root = state.state_root()
    os.umask(0o077)
    if args.action == "disk":
        disk_usage(cleanup=args.cleanup)
        return
    # On macOS, only read-only commands leave a missing or stopped machine alone (as sandbox.ps1 does).
    boot = not read_only(argv)
    target = None

    if boot and args.action in {
        "start",
        "stop",
        "backup",
        "remove",
        "upgrade",
        "shell",
        "upload",
        "forward",
        "serve",
        "keyring",
        "policy",
    }:
        registry = state.read_registry(root)
        if registry["names"]:
            target = state.select_sandbox(root, args.name)
        allow_restart = args.action not in {"stop", "remove"}
        if registry.get("attempt"):
            with state.reserve_host_services(skip_busy=True) as acquired:
                if acquired:
                    require_local_podman(start_machine=boot)
                    if target is None:
                        recover_attempt(root)
                    else:
                        recover_attempt(
                            root,
                            allow_restart=allow_restart,
                            target_id=target.id,
                            required=args.action == "upgrade" and not args.operation,
                        )
        if target is None:
            target = state.select_sandbox(root, args.name)
        targets = [target]
        if args.action == "upgrade" and args.operation in {"finalize", "revert"}:
            previous, new = upgrade_ops.pending_upgrade(root, target)
            discard, keep = (
                (new, previous) if args.operation == "revert" else (previous, new)
            )
            recover_backups(
                root, start_machine=boot, targets=[discard], allow_restart=False
            )
            targets = [keep]
        recover_backups(
            root, start_machine=boot, targets=targets, allow_restart=allow_restart
        )

    if args.action in {"create", "restore"}:
        if args.action == "restore":
            if args.name and state.is_registered(root, args.name):
                raise ValueError(
                    f"Sandbox {args.name!r} is already registered. Choose another name."
                )
            if not Path(args.archive).is_file():
                raise ValueError(f"Archive not found: {args.archive}")
        create(args, root)
        return
    if args.action == "upgrade":
        module = sys.modules[__name__]
        ops = module
        if args.no_rebuild:

            class _NoRebuildOps:
                def __getattr__(self, name):
                    return getattr(module, name)

                def provision(self, *p_args, **p_kwargs):
                    return module.provision(*p_args, rebuild=False, **p_kwargs)

            ops = _NoRebuildOps()
        upgrade_ops.upgrade_command(
            args,
            root,
            ops,
            target=target,
            start_machine=boot,
            sync_host_ssh=sync_host_ssh,
        )
        return
    if args.action == "status" and args.details:
        if args.name is not None:
            raise ValueError(
                "status --details covers every sandbox and unregistered resource; omit NAME."
            )
        require_local_podman(require_socket=False)
        inventory.detailed_list(root)
        return
    if args.action == "status":
        sandboxes = state.registered(root)
        if args.name is not None:
            sandboxes = [box for box in sandboxes if box.name == args.name]
            if not sandboxes:
                raise ValueError(
                    f"No sandbox named {args.name!r} is registered. Run {state.launcher()} status --details."
                )
        if not sandboxes:
            print(
                f"No sandboxes are registered. Run {state.launcher()} create to make one."
            )
            return
        default_id = state.read_registry(root)["default"]
        reachable = True
        try:
            require_local_podman(require_socket=False)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            reachable = False
            print(f"Podman is unreachable: {error}", file=sys.stderr)
        for sandbox in sandboxes:
            marker = (
                "  [default]" if len(sandboxes) > 1 and sandbox.id == default_id else ""
            )
            if not load_registration(sandbox):
                continue
            if sandbox.removal_in_progress and sandbox.runtime_removed:
                print(f"{sandbox.name}  cleanup-incomplete{marker}")
                print(f"  {inventory.removal_retry(sandbox)}")
                continue
            if sandbox.is_retained:
                print(f"{sandbox.name}  workspace=retained{marker}")
                print(
                    f"  Run {state.launcher()} backup --name {sandbox.name} or "
                    f"{state.launcher()} remove {sandbox.name} --delete-workspace."
                )
                continue
            if not reachable:
                print(f"{sandbox.name}  gateway=unreachable  workload=unknown{marker}")
                continue
            gateway, workload = inventory.observed_status(sandbox)
            forwards = forwarding.load_forwards(sandbox, read_only=True)
            suffix = (
                f"  forwards={forwarding.format_forwards(forwards)}" if forwards else ""
            )
            if keyring.enabled(sandbox):
                suffix += f"  keyring={keyring.local_status(sandbox, workload)}"
            if not sandbox.ssh_autostart:
                suffix += "  autostart=disabled"
            login = host_login.summary(sandbox, workload)
            if login:
                suffix += f"  host-login={login}"
            relay = mcp_relay.summary(sandbox, workload)
            if relay:
                suffix += f"  host-mcp={relay}"
            if sandbox.side:
                suffix += f"  upgrade={sandbox.side}"
            print(
                f"{sandbox.name}  gateway={gateway}  workload={workload}  ssh={state.ssh_alias(sandbox)}{suffix}{marker}"
            )
            if sandbox.removal_in_progress:
                print(f"  {inventory.removal_retry(sandbox)}")
            elif gateway == "missing":
                print(f"  {inventory.missing_gateway(sandbox)}")
            elif sandbox.side == "pending":
                print(f"  {upgrade_ops.trial_hint(sandbox)}")
            if login == "inactive":
                print(
                    f"  Host sign-ins are not being renewed. Run {state.launcher()} start {sandbox.name}."
                )
            elif login == "incomplete":
                for line in host_login.report(sandbox):
                    print(f"  {line}")
            if relay == "inactive":
                print(
                    f"  Host MCP servers are not connected. Run {state.launcher()} start {sandbox.name}."
                )
        return

    if args.action == "use":
        if args.name is None:
            print(state.select_sandbox(root, None, note=False).name)
        else:
            state.remember(root, state.select_sandbox(root, args.name))
            print(f"{args.name} is now the default sandbox.")
        return
    if args.action == "browser":
        if browser_bridge.desktop() is None:
            raise ValueError(
                "Browser handoff needs Windows (sandbox.ps1 or WSL 2) or macOS."
            )
        sandbox = target or state.select_sandbox(root, args.name)
        browser_bridge.command(sandbox, args.operation)
        if args.operation == "enable":
            browser_bridge.stop_sandbox_bridge(
                sandbox.path, wait_seconds=5
            )  # Restart a live broker.
            resume_browser(sandbox)
        return
    if args.action == "autostart":
        sandbox = state.select_sandbox(root, args.name)
        if args.operation != "status":
            with state.locked_state(sandbox.path):
                state.check_owner(state.read_registry(root), sandbox)
                sandbox.load().save(ssh_autostart=args.operation == "enable")
        print(
            f"{sandbox.name}: SSH connections start a stopped sandbox."
            if sandbox.ssh_autostart
            else f"{sandbox.name}: SSH connections do not start a stopped sandbox. "
            f"Run {state.launcher()} start {sandbox.name} before connecting."
        )
        return
    if args.action == "stop" and args.machine:
        if args.name is not None:
            raise ValueError("stop --machine stops the Podman machine; omit NAME.")
        stop_machine(root)
        return
    if args.action == "ssh-config" and args.install:
        if args.name is not None:
            raise ValueError("ssh-config --install covers every sandbox; omit NAME.")
        state.install_ssh_include(root)
        return

    sandbox = target or state.select_sandbox(root, args.name)
    if args.action == "remove":
        upgrade_ops.require_no_pending_upgrade(sandbox)
    if args.action == "remove" and args.dry_run:
        require_local_podman(require_socket=False)
        inventory.preview_removal(sandbox, args.delete_workspace)
        return
    if args.action == "logs" and args.mcp:
        mcp_relay.print_log(sandbox)
        return
    if args.action == "policy" and args.operation == "lint":
        return policy_command(sandbox, args)
    require_local_podman(start_machine=boot, require_socket=boot)
    # Commands that work inside the sandbox start it first, so a reboot needs no separate start.
    needs_running = (
        args.action in {"shell", "upload"}
        or (
            args.action == "forward"
            and args.port
            and not (args.list or args.stop or args.stop_all)
        )
        or (args.action == "serve" and args.program and not (args.stop or args.logs))
    )
    resumed = False
    if (
        args.action
        in {
            "start",
            "stop",
            "backup",
            "policy",
            "remove",
            "forward",
            "serve",
            "keyring",
        }
        or needs_running
    ):
        with ExitStack() as after, state.locked_state(sandbox.path):
            registry = state.read_registry(root)
            state.check_owner(registry, sandbox)
            sandbox.load()
            if needs_running:
                resumed = resume(sandbox)
            if args.action in {"shell", "upload"}:
                pass  # Run after releasing the lock: a shell session can last all day.
            elif args.action == "remove":
                pairs = registry["upgrades"]
                if sandbox.id in pairs or sandbox.id in pairs.values():
                    raise ValueError(f"{sandbox.name} has a pending upgrade.")
                print(
                    f"Removing {sandbox.name}"
                    + (
                        " and permanently deleting its workspace."
                        if args.delete_workspace
                        else "; its workspace is retained."
                    )
                )
                inventory.remove(
                    sandbox,
                    args.delete_workspace,
                    stop=stop,
                    sync_host_ssh=sync_host_ssh,
                )
            elif args.action == "backup":
                if args.archive is None:
                    args.archive = default_archive(sandbox.name, args.host_path)
                archive_command(sandbox, args, after)
            elif args.action == "policy":
                policy_command(sandbox, args)
            elif args.action == "forward":
                forwarding.forward_command(sandbox, args)
            elif args.action == "serve":
                serve_command(sandbox, args)
            elif args.action == "keyring":
                if args.operation == "reset":
                    keyring.reset(sandbox, args.confirm)
                    if inventory.observed_status(sandbox)[1] == "running":
                        print(
                            f"Restarting {sandbox.name} to reset its keyring.",
                            flush=True,
                        )
                        try:
                            stop(sandbox)
                            start(sandbox)
                        except (OSError, ValueError, subprocess.SubprocessError):
                            sys.stdout.flush()
                            print(
                                f"{sandbox.name}: the restart failed; the keyring reset stays staged until "
                                f"you run {state.launcher()} start {sandbox.name}.",
                                file=sys.stderr,
                            )
                            raise
                        resumed = True
                    else:
                        print(
                            f"{sandbox.name}: the empty store is created at next start."
                        )
                else:
                    status = keyring.live_status(
                        sandbox, inventory.observed_status(sandbox)[1]
                    )
                    print(f"{sandbox.name}: keyring={status}")
            else:
                try:
                    (start if args.action == "start" else stop)(sandbox)
                    resumed = args.action == "start"
                except (OSError, ValueError, subprocess.SubprocessError):
                    gateway, workload = inventory.observed_status(sandbox)
                    print(
                        f"{sandbox.name}  gateway={gateway}  workload={workload}",
                        file=sys.stderr,
                    )
                    raise
        # Windows SSH can start the workload without a desktop session. The
        # PowerShell preflight requests the idempotent bridge even in that case. Its second
        # step, the shell itself, would only repeat the request after the shell ends.
        if resumed or (
            args.action == "shell" and not (connect and state.windows_launcher())
        ):
            resume_services(
                sandbox
            )  # After the state lock: the services take it to check the sandbox.
        elif args.action in {"shell", "policy"}:
            resume_host_access(sandbox)
    if args.action == "shell" and not connect:
        return sandbox
    if args.action == "ssh-config":
        with state.locked_state(sandbox.path, create=False):
            state.check_owner(state.read_registry(root), sandbox)
            sandbox.load()
            require_running(sandbox)
            config_path = state.save_ssh_config(sandbox, sandbox.metadata())
            print(config_path.read_text(encoding="utf-8"), end="")
    elif args.action == "logs" and args.gateway:
        sandbox.gateway.logs()
    elif args.action in {"shell", "upload", "logs"} and connect:
        if args.action == "logs":
            require_running(sandbox)
        metadata = sandbox.metadata()
        if args.action == "shell":
            state.open_shell(sandbox, metadata)
        elif args.action == "logs" and args.denied:
            print_denials(sandbox.cli("logs", "--", sandbox.id, capture=True).stdout)
        elif args.action == "logs":
            sandbox.cli("logs", "--", sandbox.id)
        elif args.action == "upload":
            upload(sandbox, args.source, args.destination)


@contextmanager
def outlive_client():
    """Keep going when ssh gives up on its ProxyCommand: its ConnectTimeout can pass during a cold start.

    ssh, and WSL when ssh kills wsl.exe, hang up this process and close its stderr pipe. Ignore
    the hangup, and send stdout and stderr to the client's stderr through a pipe that stays writable."""
    reader, writer = os.pipe()
    client = os.dup(2)

    def relay():
        connected = True
        with open(reader, "rb", buffering=0) as output:
            while data := output.read(4096):
                if connected:
                    try:
                        os.write(client, data)
                    except OSError:
                        connected = False
        os.close(client)

    thread = threading.Thread(target=relay, daemon=True)
    thread.start()
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    saved = os.dup(1), os.dup(2)
    try:
        os.dup2(writer, 1)
        os.dup2(writer, 2)
        yield
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        for fd, original in enumerate(saved, 1):
            os.dup2(original, fd)
            os.close(original)
        os.close(writer)
        thread.join(timeout=5)  # Ends once no descriptor refers to the pipe.
        signal.signal(
            signal.SIGHUP, previous
        )  # The proxy itself must end with its client.


def ssh_proxy(identity, root=None, expected_name=None):
    """ProxyCommand of the generated SSH config: start a stopped sandbox unless autostart is
    disabled, then become the proxy.

    stdin and stdout carry the SSH byte stream, so the start phase reads /dev/null and writes
    everything, including child process output, to stderr."""
    root = Path(root).resolve() if root else state.state_root()

    def checked_registry():
        registry = state.read_registry(root)
        if (
            expected_name is not None
            and registry["names"].get(expected_name) != identity
        ):
            raise ValueError(
                f"SSH config for {expected_name!r} no longer matches sandbox {identity}. Regenerate its SSH config."
            )
        return registry

    name = next(
        (
            name
            for name, value in checked_registry()["names"].items()
            if value == identity
        ),
        None,
    )
    if name is None:
        raise ValueError(
            f"Sandbox {identity} is not registered in {root}. Regenerate its SSH config."
        )
    sandbox = state.Sandbox(root, identity, name).load()
    saved = os.dup(0)
    null = os.open(os.devnull, os.O_RDONLY)
    try:
        with outlive_client():
            os.dup2(null, 0)
            autostart = sandbox.ssh_autostart
            require_local_podman(start_machine=autostart)
            # Recovery can restart the sandbox, so without autostart it waits for the next command.
            if autostart:
                if checked_registry().get("attempt"):
                    with state.reserve_host_services(skip_busy=True) as acquired:
                        if acquired:
                            recover_attempt(root, target_id=identity, required=False)
                recover_backups(root, start_machine=True, targets=[sandbox])
            with state.locked_state(sandbox.path):
                state.check_owner(checked_registry(), sandbox)
                if not sandbox.load().ssh_autostart and inventory.observed_status(
                    sandbox
                ) != ("running", "running"):
                    raise ValueError(
                        f"{sandbox.name} is not running and SSH autostart is disabled. "
                        f"Run sandbox start {sandbox.name}, then reconnect."
                    )
                resumed = resume(
                    sandbox.load()
                )  # A concurrent connection that waited finds it running.
            if resumed:
                resume_services(
                    sandbox, detach=True
                )  # After the state lock: the services take it to check the sandbox.
    finally:
        os.dup2(saved, 0)
        os.close(saved)
        os.close(null)
    args = state.ssh_proxy_args(sandbox)
    os.execv(args[0], args)


def drop_windows_path():
    """Remove the Windows directories that WSL appends to PATH, except the one with PowerShell.

    Every Podman command looks up about ten optional OCI runtimes on PATH, and each miss in a
    Windows directory is a slow host file lookup: well over a second per command in total."""
    if os.environ.get("WSL_DISTRO_NAME"):
        os.environ["PATH"] = os.pathsep.join(
            entry
            for entry in os.environ.get("PATH", os.defpath).split(os.pathsep)
            if not re.match(r"/mnt/[a-z]/", entry)
            or re.search(r"/windowspowershell/v1\.0/?$", entry, re.IGNORECASE)
        )


def cli(argv=None, host_path=Path, *, sync_host_ssh=None):
    os.umask(0o077)
    drop_windows_path()
    try:
        arguments = sys.argv[1:] if argv is None else argv
        if arguments[:1] == ["_ssh-host-key"]:
            state.ssh_host_key(*arguments[1:])
        elif arguments[:1] == ["_ssh-proxy"]:
            ssh_proxy(*arguments[1:])
        elif arguments[:1] == ["_browser-service"]:
            browser_bridge.run_service(arguments[1:])
        elif arguments[:1] == ["_host-login"]:
            host_login.run_service(*arguments[1:])
        elif arguments[:1] == ["_mcp-relay"]:
            mcp_relay.run_service(*arguments[1:])
        elif arguments[:1] == ["_resume"]:
            return main(["shell", *arguments[1:]], host_path, connect=False)
        else:
            main(arguments, host_path, sync_host_ssh=sync_host_ssh)
    except subprocess.CalledProcessError as error:
        if error.stderr:
            print(error.stderr.rstrip(), file=sys.stderr)
        sys.exit(error.returncode if error.returncode > 0 else 128 - error.returncode)
    except subprocess.TimeoutExpired as error:
        sys.exit(
            f"sandbox: {Path(error.cmd[0]).name} did not respond within {error.timeout} seconds."
        )
    except (OSError, ValueError, KeyError) as error:
        sys.exit(f"sandbox: {error}")
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    cli()
