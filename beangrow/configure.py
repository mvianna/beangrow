#!/usr/bin/env python3
"""Infer a configuration automatically from a Beancount ledger (new version!)."""

__copyright__ = "Copyright (C) 2020  Martin Blais, 2026 User"
__license__ = "GNU GPLv2"

from typing import List, Optional, Dict, Set, NamedTuple, Tuple
import argparse
import collections
import datetime
import sys
import logging
import re
from pathlib import Path

from beancount import loader
from beancount.core import account as accountlib
from beancount.core import account_types as acctypes
from beancount.core import data
from beancount.core import getters
from beancount.parser import options

from beangrow.config_pb2 import Config
from beangrow.config_pb2 import InvestmentConfig
from beangrow.config_pb2 import GroupConfig
from beangrow.config_new import combine_named_patterns, load_reporting_config
from beangrow.classifiers import get_underlying, get_asset_class


# Basic type aliases
Account = str
Currency = str
Date = datetime.date
DEFAULT_CURRENCY_COMMODITIES = {"BRL", "USD", "EUR"}


def slugify_report_value(value: str) -> str:
    """Make metadata values safe for report-path use."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip())
    return slug.strip("_") or "unknown"


def render_report_name(template: str, **values: str) -> str:
    """Render a report name template with strict placeholder validation."""
    try:
        return template.format(**values)
    except KeyError as exc:
        msg = f"Missing placeholder {exc!s} in report name template: {template}"
        raise ValueError(msg) from exc


def get_excluded_currency_commodities(options_map: data.Options) -> Set[str]:
    """Return currencies that should never be inferred as standalone investments."""
    return set(options_map.get("operating_currency", [])) | DEFAULT_CURRENCY_COMMODITIES


def generate_unique_inferred_id(
    currency: Optional[str],
    transactions: List[data.Transaction],
    existing_ids: Set[str],
    generated_ids: Set[str],
) -> str:
    """Build a unique synthetic investment id for inferred investments."""
    ticker = re.sub(r"[^A-Za-z0-9]+", "", currency or "INV") or "INV"
    first_date = min((txn.date for txn in transactions), default=datetime.date(1900, 1, 1))
    date_part = first_date.strftime("%Y%m%d")
    prefix = f"{ticker}_{date_part}_"
    for suffix in range(100):
        candidate = f"{prefix}{suffix:02d}"
        if candidate in existing_ids or candidate in generated_ids:
            continue
        generated_ids.add(candidate)
        return candidate
    msg = f"Could not generate a unique inferred id for {ticker} on {date_part}"
    raise ValueError(msg)


def find_investment_accounts(
    entries: data.Entries,
    options_map: data.Options,
    start_date: Optional[Date]
) -> List[Account]:
    """Return a list of asset accounts that hold investments."""
    commodities = getters.get_commodity_directives(entries)
    open_close_map = getters.get_account_open_close(entries)
    atypes = options.get_account_types(options_map)
    excluded_currencies = get_excluded_currency_commodities(options_map)
    
    # Find all asset accounts that have at least one posting with a non-operating currency
    investment_accounts_set = set()
    for entry in data.filter_txns(entries):
        for posting in entry.postings:
            account = posting.account
            # Skip accounts that are not open/close (not in open_close_map)
            if account not in open_close_map:
                continue
            # Check if it's a balance sheet asset account, not equity
            if not acctypes.is_balance_sheet_account(account, atypes):
                continue
            if acctypes.is_equity_account(account, atypes):
                continue
            # Check if the account was open (not closed before start_date)
            _open, _close = open_close_map[account]
            if _close is not None and (start_date is not None and _close.date <= start_date):
                continue
            # Check if this posting has a non-operating currency
            if posting.units and posting.units.currency not in excluded_currencies:
                investment_accounts_set.add(account)
    
    return sorted(investment_accounts_set)


def collect_all_commodities(entries: data.Entries) -> Set[str]:
    """Collect all commodities mentioned in the ledger."""
    commodities = getters.get_commodity_directives(entries)
    return set(commodities.keys())


def collect_all_investment_ids(
    entries: data.Entries,
    investment_id_meta_key: str,
) -> Set[str]:
    """Collect all unique investment id values from transactions."""
    investment_ids = set()
    for entry in data.filter_txns(entries):
        if investment_id_meta_key in entry.meta:
            investment_ids.add(str(entry.meta[investment_id_meta_key]))
    return investment_ids


def collect_transactions_for_inference(
    entries: data.Entries,
    investment_id_meta_key: str,
    investment_id: Optional[str] = None,
    asset_account: Optional[str] = None,
    currency: Optional[str] = None
) -> List[data.Transaction]:
    """Collect relevant transactions for inference (for extracting cash/dividend accounts)."""
    def is_match(entry):
        if investment_id and entry.meta.get(investment_id_meta_key) == investment_id:
            return True
        if asset_account and currency:
            for posting in entry.postings:
                if posting.account == asset_account and posting.units.currency == currency:
                    return True
        if asset_account:
            for posting in entry.postings:
                if posting.account == asset_account:
                    return True
        if currency:
            for posting in entry.postings:
                if posting.units and posting.units.currency == currency:
                    return True
        return False
    return [entry for entry in data.filter_txns(entries) if is_match(entry)]


def infer_cash_and_dividend_accounts(
    transactions: List[data.Transaction],
    cash_pattern_map: Dict[str, str],
    dividend_pattern_map: Dict[str, str],
) -> Tuple[List[str], List[str]]:
    """Infer cash and dividend accounts from a list of transactions."""
    cash_accounts = set()
    dividend_accounts = set()

    cash_patterns = [re.compile(pattern) for pattern in cash_pattern_map.values()]
    dividend_patterns = [re.compile(pattern) for pattern in dividend_pattern_map.values()]

    for entry in transactions:
        for posting in entry.postings:
            account_name = posting.account
            # Check for cash accounts
            for pattern in cash_patterns:
                if pattern.search(account_name):
                    cash_accounts.add(account_name)
            # Check for dividend accounts
            for pattern in dividend_patterns:
                if pattern.search(account_name):
                    dividend_accounts.add(account_name)
    
    return sorted(list(cash_accounts)), sorted(list(dividend_accounts))


def infer_investment_id_from_transactions(
    transactions: List[data.Transaction],
    investment_id_meta_key: str,
) -> Optional[str]:
    """Try to infer an investment id from a list of transactions."""
    ids = set()
    for entry in transactions:
        if investment_id_meta_key in entry.meta:
            ids.add(str(entry.meta[investment_id_meta_key]))
    if len(ids) == 1:
        return next(iter(ids))
    return None


def infer_currency_from_transactions(transactions: List[data.Transaction], asset_account: Optional[str] = None) -> Optional[str]:
    """Infer the primary currency from a list of transactions (and optional asset account)."""
    currency_counts = collections.defaultdict(int)
    for entry in transactions:
        for posting in entry.postings:
            if not posting.units:
                continue
            if asset_account and posting.account != asset_account:
                continue
            currency_counts[posting.units.currency] += 1
    if currency_counts:
        return sorted(currency_counts.items(), key=lambda x: x[1], reverse=True)[0][0]
    return None


def infer_configuration(
    entries: data.Entries,
    options_map: data.Options,
    ledger_path: Path,
    start_date: Optional[Date]
) -> Config:
    """Infer a config using the new TOML-based rules."""
    from beangrow.config_pb2 import Investment, Group

    # Load reporting config
    reporting_config = load_reporting_config(ledger_path)
    valid_asset_classes = set(reporting_config.asset_classes.classes)
    investment_id_meta_key = reporting_config.schema.investment_id_meta_key
    print("DEBUG: Loaded reporting config:", reporting_config)

    # Get operating currencies to skip them
    excluded_currencies = get_excluded_currency_commodities(options_map)
    print("DEBUG: Excluded currency commodities (to skip):", excluded_currencies)

    # Find investment accounts (asset accounts that hold investments)
    investment_accounts = find_investment_accounts(entries, options_map, start_date)
    investment_accounts_set = set(investment_accounts)
    print("DEBUG: Found investment accounts:", investment_accounts)

    # Initialize proto config (for backward compatibility)
    config = Config()
    investments_config = InvestmentConfig()
    groups_config = GroupConfig()
    income_regexp = combine_named_patterns(reporting_config.matching.account_patterns.income)
    expenses_regexp = combine_named_patterns(reporting_config.matching.account_patterns.expenses)
    if income_regexp:
        investments_config.income_regexp = income_regexp
    if expenses_regexp:
        investments_config.expenses_regexp = expenses_regexp

    # Step 1: Collect all possible investments
    investment_tuples: List[Tuple[Optional[str], Optional[str], Optional[str]]] = []
    
    # a) From unique investment_id metadata values
    investment_ids = collect_all_investment_ids(entries, investment_id_meta_key)
    print(f"DEBUG: Found {len(investment_ids)} investment_ids: {investment_ids}")
    for inv_id in investment_ids:
        investment_tuples.append((inv_id, None, None))
    
    # b) From unique (asset_account, currency) pairs from transactions, only for investment accounts
    asset_currency_pairs: Set[Tuple[str, str]] = set()
    all_accounts = getters.get_account_open_close(entries)
    for entry in data.filter_txns(entries):
        for posting in entry.postings:
            if not posting.units:
                continue
            account = posting.account
            currency = posting.units.currency
            if account not in all_accounts:
                continue
            if account not in investment_accounts_set:  # Only investment accounts
                continue
            if currency in excluded_currencies:
                continue  # Skip operating currencies
            asset_currency_pairs.add((account, currency))
    print(f"DEBUG: Found {len(asset_currency_pairs)} (account, currency) pairs from investment accounts")
    for account, currency in asset_currency_pairs:
        investment_tuples.append((None, account, currency))
    
    # Step 2: Deduplicate and create Investment proto messages
    seen_investment_keys = set()
    auto_generated_ids: Set[str] = set()
    for inv_id, asset_account, currency in investment_tuples:
        # Create a key to avoid duplicates
        key_parts = []
        if inv_id:
            key_parts.append(f"id:{inv_id}")
        if asset_account:
            key_parts.append(f"acc:{asset_account}")
        if currency:
            key_parts.append(f"cur:{currency}")
        key = "|".join(key_parts)
        
        if key in seen_investment_keys:
            continue
        seen_investment_keys.add(key)
        
        # Collect relevant transactions for inference
        transactions = collect_transactions_for_inference(
            entries,
            investment_id_meta_key,
            inv_id,
            asset_account,
            currency,
        )
        if not transactions:
            continue
            
        # Infer missing fields (id, asset_account, currency) if possible
        inferred_id = infer_investment_id_from_transactions(
            transactions,
            investment_id_meta_key,
        )
        final_id = inv_id or inferred_id
        final_currency = currency or infer_currency_from_transactions(transactions, asset_account)
        final_asset_account = asset_account or None

        if not final_id:
            final_id = generate_unique_inferred_id(
                final_currency,
                transactions,
                investment_ids,
                auto_generated_ids,
            )
        
        if final_currency and final_currency in excluded_currencies:
            continue  # Skip operating currencies
        if not final_currency and not final_id:
            continue
        
        # Create investment proto
        inv = investments_config.investment.add()
        inv.id = final_id
        if final_currency:
            inv.currency = final_currency
        if final_asset_account:
            inv.asset_account = final_asset_account
        
        # Infer cash and dividend accounts from transactions
        cash_accounts, dividend_accounts = infer_cash_and_dividend_accounts(
            transactions,
            reporting_config.matching.account_patterns.cash,
            reporting_config.matching.account_patterns.dividend,
        )
        for acc in cash_accounts:
            inv.cash_accounts.append(acc)
        for acc in dividend_accounts:
            inv.dividend_accounts.append(acc)
        print(f"DEBUG: Created investment: id={inv.id}, currency={inv.currency}, asset_account={inv.asset_account}")
    
    # Step 3: Create report groups
    groups_by_category = collections.defaultdict(list)
    
    # a) By ticker (commodity)
    for inv in investments_config.investment:
        if not inv.currency:
            continue
        group_name = render_report_name(
            reporting_config.grouping.report_prefixes.ticker,
            ticker=inv.currency,
            currency=inv.currency,
        )
        group = groups_config.group.add()
        group.name = group_name
        group.investment.append(inv.id)
    
    # b) By underlying
    for inv in investments_config.investment:
        if not inv.currency:
            continue
        underlying = get_underlying(
            inv.currency,
            reporting_config.matching.ticker_patterns.underlying,
        )
        group_name = render_report_name(
            reporting_config.grouping.report_prefixes.underlying,
            ticker=inv.currency,
            currency=inv.currency,
            underlying=underlying,
        )
        group = groups_config.group.add()
        group.name = group_name
        group.investment.append(inv.id)
    
    # c) By metadata key/value pairs (from returns_reporting.toml)
    for md_group in reporting_config.grouping.metadata_groups:
        # Collect unique values for this metadata key from transactions
        value_set = set()
        for entry in data.filter_txns(entries):
            if md_group.key in entry.meta:
                val = str(entry.meta[md_group.key])
                if md_group.allowed_values and val not in md_group.allowed_values:
                    continue
                value_set.add(val)
        # Create a group for each value
        for val in value_set:
            rendered_value = (
                slugify_report_value(val)
                if reporting_config.grouping.templates.metadata_value_slugify
                else val
            ) or reporting_config.grouping.templates.unknown_metadata_value
            group_name = render_report_name(
                md_group.report_name_template,
                value=rendered_value,
                raw_value=val,
                meta_key=md_group.key,
                group_name=md_group.name,
            )
            group = groups_config.group.add()
            group.name = group_name
            # Find all investments with transactions having this key/value
            for inv in investments_config.investment:
                inv_transactions = collect_transactions_for_inference(
                    entries,
                    investment_id_meta_key,
                    inv.id,
                    inv.asset_account,
                    inv.currency,
                )
                for entry in inv_transactions:
                    if md_group.key in entry.meta and str(entry.meta[md_group.key]) == val:
                        if inv.id not in group.investment:
                            group.investment.append(inv.id)
                        break
    
    # d) By asset class
    for inv in investments_config.investment:
        if not inv.currency:
            continue
        asset_class = get_asset_class(
            inv.currency,
            valid_asset_classes,
            reporting_config.matching.ticker_patterns.asset_class,
        )
        group_name = render_report_name(
            reporting_config.grouping.report_prefixes.asset_class,
            ticker=inv.currency,
            currency=inv.currency,
            asset_class=asset_class,
        )
        group = groups_config.group.add()
        group.name = group_name
        group.investment.append(inv.id)
    
    # e) Whole portfolio
    if investments_config.investment:
        group = groups_config.group.add()
        group.name = render_report_name(
            reporting_config.grouping.report_prefixes.whole_portfolio,
        )
        for inv in investments_config.investment:
            group.investment.append(inv.id)

    # Copy back to config
    config.investments.CopyFrom(investments_config)
    config.groups.CopyFrom(groups_config)
    return config


def main():
    """Top-level function."""
    parser = argparse.ArgumentParser(description=__doc__.strip())
    parser.add_argument("ledger", help="Beancount ledger file.")
    parser.add_argument("config", nargs="?", help="Output configuration (backward compatibility).")
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose mode.")
    parser.add_argument("-s", "--start-date", type=datetime.date.fromisoformat, default=None,
                        help="Accounts closed before this date are excluded.")
    args = parser.parse_args()

    if args.verbose:
        logging.basicConfig(level=logging.DEBUG, format="%(levelname)-8s: %(message)s")
        logging.getLogger("matplotlib.font_manager").disabled = True

    # Load the ledger
    logging.info("Reading ledger: %s", args.ledger)
    entries, _, options_map = loader.load_file(args.ledger)
    ledger_path = Path(args.ledger).resolve()

    # Infer configuration
    logging.info("Inferring configuration (new version).")
    config = infer_configuration(entries, options_map, ledger_path, args.start_date)

    # Output the config (for backward compatibility)
    logging.info("Done.")
    outfile = open(args.config, "w") if args.config else sys.stdout
    print(config, file=outfile)


if __name__ == "__main__":
    main()
