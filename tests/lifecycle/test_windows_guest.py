import base64
import fcntl
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path, PureWindowsPath
from typing import ClassVar
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import browser_bridge
import inventory
import keyring
import sandbox
import state
import windows_guest
from sandbox_fixtures import completed, registered_sandbox, staged_sandbox

SSH_KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
)
SSH_FINGERPRINT = "SHA256:" + base64.b64encode(
    hashlib.sha256(base64.b64decode(SSH_KEY.split()[1])).digest()
).decode().rstrip("=")


def cache_ssh_key(box):
    (box.path / "ssh_known_hosts").write_text(f"openshell-{box.id}.default {SSH_KEY}\n")


class WindowsHandoffTests(unittest.TestCase):
    def test_setup_and_help(self):
        with (
            mock.patch.object(sandbox, "check_prerequisites") as check,
            mock.patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            for flag in ("-h", "--help"):
                windows_guest.dispatch(sandbox, {"args": ["setup", flag]})
            check.assert_not_called()
            self.assertEqual(out.getvalue().count(r"Usage: .\sandbox.ps1 setup"), 2)
            windows_guest.dispatch(sandbox, {"args": ["setup"]})
            check.assert_called_once_with()
            self.assertIn("machine is ready", out.getvalue())

    def running_request(self, *args):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(directory)
        self.enterContext(
            mock.patch.dict(os.environ, DEV_SB_STATE=directory, DEV_SB_WINDOWS="1")
        )
        self.enterContext(mock.patch.object(sys, "argv", sys.argv.copy()))
        self.enterContext(mock.patch.object(os, "umask"))
        self.enterContext(mock.patch.object(browser_bridge, "windows_targets", set()))
        self.enterContext(mock.patch("builtins.print"))
        self.enterContext(
            mock.patch.object(
                inventory, "observed_status", return_value=("running", "running")
            )
        )
        self.enterContext(mock.patch.object(state, "reserve_host_services"))
        for operation in ("require_local_podman", "stop", "start"):
            self.enterContext(mock.patch.object(sandbox, operation))
        box = registered_sandbox(root, "other", slot=1, workload_id=None)
        registered_sandbox(root, "dev", slot=2, workload_id=None)
        (box.path / browser_bridge.ENABLED).touch()
        response = root / "response"
        request = {
            "args": list(args),
            "cwd": "C:/",
            "ssh_dir": str(root / "ssh"),
            "response": str(response),
            "browser_helper": "helper.ps1",
        }
        return box, request, response

    def test_resume_returns_default_name_without_browser_targets(self):
        _, request, response = self.running_request("_resume")
        with mock.patch.object(sandbox, "resume", return_value=False):
            windows_guest.dispatch(sandbox, request)
        self.assertEqual(
            json.loads(response.read_text()),
            {"resolved_name": "dev", "browser_ids": []},
        )

    def test_keyring_restart_targets_nondefault_sandbox_by_id(self):
        box, request, response = self.running_request(
            "keyring", "reset", "--name", "other", "--confirm"
        )
        with mock.patch.object(keyring, "reset"):
            windows_guest.dispatch(sandbox, request)
        (identity,) = json.loads(response.read_text())["browser_ids"]
        self.assertEqual(identity, box.id)
        with (
            mock.patch.object(
                browser_bridge,
                "start_session",
                side_effect=lambda box, *_: browser_bridge.stop_sandbox_bridge(
                    box.path
                ),
            ) as session,
            mock.patch.object(browser_bridge.WindowsDesktop, "check"),
        ):
            windows_guest.dispatch(
                sandbox, dict(request, args=["_browser-service", identity])
            )
            self.assertEqual(session.call_args.args[0].path, box.path)

    def test_recovery_and_start_both_reach_windows(self):
        box, request, response = self.running_request("start", "other")
        root = response.parent
        peer = state.find(root, "dev")
        (peer.path / browser_bridge.ENABLED).touch()
        unpublished = staged_sandbox(
            root, "dev-replacement", slot=3, creation_requested=False
        )
        unpublished.name = "dev"
        sandbox.record_attempt(root, unpublished, peer, restart=True)
        with (
            mock.patch.object(inventory, "podman_containers", return_value=[]),
            mock.patch.object(inventory, "workload_image_tags", return_value=set()),
        ):
            windows_guest.dispatch(sandbox, request)
        self.assertCountEqual(
            json.loads(response.read_text())["browser_ids"], [box.id, peer.id]
        )

    def test_backup_resumes_named_source_even_when_archive_write_fails(self):
        box, request, response = self.running_request("backup", "--name", "other")
        archive = response.with_name("backup")
        request["args"].append(str(archive))
        with (
            mock.patch.object(
                sandbox, "workspace_archive", side_effect=OSError("disk full")
            ),
            self.assertRaisesRegex(SystemExit, "disk full"),
        ):
            windows_guest.dispatch(sandbox, request)
        self.assertFalse(archive.exists())
        self.assertEqual(json.loads(response.read_text())["browser_ids"], [box.id])
        response.unlink()
        with mock.patch.object(sandbox, "workspace_archive"):
            windows_guest.dispatch(sandbox, request)
        self.assertTrue(archive.exists())
        self.assertEqual(json.loads(response.read_text())["browser_ids"], [box.id])

    def test_no_handoff_for_inactive_targets(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(sys, "argv", ["sandbox.ps1"]),
            mock.patch.dict(os.environ, DEV_SB_WINDOWS="1"),
            mock.patch.object(browser_bridge, "windows_targets", set()),
        ):
            box = registered_sandbox(Path(directory), "dev", slot=1, workload_id=None)
            sandbox.resume_browser(box)
            self.assertFalse(browser_bridge.windows_targets)
            (box.path / browser_bridge.ENABLED).touch()
            for phase in (None, "runtime", "retained"):
                box.save(stopped=phase is None, removal_phase=phase)
                sandbox.resume_browser(box)
                self.assertFalse(browser_bridge.windows_targets)

    def test_ssh_config_install_help_reaches_argparse(self):
        with tempfile.TemporaryDirectory() as directory:
            ssh_dir = Path(directory) / "ssh"
            request = {
                "args": ["ssh-config", "--install", "--help"],
                "cwd": "C:/",
                "ssh_dir": str(ssh_dir),
                "read_only": True,
            }
            with (
                mock.patch.object(sys, "argv", sys.argv.copy()),
                mock.patch("sys.stdout", new_callable=io.StringIO) as out,
                self.assertRaises(SystemExit) as exited,
            ):
                windows_guest.dispatch(sandbox, request)
        self.assertEqual(exited.exception.code, 0)
        self.assertIn("--install", out.getvalue())
        self.assertFalse(ssh_dir.exists())


class WindowsSnapshotTests(unittest.TestCase):
    def test_browser_worker_reuses_current(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        request = {
            "args": ["_browser-service", "id"],
            "browser_helper": "helper",
            "stage": False,
            "read_only": True,
        }
        self.enterContext(
            mock.patch.dict(
                os.environ,
                HOME=home,
                OPEN_SHELL_DEV_SB_WINDOWS_REQUEST=json.dumps(request),
            )
        )
        self.enterContext(mock.patch.object(os, "umask"))
        self.enterContext(mock.patch.object(sys, "path", sys.path.copy()))
        snapshot = windows_guest.launcher_root() / ("a" * 64)
        snapshot.mkdir(parents=True)
        windows_guest.publish_current(snapshot)
        with (
            mock.patch.object(windows_guest, "stage", side_effect=AssertionError),
            mock.patch.object(browser_bridge, "run_service") as service,
        ):
            windows_guest.main()
        service.assert_called_once_with(["id"], "helper")
        self.assertEqual(sys.path[0], str(snapshot / "scripts"))

    def test_stage_preserves_executable_and_refreshes_when_mode_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "source/local/options/example/asset"
            script.parent.mkdir(parents=True)
            script.write_text("#!/bin/sh\necho staged\n")
            script.chmod(0o755)
            deployments = root / "deployments"
            deployments.mkdir()
            first = windows_guest.stage(root / "source", deployments)
            staged = first / "local/options/example/asset"
            self.assertEqual(subprocess.check_output([staged], text=True), "staged\n")
            self.assertEqual(staged.stat().st_mode & 0o777, 0o755)
            self.assertEqual(first.stat().st_mode & 0o777, 0o700)
            script.chmod(0o750)
            second = windows_guest.stage(root / "source", deployments)
            self.assertNotEqual(first, second)
            self.assertEqual(
                (second / "local/options/example/asset").stat().st_mode & 0o777, 0o750
            )
            script.chmod(0o600)
            third = windows_guest.stage(root / "source", deployments)
            self.assertNotEqual(second, third)
            self.assertFalse(os.access(third / "local/options/example/asset", os.X_OK))

    def test_launcher_prunes_only_unreferenced_snapshots(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            launcher = home / ".local/share/openshell-dev-sb/launcher"
            current, previous, stale, in_use = (
                launcher / (letter * 64) for letter in "abcd"
            )
            for snapshot in (current, previous, stale, in_use):
                snapshot.mkdir(parents=True)
            config = home / ".local/state/openshell-dev-sb/sandboxes/example/ssh_config"
            config.parent.mkdir(parents=True)
            config.write_text(
                f'KnownHostsCommand python3 "{previous}/scripts/sandbox.py"\n',
                encoding="utf-8",
            )
            request = '{"args": ["start", "example"], "cwd": "C:/", "ssh_dir": "/nonexistent"}'

            with (
                mock.patch.dict(
                    os.environ,
                    {"HOME": directory, "OPEN_SHELL_DEV_SB_WINDOWS_REQUEST": request},
                    clear=True,
                ),
                mock.patch.object(windows_guest, "stage", return_value=current),
                mock.patch.object(windows_guest.os, "umask"),
                mock.patch.object(windows_guest.sys, "path", sys.path.copy()),
                mock.patch.object(windows_guest.sys, "argv", sys.argv.copy()),
                mock.patch.object(sandbox, "cli"),
                windows_guest.lock_directory(in_use, fcntl.LOCK_SH),
            ):
                windows_guest.main()

            self.assertTrue(current.is_dir())
            self.assertTrue(previous.is_dir())
            self.assertTrue(in_use.is_dir())
            self.assertFalse(stale.exists())

    def test_read_only_requests_preserve_stale_snapshots_on_disk(self):
        for read_only in (True, False):
            with (
                self.subTest(read_only=read_only),
                tempfile.TemporaryDirectory() as directory,
            ):
                home = Path(directory)
                launcher = home / ".local/share/openshell-dev-sb/launcher"
                current, stale = launcher / ("a" * 64), launcher / ("b" * 64)
                current.mkdir(parents=True)
                stale.mkdir(parents=True)
                request = json.dumps(
                    {
                        "args": ["status", "--details"],
                        "cwd": "C:/",
                        "ssh_dir": "/nonexistent",
                        "read_only": read_only,
                    }
                )
                with (
                    mock.patch.dict(
                        os.environ,
                        {
                            "HOME": directory,
                            "OPEN_SHELL_DEV_SB_WINDOWS_REQUEST": request,
                        },
                        clear=True,
                    ),
                    mock.patch.object(windows_guest, "stage", return_value=current),
                    mock.patch.object(windows_guest.os, "umask"),
                    mock.patch.object(windows_guest.sys, "path", sys.path.copy()),
                    mock.patch.object(windows_guest.sys, "argv", sys.argv.copy()),
                    mock.patch.object(sandbox, "cli"),
                ):
                    windows_guest.main()
                self.assertEqual(stale.exists(), read_only)

    def test_windows_ssh_runs_the_current_snapshot_across_revisions(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            source = home / "checkout"
            (source / "scripts").mkdir(parents=True)
            script = source / "scripts/sandbox.py"
            root, ssh_dir = home / "state", home / "ssh"
            target = ssh_dir / windows_guest.WINDOWS_SSH_DIR
            target.mkdir(parents=True)
            box = registered_sandbox(root, "dev", slot=1, workload_id=None)
            cache_ssh_key(box)
            request = {
                "distribution": "podman-openshell-dev-sb",
                "guest_user": "user",
                "wsl_exe": "C:/Windows/System32/wsl.exe",
            }
            launcher = home / ".local/share/openshell-dev-sb/launcher"
            current = launcher / windows_guest.CURRENT
            revisions = []
            with (
                mock.patch.dict(
                    os.environ, {"HOME": directory, "DEV_SB_STATE": str(root)}
                ),
                mock.patch.object(windows_guest.sys, "path", sys.path.copy()),
            ):
                for revision in ("first", "second"):
                    script.write_text(f"# {revision}\n")
                    with windows_guest.staged_launcher(source):
                        deployment = launcher / os.readlink(current)
                    revisions.append(deployment)
                    # Like the Linux config a start writes from the staged snapshot.
                    staged = deployment / "scripts/sandbox.py"
                    (box.path / "ssh_config").write_text(
                        f"Host {state.ssh_alias(box)}\n    HostKeyAlias sandbox-test\n    UserKnownHostsFile /dev/null\n"
                        f'    KnownHostsCommand "/usr/bin/python3" "{staged}" '
                        f"_ssh-host-key {SSH_FINGERPRINT} %I %H %f %t %K\n"
                        f"    ProxyCommand /usr/bin/python3 {staged} _ssh-proxy {box.id} {root}\n"
                    )
                    windows_guest.sync_windows_ssh(root, ssh_dir, request)
                    text = (target / f"{state.ssh_alias(box)}.conf").read_text()
                    self.assertNotIn(deployment.name, text)
                    self.assertIn(f"{current}/scripts/sandbox.py _ssh-proxy", text)
                    self.assertEqual(
                        (current / "scripts/sandbox.py").read_text(), f"# {revision}\n"
                    )
            first, second = revisions
            self.assertNotEqual(first, second)
            self.assertEqual(
                os.readlink(current), second.name
            )  # Relative, so it survives a moved home.

            # Pruning for any staged snapshot keeps the one launcher/current names.
            stale = launcher / ("f" * 64)
            stale.mkdir()
            (box.path / "ssh_config").unlink()
            windows_guest.publish_current(first)
            windows_guest.prune_stale_deployments(second, root)
            self.assertTrue(first.is_dir())
            self.assertTrue(second.is_dir())
            self.assertFalse(stale.exists())
            self.assertTrue(current.is_symlink())

    def test_guest_marks_windows_launcher_in_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            current = home / ".local/share/openshell-dev-sb/launcher" / ("a" * 64)
            current.mkdir(parents=True)
            request = json.dumps(
                {
                    "args": ["status"],
                    "cwd": "C:/",
                    "ssh_dir": "/nonexistent",
                    "read_only": True,
                }
            )
            seen = {}
            with (
                mock.patch.dict(
                    os.environ,
                    {"HOME": directory, "OPEN_SHELL_DEV_SB_WINDOWS_REQUEST": request},
                    clear=True,
                ),
                mock.patch.object(windows_guest, "stage", return_value=current),
                mock.patch.object(windows_guest.os, "umask"),
                mock.patch.object(windows_guest.sys, "path", sys.path.copy()),
                mock.patch.object(windows_guest.sys, "argv", sys.argv.copy()),
                mock.patch.object(
                    sandbox, "cli", side_effect=lambda *a, **k: seen.update(os.environ)
                ),
            ):
                os.environ.update(
                    CONTAINER_HOST="external", CONTAINER_CONNECTION="external"
                )
                windows_guest.main()
        self.assertNotIn("CONTAINER_HOST", seen)
        self.assertNotIn("CONTAINER_CONNECTION", seen)
        self.assertEqual(seen.get("DEV_SB_WINDOWS"), "1")
        self.assertNotIn("OPEN_SHELL_DEV_SB_WINDOWS_REQUEST", seen)

    def test_normalize_crlf_handles_text_and_binary_content(self):
        self.assertEqual(windows_guest.normalize_crlf(b"a\r\nb\r\n"), b"a\nb\n")
        self.assertEqual(windows_guest.normalize_crlf(b"a\nb\n"), b"a\nb\n")
        self.assertEqual(
            windows_guest.normalize_crlf(b"a\r\n\x00b\r\n"), b"a\r\n\x00b\r\n"
        )
        self.assertEqual(windows_guest.normalize_crlf(b"\xff\xfe\r\n"), b"\xff\xfe\r\n")


@unittest.skipUnless(shutil.which("pwsh"), "PowerShell (pwsh) is not installed")
class LauncherReadOnlyParityTests(unittest.TestCase):
    CASES: ClassVar[list[list[str]]] = [
        ["status"],
        ["status", "--details"],
        ["use", "dev"],
        ["logs", "dev"],
        ["disk"],
        ["disk", "--cleanup"],
        ["browser"],
        ["policy"],
        ["keyring"],
        ["browser", "status"],
        ["browser", "enable"],
        ["browser", "--name", "status", "enable"],
        ["autostart", "status"],
        ["autostart", "disable"],
        ["forward", "--list"],
        ["forward", "8080"],
        ["serve"],
        ["serve", "app", "--logs"],
        ["serve", "app"],
        ["serve", "--"],
        ["serve", "--name", "dev", "--"],
        ["keyring", "status"],
        ["keyring", "--name", "status", "reset"],
        ["keyring", "--name=status", "status"],
        ["policy", "get"],
        ["policy", "lint"],
        ["policy", "set"],
        ["remove", "--dry-run"],
        ["remove", "dev"],
        ["upgrade", "revert", "--dry-run"],
        ["upgrade", "--dry-run"],
        ["upgrade", "revert"],
        ["upgrade", "policy", "--name", "dev", "--dry-run"],
        ["stop", "--machine"],
        ["stop", "dev"],
        ["create", "--help"],
        ["shell", "-h"],
        ["shell"],
        ["start", "dev"],
        ["Status"],
    ]

    def test_powershell_syntax_and_offline_help(self):
        repo = Path(__file__).resolve().parents[2]
        script = r"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
foreach ($file in 'scripts/windows_browser.ps1', 'sandbox.ps1') {
    $errors = $null
    $ast = [System.Management.Automation.Language.Parser]::ParseFile((Resolve-Path $file).Path, [ref]$null, [ref]$errors)
    if ($errors) { throw ($errors -join "`n") }
}
$helpFunction = $ast.Find({param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Show-LocalHelp'}, $true)
. ([scriptblock]::Create($helpFunction.Extent.Text))
$commands = Get-Content -Raw scripts/commands.json | ConvertFrom-Json
foreach ($entry in $commands.usage.PSObject.Properties) { Show-LocalHelp $entry.Name }
$commands.usage.create = 'create TEST'
Show-LocalHelp create
"""
        output = subprocess.check_output(
            ["pwsh", "-NoProfile", "-NonInteractive", "-Command", script],
            cwd=repo,
            text=True,
            timeout=60,
        )
        self.assertIn("create TEST", output)
        self.assertNotIn("--no-defaults", output)
        self.assertNotIn("--image", output)

    def test_arguments_reach_the_guest_as_typed(self):
        repo = Path(__file__).resolve().parents[2]
        cases = {
            "create --options go,rust --forward 8080:80": [
                "create",
                "--options",
                "go,rust",
                "--forward",
                "8080:80",
            ],
            "upgrade policy --options=go,rust": [
                "upgrade",
                "policy",
                "--options=go,rust",
            ],
            "create --options 'go,rust'": ["create", "--options", "go,rust"],
            r"upload '.\my folder' ''": ["upload", r".\my folder", ""],
            "forward 3000": ["forward", "3000"],
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            podman, wsl, runner = (
                root / "podman.exe",
                root / "wsl.exe",
                root / "run.ps1",
            )
            machine = json.dumps(
                [
                    {
                        "Name": "openshell-dev-sb",
                        "State": "running",
                        "Rootful": False,
                        "SSHConfig": {"RemoteUsername": "user"},
                    }
                ]
            )
            podman.write_text(f"#!/bin/sh\necho '{machine}'\n")
            wsl.write_text(
                '#!/bin/sh\nprintf "%s\\n" "$OPEN_SHELL_DEV_SB_WINDOWS_REQUEST"\n'
            )
            for program in (podman, wsl):
                program.chmod(0o755)
            runner.write_text(
                "".join(f"& '{repo / 'sandbox.ps1'}' {line}\n" for line in cases),
                encoding="utf-8",
            )
            output = subprocess.check_output(
                ["pwsh", "-NoProfile", "-NonInteractive", "-File", runner],
                cwd=root,
                text=True,
                timeout=60,
                env=dict(
                    os.environ,
                    PATH=f"{root}{os.pathsep}{os.environ['PATH']}",
                    USERPROFILE=directory,
                ),
            )
        self.assertEqual(
            [json.loads(line)["args"] for line in output.splitlines()],
            list(cases.values()),
        )

    def test_podman_6_is_required_only_to_create_or_start_the_machine(self):
        repo = Path(__file__).resolve().parents[2]
        old = "requires Podman 6 or later, but Podman 5.8.2 is installed"
        cases = (  # client, initial machine state, command, final machine state, expected error
            ("podman.exe version 5.8.2", None, "create", None, old),
            ("podman.exe version 5.8.2", "stopped", "create", "stopped", old),
            ("podman.exe version 5.8.2", "running", "create", "running", None),
            (
                "podman.exe version 5.8.2",
                None,
                "status",
                None,
                "No sandbox machine exists yet",
            ),
            (
                "podman.exe version 5.8.2",
                "stopped",
                "status",
                "stopped",
                "machine is stopped",
            ),
            ("podman.exe version 5.8.2", None, "create --help", None, None),
            ("podman.exe version 6.0.0-rc1", None, "create", "running", None),
            ("podman.exe version 10.1", "stopped", "create", "running", None),
            (
                "podman.exe version 6.1.0\nAPI version 5.8.0",
                None,
                "create",
                "running",
                None,
            ),
            ("custom build", None, "create", "running", None),
            ("", "stopped", "create", "running", None),
        )
        # The state file holds the machine state and is missing until the machine exists.
        podman_stub = """#!/bin/sh
cd "$(dirname "$0")"
show() { echo "[{\\"Name\\":\\"openshell-dev-sb\\",\\"State\\":\\"$(cat state)\\",\\"Rootful\\":false,\\"SSHConfig\\":{\\"RemoteUsername\\":\\"user\\"}}]"; }
case "$1 $2" in
    "--version ") cat version ;;
    "machine list") if [ -e state ]; then show; else echo '[]'; fi ;;
    "machine inspect") show ;;
    "machine init") echo stopped > state ;;
    "machine start") echo running > state ;;
    *) exit 1 ;;
