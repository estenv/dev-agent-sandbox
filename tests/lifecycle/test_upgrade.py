import argparse
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, ClassVar
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import creation_menu
import creation_options
import forwarding
import inventory
import limits
import mcp_relay
import sandbox as sb
import state
import upgrade
from sandbox_fixtures import (
    gateway_container,
    registered_sandbox,
    upgrade_pair,
    workload_container,
    workspace_volume,
)


def endpoint(host, **fields):
    return {"host": host, "port": 443, **fields}


def rule(*hosts, binaries=("/usr/bin/curl",)):
    return {
        "endpoints": [endpoint(host) for host in hosts],
        "binaries": [{"path": path} for path in binaries],
    }


def policy(rules, read_only=("/usr",), read_write=("/tmp",)):
    return {
        "version": 1,
        "network_policies": rules,
        "filesystem_policy": {
            "read_only": list(read_only),
            "read_write": list(read_write),
        },
    }


class PolicyDriftTests(unittest.TestCase):
    def test_reports_gateway_additions_tolerating_added_fields(self):
        reference = policy(
            {"pypi": rule("pypi.org"), "npm": rule("registry.npmjs.org")}
        )
        live = policy(
            {
                # The gateway may fill in fields it was not given; that is not a change.
                "pypi": {
                    "endpoints": [endpoint("pypi.org", protocol="rest")],
                    "binaries": [{"path": "/usr/bin/curl"}],
                },
                "extra": rule("example.com"),
            },
            read_only=("/usr", "/opt"),
        )
        live["network_policies"]["pypi"]["binaries"].append({"path": "/usr/bin/wget"})
        drift = creation_options.policy_drift(reference, live)
        self.assertEqual(list(drift["added"]), ["extra"])
        self.assertEqual(drift["changed"]["pypi"]["endpoints"], [])
        self.assertEqual(
            drift["changed"]["pypi"]["binaries"], [{"path": "/usr/bin/wget"}]
        )
        self.assertEqual(drift["filesystem"], {"read_only": ["/opt"]})
        self.assertEqual(drift["removed"], ["npm"])
        self.assertEqual(
            creation_options.describe_drift(drift),
            [
                "rule extra: example.com:443",
                "rule pypi additions: binary /usr/bin/wget",
                "filesystem read_only: /opt",
            ],
        )
        same = creation_options.policy_drift(reference, reference)
        self.assertFalse(creation_options.has_drift(same))

    def test_fragment_keeps_changed_rules_whole_under_a_new_name_and_plans_cleanly(
        self,
    ):
        reference = policy({"pypi": rule("pypi.org")})
        live = policy(
            {
                "pypi": rule("pypi.org", "files.pythonhosted.org"),
                "extra": rule("example.com"),
            },
            read_write=("/tmp", "/srv"),
        )
        fragment = creation_options.drift_fragment(
            creation_options.policy_drift(reference, live)
        )
        self.assertEqual(
            set(fragment["policy"]["network_policies"]), {"extra", "pypi_local"}
        )
        self.assertEqual(
            fragment["policy"]["network_policies"]["pypi_local"],
            live["network_policies"]["pypi"],
        )
        self.assertEqual(
            fragment["policy"]["filesystem_policy"], {"read_write": ["/srv"]}
        )
        # The fragment is a valid module that merges onto the baseline without conflicts
        # (isolated from host company/options and local/options overlays).
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "policy").symlink_to(
                creation_options.ROOT / "policy", target_is_directory=True
            )
            modules = root / "modules"
            modules.mkdir()
            extra = root / "extra"
            module = extra / "local-policy"
            module.mkdir(parents=True)
            (module / "option.json").write_text(
                json.dumps(
                    {"id": "local-policy", "label": "Local", "help": "Kept", **fragment}
                ),
                encoding="utf-8",
            )
            with mock.patch.multiple(
                creation_options, ROOT=root, DEFAULT_FOLDER=modules
            ):
                definitions = creation_options.discover([extra])
                planned = creation_options.make_plan(definitions, ["local-policy"])[
                    "policy"
                ]
        self.assertIn("pypi_local", planned["network_policies"])
        self.assertIn("/srv", planned["filesystem_policy"]["read_write"])

    def test_policy_only_classification(self):
        self.assertTrue(
            creation_options.policy_only(
                {
                    "id": "p",
                    "label": "P",
                    "help": "H",
                    "depends": ["q"],
                    "policy": {},
                    "env": {},
                }
            )
        )
        for key, value in (
            ("install", {"command": "true", "timeout": 1}),
            ("seed_files", [{}]),
            ("image_layer", {"context": "/x"}),
            ("env", {"A": "1"}),
        ):
            with self.subTest(key=key):
                self.assertFalse(creation_options.policy_only({"id": "p", key: value}))


