"""Run one stage of the light policy checks against the synthetic workload."""

import json
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent

# The synthetic image has curl installed at each executable path in probes.tsv.
# Launch all processes before waiting, preserving fixture order and actual curl PIDs.
WORKLOAD = """
import json, subprocess, sys, tempfile
from pathlib import Path

with tempfile.TemporaryDirectory() as directory:
    jobs = []
    for i, (exe, method, url, data) in enumerate(json.loads(sys.argv[1])):
        body = Path(directory) / str(i)
        args = [exe, '--silent', '--proto', '=https', '--max-redirs', '0',
                '--connect-timeout', '5', '--max-time', '20', '-X', method,
                '-o', body, '-w', '%{http_code}']
        if data == 'empty':
            args.extend(['--data-binary', ''])
        elif data != '-':
            args.extend(['-H', 'Content-Type: application/json', '--data-binary', data])
        jobs.append((subprocess.Popen([*args, url], stdout=subprocess.PIPE), body))

    results = []
    for process, body in jobs:
        status = process.communicate()[0].decode()
        content = ''
        if status == '403' and body.exists():
            with body.open('rb') as stream:
                content = stream.read(4096).decode(errors='replace')
        results.append([process.pid, process.returncode, status, content])
    print(json.dumps(results))
"""


class Probe(NamedTuple):
    stage: str
    case: str
    expect: str
    exe: str
    method: str
    url: str
    data: str


DENIAL = re.compile(
    r"\[[^]]+\] \[sandbox\] \[OCSF *\] \[ocsf\] NET:OPEN \[\w+\] DENIED "
    r"(\S+)\(([0-9]+)\) -> ([^: ]+):443(?: |$)"
)


def snapshot(box):
    logs = box.cli(
        "logs",
        "-n",
        "500",
        "--source",
        "sandbox",
        "--",
        box.id,
        capture=True,
        check=False,
    )
    if logs.returncode:
        return None
    return Counter(line for line in logs.stdout.splitlines() if DENIAL.match(line))


def classify(probe, response, denials):
    pid, rc, status, body = response
    host = urlsplit(probe.url).hostname
    if rc == 0 and re.fullmatch(r"2[0-9]{2}", status):
        return "allowed"
    if status == "403":
        try:
            error = json.loads(body)
        except ValueError:
            return None
        expected = {
            "error": "policy_denied",
            "layer": "l7",
            "binary": probe.exe,
            "host": host,
            "method": probe.method,
        }
        if isinstance(error, dict) and expected.items() <= error.items():
            return "deny-l7"
    if status == "000" and (probe.exe, str(pid), host) in denials:
        return "deny-net"
    return None


def run_stage(box, stage):
    started = time.monotonic()
    rows = (HERE / "synthetic/probes.tsv").read_text().splitlines()
    probes = [Probe(*row.split("\t")) for row in rows if row.startswith(stage + "\t")]
    if not probes:
        raise ValueError(f"No probes for {stage}")
    requests = json.dumps([p[3:] for p in probes])
    before = snapshot(box)
    result = box.cli(
        "sandbox",
        "exec",
        "-n",
        box.id,
        "--timeout",
        "180",
        "--no-tty",
        "--no-login-shell",
        "--",
        "python3",
        "-c",
        WORKLOAD,
        requests,
        stdin=subprocess.DEVNULL,
        capture=True,
        check=False,
    )
    try:
        responses = json.loads(result.stdout)
        if result.returncode or len(responses) != len(probes):
            raise ValueError
    except ValueError:
        print(f"{stage} probe execution failed: {result.stderr}", file=sys.stderr)
        return 2

    # Gateway flushes can lag. Compare complete records including their timestamps
    # as opaque keys so rolling log windows and clock offsets cannot revive old events.
    deadline = time.monotonic() + 15
    denials = set()
    pending = {i for i, response in enumerate(responses) if response[2] == "000"}
    while pending and before is not None:
        current = snapshot(box)
        if current is not None:
            denials.update(
                match.groups()
                for line in current - before
                if (match := DENIAL.match(line))
            )
            pending = {
                i for i in pending if not classify(probes[i], responses[i], denials)
            }
        if not pending or time.monotonic() >= deadline:
            break
        time.sleep(1)

    failed = ambiguous = False
    for p, response in zip(probes, responses):
        observed = classify(p, response, denials)
        if observed is None:
            ambiguous = True
            observed = f"unrecognized(rc={response[1]},status={response[2]})"
            print(
                f"Infrastructure failure or ambiguous result in case {p.case}",
                file=sys.stderr,
            )
        elif observed != ("allowed" if p.expect == "allow" else p.expect):
            failed = True
            print(
                f"Policy check failed in case {p.case}: expected {p.expect}, observed {observed}",
                file=sys.stderr,
            )
        print(
            f"{stage:<8} {p.case:<16} {p.exe:<48} {p.method:<4} {p.url:<62} {p.expect:<9} -> {observed}"
        )
    print(f"{stage} stage: {time.monotonic() - started:.1f}s")
    return 1 if failed else 2 if ambiguous else 0


if __name__ == "__main__":
    sys.path.insert(0, str(HERE.parents[1] / "scripts"))
    import state

    sandbox = state.select_sandbox(state.state_root(), sys.argv[1])
    sys.exit(run_stage(sandbox, sys.argv[2]))
