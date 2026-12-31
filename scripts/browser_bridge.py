"""Trusted browser broker on the launcher host, with a desktop helper for approval and callbacks."""

import glob
import json
import os
import pwd
import re
import select
import shlex
import socket
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qsl, urlsplit

import browser_hook
import inventory
import services
import state

ENABLED = "browser-enabled"
windows_targets = set()  # Returned to sandbox.ps1 by the single-command guest process.
# Where browser_hook installs itself; every sandbox's BROWSER points here.
HOOK_PATH = "/sandbox/.local/bin/openshell-browser"
HOOK_SOURCE = Path(
    browser_hook.__file__
).read_bytes()  # A running broker keeps the version it understands.
ACTIVE = "browser-active"
READY = "browser-ready"
SERVICE_LOCK = services.BROWSER_LOCK
LEASE_SECONDS = 180
HELPER_LEASE_SECONDS = 190
MAX_FORWARDS = 3
REQUEST_INTERVAL = 3
PROBE_SECONDS = 3
READY_SECONDS = 12
# Seconds before reconnecting. The delay doubles up to MAX_RETRY while sessions stay short.
RETRY = 3
MAX_RETRY = 30
GONE_SECONDS = 30  # Leave when the state of the sandbox stays unclear for this long.
TICK = 0.2  # How soon a waiting broker notices that it should stop.
REQUEST_ID = re.compile(r"[0-9a-f]{32}")
DNS_HOST = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?",
    re.ASCII,
)
LOOPBACK = {"127.0.0.1", "localhost"}
UNAVAILABLE = "browser-unavailable"
MANAGED_DISTRO = "podman-openshell-dev-sb"
DISTRO = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,63}")
SCRIPTS = Path(__file__).resolve().parent
# The approval prompt wraps the URL into short lines and stops before it outgrows a dialog.
PROMPT_WIDTH = 60
PROMPT_URL_LINES = 24


def split_url(url):
    if (
        not isinstance(url, str)
        or not 0 < len(url) <= browser_hook.MAX_URL
        or re.search(r'[^\x21-\x7e]|[\\"<>`]|%(?![0-9a-fA-F]{2})', url)
    ):
        raise ValueError("Invalid browser URL.")
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise ValueError("Invalid browser URL.") from None
    if not host or parsed.netloc.lower() not in {host, f"{host}:{port}"}:
        raise ValueError("Invalid browser URL authority.")
    return parsed


def callback(url):
    parsed = split_url(url)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in LOOPBACK
        or not parsed.port
        or parsed.fragment
    ):
        raise ValueError(
            "The callback must be HTTP on localhost or 127.0.0.1 with an explicit port."
        )
    return parsed.port, parsed.hostname == "localhost"


def browser_target(url):
    parsed = split_url(url)
    if parsed.scheme == "http":
        direct_port, localhost = callback(url)
    elif (
        parsed.scheme == "https"
        and parsed.port in (None, 443)
        and len(parsed.hostname) <= 253
        and DNS_HOST.fullmatch(parsed.hostname)
        and not parsed.hostname.endswith(".localhost")
    ):
        direct_port, localhost = None, False
    else:
        raise ValueError("Use an HTTPS browser URL or an explicit HTTP loopback URL.")

    try:
        redirects = [
            value
            for key, value in parse_qsl(
                parsed.query, keep_blank_values=True, max_num_fields=64, errors="strict"
            )
            if key.lower() == "redirect_uri"
        ]
    except ValueError:
        raise ValueError("Invalid browser URL query.") from None
    if len(redirects) > 1:
        raise ValueError("The browser URL contains more than one redirect_uri.")
    if redirects:
        port, callback_localhost = callback(redirects[0])
        if direct_port and port != direct_port:
            raise ValueError(
                "The loopback URL and its callback must use the same port."
            )
        return origin_of(parsed), port, localhost or callback_localhost
    return origin_of(parsed), direct_port, localhost


def origin_of(parsed):
    # split_url admits only host[:port] authorities, so this is the host the browser opens.
    return f"{parsed.scheme}://{parsed.netloc.lower()}"


def displayable(text):
    """Escape every character that could hide, reorder or break displayed text."""
    return "".join(c if " " <= c <= "~" else f"\\u{ord(c):04x}" for c in text)


