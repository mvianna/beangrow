#!/usr/bin/env python3
"""Library code to compute returns from series of cash flows."""

__copyright__ = "Copyright (C) 2020  Martin Blais"
__license__ = "GNU GPLv2"

import collections
import datetime
import itertools
import logging
import typing
from typing import Dict, List, Optional, Tuple

import numpy as np
from beancount.core import convert, data, prices
from beancount.core.amount import Amount
from beancount.core.inventory import Inventory
from beancount.core.number import ZERO
from beancount.core.position import Position
from scipy.optimize import fsolve

from beangrow.investments import AccountData, CashFlow, Cat, compute_balance_at

# Basic type aliases.
Account = str
Currency = str
Date = datetime.date
Array = np.ndarray

ONE_DAY = datetime.timedelta(days=1)

class Pricer:
    """A price database that remembers the queried prices and dates."""

    def __init__(self, price_map: prices.PriceMap) -> None:
        """Create a new pricer object."""
        self.price_map = price_map
        self.required_prices = collections.defaultdict(set)

    def get_value(self, pos: Position, date: Date) -> Amount:
        """Return the value and save the conversion rate."""
        price_dates = []
        price = convert.get_value(pos, self.price_map, date, price_dates)

        # Add prices found to the list of queried ones.
        for found_date, found_rate in price_dates:
            self.required_prices[(pos.units.currency, date)].add(
                (price.currency, found_date, found_rate)
            )

        return price

    def convert_amount(
        self, amount: Amount, target_currency: Currency, date: Date
    ) -> Amount:
        """Convert an amount to a specific currency."""
        # TODO(blais): Save the amount here too.
        return convert.convert_amount(
            amount, target_currency, self.price_map, date=date
        )


def net_present_value(irr: float, cash_flows: Array, years: Array) -> float:
    """Net present value; objective function for optimizer."""
    # Note: We handle negative roots as per https://github.com/beancount/beangrow/issues/4.
    irr_value = float(np.atleast_1d(irr)[0])
    r = 1.0 + irr_value
    if np.isclose(r, 0.0):
        return float(np.sign(np.sum(cash_flows)) or 1.0) * 1e18

    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        npv = np.sum(cash_flows / (np.sign(r) * (np.abs(r) ** years)))

    if not np.isfinite(npv):
        return float(np.sign(np.sum(cash_flows)) or 1.0) * 1e18
    return float(npv)


