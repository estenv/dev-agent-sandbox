import hashlib
import io
import os
import platform
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "images/dev/install-release.bash"
IMAGE_HELPER = "/usr/local/libexec/openshell-dev-sb/install-release.bash"
ORCA_INSTALLER = ROOT / "scripts/creation_options/orca/install"

ARCH_MAP = {"x86_64": ("x64", "arm64"), "aarch64": ("arm64", "x64")}
ORCA_RELEASES = "https://github.com/stablyai/orca/releases/"
ORCA_SUMS = "orca-server-sha256sums.txt"

# Serves FAKE_RELEASES/vX.Y.Z/FILE for .../releases/download/vX.Y.Z/FILE and answers the
# .../releases/latest/download/FILE redirect with FAKE_RELEASES/latest; logs each URL.
FAKE_CURL = r"""#!/bin/sh
out=/dev/stdout write= url=
while [ $# -gt 0 ]; do
    case $1 in
        -o) out=$2; shift ;;
        -w) write=$2; shift ;;
        --retry|--connect-timeout|--proto|--proto-redir) shift ;;
        -*) ;;
        *) url=$1 ;;
    esac
    shift
done
echo "$url" >> "$FAKE_RELEASES/log"
path=${url#https://github.com/stablyai/orca/releases/}
case $path in
    latest/download/*)
        test "$write" = '%{redirect_url}'
        printf 'https://github.com/stablyai/orca/releases/download/v%s/%s' "$(cat "$FAKE_RELEASES/latest")" "${path#latest/download/}" ;;
    download/*)
        file=$FAKE_RELEASES/${path#download/}
        test -f "$file" || { echo "curl: (22) 404 $url" >&2; exit 22; }
        cat "$file" > "$out" ;;
    *) exit 22 ;;
esac
"""


