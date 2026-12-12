"""Everything that syncs with Framework Cloud, in one call.

A project's packages, its skills, and its data registry. ``pull_all()`` lists every change
from Cloud, asks once, and applies each part; ``push_all()`` does the same in the other
direction. Each part keeps its own revision and lock file: ``.framework/setup.lock.json``
for packages, ``skills.lock.json`` for skills, and ``data.lock.json`` for the data
registry. ``pull_skills()`` / ``push_skills()`` and ``pull_data_registry()`` /
``push_data_registry()`` sync one part. R: ``pull_all()``, ``push_all()``; fw: ``fw pull``,
``fw push``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sys
import tomllib
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet

from framework._files import staged_file
from framework._sync_revision import read_lock, write_revision
from framework.errors import FrameworkError

_LOCK = ".framework/setup.lock.json"
# framework-py itself, and the packages Framework adds for a workflow's tools, are
# not part of the setup when unpinned: every project gets them.
_IMPLIED = {"framework-py", "ipykernel", "nbformat", "nbclient", "jupyterlab"}
_GITHUB = re.compile(
    r"^git\+https://github\.com/(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?(?:@(?P<ref>[^@#?\s]+))?$"
)


def _key(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _row(requirement: str) -> dict[str, Any] | None:
    """A pyproject.toml requirement as a setup package row, or None for one Cloud can't hold."""
    try:
        parsed = Requirement(requirement)
    except InvalidRequirement:
        return None
    if parsed.extras or parsed.marker:
        return None
    row: dict[str, Any] = {
        "name": parsed.name,
        "source": "pypi",
        "version": None,
        "auto_attach": False,
        "repo": None,
    }
    if parsed.url:
        github = _GITHUB.fullmatch(parsed.url)
        if github is None:
            return None
        row.update(source="github", repo=github["repo"])
        if github["ref"]:
            row["ref"] = github["ref"]
    elif parsed.specifier:
        # Preserve the author's constraint order in previews and on Cloud.
        row["version"] = "".join(requirement.strip()[len(parsed.name) :].split()).strip("()")
    return row


def _version(row: dict[str, Any]) -> str | None:
    """The version as a requirement writes it: Cloud's bare "2.2" means ==2.2."""
    version = row.get("version")
    if not version:
        return None
    return str(version) if re.match(r"^[<>=!~]", str(version)) else f"=={version}"


def _same(local: dict[str, Any], cloud: dict[str, Any]) -> bool:
    if (local.get("source") or "pypi") != (cloud.get("source") or "pypi"):
        return False
    if local.get("source") == "github":
        return local.get("repo") == cloud.get("repo") and (local.get("ref") or None) == (
            cloud.get("ref") or None
        )
    return SpecifierSet(_version(local) or "") == SpecifierSet(_version(cloud) or "")


def _describe(row: dict[str, Any]) -> str:
    if row.get("source") == "github":
        ref = f"@{row['ref']}" if row.get("ref") else ""
        return f"github {row.get('repo')}{ref}"
    return _version(row) or "any version"


