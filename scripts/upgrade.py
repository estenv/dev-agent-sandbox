"""Sandbox upgrades, rollback/finalization, and in-place policy refreshes."""

import json
import secrets
import shutil
import subprocess
import sys

import browser_bridge
import creation_menu
import creation_options
import forwarding
import gateway as gateway_ops
import host_login
import inventory
import limits
import mcp_relay
import state


def live_base_policy(sandbox):
    """The gateway's base policy, starting a stopped gateway; fails before any change if unreachable."""
    gateway, workload = inventory.observed_status(sandbox)
    if gateway == "running":
        return state.get_policy(sandbox)
    sandbox.gateway.start()
    try:
        return state.get_policy(sandbox)
    finally:
        if workload == "stopped":
            sandbox.gateway.stop()


def overlapping_grants(direct, pending, preserved=()):
    """Keep only direct changes that the selected policy would undo."""
    if not direct or not pending:
        return {}
    added, changed, filesystem = {}, {}, {}
    for key, paths in direct["filesystem"].items():
        missing = [path for path in paths if path in pending["filesystem"].get(key, [])]
        if missing:
            filesystem[key] = missing
    for name, rule in direct["added"].items():
        if name in pending["added"]:
            added[name] = rule
        elif name in pending["changed"]:
            changed[name] = pending["changed"][name]
    for name, change in direct["changed"].items():
        # drift_fragment preserves an extended rule in full under a new name.
        if change["rule"] in preserved:
            continue
        if name in pending["added"]:
            changed[name] = change
        elif name in pending["changed"]:
            remaining = {
                key: [
                    item
                    for item in change[key]
                    if item in pending["changed"][name][key]
                ]
                for key in ("endpoints", "binaries")
            }
            if any(remaining.values()):
                changed[name] = {"rule": change["rule"], **remaining}
    if not (added or changed or filesystem):
        return {}
    return {"added": added, "changed": changed, "filesystem": filesystem}


def confirm_policy_drift(sandbox, live, discard, selected=None):
    """Warn about policy changes applied directly to the gateway, which an upgrade drops,
    and print them as a module to keep them. Proceed only with discard or a confirmation."""
    reference = sandbox.record["creation_plan"]["policy"]
    drift = creation_options.policy_drift(reference, live)
    if not creation_options.has_drift(drift):
        return
    if selected is not None:
        pending = creation_options.policy_drift(selected, live)
        rules = selected.get("network_policies") or {}
        grants = overlapping_grants(drift, pending, rules.values())
        restrictions = overlapping_grants(
            drift["restrictions"], pending["restrictions"]
        )
        if not grants and not restrictions:
            return
        drift = {
            "added": {},
            "changed": {},
            "filesystem": {},
            **grants,
            "reserved": list(rules),
            "restrictions": restrictions,
        }
    print(
        f"{sandbox.name}'s gateway has policy changes that were applied to it directly:"
    )
    for line in creation_options.describe_drift(drift):
        print("  " + line)
    if drift["restrictions"]:
        print(
            "Restrictions the upgrade will undo (an additive module cannot preserve these):"
        )
        for line in creation_options.describe_drift(
            drift["restrictions"], change_label="removals"
        ):
            print("  " + line)
    print(
        "The upgrade resets the policy to what the sandbox's modules define, so these changes are lost."
    )
    fragment = creation_options.drift_fragment(drift)
    if fragment["policy"]:
        module = {
            "id": "local-policy",
            "label": "Local policy",
            "help": f"Policy kept from {sandbox.name}",
            **fragment,
        }
        print(
            "To keep the additional grants, save this as local/options/local-policy/option.json (see docs/creation-options.md),\n"
            f"then select local-policy in the upgrade or run {state.launcher()} upgrade policy --name {sandbox.name} --options local-policy:"
        )
        print(json.dumps(module, indent=2))
    if discard:
        return
    if creation_menu.interactive():
        if input(
            "Discard these policy changes and continue? [y/N] "
        ).strip().lower() in {"y", "yes"}:
            return
        raise ValueError("Cancelled; nothing was changed.")
    raise ValueError("Rerun with --discard-policy-changes to upgrade without them.")


