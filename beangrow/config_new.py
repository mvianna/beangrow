#!/usr/bin/env python3
"""New TOML-based configuration for beangrow."""

from __future__ import annotations
from pathlib import Path
from dataclasses import dataclass, field
from typing import List, Dict, Optional
import copy
import datetime
import re
import tomllib

from beangrow import config_pb2


@dataclass
class MetadataGroupConfig:
    name: str
    key: str
    allowed_values: Optional[List[str]] = None
    report_name_template: str = "by_{meta_key}/{value}"


@dataclass
class AssetClassConfig:
    classes: List[str]


DEFAULT_ACCOUNT_CASH_PATTERNS = {
    "cash_liquidation_pt": r"Liquida[cç][aã]o",
    "cash_word": r"Cash",
    "cash_cc_inv": r"Cc-inv",
    "cash_liquidation_suffix": r":Liquida",
}

DEFAULT_ACCOUNT_DIVIDEND_PATTERNS = {
    "dividend_en": r"Dividend",
    "dividend_pt": r"Dividendo",
}

DEFAULT_ACCOUNT_INCOME_PATTERNS = {
    "default_income_prefix": r"^Income:",
}

DEFAULT_ACCOUNT_INCOME_OPTION_PATTERNS: Dict[str, str] = {}

DEFAULT_ACCOUNT_INCOME_UNDERLYING_PATTERNS: Dict[str, str] = {}

DEFAULT_ACCOUNT_EXPENSES_PATTERNS = {
    "default_expenses_prefix": r"^Expenses:",
}

DEFAULT_TICKER_UNDERLYING_PATTERNS = {
    "leading_letters": r"^([A-Za-z]+)",
}

DEFAULT_ASSET_CLASS_PATTERNS = {
    "futures": {
        "suffix_f": r"F$",
        "suffix_fut": r"FUT$",
    },
    "options": {
        "suffix_c": r"C$",
        "suffix_p": r"P$",
        "contains_call_put_markers": r"C.*P|P.*C",
    },
    "etfs": {
        "contains_etf": r"ETF",
        "known_etf_tickers": r"^(ITOT|VEA|VHT|VBMPX|GLD)$",
    },
    "fixed_income": {
        "contains_b": r"B",
        "known_fixed_income_tickers": r"^(VBMPX)$",
    },
}


def _copy_pattern_map(patterns: Dict[str, str]) -> Dict[str, str]:
    return dict(patterns)


def _copy_nested_pattern_map(
    patterns: Dict[str, Dict[str, str]],
) -> Dict[str, Dict[str, str]]:
    return copy.deepcopy(patterns)


def _validate_named_patterns(section_name: str, patterns: Dict[str, str]) -> Dict[str, str]:
    validated: Dict[str, str] = {}
    for pattern_name, pattern in patterns.items():
        if not isinstance(pattern_name, str):
            msg = f"{section_name} contains a non-string pattern name: {pattern_name!r}"
            raise ValueError(msg)
        if not isinstance(pattern, str):
            msg = f"{section_name}.{pattern_name} must be a string regex."
            raise ValueError(msg)
        try:
            re.compile(pattern)
        except re.error as exc:
            msg = f"Invalid regex for {section_name}.{pattern_name}: {exc}"
            raise ValueError(msg) from exc
        validated[pattern_name] = pattern
    return validated


def _load_named_patterns(
    data: Dict[str, object],
    key: str,
    default_patterns: Dict[str, str],
    section_name: str,
) -> Dict[str, str]:
    if key not in data:
        return _copy_pattern_map(default_patterns)
    raw_patterns = data[key]
    if not isinstance(raw_patterns, dict):
        msg = f"{section_name} must be a TOML table of named regex strings."
        raise ValueError(msg)
    return _validate_named_patterns(section_name, raw_patterns)


def combine_named_patterns(patterns: Dict[str, str]) -> Optional[str]:
    """Combine multiple named regexes into a single alternation."""
    if not patterns:
        return None
    return "|".join(f"(?:{pattern})" for pattern in patterns.values())


