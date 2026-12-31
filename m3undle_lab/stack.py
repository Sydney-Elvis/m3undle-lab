"""Restarting M3Undle with other settings or an empty database, for the suites that need to."""

from __future__ import annotations

import os
from collections.abc import Mapping

from agent import common as lab_common, registry
from agent.container import wait_up

from m3undle_lab.commands import CONTAINER_NAME, HOST_OVERRIDE


def restart(base_url: str, environment: Mapping[str, str | None] | None = None, *, empty_database: bool = False) -> None:
    """Recreate the container with these compose variables and wait for it.

    They are set for this process only, where compose prefers them over the runtime .env. A run that is killed
    therefore leaves nothing behind. None goes back to the value in .env, or the default in the compose file.
    """
    for name, value in (environment or {}).items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    if empty_database:
        lab_common.run(
            lab_common.compose_command("down", "--remove-orphans", extra_compose_files=[HOST_OVERRIDE]), check=False,
        )
        registry.get_database_plugin().reset()
    lab_common.compose_up(extra_compose_files=[HOST_OVERRIDE])
    if not wait_up(base_url, CONTAINER_NAME, health_paths=("/livez", "/health")):
        raise RuntimeError("M3Undle did not become healthy after the restart")


def current_environment(*names: str) -> dict[str, str | None]:
    """What to give `restart()` later to put these variables back."""
    return {name: os.environ.get(name) for name in names}
