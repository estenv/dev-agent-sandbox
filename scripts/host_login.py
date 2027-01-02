"""Use the host's Azure CLI and GitHub CLI sign-ins in a sandbox that only ever sees placeholders.

A detached renewer asks the host's CLIs for access tokens and stores them in the sandbox's own
gateway. OpenShell gives the sandbox a placeholder per token and swaps the token in at the proxy,
only for that service's hosts. host_login_guest.py points the sandbox's tools at the placeholders.
"""

import base64
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, suppress
from pathlib import Path

import inventory
import services
import state

MODULE = "host-login"
OWNER = "host-login-active"  # Present while a renewer should run. Removing it stops the renewer.
LOCK = services.LOGIN_LOCK
STATUS = "host-login.json"
WINDOWS_CLIS = (
    "windows-clis.json"  # In the state root, written by the Windows launcher.
)
CLI_NAMES = {"az": "Azure CLI", "gh": "GitHub CLI"}
GUEST = Path(__file__).with_name("host_login_guest.py")

# Entra services have a scope and the resource names that clients ask for. {github} is the GH_HOST
# that the sandbox's modules set, and {org} each organization whose legacy package host the policy names.
# A service is connected only if the sandbox may reach its hosts.
SERVICES = {
    "github": {"hosts": ("{github}", "api.{github}")},
    "azure": {
        "hosts": ("management.azure.com",),
        "scope": "https://management.azure.com/.default",
        "resources": (
            "https://management.azure.com",
            "https://management.core.windows.net",
        ),
    },
    "devops": {
        "hosts": (
            "dev.azure.com",
            "pkgs.dev.azure.com",
            "vssps.dev.azure.com",
            "{org}.visualstudio.com",
            "{org}.pkgs.visualstudio.com",
            "{org}.vssps.visualstudio.com",
        ),
        "scope": "499b84ac-1321-427f-aa17-267ca6975798/.default",
        "resources": (
            "499b84ac-1321-427f-aa17-267ca6975798",
            "https://app.vssps.visualstudio.com",
        ),
    },
    "devops-mcp": {
        "hosts": ("mcp.dev.azure.com",),
        "scope": "https://mcp.dev.azure.com/.default",
        "resources": ("https://mcp.dev.azure.com",),
    },
    "logs": {
        "hosts": ("api.loganalytics.io", "api.loganalytics.azure.com"),
        "scope": "https://api.loganalytics.io/.default",
        "resources": (
            "https://api.loganalytics.io",
            "https://api.loganalytics.azure.com",
        ),
    },
    "insights": {
        "hosts": ("api.applicationinsights.io", "api.applicationinsights.azure.com"),
        "scope": "https://api.applicationinsights.io/.default",
        "resources": (
            "https://api.applicationinsights.io",
            "https://api.applicationinsights.azure.com",
        ),
    },
    # Foundry clients ask for either audience.
    "foundry": {
        "hosts": ("*.services.ai.azure.com",),
        "scope": "https://ai.azure.com/.default",
        "resources": ("https://ai.azure.com",),
    },
    "cognitive": {
        "hosts": ("*.services.ai.azure.com",),
        "scope": "https://cognitiveservices.azure.com/.default",
        "resources": ("https://cognitiveservices.azure.com",),
    },
}

TICK = 2
EXPIRY_MARGIN = 300  # Azure CLI returns a new token only about this long before the old one expires.
SAME_TOKEN_RETRY = 20
POLICY_INTERVAL = 60  # Direct gateway changes don't announce themselves.
GITHUB_INTERVAL = (
    120  # GitHub CLI doesn't report an expiry, so look for a changed token this often.
)
RETRY, MAX_RETRY = 30, 600
MINT_PORT = 18473  # In the gateway container's own network namespace.

# Serves the token response it reads from stdin. The alarm ends it if the launcher dies. It needs a
# handler, because the first process in a container ignores signals that it doesn't handle.
MINT_ENDPOINT = """
import http.server, signal, sys
signal.signal(signal.SIGALRM, lambda *_: sys.exit(1))
signal.alarm(120)
body = sys.stdin.buffer.readline()
class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass
server = http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), Handler)
print("ready", flush=True)
server.serve_forever()
"""


