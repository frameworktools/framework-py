from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pandas as pd
import pytest

import framework as fw
from framework import db
from framework.security import _matches_gitignore

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


@pytest.fixture
def repo(project: Path) -> Path:
    os.environ.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME="T",
        GIT_AUTHOR_EMAIL="t@example.com",
        GIT_COMMITTER_NAME="T",
        GIT_COMMITTER_EMAIL="t@example.com",
    )
    (project / "settings.yml").write_text(
        "default:\n"
        "  project_name: Test\n"
        "  language: python\n"
        "  directories:\n"
        "    inputs_private_raw: inputs/private/raw\n"
        "    outputs_public_tables: outputs/public/tables\n"
        "    scripts: scripts\n",
        encoding="utf-8",
    )
    (project / ".gitignore").write_text(".env\n/inputs/\n", encoding="utf-8")
    (project / "inputs/private/raw").mkdir(parents=True)
    (project / "inputs/private/raw/people.csv").write_text("id\n1\n", encoding="utf-8")
    (project / "outputs/public/tables").mkdir(parents=True)
    (project / "outputs/public/tables/summary.csv").write_text("n\n1\n", encoding="utf-8")
    git(project, "init", "-q")
    git(project, "add", ".")
    git(project, "commit", "-qm", "init")
    return project


def test_a_clean_project_passes(repo: Path) -> None:
    result = fw.git_security_audit(verbose=False)
    assert result.passed
    assert result.status == "pass"
    assert list(result.summary["check"]) == [
        "gitignore_coverage",
        "private_data_exposure",
        "git_history",
        "orphaned_files",
        "secrets_exposure",
        "published_outputs",
        "connection_secrets",
        "identifier_columns",
    ]


def test_unignored_private_folder_fails(repo: Path) -> None:
    (repo / ".gitignore").write_text(".env\n", encoding="utf-8")
    result = fw.git_security_audit(verbose=False)
    coverage = result.findings["gitignore_coverage"]
    assert set(coverage["file"]) == {"inputs/private/raw", "inputs/private/raw/people.csv"}
    assert not result.passed


