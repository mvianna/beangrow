"""Library code to extract time-series data for each investment.

This code produces a data object for each investment from a Beancount ledger,
containing the list of transactions for its asset account, a list of cash flows
to compute the returns, and a bit more. Investments are defined as "one
commodity in one account" and can be further combined as reports in code outside
this library.
"""

__copyright__ = "Copyright (C) 2020  Martin Blais"
__license__ = "GNU GPLv2"

from os import path
from pprint import pprint
from typing import Dict, List, Optional, Set, Tuple
from functools import partial
import collections
import copy
import datetime
import enum
import hashlib
import logging
import os
import re
import sys
import typing

import pandas

from beancount.core import account as accountlib
from beancount.core import display_context
from beancount.core import convert
from beancount.core import data
from beancount.core import getters
from beancount.core.amount import Amount
from beancount.core.inventory import Inventory
from beancount.core.number import ZERO
from beancount.core.position import Cost
from beancount.parser import printer

from beangrow.classifiers import get_underlying
from beangrow.config_pb2 import Config
from beangrow.config_pb2 import Investment
from beangrow.config_pb2 import InvestmentConfig
from beangrow.config_new import (
    DEFAULT_ACCOUNT_EXPENSES_PATTERNS,
    DEFAULT_ACCOUNT_INCOME_PATTERNS,
    ReportingConfig,
    combine_named_patterns,
)

# from icecream import ic

# Basic type aliases.
Account = str
Currency = str
Date = datetime.date
DEFAULT_INCOME_REGEXP = combine_named_patterns(DEFAULT_ACCOUNT_INCOME_PATTERNS)
DEFAULT_EXPENSES_REGEXP = combine_named_patterns(DEFAULT_ACCOUNT_EXPENSES_PATTERNS)


class Cat(enum.Enum):
    """Posting categorization.

    This is used to produce unique templates to categorize each transaction. A
    template is a set of the categories below, which each of a transaction's
    postings are classified with.
    """

    # The account holding the commodity.
    ASSET = 1

    # Cash accounts, employer matches, contributions, i.e., anything external to
    # the investment.
    CASH = 2

    # Dividend income account.
    DIVIDEND = 3

    # Commissions, fees and other expenses.
    EXPENSES = 4

    # Non-dividend income, P/L, gains, or other.
    INCOME = 5

    # Other assets than the primary asset for this investment.
    OTHERASSET = 7

    # Any other account.
    OTHER = 6


# Al list of dated cash flows. This is the unit that this program operates in,
# the sanitized time-series that allows us to compute returns.
CashFlow = typing.NamedTuple("CashFlow", [
    ("id", str),            # Investment id
    ("date", Date),
    ("amount", Amount),     # The amount of the cashflow.
    ("is_dividend", bool),  # True if the flow is a dividend.
    ("source", str),        # Source of this cash flow.
    ("account", Optional[Account]),   # Asset account for which this was generated.
    ("transaction", Optional[data.Transaction])  # Source transaction of this cash flow.
])


# All flow information associated with an account.
AccountData = typing.NamedTuple("AccountData", [
    ('id', str),
    ('account', Account),
    ('currency', Currency),
    ('cost_currency', Currency),
    ('commodity', data.Commodity),
    ('open', data.Open),
    ('close', data.Close),
    ("cash_flows", List[CashFlow]),
    ('transactions', List[data.Transaction]),
    ('balance', Inventory),
    ('catmap', Dict[Account, Cat]),
])


def _compile_patterns(pattern_map: Dict[str, str]) -> List[re.Pattern]:
    return [re.compile(pattern) for pattern in pattern_map.values()]


def _matches_any_pattern(account: Account, patterns: List[re.Pattern]) -> bool:
    return any(pattern.search(account) for pattern in patterns)


def _extract_ticker_letters(
    ticker: str,
    underlying_patterns: Dict[str, str],
) -> str:
    for pattern in underlying_patterns.values():
        match = re.search(pattern, ticker)
        if not match:
            continue
        return match.group(1) if match.lastindex else match.group(0)
    return ticker


def _copy_posting(posting: data.Posting) -> data.Posting:
    meta = dict(posting.meta or {})
    return posting._replace(meta=meta)


