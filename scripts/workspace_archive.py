"""Transfer stopped workspaces through isolated Podman helpers."""

import functools
import gzip
import re
import subprocess
import zlib


@functools.lru_cache(maxsize=1)
def _supports_nocreate():
    """Return False only when Podman is older than 5.8 (before -v ...:nocreate)."""
    result = subprocess.run(
        ["podman", "--version"], capture_output=True, text=True, check=False, timeout=8
    )
    match = re.search(r"\b(\d+)\.(\d+)\b", result.stdout or "")
    if not match:
        return True
    return (int(match.group(1)), int(match.group(2))) >= (5, 8)


def _volume_mount(volume, target, *, read_only=False):
    options = ["nocopy"]
    if _supports_nocreate():
        options.append("nocreate")
    else:
        subprocess.run(
            ["podman", "volume", "exists", "--", volume], check=True, timeout=8
        )
    if read_only:
        options.append("ro")
    return f"{volume}:{target}:{','.join(options)}"


def runner(image):
    if not isinstance(image, str) or not re.fullmatch(r"(sha256:)?[a-f0-9]{64}", image):
        raise ValueError("Missing or invalid workspace image ID.")
    info = subprocess.run(
        [
            "podman",
            "image",
            "inspect",
            "--format",
            "{{.Id}} {{.Config.User}}",
            "--",
            image,
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=8,
    ).stdout.strip()
    actual, _, user = info.partition(" ")
    if actual.removeprefix("sha256:") != image.removeprefix("sha256:"):
        raise ValueError("Workspace image identity changed.")
    if not re.fullmatch(r"[1-9][0-9]*:[1-9][0-9]*", user):
        raise ValueError("Expected numeric non-root UID:GID for the workspace image.")
    return [
        "podman",
        "run",
        "--rm",
        "--pull=never",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--security-opt",
        "label=disable",
        "--user",
        user,
    ]


def verify_stream(stream):
    stream.seek(0)
    try:
        with gzip.GzipFile(fileobj=stream, mode="rb") as data:
            if not data.read(1):
                raise ValueError("Empty workspace archive.")
            while data.read(1024 * 1024):
                pass
    except (gzip.BadGzipFile, EOFError, zlib.error) as error:
        raise ValueError("Corrupt workspace archive.") from error
    stream.seek(0)


def backup(command, image, volume, stream):
    subprocess.run(
        [
            *command,
            "-v",
            _volume_mount(volume, "/workspace", read_only=True),
            "--entrypoint",
            "/bin/tar",
            image,
            "--create",
            "--gzip",
            "--file=-",
            "--directory=/workspace",
            ".",
        ],
        stdout=stream,
        check=True,
    )
    verify_stream(stream)


# Both writers hold the lock through the empty check and the complete transfer.
WRITE = """
exec 9</workspace
flock --exclusive --nonblock 9 || { echo 'Workspace is busy.' >&2; exit 1; }
entry=$(find /workspace -mindepth 1 -maxdepth 1 -print -quit)
if [ -n "$entry" ]; then
    echo 'Expected an empty destination workspace.' >&2
    exit 1
fi
"""

RESTORE = """
staging=$(mktemp -d /workspace/.openshell-restore.XXXXXXXX)
trap 'rm -rf -- "$staging"' EXIT
umask 000
tar --extract --gzip --file=- --directory="$staging" --no-same-owner --delay-directory-restore -- .
find "$staging" -mindepth 1 -maxdepth 1 -exec mv --no-clobber -t /workspace -- {} +
remaining=$(find "$staging" -mindepth 1 -maxdepth 1 -print -quit)
test -z "$remaining"
"""


def write(command, image, destination, *, source=None, stream=None):
    args = [*command, "-v", _volume_mount(destination, "/workspace")]
    if source is not None:
        args.extend(["-v", _volume_mount(source, "/src", read_only=True)])
        script = "cp -a --reflink=auto /src/. /workspace/"
    else:
        args.append("-i")
        script = RESTORE
    subprocess.run(
        [*args, "--entrypoint", "/bin/sh", image, "-eu", "-c", WRITE + script],
        stdin=stream,
        check=True,
    )
