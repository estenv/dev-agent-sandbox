"""Trusted-host creation option discovery and deterministic planning.

discover() validates every definition; make_plan() only resolves, snapshots, and merges.
This module does not execute hooks or contact Podman. Plans are JSON serializable.
"""

import json
import re
from copy import deepcopy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FOLDER = Path(__file__).with_name("creation_options")
ID = re.compile(r"^[a-z][a-z0-9-]*$")
SEED_MODES = ("create-if-missing", "json-merge")
INSTALL_KEYS = ("command", "timeout")
HOST_MCP_KEYS = ("command", "tools", "env")
SEED_KEYS = ("source", "target", "mode", "skip_if_exists")


def _strict_json(text, where):
    """Parse JSON, rejecting duplicate object keys."""

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"{where}: duplicate JSON key {key!r}")
            result[key] = value
        return result

    try:
        return json.loads(text, object_pairs_hook=unique_object)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{where}: invalid JSON: {exc}") from exc


def _module_asset(option_dir, relative_path, name, label):
    if (
        not isinstance(relative_path, str)
        or not relative_path
        or Path(relative_path).is_absolute()
    ):
        raise ValueError(f"{name}: invalid {label} path {relative_path!r}")
    base = option_dir.resolve()
    asset = (base / relative_path).resolve()
    try:
        asset.relative_to(base)
    except ValueError as exc:
        raise ValueError(f"{name}: {label} escapes module directory") from exc
    if not asset.is_file():
        raise ValueError(f"{name}: missing {label} file {relative_path!r}")
    return str(asset)


def default_option_folders(extra_folders=()):
    """Return built-in, auto-discovered optional, and explicit option folders."""
    folders = [DEFAULT_FOLDER]
    folders += [
        folder
        for folder in (ROOT / "company/options", ROOT / "local/options")
        if folder.is_dir()
    ]
    for folder in map(Path, extra_folders):
        if not folder.is_dir():
            raise ValueError(f"Option folder does not exist: {folder}")
        folders.append(folder)
    unique = {}
    for folder in folders:
        unique.setdefault(folder.resolve(), folder)
    return list(unique.values())


def _validate_install(install, name, option_dir):
    if not isinstance(install, dict):
        raise ValueError(f"{name}: install must be an object")
    unknown = sorted(set(install) - set(INSTALL_KEYS))
    if unknown:
        raise ValueError(
            f"{name}: unknown install keys {', '.join(unknown)} (allowed: {', '.join(INSTALL_KEYS)})"
        )
    if "command" not in install:
        if not (option_dir / "install").is_file():
            raise ValueError(
                f"{name}: install needs a command or an install file in the module directory"
            )
        install["script"] = str((option_dir / "install").resolve())
    else:
        command = install["command"]
        if (
            isinstance(command, list)
            and command
            and all(isinstance(line, str) for line in command)
        ):
            install["command"] = command = "\n".join(command)
        if not isinstance(command, str) or not command:
            raise ValueError(
                f"{name}: install command must be a non-empty string or array of lines"
            )
    if type(install.get("timeout")) is not int or install["timeout"] <= 0:
        raise ValueError(f"{name}: install timeout must be a positive integer")


def _validate_seed_files(seeds, name, asset):
    if not isinstance(seeds, list) or not seeds:
        raise ValueError(f"{name}: seed_files must be a non-empty array")
    for entry in seeds:
        if not isinstance(entry, dict) or set(entry) - set(SEED_KEYS):
            raise ValueError(f"{name}: invalid seed_files entry")
        entry["source"] = asset(entry.get("source"), "seed file")
        content = Path(entry["source"]).read_text(encoding="utf-8")
        if not isinstance(entry.get("target"), str) or not entry["target"]:
            raise ValueError(f"{name}: seed_files target must be a non-empty string")
        mode = entry.get("mode")
        if mode not in SEED_MODES:
            raise ValueError(f"{name}: invalid seed_files mode {mode!r}")
        if "skip_if_exists" in entry:
            if mode != "create-if-missing":
                raise ValueError(
                    f"{name}: skip_if_exists is only valid with create-if-missing"
                )
            siblings = entry["skip_if_exists"]
            if not isinstance(siblings, list) or not all(
                isinstance(item, str) and item for item in siblings
            ):
                raise ValueError(f"{name}: invalid skip_if_exists list")
        if mode == "json-merge" and not isinstance(
            _strict_json(content, f"{name} seed_files"), dict
        ):
            raise ValueError(
                f"{name}: json-merge seed_files content must be a JSON object"
            )