class HostCliError(ValueError):
    """The host's CLI ran and refused."""


class Stopped(Exception):
    """The sandbox stopped or was removed while its renewer was working."""


def options(sandbox):
    return (sandbox.record.get("creation_plan") or {}).get("options", [])


def enabled(sandbox):
    return any(option["id"] == MODULE for option in options(sandbox))


def module_env(sandbox, name):
    return next(
        (
            option["env"][name]
            for option in options(sandbox)
            if name in (option.get("env") or {})
        ),
        None,
    )


def legacy_orgs(endpoints):
    """Azure DevOps organizations whose {org}.pkgs.visualstudio.com host the endpoints name. Other
    visualstudio.com hosts, such as the extension marketplace, must not get the DevOps token."""
    matches = (
        re.fullmatch(r"([A-Za-z0-9-]+)\.pkgs\.visualstudio\.com", item.get("host", ""))
        for item in endpoints
    )
    return sorted({match[1] for match in matches if match})


def variable(name):
    """The JWT-shaped placeholder ends in this name, and strict parsers need its length to be a
    multiple of four."""
    value = "HOST_LOGIN_" + name.upper().replace("-", "_")
    return value + "_" * (-len(value) % 4)


def provider_name(name):
    return f"{MODULE}-{name}"


def is_azure(name):
    return "scope" in SERVICES[name]


# Host CLIs


def record_windows_clis(root, paths):
    """Keep the full paths. A background process in the sandbox machine sees the Windows PATH from
    when the machine started, and has none of PowerShell's environment."""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / WINDOWS_CLIS
    with suppress(OSError, ValueError):
        if json.loads(path.read_text(encoding="utf-8")) == paths:
            return
    state.write_json(path, paths)


def windows_command(root, program):
    def linux(path):
        return Path(
            subprocess.run(
                ["wslpath", "-u", path],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            ).stdout.strip()
        )

    try:
        paths = json.loads((root / WINDOWS_CLIS).read_text(encoding="utf-8"))
    except FileNotFoundError:
        paths = {}
    if not paths.get(program):
        raise ValueError(
            f"{CLI_NAMES[program]} is not installed on Windows. Install it, sign in, "
            f"then run {state.launcher()} start."
        )
    target = linux(paths[program])
    if target.suffix.lower() == ".exe":
        return [str(target)], None
    # Azure CLI is a batch file. A relative name avoids quoting a path with spaces for cmd.exe.
    return [str(linux(paths["cmd"])), "/d", "/c", f".\\{target.name}"], target.parent


def host_cli(root, program, *args):
    environment = None
    if state.windows_launcher():
        command, directory = windows_command(root, program)
        # The interop socket this process inherited can disappear with its terminal.
        environment = services.windows_env()
    else:
        command, directory = [program], None
        if not shutil.which(program):
            raise ValueError(
                f"{CLI_NAMES[program]} ({program}) is not installed on the host."
            )
    result = subprocess.run(
        [*command, *args],
        check=False,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=120,
        cwd=directory,
        env=environment,
    )
    if result.returncode:
        detail = (
            " ".join(result.stderr.split())[-300:] or f"exit code {result.returncode}"
        )
        raise HostCliError(f"{CLI_NAMES[program]} on the host failed: {detail}")
    return result.stdout


def claims(token):
    try:
        payload = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        raise ValueError("Azure CLI did not return a JWT access token.") from None


def azure_token(root, name, tenant):
    data = json.loads(
        host_cli(
            root,
            "az",
            "account",
            "get-access-token",
            "--scope",
            SERVICES[name]["scope"],
            "--output",
            "json",
            *(["--tenant", tenant] if tenant else []),
        )
    )
    details = claims(data["accessToken"])
    return (
        data["accessToken"],
        int(data["expires_on"]),
        {key: details.get(key) for key in ("tid", "oid")},
    )


# Gateway


