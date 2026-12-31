import json
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
BUILTINS = HERE.parents[1] / "scripts" / "creation_options"


class ModuleCoverageTests(unittest.TestCase):
    def test_builtin_smoke_scripts(self):
        modules = {
            json.loads(path.read_text())["id"]
            for path in BUILTINS.glob("*/option.json")
        }
        scripts = {
            path.stem for path in (HERE / "modules").glob("*.sh") if path.is_file()
        }
        self.assertTrue(modules)
        self.assertLessEqual(
            scripts, modules, f"Stale smoke scripts: {sorted(scripts - modules)}"
        )
        self.assertLessEqual(
            modules, scripts, f"Missing smoke scripts: {sorted(modules - scripts)}"
        )
