"""Host-side Podman gateway and isolated OpenShell client."""

import hashlib
import os
import re
import subprocess
import sys
import time
from contextlib import suppress

import state
from state import REPO, cli_env

GATEWAY_IMAGE = "quay.io/ai-openshell/gateway:0.1.12@sha256:c171c95261db6e0d9e245057f21b70896ac9c435d2bc383415914ee72fab3a8c"
GATEWAY_STATE = "/var/lib/openshell-gateway/state"  # Inside the gateway's own volume.
DEFAULT_IMAGE = "openshell-dev-sb-dev:local"
BASE_IMAGE = os.environ.get("DEV_SB_WORKLOAD_IMAGE") or DEFAULT_IMAGE
BUILD_LABEL = "openshell-dev-sb.build=true"


def inputs_tag():
    digest = hashlib.sha256()
    files = (REPO / "images/dev").rglob("*")
    for path in sorted(files, key=lambda p: os.fsencode(p.relative_to(REPO))):
        if "__pycache__" in path.parts or path.is_symlink() or not path.is_file():
            continue
        with path.open("rb") as stream:
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
        digest.update(
            checksum.encode() + b"  " + os.fsencode(path.relative_to(REPO)) + b"\n"
        )
    return f"{image_repository(BASE_IMAGE)}:inputs-{digest.hexdigest()[:16]}"


def image_repository(reference):
    return reference.rsplit(":", 1)[0] if ":" in reference.split("/")[-1] else reference


def podman_quiet(*args):
    return subprocess.run(
        ["podman", *args], check=False, capture_output=True, text=True, timeout=60
    )


def release_old_bases(tag, previous):
    """Drop stale input tags and the replaced base; Podman refuses images still in use."""
    try:
        _release_old_bases(tag, previous)
    except (subprocess.TimeoutExpired, OSError) as exc:
        print(f"Warning: could not clean up old base images: {exc}", file=sys.stderr)


def _release_old_bases(tag, previous):
    names = {image_repository(tag), "localhost/" + image_repository(tag)}
    listing = podman_quiet("images", "--format", "{{.Repository}}:{{.Tag}}")
    current = {tag, "localhost/" + tag}
    for line in listing.stdout.split() if listing.returncode == 0 else ():
        repository, _, name = line.rpartition(":")
        if (
            repository in names
            and re.fullmatch(r"inputs-[0-9a-f]{16}", name)
            and line not in current
        ):
            podman_quiet("image", "rm", "--", line)
    if previous:
        tags = podman_quiet(
            "image", "inspect", "--format", "{{len .RepoTags}}", "--", previous
        )
        if tags.returncode == 0 and tags.stdout.strip() == "0":
            podman_quiet("image", "rm", "--", previous)


def prepare_image(*, rebuild=False):
    # The second tag tracks inputs without invalidating cached layers.
    tag = inputs_tag()
    if not rebuild:
        result = subprocess.run(
            [
                "podman",
                "image",
                "inspect",
                "--format",
                "{{.Id}}",
                "--",
                tag,
                BASE_IMAGE,
            ],
            capture_output=True,
            check=False,
            timeout=15,
        )
        ids = result.stdout.split()
        if result.returncode == 0 and len(ids) == 2 and ids[0] == ids[1]:
            return
    known = podman_quiet("image", "inspect", "--format", "{{.Id}}", "--", BASE_IMAGE)
    previous = known.stdout.strip() if known.returncode == 0 else ""
    command = ["podman", "build"]
    if rebuild:
        command.append("--no-cache")
    command.extend(
        ["-t", BASE_IMAGE, "-t", tag, "-f", REPO / "images/dev/Dockerfile", REPO]
    )
    # Remote ADD downloads can fail transiently.
    for attempt in range(1, 4):
        result = subprocess.run(command, check=False)
        if result.returncode == 0:
            release_old_bases(tag, previous)
            return
        if attempt == 3 or result.returncode < 0:
            result.check_returncode()
        print(f"Image build failed, retrying ({attempt + 1}/3).", file=sys.stderr)
        time.sleep(5)


