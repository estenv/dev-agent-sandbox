import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import creation_options as options
import seed_files


def run_seed(seeds, env, check=True):
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "seed_files.py"), json.dumps(seeds)],
        env=env,
        check=check,
        capture_output=not check,
        text=True,
    )


def write_module(root, option, files=()):
    module = Path(root) / option["id"]
    module.mkdir()
    (module / "option.json").write_text(
        json.dumps({"label": "Label", "help": "Help", **option}), encoding="utf-8"
    )
    for name, content in dict(files).items():
        (module / name).write_text(content, encoding="utf-8")
    return module


class ModuleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / "policy").symlink_to(options.ROOT / "policy", target_is_directory=True)
        self.modules = root / "modules"
        self.modules.mkdir()
        self.enterContext(
            mock.patch.multiple(options, ROOT=root, DEFAULT_FOLDER=self.modules)
        )

    def sample_modules(self):
        write_module(
            self.modules,
            {
                "id": "preset",
                "default": True,
                "group": "Access",
                "policy": {"filesystem_policy": {"read_write": ["/fixture"]}},
            },
        )
        write_module(
            self.modules,
            {"id": "base", "forward_ports": [8100], "install": {"timeout": 30}},
            {"install": "echo setup"},
        )
        write_module(
            self.modules,
            {
                "id": "tool",
                "depends": ["base"],
                "forward_ports": [8100],
                "serve": {"command": ["tool", "start"], "port": 8200},
                "seed_files": [
                    {"source": "seed", "target": "~/.tool", "mode": "create-if-missing"}
                ],
            },
            {"seed": "initial value"},
        )
        return options.discover()