def url_lines(url):
    """Start a line at each query separator and wrap at PROMPT_WIDTH. The URL has no spaces,
    so indentation marks every break as display-only: two spaces for a new query part, four
    for a wrapped one."""
    lines = []
    for segment in re.split(r"(?=[?&#])", displayable(url)):
        indent = "  " if lines else ""
        while segment:
            width = PROMPT_WIDTH - len(indent)
            lines.append(indent + segment[:width])
            segment = segment[width:]
            indent = "    "
    if len(lines) > PROMPT_URL_LINES:
        hidden = sum(len(line.lstrip(" ")) for line in lines[PROMPT_URL_LINES - 1 :])
        lines[PROMPT_URL_LINES - 1 :] = [f"  ... {hidden} more characters not shown"]
    return lines


def approval_prompt(name, url, port, browser):
    """The text the desktop shows: the origin first, then the full URL that will be opened."""
    origin, _, _ = browser_target(url)
    lines = [
        f"Open {displayable(origin)} in {browser} for sandbox '{displayable(name)}'?",
        "",
        "Full address:",
        *url_lines(url),
    ]
    if port:
        lines += [
            "",
            f"Allow its sign-in callback on loopback port {port} for three minutes.",
        ]
    return "\n".join(lines)


class FrameReader:
    def __init__(self, stream):
        self.stream = stream
        self.pending = bytearray()

    def read(self, timeout):
        until = time.monotonic() + timeout
        while b"\n" not in self.pending:
            if not select.select(
                [self.stream], [], [], max(0, until - time.monotonic())
            )[0]:
                return None
            data = os.read(self.stream.fileno(), browser_hook.MAX_FRAME + 1)
            if not data:
                raise EOFError
            self.pending.extend(data)
            if len(self.pending) > browser_hook.MAX_FRAME and b"\n" not in self.pending:
                raise ValueError("Invalid browser bridge frame.")
        frame, _, remaining = self.pending.partition(b"\n")
        self.pending = remaining
        if len(frame) >= browser_hook.MAX_FRAME:
            raise ValueError("Invalid browser bridge frame.")
        return bytes(frame).rstrip(b"\r")


def call_active(call, active):
    """Run a slow Podman or OpenShell query, but raise EOFError soon after the broker is told to stop."""
    outcome = []

    def run():
        try:
            outcome.append((call(), None))
        except Exception as error:  # noqa: BLE001 - re-raised in the caller thread
            outcome.append((None, error))

    # A daemon thread: a query that hangs must not keep the service lock or this process.
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    while worker.is_alive():
        if not active.exists():
            raise EOFError
        worker.join(TICK)
    result, error = outcome[0]
    if error:
        raise error
    return result


def parse_message(frame):
    """One JSON object from the sandbox, or None."""
    try:
        message = json.loads(frame)
    except (ValueError, RecursionError):
        return None
    return message if isinstance(message, dict) else None


def guest_key(path):
    key = path.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]{68}", key):
        raise ValueError("The sandbox did not provide a supported pinned SSH key.")
    return key


class DesktopUnavailable(Exception):
    """The desktop integration cannot run; reported through `browser status`."""


def popen(command, data, env=None):
    process = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    try:
        browser_hook.send(process.stdin, data)
    except OSError:
        release_helper(process)
        raise
    return process


def interop_env():
    environment = services.interop_env()
    if environment is not None:
        return environment
    raise DesktopUnavailable(
        f"WSL interoperability is unavailable; run `{state.launcher()} browser enable` "
        "from a working WSL terminal to restart handoff"
    )


