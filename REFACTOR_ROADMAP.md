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