def _posting_weight_for_leg(
    posting: data.Posting,
    leg: str,
) -> Amount:
    primary_kind = (posting.meta or {}).get("exercise_primary_kind")
    if primary_kind == "option":
        if posting.price is None:
            msg = "Option posting is missing a price annotation."
            raise ValueError(msg)
        return Amount(posting.units.number * posting.price.number, posting.price.currency)
    if primary_kind == "underlying":
        if posting.cost is None:
            msg = "Underlying posting is missing a cost annotation."
            raise ValueError(msg)
        return Amount(posting.units.number * posting.cost.number, posting.cost.currency)
    weight = convert.get_weight(posting)
    if not isinstance(weight, Amount):
        msg = f"{leg} leg contains a posting without a concrete amount: {posting!r}"
        raise ValueError(msg)
    return weight


def _sum_leg_weights(
    postings: List[data.Posting],
    currency: Currency,
    leg: str,
) -> Amount:
    total = ZERO
    for posting in postings:
        weight = _posting_weight_for_leg(posting, leg)
        if weight.currency != currency:
            msg = (
                f"{leg} leg posting has currency {weight.currency}, expected {currency}: "
                f"{posting!r}"
            )
            raise ValueError(msg)
        total += weight.number
    return Amount(total, currency)


def _make_exercise_event_id(entry: data.Transaction) -> str:
    payload = [
        entry.date.isoformat(),
        entry.flag,
        entry.payee or "",
        entry.narration,
    ]
    for posting in entry.postings:
        payload.extend(
            [
                posting.account,
                str(posting.units),
                str(posting.cost),
                str(posting.price),
            ]
        )
    digest = hashlib.sha1("|".join(payload).encode("utf-8")).hexdigest()[:12]
    return f"exercise-{digest}"


def _create_synthetic_cash_posting(
    original_cash_posting: data.Posting,
    amount: Amount,
    leg: str,
) -> data.Posting:
    posting = _copy_posting(original_cash_posting)
    posting.meta["exercise_leg"] = leg
    posting.meta["synthetic_cash_split"] = True
    return posting._replace(units=amount, cost=None, price=None)


def _log_unsplittable_exercise(entry: data.Transaction, reason: str) -> None:
    logging.warning(
        "Leaving candidate exercise transaction unchanged on %s (%s): %s",
        entry.date,
        entry.narration,
        reason,
    )


def _build_exercise_transaction(
    entry: data.Transaction,
    postings: List[data.Posting],
    leg: str,
    pair_id: str,
    dismember_id: str,
) -> data.Transaction:
    meta = dict(entry.meta or {})
    meta["sister"] = pair_id
    meta["dismember"] = dismember_id
    meta["exercise_leg"] = leg
    narration = f"{entry.narration} - auto dismembered from exercise: {leg}"
    return entry._replace(meta=meta, narration=narration, postings=postings)