esac
"""
        for client, initial, command, final, error in cases:
            with (
                self.subTest(client=client, initial=initial, command=command),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                (root / "version").write_text(client + "\n")
                machine_state = root / "state"
                if initial:
                    machine_state.write_text(initial)
                for program, text in (
                    ("podman.exe", podman_stub),
                    ("wsl.exe", "#!/bin/sh\n"),
                ):
                    (root / program).write_text(text)
                    (root / program).chmod(0o755)
                result = subprocess.run(
                    [
                        "pwsh",
                        "-NoProfile",
                        "-NonInteractive",
                        "-File",
                        repo / "sandbox.ps1",
                        *command.split(),
                    ],
                    cwd=root,
                    text=True,
                    capture_output=True,
                    timeout=60,
                    check=False,
                    env=dict(
                        os.environ,
                        PATH=f"{root}{os.pathsep}{os.environ['PATH']}",
                        USERPROFILE=directory,
                    ),
                )
                self.assertEqual(
                    machine_state.read_text().strip()
                    if machine_state.exists()
                    else None,
                    final,
                )
                self.assertEqual(result.returncode, 1 if error else 0, result.stderr)
                self.assertIn(error or "", result.stderr)

    def test_launcher_matches_python_read_only_rules(self):
        repo = Path(__file__).resolve().parents[2]
        launcher = (repo / "sandbox.ps1").read_text(encoding="utf-8")
        function = launcher[launcher.index("function Test-ReadOnly") :]
        function = function[: function.index("\n}\n") + 3]
        script = (
            "Set-StrictMode -Version Latest\n$ErrorActionPreference = 'Stop'\n"
            "$commands = Get-Content -Raw -LiteralPath $args[0] | ConvertFrom-Json\n"
            + function
            + "foreach ($case in (Get-Content -Raw -LiteralPath $args[1] | ConvertFrom-Json)) {\n"
            "    [Console]::WriteLine([bool](Test-ReadOnly ([string[]]$case)))\n}\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            runner, cases = (
                Path(directory) / "parity.ps1",
                Path(directory) / "cases.json",
            )
            runner.write_text(script, encoding="utf-8")
            cases.write_text(json.dumps(self.CASES), encoding="utf-8")
            output = subprocess.check_output(
                [
                    "pwsh",
                    "-NoProfile",
                    "-NonInteractive",
                    "-File",
                    runner,
                    repo / "scripts/commands.json",
                    cases,
                ],
                text=True,
                timeout=60,
            )
        results = [
            line.strip() == "True" for line in output.splitlines() if line.strip()
        ]
        self.assertEqual(len(results), len(self.CASES))
        for argv, launcher_result in zip(self.CASES, results):
            with self.subTest(argv=argv):
                self.assertEqual(launcher_result, sandbox.read_only(argv))


class WindowsPathTests(unittest.TestCase):
    def test_windows_path_passthrough_rejection_and_parent_walkback(self):
        cwd = PureWindowsPath("C:/Users/dev")
        with self.assertRaisesRegex(ValueError, "Path must not be empty"):
            windows_guest.windows_path("", cwd)
        self.assertEqual(
            windows_guest.windows_path("/tmp/already-posix", cwd),
            Path("/tmp/already-posix"),
        )
        with self.assertRaisesRegex(ValueError, "full Windows path"):
            windows_guest.windows_path("C:relative/file.txt", cwd)

        def fake_wslpath(args, **kwargs):
            target = args[2]
            if target == "C:\\Users\\dev":
                return completed(stdout="/mnt/c/Users/dev\n")
            return completed(returncode=1)

        with mock.patch.object(
            windows_guest.subprocess, "run", side_effect=fake_wslpath
        ):
            resolved = windows_guest.windows_path("newdir\\out.tar.gz", cwd)
        self.assertEqual(resolved, Path("/mnt/c/Users/dev/newdir/out.tar.gz"))

        with (
            mock.patch.object(
                windows_guest.subprocess, "run", return_value=completed(returncode=1)
            ),
            self.assertRaisesRegex(ValueError, "Cannot access Windows path"),
        ):
            windows_guest.windows_path("Z:\\missing\\file", cwd)


class WindowsSshTests(unittest.TestCase):
    CONFIG = """Host openshell-dev
    StrictHostKeyChecking yes
    HostKeyAlias sandbox-test
    UserKnownHostsFile /dev/null
    GlobalKnownHostsFile /dev/null
    KnownHostsCommand "/usr/bin/python3" "/x/sandbox.py" _ssh-host-key FINGERPRINT %I %H %f %t %K
    ProxyCommand /usr/bin/python3 /x/sandbox.py _ssh-proxy 0123456789abcdef '/x/state 50%%'
