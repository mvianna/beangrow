# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## How to use the other md files in the project

Deal with this CLAUDE.md file as you normally do.

The other .md files shouldn't be packed with each request for saving tokens. They should only be touched in the following cases:

1. At each major refactor or feature implementation, add an item to 'refactor_history.md' following the style of that file (timestamp, etc.)

2. When I request a new refactor or new feature, you should have a look at REFACTOR_ROADMAP.md to identify what phase of the refactor roadmap I'm talking about and ask for confirmation if my request doesn't neatly match any roadmap phase.

## What this is

Beangrow computes investment returns (IRR / Modified Dietz) from a [Beancount](https://beancount.github.io/) ledger. It reads transactions for each configured "investment," reduces them to a time series of cash flows, and renders HTML (or PDF) return reports.

The repo is mid-refactor (see `REFACTOR_ROADMAP.md` and `refactor_history.md`). Investments used to be strictly "one commodity in one account"; they are now resolved along **two independent dimensions** (implemented 2026-07-31, `beangrow/investment_resolution.py`): **account-asset** (one `(account, currency)` pair — the always-complete elementary partition, every posting has exactly one home here) and **investment_id** (an independent, optional transaction-metadata tag that may span more than one account/asset). The two are never merged or precedence-resolved — a tagged transaction is simultaneously part of its account-asset investment *and* its tag investment, and "whole portfolio" is computed separately per dimension (two `Group`s: `whole_portfolio_by_account_asset`, `whole_portfolio_by_investment_id`), never as one mixed sum. See `REFACTOR_ROADMAP.md`'s Layer 2 "Design session 2026-07-31" for the reasoning and `refactor_history.md` entry 11 for what changed. When touching `investments.py`, `returns.py`, `reports.py`, `configure.py`, `investment_resolution.py`, or `compute_returns.py`, check those two docs first — they record which invariants are load-bearing and which are being deliberately relaxed.

## General rules

Give me token-saving hints and recommendations whenever my token consumption gats too high. Example: "switch to other LLM-model for this kind of task"; "turn off deep thinking for this kind of task"; "your context has grown too much, issue a /clear command and start off fresh for this new phase", etc. Also suggest new content in the CLAUDE.md file for improvement.

## Commands

Run from the `beangrow/` package directory unless noted.

```bash
# Run the example end-to-end (reports land in example/reports/groups)
cd example
uv run beangrow-returns ledger.beancount config.pbtxt ./reports

# Auto-infer config instead of passing one (also driven by beangrow/returns_reporting.toml,
# or by its default output_dir templating)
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

There are two independent, complementary config sources:

1. **`returns_reporting.toml`** (`config_new.py`, `ReportingConfig`, loaded via `load_reporting_config()`) — controls *how config is inferred and how output is shaped*: regex patterns for classifying cash/dividend/income/expenses/income-option/income-underlying accounts, ticker→underlying and ticker→asset-class regex rules, the `investment_id` metadata key name, metadata-driven report grouping, report name/prefix templates, the output directory template (`{timestamp}`, `{date}`, `{ledger_stem}`, `{ledger_name}` placeholders), and option-exercise normalization settings. Loaded once from the `beangrow/` package directory itself (`config_new.CONFIG_DIR`), *not* from the ledger's directory — one config applies regardless of which ledger is being processed. It's gitignored there (personal broker/account regex rules), pass an explicit `config_dir` to point elsewhere (mainly for tests). If the file is absent, built-in defaults apply. See the README for the full annotated schema and `tests/test_reporting_config.py` for the parsing contract. Note: `example/returns_reporting.toml` is *not* picked up automatically by the `example/` walkthrough anymore for this reason — it's a reference copy, not live config.
2. **`config.pbtxt`** (`config.proto` → `config_pb2.py`, read via `config.py`) — the protobuf-based, explicit list of `Investment` (asset_account/currency/id + dividend/cash/match accounts) and `Group`/`SuperGroup` report definitions. Optional and still ledger-relative: if omitted on the command line, `configure.infer_configuration()` generates one automatically by combining the ledger with the TOML rules above.

`compute_returns.py`'s CLI has flexible positional-arg handling: the second positional argument is treated as a config file if that path exists on disk, otherwise as an output directory (see `main()` in `compute_returns.py`).

## Core pipeline (`compute_returns.py: main()`)

1. Load the ledger (`beancount.loader`), load `returns_reporting.toml`, and load or infer the protobuf `Config`. Inference (`configure.infer_configuration()`) resolves both dimensions via `investment_resolution.InvestmentCatalog` and emits two independent `Investment` collections — account-asset ones always have `asset_account` set, investment_id ones never do (that boolean is the discriminator used everywhere downstream that needs to keep the dimensions apart, e.g. `explorer_registry.py`'s grouping functions).
2. `investments.extract()` — for each `Investment`, find its transactions, categorize every posting into a `Cat` (`ASSET`/`CASH`/`DIVIDEND`/`EXPENSES`/`INCOME`/`OTHERASSET`/`OTHER`), derive a transaction "signature" (sorted set of categories present), and reduce each transaction to zero or more `CashFlow`s. Also normalizes option-exercise transactions (splitting one entry into an "option" leg and an "underlying" leg) before extraction, when `[inference.exercise]` is enabled in the TOML. Writes per-investment debug `.org` files and per-signature transaction dumps to `<output>/investments/`.
3. `reports.generate_reports()` — renders one HTML/PDF report per `Group`, computing IRR and Modified Dietz returns (`returns.py`) over each investment's cash flows, priced via `returns.Pricer` (wraps `beancount.core.prices`). Also writes price pages and a `prices.beancount` file listing price directives still needed for accuracy.

### Transaction classification and cash flows (`investments.py`)

- An investment's transactions are found by matching `asset_account` (+ `currency` if given), OR by the ledger's `investment_id` metadata field, OR by sharing a Beancount `link` with an already-matched transaction.
- For an investment_id-dimension `Investment` (no fixed `asset_account`), `process_account_entries` infers which account(s) actually hold the tracked position(s) from that investment's own matched transactions (any account not already cash/dividend/income/expenses that carries a cost-basis posting), and threads that `asset_accounts` set into `categorize_accounts`/`categorize_entry` so those postings are still recognized as `Cat.ASSET` — without this, they fall through to `Cat.OTHERASSET` and produce a spurious offsetting cash flow that nets the real buy/sell amount to ~0 (a real, previously-dormant bug found via a synthetic ledger test; neither the production ledger nor `example/` has any real `investment_id`-tagged transactions yet, so this path was never exercised before). Deliberately not currency-restricted — one tag may legitimately span more than one asset.
- `Cat` categorization + `compute_transaction_signature()` produce a per-transaction "signature" string (e.g. `ASSET_CASH`, `CASH_DIVIDEND`).
- Cash flows are normally produced by `produce_cash_flows_general()` — one generic rule set. A second, parallel implementation (`produce_cash_flows_explicit()` plus the `@register(...)` handlers keyed by signature) exists for cross-checking only; it runs when `--check-explicit-flows`/`-E` is passed, and any mismatch raises. Don't assume the explicit handlers are on the hot path — they aren't, by design (see roadmap Phase 3).
- Option-exercise splitting (`normalize_exercise_transactions` / `_split_exercise_transaction`) is conservative: it groups a transaction's non-cash/expense/income postings by shared underlying ticker (any number of option lots and any number of underlying lots on that same underlying are supported), and still requires exactly one settlement cash posting. If a candidate transaction doesn't cleanly decompose that way, it logs a warning with the specific reason and leaves the transaction untouched rather than guessing. A cheap pre-filter (≥2 non-cash/expense/income postings with cost/price) skips the expensive classification for ordinary transactions, so this doesn't run the full check against every transaction in the ledger.
- Logging: `compute_returns.py`'s `setup_logging()` always writes a full DEBUG-level trace to `<output>/beangrow.log`, independent of the `-v`/`-vv` console verbosity — use the log file to see exactly why a transaction wasn't matched/split, or how a transaction's cash flows were derived, without needing to know in advance which verbosity flag to pass.
- The investment-id metadata key used for transaction matching (`investments.extract_transactions_for_account`'s `is_direct_match`) is resolved from `reporting_config.schema.investment_id_meta_key` and threaded through `extract()` → `process_account_entries()` → `extract_transactions_for_account()` — previously this was hardcoded to the literal `"investment_id"` at the matching site even though the TOML schema already claimed to make it configurable (fixed; see `refactor_history.md` entry 10 for what broke and how it was verified).

## Interactive returns explorer — moved out (2026-08-03)

The NiceGUI-based interactive explorer (`explore_returns.py`, `explorer_registry.py`, `explorer_config.py`/`.toml`) was never part of upstream beangrow — it was built entirely in this fork, and its bulk was making the fork diverge too far to stay PR-able back upstream. It has been extracted to `dashboard/returns_explorer/` (a sibling project, `github.com/mvianna/options_dashboard`) and no longer lives here. See that project's `CLAUDE.md` for its documentation, and `refactor_history.md` entry 21 in *this* repo for why/how it left.

### Ticker classification (`classifiers.py`)

`get_underlying()` and `get_asset_class()` derive a ticker's underlying symbol and asset class purely from the regex patterns in `ReportingConfig` (falling back to the `DEFAULT_*` pattern dicts in `config_new.py`) — no hardcoded ticker lists live here.

## Known constraints (see `REFACTOR_ROADMAP.md` for the full list)

- Mixed-currency consolidation across investments is intentionally blocked/placeholder for now (`consolidate_cash_flows_to_cost_currency` in `investments.py` is a no-op).
- Report names double as output filesystem paths and are not yet guaranteed unique.
- The `Group` abstraction (protobuf `GroupConfig`) is being progressively deprecated in favor of TOML-driven, metadata-based report specs — don't build new features that deepen the coupling to it.
- `episode` (the third element of the account-asset-*episode* partition) is a hardcoded constant `0` — real episode-boundary detection (position fully closes then reopens later; B3 option-ticker namesake reuse) is deferred, needs a chronological balance walk. A reopened position currently shows one blended return series, not two.
- The investment_id dimension is now verified against real tagged transactions (production ledger, `operacao` as the configured meta key — see `refactor_history.md` entry 12), not just a synthetic ledger. `example/` still has no `investment_id`-tagged transactions of its own. `investment_resolution.find_suspicious_investment_id_reuse()` is still a documented no-op stub (confirmed both "spans multiple currencies" and "touches no asset at all" are legitimate tag usages, not reuse signals; a real check needs episode detection) — note the production ledger does have one likely-accidental case this would have caught: `"Collar WEGE3"` vs `"ColLar WEGE3"`, a case typo resolving as two separate investments instead of one.

## Repo layout notes

- `example/`, `example_my*/`, `example_old/`, `saida/`, `test_output*/`, `targeted_*/`, `fresh_output/`, `reports_new/`, `beangrow_output/` and stray `*.pbtxt` files at the repo root are generated/scratch outputs from manual runs of `beangrow-returns` against various ledgers — not source, safe to regenerate or ignore.
- `beangrow/protoc.exe` is a vendored Windows `protoc` binary used by `beangrow/Makefile` to regenerate `config_pb2.py` from `config.proto`.
