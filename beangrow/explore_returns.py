#!/usr/bin/env python3
"""Interactive NiceGUI explorer for beangrow cash flows and returns.

A lighter-weight, interactive alternative to reports.py's static HTML/PDF
output. Each table row is a *group* of cash flows -- all of a given
investment_id, all of a given asset, all of a given sector, and so on,
depending on which single grouping dimension is currently active -- with a
real IRR and Modified Dietz return computed per row via the same
returns.truncate_and_merge_cash_flows()/compute_returns() calls reports.py
already uses. Checking one or more rows plots that row's indexed (time-
weighted) return curve (returns.compute_indexed_returns(), full history) on
the chart below. This module never calls reports.generate_reports() -- it
shares the ledger-loading and investments.extract() steps with
compute_returns.py, then goes its own way.

Prices: a common_dashboards/market_data.py MarketData instance backs an
optional, user-triggered "Fetch missing prices" action (never automatic --
see build_ticker_ranges()/check_price_gaps() and index()'s
on_fetch_prices()). Fetched prices are injected as in-memory beancount Price
directives layered on top of the ledger's own; nothing is ever written back
to the ledger or to a prices.beancount file from here.
"""

from __future__ import annotations

import argparse
import collections
import datetime
import logging
import os
from os import path
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from beancount import loader
from beancount.core import data as bc_data
from beancount.core import getters
from beancount.core import prices
from beancount.core.amount import Amount
from nicegui import run, ui

from beangrow import config as configlib
from beangrow import configure
from beangrow import investments
from beangrow import reports
from beangrow import returns as returnslib
from beangrow.config_new import load_reporting_config, render_output_dir
from beangrow.explorer_config import ColumnConfig, ExplorerConfig, load_explorer_config
from beangrow.explorer_registry import (
    GroupingFunction,
    GroupRow,
    get_column_function,
    get_grouping_function,
)
from beangrow.investments import AccountData
from beangrow.returns import Pricer

# Same dark theme as dashboard/cashflow_tab.py's THEME_CSS (that project's
# own NiceGUI page, applied here per explicit request so the two tools look
# like one product) -- a plain copy, not a cross-project import: the two
# projects don't share a runtime dependency, only a visual convention.
THEME_CSS = """
:root { color-scheme: dark; }
body { background: #0f172a; color: #e2e8f0; }
.panel { background: rgba(15, 23, 42, 0.72); border: 1px solid rgba(148, 163, 184, 0.18); border-radius: 14px; }
.caption { color: #94a3b8; font-size: 0.875rem; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, Liberation Mono, monospace; }
"""


def emit_progress(message: str) -> None:
    print(f"INFO: {message}")
    logging.info(message)