@dataclass
class AccountPatternConfig:
    cash: Dict[str, str] = field(
        default_factory=lambda: _copy_pattern_map(DEFAULT_ACCOUNT_CASH_PATTERNS)
    )
    dividend: Dict[str, str] = field(
        default_factory=lambda: _copy_pattern_map(DEFAULT_ACCOUNT_DIVIDEND_PATTERNS)
    )
    income: Dict[str, str] = field(
        default_factory=lambda: _copy_pattern_map(DEFAULT_ACCOUNT_INCOME_PATTERNS)
    )
    income_option: Dict[str, str] = field(
        default_factory=lambda: _copy_pattern_map(DEFAULT_ACCOUNT_INCOME_OPTION_PATTERNS)
    )
    income_underlying: Dict[str, str] = field(
        default_factory=lambda: _copy_pattern_map(DEFAULT_ACCOUNT_INCOME_UNDERLYING_PATTERNS)
    )
    expenses: Dict[str, str] = field(
        default_factory=lambda: _copy_pattern_map(DEFAULT_ACCOUNT_EXPENSES_PATTERNS)
    )


@dataclass
class TickerPatternConfig:
    underlying: Dict[str, str] = field(
        default_factory=lambda: _copy_pattern_map(DEFAULT_TICKER_UNDERLYING_PATTERNS)
    )
    asset_class: Dict[str, Dict[str, str]] = field(
        default_factory=lambda: _copy_nested_pattern_map(DEFAULT_ASSET_CLASS_PATTERNS)
    )


@dataclass
class MatchingConfig:
    account_patterns: AccountPatternConfig = field(default_factory=AccountPatternConfig)
    ticker_patterns: TickerPatternConfig = field(default_factory=TickerPatternConfig)


@dataclass
class SchemaConfig:
    investment_id_meta_key: str = "investment_id"


@dataclass
class ExerciseConfig:
    enabled: bool = False
    split_mode: str = "option"


@dataclass
class InferenceConfig:
    exercise: ExerciseConfig = field(default_factory=ExerciseConfig)


@dataclass
class ReportPrefixConfig:
    ticker: str = "by_ticker/{ticker}"
    underlying: str = "by_underlying/{underlying}"
    asset_class: str = "by_asset_class/{asset_class}"
    whole_portfolio: str = "whole_portfolio"


@dataclass
class GroupTemplateConfig:
    metadata_value_slugify: bool = False
    unknown_metadata_value: str = "unknown"


@dataclass
class GroupingConfig:
    metadata_groups: List[MetadataGroupConfig] = field(default_factory=list)
    report_prefixes: ReportPrefixConfig = field(default_factory=ReportPrefixConfig)
    templates: GroupTemplateConfig = field(default_factory=GroupTemplateConfig)


@dataclass
class ReportingConfig:
    output_dir: str = "beangrow_output/{timestamp}"
    metadata_groups: List[MetadataGroupConfig] = field(default_factory=list)
    asset_classes: AssetClassConfig = field(
        default_factory=lambda: AssetClassConfig(
            classes=["stocks", "etfs", "fixed_income", "futures", "options"]
        )
    )
    schema: SchemaConfig = field(default_factory=SchemaConfig)
    grouping: GroupingConfig = field(default_factory=GroupingConfig)
    matching: MatchingConfig = field(default_factory=MatchingConfig)
    inference: InferenceConfig = field(default_factory=InferenceConfig)


def _load_allowed_values(section_name: str, raw_values: object) -> Optional[List[str]]:
    if raw_values is None:
        return None
    if not isinstance(raw_values, list):
        msg = f"{section_name} must be a list of strings."
        raise ValueError(msg)
    allowed_values: List[str] = []
    for value in raw_values:
        if not isinstance(value, str):
            msg = f"{section_name} contains a non-string value: {value!r}"
            raise ValueError(msg)
        allowed_values.append(value)
    return allowed_values or None