def live_grants(sandbox):
    """The services this sandbox may reach, with the live policy's own rules for them, and why
    others that it may reach can't be connected.

    A provider adds its endpoints to the effective policy, so copying the base policy's rules, and
    following every change to them, keeps this from widening or prolonging access."""
    rules = (state.get_policy(sandbox).get("network_policies") or {}).items()
    github = module_env(sandbox, "GH_HOST")
    orgs = legacy_orgs(
        item for _, rule in rules for item in rule.get("endpoints", [])
    ) or [""]
    grants, conflicts = {}, {}
    for name, service in SERVICES.items():
        # Public GitHub is clone-only in the baseline and needs no token.
        if name == "github" and github in (None, "github.com"):
            continue
        hosts = {
            host.format(github=github, org=org)
            for host in service["hosts"]
            for org in orgs
        }
        matched = [
            (
                key,
                rule.get("binaries", []),
                [
                    item
                    for item in rule.get("endpoints", [])
                    if item.get("host") in hosts
                ],
            )
            for key, rule in rules
        ]
        matched = [item for item in matched if item[2]]
        if not matched:
            continue
        # One provider has one list of programs, so rules that differ can't be copied exactly.
        if any(binaries != matched[0][1] for _, binaries, _ in matched):
            conflicts[name] = (
                f"The policy rules {', '.join(sorted(key for key, _, _ in matched))} allow different programs "
                "to reach it. Give them the same programs to connect it."
            )
        else:
            grants[name] = {
                "endpoints": [
                    item for _, _, endpoints in matched for item in endpoints
                ],
                "binaries": [item["path"] for item in matched[0][1]],
            }
    return grants, conflicts


def profile(name, grant):
    if is_azure(name):
        # OpenShell refuses to store a value over 8192 bytes, which Entra tokens exceed for users in
        # many groups. A token the gateway fetches itself has no such limit, so it fetches these from
        # mint_endpoint. The host starts every fetch: refresh_before stops the gateway trying alone.
        renewal = {
            "refresh": {
                "strategy": "oauth2_client_credentials",
                "token_url": f"http://127.0.0.1:{MINT_PORT}/token",
                "refresh_before": "1s",
                "max_lifetime": "86400s",
                "material": [
                    {
                        "name": "client_id",
                        "description": "Unused",
                        "required": True,
                        "secret": False,
                    },
                    {
                        "name": "client_secret",
                        "description": "Unused",
                        "required": True,
                        "secret": True,
                    },
                ],
            }
        }
    else:
        renewal = {
            "stable_placeholder": True
        }  # Running processes keep it across token changes.
    return {
        "id": provider_name(name),
        "display_name": f"Host sign-in: {name}",
        "description": "Access token from the host's own sign-in.",
        "category": "other",
        "credentials": [
            {
                "name": "access_token",
                "description": "Access token",
                "env_vars": [variable(name)],
                "required": True,
                "auth_style": "bearer",
                "header_name": "authorization",
                **renewal,
            }
        ],
        **grant,
    }


def openshell(sandbox, *args, check=True, env=None):
    result = sandbox.cli(*args, capture=True, check=False, timeout=60, env=env)
    if check and result.returncode:
        detail = " ".join((result.stderr or result.stdout).split())[-300:]
        raise ValueError(f"openshell {' '.join(args[:3])} failed: {detail}")
    return result


def attached(sandbox):
    listing = json.loads(
        openshell(
            sandbox, "sandbox", "provider", "list", sandbox.id, "-o", "json"
        ).stdout
    )
    names = {item["name"] for item in listing["providers"]}
    return [name for name in SERVICES if provider_name(name) in names]


def detach(sandbox, name):
    openshell(
        sandbox,
        "sandbox",
        "provider",
        "detach",
        sandbox.id,
        provider_name(name),
        "--wait",
    )


def write_profile(sandbox, name, grant):
    """Register or update the provider's profile. Attached sandboxes follow within seconds."""
    provider = provider_name(name)
    exported = openshell(
        sandbox, "provider", "profile", "export", provider, "-o", "json", check=False
    )
    data, action = profile(name, grant), ("import",)
    if exported.returncode == 0:
        data["resource_version"] = json.loads(exported.stdout)["resource_version"]
        action = ("update", provider)
    with tempfile.TemporaryDirectory(dir=sandbox.path) as directory:
        path = Path(directory) / "profile.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        openshell(sandbox, "provider", "profile", *action, "--file", str(path))


