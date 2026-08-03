#!/usr/bin/env python3
"""Infer a configuration automatically from a Beancount ledger (new version!)."""

__copyright__ = "Copyright (C) 2020  Martin Blais, 2026 User"
__license__ = "GNU GPLv2"

from typing import List, Optional, Dict, Set, Tuple
import argparse
import datetime
import sys
import logging
import re

from beancount import loader
from beancount.core import data
from beancount.core import getters

from beangrow.config_pb2 import Config
from beangrow.config_pb2 import InvestmentConfig
from beangrow.config_pb2 import GroupConfig
from beangrow.config_new import combine_named_patterns, load_reporting_config
from beangrow.classifiers import get_underlying, get_asset_class
from beangrow.investments import DEFAULT_EXPENSES_REGEXP, DEFAULT_INCOME_REGEXP
from beangrow.investment_resolution import (
    UNTAGGED_RESIDUAL_ID,
    InvestmentCatalog,
    find_suspicious_investment_id_reuse,
    get_excluded_currency_commodities,
    infer_asset_postings_for_tag,
)


# Basic type aliases
Account = str
Currency = str
Date = datetime.date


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


def collect_all_commodities(entries: data.Entries) -> Set[str]:
    """Collect all commodities mentioned in the ledger."""
    commodities = getters.get_commodity_directives(entries)
    return set(commodities.keys())


def account_asset_investment_id(account: Account, currency: Currency) -> str:
    """Stable, human-readable id for an account-asset-episode investment.

    Replaces generate_unique_inferred_id()'s old {ticker}_{first_txn_date}_{NN}
    scheme (unstable -- "first transaction date" could shift when an earlier
    transaction was added or backdated) and never borrows an investment_id tag
    the way the old inferred_id fallback did -- see REFACTOR_ROADMAP.md's
    dual-dimension correction: the two dimensions get independent identities,
    never merged.
    """
    return f"{slugify_report_value(currency)}__{slugify_report_value(account)}"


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


