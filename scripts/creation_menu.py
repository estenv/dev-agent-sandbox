"""Interactive module checklist for `sandbox create` (stdlib curses only).

The selection logic lives in Checklist, which is independent of curses so it can
be unit-tested. run() draws a checklist screen and a review screen, and returns
the confirmed plan or None when the user cancels.
"""

import locale
import os
import shutil
import sys
import textwrap

import creation_options

DEFAULT_POLICY_NOTE = (
    "npm downloads and audits, PyPI, NuGet, .NET SDKs, uv and Python builds, "
    "Vite+ and Node.js downloads, public GitHub clone, and GitHub Copilot CLI releases"
)


class Checklist:
    """Cursor, selection, and resolved plan for the module checklist."""

    def __init__(
        self,
        definitions,
        custom_image=None,
        selected=None,
        *,
        requested=(),
        notes=(),
        check=None,
    ):
        """selected pre-fills the checklist (defaults when None); notes follow the review summary;
        check(plan) returns why a selection is not allowed, or None."""
        self.definitions = definitions
        self.custom_image = custom_image
        self.notes = list(notes)
        self.check = check
        groups = {}
        for item in definitions.values():
            groups.setdefault(item.get("group") or "Other", []).append(item)
        self.items = [item for group in groups.values() for item in group]
        self.baseline = creation_options.compose_policy({}, [])
        if selected is None:
            selected = [
                item["id"] for item in definitions.values() if item.get("default")
            ]
        self.plan = self.make_plan([*selected, *requested])
        self.selected = self.plan["selected"]
        self.cursor = 0
        self.message = ""

    def make_plan(self, selected):
        plan = creation_options.make_plan(self.definitions, selected, self.custom_image)
        refusal = self.check and self.check(plan)
        if refusal:
            raise ValueError(refusal)
        return plan

    def move(self, delta):
        self.message = ""
        if self.items:
            self.cursor = max(0, min(len(self.items) - 1, self.cursor + delta))

    def status(self, item_id):
        if item_id in self.selected:
            return "x"
        return (
            "+" if any(item["id"] == item_id for item in self.plan["options"]) else " "
        )

    def toggle(self, index=None):
        """Toggle an item; keep the old selection if the new plan is invalid."""
        index = self.cursor if index is None else index
        name = self.items[index]["id"]
        if name in self.selected:
            candidate = [x for x in self.selected if x != name]
        else:
            candidate = self.selected + [name]
        try:
            plan = self.make_plan(candidate)
        except ValueError as exc:
            self.message = str(exc)
            return False
        self.selected, self.plan, self.message = candidate, plan, ""
        return True

    def rows(self):
        """Yield (item index or None, text) rows, with group headings when groups exist."""
        has_groups = any(item.get("group") for item in self.items)
        current = None
        for index, item in enumerate(self.items):
            if has_groups:
                group = item.get("group") or "Other"
                if group != current:
                    yield None, group
                    current = group
            yield index, f"[{self.status(item['id'])}] {item['label']} ({item['id']})"

    def summary(self, base_image):
        return summary_lines(self.plan, base_image, baseline=self.baseline) + self.notes


def extra_network_access(plan, *, baseline=None):
    """Composition allows only new rules or binary extensions to existing rules."""
    if baseline is None:
        baseline = creation_options.compose_policy({}, [])["network_policies"]
    lines = []
    for rule, value in plan["policy"]["network_policies"].items():
        if rule in baseline:
            extra = [
                item["path"]
                for item in value.get("binaries", [])
                if item not in baseline[rule].get("binaries", [])
            ]
            if extra:
                lines.append(f"{rule}: additional binaries: {', '.join(extra)}")
            continue
        hosts = list(
            dict.fromkeys(
                str(endpoint.get("host", "?"))
                for endpoint in value.get("endpoints", [])
            )
        )
        lines.append(f"{rule}: {', '.join(hosts) or 'no hosts'}")
    return lines