class WindowsDesktop:
    label = "Windows"
    browser = "your Windows browser"
    no_ssh = "Install the Windows OpenSSH Client optional feature to forward browser callbacks."

    def __init__(self, distro, helper=None):
        """helper is a Windows path from sandbox.ps1; the direct WSL path converts this checkout's copy."""
        if not isinstance(distro, str) or not DISTRO.fullmatch(distro):
            raise ValueError(
                'Browser handoff requires a WSL distro name of letters, digits, spaces, ".", "_" or "-".'
            )
        self.distro = distro
        self.helper = helper
        self.where = (
            "in the Podman machine"
            if helper or state.windows_launcher()
            else "in this WSL distro"
        )

    @staticmethod
    def probe_addresses(localhost):
        return ["127.0.0.1"]

    def forward_fields(self, sandbox, key, config):
        proxy = state.ssh_proxy_args(sandbox)
        user = pwd.getpwuid(os.getuid()).pw_name
        # Windows OpenSSH's ProxyCommand is a Windows command line. Keep its
        # grammar out of paths or values supplied by any sandbox process.
        if any(not re.fullmatch(r"[A-Za-z0-9_./= -]+", arg) for arg in [user, *proxy]):
            raise ValueError(
                "Browser forwarding requires a normally named Podman user and state directory."
            )
        return {
            "key": guest_key(key),
            "proxy": proxy,
            "user": user,
            "distro": self.distro,
        }

    def check(self):
        return None if self.helper else interop_env()

    def launch(self, data):
        env = self.check()
        helper = self.helper
        if not helper:
            converted = subprocess.run(
                ["wslpath", "-w", str(SCRIPTS / "windows_browser.ps1")],
                check=False,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            helper = converted.stdout.strip()
            if converted.returncode or not helper:
                raise DesktopUnavailable(
                    "wslpath could not give Windows a path to this checkout"
                )
        return popen(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                helper,
            ],
            data,
            env,
        )


class MacDesktop:
    label = "macOS"
    browser = "your browser"
    no_ssh = "The macOS ssh client is unavailable. Restore /usr/bin/ssh to forward browser callbacks."
    where = "on this Mac"

    @staticmethod
    def probe_addresses(localhost):
        from macos_browser import loopback_addresses

        return loopback_addresses(localhost)

    def forward_fields(self, sandbox, key, config):
        # The generated config pins the sandbox host key through KnownHostsCommand.
        return {"ssh_args": ["-F", str(config), state.ssh_alias(sandbox)]}

    def check(self):
        return None

    def launch(self, data):
        return popen([sys.executable, "-I", str(SCRIPTS / "macos_browser.py")], data)


def wsl_distro():
    name = os.environ.get("WSL_DISTRO_NAME")
    if name and (
        glob.glob("/proc/sys/fs/binfmt_misc/WSLInterop*")
        or os.environ.get("WSL_INTEROP")
    ):
        return name
    return None


def desktop(windows_helper=None):
    """The desktop for this launcher, from trusted launcher state; None on native Linux."""
    if windows_helper or state.windows_launcher():
        return WindowsDesktop(MANAGED_DISTRO, windows_helper)
    if sys.platform == "darwin":
        return MacDesktop()
    distro = wsl_distro()
    return WindowsDesktop(distro) if distro else None


def handoff_supported():
    return desktop() is not None


def release_helper(process):
    # EOF releases the desktop-owned listener (the helper also has a hard deadline).
    process.stdin.close()
    process.stdout.close()
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        # Windows interop may not propagate a Linux signal to the Windows process.
        process.terminate()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


class RequestLimits:
    """Rate limit and single-use request IDs. The broker keeps one across its sessions."""

    def __init__(self):
        self.request_ids = {}
        self.last_request = float("-inf")

    def admit(self, request_id):
        now = time.monotonic()
        self.request_ids = {
            key: until for key, until in self.request_ids.items() if until > now
        }
        if request_id in self.request_ids:
            raise RequestError("The browser request ID was already used.")
        if now - self.last_request < REQUEST_INTERVAL:
            raise RequestError(
                "Browser handoff is rate limited. Wait a few seconds and retry sign-in."
            )
        self.last_request = now
        self.request_ids[request_id] = now + LEASE_SECONDS


