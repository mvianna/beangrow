# Compute Returns

This directory contains code which computes investment returns on a variety of
assets, as recorded by Beancount, fed directly from a Beancount file.

See this document for details:
https://docs.google.com/document/d/1nPsMIunLnDvdsg6TSsd0PZb7jngojNpFlqnaX36WRp8/

## Scripts

There are three related scripts:

- configure.py: This attempts to automatically infer and generate configuration
  to compute returns from an existing Beancount ledger.

- compute_returns.py: This extracts data for each of the investments defined in
  the configuration and computes the returns and generates output for each
  requested returns report.

- download_prices.py: The compute_returns.py script outputs a list of missing
  (or inadequately dated) price directives to properly do its job as a
  side-product. This script can read that file and fetch those missing dates,
  which you can insert in your ledger and then rerun compute_returns.py for a
  more precise calculation.

## Example

To run the example:
```
cd example
uv run beangrow-returns ledger.beancount config.pbtxt ./reports
```

The reports are available at `example/reports/groups`.

## TOML Inference Rules

`returns_reporting.toml` can override the string and regex matchers used by
`configure.py` during inference. It can also define schema-like metadata keys,
report naming templates, and the output directory template. Pattern names are
human-readable; the values are regular expressions.

```toml
output_dir = "beangrow_output/{timestamp}"

[schema]
investment_id_meta_key = "investment_id"

[inference.exercise]
enabled = true
split_mode = "option"

[grouping.metadata_groups.broker]
meta_key = "broker"
allowed_values = ["xp", "ibkr"]
report_name_template = "by_broker/{value}"

[grouping.report_prefixes]
ticker = "by_ticker/{ticker}"
underlying = "by_underlying/{underlying}"
asset_class = "by_asset_class/{asset_class}"
whole_portfolio = "whole_portfolio"

[grouping.templates]
metadata_value_slugify = false
unknown_metadata_value = "unknown"

[matching.account_patterns.cash]
cash_liquidation_pt = "Liquida[cç][aã]o"
cash_word = "Cash"

[matching.account_patterns.dividend]
dividend_en = "Dividend"
dividend_pt = "Dividendo"

[matching.account_patterns.income]
default_income_prefix = "^Income:"

[matching.account_patterns.income_option]
options_income = "^Income:Investimentos:Variável:Opções$"

[matching.account_patterns.income_underlying]
underlying_income = "^Income:Investimentos:Variável:Ações$"

[matching.account_patterns.expenses]
default_expenses_prefix = "^Expenses:"

[matching.ticker_patterns.underlying]
leading_letters = "^([A-Za-z]+)"

[matching.ticker_rules.asset_class.futures]
suffix_f = "F$"
suffix_fut = "FUT$"

[matching.ticker_rules.asset_class.options]
suffix_c = "C$"
suffix_p = "P$"
contains_call_put_markers = "C.*P|P.*C"

[matching.ticker_rules.asset_class.etfs]
contains_etf = "ETF"
known_etf_tickers = "^(ITOT|VEA|VHT|VBMPX|GLD)$"

[matching.ticker_rules.asset_class.fixed_income]
contains_b = "B"
known_fixed_income_tickers = "^(VBMPX)$"
```

Notes:

- `output_dir` supports `{timestamp}`, `{date}`, `{ledger_stem}`, and
  `{ledger_name}` placeholders. Relative paths are resolved from the ledger
  directory.
- `schema.investment_id_meta_key` tells `configure.py` which transaction
  metadata key identifies an investment.
- `inference.exercise` enables option-exercise normalization before cash-flow
  extraction. Supported split modes today are `option` and `underlying`;
  `proportional` is reserved and currently logs-and-skips.
- `grouping.metadata_groups.<name>` defines metadata-driven report families.
- `report_name_template` accepts placeholders like `{value}`, `{raw_value}`,
  `{meta_key}`, and `{group_name}`.
- `grouping.report_prefixes` controls the names of ticker, underlying,
  asset-class, and whole-portfolio reports.
- `matching.account_patterns.income_option` and
  `matching.account_patterns.income_underlying` route income postings to the
  correct derived transaction when an exercise is split.
- If a section is omitted, beangrow keeps its built-in defaults.
- The older top-level `[metadata_groups]` format is still accepted for backward
  compatibility.