def _split_exercise_transaction(
    entry: data.Transaction,
    reporting_config: ReportingConfig,
) -> Optional[List[data.Transaction]]:
    if reporting_config.inference.exercise.split_mode == "proportional":
        _log_unsplittable_exercise(entry, "split_mode='proportional' is not implemented yet")
        return None

    cash_patterns = _compile_patterns(reporting_config.matching.account_patterns.cash)
    expense_patterns = _compile_patterns(reporting_config.matching.account_patterns.expenses)
    general_income_patterns = _compile_patterns(reporting_config.matching.account_patterns.income)
    option_income_patterns = _compile_patterns(
        reporting_config.matching.account_patterns.income_option
    )
    underlying_income_patterns = _compile_patterns(
        reporting_config.matching.account_patterns.income_underlying
    )
    underlying_patterns = reporting_config.matching.ticker_patterns.underlying
    cash_postings: List[data.Posting] = []
    expense_postings: List[data.Posting] = []
    option_income_postings: List[data.Posting] = []
    underlying_income_postings: List[data.Posting] = []
    unmatched_income_postings: List[data.Posting] = []
    candidate_asset_postings: List[data.Posting] = []
    assigned_ids: Set[int] = set()

    for posting in entry.postings:
        if _matches_any_pattern(posting.account, cash_patterns):
            cash_postings.append(posting)
            assigned_ids.add(id(posting))
            continue
        if _matches_any_pattern(posting.account, expense_patterns):
            expense_postings.append(posting)
            assigned_ids.add(id(posting))
            continue

        matches_option_income = _matches_any_pattern(posting.account, option_income_patterns)
        matches_underlying_income = _matches_any_pattern(
            posting.account, underlying_income_patterns
        )
        if matches_option_income and matches_underlying_income:
            _log_unsplittable_exercise(
                entry,
                f"Income posting matches both option and underlying patterns: {posting.account}",
            )
            return None
        if matches_option_income:
            option_income_postings.append(posting)
            assigned_ids.add(id(posting))
            continue
        if matches_underlying_income:
            underlying_income_postings.append(posting)
            assigned_ids.add(id(posting))
            continue
        if _matches_any_pattern(posting.account, general_income_patterns):
            unmatched_income_postings.append(posting)
            continue

        if posting.units is not None and (posting.cost is not None or posting.price is not None):
            candidate_asset_postings.append(posting)

    candidate_pairs: List[Tuple[data.Posting, data.Posting]] = []
    for option_posting in candidate_asset_postings:
        option_letters = _extract_ticker_letters(option_posting.units.currency, underlying_patterns)
        expected_underlying = get_underlying(option_posting.units.currency, underlying_patterns)
        if expected_underlying == option_letters:
            continue
        for posting in candidate_asset_postings:
            if posting is option_posting:
                continue
            if posting.cost is None:
                continue
            candidate_underlying = _extract_ticker_letters(
                posting.units.currency, underlying_patterns
            )
            if candidate_underlying == expected_underlying:
                candidate_pairs.append((option_posting, posting))

    if not candidate_pairs:
        return None
    if len(candidate_pairs) != 1:
        _log_unsplittable_exercise(
            entry,
            "found more than one option/underlying candidate pair",
        )
        return None

    option_posting, underlying_posting = candidate_pairs[0]
    if len(candidate_asset_postings) != 2:
        _log_unsplittable_exercise(
            entry,
            "candidate exercise contains additional asset postings with cost/price annotations",
        )
        return None
    if unmatched_income_postings:
        _log_unsplittable_exercise(
            entry,
            "candidate exercise contains income postings that do not match "
            "matching.account_patterns.income_option or income_underlying",
        )
        return None
    if len(cash_postings) != 1:
        _log_unsplittable_exercise(
            entry,
            f"candidate exercise requires exactly one settlement cash posting, found {len(cash_postings)}",
        )
        return None
    if option_posting.price is None:
        _log_unsplittable_exercise(entry, "option posting is missing a price annotation")
        return None
    if underlying_posting.cost is None:
        _log_unsplittable_exercise(entry, "underlying posting is missing a cost annotation")
        return None

    original_cash_posting = cash_postings[0]
    cash_currency = original_cash_posting.units.currency
    pair_id = _make_exercise_event_id(entry)
    dismember_id = pair_id

    option_primary_copy = _copy_posting(option_posting)
    option_primary_copy.meta["exercise_primary_kind"] = "option"
    underlying_primary_copy = _copy_posting(underlying_posting)
    underlying_primary_copy.meta["exercise_primary_kind"] = "underlying"
    option_leg_postings = [option_primary_copy]
    underlying_leg_postings = [underlying_primary_copy]
    assigned_ids.update({id(option_posting), id(underlying_posting), id(original_cash_posting)})

    if reporting_config.inference.exercise.split_mode == "option":
        option_leg_postings.extend(_copy_posting(posting) for posting in expense_postings)
    elif reporting_config.inference.exercise.split_mode == "underlying":
        underlying_leg_postings.extend(_copy_posting(posting) for posting in expense_postings)
    else:
        _log_unsplittable_exercise(
            entry,
            f"split_mode='{reporting_config.inference.exercise.split_mode}' is unsupported",
        )
        return None

    option_leg_postings.extend(_copy_posting(posting) for posting in option_income_postings)
    underlying_leg_postings.extend(_copy_posting(posting) for posting in underlying_income_postings)

    for posting in entry.postings:
        if id(posting) in assigned_ids:
            continue
        underlying_leg_postings.append(_copy_posting(posting))

    try:
        option_non_cash = _sum_leg_weights(
            option_leg_postings,
            cash_currency,
            "option",
        )
        underlying_non_cash = _sum_leg_weights(
            underlying_leg_postings,
            cash_currency,
            "underlying",
        )
    except ValueError as exc:
        _log_unsplittable_exercise(entry, str(exc))
        return None

    option_cash_amount = Amount(-option_non_cash.number, cash_currency)
    underlying_cash_amount = Amount(-underlying_non_cash.number, cash_currency)
    if option_cash_amount.number + underlying_cash_amount.number != original_cash_posting.units.number:
        _log_unsplittable_exercise(
            entry,
            "synthetic cash split does not reconcile to the original settlement cash posting",
        )
        return None

    option_leg_postings.append(
        _create_synthetic_cash_posting(original_cash_posting, option_cash_amount, "option")
    )
    underlying_leg_postings.append(
        _create_synthetic_cash_posting(
            original_cash_posting,
            underlying_cash_amount,
            "underlying",
        )
    )

    option_entry = _build_exercise_transaction(
        entry,
        option_leg_postings,
        "option",
        pair_id,
        dismember_id,
    )
    underlying_entry = _build_exercise_transaction(
        entry,
        underlying_leg_postings,
        "underlying",
        pair_id,
        dismember_id,
    )
    return [option_entry, underlying_entry]