""".replace("FINGERPRINT", SSH_FINGERPRINT)
    REQUEST: ClassVar[dict[str, str]] = {
        "distribution": "podman-openshell-dev-sb",
        "guest_user": "user",
        "wsl_exe": r"D:\Windows Folder\System32\wsl.exe",
    }

    def test_print_windows_config_without_install(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root, ssh = home / "state", home / "ssh"
        self.enterContext(mock.patch.dict(os.environ, DEV_SB_STATE=str(root)))
        self.enterContext(mock.patch.object(sys, "argv", sys.argv.copy()))
        box = registered_sandbox(root, "dev", slot=1, workload_id=None)
        cache_ssh_key(box)
        config = self.CONFIG.replace("openshell-dev", state.ssh_alias(box))
        (box.path / "ssh_config").write_text(config)
        for args in (["ssh-config"], ["ssh-config", "dev"]):
            request = dict(self.REQUEST, args=args, cwd="C:/", ssh_dir=str(ssh))
            with (
                mock.patch.object(
                    sandbox, "cli", side_effect=lambda *a, **kw: print(config)
                ),
                mock.patch("sys.stdout", new_callable=io.StringIO) as out,
            ):
                windows_guest.dispatch(sandbox, request)
            text = out.getvalue()
            self.assertIn('ProxyCommand "D:/Windows Folder/System32/wsl.exe"', text)
            self.assertNotIn("/dev/null", text)
            self.assertIn("KnownHostsCommand none", text)
            (pin,) = (ssh / windows_guest.WINDOWS_SSH_DIR).glob("*.known_hosts")
            self.assertIn(pin.name, text)
            self.assertFalse((ssh / "config").exists())

    def test_install_and_later_commands_refresh_managed_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            root, ssh_dir = Path(directory) / "state", Path(directory) / "ssh"
            box = registered_sandbox(root, "dev", slot=1, workload_id=None)
            (box.path / "ssh_config").write_text(
                self.CONFIG.replace("openshell-dev", state.ssh_alias(box))
            )
            cache_ssh_key(box)
            request = dict(
                self.REQUEST,
                args=["ssh-config", "--install"],
                cwd="C:/",
                ssh_dir=str(ssh_dir),
            )
            with (
                mock.patch.dict(os.environ, DEV_SB_STATE=str(root)),
                mock.patch.object(sys, "argv", sys.argv.copy()),
            ):
                windows_guest.dispatch(sandbox, request)
                entry = (
                    ssh_dir
                    / windows_guest.WINDOWS_SSH_DIR
                    / f"{state.ssh_alias(box)}.conf"
                )
                installed = entry.read_text()
                self.assertIn("KnownHostsCommand none", installed)
                self.assertIn(
                    "openshell-dev-sb/*.conf", (ssh_dir / "config").read_text()
                )
                entry.write_text("old entry\n")
                with mock.patch.object(sandbox, "cli"):
                    windows_guest.dispatch(
                        sandbox, dict(request, args=["start", "dev"])
                    )
                self.assertEqual(entry.read_text(), installed)

    def test_sync_writes_wrapped_configs_and_prunes(self):
        with tempfile.TemporaryDirectory() as directory:
            root, ssh_dir = Path(directory) / "state", Path(directory) / "ssh"
            windows_guest.sync_windows_ssh(root, ssh_dir, self.REQUEST)
            self.assertFalse(ssh_dir.exists())  # Nothing until ssh-config --install.
            target = ssh_dir / windows_guest.WINDOWS_SSH_DIR
            target.mkdir(parents=True)
            (target / "openshell-gone.conf").write_text("stale")
            box = registered_sandbox(root, "dev", slot=1, workload_id=None)
            (box.path / "ssh_config").write_text(
                self.CONFIG.replace("openshell-dev", state.ssh_alias(box))
            )
            cache_ssh_key(box)
            staged = root / "sandboxes" / ("b" * 16)
            staged.mkdir()
            (staged / "ssh_config").write_text("Host unpublished")
            windows_guest.sync_windows_ssh(root, ssh_dir, self.REQUEST)
            text = (target / f"{state.ssh_alias(box)}.conf").read_text()
            (pin,) = target.glob("*.known_hosts")
            self.assertEqual(pin.read_text(), f"sandbox-test {SSH_KEY}\n")
            prefix = '"D:/Windows Folder/System32/wsl.exe" -d podman-openshell-dev-sb -u user --cd / --exec '
            self.assertIn(
                f"UserKnownHostsFile ~/.ssh/openshell-dev-sb/{pin.name}", text
            )
            self.assertIn("GlobalKnownHostsFile none", text)
            self.assertIn("StrictHostKeyChecking yes", text)
            self.assertIn("HostKeyAlias sandbox-test", text)
            self.assertIn("KnownHostsCommand none", text)
            self.assertIn(
                f"ProxyCommand {prefix}/usr/bin/env DEV_SB_WINDOWS=1 /usr/bin/python3 /x/sandbox.py "
                f'_ssh-proxy 0123456789abcdef "/x/state 50%%"',
                text,
            )
            (box.path / "ssh_config").unlink()
            windows_guest.sync_windows_ssh(root, ssh_dir, self.REQUEST)
            self.assertEqual(list(target.iterdir()), [])

    def test_remove_keeps_name_registered_if_windows_ssh_cleanup_fails(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root, ssh_dir = directory / "state", directory / "ssh"
        box = registered_sandbox(
            root, "dev", workload_id=None, creation_requested=False
        )
        (box.path / "ssh_config").write_text(
            self.CONFIG.replace("openshell-dev", state.ssh_alias(box))
        )
        cache_ssh_key(box)
        request = dict(
            self.REQUEST,
            args=["ssh-config", "--install"],
            cwd="C:/",
            ssh_dir=str(ssh_dir),
        )
        self.enterContext(mock.patch.dict(os.environ, DEV_SB_STATE=str(root)))
        self.enterContext(mock.patch.object(sys, "argv", sys.argv.copy()))
        self.enterContext(mock.patch.object(sandbox, "require_local_podman"))
        self.enterContext(
            mock.patch.object(inventory, "discover_services", return_value=[])
        )
        self.enterContext(
            mock.patch.object(inventory, "workload_image_tags", return_value=[])
        )
        windows_guest.dispatch(sandbox, request)
        target = ssh_dir / windows_guest.WINDOWS_SSH_DIR
        (pin,) = target.glob("*.known_hosts")
        unlink = Path.unlink

        def blocked_pin(path, *args, **kwargs):
            if path == pin:
                raise PermissionError("pin is in use")
            return unlink(path, *args, **kwargs)

        removal = dict(request, args=["remove", "dev", "--delete-workspace"])
        with (
            mock.patch.object(Path, "unlink", blocked_pin),
            self.assertRaisesRegex(
                SystemExit, "Windows SSH cleanup failed: pin is in use"
            ),
        ):
            windows_guest.dispatch(sandbox, removal)
        self.assertEqual(state.find(root, "dev").id, box.id)
        self.assertTrue(pin.is_file())
        windows_guest.dispatch(sandbox, removal)
        self.assertIsNone(state.find(root, "dev"))
        self.assertEqual(list(target.iterdir()), [])

    def test_sync_replaces_configs_atomically_under_a_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            root, ssh_dir = Path(directory) / "state", Path(directory) / "ssh"
            target = ssh_dir / windows_guest.WINDOWS_SSH_DIR
            target.mkdir(parents=True)
            box = registered_sandbox(root, "dev", slot=1, workload_id=None)
            (box.path / "ssh_config").write_text(
                self.CONFIG.replace("openshell-dev", state.ssh_alias(box))
            )
            cache_ssh_key(box)
            published = target / f"{state.ssh_alias(box)}.conf"
            published.write_text("previous")
            seen = []
            replace = os.replace

            def observe(source, destination):
                # Readers only ever see the old or the complete new file.
                if destination == published:
                    (pin,) = target.glob("*.known_hosts")
                    seen.append(
                        (Path(source).parent, published.read_text(), pin.read_text())
                    )
                replace(source, destination)

            lock = (root / windows_guest.WINDOWS_SSH_LOCK).open("a")
            fcntl.flock(lock, fcntl.LOCK_EX)
            with mock.patch.object(windows_guest.os, "replace", side_effect=observe):
                worker = threading.Thread(
                    target=windows_guest.sync_windows_ssh,
                    args=(root, ssh_dir, self.REQUEST),
                )
                worker.start()
                worker.join(0.3)
                self.assertTrue(worker.is_alive())  # A concurrent sync holds the lock.
                self.assertEqual(published.read_text(), "previous")
                fcntl.flock(lock, fcntl.LOCK_UN)
                lock.close()
                worker.join(5)
            self.assertEqual(seen, [(target, "previous", f"sandbox-test {SSH_KEY}\n")])
            self.assertIn(
                'ProxyCommand "D:/Windows Folder/System32/wsl.exe"',
                published.read_text(),
            )

    def test_sync_skips_stale_alias_after_rename(self):
        with tempfile.TemporaryDirectory() as directory:
            root, ssh_dir = Path(directory) / "state", Path(directory) / "ssh"
            target = ssh_dir / windows_guest.WINDOWS_SSH_DIR
            target.mkdir(parents=True)
            box = registered_sandbox(root, "dev-previous", slot=1, workload_id=None)
            stale = state.ssh_alias(box).replace("dev-previous", "dev")
            (box.path / "ssh_config").write_text(
                self.CONFIG.replace("openshell-dev", stale)
            )
            cache_ssh_key(box)
            windows_guest.sync_windows_ssh(root, ssh_dir, self.REQUEST)
            self.assertEqual(list(target.iterdir()), [])

    def test_sync_does_not_publish_a_key_that_differs_from_the_gateway_pin(self):
        with tempfile.TemporaryDirectory() as directory:
            root, ssh_dir = Path(directory) / "state", Path(directory) / "ssh"
            target = ssh_dir / windows_guest.WINDOWS_SSH_DIR
            target.mkdir(parents=True)
            box = registered_sandbox(root, "dev", slot=1, workload_id=None)
            (box.path / "ssh_config").write_text(
                self.CONFIG.replace("openshell-dev", state.ssh_alias(box))
            )
            cache_ssh_key(box)
            windows_guest.sync_windows_ssh(root, ssh_dir, self.REQUEST)
            self.assertTrue((target / f"{state.ssh_alias(box)}.conf").is_file())
            (box.path / "ssh_known_hosts").write_text(
                f"openshell-{box.id}.default ssh-ed25519 Zm9v\n"
            )
            with mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
                windows_guest.sync_windows_ssh(root, ssh_dir, self.REQUEST)
            self.assertIn("no verified SSH host key for dev", stderr.getvalue())
            self.assertEqual(list(target.iterdir()), [])

    def test_windows_ssh_config_rejects_quotes_and_backslashes(self):
        for bad_arg in ("'bad\"quote'", "'bad\\slash'"):
            with self.subTest(bad_arg=bad_arg):
                config = (
                    f"Host openshell-dev\n    ProxyCommand /usr/bin/env {bad_arg}\n"
                )
                with self.assertRaisesRegex(ValueError, "double quotes or backslashes"):
                    windows_guest.windows_ssh_config(
                        config, "distro", "user", self.REQUEST["wsl_exe"], "pin"
                    )

    def test_windows_ssh_executable_rejects_unsafe_paths(self):
        for path in (
            "wsl.exe",
            r"C:wsl.exe",
            'C:/bad"path/wsl.exe',
            "C:/bad\npath/wsl.exe",
            "C:/${ROOT}/wsl.exe",
        ):
            with (
                self.subTest(path=path),
                self.assertRaisesRegex(ValueError, "absolute path"),
            ):
                windows_guest.windows_ssh_config(
                    self.CONFIG, "distro", "user", path, "pin"
                )

    def test_windows_ssh_executable_escapes_percent_tokens(self):
        config = windows_guest.windows_ssh_config(
            self.CONFIG, "distro", "user", "D:/50%/wsl.exe", "pin"
        )
        self.assertIn('ProxyCommand "D:/50%%/wsl.exe"', config)


if __name__ == "__main__":
    unittest.main()
