"""The check before an upload: a file in a private folder needs confirmation.

Uploads are always the user's explicit choice, so the check never refuses
outright. Any source in a private folder (``is_private_path()``) is listed
with a warning. An interactive session asks before uploading. A
session with no terminal (scripts, CI, notebooks run by agents) raises an
error unless ``include_private=True`` is passed.

Some sources need the same confirmation for another reason, given as text: in a
project with ``security: sensitive: true``, every notebook and every in-memory
object (``sensitive_reasons()``), and in any project, a notebook whose code names
private data (``notebook_private_reads()``).
"""

from __future__ import annotations

import json
import re
import sys
import warnings
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from framework._paths import in_root
from framework.errors import FrameworkError, FrameworkWarning

# macOS resolves /tmp, /var, and /etc to /private/..., which the user did not name
_SYSTEM_PREFIX = "/private/"


def is_private_folder_name(name: str) -> bool:
    """Whether a folder name marks it private: ``private`` or ``..._private``, in any case."""
    lowered = name.lower()
    return lowered == "private" or lowered.endswith("_private")


def private_directories(root: Path | None = None) -> list[Path]:
    """The folders the settings' ``directories`` mark private by key
    (``outputs_private_tables``), resolved. Keys that also say public are left out."""
    from framework.project import find_settings_file
    from framework.settings import settings_read

    found = find_settings_file(root)
    if found is None:
        return []
    root = found.parent
    try:
        directories = settings_read(found).get("directories")
    except FrameworkError:
        return []
    if not isinstance(directories, dict):
        return []
    return [
        in_root(value, root).resolve()
        for key, value in directories.items()
        if isinstance(value, str)
        and value
        and "private" in str(key).lower()
        and "public" not in str(key).lower()
    ]


def private_catalog_paths(root: Path | None = None) -> list[Path]:
    """The files the catalog marks ``private: true``, resolved."""
    from framework.catalog import _lookup, catalog_names
    from framework.project import find_settings_file
    from framework.settings import settings_read

    found = find_settings_file(root)
    if found is None:
        return []
    try:
        data = settings_read(found).get("data")
    except FrameworkError:
        return []
    paths = []
    for name in catalog_names(data):
        entry = _lookup(name, data)
        if (
            isinstance(entry, dict)
            and entry.get("private") is True
            and isinstance(entry.get("path"), str)
            and entry["path"]
        ):
            paths.append(in_root(entry["path"], found.parent).resolve())
    return paths


def _project_root() -> Path | None:
    from framework.project import find_settings_file

    found = find_settings_file()
    return found.parent.resolve() if found is not None else None


def is_private_path(
    path: Path, private_dirs: Sequence[Path] | None = None, root: Path | None = None
) -> bool:
    """Whether ``path`` is in a private folder.

    Inside the project, a folder below the root whose name contains private,
    confidential, or sensitive counts (``has_private_segment()``), as the catalog and
    the audit read it. Elsewhere, one of its folders must be named ``private`` or end in
    ``_private``, in any letter case. A folder the settings mark private
    (``private_directories()``) always counts. macOS's ``/private/`` system prefix does
    not. A folder's own name counts when ``path`` is a folder. File names never count.
    """
    from framework._paths import has_private_segment

    resolved = path.expanduser().resolve()
    dirs = private_directories() if private_dirs is None else private_dirs
    if any(resolved == folder or folder in resolved.parents for folder in dirs):
        return True
    root = root if root is not None else _project_root()
    folder = resolved if resolved.is_dir() else resolved.parent
    if root is not None and folder.is_relative_to(root):
        return has_private_segment(folder.relative_to(root))
    full = resolved.as_posix()
    if full.startswith(_SYSTEM_PREFIX):
        full = full[len(_SYSTEM_PREFIX) - 1 :]
    parts = full.split("/")
    folders = parts if resolved.is_dir() else parts[:-1]
    return any(is_private_folder_name(part) for part in folders)


def is_private_data(path: Path, root: Path | None) -> bool:
    """Whether a data file is private: a folder below the project root named like private,
    confidential, or sensitive, or, for a file outside the project, "private" anywhere in
    its full path (as the publish check reads paths)."""
    from framework._paths import has_private_segment

    full = path.expanduser().resolve()
    if root is not None:
        try:
            return has_private_segment(full.parent.relative_to(root.resolve()))
        except ValueError:
            pass
    return is_private_path(full)


# Private data read in this session ------------------------------------------------------

_private_reads: list[str] = []


def note_private_read(name: str) -> None:
    """Remember that this session read private data, named as the caller gave it."""
    if name not in _private_reads:
        _private_reads.append(name)


def private_reads() -> list[str]:
    """The private data this session has read, in order."""
    return list(_private_reads)


