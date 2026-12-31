import fcntl
import io
import runpy
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import forwarding
import inventory
import keyring
import sandbox as sb
import state
from sandbox_fixtures import registered_sandbox, sandbox_id


class KeyringTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.box = state.Sandbox(self.root, sandbox_id("alpha"), "alpha")
        self.box.path.mkdir(parents=True)
        self.box.record = {"creation_plan": {"custom_image": None}}

    def test_read_key_validates_permissions_symlinks_and_format(self):
        key_path = self.box.path / keyring.KEYRING_KEY
        keyring.write_key(key_path)
        identity, secret = keyring.read_key(key_path)
        self.assertEqual((len(identity), len(secret)), (32, 64))

        # Wrong permissions are rejected.
        key_path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "permissions"):
            keyring.read_key(key_path)
        key_path.chmod(0o600)

        # Symlinks are rejected.
        link = self.box.path / "link-key"
        link.symlink_to(key_path)
        with self.assertRaises(OSError):
            keyring.read_key(link)

        # Malformed contents are rejected.
        for bad in (
            b"",
            b"short\n",
            f"{'z' * 32}\n{'a' * 64}\n".encode(),
            f"{'a' * 32}\n{'b' * 64}\nextra".encode(),
            f"{'a' * 32}\n{'b' * 63}\n".encode(),
        ):
            with self.subTest(bad=bad):
                bad_path = self.box.path / "bad-key"
                bad_path.write_bytes(bad)
                bad_path.chmod(0o600)
                with self.assertRaisesRegex(ValueError, "Invalid unlock key"):
                    keyring.read_key(bad_path)

    def archive(self, name, data, *, kind=tarfile.REGTYPE, prefix="./"):
        path = self.root / f"{len(list(self.root.glob('*.tar.gz')))}.tar.gz"
        with tarfile.open(path, "w:gz") as tar:
            member = tarfile.TarInfo(prefix + name)
            member.type, member.size = kind, len(data) if kind == tarfile.REGTYPE else 0
            tar.addfile(member, io.BytesIO(data) if kind == tarfile.REGTYPE else None)
        return path

    def test_restore_reuses_matching_retained_key_only(self):
        keyring.write_key(self.box.path / keyring.KEYRING_KEY)
        identity, secret = keyring.read_key(self.box.path / keyring.KEYRING_KEY)
        new = self.root / "sandboxes" / sandbox_id("copy")
        new.mkdir()
        good = self.archive(keyring.IDENTITY_MEMBER, f"{identity}\n".encode())
        expected = f"{identity}\n{secret}\n"
        self.assertEqual(keyring.archive_identity(good), identity)
        self.assertEqual(
            keyring.find_key(self.root, keyring.archive_identity(good), new), expected
        )
        bare = self.archive(keyring.IDENTITY_MEMBER, identity.encode(), prefix="")
        self.assertEqual(
            keyring.find_key(self.root, keyring.archive_identity(bare), new), expected
        )
        # The new sandbox's own directory is never a source.
        self.assertIsNone(keyring.find_key(self.root, identity, self.box.path))

        # Missing, malformed or non-regular markers and unreadable archives give no match.
        garbage = self.root / "garbage.tar.gz"
        garbage.write_bytes(b"not an archive")
        for archive in (
            self.archive("other", b"x"),
            self.archive(keyring.IDENTITY_MEMBER, b"A" * 32 + b"\n"),
            self.archive(keyring.IDENTITY_MEMBER, f"{identity}\n\n".encode()),
            self.archive(keyring.IDENTITY_MEMBER, b"", kind=tarfile.SYMTYPE),
            garbage,
            self.root / "missing.tar.gz",
        ):
            with self.subTest(archive=archive):
                self.assertIsNone(keyring.archive_identity(archive))
        self.assertIsNone(keyring.find_key(self.root, None, new))
        self.assertIsNone(keyring.find_key(self.root, "0" * 32, new))

        # Keys with unsafe permissions are ignored.
        (self.box.path / keyring.KEYRING_KEY).chmod(0o644)
        self.assertIsNone(keyring.find_key(self.root, identity, new))

    def test_local_status_states_without_ssh(self):
        self.box.record = {"creation_plan": {"custom_image": "custom:latest"}}
        self.assertFalse(keyring.enabled(self.box))
        self.assertEqual(keyring.local_status(self.box, "running"), "disabled")

        self.box.record = {"creation_plan": {"custom_image": None}}
        self.assertTrue(keyring.enabled(self.box))
        self.assertEqual(keyring.local_status(self.box, "running"), "not-initialized")

        key_path = self.box.path / keyring.KEYRING_KEY
        keyring.write_key(key_path)
        self.assertEqual(keyring.local_status(self.box, "running"), "enabled")
        self.assertEqual(keyring.local_status(self.box, "stopped"), "stopped")

        reset_path = self.box.path / keyring.KEYRING_RESET
        keyring.write_key(reset_path)
        self.assertEqual(keyring.local_status(self.box, "stopped"), "reset-pending")
        reset_path.unlink()

        key_path.chmod(0o644)
        self.assertEqual(keyring.local_status(self.box, "running"), "locked")

        self.box.record["removal_phase"] = "retained"
        self.assertEqual(keyring.local_status(self.box, "stopped"), "retained")

    def test_reset_requires_confirm_and_stages_key(self):
        with self.assertRaisesRegex(ValueError, "--confirm"):
            keyring.reset(self.box, confirm=False)
        reset_path = self.box.path / keyring.KEYRING_RESET
        self.assertFalse(reset_path.exists())

        keyring.reset(self.box, confirm=True)
        first = keyring.read_key(reset_path)
        # Re-running reset keeps a valid staged key; a damaged staged key is replaced.
        keyring.reset(self.box, confirm=True)
        self.assertEqual(keyring.read_key(reset_path), first)

        reset_path.chmod(0o600)
        reset_path.write_text("damaged", encoding="ascii")
        keyring.reset(self.box, confirm=True)
        self.assertNotEqual(keyring.read_key(reset_path), first)

        self.box.record = {"creation_plan": {"custom_image": "custom:latest"}}
        with self.assertRaisesRegex(ValueError, "GNOME Keyring"):
            keyring.reset(self.box, confirm=True)
        self.box.record = {
            "creation_plan": {"custom_image": None},
            "removal_phase": "retained",
        }
        with self.assertRaisesRegex(ValueError, "GNOME Keyring"):
            keyring.reset(self.box, confirm=True)

    def test_running_service_requires_matching_identity_for_reset(self):
        service = Path(__file__).resolve().parents[2] / "images/dev/keyring-service"
        start = runpy.run_path(str(service))["start"]
        runtime = self.root / "runtime"
        runtime.mkdir(mode=0o700)
        marker = self.root / "identity"
        new = "b" * 32
        with mock.patch.dict(
            start.__globals__,
            RUNTIME=runtime,
            STORE=self.root,
            status=lambda: "ready",
            bus_id=lambda: None,
        ):
            with (runtime / "lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                marker.write_text("a" * 32 + "\n")
                self.assertEqual(start(new, reset=True), "unavailable")
                self.assertEqual(start(new, reset=False), "ready")
                marker.write_text(new + "\n")
                self.assertEqual(start(new, reset=True), "ready")
            # A surviving bus can outlive the supervisor lock.
            marker.unlink()
            start.__globals__["bus_id"] = lambda: "live"
            self.assertEqual(start(new, reset=True), "unavailable")

    def test_start_promotes_staged_reset_only_when_ready(self):
        key_path = self.box.path / keyring.KEYRING_KEY
        reset_path = self.box.path / keyring.KEYRING_RESET
        keyring.write_key(key_path)
        original = keyring.read_key(key_path)
        keyring.reset(self.box, confirm=True)
        staged = keyring.read_key(reset_path)

        with (
            mock.patch.object(keyring, "_ssh", return_value="unavailable") as ssh,
            mock.patch("sys.stderr", new_callable=io.StringIO),
        ):
            self.assertEqual(keyring.start(self.box, {}), "unavailable")
        self.assertEqual(ssh.call_args.args[2:], ("start", staged[0], "1"))
        self.assertEqual(ssh.call_args.kwargs["secret"], staged[1])
        self.assertEqual(keyring.read_key(reset_path), staged)
        self.assertEqual(keyring.read_key(key_path), original)

        with (
            mock.patch.object(keyring, "_ssh", return_value="ready"),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            self.assertEqual(keyring.start(self.box, {}), "ready")
        self.assertFalse(reset_path.exists())
        self.assertEqual(keyring.read_key(key_path), staged)

        # Missing key reports locked without calling SSH.
        key_path.unlink()
        with (
            mock.patch.object(
                keyring, "_ssh", side_effect=AssertionError("must not call SSH")
            ),
            mock.patch("sys.stderr", new_callable=io.StringIO),
        ):
            self.assertEqual(keyring.start(self.box, {}), "locked")

    def test_live_status_probes_only_when_running_with_valid_key(self):
        key_path = self.box.path / keyring.KEYRING_KEY
        with mock.patch.object(
            keyring, "_ssh", side_effect=AssertionError("must not call SSH")
        ):
            self.assertEqual(keyring.live_status(self.box, "running"), "locked")
            keyring.write_key(key_path)
            for status in (keyring.local_status, keyring.live_status):
                self.assertEqual(status(self.box, "stopped"), "stopped")
                self.assertEqual(status(self.box, "unknown"), "unavailable")
            keyring.reset(self.box, confirm=True)
            self.assertEqual(keyring.live_status(self.box, "running"), "reset-pending")
            (self.box.path / keyring.KEYRING_RESET).unlink()

        with (
            mock.patch.object(self.box, "metadata", return_value={"phase": "Ready"}),
            mock.patch.object(keyring, "_ssh", return_value="ready") as ssh,
        ):
            self.assertEqual(keyring.live_status(self.box, "running"), "ready")
        self.assertEqual(ssh.call_args.args[2:], ("status",))

    def test_status_command_does_not_invoke_ssh(self):
        box = registered_sandbox(
            self.root, "beta", creation_plan={"custom_image": None}
        )
        keyring.write_key(box.path / keyring.KEYRING_KEY)
        printed = []
        with (
            mock.patch.object(state, "state_root", return_value=self.root),
            mock.patch.object(sb, "require_local_podman"),
            mock.patch.object(
                inventory, "observed_status", return_value=("running", "running")
            ),
            mock.patch.object(forwarding, "load_forwards", return_value=[]),
            mock.patch.object(
                keyring, "_ssh", side_effect=AssertionError("SSH must not be called")
            ),
            mock.patch(
                "builtins.print",
                side_effect=lambda *a, **kw: printed.append(" ".join(map(str, a))),
            ),
        ):
            sb.main(["status", "beta"])
        self.assertEqual(
            printed,
            [
                "beta  gateway=running  workload=running  ssh="
                + state.ssh_alias(box)
                + "  keyring=enabled"
            ],
        )


if __name__ == "__main__":
    unittest.main()
