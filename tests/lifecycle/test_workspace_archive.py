import gzip
import itertools
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import inventory
import sandbox
import state
import workspace_archive as transfer
from sandbox_fixtures import (
    VALID_WORKLOAD_ID,
    completed,
    staged_sandbox,
    workspace_volume,
)


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = staged_sandbox(
            self.root,
            "retained",
            removal_phase="retained",
            image_id="a" * 64,
            workload_id=VALID_WORKLOAD_ID,
        )
        self.volume = workspace_volume(self.source.workload_id)

    def test_backup_and_copy_isolate_helpers_and_mount_source_read_only(self):
        image = self.source.record["image_id"]
        with (
            patch.object(transfer.subprocess, "run") as run,
            tempfile.TemporaryFile() as stream,
        ):
            run.return_value.stdout = image + " 1000:1000"
            command = transfer.runner(image)
            stream.write(gzip.compress(b"workspace"))
            transfer.backup(command, image, "source", stream)
            backup = run.call_args.args[0]
            transfer.write(command, image, "destination", source="source")
            copy = run.call_args.args[0]
        for argv, mount in ((backup, "/workspace"), (copy, "/src")):
            pairs = list(itertools.pairwise(argv))
            self.assertIn("--pull=never", argv)
            self.assertIn("--read-only", argv)
            self.assertIn(("--network", "none"), pairs)
            self.assertIn(("--cap-drop", "ALL"), pairs)
            self.assertIn(("--security-opt", "no-new-privileges"), pairs)
            self.assertIn(("-v", f"source:{mount}:nocopy,nocreate,ro"), pairs)
        self.assertIn("destination:/workspace:nocopy,nocreate", copy)

    def test_older_podman_checks_volume_existence_instead_of_nocreate(self):
        image = self.source.record["image_id"]
        transfer._supports_nocreate.cache_clear()
        self.addCleanup(transfer._supports_nocreate.cache_clear)
        with (
            patch.object(transfer.subprocess, "run") as run,
            tempfile.TemporaryFile() as stream,
        ):
            run.return_value.stdout = "podman version 5.7.0\n"
            stream.write(gzip.compress(b"workspace"))
            transfer.backup(["podman", "run"], image, "source", stream)
        calls = [call.args[0] for call in run.call_args_list]
        self.assertIn(["podman", "volume", "exists", "--", "source"], calls)
        self.assertIn("source:/workspace:nocopy,ro", calls[-1])

    def test_bad_streams_and_rewind(self):
        payload = gzip.compress(b"workspace" * 200000)
        with tempfile.TemporaryFile() as stream:
            for data in (b"", gzip.compress(b""), b"invalid", payload[:-1], payload):
                stream.seek(0)
                stream.truncate()
                stream.write(data)
                if data == payload:
                    transfer.verify_stream(stream)
                    self.assertEqual(stream.read(), payload)
                else:
                    with self.assertRaises(ValueError):
                        transfer.verify_stream(stream)

    def test_backup_rechecks_users_after_streaming(self):
        active = []

        def finish(command, *, stdout, check):
            stdout.write(gzip.compress(b"workspace"))
            active.append({"Id": "unexpected", "State": {"Running": True}})

        with (
            patch.object(transfer, "runner", return_value=[]),
            patch.object(transfer.subprocess, "run", side_effect=finish),
            patch.object(inventory, "podman_volumes", return_value=[self.volume]),
            patch.object(
                inventory,
                "podman_containers",
                side_effect=lambda expr: active if expr.startswith("volume=") else [],
            ),
            tempfile.TemporaryFile() as stream,
            self.assertRaisesRegex(ValueError, "using volume"),
        ):
            sandbox.workspace_archive(self.source, "backup", stream)

    def test_refuse_changed_image_or_privileged_user(self):
        image = self.source.record["image_id"]
        with patch.object(transfer.subprocess, "run") as inspect:
            for output in (
                "b" * 64 + " 1000:1000",
                image + " 0:1000",
                image + " 1000:0",
                image + " developer",
            ):
                inspect.return_value.stdout = output
                with self.assertRaises(ValueError):
                    transfer.runner(image)

    def test_backup_reads_stock_workspace_with_base_image_after_image_prune(self):
        missing = subprocess.CalledProcessError(125, "podman")
        for custom, exists, recovers in (
            (None, 1, True),
            (None, 0, False),
            ("mine", 1, False),
        ):
            self.source.save(creation_plan={"custom_image": custom})
            with (
                self.subTest(custom=custom, exists=exists),
                patch.object(
                    transfer, "runner", side_effect=[missing, ["base-runner"]]
                ),
                patch.object(state, "run", return_value=completed(returncode=exists)),
                patch.object(sandbox.gateway_ops, "prepare_image") as prepare,
                patch.object(inventory, "image_id", return_value="base"),
            ):
                if recovers:
                    self.assertEqual(
                        sandbox.backup_runner(self.source, "a" * 64),
                        ("base", ["base-runner"]),
                    )
                    prepare.assert_called_once()
                else:
                    with self.assertRaises(subprocess.CalledProcessError):
                        sandbox.backup_runner(self.source, "a" * 64)
                    prepare.assert_not_called()

    def test_changed_registration_blocks_restore_before_extraction(self):
        archive = self.root / "archive.gz"
        archive.write_bytes(gzip.compress(b"workspace"))
        state.Sandbox(self.root, self.source.id).load().save(workload_id=None)
        with (
            patch.object(transfer, "runner", return_value=[]),
            patch.object(
                transfer, "write", side_effect=AssertionError("unexpected extraction")
            ),
            self.assertRaisesRegex(ValueError, "registration changed"),
        ):
            sandbox.workspace_archive(self.source, "restore", archive)

    def test_unpublished_peer_claim_blocks_retained_workspace_access_and_removal(self):
        staged_sandbox(self.root, "peer", slot=1, workload_id=self.source.workload_id)
        with patch.object(inventory, "podman_containers", return_value=[]):
            for action in (
                inventory.idle_workspace,
                lambda s: inventory.remove(s, True),
            ):
                with self.assertRaisesRegex(ValueError, "shared"):
                    action(self.source)
        self.assertTrue(self.source.manifest.exists())

    def test_missing_retained_workspace_keeps_registration(self):
        state.publish(self.root, self.source)
        with (
            patch.object(inventory, "podman_containers", return_value=[]),
            patch.object(inventory, "podman_volumes", return_value=[]),
            patch.object(
                state, "run", side_effect=AssertionError("unexpected deletion")
            ),
        ):
            for operation in (inventory.preview_removal, inventory.remove):
                with self.assertRaisesRegex(ValueError, "missing"):
                    operation(self.source, True)
        self.assertEqual(state.find(self.root, "retained").id, self.source.id)
        self.assertTrue(self.source.manifest.exists())

    def test_workspace_mount_must_belong_to_workload(self):
        labels = {
            "openshell.managed": "true",
            state.WORKLOAD_LABEL: self.source.workload_id,
            "openshell.ai/isolation-role": "sandbox",
        }
        container = {
            "Config": {"Labels": labels},
            "Mounts": [{"Type": "volume", "Name": "peer", "Destination": "/sandbox"}],
        }
        with self.assertRaisesRegex(ValueError, "workspace mount"):
            inventory.verify_workload_resources(
                self.source.name,
                self.source.id,
                self.source.workload_id,
                [container],
                [self.volume],
            )

    def test_volume_replacement_blocks_deletion(self):
        replaced = dict(self.volume, Options={"device": "/host"})
        with (
            patch.object(inventory, "podman_containers", return_value=[]),
            patch.object(
                inventory,
                "podman_volumes_any",
                side_effect=[
                    {self.volume["Name"]: self.volume},
                    {replaced["Name"]: replaced},
                ],
            ),
            patch.object(
                state, "run", side_effect=AssertionError("unexpected deletion")
            ),
            self.assertRaisesRegex(ValueError, "Unidentified volume"),
        ):
            inventory.remove(self.source, True)
        self.assertTrue(self.source.manifest.exists())


if __name__ == "__main__":
    unittest.main()
