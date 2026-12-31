#!/usr/bin/env python3
"""Apply snapshotted seed_files entries inside the sandbox (sent to python3 -c by sandbox.py)."""

import json
import os
import re
import sys
import tempfile
from pathlib import Path

VAR_PATTERN = re.compile(
    r"\$\{([A-Za-z_][A-Za-z_0-9]*)(:-([^}]*))?\}|\$([A-Za-z_][A-Za-z_0-9]*)"
)


def expand_path(expr):
    def replace(match):
        if match.group(4):
            name = match.group(4)
            value = os.environ.get(name, "")
            if not value:
                raise ValueError(
                    f"Environment variable {name} is unset or empty for {expr!r}"
                )
            return value
        name, has_default, default = match.group(1), match.group(2), match.group(3)
        value = os.environ.get(name, "")
        if value:
            return value
        if has_default is not None:
            return expand_vars(default)
        raise ValueError(f"Environment variable {name} is unset or empty for {expr!r}")

    def expand_vars(text):
        return VAR_PATTERN.sub(replace, text)

    expanded = expand_vars(expr)
    if expanded.startswith("~/"):
        home = os.environ.get("HOME", "")
        if not home:
            raise ValueError(f"HOME is unset for {expr!r}")
        expanded = home + expanded[1:]
    if not expanded.startswith("/"):
        raise ValueError(f"Expanded seed path must be absolute: {expanded!r}")
    return Path(expanded)


def deep_setdefault(target_obj, defaults_obj):
    changed = False
    for key, default_val in defaults_obj.items():
        if key not in target_obj:
            target_obj[key] = default_val
            changed = True
        elif (
            isinstance(target_obj[key], dict)
            and isinstance(default_val, dict)
            and deep_setdefault(target_obj[key], default_val)
        ):
            changed = True
    return changed


def write_atomic(path, text, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def apply_entry(entry):
    mode = entry["mode"]
    target = expand_path(entry["target"])
    if mode == "create-if-missing":
        if os.path.lexists(target):
            return
        for sibling in entry.get("skip_if_exists", ()):
            if os.path.lexists(expand_path(sibling)):
                return
        write_atomic(target, entry["content"], 0o600)
    elif mode == "json-merge":
        if target.is_symlink():
            print(f"Skipping JSON merge for symlink {target}", file=sys.stderr)
            return
        defaults = json.loads(entry["content"])
        if not isinstance(defaults, dict):
            raise ValueError(f"{target}: default content must be a JSON object")
        if os.path.lexists(target):
            try:
                existing = json.loads(target.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise ValueError(f"{target}: invalid JSON: {exc}") from exc
            if not isinstance(existing, dict):
                raise ValueError(f"{target}: expected a JSON object")
            if not deep_setdefault(existing, defaults):
                return
            existing_mode = target.stat().st_mode & 0o777
            write_atomic(target, json.dumps(existing, indent=2) + "\n", existing_mode)
        else:
            write_atomic(target, json.dumps(defaults, indent=2) + "\n", 0o600)
    else:
        raise ValueError(f"Unknown seed mode: {mode!r}")


def main():
    os.umask(0o077)
    entries = json.loads(sys.argv[1])
    for entry in entries:
        apply_entry(entry)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as exc:
        sys.exit(f"seed-files: {exc}")