def reselect(sandbox, args, definitions, custom_image, verb, notes=(), check=None):
    """Plan the sandbox's new selection: --options adds to the current selection (or, with
    --no-defaults, is the whole selection); else the checklist pre-filled with the current
    selection, where anything may be deselected; else (without a terminal) the current selection.
    notes follow the summary; check(plan) returns why a selection is not allowed, or None."""
    current = (sandbox.record.get("creation_plan") or {}).get("selected", [])
    dropped = [item for item in current if item not in definitions]
    if dropped:
        print(
            f"Warning: dropping options that are no longer available: {', '.join(dropped)}",
            file=sys.stderr,
        )
    kept = [item for item in current if item in definitions]
    model = creation_menu.selection_model(
        args, definitions, custom_image, kept, notes=notes, check=check
    )
    scripted = bool(args.options) or args.no_defaults or not creation_menu.interactive()
    return creation_menu.review_selection(
        sandbox, model, gateway_ops.BASE_IMAGE, verb, scripted
    )


def trial_hint(sandbox):
    if sandbox.record.get("removal_phase"):
        return inventory.removal_retry(sandbox)
    name = (
        sandbox.name.removesuffix(state.PREVIOUS)
        if sandbox.side == "previous"
        else sandbox.name
    )
    peer = state.find(
        sandbox.root, name if sandbox.side == "previous" else name + state.PREVIOUS
    )
    if peer and peer.record and peer.record.get("removal_phase"):
        return inventory.removal_retry(peer)
    return (
        f"Run {state.launcher()} upgrade finalize --name {name} "
        f"or {state.launcher()} upgrade revert --name {name}."
    )


def require_no_pending_upgrade(sandbox):
    if sandbox.side:
        raise ValueError(f"{sandbox.name} has a pending upgrade. {trial_hint(sandbox)}")


def retained_servers(sandbox, plan):
    available = {item["id"] for item in plan["options"] if item.get("serve")}
    return [name for name in sandbox.record.get("serving", []) if name in available]


