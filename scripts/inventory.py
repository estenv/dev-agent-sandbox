"""Podman resource discovery, ownership verification, inventory, and safe removal."""

import errno
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

import browser_bridge
import forwarding
import keyring
import services as workers
import state


def podman_containers(*filters, fields=None):
    command = ["podman", "ps", "-aq"]
    for expression in filters:
        command.extend(("--filter", expression))
    ids = state.run(*command, capture=True, timeout=8).stdout.split()
    if not ids:
        return []
    if fields is None:
        return json.loads(
            state.run("podman", "inspect", *ids, capture=True, timeout=8).stdout
        )
    output = state.run(
        "podman", "inspect", "--format", fields, *ids, capture=True, timeout=8
    ).stdout
    return [json.loads(line) for line in output.splitlines()]


def container_labels(container):
    return container["Config"].get("Labels") or {}


def podman_volumes(expression):
    names = state.run(
        "podman", "volume", "ls", "-q", "--filter", expression, capture=True, timeout=8
    ).stdout.splitlines()
    return (
        json.loads(
            state.run(
                "podman", "volume", "inspect", *names, capture=True, timeout=8
            ).stdout
        )
        if names
        else []
    )


def podman_containers_any(*expressions):
    """Union of containers matching any expression (Podman ANDs repeated filters of different keys)."""
    return {
        item["Id"]: item
        for expression in expressions
        for item in podman_containers(expression)
    }


def podman_volumes_any(*expressions):
    return {
        item["Name"]: item
        for expression in expressions
        for item in podman_volumes(expression)
    }


def workload_image_ref(sandbox):
    return f"openshell-dev-sb-workload:{sandbox.project}"


def workload_image_tags(reference="openshell-dev-sb-workload:*"):
    tags = state.run(
        "podman",
        "image",
        "ls",
        "--format",
        "{{.Repository}}:{{.Tag}}",
        "--filter",
        f"reference={reference}",
        capture=True,
        timeout=8,
    ).stdout.splitlines()
    # Podman lists all tags for a matching image, including aliases for the shared base image.
    local_tags = (line.removeprefix("localhost/") for line in tags)
    return {tag for tag in local_tags if state.WORKLOAD_IMAGE_TAG.fullmatch(tag)}


def verified_image_tag(sandbox):
    tag = workload_image_ref(sandbox)
    if tag not in workload_image_tags(tag):
        return None
    # Interrupted layer builds may have created the private tag before saving the final image ID.
    expected = sandbox.record.get("image_id")
    if expected and image_id(tag) != expected:
        raise ValueError(
            f"Image tag {tag} no longer points to the image of {sandbox.name}."
        )
    return tag


def allocate_services():
    ports = set()
    for bindings in podman_containers(fields="{{json .HostConfig.PortBindings}}"):
        for addresses in (bindings or {}).values():
            ports.update(item["HostPort"] for item in addresses or [])
    first = secrets.randbelow(16000)
    for offset in range(16000):
        slot = (first + offset) % 16000
        port = 24000 + slot
        if str(port) in ports:
            continue
        with socket.socket() as test:
            try:
                test.bind(("127.0.0.1", port))
            except OSError as error:
                if error.errno != errno.EADDRINUSE:
                    raise
                continue
        return {"slot": slot, "port": port}
    raise ValueError("No local gateway ports are available.")


def image_id(image):
    raw = state.run(
        "podman",
        "image",
        "inspect",
        "--format",
        "{{.Id}}",
        "--",
        image,
        capture=True,
        timeout=8,
    ).stdout.strip()
    if re.fullmatch(r"[a-f0-9]{64}", raw):
        return f"sha256:{raw}"
    return raw


def component_status(container, *, stop_confirmed=False):
    if not container:
        return "missing"
    container_state = container["State"]
    health = (container_state.get("Health") or {}).get("Status")
    if container_state["Status"] in {"dead", "removing"}:
        return "failed"
    if container_state["Running"]:
        return {"starting": "starting", "unhealthy": "failed"}.get(
            health, container_state["Status"]
        )
    if container_state["Status"] in {"created", "exited"} and (
        stop_confirmed or container_state["ExitCode"] == 0
    ):
        return "stopped"
    return "failed"


