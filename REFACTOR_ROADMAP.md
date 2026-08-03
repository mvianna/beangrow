# Beangrow Refactor Roadmap

## Purpose

This document defines the refactoring roadmap for Beangrow after the current round of changes.

The goal is **not** to optimize for maximum speed first. The priority order is:

1. Preserve and quickly restore **usable reports**
2. Reduce breakage risk during refactor
3. Improve conceptual clarity
4. Create a safer architecture for future features
5. Optimize performance only after correctness and stability are protected

This roadmap reflects the alternative architecture discussed in chat:
- keep the core idea that returns are computed from cashflows
- move away from the current over-centrality of `groups`
- evolve toward a reusable analytical first layer derived from the ledger
- separate:
  - ledger-derived facts
  - investments
  - report specifications

---

## Current State Summary

### What remains valuable from original Beangrow
- cashflow-centered returns model
- existing return metrics and rendering pipeline
- Beancount integration
- useful debugging outputs
- pragmatic extraction logic already tested on real ledgers

### What is no longer a good long-term fit
- original assumption of one commodity per leaf account
- strong coupling between account and investment identity
- `group` as the main aggregation abstraction
- direct ledger-to-report pipeline as the dominant flow
- weak transaction signature model for complex instruments

### Current known constraints
- mixed-currency consolidation is currently blocked intentionally until a reliable conversion mechanism exists
- inferred investment IDs are now unique
- report names are still not guaranteed to be unique
- explicit cashflow handlers are currently secondary; normal execution still uses the general extraction path
- usable HTML reports already exist and must not be sacrificed during refactor

---

## Guiding Principles

### Principle 1: Preserve report usability during refactor
At every phase, the project should retain a path to generating usable HTML reports for at least:
- single-investment reports
- simple single-currency aggregate reports
- targeted filtered reports

### Principle 2: Prefer additive migration over big-bang rewrite
The refactor should proceed by introducing new components beside the old ones, then progressively switching execution paths.

### Principle 3: Refactor by return-treatment semantics
Transaction classification should distinguish only cases that require different cashflow extraction logic, not every accounting shape.

### Principle 4: Keep the ledger as source of truth
The Beancount ledger remains canonical. Any new data layer is derived and rebuildable.

### Principle 5: Optimize after correctness
Performance work should follow architectural stabilization and correctness checks, not precede them.

---

## Target Architecture

## Layer 1: Analytical Ledger Index
A derived, query-oriented data layer built from the Beancount ledger.

### Purpose
- perform expensive reusable work once
- avoid repeated ledger scanning for every report
- provide indexed access to ledger-derived facts

### It should contain
- normalized transactions and postings
- stable IDs for transactions/postings/events
- investment attribution links
- posting and event categorizations
- cashflow atoms
- position-change atoms
- references to original ledger entries
- indexes by investment, date, currency, metadata, underlying, asset class

### It should not contain
- final pre-rendered reports
- precomputed IRRs for every possible grouping
- presentation-layer artifacts as first-class data

### Technology decision
This layer may begin as Python objects plus cached files.
Persistence technology should be decided later.
Candidates:
- SQLite
- DuckDB
- Parquet + metadata cache

At the roadmap level, the important decision is architectural, not technological.

## Layer 2: Investments
Investments become the canonical computational entities.

### Investment types
- `AtomicInvestment`: directly backed by ledger attribution rules
- `DerivedInvestment`: additive composition of atomic investments

### Important rule
Derived investments are allowed to express additive composition only.
No non-additive operator is planned unless a future need appears.

### Design session 2026-07-31: what an atomic investment actually is

**Implemented 2026-07-31** (see `refactor_history.md`): `beangrow/investment_resolution.py` (new) plus rewrites of `configure.py`'s `infer_configuration()` and `investments.py`'s `categorize_accounts`/`categorize_entry`/`process_account_entries`. What follows is the design discussion this was built from, kept for the reasoning. Two things the implementation found that weren't anticipated during design:

