import curses
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import creation_menu
import sandbox
from test_creation_options import ModuleTests


def rule(host):
    return {
        "endpoints": [{"host": host, "port": 443}],
        "binaries": [{"path": "/usr/bin/tool"}],
    }


def definitions():
    return {
        "runtime": {
            "id": "runtime",
            "label": "Runtime",
            "help": "A runtime",
            "group": "Runtimes",
        },
        "agent": {
            "id": "agent",
            "label": "Agent",
            "help": "Needs the runtime",
            "group": "Agents",
            "depends": ["runtime"],
            "policy": {"network_policies": {"agent_api": rule("api.agent.example")}},
        },
        "rival": {
            "id": "rival",
            "label": "Rival",
            "help": "Conflicts with agent",
            "group": "Agents",
            "policy": {"network_policies": {"agent_api": rule("other.example")}},
        },
        "preset": {
            "id": "preset",
            "label": "Preset",
            "help": "On by default",
            "default": True,
        },
    }


class ChecklistTests(unittest.TestCase):
    def test_summary_shows_extra_filesystem_access_and_loopback_ports(self):
        items = definitions()
        items["runtime"]["forward_ports"] = [8080]
        items["agent"]["serve"] = {"port": 9090}
        items["agent"]["policy"]["filesystem_policy"] = {
            "read_only": ["/etc", "/data"],
            "read_write": ["/work"],
        }
        items["agent"]["host_mcp"] = {
            "docs": {"command": ["npx", "docs-mcp"], "tools": ["read", "search"]}
        }
        summary = creation_menu.Checklist(items, selected=["agent"]).summary("base")
        self.assertIn("  docs: npx docs-mcp (tools: read, search)", summary)
        self.assertIn("Loopback ports: 8080, 9090", summary)
        self.assertIn("Additional filesystem access (read-only): /data", summary)
        self.assertIn("Additional filesystem access (read-write): /work", summary)

    def test_overlay_joins_first_group_without_reordering_defaults(self):
        items = definitions()
        items["overlay"] = {
            "id": "overlay",
            "label": "Overlay",
            "group": "Runtimes",
            "default": True,
        }
        model = creation_menu.Checklist(items)
        self.assertEqual(model.selected, ["preset", "overlay"])
        self.assertEqual(
            [text for index, text in model.rows() if index is None],
            ["Runtimes", "Agents", "Other"],
        )
        self.assertEqual(model.items[1]["id"], "overlay")
        model.toggle(1)
        self.assertEqual(model.selected, ["preset"])

    def test_binary_extension_does_not_claim_a_new_host(self):
        items = {
            "tool": {
                "id": "tool",
                "policy": {
                    "network_policies": {
                        "npm_read": {"binaries": [{"path": "/fixture/tool"}]}
                    }
                },
            }
        }
        model = creation_menu.Checklist(items, selected=["tool"])
        summary = " ".join(model.summary("base"))
        self.assertIn("/fixture/tool", summary)
        self.assertNotIn("registry.npmjs.org", summary)

    def test_defaults_preselected_and_dependencies_marked_required(self):
        model = creation_menu.Checklist(definitions())
        self.assertEqual(model.selected, ["preset"])
        model.toggle(1)  # agent
        self.assertEqual(model.selected, ["preset", "agent"])
        self.assertEqual(model.status("agent"), "x")
        self.assertEqual(model.status("runtime"), "+")
        self.assertEqual(model.status("rival"), " ")

    def test_conflicting_toggle_keeps_previous_selection(self):
        model = creation_menu.Checklist(definitions(), selected=["agent"])
        self.assertFalse(model.toggle(2))  # rival
        self.assertIn("conflicting network policy", model.message)
        model.move(1)
        self.assertEqual(model.message, "")
        self.assertEqual(model.selected, ["agent"])
        self.assertTrue(model.toggle(1))
        self.assertEqual(model.message, "")
        self.assertEqual(model.selected, [])

    def test_rows_group_items_and_cursor_is_clamped(self):
        model = creation_menu.Checklist(definitions())
        self.assertEqual(
            [text for index, text in model.rows() if index is None],
            ["Runtimes", "Agents", "Other"],
        )
        model.move(-5)
        self.assertEqual(model.cursor, 0)
        model.move(99)
        self.assertEqual(model.cursor, 3)

    def test_summary_lists_required_options_and_extra_hosts(self):
        model = creation_menu.Checklist(definitions(), selected=["agent"])
        lines = creation_menu.summary_lines(model.plan, "base:image")
        self.assertIn("Selected: agent", lines)
        self.assertIn("Required: runtime", lines)
        self.assertIn("Base image: base:image", lines)
        self.assertIn("  agent_api: api.agent.example", lines)
        empty = creation_menu.Checklist(definitions(), selected=[])
        self.assertIn(
            "Additional network access: none",
            creation_menu.summary_lines(empty.plan, "base:image"),
        )


class FakeScreen:
    def __init__(self, keys, size=(12, 80)):
        self.keys = list(keys)
        self.size = size
        self.frames = []
        self.current = {}
        self.delay = True

    def nodelay(self, flag):
        self.delay = not flag

    def keypad(self, flag):
        pass

    def getmaxyx(self):
        return self.size

    def erase(self):
        self.current = {}

    def addnstr(self, y, x, text, limit, attr=0):
        self.current[y] = text[:limit]

    def refresh(self):
        self.frames.append("\n".join(self.current[y] for y in sorted(self.current)))

    def getch(self):
        # None marks a pause in typing: no key is pending for a non-blocking read.
        if not self.delay and (not self.keys or self.keys[0] is None):
            if self.keys:
                self.keys.pop(0)
            return -1
        while self.keys and self.keys[0] is None:
            self.keys.pop(0)
        if not self.keys:
            raise AssertionError("Menu asked for more input than the test supplied")
        key = self.keys.pop(0)
        return ord(key) if isinstance(key, str) else key