def normalize_exercise_transactions(
    entries: data.Entries,
    reporting_config: Optional[ReportingConfig],
) -> data.Entries:
    if reporting_config is None or not reporting_config.inference.exercise.enabled:
        return entries

    normalized_entries: data.Entries = []
    for entry in entries:
        if not isinstance(entry, data.Transaction):
            normalized_entries.append(entry)
            continue
        split_entries = _split_exercise_transaction(entry, reporting_config)
        if split_entries is None:
            normalized_entries.append(entry)
        else:
            normalized_entries.extend(split_entries)
    return normalized_entries


def consolidate_cash_flows_to_cost_currency(
    cash_flows: List[CashFlow],
    cost_currency: Optional[Currency],
) -> List[CashFlow]:
    """Placeholder for future per-investment cash-flow currency normalization."""
    return cash_flows


def categorize_accounts(config: InvestmentConfig,
                        investment: Investment,
                        accounts: Set[Account]) -> Dict[Account, Cat]:
    """Categorize the type of accounts encountered for a particular investment's
    transactions. Our purpose is to make the types of postings generic, so they
    can be categorized and handled generically later on.
    """
    catmap = {}
    for account in accounts:
        if account == investment.asset_account:
            cat = Cat.ASSET
        elif account in investment.dividend_accounts:
            cat = Cat.DIVIDEND
        elif account in investment.cash_accounts:
            cat = Cat.CASH
        elif re.match(config.income_regexp or DEFAULT_INCOME_REGEXP, account):
            cat = Cat.INCOME
        elif re.match(config.expenses_regexp or DEFAULT_EXPENSES_REGEXP, account):
            cat = Cat.EXPENSES
        else:
            # Note: When applied, if the corresponding postings has a cost,
            # OTHERASSET will be assigned; otherwise OTHER will be assigned.
            cat = None
        catmap[account] = cat
    return catmap


def categorize_entry(catmap: Dict[Account, Cat],
                     investment: Investment,
                     entry: data.Directive) -> Tuple[Cat]:
    """Assigns metadata to each posting."""
    postings = []
    for posting in entry.postings:
        # An inferred investment is scoped to (asset account, currency), so a
        # shared asset account must only treat the matching currency as the
        # tracked asset for this particular investment.
        if posting.account == investment.asset_account:
            posting_currency = posting.units.currency if posting.units else None
            category = (
                Cat.ASSET
                if posting_currency == investment.currency
                else None
            )
        else:
            category = catmap[posting.account]
        if category is None:
            category = Cat.OTHER if posting.cost is None else Cat.OTHERASSET

        # Preserve acquisition value for price-only asset postings so truncated
        # balances can still be valued later even when no price directive exists.
        if (
            category is Cat.ASSET
            and posting.cost is None
            and posting.price is not None
            and posting.units.number > ZERO
        ):
            posting = posting._replace(
                cost=Cost(posting.price.number, posting.price.currency, entry.date, None)
            )

        meta = posting.meta.copy() if posting.meta else {}
        meta["category"] = category
        postings.append(posting._replace(meta=meta))
    return entry._replace(postings=postings)


def compute_transaction_signature(entry: data.Directive) -> Tuple[Cat]:
    """Compute a unique signature for each transaction."""
    categories = set(posting.meta["category"] for posting in entry.postings)
    sigtuple = tuple(sorted(categories, key=lambda item: item.value))
    return "_".join(s.name for s in sigtuple)


_signature_registry = {}
def register(categories, description):
    """Registers a handler for a particular template/signature transaction."""
    def decorator(func):
        key = "_".join(c.name for c in sorted(categories, key=lambda c: c.value))
        _signature_registry[key] = (func, description)
        return func
    return decorator


def get_description(signature):
    _, description = _signature_registry.get(signature, (None, None))
    return description


