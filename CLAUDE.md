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

# Interactive NiceGUI returns explorer (grouped rows, real IRR/Dietz columns,
# multi-series portfolio-value chart) -- an alternative to the HTML/PDF reports above
uv run beangrow-explore ledger.beancount --config config.pbtxt --port 8090

# Lint / type-check
ruff check .
pyright

# Tests (two suites: pytest-style tests/, plus one older unittest-style file
# beangrow/returns_test.py that pytest also collects)
pytest
pytest tests/test_exercise_normalization.py -k splits_supported_candidate
```

Entry points (declared in `pyproject.toml`, installed as console scripts): `beangrow-returns` → `compute_returns.main`, `beangrow-prices` → `download_prices.main`, `beangrow-prices-file` → `download_prices_from_file.main`, `beangrow-explore` → `explore_returns.main`. `configure.py` and `compute_returns_beam.py` (an Apache Beam variant) are run directly, not installed as scripts.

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

## Interactive returns explorer (`explore_returns.py`, `explorer_config.py`/`.toml`, `explorer_registry.py`)

A NiceGUI web page, added alongside `compute_returns.py` as a second, interactive entry point — it shares the same ledger/config-loading and `investments.extract()` step, but **never calls `reports.generate_reports()`**; it reads `account_data_map` directly and goes its own way. Not part of upstream beangrow, not documented in the roadmap/history of the original project this was forked from.

- **Row grain is a *group* of cash flows, not one cash flow.** Exactly one grouping dimension is active at a time — `asset` (keyed on `AccountData.currency`), `asset_account` (keyed on `AccountData.account` instead — useful when the same ticker is split across several brokers), `investment_id` (keyed on `AccountData.id`), `whole_portfolio` (one row, everything lumped together), or `strategy`/`sector` (no real investment_id→category mapping exists yet; every account-asset-dimension investment falls into one "Other" catch-all instead — not a fabricated per-category bucket, just an honest "unclassified" placeholder). Switching dimensions is a "group by" dropdown, not a filter checklist. `asset`/`asset_account`/`whole_portfolio`/`strategy`/`sector` only include account-asset-dimension `AccountData` (`bool(account_data.account)`); `investment_id` only includes the tag dimension — mixing them would double-count a tagged transaction under both its tag and its account-asset home (see the dual-dimension model note above).
- **The `investment_id` dimension includes a synthetic `"not_set"` row** (`investments.build_untagged_residual_account_data()`, `investment_resolution.UNTAGGED_RESIDUAL_ID`) for every cash flow/transaction the account-asset dimension already captured but no `investment_id` tag claims — built by filtering the account-asset dimension's own already-extracted results, not a third extraction pass, and inserted into `account_data_map` by `extract()` itself, so it shows up automatically. A tag value that's an empty string (`entry.meta.get(key) == ""`) counts as untagged, not as its own distinct tag — see `investment_resolution.has_investment_id_tag()`, the one place "is this transaction tagged" is decided (used consistently by config inference, the residual, and the consistency check, after a real bug where they disagreed — `refactor_history.md` entry 12). Its `cost_currency` is set to its own dominant cash-flow currency (BRL fallback), not left blank — needed so `returns.truncate_cash_flows()` can still value its still-open positions at the query's end date; leaving it `None` silently dropped that boundary flow entirely (entry 13).
- **A row's "last date" column shows `"---"` instead of today's date when that date is really `truncate_cash_flows()`'s synthetic still-open boundary flow**, not a real transaction (`explorer_registry.col_last_date`, entry 13) — applies to any currently-open position/group, not just `not_set`.
- **Each row gets a real IRR and Modified Dietz return**, computed via `returns.truncate_and_merge_cash_flows()` + `returns.compute_returns()` (×2, once per methodology) per group — the exact call shape `reports.write_returns_html` already uses (`reports.py:279-288`), including its synthetic open/close cash-flow injection for still-open positions at the return-computation end date.
- **Each row also gets a Share and a Return column.** Share (`col_share`) is this row's current market value (`returns.compute_current_value()`, summed from the group's `truncate_cash_flows()`-synthesized "close" boundary flows) divided by the *active table's own total* — so shares sum to ~100% of whatever the current grouping/date-filter is showing, not the whole ledger. Return (`col_return_total`) is a third, deliberately different methodology from IRR (annualized, money-weighted) and Dietz (cumulative, money-weighted): `returns.compute_indexed_returns()` builds a chain-linked Time-Weighted Return (TWR) index, rebased to 100 at the row's first data point — new contributions/withdrawals never move the index by themselves, only value changes do, the same construction as a mutual fund's NAV-per-quota.
- **A date-range control narrows the return-computation window** (passed straight through as `truncate_and_merge_cash_flows`'s `date_start`/`date_end`) but never clips the chart — chart curves always show a selected row's full transaction history.
- **Checking one or more table rows** plots each selected row's *indexed* return curve (`row.index_dates`/`row.index_values`, the same `compute_indexed_returns()` result the Return column summarizes — reused, not recomputed) rather than raw market value: curves rebased to 100 are directly comparable regardless of position size, and aren't dominated by contribution timing/size the way an absolute-value chart is. With 2+ rows checked, one more "Weighted average" curve is added, computed by re-running `compute_indexed_returns()` over the *union* of every selected row's transactions in one call — inherently value-weighted (a bigger position contributes more to the shared balance, hence more to the chained return ratios) rather than a naive average of the separate curves.
- **Columns, grouping dimensions, and their default on-load state are all TOML-configured** (`explorer_config.toml`, loaded by `explorer_config.py`), with column-calculation and grouping functions resolved by name through a registry in `explorer_registry.py` (`register_column`/`register_grouping`, mirroring `investments.py`'s own `register()`/`_signature_registry` pattern for explicit cash-flow handlers) — adding a column or a grouping dimension later is a new registered function plus a TOML entry, not a page-rendering code change.
- `GroupRow` (`explorer_registry.py`) is the core data structure: a grouping key/label, its member `AccountData` tuple, the group's truncated+merged `CashFlow`s, its already-computed IRR/Dietz `Returns`, current `value`/`share`, and its `index_dates`/`index_values`/`total_return`. Built once per UI refresh (grouping-dimension change, date-range change) in a two-pass `build_group_rows()` (first pass computes each row's own value; second pass divides by the table's total to fill in `share`), not recomputed per column read.
- **Dark theme, matching `dashboard/cashflow_tab.py`'s** — `explore_returns.py`'s own `THEME_CSS` constant is a plain copy of that project's (not a cross-project runtime import; the two apps share no dependency, only a visual convention), applied via `ui.add_css()`, with `.panel`-classed cards, `dark` props on selects/inputs/table, and dark-compatible echarts styling.
- **Prices, user-triggered only, via `common_dashboards/market_data.py`** (the first real consumer of that module — entry 18): the header shows "N tickers have no cached price data" (`build_ticker_ranges()` + `check_price_gaps()`, local-cache-only, zero network) and a "Fetch missing prices" button that's the *only* place a MotherDuck round-trip can happen from this page — nothing fetches automatically. Fetched prices become in-memory `beancount.core.data.Price` directives layered on the ledger's own (`price_map`/`pricer` rebuilt from `entries + injected`); nothing is ever written back to the ledger or to `prices.beancount` from here (that's `MarketData.export_price_directives()`, a separate, not-wired-in action). `price_map`/`pricer` are genuinely per-session state inside `index()` for this reason — rebindable via `nonlocal` from the fetch handler, not the shared, page-build-time closures they were before. Confirmed real value against production data: `PETR4`'s IRR went from ~0% (cost-fallback only) to a real 7.54% once actual MotherDuck history was injected. Confirmed real limits too: MotherDuck has no coverage for a ticker literally named `"ALPHABET"` in this ledger (its real B3 BDR ticker is `GOGL34`) and none for `TESOUROSELIC2025` (Brazilian fixed income isn't in B3's COTAHIST/DDE feed at all) — this integration doesn't fix either of those, by design.
- The investment-id metadata key used for transaction matching (`investments.extract_transactions_for_account`'s `is_direct_match`) is resolved from `reporting_config.schema.investment_id_meta_key` and threaded through `extract()` → `process_account_entries()` → `extract_transactions_for_account()` — previously this was hardcoded to the literal `"investment_id"` at the matching site even though the TOML schema already claimed to make it configurable (fixed; see `refactor_history.md` entry 10 for what broke and how it was verified).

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
