"""Regression tests for file, catalog, cache and transaction boundaries."""

from __future__ import annotations

import sqlite3
import tomllib
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

import framework as fw
from framework import data_registry, db, packages, publish_bundle, sync_all

FRAME = pd.DataFrame({"a": [1], "b": [2]})


def test_html_bundle_filters_supporting_files(project: Path) -> None:
    page = project / "deck.html"
    page.write_text("slide")
    assets = project / "deck_files/lib"
    assets.mkdir(parents=True)
    for name in (".env", ".env.local", "style.css"):
        (assets / name).write_text("dummy")
    bundle = project / "bundle"
    publish_bundle.build_bundle(page, bundle)
    assert sorted(p.name for p in (bundle / "deck_files/lib").iterdir()) == ["style.css"]


def test_sensitive_upgrade_keeps_split_settings(project: Path) -> None:
    (project / "settings.yml").write_text(
        "default:\n  language: python\n  security: security.yml\n"
    )
    security = project / "security.yml"
    security.write_text("default:\n  security:\n    sensitive: true\n    notes: keep\n")
    fw.upgrade(dry_run=False)
    assert fw.settings("security.sensitive") is True
    assert "security: security.yml" in (project / "settings.yml").read_text()
    assert fw.settings("security.notes") == "keep"


def test_locked_cache_cleanup(project: Path) -> None:
    path = project / "outputs/cache/held.parquet"
    fw.data_save(FRAME, "outputs/cache/held.parquet", locked=True, force=True)
    before = path.read_bytes()
    with pytest.raises(fw.IntegrityError):
        fw.cache_remember("held", lambda: 7, file=path, refresh=True)
    with pytest.raises(fw.IntegrityError):
        fw.cache_forget("held")
    with pytest.raises(fw.IntegrityError):
        fw.cache_flush()
    assert path.read_bytes() == before


def test_failed_refresh_preserves_cache(project: Path) -> None:
    fw.cache("safe", 1)
    with pytest.raises(ZeroDivisionError):
        fw.cache_remember("safe", lambda: 1 / 0, refresh=True)
    assert fw.cache_get("safe") == 1


def test_output_checks_cover_copy_and_move(project: Path) -> None:
    source = project / "summary.csv"
    source.write_text("a\n2\n")
    fw.data_save(FRAME, "outputs/reports/summary.csv", locked=True, force=True)
    with pytest.raises(fw.IntegrityError):
        fw.save_report(source)
    fw.data_add(source, name="source", locked=True)
    with pytest.raises(fw.IntegrityError):
        fw.save_report(source, name="other", move=True)
    assert source.exists()


@pytest.mark.parametrize(
    ("local", "remote"), [("survey", "survey.clean"), ("survey.clean", "survey")]
)
def test_registry_refuses_parent_collisions(
    project: Path, monkeypatch: pytest.MonkeyPatch, local: str, remote: str
) -> None:
    fw.data_save(FRAME, "./local.csv")
    fw.data_add("local.csv", name=local)
    before = (project / "settings.yml").read_bytes()
    monkeypatch.setattr(
        data_registry, "_call", lambda *_: {"entries": [{"name": remote, "path": "clean.csv"}]}
    )
    with pytest.raises(fw.FrameworkError, match="conflict"):
        data_registry._pull_plan(project, "server", "token", False)
    assert (project / "settings.yml").read_bytes() == before