def produce_cash_flows_general(entry: data.Directive,
                               id: str) -> List[CashFlow]:
    """Produce cash flows using a generalized rule."""
    has_dividend = any(posting.meta["category"] == Cat.DIVIDEND
                       for posting in entry.postings)
    flows = []
    for posting in entry.postings:
        category = posting.meta["category"]
        if category == Cat.CASH:
            assert not posting.cost
            cf = CashFlow(id, entry.date, convert.get_weight(posting), has_dividend,
                          "cash", None, entry)
            posting.meta["flow"] = cf
            flows.append(cf)

        elif category == Cat.OTHERASSET:
            # If the account deposits other assets, count this as an outflow.
            cf = CashFlow(id, entry.date, convert.get_weight(posting), False,
                          "other", None, entry)
            posting.meta["flow"] = cf
            flows.append(cf)

        elif category == Cat.ASSET and has_dividend:
            # This handles a reinvested dividend. This transaction can
            # be split into two cash flows: one for the dividend itself, 
            # and one for the reinvestment            # 
            cf = CashFlow(id, entry.date, convert.get_weight(posting), has_dividend,
                          "dividend", None, entry)
            posting.meta["flow"] = cf
            flows.append(cf)
            cf = CashFlow(id, entry.date, -convert.get_weight(posting), False,
                          "reinvest", None, entry)
            posting.meta["flow"] = cf
            flows.append(cf)

    return flows


def produce_cash_flows_explicit(entry: data.Directive,
                                account: Account,
                                id: str) -> List[CashFlow]:
    """Produce cash flows using explicit handlers from signatures."""
    sig = entry.meta["signature"]
    try:
        handler, _ = _signature_registry[sig]
    except KeyError:
        epr = printer.EntryPrinter(stringify_invalid_types=True)
        print(epr(entry), file=sys.stderr)
        raise
    return handler(entry, account, id)


@register([Cat.ASSET],
          "Stock splits, and conversions at same cost basis")
def handle_no_flows(*args) -> List[CashFlow]:
    "Exchanges of the same asset produce no cash flows."
    return []


@register([Cat.ASSET, Cat.DIVIDEND],
          "Asset dividend reinvested")
@register([Cat.ASSET, Cat.DIVIDEND, Cat.EXPENSES],
          "Asset dividend reinvested")
def handle_dividend_reinvestments(entry: data.Directive, account: Account) -> List[CashFlow]:
    """Reinvested stock dividends remains internal, the money is just moved to more
    of the asset. Note that because of this, it would make it difficult to
    remove the dividend from the performance of this asset."""
    return _handle_reinvested_dividend(entry, account)


def _handle_reinvested_dividend(entry: data.Directive, account: Account,
                 id: str) -> List[CashFlow]:
    "Handle a reinvested dividend as if two separate transactions."
    flows = []
    for posting in entry.postings:
        if posting.meta["category"] == Cat.ASSET:
            # This handles a reinvested dividend. This transaction can
            # be split into two cash flows: one for the dividend itself, 
            # and one for the reinvestment
            cf = CashFlow(id, entry.date, convert.get_weight(posting), True,
                          "dividend", account, entry)
            posting.meta["flow"] = cf
            flows.append(cf)
            cf = CashFlow(id, entry.date, -convert.get_weight(posting), False,
                          "reinvest", account, entry)
            posting.meta["flow"] = cf
            flows.append(cf)
    return flows


@register([Cat.ASSET, Cat.EXPENSES],
          "Fee paid from liquidation")
def handle_fee_from_liquidation(*args) -> List[CashFlow]:
    """Fees paid purely from sales of assets. No in or out flows, the stock value is
    simply reduced."""
    return []


@register([Cat.ASSET, Cat.INCOME],
          "Cost basis adjustment")
@register([Cat.ASSET, Cat.INCOME, Cat.OTHER],
          "Cost basis adjustment")
@register([Cat.ASSET, Cat.INCOME, Cat.EXPENSES],
          "Fee from liquidation (with P/L)")
def handle_cost_basis_adjustments(*args) -> List[CashFlow]:
    """No cash is disbursed for these adjustments, just a change in basis. This
    affects tax only. There are no associated cash flows."""
    return []

@register([Cat.EXPENSES, Cat.OTHER],
          "Internal expense")
@register([Cat.OTHER],
          "Movement between internal accounts")
def handle_cost_basis_adjustments(*args) -> List[CashFlow]:
    """It's internal changes, no flows."""
    return []


@register([Cat.ASSET, Cat.CASH],
          "Regular purchase or sale")
@register([Cat.ASSET, Cat.CASH, Cat.OTHER],
          "Regular purchase or sale")
@register([Cat.ASSET, Cat.CASH, Cat.INCOME],
          "Regular purchase or sale, with P/L")
