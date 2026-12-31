"""Stand in for `podman machine` on hosted Mac runners, which cannot nest virtualization.

Boots Podman's own machine image under QEMU's software emulation, behind the gvproxy that
Homebrew's podman ships, so port publishing and the Podman connection work as in a real machine.
$HOME is shared over 9p at the same path. bin/podman routes `podman machine` here.

`prepare` boots a fresh image, pulls the runtime images and saves the disk with a snapshot of
the running VM. `init` clones that disk and the first `start` resumes the snapshot, so only
`prepare` and a restart pay for an emulated boot. `key` prints the cache key of the saved disk.
"""

import hashlib
import inspect
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen

NAME = "openshell-dev-sb"
REPO = Path(__file__).resolve().parents[2]
HOME = Path.home().resolve()
CACHE = (
    HOME / ".cache/openshell-macos-vm"
)  # prepared disk and SSH key; kept by actions/cache
RUN = (
    HOME / ".cache/openshell-macos-vm-run"
)  # the machine itself; short, for Unix socket paths
BREW = Path("/opt/homebrew")
KEY = CACHE / "key"
PORT = "2222"
SNAPSHOT = "ready"
SOCKET = f"/run/user/{os.getuid()}/podman/podman.sock"
LOG_START = time.monotonic()


def log(message):
    print(
        f"[vm {time.monotonic() - LOG_START:6.1f}s] {message}",
        file=sys.stderr,
        flush=True,
    )


def run(*args, **kwargs):
    check = kwargs.pop("check", True)
    return subprocess.run([str(a) for a in args], check=check, **kwargs)


def ssh(command, **kwargs):
    return run(
        "ssh",
        "-i",
        KEY,
        "-p",
        PORT,
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "LogLevel=ERROR",
        "-o",
        "ConnectTimeout=5",
        "core@127.0.0.1",
        command,
        **kwargs,
    )


def download_image(target):
    """Fetch the image that this Podman would use for a QEMU machine.

    Like Podman, follow the version tag: Quay soon deletes the untagged builds a pin would name.
    """
    version = run(
        BREW / "bin/podman", "--version", capture_output=True, text=True
    ).stdout.split()[-1]
    tag = ".".join(version.split(".")[:2])
    base = "https://quay.io/v2/podman/machine-os"
    accept = "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json"

    def manifest(reference):
        with urlopen(
            Request(f"{base}/manifests/{reference}", headers={"Accept": accept}),
            timeout=60,
        ) as response:
            return json.load(response)

    index = manifest(tag)
    entry = next(
        m
        for m in index["manifests"]
        if m.get("annotations", {}).get("disktype") == "qemu"
        and m["platform"]["architecture"] in ("arm64", "aarch64")
    )
    layer = manifest(entry["digest"])["layers"][0]
    log(
        f"podman {version}, machine-os {tag} {entry['digest']}, layer {layer['digest']} {layer['size'] >> 20} MiB"
    )
    packed = target.with_suffix(".zst")
    run(
        "curl", "-fsSL", "--retry", "3", "-o", packed, f"{base}/blobs/{layer['digest']}"
    )
    with packed.open("rb") as stream:
        if (
            "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
            != layer["digest"]
        ):
            sys.exit("machine image checksum mismatch")
    run("zstd", "-dqf", "--rm", packed, "-o", target)


def ignition():
    """The parts of Podman's own machine ignition config that apply under QEMU."""

    def file(path, content):
        return {
            "path": path,
            "mode": 0o644,
            "overwrite": True,
            "contents": {"source": "data:," + quote(content)},
        }

    key = KEY.with_suffix(".pub").read_text().strip()
    mask = [
        "zincati.service",
        "rpm-ostree-countme.timer",
        "fwupd.service",
        "systemd-homed.service",
        "coreos-check-ssh-keys.service",
        "man-db-cache-update.service",
        "raid-check.timer",
        "fstrim.timer",
        "NetworkManager-wait-online.service",
    ]
    return {
        "ignition": {"version": "3.2.0"},
        "passwd": {
            "users": [{"name": "core", "uid": os.getuid(), "sshAuthorizedKeys": [key]}]
        },
        "storage": {
            "files": [
                file(
                    "/etc/containers/podman-machine", "qemu\n"
                ),  # publish ports through gvproxy
                file("/var/lib/systemd/linger/core", ""),
                file("/etc/subuid", "core:100000:1000000\n"),
                file("/etc/subgid", "core:100000:1000000\n"),
                file(
                    "/etc/systemd/system/user@.service.d/delegate.conf",
                    "[Service]\nDelegate=memory pids cpu io\n",
                ),
            ],
            "links": [
                {
                    "path": "/etc/systemd/user/sockets.target.wants/podman.socket",
                    "target": "/usr/lib/systemd/user/podman.socket",
                }
            ],
        },
        "systemd": {"units": [{"name": name, "mask": True} for name in mask]},
    }