def _load_legacy_metadata_groups(data: Dict[str, object]) -> List[MetadataGroupConfig]:
    if "metadata_groups" not in data:
        return []
    raw_groups = data["metadata_groups"]
    if not isinstance(raw_groups, dict):
        msg = "metadata_groups must be a TOML table."
        raise ValueError(msg)
    groups: List[MetadataGroupConfig] = []
    for key, allowed_values in raw_groups.items():
        if not isinstance(key, str):
            msg = f"metadata_groups contains a non-string key: {key!r}"
            raise ValueError(msg)
        groups.append(
            MetadataGroupConfig(
                name=key,
                key=key,
                allowed_values=_load_allowed_values(f"metadata_groups.{key}", allowed_values),
            )
        )
    return groups


def _load_grouping_metadata_groups(grouping_data: Dict[str, object]) -> List[MetadataGroupConfig]:
    if "metadata_groups" not in grouping_data:
        return []
    raw_groups = grouping_data["metadata_groups"]
    if not isinstance(raw_groups, dict):
        msg = "grouping.metadata_groups must be a TOML table."
        raise ValueError(msg)
    groups: List[MetadataGroupConfig] = []
    for group_name, group_data in raw_groups.items():
        if not isinstance(group_name, str):
            msg = f"grouping.metadata_groups contains a non-string key: {group_name!r}"
            raise ValueError(msg)
        if not isinstance(group_data, dict):
            msg = f"grouping.metadata_groups.{group_name} must be a TOML table."
            raise ValueError(msg)
        meta_key = group_data.get("meta_key", group_name)
        if not isinstance(meta_key, str):
            msg = f"grouping.metadata_groups.{group_name}.meta_key must be a string."
            raise ValueError(msg)
        report_name_template = group_data.get(
            "report_name_template",
            "by_{meta_key}/{value}",
        )
        if not isinstance(report_name_template, str):
            msg = (
                f"grouping.metadata_groups.{group_name}.report_name_template must be a string."
            )
            raise ValueError(msg)
        groups.append(
            MetadataGroupConfig(
                name=group_name,
                key=meta_key,
                allowed_values=_load_allowed_values(
                    f"grouping.metadata_groups.{group_name}.allowed_values",
                    group_data.get("allowed_values"),
                ),
                report_name_template=report_name_template,
            )
        )
    return groups


# The repo root (one level above this file's package directory, i.e.
# .../beangrow/, not .../beangrow/beangrow/), where returns_reporting.toml
# lives alongside pyproject.toml.
CONFIG_DIR = Path(__file__).resolve().parent.parent