class PlanningTests(ModuleTests):
    def test_equal_environment_values_in_either_order(self):
        for name in ("first", "second"):
            write_module(self.modules, {"id": name, "env": {"SHARED": "true"}})
        definitions = options.discover()
        for selected in (["first", "second"], ["second", "first"]):
            with self.subTest(selected=selected):
                plan = options.make_plan(definitions, selected)
                self.assertEqual([item["id"] for item in plan["options"]], selected)

    def test_conflicting_environment_values_include_dependency_sources(self):
        write_module(self.modules, {"id": "first", "env": {"SHARED": "true"}})
        write_module(self.modules, {"id": "second", "env": {"SHARED": "false"}})
        write_module(self.modules, {"id": "bundle", "depends": ["first", "second"]})
        definitions = options.discover()
        for selected in (["first", "second"], ["second", "first"], ["bundle"]):
            with self.subTest(selected=selected):
                with self.assertRaises(ValueError) as error:
                    options.make_plan(definitions, selected)
                for detail in ("SHARED", "first", "second"):
                    self.assertIn(detail, str(error.exception))

    def test_preview_distinguishes_routes_on_same_host(self):
        def policy(method, path, access):
            endpoint = {
                "host": "example.org",
                "port": 443,
                "access": access,
                "rules": [{"allow": {"method": method, "path": path}}],
            }
            return {"network_policies": {"api": {"endpoints": [endpoint]}}}

        drift = options.policy_drift(
            policy("GET", "/old", "read-only"), policy("POST", "/new", "full")
        )
        for side, route, access in (
            (drift, "POST /new", "full"),
            (drift["restrictions"], "GET /old", "read-only"),
        ):
            preview = options.describe_drift(side)[0]
            self.assertIn(route, preview)
            self.assertIn(access, preview)

    def test_fragment_preserves_added_and_unchanged_rule_names(self):
        old = {"endpoints": [{"host": "old"}]}
        new = {"endpoints": [{"host": "new"}]}
        reference = {"api": old, "api_local_2": old}
        live = {**reference, "api": new, "api_local": old}
        drift = options.policy_drift(
            {"network_policies": reference}, {"network_policies": live}
        )
        self.assertEqual(
            options.drift_fragment(drift)["policy"]["network_policies"],
            {"api_local": old, "api_local_3": new},
        )

    def test_json_merge_skips_valid_and_dangling_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "settings"
            link = Path(directory) / "link"
            link.symlink_to(target)
            for exists in (False, True):
                if exists:
                    target.write_text("{}")
                result = run_seed(
                    [
                        {
                            "mode": "json-merge",
                            "target": str(link),
                            "content": '{"a": 1}',
                        }
                    ],
                    os.environ,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("symlink", result.stderr)
                self.assertEqual(link.readlink(), target)
                self.assertEqual(target.exists(), exists)
                if exists:
                    self.assertEqual(target.read_text(), "{}")

    def test_gateway_defaults_and_unexpected_fields_in_both_directions(self):
        def policy(**fields):
            return {
                "network_policies": {"api": {"endpoints": [{"host": "api", **fields}]}}
            }

        for left, right in [
            (policy(), policy(protocol="rest")),
            (policy(protocol="rest"), policy()),
        ]:
            self.assertFalse(options.has_drift(options.policy_drift(left, right)))
        for changed in (policy(protocol="ssh"), policy(unexpected=True)):
            self.assertTrue(options.policy_drift(policy(), changed)["changed"])
            self.assertTrue(options.policy_drift(changed, policy())["changed"])

    def test_partial_and_whole_grants_in_both_directions(self):
        def policy(names):
            return {
                "network_policies": {
                    "api": {
                        "endpoints": [{"host": n} for n in names],
                        "binaries": [{"path": "/" + n} for n in names],
                    }
                },
                "filesystem_policy": {"read_write": ["/" + n for n in names]},
            }

        small, large = policy(["a"]), policy(["a", "b"])
        large["network_policies"]["other"] = {"endpoints": [{"host": "other"}]}
        grants = options.policy_drift(small, large)
        self.assertIn("other", grants["added"])
        self.assertEqual(grants["changed"]["api"]["endpoints"], [{"host": "b"}])
        self.assertEqual(grants["changed"]["api"]["binaries"], [{"path": "/b"}])
        self.assertEqual(grants["filesystem"], {"read_write": ["/b"]})
        reverse = options.policy_drift(large, small)
        self.assertEqual(reverse["removed"], ["other"])
        for key in ("added", "changed", "filesystem"):
            self.assertEqual(reverse["restrictions"][key], grants[key])
        self.assertFalse(options.drift_fragment(reverse)["policy"])

    def test_host_mcp_servers_are_planned_without_a_rebuild(self):
        server = {
            "command": ["npx", "server"],
            "tools": ["read"],
            "env": {"URL": "https://example.com"},
        }
        for name in ("one", "two"):
            write_module(self.modules, {"id": name, "host_mcp": {"docs": server}})
        definitions = options.discover()
        saved = options.snapshot(options.make_plan(definitions, ["one"]))["options"][0]
        self.assertEqual(saved["host_mcp"], {"docs": server})
        self.assertTrue(options.policy_only(saved))
        with self.assertRaisesRegex(
            ValueError, "two: host MCP server docs is already defined by one"
        ):
            options.make_plan(definitions, ["one", "two"])

    def test_rejects_invalid_host_mcp_servers(self):
        valid = {"command": ["npx"], "tools": ["read"]}
        for servers in (
            {},
            [],
            {"Docs": valid},
            {"docs": []},
            {"docs": {"command": ["npx"]}},
            {"docs": {**valid, "tools": []}},
            {"docs": {**valid, "tools": ["*", "read"]}},
            {"docs": {**valid, "command": "npx"}},
            {"docs": {**valid, "env": {"A": 1}}},
            {"docs": {**valid, "url": "x"}},
        ):
            with (
                self.subTest(servers=servers),
                tempfile.TemporaryDirectory() as directory,
            ):
                write_module(directory, {"id": "bad", "host_mcp": servers})
                with self.assertRaisesRegex(ValueError, "bad: .*host_mcp"):
                    options.discover([directory])

    def test_rejects_unknown_and_derived_keys(self):
        for key in ("forward_port", "image_layer"):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as directory:
                write_module(directory, {"id": "bad", key: True})
                with self.assertRaisesRegex(ValueError, "unknown.*" + key):
                    options.discover([directory])

    def test_module_grant_extends_baseline_without_changing_existing_rules(self):
        baseline = options.make_plan({}, [])["policy"]["network_policies"]
        grant = {
            "endpoints": [{"host": "api.example", "port": 443}],
            "binaries": [{"path": "/usr/bin/tool"}],
        }
        write_module(
            self.modules,
            {"id": "access", "policy": {"network_policies": {"fixture": grant}}},
        )
        plan = options.make_plan(options.discover(), ["access"])
        self.assertEqual(
            options.snapshot(plan)["policy"]["network_policies"],
            {**baseline, "fixture": grant},
        )

    def test_discover_local_options_and_explicit_dirs(self):
        with tempfile.TemporaryDirectory() as directory:
            fake_root = Path(directory)
            local_opts = fake_root / "local/options"
            local_opts.mkdir(parents=True)
            write_module(local_opts, {"id": "local-mod", "default": True})
            extra = fake_root / "extra"
            extra.mkdir()
            write_module(extra, {"id": "extra-mod"})
            with mock.patch.object(options, "ROOT", fake_root):
                discovered = options.discover([extra, extra])
            self.assertIs(discovered["local-mod"]["default"], True)
            self.assertIs(discovered["extra-mod"]["default"], False)
            with self.assertRaisesRegex(ValueError, "Option folder does not exist"):
                options.discover([fake_root / "missing"])

    def test_dependency_deduplicates_setup_and_preserves_explicit_choices(self):
        definitions = self.sample_modules()
        one = options.make_plan(definitions, ["tool"])
        both = options.make_plan(definitions, ["base", "tool"])
        self.assertEqual(one["selected"], ["tool"])
        self.assertEqual([item["id"] for item in one["options"]], ["base", "tool"])
        self.assertEqual(one["options"], both["options"])

    def test_snapshot_keeps_runtime_settings_and_classification_without_setup_payloads(
        self,
    ):
        plan = options.make_plan(self.sample_modules(), ["tool", "preset"], "my-image")
        saved = options.snapshot(plan)
        encoded = json.dumps(saved)
        self.assertNotIn("echo setup", encoded)
        self.assertNotIn("initial value", encoded)
        self.assertEqual(plan["options"][0]["install"]["command"], "echo setup")
        self.assertEqual(saved["custom_image"], "my-image")
        self.assertEqual(saved["policy"], plan["policy"])
        self.assertEqual(
            [options.policy_only(item) for item in saved["options"]],
            [False, False, True],
        )
        self.assertEqual(options.forward_ports(saved["options"]), [8100, 8200])
        self.assertEqual(saved["options"][1]["serve"]["command"], ["tool", "start"])

    def test_multiline_installer_is_validated_and_joined_at_discovery(self):
        with tempfile.TemporaryDirectory() as directory:
            write_module(
                directory,
                {
                    "id": "example",
                    "install": {"command": ["printf one", "printf two"], "timeout": 10},
                },
            )
            definitions = options.discover([directory])
        self.assertEqual(
            definitions["example"]["install"]["command"], "printf one\nprintf two"
        )
        plan = options.make_plan(definitions, ["example"])
        self.assertEqual(
            plan["options"][0]["install"]["command"], "printf one\nprintf two"
        )
        for invalid in ([], ["ok", 1], [""], ""):
            with (
                self.subTest(command=invalid),
                tempfile.TemporaryDirectory() as directory,
            ):
                write_module(
                    directory,
                    {"id": "example", "install": {"command": invalid, "timeout": 10}},
                )
                with self.assertRaisesRegex(ValueError, "install command must be"):
                    options.discover([directory])

    def test_install_rejects_kind_and_unknown_keys(self):
        for install, message in (
            (
                {"kind": "sandbox-shell", "command": "true", "timeout": 10},
                "unknown install keys kind",
            ),
            (
                {"command": "true", "timeout": 10, "user": "root"},
                "unknown install keys user",
            ),
            ({"timeout": 10}, "needs a command or an install file"),
            ({"command": "true"}, "timeout must be a positive integer"),
            ({"command": "true", "timeout": 0}, "timeout must be a positive integer"),
        ):
            with (
                self.subTest(install=install),
                tempfile.TemporaryDirectory() as directory,
            ):
                write_module(directory, {"id": "example", "install": install})
                with self.assertRaisesRegex(ValueError, message):
                    options.discover([directory])

    def test_seed_module_is_importable_and_fails_cleanly_on_bad_config(self):
        entry = {
            "content": '{"a": 1, "nested": {"b": 2}}\n',
            "target": "$HOME/settings.json",
            "mode": "json-merge",
        }
        for bad in ("{not valid json", '["array"]', "123", '"string"'):
            with self.subTest(bad=bad), tempfile.TemporaryDirectory() as directory:
                target = Path(directory) / "settings.json"
                target.write_text(bad, encoding="utf-8")
                with (
                    mock.patch.dict(os.environ, {"HOME": directory}),
                    self.assertRaises(ValueError),
                ):
                    seed_files.apply_entry(entry)
                result = run_seed([entry], {"HOME": directory}, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("seed-files:", result.stderr)
                self.assertEqual(target.read_text(encoding="utf-8"), bad)

    def test_json_merge_keeps_user_values_and_honors_default_target(self):
        entry = {
            "content": '{"a": 1, "nested": {"b": 2, "c": 3}}',
            "target": "${CONF:-$HOME/conf}/s.json",
            "mode": "json-merge",
        }
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "custom/s.json"
            target.parent.mkdir()
            target.write_text(
                json.dumps({"a": 0, "nested": {"b": 9}, "mine": True}), encoding="utf-8"
            )
            for _ in range(2):
                run_seed([entry], {"HOME": directory, "CONF": str(target.parent)})
            self.assertEqual(
                json.loads(target.read_text(encoding="utf-8")),
                {"a": 0, "nested": {"b": 9, "c": 3}, "mine": True},
            )
            self.assertFalse((Path(directory) / "conf").exists())

    def test_create_if_missing_honors_skip_if_exists_and_default_vars(self):
        entry = {
            "content": "x\n",
            "target": "${CONF:-$HOME/conf}/a",
            "mode": "create-if-missing",
            "skip_if_exists": ["~/conf/b"],
        }
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "conf").mkdir()
            (Path(directory) / "conf/b").write_text("", encoding="utf-8")
            run_seed([entry], {"HOME": directory})
            self.assertFalse((Path(directory) / "conf/a").exists())
            (Path(directory) / "conf/b").unlink()
            run_seed([entry], {"HOME": directory})
            self.assertEqual(
                (Path(directory) / "conf/a").read_text(encoding="utf-8"), "x\n"
            )
            result = run_seed(
                [{**entry, "target": "$UNSET/a"}], {"HOME": directory}, check=False
            )
            self.assertIn("UNSET is unset", result.stderr)

    def test_plan_snapshots_module_local_script_and_seed_files(self):
        with tempfile.TemporaryDirectory() as directory:
            mod_dir = Path(directory) / "custom-tool"
            mod_dir.mkdir()
            script_file = mod_dir / "install"
            script_file.write_text("echo original-script\n", encoding="utf-8")
            seed_file = mod_dir / "defaults.json"
            seed_file.write_text('{"flag": false}\n', encoding="utf-8")
            (mod_dir / "option.json").write_text(
                json.dumps(
                    {
                        "id": "custom-tool",
                        "label": "Custom Tool",
                        "help": "Module with script and seed file.",
                        "install": {"timeout": 30},
                        "seed_files": [
                            {
                                "source": "defaults.json",
                                "target": "$HOME/.custom.json",
                                "mode": "json-merge",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            defs = options.discover([directory])
            plan = options.make_plan(defs, ["custom-tool"])

            # Mutating or removing host files after planning must not affect the plan.
            script_file.write_text("echo mutated-script\n", encoding="utf-8")
            seed_file.unlink()
            option = plan["options"][0]
            self.assertNotIn("script", option["install"])
            self.assertEqual(option["install"]["command"], "echo original-script\n")
            self.assertNotIn("source", option["seed_files"][0])
            self.assertEqual(option["seed_files"][0]["content"], '{"flag": false}\n')

    def test_invalid_assets_and_fields_fail_discovery(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "outside.sh").write_text("echo hi\n", encoding="utf-8")
            write_module(
                directory,
                {
                    "id": "escape",
                    "seed_files": [
                        {
                            "source": "../outside.sh",
                            "target": "$HOME/x",
                            "mode": "create-if-missing",
                        }
                    ],
                },
            )
            with self.assertRaisesRegex(ValueError, "escapes module directory"):
                options.discover([directory])

        seed = {"source": "bad.json", "target": "$HOME/x.json", "mode": "json-merge"}
        for content, message in (
            ("[1, 2, 3]\n", "must be a JSON object"),
            ('{"a": 1, "a": 2}', "duplicate JSON key"),
        ):
            with (
                self.subTest(content=content),
                tempfile.TemporaryDirectory() as directory,
            ):
                write_module(
                    directory,
                    {"id": "bad-json", "seed_files": [seed]},
                    {"bad.json": content},
                )
                with self.assertRaisesRegex(ValueError, message):
                    options.discover([directory])

        for extra in (
            {"install": None},
            {"policy": []},
            {"order": "10"},
            {"order": True},
            {"order": 1.5},
            {"default": "yes"},
            {"group": "   "},
            {"env": {"1BAD": "x"}},
            {"forward_ports": [False]},
            {"forward_ports": [65536]},
            {"forward_ports": 80},
            {"serve": {"command": ["x"], "port": 0}},
            {"serve": {"command": ["x"], "port": 80, "wait_for_pairing": "false"}},
            {"serve": {"command": [], "port": 80}},
            {"serve": {"command": "x", "port": 80}},
            {"serve": {"command": ["x"], "port": 80, "extra": 1}},
            {"policy": {"network_policies": {"r": {"endpoints": []}}}},
            {"policy": {"network_policies": {"r": {"binaries": []}}}},
            {
                "policy": {
                    "network_policies": {
                        "r": {"binaries": [{"path": "/bin/x"}], "extra": 1}
                    }
                }
            },
            {"policy": {"other": {}}},
            {"policy": {"filesystem_policy": {"read_write": ["relative/path"]}}},
            {"policy": {"filesystem_policy": {"read_only": [""]}}},
            {"policy": {"filesystem_policy": {"read_write": [123]}}},
            {"policy": {"filesystem_policy": {"read_write": "/dev/pts"}}},
            {"policy": {"filesystem_policy": {"unknown_key": ["/tmp"]}}},
        ):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as directory:
                write_module(directory, {"id": "bad", **extra})
                with self.assertRaises(ValueError):
                    options.discover([directory])

        for bad_option in (
            '{"id": "dup", "id": "dup", "label": "L", "help": "H"}',
            '{"x": [1, 2\n',
            "[]\n",
        ):
            with (
                self.subTest(bad_option=bad_option),
                tempfile.TemporaryDirectory() as directory,
            ):
                Path(directory, "bad").mkdir()
                Path(directory, "bad/option.json").write_text(
                    bad_option, encoding="utf-8"
                )
                with self.assertRaises(ValueError):
                    options.discover([directory])

    def test_discovery_orders_ordered_first_then_by_id(self):
        with tempfile.TemporaryDirectory() as directory:
            for option in (
                {"id": "zebra"},
                {"id": "alpha"},
                {"id": "late", "order": 9},
                {"id": "early", "order": 5},
            ):
                write_module(directory, option)
            self.assertEqual(
                list(options.discover([directory])), ["early", "late", "alpha", "zebra"]
            )

    def test_compose_policy_merge_conflicts_and_dedup(self):
        endpoint_a = [
            {
                "host": "example.com",
                "port": 443,
                "protocol": "rest",
                "enforcement": "enforce",
            }
        ]
        endpoint_b = [
            {
                "host": "other.example.com",
                "port": 443,
                "protocol": "rest",
                "enforcement": "enforce",
            }
        ]
        conflict_defs = {
            "opt-a": {
                "id": "opt-a",
                "policy": {
                    "network_policies": {
                        "shared_rule": {
                            "endpoints": endpoint_a,
                            "binaries": [{"path": "/usr/bin/a"}],
                        },
                    }
                },
            },
            "opt-b": {
                "id": "opt-b",
                "policy": {
                    "network_policies": {
                        "shared_rule": {
                            "endpoints": endpoint_b,
                            "binaries": [{"path": "/usr/bin/b"}],
                        },
                    }
                },
            },
        }
        with self.assertRaisesRegex(
            ValueError, "conflicting network policy shared_rule"
        ):
            options.compose_policy(conflict_defs, ["opt-a", "opt-b"])
        merge_defs = {
            "opt-a": {
                "id": "opt-a",
                "policy": {
                    "network_policies": {
                        "shared_rule": {
                            "endpoints": endpoint_a,
                            "binaries": [
                                {"path": "/usr/bin/a"},
                                {"path": "/usr/bin/shared"},
                            ],
                        },
                    }
                },
            },
            "opt-b": {
                "id": "opt-b",
                "policy": {
                    "network_policies": {
                        "shared_rule": {
                            "endpoints": endpoint_a,
                            "binaries": [
                                {"path": "/usr/bin/shared"},
                                {"path": "/usr/bin/b"},
                            ],
                        },
                    }
                },
            },
        }
        merged = options.compose_policy(merge_defs, ["opt-a", "opt-b"])
        self.assertEqual(
            merged["network_policies"]["shared_rule"]["endpoints"], endpoint_a
        )
        self.assertEqual(
            merged["network_policies"]["shared_rule"]["binaries"],
            [
                {"path": "/usr/bin/a"},
                {"path": "/usr/bin/shared"},
                {"path": "/usr/bin/b"},
            ],
        )
        self.assertEqual(
            merge_defs["opt-a"]["policy"]["network_policies"]["shared_rule"][
                "binaries"
            ],
            [{"path": "/usr/bin/a"}, {"path": "/usr/bin/shared"}],
        )

    def test_dependency_errors(self):
        for definitions, selected, message in [
            ({"a": {"depends": ["b"]}}, ["a"], "a requires missing option b"),
            ({"a": {"depends": ["b"]}, "b": {"depends": ["a"]}}, ["a"], "a -> b -> a"),
        ]:
            with (
                self.subTest(message=message),
                self.assertRaisesRegex(ValueError, message),
            ):
                options.resolve(definitions, selected)

    def test_duplicate_ids(self):
        write_module(self.modules, {"id": "duplicate"})
        with tempfile.TemporaryDirectory() as directory:
            write_module(directory, {"id": "duplicate"})
            with self.assertRaisesRegex(ValueError, "Duplicate option ID: duplicate"):
                options.discover([directory])

    def test_image_layers_and_filesystem_grants(self):
        for name in ("first", "second"):
            write_module(
                self.modules,
                {
                    "id": name,
                    "policy": {"filesystem_policy": {"read_write": ["/fixture"]}},
                },
                {"Dockerfile": "FROM scratch"},
            )
        plan = options.make_plan(options.discover(), ["first", "second"])
        self.assertEqual(
            plan["policy"]["filesystem_policy"]["read_write"].count("/fixture"), 1
        )
        for saved in options.snapshot(plan)["options"]:
            self.assertIs(saved["image_layer"], True)
        for option in plan["options"]:
            self.assertEqual(
                Path(option["image_layer"]["context"]), self.modules / option["id"]
            )

    def test_binary_only_policy_extension_appends_and_requires_existing_rule(self):
        baseline_rules = options.make_plan({}, [])["policy"]["network_policies"]
        existing_rule = next(iter(baseline_rules))
        existing_bin = baseline_rules[existing_rule]["binaries"][0]
        added_bin = {"path": "/sandbox/.local/bin/extra-tool"}
        write_module(
            self.modules,
            {
                "id": "extender",
                "policy": {
                    "network_policies": {
                        existing_rule: {"binaries": [existing_bin, added_bin]},
                    }
                },
            },
        )
        plan = options.make_plan(options.discover(), ["extender"])
        merged = plan["policy"]["network_policies"][existing_rule]
        self.assertEqual(
            merged["endpoints"], baseline_rules[existing_rule]["endpoints"]
        )
        self.assertEqual(
            merged["binaries"], [*baseline_rules[existing_rule]["binaries"], added_bin]
        )

        write_module(
            self.modules,
            {
                "id": "orphan",
                "policy": {
                    "network_policies": {
                        "nonexistent_rule": {"binaries": [added_bin]},
                    }
                },
            },
        )
        with self.assertRaisesRegex(ValueError, "must define endpoints"):
            options.make_plan(options.discover(), ["orphan"])

    def test_builtin_modules_discover_and_plan_in_isolation(self):
        real_default = Path(__file__).resolve().parents[2] / "scripts/creation_options"
        with mock.patch.object(options, "DEFAULT_FOLDER", real_default):
            definitions = options.discover()
            self.assertTrue(definitions)
            for name in definitions:
                with self.subTest(module=name):
                    plan = options.make_plan(definitions, [name])
                    json.dumps(plan)
            all_plan = options.make_plan(definitions, list(definitions))
            self.assertEqual(set(all_plan["selected"]), set(definitions))
            json.dumps(options.snapshot(all_plan))


if __name__ == "__main__":
    unittest.main()
