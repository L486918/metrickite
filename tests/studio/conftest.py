"""Keep optional Studio imports out of Core-only test collection."""

from importlib.util import find_spec

if any(find_spec(name) is None for name in ("fastapi", "aiosqlite", "pydantic_ai")):
    collect_ignore_glob = ["test_*.py"]