def summary_lines(plan, base_image, *, baseline=None):
    selected = plan["selected"]
    required = [item["id"] for item in plan["options"] if item["id"] not in selected]
    layers = [item["id"] for item in plan["options"] if "image_layer" in item]
    lines = [
        "Selected: " + (", ".join(selected) or "none"),
        "Required: " + (", ".join(required) or "none"),
        "Base image: " + (plan.get("custom_image") or base_image),
        "Image layers: " + (", ".join(layers) or "none"),
        "Default network policy: " + DEFAULT_POLICY_NOTE,
    ]
    ports = creation_options.forward_ports(plan["options"])
    if ports:
        lines.append("Loopback ports: " + ", ".join(map(str, ports)))
    host_servers = creation_options.describe_host_mcp(plan["options"])
    if host_servers:
        lines.append("MCP servers that run on this computer, outside the sandbox:")
        lines.extend("  " + line for line in host_servers)
    if baseline is None:
        baseline = creation_options.compose_policy({}, [])
    for key, label in (("read_only", "read-only"), ("read_write", "read-write")):
        paths = [
            path
            for path in plan["policy"]["filesystem_policy"][key]
            if path not in baseline["filesystem_policy"][key]
        ]
        if paths:
            lines.append(f"Additional filesystem access ({label}): " + ", ".join(paths))
    extra = extra_network_access(plan, baseline=baseline["network_policies"])
    if extra:
        lines.append("Additional network access:")
        lines.extend("  " + line for line in extra)
    else:
        lines.append("Additional network access: none")
    lines.append("The host may download pinned images and build dependencies.")
    return lines


def interactive():
    return sys.stdin.isatty() and sys.stdout.isatty()


def selection_model(
    args, definitions, custom_image, selected=None, *, notes=(), check=None
):
    """Start with module defaults or a previous selection, then apply scripted overrides."""
    requested = [
        item.strip()
        for value in args.options
        for item in value.split(",")
        if item.strip()
    ]
    return Checklist(
        definitions,
        custom_image,
        [] if args.no_defaults else selected,
        requested=requested,
        notes=notes,
        check=check,
    )


def wrapped_summary(lines, width):
    for line in lines:
        yield from textwrap.wrap(
            line,
            width=max(1, width),
            subsequent_indent="    " if width > 8 else "",
            break_on_hyphens=False,
        ) or [""]


def print_summary(model, base_image):
    for line in wrapped_summary(
        model.summary(base_image), shutil.get_terminal_size().columns - 2
    ):
        print("  " + line)


def line_creation_choices(sandbox, model, base_image, verb="Create"):
    """Plain prompt fallback for terminals that curses cannot drive (for example TERM=dumb)."""
    while True:
        print(f"\n{verb} {sandbox.name}")
        for index, text in model.rows():
            if index is None:
                print(f"\n  {text}")
            else:
                item = model.items[index]
                print(f"    {index + 1}. {text} - {item['help']}")
        print()
        print_summary(model, base_image)
        try:
            answer = (
                input(
                    "Toggle an option by number, type 'yes' to confirm, or press Enter to cancel: "
                )
                .strip()
                .lower()
            )
        except (EOFError, KeyboardInterrupt):
            return None
        if answer == "yes":
            return model.plan
        if answer in {"", "no", "cancel", "q"}:
            return None
        if not answer.isdecimal() or not 1 <= int(answer) <= len(model.items):
            print("Enter an option number, 'yes', or 'cancel'.")
            continue
        if not model.toggle(int(answer) - 1):
            print(model.message)


def creation_choices(sandbox, model, base_image, verb="Create"):
    """Show a Checklist; verb heads the screens. Return the confirmed plan or None."""
    if curses_available():
        return run(sandbox.name, model, base_image, verb)
    return line_creation_choices(sandbox, model, base_image, verb)


def review_selection(sandbox, model, base_image, verb, scripted):
    if not scripted:
        return creation_choices(sandbox, model, base_image, verb)
    print(f"{verb} {sandbox.name}")
    print_summary(model, base_image)
    return model.plan


