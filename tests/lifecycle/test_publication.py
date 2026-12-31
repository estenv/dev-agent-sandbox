"""Inject interruptions at publication and archive boundaries using real host state."""

import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import inventory
import keyring
import sandbox as sb
import state
import upgrade
import workspace_archive
from sandbox_fixtures import (
    VALID_WORKLOAD_ID,
    gateway_container,
    registered_sandbox,
    workload_container,
    workspace_volume,
)


class PublicationTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(directory)
        self.printed = self.enterContext(patch("builtins.print"))
        self.reserve_host_services = self.enterContext(
            patch.object(state, "reserve_host_services")
        )
        self.old = registered_sandbox(self.root, "dev", workload_id=None)
        self.peer = registered_sandbox(self.root, "other", slot=1, workload_id=None)
        for box in (self.old, self.peer):
            (box.path / "data").write_text(box.name)
        self.new = state.Sandbox(self.root, "c" * 16, "dev")
        self.resume_browser = self.enterContext(patch.object(sb, "resume_browser"))
        self.enterContext(patch.object(inventory, "podman_containers", return_value=[]))
        self.enterContext(
            patch.object(inventory, "workload_image_tags", return_value=set())
        )

    def begin_upgrade(self):
        self.new.path.mkdir()
        self.new.save(slot=2, port=24002, creation_requested=False)
        sb.record_attempt(self.root, self.new, self.old, restart=True)
        (self.new.path / "data").write_text("new")

    def test_failed_attempt_can_be_discarded(self):
        self.begin_upgrade()
        self.new.save(creation_requested=True, workload_id=VALID_WORKLOAD_ID)
        (self.new.path / "openshell").touch(mode=0o700)
        (self.new.path / "gateway.local.toml").touch()
        with (
            patch.object(state.Sandbox, "gateway"),
            patch.object(
                state.Sandbox,
                "metadata",
                return_value={"id": VALID_WORKLOAD_ID, "phase": "Error"},
            ),
            patch.object(
                inventory,
                "discover_services",
                return_value=[gateway_container(self.new, running=True)],
            ),
            patch.object(inventory, "podman_volumes", return_value=[]),
            patch.object(state, "run"),
            patch.object(sb, "start"),
        ):
            sb.recover_attempt(self.root)
        self.assertNotIn("attempt", state.read_registry(self.root))
        self.assertFalse(self.new.path.exists())

    def test_shell_recovers_but_inspection_leaves_interrupted_work_alone(self):
        self.begin_upgrade()
        self.old.save(backup={"path": str(self.root / "missing"), "restart": False})
        with (
            patch.object(state, "state_root", return_value=self.root),
            patch.object(sb, "require_local_podman"),
            patch.object(sb, "start"),
            patch.object(sb, "resume", return_value=False),
            patch.object(sb.forwarding, "forward_command"),
        ):
            sb.main(["forward", "--list", "--name", "dev"])
            self.assertTrue(self.new.path.exists())
            self.assertIn("backup", self.old.load().record)
            sb.main(["shell", "dev"], connect=False)
        self.assertFalse(self.new.path.exists())
        self.assertNotIn("backup", self.old.load().record)

    def test_trial_cleanup_never_restarts_discarded_backup(self):
        self.begin_upgrade()
        state.publish(self.root, self.new, self.old)
        for action, keep in (("finalize", self.new), ("revert", self.old)):
            for box in (self.old, self.new):
                box.load().save(
                    backup={"path": str(self.root / "missing"), "restart": True}
                )
            with (
                patch.object(state, "state_root", return_value=self.root),
                patch.object(sb, "require_local_podman"),
                patch.object(sb, "start") as start,
                patch.object(upgrade, "finish_upgrade"),
            ):
                sb.main(["upgrade", action, "--name", "dev"])
            self.assertEqual(
                [call.args[0].id for call in start.call_args_list], [keep.id]
            )
            for box in (self.old, self.new):
                self.assertNotIn("backup", box.load().record)

    def test_interruption_before_switch_keeps_default_and_restores_original(self):
        self.begin_upgrade()
        before = state.read_registry(self.root)
        with patch.object(state, "state_root", return_value=self.root):
            sb.main(["use"])
        self.assertEqual(state.read_registry(self.root), before)
        self.assertTrue(self.new.path.exists())
        with patch.object(sb, "start") as start:
            sb.recover_attempt(self.root)
        self.assertEqual(start.call_args.args[0].id, self.old.id)
        self.assertEqual(
            state.select_sandbox(self.root, None, note=False).id, self.peer.id
        )
        self.assertFalse(self.new.path.exists())
        self.assertEqual(state.find(self.root, "dev").id, self.old.id)
        self.assertEqual((self.old.path / "data").read_text(), "dev")
        self.assertEqual((self.peer.path / "data").read_text(), "other")
        self.assertFalse(state.read_registry(self.root)["upgrades"])

    def test_interruption_after_switch_clears_attempt_without_starting(self):
        self.begin_upgrade()
        (self.old.path / "ssh_config").touch()
        state.publish(self.root, self.new, self.old)
        with (
            patch.object(sb, "start") as start,
            patch.object(sb, "resume_browser") as resume,
        ):
            sb.recover_attempt(self.root)
        start.assert_not_called()
        resume.assert_not_called()
        self.assertNotIn("attempt", state.read_registry(self.root))
        self.assertEqual(
            state.select_sandbox(self.root, None, note=False).id, self.new.id
        )
        self.assertEqual(state.find(self.root, "dev-previous").id, self.old.id)
        self.assertFalse((self.old.path / "ssh_config").exists())
        self.assertEqual((self.new.path / "data").read_text(), "new")
        self.assertEqual((self.old.path / "data").read_text(), "dev")

    def test_refresh_failure_never_discards_published_workspace(self):
        (self.old.path / "ssh_config").touch()
        with (
            self.assertRaisesRegex(OSError, "forward busy"),
            sb.staging(self.root, self.new),
        ):
            self.new.save(slot=2, port=24002)
            with (
                patch.object(state, "ssh_config"),
                patch.object(sb, "start_keyring"),
                patch.object(sb, "finish_creation_installs"),
                patch.object(self.new, "wait_for_phase"),
                patch.object(sb, "refresh_host", side_effect=OSError("forward busy")),
            ):
                sb.complete_setup(self.root, self.new, {}, {}, self.old)
        self.assertEqual(state.find(self.root, "dev").id, self.new.id)
        self.assertTrue(self.new.manifest.is_file())
        self.assertEqual(state.find(self.root, "dev-previous").id, self.old.id)
        self.assertFalse((self.old.path / "ssh_config").exists())
        self.assertNotIn("attempt", state.read_registry(self.root))
        messages = " ".join(
            str(call.args[0]) for call in self.printed.call_args_list if call.args
        )
        self.assertIn("dev was published and is the default", messages)
        self.assertIn("start dev", messages)
        self.assertIn("dev-previous", messages)
        self.assertIn("upgrade revert --name dev", messages)

        # Follow-up start, stop, and upgrade revert all work cleanly after a refresh_host failure.
        with (
            patch.object(state, "state_root", return_value=self.root),
            patch.object(sb, "require_local_podman"),
        ):
            with patch.object(sb, "start") as start:
                sb.main(["start", "dev"])
            start.assert_called_once()
            self.assertEqual(start.call_args.args[0].id, self.new.id)

            with patch.object(sb, "stop") as stop:
                sb.main(["stop", "dev"])
            stop.assert_called_once()
            self.assertEqual(stop.call_args.args[0].id, self.new.id)

            with (
                patch.object(upgrade, "verify_survivor"),
                patch.object(inventory, "remove") as remove,
                patch.object(sb, "start") as start,
            ):
                sb.main(["upgrade", "revert", "--name", "dev"])
            remove.assert_called_once()
            self.assertEqual(remove.call_args.args[0].id, self.new.id)
            start.assert_called_once()
            self.assertEqual(start.call_args.args[0].id, self.old.id)
            self.assertEqual(state.find(self.root, "dev").id, self.old.id)

    def test_post_publish_attempt_unblocks_stop_revert_and_avoids_double_start(self):
        for command, kind in (
            (["start", "dev"], "start"),
            (["stop", "dev"], "stop"),
            (["upgrade", "revert", "--name", "dev"], "revert"),
        ):
            with self.subTest(command=command):
                root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                old = registered_sandbox(root, "dev", workload_id=None)
                (old.path / "ssh_config").touch()
                new = state.Sandbox(root, "d" * 16, "dev")
                new.path.mkdir()
                new.save(slot=2, port=24002, creation_requested=False)
                sb.record_attempt(root, new, old, restart=True)
                state.publish(root, new, old)

                with (
                    patch.object(state, "state_root", return_value=root),
                    patch.object(sb, "require_local_podman"),
                    patch.object(upgrade, "verify_survivor"),
                    patch.object(inventory, "remove") as remove,
                    patch.object(sb, "start") as start,
                    patch.object(sb, "stop") as stop,
                ):
                    sb.main(command)

                self.assertNotIn("attempt", state.read_registry(root))
                self.assertFalse((old.path / "ssh_config").exists())
                if kind == "start":
                    start.assert_called_once()
                    self.assertEqual(start.call_args.args[0].id, new.id)
                elif kind == "stop":
                    start.assert_not_called()
                    stop.assert_called_once()
                    self.assertEqual(stop.call_args.args[0].id, new.id)
                else:
                    remove.assert_called_once()
                    self.assertEqual(remove.call_args.args[0].id, new.id)
                    start.assert_called_once()
                    self.assertEqual(start.call_args.args[0].id, old.id)

    def test_ctrl_c_during_setup_discards_private_files(self):
        with self.assertRaises(KeyboardInterrupt), sb.staging(self.root, self.new):
            self.new.save(slot=2, port=24002, creation_requested=False)
            (self.new.path / "marker").touch()
            raise KeyboardInterrupt
        self.assertFalse(self.new.path.exists())
        self.assertEqual(state.find(self.root, "dev").id, self.old.id)

    def test_failed_write_or_restart_never_publishes_backup(self):
        destination = self.root / "backup"
        for failure in ("write", "restart", "collision"):

            def transfer(box, action, stream, failure=failure):
                stream.write(b"data")
                if failure == "write":
                    raise OSError("disk full")
                if failure == "collision":
                    destination.write_bytes(b"peer")

            with (
                self.subTest(failure=failure),
                patch.object(sb, "stop"),
                patch.object(
                    inventory, "observed_status", return_value=("running", "running")
                ),
                patch.object(
                    sb,
                    "start",
                    side_effect=OSError("offline") if failure == "restart" else None,
                ) as start,
                patch.object(sb, "workspace_archive", side_effect=transfer),
                ExitStack() as after,
                self.assertRaises(OSError),
            ):
                sb.archive_command(
                    self.old, SimpleNamespace(archive=destination), after
                )
            start.assert_called_once_with(self.old)
            self.assertFalse(list(self.root.glob(".sandbox-backup-*")))
            if failure == "collision":
                self.assertEqual(destination.read_bytes(), b"peer")
            else:
                self.assertFalse(destination.exists())

    def test_backup_after_unclean_stop_needs_no_gateway(self):
        self.old.save(workload_id=VALID_WORKLOAD_ID, image_id="a" * 64)
        gateway, workload = gateway_container(self.old), workload_container(self.old)
        for container in (gateway, workload):
            container["State"].update(Status="exited", ExitCode=137)

        def containers(*filters, **_):
            return (
                [gateway]
                if any(
                    state.PROJECT_LABEL in item or "-gateway$" in item
                    for item in filters
                )
                else [workload]
            )

        with (
            patch.object(inventory, "podman_containers", side_effect=containers),
            patch.object(
                inventory,
                "podman_volumes",
                return_value=[workspace_volume(VALID_WORKLOAD_ID)],
            ),
            patch.object(state.Sandbox, "gateway") as service,
            patch.object(sb, "start") as start,
            patch.object(workspace_archive, "runner", return_value=[]),
            patch.object(
                workspace_archive,
                "backup",
                side_effect=lambda command, image, volume, stream: stream.write(
                    volume.encode()
                ),
            ),
        ):
            sb.archive_command(self.old, SimpleNamespace(archive=self.root / "backup"))
            self.assertEqual(
                (self.root / "backup").read_text(),
                workspace_volume(VALID_WORKLOAD_ID)["Name"],
            )
            # A container that still runs keeps the workspace off limits.
            for container in (gateway, workload):
                container["State"].update(Running=True, Status="running")
                with (
                    patch.object(
                        inventory,
                        "observed_status",
                        return_value=("unreachable", "unknown"),
                    ),
                    self.assertRaisesRegex(ValueError, "not stopped"),
                ):
                    sb.archive_command(
                        self.old, SimpleNamespace(archive=self.root / "second")
                    )
                container["State"].update(Running=False, Status="exited")
        service.start.assert_not_called()
        start.assert_not_called()
        self.assertFalse((self.root / "second").exists())
        self.assertNotIn("backup", self.old.load().record)

    def test_active_creation_does_not_block_peer_stop(self):
        self.begin_upgrade()
        before = state.read_registry(self.root)["attempt"]
        with (
            patch.object(state, "state_root", return_value=self.root),
            patch.object(sb, "require_local_podman"),
            patch.object(sb, "stop") as stop,
        ):
            self.reserve_host_services.return_value.__enter__.return_value = False
            sb.main(["stop", self.peer.name])
        self.assertEqual(stop.call_args.args[0].id, self.peer.id)
        self.assertEqual(state.read_registry(self.root)["attempt"], before)
        self.assertTrue(self.new.path.exists())

    def test_remove_keeps_original_default_during_backup_recovery(self):
        with (
            patch.object(state, "state_root", return_value=self.root),
            patch.object(sb, "require_local_podman"),
            patch.object(
                sb,
                "recover_backups",
                side_effect=lambda *a, **kw: state.remember(self.root, self.old),
            ),
            patch.object(inventory, "remove") as remove,
        ):
            sb.main(["remove", "--delete-workspace"])
        self.assertEqual(
            [call.args[0].id for call in remove.call_args_list], [self.peer.id]
        )

    def test_restart_failure_releases_attempt_for_peer(self):
        self.begin_upgrade()
        with (
            patch.object(sb, "start", side_effect=OSError("offline")),
            self.assertRaisesRegex(ValueError, "start dev"),
        ):
            sb.recover_attempt(self.root)
        self.assertFalse(self.new.path.exists())
        self.assertNotIn("attempt", state.read_registry(self.root))
        with (
            patch.object(state, "state_root", return_value=self.root),
            patch.object(sb, "require_local_podman"),
            patch.object(sb, "stop") as stop,
        ):
            sb.main(["stop", self.peer.name])
        self.assertEqual(stop.call_args.args[0].id, self.peer.id)

    def test_failed_cleanup_blocks_only_new_sandboxes(self):
        self.begin_upgrade()
        self.reserve_host_services.return_value.__exit__.return_value = False
        with (
            patch.object(state, "state_root", return_value=self.root),
            patch.object(sb, "require_local_podman"),
            patch.object(
                inventory, "remove", side_effect=OSError("gateway offline")
            ) as remove,
            patch.object(sb, "resume", return_value=False),
            patch.object(sb, "start") as start,
            patch.object(sb, "stop") as stop,
            patch.object(upgrade, "upgrade_command") as replace,
        ):
            sb.main(["shell", "other"], connect=False)
            # The original gets its running state back once, although the cleanup failed.
            self.assertEqual(
                [call.args[0].id for call in start.call_args_list], [self.old.id]
            )
            for box in (self.old, self.peer):
                sb.main(["stop", box.name])
                self.assertEqual(stop.call_args.args[0].id, box.id)
                sb.main(["shell", box.name], connect=False)
            start.assert_called_once()
            remove.assert_called_once()  # Everyday commands do not wait for the same failure again.
            for command in (
                lambda: sb.main(["upgrade", "--name", "dev"]),
                lambda: sb.staging(self.root, self.new).__enter__(),
            ):
                with self.assertRaisesRegex(OSError, "gateway offline"):
                    command()
            replace.assert_not_called()
            self.assertTrue(self.new.path.exists())
        sb.recover_attempt(self.root)
        self.assertFalse(self.new.path.exists())
        self.assertNotIn("attempt", state.read_registry(self.root))

    def test_failed_upgrade_restores_original_when_cleanup_fails(self):
        with (
            patch.object(inventory, "remove", side_effect=OSError("gateway offline")),
            patch.object(sb, "start") as start,
            self.assertRaisesRegex(OSError, "copy failed"),
            sb.staging(self.root, self.new),
        ):
            self.new.save(slot=2, port=24002, creation_requested=False)
            sb.record_attempt(self.root, self.new, self.old, restart=True)
            raise OSError("copy failed")
        self.assertEqual(
            [call.args[0].id for call in start.call_args_list], [self.old.id]
        )
        self.assertIn("attempt", state.read_registry(self.root))

    def test_stop_discards_upgrade_without_restarting_original(self):
        self.begin_upgrade()
        with (
            patch.object(state, "state_root", return_value=self.root),
            patch.object(sb, "require_local_podman"),
            patch.object(sb, "stop"),
            patch.object(sb, "start") as start,
        ):
            sb.main(["stop", self.old.name])
        start.assert_not_called()
        self.resume_browser.assert_not_called()
        self.assertFalse(self.new.path.exists())
        self.assertNotIn("attempt", state.read_registry(self.root))

    def test_stop_and_remove_clear_backup_without_restart(self):
        for action in ("stop", "remove"):
            path = self.root / ".sandbox-backup-pending"
            path.write_bytes(b"partial")
            info = path.stat()
            self.old.save(
                backup={
                    "path": str(path),
                    "identity": [info.st_dev, info.st_ino],
                    "restart": True,
                }
            )
            with (
                patch.object(state, "state_root", return_value=self.root),
                patch.object(sb, "require_local_podman"),
                patch.object(sb, "stop"),
                patch.object(inventory, "remove"),
                patch.object(sb.keyring, "start") as key,
                patch.object(sb, "start") as start,
            ):
                sb.main(["stop", self.peer.name])
                self.assertTrue(path.exists())
                sb.main([action, self.old.name])
            start.assert_not_called()
            key.assert_not_called()
            self.resume_browser.assert_not_called()
            self.assertFalse(path.exists())
            self.assertNotIn("backup", self.old.load().record)

    def test_killed_backup_restarts_source_and_keeps_replaced_temp_file(self):
        for replaced in (False, True):
            path = self.root / ".sandbox-backup-pending"
            path.write_bytes(b"partial")
            info = path.stat()
            self.old.save(
                backup={
                    "path": str(path),
                    "identity": [info.st_dev, info.st_ino],
                    "restart": True,
                }
            )
            if replaced:
                path.rename(self.root / "moved")
                path.write_bytes(b"peer")
            with (
                patch.object(sb, "start") as start,
                patch.object(sb, "require_local_podman"),
            ):
                sb.recover_backups(self.root)
                sb.recover_backups(self.root)
            self.assertEqual(
                [call.args[0].id for call in start.call_args_list], [self.old.id]
            )
            if replaced:
                self.assertEqual(path.read_bytes(), b"peer")
            else:
                self.assertFalse(path.exists())

    def test_unpublished_request_without_workspace_can_be_reclaimed(self):
        self.new.path.mkdir()
        self.new.save(
            slot=1,
            port=24001,
            creation_requested=True,
            removal_phase="runtime",
            workload_id="01234567-89ab-cdef-0123-456789abcdef",
        )
        sb.record_attempt(self.root, self.new)
        with (
            patch.object(inventory, "podman_volumes", return_value=[]),
            patch.object(state, "run"),
        ):
            sb.recover_attempt(self.root)
        self.assertFalse(self.new.path.exists())
        self.assertEqual(state.find(self.root, "dev").id, self.old.id)

    def test_missing_survivor_blocks_destructive_trial_cleanup(self):
        self.begin_upgrade()
        state.publish(self.root, self.new, self.old)
        with patch.object(inventory, "remove") as remove:
            for revert in (True, False):
                with self.assertRaises(ValueError):
                    upgrade.finish_upgrade(
                        self.root, self.new, revert=revert, dry_run=False, ops=sb
                    )
            remove.assert_not_called()

    def test_replacement_keeps_key_forwards_host_settings_and_servers(self):
        self.new.path.mkdir()
        self.old.save(serving=["app", "gone"], ssh_autostart=False)
        keyring.write_key(self.old.path / keyring.KEYRING_KEY)
        (self.new.path / "openshell").touch(mode=0o700)
        plan = {
            "selected": ["app"],
            "custom_image": None,
            "options": [{"id": "app", "serve": True}],
            "policy": {},
        }
        forwards = [{"local": 8080, "remote": 8080}]
        with (
            patch.object(
                sb.inventory,
                "allocate_services",
                return_value={"slot": 2, "port": 24002},
            ),
            patch.object(sb.openshell_cli, "install"),
            patch.object(sb.gateway_ops, "prepare_image"),
            patch.object(sb.inventory, "image_id", return_value="sha256:" + "a" * 64),
            patch.object(state, "run"),
            patch.object(state.Sandbox, "cli"),
            patch.object(sb.gateway_ops.Gateway, "create"),
            patch.object(
                state.Sandbox,
                "wait_for_phase",
                return_value={"id": VALID_WORKLOAD_ID, "phase": "Ready"},
            ),
        ):
            sb.provision(
                self.new, plan, None, forwards, browser=True, previous=self.old
            )
        assert self.new.record is not None
        self.assertEqual(self.new.record["serving"], ["app"])
        self.assertEqual(self.new.record["forward_ports"], forwards)
        self.assertFalse(self.new.ssh_autostart)
        self.assertTrue((self.new.path / sb.browser_bridge.ENABLED).exists())
        self.assertEqual(
            keyring.read_key(self.new.path / keyring.KEYRING_KEY),
            keyring.read_key(self.old.path / keyring.KEYRING_KEY),
        )

    def test_key_copy_refuses_unreadable_material_and_preserves_pending_reset(self):
        self.new.path.mkdir()
        key, reset = keyring.KEYRING_KEY, keyring.KEYRING_RESET
        (self.old.path / key).write_text("damaged")
        with self.assertRaises(ValueError):
            keyring.copy_keys(self.old.path, self.new.path)
        (self.old.path / key).unlink()
        for filename in (key, reset):
            keyring.write_key(self.old.path / filename)
        keyring.copy_keys(self.old.path, self.new.path)
        for filename in (key, reset):
            self.assertEqual(
                keyring.read_key(self.new.path / filename),
                keyring.read_key(self.old.path / filename),
            )


if __name__ == "__main__":
    unittest.main()
