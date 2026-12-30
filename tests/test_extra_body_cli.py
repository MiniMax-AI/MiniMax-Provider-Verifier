import os
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]


class ExtraBodyCliTest(unittest.TestCase):
    def test_malformed_extra_body_is_a_usage_error(self):
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(
            filter(None, (str(ROOT), os.environ.get("PYTHONPATH")))
        ))
        commands = (
            ["verify.py", "unused.jsonl", "--model", "test-model",
             "--base-url", "http://127.0.0.1:1/v1", "--api-key", "test-key"],
            ["scripts/batch_verify.py", "unused.jsonl",
             "--provider-file", "unused-provider.json"],
        )
        for command in commands:
            with self.subTest(script=command[0]):
                result = subprocess.run(
                    [sys.executable, *command, "--extra-body", "{"],
                    cwd=ROOT, env=env, capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("Invalid JSON for --extra-body", result.stderr)

    def test_missing_judge_api_key_prompts_immediately_for_judge_suites(self):
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"JUDGE_API_KEY", "JUDGE_MODEL", "JUDGE_BASE_URL"}
        }
        env["PYTHONPATH"] = os.pathsep.join(
            filter(None, (str(ROOT), os.environ.get("PYTHONPATH")))
        )
        commands = (
            ["verify.py", "cases", "--model", "MiniMax-M4",
             "--base-url", "http://127.0.0.1:1/v1", "--api-key", "test-key"],
            ["scripts/batch_verify.py", "cases",
             "--provider-file", "unused-provider.json"],
        )
        for command in commands:
            with self.subTest(script=command[0]):
                result = subprocess.run(
                    [sys.executable, *command],
                    cwd=ROOT, env=env, capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("JUDGE_API_KEY is required", result.stderr)

    def test_non_object_extra_body_and_malformed_extra_headers_are_usage_errors(self):
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(
            filter(None, (str(ROOT), os.environ.get("PYTHONPATH")))
        ))
        for bad_body in ("[]", '"str"', "123"):
            for cmd in (
                ["verify.py", "unused.jsonl", "--model", "test-model",
                 "--base-url", "http://127.0.0.1:1/v1", "--api-key", "test-key",
                 "--extra-body", bad_body],
                ["scripts/batch_verify.py", "unused.jsonl",
                 "--provider-file", "unused-provider.json",
                 "--extra-body", bad_body],
            ):
                res = subprocess.run(
                    [sys.executable, *cmd],
                    cwd=ROOT, env=env, capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(res.returncode, 2, res.stderr)
                self.assertIn("--extra-body must be a JSON object", res.stderr)

        for bad_headers, expected_msg in (("{", "Invalid JSON for --extra-headers"), ("[]", "--extra-headers must be a JSON object")):
            res = subprocess.run(
                [sys.executable, "verify.py", "unused.jsonl", "--model", "test-model",
                 "--base-url", "http://127.0.0.1:1/v1", "--api-key", "test-key",
                 "--extra-headers", bad_headers],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(res.returncode, 2, res.stderr)
            self.assertIn(expected_msg, res.stderr)
