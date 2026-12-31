import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import creation_options
import forwarding
import inventory
import keyring
import sandbox as sb
import state
from sandbox_fixtures import (
    VALID_WORKLOAD_ID,
    completed,
    gateway_container,
    staged_sandbox,
    workload_container,
    workspace_volume,
)


class RecoveryTests(unittest.TestCase):
    identity = VALID_WORKLOAD_ID

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.s = staged_sandbox(self.root, "one", creation_requested=False)

    def test_remove_quiescent_failed_workload(self):
        self.s.save(workload_id=self.identity, creation_requested=True)
        (self.s.path / "openshell").touch(mode=0o700)
        (self.s.path / "gateway.local.toml").touch()
        with (
            patch.object(self.s, "gateway") as gateway,
            patch.object(
                self.s, "metadata", return_value={"id": self.identity, "phase": "Error"}
            ),
            patch.object(
                inventory,
                "discover_services",
                return_value=[gateway_container(self.s, running=True)],
            ),
            patch.object(inventory, "podman_containers", return_value=[]),
            patch.object(
                inventory,
                "podman_volumes",
                return_value=[workspace_volume(self.identity)],
            ),
            patch.object(state, "run", return_value=completed()),
        ):
            inventory.remove(self.s, False, stop=sb.stop)
        gateway.stop.assert_called_once()
        self.assertTrue(self.s.load().is_retained)

    def test_error_phase_cannot_hide_running_workload(self):
        self.s.save(workload_id=self.identity)
        with (
            patch.object(self.s, "gateway") as gateway,
            patch.object(
                self.s, "metadata", return_value={"id": self.identity, "phase": "Error"}
            ),
            patch.object(
                inventory,
                "workload_containers",
                return_value=[{"State": {"Running": True, "Status": "running"}}],
            ),
            patch.object(inventory, "has_workload", return_value=True),
            patch.object(self.s, "cli", return_value=completed()),
            patch.object(sb.time, "monotonic", side_effect=range(0, 1000, 5)),
            patch.object(sb.time, "sleep"),
            patch.object(
                inventory, "observed_status", return_value=("running", "error")
            ),
            self.assertRaisesRegex(ValueError, "one is not stopped"),
        ):
            sb.stop(self.s)
        gateway.stop.assert_not_called()
        self.assertFalse(self.s.stop_confirmed)

    def test_incomplete_removal_blocks_stop_and_backup(self):
        for phase in ("runtime", "finalizing", "deleting_workspace"):
            self.s.save(removal_phase=phase)
            for operation in (
                sb.stop,
                inventory.idle_workspace,
                lambda box: sb.archive_command(box, None),
            ):
                with (
                    self.subTest(phase=phase, operation=operation),
                    self.assertRaisesRegex(ValueError, "Retry .*remove one"),
                ):
                    operation(self.s)

    def test_invalid_peer_names_registration(self):
        peer = staged_sandbox(self.root, "peer", slot=1)
        state.publish(self.root, peer)
        peer.manifest.write_text("invalid")
        with self.assertRaisesRegex(ValueError, "peer.*status --details"):
            inventory.workload_resources(self.s, self.identity)

    def test_inventory_reports_attempt_and_backup(self):
        self.s.save(backup={"path": "/tmp/partial"})
        state.publish(self.root, self.s)
        state.record_attempt(self.root, staged_sandbox(self.root, "next", slot=1))
        with (
            patch.object(inventory, "podman_containers", return_value=[]),
            patch.object(inventory, "podman_volumes", return_value=[]),
            patch.object(inventory, "workload_image_tags", return_value=set()),
            redirect_stdout(io.StringIO()) as output,
        ):
            inventory.detailed_list(self.root)
        self.assertIn("Pending attempt: next", output.getvalue())
        self.assertIn("Pending backup: /tmp/partial", output.getvalue())

    def test_live_gateway_identity_mismatch_preserves_workspace_and_registration(self):
        self.s.save(creation_requested=True, workload_id=self.identity)
        state.publish(self.root, self.s)
        (self.s.path / "openshell").touch(mode=0o700)
        (self.s.path / "gateway.local.toml").touch()
        other = completed('{"id":"01234567-89ab-cdef-0123-456789abcdef"}')
        with (
            patch.object(
                inventory,
                "discover_services",
                return_value=[gateway_container(self.s, running=True)],
            ),
            patch.object(inventory, "podman_containers", return_value=[]),
            patch.object(
                inventory,
                "podman_volumes",
                return_value=[workspace_volume(self.identity)],
            ),
            patch.object(self.s, "gateway"),
            patch.object(self.s, "cli", return_value=other),
            patch.object(state, "run") as run,
            self.assertRaisesRegex(ValueError, "different workload identity"),
        ):
            inventory.remove(
                self.s, True, stop=lambda box: self.fail("unexpected stop")
            )
        run.assert_not_called()
        self.assertEqual(state.find(self.root, "one").load().record, self.s.record)
        self.assertNotIn("removal_phase", self.s.record)

    def test_before_request_cleanup_preserves_peer(self):
        peer = self.s.path.parent / "peer"
        peer.mkdir()
        (peer / "marker").write_text("intact")
        with (
            patch.object(self.s, "gateway") as gateway,
            patch.object(state, "run", return_value=completed()),
        ):
            inventory.remove(self.s, False)
        self.assertFalse(gateway.mock_calls)
        self.assertFalse(self.s.manifest.exists())
        self.assertEqual((peer / "marker").read_text(), "intact")

    def test_pruned_containers_leave_workspace_recoverable(self):
        self.s.save(
            creation_requested=True,
            workload_id=self.identity,
            image_id="a" * 64,
            stopped=True,
        )
        (self.s.path / "openshell").touch(mode=0o700)
        (self.s.path / "gateway.local.toml").touch()
        workspace, *runtime = inventory.expected_workload_volumes(self.identity)
        volumes = {
            name: workspace_volume(self.identity) | {"Name": name}
            for name in (workspace, *runtime)
        }
        secrets = {
            f"openshell-{kind}-{self.identity}"
            for kind in ("token", "tls-ca", "resolver")
        }
        remaining = []

        def run(*args, **kwargs):
            if args[:3] == ("podman", "secret", "rm"):
                secrets.difference_update(args)
                return
            self.assertEqual(args[:3], ("podman", "volume", "rm"))
            del volumes[args[3]]

        with (
            patch.object(
                inventory,
                "podman_containers",
                side_effect=lambda expr: (
                    remaining if state.WORKLOAD_LABEL in expr else []
                ),
            ),
            patch.object(
                inventory,
                "podman_volumes",
                side_effect=lambda expr: list(volumes.values()),
            ),
            patch.object(inventory, "workload_image_tags", return_value=set()),
            patch.object(state, "run", side_effect=run),
        ):
            with self.assertRaisesRegex(ValueError, "missing.*backup --name one"):
                sb.start(self.s)
            self.assertEqual(inventory.idle_workspace(self.s), workspace)
            # A partial loss is not a prune, so its ownership stays unverified.
            remaining = [workload_container(self.s)]
            remaining[0]["State"]["Status"] = "exited"
            for action in (
                inventory.idle_workspace,
                lambda box: inventory.remove(box, True),
            ):
                with self.assertRaisesRegex(ValueError, "[Mm]issing"):
                    action(self.s)
            remaining = []
            inventory.remove(self.s, False)
            self.assertEqual(set(volumes), {workspace})
            self.assertEqual(secrets, set())
            self.assertTrue(self.s.load().is_retained)
            self.assertEqual(inventory.idle_workspace(self.s), workspace)

    def test_start_requires_interrupted_removal_to_finish(self):
        self.s.save(removal_phase="runtime")
        with (
            patch.object(self.s, "gateway") as gateway,
            self.assertRaisesRegex(ValueError, "remove one"),
        ):
            sb.start(self.s)
        self.assertFalse(gateway.mock_calls)

    def test_retry_after_workload_removal(self):
        self.s.save(
            creation_requested=True, workload_id=self.identity, removal_phase="runtime"
        )
        with (
            patch.object(self.s, "gateway") as gateway,
            patch.object(inventory, "podman_containers", return_value=[]),
            patch.object(
                inventory,
                "podman_volumes",
                return_value=[workspace_volume(self.identity)],
            ),
            patch.object(state, "run", return_value=completed()),
        ):
            inventory.remove(self.s, False)
        self.assertFalse(gateway.mock_calls)
        self.assertEqual(self.s.load().record["removal_phase"], "retained")
        self.assertTrue(self.s.manifest.exists())

    def test_empty_list_quiesces_gateway_before_check(self):
        self.s.save(creation_requested=True)
        (self.s.path / "openshell").touch(mode=0o700)
        (self.s.path / "gateway.local.toml").touch()
        removed = []

        def fake_run(*args, **kwargs):
            if args[:2] == ("podman", "rm"):
                removed.append(args[-1])
            return completed()

        with (
            patch.object(self.s, "gateway") as gateway,
            patch.object(self.s, "cli", return_value=completed()),
            patch.object(
                inventory, "podman_containers", return_value=[gateway_container(self.s)]
            ),
            patch.object(state, "run", side_effect=fake_run),
        ):
            inventory.remove(self.s, False)
        self.assertTrue(gateway.start.called)
        self.assertTrue(gateway.stop.called)
        self.assertIn("gateway-id", removed)
        self.assertFalse(self.s.manifest.exists())

    def test_interrupted_down_retries_without_gateway_restart(self):
        self.s.save(
            creation_requested=True, workload_id=self.identity, removal_phase="runtime"
        )
        with (
            patch.object(self.s, "gateway") as gateway,
            patch.object(
                inventory,
                "podman_containers",
                side_effect=lambda label: (
                    [gateway_container(self.s)] if state.PROJECT_LABEL in label else []
                ),
            ),
            patch.object(
                inventory,
                "podman_volumes",
                return_value=[workspace_volume(self.identity)],
            ),
            patch.object(
                state,
                "run",
                side_effect=[OSError("interrupted"), completed(), completed()],
            ),
        ):
            with self.assertRaises(OSError):
                inventory.remove(self.s, False)
            self.assertEqual(self.s.load().record["removal_phase"], "runtime")
            inventory.remove(self.s, False)
        self.assertFalse(gateway.mock_calls)
        self.assertEqual(self.s.load().record["removal_phase"], "retained")

    def test_start_refuses_missing_workload_identity(self):
        with (
            patch.object(self.s, "gateway") as gateway,
            self.assertRaisesRegex(ValueError, "identity.*one"),
        ):
            sb.start(self.s)
        self.assertFalse(gateway.mock_calls)

    def test_stop_waits_for_reconciliation_after_gateway_restart(self):
        self.s.save(creation_requested=True, workload_id=self.identity)
        stopped_commands = []

        def fake_cli(*args, **kwargs):
            stopped_commands.append(args)
            return completed()

        with (
            patch.object(
                inventory, "observed_status", return_value=("stopped", "unknown")
            ),
            patch.object(forwarding, "stop_forwards"),
            patch.object(sb.time, "sleep"),
            patch.object(self.s, "gateway") as gateway,
            patch.object(
                self.s,
                "metadata",
                side_effect=[{"phase": "Provisioning"}, {"phase": "Ready"}],
            ),
            patch.object(self.s, "wait_for_phase") as wait_for_phase,
            patch.object(
                inventory,
                "workload_containers",
                return_value=[{"State": {"Running": False, "Status": "exited"}}],
            ),
            patch.object(inventory, "has_workload", return_value=True),
            patch.object(self.s, "cli", side_effect=fake_cli),
        ):
            sb.stop(self.s)

        self.assertTrue(gateway.start.called)
        self.assertTrue(gateway.stop.called)
        self.assertEqual(stopped_commands, [("sandbox", "stop", "--", self.s.id)])
        wait_for_phase.assert_called_once()
        self.assertTrue(self.s.load().record["stopped"])

    def test_running_supervisor_blocks_all_deletion(self):
        self.s.save(
            creation_requested=True, workload_id=self.identity, removal_phase="runtime"
        )
        labels = {
            "openshell.managed": "true",
            state.WORKLOAD_LABEL: self.identity,
            "openshell.ai/isolation-role": "supervisor",
        }
        container = {
            "Id": "supervisor",
            "Config": {"Labels": labels},
            "State": {"Running": True, "Status": "running"},
        }
        with (
            patch.object(self.s, "gateway") as gateway,
            patch.object(
                inventory,
                "podman_containers",
                side_effect=lambda label: (
                    [container] if state.WORKLOAD_LABEL in label else []
                ),
            ),
            patch.object(state, "run", return_value=completed()) as run,
            self.assertRaisesRegex(ValueError, "not stopped"),
        ):
            inventory.remove(self.s, False)
        self.assertFalse(gateway.mock_calls)
        self.assertFalse(
            any(args.args[:2] == ("podman", "rm") for args in run.call_args_list)
        )

    def test_start_refreshes_services_without_reinstalling_tools(self):
        plan = creation_options.make_plan(
            {
                "tool": {
                    "id": "tool",
                    "install": {"command": "install-tool", "timeout": 1},
                },
            },
            ["tool"],
        )
        self.s.save(
            creation_requested=True,
            workload_id=self.identity,
            creation_plan=creation_options.snapshot(plan),
        )
        state.publish(self.root, self.s)
        with (
            patch.object(self.s, "gateway") as gateway,
            patch.object(sb, "refresh_browser_hook") as hook,
            patch.object(self.s, "metadata", return_value={"phase": "Ready"}),
            patch.object(self.s, "wait_for_phase"),
            patch.object(state, "prepare_ssh_config") as ssh,
            patch.object(keyring, "start") as keyring_start,
            patch.object(self.s, "cli") as cli,
        ):
            gateway.start.return_value = False
            sb.start(self.s)
        ssh.assert_called_once()
        keyring_start.assert_called_once()
        hook.assert_called_once_with(self.s)
        cli.assert_not_called()

    def test_unknown_workload_refuses_cleanup(self):
        self.s.save(
            creation_requested=True, workload_id=self.identity, removal_phase="runtime"
        )
        with (
            patch.object(self.s, "gateway"),
            patch.object(self.s, "cli", return_value=completed()),
            patch.object(
                inventory,
                "podman_containers",
                side_effect=lambda label: (
                    [{"Config": {"Labels": {}}, "State": {}}]
                    if state.WORKLOAD_LABEL in label
                    else []
                ),
            ),
            patch.object(state, "run", return_value=completed()),
            self.assertRaisesRegex(ValueError, "Unidentified container"),
        ):
            inventory.remove(self.s, False)
        self.assertTrue(self.s.manifest.exists())

    def test_stopped_gateway_without_workload_id_is_not_started_by_preview(self):
        self.s.save(creation_requested=True)
        (self.s.path / "openshell").touch(mode=0o700)
        (self.s.path / "gateway.local.toml").touch()
        with (
            redirect_stdout(io.StringIO()) as output,
            patch.object(
                inventory, "podman_containers", return_value=[gateway_container(self.s)]
            ),
            patch.object(state, "run", return_value=completed()),
            patch.object(self.s, "gateway") as gateway,
        ):
            inventory.preview_removal(self.s, False)
        self.assertFalse(gateway.mock_calls)
        self.assertIn("would start the gateway", output.getvalue())
        self.assertIn("no registered workload ID", output.getvalue())

    def test_inventory_distinguishes_incomplete_failed_and_confirmed_stop(self):
        self.s.save(workload_id=self.identity, stopped=True)
        gateway = gateway_container(self.s)
        workloads = [
            {
                "Name": role,
                "Config": {"Labels": {"openshell.ai/isolation-role": role}},
                "State": {"Status": "exited", "Running": False, "ExitCode": 137},
            }
            for role in ("sandbox", "supervisor")
        ]
        workspace, *runtime = inventory.expected_workload_volumes(self.identity)
        for resources in (
            ([], None, [], [], []),
            ([gateway], gateway, workloads[:1], runtime, [workspace]),
            ([gateway], gateway, workloads, [], [workspace]),
            ([gateway], gateway, workloads, runtime, []),
        ):
            with self.subTest(resources=resources):
                self.assertIn(
                    "incomplete", inventory.inventory_state(self.s, *resources)
                )
        resources = ([gateway], gateway, workloads, runtime, [workspace])
        self.assertEqual(inventory.inventory_state(self.s, *resources), "stopped")
        self.assertEqual(
            inventory.container_description(workloads[0], stop_confirmed=True),
            "sandbox (stopped, exit code 137)",
        )
        self.s.save(stopped=False)
        self.assertEqual(inventory.inventory_state(self.s, *resources), "failed")
        self.assertEqual(
            inventory.container_description(workloads[0]),
            "sandbox (failed, exit code 137)",
        )
        workloads[0]["State"] = {
            "Status": "running",
            "Running": True,
            "ExitCode": 0,
            "OOMKilled": True,
        }
        self.assertEqual(
            inventory.container_description(workloads[0]),
            "sandbox (running, has run out of memory)",
        )

    def test_read_only_commands_can_inspect_podman_without_gateway_socket(self):
        root = self.root
        state.publish(root, self.s)
        missing = root / "missing.sock"
        podman_info = completed(stdout=f"true\tfalse\t{missing}\n")
        with (
            patch.object(state, "state_root", return_value=root),
            patch.object(sb.sys, "platform", "linux"),
            patch.object(sb.shutil, "which", return_value="/usr/bin/podman"),
            patch.object(state, "run", return_value=podman_info),
            patch.object(inventory, "detailed_list") as listing,
            patch.object(inventory, "preview_removal") as preview,
            patch.object(inventory, "remove") as remove,
        ):
            sb.main(["status", "--details"])
            listing.assert_called_once_with(root)
            sb.main(["remove", "one", "--dry-run"])
            self.assertEqual(preview.call_args.args[0].name, "one")
            with self.assertRaisesRegex(ValueError, "socket is missing"):
                sb.main(["remove", "one"])
            remove.assert_not_called()

    def test_invalid_registry_keeps_discovered_resources_visible_and_unverified(self):
        for contents in ("{", "{}"):
            (self.root / "registry.json").write_text(contents)
            with (
                self.subTest(contents=contents),
                redirect_stdout(io.StringIO()) as output,
                redirect_stderr(io.StringIO()) as errors,
                patch.object(inventory, "podman_containers", return_value=[]),
                patch.object(
                    inventory,
                    "podman_volumes",
                    return_value=[workspace_volume(self.identity)],
                ),
                patch.object(inventory, "workload_image_tags", return_value=set()),
            ):
                inventory.detailed_list(self.root)
                self.assertIn("registry.json", errors.getvalue())
                self.assertIn("unverified", errors.getvalue())
                self.assertIn(
                    f"Unidentified workload ({self.identity})", output.getvalue()
                )
                with self.assertRaises(ValueError):
                    state.publish(self.root, self.s)

    def test_inventory_finds_gateway_after_state_directory_is_deleted(self):
        self.s.manifest.unlink()
        self.s.path.rmdir()
        root = self.root
        tag = inventory.workload_image_ref(self.s)
        with (
            redirect_stdout(io.StringIO()) as output,
            patch.object(
                inventory,
                "podman_containers",
                side_effect=lambda label: (
                    [gateway_container(self.s)] if state.PROJECT_LABEL in label else []
                ),
            ),
            patch.object(
                inventory,
                "podman_volumes",
                return_value=[workspace_volume(self.identity)],
            ),
            patch.object(inventory, "workload_image_tags", return_value={tag}),
        ):
            inventory.detailed_list(root)
        self.assertIn(f"{self.s.id} — launcher state: {self.s.path}", output.getvalue())
        self.assertIn(f"Unidentified workload ({self.identity})", output.getvalue())
        self.assertIn(f"image tag: {tag}", output.getvalue())
        with self.assertRaisesRegex(ValueError, "No sandbox named"):
            state.select_sandbox(root, "one")
        self.assertFalse(self.s.path.exists())

    def test_invalid_gateway_bind_blocks_preview_and_removal(self):
        service = gateway_container(self.s)
        service["Mounts"] = []
        with (
            redirect_stdout(io.StringIO()),
            patch.object(inventory, "podman_containers", return_value=[service]),
            patch.object(
                state, "run", side_effect=AssertionError("Unexpected command")
            ),
        ):
            for action in (inventory.preview_removal, inventory.remove):
                with self.assertRaisesRegex(
                    ValueError, "Unidentified launcher service"
                ):
                    action(self.s, True)
        self.assertTrue(self.s.manifest.exists())

    def test_unlabeled_volume_at_expected_name_blocks_preview_and_removal(self):
        self.s.save(workload_id=self.identity, removal_phase="retained")
        volume = dict(workspace_volume(self.identity), Labels={})
        with (
            redirect_stdout(io.StringIO()),
            patch.object(inventory, "podman_containers", return_value=[]),
            patch.object(
                inventory,
                "podman_volumes",
                side_effect=lambda expr: [volume] if expr.startswith("name=") else [],
            ),
            patch.object(
                state, "run", side_effect=AssertionError("Unexpected command")
            ),
        ):
            for action in (inventory.preview_removal, inventory.remove):
                with self.assertRaisesRegex(ValueError, "Unidentified volume"):
                    action(self.s, True)
        self.assertTrue(self.s.manifest.exists())

    def test_cleanup_failure_after_runtime_removal_is_visible_and_retryable(self):
        self.s.save(workload_id=self.identity, removal_phase="retained")
        state.publish(self.root, self.s)
        tag = inventory.workload_image_ref(self.s)
        volumes = [workspace_volume(self.identity)]
        images = {tag}

        def remove_resource(*args, **kwargs):
            if args == (
                "podman",
                "volume",
                "rm",
                workspace_volume(self.identity)["Name"],
            ):
                volumes.clear()
            elif args == ("podman", "image", "rm", tag):
                if busy:
                    raise OSError("image busy")
                images.remove(tag)
            else:
                self.fail(f"Unexpected command: {args}")

        with (
            patch.object(inventory, "podman_containers", return_value=[]),
            patch.object(inventory, "podman_volumes", return_value=volumes),
            patch.object(inventory, "workload_image_tags", return_value=images),
            patch.object(state, "run", side_effect=remove_resource),
            redirect_stdout(io.StringIO()) as output,
        ):
            busy = True
            with self.assertRaisesRegex(OSError, "image busy"):
                inventory.remove(self.s, True)
            self.assertFalse(volumes)
            for action in (inventory.preview_removal, inventory.remove):
                with self.assertRaisesRegex(
                    ValueError, "Retry remove one --delete-workspace"
                ):
                    action(self.s.load(), False)
            inventory.detailed_list(self.root)
            self.assertIn("State: cleanup incomplete", output.getvalue())
            busy = False
            inventory.remove(self.s.load(), True)
        self.assertFalse(images)
        self.assertFalse(self.s.path.exists())
        self.assertIsNone(state.find(self.root, "one"))

    def test_inventory_only_names_orphan_workloads_with_consistent_labels(self):
        self.s.manifest.unlink()
        containers: list[dict[str, Any]] = [
            {
                "Id": role,
                "Name": role,
                "State": {"Running": False, "Status": "exited", "ExitCode": 0},
                "Config": {
                    "Labels": {
                        "openshell.managed": "true",
                        "openshell.ai/isolation-role": role,
                        state.WORKLOAD_LABEL: self.identity,
                        state.SANDBOX_NAME_LABEL: self.s.id,
                    }
                },
            }
            for role in ("sandbox", "supervisor")
        ]
        root = self.root
        containers[0]["Mounts"] = [
            {
                "Type": "volume",
                "Name": workspace_volume(self.identity)["Name"],
                "Destination": "/sandbox",
            }
        ]
        for other_label, expected in (
            (self.s.id, f"{self.s.id} — workload label ({self.identity})"),
            ("other", f"Unidentified workload ({self.identity})"),
        ):
            containers[1]["Config"]["Labels"][state.SANDBOX_NAME_LABEL] = other_label
            with (
                redirect_stdout(io.StringIO()) as output,
                patch.object(
                    inventory,
                    "podman_containers",
                    side_effect=lambda expr: (
                        containers
                        if expr
                        in (
                            "label=openshell.managed=true",
                            f"label={state.WORKLOAD_LABEL}",
                        )
                        else []
                    ),
                ),
                patch.object(
                    inventory,
                    "podman_volumes",
                    return_value=[workspace_volume(self.identity)],
                ),
                patch.object(inventory, "workload_image_tags", return_value=set()),
            ):
                inventory.detailed_list(root)
            self.assertIn(expected, output.getvalue())
            self.assertIn(workspace_volume(self.identity)["Name"], output.getvalue())


if __name__ == "__main__":
    unittest.main()