def compute_dietz(
    dated_flows: List[CashFlow],
    pricer: Pricer,
    target_currency: Currency,
    end_date: Date,
) -> Optional[float]:
    """
    Compute the Modified Dietz return.

    Returns None (not 0.0) whenever a rate genuinely can't be solved for --
    0.0 is reserved for a real, computed zero return; see compute_irr()'s
    docstring / REFACTOR_ROADMAP.md's "0 must mean zero" design principle.

     The Modified Dietz return is a method to compute the return of a series of cash
     flows. It's a time-weighted return that takes into account the time at which
    each cash flow occurs.

    Source: https://en.wikipedia.org/wiki/Modified_Dietz_method

    Formula:

    return = (B - A - F) / (A + sum(W_i * F_i))

    Where:
    B = End value
    A = Start value
    F = Sum of cash flows
    W_i = Weight of each cash flow
    F_i = Cash flow amount

    The weight of each cash flow is computed as:

    W_i = (C - D_i) / C

    Where:
    C = Number of days in the period
    D_i = Number of days from the start of the period to the date of the cash flow


    Args:
    ----
        dated_flows (List[CashFlow]): list of cash flows.
        pricer (Pricer): pricer object to convert amounts to target currency.
        target_currency (Currency): target currency.
        end_date (Date): end date of the period.

    """
    # The last cash flow is a fictitious one that represents the current position.
    # I need to remove it to compute the Dietz return.

    # All flows sharing one date is a real, undefined case, not just a
    # hypothetical: a position received entirely via inter-account transfer
    # (categorize_entry's Cat.OTHER handling correctly makes the transfer
    # itself flow-silent) can end up with its *only* recorded flows being a
    # same-day redemption -- there's no entry date/cost on this account's
    # own books, so no time-weighted return can be computed from them alone
    # (the weight/average-capital formula below degenerates to either a
    # flat -100% or the average_capital~0 fallback, never a real answer).
    # Found via a real closed position (an inter-account Tesouro Direto
    # transfer) that produced a believable-looking but meaningless -99.81%;
    # see refactor_history.md.
    if len({flow.date for flow in dated_flows}) < 2:
        return None

    start_date: None | Date = None
    days_in_period: int = 1

    logging.debug("Inside Dietz. From %s to %s", start_date, end_date)

    # Array of cash flows, converted to target currency.
    usd_flows = []
    usd_weights = []
    start_value: float = 0.0
    end_value: float = 0.0
    val = 0.0
    for flow in dated_flows:
        usd_amount = -float(
            pricer.convert_amount(flow.amount, target_currency, date=flow.date).number  # type: ignore[]
        )
        if flow.source == "open":
            start_value -= usd_amount
        elif flow.source == "close":
            end_value -= usd_amount
            val -= float(flow.amount.number)  # type: ignore[]
        else:
            if start_date is None:
                logging.debug("Setting start date to %s", flow.date)
                start_date = flow.date
                days_in_period = max((end_date - start_date).days, 1)

            # Formula: W_i = (C - D_i) / C
            weight = (
                days_in_period - (flow.date - start_date).days + 1
            ) / days_in_period
            usd_flows.append(usd_amount)  # type: ignore[]
            usd_weights.append(weight)

    cash_flows = np.array(usd_flows)
    weights = np.array(usd_weights)

    weight_sum = 0
    for i in range(len(cash_flows)):
        weight_sum += weights[i] * cash_flows[i]

    # Note: end_value/start_value are legitimately both 0.0 whenever the
    # position needs no synthetic open/close boundary flow -- e.g. a fully
    # redeemed/closed investment, where the realized gain is already fully
    # captured by its real cash flows and there's nothing left to value at
    # a boundary date. A guard here that bailed out to 0.0 whenever both
    # were 0 used to fire for exactly that case too, discarding a real,
    # nonzero return (found via a real closed position: an "IRR 26%,
    # Dietz 0%" mismatch that shouldn't be possible for the same cash
    # flows). The actual degenerate case -- no meaningful weighted capital
    # at all -- is already correctly caught below by average_capital's own
    # np.isclose() check, which this guard was redundant with (and wrong
    # about) rather than needed alongside.

    # Compute the Dietz return.
    # We use:
    # End as positive, because it is a cash outflow representing the end of the period.
    # Start as positive, because it's an inflow with a minus sign. It represents the
    #   start of the period.
    pnl = end_value + start_value - np.sum(cash_flows)
    average_capital = -start_value + weight_sum
    logging.debug("Start date: %s", start_date)
    logging.debug("End date: %s", end_date)

    logging.debug(
        "PnL: %s + %s - %s = %s", end_value, start_value, np.sum(cash_flows), pnl
    )
    logging.debug(
        "Average capital: %s + %s = %s", -start_value, weight_sum, average_capital
    )

    if np.isclose(average_capital, 0.0):
        logging.debug("Average capital is zero; Dietz is undefined.")
        return None

    dietz = float(pnl / average_capital)

    logging.debug("Dietz return: %s", dietz)

    return dietz


def compute_irr(
    dated_flows: List[CashFlow],
    pricer: Pricer,
    target_currency: Currency,
    end_date: Date,
) -> Optional[float]:
    """Compute the irregularly spaced IRR.

    Returns None (not 0.0) whenever a rate genuinely can't be solved for --
    0.0 is reserved for a real, computed zero return. See REFACTOR_ROADMAP.md's
    "0 must mean zero, never undefined" design principle (2026-08-02) for why
    this distinction matters to a viewer: explore_returns.py's format_value()
    renders None as "-", not as a misleadingly precise-looking "0.00%".
    """

    # Array of cash flows, converted to target currency.
    usd_flows = []
    for flow in dated_flows:
        usd_amount = pricer.convert_amount(flow.amount, target_currency, date=flow.date)
        usd_flows.append(float(usd_amount.number))  # type: ignore[]
    cash_flows = np.array(usd_flows)

    if len(cash_flows) < 2:
        return None
    if not (np.any(cash_flows > 0) and np.any(cash_flows < 0)):
        return None
    # All flows on one date: no time dimension to solve a rate over -- see
    # the matching guard/comment in compute_dietz() above for why this is a
    # real, not just hypothetical, case.
    if len({flow.date for flow in dated_flows}) < 2:
        return None

    # Array of time in years.
    years = [(flow.date - end_date).days / 365 for flow in dated_flows]
    years = np.array(years)

    # Start with something reasonably normal.
    estimated_irr = 0.2 * np.sign(np.sum(cash_flows))

    # Solve for the root of the NPV equation.
    irr, info, ier, _ = fsolve(
        net_present_value, x0=estimated_irr, args=(cash_flows, years), full_output=True
    )
    irr_value = irr.item()
    if ier != 1 or not np.isfinite(irr_value):
        logging.debug("IRR solver did not converge cleanly; returning None. info=%s", info)
        return None
    return float(np.maximum(irr_value, -1))


