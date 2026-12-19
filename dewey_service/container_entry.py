"""Container foreground entrypoint for Dewey."""

from __future__ import annotations

import os
from pathlib import Path


def _required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is required")
    return value


def _required_absolute_file(name: str) -> Path:
    path = Path(_required_env(name))
    if not path.is_absolute():
        raise RuntimeError(f"{name} must be an absolute path")
    if not path.is_file():
        raise RuntimeError(f"{name} does not exist: {path}")
    return path


def main() -> None:
    """Run the foreground application directly without a fabricated CLI invocation."""
    import uvicorn

    _required_absolute_file("DEWEY_CONFIG")
    _required_absolute_file("TAPDB_CONFIG_PATH")
    uvicorn.run(
        "dewey_service.app:create_app",
        factory=True,
        host=_required_env("HOST"),
        port=int(_required_env("PORT")),
        proxy_headers=False,
    )


if __name__ == "__main__":
    main()