def _valid_env(env):
    return isinstance(env, dict) and all(
        isinstance(key, str)
        and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key)
        and isinstance(value, str)
        for key, value in env.items()
    )


def _validate_host_mcp(servers, name):
    if not isinstance(servers, dict) or not servers:
        raise ValueError(f"{name}: host_mcp must be a non-empty object")
    for server, value in servers.items():
        if (
            not ID.fullmatch(server)
            or not isinstance(value, dict)
            or set(value) - set(HOST_MCP_KEYS)
        ):
            raise ValueError(
                f"{name}: invalid host_mcp server {server!r} (allowed keys: {', '.join(HOST_MCP_KEYS)})"
            )
        for key in ("command", "tools"):
            items = value.get(key)
            if (
                not isinstance(items, list)
                or not items
                or not all(isinstance(item, str) and item for item in items)
            ):
                raise ValueError(
                    f"{name}: host_mcp {server} needs {key} as a list of non-empty strings"
                )
        if "*" in value["tools"] and len(value["tools"]) > 1:
            raise ValueError(
                f'{name}: host_mcp {server} tools must be ["*"] or a list of tool names'
            )
        if not _valid_env(value.get("env", {})):
            raise ValueError(f"{name}: invalid host_mcp {server} environment mapping")


def _validate_policy(fragment, name):
    if not isinstance(fragment, dict) or set(fragment) - {
        "network_policies",
        "filesystem_policy",
    }:
        raise ValueError(
            f"{name}: policy must be an object with network_policies and/or filesystem_policy"
        )
    network = fragment.get("network_policies", {})
    if not isinstance(network, dict):
        raise ValueError(f"{name}: network_policies must be an object")
    for rule, value in network.items():
        binaries = value.get("binaries") if isinstance(value, dict) else None
        has_endpoints = isinstance(value, dict) and "endpoints" in value
        valid_full = has_endpoints and isinstance(value.get("endpoints"), list)
        valid_extend = (
            not has_endpoints
            and isinstance(value, dict)
            and set(value) == {"binaries"}
            and bool(binaries)
        )
        if (
            not rule
            or not isinstance(binaries, list)
            or not (valid_full or valid_extend)
        ):
            raise ValueError(f"{name}: invalid network policy rule {rule!r}")
    filesystem = fragment.get("filesystem_policy", {})
    if not isinstance(filesystem, dict) or set(filesystem) - {
        "read_only",
        "read_write",
    }:
        raise ValueError(f"{name}: invalid filesystem policy fragment")
    for key, paths in filesystem.items():
        if not isinstance(paths, list) or not all(
            isinstance(path, str) and path.startswith("/") for path in paths
        ):
            raise ValueError(f"{name}: {key} must be an array of absolute paths")