- **The investment_id dimension was never actually exercised end-to-end before** -- neither the production ledger nor the example ledger has ever had a real `investment_id`-tagged transaction, so this whole dimension was dormant code. A synthetic ledger test (not checked in; see `refactor_history.md`) surfaced two real, previously-latent bugs the design session didn't anticipate: (a) `categorize_entry` recognized a tagged investment's own asset posting only via `posting.account == investment.asset_account`, and a tag-based `Investment` never has `asset_account` set (by design -- it can span more than one asset), so the tracked position was miscategorized as `Cat.OTHERASSET` and produced a spurious offsetting cash flow that silently netted the real outflow/inflow to ~0; (b) `process_account_entries`'s final `open_close_map[account]` lookup raised `KeyError` outright for any `asset_account`-less investment. Both fixed: `process_account_entries` now infers a tag investment's own asset account(s) from its matched transactions' cost-bearing postings (excluding whatever's already classified cash/dividend/income/expenses), threaded into `categorize_accounts`/`categorize_entry` as an additional `asset_accounts` set (no currency restriction, unlike `investment.asset_account` -- confirmed a single tag may legitimately span more than one asset); `open`/`close` are `None` for these (every downstream consumer already null-guards on that).
- **The two-Investment-collections split has a real consequence one layer up, for any code that lumps `AccountData` together outside of `configure.py`'s own `Group`s**: `explorer_registry.py`'s `group_by_asset`/`group_by_whole_portfolio` grouping functions (used by the NiceGUI returns explorer, which never goes through `reports.py`'s `Group` machinery) would have silently mixed both dimensions again. Fixed the same way `configure.py`'s `Group`s are kept separate: both now exclude `AccountData` from the other dimension (discriminated by `bool(account_data.account)`, since only account-asset-dimension rows have that set), and `group_by_investment_id` now excludes account-asset rows too, for symmetry.

Extended discussion, not yet implemented at the time of writing. Recorded here so the reasoning survives without re-deriving it.

**An atomic investment is a set of postings, not a set of transactions.** A single transaction can legitimately have postings belonging to different investments (this repo's own ledger granularity — one beancount transaction per broker-statement/contract-note line item — makes this a real, not hypothetical, shape). `AtomicInvestment` must be defined and computed at posting grain.

**Corrected 2026-07-31 (superseding an earlier version of this section that used a precedence rule — wrong, see below): two independent, parallel dimensions over one cash-flow fact layer, not two competing partitions.**

- **`(account, asset, episode)` is the one true elementary partition.** Always populated — `account`/`asset` are intrinsic properties of every posting — so every posting has exactly one home in it, unconditionally. Sum of all `(account, asset, episode)` investments always equals the whole portfolio, with no exceptions to reason about.
- **`investment_id` is a second, independent, optional label on the same postings/cash-flow rows** — present when a transaction is tagged, absent otherwise — used as an alternative reporting lens, never as a replacement for the first. A posting is simultaneously part of its `(account, asset, episode)` investment *and*, if tagged, part of its `investment_id` investment — both true, neither excludes the other.
- **Do not use precedence.** An earlier version of this plan had "identified wins, account-asset applies only when untagged" — wrong, because it would silently remove a tagged posting from its account-asset home, permanently foreclosing any future question shaped like "total return on all PETR4 in this account, regardless of which tagged sub-strategy." The whole point of a granular fact layer is not knowing every future reporting need in advance; precedence throws that away for anything tagged.
- **The only real rule: never sum across both dimensions in the same aggregate.** "Whole portfolio" is computable *either* way — sum over every `(account, asset, episode)` investment, **or** sum over every distinct `investment_id` value plus the untagged (`NULL`-tag) residual bucket (the identified/non-identified split from the earlier partition discussion, still valid on its own) — but never both added together in one total, since that double-counts whatever is tagged. The two totals computed independently should agree exactly; that agreement is a natural, cheap consistency check worth actually implementing as a test, not just a proof obligation.
- Further dimensions ("etc.", e.g. sector, strategy) fit this same shape — another optional label column, another independent group-by lens, summed on its own, never mixed with the others in one aggregate.

**Account-asset needs to become account-asset-*episode***, i.e. `(account, asset, contiguous holding period)`, not just `(account, asset)`. Two motivating problems, found to be largely the same problem:
- **Option ticker namesakes**: B3 option ticker strings can be reused across years for an unrelated contract. Raw `(account, asset)` matching would wrongly merge two economically unrelated contracts that happen to share a ticker string.
- **Position reopening**: buy → fully sell → buy again, later and unrelated, should be two separate investments, not one continuous series.
- These aren't independent: a ticker string can only be reused after the earlier position fully closed (went to zero), so episode-boundary detection (a new episode starts when a `(account, asset)`'s running balance returns to zero and later moves away again) incidentally catches the namesake case too, as a special case of reopening — not a guaranteed fix (an exercise/assignment event might not cleanly zero out the way a plain sale does), but not a second, independent mechanism either.
- This requires a genuinely chronological, stateful balance walk as part of the partition-*defining* logic itself — not the existing `compute_balance_at()`, which only runs *after* investment membership is already resolved, on an already-built `AccountData`. See `persistence_layering.md`'s new running-balance conclusion for where this computation should actually live.

**A third, related but distinct case, found 2026-08-02 via the explore_returns.py `asset_account` grouping dimension: a single position transferred *between accounts* (e.g. Tesouro Direto/CDB custody moved Clear → Xp) fragments into two incomplete stories under an account-scoped view**, even though `asset`/`whole_portfolio` (which merge every account sharing a ticker) already see it correctly. Two sub-problems, found and fixed separately this pass, both **narrow, immediate fixes — not the general reattribution described below**:
- `categorize_entry` was treating the *other side* of a same-transaction, same-currency, cross-account posting (the unambiguous signature of a transfer) as `Cat.OTHERASSET`, generating a phantom cash flow with no real money behind it. Fixed: recognized as `Cat.OTHER` (silent) instead — a posting of *this investment's own currency* on a *different account* within the same transaction is essentially certain to be a transfer's other leg, not a genuinely different "other asset" consideration. Previously invisible because `asset`/`whole_portfolio` always summed both sides together, where the phantom flows exactly canceled; `asset_account` was the first view to isolate one side and expose it.
- Once the phantom flow was gone, the *receiving* account's own view of a wholly-transferred-in-then-redeemed position could still end up with every real cash flow landing on the exact same date (its own books have no entry cost, only the eventual exit) — mathematically undefined for IRR/Dietz, but was returning a believable-looking clamped/degenerate number instead of an honest "can't compute." Fixed with a general guard (`compute_irr`/`compute_dietz` now return the existing `0.0` "undefined" sentinel whenever all of a group's flows share one date) — not specific to transfers, catches this shape of degeneracy however it arises.

**The general case — reattributing a transferred position's *complete* lifecycle (purchase → transfer(s) → eventual redemption) to a single canonical account under `asset_account` grouping — is deferred, not built.** This is really the *account* dimension of the same episode-boundary problem above (a chronological balance walk, not a link-following one: checked, and this ledger's actual transfer transactions carry no `^link` connecting the purchase/transfer/redemption chain — the existing `^resgate-*` links only connect a redemption to its same-day tax entry). Two things worth remembering when this gets built:
- **Architectural hint, not a shortcut**: the *consumption* pattern `extract_transactions_for_account`'s existing link-following already implements — "once a transaction is part of an investment's set, transitively pull in whatever else is connected to it, regardless of which account those other transactions touch" — is structurally the right shape for consuming a transfer chain too, once one is identified (by balance continuity, not real `^links`). The link-following code itself doesn't need duplicating; what's missing is the *identification* step (synthetic linking via balance-walk-detected transfers) feeding into it.
- **Real correctness trap, not a detail**: today, link-following is strictly *additive* on top of each investment's own independent account+currency match — every sibling account-asset investment matches its own local transactions regardless of what any other investment does. Naively pointing a "follow the transfer chain" mechanism at that same additive model would make *both* the original and the latest account's investments independently pull in the *same* full chain (each still finds its own leg directly, then follows the chain to the rest) — silently reintroducing exactly the double-counting this whole refactor exists to eliminate. Whatever mechanism ends up threading a transfer chain together must make matching *mutually exclusive* across sibling account-asset investments for the transactions in that chain (each transaction belongs to exactly one of them), not just additive.

