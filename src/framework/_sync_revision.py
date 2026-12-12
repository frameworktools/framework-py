"""Revision files shared by Cloud package and data registry sync."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from framework._files import write_text
from framework.errors import FrameworkError


def read_lock(path: Path, server: str) -> dict[str, Any]:
    """Only a missing lock means this project has never pulled."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise FrameworkError(f"Cannot read {path.name}. Pull again before pushing.") from error
    if (
        not isinstance(data, dict)
        or data.get("schema", 1) != 1
        or not isinstance(data.get("revision"), str)
        or not data["revision"]
        or data.get("server", server) != server
    ):
        raise FrameworkError(f"No usable revision for this server in {path.name}. Pull again.")
    return data


def write_revision(
    path: Path, revision: str, server: str, *, packages_hash: str | None = None
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "schema": 1,
        "revision": revision,
        "server": server,
        "updated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if packages_hash is not None:
        data["packages_hash"] = packages_hash
    write_text(path, json.dumps(data, indent=2) + "\n")