def _validate(data, path):
    """Validate one definition in place, resolving module-local asset paths."""
    name = data.get("id")
    if not isinstance(name, str) or not ID.fullmatch(name):
        raise ValueError(f"{path}: invalid option ID {name!r}")
    allowed = {
        "id",
        "label",
        "help",
        "depends",
        "default",
        "order",
        "group",
        "forward_ports",
        "serve",
        "env",
        "policy",
        "install",
        "seed_files",
        "host_mcp",
    }
    unknown = data.keys() - allowed
    if unknown:
        raise ValueError(f"{name}: unknown option keys {', '.join(sorted(unknown))}")

    def asset(relative_path, label):
        return _module_asset(path.parent, relative_path, name, label)

    for key in ("label", "help"):
        if not isinstance(data.get(key), str) or not data[key]:
            raise ValueError(f"{name}: missing {key}")
    depends = data.get("depends", [])
    if not isinstance(depends, list) or not all(
        isinstance(x, str) and ID.fullmatch(x) for x in depends
    ):
        raise ValueError(f"{name}: invalid depends")
    data.setdefault("default", False)
    if type(data["default"]) is not bool:
        raise ValueError(f"{name}: default must be a boolean")
    if "order" in data and type(data["order"]) is not int:
        raise ValueError(f"{name}: order must be an integer")
    if "group" in data and (
        not isinstance(data["group"], str) or not data["group"].strip()
    ):
        raise ValueError(f"{name}: group must be a non-empty string")
    ports = data.get("forward_ports", [])
    if not isinstance(ports, list) or not all(
        type(port) is int and 1 <= port <= 65535 for port in ports
    ):
        raise ValueError(
            f"{name}: forward_ports must be a list of port integers (1-65535)"
        )
    serve = data.get("serve")
    if "serve" in data and (
        not isinstance(serve, dict)
        or set(serve) - {"wait_for_pairing"} != {"command", "port"}
        or not isinstance(serve.get("wait_for_pairing", False), bool)
        or not isinstance(serve["command"], list)
        or not serve["command"]
        or not all(isinstance(arg, str) and arg for arg in serve["command"])
        or type(serve["port"]) is not int
        or not 1 <= serve["port"] <= 65535
    ):
        raise ValueError(
            f'{name}: serve must be {{"command": [non-empty strings], "port": 1-65535}} with optional boolean wait_for_pairing'
        )
    if not _valid_env(data.get("env", {})):
        raise ValueError(f"{name}: invalid environment mapping")
    if "host_mcp" in data:
        _validate_host_mcp(data["host_mcp"], name)
    if "policy" in data:
        _validate_policy(data["policy"], name)
    if "install" in data:
        _validate_install(data["install"], name, path.parent)
    if "seed_files" in data:
        _validate_seed_files(data["seed_files"], name, asset)
    if (path.parent / "Dockerfile").is_file():
        data["image_layer"] = {"context": str(path.parent.resolve())}
    return name


def discover(extra_folders=()):
    """Load and validate <id>/option.json module directories."""
    found = {}
    for folder in default_option_folders(extra_folders):
        for path in sorted(folder.glob("*/option.json")):
            data = _strict_json(path.read_text(encoding="utf-8"), path)
            if not isinstance(data, dict):
                raise ValueError(f"{path}: expected an object")
            name = _validate(data, path)
            if name in found:
                raise ValueError(f"Duplicate option ID: {name}")
            found[name] = data
    ordered = dict(
        sorted(
            found.items(),
            key=lambda item: (
                item[1].get("order") is None,
                item[1].get("order", 0),
                item[0],
            ),
        )
    )
    for name in ordered:
        resolve(ordered, [name])
    return ordered


def resolve(definitions, selected):
    """Return dependency-first IDs, checking the entire selected graph."""
    result, visiting, done = [], [], set()

    def visit(name, parent=None):
        if name not in definitions:
            raise ValueError(f"{parent or 'Selection'} requires missing option {name}")
        if name in visiting:
            raise ValueError(
                "Option dependency cycle: "
                + " -> ".join(visiting[visiting.index(name) :] + [name])
            )
        if name in done:
            return
        visiting.append(name)
        for dep in definitions[name].get("depends", []):
            visit(dep, name)
        visiting.pop()
        done.add(name)
        result.append(name)

    for name in selected:
        visit(name)
    return result


def _reviewed_json(path):
    """Load a reviewed policy mapping, rejecting duplicate object keys."""
    result = _strict_json(path.read_text(encoding="utf-8"), path)
    if not isinstance(result, dict):
        raise ValueError(f"{path}: expected a policy mapping")
    return result


