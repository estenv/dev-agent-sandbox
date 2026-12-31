"""Run the live suites in sequence with the launcher's Podman environment.

sandbox.check_prerequisites() selects (and on macOS starts) the Podman machine and sets
CONTAINER_CONNECTION/CONTAINERS_MACHINE_PROVIDER in this process; the suites inherit it, so
the light build and the full suites' direct podman calls use the same connection.
"""

import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "scripts"))
import sandbox

SUITES = {
    "light": "run-light.sh",
    "core": "run.sh",
    "modules": "run-modules.sh",
    "keyring": "run-keyring.sh",
    "upgrade": "run-upgrade.sh",
}


def main(argv):
    profile = argv[0] if argv else "light"
    if (profile != "full" and profile not in SUITES) or (
        argv[1:] and profile != "modules"
    ):
        print(
            f"Usage: live.sh [{'|'.join(SUITES)}|full] (modules accepts MODULE...)",
            file=sys.stderr,
        )
        return 1
    suites = list(SUITES) if profile == "full" else [profile]
    try:
        interactive = bool({"core", "keyring"}.intersection(suites))
        commands = ["jq"]
        if interactive:
            commands.append("script")
        for command in commands:
            if not shutil.which(command):
                raise ValueError(f"Missing command: {command}")
        if interactive:
            version = subprocess.run(
                ["script", "--version"], check=False, capture_output=True, text=True
            )
            if "util-linux" not in version.stdout:
                raise ValueError("Put util-linux script on PATH.")
        sandbox.drop_windows_path()
        sandbox.check_prerequisites()
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print(f"live {profile}: {error}", file=sys.stderr)
        return 1
    inconclusive, failed = False, []
    for suite in suites:
        print(f"== live {profile}: {suite}", flush=True)
        result = subprocess.run(
            ["bash", str(HERE / SUITES[suite]), *argv[1:]], check=False
        ).returncode
        if suite == "light" and result == 2:
            print("live light: inconclusive probes", file=sys.stderr)
            inconclusive = True
        elif result != 0:
            print(f"live {profile}: {suite} failed (exit {result})", file=sys.stderr)
            failed.append(suite)
        else:
            print(f"live {suite}: passed", flush=True)
    if failed:
        if len(suites) > 1:
            print(
                f"live {profile}: failed suites: {', '.join(failed)}", file=sys.stderr
            )
        return 1
    if inconclusive:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
