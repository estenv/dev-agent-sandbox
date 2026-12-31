"""Real registrations and upgrade pairs for launcher tests."""

import hashlib
import subprocess
import uuid

import state


def workload_identity(name):
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, name))


VALID_WORKLOAD_ID = workload_identity("alpha")


def completed(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def sandbox_id(name):
    """A stable test ID per name; the launcher generates random ones."""
    return hashlib.sha256(name.encode()).hexdigest()[:16]


def staged_sandbox(root, name, *, slot=0, **fields):
    box = state.Sandbox(root, sandbox_id(name), name)
    box.path.mkdir(parents=True)
    fields.setdefault("port", 24000 + slot)
    box.save(slot=slot, **fields)
    return box


def registered_sandbox(root, name, **fields):
    fields.setdefault("workload_id", workload_identity(name))
    box = staged_sandbox(root, name, **fields)
    state.publish(root, box)
    return box


def upgrade_pair(root, name="dev"):
    old = registered_sandbox(root, name)
    new = staged_sandbox(
        root,
        name + "-replacement",
        slot=1,
        workload_id=workload_identity(name + "-replacement"),
    )
    new.name = name
    state.publish(root, new, previous=old)
    return state.find(root, name + state.PREVIOUS), state.find(root, name)


def gateway_container(box, *, running=False, health=None):
    status = {
        "Running": running,
        "Status": "running" if running else "exited",
        "ExitCode": 0,
    }
    if health:
        status["Health"] = {"Status": health}
    # Recovery tests refer to the first gateway by its literal ID.
    identity = "gateway-id" if box.id == sandbox_id("one") else f"gateway-{box.id}"
    return {
        "Id": identity,
        "Name": f"{box.project}-gateway",
        "Config": {
            "Labels": {state.PROJECT_LABEL: box.project, state.SERVICE_LABEL: "gateway"}
        },
        "State": status,
        "Mounts": [
            {"Type": "bind", "Source": str(box.path), "Destination": str(box.path)}
        ],
    }


def workspace_volume(identity):
    return {
        "Name": f"openshell-sandbox-{identity}-workspace",
        "Driver": "local",
        "Labels": {state.WORKLOAD_LABEL: identity, state.WORKSPACE_LABEL: "default"},
    }


def workload_container(box):
    labels = {
        "openshell.managed": "true",
        "openshell.ai/isolation-role": "sandbox",
        state.WORKLOAD_LABEL: box.workload_id,
        state.SANDBOX_NAME_LABEL: box.id,
    }
    return {
        "Id": f"workload-{box.id}",
        "Config": {"Labels": labels},
        "State": {"Running": False},
        "Mounts": [
            {
                "Type": "volume",
                "Name": workspace_volume(box.workload_id)["Name"],
                "Destination": "/sandbox",
            }
        ],
    }
