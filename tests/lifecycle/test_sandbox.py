import argparse
import datetime
import errno
import io
import json
import os
import runpy
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import browser_bridge
import creation_menu
import creation_options
import forwarding
import host_login
import inventory
import keyring
import limits
import sandbox as sb
import state
from sandbox_fixtures import (
    VALID_WORKLOAD_ID,
    completed,
    gateway_container,
    registered_sandbox,
    sandbox_id,
    upgrade_pair,
)

VALID_FINGERPRINT = "SHA256:" + "A" * 43


class FakeSocket:
    def __init__(self, busy_ports=None):
        self.busy_ports = busy_ports

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def bind(self, addr):
        if self.busy_ports is None or addr[1] in self.busy_ports:
            raise OSError(errno.EADDRINUSE, "Address already in use")


class ValidateNameTests(unittest.TestCase):
    def test_accepts_valid_boundary_names(self):
        for name in ("a", "0", "a1", "dev-sb-1", "a" + "b" * 17 + "9"):
            with self.subTest(name=name):
                self.assertEqual(state.validate_name(name), name)

    def test_rejects_invalid_names(self):
        for name in (
            "",
            "a" * 20,
            "-abc",
            "abc-",
            "-",
            "Dev",
            "dev_1",
            "dev 1",
            "dev.1",
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                state.validate_name(name)


class ServiceAllocationTests(unittest.TestCase):
    def test_allocate_services_skips_podman_and_socket_collisions(self):
        # Slot 0: port 24000 bound by Podman; Slot 1: port 24001 busy on local bind; Slot 2: free
        containers = [{"8443/tcp": [{"HostIp": "127.0.0.1", "HostPort": "24000"}]}]
        with (
            mock.patch.object(inventory, "podman_containers", return_value=containers),
            mock.patch.object(inventory.secrets, "randbelow", return_value=0),
            mock.patch.object(
                inventory.socket, "socket", return_value=FakeSocket({24001})
            ),
        ):
            self.assertEqual(inventory.allocate_services(), {"slot": 2, "port": 24002})

    def test_allocate_services_raises_when_exhausted(self):
        with (
            mock.patch.object(inventory, "podman_containers", return_value=[]),
            mock.patch.object(inventory.secrets, "randbelow", return_value=0),
            mock.patch.object(inventory.socket, "socket", return_value=FakeSocket()),
            self.assertRaisesRegex(ValueError, "No local gateway ports are available"),
        ):
            inventory.allocate_services()


class SandboxLoadTests(unittest.TestCase):
    def test_load_accepts_valid_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            box = registered_sandbox(Path(directory), "alpha", slot=7)
            loaded = box.load()
            self.assertEqual(loaded.record["port"], 24007)
            self.assertEqual(loaded.workload_id, VALID_WORKLOAD_ID)

    def test_load_rejects_mismatched_fields(self):
        cases = [
            {"port": 24001},
            {"slot": -1, "port": 23999},
            {"slot": 16000, "port": 40000},
            {"workload_id": "not-a-uuid"},
            {"removal_phase": "unknown"},
        ]
        for overrides in cases:
            with (
                self.subTest(overrides=overrides),
                tempfile.TemporaryDirectory() as directory,
            ):
                box = registered_sandbox(Path(directory), "alpha", **overrides)
                with self.assertRaisesRegex(ValueError, "Invalid sandbox registration"):
                    box.load()


class LogDenialTests(unittest.TestCase):
    def test_print_denials_keeps_only_policy_denials(self):
        log = (
            "[1.0] [sandbox] [OCSF ] [ocsf] NET:OPEN [MED] DENIED /usr/bin/curl(568) -> example.com:443 [reason:x]\n"
            "[1.1] [sandbox] [OCSF ] [ocsf] HTTP:GET [INFO] ALLOWED GET https://index.crates.io/config.json [policy:rust_read]\n"
            "[1.2] [sandbox] [OCSF ] [ocsf] HTTP:POST [MED] DENIED POST https://index.crates.io/config.json [policy:rust_read]\n"
            "[1.3] [sandbox] [INFO ] DENIED appears in ordinary output"
        )
        output = io.StringIO()
        with redirect_stdout(output):
            sb.print_denials(log)
        self.assertEqual(
            output.getvalue().splitlines(),
            [
                "NET:OPEN  /usr/bin/curl(568) -> example.com:443 [reason:x]",
                "HTTP:POST  POST https://index.crates.io/config.json [policy:rust_read]",
            ],
        )


class SshConfigAndHostKeyTests(unittest.TestCase):
    def _ready_metadata(self, **overrides):
        return {
            "id": VALID_WORKLOAD_ID,
            "phase": "Ready",
            "host_key_fingerprint": VALID_FINGERPRINT,
            **overrides,
        }

    def test_ssh_alias_follows_name_and_state_directory_not_id(self):
        first = Path(self.enterContext(tempfile.TemporaryDirectory()))
        second = Path(self.enterContext(tempfile.TemporaryDirectory()))
        alias = state.ssh_alias(state.Sandbox(first, sandbox_id("a"), "dev"))
        self.assertEqual(
            state.ssh_alias(state.Sandbox(first, sandbox_id("b"), "dev")), alias
        )
        self.assertNotEqual(
            state.ssh_alias(state.Sandbox(second, sandbox_id("a"), "dev")), alias
        )
        self.assertNotEqual(
            state.ssh_alias(state.Sandbox(first, sandbox_id("a"), "dev-previous")),
            alias,
        )

    def test_ssh_config_valid_and_percent_escaping(self):
        directory = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="sb%test-"))
        )
        box = state.Sandbox(directory, sandbox_id("alpha"), "alpha")
        with mock.patch.object(state.sys, "executable", "/opt/py%3/python3"):
            config = state.ssh_config(box, self._ready_metadata(), start=True)
        self.assertIn(f"Host {state.ssh_alias(box)}", config)
        self.assertIn(f"HostKeyAlias sandbox-{VALID_WORKLOAD_ID}", config)
        self.assertIn("StrictHostKeyChecking yes", config)
        self.assertIn('"/opt/py%%3/python3"', config)
        self.assertIn("sb%%test-", config)
        self.assertIn(f"_ssh-host-key {VALID_FINGERPRINT} %I %H %f %t %K", config)
        proxy = next(
            line.split(None, 1)[1]
            for line in config.splitlines()
            if "ProxyCommand" in line
        )
        self.assertEqual(
            shlex.split(proxy.replace("%%", "%")),
            [
                "/opt/py%3/python3",
                str(state.REPO / "scripts/sandbox.py"),
                "_ssh-proxy",
                box.id,
                str(directory),
                box.name,
            ],
        )
        # Launcher-internal connections hold the state lock, so they must not start the sandbox.
        self.assertNotIn("_ssh-proxy", state.ssh_config(box, self._ready_metadata()))

    def test_ssh_config_rejects_non_ready_and_invalid_fingerprints(self):
        box = state.Sandbox(
            Path(self.enterContext(tempfile.TemporaryDirectory())),
            sandbox_id("alpha"),
            "alpha",
        )
        with self.assertRaisesRegex(
            ValueError, "Start alpha before generating its SSH config"
        ):
            state.ssh_config(box, self._ready_metadata(phase="Stopped"))
        for bad in ("", "MD5:abc", "SHA256:short", "SHA256:" + "!" * 43, None):
            with (
                self.subTest(fingerprint=bad),
                self.assertRaisesRegex(ValueError, "valid SSH fingerprint"),
            ):
                state.ssh_config(box, self._ready_metadata(host_key_fingerprint=bad))

    def test_ssh_config_guards_newlines_and_env_expansion(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        box = state.Sandbox(directory, sandbox_id("alpha"), "alpha")
        with (
            mock.patch.object(state.sys, "executable", "/usr/bin/python3\nEvil yes"),
            self.assertRaisesRegex(ValueError, "must fit on one line"),
        ):
            state.ssh_config(box, self._ready_metadata())
        with (
            mock.patch.object(state.sys, "executable", "/tmp/${HOME}/python3"),
            self.assertRaisesRegex(ValueError, r"without '\$\{'"),
        ):
            state.ssh_config(box, self._ready_metadata())
        box.path = directory / "line1\rline2"
        with self.assertRaisesRegex(ValueError, "must fit on one line"):
            state.ssh_config(box, self._ready_metadata())

    def test_ssh_host_key_filters_by_reason_and_fingerprint(self):
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            state.ssh_host_key(
                VALID_FINGERPRINT,
                "HOSTNAME",
                "sandbox-host",
                VALID_FINGERPRINT,
                "ssh-ed25519",
                "AAAAC3",
            )
        self.assertEqual(buf.getvalue(), "sandbox-host ssh-ed25519 AAAAC3\n")

        for reason, fp in (
            ("ORDER", VALID_FINGERPRINT),
            ("", VALID_FINGERPRINT),
            ("HOSTNAME", "SHA256:" + "B" * 43),
        ):
            buf = io.StringIO()
            with (
                self.subTest(reason=reason, fp=fp),
                mock.patch.object(sys, "stdout", buf),
            ):
                state.ssh_host_key(
                    VALID_FINGERPRINT,
                    reason,
                    "sandbox-host",
                    fp,
                    "ssh-ed25519",
                    "AAAAC3",
                )
            self.assertEqual(buf.getvalue(), "")


class ObservedStatusTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_observed_status(self):
        box = registered_sandbox(self.root, "alpha")
        running = {"Running": True}
        for gateway, workload, failure, expected in (
            ("stopped", {"Running": False}, None, ("stopped", "stopped")),
            ("running", running, None, ("running", "running")),
            ("starting", running, None, ("starting", "running")),
            ("unhealthy", running, None, ("failed", "running")),
            ("running", None, None, ("running", "missing")),
            (
                "running",
                None,
                subprocess.CalledProcessError(1, "cli"),
                ("running", "missing"),
            ),
            (
                "running",
                running,
                ValueError("mismatch"),
                ("running", "identity mismatch"),
            ),
            (
                "running",
                running,
                subprocess.TimeoutExpired("cli", 8),
                ("unreachable", "running"),
            ),
        ):
            box.save(stopped=gateway == "stopped")
            health = gateway if gateway in ("starting", "unhealthy") else None
            member = gateway_container(box, running=gateway != "stopped", health=health)
            with (
                self.subTest(gateway=gateway, workload=workload, failure=failure),
                mock.patch.object(
                    inventory, "podman_containers", return_value=[member]
                ),
                mock.patch.object(box, "workload_state", return_value=workload),
                mock.patch.object(
                    box,
                    "metadata",
                    side_effect=failure,
                    return_value={"phase": "Ready"},
                ),
                mock.patch.object(box, "cli", return_value=completed(stdout="other\n")),
            ):
                self.assertEqual(inventory.observed_status(box), expected)

    def test_podman_unreachable(self):
        box = registered_sandbox(self.root, "alpha")
        with mock.patch.object(
            inventory,
            "podman_containers",
            side_effect=subprocess.CalledProcessError(1, "podman"),
        ):
            self.assertEqual(inventory.observed_status(box), ("unreachable", "unknown"))


class PolicyCommandTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.box = registered_sandbox(root, "dev")
        self.file = root / "policy.json"
        self.file.write_text("{}")
        self.metadata = self.enterContext(mock.patch.object(self.box, "metadata"))
        self.cli = self.enterContext(mock.patch.object(self.box, "cli"))

    def invoke(self, *args):
        with redirect_stdout(io.StringIO()) as output:
            sb.policy_command(self.box, sb.parser().parse_args(["policy", *args]))
        return output.getvalue()

    def test_lint_uses_local_file_without_querying_workload(self):
        self.invoke("lint", str(self.file))
        self.metadata.assert_not_called()
        self.cli.assert_called_once_with("policy", "lint", self.file.resolve())

    def test_get_prints_only_selected_policy(self):
        self.cli.return_value = completed('{"policy":{"version":1},"revision":42}')
        for args, mode in (((), "--full"), (("--base",), "--base")):
            with self.subTest(mode=mode):
                self.assertEqual(json.loads(self.invoke("get", *args)), {"version": 1})
                self.cli.assert_called_once_with(
                    "policy",
                    "get",
                    mode,
                    "--output",
                    "json",
                    "--",
                    self.box.id,
                    capture=True,
                )
                self.cli.reset_mock()

    def test_invalid_gateway_response(self):
        for response in ("{", "null", "{}", '{"policy":[]}'):
            self.cli.return_value = completed(response)
            with self.subTest(response=response), self.assertRaises(ValueError):
                self.invoke("get")

    def test_changes_wait_for_target_sandbox(self):
        self.invoke("set", str(self.file))
        self.cli.assert_called_once_with(
            "policy",
            "set",
            "--policy",
            self.file.resolve(),
            "--wait",
            "--",
            self.box.id,
        )
        self.cli.reset_mock()
        self.invoke("update", "--remove-rule", "example")
        self.cli.assert_called_once_with(
            "policy", "update", "--remove-rule", "example", "--wait", "--", self.box.id
        )


class SelectSandboxTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_backup_and_removal_honor_retained_default(self):
        peer = registered_sandbox(self.root, "dev")
        recovered = registered_sandbox(
            self.root, "recovered", slot=1, removal_phase="retained"
        )
        archive = self.root / "backup.tar.gz"
        volumes = {peer.workload_id: b"original", recovered.workload_id: b"restored"}

        def delete(*command, **kwargs):
            self.assertEqual(command[:3], ("podman", "volume", "rm"))
            del volumes[command[3]]

        with (
            mock.patch.object(state, "state_root", return_value=self.root),
            mock.patch.object(sb, "require_local_podman"),
            mock.patch.object(
                inventory, "observed_status", return_value=("missing", "stopped")
            ),
            mock.patch.object(
                sb,
                "workspace_archive",
                side_effect=lambda box, action, stream: stream.write(
                    volumes[box.workload_id]
                ),
            ),
            mock.patch.object(inventory, "removal_services", return_value=([], None)),
            mock.patch.object(
                inventory,
                "workload_resources",
                side_effect=lambda box, identity: ([], [], [identity]),
            ),
            mock.patch.object(inventory, "verified_image_tag", return_value=None),
            mock.patch.object(state, "run", side_effect=delete),
        ):
            sb.main(["backup", str(archive)])
            self.assertEqual(archive.read_bytes(), b"restored")
            with redirect_stdout(io.StringIO()) as preview:
                sb.main(["remove", "--dry-run", "--delete-workspace"])
            self.assertIn(
                f"Workspace volume to remove: {recovered.workload_id}",
                preview.getvalue(),
            )
            sb.main(["remove", "--delete-workspace"])
        self.assertEqual(volumes, {peer.workload_id: b"original"})
        self.assertEqual(state.read_registry(self.root)["names"], {"dev": peer.id})

    def test_status_retained_and_default(self):
        old = registered_sandbox(self.root, "old", removal_phase="retained")
        registered_sandbox(self.root, "dev", slot=1)
        with (
            mock.patch.object(state, "state_root", return_value=self.root),
            mock.patch.object(sb, "require_local_podman"),
            mock.patch.object(
                inventory, "observed_status", return_value=("running", "running")
            ),
        ):
            for name in ("dev", "old"):
                state.remember(self.root, state.find(self.root, name))
                with redirect_stdout(io.StringIO()) as out:
                    sb.main(["status"])
                lines = out.getvalue().splitlines()
                self.assertIn(
                    "old  workspace=retained"
                    + ("  [default]" if name == old.name else ""),
                    lines,
                )
                self.assertIn("backup --name old", out.getvalue())
                self.assertIn("remove old --delete-workspace", out.getvalue())
                self.assertEqual(
                    [line.split()[0] for line in lines if line.endswith("[default]")],
                    [name],
                )

    def test_stale_proxy_cannot_start_previous(self):
        old, new = upgrade_pair(self.root)
        with (
            mock.patch.dict(os.environ),
            mock.patch.object(sb, "resume") as resume,
            self.assertRaisesRegex(ValueError, "no longer matches"),
        ):
            sb.ssh_proxy(old.id, self.root, new.name)
        resume.assert_not_called()

    def test_select_sandbox_single_multi_and_unknown(self):
        with self.assertRaisesRegex(ValueError, "No sandboxes are registered"):
            state.select_sandbox(self.root, None)

        registered_sandbox(self.root, "alpha", slot=0)
        self.assertEqual(state.select_sandbox(self.root, None).name, "alpha")

        registered_sandbox(self.root, "beta", slot=1)
        registry = state.read_registry(self.root)
        registry["default"] = None
        state.write_registry(self.root, registry)
        with self.assertRaisesRegex(
            ValueError, "No default sandbox is set.*use NAME.*alpha, beta"
        ):
            state.select_sandbox(self.root, None)

        self.assertEqual(state.select_sandbox(self.root, "beta").name, "beta")
        with self.assertRaisesRegex(ValueError, "No sandbox named 'gamma'"):
            state.select_sandbox(self.root, "gamma")

    def test_remembered_default_selects_among_several(self):
        registered_sandbox(self.root, "alpha", slot=0)
        beta = registered_sandbox(self.root, "beta", slot=1)
        self.assertEqual(state.read_registry(self.root)["default"], beta.id)
        with mock.patch.object(state.sys, "stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual(state.select_sandbox(self.root, None).name, "beta")
        self.assertIn("Using default sandbox beta", stderr.getvalue())
        with mock.patch.object(state.sys, "stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual(
                state.select_sandbox(self.root, None, note=False).name, "beta"
            )
            self.assertEqual(state.select_sandbox(self.root, "alpha").name, "alpha")
        self.assertEqual(stderr.getvalue(), "")

    def test_default_skips_the_previous_side_of_a_pending_upgrade(self):
        old, new = upgrade_pair(self.root)
        with mock.patch.object(state.sys, "stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual(state.select_sandbox(self.root, None).id, new.id)
            self.assertEqual(state.select_sandbox(self.root, "dev-previous").id, old.id)
        self.assertEqual(stderr.getvalue(), "")

    def test_pending_status_only_offers_possible_trial_actions(self):
        old, new = upgrade_pair(self.root)
        with (
            mock.patch.object(state, "state_root", return_value=self.root),
            mock.patch.object(sb, "require_local_podman"),
            mock.patch.object(
                inventory, "observed_status", return_value=("stopped", "stopped")
            ),
        ):
            with redirect_stdout(io.StringIO()) as output:
                sb.main(["status", new.name])
            self.assertIn("upgrade finalize --name dev", output.getvalue())
            self.assertIn("upgrade revert --name dev", output.getvalue())
            old.save(removal_phase="runtime")
            with redirect_stdout(io.StringIO()) as output:
                sb.main(["status", new.name])
            self.assertIn("upgrade finalize --name dev", output.getvalue())
            self.assertNotIn("upgrade revert", output.getvalue())

    def test_retained_workspace_suggests_an_available_default(self):
        registered_sandbox(self.root, "peer")
        box = registered_sandbox(self.root, "old", slot=1, removal_phase="retained")
        with self.assertRaisesRegex(ValueError, "peer.*use NAME"):
            sb.start_workload(box)

    def test_ssh_config_does_not_recreate_removed_registration(self):
        box = registered_sandbox(self.root, "dev")

        def remove_after_selection(**kwargs):
            state.unregister(self.root, box)
            box.manifest.unlink()
            box.path.rmdir()

        with (
            mock.patch.object(state, "state_root", return_value=self.root),
            mock.patch.object(
                sb, "require_local_podman", side_effect=remove_after_selection
            ),
            self.assertRaises((FileNotFoundError, ValueError)),
        ):
            sb.main(["ssh-config", "dev"])
        self.assertFalse(box.path.exists())

    def test_use_previous_explicitly_selects_that_version(self):
        previous, _ = upgrade_pair(self.root)
        state.remember(self.root, previous)
        self.assertEqual(
            state.select_sandbox(self.root, None, note=False).id, previous.id
        )
        registered_sandbox(self.root, "peer", slot=2)
        state.remember(self.root, previous)
        self.assertEqual(
            state.select_sandbox(self.root, None, note=False).id, previous.id
        )

    def test_use_command_sets_and_shows_default(self):
        registered_sandbox(self.root, "alpha", slot=0)
        registered_sandbox(self.root, "beta", slot=1)
        with (
            mock.patch.object(state, "state_root", return_value=self.root),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            sb.main(["use", "alpha"])
            sb.main(["use"])
            with self.assertRaisesRegex(ValueError, "No sandbox named 'gamma'"):
                sb.main(["use", "gamma"])
        self.assertEqual(
            stdout.getvalue(), "alpha is now the default sandbox.\nalpha\n"
        )
        self.assertEqual(
            state.select_sandbox(self.root, None, note=False).name, "alpha"
        )

    def test_destructive_commands_name_their_default_target(self):
        registered_sandbox(self.root, "alpha", slot=0)
        registered_sandbox(self.root, "beta", slot=1)
        with (
            mock.patch.object(state, "state_root", return_value=self.root),
            mock.patch.object(sb, "require_local_podman"),
            mock.patch.object(inventory, "remove") as remove,
            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            sb.main(["remove", "--delete-workspace"])
        self.assertEqual(remove.call_args.args[0].name, "beta")
        self.assertEqual(stderr.getvalue().count("Using default sandbox beta"), 1)
        self.assertIn(
            "Removing beta and permanently deleting its workspace.", stdout.getvalue()
        )

    def test_default_new_name_skips_registered_names(self):
        self.assertEqual(state.default_new_name(self.root), "dev")
        registered_sandbox(self.root, "dev")
        registered_sandbox(self.root, "dev-2")
        self.assertEqual(state.default_new_name(self.root), "dev-3")

    def test_unpublished_sandbox_cannot_displace_registered_name(self):
        original = registered_sandbox(self.root, "dev")
        staged = state.Sandbox(self.root, "f" * 16, "dev")
        staged.path.mkdir()
        staged.save(slot=1, port=24001)
        self.assertEqual([box.id for box in state.registered(self.root)], [original.id])
        with self.assertRaises(ValueError):
            state.publish(self.root, staged)
        self.assertEqual(state.select_sandbox(self.root, None).id, original.id)

    @mock.patch.object(creation_options, "discover", return_value={})
    def test_scripted_create_without_name_uses_default_name(self, discover):
        args = sb.parser().parse_args(["create", "--no-defaults"])
        with (
            mock.patch.object(
                sb, "check_prerequisites", side_effect=ValueError("stop here")
            ),
            mock.patch.object(state, "Sandbox", wraps=state.Sandbox) as sandbox_cls,
            self.assertRaisesRegex(ValueError, "stop here"),
        ):
            sb.create(args, self.root)
        self.assertEqual(sandbox_cls.call_args.args[2], "dev")
        self.assertRegex(sandbox_cls.call_args.args[1], state.SANDBOX_ID.pattern)


class WindowsPathTests(unittest.TestCase):
    def test_wsl_commands_search_only_the_powershell_windows_directory(self):
        powershell = "/mnt/c/WINDOWS/System32/WindowsPowerShell/v1.0/"
        path = f"/usr/bin:/mnt/c/WINDOWS/system32:{powershell}:/mnt/data/bin:/mnt/d/Program Files/tool"
        for distro, expected in (
            ("dev", f"/usr/bin:{powershell}:/mnt/data/bin"),
            ("", path),
        ):
            with (
                self.subTest(distro=distro),
                mock.patch.dict(os.environ, PATH=path, WSL_DISTRO_NAME=distro),
                mock.patch.object(
                    sb,
                    "main",
                    side_effect=lambda *a, expected=expected, **k: self.assertEqual(
                        os.environ["PATH"], expected
                    ),
                ),
            ):
                sb.cli(["status"])


class CommandParsingTests(unittest.TestCase):
    def test_abbreviated_flags_are_rejected(self):
        parser = sb.parser()
        for argv in (
            "--he",
            "status --det",
            "forward --lis",
            "serve app --log",
            "ssh-config --inst",
            "keyring reset --conf",
            "policy get --nam dev",
            "upgrade revert --dry",
        ):
            with (
                self.subTest(argv=argv),
                mock.patch("sys.stderr", new_callable=io.StringIO),
                self.assertRaises(SystemExit) as error,
            ):
                parser.parse_args(argv.split())
            self.assertEqual(error.exception.code, 2)

    def test_windows_ssh_launcher_hint(self):
        with (
            mock.patch.dict(os.environ, DEV_SB_WINDOWS="1"),
            mock.patch.object(sys, "argv", ["sandbox.py"]),
        ):
            self.assertEqual(state.launcher(), r".\sandbox.ps1")

    def test_explicit_sandbox_names(self):
        parser = sb.parser()
        for argv in (
            "upload --name dev src /sandbox/x",
            "backup --name dev",
            "restore --name dev a.tgz",
            "serve --name dev tool",
            "forward --name dev 3000",
            "policy get --name dev",
            "keyring status --name dev",
            "browser enable --name dev",
            "upgrade --name dev",
            "upgrade revert --name dev",
            "remove dev",
            "shell dev",
        ):
            with self.subTest(argv=argv):
                self.assertEqual(parser.parse_args(argv.split()).name, "dev")

    def test_rebuild_flags_cannot_be_ignored_by_an_upgrade_operation(self):
        for argv in (
            "upgrade --image img revert",
            "upgrade --no-rebuild revert",
            "upgrade finalize --forward 3000",
            "upgrade policy --image img",
            "upgrade policy --no-rebuild",
        ):
            with (
                self.subTest(argv=argv),
                mock.patch("sys.stderr", new_callable=io.StringIO),
                self.assertRaises(SystemExit),
            ):
                sb.main(argv.split())

    def test_upgrade_rebuild_defaults_true_and_no_rebuild_skips_image_rebuild(self):
        with (
            redirect_stdout(io.StringIO()) as help_out,
            self.assertRaises(SystemExit) as exited,
        ):
            sb.parser().parse_args(["upgrade", "--help"])
        self.assertEqual(exited.exception.code, 0)
        self.assertNotIn("--no-rebuild", help_out.getvalue())

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        base_policy = {
            "version": 1,
            "network_policies": {},
            "filesystem_policy": {"read_only": [], "read_write": []},
        }
        registered_sandbox(
            root,
            "dev",
            creation_plan={
                "selected": [],
                "custom_image": None,
                "options": [],
                "policy": base_policy,
            },
        )
        for extra_args, expected_rebuild in (([], True), (["--no-rebuild"], False)):
            with (
                self.subTest(extra_args=extra_args),
                mock.patch.object(state, "state_root", return_value=root),
                mock.patch.object(sb, "require_local_podman"),
                mock.patch.object(sb, "check_prerequisites"),
                mock.patch.object(limits, "host_totals", return_value=(8, 16.0)),
                mock.patch.object(creation_options, "discover", return_value={}),
                mock.patch.object(
                    creation_options,
                    "make_plan",
                    return_value={
                        "selected": [],
                        "custom_image": None,
                        "options": [],
                        "policy": base_policy,
                    },
                ),
                mock.patch.object(
                    sb.upgrade_ops, "live_base_policy", return_value=base_policy
                ),
                mock.patch.object(state, "reserve_host_services"),
                mock.patch.object(inventory, "workload_image_tags", return_value=set()),
                mock.patch.object(
                    inventory,
                    "allocate_services",
                    return_value={"slot": 1, "port": 24001},
                ),
                mock.patch.object(inventory, "remove"),
                mock.patch.object(sb.openshell_cli, "install"),
                mock.patch.object(
                    sb.gateway_ops,
                    "prepare_image",
                    side_effect=RuntimeError("stop here"),
                ) as prepare_image,
                mock.patch("sys.stderr", new_callable=io.StringIO),
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaisesRegex(RuntimeError, "stop here"):
                    sb.main(["upgrade", "--name", "dev", "--no-defaults", *extra_args])
                prepare_image.assert_called_once_with(rebuild=expected_rebuild)

    def test_operands_are_never_sandbox_names(self):
        parser = sb.parser()
        for argv, field, operand in (
            ("upload dev /sandbox/x", "source", Path("dev")),
            ("backup dev", "archive", Path("dev")),
            ("restore dev --options tool", "archive", Path("dev")),
            ("serve dev --stop", "program", "dev"),
            ("forward 3000", "port", "3000"),
            ("policy set dev", "file", Path("dev")),
            ("keyring reset --confirm", "operation", "reset"),
            ("browser status", "operation", "status"),
            ("upgrade policy --dry-run", "operation", "policy"),
        ):
            with self.subTest(argv=argv):
                args = parser.parse_args(argv.split())
                self.assertIsNone(args.name)
                self.assertEqual(getattr(args, field), operand)


START = sb.start  # CommandStartTests replaces it.


class CommandStartTests(unittest.TestCase):
    """Commands that work inside a sandbox start it; inspection commands never do."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        registered_sandbox(self.root, "dev")
        self.gateway = "running"
        self.workload = "stopped"
        self.start = mock.Mock()
        self.require_local_podman = mock.Mock()
        self.resume_browser = mock.Mock()
        self.open_shell = mock.Mock()
        self.metadata = mock.Mock(return_value={"phase": "Ready"})
        self.cli = mock.Mock(return_value=completed())
        for target, name, value in (
            (state, "state_root", mock.Mock(return_value=self.root)),
            (sb, "require_local_podman", self.require_local_podman),
            (sb, "start", self.start),
            (sb, "resume_browser", self.resume_browser),
            (
                inventory,
                "observed_status",
                mock.Mock(side_effect=lambda box: (self.gateway, self.workload)),
            ),
            (state, "open_shell", self.open_shell),
            (state.Sandbox, "metadata", self.metadata),
            (state.Sandbox, "cli", self.cli),
            (sb, "upload", mock.Mock()),
            (forwarding, "forward_command", mock.Mock()),
            (sb, "serve_command", mock.Mock()),
        ):
            self.enterContext(mock.patch.object(target, name, value))

    def test_stopped_sandbox_starts_only_for_work_inside_it(self):
        starting = (
            "shell",
            "upload ./src",
            "forward 3000",
            "serve app",
            "serve app --restart",
        )
        inspecting = (
            "status",
            "forward --list",
            "forward --stop 3000",
            "serve",
            "serve app --logs",
            "serve app --stop",
        )
        with redirect_stdout(io.StringIO()):
            for argv in starting + inspecting:
                with self.subTest(argv=argv):
                    self.start.reset_mock()
                    sb.main(argv.split())
                    self.assertEqual(self.start.call_count, int(argv in starting))

    def test_stopped_inspection_explains_how_to_start(self):
        for command in ("logs", "ssh-config"):
            with (
                self.subTest(command=command),
                self.assertRaisesRegex(ValueError, "dev is stopped.*start dev"),
            ):
                sb.main([command])
        self.metadata.assert_not_called()
        self.start.assert_not_called()

    def test_lint_works_offline(self):
        policy = self.root / "policy.yaml"
        policy.touch()
        self.require_local_podman.side_effect = ValueError("offline")
        sb.main(["policy", "lint", str(policy)])
        self.cli.assert_called_once_with("policy", "lint", policy.resolve())

    def test_status_distinguishes_unfinished_cleanup_from_retention(self):
        box = state.find(self.root, "dev")
        for phase in ("finalizing", "deleting_workspace"):
            box.save(removal_phase=phase)
            with redirect_stdout(io.StringIO()) as output:
                sb.main(["status", "dev"])
            self.assertIn("dev  cleanup-incomplete", output.getvalue())
            self.assertNotIn("retained", output.getvalue())

    def test_status_continues_after_incomplete_registration(self):
        broken = registered_sandbox(self.root, "broken", slot=1)
        broken.manifest.unlink()
        with redirect_stdout(io.StringIO()) as output:
            sb.main(["status"])
        self.assertIn("broken  registration=incomplete", output.getvalue())
        self.assertIn("dev  gateway=running", output.getvalue())

    def test_windows_resume_step_starts_without_connecting(self):
        with redirect_stdout(io.StringIO()):
            sb.cli(["_resume", "dev"])
        self.start.assert_called_once()
        self.resume_browser.assert_called_once()
        self.open_shell.assert_not_called()

    def test_windows_shell_requests_browser_after_ssh_started_the_workload(self):
        self.workload = "running"
        self.enterContext(
            mock.patch.object(state, "windows_launcher", return_value=True)
        )
        sb.cli(["_resume", "dev"])
        self.open_shell.assert_not_called()
        self.resume_browser.assert_called_once()
        sb.cli(["shell", "dev"])
        self.open_shell.assert_called_once()
        self.resume_browser.assert_called_once()
        self.start.assert_not_called()

    def test_shell_recovers_stopped_gateway_with_running_workload(self):
        self.gateway, self.workload = "stopped", "running"
        with redirect_stdout(io.StringIO()):
            sb.main(["shell"])
        self.start.assert_called_once()
        self.open_shell.assert_called_once()

    def ssh_proxy(self, root):
        """Run the ProxyCommand entry point with fds 1 and 2 captured; return (stdout, stderr, exec argv)."""
        executed = []
        with (
            tempfile.TemporaryFile() as out,
            tempfile.TemporaryFile() as err,
            mock.patch.object(sb.os, "execv", lambda path, argv: executed.append(argv)),
            mock.patch.dict(os.environ),
        ):
            sys.stdout.flush()
            saved = os.dup(1), os.dup(2)
            try:
                os.dup2(out.fileno(), 1)
                os.dup2(err.fileno(), 2)
                sb.ssh_proxy(sandbox_id("dev"), str(root))
                sys.stdout.flush()
            finally:
                os.dup2(saved[0], 1)
                os.dup2(saved[1], 2)
                for fd in saved:
                    os.close(fd)
            out.seek(0)
            err.seek(0)
            return out.read().decode(), err.read().decode(), executed

    def test_ssh_proxy_starts_a_stopped_sandbox_without_touching_the_ssh_stream(self):
        def start(box):
            print(f"{box.name} is running.")
            subprocess.run(
                ["sh", "-c", "echo child output; cat"], check=True
            )  # stdin must not be the stream.
            self.workload = "running"

        self.start.side_effect = start
        # The ID and state root come from the config, not DEV_SB_STATE.
        with mock.patch.object(
            state, "state_root", mock.Mock(return_value=Path("/nonexistent"))
        ):
            stdout, stderr, executed = self.ssh_proxy(self.root)
            self.assertEqual(stdout, "")
            self.assertIn("dev is running.", stderr)
            self.assertIn("child output", stderr)
            box = state.find(self.root, "dev")
            self.assertEqual(executed, [state.ssh_proxy_args(box)])
            # A second connection that waited for the lock finds it running.
            self.assertEqual(self.ssh_proxy(self.root), ("", "", executed[:1]))
        self.assertEqual(self.start.call_count, 1)

    def test_disabled_autostart_only_affects_connections_to_a_stopped_sandbox(self):
        # A record from before the setting existed starts on connect, as the test above covers.
        self.assertNotIn("ssh_autostart", state.find(self.root, "dev").record)
        with redirect_stdout(io.StringIO()) as output:
            sb.main(["autostart", "status"])
            sb.main(["autostart", "disable", "--name", "dev"])
            sb.main(["status", "dev"])
        self.assertIn(
            "dev: SSH connections start a stopped sandbox.", output.getvalue()
        )
        self.assertIn("autostart=disabled", output.getvalue())
        box = state.find(self.root, "dev")
        # An interrupted backup would restart the sandbox during recovery.
        box.save(
            backup={
                "path": str(self.root / ".sandbox-backup-gone"),
                "identity": [0, 0],
                "restart": True,
            }
        )
        self.require_local_podman.reset_mock()
        with self.assertRaisesRegex(ValueError, "autostart is disabled.*start dev"):
            self.ssh_proxy(self.root)
        self.require_local_podman.assert_called_once_with(start_machine=False)
        self.start.assert_not_called()

        self.workload = "running"
        self.assertEqual(self.ssh_proxy(self.root)[2], [state.ssh_proxy_args(box)])
        self.workload = "stopped"
        with redirect_stdout(io.StringIO()):
            sb.main(["shell"])  # Commands the user runs still start it.
        self.start.assert_called()

        self.start.reset_mock()
        with redirect_stdout(io.StringIO()):
            sb.main(["autostart", "enable"])
        self.ssh_proxy(self.root)
        self.start.assert_called()

    def test_ssh_proxy_finishes_a_start_after_its_client_gave_up(self):
        def start(box):
            os.kill(os.getpid(), signal.SIGHUP)
            print("x" * 100_000)  # More than a pipe holds.
            subprocess.run(["sh", "-c", "echo child output"], check=True)
            self.workload = "running"

        self.start.side_effect = start
        reader, writer = os.pipe()
        os.close(reader)
        saved = os.dup(2)
        previous = signal.getsignal(signal.SIGHUP)
        threads = threading.active_count()
        # The relay has ended by the time the proxy replaces this process: nothing holds its pipe.
        relayed = mock.Mock(
            side_effect=lambda *_: self.assertEqual(threading.active_count(), threads)
        )
        with (
            mock.patch.object(sb.os, "execv", relayed) as execv,
            mock.patch.dict(os.environ),
        ):
            try:
                os.dup2(writer, 2)
                sb.ssh_proxy(sandbox_id("dev"), str(self.root))
            finally:
                os.dup2(saved, 2)
                os.close(saved)
                os.close(writer)
        execv.assert_called_once()
        self.assertEqual(self.workload, "running")
        self.assertEqual(signal.getsignal(signal.SIGHUP), previous)

    def test_next_command_finishes_an_interrupted_start(self):
        # The gateway restarts the workload by itself, so it reports running all the same.
        self.workload = "running"
        box = state.find(self.root, "dev")
        with (
            mock.patch.object(sb, "start_workload", side_effect=KeyboardInterrupt),
            mock.patch.object(host_login, "stop"),
            self.assertRaises(KeyboardInterrupt),
        ):
            START(box)
        with redirect_stdout(io.StringIO()):
            self.ssh_proxy(self.root)
        self.start.assert_called_once()

        # A failure the user saw is not retried by every later command.
        with (
            mock.patch.object(sb, "start_workload", side_effect=ValueError("failed")),
            mock.patch.object(host_login, "stop"),
            self.assertRaisesRegex(ValueError, "failed"),
        ):
            START(box.load())
        self.assertNotIn("starting", box.load().record)

    def test_ssh_proxy_rejects_an_unregistered_sandbox(self):
        with self.assertRaisesRegex(ValueError, "not registered"):
            sb.ssh_proxy(sandbox_id("other"), str(self.root))

    def test_running_sandbox_is_not_restarted(self):
        self.workload = "running"
        with redirect_stdout(io.StringIO()):
            for argv in ("shell", "serve app"):
                sb.main(argv.split())
        self.start.assert_not_called()

    def test_read_only_commands_never_boot_a_machine(self):
        for argv, expected in (
            ("status", True),
            ("status --details", True),
            ("use dev", True),
            ("disk", True),
            ("disk --cleanup", True),
            ("browser status", True),
            ("browser enable", False),
            ("autostart status", True),
            ("autostart disable", False),
            ("browser --name enable status", True),
            ("browser enable --name status", False),
            ("logs --gateway", True),
            ("logs", True),
            ("forward --list", True),
            ("forward 3000", False),
            ("serve", True),
            ("serve --name dev", True),
            ("serve --name=dev", True),
            ("serve --name dev app --logs", True),
            ("serve --name dev app", False),
            ("serve app --restart", False),
            ("keyring status", True),
            ("keyring --name status reset --confirm", False),
            ("policy get", True),
            ("policy list", True),
            ("policy lint set", True),
            ("policy set get", False),
            ("policy update --remove-rule list", False),
            ("remove --dry-run", True),
            ("remove", False),
            ("upgrade revert --dry-run", True),
            ("upgrade revert", False),
            ("stop --machine", True),
            ("stop", False),
            ("shell", False),
            ("create --help", True),
            ("create", False),
        ):
            with self.subTest(argv=argv):
                self.assertEqual(sb.read_only(argv.split()), expected)


class BrowserHandoffTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.box = registered_sandbox(self.root, "dev")
        (self.box.path / browser_bridge.ENABLED).touch()

    def test_create_enables_handoff_only_where_supported(self):
        args = sb.parser().parse_args(["create", "--no-defaults"])
        for supported in (True, False):
            with (
                self.subTest(supported=supported),
                mock.patch.object(sb, "check_prerequisites"),
                mock.patch.object(limits, "host_totals", return_value=(8, 16.0)),
                mock.patch.object(creation_options, "discover", return_value={}),
                mock.patch.object(creation_menu, "summary_lines", return_value=[]),
                mock.patch.object(
                    browser_bridge, "handoff_supported", return_value=supported
                ),
                mock.patch.object(state, "reserve_host_services"),
                mock.patch.object(inventory, "workload_image_tags", return_value=set()),
                mock.patch.object(
                    sb, "provision", side_effect=RuntimeError("stop here")
                ) as provision,
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaisesRegex(RuntimeError, "stop here"):
                    sb.create(args, self.root / f"fresh-{supported}")
                self.assertIs(provision.call_args.kwargs["browser"], supported)

    _DESKTOP = object()

    def resume(self, *, windows=False, desktop=_DESKTOP, stopped=False):
        if stopped:
            self.box.save(stopped=True)
        with (
            mock.patch.object(state, "windows_launcher", return_value=windows),
            mock.patch.object(browser_bridge, "desktop", return_value=desktop),
            mock.patch.object(sb.subprocess, "Popen") as popen,
        ):
            popen.return_value.poll.return_value = 0
            popen.return_value.returncode = 0
            sb.resume_browser(self.box)
        return popen.called

    def test_service_spawns_only_on_direct_desktop_paths(self):
        self.assertTrue(self.resume())
        self.assertFalse(
            self.resume(windows=True)
        )  # sandbox.ps1 starts its own service.
        self.assertFalse(self.resume(desktop=None))  # Native Linux.
        self.assertFalse(self.resume(stopped=True))
        (self.box.path / browser_bridge.ENABLED).unlink()
        self.assertFalse(self.resume())

    def test_shell_restarts_only_a_dead_broker(self):
        def shell():
            with (
                mock.patch.object(state, "state_root", return_value=self.root),
                mock.patch.object(state, "windows_launcher", return_value=False),
                mock.patch.object(browser_bridge, "desktop", return_value=object()),
                mock.patch.object(sb, "require_local_podman"),
                mock.patch.object(sb, "resume_host_access"),
                mock.patch.object(
                    inventory, "observed_status", return_value=("running", "running")
                ),
                mock.patch.object(
                    state.Sandbox, "metadata", return_value={"phase": "Ready"}
                ),
                mock.patch.object(state, "open_shell") as opened,
                mock.patch.object(sb.subprocess, "Popen") as popen,
            ):
                popen.return_value.poll.return_value = popen.return_value.returncode = 0
                sb.main(["shell"])
            opened.assert_called_once()
            return popen.called

        (
            self.box.path / browser_bridge.ACTIVE
        ).touch()  # Left by a broker that was killed.
        self.assertTrue(shell())
        with browser_bridge.service_lock(self.box.path):
            self.assertFalse(shell())

    def test_failed_start_only_prints_a_hint(self):
        with (
            mock.patch.object(state, "windows_launcher", return_value=False),
            mock.patch.object(browser_bridge, "desktop", return_value=object()),
            mock.patch.object(sb.subprocess, "Popen") as popen,
            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            popen.return_value.poll.return_value = 1
            sb.resume_browser(self.box)
        self.assertIn("browser status --name dev", stderr.getvalue())

    def test_browser_command_rejected_on_native_linux(self):
        with (
            mock.patch.object(state, "state_root", return_value=self.root),
            mock.patch.object(browser_bridge, "desktop", return_value=None),
            self.assertRaisesRegex(ValueError, "Windows .* or macOS"),
        ):
            sb.main(["browser", "status"])

    def test_stop_machine_refuses_name_and_non_darwin(self):
        with mock.patch.object(state, "state_root", return_value=self.root):
            with self.assertRaisesRegex(ValueError, "omit NAME"):
                sb.main(["stop", "dev", "--machine"])
            with (
                mock.patch.object(sb.sys, "platform", "linux"),
                self.assertRaisesRegex(ValueError, "for macOS"),
            ):
                sb.main(["stop", "--machine"])


class ArchiveCommandTests(unittest.TestCase):
    def test_backup_publishes_after_restoring_source_state(self):
        for kind in ("running", "stopped", "removed"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                archive = Path(directory) / "dev.tar.gz"
                box = mock.Mock(
                    removal_in_progress=False, runtime_removed=kind == "removed"
                )
                box.name = "dev"
                running = kind == "running"

                def backup(source, action, stream, box=box, archive=archive):
                    self.assertIs(source, box)
                    self.assertEqual(action, "backup")
                    self.assertFalse(archive.exists())
                    stream.write(b"workspace")

                def restart(source, archive=archive):
                    self.assertFalse(archive.exists())

                with (
                    mock.patch.object(
                        inventory,
                        "observed_status",
                        return_value=("running", "running" if running else "stopped"),
                    ),
                    mock.patch.object(sb, "stop") as stop,
                    mock.patch.object(sb, "start", side_effect=restart) as start,
                    mock.patch.object(sb, "workspace_archive", side_effect=backup),
                    redirect_stdout(io.StringIO()),
                ):
                    self.assertIs(
                        sb.archive_command(box, argparse.Namespace(archive=archive)),
                        running,
                    )
                if running:
                    stop.assert_called_once_with(box)
                    start.assert_called_once_with(box)
                else:
                    start.assert_not_called()
                box.cli.assert_not_called()
                self.assertEqual(archive.read_bytes(), b"workspace")
                self.assertEqual(list(archive.parent.iterdir()), [archive])

    def test_backup_refuses_existing_file_and_dangling_symlink_before_stop(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(sb, "stop") as stop,
        ):
            archive = Path(directory) / "backup"
            archive.write_bytes(b"original")
            link = archive.with_name("link")
            link.symlink_to("missing")
            for path in (archive, link):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    sb.archive_command(mock.Mock(), argparse.Namespace(archive=path))
            stop.assert_not_called()
            self.assertEqual(archive.read_bytes(), b"original")
            self.assertTrue(link.is_symlink())

    def test_backup_archive_defaults_to_timestamped_name_in_current_directory(self):
        archive = sb.default_archive("dev", now=datetime.datetime(2026, 12, 11, 9, 5))
        self.assertEqual(archive, Path.cwd() / "dev-20261211-0905.tar.gz")

    def test_restore_populates_fresh_workspace_before_setup_and_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            peer = registered_sandbox(root, "dev")
            archive = root / "backup.tar.gz"
            archive.write_bytes(b"user data")
            args = sb.parser().parse_args(["restore", str(archive), "--no-defaults"])

            def provision(
                box, plan, custom_image, forwards, *, browser, restore_key, resources
            ):
                self.assertIsNone(
                    restore_key
                )  # A non-tar archive never blocks the restore.
                box.save(
                    slot=1, port=24001, creation_plan=creation_options.snapshot(plan)
                )

            def restore(box, action, source):
                self.assertEqual((action, source), ("restore", archive))
                (box.path / "marker").write_bytes(source.read_bytes())

            def setup(box, plan):
                self.assertEqual((box.path / "marker").read_bytes(), b"user data")
                self.assertEqual(state.select_sandbox(root, None).id, peer.id)

            with (
                mock.patch.object(sb, "check_prerequisites"),
                mock.patch.object(limits, "host_totals", return_value=(8, 16.0)),
                mock.patch.object(creation_options, "discover", return_value={}),
                mock.patch.object(state, "reserve_host_services"),
                mock.patch.object(inventory, "workload_image_tags", return_value=set()),
                mock.patch.object(sb, "provision", side_effect=provision),
                mock.patch.object(sb, "stop"),
                mock.patch.object(sb, "workspace_archive", side_effect=restore),
                mock.patch.object(sb, "start_workload"),
                mock.patch.object(state.Sandbox, "wait_for_phase"),
                mock.patch.object(state, "ssh_config"),
                mock.patch.object(keyring, "start", return_value="locked"),
                mock.patch.object(
                    sb, "finish_creation_installs", side_effect=setup
                ) as install,
                mock.patch.object(state, "prepare_ssh_config"),
                mock.patch.object(sb, "resume_browser"),
                mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
                redirect_stdout(io.StringIO()),
            ):
                sb.create(args, root)
            install.assert_called_once()
            self.assertEqual(state.select_sandbox(root, None, note=False).name, "dev-2")
            self.assertIn("keyring reset --name dev-2", stderr.getvalue())

    def test_restore_rejects_registered_destination_before_provisioning(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            existing = registered_sandbox(root, "fresh")
            archive = root / "dev.tar.gz"
            archive.touch()
            with (
                mock.patch.object(state, "state_root", return_value=root),
                mock.patch.object(sb, "require_local_podman"),
                mock.patch.object(sb, "provision") as provision,
                self.assertRaisesRegex(ValueError, "already registered"),
            ):
                sb.main(["restore", "--name", "fresh", str(archive), "--no-defaults"])
            provision.assert_not_called()
            self.assertEqual(state.find(root, "fresh").id, existing.id)


class UploadTests(unittest.TestCase):
    def test_direct_wsl_directory_on_9p_needs_staging(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            device = source.stat().st_dev
            mounts = (
                f"1 0 {os.major(device)}:{os.minor(device)} / /mnt/c rw - 9p drvfs rw\n"
            )
            with (
                mock.patch.object(state, "windows_launcher", return_value=False),
                mock.patch.object(sys, "platform", "linux"),
                mock.patch("builtins.open", mock.mock_open(read_data=mounts)),
            ):
                self.assertTrue(sb.needs_upload_staging(source))

    def test_zero_block_file_is_staged(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "sparse"
            with source.open("wb") as stream:
                stream.truncate(4096)
            with mock.patch.object(state, "windows_launcher", return_value=False):
                self.assertTrue(sb.needs_upload_staging(source))

    def test_directory_and_file_default_under_sandbox(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        project = directory / "project"
        (project / ".git").mkdir(parents=True)
        box = state.Sandbox(directory, sandbox_id("dev"), "dev")
        with (
            mock.patch.object(box, "cli") as cli,
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            sb.upload(box, project)
            sb.upload(box, project / ".git", "/sandbox/elsewhere/")
            (project / "notes.txt").write_text("x", encoding="utf-8")
            sb.upload(box, project / "notes.txt")
        self.assertEqual(
            cli.call_args_list,
            [
                mock.call(
                    "sandbox",
                    "upload",
                    "--no-git-ignore",
                    "--",
                    box.id,
                    project.resolve(),
                    "/sandbox",
                ),
                mock.call(
                    "sandbox",
                    "upload",
                    "--no-git-ignore",
                    "--",
                    box.id,
                    (project / ".git").resolve(),
                    "/sandbox/elsewhere/",
                ),
                mock.call(
                    "sandbox",
                    "upload",
                    "--no-git-ignore",
                    "--",
                    box.id,
                    (project / "notes.txt").resolve(),
                    "/sandbox/notes.txt",
                ),
            ],
        )
        self.assertIn(
            f"Uploading directory {project.resolve()} to dev:/sandbox/project",
            stdout.getvalue(),
        )
        self.assertIn("to dev:/sandbox/elsewhere/.git", stdout.getvalue())
        with self.assertRaises(FileNotFoundError):
            sb.upload(box, project / "missing")

    def test_windows_upload_stages_bytes_and_symlinks_privately_and_cleans_up(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = root / "home"
        home.mkdir()
        home = home.resolve()
        project = root / "source files"
        project.mkdir()
        data = bytes([0, 1, 13, 10, 127, 128, 255, 42, 0, 65])
        (project / "binary.dat").write_bytes(data)
        (project / "link").symlink_to("binary.dat")
        readonly = project / "readonly"
        readonly.mkdir()
        (readonly / "file").touch()
        readonly.chmod(0o555)
        self.addCleanup(readonly.chmod, 0o755)
        box = state.Sandbox(root, sandbox_id("dev"), "dev")
        staged_paths = []

        def verify(*args):
            staged = args[-2]
            staged_paths.append(staged)
            self.assertEqual(staged.parent.parent, home)
            self.assertEqual(staged.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(staged.name, current.name)
            if staged.is_dir():
                self.assertEqual((staged / "binary.dat").read_bytes(), data)
                self.assertTrue((staged / "link").is_symlink())
                self.assertEqual(os.readlink(staged / "link"), "binary.dat")
            else:
                self.assertEqual(staged.read_bytes(), data)
            self.assertEqual(args[-1], expected_destination)

        with (
            mock.patch.object(state, "windows_launcher", return_value=True),
            mock.patch.object(Path, "home", return_value=home),
            mock.patch.object(box, "cli", side_effect=verify),
        ):
            current, expected_destination = (
                project / "binary.dat",
                "/sandbox/binary.dat",
            )
            sb.upload(box, current)
            current, expected_destination = project, "/sandbox"
            sb.upload(box, current)
        self.assertTrue(all(not path.parent.exists() for path in staged_paths))
        self.assertEqual((project / "binary.dat").read_bytes(), data)

    def test_windows_upload_does_not_stage_inside_source(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = root / "home"
        home.mkdir()
        home = home.resolve()
        (home / "marker").write_bytes(b"home bytes")
        box = state.Sandbox(root, sandbox_id("dev"), "dev")

        def verify(*args):
            staged = args[-2]
            self.assertEqual(staged.parent.parent, Path("/tmp"))
            self.assertEqual((staged / "marker").read_bytes(), b"home bytes")

        with (
            mock.patch.object(state, "windows_launcher", return_value=True),
            mock.patch.object(Path, "home", return_value=home),
            mock.patch.object(box, "cli", side_effect=verify),
        ):
            sb.upload(box, home)
        self.assertEqual([path.name for path in home.iterdir()], ["marker"])

    def test_windows_upload_cleans_staging_when_upload_fails(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = root / "source"
        source.write_bytes(b"not zeroes")
        box = state.Sandbox(root, sandbox_id("dev"), "dev")
        with (
            mock.patch.object(state, "windows_launcher", return_value=True),
            mock.patch.object(Path, "home", return_value=root),
            mock.patch.object(box, "cli", side_effect=RuntimeError("upload failed")),
            self.assertRaisesRegex(RuntimeError, "upload failed"),
        ):
            sb.upload(box, source)
        self.assertEqual(list(root.iterdir()), [source])
        self.assertEqual(source.read_bytes(), b"not zeroes")


class SshIncludeTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.directory / "home"
        self.home.mkdir()
        self.enterContext(mock.patch.object(state.Path, "home", return_value=self.home))
        self.config = self.home / ".ssh/config"

    def install(self, root):
        with mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
            state.install_ssh_include(root)
        return stdout.getvalue()

    def test_creates_private_config_and_is_idempotent(self):
        root = self.home / ".local/state/openshell-dev-sb"
        self.install(root)
        self.assertEqual(
            self.config.read_text(),
            "Include ~/.local/state/openshell-dev-sb/sandboxes/*/ssh_config\n",
        )
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.config.parent.stat().st_mode & 0o777, 0o700)
        self.assertIn("already includes", self.install(root))
        self.assertEqual(self.config.read_text().count("Include"), 1)

    def test_prepends_before_wildcard_blocks_and_keeps_mode_and_symlink(self):
        root = self.directory / "custom state"
        dotfiles = self.directory / "dotfiles"
        dotfiles.mkdir()
        (dotfiles / "ssh_config").write_text("Host *\n    User me\n")
        (dotfiles / "ssh_config").chmod(0o640)
        self.config.parent.mkdir(mode=0o700)
        self.config.symlink_to(dotfiles / "ssh_config")
        self.install(root)
        expected = f'Include "{root}/sandboxes/*/ssh_config"\n\nHost *\n    User me\n'
        self.assertTrue(self.config.is_symlink())
        self.assertEqual(self.config.read_text(), expected)
        self.assertEqual((dotfiles / "ssh_config").stat().st_mode & 0o777, 0o640)
        self.assertIn("already includes", self.install(root))
        self.assertEqual(self.config.read_text(), expected)

    def test_recognizes_absolute_form_and_honours_dev_sb_state(self):
        root = self.home / "state"
        self.config.parent.mkdir()
        self.config.write_text(f"include {root}/sandboxes/*/ssh_config\nHost x\n")
        with (
            mock.patch.dict(os.environ, {"DEV_SB_STATE": str(root)}),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            sb.main(["ssh-config", "--install"])
        self.assertIn("already includes", stdout.getvalue())
        with self.assertRaisesRegex(ValueError, "omit NAME"):
            sb.main(["ssh-config", "dev", "--install"])

    def test_alias_has_hash_only_for_non_default_state(self):
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.home / "xdg")}):
            default = state.Sandbox(state.default_state_root(), "a" * 16, "dev")
            other = state.Sandbox((self.home / "state").resolve(), "a" * 16, "dev")
            self.assertEqual(state.ssh_alias(default), "openshell-dev")
            self.assertRegex(state.ssh_alias(other), r"^openshell-dev-[0-9a-f]{10}$")


class PodmanAndForwardsTests(unittest.TestCase):
    def test_disk_cleanup_scope(self):
        for dedicated in (False, True):
            for cleanup in (False, True):
                with (
                    self.subTest(dedicated=dedicated, cleanup=cleanup),
                    mock.patch.object(sys, "platform", "linux"),
                    mock.patch.object(
                        state, "windows_launcher", return_value=dedicated
                    ),
                    mock.patch.object(state, "reserve_host_services"),
                    mock.patch.object(
                        state, "run", return_value=completed("true\tfalse\t/")
                    ) as run,
                    redirect_stdout(io.StringIO()) as output,
                ):
                    sb.main(["disk"] + (["--cleanup"] if cleanup else []))
                    self.assertIn(
                        "Podman machine" if dedicated else "Podman store",
                        output.getvalue(),
                    )
                    prune = [
                        call.args for call in run.call_args_list if "prune" in call.args
                    ]
                    self.assertEqual(len(prune), int(cleanup))
                    if cleanup:
                        self.assertEqual("--filter" in prune[0], not dedicated)

    def test_image_id_normalizes_bare_hex(self):
        bare = "a" * 64
        with mock.patch.object(
            state, "run", return_value=completed(stdout=bare + "\n")
        ):
            self.assertEqual(
                inventory.image_id("openshell-dev-sb-dev:local"), f"sha256:{bare}"
            )
        with mock.patch.object(
            state, "run", return_value=completed(stdout=f"sha256:{bare}\n")
        ):
            self.assertEqual(
                inventory.image_id("openshell-dev-sb-dev:local"), f"sha256:{bare}"
            )

    def test_parse_port_spec(self):
        self.assertEqual(forwarding.parse_port_spec("3773"), (3773, 3773))
        self.assertEqual(forwarding.parse_port_spec("8080:3000"), (8080, 3000))
        for bad in ("", "0", "70000", "abc", "1:2:3", "8080:0"):
            with self.subTest(spec=bad), self.assertRaises(ValueError):
                forwarding.parse_port_spec(bad)

    def test_explicit_ports_override_modules_and_reject_conflicts(self):
        ports = forwarding.normalize_forward_specs(["8000:4096"] * 2)
        self.assertEqual(len(ports), 1)
        box = SimpleNamespace(record={"forward_ports": ports})
        plan = {"options": [{"id": "tool", "forward_ports": [4096]}]}
        self.assertEqual(forwarding.declared_forward_specs(box, plan), [(8000, 4096)])
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            forwarding.normalize_forward_specs(["8000:4096", "9000:4096"])

    def test_stop_waits_and_tracks_surviving_process(self):
        box = SimpleNamespace(
            path=Path(self.enterContext(tempfile.TemporaryDirectory()))
        )
        entries = [{"pid": 42}, {"pid": 43}]
        forwarding.save_forwards(box, entries)
        elapsed = [0]

        def active(box, entry):
            return entry["pid"] == 43 or elapsed[0] < 0.1

        with (
            mock.patch.object(forwarding, "forward_is_active", side_effect=active),
            mock.patch.object(forwarding.os, "kill") as kill,
            mock.patch.object(
                forwarding.time, "monotonic", side_effect=lambda: elapsed[0]
            ),
            mock.patch.object(
                forwarding.time,
                "sleep",
                side_effect=lambda t: elapsed.__setitem__(0, elapsed[0] + t),
            ),
        ):
            self.assertEqual(forwarding.stop_forwards(box), entries[:1])
            self.assertEqual(
                json.loads((box.path / "forwards.json").read_text()), entries[1:]
            )
            kill.assert_called_with(43, forwarding.signal.SIGKILL)
            self.assertLess(elapsed[0], 2.6)

    def test_forward_keeps_its_port_while_old_connections_close(self):
        with socket.socket() as server:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind(("127.0.0.1", 0))
            server.listen()
            port = server.getsockname()[1]
            self.assertNotEqual(forwarding.allocate_loopback_port(port), port)
            with socket.create_connection(("127.0.0.1", port)):
                # Closing the accepted side first leaves the port in FIN_WAIT/TIME_WAIT.
                server.accept()[0].close()
        self.assertEqual(forwarding.allocate_loopback_port(port), port)

    def test_forward_lifecycle_declared_list_stop_and_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            with socket.socket() as occupied:
                occupied.bind(("127.0.0.1", 0))
                occupied.listen()
                preferred = occupied.getsockname()[1]

                box = registered_sandbox(
                    Path(directory),
                    "alpha",
                    creation_plan={
                        "options": [{"id": "demo", "forward_ports": [preferred]}]
                    },
                    forward_ports=[{"local": preferred, "remote": 3001}],
                ).load()
                executable = box.path / "openshell"
                executable.write_text(
                    f"#!{sys.executable}\n"
                    "import socket, sys, time\n"
                    "host, port = sys.argv[sys.argv.index('--local') + 1].rsplit(':', 1)\n"
                    "s = socket.socket()\n"
                    "assert host == '127.0.0.1'\n"
                    "s.bind((host, int(port)))\n"
                    "s.listen()\n"
                    "time.sleep(30)\n"
                )
                executable.chmod(0o700)
                processes = []
                original_wait = forwarding._wait_for_listener

                def track_wait(process, port):
                    processes.append(process)
                    return original_wait(process, port)

                with mock.patch.object(
                    forwarding, "_wait_for_listener", side_effect=track_wait
                ):
                    try:
                        # Declared forwards start, skip occupied preferred port, and are idempotent.
                        declared = forwarding.start_declared_forwards(box)
                        self.assertEqual(len(declared), 2)
                        self.assertNotEqual(declared[0]["local_port"], preferred)
                        again = forwarding.start_forward(
                            box, preferred, preferred_local=preferred, source="declared"
                        )
                        self.assertEqual(again["pid"], declared[0]["pid"])

                        # Manual forward with different preferred local port spawns a separate listener.
                        manual = forwarding.start_forward(
                            box, 3001, preferred_local=3002
                        )
                        self.assertNotEqual(manual["pid"], declared[1]["pid"])
                        self.assertEqual(len(forwarding.load_forwards(box)), 3)

                        # Formatting and CLI listing/stopping operate on real active forwards.
                        formatted = forwarding.format_forwards(
                            forwarding.load_forwards(box)
                        )
                        self.assertIn(f"->{preferred}", formatted)
                        self.assertIn("->3001", formatted)

                        with redirect_stdout(io.StringIO()) as out:
                            forwarding.forward_command(
                                box,
                                SimpleNamespace(
                                    list=True, stop=None, stop_all=False, port=None
                                ),
                            )
                        self.assertIn(f"-> alpha:{preferred}", out.getvalue())

                        with redirect_stdout(io.StringIO()):
                            forwarding.forward_command(
                                box,
                                SimpleNamespace(
                                    list=False,
                                    stop=str(preferred),
                                    stop_all=False,
                                    port=None,
                                ),
                            )
                        self.assertEqual(len(forwarding.load_forwards(box)), 2)

                        with redirect_stdout(io.StringIO()):
                            forwarding.forward_command(
                                box,
                                SimpleNamespace(
                                    list=False, stop=None, stop_all=True, port=None
                                ),
                            )
                        self.assertEqual(forwarding.load_forwards(box), [])
                        self.assertFalse((box.path / "forwards.json").exists())
                    finally:
                        forwarding.stop_forwards(box)
                        for process in processes:
                            process.wait(timeout=2)

            # Startup failure cleans up state without leaving stale forwards.
            executable.write_text(f"#!{sys.executable}\nraise SystemExit(7)\n")
            with self.assertRaisesRegex(
                ValueError, r"exited during startup \(exit 7\).*gateway logs"
            ):
                forwarding.start_forward(box, 3000)
            self.assertEqual(forwarding.load_forwards(box), [])

            executable.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
            processes = []

            def wait_briefly(process, port):
                processes.append(process)
                return original_wait(process, port, timeout=0.15)

            with (
                mock.patch.object(
                    forwarding, "_wait_for_listener", side_effect=wait_briefly
                ),
                self.assertRaisesRegex(ValueError, "did not open"),
            ):
                forwarding.start_forward(box, 3000)
            self.assertIsNotNone(processes[0].poll())
            self.assertEqual(forwarding.load_forwards(box), [])


class ServeCommandTests(unittest.TestCase):
    def setUp(self):
        self.box = mock.Mock(
            name="box",
            removal_in_progress=False,
            is_retained=False,
            stop_confirmed=False,
        )
        self.box.name = "dev"
        self.box.id = sandbox_id("dev")
        self.box.record = {
            "creation_plan": {
                "options": [
                    {
                        "id": "app",
                        "serve": {
                            "command": [
                                "app-server",
                                "--address",
                                "127.0.0.1:{local_port}",
                            ],
                            "port": 8080,
                        },
                    },
                    {"id": "plain"},
                ]
            }
        }
        self.box.save.side_effect = lambda **fields: self.box.record.update(fields)
        self.workload = "running"
        self.enterContext(
            mock.patch.object(
                inventory,
                "observed_status",
                side_effect=lambda box: ("running", self.workload),
            )
        )

    def args(self, program=None, *, stop=False, restart=False, logs=False):
        return SimpleNamespace(program=program, stop=stop, restart=restart, logs=logs)

    def serve_args(self, call):
        argv = call.args
        return argv[argv.index(sb.SERVE_SCRIPT) + 2 :]

    def test_missing_program_and_empty_separator(self):
        for flag in ("--stop", "--restart", "--logs"):
            with self.assertRaisesRegex(ValueError, "serve PROGRAM"):
                sb.serve_command(self.box, sb.parser().parse_args(["serve", flag]))
        for argv in (["serve", "--"], ["serve", "--name", "dev", "--"]):
            self.assertTrue(sb.read_only(argv))

    def test_start_reuses_forward_and_substitutes_local_port(self):
        self.box.record["forward_ports"] = [{"local": 19080, "remote": 8080}]
        with (
            mock.patch.object(
                forwarding, "start_forward", return_value={"local_port": 18080}
            ) as forward,
            redirect_stdout(io.StringIO()) as out,
        ):
            sb.serve_command(self.box, self.args("app"))
        forward.assert_called_once_with(
            self.box, 8080, preferred_local=19080, source="declared"
        )
        argv = self.box.cli.call_args.args
        self.assertEqual(argv[:4], ("sandbox", "exec", "-n", self.box.id))
        self.assertEqual(
            self.serve_args(self.box.cli.call_args),
            ("start", "app", "app-server", "--address", "127.0.0.1:18080"),
        )
        self.assertIn("http://127.0.0.1:18080", out.getvalue())

    def test_restart_stops_before_starting(self):
        with (
            mock.patch.object(
                forwarding, "start_forward", return_value={"local_port": 18080}
            ),
            redirect_stdout(io.StringIO()),
        ):
            sb.serve_command(self.box, self.args("app", restart=True))
        actions = [self.serve_args(call)[:2] for call in self.box.cli.call_args_list]
        self.assertEqual(actions, [("stop", "app"), ("start", "app")])

    def test_started_servers_resume_until_stopped(self):
        with (
            mock.patch.object(
                forwarding, "start_forward", return_value={"local_port": 18080}
            ),
            redirect_stdout(io.StringIO()),
        ):
            sb.serve_command(self.box, self.args("app"))
            self.box.cli.reset_mock()
            sb.resume_servers(self.box)
        self.assertEqual(self.serve_args(self.box.cli.call_args)[:2], ("start", "app"))

        self.workload = "stopped"
        self.box.cli.reset_mock()
        with self.assertRaisesRegex(ValueError, "dev is stopped.*start dev"):
            sb.serve_command(self.box, self.args("app", logs=True))
        with redirect_stdout(io.StringIO()) as out:
            sb.serve_command(self.box, self.args("app", stop=True))
        self.assertIn("app is not running", out.getvalue())
        self.box.cli.assert_not_called()
        sb.resume_servers(self.box)
        self.box.cli.assert_not_called()

    def test_resume_tolerates_failures_and_removed_programs(self):
        self.box.record["serving"] = ["gone", "app"]
        with (
            mock.patch.object(
                forwarding, "start_forward", side_effect=ValueError("forward failed")
            ),
            redirect_stdout(io.StringIO()),
            mock.patch("sys.stderr", new_callable=io.StringIO) as err,
        ):
            sb.resume_servers(self.box)
        self.assertIn("Could not resume app", err.getvalue())
        self.assertNotIn("gone", err.getvalue())

    def test_stop_logs_listing_and_unknown_program(self):
        sb.serve_command(self.box, self.args("app", stop=True))
        self.assertEqual(self.serve_args(self.box.cli.call_args), ("stop", "app"))

        sb.serve_command(self.box, self.args("app", logs=True))
        self.assertEqual(self.serve_args(self.box.cli.call_args), ("logs", "app"))

        self.box.cli.return_value = completed(stdout="stopped\n")
        with redirect_stdout(io.StringIO()) as out:
            sb.serve_command(self.box, self.args())
        self.assertEqual(out.getvalue().strip(), "app  port=8080  stopped")

        self.workload = "stopped"
        self.box.cli.reset_mock()
        with self.assertRaisesRegex(ValueError, "dev is stopped.*start dev"):
            sb.serve_command(self.box, self.args("app", logs=True))
        with redirect_stdout(io.StringIO()) as out:
            sb.serve_command(self.box, self.args())
        self.assertEqual(out.getvalue().strip(), "app  port=8080  stopped")
        self.box.cli.assert_not_called()

        self.box.record = {"creation_plan": {"options": [{"id": "plain"}]}}
        with redirect_stdout(io.StringIO()) as out:
            sb.serve_command(self.box, self.args())
        self.assertIn("no servable programs", out.getvalue())

        with self.assertRaisesRegex(ValueError, "available: none"):
            sb.serve_command(self.box, self.args("plain"))

    @unittest.skipUnless(
        sys.platform.startswith("linux") and shutil.which("setsid"),
        "needs setsid and /proc",
    )
    def test_wait_for_pairing_ignores_early_listening_message(self):
        with tempfile.TemporaryDirectory() as home:
            result = subprocess.run(
                [
                    "sh",
                    "-c",
                    sb.SERVE_SCRIPT.replace("cd /sandbox", 'cd "$HOME"'),
                    "sh",
                    "start-pairing",
                    "app",
                    "sh",
                    "-c",
                    "echo 'Listening on localhost'; sleep 1.2; echo http://localhost/pair; sleep 2",
                ],
                env={"HOME": home, "PATH": os.environ["PATH"]},
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            self.assertIn("http://localhost/pair", result.stdout)

    def remote_status(self, home, pidfile_text):
        state_dir = Path(home) / ".local/state/dev-sb/serve"
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "app.pid").write_text(pidfile_text, encoding="utf-8")
        return subprocess.run(
            ["sh", "-c", sb.SERVE_SCRIPT, "sh", "status", "app"],
            env={"HOME": home, "PATH": os.environ["PATH"]},
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    @unittest.skipUnless(sys.platform.startswith("linux"), "reads /proc")
    def test_status_rejects_reused_pid(self):
        sleeper = subprocess.Popen(["sleep", "30"])
        try:
            fields = (
                Path(f"/proc/{sleeper.pid}/stat").read_text().rsplit(") ", 1)[1].split()
            )
            with tempfile.TemporaryDirectory() as home:
                self.assertEqual(
                    self.remote_status(home, f"{sleeper.pid} {fields[19]}\n"),
                    f"running (pid {sleeper.pid})",
                )
                self.assertEqual(
                    self.remote_status(home, f"{sleeper.pid} 1\n"), "stopped"
                )
                self.assertEqual(
                    self.remote_status(home, f"{sleeper.pid}\n"), "stopped"
                )
        finally:
            sleeper.kill()
            sleeper.wait()


def machine_info(machine_state, **fields):
    return {
        "Name": sb.MACHINE,
        "State": machine_state,
        "Rootful": False,
        "SSHConfig": {"RemoteUsername": "core"},
        **fields,
    }


class FakePodmanMachine:
    """Stateful stand-in for `podman machine` and `podman info`."""

    def __init__(
        self,
        initial: dict[str, Any] | None = None,
        *,
        others=(),
        version="podman version 6.0.0",
    ):
        self.machine: dict[str, Any] | None = initial
        self.version = version
        self.others: list[dict[str, Any]] = list(others)
        self.external: str | None = None

    def run(self, *args, **kwargs):
        if args == ("podman", "--version"):
            return completed(stdout=self.version + "\n")
        if args[:2] == ("podman", "ps"):
            return completed(
                stdout="external" if args[-1] == getattr(self, "external", None) else ""
            )
        if args[:2] == ("podman", "info"):
            return completed(
                stdout="true\ttrue\tunix:///run/user/501/podman/podman.sock\n"
            )
        if args[:3] == ("podman", "machine", "inspect"):
            if self.machine is None:
                return completed(returncode=125)
            return completed(stdout=json.dumps([self.machine]))
        if args[:3] == ("podman", "machine", "list"):
            entries = list(self.others)
            if self.machine is not None:
                entries.append(
                    {"Name": sb.MACHINE, "Running": self.machine["State"] == "running"}
                )
            return completed(stdout=json.dumps(entries))
        if args[:3] == ("podman", "machine", "init"):
            self.machine = machine_info("stopped")
            return completed()
        if args[:3] == ("podman", "machine", "start"):
            assert self.machine is not None
            self.machine["State"] = "running"
            return completed()
        if args[:3] == ("podman", "machine", "stop"):
            assert self.machine is not None
            self.machine["State"] = "stopped"
            return completed()
        raise AssertionError(f"Unexpected command: {args}")


# The workload log OpenShell writes when the kernel lacks Landlock (captured live with 0.1.10; unchanged in 0.1.12).
LANDLOCK_MISSING_LOG = """Error:   \u00d7 Landlock ABI probe
  \u2570\u2500\u25b6 Landlock ABI v3 or newer (Linux 6.2+) is required, but Landlock is not
      implemented (kernel lacks CONFIG_SECURITY_LANDLOCK)
"""
LANDLOCK_REASON = (
    "OpenShell reported: Landlock ABI probe: Landlock ABI v3 or newer (Linux 6.2+) is required, "
    "but Landlock is not implemented (kernel lacks CONFIG_SECURITY_LANDLOCK)."
)


class LimitTests(unittest.TestCase):
    def choose(self, saved=None, *, answers=(), host_memory=31.1, **flags):
        args = argparse.Namespace(
            **{
                "cpus": None,
                "memory": None,
                "options": [],
                "no_defaults": False,
                **flags,
            }
        )
        with (
            mock.patch.object(limits, "host_totals", return_value=(22, host_memory)),
            mock.patch.object(creation_menu, "interactive", return_value=bool(answers)),
            mock.patch("builtins.input", side_effect=list(answers)),
            redirect_stdout(io.StringIO()),
        ):
            chosen = limits.choose(args, saved or {})
        return chosen["cpus"], chosen["memory_gib"]

    def test_flags_override_saved_choices_and_prompts_override_defaults(self):
        self.assertEqual(self.choose(), (22, 26))
        self.assertEqual(self.choose(host_memory=3.8), (22, 3))
        self.assertEqual(self.choose(answers=["", ""]), (22, 26))
        self.assertEqual(self.choose(answers=["0", "8", "99", "12"]), (8, 12))
        saved = {"cpus": 4, "memory_gib": 64}
        self.assertEqual(self.choose(saved), (4, 31))  # The host may have shrunk.
        self.assertEqual(self.choose(saved, memory=10), (4, 10))
        with self.assertRaisesRegex(ValueError, "--memory must be between 1 and 31"):
            self.choose(memory=32)


class LandlockStartupFailureTests(unittest.TestCase):
    """create names Landlock when OpenShell's workload exits for lack of it."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop("DEV_SB_WINDOWS", None)
        os.environ.pop("CONTAINER_CONNECTION", None)

    def provision(self, workload_log, *, remote=False):
        box = state.Sandbox(self.root, sandbox_id("dev"), "dev")
        box.path.mkdir(parents=True)
        (box.path / "openshell").touch(mode=0o700)
        plan = {"selected": [], "custom_image": None, "options": [], "policy": {}}

        def podman(*args, **kwargs):
            if (
                args[:3] == ("podman", "ps", "-aq")
                and f"label=openshell.ai/sandbox-name={box.id}" in args
            ):
                return completed(stdout="d33ff79719da\n")
            if args[:3] == ("podman", "logs", "d33ff79719da"):
                return completed(
                    stderr=workload_log
                )  # OpenShell writes its report to stderr.
            return completed()

        def openshell(*args, **kwargs):
            if args[:2] == ("sandbox", "create"):
                raise subprocess.CalledProcessError(1, ["openshell", *args])
            return completed()

        with (
            mock.patch.object(
                sb.inventory,
                "allocate_services",
                return_value={"slot": 1, "port": 24001},
            ),
            mock.patch.object(sb.openshell_cli, "install"),
            mock.patch.object(sb.gateway_ops, "prepare_image"),
            mock.patch.object(
                sb.inventory, "image_id", return_value="sha256:" + "a" * 64
            ),
            mock.patch.object(state, "run", side_effect=podman),
            mock.patch.object(
                state.Sandbox,
                "cli",
                autospec=True,
                side_effect=lambda _, *a, **k: openshell(*a, **k),
            ),
            mock.patch.object(sb.gateway_ops.Gateway, "create"),
            mock.patch.object(sb, "PODMAN_REMOTE", remote),
        ):
            sb.provision(box, plan, None, [], browser=False)

    def test_native_linux_names_landlock_and_the_kernel_fix(self):
        with self.assertRaises(ValueError) as raised:
            self.provision(LANDLOCK_MISSING_LOG)
        message = str(raised.exception)
        self.assertTrue(
            message.startswith(
                "dev could not start because Landlock is unavailable in this Linux kernel"
            )
        )
        self.assertIn(LANDLOCK_REASON, message)
        self.assertIn("lsm=", message)

    def test_wsl_points_at_the_wsl_kernel(self):
        os.environ["DEV_SB_WINDOWS"] = "1"
        with self.assertRaisesRegex(
            ValueError, r"unavailable in the WSL 2 kernel.*wsl --update"
        ):
            self.provision(LANDLOCK_MISSING_LOG)

    def test_macos_points_at_the_podman_machine(self):
        os.environ["CONTAINER_CONNECTION"] = sb.MACHINE
        with self.assertRaisesRegex(
            ValueError,
            rf"unavailable in the {sb.MACHINE} machine.*machine kernel first.*permanently deletes all workspaces",
        ):
            self.provision(LANDLOCK_MISSING_LOG, remote=True)

    def test_other_startup_failures_keep_openshell_error(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.provision("Error:   \u00d7 image entrypoint not found\n")


class ForwardAndLauncherTests(unittest.TestCase):
    def test_forward_matches_argv_tail_only(self):
        box = state.Sandbox(Path("/state"), sandbox_id("dev"), "dev")
        entry = {"pid": 1234, "local_port": 18080, "remote_port": 8080}
        tail = forwarding.forward_args(box, 18080, 8080)[1:]
        for argv, expected in (
            (["/other/openshell", *tail], True),
            (["sh", "/state/openshell", *tail], True),
            (["/state/openshell", *tail[:-1], "peer"], False),
            (["sleep", "30"], False),
        ):
            with (
                self.subTest(argv=argv),
                mock.patch.object(forwarding.Path, "exists", return_value=True),
                mock.patch.object(
                    forwarding.Path,
                    "read_bytes",
                    return_value="\0".join(argv).encode() + b"\0",
                ),
            ):
                self.assertEqual(forwarding.forward_is_active(box, entry), expected)
            ps = completed(stdout=" ".join(argv) + "\n")
            with (
                self.subTest(argv=argv, ps=True),
                mock.patch.object(forwarding.Path, "exists", return_value=False),
                mock.patch.object(forwarding.subprocess, "run", return_value=ps),
            ):
                self.assertEqual(forwarding.forward_is_active(box, entry), expected)

    def test_remote_podman_uses_machine_socket_without_host_checks(self):
        info = completed(stdout="true\ttrue\tunix:///run/user/501/podman/podman.sock\n")
        with (
            mock.patch.object(sb.sys, "platform", "linux"),
            mock.patch.object(sb.shutil, "which", return_value="/usr/bin/podman"),
            mock.patch.object(state, "run", return_value=info),
            mock.patch.object(sb, "PODMAN_SOCKET", None),
        ):
            self.assertEqual(
                sb.require_local_podman(), "/run/user/501/podman/podman.sock"
            )
            self.assertEqual(sb.PODMAN_SOCKET, "/run/user/501/podman/podman.sock")

    def test_macos_machine_lifecycle_and_start_gating(self):
        # start_machine=False never initializes a missing machine or starts a stopped one.
        missing = FakePodmanMachine(None)
        with (
            mock.patch.object(sb.sys, "platform", "darwin"),
            mock.patch.object(sb.shutil, "which", return_value="/usr/bin/podman"),
            mock.patch.object(state, "run", side_effect=missing.run),
        ):
            with self.assertRaisesRegex(ValueError, "does not exist yet"):
                sb.require_local_podman(start_machine=False)
            self.assertIsNone(missing.machine)

            # start_machine=True initializes and starts it.
            with redirect_stdout(io.StringIO()):
                sb.require_local_podman(start_machine=True)
            assert missing.machine is not None
            self.assertEqual(missing.machine["State"], "running")

        stopped = FakePodmanMachine(machine_info("stopped"))
        with (
            mock.patch.object(sb.sys, "platform", "darwin"),
            mock.patch.object(sb.shutil, "which", return_value="/usr/bin/podman"),
            mock.patch.object(state, "run", side_effect=stopped.run),
        ):
            assert stopped.machine is not None
            with self.assertRaisesRegex(ValueError, "is stopped"):
                sb.require_local_podman(start_machine=False)
            self.assertEqual(stopped.machine["State"], "stopped")
            sb.require_local_podman(start_machine=True)
            self.assertEqual(stopped.machine["State"], "running")

        # Another running machine blocks starting the dedicated one.
        competing = FakePodmanMachine(
            machine_info("stopped"), others=[{"Name": "other", "Running": True}]
        )
        assert competing.machine is not None
        with (
            mock.patch.object(state, "run", side_effect=competing.run),
            self.assertRaisesRegex(ValueError, "podman machine stop other"),
        ):
            sb.require_machine(start=True)
        self.assertEqual(competing.machine["State"], "stopped")

    def test_macos_machine_needs_podman_6_only_to_create_or_start(self):
        def require(machine_state, version, *, start=True):
            vm = FakePodmanMachine(
                machine_info(machine_state) if machine_state else None, version=version
            )
            with (
                mock.patch.object(state, "run", side_effect=vm.run),
                redirect_stdout(io.StringIO()),
            ):
                try:
                    sb.require_machine(start=start)
                except ValueError as error:
                    return vm.machine and vm.machine["State"], str(error)
            assert vm.machine is not None
            return vm.machine["State"], None

        for initial in (None, "stopped"):
            for found in ("5.8.2", "5.9.0-rc1", "4.9.3"):
                with self.subTest(initial=initial, found=found):
                    final, error = require(initial, f"podman version {found}")
                    self.assertEqual(final, initial)
                    self.assertIn(
                        f"requires Podman 6 or later, but Podman {found} is installed",
                        error,
                    )
            # Unreadable output does not block a client that may work.
            for version in (
                "podman version 6.0.0-rc1",
                "podman version 10.1",
                "podman version 6.1.0\nAPI version 5.8.0",
                "custom build",
                "",
            ):
                with self.subTest(initial=initial, version=version):
                    self.assertEqual(require(initial, version), ("running", None))
        self.assertEqual(require("running", "podman version 5.8.2"), ("running", None))
        self.assertIn(
            "is stopped", require("stopped", "podman version 5.8.2", start=False)[1]
        )

    def test_upgrade_operations_boot_only_for_writes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        upgrade_pair(root)
        for operation in ("revert", "finalize", "policy"):
            for dry in (True, False):
                vm = FakePodmanMachine(machine_info("stopped"))
                assert vm.machine is not None
                argv = ["upgrade", operation] + (["--dry-run"] if dry else [])
                with (
                    self.subTest(argv=argv),
                    mock.patch.dict(os.environ),
                    mock.patch.object(sb.sys, "platform", "darwin"),
                    mock.patch.object(
                        sb.shutil, "which", return_value="/usr/bin/podman"
                    ),
                    mock.patch.object(state, "state_root", return_value=root),
                    mock.patch.object(state, "run", side_effect=vm.run),
                    mock.patch.object(sb.upgrade_ops, "finish_upgrade"),
                    mock.patch.object(sb.upgrade_ops, "upgrade_policy"),
                    mock.patch.object(sb, "resume", return_value=False),
                ):
                    if dry:
                        with self.assertRaisesRegex(ValueError, "stopped"):
                            sb.main(argv)
                    else:
                        sb.main(argv)
                    self.assertEqual(
                        vm.machine["State"], "stopped" if dry else "running"
                    )

    def test_stop_machine_refuses_running_sandboxes_and_stops_when_idle(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        registered_sandbox(root, "alpha")
        vm = FakePodmanMachine(machine_info("running"))
        assert vm.machine is not None
        with (
            mock.patch.object(sb.sys, "platform", "darwin"),
            mock.patch.object(sb.shutil, "which", return_value="/usr/bin/podman"),
            mock.patch.object(state, "run", side_effect=vm.run),
        ):
            with (
                mock.patch.object(
                    inventory, "observed_status", return_value=("running", "running")
                ),
                self.assertRaisesRegex(
                    ValueError, "Stop the running sandboxes first: alpha"
                ),
            ):
                sb.stop_machine(root)
            self.assertEqual(vm.machine["State"], "running")

            with mock.patch.object(
                inventory, "observed_status", return_value=("stopped", "stopped")
            ):
                for label in (
                    "openshell-dev-sb.project",
                    "openshell.ai/isolation-role=sandbox",
                ):
                    vm.external = "label=" + label
                    with self.assertRaisesRegex(ValueError, "managed containers"):
                        sb.stop_machine(root)
                    self.assertEqual(vm.machine["State"], "running")
                vm.external = None
                sb.stop_machine(root)
            self.assertEqual(vm.machine["State"], "stopped")

            # Calling stop_machine when already stopped is a no-op.
            with redirect_stdout(io.StringIO()) as out:
                sb.stop_machine(root)
            self.assertIn("not running", out.getvalue())

    def test_host_service_reservation_uses_file_lock_off_linux(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(state.sys, "platform", "darwin"),
            mock.patch.object(state.tempfile, "gettempdir", return_value=directory),
        ):
            with state.reserve_host_services():
                with state.reserve_host_services(skip_busy=True) as acquired:
                    self.assertFalse(acquired)
                with (
                    self.assertRaisesRegex(ValueError, "Another creation"),
                    state.reserve_host_services(),
                ):
                    pass
            with state.reserve_host_services():
                pass

    def test_running_sandbox_as_main_does_not_double_load_sandbox_module(self):
        script = str(Path(__file__).resolve().parents[2] / "scripts/sandbox.py")
        saved_sandbox = sys.modules.pop("sandbox", None)
        try:
            with (
                mock.patch.object(sys, "argv", [script, "--help"]),
                redirect_stdout(io.StringIO()),
                self.assertRaises(SystemExit) as exited,
            ):
                runpy.run_path(script, run_name="__main__")
            self.assertEqual(exited.exception.code, 0)
            self.assertNotIn("sandbox", sys.modules)
        finally:
            if saved_sandbox is not None:
                sys.modules["sandbox"] = saved_sandbox

    def test_launcher_hint_follows_entry_point(self):
        with mock.patch.object(state.sys, "argv", [".\\sandbox.ps1"]):
            self.assertEqual(state.launcher(), ".\\sandbox.ps1")
        with (
            mock.patch.object(state.sys, "argv", ["scripts/sandbox.py"]),
            mock.patch.dict(os.environ),
        ):
            os.environ.pop("DEV_SB_LAUNCHER", None)
            self.assertEqual(state.launcher(), "python3 scripts/sandbox.py")
            os.environ["DEV_SB_LAUNCHER"] = "./sandbox"
            self.assertEqual(state.launcher(), "./sandbox")
            self.assertTrue(sb.parser().format_usage().startswith("usage: ./sandbox "))

    def test_shim_follows_symlinks_and_reports_invocation(self):
        repo = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as directory:
            bin_dir = Path(directory) / "bin"
            bin_dir.mkdir()
            (bin_dir / "sandbox").symlink_to(repo / "sandbox")
            env = {
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "DEV_SB_STATE": directory,
            }
            for command, hint in (
                (["sandbox"], "sandbox"),
                ([str(repo / "sandbox")], str(repo / "sandbox")),
            ):
                with self.subTest(command=command):
                    result = subprocess.run(
                        [*command, "shell"],
                        cwd=directory,
                        env=env,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(
                        result.stderr,
                        f"sandbox: No sandboxes are registered. Run {hint} create to make one.\n",
                    )


if __name__ == "__main__":
    unittest.main()
