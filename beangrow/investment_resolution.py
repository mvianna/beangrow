"""Resolve beangrow's dual-dimension investment catalog from a Beancount ledger.

Implements the model recorded in REFACTOR_ROADMAP.md's "Design session
2026-07-31" (Layer 2): two independent, parallel dimensions over one
cash-flow fact layer, never merged or precedence-resolved.

- `(account, asset, episode)` is the one true elementary partition -- always
  populated, since account/asset are intrinsic properties of every posting.
  `episode` is a constant (0) for this pass; real episode-boundary detection
  (position reopening, option-ticker namesakes) is deferred, see the roadmap.
- `investment_id` is a second, independent, optional label on the same
  postings -- present when a transaction is tagged, absent otherwise.

The only real rule: never sum across both dimensions in one aggregate.
"Whole portfolio" is computable either way -- sum over every account-asset
investment, or sum over every distinct investment_id plus the untagged
residual -- and both totals must agree exactly (see verify_whole_portfolio_
consistency() below).

As a library:
    catalog = InvestmentCatalog()
    catalog.rebuild(entries, options_map, investment_id_meta_key="investment_id")
    catalog.account_asset_rows()   # the always-complete elementary partition
    catalog.investment_id_rows()   # the independent optional-label dimension
    catalog.close()
"""

from __future__ import annotations

import collections
import hashlib
import logging
import re
from decimal import Decimal
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple

from beancount.core import account_types as acctypes
from beancount.core import data
from beancount.core import getters
from beancount.parser import options

LOGGER = logging.getLogger("investment_resolution")

# Basic type aliases (mirrors configure.py's own aliases).
Account = str
Currency = str
Date = Any  # datetime.date

DEFAULT_CURRENCY_COMMODITIES = {"BRL", "USD", "EUR"}

# episode-boundary detection is deferred (REFACTOR_ROADMAP.md); every row this
# pass gets the same constant episode so the column exists without pretending
# to have real boundary semantics yet.
EPISODE = 0

# Synthetic id for the investment_id dimension's untagged residual bucket
# (see build_untagged_residual_account_data() in investments.py). A tiny
# collision risk against a real investment_id literally equal to this string
# is accepted, not defended against.
UNTAGGED_RESIDUAL_ID = "not_set"


def has_investment_id_tag(entry: data.Transaction, investment_id_meta_key: str) -> bool:
    """True iff `entry` carries a *meaningful* investment_id tag.

    Deliberately a truthy check, not just `investment_id_meta_key in entry.meta`:
    this ledger enters `operacao: ""` on many transactions as a template
    default rather than omitting the key, and an empty-string tag should mean
    the same thing as no tag at all -- not become its own spurious
    investment_id investment (a real, confirmed bug: collect_all_investment_ids
    used to return `""` as a distinct "id", which then failed to produce any
    matching transactions' worth of cash flows... worse, further upstream it
    silently created a bogus catalog row). Every place in this module (and in
    investments.py's residual synthesis) that needs to know "is this
    transaction tagged" should go through this function so the definition of
    "untagged" can't drift between them.
    """
    return bool(entry.meta.get(investment_id_meta_key))


def get_excluded_currency_commodities(options_map: data.Options) -> Set[str]:
    """Return currencies that should never be inferred as standalone investments."""
    return set(options_map.get("operating_currency", [])) | DEFAULT_CURRENCY_COMMODITIES


def find_investment_accounts(
    entries: data.Entries,
    options_map: data.Options,
    start_date: Optional[Date]
) -> List[Account]:
    """Return a list of asset accounts that hold investments."""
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


def collect_all_investment_ids(
    entries: data.Entries,
    investment_id_meta_key: str,
) -> Set[str]:
    """Collect all unique, meaningfully-tagged investment id values from
    transactions (see has_investment_id_tag() -- an empty-string tag doesn't
    count as a distinct id)."""
    investment_ids = set()
    for entry in data.filter_txns(entries):
        if has_investment_id_tag(entry, investment_id_meta_key):
            investment_ids.add(str(entry.meta[investment_id_meta_key]))
    return investment_ids