def upgrade(args, root, ops, target=None):
    """Replace a sandbox with a new one built from current images and options, keeping its workspace,
    keyring, forwards, and browser setting. The old one stays, stopped, as NAME-previous until
    `upgrade finalize` deletes it or `upgrade revert` restores it."""
    old = target or state.select_sandbox(root, args.name)
    name = old.name
    require_no_pending_upgrade(old)
    if old.record.get("removal_phase") or not old.workload_id:
        raise ValueError(
            f"Only a created sandbox can be upgraded; check {state.launcher()} status {name}."
        )
    previous_name = state.validate_name(
        name + state.PREVIOUS, state.NAME_LIMIT + len(state.PREVIOUS)
    )
    if state.is_registered(root, previous_name):
        raise ValueError(
            f"Sandbox {previous_name!r} is registered. Remove it before upgrading {name}."
        )
    custom_image = args.image or (old.record.get("creation_plan") or {}).get(
        "custom_image"
    )
    ops.check_prerequisites()
    if custom_image:
        inventory.image_id(custom_image)
    try:
        with state.locked_state(old.path):
            state.check_owner(state.read_registry(root), old)
            old.load()
            live = live_base_policy(old)
        notes = [
            "",
            f"The upgrade stops {name} (open shells and editor sessions disconnect), copies its",
            f"workspace into a new sandbox, and keeps the old one as {previous_name} until",
            f"{state.launcher()} upgrade finalize --name {name}. Deselected modules lose their egress and environment;",
            "what they installed under /sandbox stays.",
        ]
        plan = reselect(
            old,
            args,
            creation_options.discover(args.option_dir),
            custom_image,
            "Upgrade",
            notes,
        )
        resources = (
            None
            if plan is None
            else limits.choose(args, old.record.get("resources", {}))
        )
    except EOFError:
        plan = None
    if plan is None:
        print("Upgrade cancelled.")
        return
    confirm_policy_drift(old, live, args.discard_policy_changes, plan["policy"])
    forwards = forwarding.normalize_forward_specs(
        args.forward, old.record.get("forward_ports", [])
    )

    new = state.Sandbox(root, secrets.token_hex(8), name)
    with ops.staging(root, new), state.locked_state(old.path):
        state.check_owner(state.read_registry(root), old)
        original = old.record
        old.load()
        if old.record != original or old.record.get("removal_phase"):
            raise ValueError(
                f"{name} changed during upgrade selection. Retry the upgrade."
            )
        if live_base_policy(old) != live:
            raise ValueError(
                f"The gateway policy of {name} changed during selection. Retry the upgrade."
            )
        ops.provision(
            new,
            plan,
            custom_image,
            forwards,
            previous=old,
            resources=resources,
            browser=(old.path / browser_bridge.ENABLED).exists(),
        )
        ops.stop(new)
        workload_state = inventory.observed_status(old)[1]
        if workload_state not in {"running", "stopped", "error", "completed"}:
            raise ValueError(
                f"Cannot determine whether {name} is running. Check its status."
            )
        state.record_attempt(root, new, old, restart=workload_state == "running")
        print(f"Stopping {name} to copy its workspace.")
        ops.stop(old)
        copy_workspace(old, new)
        ops.complete_setup(root, new, ops.start_workload(new), plan, old)
    host_login.connect(new)
    ops.resume_services(new)
    print(
        f"\n{name} is upgraded and running; the previous sandbox is kept, stopped, as {previous_name}."
    )
    print(
        f"Try it, then run {state.launcher()} upgrade finalize --name {name} to delete {previous_name} and its workspace, "
        f"or {state.launcher()} upgrade revert --name {name} to return to it (changes made in {name} since the upgrade are lost)."
    )


def copy_workspace(source, destination):
    import workspace_archive as transfer

    if source.workload_id == destination.workload_id:
        raise ValueError("Copy requires two different workspaces.")
    image = source.record.get("image_id")
    command = transfer.runner(image)
    volume = inventory.idle_workspace(source)
    transfer.write(command, image, inventory.idle_workspace(destination), source=volume)
    inventory.idle_workspace(source)
    inventory.idle_workspace(destination)
    print(f"Copied workspace of {source.name} to {destination.name}")


def pending_upgrade(root, sandbox):
    registry = state.read_registry(root)
    state.check_owner(registry, sandbox)
    boxes = {box.id: box for box in state.registered(root, registry)}
    for new, old in registry["upgrades"].items():
        if sandbox.id in (old, new):
            return boxes[old].load(), boxes[new].load()
    raise ValueError(f"{sandbox.name} has no pending upgrade.")


def verify_survivor(sandbox):
    if sandbox.record.get("removal_phase"):
        raise ValueError(inventory.removal_retry(sandbox))
    services, gateway = inventory.removal_services(sandbox)
    containers, runtime, workspace = inventory.workload_resources(
        sandbox, sandbox.workload_id
    )
    inventory.check_removal_state(sandbox, services, gateway, containers, runtime)
    if problem := inventory.resource_problem(
        sandbox, gateway, containers, runtime, workspace
    ):
        raise ValueError(
            f"Cannot verify the surviving workspace of {sandbox.name}: {problem}."
        )
    phase = (
        sandbox.metadata()["phase"]
        if gateway and gateway["State"]["Running"]
        else "Stopped"
    )
    running = {bool(container["State"]["Running"]) for container in containers}
    if phase not in {"Ready", "Stopped"} or running - {phase == "Ready"}:
        raise ValueError(
            f"Cannot verify the surviving workspace of {sandbox.name}: its phase is {phase} "
            f"with {'some' if True in running else 'no'} containers running. "
            f"Run {state.launcher()} start {sandbox.name}, then retry."
        )


