"""Sandbox side of host_login.py: point the sandbox's tools at placeholders for the host's sign-ins.

Azure CLI and the Azure SDKs ask a local App Service managed identity endpoint, Git a credential
helper, the NuGet credential provider a file that the dotnet command loads, and GitHub CLI its own
settings. Placeholders aren't secret: only OpenShell's proxy can turn one into a token, and only
for its own hosts. Everything except the GitHub CLI and Azure CLI sign-ins lives in /tmp, so
another sandbox that gets this workspace keeps no trace of it.
"""

import base64
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path("/tmp/openshell-dev-sb-host-login")
PREFIX, MARKER = "openshell:resolve:env:", "OPENSHELL-RESOLVE-ENV-"
LIFETIME = 3600


def config():
    return json.loads((ROOT / "config.json").read_text())


def publish(name, text):
    staged = ROOT / f".{name}.{os.getpid()}"
    staged.write_text(text)
    staged.replace(ROOT / name)


def encode(value):
    return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()


def entra_token(settings, name, lifetime=LIFETIME):
    """A JWT with the account's IDs, for clients that read them, and the placeholder as its signature."""
    service, now = settings["services"][name], int(time.time())
    claims = {
        **settings["claims"],
        "aud": service["resources"][0],
        "iat": now,
        "nbf": now,
        "exp": now + lifetime,
    }
    signature = MARKER + service["placeholder"].removeprefix(PREFIX)
    return f"{encode({'alg': 'RS256', 'typ': 'JWT'})}.{encode(claims)}.{signature}"


class Identity(BaseHTTPRequestHandler):
    """App Service managed identity protocol, API version 2019-08-01."""

    def do_GET(self):
        # Browsers can't send this header across sites, so a web page can't use the endpoint.
        if self.headers.get("X-IDENTITY-HEADER") != os.environ["IDENTITY_HEADER"]:
            return self.reply(
                401, {"statusCode": 401, "message": "Wrong X-IDENTITY-HEADER"}
            )
        settings = config()
        resource = parse_qs(urlsplit(self.path).query).get("resource", [""])[0]
        wanted = resource.removesuffix("/.default").rstrip("/").lower()
        name = next(
            (
                name
                for name, service in settings["services"].items()
                if wanted in service["resources"]
            ),
            None,
        )
        if name is None:
            return self.reply(
                400,
                {
                    "statusCode": 400,
                    "message": f"The host sign-in has no token for {resource}. "
                    "Run 'sandbox status' on the host.",
                },
            )
        self.reply(
            200,
            {
                "access_token": entra_token(settings, name),
                "expires_on": str(int(time.time()) + LIFETIME),
                "resource": resource,
                "token_type": "Bearer",
                "client_id": "host-login",
            },
        )

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):
        pass


def serve():
    port = urlsplit(os.environ["IDENTITY_ENDPOINT"]).port
    assert port is not None
    ThreadingHTTPServer(("127.0.0.1", port), Identity).serve_forever()


def devops_git_hosts(settings):
    return [
        "dev.azure.com",
        *(f"{org}.visualstudio.com" for org in settings.get("orgs", [])),
    ]


def git_credential(action):
    fields = dict(
        line.split("=", 1) for line in sys.stdin.read().splitlines() if "=" in line
    )
    if action != "get" or fields.get("protocol") != "https":
        return
    settings = config()
    if fields.get("host") in devops_git_hosts(settings):
        print(f"username=host-login\npassword={entra_token(settings, 'devops')}")


def endpoint_pid():
    try:
        pid = int((ROOT / "pid").read_text())
        # A restarted sandbox may have reused the ID.
        return (
            pid
            if str(ROOT / "agent.py").encode()
            in Path(f"/proc/{pid}/cmdline").read_bytes()
            else None
        )
    except (OSError, ValueError):
        return None


