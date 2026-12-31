import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import light_probes as probes
import live

REQUEST = probes.Probe(
    "test", "network", "deny-net", "/bin/curl", "GET", "https://example.org/", "-"
)
DENIED = (42, 7, "000", "")


class ClassificationTests(unittest.TestCase):
    def test_policy_body_must_identify_request(self):
        body = {
            "error": "policy_denied",
            "layer": "l7",
            "binary": REQUEST.exe,
            "host": "example.org",
            "method": "GET",
        }

        def classify(content):
            return probes.classify(REQUEST, (42, 0, "403", content), set())

        self.assertEqual(classify(json.dumps(body)), "deny-l7")
        for content in (
            "Forbidden",
            '{"error":',
            '["policy_denied"]',
            '{"message":"Forbidden"}',
            *(json.dumps({**body, key: "wrong"}) for key in body),
        ):
            with self.subTest(content=content):
                self.assertIsNone(classify(content))

    def test_connection_denial_requires_same_executable_pid_and_host(self):
        match = (REQUEST.exe, "42", "example.org")
        self.assertEqual(probes.classify(REQUEST, DENIED, {match}), "deny-net")
        for record in [
            ("/bin/other", "42", "example.org"),
            (REQUEST.exe, "43", "example.org"),
            (REQUEST.exe, "42", "other.example"),
        ]:
            with self.subTest(record=record):
                self.assertIsNone(probes.classify(REQUEST, DENIED, {record}))


class StageTests(unittest.TestCase):
    def run_stage(self, responses, logs):
        snapshots = iter(logs)

        def cli(command, *args, **kwargs):
            output = next(snapshots) if command == "logs" else json.dumps(responses)
            return subprocess.CompletedProcess([], 0, output, "")

        rows = "\n".join(
            "\t".join(REQUEST._replace(case=str(i))) for i in range(len(responses))
        )
        with (
            patch.object(Path, "read_text", return_value=rows),
            patch.object(probes, "time") as clock,
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            clock.monotonic.side_effect = range(0, 100, 8)
            return probes.run_stage(Mock(id="light", cli=cli), "test")

    def test_old_record_cannot_explain_new_failure(self):
        old = "[old] [sandbox] [OCSF ] [ocsf] NET:OPEN [TCP] DENIED /bin/curl(42) -> example.org:443"
        self.assertEqual(self.run_stage([DENIED], [old, old, old]), 2)
        delayed = old.replace("[old]", "[new]")
        self.assertEqual(self.run_stage([DENIED], [old, old, delayed]), 0)

    def test_policy_failure_takes_priority_over_ambiguity(self):
        ambiguous = (43, 0, "403", "Forbidden")
        violation = (42, 0, "200", "")
        for responses in ([ambiguous, violation], [violation, ambiguous]):
            self.assertEqual(self.run_stage(responses, [""]), 1)


class LiveTests(unittest.TestCase):
    def test_suite_exit_codes(self):
        cases = [
            ([], [0], 0),
            (["light"], [1], 1),
            (["light"], [2], 2),
            (["modules"], [2], 1),
            (["full"], [2, 1] + [0] * (len(live.SUITES) - 2), 1),
            (["full"], [2] + [0] * (len(live.SUITES) - 1), 2),
        ]
        for argv, codes, expected in cases:
            results = iter(codes)

            def run(args, results=results, **kwargs):
                if args[0] == "script":
                    return subprocess.CompletedProcess(args, 0, "util-linux")
                return subprocess.CompletedProcess(args, next(results))

            with (
                self.subTest(argv=argv, codes=codes),
                patch.object(live.shutil, "which", return_value="/usr/bin/tool"),
                patch.object(live.sandbox, "check_prerequisites"),
                patch.object(live.subprocess, "run", run),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(live.main(argv), expected)