def observed_status(sandbox):
    try:
        members = podman_containers(f"label={state.PROJECT_LABEL}={sandbox.project}")
        components = {
            container_labels(item).get(state.SERVICE_LABEL): item for item in members
        }
        gateway = component_status(components.get("gateway"))
        workload = sandbox.workload_state()
    except (subprocess.SubprocessError, ValueError):
        return "unreachable", "unknown"

    if sandbox.runtime_removed:
        return gateway, "stopped"
    if workload and workload["Running"]:
        workload_status = "running"
    elif workload and sandbox.stop_confirmed:
        workload_status = "stopped"
    else:
        workload_status = "unknown"
    if gateway == "running":
        try:
            phase = sandbox.metadata()["phase"]
            workload_status = {"Ready": "running", "Stopped": "stopped"}.get(
                phase, phase.lower()
            )
            if (
                phase == "Ready"
                and sandbox.workload_id
                and not (workload and workload["Running"])
            ):
                workload_status = "missing" if workload is None else "failed"
        except subprocess.CalledProcessError:
            try:
                output = sandbox.cli(
                    "sandbox", "list", "--names", capture=True, timeout=8
                ).stdout
                if sandbox.id not in output.splitlines():
                    workload_status = "missing"
            except subprocess.SubprocessError:
                gateway = "unreachable"
        except subprocess.TimeoutExpired:
            gateway = "unreachable"
        except ValueError:
            workload_status = "identity mismatch"
    return gateway, workload_status


def project_state_path(container):
    """Identify a launcher service even when its bind source no longer exists."""
    labels = container_labels(container)
    project = labels.get(state.PROJECT_LABEL, "")
    service = labels.get(state.SERVICE_LABEL)
    if not state.PROJECT.fullmatch(project) or service not in {"gateway", "init"}:
        return None
    if (
        service == "gateway"
        and container.get("Name", "").lstrip("/") != f"{project}-gateway"
    ):
        return None
    paths = []
    for mount in container.get("Mounts") or []:
        source = mount.get("Source")
        if (
            mount.get("Type") != "bind"
            or not source
            or source != mount.get("Destination")
        ):
            continue
        path = Path(source)
        if (
            path.is_absolute()
            and path.parent.name == "sandboxes"
            and state.SANDBOX_ID.fullmatch(path.name)
            and project == f"openshell-dev-sb-{path.name}"
        ):
            paths.append(path)
    return paths[0] if len(paths) == 1 else None


def verify_project_resources(sandbox, services):
    seen = set()
    for service in services:
        role = container_labels(service).get(state.SERVICE_LABEL)
        if project_state_path(service) != sandbox.path or role in seen:
            raise ValueError(
                f"Unidentified launcher service for {sandbox.name}; manual recovery required."
            )
        seen.add(role)
    return next(
        (
            service
            for service in services
            if container_labels(service)[state.SERVICE_LABEL] == "gateway"
        ),
        None,
    )


def expected_workload_volumes(identity):
    return (
        f"openshell-sandbox-{identity}-workspace",
        f"openshell-channel-{identity}",
        f"openshell-control-{identity}",
    )


def workload_secrets(identity):
    return [f"openshell-{kind}-{identity}" for kind in ("token", "tls-ca", "resolver")]


def verify_workload_resources(name, sandbox_id, identity, containers, volumes):
    """Identify resources independently of whether their containers are running.

    OpenShell's sandbox-name label holds the launcher's sandbox ID; name is for messages."""
    expected_names = expected_workload_volumes(identity)
    roles = set()
    for container in containers:
        labels = container_labels(container)
        role = labels.get("openshell.ai/isolation-role")
        if (
            labels.get("openshell.managed") != "true"
            or labels.get(state.WORKLOAD_LABEL) != identity
            or role not in {"sandbox", "supervisor"}
            or role in roles
            or (
                state.SANDBOX_NAME_LABEL in labels
                and labels[state.SANDBOX_NAME_LABEL] != sandbox_id
            )
        ):
            raise ValueError(
                f"Unidentified container for {name}; manual recovery required."
            )
        roles.add(role)
        mounts = container.get("Mounts") or []
        if role == "sandbox":
            home = [mount for mount in mounts if mount.get("Destination") == "/sandbox"]
            if (
                len(home) != 1
                or home[0].get("Type") != "volume"
                or home[0].get("Name") != expected_names[0]
            ):
                raise ValueError(f"Unverified workspace mount for {name}.")
        for mount in mounts:
            volume = mount.get("Name") or ""
            if (
                volume.startswith(
                    ("openshell-sandbox-", "openshell-channel-", "openshell-control-")
                )
                and volume not in expected_names
            ):
                raise ValueError(
                    f"Unexpected workload mount for {name}; manual recovery required."
                )
    workspace_name = expected_names[0]
    workspace, runtime = [], []
    for volume in volumes:
        labels = volume.get("Labels") or {}
        options = volume.get("Options") or {}
        if (
            labels.get(state.WORKLOAD_LABEL) != identity
            or labels.get(state.WORKSPACE_LABEL) != "default"
            or volume.get("Driver") != "local"
            or volume["Name"] not in expected_names
            or not set(options.keys()).issubset({"UID", "GID", "o"})
        ):
            raise ValueError(
                f"Unidentified volume for {name}; manual recovery required."
            )
        (workspace if volume["Name"] == workspace_name else runtime).append(
            volume["Name"]
        )
    return containers, runtime, workspace