def load_reporting_config(config_dir: Optional[Path] = None) -> ReportingConfig:
    """Load returns_reporting.toml from the beangrow repo root.

    A single config applies regardless of which ledger is being processed;
    pass config_dir to look elsewhere (mainly for tests).
    """
    config_path = (config_dir or CONFIG_DIR) / "returns_reporting.toml"

    if not config_path.exists():
        # Use default config if file doesn't exist
        return ReportingConfig()

    with open(config_path, "rb") as f:
        data = tomllib.load(f)

    # Parse config
    config = ReportingConfig()
    if "output_dir" in data:
        config.output_dir = data["output_dir"]

    if "asset_classes" in data:
        config.asset_classes.classes = data["asset_classes"]["classes"]

    schema_data = data.get("schema", {})
    if schema_data and not isinstance(schema_data, dict):
        msg = "schema must be a TOML table."
        raise ValueError(msg)
    if "investment_id_meta_key" in schema_data:
        investment_id_meta_key = schema_data["investment_id_meta_key"]
        if not isinstance(investment_id_meta_key, str):
            msg = "schema.investment_id_meta_key must be a string."
            raise ValueError(msg)
        config.schema.investment_id_meta_key = investment_id_meta_key

    grouping_data = data.get("grouping", {})
    if grouping_data and not isinstance(grouping_data, dict):
        msg = "grouping must be a TOML table."
        raise ValueError(msg)
    explicit_metadata_groups = _load_grouping_metadata_groups(grouping_data)
    config.grouping.metadata_groups = (
        explicit_metadata_groups or _load_legacy_metadata_groups(data)
    )
    config.metadata_groups = list(config.grouping.metadata_groups)

    report_prefixes_data = (
        grouping_data.get("report_prefixes", {}) if isinstance(grouping_data, dict) else {}
    )
    if report_prefixes_data and not isinstance(report_prefixes_data, dict):
        msg = "grouping.report_prefixes must be a TOML table."
        raise ValueError(msg)
    for field_name in ("ticker", "underlying", "asset_class", "whole_portfolio"):
        if field_name in report_prefixes_data:
            value = report_prefixes_data[field_name]
            if not isinstance(value, str):
                msg = f"grouping.report_prefixes.{field_name} must be a string."
                raise ValueError(msg)
            setattr(config.grouping.report_prefixes, field_name, value)

    templates_data = grouping_data.get("templates", {}) if isinstance(grouping_data, dict) else {}
    if templates_data and not isinstance(templates_data, dict):
        msg = "grouping.templates must be a TOML table."
        raise ValueError(msg)
    if "metadata_value_slugify" in templates_data:
        metadata_value_slugify = templates_data["metadata_value_slugify"]
        if not isinstance(metadata_value_slugify, bool):
            msg = "grouping.templates.metadata_value_slugify must be a boolean."
            raise ValueError(msg)
        config.grouping.templates.metadata_value_slugify = metadata_value_slugify
    if "unknown_metadata_value" in templates_data:
        unknown_metadata_value = templates_data["unknown_metadata_value"]
        if not isinstance(unknown_metadata_value, str):
            msg = "grouping.templates.unknown_metadata_value must be a string."
            raise ValueError(msg)
        config.grouping.templates.unknown_metadata_value = unknown_metadata_value

    matching_data = data.get("matching", {})
    if matching_data and not isinstance(matching_data, dict):
        msg = "matching must be a TOML table."
        raise ValueError(msg)

    account_patterns_data = (
        matching_data.get("account_patterns", {}) if isinstance(matching_data, dict) else {}
    )
    if account_patterns_data and not isinstance(account_patterns_data, dict):
        msg = "matching.account_patterns must be a TOML table."
        raise ValueError(msg)
    config.matching.account_patterns.cash = _load_named_patterns(
        account_patterns_data,
        "cash",
        DEFAULT_ACCOUNT_CASH_PATTERNS,
        "matching.account_patterns.cash",
    )
    config.matching.account_patterns.dividend = _load_named_patterns(
        account_patterns_data,
        "dividend",
        DEFAULT_ACCOUNT_DIVIDEND_PATTERNS,
        "matching.account_patterns.dividend",
    )
    config.matching.account_patterns.income = _load_named_patterns(
        account_patterns_data,
        "income",
        DEFAULT_ACCOUNT_INCOME_PATTERNS,
        "matching.account_patterns.income",
    )
    config.matching.account_patterns.income_option = _load_named_patterns(
        account_patterns_data,
        "income_option",
        DEFAULT_ACCOUNT_INCOME_OPTION_PATTERNS,
        "matching.account_patterns.income_option",
    )
    config.matching.account_patterns.income_underlying = _load_named_patterns(
        account_patterns_data,
        "income_underlying",
        DEFAULT_ACCOUNT_INCOME_UNDERLYING_PATTERNS,
        "matching.account_patterns.income_underlying",
    )
    config.matching.account_patterns.expenses = _load_named_patterns(
        account_patterns_data,
        "expenses",
        DEFAULT_ACCOUNT_EXPENSES_PATTERNS,
        "matching.account_patterns.expenses",
    )

    ticker_patterns_data = (
        matching_data.get("ticker_patterns", {}) if isinstance(matching_data, dict) else {}
    )
    if ticker_patterns_data and not isinstance(ticker_patterns_data, dict):
        msg = "matching.ticker_patterns must be a TOML table."
        raise ValueError(msg)
    config.matching.ticker_patterns.underlying = _load_named_patterns(
        ticker_patterns_data,
        "underlying",
        DEFAULT_TICKER_UNDERLYING_PATTERNS,
        "matching.ticker_patterns.underlying",
    )

    ticker_rules_data = (
        matching_data.get("ticker_rules", {}) if isinstance(matching_data, dict) else {}
    )
    if ticker_rules_data and not isinstance(ticker_rules_data, dict):
        msg = "matching.ticker_rules must be a TOML table."
        raise ValueError(msg)
    asset_class_data = (
        ticker_rules_data.get("asset_class", {}) if isinstance(ticker_rules_data, dict) else {}
    )
    if "asset_class" not in ticker_rules_data:
        config.matching.ticker_patterns.asset_class = _copy_nested_pattern_map(
            DEFAULT_ASSET_CLASS_PATTERNS
        )
    else:
        if not isinstance(asset_class_data, dict):
            msg = "matching.ticker_rules.asset_class must be a TOML table."
            raise ValueError(msg)
        config.matching.ticker_patterns.asset_class = {}
        for class_name, class_patterns in asset_class_data.items():
            if not isinstance(class_patterns, dict):
                msg = (
                    f"matching.ticker_rules.asset_class.{class_name} must be a TOML table "
                    "of named regex strings."
                )
                raise ValueError(msg)
            config.matching.ticker_patterns.asset_class[class_name] = _validate_named_patterns(
                f"matching.ticker_rules.asset_class.{class_name}",
                class_patterns,
            )

    inference_data = data.get("inference", {})
    if inference_data and not isinstance(inference_data, dict):
        msg = "inference must be a TOML table."
        raise ValueError(msg)
    exercise_data = (
        inference_data.get("exercise", {}) if isinstance(inference_data, dict) else {}
    )
    if exercise_data and not isinstance(exercise_data, dict):
        msg = "inference.exercise must be a TOML table."
        raise ValueError(msg)
    if "enabled" in exercise_data:
        enabled = exercise_data["enabled"]
        if not isinstance(enabled, bool):
            msg = "inference.exercise.enabled must be a boolean."
            raise ValueError(msg)
        config.inference.exercise.enabled = enabled
    if "split_mode" in exercise_data:
        split_mode = exercise_data["split_mode"]
        if not isinstance(split_mode, str):
            msg = "inference.exercise.split_mode must be a string."
            raise ValueError(msg)
        if split_mode not in {"option", "underlying", "proportional"}:
            msg = (
                "inference.exercise.split_mode must be one of "
                "'option', 'underlying', or 'proportional'."
            )
            raise ValueError(msg)
        config.inference.exercise.split_mode = split_mode

    return config


