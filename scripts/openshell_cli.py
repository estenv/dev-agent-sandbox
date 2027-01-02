"""Install the pinned OpenShell CLI for x86-64 Linux."""

import hashlib
import io
import platform
import sys
import tarfile
from http.client import IncompleteRead
from urllib.request import urlopen

import state

VERSION = "0.1.12"
TRIPLE = "x86_64-unknown-linux-musl"
SHA256 = "c7a405a031cd2900d04a6489980a01653b6adac003b821dba0d5cc0e46240b5d"


def check_platform():
    found = sys.platform, platform.machine()
    if found != ("linux", "x86_64"):
        raise ValueError(
            f"OpenShell CLI {VERSION} has no pinned release for {' '.join(found)}."
        )


def install(registry, destination):
    check_platform()
    archive_name = f"openshell-{TRIPLE}.tar.gz"
    url = f"https://github.com/ai-openshell/openshell/releases/download/v{VERSION}/{archive_name}"
    cache = registry / "cache"
    cache.mkdir(mode=0o700, exist_ok=True)
    archive_path = cache / f"openshell-{VERSION}-{TRIPLE}.tar.gz"
    try:
        archive = archive_path.read_bytes()
    except FileNotFoundError:
        archive = None
    if archive is None or hashlib.sha256(archive).hexdigest() != SHA256:
        try:
            with urlopen(url, timeout=30) as response:
                archive = response.read()
        except IncompleteRead as exc:
            raise ValueError(
                f"OpenShell CLI {VERSION} download was incomplete."
            ) from exc
        if hashlib.sha256(archive).hexdigest() != SHA256:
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
