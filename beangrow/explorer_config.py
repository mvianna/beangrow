#!/usr/bin/env python3
"""TOML-based configuration for the interactive returns explorer.

Mirrors config_new.py's dataclass + tomllib loading style. Column entries and
grouping dimensions only carry a *name* for their calculation/grouping
function; the function itself lives in the registry (explorer_registry.py)
and is resolved lazily, so a typo in the TOML surfaces as a clear KeyError
when the page is built rather than silently doing nothing.

A table row is a *group* of cash flows (all of a given investment_id, all of
a given sector, ...), not a single cash flow -- exactly one grouping
dimension is active at a time (see GroupingConfig), plus a single date-range
control that narrows the window used to compute each row's IRR/Dietz.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional
import tomllib

VALID_COLUMN_TYPES = {"date", "string", "number", "bool", "percent"}


@dataclass
class ColumnConfig:
    name: str
    label: str
    type: str
    function: str
    format: str = ""


@dataclass
class GroupingDimensionConfig:
    name: str
    label: str
    function: str
    default_selected: List[str] = field(default_factory=list)


@dataclass
class GroupingConfig:
    default: str = "investment_id"
    dimensions: List[GroupingDimensionConfig] = field(default_factory=list)


@dataclass
class DateFilterConfig:
    name: str = "date"
    label: str = "Date range"


@dataclass
class TableConfig:
    default_visible: List[str] = field(default_factory=list)
    columns: List[ColumnConfig] = field(default_factory=list)


@dataclass
class ExplorerConfig:
    table: TableConfig = field(default_factory=TableConfig)
    grouping: GroupingConfig = field(default_factory=GroupingConfig)
    date_filter: DateFilterConfig = field(default_factory=DateFilterConfig)


# Shipped defaults -- also the fallback used when explorer_config.toml is
# absent, matching the shape of the TOML file next to this module.
DEFAULT_COLUMNS: List[ColumnConfig] = [
    ColumnConfig("group_key", "Group", "string", "col_group_key"),
    ColumnConfig("member_count", "Investments", "number", "col_member_count", "%d"),
    ColumnConfig("flow_count", "Transactions", "number", "col_flow_count", "%d"),
    ColumnConfig("first_date", "First date", "date", "col_first_date", "%Y-%m-%d"),
    ColumnConfig("last_date", "Last date", "date", "col_last_date", "%Y-%m-%d"),
    ColumnConfig("currency", "Currency", "string", "col_target_currency"),
    ColumnConfig("share", "Share", "percent", "col_share", "%.2f"),
    ColumnConfig("return_total", "Return", "percent", "col_return_total", "%.2f"),
    ColumnConfig("irr_total", "IRR", "percent", "col_irr_total", "%.2f"),
    ColumnConfig("irr_exdiv", "IRR (ex-div)", "percent", "col_irr_exdiv", "%.2f"),
    ColumnConfig("irr_div", "IRR (div contribution)", "percent", "col_irr_div", "%.2f"),
    ColumnConfig("dietz_total", "Modified Dietz", "percent", "col_dietz_total", "%.2f"),
    ColumnConfig("dietz_exdiv", "Dietz (ex-div)", "percent", "col_dietz_exdiv", "%.2f"),
    ColumnConfig("dietz_div", "Dietz (div contribution)", "percent", "col_dietz_div", "%.2f"),
]

DEFAULT_VISIBLE: List[str] = [
    "group_key", "member_count", "flow_count",
    "first_date", "last_date", "share", "return_total",
    "irr_total", "dietz_total",
]

DEFAULT_GROUPING = GroupingConfig(
    default="investment_id",
    dimensions=[
        GroupingDimensionConfig("asset", "Asset", "group_by_asset", ["GLD"]),
        GroupingDimensionConfig(
            "asset_account", "Asset acct", "group_by_asset_account", []
        ),
        GroupingDimensionConfig(
            "investment_id", "Investment ID", "group_by_investment_id", ["gld"]
        ),
        GroupingDimensionConfig(
            "whole_portfolio", "Whole portfolio", "group_by_whole_portfolio", ["portfolio"]
        ),
        GroupingDimensionConfig("strategy", "Strategy", "group_by_strategy_stub", []),
        GroupingDimensionConfig("sector", "Sector", "group_by_sector_stub", []),
    ],
)

CONFIG_DIR = Path(__file__).resolve().parent


def _default_config() -> ExplorerConfig:
    return ExplorerConfig(
        table=TableConfig(list(DEFAULT_VISIBLE), list(DEFAULT_COLUMNS)),
        grouping=GroupingConfig(
            default=DEFAULT_GROUPING.default,
            dimensions=[
                GroupingDimensionConfig(d.name, d.label, d.function, list(d.default_selected))
                for d in DEFAULT_GROUPING.dimensions
            ],
        ),
        date_filter=DateFilterConfig(),
    )


def _require_str(section: str, data: Dict[str, object], key: str) -> str:
    if key not in data:
        msg = f"{section} is missing required field '{key}'."
        raise ValueError(msg)
    value = data[key]
    if not isinstance(value, str):
        msg = f"{section}.{key} must be a string, got {value!r}."
        raise ValueError(msg)
    return value


def _parse_column(index: int, raw: object) -> ColumnConfig:
    section = f"table.columns[{index}]"
    if not isinstance(raw, dict):
        msg = f"{section} must be a TOML table."
        raise ValueError(msg)
    column = ColumnConfig(
        name=_require_str(section, raw, "name"),
        label=_require_str(section, raw, "label"),
        type=_require_str(section, raw, "type"),
        function=_require_str(section, raw, "function"),
        format=raw.get("format", ""),
    )
    if column.type not in VALID_COLUMN_TYPES:
        msg = f"{section}.type must be one of {sorted(VALID_COLUMN_TYPES)}, got {column.type!r}."
        raise ValueError(msg)
    return column


def _parse_string_list(section: str, raw: object) -> List[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(v, str) for v in raw):
        msg = f"{section} must be a list of strings."
        raise ValueError(msg)
    return list(raw)


def _parse_grouping_dimension(index: int, raw: object) -> GroupingDimensionConfig:
    section = f"grouping.dimensions[{index}]"
    if not isinstance(raw, dict):
        msg = f"{section} must be a TOML table."
        raise ValueError(msg)
    return GroupingDimensionConfig(
        name=_require_str(section, raw, "name"),
        label=_require_str(section, raw, "label"),
        function=_require_str(section, raw, "function"),
        default_selected=_parse_string_list(
            f"{section}.default_selected", raw.get("default_selected")
        ),
    )


def _parse_grouping(data: Dict[str, object]) -> GroupingConfig:
    grouping_data = data.get("grouping", {})
    if not isinstance(grouping_data, dict):
        msg = "grouping must be a TOML table."
        raise ValueError(msg)
    default = grouping_data.get("default", DEFAULT_GROUPING.default)
    if not isinstance(default, str):
        msg = "grouping.default must be a string."
        raise ValueError(msg)
    raw_dimensions = grouping_data.get("dimensions", [])
    if not isinstance(raw_dimensions, list):
        msg = "grouping.dimensions must be an array of tables ([[grouping.dimensions]])."
        raise ValueError(msg)
    dimensions = [_parse_grouping_dimension(i, raw) for i, raw in enumerate(raw_dimensions)]
    names = {d.name for d in dimensions}
    if dimensions and default not in names:
        msg = f"grouping.default {default!r} does not match any grouping.dimensions name."
        raise ValueError(msg)
    return GroupingConfig(default=default, dimensions=dimensions)


def _parse_date_filter(data: Dict[str, object]) -> DateFilterConfig:
    date_filter_data = data.get("date_filter", {})
    if not isinstance(date_filter_data, dict):
        msg = "date_filter must be a TOML table."
        raise ValueError(msg)
    return DateFilterConfig(
        name=date_filter_data.get("name", "date"),
        label=date_filter_data.get("label", "Date range"),
    )


def load_explorer_config(config_dir: Optional[Path] = None) -> ExplorerConfig:
    """Load explorer_config.toml from next to this module.

    Falls back to the built-in defaults above (mirroring the shipped TOML)
    if the file doesn't exist, same posture as config_new.load_reporting_config().
    """
    config_path = (config_dir or CONFIG_DIR) / "explorer_config.toml"

    if not config_path.exists():
        return _default_config()

    with config_path.open("rb") as f:
        data = tomllib.load(f)

    table_data = data.get("table", {})
    if not isinstance(table_data, dict):
        msg = "table must be a TOML table."
        raise ValueError(msg)

    default_visible = _parse_string_list(
        "table.default_visible", table_data.get("default_visible")
    ) or list(DEFAULT_VISIBLE)

    raw_columns = table_data.get("columns", [])
    if not isinstance(raw_columns, list):
        msg = "table.columns must be an array of tables ([[table.columns]])."
        raise ValueError(msg)
    columns = [_parse_column(i, raw) for i, raw in enumerate(raw_columns)]

    return ExplorerConfig(
        table=TableConfig(default_visible=default_visible, columns=columns),
        grouping=_parse_grouping(data),
        date_filter=_parse_date_filter(data),
    )