def compose_policy(definitions, ordered):
    """Merge validated fragments onto the baseline; conflicting rules fail closed."""
    policy = _reviewed_json(ROOT / "policy/public-packages.json")
    for name in ordered:
        fragment = definitions[name].get("policy", {})
        for rule, value in fragment.get("network_policies", {}).items():
            _merge_rule(policy["network_policies"], rule, value, name)
        for key, paths in fragment.get("filesystem_policy", {}).items():
            policy["filesystem_policy"][key] = list(
                dict.fromkeys(policy["filesystem_policy"][key] + paths)
            )
    return policy


def _merge_rule(network, rule, value, name):
    current = network.get(rule)
    if current is None:
        if "endpoints" not in value:
            raise ValueError(
                f"{name}: network policy {rule} must define endpoints (no existing rule to extend)"
            )
        network[rule] = deepcopy(value)
    elif set(value) == {"binaries"} or (
        set(value) == set(current) == {"endpoints", "binaries"}
        and value["endpoints"] == current["endpoints"]
    ):
        for binary in value["binaries"]:
            if binary not in current["binaries"]:
                current["binaries"].append(deepcopy(binary))
    elif current != value:
        raise ValueError(f"{name}: conflicting network policy {rule}")


def _inline_assets(option):
    """Inline module-local install scripts and seed sources so later host edits cannot change the plan."""
    install = option.get("install", {})
    if "script" in install:
        install["command"] = Path(install.pop("script")).read_text(encoding="utf-8")
    for entry in option.get("seed_files", []):
        if "source" in entry:
            entry["content"] = Path(entry.pop("source")).read_text(encoding="utf-8")
    return option


def forward_ports(options):
    """Collect standalone and server ports once in dependency order."""
    ports = []
    for option in options:
        ports.extend(option.get("forward_ports", []))
        if "serve" in option:
            ports.append(option["serve"]["port"])
    return list(dict.fromkeys(ports))


def describe_host_mcp(options):
    """One line per server that the options start on the host."""
    return [
        f"{name}: {' '.join(server['command'])} (tools: {'all' if server['tools'] == ['*'] else ', '.join(server['tools'])})"
        for option in options
        for name, server in (option.get("host_mcp") or {}).items()
    ]


def make_plan(definitions, selected, custom_image=None):
    """Plan discovered (already validated) definitions; the result is JSON serializable."""
    selected = list(dict.fromkeys(selected))
    unknown = [name for name in selected if name not in definitions]
    if unknown:
        raise ValueError(
            f"Unknown option(s): {', '.join(unknown)}. Valid options: {', '.join(definitions)}"
        )
    ordered = resolve(definitions, selected)
    env_sources, server_sources = {}, {}
    for name in ordered:
        for key, value in definitions[name].get("env", {}).items():
            owner, previous = env_sources.setdefault(key, (name, value))
            if value != previous:
                raise ValueError(
                    f"{name}: conflicting environment variable {key} with {owner}"
                )
        for server in definitions[name].get("host_mcp", {}):
            owner = server_sources.setdefault(server, name)
            if owner != name:
                raise ValueError(
                    f"{name}: host MCP server {server} is already defined by {owner}"
                )
    options = [_inline_assets(deepcopy(definitions[name])) for name in ordered]
    return {
        "selected": selected,
        "custom_image": custom_image,
        "options": options,
        "policy": compose_policy(definitions, ordered),
    }


def snapshot(plan):
    """Keep setup markers for policy upgrades without storing scripts or seed contents."""
    saved = deepcopy(plan)
    for option in saved["options"]:
        option.pop("policy", None)  # The composed policy is the reference for drift.
        for key in ("install", "seed_files", "image_layer"):
            if key in option:
                option[key] = True
    return saved


NON_POLICY_KEYS = ("install", "seed_files", "image_layer", "env", "serve")


def policy_only(option):
    """True when an option (definition or plan snapshot) can be applied by the host,
    so `sandbox upgrade policy` can add or remove it without rebuilding the sandbox."""
    return not any(option.get(key) for key in NON_POLICY_KEYS)