def discover_volumes(identity=None):
    # Include expected names even if the labels have disappeared or changed.
    names = "|".join(expected_workload_volumes(identity or state.WORKLOAD_ID.pattern))
    labels = (
        [f"label={state.WORKLOAD_LABEL}={identity}"]
        if identity
        else [f"label={state.WORKLOAD_LABEL}", f"label={state.WORKSPACE_LABEL}"]
    )
    return podman_volumes_any(*labels, f"name=^({names})$")


def _verify_sandbox_workload(
    sandbox, identity, containers, volumes, *, extra_containers=()
):
    """Verify one sandbox's workload containers, volumes, and volume users over pre-fetched resources."""
    for item in extra_containers:
        if container_labels(item).get(state.WORKLOAD_LABEL) != identity:
            raise ValueError(
                f"Unidentified container for {sandbox.name}; manual recovery required."
            )
    resources = verify_workload_resources(
        sandbox.name, sandbox.id, identity, containers, volumes.values()
    )
    verify_volume_users(resources[0], volumes)
    return resources


def workload_resources(sandbox, identity):
    if not identity:
        return [], [], []
    if not state.WORKLOAD_ID.fullmatch(identity):
        raise ValueError(f"Invalid workload identity for {sandbox.name}.")
    root = sandbox.root
    # Staged instances also own resources before publication in the registry.
    peers = {peer.id: peer for peer in state.registered(root)}
    for path in sandbox.path.parent.glob(f"*/{state.REGISTRATION}"):
        if (
            state.SANDBOX_ID.fullmatch(path.parent.name)
            and path.parent.name not in peers
        ):
            peers[path.parent.name] = state.Sandbox(root, path.parent.name)
    for peer in peers.values():
        if peer.id == sandbox.id:
            continue
        try:
            peer.load()
        except (OSError, ValueError) as error:
            raise ValueError(
                f"Cannot verify registration for {peer.name or peer.id}. "
                f"Run {state.launcher()} status --details."
            ) from error
        if peer.workload_id == identity:
            raise ValueError(
                f"Workload identity is shared by {sandbox.name} and {peer.name}."
            )
    volumes = discover_volumes(identity)
    containers = podman_containers(f"label={state.WORKLOAD_LABEL}={identity}")
    extra = podman_containers(f"label={state.SANDBOX_NAME_LABEL}={sandbox.id}")
    return _verify_sandbox_workload(
        sandbox, identity, containers, volumes, extra_containers=extra
    )


def verify_volume_users(containers, names):
    running = {
        container["Id"] for container in containers if container["State"].get("Running")
    }
    for name in names:
        for user in podman_containers(f"volume={name}"):
            if user["Id"] not in running and user["State"].get("Running"):
                raise ValueError(f"Another container is using volume {name}.")


def workload_containers(sandbox):
    """The sandbox and supervisor containers."""
    return (
        podman_containers(f"label={state.WORKLOAD_LABEL}={sandbox.workload_id}")
        if sandbox.workload_id
        else []
    )


def has_workload(containers):
    return any(
        container_labels(item).get("openshell.ai/isolation-role") == "sandbox"
        for item in containers
    )


def require_stopped_resources(sandbox, containers):
    for container in containers:
        container_state = container["State"]
        if container_state.get("Running") or container_state.get("Status") not in {
            "created",
            "exited",
        }:
            raise ValueError(f"Container for {sandbox.name} is not stopped.")