def _local(root: Path, cloud: Collection[str]) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """The project's packages from pyproject.toml, by normalized name, and their requirements.

    framework-py and the workflow tool packages count only when ``cloud``, the normalized
    names of the setup's packages, lists them too, or when they are pinned.
    """
    from framework.packages import _pyproject

    try:
        config = tomllib.loads(_pyproject(root).read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as error:
        raise FrameworkError("Cannot sync packages from invalid pyproject.toml.") from error
    project = config.get("project")
    if (
        not isinstance(project, dict)
        or not isinstance(project.get("dynamic", []), list)
        or "dependencies" in project.get("dynamic", [])
    ):
        raise FrameworkError("Cannot sync a missing or dynamic project dependency list.")
    dependencies = project.get("dependencies", [])
    if not isinstance(dependencies, list) or not all(isinstance(d, str) for d in dependencies):
        raise FrameworkError("Invalid project.dependencies in pyproject.toml.")
    table = config
    for field in ("tool", "uv", "sources"):
        table = table.get(field, {})
        if not isinstance(table, dict):
            raise FrameworkError("Invalid tool.uv.sources in pyproject.toml.")
    sources = {_key(k) for k in table}
    for key in cloud:
        if key in sources:
            raise FrameworkError(f"Cannot sync {key} without losing its uv source.")
    rows: dict[str, dict[str, Any]] = {}
    requirements: dict[str, str] = {}
    for requirement in dependencies:
        row = _row(requirement)
        if row is None:
            # Never flatten conditional dependencies or disclose direct URLs in previews.
            name = re.match(r"[\w.-]+", requirement.strip())
            label = name.group() if name else "an invalid requirement"
            raise FrameworkError(
                f"Cannot sync {label} without losing its extras, environment marker or source. "
                "The package list was left unchanged."
            )
        key = _key(row["name"])
        if key in sources:
            raise FrameworkError(f"Cannot sync {row['name']} without losing its uv source.")
        if key in rows:
            raise FrameworkError(f"Cannot sync duplicate requirements for {key}.")
        implied = key in _IMPLIED and row["version"] is None and row["source"] == "pypi"
        if implied and key not in cloud:
            continue
        rows[key] = row
        requirements[key] = requirement
    return rows, requirements


def _other_language(language: str, function: str) -> FrameworkError | None:
    """An error for a project whose packages framework-py doesn't manage, such as an R one."""
    from framework.cloud import CloudError

    if language in ("python", "stata"):
        return None
    name = {"r": "an R"}.get(language, f"a {language}")
    package = "the framework R package's" if language == "r" else "its language package's"
    return CloudError(
        f"This is {name} project on Framework Cloud. Use {package} {function}() "
        f"or fw {function.split('_')[0]}. Nothing changed."
    )


def _connection(root: Path) -> tuple[str, str]:
    """The project's server and token, or CloudError when it has no token."""
    from framework.cloud import (
        PROJECT_NOT_LINKED,
        ProjectNotLinkedError,
        cloud_server,
        project_token,
    )

    token = project_token(root)
    if token is None:
        raise ProjectNotLinkedError(f"{PROJECT_NOT_LINKED} Nothing changed.")
    return cloud_server(scope="project", project_dir=root).url, token


def _unreachable(error: Exception) -> FrameworkError:
    from framework.cloud import CloudError, _MissingEndpointError

    if isinstance(error, _MissingEndpointError):
        return CloudError("This Framework Cloud server has no setup endpoint yet. Nothing changed.")
    reason = str(error).rstrip(".") or type(error).__name__
    return CloudError(f"Framework Cloud not reached ({reason}). Nothing changed.")


@contextmanager
def _quiet() -> Iterator[None]:
    """Hold back Framework's messages, as when pull_skills() only plans or applies."""
    from framework._log import logger

    level = logger.level
    logger.setLevel(logging.WARNING)
    try:
        yield
    finally:
        logger.setLevel(level)


def _ask(question: str, confirm: bool | None, function: str) -> bool:
    if confirm is not None:
        return confirm
    if not sys.stdin.isatty():
        raise FrameworkError(
            f"{function}() asks before changing anything. "
            "Without a console, pass confirm=True, or dry_run=True to only see the changes."
        )
    return input(f"{question} [y/n] ").strip().lower() in ("y", "yes")


def _project_name(root: Path) -> str:
    from framework.settings import settings_read

    try:
        name = settings_read(root / "settings.yml").get("project_name")
    except Exception:
        name = None
    return str(name) if name else root.resolve().name


def _skills_line(counts: dict[str, int]) -> str | None:
    labels = [
        ("added", "to add"),
        ("restored", "to restore"),
        ("updated", "to update"),
        ("replaced", "to replace (backed up)"),
        ("edited", "locally edited (kept)"),
        ("diverged", "diverged (not pulled)"),
        ("failed", "failed"),
        ("missing", "missing"),
        ("unavailable", "unavailable (kept)"),
        ("removed", "no longer in the project's setup (kept)"),
    ]
    parts = [f"{counts.get(key, 0)} {label}" for key, label in labels if counts.get(key)]
    return f"  {', '.join(parts)}" if parts else None


def _install(root: Path, requirements: list[str]) -> None:
    """Add or update requirements in pyproject.toml and install them: uv, else pip."""
    from framework.packages import (
        _add_to_pyproject,
        _check,
        _dependencies,
        _pyproject,
        _refresh_agents_md,
        _run,
        _uv,
    )

    uv = _uv()
    path = _pyproject(root)
    existing = {_key(Requirement(d).name) for d in _dependencies(root)}
    files = [path, root / "uv.lock"] if uv else [path]
    before = {p: p.read_bytes() if p.exists() else None for p in files}
    try:
        for requirement in requirements:
            # uv add keeps an existing version when given only the name.
            if not uv or _key(requirement) in existing:
                _add_to_pyproject(path, requirement, replace=True)
        if uv:
            _check(_run([uv, "add", "--raw", *requirements], root), "uv add")
        else:
            _check(
                _run([sys.executable, "-m", "pip", "install", *requirements], root), "pip install"
            )
    except BaseException:
        # Installers can edit either file in place. Hard-link backups would change too.
        for file, original in before.items():
            if original is None:
                file.unlink(missing_ok=True)
            elif not file.exists() or file.read_bytes() != original:
                with staged_file(file) as temporary:
                    temporary.write_bytes(original)
        raise
    _refresh_agents_md(root)


# Parts ---------------------------------------------------------------------------------------
#
# Each part's plan is a dict: ``title`` (shown above its lines), ``lines`` (indented
# details), ``warnings`` (what a push affects), ``state`` (shown instead of "up to date"
# when there are no lines), ``quiet`` (nothing worth showing), ``pending`` (something to
# apply), and ``apply``, a function that applies it. A plan that can't be made carries
# ``error`` instead.

_PARTS = (("packages", "Packages"), ("skills", "Skills"), ("data_registry", "Data registry"))


def _strip(message: str) -> str:
    return re.sub(r"\s*Nothing changed\.?$", "", message)


def _plan(label: str, make: Any) -> dict[str, Any]:
    try:
        plan: dict[str, Any] = make()
    except (FrameworkError, OSError) as error:
        plan = {"error": _strip(str(error)), "pending": False, "quiet": False}
    plan["label"] = label
    plan.setdefault("title", label)
    return plan


def _lines(parts: dict[str, dict[str, Any]], heading: str, current: str, refused: str) -> list[str]:
    """The combined change list, by part. ``refused`` describes a part whose plan failed."""
    if all(p.get("quiet") for p in parts.values()):
        return [current]
    lines = [heading]
    for part in parts.values():
        if "error" in part:
            lines.append(f"{part['label']}: {refused}. {part['error']}")
        elif not part.get("lines") and not part.get("warnings"):
            lines.append(f"{part['title']}: {part.get('state') or 'up to date'}")
        else:
            lines.append(f"{part['title']}:")
            lines += part.get("lines") or []
            lines += [f"  {w}" for w in part.get("warnings") or []]
    return lines


def _apply(parts: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Apply each part in turn. A part that fails doesn't stop the others."""
    out: dict[str, Any] = {"applied": [], "current": [], "failed": {}, "values": {}}
    for name, part in parts.items():
        if "error" in part:
            out["failed"][part["label"]] = part["error"]
            continue
        try:
            value = part["apply"]()
        except (FrameworkError, OSError) as error:
            out["failed"][part["label"]] = _strip(str(error))
            continue
        out["values"][name] = value
        out["applied" if part.get("pending") else "current"].append(part["label"])
    return out


def _partial(function: str, done: str, outcome: dict[str, Any]) -> str:
    """Which parts were applied and which weren't, when one failed."""
    reasons = "; ".join(f"{n} ({r.rstrip('.')})" for n, r in outcome["failed"].items())
    applied = ", ".join(outcome["applied"]) or "nothing"
    current = f"Already in step: {', '.join(outcome['current'])}. " if outcome["current"] else ""
    return f"{function} did not finish. {done}: {applied}. {current}Not {done.lower()}: {reasons}."


def _setup(root: Path) -> tuple[str, str, dict[str, Any]]:
    """The project's server, token, and package list; errors change nothing."""
    from framework.cloud import (
        CloudError,
        ProjectNotLinkedError,
        ProjectServerMissingError,
        _request,
    )

    try:
        server, token = _connection(root)
        setup = _request("/api/v1/projects/setup", token, server).json()
    except (ProjectServerMissingError, ProjectNotLinkedError):
        raise
    except CloudError as error:
        raise _unreachable(error) from error
    if not isinstance(setup, dict) or not setup.get("revision"):
        raise CloudError("Framework Cloud sent an incomplete project setup. Nothing changed.")
    return server, token, setup


def _names(plans: list[dict[str, Any]]) -> str:
    return ", ".join(p["name"] for p in plans)


# Pull ----------------------------------------------------------------------------------------


def _cloud_packages(setup: dict[str, Any], token: str, server: str) -> dict[str, dict[str, Any]]:
    """Index by Python package identity while keeping Cloud's case-sensitive names."""
    from framework.cloud import _request
    from framework.spec.check import _PACKAGE
    from framework.spec.merge import merge_layers

    rows = setup.get("packages")
    if not isinstance(rows, list):
        raise FrameworkError("Cloud sent an invalid package list.")
    cloud: dict[str, dict[str, Any]] = {}
    definitions = None
    for item in rows:
        if not isinstance(item, dict):
            raise FrameworkError("Cloud sent an invalid package row.")
        row = dict(item)
        name = row.get("name")
        if not isinstance(name, str) or not _PACKAGE.fullmatch(name):
            raise FrameworkError(f"Cloud's package list has an invalid package name '{name}'.")
        key = _key(name)
        if key in cloud:
            raise FrameworkError(f"Cloud lists {name} more than once under equivalent names.")
        if row.get("source") == "github":
            repo = row.get("repo")
            if not isinstance(repo, str) or not repo:
                raise FrameworkError(f"Cloud has no GitHub repository for {name}.")
            # The setup endpoint omits separate refs. The full project layer keeps them.
            if "ref" not in row and "@" not in repo:
                if definitions is None:
                    envelope = _request("/api/v1/projects/pull", token, server).json()
                    if not isinstance(envelope, dict) or envelope.get("spec_version") != 1:
                        raise FrameworkError("Cannot verify Cloud's GitHub revisions.")
                    spec = merge_layers(envelope.get("layers") or []).spec
                    definitions = (spec.get("packages") or {}).get("default_packages") or {}
                definition = definitions.get(name) or {}
                if definition.get("repo") != repo:
                    raise FrameworkError(
                        f"Cannot verify the GitHub revision of {name}. Pull again."
                    )
                row["ref"] = definition.get("ref")
            if "@" in repo:
                row["repo"], row["ref"] = repo.split("@", 1)
                if item.get("ref") or not row["ref"]:
                    raise FrameworkError(f"Ambiguous GitHub revision for {name}.")
            reference = f"@{row['ref']}" if row.get("ref") else ""
            if not _GITHUB.fullmatch(f"git+https://github.com/{row['repo']}{reference}"):
                raise FrameworkError(f"Cloud has an unsupported GitHub URL for {name}.")
            row["repo"] = row["repo"].removesuffix(".git")
        elif row.get("source") in (None, "pypi"):
            try:
                SpecifierSet(_version(row) or "")
            except InvalidSpecifier as error:
                raise FrameworkError(f"Cloud has an invalid version for {name}.") from error
        else:
            raise FrameworkError(f"Unsupported package source for {name}.")
        cloud[key] = row
    return cloud


def _packages_hash(rows: dict[str, dict[str, Any]]) -> str:
    """Cloud revisions include skills. Compare packages separately, including layer pins."""
    values = [
        (r["name"], r.get("source") or "pypi", r.get("version"), r.get("repo"), r.get("ref"))
        for _, r in sorted(rows.items())
    ]
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def _desired(
    local: dict[str, Any], current: dict[str, Any] | None, original: dict[str, Any] | None
) -> dict[str, Any]:
    """The server compares raw names and repo strings and preserves separate layer refs."""
    row = dict(local)
    if current is not None and original is not None:
        if _same(local, current):
            return {
                k: original.get(k) for k in ("name", "source", "version", "repo", "auto_attach")
            }
        row["name"] = current["name"]
        if (
            row["source"] == "github"
            and current.get("ref")
            and "@" not in (original.get("repo") or "")
        ):
            raise FrameworkError(
                f"Cloud keeps a separate GitHub revision for {row['name']}. "
                "Change it in the project setup first."
            )
    ref = row.pop("ref", None)
    if ref:
        # Cloud accepts owner/repo@ref. A standalone ref in a POST is ignored.
        row["repo"] += f"@{ref}"
    return row


def _packages_pull_plan(
    root: Path, server: str, token: str, setup: dict[str, Any], overwrite: bool
) -> dict[str, Any]:
    """Packages: what Cloud's package list adds or changes here."""
    from framework._log import inform
    from framework.create import _dependency

    revision = str(setup.get("revision") or "")
    language = setup.get("language") or "python"

    fingerprint = None

    def settle() -> None:
        write_revision(root / _LOCK, revision, server, packages_hash=fingerprint)

    if language != "python":
        return {
            "state": f"not managed for {language.title()} projects",
            "quiet": True,
            "pending": False,
            "revision": revision,
            "packages": {"added": [], "changed": [], "differ_kept": [], "kept_local": []},
            "apply": settle,
        }
    cloud = _cloud_packages(setup, token, server)
    fingerprint = _packages_hash(cloud)
    local, snapshot = _local(root, cloud)
    added = [cloud[k] for k in cloud if k not in local]
    differ = [(local[k], cloud[k]) for k in cloud if k in local and not _same(local[k], cloud[k])]
    kept_local = [local[k]["name"] for k in local if k not in cloud]

    lines: list[str] = []
    if added:
        lines.append(f"  Packages to add: {', '.join(p['name'] for p in added)}")
    if differ:
        details = ", ".join(
            f"{c['name']} (local {_describe(lo)}, Cloud {_describe(c)})" for lo, c in differ
        )
        tail = (
            "Cloud's will be used" if overwrite else "kept; pull_all(overwrite=True) uses Cloud's"
        )
        lines.append(f"  Packages that differ: {details} — {tail}")
    if kept_local:
        lines.append(f"  Only in this project (kept): {', '.join(kept_local)}")
    requirements = [_dependency(p["name"], p) for p in added]
    if overwrite:
        requirements += [_dependency(c["name"], c) for _, c in differ]

    def apply() -> None:
        if requirements:
            if _local(root, cloud)[1] != snapshot:
                raise FrameworkError("Dependencies changed after preview. Run the pull again.")
            _install(root, requirements)
            inform(f"✓ Packages: {len(requirements)} added or updated")
        settle()

    return {
        "title": f"Packages (revision {revision})",
        "lines": lines,
        # Packages only in this project are listed, but don't make it out of step
        "quiet": not added and not differ,
        "pending": bool(requirements),
        "revision": revision,
        "packages": {
            "added": [p["name"] for p in added],
            "changed": [c["name"] for _, c in differ] if overwrite else [],
            "differ_kept": [] if overwrite else [c["name"] for _, c in differ],
            "kept_local": kept_local,
        },
        "apply": apply,
    }


def _skills_pull_plan(root: Path, overwrite: bool) -> dict[str, Any]:
    """Skills: what pull_skills() would add, update, or keep."""
    from framework._log import inform
    from framework.skill_pull import _BACKUPS, _pull_skills, pull_skills, row_text

    with _quiet():
        plan = pull_skills(root, overwrite=overwrite, dry_run=True)
    lines: list[str] = []
    if line := _skills_line(plan["counts"]):
        lines.append(line)
    for skill in plan["skills"]:
        if skill["status"] == "replaced":
            lines.append(f"  replaced: {skill['name']} (old copy in {_BACKUPS})")
        elif text := row_text(skill, overwrite="pull_all(overwrite=True)"):
            lines.append(f"  {skill['status']}: {skill['name']}. {text}")
    if plan["source"] == "package":
        lines.append(
            "  Framework Cloud's skill list not read; using the package skills for this "
            "project type"
        )
    if lines:
        lines += [f"  {note}" for note in plan.get("notes") or []]
    # Any step that writes, copies, or records: a metadata-only update is applied too
    pending = any(step["action"] != "none" for step in plan["steps"])

    def apply() -> dict[str, Any] | None:
        if not pending:
            return None
        with _quiet():
            result = _pull_skills(root, overwrite, False, expected=plan)
        inform(f"✓ {result['message']}")
        return result

    return {"lines": lines, "quiet": not lines, "pending": pending, "plan": plan, "apply": apply}


def _data_pull_plan(root: Path, server: str, token: str, overwrite: bool) -> dict[str, Any]:
    from framework import data_registry

    plan = data_registry._pull_plan(root, server, token, overwrite, fn="pull_all()")
    entries = plan["entries"]
    plan["title"] = f"Data registry (revision {plan['revision']})"
    plan["quiet"] = not entries["added"] and not (entries["changed"] or entries["differ_kept"])
    plan["apply"] = lambda: data_registry._pull_apply(root, plan, server)
    return plan


def pull_all(
    project_path: str | Path = ".",
    overwrite: bool = False,
    confirm: bool | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Bring everything that syncs up to date with the project on Framework Cloud.

    One call pulls the project's packages, its skills, and its data registry. Each part is
    read with the project token, and the changes are listed together, grouped by part
    (Packages, Skills, Data registry). Then asks "Apply these changes?" once.

    Packages: new ones are added to ``pyproject.toml`` and installed (uv, else pip). Local
    packages are never removed. Skills: missing ones are added and unedited ones updated, as
    ``pull_skills()`` does. Data registry: new entries are written into the settings' data
    section, as ``pull_data_registry()`` does; data files never move. Local edits win
    everywhere: a package or entry whose local settings differ, and a locally edited skill,
    are kept unless ``overwrite=True`` (edited skills are backed up first).

    GitHub dependencies retain their revision pins. Requirements with extras, environment
    markers, or unsupported sources stop the package sync to avoid losing those details.

    The revisions pulled are kept in ``.framework/setup.lock.json`` (packages) and
    ``.framework/data.lock.json`` (data registry) for ``push_all()``. When a part cannot be
    read or applied, the others still proceed, and the error names which parts were applied
    and which were skipped.

    Args:
        project_path: The project's root directory. Default: the current directory.
        overwrite: Use Cloud's settings for differing packages and data entries, and
            replace locally edited skills.
        confirm: True applies without asking; False cancels. None asks in a console.
        dry_run: List the changes and write nothing.

    Returns:
        A dict: ``packages`` (``revision``, and ``added``, ``changed``, ``differ_kept``,
        and ``kept_local``, as names), ``skills`` (the ``pull_skills()`` result: the plan,
        or what was applied), ``data_registry`` (``revision``, and ``added``, ``changed``,
        ``differ_kept``, and ``kept_local``), ``applied`` (the parts applied), ``failed``
        (a reason for each part that wasn't), ``dry_run``, and ``message``.

    Raises:
        CloudError: Without a project token, offline, or when the server has no setup
            endpoint (nothing changes then), and when a part couldn't be applied.
        FrameworkError: Without a console and without ``confirm=True`` or ``dry_run=True``.
    """
    from framework._log import inform, show_messages
    from framework.cloud import CloudError
    from framework.skill_pull import _root

    show_messages()
    root = _root(project_path)
    server, token, setup = _setup(root)
    if refusal := _other_language(setup.get("language") or "python", "pull_all"):
        raise refusal

    parts = {
        "packages": _plan(
            "Packages", lambda: _packages_pull_plan(root, server, token, setup, overwrite)
        ),
        "skills": _plan("Skills", lambda: _skills_pull_plan(root, overwrite)),
        "data_registry": _plan(
            "Data registry", lambda: _data_pull_plan(root, server, token, overwrite)
        ),
    }
    lines = _lines(
        parts,
        "Changes from Framework Cloud:",
        "Project is up to date with Framework Cloud.",
        "not read",
    )
    for line in lines:
        inform(line)

    result: dict[str, Any] = {
        "packages": {
            "revision": parts["packages"].get("revision"),
            **parts["packages"].get("packages", {}),
        },
        "skills": parts["skills"].get("plan"),
        "data_registry": {
            "revision": parts["data_registry"].get("revision"),
            **parts["data_registry"].get("entries", {}),
        },
        "applied": [],
        "failed": {n: p["error"] for n, p in parts.items() if "error" in p},
        "dry_run": dry_run,
        "message": "\n".join(lines),
    }
    if problem := _skill_problems(result["skills"], ("failed", "diverged", "missing")):
        result["failed"].setdefault("skills", problem)
    if dry_run:
        return result
    if any(p.get("pending") for p in parts.values()) and not _ask(
        "Apply these changes?", confirm, "pull_all"
    ):
        inform("Nothing changed.")
        return result

    outcome = _apply(parts)
    if outcome["values"].get("skills") is not None:
        result["skills"] = outcome["values"]["skills"]
    result["applied"] = [n for n, p in parts.items() if p["label"] in outcome["applied"]]
    result["failed"] = {
        n: outcome["failed"][p["label"]]
        for n, p in parts.items()
        if p["label"] in outcome["failed"]
    }
    # A skill that failed, diverged, or is missing is a failure, as push_all() reports one
    if problem := _skill_problems(result["skills"], ("failed", "diverged", "missing")):
        result["failed"].setdefault("skills", problem)
        outcome["failed"].setdefault(parts["skills"]["label"], problem)
    if outcome["failed"]:
        raise CloudError(_partial("pull_all()", "Applied", outcome))
    return result


def _skill_problems(
    plan: dict[str, Any] | None, statuses: tuple[str, ...] = ("failed", "diverged")
) -> str | None:
    """The skills a pull or push couldn't handle (by default failed or diverged), as one
    reason."""
    rows = [s for s in (plan or {}).get("skills") or [] if s.get("status") in statuses]
    if not rows:
        return None
    parts = []
    for row in rows:
        why = str(row.get("reason") or row.get("hint") or "").rstrip(".")
        parts.append(f"{row['name']} {row['status']}" + (f" ({why})" if why else ""))
    return "; ".join(parts)


# Push ----------------------------------------------------------------------------------------


def _packages_push_plan(
    root: Path, server: str, token: str, setup: dict[str, Any], remove: bool, force: bool
) -> dict[str, Any]:
    """Packages: what Cloud's dry run says pushing the package list would change."""
    from framework._log import inform
    from framework.cloud import (
        CloudConflictError,
        CloudError,
        CloudOfflineError,
        _MissingEndpointError,
        api,
    )

    language = setup.get("language") or "python"
    none: dict[str, list[Any]] = {"added": [], "changed": [], "removed": [], "kept": []}
    if language != "python":
        return {
            "state": f"not managed for {language.title()} projects",
            "quiet": True,
            "pending": False,
            "revision": setup.get("revision"),
            "changes": none,
            "apply": lambda: None,
        }
    lock = read_lock(root / _LOCK, server)
    cloud = _cloud_packages(setup, token, server)
    base = lock.get("revision") or setup["revision"]
    if lock.get("packages_hash") == _packages_hash(cloud):
        # A skill update alone must not block a package push. The server still
        # checks this revision at preview and again at confirmation.
        base = setup["revision"]
    originals = {_key(p["name"]): p for p in setup["packages"]}
    local, snapshot = _local(root, cloud)
    desired = [_desired(row, cloud.get(k), originals.get(k)) for k, row in local.items()]

    def send(dry: bool) -> dict[str, Any]:
        body = {
            # Force can override the old lock, never a change made after preview.
            "base_revision": base if dry else preview["revision"],
            "packages": desired,
            "remove": remove,
            "force": force and dry,
            "dry_run": dry,
        }
        try:
            reply = api("/api/v1/projects/setup/packages", token, server, "POST", body)
        except CloudConflictError as error:
            current = error.body.get("revision") or "unknown"
            raise CloudError(
                "Framework Cloud's package list changed since this project last pulled it "
                f"(revision {current}). Pull first: pull_all(). "
                "push_all(force=True) replaces Cloud's changes."
            ) from error
        except (CloudOfflineError, _MissingEndpointError) as error:
            raise _unreachable(error) from error
        if (
            not isinstance(reply, dict)
            or not reply.get("revision")
            or not isinstance(reply.get("changes"), dict)
        ):
            raise CloudError(
                "Cloud sent an incomplete package response. Pull again to verify the package list."
            )
        return reply

    preview = send(True)
    if preview["revision"] != setup["revision"]:
        raise CloudError("Cloud's packages changed during preview. Run the push again.")
    changes = preview.get("changes") or {}
    added = [p["name"] for p in changes.get("added") or []]
    changed = changes.get("changed") or []
    removed = [p["name"] for p in changes.get("removed") or []]
    kept = [p["name"] for p in changes.get("kept") or []]

    lines: list[str] = []
    if added:
        lines.append(f"  Packages to add: {', '.join(added)}")
    if changed:
        details = ", ".join(
            f"{c['name']} ({_describe(c['from'])} -> {_describe(c['to'])})" for c in changed
        )
        lines.append(f"  Packages to change: {details}")
    if removed:
        lines.append(f"  Packages to remove: {', '.join(removed)}")
    if kept:
        lines.append(f"  On Cloud only (kept): {', '.join(kept)}")
    pending = bool(added or changed or removed)
    warnings: list[str] = []
    if pending:
        warnings.append(
            f"This changes {_project_name(root)}'s package list on Framework Cloud. "
            "New setups, zips, and Update on GitHub will use it."
        )
        beyond = [n for n in [*added, *(c["name"] for c in changed)] if _key(n) not in local]
        if beyond:
            warnings.append(
                "Pushing re-resolves the project from its blueprint's latest version, "
                "which can update a project pinned to an older blueprint version."
            )
        if force and base != setup.get("revision"):
            warnings.append(
                "Cloud's newer package changes will be replaced by this project's packages."
            )

    def apply() -> dict[str, Any] | None:
        if not pending:
            return None
        if _local(root, cloud)[1] != snapshot:
            raise FrameworkError("Dependencies changed after preview. Run the push again.")
        reply = send(False)
        revision = str(reply.get("revision") or "")
        done = reply.get("changes") or changes
        # Keep Cloud's original spelling and any separate refs on unchanged rows.
        saved = dict(cloud)
        for item in done.get("removed") or []:
            saved.pop(_key(item["name"]), None)
        for item in [*done.get("added", []), *done.get("changed", [])]:
            key = _key(item["name"])
            if key in local:
                saved[key] = {**local[key], "name": item["name"]}
        write_revision(root / _LOCK, revision, server, packages_hash=_packages_hash(saved))
        parts = [
            f"{len(done.get(key) or [])} {key}"
            for key in ("added", "changed", "removed")
            if done.get(key)
        ]
        detail = f" ({', '.join(parts)})" if parts else ""
        inform(f"✓ Packages pushed: revision {revision}{detail}")
        return {"applied": bool(reply.get("applied")), "revision": revision}

    return {
        "lines": lines,
        "warnings": warnings,
        "quiet": not pending,
        "pending": pending,
        "revision": preview.get("revision"),
        "changes": {"added": added, "changed": changed, "removed": removed, "kept": kept},
        "apply": apply,
    }


_PUSH_PROBLEMS = ("refused", "failed", "diverged", "missing")


def _skills_push_plan(root: Path, force: bool) -> dict[str, Any]:
    """Skills: the edited tracked skills push_skills() would send.

    Checking them against Cloud needs your login, so a project with edited skills and no
    login can't push them.
    """
    from framework._log import inform
    from framework.cloud import CloudError, cloud_token, login_hint
    from framework.skill_pull import (
        _edited_keys,
        _project_server,
        _public,
        _push_prepare,
        _push_send,
        _rows,
        _scan,
        _tracked_paths,
        _warning,
        push_text,
    )
    from framework.skill_sync import _read

    lock, _ = _read(root)
    disk, _ = _scan(root, _tracked_paths(lock), [])
    edited = _edited_keys(lock, disk)
    server, token = "", None
    # Only edited skills need a server; with none chosen, NoServerError says how to pick one
    if edited:
        server = _project_server(root)
        token = cloud_token(server)
        if token is None:
            names = ", ".join(
                sorted({Path(p).name for k in edited for p in lock["skills"][k]["copies"]})
            )
            raise CloudError(
                f"Not signed in, so edited skills ({names}) can't be pushed. {login_hint(server)}"
            )
    prep = _push_prepare(root, force, server, token)
    rows = _rows(prep["plan"].steps, "push", prep["lock"], prep["errors"], verb="push")
    pushes = [r for r in rows if r["status"] == "pushed"]
    problems = [r for r in rows if r["status"] in _PUSH_PROBLEMS]
    untracked = [r for r in rows if r["status"] == "untracked"]

    lines: list[str] = []
    if pushes:
        lines.append(f"  Skills to push: {_names(pushes)}")
    for r in problems:
        lines.append(f"  {r['status']}: {r['name']}. {push_text(r, force='push_all(force=True)')}")
    quiet = not lines
    for r in untracked:
        lines.append(f"  untracked: {r['name']}. {push_text(r)}")
    pending = any(s["action"] != "none" for s in prep["plan"].steps)

    def apply() -> list[dict[str, Any]]:
        steps = _push_send(root, prep)
        done = [_public(r) for r in _rows(steps, "push", prep["lock"], prep["errors"], "push")]
        pushed = [r for r in done if r["status"] == "pushed"]
        if pushed:
            inform(f"✓ Skills pushed: {_names(pushed)}")
        bad = [r for r in done if r["status"] in _PUSH_PROBLEMS]
        if bad:
            why = "; ".join(
                f"{r['name']}: {push_text(r, force='push_all(force=True)').rstrip('.')}"
                for r in bad
            )
            first = f"pushed {_names(pushed)}; " if pushed else ""
            raise CloudError(f"{first}not pushed: {why}")
        return done

    return {
        "lines": lines,
        "warnings": [_warning(r) for r in pushes],
        "quiet": quiet,
        "pending": pending,
        "plans": [_public(r) for r in rows],
        "steps": prep["plan"].steps,
        "apply": apply,
    }


def _data_push_plan(
    root: Path, server: str, token: str, remove: bool, force: bool
) -> dict[str, Any]:
    from framework import data_registry

    plan = data_registry._push_plan(
        root, server, token, remove, force, "pull_all()", "push_all(force=True)"
    )
    plan["apply"] = lambda: (
        data_registry._push_apply(root, plan, server) if plan["pending"] else None
    )
    return plan


def _skill_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """push_all()'s skill rows, in push_skills()'s statuses, each with its first
    ``path``."""
    return [{**r, "path": r["paths"][0] if r["paths"] else None} for r in rows]


def push_all(
    project_path: str | Path = ".",
    remove: bool = False,
    force: bool = False,
    confirm: bool | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Send everything that syncs to the project on Framework Cloud.

    One call pushes the project's package list (from ``pyproject.toml``), its locally
    edited skills, and its data registry. Cloud previews each part first (as a dry run),
    and the changes are listed together, grouped by part (Packages, Skills, Data registry),
    with what each push affects: new setups, zips, and Update on GitHub use the package
    list and data registry, and a skill's new version is used wherever it is attached. Then
    asks "Push these changes?" once. framework-py and the unpinned workflow tool packages
    every project gets are not sent.

    GitHub dependencies retain their revision pins. Requirements with extras, environment
    markers, or unsupported sources stop the package sync to avoid losing those details.

    Packages and data entries only on Cloud stay there unless ``remove=True``. When a part
    changed on Cloud since this project last pulled it (the revisions in
    ``.framework/setup.lock.json`` and ``.framework/data.lock.json``, and each skill's in
    ``.framework/skills.lock.json``), that part is refused with "Pull first";
    ``force=True`` replaces the changes in the preview. If the package or data revision
    changes again before confirmation, rerun the push. Edited skills need ``cloud_login()``;
    packages and the data registry go with the project token. Only data definitions are
    sent, never data files or hashes.

    When a part cannot be pushed, the others still proceed, and the error names which parts
    were pushed and which were skipped. A push resolves the project again from its blueprint's
    latest version.

    Args:
        project_path: The project's root directory. Default: the current directory.
        remove: Remove packages and data entries from Cloud that this project does not have.
        force: Push even when a part changed on Cloud since the last pull.
        confirm: True pushes without asking; False cancels. None asks in a console.
        dry_run: Send the preview requests without saving changes.

    Returns:
        A dict: ``packages`` and ``data_registry`` (each with ``revision`` and Cloud's
        ``changes``: ``added``, ``changed``, ``removed``, and ``kept``), ``skills`` (each
        skill's ``name``, ``status``, and ``path``), ``applied`` (the parts pushed),
        ``failed`` (a reason for each part that failed), ``dry_run``, and ``message``.

    Raises:
        CloudError: Without a project token, offline, or when the server has no setup
            endpoint (nothing changes then), and when a part could not be pushed.
        FrameworkError: Without a console and without ``confirm=True`` or ``dry_run=True``.
    """
    from framework._log import inform, show_messages
    from framework.cloud import CloudError
    from framework.skill_pull import _root

    show_messages()
    root = _root(project_path)
    server, token, setup = _setup(root)
    if refusal := _other_language(setup.get("language") or "python", "push_all"):
        raise refusal

    parts = {
        "packages": _plan(
            "Packages", lambda: _packages_push_plan(root, server, token, setup, remove, force)
        ),
        "skills": _plan("Skills", lambda: _skills_push_plan(root, force)),
        "data_registry": _plan(
            "Data registry", lambda: _data_push_plan(root, server, token, remove, force)
        ),
    }
    lines = _lines(
        parts,
        "Changes for Framework Cloud:",
        "Framework Cloud already matches this project.",
        "can't push",
    )
    for line in lines:
        inform(line)

    result: dict[str, Any] = {
        "packages": {
            "revision": parts["packages"].get("revision"),
            "changes": parts["packages"].get("changes"),
        },
        "skills": _skill_rows(parts["skills"].get("plans") or []),
        "data_registry": {
            "revision": parts["data_registry"].get("revision"),
            "changes": parts["data_registry"].get("changes"),
        },
        "applied": [],
        "failed": {n: p["error"] for n, p in parts.items() if "error" in p},
        "dry_run": dry_run,
        "message": "\n".join(lines),
    }
    # A skill that can't be pushed (failed, diverged, or missing) is a failure, in a dry
    # run too, as pull_all() reports one
    skill_problem = _skill_problems({"skills": parts["skills"].get("plans") or []}, _PUSH_PROBLEMS)
    if skill_problem:
        result["failed"].setdefault("skills", skill_problem)
    if dry_run:
        return result
    if any(p.get("pending") for p in parts.values()) and not _ask(
        "Push these changes?", confirm, "push_all"
    ):
        inform("Nothing pushed.")
        return result

    outcome = _apply(parts)
    for name in ("packages", "data_registry"):
        value = outcome["values"].get(name)
        if value and value.get("revision") is not None:
            result[name]["revision"] = value["revision"]
    if outcome["values"].get("skills") is not None:
        result["skills"] = _skill_rows(outcome["values"]["skills"])
    result["applied"] = [n for n, p in parts.items() if p["label"] in outcome["applied"]]
    result["failed"] = {
        n: outcome["failed"][p["label"]]
        for n, p in parts.items()
        if p["label"] in outcome["failed"]
    }
    if skill_problem:
        result["failed"].setdefault("skills", skill_problem)
    if outcome["failed"]:
        raise CloudError(_partial("push_all()", "Pushed", outcome))
    return result
