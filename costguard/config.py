"""Load a local .env file into the environment (variables already set always win).

Called by the CLI, the web app and the demo scripts so provider keys in .env work outside Compose.
Set COSTGUARD_NO_DOTENV=1 to skip it (the test suite does, so tests never call real providers).
"""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env(path: Path | None = None) -> list[str]:
    """Return the names of the variables it set."""
    if os.environ.get("COSTGUARD_NO_DOTENV") == "1":
        return []
    path = path or Path(os.environ.get("COSTGUARD_ENV_FILE", ROOT / ".env"))
    if not path.is_file():
        return []
    loaded = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.removeprefix("export ").partition("=")
        name, value = name.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if name.isidentifier() and name not in os.environ:
            os.environ[name] = value
            loaded.append(name)
    return loaded
