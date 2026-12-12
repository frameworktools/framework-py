"""Cache dependencies: what ``cache_remember(depends_on=...)`` hashes into an entry's key.

Each dependency is one of:

- ``data``: a catalog name, hashed as its file (SHA-256, as data integrity hashes it).
- ``file``: a file path, relative to the project root (then the current folder).
- ``folder``: a folder path, hashed as the sorted list of its files' paths and hashes.
  Hidden files and folders and ``__pycache__`` are skipped.
- ``value``: any other value, hashed in this language only.

A string is always a reference (a catalog name, file, or folder) and must resolve, so a
misspelled name is an error rather than a silently hashed string. To hash a string value,
wrap it: ``{"rule": ">= 0"}``.

The entry's key is the SHA-256 of its dependencies' ``kind``, ``ref``, and ``hash``, one
line each, sorted. It is stored in framework.db's ``meta`` table under
``cache_depends:<name>``, as JSON with the key and the dependency list, so R can read and
write the same record.
"""

from __future__ import annotations

import hashlib
import json
import os
import pickle
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd

from framework import db
from framework.errors import DataNotFoundError, FrameworkError
from framework.integrity import file_hash
from framework.project import find_settings_file

META_PREFIX = "cache_depends:"
_SKIPPED_FOLDERS = frozenset({"__pycache__"})
_REFERENCES = ("data", "file", "folder")


@dataclass(frozen=True)
class Dependency:
    kind: str
    ref: str
    hash: str
    # A value's name in messages; not stored, since R and Python share the record
    label: str = field(default="", compare=False)

    def record(self) -> dict[str, str]:
        return {"kind": self.kind, "ref": self.ref, "hash": self.hash}

    def name(self) -> str:
        """What messages call this dependency: a dict entry's key, a reference's string,
        or ``dependency <n> (a value)``."""
        if self.label:
            return self.label
        if self.kind == "value":
            return f"dependency {self.ref.removeprefix('value ')} (a value)"
        return self.ref


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def folder_hash(folder: Path) -> str:
    """The SHA-256 of ``<path>\\t<file hash>\\n`` for every file below ``folder``, sorted by
    path (``/`` separators, relative to the folder)."""
    lines = []
    for current, folders, files in os.walk(folder):
        folders[:] = [f for f in folders if not f.startswith(".") and f not in _SKIPPED_FOLDERS]
        for name in files:
            if name.startswith("."):
                continue
            path = Path(current) / name
            lines.append(f"{path.relative_to(folder).as_posix()}\t{file_hash(path)}\n")
    return _sha256("".join(sorted(lines)).encode("utf-8"))


def value_hash(value: Any) -> str:
    """A value's hash. Only meaningful within one language."""
    if isinstance(value, pd.DataFrame | pd.Series):
        frame = value.to_frame() if isinstance(value, pd.Series) else value
        digest = hashlib.sha256()
        digest.update(json.dumps([str(c) for c in frame.columns]).encode("utf-8"))
        digest.update(json.dumps([str(t) for t in frame.dtypes]).encode("utf-8"))
        digest.update(pd.util.hash_pandas_object(frame, index=True).to_numpy().tobytes())
        return digest.hexdigest()
    try:
        text = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=True)
        return _sha256(f"json:{text}".encode())
    except (TypeError, ValueError):
        return _sha256(b"pickle:" + pickle.dumps(value, protocol=4))


def _root() -> Path | None:
    found = find_settings_file()
    return found.parent if found is not None else None