def discover_services(project=None):
    label = f"label={state.PROJECT_LABEL}"
    return podman_containers_any(
        f"{label}={project}" if project else label,
        f"name=^{project or state.PROJECT.pattern}-gateway$",
    ).values()


def removal_services(sandbox):
    current = state.Sandbox(sandbox.root, sandbox.id).load()
    if current.workload_id != sandbox.workload_id:
        raise ValueError(f"Workload registration changed for {sandbox.name}.")
    services = list(discover_services(sandbox.project))
    return services, verify_project_resources(sandbox, services)


def missing_gateway(sandbox):
    return (
        f"Gateway for {sandbox.name} is missing. If its containers were deleted, for example by podman system "
        f"prune, save its workspace with {state.launcher()} backup --name {sandbox.name}, then use "
        f"{state.launcher()} restore."
    )


def missing_workload(sandbox):
    if sandbox.side:
        name = sandbox.name.removesuffix(state.PREVIOUS)
        operation = "finalize" if sandbox.side == "previous" else "revert"
        return (
            f"The workload container of {sandbox.name} is missing, and its workspace cannot be saved during an "
            f"upgrade trial. {state.launcher()} upgrade {operation} --name {name} keeps the other sandbox and "
            f"permanently deletes this workspace."
        )
    return (
        f"The workload container of {sandbox.name} is missing. Save its workspace with {state.launcher()} remove "
        f"{sandbox.name}, which keeps the workspace, then {state.launcher()} backup --name {sandbox.name}, and "
        f"use {state.launcher()} restore."
    )


def containers_pruned(sandbox, services, containers):
    """Podman pruning deletes stopped containers but keeps the workspace volume, which the
    recorded workload ID still identifies. A partial loss stays unverified."""
    return bool(sandbox.workload_id) and not services and not containers


def needs_gateway_verification(sandbox, services, containers):
    record = sandbox.record
    return (
        not record.get("removal_phase")
        and not containers_pruned(sandbox, services, containers)
        and (bool(sandbox.workload_id) or record.get("creation_requested", True))
    )


def check_removal_state(sandbox, services, gateway, containers, runtime):
    if sandbox.runtime_removed:
        if services or containers or runtime:
            raise ValueError(
                f"Runtime resources remain for removed sandbox {sandbox.name}; manual recovery required."
            )
    elif needs_gateway_verification(sandbox, services, containers):
        if not gateway:
            raise ValueError(
                f"Cannot verify workload ownership for {sandbox.name}: its gateway is missing."
            )
        if (
            not os.access(sandbox.path / "openshell", os.X_OK)
            or not (sandbox.path / "gateway.local.toml").is_file()
        ):
            raise ValueError(
                f"Cannot verify workload ownership for {sandbox.name}: gateway CLI or configuration is missing."
            )
    else:
        require_stopped_resources(sandbox, containers)


def describe_resources(label, resources):
    print(f"  {label}: {', '.join(resources) or 'none found'}")


def container_description(container, *, stop_confirmed=False):
    container_state = container["State"]
    status = component_status(container, stop_confirmed=stop_confirmed)
    if container_state["Status"] == "exited" and container_state["ExitCode"] != 0:
        status += f", exit code {container_state['ExitCode']}"
    # Set when any process in the container was killed, and never reset, so it says nothing about the current state.
    if container_state.get("OOMKilled"):
        status += ", has run out of memory"
    return f"{container['Name'].lstrip('/')} ({status})"


def resource_problem(sandbox, gateway, containers, runtime, workspace):
    """Check completeness after ownership verification, including stopped trials."""
    home, channel, control = expected_workload_volumes(sandbox.workload_id)
    roles = sorted(
        container_labels(item)["openshell.ai/isolation-role"] for item in containers
    )
    if (
        not gateway
        or roles != ["sandbox", "supervisor"]
        or workspace != [home]
        or sorted(runtime) != [channel, control]
    ):
        return "incomplete (sandbox resources missing or unverified)"
    # A confirmed OpenShell stop can leave the workload or supervisor with a nonzero exit code.
    if component_status(gateway) == "failed" or any(
        component_status(container, stop_confirmed=sandbox.stop_confirmed) == "failed"
        for container in containers
    ):
        return "failed"
    return None