def pid(name):
    try:
        value = int((RUN / f"{name}.pid").read_text())
        try:
            os.waitpid(value, os.WNOHANG)  # Reap it when this process started it.
        except ChildProcessError:
            pass
        os.kill(value, 0)
        return value
    except (OSError, ValueError):
        return None


def spawn(name, *args):
    with (RUN / f"{name}.log").open("ab") as output:
        process = subprocess.Popen(
            [str(a) for a in args],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=output,
            start_new_session=True,
        )
    (RUN / f"{name}.pid").write_text(str(process.pid))


def monitor(command, timeout=300):
    """Run one QEMU monitor command and return its output."""
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(timeout)
        client.connect(str(RUN / "mon.sock"))

        def read():
            data = b""
            while not data.endswith(b"(qemu) "):
                chunk = client.recv(65536)
                if not chunk:
                    break
                data += chunk
            return data.decode(errors="replace")

        read()
        client.sendall(command.encode() + b"\n")
        return read()


def boot(*, resume):
    for stale in ("net.sock", "mon.sock"):
        (RUN / stale).unlink(missing_ok=True)
    spawn(
        "gvproxy",
        BREW / "opt/podman/libexec/podman/gvproxy",
        "-mtu",
        "1500",
        "-ssh-port",
        PORT,
        "-listen-qemu",
        f"unix://{RUN}/net.sock",
    )
    for _ in range(100):
        if (RUN / "net.sock").exists():
            break
        time.sleep(0.1)
    memory = os.environ.get("VM_MEMORY", "4096")
    spawn(
        "qemu",
        BREW / "bin/qemu-system-aarch64",
        "-machine",
        "virt,gic-version=3",
        "-accel",
        "tcg,thread=multi,tb-size=1024",
        "-cpu",
        "cortex-a76",
        "-smp",
        "4",
        "-m",
        memory,
        "-bios",
        BREW / "share/qemu/edk2-aarch64-code.fd",
        "-display",
        "none",
        "-drive",
        f"if=virtio,format=qcow2,cache=unsafe,discard=unmap,file={RUN}/disk.qcow2",
        "-netdev",
        f"stream,id=net,server=off,addr.type=unix,addr.path={RUN}/net.sock",
        "-device",
        "virtio-net-pci,netdev=net,mac=5a:94:ef:e4:0c:ee",  # gvproxy's fixed lease
        "-virtfs",
        f"local,path={HOME},mount_tag=home,security_model=none,multidevs=remap",
        "-fw_cfg",
        f"name=opt/com.coreos/config,file={CACHE}/config.ign",
        "-monitor",
        f"unix:{RUN}/mon.sock,server,nowait",
        "-serial",
        f"file:{RUN}/console.log",
        *(["-loadvm", SNAPSHOT] if resume else []),
    )
    deadline = time.monotonic() + (120 if resume else 600)
    while ssh("true", check=False, capture_output=True).returncode:
        if not pid("qemu") or time.monotonic() > deadline:
            for name in ("qemu.log", "gvproxy.log", "console.log"):
                path = RUN / name
                print(
                    f"--- {name}\n{path.read_text(errors='replace')[-4000:] if path.exists() else ''}",
                    file=sys.stderr,
                )
            sys.exit("The emulated machine did not accept SSH.")
        time.sleep(1)
    log(f"SSH is up (resume={resume})")
    ssh(
        f"sudo date -u -s @{int(time.time())} >/dev/null"
    )  # a snapshot resumes in the past


def shutdown():
    if pid("qemu"):
        ssh("sudo systemctl poweroff", check=False, capture_output=True)
        for _ in range(120):
            if not pid("qemu"):
                break
            time.sleep(1)
    halt()


def halt():
    for name in ("qemu", "gvproxy"):
        if process := pid(name):
            os.kill(process, signal.SIGTERM)
            for _ in range(100):
                if not pid(name):
                    break
                time.sleep(0.1)


def runtime_images():
    """The pinned images that the launcher and the light suite use."""
    source = "".join(
        (REPO / path).read_text()
        for path in (
            "scripts/gateway.py",
            "deploy/podman/gateway.local.toml",
            "images/dev/Dockerfile",
        )
    )
    return re.findall(
        r"(?:quay\.io/ai-openshell/|docker\.io/library/ubuntu:)[^\s\"]*@sha256:[0-9a-f]{64}",
        source,
    )


