"""Framework Cloud against the staging server. Opt-in and local only.

The staging server is reachable only from the house network and the tailnet,
and CI never reaches it. The tests run when all three variables are set and
skip otherwise, also in CI:

    FW_CLOUD_STAGING_URL          https://framework-cloud-staging.pequod.sh
    FW_CLOUD_STAGING_TOKEN        personal token of ci-primary
    FW_CLOUD_STAGING_TOKEN_OTHER  personal token of ci-other

The tokens are in the System vault (ansible/vault/apps/framework-cloud-staging.yml).
The server is reset every night at 04:30 New York time and may be shared with
other runs, so every project gets a unique name and no test depends on the
account being empty.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from pathlib import Path
from typing import Any

import pytest

import framework as fw
from framework import cloud

pytestmark = pytest.mark.integration

URL = os.environ.get("FW_CLOUD_STAGING_URL", "").rstrip("/")
TOKEN = os.environ.get("FW_CLOUD_STAGING_TOKEN", "")
TOKEN_OTHER = os.environ.get("FW_CLOUD_STAGING_TOKEN_OTHER", "")


@pytest.fixture
def staging(monkeypatch: pytest.MonkeyPatch) -> str:
    """The staging server as this test's default, with ci-primary logged in."""
    if not (URL and TOKEN and TOKEN_OTHER):
        pytest.skip("opt-in: set FW_CLOUD_STAGING_URL and both staging tokens")
    monkeypatch.setattr(cloud, "_transport", None)
    monkeypatch.setenv("FW_CLOUD_URL", URL)
    monkeypatch.setenv("FW_CLOUD_TOKEN", TOKEN)
    return URL


@pytest.fixture
def registered(staging: str, project: Path) -> dict[str, Any]:
    """A new project on the server, with its key in the project's .env."""
    name = f"ci-py-{uuid.uuid4().hex[:10]}"
    result = cloud.register_project(project, name, "project")
    assert result is not None, "registration failed (see the messages above)"
    return dict(result)


def test_status_and_a_bad_token(staging: str, monkeypatch: pytest.MonkeyPatch) -> None:
    assert fw.cloud_status() is True
    monkeypatch.setenv("FW_CLOUD_TOKEN", "fw_not_a_real_token_0000")
    assert fw.cloud_status() is False
    with pytest.raises(cloud.CloudError):
        cloud.api("/api/v1/me", "fw_not_a_real_token_0000", staging)


def test_settings_document_is_readable(staging: str) -> None:
    assert isinstance(fw.cloud_settings(), dict)


def test_registration_writes_the_key_to_env_only(registered: dict[str, Any], project: Path) -> None:
    env = (project / ".env").read_text(encoding="utf-8")
    assert f"FW_PROJECT_TOKEN={registered['pull_token']}" in env
    assert f"FW_CLOUD_URL={URL}" in env
    assert registered["pull_token"] not in (project / "settings.yml").read_text(encoding="utf-8")


def test_pull_returns_the_project_definition(registered: dict[str, Any]) -> None:
    envelope, server = cloud.fetch_layers(registered["pull_token"], URL)
    assert server == URL
    assert isinstance(envelope, dict)


def test_ledger_round_trip(registered: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FW_LEDGER", "live")
    digest = hashlib.sha256(uuid.uuid4().bytes).hexdigest()
    assert cloud.ledger_push_quietly("inputs.raw.ci", digest) is not None
    ledger = fw.ledger_list("inputs.raw.ci")
    assert ledger["hash"].iloc[0] == digest
    assert set(ledger["name"]) == {"inputs.raw.ci"}


def test_publish_a_document(registered: dict[str, Any], project: Path) -> None:
    page = project / "outputs/public/report.html"
    page.parent.mkdir(parents=True)
    page.write_text("<!DOCTYPE html><title>CI</title><p>staging</p>", encoding="utf-8")
    url = cloud.cloud_publish(page, title="CI report")
    assert url.startswith(URL)


def test_another_account_cannot_use_this_project(registered: dict[str, Any]) -> None:
    """ci-other's personal token is not this project's key and cannot read its ledger."""
    with pytest.raises(cloud.CloudError):
        cloud.api("/api/v1/ledger", TOKEN_OTHER, URL)
    slug = registered["project"]["slug"]
    try:
        listing = cloud.api("/api/v1/projects", TOKEN_OTHER, URL)
    except cloud.CloudError:
        return
    assert slug not in str(listing)


def test_push_and_pull_project_setup(staging: str, project: Path) -> None:
    """Use the structure-based registration that lets Cloud save setup changes."""
    name = f"ci-py-sync-{uuid.uuid4().hex[:10]}"
    assert cloud.register_project(project, name, "project", spec={}) is not None
    token = cloud.project_token(project)
    assert token is not None

    def remote(section: str) -> Any:
        return cloud.api(f"/api/v1/projects/{section}", token, staging)

    settings = project / "settings.yml"
    settings.write_text("default:\n  data:\n    survey: inputs/survey.csv\n", encoding="utf-8")
    pyproject = project / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname="sync-test"\nversion="0.1.0"\n'
        'dependencies=["packaging>=24", "sample @ git+https://github.com/lab/sample.git@v2"]\n',
        encoding="utf-8",
    )
    before = remote("setup"), remote("data")
    preview = fw.push_all(project, dry_run=True, remove=True)
    assert not preview["failed"]
    assert (remote("setup"), remote("data")) == before
    pushed = fw.push_all(project, confirm=True, remove=True)
    assert {"packages", "data_registry"} <= set(pushed["applied"])
    packages = {row["name"]: row for row in remote("setup")["packages"]}
    assert set(packages) == {"sample", "packaging"}
    assert packages["sample"]["repo"] == "lab/sample@v2"
    assert packages["packaging"]["version"] == ">=24"
    assert remote("data")["entries"][0]["path"] == "inputs/survey.csv"

    # The matching local packages need no installation. Restore only the data definition.
    settings.write_text("default:\n  data: {}\n", encoding="utf-8")
    plan = fw.pull_all(project, dry_run=True)
    assert not plan["failed"]
    assert not plan["packages"]["added"] and not plan["packages"]["differ_kept"]
    assert plan["data_registry"]["added"] == ["survey"]
    fw.pull_all(project, confirm=True)
    assert "inputs/survey.csv" in settings.read_text(encoding="utf-8")
    assert not (project / "inputs/survey.csv").exists()
    assert not fw.push_all(project, confirm=True)["applied"]
