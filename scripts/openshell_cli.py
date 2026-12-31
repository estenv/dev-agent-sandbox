"""Install the pinned OpenShell CLI for the host platform (Linux x86-64 or arm64, macOS arm64)."""

import hashlib
import io
import platform
import sys
import tarfile
from http.client import IncompleteRead
from urllib.request import urlopen

import state

VERSION = "0.1.12"
# (sys.platform, platform.machine()) -> (target triple, archive SHA-256)
RELEASES = {
    ("linux", "x86_64"): (
        "x86_64-unknown-linux-musl",
        "c7a405a031cd2900d04a6489980a01653b6adac003b821dba0d5cc0e46240b5d",
    ),
    ("linux", "aarch64"): (
        "aarch64-unknown-linux-musl",
        "8eb74835466f39ca82d053462441680704b858410eacc42a9d5d9b735ea9f6bd",
    ),
    ("darwin", "arm64"): (
        "aarch64-apple-darwin",
        "d0d13a5a7b8e7b6d9d2a51ea626325c5fbb4f061b01b822d45310346c2677041",
    ),
}


def release():
    key = (sys.platform, platform.machine())
    try:
        return RELEASES[key]
    except KeyError:
        if key == ("darwin", "x86_64"):
            raise ValueError(
                "Python is running as x86_64 (Rosetta or an Intel Mac). macOS support needs "
                "Apple Silicon and a native arm64 Python, such as Homebrew's in /opt/homebrew."
            ) from None
        raise ValueError(
            f"OpenShell CLI {VERSION} has no pinned release for {key[0]} {key[1]}."
        ) from None


def install(registry, destination):
    triple, sha256 = release()
    archive_name = f"openshell-{triple}.tar.gz"
    url = f"https://github.com/ai-openshell/openshell/releases/download/v{VERSION}/{archive_name}"
    cache = registry / "cache"
    cache.mkdir(mode=0o700, exist_ok=True)
    archive_path = cache / f"openshell-{VERSION}-{triple}.tar.gz"
    try:
        archive = archive_path.read_bytes()
    except FileNotFoundError:
        archive = None
    if archive is None or hashlib.sha256(archive).hexdigest() != sha256:
        try:
            with urlopen(url, timeout=30) as response:
                archive = response.read()
        except IncompleteRead as exc:
            raise ValueError(
                f"OpenShell CLI {VERSION} download was incomplete."
            ) from exc
        if hashlib.sha256(archive).hexdigest() != sha256:
            raise ValueError(
                f"OpenShell CLI {VERSION} archive checksum verification failed."
            )
        state.atomic_write(archive_path, archive)

    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as package:
        member = package.getmember("openshell")
        if not member.isfile():
            raise ValueError(
                f"OpenShell CLI {VERSION} archive lacks a regular openshell executable."
            )
        extracted = package.extractfile(member)
        if extracted is None:
            raise ValueError(
                f"OpenShell CLI {VERSION} archive lacks a regular openshell executable."
            )
        with extracted as binary:
            state.atomic_write(destination, binary.read(), mode=0o700)