def render_output_dir(
    output_dir_template: str,
    ledger_path: Path,
    now: Optional[datetime.datetime] = None,
) -> str:
    """Render and resolve an output directory template."""
    timestamp = now or datetime.datetime.now()
    try:
        rendered = output_dir_template.format(
            timestamp=timestamp.strftime("%Y%m%d_%H%M%S"),
            date=timestamp.strftime("%Y%m%d"),
            ledger_stem=ledger_path.stem,
            ledger_name=ledger_path.name,
        )
    except KeyError as exc:
        msg = f"Unknown placeholder {exc!s} in output_dir template: {output_dir_template}"
        raise ValueError(msg) from exc

    output_path = Path(rendered)
    if output_path.is_absolute():
        return str(output_path)
    return str((ledger_path.parent / output_path).resolve())


def load_backward_compatible_config(
    config_path: Optional[Path],
    ledger_path: Path,
    accounts: List[str]
) -> config_pb2.Config:
    """Load config, prioritizing new TOML over old protobuf, with backward compatibility."""
    from beangrow.config_pb2 import Config, InvestmentConfig, GroupConfig

    # First try to use new TOML config to generate proto config
    reporting_config = load_reporting_config()

    # For now, create an empty proto config (we'll build it properly later)
    config = Config()
    config.investments.CopyFrom(InvestmentConfig())
    config.groups.CopyFrom(GroupConfig())

    # If old proto config exists and is provided, use it for backward compatibility
    if config_path and config_path.exists():
        from google.protobuf import text_format
        with open(config_path, "r") as f:
            text_format.Merge(f.read(), config)

    return config
