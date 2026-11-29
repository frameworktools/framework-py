"""publish(df, rows=): some of a table's rows, with counts and summaries over all of them."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

import framework as fw
from framework import _artifacts
from framework.errors import FrameworkError


def _table(source: Any, rows: Any) -> dict[str, Any]:
    document = _artifacts.structured(_artifacts.table_slice(source, rows))
    assert document is not None
    assert document["kind"] == "table"
    table: dict[str, Any] = document["tables"][0]
    return table


def _ids(table: dict[str, Any]) -> list[int]:
    return [row[0] for row in table["rows"]]


def test_rows_sends_the_first_rows_and_keeps_the_full_count_and_summaries() -> None:
    frame = pd.DataFrame({"id": range(1, 101), "name": [f"participant {i}" for i in range(1, 101)]})
    document = _artifacts.structured(_artifacts.table_slice(frame, 20))
    assert document is not None
    assert document["source"]["class"][0] == "pandas.DataFrame"
    table = document["tables"][0]
    assert table["row_count"] == 20 == len(table["rows"])
    assert table["total_rows"] == 100
    assert table["slice"] == {"first": 20}
    assert table["rows"][19] == [20, "participant 20"]
    assert table["columns"][0]["summary"]["count"] == 100
    assert table["columns"][0]["summary"]["max"] == 100
    assert table["columns"][1]["summary"]["distinct"] == 100
    json.dumps(document, allow_nan=False)


def test_rows_sends_both_ends_the_last_rows_or_none() -> None:
    frame = pd.DataFrame({"id": range(1, 101)})
    both = _table(frame, {"first": 3, "last": 3})
    assert both["slice"] == {"first": 3, "last": 3}
    assert _ids(both) == [1, 2, 3, 98, 99, 100]
    last = _table(frame, {"last": 5})
    assert last["slice"] == {"last": 5}
    assert _ids(last) == [96, 97, 98, 99, 100]
    profile = _table(frame, 0)
    assert profile["slice"] == {"first": 0}
    assert profile["rows"] == []
    assert profile["row_count"] == 0
    assert profile["total_rows"] == 100
    assert profile["columns"][0]["summary"]["count"] == 100


def test_a_slice_that_covers_every_row_sends_the_whole_table() -> None:
    frame = pd.DataFrame({"id": range(5)})
    assert _artifacts.table_slice(frame, 5) is frame
    assert _artifacts.table_slice(frame, {"first": 3, "last": 3}) is frame
    assert _artifacts.rows_slice(None, 5) is None
    assert _artifacts.rows_slice({"first": 4, "last": 4}, 9) == {"first": 4, "last": 4}
    assert _artifacts.rows_slice(np.int64(2), 9) == {"first": 2, "last": 0}


@pytest.mark.parametrize(
    "rows",
    [
        -1,
        1.5,
        3.0,
        "3",
        True,
        np.bool_(True),
        [1, 2],
        (3,),
        {"middle": 2},
        {},
        {"first": None},
        {"first": True, "last": 2},
        {"first": 1, "middle": None},
        {"first": [1, 2]},
        {"last": -1},
        {1: 3},
    ],
)
def test_rows_rejects_counts_it_cannot_read(rows: Any) -> None:
    with pytest.raises(FrameworkError, match="rows takes"):
        _artifacts.table_slice(pd.DataFrame({"id": range(5)}), rows)


def test_rows_applies_only_to_tables(tmp_path: Path) -> None:
    with pytest.raises(FrameworkError, match="rows applies"):
        _artifacts.table_slice(object(), 3)
    anova = pd.DataFrame({"df": [1.0], "F": [2.0], "PR(>F)": [0.1]})
    with pytest.raises(FrameworkError, match="ANOVA"):
        _artifacts.table_slice(anova, 3)


def test_an_index_and_series_slice_like_a_frame() -> None:
    frame = pd.DataFrame({"a": range(10)}, index=pd.Index(list("abcdefghij"), name="key"))
    table = _table(frame, {"last": 2})
    assert [column["name"] for column in table["columns"]] == ["key", "a"]
    assert table["rows"] == [["i", 8], ["j", 9]]
    series = _table(pd.Series(range(10), name="x"), 2)
    assert series["rows"] == [[0], [1]]
    assert series["total_rows"] == 10


def test_a_folder_destination_bundles_the_slice_and_its_csv_holds_the_sent_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib

    site = tmp_path / "published"
    config = {
        "publish": {
            "default": "lab",
            "destinations": {"lab": {"driver": "folder", "path": str(site)}},
        }
    }
    monkeypatch.setattr(
        importlib.import_module("framework.settings"),
        "settings_read",
        lambda *_args, **_kwargs: config,
    )
    monkeypatch.setattr("framework.storage.settings_read", lambda *_args, **_kwargs: config)
    monkeypatch.setattr("framework.cloud.project_token", lambda: None)
    fw.publish(pd.DataFrame({"id": range(1, 51)}), slug="ids", rows={"first": 2, "last": 2})
    target = site / "ids"
    representation = json.loads((target / "representation.json").read_text())
    table = representation["tables"][0]
    assert table["slice"] == {"first": 2, "last": 2}
    assert table["total_rows"] == 50
    assert list(pd.read_csv(target / "data.csv")["id"]) == [1, 2, 49, 50]
    manifest = json.loads((target / "artifact.json").read_text())
    assert manifest["source"]["class"][0] == "pandas.DataFrame"


def test_rows_with_a_file_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "table.csv"
    path.write_text("a\n1\n", encoding="utf-8")
    with pytest.raises(FrameworkError, match="not files"):
        fw.publish(path, rows=1, to="cloud")


@pytest.mark.parametrize("rows", [3, 0])
def test_a_sensitive_project_still_confirms_a_slice_and_a_profile(
    project: Path, monkeypatch: pytest.MonkeyPatch, rows: int
) -> None:
    monkeypatch.setattr("framework.cloud.project_token", lambda: None)
    (project / "settings.yml").write_text(
        "default:\n  project_name: Test\n  security:\n    sensitive: true\n"
        "  publish:\n    default: site\n    destinations:\n"
        "      site: {driver: folder, path: site, visibility: public}\n",
        encoding="utf-8",
    )
    with pytest.raises(FrameworkError, match="include_private=True"):
        fw.publish(pd.DataFrame({"n": range(10)}), slug="counts", rows=rows)
    assert not (project / "site").exists()


@pytest.mark.parametrize("to", ["bucket", None])
def test_a_storage_bucket_refuses_rows(
    project: Path, monkeypatch: pytest.MonkeyPatch, to: str | None
) -> None:
    monkeypatch.setattr("framework.storage.bucket_configs", lambda: {"lab": {"bucket": "b"}})
    with pytest.raises(FrameworkError, match="works with Framework Cloud and bundle destinations"):
        fw.publish(pd.DataFrame({"id": range(10)}), rows=3, to=to)