def finish_upgrade(root, sandbox, *, revert, dry_run, ops, sync_host_ssh=None):
    previous, new = pending_upgrade(root, sandbox)
    discard, keep = (new, previous) if revert else (previous, new)
    if dry_run:
        verify_survivor(keep)
        print(f"{'Revert' if revert else 'Finalize'} preview for {new.name}")
        inventory.preview_removal(discard, True)
        if revert:
            print(
                f"Then rename {previous.name} to {new.name}, make it the default, and start it."
            )
        return
    with state.locked_state(previous.path), state.locked_state(new.path):
        pair = pending_upgrade(root, sandbox)
        if (pair[0].id, pair[1].id) != (previous.id, new.id):
            raise ValueError(f"The upgrade of {new.name} changed.")
        verify_survivor(keep.load())
        if revert:
            print(
                f"Removing upgraded sandbox {new.name}; changes made in it since the upgrade are lost."
            )
        else:
            print(f"Removing {previous.name} and permanently deleting its workspace.")

        def stop(box):
            ops.stop(box)
            verify_survivor(
                keep.load()
            )  # Stopping can take minutes; this is the last chance to keep both.

        inventory.remove(discard.load(), True, stop=stop, sync_host_ssh=sync_host_ssh)
        state.complete_upgrade(root, previous, new, revert=revert)
        shutil.rmtree(discard.path)
        if revert:
            keep.name = new.name
            ops.start(keep)
    if revert:
        ops.resume_services(keep)
    else:
        print(f"The upgrade of {new.name} is final.")