**Design principle, requested 2026-08-02 directly off the transfer-fix work above: `0` must mean *zero*, never *undefined/not applicable* — the two were conflated throughout `returns.py` and the explorer, and a user had no way to tell which one they were looking at. Implemented 2026-08-02, same day (see `refactor_history.md` entry 17).** `compute_irr()`/`compute_dietz()`'s every "can't compute" branch (too few flows, no sign mix, the same-date guard, `average_capital` ~ 0, `fsolve` non-convergence) — plus `compute_returns()`'s own "no flows at all" case — now returns `None` instead of `0.0`; `Returns.total`/`.exdiv`/`.div` are `Optional[float]`; `explore_returns.py`'s `format_value()` renders `None` as `"-"` (changed from a blank `""`, which was too easy to overlook/confuse with an unloaded cell) — extending the exact precedent `col_last_date`'s `"---"` and `col_share`/`col_return_total`'s pre-existing `None` already established, additive, not a rearchitecture. `reports.py`'s static HTML path needed two real fixes to stay crash-safe once `None` could actually reach it: `render_table()` was one `isinstance(value, float)` check away from printing the literal string `"None"` into a report; `plot_flows()`'s cumulative-value curve computed `(1 + returns_rate) ** (1/365)` directly off the IRR and would have raised `TypeError` outright — fixed by skipping that one plot instead (reusing the same "`cumvalue` key just isn't in the dict" pattern the "zero flows" case already relied on) rather than inventing a fake 0%-growth fallback. A short reason string alongside the sentinel (e.g. "no price data", "same-date flows only", "insufficient capital") would be more informative than a bare dash, but wasn't built — deferred, see below for the harder problem it's really needed for.
- **A harder, related sub-case, not solved by the sentinel change alone**: a return can also be *genuinely computed* as exactly `0.0` for a *misleading* reason rather than a mathematically undefined one — e.g. `ALPHABET`'s 0.00% IRR (confirmed correct behavior in a user Q&A this session): the position has no `price` directive at all, so beancount's own valuation falls back to cost, making "today's value" mechanically equal "what was paid." This isn't caught by any of the guards above (the computation *does* succeed, cleanly, at exactly zero) — flagging it needs the *valuation* layer (whether every relevant price came from a real price observation vs. a cost fallback) to surface that fact upward, which `_value_balance`/`Pricer` don't currently expose to callers at all. Related to (and would piggyback on) the still-unwired `market_data.py.get_price()` price-completeness work already named elsewhere in this doc.
- **The chart has the same ambiguity in curve form, not just the table**: `compute_indexed_returns()`'s checkpoint loop simply carries the index forward unchanged whenever `_value_balance()` can't determine a value at some date — visually indistinguishable from "genuinely flat, no price movement" on the rendered line. A real fix likely means gapping or dash-styling the segment of the curve covering an "unknown" stretch rather than drawing it solid, which needs the same underlying valuation-confidence signal as the table fix above.