def start_endpoint(source):
    agent, pid = ROOT / "agent.py", endpoint_pid()
    if pid and agent.read_text() == source:
        return  # It reads the current settings for every request.
    if pid:
        os.kill(pid, signal.SIGTERM)
        until = time.monotonic() + 5
        while endpoint_pid() and time.monotonic() < until:
            time.sleep(0.05)
    publish("agent.py", source)
    with (ROOT / "log").open("w") as log:
        process = subprocess.Popen(
            [sys.executable, str(agent), "serve"],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
    publish("pid", str(process.pid))


def set_up_git(settings):
    """Git loads this through one include in the user's settings. It ignores a missing file."""
    lines = []
    if "devops" in settings["services"]:
        # The empty helper drops earlier ones, such as Git Credential Manager in the image.
        for host in devops_git_hosts(settings):
            lines += [
                f'[credential "https://{host}"]',
                "\thelper =",
                f'\thelper = "!{sys.executable} {ROOT}/agent.py git-credential"',
            ]
    if "github" in settings["services"]:
        lines += [
            f'[credential "https://{settings["github"]}"]',
            "\thelper =",
            '\thelper = "!gh auth git-credential"',
        ]
    publish("gitconfig", "\n".join(lines) + "\n")
    include = ["git", "config", "--global"]
    if shutil.which("git"):
        known = subprocess.run(
            [*include, "--get-all", "include.path"],
            check=False,
            capture_output=True,
            text=True,
        ).stdout
        if str(ROOT / "gitconfig") not in known.splitlines():
            subprocess.run(
                [*include, "--add", "include.path", str(ROOT / "gitconfig")],
                check=True,
                capture_output=True,
            )


def set_up_nuget(settings):
    """The credential provider sends one token to every feed under these prefixes."""
    if "devops" not in settings["services"]:
        (ROOT / "dotnet.sh").unlink(missing_ok=True)
        return
    # The placeholder doesn't change, so neither may the token that a long build holds.
    token = entra_token(settings, "devops", lifetime=10 * 365 * 86400)
    feeds = [
        "pkgs.dev.azure.com",
        *(f"{org}.pkgs.visualstudio.com" for org in settings.get("orgs", [])),
    ]
    prefixes = ";".join(f"https://{host}/" for host in feeds)
    publish(
        "dotnet.sh",
        'if [ -z "${ARTIFACTS_CREDENTIALPROVIDER_ACCESSTOKEN:-}" ]; then\n'
        f"    export ARTIFACTS_CREDENTIALPROVIDER_URI_PREFIXES='{prefixes}'\n"
        f"    export ARTIFACTS_CREDENTIALPROVIDER_ACCESSTOKEN={token}\n"
        "fi\n",
    )


def failure(result):
    return " ".join((result.stderr or result.stdout).split())[-300:]


def set_up_gh(settings):
    """Returns what the user should know, and whether to try again."""
    if "github" not in settings["services"] or not shutil.which("gh"):
        return None, False
    host, placeholder = (
        settings["github"],
        settings["services"]["github"]["placeholder"],
    )
    # Ask about the saved sign-in. These variables would hide it.
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in (
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "GH_ENTERPRISE_TOKEN",
            "GITHUB_ENTERPRISE_TOKEN",
        )
    }
    current = subprocess.run(
        ["gh", "auth", "token", "--hostname", host],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    token = current.stdout.strip() if current.returncode == 0 else ""
    if token == placeholder:
        return None, False
    if token and not token.startswith(PREFIX):
        return (
            f"GitHub CLI uses its own sign-in in the sandbox. To use the host's, run 'gh auth logout --hostname {host}' "
            "in the sandbox, then 'sandbox start' on the host."
        ), False
    # The credential store would work too, but it can be locked or missing.
    result = subprocess.run(
        [
            "gh",
            "auth",
            "login",
            "--hostname",
            host,
            "--git-protocol",
            "https",
            "--with-token",
            "--insecure-storage",
        ],
        input=placeholder,
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    return (
        (f"GitHub CLI could not use the host's sign-in: {failure(result)}", True)
        if result.returncode
        else (None, False)
    )


def set_up_az(settings):
    """Returns what the user should know, and whether to try again."""
    if "azure" not in settings["services"] or not shutil.which("az"):
        return None, False
    path = (
        Path(os.environ.get("AZURE_CONFIG_DIR") or Path.home() / ".azure")
        / "azureProfile.json"
    )
    try:
        subscriptions = (
            json.loads(path.read_text(encoding="utf-8-sig")).get("subscriptions") or []
        )
    except (OSError, ValueError):
        subscriptions = []
    identity = [
        item
        for item in subscriptions
        if item.get("user", {}).get("name") == "systemAssignedIdentity"
    ]
    if len(identity) != len(subscriptions):
        return (
            "Azure CLI uses its own sign-in in the sandbox. To use the host's, run 'az logout' and "
            "'az login --identity' in the sandbox."
        ), False
    if identity and all(
        item.get("tenantId") == settings["claims"].get("tid") for item in identity
    ):
        return None, False
    result = subprocess.run(
        ["az", "login", "--identity", "--allow-no-subscriptions", "--output", "none"],
        check=False,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    return (
        (f"Azure CLI could not use the host's sign-in: {failure(result)}", True)
        if result.returncode
        else (None, False)
    )


def setup(argument, source):
    settings = json.loads(argument)
    # OpenShell sets each connected service's placeholder in the environment of new processes.
    missing = False
    for name, service in list(settings["services"].items()):
        service["placeholder"] = os.environ.get(service["variable"], "")
        if not service["placeholder"].startswith(PREFIX):
            del settings["services"][name]
            missing = True
    ROOT.mkdir(mode=0o700, exist_ok=True)
    publish("config.json", json.dumps(settings))
    start_endpoint(source)
    set_up_git(settings)
    set_up_nuget(settings)
    outcomes = [set_up_gh(settings), set_up_az(settings)]
    print(
        json.dumps(
            {
                "notes": [note for note, _ in outcomes if note],
                "retry": missing or any(retry for _, retry in outcomes),
            }
        )
    )


def main(argv, source=None):
    os.umask(0o077)
    if argv[0] == "setup":
        setup(argv[1], source)
    else:
        {"serve": serve, "git-credential": git_credential}[argv[0]](*argv[1:])


if __name__ == "__main__":
    main(sys.argv[1:], globals().get("SOURCE"))
