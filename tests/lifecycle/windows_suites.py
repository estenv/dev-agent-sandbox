"""Run live.sh in the dedicated Podman machine from a copy of the Windows checkout.

Started by live-windows-full.ps1. The copy has LF line endings and Linux file modes, and avoids
slow access to the Windows drive. It is kept while failed runs have retained test state, which refers to it.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
import windows_guest

DISTRO = "podman-openshell-dev-sb"
PACKAGES = {"jq": "jq", "script": "util-linux-script"}


def main(argv):
    if os.environ.get("WSL_DISTRO_NAME") != DISTRO:
        sys.exit(f"Run this only in {DISTRO}, through live-windows-full.ps1.")
    missing = [
        package for command, package in PACKAGES.items() if not shutil.which(command)
    ]
    if missing:
        sys.exit(
            "The suites need extra tools in the Podman machine. Install them from PowerShell with:\n"
            f"  wsl -d {DISTRO} -u root dnf install -y {' '.join(missing)}"
        )
    os.umask(0o077)
    # /tmp is limited by memory, so keep workspace archives and other test state on disk.
    base = Path.home() / ".cache/openshell-dev-sb-tests"
    base.mkdir(parents=True, exist_ok=True)
    cast(Any, windows_guest).STAGED_DIRS = (*windows_guest.STAGED_DIRS, "tests")
    checkout = windows_guest.stage(REPO, base)
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("CONTAINER_CONNECTION", "CONTAINER_HOST")
    }
    result = subprocess.run(
        ["bash", "tests/lifecycle/live.sh", *argv],
        cwd=checkout,
        stdin=subprocess.DEVNULL,
        env=env | {"TMPDIR": str(base)},
        check=False,
    ).returncode
    if not any(base.glob("openshell-*")):
        shutil.rmtree(checkout)
    return result


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