class BrowserSession:
    def __init__(self, sandbox, ssh, frames, desktop, forward_fields, limits):
        self.sandbox = sandbox
        self.ssh = ssh
        self.frames = frames
        self.desktop = desktop
        self.forward_fields = forward_fields
        self.active = sandbox.path / ACTIVE
        self.forwards = {}
        self.limits = limits

    def check_request(self, request_id):
        self.expire_forwards()
        if not self.active.exists() or self.ssh.poll() is not None:
            raise EOFError
        frame = self.frames.read(0)
        if frame is not None:
            self.answer(frame, request_id)

    @staticmethod
    def answer(frame, request_id):
        """The sandbox's probe reply for this request, or None for a late frame about an earlier one."""
        message = parse_message(frame)
        if message == {"cancel": request_id}:
            raise RequestError("The browser request was cancelled.")
        if message is None or not message.keys() & {"cancel", "listening"}:
            raise EOFError
        return message if message.get("listening") == request_id else None

    def host_request(self, data, request_id, keep_on_open, timeout=55):
        self.check_request(request_id)
        try:
            process = self.desktop.launch(data)
        except DesktopUnavailable as error:
            set_unavailable(self.sandbox, str(error))
            raise RequestError(str(error) + ".") from None
        set_unavailable(self.sandbox, None)  # The desktop is reachable again.
        keep = False
        label = self.desktop.label
        try:
            output = FrameReader(process.stdout)
            until = time.monotonic() + timeout
            while time.monotonic() < until:
                self.check_request(request_id)
                try:
                    raw = output.read(0.15)
                except EOFError:
                    raise RequestError(
                        f"The {label} browser helper stopped before reporting success."
                    ) from None
                if raw is None:
                    continue
                try:
                    payload = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    payload = None
                status = payload.get("status") if isinstance(payload, dict) else None
                if status == "opened":
                    keep = keep_on_open
                    return process if keep else None
                errors = {
                    "denied": f"{label} did not approve the browser request.",
                    "busy": f"The callback port is occupied on {label}. Close the conflicting listener or retry sign-in.",
                    "no-ssh": self.desktop.no_ssh,
                    "not-ready": f"The exact {label} callback forward did not start. Check OpenSSH and retry sign-in.",
                }
                raise RequestError(
                    errors.get(status, f"The {label} browser helper failed.")
                )
            raise RequestError(f"The {label} browser helper timed out.")
        finally:
            if not keep:
                release_helper(process)

    def expire_forwards(self):
        now = time.monotonic()
        for port, (process, deadline) in list(self.forwards.items()):
            if now >= deadline or process.poll() is not None:
                del self.forwards[port]
                release_helper(process)

    def wait_callback(self, port, request_id):
        until = time.monotonic() + PROBE_SECONDS
        answered = False
        while time.monotonic() < until:
            self.check_request(request_id)
            browser_hook.send(self.ssh.stdin, {"probe": request_id, "port": port})
            response = None
            while response is None and time.monotonic() < until:
                frame = self.frames.read(until - time.monotonic())
                if frame is None:
                    break
                response = self.answer(frame, request_id)
            if response is None:
                break
            answered = True
            address = response.get("address")
            if address in ("127.0.0.1", "::1"):
                return address
            time.sleep(0.15)
        if not answered:
            # The reply can still arrive. It names this request, so later ones ignore it.
            raise RequestError(
                "The sandbox did not answer the browser broker in time. Retry sign-in."
            )
        raise RequestError(
            "The sandbox tool did not start its callback listener. Retry sign-in."
        )

    def handle_request(self, request_id, url):
        self.limits.admit(request_id)
        _, port, localhost = browser_target(url)
        if port in self.forwards or (port and len(self.forwards) >= MAX_FORWARDS):
            raise RequestError(
                "This sandbox has an active browser callback. Wait for it to expire and retry."
            )
        if port:
            # Under WSL, local listeners may be published into Windows; on macOS this
            # is the listener host. Refuse an existing bind before asking for approval.
            for host in self.desktop.probe_addresses(localhost):
                with socket.socket(
                    socket.AF_INET6 if ":" in host else socket.AF_INET
                ) as probe:
                    try:
                        probe.bind((host, port))
                    except OSError:
                        raise RequestError(
                            f"The callback port is occupied {self.desktop.where}. Retry sign-in."
                        ) from None
            address = self.wait_callback(port, request_id)
        payload = {
            "prompt": approval_prompt(
                self.sandbox.name, url, port, self.desktop.browser
            ),
            "url": url,
            "port": port,
            "localhost": localhost,
            "lease_seconds": HELPER_LEASE_SECONDS,
        }
        if port:
            payload.update(self.forward_fields, callback_ipv6=address == "::1")
        process = self.host_request(payload, request_id, keep_on_open=bool(port))
        if process:
            self.forwards[port] = process, time.monotonic() + LEASE_SECONDS

    def run(self):
        try:
            while self.active.exists():
                self.expire_forwards()
                frame = self.frames.read(0.5)
                if frame is None:
                    continue
                message = parse_message(frame)
                if message is None or "cancel" in message:
                    continue  # A late cancellation may cross the acknowledgement.
                request_id = message.get("id")
                if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(
                    request_id
                ):
                    continue
                result = {"id": request_id}
                try:
                    self.handle_request(request_id, message.get("url"))
                except (ValueError, RequestError) as error:
                    result["error"] = str(error)
                except OSError:
                    result["error"] = (
                        f"The {self.desktop.label} browser helper could not be reached."
                    )
                browser_hook.send(self.ssh.stdin, result)
        finally:
            for process, _ in self.forwards.values():
                release_helper(process)


