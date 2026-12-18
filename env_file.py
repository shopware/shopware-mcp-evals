"""The repository's `.env`, loaded into the process environment.

Its own module because two entry points need it and one of them, `python -m
ucp`, cannot import mcp_client for it: mcp_client imports ucp.
"""

import os
from pathlib import Path

BASE = Path(__file__).resolve().parent


def load_env(base: Path | None = None) -> None:
    """Set every `KEY=value` of `<base>/.env` that the environment does not set already.

    An exported variable wins, so a CI step or a shell can override the file.
    """
    env_file = (base or BASE) / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip())