class SurvivorTests(unittest.TestCase):
    def test_finalize_retry_after_workspace_deletion(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        old, new = upgrade_pair(root)
        old.save(removal_phase="finalizing")
        volumes = {old.id: ["old-home"], new.id: ["new-home"]}

        def delete(*command, **kwargs):
            self.assertEqual(command, ("podman", "volume", "rm", "old-home"))
            volumes[old.id].clear()
            raise OSError("interrupted")

        def finish(revert):
            upgrade.finish_upgrade(
                root, state.find(root, "dev"), revert=revert, dry_run=False, ops=sb
            )

        with (
            mock.patch.object(inventory, "removal_services", return_value=([], None)),
            mock.patch.object(
                inventory,
                "workload_resources",
                side_effect=lambda box, identity: ([], [], volumes[box.id]),
            ),
            mock.patch.object(inventory, "resource_problem", return_value=None),
            mock.patch.object(inventory, "check_removal_state"),
            mock.patch.object(inventory, "verified_image_tag", return_value=None),
            mock.patch.object(state, "run", side_effect=delete),
        ):
            with self.assertRaisesRegex(OSError, "interrupted"):
                finish(False)
            self.assertFalse(volumes[old.id])
            with self.assertRaisesRegex(ValueError, "upgrade finalize"):
                finish(True)
            self.assertFalse(state.find(root, "dev").record.get("removal_phase"))
            finish(False)
        self.assertFalse(old.path.exists())
        self.assertEqual(state.find(root, "dev").id, new.id)
        self.assertEqual(volumes[new.id], ["new-home"])
        self.assertFalse(state.read_registry(root)["upgrades"])

    def test_interrupted_trial_points_to_the_only_safe_retry(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        old, new = upgrade_pair(root)
        for box, operation in ((old, "finalize"), (new, "revert")):
            for phase in ("runtime", "finalizing", "deleting_workspace"):
                box.save(removal_phase=phase)
                for action in (
                    sb.start_workload,
                    upgrade.verify_survivor,
                    upgrade.require_no_pending_upgrade,
                ):
                    with self.subTest(
                        operation=operation, phase=phase, action=action.__name__
                    ):
                        with self.assertRaisesRegex(
                            ValueError, rf"upgrade {operation} --name dev\."
                        ) as error:
                            action(box)
                        self.assertNotIn(" remove ", str(error.exception))
            box.save(removal_phase=None)

    def test_incomplete_or_failed_survivor_blocks_preview_and_execution(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        old, new = upgrade_pair(root)
        for revert, keep in ((True, old), (False, new)):
            (keep.path / "openshell").touch(mode=0o700)
            (keep.path / "gateway.local.toml").touch()
            supervisor = workload_container(keep)
            supervisor["Id"] = "supervisor"
            supervisor["Config"]["Labels"]["openshell.ai/isolation-role"] = "supervisor"
            home = workspace_volume(keep.workload_id)
            missing = ("supervisor", "channel", "control", "workspace")
            for problem in (
                *missing,
                "gateway",
                "supervisor exit",
                "Error",
                "Completed",
                "Provisioning",
                "Ready",
            ):
                containers = [workload_container(keep)]
                if problem != "supervisor":
                    containers.append(supervisor)
                volumes = [] if problem == "workspace" else [home]
                volumes.extend(
                    home | {"Name": f"openshell-{role}-{keep.workload_id}"}
                    for role in ("channel", "control")
                    if problem != role
                )
                gateway = gateway_container(
                    keep,
                    running=problem in ("Error", "Completed", "Provisioning", "Ready"),
                )
                if problem == "gateway":
                    gateway["State"]["ExitCode"] = 1
                containers[0]["State"].update(Status="exited", ExitCode=0)
                supervisor["State"].update(
                    Status="exited", ExitCode=137 if problem == "supervisor exit" else 0
                )
                error = (
                    "incomplete"
                    if problem in missing
                    else "failed"
                    if problem in ("gateway", "supervisor exit")
                    else f"phase is {problem}.*start {keep.name}, then retry"
                )
                for dry_run in (True, False):
                    with (
                        self.subTest(revert=revert, problem=problem, dry_run=dry_run),
                        mock.patch.object(
                            inventory, "discover_services", return_value=[gateway]
                        ),
                        mock.patch.object(
                            inventory, "podman_containers", return_value=containers
                        ),
                        mock.patch.object(
                            inventory, "podman_volumes", return_value=volumes
                        ),
                        mock.patch.object(inventory, "remove") as remove,
                        mock.patch.object(inventory, "preview_removal") as preview,
                        mock.patch.object(
                            state.Sandbox, "metadata", return_value={"phase": problem}
                        ),
                        self.assertRaisesRegex(ValueError, error),
                    ):
                        upgrade.finish_upgrade(
                            root, new, revert=revert, dry_run=dry_run, ops=sb
                        )
                    remove.assert_not_called()
                    preview.assert_not_called()

    def test_survivor_needs_a_phase_that_matches_its_containers(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        old, new = upgrade_pair(root)
        cases: list[tuple[str | None, tuple[bool, bool]]] = [
            (phase, running)
            for phase in ("Error", "Completed", "Unknown")
            for running in ((True, True), (True, False), (False, False))
        ]
        cases += [
            ("Ready", (True, False)),
            ("Ready", (False, True)),
            ("Ready", (False, False)),
            ("Stopped", (True, True)),
            ("Stopped", (True, False)),
            (None, (True, False)),
            (None, (False, True)),
        ]
        for revert, keep in ((True, old), (False, new)):
            for phase, running in cases:
                containers = [
                    {
                        "State": {
                            "Running": item,
                            "Status": "running" if item else "exited",
                            "ExitCode": 0,
                        }
                    }
                    for item in running
                ]
                gateway = gateway_container(keep, running=phase is not None)
                for dry_run in (True, False):
                    with (
                        self.subTest(
                            revert=revert, phase=phase, running=running, dry_run=dry_run
                        ),
                        mock.patch.object(
                            inventory,
                            "removal_services",
                            return_value=([gateway], gateway),
                        ),
                        mock.patch.object(
                            inventory,
                            "workload_resources",
                            return_value=(containers, [], []),
                        ),
                        mock.patch.object(inventory, "check_removal_state"),
                        mock.patch.object(
                            inventory, "resource_problem", return_value=None
                        ),
                        mock.patch.object(inventory, "remove") as remove,
                        mock.patch.object(inventory, "preview_removal") as preview,
                        mock.patch.object(
                            state.Sandbox, "metadata", return_value={"phase": phase}
                        ),
                        self.assertRaisesRegex(
                            ValueError, f"start {keep.name}, then retry"
                        ),
                    ):
                        upgrade.finish_upgrade(
                            root, new, revert=revert, dry_run=dry_run, ops=sb
                        )
                    remove.assert_not_called()
                    preview.assert_not_called()

    def test_survivor_that_fails_while_the_other_side_stops_blocks_deletion(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        old, new = upgrade_pair(root)
        for revert in (True, False):
            with (
                self.subTest(revert=revert),
                mock.patch.object(sb, "stop") as stop,
                mock.patch.object(
                    upgrade, "verify_survivor", side_effect=[None, ValueError("Error")]
                ),
                mock.patch.object(
                    inventory, "removal_services", return_value=([], None)
                ),
                mock.patch.object(
                    inventory, "workload_resources", return_value=([], [], ["home"])
                ),
                mock.patch.object(inventory, "check_removal_state"),
                mock.patch.object(
                    inventory, "needs_gateway_verification", return_value=True
                ),
                mock.patch.object(state.Sandbox, "gateway", mock.Mock()),
                mock.patch.object(
                    state.Sandbox, "metadata", return_value={"phase": "Ready"}
                ),
                mock.patch.object(state, "run") as run,
                mock.patch("sys.stdout", new_callable=io.StringIO),
                self.assertRaisesRegex(ValueError, "Error"),
            ):
                upgrade.finish_upgrade(root, new, revert=revert, dry_run=False, ops=sb)
            stop.assert_called_once()
            run.assert_not_called()
            for box in (old, new):
                self.assertNotIn("removal_phase", box.load().record)

    def test_survivor_with_an_out_of_memory_marker_is_judged_by_its_state(self):
        for case, running, exit_code, stopped, allowed in (
            ("running", True, 0, False, True),
            ("clean exit", False, 0, False, True),
            ("confirmed stop", False, 137, True, True),
            ("unexpected exit", False, 137, False, False),
        ):
            for revert in (True, False):
                root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                old, new = upgrade_pair(root)
                keep = old if revert else new
                keep.save(stopped=stopped)
                (keep.path / "openshell").touch(mode=0o700)
                (keep.path / "gateway.local.toml").touch()
                containers = [workload_container(keep), workload_container(keep)]
                containers[1]["Id"] = "supervisor"
                containers[1]["Config"]["Labels"]["openshell.ai/isolation-role"] = (
                    "supervisor"
                )
                for container in containers:
                    container["State"] = {
                        "Status": "running" if running else "exited",
                        "Running": running,
                        "ExitCode": exit_code,
                        "OOMKilled": True,
                    }
                home = workspace_volume(keep.workload_id)
                volumes = [
                    home,
                    *(
                        home | {"Name": f"openshell-{role}-{keep.workload_id}"}
                        for role in ("channel", "control")
                    ),
                ]
                with (
                    self.subTest(case=case, revert=revert),
                    mock.patch.object(
                        inventory,
                        "discover_services",
                        return_value=[gateway_container(keep, running=running)],
                    ),
                    mock.patch.object(
                        inventory, "podman_containers", return_value=containers
                    ),
                    mock.patch.object(
                        inventory, "podman_volumes", return_value=volumes
                    ),
                    mock.patch.object(inventory, "remove") as remove,
                    mock.patch.object(sb, "start"),
                    mock.patch.object(sb, "resume_services"),
                    mock.patch.object(
                        state.Sandbox, "metadata", return_value={"phase": "Ready"}
                    ),
                    mock.patch("sys.stdout", new_callable=io.StringIO),
                ):
                    if allowed:
                        upgrade.finish_upgrade(
                            root, new, revert=revert, dry_run=False, ops=sb
                        )
                        remove.assert_called_once()
                    else:
                        with self.assertRaisesRegex(ValueError, "failed"):
                            upgrade.finish_upgrade(
                                root, new, revert=revert, dry_run=False, ops=sb
                            )
                        remove.assert_not_called()

    def test_invalid_survivor_blocks_deletion(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        old, new = upgrade_pair(root)
        for revert, keep, discard in ((True, old, new), (False, new, old)):
            (keep.path / "openshell").touch(mode=0o700)
            (keep.path / "gateway.local.toml").touch()
            container = workload_container(keep)
            workspace = workspace_volume(keep.workload_id)
            for containers, volumes, error in (
                ([], [workspace], "surviving workspace"),
                ([container], [], "surviving workspace"),
                ([workload_container(discard)], [workspace], "Unidentified container"),
                (
                    [container],
                    [workspace_volume(discard.workload_id)],
                    "Unidentified volume",
                ),
            ):
                with (
                    self.subTest(
                        revert=revert, error=error, missing_container=not containers
                    ),
                    mock.patch.object(
                        inventory,
                        "discover_services",
                        return_value=[gateway_container(keep)],
                    ),
                    mock.patch.object(
                        inventory, "podman_containers", return_value=containers
                    ),
                    mock.patch.object(
                        inventory, "podman_volumes", return_value=volumes
                    ),
                    mock.patch.object(inventory, "remove") as remove,
                    self.assertRaisesRegex(ValueError, error),
                ):
                    upgrade.finish_upgrade(
                        root, new, revert=revert, dry_run=False, ops=sb
                    )
                remove.assert_not_called()
                self.assertEqual(state.find(root, discard.name).id, discard.id)


class UpgradeStateTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(upgrade, "verify_survivor"))
        self.remove = self.enterContext(mock.patch.object(inventory, "remove"))
        self.start = self.enterContext(mock.patch.object(sb, "start"))
        self.enterContext(mock.patch.object(sb, "resume_browser"))
        self.preview = self.enterContext(
            mock.patch.object(inventory, "preview_removal")
        )
        self.stdout = self.enterContext(
            mock.patch("sys.stdout", new_callable=io.StringIO)
        )

    def test_pending_upgrade_blocks_upgrade_and_remove_on_either_side(self):
        upgrade_pair(self.root)
        with (
            mock.patch.object(state, "state_root", return_value=self.root),
            mock.patch.object(sb, "require_local_podman"),
        ):
            for name in ("dev", "dev-previous"):
                with self.subTest(name=name):
                    with self.assertRaisesRegex(
                        ValueError, "pending upgrade.*upgrade finalize"
                    ):
                        sb.main(["upgrade", "--name", name])
                    with self.assertRaisesRegex(
                        ValueError, "pending upgrade.*upgrade revert --name"
                    ):
                        sb.main(["remove", name, "--delete-workspace"])
            with (
                mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
                self.assertRaises(SystemExit),
            ):
                sb.main(["upgrade", "revert", "--options", "tool"])
            self.assertIn("--options", stderr.getvalue())
        self.remove.assert_not_called()

    def test_names_up_to_the_limit_fit_the_previous_suffix(self):
        box, _ = upgrade_pair(self.root, "a" * state.NAME_LIMIT)
        with self.assertRaises(ValueError):
            state.validate_name("a" * (state.NAME_LIMIT + 1))
        self.assertEqual(
            state.find(self.root, "a" * state.NAME_LIMIT + state.PREVIOUS).id, box.id
        )

    def test_revert_removes_new_side_and_restores_previous(self):
        old, new = upgrade_pair(self.root)
        upgrade.finish_upgrade(self.root, new, revert=True, dry_run=True, ops=sb)
        self.remove.assert_not_called()
        self.assertEqual(self.preview.call_args.args[0].id, new.id)
        self.assertEqual(state.find(self.root, "dev").id, new.id)

        upgrade.finish_upgrade(self.root, new, revert=True, dry_run=False, ops=sb)
        self.remove.assert_called_once_with(
            mock.ANY, True, stop=mock.ANY, sync_host_ssh=None
        )
        self.assertEqual(self.remove.call_args.args[0].id, new.id)
        self.assertFalse(new.path.exists())
        restored = state.find(self.root, "dev")
        self.assertEqual(restored.id, old.id)
        self.assertEqual(state.read_registry(self.root)["default"], old.id)
        self.assertEqual(state.read_registry(self.root)["upgrades"], {})
        self.assertIsNone(state.find(self.root, "dev-previous"))
        self.assertEqual(self.start.call_args.args[0].id, old.id)

    def test_finalize_removes_only_previous_and_clears_pair(self):
        old, new = upgrade_pair(self.root)
        upgrade.finish_upgrade(self.root, old, revert=False, dry_run=True, ops=sb)
        self.remove.assert_not_called()
        self.assertEqual(self.preview.call_args.args[0].id, old.id)
        sync = mock.Mock()
        with (
            mock.patch.object(state, "state_root", return_value=self.root),
            mock.patch.object(sb, "require_local_podman"),
        ):
            sb.main(["upgrade", "finalize", "--name", "dev"], sync_host_ssh=sync)
        self.remove.assert_called_once_with(
            mock.ANY, True, stop=mock.ANY, sync_host_ssh=sync
        )
        self.assertEqual(self.remove.call_args.args[0].id, old.id)
        self.assertFalse(old.path.exists())
        self.assertIsNone(state.find(self.root, "dev-previous"))
        self.assertEqual(state.select_sandbox(self.root, None).id, new.id)
        with self.assertRaisesRegex(ValueError, "no pending upgrade"):
            upgrade.finish_upgrade(
                self.root,
                state.find(self.root, "dev"),
                revert=False,
                dry_run=False,
                ops=sb,
            )

    def test_revert_refuses_mismatched_pair(self):
        old, new = upgrade_pair(self.root)
        peer = registered_sandbox(self.root, "peer")
        registry = state.read_registry(self.root)
        registry["upgrades"][new.id] = peer.id
        state.write_registry(self.root, registry)
        with self.assertRaisesRegex(ValueError, "registry"):
            upgrade.finish_upgrade(self.root, old, revert=True, dry_run=False, ops=sb)
        self.remove.assert_not_called()
        self.assertTrue(peer.manifest.exists())


def args(**fields):
    defaults = {
        "options": [],
        "no_defaults": False,
        "option_dir": [],
        "discard_policy_changes": False,
        "dry_run": False,
        "cpus": None,
        "memory": None,
    }
    return argparse.Namespace(**{**defaults, **fields})


class ReselectionTests(unittest.TestCase):
    definitions: ClassVar[dict[str, dict[str, Any]]] = {
        "tool": {
            "id": "tool",
            "label": "Tool",
            "help": "H",
            "default": False,
            "install": {"command": "true", "timeout": 1},
        },
        "grant": {
            "id": "grant",
            "label": "Grant",
            "help": "H",
            "default": False,
            "policy": {"network_policies": {"grant": rule("example.com")}},
        },
        "preset": {"id": "preset", "label": "Preset", "help": "H", "default": True},
    }

    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        plan = creation_options.make_plan(
            {**self.definitions, "gone": {"id": "gone", "label": "G", "help": "H"}},
            ["tool", "gone"],
        )
        self.box = registered_sandbox(
            Path(directory), "dev", creation_plan=creation_options.snapshot(plan)
        )
        self.stdout = self.enterContext(
            mock.patch("sys.stdout", new_callable=io.StringIO)
        )
        self.enterContext(
            mock.patch.object(limits, "host_totals", return_value=(8, 16.0))
        )
        self.stderr = self.enterContext(
            mock.patch("sys.stderr", new_callable=io.StringIO)
        )

    def test_gateway_edit_during_selection_preserves_the_original(self):
        root = self.box.path.parent.parent
        live = self.box.record["creation_plan"]["policy"]
        changed = policy({"direct": rule("example.com")})
        with (
            mock.patch.object(sb, "check_prerequisites"),
            mock.patch.object(creation_menu, "interactive", return_value=False),
            mock.patch.object(
                creation_options, "discover", return_value=self.definitions
            ),
            mock.patch.object(upgrade, "live_base_policy", side_effect=[live, changed]),
            mock.patch.object(state, "reserve_host_services"),
            mock.patch.object(inventory, "workload_image_tags", return_value=set()),
            mock.patch.object(
                sb, "provision", side_effect=AssertionError("unexpected build")
            ),
            self.assertRaisesRegex(ValueError, "policy.*changed"),
        ):
            upgrade.upgrade(args(name="dev", image=None, forward=[]), root, sb)
        self.assertEqual(state.select_sandbox(root, None).id, self.box.id)
        self.assertEqual(list(self.box.path.parent.iterdir()), [self.box.path])

    def test_prefills_current_selection_and_drops_missing_options(self):
        with mock.patch.object(creation_menu, "interactive", return_value=False):
            plan = upgrade.reselect(self.box, args(), self.definitions, None, "Upgrade")
        self.assertEqual(plan["selected"], ["tool"])
        self.assertIn(
            "dropping options that are no longer available: gone",
            self.stderr.getvalue(),
        )
        with (
            mock.patch.object(creation_menu, "interactive", return_value=True),
            mock.patch.object(
                creation_menu, "creation_choices", return_value="chosen"
            ) as choices,
        ):
            self.assertEqual(
                upgrade.reselect(self.box, args(), self.definitions, "img", "Upgrade"),
                "chosen",
            )
        model = choices.call_args.args[1]
        self.assertEqual(
            (model.selected, model.custom_image, choices.call_args.args[3]),
            (["tool"], "img", "Upgrade"),
        )
        with mock.patch.object(creation_menu, "interactive", return_value=True):
            plan = upgrade.reselect(
                self.box, args(options=["grant"]), self.definitions, None, "Upgrade"
            )
        self.assertEqual(
            plan["selected"], ["tool", "grant"]
        )  # Adds to the current selection.

    def upgrade_policy(self, **fields):
        live = self.box.record["creation_plan"]["policy"]
        with (
            mock.patch.object(
                inventory, "observed_status", return_value=("running", "running")
            ),
            mock.patch.object(state, "get_policy", return_value=live),
            mock.patch.object(
                creation_options, "discover", return_value=self.definitions
            ),
            mock.patch.object(creation_menu, "interactive", return_value=False),
            mock.patch.object(self.box, "cli"),
        ):
            upgrade.upgrade_policy(args(**fields), self.box)

    def test_upgrade_remaps_explicit_port(self):
        self.box.save(forward_ports=[{"local": 8000, "remote": 4096}])
        with (
            mock.patch.object(sb, "check_prerequisites"),
            mock.patch.object(
                upgrade,
                "live_base_policy",
                return_value=self.box.record["creation_plan"]["policy"],
            ),
            mock.patch.object(
                creation_options, "discover", return_value=self.definitions
            ),
            mock.patch.object(
                upgrade, "reselect", return_value=self.box.record["creation_plan"]
            ),
            mock.patch.object(sb, "staging"),
            mock.patch.object(
                sb, "provision", side_effect=OSError("halt")
            ) as provision,
            self.assertRaisesRegex(OSError, "halt"),
        ):
            upgrade.upgrade(
                args(name="dev", image=None, forward=["9000:4096"]), self.box.root, sb
            )
        self.assertEqual(provision.call_args.args[3], [{"local": 9000, "remote": 4096}])

    def test_upgrade_copies_an_ended_workload_and_leaves_it_stopped_on_failure(self):
        for workload in ("error", "completed"):
            with (
                self.subTest(workload=workload),
                mock.patch.object(sb, "check_prerequisites"),
                mock.patch.object(
                    upgrade,
                    "live_base_policy",
                    return_value=self.box.record["creation_plan"]["policy"],
                ),
                mock.patch.object(
                    creation_options, "discover", return_value=self.definitions
                ),
                mock.patch.object(
                    upgrade, "reselect", return_value=self.box.record["creation_plan"]
                ),
                mock.patch.object(sb, "staging"),
                mock.patch.object(sb, "provision"),
                mock.patch.object(sb, "stop") as stop,
                mock.patch.object(state, "record_attempt") as attempt,
                mock.patch.object(
                    inventory, "observed_status", return_value=("running", workload)
                ),
                mock.patch.object(
                    upgrade, "copy_workspace", side_effect=OSError("halt")
                ),
                self.assertRaisesRegex(OSError, "halt"),
            ):
                upgrade.upgrade(
                    args(name="dev", image=None, forward=[]), self.box.root, sb
                )
            self.assertEqual(stop.call_args.args[0].id, self.box.id)
            self.assertFalse(attempt.call_args.kwargs["restart"])

    def test_policy_refresh_updates_and_removes_installer_ports(self):
        tool = self.definitions["tool"]
        with (
            mock.patch.dict(self.definitions, tool=dict(tool, forward_ports=[8000])),
            mock.patch.object(forwarding, "start_forward"),
        ):
            for ports in ([8000], [9000], []):
                self.definitions["tool"] = (
                    dict(tool, forward_ports=ports) if ports else tool
                )
                self.upgrade_policy()
                self.assertEqual(
                    forwarding.declared_forward_specs(self.box.load()),
                    [(p, p) for p in ports],
                )

    def test_policy_refresh_updates_installer_mcp_servers_and_restarts_their_relay(
        self,
    ):
        tool, active = self.definitions["tool"], self.box.path / mcp_relay.OWNER
        server = {"command": ["serve"], "tools": ["read"]}
        with mock.patch.dict(self.definitions):
            for servers, restarted in (
                ({"a": server}, True),
                ({"a": server}, False),
                ({"a": {**server, "tools": ["read", "write"]}}, True),
                ({}, True),
            ):
                active.touch()
                self.definitions["tool"] = (
                    dict(tool, host_mcp=servers) if servers else tool
                )
                self.upgrade_policy()
                self.assertEqual(mcp_relay.servers(self.box.load()), servers)
                self.assertEqual(active.exists(), not restarted)

    def test_removed_mcp_tools_end_the_relay_even_if_host_login_fails(self):
        tool, active = self.definitions["tool"], self.box.path / mcp_relay.OWNER
        with mock.patch.dict(self.definitions):
            self.definitions["tool"] = dict(
                tool, host_mcp={"a": {"command": ["serve"], "tools": ["read", "write"]}}
            )
            self.upgrade_policy()
            active.touch()
            self.definitions["tool"] = dict(
                tool, host_mcp={"a": {"command": ["serve"], "tools": ["read"]}}
            )
            with (
                mock.patch.object(
                    upgrade.host_login,
                    "policy_changed",
                    side_effect=ValueError("gateway"),
                ),
                self.assertRaisesRegex(ValueError, "gateway"),
            ):
                self.upgrade_policy()
            self.assertFalse(active.exists())

    def test_policy_drift_during_selection_aborts_write(self):
        before = self.box.manifest.read_bytes()
        with (
            mock.patch.object(
                inventory, "observed_status", return_value=("running", "running")
            ),
            mock.patch.object(
                state,
                "get_policy",
                side_effect=[self.box.record["creation_plan"]["policy"], {}],
            ),
            mock.patch.object(
                creation_options, "discover", return_value=self.definitions
            ),
            mock.patch.object(creation_menu, "interactive", return_value=False),
            mock.patch.object(self.box, "cli") as cli,
            self.assertRaisesRegex(ValueError, "changed during selection"),
        ):
            upgrade.upgrade_policy(args(options=["grant"]), self.box)
        self.assertFalse(
            any(call.args[:2] == ("policy", "set") for call in cli.call_args_list)
        )
        self.assertEqual(self.box.manifest.read_bytes(), before)

    def test_upgrade_policy_changes_only_packages_that_need_no_rebuild(self):
        self.upgrade_policy(no_defaults=True, options=["tool", "grant"])
        plan = self.box.load().record["creation_plan"]
        self.assertIn("grant", plan["policy"]["network_policies"])
        self.assertEqual(plan["selected"], ["tool", "grant"])

        self.upgrade_policy(options=["preset"])
        with self.assertRaisesRegex(
            ValueError, "upgrade to change tool.*upgrade --name dev"
        ):
            self.upgrade_policy(no_defaults=True, options=["grant"])
        self.assertEqual(
            self.box.load().record["creation_plan"]["selected"],
            ["tool", "grant", "preset"],
        )
        self.upgrade_policy(no_defaults=True, options=["tool"])
        self.assertNotIn(
            "grant",
            self.box.load().record["creation_plan"]["policy"]["network_policies"],
        )

    def test_only_filesystem_changes_ask_for_a_restart(self):
        files = {
            "id": "files",
            "label": "Files",
            "help": "H",
            "policy": {"filesystem_policy": {"read_only": ["/srv"]}},
        }
        with mock.patch.dict(self.definitions, files=files):
            for selected, restart in (
                (["tool", "grant"], False),
                (["tool", "files"], True),
                (["tool"], True),
            ):
                with (
                    self.subTest(selected=selected),
                    mock.patch("sys.stdout", new_callable=io.StringIO) as output,
                ):
                    self.upgrade_policy(no_defaults=True, options=selected)
                    self.assertEqual(
                        "Restart dev to apply the filesystem changes"
                        in output.getvalue(),
                        restart,
                    )

    def test_upgrade_policy_checks_dependencies_and_missing_installed_packages(self):
        with mock.patch.dict(
            self.definitions, {"bundle": {"id": "bundle", "depends": ["tool"]}}
        ):
            self.box.save(
                creation_plan=creation_options.make_plan(self.definitions, [])
            )
            with self.assertRaisesRegex(ValueError, "upgrade to change tool"):
                self.upgrade_policy(options=["bundle"])
            self.box.save(
                creation_plan=creation_options.make_plan(self.definitions, ["bundle"])
            )
            with self.assertRaisesRegex(ValueError, "upgrade to change tool"):
                self.upgrade_policy(no_defaults=True)
        with (
            mock.patch.dict(self.definitions, {}, clear=True),
            self.assertRaisesRegex(ValueError, "upgrade to change tool"),
        ):
            self.upgrade_policy()

    def test_adding_or_removing_a_server_requires_full_upgrade(self):
        server = {"id": "server", "serve": {"command": ["demo"], "port": 8000}}
        with (
            mock.patch.dict(self.definitions, server=server),
            mock.patch.object(forwarding, "start_forward"),
        ):
            with self.assertRaisesRegex(ValueError, "full upgrade.*server"):
                self.upgrade_policy(options=["server"])
            plan = creation_options.make_plan(self.definitions, ["server"])
            self.box.save(
                creation_plan=creation_options.snapshot(plan),
                serving=["server", "gone"],
            )
            self.upgrade_policy()
            self.assertEqual(self.box.load().record["serving"], ["server"])
            with self.assertRaisesRegex(ValueError, "full upgrade.*server"):
                self.upgrade_policy(no_defaults=True)

    def test_policy_upgrade_starts_a_stopped_sandbox_but_a_preview_does_not(self):
        workload = "stopped"

        def start(box):
            nonlocal workload
            workload = "running"

        def run(**fields):
            upgrade.upgrade_command(
                args(operation="policy", name="dev", **fields), self.box.root, sb
            )

        saved = self.box.record["creation_plan"]
        with (
            mock.patch.object(sb, "require_local_podman"),
            mock.patch.object(sb, "start", side_effect=start),
            mock.patch.object(sb, "resume_services") as services,
            mock.patch.object(
                inventory, "observed_status", side_effect=lambda box: (workload,) * 2
            ),
            mock.patch.object(state, "get_policy", return_value=saved["policy"]),
            mock.patch.object(
                creation_options, "discover", return_value=self.definitions
            ),
            mock.patch.object(creation_menu, "interactive", return_value=False),
            mock.patch.object(state.Sandbox, "cli"),
        ):
            with self.assertRaisesRegex(ValueError, "Start dev"):
                run(options=["grant"], dry_run=True)
            self.assertEqual(workload, "stopped")
            services.assert_not_called()

            # The sandbox stays up after a refused change, so it needs its services too.
            with self.assertRaisesRegex(ValueError, "upgrade to change tool"):
                run(options=["grant"], no_defaults=True)
            self.assertEqual(workload, "running")
            services.assert_called_once()
            self.assertEqual(self.box.load().record["creation_plan"], saved)

            workload = "stopped"
            run(options=["grant"])
            self.assertEqual(workload, "running")
            self.assertEqual(services.call_count, 2)
        self.assertEqual(
            self.box.load().record["creation_plan"]["selected"], ["tool", "grant"]
        )

    def test_retry_repairs_failed_stop_and_start_without_replacing_fallback(self):
        fallback = {
            "source": "declared",
            "remote_port": 8000,
            "preferred_local": 8000,
            "local_port": 9000,
            "pid": 1,
        }
        stale = {
            "source": "declared",
            "remote_port": 7000,
            "local_port": 7000,
            "pid": 2,
        }
        forwarding.save_forwards(self.box, [fallback, stale])
        alive = {1, 2}
        replacement = dict(stale, pid=3, local_port=8080, remote_port=8080)

        def stop(pid, sig):
            if kill.call_count == 1:
                raise OSError("stop")
            alive.remove(pid)

        def launch(box, remote, **kwargs):
            if start.call_count == 1:
                raise ValueError("start")
            alive.add(3)
            forwarding.save_forwards(box, forwarding.load_forwards(box) + [replacement])
            return replacement

        with (
            mock.patch.dict(
                self.definitions, ports={"id": "ports", "forward_ports": [8000, 8080]}
            ),
            mock.patch.object(
                forwarding,
                "forward_is_active",
                side_effect=lambda box, e: e["pid"] in alive,
            ),
            mock.patch.object(forwarding.os, "kill", side_effect=stop) as kill,
            mock.patch.object(forwarding, "start_forward", side_effect=launch) as start,
        ):
            for failure in ("stop", "start"):
                with self.assertRaisesRegex(
                    ValueError, f"applied and saved.*{failure}.*upgrade policy"
                ):
                    self.upgrade_policy(options=["ports"])
                self.assertIn(
                    "ports", self.box.load().record["creation_plan"]["selected"]
                )
            self.upgrade_policy(options=["ports"])
            self.upgrade_policy(options=["ports"])
            self.assertEqual(
                forwarding.load_forwards(self.box), [fallback, replacement]
            )
            self.assertEqual(
                [call.args[1] for call in start.call_args_list], [8080, 8080]
            )

    def test_exported_module_preserves_direct_changes_without_prompt(self):
        original = policy({"api": rule("a")})
        self.box.record["creation_plan"]["policy"] = original
        live = policy({"api": rule("a", "b"), "extra": rule("c")})
        fragment = creation_options.drift_fragment(
            creation_options.policy_drift(original, live)
        )
        selected = policy(
            {
                **original["network_policies"],
                **fragment["policy"]["network_policies"],
                "unrelated": rule("d"),
            }
        )
        with mock.patch.object(creation_menu, "interactive", return_value=False):
            upgrade.confirm_policy_drift(self.box, live, False, selected)
            del selected["network_policies"]["extra"]
            with self.assertRaisesRegex(ValueError, "--discard-policy-changes"):
                upgrade.confirm_policy_drift(self.box, live, False, selected)
        self.assertNotIn("api_local", self.stdout.getvalue())

    def test_partial_restrictions_warn_without_exporting_a_module(self):
        self.box.record["creation_plan"]["policy"] = policy(
            {"api": rule("a", "b", binaries=("/curl", "/wget"))}
        )
        live = policy({"api": rule("a", binaries=("/curl",))}, read_only=())
        with (
            mock.patch.object(creation_menu, "interactive", return_value=False),
            self.assertRaisesRegex(ValueError, "--discard-policy-changes"),
        ):
            upgrade.confirm_policy_drift(self.box, live, False)
        output = self.stdout.getvalue()
        for detail in ("Restrictions", "b:443", "/wget", "/usr"):
            self.assertIn(detail, output)
        self.assertNotIn("local-policy", output)

    def test_upgrade_policy_replaces_live_ports_and_keeps_manual_forwards(self):
        with (
            mock.patch.dict(
                self.definitions, {"ports": {"id": "ports", "forward_ports": [8000]}}
            ),
            mock.patch.object(forwarding, "start_forward") as start,
        ):
            self.upgrade_policy(options=["ports"], dry_run=True)
            start.assert_not_called()
            self.upgrade_policy(options=["ports"])
            start.assert_called_once_with(
                self.box, 8000, preferred_local=8000, source="declared"
            )
            entries = [
                {"source": source, "remote_port": 8000, "local_port": port, "pid": port}
                for source, port in [("manual", 9000), ("declared", 8000)]
            ]
            forwarding.save_forwards(self.box, entries)
            with (
                mock.patch.object(
                    forwarding,
                    "forward_is_active",
                    side_effect=lambda box, e: e["pid"] != 8000 or not kill.called,
                ),
                mock.patch.object(forwarding.os, "kill") as kill,
            ):
                self.definitions["ports"] = {"id": "ports", "forward_ports": [8080]}
                self.upgrade_policy()
                kill.assert_called_once_with(8000, forwarding.signal.SIGTERM)
                self.assertEqual(forwarding.load_forwards(self.box), entries[:1])
                start.assert_called_with(
                    self.box, 8080, preferred_local=8080, source="declared"
                )

    def test_upgrade_policy_checklist_refuses_adding_installers(self):
        self.box.save(
            creation_plan=creation_options.make_plan(self.definitions, ["grant"])
        )
        chosen = []

        def checklist(box, model, base_image, verb):
            self.assertFalse(model.toggle(model.items.index(self.definitions["tool"])))
            self.assertIn("upgrade to change tool", model.message)
            self.assertTrue(model.toggle(model.items.index(self.definitions["grant"])))
            chosen.append(model.plan)
            return model.plan

        with (
            mock.patch.object(
                inventory, "observed_status", return_value=("running", "running")
            ),
            mock.patch.object(
                state,
                "get_policy",
                return_value=self.box.record["creation_plan"]["policy"],
            ),
            mock.patch.object(
                creation_options, "discover", return_value=self.definitions
            ),
            mock.patch.object(creation_menu, "interactive", return_value=True),
            mock.patch.object(creation_menu, "creation_choices", side_effect=checklist),
            mock.patch.object(self.box, "cli"),
        ):
            upgrade.upgrade_policy(args(), self.box)
        self.assertEqual(chosen[0]["selected"], [])
        self.assertEqual(self.box.load().record["creation_plan"]["selected"], [])

    def test_drift_requires_flag_without_terminal(self):
        live = state.find(self.box.path.parent.parent, "dev").record["creation_plan"][
            "policy"
        ]
        live["network_policies"]["direct"] = rule("direct.example")
        with mock.patch.object(creation_menu, "interactive", return_value=False):
            with self.assertRaisesRegex(ValueError, "--discard-policy-changes"):
                upgrade.confirm_policy_drift(self.box, live, False)
            upgrade.confirm_policy_drift(self.box, live, True)
        printed = self.stdout.getvalue()
        self.assertIn("rule direct: direct.example:443", printed)
        self.assertIn('"id": "local-policy"', printed)


class OlderRecordTests(unittest.TestCase):
    """Host state of a sandbox that the oldest supported launcher created.

    records/oldest was written by that launcher's own code, with a synthetic module and a short
    baseline. Do not regenerate it with a newer one."""

    definitions: ClassVar[dict[str, dict[str, Any]]] = {
        "tool": {
            "id": "tool",
            "label": "Tool",
            "help": "H",
            "install": {"command": "true", "timeout": 1},
        },
        "server": {
            "id": "server",
            "label": "Server",
            "help": "H",
            "depends": ["tool"],
            "env": {"SERVER_MODE": "changed"},
            "install": {"command": "true", "timeout": 1},
            "serve": {"command": ["server", "--changed"], "port": 5000},
            "policy": {
                "network_policies": {
                    "server_read": rule("server.example"),
                    "server_added": rule("added.example"),
                }
            },
        },
    }

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        source = Path(__file__).resolve().parent / "records/oldest"
        directory = self.root / "sandboxes/0123456789abcdef"
        directory.mkdir(parents=True)
        shutil.copyfile(source / "registry.json", self.root / "registry.json")
        shutil.copyfile(source / "sandbox.json", directory / "sandbox.json")
        self.box = state.select_sandbox(self.root, None)
        self.plan = self.box.record["creation_plan"]
        self.stdout = self.enterContext(
            mock.patch("sys.stdout", new_callable=io.StringIO)
        )
        for target, name, value in (
            (state, "state_root", self.root),
            (inventory, "observed_status", ("running", "running")),
            (state, "get_policy", self.plan["policy"]),
            (creation_options, "discover", self.definitions),
            (creation_menu, "interactive", False),
            (limits, "host_totals", (8, 16.0)),
        ):
            self.enterContext(mock.patch.object(target, name, return_value=value))
        for name in ("require_local_podman", "check_prerequisites", "resume_services"):
            self.enterContext(mock.patch.object(sb, name))
        self.cli = self.enterContext(mock.patch.object(state.Sandbox, "cli"))

    def test_status(self):
        sb.main(["status"])
        self.assertRegex(
            self.stdout.getvalue(), "^dev  gateway=running  workload=running  ssh="
        )
        self.assertNotIn("autostart=disabled", self.stdout.getvalue())

    def test_policy_upgrade_keeps_the_installed_server(self):
        installed = self.plan["options"][1]
        with mock.patch.object(forwarding, "start_forward"):
            sb.main(["upgrade", "policy"])
        self.assertTrue(
            any(call.args[:2] == ("policy", "set") for call in self.cli.call_args_list)
        )
        record = self.box.load().record
        plan = record["creation_plan"]
        self.assertIn("server_added", plan["policy"]["network_policies"])
        self.assertEqual(plan["options"][1]["serve"], installed["serve"])
        self.assertEqual(plan["options"][1]["env"], installed["env"])
        self.assertEqual(record["serving"], ["server"])
        self.assertEqual(
            forwarding.declared_forward_specs(self.box), [(4096, 4096), (3000, 3000)]
        )

    def test_full_upgrade_keeps_the_selection_and_takes_the_new_server(self):
        with (
            mock.patch.object(sb, "staging"),
            mock.patch.object(sb, "provision", side_effect=OSError("halt")) as build,
            self.assertRaisesRegex(OSError, "halt"),
        ):
            sb.main(["upgrade"])
        _, plan, custom_image, forwards = build.call_args.args
        self.assertEqual(plan["selected"], ["server"])
        self.assertEqual(plan["options"][1]["serve"]["port"], 5000)
        self.assertIsNone(custom_image)
        self.assertEqual(forwards, [{"local": 3000, "remote": 3000}])
        self.assertEqual(upgrade.retained_servers(self.box, plan), ["server"])


if __name__ == "__main__":
    unittest.main()
