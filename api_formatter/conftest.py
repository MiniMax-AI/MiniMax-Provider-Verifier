"""Configure the shared provider client from M4 variables only."""
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest


def pytest_configure(config):
    defaults = {"MODEL": "MiniMax-M4"}
    if config.option.collectonly:
        defaults.update(BASE_URL="https://example.invalid", AUTH_TYPE="none")
    elif not os.getenv("M4_BASE_URL") or (
        os.getenv("M4_AUTH_TYPE", "bearer").strip().lower() == "bearer" and not os.getenv("M4_API_KEY")
    ):
        raise pytest.UsageError("Set M4_BASE_URL and M4_API_KEY (or M4_AUTH_TYPE=none).")

    if os.getenv("M4_EXTRA_HEADERS"):
        try:
            headers = json.loads(os.environ["M4_EXTRA_HEADERS"])
        except ValueError:
            raise pytest.UsageError("M4_EXTRA_HEADERS must be a JSON object") from None
        if not isinstance(headers, dict):
            raise pytest.UsageError("M4_EXTRA_HEADERS must be a JSON object")

    # The shared helpers read M3 settings at import time. Never inherit an M3
    # endpoint, key or routing header when an M4 setting is absent.
    env = pytest.MonkeyPatch()
    config.add_cleanup(env.undo)
    for name in ("BASE_URL", "API_KEY", "AUTH_TYPE", "MODEL", "MODEL_MINI", "EXTRA_HEADERS",
                 "MAX_TOKENS", "SKIP_REASONING_SPLIT"):
        value = os.getenv(f"M4_{name}") or defaults.get(name)
        if value is None:
            env.delenv(f"M3_{name}", raising=False)
        else:
            env.setenv(f"M3_{name}", value)
    import helpers

    worker = getattr(config, "workerinput", {}).get("workerid", "main")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    default = Path(helpers.__file__).parent / "logs" / f"m4_{stamp}_{worker}.jsonl"
    helpers.RUN_LOG_PATH = Path(os.environ.get("M4_RUN_LOG") or default).expanduser().resolve()
    helpers.RUN_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