def compute_investment_key(
    kind: str,
    investment_id: Optional[str],
    account: Optional[str],
    asset: Optional[str],
    episode: Optional[int],
) -> str:
    """Content-addressed key for one catalog row -- ledger_index.py's
    compute_txn_id pattern applied to the (kind, investment_id, account,
    asset, episode) tuple. A practical join column for future tables that
    reference "which investment" without repeating the composite tuple --
    not needed for Python dict keys or DuckDB queries, which handle tuples
    natively.
    """
    parts = [
        kind,
        investment_id or "",
        account or "",
        asset or "",
        str(episode) if episode is not None else "",
    ]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


class CatalogRow(NamedTuple):
    investment_key: str
    kind: str  # "account_asset" | "investment_id" | "untagged_residual"
    investment_id: Optional[str]
    account: Optional[str]
    asset: Optional[str]
    episode: Optional[int]


DDL_INVESTMENT_CATALOG = """
CREATE TABLE investment_catalog (
    investment_key   VARCHAR PRIMARY KEY,
    kind             VARCHAR NOT NULL,
    investment_id    VARCHAR,
    account          VARCHAR,
    asset            VARCHAR,
    episode          INTEGER,
    CHECK (
        (kind = 'account_asset'     AND account IS NOT NULL AND asset IS NOT NULL AND investment_id IS NULL) OR
        (kind = 'investment_id'     AND investment_id IS NOT NULL AND account IS NULL AND asset IS NULL) OR
        (kind = 'untagged_residual' AND investment_id IS NULL AND account IS NULL AND asset IS NULL)
    )
)
"""