def forget_private_reads() -> None:
    _private_reads.clear()


def private_read_note() -> str:
    """In a sensitive project that read private data this session, the names read, as
    "inputs.x, inputs/y.csv, and 2 more"; otherwise ""."""
    if not _private_reads or not project_is_sensitive():
        return ""
    shown = ", ".join(_private_reads[:3])
    if len(_private_reads) > 3:
        shown += f", and {len(_private_reads) - 3} more"
    return shown


def warn_public_save(path: Path, public: bool) -> None:
    """Warn when a public output is saved in a sensitive project after private data was
    read in this session: the output may have been made from it."""
    shown = private_read_note() if public else ""
    if not shown:
        return
    warnings.warn(
        f"Saved {path.name} as public, and this session read private data ({shown}). "
        "Check that it holds only aggregated or de-identified results before sharing it.",
        FrameworkWarning,
        stacklevel=3,
    )


def include_private_arg(include_private: bool, allow_private: bool | None) -> bool:
    """``include_private``, honoring the deprecated ``allow_private`` name."""
    if allow_private is None:
        return include_private
    warnings.warn(
        "allow_private is deprecated; use include_private instead.",
        DeprecationWarning,
        stacklevel=3,
    )
    return include_private or allow_private


def confirm_private_upload(
    paths: Iterable[Path], include_private: bool, reasons: Sequence[str] = ()
) -> None:
    """Warn about private paths among ``paths``, and the other ``reasons``, and ask
    before uploading. One question covers them all.

    Raises:
        FrameworkError: When there is no terminal to ask on and ``include_private`` is
            False, or when the user declines.
    """
    if include_private:
        return
    dirs = private_directories()
    root = _project_root()
    marked = set(private_catalog_paths())
    flagged = [
        p for p in paths if is_private_path(p, dirs, root) or p.expanduser().resolve() in marked
    ]
    if not flagged and not reasons:
        return
    if flagged:
        shown = "".join(f"\n  {p}" for p in flagged[:5])
        if len(flagged) > 5:
            shown += f"\n  ... and {len(flagged) - 5} more"
        print(
            f"Warning: {len(flagged)} file(s) to upload are in private folders:{shown}",
            file=sys.stderr,
        )
    for reason in reasons:
        print(f"Warning: {reason}", file=sys.stderr)
    if not sys.stdin.isatty():
        what = "files from private folders" if flagged else "this"
        raise FrameworkError(
            f"Not uploading {what} without confirmation. "
            "Review it, then pass include_private=True to upload it."
        )
    # As R asks: "them" when only paths are flagged
    question = "Upload anyway?" if reasons else "Upload them anyway?"
    answer = input(f"{question} [y/N] ").strip().lower()
    if answer not in ("y", "yes"):
        raise FrameworkError("Cancelled. Nothing was uploaded.")


def settings_sensitive(settings: Any) -> bool:
    """Whether settings describe a project that holds sensitive data.

    ``project_type: project_sensitive`` always counts: projects of that type made before
    Framework 2 have no ``security:`` block. Otherwise ``security: sensitive:`` decides
    when it is set, and without it the privacy-sensitive layout (an ``inputs_private_*``
    or ``outputs_private_*`` folder) counts. The rule is R's ``.fw_settings_sensitive()``.
    """
    if not isinstance(settings, dict):
        return False
    if settings.get("project_type") == "project_sensitive":
        return True
    security = settings.get("security")
    flag = security.get("sensitive") if isinstance(security, dict) else None
    if flag is not None:
        return flag is True
    directories = settings.get("directories")
    keys = directories if isinstance(directories, dict) else {}
    return any(re.match(r"^(inputs|outputs)_private_", str(key)) for key in keys)


def spec_sensitive(spec: Any) -> bool:
    """``settings_sensitive()`` for a spec, whose type is ``type``."""
    if not isinstance(spec, dict):
        return False
    return settings_sensitive(
        {
            "project_type": spec.get("type"),
            "security": spec.get("security"),
            "directories": spec.get("directories"),
        }
    )


def sensitive_mismatch(settings: Any) -> str | None:
    """Why the settings and the project type disagree about sensitive data, or None.

    A ``project_sensitive`` project with ``security: sensitive: false``, or with no
    ``security:`` block at all, which ``upgrade()`` adds.
    """
    if not isinstance(settings, dict) or settings.get("project_type") != "project_sensitive":
        return None
    security = settings.get("security")
    flag = security.get("sensitive") if isinstance(security, dict) else None
    if flag is True:
        return None
    if flag is None:
        return (
            "project_type is project_sensitive but settings have no security: block. "
            "Framework treats the project as sensitive; run framework.upgrade() to add "
            "security: sensitive: true."
        )
    return (
        "project_type is project_sensitive but security: sensitive: is false. "
        "Framework treats the project as sensitive because of its type."
    )