def curses_available():
    """Return True when stdin/stdout are a terminal that curses can drive."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    if os.environ.get("TERM", "") in {"", "dumb", "unknown"}:
        return False
    try:
        import curses

        curses.setupterm(fd=sys.stdout.fileno())
    except Exception:  # noqa: BLE001 - missing curses or terminfo means plain prompts.
        return False
    return True


def run(title, model, base_image, verb="Create"):
    """Show the checklist and review screens for a Checklist; return the confirmed plan or None.
    verb heads the screens."""
    import curses

    os.environ.setdefault(
        "ESCDELAY", "25"
    )  # Make Esc respond without ncurses' 1s wait.
    try:
        return curses.wrapper(
            lambda screen: _Screen(screen, title, model, base_image, verb).loop()
        )
    except KeyboardInterrupt:
        return None


class _Screen:
    HELP_CHECKLIST = "Up/Down move   Space toggle   Enter review   q cancel"
    HELP_REVIEW = "Enter or y confirm   b or Esc back   Up/Down scroll   q cancel"

    def __init__(self, screen, title, model, base_image, verb="Create"):
        import curses

        self.curses = curses
        self.screen = screen
        self.title = title
        self.model = model
        self.base_image = base_image
        self.verb = verb
        self.scroll = 0
        self.encoding = locale.getpreferredencoding(False)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        try:
            curses.use_default_colors()
        except curses.error:
            pass
        screen.keypad(True)

    def loop(self):
        while True:
            if not self.checklist():
                return None
            result = self.review()
            if result is not None:
                return result or None

    # Drawing helpers -------------------------------------------------------

    def put(self, y, text, attr=0):
        height, width = self.screen.getmaxyx()
        if not 0 <= y < height or width < 2:
            return
        text = text.encode(self.encoding, "replace").decode(self.encoding, "replace")
        try:
            self.screen.addnstr(y, 0, text, width - 1, attr)
        except self.curses.error:
            pass

    def frame(self, heading, body, help_text, status=""):
        """Draw a heading, a scrolled body of (text, attr) rows, and a footer."""
        curses = self.curses
        self.screen.erase()
        height, _ = self.screen.getmaxyx()
        self.put(0, heading, curses.A_BOLD)
        footer = [status, help_text]
        visible = max(1, height - 2 - len(footer))
        self.scroll = max(0, min(self.scroll, max(0, len(body) - visible)))
        for offset, (text, attr) in enumerate(
            body[self.scroll : self.scroll + visible]
        ):
            self.put(2 + offset, text, attr)
        self.put(height - 2, status, curses.A_BOLD if status else 0)
        self.put(height - 1, help_text, curses.A_DIM)
        self.screen.refresh()
        return visible

    def key(self):
        """Read a key; a bare Esc is 27, and unrecognized escape sequences are ignored (None)."""
        key = self.screen.getch()
        if key != 27:
            return key
        self.screen.nodelay(True)
        try:
            trailing = False
            while self.screen.getch() != -1:
                trailing = True
        finally:
            self.screen.nodelay(False)
        return None if trailing else 27

    # Screens ---------------------------------------------------------------

    def checklist(self):
        """Return True to continue to review, False to cancel."""
        curses = self.curses
        model = self.model
        self.scroll = 0
        while True:
            body, cursor_row = [], 0
            for index, text in model.rows():
                if index is None:
                    body.append((text, curses.A_BOLD))
                    continue
                if index == model.cursor:
                    cursor_row = len(body)
                    body.append(("> " + text, curses.A_REVERSE))
                else:
                    body.append(("  " + text, 0))
            current = model.items[model.cursor] if model.items else None
            status = model.message or (
                current.get("help", "") if current else "No optional modules found."
            )
            height, _ = self.screen.getmaxyx()
            visible = max(1, height - 4)
            if cursor_row < self.scroll:
                # Keep a group heading visible when scrolling up onto its first item.
                heading_above = (
                    cursor_row > 0 and body[cursor_row - 1][1] == curses.A_BOLD
                )
                self.scroll = cursor_row - 1 if heading_above else cursor_row
            elif cursor_row >= self.scroll + visible:
                self.scroll = cursor_row - visible + 1
            self.frame(
                f"{self.verb} {self.title}: choose optional modules",
                body,
                self.HELP_CHECKLIST,
                status,
            )
            key = self.key()
            if key in (curses.KEY_UP, ord("k")):
                model.move(-1)
            elif key in (curses.KEY_DOWN, ord("j")):
                model.move(1)
            elif key == curses.KEY_HOME:
                model.move(-len(model.items))
            elif key == curses.KEY_END:
                model.move(len(model.items))
            elif key == curses.KEY_PPAGE:
                model.move(-visible)
            elif key == curses.KEY_NPAGE:
                model.move(visible)
            elif key == ord(" ") and model.items:
                model.toggle()
            elif key in (curses.KEY_ENTER, 10, 13):
                return True
            elif key in (ord("q"), 27):
                return False

    def review(self):
        """Return the plan to create, False to cancel, or None to go back."""
        curses = self.curses
        lines = self.model.summary(self.base_image)
        self.scroll = 0
        while True:
            width = self.screen.getmaxyx()[1] - 1
            body = [(line, 0) for line in wrapped_summary(lines, width)]
            visible = self.frame(
                f"Review {self.title}",
                body,
                self.HELP_REVIEW,
                f"{self.verb} this sandbox?",
            )
            key = self.key()
            if key in (curses.KEY_ENTER, 10, 13, ord("y")):
                return self.model.plan
            if key in (ord("b"), 27, curses.KEY_LEFT, curses.KEY_BACKSPACE, 127, 8):
                return None
            if key == ord("q"):
                return False
            if key in (curses.KEY_UP, ord("k")):
                self.scroll = max(0, self.scroll - 1)
            elif key in (curses.KEY_DOWN, ord("j")):
                self.scroll = min(max(0, len(body) - visible), self.scroll + 1)