**Cash-flow derivation gap, found by tracing `produce_cash_flows_general()` (`investments.py:658-693`)**: only `Cat.CASH`, `Cat.OTHERASSET`, and `Cat.ASSET`-with-dividend postings generate a `CashFlow`; `Cat.EXPENSES` never does. This is *correct* for a transaction fully owned by one investment — the CASH posting's own weight is already net of the expense, so the EXPENSES posting is purely an informational label, not a second source of return-relevant amount. It *breaks* for a transaction whose cash/settlement posting is shared across investments (e.g. one statement-recorded tax debit split, via posting-level `investment_id` tags, across the several trades it relates to) — filtered to one investment's own postings, there's no CASH posting left to derive from, and nothing currently derives a flow from a standalone tagged EXPENSES posting either.

**Corrected fix, superseding the "teach EXPENSES a new rule" idea above**: `investments.py`'s option-exercise splitter (`_split_exercise_transaction`, `:274`) already solves *this exact* shared-settlement-posting problem, for its one current special case, without ever relying on `EXPENSES`/`INCOME` postings generating a flow — verified by reading it in full. For each leg, it sums the weight of everything assigned to that leg (`_sum_leg_weights`, `:192`), synthesizes a brand-new `Cat.CASH` posting sized to net that leg out exactly (`_create_synthetic_cash_posting`, `:230`), and verifies the synthetic amounts reconcile to the original single settlement posting (`:488`) before proceeding — bailing out and leaving the transaction unsplit if they don't. Each resulting split transaction therefore has exactly one real `CASH` posting, already correctly netted, which the *existing, unmodified* `produce_cash_flows_general` handles with no new rule needed. The tax-debit case (and any other shared-cash-posting case) should generalize *this* pattern — synthesize a correctly-sized, reconciliation-checked `CASH` posting per investment from its tagged share of the shared postings — rather than adding a new EXPENSES-flow-generating rule to `produce_cash_flows_general`. Confirmed clean: exercise splitting itself does **not** have the gap described above; it was solved once already, just not yet generalized past option exercises.

**Real gap actually confirmed in exercise splitting, distinct from the above**: cost splitting between the option and underlying legs is *not* proportional — `split_mode` (`:452`) is either `"option"` or `"underlying"`, and whichever is chosen, *all* expense postings on the transaction go wholesale to that one leg. A `"proportional"` mode is referenced in the same function but is an explicit stub (`_log_unsplittable_exercise(entry, "split_mode='proportional' is not implemented yet"); return None`). Needed later if costs should genuinely be divided between the two legs rather than assigned entirely to one. Income, by contrast, is already handled correctly today — income postings route to whichever leg their own account matches (`matching.account_patterns.income_option`/`income_underlying`, `:307-324`), a real per-posting split, not wholesale.