@register([Cat.ASSET, Cat.CASH, Cat.INCOME, Cat.OTHER],
          "Regular purchase or sale, with P/L")
@register([Cat.ASSET, Cat.CASH, Cat.EXPENSES, Cat.INCOME],
          "Regular purchase or sale, with expense and P/L")
@register([Cat.ASSET, Cat.CASH, Cat.EXPENSES, Cat.OTHER],
          "Regular purchase or sale")
@register([Cat.ASSET, Cat.CASH, Cat.EXPENSES, Cat.INCOME, Cat.OTHER],
          "Regular purchase or sale")
@register([Cat.ASSET, Cat.CASH, Cat.EXPENSES], "Regular purchase or sale, with expense")
def handle_buy_sell(entry: data.Directive, account: Account, id: str) -> List[CashFlow]:
    "In a regular purchase or sale, use the cash component for sales and purchases."
    return _handle_cash(entry, account, False, id)


@register([Cat.CASH, Cat.DIVIDEND],
          "Cash dividend")
@register([Cat.CASH, Cat.DIVIDEND, Cat.INCOME],
          "Cash dividend")
@register([Cat.CASH, Cat.EXPENSES, Cat.DIVIDEND],
          "Cash dividend, with expenses")
def handle_dividends(entry: data.Directive, account: Account, id: str) -> List[CashFlow]:
    "Dividends received in cash."
    return _handle_cash(entry, account, True, id)


@register([Cat.CASH, Cat.EXPENSES],
          "Cash for expense")
@register([Cat.CASH, Cat.OTHER],
          "Cash for other internal account")
@register([Cat.CASH, Cat.EXPENSES, Cat.OTHER],
          "Cash for expense or something else")
@register([Cat.CASH, Cat.EXPENSES, Cat.INCOME],
          "Recoveries from P2P lending")
def handle_cash_simple(entry: data.Directive, account: Account, id: str) -> List[CashFlow]:
    "Cash for income."
    return _handle_cash(entry, account, False, id)


def _handle_cash(entry: data.Directive, account: Account,
                 is_dividend: bool, id: str) -> List[CashFlow]:
    "In a regular purchase or sale, use the cash component for sales and purchases."
    flows = []
    for posting in entry.postings:
        if posting.meta["category"] == Cat.CASH:
            assert not posting.cost
            cf = CashFlow(id, entry.date, posting.units, is_dividend, "cash", account, entry)
            posting.meta["flow"] = cf
            flows.append(cf)
    return flows


@register([Cat.ASSET, Cat.OTHERASSET],
          "Exchange of assets")
def handle_stock_exchange(entry: data.Directive, account: Account, id: str) -> List[CashFlow]:
    """This is for a stock exchange, similar to the issuance of GOOG from GOOGL."""
    flows = []
    for posting in entry.postings:
        if posting.meta["category"] == Cat.OTHERASSET:
            cf = CashFlow(id, entry.date, convert.get_weight(posting), False,
                          "other", account, entry)
            posting.meta["flow"] = cf
            flows.append(cf)
    return flows

def match_accounts_for_investment(inv: Investment) -> Set[Account]:
    match_accounts: Set[Account] = set()
    match_accounts.add(inv.asset_account)
    match_accounts.update(inv.dividend_accounts)
    match_accounts.update(inv.cash_accounts)
    # TODO links; metafield key-value pairs
    return match_accounts

def extract_transactions_for_account(entries: data.Entries,
                                     investment: Investment) -> List[data.Transaction]:
    """Get transactions for an investment, identified by asset_account + currency.

    Includes:
    - Transactions with a posting matching asset_account and currency.
    - Transactions tagged with investment_id matching investment.id.
    - Any transaction sharing a link with the above.
    """
    def is_direct_match(entry: data.Transaction) -> bool:

        has_asset_posting = False
        if investment.asset_account and investment.currency:
            has_asset_posting = any(
                posting.account == investment.asset_account
                and posting.units.currency == investment.currency
                for posting in entry.postings
            )
        elif investment.asset_account:
            has_asset_posting = any(
                posting.account == investment.asset_account
                for posting in entry.postings
            )
        elif investment.currency:
            has_asset_posting = any(
                posting.units.currency == investment.currency
                for posting in entry.postings
            )

        has_investment_id = \
            entry.meta.get("investment_id") == investment.id
        
        return has_asset_posting or has_investment_id

    all_txns = list(data.filter_txns(entries))
    initial = [entry for entry in all_txns if is_direct_match(entry)]

    links_in_initial = set()
    for entry in initial:
        links_in_initial.update(entry.links)

    if links_in_initial:
        initial_ids = {id(e) for e in initial}
        linked = [
            entry for entry in all_txns
            if id(entry) not in initial_ids and bool(entry.links & links_in_initial)
        ]
    else:
        linked = []

    return initial + linked


