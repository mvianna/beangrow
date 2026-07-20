import datetime
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from beangrow.classifiers import get_asset_class, get_underlying
from beangrow.config_new import (
    DEFAULT_ACCOUNT_CASH_PATTERNS,
    DEFAULT_ACCOUNT_EXPENSES_PATTERNS,
    DEFAULT_ACCOUNT_INCOME_PATTERNS,
    load_reporting_config,
    render_output_dir,
)


def test_load_reporting_config_uses_defaults_when_toml_is_missing(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.beancount"
    config = load_reporting_config(ledger_path)

    assert config.matching.account_patterns.cash == DEFAULT_ACCOUNT_CASH_PATTERNS
    assert config.matching.account_patterns.income == DEFAULT_ACCOUNT_INCOME_PATTERNS
    assert config.matching.account_patterns.expenses == DEFAULT_ACCOUNT_EXPENSES_PATTERNS
    assert config.matching.account_patterns.income_option == {}
    assert config.matching.account_patterns.income_underlying == {}
    assert config.schema.investment_id_meta_key == "investment_id"
    assert config.grouping.report_prefixes.ticker == "by_ticker/{ticker}"
    assert config.grouping.report_prefixes.whole_portfolio == "whole_portfolio"
    assert config.output_dir == "beangrow_output/{timestamp}"
    assert config.inference.exercise.enabled is False
    assert config.inference.exercise.split_mode == "option"


def test_load_reporting_config_reads_named_matching_rules(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.beancount"
    (tmp_path / "returns_reporting.toml").write_text(
        """
[schema]
investment_id_meta_key = "ativo_id"

[grouping.metadata_groups.broker]
meta_key = "corretora"
allowed_values = ["xp", "ibkr"]
report_name_template = "by_broker/{value}"

[grouping.report_prefixes]
ticker = "ticker/{ticker}"
underlying = "underlying/{underlying}"
asset_class = "asset_class/{asset_class}"
whole_portfolio = "portfolio/all"

[grouping.templates]
metadata_value_slugify = true
unknown_metadata_value = "unknown"

[matching.account_patterns.cash]
broker_cash = "^Assets:Broker:Cash$"

[matching.account_patterns.dividend]
broker_dividend = "^Income:Broker:Proventos$"

[matching.account_patterns.income]
income_prefix = "^Receitas:"

[matching.account_patterns.income_option]
option_income = "^Receitas:Opcoes:"

[matching.account_patterns.income_underlying]
underlying_income = "^Receitas:Acoes:"

[matching.account_patterns.expenses]
expenses_prefix = "^Despesas:"

[matching.ticker_patterns.underlying]
letters_then_code = "^([A-Z]+)"

[matching.ticker_rules.asset_class.etfs]
br_etf = "^BOVA11$"
""".strip(),
        encoding="utf-8",
    )

    config = load_reporting_config(ledger_path)

    assert config.matching.account_patterns.cash == {
        "broker_cash": "^Assets:Broker:Cash$"
    }
    assert config.matching.account_patterns.dividend == {
        "broker_dividend": "^Income:Broker:Proventos$"
    }
    assert config.matching.account_patterns.income == {
        "income_prefix": "^Receitas:"
    }
    assert config.matching.account_patterns.income_option == {
        "option_income": "^Receitas:Opcoes:"
    }
    assert config.matching.account_patterns.income_underlying == {
        "underlying_income": "^Receitas:Acoes:"
    }
    assert config.matching.account_patterns.expenses == {
        "expenses_prefix": "^Despesas:"
    }
    assert config.schema.investment_id_meta_key == "ativo_id"
    assert len(config.grouping.metadata_groups) == 1
    assert config.grouping.metadata_groups[0].name == "broker"
    assert config.grouping.metadata_groups[0].key == "corretora"
    assert config.grouping.metadata_groups[0].allowed_values == ["xp", "ibkr"]
    assert config.grouping.metadata_groups[0].report_name_template == "by_broker/{value}"
    assert config.grouping.report_prefixes.ticker == "ticker/{ticker}"
    assert config.grouping.report_prefixes.whole_portfolio == "portfolio/all"
    assert config.grouping.templates.metadata_value_slugify is True
    assert config.grouping.templates.unknown_metadata_value == "unknown"
    assert config.inference.exercise.enabled is False
    assert get_underlying("PETRE324W3", config.matching.ticker_patterns.underlying) == "PETR"
    assert (
        get_asset_class(
            "BOVA11",
            {"stocks", "etfs", "fixed_income", "futures", "options"},
            config.matching.ticker_patterns.asset_class,
        )
        == "etfs"
    )


def test_load_reporting_config_reads_exercise_inference_section(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.beancount"
    (tmp_path / "returns_reporting.toml").write_text(
        """
[inference.exercise]
enabled = true
split_mode = "underlying"
""".strip(),
        encoding="utf-8",
    )

    config = load_reporting_config(ledger_path)

    assert config.inference.exercise.enabled is True
    assert config.inference.exercise.split_mode == "underlying"


def test_load_reporting_config_supports_legacy_metadata_groups(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.beancount"
    (tmp_path / "returns_reporting.toml").write_text(
        """
[metadata_groups]
broker = ["xp", "ibkr"]
""".strip(),
        encoding="utf-8",
    )

    config = load_reporting_config(ledger_path)

    assert len(config.grouping.metadata_groups) == 1
    assert config.grouping.metadata_groups[0].name == "broker"
    assert config.grouping.metadata_groups[0].key == "broker"
    assert config.grouping.metadata_groups[0].allowed_values == ["xp", "ibkr"]
    assert config.grouping.metadata_groups[0].report_name_template == "by_{meta_key}/{value}"


def test_render_output_dir_uses_timestamp_and_ledger_directory(tmp_path: Path) -> None:
    ledger_path = tmp_path / "my.beancount"
    rendered = render_output_dir(
        "reports/{ledger_stem}/{timestamp}",
        ledger_path,
        now=datetime.datetime(2026, 7, 19, 15, 30, 45),
    )

    assert rendered == str(
        (tmp_path / "reports" / "my" / "20260719_153045").resolve()
    )