class Returns(typing.NamedTuple):
    """
    A named tuple to represent the returns of a group of cash flows.

    groupname: The name of the group of cash flows.
    first_date: The first date of the cash flows.
    last_date: The last date of the cash flows.
    years: The number of years between the first and last date.
    total: The total return.
    exdiv: The total return excluding dividends.
    div: The total return from dividends.
    flows: The list of cash flows.
    """

    groupname: str
    first_date: Date
    last_date: Date
    years: float
    total: Optional[float]
    exdiv: Optional[float]
    div: Optional[float]
    flows: List[CashFlow]


def _safe_dividend_return(total: Optional[float], exdiv: Optional[float]) -> Optional[float]:
    """Return the dividend component, or None when either input is itself
    undefined (propagating None rather than silently treating it as 0) or
    when the subtraction wouldn't be finite."""
    if total is None or exdiv is None:
        return None
    if not np.isfinite(total) or not np.isfinite(exdiv):
        return None
    return total - exdiv


def _sum_inventory_amounts(balance: Inventory) -> Optional[Amount]:
    """Collapse a reduced inventory into a single amount when currencies agree."""
    totals = collections.defaultdict(lambda: ZERO)
    for pos in balance:
        totals[pos.units.currency] += pos.units.number

    if not totals:
        return None
    if len(totals) != 1:
        return None

    currency, number = next(iter(totals.items()))
    return Amount(number, currency)


def _value_balance(
    balance: Inventory,
    pricer: Pricer,
    date: Date,
    target_currency: Optional[Currency],
) -> Optional[Amount]:
    """Value a balance, with a fallback path for partially valued inventories."""
    valued_balance = balance.reduce(pricer.get_value, date)
    amount = _sum_inventory_amounts(valued_balance)
    # Accept this cheap single-reduction path only when it actually landed in
    # the requested currency. beancount's own convert.get_value() falls back
    # to a position's *raw, unconverted units* (its own commodity, not a
    # currency) whenever no price observation exists yet for it at `date`
    # (documented: "if we could not convert... just returns units,
    # unmodified... compare the returned currency... to check for success")
    # -- and _sum_inventory_amounts only checks "is this reducible to one
    # currency," not "is that currency real money." A balance that reduces
    # cleanly to one COMMODITY purely because get_value gave up uniformly
    # (e.g. valuing the very first day a position is held, before any price
    # feed has updated yet) would otherwise be silently accepted as if it
    # were a real valued amount -- a real bug, found via a spurious ~15x
    # jump in compute_indexed_returns()'s output; see refactor_history.md.
    if amount is not None and (not target_currency or amount.currency == target_currency):
        return amount

    if not target_currency:
        logging.warning("Could not reduce balance to one value on %s: %s", date, valued_balance)
        return None

    total = ZERO
    skipped = []
    for pos in balance:
        amount = pricer.convert_amount(
            pricer.get_value(pos, date), target_currency, date=date
        )
        if amount.currency == target_currency:
            total += amount.number
            continue

        cost_amount = pricer.convert_amount(
            convert.get_cost(pos), target_currency, date=date
        )
        if cost_amount.currency == target_currency:
            total += cost_amount.number
            continue

        skipped.append(str(pos))

    if skipped:
        logging.warning(
            "Could not fully value balance on %s in %s; skipped positions: %s",
            date,
            target_currency,
            skipped,
        )
        if total == ZERO:
            return None

    return Amount(total, target_currency)