def removal_retry(sandbox):
    if sandbox.side == "previous":
        command = f"upgrade finalize --name {sandbox.name.removesuffix(state.PREVIOUS)}"
    elif sandbox.side == "pending":
        command = f"upgrade revert --name {sandbox.name}"
    else:
        command = f"remove {sandbox.name}"
        if sandbox.record.get("removal_phase") == "deleting_workspace":
            command += " --delete-workspace"
    return (
        f"Removal of {sandbox.name} is incomplete. Retry {state.launcher()} {command}."
    )


def inventory_state(sandbox, services, gateway, containers, runtime, workspace):
    phase = sandbox.record.get("removal_phase")
    if phase and phase != "retained":
        return "cleanup incomplete"
    if phase == "retained":
        if services or containers or runtime:
            return "cleanup incomplete (runtime resources remain)"
        return "workspace retained" if workspace else "removed (workspace not found)"
    if not sandbox.workload_id:
        return "registration incomplete"
    if problem := resource_problem(sandbox, gateway, containers, runtime, workspace):
        return problem
    gateway_status = component_status(gateway)
    statuses = [
        component_status(container, stop_confirmed=sandbox.stop_confirmed)
        for container in containers
    ]
    if gateway_status == "running" and statuses == ["running", "running"]:
        return "running"
    if gateway_status == "stopped" and statuses == ["stopped", "stopped"]:
        return "stopped"
    return "runtime not ready"


def detailed_list(root):
    print(f"Sandbox inventory (state: {root})")
    projects = defaultdict(list)
    for service in discover_services():
        project = container_labels(service).get(state.PROJECT_LABEL)
        if not project:
            project = service["Name"].lstrip("/").removesuffix("-gateway")
        projects[project].append(service)
    workloads = defaultdict(list)
    by_sandbox_id = defaultdict(list)
    for container in podman_containers_any(
        "label=openshell.managed=true", f"label={state.WORKLOAD_LABEL}"
    ).values():
        labels = container_labels(container)
        workloads[labels.get(state.WORKLOAD_LABEL)].append(container)
        if sandbox_id := labels.get(state.SANDBOX_NAME_LABEL):
            by_sandbox_id[sandbox_id].append(container)
    volumes = defaultdict(list)
    managed_volumes = discover_volumes()
    for volume in managed_volumes.values():
        volumes[(volume.get("Labels") or {}).get(state.WORKLOAD_LABEL)].append(volume)
    tags = workload_image_tags()

    claimed_ids = defaultdict(list)
    try:
        registry = state.read_registry(root)
    except (OSError, ValueError) as error:
        print(
            f"WARNING: Cannot read {root / 'registry.json'}: {error}. All resources are unverified.",
            file=sys.stderr,
        )
        show_unregistered_resources(projects, workloads, volumes, tags, claimed_ids)
        return
    sandboxes = state.registered(root, registry)
    if attempt := registry.get("attempt"):
        print(f"Pending attempt: {attempt['name']} ({attempt['id']})")
    registration_errors = {}
    for sandbox in sandboxes:
        try:
            sandbox.load()
        except (OSError, ValueError) as error:
            registration_errors[sandbox.id] = error
        else:
            if sandbox.workload_id:
                claimed_ids[sandbox.workload_id].append(sandbox.name)

    if not sandboxes:
        print("No sandboxes are registered in this state directory.")
    for sandbox in sandboxes:
        print(f"\n{sandbox.name}")
        print(f"  State directory: {sandbox.path}")
        if sandbox.id in registration_errors:
            print(
                f"  State: registration incomplete ({registration_errors[sandbox.id]})"
            )
            continue
        problems = []
        services = projects.get(sandbox.project, [])
        try:
            gateway = verify_project_resources(sandbox, services)
        except ValueError as error:
            gateway = None
            problems.append(str(error))
        else:
            projects.pop(sandbox.project, None)
        identity = sandbox.workload_id
        containers, runtime, workspace = [], [], []
        workload_verified = False
        if identity:
            try:
                if len(claimed_ids[identity]) > 1:
                    raise ValueError("Multiple registrations claim this workload ID.")
                candidates = {
                    volume["Name"]: volume for volume in volumes.get(identity, [])
                }
                for name in expected_workload_volumes(identity):
                    if name in managed_volumes:
                        candidates[name] = managed_volumes[name]
                containers, runtime, workspace = _verify_sandbox_workload(
                    sandbox,
                    identity,
                    workloads.get(identity, []),
                    candidates,
                    extra_containers=by_sandbox_id.get(sandbox.id, ()),
                )
            except ValueError as error:
                problems.append(str(error))
            else:
                workload_verified = True
                workloads.pop(identity, None)
                volumes.pop(identity, None)
        print(
            f"  State: {inventory_state(sandbox, services, gateway, containers, runtime, workspace)}"
        )
        if backup := sandbox.record.get("backup"):
            print(f"  Pending backup: {backup.get('path')}")
        if sandbox.removal_in_progress:
            print(f"  {removal_retry(sandbox)}")
        if sandbox.project in projects:
            print("  Gateway container: ownership not verified")
        else:
            describe_resources(
                "Gateway container", [container_description(gateway)] if gateway else []
            )
        if component_status(gateway) == "stopped":
            print("    The stopped gateway still belongs to this sandbox.")
        if services and sandbox.project not in projects:
            helpers = [
                container_description(service)
                for service in services
                if service is not gateway
            ]
            if helpers:
                describe_resources("Other launcher containers", helpers)
        if workload_verified:
            describe_resources(
                "Workload containers",
                (
                    container_description(
                        container, stop_confirmed=sandbox.stop_confirmed
                    )
                    for container in containers
                ),
            )
            describe_resources("Runtime volumes", runtime)
            describe_resources("Workspace volume", workspace)
        elif not identity:
            print(
                "  Workload and volumes: no registered workload ID; ownership not verified."
            )
        tag = workload_image_ref(sandbox)
        if tag in tags:
            tags.remove(tag)
            describe_resources("Per-sandbox image tag", [tag])
        for problem in problems:
            print(f"  Ownership could not be verified: {problem}")

    show_unregistered_resources(projects, workloads, volumes, tags, claimed_ids)


