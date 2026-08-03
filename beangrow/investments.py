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
from typing import Any, Dict, List, Optional, Set, Tuple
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
from beangrow import investment_resolution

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


# Account-pattern classification needed to identify exercise transactions,
# compiled once per extract() run (not once per transaction -- account
# patterns don't change mid-run, and there can be thousands of transactions).
ExercisePatterns = typing.NamedTuple("ExercisePatterns", [
    ("cash", List[re.Pattern]),
    ("expenses", List[re.Pattern]),
    ("income", List[re.Pattern]),
    ("income_option", List[re.Pattern]),
    ("income_underlying", List[re.Pattern]),
])


def _compile_exercise_patterns(reporting_config: ReportingConfig) -> ExercisePatterns:
    patterns = reporting_config.matching.account_patterns
    return ExercisePatterns(
        cash=_compile_patterns(patterns.cash),
        expenses=_compile_patterns(patterns.expenses),
        income=_compile_patterns(patterns.income),
        income_option=_compile_patterns(patterns.income_option),
        income_underlying=_compile_patterns(patterns.income_underlying),
    )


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
    where = "{}:{}".format(
        entry.meta.get("filename", "?"), entry.meta.get("lineno", "?")
    )
    postings_summary = "; ".join(
        f"{posting.account}={posting.units}" for posting in entry.postings
    )
    logging.warning(
        "Leaving candidate exercise transaction unchanged on %s (%s) [%s]: %s\n"
        "    postings: %s",
        entry.date,
        entry.narration,
        where,
        reason,
        postings_summary,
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
    patterns: ExercisePatterns,
) -> Optional[List[data.Transaction]]:
    if reporting_config.inference.exercise.split_mode == "proportional":
        _log_unsplittable_exercise(entry, "split_mode='proportional' is not implemented yet")
        return None

    cash_patterns = patterns.cash
    expense_patterns = patterns.expenses
    general_income_patterns = patterns.income
    option_income_patterns = patterns.income_option
    underlying_income_patterns = patterns.income_underlying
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

    # Cheap elimination: an exercise transaction needs at least two
    # non-cash/expense/income postings with a cost or price (the option leg
    # and the underlying leg). Most ledger transactions never reach this
    # point at all; bail out silently here rather than running the more
    # expensive ticker-pairing search below and logging noise for every
    # ordinary transaction in the ledger.
    if len(candidate_asset_postings) < 2:
        return None

    # Every candidate posting has a "letters" identity (its own raw ticker
    # root) and an "underlying" identity (one letter shorter, per
    # get_underlying()'s derivative-suffix heuristic -- see classifiers.py).
    # A true underlying-leg posting is identified by its own letters; a true
    # option-leg posting is identified by its own (trimmed) underlying. A
    # coherent exercise transaction is one where these two sets of values
    # overlap in exactly one place -- that shared value is the underlying
    # being exercised. Any number of option lots (including different option
    # contracts on the same underlying) and any number of underlying lots
    # sharing that value are supported.
    posting_letters = {
        id(posting): _extract_ticker_letters(posting.units.currency, underlying_patterns)
        for posting in candidate_asset_postings
    }
    posting_underlying = {
        id(posting): get_underlying(posting.units.currency, underlying_patterns)
        for posting in candidate_asset_postings
    }
    letters_present = set(posting_letters.values())
    underlying_present = set(posting_underlying.values())
    common_keys = letters_present & underlying_present

    if len(common_keys) != 1:
        _log_unsplittable_exercise(
            entry,
            "asset-like postings don't resolve to a single shared underlying "
            f"(candidate tickers: {sorted(letters_present | underlying_present)})",
        )
        return None

    (underlying_key,) = common_keys
    underlying_postings = [
        posting for posting in candidate_asset_postings
        if posting_letters[id(posting)] == underlying_key
    ]
    underlying_ids = {id(posting) for posting in underlying_postings}
    option_postings = [
        posting for posting in candidate_asset_postings
        if id(posting) not in underlying_ids
        and posting_underlying[id(posting)] == underlying_key
    ]
    option_ids = {id(posting) for posting in option_postings}
    leftover_postings = [
        posting for posting in candidate_asset_postings
        if id(posting) not in underlying_ids and id(posting) not in option_ids
    ]
    if leftover_postings:
        _log_unsplittable_exercise(
            entry,
            f"asset-like posting(s) don't belong to the shared underlying "
            f"'{underlying_key}': "
            + ", ".join(f"{posting.account}={posting.units}" for posting in leftover_postings),
        )
        return None
    if not option_postings or not underlying_postings:
        _log_unsplittable_exercise(
            entry,
            "candidate exercise needs at least one option-leg and one "
            f"underlying-leg posting, found {len(option_postings)} option "
            f"and {len(underlying_postings)} underlying posting(s)",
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
    missing_price = [posting for posting in option_postings if posting.price is None]
    if missing_price:
        _log_unsplittable_exercise(
            entry,
            "option posting(s) missing a price annotation: "
            + ", ".join(f"{posting.account}={posting.units}" for posting in missing_price),
        )
        return None
    missing_cost = [posting for posting in underlying_postings if posting.cost is None]
    if missing_cost:
        _log_unsplittable_exercise(
            entry,
            "underlying posting(s) missing a cost annotation: "
            + ", ".join(f"{posting.account}={posting.units}" for posting in missing_cost),
        )
        return None

    original_cash_posting = cash_postings[0]
    cash_currency = original_cash_posting.units.currency
    pair_id = _make_exercise_event_id(entry)
    dismember_id = pair_id

    option_leg_postings = []
    for posting in option_postings:
        posting_copy = _copy_posting(posting)
        posting_copy.meta["exercise_primary_kind"] = "option"
        option_leg_postings.append(posting_copy)
    underlying_leg_postings = []
    for posting in underlying_postings:
        posting_copy = _copy_posting(posting)
        posting_copy.meta["exercise_primary_kind"] = "underlying"
        underlying_leg_postings.append(posting_copy)
    assigned_ids.update(option_ids)
    assigned_ids.update(underlying_ids)
    assigned_ids.add(id(original_cash_posting))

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
    logging.info(
        "Split exercise transaction on %s (%s): option leg cash=%s, "
        "underlying leg cash=%s.",
        entry.date, entry.narration, option_cash_amount, underlying_cash_amount,
    )
    return [option_entry, underlying_entry]


def normalize_exercise_transactions(
    entries: data.Entries,
    reporting_config: Optional[ReportingConfig],
) -> data.Entries:
    if reporting_config is None or not reporting_config.inference.exercise.enabled:
        logging.debug("Exercise-transaction normalization is disabled; skipping.")
        return entries

    # Compile the account patterns once for the whole run, rather than once
    # per transaction, since they don't change mid-run.
    patterns = _compile_exercise_patterns(reporting_config)

    normalized_entries: data.Entries = []
    num_transactions = 0
    num_split = 0
    for entry in entries:
        if not isinstance(entry, data.Transaction):
            normalized_entries.append(entry)
            continue
        num_transactions += 1
        split_entries = _split_exercise_transaction(entry, reporting_config, patterns)
        if split_entries is None:
            normalized_entries.append(entry)
        else:
            num_split += 1
            normalized_entries.extend(split_entries)

    logging.info(
        "Exercise-transaction normalization: split %d of %d transaction(s).",
        num_split, num_transactions,
    )
    return normalized_entries


def consolidate_cash_flows_to_cost_currency(
    cash_flows: List[CashFlow],
    cost_currency: Optional[Currency],
) -> List[CashFlow]:
    """Placeholder for future per-investment cash-flow currency normalization."""
    return cash_flows


def categorize_accounts(config: InvestmentConfig,
                        investment: Investment,
                        accounts: Set[Account],
                        asset_accounts: Optional[Set[Account]] = None) -> Dict[Account, Cat]:
    """Categorize the type of accounts encountered for a particular investment's
    transactions. Our purpose is to make the types of postings generic, so they
    can be categorized and handled generically later on.

    asset_accounts is additional to investment.asset_account -- needed for
    investment_id-dimension investments, which have no single fixed
    asset_account (a tag can legitimately span more than one asset/account,
    unlike the account-asset dimension's one-account-one-currency shape).
    See process_account_entries() for how this set is derived.
    """
    asset_accounts = asset_accounts or set()
    catmap = {}
    for account in accounts:
        if account == investment.asset_account or account in asset_accounts:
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
                     entry: data.Directive,
                     asset_accounts: Optional[Set[Account]] = None) -> Tuple[Cat]:
    """Assigns metadata to each posting.

    asset_accounts: see categorize_accounts(). Postings on one of these
    accounts are always Cat.ASSET, with no currency restriction -- unlike
    investment.asset_account below, since a tag-based investment may
    legitimately span more than one asset.
    """
    asset_accounts = asset_accounts or set()
    postings = []
    for posting in entry.postings:
        # An inferred account-asset investment is scoped to (asset account,
        # currency), so a shared asset account must only treat the matching
        # currency as the tracked asset for this particular investment.
        if investment.asset_account and posting.account == investment.asset_account:
            posting_currency = posting.units.currency if posting.units else None
            category = (
                Cat.ASSET
                if posting_currency == investment.currency
                else None
            )
        elif posting.account in asset_accounts:
            category = Cat.ASSET
        elif (
            investment.currency
            and posting.units
            and posting.units.currency == investment.currency
        ):
            # The same security as this investment's own asset, posted to a
            # DIFFERENT account within this transaction -- almost certainly
            # the other leg of an inter-account transfer (this ledger moves
            # Tesouro Direto/CDB positions between brokers this way), not a
            # genuinely different "other asset" consideration. Cat.OTHER
            # (silent: no cash flow, not part of this investment's own
            # tracked balance) -- NOT the OTHERASSET fallback below, which
            # would otherwise register the transfer's other side as a
            # phantom cash outflow/inflow even though no real money left or
            # entered this investment. A real, pre-existing bug, only
            # exposed once a grouping isolates a single account instead of
            # merging every account holding the same ticker together (where
            # the phantom flows happen to net to zero on the same date) --
            # found via the Asset acct grouping dimension; see
            # refactor_history.md.
            category = Cat.OTHER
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