def compute_returns(
    flows: List[CashFlow],
    pricer: Pricer,
    target_currency: Currency,
    end_date: Date,
    *,
    dietz: bool = False,
) -> Returns:
    """Compute the returns from a list of cash flows."""
    if not flows:
        # No flows at all is exactly as undefined as any other degenerate
        # case above -- None, not a claimed 0.0 return.
        return Returns("?", Date.today(), Date.today(), 0, None, None, None, [])

    flows = sorted(flows, key=lambda cf: cf.date)

    if dietz:
        irr = compute_dietz(flows, pricer, target_currency, end_date)
        flows_exdiv = [flow for flow in flows if not flow.is_dividend]
        irr_exdiv = compute_dietz(flows_exdiv, pricer, target_currency, end_date)
    else:
        irr = compute_irr(flows, pricer, target_currency, end_date)
        flows_exdiv = [flow for flow in flows if not flow.is_dividend]
        irr_exdiv = compute_irr(flows_exdiv, pricer, target_currency, end_date)

    first_date = flows[0].date
    last_date = flows[-1].date
    years = (last_date - first_date).days / 365
    return Returns(
        "?", first_date, last_date, years, irr, irr_exdiv,
        _safe_dividend_return(irr, irr_exdiv), flows
    )


def truncate_cash_flows( # noqa: C901
    pricer: Pricer,
    account_data: AccountData,
    date_start: Optional[Date],
    date_end: Optional[Date],
) -> List[CashFlow]:
    """Truncate the cash flows for the given account data."""

    start_flows = []
    end_flows = []

    if date_start is not None:
        # Truncate before the start date.
        balance = compute_balance_at(account_data.transactions, date_start)
        if not balance.is_empty():
            valued_amount = _value_balance(
                balance,
                pricer,
                date_start,
                account_data.cost_currency or account_data.currency,
            )
            if valued_amount:
                start_flows.append(
                CashFlow(
                    account_data.id,
                    date_start,
                    Amount(-valued_amount.number, valued_amount.currency),
                    False,  # noqa: FBT003
                    "open",
                    account_data.account,
                    None
                )
            )

    if date_end is not None:
        # Truncate after the end date.
        # Note: Avoid redundant balance iteration by computing it once and
        # caching it on every single transaction.
        balance = compute_balance_at(account_data.transactions, date_end)
        if not balance.is_empty():
            valued_amount = _value_balance(
                balance,
                pricer,
                date_end - ONE_DAY,
                account_data.cost_currency or account_data.currency,
            )
            if valued_amount:
                end_flows.append(
                    CashFlow(
                        account_data.id,
                        date_end,
                        valued_amount,
                        False,  # noqa: FBT003
                        "close",
                        account_data.account,
                        None
                    )
                )

    # Compute truncated flows.
    truncated_flows = []
    for flow in account_data.cash_flows:
        if date_start and flow.date < date_start:
            continue
        if date_end and flow.date >= date_end:
            break
        truncated_flows.append(flow)

    cash_flows = start_flows + truncated_flows + end_flows

    cash_flows_dates = [cf.date for cf in cash_flows]

    if cash_flows_dates != sorted(cash_flows_dates):
        msg = "Cash flows are not sorted by date."
        raise ValueError(msg)

    return cash_flows


def truncate_and_merge_cash_flows(
    pricer: Pricer,
    account_data_list: List[AccountData],
    date_start: Optional[Date],
    date_end: Optional[Date],
) -> List[CashFlow]:
    """Truncate and merge the cash flows for given list of account data."""
    cash_flows = []
    for ad in account_data_list:
        cash_flows.extend(truncate_cash_flows(pricer, ad, date_start, date_end))
    cash_flows.sort(key=lambda item: item[0])
    return cash_flows


def compute_portfolio_values(
    price_map: prices.PriceMap, target_currency: Currency, transactions: data.Entries
) -> Tuple[List[Date], List[float]]:
    """Compute a serie of portfolio values over time."""

    # Infer the list of required prices.
    currency_pairs = set()
    for entry in transactions:
        for posting in entry.postings:
            if posting.meta["category"] is Cat.ASSET and posting.cost:
                currency_pairs.add((posting.units.currency, posting.cost.currency))

    first = lambda x: x[0]  # noqa: E731
    price_dates = sorted(
        itertools.chain(
            (
                (date, None)
                for pair in currency_pairs
                for date, _ in prices.get_all_prices(price_map, pair)
            ),
            ((entry.date, entry) for entry in transactions),
        ),
        key=first,
    )

    # Iterate computing the balance.
    value_dates = []
    value_values = []
    balance = Inventory()
    pricer = Pricer(price_map)
    for date, group in itertools.groupby(price_dates, key=first):
        # Update balances.
        for _, entry in group:
            if entry is None:
                continue
            for posting in entry.postings:
                if posting.meta["category"] is Cat.ASSET:
                    balance.add_position(posting)

        # Convert to market value.
        amount = _value_balance(balance, pricer, date, target_currency)
        value = amount.number if amount else ZERO

        # Add one data point.
        value_dates.append(date)
        value_values.append(value)

    return value_dates, value_values