def show_unregistered_resources(projects, workloads, volumes, tags, claimed_ids):
    if not (projects or workloads or volumes or tags):
        return
    print(
        "\nManaged resources without a verified registration in this inventory (left intact):"
    )
    project_paths = {}
    for project, services in projects.items():
        paths = {project_state_path(service) for service in services}
        if len(paths) == 1 and None not in paths:
            path = paths.pop()
            project_paths[project] = path
            print(f"  {path.name} — launcher state: {path}")
        else:
            print(
                f"  Unidentified launcher project ({project}); state bind mount could not be verified."
            )
        describe_resources("  Launcher services", map(container_description, services))

    for identity in sorted(
        workloads.keys() | volumes.keys(), key=lambda value: value or ""
    ):
        containers = workloads.get(identity, [])
        # OpenShell's sandbox-name label holds the launcher's sandbox ID.
        labels = {
            container_labels(container).get(state.SANDBOX_NAME_LABEL)
            for container in containers
        }
        sandbox_id = next(iter(labels)) if len(labels) == 1 else None
        if (
            sandbox_id
            and state.SANDBOX_ID.fullmatch(sandbox_id)
            and state.WORKLOAD_ID.fullmatch(identity or "")
            and identity not in claimed_ids
        ):
            try:
                verify_workload_resources(
                    sandbox_id,
                    sandbox_id,
                    identity,
                    containers,
                    volumes.get(identity, []),
                )
            except ValueError:
                sandbox_id = None
        else:
            sandbox_id = None
        if sandbox_id:
            print(
                f"  {sandbox_id} — workload label ({identity}); launcher registration not verified"
            )
        else:
            print(
                f"  Unidentified workload ({identity or 'no workload ID'}); no unique verified sandbox ID for this workload."
            )
        describe_resources("  Containers", map(container_description, containers))
        describe_resources(
            "  Volumes", (volume["Name"] for volume in volumes.get(identity, []))
        )

    for tag in sorted(tags):
        project = tag.split(":", 1)[-1]
        path = project_paths.get(project)
        owner = (
            f"{path.name} — launcher state: {path}"
            if path
            else "Unidentified sandbox (no verified project-to-state link)"
        )
        print(f"  {owner}; image tag: {tag}")


def check_workspace_removal(sandbox, workspace, delete_workspace):
    if sandbox.record.get("removal_phase") == "deleting_workspace":
        if not delete_workspace:
            raise ValueError(
                f"Workspace deletion already started. Retry remove {sandbox.name} --delete-workspace."
            )
    elif (
        sandbox.workload_id
        and not workspace
        and not sandbox.record.get("creation_requested")
    ):
        # A creation request may fail before OpenShell allocates the workspace.
        raise ValueError(
            f"Workspace of {sandbox.name} is missing. Check the Podman connection before retrying."
        )