def sync_grants(sandbox):
    """Follow a policy change, so removing a rule also removes the provider's copy of it.
    Callers hold the sandbox's state lock. Returns what live_grants returns."""
    grants, conflicts = live_grants(sandbox)
    for name in attached(sandbox):
        if name in grants:
            write_profile(sandbox, name, grants[name])
        else:
            detach(sandbox, name)
    return grants, conflicts


def policy_changed(sandbox):
    """Callers hold the state lock, and call resume() after releasing it."""
    if enabled(sandbox):
        sync_grants(sandbox)
        stop(sandbox)  # The next renewer connects services that the new policy allows.


@contextmanager
def mint_endpoint(sandbox, token, expires):
    """Serve one token to the gateway alone, on the loopback interface of its container."""
    response = {
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": max(1, int(expires - time.time())),
    }
    container = f"{sandbox.project}-mint"

    def remove():
        subprocess.run(
            ["podman", "rm", "--force", "--time", "0", "--ignore", container],
            check=False,
            capture_output=True,
            timeout=60,
        )

    remove()
    process = subprocess.Popen(
        [
            "podman",
            "run",
            "--rm",
            "--interactive",
            "--name",
            container,
            "--pull",
            "never",
            "--network",
            f"container:{sandbox.gateway.gateway_id()}",
            "--cap-drop",
            "all",
            "--read-only",
            "--security-opt",
            "no-new-privileges",
            "--entrypoint",
            "python3",
            sandbox.record["image_id"],
            "-c",
            MINT_ENDPOINT,
            str(MINT_PORT),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert (
        process.stdin is not None
        and process.stdout is not None
        and process.stderr is not None
    )
    try:
        # Through stdin the token never appears in a process list or a container's configuration.
        with suppress(BrokenPipeError):
            process.stdin.write(json.dumps(response) + "\n")
            process.stdin.flush()
        if process.stdout.readline().strip() != "ready":
            raise ValueError(
                f"The token endpoint did not start: {' '.join(process.stderr.read().split())[-300:]}"
            )
        yield
    finally:
        remove()
        with suppress(BrokenPipeError):
            process.communicate(timeout=60)


def store(sandbox, name, token, expires):
    """Create or replace a service's token in the gateway. Returns whether it had to be attached,
    which reaches the sandbox seconds later."""
    grant = live_grants(sandbox)[0].get(name)
    if grant is None:
        raise ValueError("The sandbox's policy no longer allows it.")
    provider, key = provider_name(name), variable(name)
    secret = (
        {} if is_azure(name) else {key: token}
    )  # The CLI reads it from its environment.
    known = name in attached(sandbox)
    if not known:
        write_profile(sandbox, name, grant)
    if openshell(sandbox, "provider", "get", provider, check=False).returncode:
        openshell(
            sandbox,
            "provider",
            "create",
            "--name",
            provider,
            "--type",
            provider,
            *(["--runtime-credentials"] if is_azure(name) else ["--credential", key]),
            env=secret,
        )
    if is_azure(name):
        # Exits with 0 even when nothing is configured. Repeating configure would revoke the
        # placeholder that running processes hold.
        if (
            "oauth2_client_credentials"
            not in openshell(sandbox, "provider", "refresh", "status", provider).stdout
        ):
            openshell(
                sandbox,
                "provider",
                "refresh",
                "configure",
                provider,
                "--credential-key",
                key,
                "--strategy",
                "oauth2-client-credentials",
                "--material",
                "client_id=unused",
                "--material",
                "client_secret=unused",
                "--secret-material-key",
                "client_secret",
            )
        with mint_endpoint(sandbox, token, expires):
            openshell(
                sandbox,
                "provider",
                "refresh",
                "rotate",
                provider,
                "--credential-key",
                key,
            )
    else:
        openshell(
            sandbox, "provider", "update", provider, "--credential", key, env=secret
        )
    if not known:
        openshell(sandbox, "sandbox", "provider", "attach", sandbox.id, provider)
    return not known


# Renewal


def read_status(sandbox):
    try:
        data = json.loads((sandbox.path / STATUS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    return {"accounts": {}, "services": {}, "notes": [], **data}


class Session:
    """One renewer's view of a sandbox. The status file outlives it, so a restart keeps the pinned
    accounts and asks the host only for tokens that are due."""

    def __init__(self, sandbox):
        self.sandbox = sandbox
        self.status = read_status(sandbox)
        self.due, self.failures = {}, {}
        self.stored = {}  # Expiry of the Azure tokens in the gateway.
        self.github_token = None
        self.attaching = (
            set()
        )  # Services whose placeholders may not have reached the sandbox yet.
        self.grants, self.policy_due = None, 0  # What live_grants returned last.
        self.guest_due = 0  # When to set the sandbox's tools up again, or None.

    @contextmanager
    def locked(self):
        """Exclude start, stop, backup and removal while changing the gateway."""
        try:
            with state.locked_state(self.sandbox.path, create=False):
                self.sandbox.load()
                if self.sandbox.record.get("stopped") or self.sandbox.record.get(
                    "removal_phase"
                ):
                    raise Stopped
                yield
        except FileNotFoundError:
            raise Stopped from None

    def save(self):
        state.write_json(self.sandbox.path / STATUS, self.status)

    def open(self):
        with self.locked():
            grants, conflicts = self.grants = sync_grants(self.sandbox)
            self.policy_due = time.time() + POLICY_INTERVAL
            connected = attached(self.sandbox)
            services = self.status["services"]
            self.status["services"] = {name: services.get(name, {}) for name in grants}
            self.status["services"].update(
                (name, {"error": error}) for name, error in conflicts.items()
            )
            self.due, self.stored = {}, {}
            if "github" not in connected:
                self.github_token = None
            for name in grants:
                expires = services.get(name, {}).get("expires")
                self.due[name] = 0
                if expires and name in connected:
                    self.stored[name] = expires
                    self.due[name] = expires - EXPIRY_MARGIN
            self.save()

    def follow_policy(self):
        """The launcher's own policy commands sync at once. This catches every other change."""
        if live_grants(self.sandbox) != self.grants:
            self.open()
            self.guest_due = 0
        self.policy_due = time.time() + POLICY_INTERVAL

    def pin(self, issuer, identity):
        """Keep the sandbox on the accounts it started with, even if the host switches accounts."""
        if not all(identity.values()):
            raise ValueError("The token does not identify an account.")
        if self.status["accounts"].setdefault(issuer, identity) != identity:
            raise ValueError(
                f"The host is signed in to {issuer} with a different account than this sandbox uses. "
                f"Switch back, or run {state.launcher()} upgrade to use the new account."
            )

    def attach(self, name, token, expires):
        if store(self.sandbox, name, token, expires):
            self.attaching.add(name)

    def renew_azure(self, name):
        tenant = (self.status["accounts"].get("Azure") or {}).get("tid") or module_env(
            self.sandbox, "ADO_TENANT_ID"
        )
        token, expires, identity = azure_token(self.sandbox.root, name, tenant)
        if self.stored.get(name) != expires:
            with self.locked():
                self.pin("Azure", identity)
                self.attach(name, token, expires)
            self.stored[name] = self.status["services"][name]["expires"] = expires
        return max(expires - EXPIRY_MARGIN, time.time() + SAME_TOKEN_RETRY)

    def renew_github(self, name):
        host = module_env(self.sandbox, "GH_HOST")
        try:
            # This also replaces a token that is about to expire.
            token = host_cli(
                self.sandbox.root, "gh", "auth", "token", "--hostname", host
            ).strip()
        except HostCliError:
            # Signed out on the host. The last token may never expire, so take it away here too.
            self.github_token = None
            with self.locked():
                if name in attached(self.sandbox):
                    detach(self.sandbox, name)
            raise
        if token != self.github_token:
            # After reading the token, so an account switch can't slip between.
            account = host_cli(
                self.sandbox.root,
                "gh",
                "api",
                "--hostname",
                host,
                "user",
                "--jq",
                ".id",
            ).strip()
            with self.locked():
                self.pin("GitHub", {"id": account})
                self.attach(name, token, None)
            self.github_token = token
        return time.time() + GITHUB_INTERVAL

    def renew(self):
        """Renew what is due. Compares the wall clock, because timers don't count time asleep."""
        if time.time() >= self.policy_due:
            self.follow_policy()
        due = [name for name in self.due if time.time() >= self.due[name]]
        # Without an account nothing has connected yet, so there is nothing to set up.
        guest = (
            bool(self.status["accounts"])
            and self.guest_due is not None
            and time.time() >= self.guest_due
        )
        if not due and not guest:
            return
        if inventory.observed_status(self.sandbox)[1] != "running":
            self.due.update((name, time.time() + RETRY) for name in due)
            if guest:
                self.guest_due = time.time() + RETRY
            return
        if guest:
            self.set_up_guest()  # Before renewing: after a restart most tokens are still valid.
        for name in due:
            service = self.status["services"][name]
            before = bool(service.get("connected"))
            try:
                self.due[name] = (
                    self.renew_azure if is_azure(name) else self.renew_github
                )(name)
                service.pop("error", None)
                service["connected"] = True
                self.failures[name] = 0
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                service["error"] = describe(error)
                if not is_azure(name):
                    service["connected"] = self.github_token is not None
                delay = min(RETRY * 2 ** self.failures.get(name, 0), MAX_RETRY)
                self.failures[name] = self.failures.get(name, 0) + 1
                self.due[name] = time.time() + delay
            if bool(service.get("connected")) != before:
                self.guest_due = 0
            self.save()
        if self.guest_due == 0 and self.status["accounts"]:
            self.set_up_guest()

    def set_up_guest(self):
        accounts = self.status["accounts"]
        setup = {
            "claims": accounts.get("Azure", {}),
            "github": module_env(self.sandbox, "GH_HOST"),
            "orgs": legacy_orgs(
                (self.grants or ({},))[0].get("devops", {}).get("endpoints", [])
            ),
            "services": {
                name: {
                    "variable": variable(name),
                    "resources": SERVICES[name].get("resources", ()),
                }
                for name, service in self.status["services"].items()
                if service.get("connected")
            },
        }
        program = f"SOURCE = {GUEST.read_text(encoding='utf-8')!r}\nexec(compile(SOURCE, 'host_login_guest', 'exec'))"
        try:
            for name in sorted(self.attaching):
                openshell(
                    self.sandbox,
                    "sandbox",
                    "provider",
                    "status",
                    self.sandbox.id,
                    provider_name(name),
                    "--wait",
                )
            self.attaching.clear()
            result = self.sandbox.cli(
                "sandbox",
                "exec",
                "-n",
                self.sandbox.id,
                "--timeout",
                "120",
                "--no-tty",
                "--no-login-shell",
                "--",
                "/usr/local/bin/python3",
                "-I",
                "-c",
                program,
                "setup",
                json.dumps(setup),
                capture=True,
                check=False,
                timeout=135,
            )
            if result.returncode:
                raise ValueError(
                    printable(result.stderr)[-300:] or f"exit code {result.returncode}"
                )
            self.status["notes"], retry = guest_outcome(result.stdout)
            self.guest_due = time.time() + RETRY if retry else None
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            self.status["notes"] = [
                f"Could not set up the sandbox's tools: {describe(error)}"
            ]
            self.guest_due = time.time() + RETRY
        self.save()


def printable(text):
    """Sandbox output that is safe to show in the host's terminal."""
    return "".join(
        character for character in " ".join(text.split()) if character.isprintable()
    )


def guest_outcome(text):
    """Check the reply of host_login_guest.setup. Code in the sandbox can forge it."""
    try:
        outcome = json.loads(text)
    except (ValueError, RecursionError):
        outcome = None
    if isinstance(outcome, dict):
        notes, retry = outcome.get("notes"), outcome.get("retry")
        if (
            isinstance(retry, bool)
            and isinstance(notes, list)
            and len(notes) <= 10
            and all(isinstance(note, str) for note in notes)
        ):
            return [printable(note)[:600] for note in notes], retry
    raise ValueError("The sandbox sent an invalid reply.")


def describe(error):
    if isinstance(error, subprocess.TimeoutExpired):
        return f"{Path(str(error.cmd[0])).name} did not respond within {error.timeout:.0f} seconds."
    return str(error)


def connect(sandbox):
    """Connect a new sandbox while its creator waits, so problems show at once. Never fails."""
    if not enabled(sandbox):
        return
    print(f"Connecting the host's sign-ins to {sandbox.name}.", flush=True)
    try:
        session = Session(sandbox)
        session.open()
        session.renew()
    except (OSError, ValueError, Stopped, subprocess.SubprocessError) as error:
        print(f"Could not connect them: {describe(error)}", file=sys.stderr)
        return
    for line in report(sandbox):
        print(f"  {line}")


def renewer_lock(sandbox, *, create=True):
    return services.lock(sandbox.path / LOCK, create=create)


def stop(sandbox):
    """End the renewer. It notices within TICK, or after the host CLI call it is waiting for."""
    (sandbox.path / OWNER).unlink(missing_ok=True)


def can_serve(sandbox):
    return enabled(sandbox) and not any(
        sandbox.record.get(flag) for flag in ("stopped", "removal_phase")
    )


def resume(sandbox):
    """Make sure a renewer runs. A second one exits at once."""
    if not can_serve(sandbox.load()):
        return
    with suppress(FileNotFoundError), renewer_lock(sandbox, create=False) as free:
        if not free and (sandbox.path / OWNER).exists():
            return
    try:
        services.spawn(sandbox, "_host-login")
    except OSError as error:
        print(f"Host sign-in renewal did not start: {error}", file=sys.stderr)


def run_service(identity):
    with suppress(FileNotFoundError, Stopped):
        services.run_service(identity, serve)


def serve(sandbox):
    owner = sandbox.path / OWNER
    while True:
        with renewer_lock(sandbox) as acquired:
            if acquired:
                session = Session(sandbox)
                with session.locked():
                    owner.touch()
                opened = False
                availability = services.Availability(sandbox)
                next_renewal = 0
                while owner.exists() and availability.keep_alive():
                    remaining = next_renewal - time.monotonic()
                    if remaining > 0:
                        time.sleep(min(TICK, remaining))
                        continue
                    try:
                        if not opened:
                            session.open()
                            opened = True
                        session.renew()
                        delay = TICK
                    except Stopped:
                        break
                    except Exception:  # noqa: BLE001
                        # Renewal errors must not prevent later revocation after sign-out or a policy change.
                        delay = RETRY
                    next_renewal = time.monotonic() + delay
                owner.unlink(missing_ok=True)
                return
        if owner.exists():
            return  # Another renewer is at work.
        if not sandbox.path.is_dir():
            return
        time.sleep(0.2)  # The last one is leaving.


# Status


def summary(sandbox, workload):
    """One word for `sandbox status`, or None without the module."""
    if not enabled(sandbox):
        return None
    if workload != "running":
        return "stopped"
    try:
        with renewer_lock(sandbox, create=False) as free:
            if free:
                return "inactive"
    except FileNotFoundError:
        return "inactive"
    status = read_status(sandbox)
    services = status["services"].values()
    if any(service.get("error") for service in services) or status["notes"]:
        return "incomplete"
    return (
        "ready"
        if all(service.get("connected") for service in services)
        else "connecting"
    )


def report(sandbox):
    """What needs the user's attention, or one line that nothing does."""
    status = read_status(sandbox)
    errors = {}
    for name, service in status["services"].items():
        if service.get("error"):
            errors.setdefault(service["error"], []).append(name)
    lines = [
        f"{', '.join(names)}: {error}" for error, names in errors.items()
    ] + status["notes"]
    connected = [
        name
        for name, service in status["services"].items()
        if service.get("connected") and not service.get("error")
    ]
    if not lines:
        return [
            f"Connected: {', '.join(connected)}"
            if connected
            else "This sandbox's modules have no service that uses a host sign-in."
        ]
    return ([f"Connected: {', '.join(connected)}"] if connected else []) + lines