class RequestError(Exception):
    pass


def set_unavailable(sandbox, reason):
    """Record why handoff cannot reach the desktop, for `browser status`. Never holds URLs."""
    marker = sandbox.path / UNAVAILABLE
    if reason:
        marker.write_text(reason, encoding="utf-8")
    else:
        marker.unlink(missing_ok=True)


def service_lock(sandbox_path, *, create=True):
    return services.lock(sandbox_path / SERVICE_LOCK, create=create)


def stop_sandbox_bridge(sandbox_path, wait_seconds=0.0):
    """Signal any running browser bridge for sandbox_path to stop and optionally wait for its lock."""
    path = Path(sandbox_path)
    (path / ACTIVE).unlink(missing_ok=True)
    (path / READY).unlink(missing_ok=True)
    if wait_seconds <= 0:
        return True
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            with service_lock(path, create=False) as acquired:
                if acquired:
                    return True
        except OSError:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(remaining, 0.1))


def can_serve(sandbox):
    return (sandbox.path / ENABLED).exists() and not any(
        sandbox.record.get(flag) for flag in ("stopped", "removal_phase")
    )


def run_service(arguments, windows_helper=None):
    if len(arguments) != 1:
        raise ValueError("Browser service requires a sandbox ID.")
    services.run_service(
        arguments[0], lambda sandbox: serve(sandbox, desktop(windows_helper))
    )


def serve(sandbox, desktop):
    # A new `start` or `enable` can arrive while the old worker is releasing
    # its listeners after stop/disable. Give that worker time to leave.
    until = time.monotonic() + 5
    can_replace = bool(getattr(desktop, "helper", None))
    while time.monotonic() < until:
        if serve_once(sandbox, desktop):
            return
        try:
            owner = (sandbox.path / ACTIVE).read_text()
        except FileNotFoundError:
            time.sleep(0.2)
            continue
        if not can_replace:
            return
        if owner == "windows" and not (sandbox.path / UNAVAILABLE).exists():
            return
        stop_sandbox_bridge(sandbox.path, wait_seconds=5)
        can_replace = False
        until = time.monotonic() + 5


def serve_once(sandbox, desktop):
    with ExitStack() as locks:
        try:
            acquired = locks.enter_context(service_lock(sandbox.path))
        except FileNotFoundError:
            return True
        if not acquired:
            return False
        active = sandbox.path / ACTIVE
        try:
            try:
                with state.locked_state(sandbox.path, create=False):
                    sandbox.load()
                    if not can_serve(sandbox):
                        return True
                    (sandbox.path / READY).unlink(
                        missing_ok=True
                    )  # Left by a broker that was killed.
                    active.write_text(
                        "windows" if getattr(desktop, "helper", None) else "detached"
                    )
            except FileNotFoundError:
                return True
            run_sessions(sandbox, desktop)
        finally:
            active.unlink(missing_ok=True)
            (sandbox.path / READY).unlink(missing_ok=True)
        return True


def run_sessions(sandbox, desktop):
    """Serve until told to stop. Reconnect after a stall or a lost connection, but never start the sandbox."""
    active = sandbox.path / ACTIVE
    limits = RequestLimits()
    delay = RETRY
    while True:
        started = time.monotonic()
        try:
            try:
                desktop.check()
                set_unavailable(sandbox, None)
            except DesktopUnavailable as error:
                set_unavailable(
                    sandbox, str(error)
                )  # Keep serving: requests report the same error.
            start_session(sandbox, desktop, limits)
        except (EOFError, ConnectionError):
            pass  # The connection was lost or the broker should stop.
        except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
            if active.exists():
                set_unavailable(
                    sandbox, f"{type(error).__name__}: {error}"[:200]
                )  # Never a URL.
        if time.monotonic() - started > MAX_RETRY:
            delay = RETRY
        if not wait_to_reconnect(sandbox, active, delay):
            return
        delay = min(2 * delay, MAX_RETRY)