def compute_current_value(
    flows: List[CashFlow], pricer: Pricer, target_currency: Currency,
) -> float:
    """Current market value of a group's still-open holdings, in
    target_currency -- the sum of its truncate_cash_flows()-synthesized
    "close" boundary flow(s) (there can be more than one for a multi-member
    group), converted the same way compute_dietz()/compute_irr() convert
    every flow. 0.0 for a fully closed/realized group (no "close" flow at
    all -- there's nothing currently held).
    """
    total = 0.0
    for flow in flows:
        if flow.source != "close":
            continue
        total += float(pricer.convert_amount(flow.amount, target_currency, date=flow.date).number)
    return total


def compute_indexed_returns(
    price_map: prices.PriceMap,
    target_currency: Currency,
    transactions: data.Entries,
    end_date: Optional[Date] = None,
) -> Tuple[List[Date], List[float]]:
    """Chain-linked (time-weighted) return index, rebased to 100 at the
    first data point.

    Unlike compute_portfolio_values() -- absolute market value, directly
    affected by how much and when money was added or withdrawn -- this
    measures pure investment performance: at each checkpoint date, the
    balance is valued *before* that date's transactions are applied
    (capturing only the price/value change since the previous checkpoint,
    excluding new money) and then *after* (establishing the new baseline for
    the next period); new contributions/withdrawals neither raise nor lower
    the index by themselves, only value changes do. This is the standard
    Time-Weighted Return (TWR) construction -- the same idea as a mutual
    fund's NAV-per-quota.

    end_date, if given, is always included as a final checkpoint even
    without a fresh transaction/price observation exactly then, so the
    curve reaches "today" for a still-open position -- mirrors
    truncate_cash_flows()'s synthetic close-flow date (see explorer_
    registry.col_last_date's "---" convention: this is what that "today" is
    actually valued as, for a still-open row).

    If the position is fully closed by its last transaction (zero balance,
    nothing left to revalue), checkpoints stop right there instead of
    trailing a flat line through every later price observation up to
    end_date -- a closed position's return is locked in at the close date;
    continuing to plot it flat for months afterward added a lot of chart
    noise with no new information.
    """
    currency_pairs = set()
    for entry in transactions:
        for posting in entry.postings:
            if posting.meta["category"] is Cat.ASSET and posting.cost:
                currency_pairs.add((posting.units.currency, posting.cost.currency))

    checkpoint_dates = {entry.date for entry in transactions}
    last_txn_date = max(checkpoint_dates) if checkpoint_dates else None

    ends_closed_balance = Inventory()
    for entry in transactions:
        for posting in entry.postings:
            if posting.meta["category"] is Cat.ASSET:
                ends_closed_balance.add_position(posting)
    ends_closed = ends_closed_balance.is_empty()

    for pair in currency_pairs:
        for price_date, _ in prices.get_all_prices(price_map, pair):
            if ends_closed and last_txn_date is not None and price_date > last_txn_date:
                continue
            checkpoint_dates.add(price_date)
    if end_date is not None and not ends_closed:
        checkpoint_dates.add(end_date)

    txns_by_date: Dict[Date, List[data.Transaction]] = collections.defaultdict(list)
    for entry in transactions:
        txns_by_date[entry.date].append(entry)

    balance = Inventory()
    pricer = Pricer(price_map)
    index = 100.0
    baseline: Optional[float] = None  # value right after the previous checkpoint's flows

    index_dates: List[Date] = []
    index_values: List[float] = []

    for checkpoint_date in sorted(checkpoint_dates):
        # Value BEFORE applying today's flows -- the pure price-return leg.
        if baseline:
            value_before = _value_balance(balance, pricer, checkpoint_date, target_currency)
            if value_before is not None:
                index *= float(value_before.number) / baseline

        # Apply today's transactions, if any.
        for entry in txns_by_date.get(checkpoint_date, []):
            for posting in entry.postings:
                if posting.meta["category"] is Cat.ASSET:
                    balance.add_position(posting)

        value_after = _value_balance(balance, pricer, checkpoint_date, target_currency)
        if value_after is not None:
            baseline = float(value_after.number) or None

        index_dates.append(checkpoint_date)
        index_values.append(index)

    return index_dates, index_values