**`market_data.py`'s `get_price()` needs wiring into whatever books an exercise, for the underlying's screen price on the exercise date.** Confirmed: `_posting_weight_for_leg`'s option branch (`:170`) requires the option posting's own `price` annotation to already be set (`raise ValueError("Option posting is missing a price annotation.")` if absent) — and since an exercise isn't a market sale, nothing establishes that price automatically. Today it's looked up by hand and, confirmed, used to derive the option leg's intrinsic value (screen price − strike, or similar) before the ledger entry is even written. `common_dashboards/market_data.py`'s `get_price(ticker, exercise_date, tolerance_days=...)` (`persistence_layering.md` Conclusion 8) is a direct fit for automating this lookup — this is a market-data need, not a ledger-state one, a third category alongside the running-balance need (Conclusion 10) and the balance-aware entry-templating need above. Not yet decided which process should own the wiring (wherever exercise transactions actually get entered today, which may or may not be `pipeline_driver_ai.py` specifically — not yet confirmed) — flagged as the next concrete step now that reliable beangrow returns depend on it.

**`investment_id` stays purely transaction-level metadata — no posting-level tag override needed.** (Corrects an earlier version of this section that proposed teaching `is_direct_match` to read `posting.meta`.) Since a posting whose settlement is shared gets resolved by *synthesizing separate transactions* (generalizing the exercise-splitter, below), by the time extraction runs no transaction is ever partially tagged — `extract_transactions_for_account`'s existing `entry.meta.get(investment_id_meta_key)` (`investments.py:866`) is sufficient as-is.

**Preferred mechanism for a posting whose amount must be split across several `(account, asset, episode)` investments** (e.g. the tax-debit case, or any shared settlement posting): multiple postings within *one* source transaction, split into separate synthesized transactions the same way `_split_exercise_transaction` already does — sum weights per target, synthesize a reconciliation-checked `CASH` posting per target, verify the split sums back to the original. This resolves *account-asset-episode* attribution, which is unavoidable regardless of tagging (a shared cash posting's economic effect has to land somewhere concrete either way). `investment_id` tagging, if wanted at all, is then just an ordinary transaction-level tag applied to whichever of the resulting synthesized transactions it belongs to — a separate, optional, later step, not part of resolving the split itself. Splitting happens at ledger-entry time (the same discipline already used for contract-note lump-sum costs, `pipeline_driver_ai.py`'s `lumps_and_splits_txn_costs()`) when the entry process has visibility into the correct allocation; if a source document is genuinely opaque about which trades a charge covers, this doesn't apply and needs separate treatment.