def preview_removal(sandbox, delete_workspace):
    print(f"Removal preview for {sandbox.name}")
    print(f"  State directory: {sandbox.path}")
    services, gateway = removal_services(sandbox)
    containers, runtime, workspace = workload_resources(sandbox, sandbox.workload_id)
    try:
        check_removal_state(sandbox, services, gateway, containers, runtime)
        check_workspace_removal(sandbox, workspace, delete_workspace)
    except ValueError:
        describe_resources(
            "Verified launcher services left intact",
            map(container_description, services),
        )
        describe_resources(
            "Verified workload containers left intact",
            map(container_description, containers),
        )
        describe_resources("Verified runtime volumes left intact", runtime)
        describe_resources("Verified workspace volumes left intact", workspace)
        raise
    verify = needs_gateway_verification(sandbox, services, containers)
    unknown_workload = verify and not sandbox.workload_id
    if verify:
        action = "contact" if gateway["State"]["Running"] else "start"
        print(
            f"  Removal would {action} the gateway to verify workload ownership before stopping it."
            " This preview did not contact the gateway."
        )
    describe_resources(
        "Gateway and launcher services to stop/remove",
        map(container_description, services),
    )
    if unknown_workload:
        print(
            "  Workload containers, runtime volumes and workspace: not verified without querying the gateway (no registered workload ID)."
        )
        print(
            "  Removal would stop and remove any verified workload/runtime resources found there."
        )
        print(f"  Workspace if verified: {'remove' if delete_workspace else 'retain'}")
    else:
        describe_resources(
            "Workload containers to stop/remove",
            (
                container_description(container, stop_confirmed=sandbox.stop_confirmed)
                for container in containers
            ),
        )
        describe_resources("Runtime volumes to remove", runtime)
        describe_resources(
            f"Workspace volume to {'remove' if delete_workspace else 'retain'}",
            workspace,
        )
    forwards = forwarding.format_forwards(
        forwarding.load_forwards(sandbox, read_only=True)
    )
    describe_resources(
        "Recorded active forwards to stop", [forwards] if forwards else []
    )
    if (sandbox.path / browser_bridge.ACTIVE).exists():
        print("  Browser handoff service: signal it to stop")
    image_ref = workload_image_ref(sandbox)
    final_cleanup = delete_workspace or not sandbox.workload_id
    outcome = "remove" if final_cleanup else "retain"
    if unknown_workload and not delete_workspace:
        outcome = "retain if a workload is found; otherwise remove"
    print(f"  Registration and state directory: {outcome} ({sandbox.path})")
    if verified_image_tag(sandbox):
        print(f"  Per-sandbox image tag: {outcome} ({image_ref})")
    else:
        print("  Per-sandbox image tag: none found")


