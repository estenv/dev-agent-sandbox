"""CPU and memory limits for a sandbox, within what its Podman host has."""

import creation_menu
import state

# Leaves room for the gateway and the system beside the sandbox.
MEMORY_SHARE = 0.85


def host_totals():
    """CPUs and GiB of memory of the Podman host, which is the machine where one is used."""
    cpus, memory = state.run(
        "podman",
        "info",
        "--format",
        "{{.Host.CPUs}}\t{{.Host.MemTotal}}",
        capture=True,
        timeout=10,
    ).stdout.split()
    return int(cpus), int(memory) / 2**30


def choose(args, saved):
    """Each limit comes from its flag, the saved choice, a prompt, or the default, in that order."""
    cpus, memory = host_totals()
    most_memory = max(1, int(memory))
    default_memory = min(
        most_memory, max(1, int(memory * MEMORY_SHARE), min(4, most_memory))
    )
    scripted = bool(args.options) or args.no_defaults or not creation_menu.interactive()
    chosen = {}
    for key, flag, value, label, default, most in (
        ("cpus", "--cpus", args.cpus, "CPUs", cpus, cpus),
        (
            "memory_gib",
            "--memory",
            args.memory,
            "Memory in GiB",
            default_memory,
            most_memory,
        ),
    ):
        if value is not None:
            if not 1 <= value <= most:
                raise ValueError(f"{flag} must be between 1 and {most}.")
        elif key in saved:
            value = min(saved[key], most)
        elif scripted:
            value = default
        else:
            while value is None:
                answer = input(f"{label} [{default}]: ").strip() or str(default)
                if answer.isdecimal() and 1 <= int(answer) <= most:
                    value = int(answer)
                else:
                    print(f"Enter a whole number from 1 to {most}.")
        chosen[key] = value
    print(f"Limits: {chosen['cpus']} CPUs, {chosen['memory_gib']} GiB memory")
    return chosen
