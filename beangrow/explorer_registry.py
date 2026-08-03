#!/usr/bin/env python3
"""Name-keyed registries for the returns explorer's column and grouping functions.

Mirrors investments.py's `_signature_registry`/`register()` pattern: the TOML
config (explorer_config.py) only ever names a function by string, and this
module resolves that name to the actual callable at page-build time. A typo
in the TOML surfaces as a clear KeyError here rather than silently doing
nothing, matching the existing `_signature_registry[sig]` lookup posture in
investments.py.

A table row is a *group* of cash flows (all of a given investment_id, all of
a given sector, ...), not a single cash flow: GroupRow carries the group's
member AccountData plus its already-computed IRR/Dietz Returns. Grouping
functions (AccountData -> Optional[str]) decide which bucket, if any, an
investment belongs to for the currently active dimension; column functions
(GroupRow -> object) read off a value to display.

Adding a new column or grouping dimension later only requires one new
`@register_column`/`@register_grouping` function here plus a matching entry
in explorer_config.toml -- no changes to explore_returns.py's page-building
code.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Callable, Dict, Optional, Tuple

from beangrow.investments import AccountData, CashFlow
from beangrow.returns import Returns


@dataclass(frozen=True)
class GroupRow:
    """One table row: the AccountData members sharing a grouping key, plus
    that group's truncated+merged cash flows and the IRR/Dietz results
    already computed for the currently active date-range window.

    Built once per refresh() (i.e. once per grouping-dimension change or
    date-range change), not recomputed per column read -- so the
    truncate_and_merge_cash_flows() call plus the two compute_returns()
    calls happen exactly once per group per refresh, and column functions
    below are pure attribute reads.
    """

    key: str  # ticker / investment id / "portfolio"
    label: str  # display label (== key for now)
    members: Tuple[AccountData, ...]
    target_currency: str
    flows: Tuple[CashFlow, ...]  # truncate_and_merge_cash_flows() result
    returns_irr: Returns
    returns_dietz: Returns
    value: float  # current market value of still-open holdings, target_currency
    share: Optional[float]  # value / total value across every row in this table; None if the table's total is 0
    index_dates: Tuple[date, ...]  # compute_indexed_returns() -- time-weighted return curve, rebased to 100
    index_values: Tuple[float, ...]
    total_return: Optional[float]  # (index_values[-1] / 100) - 1; None if index_values is empty


# --- Grouping functions ------------------------------------------------------
# Signature: (account_data: AccountData) -> Optional[str]. None means
# "excluded from this dimension": the caller drops that AccountData rather
# than lumping it into a fabricated catch-all group.

GroupingFunction = Callable[[AccountData], Optional[str]]
_grouping_registry: Dict[str, GroupingFunction] = {}


def register_grouping(name: str) -> Callable[[GroupingFunction], GroupingFunction]:
    def decorator(func: GroupingFunction) -> GroupingFunction:
        _grouping_registry[name] = func
        return func

    return decorator


def get_grouping_function(name: str) -> GroupingFunction:
    try:
        return _grouping_registry[name]
    except KeyError:
        msg = (
            f"No grouping function registered as {name!r}. "
            f"Known grouping functions: {sorted(_grouping_registry)}"
        )
        raise KeyError(msg) from None


@register_grouping("group_by_asset")
def group_by_asset(account_data: AccountData) -> Optional[str]:
    """Account-asset dimension only (see REFACTOR_ROADMAP.md's dual-dimension
    model). An account-asset-dimension AccountData always has `account` set;
    an investment_id-dimension one never does (configure.py's
    account_asset_investment_id-vs-tag split). Excluding the latter here
    keeps this a sum within one dimension -- mixing them would double-count
    any tagged transaction under whichever ticker its account-asset
    investment also belongs to.
    """
    if not account_data.account:
        return None
    return account_data.currency


@register_grouping("group_by_asset_account")
def group_by_asset_account(account_data: AccountData) -> Optional[str]:
    """Account-asset dimension, keyed on the raw account instead of the
    ticker (group_by_asset) -- e.g. useful when the same ticker is held
    across several brokers/accounts and you want them kept apart rather
    than lumped into one row. Same cross-dimension exclusion as
    group_by_asset() -- see there.
    """
    if not account_data.account:
        return None
    return account_data.account


@register_grouping("group_by_investment_id")
def group_by_investment_id(account_data: AccountData) -> Optional[str]:
    """investment_id dimension only -- excludes account-asset-dimension
    AccountData, the mirror image of group_by_asset() above.
    """
    if account_data.account:
        return None
    return account_data.id


@register_grouping("group_by_whole_portfolio")
def group_by_whole_portfolio(account_data: AccountData) -> Optional[str]:
    """One ungrouped bucket lumping every account-asset investment together
    -- the always-complete elementary partition. investment_id-dimension
    AccountData is excluded (same reasoning as group_by_asset() above) to
    avoid double-counting a tagged transaction on top of its account-asset
    home; explore the tag dimension via group_by_investment_id instead.
    """
    if not account_data.account:
        return None
    return "portfolio"


@register_grouping("group_by_strategy_stub")
def group_by_strategy_stub(account_data: AccountData) -> Optional[str]:
    """Investment_id -> strategy classification is future work, so every
    account-asset-dimension investment falls into one "Other" catch-all
    (nothing finer to classify by yet) rather than vanishing from the table
    entirely -- still excludes investment_id-dimension investments, the same
    cross-dimension scoping group_by_asset()/group_by_whole_portfolio() use,
    to avoid double-counting a tagged transaction under both its tag and its
    account-asset home.
    """
    if not account_data.account:
        return None
    return "Other"


@register_grouping("group_by_sector_stub")
def group_by_sector_stub(account_data: AccountData) -> Optional[str]:
    """Same rationale as group_by_strategy_stub; sector classification is future work."""
    if not account_data.account:
        return None
    return "Other"


# --- Column functions ---------------------------------------------------------
# Signature: (row: GroupRow) -> object. Each returns the *raw* value; the
# page applies a column's `format`/`type` when rendering, so the same
# function works regardless of how a column happens to be displayed.

ColumnFunction = Callable[[GroupRow], object]
_column_registry: Dict[str, ColumnFunction] = {}


def register_column(name: str) -> Callable[[ColumnFunction], ColumnFunction]:
    def decorator(func: ColumnFunction) -> ColumnFunction:
        _column_registry[name] = func
        return func

    return decorator


def get_column_function(name: str) -> ColumnFunction:
    try:
        return _column_registry[name]
    except KeyError:
        msg = (
            f"No column function registered as {name!r}. "
            f"Known column functions: {sorted(_column_registry)}"
        )
        raise KeyError(msg) from None


@register_column("col_group_key")
def col_group_key(row: GroupRow) -> str:
    return row.label


@register_column("col_member_count")
def col_member_count(row: GroupRow) -> int:
    return len(row.members)


@register_column("col_flow_count")
def col_flow_count(row: GroupRow) -> int:
    return len(row.flows)


@register_column("col_first_date")
def col_first_date(row: GroupRow) -> Optional[date]:
    return row.returns_irr.first_date if row.flows else None


@register_column("col_last_date")
def col_last_date(row: GroupRow) -> object:
    """The group's last cash-flow date -- or "---" when that date is really
    returns.truncate_cash_flows()'s synthetic still-open-as-of-the-query's-
    end-date boundary flow (source == "close"), not a real event. Showing
    today's date there reads as "something happened today," which is
    misleading for a position that's simply still held.

    Checked by date match against row.returns_irr.last_date (itself derived
    from a proper date-sort inside compute_returns()), not row.flows[-1]:
    truncate_and_merge_cash_flows() sorts its merged list by CashFlow.id, not
    date, so for a multi-member group (e.g. whole_portfolio) the
    chronologically-last flow isn't reliably the last element.
    """
    if not row.flows:
        return None
    last_date = row.returns_irr.last_date
    if any(cf.source == "close" and cf.date == last_date for cf in row.flows):
        return "---"
    return last_date


@register_column("col_target_currency")
def col_target_currency(row: GroupRow) -> str:
    return row.target_currency


@register_column("col_share")
def col_share(row: GroupRow) -> Optional[float]:
    """This row's current market value as a fraction of every row's combined
    current value in the active grouping's table (not the whole ledger --
    a filtered/date-truncated table's shares still sum to ~100% of what's
    actually shown). None (blank) when the table's total value is 0 (e.g.
    every row is fully closed/realized, nothing currently held)."""
    return row.share


@register_column("col_return_total")
def col_return_total(row: GroupRow) -> Optional[float]:
    """Cumulative time-weighted return between First date and Last date
    (see returns.compute_indexed_returns()) -- unlike IRR/Dietz, this
    ignores contribution size/timing entirely: it's the pure compounded
    price/value return an investor earned per BRL invested, the same way a
    fund's NAV-per-quota return would be computed."""
    return row.total_return


@register_column("col_irr_total")
def col_irr_total(row: GroupRow) -> Optional[float]:
    return row.returns_irr.total


@register_column("col_irr_exdiv")
def col_irr_exdiv(row: GroupRow) -> Optional[float]:
    return row.returns_irr.exdiv


@register_column("col_irr_div")
def col_irr_div(row: GroupRow) -> Optional[float]:
    return row.returns_irr.div


@register_column("col_dietz_total")
def col_dietz_total(row: GroupRow) -> Optional[float]:
    return row.returns_dietz.total


@register_column("col_dietz_exdiv")
def col_dietz_exdiv(row: GroupRow) -> Optional[float]:
    return row.returns_dietz.exdiv


@register_column("col_dietz_div")
def col_dietz_div(row: GroupRow) -> Optional[float]:
    return row.returns_dietz.div