def drive(keys, size=(12, 80)):
    screen = FakeScreen(keys, size)
    model = creation_menu.Checklist(definitions())
    with (
        mock.patch.object(curses, "curs_set"),
        mock.patch.object(curses, "use_default_colors"),
    ):
        result = creation_menu._Screen(screen, "demo", model, "base:image").loop()
    return result, screen


class ScreenTests(unittest.TestCase):
    def test_narrow_review_keeps_network_hosts_visible(self):
        _, screen = drive([curses.KEY_DOWN, " ", "\n", "y"], size=(40, 24))
        self.assertIn("api.agent.example", screen.frames[-1])

    def test_toggle_review_and_confirm(self):
        result, screen = drive([curses.KEY_DOWN, " ", "\n", "\n"])
        self.assertEqual(result["selected"], ["preset", "agent"])
        self.assertIn("> [x] Agent (agent)", screen.frames[2])
        self.assertIn("  [+] Runtime (runtime)", screen.frames[2])
        self.assertIn("Required: runtime", screen.frames[-1])

    def test_back_from_review_returns_to_checklist(self):
        result, screen = drive(["\n", "b", " ", "\n", "y"])
        self.assertEqual(result["selected"], ["preset", "runtime"])
        self.assertIn("Review demo", screen.frames[1])
        self.assertIn("choose optional modules", screen.frames[2])

    def test_cancel_from_either_screen(self):
        self.assertIsNone(drive(["q"])[0])
        self.assertIsNone(drive([27])[0])
        self.assertIsNone(drive(["\n", "q"])[0])

    def test_unrecognized_escape_sequence_does_not_cancel(self):
        result, _ = drive([27, "[", "Z", None, " ", "\n", "\n"])
        self.assertEqual(result["selected"], ["preset", "runtime"])

    def test_conflict_message_shown_in_status_line(self):
        _, screen = drive([curses.KEY_DOWN, " ", curses.KEY_DOWN, " ", "q"])
        self.assertIn("conflicting network policy", screen.frames[-1])

    def test_small_terminal_scrolls_to_cursor(self):
        _, screen = drive([curses.KEY_END, "q"], size=(6, 40))
        self.assertIn("> [x] Preset", screen.frames[-1])


class FallbackTests(unittest.TestCase):
    def test_dumb_or_missing_terminal_uses_plain_prompt(self):
        with (
            mock.patch.object(sys.stdin, "isatty", return_value=True),
            mock.patch.object(sys.stdout, "isatty", return_value=True),
        ):
            for term in ("", "dumb", "unknown"):
                with (
                    self.subTest(term=term),
                    mock.patch.dict("os.environ", {"TERM": term}),
                ):
                    self.assertFalse(creation_menu.curses_available())
        with mock.patch.object(sys.stdin, "isatty", return_value=False):
            self.assertFalse(creation_menu.curses_available())


class SelectionTests(ModuleTests):
    def test_line_menu_cancels_on_interruption(self):
        model = creation_menu.Checklist(self.sample_modules())
        for error in (EOFError, KeyboardInterrupt):
            with (
                mock.patch("builtins.input", side_effect=error),
                mock.patch("builtins.print"),
            ):
                self.assertIsNone(
                    creation_menu.line_creation_choices(
                        SimpleNamespace(name="dev"), model, "base"
                    )
                )

    def test_default_option_preselected_and_toggleable(self):
        definitions = self.sample_modules()
        choice = str(
            creation_menu.Checklist(definitions).items.index(definitions["preset"]) + 1
        )
        for answers, selected in ((["yes"], ["preset"]), ([choice, "yes"], [])):
            with (
                self.subTest(answers=answers),
                mock.patch("builtins.input", side_effect=answers),
                mock.patch("builtins.print"),
            ):
                model = creation_menu.Checklist(definitions)
                plan = creation_menu.line_creation_choices(
                    SimpleNamespace(name="example"), model, "base:image"
                )
                self.assertEqual(plan["selected"], selected)

    def test_interactive_create_requires_terminal(self):
        args = sandbox.parser().parse_args(["create", "example"])
        with (
            mock.patch.object(sys.stdin, "isatty", return_value=False),
            self.assertRaisesRegex(ValueError, "--options"),
        ):
            sandbox.create(args, self.modules.parent)

    def test_scripted_plan_defaults_and_dependencies(self):
        definitions = self.sample_modules()
        for argv, selected in (
            (["--options", "tool"], ["preset", "tool"]),
            (
                ["--options", "tool, base", "--options", "preset"],
                ["preset", "tool", "base"],
            ),
        ):
            with self.subTest(argv=argv):
                args = sandbox.parser().parse_args(["create", "example", *argv])
                plan = creation_menu.selection_model(args, definitions, None).plan
                self.assertEqual(plan["selected"], selected)
                if "tool" in selected:
                    self.assertEqual(
                        [
                            item["id"]
                            for item in plan["options"]
                            if item["id"] != "preset"
                        ],
                        ["base", "tool"],
                    )

    def test_scripted_plan_reports_all_unknown_ids(self):
        with self.assertRaisesRegex(ValueError, "nope, nada"):
            args = sandbox.parser().parse_args(
                ["restore", "archive", "--options", "tool,nope,nope,nada"]
            )
            creation_menu.selection_model(args, self.sample_modules(), None)


if __name__ == "__main__":
    unittest.main()
