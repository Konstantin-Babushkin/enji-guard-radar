"""The sheet template under config/sheet-template/ loads through the production sheet loader."""

import csv
from pathlib import Path

from enji_guard_radar.config import RadarConfig
from enji_guard_radar.sheet_settings import (
    GLOBALS_COLUMNS,
    PROJECT_COLUMNS,
    SheetData,
    allowed_global_keys,
    apply_sheet,
)

TEMPLATE = Path(__file__).resolve().parents[1] / "config" / "sheet-template"


def read_rows(name: str) -> tuple[tuple[str, ...], ...]:
    with (TEMPLATE / name).open(encoding="utf-8", newline="") as handle:
        return tuple(tuple(row) for row in csv.reader(handle))


def test_the_template_headers_are_the_tab_headers_the_loader_expects() -> None:
    assert read_rows("globals.csv")[0] == GLOBALS_COLUMNS
    assert read_rows("projects.csv")[0] == PROJECT_COLUMNS


def test_globals_lists_every_key_the_sheet_may_set_once() -> None:
    keys = [row[0] for row in read_rows("globals.csv")[1:]]
    assert sorted(keys) == sorted(allowed_global_keys())


def test_the_template_loads_to_the_defaults_plus_the_one_example_project() -> None:
    data = SheetData(projects=read_rows("projects.csv"), globals=read_rows("globals.csv"))
    merged = apply_sheet(RadarConfig(), data)
    assert len(merged.projects) == 1
    assert merged.model_copy(update={"projects": {}}) == RadarConfig()