def extract_transactions_for_account(
    entries: data.Entries,
    investment: Investment,
    investment_id_meta_key: str = "investment_id",
) -> List[data.Transaction]:
    """Get transactions for an investment, identified by asset_account + currency.

    Includes:
    - Transactions with a posting matching asset_account and currency.
    - Transactions tagged with `investment_id_meta_key` matching investment.id.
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
            entry.meta.get(investment_id_meta_key) == investment.id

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
                            check_explicit_flows: bool,
                            investment_id_meta_key: str = "investment_id") -> AccountData:
    """Process a single account."""
    investment_id = investment.id
    account = investment.asset_account
    logging.debug("Processing investment account: %s", investment_id)

    # Extract the relevant transactions.
    # ic(entries)
    transactions = extract_transactions_for_account(
        entries, investment, investment_id_meta_key)
    if not transactions:
        logging.warning("No transactions for investment %s; skipping.", investment_id)
        return None
    logging.debug(
        "Investment %s: found %d matching transaction(s) to process.",
        investment_id, len(transactions),
    )

    # Categorize the set of accounts encountered in the filtered transactions.
    seen_accounts = {posting.account
                     for entry in transactions
                     for posting in entry.postings}

    asset_accounts: Set[Account] = set()
    if not investment.asset_account:
        # Tag-based (investment_id-dimension) investment: no single fixed
        # asset_account to compare postings against (see
        # configure.account_asset_investment_id / the dual-dimension model in
        # REFACTOR_ROADMAP.md), so infer which account(s) actually hold the
        # tracked position(s) from this investment's own matched transactions.
        # Same shared inference configure.py uses for inv.currency display --
        # keeping them on one function avoids the two disagreeing (a real bug:
        # configure.py used to majority-vote over *all* postings including
        # cash/fees, which could land on an excluded operating currency and
        # silently drop the whole investment; see refactor_history.md).
        # Runs on `transactions`, which for a real extract() call is always
        # post option-exercise-split (normalize_exercise_transactions runs
        # before process_account_entries is ever called), so a multi-asset
        # exercise transaction is never seen here as one entry.
        income_re = config.income_regexp or DEFAULT_INCOME_REGEXP
        expenses_re = config.expenses_regexp or DEFAULT_EXPENSES_REGEXP
        pairs = investment_resolution.infer_asset_postings_for_tag(
            transactions, set(investment.cash_accounts), set(investment.dividend_accounts),
            income_re, expenses_re,
        )
        asset_accounts = {account for account, _currency in pairs}

    catmap = categorize_accounts(config, investment, seen_accounts, asset_accounts)

    # Process each of the transactions, adding derived values as metadata.
    cash_flows = []
    balance = Inventory()
    decorated_transactions = []
    for entry in transactions:

        # Compute the signature of the transaction.
        entry = categorize_entry(catmap, investment, entry, asset_accounts)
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
        logging.debug(
            "  %s %s: signature=%s -> %d cash flow(s)",
            entry.date, investment_id, signature, len(flows_general),
        )
        for cf in flows_general:
            logging.debug(
                "    flow: date=%s amount=%s source=%s dividend=%s",
                cf.date, cf.amount, cf.source, cf.is_dividend,
            )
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
    # A tag-based (investment_id-dimension) investment has no single
    # asset_account -- may legitimately span several -- so there's no one
    # Open/Close directive to report; downstream consumers (reports.py's
    # get_accounts_table) already null-guard on this (falls back to a
    # balance-based Active/Empty status instead of "Closed").
    opn, cls = open_close_map[account] if account else (None, None)

    # Compute the final balance.
    balance = compute_balance_at(decorated_transactions)

    logging.info(
        "Investment %s: %d transaction(s) -> %d cash flow(s).",
        investment_id, len(transactions), len(cash_flows),
    )

    return AccountData(investment.id, investment.asset_account, currency, cost_currency, comm, opn, cls,
                       cash_flows, decorated_transactions, balance, catmap)


def build_untagged_residual_account_data(
    account_data_map: Dict[str, AccountData],
    investment_id_meta_key: str,
) -> Optional[AccountData]:
    """Synthesize one AccountData for the investment_id dimension's untagged
    residual bucket -- every cash flow/transaction already captured by the
    account-asset dimension whose source transaction carries no meaningful
    investment_id tag (REFACTOR_ROADMAP.md's dual-dimension model: "whole
    portfolio" via the investment_id dimension = every distinct tag + this
    residual).

    Built by filtering already-extracted account-asset AccountData -- their
    cash flows and transactions are already correctly categorized -- rather
    than by a second extraction pass: there's no single asset_account or
    investment_id to match against for a bucket defined by "no tag", so it
    can't go through extract_transactions_for_account the normal way.

    currency/commodity/open/close are left None/empty: this bucket spans
    however many accounts and currencies the untagged portion of the
    portfolio touches, so there's no single asset identity to report (mirrors
    how a pure tag-based investment already leaves asset_account unset).

    cost_currency, unlike currency, is NOT left None: returns.truncate_cash_
    flows() also uses it as the valuation currency for the synthetic "still
    open as of today" boundary flow (returns._value_balance's `account_data.
    cost_currency or account_data.currency`) -- without one, that fallback's
    `if not target_currency: return None` bails out immediately, silently
    dropping the boundary flow entirely and leaving every currently-open
    untagged position's "current value" out of the return calculation (a
    real bug found in practice: it made the residual's IRR/Dietz meaningless
    and its "last date" column show the last real transaction instead of
    today). Picking the residual's own dominant cash-flow currency (BRL
    fallback if tied/empty) gives _value_balance's multi-currency conversion
    fallback a target to convert every position into -- the exact currency
    chosen barely matters since compute_returns() converts every flow to
    whatever target_currency the caller actually requested anyway.

    Returns None if there is nothing untagged at all (nothing to show).
    """
    cash_flows: List[CashFlow] = []
    transactions: List[data.Transaction] = []
    seen_txn_keys: Set[Tuple[Any, ...]] = set()

    for account_data in account_data_map.values():
        if not account_data.account:
            continue  # only the account-asset dimension feeds the residual
        for cf in account_data.cash_flows:
            if cf.transaction is not None and investment_resolution.has_investment_id_tag(
                cf.transaction, investment_id_meta_key,
            ):
                continue
            cash_flows.append(cf)
        for entry in account_data.transactions:
            if investment_resolution.has_investment_id_tag(entry, investment_id_meta_key):
                continue
            key = (entry.date, entry.meta.get("filename"), entry.meta.get("lineno"))
            if key in seen_txn_keys:
                continue
            seen_txn_keys.add(key)
            transactions.append(entry)

    if not cash_flows:
        return None

    cash_flows.sort(key=lambda cf: cf.date)
    transactions = data.sorted(transactions)

    currency_counts = collections.Counter(cf.amount.currency for cf in cash_flows if cf.amount.currency)
    cost_currency = currency_counts.most_common(1)[0][0] if currency_counts else "BRL"

    return AccountData(
        investment_resolution.UNTAGGED_RESIDUAL_ID, "", None, cost_currency, None, None, None,
        cash_flows, transactions, Inventory(), {},
    )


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
    logging.info(
        "Starting extraction: %d entries, end_date=%s, %d configured investment(s).",
        len(entries), end_date, len(config.investments.investment),
    )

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

    # Resolve the configurable investment-id metadata key once, falling back
    # to ReportingConfig's own default (rather than a second hardcoded
    # literal here) when no reporting_config was supplied.
    investment_id_meta_key = (
        reporting_config or ReportingConfig()
    ).schema.investment_id_meta_key

    # Process all the accounts.
    account_data = [process_account_entries(pruned_entries, config.investments, aconfig,
                                            check_explicit_flows, investment_id_meta_key)
                    for aconfig in config.investments.investment]
    # ic(account_data, config.investments.investment)
    account_data = list(filter(None, account_data))
    account_data_map = {ad.id: ad for ad in account_data}

    # The investment_id dimension's untagged residual (see
    # REFACTOR_ROADMAP.md's dual-dimension model): not a configured
    # Investment (there's no single asset_account/tag to match "untagged"
    # against extract_transactions_for_account the normal way), so it's
    # synthesized here from the account-asset dimension's own already-
    # extracted results instead of a third matching pass.
    residual = build_untagged_residual_account_data(account_data_map, investment_id_meta_key)
    if residual is not None:
        account_data_map[residual.id] = residual

    logging.info(
        "Finished extraction: %d/%d investment(s) produced data.",
        len(account_data_map), len(config.investments.investment),
    )

    if output_dir:
        # Write out a details file for each account for debugging.
        for ad in account_data_map.values():
            basename = path.join(output_dir, ad.id)
            write_account_file(dcontext, ad, basename + ".org")

        # Output transactions for each type (for debugging).
        write_transactions_by_type(path.join(output_dir, "signature"),
                                   account_data, dcontext)

    return account_data_map