def project_is_sensitive() -> bool:
    """Whether the current project holds sensitive data (``settings_sensitive()``)."""
    from framework.project import find_settings_file
    from framework.settings import settings_read

    found = find_settings_file()
    if found is None:
        return False
    try:
        return settings_sensitive(settings_read(found))
    except FrameworkError:
        return False


def sensitive_reasons(what: str) -> list[str]:
    """The reason to confirm publishing ``what`` (a notebook, an object) in a sensitive
    project, or none."""
    if not project_is_sensitive():
        return []
    return [
        f"This project holds sensitive data (security: sensitive: true, or type "
        f"project_sensitive), and {what} can "
        "show it. Check that it holds only results that may be shared."
    ]


# A quoted string in R or Python code, without f-string or raw-string prefixes
_STRING = re.compile(r""""((?:[^"\\\n]|\\.)*)"|'((?:[^'\\\n]|\\.)*)'""")
# A catalog name: dot-separated words
_CATALOG_NAME = re.compile(r"[A-Za-z0-9_]+(\.[A-Za-z0-9_-]+)+")


def _notebook_code(path: Path) -> str:
    """The code of a ``.qmd``, ``.Rmd``, or ``.ipynb`` file. A Quarto file is read whole:
    prose rarely quotes a path, and chunk options may name data too."""
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix.lower() != ".ipynb":
        return text
    try:
        cells = json.loads(text).get("cells") or []
    except (ValueError, AttributeError):
        return ""
    code: list[str] = []
    for cell in cells:
        if isinstance(cell, dict) and cell.get("cell_type") == "code":
            source = cell.get("source", "")
            code.append("".join(source) if isinstance(source, list) else str(source))
    return "\n".join(code)


def _private_catalog_names() -> set[str]:
    """Catalog names whose files are in private folders or marked ``private: true``."""
    from framework.catalog import catalog_names, data_info

    try:
        from framework.settings import settings_read

        data: Any = settings_read().get("data")
        names = catalog_names(data) if data else []
    except FrameworkError:
        return set()
    private = set()
    for name in names:
        try:
            if data_info(name).private:
                private.add(name)
        except FrameworkError:
            continue
    return private


def _private_path_string(value: str, root: Path | None, dirs: Sequence[Path]) -> bool:
    """Whether a string is a path with a private folder part, or under a private folder
    from the settings. The last part counts as a folder only when it has no extension, so
    a file named ``01-private-notes.qmd`` doesn't count."""
    if "/" not in value and "\\" not in value:
        return False
    parts = re.split(r"[/\\]", value)
    last = parts[-1]
    folders = parts[:-1] if "." in last else parts
    if any(is_private_folder_name(part) for part in folders):
        return True
    if not dirs or root is None:
        return False
    try:
        candidate = in_root(value, root).resolve()
    except (OSError, ValueError):
        return False
    return any(candidate == folder or folder in candidate.parents for folder in dirs)


def notebook_private_reads(path: Path) -> list[str]:
    """The strings in a notebook's code that name private data, in order, once each.

    A string counts when it is a path with a private folder part
    (``"inputs/private/raw/ids.csv"``, ``"outputs_private/x.csv"``) or under a folder the
    settings mark private, or when it is a data catalog name whose file is private. Other
    strings, such as settings keys or ``"private|public"``, never count. This is a quick
    text check, not an analysis: data reached any other way is not found.
    """
    from framework.project import find_settings_file

    found_settings = find_settings_file()
    root = found_settings.parent if found_settings is not None else None
    dirs = private_directories(root) if root is not None else []
    try:
        code = _notebook_code(path)
    except OSError:
        return []
    strings = [a or b for a, b in _STRING.findall(code)]
    catalog: set[str] | None = None
    found: list[str] = []
    for value in dict.fromkeys(strings):
        if not value or len(value) > 500 or value in found:
            continue
        if _private_path_string(value, root, dirs):
            found.append(value)
            continue
        if _CATALOG_NAME.fullmatch(value):
            if catalog is None:
                catalog = _private_catalog_names()
            if value in catalog:
                found.append(value)
    return found


def notebook_reasons(path: Path) -> list[str]:
    """Why publishing the notebook at ``path`` needs confirmation, or none."""
    reasons = sensitive_reasons(f"the rendered notebook {path.name}")
    reads = notebook_private_reads(path)
    if reads:
        shown = ", ".join(reads[:3]) + (f", and {len(reads) - 3} more" if len(reads) > 3 else "")
        reasons.append(f"{path.name} reads private data: {shown}.")
    return reasons