class InvestmentCatalog:
    """In-memory DuckDB catalog of both investment dimensions.

    Unlike LedgerIndex/MarketData (common_dashboards/), this is not file-
    persisted across runs: rebuild() is a scan over already-parsed entries
    (cheap -- the expensive step, parsing, is already cached by LedgerIndex
    upstream of this), so there's no change-detection tier worth the
    complexity those two carry for their genuinely expensive parse step.
    Still backed by real DuckDB (not a plain dict) so the whole-portfolio
    consistency check has a natural SQL expression -- see
    verify_whole_portfolio_consistency().
    """

    def __init__(self) -> None:
        import duckdb

        self._con = duckdb.connect(":memory:")
        self._con.execute(DDL_INVESTMENT_CATALOG)

    def close(self) -> None:
        self._con.close()

    def __enter__(self) -> "InvestmentCatalog":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    @property
    def connection(self) -> Any:
        return self._con

    def _insert(self, rows: List[CatalogRow]) -> None:
        if not rows:
            return
        self._con.executemany(
            "INSERT INTO investment_catalog VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )

    def rebuild(
        self,
        entries: data.Entries,
        options_map: data.Options,
        investment_id_meta_key: str,
        start_date: Optional[Date] = None,
    ) -> None:
        """Populate the catalog from scratch (clears any prior rows first)."""
        self._con.execute("DELETE FROM investment_catalog")

        investment_accounts = set(find_investment_accounts(entries, options_map, start_date))
        excluded_currencies = get_excluded_currency_commodities(options_map)

        rows: List[CatalogRow] = []

        # --- account_asset dimension: always-complete elementary partition ---
        asset_currency_pairs: Set[Tuple[str, str]] = set()
        has_untagged = False
        for entry in data.filter_txns(entries):
            entry_is_tagged = has_investment_id_tag(entry, investment_id_meta_key)
            entry_touches_investment_account = False
            for posting in entry.postings:
                if not posting.units:
                    continue
                if posting.account not in investment_accounts:
                    continue
                if posting.units.currency in excluded_currencies:
                    continue
                asset_currency_pairs.add((posting.account, posting.units.currency))
                entry_touches_investment_account = True
            if entry_touches_investment_account and not entry_is_tagged:
                has_untagged = True

        for account, currency in asset_currency_pairs:
            key = compute_investment_key("account_asset", None, account, currency, EPISODE)
            rows.append(CatalogRow(key, "account_asset", None, account, currency, EPISODE))

        # --- investment_id dimension: independent optional label ---
        investment_ids = collect_all_investment_ids(entries, investment_id_meta_key)
        for inv_id in investment_ids:
            key = compute_investment_key("investment_id", inv_id, None, None, None)
            rows.append(CatalogRow(key, "investment_id", inv_id, None, None, None))

        # --- untagged residual: the NULL-tag bucket needed so the investment_id
        # dimension's whole-portfolio total (tags + residual) can be compared
        # against the account-asset dimension's total. Not surfaced as a
        # user-facing report Investment -- see verify_whole_portfolio_consistency().
        if has_untagged:
            key = compute_investment_key("untagged_residual", None, None, None, None)
            rows.append(CatalogRow(key, "untagged_residual", None, None, None, None))

        self._insert(rows)
        LOGGER.info(
            "Investment catalog rebuilt: %d account-asset, %d investment_id, "
            "%d untagged-residual row(s).",
            len(asset_currency_pairs), len(investment_ids), 1 if has_untagged else 0,
        )

    def account_asset_rows(self) -> List[CatalogRow]:
        return [
            CatalogRow(*r) for r in self._con.execute(
                "SELECT investment_key, kind, investment_id, account, asset, episode "
                "FROM investment_catalog WHERE kind = 'account_asset' ORDER BY account, asset"
            ).fetchall()
        ]

    def investment_id_rows(self) -> List[CatalogRow]:
        return [
            CatalogRow(*r) for r in self._con.execute(
                "SELECT investment_key, kind, investment_id, account, asset, episode "
                "FROM investment_catalog WHERE kind = 'investment_id' ORDER BY investment_id"
            ).fetchall()
        ]

    def has_untagged_residual(self) -> bool:
        row = self._con.execute(
            "SELECT 1 FROM investment_catalog WHERE kind = 'untagged_residual'"
        ).fetchone()
        return row is not None


def infer_asset_postings_for_tag(
    transactions: List[data.Transaction],
    cash_accounts: Set[str],
    dividend_accounts: Set[str],
    income_regexp: str,
    expenses_regexp: str,
) -> Set[Tuple[str, str]]:
    """Return the (account, currency) pairs that look like an investment_id-
    dimension investment's own tracked position(s): any account not already
    cash/dividend/income/expenses, on a posting carrying a cost (a
    position-changing posting -- the same "has a cost" signal investments.py
    already uses to distinguish Cat.OTHERASSET from Cat.OTHER).

    The single source of truth for "what does this tag actually track",
    shared by investments.py's process_account_entries() (derives the
    asset_accounts set threaded into categorize_accounts/categorize_entry,
    so a tag investment's own asset posting is recognized as Cat.ASSET
    instead of Cat.OTHERASSET) and configure.py (infers inv.currency for
    display -- or correctly leaves it blank for a genuinely multi-asset tag
    -- instead of a majority-vote over *all* of the tag's postings, which
    counts cash/fee postings too and can land on an excluded operating
    currency, silently dropping the whole investment from the config; a real
    bug found against production data, see refactor_history.md).
    """
    pairs: Set[Tuple[str, str]] = set()
    for entry in transactions:
        for posting in entry.postings:
            if posting.cost is None:
                continue
            account = posting.account
            if account in cash_accounts or account in dividend_accounts:
                continue
            if re.match(income_regexp, account) or re.match(expenses_regexp, account):
                continue
            if posting.units:
                pairs.add((account, posting.units.currency))
    return pairs


def find_suspicious_investment_id_reuse(
    entries: data.Entries,
    investment_id_meta_key: str,
) -> List[str]:
    """Flag investment_id tags that look like accidental reuse.

    Deliberately conservative: an earlier version of this flagged any tag
    spanning more than one currency, but that's a real, legitimate usage
    pattern here (confirmed) -- a single investment_id may deliberately
    cover more than one asset, same as it may deliberately cover
    cash-only transactions (e.g. a tax debit tag touching no asset at
    all). Neither "many currencies" nor "no asset postings" is a safe
    reuse signal on its own, so this is a no-op stub rather than a
    heuristic likely to cry wolf on real, legitimate ledger data.

    A real reuse check needs episode-boundary detection (a tag reused
    across two economically unrelated, fully-closed-then-reopened
    positions) -- deferred along with episode detection itself, see
    REFACTOR_ROADMAP.md. Kept as a named hook (called from configure.py)
    so wiring it in later is a one-function change, not a new call site.
    """
    return []


def verify_whole_portfolio_consistency(
    entries: data.Entries,
    dcontext: Any,
    config: Any,  # beangrow.config_pb2.Config
    end_date: Date,
    output_dir: str,
    reporting_config: Optional[Any] = None,
) -> Dict[str, Any]:
    """The real assertion behind "whole portfolio is computable either way."

    Runs the standard extract() pipeline once (both dimensions' Investments
    already coexist in `config.investments.investment`, distinguished the
    same way configure.py and explorer_registry.py distinguish them: an
    account-asset-dimension Investment always has asset_account set, an
    investment_id-dimension one never does), then sums cash flows per
    currency two ways:
      - account_asset_total: every account-asset Investment's cash flows
        (the always-complete elementary partition -- covers every posting).
      - investment_id_total: every investment_id Investment's cash flows,
        plus the untagged residual -- account-asset cash flows whose source
        transaction carries no investment_id tag at all (the NULL-tag
        bucket described in REFACTOR_ROADMAP.md).
    The two totals should match exactly, per currency. Returns a dict with
    both breakdowns and any mismatches found -- callers decide whether to
    assert on it (kept a plain data return, not a raise, so this is usable
    both as a hard test and as an inspectable debug report).
    """
    from beangrow import investments as investments_mod
    from beangrow.config_new import ReportingConfig

    investment_id_meta_key = (reporting_config or ReportingConfig()).schema.investment_id_meta_key

    account_data_map = investments_mod.extract(
        entries, dcontext, config, end_date, False, output_dir, reporting_config,
    )

    account_asset_by_currency: Dict[str, Decimal] = collections.defaultdict(Decimal)
    residual_by_currency: Dict[str, Decimal] = collections.defaultdict(Decimal)
    investment_id_by_currency: Dict[str, Decimal] = collections.defaultdict(Decimal)

    for inv in config.investments.investment:
        account_data = account_data_map.get(inv.id)
        if account_data is None:
            continue
        if inv.asset_account:
            # account-asset dimension
            for cf in account_data.cash_flows:
                account_asset_by_currency[cf.amount.currency] += cf.amount.number
                tagged = cf.transaction is not None and has_investment_id_tag(
                    cf.transaction, investment_id_meta_key,
                )
                if not tagged:
                    residual_by_currency[cf.amount.currency] += cf.amount.number
        else:
            # investment_id dimension
            for cf in account_data.cash_flows:
                investment_id_by_currency[cf.amount.currency] += cf.amount.number

    investment_id_dimension_by_currency: Dict[str, Decimal] = collections.defaultdict(Decimal)
    for currency, amount in investment_id_by_currency.items():
        investment_id_dimension_by_currency[currency] += amount
    for currency, amount in residual_by_currency.items():
        investment_id_dimension_by_currency[currency] += amount

    currencies = set(account_asset_by_currency) | set(investment_id_dimension_by_currency)
    mismatches: Dict[str, Tuple[Decimal, Decimal]] = {}
    for currency in currencies:
        a = account_asset_by_currency.get(currency, Decimal(0))
        b = investment_id_dimension_by_currency.get(currency, Decimal(0))
        if a != b:
            mismatches[currency] = (a, b)

    result = {
        "account_asset_by_currency": dict(account_asset_by_currency),
        "investment_id_by_currency": dict(investment_id_by_currency),
        "residual_by_currency": dict(residual_by_currency),
        "investment_id_dimension_by_currency": dict(investment_id_dimension_by_currency),
        "mismatches": mismatches,
        "consistent": not mismatches,
    }
    if mismatches:
        LOGGER.warning("Whole-portfolio consistency check FAILED: %s", mismatches)
    else:
        LOGGER.info("Whole-portfolio consistency check passed for currencies: %s", sorted(currencies))
    return result
