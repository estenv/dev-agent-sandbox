"""Host sign-ins in the sandbox: renewal decisions on the host, and the sandbox side's tool setup."""

import base64
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import host_login
import inventory
import services
import state
from sandbox_fixtures import registered_sandbox

LOGIN = {"id": "host-login", "env": {"IDENTITY_ENDPOINT": "http://127.0.0.1:1/token"}}
OVERLAY = {"id": "overlay", "env": {"GH_HOST": "example.ghe.com"}}


def rule(*hosts, binary="/**"):
    return {
        "endpoints": [
            {"host": host, "port": 443, "access": "read-only"} for host in hosts
        ],
        "binaries": [{"path": binary}],
    }


def jwt(**claims):
    def part(value):
        return (
            base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()
        )

    return f"{part({'alg': 'none'})}.{part(claims)}.signature"


def script(directory, name, text):
    path = Path(directory) / name
    path.write_text(f"#!/bin/sh\n{text}\n")
    path.chmod(0o755)
    return path


class GrantTests(unittest.TestCase):
    def grants(self, policies, *options):
        with tempfile.TemporaryDirectory() as directory:
            box = registered_sandbox(
                Path(directory), "dev", creation_plan={"options": list(options)}
            )
            with mock.patch.object(
                state, "get_policy", return_value={"network_policies": policies}
            ):
                grants, self.conflicts = host_login.live_grants(box)
                return grants

    def test_only_the_live_policy_decides_what_a_token_reaches(self):
        narrow = rule(
            "management.azure.com", "login.microsoftonline.com", binary="/usr/bin/az"
        )
        grants = self.grants(
            {"a": narrow, "github": rule("github.com", "api.github.com")}
        )
        self.assertEqual(
            grants,
            {
                "azure": {
                    "endpoints": [narrow["endpoints"][0]],
                    "binaries": ["/usr/bin/az"],
                }
            },
        )
        self.assertEqual(self.grants({}), {})

    def test_enterprise_github_needs_a_module_that_names_it(self):
        policies = {
            "ghe": rule(
                "example.ghe.com", "api.example.ghe.com", "copilot-api.example.ghe.com"
            )
        }
        self.assertEqual(self.grants(policies), {})
        hosts = [
            item["host"]
            for item in self.grants(policies, OVERLAY)["github"]["endpoints"]
        ]
        self.assertEqual(hosts, ["example.ghe.com", "api.example.ghe.com"])
        self.assertEqual(
            self.grants(
                {"public": rule("github.com")},
                {"id": "x", "env": {"GH_HOST": "github.com"}},
            ),
            {},
        )

    def test_legacy_hosts_follow_the_organizations_the_policy_names(self):
        policies = {
            "ado": rule(
                "example.visualstudio.com",
                "example.pkgs.visualstudio.com",
                "marketplace.visualstudio.com",
                "*.pkgs.visualstudio.com",
            )
        }
        self.assertEqual(
            [item["host"] for item in self.grants(policies)["devops"]["endpoints"]],
            ["example.visualstudio.com", "example.pkgs.visualstudio.com"],
        )

    def test_rules_for_different_programs_are_not_merged(self):
        self.assertEqual(
            self.grants(
                {
                    "a": rule("dev.azure.com", binary="/usr/bin/git"),
                    "b": rule("pkgs.dev.azure.com", binary="/usr/bin/dotnet"),
                }
            ),
            {},
        )
        self.assertEqual(list(self.conflicts), ["devops"])
        self.assertIn("rules a, b allow different programs", self.conflicts["devops"])

    def test_placeholder_names_suit_strict_jwt_parsers(self):
        names = [host_login.variable(name) for name in host_login.SERVICES]
        self.assertEqual(len(set(names)), len(names))
        for name in names:
            self.assertEqual(len(f"OPENSHELL-RESOLVE-ENV-s{'0' * 64}_{name}") % 4, 0)
            self.assertRegex(name, r"^[A-Z_]+$")