def infer_configuration(
    entries: data.Entries,
    options_map: data.Options,
    start_date: Optional[Date]
) -> Config:
    """Infer a config using the new TOML-based rules.

    Resolves investments along the two independent dimensions established in
    REFACTOR_ROADMAP.md's "Design session 2026-07-31" (Layer 2): the
    account-asset-episode elementary partition (always complete) and the
    investment_id label (an independent optional dimension on the same
    postings). The two are never merged into one candidate list -- that was
    the source of a real double-counting bug in the old "whole portfolio"
    report (it summed both dimensions together). Instead this emits two
    separate whole-portfolio Groups, one per dimension; both totals should
    agree exactly, checked by investment_resolution.verify_whole_portfolio_
    consistency() (run separately, not part of config inference itself).
    """
    from beangrow.config_pb2 import Investment, Group

    # Load reporting config
    reporting_config = load_reporting_config()
    valid_asset_classes = set(reporting_config.asset_classes.classes)
    investment_id_meta_key = reporting_config.schema.investment_id_meta_key
    logging.debug("Loaded reporting config: %s", reporting_config)

    find_suspicious_investment_id_reuse(entries, investment_id_meta_key)

    # Resolve both dimensions into the investment catalog (see
    # investment_resolution.py for the model this implements).
    catalog = InvestmentCatalog()
    try:
        catalog.rebuild(entries, options_map, investment_id_meta_key, start_date)
        account_asset_rows = catalog.account_asset_rows()
        investment_id_rows = catalog.investment_id_rows()
        has_untagged_residual = catalog.has_untagged_residual()
    finally:
        catalog.close()
    logging.debug(
        "Resolved %d account-asset investment(s), %d investment_id investment(s).",
        len(account_asset_rows), len(investment_id_rows),
    )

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

    def add_investment(inv_id: str, currency: Optional[str], asset_account: Optional[str],
                        transactions: List[data.Transaction]) -> None:
        inv = investments_config.investment.add()
        inv.id = inv_id
        if currency:
            inv.currency = currency
        if asset_account:
            inv.asset_account = asset_account
        cash_accounts, dividend_accounts = infer_cash_and_dividend_accounts(
            transactions,
            reporting_config.matching.account_patterns.cash,
            reporting_config.matching.account_patterns.dividend,
        )
        for acc in cash_accounts:
            inv.cash_accounts.append(acc)
        for acc in dividend_accounts:
            inv.dividend_accounts.append(acc)
        logging.debug(
            "Created investment: id=%s, currency=%s, asset_account=%s",
            inv.id, inv.currency, inv.asset_account,
        )

    excluded_currencies = get_excluded_currency_commodities(options_map)

    # --- account-asset dimension: one Investment per (account, currency) pair.
    # This is the always-complete elementary partition -- every posting in an
    # investment account has exactly one home here, unconditionally.
    account_asset_ids: List[str] = []
    for row in account_asset_rows:
        transactions = collect_transactions_for_inference(
            entries, investment_id_meta_key, None, row.account, row.asset,
        )
        if not transactions:
            continue
        inv_id = account_asset_investment_id(row.account, row.asset)
        add_investment(inv_id, row.asset, row.account, transactions)
        account_asset_ids.append(inv_id)

    # --- investment_id dimension: one Investment per distinct tag. Independent
    # of the above -- never borrows/upgrades into an account-asset id, and
    # never causes an account-asset row to be skipped, per the "no precedence"
    # rule in the roadmap.
    investment_id_ids: List[str] = []
    for row in investment_id_rows:
        transactions = collect_transactions_for_inference(
            entries, investment_id_meta_key, row.investment_id, None, None,
        )
        if not transactions:
            continue
        # Currency inference deliberately does NOT use infer_currency_from_
        # transactions() (a majority-vote over every posting) -- a tag's
        # transactions typically have more cash/fee postings than asset
        # postings, so that vote regularly lands on the operating currency
        # (e.g. BRL) and gets skipped as "excluded", silently dropping a
        # perfectly legitimate multi-leg tag from the config entirely (a
        # real bug found against production data -- see refactor_history.md).
        # infer_asset_postings_for_tag() looks only at the tag's own
        # position-changing (cost-bearing) postings, the same inference
        # investments.py uses at extract() time for this exact investment,
        # so the two stay in agreement by construction.
        cash_accounts, dividend_accounts = infer_cash_and_dividend_accounts(
            transactions,
            reporting_config.matching.account_patterns.cash,
            reporting_config.matching.account_patterns.dividend,
        )
        asset_pairs = infer_asset_postings_for_tag(
            transactions, set(cash_accounts), set(dividend_accounts),
            income_regexp or DEFAULT_INCOME_REGEXP, expenses_regexp or DEFAULT_EXPENSES_REGEXP,
        )
        asset_currencies = {currency for _account, currency in asset_pairs}
        final_currency = next(iter(asset_currencies)) if len(asset_currencies) == 1 else None
        # A tag whose only asset currency (if it has exactly one) is an
        # operating currency is genuinely suspicious (e.g. a mistagged
        # cash-only transaction) -- still skip that case.
        if final_currency and final_currency in excluded_currencies:
            continue
        add_investment(row.investment_id, final_currency, None, transactions)
        investment_id_ids.append(row.investment_id)

    # The investment_id dimension's untagged residual (see
    # investments.build_untagged_residual_account_data()) -- not a real
    # Investment (nothing to match transactions against beyond "untagged",
    # which extract_transactions_for_account doesn't support), but its id
    # still needs to be in the whole-portfolio Group so reports.py's Group
    # lookup finds the AccountData that extract() synthesizes for it.
    if has_untagged_residual:
        investment_id_ids.append(UNTAGGED_RESIDUAL_ID)

    # Step 3: Create report groups

    # a) By ticker (commodity) -- account-asset dimension only. Mixing in
    # investment_id-dimension investments here would risk generating a
    # same-named report for the same ticker (report names double as output
    # paths and are not yet guaranteed unique) and conceptually belongs to
    # the account-asset dimension, not the tag dimension.
    for inv_id in account_asset_ids[:min(len(account_asset_ids) - 1, 10)] if account_asset_ids else []:
        inv = next(inv for inv in investments_config.investment if inv.id == inv_id)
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
    
    # # b) By underlying
    # for inv in investments_config.investment:
    #     if not inv.currency:
    #         continue
    #     underlying = get_underlying(
    #         inv.currency,
    #         reporting_config.matching.ticker_patterns.underlying,
    #     )
    #     group_name = render_report_name(
    #         reporting_config.grouping.report_prefixes.underlying,
    #         ticker=inv.currency,
    #         currency=inv.currency,
    #         underlying=underlying,
    #     )
    #     group = groups_config.group.add()
    #     group.name = group_name
    #     group.investment.append(inv.id)
    
    # # c) By metadata key/value pairs (from returns_reporting.toml)
    # for md_group in reporting_config.grouping.metadata_groups:
    #     # Collect unique values for this metadata key from transactions
    #     value_set = set()
    #     for entry in data.filter_txns(entries):
    #         if md_group.key in entry.meta:
    #             val = str(entry.meta[md_group.key])
    #             if md_group.allowed_values and val not in md_group.allowed_values:
    #                 continue
    #             value_set.add(val)
    #     # Create a group for each value
    #     for val in value_set:
    #         rendered_value = (
    #             slugify_report_value(val)
    #             if reporting_config.grouping.templates.metadata_value_slugify
    #             else val
    #         ) or reporting_config.grouping.templates.unknown_metadata_value
    #         group_name = render_report_name(
    #             md_group.report_name_template,
    #             value=rendered_value,
    #             raw_value=val,
    #             meta_key=md_group.key,
    #             group_name=md_group.name,
    #         )
    #         group = groups_config.group.add()
    #         group.name = group_name
    #         # Find all investments with transactions having this key/value
    #         for inv in investments_config.investment:
    #             inv_transactions = collect_transactions_for_inference(
    #                 entries,
    #                 investment_id_meta_key,
    #                 inv.id,
    #                 inv.asset_account,
    #                 inv.currency,
    #             )
    #             for entry in inv_transactions:
    #                 if md_group.key in entry.meta and str(entry.meta[md_group.key]) == val:
    #                     if inv.id not in group.investment:
    #                         group.investment.append(inv.id)
    #                     break
    
    # # d) By asset class
    # for inv in investments_config.investment:
    #     if not inv.currency:
    #         continue
    #     asset_class = get_asset_class(
    #         inv.currency,
    #         valid_asset_classes,
    #         reporting_config.matching.ticker_patterns.asset_class,
    #     )
    #     group_name = render_report_name(
    #         reporting_config.grouping.report_prefixes.asset_class,
    #         ticker=inv.currency,
    #         currency=inv.currency,
    #         asset_class=asset_class,
    #     )
    #     group = groups_config.group.add()
    #     group.name = group_name
    #     group.investment.append(inv.id)
    
    # e) Whole portfolio -- two separate Groups, one per dimension. Never one
    # Group summing both: an investment_id-tagged transaction is also part of
    # its account-asset investment, so a single mixed sum would double-count
    # it. Both totals should agree exactly (verified independently, see
    # investment_resolution.verify_whole_portfolio_consistency()).
    whole_portfolio_base_name = render_report_name(
        reporting_config.grouping.report_prefixes.whole_portfolio,
    )
    if account_asset_ids:
        group = groups_config.group.add()
        group.name = f"{whole_portfolio_base_name}_by_account_asset"
        for inv_id in account_asset_ids:
            group.investment.append(inv_id)
    if investment_id_ids:
        group = groups_config.group.add()
        group.name = f"{whole_portfolio_base_name}_by_investment_id"
        for inv_id in investment_id_ids:
            group.investment.append(inv_id)

    # Copy back to config
    config.investments.CopyFrom(investments_config)
    config.groups.CopyFrom(groups_config)
    return config


def _load_ledger_via_beancount_loader(ledger_path: str):
    """Superseded by LedgerIndex.load_ledger() below. Kept for diff visibility; not called."""
    entries, _, options_map = loader.load_file(ledger_path)
    return entries, options_map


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
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "common_dashboards"))
    from ledger_index import LedgerIndex

    entries, _errors, options_map = LedgerIndex(args.ledger).load_ledger()

    # Infer configuration
    logging.info("Inferring configuration (new version).")
    config = infer_configuration(entries, options_map, args.start_date)

    # Output the config (for backward compatibility)
    logging.info("Done.")
    outfile = open(args.config, "w") if args.config else sys.stdout
    print(config, file=outfile)


if __name__ == "__main__":
    main()