def test_folders_the_gitignore_template_does_not_ignore_are_not_private(repo: Path) -> None:
    # A standard project commits inputs/raw and outputs/tables unless you
    # ignore them; its .gitignore ignores private folders, cache, scratch,
    # and logs. Only those count as private.
    (repo / "settings.yml").write_text(
        "default:\n"
        "  directories:\n"
        "    inputs_raw: inputs/raw\n"
        "    outputs_tables: outputs/tables\n"
        "    outputs_private: outputs/private\n"
        "    inputs_private_raw: inputs/private/raw\n"
        "    cache: outputs/private/cache\n"
        "    scratch: scratch\n",
        encoding="utf-8",
    )
    for folder in ("inputs/raw", "outputs/tables", "outputs/private/cache", "scratch"):
        (repo / folder).mkdir(parents=True)
        (repo / folder / "a.csv").write_text("a\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".env\n/inputs/private/\n", encoding="utf-8")
    coverage = fw.git_security_audit(verbose=False).findings["gitignore_coverage"]
    assert {"outputs_private", "cache", "scratch"} <= set(coverage["directory"])
    assert not {"inputs_raw", "outputs_tables", "inputs_private_raw"} & set(coverage["directory"])


def test_a_new_standard_project_passes_the_audit(tmp_path: Path) -> None:
    root = fw.new("Standard", tmp_path / "standard", type="project", interactive=False)
    (root / "inputs/raw/survey.csv").write_text("id\n1\n", encoding="utf-8")
    (root / "outputs/private/cache").mkdir(parents=True)
    (root / "outputs/private/cache/c.csv").write_text("id\n1\n", encoding="utf-8")
    result = fw.git_security_audit(root / "settings.yml", verbose=False)
    assert result.findings["gitignore_coverage"].empty
    assert result.passed


def test_tracked_private_data_and_history(repo: Path) -> None:
    git(repo, "add", "-f", "inputs/private/raw/people.csv")
    git(repo, "commit", "-qm", "oops")
    result = fw.git_security_audit(verbose=False)
    assert list(result.findings["private_data_exposure"]["file"]) == [
        "inputs/private/raw/people.csv"
    ]
    history = result.findings["git_history"]
    assert list(history["file"]) == ["inputs/private/raw/people.csv"]
    assert list(history["action"]) == ["added"]
    assert not result.passed


def test_staged_data_in_an_unconfigured_private_folder(repo: Path) -> None:
    (repo / "inputs/sensitive").mkdir()
    (repo / "inputs/sensitive/ids.csv").write_text("id\n", encoding="utf-8")
    git(repo, "add", "-f", "inputs/sensitive/ids.csv")
    exposed = fw.git_security_audit(verbose=False).findings["private_data_exposure"]
    assert "inputs/sensitive/ids.csv" in set(exposed["file"])


def test_tracked_env_file_fails(repo: Path) -> None:
    (repo / ".env").write_text("DB_PASSWORD=x\n", encoding="utf-8")
    (repo / ".env.example").write_text("DB_PASSWORD=\n", encoding="utf-8")
    git(repo, "add", "-f", ".env", ".env.example")
    result = fw.git_security_audit(check_git_history=False, verbose=False)
    assert list(result.findings["secrets_exposure"]["file"]) == [".env"]
    assert result.summary.set_index("check").loc["git_history", "status"] == "skipped"


def test_orphaned_files_warn(repo: Path) -> None:
    (repo / "loose.parquet").write_bytes(b"")
    (repo / ".framework").mkdir()
    (repo / ".framework/spec.json").write_text("{}", encoding="utf-8")
    result = fw.git_security_audit(verbose=False)
    assert list(result.findings["orphaned_files"]["path"]) == ["loose.parquet"]
    assert result.status == "warning"
    assert result.passed


def test_orphaned_files_skip_what_git_ignores(repo: Path) -> None:
    (repo / ".gitignore").write_text(".env\n/inputs/\nlocal.sqlite\npublished/\n", encoding="utf-8")
    (repo / "local.sqlite").write_bytes(b"")
    (repo / "published/table").mkdir(parents=True)
    (repo / "published/table/data.csv").write_text("x\n1\n", encoding="utf-8")
    (repo / "loose.csv").write_text("x\n1\n", encoding="utf-8")
    # Quarto's render folders beside a notebook, at any depth
    (repo / "notebooks/report_files/libs").mkdir(parents=True)
    (repo / "notebooks/report_files/libs/data.json").write_text("{}", encoding="utf-8")
    (repo / "notebooks/report_cache").mkdir()
    (repo / "notebooks/report_cache/chunk.csv").write_text("x\n", encoding="utf-8")
    result = fw.git_security_audit(verbose=False)
    assert list(result.findings["orphaned_files"]["path"]) == ["loose.csv"]


def test_auto_fix_adds_folders(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (repo / ".gitignore").write_text(".env\n", encoding="utf-8")
    fw.git_security_audit(auto_fix=True)
    text = (repo / ".gitignore").read_text(encoding="utf-8")
    assert (
        "# Framework Security Audit - Auto-generated\ninputs/private/raw/\ninputs/private/raw/**\n"
        in text
    )
    assert "AUDIT FAILED" in capsys.readouterr().out
    assert fw.git_security_audit(verbose=False).findings["gitignore_coverage"].empty


def test_result_recorded_in_framework_db(repo: Path) -> None:
    db.ensure_db(repo)
    fw.git_security_audit(verbose=False)
    assert db.get_meta("last_audit_status", repo) == "pass"
    assert db.get_meta("last_audit_issues", repo) == "0"


def test_without_git_uses_rs_gitignore_rules(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("framework.security.shutil.which", lambda name: None)
    (project / "settings.yml").write_text(
        "default:\n  directories:\n    inputs_private_raw: inputs/private/raw\n", encoding="utf-8"
    )
    (project / "inputs/private/raw").mkdir(parents=True)
    (project / "inputs/private/raw/a.csv").write_text("a\n", encoding="utf-8")
    (project / ".gitignore").write_text("inputs/private/raw/\n", encoding="utf-8")
    result = fw.git_security_audit(verbose=False)
    assert result.findings["gitignore_coverage"].empty
    (project / ".gitignore").write_text(".env\n", encoding="utf-8")
    coverage = fw.git_security_audit(verbose=False).findings["gitignore_coverage"]
    assert set(coverage["file"]) == {"inputs/private/raw", "inputs/private/raw/a.csv"}
    assert result.summary.set_index("check").loc["secrets_exposure", "status"] == "skipped"


@pytest.mark.parametrize(
    ("path", "lines", "expected"),
    [
        ("inputs/raw", ["/inputs/"], True),
        ("inputs/raw/a.csv", ["**/raw/**"], True),
        ("inputs/raw/a.csv", ["inputs/**", "!inputs/raw/a.csv"], False),
        ("data.csv", ["*.csv"], True),
        ("data.csv", ["# *.csv", ""], False),
    ],
)
def test_r_gitignore_matcher(path: str, lines: list[str], expected: bool) -> None:
    assert _matches_gitignore(path, lines) is expected


def test_invalid_arguments(repo: Path) -> None:
    with pytest.raises(ValueError, match="history_depth"):
        fw.git_security_audit(history_depth="deep", verbose=False)
    with pytest.raises(ValueError, match="history_depth"):
        fw.git_security_audit(history_depth=0, verbose=False)


def test_auto_fix_writes_files_as_files(repo: Path) -> None:
    # Audit 2026-11-05: a data file was written as "<file>/" and "<file>/**", folder
    # patterns that never match it
    (repo / "inputs/private/raw").mkdir(parents=True, exist_ok=True)
    (repo / "inputs/private/raw/a.parquet").write_bytes(b"PAR1")
    (repo / "inputs/private/raw/keep.parquet").write_bytes(b"PAR1")
    (repo / ".gitignore").write_text(
        ".env\ninputs/private/raw/*\n!inputs/private/raw/keep.parquet\n", encoding="utf-8"
    )
    coverage = fw.git_security_audit(verbose=False).findings["gitignore_coverage"]
    assert list(coverage["file"]) == ["inputs/private/raw/keep.parquet"]
    fw.git_security_audit(auto_fix=True, verbose=False)
    lines = (repo / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/inputs/private/raw/keep.parquet" in lines
    assert not any(line.startswith("inputs/private/raw/keep.parquet/") for line in lines)
    assert fw.git_security_audit(verbose=False).findings["gitignore_coverage"].empty


def test_auto_fix_adds_only_the_folder_when_it_covers_the_files(repo: Path) -> None:
    (repo / "inputs/private/raw").mkdir(parents=True, exist_ok=True)
    (repo / "inputs/private/raw/a.parquet").write_bytes(b"PAR1")
    (repo / ".gitignore").write_text(".env\n", encoding="utf-8")
    fw.git_security_audit(auto_fix=True, verbose=False)
    lines = (repo / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert lines[-2:] == ["inputs/private/raw/", "inputs/private/raw/**"]


def test_each_file_is_reported_once(repo: Path) -> None:
    # Ports 2026-11-07: a staged private table was listed three times, under
    # outputs_private_tables, outputs_private, and R's outputs_tables fallback
    (repo / "settings.yml").write_text(
        "default:\n"
        "  directories:\n"
        "    outputs_private: outputs/private\n"
        "    outputs_private_tables: outputs/private/tables\n"
        "    outputs_tables: outputs/private/tables\n",
        encoding="utf-8",
    )
    (repo / "outputs/private/tables").mkdir(parents=True)
    (repo / "outputs/private/tables/detail.csv").write_text("id\n1\n", encoding="utf-8")
    git(repo, "add", "-f", "outputs/private/tables/detail.csv")
    result = fw.git_security_audit(check_git_history=False, verbose=False)
    exposure = result.findings["private_data_exposure"]
    assert list(exposure["file"]) == ["outputs/private/tables/detail.csv"]
    assert list(exposure["directory"]) == ["outputs_private_tables"]
    coverage = result.findings["gitignore_coverage"]
    assert coverage["file"].is_unique
    assert list(coverage["file"]).count("outputs/private/tables/detail.csv") == 1


def test_folders_outside_the_project_are_skipped_and_reported(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Ports 2026-11-07: folders in another project were skipped without a word, and a
    # private folder under a key without inputs_ or outputs_ wasn't watched
    elsewhere = tmp_path / "other/outputs/private/tables"
    elsewhere.mkdir(parents=True)
    (elsewhere / "t.csv").write_text("a\n", encoding="utf-8")
    (repo / "settings.yml").write_text(
        "default:\n"
        "  directories:\n"
        "    inputs_private_raw: inputs/private/raw\n"
        f"    inputs_private_elsewhere: {elsewhere}\n"
        f"    original_private_tables: {elsewhere}\n"
        "    review_confidential: review/confidential\n",
        encoding="utf-8",
    )
    (repo / "review/confidential").mkdir(parents=True)
    (repo / "review/confidential/notes.csv").write_text("a\n", encoding="utf-8")
    result = fw.git_security_audit(check_git_history=False)
    assert result.metadata["skipped_directories"] == {
        "inputs_private_elsewhere": str(elsewhere),
        "original_private_tables": str(elsewhere),
    }
    assert "review/confidential" in set(result.findings["gitignore_coverage"]["file"])
    report = capsys.readouterr().out
    assert "Skipped: Folders Outside the Project" in report
    assert f"original_private_tables: {elsewhere}" in report


def _with_destinations(repo: Path, sensitive: bool) -> None:
    (repo / "settings.yml").write_text(
        "default:\n" + ("  security:\n    sensitive: true\n" if sensitive else "") + "  publish:\n"
        "    destinations:\n"
        "      local: {driver: folder, path: published}\n"
        "      pages: {driver: folder, path: docs, visibility: public}\n"
        "      share: {driver: folder, path: /Volumes/share/published}\n",
        encoding="utf-8",
    )
    for folder in ("published/report", "docs/deck"):
        (repo / folder).mkdir(parents=True)
        (repo / folder / "index.html").write_text("<p>", encoding="utf-8")


def test_publishing_folders_not_ignored_warn(repo: Path) -> None:
    # Ports 2026-11-07: a rendered private notebook in published/ passed the audit
    _with_destinations(repo, sensitive=False)
    result = fw.git_security_audit(check_git_history=False, verbose=False)
    published = result.findings["published_outputs"]
    assert list(published["destination"]) == ["local"]  # docs is public, share is outside
    assert list(published["files"]) == [1]
    assert result.status == "warning"
    (repo / ".gitignore").write_text(".env\n/inputs/\n/published/\n", encoding="utf-8")
    assert fw.git_security_audit(check_git_history=False, verbose=False).status == "pass"


def test_sensitive_projects_check_public_publishing_folders_too(repo: Path) -> None:
    _with_destinations(repo, sensitive=True)
    git(repo, "add", "docs")
    published = fw.git_security_audit(check_git_history=False, verbose=False).findings[
        "published_outputs"
    ]
    assert list(published["destination"]) == ["local", "pages"]
    assert list(published["tracked"]) == [0, 1]


def test_written_out_connection_secrets(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Ports 2026-11-07: settings/connections.yml held "password: a2omop-dev-secret"
    (repo / "settings.yml").write_text(
        "default:\n"
        "  connections: settings/connections.yml\n"
        "  publish:\n    destinations: {}\n"
        "  token_note: not a connection\n",
        encoding="utf-8",
    )
    (repo / "settings").mkdir()
    (repo / "settings/connections.yml").write_text(
        "connections:\n"
        "  databases:\n"
        "    omop:\n"
        "      driver: postgres\n"
        "      password: a2omop-dev-secret\n"
        '      user: env("DB_USER")\n'
        "    warehouse:\n"
        '      password: env("WH_PASSWORD")\n'
        '      api_key: env("WH_KEY", "fallback-key")\n'
        "      token: ''\n"
        '      secret: !expr Sys.getenv("WH_SECRET")\n'
        "      pwd: 1234\n",
        encoding="utf-8",
    )
    result = fw.git_security_audit(check_git_history=False)
    secrets = result.findings["connection_secrets"]
    assert list(secrets["key"]) == [
        "connections.databases.omop.password",
        "connections.databases.warehouse.api_key",
        "connections.databases.warehouse.pwd",
    ]
    assert set(secrets["file"]) == {"settings/connections.yml"}
    assert result.summary.set_index("check").loc["connection_secrets", "status"] == "warning"
    report = capsys.readouterr().out
    assert "connections.databases.omop.password (not tracked)" in report
    assert "a2omop-dev-secret" not in report
    git(repo, "add", "settings")
    result = fw.git_security_audit(check_git_history=False, verbose=False)
    assert result.summary.set_index("check").loc["connection_secrets", "status"] == "fail"
    assert not result.passed


def test_tracked_data_with_identifier_columns_warns(repo: Path) -> None:
    # Ports 2026-11-07: real patient rows (DOB, ZIP) were committed in a standard project
    (repo / "inputs/intermediate").mkdir(parents=True)
    (repo / "inputs/intermediate/patients.csv").write_text(
        "patient_id,DOB,zip_code,los\n1,2020-01-01,21205,3\n", encoding="utf-8"
    )
    pd.DataFrame({"firstName": ["a"], "birth_date": ["2020-01-01"]}).to_parquet(
        repo / "inputs/intermediate/names.parquet"
    )
    (repo / "inputs/intermediate/sites.csv").write_text("site_name,n\na,1\n", encoding="utf-8")
    (repo / "outputs/public/tables/summary.csv").write_text("zip3,n\n212,4\n", encoding="utf-8")
    git(repo, "add", "-f", "inputs/intermediate", "outputs")
    result = fw.git_security_audit(check_git_history=False, verbose=False)
    found = result.findings["identifier_columns"].set_index("file")
    assert set(found.index) == {
        "inputs/intermediate/patients.csv",
        "inputs/intermediate/names.parquet",
    }
    assert found.loc["inputs/intermediate/patients.csv", "columns"] == "DOB, zip_code"
    assert found.loc["inputs/intermediate/names.parquet", "kinds"] == "name, dob"
    assert result.summary.set_index("check").loc["identifier_columns", "status"] == "warning"
    assert result.passed


def test_identifier_names() -> None:
    from framework._identifiers import identifier_columns

    columns = [
        "patientDOB", "date_of_birth", "BirthDate", "birth_dt", "birth_year", "ZIP", "zip5",
        "postal_code", "zip3", "SSN", "mrn", "MedicalRecordNumber", "last_name", "site_name",
        "zipper", "dobutamine",
    ]  # fmt: skip
    assert identifier_columns(columns) == [
        ("patientDOB", "dob"),
        ("date_of_birth", "dob"),
        ("BirthDate", "dob"),
        ("birth_dt", "dob"),
        ("ZIP", "zip"),
        ("zip5", "zip"),
        ("postal_code", "zip"),
        ("SSN", "ssn"),
        ("mrn", "mrn"),
        ("MedicalRecordNumber", "mrn"),
        ("last_name", "name"),
    ]
    assert identifier_columns(["first_name", "last_name", "site"]) == []


def test_history_flags_inputs_folders_identifiers_and_renames(repo: Path) -> None:
    # A standard project's inputs, committed (peanuts' patient CSVs)
    (repo / ".gitignore").write_text(".env\n", encoding="utf-8")
    (repo / "inputs/intermediate").mkdir(parents=True)
    (repo / "inputs/intermediate/visits.csv").write_text("visit\n1\n", encoding="utf-8")
    (repo / "reference").mkdir()
    (repo / "reference/results.csv").write_text("patient_name,dob,result\n", encoding="utf-8")
    (repo / "reference/counts.csv").write_text("county,n\n", encoding="utf-8")
    (repo / "old.csv").write_text("id\n1\n", encoding="utf-8")
    git(repo, "add", "inputs/intermediate", "reference", "old.csv", ".gitignore")
    git(repo, "commit", "-qm", "data")
    (repo / "secret").mkdir()
    git(repo, "mv", "old.csv", "secret/moved.csv")
    git(repo, "commit", "-qm", "move")
    history = fw.git_security_audit(verbose=False).findings["git_history"]
    reasons = dict(zip(history["file"], history["reason"], strict=False))
    assert reasons["inputs/intermediate/visits.csv"] == "inputs folder"
    assert reasons["reference/results.csv"].startswith("identifier columns: ")
    assert "reference/counts.csv" not in reasons
    assert reasons["secret/moved.csv"] == "private folder"
    assert "renamed" in set(history["action"])


def test_history_finds_non_ascii_paths(repo: Path) -> None:
    (repo / ".gitignore").write_text(".env\n", encoding="utf-8")
    git(repo, "add", "-f", "inputs/private/raw/people.csv")
    (repo / "inputs/private/raw/données.csv").write_text("id\n1\n", encoding="utf-8")
    git(repo, "add", "-f", "inputs/private/raw/données.csv", ".gitignore")
    git(repo, "commit", "-qm", "data")
    history = fw.git_security_audit(verbose=False).findings["git_history"]
    assert "inputs/private/raw/données.csv" in set(history["file"])


def test_history_of_a_project_inside_a_larger_repository(tmp_path: Path, repo: Path) -> None:
    """Paths are the project's, and other folders of the repository aren't reported."""
    outer = tmp_path / "outer"
    project = outer / "study"
    # Copied, not moved: Windows can't move the working folder or git's read-only objects
    shutil.copytree(repo, project, ignore=shutil.ignore_patterns(".git"))
    (project / "settings.yml").write_text(
        "default:\n  directories:\n    inputs_private_raw: data/restricted\n", encoding="utf-8"
    )
    (project / "data/restricted").mkdir(parents=True)
    (project / "data/restricted/ids.csv").write_text("id\n1\n", encoding="utf-8")
    (outer / "other/inputs").mkdir(parents=True)
    (outer / "other/inputs/theirs.csv").write_text("x\n1\n", encoding="utf-8")
    git(outer, "init", "-q")
    git(outer, "add", "-f", ".")
    git(outer, "commit", "-qm", "init")
    os.chdir(project)
    history = fw.git_security_audit(verbose=False).findings["git_history"]
    reasons = dict(zip(history["file"], history["reason"], strict=False))
    assert reasons.get("data/restricted/ids.csv") == "private folder"
    assert not [name for name in reasons if "theirs" in name]


def test_orphans_skip_known_folders_json_and_hidden_folders(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = repo / "settings.yml"
    settings.write_text(
        settings.read_text(encoding="utf-8")
        + "  extra_directories:\n    - {key: hades, label: hades, path: hades}\n",
        encoding="utf-8",
    )
    for path in ("hades/cohort.csv", "cohorts/def.json", ".vite/deps/x.csv", "misc/a.csv"):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text("x\n", encoding="utf-8")
    (repo / "misc/b.csv").write_text("x\n", encoding="utf-8")
    result = fw.git_security_audit(check_git_history=False)
    assert list(result.findings["orphaned_files"]["path"]) == ["misc/a.csv", "misc/b.csv"]
    assert "misc/ (2 files)" in capsys.readouterr().out
    # Asked for, JSON counts
    asked = fw.git_security_audit(check_git_history=False, verbose=False, extensions=["json"])
    assert list(asked.findings["orphaned_files"]["path"]) == ["cohorts/def.json"]


def test_env_on_a_credential_follows_framework_clouds_rule() -> None:
    from framework.security import _literal_secret, _secret_keys, credential_key

    for value in (
        'env("DB_PASSWORD")',
        "env('DB_PASSWORD')",
        'env("DB_PASSWORD", "")',
        "env('DB_PASSWORD', '')",
        ' env( "DB_PASSWORD" ,  "" ) ',
    ):
        assert not _literal_secret(value), value
    for value in ('env("DB_PASSWORD", "hunter2")', "env('DB_PASSWORD', 'hunter2')", "hunter2"):
        assert _literal_secret(value), value
    assert _literal_secret("env(DB_PASSWORD)")

    keys = ["password", "db_passwd", "pwd", "client_secret", "token", "access_key", "accessKey"]
    keys += ["api_key", "apikey", "private_key", "credential", "credentials_file"]
    assert all(credential_key(k) for k in keys)
    assert not any(credential_key(k) for k in ("user", "host", "database", "schema", "keyring"))

    found = _secret_keys(
        {
            "connections": {
                "databases": {
                    "db": {
                        "password": "env('DB_PASSWORD', '')",
                        "private_key": 'env("DB_KEY", "-----BEGIN")',
                        "credential": "env('DB_CRED')",
                    }
                }
            }
        },
        "",
        False,
    )
    assert found == ["connections.databases.db.private_key"]


def test_upgrade_keeps_an_env_calls_variable_in_the_spec() -> None:
    from framework.upgrade import _spec_connections

    connections = _spec_connections(
        {
            "databases": {
                "db": {
                    "driver": "postgres",
                    "password": 'env("DB_PASSWORD", "fallback")',
                    "token": "env('DB_TOKEN', '')",
                }
            }
        }
    )
    assert connections["databases"]["db"]["password"] == 'env("DB_PASSWORD")'
    assert connections["databases"]["db"]["token"] == "env('DB_TOKEN', '')"


def test_gitignore_coverage_asks_git_so_negated_folders_still_ignore_files(repo: Path) -> None:
    # fore: inputs/** with !inputs/*/ keeps folders visible and their files ignored
    (repo / ".gitignore").write_text(
        ".env\ninputs/**\n!inputs/*/\n!inputs/*/.gitkeep\n", encoding="utf-8"
    )
    (repo / "settings.yml").write_text(
        "default:\n  project_type: project_sensitive\n  directories:\n"
        "    inputs_private_raw: inputs/raw\n",
        encoding="utf-8",
    )
    (repo / "inputs/raw").mkdir(parents=True)
    (repo / "inputs/raw/dictionary.csv").write_text("a,b\n", encoding="utf-8")
    (repo / "inputs/raw/.gitkeep").write_text("", encoding="utf-8")
    git(repo, "add", "-f", "inputs/raw/.gitkeep")
    result = fw.git_security_audit(check_git_history=False, verbose=False)
    assert result.findings["gitignore_coverage"].empty
    assert result.findings["private_data_exposure"].empty

    # A rule that really leaves a data file out of .gitignore still fails
    (repo / ".gitignore").write_text(
        ".env\ninputs/**\n!inputs/*/\n!inputs/raw/*.csv\n", encoding="utf-8"
    )
    result = fw.git_security_audit(check_git_history=False, verbose=False)
    assert list(result.findings["gitignore_coverage"]["file"]) == ["inputs/raw/dictionary.csv"]


def test_placeholders_in_private_folders_are_not_exposed_data(repo: Path) -> None:
    from framework.security import placeholder_file

    (repo / "settings.yml").write_text(
        "default:\n  project_type: project_sensitive\n  directories:\n"
        "    inputs_private_raw: data-files\n"
        "    outputs_private_figures: outputs/private/figures\n",
        encoding="utf-8",
    )
    (repo / "data-files").mkdir()
    (repo / "outputs/private/figures").mkdir(parents=True)
    (repo / "data-files/.gitignore").write_text("*\n*/\n!.gitignore\n", encoding="utf-8")
    (repo / "outputs/private/figures/.gitkeep").write_text("", encoding="utf-8")
    (repo / "outputs/private/figures/notes.txt").write_text("not empty\n", encoding="utf-8")
    git(repo, "add", "-f", "data-files/.gitignore", "outputs/private/figures")
    result = fw.git_security_audit(check_git_history=False, verbose=False)
    assert list(result.findings["private_data_exposure"]["file"]) == [
        "outputs/private/figures/notes.txt"
    ]
    assert placeholder_file(repo, "data-files/.gitignore")
    assert placeholder_file(repo, "outputs/private/figures/.gitkeep")
    assert not placeholder_file(repo, "outputs/private/figures/notes.txt")
    (repo / "outputs/private/figures/.gitkeep").write_text("keep me\n", encoding="utf-8")
    assert not placeholder_file(repo, "outputs/private/figures/.gitkeep")
    # Deleted in the working tree: the size comes from the index
    (repo / "data-files/.gitignore").unlink()
    assert placeholder_file(repo, "data-files/.gitignore")


def test_files_marked_reviewed_are_reported_as_reviewed(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / ".gitignore").write_text(".env\n", encoding="utf-8")
    (repo / "settings.yml").write_text(
        "default:\n  project_type: project_sensitive\n  directories:\n"
        "    inputs_public_raw: inputs/public/raw\n"
        "    inputs_private_raw: inputs/private/raw\n"
        "  security:\n    sensitive: true\n    reviewed:\n"
        '      - inputs/public/\n      - "**/*_synthetic_*.csv"\n',
        encoding="utf-8",
    )
    (repo / "inputs/public/raw").mkdir(parents=True)
    (repo / "synthetic").mkdir()
    (repo / "inputs/public/raw/lookup.csv").write_text("site,patient_count\n", encoding="utf-8")
    (repo / "synthetic/peanuts_synthetic_patients.csv").write_text("id,dob\n", encoding="utf-8")
    (repo / "inputs/private/raw/real.csv").write_text("id,dob\n", encoding="utf-8")
    git(repo, "add", "-f", ".")
    git(repo, "commit", "-qm", "data")

    result = fw.git_security_audit()
    history = result.findings["git_history"]
    assert "synthetic/peanuts_synthetic_patients.csv" not in set(history["file"])
    assert "inputs/private/raw/real.csv" in set(history["file"])
    exposure = set(result.findings["private_data_exposure"]["file"])
    assert "inputs/private/raw/real.csv" in exposure
    reviewed = result.findings["reviewed"]
    assert set(reviewed["file"]) == {
        "inputs/public/raw/lookup.csv",
        "synthetic/peanuts_synthetic_patients.csv",
    }
    assert {"git_history", "identifier_columns"} <= set(reviewed["check"])
    synthetic = reviewed[reviewed["file"] == "synthetic/peanuts_synthetic_patients.csv"]
    assert synthetic["pattern"].iloc[0] == "**/*_synthetic_*.csv"
    assert "REVIEWED: 2 file(s) marked safe in settings" in capsys.readouterr().out
    identifiers = set(result.findings["identifier_columns"]["file"])
    assert "synthetic/peanuts_synthetic_patients.csv" not in identifiers


def test_reviewed_patterns_match_files_folders_and_globs() -> None:
    from framework.security import reviewed_match, reviewed_patterns

    patterns = ["inputs/public", "vocab/*.csv", "**/omop_*.csv"]
    paths = [
        "inputs/public/raw/a.csv",
        "vocab/CONCEPT.csv",
        "x/y/omop_vocab.csv",
        "notes.csv",
        "inputs/publication.csv",
    ]
    assert [reviewed_match(p, patterns) for p in paths] == [*patterns, None, None]
    assert reviewed_match("notes.csv", ["./notes.csv"]) is None
    found = reviewed_patterns({"security": {"reviewed": ["./notes.csv", "/a/"]}})
    assert found == ["notes.csv", "a/"]
    assert reviewed_match("a/b.csv", found) == "a/"
