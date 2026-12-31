"""Native macOS checks with the real `podman machine`, OpenShell CLI and Bash 3.2.

For a disposable Mac that cannot run virtual machines, such as a GitHub-hosted runner: the
Podman machine is created but never boots; run.sh covers a sandbox. The checks create and
delete the dedicated machine, so they refuse to run outside GitHub Actions.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

if sys.platform != "darwin" or os.environ.get("GITHUB_ACTIONS") != "true":
    sys.exit("host.py changes the Mac it runs on; it only runs in GitHub Actions.")

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "scripts"), str(REPO / "tests/lifecycle")]
import creation_options
import openshell_cli
import sandbox as launcher
import state
from sandbox_fixtures import registered_sandbox


def run(*args, **kwargs):
    kwargs.setdefault("timeout", 60)
    check = kwargs.pop("check", False)
    return subprocess.run(
        args,
        check=check,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        **kwargs,
    )


class HostTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name).resolve()
        self.root = self.tmp / "state"
        self.root.mkdir(mode=0o700)
        (self.tmp / "bin").mkdir()
        (self.tmp / "bin/sandbox").symlink_to(REPO / "sandbox")
        (self.tmp / "other dir").mkdir()
        self.env = {**os.environ, "DEV_SB_STATE": str(self.root)}

    def sandbox(self, *args, path=None, timeout=60):
        """The launcher as a user runs it: a symlink on PATH, the system Bash, another directory."""
        path = f"{self.tmp / 'bin'}:{path or os.environ['PATH']}"
        result = run(
            "/bin/bash",
            "-c",
            'sandbox "$@"',
            "bash",
            *args,
            cwd=self.tmp / "other dir",
            env={**self.env, "PATH": path},
            timeout=timeout,
        )
        result.output = result.stdout + result.stderr
        print(
            f"\n$ sandbox {' '.join(args)}  [exit {result.returncode}]\n{result.output.rstrip()}",
            flush=True,
        )
        return result

    def test_shim_under_system_bash(self):
        self.assertIn("version 3.2", run("/usr/bin/env", "bash", "--version").stdout)
        self.assertIn("usage: sandbox COMMAND", self.sandbox("--help").stdout)
        direct = run("/bin/bash", str(REPO / "sandbox"), "--help", cwd="/")
        self.assertIn(f"usage: {REPO / 'sandbox'} COMMAND", direct.stdout)
        # Apple's python3 is too old; a Mac without Homebrew Python must say so.
        old = self.sandbox("status", path="/usr/bin:/bin")
        self.assertNotEqual(old.returncode, 0)
        self.assertIn("Python 3.11 or later is required", old.stderr)

    def test_pinned_openshell_cli_runs(self):
        binary = self.tmp / "openshell"
        openshell_cli.install(self.root, binary)
        version = run(str(binary), "--version")
        self.assertEqual(
            (version.returncode, version.stdout.split()),
            (0, ["openshell", openshell_cli.VERSION]),
            version.stderr,
        )
        # Apple Silicon kills unsigned code, and Gatekeeper blocks quarantined ad hoc signatures.
        self.assertEqual(
            run("codesign", "--verify", "--strict", str(binary)).returncode, 0
        )
        self.assertNotIn("com.apple.quarantine", run("xattr", str(binary)).stdout)
        # Creation starts by linting the composed policy with this CLI, before a gateway exists.
        box = registered_sandbox(self.root, "dev")
        shutil.copy(binary, box.path / "openshell")
        definitions = creation_options.discover()
        with state.staged_policy(
            box, creation_options.make_plan(definitions, list(definitions))["policy"]
        ):
            pass

    def test_machine_is_created_rootless_and_only_the_boot_fails(self):
        self.assertEqual(
            run("sysctl", "-n", "kern.hv_support").stdout.strip(),
            "0",
            "This Mac can boot the machine: run the live suites on it instead.",
        )
        self.assert_no_machine()
        self.addCleanup(
            self.assert_no_machine
        )  # Runs last: later suites replace this machine.
        self.check_read_only("does not exist yet")
        self.assert_no_machine()

        # The user's own default connection must survive.
        run(
            "podman",
            "system",
            "connection",
            "add",
            "--default",
            "mine",
            "ssh://me@127.0.0.1:1/run/podman.sock",
            check=True,
        )
        self.addCleanup(run, "podman", "system", "connection", "rm", "mine")
        self.addCleanup(
            run,
            "podman",
            "machine",
            "rm",
            "--force",
            launcher.MACHINE,
            env={**os.environ, "CONTAINERS_MACHINE_PROVIDER": "libkrun"},
        )
        created = self.sandbox("create", "dev", "--no-defaults", timeout=240)
        self.assertNotEqual(created.returncode, 0)
        self.assertIn("Machine init complete", created.stdout)
        self.assertIn(f'Starting machine "{launcher.MACHINE}"', created.stdout)
        self.assertIn("krunkit exited unexpectedly", created.stderr)

        machine = launcher._inspect_machine(required=True)
        self.assertIs(machine["Rootful"], False)
        self.assertEqual(
            (machine["State"], machine["SSHConfig"]["RemoteUsername"]),
            ("stopped", "core"),
        )
        self.assertEqual(
            machine["Resources"]["Memory"],
            int(run("sysctl", "-n", "hw.memsize").stdout) // 2**21,
        )
        self.assertTrue(machine["ConfigDir"]["Path"].endswith("/libkrun"))
        connections = json.loads(
            run("podman", "system", "connection", "list", "--format", "json").stdout
        )
        self.assertEqual([c["Name"] for c in connections if c["Default"]], ["mine"])
        self.assertIn(launcher.MACHINE, [c["Name"] for c in connections])

        # Podman hides why krunkit exited. The same krunkit fails on its own for lack of a hypervisor.
        disk = self.tmp / "disk.raw"
        with disk.open("wb") as file:
            file.truncate(2**26)
        krunkit = run(
            "krunkit",
            "--cpus",
            "1",
            "--memory",
            "512",
            "--restful-uri",
            "none://",
            "--bootloader",
            f"efi,variable-store={self.tmp / 'efi'},create",
            "--device",
            f"virtio-blk,path={disk}",
        )
        self.assertNotEqual(krunkit.returncode, 0)
        self.assertIn(
            "Building the microVM failed: Internal(Vm(VmSetup(",
            krunkit.stdout + krunkit.stderr,
        )

        self.check_read_only("is stopped")
        self.assertEqual(launcher._inspect_machine(required=True)["State"], "stopped")

    def assert_no_machine(self):
        for command in ("machine", "system connection"):
            listing = run(
                "podman",
                *command.split(),
                "list",
                "--format",
                "json",
                env={**os.environ, "CONTAINERS_MACHINE_PROVIDER": "libkrun"},
                check=True,
            )
            self.assertFalse(json.loads(listing.stdout or "[]"), command)

    def check_read_only(self, reason):
        """Inspection explains the machine's state and leaves it alone; the caller checks the machine."""
        self.assertEqual(self.sandbox("status").returncode, 0)
        stop = self.sandbox("stop", "--machine")
        self.assertEqual(
            (stop.returncode, stop.output.strip()),
            (0, f"The {launcher.MACHINE} Podman machine is not running."),
        )
        box = registered_sandbox(self.root, "dev", creation_plan={"options": []})
        try:
            for args in (
                ["status", "--details"],
                ["disk"],
                ["disk", "--cleanup"],
                ["logs"],
                ["forward", "--list"],
                ["serve"],
                ["keyring", "status"],
                ["policy", "get"],
                ["remove", "--dry-run"],
            ):
                with self.subTest(args=args):
                    result = self.sandbox(*args)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(reason, result.stderr)
            status = self.sandbox("status")
            self.assertEqual(status.returncode, 0)
            self.assertIn("dev  gateway=unreachable  workload=unknown", status.stdout)
            self.assertIn(reason, status.stderr)
        finally:
            shutil.rmtree(box.path)
            state.unregister(self.root, box)


if __name__ == "__main__":
    unittest.main(verbosity=2)