def _comparable(key, item):
    # The gateway can supply the default REST protocol on endpoints.
    if key == "endpoints" and isinstance(item, dict):
        return {"protocol": "rest", **item}
    return item


def _grants(reference, live):
    """Return grants present only on the second side of the comparison."""
    reference_rules = reference.get("network_policies") or {}
    live_rules = live.get("network_policies") or {}
    added, changed = {}, {}
    for rule, value in live_rules.items():
        base = reference_rules.get(rule)
        if base is None:
            added[rule] = value
            continue
        extra = {}
        for key in ("endpoints", "binaries"):
            known = [_comparable(key, item) for item in base.get(key, [])]
            extra[key] = [
                item
                for item in value.get(key, [])
                if _comparable(key, item) not in known
            ]
        if extra["endpoints"] or extra["binaries"]:
            changed[rule] = {"rule": value, **extra}
    filesystem = {}
    for key in ("read_only", "read_write"):
        known = (reference.get("filesystem_policy") or {}).get(key, [])
        paths = [
            path
            for path in (live.get("filesystem_policy") or {}).get(key, [])
            if path not in known
        ]
        if paths:
            filesystem[key] = paths
    return {"added": added, "changed": changed, "filesystem": filesystem}


def policy_drift(reference, live):
    """Separate live additions from reference grants missing on the gateway."""
    grants = _grants(reference, live)
    if grants["changed"]:
        grants["reserved"] = list(reference.get("network_policies") or {})
    restrictions = _grants(live, reference)
    return {
        **grants,
        "removed": list(restrictions["added"]),
        "restrictions": restrictions if any(restrictions.values()) else {},
    }


def has_drift(drift):
    return any(drift.values())


def drift_fragment(drift):
    """A module `policy` fragment granting what the drift would lose.

    A changed rule is kept whole under a new name: a module cannot redefine a rule
    that the baseline or another module already defines."""
    network = dict(drift["added"])
    reserved = set(drift.get("reserved", ())) | set(drift["changed"])
    for rule, change in drift["changed"].items():
        name = f"{rule}_local"
        suffix = 2
        while name in reserved or name in network:
            name = f"{rule}_local_{suffix}"
            suffix += 1
        network[name] = change["rule"]
    fragment = {}
    if network:
        fragment["network_policies"] = network
    if drift["filesystem"]:
        fragment["filesystem_policy"] = drift["filesystem"]
    return {"policy": fragment}


def _endpoint(endpoint):
    if not isinstance(endpoint, dict):
        return str(endpoint)
    text = str(endpoint.get("host", "?"))
    if "port" in endpoint:
        text += f":{endpoint['port']}"
    text += str(endpoint.get("path", ""))
    details = [str(endpoint["access"])] if "access" in endpoint else []
    for rule in endpoint.get("rules") or []:
        if not isinstance(rule, dict):
            details.append(str(rule))
            continue
        for action, match in rule.items():
            if isinstance(match, dict):
                fields = [
                    str(match[key])
                    for key in ("method", "path", "access")
                    if key in match
                ]
                details.append(" ".join([action, *fields]))
            else:
                details.append(f"{action}={match}")
    return f"{text} [{', '.join(details)}]" if details else text


def describe_drift(drift, *, change_label="additions"):
    """One line per rule or filesystem key in a drift."""
    if not drift:
        return []
    lines = []
    for rule, value in drift["added"].items():
        lines.append(
            f"rule {rule}: {', '.join(map(_endpoint, value.get('endpoints', []))) or 'no endpoints'}"
        )
    for rule, change in drift["changed"].items():
        parts = [_endpoint(item) for item in change["endpoints"]]
        parts += [
            f"binary {item.get('path') if isinstance(item, dict) else item}"
            for item in change["binaries"]
        ]
        lines.append(f"rule {rule} {change_label}: {', '.join(parts)}")
    for key, paths in drift["filesystem"].items():
        lines.append(f"filesystem {key}: {', '.join(paths)}")
    return lines