def cache_key():
    """Everything that shapes the saved disk; a snapshot also needs the QEMU that wrote it."""
    parts = [
        inspect.getsource(step) for step in (download_image, ignition, boot, prepare)
    ]
    parts += [
        str(HOME),
        (REPO / "tests/lifecycle/synthetic/Dockerfile").read_text(),
        *runtime_images(),
    ]
    for command in ("qemu-system-aarch64", "podman"):
        parts.append(
            run(
                BREW / "bin" / command, "--version", capture_output=True, text=True
            ).stdout
        )
    return "macos-vm-" + hashlib.sha256("\0".join(parts).encode()).hexdigest()[:20]


def prepare():
    for directory in (CACHE, RUN):
        directory.mkdir(parents=True, exist_ok=True)
    if not KEY.exists():
        run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", KEY)
    (CACHE / "config.ign").write_text(json.dumps(ignition()))
    disk = RUN / "disk.qcow2"
    download_image(disk)
    log("image downloaded")
    run(BREW / "bin/qemu-img", "resize", "-q", disk, "60G")
    boot(resume=False)
    ssh(
        f"until [ -S {SOCKET} ]; do sleep 1; done; systemd-analyze time; uname -r; cat /sys/kernel/security/lsm; echo"
    )
    for image in runtime_images():
        ssh(f"podman pull -q {shlex.quote(image)}")
        log(f"pulled {image}")
    context = REPO / "tests/lifecycle/synthetic"
    base = next(image for image in runtime_images() if "library/ubuntu" in image)
    archive = run(
        "tar",
        "-C",
        context,
        "-cf",
        "-",
        ".",
        capture_output=True,
        env={**os.environ, "COPYFILE_DISABLE": "1"},
    ).stdout
    ssh(
        f"podman build --layers -q --build-arg BASE_IMAGE={shlex.quote(base)} -",
        input=archive,
    )
    log("light image built")
    ssh(
        "sync; echo 3 | sudo tee /proc/sys/vm/drop_caches >/dev/null; sudo fstrim -a",
        check=False,
    )
    monitor(f"savevm {SNAPSHOT}")
    if SNAPSHOT not in monitor("info snapshots").split("List of snapshots", 1)[-1]:
        sys.exit("QEMU did not save the snapshot.")
    log("snapshot saved")
    halt()
    disk.replace(CACHE / "disk.qcow2")


def machine_state():
    if not (RUN / "disk.qcow2").exists():
        return None
    return "running" if pid("qemu") else "stopped"


def machine_start():
    fresh = RUN / "fresh"
    boot(resume=fresh.exists())
    fresh.unlink(missing_ok=True)
    # As Podman does for its own mounts: the root of an OSTree system is immutable.
    ssh(
        f"sudo sh -ec 'chattr -i /; mkdir -p {HOME}; chattr +i /; mount -t 9p -o trans=virtio,version=9p2000.L,"
        f"msize=524288,context=system_u:object_r:nfs_t:s0 home {HOME}'"
    )
    ssh(f"until [ -S {SOCKET} ]; do sleep 1; done")
    log("machine started")


def main(argv):
    action = argv[0]
    names = [arg for arg in argv[1:] if arg == NAME]
    if action == "key":
        print(cache_key())
    elif action == "prepare":
        prepare()
    elif action == "list":
        print(
            json.dumps(
                [{"Name": NAME, "Running": machine_state() == "running"}]
                if machine_state()
                else []
            )
        )
    elif action == "ssh":
        return ssh(" ".join(argv[argv.index(NAME) + 1 :]), check=False).returncode
    elif not names:
        sys.exit(f"tests/macos supports only the {NAME} machine: {argv}")
    elif action == "inspect":
        if not machine_state():
            print(f"Error: {NAME}: VM does not exist", file=sys.stderr)
            return 125
        print(
            json.dumps(
                [
                    {
                        "Name": NAME,
                        "State": machine_state(),
                        "Rootful": False,
                        "SSHConfig": {
                            "RemoteUsername": "core",
                            "Port": int(PORT),
                            "IdentityPath": str(KEY),
                        },
                    }
                ]
            )
        )
    elif action == "init":
        RUN.mkdir(parents=True, exist_ok=True)
        run("cp", "-c", CACHE / "disk.qcow2", RUN / "disk.qcow2")  # an APFS clone
        (RUN / "fresh").touch()
        run(
            BREW / "bin/podman",
            "system",
            "connection",
            "add",
            "--identity",
            KEY,
            NAME,
            f"ssh://core@127.0.0.1:{PORT}{SOCKET}",
        )
    elif action == "start":
        machine_start()
    elif action == "stop":
        shutdown()
    else:
        sys.exit(f"Unsupported: podman machine {action}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
