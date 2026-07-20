from pathlib import Path
import sys

import pytest
from beancount import loader
from beancount.core import data

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from beangrow.config_new import load_reporting_config
from beangrow.investments import normalize_exercise_transactions


LEDGER_TEMPLATE = """
2026-01-01 open Assets:Necton:Liquidacao
2026-01-01 open Assets:Investimentos:Variavel:Necton
2026-01-01 open Expenses:Investimentos:Variavel:Corretagem
2026-01-01 open Income:Investimentos:Variavel:Opcoes
2026-01-01 open Income:Investimentos:Variavel:Acoes

2026-06-19 * "Exercicio de BBASR201E"
  Assets:Necton:Liquidacao                      2000.25 BRL
  Assets:Investimentos:Variavel:Necton          -100 BBASR201 {{0.24 BRL, 2026-05-22}}{option_price_suffix}
  Assets:Investimentos:Variavel:Necton          -100 BBAS3 {{25.3645 BRL, 2026-03-06}} @ 19.42 BRL
  Expenses:Investimentos:Variavel:Corretagem       1.50 BRL
  Income:Investimentos:Variavel:Opcoes             2.25 BRL
  Income:Investimentos:Variavel:Acoes            556.45 BRL
"""


def _write_reporting_config(tmp_path: Path) -> None:
    (tmp_path / "returns_reporting.toml").write_text(
        """
[inference.exercise]
enabled = true
split_mode = "option"

[matching.account_patterns.cash]
settlement = "^Assets:Necton:Liquidacao$"

[matching.account_patterns.income_option]
option_income = "^Income:Investimentos:Variavel:Opcoes$"

[matching.account_patterns.income_underlying]
underlying_income = "^Income:Investimentos:Variavel:Acoes$"
""".strip(),
        encoding="utf-8",
    )


def _load_entries(ledger_text: str):
    entries, errors, _ = loader.load_string(ledger_text)
    assert not errors
    return entries


def test_normalize_exercise_transactions_splits_supported_candidate(tmp_path: Path) -> None:
    _write_reporting_config(tmp_path)
    reporting_config = load_reporting_config(tmp_path / "ledger.beancount")
    entries = _load_entries(LEDGER_TEMPLATE.format(option_price_suffix=" @ 0.24 BRL"))

    normalized_entries = normalize_exercise_transactions(entries, reporting_config)
    normalized_txns = list(data.filter_txns(normalized_entries))

    assert len(normalized_txns) == 2
    option_txn = next(txn for txn in normalized_txns if txn.meta["exercise_leg"] == "option")
    underlying_txn = next(
        txn for txn in normalized_txns if txn.meta["exercise_leg"] == "underlying"
    )

    assert option_txn.meta["sister"] == underlying_txn.meta["sister"]
    assert option_txn.meta["dismember"] == underlying_txn.meta["dismember"]
    assert option_txn.narration.endswith("auto dismembered from exercise: option")
    assert underlying_txn.narration.endswith("auto dismembered from exercise: underlying")

    option_cash = next(
        posting.units.number
        for posting in option_txn.postings
        if posting.account == "Assets:Necton:Liquidacao"
    )
    underlying_cash = next(
        posting.units.number
        for posting in underlying_txn.postings
        if posting.account == "Assets:Necton:Liquidacao"
    )
    assert option_cash == pytest.approx(20.25)
    assert underlying_cash == pytest.approx(1980.00)
    assert option_cash + underlying_cash == pytest.approx(2000.25)


def test_normalize_exercise_transactions_logs_and_keeps_unsplittable_candidate(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _write_reporting_config(tmp_path)
    reporting_config = load_reporting_config(tmp_path / "ledger.beancount")
    entries = _load_entries(LEDGER_TEMPLATE.format(option_price_suffix=""))

    with caplog.at_level("WARNING"):
        normalized_entries = normalize_exercise_transactions(entries, reporting_config)

    normalized_txns = list(data.filter_txns(normalized_entries))
    assert len(normalized_txns) == 1
    assert "missing a price annotation" in caplog.text