def wait_to_reconnect(sandbox, active, delay):
    """Wait, then return whether this broker should connect again."""
    leave_at = None
    while True:
        until = time.monotonic() + delay
        while True:
            try:
                if (
                    not active.exists()
                    or sandbox.id
                    not in state.read_registry(sandbox.root)["names"].values()
                    or not can_serve(sandbox.load())
                ):
                    return False
            except (OSError, ValueError):
                return False  # Removed meanwhile.
            if time.monotonic() >= until:
                break
            time.sleep(min(TICK, delay))
        try:
            gateway, workload = call_active(
                lambda: inventory.observed_status(sandbox), active
            )
        except EOFError:
            return False
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            gateway, workload = "unreachable", "unknown"
        if (gateway, workload) == ("running", "running"):
            return active.exists()
        if workload in ("stopped", "missing", "identity mismatch"):
            return False
        # The gateway or Podman may be restarting.
        now = time.monotonic()
        leave_at = leave_at or now + GONE_SECONDS
        if now >= leave_at:
            return False
        delay = RETRY


def is_served(sandbox):
    """Whether a broker holds the service and has not been told to stop."""
    try:
        with service_lock(sandbox.path, create=False) as free:
            return not free and (sandbox.path / ACTIVE).exists()
    except FileNotFoundError:
        return False


@contextmanager
def ended_with(active, ssh):
    """End ssh when the broker should stop: a sandbox that reads nothing can block a write to it."""
    finished = threading.Event()

    def watch():
        while not finished.wait(TICK):
            if not active.exists():
                ssh.terminate()
                return

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        yield
    finally:
        finished.set()
        watcher.join()


def start_session(sandbox, desktop, limits):
    active, ready = sandbox.path / ACTIVE, sandbox.path / READY
    metadata = call_active(sandbox.metadata, active)
    program = f'__name__ = "browser_hook"\nsource = {HOOK_SOURCE!r}\nexec(compile(source, "browser_hook", "exec"))\nserve(source)'
    with TemporaryDirectory(prefix="openshell-browser-") as temporary:
        directory = Path(temporary)
        config, key = directory / "ssh_config", directory / "host_key"
        config.write_text(
            state.ssh_config(sandbox, metadata, host_key_output=key), encoding="utf-8"
        )
        command = [
            "ssh",
            "-F",
            config,
            "-T",
            state.ssh_alias(sandbox),
            "exec python3 -u -c " + shlex.quote(program),
        ]
        with (
            subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as ssh,
            ended_with(active, ssh),
        ):
            try:
                frames = FrameReader(
                    ssh.stdout
                )  # A request may arrive together with the ready message.
                if frames.read(READY_SECONDS) != b'{"ready": true}':
                    raise ValueError(
                        "The sandbox browser hook did not start. The sandbox needs Python 3."
                    )
                fields = desktop.forward_fields(sandbox, key, config)
                session = BrowserSession(sandbox, ssh, frames, desktop, fields, limits)
                ready.touch()
                session.run()
            finally:
                ready.unlink(missing_ok=True)
                ssh.terminate()


def command(sandbox, operation):
    with state.locked_state(sandbox.path):
        sandbox.load()
        enabled = sandbox.path / ENABLED
        if operation == "enable":
            if sandbox.record.get("removal_phase"):
                raise ValueError("Cannot enable browser handoff for a removed sandbox.")
            enabled.touch()
            print(f"Browser handoff enabled for {sandbox.name}.")
        elif operation == "disable":
            enabled.unlink(missing_ok=True)
            stop_sandbox_bridge(sandbox.path)
            set_unavailable(sandbox, None)
            print(f"Browser handoff disabled for {sandbox.name}.")
        else:
            with service_lock(sandbox.path, create=False) as acquired:
                status = "disabled" if not enabled.exists() else "enabled, inactive"
                if (
                    enabled.exists()
                    and not acquired
                    and (sandbox.path / ACTIVE).exists()
                ):
                    status = "enabled, service starting"
                    if (sandbox.path / READY).exists():
                        status = "enabled, service running"
                if enabled.exists() and (sandbox.path / UNAVAILABLE).exists():
                    status = "enabled, unavailable: " + (
                        sandbox.path / UNAVAILABLE
                    ).read_text(encoding="utf-8")
            print(f"{sandbox.name}: Browser handoff {status}.")