**Investment identity as a tuple, not a synthesized string** — this describes the *catalog* of named investments (rows of either kind), not the fact-level cash-flow data: `(investment_id, asset, account, episode)`, nullable per kind (an identified-investment row has only `investment_id` populated; an account-asset-episode row has the other three, never `investment_id`). One catalog table, a `CHECK` forbidding all-null, one index on `investment_id` and one on `(account, asset, episode)` — not two physical tables (queries/filters go through one or the other, never need both at once, so two indexes on one table give the same performance two tables would, without forcing every downstream consumer to know which table to join). A derived surrogate key (content-hash of the canonical non-null tuple, the same technique as `ledger_index.py`'s `compute_txn_id`) is still worth having as the practical join column *other* tables use to reference "which investment" — not for Python dict keys or DuckDB queries, which handle composite/tuple keys natively, but specifically so referencing tables (cash flows) don't have to repeat 3-4 columns as a composite foreign key everywhere. Given the dual-dimension correction above, **the cash-flow fact table needs two such reference columns, not one** — an always-populated `account_asset_episode_key` and an optional `investment_id_key` — since a single cash-flow row can belong to both catalogs' entries simultaneously. Replaces `configure.py`'s current `generate_unique_inferred_id()` (`{ticker}_{first_txn_date}_{NN}`), unstable because "first transaction date" can shift when an earlier transaction is added or backdated. Open question carried over: should `episode`'s boundary date be *derived* (still shift-prone, one level removed) or *declared*? Only the latter fully removes the instability — not blocking for the MVP, where `episode` is a constant.

**Purpose of the account-asset (auto) kind**: so return calculation doesn't require tagging every transaction with metadata — the always-available default, with `investment_id` as an optional, additional, non-exclusive label on top, not a competing claim on the same posting.

**Elementary vs. composite/group investments**: the distinction is already correctly implemented for *composition* — `reports.py`'s `Group` handling and `explorer_registry.py`'s `GroupRow` already lump already-extracted elementary `AccountData.cash_flows` (`returns.truncate_and_merge_cash_flows()` over a list of `AccountData`) rather than re-extracting from the ledger per group. The double-counting risk is one level down, and it's about aggregation scope, not extraction: `configure.py`'s `infer_configuration()` puts candidates from both dimensions into one flat `investments_config.investment` list, and its "whole portfolio" `Group` sums *every* entry in that list — mixing both dimensions in one sum is exactly the double-counting case flagged above. Fix: keep the account-asset-episode catalog and the investment_id catalog as two separate collections; "whole portfolio" and any other additive Layer 2 composition sums within one collection only, never both.

**Related, further-out needs surfaced by the same discussion, not yet scoped**: average-cost (not FIFO) capital-gains calculation for Brazilian tax law, which also needs balance/inventory awareness; and the ledger-entry pipeline (`pipeline_driver_ai.py`) separately benefiting from balance/inventory awareness to select the correct transaction template for complex entries (opening vs. adding-to vs. reducing a position take different shapes) — a different consumer of the same underlying running-balance capability described in `persistence_layering.md`, not a second one to build.

**Suspicious investment_id reuse validation, corrected during implementation**: the first cut of `investment_resolution.find_suspicious_investment_id_reuse()` flagged any tag spanning more than one currency as likely accidental reuse. Wrong — confirmed a single `investment_id` may deliberately cover more than one asset (that's exactly why `asset` stays unset/unrestricted for this dimension, see above), the same way a tag may deliberately cover only cash postings (e.g. a shared tax-debit tag touching no asset at all). Neither "many currencies" nor "no asset postings" is a safe reuse signal on its own with real data confirmed to use both patterns legitimately, so the function is currently a documented no-op stub rather than a heuristic guaranteed to cry wolf. A real reuse check needs episode-boundary detection (flagging a tag reused across two economically unrelated, fully-closed-then-reopened positions) — deferred along with episode detection itself.

**The whole-portfolio consistency check (`investment_resolution.verify_whole_portfolio_consistency()`) is implemented and passes against both the example ledger and the production ledger.** Initially only exercised in the degenerate all-untagged case (see above); **now also verified against real tag/account-asset overlap** (2026-08-02, once the user set `schema.investment_id_meta_key = "operacao"` and tagged real transactions): BRL -82,807.01 both ways, USD 3,500.00 both ways, on the real ledger with 4 real tags + the untagged residual. That same investigation found and fixed two further real bugs the first pass's synthetic-only testing hadn't caught — see `refactor_history.md` entry 12: (1) tag-dimension currency inference was a majority vote over *every* posting (cash/fees included), which regularly landed on an excluded operating currency and silently dropped the whole investment — fixed via `infer_asset_postings_for_tag()`, now the one shared source of truth for "what does this tag actually track," used by both `configure.py` (currency display) and `investments.py` (asset categorization); (2) an empty-string tag value (`operacao: ""`, a template default in this ledger) was being treated as a real, distinct tag id — fixed via `has_investment_id_tag()`, a truthy check used everywhere "is this transaction tagged" is decided. The untagged residual is also no longer report-invisible: `investments.build_untagged_residual_account_data()` synthesizes a real `"not_set"` `AccountData` (by filtering the account-asset dimension's own already-extracted results, not a third extraction pass) wired into both `extract()` (so the NiceGUI explorer's `investment_id` grouping shows it automatically) and `configure.py`'s `whole_portfolio_by_investment_id` `Group` (so the static HTML report includes it too).

## Layer 3: Reports
Reports replace the current practical role of groups.

### Report meaning
A report is not just a visual template.
A report is a declarative specification of:
- selection scope
- computation request
- presentation

### Report should include
- subject or selection rule
- reporting currency
- date range / interval presets
- metrics to compute
- visuals to render
- mixed-currency policy

### Report config format
The intended long-term user-facing configuration format is TOML.

---

## Terminology Decisions

### Investment
A financial object whose returns can be computed from attributed cashflows and valuations.

### Atomic investment
An investment directly extracted from the ledger.

### Derived investment
An additive combination of atomic investments.

### Report
A declarative request for analysis and rendering.

### Group
This term should be progressively deprecated.
During migration it may remain for backward compatibility only.

---

## What Must Be Protected During Refactor

The following capabilities must remain available or be re-established quickly after each phase:

- auto-inference from ledger when no manual config is supplied
- targeted report generation by name/filter
- HTML report generation
- single-currency returns calculation
- debug visibility into generated cashflows
- ability to inspect per-investment extracted transactions

The following files are currently strategically important and should not be destabilized casually:
- `beangrow/compute_returns.py`
- `beangrow/investments.py`
- `beangrow/returns.py`
- `beangrow/reports.py`
- `beangrow/configure.py`

---

## Immediate Open Issues To Carry Forward

### 1. Report names are not guaranteed unique
This is currently risky because report names are also output paths and external identifiers.

### 2. Mixed-currency conversion is not implemented
Current placeholder behavior is acceptable only as an interim safeguard.

### 3. Explicit schema/handler path is not the main runtime path
This creates tension between the conceptual model and operational behavior.

### 4. Transaction signatures are too coarse for long-term complex instrument support
Especially for option exercises and related lifecycle events.

### 5. Group semantics are weak
Groups currently act mostly as additive report wrappers.

---

## Refactor Strategy

The strategy is a **secure phased refactor**, not a rewrite-from-zero.

Each phase must satisfy:
- clear objective
- minimal interface breakage
- explicit success criteria
- rollback-friendly scope

---

## Phase 0: Stabilization Baseline

### Objective
Create a safe baseline before any deeper architectural work.

### Deliverables
- freeze a known-good report path for current HTML reports
- document current command-line behaviors
- create a representative regression ledger set
- define a small acceptance set of reports that must keep working

### Required acceptance reports
At minimum:
- one single-investment single-currency report
- one by-ticker report
- one by-underlying report
- one metadata-driven report
- one whole-portfolio report that is expected to be blocked for mixed currency with a clear message

### Tests/checks
- smoke test for `compute_returns`
- smoke test for `configure`
- verification that current mixed-currency blocking remains informative, not crashing
- verification that inferred IDs remain unique

### Exit criteria
- a stable “known-good” reference output set exists
- manual and automated validation targets are defined

---

## Phase 1: Formalize Cashflow Semantics

### Objective
Define the return-treatment classes explicitly.

### Rationale
Schemas should distinguish different ways of calculating returns, not all possible transaction shapes.

### Deliverables
- a written list of return-treatment schemas
- mapping from schema to cashflow extraction rule
- clear documentation of which current transactions fall into which schema
- identify which current handlers are trustworthy and which are provisional

### Likely initial schema families
- no external flow
- regular cash buy/sell
- cash dividend
- reinvested dividend
- internal asset exchange
- option exercise / assignment
- basis adjustment / stock split / internal accounting adjustment
- fee-only or internal expense adjustment
- mixed-currency flow case

### Exit criteria
- there is a project-approved schema list
- option exercise booking standard is captured in this schema model

---

## Phase 2: Strengthen Transaction Recognition

### Objective
Replace or augment the current coarse signature system.

### Rationale
Current signatures are only category-set based, which is too weak for complex cases.

### Deliverables
- define a richer recognizer for schema detection
- preserve backward compatibility where possible
- separate:
  - recognizer logic
  - cashflow extraction logic

### Recognizer may use
- category presence
- counts of postings per category
- asset vs other-asset roles
- specific account roles
- metadata markers
- option vs underlying distinctions when available

### Important constraint
This phase is not about covering every accounting pattern.
It is only about reliably separating return-treatment classes.

### Exit criteria
- option exercise schema can be recognized reliably under the agreed booking standard
- recognizer decisions are inspectable/debuggable

---

## Phase 3: Make Explicit Extraction a First-Class Path

### Objective
Promote explicit schema-based cashflow extraction from debug/check mode into a supported execution path.

### Deliverables
- ability to run extraction in explicit mode as a primary mode
- side-by-side comparison harness between current general extraction and explicit extraction
- clear configuration switch for selecting extraction mode

### Migration policy
Initially:
- keep general path as default
- allow explicit path for selected schema families
- compare outputs for confidence building

Later:
- move schema families one by one to explicit-primary

### Exit criteria
- at least the simple schemas and one complex schema family run through explicit extraction successfully
- report usability is preserved

---

## Phase 4: Introduce the Analytical Ledger Index MVP

### Objective
Create the first reusable intermediary data layer.

### Scope
Do not attempt a full database design immediately.
Start with the minimal useful reusable structure.

### MVP contents
- normalized ledger event records
- investment attribution records
- extracted cashflow atoms
- transaction references
- date-sorted indexes per atomic investment

### Must not include yet
- full persistence abstraction
- full report engine rewrite
- precomputation of every possible report

### Why this phase matters
This is the architectural pivot that removes repeated ledger work while keeping report production intact.

### Exit criteria
- at least one existing report path can be fed from the new intermediary layer
- extraction from ledger is no longer duplicated for that path

---

## Phase 5: Separate Investments from Reports

### Objective
Reframe the model so investments are canonical computational entities and reports are declarative views/specifications.

### Deliverables
- explicit support for:
  - atomic investments
  - derived investments
- draft TOML `ReportSpec`
- begin deprecating the conceptual centrality of `Group`

### Backward compatibility
- protobuf config may remain supported temporarily
- auto-generated legacy groups may continue to exist during migration
- new code should start targeting report-spec abstractions

### Exit criteria
- at least one report is generated from a report-spec style abstraction
- derived additive investment behavior is defined and tested

---

## Phase 6: Unique Report Identity and Safer Naming

### Objective
Decouple report identity from filesystem display name.

### Deliverables
- stable internal report ID
- human-readable title
- safe output path generation
- deduplication rules for repeated names

### Why now
This is important but not phase 0 critical, because usable reports take priority over naming elegance.

### Exit criteria
- no report collision can silently overwrite another
- filtering can work by stable ID and/or title pattern

---

## Phase 7: Mixed-Currency Design and Controlled Introduction

### Objective
Replace the current placeholder block with a principled design.

### Deliverables
- define per-investment cost-currency policy
- define report-level target-currency policy
- implement real conversion function replacing current placeholder
- specify which conversions are allowed and with what price requirements

### Interim rule
Until this phase is complete:
- mixed-currency reports may remain blocked
- blocking must be explicit and informative

### Exit criteria
- at least one mixed-currency report path computes correctly under the agreed conversion policy

---

## Phase 8: Persistence and Performance Work

### Objective
Only after correctness and architecture are stabilized, improve speed and caching.

### Possible work
- persisted analytical store
- selective incremental rebuilds
- lazy report materialization
- caching of reusable intermediate series
- price-query optimization
- concurrency review

### Important note
This phase is intentionally late.
Performance is important, but not at the cost of destabilizing report usability.

---

## Configuration Direction

## Near term
Continue supporting current protobuf-driven execution so current reports remain available.

## Medium term
Expand TOML as the user-facing configuration layer for:
- reporting settings
- metadata group definitions
- future report specifications

## Long term
TOML should declaratively express:
- report scope
- filters
- currency
- date logic
- metrics
- visual components

TOML should not contain:
- arbitrary Python logic
- procedural transaction-handling code

---

## Testing and Validation Strategy

## Regression philosophy
Every important refactor phase must compare against known-good outputs.

## Required validation layers
- unit tests for recognizer and extraction rules
- ledger-level integration tests
- report-generation smoke tests
- targeted golden-output comparisons where practical
- manual inspection of selected cashflow tables and charts

## Minimum regression ledger set
The project should maintain ledgers or ledger slices covering:
- simple buy/sell
- dividends
- reinvested dividends
- asset exchange
- fixed income
- option lifecycle, especially exercise
- mixed-currency case
- multi-investment shared-account case

---

## Recommended Order Of Work

1. Stabilization baseline
2. Formalize return-treatment schemas
3. Strengthen recognizer logic
4. Make explicit extraction a first-class supported path
5. Introduce analytical ledger index MVP
6. Separate investments from reports
7. Solve report identity/naming cleanly
8. Design and implement mixed-currency conversion
9. Optimize persistence and performance

This order prioritizes:
- safety
- continuity of usable reports
- conceptual clarity
- controlled migration

It intentionally does **not** prioritize performance first.

---

## Non-Goals For The Next Stages

The following should not be treated as immediate priorities:
- maximum throughput for whole-portfolio precomputation
- exhaustive support for every conceivable transaction form
- UI redesign
- replacement of all legacy config paths at once
- premature database technology lock-in

---

## Immediate Next Deliverables After This Roadmap

### Deliverable A
Approve the return-treatment schema list.

### Deliverable B
Write a short spec for option exercise recognition under the user's standard booking method.

### Deliverable C
Define the minimum regression report set that must keep working throughout the refactor.

### Deliverable D
Draft the first TOML `ReportSpec` proposal without breaking current report generation.

---

## Final Recommendation

This refactor should proceed as a **secure staged migration**.

The project should:
- keep Beangrow’s cashflow-centered core idea
- preserve usable reports throughout migration
- gradually replace brittle architectural assumptions
- delay major optimization until the new conceptual foundation is stable

The correct target is not “original Beangrow with patches”.
The correct target is a clearer system with:
- ledger-derived analytical facts
- canonical investments
- declarative reports
- safer schema-driven cashflow extraction
- backward-compatible migration paths