def test_failed_metadata_write_preserves_value_and_dependencies(project: Path) -> None:
    fw.cache("fit", "old", depends_on={"k": 1})
    with db.connect() as con:
        con.execute(
            "CREATE TRIGGER fail BEFORE UPDATE ON meta BEGIN SELECT RAISE(ABORT, 'stop'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        fw.cache("fit", "new", depends_on={"k": 2})
    assert fw.cache_remember("fit", lambda: "miss", depends_on={"k": 1}) == "old"


@pytest.mark.parametrize("relock", [True, False])
def test_unlock_by_path_updates_named_record(project: Path, relock: bool) -> None:
    fw.data_save(FRAME, "./input.csv")
    fw.data_add("input.csv", name="sample", locked=True)
    changed = FRAME + 1
    fw.data_save(changed, "./input.csv", unlock=True, locked=relock)
    assert fw.data_info("sample").locked is relock
    pd.testing.assert_frame_equal(fw.data_read("sample"), changed)


def test_catalog_edit_preserves_environments(project: Path) -> None:
    (project / "settings.yml").write_text("default:\n  data: catalog.yml\n")
    split = project / "catalog.yml"
    split.write_text("default:\n  data:\n    survey: survey.csv\ntest:\n  data: {} # keep\n")
    fw.data_save(FRAME, "survey", locked=True)
    assert fw.data_info("survey").locked
    assert "# keep" in split.read_text()
    assert fw.data_list()["name"].tolist() == ["survey"]


def test_restored_dependency_invalidates_fallback(project: Path) -> None:
    source = project / "source"
    source.write_text("a")
    fw.cache("result", 1, depends_on="source")
    source.unlink()
    with pytest.warns(fw.CacheWarning):
        assert fw.cache_remember("result", lambda: 2) == 2
    source.write_text("a")
    with pytest.warns(fw.CacheWarning):
        assert fw.cache_get("result") is None


def test_package_edit_preserves_extras_and_comments(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(packages, "_uv", lambda: None)
    path = project / "pyproject.toml"
    path.write_text('[project]\ndependencies = ["framework-py[excel]"] # keep\n')
    fw.package_add("numpy", install=False)
    assert tomllib.loads(path.read_text())["project"]["dependencies"] == [
        "framework-py[excel]",
        "numpy",
    ]
    assert "# keep" in path.read_text()


def test_sync_detects_git_refs_and_rejects_lossy_requirements(project: Path) -> None:
    row = sync_all._row("pkg @ git+https://github.com/example/pkg.git@v1")
    assert row and row["ref"] == "v1"
    assert not sync_all._same(row, {**row, "ref": "v2"})
    for spec in ["pkg[extra]", "pkg; python_version < '3.12'"]:
        (project / "pyproject.toml").write_text(f'[project]\ndependencies = ["{spec}"]\n')
        with pytest.raises(fw.FrameworkError, match="pkg"):
            sync_all._local(project, [])


def test_interrupt_rolls_back_before_connection_reuse(project: Path) -> None:
    (project / "settings.yml").write_text(
        "default:\n  connections:\n    databases:\n"
        "      demo: {driver: sqlite, database: db.sqlite}\n"
    )
    fw.db_execute("CREATE TABLE t (id INTEGER)", "demo")
    with fw.db_connect("demo") as conn:
        with pytest.raises(KeyboardInterrupt), fw.db_transaction(conn):
            conn.execute("INSERT INTO t VALUES (1)")
            raise KeyboardInterrupt
        with fw.db_transaction(conn):
            conn.execute("INSERT INTO t VALUES (2)")
    assert fw.db_query("SELECT id FROM t", "demo")["id"].tolist() == [2]


@pytest.mark.parametrize("layout", ["versioned", "root"])
def test_republish_preflights_foreign_files(project: Path, layout: str) -> None:
    source = project / "source"
    source.mkdir()
    (source / "a.txt").write_text("one")
    site = project / "site"
    deliver = (
        publish_bundle.folder_deliver
        if layout == "versioned"
        else publish_bundle.folder_deliver_root
    )
    publish_bundle.build_bundle(source, project / "first")
    deliver(project / "first", site)
    target = site / "source" if layout == "versioned" else site
    (target / "notes.txt").write_text("mine")
    (source / "notes.txt").write_text("theirs")
    (source / "a.txt").write_text("two")
    publish_bundle.build_bundle(source, project / "next")
    with pytest.raises(fw.FrameworkError):
        deliver(project / "next", site)
    assert (target / "notes.txt").read_text() == "mine"
    assert (target / "a.txt").read_text() == "one"
    assert not (target / "v/2").exists()


def test_explicit_tsv_overrides_extension(project: Path) -> None:
    (project / "settings.yml").write_text(
        "default:\n  data:\n    sample: {path: sample.txt, type: tsv}\n"
    )
    fw.data_save(FRAME, "sample")
    pd.testing.assert_frame_equal(fw.data_read("sample"), FRAME)


@pytest.mark.parametrize("value", [FRAME, 42])
def test_custom_cache_format(project: Path, value: Any) -> None:
    fw.cache("custom", value, file="custom.bin")
    if isinstance(value, pd.DataFrame):
        pd.testing.assert_frame_equal(fw.cache_get("custom"), value)
    else:
        assert fw.cache_get("custom") == value


def test_cache_writers_serialize_value_and_key(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from framework import _depends

    first_record = Event()
    second_started = Event()
    original = _depends.record

    def record(connection: sqlite3.Connection, name: str, dependencies: Any) -> None:
        assert connection.in_transaction
        if not first_record.is_set():
            first_record.set()
            assert second_started.wait(5)
        original(connection, name, dependencies)

    def second() -> None:
        assert first_record.wait(5)
        second_started.set()
        fw.cache("result", "B", depends_on={"input": "B"})

    monkeypatch.setattr(_depends, "record", record)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(fw.cache, "result", "A", depends_on={"input": "A"})
        b = pool.submit(second)
        a.result()
        b.result()
    assert fw.cache_remember("result", lambda: "miss", depends_on={"input": "B"}) == "B"
    assert fw.cache_remember("result", lambda: "A", depends_on={"input": "A"}) == "A"


def test_rollback_after_interrupted_delivery(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = project / "site"
    publish_bundle.build_bundle(FRAME, project / "first", slug="demo")
    publish_bundle.folder_deliver(project / "first", site)
    before = {p: p.read_bytes() for p in site.rglob("*") if p.is_file()}
    publish_bundle.build_bundle(FRAME + 1, project / "next", slug="demo")

    def fail(path: Path, text: str) -> None:
        raise OSError("disk error")

    monkeypatch.setattr(publish_bundle, "write_text", fail)
    with pytest.raises(OSError, match="disk error"):
        publish_bundle.folder_deliver(project / "next", site)
    assert {p: p.read_bytes() for p in site.rglob("*") if p.is_file()} == before
    assert not (site / "demo/v/2").exists()


def test_locked_notebook_asset_is_preserved(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from framework import outputs

    def render(command: list[str], source: Path) -> subprocess.CompletedProcess[str]:
        out = Path(command[command.index("--output-dir") + 1])
        (out / "report.html").write_text("new")
        assets = out / "report_files"
        assets.mkdir()
        (assets / "data.csv").write_text("new")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(outputs.shutil, "which", lambda _: "quarto")
    monkeypatch.setattr(outputs, "_render_keeping_source", render)
    notebook = project / "report.qmd"
    notebook.write_text("report")
    fw.data_save(FRAME, "outputs/notebooks/report_files/data.csv", locked=True, force=True)
    with pytest.raises(fw.IntegrityError):
        fw.save_notebook(notebook, embed_resources=False)
    assert not (project / "outputs/notebooks/report.html").exists()


def test_expired_cache_cannot_delete_locked_data(project: Path) -> None:
    fw.cache("old", FRAME, expire_after=0)
    path = project / "outputs/cache/old.parquet"
    fw.data_add(path, name="input", locked=True)
    with pytest.raises(fw.IntegrityError):
        fw.cache_get("old")
    assert path.is_file()
    assert len(fw.cache_list()) == 1


def test_caught_inner_error_cannot_commit_partial_load(project: Path) -> None:
    (project / "settings.yml").write_text(
        "default:\n  connections:\n    databases:\n"
        "      demo: {driver: sqlite, database: db.sqlite}\n"
    )
    fw.db_execute("CREATE TABLE t (id INTEGER PRIMARY KEY)", "demo")
    (project / "input.csv").write_text("id\n1\n1\n")
    with (
        fw.db_connect("demo") as conn,
        pytest.raises(fw.FrameworkError, match="rolled back"),
        fw.db_transaction(conn),
        pytest.raises(sqlite3.IntegrityError),
    ):
        fw.db_copy_from(conn, "t", "input.csv")
    assert fw.db_query("SELECT * FROM t", "demo").empty


def test_data_save_failure_leaves_previous_file(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from framework import _csv

    fw.data_save(FRAME, "./existing.csv")
    original = (project / "existing.csv").read_bytes()

    def fail(frame: pd.DataFrame, path: Path, sep: str) -> None:
        path.write_text("partial")
        raise OSError("write failed")

    monkeypatch.setattr(_csv, "write_csv", fail)
    with pytest.raises(OSError):
        fw.data_save(FRAME + 1, "./existing.csv")
    assert (project / "existing.csv").read_bytes() == original


def test_failed_database_update_restores_locked_data_and_catalog(project: Path) -> None:
    fw.data_save(FRAME, "./sample.csv")
    fw.data_add("sample.csv", name="sample", locked=True)
    before = (project / "settings.yml").read_bytes()
    with db.connect() as con:
        con.execute(
            "CREATE TRIGGER fail BEFORE UPDATE ON data BEGIN SELECT RAISE(ABORT, 'stop'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        fw.data_save(FRAME + 1, "./sample.csv", unlock=True)
    assert (project / "settings.yml").read_bytes() == before
    assert fw.data_info("sample").locked
    pd.testing.assert_frame_equal(pd.read_csv("sample.csv"), FRAME)


def test_split_catalog_concurrent_edit_is_detected(project: Path) -> None:
    from framework.settings import edit_section

    path = project / "settings.yml"
    earlier = edit_section(path, "data")
    later = edit_section(path, "data")
    earlier.values["first"] = "first.csv"
    later.values["second"] = "second.csv"
    earlier.save()
    with pytest.raises(fw.SettingsError, match="changed while editing"):
        later.save()
    assert fw.settings("data") == {"first": "first.csv"}


def test_figure_cannot_replace_locked_file(project: Path) -> None:
    class Figure:
        def savefig(self, path: Path, **kwargs: Any) -> None:
            path.write_text("overwritten")

    path = project / "outputs/figures/chart.png"
    path.parent.mkdir(parents=True)
    path.write_text("original")
    fw.data_add(path, type="csv", name="protected", locked=True)
    with pytest.raises(fw.IntegrityError):
        fw.save_figure(Figure(), "chart", format="png")
    assert path.read_text() == "original"