def setup_logging(output_dir: str, verbosity: int) -> Path:
    """Console + file logging, same posture as compute_returns.py's
    setup_logging() but writing to its own explorer.log so the two tools
    don't clobber each other's log file when pointed at the same output_dir.
    """
    console_level = {0: logging.WARNING, 1: logging.INFO}.get(verbosity, logging.DEBUG)

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)

    console_handler = logging.StreamHandler()
    console_handler.setLevel(console_level)
    console_handler.setFormatter(logging.Formatter("%(levelname)-8s %(message)s"))
    root_logger.addHandler(console_handler)

    log_path = Path(output_dir).resolve() / "explorer.log"
    file_handler = logging.FileHandler(log_path, mode="w", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-8s [%(module)s:%(funcName)s:%(lineno)d] %(message)s"))
    root_logger.addHandler(file_handler)

    return log_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.strip())

    parser.add_argument("ledger", help="Beancount ledger file")
    parser.add_argument(
        "--config",
        help="Configuration for accounts and reports (optional, will infer if not provided).",
    )
    parser.add_argument(
        "--output-dir",
        help="Output directory for extract()'s debug files (optional, uses "
             "returns_reporting.toml's output_dir template if not provided).",
    )
    parser.add_argument(
        "--explorer-config",
        help="Directory containing explorer_config.toml (optional, defaults to "
             "the one next to this module).",
    )
    parser.add_argument(
        "-e", "--end-date", action="store", type=datetime.date.fromisoformat,
        help="The end date to compute cash flows and returns up to.",
    )
    parser.add_argument(
        "--target-currency",
        help="Override the auto-inferred reporting currency (default: infer "
             "from all loaded accounts' cost/flow currencies, falling back "
             "to BRL when that's ambiguous).",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Host to bind the NiceGUI server to.")
    parser.add_argument("--port", type=int, default=8090, help="Port for the NiceGUI server.")
    parser.add_argument(
        "-v", "--verbose", action="count", default=0,
        help="Increase console verbosity: -v for INFO, -vv for DEBUG.",
    )
    parser.add_argument(
        "-E", "--check-explicit-flows", action="store_true",
        help="Enable investments.extract()'s cross-check of the general "
             "categorization method against explicit per-signature handlers.",
    )

    return parser.parse_args()


def infer_target_currency(
    account_data: List[AccountData], override: Optional[str],
) -> str:
    """Auto-infer a reporting currency the same way reports.write_returns_html
    does (single cost currency, else single cash-flow currency), falling back
    to BRL when that inference is ambiguous or there's no data at all.
    """
    if override:
        return override
    if not account_data:
        return "BRL"
    cost_currencies = reports.get_cost_currencies(account_data)
    if len(cost_currencies) == 1:
        return cost_currencies[0]
    flow_currencies = reports.get_cash_flow_currencies(account_data)
    if len(flow_currencies) == 1:
        return flow_currencies[0]
    return "BRL"


def build_group_rows(
    account_data_map: Dict[str, AccountData],
    grouping_function: GroupingFunction,
    pricer: Pricer,
    price_map: prices.PriceMap,
    target_currency: str,
    date_start: Optional[datetime.date],
    date_end: datetime.date,
) -> List[GroupRow]:
    """Bucket every investment by the active grouping dimension, then compute
    each bucket's truncated+merged cash flows, IRR/Dietz, current value, and
    indexed (time-weighted) return curve once.

    Mirrors the exact call shape reports.py's write_returns_html already
    uses per report (reports.py:279-288), just per group here. An
    investment classified to None by grouping_function (still true for
    group_by_asset/group_by_asset_account/group_by_whole_portfolio's
    deliberate cross-dimension exclusion) is excluded rather than lumped
    into a catch-all bucket -- see explorer_registry.py's grouping
    functions for which dimensions get an "Other" bucket and which don't.
    Buckets that produce no flows in the current date window are dropped --
    a zeroed Returns row would convey nothing.

    Two passes: the first computes each row's own data including its
    current value; the second fills in `share` once the table's total value
    (the shares' shared denominator) is known.
    """
    buckets: Dict[str, List[AccountData]] = collections.defaultdict(list)
    for account_data in account_data_map.values():
        key = grouping_function(account_data)
        if key is None:
            continue
        buckets[key].append(account_data)

    Pending = Tuple[str, Tuple[AccountData, ...], Tuple[returnslib.CashFlow, ...],
                     "returnslib.Returns", "returnslib.Returns", float,
                     Tuple[datetime.date, ...], Tuple[float, ...], Optional[float]]
    pending: List[Pending] = []
    for key, members in sorted(buckets.items()):
        flows = returnslib.truncate_and_merge_cash_flows(pricer, members, date_start, date_end)
        if not flows:
            continue
        returns_irr = returnslib.compute_returns(flows, pricer, target_currency, date_end)
        returns_dietz = returnslib.compute_returns(
            flows, pricer, target_currency, date_end, dietz=True,
        )
        value = returnslib.compute_current_value(flows, pricer, target_currency)
        transactions = bc_data.sorted([txn for ad in members for txn in ad.transactions])
        index_dates, index_values = returnslib.compute_indexed_returns(
            price_map, target_currency, transactions, date_end,
        )
        total_return = (index_values[-1] / 100.0 - 1.0) if index_values else None
        pending.append((
            key, tuple(members), tuple(flows), returns_irr, returns_dietz, value,
            tuple(index_dates), tuple(index_values), total_return,
        ))

    total_value = sum(p[5] for p in pending)

    rows: List[GroupRow] = []
    for key, members, flows, returns_irr, returns_dietz, value, index_dates, index_values, total_return in pending:
        share = (value / total_value) if total_value else None
        rows.append(GroupRow(
            key=key, label=key, members=members, target_currency=target_currency,
            flows=flows, returns_irr=returns_irr, returns_dietz=returns_dietz,
            value=value, share=share, index_dates=index_dates, index_values=index_values,
            total_return=total_return,
        ))
    return rows


def format_value(value: object, column: ColumnConfig) -> object:
    if value is None:
        # A genuinely undefined value (see returns.py's "0 must mean zero,
        # never undefined" design principle) -- "-" is a deliberate,
        # scannable "not applicable" signal, not to be confused with a real
        # computed 0.00% or an empty/not-yet-loaded cell.
        return "-"
    if isinstance(value, str):
        # A column function opted to render its own literal display text
        # (e.g. col_last_date's "---" for a still-open position) -- pass it
        # through as-is rather than applying the column's declared type
        # formatting, which assumes a raw date/number/percent value.
        return value
    if column.type == "date":
        return value.strftime(column.format) if column.format else value.isoformat()
    if column.type == "number":
        return (column.format % value) if column.format else value
    if column.type == "percent":
        percent_value = value * 100
        return (column.format % percent_value + "%") if column.format else f"{percent_value:.2f}%"
    if column.type == "bool":
        return "Yes" if value else "No"
    return value


def build_row_dict(row: GroupRow, columns_cfg: List[ColumnConfig]) -> Dict[str, object]:
    row_dict: Dict[str, object] = {"key": row.key}
    for column in columns_cfg:
        row_dict[column.name] = format_value(get_column_function(column.function)(row), column)
    return row_dict


def build_ticker_ranges(
    account_data_map: Dict[str, AccountData], end_date: datetime.date,
) -> Dict[str, Tuple[datetime.date, datetime.date]]:
    """The (start, end) date range each account-asset-dimension ticker needs
    price coverage for -- from its earliest transaction to end_date.
    Tag-dimension AccountData (blank `.currency`, e.g. the `not_set`
    residual) are excluded: there's no single ticker to check for those.
    """
    ranges: Dict[str, Tuple[datetime.date, datetime.date]] = {}
    for account_data in account_data_map.values():
        if not account_data.currency or not account_data.transactions:
            continue
        first_date = min(txn.date for txn in account_data.transactions)
        existing = ranges.get(account_data.currency)
        ranges[account_data.currency] = (
            min(existing[0], first_date) if existing else first_date, end_date,
        )
    return ranges


def build_injected_prices(
    market_data: object, ticker_ranges: Dict[str, Tuple[datetime.date, datetime.date]],
) -> List[bc_data.Price]:
    """Every ticker's currently-*cached* price rows (get_series(...,
    refresh="skip"), local-cache-only, no MotherDuck round-trip), turned
    into in-memory beancount Price directives -- covers ALL tickers in
    ticker_ranges, not only currently-gapped ones.

    Deliberately re-reads every ticker rather than just the ones a given
    "Fetch missing prices" click just resolved: a ticker resolved in an
    *earlier* run (its MotherDuck check already persisted to
    market_data.duckdb) still starts every fresh page load/session with a
    price_map built from nothing but the ledger's own entries -- this is
    the only place that ever pulls the local cache's already-known-good
    data back in, so a previously-resolved ticker doesn't stay stuck
    showing only the ledger's own sparse @-price annotations forever.
    """
    injected: List[bc_data.Price] = []
    for ticker, (start, end) in sorted(ticker_ranges.items()):
        series = market_data.get_series(ticker, start, end, refresh="skip")
        for _, row in series.iterrows():
            injected.append(bc_data.Price(
                meta={}, date=row["date"], currency=ticker,
                amount=Amount(row["price"], row["currency"]),
            ))
    return injected


def check_price_gaps(
    market_data: object, ticker_ranges: Dict[str, Tuple[datetime.date, datetime.date]],
) -> List[str]:
    """Tickers MotherDuck has never been queried for, across their whole
    needed range -- local-cache-only (MarketData.is_checked(), never touches
    MotherDuck). This is "needs fetching," not "has zero cached rows": a
    ticker can already have rows purely from the ledger's own transaction-
    implied prices (added as a side effect of any prior get_series() call)
    without MotherDuck ever having been asked, and a plain emptiness check
    would then wrongly hide it from the "Fetch missing prices" button
    forever -- real bug found this way (`market_data` typed as `object`
    since MarketData is only ever imported inside main()'s sys.path bridge,
    never at module level).
    """
    return [
        ticker
        for ticker, (start, end) in sorted(ticker_ranges.items())
        if not market_data.is_checked(ticker, start, end)
    ]


def count_still_uncovered(
    market_data: object, tickers: List[str], ticker_ranges: Dict[str, Tuple[datetime.date, datetime.date]],
) -> int:
    """Of `tickers` (assumed already checked against MotherDuck), how many
    still have zero cached price rows in their range -- i.e. genuinely no
    coverage found, not merely "not yet checked". Purely informational (the
    post-fetch summary message); never drives check_price_gaps()'s own
    "needs fetching" signal.
    """
    uncovered = 0
    for ticker in tickers:
        start, end = ticker_ranges[ticker]
        if market_data.get_series(ticker, start, end, refresh="skip").empty:
            uncovered += 1
    return uncovered


def build_page(  # noqa: PLR0913
    account_data_map: Dict[str, AccountData],
    pricer: Pricer,
    price_map: prices.PriceMap,
    explorer_config: ExplorerConfig,
    target_currency_override: Optional[str],
    end_date: datetime.date,
    ledger_name: str,
    entries: bc_data.Entries,
    market_data: object,
    ticker_ranges: Dict[str, Tuple[datetime.date, datetime.date]],
    initial_gaps: List[str],
) -> None:
    target_currency = infer_target_currency(
        list(account_data_map.values()), target_currency_override,
    )
    dimensions_by_name = {d.name: d for d in explorer_config.grouping.dimensions}
    columns_cfg = explorer_config.table.columns
    date_filter_cfg = explorer_config.date_filter

    column_defs = [
        {"name": c.name, "label": c.label, "field": c.name, "sortable": True, "align": "left"}
        for c in columns_cfg
    ]
    default_visible = set(explorer_config.table.default_visible) or {c.name for c in columns_cfg}

    @ui.page("/")
    def index() -> None:
        ui.add_css(THEME_CSS)

        # Per-session price state (index() runs fresh per browser connection
        # -- these are already correctly scoped per session, not shared
        # across tabs): rebound by on_fetch_prices() below via `nonlocal`,
        # never touched automatically. Fetching is a deliberate user action
        # only -- see build_ticker_ranges()/check_price_gaps()'s docstrings
        # and the module docstring.
        session_entries = list(entries)
        session_price_map = price_map
        session_pricer = pricer
        session_gaps = list(initial_gaps)

        with ui.header(elevated=False).classes("panel items-center justify-between px-6 py-4"):
            with ui.column().classes("gap-0"):
                ui.label("Beangrow returns explorer").classes("text-xl font-semibold")
                ui.label(f"{len(account_data_map)} investments, reporting in {target_currency}").classes(
                    "caption"
                )
                ui.label(ledger_name).classes("caption mono")

            with ui.row().classes("items-center gap-3"):
                price_gap_label = ui.label().classes("caption")
                fetch_button = ui.button("Fetch missing prices").props("dark outline")

        with ui.column().classes("w-full max-w-[1600px] mx-auto p-6 gap-6"):
            initial_dimension = explorer_config.grouping.default
            initial_dim_cfg = dimensions_by_name.get(initial_dimension)
            state: Dict[str, object] = {
                "grouping_name": initial_dimension,
                "date_start": None,
                "date_end": end_date,
                "selected_keys": set(initial_dim_cfg.default_selected) if initial_dim_cfg else set(),
            }
            row_by_key: Dict[str, GroupRow] = {}

            with ui.row().classes("w-full flex-wrap gap-4 items-end"):
                column_select = ui.select(
                    {c["name"]: c["label"] for c in column_defs},
                    multiple=True,
                    value=sorted(default_visible),
                    label="Columns",
                ).classes("min-w-[240px]").props("dark")

                grouping_select = ui.select(
                    {d.name: d.label for d in explorer_config.grouping.dimensions},
                    value=initial_dimension,
                    label="Group by",
                ).classes("min-w-[200px]").props("dark")

                start_input = ui.input(
                    label=f"{date_filter_cfg.label}: start", placeholder="YYYY-MM-DD",
                ).classes("min-w-[160px]").props("dark")
                end_input = ui.input(
                    label=f"{date_filter_cfg.label}: end", placeholder="YYYY-MM-DD",
                ).classes("min-w-[160px]").props("dark")

            with ui.card().classes("panel w-full p-0 overflow-hidden"):
                table = (
                    ui.table(
                        columns=[c for c in column_defs if c["name"] in default_visible],
                        rows=[],
                        row_key="key",
                        selection="multiple",
                        pagination={"rowsPerPage": 25},
                    )
                    .classes("w-full")
                    .props("dense flat bordered dark")
                )

            with ui.card().classes("panel w-full p-4"):
                ui.label("Selected rows' indexed returns").classes("text-lg font-semibold")
                chart = ui.echart({
                    "backgroundColor": "transparent",
                    "xAxis": {
                        "type": "time",
                        "axisLabel": {"color": "#cbd5e1"},
                        "axisLine": {"lineStyle": {"color": "#475569"}},
                    },
                    "yAxis": {
                        "type": "value",
                        "name": "",
                        "nameTextStyle": {"color": "#cbd5e1"},
                        "axisLabel": {"color": "#cbd5e1"},
                        "splitLine": {"lineStyle": {"color": "#334155"}},
                    },
                    "legend": {"data": [], "top": 0, "textStyle": {"color": "#cbd5e1"}},
                    "series": [],
                    "tooltip": {"trigger": "axis"},
                    "grid": {"left": 60, "right": 30, "top": 40, "bottom": 40},
                }).classes("w-full").style("height: 400px;")

            def update_price_gap_ui() -> None:
                if session_gaps:
                    price_gap_label.text = (
                        f"{len(session_gaps)}/{len(ticker_ranges)} ticker(s) not yet checked against MotherDuck"
                    )
                    fetch_button.set_visibility(True)
                else:
                    price_gap_label.text = "All tickers checked against MotherDuck"
                    fetch_button.set_visibility(False)

            update_price_gap_ui()

            async def on_fetch_prices() -> None:
                """The only place a MotherDuck round-trip can happen from
                this page -- never automatic. Fetches exactly the tickers
                currently in session_gaps, rebuilds session_price_map/
                session_pricer from the ledger's own entries plus the newly
                fetched prices (in-memory only -- no ledger file or
                prices.beancount is ever written from here), then re-runs
                refresh() so the table/chart reflect the new prices.
                """
                nonlocal session_price_map, session_pricer, session_gaps
                fetch_button.set_enabled(False)
                pending = list(session_gaps)
                # A single notification handle, updated/dismissed in place --
                # ui.notify() is fire-and-forget with no returned handle, which
                # previously left this "in progress" message stuck on screen
                # forever (it and the later "Done" notify were two unrelated
                # notifications; nothing ever told the first one to go away).
                notification = ui.notification(
                    f"Fetching prices for {len(pending)} ticker(s)…",
                    type="ongoing", spinner=True, timeout=None,
                )

                try:
                    for ticker in pending:
                        start, end = ticker_ranges[ticker]
                        # The real MotherDuck round-trip (or a cheap no-op if
                        # already checked) -- result discarded here, re-read
                        # below via build_injected_prices() along with every
                        # other ticker's already-cached data.
                        await run.io_bound(
                            market_data.get_series, ticker, start, end, refresh="check",
                        )

                    # Re-reads ALL tickers' local cache, not just `pending` --
                    # see build_injected_prices()'s docstring: this is what
                    # keeps a ticker resolved by an earlier click/session
                    # showing its real data now too, instead of only ever
                    # reflecting whatever this one click happened to fetch.
                    injected = build_injected_prices(market_data, ticker_ranges)
                    session_price_map = prices.build_price_map(session_entries + injected)
                    session_pricer = Pricer(session_price_map)
                    # count_still_uncovered(), not another check_price_gaps() call: every
                    # ticker in `pending` has now been checked against MotherDuck (whether
                    # or not it found anything), so check_price_gaps() would correctly
                    # report zero gaps here -- the "N still have no coverage" message below
                    # needs the separate "checked but genuinely empty" question instead.
                    still_missing = count_still_uncovered(market_data, pending, ticker_ranges)
                    session_gaps = check_price_gaps(market_data, ticker_ranges)
                    update_price_gap_ui()
                    refresh()
                except Exception:
                    # Surface failures instead of letting NiceGUI swallow an
                    # uncaught task exception -- a silent failure here is
                    # indistinguishable from "nothing to update" from the
                    # user's side, which is exactly what made a prior bug
                    # report of this feature hard to diagnose.
                    logging.exception("Fetching prices failed")
                    notification.type = "negative"
                    notification.spinner = False
                    notification.message = "Fetching prices failed -- see explorer.log for details."
                    notification.timeout = 5.0
                    notification.update()  # property setters don't push to the client on their own
                    fetch_button.set_enabled(True)
                    return

                fetch_button.set_enabled(True)
                notification.type = "warning" if still_missing else "positive"
                notification.spinner = False
                notification.message = (
                    "Done fetching."
                    + (f" {still_missing} ticker(s) still have no price data (no MotherDuck coverage)."
                       if still_missing else " All tickers now have price data.")
                )
                notification.timeout = 5.0
                notification.update()  # property setters don't push to the client on their own

            fetch_button.on_click(on_fetch_prices)

            def on_columns_change(e) -> None:
                chosen = set(e.value) if e.value else set()
                table.columns = [c for c in column_defs if c["name"] in chosen]
                table.update()

            column_select.on_value_change(on_columns_change)

            def on_grouping_change(e) -> None:
                state["grouping_name"] = e.value
                dim = dimensions_by_name.get(e.value)
                # Previous selection belongs to a different key-space (tickers vs
                # investment ids vs "portfolio") -- reset to this dimension's own
                # configured defaults rather than carrying over meaningless keys.
                state["selected_keys"] = set(dim.default_selected) if dim else set()
                refresh()

            grouping_select.on_value_change(on_grouping_change)

            def on_date_change(_e) -> None:
                state["date_start"] = (
                    datetime.date.fromisoformat(start_input.value) if start_input.value else None
                )
                state["date_end"] = (
                    datetime.date.fromisoformat(end_input.value) if end_input.value else end_date
                )
                refresh()

            start_input.on_value_change(on_date_change)
            end_input.on_value_change(on_date_change)

            def on_select(_e) -> None:
                state["selected_keys"] = {row["key"] for row in table.selected}
                update_chart()

            table.on_select(on_select)

            def update_chart() -> None:
                """Plot each selected row's indexed (time-weighted) return curve
                -- rebased to 100 at its own start, so curves are directly
                comparable regardless of position size -- not raw market value
                (which would just track contribution size/timing, not
                performance; see returns.compute_indexed_returns()'s docstring).
                Reuses each row's own already-computed curve (build_group_rows()
                computes it once per refresh) rather than recomputing here.

                With 2+ rows selected, adds one more curve: a genuine combined
                (not merely averaged) index computed over the union of every
                selected row's own transactions -- inherently value-weighted,
                since a bigger position contributes more to the shared balance
                and therefore more to the chained return ratios, the same way a
                blended fund's NAV is value-weighted across its holdings.
                """
                selected_rows = [
                    row_by_key[key] for key in sorted(state["selected_keys"]) if key in row_by_key
                ]
                series = [
                    {
                        "name": row.label,
                        "type": "line",
                        "showSymbol": False,
                        "lineStyle": {"width": 2},
                        "data": [
                            [d.isoformat(), v] for d, v in zip(row.index_dates, row.index_values)
                        ],
                    }
                    for row in selected_rows
                ]

                if len(selected_rows) > 1:
                    combined_transactions = bc_data.sorted([
                        txn
                        for row in selected_rows
                        for ad in row.members
                        for txn in ad.transactions
                    ])
                    combined_dates, combined_values = returnslib.compute_indexed_returns(
                        session_price_map, target_currency, combined_transactions, state["date_end"],
                    )
                    series.append({
                        "name": "Weighted average",
                        "type": "line",
                        "showSymbol": False,
                        "lineStyle": {"width": 3, "type": "dashed"},
                        "color": "#f8fafc",
                        "data": [
                            [d.isoformat(), v] for d, v in zip(combined_dates, combined_values)
                        ],
                    })

                chart.options["series"] = series
                chart.options["legend"]["data"] = [s["name"] for s in series]
                chart.options["yAxis"]["name"] = "Return (100 = start)"
                chart.update()

            def refresh() -> None:
                nonlocal row_by_key
                dim = dimensions_by_name.get(state["grouping_name"])
                if dim is None:
                    group_rows: List[GroupRow] = []
                else:
                    grouping_fn = get_grouping_function(dim.function)
                    group_rows = build_group_rows(
                        account_data_map, grouping_fn, session_pricer, session_price_map, target_currency,
                        state["date_start"], state["date_end"],
                    )
                row_by_key = {r.key: r for r in group_rows}
                state["selected_keys"] = set(state["selected_keys"]) & row_by_key.keys()

                table.rows = [build_row_dict(r, columns_cfg) for r in group_rows]
                table.selected = [
                    row for row in table.rows if row["key"] in state["selected_keys"]
                ]
                table.update()
                update_chart()

            refresh()


def _load_ledger_via_beancount_loader(ledger_path: str):
    """Superseded by LedgerIndex.load_ledger() below. Kept for diff visibility; not called."""
    entries, _, options_map = loader.load_file(ledger_path)
    accounts = getters.get_accounts(entries)
    dcontext = options_map["dcontext"]
    return entries, accounts, dcontext


def main() -> None:
    args = parse_args()

    end_date = args.end_date or datetime.date.today()
    ledger_path = Path(args.ledger).resolve()

    reporting_config = load_reporting_config()
    explorer_config = load_explorer_config(
        Path(args.explorer_config).resolve() if args.explorer_config else None
    )

    output_dir = args.output_dir or render_output_dir(reporting_config.output_dir, ledger_path)
    os.makedirs(output_dir, exist_ok=True)
    log_path = setup_logging(output_dir, args.verbose)
    logging.info("Full debug trace is being written to: %s", log_path)

    logging.info("Reading ledger: %s", args.ledger)
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "common_dashboards"))
    from ledger_index import LedgerIndex
    from market_data import MarketData

    # Kept (not just .load_ledger()'s return values) so MarketData can reuse
    # this same open connection -- see market_data.py's CLAUDE.md: DuckDB
    # refuses to ATTACH a file already open as another connection's primary
    # database in the same process, so sync_txn_prices() reads through a
    # supplied LedgerIndex's own .query() instead of opening a second one.
    ledger_index = LedgerIndex(ledger_path)
    entries, _errors, options_map = ledger_index.load_ledger()
    accounts = getters.get_accounts(entries)
    dcontext = options_map["dcontext"]

    if args.config:
        logging.info("Using provided config: %s", args.config)
        config = configlib.read_config(args.config, [], accounts)
    else:
        logging.info("No config provided, inferring automatically...")
        config = configure.infer_configuration(entries, options_map, None)

    emit_progress(
        "Prepared config with "
        f"{len(config.investments.investment)} investments and "
        f"{len(config.groups.group)} report groups."
    )

    emit_progress("Extracting investment cash flows and balances...")
    account_data_map = investments.extract(
        entries, dcontext, config, end_date, args.check_explicit_flows,
        path.join(output_dir, "investments"), reporting_config,
    )

    emit_progress(
        f"Loaded {sum(len(ad.cash_flows) for ad in account_data_map.values())} "
        f"cash flows across {len(account_data_map)} investments."
    )

    market_data = MarketData(ledger_index=ledger_index)
    ticker_ranges = build_ticker_ranges(account_data_map, end_date)
    # Layer in every ticker's already-cached price data (local-only, no
    # MotherDuck round-trip) before the page ever renders -- see
    # build_injected_prices()'s docstring: without this, a ticker resolved
    # in an earlier run would show only the ledger's own sparse @-price
    # annotations on every subsequent fresh page load.
    cached_prices = build_injected_prices(market_data, ticker_ranges)
    price_map = prices.build_price_map(entries + cached_prices)
    pricer = Pricer(price_map)
    initial_gaps = check_price_gaps(market_data, ticker_ranges)
    emit_progress(
        f"{len(initial_gaps)}/{len(ticker_ranges)} ticker(s) not yet checked against "
        "MotherDuck (checked locally only -- nothing was queried from MotherDuck; use "
        "the explorer's \"Fetch missing prices\" button to do that)."
    )

    # Note: reports.generate_reports() is never called -- this tool bypasses
    # reports.py entirely and consumes account_data_map directly.
    build_page(
        account_data_map, pricer, price_map, explorer_config,
        args.target_currency, end_date, ledger_path.name,
        entries, market_data, ticker_ranges, initial_gaps,
    )

    ui.run(host=args.host, port=args.port, title="beangrow explorer", reload=False, show=False)


if __name__ in {"__main__", "__mp_main__"}:
    main()
