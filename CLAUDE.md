# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## How to use the other md files in the project

Deal with this CLAUDE.md file as you normally do.

The other .md files shouldn't be packed with each request for saving tokens. They should only be touched in the following cases:

1. At each major refactor or feature implementation, add an item to 'refactor_history.md' following the style of that file (timestamp, etc.)

2. When I request a new refactor or new feature, you should have a look at REFACTOR_ROADMAP.md to identify what phase of the refactor roadmap I'm talking about and ask for confirmation if my request doesn't neatly match any roadmap phase.

## What this is

Beangrow computes investment returns (IRR / Modified Dietz) from a [Beancount](https://beancount.github.io/) ledger. It reads transactions for each configured "investment," reduces them to a time series of cash flows, and renders HTML (or PDF) return reports.

The repo is mid-refactor (see `REFACTOR_ROADMAP.md` and `refactor_history.md`). Investments used to be strictly "one commodity in one account"; they are moving toward being identified by an `investment_id` transaction-metadata field, an asset account, a commodity, or any combination. When touching `investments.py`, `returns.py`, `reports.py`, `configure.py`, or `compute_returns.py`, check those two docs first — they record which invariants are load-bearing and which are being deliberately relaxed.

## General rules

Give me token-saving hints and recommendations whenever my token consumption gats too high. Example: "switch to other LLM-model for this kind of task"; "turn off deep thinking for this kind of task"; "your context has grown too much, issue a /clear command and start off fresh for this new phase", etc. Also suggest new content in the CLAUDE.md file for improvement.

## Commands

Run from the `beangrow/` package directory unless noted.

```bash
# Run the example end-to-end (reports land in example/reports/groups)
cd example
uv run beangrow-returns ledger.beancount config.pbtxt ./reports

# Auto-infer config instead of passing one (also driven by returns_reporting.toml
# next to the ledger, or by its default output_dir templating)
uv run beangrow-returns ledger.beancount

# Run a specific subset of reports by name (fnmatch pattern)
uv run beangrow-returns ledger.beancount config.pbtxt ./reports "by_ticker/*"

# Cross-check the general cash-flow extraction against the explicit
# per-signature handlers registered in investments.py
uv run beangrow-returns ledger.beancount config.pbtxt ./reports -E

# Regenerate config_pb2.py after editing config.proto (uses protoc/protoc.exe in-tree)
cd beangrow && make

# Lint / type-check
ruff check .
pyright

# Tests (two suites: pytest-style tests/, plus one older unittest-style file
# beangrow/returns_test.py that pytest also collects)
pytest
pytest tests/test_exercise_normalization.py -k splits_supported_candidate
```

Entry points (declared in `pyproject.toml`, installed as console scripts): `beangrow-returns` → `compute_returns.main`, `beangrow-prices` → `download_prices.main`, `beangrow-prices-file` → `download_prices_from_file.main`. `configure.py` and `compute_returns_beam.py` (an Apache Beam variant) are run directly, not installed as scripts.

## Configuration: two layers

There are two independent, complementary config sources, both loaded per-run from the ledger's directory:

1. **`returns_reporting.toml`** (`config_new.py`, `ReportingConfig`) — controls *how config is inferred and how output is shaped*: regex patterns for classifying cash/dividend/income/expenses/income-option/income-underlying accounts, ticker→underlying and ticker→asset-class regex rules, the `investment_id` metadata key name, metadata-driven report grouping, report name/prefix templates, the output directory template (`{timestamp}`, `{date}`, `{ledger_stem}`, `{ledger_name}` placeholders), and option-exercise normalization settings. If the file is absent, built-in defaults apply. See the README for the full annotated schema and `tests/test_reporting_config.py` for the parsing contract.
2. **`config.pbtxt`** (`config.proto` → `config_pb2.py`, read via `config.py`) — the protobuf-based, explicit list of `Investment` (asset_account/currency/id + dividend/cash/match accounts) and `Group`/`SuperGroup` report definitions. Optional: if omitted on the command line, `configure.infer_configuration()` generates one automatically by combining the ledger with the TOML rules above.

`compute_returns.py`'s CLI has flexible positional-arg handling: the second positional argument is treated as a config file if that path exists on disk, otherwise as an output directory (see `main()` in `compute_returns.py`).

## Core pipeline (`compute_returns.py: main()`)

1. Load the ledger (`beancount.loader`), load `returns_reporting.toml`, and load or infer the protobuf `Config`.
2. `investments.extract()` — for each `Investment`, find its transactions, categorize every posting into a `Cat` (`ASSET`/`CASH`/`DIVIDEND`/`EXPENSES`/`INCOME`/`OTHERASSET`/`OTHER`), derive a transaction "signature" (sorted set of categories present), and reduce each transaction to zero or more `CashFlow`s. Also normalizes option-exercise transactions (splitting one entry into an "option" leg and an "underlying" leg) before extraction, when `[inference.exercise]` is enabled in the TOML. Writes per-investment debug `.org` files and per-signature transaction dumps to `<output>/investments/`.
3. `reports.generate_reports()` — renders one HTML/PDF report per `Group`, computing IRR and Modified Dietz returns (`returns.py`) over each investment's cash flows, priced via `returns.Pricer` (wraps `beancount.core.prices`). Also writes price pages and a `prices.beancount` file listing price directives still needed for accuracy.

### Transaction classification and cash flows (`investments.py`)

- An investment's transactions are found by matching `asset_account` (+ `currency` if given), OR by the ledger's `investment_id` metadata field, OR by sharing a Beancount `link` with an already-matched transaction.
- `Cat` categorization + `compute_transaction_signature()` produce a per-transaction "signature" string (e.g. `ASSET_CASH`, `CASH_DIVIDEND`).
- Cash flows are normally produced by `produce_cash_flows_general()` — one generic rule set. A second, parallel implementation (`produce_cash_flows_explicit()` plus the `@register(...)` handlers keyed by signature) exists for cross-checking only; it runs when `--check-explicit-flows`/`-E` is passed, and any mismatch raises. Don't assume the explicit handlers are on the hot path — they aren't, by design (see roadmap Phase 3).
- Option-exercise splitting (`normalize_exercise_transactions` / `_split_exercise_transaction`) is conservative: if a candidate transaction doesn't cleanly decompose into exactly one option leg + one underlying leg + one settlement cash posting, it logs a warning and leaves the transaction untouched rather than guessing.

### Ticker classification (`classifiers.py`)

`get_underlying()` and `get_asset_class()` derive a ticker's underlying symbol and asset class purely from the regex patterns in `ReportingConfig` (falling back to the `DEFAULT_*` pattern dicts in `config_new.py`) — no hardcoded ticker lists live here.

## Known constraints (see `REFACTOR_ROADMAP.md` for the full list)

- Mixed-currency consolidation across investments is intentionally blocked/placeholder for now (`consolidate_cash_flows_to_cost_currency` in `investments.py` is a no-op).
- Report names double as output filesystem paths and are not yet guaranteed unique.
- The `Group` abstraction (protobuf `GroupConfig`) is being progressively deprecated in favor of TOML-driven, metadata-based report specs — don't build new features that deepen the coupling to it.

## Repo layout notes

- `example/`, `example_my*/`, `example_old/`, `saida/`, `test_output*/`, `targeted_*/`, `fresh_output/`, `reports_new/`, `beangrow_output/` and stray `*.pbtxt` files at the repo root are generated/scratch outputs from manual runs of `beangrow-returns` against various ledgers — not source, safe to regenerate or ignore.
- `beangrow/protoc.exe` is a vendored Windows `protoc` binary used by `beangrow/Makefile` to regenerate `config_pb2.py` from `config.proto`.