class SessionTests(unittest.TestCase):
    """A real registration and status file, with the host's CLIs and the gateway replaced."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.box = registered_sandbox(
            self.root, "dev", creation_plan={"options": [LOGIN, OVERLAY]}
        )
        self.now = 1_000_000.0
        self.calls, self.gateway = [], {}
        self.azure = {"tid": "tenant", "oid": "user"}
        self.expires = self.now + 3600
        self.github = {"id": "42", "token": "gho_one"}
        self.guests, self.profiles = [], {}
        self.grants, self.conflicts = {"github": {}, "azure": {}}, {}
        for target, replacement in (
            ("host_cli", self.host_cli),
            ("store", self.store),
            ("live_grants", lambda box: (self.grants, self.conflicts)),
            ("attached", lambda box: list(self.gateway)),
            ("write_profile", self.write_profile),
            ("detach", lambda box, name: self.gateway.pop(name)),
        ):
            self.enterContext(mock.patch.object(host_login, target, replacement))
        self.enterContext(mock.patch.object(host_login.time, "time", lambda: self.now))
        self.observed = self.enterContext(
            mock.patch.object(
                inventory, "observed_status", return_value=("running", "running")
            )
        )
        self.enterContext(
            mock.patch.object(host_login.Session, "set_up_guest", self.set_up_guest)
        )

    def set_up_guest(self):
        # Runs with self as this test: a bound method on the class receives no session.
        self.guests.append(sorted(self.gateway))
        self.session.guest_due = None

    def host_cli(self, root, program, *args):
        self.calls.append(program)
        if program == "az":
            if self.azure is None:
                raise host_login.HostCliError("Please run 'az login'")
            return json.dumps(
                {"accessToken": jwt(**self.azure), "expires_on": self.expires}
            )
        if self.github is None:
            raise host_login.HostCliError("no oauth token")
        return self.github["token" if args[0] == "auth" else "id"] + "\n"

    def store(self, box, name, token, expires):
        self.gateway[name] = token, expires
        return False

    def write_profile(self, box, name, grant):
        self.profiles[name] = grant

    def open(self):
        self.session = host_login.Session(self.box)
        self.session.open()
        self.session.renew()

    def errors(self):
        services = host_login.read_status(self.box)["services"]
        return {
            name: service["error"]
            for name, service in services.items()
            if "error" in service
        }

    def test_renews_shortly_before_expiry_even_if_the_clock_jumped(self):
        self.open()
        self.assertEqual(self.gateway["azure"][1], self.expires)
        self.calls.clear()
        self.now += 3000
        self.session.renew()
        self.assertNotIn("az", self.calls)
        self.now += 8 * 3600  # Asleep, far past the expiry.
        self.expires = self.now + 3600
        self.session.renew()
        self.assertEqual(self.gateway["azure"][1], self.expires)

    def test_restart_keeps_valid_tokens_and_the_accounts(self):
        self.open()
        self.calls.clear()
        self.open()
        self.assertNotIn("az", self.calls)
        self.assertEqual(self.guests[-1], ["azure", "github"])
        self.gateway.pop(
            "azure"
        )  # As after its policy rule was removed and granted again.
        self.open()
        self.assertIn("azure", self.gateway)

    def test_another_host_account_never_reaches_the_sandbox(self):
        self.open()
        before = dict(self.gateway)
        self.github = {"id": "43", "token": "gho_admin"}
        self.azure = {"tid": "tenant", "oid": "admin"}
        self.expires += 7200
        self.now += 3600
        self.session.renew()
        self.assertEqual(self.gateway, before)
        self.assertEqual(set(self.errors()), {"github", "azure"})
        self.open()
        self.assertEqual(self.gateway, before)

    def test_signing_out_on_the_host_takes_the_github_token_away(self):
        self.open()
        self.github = None
        self.now += host_login.GITHUB_INTERVAL
        self.session.renew()
        self.assertEqual(list(self.gateway), ["azure"])
        self.assertEqual(self.guests[-1], ["azure"])
        self.github = {"id": "42", "token": "gho_two"}
        self.now += host_login.RETRY
        self.session.renew()
        self.assertEqual(self.gateway["github"][0], "gho_two")
        self.assertEqual(self.errors(), {})

    def test_one_failing_cli_leaves_the_other_working_and_backs_off(self):
        self.azure = None
        self.open()
        self.assertEqual(list(self.gateway), ["github"])
        self.assertIn("az login", self.errors()["azure"])
        self.assertIn("azure: Please run 'az login'", host_login.report(self.box))
        self.calls.clear()
        for _ in range(3600 // host_login.TICK):
            self.now += host_login.TICK
            self.session.renew()
        self.assertLess(self.calls.count("az"), 12)

    def test_direct_policy_changes_reach_the_tokens(self):
        self.open()
        self.grants = {"azure": {"narrower": True}}
        self.now += host_login.POLICY_INTERVAL
        self.session.renew()
        self.assertEqual(list(self.gateway), ["azure"])
        self.assertEqual(self.profiles["azure"], {"narrower": True})
        self.grants = {"azure": {"narrower": True}, "github": {}}
        self.now += host_login.POLICY_INTERVAL
        self.session.renew()
        self.assertEqual(set(self.gateway), {"azure", "github"})

    def test_conflicting_rules_show_in_the_status_until_resolved(self):
        self.open()
        granted, self.grants = self.grants, {"github": {}}
        self.conflicts = {"azure": "different programs"}
        self.now += host_login.POLICY_INTERVAL
        self.session.renew()
        self.assertEqual(list(self.gateway), ["github"])
        self.assertIn("azure: different programs", host_login.report(self.box))
        with host_login.renewer_lock(self.box):
            self.assertEqual(host_login.summary(self.box, "running"), "incomplete")
        self.grants, self.conflicts = granted, {}
        self.now += host_login.POLICY_INTERVAL
        self.session.renew()
        self.assertEqual((set(self.gateway), self.errors()), ({"azure", "github"}, {}))

    def test_stopped_sandbox_gets_no_token(self):
        self.open()
        self.now += 4000
        self.expires = self.now + 3600
        self.box.save(stopped=True)
        before = dict(self.gateway)
        with self.assertRaises(host_login.Stopped):
            self.session.renew()
        self.assertEqual(self.gateway, before)

    def test_status_file_holds_no_token(self):
        self.open()
        text = (self.box.path / host_login.STATUS).read_text()
        self.assertNotIn("gho_", text)
        self.assertNotIn("signature", text)


class RenewerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.box = registered_sandbox(
            self.root, "dev", creation_plan={"options": [LOGIN]}
        )
        self.enterContext(mock.patch.object(host_login, "TICK", 0.01))
        self.enterContext(mock.patch.object(services, "CHECK_INTERVAL", 0.02))
        self.observed = self.enterContext(
            mock.patch.object(
                inventory, "observed_status", return_value=("running", "running")
            )
        )
        self.enterContext(mock.patch.object(host_login.Session, "open"))
        self.renew = self.enterContext(mock.patch.object(host_login.Session, "renew"))

    def wait(self, condition):
        until = time.monotonic() + 5
        while not condition():
            self.assertLess(time.monotonic(), until)
            time.sleep(0.01)

    def test_external_stop_ends_renewer(self):
        self.observed.side_effect = [("running", "running"), ("running", "stopped")]
        self.check_exit()

    def test_prolonged_outage_ends_renewer(self):
        self.observed.return_value = ("unreachable", "unknown")
        with mock.patch.object(services, "GONE_SECONDS", 0.05):
            self.check_exit()

    def test_unregister_ends_renewer(self):
        self.renew.side_effect = lambda: state.unregister(self.root, self.box)
        self.check_exit()

    def check_exit(self):
        worker = threading.Thread(
            target=host_login.serve, args=(self.box,), daemon=True
        )
        worker.start()
        self.addCleanup(host_login.stop, self.box)
        worker.join(3)
        self.assertTrue(self.renew.called)
        self.assertFalse(worker.is_alive())
        self.assertFalse((self.box.path / host_login.OWNER).exists())

    def test_one_renewer_runs_until_the_sandbox_stops(self):
        worker = threading.Thread(
            target=host_login.serve, args=(self.box,), daemon=True
        )
        worker.start()
        self.wait(lambda: self.renew.called)
        self.assertEqual(host_login.summary(self.box, "running"), "ready")
        host_login.serve(self.box)  # A second one leaves at once.
        with mock.patch.object(subprocess, "Popen") as spawn:
            host_login.resume(self.box)
            spawn.assert_not_called()
            host_login.stop(self.box)
            worker.join(5)
            self.assertFalse(worker.is_alive())
            self.assertEqual(host_login.summary(self.box, "running"), "inactive")
            host_login.resume(self.box)
            spawn.assert_called_once()

    def test_keeps_trying_while_the_gateway_starts(self):
        self.observed.return_value = ("unreachable", "running")
        self.renew.side_effect = [ValueError("not ready"), None, None]
        with (
            mock.patch.object(host_login, "RETRY", 0.01),
            mock.patch.object(services, "GONE_SECONDS", 0),
        ):
            worker = threading.Thread(
                target=host_login.serve, args=(self.box,), daemon=True
            )
            worker.start()
            self.wait(lambda: self.renew.call_count >= 3)
            host_login.stop(self.box)
            worker.join(5)

    def test_unexpected_errors_do_not_end_it(self):
        self.renew.side_effect = [TypeError("bug"), None, None]
        with mock.patch.object(host_login, "RETRY", 0.01):
            worker = threading.Thread(
                target=host_login.serve, args=(self.box,), daemon=True
            )
            worker.start()
            self.wait(lambda: self.renew.call_count >= 3)
            host_login.stop(self.box)
            worker.join(5)

    def test_forged_setup_replies_are_contained(self):
        session = host_login.Session(self.box)

        def set_up(stdout, stderr="", returncode=0):
            result = subprocess.CompletedProcess([], returncode, stdout, stderr)
            with mock.patch.object(state.Sandbox, "cli", return_value=result):
                session.set_up_guest()
            return host_login.report(self.box)

        for reply in (
            "",
            "[]",
            "[" * 200_000,
            '{"notes": "x", "retry": false}',
            '{"notes": [1], "retry": false}',
            '{"notes": [], "retry": 1}',
            json.dumps({"notes": ["x"] * 11, "retry": False}),
        ):
            self.assertIn("invalid reply", set_up(reply)[0])
            self.assertIsNotNone(session.guest_due)
        self.assertEqual(
            set_up(json.dumps({"notes": ["a\x1b]0;b\x07\nc"], "retry": False})),
            ["a]0;b c"],
        )
        self.assertIsNone(session.guest_due)
        self.assertNotIn("\x1b", set_up("", "\x1b[2Jfailed", 1)[0])

    def test_sandbox_without_the_module_is_untouched(self):
        for plan in (None, {"options": [{"id": "azure-cli"}]}):
            box = registered_sandbox(
                self.root, f"old-{plan is None}".lower(), slot=2, creation_plan=plan
            )
            with (
                mock.patch.object(state.Sandbox, "cli") as cli,
                mock.patch.object(subprocess, "Popen") as spawn,
            ):
                host_login.connect(box)
                host_login.policy_changed(box)
                host_login.stop(box)
                host_login.resume(box)
                cli.assert_not_called()
                spawn.assert_not_called()
            self.assertIsNone(host_login.summary(box, "running"))


class WindowsCliTests(unittest.TestCase):
    def test_runs_the_recorded_programs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "log"
            for name in ("gh.exe", "cmd.exe"):
                script(
                    root,
                    name,
                    f'printf "%s\\n" "$(basename "$0") $PWD $*" >> "{log}"; echo ok',
                )
            tools = root / "Azure CLI"
            tools.mkdir()
            script(tools, "az.cmd", "exit 9")
            script(root, "wslpath", 'printf "%s\\n" "$2"')
            with mock.patch.dict(
                os.environ,
                DEV_SB_WINDOWS="1",
                PATH=f"{root}{os.pathsep}{os.environ['PATH']}",
            ):
                with self.assertRaisesRegex(
                    ValueError, "Azure CLI is not installed on Windows"
                ):
                    host_login.host_cli(root, "az", "account")
                host_login.record_windows_clis(
                    root / "state",
                    {
                        "cmd": str(root / "cmd.exe"),
                        "az": str(tools / "az.cmd"),
                        "gh": str(root / "gh.exe"),
                    },
                )
                self.assertEqual(
                    host_login.host_cli(root / "state", "gh", "auth", "token"), "ok\n"
                )
                host_login.host_cli(root / "state", "az", "account", "show")
            self.assertEqual(
                log.read_text().splitlines(),
                [
                    f"gh.exe {os.getcwd()} auth token",
                    f"cmd.exe {tools} /d /c .\\az.cmd account show",
                ],
            )


class GuestTests(unittest.TestCase):
    def setUp(self):
        path = host_login.GUEST
        spec = importlib.util.spec_from_file_location("host_login_guest", path)
        assert spec is not None and spec.loader is not None
        self.guest: Any = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.guest)
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.guest.ROOT = self.home / "runtime"
        self.guest.ROOT.mkdir()
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        self.bin = bin_dir
        self.enterContext(
            mock.patch.dict(
                os.environ,
                {
                    "HOME": str(self.home),
                    "PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "IDENTITY_HEADER": "expected",
                },
            )
        )
        for name in ("XDG_CONFIG_HOME", "AZURE_CONFIG_DIR", "GIT_CONFIG_GLOBAL"):
            os.environ.pop(name, None)
        self.settings: dict[str, Any] = {
            "claims": {"tid": "tenant", "oid": "user"},
            "github": "example.ghe.com",
            "services": {
                name: {
                    "placeholder": f"openshell:resolve:env:s0_{host_login.variable(name)}",
                    "resources": list(host_login.SERVICES[name].get("resources", ())),
                }
                for name in ("github", "azure", "devops")
            },
        }
        self.guest.publish("config.json", json.dumps(self.settings))

    def test_identity_endpoint_hands_out_placeholders(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), self.guest.Identity)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def ask(resource, header="expected"):
            url = f"http://127.0.0.1:{server.server_port}/token?api-version=2019-08-01&resource={resource}"
            with urlopen(
                Request(url, headers={"X-IDENTITY-HEADER": header}), timeout=5
            ) as response:
                return json.load(response)

        for resource in (
            "https://management.azure.com",
            "https://management.core.windows.net/",
        ):
            reply = ask(resource)
            _, payload, signature = reply["access_token"].split(".")
            claims = json.loads(
                base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
            )
            self.assertEqual((claims["tid"], claims["oid"]), ("tenant", "user"))
            self.assertGreater(int(reply["expires_on"]), time.time())
            self.assertEqual(signature, "OPENSHELL-RESOLVE-ENV-s0_HOST_LOGIN_AZURE")
        for arguments, status in (
            (("https://vault.azure.net",), 400),
            (("https://management.azure.com", "wrong"), 401),
        ):
            with self.assertRaises(HTTPError) as caught:
                ask(*arguments)
            self.assertEqual(caught.exception.code, status)
            caught.exception.close()

    def credential(self, host):
        return subprocess.run(
            ["git", "credential", "fill"],
            check=False,
            input=f"protocol=https\nhost={host}\n\n",
            text=True,
            capture_output=True,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )

    def test_git_uses_the_placeholder_and_keeps_the_users_settings(self):
        agent = self.guest.ROOT / "agent.py"
        agent.write_text(
            host_login.GUEST.read_text().replace(
                "/tmp/openshell-dev-sb-host-login", str(self.guest.ROOT)
            )
        )
        subprocess.run(["git", "config", "--global", "user.name", "Dev"], check=True)
        # Like Git Credential Manager in an image: it must not be asked first.
        subprocess.run(
            [
                "git",
                "config",
                "--global",
                "credential.https://dev.azure.com.helper",
                "!echo password=other; echo username=other; true",
            ],
            check=True,
        )
        self.settings["orgs"] = ["example"]
        self.guest.publish("config.json", json.dumps(self.settings))
        for _ in range(2):
            self.guest.set_up_git(self.settings)
        self.assertIn(
            "OPENSHELL-RESOLVE-ENV", self.credential("example.visualstudio.com").stdout
        )
        self.assertNotIn("OPENSHELL", self.credential("other.visualstudio.com").stdout)
        self.assertIn(
            "OPENSHELL-RESOLVE-ENV-s0_HOST_LOGIN_DEVOPS",
            self.credential("dev.azure.com").stdout,
        )
        self.assertNotIn("OPENSHELL", self.credential("elsewhere.example").stdout)
        text = (self.home / ".gitconfig").read_text()
        self.assertEqual(text.count("gitconfig"), 1)
        self.assertIn("name = Dev", text)
        # A sandbox that gets this workspace without the module falls back to the user's own helper.
        (self.guest.ROOT / "gitconfig").unlink()
        self.assertIn("password=other", self.credential("dev.azure.com").stdout)

    def test_only_a_missing_or_stale_cli_sign_in_is_replaced(self):
        log = self.home / "log"
        script(
            self.bin,
            "gh",
            f'case "$2" in token) cat "{self.home}/gh-token" 2>/dev/null || exit 1;; '
            f'login) cat > "{self.home}/gh-token"; echo gh >> "{log}";; esac',
        )
        script(self.bin, "az", f'echo az >> "{log}"')
        saved, azure = self.home / "gh-token", self.home / ".azure/azureProfile.json"
        azure.parent.mkdir()
        placeholder = self.settings["services"]["github"]["placeholder"]

        def run():
            log.write_text("")
            notes = [
                self.guest.set_up_gh(self.settings),
                self.guest.set_up_az(self.settings),
            ]
            return log.read_text().split(), [note for note, _ in notes if note]

        self.assertEqual(run(), (["gh", "az"], []))
        self.assertEqual(saved.read_text(), placeholder)
        account = {"user": {"name": "systemAssignedIdentity"}, "tenantId": "tenant"}
        azure.write_text(
            "\ufeff" + json.dumps({"subscriptions": [account]}), encoding="utf-8"
        )
        self.assertEqual(run(), ([], []))
        # A workspace from another sandbox.
        saved.write_text("openshell:resolve:env:s1_HOST_LOGIN_GITHUB___")
        azure.write_text(
            json.dumps({"subscriptions": [{**account, "tenantId": "other"}]})
        )
        self.assertEqual(run(), (["gh", "az"], []))
        saved.write_text("gho_mine")
        azure.write_text(
            json.dumps(
                {
                    "subscriptions": [
                        {"user": {"name": "me@example.com"}, "tenantId": "tenant"}
                    ]
                }
            )
        )
        called, notes = run()
        self.assertEqual((called, len(notes)), ([], 2))
        self.assertEqual(saved.read_text(), "gho_mine")

    def test_setup_tries_again_while_a_placeholder_has_not_arrived(self):
        services = {
            name: {"variable": host_login.variable(name), "resources": ["audience"]}
            for name in ("azure", "devops")
        }
        with (
            mock.patch.dict(
                os.environ,
                {host_login.variable("devops"): "openshell:resolve:env:s0_X"},
            ),
            mock.patch.object(self.guest, "start_endpoint"),
            redirect_stdout(io.StringIO()) as output,
        ):
            self.guest.setup(
                json.dumps({"claims": {}, "github": None, "services": services}), ""
            )
        self.assertEqual(json.loads(output.getvalue()), {"notes": [], "retry": True})
        self.assertEqual(list(self.guest.config()["services"]), ["devops"])
        token = subprocess.run(
            [
                "sh",
                "-euc",
                f'. "{self.guest.ROOT}/dotnet.sh"; echo "$ARTIFACTS_CREDENTIALPROVIDER_ACCESSTOKEN"',
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertTrue(token.strip().endswith("OPENSHELL-RESOLVE-ENV-s0_X"))


if __name__ == "__main__":
    unittest.main()
