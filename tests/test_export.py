import csv
import json
from pathlib import Path
from typing import ClassVar

import pytest
from pydantic import BaseModel

from instagram_scrapers.export import Row, check_outputs, write_outputs


class _Result(BaseModel):
    csv_columns: ClassVar[tuple[str, ...]] = ("name", "count")
    name: str

    def csv_rows(self) -> list[Row]:
        return [{"name": self.name, "count": 2}, {"name": "ü✓", "count": None}]

    def markdown(self) -> str:
        return f"# {self.name}\n"


def test_writes_by_suffix(tmp_path: Path) -> None:
    result = _Result(name="report")
    paths = [tmp_path / "r.csv", tmp_path / "r.json", tmp_path / "r.md"]
    write_outputs(result, paths=paths)
    with paths[0].open(encoding="utf-8-sig", newline="") as handle:
        assert list(csv.DictReader(handle)) == [
            {"name": "report", "count": "2"},
            {"name": "ü✓", "count": ""},
        ]
    assert json.loads(paths[1].read_text()) == {"name": "report"}
    assert paths[2].read_text() == "# report\n"


def test_unknown_suffix_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"\.csv, \.json, \.md"):
        check_outputs([tmp_path / "r.xlsx"])


def test_empty_rows_still_write_the_header(tmp_path: Path) -> None:
    class Empty(_Result):
        def csv_rows(self) -> list[Row]:
            return []

    path = tmp_path / "r.csv"
    write_outputs(Empty(name="x"), paths=[path])
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        assert list(reader) == []
        assert reader.fieldnames == ["name", "count"]


def test_csv_neutralizes_formula_cells(tmp_path: Path) -> None:
    class Risky(_Result):
        csv_columns: ClassVar[tuple[str, ...]] = ("text", "n")

        def csv_rows(self) -> list[Row]:
            return [
                {"text": '=HYPERLINK("http://x")', "n": -5},
                {"text": "+1 me", "n": 0},
                {"text": "-x", "n": 1},
                {"text": "@friend win", "n": 2},
                {"text": "\tx", "n": 3},
                {"text": "plain", "n": 4},
            ]

    path = tmp_path / "r.csv"
    write_outputs(Risky(name="x"), paths=[path])
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert [r["text"] for r in rows] == [
        '\'=HYPERLINK("http://x")',
        "'+1 me",
        "'-x",
        "'@friend win",
        "'\tx",
        "plain",
    ]
    assert rows[0]["n"] == "-5"