def remove(sandbox, delete_workspace, *, stop=None, sync_host_ssh=None):
    """Retire only this registered instance; leave a recoverable workspace by default."""
    services, gateway = removal_services(sandbox)
    containers, runtime, workspace = workload_resources(sandbox, sandbox.workload_id)
    check_removal_state(sandbox, services, gateway, containers, runtime)
    check_workspace_removal(sandbox, workspace, delete_workspace)
    if not sandbox.record.get("removal_phase"):
        if needs_gateway_verification(sandbox, services, containers):
            sandbox.gateway.start()
            if not sandbox.workload_id:
                names = sandbox.cli(
                    "sandbox", "list", "--names", capture=True, timeout=8
                ).stdout.splitlines()
                if names not in ([], [sandbox.id]):
                    raise ValueError(
                        f"Unexpected workloads in {sandbox.name}'s gateway; refusing removal."
                    )
                if names:
                    # metadata() also verifies the gateway's workload, so it is not repeated below.
                    identity = sandbox.metadata()["id"]
                    workload_resources(sandbox, identity)
                    sandbox.save(workload_id=identity)
                else:
                    sandbox.gateway.stop()
            else:
                sandbox.metadata()
            if sandbox.workload_id:
                if stop is None:
                    raise TypeError(
                        "remove() requires a stop callback when stopping a live workload."
                    )
                stop(sandbox)
            services, _ = removal_services(sandbox)
            containers, runtime, workspace = workload_resources(
                sandbox, sandbox.workload_id
            )
        require_stopped_resources(sandbox, containers)
        sandbox.save(removal_phase="runtime")
    workers.stop_all(sandbox, wait_seconds=2)
    forwarding.stop_forwards(sandbox)
    if not sandbox.runtime_removed:
        # Never force-remove: Podman refuses volumes used by any remaining container.
        require_stopped_resources(sandbox, containers)
        for container in containers:
            state.run("podman", "rm", container["Id"], timeout=30)
        if runtime and containers:
            remaining_containers, runtime, workspace = workload_resources(
                sandbox, sandbox.workload_id
            )
            if remaining_containers:
                raise ValueError(f"Workload containers remain for {sandbox.name}.")
        for volume in runtime:
            state.run("podman", "volume", "rm", volume, timeout=30)
        if sandbox.workload_id:
            # OpenShell creates these, one of them the workload's gateway token, and never removes them.
            state.run(
                "podman",
                "secret",
                "rm",
                "--ignore",
                *workload_secrets(sandbox.workload_id),
                capture=True,
                timeout=30,
            )
        for service in services:
            state.run("podman", "rm", "-f", "-v", service["Id"], timeout=60)
    # Never overwrite a pending workspace deletion on retry.
    if sandbox.record.get("removal_phase") in ("runtime", "retained"):
        sandbox.save(removal_phase="finalizing")
    final_cleanup = delete_workspace or not sandbox.workload_id
    if delete_workspace and sandbox.workload_id:
        containers, runtime, workspace = workload_resources(
            sandbox, sandbox.workload_id
        )
        if containers or runtime:
            raise ValueError(
                f"Runtime resources remain for {sandbox.name}; manual recovery required."
            )
        check_workspace_removal(sandbox, workspace, delete_workspace)
        if workspace:
            sandbox.save(removal_phase="deleting_workspace")
            state.run("podman", "volume", "rm", workspace[0], timeout=30)
    if final_cleanup and (image_ref := verified_image_tag(sandbox)):
        state.run("podman", "image", "rm", image_ref, timeout=30)
    # Keep lock inodes so in-flight commands and workers cannot acquire a new lock at the same path.
    retained = (
        {keyring.KEYRING_KEY, keyring.KEYRING_RESET} if not final_cleanup else set()
    )
    for path in sandbox.path.iterdir():
        if (
            path.name
            in {".sandbox-command.lock", sandbox.manifest.name}
            | workers.LOCKS
            | retained
        ):
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    # The guest SSH config is gone. Keep the name registered until its host copy is gone too.
    if sync_host_ssh is not None:
        try:
            sync_host_ssh(sandbox.root)
        except (OSError, ValueError) as error:
            raise ValueError(
                f"Windows SSH cleanup failed: {error}. {removal_retry(sandbox)}"
            ) from error
    if final_cleanup:
        # A trial keeps both registrations until finish_upgrade switches them together.
        if sandbox.side:
            return
        state.unregister(sandbox.root, sandbox)
        shutil.rmtree(sandbox.path)
        print(f"{sandbox.name} removed, including its workspace if present.")
        return
    sandbox.save(removal_phase="retained")
    print(
        f"{sandbox.name} removed; workspace retained. Use backup --name {sandbox.name} or remove {sandbox.name} --delete-workspace."
    )


def idle_workspace(sandbox):
    if sandbox.removal_in_progress:
        raise ValueError(removal_retry(sandbox))
    if not sandbox.workload_id:
        raise ValueError(f"Missing workload identity for {sandbox.name}.")
    # Exited containers are enough: a reboot or gateway failure leaves no recorded stop.
    services, gateway = removal_services(sandbox)
    require_stopped_resources(sandbox, services)
    containers, runtime, workspace = workload_resources(sandbox, sandbox.workload_id)
    require_stopped_resources(sandbox, containers)
    if sandbox.runtime_removed:
        check_removal_state(sandbox, services, gateway, containers, runtime)
    elif not containers_pruned(sandbox, services, containers) and (
        not gateway or not has_workload(containers)
    ):
        raise ValueError(
            missing_workload(sandbox)
            if gateway
            else f"Missing gateway for {sandbox.name}."
        )
    if len(workspace) != 1:
        raise ValueError(f"Expected one managed workspace volume for {sandbox.name}.")
    return workspace[0]