def process_account_entries(entries: data.Entries,
                            config: InvestmentConfig,
                            investment: Investment,
                            check_explicit_flows: bool) -> AccountData:
    """Process a single account."""
    investment_id = investment.id
    account = investment.asset_account
    logging.debug("Processing investment account: %s", investment_id)

    # Extract the relevant transactions.
    # ic(entries)
    transactions = extract_transactions_for_account(entries, investment)
    if not transactions:
        logging.warning("No transactions for investment %s; skipping.", investment_id)
        return None

    # Categorize the set of accounts encountered in the filtered transactions.
    seen_accounts = {posting.account
                     for entry in transactions
                     for posting in entry.postings}
    catmap = categorize_accounts(config, investment, seen_accounts)

    # Process each of the transactions, adding derived values as metadata.
    cash_flows = []
    balance = Inventory()
    decorated_transactions = []
    for entry in transactions:

        # Compute the signature of the transaction.
        entry = categorize_entry(catmap, investment, entry)
        signature = compute_transaction_signature(entry)
        entry.meta["signature"] = signature

        # TODO(blais): Cache balance in every transaction to speed up
        # computation? Do this later.
        if False:
            # Update the total position in the asset we're interested in.
            for posting in entry.postings:
                if posting.meta["category"] is Cat.ASSET:
                    balance.add_position(posting)

        # Compute the cash flows associated with the transaction.
        flows_general = produce_cash_flows_general(entry, investment_id)
        if check_explicit_flows:
            # Attempt the explicit method.
            flows_explicit = produce_cash_flows_explicit(entry, account, investment_id)
            if flows_explicit != flows_general:
                print("Differences found between general and explicit methods:")
                print("Explicit handlers:")
                for flow in flows_explicit:
                    print("  ", flow)
                print("General handler:")
                for flow in flows_general:
                    print("  ", flow)
                raise ValueError("Differences found between general and explicit methods:")

        cash_flows.extend(flows_general)
        decorated_transactions.append(entry)

    cost_currencies = {cf.amount.currency for cf in cash_flows if cf.amount.currency}
    cost_currency = next(iter(cost_currencies)) if len(cost_currencies) == 1 else None
    cash_flows = consolidate_cash_flows_to_cost_currency(cash_flows, cost_currency)

    currency = investment.currency
    commodity_map = getters.get_commodity_directives(entries)
    comm = commodity_map.get(currency, None) if currency else None

    open_close_map = getters.get_account_open_close(entries)
    opn, cls = open_close_map[account]

    # Compute the final balance.
    balance = compute_balance_at(decorated_transactions)

    return AccountData(investment.id, investment.asset_account, currency, cost_currency, comm, opn, cls,
                       cash_flows, decorated_transactions, balance, catmap)


def prune_entries(entries: data.Entries, config: Config) -> data.Entries:
    """Prune the list of entries to exclude all transactions that don't have 
    commodity names in at least one of its postings. This speeds up the
    recovery process by removing the majority of non-trading transactions."""

    commodities = set(aconfig.currency for aconfig in config.investments.investment)
    accounts = set()
    for aconfig in config.investments.investment:
        accounts.add(aconfig.asset_account)
        accounts.update(aconfig.dividend_accounts)
        accounts.update(aconfig.cash_accounts)
        # ic(aconfig, aconfig.asset_account, aconfig.dividend_accounts, aconfig.cash_accounts, accounts)
    return [entry
            for entry in entries
            if ((isinstance(entry, data.Commodity) and
                 entry.currency in commodities) or
                (isinstance(entry, data.Open) and
                 entry.account in accounts) or
                (isinstance(entry, data.Transaction) and
                 any(posting.account in accounts
                     for posting in entry.postings)))]


def compute_balance_at(transactions: data.Entries,
                       date: Optional[Date] = None) -> Inventory:
    """Compute the balance before a specific date."""
    balance = Inventory()
    for entry in transactions:
        if date is not None and entry.date >= date:
            break
        for posting in entry.postings:
            if posting.meta["category"] is Cat.ASSET:
                balance.add_position(posting)
    return balance