class Gateway:
    def __init__(self, sandbox, run=None):
        self.sandbox = sandbox
        self.run = run or state.run
        self.state = sandbox.path
        self.container = f"{sandbox.project}-gateway"
        self.config = self.state / "gateway.local.toml"
        self.client = self.state / "openshell"

    def _gateway_container(self):
        import inventory

        _, gateway = inventory.removal_services(self.sandbox)
        if not gateway:
            raise ValueError(inventory.missing_gateway(self.sandbox))
        return gateway

    def gateway_id(self):
        return self._gateway_container()["Id"]

    def wait_gateway(self, attempts=15):
        """The CLI has no request timeout, so bound each readiness probe."""
        output = ""
        for attempt in range(attempts):
            try:
                result = self.sandbox.cli(
                    "whoami", capture=True, check=False, timeout=5
                )
                output = (result.stdout + result.stderr).strip()
                if result.returncode == 0:
                    print(
                        f"Local gateway ready at https://127.0.0.1:{self.sandbox.record['port']}\n{output}"
                    )
                    return
            except subprocess.TimeoutExpired:
                output = "whoami did not respond within 5 seconds."
            if attempt + 1 < attempts:
                time.sleep(1)
        print(
            f"Gateway authentication/readiness failed for {self.sandbox.project}: {output}",
            file=sys.stderr,
        )
        with suppress(OSError, subprocess.SubprocessError):
            self.logs("--tail", "30", check=False, timeout=10, stdout=sys.stderr)
        raise ValueError(
            f"The {self.sandbox.name} gateway did not become ready. "
            f"For diagnostics, run {state.launcher()} logs {self.sandbox.name} --gateway."
        )

    def create(self, socket):
        if not socket:
            raise ValueError(f"Missing Podman socket for {self.container}.")
        if not os.access(self.client, os.X_OK):
            raise ValueError(f"Missing OpenShell CLI at {self.client}.")
        port = str(self.sandbox.record["port"])
        state_dir = self.state
        template = (REPO / "deploy/podman/gateway.local.toml").read_text(
            encoding="utf-8"
        )
        state.atomic_write(
            self.config,
            template.replace("17673", port).replace(DEFAULT_IMAGE, BASE_IMAGE),
        )
        image = os.environ.get("DEV_SB_GATEWAY_IMAGE") or GATEWAY_IMAGE
        # The gateway image runs as 1000:1000; map the host user to that UID/GID so state_dir
        # and the Podman socket remain accessible when the host user's UID is not 1000.
        common = [
            "--userns=keep-id:uid=1000,gid=1000",
            "--security-opt",
            "label=disable",
            "--label",
            f"openshell-dev-sb.project={self.sandbox.project}",
            "-e",
            f"HOME={state_dir}",
            "-v",
            f"{state_dir}:{state_dir}",
        ]
        self.run(
            "podman",
            "run",
            "--rm",
            *common,
            "--label",
            "openshell-dev-sb.service=init",
            image,
            "generate-certs",
            "--output-dir",
            state_dir / "tls",
            "--server-san",
            "127.0.0.1",
            stdout=subprocess.DEVNULL,
        )
        (state_dir / "data").mkdir(mode=0o700)
        self.run(
            "podman",
            "run",
            "-d",
            "--name",
            self.container,
            *common,
            "--label",
            "openshell-dev-sb.service=gateway",
            "-p",
            f"127.0.0.1:{port}:{port}",
            "-e",
            f"XDG_DATA_HOME={state_dir}/data",
            # Holds the driver's Unix socket, which must fit SUN_LEN; HOME paths can be too long.
            "-e",
            f"XDG_STATE_HOME={GATEWAY_STATE}",
            "-e",
            "OPENSHELL_GATEWAY_CONFIG=/etc/openshell/gateway.toml",
            "-e",
            "OPENSHELL_ENABLE_MTLS_AUTH=true",
            "-e",
            f"OPENSHELL_LOCAL_TLS_DIR={state_dir}/tls",
            "-e",
            "OPENSHELL_DB_URL=sqlite:/var/lib/openshell-gateway/gateway.db?mode=rwc",
            "-v",
            "/var/lib/openshell-gateway",
            "-v",
            f"{socket}:/var/run/podman.sock",
            "-v",
            f"{self.config}:/etc/openshell/gateway.toml:ro",
            image,
            "--bind-address",
            "0.0.0.0",
            "--port",
            port,
            stdout=subprocess.DEVNULL,
        )
        self.run(
            self.client,
            "gateway",
            "add",
            "--local",
            "--name",
            self.sandbox.project,
            f"https://127.0.0.1:{port}",
            env=cli_env(self.sandbox),
            timeout=30,
        )
        self.wait_gateway()

    def start(self):
        if not os.access(self.client, os.X_OK) or not self.config.is_file():
            raise ValueError(
                f"Gateway CLI or instance configuration is missing for {self.container}."
            )
        gateway = self._gateway_container()
        self.run("podman", "start", gateway["Id"], stdout=subprocess.DEVNULL)
        self.wait_gateway()
        return not gateway["State"]["Running"]

    def stop(self, **kwargs):
        self.run(
            "podman", "stop", self.gateway_id(), stdout=subprocess.DEVNULL, **kwargs
        )

    def logs(self, *args, **kwargs):
        self.run("podman", "logs", *args, self.gateway_id(), **kwargs)
