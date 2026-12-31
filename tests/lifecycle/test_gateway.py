import hashlib
import io
import itertools
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import gateway
import openshell_cli
import state
from sandbox_fixtures import completed, staged_sandbox


class GatewayTests(unittest.TestCase):
    def test_create_exposes_only_loopback_and_registers_local_gateway(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        box = staged_sandbox(root, "dev", slot=7)
        box.gateway.client.touch(mode=0o700)
        with (
            patch.object(box.gateway, "run") as run,
            patch.object(box, "cli", return_value=completed()),
        ):
            box.gateway.create("/run/user/1000/podman.sock")
        commands = [call.args for call in run.call_args_list]
        (launch,) = (argv for argv in commands if "-d" in argv)
        pairs = list(itertools.pairwise(launch))
        self.assertEqual(
            [value for flag, value in pairs if flag == "-p"], ["127.0.0.1:24007:24007"]
        )
        self.assertIn(("-e", "OPENSHELL_ENABLE_MTLS_AUTH=true"), pairs)
        self.assertIn(("-e", f"OPENSHELL_LOCAL_TLS_DIR={box.path}/tls"), pairs)
        self.assertIn(("-v", "/run/user/1000/podman.sock:/var/run/podman.sock"), pairs)
        self.assertIn(
            (
                box.gateway.client,
                "gateway",
                "add",
                "--local",
                "--name",
                box.project,
                "https://127.0.0.1:24007",
            ),
            commands,
        )
        # The gateway binds its driver socket at $XDG_STATE_HOME/openshell/run/podman/XXXXXX/driver.sock,
        # which must fit a Unix socket address (107 bytes) however long the state directory is.
        environment = dict(value.split("=", 1) for flag, value in pairs if flag == "-e")
        socket = (
            Path(environment["XDG_STATE_HOME"])
            / "openshell/run/podman/XXXXXX/driver.sock"
        )
        self.assertLessEqual(len(os.fsencode(socket)), 107)
        self.assertTrue(socket.is_absolute())

    def test_clients_share_private_settings_without_redirecting_podman(self):
        with (
            tempfile.TemporaryDirectory(prefix="gateway % ") as directory,
            patch.dict(
                os.environ,
                XDG_CONFIG_HOME="/host",
                OPENSHELL_GATEWAY="peer",
                OPENSHELL_GATEWAY_ENDPOINT="https://peer",
                OPENSHELL_GATEWAY_INSECURE="true",
            ),
        ):
            box = state.Sandbox(Path(directory), "0123456789abcdef")
            box.path.mkdir(parents=True)
            client = box.path / "openshell"
            client.write_text(
                "#!/usr/bin/env python3\nimport os, json\nprint(json.dumps(dict(os.environ)))\n"
            )
            client.chmod(0o700)
            direct = box.cli("whoami", capture=True)
            proxy = state.run(*state.ssh_proxy_args(box), capture=True)
            for env in (
                json.loads(direct.stdout),
                json.loads(proxy.stdout),
                state.cli_env(box),
            ):
                self.assertEqual(env["XDG_CONFIG_HOME"], str(box.path / "client"))
                self.assertEqual(env["OPENSHELL_LOCAL_TLS_DIR"], str(box.path / "tls"))
                self.assertFalse(
                    any(key.startswith("OPENSHELL_GATEWAY") for key in env)
                )
            self.assertEqual(os.environ["XDG_CONFIG_HOME"], "/host")

    def test_ssh_proxy_always_pins_host_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            box = state.Sandbox(Path(directory), "0123456789abcdef")
            box.path.mkdir(parents=True)
            box.save()
            pins = [
                arg
                for arg in state.ssh_proxy_args(box)
                if arg.startswith("--known-hosts=")
            ]
            self.assertEqual(len(pins), 1)
            self.assertEqual(Path(pins[0].partition("=")[2]).parent, box.path)

    def test_image_tag_tracks_input_names_and_contents(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(gateway, "REPO", Path(directory)),
        ):
            file = gateway.REPO / "images/dev/file"
            file.parent.mkdir(parents=True)
            file.write_text("first")
            original = gateway.inputs_tag()
            cache = file.parent / "__pycache__"
            cache.mkdir()
            (cache / "ignored").touch()
            self.assertEqual(original, gateway.inputs_tag())
            file.write_text("second")
            changed = gateway.inputs_tag()
            self.assertNotEqual(original, changed)
            file.rename(file.with_name("renamed"))
            self.assertNotEqual(changed, gateway.inputs_tag())

    def test_readiness_failure_is_bounded_even_if_logs_hang(self):
        box = state.Sandbox(Path("/state"), "0123456789abcdef")
        with (
            patch.object(
                box, "cli", side_effect=subprocess.TimeoutExpired("whoami", 5)
            ),
            patch.object(
                box.gateway, "logs", side_effect=subprocess.TimeoutExpired("logs", 10)
            ),
            self.assertRaisesRegex(ValueError, "did not become ready"),
        ):
            box.gateway.wait_gateway(attempts=1)


FAKE_PODMAN = """#!/usr/bin/env python3
import json, os, sys
path = os.environ["FAKE_PODMAN_STATE"]
db = json.load(open(path))
args = [a for a in sys.argv[1:] if a != "--"]
def save():
    json.dump(db, open(path, "w"))
def resolve(ref):
    ref = ref.removeprefix("localhost/")
    return ref if ref in db["images"] else next((i for i, t in db["images"].items() if ref in t), None)
if args[0] == "build":
    if db.get("fail_build"):
        sys.exit(1)
    tags = [args[i + 1] for i, a in enumerate(args) if a == "-t"]
    for t in db["images"].values():
        t[:] = [x for x in t if x not in tags]
    db["images"]["new"] = tags
elif args[:2] == ["image", "inspect"]:
    image = resolve(args[-1])
    if image is None:
        sys.exit(125)
    print(len(db["images"][image]) if "len" in args[3] else image)
elif args[0] == "images":
    for t in db["images"].values():
        for x in t:
            print("localhost/" + x)
elif args[:2] == ["image", "rm"]:
    image = resolve(args[-1])
    if image is None:
        sys.exit(1)
    tags = db["images"][image]
    ref = args[-1].removeprefix("localhost/")
    if ref in tags and len(tags) > 1:
        tags.remove(ref)
    elif image in db["in_use"]:
        sys.exit(2)
    else:
        del db["images"][image]
save()
"""


class PrepareImageTests(unittest.TestCase):
    def test_cleanup_failures_only_warn(self):
        for error in (OSError("unavailable"), subprocess.TimeoutExpired("podman", 60)):
            with (
                patch.object(gateway, "podman_quiet", side_effect=error),
                patch("sys.stderr", new_callable=io.StringIO) as stderr,
            ):
                gateway.release_old_bases("dev:inputs-0123456789abcdef", "old")
                self.assertIn("Warning", stderr.getvalue())

    def test_cache_requires_matching_input_and_base_ids(self):
        for ids, expected in ((b"abc\nabc\n", 0), (b"abc\ndef\n", 1)):
            builds = []

            def podman(argv, builds=builds, ids=ids, **kwargs):
                if argv[1] == "build":
                    builds.append(argv)
                return completed(stdout=ids)

            with (
                self.subTest(ids=ids),
                patch.object(gateway.subprocess, "run", side_effect=podman),
                patch.object(gateway, "release_old_bases"),
            ):
                gateway.prepare_image(rebuild=False)
                self.assertEqual(len(builds), expected)

    def test_build_retries_failures_but_propagates_signals_immediately(self):
        for code, attempts in ((1, 3), (-15, 1)):
            with (
                self.subTest(code=code),
                patch.object(gateway, "podman_quiet", return_value=completed()),
                patch.object(gateway.time, "sleep"),
                patch.object(
                    gateway.subprocess, "run", return_value=completed(returncode=code)
                ) as build,
                self.assertRaises(subprocess.CalledProcessError) as error,
            ):
                gateway.prepare_image(rebuild=True)
            self.assertEqual(error.exception.returncode, code)
            self.assertEqual(build.call_count, attempts)

    def run_prepare(self, images, in_use=(), fail_build=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "podman").write_text(FAKE_PODMAN)
            (root / "podman").chmod(0o700)
            db = root / "db.json"
            db.write_text(
                json.dumps(
                    {"images": images, "in_use": list(in_use), "fail_build": fail_build}
                )
            )
            env = {"PATH": f"{root}:{os.environ['PATH']}", "FAKE_PODMAN_STATE": str(db)}
            with (
                patch.dict(os.environ, env),
                patch.object(gateway, "BASE_IMAGE", "dev:local"),
                patch.object(
                    gateway, "inputs_tag", return_value="dev:inputs-0123456789abcdef"
                ),
                patch.object(gateway.time, "sleep"),
            ):
                try:
                    gateway.prepare_image(rebuild=True)
                except subprocess.CalledProcessError:
                    pass
            return json.loads(db.read_text())["images"]

    def test_rebuild_releases_stale_input_tags_and_replaced_base(self):
        keep = [
            "other:inputs-aaaaaaaaaaaaaaaa",
            "dev:inputs-manual",
            "dev:inputs-0123456789abcdef0",
        ]
        images = self.run_prepare(
            {
                "old": ["dev:local", "dev:inputs-aaaaaaaaaaaaaaaa"],
                "older": ["dev:inputs-bbbbbbbbbbbbbbbb"],
                "other": keep,
            }
        )
        self.assertEqual(
            images, {"other": keep, "new": ["dev:local", "dev:inputs-0123456789abcdef"]}
        )

    def test_images_in_use_survive(self):
        images = self.run_prepare(
            {
                "old": ["dev:local", "dev:inputs-aaaaaaaaaaaaaaaa"],
                "older": ["dev:inputs-bbbbbbbbbbbbbbbb"],
            },
            in_use=["old", "older"],
        )
        self.assertEqual(
            images,
            {
                "old": ["dev:inputs-aaaaaaaaaaaaaaaa"],
                "older": ["dev:inputs-bbbbbbbbbbbbbbbb"],
                "new": ["dev:local", "dev:inputs-0123456789abcdef"],
            },
        )

    def test_failed_build_removes_nothing(self):
        before = {
            "old": ["dev:local", "dev:inputs-aaaaaaaaaaaaaaaa"],
            "older": ["dev:inputs-bbbbbbbbbbbbbbbb"],
        }
        self.assertEqual(
            self.run_prepare(json.loads(json.dumps(before)), fail_build=True), before
        )


class OpenShellCliTests(unittest.TestCase):
    def test_incomplete_download_leaves_no_archive_or_executable(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(openshell_cli, "urlopen") as fetch,
            patch.object(openshell_cli, "release", return_value=("triple", "unused")),
        ):
            fetch.return_value.__enter__.return_value.read.side_effect = IncompleteRead(
                b"partial"
            )
            root = Path(directory)
            with self.assertRaisesRegex(ValueError, "download was incomplete"):
                openshell_cli.install(root, root / "openshell")
            self.assertFalse((root / "openshell").exists())
            self.assertFalse(list((root / "cache").iterdir()))

    def test_only_verified_archives_are_installed_and_cached(self):
        binary = b"fixture executable"
        fixture = io.BytesIO()
        with tarfile.open(fileobj=fixture, mode="w:gz") as archive:
            member = tarfile.TarInfo("openshell")
            member.size = len(binary)
            archive.addfile(member, io.BytesIO(binary))
        data = fixture.getvalue()
        with tempfile.TemporaryDirectory() as directory:
            registry = Path(directory)
            destination = registry / "openshell"
            with (
                patch.object(
                    openshell_cli,
                    "release",
                    return_value=("triple", hashlib.sha256(data).hexdigest()),
                ),
                patch.object(
                    openshell_cli,
                    "urlopen",
                    side_effect=[io.BytesIO(b"bad"), io.BytesIO(data)],
                ) as fetch,
            ):
                with self.assertRaisesRegex(ValueError, "checksum verification failed"):
                    openshell_cli.install(registry, destination)
                self.assertFalse(destination.exists())
                openshell_cli.install(registry, destination)
                self.assertEqual(destination.read_bytes(), binary)
                self.assertEqual(destination.stat().st_mode & 0o777, 0o700)
                openshell_cli.install(registry, registry / "second")
                self.assertEqual((registry / "second").read_bytes(), binary)
                self.assertEqual(fetch.call_count, 2)

    def test_release_rejects_unsupported_platforms(self):
        for key, error in (
            (("freebsd14", "amd64"), "freebsd14 amd64"),
            (("darwin", "x86_64"), "Rosetta"),
        ):
            with (
                patch.object(openshell_cli.sys, "platform", key[0]),
                patch.object(openshell_cli.platform, "machine", return_value=key[1]),
                self.assertRaisesRegex(ValueError, error),
            ):
                openshell_cli.release()


if __name__ == "__main__":
    unittest.main()
