import ctypes
import runpy
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

INSTALLER = Path(__file__).resolve().parents[2] / "images/dev/install-dotnet"


class InstallDotnetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.seed = Path(temp.name)
        self.root = self.seed / ".local/share/dotnet"
        self.install = runpy.run_path(str(INSTALLER))["install"]
        self.env = self.install.__globals__
        self.env.update(ROOT=self.root, SEED=self.seed)
        (self.seed / "version").write_text("9.0.100")
        host = self.seed / "dotnet"
        host.write_text("#!/bin/sh\necho 9.0.100\n")
        host.chmod(0o755)
        with tarfile.open(self.seed / "sdk.tar.gz", "w:gz") as archive:
            archive.add(host, "dotnet")

    def test_refuses_symlinks(self):
        for path in (
            self.root.parent.parent,
            self.root.parent,
            self.root,
            self.root / "dotnet",
        ):
            with self.subTest(path=path):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.symlink_to(
                    self.seed if path != self.root / "dotnet" else self.seed / "dotnet"
                )
                with (
                    patch.dict(self.env, machine=lambda _: "native"),
                    self.assertRaises(ValueError),
                ):
                    self.install()
                path.unlink()

    def test_preserves_existing_sdk(self):
        self.root.mkdir(parents=True)
        host = self.root / "dotnet"
        host.write_text("#!/bin/sh\necho 8.0.100\n")
        host.chmod(0o755)
        (self.seed / "sdk.tar.gz").unlink()
        with patch.dict(self.env, machine=lambda _: "native"):
            self.install()
        self.assertIn("8.0.100", host.read_text())

    def test_rejects_foreign_elf_before_running_host(self):
        def architecture(path):
            return "native" if str(path) == "/usr/bin/readelf" else "foreign"

        with (
            patch.dict(self.env, machine=architecture),
            self.assertRaisesRegex(ValueError, "targets foreign"),
        ):
            self.install()
        self.assertEqual(list(self.root.parent.iterdir()), [])

    def test_missing_staged_version_leaves_no_install(self):
        (self.seed / "version").write_text("10.0.100")
        with (
            patch.dict(self.env, machine=lambda _: "native"),
            self.assertRaisesRegex(ValueError, "10.0.100"),
        ):
            self.install()
        self.assertEqual(list(self.root.parent.iterdir()), [])

    @unittest.skipUnless(
        sys.platform == "linux" and hasattr(ctypes.CDLL(None), "renameat2"),
        "Linux renameat2",
    )
    def test_publishes_only_after_validation(self):
        validate = self.env["check_installation"]

        def check(stage, version):
            validate(stage, version)
            self.assertFalse(self.root.exists())
            self.assertEqual(stage.parent.parent, self.root.parent)

        with patch.dict(self.env, machine=lambda _: "native", check_installation=check):
            self.install()
        self.assertEqual(list(self.root.parent.iterdir()), [self.root])
        self.assertEqual(
            (self.root / "dotnet").read_bytes(), (self.seed / "dotnet").read_bytes()
        )

    @unittest.skipUnless(
        sys.platform == "linux" and hasattr(ctypes.CDLL(None), "renameat2"),
        "Linux renameat2",
    )
    def test_does_not_replace_concurrent_empty_directory(self):
        validate = self.env["check_installation"]

        def check(path, version=None):
            validate(path, version)
            self.root.mkdir()

        with (
            patch.dict(self.env, machine=lambda _: "native", check_installation=check),
            self.assertRaisesRegex(ValueError, "regular executable"),
        ):
            self.install()
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(list(self.root.parent.iterdir()), [self.root])