def write_account_file(dcontext: display_context.DisplayContext,
                       account_data: AccountData,
                       filename: str):
    """Write out a file with details, for inspection and debugging."""

    logging.info("Writing details file: %s", filename)
    epr = printer.EntryPrinter(dcontext=dcontext, stringify_invalid_types=True)
    os.makedirs(path.dirname(filename), exist_ok=True)
    with open(filename, "w") as outfile:
        fprint = partial(print, file=outfile)
        fprint(";; -*- mode: beancount; coding: utf-8; fill-column: 400 -*-")

        # Print front summary section.
        fprint("* Summary\n")
        fprint("Account: {}".format(account_data.account))

        # Print the final balance of the account.
        units_balance = account_data.balance.reduce(convert.get_units)
        fprint("Balance: {}".format(units_balance))

        # Print out those details.
        fprint("** Category map\n")
        fprint()
        pprint(account_data.catmap, stream=outfile)
        fprint("\n\n")

        fprint("** Transactions\n")
        for entry in account_data.transactions:
            fprint(epr(entry))
        fprint("\n\n")

        # Flatten cash flows to a table.
        fprint("** Cash flows\n")
        df = cash_flows_to_table(account_data.cash_flows)
        fprint(df.to_string())
        fprint("\n\n")


def cash_flows_to_table(cash_flows: List[CashFlow]) -> pandas.DataFrame:
    """Flatten a list of cash flows to an HTML table string."""
    header = ["date", "amount", "currency", "is_dividend", "source", "investment", "transaction"]
    rows = []
    for flow in cash_flows:
        transaction_str = (
            f"{flow.transaction.payee or ''} {flow.transaction.narration or ''}".strip()
            if flow.transaction
            else ""
        )
        rows.append((flow.date,
                     float(flow.amount.number),
                     flow.amount.currency,
                     flow.is_dividend,
                     flow.source,
                     flow.account,
                     transaction_str))
    return pandas.DataFrame(columns=header, data=rows)


def write_transactions_by_type(output_signatures: str,
                               account_data: AccountData,
                               dcontext: display_context.DisplayContext):
    """Write files of transactions by signature, for debugging."""

    # Build signature map.
    signature_map = collections.defaultdict(list)
    for accdata in account_data:
        for entry in accdata.transactions:
            signature_map[entry.meta['signature']].append(entry)

    # Render them to files, for debugging.
    os.makedirs(output_signatures, exist_ok=True)
    for sig, sigentries in signature_map.items():
        sigentries = data.sorted(sigentries)

        filename = "{}.org".format(sig)
        with open(path.join(output_signatures, filename), "w") as catfile:
            fprint = partial(print, file=catfile)
            fprint(";; -*- mode: beancount; coding: utf-8; fill-column: 400 -*-")

            description = get_description(sig) or "?"
            fprint("description: {}".format(description))
            fprint("number_entries: {}".format(len(sigentries)))
            fprint()

            epr = printer.EntryPrinter(dcontext=dcontext,
                                       stringify_invalid_types=True)
            for entry in sigentries:
                fprint(epr(entry))
                fprint()


def extract(entries: data.Entries,
            dcontext: display_context.DisplayContext,
            config: Config,
            end_date: Date,
            check_explicit_flows: bool,
            output_dir: str,
            reporting_config: Optional[ReportingConfig] = None) -> Dict[str, AccountData]:
    """Extract data from the list of entries."""
    # Note: It might be useful to have an option for "the end of its history"
    # for Ledger that aren't updated up to today.

    # Remove all data after end date, if specified.
    if end_date < entries[-1].date:
        entries = [entry
                   for entry in entries
                   if entry.date < end_date]

    entries = normalize_exercise_transactions(entries, reporting_config)

    # Prune the list of entries for performance.
    # pruned_entries = prune_entries(entries, config)
    # ic(pruned_entries)
    pruned_entries = entries

    # Process all the accounts.
    account_data = [process_account_entries(pruned_entries, config.investments, aconfig,
                                            check_explicit_flows)
                    for aconfig in config.investments.investment]
    # ic(account_data, config.investments.investment)
    account_data = list(filter(None, account_data))
    account_data_map = {ad.id: ad for ad in account_data}

    if output_dir:
        # Write out a details file for each account for debugging.
        for ad in account_data_map.values():
            basename = path.join(output_dir, ad.id)
            write_account_file(dcontext, ad, basename + ".org")

        # Output transactions for each type (for debugging).
        write_transactions_by_type(path.join(output_dir, "signature"),
                                   account_data, dcontext)

    return account_data_map
