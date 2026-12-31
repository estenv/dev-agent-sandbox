"""Workloads that OpenShell reports as Error or Completed, against its v0.1.12 lifecycle rules."""

import argparse
import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import inventory
import sandbox as sb
import state
from sandbox_fixtures import (
    completed,
    gateway_container,
    registered_sandbox,
    upgrade_pair,
    workload_container,
)

MAIN_FAILED, CRASHED = "MainProcessFailed", "ContainerExited"


class FakeOpenShell:
    """One workload in a gateway: which phases accept start and stop, and what they do to its containers."""

    def __init__(self, box, phase, reason=None, *, running=()):
        self.box, self.phase, self.reason = box, phase, reason
        self.commands, self.clock, self.after = [], 0.0, []
        self.broken = self.lingering = False
        self.provisioning = None
        self.create(running)

    def create(self, running=()):
        self.containers = {}
        for role in ("sandbox", "supervisor"):
            self.containers[role] = item = workload_container(self.box)
            item["Id"] = role
            item["Config"]["Labels"]["openshell.ai/isolation-role"] = role
            self.run(role, role in running)

    def run(self, role, running):
        self.containers[role]["State"] = {
            "Running": running,
            "Status": "running" if running else "exited",
            "ExitCode": 0 if running else 137,
        }

    def sleep(self, seconds):
        self.clock += seconds
        while self.after and self.after[0][0] <= self.clock:
            _, self.phase, self.reason = self.after.pop(0)

    def metadata(self):
        message = {
            "type": "Ready",
            "status": "False",
            "reason": self.reason,
            "message": f"why: {self.reason}",
        }
        return {
            "id": self.box.workload_id,
            "phase": self.phase,
            "conditions": [message] if self.reason else [],
            "provisioning": self.provisioning,
        }

    def cli(self, *args, check=True, **kwargs):
        action = args[1]
        self.commands.append(action)
        if action == "start":
            reclaimed = (
                self.provisioning and self.provisioning["cleanup_completed_time"]
            )
            accepted = (
                not self.provisioning
                and (
                    self.phase in ("Stopped", "Completed", "Starting")
                    or self.reason == MAIN_FAILED
                )
                or reclaimed
            )
            if reclaimed:  # Only this start recreates the containers.
                self.create()
            elif accepted and "sandbox" not in self.containers:
                self.phase, self.reason, accepted = (
                    "Starting",
                    None,
                    False,
                )  # Which nothing ends.
        else:
            accepted = self.phase in ("Ready", "Completed", "Stopping", "Error")
            if accepted and "sandbox" not in self.containers:
                if self.containers:
                    self.run("supervisor", False)
                accepted = self.reason == MAIN_FAILED or self.phase == "Completed"
                if accepted:  # The finished result is preserved.
                    return completed()
                self.phase = "Stopping"
        if not accepted or self.broken:
            if check:
                raise subprocess.CalledProcessError(1, args)
            return completed(returncode=1)
        self.phase, self.reason = (
            ("Ready", None) if action == "start" else ("Stopped", None)
        )
        for role in self.containers:
            self.run(
                role, action == "start" or (self.lingering and role == "supervisor")
            )
        return completed()

    def podman(self, *filters, **kwargs):
        if any(state.PROJECT_LABEL in item for item in filters):
            return [gateway_container(self.box, running=True)]
        return [
            item
            for role, item in self.containers.items()
            if "label=openshell.ai/isolation-role=sandbox" not in filters
            or role == "sandbox"
        ]


class EndedWorkloadTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.box = registered_sandbox(self.root, "dev")
        self.gateway = self.enterContext(
            mock.patch.object(state.Sandbox, "gateway", mock.Mock())
        )
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(redirect_stderr(io.StringIO()))

    def fake(self, *args, **kwargs):
        fake = FakeOpenShell(self.box, *args, **kwargs)
        for target, name, value in (
            (state.Sandbox, "metadata", lambda box: fake.metadata()),
            (
                state.Sandbox,
                "cli",
                lambda box, *args, **kwargs: fake.cli(*args, **kwargs),
            ),
            (inventory, "podman_containers", fake.podman),
            (state.time, "monotonic", lambda: fake.clock),
            (state.time, "sleep", fake.sleep),
        ):
            self.enterContext(mock.patch.object(target, name, value))
        return fake

    def test_start_recovers_every_ended_workload_without_running_containers(self):
        for phase, reason in (
            ("Error", MAIN_FAILED),
            ("Error", CRASHED),
            ("Completed", None),
        ):
            with self.subTest(phase=phase, reason=reason):
                fake = self.fake(phase, reason)
                self.assertEqual(sb.start_workload(self.box)["phase"], "Ready")
                self.assertLess(fake.clock, 5)
                self.assertFalse(self.box.load().stop_confirmed)

    def test_start_leaves_processes_of_an_ended_workload_running(self):
        for phase, reason in (
            ("Error", MAIN_FAILED),
            ("Error", CRASHED),
            ("Completed", None),
        ):
            for running in (("sandbox",), ("supervisor",), ("sandbox", "supervisor")):
                with self.subTest(phase=phase, reason=reason, running=running):
                    fake = self.fake(phase, reason, running=running)
                    with self.assertRaisesRegex(
                        ValueError, f"dev as {phase}.*stop dev, then .*start dev"
                    ):
                        sb.start_workload(self.box)
                    self.assertEqual(fake.commands, [])
                    self.assertLess(fake.clock, 30)
                    sb.stop(self.box)  # As the message says.
                    self.assertEqual(sb.start_workload(self.box)["phase"], "Ready")

    def test_restart_rejects_stale_ready_until_the_supervisor_reconnects(self):
        self.gateway.start.return_value = True
        fake = self.fake("Ready")
        fake.after = [(1, "Provisioning", None), (60, "Ready", None)]
        with mock.patch.object(
            fake, "cli", side_effect=subprocess.CalledProcessError(1, "exec")
        ):
            self.assertEqual(sb.start_workload(self.box)["phase"], "Ready")
        self.assertEqual(fake.clock, 60)

    def test_start_waits_for_a_running_workload_that_the_gateway_is_recovering(self):
        fake = self.fake(
            "Error", "ContainerRuntimeRestart", running=("sandbox", "supervisor")
        )
        fake.after = [(8, "Provisioning", None), (60, "Ready", None)]
        self.assertEqual(sb.start_workload(self.box)["phase"], "Ready")
        self.assertEqual(fake.commands, [])

    def test_start_explains_missing_containers_without_changing_the_phase(self):
        for phase, reason in (
            ("Error", MAIN_FAILED),
            ("Error", CRASHED),
            ("Completed", None),
            ("Stopped", None),
        ):
            with self.subTest(phase=phase, reason=reason):
                fake = self.fake(phase, reason)
                fake.containers.clear()
                with self.assertRaisesRegex(
                    ValueError, "missing.*remove dev, which keeps the workspace"
                ):
                    sb.start_workload(self.box)
                self.assertEqual(fake.phase, phase)

    def test_missing_container_in_a_trial_names_the_operation_that_is_possible(self):
        for box, operation in zip(
            upgrade_pair(self.root, "trial"), ("finalize", "revert")
        ):
            self.assertRegex(
                inventory.missing_workload(box),
                rf"upgrade {operation} --name trial .*permanently deletes this workspace",
            )

    def test_start_recreates_containers_removed_after_a_provisioning_timeout(self):
        fake = self.fake("Error", "ProvisioningTimedOut")
        fake.containers.clear()
        fake.provisioning = {
            "timeout_time": "2026-01-01T00:00:00Z",
            "cleanup_completed_time": None,
        }
        with self.assertRaisesRegex(ValueError, "still cleaning up.*Retry .*start dev"):
            sb.start_workload(self.box)
        self.assertEqual(fake.commands, [])
        fake.provisioning["cleanup_completed_time"] = "2026-01-01T00:00:01Z"
        self.assertEqual(sb.start_workload(self.box)["phase"], "Ready")

    def test_start_waits_when_the_gateway_recovers_the_error_first(self):
        fake = self.fake("Error", "ContainerRuntimeRestart")
        refuse = fake.cli

        def recovering(*args, **kwargs):
            fake.phase, fake.reason = "Provisioning", None
            fake.after = [(60, "Ready", None)]
            return refuse(*args, **kwargs)

        with mock.patch.object(fake, "cli", recovering):
            self.assertEqual(sb.start_workload(self.box)["phase"], "Ready")

    def test_wait_ignores_a_passing_error_but_reports_a_lasting_one(self):
        fake = self.fake("Provisioning")
        fake.after = [
            (2, "Error", "ContainerRuntimeRestart"),
            (8, "Provisioning", None),
            (70, "Error", CRASHED),
            (75, "Provisioning", None),
            (90, "Ready", None),
        ]
        self.assertEqual(sb.start_workload(self.box)["phase"], "Ready")
        for phase in ("Error", "Completed"):
            with self.subTest(phase=phase):
                fake = self.fake("Provisioning")
                fake.after = [(2, phase, CRASHED)]
                with self.assertRaisesRegex(
                    ValueError, f"dev is {phase} .why: ContainerExited.*Expected Ready"
                ):
                    sb.start_workload(self.box)
                self.assertLess(fake.clock, 45)

    def test_stop_is_recorded_only_once_both_containers_exited(self):
        for phase, reason in (
            ("Error", MAIN_FAILED),
            ("Error", CRASHED),
            ("Completed", None),
        ):
            for running in ((), ("sandbox",), ("sandbox", "supervisor")):
                with self.subTest(phase=phase, reason=reason, running=running):
                    self.box.save(stopped=False)
                    self.fake(phase, reason, running=running)
                    sb.stop(self.box)
                    self.assertTrue(self.box.load().stop_confirmed)
        for flaw in ("broken", "lingering"):
            with self.subTest(flaw=flaw):
                self.box.save(stopped=False)
                self.gateway.stop.reset_mock()
                setattr(
                    self.fake("Error", CRASHED, running=("supervisor",)), flaw, True
                )
                with self.assertRaises((ValueError, subprocess.CalledProcessError)):
                    sb.stop(self.box)
                self.assertFalse(self.box.load().stop_confirmed)
                self.gateway.stop.assert_not_called()

    def test_stop_without_containers_succeeds_unconfirmed(self):
        for reason in (MAIN_FAILED, CRASHED):
            with self.subTest(reason=reason):
                self.box.save(stopped=True)
                self.fake("Error", reason).containers.clear()
                sb.stop(self.box)
                self.assertFalse(self.box.load().stop_confirmed)
        self.assertEqual(self.gateway.stop.call_count, 2)

    def test_stop_ends_a_supervisor_whose_workload_is_missing(self):
        for phase in ("Error", "Stopping", "Starting", "Ready"):
            with self.subTest(phase=phase):
                fake = self.fake(
                    phase, running=("supervisor",) if phase == "Error" else ()
                )
                del fake.containers["sandbox"]
                for _ in range(2):
                    sb.stop(self.box)
                    self.assertFalse(fake.containers["supervisor"]["State"]["Running"])
                    self.assertFalse(self.box.load().stop_confirmed)

    def test_stop_retries_when_the_exit_is_reported_as_an_error(self):
        # Seen live after a memory kill: "sandbox lifecycle changed while stop completed".
        fake = self.fake("Ready", running=("sandbox", "supervisor"))
        stop = fake.cli

        def aborted(*args, **kwargs):
            fake.cli = stop
            fake.cli(*args, **kwargs)
            fake.phase, fake.reason = "Error", "OOMKilled"
            raise subprocess.CalledProcessError(1, args)

        fake.cli = aborted
        sb.stop(self.box)
        self.assertEqual(fake.commands, ["stop", "stop"])
        self.assertTrue(self.box.load().stop_confirmed)

    def test_stop_reports_a_failure_that_left_the_sandbox_running(self):
        fake = self.fake("Ready", running=("sandbox", "supervisor"))
        fake.broken = True
        with self.assertRaises(subprocess.CalledProcessError):
            sb.stop(self.box)
        self.assertEqual(fake.commands, ["stop"])
        self.assertFalse(self.box.load().stop_confirmed)

    def test_stop_accepts_a_preserved_result(self):
        self.fake("Completed").containers.clear()
        sb.stop(self.box)
        self.gateway.stop.assert_called_once()

    def test_backup_stops_an_ended_workload_and_leaves_it_stopped(self):
        for phase, reason in (
            ("Error", MAIN_FAILED),
            ("Error", CRASHED),
            ("Completed", None),
        ):
            with self.subTest(phase=phase, reason=reason):
                self.box.save(stopped=False)
                fake = self.fake(phase, reason, running=("supervisor",))
                archive = self.root / f"{phase}-{reason}.tar.gz"

                def copy(box, action, stream, fake=fake):
                    self.assertFalse(
                        any(item["State"]["Running"] for item in fake.podman())
                    )
                    stream.write(b"data")

                with mock.patch.object(sb, "workspace_archive", copy):
                    self.assertFalse(
                        sb.archive_command(
                            self.box, argparse.Namespace(archive=archive)
                        )
                    )
                self.assertEqual(archive.read_bytes(), b"data")
                self.assertNotIn("start", fake.commands)
                self.assertNotIn("backup", self.box.load().record)


if __name__ == "__main__":
    unittest.main()
