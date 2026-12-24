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