def upgrade_policy(args, sandbox):
    """Refresh grants in place while keeping every package that needs a rebuild fixed."""
    with state.locked_state(sandbox.path):
        state.check_owner(state.read_registry(sandbox.root), sandbox)
        sandbox.load()
        if inventory.observed_status(sandbox)[1] != "running":
            raise ValueError(f"Start {sandbox.name} before upgrading its policy.")
        live = state.get_policy(sandbox)
        current = sandbox.record["creation_plan"]
        definitions = creation_options.discover(args.option_dir)
        installed = {
            item["id"]: item
            for item in current["options"]
            if not creation_options.policy_only(item)
        }

        def check(plan):
            # Check both explicit selections and dependencies, including missing or reclassified packages.
            required = {
                item["id"]
                for item in plan["options"]
                if not creation_options.policy_only(item)
            }
            toggled = set(current["selected"]) ^ set(plan["selected"])
            changed = (installed.keys() ^ required) | (installed.keys() & toggled)
            if changed:
                return (
                    f"Use a full upgrade to change {', '.join(sorted(changed))}. "
                    f"Run {state.launcher()} upgrade --name {sandbox.name}."
                )

        notes = ["", "Only packages that need no rebuild can be toggled here."]
        try:
            plan = reselect(
                sandbox,
                args,
                definitions,
                current.get("custom_image"),
                "Upgrade policy of",
                notes,
                check,
            )
        except EOFError:
            plan = None
        if plan is None:
            print("Policy upgrade cancelled.")
            return
        confirm_policy_drift(
            sandbox, live, args.discard_policy_changes or args.dry_run, plan["policy"]
        )
        # Preserve the installed tools and serve definitions until the next rebuild.
        for index, item in enumerate(plan["options"]):
            if item["id"] in installed:
                saved = installed[item["id"]].copy()
                saved.pop("forward_ports", None)
                saved.pop("host_mcp", None)
                saved.update(
                    (key, item[key])
                    for key in ("forward_ports", "host_mcp")
                    if key in item
                )
                plan["options"][index] = saved
        drift = creation_options.policy_drift(plan["policy"], live)
        lines = [
            f"+ {line}"
            for line in creation_options.describe_drift(drift["restrictions"])
        ]
        lines.extend(
            f"- {line}"
            for line in creation_options.describe_drift(drift, change_label="removals")
        )
        after = set(forwarding.declared_forward_specs(sandbox, plan))
        active = forwarding.load_forwards(sandbox, read_only=True)
        before = {
            (entry.get("preferred_local") or entry["remote_port"], entry["remote_port"])
            for entry in active
            if entry["source"] == "declared"
        }
        manual = {
            (entry["local_port"], entry["remote_port"])
            for entry in active
            if entry["source"] == "manual"
        }
        stale = before - after
        # stop_forwards removes every declared binding for a remote.
        stop = {remote for _, remote in stale}
        missing = after - manual - {spec for spec in before if spec[1] not in stop}
        for sign, specs in (("-", stale), ("+", missing)):
            lines.extend(
                f"{sign} loopback {local} -> {remote}"
                for local, remote in sorted(specs)
            )
        servers = [
            set(creation_options.describe_host_mcp(options))
            for options in (current["options"], plan["options"])
        ]
        lines.extend(
            f"- host MCP server {line}" for line in sorted(servers[0] - servers[1])
        )
        lines.extend(
            f"+ host MCP server {line}" for line in sorted(servers[1] - servers[0])
        )
        print(
            "Changes to the live policy:"
            if lines
            else "The live policy already matches."
        )
        for line in lines:
            print("  " + line)
        if args.dry_run:
            return
        previous_servers = mcp_relay.servers(sandbox)
        with state.staged_policy(sandbox, plan["policy"]) as staged:
            if state.get_policy(sandbox) != live:
                raise ValueError(
                    f"The gateway policy of {sandbox.name} changed during selection. Retry the policy upgrade."
                )
            sandbox.cli("policy", "set", "--policy", staged, "--wait", "--", sandbox.id)
            sandbox.save(
                creation_plan=creation_options.snapshot(plan),
                serving=retained_servers(sandbox, plan),
            )
        # First, because the next step can fail and a retry would see no change.
        if mcp_relay.servers(sandbox) != previous_servers:
            mcp_relay.stop(sandbox)  # The next one has the new servers and tools.
        host_login.policy_changed(sandbox)
        print(f"{sandbox.name}'s policy now matches its modules.")
        # OpenShell applies filesystem rules only when the workload starts.
        if drift["filesystem"] or drift["restrictions"].get("filesystem"):
            print(
                f"Restart {sandbox.name} to apply the filesystem changes. Until then it keeps its previous access. "
                f"Run {state.launcher()} stop {sandbox.name}, then {state.launcher()} start {sandbox.name}."
            )
        try:
            if stop:
                forwarding.stop_forwards(sandbox, declared_remote=stop)
            for local, remote in sorted(missing):
                forwarding.start_forward(
                    sandbox, remote, preferred_local=local, source="declared"
                )
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise ValueError(
                f"Policy applied and saved, but forward reconciliation failed: {error} "
                f"Retry {state.launcher()} upgrade policy --name {sandbox.name} "
                "with the same options."
            ) from error


def upgrade_command(
    args, root, ops, *, target=None, start_machine=False, sync_host_ssh=None
):
    operation = args.operation
    if operation is None:
        ops.require_local_podman(start_machine=True)
        upgrade(args, root, ops, target)
        return
    sandbox = target or state.select_sandbox(root, args.name)
    if args.dry_run and operation != "policy":
        ops.require_local_podman(require_socket=False)
    else:
        ops.require_local_podman(start_machine=start_machine and not args.dry_run)
    if operation == "policy":
        resumed = False
        if not args.dry_run:
            with state.locked_state(sandbox.path):
                state.check_owner(state.read_registry(root), sandbox)
                resumed = ops.resume(sandbox.load())
        try:
            upgrade_policy(args, sandbox)
        finally:
            if resumed:
                ops.resume_services(sandbox)
        if not args.dry_run and not resumed:
            ops.resume_host_access(sandbox)
    else:
        finish_upgrade(
            root,
            sandbox,
            revert=operation == "revert",
            dry_run=args.dry_run,
            ops=ops,
            sync_host_ssh=sync_host_ssh,
        )