def _resolve_reference(ref: str) -> Dependency:
    from framework.catalog import data_info

    root = _root()
    candidate = Path(ref).expanduser()
    bases = [root] if root is not None else []
    if not candidate.is_absolute():
        for base in [*bases, Path.cwd()]:
            if (base / candidate).exists():
                candidate = base / candidate
                break
    if candidate.is_absolute() and candidate.is_dir():
        return Dependency("folder", ref, folder_hash(candidate))
    if candidate.is_absolute() and candidate.is_file():
        return Dependency("file", ref, file_hash(candidate))
    if "/" not in ref and "\\" not in ref:
        try:
            info = data_info(ref)
        except DataNotFoundError:
            info = None
        if info is not None and info.name is not None:
            if not info.path.is_file():
                raise FrameworkError(f"depends_on: the file for '{ref}' is missing: {info.path}")
            return Dependency("data", ref, file_hash(info.path))
    raise FrameworkError(
        f"depends_on: '{ref}' is not a catalog name, file, or folder. Strings name what the "
        'entry depends on; to hash a string value, wrap it, as in {"rule": ">= 0"}.'
    )


def resolve(depends_on: Any) -> list[Dependency]:
    """The dependencies of ``depends_on``: one item, or a list or tuple of items."""
    items = list(depends_on) if isinstance(depends_on, list | tuple) else [depends_on]
    return [
        _resolve_reference(item)
        if isinstance(item, str)
        else Dependency("value", f"value {position}", value_hash(item), _value_label(item))
        for position, item in enumerate(items, start=1)
    ]


def _value_label(value: Any) -> str:
    """A dict with one key is named by its key; other values by their position."""
    if isinstance(value, dict) and len(value) == 1:
        return str(next(iter(value)))
    return ""


def key(dependencies: list[Dependency]) -> str:
    lines = sorted(f"{d.kind}\t{d.ref}\t{d.hash}\n" for d in dependencies)
    return _sha256("".join(lines).encode("utf-8"))


def recorded(name: str) -> tuple[str, list[Dependency]] | None:
    """The key and dependencies stored for a cache entry, or None."""
    return decode(db.get_meta(META_PREFIX + name))


def decode(text: str | None) -> tuple[str, list[Dependency]] | None:
    if not text:
        return None
    try:
        data = json.loads(text)
        dependencies = [
            Dependency(str(item["kind"]), str(item["ref"]), str(item["hash"]))
            for item in data["dependencies"]
        ]
        return str(data["key"]), dependencies
    except (ValueError, KeyError, TypeError):
        return None


def record(
    connection: sqlite3.Connection, name: str, dependencies: list[Dependency] | None
) -> None:
    """Write metadata in the cache writer's transaction."""
    if dependencies is None:
        connection.execute("DELETE FROM meta WHERE key = ?", (META_PREFIX + name,))
        return
    document = {"key": key(dependencies), "dependencies": [d.record() for d in dependencies]}
    now = db.timestamp()
    connection.execute(
        "INSERT INTO meta (key, value, created_at, updated_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (META_PREFIX + name, json.dumps(document), now, now),
    )


def recheck(dependencies: list[Dependency]) -> tuple[list[Dependency], list[str]]:
    """The stored dependencies hashed again, and the references that changed.

    Values cannot be hashed again without the caller, so they keep their stored hash. A
    reference that no longer resolves counts as changed.
    """
    current: list[Dependency] = []
    changed: list[str] = []
    for dependency in dependencies:
        if dependency.kind not in _REFERENCES:
            current.append(dependency)
            continue
        try:
            fresh = _resolve_reference(dependency.ref)
        except FrameworkError:
            # A restored file must invalidate a fallback even if its bytes are identical.
            current.append(Dependency(dependency.kind, dependency.ref, "missing"))
            if dependency.hash != "missing":
                changed.append(dependency.name())
            continue
        current.append(fresh)
        if fresh.hash != dependency.hash:
            changed.append(dependency.name())
    return current, changed


def changed_between(old: list[Dependency], new: list[Dependency]) -> list[str]:
    """Names for what differs between two dependency lists, for messages."""
    before = {(d.kind, d.ref): d.hash for d in old}
    after = {(d.kind, d.ref): d.hash for d in new}
    names = [d.name() for d in new if before.get((d.kind, d.ref)) != d.hash]
    names += [d.name() for d in old if (d.kind, d.ref) not in after]
    return list(dict.fromkeys(names)) or ["the dependency list"]


def listing(names: list[str]) -> str:
    """``a``, ``a and b``, or ``a, b and c``."""
    if len(names) < 2:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"