def make_archive(path, top, files):
    with tarfile.open(path, "w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(f"{top}/{name}")
            info.size = len(data)
            info.mode = 0o755
            archive.addfile(info, io.BytesIO(data))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def orca_pin_for_arch(machine):
    text = ORCA_INSTALLER.read_text(encoding="utf-8")
    version_match = re.search(r"^pinned_version=(\S+)$", text, re.MULTILINE)
    block_match = re.search(
        rf"^\s*{re.escape(machine)}\)\s*(.*?);;", text, re.MULTILINE | re.DOTALL
    )
    assert version_match is not None and block_match is not None
    sha_match = re.search(r"pinned_sha256=[0-9a-f]{64}", block_match.group(1))
    assert sha_match is not None
    return version_match.group(1), sha_match.group(0)


def bump_patch(version, delta):
    major, minor, patch = (int(part) for part in version.split("-")[0].split("."))
    return f"{major}.{minor}.{patch + delta}"


def orca_archive(path, version, arch_tag):
    return make_archive(
        path,
        f"orca-server-{version}-linux-{arch_tag}",
        {
            "VERSION": f"orca {version}\norcad 0.1.0\n".encode(),
            "bin/orca-ide": f"#!/bin/sh\necho {version}\n".encode(),
        },
    )


def t3_archive(path, version, arch_tag):
    return make_archive(
        path,
        f"t3-{version}-linux-{arch_tag}",
        {
            "client/index.html": b"<html></html>\n",
            "t3": f"#!/bin/sh\necho t3 v{version}\n".encode(),
        },
    )


def stage_installer(module, home, assets, replace=()):
    """Copy a module installer, pointing its image paths at the repository helper and a test asset dir."""
    text = (ROOT / f"scripts/creation_options/{module}/install").read_text(
        encoding="utf-8"
    )
    text = text.replace(IMAGE_HELPER, str(HELPER)).replace(
        f"/usr/local/lib/openshell-dev-sb/{module}", str(assets)
    )
    for old, new in replace:
        assert old in text, old
        text = text.replace(old, new)
    path = home / f"{module}-install"
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


@unittest.skipUnless(
    sys.platform.startswith("linux") and platform.machine() in ARCH_MAP,
    "runs in-image Linux x86_64/aarch64 scripts",
)
class ReleaseInstallTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.home = Path(directory) / "home"
        self.assets = Path(directory) / "assets"
        self.releases = Path(directory) / "releases"
        self.bin = Path(directory) / "bin"
        for path in (self.home, self.assets, self.releases, self.bin):
            path.mkdir()
        (self.bin / "curl").write_text(FAKE_CURL, encoding="utf-8")
        (self.bin / "curl").chmod(0o755)
        self.arch_tag, self.other_arch_tag = ARCH_MAP[platform.machine()]
        self.orca_asset = f"orca-server-linux-{self.arch_tag}.tar.gz"
        self.other_orca_asset = f"orca-server-linux-{self.other_arch_tag}.tar.gz"
        self.replace = ()

    def env(self):
        return {
            **os.environ,
            "HOME": str(self.home),
            "FAKE_RELEASES": str(self.releases),
            "PATH": f"{self.bin}:{os.environ['PATH']}",
        }

    def run_install(self, module, *args):
        script = stage_installer(module, self.home, self.assets, self.replace)
        return subprocess.run(
            [str(script), *args],
            check=False,
            env=self.env(),
            capture_output=True,
            text=True,
        )

    def run_orca_updater(self, *args):
        return subprocess.run(
            [str(self.home / ".local/bin/orca-server-update"), *args],
            check=False,
            env=self.env(),
            capture_output=True,
            text=True,
        )

    def assert_clean_home(self):
        self.assertEqual(list(self.home.glob(".install-release.*")), [])
        self.assertEqual(list(self.home.glob(".orca-download.*")), [])

    def publish_orca(self, version, archive_version=None, digest=None):
        """Publish a fake Orca release with its sums file; return the archive digest."""
        release = self.releases / f"v{version}"
        release.mkdir()
        actual = orca_archive(
            release / self.orca_asset, archive_version or version, self.arch_tag
        )
        (release / ORCA_SUMS).write_text(
            f"{digest or actual}  {self.orca_asset}\n0000  {self.other_orca_asset}\n",
            encoding="utf-8",
        )
        return actual

    def orca_downloads(self):
        log = self.releases / "log"
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    def orca_target(self):
        return (self.home / ".local/bin/orca-ide").resolve()

    def test_orca_default_install_uses_pinned_checksum_and_keeps_updates(self):
        pinned, pin_line = orca_pin_for_arch(platform.machine())
        newer = bump_patch(pinned, 3)
        digest = self.publish_orca(pinned)

        self.replace = [(pin_line, "pinned_sha256=" + "0" * 64)]
        result = self.run_install("orca")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Checksum mismatch", result.stderr)
        self.assertFalse((self.home / ".local/bin/orca-ide").exists())
        updater = self.home / ".local/bin/orca-server-update"
        self.assertTrue(updater.is_file())
        self.assertEqual(updater.stat().st_mode & 0o777, 0o755)

        self.replace = [(pin_line, "pinned_sha256=" + digest)]
        result = self.run_install("orca")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, f"{pinned}\n")
        self.assertEqual(
            self.orca_target(),
            (self.home / f".local/lib/orca-server/{pinned}/bin/orca-ide").resolve(),
        )
        # The pinned install never reads the sums file.
        self.assertEqual(
            set(self.orca_downloads()),
            {ORCA_RELEASES + f"download/v{pinned}/{self.orca_asset}"},
        )

        # Update to the latest release via the installed updater, checked against its sums file.
        self.publish_orca(newer)
        (self.releases / "latest").write_text(newer, encoding="utf-8")
        result = self.run_orca_updater("latest")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, f"{newer}\n")
        self.assertEqual(self.orca_target().parent.parent.name, newer)

        # A retry or restore keeps the update without downloading.
        downloads = len(self.orca_downloads())
        self.assertEqual(self.run_install("orca").returncode, 0)
        self.assertEqual(self.orca_target().parent.parent.name, newer)
        self.assertEqual(len(self.orca_downloads()), downloads)

        # Switching to an already-installed version via the 1-arg form skips downloading.
        for _ in range(2):
            result = self.run_orca_updater(f"v{pinned}")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.orca_target().parent.parent.name, pinned)
        self.assertEqual(len(self.orca_downloads()), downloads)
        self.assert_clean_home()

    def test_orca_rejects_broken_cached_releases_before_switching_launcher(self):
        self.publish_orca("1.0.0")
        result = self.run_install("orca", "1.0.0")
        self.assertEqual(result.returncode, 0, result.stderr)
        launcher = self.home / ".local/bin/orca-ide"
        previous = launcher.readlink()
        downloads = self.orca_downloads()
        for version, metadata, status in (
            ("1.0.1", None, 0),
            ("1.0.2", "orca 1.0.0", 0),
            ("1.0.3", "orca 1.0.3", 1),
        ):
            with self.subTest(version=version):
                cached = self.home / ".local/lib/orca-server" / version
                binary = cached / "bin/orca-ide"
                binary.parent.mkdir(parents=True)
                binary.write_text(f"#!/bin/sh\nexit {status}\n", encoding="utf-8")
                binary.chmod(0o755)
                if metadata:
                    (cached / "VERSION").write_text(metadata + "\n", encoding="utf-8")
                result = self.run_orca_updater(version)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(launcher.readlink(), previous)
                self.assertEqual(self.orca_downloads(), downloads)

    def test_orca_update_refuses_bad_releases_invalid_versions_and_foreign_launchers(
        self,
    ):
        pinned, _ = orca_pin_for_arch(platform.machine())
        v_bad_sum = bump_patch(pinned, 1)
        v_bad_ver = bump_patch(pinned, 2)
        v_good = bump_patch(pinned, 3)
        v_missing_arch = bump_patch(pinned, 4)
        v_missing_release = bump_patch(pinned, 5)

        self.publish_orca(v_bad_sum, digest="0" * 64)
        result = self.run_install("orca", v_bad_sum)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Checksum mismatch", result.stderr)

        self.publish_orca(v_bad_ver, archive_version=v_bad_sum)
        self.assertNotEqual(self.run_orca_updater(v_bad_ver).returncode, 0)
        self.assertFalse((self.home / f".local/lib/orca-server/{v_bad_ver}").exists())

        (self.releases / f"v{v_missing_arch}").mkdir()
        (self.releases / f"v{v_missing_arch}" / ORCA_SUMS).write_text(
            f"0000  {self.other_orca_asset}\n", encoding="utf-8"
        )
        self.assertIn(
            f"No {self.orca_asset} checksum",
            self.run_orca_updater(v_missing_arch).stderr,
        )
        self.assertNotEqual(self.run_orca_updater(v_missing_release).returncode, 0)

        # Semver validation rejects invalid versions before contacting curl.
        downloads_before = len(self.orca_downloads())
        for invalid in ("1.4", "../1.4.302", "1.4.302/x", "not-a-version"):
            with self.subTest(version=invalid):
                result = self.run_orca_updater(invalid)
                self.assertEqual(result.returncode, 2)
                self.assertIn("Invalid Orca version", result.stderr)
        self.assertEqual(len(self.orca_downloads()), downloads_before)

        self.assertEqual(self.run_orca_updater(v_bad_sum, "x").returncode, 2)
        self.assertFalse((self.home / ".local/bin/orca-ide").exists())

        self.publish_orca(v_good)
        launcher = self.home / ".local/bin/orca-ide"
        launcher.parent.mkdir(parents=True, exist_ok=True)
        for foreign in (
            "/usr/bin/true",
            str(self.home / ".local/lib/orca-server/bin/orca-ide"),
        ):
            launcher.unlink(missing_ok=True)
            launcher.symlink_to(foreign)
            result = self.run_orca_updater(v_good)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Another installation", result.stderr)
        launcher.unlink()
        launcher.write_text("#!/bin/sh\n", encoding="utf-8")
        self.assertIn("Another installation", self.run_orca_updater(v_good).stderr)
        self.assert_clean_home()

    def test_t3_install_accepts_upstream_update_script_and_rejects_changed_release(
        self,
    ):
        t3_archive(self.assets / "t3-0.1.14.tar.gz", "0.1.14", self.arch_tag)
        result = self.run_install("t3")
        self.assertEqual(result.returncode, 0, result.stderr)
        versions = self.home / ".t3/runtime/versions"
        launcher = self.home / ".local/bin/t3"
        self.assertEqual(launcher.resolve(), (versions / "0.1.14/t3").resolve())
        self.assertEqual(
            (versions / "0.1.14/.install-complete").read_text(encoding="utf-8"),
            "0.1.14\n",
        )

        # Upstream `t3 update` installs a release and replaces the symlink with an exec script.
        updated = versions / "0.1.15"
        updated.mkdir()
        (updated / "t3").write_text("#!/bin/sh\necho t3 v0.1.15\n", encoding="utf-8")
        (updated / "t3").chmod(0o755)
        launcher.unlink()
        launcher.write_text(
            f"#!/bin/sh\nexec '{updated / 't3'}' \"$@\"\n", encoding="utf-8"
        )
        result = self.run_install("t3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(launcher.is_symlink())

        # A modified pinned release is refused, not reused.
        launcher.unlink()
        (versions / "0.1.14/client/index.html").write_text(
            "changed\n", encoding="utf-8"
        )
        result = self.run_install("t3")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("differs", result.stderr)
        self.assertFalse(launcher.exists())

        launcher.write_text(
            "#!/bin/sh\nexec '/usr/bin/true' \"$@\"\n", encoding="utf-8"
        )
        self.assertIn("Another installation", self.run_install("t3").stderr)
        self.assert_clean_home()

    def test_install_release_preserves_caller_exit_trap_and_pinned_skips_unpack(self):
        archive = self.assets / "demo-1.0.0.tar.gz"
        make_archive(archive, "demo-1.0.0", {"bin/demo": b"#!/bin/sh\necho 1.0.0\n"})
        root = self.home / ".local/lib/demo"
        launcher = self.home / ".local/bin/demo"
        marker = self.home / "caller-trap-ran"

        # Caller's EXIT trap must survive calling install_release directly (without a subshell).
        script = f"""set -euo pipefail
trap 'echo trapped > "{marker}"' EXIT
. "{HELPER}"
install_release --pinned "{root}" "{launcher}" bin/demo 1.0.0 "{archive}"
"""
        result = subprocess.run(
            ["bash", "-c", script],
            check=False,
            env=self.env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(marker.read_text(encoding="utf-8"), "trapped\n")
        self.assertEqual(launcher.resolve(), (root / "1.0.0/bin/demo").resolve())

        # Point launcher at a newer user-installed version and remove the old pinned directory;
        # --pinned must return early without unpacking or recreating the pinned directory.
        newer = root / "1.1.0/bin"
        newer.mkdir(parents=True)
        (newer / "demo").write_text("#!/bin/sh\necho 1.1.0\n", encoding="utf-8")
        (newer / "demo").chmod(0o755)
        launcher.unlink()
        launcher.symlink_to(newer / "demo")
        (root / "1.0.0/bin/demo").unlink()
        (root / "1.0.0/bin").rmdir()
        (root / "1.0.0").rmdir()
        archive.write_bytes(b"corrupt archive")

        script = f"""set -euo pipefail
. "{HELPER}"
install_release --pinned "{root}" "{launcher}" bin/demo 1.0.0 "{archive}"
"""
        result = subprocess.run(
            ["bash", "-c", script],
            check=False,
            env=self.env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(launcher.resolve(), (newer / "demo").resolve())
        self.assertFalse((root / "1.0.0").exists())
        self.assert_clean_home()


if __name__ == "__main__":
    unittest.main()
